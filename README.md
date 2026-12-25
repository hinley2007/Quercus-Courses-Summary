# Quercus Courses Summary

A **read-only** daily digest for a University of Toronto student's Quercus
courses (Quercus is UofT's [Canvas LMS](https://www.instructure.com/canvas)
instance at `https://q.utoronto.ca`). Each morning a scheduled Claude task runs
`quercus_digest.py`, reads what it collected, and produces:

- a to-do list (sent as the task's reply and shown on a private page),
- calendar entries for exams, tests and deadlines found in course documents,
  plus one all-day entry per day that carries that morning's to-do list,
- a small saved state, so the next run knows exactly what changed.

Web login to Quercus needs UTORid + Duo, which can't be automated, so the script
reads the Canvas REST API with a **personal access token** instead.

## What it does

**Reads your courses.** Announcements, module items, pages, assignments, due
work, missing submissions, grades, unread inbox, and the expiry of your token.

**Tracks changes exactly.** The script saves the ids of every module item it
could see. On the next run, anything not in that list is new to you:

| What the instructor did | How it shows up |
| --- | --- |
| uploaded a new file | new module item |
| replaced a file with a new version | same module item, new file id |
| added an old file to a module again | new module item, old upload date |
| released a week that was built earlier | module items that were not visible before |
| unlocked an item | item no longer locked |

Canvas gives a replacement file a new id and re-points the module item to it, so
a replaced syllabus is always noticed. A syllabus file that is only linked (from
the course home page, the syllabus page, or a schedule-type page in Modules) is
followed to its newest version the same way. On a nearly empty syllabus page the
first two linked files are read whatever they are called. A syllabus kept outside
Quercus (a module link to a Google Doc or a course web site) cannot be opened:
the reply names it once, with its link.

**Reads documents.** Syllabus-type documents (syllabus, outline, schedules, exam
details) are downloaded and their text extracted the first time they are seen and
again whenever they are replaced. Newly posted files get a short read. PDF, Word,
PowerPoint, HTML and text files are supported; a scanned PDF without text is
flagged so the assistant can look at the pages directly. UofT hides the Files and
Pages tabs in most courses, so documents are found through Modules, the syllabus
page and the course home page.

What happens when a document cannot be read in full:

- A reason that can pass (a per-run limit, a file locked for now): it is not
  marked as read and is tried again on the next run, for as long as it takes.
- A file that is damaged or whose download is refused: three tries on three
  runs, then it is left alone.
- A long document: the assistant gets the first 60,000 characters, and the next
  180,000 are kept in a second file that it searches for dates.
- A syllabus-type document that cannot be read, or not all of it (a spreadsheet
  or old Word format, a file over 25 MB, text beyond those limits, a PDF beyond
  its first 80 pages, a scan beyond its first 20, three failed tries): the reply
  names it once under "Not read in full", with a link, so you can open it
  yourself. Other new files that cannot be read are only listed as new, with
  the reason.

A memory written by an older version of the script is upgraded on its first run:
the syllabus-type documents are read once more under the current limits.

**Puts dates in your calendar, carefully.** The assistant proposes dated events
from what it read; the script then checks each one before anything is written:

- the quoted wording must appear in the source document,
- that wording must state this very date: the day next to its month ("Oct 22",
  "22 October", "12-Mar", "Feb 15-19", "2/25/2027"), or a week plus a weekday
  ("Feb 22-26 ... Thursday"); any year in it must agree,
- a weekday stated in the source must agree with the calendar date. Wording
  without a month (a table row) is accepted only with a weekday, and only if the
  nearest month heading above that row in the document is the right month; a
  numeric date that reads two ways ("10/11") also needs a weekday,
- a start time is used only if the wording states it and am/pm agree; otherwise
  the date is added as an all-day entry and flagged. A due time ("due March 12
  at 11:59 pm") becomes an all-day entry with the time in its title,
- a room is used only if it appears in the source,
- the assistant must be sure the date applies to your course and section.

For a scanned PDF the wording and the room cannot be checked against any text:
there the date is accepted only with a weekday that agrees with it.

Anything that fails is kept out of the calendar and listed under "Dates to
confirm" with its date, the reason and a link to the source. It stays in the
reply for a week and on the page until the date has passed or the date is
confirmed by a later reading. If the refused date concerns an event that is
already in your calendar, the reply says that the calendar may be out of date.

An assignment, quiz or event that Quercus itself lists follows Quercus: its
entry moves when the instructor edits the item. If an announcement or document
gives such an item another date while Quercus still shows the old one, the entry
stays where Quercus has it and the reply says, for a week, that the two disagree.

Each calendar entry is private, carries the source wording, a link and a tag
(`quercusdigest id <key>`). Every run first lists the app's own entries in your
calendar, so it works from what the calendar really shows:

- an entry the app made is recognised by its id, so you can add your own notes
  to it. If you write notes into it, later updates leave the description alone;
  if you retitle it, the title too. The entry is then only moved;
- if you move an entry yourself, the app leaves it as you set it and tells you
  once when the source later gives another date;
- if you delete one, it is not added again. An entry that no longer turns up in
  the list is first asked for by its id, so one whose description you replaced
  is not mistaken for a deleted one;
- an entry from a run whose state was lost is taken back only if your own account
  created it and the tag is the last line of its description;
- a write that fails is tried again on the next runs; after four failures in a
  row it is tried once a week and the reply asks you to add it by hand.

The daily to-do entry is the one exception to "not added again": it is written
every morning and made again if you delete it. `plan --no-daily-entry` turns it
off.

The app never deletes calendar entries and never adds guests.

## Usage

Requires Python 3.9+ and nothing outside the standard library. `pdftotext`
(poppler) or `pypdf` is used for PDFs if present.

```bash
python3 quercus_digest.py fetch --workdir qd --state-file none
```

That writes `qd/digest.json` and the extracted documents under `qd/docs/`. The
daily task then runs two more steps:

```bash
python3 quercus_digest.py plan --workdir qd     # needs qd/todo.md and qd/events.json
python3 quercus_digest.py finish --workdir qd   # writes qd/site/*.json and qd/final.md
```

Useful `fetch` flags:

| flag | default | meaning |
| --- | --- | --- |
| `--state-file` | from the session | saved state to compare with (`none` = first run) |
| `--calendar` | `no` | `yes` when the assistant has Google Calendar tools |
| `--since-hours` | `30` | what counts as new on a first run |
| `--ahead-days` | `14` | how far ahead to list upcoming work |
| `--courses` | `dashboard` | `dashboard` (favourites) or `active` (all enrolments) |
| `--exclude` | none | regex of course names or codes to skip |
| `--no-files` | off | don't download or read documents |
| `--reread` | off | read key documents again even if unchanged |

Exit codes: **0** ok, **2** token missing or expired, **3** Quercus unreachable,
**4** bad input or a bad command line, **5** unexpected error, **10** `plan` needs
a calendar listing first, **11** `fetch` needs the saved state loaded first.

### Authentication

The script never stores a token. It gets one of two ways:

1. **Injected by a proxy.** In the scheduled cloud session, an HTTPS proxy adds
   the `Authorization` header to requests for `q.utoronto.ca`, so the script
   sends no token and never sees its value.
2. **`QUERCUS_TOKEN` environment variable.** If set, it is sent as
   `Authorization: Bearer <token>`, and only to the Quercus host.

Create a token in Quercus at **Account → Settings → Approved Integrations →
+ New Access Token**.

### What it will not do

- Every request is a `GET`. Nothing on Quercus is created, submitted or changed.
- Files are fetched through Canvas's download-link call, which does not mark a
  module item as viewed. Download links are short-lived secrets and are never
  printed or saved.
- It only looks at material your courses present to you (modules, syllabus page,
  home page, announcements). It does not list course folders to find files an
  instructor has not linked anywhere.

## Tests

Offline: a local mock of Canvas serves courses, PDFs and Word files, and calendar
results are simulated.

```bash
python3 test_quercus_digest.py
```

They cover change tracking (replaced file, re-added file, edited or locked page),
document reading and its limits, the date and time checks, calendar planning and
bookkeeping (paged listings, your own edits, failed calls, refused dates that stay
visible, sources that disagree, entries that must not be duplicated), a saved state that is missing,
damaged or unreadable, that no request is anything but a `GET`, and that no token
or download link reaches any output.

## The daily task

`scheduled-task/prompt.md` is the instruction text for the scheduled Claude task,
with four placeholders:

| placeholder | value |
| --- | --- |
| `@@COMMIT@@` | the commit of this repository whose script the task should run |
| `@@SHA256@@` | SHA-256 of `quercus_digest.py` at that commit |
| `@@SLUG@@` | id of the private page that holds `today.json` and `state.json` |
| `@@PAGE_URL@@` | link to that page |

The task downloads the pinned script, verifies the checksum, and refuses to run
if it differs. To ship a change to the script, push it and update the commit and
checksum in the task.

`page/index.html` is the private page. It loads `today.json` from beside itself;
the task republishes only the two JSON files each morning, so a change to
`index.html` has to be published to the page once by hand.

**Where your data lives.** Nothing personal is stored in this repository. The
saved state (course and item ids, the list of calendar entries) and today's list
are files beside your private page. Anyone you share that page with can read
both files.

**If the saved state cannot be read** on some morning, that run compares by
upload time only, leaves the calendar alone and does not overwrite the state, so
one bad morning cannot erase what the app knows.

**Google Calendar.** The calendar connector has to be added to the scheduled task
once, on the task's own settings page. Until then the task still runs: it lists
the dates it found and keeps them waiting.

## Token renewal

Canvas caps **student** access tokens at **30 days**, and institutions cannot
extend that, so the token needs replacing about once a month. The digest reads
its own token's expiry and adds a reminder when fewer than 6 days remain; if the
token lapses, the run says so instead of failing silently.

Renewal is deliberately manual. A token that renewed itself would never expire
in practice, which is what the 30-day limit exists to prevent, and it would
leave an unattended credential with your full account permissions.

## Limitations

- A personal token carries your **full account permissions**. This tool only
  reads, but keep the token private and let it expire.
- Dates come from documents written for people, so the checks above are strict:
  a date given only as "week 7" or "TBA" is not added, and a date in a table
  whose month is in another cell may be sent to "Dates to confirm".
- Reading a page logs a view in the instructor's access report (reading a file
  through the download-link call does not), so page reads are kept to the
  schedule-type pages, the newest few and the current module.
- Edits to a page are noticed for the pages the script reads (schedule-type
  pages, the newest few, the current module). In courses that show students
  their Pages list (most UofT courses do not) an edit to any other module page
  is noticed too. Files and module items are always compared in full.
- A time or room that the source gives in a different place than the date is
  not put in the calendar entry; the entry is all-day and the list says so.
- An entry whose description you wrote notes into keeps the description as it
  was, so its "When:" line can fall behind after a move; the entry's own date
  and time are the ones that count.
- A time written without am/pm or minutes ("9-11") is not taken as a time.
- Calendar behaviour was checked against the real Google Calendar connector for
  creating, moving and listing entries. What Google's own editor does to an
  entry's description when you edit it by hand was not checked; the app is
  written to cope with HTML there.
- If the same exam is announced under a new date and the assistant files it
  under a new name instead of the existing one, a second entry is made. The old
  one is reported as possibly removed only when its own document is read again
  and no longer gives that date; nothing is deleted for you.
- "Possibly removed" is a hint, not a finding: it means the document an entry
  came from was replaced or edited and no line of it gives that date and time
  any more.
