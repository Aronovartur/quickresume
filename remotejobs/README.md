# remotejobs

Remote job postings from the [Remotive public API](https://github.com/remotive-com/remote-jobs-api),
browsed on their own **Remote Jobs** page. It mirrors `govjobs` (Government JDs) in shape: a shared,
unowned `RemoteJobPosting` table; free keyword fit and optional local-Ollama similarity; an optional,
paid, once-per-posting model read; "Import & Tailor" into a private `JobDescription`; and a refresh you
can queue from Background Work. It has its own tables, URLs (`/remotejobs/`), worker command and queue,
so it never blocks, or is blocked by, a Government JDs run.

```bash
python manage.py fetch_remote_jobs            # one API call; skipped if fetched <6h ago (--force to override)
python manage.py score_remote_jobs [--embed]  # free keyword fit (and Ollama embeddings) per account
python manage.py assess_remote_jobs --top 25  # paid model read of the best fits; never scheduled
python manage.py purge_stale_remote_jobs      # delete closed, never-imported postings
python manage.py sync_remote_companies        # add new companies to Companies; ATS from posting links (free)
python manage.py enrich_remote_companies      # paid Brave lookup for those companies; never scheduled
```

## Feeding Companies

Companies on Remotive hire remotely right now, so they also seed `surveillance` Companies
(`/surveillance/companies`). `sync_remote_companies` adds each company not already tracked (matched on the
same normalised `name_key` every other intake path uses, so "Acme, Inc." never duplicates "Acme"; placeholder
names like "Confidential" are skipped) as `pending`, then reads the ATS from the apply links inside its
postings, e.g. an Ashby or Greenhouse link, which promotes it to `enriched` with no lookup spent. Enriched and
locked companies are never touched. It is free and runs in the cron chain after each fetch.

`enrich_remote_companies` runs the existing Brave Answers lookup (website, careers page, ATS, description) on
those companies while they are still pending/flagged. It spends the account's own Brave credits, so like the
other paid steps it is manual only: an opt-in switch on Background Work, capped at 25 companies a run.

## Remotive's terms (they shape the code)

- **Fetch rarely.** At most 4 times a day; more than 2 requests a minute is blocked. `fetch_remote_jobs`
  refuses to run again within 6 hours (`remotive.MIN_FETCH_INTERVAL`), and `deploy.sh` schedules two fetches a day.
- **Attribute.** Every posting stores its Remotive URL (`source_url`), a posting without one is rejected, and every
  page links back to Remotive and names it as the source.
- **Do not redistribute.** Do not submit these jobs to other job sites (Google Jobs, LinkedIn, Jooble, ...), and do
  not show them to collect sign-ups. Jobs arrive 24 hours delayed.
- The repo states no licence for the data. A private paid API exists if more is needed.

## Differences from Government JDs

- One source, one API call: no scraping, no browser-extension capture, no employer-page backfill, no listing kinds.
- Pipeline steps are `fetch` -> `score` -> `assess`.
- A complete, unfiltered fetch marks postings that left the listing as closed; `--category/--search/--company/--limit`
  runs never close anything.
- The model read reuses the **Govt Fit Scoring Model** setting (blank = off, no fallback); its spend is recorded
  as `remote_fit_scoring`.
- Importing does not pass the posting to the screening workspace snapshot, which records government-only fields.
- `publication_date` has no timezone in the API and is read as UTC.
