#!/usr/bin/env python3
"""Offline tests for quercus_digest.py (version 2) against a local mock of Canvas.

Run: python3 test_quercus_digest.py

Nothing here touches the network, a real calendar or a real token. The mock serves
course files the way Quercus does (a short-lived link on one host that redirects to
a second one), and calendar tool results are simulated by writing a fake session
transcript, which is where the real script reads them from.
"""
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
    if path == "/api/v1/users/self/favorites/courses":
        return 200, [
            {"id": 10, "name": "ABC101H1 S LEC0101 20271:Intro", "course_code": "ABC101H1 S LEC0101",
             "term": {"name": "2027 Winter"}, "default_view": "modules",
             "syllabus_body": '<p>See the <a href="/courses/10/files/300/download?verifier=VERIFSECRET&amp;wrap=1">'
                              "exam information</a>.</p>"},
            {"id": 20, "name": "Student Hub", "course_code": "HUB", "term": {"name": "Default Term"}},
            {"id": 30, "access_restricted_by_date": True},
        ], {}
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


def transcript_event(blocks, role):
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    return json.dumps({"type": role, "timestamp": stamp, "message": {"role": role, "content": blocks}})


def tool_call(tid, name, args, result, error=False):
    res = {"type": "tool_result", "tool_use_id": tid, "content": result}
    if error:
        res["is_error"] = True
    return [transcript_event([{"type": "tool_use", "id": tid, "name": name, "input": args}], "assistant"),
            transcript_event([res], "user")]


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
    wrong = [(quote, d) for quote, d, ok in dates if (q.date_problem(D(d), quote) is None) != ok]
    check(not wrong, f"a date must be stated by its own wording: {wrong}")
    evening = "Evening test: Feb 25, 6:10-8:00 pm in BA 1130"
    times = [("18:10", "20:00", evening, True), ("06:10", "08:00", evening, False), ("18:10", "08:00", evening, False),
             ("13:00", "15:00", evening, False), ("09:00", "11:00", "Thursday February 25, 9-11 am", True),
             ("14:00", None, "Presentation Mar 3 at 14:00", True), ("11:00", "13:00", "Lab test 11 am - 1 pm", True),
             ("17:00", None, "due March 12, 5pm", True)]
    wrong = [(a, b, quote) for a, b, quote, ok in times if (q.time_problem(a, b, quote) is None) != ok]
    check(not wrong, f"a time must be backed by the wording: {wrong}")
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
              event(key="abc101-made-up", title="Made up", date=MID.isoformat(), quote=f"Final exam {MID:%B} {MID.day}"),
              event(key="abc101-unsure", title="Unsure", date=QUIZ.isoformat(), quote=QUIZ_LINE, confidence="low"),
              event(key="abc101-past", kind="quiz", title="Orientation quiz", date=PAST.isoformat(), quote=PAST_LINE),
              event(key="abc101-nosrc", title="No source", date=MID.isoformat(), source_id="doc:99:1", quote="x"),
              event(key="abc101-ps1", kind="deadline", title="PS1", source_id="asg:7")]
    r.write("todo.md", "\U0001F4DA Mon Jan 11: midterm in two months\n## Today\n- [ ] Read [chapter 1](https://example.org/c1)\n")
    r.write("events.json", json.dumps({"events": events}))
    proc = r.cmd("plan")
    check(proc.returncode == 0 and "2 dated event(s) accepted, 4 to confirm, 1 in the past" in proc.stdout,
          f"plan validates events: {proc.stdout.splitlines()[0] if proc.stdout else proc.stderr[-200:]}")
    check("OPS: 0" in proc.stdout, "no calendar operations without a calendar")
    final = r.read("final.md")
    check("## Dates to confirm" in final and "the source says" in final and "not found in the source" in final
          and "not sure" in final and "unknown source_id" in final, "rejected dates are listed with reasons")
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
    check(set(ev) == {"abc101-midterm", "abc101-ps1"} and ev["abc101-midterm"]["st"] == "pending"
          and ev["abc101-midterm"]["s"] == "18:10" and ev["abc101-ps1"]["ad"] is True and ev["abc101-ps1"]["due"],
          "ledger keeps the accepted dates as pending")
    today = json.loads(r.read("site/today.json"))
    check([u["title"] for u in today["upcoming"]] == ["PS1", "Midterm Test"] and not today["upcoming"][0]["in_calendar"]
          and "## Calendar" not in today["todo_md"] and today["status"]["calendar"] == "not connected", "today.json for the page")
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
    check([k["key"] for k in d2["calendar"]["known_events"]] == ["abc101-ps1", "abc101-midterm"], "known dates passed to the assistant")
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
    check("2 calendar changes saved" in final2 and "could not save: ABC101 Midterm Test" in final2, "the reply is honest about the failure")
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
    check(st3["cal"]["ev"]["abc101-midterm"]["id"] == "evMID" and st3["cal"]["daily"] is None,
          "a deleted daily entry is forgotten so it can be made again")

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
    q.reconcile(cal, listing, q.ZoneInfo("America/Toronto"), notes)
    check(cal["ev"]["b"]["st"] == "gone", "missing from two full listings: not added again")
    listing["events"].append(listed("2", "b", "2030-01-11"))
    q.reconcile(cal, listing, q.ZoneInfo("America/Toronto"), notes)
    check(cal["ev"]["b"]["st"] == "ok", "an entry that turns up again is managed again")

    # ---------------------------------------------------------------- plan: merging and safety rules
    def planning(ledger, sources, events, calls=(), daily="D1", calendar=True, degraded=False):
        run = Run(port)
        os.makedirs(run.wd)
        state = {q.STATE_KEY: 2, "saved": at(), "t": {}, "courses": {},
                 "cal": {"ev": ledger, "daily": daily, "reconciled": at(), "on": True}}
        run.write("run.json", json.dumps({
            "started": at(), "tz": "America/Toronto", "today": TODAY.isoformat(), "generated_local": "now",
            "calendar": calendar, "degraded": degraded, "page_url": "", "sources": sources, "dated": {},
            "reread": [], "state": state, "courses": 1, "stats": {"requests": 1}, "errors": [],
            "token_days_left": 20, "token_expires": "later", "documents_read": 0}))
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
