"""Pure native parser presentation; original resources and action owners stay shared."""


def parser_delivery_plan(parts, settings, *, force_merge_override=None):
    """Select retained forwarding/card behavior from actual source content units.

    Args:
        parts: Native source parts; an asset of None is the technical preview.
        settings: Current detached original parser settings.
        force_merge_override: Original explicit per-send-group forwarding choice.

    Returns:
        Original threshold, inline-card and standalone-card decisions. The
        technical preview never counts as another original source content unit.
    """
    contents = [asset for _identity, _position, asset in parts if asset is not None]
    heavy = {"video", "record", "file", "bilibili_video", "bilibili_audio"}
    card = (
        len(contents) == 1
        and contents[0]["kind"] in heavy
        and settings.get("single_heavy_render_card", False) is True
    )
    merge = len(contents) + int(card) >= settings.get("forward_threshold", 2)
    if force_merge_override is not None:
        merge = force_merge_override
    return {
        "force_merge": merge,
        "render_card": card or merge,
        "preview_card": card and not merge,
    }


def parser_parts(references, posts, settings, site_names):
    """Apply retained source display settings without modifying canonical content.

    Args:
        references: Exact external-source citations aligned to the complete posts.
        posts: Complete native source projections, including original media positions.
        settings: Detached current original parser configuration.
        site_names: Program-owned localized site names for technical source previews.

    Returns:
        Preview text and ordered native parts. Text parts are trusted projections
        of actual source text; media positions always refer to canonical assets.
    """
    previews, parts = [], [("text", None, None)]
    for reference, post in zip(references, posts):
        native = post["site"] == "xiaoheihe"
        options = next(
            (
                item
                for item in settings.get("parsers_template", [])
                if item.get("__template_key") == post["site"]
            ),
            {},
        )
        body_separate = native and options.get("show_body_text") is not False
        is_game = post.get("entity", {}).get("kind") == "game"
        label = site_names.get(post["site"], post["site"])
        prefix = (
            label + "游戏\n"
            if is_game
            else f"{post['author']['name']}（{label}:{post['author']['user_id'] or '身份未知'}）\n"
        )
        previews.append(
            prefix
            + ((post.get("title") + "\n") if post.get("title") else "")
            + (post["text"] + "\n" if not body_separate else "")
            + post["url"]
        )
        identity = reference["source_id"]
        assets = post["assets"]
        if not native:
            parts.extend(
                (identity, position, asset) for position, asset in enumerate(assets)
            )
            is_bilibili_dynamic = (
                post.get("entity", {}).get("kind") == "dynamic"
                or "/opus/" in str(post.get("url", ""))
            )
            if post["site"] == "bilibili" and not is_bilibili_dynamic:
                if post.get("media_mode") == "audio":
                    parts.append((identity, 0, {"kind": "bilibili_audio"}))
                else:
                    parts.append((identity, None, {"kind": "bilibili_video"}))
            continue
        images = [
            (identity, position, asset)
            for position, asset in enumerate(assets)
            if asset["kind"] != "video"
        ]
        videos = [
            (identity, position, asset)
            for position, asset in enumerate(assets)
            if asset["kind"] == "video"
        ]
        mode = str(options.get("video_send_mode") or "first").lower()
        videos = [] if mode == "none" else videos if mode == "all" else videos[:1]
        if not body_separate:
            parts.extend(images)
        elif is_game:
            parts.extend(images)
            if post["text"]:
                parts.append(
                    (identity, "text:0", {"kind": "text", "text": post["text"]})
                )
        else:
            segments = post.get("segments", [{"kind": "text", "text": post["text"]}])
            texts = [
                (identity, f"text:{index}", {"kind": "text", "text": segment["text"]})
                for index, segment in enumerate(segments)
                if segment["kind"] == "text" and segment["text"]
            ]
            if options.get("mixed_layout") is False:
                parts.extend(images)
                parts.extend(texts)
            else:
                for index, segment in enumerate(segments):
                    if segment["kind"] == "text" and segment["text"]:
                        parts.append(
                            (
                                identity,
                                f"text:{index}",
                                {"kind": "text", "text": segment["text"]},
                            )
                        )
                    elif segment["kind"] == "image":
                        position = segment["position"]
                        parts.append((identity, position, assets[position]))
        parts.extend(videos)
    return "\n\n".join(previews), parts
