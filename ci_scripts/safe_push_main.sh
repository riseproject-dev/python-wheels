#!/bin/sh
# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT

# Push the current HEAD to origin/main safely under heavy concurrent-agent
# load, retrying on races and refusing to push a branch that isn't actually
# based on the latest origin/main.
#
# This repo has many agents committing directly to main concurrently (queue
# bookkeeping, new gotchas, small tooling fixes). Two failure modes have
# already happened in practice:
#   1. A plain `git push origin main` pushes the wrong thing when the local
#      branch isn't named "main" (pushes the local main ref, which may be
#      stale, instead of HEAD).
#   2. A worktree that ends up on a stale base (e.g. after a `git reset` or
#      a rebase that didn't actually pick up the latest fetch) can produce a
#      commit that, once pushed, *deletes* content other agents already
#      landed - a silent revert, not a merge conflict, so git alone won't
#      stop it. This nearly happened once already (~70 lines of other
#      agents' work would have been reverted) and was only caught by an
#      ad hoc `git diff | grep` before push.
#
# This script closes both: it always pushes HEAD (never a possibly-stale
# local branch), verifies immediately before pushing that origin/main is
# actually an ancestor of HEAD (i.e. you rebased onto the real latest, not
# some earlier snapshot), and retries fetch+rebase+push a bounded number of
# times on a race with another agent's concurrent push.
#
# Usage:
#     ci_scripts/safe_push_main.sh
#
# Run it as the very last step, once your commit(s) are ready. It does not
# commit anything for you and does not touch files other than doing the
# rebase itself; if the rebase hits a real conflict (two agents edited the
# same lines) it stops and leaves you to resolve it by hand - that case
# needs a human/agent decision, not automation.

set -eu

cd "$(git rev-parse --show-toplevel)"

max_attempts=5
attempt=1

# Prints "<distinct pkg count> <duplicated pkg count>" for the .queue.yml on
# stdin; exits non-zero with the reason on stdout if it does not have the
# expected shape. The real file is a mapping with a single `packages:` key
# holding the list of entries (a bare list is accepted too); every entry must
# be a mapping with a `pkg`.
queue_stats='
import sys, collections, yaml
try:
    data = yaml.safe_load(sys.stdin)
    if isinstance(data, dict):
        if not isinstance(data.get("packages"), list):
            raise ValueError("top level mapping has no `packages` list")
        items = data["packages"]
    elif isinstance(data, list):
        items = data
    else:
        raise ValueError("top level is neither a mapping with a `packages` list nor a list")
    for n, i in enumerate(items):
        if not isinstance(i, dict) or "pkg" not in i:
            raise ValueError("entry %d is not a mapping with a `pkg`" % n)
    count = collections.Counter(i["pkg"] for i in items)
except Exception as e:
    print(str(e).replace(chr(10), " "))
    sys.exit(1)
print(len(count), sum(1 for n in count.values() if n > 1))
'

while [ "$attempt" -le "$max_attempts" ]; do
    git fetch origin main --quiet

    if ! git merge-base --is-ancestor origin/main HEAD; then
        echo "HEAD is not based on the latest origin/main - rebasing (attempt $attempt/$max_attempts)" >&2
        if ! git rebase origin/main; then
            echo "rebase hit a real conflict - resolve it by hand, then re-run this script" >&2
            exit 1
        fi
    fi

    # Belt-and-braces: after rebasing, .queue.yml must still parse and must
    # not have lost packages that origin/main has. A shrinking set of distinct
    # packages is a strong signal something upstream got silently dropped
    # rather than merged. The raw entry count is not used: a duplicated `pkg`
    # entry may legitimately be merged into one, which lowers that count
    # without losing a package.
    if ! new_stats=$(python3 -I -c "$queue_stats" < .queue.yml); then
        echo "REFUSING TO PUSH: .queue.yml does not have the expected shape, a 'packages:' list of entries with a 'pkg' ($new_stats)." >&2
        echo "Fix the YAML (nested quotes are the usual cause), then re-run this script." >&2
        exit 1
    fi
    old_stats=$(git show origin/main:.queue.yml 2>/dev/null | python3 -I -c "$queue_stats" 2>/dev/null || echo "0 0")
    old_pkgs=${old_stats% *}
    old_dups=${old_stats#* }
    new_pkgs=${new_stats% *}
    new_dups=${new_stats#* }
    if [ "$new_pkgs" -lt "$old_pkgs" ]; then
        echo "REFUSING TO PUSH: .queue.yml would drop from $old_pkgs to $new_pkgs distinct packages." >&2
        echo "This looks like a stale-base revert, not an intentional edit. Fix your branch first." >&2
        exit 1
    fi
    if [ "$new_dups" -gt "$old_dups" ]; then
        echo "REFUSING TO PUSH: .queue.yml would raise duplicated pkg values from $old_dups to $new_dups." >&2
        echo "Merge the new duplicate entries into the existing ones first." >&2
        exit 1
    fi

    if git push origin HEAD:main; then
        exit 0
    fi

    echo "push rejected (race with a concurrent push) - retrying" >&2
    attempt=$((attempt + 1))
done

echo "gave up after $max_attempts attempts - check for a persistent problem" >&2
exit 1
