#!/usr/bin/env bash
# A REAL uninstall then reinstall leaves no fivenines.* parameter (#20).
#
#   tools/check_uninstall.sh <odoo shell command...>
#
# The command opens an Odoo shell on a database where the module is installed,
# e.g. (from source):
#   tools/check_uninstall.sh ~/odoo-src/venv-17.0/bin/python ~/odoo-src/odoo-17.0/odoo-bin shell \
#       --addons-path=~/odoo-src/odoo-17.0/addons,$PWD --db_host=localhost --db_user=$USER -d fn_db --no-http
# or (the official image):
#   tools/check_uninstall.sh docker run --rm -i --network host -e HOST=127.0.0.1 -e USER=odoo \
#       -e PASSWORD=odoo -v "$PWD:/mnt/extra-addons:ro" odoo:17.0 -- shell -d fn_db --no-http
set -euo pipefail

echo "== seed an enrolled-then-revoked state, then uninstall"
"$@" --log-level=warn > /tmp/fn-uninstall-1.log 2>&1 <<'PY'
from odoo.addons.fivenines_monitoring.models import fivenines_monitor as fm
icp = env['ir.config_parameter'].sudo()
for k, v in (('fivenines.instance_secret', 'dead' * 16), ('fivenines.instance_id', 'odi_dead'),
             ('fivenines.status', '{"state": "revoked"}'), ('fivenines.enrollment_key', 'k' * 64)):
    fm.icp_set(icp, k, v)
env.cr.commit()
print('FN_SEEDED', sorted(icp.search([('key', '=like', 'fivenines.%')]).mapped('key')))
env['ir.module.module'].search([('name', '=', 'fivenines_monitoring')]).button_immediate_uninstall()
env.cr.commit()
PY
grep FN_SEEDED /tmp/fn-uninstall-1.log || { tail -30 /tmp/fn-uninstall-1.log; exit 1; }

echo "== after the uninstall, then reinstall"
"$@" --log-level=warn > /tmp/fn-uninstall-2.log 2>&1 <<'PY'
def left():
    return sorted(env['ir.config_parameter'].sudo().search([('key', '=like', 'fivenines.%')]).mapped('key'))
module = env['ir.module.module'].search([('name', '=', 'fivenines_monitoring')])
print('FN_AFTER_UNINSTALL', module.state, left())
module.button_immediate_install()
env.cr.commit()
module = env['ir.module.module'].search([('name', '=', 'fivenines_monitoring')])
print('FN_AFTER_REINSTALL', module.state, left())
PY
grep -E "FN_AFTER" /tmp/fn-uninstall-2.log || { tail -30 /tmp/fn-uninstall-2.log; exit 1; }
grep -q "^FN_AFTER_UNINSTALL uninstalled \[\]$" /tmp/fn-uninstall-2.log \
    || { echo "FAIL: parameters left after the uninstall" >&2; exit 1; }
grep -q "^FN_AFTER_REINSTALL installed \[\]$" /tmp/fn-uninstall-2.log \
    || { echo "FAIL: the reinstall reads old parameters" >&2; exit 1; }
echo "OK: uninstall wiped every fivenines.* parameter, the reinstall starts clean"
