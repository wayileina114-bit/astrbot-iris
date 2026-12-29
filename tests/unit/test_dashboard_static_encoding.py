"""Tests for dashboard static gzip encoding."""

import gzip

from pathlib import Path

from astrbot.dashboard.static_encoding import (
    CACHE_MISS,
    GzipStaticCache,
    accepts_gzip,
    build_static_etag,
    etag_matches,
    gzip_static_body,
    is_compressible_media_type,
    with_gzip_headers,
)


def test_accepts_gzip_only_when_explicitly_allowed():
    assert accepts_gzip("gzip")
    assert accepts_gzip("br, gzip, deflate")
    assert accepts_gzip("gzip;q=0.8")
    assert not accepts_gzip(None)
    assert not accepts_gzip("")
    assert not accepts_gzip("br")
    assert not accepts_gzip("gzip;q=0")
    assert not accepts_gzip("identity")


def test_only_js_css_and_html_are_compressible():
    assert is_compressible_media_type("text/javascript")
    assert is_compressible_media_type("text/javascript; charset=utf-8")
    assert is_compressible_media_type("application/javascript")
    assert is_compressible_media_type("text/css")
    assert is_compressible_media_type("text/html")
    assert not is_compressible_media_type("font/woff2")
    assert not is_compressible_media_type("image/png")
    assert not is_compressible_media_type("image/svg+xml")
    assert not is_compressible_media_type("text/event-stream")
    assert not is_compressible_media_type("application/json")
    assert not is_compressible_media_type(None)


def test_gzip_static_body_shrinks_text_and_skips_tiny_payloads():
    raw = b"function boot(){return 'dashboard';}" * 80
    compressed = gzip_static_body(raw)
    assert compressed is not None
    assert len(compressed) < len(raw)
    assert gzip.decompress(compressed) == raw
    assert gzip_static_body(b"tiny") is None


def test_gzip_headers_keep_cache_control():
    headers = with_gzip_headers({"Cache-Control": "no-cache", "Vary": "Origin"})
    assert headers["Cache-Control"] == "no-cache"
    assert headers["Content-Encoding"] == "gzip"
    assert headers["Vary"] == "Origin, Accept-Encoding"


def test_etag_and_cache_revalidation_and_invalidation():
    etag = build_static_etag(2048, 123456789, gzip_encoded=True)
    assert etag.startswith('W/"')
    assert etag_matches(etag, etag)
    assert etag_matches(etag.removeprefix("W/"), etag)
    assert etag_matches(f'"other", {etag}', etag)
    assert etag_matches("*", etag)
    assert not etag_matches('"different"', etag)
    assert not etag_matches(None, etag)

    cache = GzipStaticCache(max_entries=2, max_total_bytes=1024, max_file_bytes=512)
    p1 = Path("/tmp/a.js")
    p2 = Path("/tmp/b.js")
    p3 = Path("/tmp/c.js")
    assert cache.get(p1, 100, 1) is CACHE_MISS
    cache.put(p1, 100, 1, b"x" * 200)
    assert cache.get(p1, 100, 1) == b"x" * 200
    # Changed mtime invalidates lookup automatically
    assert cache.get(p1, 100, 2) is CACHE_MISS
    # LRU eviction on max_entries
    cache.put(p2, 100, 1, b"y" * 200)
    cache.put(p3, 100, 1, b"z" * 200)
    assert cache.get(p1, 100, 1) is CACHE_MISS
    assert cache.get(p2, 100, 1) == b"y" * 200
    assert cache.get(p3, 100, 1) == b"z" * 200


def test_static_files_router_serves_gzip_etag_and_304(tmp_path: Path):
    import asyncio
    import httpx
    from fastapi import FastAPI
    from astrbot.dashboard.api import static_files

    static_dir = tmp_path / "dist"
    assets_dir = static_dir / "assets"
    assets_dir.mkdir(parents=True)
    index_file = static_dir / "index.html"
    js_file = assets_dir / "bundle-abc123.js"
    index_file.write_text("<!doctype html>" + ("<!--pad-->" * 160), encoding="utf-8")
    js_file.write_text("export const x = 'hello dashboard';\n" * 80, encoding="utf-8")

    app = FastAPI()
    app.state.dashboard_static_folder = str(static_dir)
    app.include_router(static_files.router)
    static_files._gzip_cache.clear()

    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r1 = await client.get("/assets/bundle-abc123.js", headers={"Accept-Encoding": "gzip"})
            assert r1.status_code == 200
            assert r1.headers["content-encoding"] == "gzip"
            assert r1.headers["cache-control"] == "no-cache"
            etag1 = r1.headers.get("etag")
            assert etag1 and etag1.startswith('W/"')

            # Warm revalidation returns 304 Not Modified with empty body
            r2 = await client.get(
                "/assets/bundle-abc123.js",
                headers={"Accept-Encoding": "gzip", "If-None-Match": etag1},
            )
            assert r2.status_code == 304
            assert r2.content == b""
            assert r2.headers["cache-control"] == "no-cache"
            assert r2.headers["etag"] == etag1

            # Updating file on disk invalidates cache & ETag immediately
            js_file.write_text("export const x = 'updated dashboard payload!';\n" * 85, encoding="utf-8")
            r3 = await client.get(
                "/assets/bundle-abc123.js",
                headers={"Accept-Encoding": "gzip", "If-None-Match": etag1},
            )
            assert r3.status_code == 200
            assert "updated dashboard payload!" in r3.text
            assert r3.headers["etag"] != etag1

            # Entry HTML keeps no-store and never short-circuits to 304
            idx1 = await client.get("/", headers={"Accept-Encoding": "gzip"})
            assert idx1.status_code == 200
            assert idx1.headers["cache-control"] == "no-store"
            idx_etag = idx1.headers.get("etag", "*")
            idx2 = await client.get("/", headers={"Accept-Encoding": "gzip", "If-None-Match": idx_etag})
            assert idx2.status_code == 200
            assert idx2.headers["cache-control"] == "no-store"

            # Uncompressed and Range requests on compressible assets still carry Vary: Accept-Encoding
            r_id = await client.get("/assets/bundle-abc123.js", headers={"Accept-Encoding": "identity"})
            assert r_id.status_code == 200
            assert "accept-encoding" in r_id.headers.get("vary", "").lower()
            assert "content-encoding" not in r_id.headers
            r_rng = await client.get(
                "/assets/bundle-abc123.js",
                headers={"Accept-Encoding": "gzip", "Range": "bytes=0-15"},
            )
            assert r_rng.status_code == 206
            assert "accept-encoding" in r_rng.headers.get("vary", "").lower()

            # Cold-cache If-None-Match returns 304 without re-reading/re-gzipping from disk
            from unittest.mock import patch

            static_files._gzip_cache.clear()
            with patch.object(
                static_files,
                "_read_gzip_snapshot",
                side_effect=AssertionError("should not read or gzip on 304"),
            ):
                r_cold_304 = await client.get(
                    "/assets/bundle-abc123.js",
                    headers={"Accept-Encoding": "gzip", "If-None-Match": r3.headers["etag"]},
                )
            assert r_cold_304.status_code == 304
            assert r_cold_304.content == b""
            assert "content-encoding" not in r_cold_304.headers
            assert "accept-encoding" in r_cold_304.headers.get("vary", "").lower()

            # Concurrent deletion between stat() and open() returns clean 404 instead of 500
            static_files._gzip_cache.clear()
            with patch.object(static_files, "_read_gzip_snapshot", return_value=None):
                r_gone = await client.get(
                    "/assets/bundle-abc123.js",
                    headers={"Accept-Encoding": "gzip"},
                )
            assert r_gone.status_code == 404

    asyncio.run(_run())


def test_static_files_full_matrix_with_production_gzip_middleware(tmp_path: Path):
    """F13 complete response matrix including production GZipMiddleware(minimum_size=1024)."""
    import asyncio
    import hashlib
    from unittest.mock import patch

    import httpx
    from fastapi import FastAPI
    from starlette.middleware.gzip import GZipMiddleware

    from astrbot.dashboard.api import static_files
    from astrbot.dashboard.static_encoding import GzipStaticCache

    static_dir = tmp_path / "dist"
    assets_dir = static_dir / "assets"
    assets_dir.mkdir(parents=True)

    # 1. Normal compressible JS (>1024B)
    normal_js = assets_dir / "app-normal.js"
    normal_body = "export const message = 'astrbot static delivery matrix';\n" * 80
    normal_js.write_text(normal_body, encoding="utf-8", newline="\n")

    # 2. Small compressible JS (<1024B)
    small_js = assets_dir / "tiny.js"
    small_body = "export const tiny = 1;\n"
    small_js.write_text(small_body, encoding="utf-8", newline="\n")

    # 3. Non-shrinking file (>=1024B high-entropy payload where gzip_static_body -> None)
    incompressible_js = assets_dir / "incompressible.js"
    raw_entropy = b"".join(
        hashlib.sha256(f"blk-{i}".encode()).digest() for i in range(64)
    )
    incompressible_js.write_bytes(raw_entropy)
    assert gzip_static_body(raw_entropy) is None

    # 4. >4MB cap test file (simulated with a smaller cache max_file_bytes cap)
    large_js = assets_dir / "large.js"
    large_body = ("// " + ("0123456789abcdef" * 8) + "\n") * 500
    large_js.write_text(large_body, encoding="utf-8", newline="\n")

    # 5. Entry HTML (no-store)
    index_html = static_dir / "index.html"
    index_body = "<!doctype html><html><body>" + ("<p>astrbot</p>" * 120) + "</body></html>"
    index_html.write_text(index_body, encoding="utf-8", newline="\n")

    app = FastAPI()
    app.add_middleware(GZipMiddleware, minimum_size=1024)
    app.state.dashboard_static_folder = str(static_dir)
    app.include_router(static_files.router)
    static_files._gzip_cache.clear()

    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # Scenario 1: Normal GET with GZipMiddleware -> single gzip (0 double compression!)
            r_get = await client.get("/assets/app-normal.js", headers={"Accept-Encoding": "gzip"})
            assert r_get.status_code == 200
            assert r_get.headers.get("content-encoding") == "gzip"
            assert r_get.text == normal_body
            assert "accept-encoding" in r_get.headers.get("vary", "").lower()
            etag_normal = r_get.headers["etag"]
            assert etag_normal.endswith('-gzip"')

            # Scenario 2: Warm conditional 304 -> 0 reads / 0 compressions
            with patch.object(
                static_files,
                "_read_gzip_snapshot",
                side_effect=AssertionError("warm 304 must not read or compress"),
            ):
                r_warm_304 = await client.get(
                    "/assets/app-normal.js",
                    headers={"Accept-Encoding": "gzip", "If-None-Match": etag_normal},
                )
            assert r_warm_304.status_code == 304
            assert r_warm_304.content == b""
            assert r_warm_304.headers["etag"] == etag_normal
            assert "content-encoding" not in r_warm_304.headers

            # Scenario 3: Cold conditional 304 -> 0 reads / 0 compressions
            static_files._gzip_cache.clear()
            with patch.object(
                static_files,
                "_read_gzip_snapshot",
                side_effect=AssertionError("cold 304 must not read or compress"),
            ):
                r_cold_304 = await client.get(
                    "/assets/app-normal.js",
                    headers={"Accept-Encoding": "gzip", "If-None-Match": etag_normal},
                )
            assert r_cold_304.status_code == 304
            assert r_cold_304.content == b""
            assert "accept-encoding" in r_cold_304.headers.get("vary", "").lower()

            # Scenario 4: Range 206 -> uncompressed slice + Vary: Accept-Encoding
            r_range = await client.get(
                "/assets/app-normal.js",
                headers={"Accept-Encoding": "gzip", "Range": "bytes=0-23"},
            )
            assert r_range.status_code == 206
            assert r_range.content == normal_body.encode("utf-8")[:24]
            assert "content-encoding" not in r_range.headers
            assert "accept-encoding" in r_range.headers.get("vary", "").lower()

            # Scenario 5: Identity 200 -> uncompressed + Vary: Accept-Encoding
            r_identity = await client.get(
                "/assets/app-normal.js",
                headers={"Accept-Encoding": "identity"},
            )
            assert r_identity.status_code == 200
            assert r_identity.text == normal_body
            assert "content-encoding" not in r_identity.headers
            assert "accept-encoding" in r_identity.headers.get("vary", "").lower()

            # Scenario 6: <1024B small file -> uncompressed 200 (not gzipped)
            r_small = await client.get(
                "/assets/tiny.js",
                headers={"Accept-Encoding": "gzip"},
            )
            assert r_small.status_code == 200
            assert r_small.text == small_body
            assert "content-encoding" not in r_small.headers
            assert "accept-encoding" in r_small.headers.get("vary", "").lower()

            # Scenario 7: compressed is None (non-shrinking file) + cached None MUST NOT 304 on -gzip ETag
            r_incomp1 = await client.get(
                "/assets/incompressible.js",
                headers={"Accept-Encoding": "gzip"},
            )
            assert r_incomp1.status_code == 200
            assert r_incomp1.content == raw_entropy
            assert "accept-encoding" in r_incomp1.headers.get("vary", "").lower()
            assert not r_incomp1.headers["etag"].endswith('-gzip"')
            # Verify None was cached for incompressible_js
            st_inc = incompressible_js.stat()
            assert static_files._gzip_cache.get(incompressible_js, st_inc.st_size, st_inc.st_mtime_ns) is None
            forged_gzip_etag = build_static_etag(st_inc.st_size, st_inc.st_mtime_ns, gzip_encoded=True)
            r_incomp_if_none = await client.get(
                "/assets/incompressible.js",
                headers={"Accept-Encoding": "gzip", "If-None-Match": forged_gzip_etag},
            )
            assert r_incomp_if_none.status_code == 200
            assert r_incomp_if_none.content == raw_entropy
            assert "accept-encoding" in r_incomp_if_none.headers.get("vary", "").lower()
            assert not r_incomp_if_none.headers["etag"].endswith('-gzip"')
            # Direct static_files router (without outer GZipMiddleware) emits raw non-gzip headers cleanly.
            raw_app = FastAPI()
            raw_app.state.dashboard_static_folder = str(static_dir)
            raw_app.include_router(static_files.router)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=raw_app), base_url="http://testserver"
            ) as raw_client:
                r_raw_incomp = await raw_client.get(
                    "/assets/incompressible.js",
                    headers={"Accept-Encoding": "gzip", "If-None-Match": forged_gzip_etag},
                )
            assert r_raw_incomp.status_code == 200
            assert r_raw_incomp.content == raw_entropy
            assert "content-encoding" not in r_raw_incomp.headers
            assert "accept-encoding" in r_raw_incomp.headers.get("vary", "").lower()
            assert not r_raw_incomp.headers["etag"].endswith('-gzip"')

            # Scenario 8: >max_file_bytes cap (e.g. >4MB default; verified via 100B cache cap) -> still serves valid gzip without caching
            tiny_cap_cache = GzipStaticCache(max_entries=8, max_total_bytes=1024, max_file_bytes=100)
            with patch.object(static_files, "_gzip_cache", tiny_cap_cache):
                r_large = await client.get(
                    "/assets/large.js",
                    headers={"Accept-Encoding": "gzip"},
                )
                assert r_large.status_code == 200
                assert r_large.headers.get("content-encoding") == "gzip"
                assert r_large.text == large_body
                st_large = large_js.stat()
                assert tiny_cap_cache.get(large_js, st_large.st_size, st_large.st_mtime_ns) is CACHE_MISS

            # Scenario 9: no-store entry HTML -> never 304, single gzip (0 double compression)
            r_idx1 = await client.get("/", headers={"Accept-Encoding": "gzip"})
            assert r_idx1.status_code == 200
            assert r_idx1.headers["cache-control"] == "no-store"
            assert r_idx1.headers.get("content-encoding") == "gzip"
            assert r_idx1.text == index_body
            r_idx2 = await client.get(
                "/",
                headers={"Accept-Encoding": "gzip", "If-None-Match": r_idx1.headers["etag"]},
            )
            assert r_idx2.status_code == 200
            assert r_idx2.headers["cache-control"] == "no-store"
            assert r_idx2.text == index_body

            # Scenario 10: Concurrent file replacement invalidates cached ETag immediately
            updated_body = "export const message = 'replaced atomically on disk';\n" * 90
            normal_js.write_text(updated_body, encoding="utf-8", newline="\n")
            r_replaced = await client.get(
                "/assets/app-normal.js",
                headers={"Accept-Encoding": "gzip", "If-None-Match": etag_normal},
            )
            assert r_replaced.status_code == 200
            assert r_replaced.text == updated_body
            assert r_replaced.headers["etag"] != etag_normal

            # Scenario 11: TOCTOU deletion between stat() and open() -> clean 404
            static_files._gzip_cache.clear()
            with patch.object(static_files, "_read_gzip_snapshot", return_value=None):
                r_toctou = await client.get(
                    "/assets/app-normal.js",
                    headers={"Accept-Encoding": "gzip"},
                )
            assert r_toctou.status_code == 404

    asyncio.run(_run())


def test_static_files_content_hashed_immutable_cache_control(tmp_path: Path):
    """5B-1: Content-hashed Vite assets get immutable caching; entry HTML & unhashed stay safe."""
    import asyncio
    import httpx
    from fastapi import FastAPI
    from astrbot.dashboard.api import static_files

    static_dir = tmp_path / "dist"
    assets_dir = static_dir / "assets"
    t2i_dir = static_dir / "t2i"
    assets_dir.mkdir(parents=True)
    t2i_dir.mkdir(parents=True)

    # 1. no-store entry / version metadata
    (static_dir / "index.html").write_text(
        "<!doctype html><html><body>" + ("<p>v</p>" * 120) + "</body></html>",
        encoding="utf-8",
    )
    (assets_dir / "version").write_text("v4.27.5", encoding="utf-8")
    (assets_dir / "build-meta.json").write_text('{"build":"abc"}', encoding="utf-8")

    # 2. Content-hashed immutable assets: gzipped (>1024B), tiny (<1024B), and non-compressible
    (assets_dir / "index-BUVOa1OJ.js").write_text(
        "export const bundle = 'hashed-js-payload';\n" * 80,
        encoding="utf-8",
    )
    (assets_dir / "style-AbCd1234.css").write_text(
        ".panel { color: #123456; background: #fafafa; }\n" * 80,
        encoding="utf-8",
    )
    (assets_dir / "tiny-AbCd1234.js").write_text("export const t = 1;\n", encoding="utf-8")
    (assets_dir / "font-12345678.woff2").write_bytes(b"wOF2" + b"\x00" * 64)

    # 3. Unhashed mutable static files -> no-cache
    (static_dir / "iris.css").write_text("body { margin: 0; }\n" * 80, encoding="utf-8")
    (t2i_dir / "shiki_runtime.iife.js").write_text(
        "window.shikiRuntime = true;\n" * 80,
        encoding="utf-8",
    )

    app = FastAPI()
    app.state.dashboard_static_folder = str(static_dir)
    app.include_router(static_files.router)
    static_files._gzip_cache.clear()

    immutable = "public, max-age=31536000, immutable"

    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # no-store paths
            for path in ("/index.html", "/assets/version", "/assets/build-meta.json"):
                resp = await client.get(path, headers={"Accept-Encoding": "gzip"})
                assert resp.status_code == 200, path
                assert resp.headers["cache-control"] == "no-store", path

            # Gzipped hashed JS & CSS -> immutable
            for path in ("/assets/index-BUVOa1OJ.js", "/assets/style-AbCd1234.css"):
                resp = await client.get(path, headers={"Accept-Encoding": "gzip"})
                assert resp.status_code == 200, path
                assert resp.headers.get("content-encoding") == "gzip", path
                assert resp.headers["cache-control"] == immutable, path

            # Small (<1024B) FileResponse hashed JS -> immutable
            r_tiny = await client.get("/assets/tiny-AbCd1234.js", headers={"Accept-Encoding": "gzip"})
            assert r_tiny.status_code == 200
            assert "content-encoding" not in r_tiny.headers
            assert r_tiny.headers["cache-control"] == immutable

            # Non-compressible FileResponse hashed woff2 -> immutable
            r_font = await client.get("/assets/font-12345678.woff2", headers={"Accept-Encoding": "gzip"})
            assert r_font.status_code == 200
            assert "content-encoding" not in r_font.headers
            assert r_font.headers["cache-control"] == immutable

            # Unhashed assets -> no-cache
            for path in ("/iris.css", "/t2i/shiki_runtime.iife.js"):
                resp = await client.get(path, headers={"Accept-Encoding": "gzip"})
                assert resp.status_code == 200, path
                assert resp.headers["cache-control"] == "no-cache", path

    asyncio.run(_run())
