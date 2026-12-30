# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""What PyPI changed for the packages that have a docs/packages file.

Upstream can release a version, it can yank one that RISE published, and it
can start to ship a package for riscv64, or as pure Python, which retires the
build of RISE. A tick reads all of it from PyPI and records each in
docs/packages/<pkg>.yaml: it declares the version, marks the versions
`yanked: true` or the package `deprecated:`, in one commit per package that
goes straight to main, like a state commit.

RISE builds only what upstream does not ship. So a version is declared with
the targets that upstream does not ship for riscv64, and never when upstream
ships them all. A commit also drops what RISE has not built and upstream now
ships for riscv64: the empty slot of a target, and the version that is left
with no file. Once upstream ships every target of its latest release, the
package is retired. `deprecated:` stops nothing: a later release that
upstream ships for riscv64 in part is declared like any other.

Only a release that upstream made since SINCE is declared: an older one is
left to the maintainer. A version whose state file is `parked` is never
declared.

Every tick asks PyPI for every package, through the HTTP cache of the
pipeline. PyPI lets an answer be used for a quarter of an hour, and then
replies `304 Not Modified` to its ETag until the package changes. The cache
keeps only what the pipeline reads of an answer: see github.trim().
"""

import datetime as dt
import logging
import shutil
import subprocess
import sys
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

# A release that upstream made on this day or later is declared by the tick.
SINCE = dt.datetime(2026, 9, 15, tzinfo=dt.timezone.utc)
# The commits that one tick puts on main for what PyPI changed, at most. They
# are few, so that the push is short and seldom races with another one. The
# push of a tick raises the next one, which goes on.
MAX_COMMITS = 10
# The commits of one push. GitHub creates each of them again, which takes a
# few seconds, and a push that loses a race with another one is made again.
BATCH = 10
# The seconds after which a tick starts no other commit. The workflow gives a
# tick half an hour, and the builds are queued after this step.
MAX_SECONDS = 10 * 60
# The versions that the subject of a commit names. With more, it counts them.
NAMED = 3


def packages():
    """The names of the docs/packages files, in order."""
    return sorted(file.stem for file in Path("docs/packages").glob("*.yaml"))


def pypi(name):
    """What PyPI knows of a package, or None when it does not say.

    The answer goes through the HTTP cache, which keeps of it what
    github.trim() does.
    """
    try:
        return github.fetch(f"https://pypi.org/pypi/{name}/json").json()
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


def to_declare(data, info, parked=()):
    """The versions that a package file has to declare, from the oldest to the newest.

    They are the releases that upstream made since SINCE, that the file does
    not declare, and that upstream does not ship for riscv64 for every target
    nor as pure Python. A version of `parked` is never one of them.
    """
    declared = check_versions.declared_versions(data)
    registry = check_versions.get_registry_latest_version(data)
    found, _, _ = check_versions.versions_to_declare(info, registry, declared, SINCE)
    return [version for version in found if version not in parked]


def retired(name, data, info, parked=()):
    """Why RISE no longer has to build a package, or None when it still has to.

    Upstream ships its latest release for riscv64, for every target that
    RISE would build, or as pure Python. The package is only retired once the
    registry reaches up to that release: no version before it is left to
    declare, and every declared version is published. A latest release that
    upstream ships for riscv64 in part is itself a version to declare. A
    version of `parked` holds nothing back.

    The latest release can be one that the file declares: upstream uploaded
    its riscv64 wheels after RISE built it. The package is retired then too,
    but never for a pure Python release, which RISE may build from the sdist
    with its extension.
    """
    registry = check_versions.get_registry_latest_version(data)
    latest = info["info"]["version"]
    if registry is None:
        return None
    declared = check_versions.declared_versions(data)
    entries = data["versions"]
    to_build, _, _ = check_versions.versions_to_declare(info, registry, declared)
    if set(to_build) - set(parked) or any(map(pending_versions.is_pending, entries)):
        return None
    url = info["info"]["package_url"]
    pure = check_versions.is_pure_python_wheel(info, latest)
    if not check_versions.shipped_upstream(info, latest):
        return None
    if Version(registry) >= Version(latest):
        if pure:
            return None
    elif pure:
        return f"{name} v{latest} switched to pure Python wheels only: {url}"
    wheels = check_versions.matching_riscv64_wheels(info, latest)
    listed = "\n".join(
        f"- {python}: {file}" for python, files in wheels.items() for file in files
    ) or "\n".join(
        # A py3-none wheel serves every Python.
        f"- {file['filename']}"
        for file in info["releases"][latest]
        if "riscv64" in file["filename"] and file["filename"].endswith(".whl")
    )
    return f"{name} v{latest} has riscv64 wheels on PyPI: {url}\n\n{listed}"


def declaration(name, text, versions, info):
    """The commit that declares those versions in a package file whose text is given.

    Returns its message, the new text of the file and the versions.
    """
    text, versions = check_versions.declare_in_text(text, versions, info)
    entries = {
        str(entry["version"]): entry for entry in yaml.safe_load(text)["versions"]
    }
    if len(versions) > NAMED:
        subject = f"{name}: declare {len(versions)} versions"
    else:
        subject = f"{name}: declare {', '.join(f'v{version}' for version in versions)}"
    listed = "\n".join(
        f"- v{version}: {', '.join(item['python'] for item in entries[version]['files'])}"
        for version in versions
    )
    message = (
        f"{subject}\n\nUpstream released them since {SINCE:%Y-%m-%d}, and does not "
        f"ship these targets for riscv64:\n\n{listed}\n"
    )
    return message, text, versions


def change(name, parked=()):
    """What PyPI asks to change in docs/packages/<name>.yaml, or None.

    Returns the message of the commit, the new content of the file and the
    versions that the commit declares. The message of a deprecation names the
    `<name> riscv64 support` issue, which GitHub links to the commit and
    leaves open. Nothing is written.

    What RISE has not built and upstream now ships for riscv64 is dropped
    first, so that it neither gets built nor holds a deprecation back. A
    version is declared in a commit of its own, once the file has nothing to
    drop and no version to mark: a commit does one or the other. `parked`
    lists the versions that are never declared.
    """
    text = Path(f"docs/packages/{name}.yaml").read_text()
    data = yaml.safe_load(text) or {}
    if not data.get("versions"):
        return None
    info = pypi(name)
    if info is None:
        return None
    text, dropped = check_versions.drop_shipped_targets(text, info)
    if dropped:
        data = yaml.safe_load(text)
    versions = yanked(data, info)
    # A file that is `deprecated:` already is followed like any other, and
    # is not deprecated twice.
    reason = None if "deprecated" in data else retired(name, data, info, parked)
    if not versions and not reason and not dropped:
        if new := to_declare(data, info, parked):
            return declaration(name, text, new, info)
        return None
    marked = ", ".join(f"v{version}" for version in versions)
    if versions:
        text = mark_yanked(text, versions)
    shipped = "Upstream ships them for riscv64, and RISE has not built them:\n\n" + "\n".join(
        f"- v{version}: {', '.join(targets) if targets else 'every target, version removed'}"
        for version, targets in dropped.items()
    )
    if not reason and not dropped:
        return f"{name}: mark {marked} yanked upstream", text, []
    if reason:
        message = f"{name}: deprecate our wheel\n\n{reason}\n"
        if dropped:
            message += f"\n{shipped}\n"
    else:
        message = f"{name}: drop the targets that upstream ships\n\n{shipped}\n"
    if versions:
        message += f"\n{marked} yanked on PyPI, marked `yanked: true`.\n"
    if not reason:
        return message, text, []
    if issue := open_issue(name):
        message += f"\nFixes #{issue}\n"
    return message, f"deprecated:\n{text}", []


def commit(name, message, content, declares=()):
    """Give that content to docs/packages/<name>.yaml in one local commit, and return whether it was made.

    The commit also has the patches of the versions that it declares: each
    one gets a copy of the patches of the version before it. The checkout has
    no other change. A file that pending_versions.py rejects is not
    committed: the checkout is then as it was.
    """
    file = Path(f"docs/packages/{name}.yaml")
    before = check_versions.declared_versions(yaml.safe_load(file.read_text()))
    file.write_text(content)
    paths = [str(file)]
    created = []
    try:
        # load_versions exits on a file it rejects.
        pending_versions.load_versions(name)
        if declares:
            created = check_versions.carry_over_patches(name, list(declares), before)
        paths += [str(Path("patches") / patch) for patch in created]
        subprocess.run(["git", "add", "--", *paths], check=True)
        subprocess.run(
            ["git", "commit", "--quiet", "--signoff", "--message", message, "--", *paths],
            check=True,
        )
        return True
    except (SystemExit, Exception) as error:  # noqa: BLE001
        log.error("%s: the commit `%s` was not made: %s", name, message.splitlines()[0], error)
        for patch in created:
            shutil.rmtree(check_versions.PATCHES_DIR / patch, ignore_errors=True)
        subprocess.run(["git", "reset", "--quiet", "--hard", "HEAD"], check=True)
        return False


def push(commits):
    """Put the last local commits on main, and return whether main got them.

    `commits` is their number. Commits that main did not get are dropped, and
    the checkout is as it was before them.
    """
    if state.push_main():
        return True
    subprocess.run(["git", "reset", "--quiet", "--hard", f"HEAD~{commits}"], check=True)
    return False
