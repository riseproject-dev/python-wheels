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
package becomes `needs-maintainer` with the reason. The one version that the
file declares is the version of the port: this step writes it as `version` in
the state file.

A port session pushes nothing either. It leaves its commits on a local
`package/<pkg>` branch, the description of the pull request in a file, and the
status `porting`. This step checks the commits in code, pushes the branch,
and opens the draft pull request or corrects the title and the description of
the open one. It dispatches no build: it writes `run: null` in the state file,
and the orchestrator dispatches the build of the new commits. Commits that fail
a check are not pushed, and the package
becomes `needs-maintainer` with the reason. So does a package that the
session left `porting` with neither a new commit nor a rerun to ask for: the
orchestrator would launch a worker for it on every tick. A port session does
not choose the version that the port builds: whatever it left, this step
keeps the `version` that the state file has on main.

A backfill session leaves its fix as one commit on top of the checkout. This
step checks that commit in code, pushes it to main, and writes `run: null` in
the state file so that the orchestrator dispatches the version again. A
commit that fails a check is not pushed, and the version becomes
`needs-maintainer` with the reason.

When main does not declare the version of a backfill session, the one commit
declares it instead: it adds that version, and no other, to the package file,
with the patches it needs. The push of that commit builds nothing: this step
writes `run: null` for it too, and the orchestrator dispatches the build of the
version.

The session holds a token that cannot write, and a token of the App lives one
hour, which a session can outlast. This step gets a token of its own.

Nothing is pushed with git. GitHub creates every commit again through its API
and signs it (signed_push.py): main and the package branch get
other commits than the local ones, with the same message and the same content.

A trial run, dispatched on another branch than main, pushes nothing: with
`dry_run` this step prints what a run on main would have pushed.
"""

import os
import re
import subprocess
import time
from pathlib import Path

import yaml

from . import github, orchestrator, signed_push, state
from .orchestrator import pending_versions

# Many workers can end together and push to main at the same time.
PUSH_ATTEMPTS = 6


class Refused(Exception):
    """What the session left fails a check. The message is the reason."""


def git(*args, check=True):
    return subprocess.run(
        ["git", *args], check=check, stdout=subprocess.PIPE, text=True
    ).stdout


def revision(name):
    """The commit that name resolves to, or None."""
    found = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"{name}^{{commit}}"],
        check=False,
        stdout=subprocess.PIPE,
        text=True,
    )
    return found.stdout.strip() or None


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


def declared(text):
    """The versions entries of a package file, by version."""
    data = yaml.safe_load(text) or {}
    return {str(entry["version"]): entry for entry in data.get("versions") or []}


def check_package_file(name, old, new, fixed_targets=False, adds=None):
    """Refuse a change of docs/packages/<name>.yaml that removes something or adds a version.

    `old` and `new` are the text of the file before and after the change, and
    `new` is a file that pending_versions.py accepts. With `fixed_targets`, a
    change that adds a target is refused too. `adds` is the one version that
    the change may add.
    """
    old, new = declared(old), declared(new)
    if added := sorted(new.keys() - old.keys() - {adds}):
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
        added = kept - {item["python"] for item in entry.get("files") or []}
        if fixed_targets and added:
            raise Refused(
                f"it adds the target {', '.join(sorted(added))} to {name} {version}"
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


def attributed(pkg, text, identity=False):
    """Whether text, a message or the identities of a commit, says who or what wrote it."""
    # The name of a package is not an attribution, whatever words it contains.
    for name in sorted({pkg, *orchestrator.members(pkg)}, key=len, reverse=True):
        text = text.replace(name, "")
    checked = subprocess.run(
        ["ci_scripts/check_no_ai_attribution.sh", *(["--identity"] * identity), "-"],
        input=text,
        text=True,
        check=False,
    )
    return checked.returncode != 0


def check_commit(pkg, commit):
    """Refuse a commit that is a merge, is not signed off, says who or what wrote it, or touches a file of another package."""
    if len(git("rev-list", "--parents", "-1", commit).split()) != 2:
        raise Refused("it is a merge commit")
    message = git("log", "-1", "--format=%B", commit)
    if not re.search(r"^Signed-off-by: .+ <.+>$", message, re.MULTILINE):
        raise Refused("it is not signed off")
    identity = git("log", "-1", "--format=%an <%ae>%n%cn <%ce>", commit)
    if attributed(pkg, message) or attributed(pkg, identity, identity=True):
        raise Refused("it fails ci_scripts/check_no_ai_attribution.sh")
    workflow, files, patches = own_files(pkg)
    changed = git(
        "diff-tree", "--no-commit-id", "--name-only", "--no-renames", "-r", commit
    ).splitlines()
    for file in changed:
        if file != workflow and file not in files and not file.startswith(patches):
            raise Refused(f"it touches {file}, which is not a file of {pkg}")
    return changed


def own_files(pkg):
    """The build workflow of pkg, its docs/packages files by name, and the directories of its patches."""
    names = orchestrator.members(pkg)
    return (
        f".github/workflows/build-{pkg}.yml",
        {f"docs/packages/{name}.yaml": name for name in names},
        tuple(f"patches/{name}/" for name in {pkg, *names}),
    )


def check_package_files(pkg, old, new, changed, fixed_targets=False, adds=None):
    """Refuse what the checkout, which is at `new`, changes in the docs/packages files of pkg since `old`.

    `old` gives the text of a file before the change, and `changed` tells
    whether a file is to be checked. `adds` is the one version that the
    change may add.
    """
    for file, name in own_files(pkg)[1].items():
        if not changed(file):
            continue
        try:
            # Reads the checkout.
            pending_versions.load_versions(name)
        # load_versions exits on a file it rejects, and anything can raise on
        # a file whose structure it does not expect.
        except (SystemExit, Exception) as error:  # noqa: BLE001
            raise Refused(f"{file} is not valid: {error!r}") from None
        check_package_file(name, old(file), content(new, file), fixed_targets, adds)


def check_declaration(pkg, version):
    """Refuse the checkout unless a docs/packages file of pkg declares version as a version to build."""
    found = False
    for file, name in own_files(pkg)[1].items():
        entry = declared(content("HEAD", file)).get(version)
        if entry is None:
            continue
        found = True
        if "tag" in entry or any(
            "filename" in item or "sha256" in item for item in entry.get("files") or []
        ):
            raise Refused(f"it declares {name} {version} as published")
        # Reads the checkout, which check_package_files found valid.
        entries = pending_versions.load_versions(name)
        matrix, _ = pending_versions.python_matrix(name, entries, {version})
        if not matrix:
            raise Refused(f"no target of {name} {version} can be built for riscv64")
    if not found:
        raise Refused(f"it does not declare {pkg} {version}")


def check_fix(pkg, version):
    """Refuse the commit at HEAD unless it is a valid fix of the build of version, or a valid declaration of it.

    When no docs/packages file of pkg declares the version before the commit,
    the commit has to declare it: its subject is `<pkg>: add version
    <version>`, and that version is the only one it adds. Otherwise its
    subject is `<pkg>: fix build` and it adds no version.
    """
    changed = check_commit(pkg, "HEAD")
    workflow, files, _ = own_files(pkg)
    declares = not any(version in declared(content("HEAD~", file)) for file in files)
    subject = f"{pkg}: add version {version}" if declares else f"{pkg}: fix build"
    if git("log", "-1", "--format=%s").strip() != subject:
        raise Refused(f"its subject is not `{subject}`")
    check_package_files(
        pkg,
        lambda file: content("HEAD~", file),
        "HEAD",
        changed.__contains__,
        adds=version if declares else None,
    )
    if declares:
        check_declaration(pkg, version)
    if not Path(workflow).is_file():
        raise Refused("it removes the workflow")
    if content("HEAD", workflow).count("continue-on-error") > content(
        "HEAD~", workflow
    ).count("continue-on-error"):
        raise Refused("it adds continue-on-error to the workflow")


def check_branch(pkg, local, remote):
    """Refuse the commits that a push of package/<pkg> adds unless they are a valid port.

    `local` is the commit that the session left the branch on, and `remote`
    the one that GitHub has for it, or None. The checkout is left on `local`.
    """
    known = ["origin/main", *([remote] if remote else [])]
    for commit in git("rev-list", "--reverse", local, "--not", *known).split():
        try:
            check_commit(pkg, commit)
        except Refused as error:
            raise Refused(f"{error} (commit {commit[:10]})") from None
    workflow = own_files(pkg)[0]
    if not content(local, workflow):
        raise Refused(f"it has no {workflow}")
    pushed = content(remote, workflow) if remote else ""
    if pushed and content(local, workflow).count("continue-on-error") > pushed.count(
        "continue-on-error"
    ):
        raise Refused("it adds continue-on-error to the workflow")

    # The package file is the one of main: the orchestrator counts the
    # riscv64 jobs of the port from it. A pull request from before the triage
    # stage brought its own, which the branch on GitHub then has.
    base = git("merge-base", "origin/main", local).strip()

    def old(file):
        return content(base, file) or (content(remote, file) if remote else "")

    for file in own_files(pkg)[1]:
        if content(local, file) and not old(file):
            raise Refused(f"it adds {file}, which a triage worker leaves on main")
        if old(file) and not content(local, file):
            raise Refused(f"it removes {file}")
    git("checkout", "--quiet", "--force", "--detach", local)
    check_package_files(
        pkg,
        old,
        local,
        lambda file: content(local, file) != old(file),
        fixed_targets=True,
    )


def fix_commit(pkg, version, dry_run):
    """Check the commit the session left on top of the checkout, and rebase it on main.

    Returns whether the session left a commit. Raises Refused when what the
    session left must not be pushed. In a dry run the base is the commit the
    worker run started on, and nothing is rebased.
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
    check_fix(pkg, version)
    return True


def push_branch(pkg, dry_run):
    """Check and push the commits that the session left on its local package/<pkg>.

    Returns the commit that GitHub has for the branch afterwards, or None when
    it has no such branch, and whether this pushed. Raises Refused when what
    the session left must not be pushed. In a dry run nothing is pushed, and
    the result is what a run on main would return.

    The branch gets other commits than the local ones: GitHub creates each of
    them again, with the same message and the same content, and signs it
    (signed_push.py). A commit that the configured identity did
    not make cannot be created again as it is, and is refused.
    """
    branch = f"package/{pkg}"
    ref = f"refs/heads/{branch}"
    # What the session fetched, read before the fetch below moves it.
    seen = revision(f"refs/remotes/origin/{branch}")
    listed = git("ls-remote", "origin", ref).split()
    remote = listed[0] if listed else None
    if remote:
        git("fetch", "--quiet", "origin", ref)
    git("fetch", "--quiet", "origin", "main")
    local = revision(ref)
    if local in (None, remote) or not git(
        "rev-list", "--max-count=1", f"origin/main..{local}"
    ):
        return remote, False
    # A branch that does not continue the one on GitHub was rebased. That is
    # allowed only on the commit that the session fetched.
    continues = subprocess.run(
        ["git", "merge-base", "--is-ancestor", remote or local, local], check=False
    )
    if continues.returncode and seen != remote:
        raise Refused(f"it drops commits of {branch} that the session did not fetch")
    check_branch(pkg, local, remote)
    # What GitHub has: every other commit of the branch is new.
    known = ["origin/main", *([remote] if remote else [])]
    if dry_run:
        print(f"Commits that a run on main would push to {branch}:")
        print(git("log", "--stat", local, "--not", *known))
        return local, True
    # The commits are not sent: GitHub creates them again, and signs them. The
    # branch must still be where this step found it: nothing, for a new one.
    for attempt in range(3):
        if attempt:
            time.sleep(10)
        try:
            tip = signed_push.push(local, ref, remote, known, orchestrator.REPO)
        except signed_push.Rejected:
            raise Refused(f"{branch} moved on GitHub while it was pushed") from None
        except signed_push.Error as error:
            raise Refused(f"its commits cannot be signed, {error}") from None
        # The reason is in the log of the step.
        except github.Error:
            continue
        # pull_request() looks at the commits of the branch.
        subprocess.run(["git", "fetch", "--quiet", "origin", ref], check=False)
        return tip, True
    raise Refused("the push failed")


def open_pull_request(pkg):
    """The open pull request of package/<pkg> against main, or None."""
    owner = orchestrator.REPO.partition("/")[0]
    found = github.get(
        f"repos/{orchestrator.REPO}/pulls?state=open&base=main&head={owner}:package/{pkg}"
    )
    return found[0] if found else None


def pull_request(pkg, tip, description, dry_run):
    """Open the draft pull request of package/<pkg>, or correct the open one, and return whether it opened one.

    `tip` is the commit that GitHub has for the branch, and `description` the
    file in which the session left the description. The title is fixed. A
    session that leaves no description changes none. Only a pull request of
    the bot is corrected, and its draft state is never changed.
    """
    if tip is None or not git("rev-list", "--max-count=1", f"origin/main..{tip}"):
        return False
    title = f"{pkg}: add riscv64 build workflow"
    body = description.read_text().strip() if description.is_file() else ""
    if attributed(pkg, body):
        raise Refused("its description fails ci_scripts/check_no_ai_attribution.sh")
    try:
        pr = open_pull_request(pkg)
        if pr is None:
            if not body:
                raise Refused("the session left no description for it")
            if dry_run:
                print(f"Draft pull request that a run on main would open, `{title}`:")
                print(body)
                return True
            github.post(
                f"repos/{orchestrator.REPO}/pulls",
                title=title,
                head=f"package/{pkg}",
                base="main",
                body=body,
                draft=True,
            )
            return True
        changes = {}
        if pr["title"] != title:
            changes["title"] = title
        if body and body != (pr["body"] or "").replace("\r\n", "\n").strip():
            changes["body"] = body
        if not changes or pr["user"]["login"] != orchestrator.BOT:
            return False
        if dry_run:
            print(
                f"A run on main would change the {' and the '.join(changes)} "
                f"of pull request #{pr['number']}, `{title}`:"
            )
            print(body)
            return False
        github.patch(f"repos/{orchestrator.REPO}/pulls/{pr['number']}", **changes)
    # The reason is in the log of the step.
    except github.Error:
        raise Refused("GitHub refused the request") from None
    return False


def can_rerun_build(run):
    """Whether the build run of a version can be read and can still be rerun."""
    build = orchestrator.build_run(run)
    return build is not None and build["run_attempt"] <= orchestrator.MAX_RERUNS


def can_rerun(pkg):
    """Whether the pull request of pkg has a failed run that can still be rerun."""
    try:
        pr = open_pull_request(pkg)
        if pr is None:
            return False
        runs = orchestrator.checks_of(orchestrator.head_runs(pr["head"]["sha"]))
    except github.Error:
        return False
    return any(
        run["run_attempt"] <= orchestrator.MAX_RERUNS
        for run in orchestrator.failed_runs(runs)
    )


def needs_maintainer(entry, reason, run_url):
    """The state file with the status `needs-maintainer` and the reason in its notes.

    It keeps `run`: the maintainer who sets `backfilling` again decides whether
    that run gets another worker or, with `run: null`, the version a new build.
    It keeps the `version` of a port too.
    """
    entry = entry or {}
    notes = f"{entry.get('notes', '').rstrip()}\n\n{reason}: {run_url}\n"
    kept = {field: entry[field] for field in ("version", "run") if field in entry}
    return {"status": "needs-maintainer", **kept, "notes": notes.lstrip()}


def settled_version(pkg, dry_run):
    """The version of the port of pkg, as its state file has it on main, or None.

    In a dry run it is the one of the commit that the worker run started on.
    """
    base = os.environ["GITHUB_SHA"] if dry_run else "origin/main"
    entry = state.parse(content(base, str(state.path(pkg))), port=True)
    return (entry or {}).get("version")


def superseded(pkg, version):
    """Why this worker run is no longer the worker of pkg, or of its version, or None while it is.

    A tick names the run of the worker it launches as `worker` in the state
    file. It gives up a run that GitHub does not start, and launches another
    one, yet the first run can still start later: it then finds the work of
    the other one done, and what it would record replaces what main has. So
    a run that the state file of main does not name records nothing when the
    file names another run, or when it is no longer the file of the commit
    that this run was launched on: something else acted in between.
    """
    git("fetch", "--quiet", "origin", "main")
    file, port = str(state.path(pkg, version)), version is None
    now = state.parse(content("origin/main", file), port) or {}
    worker = now.pop("worker", None)
    if str(worker) == os.environ["GITHUB_RUN_ID"]:
        return None
    if worker is not None:
        return f"main names the worker run {worker} in {file}"
    then = state.parse(content(os.environ["GITHUB_SHA"], file), port) or {}
    then.pop("worker", None)
    if now != then:
        return f"{file} changed on main since this run was launched, and does not name it"
    return None


def record(pkg, version, run_url, failed, dry_run, triage=False, description=None):
    if not dry_run and (reason := superseded(pkg, version)):
        # Nothing of the session is pushed, and main keeps its state file.
        print(f"This run records nothing: {reason}.")
        return
    entry = None if failed else state.read(pkg, version)
    port = version is None and not triage
    # Whether this pushed a fix commit, pushed the package branch, and opened
    # a pull request, and why it pushed nothing when a check refused.
    fixed, pushed, opened, refusal = False, False, False, None
    # The package file of a triaged package, and the version it declares.
    port_file, declared_version = None, None

    if triage and entry is not None and entry["status"] == "triaged":
        try:
            declared_version = check_port_file(pkg)
            port_file = Path(f"docs/packages/{pkg}.yaml").read_text()
        except Refused as error:
            refusal = f"The package file was not pushed, {error}"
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
            fixed = fix_commit(pkg, version, dry_run)
        except Refused as error:
            refusal = f"The commit was not pushed, {error}"
        # Whatever a check trips on, the commit is not pushed and the version
        # goes to the maintainer instead of to another session.
        except Exception as error:  # noqa: BLE001
            refusal = f"The commit was not pushed, a check of it failed with {error!r}"
        if fixed and dry_run:
            print("Commit that a run on main would push:")
            print(git("show", "--stat", "HEAD"))
        elif fixed and state.push_main() is None:
            # main gets another commit than the one of the session: GitHub
            # creates it again, and signs it.
            fixed = False
            refusal = "The commit was not pushed, the push to main failed"

    if port and entry is not None and entry["status"] in ("queued", "triaged"):
        # A port worker handled the package: it no longer waits for one.
        entry = entry | {"status": "porting"}
    if port and entry is not None and entry["status"] == "porting":
        # Only a port that goes on is pushed. The state file edit is in `entry`.
        tip = None
        try:
            tip, pushed = push_branch(pkg, dry_run)
        except Refused as error:
            refusal = f"The package branch was not pushed, {error}"
        # Whatever a check trips on, the branch is not pushed and the package
        # goes to the maintainer instead of to another session.
        except Exception as error:  # noqa: BLE001
            refusal = f"The package branch was not pushed, a check of it failed with {error!r}"
        try:
            opened = refusal is None and pull_request(
                pkg, tip, Path(description or os.devnull), dry_run
            )
        except Refused as error:
            refusal = f"The pull request was neither opened nor corrected, {error}"
        except Exception as error:  # noqa: BLE001
            refusal = f"The pull request was neither opened nor corrected, {error!r}"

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
                refusal = "The package file was not pushed, the push to main failed"

    if port_file is not None and refusal is None:
        # The port builds the one version that its package file declares.
        entry = entry | {"version": declared_version}
    elif port and entry is not None:
        # A port session does not choose the version: the one of main stays.
        kept = settled_version(pkg, dry_run)
        entry = {field: value for field, value in entry.items() if field != "version"}
        if kept:
            entry["version"] = kept

    if entry is None:
        entry = needs_maintainer(
            state.read(pkg, version),
            "The worker session failed or left no valid state file",
            run_url,
        )
    elif refusal:
        entry = needs_maintainer(entry, refusal, run_url)
    elif entry["status"] == "blocked-on-dependency" and not entry.get("blocked_on"):
        # No tick would ever clear it, and nothing would say that it waits
        # for the maintainer.
        reason = "The session left `blocked-on-dependency` with no `blocked_on` entry"
        entry = needs_maintainer(entry, reason, run_url)
    elif triage and entry["status"] in ("queued", "porting"):
        reason = "The triage session left no decision"
        entry = needs_maintainer(entry, reason, run_url)
    elif fixed:
        # `run: null`: the orchestrator dispatches the version, again after a
        # fix and for the first time after a declaration.
        entry = {key: value for key, value in entry.items() if key != "rerun"}
        entry["run"] = None
    elif port and entry["status"] != "porting":
        # Whatever the session asked for, nothing is rerun for such a status.
        entry = {key: value for key, value in entry.items() if key != "rerun"}
    elif port and (pushed or opened):
        # The new commits get new runs, and the pull request its first ones.
        # `run: null`: the orchestrator dispatches their build.
        entry = {key: value for key, value in entry.items() if key != "rerun"}
        entry["run"] = None
    elif port and not entry.get("rerun"):
        reason = "The session left `porting` with neither a new commit nor `rerun`"
        entry = needs_maintainer(entry, reason, run_url)
    elif port and not can_rerun(pkg):
        reason = (
            "The session asked for a rerun and the pull request has no failed run "
            f"that was rerun less than {orchestrator.MAX_RERUNS} times"
        )
        entry = needs_maintainer(entry, reason, run_url)
    elif version is not None and entry["status"] == "backfilling":
        if not entry.get("rerun"):
            reason = "The session left `backfilling` with neither a commit nor `rerun`"
            entry = needs_maintainer(entry, reason, run_url)
        elif entry.get("run") is None or not can_rerun_build(entry["run"]):
            reason = (
                "The session asked for a rerun of a run that was already rerun "
                f"{orchestrator.MAX_RERUNS} times or cannot be read"
            )
            entry = needs_maintainer(entry, reason, run_url)

    # The run of this worker is over once this step ends: only the
    # orchestrator names a worker run in a state file.
    entry = {field: value for field, value in entry.items() if field != "worker"}
    if dry_run:
        print(
            f"State file that a run on main would commit to {state.path(pkg, version)}:"
        )
        print(yaml.safe_dump(entry, sort_keys=False, allow_unicode=True))
        return
    state.write(pkg, entry, version)
    name = f"{pkg} {version}" if version else pkg
    state.push(f"state: {name} is {entry['status']}", PUSH_ATTEMPTS)
