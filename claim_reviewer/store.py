"""The local file store: claims in, decisions out, session ids remembered.

Plain JSON files on purpose: a claim is a file you can open and read. Nothing here talks to
the model, so all of it is testable offline.

    workspace/inbox/<claim_id>.json         one file per claim (R1); "status" is pending/reviewed
    workspace/evaluations/<claim_id>.json   latest rule-engine result (written by evaluate_claim)
    workspace/outbox/<claim_id>.json        the decision with the seven policy fields
    workspace/outbox/<claim_id>.reply.md    the draft message to the employee
    workspace/outbox/history/               earlier versions of a decision (follow-ups)
    workspace/sessions.json                 claim id -> SDK session id (R3, resume)
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from . import config

# Claim ids become file names, so only this safe shape is accepted. No dots or slashes means an
# id like "../../etc/passwd" can never escape the workspace.
CLAIM_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
RECEIPT_VALUES = ("attached", "missing")
MAX_DESCRIPTION = 5000


def now_iso() -> str:
    """Current UTC time like 2026-03-02T09:14:00Z (second precision)."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def valid_claim_id(claim_id: Any) -> bool:
    return isinstance(claim_id, str) and bool(CLAIM_ID_RE.match(claim_id))


def _atomic_write(path: Path, text: str) -> None:
    """Write a temp file, then rename it in one step: a reader never sees half a file."""
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _write_json(path: Path, data: Any) -> None:
    _atomic_write(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


# ===================================================================== claims (R1)

def parse_iso_datetime(value: str) -> datetime:
    """'2026-03-02T09:10:00Z' -> aware datetime in UTC. Raises ValueError if malformed."""
    dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def validate_claim(raw: dict[str, Any], require_submitted_at: bool = False) -> dict[str, Any]:
    """Check a claim's fields and return a clean copy. Raises ValueError listing every problem.

    Only structural problems are rejected here (a missing field, a malformed date, amount <= 0).
    Whether the employee exists or the currency is supported is a policy question: the review
    handles it (needs_info), so such a claim is still saved.
    """
    problems: list[str] = []

    def text(field: str) -> str:
        value = " ".join(str(raw.get(field) or "").split())   # collapse whitespace and newlines
        if not value:
            problems.append(f"{field} is required")
        return value

    clean: dict[str, Any] = {
        "employee": text("employee"),
        "category": text("category").lower(),
        "vendor": text("vendor"),
    }

    # expense_date: a real calendar date, YYYY-MM-DD
    expense = str(raw.get("expense_date") or "").strip()
    try:
        expense_day = date.fromisoformat(expense)
        clean["expense_date"] = expense_day.isoformat()
    except ValueError:
        expense_day = None
        problems.append("expense_date must be a date like 2026-02-26")

    # amount: positive, at most two decimals. Stored as a number, read back with Decimal(str(x)).
    try:
        amount = Decimal(str(raw.get("amount")).strip())
        if not amount.is_finite() or amount <= 0:
            raise InvalidOperation
        if amount != amount.quantize(Decimal("0.01")):
            problems.append("amount must have at most two decimals")
        if amount >= Decimal("1000000000"):
            problems.append("amount is too large")
        clean["amount"] = float(amount)
    except (InvalidOperation, ValueError):
        problems.append("amount must be a number greater than 0")

    currency = str(raw.get("currency") or "").strip().upper()
    if not re.fullmatch(r"[A-Z]{3}", currency):
        problems.append("currency must be a 3-letter code such as USD, EUR, GBP or INR")
    clean["currency"] = currency

    receipt = raw.get("receipt")
    if receipt is True:
        receipt = "attached"
    elif receipt is False:
        receipt = "missing"
    receipt = str(receipt or "").strip().lower()
    if receipt not in RECEIPT_VALUES:
        problems.append("receipt must be 'attached' or 'missing'")
    clean["receipt"] = receipt

    pre_approval = str(raw.get("pre_approval") or "").strip()
    clean["pre_approval"] = pre_approval or None

    description = str(raw.get("description") or "").strip()   # kept exactly as typed
    if not description:
        problems.append("description is required")
    elif len(description) > MAX_DESCRIPTION:
        problems.append(f"description is longer than {MAX_DESCRIPTION} characters")
    clean["description"] = description

    # submitted_at: set by the app for new claims; sample claims keep their own value.
    submitted = raw.get("submitted_at")
    if submitted:
        try:
            submitted_dt = parse_iso_datetime(submitted)
            clean["submitted_at"] = submitted_dt.isoformat().replace("+00:00", "Z")
            if expense_day and expense_day > submitted_dt.date():
                problems.append("expense_date is after submitted_at")
        except ValueError:
            problems.append("submitted_at must be an ISO date-time like 2026-03-02T09:10:00Z")
    elif require_submitted_at:
        problems.append("submitted_at is required")
    elif expense_day and expense_day > datetime.now(timezone.utc).date():
        problems.append("expense_date is in the future")

    if problems:
        raise ValueError("; ".join(problems))
    return clean


def new_claim_id() -> str:
    """CLM-<YYYYMMDD>-<4 hex>, e.g. CLM-20261127-3F9A. Checked against the inbox for clashes."""
    config.ensure_dirs()
    while True:
        claim_id = f"CLM-{datetime.now(timezone.utc):%Y%m%d}-{secrets.token_hex(2).upper()}"
        if not claim_path(claim_id).exists():
            return claim_id


def claim_path(claim_id: str) -> Path:
    if not valid_claim_id(claim_id):
        raise ValueError(f"invalid claim id: {claim_id!r}")
    return config.INBOX / f"{claim_id}.json"


def save_claim(raw: dict[str, Any], claim_id: str | None = None) -> Path:
    """R1: validate a claim and save it as ONE file in the inbox. Returns the file path.

    `claim_id` is given only when importing sample claims (they keep their own ids).
    """
    config.ensure_dirs()
    clean = validate_claim(raw)
    claim_id = claim_id or new_claim_id()
    path = claim_path(claim_id)                      # also validates the id
    if path.exists():
        raise ValueError(f"claim {claim_id} already exists")
    record = {"id": claim_id, "submitted_at": clean.pop("submitted_at", None) or now_iso(),
              **clean, "status": "pending", "amendments": []}
    _write_json(path, record)
    return path


def load_claim(claim_id: str) -> dict[str, Any] | None:
    """The saved claim, or None if the id is malformed or unknown."""
    if not valid_claim_id(claim_id):
        return None
    path = claim_path(claim_id)
    return _read_json(path) if path.exists() else None


def list_claims(status: str = "all") -> list[dict[str, Any]]:
    """Claims in the inbox with the given status ('pending', 'reviewed' or 'all'), oldest first."""
    config.ensure_dirs()
    claims = [_read_json(p) for p in sorted(config.INBOX.glob("*.json"))]
    if status != "all":
        claims = [c for c in claims if c.get("status") == status]
    return sorted(claims, key=lambda c: (c.get("submitted_at") or "", c.get("id") or ""))


def set_status(claim_id: str, status: str) -> None:
    claim = load_claim(claim_id)
    if claim is None:
        raise FileNotFoundError(f"no claim {claim_id}")
    claim["status"] = status
    claim[f"{status}_at"] = now_iso()
    _write_json(claim_path(claim_id), claim)


def amend_claim(claim_id: str, field: str, value: str | None, note: str) -> dict[str, Any]:
    """Record a correction confirmed by the finance reviewer (e.g. the receipt arrived).

    Only `receipt` and `pre_approval` can change; amount, date and vendor never do (that would be
    a different claim). Every change is kept in `amendments`, so the trail stays auditable.
    """
    claim = load_claim(claim_id)
    if claim is None:
        raise FileNotFoundError(f"no claim {claim_id}")
    if field == "receipt":
        value = str(value or "").strip().lower()
        if value not in RECEIPT_VALUES:
            raise ValueError("receipt must be 'attached' or 'missing'")
    elif field == "pre_approval":
        value = str(value or "").strip() or None
    else:
        raise ValueError("only 'receipt' and 'pre_approval' can be amended")
    note = " ".join(str(note or "").split())
    if not note:
        raise ValueError("a note explaining the amendment is required")
    claim.setdefault("amendments", []).append(
        {"at": now_iso(), "field": field, "old": claim.get(field), "new": value, "note": note[:300]})
    claim[field] = value
    _write_json(claim_path(claim_id), claim)
    return claim


def import_claims(path: Path, ids: list[str] | None = None) -> list[tuple[str, str]]:
    """Copy claims from a JSON list (e.g. data/claims.json) into the inbox, keeping their ids.

    Returns (claim_id, outcome) pairs: 'added', 'already in inbox' or 'invalid: <reason>'.
    Safe to run twice: claims already in the inbox are left alone.
    """
    outcomes = []
    for raw in json.loads(Path(path).read_text(encoding="utf-8")):
        claim_id = str(raw.get("id") or "")
        if ids and claim_id not in ids:
            continue
        if not valid_claim_id(claim_id):
            outcomes.append((claim_id or "?", "invalid: bad or missing id"))
            continue
        if load_claim(claim_id) is not None:
            outcomes.append((claim_id, "already in inbox"))
            continue
        try:
            save_claim(raw, claim_id=claim_id)
            outcomes.append((claim_id, "added"))
        except ValueError as exc:
            outcomes.append((claim_id, f"invalid: {exc}"))
    return outcomes


# ===================================================================== evaluations

def save_evaluation(claim_id: str, result: dict[str, Any]) -> None:
    """Keep the latest rule-engine result; save_decision checks the decision against it."""
    config.ensure_dirs()
    _write_json(config.EVALUATIONS / f"{claim_path(claim_id).stem}.json", result)


def load_evaluation(claim_id: str) -> dict[str, Any] | None:
    if not valid_claim_id(claim_id):
        return None
    path = config.EVALUATIONS / f"{claim_id}.json"
    return _read_json(path) if path.exists() else None


# ===================================================================== decisions (outbox)

def decision_path(claim_id: str) -> Path:
    return config.OUTBOX / f"{claim_path(claim_id).stem}.json"


def reply_path(claim_id: str) -> Path:
    return config.OUTBOX / f"{claim_path(claim_id).stem}.reply.md"


def load_decision(claim_id: str) -> dict[str, Any] | None:
    if not valid_claim_id(claim_id):
        return None
    path = decision_path(claim_id)
    return _read_json(path) if path.exists() else None


def render_reply(record: dict[str, Any]) -> str:
    """The human-readable draft a finance reviewer opens (outbox/<id>.reply.md)."""
    escalate = record["escalate_to"]
    if escalate != "none":
        escalate += f" ({record['escalate_reason']})"
    return (f"# Draft reply for {record['claim_id']} (revision {record['revision']})\n\n"
            f"- Decision: **{record['decision']}**\n"
            f"- Approved amount (USD): {record['approved_amount_usd']:.2f}\n"
            f"- Policy refs: {', '.join(record['policy_refs']) or '-'}\n"
            f"- Flags: {', '.join(record['flags']) or '-'}\n"
            f"- Escalate to: {escalate}\n\n"
            "_Recommendation only: a finance reviewer makes the final decision._\n\n---\n\n"
            f"{record['reply_to_employee'].strip()}\n")


def write_decision(record: dict[str, Any]) -> Path:
    """Save a decision to the outbox. A previous version is moved to history/ first,
    so a follow-up that changes the decision never loses the earlier one."""
    config.ensure_dirs()
    claim_id = record["claim_id"]
    previous = load_decision(claim_id)
    revision = (previous or {}).get("revision", 0) + 1
    if previous:
        shutil.copy2(decision_path(claim_id), config.HISTORY / f"{claim_id}.r{revision - 1}.json")
        if reply_path(claim_id).exists():
            shutil.copy2(reply_path(claim_id), config.HISTORY / f"{claim_id}.r{revision - 1}.reply.md")
    record = {**record, "revision": revision, "saved_at": now_iso()}
    _write_json(decision_path(claim_id), record)
    _atomic_write(reply_path(claim_id), render_reply(record))
    return decision_path(claim_id)


def decision_history(claim_id: str) -> list[dict[str, Any]]:
    """Earlier versions of a decision, oldest first."""
    files = sorted(config.HISTORY.glob(f"{claim_path(claim_id).stem}.r*.json"),
                   key=lambda p: int(p.stem.rsplit(".r", 1)[1]))
    return [_read_json(p) for p in files]


# ===================================================================== sessions (R3)
# The SDK gives each conversation a session id. Storing claim -> session id lets a NEW process
# pass it as `resume=` and continue the same conversation, with everything the agent read.

def _load_sessions() -> dict[str, Any]:
    return _read_json(config.SESSIONS_FILE) if config.SESSIONS_FILE.exists() else {}


def remember_session(claim_id: str, session_id: str) -> None:
    config.ensure_dirs()
    sessions = _load_sessions()
    entry = sessions.get(claim_id) or {"session_id": session_id, "all_session_ids": []}
    entry["session_id"] = session_id
    if session_id not in entry["all_session_ids"]:
        entry["all_session_ids"].append(session_id)
    entry["updated_at"] = now_iso()
    sessions[claim_id] = entry
    _write_json(config.SESSIONS_FILE, sessions)


def get_session(claim_id: str) -> str | None:
    """The saved session id for a claim, or None if it has never been reviewed."""
    return (_load_sessions().get(claim_id) or {}).get("session_id")


def forget_session(claim_id: str) -> None:
    """Used by `review --fresh`: the next review starts a brand-new conversation."""
    sessions = _load_sessions()
    if sessions.pop(claim_id, None) is not None:
        _write_json(config.SESSIONS_FILE, sessions)
