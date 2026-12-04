# Notes

## THE GOAL, IN ONE SENTENCE

**A very smart Spotlight.** Understand what the person is asking, return the best
result, and when it cannot, show them exactly how to get it - the missing folder, the
number of files it skipped, the reason a filter found nothing.

Every decision is measured against that. A feature that returns rows without
understanding the question is worse than one that says "I did not look there yet."


The short version of how this app works and what it must never do. Read this before
changing anything. It exists because the same mistakes kept being rediscovered.

---

## The shape

```
daemon (Python, port 8734)  ←  the only thing that knows anything
        ↑ HTTP + token
interface (webview)         ←  shows what the daemon reports, never guesses
```

**The interface never computes state.** If it needs to know whether the index is
stale, how many documents there are, or what stage startup is at, it asks.

---

## The one rule

**Never tell the user something is missing without telling them what to do about it.**

Every message about absent data ends in a button that opens the panel that fixes it.

---

## Startup

- The daemon binds its socket **first**, then opens the engine, so it can report
  its own stage while starting. Roughly 15 seconds.
- **`/api/health` is the only liveness signal.** It must never raise and must never
  block. Expensive work belongs on a background thread.
- **There is exactly one "not ready" indicator**: `#boot`, a translucent overlay
  with a spinner and one line of text. It blocks input.
- **Do not add a second one.** No banners, no status lines, no stage lists in the
  results area. One overlay.
- **The overlay is a scrim, not a curtain.** Roughly `rgba(28,28,30,.34)` and **no
  backdrop blur** — a blur averages everything underneath into a flat field and the
  result is opaque however low the opacity is. The search bar must stay visible
  through it, because it is what the user is waiting to use.
- **The spinner sits below the search row**, not centred on the whole window.
- **A field that is not known yet says "starting", never "off".** The daemon is
  ready before `warm()` finishes, so `semantic` is briefly unknown. An empty value
  rendered as "semantic off" — a claim about the feature rather than the loading.
  The interface also re-polls until it resolves, because one reading of a value
  that changes is a snapshot presented as a fact.

---

## Storage

Everything lives in `~/.device-search`. It reached **19 GB** here, of which **only
5.9 GB was the documents' text** — the rest was index I had built without being
asked.

**Nothing expensive is built without consent.**

| Part | Size | How it is created |
|---|---|---|
| `index.db` | 10.7 GB | `ds index` — the text, keyword index, code graph, `paths_tri` |
| `index.db.tri` | 7.2 GB | **only** `ds deep-index` (prompts) or the button in Settings |
| vectors | 6.5 GB if complete | `ds index` |
| images / video | MB | Media panel, with cost |

**Never build the code index automatically.** It is 7.2 GB for a feature only
programmers use. `_tri()` must not create it, and `--yes` must not skip the prompt.

**`paths_tri` is built during `ds index`.** It is 1.3 GB and makes every filename
search 7 s faster, so it belongs to the index the way the keyword index does —
and it appears in Storage so it is visible and removable.

**The WAL is checkpointed every five minutes.** It reached 3.66 GB because a
long-lived process held the database open and SQLite will not checkpoint while a
reader is. It should be near zero.

**Uninstalling must remove everything.** Dragging the app to the Trash leaves all of
the above behind. The Storage panel has a "Remove everything" action that deletes
only `~/.device-search`, and refuses if the resolved path does not end in that name.

---

## Long operations

| Operation | Cost | Consent |
|---|---|---|
| Meaning index | ~18 hours | offered, never automatic |
| Image descriptions | ~45 min | offered |
| Video frames | ~7 min | offered |
| Audio transcripts | ~7 min | offered |
| Code index (trigram) | 9 min, 6.8 GB | offered on first fragment query |
| Path index | 60 s, 1.3 GB | built with the index |

**Auto-repair acts only when vectors are WRONG, not when they are merely
incomplete.** A coverage gap is a fact to show, not damage to fix silently.

---

## Performance invariants

Measured on 866,000 documents. If a change makes any of these worse, it is wrong.

| | |
|---|---|
| Search, any kind | **under 2 s** |
| Health | **under 0.2 s** |
| Folder list | **under 1.5 s** |
| Startup | **under 30 s** |

**Rules that produced those numbers:**

- `COUNT(*)` must go through an index, never the table (rows hold document text).
- `LIKE 'prefix%'` cannot seek — use a range comparison.
- A covering index for any query that needs a second column.
- Anything that reads every document's text runs **once**, is **cached to disk**,
  and **never on the request path**.
- Python threads share the GIL. A CPU-bound loop over 800,000 rows blocks every
  other request in the process.

---

## Retrieval

### LATER: the 2 MB cap is applied by size, not by kind

`MAX_FILE_BYTES = 2 MB` is justified in config.py entirely in terms of BINARIES - disk
images, utf-8 replacement characters, symlink loops. The check never asks what kind of
file it is, so a large log is treated exactly like a large disk image.

Measured on this machine:

    too_large : 457 files, 32.2 GB
      mostly binary (.class 512, .ttf 116, .jar 110, .zip 41)
      but 63 are TEXT, 467 MB - 94.7 MB error.log, 69.3 MB debug.log.txt,
      32.9 MB mongo.log, 10.6 MB raw.jsonl

The limit is right for 394 of them and wrong for 63 - the logs, which are exactly what
someone searches for. It is also why "files over 100 MB" could not be answered from the
corpus, and why the skipped table had to exist as a workaround.

FIX: decide by type. Binary extensions skipped at any size (as now). Text indexed fully
to 2 MB, and above that index the FIRST AND LAST N MB with the truncation VISIBLE in
results - otherwise "no match" for something in the middle of a file is the same lie as
a stale index reporting "not found".

Start by measuring what those 63 files add: 467 MB of source against the 6 GB already
indexed suggests simply raising the cap for text, and truncating only above ~10 MB.

### LATER: `mtime` is not arrival time

The time filters read the FILE's modification time. A file copied from a backup, restored
from an archive, or checked out by git keeps the timestamp it had at its source - so it
can arrive on this machine today and never appear in "files modified today".

That is correct for "what did I work on" and wrong for "what arrived on my disk". They
are different questions and the app currently treats them as one. Fixing it means
recording a second timestamp when a path is FIRST SEEN, and letting the user say which
one they meant.

### LATER: the skipped table and the documents table disagree

Measured on "files over 100 MB modified today":

    answer_error : "No file size >= 100 MB, modified today."
    rows         : 10

`run()` reads big files from `skipped`; `count()` only counts `documents`. So the count is
0 while the list is not empty, and the sentence denies the rows underneath it.

Worse: `since`/`until` are NOT applied to `skipped`, because that table has no mtime
column. The ten rows are 100 MB+ files from ANY date presented as an answer to
"modified today". A filter that silently drops half of itself is the same fault as the
reporting one, in the other direction.

FIX: store mtime in `skipped`, and make `count()` add both tables. A filter's count and
its rows must come from one query.

### LATER: a pure filter still runs every text backend

Measured on "files from last week" and "all the .md files":

    pure_filter : True
    backends    : {'keyword': 400, 'exact': 0, 'path': 400}

`has_text_query()` has already decided there is no subject - every remaining word is
filler ("files from", "all the files"). The backends are called anyway, with that
filler as the query, and return 800 rows that cannot outrank the filter only because
`meta` is weighted 6.0. Two costs, neither of them visible in the result:

  time      the searches are pure overhead on every filter query
  honesty   they are fused into the list, so a filter's rows are ranked against
            results for the word "files" rather than standing alone

THE FIX: when `pure_filter` is true, skip every text backend. Not weight them lower -
do not run them. Then the filter's result is the result.

This is the same class as the other faults in this file: a decision made correctly in
one place (`has_text_query`) and not applied where it matters.

**A MATCH BY NAME IS NOT A MATCH BY CONTENT.** `lexical` includes `path`, so a file
whose NAME contains the words was drawn under "your words are in these files" - and
`Retry.php` contained the phrase zero times. Rows now carry a narrower `content` flag
(exact, keyword, meta) and the header only claims content when it is true.

**CITATIONS NAME THE PARENT DIRECTORY.** `[1] Retry.php` reads as the user's own file.
`[1] src/Retry.php` and `[1] Aws/RetryMiddleware.php` make it obvious that two
different libraries answered, which is the correct answer to a device-wide question.

**THE CONTEXT BUDGET IS SHARED, NOT SPENT IN ORDER.** `min(remaining, per_source)`
let the first sources take 1,200 each until nothing was left, so five of six arrived
truncated and one arrived empty. It is now `remaining / slots_left`, reserving room for
the sources not yet read.

**DIRECTORIES AND EMPTY FILES ARE NEVER SOURCES.** A folder named `retry` is a strong
path match and has no text. The answer path filters to documents with content.

**A LITERAL FRAGMENT MUST LEAD WITH `exact`.** Two bugs made `InputLayer(shape=(784,))`
return files named `shape`:

  `_weights["path"] = 4.0` while exact stayed at the default 1.0 — a filename outranked
  a literal match four to one.

  The primary-backend choice tested `_path_top >= 3.0` BEFORE `_kind == "code"`, and
  path_search gives 3.0 for a name starting with one token. A folder called `shape`
  scored 12.0 ("a directory whose name is the query") against a five-token fragment.

The rules now: exact is weighted 4.0, a multi-token fragment leads with exact unless a
file is named the whole query, and a question leads with semantic (a question sharing
a word with a directory name is still a question).

**Quoted queries are literals.** The quotes are stripped before searching, they never
broaden, they never grep unindexed files, and a miss says so in words. Searching for
the quote characters is why quoted and unquoted returned the same list.

| Backend | For | Cannot |
|---|---|---|
| path | `config.py` | content |
| keyword (FTS5) | `retry backoff` | paraphrases |
| exact (trigram) | `InputLayer(shape=(784,))` | anything conceptual |
| semantic | `how do I configure X` | rare strings |
| metadata | `files over 100 MB` | content |

**Media is a separate tier**, never fused with BM25. Scores are not comparable.

**Media is drawn AFTER the file list, never before.** A filename-shaped query is
answered by the filename; pictures of that word are a second observation.

**Media always runs.** A keyword gate was tried and removed: it was a regex guessing
at intent and it missed queries that genuinely appear inside an image. A measured
score floor does the work instead - on this corpus SigLIP runs 0.06 (nothing) to 0.17
(a real match), so the floor is 0.145.

**No horizontal scrolling.** Paths and snippets wrap. A path has no spaces, so it
needs `overflow-wrap: anywhere` or it forces the panel wider than the window.

**`overflow-y: auto` silently makes `overflow-x: auto`.** Locking `html`, `body` and
`#box` was not enough: `#results` scrolled sideways on its own, and `width:
max-content` on `.row` let a long path push it wide. If a scrollbar appears, look for
the nearest `overflow-y` and set `overflow-x: hidden` beside it.

**Coverage gaps are reported per query.** A filename search does not need the image
index and must not be offered it.

---

## Storage

```
~/.device-search/
├── index.db        documents + FTS5 + paths_tri + symbols/edges
├── index.db.tri    code-fragment trigram (optional)
├── images/         SigLIP vectors
├── video/          frame vectors
├── index.status.json
└── daemon.log      line-buffered, or a hung start writes nothing
```

- **Every schema change is idempotent** and runs once.
- **Indexes are never created by accident.** A missing index file must not be
  silently replaced with an empty one.
- **Log output is line-buffered.** An empty log should mean nothing happened, not
  that it was never flushed.

---

## Before saying "done"

1. **Run `npm test`** — 32 checks, including Python syntax.
2. **Launch the app and wait for it to actually be ready.** A green build is not a
   working app. The daemon log is the place to look.
3. **Search something.** `config.py` and `InputLayer(shape=(784,))`.
4. **Check the daemon log is empty.** No tracebacks.
5. **Never `git checkout --` a file you have edited without committing first.**

---

## Mistakes already made, so they are not made again

- `executemany` with a list of strings — it treats each as a parameter set.
- Deleting the trigram index to save disk, which broke the headline feature.
- `if cand:` treating "no matches" as "the index is broken", then scanning 8 GB.
- A health handler that recomputed 6 GB of text lengths on every poll.
- A 30-second timeout for a 105-second startup.
- Reading an empty log as "nothing happened" instead of "nothing was written".
- Building a second loading indicator instead of fixing the first.
- Reporting a bug from truncated output without checking the full value.

## AFTER LAUNCH: restructure

`ARCHITECTURE.md` ends with a target layout and a five-stage migration order. Nothing in
it has been applied. The rule to hold to when it is: **routes -> services -> core ->
store, one direction**, and every stage ends with `npm test` passing and its own commit.
