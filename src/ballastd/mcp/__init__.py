"""Built-in MCP server: JSON-RPC 2.0 over stdio or streamable HTTP."""

from ballastd.mcp.server import SUPPORTED_PROTOCOL_VERSIONS, TOOLS, McpServer, Tool, ToolFailure

__all__ = ["SUPPORTED_PROTOCOL_VERSIONS", "TOOLS", "McpServer", "Tool", "ToolFailure"]
