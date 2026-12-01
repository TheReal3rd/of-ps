from fastapi import FastAPI, Request, Response, HTTPException, status
from fastapi.responses import JSONResponse, PlainTextResponse, FileResponse
from fastapi.middleware.cors import CORSMiddleware
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel
from pathlib import Path
import json
import logging
import time
import uvicorn
import os
from urllib.parse import urlencode

from http_server.handlers.dispatch_handler import DispatchHandler
from http_server.handlers.oauth_handler import OAuthHandler
import utils.db as db
from config import Config
from utils import login_security

logger = logging.getLogger(__name__)

APP_DIR = Path("resources").resolve()
WEBSTATIC_DIR = APP_DIR / "webstatic"
ASSETS_DIR = APP_DIR / "assets"

app = FastAPI(title="gadget")


def _cors_origins() -> list[str]:
    """Same-origin oauth + optional OF_CORS_ORIGINS (comma-separated).

    Avoid allow_origins=['*'] with credentials — browsers treat that as open CORS.
    """
    origins: list[str] = []
    extra = os.environ.get("OF_CORS_ORIGINS") or ""
    for part in extra.split(","):
        o = part.strip().rstrip("/")
        if o:
            origins.append(o)
    try:
        base = login_security.public_base_url().rstrip("/")
        origins.append(base)
    except Exception:
        pass
    ip = str(getattr(Config, "GAME_SERVER_GADGET_IP", "") or "127.0.0.1").strip()
    port = int(getattr(Config, "HTTP_PORT", 21000) or 21000)
    for host in {ip, "127.0.0.1", "localhost"}:
        if not host:
            continue
        origins.append(f"http://{host}:{port}")
        origins.append(f"https://{host}:{port}")
    # Preserve order, drop empties/dupes.
    out: list[str] = []
    seen = set()
    for o in origins:
        if o and o not in seen:
            seen.add(o)
            out.append(o)
    return out or ["http://127.0.0.1:21000"]


app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

_HTTP_LOG_SKIP = ("/Resources/", "/Packages/", "/CodePatchTest/", "/assets/")


@app.middleware("http")
async def _debug_http_log(request: Request, call_next):
    path = request.url.path
    if "onlineHeartbeat" in path or path.startswith(_HTTP_LOG_SKIP):
        return await call_next(request)
    started = time.perf_counter()
    status_code = 500
    error = ""
    try:
        response = await call_next(request)
        status_code = int(getattr(response, "status_code", 0) or 0)
        return response
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        try:
            from utils import debug_log

            debug_log.http_action(
                request.method,
                path,
                status_code,
                (time.perf_counter() - started) * 1000,
                error,
            )
        except Exception:
            pass


def _json(data: dict, status_code: int = 200) -> JSONResponse:
    return JSONResponse(
        data, status_code=status_code, headers=login_security.security_headers()
    )


def _peer_host(request: Request) -> str:
    """Raw TCP peer address. Relay-forwarded requests arrive from 127.0.0.1,
    which is how a relay/local client is told to stay on loopback. Do not use
    X-Forwarded-For here: the landing decision must reflect the real socket."""
    client = getattr(request, "client", None)
    return str(getattr(client, "host", "") or "") if client else ""


def _rate_limited(request: Request, bucket: str):
    ip = login_security.client_ip(request)
    ok, retry = login_security.rate_limit_ok(bucket, ip)
    if ok:
        return None
    return _json(
        {
            "success": False,
            "msg": f"Too many attempts. Try again in {retry}s.",
        },
        status_code=429,
    )


class LoginRequest(BaseModel):
    username: str
    password: str


class SendCodeRequest(BaseModel):
    email: str


class RegisterRequest(BaseModel):
    email: str
    code: str
    username: str
    password: str


def millis() -> int:
    return round(time.time() * 1000)


def _login_success_payload(user: dict) -> dict:
    uid = str(user["id"])
    username = user["username"]
    user_token = user["user_token"]

    # The Steam patch rejects unnamed characters; use the account name at creation.
    player_id = db.get_player_id(user["id"])
    if not db.get_players_info(player_id, "player_name")[0]:
        if not username or len(username.encode("utf-8")) > 48:
            return {
                "success": False,
                "msg": "Username must be between 1 and 48 bytes.",
            }
        if db.get_player_name_exists(username):
            return {
                "success": False,
                "msg": "Username is already used as a player name.",
            }
        db.set_players_info(player_id, "player_name", username)
        if not Config.SKIP_QUESTS:
            db.set_kv(player_id, "profile", "tutorial_pending", 1)

    success_url = "/loginSuccess.html?" + urlencode(
        {
            "uid": uid,
            "username": username,
            "userToken": user_token,
            "authToken": user_token,
            "timeleft": -1,
        }
    )
    return {"success": True, "successUrl": success_url}


@app.middleware("http")
async def normalize_path(request: Request, call_next):
    # Client URL patches / bad joins can produce "//openapi/oauth".
    path = request.scope.get("path") or ""
    if "//" in path:
        import re

        normalized = "/" + "/".join(p for p in path.split("/") if p)
        if normalized != path:
            request.scope["path"] = normalized
            if "raw_path" in request.scope:
                qs = request.scope.get("query_string") or b""
                request.scope["raw_path"] = normalized.encode("utf-8") + (
                    b"?" + qs if qs else b""
                )
    return await call_next(request)


@app.middleware("http")
async def log_requests(request: Request, call_next):
    start = time.time()
    response = await call_next(request)
    duration = (time.time() - start) * 1000.0
    logger.debug(
        "<< %s %s - %s (%.2f ms)",
        request.method,
        request.url.path,
        response.status_code,
        duration,
    )
    return response


@app.get("/", response_class=PlainTextResponse)
async def hello_world():
    return "hello, World"


def _version_parts() -> tuple[str, str, str]:
    """Client base version, package version, and the server's combined version."""
    full = str(Config.RES_VERSION)
    base, sep, package = full.partition("_")
    if not sep or not package:
        package = base
    client_root = Path(__file__).resolve().parents[2] / "OverField" / "launcher_Data"
    base_file = (
        client_root
        / "StreamingAssets"
        / "yoo"
        / "DefaultPackage"
        / "PackageManifest_DefaultPackage.version"
    )
    package_file = (
        client_root
        / "yoo"
        / "DefaultPackage"
        / "ManifestFiles"
        / "PackageManifest_DefaultPackage.version"
    )
    if base_file.is_file():
        text = base_file.read_text(encoding="utf-8").strip()
        if text:
            base = text
    if package_file.is_file():
        text = package_file.read_text(encoding="utf-8").strip()
        if text:
            package = text
    # One version for the check: the server string if it already matches, else
    # the client pair so the document does not ask for a different build.
    if full == f"{base}_{package}":
        server_version = full
    else:
        server_version = f"{base}_{package}"
    return base, package, server_version


def force_update_config() -> dict:
    """Same shape as the official CDN file, with this build's versions.

    SkipUrl stays empty so a matching version does not open a store page.
    """
    base, package, server_version = _version_parts()
    channels = []
    for account_type in (9999, 16666):
        channels.append(
            {
                "AccountType": account_type,
                "CpsId": "",
                "SkipUrl": "",
                "ForceUpdateTip": "",
                "ProgramVersion": base,
                "PackageVersion": package,
                "ServerVersion": server_version,
            }
        )
    return {"ChannelForceUpdateConfigs": channels}


def _official_update_domain(name: str) -> bool:
    host = str(name or "").strip().strip(".").lower()
    return host.endswith(("inutan.com", "volces.com", "volcengineapi.com"))


@app.api_route("/resolve", methods=["GET", "POST"])
async def httpdns_resolve(request: Request):
    """Answer HttpDNS with this server for official update domains only."""
    domain = str(request.query_params.get("domain") or "")
    host = login_security.client_reachable_host(
        request.headers.get("host", ""), _peer_host(request)
    )
    official = _official_update_domain(domain)
    ips = [host] if official else []
    logger.info("httpdns %s -> %s", domain or "(empty)", ips or "ignored")
    return JSONResponse({"host": domain, "ips": ips, "ttl": 60, "cip": host})


@app.post("/dispatch/client_hot_update")
async def route_client_hot_update(request: Request):
    return JSONResponse(
        DispatchHandler.hot_update(
            request.headers.get("host", ""), _peer_host(request)
        )
    )


@app.get("/Resources/{version:path}/{filename:path}")
async def get_image(version: str, filename: str, request: Request):
    target = os.path.abspath(os.path.join(ASSETS_DIR, version, filename))
    if (
        not target.startswith(os.path.abspath(ASSETS_DIR) + os.sep)
        and os.path.abspath(ASSETS_DIR) != target
    ):
        # 不是子路径，拒绝
        raise HTTPException(status_code=400, detail="Illegal path")
    # 检查文件是否存在
    if not os.path.exists(target) or not os.path.isfile(target):
        # Visible at default log level so maintainers can see the exact URL
        # layout the client asks for (tools/custom_update/README.md).
        logger.warning("update CDN miss: /Resources/%s/%s", version, filename)
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(path=target, filename=os.path.basename(target))


@app.get("/content/manifest")
async def content_manifest():
    """Optional launcher packs. An empty pack list changes no game files."""
    from utils import content_catalog

    try:
        body = content_catalog.manifest()
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    body.pop("_files", None)
    return JSONResponse(body)


@app.get("/content/files/{name}")
async def content_file(name: str):
    from utils import content_catalog

    blob = content_catalog.generated_bytes(name)
    if blob is not None:
        return Response(content=blob, media_type="application/json")
    try:
        path = content_catalog.file_for(name)
    except (FileNotFoundError, ValueError):
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(path=path, filename=path.name)


def _safe_resource_file(*parts: str) -> Path:
    """Resolve a file under resources/ without path traversal."""
    root = APP_DIR.resolve()
    target = (root.joinpath(*parts)).resolve()
    if not str(target).startswith(str(root) + os.sep) and target != root:
        raise HTTPException(status_code=400, detail="Illegal path")
    if not target.is_file():
        logger.warning("update CDN miss: /%s", "/".join(parts))
        raise HTTPException(status_code=404, detail="File not found")
    return target


@app.get("/Packages/{path:path}")
async def packages_cdn(path: str, request: Request):
    """Local stand-in for cdn-of-global.inutan.com/Packages (ForceUpdateConfig)."""
    logger.info(
        "update request %s %s from %s (official CDN not used)",
        request.method,
        request.url.path,
        request.client.host if request.client else "",
    )
    if Path(path).name == "ForceUpdateConfig.json":
        body = force_update_config()
        row = body["ChannelForceUpdateConfigs"][0]
        logger.info(
            "ForceUpdateConfig program=%s package=%s server=%s",
            row["ProgramVersion"],
            row["PackageVersion"],
            row["ServerVersion"],
        )
        return JSONResponse(body)
    return FileResponse(path=_safe_resource_file("Packages", path))


@app.get("/CodePatchTest/{path:path}")
async def codepatch_cdn(path: str):
    """Local stand-in for Volces/inutan CodePatchTest CDN."""
    return FileResponse(path=_safe_resource_file("CodePatchTest", path))


@app.get("/CodePatchTest/")
async def codepatch_cdn_root():
    # Trailing-slash pad from HTTPS→HTTP metadata rewrite.
    raise HTTPException(status_code=404, detail="No code patch")


@app.post("/dispatch/region_info")
async def route_region_info(request: Request):
    return JSONResponse(
        DispatchHandler.region_info(
            request.headers.get("host", ""), _peer_host(request)
        )
    )


# ---- Photo share CDN (region_info.photo_share_cdn_url → /cn_prod_main) ----
_PHOTO_CDN_ROOT = Path("data/photos").resolve()
_PHOTO_CDN_MAX_BYTES = 32 * 1024 * 1024
_PHOTO_MEM: dict[str, tuple[int, bytes, str]] = {}
_PHOTO_MEM_MAX = 48


def _photo_media_type(data: bytes, name: str = "") -> str:
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    lower = name.lower()
    if lower.endswith(".png"):
        return "image/png"
    if lower.endswith(".jpg") or lower.endswith(".jpeg"):
        return "image/jpeg"
    if lower.endswith(".webp"):
        return "image/webp"
    return "application/octet-stream"


def _photo_ext(data: bytes) -> str:
    kind = _photo_media_type(data)
    return { "image/webp": ".webp", "image/png": ".png", "image/jpeg": ".jpg" }.get(kind, "")


def store_photo_bytes(code, data: bytes) -> None:
    """Write the upload unchanged. A second name matches the CDN url the client requests."""
    _PHOTO_CDN_ROOT.mkdir(parents=True, exist_ok=True)
    raw = bytes(data or b"")
    (_PHOTO_CDN_ROOT / f"{code}.bin").write_bytes(raw)
    ext = _photo_ext(raw)
    if ext:
        (_PHOTO_CDN_ROOT / f"{code}{ext}").write_bytes(raw)
    _PHOTO_MEM.clear()


def _photo_code_name(path: str) -> str:
    name = Path(path).name
    if "." in name:
        name = name.split(".", 1)[0]
    return name


def _photo_resolve(path: str) -> Path | None:
    direct = _photo_cdn_target(path)
    if direct.is_file() and direct.stat().st_size > 0:
        return direct
    code = _photo_code_name(path)
    if not code or code in (".", ".."):
        return None
    found = []
    for ext in (".webp", ".png", ".jpg", ".jpeg", ".bin"):
        cand = _photo_cdn_target(f"{code}{ext}")
        if cand.is_file() and cand.stat().st_size > 0:
            found.append(cand)
    if not found:
        return None
    return max(found, key=lambda item: item.stat().st_size)


def _photo_cached(path: Path) -> tuple[bytes, str]:
    key = str(path)
    mtime = path.stat().st_mtime_ns
    hit = _PHOTO_MEM.get(key)
    if hit and hit[0] == mtime:
        _PHOTO_MEM.pop(key)
        _PHOTO_MEM[key] = hit
        return hit[1], hit[2]
    data = path.read_bytes()
    media = _photo_media_type(data, path.name)
    _PHOTO_MEM[key] = (mtime, data, media)
    while len(_PHOTO_MEM) > _PHOTO_MEM_MAX:
        _PHOTO_MEM.pop(next(iter(_PHOTO_MEM)))
    return data, media


def _photo_cdn_target(path: str) -> Path:
    safe = Path(path)
    if safe.is_absolute() or ".." in safe.parts:
        raise HTTPException(status_code=400, detail="Illegal path")
    root = _PHOTO_CDN_ROOT
    target = (root / safe).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        raise HTTPException(status_code=400, detail="Illegal path") from None
    return target


def _photo_cdn_client_is_local(request: Request) -> bool:
    """Non-image writes stay on loopback."""
    host = ""
    if request.client is not None:
        host = str(request.client.host or "")
    if host in ("127.0.0.1", "::1", "localhost"):
        return True
    try:
        import ipaddress

        return ipaddress.ip_address(host).is_loopback
    except Exception:
        return False


@app.api_route(
    "/cn_prod_main/{path:path}",
    methods=["GET", "PUT", "POST", "HEAD", "OPTIONS"],
)
async def photo_cdn(path: str, request: Request):
    """Serve the original photo bytes for the client's CDN url."""
    if request.method == "OPTIONS":
        return Response(status_code=204)
    target = _photo_cdn_target(path)
    if request.method in ("PUT", "POST"):
        cl = request.headers.get("content-length")
        if cl is not None:
            try:
                if int(cl) > _PHOTO_CDN_MAX_BYTES:
                    raise HTTPException(status_code=413, detail="Payload too large")
            except ValueError:
                raise HTTPException(status_code=400, detail="Bad Content-Length")
        body = await request.body()
        body = body or b""
        if len(body) > _PHOTO_CDN_MAX_BYTES:
            raise HTTPException(status_code=413, detail="Payload too large")
        if _photo_media_type(body) == "application/octet-stream" and not _photo_cdn_client_is_local(request):
            raise HTTPException(status_code=415, detail="Photo upload must be an image")
        _PHOTO_CDN_ROOT.mkdir(parents=True, exist_ok=True)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)
        _PHOTO_MEM.pop(str(target), None)
        return JSONResponse({"status": True, "message": "ok", "path": path})
    if request.method in ("GET", "HEAD"):
        found = _photo_resolve(path)
        if found is None:
            raise HTTPException(status_code=404, detail="Not found")
        data, media = _photo_cached(found)
        headers = {
            "Cache-Control": "public, max-age=86400",
            "Content-Length": str(len(data)),
        }
        if request.method == "HEAD":
            return Response(status_code=200, media_type=media, headers=headers)
        return Response(content=data, media_type=media, headers=headers)
    raise HTTPException(status_code=405, detail="Method not allowed")


@app.post("/dispatch/get_notice_url_list")
async def get_notice_url_list():
    return JSONResponse({"data": []})


@app.post("/dispatch/get_notice_list")
async def get_notice_list():
    t = millis()
    return JSONResponse({"data": [], "serverTime": t})


@app.get("/config")
async def get_config():
    t = millis()
    return JSONResponse(
        {
            "code": 0,
            "data": {
                "server_timestamp": t,
                "sync_batch_size": 100,
                "sync_interval": 90,
            },
            "msg": "",
        }
    )


def _heartbeat_ok():
    return JSONResponse(
        {"status": True, "data": {"needLogout": 0, "needLogoutTip": 0}, "message": ""}
    )


@app.get("/onlineHeartbeat")
@app.post("/onlineHeartbeat")
async def online_heartbeat():
    return _heartbeat_ok()


@app.get("/userCenter/onlineHeartbeat")
@app.post("/userCenter/onlineHeartbeat")
async def user_center_online_heartbeat():
    # QuickSDK / PC SDK calls this path after loginSuccess.
    return _heartbeat_ok()


@app.api_route("/openCenter/checkToken", methods=["GET", "POST"])
async def open_center_check_token(request: Request):
    """SDK token verification. Always accept when VERIFY_TOKEN is False."""
    from urllib.parse import parse_qs

    uid = request.query_params.get("uid")
    auth_token = request.query_params.get("authToken") or request.query_params.get(
        "token"
    )
    if request.method == "POST":
        raw = await request.body()
        text = raw.decode("utf-8", errors="ignore") if raw else ""
        ctype = (request.headers.get("content-type") or "").lower()
        params = {}
        if "application/json" in ctype and text:
            try:
                params = json.loads(text)
            except Exception:
                params = {}
        else:
            params = {k: v[0] if v else "" for k, v in parse_qs(text).items()}
        uid = params.get("uid", uid)
        auth_token = params.get("authToken") or params.get("token") or auth_token

    ok = True
    if login_security.verify_token_enabled():
        # Fail closed: missing credentials must not authenticate.
        if uid in (None, "") or auth_token in (None, ""):
            ok = False
        else:
            try:
                ok = bool(db.verify_sdk_user_info(int(uid), str(auth_token)))
            except Exception:
                ok = False

    if not ok:
        return JSONResponse(
            {"status": False, "message": "tokenUidError", "data": []},
            status_code=200,
            headers=login_security.security_headers(),
        )
    return JSONResponse(
        {
            "status": True,
            "message": "",
            "data": {
                "uid": int(uid) if uid not in (None, "") else 0,
                "token": auth_token or "",
                "timeleft": -1,
            },
        },
        headers=login_security.security_headers(),
    )


@app.api_route("/openCenter/getPayUrl", methods=["GET", "POST"])
async def open_center_get_pay_url():
    return JSONResponse(
        {"status": True, "data": {"orderNo": None, "payUrl": ""}, "message": ""}
    )


@app.get("/openCenter/index")
async def open_center_index():
    return PlainTextResponse("ok")


@app.post("/openCenter/setGameRoleInfo")
async def set_game_role_info():
    return JSONResponse({"code": 0, "status": True, "message": ""})


@app.post("/sync")
async def sync_endpoint():
    return JSONResponse({"status": True, "data": None, "message": "role up success"})


@app.post("/dispatch/get_login_url_list")
async def dispatch_get_login_url_list(request: Request):
    # Same host the hop already used. A gadget IP here sends the client off
    # loopback; numeric addresses are not redirected, so it then uses the
    # baked-in official login server and never enters the private tutorial.
    host = login_security.client_reachable_host(
        request.headers.get("host", ""), _peer_host(request)
    )
    local = f"{login_security.public_scheme()}://{host}:{Config.HTTP_PORT}"
    return JSONResponse(
        {
            "status": True,
            "message": "success",
            "data": [
                {
                    "login_url": f"{local}/openapi/oauth",
                    "name": "local",
                }
            ],
        }
    )


@app.get("/open/oauth")
async def open_oauth():
    return OAuthHandler.oauth_page(WEBSTATIC_DIR)


@app.get("/openapi/oauth")
async def openapi_oauth():
    return OAuthHandler.oauth_page(WEBSTATIC_DIR)


@app.get("/loginCancel.html")
async def login_cancel():
    return Response(content="", status_code=200)


@app.get("/api/auth/mode")
async def api_auth_mode():
    """Tell the oauth page whether email registration is required."""
    from utils import server_options

    cfg = server_options.email_login()
    enabled = bool(cfg.get("enabled", False))
    return _json(
        {
            "email_login": enabled,
            "mode": "email" if enabled else "testing",
            "code_length": int(cfg.get("code_length") or 6),
            "resend_cooldown_sec": int(cfg.get("resend_cooldown_sec") or 60),
            "ssl": login_security.ssl_enabled(),
            "min_password_length": login_security.min_password_length(),
            "allow_remember_password": login_security.remember_password_allowed(),
            "verify_token": login_security.verify_token_enabled(),
        }
    )


@app.post("/api/auth/send_code")
async def api_auth_send_code(request: Request, body: SendCodeRequest):
    from utils import email_auth, server_options

    limited = _rate_limited(request, "send_code")
    if limited is not None:
        return limited

    if not server_options.email_login_enabled():
        return _json({"success": False, "msg": "Email login is disabled."})
    email = email_auth.normalize_email(body.email)
    # Generic response — do not reveal whether the email is already registered.
    generic = {
        "success": True,
        "msg": "If this email can register, a verification code was sent.",
    }
    if not email_auth.is_valid_email(email):
        return _json({"success": False, "msg": "Invalid email address."})
    if db.email_taken(email):
        return _json(generic)
    # SMTP send can block for up to 30s; keep it off the event loop so one slow
    # or unreachable mail server cannot freeze every other HTTP request.
    ok, msg = await run_in_threadpool(email_auth.send_register_code, email)
    if not ok and "wait" in (msg or "").lower():
        return _json({"success": False, "msg": msg})
    return _json(generic if ok else {"success": False, "msg": msg})


@app.post("/api/register")
async def api_register(request: Request, body: RegisterRequest):
    from utils import email_auth, server_options

    limited = _rate_limited(request, "register")
    if limited is not None:
        return limited

    if not server_options.email_login_enabled():
        return _json(
            {
                "success": False,
                "msg": "Email registration is disabled. Use the testing login.",
            }
        )

    email = email_auth.normalize_email(body.email)
    username = str(body.username or "").strip()
    password = str(body.password or "")
    code = str(body.code or "").strip()
    min_len = login_security.min_password_length()

    if not email_auth.is_valid_email(email):
        return _json({"success": False, "msg": "Invalid email address."})
    if not username:
        return _json({"success": False, "msg": "Please enter a username."})
    if len(username.encode("utf-8")) > 48:
        return _json({"success": False, "msg": "Username must be at most 48 bytes."})
    if not password or len(password) < min_len:
        return _json(
            {
                "success": False,
                "msg": f"Password must be at least {min_len} characters.",
            }
        )
    if db.username_taken(username):
        return _json({"success": False, "msg": "Username is already taken."})
    if db.email_taken(email):
        return _json({"success": False, "msg": "This email is already registered."})
    if db.get_player_name_exists(username):
        return _json(
            {"success": False, "msg": "Username is already used as a player name."}
        )

    ok, msg = email_auth.verify_register_code(email, code)
    if not ok:
        return _json({"success": False, "msg": msg})

    # Password hashing (pbkdf2) is CPU heavy; run it off the event loop.
    user = await run_in_threadpool(db.register_sdk_user, username, password, email)
    if not user:
        return _json({"success": False, "msg": "Could not create account. Try again."})
    return _json(_login_success_payload(user))


@app.post("/api/login")
async def api_login(request: Request, login: LoginRequest):
    from utils import server_options

    limited = _rate_limited(request, "login")
    if limited is not None:
        return limited

    # Uniform failure message — avoid username enumeration.
    fail_msg = "Incorrect username or password."
    if server_options.email_login_enabled():
        fail_msg = (
            "Incorrect username or password. "
            "New accounts must register with email."
        )
    elif not server_options.testing_auto_create_enabled():
        fail_msg = (
            "Incorrect username or password. "
            "Account auto-create is disabled."
        )

    # Cap testing-mode account sprawl before the heavyweight create path.
    username = str(login.username or "").strip()
    will_create = (
        not server_options.email_login_enabled()
        and server_options.testing_auto_create_enabled()
        and username
        and not db.username_taken(username)
    )
    if will_create:
        create_limited = _rate_limited(request, "create_account")
        if create_limited is not None:
            return create_limited

    # Verifies (and may create) with pbkdf2 hashing; keep it off the event loop.
    user = await run_in_threadpool(db.get_sdk_user_info, login.username, login.password)
    if not user:
        return _json({"success": False, "msg": fail_msg})

    return _json(_login_success_payload(user))


@app.get("/loginSuccess.html")
async def login_success():
    return Response(
        content="", status_code=200, headers=login_security.security_headers()
    )


_uvicorn = None


def stop() -> None:
    """Ask uvicorn to release the login port. Used by a soft reboot."""
    server = _uvicorn
    if server is not None:
        server.should_exit = True


def start():
    kwargs = {
        "app": "http_server.server:app",
        "host": Config.HTTP_HOST,
        "port": Config.HTTP_PORT,
        "log_level": "warning",
    }
    scheme = "http"
    if login_security.ssl_enabled():
        try:
            cert, key = login_security.ensure_ssl_certs()
            kwargs["ssl_certfile"] = str(cert)
            kwargs["ssl_keyfile"] = str(key)
            scheme = "https"
        except Exception:
            logger.exception(
                "TLS enabled but cert setup failed; refusing to start plaintext login"
            )
            raise
    logger.info(
        "HTTP server started at %s://%s:%s (login TLS %s)",
        scheme,
        Config.HTTP_HOST,
        Config.HTTP_PORT,
        "on" if scheme == "https" else "off",
    )
    global _uvicorn
    config = uvicorn.Config(**kwargs)
    server = uvicorn.Server(config)
    _uvicorn = server
    server.run()
