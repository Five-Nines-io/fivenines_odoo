#!/usr/bin/env bash
# Fivenines Monitoring for Odoo: install or upgrade the module on a self-hosted
# Odoo, in one command:
#
#   curl -fsSL https://github.com/Five-Nines-io/fivenines_odoo/releases/latest/download/install.sh | sudo bash
#
# What it does:
# - official Debian/Ubuntu package (/etc/odoo/odoo.conf, service "odoo"):
#   downloads the release zip (checked against SHA256SUMS), puts the module in
#   /opt/odoo-addons (replacing an older copy), adds /opt/odoo-addons to
#   addons_path if it is missing (after a backup of odoo.conf), and checks that
#   the Odoo service user can read it;
# - official Docker image: tells you which host directory to use, changes
#   nothing;
# - anything else: stops with instructions, changes nothing.
# It NEVER restarts Odoo: it prints the restart command and the steps to do in
# Odoo. Run it again later to upgrade the module.
#
# Options (arguments after `bash -s --`, or environment variables):
#   --dry-run                 say what would be done, change nothing
#   FIVENINES_VERSION=1.1     a given release instead of the latest
#   FIVENINES_REF=<branch>    the module from a branch, tag or commit of the
#                             repository (testing before a release; no checksum)
#   FIVENINES_ZIP=<file>      a local release zip
#   FIVENINES_ODOO_CONF=<path>    default /etc/odoo/odoo.conf
#   FIVENINES_ADDONS_DIR=<path>   default /opt/odoo-addons
#   FIVENINES_ODOO_USER=<user>    default: the User= of the odoo service, else odoo
set -euo pipefail

REPO="Five-Nines-io/fivenines_odoo"
MODULE="fivenines_monitoring"
CONF="${FIVENINES_ODOO_CONF:-/etc/odoo/odoo.conf}"
ADDONS_DIR="${FIVENINES_ADDONS_DIR:-/opt/odoo-addons}"
VERSION="${FIVENINES_VERSION:-}"
REF="${FIVENINES_REF:-}"
LOCAL_ZIP="${FIVENINES_ZIP:-}"
if [ -n "$VERSION" ]; then
    DEFAULT_RELEASE_URL="https://github.com/$REPO/releases/download/v$VERSION"
else
    DEFAULT_RELEASE_URL="https://github.com/$REPO/releases/latest/download"
fi
RELEASE_URL="${FIVENINES_RELEASE_URL:-$DEFAULT_RELEASE_URL}"
# FIVENINES_TEST=1 is for the module's own tests only: no root needed, no chown.
TEST_MODE="${FIVENINES_TEST:-}"
DRY_RUN=""
WORK=""
TMP_CONF=""

cleanup() {
    if [ -n "$TMP_CONF" ]; then rm -f "$TMP_CONF"; fi
    if [ -n "$WORK" ]; then rm -rf "$WORK"; fi
}
trap cleanup EXIT

# Absolute paths first, then run from / : root must never import or read
# anything from the caller's directory (python3 puts it on sys.path).
abs_path() { case "$1" in /*) printf '%s\n' "$1" ;; *) printf '%s/%s\n' "$PWD" "$1" ;; esac; }
[ -z "$LOCAL_ZIP" ] || LOCAL_ZIP=$(abs_path "$LOCAL_ZIP")
CONF=$(abs_path "$CONF")
ADDONS_DIR=$(abs_path "$ADDONS_DIR")
cd /

usage() {
    cat <<EOF
Fivenines Monitoring for Odoo: install or upgrade the module on a self-hosted Odoo.

  curl -fsSL https://github.com/$REPO/releases/latest/download/install.sh | sudo bash
  curl -fsSL .../install.sh | sudo bash -s -- --dry-run     (say what it would do)

Handles the official Debian/Ubuntu package (puts the module in /opt/odoo-addons and
adds that directory to addons_path) and the official Docker image (tells you which
host directory to use). Never restarts Odoo. Run it again to upgrade.

Environment: FIVENINES_VERSION=<x.y>, FIVENINES_REF=<branch|tag|commit> (testing),
FIVENINES_ZIP=<local zip>, FIVENINES_ODOO_CONF=<path>, FIVENINES_ADDONS_DIR=<path>,
FIVENINES_ODOO_USER=<user>.
EOF
}

for arg in "$@"; do
    case "$arg" in
        --dry-run) DRY_RUN=1 ;;
        -h|--help) usage; exit 0 ;;
        *) echo "Unknown option: $arg (try --help)" >&2; exit 2 ;;
    esac
done

say() { printf '%s\n' "$*"; }
step() { printf '\n==> %s\n' "$*"; }
die() { printf '\nERROR: %s\n' "$*" >&2; exit 1; }

# ---------------------------------------------------------------------------
# What kind of Odoo is this?
# ---------------------------------------------------------------------------
addons_path_value() {  # the active addons_path of the [options] section, if any
    [ -r "$CONF" ] || return 0
    awk '
        /^[[:space:]]*\[/ { in_options = ($0 ~ /^[[:space:]]*\[options\][[:space:]]*$/) ; next }
        in_options && /^[[:space:]]*addons_path[[:space:]]*[=:]/ {
            sub(/^[[:space:]]*addons_path[[:space:]]*[=:][[:space:]]*/, ""); print; exit
        }' "$CONF"
}

is_debian_package() {
    [ -f "$CONF" ] || return 1
    if [ -n "$TEST_MODE" ] || [ -n "${FIVENINES_ODOO_CONF:-}" ]; then
        return 0
    fi
    if command -v dpkg-query >/dev/null 2>&1 \
            && dpkg-query -W -f='${Status}' odoo 2>/dev/null | grep -q 'install ok installed'; then
        return 0
    fi
    [ -f /lib/systemd/system/odoo.service ] || [ -f /etc/systemd/system/odoo.service ] \
        || [ -f /usr/lib/systemd/system/odoo.service ]
}

inside_docker_image() {  # running inside the official image (its addons_path)
    case ",$(addons_path_value | tr -d ' ')," in
        *,/mnt/extra-addons,*|*,/mnt/extra-addons/,*) return 0 ;;
    esac
    return 1
}

odoo_containers() {  # "<id> <name> <image>" of running containers from an odoo image
    command -v docker >/dev/null 2>&1 || return 0
    docker ps --format '{{.ID}} {{.Names}} {{.Image}}' 2>/dev/null \
        | awk '{ image = $3; sub(/.*\//, "", image); if (image ~ /^odoo(:|$)/) print }' || true
}

zip_url() { printf '%s/%s.zip' "$RELEASE_URL" "$MODULE"; }

manual_steps() {
    say "  1. Download the module: $(zip_url)"
    say "  2. Unpack it into a directory of Odoo's addons_path (it holds one $MODULE/ directory),"
    say "     or into a new directory that you add to addons_path in the Odoo configuration file."
    say "  3. Restart Odoo, then in Odoo: activate the developer mode, Apps > Update Apps List,"
    say "     search \"Fivenines\", Activate. Then Settings > Fivenines Monitoring: paste your key."
    say "  Full instructions: https://github.com/$REPO#install"
}

docker_steps() {
    local found=0 id name image src
    while read -r id name image; do
        [ -n "$id" ] || continue
        found=1
        src=$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/mnt/extra-addons"}}{{.Source}}{{end}}{{end}}' "$id" 2>/dev/null || true)
        say ""
        say "Container \"$name\" ($image):"
        if [ -n "$src" ]; then
            say "  Its /mnt/extra-addons is the host directory $src. Put the module there:"
            say "    curl -fsSL $(zip_url) -o /tmp/$MODULE.zip"
            say "    sudo rm -rf '$src/$MODULE'"
            say "    sudo python3 -I -m zipfile -e /tmp/$MODULE.zip '$src'"
            say "    sudo chmod -R a+rX '$src/$MODULE'"
            say "  Then restart the container: docker restart $name"
        else
            say "  No host directory is mounted on /mnt/extra-addons. Recreate the container with"
            say "  one, e.g. -v /opt/odoo-addons:/mnt/extra-addons, put the module there (as above)"
            say "  and start it again."
        fi
    done < <(odoo_containers)
    [ "$found" = 1 ]
}

after_restart_steps() {  # $1 = install | upgrade
    if [ "$1" = upgrade ]; then
        say "  2. In Odoo, as an administrator, in each database that uses the module:"
        say "     activate the developer mode (Settings, at the bottom: Activate the developer"
        say "     mode, or add ?debug=1 to the URL), open Apps, search \"Fivenines\" and click"
        say "     Upgrade on Fivenines Monitoring (in the card's menu)."
    else
        say "  2. In Odoo, as an administrator:"
        say "     a. activate the developer mode (Settings, at the bottom: Activate the developer"
        say "        mode, or add ?debug=1 to the URL);"
        say "     b. Apps > Update Apps List > Update;"
        say "     c. Apps: search \"Fivenines\" and click Activate on Fivenines Monitoring;"
        say "     d. Settings > Fivenines Monitoring: paste your Fivenines enrollment key, Save."
    fi
}

# ---------------------------------------------------------------------------
# Download, check and unpack the module
# ---------------------------------------------------------------------------
fetch() {  # url dest
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL --retry 3 -o "$2" "$1"
    elif command -v wget >/dev/null 2>&1; then
        wget -q -O "$2" "$1"
    else
        die "curl or wget is needed to download $1"
    fi
}

unpack_zip() {  # zip dest
    if command -v unzip >/dev/null 2>&1; then
        unzip -q "$1" -d "$2"
    elif command -v python3 >/dev/null 2>&1; then
        python3 -I -m zipfile -e "$1" "$2"
    else
        die "unzip or python3 is needed to unpack the module"
    fi
}

manifest_version() {  # module dir
    sed -n "s/^[[:space:]]*['\"]version['\"][[:space:]]*:[[:space:]]*['\"]\([^'\"]*\)['\"].*/\1/p" \
        "$1/__manifest__.py" 2>/dev/null | head -1
}

get_module() {  # workdir -> prints the unpacked module directory
    local work=$1 zip="$1/$MODULE.zip"
    mkdir -p "$work/unpacked"
    if [ -n "$LOCAL_ZIP" ]; then
        say "Using the local zip $LOCAL_ZIP" >&2
        cp "$LOCAL_ZIP" "$zip"
        unpack_zip "$zip" "$work/unpacked"
    elif [ -n "$REF" ]; then
        say "Downloading the module from $REPO@$REF (no release checksum: for testing)" >&2
        fetch "https://codeload.github.com/$REPO/tar.gz/$REF" "$work/src.tar.gz"
        tar -xzf "$work/src.tar.gz" -C "$work/unpacked" --wildcards --strip-components=1 "*/$MODULE"
    else
        say "Downloading $(zip_url)" >&2
        fetch "$(zip_url)" "$zip"
        fetch "$RELEASE_URL/SHA256SUMS" "$work/SHA256SUMS"
        local want got
        want=$(awk -v f="$MODULE.zip" '$2 == f || $2 == "*" f { print $1 }' "$work/SHA256SUMS")
        got=$(sha256sum "$zip" | awk '{ print $1 }')
        [ -n "$want" ] || die "no checksum for $MODULE.zip in SHA256SUMS"
        [ "$want" = "$got" ] || die "checksum mismatch for $MODULE.zip (expected $want, got $got)"
        say "Checksum OK" >&2
        unpack_zip "$zip" "$work/unpacked"
    fi
    [ -f "$work/unpacked/$MODULE/__manifest__.py" ] || die "the download does not hold a $MODULE module"
    printf '%s\n' "$work/unpacked/$MODULE"
}

# ---------------------------------------------------------------------------
# Debian package: install
# ---------------------------------------------------------------------------
service_user() {
    if [ -n "${FIVENINES_ODOO_USER:-}" ]; then
        printf '%s\n' "$FIVENINES_ODOO_USER"; return
    fi
    local u=""
    if command -v systemctl >/dev/null 2>&1; then
        u=$(systemctl show -p User --value odoo 2>/dev/null || true)
    fi
    if [ -z "$u" ]; then
        for f in /etc/systemd/system/odoo.service /lib/systemd/system/odoo.service /usr/lib/systemd/system/odoo.service; do
            [ -f "$f" ] && u=$(sed -n 's/^User=//p' "$f" | head -1) && [ -n "$u" ] && break
        done
    fi
    printf '%s\n' "${u:-odoo}"
}

default_odoo_addons() {  # the package's own addons directory
    local d=/usr/lib/python3/dist-packages/odoo/addons
    [ -d "$d" ] && { printf '%s\n' "$d"; return; }
    d=$(python3 -I -c 'import os, odoo; print(os.path.join(os.path.dirname(odoo.__file__), "addons"))' 2>/dev/null || true)
    [ -n "$d" ] && [ -d "$d" ] && printf '%s\n' "$d"
}

in_addons_path() {  # dir
    local value entry
    local -a entries
    value=$(addons_path_value)
    IFS=',' read -r -a entries <<< "$value"
    for entry in "${entries[@]}"; do
        entry=$(printf '%s' "$entry" | sed 's/^[[:space:]]*//; s/[[:space:]]*$//; s:/*$::')
        [ "$entry" = "${1%/}" ] && return 0
    done
    return 1
}

add_to_addons_path() {  # dir
    local dir=$1 current new backup
    current=$(addons_path_value)
    if [ -n "$current" ]; then
        new="$current,$dir"
    else
        local base
        base=$(default_odoo_addons || true)
        new="${base:+$base,}$dir"
    fi
    backup="$CONF.fivenines-backup-$(date +%Y%m%d-%H%M%S)"
    grep -q '^[[:space:]]*\[options\]' "$CONF" \
        || die "$CONF has no [options] section: add \"addons_path = $new\" under [options] by hand"
    if [ -n "$DRY_RUN" ]; then
        say "[dry run] would back up $CONF to $backup"
        say "[dry run] would set: addons_path = $new"
        return
    fi
    cp -p "$CONF" "$backup"
    say "Backed up $CONF to $backup"
    # Rewrite in place (keeps the file's owner and mode): replace the active
    # addons_path of [options], or add one at the end of that section. The
    # new content goes through an exclusive temporary file (mktemp: random
    # name, mode 0600), never a predictable, world-readable one: odoo.conf holds
    # the database password.
    TMP_CONF=$(mktemp "$CONF.fivenines-XXXXXX")
    NEW_VALUE="$new" awk '
        BEGIN { value = ENVIRON["NEW_VALUE"]; done = 0 }
        /^[[:space:]]*\[/ {
            if (in_options && !done) { print "addons_path = " value; done = 1 }
            in_options = ($0 ~ /^[[:space:]]*\[options\][[:space:]]*$/); print; next
        }
        in_options && !done && /^[[:space:]]*addons_path[[:space:]]*[=:]/ {
            print "addons_path = " value; done = 1; next
        }
        { print }
        END { if (in_options && !done) print "addons_path = " value }
    ' "$backup" > "$TMP_CONF"
    cat "$TMP_CONF" > "$CONF"
    rm -f "$TMP_CONF"
    TMP_CONF=""
    in_addons_path "$dir" || die "could not set addons_path in $CONF (backup: $backup)"
    say "Set in $CONF: addons_path = $new"
}

check_readable() {  # user path
    if [ -n "$TEST_MODE" ]; then
        [ -r "$2" ]; return
    fi
    if command -v runuser >/dev/null 2>&1; then
        runuser -u "$1" -- test -r "$2"
    else
        su -s /bin/sh "$1" -c "test -r '$2'"
    fi
}

install_debian() {
    local user target old_version="" new_version mode staging src
    user=$(service_user)
    if [ -z "$TEST_MODE" ] && ! id "$user" >/dev/null 2>&1; then
        die "the Odoo service user \"$user\" does not exist (set FIVENINES_ODOO_USER)"
    fi
    target="$ADDONS_DIR/$MODULE"
    if [ -f "$target/__manifest__.py" ]; then
        mode=upgrade
        old_version=$(manifest_version "$target")
    else
        mode=install
    fi
    say "Odoo: official package, configuration $CONF, service user $user"

    step "Getting the module"
    WORK=$(mktemp -d)
    src=$(get_module "$WORK")
    new_version=$(manifest_version "$src")
    say "Module version: ${new_version:-unknown}${old_version:+ (installed: $old_version)}"

    step "Putting it in $target"
    if [ -n "$DRY_RUN" ]; then
        say "[dry run] would ${mode} $target"
    else
        mkdir -p "$ADDONS_DIR"
        chmod 755 "$ADDONS_DIR"
        # staged next to the addons directory (same filesystem), never inside it:
        # Odoo would take a stray copy with a manifest for another module
        staging=$(mktemp -d "$(dirname "$ADDONS_DIR")/.fivenines-install.XXXXXX")
        cp -R "$src" "$staging/$MODULE"
        find "$staging/$MODULE" -type d -exec chmod 755 {} +
        find "$staging/$MODULE" -type f -exec chmod 644 {} +
        [ -n "$TEST_MODE" ] || chown -R root:root "$staging/$MODULE"
        if [ -e "$target" ]; then
            mv "$target" "$staging/previous"
        fi
        if ! mv "$staging/$MODULE" "$target"; then
            if [ -e "$staging/previous" ]; then mv "$staging/previous" "$target"; fi
            die "could not put the new module in $target (the previous copy is back in place)"
        fi
        rm -rf "$staging"
        say "Done: $target (version ${new_version:-unknown})"
    fi

    step "Checking addons_path in $CONF"
    if in_addons_path "$ADDONS_DIR"; then
        say "$ADDONS_DIR is already in addons_path: nothing to change"
    else
        add_to_addons_path "$ADDONS_DIR"
    fi

    step "Checking that $user can read the module"
    if [ -n "$DRY_RUN" ]; then
        say "[dry run] would check that $user can read $target/__manifest__.py"
    elif check_readable "$user" "$target/__manifest__.py"; then
        say "OK"
    else
        die "$user cannot read $target/__manifest__.py: check the permissions of $ADDONS_DIR and its parents"
    fi

    step "Next steps (Odoo was NOT restarted)"
    say "  1. Restart Odoo when it suits you: sudo systemctl restart odoo"
    after_restart_steps "$mode"
    say ""
    say "To upgrade the module later, run the same command again."
}

# ---------------------------------------------------------------------------
main() {
    say "Fivenines Monitoring for Odoo: installer${DRY_RUN:+ (dry run: nothing will be changed)}"
    if [ -z "$TEST_MODE" ] && [ -z "$DRY_RUN" ] && [ "$(id -u)" -ne 0 ]; then
        die "run it as root, e.g.: curl -fsSL https://github.com/$REPO/releases/latest/download/install.sh | sudo bash"
    fi
    if is_debian_package && ! inside_docker_image; then
        install_debian
        return
    fi
    if inside_docker_image; then
        step "This is the inside of an official Odoo Docker container: nothing was changed"
        say "Run this command on the Docker HOST instead: it shows which host directory is mounted"
        say "on /mnt/extra-addons. Or put the module in that host directory yourself:"
        manual_steps
        exit 1
    fi
    if [ -n "$(odoo_containers)" ]; then
        step "Odoo runs in Docker here: nothing was changed"
        docker_steps || true
        say ""
        say "Then in Odoo:"
        after_restart_steps install
        exit 0
    fi
    step "No official Odoo package nor Odoo Docker container found: nothing was changed"
    say "This installer handles the official Debian/Ubuntu package (/etc/odoo/odoo.conf, service"
    say "\"odoo\") and the official Docker image. For another installation (source, other"
    say "packaging, Odoo.sh), install the module by hand:"
    manual_steps
    say "  (If your configuration file is elsewhere, run again with FIVENINES_ODOO_CONF=<path>.)"
    exit 1
}

main
