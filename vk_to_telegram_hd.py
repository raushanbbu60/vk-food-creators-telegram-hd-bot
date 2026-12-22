import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import requests
from PIL import Image, ImageEnhance, ImageFilter, ImageOps

DEFAULT_CREATORS = ["-235983344", "-236018807"]
VK_API_VERSION = "5.199"
MAX_IDS_PER_CREATOR = 300
TG_MAX_BYTES = 49 * 1024 * 1024
TG_MEDIA_CAPTION_MAX = 1024

GEMINI_MODELS = [
    "gemini-flash-lite-latest",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-flash-latest",
]

CYRILLIC_RE = re.compile(r"[\u0400-\u04FF]")
VK_LINK_RE = re.compile(r"(https?://\S+|vk\.com/\S+|vkvideo\.ru/\S+|@\S+|\bclub\d+\b|\bvk\b)", re.IGNORECASE)
ENGAGEMENT_BAIT_RE = re.compile(
    r"\b(like|share|comment|follow|subscribe|tag a friend|tag someone)\b",
    re.IGNORECASE,
)


def redact(text: str, secrets: list[str]) -> str:
    res = text
    for s in secrets:
        if s and len(s) >= 6:
            res = res.replace(s, "[REDACTED]")
    return res


def strip_vk_and_cyrillic(text: str) -> str:
    cleaned = re.sub(r"[\u0400-\u04FF]+", "", text or "")
    cleaned = VK_LINK_RE.sub("", cleaned)
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


# ---------------------------------------------------------------------------
# VK API
# ---------------------------------------------------------------------------

def vk_get(endpoint: str, params: dict[str, Any], vk_token: str, secrets: list[str]) -> dict[str, Any]:
    url = f"https://api.vk.com/method/{endpoint}"
    last_err: Exception | None = None
    for attempt in range(3):
        try:
            r = requests.get(
                url,
                params={**params, "access_token": vk_token, "v": VK_API_VERSION},
                timeout=20,
            )
            r.raise_for_status()
            data = r.json()
            if "error" in data:
                err = data["error"]
                raise RuntimeError(f"VK API {err.get('error_code')}: {err.get('error_msg')}")
            return data.get("response") or {}
        except Exception as exc:
            last_err = exc
            if attempt < 2:
                time.sleep(1.5 * (2**attempt))
    raise RuntimeError(redact(f"VK {endpoint} failed: {last_err}", secrets))


def largest_photo_url(photo_obj: dict[str, Any]) -> str | None:
    orig = photo_obj.get("orig_photo") or {}
    if isinstance(orig, dict) and orig.get("url"):
        return str(orig["url"])
    sizes = photo_obj.get("sizes") or []
    if not sizes:
        return None
    # Prefer w/z/y or largest width*height
    best = max(sizes, key=lambda s: int(s.get("width", 0)) * int(s.get("height", 0)))
    return str(best.get("url") or "") or None


def fetch_creator_items(owner_id: str, vk_token: str, secrets: list[str]) -> list[dict[str, Any]]:
    oid = int(owner_id)
    wall = vk_get("wall.get", {"owner_id": oid, "count": 15}, vk_token, secrets)
    try:
        vids = vk_get("video.get", {"owner_id": oid, "count": 15}, vk_token, secrets)
    except Exception as exc:
        print(f"[warn] video.get {owner_id} skipped: {redact(str(exc), secrets)}", file=sys.stderr)
        vids = {"items": []}

    items: list[dict[str, Any]] = []
    seen_video_keys: set[str] = set()

    for post in wall.get("items") or []:
        if post.get("marked_as_ads") == 1 or post.get("is_pinned") == 1:
            continue
        post_id = post.get("id")
        if not post_id:
            continue
        text = (post.get("text") or "").strip()
        date_ts = int(post.get("date") or 0)
        atts = post.get("attachments") or []

        videos = [a["video"] for a in atts if a.get("type") == "video" and isinstance(a.get("video"), dict)]
        photos = [largest_photo_url(a["photo"]) for a in atts if a.get("type") == "photo" and isinstance(a.get("photo"), dict)]
        photo_urls = [u for u in photos if u]

        if videos:
            v = videos[0]
            v_owner = v.get("owner_id", oid)
            v_id = v.get("id")
            v_key = f"vid_{v_owner}_{v_id}"
            seen_video_keys.add(v_key)
            prefix = "clip" if v.get("type") == "short_video" else "video"
            items.append({
                "creator": str(oid),
                "id": f"wall_{post_id}",
                "alt_ids": [v_key],
                "kind": "video",
                "date": date_ts,
                "url": f"https://vk.com/{prefix}{v_owner}_{v_id}",
                "player": v.get("player") or "",
                "caption": text or (v.get("description") or v.get("title") or ""),
                "title": (v.get("title") or "").strip(),
            })
        elif photo_urls:
            items.append({
                "creator": str(oid),
                "id": f"wall_{post_id}",
                "alt_ids": [],
                "kind": "photos",
                "date": date_ts,
                "photo_urls": photo_urls,
                "caption": text,
                "title": "",
            })

    for v in vids.get("items") or []:
        v_owner = v.get("owner_id", oid)
        v_id = v.get("id")
        if not v_id:
            continue
        v_key = f"vid_{v_owner}_{v_id}"
        if v_key in seen_video_keys:
            continue
        prefix = "clip" if v.get("type") == "short_video" else "video"
        items.append({
            "creator": str(oid),
            "id": v_key,
            "alt_ids": [],
            "kind": "video",
            "date": int(v.get("date") or 0),
            "url": f"https://vk.com/{prefix}{v_owner}_{v_id}",
            "player": v.get("player") or "",
            "caption": (v.get("description") or v.get("title") or "").strip(),
            "title": (v.get("title") or "").strip(),
        })

    items.sort(key=lambda x: x["date"])
    return items


# ---------------------------------------------------------------------------
# English Food Caption Generator (Gemini Flash + deep-translator fallback)
# ---------------------------------------------------------------------------

def format_english_caption(raw_text: str) -> str:
    cleaned = strip_vk_and_cyrillic(raw_text)
    raw_tags = re.findall(r"#[A-Za-z0-9_]+", cleaned)
    body = re.sub(r"#[A-Za-z0-9_]+", "", cleaned)
    lines = [
        re.sub(r"[ \t]+", " ", ln).strip()
        for ln in body.splitlines()
        if ln.strip() and not ENGAGEMENT_BAIT_RE.search(ln)
    ]
    body_text = "\n".join(lines).strip() or "Homemade comfort recipe made fresh and easy—rich flavor in every bite!"

    seen: set[str] = set()
    tags: list[str] = []
    for tag in raw_tags:
        low = tag.lower()
        if low not in seen:
            seen.add(low)
            tags.append(tag)
        if len(tags) == 8:
            break
    for fb in ("#easyrecipes", "#homecooking", "#comfortfood", "#dinnerideas", "#foodreels", "#quickmeals"):
        if len(tags) >= 5:
            break
        if fb.lower() not in seen:
            seen.add(fb.lower())
            tags.append(fb)

    return f"{body_text}\n\n{' '.join(tags[:8])}"[:3800]


def generate_english_caption(ru_text: str, kind: str, gemini_key: str | None, secrets: list[str]) -> str:
    source = (ru_text or "").strip()
    if not source or source.lower().startswith("clip by @"):
        source = "Russian home-cooked food recipe / kitchen clip"

    prompt = (
        f"Rewrite this Russian {kind} post into a clean, ready-to-copy 100% English Facebook caption for USA / Tier-1 audiences.\n"
        "Requirements:\n"
        "- Warm, appetizing opening hook.\n"
        "- If a recipe/ingredients/steps exist, translate them cleanly with US-friendly units.\n"
        "- Blank line + 5 to 8 relevant English food hashtags (#easyrecipes #homecooking #comfortfood #dinnerideas #quickmeals ...).\n"
        "- Strictly ZERO Russian/Cyrillic characters, ZERO VK links or handles, and ZERO engagement bait (no like/share/comment/follow).\n"
        "Return ONLY the final English caption and hashtags.\n\n"
        f"Source text:\n{source[:2500]}"
    )

    if gemini_key:
        for model in GEMINI_MODELS:
            for attempt in range(2):
                try:
                    r = requests.post(
                        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                        headers={"Content-Type": "application/json", "x-goog-api-key": gemini_key},
                        json={
                            "contents": [{"parts": [{"text": prompt}]}],
                            "generationConfig": {"maxOutputTokens": 1200, "temperature": 0.7},
                        },
                        timeout=30,
                    )
                    if r.status_code == 200:
                        cand = (r.json().get("candidates") or [{}])[0]
                        if cand.get("finishReason") == "STOP":
                            parts = [
                                p.get("text", "")
                                for p in (cand.get("content") or {}).get("parts") or []
                                if isinstance(p, dict) and not p.get("thought") and p.get("text")
                            ]
                            txt = "".join(parts).strip()
                            if txt and not CYRILLIC_RE.search(strip_vk_and_cyrillic(txt)):
                                return format_english_caption(txt)
                        break
                    if r.status_code in (429, 500, 503):
                        time.sleep(1.5 * (attempt + 1))
                        continue
                    break
                except Exception as exc:
                    print(f"[warn] Gemini {model} failed: {redact(str(exc), secrets)}", file=sys.stderr)
                    break

    translated = ""
    if ru_text and not ru_text.lower().startswith("clip by @"):
        try:
            from deep_translator import GoogleTranslator
            translated = GoogleTranslator(source="auto", target="en").translate(ru_text[:1500]) or ""
        except Exception as exc:
            print(f"[warn] deep-translator fallback error: {exc}", file=sys.stderr)
    clean_en = strip_vk_and_cyrillic(translated) or "Fresh homemade cooking made quick, savory, and delicious!"
    return format_english_caption(f"{clean_en}\n\n#easyrecipes #homecooking #comfortfood #dinnerideas #foodreels")


# ---------------------------------------------------------------------------
# Highest Quality Video & Photo Processing + 100% Metadata Strip
# ---------------------------------------------------------------------------

def probe_media(path: Path) -> dict[str, Any]:
    proc = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "stream=codec_type,width,height:stream_tags:format=duration:format_tags",
            "-of", "json", str(path),
        ],
        capture_output=True, text=True, timeout=30,
    )
    info: dict[str, Any] = {"duration": 0.0, "width": 0, "height": 0, "has_audio": False, "format_tags": {}, "stream_tags": []}
    if proc.returncode != 0:
        return info
    try:
        data = json.loads(proc.stdout)
        fmt = data.get("format") or {}
        info["duration"] = float(fmt.get("duration") or 0.0)
        info["format_tags"] = fmt.get("tags") or {}
        for st in data.get("streams") or []:
            if st.get("tags"):
                info["stream_tags"].append({st.get("codec_type"): st.get("tags")})
            if st.get("codec_type") == "video" and not info["width"]:
                info["width"] = int(st.get("width") or 0)
                info["height"] = int(st.get("height") or 0)
            elif st.get("codec_type") == "audio":
                info["has_audio"] = True
    except Exception:
        pass
    return info


def download_highest_video(item: dict[str, Any], work_dir: Path, cookies_path: Path | None) -> Path:
    out_tmpl = str(work_dir / "raw.%(ext)s")
    fmt = "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best"
    urls = [u for u in (item["url"], item.get("player")) if u]
    last_err = ""
    for url in dict.fromkeys(urls):
        for f in work_dir.glob("raw.*"):
            f.unlink(missing_ok=True)
        cmd = [
            sys.executable, "-m", "yt_dlp",
            "--no-playlist", "--no-write-subs", "--no-write-auto-subs",
            "--merge-output-format", "mp4",
            "-f", fmt, "--retries", "3", "--socket-timeout", "25",
            "-o", out_tmpl,
        ]
        if cookies_path and cookies_path.exists():
            cmd.extend(["--cookies", str(cookies_path)])
        cmd.append(url)
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=360)
        if proc.returncode == 0:
            files = sorted(work_dir.glob("raw.*"), key=lambda p: p.stat().st_size, reverse=True)
            for f in files:
                if f.suffix.lower() in (".mp4", ".mkv", ".webm", ".mov") and f.stat().st_size > 0:
                    return f
        last_err = (proc.stderr or proc.stdout or "yt-dlp failed")[-350:]
        time.sleep(1.5)
    raise RuntimeError(f"Failed to download VK video {item['id']}: {last_err}")


def encode_hd_video(raw_mp4: Path, work_dir: Path) -> tuple[Path, dict[str, Any]]:
    meta = probe_media(raw_mp4)
    w, h = meta["width"] or 1080, meta["height"] or 1920
    out_w, out_h = (w // 2) * 2, (h // 2) * 2
    zoom_w, zoom_h = int(round(out_w * 1.04 / 2.0)) * 2, int(round(out_h * 1.04 / 2.0)) * 2

    out_path = work_dir / "final_hd.mp4"
    vf = (
        f"scale={zoom_w}:{zoom_h}:flags=lanczos,"
        f"crop={out_w}:{out_h},"
        "setpts=PTS/1.02,"
        "eq=contrast=1.05:saturation=1.09:brightness=0.01,"
        "unsharp=3:3:0.35"
    )
    strip_flags = [
        "-map", "0:v:0",
        "-map", "0:a:0?",
        "-dn", "-sn",
        "-map_metadata", "-1",
        "-map_metadata:s:v", "-1",
        "-map_metadata:s:a", "-1",
        "-map_chapters", "-1",
        "-fflags", "+bitexact",
        "-flags:v", "+bitexact",
        "-flags:a", "+bitexact",
    ]

    def run_encode(v_bitrate_kbps: int | None, target: Path) -> None:
        cmd = [
            "ffmpeg", "-y", "-i", str(raw_mp4),
            *strip_flags,
            "-vf", vf,
            "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
        ]
        if v_bitrate_kbps is None:
            cmd.extend(["-crf", "18"])
        else:
            cmd.extend(["-b:v", f"{v_bitrate_kbps}k", "-maxrate", f"{int(v_bitrate_kbps * 1.2)}k", "-bufsize", f"{v_bitrate_kbps * 2}k"])

        if meta["has_audio"]:
            a_rate = "192k" if v_bitrate_kbps is None else "128k"
            cmd.extend(["-af", "atempo=1.02,loudnorm=I=-14:TP=-1.5:LRA=11", "-c:a", "aac", "-b:a", a_rate])
        else:
            cmd.append("-an")
        cmd.extend(["-movflags", "+faststart", str(target)])
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=480)
        if proc.returncode != 0 or not target.exists() or target.stat().st_size == 0:
            raise RuntimeError(f"FFmpeg encode failed: {(proc.stderr or '')[-350:]}")

    run_encode(None, out_path)
    final_meta = probe_media(out_path)

    # Keep native 1080p+ resolution while fitting Telegram's 50 MB Bot API limit
    if out_path.stat().st_size > TG_MAX_BYTES:
        dur = max(final_meta.get("duration") or meta.get("duration") or 10.0, 1.0)
        target_total_kbps = int((47 * 1024 * 1024 * 8) / dur / 1000)
        v_kbps = max(500, target_total_kbps - (136 if meta["has_audio"] else 8))
        print(f"[info] File > 49 MB ({out_path.stat().st_size / (1024*1024):.1f} MB); re-encoding at {v_kbps}k preserving {out_w}x{out_h}...")
        fitted = work_dir / "final_hd_fit.mp4"
        run_encode(v_kbps, fitted)
        out_path.unlink(missing_ok=True)
        fitted.rename(out_path)
        final_meta = probe_media(out_path)

    size_mb = out_path.stat().st_size / (1024 * 1024)
    print(
        f"[info] Video ready={final_meta['width']}x{final_meta['height']} ({size_mb:.2f} MB) "
        f"format_tags={final_meta['format_tags']} stream_tags={final_meta['stream_tags']}"
    )
    return out_path, final_meta


def polish_hd_photo(url: str, idx: int, work_dir: Path) -> Path:
    raw_path = work_dir / f"raw_{idx:02d}.jpg"
    out_path = work_dir / f"hd_{idx:02d}.jpg"
    r = requests.get(url, timeout=30)
    r.raise_for_status()
    raw_path.write_bytes(r.content)

    img = ImageOps.exif_transpose(Image.open(raw_path)).convert("RGB")
    img = ImageEnhance.Contrast(img).enhance(1.04)
    img = ImageEnhance.Color(img).enhance(1.08)
    img = img.filter(ImageFilter.UnsharpMask(radius=1.0, percent=45, threshold=2))
    img.save(out_path, format="JPEG", quality=95, optimize=True)
    exif_cnt = len(Image.open(out_path).getexif())
    print(f"[info] Photo {idx}: size={img.width}x{img.height} exif_tags={exif_cnt}")
    return out_path


# ---------------------------------------------------------------------------
# Telegram Bot Delivery (Zero VK Links!)
# ---------------------------------------------------------------------------

def tg_post(bot_token: str, method: str, secrets: list[str], **kwargs: Any) -> dict[str, Any]:
    url = f"https://api.telegram.org/bot{bot_token}/{method}"
    last_err: Exception | None = None
    for attempt in range(3):
        try:
            files = kwargs.get("files")
            if isinstance(files, dict):
                for val in files.values():
                    if isinstance(val, tuple) and len(val) >= 2 and hasattr(val[1], "seek"):
                        val[1].seek(0)
            r = requests.post(url, **kwargs)
            data = r.json() if r.content else {}
            if r.status_code >= 400 or not data.get("ok"):
                raise RuntimeError(f"Telegram {method} HTTP {r.status_code}: {data.get('description') or r.text[:250]}")
            return data
        except Exception as exc:
            last_err = exc
            if attempt < 2:
                time.sleep(2 * (2**attempt))
    raise RuntimeError(redact(str(last_err), secrets))


def send_media_with_caption(bot_token: str, chat_id: str, caption: str, secrets: list[str], video_info: tuple[Path, dict[str, Any]] | None = None, photos: list[Path] | None = None) -> None:
    if len(caption) <= TG_MEDIA_CAPTION_MAX:
        media_caption = caption
        overflow_caption = ""
    else:
        first_line = caption.splitlines()[0][:240].strip()
        media_caption = f"{first_line}\n\n(Full ready-to-copy recipe caption below)"
        overflow_caption = caption

    if video_info:
        mp4_path, meta = video_info
        with mp4_path.open("rb") as fh:
            tg_post(
                bot_token,
                "sendVideo",
                secrets,
                data={
                    "chat_id": chat_id,
                    "caption": media_caption,
                    "supports_streaming": "true",
                    "width": str(meta.get("width") or 1080),
                    "height": str(meta.get("height") or 1920),
                },
                files={"video": (mp4_path.name, fh, "video/mp4")},
                timeout=300,
            )
    elif photos and len(photos) == 1:
        with photos[0].open("rb") as fh:
            tg_post(
                bot_token,
                "sendPhoto",
                secrets,
                data={"chat_id": chat_id, "caption": media_caption},
                files={"photo": (photos[0].name, fh, "image/jpeg")},
                timeout=120,
            )
    elif photos and len(photos) > 1:
        batch = photos[:10]
        handles = [p.open("rb") for p in batch]
        try:
            media = []
            files_map = {}
            for i, p in enumerate(batch):
                field = f"photo_{i}"
                entry: dict[str, Any] = {"type": "photo", "media": f"attach://{field}"}
                if i == 0:
                    entry["caption"] = media_caption
                media.append(entry)
                files_map[field] = (p.name, handles[i], "image/jpeg")
            tg_post(
                bot_token,
                "sendMediaGroup",
                secrets,
                data={"chat_id": chat_id, "media": json.dumps(media)},
                files=files_map,
                timeout=180,
            )
        finally:
            for fh in handles:
                fh.close()

    if overflow_caption:
        tg_post(
            bot_token,
            "sendMessage",
            secrets,
            data={"chat_id": chat_id, "text": overflow_caption, "disable_web_page_preview": "true"},
            timeout=30,
        )


# ---------------------------------------------------------------------------
# State & Orchestration
# ---------------------------------------------------------------------------

def load_state(path: Path, creators: list[str]) -> dict[str, list[str]]:
    state: dict[str, list[str]] = {c: [] for c in creators}
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for c in creators:
                    if isinstance(raw.get(c), list):
                        state[c] = [str(x) for x in raw[c] if x]
        except Exception:
            pass
    return state


def save_state(path: Path, state: dict[str, list[str]]) -> None:
    trimmed = {k: v[-MAX_IDS_PER_CREATOR:] for k, v in state.items()}
    path.write_text(json.dumps(trimmed, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def mark_ids(lst: list[str], item: dict[str, Any]) -> list[str]:
    for k in [item["id"], *(item.get("alt_ids") or [])]:
        if k not in lst:
            lst.append(k)
    return lst


def deliver_item(item: dict[str, Any], bot_token: str, chat_id: str, gemini_key: str | None, cookies_path: Path | None, secrets: list[str]) -> None:
    caption = generate_english_caption(item["caption"] or item["title"], item["kind"], gemini_key, secrets)
    with tempfile.TemporaryDirectory(prefix="vk_tg_hd_") as tmp:
        work_dir = Path(tmp)
        if item["kind"] == "video":
            raw_mp4 = download_highest_video(item, work_dir, cookies_path)
            final_mp4, meta = encode_hd_video(raw_mp4, work_dir)
            send_media_with_caption(bot_token, chat_id, caption, secrets, video_info=(final_mp4, meta))
            print(f"[ok] Delivered {item['creator']} {item['id']} ({meta['width']}x{meta['height']} video) -> Telegram")
        else:
            photos = [polish_hd_photo(u, i, work_dir) for i, u in enumerate(item["photo_urls"][:10])]
            send_media_with_caption(bot_token, chat_id, caption, secrets, photos=photos)
            print(f"[ok] Delivered {item['creator']} {item['id']} ({len(photos)} HD photo(s)) -> Telegram")


def main() -> int:
    vk_token = os.environ.get("VK_TOKEN", "").strip()
    creators_raw = os.environ.get("VK_CREATORS", ",".join(DEFAULT_CREATORS))
    creators = [c.strip() for c in creators_raw.split(",") if c.strip()]
    vk_cookies = os.environ.get("VK_COOKIES", "").strip() or None
    bot_token = os.environ.get("TG_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TG_CHAT_ID", "").strip()
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip() or None
    force_test_latest = os.environ.get("FORCE_TEST_LATEST", "").strip().lower() in ("1", "true", "yes")
    state_path = Path(os.environ.get("POSTED_IDS_FILE", Path(__file__).resolve().parent / "posted_ids.json"))

    if not vk_token or not bot_token or not chat_id:
        print("Error: VK_TOKEN, TG_BOT_TOKEN, and TG_CHAT_ID are required.", file=sys.stderr)
        return 1

    secrets = [vk_token, bot_token, chat_id, gemini_key or "", vk_cookies or ""]
    cookies_file: Path | None = None
    try:
        if vk_cookies:
            fd, tmp_name = tempfile.mkstemp(prefix="vk_cookies_", suffix=".txt")
            os.close(fd)
            cookies_file = Path(tmp_name)
            cookies_file.write_text(vk_cookies, encoding="utf-8")

        state = load_state(state_path, creators)
        for creator in creators:
            items = fetch_creator_items(creator, vk_token, secrets)
            if not items:
                print(f"[info] No items found for {creator}.")
                continue
            posted = state.get(creator, [])
            seen = set(posted)

            if force_test_latest or not posted:
                newest = items[-1]
                mode = "force_test_latest" if force_test_latest else "first-run bootstrap"
                print(f"[info] {mode} for {creator}: sending {newest['id']} ({newest['kind']}) and marking older seen.")
                deliver_item(newest, bot_token, chat_id, gemini_key, cookies_file, secrets)
                for it in items:
                    if it["id"] != newest["id"]:
                        posted = mark_ids(posted, it)
                posted = mark_ids(posted, newest)
                state[creator] = posted
                save_state(state_path, state)
                continue

            unseen = [
                it for it in items
                if it["id"] not in seen and not any(a in seen for a in (it.get("alt_ids") or []))
            ]
            if not unseen:
                print(f"[info] No new items for {creator} (checked {len(items)}).")
                continue

            print(f"[info] Found {len(unseen)} new item(s) for {creator}.")
            for entry in unseen:
                deliver_item(entry, bot_token, chat_id, gemini_key, cookies_file, secrets)
                posted = mark_ids(posted, entry)
                state[creator] = posted
                save_state(state_path, state)

        return 0
    finally:
        if cookies_file and cookies_file.exists():
            cookies_file.unlink(missing_ok=True)


if __name__ == "__main__":
    raise SystemExit(main())
