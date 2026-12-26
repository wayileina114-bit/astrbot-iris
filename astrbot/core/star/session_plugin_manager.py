"""Apply the configured plugin restrictions for a message session."""

from astrbot.core import logger, sp
from astrbot.core.agent.mcp_client import MCPTool
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.star.star import star_map


class SessionPluginManager:
    """Manage plugin availability for individual message sessions."""

    @staticmethod
    async def _read_disabled_plugins(session_id: str) -> frozenset[str]:
        config = await sp.get_async(
            scope="umo",
            scope_id=session_id,
            key="session_plugin_config",
            default={},
        )
        return frozenset(config.get(session_id, {}).get("disabled_plugins", []))

    @staticmethod
    async def is_plugin_enabled_for_session(
        session_id: str,
        plugin_name: str,
    ) -> bool:
        return plugin_name not in await SessionPluginManager._read_disabled_plugins(
            session_id,
        )

    @staticmethod
    async def _event_disabled_plugins(event: AstrMessageEvent) -> frozenset[str]:
        session_id = event.unified_msg_origin
        option = event.get_extra("_session_disabled_plugins")
        if option is not None and option[0] == session_id:
            return option[1]
        # Keep pipeline dispatch consistent and avoid preference queries on every hook.
        disabled = await SessionPluginManager._read_disabled_plugins(session_id)
        event.set_extra("_session_disabled_plugins", (session_id, disabled))
        return disabled

    @staticmethod
    def tool_plugin_name(tool: FunctionTool) -> str | None:
        if isinstance(tool, MCPTool) or not tool.handler_module_path:
            return None
        path = tool.handler_module_path
        plugin = star_map.get(path)
        if plugin is None:
            # Handlers may live beside main.py or in nested plugin modules.
            for module, candidate in star_map.items():
                package = module.removesuffix(".main")
                if path == package or path.startswith(package + "."):
                    plugin = candidate
                    break
        return plugin.name if plugin and not plugin.reserved else None

    @staticmethod
    async def filter_tools_by_session(
        event: AstrMessageEvent,
        tools: ToolSet | None,
    ) -> ToolSet | None:
        if not tools or tools.empty():
            return tools
        disabled = await SessionPluginManager._event_disabled_plugins(event)
        if not disabled:
            return tools
        allowed = [
            tool
            for tool in tools.tools
            if SessionPluginManager.tool_plugin_name(tool) not in disabled
        ]
        return tools if len(allowed) == len(tools.tools) else ToolSet(allowed)

    @staticmethod
    async def filter_handlers_by_session(
        event: AstrMessageEvent,
        handlers: list,
    ) -> list:
        if not handlers:
            return handlers
        disabled = await SessionPluginManager._event_disabled_plugins(event)
        filtered = []
        for handler in handlers:
            plugin = star_map.get(handler.handler_module_path)
            if not plugin or plugin.reserved:
                filtered.append(handler)
            elif plugin.name is not None:
                if plugin.name in disabled:
                    logger.debug(
                        "Plugin %s is disabled in session %s; skipping handler %s.",
                        plugin.name,
                        event.unified_msg_origin,
                        handler.handler_name,
                    )
                else:
                    filtered.append(handler)
        return filtered
