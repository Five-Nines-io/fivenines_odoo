# Part of Fivenines Monitoring. License LGPL-3.
"""The minute push: enrollment, fingerprint, collectors, delivery.

Everything here runs inside Odoo: in the cron (one run per minute), from the
node's pusher thread (contract revision 5, node_pusher.py) or from the settings
buttons. It must never raise out of the cron (Odoo 18+ deactivates a cron that
keeps failing) and never block it (short HTTP timeouts, backoff).

Revision 5: the scheduled action's push is the FULL push (the node's spool and
the database blocks: crons, database, the instance's database fields); each
node's timer sends a NODE push (its spool and the database's identity only).
A node pushes once a minute, full or node, never both (_fn_run_locked).
"""

import hashlib
import json
import logging
import os
import platform
import socket
import threading
import time
import uuid
from datetime import datetime
from urllib.parse import urlsplit

import odoo
from odoo import SUPERUSER_ID, api, fields, models, release, tools

from ..lib import client as fn_client
from ..lib import node as fn_node
from ..lib import spool, stats
from ..lib import system as fn_system
from ..lib.collector import COLLECTOR, access_logger_name
from .node_pusher import PACE, PUSHER, flush_interval, pace_due, timer_alive

_logger = logging.getLogger(__name__)

MODULE = 'fivenines_monitoring'
SCHEMA_VERSION = 1

# ir.config_parameter keys (readable by administrators only)
P_KEY = 'fivenines.enrollment_key'
P_PAUSED = 'fivenines.paused'
P_API_URL = 'fivenines.api_url'
P_SECRET = 'fivenines.instance_secret'
P_INSTANCE = 'fivenines.instance_id'
P_FINGERPRINT = 'fivenines.fingerprint'
P_ENROLLED_AT = 'fivenines.enrolled_at'
P_STATUS = 'fivenines.status'
P_SERVER = 'fivenines.server_identity'
P_ENDPOINT = 'fivenines.endpoint'        # the API URL the secret was issued by
P_MESSAGES_OFF = 'fivenines.error_messages_off'   # the database's own switch
# whether Fivenines allows error messages for this database (contract revision
# 6, config.error_messages: the organization's setting, or this database's own
# override set in Fivenines): 'on', 'off', or unset before any answer carried
# one. Texts go out only while it is 'on'.
P_CONFIG_MESSAGES = 'fivenines.config_error_messages'
SETTINGS_PARAMS = (P_KEY, P_PAUSED, P_API_URL, P_MESSAGES_OFF)
STATE_PARAMS = (P_SECRET, P_INSTANCE, P_FINGERPRINT, P_ENROLLED_AT, P_STATUS, P_SERVER,
                P_ENDPOINT, P_CONFIG_MESSAGES)
# where it rides in every 2xx answer of /enroll and /collect (the contract's
# `config` object, reserved since revision 2, defined by revision 6)
CONFIG_KEY, CONFIG_MESSAGES = 'config', 'error_messages'
# a component change that means "another database" (a copy). base_url alone
# does not: Odoo rewrites it on admin logins.
KEY_NEEDED_STATES = ('revoked', 'ignored', 'copy_needs_key')
COPY_COMPONENTS = ('database', 'database_uuid', 'odoo_stage', 'neutralized')
MAX_URLS = 50

LATE_THRESHOLD = 300    # a due cron not picked up for 5 min is late
STUCK_THRESHOLD = 1800  # a cron still running 30 min after its due time is stuck
# every active scheduled action is sent (1.2+), attention jobs first; the cap only
# guards against an absurd number (jobs_truncated says so)
MAX_CRON_JOBS = 300
CRON_STATE_ORDER = {'stuck': 0, 'late': 1, 'failing': 2, 'running': 3, 'ok': 4}
HOLD_LONG = 3600        # 402 / 403: try again in an hour
RETRY_REVOKED = 86400   # 401: try again once a day (heals a server-side mistake)
HEARTBEAT_EVERY = 900   # paused: one heartbeat every 15 minutes (contract s4)
HANDOVER_MAX_AGE = 120  # handed database blocks older than this are dropped, never sent
MAX_NODES = 16          # node identities kept in fivenines.server_identity
# while the database is in one of these, only the scheduled action talks to
# Fivenines: a node's timer stays silent (contract s5, "The push model")
TIMER_SILENT_STATES = ('pending', 'ignored', 'revoked', 'copy_needs_key', 'enrollment_refused')
# a run with one of these results leaves what the last push kept for the final push
KEEP_CONTEXT_RESULTS = ('pushed', 'paced', 'handed', 'push_failed', 'backoff', 'busy')
FINGERPRINT_PARAMS = ('database.uuid', 'web.base.url', 'database.is_neutralized')
WARN_EVERY = 900        # rate limit of our own warnings, per kind

_last_warning = {}


def _warn(kind, message, *args, exc_info=False):
    """Log at most one warning of each kind per WARN_EVERY seconds."""
    now = time.time()
    if now - _last_warning.get(kind, 0) >= WARN_EVERY:
        _last_warning[kind] = now
        _logger.warning(message, *args, exc_info=exc_info)


def _conf(name, env_name):
    value = tools.config.get(name)
    if value not in (None, False, ''):
        return str(value).strip(), 'odoo.conf'
    value = os.environ.get(env_name)
    if value and value.strip():
        return value.strip(), 'environment'
    return None, None


def _conf_bool(name, env_name, default):
    value, _source = _conf(name, env_name)
    if value is None:
        return default
    return value.lower() in ('1', 'true', 'yes', 'on')


def icp_get(icp, key):
    """A parameter's raw string, or None (Odoo 20 typed API, or 16-19)."""
    if hasattr(icp, 'get_str'):
        value = icp.get_str(key, None)
    else:
        value = icp.get_param(key, None)
    return value if value not in (False, '') else None


def icp_set(icp, key, value):
    """Set a parameter as a string; None / False / '' unsets it."""
    value = None if value in (None, False, '') else str(value)
    if hasattr(icp, 'set_str'):
        icp.set_str(key, value)
    else:
        icp.set_param(key, value if value is not None else False)


def urls_from(base_url, domains):
    """base_url first, then each website domain (https:// when it has no
    scheme), normalized like base_url, without duplicates."""
    urls = [base_url] if base_url else []
    for domain in domains:
        value = (domain or '').strip()
        if not value:
            continue
        if '://' not in value:
            value = 'https://' + value
        url = normalize_url(value)
        if url and url not in urls:
            urls.append(url)
    return urls[:MAX_URLS]


MAX_SERVER_NAME = 120


def copy_key(components):
    """Identity of a copy: its copy components only (not base_url)."""
    picked = {k: components.get(k) or None for k in COPY_COMPONENTS}
    return hashlib.sha256(json.dumps(picked, sort_keys=True).encode()).hexdigest()


def _server_name(data):
    """The display name Fivenines returned, bounded (shown in Settings)."""
    name = (data or {}).get('name') if isinstance(data, dict) else None
    return str(name)[:MAX_SERVER_NAME] if name else None


def _truthy(value):
    return (value or '').strip().lower() in ('1', 'true', 'yes', 'on')


def messages_on(params):
    """Whether error messages and tracebacks are sent (contract revision 6):
    only once Fivenines allows them (config.error_messages), and then unless
    this database's own switch is off. Before any answer carried it: off."""
    return params.get(P_CONFIG_MESSAGES) == 'on' and not _truthy(params.get(P_MESSAGES_OFF))


def config_messages(result):
    """config.error_messages of a 2xx answer: 'on', 'off', or None when the
    answer carries none (a server before revision 6) or one this module cannot
    read: then the last stored value stands."""
    data = result.data if isinstance(getattr(result, 'data', None), dict) else {}
    config = data.get(CONFIG_KEY)
    value = config.get(CONFIG_MESSAGES) if isinstance(config, dict) else None
    return ('on' if value else 'off') if isinstance(value, bool) else None


def _key_hash(key):
    return hashlib.sha256(key.encode('utf-8')).hexdigest()[:16]


def normalize_url(url):
    """scheme://host[:port][/path] lowercased, default port and trailing / dropped."""
    if not url:
        return None
    parts = urlsplit(url.strip())
    if not parts.scheme or not parts.hostname:
        return url.strip().rstrip('/') or None
    host = parts.hostname.lower()
    port = parts.port
    if port and not ((parts.scheme == 'http' and port == 80) or (parts.scheme == 'https' and port == 443)):
        host = '%s:%d' % (host, port)
    return '%s://%s%s' % (parts.scheme.lower(), host, parts.path.rstrip('/'))


def _testing():
    return bool(getattr(threading.current_thread(), 'testing', False)
                or getattr(odoo.modules.module, 'current_test', None))


def _epoch(dt):
    if not dt:
        return None
    if isinstance(dt, str):
        dt = datetime.fromisoformat(dt)
    return round((dt - datetime(1970, 1, 1)).total_seconds(), 3)


class FiveninesMonitor(models.AbstractModel):
    _name = 'fivenines.monitor'
    _description = 'Fivenines Monitoring'

    # ------------------------------------------------------------------
    # process setup
    # ------------------------------------------------------------------
    def _register_hook(self):
        super()._register_hook()
        try:
            from odoo.service import server as odoo_server  # noqa: PLC0415
            srv = getattr(odoo_server, 'server', None)
            if type(srv).__name__ == 'PreforkServer' and getattr(srv, 'pid', None) == os.getpid():
                # registry preloaded in the prefork master: never count there
                COLLECTOR.ignore_pid = os.getpid()
            COLLECTOR.register_db(self.env.cr.dbname, self._fn_spool_dir())
            COLLECTOR.install(force_werkzeug_info=_conf_bool(
                'fivenines_capture_quiet_werkzeug', 'FIVENINES_CAPTURE_QUIET_WERKZEUG', True),
                access_logger=access_logger_name())
            COLLECTOR.flush_interval = flush_interval()
            # a worker that inherits the registry from the prefork master never
            # runs this hook: its flusher starts the pusher there
            COLLECTOR.on_process_start = PUSHER.start
            PUSHER.start()
        except Exception:  # noqa: BLE001
            _logger.warning('Fivenines: could not install the request collector', exc_info=True)

    @api.model
    def _fn_spool_dir(self):
        override, _src = _conf('fivenines_spool_dir', 'FIVENINES_SPOOL_DIR')
        return spool.db_dir(self.env.cr.dbname, tools.config.get('db_host'),
                            tools.config.get('db_port'), override)

    @api.model
    def _setup_cron(self):
        """Called from data/ir_cron.xml: Odoo 16/17 have numbercall (default 1
        = run once) and doall; 18+ removed both. Make the cron run forever."""
        cron = self.env.ref('%s.ir_cron_fivenines_push' % MODULE, raise_if_not_found=False)
        if not cron:
            return
        vals = {}
        if 'numbercall' in cron._fields:
            vals['numbercall'] = -1
        if 'doall' in cron._fields:
            vals['doall'] = False
        if vals:
            cron.sudo().write(vals)

    # ------------------------------------------------------------------
    # settings
    # ------------------------------------------------------------------
    @api.model
    def _fn_params(self):
        """Settings from this transaction, state from the committed database.

        Settings (key, pause, URL) may have just been written by this very
        transaction (the "Send now" button saves first). State parameters are
        only ever written on their own committed cursor (_fn_store), which a
        REPEATABLE READ transaction started earlier cannot see: read them on a
        fresh cursor too, or a second run in one transaction would enroll twice.
        """
        icp = self.env['ir.config_parameter'].sudo()
        params = {k: icp_get(icp, k) for k in SETTINGS_PARAMS}
        registry = self.env.registry
        if _testing() or (hasattr(registry, 'in_test_mode') and registry.in_test_mode()):
            params.update({k: icp_get(icp, k) for k in STATE_PARAMS})
            return params
        with registry.cursor() as cr:
            cr.execute('SELECT key, value FROM ir_config_parameter WHERE key IN %s', [STATE_PARAMS])
            found = dict(cr.fetchall())
        params.update({k: found.get(k) or None for k in STATE_PARAMS})
        return params

    @api.model
    def _fn_enrollment_key(self, params=None):
        params = params if params is not None else self._fn_params()
        key = (params.get(P_KEY) or '').strip()
        if key:
            return key, 'settings'
        return _conf('fivenines_enrollment_key', 'FIVENINES_ENROLLMENT_KEY')

    @api.model
    def _fn_api_url(self, params=None, key_source=None):
        """API base URL. A database setting never redirects a server-wide key.

        When the enrollment key comes from odoo.conf or the environment, it is
        shared by every database of the server: the URL then comes from the same
        level (odoo.conf / environment / default), so a database administrator
        cannot point it at another host and receive the organization key.
        """
        params = params if params is not None else self._fn_params()
        url = (params.get(P_API_URL) or '').strip()
        if key_source in ('odoo.conf', 'environment'):
            url = ''
        if not url:
            url = _conf('fivenines_api_url', 'FIVENINES_API_URL')[0] or fn_client.DEFAULT_API_URL
        return fn_client.check_api_url(url, allow_insecure=_conf_bool(
            'fivenines_allow_insecure_http', 'FIVENINES_ALLOW_INSECURE_HTTP', False))

    @api.model
    def _fn_in_test(self):
        registry = self.env.registry
        return _testing() or (hasattr(registry, 'in_test_mode') and registry.in_test_mode())

    @api.model
    def _fn_store(self, values):
        """Write parameters on their own committed cursor.

        The secret must survive even if the surrounding transaction rolls back
        (a serialization retry would otherwise enroll twice). In tests we stay
        on the test cursor.
        """
        values = {k: (v if v not in (None, '') else False) for k, v in values.items()}
        registry = self.env.registry
        if _testing() or (hasattr(registry, 'in_test_mode') and registry.in_test_mode()):
            icp = self.env['ir.config_parameter'].sudo()
            for k, v in values.items():
                icp_set(icp, k, v)
            return
        with registry.cursor() as cr:
            icp = api.Environment(cr, SUPERUSER_ID, {})['ir.config_parameter']
            for k, v in values.items():
                icp_set(icp, k, v)

    @api.model
    def _fn_take_config(self, params, result):
        """Store the config.error_messages an answer carries, when it changed
        (every write clears the ORM caches of every worker). `params` is updated
        too, so the rest of the run follows it."""
        value = config_messages(result)
        if value is not None and params.get(P_CONFIG_MESSAGES) != value:
            self._fn_store({P_CONFIG_MESSAGES: value})
            params[P_CONFIG_MESSAGES] = value
        return value

    @api.model
    def _fn_forget_settings_key(self, params):
        """The enrollment key is used once: drop a key pasted in Settings.

        Written on THIS transaction, not on a separate cursor: the Send now and
        Re-enroll buttons save the settings (the key row) in this very
        transaction, and a second connection writing that row would wait for
        it forever. A key from odoo.conf or the environment stays where the
        operator put it.
        """
        if params.get(P_KEY):
            icp_set(self.env['ir.config_parameter'].sudo(), P_KEY, None)
            # the settings form stores its own copy (res_config_settings is a
            # table until Odoo vacuums it): clear those too, skipping a row
            # another transaction holds (never wait from the cron)
            self.env.cr.execute("""
                UPDATE res_config_settings SET fivenines_enrollment_key = NULL
                 WHERE id IN (SELECT id FROM res_config_settings
                               WHERE fivenines_enrollment_key IS NOT NULL
                               FOR UPDATE SKIP LOCKED)""")
            if hasattr(self.env, 'invalidate_all'):
                self.env.invalidate_all()
            else:  # 16.0
                self.env.cache.invalidate()

    @api.model
    def _fn_key_predates_enrollment(self, params):
        """True when the Settings key was written before the enrollment: the key
        that enrollment used, still there because its deletion rolled back. A
        key pasted later (e.g. to Re-enroll a revoked or ignored database) is
        kept until it is used."""
        try:
            enrolled_at = int(params.get(P_ENROLLED_AT) or 0)
        except ValueError:
            return False
        row = self.env['ir.config_parameter'].sudo().search([('key', '=', P_KEY)], limit=1)
        return bool(row) and bool(enrolled_at) and _epoch(row.write_date) <= enrolled_at

    # ------------------------------------------------------------------
    # identity
    # ------------------------------------------------------------------
    @api.model
    def _fn_fingerprint_params(self):
        """The fingerprint's parameters, read from the database, never from the
        ORM cache: the pusher thread runs outside any request, where nothing
        refreshes a process's caches, and must not push an old web.base.url."""
        Param = self.env['ir.config_parameter'].sudo()
        Param.flush_model(['key', 'value'])  # this transaction's own writes
        self.env.cr.execute('SELECT key, value FROM ir_config_parameter WHERE key IN %s',
                            [FINGERPRINT_PARAMS])
        found = dict(self.env.cr.fetchall())
        return {k: (found.get(k) or None) for k in FINGERPRINT_PARAMS}

    @api.model
    def _fn_fingerprint(self):
        found = self._fn_fingerprint_params()
        components = {
            'database': self.env.cr.dbname,
            'database_uuid': found['database.uuid'],
            'base_url': normalize_url(found['web.base.url']),
            'odoo_stage': os.environ.get('ODOO_STAGE') or None,
            # set by Odoo's neutralization (16+): a neutralized database is a copy
            'neutralized': _truthy(found['database.is_neutralized']),
        }
        digest = hashlib.sha256(json.dumps(components, sort_keys=True).encode()).hexdigest()
        return components, digest

    @api.model
    def _fn_server_identity(self):
        return server_identity()

    @api.model
    def _fn_node_id(self):
        """This node's id for this database (contract s5, "node_id")."""
        name, _source = _conf('fivenines_node_name', 'FIVENINES_NODE_NAME')
        return fn_node.current_node_id(self._fn_spool_dir(), node_name=name)

    @api.model
    def _fn_urls(self, base_url):
        """Every URL the database knows: web.base.url, then the website domains.

        Fivenines matches existing uptime monitors on them. Not part of the
        fingerprint: a website domain added later is not a copy.
        """
        domains = []
        Website = self.env.get('website')
        if Website is not None and 'domain' in Website._fields:
            domains = [w['domain'] for w in Website.sudo().with_context(active_test=False).search_read(
                [('domain', '!=', False)], ['domain'], limit=MAX_URLS)]
        return urls_from(base_url, domains)

    @api.model
    def _fn_cron(self):
        return self.env.ref('%s.ir_cron_fivenines_push' % MODULE, raise_if_not_found=False)

    @api.model
    def _fn_turn_on(self):
        """Re-activate the push scheduled action (one click, by an administrator).

        Odoo's neutralization deactivates every scheduled action of a copy; the
        module never turns its own back on by itself.
        """
        cron = self._fn_cron()
        if cron:
            cron.sudo().write({'active': True, 'nextcall': fields.Datetime.now()})
        return bool(cron)

    @api.model
    def _fn_module_version(self):
        try:
            return odoo.modules.module.get_manifest(MODULE).get('version')
        except Exception:  # noqa: BLE001
            return None

    @api.model
    def _fn_user_agent(self):
        return 'fivenines-odoo/%s (Odoo %s; Python %s)' % (
            self._fn_module_version(), release.version, platform.python_version())

    @api.model
    def _fn_edition(self):
        self.env.cr.execute(
            "SELECT 1 FROM ir_module_module WHERE name = 'web_enterprise' AND state = 'installed'")
        return 'enterprise' if self.env.cr.fetchone() else 'community'

    @api.model
    def _fn_instance_info(self, components, digest, urls=None, edition=None):
        """The full instance object (enrollment, heartbeat, a full push). `urls`
        and `edition` come with handed database blocks."""
        return {
            'fingerprint': digest,
            'fingerprint_components': components,
            'database': components['database'],
            'database_uuid': components['database_uuid'],
            'base_url': components['base_url'],
            'odoo_stage': components['odoo_stage'],
            'urls': urls if urls is not None else self._fn_urls(components['base_url']),
            'odoo_version': release.version,
            'odoo_serie': release.serie,
            'odoo_version_info': list(release.version_info),
            'edition': edition or self._fn_edition(),
            'module_version': self._fn_module_version(),
            'python_version': platform.python_version(),
            'hostname': socket.gethostname(),
            'workers': tools.config.get('workers'),
            'max_cron_threads': tools.config.get('max_cron_threads'),
        }

    @api.model
    def _fn_instance_node(self, components, digest):
        """A node push's instance object: the database's identity and this node's
        own facts, none of the database's heavy reads (contract s4)."""
        return node_instance(components, digest)

    @api.model
    def _fn_database_blocks(self):
        """The database blocks of a full push, read now, with their read time on
        PostgreSQL's clock (`database_read_at`: one clock for every node)."""
        errors = []

        def guard_sql(name, fn):
            # a savepoint, so a failed query (statement_timeout...) nulls its
            # block instead of aborting the transaction
            try:
                with self.env.cr.savepoint():
                    return fn()
            except Exception as e:  # noqa: BLE001
                errors.append({'collector': name, 'type': type(e).__name__, 'message': str(e)[:200]})
                return None
        self.env.cr.execute('SELECT EXTRACT(EPOCH FROM clock_timestamp())')
        read_at = round(float(self.env.cr.fetchone()[0]), 3)
        components, _digest = self._fn_fingerprint()
        return {
            'read_at': read_at,
            'urls': self._fn_urls(components['base_url']),
            'edition': self._fn_edition(),
            'crons': guard_sql('crons', self._fn_collect_crons),
            'database': guard_sql('database', self._fn_collect_database),
            'errors': errors,
        }

    # ------------------------------------------------------------------
    # state file (frequent writes stay out of the database: every
    # ir.config_parameter write clears the ORM caches of every worker)
    # ------------------------------------------------------------------
    @api.model
    def _fn_load_state(self, directory):
        return spool.read_json(os.path.join(directory, spool.STATE_FILE)) or {}

    @api.model
    def _fn_save_state(self, directory, state):
        spool.write_json_atomic(os.path.join(directory, spool.STATE_FILE), state)

    @api.model
    def _fn_fresh_baseline(self, directory, now):
        """Current counters of every process become the acknowledged baseline."""
        COLLECTOR.flush(self.env.cr.dbname)
        acked = {}
        for key, path, _pid, _start in spool.list_process_files(directory):
            doc = spool.read_json(path)
            if doc and isinstance(doc.get('stats'), dict):
                acked[key] = stats.baseline_of(doc['stats'])
        return {'acked': acked, 'last_ack_end': now, 'seq': 0, 'baseline_reset': True,
                'stream': uuid.uuid4().hex}

    # ------------------------------------------------------------------
    # cron entry point
    # ------------------------------------------------------------------
    @api.model
    def _cron_push(self):
        PUSHER.start()  # the cron worker of a node may never have counted anything
        try:
            self._fn_run(trigger='cron')
        except Exception:  # noqa: BLE001 - never fail the cron
            _warn('run', 'Fivenines: push failed', exc_info=True)

    @api.model
    def _fn_run(self, trigger='cron', force=False, reenroll=False):
        """One collection + push. Returns a small dict describing what happened."""
        directory = spool.ensure_dir(self._fn_spool_dir())
        with spool.StateLock(directory) as lock:
            if not lock.acquired:
                return {'result': 'busy'}
            state = self._fn_load_state(directory)
            try:
                outcome = self._fn_run_locked(directory, state, trigger, force, reenroll)
            except Exception as e:  # noqa: BLE001
                outcome = {'result': 'error', 'message': '%s: %s' % (type(e).__name__, str(e)[:200])}
                _warn('run', 'Fivenines: push failed', exc_info=True)
            if outcome.get('result') not in KEEP_CONTEXT_RESULTS:
                # nothing this process kept is current any more (paused, pending,
                # revoked...): no final push from it (node_pusher.final_push)
                PUSHER.keep(self.env.cr.dbname, None)
            if trigger != 'timer' or outcome.get('result') not in ('paced', 'skipped'):
                state['last_run'] = dict(outcome, at=time.time(), trigger=trigger)
            self._fn_save_state(directory, state)
            return outcome

    @api.model
    def _fn_run_locked(self, directory, state, trigger, force, reenroll=False):
        now = time.time()
        params = self._fn_params()
        if trigger == 'timer':
            skipped = self._fn_timer_skips(params, state)
            if skipped:
                return skipped
        if _truthy(params.get(P_PAUSED)):
            # checked first: a Re-enroll while paused must not forget anything
            self._fn_sweep(directory, state)
            state.setdefault('paused_since', now)
            return self._fn_heartbeat(state, params, now, force)
        if state.pop('paused_since', None) is not None:
            # unpaused: resume at once, counting from now (nothing of the paused
            # period is sent)
            state.pop('last_heartbeat_at', None)
            if params.get(P_SECRET):
                state.update(self._fn_fresh_baseline(directory, now))
        key, key_source = self._fn_enrollment_key(params)
        if not reenroll and key and key_source == 'settings':
            current = json.loads(params[P_STATUS]) if params.get(P_STATUS) else {}
            if current.get('state') == 'revoked' and not self._fn_key_predates_enrollment(params):
                # An administrator saved a key on a database Fivenines no longer
                # knows (revoked or deleted there): that is a Re-enroll (#20).
                # Not a key left by an enrollment whose deletion rolled back (it
                # predates the enrollment): that would undo a revocation by
                # itself. A key refused in turn is held as enrollment_refused
                # until it changes, so this never loops.
                reenroll = True
        if reenroll:
            # Administrator asked to start over: this needs an enrollment key
            # (the old secret may be revoked or ignored). Without one, forget
            # nothing. Our own copy of the params is updated too: this
            # transaction cannot see the committed write.
            if not key:
                return {'result': 'no_key'}
            previous = params.get(P_INSTANCE)
            self._fn_forget(keep_status=False)
            params = dict(params, **{k: None for k in STATE_PARAMS})
            state.clear()
            state['pending_enroll'] = {'reason': 'manual', 'previous_instance_id': previous}
        status = json.loads(params[P_STATUS]) if params.get(P_STATUS) else {}

        components, digest = self._fn_fingerprint()
        secret = params.get(P_SECRET)
        stored = json.loads(params[P_FINGERPRINT]) if params.get(P_FINGERPRINT) else None
        copy_of = None  # set when this database is a copy announcing itself
        if stored and stored.get('hash') != digest:
            old = stored.get('components') or {}
            changed = sorted(k for k in components
                             if (components.get(k) or None) != (old.get(k) or None))
            if any(k in COPY_COMPONENTS for k in changed):
                # another database name, uuid, Odoo.sh stage, or a neutralized
                # database: a copy. It announces itself with the secret it
                # carries (contract s5); the secret, fingerprint and instance id
                # are kept until a new enrollment succeeds.
                if trigger == 'timer':
                    # announced by the scheduled action's run; a node's timer
                    # pushes nothing meanwhile (contract s5, "The push model")
                    return {'result': 'skipped', 'reason': 'copy'}
                copy_of = {'reason': 'fingerprint_changed', 'changed': changed,
                           'previous_instance_id': params.get(P_INSTANCE)}
            else:
                if changed == ['base_url']:
                    # Odoo rewrites web.base.url on admin logins (unless
                    # web.base.url.freeze): a first login or an alias, not a
                    # copy. Flag it on every push until one is acknowledged.
                    state['fingerprint_change'] = 'base_url_changed'
                # no change that matters (a new component, base_url): adopt
                self._fn_store({P_FINGERPRINT: json.dumps({'hash': digest, 'components': components})})

        # a status recorded for a copy holds that copy (same copy components:
        # a base_url change from an admin login is still the same copy), not a
        # later copy of it: a copy of an ignored database still announces itself
        held_here = not copy_of or status.get('copy_key') == copy_key(components)
        if status.get('state') == 'ignored' and not force and held_here:
            # Ignored in Fivenines: final. No automatic request at all; Send now
            # asks again, Re-enroll (with a key) proposes the database anew.
            self._fn_sweep(directory, state)
            return {'result': 'ignored', 'name': status.get('name')}
        if (status.get('state') == 'copy_needs_key' and not force and held_here
                and not key):
            # the copied secret was refused and no key is configured: wait for one
            self._fn_sweep(directory, state)
            return {'result': 'no_key'}
        if (status.get('state') == 'enrollment_refused' and not force and held_here and key
                and status.get('key_hash') == _key_hash(key)):
            # this key was refused (a copy's fallback too): wait for another key
            self._fn_sweep(directory, state)
            return {'result': 'enrollment_refused'}

        # after the fingerprint check: a copy must not wait for the original's
        # backoff, but it follows the backoff of its own failed announcements
        # (state['backoff_fingerprint'] = the digest that failed)
        own_backoff = not copy_of or state.get('backoff_fingerprint') == copy_key(components)
        if not force and own_backoff and state.get('next_attempt_at', 0) > now:
            if status.get('state') in ('revoked', 'pending'):
                self._fn_sweep(directory, state)
            return {'result': status.get('state') if status.get('state') in ('revoked', 'pending')
                    else 'backoff', 'next_attempt_at': state['next_attempt_at'],
                    'name': status.get('name')}

        # a secret goes back to the API that issued it (recorded at enrollment);
        # an enrollment uses the URL of the key's level (_fn_api_url)
        endpoint = params.get(P_ENDPOINT) if secret else None
        try:
            api_url = endpoint or self._fn_api_url(params, key_source)
            if endpoint:
                api_url = fn_client.check_api_url(endpoint, allow_insecure=_conf_bool(
                    'fivenines_allow_insecure_http', 'FIVENINES_ALLOW_INSECURE_HTTP', False))
        except ValueError as e:
            return {'result': 'config_error', 'message': str(e)}
        api_client = fn_client.Client(api_url, self._fn_user_agent())

        if copy_of and secret:
            outcome = self._fn_enroll(api_client, directory, state, params, components, digest,
                                      copy_of['reason'], copy_of['previous_instance_id'], force,
                                      credential=('instance_secret', secret),
                                      changed=copy_of['changed'])
            if outcome.get('result') != 'enrolled':
                if outcome.get('result') == 'enroll_failed':
                    state['backoff_fingerprint'] = copy_key(components)  # this copy's own backoff
                return outcome
            # time.time(), not `now`: the enrollment's baseline was taken after
            # its HTTP answer, and the first window must start before it ends
            return self._fn_after_enroll(api_client, directory, state, params, outcome,
                                         components, digest, time.time())

        if not secret:
            if status.get('state') == 'revoked':  # a secret dropped by an older version
                self._fn_sweep(directory, state)
                return {'result': 'revoked'}
            # the reason survives a failed enrollment (state.json) until one succeeds
            pending = state.get('pending_enroll') or {}
            outcome = self._fn_enroll(api_client, directory, state, params, components, digest,
                                      pending.get('reason') or 'first_enrollment',
                                      pending.get('previous_instance_id'), force)
            if outcome.get('result') != 'enrolled':
                if outcome.get('result') in ('no_key', 'enrollment_refused'):
                    self._fn_sweep(directory, state)
                return outcome
            # time.time(), not `now`: the enrollment's baseline was taken after
            # its HTTP answer, and the first window must start before it ends
            return self._fn_after_enroll(api_client, directory, state, params, outcome,
                                         components, digest, time.time())

        if trigger != 'timer' and params.get(P_KEY) and params.get(P_ENDPOINT) and (
                status.get('state') not in KEY_NEEDED_STATES or self._fn_key_predates_enrollment(params)):
            # used once: the key of a run that rolled back, or a key pasted on a
            # database that does not need one. Kept only while a Re-enroll needs
            # it (revoked, ignored, a copy that needs a key) and not yet used.
            self._fn_forget_settings_key(params)
        blocks = None
        if trigger == 'timer':
            # database blocks a scheduled action handed to this node's next push
            blocks = self._fn_take_handover(directory)
        elif trigger == 'cron':
            age = fn_node.mono_age(state.get('last_push'))
            if age is not None and age < PACE and timer_alive(directory):
                # this node pushed less than a minute ago and its timer runs:
                # never two pushes a minute, its next push carries the database
                # blocks. Without a live timer, the scheduled action pushes.
                self._fn_hand_over(directory)
                return {'result': 'handed'}
        kind = 'node' if trigger == 'timer' and blocks is None else 'full'
        return self._fn_push(api_client, directory, state, params, secret, components, digest, now,
                             kind=kind, blocks=blocks, trigger=trigger)

    @api.model
    def _fn_timer_skips(self, params, state):
        """Why a node's timer sends nothing now (None: go on). Only the
        scheduled action talks to Fivenines while the database is not enrolled,
        paused, held (pending, ignored, revoked, a copy waiting for a key, a
        refused key), or its push job is off (neutralization, an administrator)."""
        if not params.get(P_SECRET):
            return {'result': 'skipped', 'reason': 'not_enrolled'}
        if _truthy(params.get(P_PAUSED)):
            return {'result': 'skipped', 'reason': 'paused'}
        status = json.loads(params[P_STATUS]) if params.get(P_STATUS) else {}
        if status.get('state') in TIMER_SILENT_STATES:
            return {'result': 'skipped', 'reason': status['state']}
        cron = self._fn_cron()
        if not cron or not cron.sudo().active:
            return {'result': 'skipped', 'reason': 'cron_inactive'}
        if not pace_due(state):
            return {'result': 'paced'}
        return None

    @api.model
    def _fn_hand_over(self, directory):
        """Read the database blocks now and leave them for this node's next push."""
        blocks = self._fn_database_blocks()
        spool.write_json_atomic(os.path.join(directory, spool.HANDOVER_FILE),
                                {'handed': fn_node.mono_stamp(), 'blocks': blocks})

    @api.model
    def _fn_take_handover(self, directory):
        """Handed database blocks, if fresh (120 s on the monotonic clock: the
        module's freshness guarantee). The file is consumed either way."""
        path = os.path.join(directory, spool.HANDOVER_FILE)
        doc = spool.read_json(path)
        if doc is None:
            return None
        try:
            os.unlink(path)
        except OSError:
            pass
        age = fn_node.mono_age(doc.get('handed'))
        blocks = doc.get('blocks')
        if age is None or age > HANDOVER_MAX_AGE or not isinstance(blocks, dict):
            return None
        return blocks

    @api.model
    def _fn_heartbeat(self, state, params, now, force):
        """Paused: tell Fivenines at a slow pace, with no metrics (contract s4).

        Only the database the secret belongs to sends it (a copy carries the
        original's secret: it stays silent), and never while revoked or
        ignored unless an administrator clicks Send now.
        """
        out = {'result': 'paused'}
        secret = params.get(P_SECRET)
        status = json.loads(params[P_STATUS]) if params.get(P_STATUS) else {}
        if not secret or (status.get('state') in ('revoked', 'ignored') and not force):
            return out
        components, digest = self._fn_fingerprint()
        stored = json.loads(params[P_FINGERPRINT]) if params.get(P_FINGERPRINT) else None
        if not stored or copy_key(stored.get('components') or {}) != copy_key(components):
            return out  # a copy (or no fingerprint yet): not this secret's database
        if not force and now - state.get('last_heartbeat_at', 0) < HEARTBEAT_EVERY - 5:
            return out
        try:
            api_url = fn_client.check_api_url(
                params.get(P_ENDPOINT) or self._fn_api_url(params, self._fn_enrollment_key(params)[1]),
                allow_insecure=_conf_bool('fivenines_allow_insecure_http',
                                          'FIVENINES_ALLOW_INSECURE_HTTP', False))
        except ValueError as e:
            return dict(out, heartbeat='config_error', message=str(e))
        body = {
            'schema_version': SCHEMA_VERSION,
            'kind': 'heartbeat',
            'state': 'paused',
            'sent_at': round(now, 3),
            'paused_since': round(state.get('paused_since') or now, 3),
            'every_seconds': HEARTBEAT_EVERY,
            'instance': dict(self._fn_instance_info(components, digest),
                             instance_id=params.get(P_INSTANCE), fingerprint_change=None),
        }
        result = fn_client.Client(api_url, self._fn_user_agent()).push(secret, body)
        state['last_heartbeat_at'] = now  # success or not: the next one is a pace away
        if result.ok or result.kind == fn_client.PENDING:
            self._fn_take_config(params, result)
        if result.ok:
            if status.get('state') in ('revoked', 'ignored', 'pending'):
                self._fn_store({P_STATUS: False})
            return dict(out, heartbeat='sent', status=result.status)
        if result.kind == fn_client.PENDING:
            if status.get('state') != 'pending':
                self._fn_store({P_STATUS: json.dumps({
                    'state': 'pending', 'name': _server_name(result.data), 'at': int(now)})})
            return dict(out, heartbeat='pending', status=result.status)
        if result.kind == fn_client.IGNORED:
            self._fn_ignored(state, result, now, components)
            return dict(out, heartbeat='ignored', status=result.status)
        if result.kind == fn_client.UNAUTHORIZED:
            self._fn_store({P_STATUS: json.dumps({
                'state': 'revoked', 'at': int(now), 'message': result.message})})
            return dict(out, heartbeat='revoked', status=result.status)
        return dict(out, heartbeat='failed', status=result.status, kind=result.kind)

    @api.model
    def _fn_after_enroll(self, api_client, directory, state, params, outcome, components,
                         digest, now):
        """After an enrollment: wait if it is pending, else push at once."""
        if outcome.get('api_url') and outcome['api_url'] != api_client.base_url:
            # a key fallback enrolled at the key's own API: push there
            api_client = fn_client.Client(outcome['api_url'], api_client.user_agent)
        params = dict(params, **{P_INSTANCE: outcome['instance_id'], P_SERVER: None,
                                 P_STATUS: outcome.get('status_json'),
                                 P_SECRET: outcome['secret'], P_ENDPOINT: api_client.base_url})
        if outcome.get('state') == 'pending':
            return {'result': 'pending', 'instance_id': outcome['instance_id'],
                    'name': outcome.get('name'), 'next_attempt_at': state.get('next_attempt_at')}
        return self._fn_push(api_client, directory, state, params, outcome['secret'],
                             components, digest, now)

    @api.model
    def _fn_push(self, api_client, directory, state, params, secret, components, digest, now,
                 kind='full', blocks=None, trigger=None):
        if not state.get('acked') and 'last_ack_end' not in state:
            state.update(self._fn_fresh_baseline(directory, now))
        payload, commit = self._fn_build_payload(directory, state, params, components, digest, now,
                                                 kind=kind, blocks=blocks)
        payload['instance']['fingerprint_change'] = state.get('fingerprint_change')
        mark_sent(state, payload, by_cron=trigger != 'timer')
        # stored before the send: a send cut by a crash is never repeated under
        # the same attempt number
        self._fn_save_state(directory, state)
        if trigger == 'timer' and not self._fn_in_test():
            # a slow Fivenines never holds this transaction open (the pusher
            # thread's own cursor; the answer is recorded in a new transaction)
            self.env.cr.commit()
        result = api_client.push(secret, payload)
        out = self._fn_handle_push(api_client, directory, state, params, components, digest,
                                   payload, commit, result, now)
        if out.get('result') == 'pushed':
            PUSHER.keep(self.env.cr.dbname, self._fn_context(
                secret, api_client, payload['node_id'], components, digest, params,
                commit['server'], commit['data_path']))
        return out

    @api.model
    def _fn_context(self, secret, api_client, node_id, components, digest, params, server, data_path):
        """What a final push needs, kept in this process's memory only (it runs
        when Odoo has closed its database connections)."""
        return {
            'dbname': self.env.cr.dbname,
            'secret': secret,
            'api_url': api_client.base_url,
            'user_agent': api_client.user_agent,
            'node_id': node_id,
            'components': components,
            'digest': digest,
            'instance_id': params.get(P_INSTANCE),
            'previous_server': server,
            'data_path': data_path,
            'messages_on': messages_on(params),
        }

    @api.model
    def _fn_final_context(self):
        """The holder's refresh of what its final push needs, without pushing
        (the scheduled action may keep its node), or None when its timer would
        stay silent (paused, held, a copy...)."""
        params = self._fn_params()
        skipped = self._fn_timer_skips(params, {})
        if skipped:
            return None
        components, digest = self._fn_fingerprint()
        stored = json.loads(params[P_FINGERPRINT]) if params.get(P_FINGERPRINT) else None
        if not stored or stored.get('hash') != digest or not params.get(P_ENDPOINT):
            return None  # a change the next run handles first
        try:
            api_url = fn_client.check_api_url(params[P_ENDPOINT], allow_insecure=_conf_bool(
                'fivenines_allow_insecure_http', 'FIVENINES_ALLOW_INSECURE_HTTP', False))
        except ValueError:
            return None
        node_id = self._fn_node_id()
        filestore = tools.config.filestore(self.env.cr.dbname)
        data_path = filestore if os.path.isdir(filestore) else tools.config.get('data_dir')
        return self._fn_context(params[P_SECRET], fn_client.Client(api_url, self._fn_user_agent()),
                                node_id, components, digest, params,
                                previous_server(params.get(P_SERVER), node_id), data_path)

    # ------------------------------------------------------------------
    # enrollment
    # ------------------------------------------------------------------
    @api.model
    def _fn_forget(self, keep_status=True):
        values = {k: False for k in STATE_PARAMS if not (keep_status and k == P_STATUS)}
        self._fn_store(values)

    @api.model
    def _fn_enroll(self, api_client, directory, state, params, components, digest, reason,
                   previous_instance, force, credential=None, changed=None):
        """POST /enroll with the enrollment key, or (a copy) with the secret it carries."""
        if credential is None:
            key, source = self._fn_enrollment_key(params)
            if not key:
                return {'result': 'no_key'}
            status = json.loads(params[P_STATUS]) if params.get(P_STATUS) else {}
            if (status.get('state') == 'enrollment_refused'
                    and status.get('key_hash') == _key_hash(key) and not force):
                return {'result': 'enrollment_refused'}
            credential = ('enrollment_key', key)
        else:
            source = None
        kind, value = credential
        body = {
            'schema_version': SCHEMA_VERSION,
            'credential': kind,
            'reason': reason,
            'previous_instance_id': previous_instance,
            'changed': changed or [],
            'key_source': source,
            'instance': self._fn_instance_info(components, digest),
        }
        result = api_client.enroll(value, body)
        now = time.time()
        if result.accepted:
            self._fn_take_config(params, result)
            data = result.data
            pending = result.kind == fn_client.PENDING
            status_json = json.dumps({'state': 'pending', 'name': _server_name(data), 'at': int(now)}) \
                if pending else False
            self._fn_store({
                P_SECRET: data['token'],
                P_INSTANCE: str(data['instance_id']),
                P_FINGERPRINT: json.dumps({'hash': digest, 'components': components}),
                P_ENROLLED_AT: str(int(now)),
                P_STATUS: status_json,
                P_SERVER: False,
                P_ENDPOINT: api_client.base_url,
            })
            if kind == 'enrollment_key' and source == 'settings':
                self._fn_forget_settings_key(params)
            state.clear()
            state.update(self._fn_fresh_baseline(directory, now))
            if pending:
                state['next_attempt_at'] = now + result.retry_after - 5
            _logger.info('Fivenines: enrolled as instance %s%s', data['instance_id'],
                         ' (waiting for approval)' if pending else '')
            return {'result': 'enrolled', 'instance_id': str(data['instance_id']),
                    'secret': data['token'], 'state': 'pending' if pending else 'monitored',
                    'name': _server_name(data), 'status_json': status_json or None,
                    'api_url': api_client.base_url}
        if result.kind == fn_client.IGNORED:
            return self._fn_ignored(state, result, now, components)
        if kind == 'instance_secret' and result.kind in (
                fn_client.UNAUTHORIZED, fn_client.FORBIDDEN, fn_client.CONFLICT):
            # The copied secret cannot announce this copy: its own database is
            # revoked (401) or disabled (403), or this copy was already
            # accepted (409: it never gets that secret back, contract s3). A
            # copy then needs a key: a new proposal. The key goes to the URL
            # of its own level (_fn_api_url), never to the stored endpoint the
            # secret came from.
            key, key_source = self._fn_enrollment_key(params)
            if key:
                try:
                    key_url = self._fn_api_url(params, key_source)
                except ValueError as e:
                    return {'result': 'config_error', 'message': str(e)}
                return self._fn_enroll(fn_client.Client(key_url, api_client.user_agent),
                                       directory, state, params, components,
                                       digest, reason, previous_instance, force,
                                       changed=changed)
            self._fn_store({P_STATUS: json.dumps({
                'state': 'copy_needs_key', 'at': int(now), 'copy_key': copy_key(components),
                'message': result.message})})
            self._fn_sweep(directory, state)
            return {'result': 'no_key', 'status': result.status}
        if result.kind == fn_client.UNAUTHORIZED:
            self._fn_store({P_STATUS: json.dumps({
                'state': 'enrollment_refused', 'key_hash': _key_hash(value), 'at': int(now),
                'copy_key': copy_key(components),
                'message': result.message})})
            _warn('enroll401', 'Fivenines: the enrollment key was refused (HTTP 401). '
                  'Paste a valid key to retry.')
            return {'result': 'enrollment_refused', 'status': result.status, 'message': result.message}
        self._fn_schedule_retry(state, result, now)
        _warn('enroll', 'Fivenines: enrollment failed (%s %s), will retry', result.status or '-',
              result.message or result.kind)
        return {'result': 'enroll_failed', 'kind': result.kind, 'status': result.status,
                'message': result.message}

    @api.model
    def _fn_ignored(self, state, result, now, components):
        """410: an administrator chose Ignore in Fivenines. Final for this database
        (`copy_key`: the copy it was recorded for, see _fn_run_locked)."""
        name = _server_name(result.data)
        self._fn_store({P_STATUS: json.dumps({'state': 'ignored', 'name': name, 'at': int(now),
                                              'copy_key': copy_key(components)})})
        state['last_error'] = {'at': now, 'kind': result.kind, 'status': result.status,
                               'message': result.message}
        state.pop('next_attempt_at', None)
        _logger.info('Fivenines: this database is ignored in Fivenines; nothing is sent any more')
        return {'result': 'ignored', 'status': result.status, 'name': name}

    @api.model
    def _fn_schedule_retry(self, state, result, now):
        if result.kind in (fn_client.PAYMENT_REQUIRED, fn_client.FORBIDDEN):
            delay = HOLD_LONG
        elif result.kind == fn_client.RATE_LIMITED:
            delay = result.retry_after or 60
        else:
            state['failures'] = state.get('failures', 0) + 1
            delay = result.retry_after or fn_client.backoff_delay(state['failures'])
        # the cron fires every minute; land just before the run we want
        state['next_attempt_at'] = now + delay - 5
        state['last_error'] = {'at': now, 'kind': result.kind, 'status': result.status,
                               'message': result.message}

    # ------------------------------------------------------------------
    # push
    # ------------------------------------------------------------------
    @api.model
    def _fn_handle_push(self, api_client, directory, state, params, components, digest,
                        payload, commit, result, now):
        base = {'status': result.status, 'seq': payload['seq']}
        if result.ok or result.kind == fn_client.PENDING:
            self._fn_take_config(params, result)
        if result.ok:
            apply_ack(state, payload, commit, now)
            store = {}
            identities = stored_server(params.get(P_SERVER), commit['node_id'], commit['server'], now)
            if identities:
                store[P_SERVER] = identities
            if params.get(P_STATUS):  # e.g. a 401 that Fivenines no longer answers
                store[P_STATUS] = False
            if store:
                self._fn_store(store)
            return dict(base, result='pushed', **commit['summary'])
        if result.kind == fn_client.PENDING:
            # Waiting for approval: Fivenines stored nothing. Drop what was
            # counted (nothing accumulates for a later resend), keep the
            # credentials, and only check again after retry_after.
            for path in commit['delete']:
                try:
                    os.unlink(path)
                except OSError:
                    pass
            state.update(self._fn_fresh_baseline(directory, now))
            state['next_attempt_at'] = now + result.retry_after - 5
            status = json.loads(params[P_STATUS]) if params.get(P_STATUS) else {}
            name = _server_name(result.data) or status.get('name')
            if status.get('state') != 'pending' or status.get('name') != name:
                self._fn_store({P_STATUS: json.dumps({'state': 'pending', 'name': name,
                                                      'at': int(now)})})
            return dict(base, result='pending', name=name, next_attempt_at=state['next_attempt_at'])
        if result.kind == fn_client.IGNORED:
            return dict(base, **self._fn_ignored(state, result, now, components))
        if result.kind == fn_client.UNAUTHORIZED:
            # Revoked in Fivenines: stop pushing. Never re-enroll on our own
            # (that would undo the revocation). The secret is kept and tried
            # again once a day, so a server-side mistake heals itself; a real
            # revocation keeps answering 401. "Re-enroll" starts over at once.
            self._fn_store({P_STATUS: json.dumps({
                'state': 'revoked', 'at': int(now), 'message': result.message})})
            state['next_attempt_at'] = now + RETRY_REVOKED - 5
            state['last_error'] = {'at': now, 'kind': result.kind, 'status': result.status,
                                   'message': result.message}
            _warn('push401', 'Fivenines: the instance secret was refused (HTTP 401); pushes stopped, '
                  'next try in 24 h. Use "Re-enroll" in the Fivenines settings to start over.')
            return dict(base, result='revoked', message=result.message)
        if result.kind == fn_client.CONFLICT:
            # The same secret is in use from another place: we are a copy.
            # Announce ourselves with that secret (no key needed): Fivenines
            # mints a new secret for a new, proposed database.
            _logger.info('Fivenines: fingerprint conflict (HTTP 409), announcing a copy')
            outcome = self._fn_enroll(api_client, directory, state, params, components, digest,
                                      'conflict', params.get(P_INSTANCE), True,
                                      credential=('instance_secret', params.get(P_SECRET)))
            return dict(base, result='conflict', enroll=outcome.get('result'),
                        state=outcome.get('state'), instance_id=outcome.get('instance_id'))
        self._fn_schedule_retry(state, result, now)
        if result.kind == fn_client.REJECTED:
            _warn('rejected', 'Fivenines: push rejected (HTTP %s): %s', result.status, result.message)
        else:
            _warn('push', 'Fivenines: push failed (%s %s), will retry', result.status or '-',
                  result.message or result.kind)
        return dict(base, result='push_failed', kind=result.kind, message=result.message,
                    next_attempt_at=state.get('next_attempt_at'))

    @api.model
    def _fn_sweep(self, directory, state):
        """Delete files of dead processes while nothing is pushed (paused, no
        key, key refused, revoked, pending, ignored). Their counters would never
        be sent anyway."""
        acked = state.get('acked') or {}
        for key, path, pid, start in spool.list_process_files(directory):
            doc = spool.read_json(path) or {}
            # a live process keeps its file however long it has been idle: the
            # flusher only rewrites a file when there is something new
            if not spool.process_alive(pid, doc.get('started_at', start)):
                try:
                    os.unlink(path)
                except OSError:
                    pass
                acked.pop(key, None)

    @api.model
    def _fn_build_payload(self, directory, state, params, components, digest, now, kind='full',
                          blocks=None):
        """A full push (the database blocks: read now, or `blocks` handed by a
        scheduled action) or a node push (none of them)."""
        errors = []
        server = guard(errors, 'process', self._fn_server_identity)
        node_id = self._fn_node_id()
        filestore = tools.config.filestore(self.env.cr.dbname)
        data_path = filestore if os.path.isdir(filestore) else tools.config.get('data_dir')
        COLLECTOR.flush(self.env.cr.dbname)
        parts, commit = node_parts(directory, state, now, server,
                                   previous_server(params.get(P_SERVER), node_id), data_path,
                                   messages_on(params), errors)
        commit.update(node_id=node_id, data_path=data_path)
        if kind == 'node':
            instance = self._fn_instance_node(components, digest)
        else:
            if blocks is None:
                blocks = self._fn_database_blocks()
            errors.extend(blocks.get('errors') or [])
            instance = self._fn_instance_info(components, digest, urls=blocks.get('urls'),
                                              edition=blocks.get('edition'))
        instance['instance_id'] = params.get(P_INSTANCE)
        payload = assemble(kind, node_id, state, now, instance, parts, errors, blocks)
        return payload, commit

    # ------------------------------------------------------------------
    # collectors that use Odoo's own cursor
    # ------------------------------------------------------------------
    @api.model
    def _fn_collect_crons(self):
        Cron = self.env['ir.cron'].sudo().with_context(active_test=True, lang='en_US')
        has_failures = 'failure_count' in Cron._fields
        fields_ = ['cron_name', 'nextcall', 'lastcall', 'interval_number', 'interval_type', 'priority']
        if has_failures:
            fields_ += ['failure_count', 'first_failure_date']
        rows = Cron.search_read([('active', '=', True)], fields_, order='nextcall')
        own = self.env.ref('%s.ir_cron_fivenines_push' % MODULE, raise_if_not_found=False)
        own_id = own.id if own else None
        now = fields.Datetime.now()
        due = [r for r in rows if r['nextcall'] and r['nextcall'] <= now and r['id'] != own_id]
        running = self._fn_locked_crons([r['id'] for r in due])
        jobs = []
        counts = {'late': 0, 'stuck': 0, 'running': 0, 'overdue': 0}
        for r in rows:
            if r['id'] == own_id:
                continue
            lateness = (now - r['nextcall']).total_seconds() if r['nextcall'] else 0
            is_running = None if running is None else r['id'] in running
            failing = bool(has_failures and r.get('failure_count'))
            state = None
            if lateness > LATE_THRESHOLD:
                counts['overdue'] += 1
                if is_running is True:
                    state = 'stuck' if lateness > STUCK_THRESHOLD else 'running'
                else:
                    # not running, or unknown when the probe failed (running null)
                    state = 'late'
            elif is_running:
                state = 'running'
            if state:
                counts[state] += 1
            # every job is listed (1.2+), with its state: ok when nothing to look at
            jobs.append({
                'id': r['id'],
                'name': (r['cron_name'] or '')[:200],
                'state': state or ('failing' if failing else 'ok'),
                'nextcall': _epoch(r['nextcall']),
                'lastcall': _epoch(r['lastcall']),
                'lateness_seconds': round(max(0.0, lateness), 1),
                'interval': '%s %s' % (r['interval_number'], r['interval_type']),
                'priority': r['priority'],
                'running': is_running,
                'failure_count': r.get('failure_count') if has_failures else None,
                'first_failure_at': _epoch(r.get('first_failure_date')) if has_failures else None,
            })
        # attention jobs first (the most urgent first), then the healthy ones by
        # next run: a truncation never hides a problem
        jobs.sort(key=lambda j: (CRON_STATE_ORDER[j['state']], -j['lateness_seconds'],
                                 j['nextcall'] is None, j['nextcall'] or 0, j['id']))
        probe_ok = running is not None
        return {
            'active_count': len(rows) - (1 if own_id and any(r['id'] == own_id for r in rows) else 0),
            'due_count': len(due),
            'overdue_count': counts['overdue'],
            'running_count': counts['running'] + counts['stuck'] if probe_ok else None,
            'late_count': counts['late'] if probe_ok else None,
            'stuck_count': counts['stuck'] if probe_ok else None,
            'failing_count': sum(1 for r in rows if r.get('failure_count')) if has_failures else None,
            'failure_fields_available': has_failures,
            'late_threshold_seconds': LATE_THRESHOLD,
            'stuck_threshold_seconds': STUCK_THRESHOLD,
            'jobs': jobs[:MAX_CRON_JOBS],
            'jobs_complete': True,  # every active job (up to the cap), not the attention subset
            'jobs_truncated': len(jobs) > MAX_CRON_JOBS,
        }

    @api.model
    def _fn_locked_crons(self, ids):
        """Ids among `ids` whose ir_cron row is locked right now = running.

        Odoo's cron runner holds `FOR NO KEY UPDATE` on the job row while the
        job runs. We probe with SKIP LOCKED (never waits) on a fresh cursor and
        roll back at once. None when the probe itself failed (unknown).
        """
        if not ids:
            return set()
        try:
            if _testing():
                cr = self.env.cr
                with cr.savepoint():
                    cr.execute('SELECT id FROM ir_cron WHERE id IN %s FOR NO KEY UPDATE SKIP LOCKED',
                               [tuple(ids)])
                    free = {row[0] for row in cr.fetchall()}
                    raise _Rollback()
            with self.env.registry.cursor() as cr:
                cr.execute('SELECT id FROM ir_cron WHERE id IN %s FOR NO KEY UPDATE SKIP LOCKED',
                           [tuple(ids)])
                free = {row[0] for row in cr.fetchall()}
                cr.rollback()
            return set(ids) - free
        except _Rollback:
            return set(ids) - free
        except Exception:  # noqa: BLE001
            return None

    @api.model
    def _fn_collect_database(self):
        cr = self.env.cr
        # pg_stat_activity is a snapshot taken once per transaction: a long one
        # (the cron's, a run that waited on the network) would read a stale view
        cr.execute('SELECT pg_stat_clear_snapshot()')
        cr.execute('SELECT pg_database_size(current_database())')
        size = cr.fetchone()[0]
        cr.execute("""
            SELECT count(*),
                   count(*) FILTER (WHERE state = 'active'),
                   count(*) FILTER (WHERE state = 'idle'),
                   count(*) FILTER (WHERE state IN ('idle in transaction', 'idle in transaction (aborted)')),
                   count(*) FILTER (WHERE wait_event_type = 'Lock'),
                   EXTRACT(EPOCH FROM max(clock_timestamp() - xact_start)
                           FILTER (WHERE state <> 'idle' AND pid <> pg_backend_pid()))
              FROM pg_stat_activity
             WHERE datname = current_database()
        """)
        total, active, idle, idle_tx, waiting, longest = cr.fetchone()
        cr.execute("SELECT count(*) FROM pg_stat_activity WHERE backend_type = 'client backend'")
        server_total = cr.fetchone()[0]
        cr.execute('SHOW max_connections')
        max_conn = int(cr.fetchone()[0])
        cr.execute('SHOW server_version_num')
        version_num = int(cr.fetchone()[0])
        return {
            'size_bytes': size,
            'connections': {
                'total': total,
                'active': active,
                'idle': idle,
                'idle_in_transaction': idle_tx,
                'waiting_on_lock': waiting,
            },
            # clock_timestamp(), not now() (this transaction's start: a newer
            # transaction would read negative and the push be refused)
            'longest_transaction_seconds': round(max(0.0, float(longest)), 3) if longest is not None else None,
            'server_connections_total': server_total,
            'server_max_connections': max_conn,
            'odoo_db_maxconn': tools.config.get('db_maxconn'),
            'postgresql_version_num': version_num,
        }

    # ------------------------------------------------------------------
    # status for the settings screen
    # ------------------------------------------------------------------
    @api.model
    def _fn_status(self):
        params = self._fn_params()
        _key, source = self._fn_enrollment_key(params)
        try:
            state = self._fn_load_state(self._fn_spool_dir())
        except Exception:  # noqa: BLE001
            state = {}
        status = json.loads(params[P_STATUS]) if params.get(P_STATUS) else {}
        cron = self._fn_cron()
        components, _digest = self._fn_fingerprint()
        return {
            'name': status.get('name'),
            'cron_active': bool(cron and cron.sudo().active),
            'neutralized': components['neutralized'],
            'messages': messages_on(params),
            'messages_from_fivenines': params.get(P_CONFIG_MESSAGES),
            'key_source': source,
            'enrolled': bool(params.get(P_SECRET)),
            'instance_id': params.get(P_INSTANCE),
            'status': status.get('state'),
            'paused': _truthy(params.get(P_PAUSED)),
            'last_run': state.get('last_run'),
            'last_success': state.get('last_success'),
            'last_error': state.get('last_error'),
            'failures': state.get('failures', 0),
            'next_attempt_at': state.get('next_attempt_at'),
            'request_capture': COLLECTOR.werkzeug_capture,
        }


class _Rollback(Exception):
    pass


# ----------------------------------------------------------------------
# payload pieces shared by the runs (Odoo model above) and the final push of
# a stopping node (node_pusher.py), which runs without the database
# ----------------------------------------------------------------------
def guard(errors, name, fn):
    """fn(), or None with the failure recorded in `errors` (collector_errors)."""
    try:
        return fn()
    except Exception as e:  # noqa: BLE001
        errors.append({'collector': name, 'type': type(e).__name__, 'message': str(e)[:200]})
        return None


def server_identity():
    """Odoo master process (pid + start time) and server mode."""
    import psutil  # noqa: PLC0415
    from odoo.service import server as odoo_server  # noqa: PLC0415
    server = getattr(odoo_server, 'server', None)
    mode = {
        'PreforkServer': 'prefork',
        'ThreadedServer': 'threaded',
        'GeventServer': 'gevent',
    }.get(type(server).__name__) if server is not None else None
    pid = getattr(server, 'pid', None) or os.getpid()
    try:
        started_at = round(psutil.Process(pid).create_time(), 2)
    except Exception:  # noqa: BLE001
        pid, started_at = os.getpid(), round(COLLECTOR.started_at, 2)
    return {'pid': pid, 'started_at': started_at, 'mode': mode}


def node_instance(components, digest):
    """A node push's instance object (contract s4): the identity and this node's facts."""
    return {
        'fingerprint': digest,
        'fingerprint_components': components,
        'hostname': socket.gethostname(),
        'workers': tools.config.get('workers'),
        'max_cron_threads': tools.config.get('max_cron_threads'),
        'instance_id': None,
        'fingerprint_change': None,
    }


def previous_server(raw, node_id):
    """This node's last acknowledged server identity (fivenines.server_identity
    keeps one per node since revision 5; a revision 4 module stored a single
    one, read as this node's)."""
    try:
        data = json.loads(raw) if raw else None
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    if isinstance(data.get('nodes'), dict):
        prev = data['nodes'].get(node_id)
        if not isinstance(prev, dict):
            return None
        return {k: prev.get(k) for k in ('pid', 'started_at', 'mode')}
    return data if 'pid' in data else None


def stored_server(raw, node_id, server, now):
    """The new fivenines.server_identity value after an acknowledged push, or
    None when this node's identity did not change (written on a restart only)."""
    if not server:
        return None
    try:
        data = json.loads(raw) if raw else None
    except ValueError:
        data = None
    nodes = data.get('nodes') if isinstance(data, dict) and isinstance(data.get('nodes'), dict) else None
    prev = (nodes or {}).get(node_id)
    if nodes is not None and isinstance(prev, dict) and all(
            prev.get(k) == server.get(k) for k in ('pid', 'started_at', 'mode')):
        return None
    nodes = dict(nodes or {})
    nodes[node_id] = dict(server, at=int(now))
    if len(nodes) > MAX_NODES:
        keep = sorted(nodes, key=lambda k: nodes[k].get('at') or 0, reverse=True)[:MAX_NODES]
        nodes = {k: nodes[k] for k in keep}
    return json.dumps({'nodes': nodes}, sort_keys=True)


def node_parts(directory, state, now, server, prev_server, data_path, messages_on, errors):
    """This node's blocks (window, process, events, http, logs, system) from its
    spool, against the last acknowledged push, and what to commit on an ack."""
    if not state.get('stream'):
        state['stream'] = uuid.uuid4().hex
    acked = state.get('acked') or {}
    agg = stats.empty_stats()
    new_acked, delete, workers = {}, [], []
    for key, path, pid, start in spool.list_process_files(directory):
        # alive or dead is decided BEFORE reading: a dead process's file is
        # final, so the version read is the one deleted after delivery. Read
        # first, a worker could flush once more and exit in between, and its
        # last counters would be deleted unsent.
        alive = spool.process_alive(pid, start)
        doc = spool.read_json(path)
        if not doc or not isinstance(doc.get('stats'), dict):
            continue
        current = doc['stats']
        part = stats.delta(current, acked.get(key))
        if part is None:
            part = stats.delta(current, None)
        stats.merge_into(agg, part)
        started_at = doc.get('started_at', start)
        # alive, however long idle: keep its baseline (the flusher only
        # rewrites a file that has new data; dropping the baseline of an
        # idle worker would resend its whole history on its next flush)
        if alive:
            new_acked[key] = stats.baseline_of(current)
            workers.append({'pid': pid, 'started_at': round(started_at, 2),
                            'last_flush_at': round(doc.get('flushed_at', 0), 3)})
        else:
            delete.append(path)

    start = state.get('last_ack_end') or now
    window_seconds = max(0.0, now - start)

    # -- restart / worker-set events (against this node's last ACKNOWLEDGED
    #    view, so an event is resent until Fivenines got it)
    events = []
    if server and prev_server and (
            prev_server.get('pid') != server['pid']
            or int(prev_server.get('started_at') or 0) != int(server['started_at'])):
        events.append({'type': 'server_restart', 'at': server['started_at'],
                       'previous': prev_server, 'current': server})
    current_keys = sorted('%d-%d' % (w['pid'], int(w['started_at'])) for w in workers)
    previous_keys = state.get('acked_workers')
    if previous_keys is not None and set(previous_keys) != set(current_keys):
        started = sorted(set(current_keys) - set(previous_keys))
        exited = sorted(set(previous_keys) - set(current_keys))
        events.append({'type': 'workers_changed', 'at': now,
                       'started': [int(k.split('-')[0]) for k in started],
                       'exited': [int(k.split('-')[0]) for k in exited]})

    system_block, system_prev = None, state.get('system_prev')
    if server:
        res = guard(errors, 'system', lambda: fn_system.collect(
            state.get('system_prev'), data_path, server['pid'], now=now))
        if res:
            system_block, system_prev, sys_errors = res
            errors.extend(sys_errors)

    http_block = stats.http_payload(agg, window_seconds, COLLECTOR.werkzeug_capture != 'disabled')
    logs = stats.logs_payload(agg, messages=messages_on)
    parts = {
        'window': {
            'start': round(start, 3),
            'end': round(now, 3),
            'seconds': round(window_seconds, 3),
            'baseline_reset': bool(state.get('baseline_reset')),
        },
        'process': dict(server or {}, workers=workers,
                        request_capture=COLLECTOR.werkzeug_capture) if server else None,
        'events': events,
        'http': http_block,
        'logs': logs,
        'system': system_block,
    }
    commit = {
        'acked': new_acked,
        'workers': current_keys,
        'delete': delete,
        'server': server,
        'system_prev': system_prev,
        'summary': {
            'requests': http_block['requests_total'] if http_block else None,
            'errors': logs['error_count'] + logs['critical_count'],
            'workers': len(workers),
        },
    }
    return parts, commit


def assemble(kind, node_id, state, now, instance, parts, errors, blocks, final=False):
    """The push body, in the schema's order (contract s4)."""
    payload = {
        'schema_version': SCHEMA_VERSION,
        'kind': 'metrics',
        'push_kind': kind,
        'node_id': node_id,
        'sent_at': round(now, 3),
        'stream_id': state['stream'],
        'seq': (state.get('seq') or 0) + 1,
        'attempt': 1,  # set by mark_sent
    }
    if final:
        payload['final'] = True
    payload.update(window=parts['window'], instance=instance, process=parts['process'],
                   events=parts['events'], http=parts['http'], logs=parts['logs'])
    if kind == 'full':
        payload.update(crons=blocks.get('crons'), database=blocks.get('database'))
    payload['system'] = parts['system']
    if kind == 'full':
        payload['database_read_at'] = blocks['read_at']
    payload['collector_errors'] = errors
    return payload


def mark_sent(state, payload, by_cron):
    """Number the send of this (stream_id, seq) and stamp the node's pace."""
    seq, stream = payload['seq'], payload['stream_id']
    if state.get('attempt_seq') == seq and state.get('attempt_stream') == stream:
        attempt = int(state.get('attempt') or 0) + 1
    else:
        attempt = 1
    payload['attempt'] = attempt
    state.update(attempt=attempt, attempt_seq=seq, attempt_stream=stream,
                 last_push=fn_node.mono_stamp(), last_push_cron=bool(by_cron))


def apply_ack(state, payload, commit, now):
    """An acknowledged push: its counters become the baseline."""
    state['acked'] = commit['acked']
    state['acked_workers'] = commit['workers']
    state['last_ack_end'] = now
    state['seq'] = payload['seq']
    state['failures'] = 0
    state['baseline_reset'] = False
    state['system_prev'] = commit['system_prev']
    state.pop('next_attempt_at', None)
    state.pop('fingerprint_change', None)
    state['last_success'] = {'at': now, 'summary': commit['summary']}
    for path in commit['delete']:
        try:
            os.unlink(path)
        except OSError:
            pass


def final_push(directory, context, deadline):
    """A stopping node's last push (contract s5, "A clean end"): a node push
    flagged final, from what its last pushing run kept (`context`), without the
    database, within `deadline` (time.monotonic())."""
    COLLECTOR.flush(context['dbname'])
    path = os.path.join(directory, spool.STATE_FILE)
    with spool.StateLock(directory) as lock:
        if not lock.acquired:
            return {'result': 'busy'}
        state = spool.read_json(path) or {}
        if not state.get('stream') or 'last_ack_end' not in state:
            return {'result': 'no_stream'}
        now = time.time()
        errors = []
        server = guard(errors, 'process', server_identity)
        parts, commit = node_parts(directory, state, now, server, context.get('previous_server'),
                                   context['data_path'], context['messages_on'], errors)
        instance = node_instance(context['components'], context['digest'])
        instance['instance_id'] = context['instance_id']
        instance['fingerprint_change'] = state.get('fingerprint_change')
        payload = assemble('node', context['node_id'], state, now, instance, parts, errors, None,
                           final=True)
        mark_sent(state, payload, by_cron=False)
        spool.write_json_atomic(path, state)
        left = deadline - time.monotonic()
        if left < 0.5:
            return {'result': 'no_time'}
        # requests' timeout applies to the connection and to each read
        client = fn_client.Client(context['api_url'], context['user_agent'], timeout=left / 2)
        result = client.push(context['secret'], payload)
        if not result.ok:
            return {'result': 'push_failed', 'status': result.status, 'kind': result.kind}
        apply_ack(state, payload, commit, now)
        spool.write_json_atomic(path, state)
        return {'result': 'pushed', 'status': result.status, 'seq': payload['seq']}
