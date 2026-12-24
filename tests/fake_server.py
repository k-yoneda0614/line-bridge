"""Stands in for `ssh ... line_mcp.py`. Logs its start, every request and its exit.

usage: fake_server.py LOG [MODE]
"""

import json
import sys
import time
from pathlib import Path

log_path, mode = Path(sys.argv[1]), (sys.argv[2:] or ["ok"])[0]


def log(line: str) -> None:
    with log_path.open("a") as f:
        f.write(line + "\n")


log("start")
if mode == "refused":
    sys.exit("ssh: connect to host example port 22: Connection refused")
if mode == "silent":
    time.sleep(60)
pings = 0
for raw in sys.stdin:
    msg = json.loads(raw)
    method = msg["method"]
    log(method if method != "tools/call" else f"call {msg['params']['name']}")
    if "id" not in msg:
        continue
    if method == "ping" and mode == "stale":
        continue
    if method == "tools/call" and mode == "hang":
        continue
    if method == "tools/call" and mode == "die":
        sys.exit(1)
    result = {"echo": msg["params"]} if method == "tools/call" else {}
    print("noise that is not JSON")
    print(json.dumps({"jsonrpc": "2.0", "method": "notifications/message", "params": {}}))
    print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}), flush=True)
log("exit")
