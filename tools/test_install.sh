#!/usr/bin/env bash
# Regression tests of tools/install.sh that need no Odoo (test mode, simulated
# package layout). CI runs it in the lint job; tools/check_install_debian.sh
# covers the real package.
#
#   tools/test_install.sh [path/to/install.sh]
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
script=$(cd "$(dirname "${1:-$here/install.sh}")" && pwd)/$(basename "${1:-$here/install.sh}")
root=$(mktemp -d)
trap 'rm -rf "$root"' EXIT
fails=0
check() { if eval "$2"; then echo "ok   $1"; else echo "FAIL $1"; fails=$((fails + 1)); fi; }

# a release zip built from this tree
"$here/build_zip.sh" HEAD "$root/dist" > /dev/null
zip="$root/dist/fivenines_monitoring.zip"

layout() {  # dir -> a package-like layout with addons_path commented out
    mkdir -p "$1/etc/odoo"
    printf '[options]\ndb_user = odoo\ndb_password = s3cr3t-db-password\n;addons_path = /usr/lib/python3/dist-packages/odoo/addons\n' \
        > "$1/etc/odoo/odoo.conf"
    chmod 640 "$1/etc/odoo/odoo.conf"
}
run() {  # dir [extra env...] -> runs install.sh from the current directory
    local dir=$1; shift
    env FIVENINES_TEST=1 FIVENINES_ODOO_CONF="$dir/etc/odoo/odoo.conf" \
        FIVENINES_ADDONS_DIR="$dir/opt/odoo-addons" FIVENINES_ODOO_USER="$(id -un)" \
        FIVENINES_ZIP="$zip" "$@" bash "$script" > "$dir/out.log" 2>&1
}

# 1. root never imports Python from the caller's directory (python3 puts the
#    current directory on sys.path): a planted odoo/ or zipfile.py must not run
t="$root/cwd-odoo"; layout "$t"; mkdir -p "$t/evil/odoo"
printf 'open("%s/pwned", "w").close()\n' "$t" > "$t/evil/odoo/__init__.py"
(cd "$t/evil" && run "$t") || true
check "a planted odoo package in the caller's directory is not imported" "[ ! -e '$t/pwned' ]"
check "the install itself worked from that directory" "[ -f '$t/opt/odoo-addons/fivenines_monitoring/__manifest__.py' ]"
if command -v unzip > /dev/null 2>&1; then
    echo "skip a planted zipfile.py (unzip is installed, python3 -m zipfile is not used)"
else
    t="$root/cwd-zipfile"; layout "$t"; mkdir -p "$t/evil"
    printf 'open("%s/pwned", "w").close()\n' "$t" > "$t/evil/zipfile.py"
    (cd "$t/evil" && run "$t") || true
    check "a planted zipfile.py in the caller's directory is not run" "[ ! -e '$t/pwned' ]"
fi

# 2. odoo.conf (database password) is never written through a predictable
#    temporary file: a symlink planted at the old name is not followed
t="$root/tmpfile"; layout "$t"
ln -s "$t/stolen" "$t/etc/odoo/odoo.conf.fivenines-tmp"
run "$t" || true
check "a symlink at a predictable temp name is not followed" "[ ! -e '$t/stolen' ]"
check "addons_path was set" "grep -q '^addons_path = .*$t/opt/odoo-addons' '$t/etc/odoo/odoo.conf'"
check "no temporary copy of odoo.conf is left" \
    "[ -z \"\$(find '$t/etc/odoo' -name 'odoo.conf.fivenines-??????')\" ]"
check "odoo.conf keeps its mode" "[ \"\$(stat -c %a '$t/etc/odoo/odoo.conf')\" = 640 ]"

# 3. a relative FIVENINES_ZIP still works (the script runs from /)
t="$root/relzip"; layout "$t"; cp "$zip" "$t/module.zip"
(cd "$t" && env FIVENINES_TEST=1 FIVENINES_ODOO_CONF="$t/etc/odoo/odoo.conf" \
    FIVENINES_ADDONS_DIR="$t/opt/odoo-addons" FIVENINES_ODOO_USER="$(id -un)" FIVENINES_ZIP=module.zip \
    bash "$script" > "$t/out.log" 2>&1) || true
check "a relative FIVENINES_ZIP is found" "[ -f '$t/opt/odoo-addons/fivenines_monitoring/__manifest__.py' ]"

if [ "$fails" != 0 ]; then echo "$fails install.sh test(s) failed"; exit 1; fi
echo "all install.sh tests passed"
