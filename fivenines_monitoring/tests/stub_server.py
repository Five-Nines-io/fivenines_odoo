#!/usr/bin/env python3
# Part of Fivenines Monitoring. License LGPL-3.
"""A stub of the Fivenines Odoo API (docs/api-contract.md), standard library only.

Used by the module's tests (in-process, random port) and for end-to-end checks:

    python3 stub_server.py --port 8899 --enrollment-key <64 hex chars> [--log-file pushes.jsonl]

Then point the module at it: fivenines_api_url = http://127.0.0.1:8899

Contract endpoints:
    POST /odoo/v1/enroll    Authorization: Bearer <enrollment key>
    POST /odoo/v1/collect   Authorization: Bearer <instance token>

Test-only endpoints (loopback clients only, never part of the contract):
    GET  /_stub/state                  instances and last payloads (no secret)
    POST /_stub/revoke   {"instance_id": "..."}     revoke one instance token
    POST /_stub/revoke_key {"key": "..."}           revoke an enrollment key
    POST /_stub/fail     {"status": 503, "count": 2, "path": "collect"}
    POST /_stub/accept   {"instance_id": "..."}     Monitor a pending database
    POST /_stub/disable  {"instance_id": "...", "disabled": true}  disable one (403)
    POST /_stub/ignore   {"instance_id": "..."}     Ignore it (final)
    POST /_stub/policy   {"new": "monitored"|"pending", "retry_after": 900,
                          "error_messages": true|false|null}
                         how a first enrollment with a key lands (copies are
                         always pending), the pending check interval, and the
                         organization's error messages policy sent with every
                         2xx answer (revision 6; null: none sent)
    POST /_stub/reset
"""

import argparse
import gzip
import json
import os
import re
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
SCHEMA_DIR = os.path.join(HERE, 'schemas')
MAX_BODY = 2 * 1024 * 1024


# ---------------------------------------------------------------------------
# a minimal JSON Schema validator (the subset our schemas use)
# ---------------------------------------------------------------------------
_TYPES = {
    'object': dict, 'array': list, 'string': str, 'boolean': bool,
    'integer': int, 'number': (int, float), 'null': type(None),
}


def validate(value, schema, path='$'):
    """List of error strings (empty = valid)."""
    errors = []
    types = schema.get('type')
    if types:
        types = types if isinstance(types, list) else [types]
        ok = False
        for t in types:
            py = _TYPES[t]
            if isinstance(value, bool) and t in ('integer', 'number'):
                continue
            if isinstance(value, py):
                ok = True
                break
        if not ok:
            return ['%s: expected %s, got %s' % (path, '/'.join(types), type(value).__name__)]
    if 'enum' in schema and value not in schema['enum']:
        errors.append('%s: %r not in %r' % (path, value, schema['enum']))
    if 'const' in schema and value != schema['const']:
        errors.append('%s: %r is not %r' % (path, value, schema['const']))
    if 'if' in schema and not validate(value, schema['if'], path):
        errors.extend(validate(value, schema.get('then', {}), path))
    elif 'if' in schema:
        errors.extend(validate(value, schema.get('else', {}), path))
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if 'minimum' in schema and value < schema['minimum']:
            errors.append('%s: %r < minimum %r' % (path, value, schema['minimum']))
        if 'maximum' in schema and value > schema['maximum']:
            errors.append('%s: %r > maximum %r' % (path, value, schema['maximum']))
    if isinstance(value, str):
        if 'maxLength' in schema and len(value) > schema['maxLength']:
            errors.append('%s: longer than %d' % (path, schema['maxLength']))
        if 'minLength' in schema and len(value) < schema['minLength']:
            errors.append('%s: shorter than %d' % (path, schema['minLength']))
        if 'pattern' in schema and not re.search(schema['pattern'], value):
            errors.append('%s: does not match %s' % (path, schema['pattern']))
    if isinstance(value, dict):
        for key in schema.get('required', []):
            if key not in value:
                errors.append('%s: missing %r' % (path, key))
        for key, needed in schema.get('dependentRequired', {}).items():
            if key in value:
                errors.extend('%s: %r needs %r' % (path, key, k) for k in needed if k not in value)
        props = schema.get('properties', {})
        for key, sub in props.items():
            if key in value:
                errors.extend(validate(value[key], sub, '%s.%s' % (path, key)))
        extra = schema.get('additionalProperties', True)
        if isinstance(extra, dict):
            for key, v in value.items():
                if key not in props:
                    errors.extend(validate(v, extra, '%s.%s' % (path, key)))
        elif extra is False:
            for key in value:
                if key not in props:
                    errors.append('%s: unexpected %r' % (path, key))
    if isinstance(value, list):
        if 'maxItems' in schema and len(value) > schema['maxItems']:
            errors.append('%s: more than %d items' % (path, schema['maxItems']))
        if 'items' in schema:
            for i, item in enumerate(value):
                errors.extend(validate(item, schema['items'], '%s[%d]' % (path, i)))
    return errors


def load_schema(name):
    try:
        with open(os.path.join(SCHEMA_DIR, name)) as f:
            return json.load(f)
    except OSError:
        return None


# ---------------------------------------------------------------------------
# state
# ---------------------------------------------------------------------------
class StubState:
    def __init__(self, enrollment_keys=(), log_file=None):
        self.lock = threading.Lock()
        self.enrollment_keys = {k: {'revoked': False} for k in enrollment_keys}
        self.instances = {}      # instance_id -> dict
        self.tokens = {}         # token -> instance_id
        self.pushes = []         # accepted payloads (all instances)
        self.requests = []       # (path, status, instance_id) log
        self.failures = []       # injected failures
        self.new_policy = 'monitored'   # how a first enrollment with a key lands
        self.retry_after = 900          # pending check interval sent to the module
        self.log_file = log_file
        self.enroll_schema = load_schema('enroll_request.schema.json')
        self.push_schema = load_schema('push_payload.schema.json')
        self.node_schema = load_schema('push_node.schema.json')  # revision 5 node pushes
        self.heartbeat_schema = load_schema('heartbeat.schema.json')
        self.heartbeats = []
        self.enroll_bodies = []
        self.converge_after = 300  # rule 1 under several nodes: an old fingerprint after this -> 409
        # revision 6: the organization's policy sent with every 2xx answer of
        # /enroll and /collect; None sends none (a server before revision 6)
        self.policy = None
        self.schema_errors = []

    def public(self):
        with self.lock:
            return {
                'instances': [
                    {k: v for k, v in inst.items() if k != 'token'}
                    for inst in self.instances.values()
                ],
                'push_count': len(self.pushes),
                'requests': list(self.requests[-200:]),
                'schema_errors': list(self.schema_errors[-50:]),
                'last_pushes': self.pushes[-5:],
            }


COPY_COMPONENTS = ('database', 'database_uuid', 'odoo_stage', 'neutralized')
STABLE_PUSHES = 3  # contract s5 rule 1
NODE_LIVE = 600     # contract s5: a node ages out after 10 minutes without a push
COPY_REASONS = ('fingerprint_changed', 'conflict')  # contract s3: always pending


def _copy_components(components):
    components = components or {}
    return tuple(components.get(k) or None for k in COPY_COMPONENTS)


def _valid_unicode(value):
    """False when any string (keys too) holds a lone surrogate."""
    if isinstance(value, str):
        try:
            value.encode('utf-8')
        except UnicodeEncodeError:
            return False
        return True
    if isinstance(value, dict):
        return all(_valid_unicode(k) and _valid_unicode(v) for k, v in value.items())
    if isinstance(value, list):
        return all(_valid_unicode(v) for v in value)
    return True


def _bearer(headers):
    value = headers.get('Authorization') or ''
    parts = value.split()
    if len(parts) == 2 and parts[0].lower() == 'bearer':
        return parts[1]
    return None


class Handler(BaseHTTPRequestHandler):
    server_version = 'FiveninesStub/1'
    state = None  # set on the subclass made by make_server()

    def log_message(self, fmt, *args):  # one short line, never a header
        if self.server.verbose:
            sys.stderr.write('stub: %s %s\n' % (self.address_string(), fmt % args))

    # -- helpers -------------------------------------------------------
    def _send(self, status, body, headers=None):
        policy = self.state.policy if self.state else None
        if (policy is not None and 200 <= status < 300 and isinstance(body, dict)
                and self.path.startswith('/odoo/v1/')):
            # contract revision 6: the organization's policy rides on every
            # 2xx answer of /enroll and /collect
            body = dict(body, policy=policy)
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        length = int(self.headers.get('Content-Length') or 0)
        if length > MAX_BODY:
            return None, 413
        raw = self.rfile.read(length) if length else b''
        if self.headers.get('Content-Encoding') == 'gzip':
            try:
                raw = gzip.decompress(raw)
            except OSError:
                return None, 400
            if len(raw) > MAX_BODY:
                return None, 413
        try:
            body = json.loads(raw or b'{}')
        except ValueError:
            return None, 400
        if not _valid_unicode(body):
            # like the server (contract s2): an escaped lone surrogate is a
            # malformed body, never repaired
            return None, 400
        return body, None

    def _injected(self, path):
        st = self.state
        with st.lock:
            for f in st.failures:
                if f['count'] > 0 and f.get('path') in (None, path):
                    f['count'] -= 1
                    return f
        return None

    def _record(self, path, status, instance_id=None):
        with self.state.lock:
            self.state.requests.append({'at': time.time(), 'path': path, 'status': status,
                                        'instance_id': instance_id})

    # -- routing -------------------------------------------------------
    def do_GET(self):
        if self.path == '/_stub/state' and self._loopback():
            return self._send(200, self.state.public())
        self._send(404, {'status': 'error', 'message': 'not found'})

    def do_POST(self):
        if self.path.startswith('/_stub/'):
            return self._admin()
        if self.path == '/odoo/v1/enroll':
            return self._enroll()
        if self.path == '/odoo/v1/collect':
            return self._collect()
        self._send(404, {'status': 'error', 'message': 'not found'})

    def _loopback(self):
        return self.client_address[0] in ('127.0.0.1', '::1')

    def _admin(self):
        if not self._loopback():
            return self._send(403, {'status': 'error', 'message': 'loopback only'})
        body, err = self._body()
        body = body or {}
        st = self.state
        with st.lock:
            if self.path == '/_stub/revoke':
                inst = st.instances.get(str(body.get('instance_id')))
                if not inst:
                    return self._send(404, {'status': 'error', 'message': 'no such instance'})
                inst['revoked'] = True
            elif self.path == '/_stub/revoke_key':
                if body.get('key') in st.enrollment_keys:
                    st.enrollment_keys[body['key']]['revoked'] = True
            elif self.path == '/_stub/add_key':
                st.enrollment_keys[body['key']] = {'revoked': False}
            elif self.path == '/_stub/fail':
                st.failures.append({'status': int(body.get('status', 503)),
                                    'count': int(body.get('count', 1)),
                                    'path': body.get('path'),
                                    'retry_after': body.get('retry_after'),
                                    'delay': float(body.get('delay', 0))})
            elif self.path == '/_stub/disable':
                inst = st.instances.get(str(body.get('instance_id')))
                if not inst:
                    return self._send(404, {'status': 'error', 'message': 'no such instance'})
                inst['disabled'] = bool(body.get('disabled', True))
            elif self.path in ('/_stub/accept', '/_stub/ignore'):
                inst = st.instances.get(str(body.get('instance_id')))
                if not inst:
                    return self._send(404, {'status': 'error', 'message': 'no such instance'})
                inst['state'] = 'monitored' if self.path == '/_stub/accept' else 'ignored'
            elif self.path == '/_stub/policy':
                st.new_policy = body.get('new', st.new_policy)
                st.retry_after = int(body.get('retry_after', st.retry_after))
                if 'error_messages' in body:  # revision 6; null: send no policy
                    st.policy = (None if body['error_messages'] is None
                                 else {'error_messages': bool(body['error_messages'])})
            elif self.path == '/_stub/reset':
                st.instances.clear()
                st.tokens.clear()
                st.pushes.clear()
                st.heartbeats.clear()
                st.enroll_bodies.clear()
                st.requests.clear()
                st.failures.clear()
                st.schema_errors.clear()
                st.new_policy = 'monitored'
                st.policy = None
                st.retry_after = 900
            else:
                return self._send(404, {'status': 'error', 'message': 'not found'})
        self._send(200, {'status': 'ok'})

    def _maybe_fail(self, path):
        f = self._injected(path)
        if not f:
            return False
        if f.get('delay'):
            time.sleep(f['delay'])
        headers = {'Retry-After': str(f['retry_after'])} if f.get('retry_after') else None
        self._record(path, f['status'])
        self._send(f['status'], {'status': 'error', 'message': 'injected failure'}, headers)
        return True

    def _new_instance(self, body, state, previous=None):
        """Create a database record (caller holds the lock)."""
        st = self.state
        inst = body['instance']
        instance_id = 'odi_%s' % secrets.token_hex(6)
        token = secrets.token_hex(32)
        name = '%s (%s)' % (inst.get('database'), inst.get('base_url'))
        if previous:
            name = 'Copy of %s: %s' % (previous['name'], name)
        st.instances[instance_id] = {
            'instance_id': instance_id,
            'token': token,
            'state': state,
            'fingerprint': inst['fingerprint'],
            'fingerprint_components': inst.get('fingerprint_components'),
            'urls': inst.get('urls'),
            'name': name,
            'reason': body.get('reason'),
            'credential': body.get('credential'),
            'changed': body.get('changed'),
            'previous_instance_id': body.get('previous_instance_id'),
            'copy_of': previous['instance_id'] if previous else None,
            'enrolled_at': time.time(),
            'revoked': False,
            'disabled': False,
            'last_push_at': None,
            'last_identity': None,
            'recent_places': [],  # (identity, stream_id) of the last accepted pushes
            # revision 5: per node_id ('' = revision 4 pushes) its last push time;
            # a URL change pending convergence
            'nodes': {},
            'url_change': None,
            'push_count': 0,
            'pending_checks': 0,
            'last_payload': None,
        }
        st.tokens[token] = instance_id
        return st.instances[instance_id]

    def _enroll_answer(self, inst, created):
        st = self.state
        if inst['state'] == 'ignored':
            self._record('enroll', 410, inst['instance_id'])
            return self._send(410, {'status': 'error', 'code': 'ignored', 'name': inst['name'],
                                    'message': 'This database is ignored in Fivenines'})
        pending = inst['state'] == 'pending'
        code = 202 if pending else (201 if created else 200)
        body = {'status': 'pending' if pending else 'ok', 'state': inst['state'],
                'instance_id': inst['instance_id'], 'token': inst['token'], 'name': inst['name']}
        if pending:
            body['retry_after'] = st.retry_after
        self._record('enroll', code, inst['instance_id'])
        return self._send(code, body)

    def _enroll(self):
        """Contract s3. Bearer = an enrollment key, or the secret a copy carries."""
        if self._maybe_fail('enroll'):
            return
        st = self.state
        credential = _bearer(self.headers)
        body, err = self._body()
        if err:
            self._record('enroll', err)
            return self._send(err, {'status': 'error', 'message': 'invalid body'})
        with st.lock:
            st.enroll_bodies.append(body)
        errors = validate(body, st.enroll_schema) if st.enroll_schema else []
        if errors:
            with st.lock:
                st.schema_errors.append({'path': 'enroll', 'errors': errors[:20]})
            self._record('enroll', 422)
            return self._send(422, {'status': 'error', 'message': 'invalid payload',
                                    'errors': errors[:20]})
        fingerprint = body['instance']['fingerprint']
        with st.lock:
            if body.get('credential') == 'instance_secret':
                known = st.instances.get(st.tokens.get(credential))
                if not known or known['revoked']:
                    status = 401
                elif known.get('disabled'):
                    status = 403  # the secret's own database is disabled (contract s3)
                elif known.get('state') == 'ignored':
                    # an ignored database's secret: 410 whatever it announces, and
                    # nothing opens. Ignore is final for that database and for
                    # what is copied from it (contract s3, no spam chains)
                    status = 'same'
                elif known['fingerprint'] == fingerprint and body.get('reason') != 'conflict':
                    status = 'same'   # the secret's own database, unchanged
                    # (after a 409 the server already decided: always a copy)
                else:
                    # a copy of a known database (same organization): proposed,
                    # never pushed as the original. Ignore is final for that
                    # copy: the same copy announcing itself again stays ignored.
                    # "the same copy": same copy components (not base_url, which an
                    # admin login rewrites), like the module's hold (contract s3).
                    # A 409 copy differs from the original by its place only, so
                    # it is the same copy only with the same full fingerprint.
                    conflict = body.get('reason') == 'conflict'
                    mine = _copy_components(body['instance'].get('fingerprint_components'))
                    for other in st.instances.values():
                        same = (other['fingerprint'] == fingerprint if conflict else
                                _copy_components(other.get('fingerprint_components')) == mine)
                        if other.get('copy_of') == known['instance_id'] and same:
                            inst, created = other, False
                            break
                    else:
                        inst, created = self._new_instance(body, 'pending', previous=known), True
                    # an ACCEPTED copy announcing itself again with the copied
                    # secret: 409, whatever its silence. It never gets its own
                    # secret back and never takes over (contract s3).
                    status = 'accepted_copy' if not created and inst['state'] == 'monitored' else None
            else:
                entry = st.enrollment_keys.get(credential)
                if not entry or entry['revoked']:
                    status = 401
                elif body.get('reason') in COPY_REASONS:
                    # contract s3: a copy is proposed, never added, even with a
                    # (possibly server-wide) key: pending, linked to the database
                    # it was copied from when that one is in the key's organization
                    # (the stub has one organization)
                    previous = st.instances.get(body.get('previous_instance_id') or '')
                    inst, created, status = self._new_instance(body, 'pending', previous=previous), True, None
                else:
                    inst, created, status = self._new_instance(body, st.new_policy), True, None
        if status == 403:
            self._record('enroll', 403)
            return self._send(403, {'status': 'error', 'message': 'This database is disabled'})
        if status == 'accepted_copy':
            self._record('enroll', 409, inst['instance_id'])
            return self._send(409, {'status': 'error',
                                    'message': 'This copy is already monitored in Fivenines'})
        if status == 401:
            self._record('enroll', 401)
            return self._send(401, {'status': 'error', 'message': 'Invalid credential'})
        if status == 'same':
            return self._enroll_answer(known, False)
        return self._enroll_answer(inst, created)

    def _collect(self):
        if self._maybe_fail('collect'):
            return
        st = self.state
        token = _bearer(self.headers)
        body, err = self._body()
        with st.lock:
            instance_id = st.tokens.get(token)
            inst = st.instances.get(instance_id)
        if not inst or inst['revoked']:
            self._record('collect', 401, instance_id)
            return self._send(401, {'status': 'error', 'message': 'Invalid instance token'})
        if inst.get('disabled'):
            self._record('collect', 403, instance_id)
            return self._send(403, {'status': 'error', 'message': 'This database is disabled'})
        if err:
            self._record('collect', err, instance_id)
            return self._send(err, {'status': 'error', 'message': 'invalid body'})
        if inst.get('state') == 'ignored':
            self._record('collect', 410, instance_id)
            return self._send(410, {'status': 'error', 'code': 'ignored', 'name': inst['name'],
                                    'message': 'This database is ignored in Fivenines'})
        heartbeat = isinstance(body, dict) and body.get('kind') == 'heartbeat'
        node_push = isinstance(body, dict) and body.get('push_kind') == 'node'
        schema = st.heartbeat_schema if heartbeat else st.node_schema if node_push else st.push_schema
        errors = validate(body, schema) if schema else []
        if errors:
            with st.lock:
                st.schema_errors.append({'path': 'collect', 'errors': errors[:20]})
            self._record('collect', 422, instance_id)
            return self._send(422, {'status': 'error', 'message': 'invalid payload',
                                    'errors': errors[:20]})
        if heartbeat:
            with st.lock:
                st.heartbeats.append({'instance_id': instance_id, 'received_at': time.time(),
                                      'body': body})
        if inst.get('state') == 'pending':
            # waiting for approval: nothing is stored
            with st.lock:
                inst['pending_checks'] += 1
            self._record('collect', 202, instance_id)
            return self._send(202, {'status': 'pending', 'state': 'pending', 'name': inst['name'],
                                    'retry_after': st.retry_after})
        now = time.time()
        if heartbeat and (_copy_components(body['instance'].get('fingerprint_components'))
                          != _copy_components(inst.get('fingerprint_components'))):
            # contract s4: a heartbeat from other copy components (a copy
            # carrying this secret) is answered 200 but not recorded
            self._record('collect', 200, instance_id)
            return self._send(200, {'status': 'ok', 'state': 'paused'})
        if heartbeat:
            # contract s4: paused, no metrics. No 409 rule, no fingerprint
            # adoption, no counters: only "paused, last heard at".
            with st.lock:
                inst['paused_at'] = now
                inst['paused_since'] = body['paused_since']
                inst['heartbeat_every'] = body['every_seconds']
            self._record('collect', 200, instance_id)
            return self._send(200, {'status': 'ok', 'state': 'paused'})
        fingerprint = body['instance']['fingerprint']
        process = body.get('process') or {}
        identity = (body['instance'].get('hostname'), process.get('pid'), process.get('started_at'))
        place = [list(identity), body.get('stream_id')]
        node = body.get('node_id') or ''  # '' = a revision 4 push (node null)
        with st.lock:
            status, held = self._rule_1(inst, node, fingerprint, place, body, now)
            if status is None:
                inst['recent_places'] = (inst['recent_places'] + [place])[-STABLE_PUSHES:]
                inst['nodes'][node] = {'last_at': now}
                inst['last_identity'] = identity
                inst['last_push_at'] = now
                inst['push_count'] += 1
                inst['last_payload'] = body
                # counters of a push held while a URL change is pending count
                # only once it is adopted (never on a 409): 'held' says so
                st.pushes.append({'instance_id': instance_id, 'received_at': now, 'payload': body,
                                  'held': held})
                if len(st.pushes) > 500:
                    del st.pushes[:100]
        if status == 409:
            self._record('collect', 409, instance_id)
            return self._send(409, {'status': 'error',
                                    'message': 'This secret is in use from another location'})
        if st.log_file:
            with open(st.log_file, 'a') as f:
                f.write(json.dumps({'instance_id': instance_id, 'received_at': now,
                                    'payload': body}) + '\n')
        self._record('collect', 200, instance_id)
        self._send(200, {'status': 'ok', 'state': 'monitored'})


    def _rule_1(self, inst, node, fingerprint, place, body, now):
        """Contract s5, rule 1 (caller holds the lock): (status, held).

        One live node (revision 4, or no other node pushed in the last 10
        minutes): revision 4's rule. Adopt a URL change only from a STABLE place:
        the instance's last STABLE_PUSHES accepted pushes (all of them when
        fewer; none: nobody else used the token) all from this identity and
        stream_id, so this node's own too. Anything else -> 409, whatever the
        silence: a copy is proposed, never added (a production silent for 20
        minutes is no longer live, but its push among the last 3 still says
        another place used the token).

        Several live nodes (revision 5): only a node seen before the change can
        start it (a fleet wholly replaced on a new URL is proposed). Then
        convergence alone decides. The change is
        adopted once every node live at the first new-fingerprint push pushed it
        too; an old-fingerprint push more than converge_after seconds after that
        first push gives the new side a 409. Meanwhile its pushes are accepted,
        their counters held.
        """
        st = self.state
        change = inst['url_change']
        live = {n for n, v in inst['nodes'].items() if now - v.get('last_at', 0) < NODE_LIVE}
        if fingerprint == inst['fingerprint']:
            if change and now - change['first_at'] > st.converge_after and node in live:
                change['conflict'] = True
            return None, False
        if change and change['fingerprint'] == fingerprint:
            if change['conflict']:
                return 409, False
            change['waiting'] = [n for n in change['waiting'] if n != node and n in live]
            if not change['waiting']:
                self._adopt(inst, body)
                return None, False
            return None, True
        others = sorted(live - {node}) if node else []
        if others and node not in inst['nodes']:
            # a node never seen before the change cannot carry it: a fleet
            # wholly replaced on a new URL is a proposal (contract s5, rule 1)
            return 409, False
        if not others:
            recent = inst['recent_places'][-STABLE_PUSHES:]
            if all(p == place for p in recent):
                self._adopt(inst, body)
                return None, False
            return 409, False
        inst['url_change'] = {'fingerprint': fingerprint, 'first_at': now, 'waiting': others,
                              'conflict': False,
                              'components': body['instance'].get('fingerprint_components')}
        return None, True

    def _adopt(self, inst, body):
        inst['fingerprint'] = body['instance']['fingerprint']
        inst['fingerprint_components'] = body['instance'].get('fingerprint_components')
        inst['url_change'] = None
        for push in self.state.pushes:
            if (push['instance_id'] == inst['instance_id']
                    and push['payload'].get('instance', {}).get('fingerprint') == inst['fingerprint']):
                push['held'] = False


class StubServer:
    """In-process stub for tests: StubServer(keys).start(); .url; .stop()."""

    def __init__(self, enrollment_keys=(), host='127.0.0.1', port=0, log_file=None, verbose=False):
        self.state = StubState(enrollment_keys, log_file)
        handler = type('BoundHandler', (Handler,), {'state': self.state})
        self.httpd = ThreadingHTTPServer((host, port), handler)
        self.httpd.daemon_threads = True
        self.httpd.verbose = verbose
        self.thread = None

    @property
    def url(self):
        host, port = self.httpd.server_address[:2]
        return 'http://%s:%d' % (host, port)

    def start(self):
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        return self

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8899)
    parser.add_argument('--enrollment-key', action='append', default=[],
                        help='accepted enrollment key (repeatable); also FIVENINES_STUB_KEYS (comma separated)')
    parser.add_argument('--log-file', help='append every accepted payload to this JSONL file')
    parser.add_argument('--quiet', action='store_true')
    args = parser.parse_args(argv)
    keys = list(args.enrollment_key) + [
        k for k in os.environ.get('FIVENINES_STUB_KEYS', '').split(',') if k]
    if not keys:
        parser.error('at least one --enrollment-key is required')
    stub = StubServer(keys, args.host, args.port, args.log_file, verbose=not args.quiet)
    sys.stderr.write('Fivenines stub listening on %s (%d enrollment key(s))\n' % (stub.url, len(keys)))
    try:
        stub.httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
