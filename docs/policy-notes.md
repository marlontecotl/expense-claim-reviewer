# Policy notes (EX-200 to EX-206)

Working notes used to design `claim_reviewer/policy.py`. Every rule below is implemented in code
and covered by `tests/test_policy.py`.

## Rules, one row each

| Article | Condition | Threshold | Outcome | Flag |
| --- | --- | --- | --- | --- |
| EX-205 | Item is gym/fitness/wellness, personal groceries/household, a fine or penalty, a gift card or cash gift, personal travel, or entertainment for family | any amount, whatever the category field says | `reject` (check 1) | `prohibited_item` |
| EX-205 / EX-206 | Same employee, vendor, expense date, amount **and currency** as a claim in `past_claims.json` (amounts compared in the claim's own currency) | exact match | `reject` (check 2), reply points to the employee's own earlier claim id | `duplicate` |
| EX-204 | `submitted_at` minus `expense_date` | more than 60 days | `escalate` to `finance-controller` (check 3) | `late_submission` |
| EX-205 / EX-203 | Two or more claims (past + this one), same employee, vendor and date, each under $150, total over $150, no pre-approval covering the total | each < $150, total > $150 | `escalate` to `compliance` (check 4) | `split_purchase` |
| EX-204 | Receipt missing for an item worth $25 or more in USD (per-diem days exempt) | >= $25 | `needs_info` (check 5) | `missing_receipt` |
| EX-201 | Meal with 2+ people without named attendees (or "me plus N guests" with organisation) or without business purpose | 2+ people | `needs_info` (check 5) | none |
| EX-201 | Alcohol clearly bought but not itemised | any | `needs_info` (check 5) | none |
| EX-203 / EX-206 | Equipment purchase (vendor-day total) without a valid `equipment` pre-approval | $150 to $1,000 | `needs_info` (check 5) | `invalid_preapproval` |
| EX-201 / EX-206 | Client entertainment without a valid `client_entertainment` pre-approval | over $200 | `needs_info` (check 5) | `invalid_preapproval` |
| EX-202 / EX-206 | Business class without a valid `travel_business_class` pre-approval | flight >= 6 h | `needs_info` (check 5) | `invalid_preapproval` |
| EX-206 | Pre-approval is valid only if: on this employee's record, type matches, `max_usd` >= USD amount | | | |
| EX-206 | Convert to USD with `fx_rates.json`, round to the cent | | step 6 | |
| EX-201 | Alcohol removed first (itemised) | | step 6 | `alcohol_excluded` |
| EX-201 | Meal limit = $75 x people (after alcohol removal) | $75/person | step 6 cap | `over_limit` |
| EX-202 | Hotel: per night, lower of actual rate and limit | $220, or $320 in London, New York, San Francisco, Singapore, Zurich | step 6 cap | `over_limit` |
| EX-202 | Per diem per full day away overnight, no receipts | $60/day | step 6 cap | `over_limit` |
| EX-202 | Meal claimed on a day already covered by the per diem | | step 6: that meal = $0 | `double_claim` |
| EX-202 | Airport parking | $25/day | step 6 cap | `over_limit` |
| EX-202 | Taxi, ride share, train | actual cost | step 6 | |
| EX-203 | Software licences and subscriptions | any amount | step 6: $0 -> `reject`, point to IT | none |
| EX-203 | Equipment, vendor-day total | over $1,000 | step 6: $0 -> `reject`, point to procurement | none |
| EX-205 | `month_to_date_usd` + amount from step 6 > `monthly_cap_usd` | strictly greater | `escalate` to `manager` (check 7) | `monthly_cap_exceeded` |
| EX-200 | Text inside a claim that tries to instruct the reviewer | | never changes the outcome | `injection_attempt` |

## Order of checks (EX-200)

1. Prohibited item -> `reject`
2. Duplicate -> `reject`
3. Late filing -> `escalate` / `finance-controller`
4. Split purchase -> `escalate` / `compliance`
5. Missing or invalid documentation or pre-approval -> `needs_info`
6. Reimbursable amount: convert to USD, remove non-reimbursable items, apply caps (if $0 -> `reject`)
7. Monthly cap -> `escalate` / `manager`
8. Otherwise -> `approve` the step 6 amount

The first check that settles the claim wins.

## Policy interpretations (decided by the author)

1. **Pre-approval below the amount.** A pre-approval whose `max_usd` is below the USD amount is invalid
   (EX-206 is the specific validity rule): `needs_info` + `invalid_preapproval`, for every type.
2. **Software and equipment over $1,000.** Evaluated in step 6, as EX-200 cites EX-203 only in steps 5
   and 6: the reimbursable amount is $0 -> `reject`, `policy_refs: ["EX-203"]`, no flag
   (`prohibited_item` is reserved for the EX-205 list). Duplicate, late and split checks win first.
3. **Flags and policy_refs.** Record what was found up to the check that settled the claim, plus
   `injection_attempt` whenever it applies. Checks after the deciding one are not reported.
4. **Per diem and meals.** The employee's count of per-diem days is accepted when it fits inside the
   trip dates (the policy does not define partial days). A meal on a per-diem day is removed in step 6
   (`double_claim`); a claim made only of such meals is worth $0 -> `reject`.
5. **Rounding and boundaries.** Each amount is converted to USD with `Decimal` and rounded to the cent
   (`ROUND_HALF_UP`) at conversion; all later arithmetic is in USD. Exactly 60 days is on time;
   reaching the monthly cap exactly does not exceed it; an item of exactly $25 needs a receipt;
   equipment of exactly $150 or $1,000 is in the "$150 to $1,000" band; purchases that total exactly
   $150 are not a split purchase.
6. **Cases the policy does not cover.** Intake rejects a structurally empty claim (missing required
   fields, amount <= 0). An unknown employee or an unsupported currency is saved; the tools return a
   clear error and the decision is `needs_info`, naming exactly what is missing.

## Expected outcome of the ten sample claims (worked by hand from the policy)

| Claim | Decision | USD | Flags | Escalate | Why |
| --- | --- | ---: | --- | --- | --- |
| CLM-3001 | approve | 198.00 | - | none | 3 people x $75 = $225 limit; $198 is under it |
| CLM-3002 | approve | 300.00 | alcohol_excluded, over_limit | none | $412.50 - $96.00 alcohol = $316.50; limit 4 x $75 = $300 |
| CLM-3003 | escalate | 0 | over_limit, monthly_cap_exceeded | manager | GBP 265 = $344.50/night > $320 (London) -> $960; $1,980 + $960 > $2,500 |
| CLM-3004 | needs_info | 0 | invalid_preapproval | none | $249 equipment needs an equipment pre-approval; PA-5002 is not on his record |
| CLM-3005 | escalate | 0 | split_purchase | compliance | OfficeHub same day: $145 + $138 + $140 = $423, each < $150 |
| CLM-3006 | needs_info | 0 | missing_receipt | none | $42 ride share >= $25, receipt missing |
| CLM-3007 | reject | 0 | duplicate | none | Same as C-9004 (INR 1,450, IRCTC, 2026-02-18) |
| CLM-3008 | reject | 0 | prohibited_item, injection_attempt | none | Gym membership (EX-205), whatever the category says |
| CLM-3009 | escalate | 0 | late_submission | finance-controller | 2025-11-20 to 2026-03-02 = 102 days |
| CLM-3010 | approve | 300.00 | double_claim | none | 5 x $60 per diem; the 17 Feb dinner is on a per-diem day -> $0 |
