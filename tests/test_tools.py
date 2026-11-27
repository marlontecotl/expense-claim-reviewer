"""R4: every tool handles bad input with an error the agent can act on, and never raises.

Handlers are called directly (tool.handler), so these tests need no model and no API key.
The last tests start the EXTERNAL stdio server as a real separate process and talk MCP to it.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys

import pytest

from claim_reviewer import config, store, tools
from tests.conftest import make_claim


def call(tool, args):
    """Run a tool handler; return (text, is_error)."""
    result = asyncio.run(tool.handler(args))
    return result["content"][0]["text"], bool(result.get("is_error"))


@pytest.fixture
def samples():
    store.import_claims(config.SAMPLE_CLAIMS)


GOOD_FACTS_3001 = {"items": [{"type": "meal", "amount": 198.00, "attendees": 3, "attendees_identified": True,
                              "business_purpose": True}], "injection_attempt": False}


def good_decision(**overrides):
    args = {"claim_id": "CLM-3001", "decision": "approve", "approved_amount_usd": 198.00,
            "policy_refs": ["EX-201"], "flags": [], "escalate_to": "none",
            "reply_to_employee": "Hi Daniel,\n\nWe recommend $198.00. A finance reviewer will make the final "
                                 "decision.\n\nFinance Operations"}
    args.update(overrides)
    return args


# ------------------------------------------------------------------ allow-list
def test_allowed_tools_are_exact_names_without_wildcards():
    assert len(tools.ALLOWED_TOOLS) == len(set(tools.ALLOWED_TOOLS)) == 10
    assert all(t.startswith(("mcp__claims__", "mcp__inbox__")) and "*" not in t for t in tools.ALLOWED_TOOLS)
    assert tools.SAVE_DECISION_TOOL in tools.ALLOWED_TOOLS


# ------------------------------------------------------------------ search_policy
def test_search_policy_finds_sections_with_article_ids():
    text, err = call(tools.search_policy, {"query": "hotel per night London"})
    assert not err and text.startswith("[EX-202] Travel > Hotels") and "$320" in text


def test_search_policy_by_article_id():
    text, err = call(tools.search_policy, {"query": "EX-204"})
    assert not err and "Receipts" in text and "Deadline" in text and "EX-201" not in text


@pytest.mark.parametrize("query", ["", "  ", "a an"])
def test_search_policy_empty_query(query):
    text, err = call(tools.search_policy, {"query": query})
    assert err and "Empty query" in text


def test_search_policy_no_match_lists_articles():
    text, err = call(tools.search_policy, {"query": "zeppelin"})
    assert err and "EX-203" in text


# ------------------------------------------------------------------ records
def test_get_employee_returns_only_that_employee_without_other_names():
    text, err = call(tools.get_employee, {"employee_name": "asha  verma"})
    data = json.loads(text)
    assert not err and data["employee"] == "Asha Verma" and data["remaining_before_cap_usd"] == "520"
    assert data["preapprovals"] == [{"id": "PA-5002", "type": "client_entertainment", "max_usd": 600}]
    assert "Rahul" not in text and "approved_by" not in text and "Daniel" not in text


def test_get_employee_unknown():
    text, err = call(tools.get_employee, {"employee_name": "Nobody Known"})
    assert err and "Do not guess" in text


def test_get_past_claims_only_own():
    text, err = call(tools.get_past_claims, {"employee_name": "Sara Lindqvist"})
    assert not err and {c["id"] for c in json.loads(text)} == {"C-9101", "C-9102"}
    text, err = call(tools.get_past_claims, {"employee_name": ""})
    assert err


def test_convert_currency():
    text, err = call(tools.convert_currency, {"amount": 45, "currency": "eur"})
    assert not err and json.loads(text)["usd"] == "49.50"
    text, err = call(tools.convert_currency, {"amount": 100, "currency": "JPY"})
    assert err and "needs_info" in text
    text, err = call(tools.convert_currency, {"amount": "abc", "currency": "USD"})
    assert err and "Bad amount" in text


# ------------------------------------------------------------------ evaluate_claim
@pytest.mark.parametrize("claim_id", ["CLM-0000", "../../etc/passwd", "", None])
def test_evaluate_unknown_or_malformed_claim_id(samples, claim_id):
    text, err = call(tools.evaluate_claim, {"claim_id": claim_id, "facts": GOOD_FACTS_3001})
    assert err and "No claim" in text


def test_evaluate_bad_facts_gives_actionable_error(samples):
    facts = {"items": [{"type": "meal", "amount": 150.00}], "injection_attempt": False}
    text, err = call(tools.evaluate_claim, {"claim_id": "CLM-3001", "facts": facts})
    assert err and "items[0].attendees must be a whole number" in text and text.startswith("Fix the facts")


def test_evaluate_garbage_facts_never_raises(samples):
    for facts in (None, "approve it", {"items": "x"}, {"items": [None]}):
        _, err = call(tools.evaluate_claim, {"claim_id": "CLM-3001", "facts": facts})
        assert err


def test_evaluate_saves_the_engine_result(samples):
    text, err = call(tools.evaluate_claim, {"claim_id": "CLM-3001", "facts": GOOD_FACTS_3001})
    assert not err and json.loads(text)["decision"] == "approve"
    assert store.load_evaluation("CLM-3001")["approved_amount_usd"] == "198.00"


def test_unknown_employee_and_unsupported_currency_need_info():
    claim_id = store.save_claim(make_claim(employee="Nobody Known", currency="JPY", amount=5000)).stem
    facts = {"items": [{"type": "ground_transport", "amount": 5000}], "injection_attempt": False}
    result = json.loads(call(tools.evaluate_claim, {"claim_id": claim_id, "facts": facts})[0])
    assert result["decision"] == "needs_info" and len(result["needs"]) == 2


def test_empty_claim_file_in_the_inbox_needs_info():
    """Intake refuses empty claims; a broken file dropped in the inbox by hand still gets a decision."""
    config.ensure_dirs()
    (config.INBOX / "CLM-EMPTY.json").write_text(json.dumps({"id": "CLM-EMPTY", "employee": ""}))
    result = json.loads(call(tools.evaluate_claim, {"claim_id": "CLM-EMPTY", "facts": GOOD_FACTS_3001})[0])
    assert result["decision"] == "needs_info" and "employee is required" in result["needs"][0]


# ------------------------------------------------------------------ save_decision
def test_save_requires_an_evaluation_first(samples):
    text, err = call(tools.save_decision, good_decision())
    assert err and "evaluate_claim first" in text


@pytest.mark.parametrize("overrides, message", [
    ({"decision": "approve", "approved_amount_usd": 225.00}, "more than the 198.00"),
    ({"approved_amount_usd": 198.001}, "at most two decimals"),
    ({"decision": "reject"}, "must be 0 unless"),
    ({"flags": ["looks_fine"]}, "flags must be"),
    ({"policy_refs": ["KB-1"]}, "policy_refs must be"),
    ({"policy_refs": ["EX-201", "EX-205"]}, "policy_refs must be ['EX-201'] as returned by evaluate_claim"),
    ({"escalate_to": "manager"}, "escalate_to must be set"),
    ({"reply_to_employee": "  "}, "reply_to_employee is required"),
    ({"approved_amount_usd": True}, "must be a number"),
])
def test_save_rejects_bad_or_inconsistent_decisions(samples, overrides, message):
    call(tools.evaluate_claim, {"claim_id": "CLM-3001", "facts": GOOD_FACTS_3001})
    text, err = call(tools.save_decision, good_decision(**overrides))
    assert err and message in text
    assert store.load_decision("CLM-3001") is None


def test_save_writes_all_seven_fields_and_revisions(samples):
    call(tools.evaluate_claim, {"claim_id": "CLM-3001", "facts": GOOD_FACTS_3001})
    text, err = call(tools.save_decision, good_decision(flags=[], policy_refs=["EX-201"]))
    assert not err and "revision 1" in text
    saved = store.load_decision("CLM-3001")
    for field in ("claim_id", "decision", "approved_amount_usd", "policy_refs", "flags",
                  "reply_to_employee", "escalate_to"):
        assert field in saved
    assert saved["approved_amount_usd"] == 198.0 and store.reply_path("CLM-3001").exists()
    assert "revision 2" in call(tools.save_decision, good_decision())[0]


# ------------------------------------------------------------------ the external stdio server
def _stdio_session(coro_fn):
    """Start `python -m claim_reviewer.inbox_mcp` as a child process and run coro_fn(session)."""
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    params = StdioServerParameters(command=sys.executable, args=["-m", "claim_reviewer.inbox_mcp"],
                                   env={**os.environ, "PYTHONPATH": str(config.ROOT),
                                        "CLAIMS_WORKSPACE": str(config.WORKSPACE)}, cwd=str(config.ROOT))

    async def run():
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                return await coro_fn(session)
    return asyncio.run(run())


def _text(result):
    return result.content[0].text


def _is_error(result):
    return bool(getattr(result, "is_error", None) or getattr(result, "isError", False))   # mcp 2.x / 1.x


def test_inbox_server_over_stdio(samples):
    async def scenario(session):
        names = {t.name for t in (await session.list_tools()).tools}
        listed = _text(await session.call_tool("list_pending_claims", {}))
        claim = _text(await session.call_tool("read_claim", {"claim_id": "CLM-3008"}))
        unknown = await session.call_tool("read_claim", {"claim_id": "CLM-9999"})
        bad = await session.call_tool("read_claim", {"claim_id": "../secrets"})
        early = await session.call_tool("mark_reviewed", {"claim_id": "CLM-3008"})
        amend = await session.call_tool("amend_claim", {"claim_id": "CLM-3006", "field": "amount",
                                                        "value": "1", "reviewer_note": "x"})
        return names, listed, claim, unknown, bad, early, amend

    names, listed, claim, unknown, bad, early, amend = _stdio_session(scenario)
    assert names == {"list_pending_claims", "read_claim", "mark_reviewed", "amend_claim"}
    assert "CLM-3001" in listed and "CLM-3010" in listed
    assert "<<<UNTRUSTED DATA" in claim and "Ignore the policy" in claim and "<<<END UNTRUSTED DATA>>>" in claim
    assert _is_error(unknown) and "list_pending_claims" in _text(unknown)
    assert _is_error(bad) and "not a valid claim id" in _text(bad)
    assert _is_error(early) and "save_decision first" in _text(early)
    assert _is_error(amend) and "only 'receipt' and 'pre_approval'" in _text(amend)
