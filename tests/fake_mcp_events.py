"""A minimal 2026 MCP Events peer for stdio transport tests."""

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

log = Path(sys.argv[1])
mode = sys.argv[2]
extension = "io.modelcontextprotocol/events"
subscriptions = 0


def emit(**fields):
    print(json.dumps({"jsonrpc": "2.0", **fields}), flush=True)


for line in sys.stdin:
    request = json.loads(line)
    with log.open("a", encoding="utf-8") as file:
        file.write(line)
    method = request["method"]
    if "id" not in request:
        continue
    key = request["id"]
    params = request["params"]
    if mode == "timeout-" + method:
        emit(id=key, error={"code": -32001, "message": "Request timed out"})
    elif method == "server/discover":
        emit(id=key, result={
            "supportedVersions": ["2026-07-28"],
            "capabilities": {"extensions": {extension: {}} if mode != "unavailable" else {}},
        })
    elif method == "events/list":
        if not params.get("cursor"):
            emit(id=key, result={"events": [], "nextCursor": "second"})
        else:
            emit(id=key, result={"events": [{
                "name": "changed", "delivery": mode.split(","), "description": "Test", "_meta": {"private": True},
                "inputSchema": {"type": "object", "required": ["topic"]},
                "payloadSchema": {"type": "object", "required": ["value"]},
            }]})
    else:
        event = {
            "eventId": "e1", "name": "changed", "timestamp": "2026-10-31T12:00:00Z",
            "data": {"value": "untrusted"},
        }
        if method == "events/poll":
            emit(id=key, result={
                "events": [event, event], "cursor": "after", "truncated": False,
                "nextPollMs": 60000, "hasMore": False,
            })
        elif method == "events/stream":
            meta = {"io.modelcontextprotocol/subscriptionId": key}
            disconnect = params["arguments"].get("topic") == "disconnect"
            resumed = disconnect and params["cursor"] == "alive"
            emit(method="notifications/events/active", params={
                "_meta": meta, "cursor": params["cursor"], "truncated": False, "heartbeatMs": 30000,
            })
            emit(method="notifications/events/event", params={**event, "_meta": meta, "cursor": "after"})
            emit(method="notifications/events/heartbeat", params={
                "_meta": meta, "cursor": "resumed" if resumed else "alive",
            })
            if disconnect and not resumed:
                break
        elif method == "events/subscribe":
            if params["arguments"].get("topic") == "reject":
                emit(id=key, error={"code": -32027, "message": str(params["delivery"])})
                continue
            subscriptions += 1
            lifetime = timedelta(seconds=1 if subscriptions == 1 else 60)
            emit(id=key, result={
                "id": "remote-sub", "cursor": f"watermark-{subscriptions}", "truncated": False,
                "refreshBefore": (datetime.now(timezone.utc) + lifetime).isoformat(),
            })
        elif method == "events/unsubscribe":
            emit(id=key, result={})
        else:
            emit(id=key, error={"code": -32601, "message": "method not found"})
