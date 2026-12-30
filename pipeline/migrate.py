# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""One-time split of .queue.yml into the state files of .state/port/.

Run `python -m pipeline migrate` on the latest main right before the first
orchestrator tick, commit the result, then delete this module.
"""

from pathlib import Path

import yaml

from . import github, orchestrator, state

# Work that had started is in flight; the pull request says how far it is.
PORTING = ("queued", "ci-running", "publishing")


def migrate():
    queue = yaml.safe_load(Path(".queue.yml").read_text())["packages"]
    # The orchestrator only handles the pull requests of the bot. A port whose
    # pull request someone else opened would get a new worker on every tick.
    foreign = {
        pr["head"]["ref"].removeprefix("package/"): pr
        for pr in github.get_all(
            f"repos/{orchestrator.REPO}/pulls?state=open&per_page=100"
        )
        if pr["head"]["ref"].startswith("package/")
        and pr["user"]["login"] != orchestrator.BOT
    }
    for item in queue:
        pkg = state.normalize(item["pkg"])
        # A package on main is ported: it has no state.
        if item["status"] == "published" or not orchestrator.is_port(pkg):
            continue
        entry = {
            "status": "porting" if item["status"] in PORTING else item["status"],
            "notes": item["notes"],
        }
        if entry["status"] == "porting" and pkg in foreign:
            pr = foreign[pkg]
            entry["status"] = "needs-maintainer"
            entry["notes"] = (
                f"{item['notes'].rstrip()}\n\n"
                f"Pull request #{pr['number']} was opened by {pr['user']['login']}, not by the bot,"
                " so the orchestrator neither repairs nor merges it. Finish it by hand, or close it"
                " and set `status: porting` to have a worker open a new one.\n"
            )
        state.write(pkg, entry)
    Path(".queue.yml").unlink()
