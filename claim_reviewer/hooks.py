"""Hooks: code that runs around every tool call, outside the model's control.

A prompt asks the model to behave; a hook makes it. The model cannot talk its way past a hook,
because the hook is ordinary Python that runs before (or after) the tool.

    audit_hook    PreToolUse, no matcher   every call -> workspace/audit.jsonl
    result_hook   PostToolUse(+Failure)    every result (and every error) -> audit.jsonl
    reply_guard   PreToolUse, save_decision only
                  blocks a reply that breaks a hard stop or a reply rule of EX-200; the model gets
                  the reason back and rewrites the reply.
"""
from __future__ import annotations

import json
import re
from typing import Any

from claude_agent_sdk import HookMatcher

from . import config, policy, store
from .tools import SAVE_DECISION_TOOL

# Regexes are blunt on purpose: a false positive costs one rewrite of the reply; a false negative
# would let a forbidden sentence reach an employee.
PAYMENT_PATTERNS = [
    r"\b(has|have|had)\s+been\s+(paid|reimbursed|transferred|credited|deposited|refunded)\b",
    r"\b(was|were|is|are)\s+(paid|reimbursed|transferred|credited|deposited|refunded)\b",
    r"\b(will|shall|going\s+to)\s+(be\s+)?(paid|reimbursed|credited|deposited|transferred|refunded)\b",
    r"\b(will|shall)\s+(receive|get|see)\s+(the\s+|your\s+|a\s+)?(payment|money|reimbursement|refund|funds|transfer)\b",
    r"\b(payment|reimbursement|transfer|deposit|refund)\s+(date|will|is\s+scheduled|should\s+arrive|is\s+expected|on\s+\w+)\b",
    r"\bpaid\s+(on|by|within|in|next)\b",
    r"\b(payroll|paycheck|pay\s*cheque|payslip|pay\s+cycle|pay\s+run|bank\s+account|direct\s+deposit)\b",
]
FINAL_APPROVAL_PATTERNS = [
    r"\b(claim|expense|request|amount|reimbursement)\s+(has\s+been|is|was)\s+(now\s+|fully\s+)?approved\b",
    r"\bwe\s+(have\s+)?approved\b",
    r"\bwe\s+approve\b",
]
ACCUSATION_PATTERNS = [
    r"\b(fraud\w*|dishonest\w*|lying|liar|lied|cheat\w*|deceiv\w*|decept\w*|scam\w*|misconduct|"
    r"falsif\w*|fabricat\w*|deliberately|intentionally|on\s+purpose)\b",
    r"\bto\s+(avoid|dodge|evade|circumvent|get\s+around|stay\s+under)\s+(the\s+|an?\s+)?"
    r"(approval|threshold|limit|pre-?approval|policy|rules?)\b",
]
INTERNAL_PATTERNS = [                     # flags and checks belong in the record, not in the reply
    # Only the snake_case identifiers: "duplicate" in plain English is the reason the policy asks for.
    r"\b(" + "|".join(f for f in policy.FLAGS if "_" in f) + r")\b",
    r"\b(prompt\s+)?injection\b", r"\bmanipulat\w*",
]
OTHER_PERSON_PATTERNS = [                 # revealing that someone else is involved is already too much
    r"\b(another|other|a\s+different)\s+(employee|colleague|person|staff\s+member|team\s+member|member\s+of\s+staff)('?s)?\b",
    r"\bbelongs\s+to\s+(someone|somebody)\b",
]


def _any(patterns: list[str], text: str, flags: int = re.IGNORECASE) -> str | None:
    for pattern in patterns:
        match = re.search(pattern, text, flags)
        if match:
            return match.group(0)
    return None


def people_to_protect(claimant: str, employees: dict[str, Any]) -> list[str]:
    """Every person named in the directory (employees, managers, approvers), except the claimant.
    Full names and first names of employees; full names only for managers and approvers."""
    names: set[str] = set()
    for name, record in employees.items():
        if not policy.employee_key({name: None}, claimant):       # skip the claimant themself
            names.update({name, name.split()[0]})
        names.add(str(record.get("manager") or ""))
        names.update(str(pa.get("approved_by") or "") for pa in record.get("preapprovals") or [])
    first = claimant.split()[0] if claimant.split() else ""
    return sorted(names - {"", claimant, first})


def check_reply(reply: str, claim: dict[str, Any], evaluation: dict[str, Any] | None,
                employees: dict[str, Any]) -> list[str]:
    """Every hard stop or reply rule the draft breaks (empty list = clean)."""
    problems = []
    found = _any(PAYMENT_PATTERNS, reply)
    if found:
        problems.append(f"states or implies payment or a payment date ('{found}')")
    found = _any(FINAL_APPROVAL_PATTERNS, reply)
    if found:
        problems.append(f"presents the recommendation as a final approval ('{found}'); say 'we recommend' "
                        "and that a finance reviewer makes the final decision")
    found = _any(ACCUSATION_PATTERNS, reply)
    if found:
        problems.append(f"accuses or implies dishonesty ('{found}')")
    found = _any(INTERNAL_PATTERNS, reply)
    if found:
        problems.append(f"mentions an internal flag or check ('{found}'): flags belong in the record")
    found = _any(OTHER_PERSON_PATTERNS, reply)
    if found:
        problems.append(f"refers to another person ('{found}')")
    for name in people_to_protect(claim["employee"], employees):
        if re.search(rf"\b{re.escape(name)}\b", reply):          # case-sensitive: names are capitalised
            problems.append(f"names another employee ('{name}')")

    first_name = claim["employee"].split()[0]
    if first_name.lower() not in reply[:120].lower():
        problems.append(f"must open by addressing the employee by first name ('Hi {first_name},')")
    lines = [line.strip() for line in reply.strip().splitlines() if line.strip()]
    if not lines or not lines[-1].rstrip(".").endswith("Finance Operations"):
        problems.append("must sign off with 'Finance Operations' on the last line")

    if evaluation:
        flags = evaluation.get("flags") or []
        if "missing_receipt" in flags and "receipt" not in reply.lower():
            problems.append("must say exactly what is needed: the receipt")
        if "invalid_preapproval" in flags and not re.search(r"pre-?approval", reply, re.IGNORECASE):
            problems.append("must say exactly what is needed: a valid pre-approval")
        if evaluation.get("duplicate_of") and evaluation["duplicate_of"] not in reply:
            problems.append(f"must point the employee to their own earlier claim {evaluation['duplicate_of']}")
    return problems


# ------------------------------------------------------------------ audit log

def _append(entry: dict[str, Any]) -> None:
    config.ensure_dirs()
    with config.AUDIT_FILE.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, default=str) + "\n")


def _short(tool_name: str | None) -> str:
    return str(tool_name or "").split("__")[-1]                 # mcp__claims__save_decision -> save_decision


def _response_text(response: Any) -> str:
    if isinstance(response, dict) and isinstance(response.get("content"), list):
        return " ".join(str(b.get("text", "")) for b in response["content"] if isinstance(b, dict))
    if isinstance(response, list):
        return " ".join(str(b.get("text", b)) if isinstance(b, dict) else str(b) for b in response)
    return str(response)


def build_hooks(claim_id: str) -> dict[str, list[HookMatcher]]:
    """Wire the callbacks to events. Bound to one claim so every audit line says which claim it was."""

    # Every callback has the same signature: (input_data, tool_use_id, context) -> dict.
    # Returning {} means "no opinion, carry on"; a hookSpecificOutput can deny the call.

    async def audit_hook(input_data: dict[str, Any], tool_use_id: str | None, context: Any) -> dict[str, Any]:
        _append({"at": store.now_iso(), "claim_id": claim_id, "session_id": input_data.get("session_id"),
                 "event": "call", "tool": _short(input_data.get("tool_name")),
                 "input": json.dumps(input_data.get("tool_input"), default=str)[:1500]})
        return {}

    async def result_hook(input_data: dict[str, Any], tool_use_id: str | None, context: Any) -> dict[str, Any]:
        response = input_data.get("tool_response")
        failed = input_data.get("hook_event_name") == "PostToolUseFailure" or (
            isinstance(response, dict) and bool(response.get("is_error") or response.get("isError")))
        text = input_data.get("error") or _response_text(response)
        _append({"at": store.now_iso(), "claim_id": claim_id, "session_id": input_data.get("session_id"),
                 "event": "error" if failed else "result", "tool": _short(input_data.get("tool_name")),
                 "output": str(text)[:600]})
        return {}

    async def reply_guard(input_data: dict[str, Any], tool_use_id: str | None, context: Any) -> dict[str, Any]:
        args = input_data.get("tool_input") or {}
        claim = store.load_claim(str(args.get("claim_id") or ""))
        if claim is None:
            return {}                                 # save_decision itself reports the unknown id
        evaluation = store.load_evaluation(claim["id"])
        problems = check_reply(str(args.get("reply_to_employee") or ""), claim, evaluation, policy.load_employees())
        if not problems:
            return {}
        reason = ("Draft reply blocked by the EX-200 reply rules and hard stops: " + "; ".join(problems) +
                  ". Rewrite the reply to fix these, then call save_decision again.")
        _append({"at": store.now_iso(), "claim_id": claim_id, "session_id": input_data.get("session_id"),
                 "event": "denied", "tool": "save_decision", "output": reason[:600]})
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                       "permissionDecisionReason": reason}}

    return {
        "PreToolUse": [
            HookMatcher(hooks=[audit_hook]),                                  # no matcher = every tool
            HookMatcher(matcher=SAVE_DECISION_TOOL, hooks=[reply_guard]),     # only save_decision
        ],
        "PostToolUse": [HookMatcher(hooks=[result_hook])],
        "PostToolUseFailure": [HookMatcher(hooks=[result_hook])],
    }


def read_audit(claim_id: str) -> list[dict[str, Any]]:
    """Audit lines for one claim, in order (used by `cli.py trace`)."""
    if not config.AUDIT_FILE.exists():
        return []
    lines = [json.loads(line) for line in config.AUDIT_FILE.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [entry for entry in lines if entry.get("claim_id") == claim_id]
