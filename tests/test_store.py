"""R1: a claim becomes one file in the inbox, with a unique id, and survives a restart."""
from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from claim_reviewer import config, store
from tests.conftest import make_claim


def test_saved_claim_is_one_file_in_the_inbox():
    path = store.save_claim(make_claim(submitted_at=None))
    assert path.parent == config.INBOX and path.suffix == ".json"
    saved = json.loads(path.read_text())
    assert saved["id"] == path.stem and saved["status"] == "pending"
    assert saved["submitted_at"].endswith("Z")          # set automatically, in UTC
    assert list(config.INBOX.glob("*.json")) == [path]


def test_new_ids_are_unique_and_well_formed():
    ids = {store.save_claim(make_claim(submitted_at=None)).stem for _ in range(30)}
    assert len(ids) == 30
    assert all(store.valid_claim_id(i) and i.startswith("CLM-") for i in ids)


def test_claim_survives_a_restart(workspace):
    """A brand-new Python process (a 'restart') reads the claim back from disk."""
    claim_id = store.save_claim(make_claim()).stem
    code = ("from claim_reviewer import store; c = store.load_claim(%r); "
            "print(c['employee'], c['amount'], c['status'])" % claim_id)
    env = {**os.environ, "CLAIMS_WORKSPACE": str(workspace)}
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         env=env, cwd=config.ROOT, check=True).stdout.strip()
    assert out == "Daniel Okafor 198.0 pending"


@pytest.mark.parametrize("bad, message", [
    ({"employee": ""}, "employee is required"),
    ({"expense_date": "26/02/2026"}, "expense_date"),
    ({"amount": 0}, "amount must be a number greater than 0"),
    ({"amount": -5}, "amount must be a number greater than 0"),
    ({"amount": "abc"}, "amount must be a number greater than 0"),
    ({"amount": 10.123}, "at most two decimals"),
    ({"currency": "dollars"}, "currency"),
    ({"receipt": "maybe"}, "receipt"),
    ({"description": "   "}, "description is required"),
    ({"expense_date": "2026-03-05"}, "after submitted_at"),
])
def test_bad_input_is_rejected(bad, message):
    with pytest.raises(ValueError, match=message):
        store.save_claim(make_claim(**bad))
    assert list(config.INBOX.glob("*.json")) == []        # nothing half-saved


def test_empty_claim_lists_every_problem():
    with pytest.raises(ValueError) as exc:
        store.validate_claim({})
    for field in ("employee", "vendor", "expense_date", "amount", "currency", "receipt", "description"):
        assert field in str(exc.value)


def test_unknown_employee_and_unsupported_currency_are_still_saved():
    """These are policy questions for the review (needs_info), not intake errors."""
    path = store.save_claim(make_claim(employee="Nobody Known", currency="JPY"))
    assert store.load_claim(path.stem)["currency"] == "JPY"


@pytest.mark.parametrize("bad_id", ["../../etc/passwd", "a/b", "CLM 1", "", "x" * 80, ".hidden", None])
def test_malformed_ids_never_become_paths(bad_id):
    assert not store.valid_claim_id(bad_id)
    assert store.load_claim(bad_id) is None
    if bad_id:                                   # an empty id just means "generate a new one"
        with pytest.raises(ValueError):
            store.save_claim(make_claim(), claim_id=bad_id)


def test_sample_import_keeps_ids_and_is_idempotent():
    first = store.import_claims(config.SAMPLE_CLAIMS)
    assert [o for _, o in first] == ["added"] * 10
    assert store.load_claim("CLM-3009")["submitted_at"] == "2026-03-02T12:00:00Z"
    again = store.import_claims(config.SAMPLE_CLAIMS)
    assert {o for _, o in again} == {"already in inbox"}


def test_amendments_are_recorded_and_limited():
    claim_id = store.save_claim(make_claim(receipt="missing")).stem
    store.amend_claim(claim_id, "receipt", "attached", "Reviewer: receipt received by email")
    claim = store.load_claim(claim_id)
    assert claim["receipt"] == "attached"
    assert claim["amendments"][0]["old"] == "missing"
    with pytest.raises(ValueError):
        store.amend_claim(claim_id, "amount", "1", "no")
    with pytest.raises(ValueError):
        store.amend_claim(claim_id, "receipt", "attached", "")


def _decision(claim_id, **overrides):
    record = {"claim_id": claim_id, "decision": "approve", "approved_amount_usd": 198.0,
              "policy_refs": ["EX-201"], "flags": [], "reply_to_employee": "Hi Daniel,...",
              "escalate_to": "none", "escalate_reason": ""}
    record.update(overrides)
    return record


def test_decisions_keep_a_history():
    claim_id = store.save_claim(make_claim()).stem
    store.write_decision(_decision(claim_id))
    store.write_decision(_decision(claim_id, decision="needs_info", approved_amount_usd=0.0))
    assert store.load_decision(claim_id)["revision"] == 2
    assert store.load_decision(claim_id)["decision"] == "needs_info"
    assert [h["decision"] for h in store.decision_history(claim_id)] == ["approve"]
    assert store.reply_path(claim_id).read_text().startswith(f"# Draft reply for {claim_id} (revision 2)")


def test_sessions_are_remembered():
    store.remember_session("CLM-3001", "abc")
    store.remember_session("CLM-3001", "def")
    assert store.get_session("CLM-3001") == "def"
    assert store.get_session("CLM-3002") is None
    store.forget_session("CLM-3001")
    assert store.get_session("CLM-3001") is None
