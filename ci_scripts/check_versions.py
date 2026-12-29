#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The RISE Project

# SPDX-License-Identifier: MIT
"""
Script to check if packages in the riscv64 registry are up to date with PyPI.

This script compares versions between the riscv64 registry and PyPI to determine
if packages should be upgraded, and declares versions and their targets in
docs/packages/<pkg>.yaml. A tick of the orchestrator marks the versions that
PyPI yanked and deprecates the packages that upstream now ships
(pipeline/upstream.py).

It is inspired by the check_versions.py script at:

https://gitlab.com/riseproject/python/wheel_builder/-/blob/main/ci_scripts/check_versions.py
"""

import re
import shutil
import sys
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Set
from packaging import version
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from pathlib import Path
import requests
import yaml

from github_issues import normalize_name
from pending_versions import (
    RISCV64_PYTHONS,
    apply_floor_to_targets,
    base_versions,
    version_blocks,
)


ROOT_DIR = Path(__file__).resolve().parent.parent
DOCS_DIR = ROOT_DIR / "docs" / "packages"
PATCHES_DIR = ROOT_DIR / "patches"

# Python versions riscv64 can build (cp314t -> "3.14t"); an upstream riscv64
# wheel for any of them means that upstream ships the version. "3.14t" is the free-threaded
# build — a distinct ABI from "3.14", so it needs its own wheel.
TARGET_PYTHON_VERSIONS = [f"3.{tag[3:]}" for tag in RISCV64_PYTHONS]
# The newest CPython minor that riscv64 can build.
LAST_MINOR = max(int(tag[3:].removesuffix("t")) for tag in RISCV64_PYTHONS)


def read_packages() -> List[str]:
    """Read active package names from docs/packages/<pkg>.yaml files.

    A deprecated package is not active, and neither is one that declares no
    version: upstream ships no target RISE builds, so there is nothing to
    compare with PyPI.
    """
    packages = []
    for yaml_file in sorted(DOCS_DIR.glob("*.yaml")):
        package_data = yaml.safe_load(yaml_file.read_text()) or {}
        if "deprecated" in package_data or not package_data.get("versions"):
            continue
        packages.append(yaml_file.stem)
    return packages


def package_yaml(package: str) -> Path:
    return DOCS_DIR / f"{normalize_name(package)}.yaml"


def load_package_yaml(package: str) -> Optional[Dict]:
    yaml_file = package_yaml(package)
    if not yaml_file.exists():
        return None
    return yaml.safe_load(yaml_file.read_text()) or {}


def declared_versions(package_data: Dict) -> Set[str]:
    return {str(e.get("version", "")).strip() for e in package_data.get("versions") or []}


def get_registry_latest_version(package_data: Dict) -> Optional[str]:
    """Latest version tracked in the package YAML, published or pending."""
    tracked = []
    for entry in package_data.get("versions") or []:
        raw = str(entry["version"])
        try:
            tracked.append((version.parse(raw), raw))
        except version.InvalidVersion:
            continue
    return max(tracked)[1] if tracked else None


def get_pypi_package_info(package: str, retries: int = 3) -> Optional[Dict]:
    """Get package information from PyPI API, retrying on transient failures."""
    for attempt in range(retries):
        try:
            response = requests.get(f"https://pypi.org/pypi/{package}/json", timeout=30)
            response.raise_for_status()
            return response.json()
        except requests.RequestException:
            if attempt < retries - 1:
                time.sleep(2 * (attempt + 1))
    return None


def get_pypi_latest_version(package_info: Dict) -> str:
    return package_info["info"]["version"]


def get_pypi_package_url(package_info: Dict) -> str:
    return package_info["info"]["package_url"]


def _parse_wheel_tags(filename: str) -> Optional[tuple]:
    """Split a wheel filename into (python_tag, abi_tag, platform_tag)."""
    if not filename.endswith(".whl"):
        return None
    parts = filename[:-len(".whl")].split("-")
    if len(parts) < 5:
        return None
    return parts[-3], parts[-2], parts[-1]


def _wheel_matches_python(python_tag: str, abi_tag: str, target: str) -> bool:
    """Check if a wheel's (python_tag, abi_tag) satisfies a target like "3.12" or "3.14t"."""
    free_threaded = target.endswith("t")
    interp_tag = "cp" + target.rstrip("t").replace(".", "")

    if free_threaded:
        return python_tag == interp_tag and abi_tag == f"{interp_tag}t"

    if python_tag == interp_tag:
        return abi_tag == interp_tag

    if abi_tag == "abi3" and re.fullmatch(r"cp3\d+", python_tag):
        return int(python_tag[3:]) <= int(interp_tag[3:])

    return False


def matching_riscv64_wheels(
    package_info: Dict, target_version: str, python_versions: List[str] = TARGET_PYTHON_VERSIONS
) -> Dict[str, List[str]]:
    """Map each target python version to the riscv64 wheel filenames that satisfy it."""
    riscv64_wheels = []
    for release in package_info.get("releases", {}).get(target_version, []):
        filename = release.get("filename", "")
        tags = _parse_wheel_tags(filename)
        if tags and "riscv64" in tags[2].lower():
            riscv64_wheels.append((filename, tags))

    return {
        pv: [fn for fn, (python_tag, abi_tag, _) in riscv64_wheels if _wheel_matches_python(python_tag, abi_tag, pv)]
        for pv in python_versions
    }


def has_any_riscv64_wheel(
    package_info: Dict, target_version: str, python_versions: List[str] = TARGET_PYTHON_VERSIONS
) -> bool:
    """Check whether a version has an upstream riscv64 wheel for any python_versions entry."""
    return any(matching_riscv64_wheels(package_info, target_version, python_versions).values())


def is_pure_python_wheel(package_info: Dict, target_version: str) -> bool:
    """Check if a version only has pure Python wheels."""
    releases = package_info.get("releases", {})
    has_wheels = False
    for release in releases.get(target_version, []):
        filename = release.get("filename", "")
        if filename.endswith(".whl"):
            has_wheels = True
            if "py3-none-any" not in filename.lower():
                return False
    return has_wheels


def linux_platform_families(platform_tag: str) -> Set[str]:
    """Collapse a compressed wheel platform tag to its Linux policy families."""
    return {
        "manylinux" if part.startswith("manylinux") else "musllinux"
        for part in platform_tag.split(".")
        if part.startswith(("manylinux", "musllinux"))
    }


def target_platform_families(platform_tag: str) -> Set[str]:
    """
    The Linux platforms that a wheel of upstream makes a target of. A manylinux
    wheel counts for any architecture. A musllinux wheel counts for x86_64
    only: RISE ships musllinux when upstream ships it for x86_64.
    """
    return {
        family
        for part in platform_tag.split(".")
        for family in linux_platform_families(part)
        if family == "manylinux" or part.endswith("_x86_64")
    }


def target_sort_key(target: str):
    """Order "3.X[t|-abi3]:platform" targets by CPython minor, then variant, then platform."""
    python, platform = target.split(":", 1)
    return (
        int(python[2:].removesuffix("t").removesuffix("-abi3")),
        python.endswith("t"),
        python.endswith("-abi3"),
        platform,
    )


def py3_none_platforms(files: List[Dict]) -> Set[str]:
    """
    The Linux platforms upstream builds its own py3-none wheel for, when all of
    a release's Linux wheels are py3-none; empty otherwise. A wheel tagged both
    manylinux and musllinux is one build, recorded as manylinux. A musllinux
    wheel counts for x86_64 only (see target_platform_families()).
    """
    platforms = set()
    for f in files:
        tags = _parse_wheel_tags(f.get("filename", ""))
        families = linux_platform_families(tags[2]) if tags else set()
        if not families:
            continue
        if "py3" not in tags[0].split(".") or tags[1] != "none":
            return set()
        families = target_platform_families(tags[2])
        if families:
            platforms.add("manylinux" if "manylinux" in families else "musllinux")
    return platforms


def python_allowed(requires_python: Optional[str], minor: int) -> bool:
    """Whether a Requires-Python value lets some CPython 3.<minor> install the file."""
    try:
        spec = SpecifierSet(requires_python or "")
    except InvalidSpecifier:
        return True
    # A bound on the patch level (>=3.11.4, <3.13.2) still allows the minor.
    return any(spec.contains(f"3.{minor}.{patch}") for patch in (0, 99))


def shipped_for_riscv64(files: List[Dict], target: str) -> bool:
    """
    Whether upstream ships a riscv64 wheel of a release that serves `target`
    ("3.12:manylinux", "3.14t:musllinux", "3.11-abi3:manylinux"), given the
    files of the release on PyPI.

    The wheel has to be for the platform of the target: a manylinux wheel says
    nothing for musllinux. A cpXY-cpXY wheel serves 3.X, a cpXY-cpXYt wheel
    3.Xt, and a py3-none wheel every Python that is not free-threaded. An abi3
    wheel serves the abi3 target at or above its floor, and every Python from
    its floor that is not free-threaded. A yanked wheel, and one whose
    Requires-Python leaves the Python of the target out, serve nothing.
    """
    python, platform = target.split(":", 1)
    free_threaded, abi3 = python.endswith("t"), python.endswith("-abi3")
    minor = int(python[2:].removesuffix("t").removesuffix("-abi3"))
    interpreter = f"cp3{minor}"
    for f in files:
        tags = _parse_wheel_tags(f.get("filename", ""))
        if not tags or f.get("yanked"):
            continue
        riscv64 = ".".join(part for part in tags[2].split(".") if part.endswith("_riscv64"))
        if platform not in linux_platform_families(riscv64):
            continue
        if not python_allowed(f.get("requires_python"), minor):
            continue
        pythons, abis = tags[0].split("."), tags[1].split(".")
        if free_threaded:
            if interpreter in pythons and interpreter + "t" in abis:
                return True
            continue
        if "abi3" in abis and any(
            re.fullmatch(r"cp3\d+", py) and int(py[3:]) <= minor for py in pythons
        ):
            return True
        if abi3:
            continue
        if interpreter in pythons and interpreter in abis:
            return True
        if "py3" in pythons and "none" in abis:
            return True
    return False


def ships_riscv64(files: List[Dict]) -> bool:
    """Whether a release has a riscv64 wheel on PyPI that is not yanked, of any kind."""
    return any(
        (tags := _parse_wheel_tags(f.get("filename", ""))) and "riscv64" in tags[2] and not f.get("yanked")
        for f in files
    )


def upstream_python_versions(package_info: Dict, target_version: str) -> Optional[List[str]]:
    """
    The Python/Linux targets ("3.11:manylinux", "3.14t:musllinux") RISE
    has to build for target_version: what upstream builds, from its wheels on
    PyPI, less what it already ships for riscv64. A manylinux target comes
    from a manylinux wheel for any architecture. A musllinux target comes
    from a musllinux wheel for x86_64: RISE ships musllinux when upstream
    ships it for x86_64 and does not ship it for riscv64, and never
    otherwise. None if PyPI doesn't have that version, and an empty list
    when nothing is left to build.

    A cpXY-cpXY or cpXY-cpXYt wheel means that interpreter, and a cpXY-abi3
    wheel records `3.X-abi3`: its ABI floor, distinct from the interpreter
    selected to build it on riscv64 (gotcha 11). Upstream may ship both for
    the same interpreters (drjit: cp312-abi3 next to cp312..cp314), and pip
    then prefers the version-specific wheel, so both are kept.
    A wheel says nothing for an interpreter that its own Requires-Python leaves
    out, since no such interpreter can install it: megatron-core ships a cp311
    wheel that requires Python >=3.12. For the same reason an abi3 floor is
    raised to the lowest Python that Requires-Python allows: a cp311-abi3 wheel
    that requires Python >=3.12 records `3.12-abi3`.
    A py3-none wheel is one build for every Python, so each platform upstream
    builds it for gets one target, at the lowest supported Python.
    Without either (sdist-only or pure wheels), requires_python decides over the
    RISCV64_PYTHONS, leaving out free-threaded builds since nothing says
    upstream supports them: an sdist compiles per interpreter.
    A target that upstream ships for riscv64 is left out, one by one (see
    shipped_for_riscv64()): upstream can ship manylinux and musllinux for
    x86_64 and only manylinux for riscv64, and the musllinux targets are then
    still to build, as is an interpreter that its riscv64 wheels do not cover.
    """
    files = package_info.get("releases", {}).get(target_version)
    if not files:
        return None
    built = {"manylinux": set(), "musllinux": set()}
    abi3_floors = {"manylinux": set(), "musllinux": set()}
    for f in files:
        tags = _parse_wheel_tags(f.get("filename", ""))
        if not tags:
            continue
        platforms = target_platform_families(tags[2])
        requires_python = f.get("requires_python")
        for platform in platforms:
            for py in tags[0].split("."):
                if not re.fullmatch(r"cp3\d+", py):
                    continue
                minor = int(py[3:])
                for abi in tags[1].split("."):
                    if abi in (py, py + "t"):
                        if python_allowed(requires_python, minor):
                            built[platform].add(abi)
                    elif abi.startswith("abi3"):
                        floor = next(
                            (m for m in range(minor, LAST_MINOR + 1) if python_allowed(requires_python, m)),
                            None,
                        )
                        if floor is not None:
                            abi3_floors[platform].add(f"cp3{floor}")
    for platform, floors in abi3_floors.items():
        if not floors:
            continue
        built[platform].add(min(floors, key=lambda tag: int(tag[2:])) + "-abi3")
    if not any(built.values()):
        spec = SpecifierSet(next((f["requires_python"] for f in files if f.get("requires_python")), ""))
        ordinary = [
            t for t in RISCV64_PYTHONS
            if not t.endswith("t") and spec.contains(f"3.{t[3:]}")
        ]
        single = py3_none_platforms(files)
        for platform in single or {"manylinux"}:
            built[platform] = set(ordinary[:1] if single else ordinary)
    def display(tag):
        abi3 = tag.endswith("-abi3")
        tag = tag.removesuffix("-abi3")
        value = f"3.{tag[3:]}"
        return value + ("-abi3" if abi3 else "")

    targets = sorted(
        apply_floor_to_targets(
            f"{display(tag)}:{platform}" for platform, tags in built.items() for tag in tags
        ),
        key=target_sort_key,
    )
    return [target for target in targets if not shipped_for_riscv64(files, target)]


def py3_none_files(existing: List[Dict], targets: List[str]) -> List[Dict]:
    """
    A py3-none release's `files`: every published entry, plus one empty slot for
    each target on a platform that no published py3-none wheel covers yet.
    """
    covered = {
        item["python"].rsplit(":", 1)[1]
        for item in existing
        if (tags := _parse_wheel_tags(item.get("filename", ""))) and tags[1] == "none"
    }
    wanted = [t for t in targets if t.rsplit(":", 1)[1] not in covered]
    files = [i for i in existing if "filename" in i or i.get("python") in wanted]
    for target in wanted:
        if any(i.get("python") == target for i in files):
            continue
        key = target_sort_key(target)
        position = next(
            (n for n, i in enumerate(files) if target_sort_key(i["python"]) > key), len(files)
        )
        files.insert(position, {"python": target})
    return files


def target_files(pythons: List[str]) -> List[Dict[str, str]]:
    """Unpublished file slots for the upstream Python/Linux targets."""
    return [{"python": python} for python in pythons]


def target_files_lines(pythons: List[str]) -> List[str]:
    """Render a version entry's target file slots."""
    dumped = yaml.safe_dump(
        {"files": target_files(pythons)}, sort_keys=False, allow_unicode=True
    ).rstrip("\n")
    return [f"  {line}" for line in dumped.splitlines()]


def get_new_versions(package_info: Dict, registry_version: str) -> List[str]:
    """
    Return sorted list of stable PyPI versions strictly greater than
    registry_version. Skips prereleases, dev releases, and fully yanked
    versions.
    """
    try:
        reg_ver = version.parse(registry_version)
    except version.InvalidVersion:
        return []

    result = []
    for raw, files in (package_info.get("releases") or {}).items():
        try:
            v = version.parse(raw)
        except version.InvalidVersion:
            continue
        if v.is_prerelease or v.is_devrelease:
            continue
        if v <= reg_ver:
            continue
        if files and all(f.get("yanked") for f in files):
            continue
        result.append(raw)

    result.sort(key=version.parse)
    return result


def shipped_upstream(package_info: Dict, target_version: str) -> bool:
    """
    Whether upstream leaves RISE nothing to build for a version: it is pure
    Python, or every target of it has a riscv64 wheel on PyPI. The wheel can
    be a py3-none one.
    """
    if is_pure_python_wheel(package_info, target_version):
        return True
    files = (package_info.get("releases") or {}).get(target_version) or []
    return ships_riscv64(files) and not upstream_python_versions(package_info, target_version)


def versions_to_declare(
    package_info: Dict, registry_version: str, declared: Set[str], since: Optional[datetime] = None,
) -> tuple:
    """
    The versions of PyPI that the package YAML does not declare, as three
    lists: the ones RISE has to build, the ones it does not, because
    upstream ships them for riscv64 or as pure Python, and the ones it
    cannot, because they have no target at or above the CPython floor.

    We provide the wheels that upstream does not: a version is never built
    here once upstream ships every one of its targets for riscv64, or once it
    went pure Python. A version that upstream ships for riscv64 in part is
    still built, for the targets that are left.
    """
    if since is not None:
        candidates = get_versions_since(package_info, declared, since)
    else:
        latest = get_pypi_latest_version(package_info)
        candidates = [v for v in get_new_versions(package_info, registry_version) or [latest] if v not in declared]
    upstream = [v for v in candidates if shipped_upstream(package_info, v)]
    no_target = [
        v for v in candidates
        if v not in upstream and not upstream_python_versions(package_info, v)
    ]
    return [v for v in candidates if v not in upstream + no_target], upstream, no_target


def parse_since(value: str) -> datetime:
    """Accept a YYYY-MM-DD date or a duration such as 12m / 90d, in UTC."""
    now = datetime.now(timezone.utc)
    m = re.fullmatch(r"(\d+)([dm])", value)
    if not m:
        return datetime.fromisoformat(value).replace(tzinfo=timezone.utc)
    n, unit = int(m.group(1)), m.group(2)
    if unit == "d":
        return now - timedelta(days=n)
    total = now.year * 12 + now.month - 1 - n
    year, month = divmod(total, 12)
    # Clamp the day so e.g. Mar 31 - 1 month lands on Feb 28/29.
    for day in range(now.day, 0, -1):
        try:
            return now.replace(year=year, month=month + 1, day=day)
        except ValueError:
            continue


def get_versions_since(package_info: Dict, declared: Set[str], since: datetime) -> List[str]:
    """
    Return sorted list of stable PyPI versions first uploaded at or after
    `since` that are not yet declared in the package YAML. Unlike
    get_new_versions this is not capped and not relative to the registry
    version: an old release line that saw a point release recently counts.
    """
    result = []
    for raw, files in (package_info.get("releases") or {}).items():
        if raw in declared or not files or all(f.get("yanked") for f in files):
            continue
        try:
            v = version.parse(raw)
        except version.InvalidVersion:
            continue
        if v.is_prerelease or v.is_devrelease:
            continue
        uploaded = min(
            datetime.fromisoformat(f["upload_time_iso_8601"].replace("Z", "+00:00"))
            for f in files if f.get("upload_time_iso_8601")
        )
        if uploaded >= since:
            result.append(raw)
    return sorted(result, key=version.parse)


def declare_versions(yaml_file: Path, new_versions: List[str], package_info: Dict) -> List[str]:
    """
    Append a `- version:` entry, with empty file slots for the Python/Linux targets upstream builds it
    for, for each version not yet listed in the package YAML, and return the
    versions that were added.

    An entry without `tag`/`files` is what the build workflow builds, so this
    is all an upgrade PR has to change.
    """
    content, added = declare_in_text(yaml_file.read_text(), new_versions, package_info)
    if added:
        yaml_file.write_text(content)
    return added


def declare_in_text(content: str, new_versions: List[str], package_info: Dict) -> tuple:
    """
    declare_versions for the text of a package YAML: returns the new text and
    the versions that were added. Each entry is inserted where it keeps the
    versions ordered from the oldest to the newest. The text that was there
    is kept byte for byte, and nothing is written.
    """
    declared = set(re.findall(r"^- version: ['\"]?([^'\"\n]+)", content, re.M))
    added = [v for v in new_versions if v not in declared]
    if not added:
        return content, []
    lines = content.rstrip("\n").split("\n")
    for v in sorted(added, key=version.parse):
        block = yaml.safe_dump([{"version": v}], default_flow_style=False).rstrip("\n").split("\n")
        pythons = upstream_python_versions(package_info, v)
        if pythons is not None:
            block.extend(target_files_lines(pythons))
        at = insertion_line(lines, v)
        lines[at:at] = block
    return "\n".join(lines) + "\n", added


def insertion_line(lines: List[str], new: str) -> int:
    """
    Where the entry of a new version goes, so that the versions stay ordered
    from the oldest to the newest: before the first entry of a later version,
    or after the last line.
    """
    for start, _end in version_blocks(lines):
        declared = re.match(r"- version: ['\"]?([^'\"\n]+)", lines[start])
        try:
            if declared and version.parse(declared[1].strip()) > version.parse(new):
                return start
        except version.InvalidVersion:
            continue
    return len(lines)


def carry_over_patches(
    package: str, new_versions: List[str], declared: Set[str], patches_dir: Path = PATCHES_DIR
) -> List[str]:
    """
    Copy patches/<pkg>/<previous>/ to patches/<pkg>/<new>/ for each new version,
    where <previous> is the version declared immediately before <new> (new
    versions are handled in order, so each one follows the one before it).

    Only that one preceding version is considered: if it has no patch
    directory, the new version gets none either, since its patches may have
    been upstreamed since. A local suffix of the previous directory
    (`2.13.0+cpu`) is kept. Versions that already have a directory are left
    alone. Returns the directories created, relative to `patches_dir`.
    """
    package_dir = next(
        (d for d in sorted(patches_dir.glob("*")) if d.is_dir() and normalize_name(d.name) == normalize_name(package)),
        None,
    )
    if package_dir is None:
        return []

    # Public version -> patch directory name.
    dirs = {}
    for d in package_dir.iterdir():
        if not d.is_dir():
            continue
        try:
            dirs[version.Version(d.name).public] = d.name
        except version.InvalidVersion:
            continue

    known = sorted(set(declared) | set(new_versions), key=version.parse)
    created = []
    for new in sorted(new_versions, key=version.parse):
        new_public = version.parse(new).public
        index = known.index(new)
        if index == 0 or new_public in dirs:
            continue
        source = dirs.get(version.parse(known[index - 1]).public)
        if source is None:
            continue
        local = version.Version(source).local
        target = package_dir / (f"{new}+{local}" if local else new)
        shutil.copytree(package_dir / source, target)
        dirs[new_public] = target.name
        created.append(str(target.relative_to(patches_dir)))
    return created


def fill_python_versions(yaml_file: Path, package_info: Dict) -> List[str]:
    """
    Add or update empty target entries under `files` for every version PyPI has,
    preserving published file metadata and return the versions that changed.

    A target that upstream ships for riscv64 loses its empty slot. A published
    entry of such a target stays: the wheel is in the registry. A version with
    no published file whose every target upstream ships for riscv64 has
    nothing left to build, and is removed, unless it is the only version of
    the file. A version that would otherwise be left with no file is not
    touched: `files` is never empty.
    """
    content = yaml_file.read_text()
    entries = (yaml.safe_load(content) or {}).get("versions") or []
    lines = content.splitlines()
    changed = []
    # Bottom-up so earlier block ranges stay valid after inserts.
    for start, end in reversed(list(version_blocks(lines))):
        raw = str(yaml.safe_load("\n".join(lines[start:end]))[0].get("version"))
        public = version.parse(raw).public
        pythons = upstream_python_versions(package_info, public)
        if pythons is None:
            continue
        block = yaml.safe_load("\n".join(lines[start:end]))[0]
        existing_files = block.get("files") or []
        by_target = {
            item.get("python"): item
            for item in existing_files
            if item.get("python")
        }
        upstream_files = package_info["releases"][public]
        if py3_none_platforms(upstream_files):
            new_files = py3_none_files(existing_files, pythons)
        else:
            shipped = [
                item for item in existing_files
                if "filename" in item
                and item.get("python") not in pythons
                and shipped_for_riscv64(upstream_files, item["python"])
            ]
            new_files = sorted(
                [by_target.get(target, {"python": target}) for target in pythons] + shipped,
                key=lambda item: target_sort_key(item["python"]),
            )
        if existing_files == new_files:
            continue
        if not new_files:
            published = any("filename" in item for item in existing_files)
            if published or len(entries) == 1 or not shipped_upstream(package_info, public):
                continue
            print(f"    [-] {yaml_file.stem}: removed v{raw}, upstream ships every target for riscv64")
            del lines[start:end]
            changed.append(raw)
            continue
        block["files"] = new_files
        replacement = yaml.safe_dump([block], sort_keys=False, allow_unicode=True).splitlines()
        lines[start:end] = replacement
        changed.append(raw)
    if changed:
        yaml_file.write_text("\n".join(lines) + "\n")
    return changed[::-1]


def drop_shipped_targets(content: str, package_info: Dict) -> tuple:
    """
    The text of a package file without what RISE has not built and upstream
    now ships for riscv64, and what was dropped: the targets of each version,
    or None for a version that was removed.

    Only an empty slot goes. A published entry stays: its wheel is in the
    registry. A version that has no file left was never built here and has
    nothing left to build: it is removed, unless it is the only version of
    the file. The rest of the file is kept byte for byte.
    """
    lines = content.splitlines()
    releases = package_info.get("releases") or {}
    blocks = list(version_blocks(lines))
    left = len(blocks)
    dropped = {}
    # Bottom-up so earlier block ranges stay valid after deletions.
    for start, end in reversed(blocks):
        block = yaml.safe_load("\n".join(lines[start:end]))[0]
        raw = str(block.get("version"))
        try:
            upstream_files = releases.get(version.parse(raw).public) or []
        except version.InvalidVersion:
            continue
        files = block.get("files") or []
        shipped = [
            item["python"] for item in files
            if "filename" not in item and shipped_for_riscv64(upstream_files, item["python"])
        ]
        if not shipped:
            continue
        if len(shipped) == len(files):
            if left > 1:
                del lines[start:end]
                left -= 1
                dropped[raw] = None
            continue
        # An empty slot is one line: `  - python: <target>`.
        slots = {
            number for number in range(start, end)
            if (slot := re.fullmatch(r"  - python: ['\"]?([^'\"\s]+)['\"]?\s*", lines[number]))
            and slot.group(1) in shipped
        }
        kept = [line for number, line in enumerate(lines[start:end], start) if number not in slots]
        wanted = [item for item in files if "filename" in item or item["python"] not in shipped]
        if yaml.safe_load("\n".join(kept))[0].get("files") != wanted:
            # The slots are not written that way: write the entry again.
            block["files"] = wanted
            kept = yaml.safe_dump([block], sort_keys=False, allow_unicode=True).splitlines()
        lines[start:end] = kept
        dropped[raw] = shipped
    if not dropped:
        return content, {}
    return "\n".join(lines) + "\n", dict(reversed(dropped.items()))


def undeclarable(package_info: Dict, target: str) -> Optional[str]:
    """Why RISE cannot declare the release `target` of a package, or None when it can."""
    files = (package_info.get("releases") or {}).get(target)
    if not files:
        return f"PyPI has no release {target}"
    if all(f.get("yanked") for f in files):
        return f"{target} is yanked on PyPI"
    if is_pure_python_wheel(package_info, target):
        return f"{target} is pure Python on PyPI"
    if shipped_upstream(package_info, target):
        return f"{target} has riscv64 wheels on PyPI for every target"
    if not upstream_python_versions(package_info, target):
        return f"{target} has no target at or above the CPython floor"
    return None


def declare_version(package: str, target: str) -> Dict[str, any]:
    """
    Declare one exact version of a package in docs/packages/<pkg>.yaml,
    whatever its place among the versions the file already declares.

    This is for a version that another package waits for, which is not
    always the newest release. The version gets the target slots upstream
    builds it for, and the patches of the version declared just before it.
    Nothing is written when `undeclarable()` gives a reason.
    """
    yaml_file = package_yaml(package)
    package_data = load_package_yaml(package)
    if package_data is None:
        print(f"[X] No {yaml_file.relative_to(ROOT_DIR)}")
        return {"status": "error", "package": package, "error": "No docs/packages YAML"}
    declared = declared_versions(package_data)
    if target in declared:
        print(f"[+] {package} v{target} is already declared")
        return {"status": "up_to_date", "package": package}
    pypi_info = get_pypi_package_info(package)
    if pypi_info is None:
        print(f"[X] Could not get PyPI info for {package}")
        return {"status": "error", "package": package, "error": "Could not get PyPI info"}
    if reason := undeclarable(pypi_info, target):
        print(f"[X] {package}: {reason}")
        return {"status": "error", "package": package, "error": reason}
    declare_versions(yaml_file, [target], pypi_info)
    print(f"[+] declared {package} v{target} in {yaml_file.relative_to(ROOT_DIR)}")
    for created in carry_over_patches(package, [target], declared):
        print(f"    [+] copied the patches of the previous version to patches/{created}")
    return {"status": "need_upgrade", "package": package}


def compare_versions(registry_version: str, pypi_version: str) -> int:
    """Compare two version strings. Returns 0 if version matches, -1 otherwise."""
    reg_ver = version.parse(registry_version)
    pypi_ver = version.parse(pypi_version)
    if reg_ver < pypi_ver:
        return -1
    return 0


def check_package(
    package: str,
    since: Optional[datetime] = None,
    declare: bool = False,
    base_file: Optional[Path] = None,
) -> Dict[str, any]:
    """
    Check a single package against PyPI for versions to declare, and
    optionally declare them in the working tree.

    With `since`, every stable release uploaded since that date and missing
    from the YAML counts as an upgrade, not just the ones newer than the
    registry. With `declare`, the new versions are written to
    docs/packages/<pkg>.yaml for the caller to commit.

    A version that PyPI yanked and a package that upstream now ships are not
    handled here: a tick of the orchestrator marks the one and deprecates the
    other (pipeline/upstream.py).
    """

    package_data = load_package_yaml(package)
    if package_data is None:
        print(f"[X] No {package_yaml(package).relative_to(ROOT_DIR)}")
        return {"status": "error", "package": package, "error": "No docs/packages YAML"}

    registry_version = get_registry_latest_version(package_data)
    if registry_version is None:
        print(f"[X] No tracked version in {package_yaml(package).relative_to(ROOT_DIR)}")
        return {"status": "error", "package": package, "error": "No tracked version in YAML"}

    pypi_info = get_pypi_package_info(package)
    if pypi_info is None:
        print(f"[X] Could not get PyPI info for {package}")
        return {"status": "error", "package": package, "error": "Could not get PyPI info"}

    pypi_version = get_pypi_latest_version(pypi_info)
    up_to_date = {
        "status": "up_to_date",
        "package": package,
        "registry_version": registry_version,
        "pypi_version": pypi_version,
    }
    if compare_versions(registry_version, pypi_version) == 0 and since is None:
        print(f"[+] {package} v{pypi_version} is up to date")
        return up_to_date

    declared = declared_versions(package_data)
    new_versions, upstream, no_target = versions_to_declare(pypi_info, registry_version, declared, since)
    if upstream:
        print(f"    [=] {package}: skipping {', '.join(f'v{v}' for v in upstream)}, "
              "already riscv64 for every target, or pure Python, upstream")
    if no_target:
        print(f"    [=] {package}: skipping {', '.join(f'v{v}' for v in no_target)}, "
              "no target at or above the CPython floor")

    if not new_versions:
        if since is not None:
            print(f"[+] {package}: every release since {since:%Y-%m-%d} is declared or shipped upstream")
        else:
            print(f"[+] {package} v{pypi_version} is up to date")
        return up_to_date

    print(f"[^] {package} can be upgraded: v{registry_version} -> {', '.join(f'v{v}' for v in new_versions)}")
    if declare:
        added = declare_versions(package_yaml(package), new_versions, pypi_info)
        print(f"    [+] declared {', '.join(f'v{v}' for v in added)} in {package_yaml(package).relative_to(ROOT_DIR)}")
        # The package branch can be stale (it is not rebased while its PR is
        # open), so a version it adds may already be on the base branch, where
        # it was built with or without patches. Only a version the base does
        # not declare is new enough to get the previous version's patches.
        on_base = base_versions(base_file) if base_file else set()
        fresh = [v for v in added if v not in on_base]
        if len(fresh) < len(added):
            print(f"    [=] {package}: {', '.join(f'v{v}' for v in added if v not in fresh)} "
                  "already declared on the base branch, not copying patches")
        for created in carry_over_patches(package, fresh, declared):
            print(f"    [+] copied the patches of the previous version to patches/{created}")
    return {
        "status": "need_upgrade",
        "package": package,
        "registry_version": registry_version,
        "pypi_version": pypi_version,
        "new_versions": new_versions,
    }


def print_summary(results: List[Dict[str, any]]):
    """Print a formatted summary of all results."""
    up_to_date, need_upgrade, errors = [], [], []

    for result in results:
        {
            "up_to_date": up_to_date,
            "need_upgrade": need_upgrade,
            "error": errors,
        }.get(result["status"], []).append(result)

    print("\n" + "=" * 80)
    print("SUMMARY")
    print("=" * 80)

    print(f"\n[+] UP TO DATE ({len(up_to_date)} packages):")
    if up_to_date:
        max_name_len = max(len(r["package"]) for r in up_to_date)
        for result in sorted(up_to_date, key=lambda x: x["package"]):
            print(f"    {result['package']:<{max_name_len}} v{result['pypi_version']}")
    else:
        print("    (none)")

    print(f"\n[^] NEED UPGRADE ({len(need_upgrade)} packages):")
    if need_upgrade:
        max_name_len = max(len(r["package"]) for r in need_upgrade)
        max_reg_version_len = max(len(f"v{r['registry_version']}") for r in need_upgrade)
        for result in sorted(need_upgrade, key=lambda x: x["package"]):
            reg_version = f"v{result['registry_version']}"
            versions = ", ".join(f"v{v}" for v in result["new_versions"])
            print(f"    {result['package']:<{max_name_len}} {reg_version:>{max_reg_version_len}} -> {versions}")
    else:
        print("    (none)")

    if errors:
        print(f"\n[X] ERRORS ({len(errors)} packages):")
        max_name_len = max(len(r["package"]) for r in errors)
        for result in sorted(errors, key=lambda x: x["package"]):
            print(f"    {result['package']:<{max_name_len}} {result['error']}")

    print("\n" + "=" * 80)


def _self_test():
    """Sanity-check has_any_riscv64_wheel's per-interpreter matching. Run with --self-test."""
    releases = {
        "1.0": [
            {"filename": "pkg-1.0-cp312-cp312-manylinux_2_34_riscv64.whl"},
            {"filename": "pkg-1.0-cp313-cp313-manylinux_2_34_riscv64.whl"},
            {"filename": "pkg-1.0-cp314-cp314-manylinux_2_34_riscv64.whl"},
            {"filename": "pkg-1.0-cp312-abi3-manylinux_2_34_x86_64.whl"},  # not riscv64
        ]
    }
    info = {"releases": releases}
    # Missing 3.14t, but 3.12/3.13/3.14 are covered: upstream ships the
    # version even though the matrix isn't complete.
    assert has_any_riscv64_wheel(info, "1.0") is True
    assert has_any_riscv64_wheel(info, "1.0", ["3.14t"]) is False

    releases["1.0"].append({"filename": "pkg-1.0-cp314-cp314t-manylinux_2_34_riscv64.whl"})
    assert has_any_riscv64_wheel(info, "1.0") is True

    # abi3 wheel covers any cp3X >= its floor, but never a free-threaded target.
    abi3_info = {"releases": {"1.0": [
        {"filename": "pkg-1.0-cp39-abi3-manylinux_2_34_riscv64.whl"},
    ]}}
    assert has_any_riscv64_wheel(abi3_info, "1.0", ["3.12", "3.13", "3.14"]) is True
    assert has_any_riscv64_wheel(abi3_info, "1.0", ["3.14t"]) is False

    def files(requires_python, *wheels):
        return [{
            "filename": (
                f"pkg-1.0-{wheel}.whl" if "linux_" in wheel or wheel.endswith("-any")
                else f"pkg-1.0-{wheel}-manylinux_2_28_x86_64.whl"
            ),
            "requires_python": requires_python,
        } for wheel in wheels] + [{"filename": "pkg-1.0.tar.gz", "requires_python": requires_python}]

    def pythons(*args):
        return upstream_python_versions({"releases": {"1.0": files(*args)}}, "1.0")

    assert upstream_python_versions({"releases": {}}, "1.0") is None
    # The policy removes pre-3.11 targets and unsupported cp313t. Ancient
    # cp37m and PyPy wheels say nothing.
    assert pythons(">=3.7", "cp37-cp37m", "pp310-pypy310_pp73", "cp310-cp310", "cp313-cp313",
                   "cp313-cp313t", "cp315-cp315t") == [
        "3.13:manylinux", "3.15t:manylinux"
    ]
    # Compressed tag sets count; abi3 is one build, pure wheels say nothing.
    assert pythons(None, "cp313.cp314-cp313") == ["3.13:manylinux"]
    assert pythons(None, "cp312-cp312-musllinux_1_2_x86_64") == ["3.12:musllinux"]
    assert pythons(None, "cp310-abi3", "cp314-cp314t", "py3-none") == [
        "3.11-abi3:manylinux", "3.14t:manylinux"
    ]
    # Platform-specific abi3 floors collapse to the oldest floor.
    assert pythons(None, "cp38-abi3", "cp311-abi3", "cp314-cp314t") == [
        "3.11-abi3:manylinux", "3.14t:manylinux"
    ]
    # A wheel says nothing for an interpreter that its Requires-Python leaves
    # out, below its range or above it: nothing can install it there.
    assert pythons(">=3.12", "cp311-cp311", "cp312-cp312", "cp313-cp313") == [
        "3.12:manylinux", "3.13:manylinux"
    ]
    assert pythons("<3.15,>=3.10", "cp314-cp314", "cp314-cp314t", "cp315-cp315", "cp315-cp315t") == [
        "3.14:manylinux", "3.14t:manylinux"
    ]
    # A bound on the patch level keeps the minor.
    assert pythons(">=3.11.4,<3.13.2", "cp311-cp311", "cp312-cp312", "cp313-cp313", "cp314-cp314") == [
        "3.11:manylinux", "3.12:manylinux", "3.13:manylinux"
    ]
    # An abi3 floor below Requires-Python is raised to the lowest Python it allows.
    assert pythons(">=3.12", "cp311-abi3") == ["3.12-abi3:manylinux"]
    assert pythons(">=3.9", "cp38-abi3") == ["3.11-abi3:manylinux"]
    assert pythons(">=3.13", "cp39-abi3", "cp312-cp312", "cp313-cp313") == [
        "3.13:manylinux", "3.13-abi3:manylinux"
    ]
    # With every wheel left out, Requires-Python decides as for an sdist.
    assert pythons(">=3.14", "cp311-cp311") == ["3.14:manylinux", "3.15:manylinux"]
    assert python_allowed(None, 11) and python_allowed("not a specifier", 11)
    # A target that upstream ships for riscv64 is left out, one by one.
    # manylinux and musllinux for x86_64 and only manylinux for riscv64: the
    # musllinux targets are still to build.
    both = ("cp312-cp312", "cp313-cp313",
            "cp312-cp312-musllinux_1_2_x86_64", "cp313-cp313-musllinux_1_2_x86_64")
    assert pythons(None, *both) == [
        "3.12:manylinux", "3.12:musllinux", "3.13:manylinux", "3.13:musllinux"
    ]
    assert pythons(None, *both, "cp312-cp312-manylinux_2_39_riscv64",
                   "cp313-cp313-manylinux_2_38_riscv64.manylinux_2_39_riscv64") == [
        "3.12:musllinux", "3.13:musllinux"
    ]
    # An interpreter that the riscv64 wheels of upstream do not cover is still to build.
    assert pythons(None, *both, "cp313-cp313-manylinux_2_39_riscv64",
                   "cp313-cp313-musllinux_1_2_riscv64") == ["3.12:manylinux", "3.12:musllinux"]
    assert pythons(None, "cp314-cp314", "cp314-cp314t", "cp314-cp314-manylinux_2_39_riscv64") == [
        "3.14t:manylinux"
    ]
    # Everything shipped for riscv64 leaves nothing to build.
    assert pythons(None, *both, "cp312-cp312-manylinux_2_39_riscv64", "cp313-cp313-manylinux_2_39_riscv64",
                   "cp312-cp312-musllinux_1_2_riscv64", "cp313-cp313-musllinux_1_2_riscv64") == []
    # A riscv64 abi3 wheel serves its abi3 target and every Python from its
    # floor, but no free-threaded one and no other platform.
    assert pythons(None, "cp39-abi3", "cp312-cp312", "cp314-cp314t", "cp39-abi3-musllinux_1_2_x86_64",
                   "cp39-abi3-manylinux_2_39_riscv64") == ["3.11-abi3:musllinux", "3.14t:manylinux"]
    assert pythons(None, "cp312-abi3", "cp311-cp311", "cp312-abi3-manylinux_2_39_riscv64") == [
        "3.11:manylinux"
    ]
    # Version-specific riscv64 wheels do not serve an abi3 target.
    assert pythons(None, "cp311-abi3", "cp311-cp311-manylinux_2_39_riscv64") == ["3.11-abi3:manylinux"]
    # A riscv64 wheel that is yanked, or that the Python of the target cannot
    # install, serves nothing.
    assert shipped_for_riscv64([{"filename": "pkg-1.0-cp312-cp312-manylinux_2_39_riscv64.whl"}], "3.12:manylinux")
    assert not shipped_for_riscv64(
        [{"filename": "pkg-1.0-cp312-cp312-manylinux_2_39_riscv64.whl", "yanked": True}], "3.12:manylinux")
    assert not shipped_for_riscv64(
        [{"filename": "pkg-1.0-cp39-abi3-manylinux_2_39_riscv64.whl", "requires_python": "<3.12"}],
        "3.12:manylinux")
    # A py3-none riscv64 wheel serves its platform.
    assert pythons(">=3.9", "py3-none-manylinux_2_28_x86_64", "py3-none-musllinux_1_2_x86_64",
                   "py3-none-manylinux_2_39_riscv64") == ["3.11:musllinux"]
    # A version is left to upstream only once nothing is left to build.
    def info(*wheels):
        return {"info": {"version": "1.0"}, "releases": {"0.9": [], "1.0": files(None, *wheels)}}
    assert versions_to_declare(info(*both, "cp312-cp312-manylinux_2_39_riscv64"), "0.9", {"0.9"}) == (["1.0"], [], [])
    assert versions_to_declare(info(
        "cp312-cp312", "cp312-cp312-manylinux_2_39_riscv64"), "0.9", {"0.9"}) == ([], ["1.0"], [])
    assert versions_to_declare(info("py3-none-any"), "0.9", {"0.9"}) == ([], ["1.0"], [])
    # A version with no target at or above the floor is not to build.
    assert versions_to_declare(info("cp39-cp39", "cp310-cp310"), "0.9", {"0.9"}) == ([], [], ["1.0"])
    # A py3-none riscv64 wheel ships the version, like any other riscv64 wheel.
    none = ("py3-none-manylinux_2_28_x86_64", "py3-none-musllinux_1_2_x86_64")
    assert versions_to_declare(info(
        *none, "py3-none-manylinux_2_39_riscv64", "py3-none-musllinux_1_2_riscv64"), "0.9", {"0.9"}) == ([], ["1.0"], [])
    # manylinux only for riscv64: the musllinux target is to build as long
    # as upstream does not ship it, whatever the package built before.
    partly = info(*none, "py3-none-manylinux_2_39_riscv64")
    assert versions_to_declare(partly, "0.9", {"0.9"}) == (["1.0"], [], [])
    assert upstream_python_versions(partly, "1.0") == ["3.11:musllinux"]
    assert upstream_python_versions(info(*none), "1.0") == ["3.11:manylinux", "3.11:musllinux"]
    # RISE ships musllinux when upstream ships it for x86_64 and not for
    # riscv64, and never otherwise.
    assert pythons(None, "cp312-cp312", "cp312-cp312-musllinux_1_2_x86_64") == [
        "3.12:manylinux", "3.12:musllinux"
    ]
    assert pythons(None, "cp312-cp312", "cp312-cp312-musllinux_1_2_aarch64") == ["3.12:manylinux"]
    assert pythons(None, "cp312-cp312") == ["3.12:manylinux"]
    assert pythons(None, "cp312-cp312", "cp312-cp312-musllinux_1_2_x86_64",
                   "cp312-cp312-musllinux_1_2_riscv64") == ["3.12:manylinux"]
    # Each interpreter on its own: cp313 has no musllinux wheel for x86_64.
    assert pythons(None, "cp312-cp312", "cp313-cp313", "cp312-cp312-musllinux_1_2_x86_64",
                   "cp313-cp313-musllinux_1_2_aarch64") == [
        "3.12:manylinux", "3.12:musllinux", "3.13:manylinux"
    ]
    assert pythons(None, "py3-none", "py3-none-musllinux_1_2_aarch64") == ["3.11:manylinux"]
    # Version-specific wheels shipped next to an abi3 one are kept: pip prefers them.
    assert pythons(None, "cp311-cp311", "cp312-abi3", "cp312-cp312", "cp313-cp313") == [
        "3.11:manylinux", "3.12:manylinux", "3.12-abi3:manylinux", "3.13:manylinux"
    ]
    # A py3-none wheel is one build: one target per platform built, at the
    # lowest supported Python.
    musl = "py3-none-musllinux_1_2_x86_64"
    both = "py3-none-manylinux_2_17_x86_64.musllinux_1_1_x86_64"
    assert pythons(None, "py3-none") == ["3.11:manylinux"]
    assert pythons(">=3.7", "py2.py3-none") == ["3.11:manylinux"]
    assert pythons(">=3.12,<3.14", "py3-none") == ["3.12:manylinux"]
    assert pythons("<3.11", "py3-none") == []
    assert pythons(None, "py3-none", "py3-none-manylinux_2_28_aarch64", musl) == [
        "3.11:manylinux", "3.11:musllinux"
    ]
    assert pythons(None, musl) == ["3.11:musllinux"]
    assert pythons(None, both) == ["3.11:manylinux"]
    assert pythons(None, "py3-none", "py3-none-any") == ["3.11:manylinux"]
    # CPython wheels next to a py3-none one, sdist-only and pure releases are
    # not py3-none releases.
    assert pythons(None, "cp312-cp312", musl) == ["3.12:manylinux"]
    every = [f"3.{minor}:manylinux" for minor in range(12, 16)]
    assert pythons(">=3.12") == every
    assert pythons(">=3.12", "py3-none-any") == every
    assert target_files(["3.10-abi3:manylinux", "3.14t:musllinux"]) == [
        {"python": "3.10-abi3:manylinux"},
        {"python": "3.14t:musllinux"},
    ]

    # Existing target files are refreshed, while published metadata remains untouched.
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        package_file = Path(tmp) / "pkg.yaml"
        package_file.write_text(
            "versions:\n"
            "- version: '1.0'\n"
            "  files:\n"
            "  - python: 3.10:manylinux\n"
            "    filename: pkg.whl\n"
            "    sha256: abc\n"
            "- version: '2.0'\n"
            "  files:\n"
            "  - python: 3.12:manylinux\n"
        )
        info = {"releases": {
            "1.0": files(">=3.11", "cp311-cp311", "cp312-cp312"),
            "2.0": files(">=3.12", "cp312-cp312"),
        }}
        assert fill_python_versions(package_file, info) == ["1.0"]
        updated = yaml.safe_load(package_file.read_text())["versions"]
        assert updated[0]["files"] == [
            {"python": "3.11:manylinux"},
            {"python": "3.12:manylinux"},
        ]

    # A py3-none release, through both writers. Published entries all stay, and
    # the musllinux target that upstream ships for x86_64 gets its slot, also
    # in a package that never recorded musllinux.
    musl_info = {"releases": {v: files(None, "py3-none", musl) for v in ("1.0", "2.0", "3.0")}}
    published = [{"python": f"3.{m}:manylinux", "filename": "pkg-1.0-py3-none-manylinux_2_39_riscv64.whl",
                  "sha256": "abc"} for m in (12, 13)]
    with tempfile.TemporaryDirectory() as tmp:
        package_file = Path(tmp) / "pkg.yaml"
        package_file.write_text(yaml.safe_dump({"versions": [
            {"version": "1.0", "files": published + [{"python": "3.14:manylinux"}]},
            {"version": "2.0", "files": target_files(every)},
        ]}, sort_keys=False))
        assert fill_python_versions(package_file, musl_info) == ["1.0", "2.0"]
        assert declare_versions(package_file, ["3.0"], musl_info) == ["3.0"]
        updated = yaml.safe_load(package_file.read_text())["versions"]
        assert [v["files"] for v in updated] == [[{"python": "3.11:musllinux"}] + published] + [
            target_files(["3.11:manylinux", "3.11:musllinux"])
        ] * 2
        assert fill_python_versions(package_file, musl_info) == []

        # A declared version goes where it keeps the versions ordered, and
        # the text that was there stays byte for byte.
        ordered_info = {"releases": {
            v: files(None, "py3-none", musl) for v in ("1.5", "1.10", "2.0rc1", "0.9", "4.0")
        }}
        before = package_file.read_text()
        text, added = declare_in_text(before, ["4.0", "1.10", "0.9", "2.0rc1", "1.5"], ordered_info)
        assert added == ["4.0", "1.10", "0.9", "2.0rc1", "1.5"]
        assert [str(v["version"]) for v in yaml.safe_load(text)["versions"]] == [
            "0.9", "1.0", "1.5", "1.10", "2.0rc1", "2.0", "3.0", "4.0"
        ]
        kept = iter(text.splitlines())
        assert all(line in kept for line in before.splitlines())

        # Upstream ships riscv64 wheels: an empty slot of a shipped target
        # goes, a published entry stays, and the musllinux targets that
        # upstream does not ship for riscv64 are still to build.
        def shipped_info(*riscv64):
            x86 = ("cp312-cp312", "cp313-cp313",
                   "cp312-cp312-musllinux_1_2_x86_64", "cp313-cp313-musllinux_1_2_x86_64")
            return {"releases": {v: files(None, *x86, *riscv64) for v in ("1.0", "2.0", "3.0")}}
        manylinux = ("cp312-cp312-manylinux_2_39_riscv64", "cp313-cp313-manylinux_2_39_riscv64")
        musllinux = ("cp312-cp312-musllinux_1_2_riscv64", "cp313-cp313-musllinux_1_2_riscv64")
        published = ("  - python: 3.12:manylinux\n"
                     "    filename: pkg-cp312.whl\n"
                     "    sha256: abc\n")
        declared = (
            "package-name: pkg\n"
            "versions:\n"
            "- version: '1.0'\n"
            "  tag: pkg-v1.0-1\n"
            "  files:\n"
            f"{published}"
            "  - python: 3.13:manylinux\n"
            "- version: '2.0'\n"
            "  files:\n"
            "  - python: 3.12:manylinux\n"
            "  - python: 3.13:manylinux\n"
        )
        package_file.write_text(declared)
        assert fill_python_versions(package_file, shipped_info(*manylinux)) == ["1.0", "2.0"]
        after = yaml.safe_load(package_file.read_text())["versions"]
        assert [item["python"] for item in after[0]["files"]] == [
            "3.12:manylinux", "3.12:musllinux", "3.13:musllinux"
        ]
        assert after[0]["files"][0]["filename"] == "pkg-cp312.whl"
        assert [item["python"] for item in after[1]["files"]] == ["3.12:musllinux", "3.13:musllinux"]
        # Every target shipped: the published entry is all that is left of
        # 1.0, and 2.0, which has no published file, is removed.
        package_file.write_text(declared)
        assert fill_python_versions(package_file, shipped_info(*manylinux, *musllinux)) == ["1.0", "2.0"]
        after = yaml.safe_load(package_file.read_text())["versions"]
        assert [str(entry["version"]) for entry in after] == ["1.0"]
        assert after[0]["files"] == [
            {"python": "3.12:manylinux", "filename": "pkg-cp312.whl", "sha256": "abc"}
        ]
        assert fill_python_versions(package_file, shipped_info(*manylinux, *musllinux)) == []
        # What the tick drops: the empty slots that upstream ships, and the
        # version that is left with nothing. The rest is kept byte for byte.
        text, dropped = drop_shipped_targets(declared, shipped_info(*manylinux))
        assert dropped == {"1.0": ["3.13:manylinux"], "2.0": None}
        assert text == (
            "package-name: pkg\n"
            "versions:\n"
            "- version: '1.0'\n"
            "  tag: pkg-v1.0-1\n"
            "  files:\n"
            f"{published}"
        )
        assert drop_shipped_targets(text, shipped_info(*manylinux)) == (text, {})
        # A slot that upstream does not ship for riscv64 stays, and so does its version.
        mixed = declared + "  - python: 3.13:musllinux\n"
        text, dropped = drop_shipped_targets(mixed, shipped_info(*manylinux))
        assert dropped == {"1.0": ["3.13:manylinux"], "2.0": ["3.12:manylinux", "3.13:manylinux"]}
        assert text.endswith("- version: '2.0'\n  files:\n  - python: 3.13:musllinux\n")
        assert drop_shipped_targets(declared, shipped_info()) == (declared, {})
        # The only version of a file is never removed, and `files` is never empty.
        only = ("package-name: pkg\n"
                "versions:\n"
                "- version: '2.0'\n"
                "  files:\n"
                "  - python: 3.12:manylinux\n")
        package_file.write_text(only)
        assert fill_python_versions(package_file, shipped_info(*manylinux, *musllinux)) == []
        assert package_file.read_text() == only
        assert drop_shipped_targets(only, shipped_info(*manylinux)) == (only, {})
    # A package with no targets yet, or with a musllinux one, gets both.
    with tempfile.TemporaryDirectory() as tmp:
        package_file = Path(tmp) / "pkg.yaml"
        for existing in ([], [{"python": "3.11:musllinux"}]):
            package_file.write_text(yaml.safe_dump(
                {"versions": [{"version": "1.0", "files": existing}]}, sort_keys=False))
            declare_versions(package_file, ["3.0"], musl_info)
            updated = yaml.safe_load(package_file.read_text())["versions"]
            assert updated[1]["files"] == target_files(["3.11:manylinux", "3.11:musllinux"])

    # Patches are carried over only from the immediately preceding version.
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for name in ("1.0.0", "2.0.0"):
            (root / "My_Pkg" / name).mkdir(parents=True)
            (root / "My_Pkg" / name / "0001-fix.patch").write_text(name)
        (root / "torch" / "2.13.0+cpu").mkdir(parents=True)
        (root / "torch" / "2.13.0+cpu" / "0001-fix.patch").write_text("x")
        declared = {"1.0.0", "1.1.0", "2.0.0"}  # 1.1.0 is on main without patches
        # 1.2.0 follows 1.1.0, which has none: nothing is copied (upstreamed).
        assert carry_over_patches("my-pkg", ["1.2.0"], declared, root) == []
        # 2.1.0 and 2.2.0 chain from 2.0.0 and then from 2.1.0.
        assert carry_over_patches("my-pkg", ["2.2.0", "2.1.0"], declared, root) == \
            ["My_Pkg/2.1.0", "My_Pkg/2.2.0"]
        assert (root / "My_Pkg" / "2.2.0" / "0001-fix.patch").read_text() == "2.0.0"
        # A new version below everything declared has no predecessor.
        assert carry_over_patches("my-pkg", ["0.9.0"], declared, root) == []
        assert carry_over_patches("unpatched", ["1.0.0"], {"0.1"}, root) == []
        assert carry_over_patches("torch", ["2.14.0"], {"2.13.0"}, root) == ["torch/2.14.0+cpu"]

    # A release that cannot be declared, and why.
    def release(requires_python, *wheels, **extra):
        return {"releases": {"1.0": [dict(f, **extra) for f in files(requires_python, *wheels)]}}

    assert undeclarable({"releases": {}}, "1.0") == "PyPI has no release 1.0"
    assert undeclarable(release(">=3.11", "cp312-cp312"), "1.0") is None
    assert undeclarable(release(">=3.11", "cp312-cp312", yanked=True), "1.0") == "1.0 is yanked on PyPI"
    assert undeclarable(release(">=3.11", "cp312-cp312-manylinux_2_34_riscv64"), "1.0") == \
        "1.0 has riscv64 wheels on PyPI for every target"
    # A release that upstream ships for riscv64 in part can be declared, for the rest.
    assert undeclarable(release(
        ">=3.11", "cp312-cp312", "cp312-cp312-musllinux_1_2_x86_64",
        "cp312-cp312-manylinux_2_39_riscv64",
    ), "1.0") is None
    assert undeclarable(release(">=3.11", "py3-none-any"), "1.0") == "1.0 is pure Python on PyPI"
    assert undeclarable(release(">=3.8", "cp39-cp39", "cp310-cp310"), "1.0") == \
        "1.0 has no target at or above the CPython floor"

    print("[+] self-test passed")


def main():
    import argparse

    parser = argparse.ArgumentParser(description="Check package versions between riscv64 registry and PyPI")
    parser.add_argument("packages", nargs="*", help="Specific packages to check (default: active docs/packages/*.yaml files)")
    parser.add_argument("--since", type=parse_since, metavar="DATE|Nd|Nm",
                        help="Treat every stable release uploaded since this date (YYYY-MM-DD) or duration (e.g. 12m, 90d) "
                             "that docs/packages/<pkg>.yaml does not list as a version to add, uncapped")
    parser.add_argument("--declare", action="store_true",
                        help="Apply the outcome to the working tree: declare the new versions in "
                             "docs/packages/<pkg>.yaml")
    parser.add_argument("--version", metavar="VERSION",
                        help="With --declare and one package: declare exactly this version, which need not be "
                             "the newest, and do nothing else")
    parser.add_argument("--base-file", type=Path, metavar="FILE",
                        help="Base branch copy of the package YAML (as for pending_versions.py): with --declare, "
                             "only versions it does not declare get the previous version's patches")
    parser.add_argument("--python-targets", action="store_true",
                        help="Add or update each version's target entries under files "
                             "from the wheels upstream builds")
    parser.add_argument("--summary", action="store_true", help="Show detailed summary at the end")
    parser.add_argument("--self-test", action="store_true", help="Run internal sanity checks and exit")

    args = parser.parse_args()

    if args.self_test:
        _self_test()
        return

    if args.python_targets:
        failed = []
        for package in args.packages or read_packages():
            package_data = load_package_yaml(package)
            if package_data is None:
                print(f"[X] No {package_yaml(package).relative_to(ROOT_DIR)}")
                failed.append(package)
                continue
            pypi_info = get_pypi_package_info(package_data.get("package-name", package))
            if pypi_info is None:
                print(f"[X] Could not get PyPI info for {package}")
                failed.append(package)
                continue
            changed = fill_python_versions(package_yaml(package), pypi_info)
            if changed or args.packages:
                print(f"[+] {package}: python targets updated for "
                      f"{', '.join(f'v{v}' for v in changed) or 'nothing'}")
        if failed:
            sys.exit(f"[X] Failed: {', '.join(failed)}")
        return

    if args.version:
        if not args.declare or len(args.packages) != 1:
            parser.error("--version needs --declare and exactly one package")
        if declare_version(args.packages[0], args.version)["status"] == "error":
            sys.exit(1)
        return

    if args.packages:
        packages = args.packages
        print(f"Checking {len(packages)} specified package(s)...")
    else:
        packages = read_packages()
        print("Checking package versions between riscv64 registry and PyPI...")
        print(f"Found {len(packages)} packages to check")

    results = []
    for package in packages:
        try:
            results.append(check_package(package, since=args.since, declare=args.declare,
                                         base_file=args.base_file))
        except KeyboardInterrupt:
            print("\n[!] Interrupted by user")
            sys.exit(1)
        except Exception as e:
            print(f"[X] Error checking {package}: {e}")
            results.append({"status": "error", "package": package, "error": str(e)})

    if args.summary or len(packages) > 5:
        print_summary(results)

    if any(r["status"] == "error" for r in results):
        sys.exit(1)


if __name__ == "__main__":
    main()
