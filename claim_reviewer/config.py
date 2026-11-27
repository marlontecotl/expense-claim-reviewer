"""Paths, environment and limits, in one place.

Every other module reads its file locations and settings from here.
"""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

# ------------------------------------------------------------------ locations
PACKAGE_DIR = Path(__file__).resolve().parent     # .../expense-claim-reviewer/claim_reviewer
ROOT = PACKAGE_DIR.parent                          # .../expense-claim-reviewer (repo root)

# The Agent SDK does not read .env by itself: load_dotenv copies it into os.environ.
# A variable that is already set in the real environment always wins.
load_dotenv(ROOT / ".env")

# ------------------------------------------------------------------ starter data (read-only)
DATA = ROOT / "data"
POLICY_FILE = DATA / "expense_policy.md"           # EX-200: the decision framework
KB_DIR = DATA / "kb"                               # EX-201 .. EX-206
EMPLOYEES_FILE = DATA / "employees.json"
PAST_CLAIMS_FILE = DATA / "past_claims.json"
FX_FILE = DATA / "fx_rates.json"
SAMPLE_CLAIMS = DATA / "claims.json"               # the ten sample claims

# Where `batch` copies the final decisions and drafts.
RESULTS = ROOT / "results"

# ------------------------------------------------------------------ model and loop limits
# claude-haiku-5-5 is cheap and fast for development. Override with COURSE_MODEL in .env.
MODEL = os.environ.get("COURSE_MODEL") or "claude-haiku-5-5"
MAX_TURNS = int(os.environ.get("CLAIMS_MAX_TURNS") or 30)                # per run (review or follow-up)
MAX_BUDGET_USD = float(os.environ.get("CLAIMS_MAX_BUDGET_USD") or 0.50)  # per run

# ------------------------------------------------------------------ runtime files (git-ignored)
# Everything the app writes while running lives under one folder. CLAIMS_WORKSPACE moves it
# (tests use a temporary folder; the stdio MCP server receives it from agent.py).
WORKSPACE = INBOX = OUTBOX = HISTORY = EVALUATIONS = SESSIONS_FILE = AUDIT_FILE = Path()


def set_workspace(path: Path | str) -> None:
    """Point every runtime path at `path`. Called once at import time, and by tests."""
    global WORKSPACE, INBOX, OUTBOX, HISTORY, EVALUATIONS, SESSIONS_FILE, AUDIT_FILE
    WORKSPACE = Path(path)
    INBOX = WORKSPACE / "inbox"                # one JSON file per claim (R1)
    OUTBOX = WORKSPACE / "outbox"              # <id>.json decision + <id>.reply.md draft
    HISTORY = OUTBOX / "history"               # earlier versions of a decision
    EVALUATIONS = WORKSPACE / "evaluations"    # latest rule-engine result per claim
    SESSIONS_FILE = WORKSPACE / "sessions.json"  # claim id -> SDK session id (for resume)
    AUDIT_FILE = WORKSPACE / "audit.jsonl"     # one line per tool call


set_workspace(os.environ.get("CLAIMS_WORKSPACE") or ROOT / "workspace")


def ensure_dirs() -> None:
    """Create the workspace folders if they do not exist yet. Safe to call repeatedly."""
    for folder in (INBOX, OUTBOX, HISTORY, EVALUATIONS):
        folder.mkdir(parents=True, exist_ok=True)
