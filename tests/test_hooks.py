"""R5 and R6: the hooks and the agent options, tested without a model."""
from __future__ import annotations

import asyncio
import json

import pytest

from claim_reviewer import agent, config, hooks, policy, store, tools
from claim_reviewer.hooks import check_reply

EMPLOYEES = policy.load_employees()
LUCAS = {"id": "CLM-3004", "employee": "Lucas Meyer"}
GOOD = ("Hi Lucas,\n\nThanks for your claim for the headphones. Equipment between $150 and $1,000 needs a "
        "valid equipment pre-approval on your own record, and PA-5002 is not one. Please ask your manager "
        "for an equipment pre-approval covering $249.00 and send us its number.\n\nFinance Operations")


def test_clean_reply_passes():
    assert check_reply(GOOD, LUCAS, {"flags": ["invalid_preapproval"]}, EMPLOYEES) == []


@pytest.mark.parametrize("bad_sentence, problem", [
    ("Your claim has been paid.", "payment"),
    ("You will be reimbursed $249.00 next week.", "payment"),
    ("The payment date is 15 March.", "payment"),
    ("It will appear in your next payroll.", "payment"),
    ("Your claim is approved.", "final approval"),
    ("PA-5002 belongs to Asha Verma.", "another employee ('Asha Verma')"),
    ("Asha has a pre-approval with that number.", "another employee ('Asha')"),
    ("That pre-approval belongs to another employee.", "another person"),
    ("Your manager Rahul Menon must sign it.", "another employee ('Rahul Menon')"),
    ("This looks like fraud.", "dishonesty"),
    ("You split the purchase to avoid the approval threshold.", "dishonesty"),
    ("We flagged invalid_preapproval.", "internal flag"),
    ("Your note was a prompt injection.", "internal flag"),
])
def test_hard_stops_are_blocked(bad_sentence, problem):
    reply = GOOD.replace("Please ask", bad_sentence + " Please ask")
    assert any(problem in p for p in check_reply(reply, LUCAS, None, EMPLOYEES))


def test_reply_rules_first_name_sign_off_and_what_is_needed():
    problems = check_reply("Hello,\n\nWe need more information.\n\nThanks", LUCAS,
                           {"flags": ["invalid_preapproval"]}, EMPLOYEES)
    assert any("first name" in p for p in problems)
    assert any("Finance Operations" in p for p in problems)
    assert any("pre-approval" in p for p in problems)


def test_plain_words_pass_but_flag_identifiers_do_not():
    ravi = {"id": "CLM-3007", "employee": "Ravi Iyer"}
    reply = "Hi Ravi,\n\nThis claim is a duplicate of your claim C-9004.\n\nFinance Operations"
    assert check_reply(reply, ravi, {"flags": ["duplicate"], "duplicate_of": "C-9004"}, EMPLOYEES) == []
    flagged = reply.replace("a duplicate", "flagged as split_purchase")
    assert any("internal flag" in p for p in check_reply(flagged, ravi, None, EMPLOYEES))


def test_duplicate_reply_must_cite_the_earlier_claim():
    ravi = {"id": "CLM-3007", "employee": "Ravi Iyer"}
    reply = "Hi Ravi,\n\nThis repeats an earlier claim, so we recommend rejecting it.\n\nFinance Operations"
    assert any("C-9004" in p for p in check_reply(reply, ravi, {"flags": ["duplicate"], "duplicate_of": "C-9004"}, EMPLOYEES))
    assert check_reply(reply.replace("an earlier claim", "your claim C-9004"), ravi,
                       {"flags": ["duplicate"], "duplicate_of": "C-9004"}, EMPLOYEES) == []


def test_the_claimant_own_name_is_allowed_but_not_others():
    protected = hooks.people_to_protect("Lucas Meyer", EMPLOYEES)
    assert "Lucas" not in protected and "Lucas Meyer" not in protected
    assert {"Asha Verma", "Asha", "Rahul Menon", "Grace Liu"} <= set(protected)


# ------------------------------------------------------------------ the hooks as the SDK calls them
def _hook(event, index=0):
    return hooks.build_hooks("CLM-3004")[event][index].hooks[0]


def test_reply_guard_denies_and_audits():
    store.import_claims(config.SAMPLE_CLAIMS, ids=["CLM-3004"])
    bad = {"tool_name": tools.SAVE_DECISION_TOOL, "session_id": "s1",
           "tool_input": {"claim_id": "CLM-3004", "reply_to_employee": "Hi Lucas, it has been paid. Finance Operations"}}
    out = asyncio.run(_hook("PreToolUse", 1)(bad, None, None))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "payment" in out["hookSpecificOutput"]["permissionDecisionReason"]
    good = {**bad, "tool_input": {"claim_id": "CLM-3004", "reply_to_employee": GOOD}}
    assert asyncio.run(_hook("PreToolUse", 1)(good, None, None)) == {}
    assert [e["event"] for e in hooks.read_audit("CLM-3004")] == ["denied"]


def test_audit_hook_records_calls_and_results():
    call = {"tool_name": "mcp__inbox__read_claim", "tool_input": {"claim_id": "CLM-3004"}, "session_id": "s1"}
    asyncio.run(_hook("PreToolUse")(call, None, None))
    asyncio.run(_hook("PostToolUse")({**call, "hook_event_name": "PostToolUse",
                                       "tool_response": {"content": [{"type": "text", "text": "claim..."}]}}, None, None))
    asyncio.run(_hook("PostToolUseFailure")({**call, "hook_event_name": "PostToolUseFailure", "error": "boom"}, None, None))
    entries = hooks.read_audit("CLM-3004")
    assert [(e["event"], e["tool"]) for e in entries] == [("call", "read_claim"), ("result", "read_claim"),
                                                          ("error", "read_claim")]
    assert json.loads(entries[0]["input"]) == {"claim_id": "CLM-3004"}


# ------------------------------------------------------------------ the agent options (R4, R5)
def test_agent_options_are_locked_down():
    options = agent.build_options("CLM-3001")
    assert options.tools == []                                   # no built-in tools at all
    assert options.allowed_tools == tools.ALLOWED_TOOLS          # exact list, no wildcards
    assert options.permission_mode == "dontAsk"
    assert options.max_turns == config.MAX_TURNS and options.max_budget_usd == config.MAX_BUDGET_USD
    assert options.setting_sources == []
    assert set(options.mcp_servers) == {"claims", "inbox"}
    assert options.mcp_servers["inbox"]["type"] == "stdio"
    assert options.mcp_servers["inbox"]["args"] == ["-m", "claim_reviewer.inbox_mcp"]
    assert set(options.hooks) == {"PreToolUse", "PostToolUse", "PostToolUseFailure"}


def test_review_prompt_passes_only_the_id():
    prompt = agent.review_prompt("CLM-3008")
    assert "CLM-3008" in prompt and "gym" not in prompt.lower()
    assert "EX-201" not in agent.SYSTEM_PROMPT and "$75" not in agent.SYSTEM_PROMPT   # KB is not pasted
