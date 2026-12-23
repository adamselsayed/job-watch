# job-watch

A small, self-hosted job-opening tracker. Every morning a GitHub Action pulls the
job boards of the companies in `companies.yml`, keeps the roles that match the watch
criteria, records what's new and what closed, and publishes a dashboard on GitHub Pages.

## How it fits together

```
companies.yml            <- the watchlist (you edit this)
scripts/fetch_jobs.py    <- pulls boards, filters, diffs against the last snapshot
data/jobs.json           <- the snapshot the dashboard reads (written by the script)
data/changes.log         <- human-readable history of NEW / CLOSED / REOPENED events
index.html               <- the dashboard (GitHub Pages serves it)
.github/workflows/daily.yml  <- runs the script at about 9 AM Pacific and commits the result
```

## Watch criteria (edit in `scripts/fetch_jobs.py` **and** `index.html`)

- Title contains **"product"** and does not contain the standalone words **"design"**, **"designer"**, **"marketing"**, **"engineer"**, **"engineering"**, **"intern"**, **"internship"**, **"counsel"** or **"marketer"**
- Location is in the **United States** (postings that don't state a country are kept and flagged *verify US*)
- Each role shows: remote / hybrid / on-site (flagged when inferred or unknown), posted date & time,
  salary range when the posting includes one, and the requisition ID / job ID.

## Adding a company

1. Find its job-board system and token (see the comments in `companies.yml`).
2. Add a block to `companies.yml`.
3. Run `python3 scripts/fetch_jobs.py` locally, or wait for the next morning's sweep, or trigger
   **Actions → Daily job sweep → Run workflow** on GitHub.

Supported boards: Greenhouse, Lever, Ashby, SmartRecruiters, Workable, SAP SuccessFactors (and the others listed in `companies.yml`). Companies on Workday or custom career sites need a
new adapter in `fetch_jobs.py` (a function that returns the same normalized dicts).

## Running locally

```bash
python3 scripts/fetch_jobs.py            # all companies
python3 scripts/fetch_jobs.py Samsara    # one company
python3 -m http.server 8000              # then open http://localhost:8000
```

The script uses only the Python standard library (3.9+).

## Applied / Archive

Each role can be filed as **Applied** or **Archive** from the dashboard. Marks are kept in the browser
and, once **Sync** is set up (circular-arrows icon top right; needs a fine-grained GitHub token with *Contents: read & write*
on this repo only), written to `data/marks.json` so they follow you across devices. A filed role stays filed
while its listing ID exists; a repost under a new ID shows up as new again.

## "Pull now"

The dashboard's **Pull now** button reads the company's live job board directly from your browser
and shows anything the morning sweep hasn't recorded yet with a *live* badge. It doesn't write to
the repo; the next sweep will record those roles permanently.

**Pull all now** (the icon at the far right of the header) can be cancelled with **Stop pull** in its
progress window: board requests in flight are aborted and nothing half-read is applied. Boards that
GitHub pulls are sent after a 4-second grace, so a stop inside that window sends nothing; after that,
Stop also tries to cancel the Actions run (the Sync token needs Actions read/write for that).

Pressing it again while GitHub is still working is safe: the second run waits its turn, starts from the first
one's results, and skips any board that a pull started in the 5 minutes before the press has already delivered.

## Privacy mode

The eye button in the header opens a small menu with three choices: **Show everything**, **Hide pay only**
(salary figures blurred, company names visible — for sharing with friends) and **Hide company names and pay**
(for demos). Blurred text can't be hovered, selected or clicked through. Each browser remembers the choice.
