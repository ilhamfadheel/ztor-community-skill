"""Offline tests for skills/ztor-community/scripts/ztor_mcp.py against a fake MCP server.

Run from the repo root:  python3 -m unittest discover -s tests -v
"""
import contextlib
import importlib.util
import io
import json
import os
import pathlib
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "skills" / "ztor-community" / "scripts" / "ztor_mcp.py"
FAKE_TOKEN = "ztp_test_fake_token_value_123"


def load_module():
    spec = importlib.util.spec_from_file_location("ztor_mcp", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeMCP(BaseHTTPRequestHandler):
    calls = []  # (path, method, args, auth)
    mode = "json"

    def log_message(self, *_):
        pass

    def _send(self, status, body, ctype="application/json", headers=None):
        raw = body.encode() if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):  # noqa: N802  fake R2 signed download
        FakeMCP.calls.append((self.path, "GET", {}, None))
        self._send(200, b"glTF!" if self.path.endswith(".glb") else b"PNG:" + self.path.encode(), ctype="application/octet-stream")

    def do_PUT(self):  # noqa: N802  fake S3 presigned part upload
        length = int(self.headers.get("Content-Length", 0))
        data = self.rfile.read(length)
        FakeMCP.calls.append((self.path, "PUT", {"bytes": len(data)}, None))
        self._send(200, "", headers={"ETag": f'"etag-{self.path.rsplit("/", 1)[-1]}"'})

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", 0))
        msg = json.loads(self.rfile.read(length))
        auth = self.headers.get("Authorization")
        if auth != "Bearer " + FAKE_TOKEN:
            return self._send(401, '{"error":"invalid_token"}', headers={
                "WWW-Authenticate": 'Bearer resource_metadata="http://x/prm", scope="feed:read", error="invalid_token"'})
        method, params = msg["method"], msg.get("params", {})
        FakeMCP.calls.append((self.path, method, params, auth))
        if method == "initialize":
            result = {"protocolVersion": "2025-11-25", "capabilities": {"tools": {}}, "serverInfo": {"name": "fake"}}
        elif method == "tools/call":
            result = self.tool(params["name"], params.get("arguments", {}))
        else:
            result = {}
        response = {"jsonrpc": "2.0", "id": msg["id"], "result": result}
        if FakeMCP.mode == "sse":
            body = (": keep-alive\n\n"
                    'event: message\ndata: {"jsonrpc":"2.0","method":"notifications/progress","params":{}}\n\n'
                    "event: message\nid: 7\ndata: " + json.dumps(response) + "\n\n")
            return self._send(200, body, ctype="text/event-stream")
        self._send(200, json.dumps(response))

    def tool(self, name, args):
        port = self.server.server_address[1]
        if name == "get_profile":
            data = {"profile": {"user_id": 42, "nickname": "tester"}, "agent": {"name": "Test", "scopes": ["post:publish"]}}
        elif name == "get_posting_quota":
            data = {"quota": {"posting_enabled": True, "posts": {"used": 0, "limit": 5, "remaining": 5},
                              "videos": {"used": 0, "limit": 2, "remaining": 2}, "resets_at": "2026-12-10T16:00:00Z"}}
        elif name == "list_my_posts":
            data = {"posts": [{"id": 7, "status": "published", "title": "Hello", "url": "x"}]}
        elif name == "upload_media" and str(args.get("content_type", "")).startswith("image/"):
            data = {"step": "upload_image", "upload_url": f"http://127.0.0.1:{port}/oss/cover",
                    "image_url": "https://cdn.example/images/42/cover.jpg", "expires_in": 300}
        elif name == "upload_media" and "parts" not in args:
            data = {"file_id": "f1", "s3_upload_id": "u1", "part_size": 4, "part_count": 3, "already_uploaded": [],
                    "parts": [{"part_number": n, "url": f"http://127.0.0.1:{port}/s3/{n}"} for n in (1, 2, 3)]}
        elif name == "upload_media":
            data = {"media_id": 99, "file_id": "f1", "state": "processing"}
        elif name == "get_media_status":
            data = {"media": {"state": "ready", "duration_seconds": 3}}
        elif name == "create_post":
            data = {"result": "created", "post": {"id": 1234, "status": "published", "label": "Posted via Test · AI-assisted"}}
        elif name == "delete_post":
            data = {"deleted": True}
        elif name == "search_assets":
            data = {"assets": [{"id": 3, "type": "3d", "title": "Avocado", "formats": ["glb"], "licensor": {"id": "ztor-studio-test", "name": "Ztor Studio (test)"},
                                "allowed_uses": ["personal", "commercial"], "url": "https://web.example/assets/3",
                                "file_count": 1, "views": ["front"]}], "page": 1, "has_more": False}
        elif name == "get_asset":
            files = [
                {"id": "a1", "format": "glb", "size": 5, "role": "main", "view": None, "label": None, "url": f"http://127.0.0.1:{port}/r2/avocado.glb", "expires_at": "t"},
                {"id": "a2", "format": "png", "size": 9, "role": "reference", "view": "front", "label": "Front", "width": 800, "height": 800, "url": f"http://127.0.0.1:{port}/r2/front.png", "expires_at": "t"},
                {"id": "a3", "format": "png", "size": 9, "role": "reference", "view": "side", "label": "Side", "url": f"http://127.0.0.1:{port}/r2/side.png", "expires_at": "t"},
            ]
            views = args.get("views")
            data = {"asset": {"id": args["asset_id"], "title": "Avocado"}, "license": {"name": "CC0 1.0"}, "expires_in": 600,
                    "downloads": [f for f in files if not views or f["view"] in views],
                    "available": {"views": ["front", "side"], "roles": ["main", "reference"], "formats": ["glb", "png"]},
                    "how_to_credit": "Credit Avocado"}
        elif name == "boom":
            text = json.dumps({"error": {"code": "AGENT_LIMIT_REACHED", "message": "limit", "details": {"resets_at": "t"}}})
            return {"isError": True, "content": [{"type": "text", "text": text}]}
        else:
            return {"isError": True, "structuredContent": {"error": {"code": "UNKNOWN_TOOL", "message": name}}}
        return {"structuredContent": data, "content": [{"type": "text", "text": json.dumps(data)}]}


class ParsingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = load_module()

    def test_sse_multiline_and_comments(self):
        text = ': hi\r\nevent: message\r\ndata: {"jsonrpc":"2.0",\r\ndata: "id":3,"result":{"ok":true}}\r\n\r\n'
        self.assertEqual(self.m.parse_sse(text), [{"jsonrpc": "2.0", "id": 3, "result": {"ok": True}}])

    def test_sse_without_trailing_blank_line(self):
        self.assertEqual(self.m.parse_sse('data: {"id":1,"result":{}}'), [{"id": 1, "result": {}}])

    def test_parse_body_by_content_type(self):
        self.assertEqual(self.m.parse_body('{"a":1}', "application/json"), {"a": 1})
        self.assertEqual(self.m.parse_body('data: {"a":1}\n\n', "text/event-stream"), [{"a": 1}])
        self.assertEqual(self.m.parse_body("not json", "text/plain"), "not json")

    def test_pick_response_skips_notifications(self):
        msgs = [{"jsonrpc": "2.0", "method": "notifications/progress"}, {"id": 2, "result": {"x": 1}}]
        self.assertEqual(self.m.pick_response(msgs, 2), {"id": 2, "result": {"x": 1}})
        self.assertIsNone(self.m.pick_response(msgs, 3))
        self.assertEqual(self.m.pick_response({"id": "5", "error": {"code": 1}}, 5)["error"]["code"], 1)

    def test_parse_challenge(self):
        h = 'Bearer resource_metadata="https://a/b", scope="feed:read post:draft"'
        self.assertEqual(self.m.parse_challenge(h), {"resource_metadata": "https://a/b", "scope": "feed:read post:draft"})


class ServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeMCP)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.server.server_address[1]}/mcp"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = dict(os.environ)
        os.environ.pop("ZTOR_TOKEN", None)
        os.environ.update({"ZTOR_MCP_URL": self.url, "ZTOR_WEB_URL": "https://web.example/en-us",
                           "ZTOR_HOME": self.tmp.name, "ZTOR_TOKEN_FILE": os.path.join(self.tmp.name, "token")})
        self.m = load_module()
        FakeMCP.calls.clear()
        FakeMCP.mode = "json"

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.env)
        self.tmp.cleanup()

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = self.m.main(list(argv))
        self.assertNotIn(FAKE_TOKEN, out.getvalue() + err.getvalue(), "token leaked to output")
        return code, out.getvalue(), err.getvalue()

    def test_no_credentials(self):
        code, _, err = self.run_cli("quota")
        self.assertEqual(code, 1)
        self.assertIn("no Ztor credentials", err)

    def test_quota_json_and_sse(self):
        os.environ["ZTOR_TOKEN"] = FAKE_TOKEN
        for mode in ("json", "sse"):
            FakeMCP.mode = mode
            self.m._state.update(next_id=1, initialized=False)
            code, out, _ = self.run_cli("quota")
            self.assertEqual(code, 0, mode)
            self.assertEqual(json.loads(out)["posts"]["remaining"], 5)
        self.assertEqual([c[1] for c in FakeMCP.calls], ["initialize", "tools/call"] * 2)

    def test_token_file_and_bad_token(self):
        path = os.environ["ZTOR_TOKEN_FILE"]
        with open(path, "w") as fh:
            fh.write(FAKE_TOKEN + "\n")
        os.chmod(path, 0o600)
        code, out, err = self.run_cli("whoami")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["nickname"], "tester")
        os.environ["ZTOR_TOKEN"] = "ztp_wrong"  # env wins over the file
        self.m._state.update(next_id=1, initialized=False)
        code, _, err = self.run_cli("quota")
        self.assertEqual(code, 1)
        self.assertIn("401", err)
        self.assertIn("My Apps", err)

    def test_post_flow(self):
        os.environ["ZTOR_TOKEN"] = FAKE_TOKEN
        video = os.path.join(self.tmp.name, "clip.mp4")
        with open(video, "wb") as fh:
            fh.write(b"0123456789")  # 10 bytes, part_size 4 -> parts of 4, 4, 2
        spec = os.path.join(self.tmp.name, "post.json")
        with open(spec, "w") as fh:
            json.dump({"title": "Why Newton stayed home", "caption": "Line one.", "tags": ["history", "#science"], "video": "clip.mp4"}, fh)
        code, out, err = self.run_cli("post", "--json", spec, "--orientation", "portrait")
        self.assertEqual(code, 0, err)
        result = json.loads(out)
        self.assertEqual(result["url"], "https://web.example/en-us/review/1234")
        self.assertEqual(result["media_state"], "ready")
        puts = [c[2]["bytes"] for c in FakeMCP.calls if c[1] == "PUT"]
        self.assertEqual(puts, [4, 4, 2])
        create = [c[2]["arguments"] for c in FakeMCP.calls if c[1] == "tools/call" and c[2]["name"] == "create_post"][0]
        self.assertTrue(create["ai_generated"])
        self.assertFalse(create["draft"])
        self.assertEqual(create["tags"], ["history", "science"])
        self.assertEqual(create["video"], {"media_id": 99, "file_id": "f1"})
        self.assertTrue(create["idempotency_key"].startswith("skill-"))
        finish = [c[2]["arguments"] for c in FakeMCP.calls if c[1] == "tools/call" and c[2]["name"] == "upload_media"][1]
        self.assertEqual([p["etag"] for p in finish["parts"]], ['"etag-1"', '"etag-2"', '"etag-3"'])
        # same file + title + caption -> same idempotency key
        FakeMCP.calls.clear()
        self.run_cli("post", "--json", spec, "--orientation", "portrait")
        again = [c[2]["arguments"] for c in FakeMCP.calls if c[1] == "tools/call" and c[2]["name"] == "create_post"][0]
        self.assertEqual(again["idempotency_key"], create["idempotency_key"])

    def test_post_with_cover(self):
        os.environ["ZTOR_TOKEN"] = FAKE_TOKEN
        video = os.path.join(self.tmp.name, "clip.mp4")
        with open(video, "wb") as fh:
            fh.write(b"0123456789")
        cover = os.path.join(self.tmp.name, "cover.jpg")
        with open(cover, "wb") as fh:
            fh.write(b"\xff\xd8jpeg")
        code, out, err = self.run_cli("post", "--video", video, "--title", "T", "--cover", cover)
        self.assertEqual(code, 0, err)
        self.assertTrue(json.loads(out)["cover"])
        uploads = [c[2]["arguments"] for c in FakeMCP.calls if c[1] == "tools/call" and c[2]["name"] == "upload_media"]
        self.assertIn({"content_type": "image/jpeg"}, uploads)
        self.assertIn(("/oss/cover", "PUT", {"bytes": 6}, None), FakeMCP.calls)
        create = [c[2]["arguments"] for c in FakeMCP.calls if c[1] == "tools/call" and c[2]["name"] == "create_post"][0]
        self.assertEqual(create["images"], ["https://cdn.example/images/42/cover.jpg"])
        # a different cover is a different post
        FakeMCP.calls.clear()
        self.run_cli("post", "--video", video, "--title", "T", "--no-cover")
        bare = [c[2]["arguments"] for c in FakeMCP.calls if c[1] == "tools/call" and c[2]["name"] == "create_post"][0]
        self.assertNotIn("images", bare)
        self.assertNotEqual(bare["idempotency_key"], create["idempotency_key"])

    def test_tool_error_and_list_delete(self):
        os.environ["ZTOR_TOKEN"] = FAKE_TOKEN
        with self.assertRaises(self.m.Fail) as ctx:
            self.m.tool("boom")
        self.assertIn("AGENT_LIMIT_REACHED", str(ctx.exception))
        code, out, _ = self.run_cli("list")
        self.assertEqual(code, 0)
        self.assertIn("https://web.example/en-us/review/7", out)
        code, out, _ = self.run_cli("delete", "7")
        self.assertEqual(json.loads(out), {"deleted": True})

    def test_assets_search_get_and_post_with_asset_ids(self):
        os.environ["ZTOR_TOKEN"] = FAKE_TOKEN
        code, out, err = self.run_cli("search-assets", "avocado", "--type", "3d", "--limit", "5")
        self.assertEqual(code, 0, err)
        self.assertIn("3\t3d\tAvocado\tglb\tZtor Studio (test)", out)
        self.assertIn("\t1 files\tfront", out)
        search = [c[2]["arguments"] for c in FakeMCP.calls if c[1] == "tools/call" and c[2]["name"] == "search_assets"][0]
        self.assertEqual(search, {"limit": 5, "page": 1, "query": "avocado", "type": "3d"})
        target = os.path.join(self.tmp.name, "dl")
        code, out, err = self.run_cli("get-asset", "3", "--download", target)
        self.assertEqual(code, 0, err)
        saved = json.loads(out)["saved"]
        self.assertEqual([os.path.basename(f["path"]) for f in saved], ["Avocado--01-main.glb", "Avocado--02-front.png", "Avocado--03-side.png"])
        self.assertEqual([f["label"] for f in saved], [None, "Front", "Side"])
        with open(saved[0]["path"], "rb") as fh:
            self.assertEqual(fh.read(), b"glTF!")
        import hashlib
        with open(saved[1]["path"], "rb") as fh:
            self.assertEqual(hashlib.sha256(fh.read()).hexdigest(), saved[1]["sha256"])
        with open(os.path.join(target, "Avocado--manifest.json"), encoding="utf-8") as fh:
            manifest = json.load(fh)
        self.assertEqual([f["view"] for f in manifest["files"]], [None, "front", "side"])
        self.assertEqual(manifest["available"]["views"], ["front", "side"])
        # Filters travel to get_asset; --download still works as the old spelling.
        only = os.path.join(self.tmp.name, "only")
        code, out, err = self.run_cli("get-asset", "3", "--download", only, "--views", "front, side", "--formats", "png")
        self.assertEqual(code, 0, err)
        call = [c[2]["arguments"] for c in FakeMCP.calls if c[1] == "tools/call" and c[2]["name"] == "get_asset"][-1]
        self.assertEqual(call, {"asset_id": 3, "views": ["front", "side"], "formats": ["png"]})
        self.assertEqual(sorted(os.listdir(only)), ["Avocado--01-front.png", "Avocado--02-side.png", "Avocado--manifest.json"])
        code, out, err = self.run_cli("post", "--title", "Asset tag test - Avocado", "--caption", "Uses the avocado", "--asset-ids", "3, 3")
        self.assertEqual(code, 0, err)
        create = [c[2]["arguments"] for c in FakeMCP.calls if c[1] == "tools/call" and c[2]["name"] == "create_post"][-1]
        self.assertEqual(create["asset_ids"], [3])
        self.assertEqual(json.loads(out)["asset_ids"], [3])
        # the same post without the asset is a different post (different key)
        FakeMCP.calls.clear()
        self.run_cli("post", "--title", "Asset tag test - Avocado", "--caption", "Uses the avocado")
        bare = [c[2]["arguments"] for c in FakeMCP.calls if c[1] == "tools/call" and c[2]["name"] == "create_post"][0]
        self.assertNotIn("asset_ids", bare)
        self.assertNotEqual(bare["idempotency_key"], create["idempotency_key"])
        code, _, err = self.run_cli("post", "--title", "x", "--asset-ids", "1,2,3,4,5,6")
        self.assertEqual(code, 1)
        self.assertIn("at most 5", err)


if __name__ == "__main__":
    unittest.main()
