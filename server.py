"""Máy chủ tải TảiNhanh cho Facebook và YouTube (và TikTok dự phòng).

Chạy:  uvicorn server:app --host 0.0.0.0 --port 8000
Cần:   yt-dlp, ffmpeg, Deno (yt-dlp cần Deno để tải YouTube từ bản 2025.11.12).

API:
  GET /info?url=...                -> tiêu đề, ảnh bìa, lượt xem, danh sách chất lượng
  GET /download?url=...&q=720      -> tải video MP4 tối đa 720p (q = 1080, 720, 480, 360)
  GET /download?url=...&q=mp3      -> chỉ âm thanh MP3
"""
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections import defaultdict
from urllib.parse import quote, urlparse

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from starlette.background import BackgroundTask
from yt_dlp import YoutubeDL

API_KEY = os.environ.get("API_KEY", "")            # trùng với BACKEND_KEY của Worker (tuỳ chọn)
MAX_SECONDS = int(os.environ.get("MAX_SECONDS", "3600"))  # từ chối video dài hơn 1 giờ
RATE_PER_HOUR = int(os.environ.get("RATE_PER_HOUR", "30"))  # số lượt tải mỗi IP mỗi giờ
ALLOWED = ("youtube.com", "youtu.be", "facebook.com", "fb.watch", "fb.com", "tiktok.com")
HEIGHTS = [1080, 720, 480, 360]

# Cookie (tuỳ chọn) cho YouTube khi máy chủ bị hỏi "Sign in to confirm you're not a bot".
# Dán nội dung file cookies.txt (định dạng Netscape) vào biến môi trường YT_COOKIES.
COOKIE_FILE = ""
if os.environ.get("YT_COOKIES", "").strip():
    COOKIE_FILE = os.path.join(tempfile.gettempdir(), "yt_cookies.txt")
    with open(COOKIE_FILE, "w") as fh:
        fh.write(os.environ["YT_COOKIES"].replace("\\n", "\n"))


def ydl_opts() -> dict:
    o = {"quiet": True, "skip_download": True, "noplaylist": True, "socket_timeout": 20}
    if COOKIE_FILE:
        o["cookiefile"] = COOKIE_FILE
    return o


def cookie_args() -> list:
    return ["--cookies", COOKIE_FILE] if COOKIE_FILE else []

app = FastAPI(title="TaiNhanh API")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["GET"], allow_headers=["*"])
_hits: dict[str, list[float]] = defaultdict(list)


def check_url(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    for d in ALLOWED:
        if host == d or host.endswith("." + d):
            return d
    raise HTTPException(400, "Chỉ hỗ trợ TikTok, Facebook, YouTube.")


def rate_limit(request: Request) -> None:
    ip = request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "?")
    now = time.time()
    hits = [t for t in _hits[ip] if now - t < 3600]
    if len(hits) >= RATE_PER_HOUR:
        raise HTTPException(429, "Bạn tải quá nhiều trong 1 giờ. Hãy thử lại sau.")
    hits.append(now)
    _hits[ip] = hits


def safe_name(s: str) -> str:
    s = re.sub(r"[^\w\-]+", "_", s, flags=re.UNICODE).strip("_")
    return (s or "video")[:60]


@app.exception_handler(HTTPException)
async def http_error(_, exc: HTTPException):
    return JSONResponse({"ok": False, "error": exc.detail}, status_code=exc.status_code)


@app.get("/info")
def info(request: Request, url: str = Query(...)):
    if API_KEY and request.headers.get("x-api-key") != API_KEY:
        raise HTTPException(401, "Sai khoá API.")
    check_url(url)
    try:
        with YoutubeDL(ydl_opts()) as ydl:
            d = ydl.extract_info(url, download=False)
    except Exception as e:
        msg = str(e)
        print("INFO ERROR", url, msg[:500], flush=True)
        if check_url(url) in ("youtube.com", "youtu.be"):
            raise HTTPException(422, "YouTube đang chặn máy chủ tải, tạm thời chưa tải được video YouTube. Facebook và TikTok vẫn dùng bình thường.")
        raise HTTPException(422, "Không lấy được video (riêng tư, đã xoá hoặc bị chặn).")

    heights = sorted({f.get("height") for f in d.get("formats") or [] if f.get("vcodec") not in (None, "none") and f.get("height")}, reverse=True)
    top = heights[0] if heights else 0
    options = []
    first = True
    for h in HEIGHTS:
        if top and h > top:
            continue
        label = {1080: "Full HD 1080p", 720: "HD 720p", 480: "480p", 360: "360p"}[h]
        note = {1080: "Nét nhất, dung lượng lớn", 720: "Nét, dung lượng vừa phải", 480: "Nhẹ, hợp xem trên điện thoại", 360: "Nhẹ nhất"}[h]
        options.append({"tag": f"{h}p", "label": label, "note": note, "path": f"/download?q={h}&url={quote(url, safe='')}", "main": first})
        first = False
    if not options:
        options.append({"tag": "MP4", "label": "Video MP4", "note": "Chất lượng tốt nhất có sẵn", "path": f"/download?q=best&url={quote(url, safe='')}", "main": True})
    options.append({"tag": "MP3", "label": "Chỉ âm thanh", "note": "Tách tiếng thành file MP3", "path": f"/download?q=mp3&url={quote(url, safe='')}"})

    return {
        "ok": True,
        "title": d.get("title") or "",
        "author": d.get("uploader") or d.get("channel") or "",
        "handle": d.get("uploader_id") or "",
        "cover": d.get("thumbnail"),
        "duration": int(d.get("duration") or 0),
        "stats": {k: v for k, v in {"views": d.get("view_count"), "likes": d.get("like_count"), "comments": d.get("comment_count")}.items() if v is not None},
        "options": options,
    }


@app.get("/download")
def download(request: Request, url: str = Query(...), q: str = Query("720")):
    check_url(url)
    rate_limit(request)
    tmp = tempfile.mkdtemp(prefix="tn_")
    out = os.path.join(tmp, "%(title).60s.%(ext)s")
    if q == "mp3":
        args = ["-f", "ba/b", "-x", "--audio-format", "mp3"]
    elif q.isdigit() and int(q) in HEIGHTS:
        h = int(q)
        args = ["-f", f"bv*[height<={h}]+ba/b[height<={h}]/b", "--merge-output-format", "mp4", "-S", "vcodec:h264,acodec:m4a"]
    else:
        args = ["-f", "bv*+ba/b", "--merge-output-format", "mp4"]
    cmd = ["yt-dlp", *cookie_args(), "--no-playlist", "--match-filter", f"duration<={MAX_SECONDS}", "-o", out, *args, url]
    try:
        p = subprocess.run(cmd, timeout=900, capture_output=True, text=True)
        if p.returncode != 0:
            print("DL ERROR", url, q, p.stderr[-800:], flush=True)
            raise subprocess.CalledProcessError(p.returncode, cmd)
        files = [f for f in os.listdir(tmp) if not f.endswith((".part", ".ytdl"))]
        if not files:
            raise HTTPException(422, "Không tải được video (có thể video quá dài hoặc bị giới hạn).")
    except subprocess.CalledProcessError:
        shutil.rmtree(tmp, ignore_errors=True)
        raise HTTPException(422, "Không tải được video. Nền tảng có thể đang chặn, hãy thử lại sau.")
    except subprocess.TimeoutExpired:
        shutil.rmtree(tmp, ignore_errors=True)
        raise HTTPException(504, "Tải quá lâu, hãy chọn chất lượng thấp hơn.")
    except HTTPException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    path = os.path.join(tmp, files[0])
    base, ext = os.path.splitext(files[0])
    name = safe_name(base) + (f"_{q}p" if q.isdigit() else "") + ext
    # Xoá file tạm ngay sau khi gửi xong: máy chủ không lưu video.
    return FileResponse(path, filename=name, background=BackgroundTask(shutil.rmtree, tmp, ignore_errors=True))


@app.get("/health")
@app.get("/")
def health():
    import yt_dlp
    return {"ok": True, "yt_dlp": yt_dlp.version.__version__, "cookies": bool(COOKIE_FILE)}
