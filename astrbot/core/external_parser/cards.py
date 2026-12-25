"""Local PIL preview card rendering for parser summaries and Qzone notices."""

import hashlib
import json
import uuid
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


def _load_font(size: int):
    font_path = Path(__file__).parents[1] / "resources/parser/HYSongYunLangHeiW-1.ttf"
    candidates = [
        font_path,
        Path("C:/Windows/Fonts/msyh.ttc"),
        Path("C:/Windows/Fonts/simhei.ttf"),
        Path("/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc"),
    ]
    for candidate in candidates:
        try:
            if candidate.is_file():
                return ImageFont.truetype(str(candidate), size=size)
        except OSError:
            continue
    return ImageFont.load_default()


def _wrap_text(draw: ImageDraw.ImageDraw, text: str, font, max_width: int) -> list[str]:
    lines: list[str] = []
    for raw in (text or "").splitlines() or [""]:
        if not raw:
            lines.append("")
            continue
        current = ""
        for ch in raw:
            candidate = current + ch
            bbox = draw.textbbox((0, 0), candidate, font=font)
            if bbox[2] - bbox[0] <= max_width or not current:
                current = candidate
            else:
                lines.append(current)
                current = ch
        if current:
            lines.append(current)
    return lines or [""]


def render_parser_card(text: str, image_paths, destination) -> Path:
    """Render a clean summary card PNG with optional preview thumbnails."""
    width = 860
    padding = 36
    inner_width = width - padding * 2
    font = _load_font(24)
    probe_img = Image.new("RGB", (width, 100), (255, 255, 255))
    probe_draw = ImageDraw.Draw(probe_img)
    lines = _wrap_text(probe_draw, text or "", font, inner_width)
    line_height = 36
    text_height = max(line_height, len(lines) * line_height)

    thumbs: list[Image.Image] = []
    for raw_path in list(image_paths or ())[:4]:
        path = Path(raw_path)
        if not path.is_file():
            continue
        try:
            with Image.open(path) as original:
                img = original.convert("RGB")
                if img.width > inner_width:
                    ratio = inner_width / max(1, img.width)
                    img = img.resize(
                        (inner_width, max(1, int(img.height * ratio))),
                        Image.Resampling.LANCZOS,
                    )
                if img.height > 720:
                    ratio = 720 / max(1, img.height)
                    img = img.resize(
                        (max(1, int(img.width * ratio)), 720),
                        Image.Resampling.LANCZOS,
                    )
                thumbs.append(img)
        except OSError:
            continue

    thumb_height = sum(img.height + 18 for img in thumbs)
    total_height = padding * 2 + text_height + (20 + thumb_height if thumbs else 0)
    canvas = Image.new("RGB", (width, max(160, total_height)), (250, 251, 255))
    draw = ImageDraw.Draw(canvas)
    y = padding
    for line in lines:
        draw.text((padding, y), line, fill=(28, 35, 51), font=font)
        y += line_height
    if thumbs:
        y += 20
        for img in thumbs:
            x = padding + max(0, (inner_width - img.width) // 2)
            canvas.paste(img, (x, y))
            y += img.height + 18

    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(destination, format="PNG")
    return destination


async def prepare_parser_card(
    parser,
    event,
    text,
    references,
    settings,
    *,
    pictures=(),
    files=None,
):
    """Reuse a complete preview through SourceImages, with fresh source authority.

    Args:
        parser: Active HostParser owner.
        event: Actual source-bound event.
        text: Complete current public source projection.
        references: Authorized external source citations.
        settings: Detached parser settings snapshot.
        pictures: Optional verified OwnedResource preview images.
        files: Optional list of temporary/owned paths to track.

    Returns:
        Verified OwnedResource for the rendered PNG card, or None on error.
    """
    if not isinstance(text, str) or not text.strip():
        return None
    pictures = tuple(pictures or ())
    descriptor = {
        "text": text,
        "references": [
            {"source_id": ref["source_id"], "revision": ref["revision"]}
            for ref in (references or ())
            if isinstance(ref, dict)
        ],
        "pictures": [picture.sha256 for picture in pictures],
        "renderer": "parser-card-v1",
    }
    encoded = json.dumps(
        descriptor, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )
    revision = hashlib.sha256(encoded.encode()).hexdigest()
    job_id = revision[:32]

    async def authorized():
        if parser._settings(event) != settings or await parser._authorized(event) is None:
            return False
        for ref in references or ():
            current = await parser.sources.read_external_source(
                event, "parser", ref["source_id"]
            )
            if (
                current.get("state") != "available"
                or current.get("revision") != ref["revision"]
            ):
                return False
        return True

    async def materialize():
        path = parser.images.root / (".parser-card-" + uuid.uuid4().hex + ".png")
        try:
            image_paths = [picture.path for picture in pictures]
            await parser.images._disk(
                lambda: render_parser_card(text, image_paths, path)
            )
            return path
        except BaseException:
            await parser.images._disk(lambda: path.unlink(missing_ok=True))
            raise

    try:
        return await parser.images.action_resource(
            event,
            "parser_card",
            job_id,
            revision,
            materialize,
            authorize=authorized,
            consume=True,
        )
    except (ValueError, OSError, RuntimeError):
        return None
