#!/usr/bin/env python3
"""Ztor community over MCP (Beta): check the quota, post videos, list and delete posts.

Talks JSON-RPC to the Ztor agent MCP server (stateless Streamable HTTP; JSON or SSE responses).
Python 3.8+ standard library only - nothing to pip install.

  ztor_mcp.py whoami
  ztor_mcp.py quota
  ztor_mcp.py post --video FILE --title T [--caption C] [--tags a,b,c] [--asset-ids 3,4] [--draft] [--human-made]
  ztor_mcp.py post --json POST.json            # {"title", "caption", "tags", "video", "asset_ids"}
  ztor_mcp.py list [--limit N]
  ztor_mcp.py delete POST_ID
  ztor_mcp.py search-assets [QUERY] [--type 3d|2d] [--limit N]   # licensed 3D/2D assets posts may use
  ztor_mcp.py get-asset ASSET_ID [--download-dir DIR] [--views front,side] [--roles ...] [--formats png]  # every reference file, saved as <title>--<nn>-<view>.<fmt>; logged
  ztor_mcp.py tool NAME '{"arg": 1}'           # any MCP tool, e.g. read_feed, search_tags
  ztor_mcp.py login [--no-browser]             # optional OAuth browser sign-in (PKCE)

Credentials, first match wins (never printed):
  1. ZTOR_TOKEN env var - a personal access token (ztp_...) from Ztor.com > Account > My Apps.
  2. Token file: ZTOR_TOKEN_FILE, default ~/.config/ztor/token (one line, chmod 600).
  3. OAuth sign-in saved by `login` in ZTOR_HOME (default ~/.config/ztor), refreshed automatically.

Env: ZTOR_MCP_URL (default Beta endpoint), ZTOR_WEB_URL (post page base, default Beta web /en-us),
ZTOR_AGENT_NAME (name shown on the OAuth consent page and post label).
"""
import argparse
import base64
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
import secrets
import shutil
import stat
import subprocess
import tempfile
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

VERSION = "1.2.0"
MCP_URL = os.environ.get("ZTOR_MCP_URL", "https://ztorapi.tripcaststudio.com/api/agent/v1/mcp")
WEB_URL = os.environ.get("ZTOR_WEB_URL", "https://ztorweb.tripcaststudio.com/en-us").rstrip("/")
HOME = os.path.expanduser(os.environ.get("ZTOR_HOME", "~/.config/ztor"))
TOKEN_FILE = os.path.expanduser(os.environ.get("ZTOR_TOKEN_FILE", os.path.join(HOME, "token")))
OAUTH_FILE = os.path.join(HOME, "oauth.json")
CLIENT_FILE = os.path.join(HOME, "client.json")
AGENT_NAME = os.environ.get("ZTOR_AGENT_NAME", "Ztor community skill")
SCOPES = "feed:read post:draft post:publish media:upload asset:read"
PROTOCOL = "2025-11-25"
UA = "ztor-community-skill/" + VERSION
VIDEO_TYPES = {".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm"}
IMAGE_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}


class Fail(Exception):
    pass


# ---------------------------------------------------------------- HTTP + parsing

def parse_body(text, content_type=""):
    """JSON body, or the JSON-RPC messages of an SSE stream (list), or raw text."""
    if "text/event-stream" in (content_type or "") or text.lstrip().startswith(("event:", "data:", "id:", ":")):
        return parse_sse(text)
    try:
        return json.loads(text)
    except ValueError:
        return text


def parse_sse(text):
    """Return the JSON payloads of every SSE event (multi-line `data:` joined with newlines)."""
    messages, data = [], []

    def flush():
        if data:
            payload = "\n".join(data)
            try:
                messages.append(json.loads(payload))
            except ValueError:
                pass
            data.clear()

    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if line == "":
            flush()
        elif line.startswith(":"):
            continue
        else:
            field, _, value = line.partition(":")
            if value.startswith(" "):
                value = value[1:]
            if field == "data":
                data.append(value)
    flush()
    return messages


def pick_response(body, request_id):
    """The JSON-RPC response for request_id from a JSON object, a batch list or SSE messages."""
    items = body if isinstance(body, list) else [body]
    for item in items:
        if isinstance(item, dict) and item.get("id") == request_id and ("result" in item or "error" in item):
            return item
    for item in items:  # servers that echo ids as strings
        if isinstance(item, dict) and str(item.get("id")) == str(request_id) and ("result" in item or "error" in item):
            return item
    return None


def http(method, url, body=None, headers=None, form=False, timeout=60):
    """(status, headers, parsed body)."""
    data = None
    hdrs = {"User-Agent": UA, "Accept": "application/json"}
    hdrs.update(headers or {})
    if body is not None:
        if form:
            data = urllib.parse.urlencode(body).encode()
            hdrs["Content-Type"] = "application/x-www-form-urlencoded"
        else:
            data = json.dumps(body).encode()
            hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            raw, status, rh = res.read(), res.status, res.headers
    except urllib.error.HTTPError as err:
        raw, status, rh = err.read(), err.code, err.headers
    except urllib.error.URLError as err:
        raise Fail(f"cannot reach {url}: {err.reason}")
    return status, rh, parse_body(raw.decode("utf-8", "replace"), rh.get("Content-Type", ""))


def save_private(path, text):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def load_json(path):
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


# ---------------------------------------------------------------- credentials

def static_token():
    """(token, source) from ZTOR_TOKEN or the token file, else (None, None)."""
    env = os.environ.get("ZTOR_TOKEN", "").strip()
    if env:
        return env, "ZTOR_TOKEN"
    try:
        mode = os.stat(TOKEN_FILE).st_mode
        with open(TOKEN_FILE) as fh:
            token = fh.read().strip()
    except OSError:
        return None, None
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        print(f"warning: {TOKEN_FILE} is readable by others; run: chmod 600 {TOKEN_FILE}", file=sys.stderr)
    return (token, TOKEN_FILE) if token else (None, None)


def access_token():
    token, _ = static_token()
    if token:
        return token
    data = load_json(OAUTH_FILE)
    if not data:
        raise Fail("no Ztor credentials: set ZTOR_TOKEN (personal access token from Ztor.com > Account > My Apps), "
                   f"put it in {TOKEN_FILE} (chmod 600), or run `ztor_mcp.py login`")
    if data.get("expires_at", 0) > time.time():
        return data["access_token"]
    if not data.get("refresh_token"):
        raise Fail("OAuth session expired: run `ztor_mcp.py login` again")
    status, _, tok = http("POST", data["token_endpoint"], {
        "grant_type": "refresh_token", "refresh_token": data["refresh_token"], "client_id": data["client_id"],
        "resource": data["resource"],
    }, form=True)
    if status != 200 or not isinstance(tok, dict) or "access_token" not in tok:
        raise Fail("OAuth refresh failed (the agent may have been disconnected): run `ztor_mcp.py login` again")
    return store_tokens(tok, data["client_id"], data["token_endpoint"], data["resource"], data["issuer"], data)["access_token"]


def store_tokens(tok, client_id, token_endpoint, resource, issuer, previous=None):
    data = {
        "client_id": client_id, "token_endpoint": token_endpoint, "resource": resource, "issuer": issuer,
        "access_token": tok["access_token"], "expires_at": time.time() + int(tok.get("expires_in", 900)) - 30,
        "refresh_token": tok.get("refresh_token") or (previous or {}).get("refresh_token"),
        "scope": tok.get("scope", (previous or {}).get("scope", SCOPES)),
    }
    save_private(OAUTH_FILE, json.dumps(data))
    return data


# ---------------------------------------------------------------- OAuth sign-in (alternative to a PAT)

def parse_challenge(header):
    """Key/value pairs of a `WWW-Authenticate: Bearer k="v", k2="v2"` header."""
    out = {}
    for part in (header or "").split(","):
        key, _, value = part.strip().partition("=")
        key = key.strip().split(" ")[-1]
        if key:
            out[key] = value.strip().strip('"')
    return out


def discover():
    """RFC 9728 via the 401's WWW-Authenticate, then the authorization server metadata."""
    status, headers, _ = http("POST", MCP_URL, {"jsonrpc": "2.0", "id": 0, "method": "ping"},
                              {"Accept": "application/json, text/event-stream"})
    if status != 401:
        raise Fail(f"expected 401 from {MCP_URL} without a token, got {status}")
    prm_url = parse_challenge(headers.get("WWW-Authenticate", "")).get("resource_metadata")
    if not prm_url:
        raise Fail("the MCP server did not advertise resource_metadata")
    status, _, prm = http("GET", prm_url)
    if status != 200 or not isinstance(prm, dict) or not prm.get("authorization_servers"):
        raise Fail(f"protected resource metadata unavailable ({status})")
    issuer = prm["authorization_servers"][0].rstrip("/")
    status, _, meta = http("GET", issuer + "/.well-known/openid-configuration")
    if status != 200 or not isinstance(meta, dict):
        path = urllib.parse.urlparse(issuer).path
        status, _, meta = http("GET", urllib.parse.urljoin(issuer + "/", "/.well-known/oauth-authorization-server" + path))
    if status != 200 or not isinstance(meta, dict):
        raise Fail("authorization server metadata unavailable")
    return prm.get("resource", MCP_URL), issuer, meta


def register(meta, redirect_uri):
    client = load_json(CLIENT_FILE)
    # Loopback redirects may use any port (RFC 8252 7.3), so one registration serves every login.
    if client and client.get("registration_endpoint") == meta.get("registration_endpoint") and client.get("client_id"):
        return client["client_id"]
    if not meta.get("registration_endpoint"):
        raise Fail("the authorization server offers no client registration")
    status, _, body = http("POST", meta["registration_endpoint"], {
        "client_name": AGENT_NAME, "redirect_uris": [redirect_uri],
        "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
        "token_endpoint_auth_method": "none", "application_type": "native",
    })
    if status not in (200, 201) or not isinstance(body, dict) or "client_id" not in body:
        raise Fail(f"client registration failed ({status})")
    save_private(CLIENT_FILE, json.dumps({"client_id": body["client_id"], "registration_endpoint": meta["registration_endpoint"],
                                          "client_name": AGENT_NAME}))
    return body["client_id"]


class _Callback(BaseHTTPRequestHandler):
    result = {}

    def do_GET(self):  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/callback":
            self.send_response(404)
            self.end_headers()
            return
        _Callback.result = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        ok = "code" in _Callback.result
        self.wfile.write(("<h2>Ztor: agent connected. You can close this tab.</h2>" if ok else
                          "<h2>Ztor: sign-in was not completed.</h2>").encode())

    def log_message(self, *_):
        pass


def cmd_login(args):
    resource, issuer, meta = discover()
    server = HTTPServer(("127.0.0.1", args.port), _Callback)
    redirect_uri = f"http://127.0.0.1:{server.server_address[1]}/callback"
    client_id = register(meta, redirect_uri)
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    url = meta["authorization_endpoint"] + "?" + urllib.parse.urlencode({
        "response_type": "code", "client_id": client_id, "redirect_uri": redirect_uri, "scope": SCOPES,
        "resource": resource, "code_challenge": challenge, "code_challenge_method": "S256", "state": state,
    })
    print("Open this URL to sign in to Ztor and allow the agent:\n" + url, flush=True)
    if not args.no_browser:
        webbrowser.open(url)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    deadline = time.time() + args.timeout
    while not _Callback.result and time.time() < deadline:
        time.sleep(0.5)
    server.shutdown()
    got = _Callback.result
    if not got:
        raise Fail("timed out waiting for the browser sign-in")
    if got.get("state") != state:
        raise Fail("state mismatch: ignoring this callback")
    if "code" not in got:
        raise Fail(f"sign-in refused: {got.get('error', 'unknown')} {got.get('error_description', '')}")
    status, _, tok = http("POST", meta["token_endpoint"], {
        "grant_type": "authorization_code", "code": got["code"], "redirect_uri": redirect_uri,
        "client_id": client_id, "code_verifier": verifier, "resource": resource,
    }, form=True)
    if status != 200 or not isinstance(tok, dict) or "access_token" not in tok:
        raise Fail(f"token exchange failed ({status}): {tok.get('error') if isinstance(tok, dict) else ''}")
    store_tokens(tok, client_id, meta["token_endpoint"], resource, issuer)
    print(f"Signed in. Scopes: {tok.get('scope', SCOPES)}. Saved to {OAUTH_FILE} (600).")
    if static_token()[0]:
        print("note: ZTOR_TOKEN / the token file takes precedence over this sign-in while it is set.")


# ---------------------------------------------------------------- MCP calls

_state = {"next_id": 1, "initialized": False}


def rpc(method, params=None):
    if not _state["initialized"] and method != "initialize":
        rpc("initialize", {"protocolVersion": PROTOCOL, "capabilities": {},
                           "clientInfo": {"name": "ztor-community-skill", "version": VERSION}})
        _state["initialized"] = True
    request_id = _state["next_id"]
    _state["next_id"] += 1
    status, headers, body = http("POST", MCP_URL, {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}}, {
        "Authorization": "Bearer " + access_token(),
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": PROTOCOL,
    }, timeout=180)
    if status in (401, 403):
        why = parse_challenge(headers.get("WWW-Authenticate", ""))
        hint = ("check ZTOR_TOKEN / the token file or create a new token in Ztor.com > Account > My Apps"
                if static_token()[0] else "run `ztor_mcp.py login` again")
        raise Fail(f"MCP refused the token ({status} {why.get('error', '')}): {hint}")
    if status == 429:
        raise Fail("rate limited by the gateway; wait a minute and retry")
    message = pick_response(body, request_id)
    if message is None:
        raise Fail(f"MCP answered {status} without a JSON-RPC response")
    if "error" in message:
        raise Fail(f"MCP error {message['error'].get('code')}: {message['error'].get('message')}")
    return message.get("result", {})


def tool(name, arguments=None, allow_error=False):
    result = rpc("tools/call", {"name": name, "arguments": arguments or {}})
    data = result.get("structuredContent")
    if data is None:
        text = "".join(c.get("text", "") for c in result.get("content", []) if isinstance(c, dict))
        try:
            data = json.loads(text)
        except ValueError:
            data = {"text": text}
    if not isinstance(data, dict):
        data = {"value": data}
    if result.get("isError") and not allow_error:
        err = data.get("error") or {}
        extra = f" {json.dumps(err.get('details'))}" if err.get("details") else ""
        raise Fail(f"{name}: {err.get('code', 'ERROR')}: {err.get('message', data)}{extra}")
    return data


def post_url(post):
    return f"{WEB_URL}/review/{post['id']}" if post.get("id") is not None else post.get("url")


# ---------------------------------------------------------------- commands

def show(data):
    print(json.dumps(data, indent=2, ensure_ascii=False))


def cmd_whoami(_args):
    data = tool("get_profile")
    profile, agent = data.get("profile", {}), data.get("agent", {})
    _, source = static_token()
    show({"user_id": profile.get("user_id"), "nickname": profile.get("nickname"),
          "agent": agent.get("name"), "scopes": agent.get("scopes"), "credential": source or "oauth", "endpoint": MCP_URL})


def cmd_quota(_args):
    show(tool("get_posting_quota")["quota"])


def cmd_list(args):
    for p in tool("list_my_posts", {"limit": args.limit}).get("posts", []):
        uses = ", ".join(f"{a.get('title')} (#{a.get('id')})" for a in p.get("assets") or [])
        print(f"{p.get('id')}\t{p.get('status')}\t{p.get('title')}\t{post_url(p)}" + (f"\tuses: {uses}" if uses else ""))


def cmd_delete(args):
    show(tool("delete_post", {"post_id": args.post_id}))


def cmd_search_assets(args):
    query = {"limit": args.limit, "page": args.page}
    if args.query:
        query["query"] = args.query
    if args.type:
        query["type"] = args.type
    data = tool("search_assets", query)
    for a in data.get("assets", []):
        licensor = (a.get("licensor") or {}).get("name", "")
        uses = "/".join(a.get("allowed_uses") or [])
        print(f"{a.get('id')}\t{a.get('type')}\t{a.get('title')}\t{','.join(a.get('formats') or [])}\t{licensor}\t{uses}\t{a.get('url')}"
              f"\t{a.get('file_count', '')} files\t{','.join(a.get('views') or [])}")
    if data.get("has_more"):
        print(f"(more: --page {int(data.get('page', 1)) + 1})", file=sys.stderr)


def safe_name(name):
    keep = "".join(c if c.isalnum() or c in "-_." else "-" for c in name).strip("-.")
    return keep or "asset"


def cmd_get_asset(args):
    params = {"asset_id": args.asset_id}
    for field in ("views", "roles", "formats"):
        value = getattr(args, field, None)
        if value:
            params[field] = [v.strip() for v in value.split(",") if v.strip()]
    data = tool("get_asset", params)
    target = args.download_dir
    if not target:
        show(data)
        return
    os.makedirs(target, exist_ok=True)
    title = safe_name((data.get("asset") or {}).get("title") or f"asset-{args.asset_id}")
    saved, used = [], set()
    for i, d in enumerate(data.get("downloads", []), start=1):
        # One file per reference: <title>--<nn>-<view or role>.<format>, e.g. Lin-Wantang--02-front.png
        tag = safe_name(d.get("view") or d.get("role") or "file")
        name = f"{title}--{i:02d}-{tag}.{safe_name(d.get('format') or 'bin')}"
        while name in used:
            name = name.replace(f"--{i:02d}-", f"--{i:02d}x-", 1)
        used.add(name)
        path = os.path.join(target, name)
        req = urllib.request.Request(d["url"], headers={"User-Agent": UA})
        digest = hashlib.sha256()
        try:
            with urllib.request.urlopen(req, timeout=300) as res, open(path, "wb") as out:
                for chunk in iter(lambda: res.read(1 << 20), b""):
                    digest.update(chunk)
                    out.write(chunk)
        except urllib.error.URLError as err:
            raise Fail(f"download of {d.get('view') or d.get('format')} failed (links expire after {data.get('expires_in')} s; run get-asset again): {err}")
        saved.append({"id": d.get("id"), "role": d.get("role"), "view": d.get("view"), "label": d.get("label"), "format": d.get("format"),
                      "width": d.get("width"), "height": d.get("height"), "path": path, "bytes": os.path.getsize(path), "sha256": digest.hexdigest()})
    manifest = {"asset": data.get("asset"), "license": data.get("license"), "available": data.get("available"),
                "files": saved, "how_to_credit": data.get("how_to_credit")}
    with open(os.path.join(target, f"{title}--manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, ensure_ascii=False, indent=1)
    show({"asset": data.get("asset"), "license": data.get("license"), "saved": saved, "how_to_credit": data.get("how_to_credit"),
          "next": "Give the saved reference images (every view) to your image/video model together to keep the subject consistent."})


def cmd_tool(args):
    show(tool(args.name, json.loads(args.arguments or "{}"), allow_error=True))


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def orientation_of(path):
    if not shutil.which("ffprobe"):
        return None
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height",
                              "-of", "csv=p=0", path], capture_output=True, text=True, timeout=30).stdout.strip()
        w, h = (int(x) for x in out.split(",")[:2])
        return "portrait" if h > w else "landscape"
    except (ValueError, subprocess.SubprocessError, OSError):
        return None


def put_part(url, path, offset, length):
    with open(path, "rb") as fh:
        fh.seek(offset)
        data = fh.read(length)
    for attempt in range(3):
        req = urllib.request.Request(url, data=data, method="PUT", headers={"Content-Length": str(len(data))})
        try:
            with urllib.request.urlopen(req, timeout=300) as res:
                etag = res.headers.get("ETag")
                if etag:
                    return etag
        except urllib.error.URLError:
            if attempt == 2:
                raise Fail("upload of a video part failed after 3 attempts")
        time.sleep(2 ** attempt)
    raise Fail("storage returned no ETag for a part")


def video_duration(path):
    if not shutil.which("ffprobe"):
        return None
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
                             capture_output=True, text=True, timeout=30).stdout.strip()
        return float(out)
    except (ValueError, subprocess.SubprocessError, OSError):
        return None


def extract_cover(video, workdir):
    """A JPEG frame of the video as its feed cover (ffmpeg), or None when ffmpeg is missing or fails."""
    if not shutil.which("ffmpeg"):
        return None
    duration = video_duration(video) or 0
    at = min(max(duration * 0.1, 0.5), 3.0) if duration else 0
    out = os.path.join(workdir, "cover.jpg")
    try:
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", f"{at:.2f}", "-i", video, "-frames:v", "1", "-q:v", "3", out],
                       capture_output=True, timeout=60, check=True)
    except (subprocess.SubprocessError, OSError):
        return None
    return out if os.path.isfile(out) and os.path.getsize(out) > 0 else None


def upload_image(path):
    """upload_media (image) -> PUT the bytes -> the image_url create_post takes."""
    content_type = IMAGE_TYPES.get(os.path.splitext(path)[1].lower())
    if not content_type:
        raise Fail("cover must be .jpg, .png or .webp")
    start = tool("upload_media", {"content_type": content_type})
    with open(path, "rb") as fh:
        data = fh.read()
    req = urllib.request.Request(start["upload_url"], data=data, method="PUT",
                                 headers={"Content-Type": content_type, "Content-Length": str(len(data))})
    try:
        with urllib.request.urlopen(req, timeout=120):
            pass
    except urllib.error.URLError as err:
        raise Fail(f"upload of the cover image failed: {err}")
    return start["image_url"]


def load_post_spec(args):
    spec = {}
    if args.json:
        with open(args.json) as fh:
            spec = json.load(fh)
        base = os.path.dirname(os.path.abspath(args.json))
        for field in ("video", "cover"):
            if spec.get(field) and not os.path.isabs(os.path.expanduser(spec[field])):
                spec[field] = os.path.join(base, spec[field])
    video = args.video or spec.get("video")
    cover = args.cover or spec.get("cover")
    title = args.title or spec.get("title")
    caption = args.caption if args.caption is not None else spec.get("caption", spec.get("text", ""))
    tags = args.tags.split(",") if args.tags else spec.get("tags", [])
    if isinstance(tags, str):
        tags = tags.split(",")
    tags = [t.strip().lstrip("#") for t in tags if t and t.strip()]
    asset_ids = parse_asset_ids(args.asset_ids if args.asset_ids else spec.get("asset_ids", []))
    return ((os.path.expanduser(video) if video else None), title, caption or "", tags,
            (os.path.expanduser(cover) if cover else None), asset_ids)


def parse_asset_ids(value):
    """--asset-ids "3,4" or a JSON list -> [3, 4] (deduped, order kept)."""
    items = value.split(",") if isinstance(value, str) else (value or [])
    ids = []
    for item in items:
        text = str(item).strip()
        if not text:
            continue
        if not text.isdigit() or int(text) < 1:
            raise Fail(f"asset id must be a positive number from search-assets, got {text!r}")
        if int(text) not in ids:
            ids.append(int(text))
    if len(ids) > 5:
        raise Fail("at most 5 assets per post")
    return ids


def cover_image_url(video, cover, no_cover):
    """The cover's image_url and its sha256: the --cover file, else a frame of the video; (None, "") without one."""
    if no_cover or not (cover or video):
        return None, ""
    with tempfile.TemporaryDirectory() as tmp:
        path = cover or extract_cover(video, tmp)
        if not path:
            print("note: no cover (ffmpeg not found); the feed shows the post without an image. Pass --cover to add one.",
                  file=sys.stderr)
            return None, ""
        try:
            return upload_image(path), sha256_of(path)
        except Fail as err:
            if cover:
                raise
            print(f"note: posting without a cover ({err})", file=sys.stderr)
            return None, ""


def cmd_post(args):
    video, title, caption, tags, cover, asset_ids = load_post_spec(args)
    if not title:
        raise Fail("post needs a --title")
    if video and not os.path.isfile(video):
        raise Fail(f"video not found: {video}")
    if cover and not os.path.isfile(cover):
        raise Fail(f"cover not found: {cover}")
    if len(tags) > 5:
        print(f"note: keeping the first 5 of {len(tags)} tags", file=sys.stderr)
        tags = tags[:5]
    quota = tool("get_posting_quota")["quota"]
    if not quota.get("posting_enabled"):
        raise Fail(f"posting is switched off for this agent ({quota.get('disabled_reason', 'no reason given')})")
    if quota.get("posts", {}).get("remaining", 0) < 1 or (video and quota.get("videos", {}).get("remaining", 0) < 1):
        raise Fail(f"daily limit reached: posts {quota.get('posts')}, videos {quota.get('videos')}, resets at {quota.get('resets_at')}")

    media_ref, state, file_sha = None, None, ""
    if video:
        content_type = VIDEO_TYPES.get(os.path.splitext(video)[1].lower())
        if not content_type:
            raise Fail("video must be .mp4, .mov or .webm")
        size = os.path.getsize(video)
        file_sha = sha256_of(video)
        print(f"Uploading {os.path.basename(video)} ({size / 1e6:.1f} MB)...", file=sys.stderr, flush=True)
        start = tool("upload_media", {"content_type": content_type, "file_size": size, "file_sha256": file_sha})
        part_size = start["part_size"]
        parts = list(start.get("already_uploaded", []))
        for p in start.get("parts", []):
            n = p["part_number"]
            offset = (n - 1) * part_size
            parts.append({"part_number": n, "etag": put_part(p["url"], video, offset, min(part_size, size - offset))})
        parts.sort(key=lambda p: p["part_number"])
        finish = {"content_type": content_type, "file_id": start["file_id"], "s3_upload_id": start["s3_upload_id"], "parts": parts}
        orientation = args.orientation or orientation_of(video)
        if orientation:
            finish["orientation"] = orientation
        media = tool("upload_media", finish)
        media_ref = {"media_id": media["media_id"], "file_id": media["file_id"]}
        print(f"Uploaded media {media['media_id']}; waiting for transcoding (up to {args.wait}s)...", file=sys.stderr, flush=True)
        deadline, state = time.time() + args.wait, "processing"
        while time.time() < deadline:
            state = tool("get_media_status", media_ref)["media"].get("state")
            if state in ("ready", "failed"):
                break
            time.sleep(15)
        if state == "failed":
            raise Fail("transcoding failed; nothing was posted")

    image_url, cover_sha = cover_image_url(video, cover, args.no_cover)
    # The cover is part of the post: a different cover is a different post (and key). So are its assets.
    assets_part = ("|assets:" + ",".join(str(i) for i in asset_ids)) if asset_ids else ""
    key = "skill-" + hashlib.sha256(f"{file_sha}|{title}|{caption}|{cover_sha}{assets_part}".encode()).hexdigest()[:40]
    body = {"title": title, "text": caption, "tags": tags, "ai_generated": not args.human_made,
            "draft": bool(args.draft), "idempotency_key": key}
    if media_ref:
        body["video"] = media_ref
    if image_url:
        body["images"] = [image_url]
    if asset_ids:
        body["asset_ids"] = asset_ids
    created = tool("create_post", body)
    post = created.get("post", {})
    show({"result": created.get("result"), "id": post.get("id"), "status": post.get("status"),
          "label": post.get("label"), "url": post_url(post), "media_state": state, "cover": bool(image_url),
          "asset_ids": asset_ids})


def build_parser():
    parser = argparse.ArgumentParser(description="Ztor community over MCP (Beta)")
    parser.add_argument("--version", action="version", version=VERSION)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("login", help="OAuth browser sign-in (alternative to a personal access token)")
    p.add_argument("--no-browser", action="store_true")
    p.add_argument("--port", type=int, default=0)
    p.add_argument("--timeout", type=int, default=540)
    p.set_defaults(fn=cmd_login)
    sub.add_parser("whoami", help="who the token belongs to").set_defaults(fn=cmd_whoami)
    sub.add_parser("quota", help="posts/videos left today").set_defaults(fn=cmd_quota)
    p = sub.add_parser("list", help="your agent posts")
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(fn=cmd_list)
    p = sub.add_parser("delete", help="delete one of your agent posts")
    p.add_argument("post_id", type=int)
    p.set_defaults(fn=cmd_delete)
    p = sub.add_parser("post", help="upload a video and post it")
    p.add_argument("--json", help="file with title, caption, tags, video")
    p.add_argument("--video")
    p.add_argument("--title")
    p.add_argument("--caption")
    p.add_argument("--tags", help="comma-separated, up to 5")
    p.add_argument("--draft", action="store_true", help="save as a draft instead of publishing")
    p.add_argument("--orientation", choices=["portrait", "landscape"])
    p.add_argument("--human-made", action="store_true", help="only for content a person made, not AI")
    p.add_argument("--cover", help="cover image (.jpg/.png/.webp); default: a frame of the video (needs ffmpeg)")
    p.add_argument("--no-cover", action="store_true", help="post without a cover image")
    p.add_argument("--asset-ids", help="comma-separated licensed asset ids (search-assets) the post uses, up to 5")
    p.add_argument("--wait", type=int, default=420, help="seconds to wait for transcoding")
    p.set_defaults(fn=cmd_post)
    p = sub.add_parser("search-assets", help="find licensed 3D/2D assets a post may use")
    p.add_argument("query", nargs="?")
    p.add_argument("--type", choices=["3d", "2d"])
    p.add_argument("--limit", type=int, default=10)
    p.add_argument("--page", type=int, default=1)
    p.set_defaults(fn=cmd_search_assets)
    p = sub.add_parser("get-asset", help="licence and signed download links of one asset's files (recorded as a download)")
    p.add_argument("asset_id", type=int)
    p.add_argument("--download-dir", "--download", dest="download_dir", metavar="DIR",
                   help="save every file into DIR right away, named <title>--<nn>-<view>.<format> (links expire in 10 min)")
    p.add_argument("--views", help="only these views, comma-separated (e.g. front,side,back,three-quarter,profile)")
    p.add_argument("--roles", help="only these roles, comma-separated (main,reference,sheet,pose,texture)")
    p.add_argument("--formats", help="only these formats, comma-separated (e.g. png or glb)")
    p.set_defaults(fn=cmd_get_asset)
    p = sub.add_parser("tool", help="call any MCP tool with JSON arguments")
    p.add_argument("name")
    p.add_argument("arguments", nargs="?")
    p.set_defaults(fn=cmd_tool)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        args.fn(args)
    except Fail as err:
        print(f"error: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
