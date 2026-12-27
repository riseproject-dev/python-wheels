#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The RISE Project

# SPDX-License-Identifier: MIT
"""
Script to check if packages in the riscv64 registry are up to date with PyPI.

This script compares versions between the riscv64 registry and PyPI to determine
if packages should be upgraded or can be deprecated.

It is inspired by the check_versions.py script at:

https://gitlab.com/riseproject/python/wheel_builder/-/blob/main/ci_scripts/check_versions.py
"""

import json
import re
import shutil
import sys
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Set
from packaging import version
from packaging.specifiers import SpecifierSet
from pathlib import Path
import requests
import yaml

from github_issues import fetch_issues, normalize_name, oldest_open_issue
from pending_versions import (
    RISCV64_PYTHONS,
    apply_floor_to_targets,
    base_versions,
)
from update_doc import version_blocks


ROOT_DIR = Path(__file__).resolve().parent.parent
DOCS_DIR = ROOT_DIR / "docs" / "packages"
PATCHES_DIR = ROOT_DIR / "patches"

# Python versions riscv64 can build (cp314t -> "3.14t"); an upstream riscv64
# wheel for any of them deprecates our own build. "3.14t" is the free-threaded
# build — a distinct ABI from "3.14", so it needs its own wheel.
TARGET_PYTHON_VERSIONS = [f"3.{tag[3:]}" for tag in RISCV64_PYTHONS]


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
    manylinux and musllinux is one build, recorded as manylinux.
    """
    platforms = set()
    for f in files:
        tags = _parse_wheel_tags(f.get("filename", ""))
        families = linux_platform_families(tags[2]) if tags else set()
        if not families:
            continue
        if "py3" not in tags[0].split(".") or tags[1] != "none":
            return set()
        platforms.add("manylinux" if "manylinux" in families else "musllinux")
    return platforms


def upstream_python_versions(package_info: Dict, target_version: str) -> Optional[List[str]]:
    """
    The Python/Linux targets ("3.11:manylinux", "3.14t:musllinux") RISE
    is allowed to build for target_version, derived from what upstream builds.
    from its wheels on PyPI, or None if PyPI doesn't have that version.

    A cpXY-cpXY or cpXY-cpXYt wheel means that interpreter, and a cpXY-abi3
    wheel records `3.X-abi3`: its ABI floor, distinct from the interpreter
    selected to build it on riscv64 (gotcha 11). Upstream may ship both for
    the same interpreters (drjit: cp312-abi3 next to cp312..cp314), and pip
    then prefers the version-specific wheel, so both are kept.
    A py3-none wheel is one build for every Python, so each platform upstream
    builds it for gets one target, at the lowest supported Python.
    Without either (sdist-only or pure wheels), requires_python decides over the
    RISCV64_PYTHONS, leaving out free-threaded builds since nothing says
    upstream supports them: an sdist compiles per interpreter.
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
        platforms = linux_platform_families(tags[2])
        for platform in platforms:
            for py in tags[0].split("."):
                if not re.fullmatch(r"cp3\d+", py):
                    continue
                for abi in tags[1].split("."):
                    if abi in (py, py + "t"):
                        built[platform].add(abi)
                    elif abi.startswith("abi3"):
                        abi3_floors[platform].add(py)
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

    return sorted(
        apply_floor_to_targets(
            f"{display(tag)}:{platform}" for platform, tags in built.items() for tag in tags
        ),
        key=target_sort_key,
    )


def recorded_platform_targets(targets: List[str], entries: List[Dict]) -> List[str]:
    """
    Leave musllinux out of a py3-none release's targets when the package records
    other targets but never a musllinux one: its workflow does not build it, and
    publishing fails on a declared target that got no wheel.
    """
    recorded = {
        item["python"].rsplit(":", 1)[1]
        for entry in entries
        for item in entry.get("files") or []
        if item.get("python")
    }
    if not recorded or "musllinux" in recorded:
        return targets
    return [t for t in targets if not t.endswith(":musllinux")] or targets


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


_issues: Optional[Dict] = None


def find_upstream_issue(package: str) -> Optional[str]:
    """
    Number of the package's oldest open "{package} riscv64 support" issue.

    The issues are fetched once and reused for every package of the run.
    """
    global _issues
    if _issues is None:
        try:
            # Project fields are not needed here, and the nightly token cannot read them.
            _issues = fetch_issues(with_project=False)
        except RuntimeError as e:
            print(f"warning: {e}", file=sys.stderr)
            _issues = {}
    issue = oldest_open_issue(_issues, package)
    return str(issue["number"]) if issue else None


def deprecate_package(package: str) -> bool:
    """
    Deprecate our wheel in the working tree by prefixing
    docs/packages/<pkg>.yaml with `deprecated:`. Returns False when it is
    already deprecated.
    """
    yaml_file = package_yaml(package)
    content = yaml_file.read_text()
    if content.startswith("deprecated:"):
        return False
    yaml_file.write_text(f"deprecated:\n{content}")
    return True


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
    content = yaml_file.read_text()
    declared = set(re.findall(r"^- version: ['\"]?([^'\"\n]+)", content, re.M))
    entries = (yaml.safe_load(content) or {}).get("versions") or []
    added = [v for v in new_versions if v not in declared]
    if not added:
        return []
    lines = [content.rstrip("\n")]
    for v in added:
        lines.append(yaml.safe_dump([{"version": v}], default_flow_style=False).rstrip("\n"))
        pythons = upstream_python_versions(package_info, v)
        if pythons is not None:
            if py3_none_platforms(package_info["releases"][v]):
                pythons = recorded_platform_targets(pythons, entries)
            lines.extend(target_files_lines(pythons))
    yaml_file.write_text("\n".join(lines) + "\n")
    return added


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
        if py3_none_platforms(package_info["releases"][public]):
            new_files = py3_none_files(existing_files, recorded_platform_targets(pythons, entries))
        else:
            new_files = [by_target.get(target, {"python": target}) for target in pythons]
        if existing_files == new_files:
            continue
        block["files"] = new_files
        replacement = yaml.safe_dump([block], sort_keys=False, allow_unicode=True).splitlines()
        lines[start:end] = replacement
        changed.append(raw)
    if changed:
        yaml_file.write_text("\n".join(lines) + "\n")
    return changed[::-1]


def get_yanked_versions(package_info: Dict, package_data: Dict) -> List[str]:
    """
    Released versions of the YAML whose PyPI release is fully yanked and that
    are not yet marked `yanked: true` locally.
    """
    releases = package_info.get("releases") or {}
    yanked = []
    for entry in package_data.get("versions") or []:
        if not any("filename" in item for item in entry.get("files") or []):
            continue
        raw = str(entry["version"])
        files = releases.get(raw) or []
        if not files or not all(f.get("yanked") for f in files):
            continue
        if "yanked" in entry:
            continue
        yanked.append(raw)
    return yanked


def mark_yanked(yaml_file: Path, yanked: List[str]) -> List[str]:
    """
    Add `yanked: true` right after `tag:` of each given version, preserving
    the rest of the file byte-for-byte, and return the versions that were
    marked. The Simple API renders it as PEP 592's data-yanked.
    """
    lines = yaml_file.read_text().splitlines()
    marked = []
    # Bottom-up so earlier block ranges stay valid after inserts.
    for start, end in reversed(list(version_blocks(lines))):
        raw = str(yaml.safe_load("\n".join(lines[start:end]))[0].get("version"))
        if raw not in yanked:
            continue
        if any(line.startswith("  yanked:") for line in lines[start:end]):
            continue
        tag = next((i for i in range(start, end) if lines[i].startswith("  tag:")), None)
        if tag is None:
            continue
        lines.insert(tag + 1, "  yanked: true")
        marked.append(raw)
    if marked:
        yaml_file.write_text("\n".join(lines) + "\n")
    return marked[::-1]


def undeclarable(package_info: Dict, target: str) -> Optional[str]:
    """Why RISE cannot declare the release `target` of a package, or None when it can."""
    files = (package_info.get("releases") or {}).get(target)
    if not files:
        return f"PyPI has no release {target}"
    if all(f.get("yanked") for f in files):
        return f"{target} is yanked on PyPI"
    if has_any_riscv64_wheel(package_info, target):
        return f"{target} has riscv64 wheels on PyPI"
    if is_pure_python_wheel(package_info, target):
        return f"{target} is pure Python on PyPI"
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
    upgrades: bool = True,
) -> Dict[str, any]:
    """
    Check a single package against PyPI and optionally apply the outcome to
    the working tree.

    With `since`, every stable release uploaded since that date and missing
    from the YAML counts as an upgrade, not just the ones newer than the
    registry. With `declare`, the upgrade, deprecation or yanked marking is
    written to docs/packages/<pkg>.yaml for
    the caller to commit. Versions yanked upstream are reported in the
    result's `yanked` alongside the upgrade/deprecation status. Without
    `upgrades`, a new version is reported and never declared.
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

    yanked = get_yanked_versions(pypi_info, package_data)
    if yanked:
        print(f"[!] {package} {', '.join(f'v{v}' for v in yanked)} yanked on PyPI")
        if declare:
            marked = mark_yanked(package_yaml(package), yanked)
            print(f"    [+] marked {', '.join(f'v{v}' for v in marked)} yanked in {package_yaml(package).relative_to(ROOT_DIR)}")

    result = check_upgrade(package, package_data, pypi_info, registry_version, since, declare, base_file, upgrades)
    result["yanked"] = yanked
    return result


def check_upgrade(
    package: str,
    package_data: Dict,
    pypi_info: Dict,
    registry_version: str,
    since: Optional[datetime],
    declare: bool,
    base_file: Optional[Path] = None,
    upgrades: bool = True,
) -> Dict[str, any]:
    """
    Classify the package as up to date, deprecatable or upgradable, and act on it.

    Without `upgrades`, a package with a new version to declare gets the
    status `upgrade_off` and nothing is written for it. It is not deprecated
    either: the versions before the first one upstream ships for riscv64 are
    still to build.
    """
    pypi_version = get_pypi_latest_version(pypi_info)
    pypi_package_url = get_pypi_package_url(pypi_info)

    up_to_date = {
        "status": "up_to_date",
        "package": package,
        "registry_version": registry_version,
        "pypi_version": pypi_version,
    }
    behind = compare_versions(registry_version, pypi_version) < 0

    if not behind and since is None:
        print(f"[+] {package} v{pypi_version} is up to date")
        return up_to_date

    declared = declared_versions(package_data)
    if since is not None:
        candidates = get_versions_since(pypi_info, declared, since)
    else:
        candidates = [v for v in get_new_versions(pypi_info, registry_version) or [pypi_version] if v not in declared]

    # We provide wheels up to the point where upstream does: a version that
    # already has a riscv64 wheel for any target Python, or that went pure
    # Python, is never built here, but every gap before it is.
    upstream = [v for v in candidates if has_any_riscv64_wheel(pypi_info, v) or is_pure_python_wheel(pypi_info, v)]
    new_versions = [v for v in candidates if v not in upstream]
    if upstream:
        print(f"    [=] {package}: skipping {', '.join(f'v{v}' for v in upstream)}, "
              "already riscv64 (full or partial) or pure Python upstream")

    if new_versions and not upgrades:
        print(f"[^] {package} can be upgraded: v{registry_version} -> {', '.join(f'v{v}' for v in new_versions)} "
              "(not declared, upgrades are off)")
        return {
            "status": "upgrade_off",
            "package": package,
            "registry_version": registry_version,
            "pypi_version": pypi_version,
            "new_versions": new_versions,
        }

    if new_versions:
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

    # Only retire the package once every declared version has been built, so
    # the registry really does reach up to upstream's first riscv64 release.
    pending = [
        str(e["version"])
        for e in package_data.get("versions") or []
        if "tag" not in e or any("filename" not in item for item in e.get("files") or [])
    ]
    if pending:
        print(f"[+] {package}: {', '.join(f'v{v}' for v in pending)} already declared, waiting for the build")
        return up_to_date

    if behind and has_any_riscv64_wheel(pypi_info, pypi_version):
        wheels_by_version = matching_riscv64_wheels(pypi_info, pypi_version)
        print(f"[-] {package} v{pypi_version} has riscv64 wheels on PyPI. Can be deprecated.")
        wheel_lines = [f"- {pv}: {fn}" for pv, files in wheels_by_version.items() for fn in files]
        for line in wheel_lines:
            print(f"        {line}")
        reason = (
            f"{package} v{pypi_version} has riscv64 wheels on PyPI: "
            f"{pypi_package_url}\n\n" + "\n".join(wheel_lines)
        )
        return deprecation_result(package, registry_version, pypi_version, reason, declare)

    if behind and is_pure_python_wheel(pypi_info, pypi_version):
        print(f"[-] {package} v{pypi_version} switched to pure Python wheels only. Can be deprecated.")
        reason = f"{package} v{pypi_version} switched to pure Python wheels only: {pypi_package_url}"
        return deprecation_result(package, registry_version, pypi_version, reason, declare)

    if since is not None:
        print(f"[+] {package}: every release since {since:%Y-%m-%d} is declared or shipped upstream")
    else:
        print(f"[+] {package} v{pypi_version} is up to date")
    return up_to_date


def deprecation_result(package: str, registry_version: str, pypi_version: str, reason: str, declare: bool) -> Dict[str, any]:
    upstream_issue = find_upstream_issue(package)
    if declare and deprecate_package(package):
        print(f"    [+] deprecated {package} in {package_yaml(package).relative_to(ROOT_DIR)}")
    return {
        "status": "can_deprecate",
        "package": package,
        "registry_version": registry_version,
        "pypi_version": pypi_version,
        "reason": reason,
        "upstream_issue": upstream_issue,
    }


def print_summary(results: List[Dict[str, any]]):
    """Print a formatted summary of all results."""
    up_to_date, can_deprecate, need_upgrade, upgrade_off, errors = [], [], [], [], []

    for result in results:
        {
            "up_to_date": up_to_date,
            "can_deprecate": can_deprecate,
            "need_upgrade": need_upgrade,
            "upgrade_off": upgrade_off,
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

    print(f"\n[-] CAN BE DEPRECATED ({len(can_deprecate)} packages):")
    if can_deprecate:
        max_name_len = max(len(r["package"]) for r in can_deprecate)
        max_reg_version_len = max(len(f"v{r['registry_version']}") for r in can_deprecate)
        for result in sorted(can_deprecate, key=lambda x: x["package"]):
            reg_version = f"v{result['registry_version']}"
            pypi_version = f"v{result['pypi_version']}"
            print(f"    {result['package']:<{max_name_len}} {reg_version:>{max_reg_version_len}} -> {pypi_version} ({result['reason']})")
    else:
        print("    (none)")

    print(f"\n[^] NEED UPGRADE ({len(need_upgrade)} packages):")
    if need_upgrade:
        max_name_len = max(len(r["package"]) for r in need_upgrade)
        max_reg_version_len = max(len(f"v{r['registry_version']}") for r in need_upgrade)
        for result in sorted(need_upgrade, key=lambda x: x["package"]):
            reg_version = f"v{result['registry_version']}"
            pypi_version = f"v{result['pypi_version']}"
            print(f"    {result['package']:<{max_name_len}} {reg_version:>{max_reg_version_len}} -> {pypi_version}")
    else:
        print("    (none)")

    if upgrade_off:
        print(f"\n[^] UPGRADES NOT DECLARED, UPGRADES ARE OFF ({len(upgrade_off)} packages):")
        max_name_len = max(len(r["package"]) for r in upgrade_off)
        for result in sorted(upgrade_off, key=lambda x: x["package"]):
            versions = ", ".join(f"v{v}" for v in result["new_versions"])
            print(f"    {result['package']:<{max_name_len}} v{result['registry_version']} -> {versions}")

    yanked = [r for r in results if r.get("yanked")]
    if yanked:
        print(f"\n[!] YANKED UPSTREAM ({len(yanked)} packages):")
        max_name_len = max(len(r["package"]) for r in yanked)
        for result in sorted(yanked, key=lambda x: x["package"]):
            print(f"    {result['package']:<{max_name_len}} {', '.join(f'v{v}' for v in result['yanked'])}")

    if errors:
        print(f"\n[X] ERRORS ({len(errors)} packages):")
        max_name_len = max(len(r["package"]) for r in errors)
        for result in sorted(errors, key=lambda x: x["package"]):
            print(f"    {result['package']:<{max_name_len}} {result['error']}")

    print("\n" + "=" * 80)


def write_report(results: List[Dict[str, any]], path: Path):
    """Markdown summary of the whole run, used as the nightly job summary."""
    upgrades = sorted((r for r in results if r["status"] == "need_upgrade"), key=lambda r: r["package"])
    off = sorted((r for r in results if r["status"] == "upgrade_off"), key=lambda r: r["package"])
    deprecations = sorted((r for r in results if r["status"] == "can_deprecate"), key=lambda r: r["package"])
    yanked = sorted((r for r in results if r.get("yanked")), key=lambda r: r["package"])
    errors = sorted((r for r in results if r["status"] == "error"), key=lambda r: r["package"])

    lines = [
        "Automatically generated by the nightly `check_versions.py` run. Each package below gets "
        "its own PR, whose `build-<pkg>.yml` run builds it; merging publishes the wheels.",
        "",
    ]
    if upgrades:
        lines += [f"## Upgrades ({len(upgrades)})", ""]
        lines += [f"- **{r['package']}** v{r['registry_version']} -> "
                  + ", ".join(f"v{v}" for v in r["new_versions"]) for r in upgrades]
        lines.append("")
    if deprecations:
        lines += [f"## Deprecations ({len(deprecations)})", "",
                  "Upstream now ships riscv64 wheels; our build is retired.", ""]
        for r in deprecations:
            lines += [f"### {r['package']}", "", r["reason"], ""]
            if r.get("upstream_issue"):
                lines += [f"Fixes #{r['upstream_issue']}", ""]
    if yanked:
        lines += [f"## Yanked upstream ({len(yanked)})", ""]
        lines += [f"- **{r['package']}** " + ", ".join(f"v{v}" for v in r["yanked"]) for r in yanked]
        lines.append("")
    if off:
        lines += [f"## Upgrades not declared ({len(off)})", "",
                  "Upgrades are off: these versions get no pull request.", ""]
        lines += [f"- **{r['package']}** v{r['registry_version']} -> "
                  + ", ".join(f"v{v}" for v in r["new_versions"]) for r in off]
        lines.append("")
    if errors:
        lines += [f"## Errors ({len(errors)})", ""]
        lines += [f"- **{r['package']}**: {r['error']}" for r in errors]
        lines.append("")
    path.write_text("\n".join(lines))


def package_title(result: Dict[str, any]) -> str:
    """Commit subject and PR title for one package's nightly change."""
    package = result["package"]
    if result["status"] == "need_upgrade":
        versions = result["new_versions"]
        return f"{package}: Add version{'s' if len(versions) > 1 else ''} {', '.join(versions)}"
    if result["status"] == "can_deprecate":
        return f"{package}: deprecate our wheel"
    return f"{package}: mark {', '.join(f'v{v}' for v in result['yanked'])} yanked upstream"


def package_report(result: Dict[str, any]) -> str:
    """PR body for one package's nightly change."""
    package = result["package"]
    slug = normalize_name(package)
    lines = ["Automatically generated by the nightly `check_versions.py` run.", ""]

    if result["status"] == "need_upgrade":
        lines += [
            f"**{package}** v{result['registry_version']} -> "
            + ", ".join(f"v{v}" for v in result["new_versions"]),
            "",
            f"Every `- version:` entry added to `docs/packages/{slug}.yaml` is built by this PR's own "
            f"`build-{slug}.yml` run; merging publishes the wheels.",
            "",
        ]
    elif result["status"] == "can_deprecate":
        lines += ["Upstream now ships riscv64 wheels; our build is retired.", "", result["reason"], ""]
        if result.get("upstream_issue"):
            lines += [f"Fixes #{result['upstream_issue']}", ""]

    if result.get("yanked"):
        lines += [
            "## Yanked upstream",
            "",
            ", ".join(f"v{v}" for v in result["yanked"])
            + f" are yanked on PyPI and marked `yanked: true` in `docs/packages/{slug}.yaml`.",
            "",
        ]
    return "\n".join(lines)


def write_reports(results: List[Dict[str, any]], directory: Path) -> List[Dict[str, str]]:
    """
    One Markdown body per package the nightly changes, plus a `packages.json`
    manifest of them, so the workflow can open one PR per package instead of a
    single batch PR.
    """
    directory.mkdir(parents=True, exist_ok=True)
    manifest = []
    for result in sorted(results, key=lambda r: r["package"]):
        if result["status"] not in ("need_upgrade", "can_deprecate") and not result.get("yanked"):
            continue
        slug = normalize_name(result["package"])
        (directory / f"{slug}.md").write_text(package_report(result))
        manifest.append({
            "package": result["package"],
            "slug": slug,
            "status": result["status"],
            "title": package_title(result),
            "body": f"{slug}.md",
        })
    (directory / "packages.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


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
    # Missing 3.14t, but 3.12/3.13/3.14 are covered -> deprecatable even though
    # the matrix isn't complete.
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
    # a package that never recorded musllinux does not start to.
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
        assert [v["files"] for v in updated] == [published] + [target_files(["3.11:manylinux"])] * 2
        assert fill_python_versions(package_file, musl_info) == []
    # A package with no targets yet, or with a musllinux one, gets both.
    with tempfile.TemporaryDirectory() as tmp:
        package_file = Path(tmp) / "pkg.yaml"
        for existing in ([], [{"python": "3.11:musllinux"}]):
            package_file.write_text(yaml.safe_dump(
                {"versions": [{"version": "1.0", "files": existing}]}, sort_keys=False))
            declare_versions(package_file, ["3.0"], musl_info)
            updated = yaml.safe_load(package_file.read_text())["versions"]
            assert updated[1]["files"] == target_files(["3.11:manylinux", "3.11:musllinux"])

    # Per-package PR titles, one PR per package.
    upgrade = {"status": "need_upgrade", "package": "PyYAML", "registry_version": "6.0",
               "new_versions": ["6.0.1", "6.0.2"], "yanked": []}
    assert package_title(upgrade) == "PyYAML: Add versions 6.0.1, 6.0.2"
    assert package_title({**upgrade, "new_versions": ["6.0.1"]}) == "PyYAML: Add version 6.0.1"
    assert package_title({"status": "can_deprecate", "package": "citiespy"}) == "citiespy: deprecate our wheel"
    # With upgrades off, a new version gets no report of its own, and a yanked one still does.
    off = {"status": "upgrade_off", "package": "PyYAML", "registry_version": "6.0",
           "pypi_version": "6.1", "new_versions": ["6.1"]}
    with tempfile.TemporaryDirectory() as tmp:
        assert write_reports([off], Path(tmp)) == []
        manifest = write_reports([dict(off, yanked=["5.9"])], Path(tmp))
        assert [(m["status"], m["title"]) for m in manifest] == \
            [("upgrade_off", "PyYAML: mark v5.9 yanked upstream")]
        assert "6.1" not in (Path(tmp) / "pyyaml.md").read_text()
        write_report([off], Path(tmp) / "report.md")
        assert "## Upgrades not declared (1)" in (Path(tmp) / "report.md").read_text()
    assert package_title({"status": "up_to_date", "package": "arch", "yanked": ["1.0"]}) == \
        "arch: mark v1.0 yanked upstream"
    # The body names the package YAML by its normalized name, not PyPI's spelling.
    assert "docs/packages/pyyaml.yaml" in package_report(upgrade)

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
        "1.0 has riscv64 wheels on PyPI"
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
                        help="Apply the outcome to the working tree: declare new versions and mark yanked ones in "
                             "docs/packages/<pkg>.yaml, and deprecate packages in the YAML")
    parser.add_argument("--no-upgrades", action="store_true",
                        help="Report a new version without declaring it, and without a per-package report for it. "
                             "Deprecations and yanked versions are handled as usual")
    parser.add_argument("--version", metavar="VERSION",
                        help="With --declare and one package: declare exactly this version, which need not be "
                             "the newest, and do nothing else")
    parser.add_argument("--base-file", type=Path, metavar="FILE",
                        help="Base branch copy of the package YAML (as for pending_versions.py): with --declare, "
                             "only versions it does not declare get the previous version's patches")
    parser.add_argument("--python-targets", action="store_true",
                        help="Add or update each version's target entries under files "
                             "from the wheels upstream builds")
    parser.add_argument("--report", type=Path, metavar="FILE", help="Write a Markdown summary of the whole run")
    parser.add_argument("--report-dir", type=Path, metavar="DIR",
                        help="Write one Markdown PR body per changed package, plus a packages.json manifest, "
                             "so the caller can open one PR per package")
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
                                         base_file=args.base_file, upgrades=not args.no_upgrades))
        except KeyboardInterrupt:
            print("\n[!] Interrupted by user")
            sys.exit(1)
        except Exception as e:
            print(f"[X] Error checking {package}: {e}")
            results.append({"status": "error", "package": package, "error": str(e)})

    if args.summary or len(packages) > 5:
        print_summary(results)

    if args.report:
        write_report(results, args.report)

    if args.report_dir:
        manifest = write_reports(results, args.report_dir)
        print(f"\nWrote {len(manifest)} per-package report(s) to {args.report_dir}")

    if any(r["status"] == "error" for r in results):
        sys.exit(1)


if __name__ == "__main__":
    main()
