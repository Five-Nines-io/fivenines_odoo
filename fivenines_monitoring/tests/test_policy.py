# Part of Fivenines Monitoring. License LGPL-3.
"""Contract revision 6: Fivenines decides whether error messages are sent (config.error_messages)."""

import subprocess

import psutil
from lxml import etree

from odoo.tests.common import TransactionCase, tagged

from ..models import fivenines_monitor as fm
from .test_push import FiveninesCase

LOCKED_NOTE = 'Turned off in Fivenines'


@tagged('post_install', '-at_install', 'fivenines')
class TestOrganizationPolicy(FiveninesCase, TransactionCase):

    def org(self, error_messages):
        """The config.error_messages the stub sends with every 2xx answer (None: no config)."""
        self.stub.state.config = None if error_messages is None else {'error_messages': error_messages}

    def push_with_errors(self, count=2):
        """A push that carries one error group from a live process."""
        if not hasattr(self, '_child'):
            self._child = subprocess.Popen(['sleep', '60'])
            self.addCleanup(self._child.wait)
            self.addCleanup(self._child.kill)
            self._started = psutil.Process(self._child.pid).create_time()
            self._errors = 0
        self._errors += count
        self.fake_process_file(self._child.pid, self._started, errors=self._errors)
        out = self.run_push()
        self.assertEqual(out['result'], 'pushed', out)
        return self.last_payload()['logs']

    def assertTextsSent(self, logs, sent):
        group = logs['fingerprints'][0]
        self.assertEqual(logs['messages'], 'on' if sent else 'off')
        if sent:
            self.assertEqual(group['last_message'], 'boom for order SO042')
            self.assertIn('ValueError', group['last_traceback'])
        else:
            self.assertIsNone(group['last_message'])
            self.assertIsNone(group['last_traceback'])
        self.assertTrue(group['last_seen_at'])

    def test_no_text_before_the_organization_says_so(self):
        # Value: protects=a fresh install, before any answer of Fivenines carried config.error_messages, sends no message text: groups and counts only (the new default, off until the organization turns them on); fails_when=a new database sends customer data before its organization chose; why_new=founder decision 2026-12-07 (360ERP); seam=the stub sends no config (a server before revision 6); no_claim=credential masking (test_lib)
        self.org(None)
        self.run_push()
        self.assertTextsSent(self.push_with_errors(), sent=False)
        self.assertIsNone(fm.icp_get(self.icp, fm.P_CONFIG_MESSAGES))
        settings = self.env['res.config.settings'].create({})
        self.assertFalse(settings.fivenines_send_error_messages)
        self.assertTrue(settings.fivenines_messages_locked)

    def test_organization_off_wins_and_locks_the_switch(self):
        # Value: protects=when the organization says off, no text is sent whatever the database's switch says, the switch reads off and is locked with the note, and saving the settings never rewrites the database's own choice; fails_when=a database administrator can send texts their organization refused, or the lock forgets the database's choice for when the organization turns them on; why_new=founder decision 2026-12-07; seam=none; no_claim=the web client's rendering
        self.org(False)
        self.run_push()
        self.assertEqual(fm.icp_get(self.icp, fm.P_CONFIG_MESSAGES), 'off')
        self.assertTextsSent(self.push_with_errors(), sent=False)
        settings = self.env['res.config.settings'].create({})
        self.assertFalse(settings.fivenines_send_error_messages)
        self.assertTrue(settings.fivenines_messages_locked)
        self.assertEqual(settings.fivenines_messages_note, LOCKED_NOTE)
        settings = self.env['res.config.settings'].create({'fivenines_send_error_messages': True})
        settings.set_values()
        self.assertIsNone(fm.icp_get(self.icp, fm.P_MESSAGES_OFF), 'the database switch is untouched')
        self.assertTextsSent(self.push_with_errors(), sent=False)

    def test_organization_on_the_database_switch_works_default_on(self):
        # Value: protects=once the organization allows messages, the database's own switch works as before and defaults to on: texts are sent until a database administrator turns them off; fails_when=an allowed organization still gets no texts, or the database switch stops working; why_new=founder decision 2026-12-07 (#6 kept per database); seam=none; no_claim=none
        self.org(True)
        self.run_push()
        self.assertEqual(fm.icp_get(self.icp, fm.P_CONFIG_MESSAGES), 'on')
        fresh = self.env['res.config.settings'].create({})
        self.assertTrue(fresh.fivenines_send_error_messages, 'on by default once allowed')
        self.assertFalse(fresh.fivenines_messages_locked)
        self.assertFalse(fresh.fivenines_messages_note)
        self.assertTextsSent(self.push_with_errors(), sent=True)
        settings = self.env['res.config.settings'].create({'fivenines_send_error_messages': False})
        settings.set_values()
        self.assertFalse(self.env['res.config.settings'].create({}).fivenines_send_error_messages)
        self.assertTextsSent(self.push_with_errors(), sent=False)

    def test_config_follows_every_answer(self):
        # Value: protects=config.error_messages is read from every 2xx answer (enroll, collect, the paused heartbeat) and stored only when it changes; an answer without config, or with one the module cannot read, keeps the last stored value; fails_when=an organization turning messages off is not followed by its databases, or a server or proxy answer without the field turns them back on; why_new=founder decision 2026-12-07 (contract revision 6); seam=the stub's config changed between runs; no_claim=none
        self.org(True)
        self.run_push()
        self.assertTextsSent(self.push_with_errors(), sent=True)
        self.org(False)
        self.run_push()  # built while allowed; its answer says off
        self.assertEqual(fm.icp_get(self.icp, fm.P_CONFIG_MESSAGES), 'off')
        self.assertTextsSent(self.push_with_errors(), sent=False)
        self.org(None)
        self.run_push()
        self.assertEqual(fm.icp_get(self.icp, fm.P_CONFIG_MESSAGES), 'off', 'no config: the last stored value stands')
        for junk in ({'error_messages': 'yes'}, {'error_messages': None}, 'on', ['x']):
            self.stub.state.config = junk
            self.run_push()
            self.assertEqual(fm.icp_get(self.icp, fm.P_CONFIG_MESSAGES), 'off', junk)
        # the paused heartbeat's answer too
        fm.icp_set(self.icp, fm.P_PAUSED, True)
        self.org(True)
        out = self.run_push(trigger='manual', force=True)
        self.assertEqual(out.get('heartbeat'), 'sent', out)
        self.assertEqual(fm.icp_get(self.icp, fm.P_CONFIG_MESSAGES), 'on')

    def test_a_pending_answer_carries_config(self):
        # Value: protects=the config of a 202 (waiting for approval) answer is stored too, so a database accepted later starts with its organization's choice; fails_when=only monitored databases learn the policy; why_new=founder decision 2026-12-07; seam=the stub's approval policy for new databases; no_claim=none
        self.stub.state.new_policy = 'pending'
        self.org(True)
        out = self.run_push()
        self.assertEqual(out['result'], 'pending', out)
        self.assertEqual(fm.icp_get(self.icp, fm.P_CONFIG_MESSAGES), 'on')

    def test_the_settings_form_locks_the_switch(self):
        # Value: protects=the settings form makes "Send error messages" read-only and shows the note while the organization has not allowed messages, on every Odoo version (attrs on 16, expressions from 17); fails_when=the switch looks editable on a database whose organization said off; why_new=founder decision 2026-12-07; seam=none; no_claim=the browser's rendering
        view = self.env.ref('fivenines_monitoring.fivenines_settings_view_form')
        arch = etree.fromstring(self.env['res.config.settings'].get_view(view.id, 'form')['arch'])
        switch = arch.xpath("//field[@name='fivenines_send_error_messages']")[0]
        note = arch.xpath("//field[@name='fivenines_messages_note']")
        self.assertTrue(note, 'the note is in the form')
        self.assertIn('fivenines_messages_locked', ' '.join(switch.attrib.values()))
        self.assertIn('fivenines_messages_locked', ' '.join(note[0].attrib.values()))

    def test_the_lock_fields_have_dependencies(self):
        # Value: protects=the lock and the note are computed for a new settings record on Odoo 16, whose form gets a field's value through its dependencies (without any, the switch looked editable and the note stayed hidden); fails_when=the depends is dropped and Odoo 16's form loses the lock; why_new=regression (seen on an Odoo 16 screenshot while building 1.9); seam=none; no_claim=the web client
        model = self.env['res.config.settings']
        for name in ('fivenines_messages_locked', 'fivenines_messages_note'):
            compute = getattr(type(model), model._fields[name].compute)
            self.assertTrue(getattr(compute, '_depends', None), name)  # set by @api.depends
