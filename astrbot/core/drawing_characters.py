"""Exact Danbooru character alias matching and NAI tag alignment."""

import gzip
import json
import re
import threading
import unicodedata
from pathlib import Path

_QUOTED_TEXT = re.compile(
    r'"(?:\\.|[^"\\])*"'
    r"|'(?:\\.|[^'\\])*'"
    r"|“[^”]*”"
    r"|‘[^’]*’"
    r"|「[^」]*」"
    r"|『[^』]*』"
    r"|《[^》]*》"
)

_RESOURCE_PATH = Path(__file__).parent / "resources/drawing_characters.json.gz"
_INDEX_LOCK = threading.Lock()
_INDEX_CACHE: tuple[tuple[str, int, int, int] | None, dict] | None = None

# Fallback character entries used when the bundled gzipped character table is absent.
_BUILTIN_CHARACTERS: tuple[tuple[str, str | None, tuple[str, ...]], ...] = (
    ("furina (genshin impact)", "female", ("芙宁娜", "芙芙", "水神芙宁娜", "furina")),
    ("hu tao (genshin impact)", "female", ("胡桃", "hu tao")),
    ("raiden shogun", "female", ("雷电将军", "影", "巴尔泽布", "raiden shogun")),
    ("nahida (genshin impact)", "female", ("纳西妲", "小吉祥草王", "nahida")),
    ("ganyu (genshin impact)", "female", ("甘雨", "ganyu")),
    ("keqing (genshin impact)", "female", ("刻晴", "keqing")),
    ("kamisato ayaka", "female", ("神里绫华", "绫华", "kamisato ayaka")),
    ("yelan (genshin impact)", "female", ("夜兰", "yelan")),
    ("navia (genshin impact)", "female", ("娜维娅", "navia")),
    ("arlecchino (genshin impact)", "female", ("阿蕾奇诺", "仆人", "arlecchino")),
    ("zhongli (genshin impact)", "male", ("钟离", "zhongli")),
    ("neuvillette (genshin impact)", "male", ("那维莱特", "neuvillette")),
    ("kaedehara kazuha", "male", ("枫原万叶", "万叶", "kaedehara kazuha")),
    ("xiao (genshin impact)", "male", ("魈",)),
    ("wanderer (genshin impact)", "male", ("流浪者", "散兵")),
    ("firefly (honkai: star rail)", "female", ("流萤", "萨姆流萤", "firefly")),
    ("kafka (honkai: star rail)", "female", ("卡芙卡", "kafka")),
    ("silver wolf (honkai: star rail)", "female", ("银狼", "silver wolf")),
    ("acheron (honkai: star rail)", "female", ("黄泉", "acheron")),
    ("robin (honkai: star rail)", "female", ("知更鸟",)),
    ("sparkle (honkai: star rail)", "female", ("花火",)),
    ("march 7th (honkai: star rail)", "female", ("三月七", "march 7th")),
    ("castorice (honkai: star rail)", "female", ("遐蝶", "castorice")),
    ("the herta (honkai: star rail)", "female", ("大黑塔", "the herta")),
    ("herta (honkai: star rail)", "female", ("黑塔", "herta")),
    ("dan heng (honkai: star rail)", "male", ("丹恒", "dan heng")),
    ("sunday (honkai: star rail)", "male", ("星期日",)),
    ("aventurine (honkai: star rail)", "male", ("砂金", "aventurine")),
    ("shorekeeper (wuthering waves)", "female", ("守岸人", "shorekeeper")),
    ("camellya (wuthering waves)", "female", ("椿", "camellya")),
    ("changli (wuthering waves)", "female", ("长离", "changli")),
    ("jinhsi (wuthering waves)", "female", ("今汐", "jinhsi")),
    ("carlotta (wuthering waves)", "female", ("珂莱塔", "carlotta")),
    ("phoebe (wuthering waves)", "female", ("菲比", "phoebe")),
    ("cantarella (wuthering waves)", "female", ("坎特蕾拉", "cantarella")),
    ("zani (wuthering waves)", "female", ("赞妮", "zani")),
    ("cartethyia (wuthering waves)", "female", ("卡提希娅", "cartethyia")),
    ("yinlin (wuthering waves)", "female", ("吟霖", "yinlin")),
    ("encore (wuthering waves)", "female", ("安可",)),
    ("rover (wuthering waves)", None, ("漂泊者", "rover (wuthering waves)")),
    ("female rover (wuthering waves)", "female", ("女漂泊者", "女漂", "female rover")),
    ("male rover (wuthering waves)", "male", ("男漂泊者", "男漂", "male rover")),
    ("hatsune miku", "female", ("初音未来", "初音", "hatsune miku")),
    ("frieren", "female", ("芙莉莲", "frieren")),
    ("fern (sousou no frieren)", "female", ("菲伦",)),
    ("rem (re:zero)", "female", ("雷姆", "蕾姆")),
    ("emilia (re:zero)", "female", ("爱蜜莉雅", "艾米莉亚")),
    ("hakurei reimu", "female", ("博丽灵梦", "灵梦", "hakurei reimu")),
    ("kirisame marisa", "female", ("雾雨魔理沙", "魔理沙", "kirisame marisa")),
    ("amiya (arknights)", "female", ("阿米娅", "amiya")),
    ("skadi (arknights)", "female", ("斯卡蒂", "skadi")),
    ("surtr (arknights)", "female", ("史尔特尔", "42姐", "surtr")),
    ("hoshino (blue archive)", "female", ("小鸟游星野", "星野")),
    ("shiroko (blue archive)", "female", ("砂狼白子", "白子", "shiroko")),
    ("aris (blue archive)", "female", ("天童爱丽丝", "爱丽丝", "tendou aris")),
    ("asuna (blue archive)", "female", ("一之濑明日奈", "明日奈")),
    ("saber (fate)", "female", ("阿尔托莉雅", "呆毛王", "artoria pendragon")),
)

_TAG_WRAPPERS = re.compile(r"[+-]?\d+(?:\.\d+)?::|::|[{}[\]]")


def _normalize(text: str) -> str:
    return " ".join(
        unicodedata.normalize("NFKC", text).casefold().replace("_", " ").split()
    )


def _is_ascii_word_char(char: str) -> bool:
    return char.isascii() and (char.isalnum() or char == "_")


def _clean_gender(value) -> str | None:
    if not isinstance(value, str):
        return None
    token = value.strip().casefold()
    if token in {"female", "f", "girl", "woman"}:
        return "female"
    if token in {"male", "m", "boy", "man"}:
        return "male"
    return None


def _register_entry(
    canonical_map: dict[str, str],
    genders: dict[str, str | None],
    aliases: dict[str, str],
    tag: str,
    gender: str | None,
    raw_aliases,
):
    cleaned_tag = tag.strip()
    if not cleaned_tag:
        return
    norm_tag = _normalize(cleaned_tag)
    if not norm_tag:
        return
    canonical_map[norm_tag] = cleaned_tag
    if norm_tag not in genders or gender is not None:
        genders[norm_tag] = gender
    aliases[norm_tag] = cleaned_tag
    if isinstance(raw_aliases, str):
        raw_aliases = [raw_aliases]
    if isinstance(raw_aliases, (list, tuple)):
        for alias in raw_aliases:
            if not isinstance(alias, str):
                continue
            norm_alias = _normalize(alias)
            if norm_alias and norm_alias not in aliases:
                aliases[norm_alias] = cleaned_tag


def _load_resource_entries(path: Path):
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        payload = json.load(handle)
    rows = []
    if isinstance(payload, dict):
        if isinstance(payload.get("characters"), list):
            rows = payload["characters"]
        elif isinstance(payload.get("entries"), list):
            rows = payload["entries"]
        elif isinstance(payload.get("items"), list):
            rows = payload["items"]
        else:
            for key, value in payload.items():
                if isinstance(value, dict):
                    row = dict(value)
                    row.setdefault("tag", key)
                    rows.append(row)
                elif isinstance(value, str):
                    rows.append({"tag": value, "aliases": [key]})
    elif isinstance(payload, list):
        rows = payload
    return rows


def _build_index() -> dict:
    canonical_map: dict[str, str] = {}
    genders: dict[str, str | None] = {}
    aliases: dict[str, str] = {}

    if _RESOURCE_PATH.is_file():
        try:
            for row in _load_resource_entries(_RESOURCE_PATH):
                if not isinstance(row, dict):
                    continue
                tag = (
                    row.get("tag")
                    or row.get("canonical")
                    or row.get("danbooru_tag")
                    or row.get("name")
                    or ""
                )
                if not isinstance(tag, str) or not tag.strip():
                    continue
                gender = _clean_gender(row.get("gender"))
                row_aliases = []
                for key in ("aliases", "alias", "names", "zh_names", "cn_names"):
                    val = row.get(key)
                    if isinstance(val, str):
                        row_aliases.append(val)
                    elif isinstance(val, list):
                        row_aliases.extend(val)
                _register_entry(canonical_map, genders, aliases, tag, gender, row_aliases)
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
            pass

    for tag, gender, raw_aliases in _BUILTIN_CHARACTERS:
        _register_entry(canonical_map, genders, aliases, tag, gender, raw_aliases)

    by_initial: dict[str, list[tuple[str, str, bool]]] = {}
    for alias_key, canonical in aliases.items():
        if not alias_key:
            continue
        ascii_only = alias_key.isascii()
        initial = alias_key[0]
        by_initial.setdefault(initial, []).append((alias_key, canonical, ascii_only))
    for items in by_initial.values():
        items.sort(key=lambda item: (-len(item[0]), item[0]))

    return {
        "canonical": canonical_map,
        "genders": genders,
        "aliases": aliases,
        "by_initial": by_initial,
    }


def _index():
    """Return cached character alias and gender lookup tables."""
    global _INDEX_CACHE
    with _INDEX_LOCK:
        sig = None
        if _RESOURCE_PATH.is_file():
            try:
                stat = _RESOURCE_PATH.stat()
                sig = (str(_RESOURCE_PATH), stat.st_ino, stat.st_mtime_ns, stat.st_size)
            except OSError:
                sig = None
        if _INDEX_CACHE is not None and _INDEX_CACHE[0] == sig:
            return _INDEX_CACHE[1]
        data = _build_index()
        _INDEX_CACHE = (sig, data)
        return data


def _quoted_spans(prompt: str) -> list[tuple[int, int]]:
    return [(match.start(), match.end()) for match in _QUOTED_TEXT.finditer(prompt)]


def _in_spans(pos: int, spans: list[tuple[int, int]]) -> int | None:
    for start, end in spans:
        if start <= pos < end:
            return end
    return None


def _match_alias_at(prompt: str, position: int, alias: str, ascii_only: bool) -> int | None:
    if ascii_only and position > 0 and _is_ascii_word_char(prompt[position - 1]):
        return None
    idx = position
    alias_idx = 0
    length = len(prompt)
    alias_len = len(alias)
    while alias_idx < alias_len and idx < length:
        ch = unicodedata.normalize("NFKC", prompt[idx]).casefold()
        if alias[alias_idx] == " ":
            if ch not in {" ", "_", "\t"}:
                return None
            while idx < length and unicodedata.normalize("NFKC", prompt[idx]) in {
                " ",
                "_",
                "\t",
            }:
                idx += 1
            alias_idx += 1
            continue
        if not ch:
            idx += 1
            continue
        if ch == "_":
            ch = " "
        if not alias.startswith(ch, alias_idx):
            return None
        alias_idx += len(ch)
        idx += 1
    if alias_idx != alias_len:
        return None
    if ascii_only and idx < length and _is_ascii_word_char(prompt[idx]):
        return None
    return idx


def _scan_matches(prompt: str, data: dict) -> list[tuple[int, int, str]]:
    if not isinstance(prompt, str) or not prompt:
        return []
    by_initial = data["by_initial"]
    spans = _quoted_spans(prompt)
    matches: list[tuple[int, int, str]] = []
    position = 0
    length = len(prompt)
    while position < length:
        skip_to = _in_spans(position, spans)
        if skip_to is not None:
            position = skip_to
            continue
        initial = unicodedata.normalize("NFKC", prompt[position]).casefold()
        candidates = by_initial.get(initial[:1]) if initial else None
        matched = None
        if candidates:
            for alias, canonical, ascii_only in candidates:
                end = _match_alias_at(prompt, position, alias, ascii_only)
                if end is not None:
                    matched = (position, end, canonical)
                    break
        if matched is not None:
            matches.append(matched)
            position = matched[1]
        else:
            position += 1
    return matches


def match_character_hints(prompt: str, *, max_hits: int | None = 5) -> list[str]:
    """Resolve distinct canonical Danbooru character tags mentioned in a prompt."""
    if not isinstance(prompt, str) or not prompt.strip():
        return []
    data = _index()
    seen: set[str] = set()
    results: list[str] = []
    for _start, _end, canonical in _scan_matches(prompt, data):
        key = _normalize(canonical)
        if key in seen:
            continue
        seen.add(key)
        results.append(canonical)
        if max_hits is not None and len(results) >= max_hits:
            break
    return results


def align_nai_character_tags(prompt: str) -> str:
    """Replace matched character aliases outside quoted text with canonical NAI tags."""
    if not isinstance(prompt, str) or not prompt.strip():
        return prompt
    data = _index()
    token_pattern = re.compile(
        f"(?P<quoted>{_QUOTED_TEXT.pattern})|([^\"'“‘「『《]+|[\"'“‘「『《])"
    )
    out: list[str] = []
    for token in token_pattern.finditer(prompt):
        if token.group("quoted") is not None:
            out.append(token.group(0))
            continue
        segment = token.group(0)
        hits = _scan_matches(segment, data)
        if not hits:
            out.append(segment)
            continue
        pieces: list[str] = []
        cursor = 0
        for start, end, canonical in hits:
            pieces.append(segment[cursor:start])
            pieces.append(canonical)
            cursor = end
        pieces.append(segment[cursor:])
        out.append("".join(pieces))
    return "".join(out)


def character_gender(tag: str) -> str | None:
    """Return known gender ('female' or 'male') for a character tag, or None."""
    if not isinstance(tag, str) or not tag.strip():
        return None
    data = _index()
    cleaned = _TAG_WRAPPERS.sub("", tag)
    key = _normalize(cleaned)
    if key in data["genders"]:
        return data["genders"][key]
    canonical = data["aliases"].get(key)
    if canonical:
        return data["genders"].get(_normalize(canonical))
    return None
