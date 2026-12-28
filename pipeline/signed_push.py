# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Put local commits on GitHub through its Git Data API, so that GitHub signs them.

GitHub signs a commit that its API creates when the token is the one of a
GitHub App or of GitHub Actions and the request names no author, no committer
and no signature. A commit that `git push` sends is never signed that way: its
signature would have to be made where the commit is made, with a key that the
automation does not have.

So push() sends no commit. It creates each local commit again on GitHub, with
the same message and the same tree, on top of the commit that GitHub has, and
then moves the ref to the last one. The commits on GitHub are other commits
than the local ones: their author and their committer are the account of the
token, their dates are the time of the request, and so their ids differ. What
they contain does not: GitHub has to answer with the id of the local tree, or
nothing is pushed.

A commit can only be created again when that loses nothing: it has one parent,
and git is configured with the identity of its author and of its committer,
which is the identity of the token (ci_scripts/git-identity.sh). A commit that
GitHub does not sign is never put on a ref.

The ref moves only when it is still where the caller found it, like with
`git push --force-with-lease`. Rejected says that it moved: fetch, rebase and
push again.

The requests are the ones of `pipeline.github`, with the token of GH_TOKEN. A
request that fails raises `github.Error`, which goes through.
"""

import base64
import subprocess

from . import github

# A file up to that size that is text goes in the request that creates the
# tree. Any other file is a request of its own.
INLINE_LIMIT = 256 * 1024

UPDATE_REFS = (
    "mutation($repository: ID!, $updates: [RefUpdate!]!) {"
    " updateRefs(input: {repositoryId: $repository, refUpdates: $updates})"
    " { clientMutationId } }"
)


class Error(Exception):
    """The commits cannot be put on GitHub. The message is the reason."""


class Rejected(Error):
    """The ref is no longer where the push expects it, and it was not moved."""


def git(*args, check=True):
    """The output of a git command, as bytes."""
    return subprocess.run(["git", *args], check=check, stdout=subprocess.PIPE).stdout


def revision(name):
    """The id of the object that name resolves to."""
    return git("rev-parse", "--verify", "--quiet", name).decode().strip()


def identity():
    """The author and the committer of the commits that git makes here."""
    name, email = (
        git("config", key, check=False).decode().strip()
        for key in ("user.name", "user.email")
    )
    return f"{name} <{email}>"


def changes(parent, commit):
    """The mode, the object and the path of every file that commit changes since parent.

    The mode of a file that the commit removes is 000000.
    """
    raw = git(
        "diff-tree", "-r", "-z", "--raw", "--no-abbrev", "--no-renames", parent, commit
    )
    fields = raw.split(b"\0")
    for meta, path in zip(fields[0::2], fields[1::2]):
        _, mode, _, sha, _ = meta.decode().split()
        try:
            yield mode, sha, path.decode()
        except UnicodeDecodeError:
            raise Error(f"the path {path!r} of {commit[:10]} is not UTF-8") from None


def inline(data):
    """The text of a file that can go in the request that creates its tree, or None."""
    if not data or len(data) > INLINE_LIMIT or b"\0" in data:
        return None
    try:
        return data.decode()
    except UnicodeDecodeError:
        return None


def entries(repo, changed, inlined):
    """The entries of the request that creates a tree from the one before it.

    With `inlined`, the request carries the files that are text. Every other
    file is created first, and named by its id.
    """
    tree = []
    for mode, sha, path in changed:
        entry = {"path": path, "mode": mode, "type": "blob", "sha": sha}
        if mode == "000000":
            entry |= {"mode": "100644", "sha": None}
        elif mode == "160000":
            entry["type"] = "commit"
        else:
            data = git("cat-file", "blob", sha)
            text = inline(data) if inlined else None
            if text is not None:
                del entry["sha"]
                entry["content"] = text
            else:
                made = github.call(
                    "POST",
                    f"repos/{repo}/git/blobs",
                    content=base64.b64encode(data).decode(),
                    encoding="base64",
                )
                if made["sha"] != sha:
                    raise Error(f"GitHub made another file than {path}")
        tree.append(entry)
    return tree


def create_tree(repo, parent, commit):
    """Create the tree of commit on GitHub, which has the tree of parent, and return its id."""
    wanted = revision(f"{commit}^{{tree}}")
    base = revision(f"{parent}^{{tree}}")
    if wanted == base:
        return wanted
    changed = list(changes(parent, commit))
    # Should GitHub make another tree from the text of a request, it gets
    # every file by its id.
    for inlined in (True, False):
        made = github.call(
            "POST",
            f"repos/{repo}/git/trees",
            base_tree=base,
            tree=entries(repo, changed, inlined),
        )
        if made["sha"] == wanted:
            return wanted
    raise Error(
        f"GitHub made the tree {made['sha']} for {commit[:10]}, whose tree is {wanted}"
    )


def create_commit(repo, commit, parent, onto):
    """Create commit again on GitHub, on top of `onto`, and return the id of the new commit.

    `parent` is the local parent of the commit, and `onto` the commit that
    GitHub has for it.
    """
    made = github.call(
        "POST",
        f"repos/{repo}/git/commits",
        message=git("log", "-1", "--format=%B", commit).decode(),
        tree=create_tree(repo, parent, commit),
        parents=[onto],
    )
    verification = made.get("verification") or {}
    if not verification.get("verified"):
        raise Error(
            f"GitHub did not sign the commit it made for {commit[:10]} "
            f"({verification.get('reason', 'no reason given')}): the token has to "
            "be the one of a GitHub App or of GitHub Actions"
        )
    return made["sha"]


def current(repo, ref):
    """The commit that GitHub has for ref, or None when it has no such ref."""
    found = github.call(
        "GET", f"repos/{repo}/git/matching-refs/{ref.removeprefix('refs/')}"
    )
    for item in found or []:
        if item["ref"] == ref:
            return item["object"]["sha"]
    return None


def move(repo, ref, before, after, forward):
    """Move ref from `before` to `after`. `before` is None for a ref to create.

    `forward` says that `after` continues `before`. GitHub refuses a move
    that would drop a commit: a ref to create that exists, a ref that left
    `before` for a commit that `after` does not continue, and, when `after`
    does not continue `before`, a ref that is anywhere else than on `before`.
    """
    try:
        if before is None:
            github.call("POST", f"repos/{repo}/git/refs", ref=ref, sha=after)
        elif forward:
            github.call(
                "PATCH",
                f"repos/{repo}/git/refs/{ref.removeprefix('refs/')}",
                sha=after,
                force=False,
            )
        else:
            # The REST API can force a ref, and cannot say where the ref has
            # to be for that.
            github.graphql(
                UPDATE_REFS,
                repository=github.call("GET", f"repos/{repo}")["node_id"],
                updates=[
                    {"name": ref, "beforeOid": before, "afterOid": after, "force": True}
                ],
            )
    except Exception as error:
        try:
            found = current(repo, ref)
        except Exception:  # noqa: BLE001
            raise error from None
        if found == after:
            # The request was answered with an error and GitHub made the move.
            return
        if found != before:
            where = f"on {found[:10]}" if found else "gone"
            expected = f"on {before[:10]}" if before else "to create"
            raise Rejected(f"{ref} is {where}, and it was {expected}") from error
        raise


def push(local, ref, before, known, repo):
    """Create on GitHub the commits of `local` that it does not have, and move ref to the last one.

    `local` is the local commit to put on ref. `before` is the commit that
    GitHub has for ref, None for a ref to create: the ref is moved only when
    it is still there. `known` lists commits that GitHub has: the commits of
    `local` that are in none of them are created again, in order. Returns the
    commit that ref is on afterwards, which is `local` when GitHub already
    had it.

    Raises Rejected when the ref moved, and Error when a commit cannot be
    created again. A request that fails raises `github.Error`.
    """
    tip = revision(f"{local}^{{commit}}")
    known = [revision(f"{name}^{{commit}}") for name in known]
    missing = (
        git("rev-list", "--reverse", "--topo-order", tip, "--not", *known)
        .decode()
        .split()
    )
    me = identity()
    parents = {}
    for commit in missing:
        found = git("rev-list", "--parents", "-1", commit).decode().split()[1:]
        if len(found) != 1:
            raise Error(f"{commit[:10]} has {len(found)} parents instead of one")
        parents[commit] = found[0]
        who = git("log", "-1", "--format=%an <%ae>%n%cn <%ce>", commit).decode()
        if set(who.splitlines()) != {me}:
            raise Error(
                f"the author or the committer of {commit[:10]} is not {me}, "
                "and GitHub would sign it as the commit of that account"
            )
    # The commit that GitHub has for each local commit.
    made = {}
    for commit in missing:
        parent = parents[commit]
        made[commit] = create_commit(repo, commit, parent, made.get(parent, parent))
    after = made.get(tip, tip)
    if after == before:
        return after
    forward = before is not None and (
        subprocess.run(
            ["git", "merge-base", "--is-ancestor", before, tip], check=False
        ).returncode
        == 0
    )
    move(repo, ref, before, after, forward)
    return after
