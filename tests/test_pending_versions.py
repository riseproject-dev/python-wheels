# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Tests of ci_scripts/pending_versions.py."""

from pending_versions import python_matrix


def test_python_matrix():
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
        {"version": "4.0", "files": [{"python": "3.9:manylinux"}]},
    ]
    # The repository floor clamps old ABI3 promises to cp311-abi3, which the
    # oldest build interpreter makes.
    assert python_matrix("pkg", entries, ["1.0"]) == ([
        {
            "version": "1.0", "python": "cp314t", "python-version": "3.14t",
            "wheel-tag": "cp314t", "target": "3.14t:musllinux", "platform": "musllinux",
        },
        {
            "version": "1.0", "python": "cp311", "python-version": "3.11",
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
    # A version whose only target is below the floor has no row.
    matrix, warnings = python_matrix("pkg", entries, ["4.0"])
    assert matrix == [] and len(warnings) == 1, warnings
    # Old ABI3 floors clamp to 3.11. Each floor that selects another build
    # interpreter keeps its own row.
    assert python_matrix("pkg", entries, ["3.0"]) == ([
        {
            "version": "3.0", "python": "cp311", "python-version": "3.11",
            "wheel-tag": "cp311-abi3", "abi3-floor": "3.11",
            "target": "3.11-abi3:manylinux", "platform": "manylinux",
        },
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
