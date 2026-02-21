#!/usr/bin/env python3
"""
Moodle Course Offline Scraper
==============================
Authenticates via a browser session cookie, walks every section of a Moodle
course, downloads text + images + audio, and saves a self-contained offline
HTML website you can read without internet access.

Works with any Moodle site that uses the Topics or Weekly course format.
Built-in theme presets (snap, boost, classic) cover the most common content
selector patterns; a --theme custom mode lets you supply your own selector.

Quick start
-----------
  python moodle_scraper.py \\
      --url "https://moodle.example.com/course/view.php?id=42" \\
      --session-cookie "YOUR_MOODLE_SESSION_VALUE"

Requirements
------------
  pip install playwright beautifulsoup4 requests
  playwright install chromium
"""

import argparse
import asyncio
import base64
import hashlib
import json
import mimetypes
import re
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

import requests
from bs4 import BeautifulSoup, NavigableString
from playwright.async_api import async_playwright, Page

# ── Constants ─────────────────────────────────────────────────────────────────
MAX_RETRIES  = 3
DEFAULT_COOKIE_NAME = "MoodleSession"

# ── Theme presets ─────────────────────────────────────────────────────────────
# Each preset defines:
#   content_selectors – tried in order; first with non-empty text wins
#   junk_selectors    – elements removed from the content area before saving
THEMES = {
    "snap": {
        "content_selectors": [
            ".section-item .content",           # full section: summary + activity list
            ".single-section .course-section-header + div",
            ".course-content .single-section",
            "#region-main .course-content",
            "#region-main",
        ],
        "junk_selectors": (
            ".section-navigation, .section_footer, .jumpmenu, "
            ".breadcrumb-nav, #snap-footer-alert, .sk-fading-circle, "
            "script, style, noscript, .editbutton, "
            ".snap-activity-meta, .activityiconcontainer, "
            ".sectionbadges, .bulkselect, .drawerheader, "
            ".course-section-header, [data-region='sectionbadges']"
        ),
    },
    "boost": {
        "content_selectors": [
            "#region-main [data-for='section_title'] + div",
            ".course-content .section.main .content",
            "#region-main .course-content",
            "#region-main",
        ],
        "junk_selectors": (
            ".section-navigation, .section_footer, .jumpmenu, "
            ".breadcrumb-nav, .activity-navigation, "
            "script, style, noscript, .editbutton, "
            ".sectionbadges, .bulkselect, .drawer, "
            "[data-region='sectionbadges'], .course-section-header"
        ),
    },
    "classic": {
        "content_selectors": [
            ".course-content .section.main .content",
            "#region-main .course-content",
            "#region-main",
            "#content",
        ],
        "junk_selectors": (
            ".section-navigation, .section_footer, .jumpmenu, "
            ".breadcrumb, script, style, noscript, .editbutton, "
            "#action-menu-toggle-0, .moodle-actionmenu"
        ),
    },
    "custom": {
        # Filled in at runtime from --content-selector
        "content_selectors": ["#region-main"],
        "junk_selectors": "script, style, noscript",
    },
}

# ── Styling ───────────────────────────────────────────────────────────────────
PAGE_CSS = """
body  { font-family: Georgia, serif; font-size: 16px; line-height: 1.75;
        max-width: 920px; margin: 0 auto; padding: 0 24px 60px; color: #222; }
h1   { font-size: 1.6em; color: #1a1a2e; border-bottom: 2px solid #3bcedb;
       padding-bottom: 6px; }
h2, h3 { color: #333; }
img  { max-width: 100%; height: auto; display: block; margin: 14px 0; }
a    { color: #0066cc; }
pre, code { background: #f4f4f4; padding: 2px 6px; border-radius: 3px;
            font-size: 0.9em; }
table { border-collapse: collapse; width: 100%; margin: 14px 0; }
td, th { border: 1px solid #ccc; padding: 6px 10px; }
details { border: 1px solid #ddd; border-radius: 4px;
          padding: 8px 12px; margin: 12px 0; background: #fafafa; }
summary { cursor: pointer; font-weight: bold; }
audio { display: block; margin: 12px 0; width: 100%; max-width: 600px; }
.nav-bar { background: #1a1a2e; color: #fff; padding: 10px 20px;
           position: sticky; top: 0; z-index: 99; display: flex;
           justify-content: space-between; align-items: center;
           margin: 0 -24px 24px; }
.nav-bar a { color: #aef; text-decoration: none; margin: 0 8px; font-size: .9em; }
.nav-bar a:hover { text-decoration: underline; }
"""

INDEX_CSS = """
body { font-family: Arial, sans-serif; max-width: 820px; margin: 40px auto;
       padding: 0 20px 60px; background: #f7f7f7; color: #222; }
h1   { color: #1a1a2e; border-bottom: 3px solid #3bcedb; padding-bottom: 8px; }
p    { color: #555; }
ul   { list-style: none; padding: 0; margin: 0; }
li   { border-bottom: 1px solid #e0e0e0; }
li a { display: block; padding: 7px 12px; color: #0066cc;
       text-decoration: none; white-space: nowrap; overflow: hidden;
       text-overflow: ellipsis; }
li a:hover { background: #eef; }
.depth-0 { font-weight: bold; background: #eef4ff; }
.depth-1 a { padding-left: 28px !important; }
.depth-2 a { padding-left: 44px !important; font-size: .95em; }
.depth-3 a { padding-left: 60px !important; font-size: .9em; color: #555; }
"""

# ── General helpers ───────────────────────────────────────────────────────────

def slugify(text: str) -> str:
    text = re.sub(r"[^\w\s-]", "", text.lower())
    return re.sub(r"\s+", "-", text).strip("-")[:80]


def asset_filename(url: str) -> str:
    h   = hashlib.md5(url.encode()).hexdigest()[:12]
    ext = Path(urllib.parse.urlparse(url).path).suffix.lower() or ".bin"
    if len(ext) > 6 or "?" in ext:
        ext = ".bin"
    return f"{h}{ext}"


def download_asset(session: requests.Session, url: str,
                   assets_dir: Path) -> "Path | None":
    """Download a remote asset, cache it locally, return Path or None."""
    if url.startswith("data:"):
        try:
            header, data = url.split(",", 1)
            mime  = header.split(":")[1].split(";")[0]
            ext   = mimetypes.guess_extension(mime) or ".bin"
            fname = assets_dir / (hashlib.md5(data[:64].encode()).hexdigest()[:12] + ext)
            if not fname.exists():
                fname.write_bytes(base64.b64decode(data))
            return fname
        except Exception:
            return None

    fname = assets_dir / asset_filename(url)
    if fname.exists():
        return fname

    for attempt in range(MAX_RETRIES):
        try:
            r = session.get(url, timeout=30, stream=True)
            if r.status_code == 200:
                fname.write_bytes(r.content)
                return fname
            elif r.status_code in (401, 403):
                print(f"    [warn] asset forbidden (cookie expired?): {url}")
                return None
        except Exception as e:
            print(f"    [warn] asset error ({attempt+1}/{MAX_RETRIES}): {e}")
            time.sleep(1)
    return None


def download_via_redirect(session: requests.Session, url: str,
                          assets_dir: Path) -> "Path | None":
    """
    Follow a Moodle mod/resource wrapper URL (or any redirect chain) and
    download whatever the server ultimately serves.

    Moodle's /mod/resource/view.php redirects to a pluginfile.php URL.
    We follow all redirects, then download from the final URL.
    The filename is taken from Content-Disposition if present, otherwise
    the URL path.  Returns a local Path or None on failure.
    """
    for attempt in range(MAX_RETRIES):
        try:
            # HEAD first to follow redirects cheaply and get the final URL
            head = session.head(url, timeout=20, allow_redirects=True)
            final_url = head.url

            # Determine a good filename
            cd = head.headers.get("Content-Disposition", "")
            fname_match = re.search(
                r'filename[*]?=["\']?(?:UTF-8\'\')?([^"\';\r\n]+)',
                cd, re.IGNORECASE)
            if fname_match:
                raw_name = urllib.parse.unquote(fname_match.group(1).strip())
            else:
                raw_name = Path(urllib.parse.urlparse(final_url).path).name
                raw_name = urllib.parse.unquote(raw_name)

            # Sanitise – keep only safe characters
            raw_name = re.sub(r'[\/:*?"<>|]', '_', raw_name) or "file"

            # Use a hash prefix to avoid collisions between same-named files
            h = hashlib.md5(final_url.encode()).hexdigest()[:8]
            local_name = f"{h}_{raw_name}"
            local_path = assets_dir / local_name

            if local_path.exists():
                return local_path

            # Now actually download
            r = session.get(final_url, timeout=60, stream=True)
            if r.status_code == 200:
                local_path.write_bytes(r.content)
                return local_path
            elif r.status_code in (401, 403):
                print(f"    [warn] resource forbidden (cookie expired?): {url}")
                return None
        except Exception as e:
            print(f"    [warn] redirect-download error ({attempt+1}/{MAX_RETRIES}): {e}")
            time.sleep(1)
    return None


def dedup_slugs(sections: list) -> None:
    """Ensure every section has a unique slug (mutates in place)."""
    seen: dict = {}
    for s in sections:
        base = s["slug"]
        if base in seen:
            seen[base] += 1
            s["slug"] = f"{base}-{seen[base]}"
        else:
            seen[base] = 0


# ── Audio handling ────────────────────────────────────────────────────────────

AUDIO_EXTS  = {".mp3", ".ogg", ".oga", ".wav", ".flac", ".aac", ".m4a", ".opus"}
AUDIO_MIMES = {
    ".mp3":  "audio/mpeg",
    ".ogg":  "audio/ogg",
    ".oga":  "audio/ogg",
    ".wav":  "audio/wav",
    ".flac": "audio/flac",
    ".aac":  "audio/aac",
    ".m4a":  "audio/mp4",
    ".opus": "audio/ogg; codecs=opus",
}

# Strings that indicate audio somewhere in raw page HTML (for --test-audio scan)
AUDIO_SIGNALS = [
    "mediaplugin", "filter_mediaplugin",
    ".mp3", ".ogg", ".oga", ".m4a", ".wav", ".flac", ".aac", ".opus",
    "audio/mpeg", "audio/ogg",
]

# File extensions to download and localise when found in <a href> links
DOWNLOAD_EXTS = {
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".zip", ".tar", ".gz", ".7z", ".rar",
    ".txt", ".csv", ".rtf", ".odt", ".ods", ".odp",
    ".mp4", ".webm", ".mov", ".avi", ".mkv", ".m4v",
}

VIDEO_EXTS = {'.mp4', '.webm', '.mov', '.avi', '.mkv', '.m4v', '.ogv'}


def _is_video_url(url: str) -> bool:
    return any(urllib.parse.urlparse(url).path.lower().endswith(e)
               for e in VIDEO_EXTS)


def _is_download_url(url: str) -> bool:
    """Return True if the URL points to a file we should download and localise."""
    path = urllib.parse.urlparse(url).path.lower()
    return any(path.endswith(e) for e in DOWNLOAD_EXTS | AUDIO_EXTS | VIDEO_EXTS)


def _is_same_origin(url: str, base_url: str) -> bool:
    return (urllib.parse.urlparse(url).netloc ==
            urllib.parse.urlparse(base_url).netloc)


def _is_audio_url(url: str) -> bool:
    return any(urllib.parse.urlparse(url).path.lower().endswith(e)
               for e in AUDIO_EXTS)


def _extract_media_url(el: BeautifulSoup, base_url: str) -> "str | None":
    """Find the real media URL inside a Moodle mediaplugin container."""
    candidates = []
    for tag, attr in [("video",  "src"), ("audio",  "src"),
                      ("source", "src"), ("embed",  "src"),
                      ("object", "data"), ("a",     "href")]:
        for child in el.find_all(tag):
            raw = child.get(attr, "").strip()
            if raw:
                candidates.append(urllib.parse.urljoin(base_url, raw))
    for attr, val in el.attrs.items():
        if attr.startswith("data-") and isinstance(val, str) and val.startswith("http"):
            candidates.append(val)

    for url in candidates:
        if _is_audio_url(url):
            return url
    for url in candidates:
        if "pluginfile.php" in url:
            return url
    return None


def _make_audio_tag(soup: BeautifulSoup, src: str,
                    media_url: str) -> BeautifulSoup:
    """Build a clean <audio controls> element with a typed <source>."""
    ext       = Path(urllib.parse.urlparse(media_url).path).suffix.lower()
    audio_tag = soup.new_tag("audio", controls=True)
    source    = soup.new_tag("source", src=src)
    if ext in AUDIO_MIMES:
        source["type"] = AUDIO_MIMES[ext]
    audio_tag.append(source)
    audio_tag.append(NavigableString(
        f'Your browser does not support audio. <a href="{src}">Download</a>'
    ))
    return audio_tag


def replace_moodle_audio(content: BeautifulSoup, soup: BeautifulSoup,
                         base_url: str, session: requests.Session,
                         assets_dir: Path) -> None:
    """
    Replace all Moodle audio plugin markup with plain HTML5 <audio> elements.

    Handles:
      1. div/span.mediaplugin wrappers (Moodle media filter)
      2. <video> tags that actually point at audio files (Snap theme quirk)
      3. Bare <object> or <embed> pointing at audio files
    """
    replaced = 0

    # 1. Moodle mediaplugin wrapper divs / spans
    for container in content.select(
        "div.mediaplugin, span.mediaplugin, "
        "div.filter_mediaplugin, span.filter_mediaplugin_audio, "
        "[class*='mediaplugin']"
    ):
        media_url = _extract_media_url(container, base_url)
        if not media_url:
            continue
        local = download_asset(session, media_url, assets_dir)
        src   = f"../assets/{local.name}" if local else media_url
        container.replace_with(_make_audio_tag(soup, src, media_url))
        replaced += 1

    # 2. <video> tags pointing at audio files
    for video in content.find_all("video"):
        srcs = []
        if video.get("src"):
            srcs.append(urllib.parse.urljoin(base_url, video["src"]))
        for source in video.find_all("source"):
            if source.get("src"):
                srcs.append(urllib.parse.urljoin(base_url, source["src"]))
        audio_srcs = [u for u in srcs if _is_audio_url(u)]
        if not audio_srcs:
            continue
        local = download_asset(session, audio_srcs[0], assets_dir)
        src   = f"../assets/{local.name}" if local else audio_srcs[0]
        video.replace_with(_make_audio_tag(soup, src, audio_srcs[0]))
        replaced += 1

    # 3. Bare <object> / <embed> pointing at audio files
    for tag, attr in [("object", "data"), ("embed", "src")]:
        for el in content.find_all(tag):
            raw = el.get(attr, "").strip()
            if not raw:
                continue
            abs_url = urllib.parse.urljoin(base_url, raw)
            if not _is_audio_url(abs_url):
                continue
            local = download_asset(session, abs_url, assets_dir)
            src   = f"../assets/{local.name}" if local else abs_url
            el.replace_with(_make_audio_tag(soup, src, abs_url))
            replaced += 1

    if replaced:
        print(f"    [audio] replaced {replaced} embed(s) with <audio> tags")


def rewrite_assets(content: BeautifulSoup, soup: BeautifulSoup,
                   session: requests.Session,
                   base_url: str, assets_dir: Path) -> "list[str]":
    """
    Localise all embedded and linked assets in the content block.

    Pass 1 – Moodle audio plugin markup  → clean <audio> elements
    Pass 2 – img/audio/source src attrs  → download + rewrite to ../assets/
    Pass 3 – <video> src attrs           → download if a real video file
    Pass 4 – <iframe> embeds             → cannot localise; add to omissions
    Pass 5 – <a href> file attachments   → download PDFs/docs/video + rewrite;
                                           PDFs also get an inline <object> viewer

    Returns a list of omission description strings.
    """
    omissions = []

    # Pass 1: Moodle audio plugin wrappers -> <audio>
    replace_moodle_audio(content, soup, base_url, session, assets_dir)

    # Pass 2: standard media src attributes
    for tag, attr in [("img", "src"), ("audio", "src"),
                      ("source", "src"), ("track", "src")]:
        for el in content.find_all(tag):
            raw = el.get(attr, "").strip()
            if not raw or raw.startswith("#") or raw.startswith("../assets/"):
                continue
            abs_url = urllib.parse.urljoin(base_url, raw)
            local   = download_asset(session, abs_url, assets_dir)
            if local:
                el[attr] = f"../assets/{local.name}"
            else:
                omissions.append(f"media src not downloaded: {abs_url}")

    # Pass 3: <video> tags with a direct src=
    for video in content.find_all("video"):
        raw = video.get("src", "").strip()
        if not raw or raw.startswith("../assets/"):
            continue
        abs_url = urllib.parse.urljoin(base_url, raw)
        if _is_video_url(abs_url):
            local = download_asset(session, abs_url, assets_dir)
            if local:
                video["src"] = f"../assets/{local.name}"
            else:
                omissions.append(f"video not downloaded: {abs_url}")
        else:
            omissions.append(
                f"video src not a known file type (streaming?): {abs_url}")

    # Pass 4: <iframe> embeds – cannot be localised; classify and report
    for iframe in content.find_all("iframe"):
        src = iframe.get("src", "").strip()
        if not src:
            continue
        abs_url = urllib.parse.urljoin(base_url, src)
        low = abs_url.lower()
        if "youtube.com" in low or "youtu.be" in low:
            kind = "YouTube embed"
        elif "kaltura" in low:
            kind = "Kaltura video embed"
        elif "vimeo.com" in low:
            kind = "Vimeo embed"
        elif "h5p" in low:
            kind = "H5P interactive embed"
        else:
            kind = "iframe embed"
        omissions.append(f"{kind} (requires live session): {abs_url}")

    # Pass 5: <a href> file attachment links
    # Three cases handled:
    #   a) pluginfile.php direct links  – download as-is
    #   b) same-origin links with known file extension – download as-is
    #   c) mod/resource (and mod/folder) wrapper links – follow redirect,
    #      then download whatever the server serves (commonly a PDF)
    for a in content.find_all("a", href=True):
        href = a["href"].strip()
        if not href or href.startswith("#") or href.startswith("../assets/"):
            continue
        abs_url = urllib.parse.urljoin(base_url, href)
        is_pluginfile  = "pluginfile.php" in abs_url
        is_same_origin = _is_same_origin(abs_url, base_url)
        is_dl          = _is_download_url(abs_url)
        is_mod_resource = (is_same_origin and
                           re.search(r"/mod/(resource|folder)/view\.php", abs_url))

        if not (is_pluginfile or (is_same_origin and is_dl) or is_mod_resource):
            continue

        # mod/resource links need redirect-following to reach the actual file
        if is_mod_resource and not is_pluginfile:
            local = download_via_redirect(session, abs_url, assets_dir)
        else:
            local = download_asset(session, abs_url, assets_dir)

        if local:
            a["href"] = f"../assets/{local.name}"
            # PDFs: also insert an inline <object> viewer above the link
            if local.suffix.lower() == ".pdf":
                label   = a.get_text(strip=True) or local.name
                obj     = soup.new_tag(
                    "object",
                    data=f"../assets/{local.name}",
                    type="application/pdf",
                    style="width:100%;height:80vh;display:block;margin:12px 0;"
                )
                fallback = soup.new_tag("a", href=f"../assets/{local.name}")
                fallback.string = f"Download PDF: {label}"
                obj.append(fallback)
                a.insert_before(obj)
        else:
            omissions.append(f"attachment not downloaded: {abs_url}")

    return omissions


# ── HTML output ───────────────────────────────────────────────────────────────

def build_nav_bar(sections: list, current_slug: str) -> str:
    prev_s = next_s = None
    for i, s in enumerate(sections):
        if s["slug"] == current_slug:
            prev_s = sections[i - 1] if i > 0 else None
            next_s = sections[i + 1] if i < len(sections) - 1 else None
            break
    p = (f'<a href="{prev_s["slug"]}.html">&#8592; {prev_s["title"][:35]}</a>'
         if prev_s else '<span style="opacity:.4">&#8592; first</span>')
    n = (f'<a href="{next_s["slug"]}.html">{next_s["title"][:35]} &#8594;</a>'
         if next_s else '<span style="opacity:.4">last &#8594;</span>')
    return (f'<nav class="nav-bar"><div>{p}</div>'
            f'<a href="../index.html">&#128218; Index</a>'
            f'<div>{n}</div></nav>')


def save_page(slug: str, title: str, body_html: str,
              sections: list, pages_dir: Path) -> None:
    nav  = build_nav_bar(sections, slug)
    html = (f'<!DOCTYPE html>\n<html lang="en">\n<head>\n'
            f'  <meta charset="utf-8">\n'
            f'  <meta name="viewport" content="width=device-width,initial-scale=1">\n'
            f'  <title>{title} - Offline</title>\n'
            f'  <style>{PAGE_CSS}</style>\n'
            f'</head>\n<body>\n{nav}\n'
            f'<main>\n<h1>{title}</h1>\n{body_html}\n</main>\n'
            f'{nav}\n</body>\n</html>')
    (pages_dir / f"{slug}.html").write_text(html, encoding="utf-8")


def save_index(sections: list, output_dir: Path, course_url: str) -> None:
    rows = []
    for s in sections:
        d = min(s.get("depth", 0), 3)
        rows.append(f'<li class="depth-{d}">'
                    f'<a href="pages/{s["slug"]}.html">{s["title"]}</a></li>')
    html = (f'<!DOCTYPE html>\n<html lang="en">\n<head>\n'
            f'  <meta charset="utf-8">\n'
            f'  <meta name="viewport" content="width=device-width,initial-scale=1">\n'
            f'  <title>Moodle Course - Offline Index</title>\n'
            f'  <style>{INDEX_CSS}</style>\n'
            f'</head>\n<body>\n'
            f'<h1>&#128218; Moodle Course (Offline)</h1>\n'
            f'<p>Generated {time.strftime("%Y-%m-%d %H:%M")} &nbsp;|&nbsp; '
            f'{len(sections)} sections &nbsp;|&nbsp; '
            f'<a href="{course_url}">Original course</a></p>\n'
            f'<ul>{"".join(rows)}</ul>\n'
            f'</body>\n</html>')
    (output_dir / "index.html").write_text(html, encoding="utf-8")


# ── Cookie loading ────────────────────────────────────────────────────────────

def load_cookies(args: argparse.Namespace) -> list:
    """
    Return a list of Playwright-compatible cookie dicts from one of:
      --session-cookie VALUE   raw session cookie value string
      --cookie-file FILE.txt   plain text file with just the value
      --cookie-file FILE.json  JSON export from EditThisCookie/Cookie-Editor
    """
    base_url    = args.url
    domain      = urllib.parse.urlparse(base_url).netloc
    cookie_name = args.cookie_name
    raw_value   = None
    extra       = []

    if args.session_cookie:
        raw_value = args.session_cookie.strip()
    elif args.cookie_file:
        path = Path(args.cookie_file)
        if not path.exists():
            print(f"[!] Cookie file not found: {path}")
            sys.exit(1)
        text = path.read_text(encoding="utf-8").strip()
        if text.startswith("[") or text.startswith("{"):
            try:
                data = json.loads(text)
            except json.JSONDecodeError as e:
                print(f"[!] Failed to parse cookie JSON: {e}")
                sys.exit(1)
            if isinstance(data, dict):
                data = [data]
            for c in data:
                name  = c.get("name", "")
                value = c.get("value", "")
                if not name or not value:
                    continue
                expires = c.get("expirationDate", c.get("expires", -1))
                if isinstance(expires, float):
                    expires = int(expires)
                cdomain = c.get("domain", domain).lstrip(".")
                extra.append({
                    "name":     name,
                    "value":    value,
                    "domain":   cdomain,
                    "path":     c.get("path", "/"),
                    "secure":   c.get("secure", True),
                    "sameSite": c.get("sameSite", "Lax"),
                })
                if name == cookie_name:
                    raw_value = value
        else:
            raw_value = text

    cookies = list(extra)
    if raw_value and not any(c["name"] == cookie_name for c in cookies):
        cookies.append({
            "name":     cookie_name,
            "value":    raw_value,
            "domain":   domain,
            "path":     "/",
            "secure":   True,
            "sameSite": "Lax",
        })

    if not cookies:
        print("[!] No cookies found in the provided input.")
        sys.exit(1)
    return cookies


def make_requests_session(cookies: list) -> requests.Session:
    session = requests.Session()
    session.headers["User-Agent"] = (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )
    for c in cookies:
        session.cookies.set(c["name"], c["value"],
                            domain=c.get("domain", ""), path=c.get("path", "/"))
    return session


# ── Playwright helpers ────────────────────────────────────────────────────────

async def verify_session(page: Page, course_url: str) -> bool:
    print("[*] Verifying session cookie …")
    await page.goto(course_url, wait_until="domcontentloaded", timeout=20000)
    await page.wait_for_timeout(1500)
    if "login" in page.url.lower():
        print("[!] Cookie invalid or expired – redirected to login page.")
        print("    Grab a fresh session cookie from your browser and retry.")
        return False
    print(f"[+] Session valid  ({await page.title()})")
    return True



async def detect_theme(page: Page) -> str:
    """
    Inspect the already-loaded course page and return the best-matching
    theme preset name. Uses the <body> class and known landmark element
    IDs as signals rather than scanning the full HTML.

    Precedence: snap -> classic -> boost -> boost (safe fallback)
    """
    html     = await page.content()
    soup     = BeautifulSoup(html, "html.parser")
    body     = soup.find("body")
    body_cls = " ".join(body.get("class", [])).lower() if body else ""

    def has_id(i): return bool(soup.find(id=i))

    # Primary: theme name embedded in <body class="...">
    if "theme-snap" in body_cls or has_id("snap-header") or has_id("snap-home"):
        return "snap"
    if "theme-classic" in body_cls:
        return "classic"
    if "theme-boost" in body_cls or has_id("nav-drawer") or has_id("page-wrapper"):
        return "boost"

    # Secondary: structural landmarks unique to each theme
    if soup.select_one("#snap-course-wrapper, .snap-sidebar-menu"):
        return "snap"
    if soup.select_one(".pagelayout-course #region-main"):
        return "boost"

    print("    [warn] Could not confidently detect theme; defaulting to boost.")
    return "boost"


async def get_nav_sections(page: Page, course_url: str) -> list:
    """
    Extract sections from the <select name="jump"> dropdown (standard Moodle
    Topics/Weekly format). Falls back to sidebar anchor links if absent.
    """
    base_url = "{0.scheme}://{0.netloc}".format(urllib.parse.urlparse(course_url))
    html     = await page.content()
    soup     = BeautifulSoup(html, "html.parser")
    sections = []

    select = soup.find("select", {"name": "jump"})
    if select:
        for opt in select.find_all("option"):
            val   = opt.get("value", "").strip()
            label = opt.get_text()
            if not val or not label.strip() or label.strip() == "Jump to...":
                continue
            depth = len(re.match(r"^(- )*", label).group(0)) // 2
            title = re.sub(r"^[-\s]+", "", label).strip()
            url   = urllib.parse.urljoin(base_url, val)
            slug  = slugify(title) or f"section-{len(sections)}"
            sections.append({"title": title, "url": url,
                              "slug": slug, "depth": depth})
        if sections:
            print(f"[+] Found {len(sections)} sections via dropdown.")
            return sections

    print("[!] Dropdown not found – falling back to sidebar links.")
    for a in soup.select("#toc-searchables li a, #courseindex a[href]"):
        href  = a.get("href", "").strip()
        title = a.get_text(strip=True) or a.get("title", "")
        if not href or not title:
            continue
        url  = urllib.parse.urljoin(base_url, href)
        slug = slugify(title) or f"section-{len(sections)}"
        sections.append({"title": title, "url": url, "slug": slug, "depth": 0})

    print(f"[+] Found {len(sections)} sections via fallback.")
    return sections


async def scrape_section(page: Page, session: requests.Session,
                         section: dict, assets_dir: Path,
                         theme_cfg: dict) -> str:
    """Load one section, extract main content, localise assets."""
    url = section["url"]

    for attempt in range(MAX_RETRIES):
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=30000)
            await page.wait_for_timeout(1200)
            break
        except Exception as e:
            if attempt == MAX_RETRIES - 1:
                print(f"    [error] could not load {url}: {e}")
                return "<p><em>Failed to load this section.</em></p>"
            await page.wait_for_timeout(3000)

    html = await page.content()
    soup = BeautifulSoup(html, "html.parser")

    content = None
    for sel in theme_cfg["content_selectors"]:
        el = soup.select_one(sel)
        if el and el.get_text(strip=True):
            content = el
            break

    if not content:
        content = soup.find("main") or soup.find("div", id="page-content")
    if not content:
        return "<p><em>No content found for this section.</em></p>"

    for junk in content.select(theme_cfg["junk_selectors"]):
        junk.decompose()

    omissions = rewrite_assets(content, soup, session, url, assets_dir)

    if omissions:
        print(f"    [omit] {len(omissions)} item(s) could not be fully localised:")
        for msg in omissions:
            print(f"           - {msg}")

    # Collect links to Moodle activity modules (quizzes, assignments, forums).
    # pluginfile links have already been rewritten above; only /mod/ remains.
    activity_links = []
    for a in content.find_all("a", href=True):
        href = a["href"]
        if "/mod/" in href:
            label = a.get_text(strip=True) or href
            activity_links.append(f'<li><a href="{href}">{label}</a></li>')

    extra = ""
    if activity_links:
        extra = (f'\n<hr>\n<details>\n'
                 f'<summary>Course Activities ({len(activity_links)})</summary>\n'
                 f'<p style="font-size:.85em;color:#666">'
                 f'These links require a live Moodle login.</p>\n'
                 f'<ul>{"".join(activity_links)}</ul>\n</details>')

    return str(content) + extra


# ── Test-audio helper ─────────────────────────────────────────────────────────

async def find_section_with_audio(page: Page, sections: list) -> "dict | None":
    """Scan sections in order; return the first one whose HTML contains audio."""
    total = len(sections)
    print(f"[*] Scanning {total} section(s) for audio …")
    for i, section in enumerate(sections, 1):
        print(f"    [{i:>3}/{total}] {section['title'][:60]}", end="\r", flush=True)
        try:
            await page.goto(section["url"], wait_until="domcontentloaded",
                            timeout=20000)
            await page.wait_for_timeout(500)
            html_lower = (await page.content()).lower()
            if any(sig in html_lower for sig in AUDIO_SIGNALS):
                print(f"\n[+] Audio found in section {i}: {section['title']}")
                return section
        except Exception as e:
            print(f"\n    [warn] skipping '{section['title'][:40]}': {e}")
    print("\n[!] No section with audio content found.")
    return None


# Signals that indicate a PDF resource is present on the page.
# Moodle uses f/pdf in file-type icon URLs even when no .pdf appears in hrefs.
PDF_SIGNALS = [
    ".pdf",                # direct pluginfile link or inline reference
    "f/pdf",               # Moodle file-type icon: theme/image.php/.../f/pdf
    "mod/resource",        # Moodle File resource (commonly wraps PDFs/docs)
    "mod/folder",          # Folder module may contain PDFs
]


async def find_section_with_pdf(page: Page, sections: list) -> "dict | None":
    """
    Scan sections in order; return the first one that appears to contain a
    PDF or downloadable file resource.

    Detection uses PDF_SIGNALS — a list of strings found in the raw page HTML
    that reliably indicate a file attachment is present, even when the actual
    .pdf extension does not appear in any href (e.g. when Moodle wraps the
    file behind a mod/resource redirect).
    """
    total = len(sections)
    print(f"[*] Scanning {total} section(s) for PDF/file attachments …")
    for i, section in enumerate(sections, 1):
        print(f"    [{i:>3}/{total}] {section['title'][:60]}", end="\r", flush=True)
        try:
            await page.goto(section["url"], wait_until="domcontentloaded",
                            timeout=20000)
            await page.wait_for_timeout(500)
            html_lower = (await page.content()).lower()
            matched = [s for s in PDF_SIGNALS if s in html_lower]
            if matched:
                print(f"\n[+] File resource found in section {i}: "
                      f"{section['title']}  (signals: {matched})")
                return section
        except Exception as e:
            print(f"\n    [warn] skipping '{section['title'][:40]}': {e}")
    print("\n[!] No section with a PDF/file attachment found.")
    return None


def open_in_browser(path: Path) -> None:
    """Try to open a local file in the default browser."""
    import shutil
    opener = shutil.which("open") or shutil.which("xdg-open") or shutil.which("start")
    if opener:
        subprocess.Popen([opener, str(path)],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        print("    Opened in your default browser.")


# ── Main ──────────────────────────────────────────────────────────────────────

async def main(args: argparse.Namespace) -> None:
    output_dir = Path(args.output)
    assets_dir = output_dir / "assets"
    pages_dir  = output_dir / "pages"
    output_dir.mkdir(exist_ok=True)
    assets_dir.mkdir(exist_ok=True)
    pages_dir.mkdir(exist_ok=True)

    # --theme custom needs --content-selector; catch this before launching browser
    if args.theme == "custom" and not args.content_selector:
        print("[!] --theme custom requires --content-selector.")
        sys.exit(1)

    cookies = load_cookies(args)
    session = make_requests_session(cookies)

    cookie_name = args.cookie_name
    mc = next((c for c in cookies if c["name"] == cookie_name), None)
    if mc:
        print(f"[*] Using {cookie_name} = {mc['value'][:8]}… "
              f"({len(cookies)} cookie(s) total)")

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        context = await browser.new_context(
            viewport   = {"width": 1280, "height": 900},
            user_agent = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"),
        )
        await context.add_cookies(cookies)
        page = await context.new_page()

        if not await verify_session(page, args.url):
            await browser.close()
            sys.exit(1)

        # Resolve theme: auto-detect when the user did not specify one
        if args.theme is None:
            resolved_theme = await detect_theme(page)
            print(f"[*] Auto-detected theme: {resolved_theme}")
        else:
            resolved_theme = args.theme
            print(f"[*] Using specified theme: {resolved_theme}")

        theme_cfg = dict(THEMES[resolved_theme])
        if resolved_theme == "custom":
            theme_cfg["content_selectors"] = [args.content_selector]
        print(f"[*] Primary selector: {theme_cfg['content_selectors'][0]}")

        sections = await get_nav_sections(page, args.url)
        if not sections:
            print("[!] No sections found. Aborting.")
            await browser.close()
            sys.exit(1)

        dedup_slugs(sections)
        (output_dir / "manifest.json").write_text(
            json.dumps(sections, indent=2), encoding="utf-8"
        )
        print(f"[*] Manifest saved ({len(sections)} sections).")

        # ── Test-audio mode ───────────────────────────────────────────────────
        if args.test_audio:
            keyword = args.test_audio_keyword.lower()
            pool = [s for s in sections if keyword in s["title"].lower()]
            if not pool:
                print(f"[!] No sections matching keyword '{keyword}' found.")
                print(f"    Try --test-audio-keyword with a different word.")
                await browser.close()
                sys.exit(1)
            print(f"[*] {len(pool)} section(s) match keyword '{keyword}' – scanning for audio …")
            target = await find_section_with_audio(page, pool)
            if not target:
                await browser.close()
                sys.exit(1)
            print(f"[*] Test mode – scraping: {target['title']}")
            body = await scrape_section(page, session, target, assets_dir, theme_cfg)
            save_page(target["slug"], target["title"], body, [target], pages_dir)
            out_file = pages_dir / f"{target['slug']}.html"
            await browser.close()
            print(f"\n[+] Test page saved: {out_file}")
            print(f"    Assets:            {assets_dir}/")
            open_in_browser(out_file)
            return

        # ── Test-pdf mode ─────────────────────────────────────────────────────
        if args.test_pdf:
            if args.test_pdf_url:
                # Jump straight to the specified URL – no scan needed
                target_url = args.test_pdf_url.strip()
                # Derive a title from the page itself after loading
                await page.goto(target_url, wait_until="domcontentloaded",
                                timeout=30000)
                title = (await page.title()).split("|")[0].strip() or "test-pdf"
                target = {
                    "url":   target_url,
                    "title": title,
                    "slug":  slugify(title) or "test-pdf",
                    "depth": 0,
                }
                print(f"[*] Test-PDF mode – using specified URL: {target_url}")
                print(f"    Title: {target['title']}")
            else:
                target = await find_section_with_pdf(page, sections)
                if not target:
                    await browser.close()
                    sys.exit(1)
            print(f"[*] Test-PDF mode – scraping: {target['title']}")
            body = await scrape_section(page, session, target, assets_dir, theme_cfg)
            save_page(target["slug"], target["title"], body, [target], pages_dir)
            out_file = pages_dir / f"{target['slug']}.html"
            await browser.close()
            print(f"\n[+] Test page saved: {out_file}")
            print(f"    Assets:            {assets_dir}/")
            # List any PDFs that were successfully downloaded
            pdfs = list(assets_dir.glob("*.pdf"))
            if pdfs:
                print(f"    PDFs downloaded ({len(pdfs)}):")
                for pdf in pdfs:
                    print(f"      {pdf.name}  ({pdf.stat().st_size // 1024} KB)")
            else:
                print("    [!] No PDFs were downloaded – check omissions above.")
            open_in_browser(out_file)
            return

        # ── Normal mode ───────────────────────────────────────────────────────
        subset = sections[args.start:]
        if args.limit:
            subset = subset[: args.limit]

        total = len(subset)
        print(f"[*] Scraping {total} section(s) "
              f"(start={args.start}, delay={args.delay}s) …\n")

        for idx, section in enumerate(subset, 1):
            print(f"  [{idx:>3}/{total}]  {section['title'][:70]}")
            body = await scrape_section(page, session, section,
                                        assets_dir, theme_cfg)
            save_page(section["slug"], section["title"], body,
                      sections, pages_dir)
            time.sleep(args.delay)

        await browser.close()

    save_index(sections, output_dir, args.url)

    n_pages  = len(list(pages_dir.glob("*.html")))
    n_assets = len(list(assets_dir.iterdir()))
    print(f"\n  Done!  {n_pages} pages, {n_assets} assets")
    print(f"  Open:  {output_dir}/index.html")


# ── CLI ───────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    p = argparse.ArgumentParser(
        description="Moodle course offline scraper – cookie-authenticated",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
How to get your session cookie
-------------------------------
1. Log into your Moodle site in your browser.
2. Open DevTools (F12):
     Chrome/Edge : Application tab -> Cookies -> your site URL
     Firefox     : Storage tab     -> Cookies -> your site URL
3. Find the row where Name = MoodleSession (or your site's session cookie name).
4. Copy the Value.

Alternatively, install "EditThisCookie" or "Cookie-Editor" browser extension,
export all cookies for the site as JSON, and pass with --cookie-file.

Examples
---------
  # Basic usage:
  python moodle_scraper.py \\
      --url "https://moodle.example.com/course/view.php?id=42" \\
      --session-cookie "abc123..."

  # Boost theme site, cookies from a JSON export:
  python moodle_scraper.py \\
      --url "https://learn.example.org/course/view.php?id=7" \\
      --cookie-file cookies.json --theme boost

  # Check audio renders correctly before a full run:
  python moodle_scraper.py --url "..." --session-cookie "..." --test-audio

  # Check PDF attachment handling before a full run:
  python moodle_scraper.py --url "..." --session-cookie "..." --test-pdf

  # Go directly to a known PDF page (skips the scan):
  python moodle_scraper.py --url "..." --session-cookie "..." \\
      --test-pdf --test-pdf-url "https://rfa.mrooms.net/course/section.php?id=33465"

  # --test-audio with a custom search keyword (default is 'poem'):
  python moodle_scraper.py --url "..." --session-cookie "..." \\
      --test-audio --test-audio-keyword lecture

  # Custom content selector for an unusual theme:
  python moodle_scraper.py --url "..." --session-cookie "..." \\
      --theme custom --content-selector "#course-content .main-section"

  # Resume a run interrupted at section 80:
  python moodle_scraper.py --url "..." --session-cookie "..." --start 80

  # Test-scrape the first 5 sections only:
  python moodle_scraper.py --url "..." --session-cookie "..." --limit 5
""",
    )

    # Required: course URL
    p.add_argument(
        "--url", required=True, metavar="URL",
        help='Full URL of the course page, e.g. '
             '"https://moodle.example.com/course/view.php?id=42"',
    )

    # Auth (one required)
    auth = p.add_mutually_exclusive_group(required=True)
    auth.add_argument(
        "--session-cookie", metavar="VALUE",
        help="Raw value of the Moodle session cookie",
    )
    auth.add_argument(
        "--cookie-file", metavar="FILE",
        help=("Plain-text file containing the raw cookie value, or a JSON "
              "cookie export from EditThisCookie / Cookie-Editor"),
    )

    # Theme
    p.add_argument(
        "--theme", default=None,
        choices=["snap", "boost", "classic", "custom"],
        help=("Moodle theme preset controlling which CSS selectors are used "
              "to find the main content area. "
              "Auto-detected if omitted. snap=Snap theme, boost=Boost/Moove/etc, "
              "classic=Classic theme, custom=supply your own via "
              "--content-selector. (default: snap)"),
    )
    p.add_argument(
        "--content-selector", metavar="CSS",
        help="CSS selector for the main content area. Only used with --theme custom.",
    )

    # Optional tweaks
    p.add_argument(
        "--cookie-name", default=DEFAULT_COOKIE_NAME, metavar="NAME",
        help=f"Session cookie name (default: {DEFAULT_COOKIE_NAME})",
    )
    p.add_argument(
        "--test-audio", action="store_true",
        help=("Find the first section containing audio, scrape only that "
              "page, and open it in your browser to check rendering."),
    )
    p.add_argument(
        "--test-audio-keyword", default="poem", metavar="WORD",
        help=("When using --test-audio, only scan sections whose title "
              "contains this word. (default: poem)"),
    )
    p.add_argument(
        "--test-pdf", action="store_true",
        help=("Find the first section containing a PDF attachment, scrape only "
              "that page, and open it in your browser to check PDF rendering."),
    )
    p.add_argument(
        "--test-pdf-url", metavar="URL",
        help=("Skip the PDF scan and go directly to this section URL. "
              "Use with --test-pdf to target a specific page, e.g. "
              "https://rfa.mrooms.net/course/section.php?id=33465"),
    )
    p.add_argument(
        "--start", type=int, default=0, metavar="N",
        help="Skip the first N sections (default: 0)",
    )
    p.add_argument(
        "--limit", type=int, default=None, metavar="N",
        help="Stop after N sections (default: all)",
    )
    p.add_argument(
        "--delay", type=float, default=1.5, metavar="SECS",
        help="Seconds between page requests (default: 1.5)",
    )
    p.add_argument(
        "--output", default="moodle_offline", metavar="DIR",
        help="Output directory (default: moodle_offline)",
    )

    asyncio.run(main(p.parse_args()))
