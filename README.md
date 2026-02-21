# Moodle Course Offline Scraper

Downloads every section of a Moodle course into a fully self-contained offline
website — text, images, and audio — that you can read without internet access.

Works with any Moodle site using the **Topics** or **Weekly** course format.
Built-in presets cover the three most common themes; a custom mode lets you
supply your own CSS selector for unusual setups.

---

## Features

- Authenticates via a browser session cookie (no password stored)
- Auto-detects the Moodle theme; override with `--theme` if needed
- Discovers all sections automatically from Moodle's built-in navigation dropdown
- Downloads and localises all images, audio, video, and **PDF/file attachments** to `assets/`
- Follows redirects for Moodle "File" (`mod/resource`) and "Folder" (`mod/folder`) resources
- Converts Moodle's broken offline audio embeds to clean HTML5 `<audio>` players
- Embeds an **inline PDF viewer** for downloaded PDF attachments
- Generates a linked index page and per-page prev/next navigation
- Saves a `manifest.json` of all sections for scripting/inspection
- Resume support (`--start N`) if a run is interrupted
- `--test-audio` and `--test-pdf` modes to verify rendering on a single page before a full run

---

## Requirements

```bash
pip install playwright beautifulsoup4 requests
playwright install chromium
```

Python 3.10+ required.

---

## Getting your session cookie

The scraper authenticates as you by borrowing your browser's existing login session.
**Your password is never needed or stored.**

1. Log into your Moodle site normally in Chrome or Firefox.
2. Open DevTools with **F12**.
3. Navigate to:
   - **Chrome / Edge**: Application tab → Cookies → your site URL
   - **Firefox**: Storage tab → Cookies → your site URL
4. Find the row where **Name** = `MoodleSession`.
5. Copy the **Value** (a random-looking ~26-character string).

> **Tip:** The session cookie expires when you log out or after a period of
> inactivity. If the scraper reports "redirected to login page", just grab a
> fresh cookie value and try again.

### Alternative: export all cookies as JSON

Install the free **Cookie-Editor** or **EditThisCookie** browser extension.
While on the Moodle site, click the extension icon and export cookies as JSON.
Pass the file with `--cookie-file cookies.json` — the scraper handles both
export formats automatically.

---

## Usage

### Minimal

```bash
python moodle_scraper.py \
    --url "https://moodle.example.com/course/view.php?id=42" \
    --session-cookie "your_session_value_here"
```

### With a cookie file

```bash
python moodle_scraper.py \
    --url "https://moodle.example.com/course/view.php?id=42" \
    --cookie-file cookies.json
```

### Choosing a theme

The theme is **auto-detected** by default — you don't need to specify it.
If detection is wrong (or you want to be explicit), pass `--theme`:

```bash
# Auto-detection (default — no flag needed)
python moodle_scraper.py --url "..." --session-cookie "..."

# Force a specific theme
python moodle_scraper.py --url "..." --session-cookie "..." --theme snap
python moodle_scraper.py --url "..." --session-cookie "..." --theme boost
python moodle_scraper.py --url "..." --session-cookie "..." --theme classic

# Custom selector for an unusual theme
python moodle_scraper.py --url "..." --session-cookie "..." \
    --theme custom --content-selector "#course-content .main-section"
```

### Test audio rendering before a full run

```bash
# Scans sections whose title contains "poem" (default keyword),
# scrapes the first one with audio, and opens it in your browser:
python moodle_scraper.py --url "..." --session-cookie "..." --test-audio

# Use a different keyword to find a suitable test section:
python moodle_scraper.py --url "..." --session-cookie "..." \
    --test-audio --test-audio-keyword lecture
```

### Test PDF attachment rendering

```bash
# Scans sections for a PDF or file resource and scrapes the first one:
python moodle_scraper.py --url "..." --session-cookie "..." --test-pdf

# Go directly to a known section URL that has a PDF (skips the scan):
python moodle_scraper.py --url "..." --session-cookie "..." \
    --test-pdf --test-pdf-url "https://moodle.example.com/mod/resource/view.php?id=123"
```

### Resuming an interrupted run

```bash
# If the run stopped at section 47, resume from there:
python moodle_scraper.py --url "..." --session-cookie "..." --start 47
```

### Scraping only a few sections (quick test)

```bash
python moodle_scraper.py --url "..." --session-cookie "..." --limit 5
```

---

## All options

| Flag | Default | Description |
|------|---------|-------------|
| `--url URL` | *(required)* | Full URL of the course page |
| `--session-cookie VALUE` | *(required*)* | Raw value of the `MoodleSession` cookie |
| `--cookie-file FILE` | *(required*)* | Plain-text or JSON cookie file (alternative to `--session-cookie`) |
| `--theme` | auto | Theme preset: `snap`, `boost`, `classic`, `custom`. Omit to auto-detect. |
| `--content-selector CSS` | — | CSS selector for content area; only used with `--theme custom` |
| `--cookie-name NAME` | `MoodleSession` | Session cookie name if your site uses a non-standard name |
| `--test-audio` | off | Find first audio section, scrape it, open in browser |
| `--test-audio-keyword WORD` | `poem` | Title keyword to filter sections when using `--test-audio` |
| `--test-pdf` | off | Find first PDF/file section, scrape it, open in browser |
| `--test-pdf-url URL` | — | Skip scan and go directly to this URL (use with `--test-pdf`) |
| `--start N` | `0` | Skip first N sections (resume support) |
| `--limit N` | all | Stop after N sections |
| `--delay SECS` | `1.5` | Seconds between page requests |
| `--output DIR` | `moodle_offline` | Output directory |

*One of `--session-cookie` or `--cookie-file` is required.

---

## Output structure

```
moodle_offline/
├── index.html          ← Start here — full linked table of contents
├── manifest.json       ← All sections with titles, URLs, slugs, depths
├── pages/
│   ├── welcome.html
│   ├── syllabus.html
│   └── ...             (one file per section, with prev/next navigation)
└── assets/
    ├── a1b2c3d4e5f6.jpg
    ├── 9f8e7d6c5b4a.mp3
    ├── 2d4ed5cb42ab.pdf
    └── ...             (images, audio, and documents named by URL hash)
```

Open `moodle_offline/index.html` in any browser. No web server needed.

---

## How files and PDFs are handled

The scraper identifies and localises common file attachments in the content
area. It handles three specific cases:

1. **Direct `pluginfile.php` links** — standard Moodle file delivery.
2. **`mod/resource` and `mod/folder` wrappers** — the script follows all
   server-side redirects to find and download the ultimate file.
3. **Same-origin file extensions** — any local link ending in `.pdf`, `.docx`,
   `.mp4`, etc.

**Inline PDF Preview:** When a PDF is downloaded, the scraper automatically
inserts a standard HTML `<object>` viewer above the link. This allows you to
read the document directly in the offline page, with a fallback link to
download/open the file in your system's PDF viewer.

---

## Theme presets

Moodle themes use different HTML structure for the course content area, so the
scraper needs the right CSS selectors for each one. When `--theme` is omitted
the script **auto-detects** the theme from the loaded page before scraping
begins, using two passes:

1. **`<body>` class** — Moodle reliably injects `theme-snap`, `theme-boost`,
   or `theme-classic` into the body element's class list.
2. **Structural landmarks** — if the body class is missing or ambiguous, it
   checks for elements unique to each theme (`#snap-header`, `#nav-drawer`,
   etc.).

If neither pass produces a confident match it defaults to `boost` with a
warning, since Boost is the Moodle default and its selectors are the most
broadly applicable. You can always override with an explicit `--theme` flag.

| Theme | When to use |
|-------|-------------|
| *(omit)* | Auto-detect (recommended) |
| `snap` | Force Snap theme selectors |
| `boost` | Force Boost / Moove / Fordson selectors |
| `classic` | Force Classic theme selectors |
| `custom` | Supply your own selector with `--content-selector` |

**Finding the right selector for `--theme custom`:** Open the course in your
browser, right-click the main content text, choose Inspect, and look for a
`div` or `section` element that wraps all the content but none of the
navigation. Copy its CSS selector and pass it with `--content-selector`.

---

## How audio is handled

Moodle wraps audio files in JavaScript-driven plugin markup that only works
when the Moodle JS stack is running — it breaks completely offline. The
scraper detects and replaces three variants:

1. **`div.mediaplugin` / `span.mediaplugin` wrappers** — the standard Moodle
   media filter output
2. **`<video>` tags pointing at audio files** — used by the Snap theme
3. **Bare `<object>` / `<embed>` tags** — older Moodle versions

Each is replaced with a plain `<audio controls>` element with the audio file
downloaded locally and a correct `type=` MIME attribute.

---

## Tips

- **Rate limiting:** The default 1.5-second delay between pages is polite for
  most servers. Increase with `--delay 3` if you see errors or timeouts.
- **Large courses:** Use `--limit 10` for a trial run first to check everything
  looks right before committing to a full scrape.
- **Resuming:** If a run is interrupted, check `manifest.json` to see which
  section number you reached, then use `--start N` to continue from there.
  Already-downloaded assets are automatically skipped.
- **Cookie expiry:** Moodle sessions typically last hours to days. If you get
  a "redirected to login" error mid-run, log in again, grab a fresh cookie,
  and resume with `--start N`.
- **Activity links:** Links to Moodle quizzes, assignments, and forums are
  preserved in a collapsible "Activities / Resources" section at the bottom of
  each page. These still require a live login to use.
