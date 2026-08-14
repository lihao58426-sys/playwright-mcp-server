"""最简 MCP 测试服务器"""
import asyncio
import sys
import logging

logging.basicConfig(level=logging.INFO, stream=sys.stderr)
logger = logging.getLogger("test-mcp")

from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.types import Tool, TextContent, ListToolsResult, CallToolResult, CallToolRequestParams, ListToolsRequest

server = Server("test-mcp")

TOOLS = [
    Tool(
        name="hello",
        description="返回一句问候",
        inputSchema={"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
    ),
]

async def handle_list_tools(ctx, request):
    return ListToolsResult(tools=TOOLS)

async def handle_call_tool(ctx, params):
    if params.name == "hello":
        name = (params.arguments or {}).get("name", "World")
        return CallToolResult(content=[TextContent(type="text", text=f"Hello, {name}!")])
    return CallToolResult(content=[TextContent(type="text", text="Unknown tool")], isError=True)

server.add_request_handler("tools/list", ListToolsRequest, handle_list_tools)
server.add_request_handler("tools/call", CallToolRequestParams, handle_call_tool)

async def main():
    logger.info("Test MCP Server starting...")
    init_opts = server.create_initialization_options()
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, init_opts)

if __name__ == "__main__":
    asyncio.run(main())
