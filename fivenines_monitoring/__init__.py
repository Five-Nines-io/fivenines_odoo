# Part of Fivenines Monitoring. License LGPL-3.
from . import models


def uninstall_hook(*args):
    """Uninstalling forgets everything the module stored, so a reinstall starts
    clean (the key to paste, a first enrollment):

    - every `fivenines.*` parameter (the secret, instance id, fingerprint,
      status, endpoint, a key pasted in Settings, the switches);
    - the Settings form's stored copies of the key (res_config_settings);
    - this host's state.json (baselines, backoff, a pending enrollment);
    - counting for this database in the current process.

    Odoo 16 calls uninstall hooks with (cr, registry), 17+ with (env).
    """
    import logging
    import os

    from odoo import SUPERUSER_ID, api

    from .lib import spool
    from .lib.collector import COLLECTOR

    first = args[0] if args else None
    env = first if hasattr(first, 'cr') else api.Environment(first, SUPERUSER_ID, {})
    dbname = env.cr.dbname
    log = logging.getLogger(__name__)
    try:
        directory = env['fivenines.monitor']._fn_spool_dir()
    except Exception:  # noqa: BLE001
        directory = COLLECTOR.dbs.get(dbname)
    COLLECTOR.unregister_db(dbname)
    params = env['ir.config_parameter'].sudo().search([('key', '=like', 'fivenines.%')])
    params.unlink()
    try:
        with env.cr.savepoint():
            env.cr.execute('UPDATE res_config_settings SET fivenines_enrollment_key = NULL '
                           'WHERE fivenines_enrollment_key IS NOT NULL')
    except Exception:  # noqa: BLE001 - the column is dropped right after anyway
        pass
    if directory:
        try:
            os.remove(os.path.join(directory, spool.STATE_FILE))
        except OSError:
            pass
    log.info('Fivenines: uninstalled, %d parameter(s) removed', len(params))
