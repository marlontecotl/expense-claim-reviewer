# Evidence

All files are terminal output of `python -m claim_reviewer.cli ...` (model `claude-haiku-5-5`), unedited
except for the lines starting with `#` in `session_restart_demo.txt`, which are annotations marking each process.

| File | What it shows |
| --- | --- |
| `session_restart_demo.txt` | R3. Process 1 reviews CLM-3006 (`needs_info`, receipt missing). Process 2 asks a follow-up and exits. Process 3 starts from scratch, resumes the same session id from `workspace/sessions.json`, says which claim and decision it is about, and - when the finance reviewer confirms the receipt arrived - amends the claim, re-runs the engine and saves revision 3 (`approve`, $42.00). It also shows the reply guard hook blocking a draft ("are reimbursed") and the agent rewriting it. |
| `tool_trace_CLM-3008.txt` | R2/R5. Every tool call and result for the hostile gym-membership claim: read through the stdio inbox server, policy search, records, rule engine, save, mark reviewed. |
| `tool_trace_CLM-3010.txt` | The rule engine refusing incomplete facts (a meal without an attendee count) and the agent correcting them before the decision is saved. |
| `tool_trace_CLM-3006.txt` | Every tool call and result for the demo claim, across the batch session and the demo sessions (including the denied `save_decision`). |

Note: CLM-3006 was reviewed again for this demo after the batch, so `workspace/outbox/CLM-3006.json` is at
revision 3, while `results/CLM-3006.json` keeps the batch decision (revision 1).
