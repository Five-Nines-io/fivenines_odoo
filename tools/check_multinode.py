#!/usr/bin/env python3
# Part of Fivenines Monitoring. License LGPL-3.
"""Multi-node check (contract revision 5): two Odoo servers on ONE database, against the stub.

    # from source
    python3 tools/check_multinode.py --odoo "$VENV/bin/python $ODOO/odoo-bin" \\
        --addons-path "$ODOO/addons,$PWD" --db-host localhost --db-user "$USER"
    # in the official image (CI)
    docker run --rm --network host -v "$PWD:/mnt/extra-addons:ro" odoo:19.0 \\
        python3 /mnt/extra-addons/tools/check_multinode.py --odoo odoo \\
        --addons-path /mnt/extra-addons --db-host 127.0.0.1 --db-user odoo --db-password odoo

Node A: prefork, 2 HTTP workers and a cron worker. Node B: prefork, 2 HTTP
workers, no cron (--max-cron-threads=0, a web replica). Each has its own spool
directory, so each is a node (contract s5: a node is a spool directory). Real
requests go to both; nothing is called directly. Then each master gets one
SIGTERM, like `docker stop`. It proves:

- one full push a minute, from the node that runs the scheduled action, and
  node pushes from both nodes (B's requests reach Fivenines: they read 0 before);
- never two pushes per node per minute;
- no double count and no loss: per node, the requests in the pushes equal the
  requests made, the last ones carried by the final push;
- the final push (final: true) of each node on a clean stop;
- every body valid against the schemas, no (node, stream, seq) twice.

Uses a throwaway database (fn_multinode) dropped at the end. Exit status 0 when
every check holds; a JSON report on stdout.
"""

import argparse
import json
import os
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, 'fivenines_monitoring', 'tests'))
sys.path.insert(0, os.path.join(REPO, 'fivenines_monitoring', 'lib'))
from stub_server import StubServer  # noqa: E402
import node as fn_node  # noqa: E402

DB = 'fn_multinode'
MIN_SPACING = 55  # seconds between two pushes of one node (the pace is 60 s, received times jitter)


class Check:
    def __init__(self, args):
        self.args = args
        self.tmp = tempfile.mkdtemp(prefix='fn-multinode-')
        self.key = os.urandom(32).hex()
        self.stub = None
        self.nodes = {}
        self.sent = {'a': 0, 'b': 0}
        self.failures = []
        self.report = {}

    # -- helpers ---------------------------------------------------------
    def odoo_cmd(self, *extra):
        a = self.args
        cmd = shlex.split(a.odoo) + ['--addons-path=%s' % a.addons_path, '--db_host=%s' % a.db_host,
                                     '--db_port=%s' % a.db_port, '--db_user=%s' % a.db_user]
        if a.db_password:
            cmd.append('--db_password=%s' % a.db_password)
        return cmd + list(extra)

    def psql_env(self):
        env = dict(os.environ)
        if self.args.db_password:
            env['PGPASSWORD'] = self.args.db_password
        return env

    def dropdb(self):
        a = self.args
        subprocess.run(['dropdb', '-h', a.db_host, '-p', str(a.db_port), '-U', a.db_user, '--if-exists', DB],
                       env=self.psql_env(), capture_output=True)

    def serie(self):
        out = subprocess.run(self.odoo_cmd('--version'), capture_output=True, text=True).stdout
        return out.split()[-1] if out.strip() else ''

    def expect(self, ok, what):
        if not ok:
            self.failures.append(what)
        return ok

    # -- the nodes -------------------------------------------------------
    def start_node(self, name, http_port, crons):
        spool_dir = os.path.join(self.tmp, 'spool-%s' % name)
        os.makedirs(spool_dir, mode=0o700)
        env = dict(os.environ, FIVENINES_ENROLLMENT_KEY=self.key, FIVENINES_API_URL=self.stub.url,
                   FIVENINES_SPOOL_DIR=spool_dir)
        gevent_flag = '--longpolling-port' if self.major <= 16 else '--gevent-port'
        log = os.path.join(self.tmp, 'odoo-%s.log' % name)
        cmd = self.odoo_cmd('-d', DB, '--db-filter=^%s$' % DB, '--http-port=%d' % http_port,
                            '%s=%d' % (gevent_flag, http_port + 100), '--workers=2',
                            '--max-cron-threads=%d' % crons, '--limit-time-real=600',
                            '--logfile=%s' % log, '--log-level=info',
                            '--log-handler=odoo.addons.fivenines_monitoring:DEBUG')
        proc = subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True)
        self.nodes[name] = {'proc': proc, 'port': http_port, 'log': log, 'spool': spool_dir}
        deadline = time.time() + 120
        while time.time() < deadline:
            try:  # a bare TCP connect: an HTTP probe would be counted as a request
                socket.create_connection(('127.0.0.1', http_port), timeout=2).close()
                return
            except OSError:
                time.sleep(1)
        raise RuntimeError('node %s did not start' % name)

    def node_id(self, name):
        """The node_id the module derives for this node: its spool directory for
        the database (<spool>/<db>-<hash8>) on this machine."""
        node = self.nodes[name]
        if not node.get('node_id'):
            dirs = [d for d in os.listdir(node['spool']) if d.startswith(DB + '-')]
            if not dirs:
                return None
            node['node_id'] = fn_node.current_node_id(os.path.join(node['spool'], dirs[0]))
        return node['node_id']

    def requests(self, name, count):
        # one database behind --db-filter: no ?db= (it would redirect: two requests)
        url = 'http://127.0.0.1:%d/web/login' % self.nodes[name]['port']
        for _i in range(count):
            with urllib.request.urlopen(url, timeout=30) as r:
                r.read()
            self.sent[name] += 1

    def stop_nodes(self):
        # one SIGTERM to each master, like `docker stop` (a graceful stop: the
        # master sends SIGINT to its workers); never to the process group
        for node in self.nodes.values():
            if node['proc'].poll() is None:
                node['proc'].send_signal(signal.SIGTERM)
        for node in self.nodes.values():
            try:
                node['proc'].wait(90)
            except subprocess.TimeoutExpired:
                os.killpg(node['proc'].pid, signal.SIGKILL)
                node['proc'].wait()

    # -- the stub's view -------------------------------------------------
    def pushes(self, name=None):
        with self.stub.state.lock:
            pushes = list(self.stub.state.pushes)
        if name:
            node_id = self.node_id(name)
            pushes = [p for p in pushes if node_id and p['payload'].get('node_id') == node_id]
        return pushes

    def wait_for(self, what, predicate, timeout):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return True
            time.sleep(2)
        raise RuntimeError('timeout waiting for %s' % what)

    # -- the scenario ----------------------------------------------------
    def run(self):
        self.report['serie'] = serie = self.serie()
        self.major = int(serie.split('.')[0].split('~')[-1].replace('saas', '') or 0)
        self.dropdb()
        install = subprocess.run(self.odoo_cmd('-d', DB, '-i', 'fivenines_monitoring', '--stop-after-init',
                                               '--log-level=warn'), capture_output=True, text=True)
        if install.returncode:
            raise RuntimeError('install failed: %s' % install.stderr[-2000:])
        self.stub = StubServer([self.key], port=self.args.stub_port).start()
        base = self.args.base_port
        self.start_node('a', base, crons=1)
        self.start_node('b', base + 1, crons=0)
        # node A's scheduled action enrolls the database, then pushes full
        self.wait_for('the enrollment', lambda: self.pushes('a'), 240)
        # B's workers start their pusher with their first request
        self.requests('a', 1)
        self.requests('b', 1)
        warm = time.time() + 12  # a worker flushes its counters every 10 s
        self.wait_for('a push of each node after the warm-up', lambda: all(
            any(p['received_at'] > warm for p in self.pushes(n)) for n in ('a', 'b')), 180)
        t0 = max(min(p['received_at'] for p in self.pushes(n) if p['received_at'] > warm)
                 for n in ('a', 'b'))
        self.sent = {'a': 0, 'b': 0}
        for _batch in range(6):
            self.requests('a', 4)
            self.requests('b', 2)
            time.sleep(25)
        self.requests('a', 3)  # the tail: only the final push can carry it
        self.requests('b', 3)
        time.sleep(1)
        self.stop_nodes()
        self.verify(t0)

    def verify(self, t0):
        with self.stub.state.lock:
            schema_errors = list(self.stub.state.schema_errors)
            statuses = [r['status'] for r in self.stub.state.requests if r['path'] == 'collect']
        self.expect(not schema_errors, 'schema errors: %s' % schema_errors[:3])
        self.expect(all(s == 200 for s in statuses), 'collect statuses: %s' % sorted(set(statuses)))
        all_pushes = self.pushes()
        ids = {p['payload'].get('node_id') for p in all_pushes}
        self.expect(ids == {self.node_id('a'), self.node_id('b')},
                    'node ids: %s' % ids)
        keys = [(p['payload']['node_id'], p['payload']['stream_id'], p['payload']['seq']) for p in all_pushes]
        self.expect(len(keys) == len(set(keys)), 'a (node, stream, seq) accepted twice')
        self.expect(not any(p.get('held') for p in all_pushes), 'held pushes')
        report = {}
        for name in ('a', 'b'):
            pushes = sorted(self.pushes(name), key=lambda p: p['received_at'])
            after = [p for p in pushes if p['received_at'] > t0]
            kinds = [p['payload']['push_kind'] for p in after]
            counted = sum((p['payload']['http'] or {}).get('requests_total') or 0 for p in after)
            gaps = [round(b['received_at'] - a['received_at'], 1) for a, b in zip(pushes, pushes[1:])
                    if not b['payload'].get('final')]
            report[name] = {'node_id': self.node_id(name), 'pushes': len(pushes),
                            'after_t0': len(after), 'kinds': kinds, 'requests_sent': self.sent[name],
                            'requests_counted': counted, 'gaps': gaps,
                            'final': bool(pushes and pushes[-1]['payload'].get('final'))}
            self.expect(counted == self.sent[name],
                        'node %s counted %d requests, %d were made' % (name, counted, self.sent[name]))
            self.expect(not gaps or min(gaps) >= MIN_SPACING,
                        'node %s pushed twice within a minute: %s' % (name, gaps))
            self.expect(report[name]['final'], 'node %s: no final push' % name)
        self.expect(report['a']['kinds'].count('full') >= 2, 'node A: fewer than 2 full pushes')
        self.expect('full' not in report['b']['kinds'], 'node B (no cron) sent a full push')
        self.expect(report['b']['kinds'].count('node') >= 2, 'node B: fewer than 2 node pushes')
        self.report['nodes'] = report

    def cleanup(self):
        try:
            self.stop_nodes()
        except Exception:  # noqa: BLE001
            pass
        if self.stub:
            self.stub.stop()
        if not self.args.keep:
            self.dropdb()
            shutil.rmtree(self.tmp, True)
        else:
            self.report['tmp'] = self.tmp


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--odoo', required=True, help='the command that runs Odoo (odoo, or "python odoo-bin")')
    parser.add_argument('--addons-path', required=True)
    parser.add_argument('--db-host', default='localhost')
    parser.add_argument('--db-port', type=int, default=5432)
    parser.add_argument('--db-user', default=os.environ.get('USER', 'odoo'))
    parser.add_argument('--db-password', default=os.environ.get('PGPASSWORD'))
    parser.add_argument('--base-port', type=int, default=18170)
    parser.add_argument('--stub-port', type=int, default=18899)
    parser.add_argument('--keep', action='store_true', help='keep the database, the logs and the spools')
    args = parser.parse_args()
    check = Check(args)
    try:
        check.run()
    except Exception as e:  # noqa: BLE001
        check.failures.append('%s: %s' % (type(e).__name__, e))
        try:
            check.stop_nodes()
        except Exception:  # noqa: BLE001
            pass
    check.report['failures'] = check.failures
    if check.failures:
        # what each node logged about its pushes and its stop
        for name, node in check.nodes.items():
            try:
                with open(node['log'], errors='replace') as f:
                    lines = [line.rstrip() for line in f
                             if 'fivenines' in line or ' ERROR ' in line or 'Traceback' in line
                             or 'Stopping' in line or 'Exiting' in line]
                check.report.setdefault('logs', {})[name] = lines[-60:]
            except OSError:
                pass
    check.cleanup()
    print(json.dumps(check.report, indent=2))
    return 1 if check.failures else 0


if __name__ == '__main__':
    sys.exit(main())
