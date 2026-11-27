"""Shared test setup: every test gets its own empty workspace, so tests never touch workspace/."""
from __future__ import annotations

import pytest

from claim_reviewer import config


@pytest.fixture(autouse=True)
def workspace(tmp_path, monkeypatch):
    ws = tmp_path / "workspace"
    original = config.WORKSPACE
    config.set_workspace(ws)
    monkeypatch.setenv("CLAIMS_WORKSPACE", str(ws))   # for subprocesses (the stdio server)
    yield ws
    config.set_workspace(original)


def make_claim(**overrides):
    """A valid claim; override any field to build a test case."""
    claim = {
        "employee": "Daniel Okafor",
        "submitted_at": "2026-03-02T09:10:00Z",
        "expense_date": "2026-02-26",
        "category": "meals",
        "vendor": "Bistro 44",
        "amount": 198.00,
        "currency": "USD",
        "receipt": "attached",
        "pre_approval": None,
        "description": "Lunch with Jim Rowe and Lena Park from Acme Corp about their renewal.",
    }
    claim.update(overrides)
    return claim
