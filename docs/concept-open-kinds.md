# Concept: kinds that grow with the library

Status: proposal (2026-11-10). Nothing here is built yet.

## Problem

Entries have one of four fixed types: place, tool, idea, recipe. Whatever a video is about has to
fit one of them. What does not fit is forced into the nearest type or dropped:

- a workout routine, a trading rule and a testing method are filed as "tool";
- a company, a file format and an AI model are "tool" too;
- a scientific paper, an outfit idea, a book, a film, a person to follow get no entry or a wrong one.

The model already notices the difference: next to the fixed type it writes a free-text
`category`, and across today's tools that field reads software, hardware, technique, skill,
AI model, robotics, text-to-speech model and more. Nobody collects, cleans or shows these.

A fifth and sixth fixed type would only move the wall. The owner will keep saving things nobody
planned for, so the list of kinds has to follow the library, not the other way round.

## Idea in one paragraph

Keep a small number of fixed **shapes** in code, because shapes decide how an entry is stored,
shown and merged. Inside a shape, let **kinds** be an open, per-user vocabulary that the pipeline
proposes from what it sees and the owner confirms with one tap. A confirmed kind is applied to old
entries by the pipeline itself. The mechanism already exists in small: event types
(`eventtype.py`) are coined per entry, matched against the labels the user already has, and are
never a fixed list.

## Layer 1: shapes (fixed, in code)

A shape is a storage and display contract, not a topic.

| Shape | What it holds | Covers today | Would also cover |
|---|---|---|---|
| place | a spot on the map, dates | place | |
| thing | something with a name you look up, optional link | tool | product, paper, book, film, game, person, company, model |
| how-to | ordered steps, optional list of items with amounts | recipe | workout routine, method, technique, DIY build, setup guide |
| note | one insight in free text | idea | rule of thumb, quote, outfit or gift idea |

Four shapes, each with one renderer and one merge rule. "Recipe" becomes a kind of how-to:
ingredients are its item list. A workout routine is the same shape: the exercises are the steps,
sets and reps are the amounts. This alone fixes the missing exercises found in the audit, without
a new type.

## Layer 2: kinds (open, per user)

A registry table per user: label (in the owner's language), shape, one-line description, status
(proposed, active, merged into another kind, declined), and optionally a few extra fields.

Seeded with what exists: place kinds as today; thing: tool, product, hardware, model; how-to:
recipe, routine, technique; note: idea.

### How a new kind appears

1. **Coin.** Extraction names the kind of each entry in one or two words, from the entry alone.
   It is not shown the list while naming: `eventtype.py` documents that a small model shown the
   list picks the first label it sees for everything.
2. **Match.** In code first (case, spelling, the punctuation folding already used for keys), then
   one short model question for synonyms ("Trainingsplan" = "Routine"?). A match uses the existing
   kind. No match files the entry under the shape's default kind and records the coined label as a
   proposal.
3. **Collect.** Proposals are counted per user. Content from videos is untrusted, so a label only
   ever becomes a counter: length and character limits, never executed, never shown unescaped.
4. **Propose.** When the same proposal comes from at least three entries out of at least two
   videos, the owner gets one card: "New kind 'Paper' for these 4 entries?" with accept, rename,
   merge into an existing kind, decline. One video can never create a kind.
5. **Apply.** On accept the kind becomes active and the registry version goes up. A background
   pass re-checks entries whose `kind_version` is older, the same way dedupe re-checks pairs when
   its rules version changes. No hand edits, and a declined proposal is not asked again.

### Extra fields for a kind (later)

Some kinds deserve structure: a paper has authors and a link, a product a price, a routine a
duration. On accept, one model call drafts up to five fields from the entries that triggered the
proposal, each of a fixed field type (text, number, link, list, date). The owner sees them on the
same card and can drop any. The payload is already JSON, so no migration; the entry page renders
field types generically. Filling the fields is a second, focused extraction call for entries of
that kind only, which suits a small model better than one growing prompt.

## What changes for the owner

- Filter and search by kind ("show all routines"), and kinds as chips on the Ask page.
- Once in a while one card asking about a new kind. Nothing changes without a tap.
- The entry page shows steps for any how-to, not only for recipes.

## Guardrails

- At most about 20 active kinds per user; beyond that, a proposal must name the kind it replaces
  or merges with.
- Kinds never change the shape of existing entries automatically. Moving an entry between shapes
  (a "tool" that is really a how-to) is a re-extraction of its videos, queued by the pipeline.
- Labels are data. They are matched, counted and escaped, never interpreted.
- Every step is measurable with `reeldex extract-eval`: entries per kind, share of entries in a
  default kind, proposals per run.

## Steps, smallest first

0. **Measure, no behaviour change.** Add the coined kind to the extraction output and only log it.
   One `extract-eval` run over the library shows which kinds would emerge and how consistent the
   small model's labels are. If the labels are noise, the concept stops here at no cost.
1. **Shapes.** Generalise recipe to how-to (steps + items) and let the prompt use it for routines
   and methods. Techniques stop being tools.
2. **Registry and matching.** Kinds table, seed, coin-then-match, filter in the UI.
3. **Proposals.** Counter, card, apply pass.
4. **Fields per kind.**

## Open questions

- Should accepted kinds apply automatically when the model is very sure, or always ask? Proposal:
  always ask at first, the cards are rare.
- The same loop could propose fields for existing kinds ("price" turns up on many restaurants).
  Worth doing after step 4, not before.
- Owner's notes that are requests ("find the repo for this") are a different thing: they are tasks
  on a video, not kinds of entries. They need their own small concept.
