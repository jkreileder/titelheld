#!/usr/bin/env bash
#
# Runs the release's tag check against throwaway repositories.
#
# Real git rather than a stub: the question is one only git's history can
# answer, and the script under test is the one release.yaml calls.

set -euo pipefail

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
script="${here}/../tag-on-main.sh"

work=$(mktemp -d "${TMPDIR:-/tmp}/tag-on-main.XXXXXX")
trap 'rm -rf "$work"' EXIT

# Independent of the developer's own configuration, which may sign every tag
# and commit or install hooks.
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_SYSTEM=/dev/null
export GIT_AUTHOR_NAME=Muster GIT_AUTHOR_EMAIL=muster@example.com
export GIT_COMMITTER_NAME=Muster GIT_COMMITTER_EMAIL=muster@example.com

failures=0

# check <name> <want-exit> <tag> <expected substring>
check() {
    local name="$1" want="$2" tag="$3" expected="$4" output status=0
    output=$(cd "$work/clone" && TAG="$tag" bash "$script" 2>&1) || status=$?

    if [ "$status" != "$want" ]; then
        printf 'FAIL %s: exit %d, want %d\n%s\n' "$name" "$status" "$want" "$output"
        failures=$((failures + 1))
        return
    fi

    case "$output" in
        *"$expected"*) printf 'ok   %s\n' "$name" ;;
        *)
            printf 'FAIL %s: output does not mention "%s"\n%s\n' "$name" "$expected" "$output"
            failures=$((failures + 1))
            ;;
    esac
}

commit() { git -C "$work/origin" commit --quiet --allow-empty -m "$1"; }
tag() { git -C "$work/origin" tag -a "$1" -m "$1"; }

git init --quiet --initial-branch=main "$work/origin"
commit "first"
tag v0.1.0
commit "second"
tag v0.2.0

# The changelog branch, tagged before its squash reached main.
git -C "$work/origin" switch --quiet -c changelog
commit "changelog"
tag v0.3.0

git -C "$work/origin" switch --quiet main
commit "changelog, squashed"

git clone --quiet "$work/origin" "$work/clone"

# A branch named like a release, on main, with no tag behind it: resolving the
# short name would accept it.
git -C "$work/clone" branch --quiet v9.9.9 origin/main

check "an older commit on main" 0 v0.1.0 "which is on main"
check "a commit behind the tip of main" 0 v0.2.0 "which is on main"
check "a commit only on a branch" 1 v0.3.0 "which is not on main"
check "a tag that does not exist" 1 v9.9.9 "could not resolve tag"

# main moves on after the checkout, and the tag is on the new tip.
commit "after the clone"
tag v0.4.0
git -C "$work/clone" fetch --quiet origin "refs/tags/v0.4.0:refs/tags/v0.4.0"
check "the tip of main, newer than the checkout's" 0 v0.4.0 "which is on main"

# Without main there is no answer, and no answer is a refusal - even though the
# clone still has an origin/main that would say yes.
git -C "$work/clone" remote set-url origin "$work/missing"
check "main cannot be fetched" 1 v0.1.0 "could not fetch main"

if [ "$failures" -gt 0 ]; then
    printf '\n%d checks failed\n' "$failures"
    exit 1
fi

printf '\nall checks passed\n'
