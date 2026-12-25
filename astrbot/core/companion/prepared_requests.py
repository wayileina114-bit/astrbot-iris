"""Exact handler request data within the original native input recovery owner."""

import hashlib
import json
from dataclasses import fields
from pathlib import Path

from sqlalchemy import text

from astrbot import logger
from astrbot.core.agent.message import (
    ContentPart,
    ImageSourceReference,
    SourceReference,
)
from astrbot.core.agent.tool import ToolSet
from astrbot.core.db.po import Conversation, ExternalSourceMedia
from astrbot.core.provider.entities import ProviderRequest, ToolCallsResult


class PreparedRequestSchemaError(ValueError):
    """Persisted prepared request snapshot uses an obsolete ProviderRequest schema."""


class NativePreparedRequests:
    """Serialize data and current registry references, never executable objects."""

    def __init__(self, context):
        self.context = context
        self.sources = context.sources
        self._reported_schema_change = False

    async def _selection(self, event):
        """Read the original current conversation/persona without creating either.

        Args:
            event: Actual native target session.

        Returns:
            Current selected conversation ID and original resolved persona ID.

        Raises:
            ValueError: A selected conversation is unavailable or belongs elsewhere.
        """
        conversation_manager = getattr(self.context, "conversation_manager", None)
        identity, conversation = None, None
        if conversation_manager is not None:
            identity = await conversation_manager.get_curr_conversation_id(
                event.unified_msg_origin
            )
            if identity:
                conversation = await conversation_manager.get_conversation(
                    event.unified_msg_origin, identity, include_history=False
                )
                if conversation is None or conversation.user_id != str(
                    event.unified_msg_origin
                ):
                    raise ValueError(
                        "Prepared request conversation selection is unavailable"
                    )
        persona_manager = getattr(self.context, "persona_manager", None)
        persona = event.get_extra("_trace_persona_id")
        if persona_manager is not None:
            (
                persona,
                _definition,
                _forced,
                _special,
            ) = await persona_manager.resolve_selected_persona(
                umo=event.unified_msg_origin,
                conversation_persona_id=conversation.persona_id
                if conversation
                else None,
                platform_name=event.get_platform_name(),
                provider_settings=self.context.get_config(event.unified_msg_origin).get(
                    "provider_settings", {}
                ),
            )
        return {"conversation": identity, "persona": persona}

    async def _media(self, event, descriptor):
        """Resolve only source-authorized complete media through its native owner.

        Args:
            event: Actual original consumer.
            descriptor: Exact original kind, source positions and optional checksum.

        Returns:
            The persistent owned path, original checksum and authorized URI forms.

        Raises:
            ValueError: The binding, original bytes or current owner changed.
        """
        images = self.context.companion_images
        scope = self.context.sources._scope(event)
        resource = None
        references = []
        for row in descriptor["references"]:
            if row["scope"] != scope or row["persona_id"] != event.get_extra(
                "_trace_persona_id"
            ):
                raise ValueError("Prepared request media source scope changed")
            for position in row["positions"]:
                actual = await images._reference(
                    event,
                    row["namespace"],
                    row["source_id"],
                    row["revision"],
                    position,
                    kind=descriptor["kind"],
                )
                current = await images.resource(
                    event,
                    row["source_id"],
                    row["revision"],
                    position,
                    namespace=row["namespace"],
                    kind=descriptor["kind"],
                )
                if resource is not None and current.sha256 != resource.sha256:
                    raise ValueError(
                        "Prepared media references have different original bytes"
                    )
                resource = current
                references.append(actual)
        if (
            resource is None
            or descriptor.get("sha256", resource.sha256) != resource.sha256
        ):
            raise ValueError("Prepared request media source is unavailable")
        if self.context.companion_images is not images or images._closed:
            raise ValueError("Prepared request media owner changed")
        return str(resource.path), resource.sha256, references

    async def freeze(self, event, request):
        """Freeze all declared request fields and their original source authority.

        Args:
            event: Actual admitted native event after the original handler.
            request: Complete original program-prepared request.

        Returns:
            JSON data for the existing native input ledger. Canonical conversation
            rows are references rather than another transcript copy.

        Raises:
            ValueError: A field, source or current registry binding is unavailable.
        """
        if not isinstance(request, ProviderRequest):
            raise ValueError("Native prepared request has an invalid type")
        selection = await self._selection(event)
        if (
            event.get_extra("_trace_persona_id") is None
            and selection["persona"] is not None
        ):
            event.set_extra("_trace_persona_id", selection["persona"])
        scope = self.context.sources._scope(event)
        persona = event.get_extra("_trace_persona_id")
        history = (
            json.loads(request.conversation.history) if request.conversation else []
        )
        if not isinstance(history, list):
            raise ValueError("Prepared request conversation history is invalid")
        native_refs = dict(request.context_source_ids)
        current = str(event.message_obj.message_id)
        original = await self.context.sources.read(event, current)
        if original.get("state") != "available":
            raise ValueError("Prepared request source is unavailable")
        if current in native_refs and native_refs[current] != original["revision"]:
            raise ValueError("Prepared request source revision changed")
        native_refs[current] = original["revision"]
        external_refs = []
        media = {}
        media_keys = {}
        selected_media = []

        def scan(value):
            if isinstance(value, ContentPart):
                if value.type in {"image_url", "audio_url"}:
                    kind = "image" if value.type == "image_url" else "record"
                    selected_media.append(
                        (getattr(value, value.type).url, kind, value.source_images)
                    )
            elif isinstance(value, dict):
                if value.get("type") in {"image_url", "audio_url"}:
                    key = value["type"]
                    selected_media.append(
                        (
                            value[key]["url"],
                            "image" if key == "image_url" else "record",
                            (),
                        )
                    )
                else:
                    for child in value.values():
                        scan(child)
            elif isinstance(value, (tuple, list)):
                for child in value:
                    scan(child)
            elif isinstance(value, ToolCallsResult):
                for message in [value.tool_calls_info, *value.tool_calls_result]:
                    scan(message.content)

        selected_media.extend(
            (uri, "image", request.image_source_metadata.get(uri, ()))
            for uri in request.image_urls
        )
        selected_media.extend((uri, "record", ()) for uri in request.audio_urls)
        contexts = request.contexts
        if isinstance(contexts, list) and contexts[: len(history)] == history:
            # The agent reloads this exact prefix from the bound conversation.
            # Only handler-supplied context needs new attachment bindings here.
            contexts = contexts[len(history) :]
        for value in (
            contexts,
            request.extra_user_content_parts,
            request.context_prefix_parts,
            request.context_anchored_parts,
            request.tool_calls_result,
        ):
            scan(value)
        image_bindings = (
            self.context.companion_images.request_references(
                event,
                [uri for uri, kind, _refs in selected_media if kind == "image"],
                request.prepared_image_sources,
            )
            if selected_media
            else {}
        )
        for uri, kind, refs in selected_media:
            if uri in media_keys:
                continue
            refs = (
                refs
                or request.image_source_metadata.get(uri, ())
                or image_bindings.get(uri, ())
            )
            rows = [ref.model_dump(mode="json") for ref in refs]
            if not rows:
                for identity, revision in native_refs.items():
                    source = await self.context.sources.read(
                        event, identity, revision=revision
                    )
                    for asset in source.get("assets", []):
                        if str(asset["kind"]).lower() != kind:
                            continue
                        actual = await self.context.sources.asset_reference(
                            event, identity, revision, asset["position"], kind=kind
                        )
                        retained = None
                        if actual != uri:
                            async with self.sources.database.get_db() as session:
                                retained = await session.get(
                                    ExternalSourceMedia,
                                    (
                                        scope,
                                        "platform",
                                        identity,
                                        revision,
                                        asset["position"],
                                    ),
                                )
                        if (
                            actual == uri
                            or retained is not None
                            and uri
                            in {retained.owned_path, Path(retained.owned_path).as_uri()}
                        ):
                            rows.append(
                                {
                                    "scope": scope,
                                    "persona_id": persona,
                                    "namespace": "platform",
                                    "source_id": identity,
                                    "revision": revision,
                                    "positions": [asset["position"]],
                                }
                            )
            if not rows:
                raise ValueError("Prepared request media has no exact source binding")
            descriptor = {"kind": kind, "references": rows}
            path, digest, originals = await self._media(event, descriptor)
            if uri not in {*originals, path, Path(path).as_uri()}:
                raise ValueError(
                    "Prepared request image representation does not match its original source"
                )
            descriptor["sha256"] = digest
            key = hashlib.sha256(
                json.dumps(descriptor, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
            media[key] = descriptor
            media_keys[uri] = key
            for row in rows:
                external_refs.append(
                    SourceReference.model_validate(
                        {
                            key: row[key]
                            for key in (
                                "scope",
                                "persona_id",
                                "namespace",
                                "source_id",
                                "revision",
                            )
                        }
                    )
                )
        manager = self.context.get_llm_tool_manager()
        registered = [*manager.func_list, *manager.builtin_func_list.values()]

        def encode(value, *, context_row=False):
            if value is None or type(value) in {str, bool, int, float}:
                return {"kind": "value", "value": value}
            if context_row:
                for index, row in enumerate(history):
                    if value == row:
                        return {"kind": "history", "index": index}
            if isinstance(value, ContentPart):
                for ref in (*value.source_refs, *value.source_images):
                    external_refs.append(ref)
                return {
                    "kind": "part",
                    "value": encode(value.model_dump_for_context(include_sources=True)),
                }
            if isinstance(value, ImageSourceReference):
                external_refs.append(value)
                return {
                    "kind": "image_reference",
                    "value": value.model_dump(mode="json"),
                }
            if isinstance(value, SourceReference):
                external_refs.append(value)
                return {
                    "kind": "source_reference",
                    "value": value.model_dump(mode="json"),
                }
            if isinstance(value, ToolSet):
                descriptors = []
                for tool in value.tools:
                    if tool not in registered or not tool.active:
                        raise ValueError(
                            "Prepared request tool has no active native registry owner"
                        )
                    descriptors.append(
                        {
                            "name": tool.name,
                            "description": tool.description,
                            "parameters": tool.parameters,
                            "module": tool.handler_module_path,
                            "class": [type(tool).__module__, type(tool).__qualname__],
                            "background": tool.is_background_task,
                        }
                    )
                return {"kind": "tools", "value": descriptors}
            if isinstance(value, Conversation):
                return {
                    "kind": "conversation",
                    "value": {
                        field.name: getattr(value, field.name)
                        for field in fields(Conversation)
                        if field.name != "history"
                    },
                }
            if isinstance(value, ToolCallsResult):
                from astrbot.core.agent.message import (
                    dump_messages_with_checkpoints,
                    is_checkpoint_message,
                )

                messages = [value.tool_calls_info, *value.tool_calls_result]
                rows = dump_messages_with_checkpoints(messages)
                originals = iter(messages)
                for row in rows:
                    if not is_checkpoint_message(row):
                        message = next(originals)
                        row["content"] = message.content
                        if message._no_save:
                            row["_no_save"] = True
                        if message._cache_boundary:
                            row["_cache_boundary"] = True
                return {
                    "kind": "tool_result",
                    "value": encode(rows),
                }
            if isinstance(value, dict) and all(isinstance(key, str) for key in value):
                media_key = value.get("type")
                if media_key in {"image_url", "audio_url"}:
                    uri = value[media_key]["url"]
                    data = json.loads(json.dumps(value))
                    data[media_key]["url"] = media_keys[uri]
                    return {
                        "kind": "media_part",
                        "value": data,
                        "media": media_keys[uri],
                    }
                return {
                    "kind": "dict",
                    "value": {key: encode(item) for key, item in value.items()},
                }
            if isinstance(value, (tuple, list)):
                return {
                    "kind": "tuple" if isinstance(value, tuple) else "list",
                    "value": [encode(item) for item in value],
                }
            raise ValueError("Prepared request field cannot be recovered exactly")

        encoded = {}
        for field in fields(ProviderRequest):
            value = getattr(request, field.name)
            if field.name == "contexts":
                encoded[field.name] = (
                    {
                        "kind": "context_rows",
                        "value": [encode(row, context_row=True) for row in value],
                    }
                    if isinstance(value, list)
                    else encode(value)
                )
            elif field.name in {"image_urls", "audio_urls"}:
                encoded[field.name] = {
                    "kind": "media_list",
                    "value": [media_keys[uri] for uri in value],
                }
            elif field.name == "image_source_metadata":
                encoded[field.name] = {
                    "kind": "image_metadata",
                    "value": {
                        media_keys.get(key, key): encode(refs)
                        for key, refs in value.items()
                    },
                }
            elif field.name == "prepared_image_sources":
                encoded[field.name] = {
                    "kind": "image_aliases",
                    "value": {
                        media_keys.get(key, key): media_keys.get(alias, alias)
                        for key, alias in value.items()
                    },
                }
            elif field.name == "_collected_history":
                encoded[field.name] = {
                    "kind": "collected",
                    "value": [
                        {
                            "index": next(
                                (
                                    i
                                    for i, item in enumerate(request.contexts)
                                    if item is row
                                ),
                                None,
                            ),
                            "row": encode(row, context_row=True),
                            "digest": digest,
                        }
                        for row, digest in value
                    ],
                }
            else:
                encoded[field.name] = encode(value)
        snapshot = {
            "version": 1,
            "selection": selection,
            "scope": scope,
            "persona": persona,
            "native_refs": sorted(native_refs.items()),
            "external_refs": [
                json.loads(row)
                for row in sorted(
                    {
                        json.dumps(ref.model_dump(mode="json"), sort_keys=True)
                        for ref in external_refs
                    }
                )
            ],
            "history": {
                "count": len(history),
                "digest": hashlib.sha256(
                    json.dumps(
                        history,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode()
                ).hexdigest(),
            },
            "fields": encoded,
            "media": media,
        }
        snapshot = json.loads(json.dumps(snapshot, ensure_ascii=False, allow_nan=False))
        await self._authorize(event, snapshot)
        return snapshot

    async def _authorize(self, event, snapshot):
        """Recheck exact snapshot sources without granting access from saved data.

        Args:
            event: Current original scope and selected persona.
            snapshot: Original native request data to be consumed.

        Raises:
            ValueError: Current ownership or an original source changed.
        """
        if self.context.sources is not self.sources:
            raise ValueError("Prepared request source owner changed")
        hooks = getattr(self.context, "companion_hooks", None)
        scope = self.sources._scope(event)
        persona = event.get_extra("_trace_persona_id")
        if (
            snapshot.get("version") != 1
            or snapshot["scope"] != scope
            or snapshot["persona"] != persona
        ):
            raise ValueError("Prepared request source or persona changed")
        async with self.sources.database.get_db() as session:
            await session.execute(text("BEGIN"))
            checks = []
            for identity, revision in snapshot["native_refs"]:
                source = await self.sources.read_in_session(
                    session, event, identity, revision=revision, _checks=checks
                )
                if source.get("state") != "available":
                    raise ValueError("Prepared request source is unavailable")
            for row in snapshot["external_refs"]:
                reference = SourceReference.model_validate(
                    {
                        key: row[key]
                        for key in (
                            "scope",
                            "persona_id",
                            "namespace",
                            "source_id",
                            "revision",
                        )
                    }
                )
                if reference.scope != scope or reference.persona_id != persona:
                    raise ValueError("Prepared request source scope changed")
                source = (
                    await self.sources.read_in_session(
                        session,
                        event,
                        reference.source_id,
                        revision=reference.revision,
                        _checks=checks,
                    )
                    if reference.namespace == "platform"
                    else await self.sources._read_external_in_session(
                        session,
                        event,
                        reference.namespace,
                        reference.source_id,
                        checks=checks,
                    )
                )
                if (
                    source.get("state") != "available"
                    or source.get("revision") != reference.revision
                ):
                    raise ValueError("Prepared request external source is unavailable")
            if not self.sources._authority_current(event, checks):
                raise ValueError("Prepared request source policy changed")
        if (
            self.context.sources is not self.sources
            or getattr(self.context, "companion_hooks", None) is not hooks
            or hooks is not None
            and not hooks.active
            or self.sources._scope(event) != scope
            or event.get_extra("_trace_persona_id") != persona
        ):
            raise ValueError(
                "Prepared request source identity changed during authorization"
            )

    async def restore(self, event, snapshot):
        """Restore the complete request using current sources and registered tools.

        Args:
            event: Actual original reconstructed native event.
            snapshot: Exact private snapshot from the original runtime database.

        Returns:
            Complete ProviderRequest, including original transient part semantics.

        Raises:
            ValueError: A source, canonical row, tool or field is no longer valid.
        """
        snapshot = json.loads(json.dumps(snapshot, allow_nan=False))
        if set(snapshot["fields"]) != {field.name for field in fields(ProviderRequest)}:
            # Reconnects can revisit the same private snapshot many times.
            if not self._reported_schema_change:
                self._reported_schema_change = True
                logger.warning(
                    "Native input recovery skipped an incompatible prepared "
                    "request: ProviderRequest fields changed. The original "
                    "input was retained and was not replayed."
                )
            raise PreparedRequestSchemaError("Prepared request field schema changed")
        if await self._selection(event) != snapshot["selection"]:
            raise ValueError(
                "Prepared request persona or conversation selection changed"
            )
        await self._authorize(event, snapshot)
        history = []
        conversation = snapshot["fields"]["conversation"]
        if conversation["kind"] == "conversation":
            saved = conversation["value"]
            current = await self.context.conversation_manager.get_conversation(
                event.unified_msg_origin, saved["cid"]
            )
            selected = await self.context.conversation_manager.get_curr_conversation_id(
                event.unified_msg_origin
            )
            if (
                current is None
                or selected != saved["cid"]
                or current.user_id != str(event.unified_msg_origin)
                or current.platform_id != event.get_platform_id()
                or current.persona_id != saved["persona_id"]
            ):
                raise ValueError("Prepared request conversation selection changed")
            history = json.loads(current.history)[: snapshot["history"]["count"]]
        digest = hashlib.sha256(
            json.dumps(
                history, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode()
        ).hexdigest()
        if digest != snapshot["history"]["digest"]:
            raise ValueError("Prepared request canonical history changed")
        manager = self.context.get_llm_tool_manager()
        registered = [*manager.func_list, *manager.builtin_func_list.values()]
        contexts = None
        media_paths = {}
        for key, descriptor in snapshot.get("media", {}).items():
            path, _digest, _originals = await self._media(event, descriptor)
            media_paths[key] = path

        def decode(node):
            kind = node["kind"]
            if kind == "value":
                return node["value"]
            if kind == "history":
                return history[node["index"]]
            if kind in {"dict", "list", "tuple", "context_rows"}:
                value = node["value"]
                if kind == "dict":
                    return {key: decode(item) for key, item in value.items()}
                result = [decode(item) for item in value]
                return tuple(result) if kind == "tuple" else result
            if kind == "part":
                return ContentPart.model_validate(decode(node["value"]))
            if kind == "media_list":
                return [media_paths[key] for key in node["value"]]
            if kind == "image_metadata":
                return {
                    media_paths.get(key, key): decode(value)
                    for key, value in node["value"].items()
                }
            if kind == "image_aliases":
                return {
                    media_paths.get(key, key): media_paths.get(alias, alias)
                    for key, alias in node["value"].items()
                }
            if kind == "media_part":
                data = json.loads(json.dumps(node["value"]))
                data[data["type"]]["url"] = media_paths[node["media"]]
                return data
            if kind == "source_reference":
                return SourceReference.model_validate(node["value"])
            if kind == "image_reference":
                return ImageSourceReference.model_validate(node["value"])
            if kind == "conversation":
                return Conversation(
                    **node["value"], history=json.dumps(history, ensure_ascii=False)
                )
            if kind == "collected":
                return tuple(
                    (
                        contexts[row["index"]]
                        if row["index"] is not None
                        else decode(row["row"]),
                        row["digest"],
                    )
                    for row in node["value"]
                )
            if kind == "tools":
                tools = []
                for descriptor in node["value"]:
                    matching = [
                        tool
                        for tool in registered
                        if tool.name == descriptor["name"]
                        and tool.active
                        and tool.description == descriptor["description"]
                        and tool.parameters == descriptor["parameters"]
                        and tool.handler_module_path == descriptor["module"]
                        and [type(tool).__module__, type(tool).__qualname__]
                        == descriptor["class"]
                        and tool.is_background_task == descriptor["background"]
                    ]
                    if len(matching) != 1:
                        raise ValueError("Prepared request native tool changed")
                    tools.append(matching[0])
                return ToolSet(tools=tools)
            if kind == "tool_result":
                from astrbot.core.agent.message import bind_checkpoint_messages

                messages = bind_checkpoint_messages(decode(node["value"]))
                return ToolCallsResult(
                    tool_calls_info=messages[0], tool_calls_result=messages[1:]
                )
            raise ValueError("Prepared request field codec is unavailable")

        contexts = decode(snapshot["fields"]["contexts"])
        values = {
            name: decode(value)
            for name, value in snapshot["fields"].items()
            if name not in {"_collected_history", "contexts"}
        }
        request = ProviderRequest(**values, contexts=contexts)
        request._collected_history = decode(snapshot["fields"]["_collected_history"])
        request.image_source_metadata = {
            media_paths.get(key, key): value
            for key, value in request.image_source_metadata.items()
        }
        request.prepared_image_sources = {
            key: media_paths.get(value, value)
            for key, value in request.prepared_image_sources.items()
        }
        if await self._selection(event) != snapshot["selection"]:
            raise ValueError(
                "Prepared request persona or conversation selection changed"
            )
        await self._authorize(event, snapshot)
        if self.context.get_llm_tool_manager() is not manager:
            raise ValueError("Prepared request native tool owner changed")
        registered = [*manager.func_list, *manager.builtin_func_list.values()]
        request.func_tool = decode(snapshot["fields"]["func_tool"])
        return request
