"""Safe parser failure codes shared by commands, automatic replies and tools."""

import re

import httpx

from astrbot.core.source_images import ResourceSizeError

from .bilibili import BilibiliError

_MESSAGES = {
    "bilibili_member_preview_guest": "这是会员分集，当前未登录 B 站，只能试看。请管理员登录有该集观看权限的账号。",
    "bilibili_member_preview": "这是会员分集，B 站只返回了试看版本。请确认登录账号有该集的完整观看权限。",
    "bilibili_preview_only": "B 站只返回了试看版本，无法取得完整视频。请确认登录状态和观看权限。",
    "bilibili_drm_protected": "该视频受 DRM 保护，无法下载完整媒体。",
    "bilibili_episode_incomplete": "B 站返回的视频时长短于正片，已停止发送不完整的视频。",
    "bilibili_episode_missing_playback": "已找到分集，但 B 站没有返回有效的播放信息。",
    "bilibili_episode_unavailable": "B 站没有返回该番剧的分集信息。",
    "bilibili_episode_identity_missing": "未在 B 站番剧列表中找到可用的指定分集。",
    "bilibili_episode_identity_changed": "该分集的播放标识已变化，请重新发送原链接。",
    "bilibili_part_unavailable": "B 站视频中找不到指定分 P，请检查链接。",
    "bilibili_configured_stream_unavailable": "B 站没有返回符合当前画质或编码设置的视频流。",
    "bilibili_streams_unavailable": "已找到视频，但 B 站没有返回可用的播放流。",
    "bilibili_stream_resource_unavailable": "B 站返回的媒体流缺少有效的下载地址。",
    "bilibili_audio_stream_unavailable": "该视频没有可单独下载的音轨。",
    "bilibili_audio_structure_invalid": "下载的音轨格式或时长未通过校验。",
    "bilibili_duration_unavailable": "B 站没有返回有效的媒体时长，无法校验完整性。",
    "bilibili_duration_exceeds_allowance": "媒体时长超过了解析器设置的上限。",
    "bilibili_no_quality_fits": "可用画质均超过了下载大小上限。",
    "bilibili_account_unavailable": "无法读取 B 站登录状态，请管理员检查账号存储。",
    "bilibili_account_changed": "解析期间 B 站登录状态已变化，请重新发送链接。",
    "bilibili_source_unavailable": "B 站视频不可用或访问权限已变化，请检查原链接。",
    "bilibili_selected_part_changed": "视频分 P 信息已变化，请重新发送原链接。",
    "bilibili_public_signing_unavailable": "暂时无法获取 B 站播放接口所需的签名信息。",
    "bilibili_dynamic_unavailable": "该 B 站动态暂时不可访问。",
    "douyin_item_unavailable": "抖音没有返回该作品，请检查链接和作品的可见范围。",
    "douyin_video_unavailable": "已找到抖音作品，但没有可用的视频地址。",
    "xhs_note_unavailable": "无法读取这篇小红书笔记，请检查链接和笔记的可见范围。",
    "weibo_status_unavailable": "无法读取这条微博，请检查链接和微博的可见范围。",
    "kuaishou_photo_incomplete": "快手返回的作品信息不完整。",
    "kuaishou_photo_identity_unavailable": "未能识别该快手作品的标识，请发送完整作品链接。",
    "xiaoheihe_post_unavailable": "无法读取这篇小黑盒帖子，请检查原链接。",
    "bilibili_invalid_json": "B 站接口没有返回有效的 JSON 数据。",
    "bilibili_invalid_response": "B 站接口返回的数据格式异常。",
    "bilibili_api_code_-101": "B 站要求登录或登录已失效，请管理员重新登录。",
    "bilibili_api_code_-404": "B 站未找到该内容，请检查链接或内容是否已下架。",
    "bilibili_api_code_-403": "B 站拒绝了本次访问，请检查该内容的访问权限。",
    "bilibili_http_403": "B 站拒绝了本次访问（HTTP 403）。",
    "bilibili_http_429": "B 站限制了请求频率，请稍后再试。",
    "media_too_large": "媒体大小超过本次下载上限。",
    "media_too_long": "媒体时长超过了解析器设置的上限。",
    "media_timeout": "获取媒体超时，请稍后重试。",
    "media_connect_timeout": "链接已解析，但连接媒体下载节点超时，请稍后重试。",
    "media_read_timeout": "链接已解析，但等待下载节点返回媒体数据超时，请稍后重试。",
    "media_transfer_failed": "已解析链接，但下载媒体时连接中断或资源不可用。",
    "media_download_rejected": "链接已解析，但原站拒绝了媒体下载请求。",
    "media_decoder_missing": "本地缺少 FFmpeg 或 FFprobe，无法处理媒体。",
    "media_processing_timeout": "本地音视频处理超时，未能完成合并或校验。",
    "media_processing_failed": "音视频合并或格式校验失败，未发送不完整的文件。",
    "preview_failed": "链接预览生成失败，未能完成发送。",
}

_LOCAL_ERRORS = {
    "Original resource transfer deadline expired": "media_timeout",
    "Original resource transfer timed out": "media_timeout",
    "Original resource connection timed out": "media_connect_timeout",
    "Original resource read timed out": "media_read_timeout",
    "Original resource transfer did not complete": "media_transfer_failed",
    "Original resource HTTP request was rejected": "media_download_rejected",
    "Original parser video exceeds configured duration": "media_too_long",
    "Local media decoder timed out": "media_processing_timeout",
    "Local media decoder did not complete": "media_processing_failed",
    "Original media has no stream matching its actual source kind": "media_processing_failed",
}


def media_error_code(error, *, preview=False):
    """Classify a failed preparation without propagating URLs, headers or paths."""
    if isinstance(error, ResourceSizeError):
        return "media_too_large"
    if isinstance(error, httpx.ConnectTimeout):
        return "media_connect_timeout"
    if isinstance(error, httpx.ReadTimeout):
        return "media_read_timeout"
    if isinstance(error, (TimeoutError, httpx.TimeoutException)):
        return "media_timeout"
    if isinstance(error, httpx.HTTPError):
        return "media_transfer_failed"
    if isinstance(error, FileNotFoundError) and re.search(
        r"(?:^|[/\\])ff(?:mpeg|probe)(?:\.exe)?$", str(error.filename), re.I
    ):
        return "media_decoder_missing"
    code = str(error)
    if code in _MESSAGES or (
        isinstance(error, BilibiliError)
        and re.fullmatch(r"bilibili_(?:[a-z0-9_]{1,90}|api_code_-\d{1,6})", code)
    ):
        return code
    return _LOCAL_ERRORS.get(
        code, "preview_failed" if preview else "media_preparation_failed"
    )


def failure_message(reason, code=None):
    """Render only program-owned text, even for unrecognized upstream failures."""
    if isinstance(code, str):
        if code in _MESSAGES:
            return _MESSAGES[code]
        if re.fullmatch(r"bilibili_api_code_-?\d{1,6}", code):
            return f"B 站接口拒绝了本次请求（错误码 {code.rsplit('_', 1)[1]}）。"
        if re.fullmatch(r"bilibili_http_\d{3}", code):
            return f"B 站接口请求失败（HTTP {code[-3:]}）。"
        if code.startswith("bilibili_") and "transport_error_" in code:
            return (
                "访问 B 站接口超时。"
                if code.endswith("timeout")
                else "连接 B 站接口失败。"
            )
        if code.startswith("bilibili_short_link_"):
            return "B 站短链接跳转失败，请发送完整链接。"
    if reason == "site_read_failed":
        return "暂时读不到原站内容。"
    if reason == "media_unavailable":
        return "链接已解析，但这次没能取得完整媒体。"
    return "这条链接暂时没能完整解析。"
