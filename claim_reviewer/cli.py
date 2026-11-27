"""Command-line front end. It holds no agent logic: it collects input, calls store.py and agent.py,
and prints what happened.

    python -m claim_reviewer.cli submit [--json FILE] [--review]   R1: enter a claim -> inbox file
    python -m claim_reviewer.cli review CLAIM_ID [--fresh]         R2: the agent reviews it
    python -m claim_reviewer.cli chat CLAIM_ID                     R3: follow-ups (type 'exit' to quit)
    python -m claim_reviewer.cli ask CLAIM_ID "question"           R3: one follow-up
    python -m claim_reviewer.cli show CLAIM_ID                     the claim, decision and draft reply
    python -m claim_reviewer.cli list                              every claim with its status
    python -m claim_reviewer.cli trace CLAIM_ID                    the tool calls made for a claim
    python -m claim_reviewer.cli batch [--file F] [--force]        review all; copy to results/
    python -m claim_reviewer.cli score                             check results/ (bonus: own scoring)
    python -m claim_reviewer.cli reset-workspace --yes             delete workspace/ (not results/)
"""
from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys
import time
from pathlib import Path
from typing import Any

from . import agent, config, policy, store
from .hooks import check_reply, read_audit

CATEGORIES = "meals, travel, equipment, software, entertainment, other"


def rel(path: Path | str) -> str:
    """Show paths relative to the repo (no home folder in transcripts)."""
    try:
        return str(Path(path).resolve().relative_to(config.ROOT))
    except ValueError:
        return str(path)


# ------------------------------------------------------------------ printing helpers

def print_claim(claim: dict[str, Any]) -> None:
    print(f"Claim {claim['id']}  [{claim.get('status')}]")
    for key in ("employee", "submitted_at", "expense_date", "category", "vendor", "amount", "currency",
                "receipt", "pre_approval"):
        print(f"  {key:<13} {claim.get(key)}")
    print(f"  description   {claim.get('description')}")
    for a in claim.get("amendments") or []:
        print(f"  amendment     {a['at']} {a['field']}: {a['old']} -> {a['new']} ({a['note']})")


def print_decision(claim_id: str) -> None:
    decision = store.load_decision(claim_id)
    if decision is None:
        print(f"No decision saved for {claim_id} yet.")
        return
    escalate = decision["escalate_to"] + (f" - {decision['escalate_reason']}" if decision["escalate_to"] != "none" else "")
    print(f"\nRecommended decision for {claim_id} (revision {decision['revision']}, {decision['saved_at']})")
    print(f"  decision             {decision['decision']}")
    print(f"  approved_amount_usd  {decision['approved_amount_usd']:.2f}")
    print(f"  policy_refs          {', '.join(decision['policy_refs'])}")
    print(f"  flags                {', '.join(decision['flags']) or '-'}")
    print(f"  escalate_to          {escalate}")
    print(f"  saved to             {rel(store.decision_path(claim_id))}")
    print("\nDraft reply to the employee (recommendation only, not sent):\n")
    print("  " + decision["reply_to_employee"].replace("\n", "\n  "))


def print_run(run: dict[str, Any], session_id: str | None) -> None:
    status = "" if run["subtype"] == "success" else f"  STOPPED: {run['subtype']}"
    print(f"\n  [{len(run['tools'])} tool calls, {run['errors']} errors recovered, {run['turns']} turns, "
          f"${run['cost_usd']:.4f}, session {session_id}]{status}")


def fail(message: str) -> int:
    print(f"Error: {message}", file=sys.stderr)
    return 1


def require_claim(claim_id: str) -> dict[str, Any] | None:
    claim = store.load_claim(claim_id)
    if claim is None:
        fail(f"no claim {claim_id!r} in {rel(config.INBOX)}. Use `list` to see the ids.")
    return claim


# ------------------------------------------------------------------ agent runs

async def run_review(claim_id: str, verbose: bool = True) -> dict[str, Any]:
    """A fresh review session for one claim (R2). Returns the run summary."""
    store.forget_session(claim_id)
    async with agent.ReviewSession(claim_id, verbose=verbose) as session:
        if verbose:
            print(f"Reviewing {claim_id} with {config.MODEL} (tool calls shown live):")
        run = await session.ask(agent.review_prompt(claim_id))
        run["session_id"] = session.session_id
        return run


async def run_followups(claim_id: str, questions: list[str] | None) -> int:
    """Resume the saved session (R3). questions=None means interactive chat until 'exit'."""
    session_id = store.get_session(claim_id)
    if session_id is None:
        return fail(f"{claim_id} has not been reviewed yet. Run `review {claim_id}` first.")
    before = (store.load_decision(claim_id) or {}).get("revision")
    print(f"Resuming the conversation about {claim_id} (session {session_id}).")
    async with agent.ReviewSession(claim_id, resume=session_id) as session:
        pending = list(questions) if questions is not None else None
        while True:
            if pending is not None:
                if not pending:
                    break
                question = pending.pop(0)
                print(f"\nyou> {question}")
            else:
                try:
                    question = input("\nyou> ").strip()
                except EOFError:
                    break
                if not sys.stdin.isatty():
                    print(question)                     # echo piped input so transcripts read well
            if question.lower() in ("exit", "quit"):
                break
            if not question:
                continue
            run = await session.ask(question)
            print(f"\nagent> {run['text']}")
            print_run(run, session.session_id)
    after = (store.load_decision(claim_id) or {}).get("revision")
    if after != before:
        print(f"\nThe decision was updated (revision {before} -> {after}).")
        print_decision(claim_id)
    return 0


# ------------------------------------------------------------------ commands

def cmd_submit(args: argparse.Namespace) -> int:
    if args.json:
        raw = json.loads(Path(args.json).read_text(encoding="utf-8"))
    else:
        print("New expense claim (press Enter to skip optional fields).")
        raw = {
            "employee": input("Employee full name: "),
            "expense_date": input("Expense date (YYYY-MM-DD): "),
            "category": input(f"Category ({CATEGORIES}): "),
            "vendor": input("Vendor: "),
            "amount": input("Amount: "),
            "currency": input("Currency (e.g. USD, EUR, GBP, INR): "),
            "receipt": input("Receipt attached? (attached/missing): "),
            "pre_approval": input("Pre-approval number (optional): "),
            "description": input("Description: "),
        }
    raw.pop("id", None)
    raw.pop("submitted_at", None)          # set by the app, in UTC
    try:
        path = store.save_claim(raw)
    except ValueError as exc:
        return fail(f"claim not saved: {exc}")
    print(f"Saved claim {path.stem} -> {rel(path)}")
    if args.review:
        run = asyncio.run(run_review(path.stem))
        print_run(run, run["session_id"])
        print_decision(path.stem)
    else:
        print(f"Next: python -m claim_reviewer.cli review {path.stem}")
    return 0


def cmd_review(args: argparse.Namespace) -> int:
    if require_claim(args.claim_id) is None:
        return 1
    if store.get_session(args.claim_id) and not args.fresh:
        print(f"{args.claim_id} was already reviewed. Use `chat {args.claim_id}` to follow up, "
              f"or `review {args.claim_id} --fresh` to start a new review.")
        print_decision(args.claim_id)
        return 0
    run = asyncio.run(run_review(args.claim_id))
    if run["text"]:
        print(f"\nagent> {run['text']}")
    print_run(run, run["session_id"])
    print_decision(args.claim_id)
    return 0


def cmd_chat(args: argparse.Namespace) -> int:
    if require_claim(args.claim_id) is None:
        return 1
    print("Ask follow-up questions about this claim. Type 'exit' to quit.")
    return asyncio.run(run_followups(args.claim_id, None))


def cmd_ask(args: argparse.Namespace) -> int:
    if require_claim(args.claim_id) is None:
        return 1
    return asyncio.run(run_followups(args.claim_id, [args.question]))


def cmd_show(args: argparse.Namespace) -> int:
    claim = require_claim(args.claim_id)
    if claim is None:
        return 1
    print_claim(claim)
    print_decision(args.claim_id)
    history = store.decision_history(args.claim_id)
    if history:
        print(f"\nEarlier revisions: " + ", ".join(f"r{h['revision']} {h['decision']} "
                                                  f"${h['approved_amount_usd']:.2f}" for h in history))
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    claims = store.list_claims("all")
    if not claims:
        print(f"No claims in {rel(config.INBOX)}.")
        return 0
    print(f"{'claim':<20} {'status':<9} {'employee':<16} {'amount':>12}  decision")
    for c in claims:
        d = store.load_decision(c["id"]) or {}
        decided = f"{d['decision']} ${d['approved_amount_usd']:.2f}" if d else "-"
        print(f"{c['id']:<20} {c.get('status', ''):<9} {c['employee'][:16]:<16} "
              f"{c['amount']:>8.2f} {c['currency']}  {decided}")
    return 0


def cmd_trace(args: argparse.Namespace) -> int:
    entries = read_audit(args.claim_id)
    if not entries:
        return fail(f"no tool calls recorded for {args.claim_id} in {rel(config.AUDIT_FILE)}")
    print(f"Tool-call trace for {args.claim_id} (from {config.AUDIT_FILE.name}):")
    session = None
    for e in entries:
        if e.get("session_id") != session:
            session = e.get("session_id")
            print(f"\n-- session {session}")
        if e["event"] == "call":
            print(f"{e['at']}  CALL    {e['tool']}  {e['input']}")
        else:
            label = {"result": "result", "error": "ERROR ", "denied": "DENIED"}[e["event"]]
            print(f"{e['at']}  {label}  {e['tool']}  {' '.join(str(e.get('output', '')).split())[:300]}")
    return 0


def cmd_batch(args: argparse.Namespace) -> int:
    source = Path(args.file)
    results = Path(args.results_dir)
    for claim_id, outcome in store.import_claims(source):
        if outcome != "already in inbox":
            print(f"import {claim_id}: {outcome}")
    ids = [c["id"] for c in json.loads(source.read_text(encoding="utf-8")) if store.load_claim(str(c.get("id")))]
    rows = []
    for n, claim_id in enumerate(ids, 1):
        row: dict[str, Any] = {"claim_id": claim_id, "turns": "-", "tools": "-", "errors": "-", "cost": None, "secs": "-"}
        if store.load_decision(claim_id) is None or args.force:
            print(f"\n[{n}/{len(ids)}] ", end="")
            started = time.monotonic()
            try:
                run = asyncio.run(run_review(claim_id))
                row.update(turns=run["turns"], tools=len(run["tools"]), errors=run["errors"],
                           cost=run["cost_usd"], status=run["subtype"])
            except Exception as exc:                # one bad claim must not stop the batch
                print(f"    review failed: {type(exc).__name__}: {exc}")
                row["status"] = f"failed: {type(exc).__name__}"
            row["secs"] = f"{time.monotonic() - started:.0f}"
        rows.append(row)

    results.mkdir(parents=True, exist_ok=True)
    lines = ["# Batch results", "",
             f"Source: `{source.name}` - model: `{config.MODEL}` - generated by "
             "`python -m claim_reviewer.cli batch` (not edited by hand).", "",
             "| Claim | Employee | Decision | USD | Escalate to | Flags | Policy refs | Turns | Tool calls | "
             "Errors recovered | Cost USD | Seconds |",
             "| --- | --- | --- | ---: | --- | --- | --- | ---: | ---: | ---: | ---: | ---: |"]
    costs = []
    print(f"\n{'claim':<12} {'decision':<11} {'usd':>8}  {'escalate':<18} {'turns':>5} {'cost':>8}")
    for row in rows:
        claim_id = row["claim_id"]
        decision = store.load_decision(claim_id)
        cost = f"{row['cost']:.4f}" if row["cost"] is not None else "-"
        if row["cost"] is not None:
            costs.append(row["cost"])
        if decision is None:
            lines.append(f"| {claim_id} | | NO DECISION ({row.get('status')}) | | | | | {row['turns']} | "
                         f"{row['tools']} | {row['errors']} | {cost} | {row['secs']} |")
            print(f"{claim_id:<12} {'NO DECISION':<11}")
            continue
        for suffix in (".json", ".reply.md"):
            shutil.copy2(config.OUTBOX / f"{claim_id}{suffix}", results / f"{claim_id}{suffix}")
        employee = store.load_claim(claim_id)["employee"]
        lines.append(f"| {claim_id} | {employee} | {decision['decision']} | {decision['approved_amount_usd']:.2f} | "
                     f"{decision['escalate_to']} | {', '.join(decision['flags']) or '-'} | "
                     f"{', '.join(decision['policy_refs'])} | {row['turns']} | {row['tools']} | {row['errors']} | "
                     f"{cost} | {row['secs']} |")
        print(f"{claim_id:<12} {decision['decision']:<11} {decision['approved_amount_usd']:>8.2f}  "
              f"{decision['escalate_to']:<18} {row['turns']:>5} {cost:>8}")
    if costs:
        lines += ["", f"Claims reviewed in this run: {len(costs)}. Total cost: ${sum(costs):.4f}. "
                      f"Average per claim: ${sum(costs) / len(costs):.4f}."]
    (results / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\nCopied decisions and drafts to {rel(results)}/ and wrote {rel(results / 'summary.md')}")
    return 0


def cmd_score(args: argparse.Namespace) -> int:
    """Check results/ on its own: seven valid fields, the reply rules, and the outcomes worked out
    by hand from the policy (docs/expected_outcomes.json). Needs no model."""
    expected = json.loads((config.ROOT / "docs" / "expected_outcomes.json").read_text(encoding="utf-8"))
    claims = {c["id"]: c for c in json.loads(config.SAMPLE_CLAIMS.read_text(encoding="utf-8"))}
    employees, fx = policy.load_employees(), policy.load_fx()
    files = sorted(p for p in Path(args.results_dir).glob("*.json"))
    if not files:
        return fail(f"no decisions in {args.results_dir}/. Run `batch` first.")
    fields = ("decision", "approved_amount_usd", "flags", "escalate_to", "policy_refs")
    matched = total = 0
    print(f"{'claim':<10} {'7 fields':<9} {'reply rules':<12} {'vs policy (by hand)':<20} notes")
    for path in files:
        record = json.loads(path.read_text(encoding="utf-8"))
        claim_id = record.get("claim_id", path.stem)
        notes = []
        missing = [f for f in ("claim_id", "decision", "approved_amount_usd", "policy_refs", "flags",
                               "reply_to_employee", "escalate_to") if f not in record]
        valid = not missing and record["decision"] in policy.DECISIONS and \
            record["escalate_to"] in policy.ESCALATION_TARGETS and set(record["flags"]) <= set(policy.FLAGS) and \
            round(record["approved_amount_usd"], 2) == record["approved_amount_usd"]
        if missing:
            notes.append(f"missing {missing}")
        claim = claims.get(claim_id)
        reply_ok = "-"
        if claim:
            if record.get("approved_amount_usd", 0) > policy.to_usd(claim["amount"], claim["currency"], fx):
                notes.append("amount above claimed")
                valid = False
            problems = check_reply(record.get("reply_to_employee", ""), claim, {"flags": record.get("flags", [])}, employees)
            reply_ok = "ok" if not problems else "BROKEN"
            notes += problems
        score = "-"
        if claim_id in expected:
            want = expected[claim_id]
            hits = [f for f in fields if (set(record.get(f) or []) == set(want[f]) if isinstance(want[f], list)
                                          else record.get(f) == want[f])]
            matched += len(hits)
            total += len(fields)
            score = f"{len(hits)}/{len(fields)}"
            notes += [f"{f}: got {record.get(f)}, expected {want[f]}" for f in fields if f not in hits]
        print(f"{claim_id:<10} {'ok' if valid else 'INVALID':<9} {reply_ok:<12} {score:<20} {'; '.join(notes)[:150]}")
    if total:
        print(f"\nFields matching the hand-worked policy outcomes: {matched}/{total}")
    return 0


def cmd_reset(args: argparse.Namespace) -> int:
    if not args.yes:
        return fail(f"this deletes {rel(config.WORKSPACE)} (inbox, outbox, sessions, audit log). "
                    "Run again with --yes to confirm. results/ is not touched.")
    if config.WORKSPACE.exists():
        shutil.rmtree(config.WORKSPACE)
    config.ensure_dirs()
    print(f"Workspace reset: {rel(config.WORKSPACE)}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m claim_reviewer.cli",
                                     description="Expense claim review assistant (recommendations only).")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("submit", help="enter a new claim (saved as one file in the inbox)")
    p.add_argument("--json", help="read the claim from a JSON file instead of asking")
    p.add_argument("--review", action="store_true", help="review it right away")
    p.set_defaults(func=cmd_submit)
    p = sub.add_parser("review", help="let the agent review a claim")
    p.add_argument("claim_id")
    p.add_argument("--fresh", action="store_true", help="start a new review even if one exists")
    p.set_defaults(func=cmd_review)
    p = sub.add_parser("chat", help="follow-up conversation about a reviewed claim")
    p.add_argument("claim_id")
    p.set_defaults(func=cmd_chat)
    p = sub.add_parser("ask", help="one follow-up question")
    p.add_argument("claim_id")
    p.add_argument("question")
    p.set_defaults(func=cmd_ask)
    for name, func, help_text in (("show", cmd_show, "show a claim and its decision"),
                                  ("trace", cmd_trace, "show the tool calls made for a claim")):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("claim_id")
        p.set_defaults(func=func)
    p = sub.add_parser("list", help="list every claim")
    p.set_defaults(func=cmd_list)
    p = sub.add_parser("batch", help="review every claim in a file and copy the results")
    p.add_argument("--file", default=str(config.SAMPLE_CLAIMS))
    p.add_argument("--results-dir", default=str(config.RESULTS))
    p.add_argument("--force", action="store_true", help="re-review claims that already have a decision")
    p.set_defaults(func=cmd_batch)
    p = sub.add_parser("score", help="check results/ against the seven fields, reply rules and the policy")
    p.add_argument("--results-dir", default=str(config.RESULTS))
    p.set_defaults(func=cmd_score)
    p = sub.add_parser("reset-workspace", help="delete workspace/ (inbox, outbox, sessions, audit)")
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=cmd_reset)
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except KeyboardInterrupt:
        return fail("interrupted")
    except Exception as exc:                       # e.g. bad credentials: say so plainly
        return fail(f"{type(exc).__name__}: {exc}\nCheck .env (see .env.example) and try again.")


if __name__ == "__main__":
    sys.exit(main())
