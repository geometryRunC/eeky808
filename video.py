"""Video embedder with admin-only accounts + S3 storage (Backblaze B2)."""
import os
import io
import re
import time
import secrets
import hashlib
import asyncio
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse, urlunparse, parse_qs, quote

import asyncpg
import httpx
from fastapi import APIRouter, Request, HTTPException, UploadFile, File
from fastapi.responses import (
    HTMLResponse, RedirectResponse, JSONResponse, Response, StreamingResponse, FileResponse,
)
from fastapi.templating import Jinja2Templates

import storage

try:
    from PIL import Image, ImageDraw, ImageFont
    _PIL = True
except ImportError:
    _PIL = False

BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=BASE_DIR / "templates")

router = APIRouter(prefix="/vid")
api_router = APIRouter(prefix="/api/vid")
watch_router = APIRouter()

_SESSION_COOKIE = "vid_token"
_SESSION_TTL = 60 * 60 * 24 * 7

_pool: Optional[asyncpg.Pool] = None
_init_lock = asyncio.Lock()
_session_cache: dict = {}
_CACHE_TTL = 30


# ---------- Pool / schema ----------
def _parse_dsn(raw: str):
    parsed = urlparse(raw)
    qs = parse_qs(parsed.query)
    sslmode = qs.get("sslmode", [""])[0]
    needs_ssl = sslmode in ("require", "verify-ca", "verify-full")
    clean = urlunparse(parsed._replace(query=""))
    return clean, needs_ssl


async def _ensure_pool() -> asyncpg.Pool:
    global _pool
    if _pool is not None:
        return _pool
    async with _init_lock:
        if _pool is not None:
            return _pool
        raw = os.getenv("DATABASE_URL", "")
        if not raw:
            raise RuntimeError("DATABASE_URL env var not set")
        clean_dsn, needs_ssl = _parse_dsn(raw)
        _pool = await asyncpg.create_pool(
            dsn=clean_dsn, min_size=1, max_size=5,
            ssl="require" if needs_ssl else None,
            command_timeout=15,
        )
        await _init_schema(_pool)
        await _bootstrap_admin(_pool)
        return _pool


async def _init_schema(pool):
    async with pool.acquire() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS vid_users (
                id SERIAL PRIMARY KEY,
                username TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                salt TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'user',
                created_at DOUBLE PRECISION NOT NULL
            );
        """)
        await conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS vid_users_username_lower_idx
            ON vid_users (LOWER(username));
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS vid_sessions (
                token TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES vid_users(id) ON DELETE CASCADE,
                created_at DOUBLE PRECISION NOT NULL
            );
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS videos (
                id SERIAL PRIMARY KEY,
                title TEXT NOT NULL,
                description TEXT,
                video_url TEXT NOT NULL,
                thumb_url TEXT,
                author_id INTEGER REFERENCES vid_users(id) ON DELETE SET NULL,
                created_at DOUBLE PRECISION NOT NULL
            );
        """)


async def _bootstrap_admin(pool):
    username = os.getenv("VID_ADMIN_USERNAME", "").strip()
    password = os.getenv("VID_ADMIN_PASSWORD", "")
    if not username or not password:
        print("[vid] VID_ADMIN_USERNAME/PASSWORD not set — no admin bootstrap")
        return
    if not re.match(r"^[A-Za-z0-9_]{3,20}$", username):
        print("[vid] invalid VID_ADMIN_USERNAME")
        return
    if len(password) < 6:
        print("[vid] VID_ADMIN_PASSWORD too short")
        return
    salt = secrets.token_bytes(16)
    pw_hash = _hash_pw(password, salt)
    async with pool.acquire() as conn:
        existing = await conn.fetchrow(
            "SELECT id FROM vid_users WHERE LOWER(username) = LOWER($1)", username
        )
        if existing:
            await conn.execute(
                "UPDATE vid_users SET password_hash=$1, salt=$2, role='admin' WHERE id=$3",
                pw_hash, salt.hex(), existing["id"],
            )
            print(f"[vid] updated admin '{username}'")
        else:
            await conn.execute(
                "INSERT INTO vid_users (username, password_hash, salt, role, created_at) "
                "VALUES ($1, $2, $3, 'admin', $4)",
                username, pw_hash, salt.hex(), time.time(),
            )
            print(f"[vid] created admin '{username}'")


# ---------- Auth ----------
def _hash_pw(pw: str, salt: bytes) -> str:
    return hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, 100_000).hex()


async def _create_user(pool, username, password, role="user"):
    if not re.match(r"^[A-Za-z0-9_]{3,20}$", username):
        raise HTTPException(400, "username: 3-20 letters/numbers/underscore")
    if len(password) < 6:
        raise HTTPException(400, "password must be 6+ chars")
    salt = secrets.token_bytes(16)
    pw_hash = _hash_pw(password, salt)
    async with pool.acquire() as conn:
        try:
            await conn.execute(
                "INSERT INTO vid_users (username, password_hash, salt, role, created_at) "
                "VALUES ($1, $2, $3, $4, $5)",
                username, pw_hash, salt.hex(), role, time.time(),
            )
        except asyncpg.UniqueViolationError:
            raise HTTPException(400, "username already taken")


async def _verify_login(pool, username, password):
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM vid_users WHERE LOWER(username) = LOWER($1)", username
        )
    if not row:
        return None
    salt = bytes.fromhex(row["salt"])
    if _hash_pw(password, salt) != row["password_hash"]:
        return None
    return dict(row)


async def _create_session(pool, user_id):
    token = secrets.token_urlsafe(32)
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO vid_sessions (token, user_id, created_at) VALUES ($1, $2, $3)",
            token, user_id, time.time(),
        )
    return token


async def _current_user(request, pool):
    token = request.cookies.get(_SESSION_COOKIE)
    if not token:
        return None
    now = time.time()
    cached = _session_cache.get(token)
    if cached and (now - cached["at"]) < _CACHE_TTL:
        return cached["user"]
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT u.* FROM vid_users u JOIN vid_sessions s ON s.user_id = u.id "
            "WHERE s.token = $1 AND s.created_at > $2",
            token, now - _SESSION_TTL,
        )
    if not row:
        _session_cache.pop(token, None)
        return None
    user = dict(row)
    _session_cache[token] = {"user": user, "at": now}
    return user


def _login_redirect(request):
    next_url = request.url.path
    if request.url.query:
        next_url += "?" + request.url.query
    return RedirectResponse(f"/vid/login?next={quote(next_url)}", status_code=303)


def _set_session_cookie(response, token):
    response.set_cookie(
        _SESSION_COOKIE, token,
        max_age=_SESSION_TTL, httponly=True, samesite="lax", path="/",
    )


# ---------- Thumbnails ----------
def _generate_thumbnail(title: str, size=(1280, 720)) -> bytes:
    if not _PIL:
        return b""
    w, h = size
    img = Image.new("RGB", size, (10, 10, 15))
    draw = ImageDraw.Draw(img)
    for y in range(h):
        t = y / h
        r = int(15 + 60 * t)
        g = int(15 + 30 * t)
        b = int(25 + 90 * t)
        draw.line([(0, y), (w, y)], fill=(r, g, b))
    cx, cy = w // 2, h // 2 - 40
    draw.polygon(
        [(cx - 50, cy - 70), (cx - 50, cy + 70), (cx + 80, cy)],
        fill=(255, 255, 255),
    )
    font = None
    for path in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
        "/Library/Fonts/Arial Bold.ttf",
    ):
        try:
            font = ImageFont.truetype(path, 44)
            break
        except Exception:
            continue
    if font is None:
        try:
            font = ImageFont.load_default()
        except Exception:
            font = None
    if font is not None:
        words = title.split() or [""]
        lines, cur = [], ""
        for word in words:
            test = (cur + " " + word).strip()
            try:
                tw = draw.textlength(test, font=font)
            except Exception:
                tw = len(test) * 20
            if tw > w - 160 and cur:
                lines.append(cur)
                cur = word
            else:
                cur = test
        if cur:
            lines.append(cur)
        y_off = cy + 120
        for line in lines[:3]:
            try:
                tw = draw.textlength(line, font=font)
            except Exception:
                tw = len(line) * 20
            draw.text(((w - tw) / 2, y_off), line, fill=(255, 255, 255), font=font)
            y_off += 56
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def _detect_video_type(url: str) -> str:
    u = url.lower()
    if u.endswith(".webm") or ".webm?" in u:
        return "video/webm"
    if u.endswith(".mov") or ".mov?" in u:
        return "video/quicktime"
    return "video/mp4"


def _get_proxy_url(request: Request, video_id: int) -> str:
    return str(request.url_for("vid_stream_proxy", vid=video_id))


# ---------- Routes ----------
@router.get("/", response_class=HTMLResponse)
@router.get("", response_class=HTMLResponse)
async def vid_index(request: Request):
    pool = await _ensure_pool()
    user = await _current_user(request, pool)
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT v.*, u.username FROM videos v
            LEFT JOIN vid_users u ON v.author_id = u.id
            ORDER BY v.created_at DESC LIMIT 100
        """)
    return templates.TemplateResponse(request, "vid_index.html", {
        "request": request, "user": user, "title": "videos - eeky808",
        "videos": [dict(r) for r in rows],
    })


@router.get("/login", response_class=HTMLResponse)
async def vid_login_page(request: Request, next: str = "/vid"):
    pool = await _ensure_pool()
    user = await _current_user(request, pool)
    if user:
        return RedirectResponse(next, status_code=303)
    return templates.TemplateResponse(request, "vid_login.html", {
        "request": request, "user": None, "title": "log in - videos",
        "next": next, "error": None,
    })


@router.post("/login")
async def vid_login(request: Request):
    pool = await _ensure_pool()
    form = await request.form()
    username = (form.get("username") or "").strip()
    password = form.get("password") or ""
    next_url = form.get("next") or "/vid"
    user = await _verify_login(pool, username, password)
    if not user:
        return templates.TemplateResponse(request, "vid_login.html", {
            "request": request, "user": None, "title": "log in - videos",
            "next": next_url, "error": "wrong username or password",
        }, status_code=400)
    token = await _create_session(pool, user["id"])
    resp = RedirectResponse(next_url, status_code=303)
    _set_session_cookie(resp, token)
    return resp


@router.post("/logout")
async def vid_logout(request: Request):
    pool = await _ensure_pool()
    token = request.cookies.get(_SESSION_COOKIE)
    if token:
        _session_cache.pop(token, None)
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM vid_sessions WHERE token = $1", token)
    resp = RedirectResponse("/vid", status_code=303)
    resp.delete_cookie(_SESSION_COOKIE, path="/")
    return resp


@router.get("/admin", response_class=HTMLResponse)
async def vid_admin(request: Request):
    pool = await _ensure_pool()
    user = await _current_user(request, pool)
    if not user or user["role"] != "admin":
        raise HTTPException(403, "admin only")
    async with pool.acquire() as conn:
        users = await conn.fetch(
            "SELECT id, username, role, created_at FROM vid_users ORDER BY created_at"
        )
    return templates.TemplateResponse(request, "vid_admin.html", {
        "request": request, "user": user, "title": "admin - videos",
        "users": [dict(u) for u in users],
    })


@router.post("/admin/create")
async def vid_admin_create(request: Request):
    pool = await _ensure_pool()
    admin = await _current_user(request, pool)
    if not admin or admin["role"] != "admin":
        raise HTTPException(403, "admin only")
    form = await request.form()
    username = (form.get("username") or "").strip()
    password = form.get("password") or ""
    role = form.get("role") or "user"
    if role not in ("user", "admin"):
        role = "user"
    await _create_user(pool, username, password, role)
    return RedirectResponse("/vid/admin", status_code=303)


@router.post("/admin/user/{user_id}/delete")
async def vid_admin_delete_user(user_id: int, request: Request):
    pool = await _ensure_pool()
    admin = await _current_user(request, pool)
    if not admin or admin["role"] != "admin":
        raise HTTPException(403, "admin only")
    if admin["id"] == user_id:
        raise HTTPException(400, "can't delete yourself")
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM vid_users WHERE id = $1", user_id)
    _session_cache.clear()
    return RedirectResponse("/vid/admin", status_code=303)


@router.post("/admin/user/{user_id}/reset-pass")
async def vid_admin_reset_pass(user_id: int, request: Request):
    pool = await _ensure_pool()
    admin = await _current_user(request, pool)
    if not admin or admin["role"] != "admin":
        raise HTTPException(403, "admin only")
    form = await request.form()
    new_pass = form.get("new_password") or ""
    if len(new_pass) < 6:
        raise HTTPException(400, "password must be 6+ chars")
    salt = secrets.token_bytes(16)
    pw_hash = _hash_pw(new_pass, salt)
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE vid_users SET password_hash=$1, salt=$2 WHERE id=$3",
            pw_hash, salt.hex(), user_id,
        )
    _session_cache.clear()
    return RedirectResponse("/vid/admin", status_code=303)


@router.get("/upload", response_class=HTMLResponse)
async def vid_upload_page(request: Request):
    pool = await _ensure_pool()
    user = await _current_user(request, pool)
    if not user:
        return _login_redirect(request)
    return templates.TemplateResponse(request, "vid_upload.html", {
        "request": request, "user": user, "title": "upload - videos",
    })


@router.post("/upload")
async def vid_upload(request: Request):
    pool = await _ensure_pool()
    user = await _current_user(request, pool)
    if not user:
        return _login_redirect(request)
    form = await request.form()
    title = (form.get("title") or "").strip()[:200]
    description = (form.get("description") or "").strip()[:2000]
    video_url = (form.get("video_url") or "").strip()
    thumb_url = (form.get("thumb_url") or "").strip()
    if not title or not video_url:
        raise HTTPException(400, "title and video_url required")
    if not re.match(r"^https?://", video_url):
        raise HTTPException(400, "video_url must start with http:// or https://")
    if thumb_url and not re.match(r"^https?://", thumb_url):
        raise HTTPException(400, "thumb_url must start with http:// or https://")
    async with pool.acquire() as conn:
        vid = await conn.fetchval(
            "INSERT INTO videos (title, description, video_url, thumb_url, author_id, created_at) "
            "VALUES ($1, $2, $3, $4, $5, $6) RETURNING id",
            title, description, video_url, thumb_url or None, user["id"], time.time(),
        )
    return RedirectResponse(f"/watch/{vid}", status_code=303)


@router.post("/{vid}/delete")
async def vid_delete(vid: int, request: Request):
    pool = await _ensure_pool()
    user = await _current_user(request, pool)
    if not user:
        return _login_redirect(request)
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM videos WHERE id = $1", vid)
    if not row:
        raise HTTPException(404)
    if user["id"] != row["author_id"] and user["role"] != "admin":
        raise HTTPException(403, "not yours")
    # best-effort remove from storage
    try:
        storage.delete_video(row["video_url"])
    except Exception as e:
        print(f"[vid] storage delete failed: {e}")
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM videos WHERE id = $1", vid)
    return RedirectResponse("/vid", status_code=303)


# ---------- Upload endpoint (Backblaze B2 via S3 API) ----------
@api_router.post("/upload")
async def vid_api_upload(request: Request, file: UploadFile = File(...)):
    pool = await _ensure_pool()
    user = await _current_user(request, pool)
    if not user:
        raise HTTPException(401, "login required")

    if not storage.is_configured():
        raise HTTPException(500, "storage not configured (missing B2 env vars)")

    data = await file.read()
    if len(data) > 200 * 1024 * 1024:
        raise HTTPException(400, "video too big (max 200 MB)")

    try:
        url = storage.upload_video(
            file_bytes=data,
            original_filename=file.filename or "video.mp4",
            content_type=file.content_type or "video/mp4",
        )
    except Exception as e:
        print(f"[vid upload] storage error: {e}")
        raise HTTPException(502, f"upload failed: {e}")

    return JSONResponse({"url": url})


# ---------- Public watch page ----------
@watch_router.get("/watch/{vid}", response_class=HTMLResponse)
async def watch_page(vid: int, request: Request):
    pool = await _ensure_pool()
    user = await _current_user(request, pool)
    async with pool.acquire() as conn:
        row = await conn.fetchrow("""
            SELECT v.*, u.username FROM videos v
            LEFT JOIN vid_users u ON v.author_id = u.id
            WHERE v.id = $1
        """, vid)
    if not row:
        raise HTTPException(404, "video not found")
    video = dict(row)
    media_type = _detect_video_type(video["video_url"])
    video["video_url"] = _get_proxy_url(request, vid)
    thumb_url = video["thumb_url"] or str(request.url_for("watch_thumb", vid=vid))
    can_delete = bool(user and (user["id"] == video["author_id"] or user["role"] == "admin"))
    return templates.TemplateResponse(request, "vid_watch.html", {
        "request": request, "user": user, "title": video["title"],
        "video": video, "media_type": media_type,
        "thumb_url": thumb_url, "can_delete": can_delete,
    })


@watch_router.head("/watch/{vid}/stream.mp4")
@watch_router.get("/watch/{vid}/stream.mp4", name="vid_stream_proxy")
async def vid_stream_proxy(vid: int, request: Request):
    pool = await _ensure_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT video_url FROM videos WHERE id = $1", vid)
    if not row:
        raise HTTPException(404, "video not found")

    source_url = row["video_url"]
    method = "HEAD" if request.method == "HEAD" else "GET"

    fwd_headers = {}
    if "range" in request.headers:
        fwd_headers["range"] = request.headers["range"]

    client = httpx.AsyncClient(timeout=None, follow_redirects=True)
    try:
        req = client.build_request(method, source_url, headers=fwd_headers)
        resp = await client.send(req, stream=True)
    except Exception as e:
        await client.aclose()
        raise HTTPException(502, f"could not fetch source: {e}")

    if resp.status_code >= 400:
        await resp.aclose()
        await client.aclose()
        raise HTTPException(resp.status_code, "source returned an error")

    ct = resp.headers.get("content-type", "video/mp4").split(";")[0].strip().lower()
    if ct not in ("video/mp4", "video/webm", "video/quicktime"):
        ct = "video/mp4"

    out_headers = {
        "accept-ranges": "bytes",
        "cache-control": "public, max-age=3600",
        "content-type": ct,
        "access-control-allow-origin": "*",
        "access-control-expose-headers": "Content-Length, Content-Range, Accept-Ranges",
    }
    for h in ("content-length", "content-range"):
        if h in resp.headers:
            out_headers[h] = resp.headers[h]

    if method == "HEAD":
        await resp.aclose()
        await client.aclose()
        return Response(status_code=resp.status_code, headers=out_headers)

    async def stream_body():
        try:
            async for chunk in resp.aiter_bytes(chunk_size=65536):
                yield chunk
        finally:
            await resp.aclose()
            await client.aclose()

    return StreamingResponse(
        stream_body(),
        status_code=resp.status_code,
        headers=out_headers,
    )


@watch_router.get("/watch/{vid}/thumb.png", name="watch_thumb")
async def watch_thumb(vid: int):
    pool = await _ensure_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT title, thumb_url FROM videos WHERE id = $1", vid)
    if not row:
        raise HTTPException(404)
    if row["thumb_url"]:
        return RedirectResponse(row["thumb_url"], status_code=302)
    png = _generate_thumbnail(row["title"])
    if not png:
        raise HTTPException(500, "thumbnail generation unavailable")
    return Response(
        content=png,
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=3600"},
    )
