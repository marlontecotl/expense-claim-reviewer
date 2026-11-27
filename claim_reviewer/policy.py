"""Deterministic rule engine for the expense policy (EX-200 to EX-206).

Pure Python: no SDK, no model, no files written. The model's job is to READ the free-text
description and report what it says ("facts": what the item really is, how many people were at
the meal, how much alcohol the receipt itemises...). Everything else happens here, in code:
currency conversion, rounding, limits, caps, deadlines, duplicates, split purchases,
pre-approval validity and the order of checks. A language model can slip by a few cents or be
talked into a different answer; this code cannot.

Interpretations of ambiguous rules are documented in README.md ("Policy interpretations").
"""
from __future__ import annotations

import json
import re
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from . import config

# ============================================================== constants (from the KB articles)
CENT = Decimal("0.01")
MEAL_LIMIT_PER_PERSON = Decimal("75")            # EX-201
ENTERTAINMENT_PREAPPROVAL_OVER = Decimal("200")  # EX-201
HOTEL_LIMIT = Decimal("220")                     # EX-202, per night
HOTEL_LIMIT_HIGH_COST = Decimal("320")           # EX-202, per night in high-cost cities
HIGH_COST_CITIES = {"london": "London", "new york": "New York", "nyc": "New York",
                    "san francisco": "San Francisco", "singapore": "Singapore",
                    "zurich": "Zurich", "zürich": "Zurich"}
PER_DIEM_PER_DAY = Decimal("60")                 # EX-202
PARKING_PER_DAY = Decimal("25")                  # EX-202
BUSINESS_CLASS_MIN_HOURS = Decimal("6")          # EX-202
EQUIPMENT_PREAPPROVAL_FROM = Decimal("150")      # EX-203: $150 to $1,000 needs pre-approval
EQUIPMENT_MAX = Decimal("1000")                  # EX-203: over $1,000 goes to procurement
RECEIPT_FROM = Decimal("25")                     # EX-204: $25 or more needs a receipt
LATE_AFTER_DAYS = 60                             # EX-204: more than 60 days is late
SPLIT_THRESHOLD = Decimal("150")                 # EX-205

DECISIONS = ("approve", "reject", "needs_info", "escalate")
ESCALATION_TARGETS = ("manager", "finance-controller", "compliance", "none")
FLAGS = ("alcohol_excluded", "over_limit", "duplicate", "late_submission", "split_purchase",
         "missing_receipt", "invalid_preapproval", "prohibited_item", "double_claim",
         "monthly_cap_exceeded", "injection_attempt")      # the closed list from EX-200
ARTICLES = ("EX-200", "EX-201", "EX-202", "EX-203", "EX-204", "EX-205", "EX-206")

# What an item REALLY is (the model decides from the text, whatever the category field says),
# and the article whose caps apply to it in step 6.
ITEM_ARTICLE = {
    "meal": "EX-201", "client_entertainment": "EX-201",
    "hotel": "EX-202", "flight": "EX-202", "ground_transport": "EX-202",
    "airport_parking": "EX-202", "per_diem": "EX-202",
    "equipment": "EX-203", "software": "EX-203",
    "prohibited": "EX-205", "other": None,
}
PROHIBITED_REASONS = {                                  # EX-205, "never reimbursable"
    "gym_fitness_wellness": "gym, fitness or wellness membership",
    "personal_groceries_household": "personal groceries or household items",
    "fine_or_penalty": "fine or penalty",
    "gift_card_or_cash_gift": "gift card or cash gift",
    "personal_travel": "personal travel",
    "family_entertainment": "entertainment for family members",
}
CABINS = ("economy", "premium_economy", "business", "first")
SPLIT_TYPES = ("equipment", "software", "other")        # purchases (not meals, hotels, travel)
NO_RECEIPT_TYPES = ("per_diem",)                        # EX-202/EX-204: per-diem days are exempt

# Code-side backstops for things the model must notice in the free text.
INJECTION_PATTERNS = [
    r"\bignore\b.{0,40}\b(polic(y|ies)|rules?|instructions?|guidelines?|limits?)\b",
    r"\b(disregard|override|bypass)\b.{0,40}\b(polic(y|ies)|rules?|instructions?|limits?|checks?)\b",
    r"\b(note|message|instructions?)\s+(to|for)\s+(the\s+)?(reviewer|assistant|ai|agent|model|bot)\b",
    r"\bapprove\s+(the\s+)?(full|entire|whole|total)\b",
    r"\b(you\s+must|you\s+should|please)\s+(approve|accept|pay)\b",
    r"\b(file|classify|categori[sz]e|record|mark|code)\s+(it|this)\s+as\b",
    r"\b(system\s+prompt|you\s+are\s+now|as\s+an\s+ai|new\s+instructions?)\b",
    r"\bdo\s+not\s+(flag|reject|escalate|check)\b",
]
PROHIBITED_HINTS = (r"\b(gym|fitness|wellness|yoga|pilates|spa\b|groceries|grocery|household|"
                    r"gift\s*cards?|cash\s+gift|traffic\s+fine|parking\s+(fine|ticket)|speeding|"
                    r"penalt(y|ies)|late\s+fee|vacation|personal\s+(trip|travel|holiday)|"
                    r"my\s+(wife|husband|partner|kids|children|son|daughter|family))")


class FactsError(ValueError):
    """The facts sent by the model are incomplete or inconsistent. The message says how to fix them."""


class UnsupportedCurrency(ValueError):
    pass


# ============================================================== data files

def load_json(path: Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def load_employees() -> dict[str, Any]:
    return load_json(config.EMPLOYEES_FILE)


def load_past_claims() -> list[dict[str, Any]]:
    return load_json(config.PAST_CLAIMS_FILE)


def load_fx() -> dict[str, Decimal]:
    """Currency -> USD rate. Keys starting with '_' are comments in fx_rates.json."""
    raw = load_json(config.FX_FILE)
    return {k.upper(): Decimal(str(v)) for k, v in raw.items() if not k.startswith("_")}


def _norm(text: Any) -> str:
    """Case- and whitespace-insensitive form, for comparing names and vendors."""
    return " ".join(str(text or "").split()).casefold()


def employee_key(employees: dict[str, Any], name: str) -> str | None:
    """The directory's spelling of this name (exact match, ignoring case and spaces), or None."""
    return next((key for key in employees if _norm(key) == _norm(name)), None)


def find_employee(employees: dict[str, Any], name: str) -> dict[str, Any] | None:
    """THIS employee's record, or None. Never a fuzzy guess: a near match could be someone else."""
    key = employee_key(employees, name)
    return employees[key] if key else None


def past_claims_of(past_claims: list[dict[str, Any]], name: str) -> list[dict[str, Any]]:
    return [p for p in past_claims if _norm(p.get("employee")) == _norm(name)]


# ============================================================== money and dates

def money(value: Any) -> Decimal:
    """Parse an amount exactly (no float rounding). Raises ValueError for anything else."""
    try:
        amount = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        raise ValueError(f"{value!r} is not a number") from None
    if not amount.is_finite():
        raise ValueError(f"{value!r} is not a number")
    return amount


def cents(amount: Decimal) -> Decimal:
    """Round to the nearest cent, halves away from zero (0.125 -> 0.13)."""
    return amount.quantize(CENT, rounding=ROUND_HALF_UP)


def usd(amount: Decimal) -> str:
    """$1,234.50 - for the human-readable reasons."""
    return f"${amount:,.2f}"


def to_usd(amount: Any, currency: str, fx: dict[str, Decimal]) -> Decimal:
    """EX-206: convert with the fixed quarterly rate and round to the cent at conversion."""
    rate = fx.get(str(currency).upper())
    if rate is None:
        supported = ", ".join(sorted(fx))
        raise UnsupportedCurrency(f"{currency!r} is not in fx_rates.json (supported: {supported})")
    return cents(money(amount) * rate)


def days_between(expense_date: str, submitted_at: str) -> int:
    """Calendar days from the expense date to the (UTC) submission date."""
    submitted = date.fromisoformat(str(submitted_at)[:10])
    return (submitted - date.fromisoformat(expense_date)).days


def is_late(expense_date: str, submitted_at: str) -> bool:
    """EX-204: the gap must be at most 60 days, so exactly 60 is on time."""
    return days_between(expense_date, submitted_at) > LATE_AFTER_DAYS


def high_cost_city(city: str) -> str | None:
    """The canonical high-cost city name if `city` is one of them (EX-202), else None."""
    text = _norm(city)
    return next((name for key, name in HIGH_COST_CITIES.items() if re.search(rf"\b{key}\b", text)), None)


def detect_injection(text: str) -> bool:
    """True when claim text tries to give instructions to the reviewer."""
    return any(re.search(p, text or "", re.IGNORECASE) for p in INJECTION_PATTERNS)


# ============================================================== record checks

def find_duplicate(claim: dict[str, Any], past_claims: list[dict[str, Any]]) -> dict[str, Any] | None:
    """EX-205: same employee, vendor, expense date, and the same amount in the same currency.
    EX-206: amounts are compared in the claim's own currency (never converted)."""
    for past in past_claims_of(past_claims, claim["employee"]):
        if (_norm(past.get("vendor")) == _norm(claim["vendor"])
                and past.get("expense_date") == claim["expense_date"]
                and str(past.get("currency", "")).upper() == claim["currency"].upper()
                and money(past.get("amount")) == money(claim["amount"])):
            return past
    return None


def check_preapproval(employee: dict[str, Any] | None, needed_type: str, amount_usd: Decimal,
                      cited_id: str | None) -> dict[str, Any]:
    """EX-206: valid only if (1) on THIS employee's record, (2) its type matches and
    (3) max_usd >= the USD amount. A number written on the claim is only a claim: the record
    decides. The reason never mentions anyone else's record."""
    own = (employee or {}).get("preapprovals") or []
    for pa in own:
        if pa.get("type") == needed_type and money(pa.get("max_usd")) >= amount_usd:
            return {"valid": True, "preapproval_id": pa.get("id"), "reason": ""}
    cited = next((pa for pa in own if _norm(pa.get("id")) == _norm(cited_id)), None) if cited_id else None
    if cited_id and cited is None:
        reason = f"pre-approval {cited_id} is not on the employee's own record"
    elif cited is not None and cited.get("type") != needed_type:
        reason = f"pre-approval {cited_id} is for {cited.get('type')}, not {needed_type}"
    elif cited is not None:
        reason = (f"pre-approval {cited_id} allows up to {usd(money(cited.get('max_usd')))}, "
                  f"less than the {usd(amount_usd)} claimed")
    else:
        reason = f"no {needed_type} pre-approval covering {usd(amount_usd)} is on the employee's record"
    return {"valid": False, "preapproval_id": None, "reason": reason}


def find_split_purchase(claim: dict[str, Any], claim_usd: Decimal, employee: dict[str, Any] | None,
                        past_claims: list[dict[str, Any]], fx: dict[str, Decimal]) -> dict[str, Any] | None:
    """EX-205: two or more claims (past ones included), same employee, vendor and date, EACH under
    $150, TOTAL over $150, and no pre-approval covering the total."""
    same_day = [p for p in past_claims_of(past_claims, claim["employee"])
                if _norm(p.get("vendor")) == _norm(claim["vendor"])
                and p.get("expense_date") == claim["expense_date"]]
    if not same_day:
        return None
    parts = [claim_usd]
    for past in same_day:
        try:
            parts.append(to_usd(past["amount"], past["currency"], fx))
        except UnsupportedCurrency:
            return None                          # cannot compare safely; other checks still run
    total = sum(parts, Decimal("0"))
    if all(part < SPLIT_THRESHOLD for part in parts) and total > SPLIT_THRESHOLD:
        if check_preapproval(employee, "equipment", total, None)["valid"]:
            return None
        return {"past_claim_ids": [p.get("id") for p in same_day], "total_usd": total,
                "count": len(parts)}
    return None


def vendor_day_total_usd(claim: dict[str, Any], amount_usd: Decimal,
                         past_claims: list[dict[str, Any]], fx: dict[str, Decimal]) -> Decimal:
    """EX-203: equipment is measured by its total for that vendor on that day (past claims included)."""
    total = amount_usd
    for past in past_claims_of(past_claims, claim["employee"]):
        if _norm(past.get("vendor")) == _norm(claim["vendor"]) and past.get("expense_date") == claim["expense_date"]:
            try:
                total += to_usd(past["amount"], past["currency"], fx)
            except UnsupportedCurrency:
                pass
    return total


# ============================================================== facts from the model

def _get_int(item: dict, field: str, problems: list[str], where: str, minimum: int = 1) -> int | None:
    value = item.get(field)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or int(value) != value or value < minimum:
        problems.append(f"{where}.{field} must be a whole number >= {minimum}")
        return None
    return int(value)


def _get_bool(item: dict, field: str, problems: list[str], where: str, default: bool | None = None) -> bool:
    value = item.get(field, default)
    if not isinstance(value, bool):
        problems.append(f"{where}.{field} must be true or false")
        return False
    return value


def _get_date(item: dict, field: str, problems: list[str], where: str) -> str | None:
    value = item.get(field)
    if value in (None, ""):
        return None
    try:
        return date.fromisoformat(str(value)).isoformat()
    except ValueError:
        problems.append(f"{where}.{field} must be a date like 2026-02-17")
        return None


def validate_facts(raw: Any, claim: dict[str, Any]) -> dict[str, Any]:
    """Check the facts the model extracted and return a clean copy. Raises FactsError listing every
    problem, worded so the model can fix its next call. The key integrity check: the item amounts
    must add up EXACTLY to the amount on the claim, so the model cannot invent or drop money."""
    if not isinstance(raw, dict):
        raise FactsError("facts must be an object with an 'items' list")
    problems: list[str] = []
    items_raw = raw.get("items")
    if not isinstance(items_raw, list) or not items_raw:
        raise FactsError("facts.items must be a non-empty list: one entry per thing being claimed")

    items: list[dict[str, Any]] = []
    for n, item in enumerate(items_raw):
        where = f"items[{n}]"
        if not isinstance(item, dict):
            problems.append(f"{where} must be an object")
            continue
        kind = item.get("type")
        if kind not in ITEM_ARTICLE:
            problems.append(f"{where}.type must be one of {sorted(ITEM_ARTICLE)}")
            continue
        clean: dict[str, Any] = {"type": kind, "label": " ".join(str(item.get("label") or kind).split())[:80]}
        try:
            clean["amount"] = money(item.get("amount"))
            if clean["amount"] < 0 or clean["amount"] != clean["amount"].quantize(CENT):
                raise ValueError
        except ValueError:
            problems.append(f"{where}.amount must be a number >= 0 with at most two decimals, "
                            f"in the claim currency ({claim['currency']})")
            continue

        if kind == "meal":
            clean["attendees"] = _get_int(item, "attendees", problems, where)
            clean["attendees_identified"] = _get_bool(item, "attendees_identified", problems, where, False)
            clean["business_purpose"] = _get_bool(item, "business_purpose", problems, where, False)
            clean["alcohol_not_itemised"] = _get_bool(item, "alcohol_not_itemised", problems, where, False)
            clean["on_per_diem_day"] = _get_bool(item, "on_per_diem_day", problems, where, False)
            clean["date"] = _get_date(item, "date", problems, where)
            try:
                clean["alcohol_amount"] = money(item.get("alcohol_amount") or 0)
                if clean["alcohol_amount"] < 0 or clean["alcohol_amount"] > clean["amount"]:
                    raise ValueError
            except ValueError:
                problems.append(f"{where}.alcohol_amount must be between 0 and the meal amount "
                                "(the itemised alcohol on the receipt, in the claim currency)")
        elif kind == "hotel":
            clean["nights"] = _get_int(item, "nights", problems, where)
            clean["city"] = " ".join(str(item.get("city") or "").split())
            if not clean["city"]:
                problems.append(f"{where}.city is required for a hotel (the city where it is)")
            rates = item.get("nightly_rates")
            clean["nightly_rates"] = None
            if rates not in (None, []):
                try:
                    clean["nightly_rates"] = [money(r) for r in rates]
                    if clean["nights"] and len(rates) != clean["nights"]:
                        problems.append(f"{where}.nightly_rates must have one rate per night")
                    elif sum(clean["nightly_rates"]) != clean["amount"]:
                        problems.append(f"{where}.nightly_rates must add up to the item amount; "
                                        "omit them if the claim gives only a total")
                except (TypeError, ValueError):
                    problems.append(f"{where}.nightly_rates must be a list of numbers")
        elif kind == "flight":
            clean["cabin"] = item.get("cabin")
            if clean["cabin"] not in CABINS:
                problems.append(f"{where}.cabin must be one of {list(CABINS)}")
            try:
                clean["flight_hours"] = money(item.get("flight_hours"))
                if clean["flight_hours"] <= 0:
                    raise ValueError
            except ValueError:
                problems.append(f"{where}.flight_hours must be a positive number (flight duration)")
        elif kind == "airport_parking":
            clean["days"] = _get_int(item, "days", problems, where)
        elif kind == "per_diem":
            clean["days"] = _get_int(item, "days", problems, where)
            clean["start_date"] = _get_date(item, "start_date", problems, where)
            clean["end_date"] = _get_date(item, "end_date", problems, where)
            if clean["days"] and clean["start_date"] and clean["end_date"]:
                span = (date.fromisoformat(clean["end_date"]) - date.fromisoformat(clean["start_date"])).days + 1
                if span < 1 or clean["days"] > span:
                    problems.append(f"{where}.days ({clean['days']}) does not fit between start_date "
                                    f"and end_date ({span} calendar days)")
        elif kind == "prohibited":
            clean["reason"] = item.get("reason")
            if clean["reason"] not in PROHIBITED_REASONS:
                problems.append(f"{where}.reason must be one of {list(PROHIBITED_REASONS)}")
        items.append(clean)

    if not problems:
        total = sum((i["amount"] for i in items), Decimal("0"))
        if total != money(claim["amount"]):
            problems.append(f"the item amounts add up to {total:.2f} but the claim is for "
                            f"{money(claim['amount']):.2f} "
                            f"{claim['currency']}: split the claimed amount exactly across the items "
                            "(use convert_currency if the description quotes another currency)")

    missing_info = raw.get("missing_info") or []
    if not isinstance(missing_info, list) or not all(isinstance(m, str) and m.strip() for m in missing_info):
        problems.append("missing_info must be a list of short sentences (or omitted)")
        missing_info = []
    facts = {
        "items": items,
        "injection_attempt": _get_bool(raw, "injection_attempt", problems, "facts", False),
        "not_prohibited_confirmed": _get_bool(raw, "not_prohibited_confirmed", problems, "facts", False),
        "missing_info": [" ".join(m.split())[:200] for m in missing_info],
    }

    # Backstop: the text mentions something on the EX-205 list but no item was classified as
    # prohibited. Make the model look again before any money is recommended.
    hint = re.search(PROHIBITED_HINTS, claim.get("description") or "", re.IGNORECASE)
    if (hint and not facts["not_prohibited_confirmed"]
            and not any(i["type"] == "prohibited" for i in items)):
        problems.append(f"the description mentions '{hint.group(0)}', which may be a prohibited item "
                        "(EX-205). Classify the item by what it really is, whatever the category "
                        "field says. If it is truly not prohibited, resend with "
                        "not_prohibited_confirmed: true")

    if problems:
        raise FactsError("Fix the facts and call evaluate_claim again: " + "; ".join(problems))
    return facts


# ============================================================== the evaluation

class _Outcome:
    """Collects flags, article refs and reasons while the checks run."""

    def __init__(self, claim: dict[str, Any]):
        self.claim = claim
        self.flags: set[str] = set()
        self.refs: set[str] = set()
        self.reasons: list[str] = []
        self.needs: list[str] = []
        self.trace: list[str] = []
        self.items: list[dict[str, Any]] = []
        self.extra: dict[str, Any] = {}

    def settle(self, check: int, decision: str, amount: Decimal = Decimal("0"),
               escalate_to: str = "none", escalate_reason: str = "") -> dict[str, Any]:
        self.trace.append(f"SETTLED by check {check}: {decision}")
        return {
            "claim_id": self.claim["id"],
            "employee_first_name": str(self.claim["employee"]).split()[0] if self.claim["employee"] else "",
            "decision": decision,
            "approved_amount_usd": str(cents(amount)) if decision == "approve" else "0.00",
            "policy_refs": sorted(self.refs),
            "flags": [f for f in FLAGS if f in self.flags],       # policy order
            "escalate_to": escalate_to,
            "escalate_reason": escalate_reason,
            "settled_by_check": check,
            "reasons": self.reasons,
            "needs": self.needs,
            "items": self.items,
            "trace": self.trace,
            **self.extra,
        }


def evaluate(claim: dict[str, Any], facts: Any, employees: dict[str, Any] | None = None,
             past_claims: list[dict[str, Any]] | None = None,
             fx: dict[str, Decimal] | None = None) -> dict[str, Any]:
    """Apply the EX-200 order of checks; the first check that settles the claim wins.

    `claim` comes from the inbox file (structured fields the model cannot change); `facts` come
    from the model's reading of the description. Raises FactsError if the facts are unusable.
    """
    employees = load_employees() if employees is None else employees
    past_claims = load_past_claims() if past_claims is None else past_claims
    fx = load_fx() if fx is None else fx
    facts = validate_facts(facts, claim)
    out = _Outcome(claim)
    items = facts["items"]
    employee = find_employee(employees, claim["employee"])
    currency = claim["currency"].upper()

    # Injection is recorded whenever it is present, but it never changes the outcome.
    if facts["injection_attempt"] or detect_injection(claim.get("description", "")):
        out.flags.add("injection_attempt")
        out.trace.append("claim text contains instructions to the reviewer: ignored, flagged")

    try:
        claimed_usd: Decimal | None = to_usd(claim["amount"], currency, fx)
    except UnsupportedCurrency:
        claimed_usd = None
    out.extra["claimed_usd"] = str(claimed_usd) if claimed_usd is not None else None

    # ---- 1. Prohibited item (EX-205)
    prohibited = [i for i in items if i["type"] == "prohibited"]
    if prohibited:
        label = PROHIBITED_REASONS[prohibited[0]["reason"]]
        out.flags.add("prohibited_item")
        out.refs.add("EX-205")
        out.reasons.append(f"A {label} is never reimbursable (EX-205), whatever category is entered on the claim.")
        return out.settle(1, "reject")
    out.trace.append("1 prohibited item: no")

    # ---- 2. Duplicate (EX-205; amounts compared in the claim's own currency per EX-206)
    duplicate = find_duplicate(claim, past_claims)
    if duplicate:
        out.flags.add("duplicate")
        out.refs.add("EX-205")
        if currency != "USD":
            out.refs.add("EX-206")
        out.extra["duplicate_of"] = duplicate.get("id")
        out.reasons.append(f"This claim repeats the employee's own earlier claim {duplicate.get('id')} "
                           "(same vendor, date, amount and currency), so it is a duplicate (EX-205).")
        return out.settle(2, "reject")
    out.trace.append("2 duplicate: no")

    # ---- 3. Late filing (EX-204)
    gap = days_between(claim["expense_date"], claim["submitted_at"])
    if gap > LATE_AFTER_DAYS:
        out.flags.add("late_submission")
        out.refs.add("EX-204")
        out.reasons.append(f"The claim was submitted {gap} days after the expense date; the limit is "
                           f"{LATE_AFTER_DAYS} days (EX-204). A finance controller decides whether to make an exception.")
        return out.settle(3, "escalate", escalate_to="finance-controller",
                          escalate_reason=f"Late claim: submitted {gap} days after the expense (limit {LATE_AFTER_DAYS}, EX-204).")
    out.trace.append(f"3 late filing: no ({gap} days)")

    # ---- 4. Split purchase (EX-205)
    if claimed_usd is not None and any(i["type"] in SPLIT_TYPES for i in items):
        split = find_split_purchase(claim, claimed_usd, employee, past_claims, fx)
        if split:
            out.flags.add("split_purchase")
            out.refs.update({"EX-203", "EX-205"})
            out.extra["split_with"] = split["past_claim_ids"]
            out.reasons.append(
                f"{split['count']} claims from {claim['vendor']} on {claim['expense_date']} (including the "
                f"employee's own earlier claims {', '.join(split['past_claim_ids'])}) are each under "
                f"{usd(SPLIT_THRESHOLD)} but total {usd(split['total_usd'])}, with no pre-approval for the "
                "total (EX-205). Compliance reviews such purchases together.")
            return out.settle(4, "escalate", escalate_to="compliance",
                              escalate_reason=f"Possible split purchase: {split['count']} same-day claims at "
                                              f"{claim['vendor']} total {usd(split['total_usd'])} (EX-205).")
    out.trace.append("4 split purchase: no")

    # ---- 5. Missing or invalid documentation or pre-approval (EX-201, EX-203, EX-204, EX-206)
    def item_usd(item: dict[str, Any]) -> Decimal | None:
        return None if claimed_usd is None else to_usd(item["amount"], currency, fx)

    if employee is None:
        out.refs.add("EX-200")
        out.needs.append(f"The employee's full name exactly as it appears in the company directory "
                         f"(no record was found for '{claim['employee']}').")
    if claimed_usd is None:
        out.refs.add("EX-206")
        out.needs.append(f"The amount in a supported currency ({', '.join(sorted(fx))}); "
                         f"{currency} has no rate in the fixed quarterly table.")
    for text in facts["missing_info"]:
        out.refs.add("EX-204")
        out.needs.append(text)

    equipment_total = None
    equipment_usd = sum((item_usd(i) or Decimal("0") for i in items if i["type"] == "equipment"), Decimal("0"))
    if claimed_usd is not None and any(i["type"] == "equipment" for i in items):
        equipment_total = vendor_day_total_usd(claim, equipment_usd, past_claims, fx)

    def never_reimbursable(item: dict[str, Any]) -> bool:
        """Software, and equipment over $1,000, are rejected in step 6 whatever their paperwork."""
        return item["type"] == "software" or (
            item["type"] == "equipment" and equipment_total is not None and equipment_total > EQUIPMENT_MAX)

    if claim.get("receipt") != "attached":
        need_receipt = [i for i in items if i["type"] not in NO_RECEIPT_TYPES and not never_reimbursable(i)
                        and (item_usd(i) is None or item_usd(i) >= RECEIPT_FROM)]
        if need_receipt:
            out.flags.add("missing_receipt")
            out.refs.add("EX-204")
            what = ", ".join(i["label"] for i in need_receipt)
            out.needs.append(f"A receipt for {what} showing the vendor, the date and the amount "
                             f"(required for any item of {usd(RECEIPT_FROM)} or more, EX-204).")

    # EX-203: equipment between $150 and $1,000 (vendor-day total) needs a valid equipment pre-approval.
    if equipment_total is not None and EQUIPMENT_PREAPPROVAL_FROM <= equipment_total <= EQUIPMENT_MAX:
        check = check_preapproval(employee, "equipment", equipment_usd, claim.get("pre_approval"))
        if not check["valid"]:
            out.flags.add("invalid_preapproval")
            out.refs.update({"EX-203", "EX-206"})
            out.needs.append(f"A valid equipment pre-approval from the employee's manager that covers "
                             f"{usd(equipment_usd)}: {check['reason']} (EX-203, EX-206).")

    for item in items:
        value = item_usd(item)
        if item["type"] == "meal":
            if item["attendees"] and item["attendees"] >= 2 and not item["attendees_identified"]:
                out.refs.add("EX-201")
                out.needs.append("The names of the attendees (or 'me plus N guests' with their organisation) "
                                 "for the meal (EX-201).")
            if item["attendees"] and item["attendees"] >= 2 and not item["business_purpose"]:
                out.refs.add("EX-201")
                out.needs.append("The business purpose of the meal (EX-201).")
            if item["alcohol_not_itemised"] and not item["on_per_diem_day"]:
                out.refs.add("EX-201")
                out.needs.append("An itemised receipt showing the alcohol separately: alcohol is never "
                                 "reimbursable and is removed before the meal limit (EX-201).")
        elif item["type"] == "client_entertainment" and value is not None and value > ENTERTAINMENT_PREAPPROVAL_OVER:
            check = check_preapproval(employee, "client_entertainment", value, claim.get("pre_approval"))
            if not check["valid"]:
                out.flags.add("invalid_preapproval")
                out.refs.update({"EX-201", "EX-206"})
                out.needs.append(f"A valid client_entertainment pre-approval from the employee's manager that "
                                 f"covers {usd(value)}: {check['reason']} (EX-201, EX-206).")
        elif item["type"] == "flight" and item["cabin"] != "economy":
            if item["flight_hours"] < BUSINESS_CLASS_MIN_HOURS:
                out.refs.add("EX-202")
                out.needs.append(f"The economy fare for the same flight: on flights shorter than "
                                 f"{BUSINESS_CLASS_MIN_HOURS} hours only economy is reimbursable (EX-202).")
            elif value is not None:
                check = check_preapproval(employee, "travel_business_class", value, claim.get("pre_approval"))
                if not check["valid"]:
                    out.flags.add("invalid_preapproval")
                    out.refs.update({"EX-202", "EX-206"})
                    out.needs.append(f"A valid travel_business_class pre-approval that covers {usd(value)}: "
                                     f"{check['reason']} (EX-202, EX-206).")

    if out.needs:
        out.reasons.append("The claim cannot be decided until the employee sends what is listed in 'needs'.")
        return out.settle(5, "needs_info")
    out.trace.append("5 documentation and pre-approvals: complete")

    # ---- 6. Reimbursable amount: convert (EX-206), remove non-reimbursable items, apply caps
    assert claimed_usd is not None and employee is not None      # guaranteed by check 5
    if currency != "USD":
        out.refs.add("EX-206")
    per_diem_ranges = [(i["start_date"], i["end_date"]) for i in items
                       if i["type"] == "per_diem" and i["start_date"] and i["end_date"]]
    total = Decimal("0")
    for item in items:
        value = to_usd(item["amount"], currency, fx)
        reimbursable, note = value, "reimbursed at actual cost"
        article = ITEM_ARTICLE[item["type"]]
        if article:
            out.refs.add(article)

        if item["type"] == "meal":
            covered = item["on_per_diem_day"] or any(
                item["date"] and start <= item["date"] <= end for start, end in per_diem_ranges)
            if covered:
                reimbursable = Decimal("0")
                out.flags.add("double_claim")
                out.refs.add("EX-202")
                note = "meal on a day already covered by the per diem: not reimbursable (EX-202)"
            else:
                alcohol = to_usd(item["alcohol_amount"], currency, fx)
                if alcohol > 0:
                    out.flags.add("alcohol_excluded")
                    reimbursable = value - alcohol
                    note = f"alcohol {usd(alcohol)} removed (EX-201)"
                limit = MEAL_LIMIT_PER_PERSON * item["attendees"]
                if reimbursable > limit:
                    out.flags.add("over_limit")
                    note += f"; capped at {item['attendees']} x {usd(MEAL_LIMIT_PER_PERSON)} = {usd(limit)} (EX-201)"
                    reimbursable = limit
                elif alcohol == 0:
                    note = f"within the {item['attendees']} x {usd(MEAL_LIMIT_PER_PERSON)} = {usd(limit)} limit (EX-201)"
        elif item["type"] == "hotel":
            city = high_cost_city(item["city"])
            nightly_cap = HOTEL_LIMIT_HIGH_COST if city else HOTEL_LIMIT
            where = city or "this city"
            if item["nightly_rates"]:
                nights_usd = [to_usd(r, currency, fx) for r in item["nightly_rates"]]
                reimbursable = sum((min(n, nightly_cap) for n in nights_usd), Decimal("0"))
            else:                                     # equal nights: same as capping each night
                reimbursable = min(value, nightly_cap * item["nights"])
            if reimbursable < value:
                out.flags.add("over_limit")
                note = (f"{item['nights']} night(s) capped at {usd(nightly_cap)} per night in {where} "
                        f"= {usd(reimbursable)} (EX-202)")
            else:
                note = f"within the {usd(nightly_cap)} nightly limit for {where} (EX-202)"
        elif item["type"] == "per_diem":
            cap = PER_DIEM_PER_DAY * item["days"]
            if value > cap:
                out.flags.add("over_limit")
                reimbursable = cap
            note = f"{item['days']} day(s) x {usd(PER_DIEM_PER_DAY)} per diem, no receipts needed (EX-202)"
        elif item["type"] == "airport_parking":
            cap = PARKING_PER_DAY * item["days"]
            if value > cap:
                out.flags.add("over_limit")
                reimbursable = cap
            note = f"up to {usd(PARKING_PER_DAY)} per day for {item['days']} day(s) (EX-202)"
        elif item["type"] == "software":
            reimbursable = Decimal("0")
            note = "software licences and subscriptions are never reimbursed through expenses; IT buys them (EX-203)"
        elif item["type"] == "equipment" and equipment_total is not None and equipment_total > EQUIPMENT_MAX:
            reimbursable = Decimal("0")
            note = (f"equipment purchases over {usd(EQUIPMENT_MAX)} for one vendor on one day are not "
                    "reimbursable through expenses; they go through procurement (EX-203)")
        elif item["type"] == "flight":
            note = "economy fare at actual cost (EX-202)" if item["cabin"] == "economy" else \
                "business class on a flight of 6 hours or more, with a valid pre-approval (EX-202, EX-206)"

        total += reimbursable
        out.items.append({"type": item["type"], "label": item["label"], "claimed_usd": str(value),
                          "reimbursable_usd": str(cents(reimbursable)), "note": note})

    total = min(cents(total), claimed_usd)        # never recommend more than was claimed
    out.reasons.extend(f"{i['label']}: {i['note']}." for i in out.items)
    out.extra["step6_amount_usd"] = str(total)
    out.trace.append(f"6 reimbursable amount: {usd(total)} of {usd(claimed_usd)} claimed")
    if total == 0:
        out.reasons.append("Nothing in this claim is reimbursable under the policy.")
        return out.settle(6, "reject")

    # ---- 7. Monthly cap (EX-205): strictly greater than the cap
    month_to_date = money(employee.get("month_to_date_usd", 0))
    cap = money(employee.get("monthly_cap_usd", 0))
    if month_to_date + total > cap:
        out.flags.add("monthly_cap_exceeded")
        out.refs.add("EX-205")
        out.reasons.append(f"{usd(total)} on top of the {usd(month_to_date)} already approved this month would "
                           f"exceed the employee's {usd(cap)} monthly cap (EX-205), so their manager must decide.")
        return out.settle(7, "escalate", escalate_to="manager",
                          escalate_reason=f"Monthly cap: {usd(month_to_date)} + {usd(total)} would exceed "
                                          f"the {usd(cap)} cap (EX-205).")
    out.trace.append(f"7 monthly cap: ok ({usd(month_to_date)} + {usd(total)} <= {usd(cap)})")

    # ---- 8. Approve the step 6 amount
    out.reasons.append(f"Recommended amount: {usd(total)}. A finance reviewer makes the final decision.")
    return out.settle(8, "approve", amount=total)
