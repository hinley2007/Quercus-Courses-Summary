#!/usr/bin/env python3
"""Read-only daily digest of a student's Quercus (Canvas LMS) courses, version 2.

The daily task runs three steps in order; each one prints what to do next.

  fetch    Read Quercus, compare it with the last run, download and extract the
           documents that matter, and write WORKDIR/digest.json for the assistant.
  plan     Check the dated events the assistant wrote to WORKDIR/events.json
           against their sources and decide which calendar entries to add or
           change (WORKDIR/ops.json).
  finish   Record what the calendar tools did and write the two files to publish
           (WORKDIR/site/today.json and WORKDIR/site/state.json) plus final.md.

What fetch collects
  * announcements since the last run (full text) and the previous 21 days
  * every module item, compared with the item list saved by the last run, so a
    newly posted file, a replaced file (Canvas gives the replacement a new file
    id on the same module item), a re-added old file and a newly released week
    are all reported as new
  * the text of syllabus-like documents (PDF, Word, PowerPoint, pages) the first
    time they are seen and whenever they change, and a short read of new files
  * due work, missing submissions, grades, unread inbox, access-token expiry

Memory between runs
  Sessions are thrown away after each run, so the state (item ids per course,
  documents already read, calendar entries already made) is a small JSON file
  kept beside the daily page. The assistant reads it with a tool before fetch;
  this script then finds that tool result in the session transcript, so the
  bytes are never retyped by the assistant.

Safety
  * Every HTTP request is a GET. Redirects are followed only for file downloads,
    one hop at a time, and only to known Canvas file-storage hosts.
  * In the cloud session an HTTPS proxy adds "Authorization: Bearer <token>" to
    requests for the Quercus host only. If QUERCUS_TOKEN is set this script sends
    that header itself, again only to the Quercus host. The token and the
    short-lived download links are never printed or written to any file.
  * Files are fetched through Canvas's "public_url" call, which (unlike opening
    the file in a browser) does not mark a module item as viewed.

Exit codes: 0 ok, 2 token missing/invalid/expired, 3 Quercus unreachable,
4 bad input from the assistant, 10 plan needs a calendar listing first.
"""
import argparse
import concurrent.futures as cf
import glob
import hashlib
import html as htmllib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from zoneinfo import ZoneInfo

VERSION = "2.0"
UA = "quercus-digest/" + VERSION
UTC = timezone.utc
MARK = "quercusdigest"                 # tag written into every calendar entry this app makes
STATE_KEY = "quercusdigest_state"      # first key of state.json
TODAY_KEY = "quercusdigest_today"      # first key of today.json
FILE_HOST_RE = r"^(cdn\.)?inst-fs-[a-z0-9-]+\.inscloudgate\.net$"
RETRY_SLEEP = float(os.environ.get("QUERCUS_DIGEST_RETRY_SLEEP", "3"))
KEY_WORDS = re.compile(r"exam|midterm|test|quiz|deadline|due|extension|cancel|resched|room|location",
                       re.I)
# Documents that usually hold dates: syllabus, outline, schedules, exam logistics.
KEY_DOC_RE = re.compile(
    r"syllab|course\s*(outline|info|information|schedule|calendar|overview|plan)|\boutline\b|"
    r"(important|key)\s*dates|\bschedule\b|\bcalendar\b|\bdeadlines?\b|"
    r"(exam|midterm|test|quiz|assessment)\s*(info|information|details|logistics|schedule|dates)", re.I)
KEY_DOC_SKIP_RE = re.compile(
    r"solution|\bsoln?s?\b|answer|\bpast\b|sample|practice|previous|recording|video|\bslides?\b|"
    r"lecture\s*#?\d|\bnotes\b", re.I)
KINDS = {"exam": "Exam", "test": "Test", "quiz": "Quiz", "deadline": "Due", "lab": "Lab",
         "presentation": "Presentation", "other": "Event"}
MONTHS = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6, "jul": 7, "aug": 8,
          "sep": 9, "sept": 9, "oct": 10, "nov": 11, "dec": 12}
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
_MON = (r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
        r"sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)")
GONE_TEXT = "could not be found or has been deleted"


class Fatal(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # urllib then raises HTTPError with the 3xx status


_OPENER = urllib.request.build_opener(_NoRedirect)  # keeps env proxy + CA settings


class Quercus:
    """Minimal read-only Canvas API client: GET, retries, Link-header pagination."""

    def __init__(self, base_url, token=None, page_cap=10, file_host_re=FILE_HOST_RE):
        self.base = base_url.rstrip("/")
        self.host = urllib.parse.urlsplit(self.base).netloc
        self.token = token
        self.page_cap = page_cap
        self.file_host = re.compile(file_host_re)
        self.requests = 0
        self.downloads = 0
        self._lock = threading.Lock()

    def url(self, path, params=None):
        query = urllib.parse.urlencode(params or [], doseq=True)
        return f"{self.base}/api/v1/{path.lstrip('/')}" + (f"?{query}" if query else "")

    def _count(self):
        with self._lock:
            self.requests += 1

    def _get(self, url):
        if urllib.parse.urlsplit(url).netloc != self.host:
            raise ValueError("refusing to request a different host")
        headers = {"Accept": "application/json", "User-Agent": UA}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        status, body, hdrs = 0, b"", {}
        for attempt in range(3):
            self._count()
            try:
                req = urllib.request.Request(url, headers=headers, method="GET")
                with _OPENER.open(req, timeout=30) as resp:
                    status, body, hdrs = resp.status, resp.read(), resp.headers
            except urllib.error.HTTPError as e:
                status, body, hdrs = e.code, e.read() or b"", e.headers or {}
            except (urllib.error.URLError, OSError) as e:
                status, body, hdrs = 0, type(e).__name__.encode(), {}
            throttled = status == 403 and b"Rate Limit Exceeded" in body
            if (status in (0, 429, 500, 502, 503, 504) or throttled) and attempt < 2:
                time.sleep(RETRY_SLEEP * (attempt + 1))
                continue
            break
        try:
            data = json.loads(body) if body else None
        except ValueError:
            data = None
        return status, data, hdrs

    def get(self, path, params=None):
        status, data, _ = self._get(self.url(path, params))
        return status, data

    def get_all(self, path, params=None, cap=None):
        """Follow Link rel="next". Returns (status, items, truncated)."""
        url, items, pages = self.url(path, params), [], 0
        while url:
            try:
                status, data, hdrs = self._get(url)
            except ValueError:  # a "next" link pointing at another host: stop here
                return (200, items, True) if pages else (0, [], False)
            if status != 200:
                return (status, items, True) if pages else (status, [], False)
            if isinstance(data, list):
                items.extend(data)
            pages += 1
            m = re.search(r'<([^>]+)>;\s*rel="next"', (hdrs.get("Link") or "") if hdrs else "")
            url = m.group(1) if m else None
            if url and pages >= (cap or self.page_cap):
                return 200, items, True
        return 200, items, False

    def download(self, file_id, dest, max_bytes):
        """Save one course file to dest. Returns (True, bytes) or (False, short reason).

        Canvas hands out a short-lived link on its file-storage host, which redirects
        to its CDN. Each hop must be a known storage host; no credentials are sent
        and the link is never logged.
        """
        status, data = self.get(f"files/{file_id}/public_url")
        link = data.get("public_url") if isinstance(data, dict) else None
        if status != 200 or not link:
            return False, f"no download link (HTTP {status})"
        for _ in range(4):
            parts = urllib.parse.urlsplit(link)
            host = parts.hostname or ""
            local = host in ("127.0.0.1", "localhost")
            if not self.file_host.match(host) or (parts.scheme != "https" and not local):
                return False, f"download host not allowed ({host or 'none'})"
            self._count()
            try:
                req = urllib.request.Request(link, headers={"User-Agent": UA}, method="GET")
                with _OPENER.open(req, timeout=90) as resp, open(dest, "wb") as fh:
                    size = 0
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        size += len(chunk)
                        if size > max_bytes:
                            break
                        fh.write(chunk)
                if size > max_bytes:
                    os.remove(dest)
                    return False, "larger than the size limit"
                with self._lock:
                    self.downloads += 1
                return True, size
            except urllib.error.HTTPError as e:
                target = e.headers.get("Location") if e.headers else None
                if e.code in (301, 302, 303, 307, 308) and target:
                    link = urllib.parse.urljoin(link, target)
                    continue
                return False, f"download failed (HTTP {e.code})"
            except (urllib.error.URLError, OSError) as e:
                return False, f"download failed ({type(e).__name__})"
        return False, "download failed (too many redirects)"


# ---------------------------------------------------------------- text and time
class _Text(HTMLParser):
    BLOCK = {"p", "div", "br", "ul", "ol", "tr", "table", "h1", "h2", "h3", "h4",
             "h5", "h6", "blockquote", "pre", "hr", "section", "article"}

    def __init__(self, base):
        super().__init__(convert_charrefs=True)
        self.base, self.parts, self.skip, self.links = base, [], 0, []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.skip += 1
        elif tag == "li":
            self.parts.append("\n- ")
        elif tag in ("td", "th"):
            self.parts.append(" | ")
        elif tag in self.BLOCK:
            self.parts.append("\n")
        if tag == "a":
            self.links.append((dict(attrs).get("href") or "", len(self.parts)))

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.skip = max(0, self.skip - 1)
        elif tag == "a" and self.links:
            href, start = self.links.pop()
            href = clean_url(href, self.base)
            text = "".join(self.parts[start:]).strip()
            if href and not href.startswith(("#", "javascript:", "mailto:")) and href not in text:
                self.parts.append(f" ({href})")
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def clean_url(url, base):
    """Absolute URL without Canvas file 'verifier' secrets."""
    if not url:
        return url
    if url.startswith("/"):
        url = base + url
    parts = urllib.parse.urlsplit(url)
    if parts.query:
        query = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
                 if k not in ("verifier", "wrap", "token", "sf_verifier")]
        url = urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query)))
    return url


def html_to_text(markup, limit, base):
    """Readable plain text from Canvas HTML. Returns (text, truncated)."""
    if not markup:
        return "", False
    parser = _Text(base)
    parser.feed(markup)
    parser.close()
    text = "".join(parser.parts)
    text = re.sub(r"[ \t\r\f\v\u00a0]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if len(text) > limit:
        return text[:limit].rstrip() + " ...", True
    return text, False


def ts(value):
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).astimezone(UTC)


def iso(dt):
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def clock12(hhmm):
    h, m = int(hhmm[:2]), hhmm[3:5]
    return f"{h % 12 or 12}:{m} {'AM' if h < 12 else 'PM'}"


def day_label(d):
    return f"{d:%a %b} {d.day}"


class Clock:
    def __init__(self, tz, ahead_days, since, now=None):
        self.tzname = tz
        self.tz = ZoneInfo(tz)
        self.now = now or datetime.now(UTC)
        self.since = since
        self.ahead = self.now + timedelta(days=ahead_days)
        self.recent = self.now - timedelta(days=21)
        local_now = self.now.astimezone(self.tz)
        self.today = local_now.date()
        start_today = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        self.yesterday = (start_today - timedelta(days=1)).astimezone(UTC)

    def local(self, value):
        dt = ts(value) if isinstance(value, str) else value
        if not dt:
            return None
        d = dt.astimezone(self.tz)
        return f"{day_label(d)}, {d.hour % 12 or 12}:{d:%M} {'AM' if d.hour < 12 else 'PM'}"

    def is_new(self, value):
        dt = ts(value)
        return bool(dt and self.since <= dt <= self.now + timedelta(minutes=5))


# ---------------------------------------------------------------- small helpers
_B36 = "0123456789abcdefghijklmnopqrstuvwxyz"


def _b36(n):
    out = ""
    while True:
        n, r = divmod(n, 36)
        out = _B36[r] + out
        if not n:
            return out


def enc_ids(ids):
    """Sorted ids as base-36 gaps: compact, and still plain text."""
    out, prev = [], 0
    for i in sorted({int(x) for x in ids if x}):
        out.append(_b36(i - prev))
        prev = i
    return ".".join(out)


def dec_ids(text):
    ids, prev = set(), 0
    for part in (text or "").split("."):
        if part:
            try:
                prev += int(part, 36)
            except ValueError:
                return set()
            ids.add(prev)
    return ids


def write_json(path, obj, compact=False):
    with open(path, "w", encoding="utf-8") as fh:
        if compact:
            fh.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")
        else:
            fh.write(json.dumps(obj, ensure_ascii=False, indent=1) + "\n")


def read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def safe_name(text):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text).strip("_")[:80] or "doc"


def short_code(code):
    """'AER210H1 F LEC0101' -> 'AER210'; anything else is returned trimmed."""
    m = re.match(r"\s*([A-Z]{3}\d{3})", code or "")
    return m.group(1) if m else (code or "").strip()[:24]


# ---------------------------------------------------------------- session transcript
def transcript_path(explicit=None):
    if explicit:
        return explicit
    files = glob.glob(os.path.expanduser("~/.claude/projects/*/*.jsonl"))
    return max(files, key=os.path.getmtime) if files else None


def tool_calls(path):
    """Every finished tool call of this session, oldest first.

    Tool results (the saved state, calendar answers) are read from here so the
    assistant never has to retype them.
    """
    uses, out = {}, []
    if not path or not os.path.exists(path):
        return out
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if "tool_use" not in line and "tool_result" not in line:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            content = (event.get("message") or {}).get("content") if isinstance(event, dict) else None
            if not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use":
                    uses[block.get("id")] = (block.get("name") or "", block.get("input") or {})
                elif block.get("type") == "tool_result":
                    name, args = uses.get(block.get("tool_use_id"), ("", {}))
                    body = block.get("content")
                    if not isinstance(body, str):
                        body = "\n".join(x.get("text", "") for x in (body or []) if isinstance(x, dict))
                    out.append({"name": name, "input": args if isinstance(args, dict) else {},
                                "text": body, "error": bool(block.get("is_error")),
                                "ts": event.get("timestamp")})
    return out


def _json_at(text, marker):
    i = text.find(marker)
    if i < 0:
        return None
    try:
        return json.JSONDecoder().raw_decode(text[i:])[0]
    except ValueError:
        return None


def load_state(opts):
    """The state saved by the last run: from --state-file, else from the transcript."""
    if opts.state_file:
        if opts.state_file == "none":
            return None, "not used"
        state = read_json(opts.state_file)
        ok = isinstance(state, dict) and state.get(STATE_KEY) == 2
        return (state, "read from file") if ok else (None, "state file missing or unreadable")
    for call in reversed(tool_calls(transcript_path(opts.transcript))):
        if call["name"].endswith("read_file") and not call["error"] and STATE_KEY in call["text"]:
            state = _json_at(call["text"], '{"' + STATE_KEY + '"')
            if isinstance(state, dict) and state.get(STATE_KEY) == 2:
                return state, "loaded"
    return None, "none found"


# ---------------------------------------------------------------- reading documents
def _tidy(text):
    text = text.replace("\r", "").replace("\x00", "")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r" {4,}", "   ", text)          # keep table columns apart, drop the padding
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def extract_pdf(path, max_pages=80):
    """Text of a PDF via pdftotext, else pypdf. Returns (text, pages or None)."""
    text, pages = "", None
    exe = shutil.which("pdftotext")
    if exe:
        try:
            run = subprocess.run([exe, "-layout", "-q", "-l", str(max_pages), path, "-"],
                                 capture_output=True, timeout=120)
            if run.returncode == 0:
                text = run.stdout.decode("utf-8", "replace")
                pages = text.count("\f") or None
        except (subprocess.TimeoutExpired, OSError):
            text = ""
    if not text.strip():
        try:
            import pypdf  # optional
            reader = pypdf.PdfReader(path)
            pages = len(reader.pages)
            parts = [(page.extract_text() or "") for page in reader.pages[:max_pages]]
            text = "\n\n".join(parts)
        except Exception:  # a broken or encrypted PDF must not stop the run
            return "", pages
    return text.replace("\f", "\n\n"), pages


def _zip_member(archive, name, cap=30_000_000):
    info = archive.getinfo(name)
    if info.file_size > cap:
        raise ValueError("document part too large")
    return archive.read(info).decode("utf-8", "replace")


def extract_docx(path):
    with zipfile.ZipFile(path) as archive:
        xml = _zip_member(archive, "word/document.xml")
    xml = re.sub(r"</w:p>|<w:br[^>]*/>", "\n", xml)
    xml = re.sub(r"<w:tab[^>]*/>|</w:tc>", "\t", xml)
    return htmllib.unescape(re.sub(r"<[^>]+>", "", xml))


def extract_pptx(path, max_slides=120):
    out = []
    with zipfile.ZipFile(path) as archive:
        slides = sorted((int(m.group(1)), n) for n in archive.namelist()
                        for m in [re.match(r"ppt/slides/slide(\d+)\.xml$", n)] if m)
        for number, name in slides[:max_slides]:
            xml = re.sub(r"</a:p>", "\n", _zip_member(archive, name))
            text = htmllib.unescape(re.sub(r"<[^>]+>", "", xml)).strip()
            if text:
                out.append(f"--- slide {number} ---\n{text}")
    return "\n\n".join(out)


READABLE = {".pdf": "pdf", ".docx": "docx", ".pptx": "pptx", ".txt": "text", ".md": "text",
            ".csv": "text", ".html": "html", ".htm": "html"}


def file_kind(meta):
    name = (meta.get("display_name") or meta.get("filename") or "").lower()
    ctype = (meta.get("content-type") or "").lower()
    ext = os.path.splitext(name)[1]
    if ext in READABLE:
        return READABLE[ext], ext
    if "pdf" in ctype:
        return "pdf", ".pdf"
    if "wordprocessingml" in ctype:
        return "docx", ".docx"
    if "presentationml" in ctype:
        return "pptx", ".pptx"
    if ctype.startswith("text/html"):
        return "html", ".html"
    if ctype.startswith("text/"):
        return "text", ".txt"
    return None, ext


def extract_file(path, kind, base):
    """(text, pages) for one downloaded file."""
    if kind == "pdf":
        return extract_pdf(path)
    if kind == "docx":
        return extract_docx(path), None
    if kind == "pptx":
        return extract_pptx(path), None
    with open(path, "rb") as fh:
        raw = fh.read(4_000_000).decode("utf-8", "replace")
    return (html_to_text(raw, 10 ** 9, base)[0] if kind == "html" else raw), None


class Budget:
    """Shared per-run limits on downloads and on text handed to the assistant."""

    def __init__(self, files, total_bytes, chars):
        self.files, self.bytes, self.chars = files, total_bytes, chars
        self.lock = threading.Lock()

    def take_file(self, size):
        with self.lock:
            if self.files <= 0 or size > self.bytes:
                return False
            self.files -= 1
            self.bytes -= size
            return True

    def take_chars(self, wanted):
        with self.lock:
            given = max(0, min(wanted, self.chars))
            self.chars -= given
            return given


def write_doc(dirs, source_id, header, text):
    path = os.path.join(dirs["docs"], safe_name(source_id) + ".txt")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(header + "\n\n" + text + "\n")
    return path


def read_document(api, course, file_id, meta, source_id, title, why, kind_label, cap, url,
                  opts, budget, dirs):
    """Download one course file and extract its text. Always returns a record."""
    rec = {"source_id": source_id, "course": course["code"], "title": title, "kind": kind_label,
           "why": why, "file_name": meta.get("display_name"),
           "size_kb": round((meta.get("size") or 0) / 1024), "url": url}
    kind, ext = file_kind(meta)
    size = meta.get("size") or 0
    limit = int(opts.max_file_mb * 1_000_000)
    if meta.get("locked_for_user"):
        rec["skipped"] = "locked for now"
    elif not kind:
        rec["skipped"] = "not a readable document type"
    elif size > limit:
        rec["skipped"] = f"larger than {opts.max_file_mb:g} MB"
    elif opts.no_files:
        rec["skipped"] = "file reading is turned off"
    elif not budget.take_file(size):
        rec["skipped"] = "per-run download limit reached"
    if "skipped" in rec:
        return rec
    suffix = ext if re.fullmatch(r"\.[a-z0-9]{1,5}", ext or "") else ""
    raw = os.path.join(dirs["files"], f"{int(file_id)}{suffix}")
    ok, info = api.download(file_id, raw, limit)
    if not ok:
        rec["skipped"] = info
        rec["retry"] = True
        return rec
    try:
        text, pages = extract_file(raw, kind, api.base)
    except Exception as e:  # damaged archive, odd encoding, ...
        rec["skipped"] = f"could not be read ({type(e).__name__})"
        return rec
    text = _tidy(text)
    if pages:
        rec["pages"] = pages
    if kind == "pdf" and len(text) < 40 * (pages or 1):
        rec["scanned"] = True          # no text layer: the assistant can look at the PDF itself
        rec["pdf_path"] = raw
    given = budget.take_chars(min(len(text), cap))
    rec["truncated"] = len(text) > given
    text = text[:given]
    rec["chars"] = len(text)
    rec["path"] = write_doc(dirs, source_id, f"[{course['code']}] {title} ({rec['file_name']})", text)
    return rec


# ---------------------------------------------------------------- collectors
def list_courses(api, mode, exclude):
    source, courses = mode, []
    include = [("include[]", "term"), ("include[]", "syllabus_body"), ("per_page", 100)]
    if mode == "dashboard":
        status, courses, _ = api.get_all("users/self/favorites/courses", include)
        if status != 200 or not courses:
            source = "active"
    if source == "active":
        status, courses, _ = api.get_all("courses", [("enrollment_state", "active")] + include)
        if status != 200:
            raise Fatal(3, f"could not list courses (HTTP {status})")
    out = []
    for c in courses:
        name = (c.get("name") or "").strip()
        code = (c.get("course_code") or "").strip()
        if not name or c.get("access_restricted_by_date"):
            continue
        if exclude and (re.search(exclude, name, re.I) or re.search(exclude, code, re.I)):
            continue
        term = c.get("term") or {}
        is_course = bool(term.get("name")) and term.get("name") != "Default Term"
        out.append({"id": c["id"], "code": code or name, "name": name, "term": term.get("name"),
                    "kind": "course" if is_course else "hub", "home": c.get("default_view"),
                    "syllabus_body": c.get("syllabus_body") or ""})
    return out, source


def announcements(api, clock, courses, body_chars, errors, sources):
    by_ctx = {f"course_{c['id']}": c for c in courses}
    found, ctx = [], list(by_ctx)
    for i in range(0, len(ctx), 10):
        params = [("context_codes[]", k) for k in ctx[i:i + 10]]
        params += [("start_date", iso(min(clock.recent, clock.since))),
                   ("end_date", iso(clock.now + timedelta(days=1))), ("per_page", 100)]
        status, items, truncated = api.get_all("announcements", params)
        if status != 200:
            errors.append(f"announcements: HTTP {status}")
        if truncated:
            errors.append("announcements: page cap reached, older ones omitted")
        found += items
    new, earlier, seen = [], [], set()
    for a in sorted(found, key=lambda a: a.get("posted_at") or "", reverse=True):
        if a.get("id") in seen:
            continue
        seen.add(a.get("id"))
        course = by_ctx.get(a.get("context_code"), {})
        sid = f"ann:{a.get('id')}"
        full, _ = html_to_text(a.get("message"), 20000, api.base)
        sources[sid] = {"type": "announcement", "course": course.get("code"), "title": a.get("title"),
                        "url": a.get("html_url"), "text": f"{a.get('title')}\n{full}"}
        rec = {"source_id": sid, "course": course.get("code"), "title": a.get("title"),
               "posted": clock.local(a.get("posted_at")),
               "author": (a.get("author") or {}).get("display_name"), "url": a.get("html_url")}
        if clock.is_new(a.get("posted_at")):
            rec["text"], rec["text_truncated"] = full[:body_chars], len(full) > body_chars
            new.append(rec)
        else:
            important = KEY_WORDS.search(f"{a.get('title')} {full}")
            rec["excerpt"] = full[:1200 if important else 400]
            earlier.append(rec)
    return {"new": new, "earlier_21_days": earlier}


def planner(api, clock, errors, dated):
    params = [("start_date", iso(clock.yesterday)), ("end_date", iso(clock.ahead)), ("per_page", 100)]
    status, items, truncated = api.get_all("planner/items", params)
    if status != 200:
        errors.append(f"planner: HTTP {status}")
    if truncated:
        errors.append("planner: page cap reached, later items omitted")
    prefix = {"assignment": "asg", "quiz": "quiz", "discussion_topic": "disc", "calendar_event": "cev"}
    out = []
    for it in items:
        kind = it.get("plannable_type")
        if kind == "announcement":
            continue  # covered by the announcements section
        p = it.get("plannable") or {}
        subs = it.get("submissions") if isinstance(it.get("submissions"), dict) else {}
        when = p.get("due_at") or p.get("todo_date") or p.get("start_at") or it.get("plannable_date")
        url = clean_url(it.get("html_url"), api.base)
        rec = {"type": kind, "title": p.get("title") or p.get("name"),
               "course": it.get("context_name"), "when": clock.local(when), "when_utc": when,
               "url": url,
               "status": [k for k in ("submitted", "graded", "late", "missing", "excused",
                                      "needs_grading", "has_feedback", "redo_request") if subs.get(k)],
               "marked_done": bool((it.get("planner_override") or {}).get("marked_complete")),
               "points": p.get("points_possible")}
        if kind == "calendar_event":
            rec.update(ends=clock.local(p.get("end_at")), location=p.get("location_name"),
                       all_day=p.get("all_day"))
        if kind in prefix and it.get("plannable_id") and ts(when):
            rec["source_id"] = f"{prefix[kind]}:{it['plannable_id']}"
            dated[rec["source_id"]] = {
                "when": when, "end": p.get("end_at"), "all_day": bool(p.get("all_day")),
                "title": rec["title"], "course": it.get("context_name"), "url": url,
                "location": p.get("location_name"), "timed": kind == "calendar_event"}
        out.append(rec)
    return sorted(out, key=lambda r: r["when_utc"] or "")


def missing(api, clock, courses, errors):
    names = {c["id"]: c["code"] for c in courses}
    status, items, _ = api.get_all("users/self/missing_submissions",
                                   [("filter[]", "submittable"), ("per_page", 100)])
    if status != 200:
        errors.append(f"missing submissions: HTTP {status}")
    out = [{"title": a.get("name"), "course": names.get(a.get("course_id"), a.get("course_id")),
            "due": clock.local(a.get("due_at")), "due_utc": a.get("due_at"),
            "points": a.get("points_possible"), "url": a.get("html_url")} for a in items]
    return sorted(out, key=lambda r: r["due_utc"] or "", reverse=True)


def feedback(api, clock, courses, errors):
    names = {c["id"]: c["code"] for c in courses}
    status, items, _ = api.get_all("users/self/activity_stream",
                                   [("only_active_courses", "true"), ("per_page", 100)], cap=2)
    if status != 200:
        errors.append(f"activity stream: HTTP {status}")
    out = []
    for s in items:
        if s.get("type") != "Submission" or not clock.is_new(s.get("updated_at")):
            continue
        asg = s.get("assignment") or {}
        comments = s.get("submission_comments") or []
        last = comments[-1] if comments else {}
        out.append({"course": names.get(s.get("course_id"), s.get("course_id")),
                    "assignment": asg.get("name") or s.get("title"),
                    "grade": s.get("grade"), "score": s.get("score"),
                    "out_of": asg.get("points_possible"),
                    "updated": clock.local(s.get("updated_at")),
                    "comments": len(comments),
                    "last_comment": (f"{last.get('author_name')}: {(last.get('comment') or '')[:300]}"
                                     if last else None),
                    "url": clean_url(s.get("html_url") or asg.get("html_url"), api.base)})
    return out


def inbox(api, clock, errors):
    status, data = api.get("conversations/unread_count")
    count = None
    if status == 200 and isinstance(data, dict):
        try:
            count = int(data.get("unread_count") or 0)
        except (TypeError, ValueError):
            count = None
    else:
        errors.append(f"inbox count: HTTP {status}")
    latest = []
    if count:
        status, convs, _ = api.get_all("conversations", [("scope", "unread"), ("per_page", 10)], cap=1)
        latest = [{"subject": c.get("subject"), "course": c.get("context_name"),
                   "at": clock.local(c.get("last_message_at")),
                   "excerpt": (c.get("last_message") or "")[:300]} for c in convs[:10]]
    return {"unread": count, "latest_unread": latest}


def tokens(api, clock, errors):
    """Expiry of the student's hand-made access tokens (metadata only, never values)."""
    status, items, _ = api.get_all("users/self/user_generated_tokens", [("per_page", 50)], cap=1)
    if status != 200:
        errors.append(f"token expiry: HTTP {status}")
        return []
    out = []
    for t in items:
        if t.get("workflow_state") not in (None, "active"):
            continue
        expires = ts(t.get("expires_at"))
        out.append({"purpose": t.get("purpose"), "expires": clock.local(expires) if expires else "never",
                    "days_left": round((expires - clock.now).total_seconds() / 86400, 1) if expires else None,
                    "last_used": clock.local(t.get("last_used_at")),
                    "last_used_utc": t.get("last_used_at") or ""})
    return sorted(out, key=lambda t: t["last_used_utc"], reverse=True)


def is_key_title(title):
    title = title or ""
    return bool(KEY_DOC_RE.search(title)) and not KEY_DOC_SKIP_RE.search(title)


def course_detail(api, clock, course, cst, opts, budget, dirs):
    """One course: what is new since the last run, documents to read, assignments.

    cst is this course's saved state, or None the first time the course is seen;
    then nothing is reported as "new" except by upload time, and the key documents
    are read once.
    """
    cid, code, errors = course["id"], course["code"], []
    term_course = course["kind"] == "course"
    first = cst is None
    res = {"first_look": first, "new_or_changed_materials": [], "current_module": None,
           "modules_unlocked_recently": [], "modules_unlocking_soon": [],
           "assignments_new_or_changed": [], "upcoming_assignments": []}
    docs, sources, dated = [], {}, {}
    cover = {"items": 0, "files_checked": 0, "pages_read": 0, "files_not_checked": 0}
    cst = cst or {}
    prev_items, prev_files = dec_ids(cst.get("i")), dec_ids(cst.get("f"))
    prev_locked = dec_ids(cst.get("l"))
    prev_docs, prev_pages = dict(cst.get("docs") or {}), dict(cst.get("pages") or {})

    status, mods, truncated = api.get_all(
        f"courses/{cid}/modules",
        [("include[]", "items"), ("include[]", "content_details"), ("per_page", 100)])
    modules_ok = status == 200 and not truncated
    if status != 200:
        errors.append(f"{code}: modules HTTP {status}")
    if truncated:
        errors.append(f"{code}: modules page cap reached")
    for m in mods:
        if m.get("items") is None and m.get("items_count"):
            st, its, cut = api.get_all(f"courses/{cid}/modules/{m['id']}/items",
                                       [("include[]", "content_details"), ("per_page", 100)])
            m["items"] = its if st == 200 else []
            if st != 200 or cut:
                modules_ok = False
                errors.append(f"{code}: module '{m.get('name')}' items incomplete (HTTP {st})")

    mods = sorted(mods, key=lambda m: m.get("position") or 0)
    pairs = [(m, i) for m in mods for i in (m.get("items") or []) if i.get("id")]
    cur_items = {i["id"] for _, i in pairs}
    cur_files = {i["content_id"] for _, i in pairs if i.get("type") == "File" and i.get("content_id")}
    cur_locked = {i["id"] for _, i in pairs if (i.get("content_details") or {}).get("locked_for_user")}
    cover["items"] = len(cur_items)

    def item_rec(it):
        d = it.get("content_details") or {}
        rec = {"type": it.get("type"), "title": it.get("title"),
               "url": clean_url(it.get("html_url"), api.base)}
        for key in ("due_at", "unlock_at", "lock_at"):
            if d.get(key):
                rec[key[:-3]] = clock.local(d[key])
        if d.get("locked_for_user"):
            rec["locked"] = True
        return rec

    def items_of(m, cap=30):
        its = [item_rec(i) for i in (m.get("items") or [])]
        return its[:cap] + ([{"note": f"{len(its) - cap} more items not listed"}] if len(its) > cap else [])

    open_mods = [m for m in mods if m.get("state") != "locked" and m.get("items")
                 and (not ts(m.get("unlock_at")) or ts(m.get("unlock_at")) <= clock.now)]
    cur_ids = {i.get("id") for i in (open_mods[-1].get("items") or [])} if open_mods and term_course else set()
    if open_mods and term_course:
        res["current_module"] = {"name": open_mods[-1].get("name"), "items": items_of(open_mods[-1], 20)}
    for m in mods:
        unlock = ts(m.get("unlock_at"))
        if unlock and clock.since <= unlock <= clock.now:
            res["modules_unlocked_recently"].append({"name": m.get("name"), "items": items_of(m)})
        elif unlock and clock.now < unlock <= clock.ahead:
            res["modules_unlocking_soon"].append({"name": m.get("name"), "unlocks": clock.local(unlock)})

    metas = {}

    def meta_for(file_id):
        if file_id not in metas:
            st, f = api.get(f"courses/{cid}/files/{file_id}")
            cover["files_checked"] += 1
            metas[file_id] = f if st == 200 and isinstance(f, dict) else None
        return metas[file_id]

    pages_now = {}

    def page_for(slug):
        st, p = api.get(f"courses/{cid}/pages/{urllib.parse.quote(slug, safe='')}")
        cover["pages_read"] += 1
        if st == 200 and isinstance(p, dict):
            pages_now[slug] = p.get("updated_at") or ""
            return p
        return None

    def add_doc(doc, file_id=None):
        docs.append(doc)
        if doc.get("path"):
            sources[doc["source_id"]] = {"type": "document", "course": code, "title": doc["title"],
                                         "url": doc.get("url"), "path": doc["path"],
                                         "scanned": bool(doc.get("scanned"))}
        if file_id and not doc.get("retry") and doc.get("skipped") != "locked for now":
            new_docs[str(file_id)] = 1

    def text_doc(source_id, title, why, kind_label, body_html, url):
        text, _ = html_to_text(body_html, 10 ** 9, api.base)
        given = budget.take_chars(min(len(text), opts.page_doc_chars))
        doc = {"source_id": source_id, "course": code, "title": title, "kind": kind_label, "why": why,
               "url": url, "chars": given, "truncated": len(text) > given,
               "path": write_doc(dirs, source_id, f"[{code}] {title}", text[:given])}
        add_doc(doc)
        return text

    key_items = {i["id"] for _, i in pairs
                 if term_course and i.get("type") in ("File", "Page") and is_key_title(i.get("title"))}
    new_docs = {k: v for k, v in prev_docs.items() if k.isdigit() and int(k) in cur_files}
    listed = set()

    # ---- 1. module items the student could not see at the last run
    fresh = []
    if not first and modules_ok:
        for m, it in pairs:
            if it["id"] not in prev_items:
                fresh.append((m, it, "added"))
            elif it.get("type") == "File" and it.get("content_id") and it["content_id"] not in prev_files:
                fresh.append((m, it, "new version"))
            elif it["id"] in prev_locked and it["id"] not in cur_locked:
                fresh.append((m, it, "unlocked"))
    if len(fresh) > opts.max_new_items:
        res["more_new_items_not_listed"] = len(fresh) - opts.max_new_items
        fresh = sorted(fresh, key=lambda f: f[1]["id"], reverse=True)[:opts.max_new_items]
    labels = {"added": "new", "new version": "replaced with a new version", "unlocked": "now unlocked"}
    for m, it, reason in fresh:
        typ = it.get("type")
        if typ == "SubHeader":
            continue
        rec = dict(item_rec(it), module=m.get("name"), change=labels[reason])
        if typ == "File" and it.get("content_id"):
            f = meta_for(it["content_id"])
            if f is None:
                rec["note"] = "not available to open yet"
            else:
                rec.update(file_name=f.get("display_name"), uploaded=clock.local(f.get("created_at")),
                           size_kb=round((f.get("size") or 0) / 1024))
                if reason == "added" and not clock.is_new(f.get("created_at")):
                    rec["change"] = "newly visible (uploaded earlier)"
                if it["id"] not in key_items:
                    doc = read_document(api, course, it["content_id"], f, f"doc:{cid}:{it['id']}",
                                        it.get("title") or f.get("display_name"),
                                        rec["change"], "new file", opts.new_doc_chars, rec["url"],
                                        opts, budget, dirs)
                    add_doc(doc)
                    rec["read"] = "path" in doc
        elif typ == "Page" and it.get("page_url") and it["id"] not in key_items:
            p = page_for(it["page_url"])
            if p:
                rec["excerpt"], _ = html_to_text(p.get("body"), opts.page_chars, api.base)
                rec["updated"] = clock.local(p.get("updated_at"))
        res["new_or_changed_materials"].append(rec)
        listed.add(it["id"])

    # ---- 2. first look at a course: nothing saved to compare with, so go by upload time
    file_items = [p for p in pairs if p[1].get("type") == "File" and p[1].get("content_id")]
    if first or not modules_ok:
        newest = sorted(file_items, key=lambda p: p[1]["content_id"], reverse=True)
        newest = newest[:opts.file_checks if term_course else min(4, opts.file_checks)]
        cover["files_not_checked"] = len(file_items) - len(newest)
        for m, it in newest:
            f = meta_for(it["content_id"])
            if not f:
                continue
            change = ("new" if clock.is_new(f.get("created_at")) else
                      "content changed" if clock.is_new(f.get("modified_at")) else
                      "republished or updated" if clock.is_new(f.get("updated_at")) else None)
            if change and it["id"] not in listed:
                res["new_or_changed_materials"].append(dict(
                    item_rec(it), module=m.get("name"), change=change,
                    file_name=f.get("display_name"), uploaded=clock.local(f.get("created_at")),
                    size_kb=round((f.get("size") or 0) / 1024)))
                listed.add(it["id"])

    # ---- 3. key documents (syllabus, outline, schedules): read once per version
    def rank(pair):
        return 0 if re.search(r"syllab|outline|course\s*info", pair[1].get("title") or "", re.I) else 1

    key_files = sorted([p for p in file_items if p[1]["id"] in key_items], key=rank)[:opts.key_docs]
    for m, it in key_files:
        fid = it["content_id"]
        if str(fid) in prev_docs and not first and not opts.reread:
            continue
        f = meta_for(fid)
        if f is None:
            continue
        why = ("first look at this course" if first else
               "this document was replaced with a new version" if it["id"] in prev_items
               else "new document")
        add_doc(read_document(api, course, fid, f, f"doc:{cid}:{it['id']}",
                              it.get("title") or f.get("display_name"), why, "key document",
                              opts.key_doc_chars, clean_url(it.get("html_url"), api.base),
                              opts, budget, dirs), fid)

    # ---- 4. pages: key pages, the newest few and the current module's
    page_items = [p for p in pairs if p[1].get("type") == "Page" and p[1].get("page_url")]
    pick, chosen = [], set()
    key_pages = [p for p in page_items if p[1]["id"] in key_items][:opts.key_docs]
    by_new = sorted(page_items, key=lambda p: p[1]["id"], reverse=True)
    by_new = by_new[:opts.page_checks if term_course else min(2, opts.page_checks)]
    for p in key_pages + by_new + [p for p in page_items if p[1]["id"] in cur_ids]:
        if p[1]["page_url"] not in chosen and p[1]["page_url"] not in pages_now:
            chosen.add(p[1]["page_url"])
            pick.append(p)
    for m, it in pick[:opts.page_checks + opts.key_docs + 5]:
        slug = it["page_url"]
        p = page_for(slug)
        if not p:
            continue
        known, updated = prev_pages.get(slug), p.get("updated_at") or ""
        if first or known is None:
            changed = clock.is_new(p.get("created_at")) or clock.is_new(updated)
        else:
            changed = known != updated
        url = clean_url(it.get("html_url"), api.base)
        if it["id"] in key_items and (first or known is None or changed):
            why = "first look at this course" if first else "this page changed" if changed else "new key page"
            text_doc(f"page:{cid}:{slug}", p.get("title") or it.get("title"), why, "key page",
                     p.get("body"), url)
        if changed and it["id"] not in listed:
            text, _ = html_to_text(p.get("body"), opts.page_chars, api.base)
            res["new_or_changed_materials"].append({
                "module": m.get("name"), "type": "Page", "title": p.get("title") or it.get("title"),
                "change": "new" if clock.is_new(p.get("created_at")) else "updated",
                "updated": clock.local(updated), "excerpt": text, "url": url})
            listed.add(it["id"])

    # ---- 5. syllabus page and course home page (both often link the syllabus file)
    linked = []
    body = course.get("syllabus_body") or ""
    syl_hash = hashlib.sha1(body.encode("utf-8")).hexdigest()[:12] if body else ""
    if body and term_course:
        linked += re.findall(r"/files/(\d+)", body)
        if first or cst.get("syl") != syl_hash:
            text_doc(f"syl:{cid}", "Syllabus page", "first look at this course" if first else
                     "the syllabus page changed", "syllabus page", body,
                     f"{api.base}/courses/{cid}/assignments/syllabus")
    if term_course and course.get("home") == "wiki":
        st, p = api.get(f"courses/{cid}/front_page")
        cover["pages_read"] += 1
        if st == 200 and isinstance(p, dict):
            pages_now["~home"] = p.get("updated_at") or ""
            linked += re.findall(r"/files/(\d+)", p.get("body") or "")
            if first or prev_pages.get("~home") != pages_now["~home"]:
                text_doc(f"page:{cid}:~home", p.get("title") or "Course home page",
                         "first look at this course" if first else "the course home page changed",
                         "course home page", p.get("body"), f"{api.base}/courses/{cid}")
    seen_linked = 0
    for raw_id in dict.fromkeys(linked):
        fid = int(raw_id)
        if fid in cur_files or seen_linked >= opts.key_docs:
            continue
        if f"L{fid}" in prev_docs and not first and not opts.reread:
            new_docs[f"L{fid}"] = 1
            continue
        f = meta_for(fid)
        new_docs[f"L{fid}"] = 1
        if f is None or not is_key_title(f.get("display_name")):
            continue
        seen_linked += 1
        doc = read_document(api, course, fid, f, f"doc:{cid}:L{fid}", f.get("display_name"),
                            "linked from the syllabus or course home page", "key document",
                            opts.key_doc_chars, f"{api.base}/courses/{cid}/files/{fid}",
                            opts, budget, dirs)
        add_doc(doc)
        if doc.get("retry"):
            new_docs.pop(f"L{fid}", None)

    # ---- 6. assignments: new or changed, and everything still to come
    status, asgs, truncated = api.get_all(f"courses/{cid}/assignments",
                                          [("include[]", "submission"), ("order_by", "due_at"),
                                           ("per_page", 100)])
    if status != 200:
        errors.append(f"{code}: assignments HTTP {status}")
    for a in asgs:
        due = ts(a.get("due_at"))
        sub = a.get("submission") or {}
        types = a.get("submission_types") or []
        grade_only = set(types) <= {"none", "on_paper", "not_graded"}
        base = {"title": a.get("name"), "due": clock.local(a.get("due_at")), "due_utc": a.get("due_at"),
                "points": a.get("points_possible"), "submitted": bool(sub.get("submitted_at")),
                "url": a.get("html_url")}
        if grade_only:
            base["gradebook_only"] = True  # nothing to hand in on Quercus (e.g. a test's grade column)
        if due and due >= clock.now - timedelta(days=1) and a.get("id"):
            sid = f"asg:{a['id']}"
            res["upcoming_assignments"].append(dict(base, source_id=sid))
            dated[sid] = {"when": a.get("due_at"), "end": None, "all_day": False, "title": a.get("name"),
                          "course": code, "url": a.get("html_url"), "location": None, "timed": False}
        if clock.is_new(a.get("created_at")):
            change = "new"
        elif clock.is_new(a.get("updated_at")) and due and due >= clock.now - timedelta(days=1):
            change = "updated"  # an upcoming deadline was edited (date, instructions, ...)
        else:
            continue
        rec = dict(base, change=change, submission_types=types)
        if change == "new":
            rec["description"], _ = html_to_text(a.get("description"), 1200, api.base)
        res["assignments_new_or_changed"].append(rec)
    res["upcoming_assignments"] = res["upcoming_assignments"][:60]

    # ---- what to remember for the next run
    if modules_ok:
        slugs = {p[1]["page_url"] for p in page_items}
        pages_state = {k: v for k, v in prev_pages.items() if k in slugs or k == "~home"}
        pages_state.update({k: v for k, v in pages_now.items() if k in slugs or k == "~home"})
        state = {"code": code, "i": enc_ids(cur_items), "f": enc_ids(cur_files),
                 "l": enc_ids(cur_locked), "docs": new_docs, "pages": pages_state, "syl": syl_hash}
    else:
        state = dict(cst) if cst else None   # keep what we had; try again next run
    return {"res": res, "docs": docs, "sources": sources, "dated": dated, "errors": errors,
            "cover": cover, "state": state}


# ---------------------------------------------------------------- fetch
def workdirs(workdir):
    wd = os.path.abspath(workdir)
    dirs = {"wd": wd, "docs": os.path.join(wd, "docs"), "files": os.path.join(wd, "files"),
            "site": os.path.join(wd, "site")}
    for d in dirs.values():
        os.makedirs(d, exist_ok=True)
    return dirs


def listing_hint(today):
    start, end = today - timedelta(days=2), today + timedelta(days=330)
    return (f'NEED CALENDAR LIST: call the Google Calendar list_events tool with fullText "{MARK}", '
            f"startTime {start}T00:00:00, endTime {end}T00:00:00, orderBy startTime, pageSize 250.")


def cmd_fetch(opts):
    started = time.time()
    dirs = workdirs(opts.workdir)
    for stale in ("ops.json", "plan.json", "final.md", "events.json", "todo.md", "run.json", "digest.json"):
        try:
            os.remove(os.path.join(dirs["wd"], stale))
        except OSError:
            pass
    for folder in (dirs["docs"], dirs["files"], dirs["site"]):
        for name in os.listdir(folder):
            try:
                os.remove(os.path.join(folder, name))
            except OSError:
                pass
    api = Quercus(opts.base_url, os.environ.get("QUERCUS_TOKEN") or None, file_host_re=opts.file_host_re)
    now = datetime.now(UTC)
    state, state_note = load_state(opts)
    last = ts(state.get("saved")) if state else None
    if last:
        since = max(last - timedelta(minutes=10), now - timedelta(days=21))
    else:
        since = now - timedelta(hours=opts.since_hours)
    clock = Clock(opts.tz, opts.ahead_days, since, now)

    status, me = api.get("users/self")
    if status == 401:
        raise Fatal(2, "Quercus token missing, invalid or expired (HTTP 401)")
    if status != 200 or not isinstance(me, dict):
        raise Fatal(3, f"Quercus unreachable or failing (users/self HTTP {status})")

    errors, sources, dated = [], {}, {}
    courses, source = list_courses(api, opts.courses, opts.exclude)
    prev_courses = (state or {}).get("courses") or {}
    digest = {
        "generated": clock.local(now), "today": f"{day_label(clock.today)}, {clock.today.year}",
        "window": {"new_since": clock.local(since), "upcoming_until": clock.local(clock.ahead),
                   "compared_with": f"the last run ({clock.local(last)})" if last else
                   f"nothing saved yet: first run, so 'new' means the last {opts.since_hours:g} hours",
                   "timezone": opts.tz},
        "student": me.get("name"),
        "courses": [{"code": c["code"], "short": short_code(c["code"]), "name": c["name"],
                     "kind": c["kind"], "term": c["term"],
                     "first_look": str(c["id"]) not in prev_courses} for c in courses],
    }

    def safe(label, fn, *args, default=None):
        try:
            return fn(*args)
        except Exception as e:  # one broken section must not sink the whole digest
            errors.append(f"{label}: {type(e).__name__}: {e}")
            return default

    digest["announcements"] = safe("announcements", announcements, api, clock, courses,
                                   opts.body_chars, errors, sources,
                                   default={"new": [], "earlier_21_days": []})
    digest["due_and_events"] = safe("planner", planner, api, clock, errors, dated, default=[])
    digest["missing_submissions"] = safe("missing", missing, api, clock, courses, errors, default=[])
    digest["grades_and_feedback"] = safe("feedback", feedback, api, clock, courses, errors, default=[])
    digest["inbox"] = safe("inbox", inbox, api, clock, errors, default={})
    digest["access_tokens"] = safe("tokens", tokens, api, clock, errors, default=[])

    budget = Budget(opts.max_files, opts.max_total_mb * 1_000_000, opts.total_chars)
    with cf.ThreadPoolExecutor(max_workers=4) as pool:
        details = list(pool.map(
            lambda c: safe(c["code"], course_detail, api, clock, c, prev_courses.get(str(c["id"])),
                           opts, budget, dirs), courses))
    per_course, documents, cover, new_courses = [], [], {}, {}
    for c, d in zip(courses, details):
        if d is None:                       # crashed: keep its old state
            if str(c["id"]) in prev_courses:
                new_courses[str(c["id"])] = prev_courses[str(c["id"])]
            continue
        errors += d["errors"]
        sources.update(d["sources"])
        dated.update(d["dated"])
        documents += d["docs"]
        for k, v in d["cover"].items():
            cover[k] = cover.get(k, 0) + v
        if d["state"]:
            new_courses[str(c["id"])] = d["state"]
        shown = {k: v for k, v in d["res"].items() if v}
        if shown:
            per_course.append({"course": c["code"], "kind": c["kind"], **shown})
    order = {"key document": 0, "syllabus page": 0, "course home page": 1, "key page": 1, "new file": 2}
    documents.sort(key=lambda doc: order.get(doc["kind"], 3))
    digest["per_course"] = per_course
    digest["documents"] = documents

    cal = dict((state or {}).get("cal") or {})
    cal.setdefault("ev", {})
    known = []
    for key, ent in sorted(cal["ev"].items(), key=lambda kv: (kv[1].get("d") or "", kv[0])):
        if (ent.get("d") or "") >= (clock.today - timedelta(days=1)).isoformat() and ent.get("st") != "gone":
            known.append({"key": key, "course": ent.get("c"), "kind": ent.get("k"), "title": ent.get("t"),
                          "date": ent.get("d"), "start": ent.get("s"), "end": ent.get("e"),
                          "location": ent.get("loc"), "source_id": ent.get("src"),
                          "in_calendar": bool(ent.get("id"))})
    calendar_on = opts.calendar == "yes"
    digest["calendar"] = {"connected": calendar_on, "known_events": known}
    docs_read = [doc for doc in documents if doc.get("path")]
    digest["coverage"] = dict(cover, documents_read=len(docs_read),
                              documents_skipped=[f"{doc['title']}: {doc['skipped']}"
                                                 for doc in documents if doc.get("skipped")],
                              note=("Every module item is compared with the list saved by the last run, "
                                    "so new, replaced and newly visible items are all reported. A course "
                                    "seen for the first time has no saved list: there, only uploads "
                                    "inside the time window count as new."))
    digest["errors"] = errors
    digest["stats"] = {"requests": api.requests, "downloads": api.downloads,
                       "seconds": round(time.time() - started, 1)}

    in_use = next(iter(digest["access_tokens"] or []), {})    # most recently used = this one
    token_days, token_expires = in_use.get("days_left"), in_use.get("expires")
    run = {"started": iso(now), "tz": opts.tz, "today": clock.today.isoformat(),
           "generated_local": clock.local(now), "calendar": calendar_on, "page_url": opts.page_url,
           "sources": sources, "dated": dated, "reread": [doc["source_id"] for doc in docs_read
                                                         if doc["kind"] != "new file"],
           "state": {STATE_KEY: 2, "saved": iso(now), "courses": new_courses, "cal": cal},
           "courses": len(courses), "stats": digest["stats"], "errors": errors,
           "token_days_left": token_days, "token_expires": token_expires,
           "documents_read": len(docs_read)}
    write_json(os.path.join(dirs["wd"], "run.json"), run)
    write_json(os.path.join(dirs["wd"], "digest.json"), digest)

    firsts = sum(1 for c in digest["courses"] if c["first_look"])
    print(f"Fetch OK: {len(courses)} courses, {api.requests} requests, {digest['stats']['seconds']} s.")
    print(f"Saved state: {state_note}. Compared with: {digest['window']['compared_with']}.")
    if firsts:
        print(f"First look at {firsts} course(s): their key documents were read, nothing is flagged new.")
    print(f"Documents to read: {len(docs_read)} "
          f"({sum(doc.get('chars', 0) for doc in docs_read)} characters) listed under 'documents'.")
    for doc in documents:
        if doc.get("scanned"):
            print(f"  Scanned PDF without text, look at the file itself: {doc['pdf_path']}")
    print(f"Calendar connected: {'yes' if calendar_on else 'no'}; known upcoming dates: {len(known)}.")
    stale = ts(cal.get("reconciled"))
    if calendar_on and (not stale or now - stale > timedelta(days=7)
                        or any(e.get("st") == "pending" for e in cal["ev"].values())):
        print(listing_hint(clock.today))
    print(f"NEXT: read {os.path.join(opts.workdir, 'digest.json')} in full, then each document listed in it.")
    return 0


# ---------------------------------------------------------------- dated events
def norm_text(text):
    text = (text or "").lower().replace("\u00ad", "")
    text = re.sub(r"[\u2010-\u2015\u2212]", "-", text)
    return re.sub(r"\s+", " ", text)


def quote_in_text(quote, text):
    """True if the quote appears in the text, ignoring spacing and punctuation."""
    q, t = norm_text(quote).strip(), norm_text(text)
    if len(q) < 6:
        return False
    if q in t:
        return True
    words = re.findall(r"[a-z0-9]+", q)
    if len(words) < 3:
        return False
    return re.search(r"[^a-z0-9]{0,40}".join(map(re.escape, words)), t) is not None


def months_in(text):
    """Months named next to a day number ("Oct 22", "22 October"); "may" the verb is ignored."""
    text, found = (text or "").lower(), set()
    for m in re.finditer(rf"\b{_MON}\b\.?,?\s*\d{{1,2}}(?!\d)", text):
        found.add(MONTHS[m.group(1)[:3]])
    for m in re.finditer(rf"(?<!\d)\d{{1,2}}(?:st|nd|rd|th)?\s+(?:of\s+)?{_MON}\b", text):
        found.add(MONTHS[m.group(1)[:3]])
    return found


def similar(a, b):
    """Two titles that plainly name the same thing."""
    ta, tb = (set(re.findall(r"[a-z0-9]{2,}", x.lower())) for x in (a or "", b or ""))
    if not ta or not tb:
        return False
    return ta <= tb or tb <= ta or len(ta & tb) / len(ta | tb) >= 0.5


def parse_hhmm(value):
    if not isinstance(value, str):
        return None
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", value)
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        return None
    return f"{int(m.group(1)):02d}:{m.group(2)}"


def source_text(source):
    if source.get("text") is not None:
        return source["text"]
    try:
        with open(source["path"], encoding="utf-8") as fh:
            return fh.read()
    except (OSError, KeyError):
        return ""


def normalise_event(raw, run, today, tz):
    """Check one proposed event. Returns (event, None) or (None, reason)."""
    if not isinstance(raw, dict):
        return None, "not an object"
    key = re.sub(r"[^a-z0-9]+", "-", str(raw.get("key") or "").lower()).strip("-")[:60]
    title = " ".join(str(raw.get("title") or "").split())[:120]
    course = " ".join(str(raw.get("course") or "").split())[:24]
    kind = raw.get("kind") if raw.get("kind") in KINDS else "other"
    sid = str(raw.get("source_id") or "")
    if not key or key == "daily" or not title or not course:
        return None, "key, title and course are required"
    ev = {"key": key, "c": course, "k": kind, "t": title, "src": sid,
          "loc": " ".join(str(raw.get("location") or "").split())[:120],
          "n": " ".join(str(raw.get("notes") or "").split())[:240], "q": "", "url": ""}

    if sid in run["dated"]:                       # a Quercus item with its own date: use that date
        item = run["dated"][sid]
        when = ts(item.get("when"))
        if not when:
            return None, "the Quercus item has no date"
        local = when.astimezone(tz)
        ev["url"], ev["st_title"] = item.get("url") or "", item.get("title") or ""
        ev["d"] = local.date().isoformat()
        if item.get("timed") and not item.get("all_day"):
            end = ts(item.get("end"))
            end_local = end.astimezone(tz) if end and end > when else local + timedelta(hours=1)
            ev.update(ad=False, s=f"{local:%H:%M}", e=f"{end_local:%H:%M}")
            ev["loc"] = ev["loc"] or (item.get("location") or "")
        else:                                     # a deadline: all-day entry, time in the title
            ev.update(ad=True, s="", e="")
            if not item.get("all_day"):
                ev["due"] = f"{local:%H:%M}"
    elif sid in run["sources"]:                   # a document or announcement: check the wording
        source = run["sources"][sid]
        ev["url"], ev["st_title"] = source.get("url") or "", source.get("title") or ""
        try:
            day = date.fromisoformat(str(raw.get("date")))
        except ValueError:
            return None, "date is not YYYY-MM-DD"
        quote = " ".join(str(raw.get("quote") or "").split())[:300]
        if raw.get("confidence") != "high":
            return None, "the assistant was not sure about this date"
        weekday = str(raw.get("weekday") or "").strip().lower()
        if weekday:
            if weekday[:3] not in [w[:3] for w in WEEKDAYS]:
                return None, f"weekday '{weekday}' not recognised"
            if WEEKDAYS[day.weekday()][:3] != weekday[:3]:
                return None, (f"the source says {weekday.title()} but {day:%b} {day.day}, {day.year} "
                              f"is a {WEEKDAYS[day.weekday()].title()}")
        if not source.get("scanned"):
            if not quote_in_text(quote, source_text(source)):
                return None, "the quoted wording was not found in the source"
            if not re.search(rf"(?<!\d)0?{day.day}(?!\d)", quote):
                return None, "the quoted wording does not contain the day of the month"
            months = months_in(quote)
            if months and day.month not in months:
                return None, "the month in the quoted wording does not match the date"
        elif not weekday:
            return None, "scanned document: a weekday is needed to cross-check the date"
        start, end = parse_hhmm(raw.get("start")), parse_hhmm(raw.get("end"))
        if raw.get("start") and not start or raw.get("end") and not end:
            return None, "times must be HH:MM (24-hour)"
        ev["d"], ev["q"] = day.isoformat(), quote
        if start:
            if not end:
                hh = datetime.combine(day, datetime.min.time()).replace(
                    hour=int(start[:2]), minute=int(start[3:])) + timedelta(hours=1)
                end = f"{hh:%H:%M}"
                ev["n"] = (ev["n"] + " End time not stated in the source.").strip()
            ev.update(ad=False, s=start, e=end)
        else:
            ev.update(ad=True, s="", e="")
    else:
        return None, f"unknown source_id '{sid}'"

    day = date.fromisoformat(ev["d"])
    if day < today:
        return None, "past"
    if day > today + timedelta(days=330):
        return None, "more than 11 months away"
    return ev, None


def ev_summary(ev):
    title = f"\U0001F4DA {ev['c']} {ev['t']}"
    if ev.get("due"):
        title += f" (due {clock12(ev['due'])})"
    return title[:160]


def ev_when_text(ev):
    day = date.fromisoformat(ev["d"])
    text = f"{day_label(day)}, {day.year}"
    if not ev.get("ad") and ev.get("s"):
        text += f", {clock12(ev['s'])} to {clock12(ev['e'])}"
    elif ev.get("due"):
        text += f", due {clock12(ev['due'])}"
    return text + (f" at {ev['loc']}" if ev.get("loc") else "")


def ev_hash(ev):
    blob = json.dumps([ev_summary(ev), ev.get("d"), ev.get("s") or "", ev.get("e") or "",
                       bool(ev.get("ad")), ev.get("loc") or ""], ensure_ascii=False)
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()[:10]


def ev_args(key, ev, tz, update=False):
    """Arguments for the Google Calendar create_event / update_event tools."""
    day = date.fromisoformat(ev["d"])
    lines = [f"{KINDS.get(ev.get('k'), 'Event')}: {ev['t']} ({ev['c']})", f"When: {ev_when_text(ev)}"]
    if ev.get("q"):
        lines.append(f'Source wording: "{ev["q"]}"')
    if ev.get("n"):
        lines.append(f"Notes: {ev['n']}")
    if ev.get("url"):
        lines.append(f"Source: {ev.get('st_title') or 'Quercus'} {ev['url']}")
    lines += ["", "Added automatically from Quercus. Check the source if anything looks off.",
              f"{MARK} id {key}"]
    args = {"summary": ev_summary(ev), "description": "\n".join(lines)}
    if ev.get("loc") or update:
        args["location"] = ev.get("loc") or ""
    if ev.get("ad"):
        args.update(allDay=True, startTime=f"{day}T00:00:00", endTime=f"{day + timedelta(days=1)}T00:00:00",
                    availability="AVAILABILITY_FREE", overrideReminders=[{"method": "popup", "minutes": 900}])
    else:
        end_day = day + timedelta(days=1) if ev["e"] <= ev["s"] else day
        args.update(startTime=f"{day}T{ev['s']}:00", endTime=f"{end_day}T{ev['e']}:00", timeZone=tz,
                    availability="AVAILABILITY_BUSY",
                    overrideReminders=[{"method": "popup", "minutes": 1440},
                                       {"method": "popup", "minutes": 120}])
    return args


def calendar_listing(calls, started):
    """The newest list_events result for our tag made during this run, or None."""
    begin = ts(started)
    for call in reversed(calls):
        if not call["name"].endswith("list_events") or call["error"]:
            continue
        if MARK not in str(call["input"].get("fullText") or ""):
            continue
        when = ts(call["ts"])
        if begin and when and when < begin - timedelta(minutes=30):
            continue
        try:
            data = json.loads(call["text"])
        except ValueError:
            continue
        if isinstance(data, dict):
            return {"events": data.get("events") or [], "complete": not data.get("nextPageToken"),
                    "start": str(call["input"].get("startTime") or "")[:10],
                    "end": str(call["input"].get("endTime") or "")[:10]}
    return None


def cal_event_when(event, tz):
    """(date, start, end, all_day) of a Google Calendar event, in local time."""
    start, end = event.get("start") or {}, event.get("end") or {}
    if start.get("date"):
        return start["date"], "", "", True
    s, e = ts(start.get("dateTime")), ts(end.get("dateTime"))
    if not s:
        return None, "", "", False
    s, e = s.astimezone(tz), (e or s).astimezone(tz)
    return s.date().isoformat(), f"{s:%H:%M}", f"{e:%H:%M}", False


def reconcile(cal, listing, tz, notes):
    """Bring the saved list of calendar entries in line with what the calendar shows."""
    ledger, found = cal["ev"], {}
    for event in listing["events"]:
        m = re.search(MARK + r" id ([a-z0-9][a-z0-9-]*)", event.get("description") or "")
        if m and event.get("status") != "cancelled" and event.get("id") \
                and not m.group(1).startswith("captest"):
            found.setdefault(m.group(1), event)
    daily = found.pop("daily", None)
    if daily:
        cal["daily"] = daily["id"]
    elif listing["complete"]:
        cal["daily"] = None
    for key, event in found.items():
        d, s, e, ad = cal_event_when(event, tz)
        if not d:
            continue
        ent = ledger.get(key)
        if ent is None:                                 # made earlier, but the state was lost
            title = re.sub(r"^\W+", "", event.get("summary") or key)
            ent = {"id": event["id"], "c": "", "k": "other", "t": title, "d": d, "s": s, "e": e, "ad": ad,
                   "loc": event.get("location") or "", "src": "", "url": "", "q": "", "n": "",
                   "st": "ok", "adopted": True}
            ent["h"] = ev_hash(ent)
            ledger[key] = ent
        elif not ent.get("id"):
            ent.update(id=event["id"], st="ok")
        elif ent.get("st") == "ok" and (ent.get("d"), ent.get("s") or "", ent.get("e") or "") != (d, s, e):
            ent.update(d=d, s=s, e=e, ad=ad, st="user")  # you moved it: leave it alone from now on
            notes["kept"].append(f"{ent.get('t')}: you changed this entry, so I'll leave it as you set it")
    if listing["complete"]:
        for key, ent in ledger.items():
            in_range = listing["start"] <= (ent.get("d") or "") < listing["end"]
            if ent.get("id") and ent.get("st") == "ok" and key not in found and in_range:
                ent["st"] = "gone"                      # you deleted it: do not add it again
                notes["kept"].append(f"{ent.get('t')}: you removed this entry, so I won't add it again")
    cal["reconciled"] = iso(datetime.now(UTC))


def plain_todo(markdown, limit=6000):
    """The to-do list as plain text for a calendar entry's description."""
    out = []
    for line in markdown.splitlines():
        line = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r"\1 (\2)", line)
        line = re.sub(r"\*\*([^*]+)\*\*", r"\1", line)
        line = re.sub(r"(?<![*\w])\*([^*\n]+)\*(?![*\w])", r"\1", line)
        if line.startswith("#"):
            line = line.lstrip("# ").upper()
        line = re.sub(r"^(\s*)- \[ \] ", "\\1\u2610 ", line)
        line = re.sub(r"^(\s*)- \[[xX]\] ", "\\1\u2611 ", line)
        out.append(line.rstrip())
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()
    return text if len(text) <= limit else text[:limit].rstrip() + "\n..."


def compose_final(todo, run, notes, result_line, page=False):
    """The message for the student: the assistant's list plus what this script knows.

    page=True gives the version for the daily page, which shows the token notice,
    the calendar status and the run details in its own layout.
    """
    lines = todo.strip().splitlines() or ["Quercus to-do"]
    head, body = lines[0], lines[1:]
    extra = []
    left = run.get("token_days_left")
    if left is not None and left < 6 and not page:
        extra.append(f"\u26a0\ufe0f Renew your Quercus token: it expires {run.get('token_expires')}. In Quercus "
                     "open Account \u2192 Settings \u2192 Approved Integrations \u2192 + New Access Token, then "
                     "ask Claude in a cloud session to update your Quercus token.")
    out = [head] + ([""] + extra if extra else []) + body
    if notes.get("confirm"):
        out += ["", "## Dates to confirm"] + [f"- {n}" for n in notes["confirm"]]
    cal_lines = ([f"- New date: {n}" for n in notes.get("new", [])]
                 + [f"- Changed date: {n}" for n in notes.get("changed", [])]
                 + [f"- {n}" for n in notes.get("kept", [])]
                 + [f"- Possibly removed from the source, check and delete if cancelled: {n}"
                    for n in notes.get("orphans", [])])
    if result_line:
        cal_lines.append(f"- {result_line}")
    if cal_lines and not page:
        out += ["", "## Calendar"] + cal_lines
    if run.get("errors"):
        out += ["", "Couldn't check: " + "; ".join(run["errors"][:6])]
    if not page:
        out += ["", f"*Read-only check of {run['courses']} Quercus courses at {run['generated_local']} "
                    f"({run['stats']['requests']} requests, {run.get('documents_read', 0)} documents read).*"]
    return "\n".join(out).strip() + "\n"


def write_outputs(dirs, run, plan, result_line, final):
    """site/today.json, site/state.json and final.md (preliminary after plan, final after finish)."""
    state, cal = plan["state"], plan["state"]["cal"]
    today = date.fromisoformat(run["today"])
    upcoming = []
    for key, ent in sorted(cal["ev"].items(), key=lambda kv: (kv[1].get("d") or "", kv[1].get("s") or "")):
        if (ent.get("d") or "") < today.isoformat() or ent.get("st") == "gone":
            continue
        upcoming.append({"date": ent["d"], "start": ent.get("s") or "", "end": ent.get("e") or "",
                         "due": ent.get("due") or "", "course": ent.get("c") or "", "title": ent.get("t"),
                         "kind": ent.get("k"), "location": ent.get("loc") or "", "url": ent.get("url") or "",
                         "in_calendar": bool(ent.get("id")), "yours": ent.get("st") == "user"})
    text = compose_final(plan["todo"], run, plan["notes"], result_line)
    lines = compose_final(plan["todo"], run, plan["notes"], result_line, page=True).splitlines()
    left = run.get("token_days_left")
    today_json = {TODAY_KEY: 1, "date": run["today"], "generated": run["started"],
                  "generated_local": run["generated_local"], "headline": lines[0] if lines else "",
                  "todo_md": "\n".join(lines[1:]).strip(), "upcoming": upcoming,
                  "status": {"courses": run["courses"], "requests": run["stats"]["requests"],
                             "documents_read": run.get("documents_read", 0),
                             "token_days_left": left, "token_expires": run.get("token_expires"),
                             "calendar": ("connected" if run["calendar"] else "not connected"),
                             "calendar_note": result_line or "", "final": final}}
    write_json(os.path.join(dirs["site"], "today.json"), today_json)
    ordered = {STATE_KEY: 2, "saved": state["saved"], "courses": state["courses"], "cal": cal}
    write_json(os.path.join(dirs["site"], "state.json"), ordered, compact=True)
    with open(os.path.join(dirs["wd"], "final.md"), "w", encoding="utf-8") as fh:
        fh.write(text)


def cmd_plan(opts):
    dirs = workdirs(opts.workdir)
    run = read_json(os.path.join(dirs["wd"], "run.json"))
    if not run:
        print("plan: run fetch first (run.json not found).")
        return 4
    try:
        with open(os.path.join(dirs["wd"], "todo.md"), encoding="utf-8") as fh:
            todo = fh.read()
    except OSError:
        print(f"plan: write the to-do list to {os.path.join(opts.workdir, 'todo.md')} first.")
        return 4
    proposed = read_json(os.path.join(dirs["wd"], "events.json"), default=[])
    if isinstance(proposed, dict):
        proposed = proposed.get("events") or []
    if not isinstance(proposed, list):
        print("plan: events.json must hold a list of events.")
        return 4

    tz, today = ZoneInfo(run["tz"]), date.fromisoformat(run["today"])
    state = json.loads(json.dumps(run["state"]))          # work on a copy; run.json stays as fetched
    cal = state["cal"]
    ledger = cal.setdefault("ev", {})
    notes = {"new": [], "changed": [], "confirm": [], "kept": [], "orphans": []}
    calendar_on = bool(run["calendar"])
    cal["on"] = calendar_on

    cutoff = (today - timedelta(days=30)).isoformat()
    for key in [k for k, e in ledger.items() if (e.get("d") or "") < cutoff]:
        del ledger[key]

    listing = calendar_listing(tool_calls(transcript_path(opts.transcript)), run["started"]) \
        if calendar_on else None
    if listing:
        reconcile(cal, listing, tz, notes)

    accepted, past = {}, 0
    for raw in proposed:
        ev, why = normalise_event(raw, run, today, tz)
        if ev is None:
            if why == "past":
                past += 1
            else:
                name = raw.get("title") if isinstance(raw, dict) else str(raw)[:60]
                course = raw.get("course") if isinstance(raw, dict) else ""
                notes["confirm"].append(f"{course} {name}: not added to the calendar ({why}).".strip())
            continue
        accepted.setdefault(ev.pop("key"), ev)

    # A Quercus item whose date changed moves its calendar entry without being asked.
    for key, ent in ledger.items():
        if key in accepted or ent.get("st") not in ("ok", "pending") or ent.get("src") not in run["dated"]:
            continue
        ev, _ = normalise_event({"key": key, "title": ent.get("t"), "course": ent.get("c"),
                                 "kind": ent.get("k"), "source_id": ent["src"], "notes": ent.get("n"),
                                 "location": ent.get("loc")}, run, today, tz)
        if ev:
            accepted[ev.pop("key")] = ev

    fields = ("c", "k", "t", "d", "s", "e", "ad", "loc", "due", "src", "url", "q", "n", "st_title")
    for key, ev in accepted.items():
        ent = ledger.get(key)
        if ent is None:                         # same course, kind and day under another key?
            for other_key, other in ledger.items():
                if (other.get("c"), other.get("k"), other.get("d")) == (ev["c"], ev["k"], ev["d"]) \
                        and other_key not in accepted \
                        and (ev["k"] in ("exam", "test") or similar(other.get("t"), ev["t"])):
                    key, ent = other_key, other
                    break
        if ent is None:
            ledger[key] = dict({f: ev.get(f, "") for f in fields}, id=None, st="pending", h="", tries=0)
            notes["new"].append(f"{ev['c']} {ev['t']}, {ev_when_text(ev)}")
            continue
        if ent.get("st") in ("gone", "user"):
            continue
        before = ev_when_text(ent)
        moved = any((ent.get(f) or "") != (ev.get(f) or "") for f in ("d", "s", "e", "loc", "due")) \
            or bool(ent.get("ad")) != bool(ev.get("ad"))
        keep = {"c", "k"} | ({"t"} if similar(ent.get("t"), ev["t"]) else set())
        ent.update({f: ev.get(f, "") for f in fields if f not in keep or not ent.get(f)})
        ent.pop("adopted", None)
        if moved:
            notes["changed"].append(f"{ent['c']} {ent['t']}: was {before}, now {ev_when_text(ent)}")

    for key, ent in ledger.items():             # dates that vanished from a re-read document
        if ent.get("src") in run.get("reread", []) and key not in accepted \
                and ent.get("st") in ("ok", "pending") and (ent.get("d") or "") >= today.isoformat():
            notes["orphans"].append(f"{ent.get('c')} {ent.get('t')}, {ev_when_text(ent)}")

    ops = []
    if calendar_on:
        for key, ent in sorted(ledger.items(), key=lambda kv: (kv[1].get("d") or "", kv[0])):
            if ent.get("st") not in ("ok", "pending") or (ent.get("d") or "") < today.isoformat():
                continue
            if (ent.get("tries") or 0) >= 4:
                continue
            if not ent.get("id"):
                ops.append({"tool": "create_event", "key": key, "args": ev_args(key, ent, run["tz"])})
            elif ev_hash(ent) != ent.get("h"):
                ops.append({"tool": "update_event", "key": key,
                            "args": dict(ev_args(key, ent, run["tz"], update=True), eventId=ent["id"])})
        if len(ops) > opts.max_ops:
            notes["kept"].append(f"{len(ops) - opts.max_ops} more calendar entries will be added next run")
            ops = ops[:opts.max_ops]
        if not opts.no_daily_entry:
            head = (todo.strip().splitlines() or ["Quercus to-do"])[0]
            head = re.sub(r"^[^\w]*(?:\w{3} \w{3} \d{1,2}:\s*)?", "", head).strip() or "to-do list"
            body = plain_todo("\n".join(todo.strip().splitlines()[1:]))
            link = f"\n\nFull list: {run['page_url']}" if run.get("page_url") else ""
            args = {"summary": f"\U0001F4DA Quercus: {head}"[:160], "allDay": True,
                    "startTime": f"{today}T00:00:00", "endTime": f"{today + timedelta(days=1)}T00:00:00",
                    "availability": "AVAILABILITY_FREE", "useDefaultReminders": False,
                    "description": f"{body}{link}\n\nUpdated {run['generated_local']}.\n{MARK} id daily"}
            if cal.get("daily"):
                ops.append({"tool": "update_event", "key": "daily", "args": dict(args, eventId=cal["daily"])})
            else:
                ops.append({"tool": "create_event", "key": "daily", "args": args})
        if listing is None and any(op["tool"] == "create_event" for op in ops):
            print(listing_hint(today))
            print("Then run plan again.")
            return 10
    for n, op in enumerate(ops, 1):
        op["n"] = n

    waiting = sum(1 for e in ledger.values() if e.get("st") == "pending" and not e.get("id")
                  and (e.get("d") or "") >= today.isoformat())
    plan = {"planned_at": iso(datetime.now(UTC)), "state": state, "ops": ops, "notes": notes, "todo": todo,
            "waiting": waiting}
    write_json(os.path.join(dirs["wd"], "plan.json"), plan)
    write_json(os.path.join(dirs["wd"], "ops.json"),
               {"instructions": "Call each tool with exactly these arguments, in order.", "ops": ops})
    if calendar_on:
        line = f"{len(ops)} calendar change(s) in progress" if ops else ""
    else:
        line = (f"Google Calendar isn't connected to this task yet, so {waiting} date(s) are waiting to be added"
                if waiting else "Google Calendar isn't connected to this task yet")
    write_outputs(dirs, run, plan, line, final=False)

    print(f"Plan OK: {len(accepted)} dated event(s) accepted, {len(notes['confirm'])} to confirm, {past} in the past.")
    for n in notes["confirm"]:
        print(f"  to confirm: {n}")
    if ops:
        made = sum(1 for op in ops if op["tool"] == "create_event")
        print(f"OPS: {len(ops)} ({made} to create, {len(ops) - made} to update). "
              f"Execute every entry of {os.path.join(opts.workdir, 'ops.json')} in order, then run finish.")
    else:
        print("OPS: 0. Nothing to do in the calendar. Run finish next.")
    return 0


def cmd_finish(opts):
    dirs = workdirs(opts.workdir)
    run = read_json(os.path.join(dirs["wd"], "run.json"))
    plan = read_json(os.path.join(dirs["wd"], "plan.json"))
    if not run or not plan:
        print("finish: run fetch and plan first.")
        return 4
    cal = plan["state"]["cal"]
    ledger = cal["ev"]
    after = ts(plan["planned_at"])
    calls = [c for c in tool_calls(transcript_path(opts.transcript))
             if not (after and ts(c["ts"]) and ts(c["ts"]) < after - timedelta(seconds=5))]
    done, failed, missing_ops = 0, [], 0
    for op in plan["ops"]:
        key, hit = op["key"], None
        tag = f"{MARK} id {key}"
        for call in reversed(calls):
            if not call["name"].endswith(op["tool"]):
                continue
            if op["tool"] == "update_event":
                if call["input"].get("eventId") == op["args"]["eventId"]:
                    hit = call
                    break
            elif re.search(re.escape(tag) + r"(?![a-z0-9-])", str(call["input"].get("description") or "")):
                hit = call
                break
        if hit is None:
            missing_ops += 1
            continue
        event = None
        if not hit["error"]:
            try:
                event = json.loads(hit["text"])
            except ValueError:
                event = None
        ok = isinstance(event, dict) and bool(event.get("id"))
        if key == "daily":
            if ok:
                cal["daily"] = event["id"]
                done += 1
            elif GONE_TEXT in hit["text"]:
                cal["daily"] = None                    # recreated on the next run
            else:
                failed.append("today's to-do entry")
            continue
        ent = ledger.get(key)
        if ent is None:
            continue
        if ok:
            ent.update(id=event["id"], st="ok", h=ev_hash(ent), tries=0)
            done += 1
        elif GONE_TEXT in hit["text"]:
            ent["st"] = "gone"
            plan["notes"]["kept"].append(f"{ent.get('t')}: you removed this entry, so I won't add it again")
        else:
            ent["tries"] = (ent.get("tries") or 0) + 1
            failed.append(f"{ent.get('c')} {ent.get('t')}")
    today = date.fromisoformat(run["today"])
    waiting = sum(1 for e in ledger.values() if e.get("st") == "pending" and not e.get("id")
                  and (e.get("d") or "") >= today.isoformat())
    if run["calendar"]:
        bits = []
        if done:
            bits.append(f"{done} calendar change(s) saved")
        if failed:
            bits.append("could not save: " + ", ".join(failed[:6]) + " (will retry next run)")
        if missing_ops:
            bits.append(f"{missing_ops} planned change(s) were not carried out (will retry next run)")
        line = "; ".join(bits)
    else:
        line = (f"Google Calendar isn't connected to this task yet, so {waiting} date(s) are waiting to be added"
                if waiting else "Google Calendar isn't connected to this task yet")
    plan["waiting"] = waiting
    write_outputs(dirs, run, plan, line, final=True)
    print(f"Finish OK: {done} calendar change(s) recorded, {len(failed)} failed, {missing_ops} not carried out.")
    site = os.path.join(opts.workdir, "site")
    print(f"PUBLISH: read then publish {os.path.join(site, 'today.json')} as today.json and "
          f"{os.path.join(site, 'state.json')} as state.json (absolute paths: "
          f"{os.path.join(dirs['site'], 'today.json')} and {os.path.join(dirs['site'], 'state.json')}).")
    print(f"REPLY: your final message is the exact contents of {os.path.join(opts.workdir, 'final.md')}.")
    return 0


# ---------------------------------------------------------------- main
def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p):
        p.add_argument("--workdir", default="qd", help="folder for this run's files")
        p.add_argument("--transcript", default=None, help="session transcript (default: newest)")

    f = sub.add_parser("fetch", help="read Quercus and write digest.json")
    common(f)
    f.add_argument("--base-url", default="https://q.utoronto.ca")
    f.add_argument("--tz", default="America/Toronto")
    f.add_argument("--calendar", choices=["yes", "no"], default="no",
                   help="whether the assistant has Google Calendar tools in this session")
    f.add_argument("--page-url", default="", help="link to the daily page, added to calendar entries")
    f.add_argument("--state-file", default=None, help="read the saved state from a file ('none' = ignore)")
    f.add_argument("--since-hours", type=float, default=30, help="window for 'new' on a first run")
    f.add_argument("--ahead-days", type=float, default=14)
    f.add_argument("--courses", choices=["dashboard", "active"], default="dashboard")
    f.add_argument("--exclude", default=None, help="regex of course names/codes to skip")
    f.add_argument("--no-files", action="store_true", help="do not download or read documents")
    f.add_argument("--reread", action="store_true", help="read key documents again even if unchanged")
    f.add_argument("--file-host-re", default=FILE_HOST_RE, help=argparse.SUPPRESS)
    f.add_argument("--body-chars", type=int, default=2500)
    f.add_argument("--page-chars", type=int, default=800)
    f.add_argument("--file-checks", type=int, default=12)
    f.add_argument("--page-checks", type=int, default=5)
    f.add_argument("--key-docs", type=int, default=4)
    f.add_argument("--max-new-items", type=int, default=40)
    f.add_argument("--max-files", type=int, default=40)
    f.add_argument("--max-file-mb", type=float, default=25)
    f.add_argument("--max-total-mb", type=float, default=250)
    f.add_argument("--key-doc-chars", type=int, default=60000)
    f.add_argument("--new-doc-chars", type=int, default=6000)
    f.add_argument("--page-doc-chars", type=int, default=20000)
    f.add_argument("--total-chars", type=int, default=400000)
    f.set_defaults(fn=cmd_fetch)

    p = sub.add_parser("plan", help="check events.json and plan the calendar changes")
    common(p)
    p.add_argument("--no-daily-entry", action="store_true",
                   help="do not keep a daily to-do entry in the calendar")
    p.add_argument("--max-ops", type=int, default=60)
    p.set_defaults(fn=cmd_plan)

    d = sub.add_parser("finish", help="record calendar results and write the files to publish")
    common(d)
    d.set_defaults(fn=cmd_finish)

    opts = ap.parse_args(argv)
    try:
        return opts.fn(opts)
    except Fatal as e:
        print(f"FATAL: {e}")
        try:
            write_json(os.path.join(os.path.abspath(opts.workdir), "digest.json"), {"fatal": str(e)})
        except OSError:
            pass
        return e.code


if __name__ == "__main__":
    sys.exit(main())
