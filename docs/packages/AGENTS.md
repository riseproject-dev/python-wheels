# AGENTS.md - docs/packages

Each `<pkg>.yaml` here lists a package's versions and, under `files:`, one
entry per Python/Linux target (`3.12:manylinux`, `3.11-abi3:musllinux`,
`3.14t:manylinux`). An entry with a `filename:` is a published wheel. An entry
without one is an unbuilt slot, and the build and backfill tooling treats it as
pending work.

A file with `versions: []` declares nothing to build. That is the state of a
package whose upstream ships no target at or above the CPython floor
(cyhunspell, diffq, spatial-access): its workflow and its patches stay as a
reference, a push that touches it builds nothing, and no tick checks it
against PyPI.
To build it again, declare a version with the targets to build by hand.

The versions of a file are ordered from the oldest to the newest, as PEP 440
compares them: `1.9` comes before `1.10`. Every script that adds a version
inserts it at its place (`insertion_line()` in `ci_scripts/check_versions.py`),
and so does a version that is added by hand.

## `ci_scripts/check_versions.py`

The script needs the CI requirements, so always run it like this:

    uv run --with-requirements ci_scripts/requirements.txt python3 ci_scripts/check_versions.py [options] [packages...]

With no package names it covers every `docs/packages/*.yaml` that is not
deprecated and declares at least one version. Names are package names, not
file paths.

- No options: compares each package's latest declared version with PyPI and
  reports whether it is up to date or can be upgraded. A version that
  upstream ships for riscv64 for every target, or as pure Python, is no
  upgrade. One that it ships for riscv64 in part is an upgrade, for the
  targets that are left. A version with no target at or above the CPython
  floor is no upgrade either. Read-only.
- `--declare`: applies that outcome to the working tree. It inserts new
  `- version:` entries with empty target slots, each where it keeps the
  versions ordered, and copies the previous version's
  `patches/<pkg>/<ver>/`. With `--base-file` (that package's YAML
  on `main`), versions already on `main` do not get patches copied again.
- The script neither marks a version that PyPI yanked nor deprecates a
  package that upstream now ships: every tick of the orchestrator does, for
  every package, in a commit to `main` (`pipeline/upstream.py`).
  The same commit drops the empty slots, and the unbuilt versions, that
  upstream now ships for riscv64 (`drop_shipped_targets()`).
- Every tick also declares the versions that upstream released since
  2026-09-15, with `declare_in_text()` and `carry_over_patches()` of this
  script: what `--declare --since 2026-09-15` does. So a version removed by
  hand comes back, unless `.state/backfill/<pkg>/<version>.yaml` is `parked`.
- `--declare --version VERSION` with one package: declares exactly that
  version, which need not be the newest, with its target slots and the patches
  of the version declared before it, and does nothing else. It refuses a
  version that PyPI does not have, that is yanked, that upstream ships for
  riscv64 for every target or as pure Python, or that has no target at or
  above the CPython floor. A backfill worker uses it for a version that
  another package waits for.
- `--since DATE|Nd|Nm`: also treats every stable release uploaded since then
  and missing from the YAML as an upgrade. This includes point releases on
  older lines, and it is not capped at the latest version.
- `--python-targets`: rewrites the `files:` of every declared version from the
  wheels upstream publishes on PyPI (see below). It never contacts the
  registry and never adds versions.
- `--summary`: a console summary of the whole run.

The tests of the script are in `tests/test_check_versions.py`. Run
`python -m pytest tests` after every change to the script.

Versions with a local label (`2.13.0+cpu`) are looked up on PyPI by their
public version (`2.13.0`).

### How targets are derived from upstream

`upstream_python_versions()` reads the release's wheel filenames on PyPI:

- `cpXY-cpXY` means that interpreter, and `cpXY-cpXYt` means its
  free-threaded build. manylinux and musllinux are tracked separately.
- RISE ships a musllinux target when upstream ships it for x86_64 and does
  not ship it for riscv64, and never otherwise. So a musllinux target comes
  from a musllinux wheel for x86_64 only: one for aarch64 alone makes no
  target. A manylinux target comes from a manylinux wheel for any
  architecture. The rule holds for every kind of wheel, `py3-none` included,
  and for every package, whatever it built before.
- `cpXY-abi3` records one `3.X-abi3` target at the lowest abi3 floor.
  Version-specific wheels shipped next to it are kept: drjit ships
  `cp312-abi3` and `cp312`..`cp314`, and pip prefers the version-specific
  wheel.
- A wheel counts only for the interpreters that its own `Requires-Python`
  allows, since no other can install it. megatron-core 0.20.1 ships a
  `cp311-cp311` wheel that requires Python >=3.12: it gives no `3.11` target.
  A `cp315` wheel that requires Python <3.15 gives no `3.15` target either.
  An abi3 floor is raised to the lowest Python that `Requires-Python` allows:
  a `cp311-abi3` wheel that requires Python >=3.12 records `3.12-abi3`, and
  its build has to emit a `cp312-abi3` wheel.
- When every Linux wheel is `py3-none`, upstream's one build serves every
  Python: each platform it is built for gets one target, at the lowest Python
  from 3.11 that `requires_python` allows. A wheel tagged both manylinux and
  musllinux counts once, as manylinux. A package that never built musllinux
  gets the musllinux slot too, once upstream ships a `py3-none` musllinux
  wheel for x86_64: publishing fails on a declared target that got no wheel,
  so its workflow has to learn to build it.
- With no CPython or `py3-none` Linux wheels (sdist-only or pure),
  `requires_python` picks ordinary, non-free-threaded manylinux targets: an
  sdist compiles once per interpreter.
- `pending_versions.apply_floor_to_targets()` then applies the CPython 3.11
  floor: targets below 3.11 are dropped, abi3 below 3.11 becomes `3.11-abi3`,
  and targets the image cannot build (cp313t) are dropped.
- A target that upstream already ships for riscv64 is then left out, one by
  one (`shipped_for_riscv64()`): RISE builds only what upstream does not.
  - The riscv64 wheel has to be for the platform of the target. Upstream can
    ship manylinux and musllinux for x86_64 and only manylinux for riscv64:
    the musllinux targets stay, until upstream ships them too.
  - It has to serve the interpreter of the target. `cp312`..`cp314` riscv64
    wheels leave a `3.11` target that upstream builds for x86_64.
  - A riscv64 abi3 wheel serves the abi3 target at or above its floor and
    every non-free-threaded Python from its floor. Version-specific riscv64
    wheels do not serve an abi3 target.
  - A yanked wheel serves nothing, and neither does one whose
    `Requires-Python` leaves the Python of the target out.
  - A `py3-none` riscv64 wheel serves its platform like any other riscv64
    wheel, and a `py3-none` target is to build as long as upstream does not
    ship it for riscv64.
  - A version with no target left is shipped upstream: it is no upgrade, and
    `--declare --version` refuses it. `--python-targets` removes such a
    version from the file when it has no published wheel, unless it is the
    only version of the file.

## Refreshing targets with `--python-targets`

`--python-targets` rewrites `files:` to exactly upstream's targets. It also
deletes published entries, which are wheel records on
`pypi.riseproject.dev` (except on `py3-none` releases, whose published entries
it keeps), and moves entries around. Do not commit its raw
output. The rules:

1. **Never let a published wheel go missing.** Remove an entry that has a
   `filename:` only when nothing installable is lost:
   - the same `filename` is still listed under another target of that version
     (a `py3-none` wheel listed under several Pythons);
   - it is free-threaded (`3.13t`, `3.14t`, ...) and upstream does not ship
     that target;
   - it is musllinux and upstream does not ship that target, when the target
     is at least 3.11 or the version has no musllinux target left;
   - a published abi3 wheel on the same platform covers it (floor at most
     `max(its minor, 11)`), e.g. protobuf's `cp312`..`cp314` next to a
     published `cp311-abi3`;
   - it is below the lowest remaining non-free-threaded target on its
     platform, and that lowest target is published. Example: ada-url's
     `cp310` next to a published `cp311`, even when an unbuilt `3.15` slot
     exists.

   Everything else stays until its replacement has a `filename:`. That
   includes `cp310-abi3` next to an empty `3.11-abi3` slot, and cp311+ wheels
   we built beyond what upstream ships. Cleanup happens later, after the
   backfill builds the replacements.
2. **Never turn a published entry into an empty slot.** If the script lists a
   target that is already published, keep the published entry unchanged:
   filename, sha256, requires-python and platform.
3. **Unbuilt slots** can be dropped when upstream no longer ships the target,
   or when it now ships it for riscv64 itself. New empty slots for upstream
   targets are kept. A published entry whose target upstream now ships for
   riscv64 stays, under rule 1: the script keeps it in its raw output.
4. **Never reorder.** Keep the existing order of entries and insert new
   slots in target order (`target_sort_key()`). Reorder only when asked
   explicitly.
5. **Touch nothing else.** Versions, their order (semver), and every other
   key stay as they are. `files` is never empty: `pending_versions.py`
   refuses it. The one version that goes is a version with no published wheel
   whose every target upstream now ships for riscv64, which the script
   removes. Its `patches/<pkg>/<version>/` directory, if any, is left for the
   maintainer to delete.
6. **New empty slots are backfill work.** A refresh can add hundreds of
   pending targets (about 810 `3.11-abi3` slots the first time). Roll them
   out with the runner-load checks in the root `AGENTS.md`.

### Procedure

Start from a clean tree, and never start during a merge or a rebase:

    git status --short docs/packages    # must be empty
    uv run --with-requirements ci_scripts/requirements.txt python3 ci_scripts/check_versions.py --python-targets
    uv run --with-requirements ci_scripts/requirements.txt python3 .git/pw-scratch/stage_python_targets.py
    git diff --cached --stat            # review: only harmless removals and new empty slots
    git restore docs/packages           # drop the rest of the raw output

The staging script below compares `HEAD` with the raw output in the working
tree and stages only what the rules allow, by writing blobs straight into the
index. The working tree keeps the raw output until you restore it. The script
is idempotent: rerunning it rebuilds the staged copy of every changed file
from `HEAD`. Save it as `.git/pw-scratch/stage_python_targets.py`:

```python
import subprocess, sys, yaml
sys.path.insert(0, "ci_scripts")
from check_versions import target_sort_key
from pending_versions import version_blocks

def git(*args, stdin=None):
    return subprocess.run(["git", *args], input=stdin, capture_output=True, text=True, check=True).stdout

if git("diff", "--name-only", "--diff-filter=U"):
    sys.exit("unmerged paths: finish the merge or rebase first")

def parse(target):
    py, plat = target.split(":", 1)
    abi3 = py.endswith("-abi3")
    py = py.removesuffix("-abi3")
    return int(py.removesuffix("t").split(".")[1]), py.endswith("t"), abi3, plat

def harmless(item, new_files):
    """Can this published entry go without a wheel going missing?"""
    if item["filename"] in {i.get("filename") for i in new_files}:
        return True                                     # same file still listed
    minor, ft, _, plat = parse(item["python"])
    if ft:
        return True                                     # free-threaded, not built upstream
    if plat == "musllinux" and (minor >= 11 or all(parse(i["python"])[3] != plat for i in new_files)):
        return True                                     # musllinux, not built upstream
    published = [i for i in new_files if "filename" in i]
    if any(parse(i["python"])[3] == plat and parse(i["python"])[2] and parse(i["python"])[0] <= max(minor, 11)
           for i in published):
        return True                                     # a built abi3 wheel covers it
    same = [i for i in new_files if parse(i["python"])[3] == plat and not parse(i["python"])[1]]
    if same:
        low = min(parse(i["python"])[0] for i in same)
        if minor < low and all("filename" in i for i in same if parse(i["python"])[0] == low):
            return True                                 # its replacement is built
    return False

for f in git("diff", "HEAD", "--name-only", "--", "docs/packages").split():
    if not f.endswith(".yaml"):
        continue
    try:
        head_text = git("show", f"HEAD:{f}")
    except subprocess.CalledProcessError:
        continue
    work = {str(v["version"]): v.get("files") or [] for v in yaml.safe_load(open(f))["versions"]}
    lines = head_text.splitlines()
    for start, end in reversed(list(version_blocks(lines))):
        block = yaml.safe_load("\n".join(lines[start:end]))[0]
        old = block.get("files") or []
        new = work.get(str(block["version"]))
        if new is None:
            # Removed by the script: upstream ships every target for riscv64.
            if not any("filename" in i for i in old):
                del lines[start:end]
            continue
        wanted = {i["python"] for i in new}
        # HEAD order is kept; unbuilt slots and harmless removals are dropped.
        files = [i for i in old if i["python"] in wanted or ("filename" in i and not harmless(i, new))]
        have = {i["python"] for i in files}
        for item in new:                                # new empty slots, in target order
            if item["python"] in have or "filename" in item:
                continue
            key = target_sort_key(item["python"])
            pos = next((n for n, i in enumerate(files) if target_sort_key(i["python"]) > key), len(files))
            files.insert(pos, {"python": item["python"]})
        if files != old:
            block["files"] = files
            lines[start:end] = yaml.safe_dump([block], sort_keys=False, allow_unicode=True).splitlines()
    blob = git("hash-object", "-w", "--stdin", stdin="\n".join(lines) + "\n").strip()
    git("update-index", "--cacheinfo", f"100644,{blob},{f}")
```

Before committing, check that no published `filename:` was lost:

    git diff --cached -U0 -- docs/packages | grep -E '^-\s+filename:'

Each line it prints must be a duplicate filename, a free-threaded or
musllinux target upstream does not ship, a wheel covered by a published abi3
wheel, or a sub-floor wheel whose replacement is published.
