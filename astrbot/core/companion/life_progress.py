"""Time-aware views of an observed activity. Reading never advances the clock."""

import re
from collections.abc import Mapping
from datetime import datetime, timedelta
from datetime import time as day_time

PRESENCE_MODES = frozenset({"solo", "with_owner", "awaiting_owner"})
ACTIVE_PRESENCE_MODES = frozenset({"with_owner", "awaiting_owner"})
DEFAULT_OWNER_PRESENCE_MAX_HOLD_SECONDS = 14400
SYNTHETIC_CHAT_ACTIVITIES = frozenset({"正在和主人聊天", "正在聊天"})
SYNTHETIC_CHAT_TTL_SECONDS = 20 * 60


def is_synthetic_chat_activity(value) -> bool:
    """Return True when an activity is a synthetic temporary chat placeholder."""
    return isinstance(value, str) and value.strip() in SYNTHETIC_CHAT_ACTIVITIES

# Old free-form outfits sometimes end with a posture, even inside a clothing
# annotation. Leave garment annotations, prints and footwear details intact.
_POSE = re.compile(
    r"(?:(?:双脚|两脚|一只脚|(?<![光赤])脚|双腿|两腿|腿|身子|身体|整个人|人)?"
    r"(?:此刻|现在|依然|仍然|仍|一直|还|正(?:在)?|微微|轻轻地?|悄悄地?|懒洋洋地?|安静地?|舒舒服服地?|半)*)"
    r"(?:蜷缩|蜷|缩|窝|躺|趴|坐|站|蹲|倚|靠|斜靠|依偎|半躺|平躺|埋|裹)"
    r"(?:着)?(?:在|于|进|到)[^，,；;。()\n（）]*"
)
_PATTERN_CLAUSE_RE = re.compile(r"(?:印着|印有|图案是|图案为|图案有|绣着|绘有|画着)")
_WEARING = re.compile(r"(?:身穿|身着|穿着|穿上|脚穿|脚踩|披着|戴着|赤足|光脚|赤脚)")
_PLAN = re.compile(r"(?:准备|打算|计划|正要|接下来想)(?:去)?([^，,。；;！？\n]+)$")
_RESULT = re.compile(
    r"(?:刚刚?|已经|已将|已把|已然)[^，,。；;！？\n]{0,36}(?:好|完|了|妥|结束|完成)|完毕"
)


def wearable_text(value):
    """Keep only durable clothing details from a free-form outfit description."""
    if not isinstance(value, str):
        return ""
    if not _POSE.search(value):
        return value.strip()

    def without_pose(match):
        text = match.group()
        clause_before = re.split(r"[，,；;。(\n（]", value[: match.start()])[-1]
        if _PATTERN_CLAUSE_RE.search(clause_before):
            return text
        # A scene can also precede the clothing, without a comma.
        rest = _WEARING.search(text)
        return text[rest.start() :] if rest else ""

    text = _POSE.sub(without_pose, value)
    text = re.sub(r"[（(][，,；;、\s]*[）)]", "", text)
    text = re.sub(r"([（(])[，,；;、\s]+", r"\1", text)
    text = re.sub(r"[，,；;、]\s*(?=[，,；;、）)])", "", text)
    return text.strip(" ，,；;、。\n")


def _parse_aware_iso(value):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value)
    except (TypeError, ValueError, OSError, OverflowError):
        return None
    return dt if dt.tzinfo is not None else None


def is_presence_locked(state, now) -> bool:
    """Return True only when an active same-day owner presence lock is unexpired."""
    if not isinstance(state, Mapping) or now is None or getattr(now, "tzinfo", None) is None:
        return False
    progress = activity_progress(state, state.get("activity_progress"), stored=True)
    if progress.get("presence_mode") not in ACTIVE_PRESENCE_MODES:
        return False
    hold_dt = _parse_aware_iso(progress.get("hold_until"))
    if hold_dt is None:
        return False
    now_local = now.astimezone(hold_dt.tzinfo)
    if now_local.date() != hold_dt.date():
        return False
    return now.timestamp() < hold_dt.timestamp()


def activity_progress(
    state,
    proposed,
    *,
    stored=False,
    allow_presence=False,
    now=None,
    max_hold_seconds=DEFAULT_OWNER_PRESENCE_MAX_HOLD_SECONDS,
):
    """Bind a model estimate to a particular activity, never to a wake timer."""
    if not isinstance(proposed, Mapping):
        return {}
    activity, started = state.get("current_activity"), state.get("activity_started_at")
    if not activity or not started:
        return {}
    if stored and (proposed.get("activity"), proposed.get("started_at")) != (
        activity,
        started,
    ):
        return {}
    fields = {}
    duration = proposed.get("duration_seconds")
    if type(duration) is int and 0 < duration <= 86400:
        fields["duration_seconds"] = duration
    for key in ("completed_step", "next_intent"):
        text = proposed.get(key)
        if isinstance(text, str) and text.strip():
            fields[key] = text.strip()[:120]
    raw_mode = proposed.get("presence_mode")
    if (stored or allow_presence) and raw_mode in ACTIVE_PRESENCE_MODES:
        if stored:
            hold_dt = _parse_aware_iso(proposed.get("hold_until"))
            if hold_dt is not None:
                fields["presence_mode"] = raw_mode
                fields["hold_until"] = hold_dt.isoformat()
        else:
            ref = now if (now is not None and getattr(now, "tzinfo", None) is not None) else _parse_aware_iso(started)
            if ref is not None:
                cap = DEFAULT_OWNER_PRESENCE_MAX_HOLD_SECONDS
                if type(max_hold_seconds) is int and max_hold_seconds > 0:
                    cap = max(3600, min(max_hold_seconds, 28800))
                est = fields.get("duration_seconds") or 0
                hold_secs = max(3600, min(est + 1800, cap)) if est else min(7200, cap)
                until_dt = ref + timedelta(seconds=hold_secs)
                eod = datetime.combine(ref.date(), day_time(23, 59, 59), tzinfo=ref.tzinfo)
                if until_dt > eod:
                    until_dt = eod
                if until_dt > ref:
                    fields["presence_mode"] = raw_mode
                    fields["hold_until"] = until_dt.isoformat()
    if not fields:
        return {}
    return {"activity": activity, "started_at": started, **fields}


def timed_scene(state, now, *, short_activity=False):
    """Decorate a scoped snapshot, without committing a guessed transition."""
    result = dict(state)
    temp_chat_at = result.pop("_temp_chat_at", None)
    temp_chat_base = result.pop("_temp_chat_base", None)
    result.pop("_base_scene_at", None)
    result.pop("_base_activity_stamp", None)
    progress = activity_progress(
        state, result.pop("activity_progress", None), stored=True
    )
    activity = state.get("current_activity")
    if not activity:
        return result
    synthetic_chat = is_synthetic_chat_activity(activity)
    start = _parse_aware_iso(state.get("activity_started_at"))
    if start is None and synthetic_chat:
        start = _parse_aware_iso(state.get("updated_at"))
    if start is None:
        if synthetic_chat:
            timing = {
                "elapsed_seconds": 0,
                "status": "needs_update",
                "last_activity": activity,
            }
            if state.get("scene_note"):
                timing["last_scene"] = state["scene_note"]
            result.update(current_activity="", scene_note="")
            result["activity_timing"] = timing
        return result
    elapsed = now.timestamp() - start.timestamp()
    if elapsed < 0:
        return result
    timing = {"elapsed_seconds": int(elapsed)}
    for key in ("completed_step", "next_intent", "duration_seconds"):
        if key in progress:
            timing[key] = progress[key]
    locked = is_presence_locked(
        {
            "current_activity": activity,
            "activity_started_at": state.get("activity_started_at"),
            "activity_progress": progress,
        },
        now,
    )
    if locked:
        timing["presence_mode"] = progress["presence_mode"]
        timing["hold_until"] = progress["hold_until"]
    # Older records have no estimate. Use the existing short-task upper bound
    # only to retire stale claims, never to assert completion or infer a successor.
    duration = progress.get("duration_seconds")
    if synthetic_chat:
        if (
            isinstance(temp_chat_at, (int, float))
            and not isinstance(temp_chat_at, bool)
            and temp_chat_at <= now.timestamp()
        ):
            chat_idle = now.timestamp() - float(temp_chat_at)
            expired_synthetic = chat_idle > SYNTHETIC_CHAT_TTL_SECONDS
        else:
            expired_synthetic = elapsed > SYNTHETIC_CHAT_TTL_SECONDS
        horizon = None
    else:
        expired_synthetic = False
        horizon = duration or (1800 if short_activity else None)
    # A legacy description can combine an observed result with a future
    # intention. Neither establishes an ongoing activity in the gap.
    intent = _PLAN.search(activity.rstrip("。！ ")) if not duration else None
    note = state.get("scene_note") or ""
    transition = bool(intent and _RESULT.search(note))
    if expired_synthetic or transition or (horizon and elapsed >= horizon):
        if locked:
            timing["status"] = "awaiting_followup"
            if transition and intent is not None:
                timing.setdefault("next_intent", intent.group(1))
        else:
            timing.update(
                status="transition" if transition else "needs_update",
                last_activity=activity,
            )
            if transition and intent is not None:
                timing.setdefault("next_intent", intent.group(1))
            if state.get("scene_note"):
                timing["last_scene"] = state["scene_note"]
            result.update(current_activity="", scene_note="")
    elif duration:
        timing.update(status="estimated", remaining_seconds=duration - int(elapsed))
    else:
        timing["status"] = "observed"
        if synthetic_chat:
            timing["temporary_chat"] = True
            if isinstance(temp_chat_base, Mapping) and temp_chat_base.get("activity"):
                timing["base_activity"] = str(temp_chat_base["activity"])
                base_started = temp_chat_base.get("started_at")
                if isinstance(base_started, str) and base_started:
                    timing["base_started_at"] = base_started
                    base_dt = _parse_aware_iso(base_started)
                    if base_dt is not None:
                        base_elapsed = now.timestamp() - base_dt.timestamp()
                        if base_elapsed >= 0:
                            timing["base_elapsed_seconds"] = int(base_elapsed)
    result["activity_timing"] = timing
    return result


def timing_context(state):
    """Describe the source time and uncertainty without scripting a reply."""
    timing = state.get("activity_timing")
    if not timing:
        return ""
    seconds = timing["elapsed_seconds"]
    ago = f"约 {(seconds + 30) // 60} 分钟" if seconds >= 60 else f"{seconds} 秒"
    parts = [f"这一阶段开始于{ago}前"]
    if base_activity := timing.get("base_activity"):
        base_sec = timing.get("base_elapsed_seconds")
        if isinstance(base_sec, int) and base_sec >= 0:
            base_ago = f"约 {(base_sec + 30) // 60} 分钟" if base_sec >= 60 else f"{base_sec} 秒"
            parts.append(
                f"原本正在：{base_activity}（开始于{base_ago}前），只是临时被消息唤醒聊天，身体和场景仍延续原本状态"
            )
        else:
            parts.append(
                f"原本正在：{base_activity}，只是临时被消息唤醒聊天，身体和场景仍延续原本状态"
            )
    if timing["status"] == "transition":
        parts.append(
            f"当时的画面：{timing['last_scene']}。这是上次观察，已结束的动作不再当作此刻的动作"
        )
    if completed := timing.get("completed_step"):
        parts.append(f"此前已完成：{completed}")
    if duration := timing.get("duration_seconds"):
        parts.append(f"本阶段原估约 {duration / 60:g} 分钟")
    if timing["status"] == "awaiting_followup":
        parts.append(
            "原估时段已到，当前仍处于与主人共同在场/等待确认中，不要擅自结束或换场"
        )
    elif timing["status"] == "needs_update":
        parts.append(
            f"上次记录：{timing['last_activity']}。已过预计时段，进度待确认，不能断定仍在原地做这一步或已经完成"
        )
    if intent := timing.get("next_intent"):
        parts.append(f"当时打算：{intent}（未确认）")
    return "；".join(parts)
