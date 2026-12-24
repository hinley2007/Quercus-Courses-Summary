# Quercus Courses Summary

A **read-only** daily digest for a University of Toronto student's Quercus
courses (Quercus is UofT's [Canvas LMS](https://www.instructure.com/canvas)
instance at `https://q.utoronto.ca`). Each morning a scheduled Claude task runs
`quercus_digest.py`, reads what it collected, and produces:

- a to-do list (sent as the task's reply and shown on a private page),
- calendar entries for exams, tests and deadlines found in course documents,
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
a replaced syllabus is always noticed. A syllabus that is only linked from the
course home page or syllabus page is followed to its newest version the same way.

**Reads documents.** Syllabus-type documents (syllabus, outline, schedules, exam
details) are downloaded and their text extracted the first time they are seen and
again whenever they are replaced. Newly posted files get a short read. A document
that could not be read (a limit reached, a download cut short) is not marked as
read: it is tried again on the next run. PDF, Word,
PowerPoint, HTML and text files are supported; a scanned PDF without text is
flagged so the assistant can look at the pages directly. UofT hides the Files and
Pages tabs in most courses, so documents are found through Modules, the syllabus
page and the course home page.

**Puts dates in your calendar, carefully.** The assistant proposes dated events
from what it read; the script then checks each one before anything is written:

- the quoted wording must appear in the source document,
- that wording must state this very date: the day next to its month ("Oct 22",
  "22 October", "Feb 15-19", "2/25"), and any year in it must agree,
- a weekday stated in the source must agree with the calendar date, and wording
  without a month (a table row) is accepted only with a weekday,
- a start time is used only if the wording states it and am/pm agree; otherwise
  the date is added as an all-day entry and flagged,
- a room is used only if it appears in the source,
- the assistant must be sure the date applies to your course and section.

Anything that fails is listed under "Dates to confirm" instead of being added.
Each calendar entry is private, carries the source wording, a link and a tag
(`quercusdigest id <key>`), so later runs update it rather than duplicate it. Only
entries your own account created are recognised by that tag. If you move an entry
yourself, the app leaves it as you set it; if you delete one, it is not added
again. The app never deletes calendar entries.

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
**4** bad input, **5** unexpected error, **10** `plan` needs a calendar listing
first, **11** `fetch` needs the saved state loaded first.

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

They cover change tracking (replaced file, re-added file, edited page), document
reading and its limits, the date and time checks, calendar planning and
bookkeeping (paged listings, your own edits, failed calls), a saved state that is
missing, damaged or unreadable, that no request is anything but a `GET`, and that
no token or download link reaches any output.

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
the task republishes only the two JSON files each morning.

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
- Edits to a page are noticed for the pages the script reads, and for every page
  in courses that show students their Pages list (most UofT courses do not).
  Files and module items are always compared in full.
- A time or room that the source gives in a different place than the date is
  not put in the calendar entry; the entry is all-day and the list says so.
