# Release notes: reeldex 0.2.0

This release adds four features: open kinds, entry status, a video lifecycle (play, keep, expire)
and filters in Search and Ask. Read "Operator notes" before you update.

## Open kinds

New:

- Every entry that is not a place has a kind, for example tool, product, recipe, routine or idea.
  The kind shows in list rows, on the entry page and in the vault note.
- The set of kinds grows with your library. The extraction names a kind for each entry in one or
  two words. The server matches that name against your own kinds. It also tries the last words of
  the name: "AI coding tool" matches "coding tool" or "tool". Each user has their own kinds.
- A name that matches nothing is not a kind yet. The server keeps it as a hidden proposal, and the
  entry gets the default kind of its shape (tool, how-to or idea). When a second entry proposes
  the same name, the kind appears, and both entries move to it. So one video cannot add a kind
  that has only one entry.
- Every user starts with nine kinds: tool, product, hardware, model, recipe, routine, technique,
  how-to and idea. The update gives these kinds to all existing users.
- A user has at most 40 visible kinds. After that, a proposal stays hidden, and its entries keep
  the default kind of their shape. A user has at most 200 hidden proposals.
- The model can now answer the type "how-to". A how-to has steps and an optional list of items
  (for example materials or exercises). A routine, a technique or a build guide is a how-to.
  A how-to is stored with the type `recipe`. Old entries and links stay valid.
- Only a food recipe gets the recipe tools. A how-to of another kind shows its steps and items
  without them.
- The entries list has a kind filter: `/entries?kind=<key>`. The kind tabs show up to 12 kinds.

What changes for you:

- The update files old entries under the kind of their type (tool, recipe or idea). You do not
  need to edit anything.
- If your library already has a kind (not one of the nine) with only one entry, the update hides
  that kind and moves its entry to the default kind. The kind comes back when a second entry
  proposes it.
- A new kind appears without a confirmation. Proposal cards, accept and decline are not built
  yet. See `docs/concept-open-kinds.md`.

## Entry status

New:

- Every entry has one status: New (default), To evaluate, Done or Dropped.
- The word for "Done" depends on the entry type: Tried (tool), Visited (place), Cooked (recipe)
  and Attended (event).
- The entry page has one button for each status. One tap sets the status. The buttons work
  without JavaScript.
- The entries list has a status filter (`/entries?status=<status>`). The list tabs and the
  sidebar show status links with counts. They show up when at least one entry has a status other
  than New.
- Ask answers status questions, for example "tools I did not evaluate yet" or "places I did not
  visit". German questions work too. Ask selects the entries by status, so the answer does not
  depend on a text match.
- The export (`reeldex show`) prints a line "owner status" for entries that are not New. The vault
  note has a `status:` line.

What changes for you:

- A reprocess never changes the status. A reprocess no longer deletes an entry that has a status
  other than New, even if the new extraction does not find it again.
- When you merge entries, the kept entry keeps its status. If it is New, it takes the status of
  the first merged entry that is not New.
- A status change does not change the "updated" date of an entry. It queues the `render` stage
  again for the sources of the entry, so the vault note shows the new status.

## Filters in Search and Ask

New:

- Search and Ask have filter selects for type, status, kind, collection and country. A select
  shows only values that you have, with the number of entries.
- Search applies the filters to the full-text results and to the semantic results.
- The Search filters are in the URL: `/search?q=...&type=...&status=...&kind=...&collection=...&country=...`.
  You can bookmark a filtered search.
- Ask restricts its search and its answer to the entries and sources that match the filters. The
  filters are stored with the question. The question bubble shows them as chips. A retry or a
  resend uses the filters stored with the question. If you pick a status filter, it wins over a
  status that Ask finds in the words of the question.
- If a collection was deleted after you asked, the filter stays. It then matches nothing, so a
  retry never searches the whole library. The chip says "Deleted collection".
- An unknown or invalid filter value is ignored. It is not an error.
- If a search with filters finds nothing, the page tells you that filters are on.

## Play, keep and expire videos

New:

- The source page plays the stored video. Timestamp chips on the source page move the player to
  that second. Chips on entry pages open the source page at that second.
- "Keep video" on a source page stops the deletion of that video. The same button turns the
  keep off again.
- The worker deletes video files after `REELDEX_VIDEO_RETENTION_DAYS` (default 90). It deletes
  only video files. Frames, audio, transcripts and entries stay.
- The account page shows how much disk your stored videos use.
- An uploaded video file never expires. It has no origin URL, so it cannot be fetched again.

Grace period (read before you update):

- Until now the expiry date was stored but nothing deleted a file. Many videos are already past
  their date.
- The update moves the date of every video that is not kept to at least 14 days after the update.
  The first sweep therefore deletes nothing. Use the 14 days to keep the videos you want.
- The same rule applies when you turn "Keep video" off: the video has at least 14 days left.
- Uploaded video files lose their expiry date in the update.

Reprocess after expiry:

- From `fetch` (the default): the video is downloaded again if the original is still online.
  A kept video stays kept, and it keeps its normal expiry date.
- From `media`: fails at once with the message "the stored video expired and was deleted;
  reprocess from 'fetch'".

## Operator notes

Migrations. They run on start if `REELDEX_AUTO_MIGRATE` is `true` (default).

| Change | Postgres | SQLite |
|---|---|---|
| Entry status: column `entries.status` (default `new`), index on user and status | 0038 | 0011 |
| Media lifecycle: column `media_assets.deleted_at`, grace-period update, no expiry for uploads | 0039 | 0012 |
| Kinds: table `kinds`, column `entries.kind_id`, nine seed kinds for each user, old entries filed by type | 0040 | 0013 |
| Kinds: column `kinds.state` (active or pending), column `entries.kind_proposal_id`, kinds with one entry become pending | 0041 | 0014 |

New settings:

| Variable | Default | Meaning |
|---|---|---|
| `REELDEX_RETENTION_SWEEP_INTERVAL_S` | 3600 | Idle poll interval of the video expiry sweep |
| `REELDEX_RETENTION_SWEEP_BATCH` | 50 | Expired videos that one pass deletes |

`REELDEX_VIDEO_RETENTION_DAYS=0` sets no expiry date for new videos.

What to do on update:

1. Pull the new images and restart `worker`, `bot`, `telegram` and `web`. The migrations run on
   start.
2. Tell your users about the 14-day grace period. They can press "Keep video" for the videos
   they want to keep.
3. Make no other change. A new account gets its seed kinds when its first entry is filed.

Other notes:

- The web container needs no write access to the media folder. Only the worker deletes files.
- The worker skips a source that has a queued or running job.
- The Content-Security-Policy gains `media-src 'self'`.
- The download of the stored video supports HTTP Range requests, so a browser can seek.
