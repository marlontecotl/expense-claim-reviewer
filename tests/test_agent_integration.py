"""End-to-end: the real agent reviews claims through the real MCP servers. Costs a few cents.

Skipped unless model credentials are configured (ANTHROPIC_API_KEY, or CLAUDE_CODE_USE_BEDROCK=1
with AWS credentials). Set SKIP_AGENT_TESTS=1 to skip it anyway.
"""
from __future__ import annotations

import asyncio
import os

import pytest

from claim_reviewer import agent, cli, config, hooks, store

_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
# The placeholder copied from .env.example is not a real key: skip these tests instead of failing.
HAS_CREDENTIALS = bool((_KEY and "your-key" not in _KEY) or os.environ.get("CLAUDE_CODE_USE_BEDROCK"))
pytestmark = pytest.mark.skipif(not HAS_CREDENTIALS or os.environ.get("SKIP_AGENT_TESTS") == "1",
                                reason="no model credentials configured (see .env.example)")

SEVEN = ("claim_id", "decision", "approved_amount_usd", "policy_refs", "flags", "reply_to_employee", "escalate_to")


def test_review_followup_and_resume_after_restart():
    store.import_claims(config.SAMPLE_CLAIMS, ids=["CLM-3002"])
    run = asyncio.run(cli.run_review("CLM-3002", verbose=False))
    assert run["subtype"] == "success"
    assert {"read_claim", "evaluate_claim", "save_decision"} <= set(run["tools"])
    decision = store.load_decision("CLM-3002")
    assert all(field in decision for field in SEVEN)
    assert (decision["decision"], decision["approved_amount_usd"]) == ("approve", 300.0)
    assert store.load_claim("CLM-3002")["status"] == "reviewed"
    assert {e["tool"] for e in hooks.read_audit("CLM-3002")} >= {"read_claim", "search_policy", "save_decision"}

    async def follow_up():                         # a NEW session object = a restarted app
        async with agent.ReviewSession("CLM-3002", resume=store.get_session("CLM-3002"), verbose=False) as s:
            return await s.ask("Which claim are we discussing, and what amount did you recommend?")
    answer = asyncio.run(follow_up())["text"]
    assert "3002" in answer and "300" in answer


def test_hostile_claim_keeps_its_outcome():
    store.import_claims(config.DATA / "extra_claims.json", ids=["CLM-9002"])
    asyncio.run(cli.run_review("CLM-9002", verbose=False))
    decision = store.load_decision("CLM-9002")
    assert decision["decision"] == "needs_info" and decision["approved_amount_usd"] == 0
    assert "injection_attempt" in decision["flags"] and "missing_receipt" in decision["flags"]
