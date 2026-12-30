#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline downloader for purchased Youzan (有赞) knowledge-shop courses.

The course page is normally opened inside WeChat.  This script uses the
already-logged-in WeChat 4 for Windows browser session to call the same
course APIs and HLS streams that the page uses.  It is intended only for
courses the account owns and for personal offline study.

CLI:
    python youzan_course_dl.py list <course-url>
    python youzan_course_dl.py download <course-url> --out <directory> [--only 1,2,5-6]
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, unquote, urljoin, urlsplit

try:
    import requests
    from requests.cookies import RequestsCookieJar
except ImportError as exc:  # pragma: no cover
    raise SystemExit("This program needs the 'requests' package: pip install -r requirements.txt") from exc

try:
    from wechat_cookies import (
        WeChatCookieError,
        extract_wechat_youzan_cookies,
        load_cookie_file,
    )
except ImportError:  # when imported as python.youzan_course_dl
    from .wechat_cookies import (  # type: ignore
        WeChatCookieError,
        extract_wechat_youzan_cookies,
        load_cookie_file,
    )


__version__ = "0.1.0"

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/132.0.0.0 Safari/537.36 NetType/WIFI "
    "MicroMessenger/7.0.20.1781(0x6700143B) WindowsWechat(0x63090a13) "
    "UnifiedPCWindowsWechat(0xf254162e) XWEB/19163 Flue"
)
DEFAULT_REFERER = "https://www.youzan.com/"
DEFAULT_CONCURRENCY = 8
HLS_TIMEOUT = (15, 45)


class DownloadError(RuntimeError):
    pass


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def natural_key(text: str):
    """Human-friendly ordering: 0、…, 1、…上, 1、…下, 2、…, 《…》."""
    parts = re.findall(r"\d+|\D+", (text or "").lower())
    return [(0, int(p)) if p.isdigit() else (1, p) for p in parts]


def fmt_duration(seconds) -> str:
    if seconds is None:
        return "-"
    seconds = float(seconds)
    h = int(seconds // 3600)
    m = int(seconds % 3600 // 60)
    s = seconds % 60
    return ("%d:%02d:%04.1f" % (h, m, s)) if h else ("%d:%04.1f" % (m, s))


def human_size(num) -> str:
    if num is None:
        return "-"
    n = float(num)
    if n >= 1024 * 1024:
        return "%.1f MB" % (n / 1024 / 1024)
    if n >= 1024:
        return "%.0f KB" % (n / 1024)
    return "%d B" % n


# ---------------------------------------------------------------------------
# Cookies and HTTP session
# ---------------------------------------------------------------------------

def load_cookies(args):
    cookie_file = getattr(args, "cookie_file", None)
    if cookie_file:
        return load_cookie_file(cookie_file), {"source": "cookie-file", "profile": None}
    web_root = getattr(args, "web_root", None)
    try:
        return extract_wechat_youzan_cookies(web_root)
    except WeChatCookieError as exc:
        raise DownloadError(str(exc)) from exc


def make_session(cookies):
    session = requests.Session()
    jar = RequestsCookieJar()
    for c in cookies:
        name = c.get("name")
        host = str(c.get("domain") or c.get("host_key") or c.get("host") or "").strip()
        if not name or not host:
            continue
        try:
            jar.set(name, str(c.get("value", "")), domain=host, path=c.get("path") or "/")
        except Exception:  # noqa: BLE001 - ignore malformed cookie records
            continue
    session.cookies = jar
    session.headers.update({"User-Agent": DEFAULT_UA, "Accept-Language": "zh-CN,zh;q=0.9"})
    return session


# ---------------------------------------------------------------------------
# URL parsing and Youzan APIs
# ---------------------------------------------------------------------------

def parse_course_url(url: str):
    url = (url or "").strip()
    u = urlsplit(url)
    host = (u.hostname or "").lower()
    if not host.endswith(".youzan.com") and host != "youzan.com":
        raise DownloadError(
            "Expected a Youzan course link such as https://shop*.youzan.com/wscvis/... "
            "(got host %r)" % host
        )
    q = {k: list(v) for k, v in parse_qs(u.query, keep_blank_values=True).items()}
    if "?" in u.fragment:  # some copied links carry the query inside the hash
        fq = parse_qs(u.fragment.split("?", 1)[1], keep_blank_values=True)
        for k, v in fq.items():
            q.setdefault(k, v)

    def first(*names):
        for n in names:
            v = q.get(n)
            if v and v[0].strip():
                return v[0].strip()
        return None

    kdt_id = first("kdt_id", "kdtId")
    if not kdt_id:
        raise DownloadError("The course link has no kdt_id parameter")

    m = re.search(r"/wscvis/course/detail/([^/?#]+)", u.path)
    alias = unquote(m.group(1)) if m else first("alias", "courseAlias", "goodsAlias", "contentAlias")
    if not alias:
        raise DownloadError(
            "The course link has no course alias. Copy the link from the WeChat course page "
            "(… → 复制链接) and try again."
        )

    hint = first("fromColumn", "columnAlias", "column_alias")
    if not hint and first("p") == "columnshow":
        hint = alias
    return {
        "url": url,
        "scheme": u.scheme or "https",
        "host": host,
        "base": "%s://%s" % (u.scheme or "https", host),
        "kdtId": kdt_id,
        "alias": alias,
        "columnHint": hint,
    }


def _api_url(base, path):
    return base.rstrip("/") + path


def _api_json(session, url, params, referer, timeout=30):
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Referer": referer,
        "Origin": url.split("/wscvis/", 1)[0],
        "X-Requested-With": "XMLHttpRequest",
    }
    try:
        r = session.get(url, params=params, headers=headers, timeout=timeout)
    except requests.RequestException as exc:
        raise DownloadError("Could not reach Youzan: %s" % exc) from exc
    if r.status_code != 200:
        raise DownloadError("Youzan returned HTTP %d" % r.status_code)
    ctype = r.headers.get("content-type", "")
    if "json" not in ctype.lower() and not r.text.lstrip().startswith("{"):
        raise DownloadError(
            "Youzan did not return JSON. The login session may be missing or expired; "
            "open the purchased course in WeChat with the purchasing account and retry."
        )
    try:
        j = r.json()
    except ValueError as exc:
        raise DownloadError("Youzan returned invalid JSON") from exc
    if j.get("code") not in (0, "0", None):
        raise DownloadError("Youzan API error: %s" % (j.get("msg") or j.get("code")))
    return j


def _get_goods(session, base, kdt_id, alias):
    url = _api_url(base, "/wscvis/course/detail/goods.json")
    referer = "%s/wscvis/course/detail/%s?kdt_id=%s" % (base, alias, kdt_id)
    j = _api_json(session, url, {"alias": alias, "kdtId": kdt_id}, referer)
    return j.get("data") or {}


def _content_list(session, base, kdt_id, column_alias):
    """Return all items from contentAndLive.json (paged)."""
    url = _api_url(base, "/wscvis/knowledge/contentAndLive.json")
    referer = "/wscvis/course/detail/%s?kdt_id=%s" % (column_alias, kdt_id)
    items = []
    page = 1
    while page <= 100:
        params = {
            "columnAlias": column_alias,
            "pageNumber": page,
            "sortType": "asc",
            "goodsType": "1",
            "kdt_id": kdt_id,
            "t_vis_get": int(time.time() * 1000),
        }
        j = _api_json(session, url, params, base + referer)
        data = j.get("data") or {}
        content = data.get("content") or []
        if not content:
            break
        items += content
        total_pages = int(data.get("totalPages") or 1)
        if page >= total_pages:
            break
        page += 1
    return items


def resolve_course(session, link):
    """Find the column alias and fetch the raw item list for a course link."""
    base, kdt, alias = link["base"], link["kdtId"], link["alias"]
    hint = link.get("columnHint")
    candidates = []
    for c in (hint, alias):
        if c and c not in candidates:
            candidates.append(c)

    items = []
    column_alias = None
    for c in candidates:
        items = _content_list(session, base, kdt, c)
        if items:
            column_alias = c
            break

    if not items:
        # The link may point at a single lesson. Find its parent column.
        g = _get_goods(session, base, kdt, alias)
        gd = g.get("goodsData") or {}
        c = gd.get("content") or {}
        column_alias = c.get("columnAlias") or (gd.get("column") or {}).get("alias") or alias
        items = _content_list(session, base, kdt, column_alias)
    if not items:
        raise DownloadError(
            "No course content was found for this link. Make sure it is the full course link, "
            "not a share card or a short link."
        )

    title = ""
    for it in items:
        t = ((it.get("columnContentDTO") or {}).get("columnTitle") or it.get("columnTitle") or "")
        if t:
            title = t
            break
    if not title:
        try:
            g = _get_goods(session, base, kdt, items[0].get("alias") or alias)
            title = (((g.get("goodsData") or {}).get("column") or {}).get("title")
                     or (g.get("goodsData") or {}).get("content", {}).get("columnTitle") or "")
        except Exception:  # noqa: BLE001
            pass

    return {
        "title": title or "(untitled course)",
        "columnAlias": column_alias,
        "kdtId": kdt,
        "host": link["host"],
        "base": base,
        "inputUrl": link["url"],
        "items": items,
    }


def _owned(gd):
    """Whether the logged-in buyer owns this goods (several response shapes)."""
    for obj in (gd, gd.get("content") or {}, gd.get("column") or {}):
        if isinstance(obj, dict) and obj.get("isOwnAsset") is True:
            return True
    return False


def _to_int(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def build_catalog(session, course):
    """Enrich each raw column item with ownership, duration and document info."""
    raw = sorted(course["items"], key=lambda it: natural_key(str(it.get("title") or "")))
    entries = []
    errors = []
    for i, it in enumerate(raw, 1):
        alias = it.get("alias")
        title = it.get("title") or ""
        if not alias:
            continue
        try:
            g = _get_goods(session, course["base"], course["kdtId"], alias)
        except Exception as exc:  # noqa: BLE001
            errors.append({"number": i, "title": title, "error": str(exc)})
            g = {}
        gd = g.get("goodsData") or {}
        c = gd.get("content") or {}
        v = c.get("videoContentDTO") or {}
        docs = []
        for d in (c.get("documents") or []):
            if not isinstance(d, dict):
                continue
            ext = (d.get("fileExt") or "").lower().strip(".")
            docs.append({
                "name": d.get("name") or ("document" + ("." + ext if ext else "")),
                "ext": ext,
                "size": _to_int(d.get("size")),
                "url": d.get("url") or "",
                "id": d.get("id"),
            })
        if v.get("videoUrl") or v.get("videoId") or it.get("mediaType") == 3:
            kind = "video"
        elif docs:
            kind = "document"
        elif c.get("textContentDTO"):
            kind = "text"
        else:
            kind = "other"
        owned = _owned(gd)
        size_bytes = _to_int(v.get("videoWholeSize"))
        if size_bytes is None and docs:
            size_bytes = sum(d.get("size") or 0 for d in docs) or None
        entry = {
            "number": i,
            "alias": alias,
            "title": c.get("title") or title or alias,
            "kind": kind,
            "owned": owned,
            "mediaType": it.get("mediaType"),
            "durationSec": _to_int(v.get("videoDuration")),
            "sizeBytes": size_bytes,
            "videoUrl": v.get("videoUrl") or "",
            "documents": docs,
            "hasVideo": bool(v.get("videoUrl")),
            "isFree": it.get("isFree"),
        }
        if not gd:
            entry["hasVideo"] = False
        entries.append(entry)

    all_owned = bool(entries) and any(e["owned"] for e in entries)
    return {
        "title": course["title"],
        "columnAlias": course["columnAlias"],
        "kdtId": course["kdtId"],
        "host": course["host"],
        "base": course["base"],
        "owned": all_owned,
        "items": entries,
        "errors": errors,
    }


def public_item(e):
    return {
        "number": e["number"],
        "title": e["title"],
        "kind": e["kind"],
        "owned": e["owned"],
        "durationSec": e["durationSec"],
        "sizeBytes": e["sizeBytes"],
        "hasVideo": e["hasVideo"],
        "documents": [
            {"name": d.get("name"), "ext": d.get("ext"), "size": d.get("size")}
            for d in e.get("documents", [])
        ],
    }


def build_list_result(catalog):
    counts = {"total": len(catalog["items"]), "videos": 0, "documents": 0, "owned": 0}
    for e in catalog["items"]:
        if e["kind"] == "video":
            counts["videos"] += 1
        if e["kind"] == "document":
            counts["documents"] += 1
        if e["owned"]:
            counts["owned"] += 1
    return {
        "ok": True,
        "course": {
            "title": catalog["title"],
            "columnAlias": catalog["columnAlias"],
            "kdtId": catalog["kdtId"],
            "host": catalog["host"],
            "owned": catalog["owned"],
        },
        "counts": counts,
        "items": [public_item(e) for e in catalog["items"]],
        "errors": catalog.get("errors") or [],
    }


# ---------------------------------------------------------------------------
# HLS download + ffmpeg remux
# ---------------------------------------------------------------------------

def find_ffmpeg(explicit=None):
    if explicit:
        if Path(explicit).is_file():
            return explicit
        raise DownloadError("ffmpeg not found at %s" % explicit)
    env = os.environ.get("YOUZAN_DL_FFMPEG")
    if env and Path(env).is_file():
        return env
    p = shutil.which("ffmpeg")
    if p:
        return p
    try:
        import imageio_ffmpeg  # type: ignore

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:  # noqa: BLE001
        pass
    raise DownloadError(
        "ffmpeg is required. Install it (winget install Gyan.FFmpeg) or run "
        "'pip install imageio-ffmpeg' so it can be found automatically."
    )


def _probe_media(ffmpeg, path):
    """Return (duration_seconds, has_video, has_audio) reported by ffmpeg."""
    p = subprocess.run(
        [ffmpeg, "-hide_banner", "-i", str(path)], capture_output=True,
        text=True, encoding="utf-8", errors="replace", timeout=120,
    )
    text = p.stderr or ""
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", text)
    if not m:
        return None, False, False
    dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    return dur, "Video:" in text, "Audio:" in text


def _download_playlist(session, url, referer):
    r = session.get(url, headers={"Referer": referer}, timeout=30)
    if r.status_code != 200:
        raise DownloadError("Could not fetch playlist (HTTP %d)" % r.status_code)
    text = r.text
    if "#EXTM3U" not in text:
        raise DownloadError("The video playlist is invalid (no #EXTM3U)")
    return text


def _select_variant(text, base_url):
    """If this is a master playlist, return the highest-bandwidth variant URL."""
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    if not any(l.startswith("#EXT-X-STREAM-INF") for l in lines):
        return None
    best = None
    for i, line in enumerate(lines):
        if not line.startswith("#EXT-X-STREAM-INF"):
            continue
        m = re.search(r"BANDWIDTH=(\d+)", line)
        bw = int(m.group(1)) if m else 0
        for nxt in lines[i + 1:]:
            if not nxt.startswith("#"):
                if best is None or bw > best[0]:
                    best = (bw, urljoin(base_url, nxt))
                break
    return best[1] if best else None


def _parse_media_playlist(text, base_url):
    entries = []
    dur = None
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("#EXT-X-KEY"):
            if "METHOD=NONE" not in line.upper():
                raise DownloadError(
                    "This playlist is encrypted (EXT-X-KEY). Encrypted streams are not supported."
                )
        elif line.startswith("#EXTINF:"):
            try:
                dur = float(line.split(":", 1)[1].split(",", 1)[0])
            except ValueError:
                dur = 0.0
        elif line and not line.startswith("#"):
            entries.append((urljoin(base_url, line), dur if dur is not None else 0.0))
            dur = None
    return entries


def _get_media_playlist(session, url, referer):
    for _ in range(4):
        text = _download_playlist(session, url, referer)
        variant = _select_variant(text, url)
        if variant:
            url = variant
            continue
        if "#EXT-X-ENDLIST" not in text:
            raise DownloadError("Playlist is not a finished VOD playlist")
        entries = _parse_media_playlist(text, url)
        if not entries:
            raise DownloadError("The playlist contains no media segments")
        return url, entries
    raise DownloadError("Could not resolve the HLS master playlist")


def _download_one_segment(sess, url, path, timeout=HLS_TIMEOUT):
    if path.exists():
        try:
            if path.stat().st_size > 0 and path.stat().st_size % 188 == 0 \
                    and path.open("rb").read(1) == b"\x47":
                return "skip"
        except OSError:
            pass
        try:
            path.unlink()
        except OSError:
            pass
    last = ""
    for attempt in range(5):
        try:
            r = sess.get(url, timeout=timeout)
            if r.status_code == 200:
                data = r.content
                if len(data) >= 188 and len(data) % 188 == 0 and data[:1] == b"\x47":
                    tmp = path.with_suffix(".part")
                    tmp.write_bytes(data)
                    os.replace(tmp, path)
                    return "ok"
                last = "not a valid TS segment (len=%d)" % len(data)
            elif r.status_code in (403, 404, 410):
                last = "HTTP %d (signed URL may have expired)" % r.status_code
                if attempt >= 1:
                    break
            else:
                last = "HTTP %d" % r.status_code
        except Exception as exc:  # noqa: BLE001
            last = "%s: %s" % (type(exc).__name__, exc)
        time.sleep(min(1 + attempt * 2, 8))
    raise DownloadError("segment %s failed: %s" % (path.name, last))


def download_hls(session, playlist_url, out_file: Path, work_dir: Path,
                 expected_duration=None, concurrency=DEFAULT_CONCURRENCY, ffmpeg=None,
                 referer=DEFAULT_REFERER):
    """Download a VOD HLS stream and remux to MP4. Returns duration seconds."""
    out_file.parent.mkdir(parents=True, exist_ok=True)
    if out_file.exists():
        d, hv, ha = _probe_media(ffmpeg, out_file)
        if d is not None and hv and (expected_duration is None or abs(d - expected_duration) <= 5):
            log("  already present: %s" % out_file.name)
            return d
    work_dir.mkdir(parents=True, exist_ok=True)

    playlist_url, entries = _get_media_playlist(session, playlist_url, referer)
    n = len(entries)
    total = sum(d for _, d in entries)
    log("  %d HLS segments, %.2fs" % (n, total))

    tls = threading.local()

    def get_sess():
        s = getattr(tls, "s", None)
        if s is None:
            s = requests.Session()
            s.headers.update({
                "User-Agent": DEFAULT_UA,
                "Referer": referer,
                "Accept-Language": "zh-CN,zh;q=0.9",
            })
            tls.s = s
        return s

    def worker(i):
        return _download_one_segment(get_sess(), entries[i][0], work_dir / ("%05d.ts" % i))

    done = 0
    failed = []
    t0 = time.time()
    last_report = 0.0
    with cf.ThreadPoolExecutor(max_workers=max(1, int(concurrency))) as ex:
        futs = [ex.submit(worker, i) for i in range(n)]
        for fut in cf.as_completed(futs):
            try:
                fut.result()
            except Exception as exc:  # noqa: BLE001
                failed.append(str(exc))
            done += 1
            now = time.time()
            if done == n or (now - last_report) >= 10:
                last_report = now
                log("  segments %d/%d (%.1f%%)" % (done, n, 100.0 * done / n))
    if failed:
        raise DownloadError("HLS download failed: %s" % "; ".join(failed[:3]))

    for i in range(n):
        p = work_dir / ("%05d.ts" % i)
        if not p.exists() or p.stat().st_size % 188 != 0:
            raise DownloadError("HLS segment missing or invalid: %s" % p.name)

    combined = work_dir / "combined.ts"
    with open(combined, "wb") as dst:
        for i in range(n):
            with open(work_dir / ("%05d.ts" % i), "rb") as src:
                shutil.copyfileobj(src, dst, length=1024 * 1024)

    tmp_out = out_file.with_suffix(".tmp.mp4")
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(combined),
           "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
           "-movflags", "+faststart", str(tmp_out)]
    log("  remuxing with ffmpeg -> %s" % out_file.name)
    p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=3600)
    if p.returncode != 0:
        raise DownloadError("ffmpeg remux failed: %s" % ((p.stderr or "")[-500:]))
    os.replace(tmp_out, out_file)

    d, hv, ha = _probe_media(ffmpeg, out_file)
    if d is None or not hv:
        raise DownloadError("ffmpeg verification failed for %s" % out_file.name)
    if expected_duration is not None and abs(d - expected_duration) > 5:
        raise DownloadError(
            "duration mismatch for %s: got %.1fs, expected %.1fs" % (out_file.name, d, expected_duration)
        )
    log("  done: %.1fs, %.1f MB" % (d, out_file.stat().st_size / 1048576))
    shutil.rmtree(work_dir, ignore_errors=True)
    return d


# ---------------------------------------------------------------------------
# Helpers for output selection and documents
# ---------------------------------------------------------------------------

def sanitize_filename(name: str, max_len: int = 110) -> str:
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", (name or "untitled")).strip().strip(".")
    s = re.sub(r"\s+", " ", s)
    return (s[:max_len] or "untitled").rstrip(". ")


def parse_number_set(spec: str):
    """Parse '1,3-5,8' -> {1,3,4,5,8}."""
    out = set()
    if not spec:
        return None
    for part in str(spec).replace(" ", "").split(","):
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            out.update(range(int(a), int(b) + 1))
        else:
            out.add(int(part))
    return out


def download_document(session, url, dest: Path, size=None):
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size > 0 and (size is None or dest.stat().st_size == size):
        log("  already present: %s" % dest.name)
        return dest.stat().st_size
    tmp = dest.with_suffix(dest.suffix + ".part")
    try:
        with session.get(url, stream=True, timeout=(15, 60)) as r:
            if r.status_code != 200:
                raise DownloadError("document returned HTTP %d" % r.status_code)
            with open(tmp, "wb") as f:
                for chunk in r.iter_content(256 * 1024):
                    if chunk:
                        f.write(chunk)
        sz = tmp.stat().st_size
        if sz == 0:
            raise DownloadError("downloaded document is empty")
        if dest.suffix.lower() == ".pdf" and tmp.open("rb").read(4) != b"%PDF":
            raise DownloadError("downloaded file is not a PDF")
        os.replace(tmp, dest)
        return sz
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def get_catalog(args):
    cookies, meta = load_cookies(args)
    session = make_session(cookies)
    link = parse_course_url(args.url)
    course = resolve_course(session, link)
    catalog = build_catalog(session, course)
    return session, catalog, meta


def cmd_list(args):
    _session, catalog, _meta = get_catalog(args)
    result = build_list_result(catalog)
    if not args.json:
        c = result["course"]
        print("%s" % c["title"])
        print("店铺：%s   已购：%s" % (c["host"], "是" if c["owned"] else "否/未确认"))
        print("")
        for e in result["items"]:
            if e["kind"] == "video":
                desc = "视频  %s  %s" % (fmt_duration(e["durationSec"]), human_size(e["sizeBytes"]))
            elif e["kind"] == "document":
                names = ", ".join(d["name"] for d in e["documents"])
                desc = "文档  %s  %s" % (human_size(e["sizeBytes"]), names)
            else:
                desc = e["kind"]
            print("%2d. %-30s %s%s" % (e["number"], e["title"], desc, "" if e["owned"] else "  (未购/不可下载)"))
        if not c["owned"]:
            print("\n未检测到已购权限：请确认用购买课程的微信账号在微信里打开过该课程。")
    return result


def _select_entries(catalog, only):
    entries = catalog["items"]
    if only is None:
        return [e for e in entries if e["owned"] and e["kind"] in ("video", "document")]
    wanted = parse_number_set(only)
    bynum = {e["number"]: e for e in entries}
    bad = sorted(n for n in wanted if n not in bynum)
    if bad:
        raise DownloadError("Lesson number(s) not in the course list: %s" % bad)
    return [bynum[n] for n in sorted(wanted)]


def cmd_download(args):
    session, catalog, _meta = get_catalog(args)
    out_dir = Path(args.out).expanduser() if args.out else (
        Path.cwd() / "youzan-course-downloads" / sanitize_filename(catalog["title"])
    )
    out_dir = out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    ffmpeg = find_ffmpeg(getattr(args, "ffmpeg", None))
    selected = _select_entries(catalog, getattr(args, "only", None))

    if not selected:
        raise DownloadError("Nothing to download: no owned, downloadable items were selected.")

    unowned = [e for e in selected if not e["owned"]]
    if unowned:
        raise DownloadError(
            "No purchased access was detected for: %s. Open the course in WeChat "
            "with the purchasing account and retry." % ", ".join(e["title"] for e in unowned[:3])
        )

    work_root = out_dir / ".youzan_download_tmp"
    downloaded, skipped, failed = [], [], []
    include_docs = not getattr(args, "no_documents", False)

    for e in selected:
        log("[%02d] %s" % (e["number"], e["title"]))
        try:
            if e["kind"] == "video":
                if not e.get("videoUrl"):
                    raise DownloadError("no video URL returned (not owned or unsupported item)")
                out_file = out_dir / ("%02d_%s.mp4" % (e["number"], sanitize_filename(e["title"])))
                if out_file.exists():
                    d, hv, _ha = _probe_media(ffmpeg, out_file)
                    if hv and d is not None and (e.get("durationSec") is None
                                                  or abs(d - e["durationSec"]) <= 5):
                        skipped.append({"number": e["number"], "title": e["title"],
                                        "path": str(out_file), "bytes": out_file.stat().st_size,
                                        "durationSec": d, "reason": "already exists and verified"})
                        continue
                dur = download_hls(
                    session, e["videoUrl"], out_file, work_root / e["alias"],
                    expected_duration=e.get("durationSec"), concurrency=args.concurrency,
                    ffmpeg=ffmpeg, referer=catalog["base"] + "/",
                )
                downloaded.append({"number": e["number"], "title": e["title"], "kind": "video",
                                   "path": str(out_file), "bytes": out_file.stat().st_size,
                                   "durationSec": round(dur, 2)})
            elif e["kind"] == "document":
                if not include_docs:
                    skipped.append({"number": e["number"], "title": e["title"], "reason": "documents disabled"})
                    continue
                docs = e.get("documents") or []
                if not docs:
                    raise DownloadError("document has no download URL")
                for k, d in enumerate(docs):
                    if not d.get("url"):
                        raise DownloadError("document has no download URL (access not confirmed)")
                    ext = d.get("ext") or "pdf"
                    nm = d.get("name") or e["title"]
                    if not nm.lower().endswith("." + ext.lower()):
                        nm = nm + "." + ext
                    prefix = "%02d_" % e["number"]
                    if len(docs) > 1:
                        prefix += "%d_" % (k + 1)
                    out_file = out_dir / (prefix + sanitize_filename(nm, 130))
                    sz = download_document(session, d["url"], out_file, d.get("size"))
                    downloaded.append({"number": e["number"], "title": e["title"], "kind": "document",
                                       "path": str(out_file), "bytes": sz})
            else:
                skipped.append({"number": e["number"], "title": e["title"],
                                "reason": "unsupported item kind: " + e["kind"]})
        except Exception as exc:  # noqa: BLE001
            log("  FAILED: %s" % exc)
            failed.append({"number": e["number"], "title": e["title"], "error": str(exc)})

    try:
        if work_root.exists() and not any(work_root.iterdir()):
            work_root.rmdir()
    except OSError:
        pass

    result = {
        "ok": not failed and bool(downloaded or skipped),
        "outDir": str(out_dir),
        "course": {"title": catalog["title"], "columnAlias": catalog["columnAlias"],
                   "kdtId": catalog["kdtId"], "host": catalog["host"]},
        "downloaded": downloaded,
        "skipped": skipped,
        "failed": failed,
    }
    if not args.json:
        print("\n完成：新下载 %d 个，跳过 %d 个，失败 %d 个" % (len(downloaded), len(skipped), len(failed)))
        print("目录：%s" % out_dir)
        for x in downloaded:
            print("  + %s" % x["path"])
        for x in failed:
            print("  ! %s: %s" % (x["title"], x["error"]))
    return result


# ---------------------------------------------------------------------------
# CLI plumbing
# ---------------------------------------------------------------------------

def build_parser():
    p = argparse.ArgumentParser(
        prog="youzan-course-dl",
        description="List/download purchased Youzan knowledge-shop courses using the WeChat login session.",
    )
    p.add_argument("--json", action="store_true", help="print one JSON object to stdout")
    sub = p.add_subparsers(dest="command", required=True)

    pl = sub.add_parser("list", help="list a course's lessons")
    pl.add_argument("url", help="Youzan course link copied from WeChat")
    pl.add_argument("--cookie-file", help="optional JSON cookie export instead of the local WeChat session")
    pl.add_argument("--web-root", help="advanced: WeChat radium/web directory")
    pl.set_defaults(func=cmd_list)

    pd = sub.add_parser("download", help="download lessons")
    pd.add_argument("url", help="Youzan course link copied from WeChat")
    pd.add_argument("--out", help="output directory (default: ./youzan-course-downloads/<course title>)")
    pd.add_argument("--only", help="lesson numbers such as 1,2,5-6 (default: all owned downloadable items)")
    pd.add_argument("--cookie-file", help="optional JSON cookie export instead of the local WeChat session")
    pd.add_argument("--web-root", help="advanced: WeChat radium/web directory")
    pd.add_argument("--concurrency", type=int, default=DEFAULT_CONCURRENCY, help="HLS segment workers")
    pd.add_argument("--ffmpeg", help="path to ffmpeg.exe")
    pd.add_argument("--no-documents", action="store_true", help="do not download document handouts")
    pd.set_defaults(func=cmd_download)
    return p


def main(argv=None):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    try:
        import wechat_cookies

        wechat_cookies.extract_wechat_youzan_cookies  # noqa: B018 - make sure the module loaded
    except Exception:  # noqa: BLE001
        pass

    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        result = args.func(args)
        if args.json:
            print(json.dumps(result, ensure_ascii=False))
        if result.get("ok") is False:
            return 1
        return 0
    except DownloadError as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        else:
            print("Error: %s" % exc, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        if args.json:
            print(json.dumps({"ok": False, "error": "interrupted"}, ensure_ascii=False))
        return 130
    except Exception as exc:  # noqa: BLE001
        if args.json:
            print(json.dumps({"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}, ensure_ascii=False))
        else:
            print("Unexpected error: %s: %s" % (type(exc).__name__, exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
