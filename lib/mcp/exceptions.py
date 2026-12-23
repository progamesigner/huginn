class MCPError(Exception):
    pass


class MCPToolError(MCPError):
    def __init__(self, code: str | None = None) -> None:
        super().__init__('MCP tool returned an error')
        self.code = code


class MCPConnectionError(MCPError):
    pass


class UnknownMCPServerError(MCPError):
    pass


class DynamicMCPFailure(MCPConnectionError):
    def __init__(self) -> None:
        super().__init__('dynamic MCP server failed')


class MCPPolicyError(ValueError):
    def __init__(self, path: str, reason: str) -> None:
        super().__init__(f'dynamic_mcp.{path}: {reason}')


class MCPConnectionRetired(MCPConnectionError):
    def __init__(self) -> None:
        super().__init__('dynamic MCP connection is retired')
