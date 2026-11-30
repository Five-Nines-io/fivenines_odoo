# Part of Fivenines Monitoring. License LGPL-3.
"""Every node pushes its own spool (contract revision 5, section 5, "The push model").

One process per node and database (the holder of a `flock` on `pusher.lock` in
the node's spool directory) runs the node's push on a timer, whether or not its
cron worker wins the shared scheduled action. The others only flush their
counters. The kernel frees the lock with its holder, so a SIGKILLed holder
leaves nothing behind: another process takes it at its next tick.

On a clean exit, the holder sends a last push flagged `final` (section 5, "A
clean end"), from what its last run kept in memory: Odoo has closed its database
connections by then.

Never in the prefork master (it forks the workers after the registry loads),
the gevent process (it serves long polling; it flushes every 2 s instead), a
test run, a script (--stop-after-init, a shell), nor with FIVENINES_NODE_PUSH=0.
"""

import atexit
import errno
import fcntl
import logging
import os
import threading
import time

from ..lib import node as fn_node
from ..lib import spool

_logger = logging.getLogger(__name__)

TICK = 5                 # seconds between two looks at the pace
PACE = 60                # a node pushes once a minute
PACE_AFTER_CRON = 90     # ...but leaves a node to the scheduled action that pushed from it
# the final push waits this long for the node's other processes: an idle prefork
# worker sleeps in its 4 s beat (select) before it sees the master's SIGINT
FINAL_WAIT = 5.0
FINAL_BUDGET = 7.0       # and never holds the shutdown longer than this, all told
FLUSH_EVERY = 10
CONTEXT_EVERY = 60       # the holder refreshes what a final push needs (no push)
ALIVE_WITHIN = 3 * TICK  # pusher.lock touched this recently: the node's timer runs
FLUSH_EVERY_GEVENT = 2


def flush_interval(evented=None):
    """The gevent process is SIGKILLed first on a graceful stop: it flushes
    every 2 s, so a final push misses at most its last 2 s."""
    if evented is None:
        import odoo  # noqa: PLC0415
        evented = bool(getattr(odoo, 'evented', False))
    return FLUSH_EVERY_GEVENT if evented else FLUSH_EVERY


def _truthy_env(value, default=True):
    if value is None or not str(value).strip():
        return default
    return str(value).strip().lower() in ('1', 'true', 'yes', 'on')


_UNSET = object()


def enabled(config=None, server=_UNSET, evented=None, environ=None):
    """True in a serving Odoo process that may hold a node's push."""
    if config is None or server is _UNSET or evented is None:
        import odoo  # noqa: PLC0415
        from odoo.service import server as odoo_server  # noqa: PLC0415
        from odoo.tools import config as odoo_config  # noqa: PLC0415
        config = odoo_config if config is None else config
        if server is _UNSET:
            server = getattr(odoo_server, 'server', None)
        if evented is None:
            evented = bool(getattr(odoo, 'evented', False))
    environ = os.environ if environ is None else environ
    switch = config.get('fivenines_node_push')
    if switch in (None, False, ''):
        switch = environ.get('FIVENINES_NODE_PUSH')
    if not _truthy_env(switch, default=True):
        return False
    if config.get('test_enable') or config.get('stop_after_init'):
        return False
    if server is None or evented:
        return False
    if type(server).__name__ == 'PreforkServer' and getattr(server, 'pid', None) == os.getpid():
        return False
    return True


def timer_alive(directory):
    """True when the node's elected pusher ticked lately: the scheduled action
    may then hand the database blocks to its next push. Without it (no timer:
    FIVENINES_NODE_PUSH=0, a process that never counted), the scheduled action
    pushes itself, as the fallback."""
    try:
        return time.time() - os.stat(os.path.join(directory, spool.PUSHER_LOCK)).st_mtime < ALIVE_WITHIN
    except OSError:
        return False


def pace_due(state, now_age=None):
    """True when this node's pace lets its timer push (60 s after its last push,
    90 s when the scheduled action sent it)."""
    age = fn_node.mono_age((state or {}).get('last_push')) if now_age is None else now_age
    if age is None:
        return True
    return age >= (PACE_AFTER_CRON if (state or {}).get('last_push_cron') else PACE)


class NodePusher:
    """Process-wide singleton (PUSHER below)."""

    def __init__(self):
        self._reset()
        if hasattr(os, 'register_at_fork'):
            os.register_at_fork(after_in_child=self._reset)

    def _reset(self):
        # after a fork: the parent's lock file descriptors share its locks (a
        # flock belongs to the open file description): never use them here
        self.pid = os.getpid()
        self.locks = {}        # dbname -> fd holding pusher.lock
        self.context = {}      # dbname -> what a final push needs (kept by a run)
        self.context_at = {}   # dbname -> time.monotonic() of that
        self.idle_until = {}   # dbname -> time.monotonic(): a skipped run waits a pace
        self.thread = None
        self.active = False    # this process may hold a node's push (enabled())
        self._mutex = threading.Lock()

    # -- election ---------------------------------------------------------
    def elect(self, dbname, directory):
        """Take (or keep) this node's pusher.lock for `dbname`; False when another
        process of the node holds it."""
        if self.pid != os.getpid():
            self._reset()
        if dbname in self.locks:
            return True
        try:
            spool.ensure_dir(directory)
            fd = os.open(os.path.join(directory, spool.PUSHER_LOCK), os.O_RDWR | os.O_CREAT, 0o600)
        except OSError:
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            os.close(fd)
            if e.errno not in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
                _logger.debug('Fivenines: pusher.lock: %s', e)
            return False
        self.locks[dbname] = fd
        return True

    def release_all(self):
        for fd in self.locks.values():
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)
            except OSError:
                pass
        self.locks = {}

    # -- the timer --------------------------------------------------------
    def start(self):
        """Start the timer thread in this process (idempotent; a no-op where
        enabled() is False)."""
        if self.pid != os.getpid():
            self._reset()
        with self._mutex:
            if self.thread is not None and self.thread.is_alive():
                return
            try:
                if not enabled():
                    return
            except Exception:  # noqa: BLE001
                return
            self.active = True
            self.thread = threading.Thread(target=self._loop, name='fivenines.pusher', daemon=True)
            self.thread.start()

    def _loop(self):
        from ..lib.collector import COLLECTOR  # noqa: PLC0415
        pid = os.getpid()
        while True:
            time.sleep(TICK)
            if os.getpid() != pid:
                return
            for dbname, directory in list(COLLECTOR.dbs.items()):
                try:
                    self.tick(dbname, directory)
                except Exception:  # noqa: BLE001 - never kill the thread
                    _logger.debug('Fivenines: node push failed', exc_info=True)

    def tick(self, dbname, directory, run=None, refresh=None):
        if not self.elect(dbname, directory):
            return
        try:
            # tells the scheduled action that this node's timer runs (timer_alive)
            os.utime(os.path.join(directory, spool.PUSHER_LOCK))
        except OSError:
            pass
        if time.monotonic() < self.idle_until.get(dbname, 0):
            return
        state = spool.read_json(os.path.join(directory, spool.STATE_FILE)) or {}
        if pace_due(state):
            out = (run or self.run_timer)(dbname)
            if isinstance(out, dict) and out.get('result') == 'skipped':
                # not enrolled, paused, held...: only the scheduled action talks
                # now; look again in a minute, not every tick
                self.idle_until[dbname] = time.monotonic() + PACE
        elif time.monotonic() - self.context_at.get(dbname, -CONTEXT_EVERY) >= CONTEXT_EVERY:
            # the scheduled action may keep this node (another process of it
            # pushes): the holder still needs what its final push will send
            (refresh or self.refresh_context)(dbname)

    @staticmethod
    def run_timer(dbname):
        """One node push for `dbname`, on its own cursor, outside any request."""
        return NodePusher._in_registry(dbname, lambda monitor: monitor._fn_run(trigger='timer'))

    @staticmethod
    def refresh_context(dbname):
        NodePusher._in_registry(dbname, lambda monitor: PUSHER.keep(dbname, monitor._fn_final_context()))

    @staticmethod
    def _in_registry(dbname, fn):
        from odoo import SUPERUSER_ID, api  # noqa: PLC0415
        from odoo.modules.registry import Registry  # noqa: PLC0415
        registry = Registry.registries.get(dbname)
        if registry is None or not getattr(registry, 'ready', True):
            return None  # this process never loaded the database
        if hasattr(registry, 'check_signaling'):
            # outside any request nothing refreshes the caches (Odoo 16-19;
            # Odoo 20 checks the signaling when the environment is created)
            registry = registry.check_signaling()
        thread = threading.current_thread()
        thread.dbname = dbname
        try:
            with registry.cursor() as cr:
                env = api.Environment(cr, SUPERUSER_ID, {})
                return fn(env['fivenines.monitor'])
        finally:
            thread.dbname = None

    # -- the final push ---------------------------------------------------
    def keep(self, dbname, context):
        """What the final push needs, from a run that pushed (None forgets)."""
        self.context_at[dbname] = time.monotonic()
        if context is None:
            self.context.pop(dbname, None)
        else:
            self.context[dbname] = context

    def _atexit(self):
        if self.pid != os.getpid() or not self.locks or not self.active:
            return
        from ..lib.collector import COLLECTOR  # noqa: PLC0415
        for dbname in list(self.locks):
            directory = COLLECTOR.dbs.get(dbname)
            if not directory:
                continue
            try:
                out = self.final_push(dbname, directory)
                _logger.info('Fivenines: final push for %s: %s', dbname, out.get('result'))
            except Exception:  # noqa: BLE001 - never break the shutdown
                pass

    def final_push(self, dbname, directory, wait=FINAL_WAIT, budget=FINAL_BUDGET):
        from . import fivenines_monitor as fm  # noqa: PLC0415
        deadline = time.monotonic() + budget
        context = self.context.get(dbname)
        if not context:
            return {'result': 'nothing_kept'}
        if not self._others_gone(directory, min(wait, budget - 1.0)):
            return {'result': 'not_stopping'}
        return fm.final_push(directory, context, deadline)

    @staticmethod
    def _others_gone(directory, wait):
        """Wait up to `wait` seconds for the node's other counting processes (the
        live ones with a spool file, and in prefork the master's other children)
        to exit."""
        me = os.getpid()
        end = time.monotonic() + max(0.0, wait)
        while True:
            alive = [pid for _key, _path, pid, start in spool.list_process_files(directory)
                     if pid != me and spool.process_alive(pid, start)]
            alive += _prefork_siblings(me)
            if not alive:
                return True
            if time.monotonic() >= end:
                return False
            time.sleep(0.1)


def _prefork_siblings(me):
    """The prefork master's other children (HTTP and cron workers; not the
    gevent process, which Odoo kills first). [] outside prefork."""
    try:
        from odoo.service import server as odoo_server  # noqa: PLC0415
        server = getattr(odoo_server, 'server', None)
        if type(server).__name__ != 'PreforkServer' or getattr(server, 'pid', None) in (None, me):
            return []
        import psutil  # noqa: PLC0415
        out = []
        for child in psutil.Process(server.pid).children():
            if child.pid == me:
                continue
            try:
                if child.status() == psutil.STATUS_ZOMBIE:
                    continue
                if any('gevent' in part for part in child.cmdline()):
                    continue
            except psutil.Error:
                continue
            out.append(child.pid)
        return out
    except Exception:  # noqa: BLE001
        return []


PUSHER = NodePusher()
atexit.register(PUSHER._atexit)
