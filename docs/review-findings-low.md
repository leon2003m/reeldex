# Review findings: low priority (not fixed yet)

Source: the overlapping Haiku review waves of 2026-11-11/12, verified against the code. The
medium and high findings of that review are fixed. These items are known and accepted for now.
Remove a line when it is fixed.

## Code

- links stage: a caption with `https://[x` passes URL_RE, then `urlsplit` raises ValueError that
  nothing catches, so the job retries until it fails.
- dates.py:80: a December day named in a January video resolves to the next December (no year wrap
  in the AMBIGUOUS window).
- geocode `_same_city`: substring match, so "Ulm" matches "Ulmen".
- app.js: a photo upload error is lost when some photos of the same upload succeed.
- urls.py / share.js: a trailing ")" is stripped also from URLs that need it (Wikipedia).
- bots: a capture that races with the worker can get the "done" reply twice.
- German text "Für 1 Personen" (plural form missing).
- progress.js: keeps polling after a 403.
- voice.js: the microphone stream is not released after a recording.

From wave 3 (2026-11-13):

- bot outbox: the 5 delivery attempts can all be used up during one transient homeserver outage.
- Telegram: a transient send error is retried forever (no attempt limit).
- Ask: a resend before the "start" event arrives creates a second chat.
- homepage: a site that always answers 5xx, or always times out, is fetched again on every pass.
- homepage: a menu PDF/image that times out counts as "no menu".
- embedded data: a plain `{name, price}` object outside a menu context still counts as a dish.
- listgate: a heading plus a footer can make the layout ambiguous.
- fetch: when a chapter and a SponsorBlock segment merge, the category of the result is ambiguous;
  a SponsorBlock outage drops the stored chapter category, and a first-time outage stores none.
- llm: `finish_reason == "length"` (a cut answer) is accepted like a complete one.
- Matrix bot: an empty homeserver setting is not rejected at start.
- homepage: `urlsplit` ValueError on a malformed link is not caught everywhere.
- recipe_translate: a failed translation (`_FAILED`) is not retried later.
- vision: a timeout on one frame fails the stage, so the descriptions already made in that run are
  made again on the retry.
- worker: a dropped database connection ends the worker process; compose restarts it and the
  lease returns the job.
- media re-run: frame rows are reused by position, so until vision runs again (or if it returns
  nothing) an old description can belong to a different frame image.

From wave 4 (2026-11-13):

- bot format: `strip_reply_fallback` also removes a user's own quoted line at the top of a reply
  (only for clients that send no reply fallback).
- extract: a deterministic 5xx on one follow-up defers the whole job (up to `llm_defer_max_s`),
  then fails it.
- worker: with 2 or more workers, a stage longer than `lock_timeout_s` is reclaimed while alive (the
  claim token then rejects the old run). Compose runs one worker.
- worker: the defer budget restarts after a gap longer than `defer_gap_s` (by design).
- queue: a narrow race between reprocess and a running job (unconfirmed).
- Ask: a retry from a stale tab can show an answer under the wrong question.
- urls.py: two normalisers disagree on some odd paths.
- listgate: a frame that starts with a date (name cut off above) is read dates-first; with only one
  frame the data is ambiguous.
- embedded data: under a menu item, non-schema.org keys with `amount`/`cost` count as dishes.
- vision: a 5xx/429 from the models endpoint defers each source (intended: server down), and after
  `llm_defer_max_s` fails it.

## SQLite only (prod uses Postgres)

- worker.py:104, autophoto, geocode, assign_photos hold the write lock for a whole stage, so web
  writes can get "database is locked" in SQLite mode.

## Config and deploy

- cli.py:517: `REELDEX_LOG_LEVEL=WARN` gives a uvicorn KeyError and a web crash loop (use WARNING).
- `reprocess --all` and `memory-sync --all` are not filtered by user.
- worker and bot have no compose healthcheck.
- the /source page has no commit link in prod.
