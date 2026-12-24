"""Write mcp/line_tools.json: the tool list line_lazy.py answers with while disconnected.

Run after changing a tool or the instructions in mcp/line_mcp.py.
"""

import asyncio
import json
import sys
from pathlib import Path

MCP_DIR = Path(__file__).resolve().parents[1] / "mcp"
sys.path.insert(0, str(MCP_DIR))
import line_mcp  # noqa: E402


def dump() -> str:
    tools = asyncio.run(line_mcp.mcp.list_tools())
    info = {
        "instructions": line_mcp.mcp.instructions,
        "tools": [t.model_dump(mode="json", by_alias=True, exclude_none=True) for t in tools],
    }
    return json.dumps(info, ensure_ascii=False, indent=2) + "\n"


if __name__ == "__main__":
    (MCP_DIR / "line_tools.json").write_text(dump())
