import asyncio
import inspect
import itertools
import logging
import time
import uuid
from collections import OrderedDict
from collections.abc import Awaitable
from functools import partial
from typing import Any, cast

from aiocqhttp import CQHttp, Event
from aiocqhttp.exceptions import ActionFailed

from astrbot.api import logger
from astrbot.api.event import MessageChain
from astrbot.api.message_components import (
    At,
    ComponentTypes,
    File,
    Json,
    Plain,
    Poke,
    Reply,
)
from astrbot.api.platform import (
    AstrBotMessage,
    Group,
    MessageMember,
    MessageType,
    Platform,
    PlatformMetadata,
)
from astrbot.core.platform.astr_message_event import (
    MessageSesion,
    current_message_event,
    outgoing_send_authority,
)
from astrbot.core.platform.platform import proactive_send_receipt
from astrbot.core.platform_state import PlatformSendBlocked
from astrbot.core.source_manager import SourceManager

from ...register import register_platform_adapter
from .aiocqhttp_message_event import AiocqhttpMessageEvent


@register_platform_adapter(
    "aiocqhttp",
    "适用于 OneBot V11 标准的消息平台适配器，支持反向 WebSockets。",
    support_streaming_message=False,
)
class AiocqhttpAdapter(Platform):
    def __init__(
        self,
        platform_config: dict,
        platform_settings: dict,
        event_queue: asyncio.Queue,
    ) -> None:
        super().__init__(platform_config, event_queue)

        self.settings = platform_settings
        self._received_message_ids: OrderedDict[tuple[str, ...], None] = OrderedDict()
        self._friend_ids_cache: dict[str, tuple[float, frozenset[str]]] = {}
        self._account_ready_callback = None
        self.host = platform_config.get("ws_reverse_host")
        self.port = platform_config.get("ws_reverse_port")

        self.metadata = PlatformMetadata(
            name="aiocqhttp",
            description="适用于 OneBot 标准的消息平台适配器，支持反向 WebSockets。",
            id=cast(str, self.config.get("id")),
            support_streaming_message=False,
        )

        self.bot = CQHttp(
            use_ws_reverse=True,
            import_name="aiocqhttp",
            api_timeout_sec=180,
            access_token=platform_config.get(
                "ws_reverse_token",
            ),  # 以防旧版本配置不存在
        )

        @self.bot.on_request()
        async def request(event: Event) -> None:
            try:
                abm = await self.convert_message(event)
                if not abm:
                    return
                await self.handle_msg(abm)
            except Exception as e:
                logger.exception(f"Handle request message failed: {e}")
                return

        @self.bot.on_notice()
        async def notice(event: Event) -> None:
            try:
                abm = await self.convert_message(event)
                if abm:
                    await self.handle_msg(abm)
            except Exception as e:
                logger.exception(f"Handle notice message failed: {e}")
                return

        @self.bot.on_message("group")
        async def group(event: Event) -> None:
            try:
                abm = await self.convert_message(event)
                if abm:
                    await self.handle_msg(abm)
            except Exception as e:
                logger.exception(f"Handle group message failed: {e}")
                return

        @self.bot.on_message("private")
        async def private(event: Event) -> None:
            try:
                abm = await self.convert_message(event)
                if abm:
                    await self.handle_msg(abm)
            except Exception as e:
                logger.exception(f"Handle private message failed: {e}")
                return

        @self.bot.on_websocket_connection
        async def on_websocket_connection(event) -> None:
            logger.info("aiocqhttp(OneBot v11) 适配器已连接。")
            if self._account_ready_callback is not None:
                await self._account_ready_callback(self, str(event.get("self_id", "")))

    def _ensure_transport_available(self, bot: CQHttp) -> None:
        shutdown = getattr(self, "shutdown_event", None)
        if shutdown is not None and shutdown.is_set():
            raise PlatformSendBlocked("OneBot adapter is shutting down")
        if self.bot is not bot:
            raise PlatformSendBlocked("Current OneBot connection is unavailable")

    async def send_by_session(
        self,
        session: MessageSesion,
        message_chain: MessageChain,
    ) -> None:
        is_group = session.message_type == MessageType.GROUP_MESSAGE
        if is_group:
            session_id = session.session_id.split("_")[-1]
        else:
            session_id = session.session_id
        bot = self.bot
        routing_event = None
        current = current_message_event.get()
        if (
            isinstance(current, AiocqhttpMessageEvent)
            and current._execution_active
            and current.get_platform_id() == self.meta().id
        ):
            account = str(current.get_self_id())
            if (
                current.bot is not bot
                or not account.isascii()
                or not account.isdecimal()
                or int(account) <= 0
            ):
                raise PlatformSendBlocked("Current OneBot account is unavailable")
            if session_id.isdigit():
                routing_event = Event({"self_id": int(account)})

        async def before_send():
            authority = outgoing_send_authority.get()
            if callable(authority):
                await authority()
            self._ensure_transport_available(bot)
            if routing_event is not None and (
                not current._execution_active
                or current.bot is not bot
                or str(current.get_self_id()) != account
            ):
                raise PlatformSendBlocked("Current OneBot account is unavailable")

        acknowledged = False
        observer = proactive_send_receipt.get()
        if observer and (observer[0] is not self or observer[1] is not message_chain):
            observer = None

        def report_delivery(_receipt, messages):
            nonlocal acknowledged
            acknowledged = True
            if observer is not None:
                AiocqhttpMessageEvent.append_acknowledged_parts(
                    observer[2], message_chain, messages
                )
                if routing_event is not None:
                    callback = current.get_extra("_source_delivery_callback")
                    if callable(callback):
                        callback(
                            _receipt,
                            messages,
                            target_window=(session.message_type.value, session_id),
                        )

        await AiocqhttpMessageEvent.send_message(
            bot=bot,
            message_chain=message_chain,
            event=routing_event,
            is_group=is_group,
            session_id=session_id,
            before_send=before_send,
            receipt_callback=report_delivery,
        )
        if not acknowledged:
            raise PlatformSendBlocked("OneBot message has no deliverable components")
        await super().send_by_session(session, message_chain)

    _FRIEND_LIST_CACHE_TTL_SECONDS = 300.0

    async def _is_confirmed_non_friend(
        self, event: Event, self_id: str, user_id: str
    ) -> bool:
        """Return True only when OneBot friend-list confirms ``user_id`` is not a friend.

        Fails open (returns False) if the adapter cannot query ``get_friend_list``
        or receives an empty/unexpected response, so real friends and minimal
        test mocks are never falsely dropped.
        """
        cache_key = str(self_id or "")
        now = time.monotonic()
        friend_cache = getattr(self, "_friend_ids_cache", None)
        if not isinstance(friend_cache, dict):
            friend_cache = {}
            self._friend_ids_cache = friend_cache
        cached = friend_cache.get(cache_key)
        if cached is not None and now < cached[0]:
            return user_id not in cached[1]
        bot = getattr(self, "bot", None)
        call_action = getattr(bot, "call_action", None)
        if not callable(call_action):
            return False
        routing_params = {"self_id": event.self_id} if event.get("self_id") else {}
        try:
            raw_friends = await call_action("get_friend_list", **routing_params)
        except Exception:
            return False
        if not isinstance(raw_friends, list) or not raw_friends:
            return False
        friend_ids = frozenset(
            str(entry["user_id"])
            for entry in raw_friends
            if isinstance(entry, dict) and entry.get("user_id") is not None
        )
        if not friend_ids:
            return False
        friend_cache[cache_key] = (
            now + self._FRIEND_LIST_CACHE_TTL_SECONDS,
            friend_ids,
        )
        return user_id not in friend_ids

    async def convert_message(self, event: Event) -> AstrBotMessage | None:
        logger.debug(f"[aiocqhttp] RawMessage {event}")

        if event["post_type"] == "message":
            abm = await self._convert_handle_message_event(event)
            if abm.sender.user_id == "2854196310":
                # 屏蔽 QQ 管家的消息
                return None
            if abm.type == MessageType.FRIEND_MESSAGE:
                sender_id = abm.sender.user_id
                if AiocqhttpMessageEvent._is_known_non_friend(abm.self_id, sender_id):
                    logger.info(
                        "Ignoring private message from known non-friend account %s",
                        sender_id,
                    )
                    return None
                is_json_only = (
                    bool(abm.message)
                    and not (abm.message_str or "").strip()
                    and all(isinstance(seg, Json) for seg in abm.message)
                )
                if is_json_only:
                    if event.get("sub_type") == "other":
                        logger.info(
                            "Ignoring non-friend private JSON card from account %s (sub_type=other)",
                            sender_id,
                        )
                        return None
                    if await self._is_confirmed_non_friend(
                        event, abm.self_id, sender_id
                    ):
                        AiocqhttpMessageEvent._remember_non_friend(
                            abm.self_id, sender_id
                        )
                        logger.info(
                            "Ignoring private JSON card from non-friend account %s",
                            sender_id,
                        )
                        return None
        elif event["post_type"] == "notice":
            if event.get("notice_type") == "friend_add":
                self_id = str(event.get("self_id") or "")
                user_id = str(event.get("user_id") or "")
                AiocqhttpMessageEvent._clear_non_friend(self_id, user_id)
                friend_cache = getattr(self, "_friend_ids_cache", None)
                if isinstance(friend_cache, dict):
                    friend_cache.pop(self_id, None)
            abm = await self._convert_handle_notice_event(event)
        elif event["post_type"] == "request":
            abm = await self._convert_handle_request_event(event)

        return abm

    async def _convert_handle_request_event(self, event: Event) -> AstrBotMessage:
        """OneBot V11 请求类事件"""
        abm = AstrBotMessage()
        abm.self_id = str(event.self_id)
        abm.sender = MessageMember(
            user_id=str(event.user_id), nickname=str(event.user_id)
        )
        abm.type = MessageType.OTHER_MESSAGE
        if event.get("group_id"):
            abm.type = MessageType.GROUP_MESSAGE
            abm.group_id = str(event.group_id)
        else:
            abm.type = MessageType.FRIEND_MESSAGE
        abm.session_id = (
            str(event.group_id)
            if abm.type == MessageType.GROUP_MESSAGE
            else abm.sender.user_id
        )
        abm.message_str = ""
        abm.message = []
        abm.timestamp = int(time.time())
        abm.message_id = uuid.uuid4().hex
        abm.raw_message = event
        return abm

    async def _convert_handle_notice_event(self, event: Event) -> AstrBotMessage:
        """OneBot V11 通知类事件"""
        abm = AstrBotMessage()
        abm.self_id = str(event.self_id)
        abm.sender = MessageMember(
            user_id=str(event.user_id), nickname=str(event.user_id)
        )
        abm.type = MessageType.OTHER_MESSAGE
        if event.get("group_id"):
            abm.group_id = str(event.group_id)
            abm.type = MessageType.GROUP_MESSAGE
        else:
            abm.type = MessageType.FRIEND_MESSAGE
        abm.session_id = (
            str(event.group_id)
            if abm.type == MessageType.GROUP_MESSAGE
            else abm.sender.user_id
        )
        abm.message_str = ""
        abm.message = []
        abm.raw_message = event
        abm.timestamp = int(time.time())
        abm.message_id = uuid.uuid4().hex

        if "sub_type" in event:
            if event["sub_type"] == "poke" and "target_id" in event:
                abm.message.append(Poke(id=str(event["target_id"])))

        return abm

    async def _convert_handle_message_event(
        self,
        event: Event,
        get_reply=True,
    ) -> AstrBotMessage:
        """OneBot V11 消息类事件

        @param event: 事件对象
        @param get_reply: 是否获取回复消息。这个参数是为了防止多个回复嵌套。
        """
        assert event.sender is not None
        abm = AstrBotMessage()
        abm.self_id = str(event.self_id)
        abm.sender = MessageMember(
            str(event.sender["user_id"]),
            event.sender.get("card") or event.sender.get("nickname", "N/A"),
        )
        if event["message_type"] == "group":
            abm.type = MessageType.GROUP_MESSAGE
            abm.group_id = str(event.group_id)
            abm.group = Group(str(event.group_id))
            abm.group.group_name = event.get("group_name")
        elif event["message_type"] == "private":
            abm.type = MessageType.FRIEND_MESSAGE
        abm.session_id = (
            str(event.group_id)
            if abm.type == MessageType.GROUP_MESSAGE
            else abm.sender.user_id
        )

        abm.message_id = str(event.message_id)
        abm.message = []

        message_str = ""
        if not isinstance(event.message, list):
            err = f"aiocqhttp: 无法识别的消息类型: {event.message!s}，此条消息将被忽略。如果您在使用 go-cqhttp，请将其配置文件中的 message.post-format 更改为 array。"
            logger.critical(err)
            try:
                await self.bot.send(event, err)
            except Exception as e:
                logger.error(f"回复消息失败: {e}")
            raise ValueError(err)

        # 按消息段类型类型适配
        routing_params = {"self_id": event.self_id} if event.self_id else {}
        for t, m_group in itertools.groupby(event.message, key=lambda x: x["type"]):
            a = None
            if t == "text":
                current_text = "".join(m["data"]["text"] for m in m_group).strip()
                if not current_text:
                    # 如果文本段为空，则跳过
                    continue
                message_str += current_text
                a = ComponentTypes[t](text=current_text)
                abm.message.append(a)

            elif t == "file":
                for m in m_group:
                    if m["data"].get("url") and m["data"].get("url").startswith("http"):
                        # Lagrange
                        logger.info("guessing lagrange")
                        # 检查多个可能的文件名字段
                        file_name = (
                            m["data"].get("file_name", "")
                            or m["data"].get("name", "")
                            or m["data"].get("file", "")
                            or "file"
                        )
                        abm.message.append(File(name=file_name, url=m["data"]["url"]))
                    else:
                        try:
                            # Napcat
                            ret = None
                            if abm.type == MessageType.GROUP_MESSAGE:
                                ret = await self.bot.call_action(
                                    action="get_group_file_url",
                                    file_id=m["data"]["file_id"],
                                    group_id=event.group_id,
                                    **routing_params,
                                )
                            elif abm.type == MessageType.FRIEND_MESSAGE:
                                ret = await self.bot.call_action(
                                    action="get_private_file_url",
                                    file_id=m["data"]["file_id"],
                                    **routing_params,
                                )
                            if (
                                isinstance(ret, dict)
                                and isinstance(ret.get("url"), str)
                                and ret["url"].strip()
                            ):
                                file_url = ret["url"]
                                # 优先从 API 返回值获取文件名，其次从原始消息数据获取
                                file_name = (
                                    ret.get("file_name", "")
                                    or ret.get("name", "")
                                    or m["data"].get("file", "")
                                    or m["data"].get("file_name", "")
                                )
                                a = File(name=file_name, url=file_url)
                                abm.message.append(a)
                            else:
                                logger.warning("OneBot returned no usable file URL.")

                        except ActionFailed as e:
                            info = getattr(e, "result", None)
                            code = info.get("retcode") if isinstance(info, dict) else getattr(e, "retcode", None)
                            logger.error(
                                f"获取文件失败 (ActionFailed, retcode={code if type(code) is int else 'unknown'})，此消息段将被忽略。"
                            )
                        except Exception as e:
                            logger.error(
                                f"获取文件失败 ({type(e).__name__})，此消息段将被忽略。"
                            )

            elif t == "reply":
                for m in m_group:
                    if not get_reply:
                        a = ComponentTypes[t](**m["data"])
                        abm.message.append(a)
                    else:
                        try:
                            reply_event_data = await self.bot.call_action(
                                action="get_msg",
                                message_id=int(m["data"]["id"]),
                                **routing_params,
                            )
                            if not isinstance(reply_event_data, dict):
                                continue
                            reply_event_data = dict(reply_event_data)
                            # The lookup ran on this authenticated account even
                            # when a standard get_msg response omits self_id.
                            reply_event_data["self_id"] = event.self_id
                            # 添加必要的 post_type 字段，防止 Event.from_payload 报错
                            reply_event_data["post_type"] = "message"
                            new_event = Event.from_payload(reply_event_data)
                            if not new_event:
                                logger.error(
                                    f"无法从回复消息数据构造 Event 对象: {reply_event_data}",
                                )
                                continue
                            abm_reply = await self._convert_handle_message_event(
                                new_event,
                                get_reply=False,
                            )
                            # Keep a real source timestamp, not the local lookup
                            # time. Unknown times stay unknown in source evidence.
                            abm_reply.timestamp = reply_event_data.get("time")
                            if (
                                abm.type == MessageType.GROUP_MESSAGE
                                or abm_reply.sender.user_id == abm.sender.user_id
                            ):
                                observation = SourceManager.freeze(
                                    self.create_event(abm_reply)
                                )
                                if observation is not None:
                                    abm._source_quotes += (observation,)

                            reply_seg = Reply(
                                id=abm_reply.message_id,
                                chain=abm_reply.message,
                                sender_id=abm_reply.sender.user_id,
                                sender_nickname=abm_reply.sender.nickname,
                                time=abm_reply.timestamp,
                                message_str=abm_reply.message_str,
                                text=abm_reply.message_str,  # for compatibility
                                qq=abm_reply.sender.user_id,  # for compatibility
                            )

                            abm.message.append(reply_seg)
                        except asyncio.CancelledError:
                            raise
                        except Exception as e:
                            logger.error(f"获取引用消息失败: {e}。")
                            a = ComponentTypes[t](**m["data"])
                            abm.message.append(a)
            elif t == "at":
                first_at_self_processed = False
                # Accumulate @ mention text for efficient concatenation
                at_parts = []

                for m in m_group:
                    try:
                        if m["data"]["qq"] == "all":
                            abm.message.append(At(qq="all", name="全体成员"))
                            continue

                        at_info = await self.bot.call_action(
                            action="get_group_member_info",
                            group_id=event.group_id,
                            user_id=int(m["data"]["qq"]),
                            no_cache=False,
                            **routing_params,
                        )
                        if isinstance(at_info, dict) and at_info:
                            nickname = at_info.get("card", "")
                            if nickname == "":
                                at_info = await self.bot.call_action(
                                    action="get_stranger_info",
                                    user_id=int(m["data"]["qq"]),
                                    no_cache=False,
                                    **routing_params,
                                )
                                if isinstance(at_info, dict):
                                    nickname = at_info.get("nick", "") or at_info.get(
                                        "nickname",
                                        "",
                                    )
                                else:
                                    nickname = ""
                            is_at_self = str(m["data"]["qq"]) in {abm.self_id, "all"}

                            abm.message.append(
                                At(
                                    qq=m["data"]["qq"],
                                    name=nickname,
                                ),
                            )

                            if is_at_self and not first_at_self_processed:
                                # 第一个@是机器人，不添加到message_str
                                first_at_self_processed = True
                            else:
                                # 非第一个@机器人或@其他用户，添加到message_str
                                at_parts.append(f" @{nickname}({m['data']['qq']}) ")
                        else:
                            abm.message.append(At(qq=str(m["data"]["qq"]), name=""))
                    except ActionFailed as e:
                        info = getattr(e, "result", None)
                        code = info.get("retcode") if isinstance(info, dict) else getattr(e, "retcode", None)
                        logger.error(
                            f"获取 @ 用户信息失败 (ActionFailed, retcode={code if type(code) is int else 'unknown'})，此消息段将被忽略。"
                        )
                    except Exception as e:
                        logger.error(
                            f"获取 @ 用户信息失败 ({type(e).__name__})，此消息段将被忽略。"
                        )

                message_str += "".join(at_parts)
            elif t == "mface":
                continue
            elif t == "markdown":
                for m in m_group:
                    text = m["data"].get("markdown") or m["data"].get("content", "")
                    abm.message.append(Plain(text=text))
                    message_str += text
            else:
                for m in m_group:
                    try:
                        if t not in ComponentTypes:
                            logger.warning(
                                f"不支持的消息段类型，已忽略: {t}, data={m['data']}"
                            )
                            continue
                        a = ComponentTypes[t](**m["data"])
                        abm.message.append(a)
                    except Exception as e:
                        logger.exception(
                            f"消息段解析失败: type={t}, data={m['data']}. {e}"
                        )
                        continue

        abm.timestamp = int(time.time())
        abm.message_str = message_str
        abm.raw_message = event

        return abm

    def run(self) -> Awaitable[Any]:
        if not self.host:
            logger.warning("OneBot reverse host unset, using loopback.")
            self.host = "127.0.0.1"
        if not self.port:
            logger.warning("OneBot reverse port unset, using 6199.")
            self.port = 6199

        coro = self.bot.run_task(
            host=self.host,
            port=int(self.port),
            shutdown_trigger=self.shutdown_trigger_placeholder,
        )

        logging.getLogger("aiocqhttp").setLevel(logging.ERROR)
        self.shutdown_event = asyncio.Event()
        return coro

    async def terminate(self) -> None:
        if hasattr(self, "shutdown_event"):
            self.shutdown_event.set()
        await self._close_reverse_ws_connections()

    async def _close_reverse_ws_connections(self) -> None:
        api_clients = getattr(self.bot, "_wsr_api_clients", None)
        event_clients = getattr(self.bot, "_wsr_event_clients", None)

        ws_clients: set[Any] = set()
        if isinstance(api_clients, dict):
            ws_clients.update(api_clients.values())
        if isinstance(event_clients, set):
            ws_clients.update(event_clients)

        close_tasks: list[Awaitable[Any]] = []
        for ws in ws_clients:
            close_func = getattr(ws, "close", None)
            if not callable(close_func):
                continue
            try:
                close_result = close_func(code=1000, reason="Adapter shutdown")
            except TypeError:
                close_result = close_func()
            except Exception:
                continue

            if inspect.isawaitable(close_result):
                close_tasks.append(close_result)

        if close_tasks:
            await asyncio.gather(*close_tasks, return_exceptions=True)

        if isinstance(api_clients, dict):
            api_clients.clear()
        if isinstance(event_clients, set):
            event_clients.clear()

    async def shutdown_trigger_placeholder(self) -> None:
        await self.shutdown_event.wait()
        logger.info("aiocqhttp 适配器已被关闭")

    def meta(self) -> PlatformMetadata:
        return self.metadata

    def create_event(self, message: AstrBotMessage) -> AiocqhttpMessageEvent:
        """Creates an aiocqhttp message event.

        Args:
            message: AstrBot message object to wrap.

        Returns:
            Created aiocqhttp message event.
        """
        bot = self.bot
        return AiocqhttpMessageEvent(
            message_str=message.message_str,
            message_obj=message,
            platform_meta=self.meta(),
            session_id=message.session_id,
            bot=bot,
            transport_guard=partial(self._ensure_transport_available, bot),
        )

    async def handle_msg(self, message: AstrBotMessage) -> None:
        """Admit incoming messages once without filtering distinct user actions.

        Args:
            message: Converted OneBot message, notice, or request.
        """
        identity = None
        raw = message.raw_message
        message_id = str(message.message_id or "")
        if (
            isinstance(raw, dict)
            and raw.get("post_type") == "message"
            and message_id not in {"", "0"}
        ):
            identity = (
                str(message.self_id),
                str(message.type),
                str(message.session_id),
                str(message.sender.user_id),
                message_id,
            )
            if identity in self._received_message_ids:
                self._received_message_ids.move_to_end(identity)
                return
        # Queue admission and identity recording have no intervening await.
        self.commit_event(self.create_event(message))
        if identity is not None:
            self._received_message_ids[identity] = None
            if len(self._received_message_ids) > 4096:
                self._received_message_ids.popitem(last=False)

    def get_client(self) -> CQHttp:
        return self.bot
