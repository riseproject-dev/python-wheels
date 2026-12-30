# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Tests of ci_scripts/check_versions.py."""

import tempfile
from pathlib import Path

import yaml

import check_versions

from check_versions import (
    carry_over_patches,
    declare_in_text,
    declare_versions,
    drop_shipped_targets,
    fill_python_versions,
    has_any_riscv64_wheel,
    python_allowed,
    shipped_for_riscv64,
    target_files,
    undeclarable,
    upstream_python_versions,
    versions_to_declare,
)

# manylinux and musllinux wheels for x86_64, for two interpreters.
CPYTHON = ("cp312-cp312", "cp313-cp313",
           "cp312-cp312-musllinux_1_2_x86_64", "cp313-cp313-musllinux_1_2_x86_64")
PY3_NONE = ("py3-none-manylinux_2_28_x86_64", "py3-none-musllinux_1_2_x86_64")
MUSL = "py3-none-musllinux_1_2_x86_64"
EVERY = [f"3.{minor}:manylinux" for minor in range(12, 16)]


def files(requires_python, *wheels):
    """The files of release 1.0: the wheels, for x86_64 unless they name a platform, and the sdist."""
    return [{
        "filename": (
            f"pkg-1.0-{wheel}.whl" if "linux_" in wheel or wheel.endswith("-any")
            else f"pkg-1.0-{wheel}-manylinux_2_28_x86_64.whl"
        ),
        "requires_python": requires_python,
    } for wheel in wheels] + [{"filename": "pkg-1.0.tar.gz", "requires_python": requires_python}]


def pythons(*args):
    """The targets to build of a release with these files."""
    return upstream_python_versions({"releases": {"1.0": files(*args)}}, "1.0")


def release_info(*wheels):
    """What PyPI answers for a package whose latest release, 1.0, has these wheels."""
    return {"info": {"version": "1.0"}, "releases": {"0.9": [], "1.0": files(None, *wheels)}}


MUSL_INFO = {"releases": {v: files(None, "py3-none", MUSL) for v in ("1.0", "2.0", "3.0")}}


def test_has_any_riscv64_wheel():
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


def test_upstream_python_versions():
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


def test_targets_that_upstream_ships_for_riscv64():
    # A target that upstream ships for riscv64 is left out, one by one.
    # manylinux and musllinux for x86_64 and only manylinux for riscv64: the
    # musllinux targets are still to build.
    assert pythons(None, *CPYTHON) == [
        "3.12:manylinux", "3.12:musllinux", "3.13:manylinux", "3.13:musllinux"
    ]
    assert pythons(None, *CPYTHON, "cp312-cp312-manylinux_2_39_riscv64",
                   "cp313-cp313-manylinux_2_38_riscv64.manylinux_2_39_riscv64") == [
        "3.12:musllinux", "3.13:musllinux"
    ]
    # An interpreter that the riscv64 wheels of upstream do not cover is still to build.
    assert pythons(None, *CPYTHON, "cp313-cp313-manylinux_2_39_riscv64",
                   "cp313-cp313-musllinux_1_2_riscv64") == ["3.12:manylinux", "3.12:musllinux"]
    assert pythons(None, "cp314-cp314", "cp314-cp314t", "cp314-cp314-manylinux_2_39_riscv64") == [
        "3.14t:manylinux"
    ]
    # Everything shipped for riscv64 leaves nothing to build.
    assert pythons(None, *CPYTHON, "cp312-cp312-manylinux_2_39_riscv64", "cp313-cp313-manylinux_2_39_riscv64",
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


def test_versions_to_declare():
    # A version is left to upstream only once nothing is left to build.
    assert versions_to_declare(release_info(*CPYTHON, "cp312-cp312-manylinux_2_39_riscv64"), "0.9", {"0.9"}) == (["1.0"], [], [])
    assert versions_to_declare(release_info(
        "cp312-cp312", "cp312-cp312-manylinux_2_39_riscv64"), "0.9", {"0.9"}) == ([], ["1.0"], [])
    assert versions_to_declare(release_info("py3-none-any"), "0.9", {"0.9"}) == ([], ["1.0"], [])
    # A version with no target at or above the floor is not to build.
    assert versions_to_declare(release_info("cp39-cp39", "cp310-cp310"), "0.9", {"0.9"}) == ([], [], ["1.0"])
    # A py3-none riscv64 wheel ships the version, like any other riscv64 wheel.
    assert versions_to_declare(release_info(
        *PY3_NONE, "py3-none-manylinux_2_39_riscv64", "py3-none-musllinux_1_2_riscv64"), "0.9", {"0.9"}) == ([], ["1.0"], [])
    # manylinux only for riscv64: the musllinux target is to build as long
    # as upstream does not ship it, whatever the package built before.
    partly = release_info(*PY3_NONE, "py3-none-manylinux_2_39_riscv64")
    assert versions_to_declare(partly, "0.9", {"0.9"}) == (["1.0"], [], [])
    assert upstream_python_versions(partly, "1.0") == ["3.11:musllinux"]
    assert upstream_python_versions(release_info(*PY3_NONE), "1.0") == ["3.11:manylinux", "3.11:musllinux"]


def test_musllinux_targets():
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


def test_py3_none_targets():
    # A py3-none wheel is one build: one target per platform built, at the
    # lowest supported Python.
    both = "py3-none-manylinux_2_17_x86_64.musllinux_1_1_x86_64"
    assert pythons(None, "py3-none") == ["3.11:manylinux"]
    assert pythons(">=3.7", "py2.py3-none") == ["3.11:manylinux"]
    assert pythons(">=3.12,<3.14", "py3-none") == ["3.12:manylinux"]
    assert pythons("<3.11", "py3-none") == []
    assert pythons(None, "py3-none", "py3-none-manylinux_2_28_aarch64", MUSL) == [
        "3.11:manylinux", "3.11:musllinux"
    ]
    assert pythons(None, MUSL) == ["3.11:musllinux"]
    assert pythons(None, both) == ["3.11:manylinux"]
    assert pythons(None, "py3-none", "py3-none-any") == ["3.11:manylinux"]
    # CPython wheels next to a py3-none one, sdist-only and pure releases are
    # not py3-none releases.
    assert pythons(None, "cp312-cp312", MUSL) == ["3.12:manylinux"]
    assert pythons(">=3.12") == EVERY
    assert pythons(">=3.12", "py3-none-any") == EVERY
    assert target_files(["3.10-abi3:manylinux", "3.14t:musllinux"]) == [
        {"python": "3.10-abi3:manylinux"},
        {"python": "3.14t:musllinux"},
    ]


def test_fill_python_versions_keeps_published_metadata():
    # Existing target files are refreshed, while published metadata remains untouched.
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


def test_declare_and_drop_targets():
    # A py3-none release, through both writers. Published entries all stay, and
    # the musllinux target that upstream ships for x86_64 gets its slot, also
    # in a package that never recorded musllinux.
    published = [{"python": f"3.{m}:manylinux", "filename": "pkg-1.0-py3-none-manylinux_2_39_riscv64.whl",
                  "sha256": "abc"} for m in (12, 13)]
    with tempfile.TemporaryDirectory() as tmp:
        package_file = Path(tmp) / "pkg.yaml"
        package_file.write_text(yaml.safe_dump({"versions": [
            {"version": "1.0", "files": published + [{"python": "3.14:manylinux"}]},
            {"version": "2.0", "files": target_files(EVERY)},
        ]}, sort_keys=False))
        assert fill_python_versions(package_file, MUSL_INFO) == ["1.0", "2.0"]
        assert declare_versions(package_file, ["3.0"], MUSL_INFO) == ["3.0"]
        updated = yaml.safe_load(package_file.read_text())["versions"]
        assert [v["files"] for v in updated] == [[{"python": "3.11:musllinux"}] + published] + [
            target_files(["3.11:manylinux", "3.11:musllinux"])
        ] * 2
        assert fill_python_versions(package_file, MUSL_INFO) == []

        # A declared version goes where it keeps the versions ordered, and
        # the text that was there stays byte for byte.
        ordered_info = {"releases": {
            v: files(None, "py3-none", MUSL) for v in ("1.5", "1.10", "2.0rc1", "0.9", "4.0")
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


def test_declare_versions_adds_both_platforms():
    # A package with no targets yet, or with a musllinux one, gets both.
    with tempfile.TemporaryDirectory() as tmp:
        package_file = Path(tmp) / "pkg.yaml"
        for existing in ([], [{"python": "3.11:musllinux"}]):
            package_file.write_text(yaml.safe_dump(
                {"versions": [{"version": "1.0", "files": existing}]}, sort_keys=False))
            declare_versions(package_file, ["3.0"], MUSL_INFO)
            updated = yaml.safe_load(package_file.read_text())["versions"]
            assert updated[1]["files"] == target_files(["3.11:manylinux", "3.11:musllinux"])


def test_carry_over_patches():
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


def test_undeclarable():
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


def test_read_packages_covers_a_deprecated_package(tmp_path, monkeypatch):
    versions = "versions:\n- version: '1.0'\n  files:\n  - python: 3.12:manylinux\n"
    (tmp_path / "active.yaml").write_text(versions)
    (tmp_path / "old.yaml").write_text("deprecated:\n" + versions)
    (tmp_path / "empty.yaml").write_text("package-name: empty\n")
    monkeypatch.setattr(check_versions, "DOCS_DIR", tmp_path)
    assert check_versions.read_packages() == ["active", "old"]
