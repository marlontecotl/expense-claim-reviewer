# Reflection

## 1. Which of your results are you least sure of, and why?

**CLM-3010** (Berlin offsite, 15-19 February). I recommend $300.00: five days of per diem at $60, with the
$49.50 hotel dinner on 17 February removed because that day is already covered (`double_claim`). The
arithmetic is not what worries me; the day count is. EX-202 pays $60 "per full day away overnight", and
15 to 19 February is five calendar days but only four nights. If arrival and departure days are not
"full days", the right amount is $240 or even $180. The policy does not define a partial day, so I
accepted the employee's count when it fits the trip dates and wrote that down as an interpretation. A
finance reviewer could reasonably disagree.

My second doubt is `policy_refs`. The policy asks for "the article IDs actually used", and I chose to
include EX-206 whenever a conversion or a pre-approval was used, so the INR duplicate (CLM-3007) cites
EX-205 and EX-206. It is defensible, because EX-206 says duplicates are compared in the claim's own
currency, but a stricter grader might expect EX-205 alone.

## 2. Name one thing you enforce in code that you first tried to enforce in the prompt. What happened?

The reply hard stops. The system prompt tells the agent never to state or imply that a claim is paid or
will be paid. That was not enough: in a follow-up on CLM-3006, after the reviewer confirmed the receipt,
Claude Haiku's draft said the ride "is reimbursed", which an employee would read as a promise of payment.
A `PreToolUse` hook on `save_decision` blocked it, sent the reason back, and the agent rewrote it as
"covered at actual cost" (see `evidence/session_restart_demo.txt`). Amounts, caps and the order of checks
were never left to the prompt at all, and the engine refuses facts that do not add up (it caught a
missing attendee count on CLM-3010, see
`evidence/tool_trace_CLM-3010.txt`).

Code has its own failure mode. My first guard also blocked the plain word "duplicate", which is exactly
the reason the policy wants the employee to hear, so I narrowed it to internal flag names such as
`split_purchase`. Hard rules belong in code, but they have to be tested against real replies.

## 3. What would you change before letting this tell employees about their claims directly?

- **A person approves every message first.** Today the reply is only a draft; I would add an explicit
  approve/edit step and log who sent what.
- **A real evaluation set.** Ten sample claims and fourteen invented ones are not enough. I would build a
  few hundred labelled claims covering every rule and boundary, score facts extraction separately from
  the engine, and run it on every prompt or model change.
- **Stronger reply checks.** Regexes miss paraphrases. I would add a classifier or an LLM judge for the
  hard stops on top of them, and monitor how often the guard fires.
- **Settle the ambiguities with Finance** (per-diem days, pre-approvals below the amount, software
  rejections) and turn each answer into a test.
- **Production basics.** Authentication, accumulate `month_to_date_usd` across claims approved in the same
  period, and a retention policy for personal data in claim descriptions.
