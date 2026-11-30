# Part of Fivenines Monitoring. License LGPL-3.
"""Contract revision 5: node pushes, full pushes, pacing, attempt, the final push."""

import hashlib
import json
import os
import subprocess
import sys
import time
from unittest.mock import patch

import psutil

from odoo.tests.common import TransactionCase, tagged

from ..lib import node as fn_node
from ..lib import spool
from ..models import fivenines_monitor as fm
from ..models.node_pusher import PUSHER, NodePusher
from .stub_server import load_schema, validate
from .test_push import FiveninesCase

NOT_OURS = 4194301  # a pid that cannot be ours (Odoo is pid 1 in Docker)
DATABASE_FIELDS = ('database', 'database_uuid', 'base_url', 'odoo_stage', 'urls', 'odoo_version',
                   'odoo_serie', 'odoo_version_info', 'edition', 'module_version', 'python_version')


@tagged('post_install', '-at_install', 'fivenines')
class TestNodePushes(FiveninesCase, TransactionCase):

    def setUp(self):
        super().setUp()
        self.addCleanup(PUSHER.context.pop, self.env.cr.dbname, None)

    # helpers
    def write_state(self, **values):
        state = self.state_file()
        state.update(values)
        spool.write_json_atomic(os.path.join(self.spool_dir, spool.STATE_FILE), state)

    def age_last_push(self, seconds, by_cron=None):
        """Make this node's last push `seconds` old (the pace, on the monotonic clock)."""
        stamp = fn_node.mono_stamp()
        stamp['mono'] -= seconds
        values = {'last_push': stamp}
        if by_cron is not None:
            values['last_push_cron'] = by_cron
        self.write_state(**values)

    def timer(self):
        return self.monitor._fn_run(trigger='timer')

    def collect_count(self):
        return len(self.stub_requests('collect'))

    def node_id(self):
        return fn_node.current_node_id(self.spool_dir)

    # tests
    def test_full_push_names_its_node(self):
        # Value: protects=the scheduled action's push is a revision 5 full push: push_kind full, the node_id of this spool, attempt 1, the database blocks with their PostgreSQL read time; fails_when=the server cannot key the push by node, or cannot order the database blocks; why_new=#22 (contract revision 5); seam=none; no_claim=other nodes
        out = self.run_push()
        self.assertEqual(out['result'], 'pushed', out)
        payload = self.last_payload()
        self.assertEqual(payload['push_kind'], 'full')
        self.assertEqual(payload['node_id'], self.node_id())
        self.assertRegex(payload['node_id'], r'^[0-9a-f]{32}$')
        self.assertEqual(payload['attempt'], 1)
        self.assertNotIn('final', payload)
        self.env.cr.execute('SELECT EXTRACT(EPOCH FROM clock_timestamp())')
        pg_now = float(self.env.cr.fetchone()[0])
        self.assertLess(abs(pg_now - payload['database_read_at']), 30)
        self.assertIsNotNone(payload['crons'])
        self.assertIsNotNone(payload['database'])
        for field in DATABASE_FIELDS:
            self.assertIn(field, payload['instance'])
        self.assertEqual(validate(payload, load_schema('push_payload.schema.json')), [])
        self.assertEqual(self.stub.state.schema_errors, [])

    def test_timer_push_is_a_node_push(self):
        # Value: protects=a node's timer push carries its own counters and gauges and the database's identity, and OMITS the database blocks (absent, never null); fails_when=every node re-reads the heavy database blocks every minute, or a node push says null for what it did not read; why_new=#22; seam=state.json pace moved back; no_claim=the thread that calls it
        self.run_push()
        self.fake_process_file(4242, 1700000000, requests_2xx=3)
        self.age_last_push(61, by_cron=False)
        out = self.timer()
        self.assertEqual(out['result'], 'pushed', out)
        payload = self.last_payload()
        self.assertEqual(payload['push_kind'], 'node')
        self.assertEqual(payload['node_id'], self.node_id())
        for block in ('crons', 'database', 'database_read_at'):
            self.assertNotIn(block, payload)
        for field in DATABASE_FIELDS:
            self.assertNotIn(field, payload['instance'])
        for field in ('instance_id', 'fingerprint', 'fingerprint_components', 'fingerprint_change',
                      'hostname', 'workers', 'max_cron_threads'):
            self.assertIn(field, payload['instance'])
        self.assertEqual(payload['http']['requests_total'], 3)
        self.assertEqual(validate(payload, load_schema('push_node.schema.json')), [])
        self.assertEqual(self.stub.state.schema_errors, [])

    def test_never_two_pushes_per_node_per_minute(self):
        # Value: protects=the pacing: the timer waits 60 s after this node's last push, 90 s after a push the scheduled action sent (it keeps its node); fails_when=a node pushes twice a minute, or its timer competes with the scheduled action; why_new=#22; seam=state.json pace moved back; no_claim=wall-clock steps (the monotonic clock is used)
        self.run_push()  # the scheduled action
        count = self.collect_count()
        self.assertEqual(self.timer()['result'], 'paced')
        self.age_last_push(70)
        self.assertEqual(self.timer()['result'], 'paced')  # the scheduled action keeps its node
        self.age_last_push(91)
        self.assertEqual(self.timer()['result'], 'pushed')
        self.assertEqual(self.collect_count(), count + 1)
        self.assertFalse(self.state_file()['last_push_cron'])
        self.age_last_push(50)
        self.assertEqual(self.timer()['result'], 'paced')
        self.age_last_push(61)
        self.assertEqual(self.timer()['result'], 'pushed')
        self.assertEqual(self.collect_count(), count + 2)

    def test_a_stamp_from_another_boot_reads_as_long_ago(self):
        # Value: protects=a state.json kept across a reboot (persistent /tmp) never silences a node: a monotonic stamp from another boot reads as long ago; fails_when=a reboot leaves a node silent until the clock catches up; why_new=#22; seam=boot id rewritten; no_claim=none
        self.run_push()
        self.write_state(last_push={'mono': time.monotonic(), 'boot': 'another-boot'}, last_push_cron=False)
        self.assertEqual(self.timer()['result'], 'pushed')

    def touch_timer(self):
        path = os.path.join(self.spool_dir, spool.PUSHER_LOCK)
        with open(path, 'a'):
            os.utime(path)

    def test_without_a_live_timer_the_scheduled_action_pushes(self):
        # Value: protects=the scheduled action hands the database blocks over only to a node whose timer runs (its pusher ticked lately); otherwise it pushes itself, the fallback (FIVENINES_NODE_PUSH=0, a node whose processes never counted); fails_when=the database blocks are handed to nobody and a minute of crons is lost; why_new=#22; seam=pusher.lock mtime; no_claim=none
        self.run_push()
        self.age_last_push(30, by_cron=True)
        count = self.collect_count()
        self.assertEqual(self.run_push(aged=False)['result'], 'pushed')
        self.assertEqual(self.collect_count(), count + 1)
        self.assertEqual(self.last_payload()['push_kind'], 'full')

    def test_the_scheduled_action_hands_the_database_blocks_over(self):
        # Value: protects=a scheduled action landing on a node that pushed less than 60 s ago, whose timer runs, reads the database blocks and hands them to the node's next push, which goes out full; fails_when=two pushes in a minute, or the database blocks of that minute are lost; why_new=#22; seam=state.json pace moved back, pusher.lock touched; no_claim=none
        self.run_push()
        self.age_last_push(61, by_cron=False)
        self.assertEqual(self.timer()['result'], 'pushed')
        count = self.collect_count()
        self.touch_timer()
        out = self.run_push(aged=False)
        self.assertEqual(out['result'], 'handed', out)
        self.assertEqual(self.collect_count(), count)
        self.assertTrue(os.path.exists(os.path.join(self.spool_dir, spool.HANDOVER_FILE)))
        self.age_last_push(61, by_cron=False)
        self.assertEqual(self.timer()['result'], 'pushed')
        payload = self.last_payload()
        self.assertEqual(payload['push_kind'], 'full')
        self.assertIsNotNone(payload['crons'])
        self.assertLessEqual(payload['database_read_at'], payload['sent_at'] + 30)
        self.assertEqual(validate(payload, load_schema('push_payload.schema.json')), [])
        self.assertFalse(os.path.exists(os.path.join(self.spool_dir, spool.HANDOVER_FILE)))

    def test_stale_handed_blocks_are_dropped(self):
        # Value: protects=handed database blocks older than 120 s on the node's monotonic clock are dropped, never sent (the module's freshness guarantee: the server never compares database_read_at with sent_at); fails_when=old crons states are sent as current; why_new=#22; seam=handover stamp moved back; no_claim=none
        self.run_push()
        self.age_last_push(61, by_cron=False)
        self.timer()
        self.touch_timer()
        self.assertEqual(self.run_push(aged=False)['result'], 'handed')
        path = os.path.join(self.spool_dir, spool.HANDOVER_FILE)
        doc = spool.read_json(path)
        doc['handed']['mono'] -= 121
        spool.write_json_atomic(path, doc)
        self.age_last_push(61, by_cron=False)
        self.assertEqual(self.timer()['result'], 'pushed')
        self.assertEqual(self.last_payload()['push_kind'], 'node')
        self.assertFalse(os.path.exists(path))

    def test_attempt_counts_the_resends_of_a_seq(self):
        # Value: protects=attempt is 1 on the first send of a (stream_id, seq) and grows on each resend, stored before the send; fails_when=the server cannot tell a resend with new counters from a duplicate (a resend after a clock step back); why_new=#22, fivenines_server#2631 edge 1; seam=stub failure injection; no_claim=none
        self.run_push()
        seq = self.last_payload()['seq']
        self.fail_next(503)
        self.assertEqual(self.run_push()['result'], 'push_failed')
        state = self.state_file()
        self.assertEqual((state['attempt'], state['attempt_seq']), (1, seq + 1))
        self.expire_backoff()
        self.assertEqual(self.run_push()['result'], 'pushed')
        payload = self.last_payload()
        self.assertEqual((payload['seq'], payload['attempt']), (seq + 1, 2))
        self.run_push()
        payload = self.last_payload()
        self.assertEqual((payload['seq'], payload['attempt']), (seq + 2, 1))

    def test_the_timer_leaves_the_talking_to_the_scheduled_action(self):
        # Value: protects=a node's timer sends nothing while the database is not enrolled, paused, pending, revoked, ignored, held for a key, a copy, or its push job is off: only the scheduled action talks to Fivenines then, as in revision 4; fails_when=N nodes multiply the checks, a timer pushes from a copy with the copied secret, or deactivating the job (neutralization) does not stop the timers; why_new=#22; seam=none; no_claim=none
        self.assertEqual(self.timer(), {'result': 'skipped', 'reason': 'not_enrolled'})
        self.run_push()
        base = self.collect_count()
        for state in ('pending', 'revoked', 'ignored', 'copy_needs_key', 'enrollment_refused'):
            fm.icp_set(self.icp, fm.P_STATUS, json.dumps({'state': state}))
            self.age_last_push(120, by_cron=False)
            self.assertEqual(self.timer(), {'result': 'skipped', 'reason': state})
        fm.icp_set(self.icp, fm.P_STATUS, False)
        fm.icp_set(self.icp, fm.P_PAUSED, True)
        self.assertEqual(self.timer(), {'result': 'skipped', 'reason': 'paused'})
        fm.icp_set(self.icp, fm.P_PAUSED, False)
        cron = self.monitor._fn_cron()
        cron.active = False
        self.assertEqual(self.timer(), {'result': 'skipped', 'reason': 'cron_inactive'})
        cron.active = True
        fm.icp_set(self.icp, 'database.uuid', 'copied-uuid')
        self.assertEqual(self.timer(), {'result': 'skipped', 'reason': 'copy'})
        self.assertEqual(self.collect_count(), base)
        self.assertEqual(len(self.stub_requests('enroll')), 1)

    def test_server_restart_is_per_node(self):
        # Value: protects=server_restart compares with THIS node's last acknowledged identity: another node's identity never reads as a restart, and the identities of the nodes are kept apart; fails_when=pushes alternating between nodes report a restart every time (the single fivenines.server_identity flips); why_new=#22; seam=fivenines.server_identity planted; no_claim=none
        self.run_push()
        other = '0' * 32
        stored = json.loads(fm.icp_get(self.icp, fm.P_SERVER))
        self.assertEqual(set(stored['nodes']), {self.node_id()})
        stored['nodes'] = {other: {'pid': NOT_OURS, 'started_at': 1.0, 'mode': 'prefork', 'at': 1}}
        fm.icp_set(self.icp, fm.P_SERVER, json.dumps(stored))
        self.run_push()
        self.assertEqual([e['type'] for e in self.last_payload()['events']
                          if e['type'] == 'server_restart'], [])
        stored = json.loads(fm.icp_get(self.icp, fm.P_SERVER))
        self.assertEqual(set(stored['nodes']), {other, self.node_id()})
        # this node restarted: its own previous identity differs
        stored['nodes'][self.node_id()]['pid'] = NOT_OURS
        fm.icp_set(self.icp, fm.P_SERVER, json.dumps(stored))
        self.run_push()
        self.assertIn('server_restart', [e['type'] for e in self.last_payload()['events']])

    def test_a_legacy_server_identity_still_compares(self):
        # Value: protects=the single identity a revision 4 module stored is read as this node's previous identity on the first revision 5 push (a real restart across the upgrade still shows); fails_when=the upgrade drops or invents a restart; why_new=#22; seam=fivenines.server_identity planted; no_claim=none
        self.run_push()
        server = self.monitor._fn_server_identity()
        fm.icp_set(self.icp, fm.P_SERVER, json.dumps(server, sort_keys=True))
        self.run_push()
        self.assertNotIn('server_restart', [e['type'] for e in self.last_payload()['events']])
        fm.icp_set(self.icp, fm.P_SERVER, json.dumps(dict(server, pid=NOT_OURS), sort_keys=True))
        self.run_push()
        self.assertIn('server_restart', [e['type'] for e in self.last_payload()['events']])

    def test_the_fingerprint_is_read_uncached(self):
        # Value: protects=the fingerprint parameters (web.base.url...) are read from the database, never from a process cache that a thread outside any request cannot refresh; fails_when=a pusher thread pushes the old URL after another worker changed it; why_new=#22 (server review); seam=a direct SQL write; no_claim=Odoo's own signaling
        fm.icp_get(self.icp, 'web.base.url')  # warm the ORM cache
        self.env.cr.execute("UPDATE ir_config_parameter SET value = 'https://moved.example.com' "
                            "WHERE key = 'web.base.url'")
        components, _digest = self.monitor._fn_fingerprint()
        self.assertEqual(components['base_url'], 'https://moved.example.com')

    def test_node_name_replaces_machine_id_and_hostname(self):
        # Value: protects=FIVENINES_NODE_NAME (or fivenines_node_name) names the node for two replicas that share the machine-id and the hostname; fails_when=the operator cannot split a collision; why_new=#22; seam=environment; no_claim=none
        with patch.dict(os.environ, {'FIVENINES_NODE_NAME': 'replica-2'}):
            self.run_push()
        self.assertEqual(self.last_payload()['node_id'],
                         fn_node.current_node_id(self.spool_dir, node_name='replica-2'))
        self.assertNotEqual(self.last_payload()['node_id'], self.node_id())

    def test_final_push_on_a_clean_stop(self):
        # Value: protects=a holder that stops cleanly, with no other counting process of its node alive, sends a last node push flagged final from what its last run kept in memory, without the database, and records the ack; fails_when=the server cannot tell a clean end from a crash, or the final push needs a database Odoo already closed; why_new=#22; seam=the holder's lock and context set by hand; no_claim=the signal delivery (tools/check_multinode.sh)
        self.run_push()
        self.assertIn(self.env.cr.dbname, PUSHER.context)
        self.fake_process_file(4243, 1700000000, requests_2xx=2)  # a dead worker's last counters
        seq = self.last_payload()['seq']
        out = PUSHER.final_push(self.env.cr.dbname, self.spool_dir, wait=0.2, budget=5.0)
        self.assertEqual(out['result'], 'pushed', out)
        payload = self.last_payload()
        self.assertTrue(payload['final'])
        self.assertEqual(payload['push_kind'], 'node')
        self.assertEqual(payload['seq'], seq + 1)
        self.assertEqual(payload['http']['requests_total'], 2)
        self.assertEqual(validate(payload, load_schema('push_node.schema.json')), [])
        self.assertEqual(self.state_file()['seq'], seq + 1)

    def test_no_final_push_while_another_process_of_the_node_lives(self):
        # Value: protects=a holder that exits while another counting process of its node is alive (a recycled worker handing over) sends nothing: the node goes on; fails_when=every worker recycle reads as the end of the node; why_new=#22; seam=a live child process with a spool file; no_claim=none
        self.run_push()
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        self.fake_process_file(child.pid, psutil.Process(child.pid).create_time(), requests_2xx=1)
        count = self.collect_count()
        out = PUSHER.final_push(self.env.cr.dbname, self.spool_dir, wait=0.3, budget=1.0)
        self.assertEqual(out['result'], 'not_stopping', out)
        self.assertEqual(self.collect_count(), count)

    def test_the_holder_keeps_a_final_context_without_pushing(self):
        # Value: protects=a holder whose node the scheduled action keeps (its timer never pushes) still has what its final push needs, read from the database without pushing, and nothing while paused; fails_when=the cron node of a split deployment never sends a final push; why_new=#22 (found by tools/check_multinode.py); seam=none; no_claim=none
        self.assertIsNone(self.monitor._fn_final_context())  # not enrolled
        self.run_push()
        PUSHER.keep(self.env.cr.dbname, None)
        context = self.monitor._fn_final_context()
        self.assertEqual(context['node_id'], self.node_id())
        self.assertEqual(context['secret'], fm.icp_get(self.icp, fm.P_SECRET))
        self.assertEqual(context['previous_server']['pid'], self.monitor._fn_server_identity()['pid'])
        PUSHER.keep(self.env.cr.dbname, context)
        out = PUSHER.final_push(self.env.cr.dbname, self.spool_dir, wait=0.1, budget=5.0)
        self.assertEqual(out['result'], 'pushed', out)
        self.assertTrue(self.last_payload()['final'])
        fm.icp_set(self.icp, fm.P_PAUSED, True)
        self.assertIsNone(self.monitor._fn_final_context())

    def test_no_final_push_without_a_pushing_run(self):
        # Value: protects=no final push from a process whose last run did not push (paused, pending, revoked...): nothing it kept is current; fails_when=a stopped node pushes for a database that is paused or not monitored; why_new=#22; seam=none; no_claim=none
        out = PUSHER.final_push(self.env.cr.dbname, self.spool_dir, wait=0.1, budget=1.0)
        self.assertEqual(out['result'], 'nothing_kept')
        self.run_push()
        fm.icp_set(self.icp, fm.P_PAUSED, True)
        self.run_push()
        out = PUSHER.final_push(self.env.cr.dbname, self.spool_dir, wait=0.1, budget=1.0)
        self.assertEqual(out['result'], 'nothing_kept')


@tagged('post_install', '-at_install', 'fivenines')
class TestNodePusher(TransactionCase):

    def test_one_holder_per_node_and_a_killed_holder_frees_it(self):
        # Value: protects=one process per node and database holds pusher.lock; a SIGKILLed holder leaves no lock behind (the kernel frees a flock); fails_when=two processes of a node push, or a crashed holder silences its node; why_new=#22; seam=a child process holding the lock; no_claim=the 10 s tick
        directory = self.tmp_dir()
        code = ('import fcntl, os, sys, time\n'
                'fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)\n'
                'fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n'
                'print("held", flush=True)\n'
                'time.sleep(60)\n')
        child = subprocess.Popen([sys.executable, '-c', code, os.path.join(directory, spool.PUSHER_LOCK)],
                                 stdout=subprocess.PIPE, text=True)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        self.assertEqual(child.stdout.readline().strip(), 'held')
        pusher = NodePusher()
        self.assertFalse(pusher.elect('db', directory))
        child.kill()
        child.wait()
        self.assertTrue(pusher.elect('db', directory))
        self.assertTrue(pusher.elect('db', directory))  # kept for the life of the process
        other = NodePusher()
        self.assertFalse(other.elect('db', directory))
        pusher.release_all()
        self.assertTrue(other.elect('db', directory))
        other.release_all()

    def test_the_tick_pushes_only_when_elected_and_due(self):
        # Value: protects=the timer tick runs a push only in the elected process and once the node's pace allows it, and marks the node's timer alive; fails_when=every process of a node runs pushes, the tick ignores the pace, or the scheduled action hands blocks to a dead timer; why_new=#22; seam=the run callable; no_claim=Odoo's registry
        from ..models import node_pusher
        directory = self.tmp_dir()
        calls, refreshes = [], []
        pusher = NodePusher()
        self.addCleanup(pusher.release_all)
        pusher.tick('db', directory, run=calls.append, refresh=refreshes.append)
        self.assertEqual(calls, ['db'])
        self.assertTrue(node_pusher.timer_alive(directory))  # the holder's tick says so
        os.utime(os.path.join(directory, spool.PUSHER_LOCK), (time.time() - 60, time.time() - 60))
        self.assertFalse(node_pusher.timer_alive(directory))
        stamp = fn_node.mono_stamp()
        spool.write_json_atomic(os.path.join(directory, spool.STATE_FILE),
                                {'last_push': stamp, 'last_push_cron': True})
        pusher.tick('db', directory, run=calls.append, refresh=refreshes.append)
        self.assertEqual(calls, ['db'])
        # not due (the scheduled action keeps the node): the holder refreshes
        # what its final push needs, once a minute
        self.assertEqual(refreshes, ['db'])
        pusher.keep('db', None)
        pusher.tick('db', directory, run=calls.append, refresh=refreshes.append)
        self.assertEqual(refreshes, ['db'])
        other = NodePusher()
        stamp['mono'] -= 91
        spool.write_json_atomic(os.path.join(directory, spool.STATE_FILE),
                                {'last_push': stamp, 'last_push_cron': True})
        other.tick('db', directory, run=calls.append, refresh=refreshes.append)  # not elected
        self.assertEqual(calls, ['db'])
        pusher.tick('db', directory, run=calls.append, refresh=refreshes.append)
        self.assertEqual(calls, ['db', 'db'])
        # a skipped run (not enrolled, paused...) idles the holder for a pace
        skipped = []
        pusher.tick('db', directory, run=lambda db: skipped.append(db) or {'result': 'skipped'})
        pusher.tick('db', directory, run=lambda db: skipped.append(db) or {'result': 'skipped'})
        self.assertEqual(skipped, ['db'])

    def test_disabled_in_tests_scripts_and_the_gevent_process(self):
        # Value: protects=the pusher thread only runs in a serving Odoo process: never in tests, --stop-after-init, a shell (no server), the prefork master or the gevent process, nor when FIVENINES_NODE_PUSH=0; fails_when=a module install or a test run pushes from a stray thread, or the master holds the lock before the fork; why_new=#22; seam=config and server object patched; no_claim=none
        from ..models import node_pusher

        class Prefork:
            pid = os.getpid()
        Prefork.__name__ = 'PreforkServer'

        class Threaded:
            pass
        Threaded.__name__ = 'ThreadedServer'
        cases = [
            ({}, Threaded(), False, True),
            ({'test_enable': True}, Threaded(), False, False),
            ({'stop_after_init': True}, Threaded(), False, False),
            ({}, None, False, False),
            ({}, Threaded(), True, False),
            ({}, Prefork(), False, False),
        ]
        for config, server, evented, expected in cases:
            self.assertEqual(node_pusher.enabled(config=dict({'test_enable': False, 'stop_after_init': False},
                                                             **config),
                                                 server=server, evented=evented, environ={}),
                             expected, (config, server, evented))
        self.assertFalse(node_pusher.enabled(config={'test_enable': False, 'stop_after_init': False},
                                             server=Threaded(), evented=False,
                                             environ={'FIVENINES_NODE_PUSH': '0'}))

    def test_the_gevent_process_flushes_every_2_seconds(self):
        # Value: protects=the gevent process (killed first on a graceful stop) flushes every 2 s, so a final push misses at most its last 2 s; fails_when=up to 10 s of long-polling counters are lost on every clean stop; why_new=#22 (server review); seam=none; no_claim=none
        from ..models import node_pusher
        self.assertEqual(node_pusher.flush_interval(evented=True), 2)
        self.assertEqual(node_pusher.flush_interval(evented=False), 10)

    def tmp_dir(self):
        import shutil
        import tempfile
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory, True)
        return spool.ensure_dir(os.path.join(directory, 'db'))  # a parent we own


@tagged('post_install', '-at_install', 'fivenines')
class TestStubRule1Nodes(TransactionCase):
    """The stub (the reference server) applies rule 1 per node, then per database."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from .stub_server import StubServer
        cls.key = 'k' * 64
        cls.stub = StubServer([cls.key]).start()

    @classmethod
    def tearDownClass(cls):
        cls.stub.stop()
        super().tearDownClass()

    def example(self, name):
        here = os.path.join(os.path.dirname(__file__), 'schemas', 'examples')
        with open(os.path.join(here, name), encoding='utf-8') as f:
            return json.load(f)

    def push(self, client, token, node, url, seq):
        body = self.example('push_rev5_node.json')
        components = dict(body['instance']['fingerprint_components'], base_url=url)
        body['instance']['fingerprint_components'] = components
        body['instance']['fingerprint'] = hashlib.sha256(
            json.dumps(components, sort_keys=True).encode()).hexdigest()
        body.update(node_id=node, stream_id=node[:16] + 's' * 16, seq=seq)
        return client.push(token, body)

    def test_several_live_nodes_converge(self):
        # Value: protects=with several live nodes a URL change is adopted once every live node pushed it (their pushes held meanwhile), and an old fingerprint still pushed after converge_after gives the new side a 409; one live node keeps revision 4's rule; fails_when=a PostgreSQL-level copy seen as an extra node takes production's URL, or a real multi-node URL change becomes a proposal; why_new=#22 (contract revision 5, rule 1); seam=converge_after set to 0; no_claim=the real server
        from ..lib import client as fn_client
        client = fn_client.Client(self.stub.url, 'test')
        enroll = self.example('enroll_with_key.json')
        body = self.example('push_rev5_node.json')
        enroll['instance']['fingerprint'] = body['instance']['fingerprint']
        enroll['instance']['fingerprint_components'] = body['instance']['fingerprint_components']
        result = client.enroll(self.key, enroll)
        self.assertTrue(result.accepted, result)
        token = result.data['token']
        a, b = 'a' * 32, 'b' * 32
        f1 = body['instance']['fingerprint_components']['base_url']
        self.assertEqual(self.push(client, token, a, f1, 1).status, 200)
        self.assertEqual(self.push(client, token, b, f1, 1).status, 200)
        # both nodes move: held, then adopted
        self.assertEqual(self.push(client, token, a, 'https://new.example.com', 2).status, 200)
        self.assertTrue(self.stub.state.pushes[-1]['held'])
        self.assertEqual(self.push(client, token, b, 'https://new.example.com', 2).status, 200)
        self.assertFalse(any(p['held'] for p in self.stub.state.pushes))
        inst = next(iter(self.stub.state.instances.values()))
        self.assertEqual(inst['fingerprint_components']['base_url'], 'https://new.example.com')
        # only node a moves (a copy seen as an extra node): b keeps the old one
        self.stub.state.converge_after = 0
        self.addCleanup(setattr, self.stub.state, 'converge_after', 300)
        self.assertEqual(self.push(client, token, a, 'https://copy.example.com', 3).status, 200)
        self.assertTrue(self.stub.state.pushes[-1]['held'])
        time.sleep(0.01)
        self.assertEqual(self.push(client, token, b, 'https://new.example.com', 3).status, 200)
        self.assertEqual(self.push(client, token, a, 'https://copy.example.com', 4).status, 409)
        self.assertEqual(inst['fingerprint_components']['base_url'], 'https://new.example.com')
        # a node never seen before cannot carry a change (a fleet wholly replaced
        # on a new URL is a proposal), even while the known nodes live
        self.assertEqual(self.push(client, token, 'c' * 32, 'https://fleet.example.com', 1).status, 409)
        # node b alone (a aged out): revision 4's rule, the instance's last 3
        # accepted pushes all from b's place
        inst['nodes'][a]['last_at'] = 0
        inst['url_change'] = None
        self.assertEqual(self.push(client, token, b, 'https://alone.example.com', 4).status, 409)
        for seq in (4, 5, 6):
            self.assertEqual(self.push(client, token, b, 'https://new.example.com', seq).status, 200)
        self.assertEqual(self.push(client, token, b, 'https://alone.example.com', 7).status, 200)
        self.assertEqual(inst['fingerprint_components']['base_url'], 'https://alone.example.com')
