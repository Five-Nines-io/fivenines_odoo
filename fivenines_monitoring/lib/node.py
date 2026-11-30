# Part of Fivenines Monitoring. License LGPL-3.
"""The node of a push (contract revision 5, section 5 "Multi-node Odoo").

A node is one spool directory: one machine or container, one OS user, one
temporary directory, one PostgreSQL target. Its `node_id` is a one-way hash of
the machine-id, the hostname and the spool directory path (which holds the
database name), so the same machine gives a different id for each database.
Nothing is stored: every process of a node derives the same value.

Pacing uses the monotonic clock (CLOCK_MONOTONIC: one clock for every process of
a boot), tagged with the boot id, so a wall-clock step causes neither a burst
nor a silence, and a stamp from before a reboot reads as long ago.
"""

import hashlib
import os
import socket
import time

PREFIX = 'fivenines-node-v1'
MACHINE_ID_PATHS = ('/etc/machine-id', '/var/lib/dbus/machine-id')
BOOT_ID_PATH = '/proc/sys/kernel/random/boot_id'


def _read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ''


def read_machine_id(paths=MACHINE_ID_PATHS):
    """The first non-empty machine-id, else ''."""
    for path in paths:
        value = _read(path)
        if value:
            return value
    return ''


def node_id(machine_id, hostname, spool_dir):
    """32 lowercase hex chars: sha256 over the three, newline separated."""
    raw = '%s\n%s\n%s\n%s' % (PREFIX, machine_id or '', hostname or '', spool_dir or '')
    return hashlib.sha256(raw.encode('utf-8', 'surrogateescape')).hexdigest()[:32]


def current_node_id(spool_dir, node_name=None, machine_id=None, hostname=None):
    """This process's node_id for the database whose spool is `spool_dir`.

    `node_name` (fivenines_node_name / FIVENINES_NODE_NAME) replaces the
    machine-id and the hostname, still hashed with the spool directory: for two
    replicas that share both.
    """
    path = os.path.abspath(spool_dir)
    if node_name:
        return node_id('name:' + node_name, '', path)
    if machine_id is None:
        machine_id = read_machine_id()
    if hostname is None:
        hostname = socket.gethostname()
    return node_id(machine_id, hostname, path)


def boot_id():
    return _read(BOOT_ID_PATH)


def mono_stamp():
    """Now on the monotonic clock, with the boot it belongs to."""
    return {'mono': round(time.monotonic(), 3), 'boot': boot_id()}


def mono_age(stamp):
    """Seconds since `stamp` (mono_stamp), or None when there is none or it is
    from another boot (read it as long ago)."""
    if not isinstance(stamp, dict) or 'mono' not in stamp:
        return None
    if stamp.get('boot', '') != boot_id():
        return None
    try:
        age = time.monotonic() - float(stamp['mono'])
    except (TypeError, ValueError):
        return None
    if age < -1:
        return None  # not this clock: read as long ago
    return max(0.0, age)  # a stamp rounded up to the millisecond reads as now
