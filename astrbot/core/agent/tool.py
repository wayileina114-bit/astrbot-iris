import copy
import json
from collections.abc import AsyncGenerator, Awaitable, Callable
from typing import Any, Generic

import jsonschema
import mcp
from deprecated import deprecated
from pydantic import Field, model_validator
from pydantic.dataclasses import dataclass

from astrbot.core.companion.prompt_cache import canonicalize_tool_schemas
from astrbot.core.message.message_event_result import MessageEventResult

from .run_context import ContextWrapper, TContext

ParametersType = dict[str, Any]
ToolExecResult = str | mcp.types.CallToolResult


@dataclass
class ToolSchema:
    """A class representing the schema of a tool for function calling."""

    name: str
    """The name of the tool."""

    description: str
    """The description of the tool."""

    parameters: ParametersType
    """The parameters of the tool, in JSON Schema format."""

    @model_validator(mode="after")
    def validate_parameters(self) -> "ToolSchema":
        jsonschema.validate(
            self.parameters, jsonschema.Draft202012Validator.META_SCHEMA
        )
        return self


@dataclass
class FunctionTool(ToolSchema, Generic[TContext]):
    """A callable tool, for function calling."""

    handler: (
        Callable[..., Awaitable[str | None] | AsyncGenerator[MessageEventResult, None]]
        | None
    ) = None
    """a callable that implements the tool's functionality. It should be an async function."""

    handler_module_path: str | None = None
    """
    The module path of the handler function. This is empty when the origin is mcp.
    This field must be retained, as the handler will be wrapped in functools.partial during initialization,
    causing the handler's __module__ to be functools
    """
    active: bool = True
    """
    Whether the tool is active. This field is a special field for AstrBot.
    You can ignore it when integrating with other frameworks.
    """
    is_background_task: bool = False
    """
    Declare this tool as a background task. Background tasks return immediately
    with a task identifier while the real work continues asynchronously.
    """

    def __repr__(self) -> str:
        return f"FuncTool(name={self.name}, parameters={self.parameters}, description={self.description})"

    async def call(self, context: ContextWrapper[TContext], **kwargs) -> ToolExecResult:
        """Run the tool with the given arguments. The handler field has priority."""
        raise NotImplementedError(
            "FunctionTool.call() must be implemented by subclasses or set a handler."
        )


@dataclass
class ToolSet:
    """A set of function tools that can be used in function calling.

    This class provides methods to add, remove, and retrieve tools, as well as
    convert the tools to different API formats (OpenAI, Anthropic, Google GenAI).
    """

    tools: list[FunctionTool] = Field(default_factory=list)

    def empty(self) -> bool:
        """Check if the tool set is empty."""
        return len(self.tools) == 0

    def add_tool(self, tool: FunctionTool) -> None:
        """Add a tool to the set.

        If a tool with the same name already exists:
        - Prefer the one that is active (active=True)
        - If both have the same active state, use the new one (overwrite)
        """
        for i, existing_tool in enumerate(self.tools):
            if existing_tool.name == tool.name:
                # Use getattr with a default of True for compatibility with tools
                # that may not define an `active` attribute (e.g., mocks).
                existing_active = bool(getattr(existing_tool, "active", True))
                new_active = bool(getattr(tool, "active", True))
                # Overwrite if new tool is active, or if existing tool is not active
                if new_active or not existing_active:
                    self.tools[i] = tool
                    self._invalidate_schema_cache()
                return
        self.tools.append(tool)
        self._invalidate_schema_cache()

    def remove_tool(self, name: str) -> None:
        """Remove a tool by its name."""
        self.tools = [tool for tool in self.tools if tool.name != name]
        self._invalidate_schema_cache()

    def _invalidate_schema_cache(self) -> None:
        cache = getattr(self, "_openai_schema_cache", None)
        if cache is not None:
            cache.clear()

    def get_tool(self, name: str) -> FunctionTool | None:
        """Get a tool by its name."""
        for tool in self.tools:
            if tool.name == name:
                return tool
        return None

    def get_light_tool_set(self) -> "ToolSet":
        """Return a light tool set with only name/description."""
        light_tools = []
        for tool in self.tools:
            if hasattr(tool, "active") and not tool.active:
                continue
            light_params = {
                "type": "object",
                "properties": {},
            }
            light_tools.append(
                FunctionTool(
                    name=tool.name,
                    parameters=light_params,
                    description=tool.description,
                    handler=None,
                )
            )
        return ToolSet(light_tools)

    def get_param_only_tool_set(self) -> "ToolSet":
        """Return a tool set with name/parameters only (no description)."""
        param_tools = []
        for tool in self.tools:
            if hasattr(tool, "active") and not tool.active:
                continue
            params = (
                copy.deepcopy(tool.parameters)
                if tool.parameters
                else {"type": "object", "properties": {}}
            )
            param_tools.append(
                FunctionTool(
                    name=tool.name,
                    parameters=params,
                    description="",
                    handler=None,
                )
            )
        return ToolSet(param_tools)

    @deprecated(reason="Use add_tool() instead", version="4.0.0")
    def add_func(
        self,
        name: str,
        func_args: list,
        desc: str,
        handler: Callable[..., Awaitable[Any]],
    ) -> None:
        """Add a function tool to the set."""
        params = {
            "type": "object",  # hard-coded here
            "properties": {},
        }
        for param in func_args:
            params["properties"][param["name"]] = {
                "type": param["type"],
                "description": param["description"],
            }
        _func = FunctionTool(
            name=name,
            parameters=params,
            description=desc,
            handler=handler,
        )
        self.add_tool(_func)

    @deprecated(reason="Use remove_tool() instead", version="4.0.0")
    def remove_func(self, name: str) -> None:
        """Remove a function tool by its name."""
        self.remove_tool(name)

    @deprecated(reason="Use get_tool() instead", version="4.0.0")
    def get_func(self, name: str) -> FunctionTool | None:
        """Get all function tools."""
        return self.get_tool(name)

    @property
    def func_list(self) -> list[FunctionTool]:
        """Get the list of function tools."""
        return self.tools

    @staticmethod
    def _clone_schema_value(value: Any) -> Any:
        val_type = type(value)
        if val_type is dict:
            return {k: ToolSet._clone_schema_value(v) for k, v in value.items()}
        if val_type is list:
            return [ToolSet._clone_schema_value(item) for item in value]
        if val_type is tuple:
            return tuple(ToolSet._clone_schema_value(item) for item in value)
        if val_type in (str, int, float, bool, type(None)):
            return value
        return copy.deepcopy(value)

    def _schema_cache_signature(self) -> tuple:
        return tuple(
            (
                id(tool),
                tool.name,
                tool.description,
                id(tool.parameters),
            )
            for tool in self.tools
        )

    @staticmethod
    def _strip_local_flags_canonical(
        value: Any, *, _is_name_map: bool = False, _literal: bool = False
    ) -> Any:
        if isinstance(value, dict):
            result: dict[str, Any] = {}
            for key in sorted(value):
                # Only schema keywords can be flags. Names and JSON instance
                # values may contain literally any key, even in nested objects.
                keyword = not (_is_name_map or _literal)
                if keyword and key in {"_no_save", "cache_control"}:
                    continue
                result[key] = ToolSet._strip_local_flags_canonical(
                    value[key],
                    _is_name_map=keyword
                    and key
                    in {
                        "properties",
                        "patternProperties",
                        "$defs",
                        "definitions",
                        "dependentSchemas",
                        "dependencies",
                    },
                    _literal=_literal
                    or (
                        keyword
                        and key
                        in {
                            "default",
                            "const",
                            "enum",
                            "examples",
                            "example",
                            "dependentRequired",
                        }
                    ),
                )
            return result
        if isinstance(value, (list, tuple)):
            return [
                ToolSet._strip_local_flags_canonical(item, _literal=_literal)
                for item in value
            ]
        return value

    @staticmethod
    def _schema_values_equal(a: Any, b: Any) -> bool:
        """Type-aware recursive equality so 0/False and 1/True never collide."""
        if type(a) is not type(b):
            return False
        if isinstance(a, dict):
            if len(a) != len(b):
                return False
            if all(type(k) is str for k in a) and all(type(k) is str for k in b):
                for key, val in a.items():
                    if key not in b or not ToolSet._schema_values_equal(val, b[key]):
                        return False
                return True
            b_typed = {(type(k), k): v for k, v in b.items()}
            if len(b_typed) != len(b):
                return False
            for key, val in a.items():
                tkey = (type(key), key)
                if tkey not in b_typed or not ToolSet._schema_values_equal(
                    val, b_typed[tkey]
                ):
                    return False
            return True
        if isinstance(a, (list, tuple)):
            if len(a) != len(b):
                return False
            return all(
                ToolSet._schema_values_equal(x, y)
                for x, y in zip(a, b, strict=True)
            )
        if isinstance(a, (set, frozenset)):
            if len(a) != len(b):
                return False
            return {(type(x), x) for x in a} == {(type(y), y) for y in b}
        return a == b

    def openai_schema(
        self,
        omit_empty_parameter_field: bool = False,
        *,
        strip_local_flags: bool = False,
    ) -> list[dict]:
        """Convert tools to OpenAI API function calling schema format."""
        cache = getattr(self, "_openai_schema_cache", None)
        sig = self._schema_cache_signature()
        cache_key = (bool(omit_empty_parameter_field), bool(strip_local_flags))
        if cache is not None:
            hit = cache.get(cache_key)
            if (
                hit is not None
                and hit[0] == sig
                and all(
                    self._schema_values_equal(tool.parameters, saved_params)
                    for tool, saved_params in zip(self.tools, hit[1], strict=True)
                )
            ):
                return [self._clone_schema_value(item) for item in hit[2]]
        else:
            cache = {}
            self._openai_schema_cache = cache

        result = []
        # Stable ordering preserves prompt-cache prefixes for compatible providers.
        for tool in sorted(self.tools, key=lambda tool: tool.name):
            func_body: dict[str, Any] = {}
            if tool.description:
                func_body["description"] = tool.description
            func_body["name"] = tool.name

            if tool.parameters is not None:
                if (
                    tool.parameters and tool.parameters.get("properties")
                ) or not omit_empty_parameter_field:
                    if strip_local_flags:
                        func_body["parameters"] = self._strip_local_flags_canonical(
                            tool.parameters
                        )
                    else:
                        func_body["parameters"] = canonicalize_tool_schemas(
                            [{"name": tool.name, "parameters": tool.parameters}]
                        )[0]["parameters"]

            result.append({"function": func_body, "type": "function"})
        saved_params = tuple(
            self._clone_schema_value(tool.parameters) for tool in self.tools
        )
        cache[cache_key] = (sig, saved_params, tuple(result))
        return [self._clone_schema_value(item) for item in result]

    def anthropic_schema(self) -> list[dict]:
        """Convert tools to Anthropic API format.

        Returns:
            Tool definitions with object input schemas.

        Raises:
            ValueError: If a tool explicitly declares a non-object root type.
        """
        result = []
        for tool in sorted(self.tools, key=lambda item: item.name):
            input_schema = {"type": "object"}
            if tool.parameters:
                if tool.parameters.get("type", "object") != "object":
                    raise ValueError(
                        f"Anthropic tool '{tool.name}' input schema must have an object root."
                    )
                # Preserve reference targets and all other JSON Schema constraints.
                input_schema.update(
                    canonicalize_tool_schemas(
                        [{"name": tool.name, "parameters": tool.parameters}]
                    )[0]["parameters"]
                )
                input_schema.setdefault("properties", {})
                input_schema.setdefault("required", [])
            tool_def = {"name": tool.name, "input_schema": input_schema}
            if tool.description:
                tool_def["description"] = tool.description
            result.append(tool_def)
        return result

    def google_schema(self) -> dict:
        """Convert tools to Google GenAI API format."""

        def convert_schema(schema: dict) -> dict:
            """Convert schema to Gemini API format."""
            supported_types = {
                "string",
                "number",
                "integer",
                "boolean",
                "array",
                "object",
                "null",
            }
            supported_formats = {
                "string": {"enum", "date-time"},
                "integer": {"int32", "int64"},
                "number": {"float", "double"},
            }

            if "anyOf" in schema:
                return {"anyOf": [convert_schema(s) for s in schema["anyOf"]]}

            result = {}

            # Avoid side effects by not modifying the original schema
            origin_type = schema.get("type")
            target_type = origin_type

            # Compatibility fix: Gemini API expects 'type' to be a string (enum),
            # but standard JSON Schema (MCP) allows lists (e.g. ["string", "null"]).
            # We fallback to the first non-null type.
            if isinstance(origin_type, list):
                target_type = next((t for t in origin_type if t != "null"), "string")

            if target_type in supported_types:
                result["type"] = target_type
                if "format" in schema and schema["format"] in supported_formats.get(
                    result["type"],
                    set(),
                ):
                    result["format"] = schema["format"]
            else:
                result["type"] = "null"

            support_fields = {
                "title",
                "description",
                "enum",
                "minimum",
                "maximum",
                "maxItems",
                "minItems",
                "nullable",
                "required",
            }
            result.update({k: schema[k] for k in support_fields if k in schema})

            # Gemini only accepts string enums ("enum: only allowed for STRING
            # type"). Other fields keep their type, so the model still sends
            # e.g. an integer, and list the allowed values in the description.
            if "enum" in result:
                enum = result.pop("enum")
                values = [v for v in enum if v is not None]
                if None in enum:
                    result["nullable"] = True
                if result["type"] == "string":
                    result["enum"] = [
                        v if isinstance(v, str) else json.dumps(v) for v in values
                    ]
                else:
                    allowed = ", ".join(json.dumps(v) for v in values)
                    description = result.get("description", "")
                    result["description"] = (
                        f"{description}\nAllowed values: {allowed}".strip()
                    )

            if "properties" in schema:
                properties = {}
                for key, value in schema["properties"].items():
                    prop_value = convert_schema(value)
                    if "default" in prop_value:
                        del prop_value["default"]
                    # see #5217
                    if "additionalProperties" in prop_value:
                        del prop_value["additionalProperties"]
                    properties[key] = prop_value

                if properties:
                    result["properties"] = properties

            if target_type == "array":
                items_schema = schema.get("items")
                if isinstance(items_schema, dict):
                    result["items"] = convert_schema(items_schema)
                else:
                    # Gemini requires array schemas to include an `items` schema.
                    # JSON Schema allows omitting it, so fall back to a permissive
                    # string item schema instead of emitting an invalid declaration.
                    result["items"] = {"type": "string"}

            return result

        tools = []
        for tool in self.tools:
            d: dict[str, Any] = {"name": tool.name}
            if tool.description:
                d["description"] = tool.description
            if tool.parameters:
                d["parameters"] = convert_schema(tool.parameters)
            tools.append(d)

        declarations = {}
        if tools:
            declarations["function_declarations"] = tools
        return declarations

    @deprecated(reason="Use openai_schema() instead", version="4.0.0")
    def get_func_desc_openai_style(self, omit_empty_parameter_field: bool = False):
        return self.openai_schema(omit_empty_parameter_field)

    @deprecated(reason="Use anthropic_schema() instead", version="4.0.0")
    def get_func_desc_anthropic_style(self):
        return self.anthropic_schema()

    @deprecated(reason="Use google_schema() instead", version="4.0.0")
    def get_func_desc_google_genai_style(self):
        return self.google_schema()

    def names(self) -> list[str]:
        """获取所有工具的名称列表"""
        return [tool.name for tool in self.tools]

    def merge(self, other: "ToolSet") -> None:
        """Merge another ToolSet into this one."""
        for tool in other.tools:
            self.add_tool(tool)

    def __len__(self) -> int:
        return len(self.tools)

    def __bool__(self) -> bool:
        return len(self.tools) > 0

    def __iter__(self):
        return iter(self.tools)

    def __repr__(self) -> str:
        return f"ToolSet(tools={self.tools})"

    def __str__(self) -> str:
        return f"ToolSet(tools={self.tools})"
