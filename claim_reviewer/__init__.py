"""Expense Claim Reviewer - a Claude Agent SDK app that recommends decisions on expense claims.

Module map (read in this order):
    config.py      paths, .env loading, model and loop limits
    store.py       local files: claims (inbox), decisions (outbox), session ids
    policy.py      deterministic rule engine: fx, caps, deadlines, duplicates, order of checks
    inbox_mcp.py   EXTERNAL MCP server (stdio, separate process) over the claim inbox
    tools.py       IN-PROCESS MCP server: policy search, records, evaluation, save
    hooks.py       audit log + reply guard that run around every tool call
    agent.py       system prompt, agent options, resumable ReviewSession
    cli.py         command-line front end (python -m claim_reviewer.cli ...)

The assistant only recommends. It never pays a claim and never contacts the employee.
"""
