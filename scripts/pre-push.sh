#!/usr/bin/env bash
# Block direct pushes to the default branch.
#
# A client-side guard that keeps work on branches and pull requests. Install it
# in a clone with:
#
#     ln -sf ../../scripts/pre-push.sh .git/hooks/pre-push
#
# Escape hatch for bootstrap emergencies: `git push --no-verify`.
set -u

protected="refs/heads/main"
status=0

while read -r local_ref local_sha remote_ref remote_sha; do
    # Deleting a remote branch is always fine.
    if [ "$local_sha" = "0000000000000000000000000000000000000000" ]; then
        continue
    fi
    if [ "$remote_ref" = "$protected" ]; then
        echo "pre-push: refusing to push to ${protected#refs/heads/}." >&2
        echo "  Work on a branch and open a PR: git push origin HEAD:refs/heads/<issue>-<slug>" >&2
        echo "  (bootstrap emergency only: git push --no-verify)" >&2
        status=1
    fi
done

exit $status
