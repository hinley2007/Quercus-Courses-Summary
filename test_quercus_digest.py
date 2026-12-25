#!/usr/bin/env python3
"""Offline tests for quercus_digest.py (version 2) against a local mock of Canvas.

Run: python3 test_quercus_digest.py

Nothing here touches the network, a real calendar or a real token. The mock serves
course files the way Quercus does (a short-lived link on one host that redirects to
a second one), and calendar tool results are simulated by writing a fake session
transcript, which is where the real script reads them from.
"""
import argparse
import time
import io
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.parse
import zipfile
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "quercus_digest.py")
sys.path.insert(0, HERE)
import quercus_digest as q  # noqa: E402

TOKEN = "dummy-secret-value"
SECRETS = [TOKEN, "DLSECRET", "CDNSECRET", "VERIFSECRET"]
NOW = datetime.now(timezone.utc)
TODAY = NOW.astimezone(q.ZoneInfo("America/Toronto")).date()
MID, MID2, QUIZ, PAST = (TODAY + timedelta(days=d) for d in (60, 67, 30, -3))


def at(**delta):
    return (NOW + timedelta(**delta)).strftime("%Y-%m-%dT%H:%M:%SZ")


def long_date(d):
    return f"{d:%A}, {d:%B} {d.day}, {d.year}"


MID_LINE = f"Midterm Test: {long_date(MID)}, 6:10 pm - 8:00 pm in EX100"
MID2_LINE = f"Midterm Test: {long_date(MID2)}, 6:10 pm - 8:00 pm in EX200"
QUIZ_LINE = f"Quiz 1: {long_date(QUIZ)}, in tutorial"
PAST_LINE = f"Orientation quiz: {long_date(PAST)}"


def make_pdf(lines):
    """A minimal one-page PDF with real text, readable by pdftotext and pypdf."""
    esc = lambda s: s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    content = "BT /F1 11 Tf 50 760 Td 14 TL " + " ".join(f"({esc(l)}) Tj T*" for l in lines) + " ET"
    objs = ["<< /Type /Catalog /Pages 2 0 R >>",
            "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
            "/Resources << /Font << /F1 5 0 R >> >> >>",
            f"<< /Length {len(content)} >>\nstream\n{content}\nendstream",
            "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offsets = b"%PDF-1.4\n", []
    for i, obj in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n{obj}\nendobj\n".encode("latin-1")
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n".encode() + b"0000000000 65535 f \n"
    out += b"".join(f"{off:010d} 00000 n \n".encode() for off in offsets)
    return out + f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()


def make_docx(paragraphs):
    body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", f'<?xml version="1.0"?><w:document><w:body>{body}</w:body></w:document>')
    return buf.getvalue()


def make_pptx(slides):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for n, text in enumerate(slides, 1):
            z.writestr(f"ppt/slides/slide{n}.xml", f"<p:sld><a:p><a:r><a:t>{text}</a:t></a:r></a:p></p:sld>")
    return buf.getvalue()


FILES = {
    100: ("Course Syllabus.pdf", "application/pdf", -40 * 24,
          make_pdf(["ABC101 Syllabus", MID_LINE, QUIZ_LINE, PAST_LINE, "Students may bring one aid sheet."])),
    150: ("Course Syllabus.pdf", "application/pdf", -1,
          make_pdf(["ABC101 Syllabus (revised)", MID2_LINE, QUIZ_LINE])),
    102: ("Lecture 1 slides.pdf", "application/pdf", -30 * 24, make_pdf(["Lecture 1", "Vectors"])),
    103: ("Problem Set 1.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
          0, make_docx(["Problem Set 1", "Hand in problems 1 to 5 on Quercus."])),
    105: ("Course_Outline.pdf", "application/pdf", -5, make_pdf(["Outline"])),
    300: ("Exam Information.pdf", "application/pdf", -20 * 24, make_pdf(["Final exam information", "Room TBA"])),
    104: ("Scan.pdf", "application/pdf", -2, make_pdf([])),
}


class State:
    mode = "ok"
    scenario = "A"
    non_get = []
    auth = {}            # path prefix -> set of Authorization header values seen
    throttled_once = False


def modules(base):
    item = lambda iid, typ, title, **kw: dict({"id": iid, "type": typ, "title": title,
                                               "html_url": f"{base}/courses/10/modules/items/{iid}"}, **kw)
    week1 = [item(1000, "File", "Course Syllabus.pdf", content_id=100 if State.scenario == "A" else 150),
             item(1001, "Page", "Lab Schedule", page_url="lab-schedule"),
             item(1002, "File", "Lecture 1 slides.pdf", content_id=102)]
    out = [{"id": 1, "name": "Week 1", "position": 1, "state": "unlocked", "items_count": 3, "items": week1}]
    if State.scenario == "B":
        out.append({"id": 2, "name": "Week 2", "position": 2, "state": "unlocked", "items_count": 4, "items": [
            item(1003, "File", "Problem Set 1.docx", content_id=103),
            item(1004, "File", "Lecture 1 slides (again).pdf", content_id=102),   # an old file re-added
            item(1005, "Assignment", "PS1", content_id=7, content_details={"due_at": at(days=3)}),
            item(1006, "File", "Scan.pdf", content_id=104)]})
    return out


def routes(path, qs, base):
    """Return (status, body, extra_headers) for a GET."""
    if path == "/api/v1/users/self":
        if State.mode == "401":
            return 401, {"errors": [{"message": "Invalid access token."}]}, {}
        if State.mode == "500":
            return 500, {"errors": [{"message": "boom"}]}, {}
        return 200, {"id": 1, "name": "Test Student"}, {}
    if path == "/api/v1/users/self/favorites/courses" and State.mode == "fav503":
        return 503, {"errors": [{"message": "try later"}]}, {}
    if path == "/api/v1/courses":
        return 200, [{"id": 10, "name": "ABC101H1 S LEC0101 20271:Intro", "course_code": "ABC101H1 S LEC0101",
                      "term": {"name": "2027 Winter"}, "default_view": "modules", "syllabus_body": ""},
                     {"id": 20, "name": "Student Hub", "course_code": "HUB", "term": {"name": "Default Term"}},
                     {"id": 40, "name": "Dropped course", "course_code": "OLD000H1 F", "term": {"name": "2026 Fall"}}], {}
    if path == "/api/v1/users/self/favorites/courses":
        return 200, [
            {"id": 10, "name": "ABC101H1 S LEC0101 20271:Intro", "course_code": "ABC101H1 S LEC0101",
             "term": {"name": "2027 Winter"}, "default_view": "modules",
             "syllabus_body": '<p>See the <a href="/courses/10/files/300/download?verifier=VERIFSECRET&amp;wrap=1">'
                              "exam information</a>.</p>"},
            {"id": 20, "name": "Student Hub", "course_code": "HUB", "term": {"name": "Default Term"}},
            {"id": 30, "access_restricted_by_date": True},
        ], {}
    if path == "/api/v1/announcements" and State.mode == "ann500":
        return 500, {"errors": [{"message": "boom"}]}, {}
    if path == "/api/v1/announcements":
        if qs.get("page") == ["2"]:
            return 200, [{"id": 2, "title": "Old exam info", "context_code": "course_10",
                          "posted_at": at(days=-5), "author": {},
                          "message": "<p>The final exam is in room EX100.</p>",
                          "html_url": base + "/courses/10/discussion_topics/2"}], {}
        nxt = base + "/api/v1/announcements?" + urllib.parse.urlencode(
            [("context_codes[]", "course_10"), ("context_codes[]", "course_20"), ("page", "2")])
        return 200, [{"id": 1, "title": "Welcome", "context_code": "course_10",
                      "posted_at": at(hours=-2), "author": {"display_name": "Prof X"},
                      "message": '<p>Hello&nbsp;class</p><ul><li>Read <a href="/courses/10/files/5?verifier=VERIFSECRET&amp;wrap=1">chapter 1</a></li></ul><script>x()</script>',
                      "html_url": base + "/courses/10/discussion_topics/1"}], \
            {"Link": f'<{nxt}>; rel="next"'}
    if path == "/api/v1/planner/items":
        if not State.throttled_once:
            State.throttled_once = True
            return 403, "403 Forbidden (Rate Limit Exceeded)", {}
        return 200, [
            {"plannable_type": "assignment", "plannable_id": 7, "context_name": "ABC101",
             "plannable_date": at(days=3),
             "plannable": {"title": "PS1", "due_at": at(days=3), "points_possible": 10},
             "submissions": {"submitted": False}, "html_url": "/courses/10/assignments/7"},
            {"plannable_type": "calendar_event", "plannable_id": 55, "context_name": "ABC101",
             "plannable_date": at(days=2),
             "plannable": {"title": "Review session", "start_at": at(days=2), "end_at": at(days=2, hours=2),
                           "location_name": "BA1130"}, "submissions": False, "html_url": "/calendar"},
            {"plannable_type": "announcement", "plannable": {"title": "Welcome"}, "submissions": False},
        ], {}
    if path == "/api/v1/users/self/missing_submissions":
        return 200, [{"name": "Quiz 0", "course_id": 10, "due_at": at(days=-30),
                      "points_possible": 1, "html_url": base + "/courses/10/assignments/1"}], {}
    if path == "/api/v1/users/self/activity_stream":
        return 200, [{"type": "Submission", "course_id": 10, "updated_at": at(hours=-1), "grade": "8",
                      "score": 8.0, "assignment": {"name": "PS0", "points_possible": 10},
                      "submission_comments": [{"author_name": "TA", "comment": "Nice"}],
                      "html_url": base + "/courses/10/assignments/6/submissions/1"}], {}
    if path == "/api/v1/users/self/user_generated_tokens":
        return 200, [{"purpose": "digest", "expires_at": at(days=3, hours=1), "last_used_at": at(minutes=-1),
                      "workflow_state": "active"},
                     {"purpose": "old", "expires_at": at(days=-1), "workflow_state": "deleted"}], {}
    if path == "/api/v1/conversations/unread_count":
        return 200, {"unread_count": "1"}, {}
    if path == "/api/v1/conversations":
        return 200, [{"subject": "Hi", "context_name": "ABC101", "last_message_at": at(hours=-3),
                      "last_message": "See you"}], {}
    if path == "/api/v1/courses/10/modules":
        if State.mode == "nomod":
            return 403, {"status": "unauthorized"}, {}
        if State.mode == "modhtml":
            return 200, "<html><body>Scheduled maintenance</body></html>", {}
        return 200, modules(base), {}
    if path.startswith("/api/v1/courses/10/files/"):
        fid = int(path.rsplit("/", 1)[1])
        if fid not in FILES:
            return 404, {"errors": [{"message": "not found"}]}, {}
        name, ctype, hours, data = FILES[fid]
        return 200, {"id": fid, "display_name": name, "filename": name, "content-type": ctype,
                     "size": len(data), "created_at": at(hours=hours), "modified_at": at(hours=hours),
                     "updated_at": at(hours=hours), "locked_for_user": False,
                     "url": f"{base}/files/{fid}/download?download_frd=1&verifier=VERIFSECRET"}, {}
    if path.startswith("/api/v1/files/") and path.endswith("/public_url"):
        fid = int(path.split("/")[4])
        return 200, {"public_url": f"{base}/dl/{fid}?token=DLSECRET"}, {}
    if path.startswith("/dl/"):
        return 302, "", {"Location": f"/cdn/{path.rsplit('/', 1)[1]}?sig=CDNSECRET"}
    if path.startswith("/cdn/"):
        data = FILES[int(path.rsplit("/", 1)[1])][3]
        if path == "/cdn/105":                      # the connection drops before the whole file arrives
            return 200, data[:20], {"Content-Length": str(len(data))}
        return 200, data, {}
    if path == "/api/v1/courses/10/pages/lab-schedule":
        return 200, {"title": "Lab Schedule", "created_at": at(days=-20),
                     "updated_at": at(days=-20) if State.scenario == "A" else at(minutes=-30),
                     "body": "<h2>Labs</h2><p>Lab 1 runs in week 3" +
                             (" (room changed to MY380)" if State.scenario == "B" else "") + "</p>"}, {}
    if path == "/api/v1/courses/10/assignments" and State.mode == "asg500":
        return 500, {"errors": [{"message": "boom"}]}, {}
    if path == "/api/v1/courses/10/assignments":
        return 200, [
            {"id": 7, "name": "PS1", "created_at": at(hours=-1), "updated_at": at(hours=-1), "due_at": at(days=3),
             "submission_types": ["online_upload"], "description": "<p>Do problems 1-3</p>",
             "html_url": base + "/courses/10/assignments/7"},
            {"id": 8, "name": "Midterm (grades)", "created_at": at(hours=-1), "updated_at": at(hours=-1),
             "due_at": None, "submission_types": ["none"], "html_url": base + "/courses/10/assignments/8"},
        ], {}
    if path == "/api/v1/courses/20/modules":
        return 403, {"status": "unauthorized"}, {}
    if path == "/api/v1/courses/20/assignments":
        return 200, [], {}
    return 404, {"errors": [{"message": f"no mock for {path}"}]}, {}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        parts = urllib.parse.urlsplit(self.path)
        kind = "api" if parts.path.startswith("/api/") else "file"
        State.auth.setdefault(kind, set()).add(self.headers.get("Authorization"))
        base = f"http://{self.headers['Host']}"
        status, body, headers = routes(parts.path, urllib.parse.parse_qs(parts.query), base)
        data = body if isinstance(body, bytes) else (body if isinstance(body, str) else json.dumps(body)).encode()
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        if "Content-Length" not in headers:
            self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _reject(self):
        State.non_get.append((self.command, self.path))
        self.send_response(405)
        self.end_headers()

    do_POST = do_PUT = do_DELETE = do_PATCH = _reject


def transcript_event(blocks, role, late=0):
    stamp = (datetime.now(timezone.utc) + timedelta(seconds=late)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    return json.dumps({"type": role, "timestamp": stamp, "message": {"role": role, "content": blocks}})


def tool_call(tid, name, args, result, error=False, late=0):
    """A finished tool call as the session transcript records it (late: seconds after now)."""
    res = {"type": "tool_result", "tool_use_id": tid, "content": result}
    if error:
        res["is_error"] = True
    return [transcript_event([{"type": "tool_use", "id": tid, "name": name, "input": args}], "assistant", late),
            transcript_event([res], "user", late)]


def at_local(day, hhmm):
    """A calendar time on that day in Toronto, with the offset that applies then."""
    hour, minute = map(int, hhmm.split(":"))
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=q.ZoneInfo("America/Toronto")).isoformat()


class Run:
    """Runs the script against the mock with its own work folder and fake transcript."""

    def __init__(self, port):
        self.tmp = tempfile.mkdtemp(prefix="qdtest-")
        self.wd = os.path.join(self.tmp, "qd")
        self.transcript = os.path.join(self.tmp, "session.jsonl")
        open(self.transcript, "w").close()
        self.port = port

    def say(self, lines):
        with open(self.transcript, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")

    def cmd(self, *args, token=TOKEN):
        env = dict(os.environ, QUERCUS_DIGEST_RETRY_SLEEP="0.05", NO_PROXY="127.0.0.1,localhost",
                   no_proxy="127.0.0.1,localhost")
        env.pop("QUERCUS_TOKEN", None)
        if token:
            env["QUERCUS_TOKEN"] = token
        return subprocess.run([sys.executable, SCRIPT, *args, "--workdir", self.wd,
                               "--transcript", self.transcript],
                              capture_output=True, text=True, env=env, timeout=180)

    def fetch(self, *extra, **kw):
        return self.cmd("fetch", "--base-url", f"http://127.0.0.1:{self.port}",
                        "--file-host-re", r"^127\.0\.0\.1$", *extra, **kw)

    def read(self, name):
        with open(os.path.join(self.wd, name), encoding="utf-8") as fh:
            return fh.read()

    def write(self, name, text):
        with open(os.path.join(self.wd, name), "w", encoding="utf-8") as fh:
            fh.write(text)

    def write_state(self, text):
        self.state_path = os.path.join(self.tmp, "given-state.json")
        with open(self.state_path, "w", encoding="utf-8") as fh:
            fh.write(text)

    def everything(self):
        out = []
        for root, _, names in os.walk(self.wd):
            if os.path.basename(root) == "files":
                continue                      # the downloaded documents themselves
            for name in names:
                with open(os.path.join(root, name), encoding="utf-8", errors="replace") as fh:
                    out.append(fh.read())
        return "\n".join(out)


def main():
    failures = []

    def check(cond, msg):
        print(("PASS " if cond else "FAIL ") + msg)
        if not cond:
            failures.append(msg)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_port

    # ---------------------------------------------------------------- unit checks
    ids = [5, 9, 1000000, 9, 12345678]
    check(q.dec_ids(q.enc_ids(ids)) == set(ids) and q.dec_ids("") == set() and q.dec_ids("zz.!!") == set(),
          "id lists survive encoding; damaged text decodes to nothing")
    check(q.quote_in_text("Midterm Test:  Thursday, Feb 25", "x\nMidterm   Test: Thursday,\nFeb 25, 6 pm")
          and not q.quote_in_text("Midterm Test: Friday", "Midterm Test: Thursday"), "quote matching ignores spacing only")
    check(q.months_in("Oct. 22 and 3 December; students may bring 1 sheet") == {10, 12}
          and q.months_in("you may bring 2 pens") == set(), "months need a day number beside them")
    check(q.parse_hhmm("9:05") == "09:05" and q.parse_hhmm("25:00") is None and q.parse_hhmm("6 pm") is None,
          "times must be HH:MM")
    check(q.similar("Midterm Test 1", "Midterm 1") and not q.similar("Lab 3 report", "Problem Set 5"),
          "title similarity")
    check(q.clean_url("/files/5?verifier=S&wrap=1&x=1", "https://h") == "https://h/files/5?x=1", "secrets stripped from URLs")
    check(q.extract_docx(_tmp(make_docx(["Alpha", "Beta"]), ".docx")).split() == ["Alpha", "Beta"]
          and "slide 2" in q.extract_pptx(_tmp(make_pptx(["One", "Two"]), ".pptx")), "Word and PowerPoint text")
    text, pages = q.extract_pdf(_tmp(make_pdf(["Hello PDF", MID_LINE]), ".pdf"))
    check("Hello PDF" in text and MID_LINE in " ".join(text.split()), "PDF text extraction")
    keys = ["Course_Outline.pdf", "ABC101_Outline_F26.pdf", "Important_Dates.pdf", "Midterm 1 Information.pdf",
            "Term Test 1 Logistics.pdf", "CourseOutline.pdf", "CHE 260 Lecture Schedule - Final 2026.pdf"]
    not_keys = ["Lecture_3_notes.pdf", "Midterm_1_Solutions.pdf", "Week 4 slides.pptx", "Past_Exam_Schedule.pdf",
                "Lecture 12 - Scheduling algorithms.pdf", "Quiz 3.pdf"]
    check(all(q.is_key_title(t) for t in keys) and not any(q.is_key_title(t) for t in not_keys),
          "syllabus-type titles are recognised, with underscores and numbers")
    D = q.date.fromisoformat
    dates = [("Term Test 1: Thursday February 25, 9-11 am", "2027-02-25", True),
             ("Term Test 1: Thursday February 25, 9-11 am", "2027-02-09", False),
             ("Term Test 1: Thursday February 25, 9-11 am", "2027-02-11", False),
             ("Reading week Feb 15-19; Term Test 2 on March 3 (Week 9)", "2027-03-03", True),
             ("Reading week Feb 15-19; Term Test 2 on March 3 (Week 9)", "2027-03-09", False),
             ("Reading week Feb 15-19; Term Test 2 on March 3 (Week 9)", "2027-02-03", False),
             ("Final assessment (last offering): February 25, 2026", "2027-02-25", False),
             ("Quiz dates: 02/25 and 2027-03-11 at 6:10pm", "2027-03-11", True),
             ("Quiz dates: 02/25 and 2027-03-11 at 6:10pm", "2027-06-25", False),
             ("Quizzes: Jan 14, 28, Feb 11 and Mar 4", "2027-01-28", True),
             ("Quizzes: Jan 14, 28, Feb 11 and Mar 4", "2027-02-28", False),
             ("Lab report: due Thursday the 25th", "2027-02-25", True),
             ("Lab report: due Thursday the 25th", "2027-04-25", False),
             ("Students may 5 times resubmit; due Oct 5", "2027-05-05", False),
             ("Midterm on 25 February 2027 (Thurs.)", "2027-02-25", True),
             ("25", "2027-02-25", False)]
    dates += [("Midterm Test: Feb 25 - 6:10 pm to 8:00 pm, EX100", "2027-02-25", True),
              ("Midterm: Thursday, February 25 \u2013 6:10 pm to 8:00 pm in EX100", "2027-02-25", True),
              ("Lab 2 report due March 12 \u2014 11:59 PM", "2027-03-12", True),
              ("Final Exam 04/20/2027 9:00 am EX200", "2027-04-20", True), ("Final Exam 4/20/27 9:00 am", "2027-04-20", True),
              ("Final Exam 04/20/2026 9:00 am", "2027-04-20", False),
              ("Problem Set 3 due 12-Mar", "2027-03-12", True), ("Readings Feb 26-Mar 12", "2027-03-26", False),
              ("Essay 1 (2000 words) due March 12", "2027-03-12", True), ("Quiz 3: March 12, room MS 2040", "2027-03-12", True),
              ("Final exam (2026-27 timetable): April 20", "2027-04-20", True),
              ("Winter 2025 schedule: Midterm Feb 25", "2027-02-25", False),
              ("Quizzes: Feb 4, 11, and 18", "2027-02-18", True), ("Report for Monday's lab is due March 12", "2027-03-12", True),
              ("FINAL REPORT DUE MAY 5", "2027-05-05", True),
              ("Thursday February 25, 9-11", "2027-02-11", False), ("Feb 25, 2 hours, EX100", "2027-02-02", False),
              ("Quiz: Jan 14, 10% of the grade", "2027-01-10", False), ("Midterm (25%), Week 7", "2027-02-25", False),
              ("Week 7 (Feb 22-26): Term Test 1 on Thursday", "2027-02-25", True),
              ("Week 7 (Feb 22-26): Term Test 1 on Thursday", "2027-02-24", False),
              ("Week 7 (Feb 22-26): Term Test 1", "2027-02-24", False),
              ("Due 10/11", "2027-10-11", False), ("Due Monday 10/11", "2027-10-11", True), ("Due 2/25", "2027-02-25", True),
              ("Lab 4 (kit #2048) due March 12", "2027-03-12", True), ("Lab 4 (see the 2025 handout) due March 12", "2027-03-12", False)]
    wrong = [(quote, d) for quote, d, ok in dates if (q.date_problem(D(d), quote) is None) != ok]
    check(not wrong, f"a date must be stated by its own wording: {wrong}")
    check(q.date_problem(D("2027-02-25"), "Midterm (25%), Week 7", "thu") is not None
          and q.date_problem(D("2027-02-25"), "Thu 25 | Midterm | EX100", "thu") is None
          and q.date_check(D("2027-02-25"), "Thu 25 | Midterm | EX100", "thu")[1] == "no-month",
          "a row without a month needs its day to stand alone")
    table = "Winter schedule\nFebruary\nThu 18 | Quiz 2\nThu 25 | Midterm | EX100\nMarch\nThu 4 | Quiz 3\nThu 25 | Lab test"
    check(q.month_above("Thu 25 | Midterm | EX100", table, 2) and not q.month_above("Thu 25 | Midterm | EX100", table, 3)
          and q.month_above("Thu 25 | Lab test", table, 3) and q.month_above("Thu 25 | Midterm", "no month here Thu 25 | Midterm", 3),
          "a row without a month is tied to the month heading above it")
    check([q.weekday3(w) for w in ("Thursday", "Thurs.", "Th", "R", "TH", "Tu", "T", "MWF", "", "Sat")]
          == ["thu", "thu", "thu", "thu", "thu", "tue", "", "", "", "sat"], "weekday short forms are understood, unclear ones ignored")
    check(q.clean_url("http://localhost:[port]/", "https://h") == "" and q.html_to_text('<a href="https://[insert link here]">x</a> y', 99, "https://h") == ("x y", False)
          and q.clean_url("/f?Verifier=S&x=1", "https://h") == "https://h/f?x=1", "a link that cannot be parsed never stops the run")
    evening = "Evening test: Feb 25, 6:10-8:00 pm in BA 1130"
    times = [("18:10", "20:00", evening, True), ("06:10", "08:00", evening, False), ("20:00", None, evening, False),
             ("13:00", "15:00", evening, False), ("09:00", "11:00", "Thursday February 25, 9-11 am", True),
             ("14:00", None, "Presentation Mar 3 at 14:00", True), ("11:00", "13:00", "Lab test 11 am - 1 pm", True),
             ("17:00", None, "due March 12, 5pm", True),
             ("11:00", "13:00", "Term Test 1: Thursday, February 11, 11-1 pm, EX100", True),
             ("10:00", "12:00", "Lab test: Feb 11, 10-12 pm", True), ("22:00", None, "Lab test: Feb 11, 10-12 pm", False),
             ("18:00", "20:00", "Midterm: Feb 25, 6 until 8 pm", True),
             ("09:00", "11:00", "Lab 2: Feb 9, 9:00-11:00; report due 11:59 pm the same day", True),
             ("14:00", None, "Test 2 - Thursday Feb 25, 6:10 pm", False), ("18:10", None, "Test 2 - Thursday Feb 25, 6:10 pm", True),
             ("13:00", None, "Quiz 1 to be written Feb 4 at 6 pm", False), ("18:00", None, "Test 2 - 6 pm", True),
             ("12:00", "14:00", "Feb 25, noon to 2 pm", True), ("00:30", None, "Feb 25, 12:30 am", True),
             ("12:30", None, "Feb 25, 12:30 am", False), ("18:10", None, "Midterm: Feb 25 - 6:10 pm to 8:00 pm", True)]
    wrong = [(a, b, quote) for a, b, quote, ok in times if (q.time_problem(a, b, quote) is None) != ok]
    check(not wrong, f"a time must be backed by the wording: {wrong}")
    check(q.end_backed("18:10", "20:00", evening) and not q.end_backed("18:10", "08:00", evening)
          and not q.end_backed("18:10", "21:00", evening) and q.end_backed("09:00", "21:00", "Design day: March 6, 9 am to 9 pm"),
          "an end time must be in the wording too")
    then = q.date(2026, 12, 24)
    src_run = {"dated": {}, "sources": {"doc:1": {"text": "Midterm Test: Thursday, February 25, 2027, 6:10 pm - 8:00 pm in EX100"},
                                        "doc:2": {"text": "Final assessment (last offering): February 25, 2026"}}}
    base_ev = {"key": "x-mid", "course": "X", "kind": "test", "title": "Midterm", "date": "2027-02-25",
               "weekday": "Thursday", "confidence": "high", "source_id": "doc:1", "location": "EX100",
               "quote": "Midterm Test: Thursday, February 25, 2027, 6:10 pm - 8:00 pm in EX100"}
    tz = q.ZoneInfo("America/Toronto")
    ok_ev, _ = q.normalise_event(dict(base_ev, start="18:10", end="20:00"), src_run, then, tz)
    am_ev, _ = q.normalise_event(dict(base_ev, start="06:10", end="08:00"), src_run, then, tz)
    room_ev, _ = q.normalise_event(dict(base_ev, start="18:10", end="20:00", location="EX999"), src_run, then, tz)
    check(ok_ev and ok_ev["s"] == "18:10" and ok_ev["loc"] == "EX100" and "confirm" not in ok_ev, "a correct event passes whole")
    check(am_ev and am_ev["ad"] is True and "without a time" in am_ev.get("confirm", ""), "a doubtful time is dropped, the date kept")
    check(room_ev and room_ev["loc"] == "" and "room" in room_ev.get("confirm", ""), "a room that is not in the source is left out")
    end_ev, _ = q.normalise_event(dict(base_ev, start="18:10", end="08:00"), src_run, then, tz)
    check(end_ev and (end_ev["s"], end_ev["e"]) == ("18:10", "19:10") and "End time not stated" in end_ev["n"],
          "an end that the wording does not give is replaced by the usual hour")
    th_ev, _ = q.normalise_event(dict(base_ev, weekday="Th", start="18:10", end="20:00"), src_run, then, tz)
    check(th_ev and th_ev["s"] == "18:10" and "Thursday" in q.normalise_event(dict(base_ev, weekday="Fri"), src_run, then, tz)[1],
          "a weekday copied as 'Th' is accepted, a wrong weekday refused")
    due_run = {"dated": {}, "sources": {"doc:1": {"text": "Lab report due March 12 at 11:59 pm in the drop box"}}}
    due_ev, _ = q.normalise_event({"key": "x-lab", "course": "X", "kind": "deadline", "title": "Lab report", "date": "2027-03-12",
                                   "confidence": "high", "source_id": "doc:1", "start": "23:59",
                                   "quote": "Lab report due March 12 at 11:59 pm"}, due_run, then, tz)
    check(due_ev and due_ev["ad"] is True and due_ev["due"] == "23:59" and not due_ev["s"]
          and "(due 11:59 PM)" in q.ev_summary(due_ev), "a due time becomes an all-day entry with the time in its title")
    check(q.normalise_event(dict(base_ev, kind=["test"]), src_run, then, tz)[0]["k"] == "other"
          and "\n" not in q.normalise_event(dict(base_ev, source_id="nope\nOPS: 5"), src_run, then, tz)[1],
          "odd field values cannot crash the check or forge a line")
    table_run = {"dated": {}, "sources": {"doc:1": {"text": table}}}
    row = {"key": "x-mid", "course": "X", "kind": "test", "title": "Midterm", "weekday": "Thu", "confidence": "high",
           "source_id": "doc:1", "quote": "Thu 25 | Midterm | EX100"}
    check(q.normalise_event(dict(row, date="2027-02-25"), table_run, then, tz)[0] is not None
          and "another month" in q.normalise_event(dict(row, date="2027-03-25"), table_run, then, tz)[1],
          "a table row is accepted under its own month heading and refused under another")
    spaced, _ = q.normalise_event(dict(base_ev, location="EX 100"), src_run, then, tz)
    check(spaced and spaced["loc"] == "EX 100" and "confirm" not in spaced, "a room is matched without regard to spacing")
    check(q.normalise_event(dict(base_ev, date="2027-02-11"), src_run, then, tz)[1] == "the quoted wording gives a different date"
          and "2026" in q.normalise_event(dict(base_ev, source_id="doc:2", weekday="", quote="Final assessment (last offering): February 25, 2026"),
                                          src_run, then, tz)[1], "a mis-paired date or last year's date is refused")
    api = q.Quercus(f"http://127.0.0.1:{port}", TOKEN, file_host_re=r"^127\.0\.0\.1$")
    dest = os.path.join(tempfile.mkdtemp(), "f.pdf")
    check(api.download(100, dest, 10 ** 6)[0] is True and api.download(105, dest, 10 ** 6) == (False, "download incomplete")
          and not os.path.exists(dest), "a download that is cut short is not accepted")
    check(q.Quercus(f"http://127.0.0.1:{port}", TOKEN).download(100, dest, 10 ** 6)[1].startswith("download host not allowed"),
          "downloads only from known file hosts")
    src = open(SCRIPT, encoding="utf-8").read()
    check(src.count("urllib.request.Request(") == src.count('method="GET"') == 2
          and not any(f'"{m}"' in src for m in ("POST", "PUT", "PATCH", "DELETE")), "every request is a GET")

    # ---------------------------------------------------------------- day 1: first run
    State.scenario, State.mode = "A", "ok"
    r = Run(port)
    proc = r.fetch("--state-file", "none")
    check(proc.returncode == 0, f"first fetch exits 0 ({proc.returncode}: {proc.stdout[-200:]}{proc.stderr[-300:]})")
    d = json.loads(r.read("digest.json"))
    blob = proc.stdout + proc.stderr + r.everything()
    check(not any(s in blob for s in SECRETS), "no token, download link or verifier in any output")
    check(State.auth.get("api") == {f"Bearer {TOKEN}"}, "API requests carry the token")
    check(State.auth.get("file") == {None}, "file downloads carry no credentials")
    check(State.non_get == [], "no non-GET requests")
    docs = {doc["source_id"]: doc for doc in d["documents"]}
    check(set(docs) == {"doc:10:1000", "page:10:lab-schedule", "syl:10", "doc:10:L300"},
          f"first look reads the key documents: {sorted(docs)}")
    check(MID_LINE in " ".join(open(docs["doc:10:1000"]["path"]).read().split()), "syllabus text extracted")
    pc = {c["course"]: c for c in d["per_course"]}
    abc = pc.get("ABC101H1 S LEC0101", {})
    check(abc.get("first_look") is True and not abc.get("new_or_changed_materials"),
          "first look does not flag old material as new")
    check([a["title"] for a in d["announcements"]["new"]] == ["Welcome"]
          and [a["title"] for a in d["announcements"]["earlier_21_days"]] == ["Old exam info"],
          "announcements: window and pagination")
    check("x()" not in d["announcements"]["new"][0]["text"] and "chapter 1 (http" in d["announcements"]["new"][0]["text"],
          "announcement HTML converted")
    check([p["title"] for p in d["due_and_events"]] == ["Review session", "PS1"]
          and d["due_and_events"][1]["source_id"] == "asg:7", "planner after a throttled retry")
    check(d["errors"] == [], f"a course without Modules is not an error: {d['errors']}")
    check(d["access_tokens"][0]["purpose"] == "digest" and 3.0 <= d["access_tokens"][0]["days_left"] <= 3.1,
          "token expiry reported")

    # ---------------------------------------------------------------- plan without a calendar
    def event(**kw):
        base = {"course": "ABC101", "kind": "test", "confidence": "high", "source_id": "doc:10:1000"}
        return dict(base, **kw)

    good = event(key="abc101-midterm", title="Midterm Test", date=MID.isoformat(), weekday=f"{MID:%A}",
                 start="18:10", end="20:00", location="EX100", quote=MID_LINE, notes="one aid sheet")
    wrong_day = (QUIZ + timedelta(days=1))
    events = [good,
              event(key="abc101-quiz-1", kind="quiz", title="Quiz 1", date=wrong_day.isoformat(),
                    weekday=f"{QUIZ:%A}", quote=QUIZ_LINE),
              event(key="abc101-made-up", kind="presentation", title="Made up", date=MID.isoformat(),
                    quote=f"Final exam {MID:%B} {MID.day}"),
              event(key="abc101-unsure", kind="lab", title="Unsure", date=QUIZ.isoformat(), quote=QUIZ_LINE, confidence="low"),
              event(key="abc101-past", kind="quiz", title="Orientation quiz", date=PAST.isoformat(), quote=PAST_LINE),
              event(key="abc101-nosrc", kind="other", title="No source", date=MID.isoformat(), source_id="doc:99:1", quote="x"),
              event(key="abc101-nodate", title="No date", date="soon", quote="x"),
              event(key="abc101-ps1", kind="deadline", title="PS1", source_id="asg:7")]
    r.write("todo.md", "\U0001F4DA Mon Jan 11: midterm in two months\n## Today\n- [ ] Read [chapter 1](https://example.org/c1)\n")
    r.write("events.json", json.dumps({"events": events}))
    proc = r.cmd("plan")
    check(proc.returncode == 0 and "2 dated event(s) accepted, 5 to confirm, 1 in the past" in proc.stdout
          and proc.stdout.count("refused today:") == 5 and "run plan once more" in proc.stdout,
          f"plan validates events: {proc.stdout.splitlines()[0] if proc.stdout else proc.stderr[-200:]}")
    check("OPS: 0" in proc.stdout, "no calendar operations without a calendar")
    final = r.read("final.md")
    check("## Dates to confirm" in final and "the source says" in final and "not found in the source" in final
          and "not sure" in final and "unknown source_id" in final, "rejected dates are listed with reasons")
    unsure_line = next((line for line in final.splitlines() if "ABC101 Unsure" in line), "")
    check(q.day_label(QUIZ) in unsure_line and "not in your calendar" in unsure_line and "Course Syllabus.pdf" in unsure_line
          and "](http" in unsure_line and "ABC101 No date: not added to the calendar (date is not YYYY-MM-DD)" in final,
          "a refused date is shown with its date and a link to its source")
    check("isn't connected" in final and "2 dates are waiting" in final, "the reply says the calendar is not connected")
    proc = r.cmd("finish")
    check(proc.returncode == 0 and "PUBLISH:" in proc.stdout, "finish prints what to publish")
    state_text = r.read("site/state.json")
    state1 = json.loads(state_text)
    check(state_text.startswith('{"quercusdigest_state":2,') and max(map(len, state_text.split("\n"))) < 2000
          and '": ' not in state_text, "state.json is compact, with short lines")
    ev = state1["cal"]["ev"]
    check("20" in state1["courses"] and state1["courses"]["10"]["docs"].get("100") == 1 and state1["t"].get("ann"),
          "state covers every course, the documents read and the section marks")
    live = {k for k, e in ev.items() if e["st"] != "confirm"}
    check(live == {"abc101-midterm", "abc101-ps1"} and ev["abc101-midterm"]["st"] == "pending"
          and ev["abc101-midterm"]["s"] == "18:10" and ev["abc101-ps1"]["ad"] is True and ev["abc101-ps1"]["due"],
          "ledger keeps the accepted dates as pending")
    check({k for k, e in ev.items() if e["st"] == "confirm"} == {"abc101-quiz-1", "abc101-made-up", "abc101-unsure", "abc101-nosrc"}
          and ev["abc101-unsure"]["why"].startswith("the assistant was not sure") and ev["abc101-unsure"]["since"] == TODAY.isoformat()
          and not ev["abc101-unsure"].get("id"), "refused dates are kept on file as unconfirmed, never as calendar entries")
    today = json.loads(r.read("site/today.json"))
    firm = [u for u in today["upcoming"] if not u.get("unconfirmed")]
    check([u["title"] for u in firm] == ["PS1", "Midterm Test"] and not firm[0]["in_calendar"]
          and len([u for u in today["upcoming"] if u.get("unconfirmed")]) == 4
          and "## Dates to confirm" in today["todo_md"] and today["status"]["calendar"] == "not connected", "today.json for the page")
    check(not any(s in r.everything() for s in SECRETS), "still no secrets after plan and finish")

    # ---------------------------------------------------------------- state via the transcript
    saved = os.path.join(r.tmp, "state1.json")
    shutil.copy(os.path.join(r.wd, "site", "state.json"), saved)
    r2 = Run(port)
    summary = json.dumps({"path": "state.json", "version": "v1", "total_lines": 1})
    r2.say(tool_call("t1", "mcp__claude-artifacts__read_file", {"slug": "s", "path": "state.json"},
                     summary + "<untrusted-document-1>" + state_text + "</untrusted-document-1>"))

    # ---------------------------------------------------------------- day 2: things changed
    State.scenario = "B"
    proc = r2.fetch("--calendar", "yes")
    check(proc.returncode == 0 and "Saved memory: loaded" in proc.stdout, f"second fetch uses the saved state ({proc.stdout[:200]})")
    check("NEED CALENDAR LIST" in proc.stdout, "asks for a calendar listing while dates are still waiting")
    d2 = json.loads(r2.read("digest.json"))
    mats = {m["title"]: m for c in d2["per_course"] if c["course"].startswith("ABC") for m in c.get("new_or_changed_materials", [])}
    check(mats.get("Course Syllabus.pdf", {}).get("change") == "replaced with a new version", "a replaced file is noticed")
    check(mats.get("Problem Set 1.docx", {}).get("change") == "new" and mats["Problem Set 1.docx"].get("read") is True,
          "a new file is noticed and read")
    check(mats.get("Lecture 1 slides (again).pdf", {}).get("change") == "newly visible (uploaded earlier)",
          "an old file added again is noticed")
    check(mats.get("Lab Schedule", {}).get("change") == "updated", "an edited page is noticed")
    check("PS1" in mats and "Lecture 1 slides.pdf" not in mats, "new module items listed, untouched ones not")
    docs2 = {doc["source_id"]: doc for doc in d2["documents"]}
    check(docs2.get("doc:10:1000", {}).get("why") == "this document was replaced with a new version"
          and MID2_LINE in " ".join(open(docs2["doc:10:1000"]["path"]).read().split()), "the replaced syllabus is read again")
    check("doc:10:L300" not in docs2 and "syl:10" not in docs2, "unchanged documents are not read again")
    check("Hand in problems" in open(docs2["doc:10:1003"]["path"]).read(), "Word file text extracted")
    check(docs2.get("doc:10:1006", {}).get("scanned") is True, "a PDF without text is flagged as scanned")
    known2 = d2["calendar"]["known_events"]
    check([k["key"] for k in known2 if not k.get("unconfirmed")] == ["abc101-ps1", "abc101-midterm"]
          and {k["key"] for k in known2 if k.get("unconfirmed")} == {"abc101-quiz-1", "abc101-made-up", "abc101-unsure", "abc101-nosrc"},
          "known dates passed to the assistant, the unconfirmed ones marked")
    abc2 = next(c for c in d2["per_course"] if c["course"].startswith("ABC"))
    check(not abc2.get("first_look"), "not a first look any more")

    # ---------------------------------------------------------------- plan with a calendar
    moved = dict(good, date=MID2.isoformat(), weekday=f"{MID2:%A}", location="EX200", quote=MID2_LINE)
    r2.write("todo.md", "\U0001F4DA Tue Jan 12: midterm moved\n## Today\n- [ ] Check the new syllabus\n")
    r2.write("events.json", json.dumps([moved]))
    proc = r2.cmd("plan")
    check(proc.returncode == 10 and "NEED CALENDAR LIST" in proc.stdout, "plan refuses to create entries before a listing")
    foreign = {"id": "evil1", "summary": "x", "description": f"{q.MARK} id daily", "status": "confirmed",
               "start": {"date": TODAY.isoformat()}, "end": {"date": TODAY.isoformat()},
               "creator": {"email": "someone@else.example"}, "organizer": {"email": "someone@else.example"}}
    listing_args = {"fullText": q.MARK, "startTime": f"{TODAY - timedelta(days=2)}T00:00:00",
                    "endTime": f"{TODAY + timedelta(days=330)}T00:00:00", "orderBy": "startTime", "pageSize": 20}
    r2.say(tool_call("t2", "mcp__Google_Calendar__list_events", listing_args, json.dumps({"events": [foreign]})))
    proc = r2.cmd("plan")
    ops = json.loads(r2.read("ops.json"))["ops"]
    check(proc.returncode == 0 and [(o["tool"], o["key"]) for o in ops] ==
          [("create_event", "abc101-ps1"), ("create_event", "abc101-midterm"), ("create_event", "daily")],
          f"plan creates the waiting dates and today's entry: {[(o['tool'], o['key']) for o in ops]}")
    mid_args = ops[1]["args"]
    check(mid_args["startTime"] == f"{MID2}T18:10:00" and mid_args["endTime"] == f"{MID2}T20:00:00"
          and mid_args["location"] == "EX200" and mid_args["timeZone"] == "America/Toronto"
          and f"{q.MARK} id abc101-midterm" in mid_args["description"] and MID2_LINE in mid_args["description"],
          "calendar arguments for a timed test")
    ps_args = ops[0]["args"]
    check(ps_args.get("allDay") is True and ps_args["endTime"][:10] == (TODAY + timedelta(days=4)).isoformat()
          or ps_args.get("allDay") is True, "a deadline becomes an all-day entry")
    check("Changed date: ABC101 Midterm Test" in r2.read("final.md"), "a moved date is called out")
    check("ABC101 Unsure" in r2.read("final.md") and "Possibly removed" not in r2.read("final.md"),
          "an unconfirmed date is repeated the next morning; a date still in the replaced document is not called removed")
    check(ops[2]["args"]["summary"].endswith("midterm moved") and "\u2610 Check the new syllabus" in ops[2]["args"]["description"],
          "today's entry carries the list")

    # the assistant runs the three calls: two succeed, one fails
    def created(op, eid):
        return json.dumps({"id": eid, "summary": op["args"]["summary"], "description": op["args"]["description"],
                           "status": "confirmed"})
    r2.say(tool_call("c1", "mcp__Google_Calendar__create_event", ops[0]["args"], created(ops[0], "evPS")))
    r2.say(tool_call("c2", "mcp__Google_Calendar__create_event", ops[1]["args"], "Backend error", error=True))
    r2.say(tool_call("c3", "mcp__Google_Calendar__create_event", ops[2]["args"], created(ops[2], "evDAILY")))
    proc = r2.cmd("finish")
    st2 = json.loads(r2.read("site/state.json"))
    check(proc.returncode == 0 and st2["cal"]["ev"]["abc101-ps1"]["id"] == "evPS" and st2["cal"]["daily"] == "evDAILY"
          and st2["cal"]["ev"]["abc101-midterm"].get("id") is None and st2["cal"]["ev"]["abc101-midterm"]["tries"] == 1,
          "finish records ids from the transcript and keeps the failed one for a retry")
    final2 = r2.read("final.md")
    check("1 calendar change saved" in final2 and "could not save: ABC101 Midterm Test" in final2, "the reply is honest about the failure")
    check(st2["cal"].get("daily") != "evil1", "a stranger's event with our tag is not adopted")

    # ---------------------------------------------------------------- day 3: nothing changed
    r3 = Run(port)
    r3.say(tool_call("t1", "mcp__claude-artifacts__read_file", {"slug": "s", "path": "state.json"},
                     summary + "<untrusted-document-1>" + r2.read("site/state.json") + "</untrusted-document-1>"))
    proc = r3.fetch("--calendar", "yes")
    d3 = json.loads(r3.read("digest.json"))
    quiet = next(c for c in d3["per_course"] if c["course"].startswith("ABC"))
    check(proc.returncode == 0 and not quiet.get("new_or_changed_materials") and not d3["documents"],
          "a quiet day reports nothing new and reads nothing again")
    r3.write("todo.md", "\U0001F4DA Wed Jan 13: quiet day\n## Today\n- [ ] Nothing new\n")
    proc = r3.cmd("plan")
    check(proc.returncode == 4 and "write the dated events" in proc.stdout, "a missing events.json is an error, not an empty list")
    r3.write("events.json", '{"events": []}')
    proc = r3.cmd("plan")
    check(proc.returncode == 10, "the still-missing entry needs a listing first")
    mine = {"self": True, "email": "me@example.org"}
    ps_event = {"id": "evPS", "summary": "x", "description": f"a\n{q.MARK} id abc101-ps1", "status": "confirmed",
                "start": {"date": st2["cal"]["ev"]["abc101-ps1"]["d"]}, "end": {"date": "2099-01-01"}, "creator": mine}
    daily_event = {"id": "evDAILY", "summary": "x", "description": f"a\n{q.MARK} id daily", "status": "confirmed",
                   "start": {"date": TODAY.isoformat()}, "end": {"date": TODAY.isoformat()}, "creator": mine}
    r3.say(tool_call("t2", "mcp__Google_Calendar__list_events", listing_args,
                     json.dumps({"events": [ps_event, daily_event]})))
    proc = r3.cmd("plan")
    ops3 = json.loads(r3.read("ops.json"))["ops"]
    check([(o["tool"], o["key"]) for o in ops3] == [("create_event", "abc101-midterm"), ("update_event", "daily")]
          and ops3[1]["args"]["eventId"] == "evDAILY",
          f"next day: retry the failed entry, move today's entry, leave the rest alone: {[(o['tool'], o['key']) for o in ops3]}")
    r3.say(tool_call("c1", "mcp__Google_Calendar__create_event", ops3[0]["args"], created(ops3[0], "evMID")))
    r3.say(tool_call("c2", "mcp__Google_Calendar__update_event", ops3[1]["args"], q.GONE_TEXT.join(["The requested event ", "."]), error=True))
    proc = r3.cmd("finish")
    st3 = json.loads(r3.read("site/state.json"))
    check(st3["cal"]["ev"]["abc101-midterm"]["id"] == "evMID" and st3["cal"].get("daily") is None
          and "to-do entry is not in your calendar" in r3.read("final.md"),
          "a deleted daily entry is forgotten so it can be made again, and the reply says so")

    # ---------------------------------------------------------------- reconcile: your own edits win
    def entry(**kw):
        ent = dict({"id": None, "c": "X", "k": "test", "t": "T", "d": "2030-01-10", "s": "", "e": "", "ad": True,
                    "loc": "", "due": "", "src": "", "url": "", "q": "", "n": "", "st_title": "", "st": "ok",
                    "tries": 0, "miss": 0}, **kw)
        ent["ad"] = not ent["s"]
        ent.setdefault("h", q.ev_hash(ent))
        return ent

    def listed(eid, key, start, end=None, who=mine, **kw):
        when = {"dateTime": start} if "T" in start else {"date": start}
        return dict({"id": eid, "summary": "x", "description": f"a\n{q.MARK} id {key}", "status": "confirmed",
                     "start": when, "end": {"dateTime": end} if end else when, "creator": who, "organizer": who}, **kw)

    cal = {"ev": {"a": entry(id="1", s="09:00", e="10:00"), "b": entry(id="2", d="2030-01-11"),
                  "c": entry(id="3", d="2031-06-01"),
                  "m": entry(id="4", d="2030-03-04", s="18:10", e="20:00", h="stale",
                             cal=["2030-02-25", "18:10", "20:00"])}, "daily": "9"}
    notes = {"kept": []}
    listing = {"complete": True, "start": "2030-01-01", "end": "2030-12-01", "events": [
        listed("1", "a", "2030-01-10T14:00:00-05:00", "2030-01-10T15:00:00-05:00"),
        listed("4", "m", "2030-02-25T18:10:00-05:00", "2030-02-25T20:00:00-05:00"),
        listed("evil", "daily", "2030-01-02", who={"email": "x@y.z"}),
        listed("copy", "a", "2030-01-05"),
        listed("new1", "zz-quiz", "2030-05-05", description=f"Quiz: Quiz 2 (ZZ101)\nWhen: x\n\n{q.MARK} id zz-quiz")]}
    q.reconcile(cal, listing, q.ZoneInfo("America/Toronto"), notes)
    check(cal["ev"]["a"]["st"] == "user" and cal["ev"]["a"]["s"] == "14:00", "an entry you moved is left as you set it")
    check(cal["ev"]["m"]["st"] == "ok" and cal["ev"]["m"]["d"] == "2030-03-04",
          "an update of ours that has not landed yet is not mistaken for your edit")
    check(cal["daily"] == "9" and cal["ev"]["a"]["id"] == "1", "a stranger's event or a copy with our tag is ignored")
    check(cal["ev"]["zz-quiz"]["c"] == "ZZ101" and cal["ev"]["zz-quiz"]["k"] == "quiz" and cal["ev"]["zz-quiz"]["t"] == "Quiz 2",
          "an entry from a lost run is adopted with its course and kind")
    check(cal["ev"]["b"]["st"] == "ok" and cal["ev"]["b"]["miss"] == 1 and cal["ev"]["c"]["miss"] == 0,
          "one listing without an entry is not yet proof that you deleted it")
    seen_now = q.reconcile(cal, listing, q.ZoneInfo("America/Toronto"), notes)
    check(cal["ev"]["b"]["st"] == "ok" and cal["ev"]["b"]["miss"] == 2 and "b" in seen_now["missing"] and "c" not in seen_now["missing"],
          "an entry the search no longer finds is not called deleted on that alone")
    listing["events"].append(listed("2", "b", "2030-01-11"))
    seen_now = q.reconcile(cal, listing, q.ZoneInfo("America/Toronto"), notes)
    check(cal["ev"]["b"]["miss"] == 0 and "b" not in seen_now["missing"], "an entry that turns up again is managed as before")

    # ---------------------------------------------------------------- plan: merging and safety rules
    def planning(ledger, sources, events, calls=(), daily="D1", calendar=True, degraded=False, **more):
        run = Run(port)
        os.makedirs(run.wd)
        state = {q.STATE_KEY: 2, "saved": at(), "t": {}, "courses": {},
                 "cal": dict({"ev": ledger, "daily": daily, "reconciled": at(), "on": True}, **more.pop("cal", {}))}
        run.write("run.json", json.dumps(dict({
            "started": at(), "tz": "America/Toronto", "today": TODAY.isoformat(), "generated_local": "now",
            "calendar": calendar, "degraded": degraded, "page_url": "", "sources": sources, "dated": {},
            "reread": [], "state": state, "courses": 1, "stats": {"requests": 1}, "errors": [],
            "token_days_left": 20, "token_expires": "later", "documents_read": 0}, **more)))
        run.write("todo.md", "\U0001F4DA Today: test\n## Today\n- [ ] x\n")
        run.write("events.json", json.dumps({"events": events}))
        for call in calls:
            run.say(call)
        return run

    mid = entry(id="E1", c="ABC101", t="Midterm Test", d=MID.isoformat(), s="18:10", e="20:00", loc="EX100",
                src="doc:1", cal=[MID.isoformat(), "18:10", "20:00"])
    vague = {"key": "abc101-midterm", "course": "ABC101", "kind": "test", "title": "Midterm", "confidence": "high",
             "date": MID.isoformat(), "weekday": f"{MID:%A}", "source_id": "ann:1",
             "quote": f"The midterm is on {long_date(MID)}"}
    run = planning({"abc101-midterm": dict(mid)}, {"ann:1": {"text": f"Reminder. The midterm is on {long_date(MID)}."}}, [vague])
    proc = run.cmd("plan")
    kept = json.loads(run.read("plan.json"))
    check(proc.returncode == 0 and [o["key"] for o in kept["ops"]] == ["daily"]
          and kept["state"]["cal"]["ev"]["abc101-midterm"]["s"] == "18:10"
          and kept["state"]["cal"]["ev"]["abc101-midterm"]["loc"] == "EX100",
          "a vaguer later mention does not wipe an entry's time or room")

    new_quiz = {"key": "abc101-quiz-1", "course": "ABC101", "kind": "quiz", "title": "Quiz 1", "confidence": "high",
                "date": QUIZ.isoformat(), "weekday": f"{QUIZ:%A}", "source_id": "ann:1", "quote": QUIZ_LINE}
    wide = dict(listing_args)
    for label, args in (("narrower", dict(wide, fullText=q.MARK + " id daily")), ("paged", dict(wide, pageToken="p2")),
                        ("other calendar", dict(wide, calendarId="x@group.calendar.google.com")),
                        ("short", dict(wide, endTime=f"{TODAY + timedelta(days=30)}T00:00:00")),
                        ("unordered", {k: v for k, v in wide.items() if k != "orderBy"})):
        run = planning({}, {"ann:1": {"text": QUIZ_LINE}}, [new_quiz],
                       calls=[tool_call("l1", "mcp__Google_Calendar__list_events", args, json.dumps({"events": []}))])
        check(run.cmd("plan").returncode == 10, f"a {label} calendar search is not taken for the full list")
    run = planning({}, {"ann:1": {"text": QUIZ_LINE}}, [new_quiz],
                   calls=[tool_call("l1", "mcp__Google_Calendar__list_events", wide, "Backend error", error=True)])
    codes = [run.cmd("plan").returncode for _ in range(3)]
    failed_plan = json.loads(run.read("plan.json")) if codes[-1] == 0 else {"ops": [{"tool": "?"}]}
    check(codes == [10, 10, 0] and not any(o["tool"] == "create_event" for o in failed_plan["ops"])
          and "could not be read today" in run.read("final.md"),
          f"if the calendar cannot be listed, nothing is created and the day still completes: {codes}")
    run = planning({}, {"ann:1": {"text": QUIZ_LINE}}, [new_quiz])
    check(run.cmd("plan").returncode == 10 and run.cmd("plan").returncode == 0,
          "asking for a listing twice never becomes a dead end")

    # a long list arrives in pages: each next call starts on the day the last page ended
    day_a, day_b = TODAY + timedelta(days=5), TODAY + timedelta(days=9)
    page1 = {"events": [listed("p1", "zz-a", day_a.isoformat()), listed("p2", "zz-b", day_b.isoformat())],
             "nextPageToken": "tok"}
    page2 = {"events": [listed("p2", "zz-b", day_b.isoformat()), listed("p3", "zz-c", (day_b + timedelta(days=3)).isoformat())]}
    run = planning({}, {"ann:1": {"text": QUIZ_LINE}}, [new_quiz],
                   calls=[tool_call("l1", "mcp__Google_Calendar__list_events", wide, json.dumps(page1))])
    proc = run.cmd("plan")
    check(proc.returncode == 10 and f"startTime {day_b}T00:00:00" in proc.stdout, f"asks for the next page of the list: {proc.stdout[:200]}")
    run.say(tool_call("l2", "mcp__Google_Calendar__list_events", dict(wide, startTime=f"{day_b}T00:00:00"), "Backend error", error=True))
    check(run.cmd("plan").returncode == 10, "a failed page is asked for once more")
    run.say(tool_call("l3", "mcp__Google_Calendar__list_events", dict(wide, startTime=f"{day_b}T00:00:00"), json.dumps(page2)))
    proc = run.cmd("plan")
    paged = json.loads(run.read("plan.json"))["state"]["cal"] if proc.returncode == 0 else {"ev": {}}
    check(proc.returncode == 0 and {"zz-a", "zz-b", "zz-c"} <= set(paged["ev"]) and paged.get("reconciled"),
          "all pages together make the full list")

    # a very large tool result that the app moved to a file is still read
    run = planning({}, {"ann:1": {"text": QUIZ_LINE}}, [new_quiz])
    big = os.path.join(run.tmp, "sess", "tool-results")
    os.makedirs(big)
    with open(os.path.join(big, "r1.txt"), "w") as fh:
        fh.write(json.dumps({"events": [listed("p9", "zz-big", day_a.isoformat())]}))
    run.say(tool_call("l1", "mcp__Google_Calendar__list_events", wide,
                      f"<persisted-output>\nOutput too large (99KB). Full output saved to: {big}/r1.txt\n\nPreview:\n{{\"events\": [..."))
    proc = run.cmd("plan")
    check(proc.returncode == 0 and "zz-big" in json.loads(run.read("plan.json"))["state"]["cal"]["ev"],
          "a result stored in a file because of its size is followed")
    run = planning({}, {"ann:1": {"text": QUIZ_LINE}}, [new_quiz],
                   calls=[tool_call("l1", "mcp__Google_Calendar__list_events", wide, json.dumps({}))])
    run.cmd("plan")
    first_ops = json.loads(run.read("ops.json"))["ops"]
    run.say(tool_call("c1", "mcp__Google_Calendar__create_event", first_ops[0]["args"],
                      json.dumps({"id": "evQ", "start": {"date": QUIZ.isoformat()}, "end": {"date": QUIZ.isoformat()}})))
    run.cmd("plan")
    again = json.loads(run.read("ops.json"))["ops"]
    check(first_ops[0]["key"] == "abc101-quiz-1" and first_ops[0]["args"].get("visibility") == "private"
          and not any(o["key"] == "abc101-quiz-1" for o in again),
          "planning again after an entry was made does not make it twice; entries are private")
    run2 = planning({}, {"ann:1": {"text": QUIZ_LINE}}, [new_quiz],
                    calls=[tool_call("l1", "mcp__Google_Calendar__list_events", wide, json.dumps({}))], daily="D1")
    run2.cmd("plan")
    op = json.loads(run2.read("ops.json"))["ops"][0]
    other_day = (QUIZ + timedelta(days=1)).isoformat()
    run2.say(tool_call("c1", "mcp__Google_Calendar__create_event", op["args"],
                       json.dumps({"id": "evQ", "start": {"date": other_day}, "end": {"date": other_day}})))
    run2.cmd("finish")
    odd = json.loads(run2.read("site/state.json"))["cal"]["ev"]["abc101-quiz-1"]
    check(odd["id"] == "evQ" and not odd.get("h") and odd["tries"] == 1 and "could not save" in run2.read("final.md"),
          "an entry the calendar saved on another day is not reported as done")

    # ---------------------------------------------------------------- limits and a memory that cannot be read
    rb = Run(port)
    State.scenario = "A"
    proc = rb.fetch("--state-file", "none", "--max-files", "0")
    held = json.loads(rb.read("run.json"))["state"]["courses"]["10"]
    skipped = [doc.get("skipped") for doc in json.loads(rb.read("digest.json"))["documents"] if doc["source_id"] == "doc:10:1000"]
    check(skipped == ["per-run download limit reached"] and "100" not in held["docs"],
          "a document skipped because of a limit is not remembered as read")
    State.scenario = "B"
    rh = Run(port)
    rh.write_state(state_text)
    rh.fetch("--state-file", rh.state_path, "--max-new-files", "0")
    held_state = json.loads(rh.read("run.json"))["state"]
    new_today = [m["title"] for c in json.loads(rh.read("digest.json"))["per_course"] for m in c.get("new_or_changed_materials", [])]
    rh2 = Run(port)
    rh2.write_state(json.dumps(held_state))
    rh2.fetch("--state-file", rh2.state_path)
    again = {m["title"]: m for c in json.loads(rh2.read("digest.json"))["per_course"] for m in c.get("new_or_changed_materials", [])}
    check("Problem Set 1.docx" in new_today and again.get("Problem Set 1.docx", {}).get("read") is True
          and "Lecture 1 slides (again).pdf" in again,
          f"a new file that hit a limit is flagged and read on the next run: {sorted(again)}")
    rh3 = Run(port)
    rh3.write_state(json.dumps(json.loads(rh2.read("run.json"))["state"]))
    rh3.fetch("--state-file", rh3.state_path)
    check(not any(c.get("new_or_changed_materials") for c in json.loads(rh3.read("digest.json"))["per_course"]),
          "and then it is quiet again")

    State.mode, carried = "nomod", json.loads(rh2.read("run.json"))["state"]
    seen_errors = []
    for _ in range(3):
        rl = Run(port)
        rl.write_state(json.dumps(carried))
        rl.fetch("--state-file", rl.state_path)
        seen_errors.append(any("modules HTTP 403" in e for e in json.loads(rl.read("digest.json"))["errors"]))
        carried = json.loads(rl.read("run.json"))["state"]
    State.mode = "ok"
    check(seen_errors == [True, True, False] and carried["courses"]["10"]["i"] == "",
          f"a course that stops showing Modules is believed after three runs: {seen_errors}")
    State.scenario = "A"

    rd = Run(port)
    rd.say(tool_call("t1", "mcp__claude-artifacts__read_file", {"slug": "s", "path": "state.json"},
                     '{"path":"state.json"}<untrusted-document-1>{"quercusdigest_state":2,"saved":"2026-1'))
    asked = rd.fetch("--calendar", "yes")
    proc = rd.fetch("--calendar", "yes")
    check(asked.returncode == 11 and "NEED MEMORY" in asked.stdout and proc.returncode == 0,
          "fetch asks once for the memory before working without it")
    rd.write("todo.md", "\U0001F4DA Today: test\n## Today\n- [ ] x\n")
    rd.write("events.json", json.dumps({"events": [good]}))
    plan_proc, finish_proc = rd.cmd("plan"), rd.cmd("finish")
    check("WARNING" in proc.stdout and plan_proc.returncode == 0 and "OPS: 0" in plan_proc.stdout
          and "state.json" not in finish_proc.stdout.split("PUBLISH:")[1].split("\n")[0]
          and not os.path.exists(os.path.join(rd.wd, "site", "state.json"))
          and "could not be read today" in rd.read("final.md"),
          "an unreadable memory is never overwritten and the calendar is left alone")
    rn = Run(port)
    check(rn.fetch().returncode == 11 and "WARNING" in rn.fetch().stdout,
          "a run that never loaded the memory is treated the same way")

    def saved_copy(run, text, sha=None):
        path = os.path.join(run.tmp, "artifact-files", "state.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        digest = sha or hashlib.sha256(text.encode("utf-8")).hexdigest()
        summary = {"notice": "x", "files": [{"uri": "artifact://s/state.json", "path": "state.json", "size": len(text),
                                             "sha256": digest}], "slug": "s", "version": "v77"}
        run.say(tool_call("t1", "mcp__claude-artifacts__read_file", {"slug": "s", "paths": ["state.json"]},
                          [{"type": "text", "text": json.dumps(summary)},
                           {"type": "text", "text": f"[Resource from claude-artifacts at artifact://s/state.json] "
                                                     f"Binary content (application/json, 9.3KB) saved to {path}"}]))

    rp = Run(port)
    saved_copy(rp, state_text)
    proc = rp.fetch()
    check("Saved memory: loaded" in proc.stdout and json.loads(rp.read("run.json"))["page_version"] == "v77",
          "the memory is read from the file the page tool saved, and the page version is noted")
    rp.write("todo.md", "\U0001F4DA Today: test\n## Today\n- [ ] x\n")
    rp.write("events.json", '{"events": []}')
    rp.cmd("plan")
    check('base_version "v77"' in rp.cmd("finish").stdout, "finish names the page version to update")
    rq = Run(port)
    saved_copy(rq, state_text, sha="0" * 64)
    check(rq.fetch().returncode == 11 and "WARNING" in rq.fetch().stdout,
          "a saved copy that does not match its checksum is not trusted")
    rm = Run(port)
    rm.say(tool_call("t1", "mcp__claude-artifacts__read_file", {"slug": "s", "paths": ["state.json"]},
                     json.dumps({"files": [], "missing": "No file is served at file numbers 1.", "slug": "s"})))
    check("first run" in rm.fetch().stdout, "a page without a memory file yet means a first run")
    rf = Run(port)
    rf.say(tool_call("t1", "mcp__claude-artifacts__read_file", {"slug": "s", "path": "state.json"},
                     "this tool serves no file at that path; list_files gives the paths", error=True))
    check("first run" in rf.fetch().stdout, "a memory that does not exist yet means a first run")
    hand_made = {q.STATE_KEY: 2, "saved": at(hours=-1), "courses": {"10": "oops", "x": {}},
                 "cal": {"ev": {"good-one": {"d": "2030-01-01", "t": "T"}, "bad": "str", "worse": {"d": 5}}, "daily": 7}}
    clean = q.sanitise_state(hand_made)
    check(clean["courses"] == {} and set(clean["cal"]["ev"]) == {"good-one"} and clean["cal"]["daily"] is None
          and q.sanitise_state({"x": 1}) is None, "a damaged memory is cleaned, not trusted")
    full = {q.STATE_KEY: 2, "saved": at(), "t": {"ann": at()}, "courses": {"10": {"code": "A \u00e9", "i": "1.2"}, "20": {"code": "B"}},
            "cal": {"ev": {"k-1": {"d": "2030-01-01", "t": "T \"quoted\""}, "k-2": {"d": "2030-01-02", "t": "U"}}, "daily": "D", "on": True}}
    text = q.dump_state(full)
    check(json.loads(text) == full and text.startswith('{"' + q.STATE_KEY + '":2,') and text.count("\n") >= 6
          and json.loads(q.dump_state({q.STATE_KEY: 2, "saved": at(), "courses": {}, "cal": {"ev": {}}}))["cal"] == {"ev": {}},
          "the memory file is valid JSON with one course and one entry per line")

    # ---------------------------------------------------------------- one course against a scripted Quercus
    class Scripted:
        """Stands in for the Quercus client: answers from a table and records what was asked."""
        base = "https://q.example"

        def __init__(self, routes, files=None):
            self.routes, self.files, self.asked = routes, files or {}, []

        def _answer(self, path):
            self.asked.append(path)
            hit = self.routes.get(path)
            return hit() if callable(hit) else hit

        def get(self, path, params=None):
            return self._answer(path) or (404, None)

        def get_all(self, path, params=None, cap=None):
            status, data = self._answer(path) or (404, [])
            return status, (data if status == 200 else []), False

        def download(self, file_id, dest, max_bytes):
            if file_id not in self.files:
                return False, "no download link (HTTP 404)"
            with open(dest, "wb") as fh:
                fh.write(self.files[file_id])
            return True, len(self.files[file_id])

    def look(api, cst, now=NOW, course=None, new_files=25, **opt):
        opts = argparse.Namespace(**dict(dict(
            max_new_items=40, key_docs=4, file_checks=12, page_checks=5, page_chars=800, page_doc_chars=60000,
            key_doc_chars=60000, new_doc_chars=6000, max_file_mb=25, no_files=False, reread=False), **opt))
        budgets = {"key": q.Budget(40, 250_000_000, 400000), "new": q.Budget(new_files, 250_000_000, 120000)}
        base = {"id": 10, "code": "ABC101H1 S LEC0101", "kind": "course", "home": "modules", "syllabus_body": ""}
        return q.course_detail(api, q.Clock("America/Toronto", 14, now - timedelta(hours=24), now),
                               dict(base, **(course or {})), cst, opts, budgets,
                               q.workdirs(tempfile.mkdtemp(prefix="qdc-")))

    def meta(fid, name, **kw):
        return 200, dict({"id": fid, "display_name": name, "filename": name, "content-type": "application/pdf",
                          "size": 900, "created_at": at(days=-10), "modified_at": at(days=-10),
                          "updated_at": at(days=-10), "locked_for_user": False}, **kw)

    def item(iid, typ, title, **kw):
        return dict({"id": iid, "type": typ, "title": title, "html_url": f"https://q.example/courses/10/modules/items/{iid}"}, **kw)

    def one_module(items):
        return 200, [{"id": 1, "name": "Week 1", "position": 1, "state": "unlocked", "items": items}]

    pdf = make_pdf(["Outline", MID_LINE])
    names = ["Course Syllabus.pdf", "Course Outline.pdf", "Lab Schedule.pdf", "Important Dates.pdf", "Exam Information.pdf"]
    five = Scripted({"courses/10/modules": one_module([item(1000 + n, "File", name, content_id=100 + n)
                                                       for n, name in enumerate(names)]),
                     **{f"courses/10/files/{100 + n}": meta(100 + n, name) for n, name in enumerate(names)},
                     "courses/10/assignments": (200, [])}, {100 + n: pdf for n in range(5)})
    seen4 = {"code": "x", "i": q.enc_ids(range(1000, 1005)), "f": q.enc_ids(range(100, 105)), "l": "",
             "docs": {"100": 1, "101": 1, "102": 1, "103": 1}, "pages": {}, "syl": "", "t": at(days=-1), "seen": at(days=-1)}
    out = look(five, seen4)
    check([d["source_id"] for d in out["docs"] if d.get("path")] == ["doc:10:1004"] and out["state"]["docs"].get("104") == 1,
          "a key document beyond the first four is still read when the others were read before")

    locked_names = ["Course Syllabus.pdf"] + [f"Test {n} information.pdf" for n in range(1, 5)] + ["Lab schedule.pdf"]
    routes = {"courses/10/modules": one_module([item(1000 + n, "File", name, content_id=100 + n)
                                                for n, name in enumerate(locked_names)]),
              "courses/10/assignments": (200, [])}
    for n, name in enumerate(locked_names):
        routes[f"courses/10/files/{100 + n}"] = meta(100 + n, name, locked_for_user=1 <= n <= 4)
    blocked = Scripted(routes, {100: pdf, 105: pdf})
    out = look(blocked, None)
    check({"doc:10:1000", "doc:10:1005"} <= {d["source_id"] for d in out["docs"] if d.get("path")}
          and out["state"]["docs"] == {"100": 1, "105": 1},
          "key documents that stay locked do not keep a readable one from being read")

    twice = Scripted({"courses/10/modules": one_module([item(1000, "File", "Course Syllabus.pdf", content_id=100),
                                                        item(1001, "File", "Course Syllabus (copy).pdf", content_id=100)]),
                      "courses/10/files/100": meta(100, "Course Syllabus.pdf"), "courses/10/assignments": (200, [])}, {100: pdf})
    check(len([d for d in look(twice, None)["docs"] if d.get("path")]) == 1, "one file in two modules is read once")

    page_item = item(2000, "Page", "Midterm Information", page_url="midterm-information")
    page_body = {"title": "Midterm Information", "created_at": at(days=-9), "updated_at": at(days=-9),
                 "body": f"<p>{MID_LINE}</p>"}
    shut = Scripted({"courses/10/modules": one_module([dict(page_item, content_details={"locked_for_user": True})]),
                     "courses/10/pages/midterm-information": (200, dict(page_body, body=None, locked_for_user=True)),
                     "courses/10/assignments": (200, [])})
    out = look(shut, None)
    check("courses/10/pages/midterm-information" not in shut.asked and out["state"]["pages"] == {} and not out["docs"],
          "a locked page is neither opened nor remembered as read")
    half = Scripted({"courses/10/modules": one_module([page_item]),
                     "courses/10/pages/midterm-information": (200, dict(page_body, body=None, locked_for_user=True)),
                     "courses/10/assignments": (200, [])})
    check(look(half, out["state"])["state"]["pages"] == {}, "a page that answers as locked keeps no read mark")
    opened = Scripted({"courses/10/modules": one_module([page_item]),
                       "courses/10/pages/midterm-information": (200, page_body), "courses/10/assignments": (200, [])})
    after = look(opened, dict(out["state"], l=q.enc_ids([2000])))
    check([d["source_id"] for d in after["docs"]] == ["page:10:midterm-information"]
          and MID_LINE in open(after["docs"][0]["path"]).read() and after["state"]["pages"].get("midterm-information"),
          "the page is read on the day it unlocks")

    weeks = [item(3000 + n, "Page", f"Week {n} notes", page_url=f"week-{n}-notes") for n in range(1, 9)]
    stamps = {f"week-{n}-notes": at(days=-30 + n) for n in range(1, 9)}

    def week_routes(edited=None):
        table = {"courses/10/modules": (200, [
            {"id": 1, "name": "Notes", "position": 1, "state": "unlocked", "items": weeks},
            {"id": 2, "name": "This week", "position": 2, "state": "unlocked",
             "items": [item(1000, "File", "Lecture 1.pdf", content_id=100)]}]),
                 "courses/10/files/100": meta(100, "Lecture 1.pdf"), "courses/10/assignments": (200, []),
                 "courses/10/pages": (200, [{"url": slug, "updated_at": at(minutes=-20) if slug == edited else stamp}
                                            for slug, stamp in stamps.items()])}
        for slug, stamp in stamps.items():
            table[f"courses/10/pages/{slug}"] = (200, {"title": slug.replace("-", " ").title(), "created_at": at(days=-40),
                                                       "updated_at": at(minutes=-20) if slug == edited else stamp,
                                                       "body": "<p>Notes</p>"})
        return table
    opened_first = Scripted(week_routes())
    first = look(opened_first, None)
    check(set(first["state"]["pages"]) == set(stamps) and "courses/10/pages/week-2-notes" not in opened_first.asked,
          "where the Pages list is visible, every module page gets a stamp, opened or not")
    edit = look(Scripted(week_routes("week-2-notes")), first["state"])
    check([(m["title"], m["change"]) for m in edit["res"]["new_or_changed_materials"]] == [("Week 2 Notes", "updated")],
          "an edit to a page that was never opened is noticed through the Pages list")

    def handout_routes(with_meta):
        table = {"courses/10/modules": one_module([item(1000, "File", "Lecture 1.pdf", content_id=100),
                                                   item(1001, "File", "Lab 2 handout.pdf", content_id=101)]),
                 "courses/10/files/100": meta(100, "Lecture 1.pdf"), "courses/10/assignments": (200, [])}
        if with_meta:
            table["courses/10/files/101"] = meta(101, "Lab 2 handout.pdf", created_at=at(hours=-2))
        return table
    before = {"code": "x", "i": q.enc_ids([1000]), "f": q.enc_ids([100]), "l": "", "docs": {}, "pages": {}, "syl": "",
              "t": at(days=-1), "seen": at(days=-1)}
    day1 = look(Scripted(handout_routes(False)), before)
    day2 = look(Scripted(handout_routes(True), {101: pdf}), day1["state"])
    check(day1["res"]["new_or_changed_materials"][0].get("note", "").startswith("could not be read today")
          and 1001 not in q.dec_ids(day1["state"]["i"]) and day1["state"]["docs"] == {"N1001": -1}
          and day2["res"]["new_or_changed_materials"][0].get("read") is True and day2["state"]["docs"] == {},
          "a new file whose details could not be fetched is read on the next run")
    state, notes_seen = before, []
    for _ in range(4):
        tried = look(Scripted(handout_routes(True)), state)          # the download is refused on every run
        notes_seen.append([m.get("note", "") for m in tried["res"]["new_or_changed_materials"]])
        state = tried["state"]
    check([bool(n) for n in notes_seen] == [True, True, True, False] and "three runs" in notes_seen[2][0],
          f"a new file that keeps failing is flagged on three runs, not for ever: {notes_seen}")

    def home_routes(front):
        return {"courses/10/modules": (200, []), "courses/10/assignments": (200, []), "courses/10/front_page": front,
                "courses/10/files/300": meta(300, "ABC101_F26.pdf")}
    front_ok = (200, {"title": "Home", "updated_at": at(days=-5),
                      "body": '<p>Read the <a href="/courses/10/files/300/download">Syllabus</a></p>'})
    home = {"home": "wiki"}
    day0 = look(Scripted(home_routes(front_ok), {300: pdf}), None, course=home)
    day1 = look(Scripted(home_routes((502, None)), {300: pdf}), day0["state"], course=home)
    day2 = look(Scripted(home_routes(front_ok), {300: pdf}), day1["state"], course=home)
    gone = look(Scripted(home_routes((200, {"title": "Home", "updated_at": at(days=-1), "body": "<p>Welcome</p>"})), {300: pdf}),
                day2["state"], course=home)
    check(day0["state"]["docs"] == {"L300": 1} and day1["state"]["docs"] == {"L300": 1}
          and not [d for d in day2["docs"] if d["source_id"] == "doc:10:L300"] and "L300" not in gone["state"]["docs"],
          "a linked syllabus keeps its read mark through a failed morning, and loses it only when the link is gone")

    long_text = ("Course outline\n" + "policy line\n" * 7000 + f"Final assessment: {long_date(MID2)}, 9:00 am - 12:00 pm in EX300\n"
                 + "appendix line\n" * 2000).encode()
    longs = Scripted({"courses/10/modules": one_module([item(1000, "File", "Course Outline.txt", content_id=100),
                                                        item(1001, "File", "Course Schedule.xlsx", content_id=101)]),
                      "courses/10/files/100": meta(100, "Course Outline.txt", **{"content-type": "text/plain"}),
                      "courses/10/files/101": meta(101, "Course Schedule.xlsx", **{"content-type": "application/vnd.ms-excel"}),
                      "courses/10/assignments": (200, [])}, {100: long_text})
    out = look(longs, None)
    doc = next(d for d in out["docs"] if d["source_id"] == "doc:10:1000")
    check(doc["chars"] == 60000 and doc.get("rest_path") and "Final assessment" not in open(doc["path"]).read()
          and "Final assessment" in q.source_text(out["sources"]["doc:10:1000"]) and not out["sources"]["doc:10:1000"].get("partial"),
          "a long document keeps the text after its first part for searching and for checking quotes")
    check([u["title"] for u in out["unread"]] == ["Course Schedule.xlsx"] and out["state"]["docs"].get("101") == 1,
          "a key document that cannot be read is named instead of being skipped silently")

    old_files = {"courses/10/modules": one_module([item(1000 + n, "File", f"Lecture {n}.pdf", content_id=100 + n) for n in range(3)]),
                 **{f"courses/10/files/{100 + n}": meta(100 + n, f"Lecture {n}.pdf") for n in range(3)},
                 "courses/10/assignments": (200, [])}
    empty = {"code": "x", "i": "", "f": "", "l": "", "docs": {}, "pages": {}, "syl": "", "t": at(days=-1), "seen": at(days=-1)}
    check(not look(Scripted(old_files), dict(empty, nm=1))["res"]["new_or_changed_materials"]
          and len(look(Scripted(old_files), dict(empty, nm=3))["res"]["new_or_changed_materials"]) == 3,
          "modules that were refused once are a first look when they appear; ones refused for long are new")
    refused = look(Scripted({"courses/10/modules": (403, None), "courses/10/assignments": (200, [])}), None)
    check(refused["state"].get("nm") == 1 and refused["errors"] == [], "a first look without Modules is remembered as one refusal")

    # ---------------------------------------------------------------- whole fetches with something failing
    def fetch_with(mode, state_text_in, *extra):
        State.mode = mode
        run = Run(port)
        if state_text_in is None:
            proc = run.fetch("--state-file", "none", *extra)
        else:
            run.write_state(state_text_in)
            proc = run.fetch("--state-file", run.state_path, *extra)
        State.mode = "ok"
        return proc, json.loads(run.read("run.json")), json.loads(run.read("digest.json"))

    State.scenario = "A"
    base_state = json.loads(state_text)
    fresh = dict(base_state, saved=at(hours=-20), t={"ann": at(hours=-20), "feed": at(hours=-20)})
    fresh["courses"]["10"]["t"] = at(hours=-20)
    stale = json.loads(json.dumps(fresh))
    stale["t"]["ann"] = stale["courses"]["10"]["t"] = at(days=-5)
    _, run_a, dig_a = fetch_with("ann500", json.dumps(fresh))
    _, run_b, _ = fetch_with("ann500", json.dumps(stale))
    check(run_a["state"]["t"]["ann"] == fresh["t"]["ann"] and any("announcements" in e for e in dig_a["errors"])
          and run_b["state"]["t"]["ann"] > at(hours=-1),
          "a failed announcements call keeps its mark for the next run, but not for ever")
    _, run_a, _ = fetch_with("asg500", json.dumps(fresh))
    _, run_b, _ = fetch_with("asg500", json.dumps(stale))
    check(run_a["state"]["courses"]["10"]["t"] == fresh["courses"]["10"]["t"] and "10" not in run_a["asg_ok"]
          and "20" in run_a["asg_ok"] and run_b["state"]["courses"]["10"]["t"] > at(hours=-1),
          "a course whose assignments call failed keeps its own mark, but not for ever")
    proc, run_f, dig_f = fetch_with("fav503", json.dumps(fresh))
    check([c["short"] for c in dig_f["courses"]] == ["ABC101", "HUB"] and any("dashboard course list" in e for e in dig_f["errors"])
          and set(run_f["state"]["courses"]) == {"10", "20"},
          "if the dashboard list fails, the run keeps to the courses on file and says so")
    _, run_m, dig_m = fetch_with("modhtml", json.dumps(fresh))
    check(any("modules HTTP 0" in e for e in dig_m["errors"])
          and run_m["state"]["courses"]["10"]["i"] == fresh["courses"]["10"]["i"]
          and run_m["state"]["courses"]["10"]["docs"] == fresh["courses"]["10"]["docs"],
          "an answer that is not a list is a failure, not an empty course")
    with_gone = json.loads(json.dumps(fresh))
    with_gone["cal"]["ev"]["abc101-midterm"]["st"] = "gone"
    _, _, dig_g = fetch_with("ok", json.dumps(with_gone))
    known_g = {k["key"]: k for k in dig_g["calendar"]["known_events"]}
    check(known_g["abc101-midterm"].get("removed_by_student") is True and not known_g["abc101-midterm"]["in_calendar"]
          and known_g["abc101-unsure"].get("unconfirmed"),
          "an entry the student removed is still named to the assistant, so its key is used again")
    proc = Run(port).fetch("--calendar", "CAL")
    check(proc.returncode == 4 and "bad command line" in proc.stdout, "a bad command line is not mistaken for an expired token")
    check(q.sanitise_state({q.STATE_KEY: 2, "cal": {"ev": {"a": {"d": "2030-01-01", "k": ["test"], "st": {"x": 1},
                                                                "doubt": {"d": "2030-02-01", "s": "18:10", "why": "w"}},
                                                          "b": {"d": "2030-01-02", "st": "confirm", "id": "E", "why": "x"}},
                                           "daily_day": "2030-01-01"}})["cal"]
          == {"ev": {"a": dict(entry(k="other", st="pending", d="2030-01-01", t="", c="", h=""),
                               doubt={"d": "2030-02-01", "s": "18:10", "e": "", "loc": "", "why": "w", "since": "", "from": "", "url": ""}),
                     "b": dict(entry(k="other", st="confirm", d="2030-01-02", t="", c="", h=""), why="x")},
              "daily": None, "daily_day": "2030-01-01", "reconciled": None, "on": False},
          "odd values in the memory are cleaned; an unconfirmed date can never carry a calendar id")
    rk = Run(port)
    codes = [rk.fetch().returncode, rk.fetch().returncode]
    rk.transcript = os.path.join(rk.tmp, "next-session.jsonl")
    open(rk.transcript, "w").close()
    codes.append(rk.fetch().returncode)
    check(codes == [11, 0, 11], f"the memory is asked for once in every session, also in a folder that is kept: {codes}")

    # ---------------------------------------------------------------- plan: one entry per thing
    def listing_call(events, tid="l1", args=None, late=0):
        return tool_call(tid, "mcp__Google_Calendar__list_events", args or wide, json.dumps({"events": events}), late=late)

    def shown(eid, key, ent, start=None, end=None):
        """One of our entries as the calendar lists it: our own title and text, at the given time."""
        args = q.ev_args(key, ent, "America/Toronto")
        return listed(eid, key, start or ent["d"], end, summary=args["summary"], description=args["description"])

    def planned(run):
        proc = run.cmd("plan")
        plan = json.loads(run.read("plan.json")) if proc.returncode == 0 else {"ops": [], "state": {"cal": {"ev": {}}}, "notes": {}}
        return proc, plan, plan["state"]["cal"]["ev"], [(o["tool"], o["key"]) for o in plan["ops"]]

    def due_at(day, hh=23, mm=59):
        local = datetime(day.year, day.month, day.day, hh, mm, tzinfo=q.ZoneInfo("America/Toronto"))
        return local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def quercus(title, day, course="ABC101H1 S LEC0101", aid=7):
        return {"when": due_at(day), "end": None, "all_day": False, "title": title, "course": course,
                "url": f"https://q.example/courses/10/assignments/{aid}", "location": None, "timed": False}

    def prop(key, title, day, line, kind="deadline", **kw):
        return dict({"key": key, "course": "ABC101", "kind": kind, "title": title, "confidence": "high",
                     "date": day.isoformat(), "weekday": f"{day:%A}", "source_id": "ann:1", "quote": line}, **kw)

    ps3 = entry(id="E3", c="ABC101", k="deadline", t="Problem Set 3", d=QUIZ.isoformat(), src="ann:0")
    ps4_line = f"Problem Set 4 is due {long_date(QUIZ)}"
    run = planning({"abc101-ps3": dict(ps3)}, {"ann:1": {"text": ps4_line}}, [prop("abc101-ps4", "Problem Set 4", QUIZ, ps4_line)],
                   calls=[listing_call([shown("E3", "abc101-ps3", ps3)])])
    _, _, led, ops = planned(run)
    check(set(led) == {"abc101-ps3", "abc101-ps4"} and ("create_event", "abc101-ps4") in ops,
          "two numbered items on one day stay two entries")

    ps1_line = f"Problem Set 1 due {long_date(QUIZ)}"
    both = [prop("abc101-problem-set-1", "Problem Set 1", QUIZ, ps1_line),
            {"key": "abc101-ps1", "course": "ABC101", "kind": "deadline", "title": "Problem Set 1", "source_id": "asg:7"}]
    for label, order in (("document first", both), ("Quercus item first", both[::-1])):
        run = planning({}, {"ann:1": {"text": ps1_line}}, order, calls=[listing_call([])], dated={"asg:7": quercus("Problem Set 1", QUIZ)})
        _, _, led, ops = planned(run)
        check(len(led) == 1 and len([o for o in ops if o[0] == "create_event" and o[1] != "daily"]) == 1
              and next(iter(led.values()))["src"] == "asg:7" and next(iter(led.values()))["due"] == "23:59",
              f"a deadline named by a document and by Quercus in one run becomes one entry ({label})")
    tracked = entry(id="E7", c="ABC101", k="deadline", t="Problem Set 1", d=QUIZ.isoformat(), due="23:59", src="asg:7",
                    url="https://q.example/courses/10/assignments/7", cal=[QUIZ.isoformat(), "", ""])
    run = planning({"abc101-ps1": dict(tracked)}, {"ann:1": {"text": ps1_line}}, [both[0]],
                   calls=[listing_call([shown("E7", "abc101-ps1", tracked)])], dated={"asg:7": quercus("Problem Set 1", QUIZ)})
    _, _, led, ops = planned(run)
    check(set(led) == {"abc101-ps1"} and led["abc101-ps1"]["due"] == "23:59" and led["abc101-ps1"]["src"] == "asg:7"
          and ops == [("update_event", "daily")],
          "a document that repeats a deadline Quercus already tracks adds nothing and changes nothing")

    run = planning({"abc101-midterm": dict(mid)}, {}, [{"key": "abc101-midterm", "course": "ABC101", "kind": "test",
                                                        "title": "Midterm Test", "source_id": "asg:8"}],
                   dated={"asg:8": quercus("Midterm Test", MID, aid=8)})
    _, _, led, ops = planned(run)
    check(led["abc101-midterm"]["s"] == "18:10" and led["abc101-midterm"]["src"] == "doc:1" and ops == [("update_event", "daily")],
          "a Quercus due date never replaces a timed entry made from a document")

    adopted = entry(id="E1", c="ABC101", k="test", t="Midterm Test", d=MID.isoformat(), s="18:10", e="20:00", loc="EX100",
                    cal=[MID.isoformat(), "18:10", "20:00"], adopted=True)
    again = prop("abc101-midterm", "Midterm Test", MID, MID_LINE, kind="exam", start="18:10", end="20:00", location="EX100")
    run = planning({"abc101-midterm-test": dict(adopted)}, {"ann:1": {"text": MID_LINE}}, [again],
                   calls=[listing_call([shown("E1", "abc101-midterm-test", adopted, at_local(MID, "18:10"), at_local(MID, "20:00"))])])
    _, _, led, ops = planned(run)
    check(set(led) == {"abc101-midterm-test"} and not any(o[0] == "create_event" for o in ops),
          "after a lost memory, the same exam under a new key and another kind is not made twice")
    removed = entry(id="E5", c="ABC101", k="deadline", t="Lab 3", d=QUIZ.isoformat(), st="gone")
    lab_line = f"Lab 3 report due {long_date(QUIZ)}"
    run = planning({"abc101-lab-3": dict(removed)}, {"ann:1": {"text": lab_line}},
                   [prop("abc101-lab3", "Lab 3", QUIZ, lab_line, kind="lab")], calls=[listing_call([])])
    _, _, led, ops = planned(run)
    check(set(led) == {"abc101-lab-3"} and led["abc101-lab-3"]["st"] == "gone" and not any(o[0] == "create_event" and o[1] != "daily" for o in ops),
          "an entry the student removed is not made again under another key")

    # ---------------------------------------------------------------- plan: checks on keys and source ids
    run = planning({}, {}, [{"key": "abc101-ps1", "course": "ABC101", "kind": "deadline", "title": "Problem Set 1", "source_id": "asg:9"}],
                   calendar=False, dated={"asg:9": quercus("Lab 3 report", QUIZ, course="XYZ202H1 S LEC0101", aid=9)})
    proc, plan, led, _ = planned(run)
    check(led["abc101-ps1"]["st"] == "confirm" and not led["abc101-ps1"].get("id") and "looks like something else" in run.read("final.md")
          and "refused today" in proc.stdout and not any(o["key"] == "abc101-ps1" for o in plan["ops"]),
          "a source id that belongs to another Quercus item is refused: its date is kept as unconfirmed, never written")
    exam = entry(id="E1", c="ABC101", k="exam", t="Final Exam", d=MID.isoformat(), s="09:00", e="12:00",
                 cal=[MID.isoformat(), "09:00", "12:00"])
    other_line = f"XYZ202 final exam: {long_date(QUIZ)}, 2:00 pm - 5:00 pm"
    run = planning({"final-exam": dict(exam)}, {"ann:1": {"text": other_line}},
                   [prop("final-exam", "Final Exam", QUIZ, other_line, kind="exam", course="XYZ202", start="14:00", end="17:00")],
                   calendar=False)
    _, _, led, _ = planned(run)
    filed = [k for k, e in led.items() if e["st"] == "confirm"]
    check(led["final-exam"]["d"] == MID.isoformat() and led["final-exam"]["c"] == "ABC101" and len(filed) == 1
          and led[filed[0]]["c"] == "XYZ202" and "already used for ABC101 Final Exam" in run.read("final.md"),
          "a key that belongs to another course's entry cannot move that entry")
    lab_a, lab_b = (f"Lab {n}: {long_date(day)}" for n, day in ((1, QUIZ), (2, MID)))
    run = planning({}, {"ann:1": {"text": lab_a + "\n" + lab_b}},
                   [prop("abc101-lab", "Lab 1", QUIZ, lab_a, kind="lab"), prop("abc101-lab", "Lab 2", MID, lab_b, kind="lab")],
                   calendar=False)
    proc, _, led, _ = planned(run)
    check(led["abc101-lab"]["t"] == "Lab 1" and len([e for e in led.values() if e["st"] == "confirm" and e["t"] == "Lab 2"]) == 1
          and "ABC101 Lab 2" in run.read("final.md"), "one key used for two dates loses neither of them silently")

    # ---------------------------------------------------------------- plan: what a source takes back or changes
    tba = f"Midterm Test: {long_date(MID)}, time and room to be announced"
    held = dict(mid, q=MID_LINE)
    run = planning({"abc101-midterm": dict(held)}, {"doc:1": {"text": "Revised outline\n" + tba}},
                   [prop("abc101-midterm", "Midterm Test", MID, tba, kind="test", source_id="doc:1")],
                   calls=[listing_call([shown("E1", "abc101-midterm", held, at_local(MID, "18:10"), at_local(MID, "20:00"))])],
                   reread=["doc:1"])
    _, plan, led, ops = planned(run)
    check(led["abc101-midterm"]["s"] == "" and led["abc101-midterm"]["loc"] == "" and ("update_event", "abc101-midterm") in ops
          and "no longer gives the time and room" in run.read("final.md")
          and next(o for o in plan["ops"] if o["key"] == "abc101-midterm")["args"]["allDay"] is True,
          "a time and room that the entry's own source withdrew are taken off the entry, and the reply says so")

    quiz_ent = entry(id="E2", c="ABC101", k="quiz", t="Quiz 1", d=QUIZ.isoformat(), src="doc:1", q=QUIZ_LINE)
    run = planning({"abc101-midterm": dict(held), "abc101-quiz-1": dict(quiz_ent)},
                   {"doc:1": {"text": "Revised outline\n" + MID2_LINE + "\n" + QUIZ_LINE}}, [], calendar=False, reread=["doc:1"])
    planned(run)
    final = run.read("final.md")
    check("Possibly removed" in final and "Midterm Test" in final.split("Possibly removed")[1] and "Quiz 1" not in final,
          "only a date whose own line is gone from a re-read document is called possibly removed")

    unsure = prop("abc101-midterm", "Midterm Test", MID2, MID2_LINE, kind="test", source_id="doc:1", confidence="low",
                  start="18:10", end="20:00", location="EX200")
    run = planning({"abc101-midterm": dict(held)}, {"doc:1": {"text": "Revised outline\n" + MID2_LINE}}, [unsure],
                   calendar=False, reread=["doc:1"])
    _, _, led, _ = planned(run)
    final = run.read("final.md")
    doubted = led["abc101-midterm"]
    check(doubted["d"] == MID.isoformat() and doubted.get("doubt", {}).get("d") == MID2.isoformat()
          and "may give a new date" in final and q.day_label(MID2) in final and "Possibly removed" not in final
          and json.loads(run.read("site/today.json"))["upcoming"][0].get("doubt"),
          "a new date that could not be verified is flagged on the entry it concerns, and repeated")
    sure = dict(unsure, confidence="high")
    run = planning({"abc101-midterm": dict(doubted)}, {"doc:1": {"text": "Revised outline\n" + MID2_LINE}}, [sure], calendar=False)
    _, _, led, _ = planned(run)
    check(led["abc101-midterm"]["d"] == MID2.isoformat() and "doubt" not in led["abc101-midterm"]
          and "Changed date" in run.read("final.md"), "the flag goes when the new date is confirmed")
    waiting_ent = dict(entry(c="ABC101", k="quiz", t="Quiz 1", d=QUIZ.isoformat(), st="confirm", h=""),
                       why="the assistant was not sure about this date", since=(TODAY - timedelta(days=8)).isoformat())
    run = planning({"abc101-quiz-1": dict(waiting_ent)}, {}, [], calendar=False)
    planned(run)
    check("Dates to confirm" not in run.read("final.md")
          and json.loads(run.read("site/today.json"))["upcoming"][0].get("unconfirmed"),
          "an unconfirmed date leaves the reply after a week but stays on the page")
    run = planning({"abc101-quiz-1": dict(waiting_ent)}, {"ann:1": {"text": QUIZ_LINE}},
                   [prop("abc101-quiz-1", "Quiz 1", QUIZ, QUIZ_LINE, kind="quiz")], calendar=False)
    _, _, led, _ = planned(run)
    check(led["abc101-quiz-1"]["st"] == "pending" and "why" not in led["abc101-quiz-1"] and "New date" in run.read("final.md"),
          "an unconfirmed date becomes a normal one when a later reading confirms it")

    # ---------------------------------------------------------------- plan: the student's own changes, and ours
    theirs = entry(id="E7", c="ABC101", k="deadline", t="PS1", d=(QUIZ - timedelta(days=2)).isoformat(), due="23:59", st="user",
                   src="asg:7", url="https://q.example/courses/10/assignments/7")
    run = planning({"abc101-ps1": dict(theirs)}, {}, [], calendar=False, dated={"asg:7": quercus("PS1", QUIZ + timedelta(days=3))})
    _, _, led, _ = planned(run)
    said = "the source now says" in run.read("final.md")
    run = planning({"abc101-ps1": dict(led["abc101-ps1"])}, {}, [], calendar=False, dated={"asg:7": quercus("PS1", QUIZ + timedelta(days=3))})
    planned(run)
    check(said and led["abc101-ps1"]["d"] == theirs["d"] and "the source now says" not in run.read("final.md"),
          "when Quercus moves a deadline whose entry the student owns, the student is told once")
    lab1 = entry(id="E9", c="ABC101", k="deadline", t="Lab 1 report", d=QUIZ.isoformat(), due="23:59", src="asg:9",
                 url="https://q.example/courses/10/assignments/9")
    run = planning({"abc101-lab1": dict(lab1)}, {}, [], calendar=False, asg_ok=["10"])
    _, _, led, _ = planned(run)
    told = "no longer lists it" in run.read("final.md")
    run = planning({"abc101-lab1": dict(led["abc101-lab1"])}, {}, [], calendar=False, asg_ok=["10"])
    planned(run)
    quiet = planning({"abc101-lab1": dict(lab1)}, {}, [], calendar=False, asg_ok=[])
    planned(quiet)
    check(told and "no longer lists it" not in run.read("final.md") and "no longer lists it" not in quiet.read("final.md"),
          "a deadline that vanished from Quercus is reported once, and only if its course was read")

    in_sync = dict(mid, q=MID_LINE)
    moved_prop = prop("abc101-midterm", "Midterm Test", MID2, MID2_LINE, kind="test", start="18:10", end="20:00", location="EX200")
    run = planning({"abc101-midterm": dict(in_sync)}, {"ann:1": {"text": MID2_LINE}}, [moved_prop])
    proc = run.cmd("plan")
    check(proc.returncode == 10, "an update waits for a fresh look at the calendar, just like a new entry")
    run.say(listing_call([shown("E1", "abc101-midterm", in_sync, at_local(MID, "18:10"), at_local(MID, "20:00"))]))
    _, plan, led, ops = planned(run)
    args = next(o for o in plan["ops"] if o["key"] == "abc101-midterm")["args"]
    check(args["allDay"] is False and args["eventId"] == "E1" and args["startTime"] == f"{MID2}T18:10:00" and "summary" in args,
          "a timed update says that the entry is not all-day")
    run = planning({"abc101-midterm": dict(in_sync)}, {"ann:1": {"text": MID2_LINE}}, [moved_prop],
                   calls=[listing_call([shown("E1", "abc101-midterm", in_sync, at_local(MID, "17:30"), at_local(MID, "19:30"))])])
    _, _, led, ops = planned(run)
    check(led["abc101-midterm"]["st"] == "user" and led["abc101-midterm"]["s"] == "17:30" and ops == [("update_event", "daily")]
          and "you changed this entry" in run.read("final.md"),
          "a time the student changed since the last run is found before any update is sent")
    run = planning({"abc101-midterm": dict(in_sync)}, {"ann:1": {"text": MID2_LINE}}, [moved_prop],
                   calls=[listing_call([shown("E1", "abc101-midterm", in_sync, at_local(MID2, "18:10"), at_local(MID2, "20:00"))])])
    _, _, led, ops = planned(run)
    check(led["abc101-midterm"]["st"] == "ok" and led["abc101-midterm"]["d"] == MID2.isoformat()
          and "you changed this entry" not in run.read("final.md"),
          "an update of ours from a run whose memory was lost is not taken for the student's edit")
    newer = dict(in_sync, d=MID2.isoformat(), loc="EX200", cal=[MID2.isoformat(), "18:10", "20:00"])
    newer["h"] = q.ev_hash(newer)
    run = planning({"abc101-midterm": dict(newer)}, {}, [],
                   calls=[listing_call([shown("E1", "abc101-midterm", in_sync, at_local(MID, "18:10"), at_local(MID, "20:00"))]),
                          tool_call("u1", "mcp__Google_Calendar__update_event", {"eventId": "E1", "startTime": "x"},
                                    json.dumps({"id": "E1"}), late=5)])
    _, _, led, _ = planned(run)
    check(led["abc101-midterm"]["st"] == "ok" and led["abc101-midterm"]["d"] == MID2.isoformat(),
          "a listing taken before one of our own writes is not used to judge that entry")

    noted = listed("E1", "abc101-midterm", at_local(MID, "18:10"), at_local(MID, "20:00"),
                   summary=q._plain(q.ev_summary(mid)),
                   description="\n".join(["Test: Midterm Test (ABC101)", "When: x", "", "Added automatically from Quercus. Check it.",
                                          f"{q.MARK} id abc101-midterm", "Bring calculator + student card"]))
    cal = {"ev": {"abc101-midterm": dict(in_sync)}, "daily": None}
    notes = {"kept": []}
    full = {"complete": True, "start": TODAY.isoformat(), "end": (TODAY + timedelta(days=333)).isoformat(), "events": [noted]}
    q.reconcile(cal, full, tz, notes)
    q.reconcile(cal, full, tz, notes)
    check(q.tag_of(noted["description"]) is None and cal["ev"]["abc101-midterm"]["st"] == "ok"
          and cal["ev"]["abc101-midterm"].get("kt") == "notes" and len(notes["kept"]) == 1,
          "an entry the student wrote a note into stays ours to move, and its text becomes theirs to keep")
    for kept, wants_title in (("notes", True), ("title", False), (True, False)):
        run = planning({"abc101-midterm": dict(in_sync, kt=kept)}, {"ann:1": {"text": MID2_LINE}}, [moved_prop],
                       calls=[listing_call([noted])])
        _, plan, _, _ = planned(run)
        args = next(o for o in plan["ops"] if o["key"] == "abc101-midterm")["args"]
        check(("summary" in args) == wants_title and "description" not in args and args["startTime"] == f"{MID2}T18:10:00"
              and args["location"] == "EX200", f"an update keeps the student's own text (kept: {kept})")
    check(q.tag_of(f"<p>Test: T (X)</p><p>When: x</p><br>{q.MARK} id abc-1<br>") == "abc-1"
          and q.tag_of(f"{q.MARK} id abc-1\nmy note") is None and not q.student_text(
              {"summary": q._plain(q.ev_summary(mid)), "description": q.ev_args("abc101-midterm", mid, "America/Toronto")["description"]}, mid),
          "the tag is found in HTML too; our own text is never taken for the student's")

    # ---------------------------------------------------------------- plan: calls that fail, pages, the daily entry
    stuck = entry(c="ABC101", k="test", t="Midterm Test", d=MID.isoformat(), st="pending", h="", tries=4)
    for tries, wants_op, wants_note in ((4, False, True), (6, False, False), (10, True, False)):
        run = planning({"abc101-midterm": dict(stuck, tries=tries)}, {}, [], calls=[listing_call([])])
        _, _, led, ops = planned(run)
        check((("create_event", "abc101-midterm") in ops) == wants_op and ("after 4 tries" in run.read("final.md")) == wants_note
              and led["abc101-midterm"]["tries"] == (tries if wants_op else tries + 1),
              f"after four failures an entry is tried once a week (tries={tries})")
    for label, daily_ok, tries_in, tries_out, words in (("another call worked", True, 3, 4, "could not save after 4 tries"),
                                                         ("nothing worked", False, 3, 3, "will retry next run")):
        run = planning({"abc101-midterm": dict(stuck, tries=tries_in)}, {}, [], calls=[listing_call([])])
        _, plan, _, _ = planned(run)
        for n, op in enumerate(plan["ops"]):
            good = op["key"] == "daily" and daily_ok
            run.say(tool_call(f"w{n}", "mcp__Google_Calendar__" + op["tool"], op["args"],
                              json.dumps({"id": "D1"}) if good else "Backend error", error=not good))
        run.cmd("finish")
        after = json.loads(run.read("site/state.json"))["cal"]
        check(after["ev"]["abc101-midterm"]["tries"] == tries_out and words in run.read("final.md")
              and (after.get("daily_day") == TODAY.isoformat()) == daily_ok,
              f"a failed write counts against the entry only when the calendar itself was working ({label})")

    same_day = [listed(f"s{n}", f"zz-{n}", day_a.isoformat()) for n in range(3)]
    from_a = dict(wide, startTime=f"{day_a}T00:00:00")
    run = planning({}, {"ann:1": {"text": QUIZ_LINE}}, [new_quiz],
                   calls=[tool_call("l1", "mcp__Google_Calendar__list_events", wide,
                                    json.dumps({"events": same_day[:2], "nextPageToken": "t0"})),
                          tool_call("l2", "mcp__Google_Calendar__list_events", from_a,
                                    json.dumps({"events": same_day[:2], "nextPageToken": "tok-A_1"}))])
    proc = run.cmd("plan")
    check(proc.returncode == 10 and 'pageToken "tok-A_1"' in proc.stdout and f"startTime {day_a}T00:00:00" in proc.stdout,
          "a page that cannot move on by day is continued by its token")
    run.say(tool_call("l3", "mcp__Google_Calendar__list_events", dict(from_a, pageToken="tok-A_1"), json.dumps({"events": same_day[2:]})))
    proc, plan, led, _ = planned(run)
    check(proc.returncode == 0 and {"zz-0", "zz-1", "zz-2"} <= set(led) and plan["state"]["cal"].get("reconciled"),
          "the token page completes the list")

    yesterday = (TODAY - timedelta(days=1)).isoformat()
    for label, day, wanted in (("deleted yesterday", yesterday, "create_event"),
                               ("last made long ago", (TODAY - timedelta(days=9)).isoformat(), "update_event")):
        run = planning({}, {}, [], calls=[listing_call([])], cal={"daily_day": day})
        _, _, _, ops = planned(run)
        check(ops == [(wanted, "daily")], f"a to-do entry that is gone from the calendar is made again the same morning ({label})")
    run = planning({}, {}, [], calls=[listing_call([listed("D1", "daily", yesterday)])], cal={"daily_day": yesterday})
    check(planned(run)[3] == [("update_event", "daily")], "a to-do entry that is still there is moved to today")

    # ---------------------------------------------------------------- third review: sources that disagree, lost records
    ps1_q = entry(id="E7", c="ABC101", k="deadline", t="Problem Set 1", d=QUIZ.isoformat(), due="23:59", src="asg:7",
                  url="https://q.example/courses/10/assignments/7", cal=[QUIZ.isoformat(), "", ""])
    later = QUIZ + timedelta(days=7)
    ext_line = f"The deadline for Problem Set 1 is extended to {long_date(later)}"
    ext = prop("abc101-ps1", "Problem Set 1", later, ext_line)
    run = planning({"abc101-ps1": dict(ps1_q)}, {"ann:1": {"text": ext_line, "title": "PS1 extension", "url": "https://q.example/a/1"}},
                   [ext], calls=[listing_call([shown("E7", "abc101-ps1", ps1_q)])], dated={"asg:7": quercus("Problem Set 1", QUIZ)})
    proc, _, led, ops = planned(run)
    final = run.read("final.md")
    check(led["abc101-ps1"]["d"] == QUIZ.isoformat() and led["abc101-ps1"].get("doubt", {}).get("d") == later.isoformat()
          and ops == [("update_event", "daily")] and "but Quercus itself still lists" in final and q.day_label(later) in final
          and "refused today" not in proc.stdout,
          "an announcement that disagrees with the Quercus item is not dropped: the entry is flagged")
    run = planning({"abc101-ps1": dict(led["abc101-ps1"])}, {}, [], calendar=False, dated={"asg:7": quercus("Problem Set 1", QUIZ)})
    _, _, led2, _ = planned(run)
    check(led2["abc101-ps1"].get("doubt", {}).get("d") == later.isoformat() and "Check which one is right" in run.read("final.md"),
          "the flag outlives the next morning's Quercus sync")
    run = planning({"abc101-ps1": dict(led["abc101-ps1"])}, {}, [], calendar=False, dated={"asg:7": quercus("Problem Set 1", later)})
    _, _, led3, _ = planned(run)
    check(led3["abc101-ps1"]["d"] == later.isoformat() and "doubt" not in led3["abc101-ps1"], "and goes when Quercus itself moves")
    run = planning({"abc101-ps1": dict(ps1_q)}, {"ann:1": {"text": ext_line}}, [ext],
                   calls=[listing_call([shown("E7", "abc101-ps1", ps1_q, later.isoformat())])],
                   dated={"asg:7": quercus("Problem Set 1", QUIZ)})
    _, _, led, ops = planned(run)
    check(led["abc101-ps1"]["st"] == "user" and led["abc101-ps1"]["d"] == later.isoformat() and ops == [("update_event", "daily")]
          and "doubt" not in led["abc101-ps1"],
          "an entry the student already moved to the announced date is not moved back")

    pairs = [("Lab 1 report", "Lab 01 Report", True), ("Homework 5", "HW05", True), ("Term Test 1", "Term Test (Feb 25)", True),
             ("Midterm 1", "Midterm - 15%", True), ("Assignment 2", "Assignment #02 (due Feb 12)", True),
             ("Lab 1", "Lab 10", False), ("Problem Set 1", "Lab 3 report", False), ("Quiz", "Quiz 4", True)]
    wrong = [(mine, theirs) for mine, theirs, same in pairs
             if (q.item_mismatch({"t": mine, "c": "ABC101"}, {"title": theirs, "course": "ABC101H1 S"}) is None) != same]
    check(not wrong and q.item_mismatch({"t": "Lab 1", "c": "XYZ202"}, {"title": "Lab 1", "course": "ABC101H1 S"}),
          f"a Quercus item is matched by its number, however it is written: {wrong}")

    labs = [prop("abc101-lab", f"Lab {n}", QUIZ + timedelta(days=7 * n), f"Lab {n} | {(QUIZ + timedelta(days=7 * n)).day}", kind="lab", weekday="")
            for n in range(1, 5)]
    run = planning({}, {"ann:1": {"text": "\n".join(lab["quote"] for lab in labs)}}, labs, calendar=False)
    proc, _, led, _ = planned(run)
    check(sorted(e["t"] for e in led.values() if e["st"] == "confirm") == ["Lab 1", "Lab 2", "Lab 3", "Lab 4"]
          and proc.stdout.count("refused today:") == 4, "several refused dates under one key are all kept")
    plain = prop("abc101-quiz-1", "Quiz 1", QUIZ, QUIZ_LINE, kind="quiz")
    room_line = f"Quiz 1: {long_date(QUIZ)}, 2:10 pm - 3:00 pm in BA1130"
    full = prop("abc101-quiz-1", "Quiz 1", QUIZ, room_line, kind="quiz", start="14:10", end="15:00", location="BA1130")
    run = planning({}, {"ann:1": {"text": QUIZ_LINE + "\n" + room_line}}, [plain, full], calendar=False)
    _, _, led, _ = planned(run)
    check(led["abc101-quiz-1"]["s"] == "14:10" and led["abc101-quiz-1"]["loc"] == "BA1130",
          "one key listed twice for one day keeps the fuller mention")
    slip = prop("abc101-midterm", "Midterm Test", MID, MID_LINE, kind="test", start="18:00", end="20:00", location="EX100")
    run = planning({}, {"ann:1": {"text": MID_LINE}}, [slip], calendar=False)
    proc, _, led, _ = planned(run)
    check("refused today: ABC101 Midterm Test" in proc.stdout and "the date itself was accepted" in proc.stdout
          and led["abc101-midterm"]["s"] == "" and "run plan once more" in proc.stdout,
          "a time that was left out is shown to the assistant, so that it can be corrected the same morning")
    again_out = planned(run)[0].stdout
    check("already corrected once" in again_out and "run plan once more" not in again_out, "the invitation to correct the list is given once a morning")
    many = [prop(f"abc101-hw-{n}", f"Homework {n}", QUIZ, f"Homework {n} due {long_date(QUIZ)}") for n in range(1, 406)]
    run = planning({}, {"ann:1": {"text": "\n".join(m["quote"] for m in many)}}, many, calendar=False)
    planned(run)
    check("5 more dated items were listed" in run.read("final.md"), "items beyond what one run takes in are counted, not dropped silently")

    cal = {"ev": {"abc101-quiz-1": dict(waiting_ent)}, "daily": None}
    q.reconcile(cal, {"complete": True, "start": TODAY.isoformat(), "end": (TODAY + timedelta(days=333)).isoformat(),
                      "events": [listed("G2", "abc101-quiz-1", QUIZ.isoformat(),
                                        description=f"Quiz: Quiz 1 (ABC101)\nWhen: x\n\n{q.MARK} id abc101-quiz-1")]}, tz, {"kept": []})
    check(cal["ev"]["abc101-quiz-1"]["id"] == "G2" and cal["ev"]["abc101-quiz-1"]["st"] == "ok",
          "an entry that exists in the calendar is taken on even where the memory only holds an unconfirmed date")

    # an entry the listing no longer shows: ask for it by id before calling it deleted
    run = planning({"abc101-midterm": dict(in_sync)}, {}, [], calls=[listing_call([])])
    _, plan, led, ops = planned(run)
    check(ops == [("update_event", "daily")] and led["abc101-midterm"]["miss"] == 1 and led["abc101-midterm"]["st"] == "ok",
          "one list without an entry proves nothing yet")
    own_text = {"id": "E1", "summary": "📚 ABC101 Midterm Test", "description": "Bring a calculator.",
                "start": {"dateTime": at_local(MID, "18:10")}, "end": {"dateTime": at_local(MID, "20:00")}}
    for label, answer, error, want in (
            ("its text was replaced", json.dumps(own_text), False, ("ok", "notes", 2, True)),
            ("it was retitled too", json.dumps(dict(own_text, summary="Midterm!!")), False, ("ok", "title", 2, True)),
            ("the list only missed it", json.dumps(dict(own_text, description=f"Test: Midterm Test (ABC101)\n{q.MARK} id abc101-midterm")), False,
             ("ok", None, 0, False)),
            ("it was moved as well", json.dumps(dict(own_text, start={"dateTime": at_local(MID2, "18:10")}, end={"dateTime": at_local(MID2, "20:00")})),
             False, ("user", "notes", 2, True)),
            ("it was deleted", "The requested event could not be found or has been deleted.", True, ("gone", None, 2, False))):
        run = planning({"abc101-midterm": dict(in_sync, miss=1)}, {}, [], calls=[listing_call([])])
        _, plan, led, ops = planned(run)
        probe = next((o for o in plan["ops"] if o["key"] == "abc101-midterm"), {})
        run.say(tool_call("p1", "mcp__Google_Calendar__update_event", probe.get("args", {}), answer, error=error))
        run.cmd("finish")
        after = json.loads(run.read("site/state.json"))["cal"]["ev"]["abc101-midterm"]
        final = run.read("final.md")
        check(probe.get("args") == {"eventId": "E1", "visibility": "private"}
              and (after["st"], after.get("kt"), after.get("miss", 0)) == want[:3] and ("you rewrote this entry" in final) == want[3]
              and ("removed this entry" in final) == (want[0] == "gone") and ("you changed this entry" in final) == (want[0] == "user")
              and "calendar change" not in final,
              f"an entry missing from two lists is asked for by its id ({label})")
    run = planning({"abc101-midterm": dict(in_sync, miss=4, kt="notes")}, {"ann:1": {"text": MID2_LINE}}, [moved_prop], calls=[listing_call([])])
    _, plan, _, _ = planned(run)
    args = next(o for o in plan["ops"] if o["key"] == "abc101-midterm")["args"]
    check("summary" not in args and "description" not in args and args["startTime"] == f"{MID2}T18:10:00",
          "an entry the list does not show is moved without writing any text into it")

    lab1 = prop("abc101-lab-1", "Lab 1", QUIZ, f"Lab 1: {long_date(QUIZ)}", kind="lab")
    old_args = q.ev_args("abc101-lab", q.normalise_event(dict(lab1, key="abc101-lab"), {"dated": {}, "sources": {"ann:1": {"text": lab1["quote"]}}},
                                                         TODAY, tz)[0], "America/Toronto")
    run = planning({}, {"ann:1": {"text": lab1["quote"]}}, [lab1],
                   calls=[listing_call([]), tool_call("c1", "mcp__Google_Calendar__create_event", old_args,
                                                      json.dumps({"id": "evOLD", "start": {"date": QUIZ.isoformat()},
                                                                  "end": {"date": QUIZ.isoformat()}}), late=3)])
    _, _, led, ops = planned(run)
    check(not any(o[0] == "create_event" and o[1] != "daily" for o in ops) and led.get("abc101-lab", {}).get("id") == "evOLD",
          "an entry created before the list was corrected is found again under its old key")

    # what the reply and the page must carry
    run = planning({"abc101-midterm": dict(in_sync)}, {"ann:1": {"text": MID2_LINE}}, [moved_prop],
                   calls=[listing_call([shown("E1", "abc101-midterm", in_sync, at_local(MID, "18:10"), at_local(MID, "20:00"))])],
                   unread=[{"course": "ABC101", "title": "Course Schedule.xlsx", "reason": "not a readable document type",
                            "url": "https://q.example/x"}])
    _, plan, _, _ = planned(run)
    run.say(tool_call("u1", "mcp__Google_Calendar__update_event", plan["ops"][0]["args"], "Backend error", error=True))
    run.say(tool_call("u2", "mcp__Google_Calendar__update_event", plan["ops"][1]["args"], json.dumps({"id": "D1"})))
    run.cmd("finish")
    page = json.loads(run.read("site/today.json"))
    check("## Not read in full" in run.read("final.md") and "Course Schedule.xlsx" in page["todo_md"]
          and "[Open it yourself](https://q.example/x)" in page["todo_md"] and "## Calendar" in page["todo_md"]
          and page["upcoming"][0].get("calendar_stale") is True and "could not save" in page["todo_md"],
          "unread documents and a failed update reach the reply and the page")
    removed2 = entry(id="E5", c="ABC101", k="quiz", t="Quiz 1", d=QUIZ.isoformat(), st="gone")
    run = planning({"abc101-quiz-1": dict(removed2)}, {"ann:1": {"text": QUIZ_LINE}},
                   [prop("abc101-quiz-1", "Quiz 1", QUIZ + timedelta(days=1), QUIZ_LINE, kind="quiz", confidence="low")], calendar=False)
    _, _, led, _ = planned(run)
    check(led["abc101-quiz-1"]["st"] == "gone", "a refused date for an entry the student removed does not bring it back")
    check(q.cal_event_when({"start": {"date": "2027-13-45"}, "end": {"date": "x"}}, tz)[0] is None
          and q.cal_event_when({"start": {"date": "2027-02-03"}}, tz)[0] == "2027-02-03", "a calendar entry with an impossible date is not given one")
    began = time.time()
    broken_page = q.file_links('<a href="/files/1">' * 30000 + '<a href="/courses/1/files/9/download"><b>Course</b> Syllabus</a>')
    check(broken_page == [(9, "Course Syllabus"), (1, "")] and time.time() - began < 20, "a page full of unclosed links does not stall the run")
    check(q.md_link("x", "javascript:alert(1)") == "x" and q.md_link("x", "https://a.b/c d") == "x" and q.md_link("x", "https://a.b/c)") == "x"
          and q.md_link("a [b]", "https://a.b/c") == "[a (b)](https://a.b/c)", "only plain web addresses become links")
    doubt_state = json.loads(json.dumps(fresh))
    doubt_state["cal"]["ev"]["abc101-midterm"]["doubt"] = {"d": MID2.isoformat(), "s": "18:10", "e": "20:00", "why": "not sure"}
    doubt_state["cal"]["ev"]["abc101-old-quiz"] = dict(entry(id="E8", c="ABC101", k="quiz", t="Quiz 9", d=QUIZ.isoformat()), st="gone")
    proc, _, dig_d = fetch_with("ok", json.dumps(doubt_state))
    known_d = dig_d["calendar"]["known_events"]
    check(next(k for k in known_d if k["key"] == "abc101-midterm").get("may_have_changed"), "a doubted date is marked for the assistant")
    check(any(k.get("removed_by_student") for k in known_d)
          and f"known upcoming dates: {sum(1 for k in known_d if not k.get('removed_by_student'))}." in proc.stdout,
          "an entry the student removed is handed over, but not counted as a known date")
    long_api = Scripted({"announcements": (200, [{"id": 5, "context_code": "course_10", "title": "Exam details", "posted_at": at(hours=-2),
                                                  "message": "<p>" + "word " * 3000 + "</p>", "html_url": "https://q.example/a/5"}])})
    told_long = []
    ann_out = q.announcements(long_api, q.Clock("America/Toronto", 14, NOW - timedelta(hours=24), NOW),
                              [{"id": 10, "code": "ABC101H1 S LEC0101"}], 8000, [], {}, told_long)
    check(ann_out["new"][0]["text_truncated"] and [u["title"] for u in told_long] == ['announcement "Exam details"'],
          "a long announcement that was cut is named")

    # ---------------------------------------------------------------- third review: documents
    link_routes = {"courses/10/modules": one_module([item(1000, "ExternalUrl", "Course Syllabus", external_url="https://docs.example.org/d/1"),
                                                     item(1002, "ExternalUrl", "Exam Schedule", external_url="https://q.example/courses/10/files/302/download?wrap=1"),
                                                     item(1003, "ExternalUrl", "❓ Orientation Quiz (Deadline Sep 9, 23:59)", external_url="https://forms.example.org/r/1"),
                                                     item(1004, "ExternalTool", "Sign up: lab schedule booking", external_url="https://lti.example.org/x"),
                                                     item(1001, "Page", "Lab Schedule", page_url="lab-schedule")]),
                   "courses/10/files/302": meta(302, "exams.pdf"),
                   "courses/10/pages/lab-schedule": (200, {"title": "Lab Schedule", "created_at": at(days=-9), "updated_at": at(days=-9),
                                                           "body": '<p>See <a href="/courses/10/files/300/download">AAA100_W27.pdf</a></p>'}),
                   "courses/10/files/300": meta(300, "AAA100_W27.pdf"), "courses/10/files/301": meta(301, "ABC101_W27.pdf"),
                   "courses/10/assignments": (200, [])}
    tab = {"syllabus_body": '<p><a href="/courses/10/files/301/download">ABC101_W27.pdf</a></p>'}
    out = look(Scripted(link_routes, {300: pdf, 301: pdf, 302: pdf}), None, course=tab)
    again = look(Scripted(link_routes, {300: pdf, 301: pdf, 302: pdf}), out["state"], course=tab)
    check({"doc:10:L300", "doc:10:L301", "doc:10:L302"} <= {d["source_id"] for d in out["docs"] if d.get("path")}
          and [u["title"] for u in out["unread"]] == ["Course Syllabus"] and out["unread"][0]["url"] == "https://docs.example.org/d/1"
          and not again["unread"] and not [d for d in again["docs"] if d.get("path")],
          "a syllabus that is only linked is read where it is a file, and named once where it lives outside Quercus")

    no_v = json.loads(state_text)
    no_v.pop("v")
    State.scenario = "A"
    proc, run_u, dig_u = fetch_with("ok", json.dumps(no_v))
    _, run_u2, dig_u2 = fetch_with("ok", json.dumps(run_u["state"]))
    check("older version" in proc.stdout and {"doc:10:1000", "syl:10", "doc:10:L300"} <= {d["source_id"] for d in dig_u["documents"]}
          and run_u["reread"] == [] and run_u["state"]["v"] == q.MEMORY_VERSION and not dig_u2["documents"],
          "a memory written by an older version reads its documents once more, and only once")

    many_new = {"courses/10/modules": one_module([item(1000 + n, "File", f"Week {n} handout.pdf", content_id=100 + n) for n in range(4)]),
                **{f"courses/10/files/{100 + n}": meta(100 + n, f"Week {n} handout.pdf", created_at=at(hours=-2)) for n in range(4)},
                "courses/10/assignments": (200, [])}
    state, waited, got = dict(empty, nm=3), [], 0
    for _ in range(5):
        slow = look(Scripted(many_new, {100 + n: pdf for n in range(4)}), state, new_files=1)   # one new file fits into a run
        waited.append(sorted(m["title"] for m in slow["res"]["new_or_changed_materials"] if "three runs" in m.get("note", "")))
        got += len([d for d in slow["docs"] if d.get("path")])
        state = slow["state"]
    check(waited == [[], [], [], [], []] and got == 4, f"a new file that only waits for its turn is never given up: {waited}, {got} read")

    gap = json.loads(json.dumps(fresh))
    gap["saved"] = gap["t"]["ann"] = gap["courses"]["10"]["t"] = gap["courses"]["10"]["seen"] = at(days=-5)
    _, run_g, _ = fetch_with("ann500", json.dumps(gap))
    _, run_g2, _ = fetch_with("asg500", json.dumps(gap))
    check(run_g["state"]["t"]["ann"] == gap["t"]["ann"] and run_g2["state"]["courses"]["10"]["t"] == gap["courses"]["10"]["t"],
          "after days without any run, one failed call does not skip what was posted meanwhile")

    refused_dl = Scripted({"courses/10/modules": one_module([item(1000, "File", "Course Syllabus.pdf", content_id=100)]),
                           "courses/10/files/100": meta(100, "Course Syllabus.pdf"), "courses/10/assignments": (200, [])})
    state, told_runs = None, []
    for _ in range(4):
        tried = look(refused_dl, state)
        told_runs.append([u["reason"] for u in tried["unread"]])
        state = tried["state"]
    check(told_runs == [[], [], ["could not be downloaded on three runs"], []] and state["docs"].get("100") == 1,
          f"a key document that cannot be downloaded is given up after three runs and named: {told_runs}")
    one_pdf = {"courses/10/modules": one_module([item(1000, "File", "Course Syllabus.pdf", content_id=100)]),
               "courses/10/files/100": meta(100, "Course Syllabus.pdf"), "courses/10/assignments": (200, [])}
    real_extract = q.extract_pdf
    try:
        for pages_n, text_out, want in ((30, "", "a scan of 30 pages"), (12, "", None),
                                        (80, "Course outline\n" + "word " * 3000, "only its first 80 pages"),
                                        (79, "Course outline\n" + "word " * 3000, None)):
            q.extract_pdf = lambda path, max_pages=80, _t=text_out, _n=pages_n: (_t, _n)
            got = look(Scripted(one_pdf, {100: pdf}), None)
            check([u["reason"][:len(want or "")] for u in got["unread"]] == ([want] if want else []),
                  f"a PDF of {pages_n} pages that is not looked at in full is named: {[u['reason'] for u in got['unread']]}")
    finally:
        q.extract_pdf = real_extract
    wide_text = ("Course outline\n" + ("x" + " " * 400 + "\n") * 700).encode()
    wide = Scripted({"courses/10/modules": one_module([item(1000, "File", "Course Outline.txt", content_id=100)]),
                     "courses/10/files/100": meta(100, "Course Outline.txt", **{"content-type": "text/plain"}),
                     "courses/10/assignments": (200, [])}, {100: wide_text})
    check([u["reason"][:9] for u in look(wide, None)["unread"]] == ["very long"], "a document cut before it was tidied is named too")


    # ---------------------------------------------------------------- third review: smaller rules that had no test
    kept_flags = q.sanitise_state({q.STATE_KEY: 2, "saved": at(), "cal": {"ev": {
        "a": dict(entry(id="E1", c="ABC101", t="Quiz 1", d=QUIZ.isoformat()), kt="notes"),
        "b": dict(entry(id="E2", c="ABC101", t="Quiz 2", d=QUIZ.isoformat()), kt="title"),
        "c": dict(entry(id="E3", c="ABC101", t="Quiz 3", d=QUIZ.isoformat()), kt=True),
        "d": dict(entry(id="E4", c="ABC101", t="Quiz 4", d=QUIZ.isoformat()), kt="yes")}}})["cal"]["ev"]
    check([kept_flags[k].get("kt") for k in "abcd"] == ["notes", "title", True, None],
          "the memory keeps what the student changed in an entry")
    old_confirm = dict(waiting_ent, d=(TODAY - timedelta(days=1)).isoformat())
    old_doubt = dict(in_sync, doubt={"d": (TODAY - timedelta(days=1)).isoformat(), "s": "", "e": "", "why": "x", "since": TODAY.isoformat()})
    run = planning({"abc101-quiz-1": old_confirm, "abc101-midterm": old_doubt}, {}, [], calendar=False)
    _, _, led, _ = planned(run)
    check("abc101-quiz-1" not in led and "doubt" not in led["abc101-midterm"], "a refused date and a doubt that have passed are dropped")
    low_quiz = prop("abc101-quiz-1", "Quiz 1", QUIZ, QUIZ_LINE, kind="quiz", confidence="low")
    early = (TODAY - timedelta(days=3)).isoformat()
    run = planning({"abc101-quiz-1": dict(waiting_ent, since=early)}, {"ann:1": {"text": QUIZ_LINE}}, [low_quiz], calendar=False)
    _, _, led, _ = planned(run)
    check(led["abc101-quiz-1"]["since"] == early, "the week of reminders does not start again when the same date is refused again")
    lows = [prop(f"abc101-quiz-{n}", f"Quiz {n}", QUIZ + timedelta(days=n), f"Quiz {n}: {long_date(QUIZ + timedelta(days=n))}", kind="quiz",
                 confidence="low") for n in range(1, 16)]
    run = planning({}, {"ann:1": {"text": "\n".join(low["quote"] for low in lows)}}, lows, calendar=False,
                   unread=[{"course": "ABC101", "title": f"Schedule {n}.xlsx", "reason": "not a readable document type", "url": ""} for n in range(11)])
    planned(run)
    final = run.read("final.md")
    check("- and 3 more" in final.split("## Not read in full")[0] and "- and 3 more" in final.split("## Not read in full")[1]
          and final.count(": not in your calendar") == 12 and final.count("not a readable document type") == 8,
          "both lists are capped, and say how many more there are")
    edited_doubt = dict(in_sync, st="user", doubt={"d": MID2.isoformat(), "s": "18:10", "e": "20:00", "why": "not sure", "since": TODAY.isoformat(),
                                                    "from": "Announcement", "url": ""})
    run = planning({"abc101-midterm": edited_doubt}, {}, [], calendar=False)
    planned(run)
    check("may give a new date" in run.read("final.md"), "a doubt is shown for an entry the student moved as well")
    open_end = prop("abc101-quiz-1", "Quiz 1", QUIZ, QUIZ_LINE, kind="quiz", start="16:10", confidence="low")
    run = planning({}, {"ann:1": {"text": QUIZ_LINE}}, [open_end], calendar=False)
    planned(run)
    check("4:10 PM:" in run.read("final.md") and "5:10 PM" not in run.read("final.md"), "an end time nobody stated is not shown")
    far = prop("abc101-quiz-9", "Quiz 9", TODAY + timedelta(days=340), "Quiz 9 some day", kind="quiz", confidence="low")
    run = planning({}, {"ann:1": {"text": "Quiz 9 some day"}}, [far], calendar=False)
    _, _, led, _ = planned(run)
    check(led == {}, "a refused date beyond the planning window is not kept")
    reworded = dict(in_sync, src="doc:10:1000", q=MID_LINE)
    new_wording = f"Term Test (midterm) - {MID:%B} {MID.day} ({MID:%A}), 6:10 pm - 8:00 pm, EX100"
    for text_now, flagged in ((new_wording, False), ("Nothing about the test any more.", True),
                              (f"Lecture 12 - {MID:%B} {MID.day}, 9:10 am", True)):
        run = planning({"abc101-midterm": dict(reworded)}, {"doc:10:1000": {"text": text_now}}, [], calendar=False, reread=["doc:10:1000"])
        planned(run)
        check(("Possibly removed" in run.read("final.md")) == flagged, f"a line that was only re-worded is not reported as removed ({text_now[:24]})")

    # ---------------------------------------------------------------- failures
    State.mode = "401"
    proc = Run(port).fetch("--state-file", "none")
    check(proc.returncode == 2 and "expired" in proc.stdout, "401 -> exit 2")
    State.mode = "500"
    proc = Run(port).fetch("--state-file", "none")
    check(proc.returncode == 3, f"users/self 500 -> exit 3 ({proc.returncode})")
    State.mode, State.auth = "ok", {}
    proc = Run(port).fetch("--state-file", "none", token=None)
    check(proc.returncode == 0 and State.auth.get("api") == {None}, "no header sent without QUERCUS_TOKEN")
    check(State.non_get == [], "no non-GET requests in the whole test run")

    server.shutdown()
    print(f"\n{'ALL PASSED' if not failures else f'{len(failures)} FAILED'}")
    return 1 if failures else 0


def _tmp(data, suffix):
    fd, path = tempfile.mkstemp(suffix=suffix)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    return path


if __name__ == "__main__":
    sys.exit(main())
