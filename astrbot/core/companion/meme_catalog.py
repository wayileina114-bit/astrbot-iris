"""Read-only local meme catalog for the original host's delivery owner.

This module does not import the retired plugin, bootstrap its data, classify
images, register tools, send messages, or establish a second runtime. Prepared
bytes still need source/artifact lineage and authorization at outbound commit.
"""

import copy
import hashlib
import io
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, UnidentifiedImageError

from astrbot.core.companion.meme_markup import MemeMarkupParser
from astrbot.core.companion.settings import capability_enabled
from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path
from astrbot.core.utils.source_image import ImageInputError, inspect_image

_PACK_ID = re.compile(r"[a-z0-9._-]{2,64}\Z")
_EXACT_ID = re.compile(r"meme:[0-9a-f]{64}\Z")
_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp"})
_BUILTIN = "builtin-default"
_DEFAULT_CATEGORIES = {
    "angry": "当对话包含抱怨、批评或激烈反对时使用（如用户投诉/观点反驳）",
    "happy": "用于成功确认、积极反馈或庆祝场景（问题解决/获得成就）",
    "sad": "表达伤心, 歉意、遗憾或安慰场景（遇到挫折/传达坏消息）",
    "surprised": "响应超出预期的信息（重大发现/意外转折）注意：轻微惊讶慎用",
    "confused": "请求澄清或表达理解障碍时（概念模糊/逻辑矛盾）或对于用户的请求感到困惑",
    "color": "社交场景中的暧昧表达（调情）使用频率≤1次/对话",
    "cpu": "技术讨论中表示思维卡顿（复杂问题/需要加载时间）",
    "fool": "自嘲或缓和气氛的幽默场景（小失误/无伤大雅的玩笑）",
    "givemoney": "涉及报酬讨论时使用（服务付费/奖励机制）需配合明确金额",
    "like": "表达对事物或观点的喜爱（美食/艺术/优秀方案）",
    "see": "表示偷瞄或持续关注（监控进度/观察变化）常与时间词搭配",
    "shy": "涉及隐私话题或收到赞美时（个人故事/外貌评价）",
    "work": "工作流程相关场景（任务分配/进度汇报）",
    "reply": "等待用户反馈时（提问后/需要确认）最长间隔30分钟",
    "meow": "卖萌或萌系互动场景（宠物话题/安抚情绪）慎用于正式场合",
    "baka": "轻微责备或吐槽（低级错误/可爱型抱怨）禁用程度：友善级",
    "morning": "早安问候专用（UTC时间6:00-10:00）跨时区需换算",
    "night": "晚安问候专用（UTC时间21:00-2:00）跨时区需换算",
    "sleep": "表达困倦、休息或准备睡觉的场景",
}


@dataclass(frozen=True)
class PreparedMeme:
    """Validated original content; the identifier is opaque, never a file locator."""

    identifier: str
    pack_id: str
    category: str
    sha256: str
    media_type: str
    width: int
    height: int
    frames: int
    body: bytes = field(repr=False)


@dataclass(frozen=True)
class MemeCatalogEntry:
    """Unvalidated local candidate; no original bytes are retained in the catalog."""

    identifier: str
    pack_id: str
    category: str
    sha256: str
    _filename: str = field(repr=False)


@dataclass(frozen=True)
class MemeCatalogSnapshot:
    """A detached scoped view, retaining pack priority and category descriptions."""

    pack_ids: tuple[str, ...]
    categories: tuple[tuple[str, str], ...]
    entries: tuple[MemeCatalogEntry, ...]
    category_bindings: tuple[tuple[str, str], ...] = ()
    category_definitions: tuple[tuple[str, str, str], ...] = ()


@dataclass(frozen=True)
class MemeMarkerSelection:
    """Text and distinct recognized category requests, without send receipts."""

    text: str
    categories: tuple[str, ...]


class HostMemeCatalog:
    """Resolve only host-owned packs; all operations are local and read-only."""

    def __init__(self, context, *, root=None):
        """Bind the host context and trusted catalog root.

        Args:
            context: Original host context owning the live companion configuration.
            root: Trusted constructor-only override, never a model/tool argument.
        """
        self.context = context
        self.root = Path(
            root
            if root is not None
            else Path(get_astrbot_plugin_data_path()) / "meme_manager"
        ).resolve()
        self._closed = False

    def close(self):
        """Revoke this owner immediately when the host detaches it."""
        self._closed = True

    def _settings(self):
        """Read detached current settings without caching feature permission.

        Returns:
            The current meme configuration, including all original delivery settings.

        Raises:
            ValueError: This owner is closed, inactive or lacks valid configuration.
        """
        configuration = getattr(self.context, "companion_configuration", None)
        if self._closed or not isinstance(configuration, Mapping):
            raise ValueError("Meme catalog owner is unavailable")
        if not capability_enabled(configuration, "expression.meme", default=False):
            raise ValueError("Meme capability is inactive")
        expression = configuration.get("expression")
        settings = expression.get("meme") if isinstance(expression, Mapping) else None
        if not isinstance(settings, Mapping):
            raise ValueError("Meme capability configuration is unavailable")
        return copy.deepcopy(dict(settings))

    def _owned(self, path):
        """Check each existing path segment against the trusted catalog root.

        Args:
            path: Host-constructed catalog path, never a user-provided locator.

        Returns:
            Whether the path contains no links, junctions or escaped segments.
        """
        try:
            relative = path.relative_to(self.root)
            current = self.root
            for part in relative.parts:
                if part in {".", ".."}:
                    return False
                current = current / part
                if current.is_symlink() or (
                    hasattr(current, "is_junction") and current.is_junction()
                ):
                    return False
            return path.resolve() == path and path.is_relative_to(self.root)
        except (ValueError, OSError):
            return False

    def _read_json(self, path):
        """Read only owned JSON objects without creating or migrating data.

        Args:
            path: Host-constructed metadata path under the trusted root.

        Returns:
            Decoded JSON dictionary, or an empty dictionary when missing or invalid.
        """
        if not self._owned(path) or not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def snapshot(
        self,
        *,
        session_id=None,
        persona_id=None,
        include_candidates=True,
        installed_pack=None,
    ):
        """Read lightweight candidates from currently selected local packs.

        Args:
            session_id: Actual host session identity, not an override from tool input.
            persona_id: Actual host persona identity, not a tool-selected persona.
            include_candidates: Hash candidate image files when selecting; false
                reads only current pack and category binding metadata.
            installed_pack: Trusted Core-only management view of one actual owned
                installed directory; model arguments never reach this parameter.

        Returns:
            Immutable scoped catalog with chunked content hashes, no pixel decode
            and no retained image bytes. Candidates need prepare() before use.
            Unknown folders, nested assets and needs_review stay unavailable.

        Raises:
            ValueError: Current activation/configuration is missing or changes mid-read.
        """
        settings = self._settings()
        registry = self._read_json(self.root / "registry.json")
        selections = self._read_json(self.root / "selection_rules.json")
        installed = registry.get("installed_packs", [])
        enabled = {}
        if isinstance(installed, list):
            for row in installed:
                if isinstance(row, dict):
                    enabled.setdefault(
                        str(row.get("id") or "").strip(), bool(row.get("enabled", True))
                    )
        available = set()
        packs_root = self.root / "packs"
        if self._owned(packs_root) and packs_root.is_dir():
            for path in packs_root.iterdir():
                if (
                    _PACK_ID.fullmatch(path.name)
                    and not path.name.endswith(".")
                    and self._owned(path)
                    and path.is_dir()
                ):
                    available.add(path.name)
        selected, defaults = [], []
        rules = selections.get("rules", [])
        for rule in rules if isinstance(rules, list) else []:
            if not isinstance(rule, dict):
                continue
            raw = rule.get("pack_ids") or rule.get("pack_id")
            raw = [raw] if isinstance(raw, str) else raw
            if not isinstance(raw, list):
                continue
            candidates = list(
                dict.fromkeys(
                    str(item or "").strip() for item in raw if str(item or "").strip()
                )
            )
            scope = str(rule.get("scope") or "").strip().lower()
            if scope == "default":
                defaults = candidates
                continue
            target = str(rule.get("target") or "").strip()
            valid = [
                pack
                for pack in candidates
                if pack in available and enabled.get(pack, False)
            ]
            if (
                valid
                and target
                and (
                    (scope == "session" and session_id and target == session_id)
                    or (
                        scope == "persona"
                        and persona_id
                        and (
                            target == persona_id
                            or (
                                target == "default" and persona_id == "_chatui_default_"
                            )
                        )
                    )
                )
            ):
                selected = valid
                break
        if not selected:
            selected = [
                pack
                for pack in defaults
                if pack in available and (enabled.get(pack, False) or pack == _BUILTIN)
            ]
        if not selected and _BUILTIN in available:
            selected = [_BUILTIN]
        if not selected:
            selected = next(
                ([pack] for pack in enabled if enabled[pack] and pack in available), []
            )
        if installed_pack is not None:
            if not isinstance(installed_pack, str) or installed_pack not in available:
                raise ValueError("Managed pack is not actually installed")
            selected = [installed_pack]
        categories, entries, category_bindings, category_definitions = {}, [], [], []
        for pack_id in selected:
            directory = packs_root / pack_id
            mapping = self._read_json(directory / "memes_data.json")
            if not mapping:
                manifest = self._read_json(directory / "manifest.json")
                declared = manifest.get("categories", {})
                mapping = (
                    {
                        key: (
                            str(value.get("description") or "请添加描述")
                            if isinstance(value, dict)
                            else str(value)
                        )
                        for key, value in declared.items()
                    }
                    if isinstance(declared, dict)
                    else {}
                )
            if not mapping and pack_id == _BUILTIN:
                mapping = _DEFAULT_CATEGORIES
            for raw_category, description in mapping.items():
                category = str(raw_category).strip()
                if (
                    not category
                    or category in {".", "..", "needs_review"}
                    or any(char in category for char in "/\\:\x00")
                ):
                    continue
                categories.setdefault(category, str(description))
                category_bindings.append((pack_id, category))
                category_definitions.append((pack_id, category, str(description)))
                if not include_candidates:
                    continue
                folder = directory / "memes" / category
                if not self._owned(folder) or not folder.is_dir():
                    continue
                for asset in sorted(folder.iterdir(), key=lambda path: path.name):
                    if (
                        asset.suffix.lower() not in _EXTENSIONS
                        or not self._owned(asset)
                        or not asset.is_file()
                    ):
                        continue
                    try:
                        hasher = hashlib.sha256()
                        with asset.open("rb") as source:
                            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                                hasher.update(chunk)
                        digest = hasher.hexdigest()
                    except OSError:
                        continue
                    identity = json.dumps(
                        [pack_id, category, asset.name, digest],
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    identifier = (
                        "meme:" + hashlib.sha256(identity.encode("utf-8")).hexdigest()
                    )
                    entries.append(
                        MemeCatalogEntry(
                            identifier, pack_id, category, digest, asset.name
                        )
                    )
        if (
            self._settings() != settings
            or self._read_json(self.root / "registry.json") != registry
            or self._read_json(self.root / "selection_rules.json") != selections
        ):
            raise ValueError("Meme catalog configuration changed during preparation")
        return MemeCatalogSnapshot(
            tuple(selected),
            tuple(categories.items()),
            tuple(entries),
            tuple(category_bindings),
            tuple(category_definitions),
        )

    def entry_path(
        self, entry, *, session_id=None, persona_id=None, installed_pack=None
    ):
        """Resolve one exact candidate under current bindings without scanning assets.

        Args:
            entry: Previously offered immutable catalog candidate, not a model path.
            session_id: Actual current host selection identity.
            persona_id: Actual current selected persona.
            installed_pack: Trusted original operator grant's exact pack, or None.

        Returns:
            Current owned asset path; callers still validate its actual bytes.

        Raises:
            ValueError: Identity, current binding or owned path is unavailable.
        """
        if not isinstance(entry, MemeCatalogEntry):
            raise ValueError("An actual catalog candidate is required")
        binding = self.snapshot(
            session_id=session_id,
            persona_id=persona_id,
            include_candidates=False,
            installed_pack=installed_pack,
        )
        identity = json.dumps(
            [entry.pack_id, entry.category, entry._filename, entry.sha256],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        if (
            (entry.pack_id, entry.category) not in binding.category_bindings
            or Path(entry._filename).name != entry._filename
            or entry.identifier
            != "meme:" + hashlib.sha256(identity.encode("utf8")).hexdigest()
        ):
            raise ValueError("Meme candidate no longer belongs to this binding")
        path = (
            self.root
            / "packs"
            / entry.pack_id
            / "memes"
            / entry.category
            / entry._filename
        )
        if (
            not self._owned(path)
            or not path.is_file()
            or path.suffix.lower() not in _EXTENSIONS
        ):
            raise ValueError("Meme candidate path is unavailable")
        return path

    def prepare(
        self,
        identifier,
        *,
        session_id=None,
        persona_id=None,
        entry=None,
        installed_pack=None,
    ):
        """Prepare an exact current entry; a stale ID never selects another asset.

        Args:
            identifier: Complete opaque ID previously returned by this local catalog.
            session_id: Actual current host session identity.
            persona_id: Actual current host persona identity.
            entry: Optional trusted candidate already selected by the host. Its
                current binding and original bytes are revalidated directly.
            installed_pack: Exact current trusted management selection, or None.

        Returns:
            Validated original bytes and metadata for the existing delivery pipeline.
            Complete static pixels use inspect_image. GIF/WebP/APNG animations
            are verified and every frame is decoded, preserving original bytes.
            The caller must persist original source/artifact lineage and recheck
            activation/cancellation at commit; this is not a delivered receipt.

        Raises:
            ValueError: ID is invalid, stale, disabled or outside the current binding.
        """
        if not isinstance(identifier, str) or not _EXACT_ID.fullmatch(identifier):
            raise ValueError("An exact catalog meme identifier is required")
        settings = self._settings()
        registry = self._read_json(self.root / "registry.json")
        selections = self._read_json(self.root / "selection_rules.json")
        if entry is None:
            snapshot = self.snapshot(
                session_id=session_id,
                persona_id=persona_id,
                installed_pack=installed_pack,
            )
            entry = next(
                (item for item in snapshot.entries if item.identifier == identifier),
                None,
            )
        if not isinstance(entry, MemeCatalogEntry) or entry.identifier != identifier:
            raise ValueError("Meme identifier is unavailable in the current catalog")
        asset = self.entry_path(
            entry,
            session_id=session_id,
            persona_id=persona_id,
            installed_pack=installed_pack,
        )
        try:
            body = asset.read_bytes()
            if hashlib.sha256(body).hexdigest() != entry.sha256:
                raise ValueError("Meme asset changed during preparation")
            frames = 1
            try:
                media_type, dimensions = inspect_image(body)
            except ImageInputError:
                # Static integrity failures must not bypass inspect_image.
                with Image.open(io.BytesIO(body)) as image:
                    if not getattr(image, "is_animated", False) or image.format not in {
                        "GIF",
                        "WEBP",
                        "PNG",
                    }:
                        raise ValueError(
                            "Meme pixels failed complete validation"
                        ) from None
                    media_type = {
                        "GIF": "image/gif",
                        "WEBP": "image/webp",
                        "PNG": "image/png",
                    }[image.format]
                    dimensions = {"width": image.width, "height": image.height}
                    frames = int(getattr(image, "n_frames", 1) or 1)
                    image.verify()
                with Image.open(io.BytesIO(body)) as image:
                    for index in range(frames):
                        image.seek(index)
                        image.load()
        except (OSError, UnidentifiedImageError, SyntaxError, ValueError) as error:
            raise ValueError("Meme pixels failed complete validation") from error
        current = self.entry_path(
            entry,
            session_id=session_id,
            persona_id=persona_id,
            installed_pack=installed_pack,
        )
        try:
            with current.open("rb") as image_source:
                current_digest = hashlib.file_digest(image_source, "sha256").hexdigest()
        except OSError as error:
            raise ValueError("Meme selection changed during preparation") from error
        if (
            self._settings() != settings
            or self._read_json(self.root / "registry.json") != registry
            or self._read_json(self.root / "selection_rules.json") != selections
            or current_digest != entry.sha256
        ):
            raise ValueError("Meme selection changed during preparation")
        return PreparedMeme(
            identifier,
            entry.pack_id,
            entry.category,
            entry.sha256,
            media_type,
            dimensions["width"],
            dimensions["height"],
            frames,
            body,
        )

    def marker_parser(self, *, session_id=None, persona_id=None, identifiers=()):
        """Create an incremental parser without scanning library image contents.

        Args:
            session_id: Actual current host session identity.
            persona_id: Actual current host persona identity.
            identifiers: Exact candidates already offered by the host this turn.

        Returns:
            A request-local grammar with detached current category metadata.

        Raises:
            ValueError: Current feature configuration is unavailable or changes.
        """
        settings = self._settings()
        snapshot = self.snapshot(
            session_id=session_id, persona_id=persona_id, include_candidates=False
        )
        generation = settings.get("generation", {})
        markup = generation.get("markup", {})
        matching = generation.get("matching", {})
        parser = MemeMarkupParser(
            (*dict(snapshot.categories), *identifiers),
            alternative=markup.get("enable_alternative", True),
            repeated=markup.get("enable_repeated_detection", True),
            loose=matching.get("enable_loose_matching", False),
            remove_invalid=markup.get("remove_invalid_alternative", False),
            filter_all=markup.get("filter_all_tags", False),
            strip_references=True,
        )
        if self._settings() != settings:
            raise ValueError("Meme configuration changed during marker preparation")
        return parser

    def parse_markers(self, text, *, session_id=None, persona_id=None):
        """Parse complete text using the same grammar as public streaming.

        Args:
            text: Complete original response before outbound delivery.
            session_id: Actual current host session identity.
            persona_id: Actual current host persona identity.

        Returns:
            Visible text and distinct valid selections, without delivery.
        """
        parser = self.marker_parser(session_id=session_id, persona_id=persona_id)
        visible = parser.feed(text) + parser.finish()
        return MemeMarkerSelection(visible, parser.selections)
