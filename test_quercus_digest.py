#!/usr/bin/env python3
"""Offline tests for quercus_digest.py against a local mock of the Canvas API.

Run: python3 test_quercus_digest.py
"""
import json
import os
import subprocess
import sys
import threading
import urllib.parse
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "quercus_digest.py")
TOKEN = "dummy-secret-value"
NOW = datetime.now(timezone.utc)


def at(**delta):
    return (NOW + timedelta(**delta)).strftime("%Y-%m-%dT%H:%M:%SZ")


class State:
    mode = "ok"
    non_get = []
    auth_seen = set()
    throttled_once = False


def routes(path, qs, base):
    """Return (status, body, extra_headers) for a GET."""
    if path == "/api/v1/users/self":
        if State.mode == "401":
            return 401, {"errors": [{"message": "Invalid access token."}]}, {}
        if State.mode == "500":
            return 500, {"errors": [{"message": "boom"}]}, {}
        return 200, {"id": 1, "name": "Test Student"}, {}
    if path == "/api/v1/users/self/favorites/courses":
        return 200, [], {}  # forces the fallback to active enrollments
    if path == "/api/v1/courses":
        return 200, [
            {"id": 10, "name": "ABC101H1 F LEC0101 20269:Intro", "course_code": "ABC101H1 F",
             "term": {"name": "2026 Fall"}},
            {"id": 20, "name": "Student Hub", "course_code": "HUB", "term": {"name": "Default Term"}},
            {"id": 30, "access_restricted_by_date": True},
        ], {}
    if path == "/api/v1/announcements":
        assert sorted(qs.get("context_codes[]", [])) == ["course_10", "course_20"], qs
        if qs.get("page") == ["2"]:
            return 200, [{"id": 2, "title": "Old exam info", "context_code": "course_10",
                          "posted_at": at(days=-5), "author": {},
                          "message": "<p>The final exam is in room EX100.</p>",
                          "html_url": base + "/courses/10/discussion_topics/2"}], {}
        nxt = base + "/api/v1/announcements?" + urllib.parse.urlencode(
            [("context_codes[]", "course_10"), ("context_codes[]", "course_20"), ("page", "2")])
        return 200, [{"id": 1, "title": "Welcome", "context_code": "course_10",
                      "posted_at": at(hours=-2), "author": {"display_name": "Prof X"},
                      "message": '<p>Hello&nbsp;class</p><ul><li>Read <a href="/courses/10/files/5?verifier=SECRET&amp;wrap=1">chapter 1</a></li></ul><script>x()</script>',
                      "html_url": base + "/courses/10/discussion_topics/1"}], \
            {"Link": f'<{nxt}>; rel="next"'}
    if path == "/api/v1/planner/items":
        if not State.throttled_once:
            State.throttled_once = True
            return 403, "403 Forbidden (Rate Limit Exceeded)", {}
        return 200, [
            {"plannable_type": "assignment", "context_name": "ABC101", "plannable_date": at(days=1),
             "plannable": {"title": "PS1", "due_at": at(days=1), "points_possible": 10},
             "submissions": {"submitted": False, "missing": False, "late": False},
             "html_url": "/courses/10/assignments/7"},
            {"plannable_type": "calendar_event", "context_name": "ABC101", "plannable_date": at(days=2),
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
                      "html_url": base + "/courses/10/assignments/6/submissions/1"},
                     {"type": "Announcement", "updated_at": at(hours=-2)}], {}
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
        return 200, [
            {"id": 1, "name": "Week 1", "position": 1, "state": "unlocked", "items_count": 3, "items": [
                {"id": 1000, "type": "File", "title": "Old slides", "content_id": 100,
                 "html_url": base + "/courses/10/modules/items/1000"},
                {"id": 1001, "type": "Page", "title": "Intro", "page_url": "intro",
                 "html_url": base + "/courses/10/pages/intro"},
                {"id": 1002, "type": "File", "title": "Redirected", "content_id": 102,
                 "html_url": base + "/courses/10/modules/items/1002"}]},
            {"id": 2, "name": "Week 2", "position": 2, "state": "unlocked", "unlock_at": at(hours=-1),
             "items_count": 2, "items": None},
            {"id": 3, "name": "Week 3", "position": 3, "state": "locked", "unlock_at": at(days=5),
             "items_count": 1, "items": [{"id": 1010, "type": "File", "title": "Future", "content_id": 103}]},
        ], {}
    if path == "/api/v1/courses/10/modules/2/items":
        return 200, [{"id": 1003, "type": "File", "title": "New slides", "content_id": 101,
                      "html_url": base + "/courses/10/modules/items/1003"},
                     {"id": 1004, "type": "Assignment", "title": "PS1", "content_id": 7,
                      "content_details": {"due_at": at(days=1)},
                      "html_url": base + "/courses/10/modules/items/1004"}], {}
    if path == "/api/v1/courses/10/files/100":
        return 200, {"display_name": "old.pdf", "created_at": at(days=-10), "modified_at": at(days=-10),
                     "updated_at": at(days=-10), "size": 2048}, {}
    if path == "/api/v1/courses/10/files/101":
        return 200, {"display_name": "new.pdf", "created_at": at(hours=-1), "modified_at": at(hours=-1),
                     "updated_at": at(hours=-1), "size": 4096}, {}
    if path == "/api/v1/courses/10/files/102":
        return 302, "", {"Location": "http://evil.example/steal"}
    if path == "/api/v1/courses/10/files/103":
        return 401, {"status": "unauthorized"}, {}
    if path == "/api/v1/courses/10/pages/intro":
        return 200, {"title": "Intro", "created_at": at(days=-20), "updated_at": at(hours=-3),
                     "body": "<h2>Plan</h2><p>Updated reading list</p>"}, {}
    if path == "/api/v1/courses/10/assignments":
        return 200, [
            {"name": "PS1", "created_at": at(hours=-1), "updated_at": at(hours=-1), "due_at": at(days=1),
             "submission_types": ["online_upload"], "description": "<p>Do problems 1-3</p>",
             "html_url": base + "/courses/10/assignments/7"},
            {"name": "Midterm (grades)", "created_at": at(hours=-1), "updated_at": at(hours=-1),
             "due_at": None, "submission_types": ["none"], "html_url": base + "/courses/10/assignments/8"},
            {"name": "Old lab", "created_at": at(days=-40), "updated_at": at(hours=-1), "due_at": None,
             "submission_types": ["online_upload"], "html_url": base + "/courses/10/assignments/9"},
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
        State.auth_seen.add(self.headers.get("Authorization"))
        parts = urllib.parse.urlsplit(self.path)
        base = f"http://{self.headers['Host']}"
        status, body, headers = routes(parts.path, urllib.parse.parse_qs(parts.query), base)
        data = body if isinstance(body, str) else json.dumps(body)
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(data.encode())

    def _reject(self):
        State.non_get.append((self.command, self.path))
        self.send_response(405)
        self.end_headers()

    do_POST = do_PUT = do_DELETE = do_PATCH = _reject


def run(mode, token=TOKEN):
    State.mode, State.throttled_once = mode, False
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    env = dict(os.environ, QUERCUS_DIGEST_RETRY_SLEEP="0.05", NO_PROXY="127.0.0.1,localhost",
               no_proxy="127.0.0.1,localhost")
    if token:
        env["QUERCUS_TOKEN"] = token
    proc = subprocess.run([sys.executable, SCRIPT, "--base-url", f"http://127.0.0.1:{server.server_port}",
                           "--since-hours", "30"], capture_output=True, text=True, env=env, timeout=120)
    server.shutdown()
    return proc


def main():
    failures = []

    def check(cond, msg):
        print(("PASS " if cond else "FAIL ") + msg)
        if not cond:
            failures.append(msg)

    proc = run("ok")
    check(proc.returncode == 0, f"normal run exits 0 (got {proc.returncode}: {proc.stderr[-300:]})")
    out = proc.stdout
    d = json.loads(out)
    check(TOKEN not in out and TOKEN not in proc.stderr, "token never appears in output")
    check(State.auth_seen == {f"Bearer {TOKEN}"}, "every request carried the Bearer header")
    check(State.non_get == [], "no non-GET requests")
    check("evil.example" not in out, "redirect to another host not followed")
    check(d["course_list_source"] == "active" and len(d["courses"]) == 2,
          "falls back to active enrollments and skips date-restricted courses")
    ann = d["announcements"]
    check([a["title"] for a in ann["new"]] == ["Welcome"], "new announcement inside window")
    check([a["title"] for a in ann["earlier_21_days"]] == ["Old exam info"], "pagination reached page 2")
    text = ann["new"][0]["text"]
    check("Hello class" in text and "- Read chapter 1 (http" in text and "x()" not in text,
          f"HTML converted to text: {text!r}")
    check("SECRET" not in out and "wrap=1" not in text and text.endswith("/courses/10/files/5)"),
          "file verifier secrets stripped")
    check(ann["earlier_21_days"][0]["author"] is None, "missing author tolerated")
    titles = [p["title"] for p in d["due_and_events"]]
    check(titles == ["PS1", "Review session"], f"planner after throttle retry, announcements skipped: {titles}")
    check(d["due_and_events"][1].get("location") == "BA1130", "calendar event location kept")
    check(d["missing_submissions"][0]["course"] == "ABC101H1 F", "missing submissions mapped to course")
    check(d["grades_and_feedback"][0]["last_comment"] == "TA: Nice", "feedback with last comment")
    check(d["inbox"]["unread"] == 1 and d["inbox"]["latest_unread"][0]["subject"] == "Hi", "inbox")
    pc = {c["course"]: c for c in d["per_course"]}
    abc = pc.get("ABC101H1 F", {})
    mats = {(m["title"], m["change"]) for m in abc.get("materials_new_or_changed", [])}
    check(mats == {("New slides", "new"), ("Intro", "updated")}, f"materials detected: {mats}")
    check([m["name"] for m in abc.get("modules_unlocked_recently", [])] == ["Week 2"],
          "module unlocked in window (items fetched separately)")
    check([m["name"] for m in abc.get("modules_unlocking_soon", [])] == ["Week 3"], "upcoming unlock")
    check(abc.get("current_module", {}).get("name") == "Week 2", "current module = last open module")
    asg = {a["title"]: a for a in abc.get("assignments_new_or_changed", [])}
    check(set(asg) == {"PS1", "Midterm (grades)"}, f"assignments filtered: {sorted(asg)}")
    check(asg.get("Midterm (grades)", {}).get("gradebook_only") is True, "grade-only column flagged")
    check(any("HUB: modules HTTP 403" in e for e in d["errors"]), f"403 recorded: {d['errors']}")
    check(d["materials_coverage"]["files_checked"] >= 3, "coverage reported")
    tok = d["access_tokens"]
    check(len(tok) == 1 and tok[0]["purpose"] == "digest" and 3.0 <= tok[0]["days_left"] <= 3.1,
          f"token expiry reported: {tok}")

    proc = run("401")
    check(proc.returncode == 2 and "expired" in json.loads(proc.stdout)["fatal"], "401 -> exit 2")
    proc = run("500")
    check(proc.returncode == 3, f"users/self 500 -> exit 3 (got {proc.returncode})")
    proc = run("ok", token=None)
    check(proc.returncode == 0 and State.auth_seen >= {None}, "no header sent without QUERCUS_TOKEN")

    src = open(SCRIPT).read()
    check(src.count('method="GET"') == 1 and "urlopen(" not in src.replace("_OPENER.open(", ""),
          "single GET-only request path in the source")
    print(f"\n{'ALL PASSED' if not failures else f'{len(failures)} FAILED'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
