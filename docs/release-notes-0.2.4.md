# Release notes: reeldex 0.2.4

This release adds a duplicate review, similar entries and a Markdown download for Ask answers.
Failed jobs with a temporary cause now start again by themselves. You do not have to reinstall
the app on your phone.

## New

- **Duplicate review.** The list shows a card "Check N possible duplicates" when the worker finds
  entries that may be the same place or thing. The page `/duplicates` shows each pair side by side.
  You pick the entry to keep and tap "Same: merge", or "Not the same" to hide the pair for good.
  An entry page links to its own possible duplicates.
- **Similar entries.** An entry page shows up to five entries with a close meaning.
- **Ask as Markdown.** An Ask answer can be downloaded as a `.md` file with a dated name.
- **Automatic retry of failed jobs.** A job that fails because of a temporary problem (TLS or
  connection error, timeout, HTTP 5xx or 429, model server down) is queued again after 1 hour,
  4 hours, 12 hours and then once a day. After 7 days it stops. Permanent errors, for example a
  post that needs a login, are not retried. You get the "failed" message only once.

## Fixes

- A merge keeps the saved homepage and menu of the merged entry when the kept entry has none.
- A merge keeps a manual location of a merged entry, and keeps your "Not the same" answers.
- The vision check waits up to 30 seconds for the model list and keeps the answer for 10 minutes.
  Before, a slow model list stopped the vision stage again and again.
- Dates found on the web no longer count as your own input when the review suggests which entry
  to keep.

## Operator notes

- Make a database dump first. Migration 0044 (SQLite: 0016) adds four columns to `jobs`.
- The images now install Python packages from lock files with exact versions and hashes
  (`requirements*.txt`, made by `scripts/lock.sh`).
- New settings, all optional: `REELDEX_REVIVE_GAPS_S`, `REELDEX_REVIVE_WINDOW_S` (0 turns the
  automatic retry off), `REELDEX_REVIVE_INTERVAL_S`.
- Jobs that failed before this release are not retried by themselves. Use `reeldex retry <source>`.
