"""`clause mcp`: a minimal stdio MCP server (newline-delimited JSON-RPC 2.0), stdlib only.

Tools: rules, check, pairs, search, changes. Each returns the same JSON as the matching `--json` command.
stdout carries protocol messages only; anything else goes to stderr.
"""

from __future__ import annotations

import json
import sys

from . import __version__
from .api import MAX_LIMIT, Clause, describe
from .models import ClauseError

PROTOCOLS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")  # versions we speak; others get 2025-06-18
_S, _B, _I = "string", "boolean", "integer"

# name -> (description, {param: (type, description)}, required, call(clause, args))
TOOLS = {
    "rules": (
        "Parse one market's resolution rules: key facts, ambiguity flags and risk score. ref looks like kalshi:TICKER, poly:slug or polyus:slug.",
        {"ref": (_S, "Market ref"), "live": (_B, "Fetch fresh from the venue instead of the local snapshot")},
        ["ref"],
        lambda c, a: c.rules(a["ref"], live=a.get("live", False)),
    ),
    "check": (
        "Is it safe to treat two markets as the same contract? Returns verdict SAFE or NOT_SAFE with reasons. Use before hedging or arbitraging across venues.",
        {"a": (_S, "First market ref"), "b": (_S, "Second market ref"), "live": (_B, "Fetch both fresh from the venues")},
        ["a", "b"],
        lambda c, a: c.check(a["a"], a["b"], live=a.get("live", False)),
    ),
    "pairs": (
        "List Kalshi vs other-venue pairs with both refs, prices (and their age in seconds), the gap, the tier and the reasons. tier: tradeable (default, safe to trade), strict, review or all.",
        {"tier": (_S, "tradeable | strict | review | all"), "against": (_S, "poly or polyus"), "limit": (_I, "Max pairs (default 50)")},
        [],
        lambda c, a: c.pairs(a.get("tier", "tradeable"), a.get("against"), a.get("limit", 50)),
    ),
    "search": (
        "Find markets in the local snapshot by title text.",
        {"query": (_S, "Text to find"), "venue": (_S, "kalshi, poly or polyus"), "limit": (_I, "Max results (default 20)")},
        ["query"],
        lambda c, a: c.search(a["query"], a.get("venue"), a.get("limit", 20)),
    ),
    "changes": (
        "List resolution-rule changes detected so far, newest first.",
        {"since": (_S, "24h, 7d, 2w or an ISO date"), "limit": (_I, "Max results (default 50)")},
        [],
        lambda c, a: c.changes(a.get("since"), a.get("limit", 50)),
    ),
}


def tool_list() -> list[dict]:
    return [
        {
            "name": name,
            "description": desc,
            "inputSchema": {
                "type": "object",
                "properties": {p: {"type": t, "description": d} for p, (t, d) in props.items()},
                "required": req,
            },
        }
        for name, (desc, props, req, _) in TOOLS.items()
    ]


def call_tool(clause: Clause, name: str, args: dict) -> dict:
    """MCP tools/call result. Tool failures are results with isError, not protocol errors."""
    if name not in TOOLS:
        return {"content": [{"type": "text", "text": f"unknown tool '{name}'"}], "isError": True}
    _, props, req, fn = TOOLS[name]
    try:
        missing = [r for r in req if r not in args]
        if missing:
            raise ClauseError(f"missing argument: {', '.join(missing)}")
        if "limit" in args:
            args = {**args, "limit": max(1, min(int(args["limit"]), MAX_LIMIT))}
        data = fn(clause, args)
        return {"content": [{"type": "text", "text": json.dumps(data, default=str, allow_nan=False)}]}
    except Exception as e:
        return {"content": [{"type": "text", "text": json.dumps({"schema_version": 1, "error": describe(e, clause.db)})}], "isError": True}


def handle(clause: Clause, msg: dict) -> dict | None:
    """One JSON-RPC message in, response out (None for notifications)."""
    method, mid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if mid is None:  # notification (notifications/initialized, notifications/cancelled, ...)
        return None

    def ok(result):
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    def fail(code, text):
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": text}}

    if method == "initialize":
        return ok({
            "protocolVersion": params.get("protocolVersion") if params.get("protocolVersion") in PROTOCOLS else PROTOCOLS[2],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "clause", "version": __version__},
        })
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": tool_list()})
    if method == "tools/call":
        return ok(call_tool(clause, params.get("name", ""), params.get("arguments") or {}))
    return fail(-32601, f"method not found: {method}")


def serve(clause: Clause, stdin=None, stdout=None) -> None:
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    for line in stdin:
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
            if not isinstance(msg, dict):
                raise ValueError("not an object")
        except ValueError:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        else:
            try:
                resp = handle(clause, msg)
            except Exception as e:  # never die on one bad request
                resp = {"jsonrpc": "2.0", "id": msg.get("id"), "error": {"code": -32603, "message": describe(e, clause.db)}}
        if resp is not None:
            stdout.write(json.dumps(resp) + "\n")
            stdout.flush()
