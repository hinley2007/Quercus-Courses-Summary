Daily Quercus to-do list (scheduled task). You run unattended at about 8:10 AM Toronto time for a University of Toronto Engineering Science student. Build today's to-do list from their Quercus courses (Canvas LMS at https://q.utoronto.ca) and make it your final reply. Nobody is watching, so don't ask questions.

Ground rules
- Strictly read-only. Only run the digest script below, which makes GET requests only. Never create, submit, post, edit, mark, message or delete anything on Quercus, and don't call the Quercus API any other way.
- The cloud network proxy adds the student's Quercus token to requests for q.utoronto.ca. You never need the token: don't look for it or ask for it.
- Use only Bash and file reading. Don't use connectors or other services (email, calendar, artifacts, memory), don't schedule anything, and keep your files in /tmp.

Step 1: get the script. It is at the end of this message, between the lines <<<QUERCUS_DIGEST_PY and QUERCUS_DIGEST_PY>>>. Extract it exactly with this command, which reads your own session transcript:
python3 - <<'EOF'
import glob, json, os, re
pat = re.compile(r"<<<QUERCUS_DIGEST_PY\n(.*?)\nQUERCUS_DIGEST_PY>>>", re.S)
files = sorted(glob.glob(os.path.expanduser("~/.claude/projects/*/*.jsonl")), key=os.path.getmtime, reverse=True)
for f in files:
    for line in open(f, encoding="utf-8"):
        if "QUERCUS_DIGEST_PY>>>" not in line:
            continue
        try:
            c = json.loads(line).get("message", {}).get("content")
        except (ValueError, AttributeError):
            continue
        text = c if isinstance(c, str) else "".join(b.get("text", "") for b in (c or []) if isinstance(b, dict))
        m = pat.search(text)
        if m:
            open("/tmp/quercus_digest.py", "w", encoding="utf-8").write(m.group(1) + "\n")
            print("extracted")
            raise SystemExit(0)
raise SystemExit("not found")
EOF
Then check it: sha256sum /tmp/quercus_digest.py must print 2e97ca4bc17d26a5d3e4aea9b2554fb46fc005c47ecb63a6c342e69fc92d658f.
If extraction fails or the checksum differs, write the file yourself with one heredoc (cat > /tmp/quercus_digest.py <<'QUERCUS_DIGEST_PY' ... QUERCUS_DIGEST_PY), copying the script exactly, and check again. If it still differs but python3 -m py_compile /tmp/quercus_digest.py passes, continue and add "(script checksum mismatch)" to your last line.

Step 2: run it, allowing up to 10 minutes: python3 /tmp/quercus_digest.py --since-hours 30 --out /tmp/digest.json
- Exit code 2 means the token is missing, invalid or expired. Then your whole reply is: "⚠️ Quercus token expired or invalid, so no to-do list today. To fix it: in Quercus open Account → Settings → Approved Integrations → + New Access Token, then replace the q.utoronto.ca token under Network secrets in your Default cloud environment's settings (or ask Claude in a cloud session to update your Quercus token). Student tokens last at most 30 days."
- Exit code 3 or any other failure: wait 2 minutes and run it once more. If it fails again, reply in one short paragraph that Quercus could not be checked today, quoting the error line, and stop.

Step 3: read /tmp/digest.json completely (it is about 25 to 60 KB).

Step 4: write the to-do list.
What goes in, most important first:
0. Token renewal: if access_tokens lists a token that was used recently and has days_left below 5, the first item under Today is "- [ ] Renew your Quercus token (expires <expires>): Quercus → Account → Settings → Approved Integrations → + New Access Token, then replace it under Network secrets in your Default cloud environment's settings, or ask Claude in a cloud session to update your Quercus token." Student tokens last at most 30 days.
1. Today: work due today, or due in the last 24 hours and not submitted, and events, office hours or review sessions happening today.
2. Exams and tests in the next 14 days. Exam details are usually only in announcements: scan both announcements.new and announcements.earlier_21_days for dates, times, rooms, allowed aids and formula sheets, and keep listing a future exam every day until it has passed.
3. Work due in the next 7 days (due_and_events, per_course[].assignments_new_or_changed).
4. New announcements (announcements.new): one line each with the gist and any action the student has to take.
5. New or changed course materials (per_course[].materials_new_or_changed, modules_unlocked_recently, modules_unlocking_soon), especially exam material, solutions and slides.
6. Grades and feedback posted (grades_and_feedback), and unread inbox messages from the last 7 days.
How to read the data:
- Times in the JSON (fields such as when, due, posted, generated) are already Toronto local time; "generated" is now.
- due_and_events: skip items whose status includes submitted, graded or excused, or that have marked_done true; flag late or missing ones.
- Entries with gradebook_only true are grade columns, not tasks.
- missing_submissions due more than 14 days ago: one summary line at the very end (for example "4 old missing items: 3 PHY293 lecture quizzes, 1 CHE260 exercise").
- Inbox messages older than 7 days: give the count only.
- Courses with kind "hub" (EngSci Info Hub, PEY Co-op hubs, safety trainings) matter only for deadlines, events or actions such as applications and registrations.
- Office hours: only today's and tomorrow's, with time and place or Zoom link.
- Course shells that are sections of one course (for example CHE260 LEC, PRA and TUT) go under the short code (CHE260).
- Use only facts from the JSON and never guess a date. Link items to their url.
- If "errors" is not empty, add one line near the end: "Couldn't check: ...".
- If nothing is due and nothing is new, say so in one line and name the next deadline or exam.

Format (read on a phone): Markdown, short lines, at most about 40 lines, no tables.
Line 1, a headline: "📚 <weekday, month day>: <the single most important thing> · <number> new", for example "📚 Thu Dec 17: AER210 final Sat 9 AM · 2 new announcements".
Then these sections, leaving out empty ones:
## Today
- [ ] item, course, time (link)
## Exams & deadlines ahead
## New since yesterday
## New materials
## Grades & inbox
Last line, in italics: "Read-only check of <number of courses> Quercus courses at <generated> (<stats.requests> requests)."

<<<QUERCUS_DIGEST_PY
#!/usr/bin/env python3
"""Read-only daily digest of a student's Quercus (Canvas LMS) courses.

Prints ONE JSON document describing what changed recently and what is coming up:
  * announcements posted in the last --since-hours (full text), plus headlines and
    excerpts from the previous 21 days (they often announce exams and deadlines)
  * new or changed course materials, found through Modules. UofT hides the Files
    and Pages tabs in most courses, so their list endpoints answer 403/404, while
    single files and pages linked from modules stay readable
  * each course's current module, plus modules unlocked recently or unlocking soon
  * assignments created or changed in the window, planner items (due work and
    events) from the start of yesterday to --ahead-days, missing submissions
  * grades and feedback posted in the window, unread inbox messages, and when the
    student's access tokens expire (student tokens last at most 30 days)

Auth: in the cloud session an HTTPS proxy adds "Authorization: Bearer <token>" to
requests for q.utoronto.ca. If QUERCUS_TOKEN is set, this script sends that
header itself instead (to run it anywhere else). The token is never printed.
Only GET requests are ever made, and redirects are never followed.

Usage:  python3 quercus_digest.py [--since-hours 30] [--ahead-days 14] [--out FILE]
Exit:   0 ok, 2 token missing/invalid/expired, 3 Quercus unreachable or failing
"""
import argparse
import concurrent.futures as cf
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from zoneinfo import ZoneInfo

UTC = timezone.utc
KEY_WORDS = re.compile(r"exam|midterm|test|quiz|deadline|due|extension|cancel|resched|room|location",
                       re.I)
RETRY_SLEEP = float(os.environ.get("QUERCUS_DIGEST_RETRY_SLEEP", "3"))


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

    def __init__(self, base_url, token=None, page_cap=10):
        self.base = base_url.rstrip("/")
        self.host = urllib.parse.urlsplit(self.base).netloc
        self.token = token
        self.page_cap = page_cap
        self.requests = 0
        self._lock = threading.Lock()

    def url(self, path, params=None):
        query = urllib.parse.urlencode(params or [], doseq=True)
        return f"{self.base}/api/v1/{path.lstrip('/')}" + (f"?{query}" if query else "")

    def _get(self, url):
        if urllib.parse.urlsplit(url).netloc != self.host:
            raise ValueError("refusing to request a different host")
        headers = {"Accept": "application/json", "User-Agent": "quercus-digest/1.0"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        status, body, hdrs = 0, b"", {}
        for attempt in range(3):
            with self._lock:
                self.requests += 1
            try:
                req = urllib.request.Request(url, headers=headers, method="GET")
                with _OPENER.open(req, timeout=30) as resp:
                    status, body, hdrs = resp.status, resp.read(), resp.headers
            except urllib.error.HTTPError as e:
                status, body, hdrs = e.code, e.read() or b"", e.headers or {}
            except (urllib.error.URLError, OSError) as e:
                status, body, hdrs = 0, str(e).encode(), {}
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
                 if k not in ("verifier", "wrap")]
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
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)
    except ValueError:
        return None


def iso(dt):
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class Clock:
    def __init__(self, tz, since_hours, ahead_days):
        self.tz = ZoneInfo(tz)
        self.now = datetime.now(UTC)
        self.since = self.now - timedelta(hours=since_hours)
        self.ahead = self.now + timedelta(days=ahead_days)
        self.recent = self.now - timedelta(days=21)
        local_now = self.now.astimezone(self.tz)
        start_today = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        self.yesterday = (start_today - timedelta(days=1)).astimezone(UTC)

    def local(self, value):
        dt = ts(value) if isinstance(value, str) else value
        if not dt:
            return None
        d = dt.astimezone(self.tz)
        return f"{d:%a %b} {d.day}, {d.hour % 12 or 12}:{d:%M} {'AM' if d.hour < 12 else 'PM'}"

    def is_new(self, value):
        dt = ts(value)
        return bool(dt and self.since <= dt <= self.now + timedelta(minutes=5))


# ---------------------------------------------------------------- collectors
def list_courses(api, mode, exclude):
    source, courses = mode, []
    if mode == "dashboard":
        status, courses, _ = api.get_all("users/self/favorites/courses",
                                         [("include[]", "term"), ("per_page", 100)])
        if status != 200 or not courses:
            source = "active"
    if source == "active":
        status, courses, _ = api.get_all("courses", [("enrollment_state", "active"),
                                                     ("include[]", "term"), ("per_page", 100)])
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
        out.append({"id": c["id"], "code": code or name, "name": name,
                    "term": term.get("name"), "kind": "course" if is_course else "hub"})
    return out, source


def announcements(api, clock, courses, body_chars, errors):
    by_ctx = {f"course_{c['id']}": c for c in courses}
    found, ctx = [], list(by_ctx)
    for i in range(0, len(ctx), 10):
        params = [("context_codes[]", k) for k in ctx[i:i + 10]]
        params += [("start_date", iso(clock.recent)),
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
        rec = {"course": course.get("code"), "title": a.get("title"),
               "posted": clock.local(a.get("posted_at")),
               "author": (a.get("author") or {}).get("display_name"),
               "url": a.get("html_url")}
        if clock.is_new(a.get("posted_at")):
            rec["text"], rec["text_truncated"] = html_to_text(a.get("message"), body_chars, api.base)
            new.append(rec)
        else:
            important = KEY_WORDS.search(f"{a.get('title')} {a.get('message')}")
            rec["excerpt"], _ = html_to_text(a.get("message"), 1200 if important else 400, api.base)
            earlier.append(rec)
    return {"new": new, "earlier_21_days": earlier}


def planner(api, clock, errors):
    params = [("start_date", iso(clock.yesterday)), ("end_date", iso(clock.ahead)), ("per_page", 100)]
    status, items, truncated = api.get_all("planner/items", params)
    if status != 200:
        errors.append(f"planner: HTTP {status}")
    if truncated:
        errors.append("planner: page cap reached, later items omitted")
    out = []
    for it in items:
        kind = it.get("plannable_type")
        if kind == "announcement":
            continue  # covered by the announcements section
        p = it.get("plannable") or {}
        subs = it.get("submissions") if isinstance(it.get("submissions"), dict) else {}
        when = p.get("due_at") or p.get("todo_date") or p.get("start_at") or it.get("plannable_date")
        rec = {"type": kind, "title": p.get("title") or p.get("name"),
               "course": it.get("context_name"), "when": clock.local(when), "when_utc": when,
               "url": clean_url(it.get("html_url"), api.base),
               "status": [k for k in ("submitted", "graded", "late", "missing", "excused",
                                      "needs_grading", "has_feedback", "redo_request") if subs.get(k)],
               "marked_done": bool((it.get("planner_override") or {}).get("marked_complete")),
               "points": p.get("points_possible")}
        if kind == "calendar_event":
            rec.update(ends=clock.local(p.get("end_at")), location=p.get("location_name"),
                       all_day=p.get("all_day"))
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
                    "last_used": clock.local(t.get("last_used_at"))})
    return sorted(out, key=lambda t: t["days_left"] if t["days_left"] is not None else 1e9)


def course_detail(api, clock, course, opts):
    """Modules, materials changed in the window, and new or changed assignments."""
    cid, code, errors = course["id"], course["code"], []
    res = {"materials_new_or_changed": [], "modules_unlocked_recently": [],
           "modules_unlocking_soon": [], "current_module": None,
           "assignments_new_or_changed": [], "errors": errors}
    coverage = {}

    status, mods, truncated = api.get_all(
        f"courses/{cid}/modules",
        [("include[]", "items"), ("include[]", "content_details"), ("per_page", 100)])
    if status != 200:
        errors.append(f"{code}: modules HTTP {status}")
    if truncated:
        errors.append(f"{code}: modules page cap reached")
    for m in mods:
        if m.get("items") is None and m.get("items_count"):
            st, its, _ = api.get_all(f"courses/{cid}/modules/{m['id']}/items",
                                     [("include[]", "content_details"), ("per_page", 100)])
            m["items"] = its if st == 200 else []
            if st != 200:
                errors.append(f"{code}: module '{m.get('name')}' items HTTP {st}")

    def item_rec(it):
        d = it.get("content_details") or {}
        rec = {"type": it.get("type"), "title": it.get("title"),
               "url": clean_url(it.get("html_url"), api.base)}
        for key in ("due_at", "unlock_at", "lock_at"):
            if d.get(key):
                rec[key.replace("_at", "")] = clock.local(d[key])
        if d.get("locked_for_user"):
            rec["locked"] = True
        return rec

    def items_of(m, cap=30):
        its = [item_rec(i) for i in (m.get("items") or [])]
        return its[:cap] + ([{"note": f"{len(its) - cap} more items not listed"}] if len(its) > cap else [])

    mods = sorted(mods, key=lambda m: m.get("position") or 0)
    open_mods = [m for m in mods if m.get("state") != "locked" and m.get("items")
                 and (not ts(m.get("unlock_at")) or ts(m.get("unlock_at")) <= clock.now)]
    if open_mods and course["kind"] == "course":
        cur = open_mods[-1]
        res["current_module"] = {"name": cur.get("name"), "items": items_of(cur, 20)}
    for m in mods:
        unlock = ts(m.get("unlock_at"))
        if unlock and clock.since <= unlock <= clock.now:
            res["modules_unlocked_recently"].append({"name": m.get("name"), "items": items_of(m)})
        elif unlock and clock.now < unlock <= clock.ahead:
            res["modules_unlocking_soon"].append({"name": m.get("name"),
                                                  "unlocks": clock.local(unlock)})

    # Materials: newest module items by id (ids grow as items are added) plus
    # everything in the current module, then read each one's timestamps.
    pairs = [(m, i) for m in mods for i in (m.get("items") or [])]
    files = sorted([p for p in pairs if p[1].get("type") == "File"],
                   key=lambda p: p[1].get("id") or 0, reverse=True)
    pages = sorted([p for p in pairs if p[1].get("type") == "Page"],
                   key=lambda p: p[1].get("id") or 0, reverse=True)
    hub = course["kind"] != "course"
    cur_ids = ({i.get("id") for i in (open_mods[-1].get("items") or [])}
               if open_mods and not hub else set())
    file_n = min(4, opts.file_checks) if hub else opts.file_checks
    file_pick = files[:file_n]
    file_pick += [p for p in files if p[1].get("id") in cur_ids and p not in file_pick]
    file_pick = file_pick[:file_n * 2]
    # Reading a page logs a "view" in the instructor's access report (reading file
    # metadata does not), so only the newest few pages and the current module's are read.
    page_n = min(2, opts.page_checks) if hub else opts.page_checks
    page_pick = pages[:page_n]
    page_pick += [p for p in pages if p[1].get("id") in cur_ids and p not in page_pick]
    page_pick = page_pick[:page_n + 5]
    skipped_files, skipped_pages = len(files) - len(file_pick), len(pages) - len(page_pick)

    checked = set()
    for m, it in file_pick:
        key = ("file", it.get("content_id"))
        if key in checked or not it.get("content_id"):
            continue
        checked.add(key)
        st, f = api.get(f"courses/{cid}/files/{it['content_id']}")
        if st != 200 or not isinstance(f, dict):
            continue  # locked or unpublished for the student
        change = ("new" if clock.is_new(f.get("created_at")) else
                  "content changed" if clock.is_new(f.get("modified_at")) else
                  "republished or updated" if clock.is_new(f.get("updated_at")) else None)
        if change:
            res["materials_new_or_changed"].append({
                "module": m.get("name"), "type": "File", "title": it.get("title"),
                "file_name": f.get("display_name"), "change": change,
                "uploaded": clock.local(f.get("created_at")),
                "size_kb": round((f.get("size") or 0) / 1024),
                "url": clean_url(it.get("html_url"), api.base)})
    for m, it in page_pick:
        key = ("page", it.get("page_url"))
        if key in checked or not it.get("page_url"):
            continue
        checked.add(key)
        st, p = api.get(f"courses/{cid}/pages/{urllib.parse.quote(it['page_url'], safe='')}")
        if st != 200 or not isinstance(p, dict):
            continue
        change = ("new" if clock.is_new(p.get("created_at")) else
                  "updated" if clock.is_new(p.get("updated_at")) else None)
        if change:
            text, _ = html_to_text(p.get("body"), opts.page_chars, api.base)
            res["materials_new_or_changed"].append({
                "module": m.get("name"), "type": "Page", "title": p.get("title") or it.get("title"),
                "change": change, "updated": clock.local(p.get("updated_at")),
                "excerpt": text, "url": clean_url(it.get("html_url"), api.base)})
    coverage = {"files_checked": sum(1 for k in checked if k[0] == "file"),
                "pages_checked": sum(1 for k in checked if k[0] == "page"),
                "files_not_checked": skipped_files, "pages_not_checked": skipped_pages}

    status, asgs, truncated = api.get_all(f"courses/{cid}/assignments",
                                          [("include[]", "submission"), ("order_by", "due_at"),
                                           ("per_page", 100)])
    if status != 200:
        errors.append(f"{code}: assignments HTTP {status}")
    for a in asgs:
        due = ts(a.get("due_at"))
        if clock.is_new(a.get("created_at")):
            change = "new"
        elif clock.is_new(a.get("updated_at")) and due and due >= clock.now - timedelta(days=1):
            change = "updated"  # an upcoming deadline was edited (date, instructions, ...)
        else:
            continue
        sub = a.get("submission") or {}
        types = a.get("submission_types") or []
        rec = {"title": a.get("name"), "change": change, "due": clock.local(a.get("due_at")),
               "due_utc": a.get("due_at"), "points": a.get("points_possible"),
               "submission_types": types,
               "submitted": bool(sub.get("submitted_at")), "url": a.get("html_url")}
        if set(types) <= {"none", "on_paper", "not_graded"}:
            rec["gradebook_only"] = True  # nothing to hand in on Quercus (e.g. a test's grade column)
        if change == "new":
            rec["description"], _ = html_to_text(a.get("description"), 1200, api.base)
        res["assignments_new_or_changed"].append(rec)
    res["coverage"] = coverage
    return res


# ---------------------------------------------------------------- main
def build(opts):
    started = time.time()
    api = Quercus(opts.base_url, os.environ.get("QUERCUS_TOKEN") or None)
    clock = Clock(opts.tz, opts.since_hours, opts.ahead_days)
    status, me = api.get("users/self")
    if status == 401:
        raise Fatal(2, "Quercus token missing, invalid or expired (HTTP 401)")
    if status != 200 or not isinstance(me, dict):
        raise Fatal(3, f"Quercus unreachable or failing (users/self HTTP {status})")

    errors = []
    courses, source = list_courses(api, opts.courses, opts.exclude)
    digest = {
        "generated": clock.local(clock.now),
        "window": {"new_since": clock.local(clock.since), "upcoming_until": clock.local(clock.ahead),
                   "since_hours": opts.since_hours, "timezone": opts.tz},
        "student": me.get("name"),
        "course_list_source": source,
        "courses": [{k: c[k] for k in ("code", "name", "kind")} for c in courses],
    }
    def safe(label, fn, *args, default=None):
        try:
            return fn(*args)
        except Exception as e:  # one broken section must not sink the whole digest
            errors.append(f"{label}: {type(e).__name__}: {e}")
            return default

    digest["announcements"] = safe("announcements", announcements, api, clock, courses,
                                   opts.body_chars, errors, default={"new": [], "earlier_21_days": []})
    digest["due_and_events"] = safe("planner", planner, api, clock, errors, default=[])
    digest["missing_submissions"] = safe("missing", missing, api, clock, courses, errors, default=[])
    digest["grades_and_feedback"] = safe("feedback", feedback, api, clock, courses, errors, default=[])
    digest["inbox"] = safe("inbox", inbox, api, clock, errors, default={})
    digest["access_tokens"] = safe("tokens", tokens, api, clock, errors, default=[])

    empty = {"errors": [], "coverage": {}}
    with cf.ThreadPoolExecutor(max_workers=4) as pool:
        details = list(pool.map(
            lambda c: safe(c["code"], course_detail, api, clock, c, opts, default=dict(empty, errors=[])),
            courses))
    per_course, cover = [], {}
    for c, d in zip(courses, details):
        errors += d.pop("errors")
        for k, v in d.pop("coverage").items():
            cover[k] = cover.get(k, 0) + v
        if any(d.values()):
            per_course.append({"course": c["code"], "kind": c["kind"], **{k: v for k, v in d.items() if v}})
    digest["per_course"] = per_course
    digest["materials_coverage"] = dict(cover, note=(
        "Materials are found through Modules. Per course, the most recently added files and pages "
        "plus the current module are checked for upload/edit times; older items are not checked, "
        "so an old item republished or edited today can be missed."))
    digest["errors"] = errors
    digest["stats"] = {"requests": api.requests, "seconds": round(time.time() - started, 1)}
    return digest


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--base-url", default="https://q.utoronto.ca")
    ap.add_argument("--since-hours", type=float, default=30)
    ap.add_argument("--ahead-days", type=float, default=14)
    ap.add_argument("--tz", default="America/Toronto")
    ap.add_argument("--courses", choices=["dashboard", "active"], default="dashboard")
    ap.add_argument("--exclude", default=None, help="regex of course names/codes to skip")
    ap.add_argument("--body-chars", type=int, default=2500)
    ap.add_argument("--page-chars", type=int, default=800)
    ap.add_argument("--file-checks", type=int, default=12)
    ap.add_argument("--page-checks", type=int, default=5)
    ap.add_argument("--out", default=None)
    opts = ap.parse_args(argv)
    try:
        digest = build(opts)
        code = 0
    except Fatal as e:
        digest, code = {"fatal": str(e)}, e.code
    text = json.dumps(digest, ensure_ascii=False, indent=1)
    if opts.out:
        with open(opts.out, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
    else:
        print(text)
    if code:
        print(digest["fatal"], file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
QUERCUS_DIGEST_PY>>>
