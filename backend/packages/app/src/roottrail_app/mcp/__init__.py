"""`/mcp`: the read-only investigation tools over MCP (contracts/mcp-tools.md, research R18).

`server` (in `roottrail-api`) authenticates, authorises, validates and enqueues; `tool_executor`
(in `roottrail-worker`) executes. This package imports neither at import time, so the API never
loads the worker's connector wiring (plan P15).
"""
