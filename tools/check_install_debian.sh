#!/usr/bin/env bash
# CI check of tools/install.sh against the OFFICIAL Odoo Debian/Ubuntu package.
# Runs as root inside a fresh debian/ubuntu container, with the repository at
# /src, the release files (fivenines_monitoring.zip, SHA256SUMS) at /dist, and
# PostgreSQL on 127.0.0.1:5432 (user odoo, password odoo):
#
#   docker run --rm --network host -v "$PWD:/src:ro" -v "$PWD/dist:/dist:ro" \
#       ubuntu:noble bash /src/tools/check_install_debian.sh 19.0
#
# 1. installs Odoo <serie> the documented way (Odoo's apt repository), as on a
#    customer's server; its /etc/odoo/odoo.conf has addons_path commented out;
# 2. runs install.sh (real mode: root, dpkg detection, the odoo service user),
#    downloading the zip and SHA256SUMS over HTTP;
# 3. checks the result: module in /opt/odoo-addons, readable by odoo, addons_path
#    = the package's addons + /opt/odoo-addons, a backup of odoo.conf, its owner
#    and mode kept, no restart attempted;
# 4. runs it again: an upgrade, nothing more in odoo.conf, no new backup;
# 5. starts Odoo as the odoo user with that configuration and installs the
#    module in a new database: it must load from /opt/odoo-addons and be listed
#    as an application.
set -euo pipefail
serie=${1:?usage: check_install_debian.sh <serie>}
export DEBIAN_FRONTEND=noninteractive
fail() { echo "FAIL: $*" >&2; exit 1; }

echo "== 1. official Odoo $serie package"
printf '#!/bin/sh\nexit 101\n' > /usr/sbin/policy-rc.d  # no service start in a container
chmod +x /usr/sbin/policy-rc.d
apt-get update -qq
apt-get install -y -qq --no-install-recommends ca-certificates curl gnupg python3 > /dev/null
curl -fsSL https://nightly.odoo.com/odoo.key | gpg --dearmor -o /usr/share/keyrings/odoo-archive-keyring.gpg
echo "deb [signed-by=/usr/share/keyrings/odoo-archive-keyring.gpg] https://nightly.odoo.com/$serie/nightly/deb/ ./" \
    > /etc/apt/sources.list.d/odoo.list
apt-get update -qq
apt-get install -y -qq --no-install-recommends odoo > /tmp/apt-odoo.log 2>&1 \
    || { tail -40 /tmp/apt-odoo.log; fail "could not install the odoo package"; }
dpkg-query -W -f='${Version}\n' odoo
conf=/etc/odoo/odoo.conf
test -f "$conf" || fail "no $conf"
grep -q '^;addons_path' "$conf" || echo "note: the package's odoo.conf has no commented addons_path"
grep -q '^addons_path' "$conf" && fail "the package's odoo.conf already sets addons_path"
perm_before=$(stat -c '%U:%G %a' "$conf")

echo "== 2. install.sh (download over HTTP, checksum)"
(cd /dist && exec python3 -m http.server 8765 --bind 127.0.0.1 > /dev/null 2>&1) &
server=$!
trap 'kill $server 2>/dev/null || true' EXIT
sleep 1
FIVENINES_RELEASE_URL=http://127.0.0.1:8765 bash /src/tools/install.sh | tee /tmp/install-1.log

echo "== 3. result"
target=/opt/odoo-addons/fivenines_monitoring
test -f "$target/__manifest__.py" || fail "module not in $target"
runuser -u odoo -- test -r "$target/__manifest__.py" || fail "odoo cannot read the module"
[ "$(stat -c '%U' "$target/__manifest__.py")" = root ] || fail "module files are not owned by root"
line=$(grep '^addons_path' "$conf") || fail "no active addons_path in $conf"
echo "$line"
[ "$line" = "addons_path = /usr/lib/python3/dist-packages/odoo/addons,/opt/odoo-addons" ] \
    || fail "unexpected addons_path: $line"
[ -n "$(find /etc/odoo -maxdepth 1 -name "odoo.conf.fivenines-backup-*")" ] || fail "no backup of $conf"
[ "$(stat -c '%U:%G %a' "$conf")" = "$perm_before" ] || fail "owner or mode of $conf changed"
grep -q 'systemctl restart odoo' /tmp/install-1.log || fail "no restart command printed"
grep -q 'Update Apps List' /tmp/install-1.log || fail "no Odoo-side steps printed"
[ -z "$(find /opt -maxdepth 1 -name '.fivenines-install.*')" ] || fail "staging directory left in /opt"

count_backups() { find /etc/odoo -maxdepth 1 -name 'odoo.conf.fivenines-backup-*' | wc -l; }

echo "== 4. run again: an upgrade, nothing more in odoo.conf"
backups=$(count_backups)
sleep 1
FIVENINES_RELEASE_URL=http://127.0.0.1:8765 bash /src/tools/install.sh | tee /tmp/install-2.log
grep -q 'already in addons_path' /tmp/install-2.log || fail "addons_path touched again"
grep -q 'Upgrade' /tmp/install-2.log || fail "no Upgrade step printed on a re-run"
[ "$(grep -c '^addons_path' "$conf")" = 1 ] || fail "addons_path duplicated"
[ "$(count_backups)" = "$backups" ] || fail "a new backup on a re-run"

echo "== 5. Odoo loads it from /opt/odoo-addons"
runuser -u odoo -- odoo -c "$conf" --db_host=127.0.0.1 --db_user=odoo --db_password=odoo \
    -d fn_install -i fivenines_monitoring --stop-after-init --http-port=8599 --log-level=info \
    > /tmp/odoo.log 2>&1 || { tail -40 /tmp/odoo.log; fail "odoo -i fivenines_monitoring failed"; }
grep -E "addons paths" /tmp/odoo.log | grep -q /opt/odoo-addons || { grep "addons paths" /tmp/odoo.log; fail "/opt/odoo-addons not in Odoo's addons paths"; }
grep -E " (ERROR|CRITICAL) " /tmp/odoo.log && fail "errors logged while installing the module"
state=$(PGPASSWORD=odoo psql -h 127.0.0.1 -U odoo -d fn_install -Atc \
    "SELECT state || ' ' || application FROM ir_module_module WHERE name = 'fivenines_monitoring'")
echo "fivenines_monitoring: $state"
[ "$state" = "installed true" ] || [ "$state" = "installed t" ] || fail "module state: $state"
echo "OK: install.sh on the official Odoo $serie package"
