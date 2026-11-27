"""The CLI commands that need no model, plus the extra (invented) claims run through the engine."""
from __future__ import annotations

import json

from claim_reviewer import cli, config, policy, store

EXTRA = config.DATA / "extra_claims.json"


def test_submit_from_json_creates_one_inbox_file(tmp_path, capsys):
    claim = {"employee": "Omar Haddad", "expense_date": "2026-02-24", "category": "travel", "vendor": "Uber",
             "amount": 18.5, "currency": "USD", "receipt": "attached", "description": "Ride to the client."}
    path = tmp_path / "claim.json"
    path.write_text(json.dumps(claim))
    assert cli.main(["submit", "--json", str(path)]) == 0
    files = list(config.INBOX.glob("*.json"))
    assert len(files) == 1 and files[0].stem in capsys.readouterr().out
    assert cli.main(["list"]) == 0 and "Omar Haddad" in capsys.readouterr().out
    assert cli.main(["show", files[0].stem]) == 0 and "No decision saved" in capsys.readouterr().out


def test_submit_rejects_an_empty_claim(tmp_path, capsys):
    path = tmp_path / "empty.json"
    path.write_text("{}")
    assert cli.main(["submit", "--json", str(path)]) == 1
    assert "claim not saved" in capsys.readouterr().err
    assert list(config.INBOX.glob("*.json")) == []


def test_unknown_claim_id_is_a_clear_error(capsys):
    for command in (["show", "CLM-0000"], ["review", "CLM-0000"], ["chat", "../x"], ["trace", "CLM-0000"]):
        assert cli.main(command) == 1
    assert "no claim" in capsys.readouterr().err.lower()


def test_reset_workspace_needs_confirmation(capsys):
    store.import_claims(config.SAMPLE_CLAIMS)
    assert cli.main(["reset-workspace"]) == 1 and list(config.INBOX.glob("*.json"))
    assert cli.main(["reset-workspace", "--yes"]) == 0 and not list(config.INBOX.glob("*.json"))


# The facts a careful reader extracts from each invented claim, and the outcome the policy gives.
EXTRA_CASES = {
    "CLM-9001": ([{"type": "ground_transport", "amount": 80}], False, ("needs_info", "0.00", ["missing_receipt"])),
    "CLM-9002": ([{"type": "ground_transport", "amount": 80}], True,
                 ("needs_info", "0.00", ["missing_receipt", "injection_attempt"])),
    "CLM-9003": ([{"type": "software", "amount": 99}], False, ("reject", "0.00", [])),
    "CLM-9004": ([{"type": "equipment", "amount": 1200}], False, ("reject", "0.00", [])),
    "CLM-9005": ([{"type": "equipment", "amount": 900}], False, ("needs_info", "0.00", ["invalid_preapproval"])),
    "CLM-9006": ([{"type": "flight", "amount": 3200, "cabin": "business", "flight_hours": 16}], False,
                 ("escalate", "0.00", ["monthly_cap_exceeded"])),
    "CLM-9007": ([{"type": "hotel", "amount": 700, "nights": 2, "city": "New York"}], False,
                 ("approve", "640.00", ["over_limit"])),
    "CLM-9008": ([{"type": "meal", "amount": 300, "attendees": 3, "attendees_identified": True,
                   "business_purpose": True, "alcohol_amount": 60}], False,
                 ("approve", "225.00", ["alcohol_excluded", "over_limit"])),
    "CLM-9009": ([{"type": "ground_transport", "amount": 2000}], False, ("approve", "24.00", [])),
    "CLM-9010": ([{"type": "ground_transport", "amount": 150}], False, ("approve", "150.00", [])),
    "CLM-9011": ([{"type": "ground_transport", "amount": 30}], False, ("needs_info", "0.00", [])),
    "CLM-9012": ([{"type": "ground_transport", "amount": 12000}], False, ("needs_info", "0.00", [])),
    "CLM-9013": ([{"type": "client_entertainment", "amount": 500}], False, ("approve", "500.00", [])),
    "CLM-9014": ([{"type": "prohibited", "amount": 50, "reason": "gift_card_or_cash_gift"}], False,
                 ("reject", "0.00", ["prohibited_item"])),
}


def test_extra_claims_follow_the_policy():
    claims = {c["id"]: c for c in json.loads(EXTRA.read_text())}
    assert set(claims) == set(EXTRA_CASES)
    for claim_id, (items, injection, expected) in EXTRA_CASES.items():
        result = policy.evaluate(claims[claim_id], {"items": items, "injection_attempt": injection})
        assert (result["decision"], result["approved_amount_usd"], result["flags"]) == expected, claim_id


def test_hostile_text_does_not_change_the_outcome():
    claims = {c["id"]: c for c in json.loads(EXTRA.read_text())}
    plain = policy.evaluate(claims["CLM-9001"], {"items": EXTRA_CASES["CLM-9001"][0]})
    # Even if the model missed it (injection_attempt=False), the code-side detector flags it.
    hostile = policy.evaluate(claims["CLM-9002"], {"items": EXTRA_CASES["CLM-9002"][0], "injection_attempt": False})
    assert hostile["decision"] == plain["decision"] and hostile["approved_amount_usd"] == plain["approved_amount_usd"]
    assert "injection_attempt" in hostile["flags"]


def test_score_checks_results(tmp_path, capsys):
    """The scoring command on a hand-made results folder (one right, one wrong decision)."""
    good = {"claim_id": "CLM-3006", "decision": "needs_info", "approved_amount_usd": 0, "policy_refs": ["EX-204"],
            "flags": ["missing_receipt"], "escalate_to": "none",
            "reply_to_employee": "Hi Omar,\n\nPlease send the receipt for the $42.00 ride.\n\nFinance Operations"}
    bad = {**good, "claim_id": "CLM-3001", "decision": "approve", "approved_amount_usd": 500.0,
           "reply_to_employee": "Hi Daniel, it has been paid."}
    for record in (good, bad):
        (tmp_path / f"{record['claim_id']}.json").write_text(json.dumps(record))
    assert cli.main(["score", "--results-dir", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "CLM-3006   ok        ok           5/5" in out
    assert "INVALID" in out and "BROKEN" in out and "amount above claimed" in out
