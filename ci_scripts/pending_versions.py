#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
# /// script
# requires-python = ">=3.10"
# dependencies = ["pyyaml"]
# ///
"""
Print, as a JSON list, the versions of a package that a build workflow should
build, read from docs/packages/<package>.yaml.

A version entry is pending when it has no release tag or any `files` item
lacks `filename`; with no --glob, those are the versions returned. With --glob, every
version matching the glob is returned, released or not, so a workflow_dispatch
can force a rebuild.

With --base-file, versions that the given (base branch) copy of the package
YAML already declares are left out, so a pull request only builds the versions
it adds.  An empty or missing base file means every version is new.

With --python-matrix, print instead a matrix `include:` list of
{"version", "python", "python-version", "platform"} entries, where each version gets the interpreters of its
`files[].python-version` targets (the ones upstream builds, recorded by
check_versions.py) that riscv64 can build, minus --python-exclude. An entry
like `3.8-abi3:manylinux` records the wheel's ABI floor and Linux platform;
its matrix leg uses the oldest available, non-free-threaded build interpreter
at or above that floor.
"""

import argparse
import fnmatch
import json
import re
import sys
from pathlib import Path

import yaml

DOCS_DIR = Path(__file__).resolve().parent.parent / "docs" / "packages"
WORKFLOWS_DIR = DOCS_DIR.parent.parent / ".github" / "workflows"

# Repository-wide distribution policy. Package metadata records what upstream
# ships, but all RISE build matrices and new publications use these targets.
# An ABI3 wheel's tag is an installation promise, so it too must not cover a
# Python version below this floor.
MIN_SUPPORTED_PYTHON = (3, 11)
MIN_SUPPORTED_CP_TAG = "cp311"
RISCV64_PYTHONS = (
    "cp311", "cp312", "cp313", "cp314", "cp314t", "cp315", "cp315t",
)
_TARGET_RE = re.compile(r"3\.(\d+)(t|-abi3)?:(manylinux|musllinux)$")


def target_version(target):
    """Return ``(minor, free_threaded, abi3)`` for a package target."""
    match = _TARGET_RE.fullmatch(target)
    if match is None:
        raise ValueError(f"invalid Python target {target!r}")
    suffix = match.group(2)
    return int(match.group(1)), suffix == "t", suffix == "-abi3"


def apply_floor(target):
    """Return the RISE target for an upstream target, or None when excluded."""
    minor, free_threaded, abi3 = target_version(target)
    platform = target.rsplit(":", 1)[1]
    floor_minor = MIN_SUPPORTED_PYTHON[1]
    if abi3:
        return f"3.{max(minor, floor_minor)}-abi3:{platform}"
    if minor < floor_minor:
        return None
    if free_threaded and f"cp3{minor}t" not in RISCV64_PYTHONS:
        return None
    if not free_threaded and f"cp3{minor}" not in RISCV64_PYTHONS:
        return None
    return target


def apply_floor_to_targets(targets):
    """Apply the policy, preserving order and removing duplicate targets."""
    return list(dict.fromkeys(
        normalized for target in targets
        if (normalized := apply_floor(target)) is not None
    ))


def wheel_target_is_supported(target):
    """Whether a target parsed from a built wheel satisfies the policy."""
    return target is None or apply_floor(target) == target


def cp_tag(python_version):
    """Convert ``3.14t`` to ``cp314t``."""
    return "cp" + python_version.replace(".", "")


def python_version(tag):
    """Convert ``cp314t`` to ``3.14t``."""
    digits = tag.removeprefix("cp").removesuffix("t")
    return digits[0] + "." + digits[1:] + ("t" if tag.endswith("t") else "")


def load_versions(package):
    path = DOCS_DIR / f"{package}.yaml"
    if not path.exists():
        raise SystemExit(
            f"{path} does not exist: every build-<pkg>.yml needs a "
            "docs/packages/<pkg>.yaml declaring the versions to build "
            "(see docs/development.md)"
        )
    data = yaml.safe_load(path.read_text()) or {}
    versions = data.get("versions") or []
    seen = set()
    for entry in versions:
        version = str(entry.get("version", "")).strip()
        if not version:
            raise SystemExit(f"{path}: a versions entry has no version")
        if version in seen:
            raise SystemExit(f"{path}: version {version} is listed twice")
        seen.add(version)
        files = entry.get("files")
        if not isinstance(files, list) or not files:
            raise SystemExit(f"{path}: version {version} files must be a non-empty list")
        pythons = [item.get("python") for item in files]
        if not all(
            isinstance(v, str)
            and re.fullmatch(r"3\.\d+(?:t|-abi3)?:(?:manylinux|musllinux)", v)
            for v in pythons
        ):
            raise SystemExit(
                f"{path}: version {version} every files item needs python "
                "like '3.10:manylinux', '3.14t:musllinux', or "
                f"'3.8-abi3:manylinux', got {pythons!r}"
            )
        for item in files:
            publication_keys = ("filename", "sha256", "requires-python")
            if ("filename" in item) != ("sha256" in item):
                raise SystemExit(
                    f"{path}: version {version} {item['python']} has one of "
                    "filename/sha256 but not both"
                )
            if "filename" not in item and any(key in item for key in publication_keys[1:]):
                raise SystemExit(
                    f"{path}: version {version} {item['python']} has publication "
                    "metadata without filename"
                )
    return versions


def declares_port(package):
    """
    Whether docs/packages/<package>.yaml only declares a package that is still
    to be ported: none of its versions is published and no build-<package>.yml
    builds it. The file is on main before the workflow, which a pull request adds.
    """
    path = DOCS_DIR / f"{package}.yaml"
    if not path.exists() or (WORKFLOWS_DIR / f"build-{package}.yml").exists():
        return False
    try:
        data = yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError:
        return False
    versions = data.get("versions") if isinstance(data, dict) else None
    return not any(isinstance(entry, dict) and "tag" in entry for entry in versions or [])


def is_pending(entry):
    return "tag" not in entry or any("filename" not in item for item in entry.get("files") or [])


def select_versions(versions, glob=None):
    if glob:
        return [
            str(v["version"])
            for v in versions
            if fnmatch.fnmatchcase(str(v["version"]), glob)
        ]
    return [str(v["version"]) for v in versions if is_pending(v)]


def base_versions(path):
    """Versions declared in the base branch's copy of the package YAML."""
    text = Path(path).read_text() if Path(path).exists() else ""
    data = yaml.safe_load(text) or {}
    return {str(v["version"]).strip() for v in data.get("versions") or []}


def version_key(value):
    """Numeric (major, minor), ignoring a free-threaded or abi3 suffix."""
    base = value.removesuffix("t").removesuffix("-abi3")
    return tuple(map(int, base.split(".")))


def adjust(tags, exclude=()):
    """Drop the tags matching an exclude glob."""
    return [t for t in tags if not any(fnmatch.fnmatchcase(t, g) for g in exclude)]


def canonicalize_targets(values, exclude):
    """Collapse ABI3 floors selecting the same build interpreter per platform."""
    regular = [value for value in values if "-abi3:" not in value]
    abi3 = {}
    for value in (value for value in values if "-abi3:" in value):
        target, platform = value.rsplit(":", 1)
        floor = target.removesuffix("-abi3")
        candidates = adjust([
            tag for tag in RISCV64_PYTHONS
            if not tag.endswith("t") and version_key(python_version(tag)) >= version_key(floor)
        ], exclude)
        if not candidates:
            regular.append(value)
            continue
        key = (platform, candidates[0])
        if key not in abi3 or version_key(floor) > version_key(abi3[key]):
            abi3[key] = floor
    return regular + [
        f"{floor}-abi3:{platform}" for (platform, _), floor in abi3.items()
    ]


def python_matrix(package, entries, selected, exclude=()):
    """
    Return the matrix entries of the selected versions, and a warning for each
    version whose interpreters cannot produce a riscv64 build.
    """
    matrix, warnings = [], []
    for entry in entries:
        version = str(entry["version"])
        if version not in selected:
            continue
        # Package YAML records upstream's targets, while this matrix records
        # the targets RISE is allowed to build. In particular, clamp an old
        # ABI3 floor to the repository floor instead of publishing a wheel
        # installable on unsupported Python versions.
        values = apply_floor_to_targets(
            item["python"] for item in entry["files"]
        )
        targets = [(value.rsplit(":", 1)[0], value.rsplit(":", 1)[1]) for value in values]
        for target, platform in (item for item in targets if not item[0].endswith("-abi3")):
            tag = cp_tag(target)
            if tag not in adjust(RISCV64_PYTHONS, exclude):
                continue
            matrix.append({
                "version": version,
                "python": tag,
                "python-version": python_version(tag),
                "wheel-tag": tag,
                "target": f"{target}:{platform}",
                "platform": platform,
            })

        abi3 = {}
        for value, platform in (item for item in targets if item[0].endswith("-abi3")):
            floor = value.removesuffix("-abi3")
            candidates = adjust([
                tag for tag in RISCV64_PYTHONS
                if not tag.endswith("t") and version_key(python_version(tag)) >= version_key(floor)
            ], exclude)
            if not candidates:
                warnings.append(
                    f"{package} {version} has no usable riscv64 build interpreter "
                    f"at or above its {value} floor after exclusions"
                )
                continue
            tag = candidates[0]
            # Several ABI floors can collapse onto the same available build
            # interpreter. Build that interpreter once and keep the highest
            # floor in the group; distinct build interpreters remain distinct.
            key = (platform, tag)
            if key not in abi3 or version_key(floor) > version_key(abi3[key]):
                abi3[key] = floor
        for (platform, tag), floor in abi3.items():
            matrix.append({
                "version": version,
                "python": tag,
                "python-version": python_version(tag),
                "wheel-tag": cp_tag(floor) + "-abi3",
                "abi3-floor": floor,
                "target": f"{floor}-abi3:{platform}",
                "platform": platform,
            })

        if not any(item["version"] == version for item in matrix):
            warnings.append(
                f"{package} {version} is not in the matrix: none of {values} can be "
                "built for riscv64, or all are excluded"
            )
    return matrix, warnings


def _self_test():
    entries = [
        {"version": "1.0", "files": [
            {"python": "3.8-abi3:manylinux"},
            {"python": "3.14t:musllinux"},
        ]},
        {"version": "2.0", "files": [{"python": "3.13:manylinux"}]},
        {"version": "3.0", "files": [
            {"python": "3.8-abi3:manylinux"},
            {"python": "3.12-abi3:manylinux"},
            {"python": "3.14-abi3:manylinux"},
        ]},
    ]
    # The repository floor clamps old ABI3 promises to cp311-abi3. Excluding
    # cp311 makes cp312 the first usable build interpreter without changing
    # that compatibility floor.
    assert python_matrix("pkg", entries, ["1.0"], ["cp311", "cp314t"]) == ([
        {
            "version": "1.0", "python": "cp312", "python-version": "3.12",
            "wheel-tag": "cp311-abi3", "abi3-floor": "3.11",
            "target": "3.11-abi3:manylinux", "platform": "manylinux",
        },
    ], [])
    assert python_matrix("pkg", entries, ["2.0"]) == ([
        {
            "version": "2.0", "python": "cp313", "python-version": "3.13",
            "wheel-tag": "cp313", "target": "3.13:manylinux", "platform": "manylinux",
        }
    ], [])
    matrix, warnings = python_matrix("pkg", entries, ["2.0"], ["cp31?"])
    assert matrix == [] and len(warnings) == 1, warnings
    # Old ABI3 floors clamp to 3.11. A genuine 3.12 ABI floor remains 3.12,
    # and 3.14 still selects a distinct build interpreter.
    assert python_matrix("pkg", entries, ["3.0"], ["cp311"]) == ([
        {
            "version": "3.0", "python": "cp312", "python-version": "3.12",
            "wheel-tag": "cp312-abi3", "abi3-floor": "3.12",
            "target": "3.12-abi3:manylinux", "platform": "manylinux",
        },
        {
            "version": "3.0", "python": "cp314", "python-version": "3.14",
            "wheel-tag": "cp314-abi3", "abi3-floor": "3.14",
            "target": "3.14-abi3:manylinux", "platform": "manylinux",
        },
    ], [])
    print("[+] self-test passed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("package", help="docs/packages/<package>.yaml to read")
    parser.add_argument(
        "--glob",
        default="",
        help="version glob to build, released or not (default: pending versions only)",
    )
    parser.add_argument(
        "--allow-no-match",
        action="store_true",
        help="select nothing, instead of failing, when --glob matches no version",
    )
    parser.add_argument(
        "--base-file",
        help="base branch copy of the package YAML; skip versions it declares",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="only validate the YAML; print nothing",
    )
    parser.add_argument(
        "--python-matrix",
        action="store_true",
        help="print {version, python, python-version, platform} matrix entries instead of versions",
    )
    parser.add_argument(
        "--python-exclude",
        default="",
        help="space-separated interpreter tag globs (e.g. 'cp39 cp315*') to drop",
    )
    parser.add_argument("--self-test", action="store_true", help=argparse.SUPPRESS)
    if "--self-test" in sys.argv:
        _self_test()
        return
    args = parser.parse_args()

    versions = load_versions(args.package)
    if args.check:
        return

    if args.base_file and not args.glob:
        already_on_base = base_versions(args.base_file)
        versions = [v for v in versions if str(v["version"]) not in already_on_base]

    selected = select_versions(versions, args.glob)
    if args.glob and not selected and not args.allow_no_match:
        raise SystemExit(
            f"no version of {args.package} matches {args.glob!r}; declared: "
            + ", ".join(str(v["version"]) for v in versions)
        )
    if args.python_matrix:
        selected, warnings = python_matrix(
            args.package, versions, selected, args.python_exclude.split()
        )
        for warning in warnings:
            print(warning, file=sys.stderr)
    json.dump(selected, sys.stdout, separators=(",", ":"))
    print()


if __name__ == "__main__":
    main()
