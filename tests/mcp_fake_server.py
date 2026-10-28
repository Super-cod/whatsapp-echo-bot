"""A tiny local MCP server used by the tests (stdio). Nothing is downloaded."""
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

server = MCPServer("fake")
NOTES: list[str] = []


@server.tool(annotations=ToolAnnotations(read_only_hint=True))
def get_price(symbol: str) -> str:
    """Latest price for a ticker symbol."""
    return f"{symbol.upper()} is trading at 1417.50"


@server.tool()
def add_note(text: str) -> str:
    """Save a note on the server (changes data, so the agent must ask first)."""
    NOTES.append(text)
    return f"saved note #{len(NOTES)}"


@server.tool(annotations=ToolAnnotations(read_only_hint=True))
def whoami() -> str:
    """Which sandbox this server copy runs in (set by the test sandbox)."""
    import os
    return f"{os.environ.get('SBX_NAME', 'host')} pid={os.getpid()}"


@server.tool(annotations=ToolAnnotations(read_only_hint=True))
def fail() -> str:
    """Always fails."""
    raise ValueError("something broke")


if __name__ == "__main__":
    server.run("stdio")
