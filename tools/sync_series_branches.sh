#!/usr/bin/env bash
# Move the Odoo Apps store branches (16.0 ... 20.0) to a release tag.
#
#   tools/sync_series_branches.sh <tag> [--dry-run] [--remote <name>]
#
# The store reads one branch per Odoo series and wants the series in the
# manifest version (vendor guidelines: "should include the Odoo version", e.g.
# 17.0.1.3). We keep ONE tree with a serie-free x.y version, so each series
# branch gets exactly one commit per release:
#   tree    = the tag's tree, with ONLY 'version': 'x.y' -> '<serie>.x.y'
#   parents = the previous branch head (if any), then the tag commit
# so the push is a plain fast-forward (never forced). Nothing is edited by hand
# on those branches: the script refuses a branch whose head is not one of its
# own commits (hand edits, a rewrite) or a tag older than the branch's release.
set -euo pipefail

SERIES=(16.0 17.0 18.0 19.0 20.0)
MANIFEST=fivenines_monitoring/__manifest__.py
tag=""; dry_run=""; remote=origin
while [ $# -gt 0 ]; do
    case "$1" in
        --dry-run) dry_run=1 ;;
        --remote) remote=$2; shift ;;
        -*) echo "unknown option $1" >&2; exit 2 ;;
        *) tag=$1 ;;
    esac
    shift
done
[ -n "$tag" ] || { echo "usage: $0 <tag> [--dry-run] [--remote <name>]" >&2; exit 2; }

fail() { echo "ERROR: $*" >&2; exit 1; }
commit=$(git rev-parse --verify "$tag^{commit}") || fail "no such tag: $tag"
version=$(git show "$commit:$MANIFEST" | sed -n "s/^[[:space:]]*'version':[[:space:]]*'\([^']*\)'.*/\1/p")
echo "$version" | grep -Eq '^[0-9]+\.[0-9]+$' || fail "the manifest version at $tag must be x.y, got '$version'"
[ "$tag" = "v$version" ] || fail "tag $tag does not match the manifest version $version"

# the commit this script makes for <serie> on top of <parents...>
series_commit() {  # serie parent...
    local serie=$1; shift
    local index blob tree args=()
    index=$(mktemp)
    rm -f "$index"
    GIT_INDEX_FILE=$index git read-tree "$commit"
    blob=$(git show "$commit:$MANIFEST" \
        | sed "s/^\([[:space:]]*'version':[[:space:]]*'\)$version'/\1$serie.$version'/" \
        | git hash-object -w --stdin)
    GIT_INDEX_FILE=$index git update-index --cacheinfo "100644,$blob,$MANIFEST"
    tree=$(GIT_INDEX_FILE=$index git write-tree)
    rm -f "$index"
    for p in "$@"; do args+=(-p "$p"); done
    git commit-tree "$tree" "${args[@]}" -m "fivenines_monitoring $serie.$version (from $tag)"
}

for serie in "${SERIES[@]}"; do
    if git ls-remote --exit-code --heads "$remote" "$serie" > /dev/null 2>&1; then
        git fetch -q "$remote" "+refs/heads/$serie:refs/remotes/$remote/$serie"
        head=$(git rev-parse "refs/remotes/$remote/$serie")
        # the head must be one of ours: its last parent is a release commit and
        # it differs from it only by the manifest version
        released=$(git rev-list --parents -n 1 "$head" | awk '{ print $NF }')
        [ "$released" != "$head" ] || fail "$serie: its head has no parent; it was not made by this script"
        expected=$(git show "$released:$MANIFEST" | sed -n "s/^[[:space:]]*'version':[[:space:]]*'\([^']*\)'.*/\1/p")
        if [ "$(git diff --name-only "$released" "$head")" != "$MANIFEST" ] \
                || [ "$(git show "$head:$MANIFEST")" != "$(git show "$released:$MANIFEST" \
                    | sed "s/^\([[:space:]]*'version':[[:space:]]*'\)$expected'/\1$serie.$expected'/")" ]; then
            fail "$serie has diverged: its head $head is not the release $released plus the version only. Never edit the series branches by hand; fix it, then run this again."
        fi
        if [ "$released" = "$commit" ]; then
            echo "$serie: already at $tag"
            continue
        fi
        git merge-base --is-ancestor "$released" "$commit" \
            || fail "$serie is at a release that $tag does not contain ($released): not moving it backwards"
        new=$(series_commit "$serie" "$head" "$commit")
        git merge-base --is-ancestor "$head" "$new" || fail "$serie: not a fast-forward (cannot happen)"
    else
        new=$(series_commit "$serie" "$commit")
        head=""
    fi
    echo "$serie: ${head:-(new branch)} -> $new ($serie.$version)"
    if [ -n "$dry_run" ]; then
        git --no-pager show --stat --format='  %s' "$new" | sed 's/^/  /' | head -6
    else
        git push "$remote" "$new:refs/heads/$serie"  # never forced: a non fast-forward is refused
    fi
done
