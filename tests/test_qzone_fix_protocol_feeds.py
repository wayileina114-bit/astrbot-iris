"""Standalone regression tests for QZone protocol, content, feeds, patrol, notifications, selection, and participation fixes."""

import asyncio
import hashlib
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import mcp.types
import pytest

from astrbot.core.external_qzone.feeds import FEED_NAMESPACE, HostQzoneFeeds
from astrbot.core.external_qzone.notifications import HostQzoneNotifications
from astrbot.core.external_qzone.participation import HostQzoneParticipation
from astrbot.core.external_qzone.patrol import PatrolSummary
from astrbot.core.external_qzone.qzone_content import (
    QzoneEmptyDetailError,
    h5_detail_post,
    normalize_feed_page,
    normalize_post,
)
from astrbot.core.external_qzone.qzone_protocol import (
    QzoneAccount,
    QzoneError,
    QzoneProtocol,
    _parse_qzone_response,
)
from astrbot.core.external_qzone.selection import comment_selection, post_selection
from astrbot.core.platform_state import PlatformSendBlocked
from astrbot.core.utils.shared_reads import SharedReads


def _make_account(
    cookie="uin=o123456; p_uin=o123456; p_skey=secret_pskey_value_123456; iip=0; QZ_FE_WEBP_SUPPORT=1",
):
    return QzoneAccount.bind("123456", cookie)


# ---------------------------------------------------------------------------
# qzone_protocol.py tests
# ---------------------------------------------------------------------------


def test_account_bind_accepts_rfc6265_names_and_empty_uin_with_valid_p_uin():
    account = QzoneAccount.bind(
        "123456",
        "uin=; p_uin=o00123456; p_skey=mysecret123; x-stgw-info=abc; pt.ver=2",
    )
    assert account.bot_id == "123456"
    assert not hasattr(account, "proxy")
    assert "x-stgw-info=abc" in account.cookie
    assert "pt.ver=2" in account.cookie


def test_account_bind_still_rejects_mismatched_owner_and_bad_cookie_chars():
    with pytest.raises(ValueError, match="unverified account"):
        QzoneAccount.bind("123456", "uin=; p_uin=o999999; p_skey=mysecret123")
    with pytest.raises(ValueError, match="Invalid QQ-space credentials"):
        QzoneAccount.bind("123456", "p_uin=o123456; bad key=1; p_skey=mysecret123")


def test_parse_qzone_response_hardened_fs_html_wrappers():
    # <title>, extra <script> attributes, qzone.qq.com domain, // -->, window.frameElement.callback, \x escapes
    html1 = (
        '<!DOCTYPE html><html><head><title>QZone</title><meta charset="utf-8"></head>'
        '<body><script type="text/javascript" charset="utf-8"><!--\n'
        "document.domain='qzone.qq.com';window.frameElement.callback({'code':0,'tid':'t1','msg':'\\x3cok\\x3e'});\n"
        "// --></script></body></html>"
    )
    assert _parse_qzone_response(html1) == {"code": 0, "tid": "t1", "msg": "<ok>"}

    # try { document.domain = ... } catch(e) {} + parent.callback
    html2 = (
        '<html><body><script language="javascript">'
        'try{document.domain="user.qzone.qq.com";}catch(err){} '
        'parent.callback({"code":0,"commentid":"c9"});'
        "</script></body></html>"
    )
    assert _parse_qzone_response(html2) == {"code": 0, "commentid": "c9"}

    # Single-level var cb try/catch preamble
    html3 = (
        "<html><body><script>"
        'var cb; try{document.domain="qzone.qq.com";cb=frameElement.callback;}'
        'catch(e){document.domain="qq.com";cb=frameElement.callback;}'
        'if(cb){cb({"code":0,"tid":"t2"});}'
        "</script></body></html>"
    )
    assert _parse_qzone_response(html3) == {"code": 0, "tid": "t2"}

    # Meta refresh must still be rejected
    refresh_html = (
        '<html><head><meta http-equiv="refresh" content="0;url=https://evil.invalid"></head>'
        '<body><script>frameElement.callback({"code":0});</script></body></html>'
    )
    with pytest.raises(ValueError, match="Invalid QQ-space HTML response"):
        _parse_qzone_response(refresh_html)


@pytest.mark.asyncio
async def test_protocol_request_code_classification_and_redaction():
    account = _make_account()

    async def run_with_response(resp: httpx.Response, method="GET"):
        transport = httpx.MockTransport(lambda _req: resp)
        async with httpx.AsyncClient(transport=transport) as client:
            proto = QzoneProtocol(client, account)
            return await proto._request(
                method,
                "https://user.qzone.qq.com/proxy/domain/taotao.qq.com/cgi-bin/test",
                "123456",
            )

    # {"code": 0, "error": ""}, {}, False, and {"err": 0} must succeed
    assert (await run_with_response(httpx.Response(200, json={"code": 0, "error": "", "tid": "1"}), "POST"))["code"] == 0
    assert (await run_with_response(httpx.Response(200, json={"code": 0, "error": {}, "tid": "1"}), "POST"))["code"] == 0
    assert (await run_with_response(httpx.Response(200, json={"code": 0, "error": False, "tid": "1"}), "POST"))["code"] == 0
    assert (await run_with_response(httpx.Response(200, json={"err": 0, "tid": "1"}), "POST"))["err"] == 0

    # subcode -4001 and -3001 classified as auth required
    for auth_subcode in (-4001, -3001):
        with pytest.raises(QzoneError) as exc_info:
            await run_with_response(
                httpx.Response(200, json={"code": 0, "subcode": auth_subcode})
            )
        assert str(exc_info.value) == "qzone_authentication_required"
        assert exc_info.value.code == auth_subcode
        assert exc_info.value.uncertain is False

    # nested data.ret = -3000 classified as auth required; nested ret = -500 rejected
    with pytest.raises(QzoneError) as exc_info:
        await run_with_response(
            httpx.Response(200, json={"code": 0, "data": {"ret": -3000}}), "POST"
        )
    assert str(exc_info.value) == "qzone_authentication_required"
    assert exc_info.value.uncertain is False

    with pytest.raises(QzoneError) as exc_info:
        await run_with_response(
            httpx.Response(200, json={"code": 0, "data": {"ret": -500}}), "POST"
        )
    assert str(exc_info.value) == "qzone_request_rejected"
    assert exc_info.value.code == -500
    assert exc_info.value.uncertain is False

    # non-empty error dict classified as qzone_request_rejected (uncertain=False), NOT qzone_response_invalid
    with pytest.raises(QzoneError) as exc_info:
        await run_with_response(
            httpx.Response(
                200, json={"code": 0, "error": {"type": -99, "msg": "denied"}}
            ),
            "POST",
        )
    assert str(exc_info.value) == "qzone_request_rejected"
    assert exc_info.value.code == -99
    assert exc_info.value.uncertain is False

    # Short 1-char cookies (iip=0, QZ_FE_WEBP_SUPPORT=1) must NOT corrupt 0/1 in diagnostic preview,
    # while real p_skey MUST be redacted
    with pytest.raises(QzoneError) as exc_info:
        await run_with_response(
            httpx.Response(
                502,
                headers={"content-type": "text/plain; v=10"},
                text="gateway error 502 code 100 secret_pskey_value_123456",
            )
        )
    diag = exc_info.value.diagnostic
    assert "502" in diag["preview"]
    assert "100" in diag["preview"]
    assert "secret_pskey_value_123456" not in diag["preview"]
    assert "[redacted]" in diag["preview"]
    assert "v=10" in diag["content_type"]


@pytest.mark.asyncio
async def test_protocol_detail_fallback_permission_denied():
    account = _make_account()
    transport = httpx.MockTransport(lambda _req: httpx.Response(500, text="boom"))
    async with httpx.AsyncClient(transport=transport) as client:
        proto = QzoneProtocol(client, account)
        with pytest.raises(QzoneError) as exc_info:
            await proto.detail(
                "300", "post1", authorize_fallback=AsyncMock(return_value=False)
            )
        assert str(exc_info.value) == "permission_denied"


# ---------------------------------------------------------------------------
# qzone_content.py tests
# ---------------------------------------------------------------------------


def test_private_flag_explicit_boolean_parsing():
    # String "0" / "false" / 0 / None / "" must NOT be marked private
    for falsy in ("0", "false", "FALSE", 0, False, None, ""):
        post = normalize_post(
            {
                "uin": "300",
                "tid": "p1",
                "content": "hello",
                "private": falsy,
                "is_private": falsy,
                "commentlist": [
                    {
                        "uin": "400",
                        "tid": "1",
                        "content": "nice",
                        "private": falsy,
                        "is_private": falsy,
                    }
                ],
            }
        )
        assert post["origin"]["visibility"] == "unspecified"
        assert post["origin"]["comments"][0]["visibility"] == "unspecified"

    # Real private flags MUST remain "private"
    for truthy in ("1", "true", "TRUE", 1, True):
        post = normalize_post(
            {
                "uin": "300",
                "tid": "p1",
                "content": "secret",
                "private": truthy,
                "commentlist": [
                    {"uin": "400", "tid": "1", "content": "whisper", "is_private": truthy}
                ],
            }
        )
        assert post["origin"]["visibility"] == "private"
        assert post["origin"]["comments"][0]["visibility"] == "private"


def test_repost_normalization_tolerates_extra_rt_con_keys_lists_deleted_and_falsy_rt_uin():
    # Extra key in rt_con dict
    post1 = normalize_post(
        {
            "uin": "300",
            "tid": "p1",
            "content": "my repost",
            "rt_uin": "400",
            "rt_tid": "orig1",
            "rt_con": {"conlist": [{"con": "hi"}], "content": "orig text", "extra": 1},
        }
    )
    assert len(post1["reposts"]) == 1
    assert post1["reposts"][0]["text"] == "orig text"

    # rt_con as a list
    post2 = normalize_post(
        {
            "uin": "300",
            "tid": "p2",
            "content": "repost list",
            "rt_uin": "400",
            "rt_tid": "orig2",
            "rt_con": [{"con": "part1 "}, {"text": "part2"}],
        }
    )
    assert post2["reposts"][0]["text"] == "part1 part2"

    # Deleted original (rt_uin=0, missing rt_tid) must NOT crash parent post
    post3 = normalize_post(
        {
            "uin": "300",
            "tid": "p3",
            "content": "parent survives",
            "rt_uin": 0,
            "rt_tid": "",
            "rt_con": "该说说已被删除",
        }
    )
    assert post3["text"] == "parent survives"
    assert post3["reposts"] == []
    assert post3["origin"]["repost_unavailable"] is True

    # rt_data with falsy rt_uin: 0 must NOT crash parent post
    post4 = normalize_post(
        {
            "uin": "300",
            "tid": "p4",
            "content": "parent",
            "rt_data": {"uin": "400", "tid": "orig4", "content": "orig", "rt_uin": 0},
        }
    )
    assert len(post4["reposts"]) == 1
    assert post4["reposts"][0]["text"] == "orig"

    # True nested repost degrades cleanly instead of crashing parent
    post5 = normalize_post(
        {
            "uin": "300",
            "tid": "p5",
            "content": "outer",
            "rt_data": {
                "uin": "400",
                "tid": "mid",
                "content": "mid",
                "rt_uin": "500",
            },
        }
    )
    assert post5["text"] == "outer"
    assert post5["reposts"] == []
    assert post5["origin"]["repost_unavailable"] is True


def test_h5_detail_empty_summary_fallbacks_video_info_cell_comment_and_empty_shell():
    # Empty cell_summary["summary"] == "" must fall back to title / cell_text
    detail_title = h5_detail_post(
        {
            "data": {
                "cell_id": {"cellid": "p1"},
                "cell_comm": {"appid": 311, "ugckey": "300_311_p1_1"},
                "cell_summary": {"summary": "", "title": "Fallback Title"},
                "cell_comment": {
                    "comments": [{"uin": "500", "commentId": "c1", "content": "hi"}]
                },
            }
        },
        author_id="300",
        fid="p1",
    )
    norm_title = normalize_post(detail_title, author_id="300", fid="p1")
    assert norm_title["text"] == "Fallback Title"
    assert norm_title["origin"]["comments"][0]["id"] == "c1"

    # Empty cell_summary["summary"] == "" with cell_text
    detail_cell_text = h5_detail_post(
        {
            "data": {
                "cell_id": {"cellid": "p2"},
                "cell_comm": {"appid": 311, "ugckey": "300_311_p2__1"},
                "cell_summary": {"summary": ""},
                "cell_text": {"text": "From cell_text"},
            }
        },
        author_id="300",
        fid="p2",
    )
    assert normalize_post(detail_cell_text, author_id="300", fid="p2")["text"] == "From cell_text"

    # Truly empty shell with cell_summary: {"summary": ""} MUST raise QzoneEmptyDetailError
    with pytest.raises(QzoneEmptyDetailError):
        h5_detail_post(
            {
                "data": {
                    "cell_id": {"cellid": "p3"},
                    "cell_comm": {"appid": 311, "ugckey": "300_311_p3_"},
                    "cell_summary": {"summary": ""},
                }
            },
            author_id="300",
            fid="p3",
        )

    # cell_pic.photoList with dict video_info AND str video_info
    detail_vid = h5_detail_post(
        {
            "data": {
                "cell_id": {"cellid": "p4"},
                "cell_comm": {"appid": 311, "ugckey": "300_311_p4_"},
                "cell_pic": {
                    "photoList": [
                        {"video_info": {"play_url": "https://v.invalid/a.mp4"}},
                        {"videoInfo": "https://v.invalid/b.mp4"},
                    ]
                },
            }
        },
        author_id="300",
        fid="p4",
    )
    norm_vid = normalize_post(detail_vid, author_id="300", fid="p4")
    assert [a["uri"] for a in norm_vid["assets"]] == [
        "https://v.invalid/a.mp4",
        "https://v.invalid/b.mp4",
    ]
    assert all(a["kind"] == "video" for a in norm_vid["assets"])

    # Unresolvable cell_original marks repost_unavailable without throwing QzoneEmptyDetailError
    detail_bad_orig = h5_detail_post(
        {
            "data": {
                "cell_id": {"cellid": "p5"},
                "cell_comm": {"appid": 311, "ugckey": "300_311_p5_"},
                "cell_original": {"broken": True},
            }
        },
        author_id="300",
        fid="p5",
    )
    norm_bad_orig = normalize_post(detail_bad_orig, author_id="300", fid="p5")
    assert norm_bad_orig["origin"]["repost_unavailable"] is True


def test_normalize_post_null_fallbacks_timestamps_broken_photos_and_idless_parent_comments():
    post = normalize_post(
        {
            "uin": "300",
            "tid": "p1",
            "content": None,
            "text": "fallback text",
            "created_time": True,
            "created_at": 1700000000000,
            "pic": None,
            "images": [
                {"url": "https://img.invalid/good.png"},
                {"broken": True},
                None,
            ],
            "commentlist": None,
            "comments": [
                {
                    "uin": "400",
                    "content": "parent without id",
                    "list_3": [
                        {"uin": "500", "replyid": "r1", "content": "orphan child"}
                    ],
                },
                {
                    "uin": "600",
                    "tid": "root2",
                    "content": "valid root",
                    "list_3": [
                        {"uin": "700", "replyid": "r2", "content": "valid child"}
                    ],
                },
            ],
        }
    )
    assert post["text"] == "fallback text"
    assert post["occurred_at"] == 1700000000.0
    assert post["origin"]["time_known"] is True
    assert [a["uri"] for a in post["assets"]] == ["https://img.invalid/good.png"]
    assert post["origin"]["unavailable_image_count"] == 2

    # Child of ID-less parent must NOT have parent_id=None (not promoted to root!)
    comments = post["origin"]["comments"]
    orphan = next(c for c in comments if c["text"] == "orphan child")
    assert orphan["parent_id"] is not None
    selected = comment_selection(comments, value="latest")
    assert selected["comment_id"] == "root2"

    # Malicious non-HTTP image URL must STILL raise ValueError
    with pytest.raises(ValueError, match="HTTP\\(S\\)"):
        normalize_post(
            {"uin": "300", "tid": "p2", "content": "x", "pic": [{"url": "file:///etc/passwd"}]}
        )


def test_normalize_feed_page_hostuin_ugckey_hasmore_and_cursor_precedence():
    page = normalize_feed_page(
        {
            "data": {
                "vFeeds": [
                    {
                        "hostuin": 999999,
                        "userinfo": {"user": {"uin": 300}},
                        "cell_id": {"cellid": "postA"},
                        "cell_comm": {
                            "appid": 311,
                            "ugckey": "300_311_postA_1",
                        },
                    },
                    {
                        "uin": 301,
                        "tid": "postB",
                        "cell_id": {"cellid": "alt-wrapper-id"},
                        "cell_comm": {"appid": 311, "ugckey": "301_311_postB__1"},
                    },
                ],
                "attach": {"nested": "object-not-a-cursor"},
                "attach_info": "active-cursor",
                "res_attach": "mobile-cursor",
                "hasmore": "true",
            }
        },
        preferred_cursor_keys=("res_attach",),
    )
    assert page["cursor"] == "mobile-cursor"
    assert page["has_more"] is True
    assert page["items"] == [
        {
            "position": 0,
            "state": "available",
            "appid": 311,
            "author_id": "300",
            "post_id": "postA",
        },
        {
            "position": 1,
            "state": "available",
            "appid": 311,
            "author_id": "301",
            "post_id": "postB",
        },
    ]

    # hasmore: None / 2 degrades to None instead of crashing the page
    page2 = normalize_feed_page({"data": {"vFeeds": [], "hasmore": None}})
    assert page2["has_more"] is None
    page3 = normalize_feed_page({"data": {"vFeeds": [], "hasmore": 2}})
    assert page3["has_more"] is None

    # h5_detail_post disambiguates unequal tid & cellid against requested fid
    detail = h5_detail_post(
        {
            "data": {
                "uin": "300",
                "tid": "req-fid",
                "cell_id": {"cellid": "other-cellid"},
                "cell_comm": {"appid": 311},
                "cell_summary": {"summary": "matched"},
            }
        },
        author_id="300",
        fid="req-fid",
    )
    assert detail["tid"] == "req-fid"


# ---------------------------------------------------------------------------
# feeds.py tests
# ---------------------------------------------------------------------------


def _make_tool_result(payload: dict):
    return SimpleNamespace(
        content=[
            mcp.types.TextContent(
                type="text", text=json.dumps(payload, ensure_ascii=False)
            )
        ]
    )


def _make_fake_event(message_id="msg-1", self_id="123456"):
    return SimpleNamespace(
        message_obj=SimpleNamespace(message_id=message_id),
        get_self_id=lambda: self_id,
    )


class _InMemorySources:
    def __init__(self, policy):
        self.external_source_policies = {FEED_NAMESPACE: policy}
        self.heads: dict[str, dict] = {}
        self.observed_calls: list[tuple[str, bool]] = []

    async def read(self, _event, _msg_id):
        return {"state": "available", "mentions": []}

    async def observe_external_source(
        self, _event, namespace, source_id, payload, *, immutable=False
    ):
        assert namespace == FEED_NAMESPACE
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        rev = hashlib.sha256(encoded.encode()).hexdigest()
        self.heads[source_id] = {"state": "available", "revision": rev, "payload": payload}
        self.observed_calls.append((source_id, immutable))
        return {"state": "recorded", "source_id": source_id, "revision": rev}

    async def read_external_source(self, _event, namespace, source_id):
        assert namespace == FEED_NAMESPACE
        return self.heads.get(source_id, {"state": "unavailable"})


def _make_fake_service(transport: httpx.BaseTransport, *, read_handler=None, view_handler=None):
    policy = object()
    sources = _InMemorySources(policy)
    reads = SharedReads()
    account = _make_account()

    async def default_read(_event, author_id, *, post_id=None, **_kwargs):
        if read_handler is not None:
            return await read_handler(author_id, post_id)
        identity = f"{author_id}/{post_id}"
        return _make_tool_result(
            {
                "state": "available",
                "primary_source_ids": [identity],
                "posts": [{"source_id": identity, "text": f"post {post_id}"}],
            }
        )

    async def default_view(_event, identifiers, *, primary_ids=(), **_kwargs):
        if view_handler is not None:
            return await view_handler(identifiers, primary_ids)
        return _make_tool_result(
            {
                "state": "available",
                "primary_source_ids": list(primary_ids),
                "posts": [{"source_id": ident} for ident in identifiers],
            }
        )

    service = SimpleNamespace(
        configuration={"max_feed_limit": 20},
        sources=sources,
        reads=reads,
        client=httpx.AsyncClient(transport=transport),
        context=SimpleNamespace(companion=SimpleNamespace(domain=lambda _ev: '["aiocqhttp","p","123456","cat","bot_self","123456"]')),
        _policy=policy,
        _authorize=AsyncMock(return_value=True),
        _result=lambda value: _make_tool_result(value),
        _read=default_read,
        _view=default_view,
        account=AsyncMock(return_value=account),
    )
    return service, account


@pytest.mark.asyncio
async def test_feeds_preserves_specific_qzone_error_and_invalidates_cached_account(caplog):
    def responder(_req):
        return httpx.Response(200, json={"code": -3000, "subcode": -4001})

    service, account = _make_fake_service(httpx.MockTransport(responder))
    try:
        domain = service.context.companion.domain(None)
        async with service.reads.scope(domain):
            cached = await service.reads.read(
                domain, ("account", "k"), lambda: asyncio.sleep(0, result=account)
            )
            assert cached is account

        feeds = HostQzoneFeeds(service)
        with caplog.at_level(logging.WARNING):
            res = await feeds.list(_make_fake_event("m1"), scope="active", limit=1)
        body = json.loads(res.content[0].text)
        assert body["state"] == "unavailable"
        assert body["reason"] == "qzone_authentication_required"
        assert "code=-3000" in body["detail"]
        # Cached QzoneAccount must have been invalidated
        assert (domain, ("account", "k")) not in service.reads._cache
        assert any("qzone_authentication_required" in r.getMessage() for r in caplog.records)
    finally:
        await service.client.aclose()


@pytest.mark.asyncio
async def test_feeds_stable_slot_cursor_avoids_unbounded_db_growth():
    def responder(_req):
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "vFeeds": [
                        {"uin": 300, "fid": "f1", "appid": 311},
                        {"uin": 301, "fid": "f2", "appid": 311},
                        {"uin": 302, "fid": "f3", "appid": 311},
                    ],
                    "attach_info": "up-1",
                    "hasmore": 1,
                },
            },
        )

    service, _ = _make_fake_service(httpx.MockTransport(responder))
    try:
        feeds = HostQzoneFeeds(service)
        cursors_page1 = []
        for idx in range(5):
            res = await feeds.list(
                _make_fake_event(f"patrol-run-{idx}"), scope="active", limit=1
            )
            body = json.loads(res.content[0].text)
            assert body["state"] == "available"
            cursors_page1.append(body["pagination"]["cursor"])

        # All 5 runs with different message_ids reuse the EXACT same page-1 slot handle!
        assert len(set(cursors_page1)) == 1
        assert len(service.sources.heads) == 1
        assert all(immut is False for _sid, immut in service.sources.observed_calls)

        # Continuing to page 2 uses a DISTINCT step-2 handle so step-1 parent stays intact
        res2 = await feeds.list(
            _make_fake_event("patrol-run-4"),
            scope="active",
            limit=1,
            cursor=cursors_page1[0],
        )
        body2 = json.loads(res2.content[0].text)
        assert body2["state"] == "available"
        assert body2["primary_source_ids"] == ["301/f2"]
        assert body2["pagination"]["cursor"] != cursors_page1[0]
        assert len(service.sources.heads) == 2
    finally:
        await service.client.aclose()


@pytest.mark.asyncio
async def test_feeds_profile_unexpected_author_permission_denied_and_own_profile_pagination():
    def responder(req):
        if req.url.path.endswith("get_feeds"):
            if req.url.params.get("hostuin") == "123456":
                return httpx.Response(200, json={"code": 0, "data": {"vFeeds": [], "hasmore": 0}})
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "vFeeds": [
                            {"uin": 999, "fid": "foreign", "appid": 311},
                            {"uin": 300, "fid": "private-one", "appid": 311},
                        ],
                        "hasmore": 0,
                    },
                },
            )
        return httpx.Response(500)

    async def read_handler(author_id, post_id):
        if post_id == "private-one":
            return _make_tool_result({"state": "permission_denied"})
        return _make_tool_result(
            {
                "state": "available",
                "primary_source_ids": [f"{author_id}/own1"],
                "posts": [{"source_id": f"{author_id}/own1", "text": "archived"}],
            }
        )

    service, _ = _make_fake_service(
        httpx.MockTransport(responder), read_handler=read_handler
    )
    try:
        feeds = HostQzoneFeeds(service)
        # Profile scope rejects foreign author AND records permission_denied distinctly
        res = await feeds.list(
            _make_fake_event("m1"), scope="profile", target_uin=300, limit=2
        )
        body = json.loads(res.content[0].text)
        assert body["unavailable_items"] == [
            {"position": 0, "state": "unexpected_author", "appid": 311},
            {"position": 1, "state": "permission_denied"},
        ]

        # Self first-page fallback attaches pagination & unavailable_items
        res_self = await feeds.list(_make_fake_event("m2"), scope="self", limit=2)
        body_self = json.loads(res_self.content[0].text)
        assert body_self["posts"][0]["source_id"] == "123456/own1"
        assert "pagination" in body_self and body_self["pagination"]["scope"] == "self"
        assert body_self["unavailable_items"] == []

        # Conflicting scope/target raises ValueError outside catch-all
        with pytest.raises(ValueError, match="cannot select another author"):
            await feeds.list(
                _make_fake_event("m3"), scope="self", target_uin=300, limit=1
            )
    finally:
        await service.client.aclose()


# ---------------------------------------------------------------------------
# patrol.py tests
# ---------------------------------------------------------------------------


def test_patrol_summary_guards_non_dict_and_non_str_reasons():
    summary = PatrolSummary()
    summary.record("not-a-dict")
    summary.record({"state": "failed", "reason": 500})
    summary.record({"state": "failed", "reason": {"nested": True}})
    summary.record({"state": ["bad"], "reason": None})
    summary.record({"state": "failed", "reason": "qzone_authentication_required"})
    err = summary.error("comment")
    assert "failed=5" in err
    assert "other=3" in err
    assert "missing_outcome=1" in err
    assert "qzone_authentication_required=1" in err


# ---------------------------------------------------------------------------
# notifications.py tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_notifications_payload_guard_presentation_permission_and_group_failover(
    tmp_path, caplog
):
    img_file = tmp_path / "pic.png"
    img_bytes = b"fake-png-bytes"
    img_file.write_bytes(img_bytes)
    img_sha = hashlib.sha256(img_bytes).hexdigest()

    read_calls = []

    class _FakeImages:
        root = tmp_path

        async def _disk(self, fn, *args):
            return fn(*args)

        def _read(self, path, digest=None):
            read_calls.append((Path(path), digest))
            return img_bytes, "image/png", {"width": 10, "height": 10}

        async def action_resource(self, _event, _ns, _job, _rev, materialize, **_kw):
            return await materialize()

    fake_pub = SimpleNamespace(
        automation=SimpleNamespace(_active=True),
        actions=SimpleNamespace(_active=True, actions=SimpleNamespace()),
        service=SimpleNamespace(
            _active=True,
            configuration={
                "manage_group": "88888",
                "admin_uins": ["11111", "22222"],
                "render_publish_result": True,
                "trigger": {"send_admin": True},
            },
            sources=SimpleNamespace(external_source_policies={}),
            images=_FakeImages(),
        ),
        context=SimpleNamespace(
            companion=SimpleNamespace(database=None),
            companion_configured_actions=SimpleNamespace(
                register=lambda *a: None, unregister=lambda *a: None, is_current=lambda *a: True
            ),
            companion_configuration={"qzone": {"enabled": True}},
            companion_actions=None,
            companion_images=None,
            companion_hooks=SimpleNamespace(active=True),
            get_config=lambda: {},
        ),
        drafts=SimpleNamespace(),
    )
    fake_pub.context.companion_actions = fake_pub.actions.actions
    fake_pub.context.companion_images = fake_pub.service.images

    notif = HostQzoneNotifications(fake_pub)
    notif._active = True
    fake_pub.service.sources.external_source_policies["qzone_notice"] = notif

    # __call__ must NOT raise AttributeError on payload=None or list
    ev = SimpleNamespace(get_extra=lambda _k: object())
    assert notif(ev, {"namespace": "qzone_notice", "source_id": "s1", "payload": None}, {}) is False
    assert notif(ev, {"namespace": "qzone_notice", "source_id": "s1", "payload": []}, {}) is False

    # _targets returns manage_group + admin_uins cleanly
    assert notif._targets(scheduled=False) == notif._targets(scheduled=True)
    assert notif._targets()[0] == ("88888", "88888", True)

    # _presentation: revoked permission inside materialize returns None (NOT swallowed into plain fallback!)
    class _FakeDB:
        class _Ctx:
            async def __aenter__(self):
                return object()

            async def __aexit__(self, *args):
                return False

        def get_db(self):
            return self._Ctx()

    notif.database = _FakeDB()
    notif._artifact = AsyncMock(
        return_value={
            "content": "hello",
            "media": [{"ref": 1}],
            "record": object(),
            "display_id": 7,
        }
    )
    stored = SimpleNamespace(owned_path=str(img_file), sha256=img_sha)
    fake_pub.drafts._media_asset = AsyncMock(return_value=(None, None, stored))

    perm_calls = {"n": 0}

    async def perm_revoked_in_materialize():
        perm_calls["n"] += 1
        return perm_calls["n"] == 1  # True before materialize, False inside materialize

    res_revoked = await notif._presentation(
        ev,
        {"artifact": {"kind": "draft", "id": "d1", "revision": 1}, "title": "t"},
        perm_revoked_in_materialize,
    )
    assert res_revoked is None

    # _presentation: card render error while still permitted logs warning & returns (path, sha256) tuples
    async def broken_action_resource(*_a, **_kw):
        raise RuntimeError("pil failed")

    notif.images.action_resource = broken_action_resource
    with caplog.at_level(logging.WARNING):
        res_fallback = await notif._presentation(
            ev,
            {"artifact": {"kind": "draft", "id": "d1", "revision": 1}, "title": "t"},
            AsyncMock(return_value=True),
        )
    assert res_fallback["card"] is None
    assert res_fallback["images"] == [(img_file, img_sha)]
    assert any("notice card render failed" in r.getMessage() for r in caplog.records)

    # Group failover on PlatformSendBlocked (platform_send_blocked) continues to admin_uins!
    sent_targets = []

    async def fake_prepare(_ns, *, group_id, target_id, **_kw):
        return SimpleNamespace(
            group_id=group_id,
            target_id=target_id,
            get_extra=lambda k: {"_companion_prepared": object(), "_companion_configured_action": object()}.get(k),
            set_extra=lambda *_a: None,
            send=AsyncMock(
                side_effect=PlatformSendBlocked("muted in group")
                if group_id
                else None
            ),
        )

    fake_pub.context.companion_configured_actions.prepare = fake_prepare
    notif.sources._scope = lambda e: json.dumps(
        ["aiocqhttp", "p1", "123456", "group" if getattr(e, "group_id", "") else "friend", getattr(e, "target_id", "123456")]
    )
    notif.sources.observe_external_source = AsyncMock(return_value={"revision": "r1"})
    notif.sources.bind = lambda _e: _FakeDB._Ctx()

    async def fake_run(event, _prep, _ns, _req, perform, **_kw):
        sent_targets.append((event.group_id, event.target_id))
        if event.group_id:
            return {"state": "not_submitted", "reason": "platform_send_blocked"}
        return {"state": "acknowledged"}

    notif.actions.actions.run = fake_run

    class _FakeRowDB:
        class _Session:
            async def get(self, _model, _pk):
                return SimpleNamespace(
                    namespace="qzone",
                    request=json.dumps({"text": "hi", "media": []}),
                    state="acknowledged",
                    receipt=json.dumps({"post_id": "p1"}),
                    created_at=1700000000,
                )

        class _Ctx:
            async def __aenter__(self):
                return _FakeRowDB._Session()

            async def __aexit__(self, *args):
                return False

        def get_db(self):
            return self._Ctx()

    notif.database = _FakeRowDB()
    origin = SimpleNamespace(get_extra=lambda _k: None)
    await notif.notify(origin, {"job_id": "j1"}, kind="publish")
    assert sent_targets == [("88888", "88888"), ("", "11111")]


# ---------------------------------------------------------------------------
# selection.py tests
# ---------------------------------------------------------------------------


def test_selection_numeric_comment_id_zero_latest_and_hyphenated_numeric_fid():
    comments = [
        {"id": "101", "parent_id": None, "author_id": "400", "text": "first 2026"},
        {"id": "205", "parent_id": None, "author_id": "500", "text": "second"},
    ]
    # Exact numeric comment_id matched via value without failing out-of-range ordinal
    assert comment_selection(comments, value="101")["comment_id"] == "101"
    assert comment_selection(comments, value="205")["comment_id"] == "205"
    # Numeric text search works when out-of-range ordinal
    assert comment_selection(comments, value="2026")["comment_id"] == "101"
    # Explicit Chinese ordinal still uses 1-based position
    assert comment_selection(comments, value="第1条")["comment_id"] == "101"
    assert comment_selection(comments, value="第2条")["comment_id"] == "205"
    # "0" and "第0条" match latest just like post_selection
    assert comment_selection(comments, value="0")["comment_id"] == "205"
    assert comment_selection(comments, value="第0条")["comment_id"] == "205"

    # <int>-<int> post_id >= 6 chars exceeding max_limit resolves as fid
    sel = post_selection("123456-7890", max_limit=100)
    assert sel.fid == "123456-7890"
    assert sel.start == 0 and sel.end == 0

    # Regular ranges and out-of-bounds ranges (including 1-1000 / 0-1000) still raise ValueError
    assert post_selection("1-5", max_limit=100).end == 5
    for bad_range in ("1~200", "1 - 200", "1-1000", "0-1000"):
        with pytest.raises(ValueError, match="exceeds configured bounds"):
            post_selection(bad_range, max_limit=100)


# ---------------------------------------------------------------------------
# participation.py tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_participation_comment_provider_id_only_uses_single_decision_stage():
    default_provider = object()
    comment_provider = object()
    seen_stages = []

    async def fake_definition(_event, _sid, _rev, *, stage, include_continuity=True):
        seen_stages.append(stage)
        if stage in {"decision", "execution"}:
            return {"provider_id": "comment_model"}, comment_provider
        return {"provider_id": "default_model"}, default_provider

    async def fake_comment(_event, _prep, _sid, _rev, *, stage, previous=()):
        return {
            "state": "acknowledged",
            "content": '{"action":"comment","comment":"nice!"}',
            "generation_binding": "fp-1",
            "decision": {"action": "comment", "reason": "ok", "comment": "nice!"},
        }

    providers = {"comment_model": comment_provider, "default_model": default_provider}
    actions = SimpleNamespace(
        drafts=SimpleNamespace(_definition=fake_definition, comment=fake_comment),
        comment=AsyncMock(return_value={"state": "acknowledged", "comment_id": "c1"}),
        like=AsyncMock(return_value={"state": "acknowledged"}),
        service=SimpleNamespace(
            configuration={
                "llm": {
                    "comment_pipeline_enabled": True,
                    "comment_provider_id": "comment_model",
                }
            },
            context=SimpleNamespace(get_provider_by_id=providers.get),
        ),
    )
    participation = HostQzoneParticipation(actions)
    outcome = await participation.run(
        object(), object(), source_id="300/p1", expected_revision="rev1"
    )
    assert outcome["state"] == "acknowledged"
    assert seen_stages == ["decision"]
    actions.comment.assert_awaited_once()
    assert actions.comment.await_args.kwargs["text"] == "nice!"


@pytest.mark.asyncio
async def test_participation_explicit_distinct_roles_runs_three_stage_pipeline():
    judge_provider = object()
    reason_provider = object()
    exec_provider = object()
    called_stages = []

    async def fake_definition(_event, _sid, _rev, *, stage, include_continuity=True):
        mapping = {
            "judgment": ("judge_model", judge_provider),
            "reasoning": ("reason_model", reason_provider),
            "execution": ("exec_model", exec_provider),
        }
        pid, prov = mapping[stage]
        return {"provider_id": pid}, prov

    async def fake_comment(_event, _prep, _sid, _rev, *, stage, previous=()):
        called_stages.append(stage)
        if stage == "judgment":
            return {
                "state": "acknowledged",
                "content": '{"action":"comment"}',
                "generation_binding": "fp-j",
                "decision": {"action": "comment", "reason": "good"},
            }
        if stage == "reasoning":
            return {
                "state": "acknowledged",
                "content": "warm plan",
                "generation_binding": "fp-r",
            }
        return {
            "state": "acknowledged",
            "content": "final comment",
            "generation_binding": "fp-e",
        }

    providers = {
        "judge_model": judge_provider,
        "reason_model": reason_provider,
        "exec_model": exec_provider,
    }
    actions = SimpleNamespace(
        drafts=SimpleNamespace(_definition=fake_definition, comment=fake_comment),
        comment=AsyncMock(return_value={"state": "acknowledged", "comment_id": "c2"}),
        like=AsyncMock(return_value={"state": "acknowledged"}),
        service=SimpleNamespace(
            configuration={
                "llm": {
                    "comment_pipeline_enabled": True,
                    "comment_judgment_provider_id": "judge_model",
                    "comment_reasoning_provider_id": "reason_model",
                    "comment_execution_provider_id": "exec_model",
                }
            },
            context=SimpleNamespace(get_provider_by_id=providers.get),
        ),
    )
    participation = HostQzoneParticipation(actions)
    outcome = await participation.run(
        object(), object(), source_id="300/p1", expected_revision="rev1"
    )
    assert outcome["state"] == "acknowledged"
    assert called_stages == ["judgment", "reasoning", "execution"]
    assert actions.comment.await_args.kwargs["text"] == "final comment"


def test_h5_detail_post_extracts_photourl_without_text():
    from astrbot.core.external_qzone.qzone_content import h5_detail_post, normalize_post

    adapted = h5_detail_post(
        {
            "data": {
                "cell_id": {"cellid": "pic-only-1"},
                "cell_comm": {"appid": 311, "time": 1700000000, "ugckey": "300_311_pic-only-1_"},
                "cell_pic": {
                    "picdata": [
                        {
                            "photourl": {
                                "1": {"url": "https://images.invalid/thumb.jpg"},
                                "0": {"url": "https://images.invalid/orig.jpg"},
                            }
                        }
                    ]
                },
            }
        },
        author_id="300",
        fid="pic-only-1",
    )
    normalized = normalize_post(adapted, author_id="300", fid="pic-only-1")
    assert [asset["uri"] for asset in normalized["assets"]] == [
        "https://images.invalid/orig.jpg"
    ]
