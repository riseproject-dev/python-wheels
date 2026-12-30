# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Tests of pipeline/worker.py: the state file that the final step of a worker run records."""

import pytest

from pipeline import state, worker


@pytest.fixture
def recorded(monkeypatch):
    """Run the final step of a triage on a state file, and return what it writes."""
    written = {}

    def run(entry):
        monkeypatch.setattr(worker, "superseded", lambda pkg, version: None)
        # The step checks main out: it must not touch the checkout of the tests.
        monkeypatch.setattr(worker, "git", lambda *args: "")
        monkeypatch.setattr(state, "read", lambda pkg, version=None: dict(entry))
        monkeypatch.setattr(
            state, "write", lambda pkg, entry, version=None: written.update(entry)
        )
        monkeypatch.setattr(state, "push", lambda *args: None)
        worker.record("pkg", None, "https://example.org/run", False, False, triage=True)
        return written

    return run


def test_a_block_with_no_entry_needs_the_maintainer(recorded):
    entry = recorded({"status": "blocked-on-dependency", "notes": "A binary is missing.\n"})
    assert entry["status"] == "needs-maintainer"
    assert "no `blocked_on` entry" in entry["notes"]
    assert entry["notes"].startswith("A binary is missing.")


@pytest.mark.parametrize(
    "entry",
    [
        {"status": "blocked-on-dependency", "blocked_on": ["dep==1.0"], "notes": "x\n"},
        {"status": "blocked", "notes": "A binary is missing.\n"},
    ],
)
def test_other_blocks_are_recorded_as_they_are(recorded, entry):
    assert recorded(entry) == entry
