"""Owner-DM-only mood physics and fail-closed restraint routing."""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from datetime import datetime, tzinfo
from enum import StrEnum
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .store import SoulStateStore


def _resolve_tz(tz: tzinfo | str | None) -> tzinfo | None:
    if isinstance(tz, tzinfo):
        return tz
    if isinstance(tz, str):
        name = tz.strip()
        if not name:
            return None
        try:
            return ZoneInfo(name)
        except (ValueError, ZoneInfoNotFoundError):
            return None
    return None

_DEFAULT_TAU = {
    "warmth": 2 * 3600.0,
    "energy": 4 * 3600.0,
    "curiosity": 6 * 3600.0,
    "pout_level": 1 * 3600.0,
    "owner_fatigue_est": 2 * 3600.0,
}


class RestraintMode(StrEnum):
    NORMAL = "normal"
    GENTLE_BRIEF = "gentle_brief"
    PLAYFUL = "playful"
    SLEEPY_COZY = "sleepy_cozy"


@dataclass(frozen=True)
class MoodVector:
    warmth: float = 0.65
    energy: float = 0.65
    curiosity: float = 0.60
    pout_level: float = 0.05
    owner_fatigue_est: float = 0.20
    last_updated_ts: float = 0.0
    last_owner_msg_ts: float = 0.0
    restraint_mode: str = "normal"

    @classmethod
    def from_dict(cls, value: Mapping | None):
        values = asdict(cls())
        if value:
            values.update({key: value[key] for key in values if key in value})
        for key, default in _DEFAULT_TAU.items():
            values[key] = max(0.0, min(1.0, float(values[key])))
        values["restraint_mode"] = str(RestraintMode(values["restraint_mode"]))
        return cls(**values)

    def to_dict(self) -> dict:
        return asdict(self)


def clamp01(value: float) -> float:
    if not math.isfinite(value):
        return 0.0
    return max(0.0, min(1.0, float(value)))


_OWNER_ENERGY_DELTA_LIMIT = 0.15
_OWNER_ENERGY_DELTA_TTL = 30 * 60


def _finite_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def project_life_energy(
    life_energy: object, *, fallback: float = 0.65, private_delta: float = 0.0,
) -> float:
    """Normalize the public Life baseline and optionally adjust an owner view."""
    energy = _finite_number(life_energy)
    base = energy / 100.0 if energy is not None and 0 <= energy <= 100 else fallback
    delta = _finite_number(private_delta) or 0.0
    limit = _OWNER_ENERGY_DELTA_LIMIT
    return clamp01(base + max(-limit, min(limit, delta)))


def project_owner_mood(
    life_energy: object, mood: MoodVector | None, *, now_ts: float,
) -> MoodVector:
    """Derive a transient owner view using the timestamp of the last owner message."""
    baseline = MoodVector()
    mood = baseline if mood is None else mood
    energy = _finite_number(life_energy)
    if energy is None or not 0 <= energy <= 100:
        # Without an independent life reading the current mood is the only signal.
        return replace(mood, restraint_mode=str(route_restraint(mood)))
    recent = mood.last_owner_msg_ts > 0 and (
        0 <= now_ts - mood.last_owner_msg_ts < _OWNER_ENERGY_DELTA_TTL
    )
    delta = mood.energy - baseline.energy if recent else 0.0
    projected = replace(mood, energy=project_life_energy(life_energy, private_delta=delta))
    return replace(projected, restraint_mode=str(route_restraint(projected)))


def route_restraint(vec: MoodVector) -> RestraintMode:
    """Deterministic routing; hysteresis requires an actual previous mode."""
    if vec.energy < 0.22 and vec.owner_fatigue_est >= 0.68:
        return RestraintMode.SLEEPY_COZY
    if vec.energy < 0.62 and vec.owner_fatigue_est >= 0.50:
        return RestraintMode.GENTLE_BRIEF
    if vec.energy >= 0.65 and vec.curiosity >= 0.60 and vec.owner_fatigue_est < 0.40 and vec.pout_level < 0.35:
        return RestraintMode.PLAYFUL
    return RestraintMode.NORMAL


_SKY_PHASES = (
    (5, "midnight", "深夜"),
    (7, "dawn", "黎明"),
    (12, "morning", "上午"),
    (17, "afternoon", "午后"),
    (19, "dusk", "黄昏"),
    (24, "night", "夜晚"),
)


def get_sky_phase(
    now_ts: float | None = None,
    *,
    local_hour: int | None = None,
    tz: tzinfo | str | None = None,
) -> dict:
    """Describe the time of day using the supplied timezone or host local time."""
    hour = local_hour
    if hour is None:
        ts = time.time() if now_ts is None else now_ts
        resolved = _resolve_tz(tz)
        hour = datetime.fromtimestamp(ts, resolved).hour
    phase, label = next((phase, label) for end, phase, label in _SKY_PHASES if hour < end)
    return {"phase": phase, "label": label, "hour": hour}


def _apply_decay(state: dict, now: float) -> dict:
    # Bound elapsed time under wall-clock rollback and long sleeps.
    previous = _finite_number(state.get("last_updated_ts")) or now
    now = max(previous, now)
    elapsed = min(30 * 86400.0, now - previous)
    vector = MoodVector.from_dict(state)
    baselines = MoodVector(pout_level=0.0, owner_fatigue_est=0.0)
    for key, tau in _DEFAULT_TAU.items():
        baseline = getattr(baselines, key)
        state[key] = baseline + (getattr(vector, key) - baseline) * math.exp(-elapsed / tau)
    state["last_updated_ts"] = now
    state["restraint_mode"] = str(route_restraint(MoodVector.from_dict(state)))
    return state


def apply_vitality_deltas(
    previous: Mapping | None, deltas: Mapping[str, float], now_ts: float | None = None
) -> dict:
    """Apply elapsed decay and bounded vitality changes to a copy of the mood.

    Args:
        previous: Previously stored mood, or None for the initial baseline.
        deltas: Requested changes keyed by mood dimension.
        now_ts: Event timestamp in seconds, defaulting to the current time.

    Returns:
        The updated mood snapshot.
    """
    now = time.time() if now_ts is None else now_ts
    state = MoodVector.from_dict(previous).to_dict()
    _apply_decay(state, now)
    # A delayed outbox entry was experienced at its original timestamp.
    # Decay its contribution up to the current state without rewinding time.
    delay = min(30 * 86400.0, max(0.0, state["last_updated_ts"] - now))
    for key in _DEFAULT_TAU.keys() & deltas.keys():
        delta = deltas[key]
        if isinstance(delta, (int, float)) and math.isfinite(delta):
            bounded = max(-0.10, min(0.10, delta))
            state[key] = clamp01(
                state[key] + bounded * math.exp(-delay / _DEFAULT_TAU[key])
            )
    state["restraint_mode"] = str(route_restraint(MoodVector.from_dict(state)))
    return state


def mood_activity_bias(mood_state: MoodVector | Mapping | None, candidate_kind: str) -> float:
    """Return a bounded, read-only preference multiplier for an activity.

    Args:
        mood_state: The current mood snapshot, if available.
        candidate_kind: The activity being considered.

    Returns:
        A multiplier in [0.8, 1.2], with 1.0 representing neutral preference.
    """
    if mood_state is None:
        return 1.0
    vec = mood_state if isinstance(mood_state, MoodVector) else MoodVector.from_dict(mood_state)
    signal = 0.0
    if candidate_kind in {"research", "explore", "explore_web", "explore_pixiv"}:
        signal = 2 * vec.curiosity - 1
    elif candidate_kind in {"drawing", "draw", "create", "create_art"}:
        signal = vec.energy + vec.warmth - 1
    elif candidate_kind in {"rest", "nap"}:
        signal = 1 - 2 * vec.energy
    elif candidate_kind in {"reach_out", "speak"}:
        signal = -vec.pout_level
    return max(0.8, min(1.2, 1.0 + 0.2 * signal))


def format_activity_age(started_at_ts: float | None, now_ts: float) -> str | None:
    """Format the elapsed activity time in five-minute increments.

    Args:
        started_at_ts: Activity start as a timestamp in seconds.
        now_ts: Current timestamp in seconds.

    Returns:
        A Chinese age label, or None for an invalid or future start.
    """
    try:
        if not math.isfinite(started_at_ts) or not math.isfinite(now_ts):
            return None
        elapsed = now_ts - started_at_ts
    except (TypeError, OverflowError):
        return None
    if elapsed < 0 or not math.isfinite(elapsed):
        return None
    if elapsed < 300:
        return "刚开始"
    return f"约 {math.floor(elapsed / 300) * 5} 分钟"


def describe_cat_posture(
    vector: MoodVector | Mapping,
    now_ts: float | None = None,
    *,
    tz: tzinfo | str | None = None,
) -> dict:
    """Translate a mood snapshot into a short, display-ready posture."""
    vec = vector if isinstance(vector, MoodVector) else MoodVector.from_dict(vector)
    sky = get_sky_phase(now_ts, tz=tz)
    if vec.energy < 0.30:
        posture = ("curled_up", "蜷成一团", "放松", "绕在身边", "眯着眼，想安静靠一会儿。")
    elif vec.owner_fatigue_est >= 0.50:
        posture = ("keeping_company", "静静陪伴", "轻轻朝向你", "贴在身侧", "轻轻挨过来，陪你缓一缓。")
    elif vec.pout_level >= 0.35:
        posture = ("pouting", "小小闹别扭", "略向两侧", "尾尖轻摆", "耳朵偏了偏，还在听你说。")
    elif route_restraint(vec) == RestraintMode.PLAYFUL:
        posture = ("playful", "好奇探头", "竖起", "翘起", "探出脑袋，想凑近瞧瞧。")
    elif vec.warmth >= 0.70:
        posture = ("snuggling", "贴贴蹭蹭", "舒展", "轻轻绕过来", "凑近蹭了蹭，喉咙里咕噜一声。")
    else:
        posture = ("resting", "揣手趴坐", "自然朝前", "松松地搭着", "揣着爪子，安静地看着你。")
    posture_id, label, ears, tail, mood_line = posture
    return {
        "posture_id": posture_id, "label": label, "ears": ears, "tail": tail,
        "mood_line": mood_line, "sky_phase": sky,
    }


# Consume quotes and fences before splitting clauses, so punctuation inside them
# cannot introduce a self-report. Apostrophes within English words are retained.
_EXCLUDED_TEXT = re.compile(
    r"^[ \t]*>[^\r\n]*|```[\s\S]*?```|“[^”]*”|「[^」]*」"
    r"|‘(?:[^’]|(?<=[a-z])’(?=[a-z]))*?’(?![a-z0-9])"
    r'|"(?:\\[^\r\n]|[^"\\])*"'
    r"|(?<![a-z0-9])'(?:\\[^\r\n]|[^'\\]|(?<=[a-z])'(?=[a-z]))*?'(?![a-z0-9])"
    r"""|(?P<unpaired>```|[“”「」‘"]|(?<![a-z0-9])['’]|['’](?![a-z0-9]))""",
    re.IGNORECASE | re.MULTILINE,
)
_CLAUSE_SEPARATOR = re.compile(r"([，,：:。.!！;；?？\r\n…]+)")
_DEPENDENT_CLAUSE = re.compile(
    r"^(?:如果|假如|假设|假装|要是|万一|我以为|比如|例如|(?:我)?(?:只是)?(?:开(?:个)?玩笑|玩梗|在玩梗)|"
    r"(?:if|suppose|assuming|imagine|what if|pretend|for example)\b|(?:i(?: am|'m) )?(?:just )?joking\b)"
    r"|(?:说(?:道|过|着)?|写(?:道|着|了)?|转述|听说|\b(?:said|says|wrote|writes|read|told me))"
    r"\s*\x00?$"
)
_THIRD_PARTY_SUBJECT = re.compile(
    r"^(?:[他她它]|这(?:个|位)人|(?:我的?|一位)?(?:朋友|同事|室友)|"
    r"(?:he|she|they|(?:my|a) (?:friend|colleague|roommate))\b)"
)
_CN_TIME = r"(?:今天|现在|刚刚|刚才|目前|这会儿|最近)"
_EXPLICIT_SELF = re.compile(rf"^(?:{_CN_TIME}\s*)?我|^i(?:\b|')")
_CN_SELF = rf"(?:我\s*)?(?:{_CN_TIME}\s*)?(?:我\s*)?"
_CN_DEGREE = r"(?:其实|真的|真|有一点|有点|一点|非常|特别|太|很|好|挺|蛮|感觉|觉得|有些|更|还|也|\s)*"
_CN_END = r"(?:了|啊|呀|呢|啦|诶|哎)*"
_EN_SELF = r"(?:i(?: am|'m| feel| am feeling|'m feeling)\s+)?"
_EN_DEGREE = r"(?:(?:just|so|really|very|pretty|quite|a bit|a little|kind of|actually|too)\s+)*"
_EN_END = r"(?:\s+(?:today|now|right now|lately))?"
_EN_TIRED = r"(?:tired|sleepy|exhausted|worn out)"
_AFFECT_CUES = (
    (
        re.compile(
            rf"{_CN_SELF}{_CN_DEGREE}(累|困|疲惫|疲倦|想睡觉)(?:\1)*{_CN_END}"
            rf"|{_EN_SELF}{_EN_DEGREE}{_EN_TIRED}(?:\s+and\s+{_EN_DEGREE}{_EN_TIRED})*{_EN_END}(?:\s+累)?"
        ),
        {"energy": -0.12, "owner_fatigue_est": 0.30, "warmth": 0.02},
    ),
    (
        re.compile(
            rf"{_CN_SELF}{_CN_DEGREE}(心情不好|低落|丧|沮丧|难受|内耗|有压力|焦虑|"
            rf"难过|委屈|想哭|撑不住|喘不过气|心里堵)(?:\1)*{_CN_END}"
            rf"|{_EN_SELF}{_EN_DEGREE}(?:sad|upset|unhappy|anxious|overwhelmed){_EN_END}"
        ),
        {"energy": -0.08, "owner_fatigue_est": 0.18, "warmth": 0.025},
    ),
    (
        re.compile(
            rf"{_CN_SELF}{_CN_DEGREE}(期待|开心|高兴|兴奋|快乐|好耶|太棒)(?:\1)*{_CN_END}"
            rf"|{_EN_SELF}{_EN_DEGREE}(?:excited(?: about (?:it|this|the news))?|happy|looking forward to it)"
            rf"{_EN_END}"
        ),
        {"energy": 0.07, "curiosity": 0.04, "pout_level": -0.04},
    ),
    (
        re.compile(
            r"(?:我想|想|来)?(?:抱抱|摸摸头|摸头|揉揉|顺毛|贴贴|蹭蹭|亲亲)"
            r"|(?:我)?(?:喜欢你|想你)|乖猫|乖乖|真乖|好可爱|好厉害|真棒|做得好|辛苦啦"
        ),
        {"warmth": 0.035, "pout_level": -0.025},
    ),
    (re.compile(r"(?:真的?\s*)?(?:谢谢(?:你)?|thanks|thank you)"), {"warmth": 0.015}),
    (
        re.compile(r"(?:我)?(?:对不起|抱歉)|(?:i'm )?sorry|my bad"),
        {"warmth": 0.03, "pout_level": -0.05},
    ),
    (
        re.compile(r"小笨蛋|杂鱼|笨猫|逗逗你|逗你玩|调皮鬼"),
        {"curiosity": 0.025, "energy": 0.025, "pout_level": 0.015},
    ),
    (
        re.compile(r"别打扰(?:我)?|不要打扰(?:我)?|stop|(?:please )?leave me alone"),
        {"pout_level": 0.08, "warmth": -0.03, "curiosity": -0.02},
    ),
)
_REUNION_CAPS = {"warmth": 0.025, "curiosity": 0.020}


def classify_owner_affect(text: str) -> dict[str, float]:
    """Extract bounded mood deltas from clear, current owner expressions.

    Args:
        text: The text written by the owner in the current turn.

    Returns:
        Content deltas, or an empty dict when there is no clear evidence.
    """
    text = text or ""
    if len(text) > 4000:
        text = text[:4000] + "\x00"
    if any(match.group("unpaired") for match in _EXCLUDED_TEXT.finditer(text)):
        return {}
    # A placeholder prevents deletion from joining text into a new self-report.
    text = _EXCLUDED_TEXT.sub("\x00", text).casefold().replace("’", "'")
    parts = _CLAUSE_SEPARATOR.split(text)
    matched = set()
    dependent = False
    third_party = False
    for clause, separator in zip(parts[::2], [*parts[1::2], ""], strict=True):
        clause = clause.strip()
        dependent = dependent or bool(_DEPENDENT_CLAUSE.search(clause))
        if _THIRD_PARTY_SUBJECT.match(clause):
            third_party = True
        elif _EXPLICIT_SELF.match(clause):
            third_party = False
        if not (dependent or third_party or "?" in separator or "？" in separator):
            for index, (pattern, _) in enumerate(_AFFECT_CUES):
                if index not in matched and pattern.fullmatch(clause):
                    matched.add(index)
        if separator.strip("，,：: "):
            dependent = third_party = False
        elif clause and (":" in separator or "：" in separator):
            # An unquoted segment after a label can still belong to another speaker.
            dependent = True

    deltas: dict[str, float] = {}
    for index in sorted(matched):
        for axis, delta in _AFFECT_CUES[index][1].items():
            deltas[axis] = deltas.get(axis, 0.0) + delta
    if "owner_fatigue_est" in deltas:
        deltas["owner_fatigue_est"] = min(0.35, deltas["owner_fatigue_est"])
    return deltas


class MoodPhysicsEngine:
    """Apply bounded mood updates for the current owner-private turn."""

    def __init__(self, store: SoulStateStore, *, get_zone=None):
        self.store = store
        self._get_zone = get_zone

    async def on_owner_message(
        self,
        *,
        persona_id: str,
        message_text: str,
        now_ts: float | None = None,
        event_id: str | None = None,
        tz: tzinfo | str | None = None,
    ) -> dict:
        if not persona_id:
            raise ValueError("persona_id is required")
        now = time.time() if now_ts is None else now_ts
        updater = getattr(self.store, "update_mood_state", None)
        if callable(updater):
            return await updater(
                persona_id,
                lambda previous: self._owner_message_state(previous, message_text, now, tz=tz),
                **(
                    {"vitality_event": (event_id, "desk_note", now)} if event_id else {}
                ),
            )
        previous = await self.store.get_mood_state(persona_id)
        updated = self._owner_message_state(previous, message_text, now, tz=tz)
        updated["persona_id"] = persona_id
        return await self.store.save_mood_state(updated)

    def _owner_message_state(
        self,
        previous: dict | None,
        message_text: str,
        now: float,
        *,
        tz: tzinfo | str | None = None,
    ) -> dict:
        vector = MoodVector.from_dict(previous)
        last_owner = _finite_number(vector.last_owner_msg_ts) or 0.0
        last_updated = _finite_number(vector.last_updated_ts) or 0.0
        now = _finite_number(now)
        if now is None or now <= 0:
            return vector.to_dict()
        # Keep elapsed decay and the last owner turn monotonic under clock rollback.
        updated_at = max(last_updated, now)
        if last_updated > 0:
            previous = _apply_decay(vector.to_dict(), updated_at)
            vector = MoodVector.from_dict(previous)

        deltas = classify_owner_affect(message_text)
        if tz is None and self._get_zone is not None:
            tz = self._get_zone()
        if get_sky_phase(now, tz=tz)["phase"] == "midnight":
            deltas["owner_fatigue_est"] = deltas.get("owner_fatigue_est", 0.0) + 0.04
            deltas["warmth"] = deltas.get("warmth", 0.0) + 0.015
        gap_seconds = now - last_owner
        if last_owner > 0 and now >= last_updated:
            hours_past_threshold = max(0.0, gap_seconds / 3600.0 - 6.0)
            factor = -math.expm1(-hours_past_threshold / 12.0)
            for axis, cap in _REUNION_CAPS.items():
                deltas[axis] = deltas.get(axis, 0.0) + cap * factor

        warmth = clamp01(clamp01(vector.warmth + 0.005) + deltas.get("warmth", 0))
        energy = clamp01(clamp01(vector.energy + 0.007) + deltas.get("energy", 0))
        curiosity = clamp01(
            clamp01(vector.curiosity + 0.003) + deltas.get("curiosity", 0)
        )
        pout = clamp01(clamp01(vector.pout_level - 0.015) + deltas.get("pout_level", 0))
        fatigue = clamp01(
            clamp01(vector.owner_fatigue_est + 0.005)
            + deltas.get("owner_fatigue_est", 0)
        )
        if last_owner > 0 and 0 <= gap_seconds < 60:
            warmth = max(0.0, warmth - 0.01)
            energy = max(0.0, energy - 0.005)
        updated = MoodVector(
            warmth, energy, curiosity, pout, fatigue, updated_at, max(last_owner, now)
        )
        return replace(updated, restraint_mode=str(route_restraint(updated))).to_dict()

    async def activation_boost(self, *, persona_id: str, now_ts: float | None = None) -> float:
        """Read mood activation without persisting turn or recall observations."""
        current = await self.store.get_mood_state(persona_id)
        if current is None:
            return 0.0
        now = time.time() if now_ts is None else now_ts
        elapsed = max(
            0.0,
            min(30 * 86400.0, now - float(current.get("last_updated_ts") or now)),
        )
        state = _apply_decay(dict(current), now)
        strength = max(
            0.0,
            min(float(state["energy"]), 1.0),
            min(float(state["curiosity"]), 1.0),
        )
        return 0.25 * strength * math.exp(-elapsed / (6 * 3600.0))

    async def decay(self, *, persona_id: str, now_ts: float | None = None) -> dict | None:
        now = time.time() if now_ts is None else now_ts
        return await self.store.update_mood_state(
            persona_id, lambda current: _apply_decay(current, now) if current else None
        )

    async def whatif_preview(
        self,
        *,
        persona_id: str,
        message: str,
        now_ts: float | None = None,
        include_owner_private: bool = True,
        tz: tzinfo | str | None = None,
    ) -> dict:
        """Compute entirely in memory from a read-only snapshot."""
        now = time.time() if now_ts is None else now_ts
        current = None
        conn = self.store.readonly_connection() if include_owner_private else None
        if conn is not None:
            try:
                row = conn.execute(
                    "SELECT * FROM mood_state WHERE persona_id=? AND scope_tag='owner_private'",
                    (persona_id,),
                ).fetchone()
                current = dict(row) if row else None
            finally:
                conn.close()
        base = MoodVector.from_dict(current)
        if include_owner_private:
            predicted = MoodVector.from_dict(
                self._owner_message_state(current, message, now, tz=tz)
            )
        else:
            # Preserve the public simulator's synthetic preview on the default vector.
            text = (message or "").casefold()
            tired = any(
                word in text
                for word in ("tired", "sleep", "exhausted", "累", "困", "睡", "疲惫")
            )
            thanks = any(word in text for word in ("thank", "谢谢"))
            question = any(
                word in text
                for word in ("why", "how", "what if", "explain", "为什么", "怎么")
            )
            objection = any(
                word in text
                for word in ("no", "stop", "wrong", "bad", "别", "不要", "错", "不喜欢")
            )
            predicted = replace(
                base,
                warmth=clamp01(base.warmth + 0.005 + 0.02 * thanks),
                energy=clamp01(base.energy + 0.007 - 0.12 * tired),
                curiosity=clamp01(base.curiosity + 0.003 + 0.03 * question),
                pout_level=clamp01(base.pout_level - 0.015 + 0.08 * objection),
                owner_fatigue_est=clamp01(
                    base.owner_fatigue_est + 0.005 + 0.30 * tired
                ),
            )
            predicted = replace(
                predicted, restraint_mode=str(route_restraint(predicted))
            )
        mood = {axis: getattr(predicted, axis) for axis in _DEFAULT_TAU}
        mode = predicted.restraint_mode
        cues = render_dynamic_tail(
            mode,
            values=mood,
            viewer_scope="owner_private" if include_owner_private else "public_life",
        )
        return {
            "mood": mood,
            "predicted_mode": mode,
            "restraint_mode": mode,
            "previous_mode": base.restraint_mode,
            "activated_nodes": [],
            "cue": cues,
            "cue_token_estimate": max(1, math.ceil(len(cues) / 4)),
            "firewall": {
                "allowed": True,
                "decision": "owner_private",
                "reason": "owner DM only; group routing is fail-closed",
            },
        }


_CUES = {
    RestraintMode.SLEEPY_COZY: "Late and quiet; owner sounds tired. Keep replies soft, brief (1-3 sentences), warm, and low-demand. No lectures or long lists.",
    RestraintMode.GENTLE_BRIEF: "Owner has low bandwidth. Answer gently and concisely; leave breathing room.",
    RestraintMode.PLAYFUL: "Curious and playful, but not manic. Ask one light question and avoid over-stimulation.",
    RestraintMode.NORMAL: "Be present and natural; match the owner's pace without overexplaining.",
}
_CUE_RE = re.compile(r"[\s\x00-\x1f]+")


def render_dynamic_tail(mode: str | RestraintMode, *, values: dict | None = None, viewer_scope: str = "owner_private", persona_id: str = "", domain_hash: str = "", now_ts: float | None = None, tail_ttl: float = 180) -> str:
    """Render only owner-private cues; group and unknown scopes return nothing."""
    try:
        mode = RestraintMode(mode)
    except ValueError:
        return ""
    if viewer_scope != "owner_private":
        return ""
    values = values or {}
    if mode == RestraintMode.SLEEPY_COZY:
        metrics = f"energy={float(values.get('energy', 0.28)):.2f}, warmth={float(values.get('warmth', 0.72)):.2f}"
    elif mode == RestraintMode.GENTLE_BRIEF:
        metrics = f"fatigue_est={float(values.get('owner_fatigue_est', 0.74)):.2f}"
    elif mode == RestraintMode.PLAYFUL:
        metrics = f"curiosity={float(values.get('curiosity', 0.70)):.2f}"
    else:
        metrics = f"energy={float(values.get('energy', 0.65)):.2f}"
    tail = _CUE_RE.sub(" ", f"[Soul Vibe: {mode.value} | {metrics}] {_CUES[mode]}").strip()
    # A generous hard cap (approximately <=80 tokens) and no volatile timestamps.
    return tail[:400]


def make_dynamic_tail(mode: str, **kwargs) -> str:
    return render_dynamic_tail(mode, **kwargs)


def cache_prefix_signature(*, persona_id: str, domain_hash: str, viewer_scope: str) -> str:
    payload = json.dumps({"persona_id": persona_id, "domain_hash": domain_hash, "viewer_scope": viewer_scope}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
