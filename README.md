# Quercus Courses Summary

A **read-only** daily digest for a University of Toronto student's Quercus
courses (Quercus is UofT's [Canvas LMS](https://www.instructure.com/canvas)
instance at `https://q.utoronto.ca`). It collects what changed recently and
what's coming up across every course on your dashboard, and prints one JSON
document. A scheduled Claude task turns that JSON into a phone-friendly
to-do list each morning.

Web login to Quercus needs UTORid + Duo MFA, which can't be automated, so this
reads the Canvas REST API with a **personal access token** instead.

## What it reports

For each course on your dashboard:

- **Announcements** — full text for anything posted in the last `--since-hours`,
  plus headlines/excerpts from the previous 21 days (exam details usually live
  only in announcements).
- **New or changed materials** — found through **Modules**. UofT hides the
  Files and Pages tabs in most courses, so their list endpoints return 403/404;
  individual files and pages linked from modules stay readable.
- **Modules** — the current module, plus any that unlocked recently or unlock soon.
- **Assignments** created or changed in the window.

Top level:

- **Due work and events** (planner) from the start of yesterday to `--ahead-days`.
- **Missing submissions.**
- **Grades and feedback** posted in the window.
- **Unread inbox** count and latest messages.
- **Access-token expiry** (metadata only — never the token value).

## Usage

Requires Python 3.9+ (standard library only — no third-party packages).

```bash
python3 quercus_digest.py --since-hours 30 --ahead-days 14 --out digest.json
```

Useful flags:

| flag | default | meaning |
|------|---------|---------|
| `--since-hours` | `30` | how far back counts as "new" |
| `--ahead-days` | `14` | how far ahead to list upcoming work |
| `--tz` | `America/Toronto` | timezone for all displayed times |
| `--courses` | `dashboard` | `dashboard` (favorites) or `active` (all active enrollments) |
| `--exclude` | — | regex of course names/codes to skip |
| `--out` | stdout | write the JSON here instead of printing |

Exit codes: **0** ok · **2** token missing/invalid/expired · **3** Quercus
unreachable or failing.

### Authentication

The script never stores a token. It gets one of two ways:

1. **`QUERCUS_TOKEN` environment variable** — if set, it's sent as
   `Authorization: Bearer <token>`.
2. **Injected by a proxy** — in the cloud/scheduled setup, an HTTPS proxy adds
   the `Authorization` header to requests for `q.utoronto.ca`, so the script
   sends no token itself and never sees its value.

Create a token in Quercus at **Account → Settings → Approved Integrations →
+ New Access Token**.

The script makes **GET requests only**, never follows redirects, and strips
Canvas file `verifier` secrets from any URLs it echoes.

## Tests

Offline — they spin up a local mock of the Canvas API, so no network or real
token is needed:

```bash
python3 test_quercus_digest.py
```

They check window filtering, Link-header pagination, 403/404 tolerance, HTML→text
conversion, truncation flags, that **zero non-GET requests** are made, and that a
token passed in never appears in the output.

## The daily task

`scheduled-task/` documents how a scheduled Claude session runs this unattended:

- `scheduled_prompt.md` — the full prompt the task fires each morning. It embeds
  a copy of `quercus_digest.py` between `<<<QUERCUS_DIGEST_PY` markers with a
  SHA-256; the run extracts it, verifies the checksum, runs it, reads the JSON,
  and writes the to-do list. **The embedded copy must stay in sync with
  `quercus_digest.py` at the repo root** — if you change the script, regenerate
  this file and its checksum from `prompt_template.md`.
- `prompt_template.md` — the prompt with a `@@SHA@@` placeholder, used to
  regenerate `scheduled_prompt.md` after a script change.

## Token renewal

Since July 2026, Canvas caps **student** personal access tokens at **30 days**,
and institutions can't extend that — so the token needs replacing about once a
month. The digest reads its own token's expiry and starts flagging a renewal
reminder when fewer than 5 days remain; if the token lapses, the run reports it
(exit code 2) instead of failing silently.

Renewal can't be fully automated: the new token has to be entered by a human
(the API store the proxy reads from only accepts a human-entered value), and a
self-renewing full-power token would defeat the 30-day expiry on purpose.

## Limitations

- A personal token carries your **full account permissions** — keep it private
  and set an expiry. This tool only ever reads, but the token itself can do more.
- Materials are discovered through Modules: only the most recently added files
  and pages, plus the current module, are checked per course, so an old item
  re-posted today can be missed. It lists files by title — it does not download
  or read file contents (e.g. PDFs).
- Reading a Page logs a "view" in the instructor's access report (reading file
  metadata does not), so Page reads are deliberately kept to a few per course.
- A live run against Quercus is the only way to confirm course-specific behaviour.
