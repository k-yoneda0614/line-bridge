"""Local stand-in for a line MCP server that runs on another Mac.

Usage: line_lazy.py [options] COMMAND [ARG...]

COMMAND starts the real server (line_mcp.py), typically over ssh. This process
answers initialize and tools/list by itself from line_tools.json, runs COMMAND
only when a tool is called, and closes it after --idle seconds without a call.
A chat that never uses LINE therefore never opens a connection.

A tool call is passed on at most once. A kept connection is pinged before it is
reused, so a reconnect only ever happens before the call has been written. After
that, a timeout or a lost connection is reported and never retried: a send may
already have gone out.

Standard library only: one of these runs for every open chat.
"""

import argparse
import asyncio
import json
import os
import signal
import sys
from pathlib import Path
from typing import Any

TOOLS_FILE = Path(__file__).resolve().with_name("line_tools.json")
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MAX_LINE = 64 * 1024 * 1024
PING_TIMEOUT = 10
CLOSE_GRACE = 2


class Unreachable(Exception):
    """The server could not be reached. The tool call was not passed on."""


class NoResult(Exception):
    """The tool call was passed on, but no result came back."""


class Connection:
    """One running COMMAND. Requests are strictly one at a time."""

    def __init__(self, proc: asyncio.subprocess.Process) -> None:
        self.proc = proc
        self.last_id = 0
        self.stderr: list[str] = []
        self.stderr_task = asyncio.create_task(self._read_stderr())

    @classmethod
    async def start(cls, command: list[str]) -> "Connection":
        # Own process group, so that ssh's ProxyCommand is stopped together with ssh.
        proc = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=MAX_LINE,
            start_new_session=True,
        )
        return cls(proc)

    async def _read_stderr(self) -> None:
        while line := await self.proc.stderr.readline():
            self.stderr = [*self.stderr[-2:], line.decode(errors="replace").strip()]

    async def handshake(self, version: str) -> None:
        client = {"name": "line-lazy", "version": "1"}
        await self.request("initialize", {"protocolVersion": version, "capabilities": {}, "clientInfo": client})
        await self._write({"method": "notifications/initialized"})

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """Return the response message. Raises ConnectionError when the command ends first."""
        self.last_id += 1
        await self._write({"id": self.last_id, "method": method, "params": params})
        while line := await self.proc.stdout.readline():
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if isinstance(msg, dict) and msg.get("id") == self.last_id and "method" not in msg:
                return msg
        raise ConnectionError("the connection was closed")

    async def _write(self, msg: dict[str, Any]) -> None:
        self.proc.stdin.write(encode(msg))
        await self.proc.stdin.drain()

    async def close(self) -> None:
        """End of input stops the server and then ssh; signals are the fallback."""
        try:
            self.proc.stdin.close()
            await self._wait_exit()
            if self.proc.returncode is None:
                self._signal(signal.SIGTERM)
                await self._wait_exit()
            await asyncio.wait([self.stderr_task], timeout=0.5)  # the last words of a failed ssh
        finally:
            if self.proc.returncode is None:
                self._signal(signal.SIGKILL)
            self.stderr_task.cancel()

    async def _wait_exit(self) -> None:
        try:
            await asyncio.wait_for(self.proc.wait(), CLOSE_GRACE)
        except TimeoutError:
            pass

    def _signal(self, sig: int) -> None:
        try:
            os.killpg(self.proc.pid, sig)
        except ProcessLookupError:
            pass


class LazyServer:
    def __init__(self, command: list[str], idle: float, connect_timeout: float, call_timeout: float) -> None:
        self.command = command
        self.idle = idle
        self.connect_timeout = connect_timeout
        self.call_timeout = call_timeout
        self.version = PROTOCOL_VERSIONS[0]
        self.lock = asyncio.Lock()
        self.conn: Connection | None = None
        self.idle_task: asyncio.Task | None = None

    async def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        async with self.lock:
            if self.idle_task:
                self.idle_task.cancel()
            try:
                conn = await self._ready()
                # From here on the call may have been carried out: never repeat it.
                try:
                    response = await asyncio.wait_for(
                        conn.request("tools/call", {"name": name, "arguments": arguments}), self.call_timeout
                    )
                except TimeoutError:
                    raise NoResult(f"no result within {self.call_timeout:g} seconds") from None
                except (OSError, ValueError) as e:
                    raise NoResult(str(e) or type(e).__name__) from None
            except BaseException:  # including cancellation: a late answer must not reach the next call
                await self._drop()
                raise
            self.idle_task = asyncio.create_task(self._close_when_idle())
            return response

    async def _ready(self) -> Connection:
        if self.conn:
            try:
                await asyncio.wait_for(self.conn.request("ping", {}), min(PING_TIMEOUT, self.connect_timeout))
                return self.conn
            except (TimeoutError, OSError, ValueError):
                await self._drop()
        try:
            self.conn = await Connection.start(self.command)
        except OSError as e:
            raise Unreachable(str(e)) from None
        try:
            await asyncio.wait_for(self.conn.handshake(self.version), self.connect_timeout)
        except (TimeoutError, OSError, ValueError) as e:
            timed_out = isinstance(e, TimeoutError)
            reason = f"no answer within {self.connect_timeout:g} seconds" if timed_out else str(e)
            conn = self.conn
            await self._drop()
            # ssh explains itself on stderr, e.g. "Connection refused".
            raise Unreachable(": ".join([reason, *filter(None, [" / ".join(conn.stderr)])])) from None
        return self.conn

    async def _close_when_idle(self) -> None:
        await asyncio.sleep(self.idle)
        async with self.lock:
            await self._drop()

    async def close(self) -> None:
        if self.idle_task:
            self.idle_task.cancel()
        await self._drop()

    async def _drop(self) -> None:
        conn, self.conn = self.conn, None
        if conn:
            await conn.close()


def encode(msg: dict[str, Any]) -> bytes:
    return json.dumps({"jsonrpc": "2.0", **msg}, ensure_ascii=False).encode() + b"\n"


def tool_error(text: str) -> dict[str, Any]:
    return {"result": {"content": [{"type": "text", "text": text}], "isError": True}}


class Proxy:
    """The MCP server Claude Code talks to on stdin and stdout."""

    def __init__(self, server: LazyServer) -> None:
        self.server = server
        self.info = json.loads(TOOLS_FILE.read_text())
        self.tool_names = {t["name"] for t in self.info["tools"]}
        self.calls: dict[Any, asyncio.Task] = {}

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader(limit=MAX_LINE)
        await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
        reading = asyncio.create_task(self._read(reader))
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, reading.cancel)
        await asyncio.wait([reading])
        calls = list(self.calls.values())
        for task in calls:
            task.cancel()
        await asyncio.gather(*calls, return_exceptions=True)
        await self.server.close()

    async def _read(self, reader: asyncio.StreamReader) -> None:
        while line := await reader.readline():
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if isinstance(msg, dict) and "method" in msg:
                self.handle(msg)

    def handle(self, msg: dict[str, Any]) -> None:
        method, params, msg_id = msg["method"], msg.get("params") or {}, msg.get("id")
        if method == "notifications/cancelled":
            if task := self.calls.get(params.get("requestId")):
                task.cancel()
        elif msg_id is None:
            pass
        elif method == "initialize":
            if params.get("protocolVersion") in PROTOCOL_VERSIONS:
                self.server.version = params["protocolVersion"]
            self.reply(msg_id, {"result": {
                "protocolVersion": self.server.version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "line", "version": ""},
                "instructions": self.info["instructions"],
            }})
        elif method == "ping":
            self.reply(msg_id, {"result": {}})
        elif method == "tools/list":
            self.reply(msg_id, {"result": {"tools": self.info["tools"]}})
        elif method == "tools/call" and params.get("name") in self.tool_names:
            task = asyncio.create_task(self.call(msg_id, params["name"], params.get("arguments") or {}))
            self.calls[msg_id] = task
            task.add_done_callback(lambda _: self.calls.pop(msg_id, None))
        elif method == "tools/call":
            self.reply(msg_id, {"error": {"code": -32602, "message": f"Unknown tool: {params.get('name')}"}})
        else:
            self.reply(msg_id, {"error": {"code": -32601, "message": f"Method not found: {method}"}})

    async def call(self, msg_id: Any, name: str, arguments: dict[str, Any]) -> None:
        sending = name.startswith("line_send_")
        try:
            response = await self.server.call(name, arguments)
            answer = {k: response[k] for k in ("result", "error") if k in response}
        except Unreachable as e:
            answer = tool_error(
                f"Could not connect to the Mac that runs the LINE bridge ({e}). "
                + ("Nothing was sent." if sending else "Nothing was read.")
            )
        except NoResult as e:
            answer = tool_error(
                f"The connection to the LINE bridge gave no result ({e}). "
                + (
                    "The message MAY ALREADY HAVE BEEN SENT. Do not send it again; check with line_read_messages first."
                    if sending
                    else "It was not retried."
                )
            )
        self.reply(msg_id, answer)

    def reply(self, msg_id: Any, answer: dict[str, Any]) -> None:
        sys.stdout.buffer.write(encode({"id": msg_id, **answer}))
        sys.stdout.buffer.flush()


def main() -> None:
    ap = argparse.ArgumentParser(description="Connect to a remote line MCP server only while its tools are used.")
    ap.add_argument("--idle", type=float, default=30, help="seconds to keep an unused connection (default 30)")
    ap.add_argument("--connect-timeout", type=float, default=30, help="seconds to wait for a connection (default 30)")
    ap.add_argument("--call-timeout", type=float, default=180, help="seconds to wait for one tool call (default 180)")
    ap.add_argument("command", nargs=argparse.REMAINDER, metavar="COMMAND", help="command that starts line_mcp.py")
    a = ap.parse_args()
    command = a.command[1:] if a.command[:1] == ["--"] else a.command
    if not command:
        ap.error("COMMAND is required")
    asyncio.run(Proxy(LazyServer(command, a.idle, a.connect_timeout, a.call_timeout)).run())


if __name__ == "__main__":
    main()
