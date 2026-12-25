"""Program-owned configured action grants bound to actual host scope and settings."""

from dataclasses import dataclass, field
from datetime import UTC, datetime
import hashlib
import json
import time
import weakref

from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)


@dataclass(frozen=True)
class ConfiguredActionInput:
    """A current program-owned configuration grant, never model-supplied scope."""

    owner: object = field(repr=False)
    policy: object = field(repr=False)
    platform: object = field(repr=False)
    namespace: str
    occurrence_id: str
    configuration_hash: str
    scope: str
    origin: str
    source_id: str
    persona_id: str
    target_id: str


class ConfiguredActions:
    """Own program-configured action producers and validate live execution grants."""

    def __init__(self, context):
        self.context = context
        self.sources = context.sources
        self._policies = {}
        self._authorizers = {}
        self._events = weakref.WeakSet()
        self._closed = False

    def register(self, namespace, configuration, *, authorize=None):
        """Register one active internal producer callback for configured actions.

        Args:
            namespace: Unique producer namespace string.
            configuration: Callable returning JSON-serializable current policy data.
            authorize: Optional async callable validating (platform, bot, group, target).

        Raises:
            ValueError: The owner is closed, the name is invalid or another owner
                already controls this producer. No existing owner is replaced.
        """
        if (
            self._closed
            or not isinstance(namespace, str)
            or not namespace.strip()
            or not callable(configuration)
            or (authorize is not None and not callable(authorize))
            or (
                namespace in self._policies
                and self._policies[namespace] is not configuration
            )
        ):
            raise ValueError("Configured action producer is unavailable")
        self._policies[namespace] = configuration
        if authorize is not None:
            self._authorizers[namespace] = authorize

    def unregister(self, namespace, configuration):
        """Release only this exact producer callback without removing a replacement."""
        if self._policies.get(namespace) is configuration:
            self._policies.pop(namespace)
            self._authorizers.pop(namespace, None)

    async def resolve_account(self):
        """Resolve an existing actual account without choosing a first client.

        Returns:
            Original platform instance and exact numeric bot account.

        Raises:
            ValueError: The route is absent, ambiguous or cannot prove its identity.
        """
        if self._closed:
            raise ValueError("Configured action owner is closed")
        candidates = []
        for platform in self.context.platform_manager.platform_insts:
            if platform.meta().name != "aiocqhttp":
                continue
            bot = platform.bot
            connected = getattr(bot, "_wsr_api_clients", {})
            if not isinstance(connected, dict):
                raise ValueError("Configured account connections are unavailable")
            candidates.extend((platform, str(account)) for account in connected)
            http = getattr(getattr(bot, "_api", None), "_http_api", None)
            if not connected and getattr(http, "_api_root", None):
                try:
                    login = await bot.call_action("get_login_info")
                except Exception as exc:
                    raise ValueError("Configured account login is unavailable") from exc
                if not isinstance(login, dict) or not login.get("user_id"):
                    raise ValueError("Configured account login has no identity")
                candidates.append((platform, str(login["user_id"])))
        if len(candidates) != 1:
            raise ValueError("Configured account selection is ambiguous or unavailable")
        platform, account = candidates[0]
        if not account.isascii() or not account.isdigit() or int(account) <= 0:
            raise ValueError("Configured account identity is invalid")
        return platform, account

    def is_current(self, event, grant):
        """Check the actual owner, settings revision and physical event binding.

        Args:
            event: Original transport event constructed for this configured intent.
            grant: Immutable runtime object, never a decoded model dictionary.

        Returns:
            Whether the event still belongs to this exact current execution scope.
        """
        if (
            self._closed
            or not isinstance(grant, ConfiguredActionInput)
            or grant.owner is not self
            or getattr(self.context, "companion_configured_actions", None) is not self
            or self._policies.get(grant.namespace) is not grant.policy
            or event.get_extra("_companion_configured_action") is not grant
            or str(event.unified_msg_origin) != grant.origin
            or str(event.message_obj.message_id) != grant.source_id
            or event.get_extra("_trace_persona_id") != grant.persona_id
        ):
            return False
        try:
            family, instance, bot, kind, target = json.loads(grant.scope)
            current = json.dumps(
                grant.policy(),
                sort_keys=True,
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            )
            return (
                hashlib.sha256(current.encode()).hexdigest() == grant.configuration_hash
                and self.context.get_platform_inst(instance) is grant.platform
                and grant.platform.bot is event.bot
                and event.get_platform_name() == family
                and event.get_platform_id() == instance
                and event.get_self_id() == event.get_sender_id() == bot
                and event.get_message_type().value == kind
                and (
                    event.get_group_id()
                    if kind == MessageType.GROUP_MESSAGE.value
                    else event.get_session_id()
                )
                == target
            )
        except (ValueError, TypeError, KeyError):
            return False

    async def _persona(self, origin, family):
        """Resolve the original current selection for preparation and send guards."""
        manager = self.context.conversation_manager
        identity = await manager.get_curr_conversation_id(origin)
        conversation = (
            await manager.get_conversation(origin, identity, include_history=False)
            if identity
            else None
        )
        if identity and (conversation is None or conversation.user_id != origin):
            raise ValueError("Configured action selected a foreign conversation")
        (
            selected,
            _definition,
            _forced,
            _special,
        ) = await self.context.persona_manager.resolve_selected_persona(
            umo=origin,
            conversation_persona_id=conversation.persona_id if conversation else None,
            platform_name=family,
            provider_settings=self.context.get_config(origin).get(
                "provider_settings", {}
            ),
        )
        if not isinstance(selected, str) or not selected:
            raise ValueError("Configured action has no current selected persona")
        return selected

    async def prepare(
        self,
        namespace,
        *,
        occurrence_id,
        scheduled_for,
        platform_id,
        bot_id,
        group_id,
        target_id,
    ):
        """Prepare a real scheduled intention with no human source or model call.

        Args:
            namespace: Registered internal producer.
            occurrence_id: Exact scheduled occurrence, retained across recovery.
            scheduled_for: Aware intended due time, not a claim the effect occurred.
            platform_id: Current original platform instance.
            bot_id: Exact authenticated account, never the first observed client.
            group_id: Actual group window, or empty for the private target.
            target_id: Whole intended recipient ID, never character iteration.

        Returns:
            An internal original-platform event with a frozen current intention.

        Raises:
            ValueError: Current producer, account, configuration or persona differs
                from the requested actual route before an effect is submitted.
        """
        from astrbot.core.source_manager import SourceObservation

        policy = self._policies.get(namespace)
        if (
            self._closed
            or policy is None
            or not isinstance(occurrence_id, str)
            or not occurrence_id
            or not isinstance(scheduled_for, datetime)
            or scheduled_for.tzinfo is None
            or scheduled_for.utcoffset() is None
        ):
            raise ValueError("Configured occurrence is unavailable")
        bot, group, target = str(bot_id), str(group_id or ""), str(target_id)
        scheduled_for = scheduled_for.astimezone(UTC)
        if (
            any(
                not value.isascii() or not value.isdigit() or int(value) <= 0
                for value in (bot, target)
            )
            or group
            and (not group.isascii() or not group.isdigit() or int(group) <= 0)
        ):
            raise ValueError("Configured target identity is invalid")
        encoded = json.dumps(
            policy(),
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
        digest = hashlib.sha256(encoded.encode()).hexdigest()
        platform = self.context.get_platform_inst(platform_id)
        if (
            platform is None
            or platform.meta().name != "aiocqhttp"
            or platform.meta().id != platform_id
        ):
            raise ValueError("Configured platform is unavailable")
        try:
            login = await platform.bot.call_action("get_login_info", self_id=int(bot))
        except Exception as exc:
            raise ValueError("Configured account is unavailable") from exc
        if not isinstance(login, dict) or str(login.get("user_id")) != bot:
            raise ValueError("Configured account identity differs")
        authorize = self._authorizers.get(namespace)
        if authorize is not None and not await authorize(platform, bot, group, target):
            raise ValueError("Configured action target is no longer authorized")
        kind = MessageType.GROUP_MESSAGE if group else MessageType.FRIEND_MESSAGE
        session = MessageSession(platform_id, kind, group or target)
        origin = str(session)
        persona = await self._persona(origin, "aiocqhttp")
        scope = json.dumps(
            ["aiocqhttp", platform_id, bot, kind.value, group or target],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        identity = (
            "configured:"
            + hashlib.sha256(
                json.dumps(
                    [
                        scope,
                        namespace,
                        digest,
                        occurrence_id,
                        target,
                        scheduled_for.isoformat(),
                    ],
                    separators=(",", ":"),
                ).encode()
            ).hexdigest()
        )
        message = AstrBotMessage()
        message.type, message.self_id = kind, bot
        message.sender = MessageMember(user_id=bot, nickname="")
        message.group_id, message.session_id = group, group or target
        message.message_id, message.message_str, message.message = identity, "", []
        message.timestamp = time.time()
        message.raw_message = {
            "post_type": "internal",
            "trigger": "configured_action",
            "self_id": bot,
        }
        event = AiocqhttpMessageEvent.for_platform(platform, message)
        event.set_extra("_trace_persona_id", persona)
        grant = ConfiguredActionInput(
            self,
            policy,
            platform,
            namespace,
            occurrence_id,
            digest,
            scope,
            origin,
            identity,
            persona,
            target,
        )
        event.set_extra("_companion_configured_action", grant)
        if not self.is_current(event, grant):
            raise ValueError("Configured action changed before source admission")
        content = json.dumps(
            {
                "assets": [],
                "configuration": {
                    "namespace": namespace,
                    "occurrence_id": occurrence_id,
                    "revision": digest,
                },
                "mentions": [],
                "message_id": identity,
                "occurred_at": scheduled_for.timestamp(),
                "planned_target_id": target,
                "reply_to": [],
                "sender_id": bot,
                "sender_name": "",
                "source_kind": "configured_intention",
                "text": "",
            },
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
        await self.sources.record(
            SourceObservation(
                scope,
                identity,
                "record",
                hashlib.sha256(content.encode()).hexdigest(),
                content,
            )
        )
        if not self.is_current(event, grant):
            raise ValueError("Configured action changed before source admission")
        prepared = await self.context.companion.prepare(event)
        hooks = getattr(self.context, "companion_hooks", None)
        if hooks is None or not hooks.active or not self.is_current(event, grant):
            raise ValueError("Configured action lifecycle is unavailable")
        event.set_extra("_companion_prepared", prepared)
        event.set_extra("_companion_hook_owner", hooks)

        async def permitted_send():
            if (
                not self.is_current(event, grant)
                or await self._persona(origin, "aiocqhttp") != persona
                or authorize is not None
                and not await authorize(platform, bot, group, target)
                or not self.is_current(event, grant)
            ):
                raise ValueError("Configured action authorization changed")

        event.set_extra("_platform_send_guard", permitted_send)
        self._events.add(event)
        return event

    async def close(self):
        """Invalidate only these program grants; shared actions settle actual effects."""
        self._closed = True
        self._policies.clear()
        self._authorizers.clear()
        for event in list(self._events):
            if (
                getattr(event.get_extra("_companion_configured_action"), "owner", None)
                is self
            ):
                event.set_extra("_companion_configured_action", False)
        self._events.clear()
