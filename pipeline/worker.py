# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The final step of a port worker run: commit the state file of its package.

The session edits `.state/port/<pkg>.yaml` in its checkout and never commits
it. This step puts that file alone in a commit on main. When the session
failed or left no valid file, it records `needs-maintainer` with a link to
the run instead, so the package does not get a worker on every tick.
"""

import subprocess

from . import state


def record(pkg, run_url, failed):
    entry = None if failed else state.read(pkg)

    # Leave whatever the session checked out and take the latest main.
    subprocess.run(["git", "fetch", "--quiet", "origin", "main"], check=True)
    subprocess.run(
        ["git", "checkout", "--quiet", "--force", "--detach", "origin/main"], check=True
    )
    subprocess.run(["git", "clean", "--quiet", "--force", "-d", ".state"], check=True)

    if entry is None:
        notes = (state.read(pkg) or {}).get("notes", "")
        failure = f"The worker session failed or left no valid state file: {run_url}"
        entry = {
            "status": "needs-maintainer",
            "notes": f"{notes.rstrip()}\n\n{failure}\n".lstrip(),
        }
    state.write(pkg, entry)
    state.push(f"state: {pkg} is {entry['status']}")
