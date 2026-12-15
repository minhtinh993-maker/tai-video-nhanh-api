"""Máy chủ tải TảiNhanh cho Facebook và YouTube (và TikTok dự phòng).

Chạy:  uvicorn server:app --host 0.0.0.0 --port 8000
Cần:   yt-dlp, ffmpeg, Deno (yt-dlp cần Deno để tải YouTube từ bản 2025.11.12).

API:
  GET /info?url=...                -> tiêu đề, ảnh bìa, lượt xem, danh sách chất lượng
  GET /download?url=...&q=720      -> tải video MP4 tối đa 720p (q = 1080, 720, 480, 360)
  GET /download?url=...&q=mp3      -> chỉ âm thanh MP3 320kbps
  GET /download?url=...&q=m4a      -> âm thanh gốc (không chuyển đổi, giữ nguyên chất lượng)
  GET /download?url=...&q=flac     -> âm thanh FLAC (lossless, không mất thêm chất lượng)
  GET /download?url=...&q=wav      -> âm thanh WAV (lossless, không nén)
"""
import html
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request
from collections import defaultdict
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlparse, urlunparse

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from starlette.background import BackgroundTask
from yt_dlp import YoutubeDL

API_KEY = os.environ.get("API_KEY", "")            # trùng với BACKEND_KEY của Worker (tuỳ chọn)
MAX_SECONDS = int(os.environ.get("MAX_SECONDS", "3600"))  # từ chối video dài hơn 1 giờ
RATE_PER_HOUR = int(os.environ.get("RATE_PER_HOUR", "60"))  # số lượt tải mỗi người (IP) mỗi giờ
MAX_PARALLEL = int(os.environ.get("MAX_PARALLEL", "2"))     # số lượt tải chạy cùng lúc (gói Free chỉ có 512 MB RAM)
ALLOWED = ("youtube.com", "youtu.be", "facebook.com", "fb.watch", "fb.com", "fb.me", "tiktok.com")
FB_DOMAINS = ("facebook.com", "fb.watch", "fb.com", "fb.me")
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
HEIGHTS = [1080, 720, 480, 360]

# Cookie (tuỳ chọn), định dạng Netscape cookies.txt, dán vào biến môi trường YT_COOKIES.
# Dùng cho YouTube khi bị hỏi "Sign in to confirm you're not a bot", hoặc video Facebook cần đăng nhập.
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
_slots = threading.BoundedSemaphore(MAX_PARALLEL)


def check_url(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    for d in ALLOWED:
        if host == d or host.endswith("." + d):
            return d
    raise HTTPException(400, "Chỉ hỗ trợ TikTok, Facebook, YouTube.")


def client_ip(request: Request) -> str:
    # Render đứng sau proxy: IP thật của người dùng nằm ở đầu X-Forwarded-For.
    # (Trước đây lấy nhầm IP của proxy nên mọi người dùng chung 30 lượt mỗi giờ.)
    for h in ("cf-connecting-ip", "true-client-ip", "x-forwarded-for"):
        v = request.headers.get(h)
        if v:
            return v.split(",")[0].strip()
    return request.client.host if request.client else "?"


def rate_limit(request: Request) -> None:
    ip = client_ip(request)
    now = time.time()
    hits = [t for t in _hits[ip] if now - t < 3600]
    if len(hits) >= RATE_PER_HOUR:
        raise HTTPException(429, "Bạn tải quá nhiều trong 1 giờ. Hãy thử lại sau.")
    hits.append(now)
    _hits[ip] = hits


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


_opener = urllib.request.build_opener(_NoRedirect)
_FB_JUNK = {"mibextid", "rdid", "share_url", "sfnsn", "ref", "refsrc", "s", "fs", "_rdr", "app", "__cft__[0]", "__tn__", "notif_id", "notif_t", "paipv", "eav", "comment_id", "reply_comment_id"}


def _clean_fb(u: str) -> str:
    p = urlparse(u)
    host = (p.hostname or "").lower()
    if host.endswith("facebook.com") and host not in ("www.facebook.com", "facebook.com"):
        host = "www.facebook.com"  # m., web., mbasic., vi-vn. ... -> www
    qs = {k: v for k, v in parse_qs(p.query, keep_blank_values=False).items() if k not in _FB_JUNK and not k.startswith("__")}
    vid = (qs.get("v") or [""])[0]
    if host.endswith("facebook.com") and vid.isdigit() and not p.path.startswith("/watch"):
        # video.php?v=ID, photo.php?v=ID... bắt đăng nhập; dạng /watch/?v=ID thì không.
        return f"https://www.facebook.com/watch/?v={vid}"
    m = re.match(r"^/(?:[^/]+/)?videos/(?:[^/]+/)?(\d{6,})", p.path)
    if host.endswith("facebook.com") and m:
        return f"https://www.facebook.com/watch/?v={m.group(1)}"
    return urlunparse(("https", host or p.netloc, p.path, "", urlencode(qs, doseq=True), ""))


def _resolve_fb(u: str) -> str:
    """Link rút gọn (facebook.com/share/v/..., /share/r/..., fb.watch/...) -> link video đầy đủ."""
    cur = u
    for _ in range(6):
        path = urlparse(cur).path
        short = urlparse(cur).hostname in ("fb.watch", "fb.me") or path.startswith("/share/")
        if not short:
            break
        try:
            req = urllib.request.Request(cur, headers={"user-agent": UA, "accept-language": "vi-VN,vi;q=0.9,en;q=0.8"})
            r = _opener.open(req, timeout=12)
            loc = None
            r.close()
        except urllib.error.HTTPError as e:  # 301/302 vì không cho tự chuyển hướng
            loc = e.headers.get("location")
        except Exception as e:
            print("RESOLVE ERROR", cur, e, flush=True)
            break
        if not loc:
            break
        loc = urljoin(cur, loc)
        lp = urlparse(loc)
        if "login" in lp.path:  # Facebook bắt đăng nhập, link thật nằm trong tham số next
            nxt = parse_qs(lp.query).get("next", [""])[0]
            if nxt:
                loc = nxt
            else:
                break
        cur = loc
    return cur


def normalize(url: str) -> str:
    url = url.strip()
    if check_url(url) in FB_DOMAINS:
        url = _clean_fb(_resolve_fb(_clean_fb(url)))
    return url


def _fb_error(msg: str) -> str:
    m = msg.lower()
    if "login" in m or "log in" in m or "cookies" in m or "private" in m or "permission" in m:
        return "Video này ở chế độ riêng tư, trong nhóm kín hoặc cần đăng nhập Facebook, nên không tải được. Hãy thử video để Công khai."
    if "no video" in m or "unsupported url" in m or "no formats" in m:
        return "Không tìm thấy video trong link này. Hãy mở bài viết, bấm vào video rồi chép link của chính video đó (Chia sẻ, Sao chép liên kết)."
    return "Không lấy được video Facebook này. Có thể video đã bị xoá, để riêng tư, hoặc Facebook đang chặn. Hãy thử lại sau ít phút."


def _pick_video(d: dict) -> dict:
    """Bài viết có nhiều video trả về danh sách: lấy video đầu tiên có hình."""
    if d.get("formats") or not d.get("entries"):
        return d
    for e in d.get("entries") or []:
        if e and e.get("formats"):
            return e
    return d


def extract(url: str) -> dict:
    last = None
    for attempt in range(2):  # Facebook hay lỗi tạm thời, thử lại một lần
        try:
            with YoutubeDL({**ydl_opts(), "noplaylist": True, "extract_flat": False}) as ydl:
                return _pick_video(ydl.extract_info(url, download=False))
        except Exception as e:
            last = e
            msg = str(e).lower()
            if "login" in msg or "private" in msg or "unsupported url" in msg or "429" in msg:
                break
            time.sleep(1.5)
    raise last


def error_page(text: str, status: int = 422) -> HTMLResponse:
    return HTMLResponse(
        "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
        "<title>Không tải được</title><body style='font:16px/1.6 system-ui,sans-serif;max-width:520px;margin:15vh auto;padding:0 20px;text-align:center'>"
        f"<h2>Không tải được video</h2><p>{html.escape(text)}</p>"
        "<p><a href='https://tai-video-nhanh.pages.dev/' style='color:#7c3aed;font-weight:600'>Quay lại TảiNhanh</a></p>",
        status_code=status,
    )


AUDIO = {
    # q: (nhãn, ghi chú, tham số yt-dlp)
    # q: (nhãn, ghi chú, tham số ffmpeg cho âm thanh, đuôi file, kiểu file)
    "mp3": ("MP3", "Nhạc MP3 320kbps, nghe được mọi nơi", ["-c:a", "libmp3lame", "-b:a", "320k"], "mp3", "audio/mpeg"),
    "m4a": ("M4A gốc", "Âm thanh gốc, không chuyển đổi", None, "m4a", "audio/mp4"),
    "flac": ("FLAC", "Lossless, giữ nguyên chất lượng gốc", ["-c:a", "flac"], "flac", "audio/flac"),
    "wav": ("WAV", "Lossless không nén, file rất nặng", ["-c:a", "pcm_s16le"], "wav", "audio/wav"),
}

# Thử lần lượt: luồng âm thanh riêng, rồi video có tiếng (một số reel Facebook
# có luồng âm thanh mà ffprobe không đọc được, khi đó lấy tiếng từ video).
AUDIO_FORMATS = ["ba/b", "bv*+ba/b"]


def _audio_codec(path: str) -> str:
    p = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=codec_name",
                        "-of", "default=nw=1:nk=1", path], capture_output=True, text=True, timeout=60)
    return p.stdout.strip().splitlines()[0] if p.returncode == 0 and p.stdout.strip() else ""


def _to_audio(src: str, q: str, dst_base: str) -> str:
    """Tách tiếng từ file đã tải. Trả về đường dẫn file kết quả, hoặc "" nếu file không có tiếng."""
    codec = _audio_codec(src)
    if not codec:
        return ""
    _, _, ff, ext, _ = AUDIO[q]
    if ff is None:  # M4A: giữ nguyên AAC gốc, chỉ chuyển nếu nguồn là mã khác (vd. Opus)
        ff = ["-c:a", "copy"] if codec in ("aac", "alac") else ["-c:a", "aac", "-b:a", "256k"]
    dst = f"{dst_base}.{ext}"
    p = subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", src, "-vn", "-map", "0:a:0", *ff, dst],
                       capture_output=True, text=True, timeout=600)
    if p.returncode != 0 or not os.path.exists(dst) or os.path.getsize(dst) == 0:
        print("FFMPEG ERROR", q, codec, p.stderr[-400:], flush=True)
        return ""
    return dst


def audio_options(url: str) -> list:
    return [{"tag": tag, "label": tag, "note": note, "audio": True, "path": f"/download?q={q}&url={quote(url, safe='')}"} for q, (tag, note, *_) in AUDIO.items()]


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
    site = check_url(url)
    url = normalize(url)
    try:
        d = extract(url)
    except Exception as e:
        msg = str(e)
        print("INFO ERROR", url, msg[:500], flush=True)
        if site in ("youtube.com", "youtu.be"):
            raise HTTPException(422, "YouTube đang chặn máy chủ tải, tạm thời chưa tải được video YouTube. Facebook và TikTok vẫn dùng bình thường.")
        if site in FB_DOMAINS:
            raise HTTPException(422, _fb_error(msg))
        raise HTTPException(422, "Không lấy được video (riêng tư, đã xoá hoặc bị chặn).")
    if not d.get("formats") and not d.get("url"):
        raise HTTPException(422, "Không tìm thấy video trong link này. Hãy chép link của chính video đó.")
    # Dùng link riêng của video (bài viết nhiều video, link rút gọn) cho bước tải.
    if str(d.get("webpage_url") or "").startswith("http"):
        url = d["webpage_url"]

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
    options += audio_options(url)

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
    try:
        site = check_url(url)
        rate_limit(request)
    except HTTPException as e:
        return error_page(e.detail, e.status_code)
    url = normalize(url)
    if not _slots.acquire(timeout=120):
        return error_page("Máy chủ đang bận tải video khác. Bạn đợi khoảng 1 phút rồi bấm tải lại nhé.", 503)
    try:
        return _download(url, q, site)
    finally:
        _slots.release()


def _download_audio(url: str, q: str, site: str, tmp: str, out: str):
    err = ""
    for fmt in AUDIO_FORMATS:
        for f in os.listdir(tmp):
            os.remove(os.path.join(tmp, f))
        cmd = ["yt-dlp", *cookie_args(), "--no-playlist", "--playlist-items", "1", "--match-filter", f"duration<=?{MAX_SECONDS}",
               "-o", out, "-f", fmt, "--merge-output-format", "mp4", url]
        try:
            p = subprocess.run(cmd, timeout=900, capture_output=True, text=True)
        except subprocess.TimeoutExpired:
            shutil.rmtree(tmp, ignore_errors=True)
            return error_page("Tải quá lâu, hãy thử lại sau.", 504)
        if p.returncode != 0:
            err = p.stderr
            print("DL ERROR", url, q, fmt, err[-800:], flush=True)
            continue
        files = [f for f in os.listdir(tmp) if not f.endswith((".part", ".ytdl"))]
        if not files:
            continue
        src = os.path.join(tmp, files[0])
        base = os.path.splitext(files[0])[0]
        dst = _to_audio(src, q, os.path.join(tmp, "out_" + str(abs(hash(base)))))
        if dst:
            _, _, _, ext, mime = AUDIO[q]
            return FileResponse(dst, filename=safe_name(base) + "." + ext, media_type=mime,
                                background=BackgroundTask(shutil.rmtree, tmp, ignore_errors=True))
        print("NO AUDIO", url, q, fmt, flush=True)
    shutil.rmtree(tmp, ignore_errors=True)
    if err and site in FB_DOMAINS:
        return error_page(_fb_error(err))
    return error_page("Không tách được âm thanh từ video này (có thể video không có tiếng).", 422)


def _download(url: str, q: str, site: str):
    tmp = tempfile.mkdtemp(prefix="tn_")
    out = os.path.join(tmp, "%(title).60s.%(ext)s")
    if q in AUDIO:
        return _download_audio(url, q, site, tmp, out)
    if q.isdigit() and int(q) in HEIGHTS:
        h = int(q)
        args = ["-f", f"bv*[height<={h}]+ba/b[height<={h}]/b", "--merge-output-format", "mp4", "-S", "vcodec:h264,acodec:m4a"]
    else:
        args = ["-f", "bv*+ba/b", "--merge-output-format", "mp4"]
    cmd = ["yt-dlp", *cookie_args(), "--no-playlist", "--playlist-items", "1", "--match-filter", f"duration<=?{MAX_SECONDS}", "-o", out, *args, url]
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
        err = p.stderr if "p" in locals() and p.stderr else ""
        return error_page(_fb_error(err) if site in FB_DOMAINS else "Nền tảng có thể đang chặn, hãy thử lại sau.")
    except subprocess.TimeoutExpired:
        shutil.rmtree(tmp, ignore_errors=True)
        return error_page("Tải quá lâu, hãy chọn chất lượng thấp hơn.", 504)
    except HTTPException as e:
        shutil.rmtree(tmp, ignore_errors=True)
        return error_page(e.detail, e.status_code)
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
