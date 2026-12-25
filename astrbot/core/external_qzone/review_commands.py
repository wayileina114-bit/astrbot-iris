"""Original QQ review commands consume exact native draft versions and receipts."""

import asyncio

from aiocqhttp.exceptions import ActionFailed

from astrbot.core import logger
from astrbot.core.companion.command_input import prepare_command_input
from astrbot.core.platform.astr_message_event import bind_outgoing_send_authority
from astrbot.core.platform_state import PlatformSendBlocked


async def run_publication_command(consumer, event, *, status=False):
    """Use the original administrator command with immutable platform attachments."""
    event.stop_event()
    if consumer is None or not event.is_admin():
        return
    service = consumer.service
    source = await prepare_command_input(service.context, event)
    if source is None:
        return

    async def permitted():
        current = await service.sources.read(
            event, source.message_id, revision=source.revision
        )
        if (
            current.get("state") != "available"
            or not event.is_admin()
            or not await service._authorize(event)
        ):
            raise PlatformSendBlocked("QQ-space command authority changed")
        return current

    async def authorized(_event, _request):
        try:
            await permitted()
        except (ValueError, PlatformSendBlocked):
            return False
        return True

    try:
        current = await permitted()
        if status:
            result = await service.status(event)
            if result.get("state") != "available":
                return
            account = result["account"]
            video = {
                "disabled": "已关闭",
                "credentials_unavailable": "缺少 H5 凭据",
                "credentials_bound": "已绑定 H5 凭据，远程授权未验证",
            }[result["video_publish"]]
            message = f"QQ 空间账号 {account['bot_id']}。视频发布：{video}。"
        else:
            command = event.message_str.strip()
            words = command.split(maxsplit=2)
            if words[:2] != ["qzone", "post"] or not source.text.strip().endswith(
                command
            ):
                return
            content = words[2] if len(words) == 3 else ""
            media = []
            for identity in dict.fromkeys((source.message_id, *current["reply_to"])):
                original = (
                    current
                    if identity == source.message_id
                    else await service.sources.read(event, identity)
                )
                if original.get("state") != "available":
                    raise ValueError("Quoted publication source unavailable")
                assets = original["assets"]
                if (
                    identity != source.message_id
                    and len(assets) == 2
                    and {asset["kind"].casefold() for asset in assets}
                    == {"image", "video"}
                ):
                    # A quoted video can include its preview as a second component.
                    assets = [
                        asset for asset in assets if asset["kind"].casefold() == "video"
                    ]
                for asset in assets:
                    kind = str(asset["kind"]).casefold()
                    if kind not in {"image", "video"}:
                        raise ValueError("Unsupported publication attachment")
                    media.append(
                        {
                            "namespace": "platform",
                            "source_id": identity,
                            "revision": original["revision"],
                            "position": asset["position"],
                            "kind": kind,
                        }
                    )
            result = await consumer.publish(
                event,
                event.get_extra("_companion_prepared"),
                text=content,
                media=media,
                authorize=lambda: authorized(event, None),
                review_mode="literal",
            )
            message = (
                f"说说已发布，编号 {result['post_id']}。"
                if result.get("state") == "acknowledged"
                else "发布结果未确认，未重复提交。"
                if result.get("state") in {"requested", "unknown"}
                else "说说未发布，请检查当前权限、正文和附件。"
            )
    except PlatformSendBlocked:
        return
    except (ValueError, OSError):
        message = "说说未发布，请检查当前权限、正文和附件。"
    await _command_reply(consumer, event, source, message, permitted, authorized)


async def _command_reply(consumer, event, source, message, permitted, authorize):
    async def send_reply():
        before = len(event.get_extra("source_deliveries") or ())
        try:
            await permitted()
            with bind_outgoing_send_authority(permitted):
                await event.send(event.plain_result(message))
        except PlatformSendBlocked:
            return {"state": "not_submitted"}
        except ActionFailed:
            return {"state": "rejected"}
        except Exception:
            return {"state": "unknown", "retry_allowed": False}
        delivered = (event.get_extra("source_deliveries") or ())[before:]
        identities = [row["message_id"] for row in delivered if row.get("message_id")]
        return (
            {"state": "acknowledged", "message_ids": identities}
            if identities
            else {"state": "unknown", "retry_allowed": False}
        )

    return await consumer.actions.run(
        event,
        event.get_extra("_companion_prepared"),
        "qzone_command_reply",
        {
            "scope": consumer.service.sources._scope(event),
            "source": source.message_id,
            "revision": source.revision,
        },
        send_reply,
        authorize=authorize,
    )


async def run_review_command(store, event, query):
    """Run original administrator review syntax without a separate chat request.

    Args:
        store: Current native Qzone draft owner under the original Star lifecycle.
        event: Actual original command event selected by native permission filters.
        query: Original rest-of-command text, without caller-selected scope.

    Returns:
        Actual read, committed, acknowledged or unknown result independently of
        the review response's transport receipt. No unknown publication is replayed.
    """
    if store is None or not event.is_admin():
        return {"state": "permission_denied"}
    event.stop_event()
    if await prepare_command_input(store.context, event) is None:
        return {"state": "unavailable"}
    if not store.current(event) or not await store.service._authorize(event):
        return {"state": "permission_denied"}
    parts = store._strip_wake_prefix(store.context, event.message_str).split(maxsplit=1)
    command = parts[0] if parts else ""
    operations = {
        "看稿": "view",
        "查看稿件": "view",
        "过稿": "publish",
        "通过稿件": "publish",
        "通过投稿": "publish",
        "拒稿": "reject",
        "拒绝稿件": "reject",
        "拒绝投稿": "reject",
        "回评": "reply",
        "回复评论": "reply",
        "查评": "scan_replies",
        "检查回评": "scan_replies",
        "自动回评": "scan_replies",
    }
    operation = operations.get(command)
    states = {
        "pending": "待审核",
        "approved": "已审批",
        "published": "已发布",
        "rejected": "已拒绝",
        "recalled": "已撤回",
    }
    words = query.strip().split(maxsplit=1)
    number = None
    if words:
        try:
            number = int(words[0])
        except ValueError:
            number = 0
    result, shown = {"state": "invalid_arguments"}, []
    if operation == "scan_replies" and not words:
        try:
            outcome, count = await store.publication.run_replies(event, manual=True)
            result = {"state": outcome.state, "acknowledged_replies": count}
        except (ValueError, OSError):
            result = {"state": "failed", "acknowledged_replies": 0}
        message = (
            f"回评巡查已完成，确认发送 {result['acknowledged_replies']} 条。"
            if result["state"] == "completed"
            else f"回评巡查未完整结束，已确认发送 {result['acknowledged_replies']} 条。"
        )
    elif operation == "reply" and number is not None and number > 0:
        ordinal = None
        if len(words) > 1:
            try:
                ordinal = int(words[1])
            except ValueError:
                ordinal = 0
        if ordinal is not None and ordinal < 1:
            message = "评论序号需要从 1 开始。"
        else:
            try:
                result = await store.publication.reply(event, number, ordinal)
            except (ValueError, OSError):
                result = {"state": "unavailable"}
            message = (
                f"稿件 #{number} 已确认回评。"
                if result.get("state") == "acknowledged"
                else f"稿件 #{number} 的回评结果不明，未重复提交。"
                if result.get("state") == "unknown"
                else f"稿件 #{number} 未回评，请核对发布状态及评论序号。"
            )
    elif operation == "view" and not words:
        result = await store.list(event)
        if result.get("state") == "available":
            shown = sorted(
                (row for row in result["drafts"] if row["state"] == "pending"),
                key=lambda row: row["display_id"],
            )[-10:]
            message = "暂无待审核稿件。"
        else:
            message = "当前稿件不可用。"
    elif (
        operation is not None
        and number is not None
        and number > 0
        and (len(words) == 1 or operation == "reject")
    ):
        identity = await store.resolve_number(event, number)
        actual = (
            await store.read(event, identity) if identity else {"state": "unavailable"}
        )
        if actual.get("state") != "available":
            result, message = actual, f"稿件 #{number} 不存在或当前不可用。"
        else:
            draft = actual["draft"]
            if operation == "view":
                result, shown, message = actual, [draft], ""
            elif draft["state"] != "pending":
                result, message = (
                    {"state": "not_submitted", "reason": "draft_not_pending"},
                    f"稿件 #{number} 当前是 {states[draft['state']]}，不能重复审核或发布。"
                    + (
                        "发布结果不明，已保留实际记录，不会自动重发。"
                        if draft.get("publication_state") == "unknown"
                        else ""
                    ),
                )
            else:
                result = (
                    await store.publish(
                        event, identity, expected_revision=draft["revision"]
                    )
                    if operation == "publish"
                    else await store.update(
                        event,
                        identity,
                        expected_revision=draft["revision"],
                        operation=operation,
                        reason=words[1]
                        if operation == "reject" and len(words) > 1
                        else "",
                    )
                )
                state = result.get("state")
                if state == "acknowledged":
                    message = f"稿件 #{number} 已确认发布。帖子：{result['post_id']}"
                elif state == "committed":
                    message = f"稿件 #{number} 已拒绝。"
                elif state == "unknown":
                    message = f"稿件 #{number} 发布结果不明，不会自动重复发布。"
                elif result.get("reason") == "life_entry_already_published":
                    message = (
                        f"稿件 #{number} 对应的生活记录已发布，草稿和原图仍可查看。"
                    )
                elif result.get("reason") == "life_publication_unresolved":
                    message = f"稿件 #{number} 对应的生活记录发布结果待确认，草稿和原图仍可查看。"
                else:
                    message = f"稿件 #{number} 未发布或未修改，请看稿核对当前状态。"
                current = await store.read(event, identity)
                if current.get("state") == "available":
                    shown = [current["draft"]]
    else:
        message = "用法：看稿 [稿件ID]；过稿 <稿件ID>；拒稿 <稿件ID> [原因]；回评 <稿件ID> [评论序号]；撤稿 <稿件ID>。"
    if operation == "view" and shown:
        message = "\n\n".join(
            f"稿件 #{row['display_id']} · 版本 {row['revision']} · {states[row['state']]}\n{row['content']}"
            + (f"\n原图：{len(row['media'])} 张" if row["media"] else "")
            + (
                f"\n拒绝原因：{row['reject_reason']}"
                if row.get("reject_reason")
                else ""
            )
            + (f"\n帖子：{row['published_fid']}" if row.get("published_fid") else "")
            + (
                "\n发布结果不明，不会自动重复发布。"
                if row.get("publication_state") == "unknown"
                else ""
            )
            for row in shown
        )

    async def permitted():
        if (
            not store.current(event)
            or not event.is_admin()
            or not await store.service._authorize(event)
        ):
            raise PlatformSendBlocked("Draft review response authority changed")
        for draft in shown:
            current = await store.read(event, draft["draft_id"])
            if (
                current.get("state") != "available"
                or current["draft"]["revision"] != draft["revision"]
            ):
                raise PlatformSendBlocked(
                    "Draft review version changed before response"
                )

    try:
        references = [
            await store.review_text(
                event, draft["draft_id"], expected_revision=draft["revision"]
            )
            for draft in shown
        ]
        await permitted()
        async with store.sources.delivery_dependencies(event, references):
            with bind_outgoing_send_authority(permitted):
                await event.send(event.plain_result(message))
    except (PlatformSendBlocked, ValueError):
        return {"state": "permission_denied"}
    return result


async def run_submission_command(store, event, *, generated=False):
    """Submit or withdraw a post through the original command and source owners.

    Args:
        store: Current native Qzone draft owner.
        event: Actual member or administrator command.
        generated: The original administrator writing command selected this route.

    Returns:
        Actual draft outcome independent of the command reply transport.
    """
    event.stop_event()
    if store is None:
        return {"state": "unavailable"}
    if generated and not event.is_admin():
        return {"state": "permission_denied"}
    try:
        source = await prepare_command_input(store.context, event)
        if source is None or not store.current(event, submission=True):
            return {"state": "permission_denied"}
        words = store._strip_wake_prefix(store.context, source.text).split(maxsplit=1)
        if not words:
            return {"state": "unavailable"}
        if words[0] == "撤稿":
            try:
                number = int(words[1]) if len(words) == 2 else 0
            except ValueError:
                number = 0
            result = await store.recall_submission(event, number)
            message = (
                f"稿件 #{number} 已撤回。"
                if result.get("state") == "committed"
                else "无法撤回稿件。请核对编号及是否仍待审核。"
            )
        else:
            result = await store.submit(event, source, generated=generated)
            message = (
                (
                    f"稿件 #{result['display_id']} 已保存，请审核后再发布。"
                    if generated
                    else f"投稿已收到，稿件编号 #{result['display_id']}。"
                )
                if result.get("state") == "acknowledged"
                else "写稿结果不明，未重复请求。"
                if result.get("state") == "unknown"
                else "写稿未成功，未保存草稿，请稍后重试。"
                if generated
                else "投稿未保存，请检查正文和原图是否可用。"
            )

        async def permitted():
            current = await store.sources.read(
                event, source.message_id, revision=source.revision
            )
            if (
                current.get("state") != "available"
                or not store.current(event, submission=True)
                or generated
                and not (event.is_admin() and store.current(event))
            ):
                raise PlatformSendBlocked("Submission command authority changed")

        async def authorized_reply(_event, _request):
            try:
                await permitted()
            except (ValueError, PlatformSendBlocked):
                return False
            return True

        reply = _command_reply(
            store.consumer, event, source, message, permitted, authorized_reply
        )

        async def notify():
            try:
                await store.publication.notifications.notify(
                    event, result, kind="submission"
                )
            except Exception as error:
                logger.warning(
                    "QQ-space submission notice failed (%s)", type(error).__name__
                )

        if result.get("state") == "acknowledged" and result.get("revision") == 1:
            await asyncio.gather(reply, notify())
        else:
            await reply
        return result
    except (ValueError, OSError, PlatformSendBlocked):
        return {"state": "unavailable"}
