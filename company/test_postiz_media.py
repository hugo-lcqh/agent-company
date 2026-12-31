"""Offline unit & integration tests for Postiz multi-format media, upload streaming, Story, Carousel, and Threads.

Run with either:
  python3 -B company/test_postiz_media.py
  CREW_COMPANY_DIR=company python3 -B -m unittest discover -s company -p 'test_*.py'
"""
from __future__ import annotations

import io
import json
import os
import selectors
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

COMPANY_DIR = Path(__file__).resolve().parent
if str(COMPANY_DIR) not in sys.path:
    sys.path.insert(0, str(COMPANY_DIR))

import tools  # noqa: E402


class _FakeHTTPResponse:
    """Minimal urllib response mock supporting context manager and .read()."""

    def __init__(self, payload: object, status: int = 200) -> None:
        self._raw = json.dumps(payload).encode("utf-8") if not isinstance(payload, bytes) else payload
        self.status = status

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None


class PostizMultiFormatTestSuite(unittest.TestCase):
    def setUp(self) -> None:
        # Transport fixtures exercise already-authorized delivery. Gate coverage lives in test_upgrade.
        self.enterContext(mock.patch.object(tools,"_postiz_authorize",return_value=None))
        self.tmp_obj = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmp_obj.name)
        self.cache_path = self.tmp / "nested" / "postiz_media.json"
        self.env_file = self.tmp / "missing_postiz.env"

        self.enterContext(mock.patch.dict(os.environ, {
            "CREW_RUNS_DIR": str(self.tmp / "runs"),
            "CREW_LEDGER_DB": str(self.tmp / "runs" / "ledger.sqlite"),
            "CREW_TRUSTED_HOOKS_PATH": str(self.tmp / "runs" / "trusted_hooks.json"),
            "POSTIZ_API_URL": "https://postiz.example.com",
            "POSTIZ_API_KEY": "test-api-key",
            "POSTIZ_ENV_FILE": str(self.env_file),
            "POSTIZ_MEDIA_CACHE": str(self.cache_path),
        }))
        os.environ.pop("CREW_WORKER", None)

        self._had_httpx = "httpx" in sys.modules
        self._saved_httpx = sys.modules.get("httpx")
        sys.modules["httpx"] = None  # Simulate environments without httpx

    def tearDown(self) -> None:
        if self._had_httpx:
            sys.modules["httpx"] = self._saved_httpx
        else:
            sys.modules.pop("httpx", None)
        self.tmp_obj.cleanup()

    def _write_cache(self, mapping: dict[str, str]) -> None:
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.cache_path.write_text(json.dumps(mapping), encoding="utf-8")

    def _mock_postiz_http(
        self,
        *,
        channels: list[dict[str, object]] | None = None,
        posts: list[dict[str, object]] | None = None,
        post_response: object = None,
    ):
        """Return (recorded_requests, fake_urlopen) dispatching integrations, GET /posts, and POST /posts."""
        recorded: list[dict[str, object]] = []
        channels = channels or []
        posts = posts or []
        post_response = post_response if post_response is not None else [{"postId": "p-new-1"}]

        def fake_urlopen(req, timeout=None):
            method = req.get_method()
            url = req.full_url
            raw_data = req.data
            if raw_data is not None and hasattr(raw_data, "read"):
                chunks = []
                while chunk := raw_data.read(8192):
                    chunks.append(chunk)
                body_bytes = b"".join(chunks)
            else:
                body_bytes = raw_data
            body_json = json.loads(body_bytes.decode("utf-8")) if body_bytes else None
            recorded.append({"method": method, "url": url, "timeout": timeout, "body": body_json})

            if url.endswith("/integrations") and method == "GET":
                return _FakeHTTPResponse(channels)
            if "/posts?" in url and method == "GET":
                return _FakeHTTPResponse({"posts": posts})
            if url.endswith("/posts") and method == "POST":
                return _FakeHTTPResponse(post_response, status=201)
            raise AssertionError(f"Unexpected request: {method} {url}")

        return recorded, fake_urlopen

    # ── Group 1: Legacy compatibility ─────────────────────────────────────────

    def test_01_legacy_compatibility(self) -> None:
        img = self.tmp / "a.png"
        img.write_bytes(b"\x89PNG fake")
        seen: dict[str, object] = {}

        def fake_upload(req, timeout=None):
            seen["body"] = b"".join(iter(req.data))
            seen["ctype"] = req.headers["Content-type"]
            seen["clen"] = req.headers["Content-length"]
            return _FakeHTTPResponse({"id": "m1", "path": "https://cdn/m1.png"})

        with mock.patch.object(urllib.request, "urlopen", side_effect=fake_upload):
            r = tools.upload_postiz_asset(str(img))
        self.assertEqual(r["status"], "success")
        self.assertEqual(r["path"], "https://cdn/m1.png")
        self.assertIn(b'filename="a.png"', seen["body"])
        self.assertIn(b"\x89PNG fake", seen["body"])
        self.assertTrue(str(seen["ctype"]).startswith("multipart/form-data; boundary="))
        self.assertEqual(int(seen["clen"]), len(seen["body"]))
        self.assertEqual(json.loads(self.cache_path.read_text(encoding="utf-8")), {"m1": "https://cdn/m1.png"})

        # _media_objs legacy behavior
        self.assertEqual(tools._media_objs(["m1"]), [{"id": "m1", "path": "https://cdn/m1.png"}])
        self.assertEqual(tools._media_objs([{"id": "x", "path": "p"}]), [{"id": "x", "path": "p"}])
        self.assertEqual(tools._media_objs(None), [])
        self.assertEqual(tools._media_objs([]), [])
        for bad in (["unknown"], [{"id": "x"}]):
            with self.assertRaises(ValueError):
                tools._media_objs(bad)

        # Placeholder warning & dry-run positional call
        os.environ["POSTIZ_API_KEY"] = "postiz-api-key-placeholder"
        warn_up = tools.upload_postiz_asset(str(img))
        self.assertEqual(warn_up["status"], "warning")
        self.assertEqual(warn_up["id"], "mock-a")

        pub_warn = tools.publish_to_postiz("ch", "hi", "2026-11-01T08:00:00+07:00", ["m1"], "schedule")
        self.assertEqual(pub_warn["status"], "warning")
        self.assertTrue(pub_warn["dry_run"])
        self.assertEqual(pub_warn["scheduled_at_utc"], "2026-11-01T01:00:00.000Z")
        self.assertEqual(
            pub_warn["payload_preview"]["posts"][0]["value"][0]["image"],
            [{"id": "m1", "path": "https://cdn/m1.png"}],
        )
        self.assertEqual(
            tools.publish_to_postiz("ch", "hi", "2026-11-01T08:00:00+07:00", ["unknown"])["status"],
            "error",
        )

        # Default post_type='draft' with real key on legacy channel
        os.environ["POSTIZ_API_KEY"] = "test-api-key"
        recorded, fake_urlopen = self._mock_postiz_http(
            channels=[{"id": "ch-li", "name": "LI", "providerIdentifier": "linkedin"}]
        )
        with mock.patch.object(urllib.request, "urlopen", side_effect=fake_urlopen):
            res = tools.publish_to_postiz("ch-li", "Hello", "2026-11-01T08:00:00+07:00")
        self.assertEqual(res["status"], "success")
        self.assertEqual(res["post_type"], "draft")
        self.assertEqual(recorded[1]["body"]["type"], "draft")
        self.assertEqual(recorded[1]["body"]["date"], "2026-11-01T01:00:00.000Z")

    # ── Group 2: Streaming multipart & Video MIME ─────────────────────────────

    def test_02_streaming_multipart_and_video_mime(self) -> None:
        mime_cases = [
            ("clip.mp4", "video/mp4"),
            ("CLIP.MP4", "video/mp4"),
            ("reel.mov", "video/quicktime"),
            ("REEL.MOV", "video/quicktime"),
            ("demo.webm", "video/webm"),
            ("banner.svg", "image/svg+xml"),
            ("photo.webp", "image/webp"),
        ]
        for idx, (fname, expected_mime) in enumerate(mime_cases):
            f = self.tmp / fname
            f.write_bytes(b"VIDDATA" + bytes([idx]))
            captured: dict[str, object] = {}

            def fake_urlopen(req, timeout=None, _idx=idx, _fname=fname):
                captured["timeout"] = timeout
                captured["body"] = b"".join(iter(req.data))
                return _FakeHTTPResponse({"id": f"v{_idx}", "path": f"https://cdn/{_fname}"})

            with mock.patch.object(urllib.request, "urlopen", side_effect=fake_urlopen):
                res = tools.upload_postiz_asset(str(f))
            self.assertEqual(res["status"], "success", res)
            self.assertEqual(res["mime_type"], expected_mime)
            self.assertEqual(captured["timeout"], 300.0)
            self.assertIn(f"Content-Type: {expected_mime}\r\n".encode("utf-8"), captured["body"])

        # Large file (> 64 KiB) proving streaming without Path.read_bytes & chunk size <= 64 KiB
        big_file = self.tmp / "large.mp4"
        payload_bytes = (b"0123456789abcdef" * 12500)  # 200,000 bytes
        big_file.write_bytes(payload_bytes)
        stream_stats: dict[str, object] = {}

        def fake_stream_urlopen(req, timeout=None):
            stream_stats["timeout"] = timeout
            stream_stats["clen"] = int(req.headers["Content-length"])
            stream_stats["ctype"] = req.headers["Content-type"]
            chunks = []
            while chunk := req.data.read(1024 * 1024):
                self.assertLessEqual(len(chunk), 65536)
                chunks.append(chunk)
            stream_stats["body"] = b"".join(chunks)
            return _FakeHTTPResponse({"id": "vid-big", "path": "https://cdn/large.mp4"})

        with (
            mock.patch.object(Path, "read_bytes", side_effect=AssertionError("read_bytes must not be called")),
            mock.patch.object(urllib.request, "urlopen", side_effect=fake_stream_urlopen),
        ):
            res_big = tools.upload_postiz_asset(str(big_file), timeout_sec=120)

        self.assertEqual(res_big["status"], "success")
        self.assertEqual(stream_stats["timeout"], 120.0)
        body = stream_stats["body"]
        self.assertEqual(len(body), stream_stats["clen"])
        boundary = str(stream_stats["ctype"]).split("boundary=", 1)[1].encode("utf-8")
        self.assertTrue(body.startswith(b"--" + boundary + b"\r\n"))
        self.assertTrue(body.endswith(b"\r\n--" + boundary + b"--\r\n"))
        self.assertIn(payload_bytes, body)

    # ── Group 3: Upload errors & Header safety ────────────────────────────────

    def test_03_upload_errors_header_safety_and_fd_cleanup(self) -> None:
        # Missing file and directory
        self.assertEqual(tools.upload_postiz_asset(str(self.tmp / "nope.mp4"))["status"], "error")
        self.assertEqual(tools.upload_postiz_asset(str(self.tmp))["status"], "error")

        # 0-byte file
        empty = self.tmp / "empty.mp4"
        empty.write_bytes(b"")
        r_empty = tools.upload_postiz_asset(str(empty))
        self.assertEqual(r_empty["status"], "error")
        self.assertIn("empty", r_empty["error"].lower())

        # Invalid timeout_sec values
        valid_file = self.tmp / "ok.mp4"
        valid_file.write_bytes(b"abc")
        for bad_t in (0, -5, True, False, float("nan"), float("inf"), float("-inf"), "30", 10**400):
            res_t = tools.upload_postiz_asset(str(valid_file), timeout_sec=bad_t)  # type: ignore[arg-type]
            self.assertEqual(res_t["status"], "error", f"timeout={bad_t!r} should fail")

        # Filename sanitization (direct + upload header check)
        self.assertEqual(
            tools._sanitize_multipart_filename('bad\r\n"name"\\x\x00.mp4'),
            'bad\\"name\\"\\\\x.mp4',
        )
        tricky_file = self.tmp / 'clip"quoted"\\test.mp4'
        tricky_file.write_bytes(b"video")
        seen_header: dict[str, bytes] = {}

        def fake_hdr(req, timeout=None):
            seen_header["head"] = req.data.read(512)
            while req.data.read(65536):
                pass
            return _FakeHTTPResponse({"id": "vq", "path": "https://cdn/vq.mp4"})

        with mock.patch.object(urllib.request, "urlopen", side_effect=fake_hdr):
            r_tricky = tools.upload_postiz_asset(str(tricky_file))
        self.assertEqual(r_tricky["status"], "success")
        self.assertIn(b'filename="clip\\"quoted\\"\\\\test.mp4"', seen_header["head"])

        # Mid-stream truncation triggers OSError and closes FD
        opened_streams: list[tools._MultipartFileStream] = []
        orig_enter = tools._MultipartFileStream.__enter__

        def spy_enter(self_stream):
            opened_streams.append(self_stream)
            return orig_enter(self_stream)

        def truncating_urlopen(req, timeout=None):
            req.data.read(32)
            # Truncate file while stream is open before reading file body
            valid_file.write_bytes(b"a")
            while req.data.read(65536):
                pass
            return _FakeHTTPResponse({"id": "never", "path": "never"})

        with (
            mock.patch.object(tools._MultipartFileStream, "__enter__", spy_enter),
            mock.patch.object(urllib.request, "urlopen", side_effect=truncating_urlopen),
        ):
            r_trunc = tools.upload_postiz_asset(str(valid_file))
        # Delivery reads its private copy. Changing the original cannot alter that copy.
        self.assertEqual(r_trunc["status"], "success")
        valid_file.write_bytes(b"abc")
        with tools._MultipartFileStream(valid_file, "test", "video/mp4") as stream:
            valid_file.write_bytes(b"a")
            with self.assertRaises(OSError):
                stream.snapshot()
        self.assertTrue(opened_streams and opened_streams[-1]._fp is None)

        # HTTPError preserves status_code, closes FD, and redacts API key
        valid_file.write_bytes(b"abc")

        def http_err_urlopen(req, timeout=None):
            raise urllib.error.HTTPError(
                req.full_url,
                413,
                "Payload Too Large",
                {},
                io.BytesIO(b"Rejected key test-api-key"),
            )

        with (
            mock.patch.object(tools._MultipartFileStream, "__enter__", spy_enter),
            mock.patch.object(urllib.request, "urlopen", side_effect=http_err_urlopen),
        ):
            r_http = tools.upload_postiz_asset(str(valid_file))
        self.assertEqual(r_http["status"], "error")
        self.assertEqual(r_http["status_code"], 413)
        self.assertNotIn("test-api-key", r_http["error"])
        self.assertTrue(opened_streams[-1]._fp is None)

        # Timeout error closes FD
        def timeout_urlopen(req, timeout=None):
            raise TimeoutError("timed out")

        with (
            mock.patch.object(tools._MultipartFileStream, "__enter__", spy_enter),
            mock.patch.object(urllib.request, "urlopen", side_effect=timeout_urlopen),
        ):
            r_to = tools.upload_postiz_asset(str(valid_file))
        self.assertEqual(r_to["status"], "error")
        self.assertTrue(opened_streams[-1]._fp is None)

        # Missing id/path in JSON response must not stringify None
        for bad_json in ({}, {"id": None, "path": None}, {"id": "", "path": ""}, ["not-a-dict"]):
            with mock.patch.object(
                urllib.request,
                "urlopen",
                side_effect=lambda req, timeout=None, _b=bad_json: _FakeHTTPResponse(_b),
            ):
                r_bad = tools.upload_postiz_asset(str(valid_file))
            self.assertEqual(r_bad["status"], "error")
            self.assertNotIn("None", str(r_bad.get("id", "")))

        # Cache write failure returns error WITH real id & path, and preserves existing cache
        self._write_cache({"existing": "https://cdn/existing.png"})
        with (
            mock.patch.object(
                urllib.request,
                "urlopen",
                side_effect=lambda req, timeout=None: _FakeHTTPResponse({"id": "v-new", "path": "https://cdn/v-new.mp4"}),
            ),
            mock.patch.object(tools, "_write_media_cache_atomic", side_effect=OSError("disk full")),
        ):
            r_cwrite = tools.upload_postiz_asset(str(valid_file))
        self.assertEqual(r_cwrite["status"], "error")
        self.assertEqual(r_cwrite["id"], "v-new")
        self.assertEqual(r_cwrite["path"], "https://cdn/v-new.mp4")
        self.assertEqual(
            json.loads(self.cache_path.read_text(encoding="utf-8")),
            {"existing": "https://cdn/existing.png"},
        )

    # ── Group 4: Media metadata & thumbnailTimestamp ──────────────────────────

    def test_04_media_metadata_and_thumbnail_timestamp(self) -> None:
        self._write_cache({"m1": "https://cdn/m1.mp4"})
        caller_dict = {"id": "m1", "thumbnailTimestamp": 0, "alt": "Cover"}
        caller_none_ts = {"id": "m2", "path": "https://cdn/m2.mp4", "thumbnailTimestamp": None}

        objs = tools._media_objs([caller_dict, caller_none_ts, {"id": "m3", "path": "p3", "thumbnailTimestamp": 4.5}])
        self.assertEqual(
            objs,
            [
                {"id": "m1", "path": "https://cdn/m1.mp4", "thumbnailTimestamp": 0, "alt": "Cover"},
                {"id": "m2", "path": "https://cdn/m2.mp4"},
                {"id": "m3", "path": "p3", "thumbnailTimestamp": 4.5},
            ],
        )
        # Caller dict must never be mutated
        self.assertNotIn("path", caller_dict)
        self.assertIn("thumbnailTimestamp", caller_none_ts)

        # Invalid thumbnailTimestamp values and missing cache paths
        for bad_media in (
            [{"id": "x"}],
            [{"id": "m1", "path": ""}],
            [{"id": "m1", "thumbnailTimestamp": -1}],
            [{"id": "m1", "thumbnailTimestamp": True}],
            [{"id": "m1", "thumbnailTimestamp": False}],
            [{"id": "m1", "thumbnailTimestamp": "0"}],
            [{"id": "m1", "thumbnailTimestamp": float("nan")}],
            [{"id": "m1", "thumbnailTimestamp": float("inf")}],
            [{"id": "m1", "thumbnailTimestamp": 10**400}],
            [123],
        ):
            with self.assertRaises(ValueError):
                tools._media_objs(bad_media)  # type: ignore[arg-type]

        # Propagated through publish_to_postiz, thread_items, and edit_postiz_post
        recorded, fake_urlopen = self._mock_postiz_http(
            channels=[{"id": "th-1", "name": "Threads", "providerIdentifier": "threads"}],
            posts=[
                {
                    "id": "p1",
                    "group": "g1",
                    "state": "DRAFT",
                    "publishDate": "2026-12-08T01:00:00.000Z",
                    "content": "Head",
                    "integration": {"id": "th-1", "providerIdentifier": "threads"},
                    "settings": {"__type": "threads"},
                }
            ],
        )
        with mock.patch.object(urllib.request, "urlopen", side_effect=fake_urlopen):
            pub = tools.publish_to_postiz(
                "th-1",
                "Head",
                "2026-12-08T08:00:00+07:00",
                media_ids=[{"id": "m1", "thumbnailTimestamp": 0}],
                thread_items=[{"content": "Reply", "media_ids": [{"id": "m1", "thumbnailTimestamp": 12}]}],
            )
            edt = tools.edit_postiz_post("p1", media_ids=[{"id": "m1", "thumbnailTimestamp": 0}])
        self.assertEqual(pub["status"], "success")
        self.assertEqual(edt["status"], "success")
        self.assertEqual(recorded[1]["body"]["posts"][0]["value"][0]["image"][0]["thumbnailTimestamp"], 0)
        self.assertEqual(recorded[1]["body"]["posts"][0]["value"][1]["image"][0]["thumbnailTimestamp"], 12)
        self.assertEqual(recorded[3]["body"]["posts"][0]["value"][0]["image"][0]["thumbnailTimestamp"], 0)

        # Corrupt cache raises ValueError instead of silently ignoring
        self.cache_path.write_text("{corrupt json", encoding="utf-8")
        with self.assertRaises(ValueError):
            tools._media_objs(["m1"])
        self.cache_path.write_text(json.dumps(["not", "a", "dict"]), encoding="utf-8")
        with self.assertRaises(ValueError):
            tools._media_objs(["m1"])

    # ── Group 5: Story & Channel validation ───────────────────────────────────

    def test_05_story_and_channel_validation(self) -> None:
        self._write_cache({"v1": "https://cdn/v1.mp4"})

        for provider in ("instagram", "instagram-standalone", "facebook"):
            for raw_content in ("", "   ", "Story caption"):
                recorded, fake_urlopen = self._mock_postiz_http(
                    channels=[{"id": f"ch-{provider}", "name": provider, "providerIdentifier": provider}]
                )
                with mock.patch.object(urllib.request, "urlopen", side_effect=fake_urlopen):
                    res = tools.publish_to_postiz(
                        f"ch-{provider}",
                        raw_content,
                        "2026-12-08T08:00:00+07:00",
                        media_ids=[{"id": "v1", "thumbnailTimestamp": 0}],
                        channel_post_type="story",
                    )
                self.assertEqual(res["status"], "success", res)
                post_obj = recorded[1]["body"]["posts"][0]
                self.assertEqual(post_obj["settings"]["post_type"], "story")
                expected_content = "" if not raw_content.strip() else raw_content.strip()
                self.assertEqual(post_obj["value"][0]["content"], expected_content)

        # Story without media must be blocked even with non-empty content
        for bad_media in (None, []):
            res_no_media = tools.publish_to_postiz(
                "ch-ig",
                "Has caption",
                "2026-12-08T08:00:00+07:00",
                media_ids=bad_media,
                channel_post_type="story",
            )
            self.assertEqual(res_no_media["status"], "error")

        # Story blocked on unsupported providers before POST /posts
        for bad_provider in ("threads", "linkedin", "linkedin-page"):
            recorded, fake_urlopen = self._mock_postiz_http(
                channels=[{"id": "ch-bad", "name": bad_provider, "providerIdentifier": bad_provider}]
            )
            with mock.patch.object(urllib.request, "urlopen", side_effect=fake_urlopen):
                res_bad = tools.publish_to_postiz(
                    "ch-bad",
                    "",
                    "2026-12-08T08:00:00+07:00",
                    media_ids=["v1"],
                    channel_post_type="story",
                )
            self.assertEqual(res_bad["status"], "error")
            self.assertEqual(len(recorded), 1)  # Only GET /integrations, no POST /posts

        # Story blocked on unknown / placeholder dry-run
        os.environ["POSTIZ_API_KEY"] = "postiz-api-key-placeholder"
        self.assertEqual(
            tools.publish_to_postiz("ch-uk", "", "2026-12-08T08:00:00+07:00", ["v1"], channel_post_type="story")["status"],
            "error",
        )
        os.environ["POSTIZ_API_KEY"] = "test-api-key"

        # Invalid channel_post_type & legacy post_type="story"
        for bad_cpt in ("reel", "reels", "", 123):
            self.assertEqual(
                tools.publish_to_postiz(
                    "ch-ig", "Hi", "2026-12-08T08:00:00+07:00", ["v1"], channel_post_type=bad_cpt  # type: ignore[arg-type]
                )["status"],
                "error",
            )
        self.assertEqual(
            tools.publish_to_postiz("ch-ig", "Hi", "2026-12-08T08:00:00+07:00", ["v1"], post_type="story")["status"],
            "error",
        )

    # ── Group 6: Instagram default settings ───────────────────────────────────

    def test_06_instagram_default_settings(self) -> None:
        self._write_cache({"v1": "https://cdn/v1.mp4"})

        for ig_prov in ("instagram", "instagram-standalone"):
            recorded, fake_urlopen = self._mock_postiz_http(
                channels=[{"id": "ch-ig", "name": "IG", "providerIdentifier": ig_prov}]
            )
            with mock.patch.object(urllib.request, "urlopen", side_effect=fake_urlopen):
                r_post = tools.publish_to_postiz("ch-ig", "Reel", "2026-12-08T08:00:00+07:00", ["v1"])
                r_story = tools.publish_to_postiz("ch-ig", "", "2026-12-08T08:00:00+07:00", ["v1"], channel_post_type="story")
            self.assertEqual(r_post["status"], "success")
            self.assertEqual(r_story["status"], "success")
            self.assertEqual(
                recorded[1]["body"]["posts"][0]["settings"],
                {"__type": ig_prov, "post_type": "post", "collaborators": []},
            )
            self.assertEqual(
                recorded[3]["body"]["posts"][0]["settings"],
                {"__type": ig_prov, "post_type": "story", "collaborators": []},
            )

        for legacy_prov in ("facebook", "threads", "linkedin"):
            recorded, fake_urlopen = self._mock_postiz_http(
                channels=[{"id": "ch-leg", "name": legacy_prov, "providerIdentifier": legacy_prov}]
            )
            with mock.patch.object(urllib.request, "urlopen", side_effect=fake_urlopen):
                r = tools.publish_to_postiz("ch-leg", "Normal", "2026-12-08T08:00:00+07:00")
            self.assertEqual(r["status"], "success")
            self.assertEqual(recorded[1]["body"]["posts"][0]["settings"], {"__type": legacy_prov})

    # ── Group 7: Carousel ─────────────────────────────────────────────────────

    def test_07_carousel(self) -> None:
        self._write_cache({"m1": "https://cdn/m1.png", "v2": "https://cdn/v2.mp4"})
        recorded, fake_urlopen = self._mock_postiz_http(
            channels=[{"id": "ig-1", "name": "IG", "providerIdentifier": "instagram"}]
        )
        media_seq = [
            "m1",
            {"id": "v2", "thumbnailTimestamp": 0},
            {"id": "m3", "path": "https://cdn/m3.jpg"},
        ]
        with mock.patch.object(urllib.request, "urlopen", side_effect=fake_urlopen):
            res = tools.publish_to_postiz("ig-1", "Album", "2026-12-08T08:00:00+07:00", media_ids=media_seq)
        self.assertEqual(res["status"], "success")
        self.assertEqual(len(recorded), 2)
        self.assertEqual(
            recorded[1]["body"]["posts"][0]["value"][0]["image"],
            [
                {"id": "m1", "path": "https://cdn/m1.png"},
                {"id": "v2", "path": "https://cdn/v2.mp4", "thumbnailTimestamp": 0},
                {"id": "m3", "path": "https://cdn/m3.jpg"},
            ],
        )

        # One bad item in middle fails entire request before any API call
        with mock.patch.object(urllib.request, "urlopen", side_effect=AssertionError("should not hit network")):
            res_bad = tools.publish_to_postiz(
                "ig-1",
                "Album",
                "2026-12-08T08:00:00+07:00",
                media_ids=["m1", {"id": "v2", "thumbnailTimestamp": -3}, "m1"],
            )
        self.assertEqual(res_bad["status"], "error")

    # ── Group 8: Threads (thread_items) ───────────────────────────────────────

    def test_08_threads(self) -> None:
        self._write_cache({"m2": "https://cdn/m2.png", "v3": "https://cdn/v3.mp4"})
        recorded, fake_urlopen = self._mock_postiz_http(
            channels=[{"id": "th-1", "name": "Threads", "providerIdentifier": "threads"}]
        )
        with mock.patch.object(urllib.request, "urlopen", side_effect=fake_urlopen):
            r_single = tools.publish_to_postiz("th-1", "Single", "2026-12-08T08:00:00+07:00", thread_items=[])
            r_chain = tools.publish_to_postiz(
                "th-1",
                "Mở bài",
                "2026-12-08T08:00:00+07:00",
                thread_items=[
                    {"content": "Ý 2", "media_ids": ["m2"]},
                    {"content": "Kết", "media_ids": [{"id": "v3", "thumbnailTimestamp": 0}]},
                ],
            )
        self.assertEqual(r_single["status"], "success")
        self.assertEqual(len(recorded[1]["body"]["posts"][0]["value"]), 1)

        self.assertEqual(r_chain["status"], "success")
        chain_vals = recorded[3]["body"]["posts"][0]["value"]
        self.assertEqual(
            chain_vals,
            [
                {"content": "Mở bài", "image": []},
                {"content": "Ý 2", "image": [{"id": "m2", "path": "https://cdn/m2.png"}]},
                {"content": "Kết", "image": [{"id": "v3", "path": "https://cdn/v3.mp4", "thumbnailTimestamp": 0}]},
            ],
        )

        # Validation errors on thread_items
        bad_threads = [
            [{"content": "   "}],
            [{"content": 123}],
            ["not-a-dict"],
            [{"content": "ok", "thread_items": []}],
            [{"id": "r1", "content": "ok"}],
            [{"content": "ok", "extra": 1}],
        ]
        for bad_items in bad_threads:
            rec_bad, fake_bad = self._mock_postiz_http(
                channels=[{"id": "th-1", "name": "Threads", "providerIdentifier": "threads"}]
            )
            with mock.patch.object(urllib.request, "urlopen", side_effect=fake_bad):
                r_err = tools.publish_to_postiz(
                    "th-1", "Head", "2026-12-08T08:00:00+07:00", thread_items=bad_items  # type: ignore[arg-type]
                )
            self.assertEqual(r_err["status"], "error", f"Should fail for {bad_items!r}")
            self.assertEqual(len(rec_bad), 1)  # No POST /posts

        # Disallowed on non-threads providers and unknown dry-run
        for prov in ("instagram", "facebook", "linkedin"):
            rec_np, fake_np = self._mock_postiz_http(
                channels=[{"id": "ch-np", "name": prov, "providerIdentifier": prov}]
            )
            with mock.patch.object(urllib.request, "urlopen", side_effect=fake_np):
                r_np = tools.publish_to_postiz(
                    "ch-np", "Head", "2026-12-08T08:00:00+07:00", thread_items=[{"content": "Reply"}]
                )
            self.assertEqual(r_np["status"], "error")
            self.assertEqual(len(rec_np), 1)

        os.environ["POSTIZ_API_KEY"] = "postiz-api-key-placeholder"
        self.assertEqual(
            tools.publish_to_postiz("ch-uk", "Head", "2026-12-08T08:00:00+07:00", thread_items=[{"content": "Reply"}])["status"],
            "error",
        )

    # ── Group 9: Edit multi-format & Edit Threads ─────────────────────────────

    def test_09_edit_multiformat_and_threads(self) -> None:
        self._write_cache({"m1": "https://cdn/m1.png", "v1": "https://cdn/v1.mp4"})

        # State gating, not found, media_ids=None
        _, fake_basic = self._mock_postiz_http(
            posts=[
                {
                    "id": "pub-1",
                    "group": "g0",
                    "state": "PUBLISHED",
                    "publishDate": "2026-12-08T01:00:00.000Z",
                    "content": "Done",
                    "integration": {"id": "ig-1", "providerIdentifier": "instagram"},
                    "settings": {"__type": "instagram"},
                },
                {
                    "id": "err-1",
                    "group": "g0b",
                    "state": "ERROR",
                    "publishDate": "2026-12-08T01:00:00.000Z",
                    "content": "Err",
                    "integration": {"id": "ig-1", "providerIdentifier": "instagram"},
                    "settings": {"__type": "instagram"},
                },
            ]
        )
        self.assertEqual(tools.edit_postiz_post("pub-1", None)["status"], "error")  # type: ignore[arg-type]
        with mock.patch.object(urllib.request, "urlopen", side_effect=fake_basic):
            self.assertEqual(tools.edit_postiz_post("missing", [])["status"], "error")
            self.assertEqual(tools.edit_postiz_post("pub-1", [])["status"], "error")
            self.assertEqual(tools.edit_postiz_post("err-1", [])["status"], "error")

        # IG preserve collaborators & custom settings (dict & JSON str), content=None preserves ""
        ig_posts = [
            {
                "id": "ig-q",
                "group": "g-ig",
                "state": "QUEUE",
                "publishDate": "2026-12-08T01:00:00.000Z",
                "content": "",
                "integration": {"id": "ig-1", "providerIdentifier": "instagram"},
                "settings": json.dumps({"__type": "instagram", "post_type": "story", "collaborators": ["alice"], "share_to_feed": True}),
            },
            {
                "id": "fb-s",
                "group": "g-fb",
                "state": "DRAFT",
                "publishDate": "2026-12-08T01:00:00.000Z",
                "content": "Old FB",
                "integration": {"id": "fb-1", "providerIdentifier": "facebook"},
                "settings": {"__type": "facebook", "post_type": "story"},
            },
            {
                "id": "ig-bad-type",
                "group": "g-bad",
                "state": "DRAFT",
                "publishDate": "2026-12-08T01:00:00.000Z",
                "content": "Bad",
                "integration": {"id": "ig-1", "providerIdentifier": "instagram"},
                "settings": {"__type": "facebook"},
            },
        ]
        rec_ig, fake_ig = self._mock_postiz_http(posts=ig_posts)
        with mock.patch.object(urllib.request, "urlopen", side_effect=fake_ig):
            # Story with empty media blocked
            self.assertEqual(tools.edit_postiz_post("ig-q", [])["status"], "error")
            # Keep story, content=None preserves "", collaborators preserved
            r_ig_keep = tools.edit_postiz_post("ig-q", [{"id": "v1", "thumbnailTimestamp": 0}])
            # Switch IG story -> post and clear media
            r_ig_post = tools.edit_postiz_post("ig-q", [], content="Now feed", channel_post_type="post")
            # Switch IG back to story with whitespace content -> ""
            r_ig_story = tools.edit_postiz_post("ig-q", ["m1"], content="   ", channel_post_type="story")
            # Switch FB story -> post updates post_type so it doesn't stay stuck as story
            r_fb_post = tools.edit_postiz_post("fb-s", [], content="FB feed", channel_post_type="post")
            # Mismatched __type rejected
            r_mismatch = tools.edit_postiz_post("ig-bad-type", [])

        self.assertEqual(r_ig_keep["status"], "success")
        self.assertEqual(r_ig_post["status"], "success")
        self.assertEqual(r_ig_story["status"], "success")
        self.assertEqual(r_fb_post["status"], "success")
        self.assertEqual(r_mismatch["status"], "error")

        # Verify captured POST payloads (indices: 1=ig_keep, 3=ig_post, 5=ig_story, 7=fb_post)
        # Note first call ig-q [] failed before POST /posts, so GETs were at 0,1,3,5,7 and POSTs at 2,4,6,8
        self.assertEqual(rec_ig[2]["body"]["posts"][0]["value"][0]["content"], "")
        self.assertEqual(
            rec_ig[2]["body"]["posts"][0]["settings"],
            {"__type": "instagram", "post_type": "story", "collaborators": ["alice"], "share_to_feed": True},
        )
        self.assertEqual(rec_ig[4]["body"]["posts"][0]["settings"]["post_type"], "post")
        self.assertEqual(rec_ig[4]["body"]["posts"][0]["settings"]["collaborators"], ["alice"])
        self.assertEqual(rec_ig[6]["body"]["posts"][0]["value"][0]["content"], "")
        self.assertEqual(rec_ig[6]["body"]["posts"][0]["settings"]["post_type"], "story")
        self.assertEqual(rec_ig[8]["body"]["posts"][0]["settings"], {"__type": "facebook", "post_type": "post"})

        # Threads edit + sibling protection
        thread_posts = [
            {
                "id": "th-head",
                "group": "g-th",
                "state": "QUEUE",
                "publishDate": "2026-12-08T01:00:00.000Z",
                "content": "Head",
                "integration": {"id": "th-1", "providerIdentifier": "threads"},
                "settings": {"__type": "threads"},
            },
            {
                "id": "th-r1",
                "group": "g-th",
                "state": "QUEUE",
                "publishDate": "2026-12-08T01:00:00.000Z",
                "content": "Reply 1",
                "integration": {"id": "th-1", "providerIdentifier": "threads"},
                "settings": {"__type": "threads"},
            },
            {
                "id": "th-r2",
                "group": "g-th",
                "state": "DRAFT",
                "publishDate": "2026-12-08T01:00:00.000Z",
                "content": "Reply 2",
                "integration": {"id": "th-1", "providerIdentifier": "threads"},
                "settings": {"__type": "threads"},
            },
            {
                "id": "other-group",
                "group": "g-other",
                "state": "QUEUE",
                "publishDate": "2026-12-08T01:00:00.000Z",
                "content": "Other group",
                "integration": {"id": "th-1", "providerIdentifier": "threads"},
                "settings": {"__type": "threads"},
            },
            {
                "id": "other-integ",
                "group": "g-th",
                "state": "QUEUE",
                "publishDate": "2026-12-08T01:00:00.000Z",
                "content": "Cross-posted IG in same group",
                "integration": {"id": "ig-1", "providerIdentifier": "instagram"},
                "settings": {"__type": "instagram"},
            },
            {
                "id": "pub-in-group",
                "group": "g-pub",
                "state": "QUEUE",
                "publishDate": "2026-12-08T01:00:00.000Z",
                "content": "Head pub",
                "integration": {"id": "th-1", "providerIdentifier": "threads"},
                "settings": {"__type": "threads"},
            },
            {
                "id": "pub-reply",
                "group": "g-pub",
                "state": "PUBLISHED",
                "publishDate": "2026-12-08T01:00:00.000Z",
                "content": "Published reply",
                "integration": {"id": "th-1", "providerIdentifier": "threads"},
                "settings": {"__type": "threads"},
            },
        ]
        rec_th, fake_th = self._mock_postiz_http(posts=thread_posts)
        with mock.patch.object(urllib.request, "urlopen", side_effect=fake_th):
            # Missing sibling protection (None, [], partial)
            self.assertEqual(tools.edit_postiz_post("th-head", [])["status"], "error")
            self.assertEqual(tools.edit_postiz_post("th-head", [], thread_items=[])["status"], "error")
            self.assertEqual(
                tools.edit_postiz_post("th-head", [], thread_items=[{"id": "th-r1", "content": "R1", "media_ids": []}])["status"],
                "error",
            )
            # Duplicate reply ID, head ID, cross-group, cross-integration, published reply, missing media_ids on existing reply
            for bad_items in (
                [
                    {"id": "th-r1", "content": "R1", "media_ids": []},
                    {"id": "th-r1", "content": "R1 dup", "media_ids": []},
                    {"id": "th-r2", "content": "R2", "media_ids": []},
                ],
                [
                    {"id": "th-head", "content": "Head dup", "media_ids": []},
                    {"id": "th-r1", "content": "R1", "media_ids": []},
                    {"id": "th-r2", "content": "R2", "media_ids": []},
                ],
                [
                    {"id": "th-r1", "content": "R1", "media_ids": []},
                    {"id": "th-r2", "content": "R2", "media_ids": []},
                    {"id": "other-group", "content": "OG", "media_ids": []},
                ],
                [
                    {"id": "th-r1", "content": "R1", "media_ids": []},
                    {"id": "th-r2", "content": "R2", "media_ids": []},
                    {"id": "other-integ", "content": "OI", "media_ids": []},
                ],
                [
                    {"id": "th-r1", "content": "R1", "media_ids": []},
                    {"id": "th-r2", "content": "R2"},  # Missing media_ids on existing reply
                ],
            ):
                self.assertEqual(
                    tools.edit_postiz_post("th-head", [], thread_items=bad_items)["status"],
                    "error",
                    f"Should reject {bad_items!r}",
                )
            self.assertEqual(
                tools.edit_postiz_post(
                    "pub-in-group",
                    [],
                    thread_items=[{"id": "pub-reply", "content": "Edit", "media_ids": []}],
                )["status"],
                "error",
            )
            # Valid edit keeping all existing reply IDs + appending new reply without id
            r_th_ok = tools.edit_postiz_post(
                "th-head",
                ["m1"],
                content="Head v2",
                thread_items=[
                    {"id": "th-r1", "content": "Reply 1 v2", "media_ids": [{"id": "v1", "thumbnailTimestamp": 0}]},
                    {"id": "th-r2", "content": "Reply 2 v2", "media_ids": []},
                    {"content": "Reply 3 new"},
                ],
            )
            # Threads cannot switch to story
            r_th_story = tools.edit_postiz_post(
                "th-head",
                ["m1"],
                channel_post_type="story",
                thread_items=[
                    {"id": "th-r1", "content": "R1", "media_ids": []},
                    {"id": "th-r2", "content": "R2", "media_ids": []},
                ],
            )
        self.assertEqual(r_th_ok["status"], "success", r_th_ok)
        self.assertEqual(r_th_story["status"], "error")
        th_post_calls = [c for c in rec_th if c["method"] == "POST"]
        self.assertEqual(len(th_post_calls), 1)
        self.assertEqual(
            th_post_calls[0]["body"]["posts"][0]["value"],
            [
                {"id": "th-head", "content": "Head v2", "image": [{"id": "m1", "path": "https://cdn/m1.png"}]},
                {"id": "th-r1", "content": "Reply 1 v2", "image": [{"id": "v1", "path": "https://cdn/v1.mp4", "thumbnailTimestamp": 0}]},
                {"id": "th-r2", "content": "Reply 2 v2", "image": []},
                {"content": "Reply 3 new", "image": []},
            ],
        )

    # ── Group 10: CLI & Isolation ─────────────────────────────────────────────

    def test_redirect_handler_blocks_unsafe_origins_and_removes_credentials(self) -> None:
        handler = tools._PostizRedirectHandler()
        for target in (
            "https://attacker.example/collect", "http://postiz.example.com/collect",
            "https://postiz.example.com:444/collect", "https://postiz.example.com:0/collect",
            "//attacker.example/collect",
        ):
            for code in (301, 302, 303, 307, 308):
                for method in ("GET", "POST"):
                    with self.subTest(target=target, code=code, method=method):
                        req = urllib.request.Request("https://postiz.example.com/start", method=method)
                        req.headers.update({"aUtHoRiZaTiOn": "test-api-key", "X-API-Key": "test-api-key"})
                        req.add_unredirected_header("Authorization", "test-api-key")
                        req.add_unredirected_header("x-api-key", "test-api-key")
                        with self.assertRaisesRegex(urllib.error.HTTPError, "redirect blocked"):
                            handler.redirect_request(req, None, code, "redirect", {}, target)
                        self.assertNotIn("test-api-key", str(req.header_items()))
        for target in ("/next", "https://POSTIZ.example.com:443/next"):
            req = urllib.request.Request("https://postiz.example.com/start", headers={"Authorization": "test-api-key"})
            redirected = handler.redirect_request(req, None, 302, "redirect", {}, target)
            self.assertEqual(redirected.get_header("Authorization"), "test-api-key")

    def test_all_urllib_postiz_requests_use_secure_opener(self) -> None:
        asset = self.tmp / "video.mp4"
        asset.write_bytes(b"video")
        recorded, fake_http = self._mock_postiz_http(
            channels=[{"id": "ch", "providerIdentifier": "linkedin"}],
        )

        def fake_open(req, timeout=None):
            if req.full_url.endswith("/upload"):
                b"".join(req.data)
                return _FakeHTTPResponse({"id": "v", "path": "/v.mp4"})
            return fake_http(req, timeout)

        opener = mock.Mock()
        opener.open.side_effect = fake_open
        with mock.patch.object(urllib.request, "build_opener", return_value=opener) as builder:
            self.assertIs(urllib.request.urlopen, tools._DEFAULT_URLOPEN)
            self.assertEqual(tools.get_postiz_channels()["status"], "success")
            self.assertEqual(tools.upload_postiz_asset(str(asset))["status"], "success")
            self.assertEqual(tools.publish_to_postiz("ch", "hi", "2026-12-08T01:00:00Z")["status"], "success")
            self.assertEqual(tools._postiz_request("GET", "/posts?startDate=x"), {"posts": []})
        self.assertEqual(builder.call_count, 5)
        self.assertTrue(all(isinstance(call.args[0], tools._PostizRedirectHandler) for call in builder.call_args_list))
        self.assertEqual(len(recorded), 4)

    def test_httpx_disables_redirects_and_redacts_channel_errors(self) -> None:
        httpx = mock.MagicMock()
        client = httpx.Client.return_value.__enter__.return_value
        client.get.return_value.status_code = 403
        client.get.return_value.text = "Authorization: test-api-key; x-api-key: test-api-key"
        with mock.patch.dict(sys.modules, {"httpx": httpx}):
            result = tools.get_postiz_channels()
            self.assertEqual(result["status"], "error")
            self.assertNotIn("test-api-key", result["error"])
            self.assertIn("***", result["error"])
            httpx.Client.assert_called_with(timeout=15.0, follow_redirects=False)
            client.get.return_value.status_code = 200
            client.get.return_value.json.return_value = [{"id": "ch", "providerIdentifier": "linkedin"}]
            client.post.return_value.status_code = 201
            client.post.return_value.json.return_value = [{"postId": "p"}]
            result = tools.publish_to_postiz("ch", "hi", "2026-12-08T01:00:00Z")
            self.assertEqual(result["status"], "success")
            httpx.Client.assert_called_with(timeout=30.0, follow_redirects=False)
            client.get.side_effect = RuntimeError("test-api-key reflected")
            result = tools.get_postiz_channels()
            self.assertEqual(result["status"], "error")
            self.assertNotIn("test-api-key", result["error"])

    def test_urllib_channel_and_cache_write_errors_redact_api_key(self) -> None:
        with mock.patch.object(urllib.request, "urlopen", return_value=_FakeHTTPResponse(b"test-api-key", 403)):
            result = tools.get_postiz_channels()
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["status_code"], 403)
        self.assertNotIn("test-api-key", result["error"])
        with mock.patch.object(urllib.request, "urlopen", side_effect=OSError("test-api-key reflected")):
            result = tools.get_postiz_channels()
        self.assertEqual(result["status"], "error")
        self.assertNotIn("test-api-key", result["error"])
        asset = self.tmp / "clip.mp4"
        asset.write_bytes(b"video")
        with (
            mock.patch.object(urllib.request, "urlopen", return_value=_FakeHTTPResponse({"id": "v", "path": "/v.mp4"})),
            mock.patch.object(tools, "_write_media_cache_atomic", side_effect=OSError("test-api-key reflected")),
        ):
            result = tools.upload_postiz_asset(str(asset))
        self.assertEqual(result["status"], "error")
        self.assertEqual((result["id"], result["path"]), ("v", "/v.mp4"))
        self.assertNotIn("test-api-key", result["error"])

    def test_concurrent_uploads_keep_both_ids(self) -> None:
        self._write_cache({"existing": "/existing"})
        asset = self.tmp / "clip.mp4"
        asset.write_bytes(b"video")
        uploads_ready = threading.Barrier(2)
        lock_attempts = threading.Barrier(2)
        real_flock = tools.fcntl.flock
        real_read = tools._read_media_cache
        snapshots = []

        def fake_upload(req, timeout=None):
            b"".join(req.data)
            index = uploads_ready.wait(timeout=5)
            return _FakeHTTPResponse({"id": f"v{index}", "path": f"/v{index}"})

        def synchronized_flock(fd, operation):
            if operation == tools.fcntl.LOCK_EX:
                lock_attempts.wait(timeout=5)
            return real_flock(fd, operation)

        def read_cache(path):
            result = real_read(path)
            snapshots.append(dict(result))
            return result

        with (
            mock.patch.object(urllib.request, "urlopen", side_effect=fake_upload),
            mock.patch.object(tools.fcntl, "flock", side_effect=synchronized_flock) as locking,
            mock.patch.object(tools, "_read_media_cache", side_effect=read_cache),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            futures = [pool.submit(tools.upload_postiz_asset, str(asset)) for _ in range(2)]
            results = [future.result(timeout=10) for future in futures]
        self.assertEqual([r["status"] for r in results], ["success", "success"], results)
        self.assertEqual(real_read(self.cache_path), {"existing": "/existing", "v0": "/v0", "v1": "/v1"})
        self.assertEqual([len(snapshot) for snapshot in snapshots], [1, 2])
        self.assertEqual(locking.call_count, 4)
        self.assertTrue(Path(f"{self.cache_path}.lock").exists())

    def test_upload_cache_lock_serializes_separate_processes(self) -> None:
        self._write_cache({"existing": "/existing"})
        asset = self.tmp / "clip.mp4"
        asset.write_bytes(b"video")
        worker_code = """
import io, json, sys, urllib.request
sys.path.insert(0, sys.argv[1])
import tools
tools._postiz_authorize = lambda *args: None
asset_id = sys.argv[3]
def upload(req, timeout=None):
    b''.join(req.data)
    return io.BytesIO(json.dumps({'id': asset_id, 'path': '/' + asset_id}).encode())
urllib.request.urlopen = upload
real_flock = tools.fcntl.flock
def flock(fd, operation):
    if operation == tools.fcntl.LOCK_EX:
        print('locking', flush=True)
    return real_flock(fd, operation)
tools.fcntl.flock = flock
print(json.dumps(tools.upload_postiz_asset(sys.argv[2])), flush=True)
"""
        processes = []
        try:
            with Path(f"{self.cache_path}.lock").open("a") as lock_file:
                tools.fcntl.flock(lock_file.fileno(), tools.fcntl.LOCK_EX)
                try:
                    for asset_id in ("v0", "v1"):
                        proc = subprocess.Popen(
                            [sys.executable, "-B", "-c", worker_code, str(COMPANY_DIR), str(asset), asset_id],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                        )
                        processes.append(proc)
                        with selectors.DefaultSelector() as selector:
                            selector.register(proc.stdout, selectors.EVENT_READ)
                            self.assertTrue(selector.select(timeout=5), "Worker did not attempt cache lock")
                        self.assertEqual(proc.stdout.readline().strip(), "locking")
                    self.assertEqual(json.loads(self.cache_path.read_text()), {"existing": "/existing"})
                finally:
                    tools.fcntl.flock(lock_file.fileno(), tools.fcntl.LOCK_UN)
            for proc in processes:
                stdout, stderr = proc.communicate(timeout=10)
                self.assertEqual(proc.returncode, 0, stderr)
                self.assertEqual(json.loads(stdout)["status"], "success", stdout)
            self.assertEqual(json.loads(self.cache_path.read_text()), {"existing": "/existing", "v0": "/v0", "v1": "/v1"})
        finally:
            for proc in processes:
                if proc.poll() is None:
                    proc.kill()
                proc.communicate()

    def test_unreadable_cache_returns_structured_sanitized_errors(self) -> None:
        self._write_cache({"m1": "/m1"})
        self.cache_path.chmod(0)
        try:
            with self.assertRaisesRegex(ValueError, "media cache"):
                tools._media_objs(["m1"])
            for result in (
                tools.publish_to_postiz("ch", "hi", "2026-12-08T01:00:00Z", ["m1"]),
                tools.edit_postiz_post("p", ["m1"]),
            ):
                self.assertEqual(result["status"], "error")
                self.assertIn("media cache", result["error"])
        finally:
            self.cache_path.chmod(0o600)
        with mock.patch.object(Path, "read_text", side_effect=PermissionError("test-api-key reflected")):
            for result in (
                tools.publish_to_postiz("ch", "hi", "2026-12-08T01:00:00Z", ["m1"]),
                tools.edit_postiz_post("p", ["m1"]),
            ):
                self.assertEqual(result["status"], "error")
                self.assertNotIn("test-api-key", result["error"])
                self.assertIn("***", result["error"])

    def test_huge_thumbnail_returns_structured_errors(self) -> None:
        media = [{"id": "v", "path": "/v", "thumbnailTimestamp": 10**400}]
        for result in (
            tools.publish_to_postiz("ch", "hi", "2026-12-08T01:00:00Z", media),
            tools.edit_postiz_post("p", media),
        ):
            self.assertEqual(result["status"], "error")
            self.assertIn("thumbnailTimestamp", result["error"])

    def test_edit_rejects_invalid_string_settings(self) -> None:
        for settings in ("   ", "", "{broken", "[]", "null", '"text"', "42"):
            with self.subTest(settings=settings):
                recorded, fake_http = self._mock_postiz_http(posts=[{
                    "id": "p", "group": "g", "state": "DRAFT", "content": "hi",
                    "publishDate": "2026-12-08T01:00:00Z", "settings": settings,
                    "integration": {"id": "ch", "providerIdentifier": "instagram"},
                }])
                with mock.patch.object(urllib.request, "urlopen", side_effect=fake_http):
                    result = tools.edit_postiz_post("p", [])
                self.assertEqual(result["status"], "error")
                self.assertIn("settings", result["error"])
                self.assertEqual(len(recorded), 1)

        # Regression: thread_items with explicit {"id": None} must fail validation (not treated as new reply)
        rec_null_id, fake_null_id = self._mock_postiz_http(posts=[{
            "id": "p-th", "group": "g-th", "state": "DRAFT", "content": "head",
            "publishDate": "2026-12-08T01:00:00Z", "settings": {"__type": "threads"},
            "integration": {"id": "th-1", "providerIdentifier": "threads"},
        }])
        with mock.patch.object(urllib.request, "urlopen", side_effect=fake_null_id):
            res_null_id = tools.edit_postiz_post("p-th", [], thread_items=[{"id": None, "content": "Reply"}])  # type: ignore[list-item]
        self.assertEqual(res_null_id["status"], "error")
        self.assertEqual(len(rec_null_id), 1)

        # Regression: malformed remote settings echoing POSTIZ_API_KEY must be sanitized in error output
        os.environ["POSTIZ_API_KEY"] = "secret-echo-key-999"
        for bad_remote_settings in ({"__type": "secret-echo-key-999"}, {"post_type": ["secret-echo-key-999"]}):
            _, fake_echo = self._mock_postiz_http(posts=[{
                "id": "p-echo", "group": "g-echo", "state": "DRAFT", "content": "head",
                "publishDate": "2026-12-08T01:00:00Z", "settings": bad_remote_settings,
                "integration": {"id": "th-1", "providerIdentifier": "threads"},
            }])
            with mock.patch.object(urllib.request, "urlopen", side_effect=fake_echo):
                res_echo = tools.edit_postiz_post("p-echo", [])
            self.assertEqual(res_echo["status"], "error")
            self.assertNotIn("secret-echo-key-999", res_echo["error"])

    def test_10_cli_and_isolation(self) -> None:
        self._write_cache({"m1": "https://cdn/m1.png"})
        cli_env = {
            **os.environ,
            "POSTIZ_API_URL": "https://postiz.example.com",
            "POSTIZ_API_KEY": "postiz-api-key-placeholder",
            "POSTIZ_ENV_FILE": str(self.env_file),
            "POSTIZ_MEDIA_CACHE": str(self.cache_path),
        }
        payload_args = json.dumps({
            "integration_id": "ch-ig",
            "content": "CLI carousel",
            "scheduled_at_iso": "2026-12-08T08:00:00+07:00",
            "media_ids": ["m1", {"id": "v1", "path": "https://cdn/v1.mp4", "thumbnailTimestamp": 0}],
        })
        proc = subprocess.run(
            [sys.executable, "-B", str(COMPANY_DIR / "tools.py"), "publish_to_postiz", payload_args],
            env=cli_env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual(out["status"], "warning")
        self.assertEqual(out["payload_preview"]["posts"][0]["value"][0]["image"][1]["thumbnailTimestamp"], 0)

        bad_proc = subprocess.run(
            [
                sys.executable,
                "-B",
                str(COMPANY_DIR / "tools.py"),
                "upload_postiz_asset",
                json.dumps({"file_path": str(self.tmp / "missing.mp4")}),
            ],
            env=cli_env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(bad_proc.returncode, 1)
        self.assertEqual(json.loads(bad_proc.stdout)["status"], "error")


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(PostizMultiFormatTestSuite)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if result.wasSuccessful():
        print("OK test_postiz_media")
        sys.exit(0)
    sys.exit(1)
