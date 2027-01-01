#!/usr/bin/env bash
#
# Refuses a release tag whose commit is not on main.
#
# Everything on main arrived through a pull request and its required checks. A
# tag on any other commit - the changelog branch rather than the commit it was
# squashed into, say - would deploy something that never did.
#
# This catches a mistake, not an attacker: the workflow and this script both
# come from the tagged commit.
#
# Run from a checkout with full history. Environment:
#   TAG  the release tag's name
#
# Exit 0 to proceed, 1 to refuse. Anything that cannot be determined refuses.

set -euo pipefail

: "${TAG:?TAG is required}"

# Fully qualified, so a branch of the same name cannot be read instead.
if ! commit=$(git rev-parse --verify --quiet "refs/tags/${TAG}^{commit}"); then
    echo "::error::could not resolve tag ${TAG} to a commit"
    exit 1
fi

# Fetched rather than trusted from the checkout, so the answer does not depend
# on what the checkout happened to bring along.
if ! git fetch --no-tags --quiet origin "+refs/heads/main:refs/remotes/origin/main"; then
    echo "::error::could not fetch main to check that ${TAG} is on it; re-run the failed job"
    exit 1
fi

# 0 is an ancestor, 1 is not, anything else is git failing to answer.
status=0
git merge-base --is-ancestor "$commit" refs/remotes/origin/main || status=$?

case "$status" in
    0) echo "${TAG} points at ${commit}, which is on main." ;;
    1)
        echo "::error::${TAG} points at ${commit}, which is not on main. Tag the commit that was merged."
        exit 1
        ;;
    *)
        echo "::error::git could not tell whether ${commit} is on main (exit ${status})"
        exit 1
        ;;
esac
