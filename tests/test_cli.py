import base64
import hashlib
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx
from machgen_cli import auth
from machgen_cli.main import download, parser, run

from machgen.client import MachGenClient


class CliTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"MACHGEN_API_KEY": "unit-test"}))
        self.enterContext(
            patch.object(auth, "user_cache_dir", return_value=str(self.folder))
        )

    def client(self, handler):
        return self.enterContext(
            httpx.Client(base_url=auth.SITE, transport=httpx.MockTransport(handler))
        )

    def test_search_forwards_explicit_limits_including_zero(self):
        def handler(request):
            self.assertEqual(
                json.loads(request.content)["search"],
                {
                    "max_num_text_results": 0,
                    "max_num_images": 5,
                    "max_num_videos": 0,
                },
            )
            return httpx.Response(200, json={"task_id": "search-2"})

        args = parser().parse_args(
            [
                "search",
                "car photos",
                "--max-num-text-results",
                "0",
                "--max-num-images",
                "5",
                "--max-num-videos",
                "0",
            ]
        )
        self.assertEqual(run(self.client(handler), args), {"task_id": "search-2"})

    def test_search_forwards_disabled_flags_without_changing_limits(self):
        def handler(request):
            self.assertEqual(
                json.loads(request.content)["search"],
                {
                    "web": False,
                    "image": False,
                    "max_num_images": 3,
                },
            )
            return httpx.Response(200, json={"task_id": "video-only"})

        args = parser().parse_args(
            ["search", "cars", "--no-web", "--no-image", "--max-num-images", "3"]
        )
        self.assertEqual(run(self.client(handler), args), {"task_id": "video-only"})

    def test_search_prints_the_structured_result(self):
        result = {
            "search_result": "Found",
            "image_results": [],
            "video_results": [],
            "references": [],
        }

        def handler(request):
            if request.method == "GET":
                self.assertEqual(request.url.path, "/api/v0/tasks/search-1")
                return httpx.Response(
                    200, json={"status": "COMPLETED", "task_output": {"json": result}}
                )
            self.assertEqual(request.url.path, "/api/v0/generate")
            self.assertEqual(
                json.loads(request.content),
                {"task_type": "WEB_SEARCH", "prompt": "car photos"},
            )
            return httpx.Response(200, json={"task_id": "search-1"})

        args = parser().parse_args(["search", "car photos", "--json"])
        self.assertEqual(run(self.client(handler), args), {"task_id": "search-1"})
        args = parser().parse_args(["search", "car photos", "--wait", "--json"])
        self.assertEqual(run(self.client(handler), args), result)

    def test_large_video_resumes_then_submits_only_the_handle(self):
        size = 200 * 1024 * 1024
        chunk = 8 * 1024 * 1024
        video = self.folder / "motion.mp4"
        with video.open("wb") as f:
            f.truncate(size)
        offsets = []
        submitted = []

        def handler(req):
            if req.url.host == "storage.example":
                self.assertNotIn("authorization", req.headers)
                if not req.content:
                    self.assertEqual(req.headers["content-range"], f"bytes */{size}")
                    return httpx.Response(
                        308, headers={"Range": f"bytes=0-{chunk - 1}"}
                    )
                start = int(req.headers["content-range"].split(" ")[1].split("-")[0])
                offsets.append(start)
                self.assertEqual(len(req.content), chunk)
                if len(offsets) == 2:
                    raise httpx.ReadTimeout("test disconnect")
                return httpx.Response(
                    200 if start + chunk == size else 308,
                    headers={"Range": f"bytes=0-{start + chunk - 1}"},
                )
            self.assertEqual(req.headers["authorization"], "Bearer unit-test")
            data = json.loads(req.content)
            if req.url.path.endswith("/initiate"):
                self.assertEqual(data["size_bytes"], size)
                self.assertEqual(data["kind"], "video")
                return httpx.Response(
                    200,
                    json={
                        "upload_url": "https://storage.example/file",
                        "upload_token": "receipt",
                        "chunk_size": chunk,
                    },
                )
            if req.url.path.endswith("/complete"):
                self.assertEqual(data, {"upload_token": "receipt"})
                self.assertEqual(req.headers["X-MachGen-Upload-Model"], "Magi-2")
                return httpx.Response(200, json={"artifact_path": "owner/test.mp4"})
            self.assertEqual(req.url.path, "/api/v0/generate")
            submitted.append(data)
            return httpx.Response(200, json={"task_id": "submitted"})

        args = parser().parse_args(
            [
                "generate",
                "video",
                "--model",
                "Magi-2",
                "--prompt",
                "test",
                "--video",
                str(video),
                "--height",
                "720",
                "--duration",
                "5",
                "--json",
            ]
        )
        with patch(
            "machgen_cli.main.MachGenClient",
            side_effect=lambda **kwargs: MachGenClient(
                **kwargs, transport=httpx.MockTransport(handler)
            ),
        ):
            result = run(self.client(handler), args)
        self.assertEqual(result["task_id"], "submitted")
        self.assertEqual(offsets, [0, chunk, *range(chunk, size, chunk)])
        self.assertEqual(len(submitted), 1)
        self.assertEqual(submitted[0]["src_video_urls"], ["@input/owner/test.mp4"])
        self.assertEqual(submitted[0]["task_type"], "R2V")

    def test_large_audio_upload_uses_audio_session(self):
        path = self.folder / "reference.wav"
        with path.open("wb") as source:
            source.truncate(51 * 1024 * 1024)

        def handler(req):
            if req.url.host == "storage.example":
                self.assertNotIn("authorization", req.headers)
                return httpx.Response(
                    200
                    if req.headers["content-range"].endswith(
                        f"-{path.stat().st_size - 1}/{path.stat().st_size}"
                    )
                    else 308
                )
            if req.url.path.endswith("/initiate"):
                self.assertEqual(json.loads(req.content)["kind"], "audio")
                return httpx.Response(
                    200,
                    json={
                        "upload_url": "https://storage.example/audio",
                        "upload_token": "receipt",
                        "chunk_size": 8 * 1024 * 1024,
                    },
                )
            self.assertEqual(req.url.path, "/api/v0/uploads/direct/complete")
            return httpx.Response(200, json={"artifact_path": "owner/reference.wav"})

        with patch(
            "machgen_cli.main.MachGenClient",
            side_effect=lambda **kwargs: MachGenClient(
                **kwargs, transport=httpx.MockTransport(handler)
            ),
        ):
            result = run(
                self.client(handler), parser().parse_args(["upload", str(path)])
            )
        self.assertEqual(
            result, {"kind": "audio", "handle": "@input/owner/reference.wav"}
        )

    def test_standalone_upload_accepts_optional_target_model(self):
        path = self.folder / "source.png"
        path.write_bytes(b"test media")
        for extra, model in [([], ""), (["--model", "example"], "example")]:

            def handler(req):
                self.assertEqual(req.url.path, "/api/v0/upload")
                self.assertEqual(req.headers["X-MachGen-Upload-Model"], model)
                return httpx.Response(200, json={"artifact_path": "owner/source.png"})

            with (
                self.subTest(model=model),
                patch(
                    "machgen_cli.main.MachGenClient",
                    side_effect=lambda **kwargs: MachGenClient(
                        **kwargs, transport=httpx.MockTransport(handler)
                    ),
                ),
            ):
                result = run(
                    self.client(handler),
                    parser().parse_args(["upload", str(path), *extra]),
                )
                self.assertEqual(
                    result, {"kind": "image", "handle": "@input/owner/source.png"}
                )

    def test_quote_uses_existing_handle_without_upload_or_submission(self):
        def handler(req):
            self.assertEqual(req.url.path, "/api/v0/quote")
            body = json.loads(req.content)
            self.assertEqual(body["quote_type"], "price")
            self.assertEqual(body["src_image_urls"], ["@input/owner/image.png"])
            self.assertEqual(body["task_type"], "I2I")
            return httpx.Response(200, json={"amount": 5})

        args = parser().parse_args(
            [
                "generate",
                "image",
                "--prompt",
                "edit",
                "--model",
                "example",
                "--height",
                "1024",
                "--image",
                "@input/owner/image.png",
                "--dry-run",
            ]
        )
        self.assertEqual(run(self.client(handler), args), {"amount": 5})

    def test_wait_and_download_never_overwrites(self):
        states = iter(["PENDING", "COMPLETED"])

        def handler(req):
            if req.url.path.endswith("/download"):
                return httpx.Response(200, content=b"media")
            if req.url.path.endswith("/generate"):
                return httpx.Response(200, json={"task_id": "result"})
            return httpx.Response(
                200, json={"task_id": "result", "status": next(states)}
            )

        output = self.folder / "result.png"
        args = parser().parse_args(
            [
                "generate",
                "image",
                "--model",
                "example",
                "--prompt",
                "test",
                "--height",
                "1024",
                "-o",
                str(output),
            ]
        )
        client = self.client(handler)
        with patch("machgen_cli.main.time.sleep"):
            self.assertEqual(run(client, args)["path"], str(output))
        with self.assertRaises(FileExistsError):
            download(client, "result", output)
        self.assertEqual(output.read_bytes(), b"media")

    def test_browser_pkce_callback_rotation_and_local_logout(self):
        del os.environ["MACHGEN_API_KEY"]
        saved = {}
        self.enterContext(
            patch.object(
                auth.keyring, "get_password", side_effect=lambda s, a: saved.get(a)
            )
        )
        self.enterContext(
            patch.object(
                auth.keyring,
                "set_password",
                side_effect=lambda s, a, v: saved.update({a: v}),
            )
        )
        self.enterContext(
            patch.object(
                auth.keyring, "delete_password", side_effect=lambda s, a: saved.pop(a)
            )
        )
        query = {}
        callbacks = []

        def browser(url):
            query.update(parse_qs(urlsplit(url).query))

            def callback():
                for state in ["wrong", query["state"][0]]:
                    resp = httpx.get(
                        query["redirect_uri"][0],
                        params={"state": state, "code": "granted"},
                        trust_env=False,
                    )
                    callbacks.append(resp.status_code)

            self.thread = threading.Thread(target=callback, daemon=True)
            self.thread.start()
            return True

        def handler(req):
            if req.url.path.startswith("/.well-known"):
                return httpx.Response(200, json={"scopes_supported": ["regular"]})
            if req.url.path.endswith("/register"):
                return httpx.Response(201, json={"client_id": "test"})
            args = parse_qs(req.content.decode())
            self.assertEqual(args["resource"], [auth.RESOURCE])
            new = "code" in args
            if new:
                digest = hashlib.sha256(args["code_verifier"][0].encode()).digest()
                self.assertEqual(
                    query["code_challenge"],
                    [base64.urlsafe_b64encode(digest).rstrip(b"=").decode()],
                )
                self.assertEqual(args["redirect_uri"], query["redirect_uri"])
            else:
                self.assertEqual(args["refresh_token"], ["first"])
            return httpx.Response(
                200,
                json={
                    "scope": "regular",
                    "token_type": "Bearer",
                    "access_token": "initial" if new else "rotated",
                    "refresh_token": "first" if new else "second",
                    "expires_in": 1 if new else 3600,
                },
            )

        client = self.client(handler)
        with patch.object(auth.webbrowser, "open", side_effect=browser):
            auth.login(client)
        self.thread.join(3)
        self.assertEqual(callbacks, [400, 200])
        self.assertEqual(auth.token(client), "rotated")
        self.assertEqual(json.loads(saved[auth.ACCOUNT])["refresh"], "second")
        auth.logout()
        self.assertFalse(saved)
