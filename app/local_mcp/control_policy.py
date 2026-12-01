"""Small, fixed MCP operations allowed through the reserved control admission."""
AUTH_TOOLS = frozenset({"get_auth_status", "authenticate"})
HEALTH_TOOLS = frozenset({"get_mcp_health", "request_mcp_restart"})
CONTROL_TOOLS = AUTH_TOOLS | HEALTH_TOOLS | {"get_content_guide"}
CONTROL_METHODS = frozenset({"initialize", "ping", "notifications/initialized", "notifications/cancelled",
                            "tools/list", "resources/list", "resources/templates/list", "prompts/list"})
