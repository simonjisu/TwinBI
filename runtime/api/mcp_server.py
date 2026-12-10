"""Fixed first-party stdio entrypoint. Never imports the HTTP app or runs migrations."""

import asyncio
from importlib.metadata import version

import anyio
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import Tool, ListToolsResult, CallToolResult, TextContent

from analysis_scope import connect
from mcp_contract import APPROVED, SERVER_ID, SDK_VERSION, build_pin, encoded
from mcp_functions import execute_grant
from postgres_source import SourceRejected
from superset_client import SupersetError


async def list_tools(ctx, params):
    cursor = params.cursor if params else None
    if cursor not in (None, "remaining"):
        raise ValueError("invalid cursor")
    tools = list(APPROVED.values())
    page = tools[:2] if cursor is None else tools[2:]
    return ListToolsResult(
        tools=[Tool.model_validate(item["tool"]) for item in page],
        next_cursor="remaining" if cursor is None else None,
    )


async def call_tool(ctx, params):
    try:
        metadata = dict(ctx.meta or {})
        if set(metadata) - {"twinbi_scope", "progressToken"}:
            raise SourceRejected("mcp_scope_invalid")
        output = await anyio.to_thread.run_sync(
            execute_grant,
            connect,
            metadata.get("twinbi_scope"),
            params.name,
            params.arguments or {},
        )
        return CallToolResult(
            content=[TextContent(type="text", text=encoded(output))],
            structured_content=output,
        )
    except SourceRejected as error:
        reason = error.reason
    except SupersetError:
        reason = "mcp_source_unavailable"
    except Exception:
        reason = "mcp_tool_failed"
    return CallToolResult(
        content=[TextContent(type="text", text=reason)],
        structured_content={"error": reason},
        is_error=True,
    )


async def main():
    if version("mcp") != SDK_VERSION:
        raise RuntimeError("MCP SDK pin mismatch")
    server = Server(
        SERVER_ID, version=build_pin(), on_list_tools=list_tools, on_call_tool=call_tool
    )
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())
