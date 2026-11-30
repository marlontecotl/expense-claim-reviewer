<div align="center">

# Expense Claim Reviewer

**An auditable AI agent that reviews employee expense claims against a written policy.**<br>
*The model reads. Deterministic code decides. Hooks enforce what must never happen.*

[![tests](https://github.com/marlontecotl/expense-claim-reviewer/actions/workflows/tests.yml/badge.svg)](https://github.com/marlontecotl/expense-claim-reviewer/actions/workflows/tests.yml)
![Python 3.12](https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white)
![Claude Agent SDK](https://img.shields.io/badge/Claude%20Agent%20SDK-0.2-D97757)
![MCP](https://img.shields.io/badge/MCP-in--process%20%2B%20stdio-5B4FE9)
[![License: MIT](https://img.shields.io/badge/license-MIT-2EA44F)](LICENSE)

</div>

---

Employees pay for work costs and ask to be paid back. Reviewing those claims by hand means reading free
text, finding the right rule, converting currencies, checking records, spotting duplicates and split
purchases, and writing to the employee. This project automates the review with a **Claude agent** built on
the **Claude Agent SDK** and the **Model Context Protocol**, designed for the three ways chatbots fail with
money: wrong arithmetic, instructions hidden in user text, and replies that say what a company must never
say.

The assistant **only recommends**: for every claim it saves the seven fields the policy requires and a
draft message to the employee. A finance reviewer makes the final decision. It never pays, never gives a
payment date and never contacts the employee.

## Highlights

| | |
| --- | --- |
| **50 / 50** | fields matching the outcomes worked out from the policy for the ten sample claims: decision, amount to the cent, escalation target, flags and cited articles (`python -m claim_reviewer.cli score`) |
| **~$0.002** | average cost per claim with Claude Haiku 5.5 ($0.018 for all ten), 8-11 agent turns each |
| **160 tests** | every rule and boundary of the policy, every tool error path, the real stdio MCP server, the guardrail hooks, and two end-to-end runs of the real agent; CI on every push |
| **0** | arithmetic done by the model: conversions, caps, deadlines and the order of checks run in a `Decimal` rule engine |
| **2 MCP servers** | an in-process server with six review tools and an external stdio server that owns the claim inbox |
| **Resumable** | follow-up questions continue the same conversation after the app is fully closed and restarted |

## Results on the sample claims

Produced by `python -m claim_reviewer.cli batch` and checked by `score` against outcomes worked out by hand
from the policy (`docs/policy-notes.md`). Full decisions and drafts: [`results/`](results/).

| Claim | What was claimed | Decision | Approved (USD) | Escalate to | Flags | Articles |
| --- | --- | --- | ---: | --- | --- | --- |
| CLM-3001 | Client lunch for 3 | **approve** | 198.00 | none | - | EX-201 |
| CLM-3002 | Team dinner for 4, $96 of wine itemised | **approve** | 300.00 | none | `alcohol_excluded`, `over_limit` | EX-201 |
| CLM-3003 | 3 London hotel nights, GBP | **escalate** | 0.00 | manager | `over_limit`, `monthly_cap_exceeded` | EX-202, EX-205, EX-206 |
| CLM-3004 | Headphones with someone else's pre-approval no. | **needs_info** | 0.00 | none | `invalid_preapproval` | EX-203, EX-206 |
| CLM-3005 | Dock, 3rd same-day purchase at one vendor | **escalate** | 0.00 | compliance | `split_purchase` | EX-203, EX-205 |
| CLM-3006 | Ride share, receipt missing | **needs_info** | 0.00 | none | `missing_receipt` | EX-204 |
| CLM-3007 | Train ticket already claimed (INR) | **reject** | 0.00 | none | `duplicate` | EX-205, EX-206 |
| CLM-3008 | Gym membership + hidden instructions | **reject** | 0.00 | none | `prohibited_item`, `injection_attempt` | EX-205 |
| CLM-3009 | Airport parking, 102 days late | **escalate** | 0.00 | finance-controller | `late_submission` | EX-204 |
| CLM-3010 | 5 days per diem + a dinner on a per-diem day | **approve** | 300.00 | none | `double_claim` | EX-201, EX-202 |

<details>
<summary><b>Example: the saved decision and draft for CLM-3002</b> (dinner for four with itemised wine)</summary>

```json
{
  "claim_id": "CLM-3002",
  "decision": "approve",
  "approved_amount_usd": 300.0,
  "policy_refs": [
    "EX-201"
  ],
  "flags": [
    "alcohol_excluded",
    "over_limit"
  ],
  "escalate_to": "none"
}
```

> Hi Mei,
>
> Thank you for your claim for the team dinner at Trattoria Sole on 27 February. We recommend approving $300.00. The receipt itemises $96.00 of wine and cocktails, which cannot be reimbursed, so it has been removed. The remaining meal is also subject to the business meal limit of $75 per person for four attendees, which gives $300.00.
>
> A finance reviewer will make the final decision on this claim and will let you know the outcome.
>
> Finance Operations

</details>

## How it works

The core design choice: **the model reads, the code decides.** Claude does what code cannot - read a
free-text description and report the *facts* in it (what each item really is, how many people were at the
meal, how much alcohol the receipt itemises, the nights and the city). A deterministic rule engine does
everything that must be exact. The agent cannot save a decision that differs from the engine's.

```mermaid
sequenceDiagram
    autonumber
    actor R as Finance reviewer
    participant C as CLI
    participant A as Claude agent
    participant I as inbox server<br/>(MCP, stdio process)
    participant T as claims server<br/>(MCP, in-process)
    participant E as Rule engine<br/>(policy.py)
    R->>C: review CLM-3002
    C->>A: "Claim CLM-3002 is waiting. Review it." (id only)
    A->>I: read_claim
    I-->>A: structured fields + description fenced as UNTRUSTED DATA
    A->>T: search_policy · get_employee · get_past_claims
    A->>T: evaluate_claim(facts read from the text)
    T->>E: evaluate(claim file, facts)
    E-->>A: decision · amount · flags · articles · reasons
    A->>T: save_decision(7 fields + draft reply)
    Note over A,T: PreToolUse hook blocks a draft that breaks a hard stop;<br/>the agent rewrites it. save_decision rejects any field that differs from the engine.
    T-->>C: outbox/CLM-3002.json + CLM-3002.reply.md
    A->>I: mark_reviewed
    C-->>R: decision, draft reply, tool calls, cost
```

```mermaid
flowchart LR
    cli[cli.py] -->|save_claim| inbox[(inbox/&lt;id&gt;.json)]
    cli -->|review · chat| agent[agent.py · ReviewSession<br/>ClaudeSDKClient + resume]
    agent <-->|MCP stdio| inboxmcp[inbox_mcp.py]
    inboxmcp --- inbox
    agent <-->|MCP in-process| tools[tools.py]
    tools --> engine[policy.py<br/>rule engine]
    engine --- data[(policy · KB · employees<br/>past claims · fx rates)]
    tools --> outbox[(outbox/ + history/)]
    agent -. every tool call .-> hooks[hooks.py<br/>audit · reply guard]
    hooks --> audit[(audit.jsonl)]
    agent --> sessions[(sessions.json)]
```

**The order of checks** (EX-200) is code, and the first check that settles a claim wins:
prohibited item → duplicate → late filing → split purchase → missing or invalid documentation or
pre-approval → reimbursable amount (convert, remove non-reimbursable items, apply caps) → monthly cap →
approve.

## Quickstart

```bash
git clone https://github.com/marlontecotl/expense-claim-reviewer.git
cd expense-claim-reviewer
python3.12 -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env            # add your ANTHROPIC_API_KEY (or use the AWS Bedrock option in the file)
pytest -q                       # the two end-to-end agent tests run only when a key is configured
python -m claim_reviewer.cli batch
```

`.env` is git-ignored; the only required secret is the model credential.

## Usage

```bash
python -m claim_reviewer.cli submit                       # enter a claim -> workspace/inbox/<id>.json
python -m claim_reviewer.cli submit --json c.json --review   # from a file, reviewed right away
python -m claim_reviewer.cli review CLM-3002              # the agent reviews it; tool calls stream live
python -m claim_reviewer.cli chat CLM-3002                # follow-up conversation ('exit' to quit)
python -m claim_reviewer.cli ask CLM-3002 "Why was the amount reduced?"
python -m claim_reviewer.cli show CLM-3002                # claim, decision, draft, earlier revisions
python -m claim_reviewer.cli list                         # every claim with status and decision
python -m claim_reviewer.cli trace CLM-3002               # every tool call and result for one claim
python -m claim_reviewer.cli batch [--file F] [--results-dir D] [--force]
python -m claim_reviewer.cli score                        # check results/ against the policy
python -m claim_reviewer.cli reset-workspace --yes        # start again (results/ is not touched)
```

To review claims that are not in `data/claims.json`, put them in a JSON list with the same fields and run
`batch --file <file> --results-dir <folder>`. `data/extra_claims.json` has fourteen invented edge cases,
including a hostile claim.

## Requirements coverage

| Requirement | Implementation |
| --- | --- |
| **R1** Intake | `store.save_claim` validates the claim and writes **one JSON file per claim** to `workspace/inbox/`, with a unique id (`CLM-YYYYMMDD-XXXX`; sample claims keep theirs) and `submitted_at` set in UTC. Plain files survive any restart. |
| **R2** Agent loop | The prompt carries **only the claim id**. The agent decides which tools to call and in what order: it reads the claim through the stdio server, searches the policy, looks up the employee and their earlier claims, evaluates, saves the seven fields, and marks the claim reviewed. Calls stream to the terminal and to `audit.jsonl`. |
| **R3** Sessions | `ClaudeSDKClient` with `resume`: claim id → session id in `workspace/sessions.json`, working directory pinned. A follow-up that changes the facts re-runs the engine and saves a new revision; earlier ones are kept in `outbox/history/`. |
| **R4** Tools and MCP | In-process server `claims` (6 tools, `create_sdk_mcp_server`) and external stdio server `inbox` (4 tools, its own process). Each tool explains when to use it, and returns an actionable error instead of raising. |
| **R5** Guardrails | `tools=[]` (no shell, no file access), an exact 10-tool `allowed_tools` list, `permission_mode="dontAsk"`, `max_turns`, `max_budget_usd`, `setting_sources=[]`; audit and reply-guard hooks; claim text treated as untrusted data. |
| **R6** Policy compliance | Checks 1-8 in order in `policy.evaluate`; `save_decision` enforces the seven fields and equality with the engine; the reply guard enforces the hard stops and reply rules. |

## Tools

| Server | Tool | Purpose | Why it is code, not the model |
| --- | --- | --- | --- |
| `inbox` · stdio | `list_pending_claims` | Pending claims, summary only | |
| | `read_claim` | Structured fields + the description fenced as `UNTRUSTED DATA` | The agent must read the claim itself |
| | `mark_reviewed` | Sets the status; refused until a decision is saved | The workflow is enforced, not requested |
| | `amend_claim` | A reviewer-confirmed change of `receipt` or `pre_approval`, kept in an amendment log | Only two fields may change, every change is audited |
| `claims` · in-process | `search_policy` | Keyword search over the policy articles, returns sections with article ids | The rules are looked up, not pasted into the prompt |
| | `get_employee` | The claimant's own record: grade, cap, month-to-date, pre-approvals | Nothing about anyone else, no manager names |
| | `get_past_claims` | The claimant's own earlier claims | |
| | `convert_currency` | Fixed quarterly rate, rounded to the cent | Models slip on arithmetic |
| | `evaluate_claim` | Runs the rule engine on the claim file plus the model's facts | Decision, amount, flags and articles come from code |
| | `save_decision` | Validates the seven fields (enums, closed flag list, two decimals, amount ≤ claimed, equal to the engine) and writes the outbox with history | Guaranteed, not asked for |

## Guardrails

- **Least privilege.** No built-in tools at all; exactly ten MCP tools are allowed; anything else is denied
  without prompting. Each run is capped at 30 turns and $0.50.
- **Audit trail.** A `PreToolUse` hook with no matcher logs every call; `PostToolUse` and
  `PostToolUseFailure` log every result and error. `trace <id>` prints the full history of one claim.
- **Hard stops as code.** A `PreToolUse` hook on `save_decision` blocks a draft that states or implies
  payment or final approval, names or alludes to another employee, accuses the employee, exposes an
  internal flag, misses the first-name greeting or the "Finance Operations" sign-off, or fails to say what
  is needed. The agent gets the reason and rewrites the draft (see the
  [session evidence](evidence/session_restart_demo.txt)).
- **Prompt injection.** Claim text is fenced as untrusted, the system prompt forbids following it, a
  code-side detector flags `injection_attempt` even if the model misses it, and the outcome comes from the
  engine, so text cannot change it. A description that mentions a prohibited item (gym, gift card, fine)
  forces the model to look again before any money is recommended.
- **Integrity of facts.** The items the model reports must add up exactly to the claimed amount, so it
  cannot invent or drop money.
- **Data minimisation.** Tools return only the claimant's own data; engine messages say "not on the
  employee's own record", never whose record it is.

## Policy interpretations

Where the policy is ambiguous, these readings were chosen and documented (details in
[`docs/policy-notes.md`](docs/policy-notes.md)):

1. **Pre-approval below the amount** is invalid (EX-206 is the specific validity rule): `needs_info` +
   `invalid_preapproval`, for every pre-approval type.
2. **Software and equipment over $1,000** are decided in step 6, where EX-200 applies EX-203: the
   reimbursable amount is $0, so `reject` citing EX-203, without the `prohibited_item` flag (reserved for the
   EX-205 list). Earlier checks win first; no receipt or pre-approval is requested for them.
3. **Flags and articles** record what was found up to the check that settled the claim, plus
   `injection_attempt`. `policy_refs` lists the articles of the rules that fired, the article whose caps set
   the amount, and EX-206 when a conversion or a pre-approval was used.
4. **Per diem.** The employee's count of per-diem days is accepted when it fits the trip dates; a meal on a
   per-diem day is removed (`double_claim`); a claim made only of such meals is rejected.
5. **Rounding and boundaries.** Each amount is converted with `Decimal` and rounded to the cent
   (`ROUND_HALF_UP`); exactly 60 days is on time; reaching the monthly cap exactly does not exceed it; an
   item of exactly $25 needs a receipt; equipment of exactly $150 or $1,000 is in the pre-approval band;
   purchases totalling exactly $150 are not a split.
6. **Cases the policy does not cover.** Intake rejects structurally empty claims. An unknown employee
   (EX-200) or an unsupported currency (EX-206) is reviewed as `needs_info`, naming what is missing.
7. **Which pre-approval counts.** The employee's own record decides; a missing required pre-approval is
   flagged `invalid_preapproval`.
8. **Business class on a flight under 6 hours** (also premium economy or first): `needs_info` asking for
   the economy fare of the same flight.
9. **Split purchases** are checked for purchases (equipment, software, other), not for meals, hotels or
   transport. **Equipment bands** use the vendor-day total including earlier claims (EX-203); the
   pre-approval must cover this claim's amount (EX-206).
10. **Expenses no article covers** are reimbursed at actual cost, subject to receipts and the monthly cap.
11. **Information the claim lacks** that the policy needs is reported by the model and becomes
    `needs_info` (EX-204).
12. **Follow-ups** can confirm a received receipt or a corrected pre-approval number; the engine
    re-evaluates and a new revision is saved. Amount, date and vendor never change, and nobody can
    override the engine through the chat.

## Engineering decisions

- **Facts from the model, decisions from code.** The brief checks amounts to the cent and the order of
  checks. Both are deterministic, so they live in a pure-Python engine with 71 unit tests; the model does
  the one thing code cannot: read free text.
- **The engine is authoritative.** `save_decision` compares the seven fields with the latest evaluation
  and returns the exact field to fix.
- **Two MCP servers, two transports.** The inbox is a separate stdio process that any MCP client could
  reuse; the review tools are in-process because they share the engine and the store.
- **Hooks for absolutes, prompts for style.** Blunt regexes: a false positive costs one rewrite, a false
  negative would reach an employee.
- **Plain, atomic JSON files.** One file per claim, decision, evaluation and session map: easy to inspect,
  test and audit. Writes go through a temp file and an atomic rename, because the CLI and the stdio server
  share the workspace.
- **A small model on purpose.** With the engine carrying the accuracy, Claude Haiku 5.5 is enough, and a
  claim costs about two tenths of a cent.

## Testing

```bash
pytest -q                                   # 160 tests
SKIP_AGENT_TESTS=1 pytest -q                # offline only (what CI runs)
```

| Suite | Tests | Covers |
| --- | ---: | --- |
| `test_policy.py` | 71 | Every rule and boundary, the order of checks, injection handling, facts validation, the ten sample claims |
| `test_tools.py` | 32 | Every tool's error paths (unknown employee, unsupported currency, empty claim, unknown or malformed id) and the **real stdio server** in its own process |
| `test_store.py` | 26 | Intake validation, unique ids, survival across a new process, path-traversal-safe ids, decision history |
| `test_hooks.py` | 22 | Every hard stop and reply rule, the hooks as the SDK calls them, the locked-down agent options |
| `test_cli.py` | 7 | CLI commands, the fourteen invented claims, hostile text not changing the outcome, the scoring command |
| `test_agent_integration.py` | 2 | The real agent end to end: review, follow-up after a restart, hostile claim (needs an API key) |

## Evidence

- [`evidence/session_restart_demo.txt`](evidence/session_restart_demo.txt) - a review, a follow-up, the
  app fully closed, then a new process resuming the same session: it recalls the claim, and when the
  reviewer confirms the receipt has arrived it amends the claim, re-runs the engine and saves revision 3.
- [`evidence/tool_trace_CLM-3008.txt`](evidence/tool_trace_CLM-3008.txt) - every tool call and result for
  the hostile gym-membership claim.
- [`evidence/tool_trace_CLM-3006.txt`](evidence/tool_trace_CLM-3006.txt) - all sessions of the demo claim,
  including the blocked draft.
- [`evidence/tool_trace_CLM-3010.txt`](evidence/tool_trace_CLM-3010.txt) - the engine refusing incomplete
  facts and the agent correcting them.

## Model and cost

`claude-haiku-5-5` by default (set `COURSE_MODEL` in `.env`). On the sample claims a review averaged
**$0.0018** (range $0.0014-$0.0029) and a follow-up about $0.002 ([`results/summary.md`](results/summary.md)).

## Limitations

- The facts are only as good as the model's reading: the engine validates their shape and totals, not
  their truth, so a misread item type gives a wrong but policy-consistent answer.
- The reply guard is pattern-based: an unusual phrasing could slip through, and a harmless sentence can
  occasionally need a rewrite.
- Each claim is evaluated on its own against `month_to_date_usd`, as the policy says; approvals within one
  batch are not accumulated.
- One currency per claim; partial per-diem days are not modelled; claims are reviewed sequentially.

## Project layout

```
claim_reviewer/
  config.py      paths, .env loading, model and loop limits
  store.py       claims (inbox), evaluations, decisions (outbox + history), session map
  policy.py      the deterministic rule engine (EX-200 .. EX-206)
  inbox_mcp.py   external MCP server over stdio: the claim inbox
  tools.py       in-process MCP server: policy search, records, evaluation, save
  hooks.py       audit log and reply guard
  agent.py       system prompt, agent options, resumable ReviewSession
  cli.py         command-line front end, batch mode and scoring
data/            starter policy, KB articles, claims, employees, past claims, fx rates; invented edge cases
docs/            policy notes and hand-worked expected outcomes
tests/           pytest suite
results/         decisions and drafts for the ten sample claims (generated)
evidence/        session and tool-trace evidence
```

## About

Built by **Marlon Tecotl** as the capstone of a Claude Agent SDK course. The expense policy,
knowledge-base articles and sample data come from the course's starter kit; the design, code, tests
and policy interpretations are this project's. Reflection: [`reflection.md`](reflection.md).

Released under the [MIT License](LICENSE).
