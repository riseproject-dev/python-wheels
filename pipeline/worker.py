# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The final step of a worker run: push what the session left.

The session edits its state file in the checkout and never commits it. This
step puts that file alone in a commit on main. When the session failed or
left no valid file, it records `needs-maintainer` with a link to the run
instead, so the package or the version does not get a worker on every tick.

A triage session pushes nothing. When it finds that the package needs a port,
it leaves `docs/packages/<pkg>.yaml` in the checkout and the status `triaged`.
This step checks that file in code and puts it alone in a commit on main,
before the state file. A file that fails a check is not pushed, and the
package becomes `needs-maintainer` with the reason.

A port session pushes its own work to `package/<pkg>`. A backfill session
pushes nothing: it leaves its fix as one commit on top of the checkout. This
step checks that commit in code, pushes it to main, and removes `run` from
the state file so that the orchestrator dispatches the version again. A
commit that fails a check is not pushed, and the version becomes
`needs-maintainer` with the reason.

A trial run, dispatched on another branch than main, pushes nothing: with
`dry_run` this step prints what a run on main would have pushed.
"""

import os
import re
import subprocess
from pathlib import Path

import yaml

from . import orchestrator, state
from .orchestrator import pending_versions

# Many workers can end together and push to main at the same time.
PUSH_ATTEMPTS = 6


class Refused(Exception):
    """The fix commit or the package file fails a check. The message is the reason."""


def git(*args, check=True):
    return subprocess.run(
        ["git", *args], check=check, stdout=subprocess.PIPE, text=True
    ).stdout


def declared(text):
    """The versions entries of a package file, by version."""
    data = yaml.safe_load(text) or {}
    return {str(entry["version"]): entry for entry in data.get("versions") or []}


def check_package_file(name, old, new):
    """Refuse a change of docs/packages/<name>.yaml that removes something or adds a version.

    `old` and `new` are the text of the file before and after the commit, and
    `new` is a file that pending_versions.py accepts.
    """
    old, new = declared(old), declared(new)
    if added := sorted(new.keys() - old.keys()):
        raise Refused(f"it adds {name} {', '.join(added)}")

    def published(entry):
        """What only the publish job of a build writes, by target."""
        return {
            item["python"]: (item.get("filename"), item.get("sha256"))
            for item in entry.get("files") or []
            if "filename" in item or "sha256" in item
        }

    for version, entry in old.items():
        if version not in new:
            raise Refused(f"it removes {name} {version}")
        if entry.get("tag") != new[version].get("tag"):
            raise Refused(f"it changes the release tag of {name} {version}")
        kept = {item["python"] for item in new[version].get("files") or []}
        for item in entry.get("files") or []:
            if item["python"] not in kept:
                raise Refused(
                    f"it removes the target {item['python']} of {name} {version}"
                )
        if published(entry) != published(new[version]):
            raise Refused(f"it changes the published files of {name} {version}")


def check_port_file(pkg):
    """Refuse docs/packages/<pkg>.yaml unless it declares one version to port, and return that version.

    The file is what the orchestrator counts the riscv64 jobs of the port
    from, and what the build of its pull request and its backfill build.
    """
    file = Path(f"docs/packages/{pkg}.yaml")
    if not file.is_file():
        raise Refused(f"the session left `triaged` without {file}")
    if Path(f".github/workflows/build-{pkg}.yml").exists():
        raise Refused("main already has a build workflow for the package")
    # load_versions exits on a file it rejects, and anything can raise on a
    # file whose structure it does not expect.
    try:
        entries = pending_versions.load_versions(pkg)
        data = yaml.safe_load(file.read_text())
        name = state.normalize(str(data.get("package-name", "")))
        missing = [
            field
            for field in ("source-code", "license")
            if not (isinstance(data.get(field), str) and data[field].strip())
        ]
        versions = [str(entry["version"]) for entry in entries]
        published = "deprecated" in data or any(
            "tag" in entry or any("filename" in item for item in entry["files"])
            for entry in entries
        )
        matrix, _ = pending_versions.python_matrix(pkg, entries, set(versions))
    except (SystemExit, Exception) as error:  # noqa: BLE001
        raise Refused(f"{file} is not valid: {error!r}") from None
    if name != pkg:
        raise Refused(f"the `package-name` of {file} is not {pkg}")
    if missing:
        raise Refused(f"{file} has no {' and no '.join(missing)}")
    if len(versions) != 1:
        raise Refused(f"{file} declares {len(versions)} versions instead of one")
    if published:
        raise Refused(f"{file} declares a published or a deprecated package")
    if not matrix:
        raise Refused(f"no target of {pkg} {versions[0]} can be built for riscv64")
    return versions[0]


def check_fix(pkg):
    """Refuse the commit at HEAD unless it is a valid `<pkg>: fix build` commit."""
    if len(git("rev-list", "--parents", "-1", "HEAD").split()) != 2:
        raise Refused("it is a merge commit")
    message = git("log", "-1", "--format=%B")
    if message.splitlines()[0] != f"{pkg}: fix build":
        raise Refused(f"its subject is not `{pkg}: fix build`")
    if not re.search(r"^Signed-off-by: .+ <.+>$", message, re.MULTILINE):
        raise Refused("it is not signed off")
    identity = git("log", "-1", "--format=%an <%ae>%n%cn <%ce>")
    names = orchestrator.members(pkg)
    # The name of a package is not an attribution, whatever words it contains.
    for name in sorted({pkg, *names}, key=len, reverse=True):
        message = message.replace(name, "")
    for args, text in ((["-"], message), (["--identity", "-"], identity)):
        checked = subprocess.run(
            ["ci_scripts/check_no_ai_attribution.sh", *args],
            input=text,
            text=True,
            check=False,
        )
        if checked.returncode:
            raise Refused("it fails ci_scripts/check_no_ai_attribution.sh")

    workflow = f".github/workflows/build-{pkg}.yml"
    files = {f"docs/packages/{name}.yaml": name for name in names}
    patches = tuple(f"patches/{name}/" for name in {pkg, *names})
    changed = git(
        "diff-tree", "--no-commit-id", "--name-only", "--no-renames", "-r", "HEAD"
    ).splitlines()
    for file in changed:
        if file != workflow and file not in files and not file.startswith(patches):
            raise Refused(f"it touches {file}, which is not a file of {pkg}")

    def content(revision, file):
        """The file at that revision, or nothing when the revision does not have it."""
        shown = subprocess.run(
            ["git", "show", f"{revision}:{file}"],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        return shown.stdout if shown.returncode == 0 else ""

    for file, name in files.items():
        if file in changed:
            try:
                # Reads the checkout, which is at HEAD.
                pending_versions.load_versions(name)
            # load_versions exits on a file it rejects, and anything can
            # raise on a file whose structure it does not expect.
            except (SystemExit, Exception) as error:  # noqa: BLE001
                raise Refused(f"{file} is not valid: {error!r}") from None
            check_package_file(name, content("HEAD~", file), content("HEAD", file))
    if not Path(workflow).is_file():
        raise Refused("it removes the workflow")
    if content("HEAD", workflow).count("continue-on-error") > content(
        "HEAD~", workflow
    ).count("continue-on-error"):
        raise Refused("it adds continue-on-error to the workflow")


def fix_commit(pkg, dry_run):
    """Check the commit the session left on top of the checkout, and rebase it on main.

    Returns False when the session left no commit, and raises Refused when what
    it left must not be pushed. In a dry run the base is the commit the worker
    run started on, and nothing is rebased.
    """
    base = os.environ["GITHUB_SHA"] if dry_run else "origin/main"
    commits = git("rev-list", f"{base}..HEAD").split()
    if not commits:
        return False
    if len(commits) > 1:
        raise Refused(f"the session left {len(commits)} commits instead of one")
    if not dry_run:
        rebased = subprocess.run(
            ["git", "rebase", "--quiet", "origin/main"], check=False
        )
        if rebased.returncode:
            subprocess.run(["git", "rebase", "--abort"], check=False)
            raise Refused("it does not rebase on main")
    check_fix(pkg)
    return True


def needs_maintainer(entry, reason, run_url):
    """The state file with the status `needs-maintainer` and the reason in its notes.

    It keeps `run`: the maintainer who sets `backfilling` again decides whether
    that run gets another worker or, with `run` removed, the version a new build.
    """
    entry = entry or {}
    notes = f"{entry.get('notes', '').rstrip()}\n\n{reason}: {run_url}\n"
    kept = {"run": entry["run"]} if "run" in entry else {}
    return {"status": "needs-maintainer", **kept, "notes": notes.lstrip()}


def record(pkg, version, run_url, failed, dry_run, triage=False):
    entry = None if failed else state.read(pkg, version)
    fixed, refusal = False, None
    # The package file of a triaged package, and the version it declares.
    port_file, declared_version = None, None

    if triage and entry is not None and entry["status"] == "triaged":
        try:
            declared_version = check_port_file(pkg)
            port_file = Path(f"docs/packages/{pkg}.yaml").read_text()
        except Refused as error:
            refusal = str(error)
        if port_file is not None and dry_run:
            print(
                f"Package file that a run on main would push to docs/packages/{pkg}.yaml:"
            )
            print(port_file)

    if version is not None and entry is not None:
        # Drop the state file edit, which is in `entry`, so that the commit
        # of the session can be rebased.
        git("reset", "--quiet", "--hard")
        if not dry_run:
            git("fetch", "--quiet", "origin", "main")
        try:
            fixed = fix_commit(pkg, dry_run)
        except Refused as error:
            refusal = str(error)
        # Whatever a check trips on, the commit is not pushed and the version
        # goes to the maintainer instead of to another session.
        except Exception as error:  # noqa: BLE001
            refusal = f"a check of it failed with {error!r}"
        if fixed and dry_run:
            print("Fix commit that a run on main would push:")
            print(git("show", "--stat", "HEAD"))
        elif fixed:
            pushed = subprocess.run(["ci_scripts/safe_push_main.sh"], check=False)
            if pushed.returncode:
                subprocess.run(["git", "rebase", "--abort"], check=False)
                fixed, refusal = False, "the push to main failed"

    if not dry_run:
        # Leave whatever the session checked out and take the latest main.
        git("fetch", "--quiet", "origin", "main")
        git("checkout", "--quiet", "--force", "--detach", "origin/main")
        git("clean", "--quiet", "--force", "-d", ".state", "docs/packages")

    if port_file is not None and not dry_run:
        # The package file goes to main alone, before the state file that
        # says the package is triaged.
        file = f"docs/packages/{pkg}.yaml"
        Path(file).write_text(port_file)
        git("add", file)
        if subprocess.run(
            ["git", "diff", "--cached", "--quiet"], check=False
        ).returncode:
            message = f"{pkg}: declare version {declared_version}"
            git("commit", "--quiet", "--signoff", "--message", message)
            if not state.push_main(PUSH_ATTEMPTS):
                git("reset", "--quiet", "--hard", "origin/main")
                refusal = "the push to main failed"

    if entry is None:
        entry = needs_maintainer(
            state.read(pkg, version),
            "The worker session failed or left no valid state file",
            run_url,
        )
    elif refusal:
        what = "package file" if triage else "fix commit"
        entry = needs_maintainer(
            entry, f"The {what} was not pushed, {refusal}", run_url
        )
    elif triage and entry["status"] in ("queued", "porting"):
        reason = "The triage session left no decision"
        entry = needs_maintainer(entry, reason, run_url)
    elif fixed:
        # No run: the orchestrator dispatches the version again.
        entry = {
            key: value for key, value in entry.items() if key not in ("run", "rerun")
        }
    elif version is None and not triage and entry["status"] in ("queued", "triaged"):
        # A port worker handled the package: it no longer waits for one.
        entry = entry | {"status": "porting"}
    elif version is not None and entry["status"] == "backfilling":
        if not entry.get("rerun"):
            reason = (
                "The session left `backfilling` with neither a fix commit nor `rerun`"
            )
            entry = needs_maintainer(entry, reason, run_url)
        elif (
            "run" not in entry
            or (orchestrator.build_run(entry["run"]) or {}).get("run_attempt") != 1
        ):
            reason = "The session asked for a rerun of a run that was already rerun or cannot be read"
            entry = needs_maintainer(entry, reason, run_url)

    if dry_run:
        print(
            f"State file that a run on main would commit to {state.path(pkg, version)}:"
        )
        print(yaml.safe_dump(entry, sort_keys=False, allow_unicode=True))
        return
    state.write(pkg, entry, version)
    name = f"{pkg} {version}" if version else pkg
    state.push(f"state: {name} is {entry['status']}", PUSH_ATTEMPTS)
