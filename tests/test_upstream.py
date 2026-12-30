# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Tests of pipeline/upstream.py: a `deprecated:` package is followed like any other."""

import pytest

from pipeline import upstream

FILE = "package-name: pkg\nversions:\n- version: '1.0'\n  tag: pkg-v1.0-1\n  files:\n  - python: 3.12:manylinux\n    filename: pkg-1.0-cp312-cp312-manylinux_2_39_riscv64.whl\n    sha256: abc\n"


@pytest.fixture
def package(tmp_path, monkeypatch):
    """A docs/packages/pkg.yaml whose content the test writes, with PyPI stubbed out."""
    (tmp_path / "docs" / "packages").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(upstream, "pypi", lambda name: {})
    monkeypatch.setattr(
        upstream.check_versions, "drop_shipped_targets", lambda text, info: (text, {})
    )
    monkeypatch.setattr(upstream, "yanked", lambda data, info: [])
    monkeypatch.setattr(upstream, "retired", lambda *args: "upstream ships it")
    monkeypatch.setattr(upstream, "open_issue", lambda name: None)
    monkeypatch.setattr(upstream, "to_declare", lambda data, info, parked=(): ["2.0"])
    monkeypatch.setattr(
        upstream, "declaration", lambda name, text, new, info: ("declare", text, new)
    )
    return tmp_path / "docs" / "packages" / "pkg.yaml"


def test_a_package_that_upstream_ships_is_deprecated(package):
    package.write_text(FILE)
    message, text, declares = upstream.change("pkg")
    assert message.startswith("pkg: deprecate our wheel")
    assert text == f"deprecated:\n{FILE}"
    assert declares == []


@pytest.mark.parametrize("field", ["deprecated:\n", "deprecated: null\n"])
def test_a_deprecated_package_gets_its_new_versions(package, field):
    package.write_text(field + FILE)
    # It is not deprecated a second time, and its versions are declared.
    assert upstream.change("pkg") == ("declare", field + FILE, ["2.0"])


def test_a_deprecated_package_with_nothing_new_is_left_alone(package, monkeypatch):
    package.write_text("deprecated:\n" + FILE)
    monkeypatch.setattr(upstream, "to_declare", lambda data, info, parked=(): [])
    assert upstream.change("pkg") is None
