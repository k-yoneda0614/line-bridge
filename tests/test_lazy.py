import json
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import dump_tools  # noqa: E402


class Client:
    """Drives line_lazy.py over pipes, the way Claude Code does."""

    def __init__(self, log: Path, mode: str, *options: str) -> None:
        self.log_path = log
        fake = [sys.executable, str(ROOT / "tests" / "fake_server.py"), str(log), mode]
        self.proc = subprocess.Popen(
            [sys.executable, str(ROOT / "mcp" / "line_lazy.py"), *options, *fake],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )

    def send(self, method: str, params: dict | None = None, msg_id: int | None = None) -> None:
        msg = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if msg_id is not None:
            msg["id"] = msg_id
        self.proc.stdin.write(json.dumps(msg).encode() + b"\n")
        self.proc.stdin.flush()

    def recv(self) -> dict:
        return json.loads(self.proc.stdout.readline())

    def request(self, method: str, params: dict | None = None, msg_id: int = 1) -> dict:
        self.send(method, params, msg_id)
        response = self.recv()
        assert response["id"] == msg_id
        return response

    def call(self, name: str, **arguments) -> dict:
        return self.request("tools/call", {"name": name, "arguments": arguments})

    def log(self) -> list[str]:
        return self.log_path.read_text().split("\n")[:-1] if self.log_path.exists() else []

    def wait_log(self, line: str) -> None:
        deadline = time.monotonic() + 5
        while line not in self.log():
            assert time.monotonic() < deadline, f"{line!r} not in {self.log()}"
            time.sleep(0.02)


@pytest.fixture
def client(tmp_path):
    clients = []

    def start(mode: str = "ok", *options: str) -> Client:
        clients.append(Client(tmp_path / "log", mode, *options))
        return clients[-1]

    yield start
    for c in clients:
        c.proc.kill()
        c.proc.wait()


def error_text(response: dict) -> str:
    assert response["result"]["isError"] is True
    return response["result"]["content"][0]["text"]


def test_tool_list_file_matches_the_server():
    assert (ROOT / "mcp" / "line_tools.json").read_text() == dump_tools.dump(), "run scripts/dump_tools.py"


def test_startup_and_tool_list_do_not_connect(client):
    c = client()
    assert c.request("server/discover")["error"]["code"] == -32601  # Claude Code then falls back to initialize
    init = c.request("initialize", {"protocolVersion": "2025-06-18"})["result"]
    assert init["protocolVersion"] == "2025-06-18" and "third parties" in init["instructions"]
    c.send("notifications/initialized")
    assert len(c.request("tools/list")["result"]["tools"]) == 7
    assert c.request("ping")["result"] == {}
    assert c.request("tools/call", {"name": "nope"})["error"]["code"] == -32602
    c.proc.stdin.close()
    assert c.proc.wait(5) == 0
    assert c.log() == []


def test_call_is_passed_on_and_connection_closes_when_idle(client):
    c = client("ok", "--idle", "0.5")
    r = c.call("line_read_messages", chat_id="!r", limit=3)
    assert r["result"]["echo"] == {"name": "line_read_messages", "arguments": {"chat_id": "!r", "limit": 3}}
    c.call("line_status")
    assert c.log().count("start") == 1  # reused
    c.wait_log("exit")
    c.call("line_status")
    assert c.log().count("start") == 2


def test_closing_the_chat_closes_the_connection(client):
    c = client()
    c.call("line_status")
    c.proc.send_signal(signal.SIGTERM)
    assert c.proc.wait(5) == 0
    c.wait_log("exit")


@pytest.mark.parametrize("mode, reason", [("refused", "Connection refused"), ("silent", "no answer within 0.5 seconds")])
def test_unreachable_host_is_an_error_with_the_reason(client, mode, reason):
    c = client(mode, "--connect-timeout", "0.5")
    text = error_text(c.call("line_send_message", chat_id="!r", text="x"))
    assert reason in text and "Nothing was sent" in text
    assert c.log() == ["start"]


@pytest.mark.parametrize("mode", ["hang", "die"])
@pytest.mark.parametrize("tool", ["line_send_message", "line_send_media"])
def test_send_without_a_result_is_never_repeated(client, mode, tool):
    c = client(mode, "--call-timeout", "0.5")
    assert "MAY ALREADY HAVE BEEN SENT" in error_text(c.call(tool, chat_id="!r"))
    time.sleep(0.5)
    assert c.log().count("start") == 1
    assert c.log().count(f"call {tool}") == 1


def test_dead_kept_connection_is_replaced_before_the_send(client):
    c = client("stale", "--connect-timeout", "2")
    c.call("line_status")
    # The fake never answers ping, so the proxy must give up on it and reconnect.
    c.call("line_send_message", chat_id="!r", text="x")
    log = c.log()
    assert log.count("start") == 2 and log.count("call line_send_message") == 1
    assert log.index("ping") < log.index("call line_send_message")


def test_cancelled_call_does_not_leak_into_the_next_one(client):
    c = client("hang")
    c.send("tools/call", {"name": "line_send_message", "arguments": {}}, 7)
    c.send("tools/call", {"name": "line_send_media", "arguments": {}}, 8)  # waits for its turn
    c.wait_log("call line_send_message")
    c.send("notifications/cancelled", {"requestId": 8})
    c.send("notifications/cancelled", {"requestId": 7})
    c.wait_log("exit")
    assert c.request("ping", msg_id=9)["result"] == {}
    assert "call line_send_media" not in c.log()
