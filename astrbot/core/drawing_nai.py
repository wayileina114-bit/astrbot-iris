"""NovelAI V4/V5 model detection, tag translation, sizing, and prompt assembly."""

import re
import unicodedata

from astrbot.core.drawing_characters import (
    align_nai_character_tags,
    character_gender,
    match_character_hints,
)

_NAI_MODEL_RE = re.compile(r"(?:^|[\s/_.-])(?:nai|novelai)(?:$|[\s/_.-])", re.I)
_QUOTED_TEXT = re.compile(
    r'"(?:\\.|[^"\\])*"'
    r"|'(?:\\.|[^'\\])*'"
    r"|“[^”]*”"
    r"|‘[^’]*’"
    r"|「[^」]*」"
    r"|『[^』]*』"
    r"|《[^》]*》"
)
_CJK_RE = re.compile(
    r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]"
)
_TAG_WRAPPERS = re.compile(r"[+-]?\d+(?:\.\d+)?::|::|[{}[\]]")
_WEIGHTED_TAGS = re.compile(r"(?P<weight>[+-]?\d+(?:\.\d+)?)::(?P<tags>.*?)::")
_ARTIST_TAG_RE = re.compile(r"(?i)^artist\s*:\s*(.+)$")
_TEXT_REQUEST = re.compile(
    r"(?i)\b(?:text|sign|signboard|poster|logo|banner|speech bubble|dialogue|"
    r"subtitle|subtitles|lettering|caption|title|written|words|typography|calligraphy|"
    r"comic|manga page|cover|book cover|magazine cover|card|nameplate|placard)\b"
    r"|文字|字样|写着|标语|看板|招牌|海报|字幕|标题|对话气泡|对白|台词|漫画|封面|书名|牌子"
)
_STAGING_CUE = re.compile(
    r"(?i)\b(?:standing|sitting|seated|lying|walking|running|jumping|dancing|"
    r"hugging|embrace|embracing|holding hands|kissing|fighting|battling|talking|"
    r"chatting|looking at|facing|back-to-back|side by side|next to|beside|behind|"
    r"in front of|foreground|background|left|right|together|portrait|upper body|"
    r"lower body|full body|cowboy shot|close-up|dutch angle|from above|from below|"
    r"from behind|looking back|indoors|outdoors|beach|forest|street|room|classroom|"
    r"cafe|sunset|night|rain|snow|park|garden|balcony|bedroom|kitchen|library)\b"
)

_COUNT_TAG_RE = re.compile(
    r"(?i)^(?P<tag>solo|[1-5]girls?|6\+girls|multiple girls|"
    r"[1-5]boys?|6\+boys|multiple boys|[1-5]others?|6\+others|multiple others)$"
)

_DIMENSIONS: dict[str, str] = {
    "1:1": "1024x1024",
    "square": "1024x1024",
    "方图": "1024x1024",
    "正方形": "1024x1024",
    "正方": "1024x1024",
    "2:3": "832x1216",
    "portrait": "832x1216",
    "vertical": "832x1216",
    "竖图": "832x1216",
    "竖屏": "832x1216",
    "纵向": "832x1216",
    "3:2": "1216x832",
    "landscape": "1216x832",
    "horizontal": "1216x832",
    "横图": "1216x832",
    "横屏": "1216x832",
    "横向": "1216x832",
    "3:4": "896x1152",
    "4:5": "896x1152",
    "4:3": "1152x896",
    "5:4": "1152x896",
    "9:16": "768x1344",
    "16:9": "1344x768",
    "9:21": "640x1536",
    "21:9": "1536x640",
}

_ZH_VOCABULARY: dict[str, str] = {
    "银发蓝眼": "silver hair, blue eyes",
    "白发红瞳": "white hair, red eyes",
    "白发蓝瞳": "white hair, blue eyes",
    "黑发红瞳": "black hair, red eyes",
    "黑发蓝瞳": "black hair, blue eyes",
    "金发碧眼": "blonde hair, green eyes",
    "金发蓝眼": "blonde hair, blue eyes",
    "粉发蓝瞳": "pink hair, blue eyes",
    "银发": "silver hair",
    "白发": "white hair",
    "黑发": "black hair",
    "金发": "blonde hair",
    "红发": "red hair",
    "蓝发": "blue hair",
    "紫发": "purple hair",
    "粉发": "pink hair",
    "棕发": "brown hair",
    "绿发": "green hair",
    "长发": "long hair",
    "短发": "short hair",
    "中长发": "medium hair",
    "双马尾": "twintails",
    "高马尾": "high ponytail",
    "马尾": "ponytail",
    "麻花辫": "braid",
    "丸子头": "hair bun",
    "双丸子头": "double bun",
    "齐刘海": "blunt bangs",
    "斜刘海": "swept bangs",
    "呆毛": "ahoge",
    "蓝眼": "blue eyes",
    "蓝瞳": "blue eyes",
    "红眼": "red eyes",
    "红瞳": "red eyes",
    "金瞳": "golden eyes",
    "黄瞳": "yellow eyes",
    "绿瞳": "green eyes",
    "紫瞳": "purple eyes",
    "粉瞳": "pink eyes",
    "异色瞳": "heterochromia",
    "猫耳": "cat ears",
    "猫尾": "cat tail",
    "猫娘": "cat girl",
    "兽耳": "animal ears",
    "狐耳": "fox ears",
    "兔耳": "rabbit ears",
    "精灵耳": "pointy ears",
    "翅膀": "wings",
    "天使翅膀": "angel wings",
    "恶魔翅膀": "demon wings",
    "光环": "halo",
    "女孩": "1girl",
    "少女": "1girl",
    "女生": "1girl",
    "男孩": "1boy",
    "少年": "1boy",
    "男生": "1boy",
    "双人": "2people",
    "单人": "solo",
    "微笑": "smile",
    "大笑": "laughing",
    "害羞": "blush",
    "脸红": "blush",
    "哭泣": "crying",
    "流泪": "tears",
    "眨眼": "wink",
    "闭眼": "closed eyes",
    "看着镜头": "looking at viewer",
    "看镜头": "looking at viewer",
    "回头": "looking back",
    "侧脸": "profile",
    "半裸": "partially nude",
    "全裸": "nude",
    "泳装": "swimsuit",
    "比基尼": "bikini",
    "死库水": "school swimsuit",
    "女仆装": "maid",
    "水手服": "sailor dress",
    "校服": "school uniform",
    "制服": "uniform",
    "JK制服": "serafuku",
    "婚纱": "wedding dress",
    "礼服": "evening gown",
    "连衣裙": "dress",
    "白裙": "white dress",
    "黑裙": "black dress",
    "短裙": "miniskirt",
    "百褶裙": "pleated skirt",
    "和服": "kimono",
    "浴衣": "yukata",
    "汉服": "hanfu",
    "旗袍": "china dress",
    "洛丽塔": "lolita fashion",
    "卫衣": "hoodie",
    "毛衣": "sweater",
    "衬衫": "shirt",
    "白衬衫": "white shirt",
    "外套": "jacket",
    "风衣": "trench coat",
    "睡衣": "pajamas",
    "运动服": "sportswear",
    "黑丝": "black pantyhose",
    "白丝": "white thighhighs",
    "过膝袜": "thighhighs",
    "丝袜": "pantyhose",
    "眼镜": "glasses",
    "耳机": "headphones",
    "帽子": "hat",
    "贝雷帽": "beret",
    "蝴蝶结": "ribbon",
    "发卡": "hairclip",
    "项链": "necklace",
    "耳环": "earrings",
    "海边": "beach",
    "沙滩": "beach",
    "大海": "ocean",
    "夕阳": "sunset",
    "日落": "sunset",
    "日出": "sunrise",
    "夜晚": "night",
    "星空": "starry sky",
    "月亮": "moon",
    "蓝天": "blue sky",
    "白云": "clouds",
    "樱花": "cherry blossoms",
    "花海": "flower field",
    "森林": "forest",
    "雪景": "snow",
    "下雪": "snowing",
    "雨天": "rain",
    "下雨": "raining",
    "教室": "classroom",
    "图书馆": "library",
    "咖啡厅": "cafe",
    "咖啡馆": "cafe",
    "卧室": "bedroom",
    "房间": "indoors",
    "阳台": "balcony",
    "街道": "street",
    "城市": "city",
    "夜景": "night sky, city lights",
    "公园": "park",
    "花园": "garden",
    "温泉": "onsen",
    "窗边": "by window",
    "逆光": "backlighting",
    "阳光": "sunlight",
    "光影": "dramatic lighting",
    "柔光": "soft lighting",
    "景深": "depth of field",
    "全身": "full body",
    "半身": "upper body",
    "特写": "close-up",
    "自拍": "selfie",
    "仰视": "from below",
    "俯视": "from above",
    "背影": "from behind",
    "坐着": "sitting",
    "站着": "standing",
    "躺着": "lying",
    "趴着": "on stomach",
    "奔跑": "running",
    "走路": "walking",
    "牵手": "holding hands",
    "拥抱": "hug",
    "比心": "heart hands",
    "剪刀手": "v",
    "厚涂": "impasto",
    "水彩": "watercolor",
    "油画": "oil painting",
    "赛璐璐": "cel shading",
    "像素风": "pixel art",
    "水墨": "ink wash painting",
    "Q版": "chibi",
    "线稿": "lineart",
    "黑白": "monochrome",
    "高质量": "best quality",
    "杰作": "masterpiece",
}

_ZH_VOCAB_SORTED = sorted(_ZH_VOCABULARY.keys(), key=len, reverse=True)

_READY_STOP_WORDS = frozenset(
    {
        "a",
        "an",
        "the",
        "in",
        "on",
        "at",
        "of",
        "with",
        "and",
        "or",
        "to",
        "from",
        "by",
        "for",
        "into",
        "onto",
        "over",
        "under",
        "frame",
    }
)


def _strip_wrappers(text: str) -> str:
    return " ".join(_TAG_WRAPPERS.sub("", text).replace("_", " ").split())


def _norm_tag(text: str) -> str:
    return _strip_wrappers(unicodedata.normalize("NFKC", text)).casefold()


def nai_artist_tags(prompt: str) -> set[str]:
    """Extract positive artist: tags from a NAI prompt."""
    if not isinstance(prompt, str) or not prompt.strip():
        return set()
    cleaned = _WEIGHTED_TAGS.sub(
        lambda m: "" if float(m["weight"]) < 0 else m["tags"], prompt
    )
    cleaned = _QUOTED_TEXT.sub("", cleaned)
    artists: set[str] = set()
    for segment in re.split(r"[,，\n|]", cleaned):
        plain = _strip_wrappers(segment).strip()
        match = _ARTIST_TAG_RE.match(plain)
        if match and match.group(1).strip():
            artists.add(match.group(1).strip().casefold())
    return artists


def has_nai_artist_tag(prompt: str) -> bool:
    """Return whether a prompt already specifies a positive artist: tag."""
    return bool(nai_artist_tags(prompt))


def is_ready_nai_tag_prompt(prompt):
    """Return whether prompt already looks like a clean English Danbooru tag list."""
    if not isinstance(prompt, str) or not prompt.strip():
        return False
    if has_unpreserved_cjk(prompt, prompt):
        return False
    unquoted = _QUOTED_TEXT.sub("", prompt[: _first_pipe(prompt)])
    tags = [part.strip() for part in re.split(r"[,，\n]", unquoted) if part.strip()]
    if len(tags) < 2:
        return False
    word_counts = []
    for tag in tags:
        cleaned = _strip_wrappers(tag)
        if not cleaned:
            continue
        if any(punct in cleaned for punct in ".!?。！？;；"):
            return False
        word_counts.append(len(cleaned.split()))
    if not word_counts:
        return False
    return max(word_counts) <= 6 and sum(word_counts) <= 3.5 * len(tags)


def _quoted_values(text: str) -> set[str]:
    values: set[str] = set()
    if not isinstance(text, str):
        return values
    for match in _QUOTED_TEXT.finditer(text):
        raw = match.group(0)
        inner = raw[1:-1].strip()
        if inner:
            values.add(inner)
            values.add(raw)
    return values


def has_unpreserved_cjk(prompt, original):
    """Return True if prompt contains CJK text not quoted verbatim in original."""
    if not isinstance(prompt, str) or not prompt:
        return False
    preserved = _quoted_values(original) if isinstance(original, str) else set()
    if preserved:

        def _strip_preserved(match):
            raw = match.group(0)
            inner = raw[1:-1].strip()
            if raw in preserved or inner in preserved:
                return ""
            return raw

        checked = _QUOTED_TEXT.sub(_strip_preserved, prompt)
    else:
        checked = prompt
    return bool(_CJK_RE.search(checked))


def is_nai_model(model):
    """Return whether a model identifier targets NovelAI image generation."""
    if not isinstance(model, str):
        return False
    text = unicodedata.normalize("NFKC", model).strip()
    return bool(text and _NAI_MODEL_RE.search(text))


def nai_dimensions(ratio):
    """Resolve a requested aspect ratio string to a native NovelAI WxH size."""
    if not isinstance(ratio, str):
        return None
    normalized = (
        unicodedata.normalize("NFKC", ratio)
        .strip()
        .casefold()
        .replace("：", ":")
        .replace("×", ":")
        .replace("x", ":")
        .replace("/", ":")
    )
    normalized = re.sub(r"\s+", "", normalized)
    return _DIMENSIONS.get(normalized)


def translate_nai_tags(prompt):
    """Apply local Chinese Danbooru tag vocabulary while preserving quotes and weights."""
    if not isinstance(prompt, str) or not prompt:
        return prompt
    if not _CJK_RE.search(prompt):
        return prompt

    def translate_segment(segment: str) -> str:
        # Translate exact comma/delimiter-separated tags and known standalone terms.
        parts = re.split(r"([,，、；\n|])", segment)
        rebuilt: list[str] = []
        for part in parts:
            if part in {",", "，", "、", "；"}:
                rebuilt.append(", ")
                continue
            if part in {"\n", "|"}:
                rebuilt.append(part)
                continue
            if not part or not _CJK_RE.search(part):
                rebuilt.append(part)
                continue

            def translate_phrase(match):
                text = match.group(0)
                if text in _ZH_VOCABULARY:
                    return _ZH_VOCABULARY[text]
                cursor = 0
                pieces: list[str] = []
                translated_any = False
                while cursor < len(text):
                    hit = None
                    for term in _ZH_VOCAB_SORTED:
                        if text.startswith(term, cursor):
                            hit = term
                            break
                    if hit is not None:
                        pieces.append(_ZH_VOCABULARY[hit])
                        cursor += len(hit)
                        translated_any = True
                    else:
                        # Leave untranslated prose untouched so caller knows CJK remains.
                        pieces.append(text[cursor])
                        cursor += 1
                if not translated_any:
                    return text
                # Only emit comma-separated translation when the whole CJK chunk translated.
                if all(not _CJK_RE.search(p) for p in pieces):
                    return ", ".join(pieces)
                return text

            rebuilt.append(
                re.sub(
                    r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+",
                    translate_phrase,
                    part,
                )
            )
        joined = "".join(rebuilt)
        joined = re.sub(r"\s*,\s*", ", ", joined)
        return joined

    token_pattern = re.compile(
        f"(?P<quoted>{_QUOTED_TEXT.pattern})|([^\"'“‘「『《]+|[\"'“‘「『《])"
    )
    out: list[str] = []
    for token in token_pattern.finditer(prompt):
        if token.group("quoted") is not None:
            out.append(token.group(0))
        else:
            out.append(translate_segment(token.group(0)))
    return "".join(out).strip()


def nai_headcount(characters):
    """Derive NAI subject counts without assigning a gender to ambiguous tags."""
    genders = [character_gender(tag) for tag in characters]
    counts = []
    for gender, noun in (("female", "girl"), ("male", "boy")):
        count = genders.count(gender)
        if count:
            counts.append(f"{count}{noun}" + ("s" if count > 1 else ""))
            if count > 1:
                counts.append(f"multiple {noun}s")
    return counts


def is_sparse_nai_character_prompt(prompt, characters):
    """Return True when a multi-character prompt has little beyond character names."""
    if not isinstance(prompt, str) or not characters:
        return False
    base = _QUOTED_TEXT.sub("", prompt[: _first_pipe(prompt)])
    if _STAGING_CUE.search(base):
        return False
    char_keys = {_norm_tag(c) for c in characters}
    extra_tags = []
    for segment in re.split(r"[,，\n]", base):
        key = _norm_tag(segment)
        if not key:
            continue
        if key in char_keys:
            continue
        if _COUNT_TAG_RE.match(key):
            continue
        if _ARTIST_TAG_RE.match(key):
            continue
        if key in {
            "masterpiece",
            "best quality",
            "very aesthetic",
            "absurdres",
            "highres",
        } or re.fullmatch(r"year \d{4}", key):
            continue
        extra_tags.append(key)
    return len(extra_tags) <= 1


def _first_pipe(prompt):
    if not isinstance(prompt, str):
        return 0
    spans = [(m.start(), m.end()) for m in _QUOTED_TEXT.finditer(prompt)]
    for idx, ch in enumerate(prompt):
        if ch == "|" and not any(s <= idx < e for s, e in spans):
            return idx
    return len(prompt)


def _remove_count_tags(prompt, fields):
    if not fields:
        return prompt
    result = prompt
    for start, end, _tag in sorted(fields, key=lambda item: item[0], reverse=True):
        # Remove the whole wrapper when the count is its only tag.
        left = start
        right = end
        while left > 0 and result[left - 1] in " \t":
            left -= 1
        while right < len(result) and result[right] in " \t":
            right += 1
        if left > 0 and right < len(result) and (
            (result[left - 1] == "{" and result[right] == "}")
            or (result[left - 1] == "[" and result[right] == "]")
        ):
            left -= 1
            right += 1
        elif right + 1 < len(result) and result[right : right + 2] == "::":
            prefix_match = re.search(r"[+-]?\d+(?:\.\d+)?::\s*$", result[:left])
            if prefix_match:
                left = prefix_match.start()
                right += 2
        result = result[:left] + result[right:]
    result = re.sub(r"\s*,\s*(?:,\s*)+", ", ", result)
    result = re.sub(r"^\s*,\s*", "", result)
    result = re.sub(r"\s*,\s*(?=$|\|)", "", result)
    return result


def _positive_count_tags(prompt):
    if not isinstance(prompt, str) or not prompt:
        return []
    base_end = _first_pipe(prompt)
    base = prompt[:base_end]
    neg_spans = [
        (m.start(), m.end())
        for m in _WEIGHTED_TAGS.finditer(base)
        if float(m["weight"]) < 0
    ]
    quote_spans = [(m.start(), m.end()) for m in _QUOTED_TEXT.finditer(base)]
    results = []
    cursor = 0
    for piece in re.split(r"([,，\n])", base):
        end = cursor + len(piece)
        if piece not in {",", "，", "\n"} and piece.strip():
            if not any(s <= cursor < e for s, e in neg_spans + quote_spans):
                plain = _norm_tag(piece)
                if _COUNT_TAG_RE.match(plain):
                    inner_start = cursor + len(piece) - len(piece.lstrip())
                    inner_end = end - (len(piece) - len(piece.rstrip()))
                    results.append((inner_start, inner_end, plain))
        cursor = end
    return results


def align_nai_subjects(
    prompt, characters, *, add_framing=True, sparse_original=False, original_counts=None
):
    """Keep required canonical tags and align positive subject counts."""
    if not isinstance(prompt, str):
        return prompt
    if not characters:
        return prompt
    prompt = align_nai_character_tags(prompt)
    expected_counts = nai_headcount(characters)
    singular = {"solo", "1girl", "1boy", "1other"}
    count_source = prompt if original_counts is None else original_counts
    provided = list(
        dict.fromkeys(tag for _, _, tag in _positive_count_tags(count_source))
    )
    explicit_counts = [tag for tag in provided if tag not in singular]
    if len(characters) > 1 and "1girl" in provided and "1boy" in provided:
        explicit_counts.extend(("1girl", "1boy"))
    retained = explicit_counts or expected_counts
    retained_set = set(retained)
    conflicting = []
    found = set()
    for start, end, tag in _positive_count_tags(prompt):
        if tag in retained_set and not (len(characters) > 1 and tag == "solo"):
            found.add(tag)
        elif len(characters) > 1 or (retained_set and tag not in retained_set):
            conflicting.append((start, end, tag))
    existing_tags = {
        _norm_tag(segment)
        for segment in re.split(r"[,，\n|]", _QUOTED_TEXT.sub("", prompt))
        if segment.strip()
    }
    missing = [tag for tag in characters if _norm_tag(tag) not in existing_tags]
    sparse = (
        bool(add_framing)
        and len(characters) > 1
        and (sparse_original or is_sparse_nai_character_prompt(prompt, characters))
        and not _STAGING_CUE.search(_QUOTED_TEXT.sub("", prompt))
    )
    prompt = _remove_count_tags(prompt, conflicting)
    separator = _first_pipe(prompt)
    base = prompt[:separator].rstrip()
    suffix = prompt[len(base) :] if separator < len(prompt) else ""
    if sparse and not suffix:
        missing.extend(("standing together", "side by side", "both fully visible"))
    counts = [tag for tag in retained if tag not in found]
    return ", ".join(filter(None, (*counts, base.lstrip(), *missing))) + suffix


def nai_prompt(
    prompt,
    *,
    artist="",
    quality_tags="",
    translate=False,
    anti_watermark=False,
    original=None,
    align_characters=False,
    expected_characters=None,
    add_framing=True,
):
    """Apply the selected catalog recipe and only missing quality tags.

    Args:
        prompt: Original or successfully optimized content.
        artist: Exact catalog prompt, including its original tag weights.
        quality_tags: Comma-separated configured default quality tags.
        translate: Apply local Chinese vocabulary to the original content.
        anti_watermark: Append negative-weight watermark tags in the positive prompt.
        original: Unoptimized user input used to detect requested lettering.
        align_characters: Normalize exact character matches in a NAI tag prompt.
        expected_characters: Known original subjects, or None to resolve from the prompt.
        add_framing: Supply neutral staging when a multi-subject prompt has no scene.

    Returns:
        Final NAI prompt retaining the catalog recipe and existing tags.
    """
    if translate:
        prompt = translate_nai_tags(prompt)
    original_content = prompt
    if align_characters:
        characters = expected_characters
        if characters is None:
            characters = match_character_hints(prompt, max_hits=None)
        prompt = align_nai_subjects(prompt, characters, add_framing=add_framing)
    separator = _first_pipe(prompt)
    remainder = prompt[separator:]
    base = prompt[:separator]
    gap = base[len(base.rstrip()) :] if remainder else ""
    prompt = base.rstrip() if remainder else base
    if artist:
        prompt = ", ".join(filter(None, (artist, prompt)))

    def tag_key(text):
        plain = " ".join(
            _TAG_WRAPPERS.sub("", text).replace("_", " ").casefold().split()
        )
        return "year" if re.fullmatch(r"year \d{4}", plain) else plain

    seen = {tag_key(text) for text in re.split(r"[,，\n]", prompt)}
    additions = []
    for text in quality_tags.split(","):
        key = tag_key(text)
        if key and key not in seen:
            additions.append(text.strip())
            seen.add(key)
    if anti_watermark and not any(
        float(match["weight"]) < 0
        and re.search(r"\bwatermarks?\b", match["tags"].replace("_", " "), re.I)
        for match in _WEIGHTED_TAGS.finditer(prompt)
    ):
        source = original_content if original is None else original
        suppress = "watermark, signature, artist name, username"
        if not (
            _QUOTED_TEXT.search(source)
            or _TEXT_REQUEST.search(source.replace("_", " "))
        ):
            suppress += ", text"
        additions.append(f"-1.5::{suppress}::")
    return ", ".join(filter(None, (prompt, *additions))) + gap + remainder
