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
Then check it: sha256sum /tmp/quercus_digest.py must print @@SHA@@.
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

