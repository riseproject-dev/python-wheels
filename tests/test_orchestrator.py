# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Tests of pipeline/orchestrator.py: when a `blocked_on` entry is available."""

import json

import pytest

from pipeline import orchestrator

MANY = "manylinux_2_39_riscv64"
MUSL = "musllinux_1_2_riscv64"


@pytest.mark.parametrize(
    ("filename", "python", "platform", "expected"),
    [
        (f"dep-1.0-cp312-cp312-{MANY}.whl", "cp312", "manylinux", True),
        (f"dep-1.0-cp312-cp312-manylinux_2_31_riscv64.{MANY}.whl", "cp312", "manylinux", True),
        (f"dep-1.0-cp312-cp312-{MANY}.whl", "cp312", "musllinux", False),
        (f"dep-1.0-cp312-cp312-{MANY}.whl", "cp313", "manylinux", False),
        (f"dep-1.0-cp314-cp314-{MANY}.whl", "cp314t", "manylinux", False),
        (f"dep-1.0-cp314-cp314t-{MUSL}.whl", "cp314t", "musllinux", True),
        (f"dep-1.0-cp314-cp314t-{MUSL}.whl", "cp314", "musllinux", False),
        (f"dep-1.0-cp311-abi3-{MANY}.whl", "cp311", "manylinux", True),
        (f"dep-1.0-cp311-abi3-{MANY}.whl", "cp314", "manylinux", True),
        (f"dep-1.0-cp312-abi3-{MANY}.whl", "cp311", "manylinux", False),
        (f"dep-1.0-cp311-abi3-{MANY}.whl", "cp314t", "manylinux", False),
        (f"dep-1.0-0-py3-none-{MUSL}.whl", "cp314t", "musllinux", True),
        (f"dep-1.0-0-py3-none-{MUSL}.whl", "cp312", "manylinux", False),
        ("dep-1.0-0-py3-none-manylinux_2_28_x86_64.whl", "cp312", "manylinux", False),
        ("dep-1.0-py3-none-any.whl", "cp314t", "musllinux", True),
        ("dep-1.0-py2.py3-none-any.whl", "cp311", "manylinux", True),
        ("dep-1.0-cp312-cp312-manylinux_2_28_x86_64.whl", "cp312", "manylinux", False),
        ("not a wheel", "cp312", "manylinux", False),
    ],
)
def test_installs(filename, python, platform, expected):
    assert orchestrator.installs(filename, python, platform) is expected


@pytest.fixture
def registries(monkeypatch):
    """Serve the files of `dep` from PyPI and from the RISE registry."""
    served = {"pypi": [], "rise": []}

    def fetch(url):
        if url.startswith("https://pypi.org/"):
            return json.dumps({"urls": [{"filename": name} for name in served["pypi"]]})
        return "".join(f'<a href="x">{name}</a>' for name in served["rise"])

    monkeypatch.setattr(orchestrator, "fetch", fetch)
    return served


BOTH = {("cp312", "manylinux"), ("cp312", "musllinux")}


def test_one_wheel_is_enough_when_no_interpreter_is_known(registries):
    registries["pypi"] = [f"dep-1.0-cp312-cp312-{MANY}.whl"]
    assert orchestrator.available("dep==1.0", {})
    assert not orchestrator.available("dep==2.0", {})


def test_every_interpreter_needs_a_wheel(registries):
    registries["pypi"] = [f"dep-1.0-cp312-cp312-{MANY}.whl"]
    assert orchestrator.available("dep==1.0", {}, {("cp312", "manylinux")})
    assert not orchestrator.available("dep==1.0", {}, BOTH)
    # The missing one can come from the other registry.
    registries["rise"] = [f"dep-1.0-cp312-cp312-{MUSL}.whl"]
    assert orchestrator.available("dep==1.0", {}, BOTH)
    # The wheel of another version does not count.
    assert not orchestrator.available("dep==1.1", {}, BOTH)


def test_a_pure_wheel_needs_no_port(registries):
    registries["pypi"] = ["dep-1.0-py3-none-any.whl"]
    assert orchestrator.available("dep==1.0", {})
    assert orchestrator.available("dep==1.0", {}, BOTH)
    # A `py3-none` wheel of a platform has to be built for riscv64.
    registries["pypi"] = ["dep-1.0-0-py3-none-manylinux_2_28_x86_64.whl"]
    assert not orchestrator.available("dep==1.0", {})
    assert not orchestrator.available("dep==1.0", {}, BOTH)
    registries["rise"] = [f"dep-1.0-0-py3-none-{MANY}.whl"]
    assert orchestrator.available("dep==1.0", {})
    assert not orchestrator.available("dep==1.0", {}, BOTH)
    registries["rise"] += [f"dep-1.0-0-py3-none-{MUSL}.whl"]
    assert orchestrator.available("dep==1.0", {}, BOTH)


def test_a_name_alone_takes_any_release_of_the_registry(registries):
    registries["rise"] = [
        f"dep-1.0-cp312-cp312-{MANY}.whl",
        f"dep-1.1-cp312-cp312-{MUSL}.whl",
    ]
    assert orchestrator.available("dep", {}, BOTH)
    assert not orchestrator.available("dep", {}, BOTH | {("cp314t", "musllinux")})


def test_a_declared_version(registries):
    registries["rise"] = [f"dep-1.0-cp312-cp312-{MANY}.whl"]
    # Pending: never available, whatever is published.
    assert not orchestrator.available("dep==1.0", {"dep": {"1.0": True}})
    assert not orchestrator.available(
        "dep==1.0", {"dep": {"1.0": True}}, {("cp312", "manylinux")}
    )
    # Published: available to a build whose interpreters are not known, and
    # to one whose interpreters all have a wheel.
    declared = {"dep": {"1.0": False}}
    assert orchestrator.available("dep==1.0", declared)
    assert orchestrator.available("dep==1.0", declared, {("cp312", "manylinux")})
    assert not orchestrator.available("dep==1.0", declared, BOTH)


def test_wanted_versions(registries):
    """A version that lacks an interpreter of what waits is to declare."""
    registries["pypi"] = [f"dep-2.0-cp312-cp312-{MANY}.whl"]
    declared = {"dep": {"1.0": False}}
    blocked = {"status": "blocked-on-dependency", "blocked_on": ["dep==2.0"]}

    def wanted(needs):
        return orchestrator.wanted_versions([("pkg", blocked, needs)], declared)

    assert wanted(frozenset()) == {}
    assert wanted({("cp312", "manylinux")}) == {}
    assert wanted(BOTH) == {("dep", "2.0"): ["pkg"]}
    # Main declares the version: a tick does not declare it again.
    declared["dep"]["2.0"] = False
    assert wanted(BOTH) == {}


def test_interpreters(tmp_path, monkeypatch):
    (tmp_path / "pkg.yaml").write_text(
        "versions:\n"
        "- version: '1.0'\n"
        "  files:\n"
        "  - python: 3.9-abi3:manylinux\n"
        "  - python: 3.12:musllinux\n"
        "  - python: 3.14t:musllinux\n"
        "  - python: 3.10:manylinux\n"
    )
    monkeypatch.setattr(orchestrator.pending_versions, "DOCS_DIR", tmp_path)
    orchestrator.matrix.cache_clear()
    try:
        assert orchestrator.interpreters("pkg", "1.0") == {
            ("cp311", "manylinux"),
            ("cp312", "musllinux"),
            ("cp314t", "musllinux"),
        }
        assert orchestrator.interpreters("pkg", "2.0") == frozenset()
        assert orchestrator.interpreters("pkg", None) == frozenset()
        assert orchestrator.interpreters("other", "1.0") == frozenset()
        assert orchestrator.version_jobs("pkg") == {"1.0": 3}
    finally:
        orchestrator.matrix.cache_clear()


def test_interpreters_of_a_version_to_declare(tmp_path, monkeypatch):
    """A version that main does not declare has the rows of its declaration."""
    (tmp_path / "docs" / "packages").mkdir(parents=True)
    (tmp_path / "docs" / "packages" / "pkg.yaml").write_text("versions: []\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(orchestrator.pending_versions, "DOCS_DIR", tmp_path)
    monkeypatch.setattr(
        orchestrator.upstream, "pypi", lambda name: {"releases": {"2.0": []}}
    )
    declared = (
        "versions:\n- version: '2.0'\n  files:\n"
        "  - python: 3.11:manylinux\n  - python: 3.11:musllinux\n"
    )
    monkeypatch.setattr(
        orchestrator.upstream.check_versions,
        "declare_in_text",
        lambda text, versions, info: (declared, versions),
    )
    orchestrator.matrix.cache_clear()
    orchestrator.declarable.cache_clear()
    try:
        assert orchestrator.interpreters("pkg", "2.0") == {
            ("cp311", "manylinux"),
            ("cp311", "musllinux"),
        }
        # PyPI does not know the version, or main has no file for the package.
        assert orchestrator.interpreters("pkg", "3.0") == frozenset()
        assert orchestrator.interpreters("other", "2.0") == frozenset()
    finally:
        orchestrator.matrix.cache_clear()
        orchestrator.declarable.cache_clear()


def blocked(*items):
    return {"status": "blocked-on-dependency", "blocked_on": list(items)}


def test_awaited_versions():
    entries = [
        ("port", blocked("dep==2.0", "dep==1.0", "other==1.0", "free"), frozenset()),
        ("pkg 3.0", blocked("dep==1.0", "held==1.0", "filed==1.0"), frozenset()),
        ("moving", {"status": "porting", "blocked_on": ["quiet==1.0"]}, frozenset()),
    ]
    pending = {
        # The jobs of each pending version: none when no build can finish it.
        "dep": {"2.0": 4, "1.0": 4},
        "other": {"1.0": 0},
        "held": {"1.0": 2},
        "filed": {"1.0": 2, "0.9": 2},
        "quiet": {"1.0": 2},
        "free": {"1.0": 2},
    }
    taken = {"held", ("filed", "1.0")}
    # Every version that is named, whatever else its package has in flight.
    # Nothing for a version that is published or not declared, for a name
    # alone, for a package that is held, for a version that has a file, or
    # for a file that is not blocked.
    assert orchestrator.awaited_versions(entries, pending, taken) == {
        ("dep", "2.0"): ["port"],
        ("dep", "1.0"): ["pkg 3.0", "port"],
    }
    # The file of another version of the package does not hold a version back.
    assert orchestrator.awaited_versions(entries, pending, taken | {("dep", "2.0")}) == {
        ("dep", "1.0"): ["pkg 3.0", "port"]
    }


def test_awaited_packages(registries, monkeypatch):
    monkeypatch.setattr(orchestrator, "is_port", lambda name: name != "built")
    entries = [
        ("port", blocked("New_Dep==1.0", "known", "tracked", "built"), frozenset()),
        ("moving", {"status": "porting", "blocked_on": ["quiet"]}, frozenset()),
    ]
    declared = {"tracked": {"1.0": True}}
    # The name is normalized. A package that has a state file, that main
    # builds or declares, or that a file that is not blocked names, is left out.
    assert orchestrator.awaited_packages(entries, declared, {"known"}) == {
        "new-dep": [("New_Dep==1.0", "port")]
    }
    # So is one that is available.
    registries["pypi"] = ["shipped-1.0-py3-none-any.whl"]
    entries = [("port", blocked("shipped==1.0"), frozenset())]
    assert orchestrator.awaited_packages(entries, declared, set()) == {}
