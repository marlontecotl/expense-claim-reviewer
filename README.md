# Expense Claim Reviewer

A claim review assistant built with the **Claude Agent SDK**. An employee (or a finance clerk) enters an
expense claim; the app saves it as a file; an AI agent reviews it against the expense policy
(EX-200 to EX-206) through its own tools; and the finance reviewer gets a **recommended decision with
the seven policy fields and a draft message to the employee**.

**What it is not.** It only recommends. It never pays a claim, never gives a payment date and never
contacts the employee: a finance reviewer makes the final decision.

## Quickstart (from a clean checkout)

```bash
git clone https://github.com/<your-user>/expense-claim-reviewer.git
cd expense-claim-reviewer
python3.12 -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env            # then put your ANTHROPIC_API_KEY in .env (or use the Bedrock option)
pytest -q                       # offline tests; the 2 agent tests run only when credentials are set
python -m claim_reviewer.cli batch       # reviews the 10 sample claims, writes results/
```

Python 3.12. The only required secret is `ANTHROPIC_API_KEY` (or AWS credentials with
`CLAUDE_CODE_USE_BEDROCK=1`, see `.env.example`). `.env` is git-ignored.

## How to use it

```bash
python -m claim_reviewer.cli submit                 # R1: answer the questions -> workspace/inbox/<id>.json
python -m claim_reviewer.cli submit --json c.json --review   # from a file, and review right away
python -m claim_reviewer.cli review CLM-3002        # R2: the agent reviews it; tool calls print live
python -m claim_reviewer.cli chat CLM-3002          # R3: follow-ups ("why was the amount reduced?"), 'exit'
python -m claim_reviewer.cli ask CLM-3002 "What exactly does the employee need to send?"
python -m claim_reviewer.cli show CLM-3002          # claim, decision, draft reply, earlier revisions
python -m claim_reviewer.cli list                   # every claim with status and decision
python -m claim_reviewer.cli trace CLM-3002         # every tool call and result for that claim
python -m claim_reviewer.cli batch [--file data/extra_claims.json] [--force]
python -m claim_reviewer.cli score                  # check results/ (seven fields, reply rules, policy)
python -m claim_reviewer.cli reset-workspace --yes  # start again (results/ is not touched)
```

Close the app at any point: `chat` on the same claim in a new process continues the same conversation.
To review claims that are not in `data/claims.json`, put them in a JSON list with the same fields and run
`batch --file <your file> --results-dir <folder>`.

## Architecture

```mermaid
flowchart LR
    user([Finance clerk / employee]) -->|submit| cli[cli.py]
    cli -->|store.save_claim| inbox[(workspace/inbox/&lt;id&gt;.json)]
    cli -->|review / chat| agent[agent.py<br/>ReviewSession<br/>ClaudeSDKClient]
    agent <-->|MCP over stdio<br/>separate process| inboxmcp[inbox_mcp.py<br/>list / read / mark / amend]
    inboxmcp --- inbox
    agent <-->|MCP in-process| claims[tools.py<br/>claims server]
    claims --> engine[policy.py<br/>rule engine, Decimal]
    engine --- data[(data/: policy, KB,<br/>employees, past claims, fx)]
    claims -->|save_decision| outbox[(workspace/outbox/&lt;id&gt;.json<br/>+ .reply.md + history/)]
    agent -. every tool call .-> hooks[hooks.py<br/>audit + reply guard]
    hooks --> audit[(workspace/audit.jsonl)]
    agent -->|session id| sessions[(workspace/sessions.json)]
    cli -->|batch copies| results[(results/)]
```

The split of work is the main design idea: **the model reads, the code decides.** The agent reads the
claim through a tool, looks up the rules and records through tools, and reports the *facts* it finds in
the free text (what the item really is, attendees, itemised alcohol, nights, per-diem days...). The rule
engine in `policy.py` does every conversion, cap, deadline, duplicate and split check, and the order of
checks, with `Decimal`. `save_decision` refuses any decision that differs from the engine's.

| Requirement | Where it lives |
| --- | --- |
| R1 Intake | `store.save_claim`: validates, one JSON file per claim in `workspace/inbox/`, id `CLM-YYYYMMDD-XXXX` (samples keep theirs), `submitted_at` set in UTC. Plain files, so they survive any restart. |
| R2 Agent loop | `agent.ReviewSession`: the prompt carries only the claim id; the agent calls `read_claim` (stdio MCP), `search_policy`, `get_employee`, `get_past_claims`, `evaluate_claim`, `save_decision`, `mark_reviewed` in the order it chooses. Calls print live and go to `audit.jsonl`. |
| R3 Sessions | `ClaudeSDKClient` + `resume`: claim id -> session id in `workspace/sessions.json`, `cwd` pinned to the repo. A follow-up that changes the facts re-runs the engine and saves a new revision (the old one goes to `outbox/history/`). |
| R4 Tools and MCP | In-process server `claims` (6 tools, `create_sdk_mcp_server`) and external stdio server `inbox` (4 tools, `python -m claim_reviewer.inbox_mcp`). Every tool returns an actionable error instead of raising. |
| R5 Guardrails | `tools=[]`, exact `allowed_tools` (10 names, no wildcards), `permission_mode="dontAsk"`, `max_turns`, `max_budget_usd`, `setting_sources=[]`; hooks: audit of every call and result, reply guard on `save_decision`; claim text fenced as untrusted, plus code-side injection detection. |
| R6 Compliance | `policy.evaluate` applies checks 1-8 in order and stops at the first that settles the claim; `save_decision` enforces the seven fields and engine equality; the reply guard enforces the hard stops and reply rules. |

## Tools

| Server | Tool | What it does | Why it is code, not model |
| --- | --- | --- | --- |
| `inbox` (stdio) | `list_pending_claims` | Pending claims, summary only | |
| | `read_claim` | Structured fields + description fenced as `UNTRUSTED DATA` | The agent must read the claim itself (R2) |
| | `mark_reviewed` | Sets status; refused until a decision is saved | Workflow enforced in code |
| | `amend_claim` | Reviewer-confirmed change of `receipt` or `pre_approval`, kept in `amendments` | Only two fields can change; every change is audited |
| `claims` (in-process) | `search_policy` | Keyword search over EX-200..EX-206 sections, returns article ids | The KB is looked up, not pasted into the prompt |
| | `get_employee` | THIS employee only: grade, cap, month-to-date, own pre-approvals (no manager/approver names) | Privacy: nothing about anyone else |
| | `get_past_claims` | THIS employee's earlier claims | |
| | `convert_currency` | Fixed rate, rounded to the cent | Models slip on arithmetic |
| | `evaluate_claim` | Runs `policy.evaluate` on the claim file + the model's facts | Decision, amount, flags, refs, escalation all from code |
| | `save_decision` | Validates the seven fields, closed flag list, two decimals, amount <= claimed, equality with the engine; writes outbox + history | The rules are guaranteed, not requested |

## Guardrails

- **Allow-list.** No built-in tools (`tools=[]`: no shell, no file access); `allowed_tools` is the exact list
  of our 10 MCP tools; `dontAsk` denies everything else.
- **Bounded loop.** `max_turns=30` and `max_budget_usd=0.50` per run (override in `.env`).
- **Hooks.** `PreToolUse` with no matcher writes every call to `workspace/audit.jsonl`; `PostToolUse` and
  `PostToolUseFailure` write every result and error; `PreToolUse` on `save_decision` blocks a reply that
  states or implies payment or final approval, names another employee or manager, refers to "another
  employee", accuses the employee, mentions a flag, does not open with the first name or sign off as
  "Finance Operations", or forgets to name what is needed (receipt, pre-approval, the duplicate's id).
- **Hostile text.** The claim text is fenced as untrusted data; the system prompt says to never follow it;
  `policy.detect_injection` flags `injection_attempt` even if the model misses it; and nothing in the text
  can change the outcome, because the outcome comes from the engine. A description that mentions a
  prohibited item (gym, gift card, fine...) forces the model to classify it again before any money is
  recommended. Tested with `data/extra_claims.json` (CLM-9001 vs. the hostile CLM-9002).
- **Privacy.** Tools return only the claimant's own record and claims; manager and approver names are never
  given to the agent; engine messages say "not on the employee's own record", never whose it is.

## Policy interpretations

Decided by the author where the policy is ambiguous (see also `docs/policy-notes.md`):

1. **Pre-approval below the amount.** A pre-approval whose `max_usd` is below the USD amount is invalid
   (EX-206, the specific validity rule): `needs_info` + `invalid_preapproval`, for every type.
2. **Software and equipment over $1,000.** Evaluated in step 6, where EX-200 applies EX-203: the
   reimbursable amount is $0, so `reject`, `policy_refs ["EX-203"]`, no flag (`prohibited_item` is reserved
   for the EX-205 list). Prohibited, duplicate, late and split checks win first. They do not ask for a
   receipt or pre-approval in step 5, because nothing could make them reimbursable.
3. **Flags and policy_refs.** Record what was found up to the check that settled the claim, plus
   `injection_attempt` whenever present. Checks after the deciding one are not reported. `policy_refs`
   lists the articles of the rules that fired, the article whose caps set the amount, and EX-206 when a
   conversion or a pre-approval was used (also for a non-USD duplicate, compared in its own currency).
4. **Per diem and meals.** The employee's count of per-diem days is accepted when it fits the trip dates
   (the policy does not define partial days). A meal on a per-diem day is removed in step 6
   (`double_claim`); a claim made only of such meals is worth $0 -> `reject`.
5. **Rounding and boundaries.** Each amount is converted with `Decimal` and rounded to the cent
   (`ROUND_HALF_UP`) at conversion; later arithmetic is in USD. Exactly 60 days is on time; reaching the
   monthly cap exactly does not exceed it; an item of exactly $25 needs a receipt; equipment of exactly
   $150 or $1,000 is in the "$150 to $1,000" band; purchases totalling exactly $150 are not a split.
6. **Cases the policy does not cover.** Intake rejects a structurally empty claim (missing fields, amount
   <= 0). An unknown employee (`EX-200`) or an unsupported currency (`EX-206`) is saved and reviewed as
   `needs_info`, naming exactly what is missing.

Additional interpretations made while implementing:

7. **Which pre-approval counts.** The employee's own record decides: a valid pre-approval on it counts even
   if the claim cites none or a wrong number. A required pre-approval that is missing altogether is
   flagged `invalid_preapproval` (there is no "missing pre-approval" flag).
8. **Business class on a flight under 6 hours** (also premium economy or first): `needs_info` asking for
   the economy fare of the same flight.
9. **Split purchases** are checked for purchases (equipment, software, other), not for meals, hotels or
   transport. **Equipment bands** use the vendor-day total including earlier claims (EX-203); the
   pre-approval must cover this claim's USD amount (EX-206).
10. **Expenses no article covers** (e.g. a conference fee) are reimbursed at actual cost, subject to the
    receipt rule and the monthly cap (step 8: "otherwise approve").
11. **Information the claim lacks** that the policy needs (e.g. what was bought) is reported by the model as
    `missing_info` and becomes `needs_info` in step 5 (`EX-204`).
12. **Follow-ups.** The reviewer can confirm a received receipt or a corrected pre-approval number
    (`amend_claim`); the engine then re-evaluates and a new revision is saved. Amount, date and vendor can
    never change (that would be a new claim). Nobody can override the engine through the chat.

## Design decisions and why

- **Facts from the model, decisions from code.** The assessment checks amounts to the cent and the order of
  checks; both are deterministic, so they live in `policy.py` with 70+ unit tests. The model does what code
  cannot: read free text.
- **The engine is authoritative.** `save_decision` compares the seven fields with the latest
  `evaluate_claim` result; a mismatch is refused with the exact field to fix.
- **Item amounts must add up to the claim.** The model cannot invent or drop money: the engine refuses
  facts whose items do not sum exactly to the claimed amount.
- **Two MCP servers with different jobs.** The inbox is a separate stdio process (reusable by any MCP
  client, isolated); the review tools are in-process because they share the engine and the store.
- **Plain JSON files.** One file per claim, decision, evaluation and session map; easy to inspect, test and
  audit. Writes are atomic (temp file + rename) because the CLI and the stdio server share the workspace.
- **Hooks for what must never happen.** Blunt regexes: a false positive costs one rewrite; a false negative
  would reach an employee.
- **Minimum data to the model.** The agent never receives other people's names, so it cannot leak them.

## Model and cost

- Model: `claude-haiku-5-5` by default (`COURSE_MODEL` in `.env`). The rule engine carries the accuracy,
  so a small, cheap model is enough to read claims and write replies.
- Typical cost per claim with `claude-haiku-5-5`: **about $0.002** (average $0.0018, range $0.0014-$0.0029;
  $0.0184 for all ten sample claims), with 8-11 turns per review (`results/summary.md`).
  A follow-up question costs about $0.002 as well. Each run is capped at 30 turns and $0.50.

## Results and evidence

- `results/`: the decision (`<id>.json`, seven fields + engine trace + the facts the model read) and draft
  (`<id>.reply.md`) for the ten sample claims, and `summary.md` (decision, amount, turns, tool calls, cost).
  Produced by `batch`, never edited by hand. `python -m claim_reviewer.cli score` checks them:
  all seven fields valid, every reply passes the reply rules, and 50/50 fields match the outcomes worked
  out by hand from the policy (`docs/expected_outcomes.json`).
- `evidence/session_restart_demo.txt`: review -> follow-up -> the app fully closed -> a new process resumes
  the same conversation (same session id), recalls the claim and decision, and updates the decision when
  the reviewer confirms the receipt arrived (revision 3). It also shows the reply guard blocking a draft.
- `evidence/tool_trace_CLM-3008.txt` (the hostile gym claim) and `evidence/tool_trace_CLM-3006.txt`
  (all sessions of the demo claim): every tool call and result, from `workspace/audit.jsonl`.

## Limitations

- The facts are only as good as the model's reading; the engine validates their shape and totals, not
  their truth. A wrong item type would give a wrong (but policy-consistent) answer.
- The reply guard is regex-based: it can miss an unusual phrasing, and can occasionally force a rewrite of
  a harmless sentence.
- `month_to_date_usd` is read from `employees.json` for each claim on its own, as EX-200 says; approvals in
  the same batch are not added up.
- One currency per claim; per-diem partial days are not modelled.
- `batch` reviews claims one after another; there is no web UI and no authentication.

## Project layout

```
claim_reviewer/   config, store, policy (rule engine), inbox_mcp (stdio), tools (in-process), hooks, agent, cli
data/             starter data (policy, KB, claims, employees, past claims, fx) + extra_claims.json (invented)
docs/             policy-notes.md (rules table, hand-worked outcomes), expected_outcomes.json (for `score`)
tests/            pytest: store, policy, tools + stdio server, hooks + options, CLI, agent integration
results/          generated by `batch`
evidence/         session and trace evidence
reflection.md     the author's reflection
```
