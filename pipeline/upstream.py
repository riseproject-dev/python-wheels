# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""What PyPI changed for the packages that main builds.

Upstream can yank a version that RISE published, and it can start to ship a
package for riscv64, or as pure Python, which retires the build of RISE. A tick
reads both from PyPI and records each in docs/packages/<pkg>.yaml: it marks
the versions `yanked: true` or the package `deprecated:`, in one commit that
goes straight to main, like a state commit.

No version is declared here. A new version upstream is left to the
maintainer: `ci_scripts/check_versions.py --summary` lists them.

PyPI answers with every release of a package, which is megabytes for some. So
a tick asks only for the packages whose turn it is, and keeps none of the
answers: the day has SLOTS turns, and a package always has the same one.
"""

import logging
import subprocess
import sys
import time
import zlib
from pathlib import Path
from urllib.parse import quote

import yaml
from packaging.version import Version

from . import github, state

sys.path.append(str(Path(__file__).resolve().parent.parent / "ci_scripts"))
import check_versions
import pending_versions
from github_issues import TITLE_RE

log = logging.getLogger(__name__)

# The seconds of one turn, and the turns of a day. A tick runs every quarter
# of an hour at least.
TURN = 15 * 60
SLOTS = 24 * 60 * 60 // TURN


def due(names, now=None):
    """The names whose turn it is at the time `now`, which is this moment by default."""
    turn = int((time.time() if now is None else now) // TURN) % SLOTS
    return [name for name in names if zlib.crc32(name.encode()) % SLOTS == turn]


def pypi(name):
    """What PyPI knows of a package, or None when it does not say. The answer is not kept."""
    url = f"https://pypi.org/pypi/{name}/json"
    session = github.session()
    try:
        with session.cache_disabled():
            response = session.get(url, timeout=30)
        log.debug("GET %s: %s %s", url, response.status_code, response.reason)
        response.raise_for_status()
        return response.json()
    except (OSError, ValueError) as error:
        log.warning("PyPI did not answer for %s: %s", name, error)
        return None


def open_issue(name):
    """The number of the oldest open `<name> riscv64 support` issue, or None."""
    query = f'repo:{state.REPO} is:issue is:open in:title "{name} riscv64 support"'
    found = github.get(
        f"search/issues?q={quote(query)}&sort=created&order=asc&per_page=100"
    )
    for issue in found["items"]:
        # The search also finds the issue of a package whose name only starts alike.
        title = TITLE_RE.match(issue["title"])
        if title and state.normalize(title.group(1)) == name:
            return issue["number"]
    return None


def yanked(data, info):
    """The published versions of a package file that PyPI yanked whole and that the file does not mark."""
    releases = info.get("releases") or {}
    found = []
    for entry in data.get("versions") or []:
        files = releases.get(str(entry["version"])) or []
        if (
            any("filename" in item for item in entry.get("files") or [])
            and "yanked" not in entry
            and files
            and all(file.get("yanked") for file in files)
        ):
            found.append(str(entry["version"]))
    return found


def mark_yanked(text, versions):
    """The text of a package file with `yanked: true` right after the `tag:` of each of those versions.

    The rest of the file is kept byte for byte. The Simple API renders the
    mark as the `data-yanked` of PEP 592.
    """
    lines = text.splitlines()
    # From the bottom, so that the blocks above stay where they are.
    for start, end in reversed(list(pending_versions.version_blocks(lines))):
        version = str(yaml.safe_load("\n".join(lines[start:end]))[0].get("version"))
        tag = next(
            (line for line in range(start, end) if lines[line].startswith("  tag:")),
            None,
        )
        if version in versions and tag is not None:
            lines.insert(tag + 1, "  yanked: true")
    return "\n".join(lines) + "\n"


def retired(name, data, info):
    """Why RISE no longer has to build a package, or None when it still has to.

    Upstream ships its latest release for riscv64, for any Python that RISE
    targets, or as pure Python. The package is only retired once the registry
    reaches up to that release: no version before it is left to declare, and
    every declared version is published.
    """
    registry = check_versions.get_registry_latest_version(data)
    latest = info["info"]["version"]
    if registry is None or Version(registry) >= Version(latest):
        return None
    declared = check_versions.declared_versions(data)
    to_build, _ = check_versions.versions_to_declare(info, registry, declared)
    if to_build or any(map(pending_versions.is_pending, data["versions"])):
        return None
    url = info["info"]["package_url"]
    if check_versions.has_any_riscv64_wheel(info, latest):
        wheels = check_versions.matching_riscv64_wheels(info, latest)
        listed = "\n".join(
            f"- {python}: {file}" for python, files in wheels.items() for file in files
        )
        return f"{name} v{latest} has riscv64 wheels on PyPI: {url}\n\n{listed}"
    if check_versions.is_pure_python_wheel(info, latest):
        return f"{name} v{latest} switched to pure Python wheels only: {url}"
    return None


def change(name):
    """What PyPI asks to change in docs/packages/<name>.yaml, or None.

    Returns the message of the commit and the new content of the file. The
    message of a deprecation names the `<name> riscv64 support` issue, which
    GitHub links to the commit and leaves open.
    Nothing is written.
    """
    text = Path(f"docs/packages/{name}.yaml").read_text()
    data = yaml.safe_load(text) or {}
    if "deprecated" in data or not data.get("versions"):
        return None
    info = pypi(name)
    if info is None:
        return None
    versions = yanked(data, info)
    reason = retired(name, data, info)
    if not versions and not reason:
        return None
    marked = ", ".join(f"v{version}" for version in versions)
    if versions:
        text = mark_yanked(text, versions)
    if not reason:
        return f"{name}: mark {marked} yanked upstream", text
    message = f"{name}: deprecate our wheel\n\n{reason}\n"
    if versions:
        message += f"\n{marked} yanked on PyPI, marked `yanked: true`.\n"
    if issue := open_issue(name):
        message += f"\nFixes #{issue}\n"
    return message, f"deprecated:\n{text}"


def record(name, message, content):
    """Give that content to docs/packages/<name>.yaml in one commit, and put it on main.

    The checkout has no other change. Returns whether main got the commit:
    one that it did not get is dropped, and the file is as it was.
    """
    file = f"docs/packages/{name}.yaml"
    Path(file).write_text(content)
    commit = ["git", "commit", "--quiet", "--signoff", "--message", message]
    made = subprocess.run([*commit, "--", file], check=False).returncode == 0
    if made and state.push_main():
        return True
    kept = "HEAD~1" if made else "HEAD"
    subprocess.run(["git", "reset", "--quiet", "--hard", kept], check=True)
    return False
