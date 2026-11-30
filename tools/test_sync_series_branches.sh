#!/usr/bin/env bash
# Tests of tools/sync_series_branches.sh against a throwaway bare repository.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
script="$here/sync_series_branches.sh"
root=$(mktemp -d)
trap 'rm -rf "$root"' EXIT
fails=0
check() { if eval "$2"; then echo "ok   $1"; else echo "FAIL $1"; fails=$((fails + 1)); fi; }

git init -q --bare "$root/remote.git"
git init -q "$root/work"
cd "$root/work"
git config user.email test@example.com
git config user.name test
git remote add origin "$root/remote.git"
mkdir -p fivenines_monitoring
release() {  # version
    printf "{\n    'name': 'Fivenines Monitoring',\n    'version': '%s',\n}\n" "$1" > fivenines_monitoring/__manifest__.py
    echo "$1" > fivenines_monitoring/code.py
    git add -A && git commit -qm "release $1" && git tag "v$1"
}
version_on() { git show "origin/$1:fivenines_monitoring/__manifest__.py" | sed -n "s/.*'version': '\([^']*\)'.*/\1/p"; }

release 1.3
bash "$script" v1.3 > out.log 2>&1
git fetch -q origin
check "the five series branches are created" "[ \"\$(git ls-remote --heads origin | wc -l)\" = 5 ]"
check "17.0 carries 17.0.1.3" "[ \"\$(version_on 17.0)\" = 17.0.1.3 ]"
check "20.0 carries 20.0.1.3" "[ \"\$(version_on 20.0)\" = 20.0.1.3 ]"
check "only the version differs from the tag" "[ \"\$(git diff --name-only v1.3 origin/17.0)\" = fivenines_monitoring/__manifest__.py ]"
check "the code is the tag's" "[ \"\$(git show origin/17.0:fivenines_monitoring/code.py)\" = 1.3 ]"

bash "$script" v1.3 > out2.log 2>&1
check "a second run at the same tag changes nothing" "grep -q '17.0: already at v1.3' out2.log"

before=$(git rev-parse origin/18.0)
release 1.4
bash "$script" v1.4 > out3.log 2>&1
git fetch -q origin
check "the next release moves 18.0 to 18.0.1.4" "[ \"\$(version_on 18.0)\" = 18.0.1.4 ]"
check "as a fast-forward of the previous head" "git merge-base --is-ancestor $before origin/18.0"
check "with the tag as a parent" "git merge-base --is-ancestor v1.4 origin/18.0"

bash "$script" v1.3 > out4.log 2>&1 && old_rc=0 || old_rc=$?
check "an older tag is refused" "[ $old_rc != 0 ] && grep -q 'not moving it backwards' out4.log"

git checkout -q -B hand origin/19.0
echo "hand edit" >> fivenines_monitoring/code.py
git commit -qam "a hand edit"
git push -q origin hand:19.0
release 1.5
bash "$script" v1.5 > out5.log 2>&1 && div_rc=0 || div_rc=$?
check "a branch edited by hand fails loudly" "[ $div_rc != 0 ] && grep -q '19.0 has diverged' out5.log"

git checkout -q --detach v1.5
bash "$script" v1.5 --dry-run > out6.log 2>&1 || true
check "a dry run pushes nothing" "[ \"\$(git ls-remote --heads origin 16.0 | cut -f1)\" = \"\$(git rev-parse origin/16.0)\" ]"

if [ "$fails" != 0 ]; then echo "$fails series-branch test(s) failed"; exit 1; fi
echo "all series-branch tests passed"
