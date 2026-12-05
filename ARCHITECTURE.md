# How DeviceSearch works

This is the document to read before explaining the project to anyone: what it does,
how a query moves through it, why the pieces are shaped the way they are, and which
parts are measured rather than assumed.

---

## 1. The problem

A computer holds several hundred thousand files. Finding one by name is a solved
problem — Spotlight, `find`, `fd` all do it. Three things are not solved:

1. **A fragment.** `InputLayer(shape=(784,))` is twenty-four characters. It is not a
   word, so a word index cannot find it and an embedding model returns "things about
   Keras layers" without returning the line.
2. **Meaning.** "how do I configure the embedding dimension" shares no words with
   the file that answers it.
3. **Media.** A screenshot, a recording, a video frame. There is no text to index.

Each is a different retrieval problem. One index cannot serve all four, so the app
routes each query to the backends that can answer it.

---

## 2. The shape

```
                    ┌──────────────┐
   query ──────────▶│ classify │ what kind of question is this?
                    └──────┬───────┘
                           │ picks backends
        ┌──────────┬───────┴────────┬───────────┐
        ▼ ▼ ▼ ▼
     exact keyword path semantic
   (substring) (FTS5/BM25) (filename) (bge-small)
        │ │ │ │
        └──────────┴────────┬───────┴───────────┘
                            ▼
                    ┌──────────────┐
                    │ image │ SigLIP2: describe a picture
                    │ video │ frames + timestamps
                    └──────┬───────┘
                           ▼
                 ┌──────────────────┐
                 │ merge + rank │ (Reciprocal Rank Fusion)
                 └────────┬─────────┘
                          ▼
                 ┌──────────────────┐
                 │ context build │ token budget, dedupe, 2 per file
                 └────────┬─────────┘
                          ▼
                 ┌──────────────────┐
                 │ answer + cites │ page numbers, timestamps
                 └──────────────────┘
```

---

## 3. The data pipeline

Ingestion is a chain of decisions, and the order matters:

```
walk → is this text or media? → extract → filter → store → index
```

**Extraction dispatches by cost.** UTF-8 read is cheapest; PDF parsing costs
milliseconds; OCR costs seconds per image; Whisper costs seconds per second of
audio. Each is opt-in when it is expensive, and each shows its estimated cost
before starting.

| Extractor | Produces | Method tag |
|---|---|---|
| text read | the file | `utf8` |
| pdftext | text with `[page N]` markers | `pdftext` |
| RapidOCR | text found inside an image | `ocr` |
| Whisper | transcript with `[M:SS]` markers | `whisper` |

The `method` column is not decoration. "Found in scan.pdf" and "found in scan.pdf
via OCR" are different claims about reliability, and a user checking a hit needs to
know which one they are looking at.

**Position markers are load-bearing.** A citation into a 103-page PDF that says
"page 1" is not a citation. The markers are what let a result say *page 12* or
*2:50*.

---

## 4. Storage

One SQLite database, one file per concern:

```
~/.device-search/
├── index.db documents + the FTS5 word index
├── index.db.tri optional trigram index (see §9)
├── vectors.NNNN.npy embedding shards, one file per ~200 documents
├── vectors.manifest.json
├── images/ SigLIP vectors for pictures
└── video/ SigLIP vectors for sampled frames
```

**SQLite holds documents and the word index; the vectors are separate `.npy`
files.** A vector database would be the right choice at ten million chunks; at
these sizes a memory-mapped array and one matrix multiply is faster and has no
operational cost.

**Sharding exists for resumability, not for speed.** A build that dies partway
leaves the shards it finished, with a manifest that records which documents each
covers. Re-running continues instead of starting over.

---

## 5. Retrieval

### Why four backends

| Backend | Answers | Cannot answer |
|---|---|---|
| exact | are these characters in a file? | anything conceptual |
| keyword (FTS5/BM25) | which file is about these words? | paraphrases |
| path | where is the file called X? | content |
| semantic (bge-small) | what is this concept near? | rare strings, exact code |

The classifier reads the query and picks. `InputLayer(shape=(784,))` has punctuation
and no spaces — exact and keyword. "how do I configure X" is a question — semantic
and keyword. A miss causes one broadening pass over the backends it skipped.

### Why fusion rather than concatenation

Reciprocal Rank Fusion merges ranked lists by position:

```
score(d) = Σ 1 / (k + rank_i(d)) k = 60
```

It needs no score normalisation, which matters because BM25 scores are unbounded
(typically 5–40) and cosine similarities sit around 0.1–0.2. Adding those directly
would put every keyword hit above every semantic one.

### Media is a separate tier

Image and video results are shown under their own heading rather than merged into
the ranked list. They answer a different question — *this picture looks like what
you described* rather than *this file contains what you typed* — and a single
numbered list would imply one ranking that does not exist.

---

## 6. Answering

Retrieval returns candidates. Turning those into a sentence is a separate operation
with a separate failure mode: **a list is checked, a sentence is believed.**

The context builder enforces three rules in order:

1. **Drop duplicates.** Overlapping chunks would otherwise be paid for twice and
   make one passage look corroborated when it is a repeat.
2. **Two sources per document.** More than that crowds out other files.
3. **A token budget, not a character count.** Characters do not bound tokens; the
   measured ratio on this corpus is 3.4 characters per token.

The model is told to cite `[n]` for every sentence. The response is then checked:

- a cited number that was not sent means the model is not grounding its output, and
  the whole answer is flagged
- an answer with no citations is flagged as an assertion rather than a result
- "I could not find that" is a valid and expected outcome

---

## 7. Measured, not assumed

The numbers below are from runs on one machine and are recorded in `CHANGELOG.md`
and the commit messages. They are the part worth bringing to an interview, because
each one changed a decision.

| Question | Measurement | Decision |
|---|---|---|
| Is 1000-character chunking safe? | 8 of 5,726 chunks exceeded the model's 512-token window | chunk by tokens, with offsets |
| Is OCR fast enough? | 2.0–7.5 s per image | opt-in, with a cost estimate |
| Does SigLIP find pictures by description? | 3/4 on images with known answers | shipped, with its limits documented |
| Does a cross-encoder reranker help? | MRR 0.5350 → 0.5333, 937 ms per query | **not shipped** |
| Is the trigram index worth it? | 11.1 GB, one query type | optional, off by default |
| How fast is Whisper? | 0.6 s for 8.8 s of audio (14× realtime) | opt-in per recording |
| How fast is video sampling? | 2.58 s per frame by decoding all → 0.19 s by seeking | seek to sample points |

**The reranker is the one to lead with.** It was built, wired, measured against a
benchmark with known answers, and **rejected** — because 937 ms per query bought
nothing. Shipping it would have been easy and defensible, and wrong.

---

## 8. Failure modes that were found by running it

Each of these produced plausible output and no error:

- **A PDF reported one page.** `pdftext` joins pages with no separator, so
  splitting on `\f` produced a single "page". Content was complete; the boundaries
  were gone. Every citation on a 103-page file said page 1.
- **Semantic search was off for a bookkeeping reason.** The vector manifest had been
  quarantined by a schema change, and a bare `except` reported it as corruption. The
  vectors were correct and unread.
- **The trigram index had never been queried.** It was built, filled, marked ready,
  and every query went to the slow path because the query hit the wrong database.
- **`0 pictures, 0 video, 0 audio`** on a machine with 12,554 images, because the
  SQL that extracted extensions computed the wrong position.
- **Buttons with no CSS at all** rendered as browser-default grey, which reads as
  disabled.

The common shape: **the failure returns results, just fewer or slower or from the
wrong place.** A suspiciously round number is usually the tell.

---

## 9. What is deliberately not here

| | why |
|---|---|
| HNSW / IVF-PQ | wrong side of the size threshold; a full scan is faster here |
| A vector database | operational cost with no benefit at this scale |
| Cloud anything | the premise is that nothing leaves the machine |
| Reranking | measured, no gain (see §7) |
| Cross-platform builds | the scripts exist; they have not been run |

---

## 10. Explaining it in five minutes

1. **The problem**: three things a filename search cannot do — fragments, meaning,
   media.
2. **The shape**: classify the query, run the backends that can answer it, fuse by
   rank, build context within a token budget, answer with citations.
3. **The evidence**: the reranker that was rejected, the PDF that reported one page,
   the index that was never queried. Each is a measurement that changed a decision.
4. **The constraint**: everything local, no cloud, no account.
5. **The honest limits**: semantic covers 4,488 of 865,519 documents; image search
   finds pictures rather than counting objects; the build is unsigned.

---

---

---

# Target architecture (planned, not applied)

**Status: not started. Apply after launch.**

## 11. The decision: layered MVC, with a guarded model

**Use MVC. Split the model in two. Enforce one arrow.**

That is the recommendation, stated plainly. It is not hexagonal by name, and it is not
textbook MVC either — it is MVC with the one thing MVC leaves to discipline made
explicit.

    VIEW            apps/desktop/ui/           what is drawn
    CONTROLLER      apps/daemon/routes/        HTTP
                    apps/cli/commands/         terminal
    MODEL
      domain/       packages/domain/           what a search MEANS
      infra/        packages/infra/            where it is STORED

    view  ->  controller  ->  domain  ->  infra        allowed
    anything  ->  view                                 forbidden
    domain  ->  infra ONLY through an interface        allowed, and it is a port

**Why the model is split in two.** "Model" covering both the search logic and the SQL
is what produced a 2,688-line file doing six jobs. The split is the whole point: a
rule about ranking must be readable without a query string in sight.

**Why this and not hexagonal.** Hexagonal is the same idea with more vocabulary. The
value here is the ARROW, not the name, and this project already has enough unfamiliar
terms in it. Call it what it is: MVC whose model is guarded.

**Why not plain MVC.** Plain MVC has no answer for "the model must not import the
view". This codebase has spent a whole cycle on faults that came from one part of the
model reaching into another; the arrow has to be explicit.

## 12. The patterns inside the model

These are already in the code. Naming them is what makes the structure teachable.

| Pattern | Where | What it buys |
|---|---|---|
| **Repository** | `infra/sqlite_store.py` | domain never sees a query string |
| **Strategy** | the five backends: exact, keyword, semantic, path, meta | a sixth backend needs no change to fusion |
| **Pipeline** | classify → filters → backends → fuse → rerank → answer | each stage testable alone |
| **Facade** | `Engine` | one object for the daemon, the CLI and the tests |
| **Observer** | index progress | the writer never knows the UI exists |
| **Command** | `cli/commands/*.py` | one file per command |
| **Value Object** | `Candidate`, `FileDoc`, `Filter` | ⚠️ three faults this cycle came from tuples that meant different things at different arities; a named type makes that impossible |

## 13. File structure: three runtimes, three roots, mirrored names

The three languages are separate runtimes and cannot share one tree. What they can do
is **share vocabulary**, so the same concept sits at the same path in each.

    apps/
      desktop/
        shell/      RUST    main.rs window.rs daemon.rs tray.rs commands.rs
        ui/         JS      app.js
                            search/   run.js render.js media.js keyboard.js
                            setup/    index.js folders.js ai.js code.js
                                      media.js storage.js
      daemon/       PYTHON  routes/ search.py media.py storage.py setup.py
                            llm.py index.py
                            auth.py
      cli/          PYTHON  main.py, commands/ index.py ask.py deep_index.py

    packages/
      domain/       the meaning of a search; imports nothing above it
                    search/   agent.py fusion.py metadata.py multi_hop.py rerank.py
                    media/    images.py video.py audio.py
                    vectors.py semantic.py codegraph.py
                    models.py Candidate FileDoc Filter
                    ports.py  the interfaces domain depends on
      infra/        the outside world
                    sqlite_store.py  onnx_models.py  filesystem.py
      services/     llm.py setup.py secrets.py runtime.py

    bin/            build and release scripts
    test/           mirrors packages/ and apps/

## 14. The rule that makes it findable

A person should locate anything by asking **one question**, not by grepping.

    where does a request come in?     apps/daemon/routes/
    what does the window do?          apps/desktop/shell/
    what is drawn?                    apps/desktop/ui/
    what does a search MEAN?          packages/domain/search/
    where is it STORED?               packages/infra/sqlite_store.py
    where is the model called?        packages/services/llm.py

**Mirroring:** `media` is `ui/setup/media.js`, `daemon/routes/media.py`, and
`domain/media/`. Learning one name teaches you all three.

## 15. Migration order

Each stage ends with `npm test` passing and its own commit, so any stage reverts alone.
**Lowest risk first.**

1. **`src-tauri/src/main.rs` -> five files.** One language, no runtime coupling.
2. **`ui/setup.js` -> one file per tab.** Five tabs share one `render()`; splitting by
   tab removes the bug class that has hit this panel five times.
3. **`server.py` -> `apps/daemon/routes/`.** Routes first, `Engine` untouched, so the
   diff is mechanical.
4. **`ui/app.js` -> `search/`.** After step 2, which sets the module pattern.
5. **`packages/` -> domain / infra / services.** Pure renames once the arrow is already
   enforced by imports.

## 16. What must survive the move

- **`npm test` is the net** — jsdom suite, Python syntax checks, e2e harness. Every
  stage passes it before committing.
- **`bin/check-assets.js` verifies the UI is embedded in the binary.** Keep it failing
  the build rather than warning.
- **The comments that record WHY are the most valuable thing here.** They move with the
  code they explain and are not deleted to make a file shorter.

---

# Inside the files (planned, not applied)

**Status: not started. Apply during the overhaul, stage by stage.**

§11–16 decided where files live. This decides what is inside them, so that opening a
file tells you what it does before you read a line of it.

## 17. The order inside a file is the story it tells

Every file has the same six parts, in this order. **A reader who sees only the first
screen should know what the file is for and where it starts.**

    1.  A docstring: what this file IS, and what it is NOT.
    2.  Constants and configuration it owns.
    3.  Types it defines (dataclasses, interfaces). Nothing else.
    4.  The public entry point(s), written TOP DOWN.
    5.  Internal helpers, in the order they are first called.
    6.  Nothing else.

**Top down means the reader meets `search()` before the five functions `search()`
calls.** The alternative — helpers first, entry point buried at line 800 — is why
`server.py` is hard to open.

    # sqlite_store.py
    """Stores documents and their text. Knows SQL; knows nothing about ranking,
    HTTP, or what a query means."""

    SCHEMA_VERSION = 4

    class Candidate: ...

    class SqliteStore:
        def search_exact(...):      # what callers come here for
        def search_keyword(...):    # the other thing they come for
        def _prepare(...):          # helpers below, in call order
        def _row_to_candidate(...):

## 18. What a function must be

**One job, named for the verb.** If the name needs "and", it is two functions.

    ❌  def load_and_score_and_save(...)
    ✅  def load(...)   def score(...)   def save(...)

**Guard clauses first.** The reason a function refuses to run belongs at the top, not
inside an `if` three levels down.

    def follow(store, candidates, max_hops=1):
        if not candidates or max_hops < 1:
            return [], trace            # refuse first
        ...                             # then the work

**Length is a smell, not a rule.** Under ~40 lines is the target. A function that needs
to be 100 is usually two functions sharing local state.

**Return one shape.** ⚠️ Not `(doc_id, score)` from one branch and
`(doc_id, path, score)` from another. Three faults this cycle came from callers
unpacking a tuple that meant something different than they assumed.

**No output parameters.** Return the result; do not append to a list the caller passed.

## 19. What a docstring must say

**What it does** in one line. **Why it exists** if the answer is not obvious. **What it
refuses** — the conditions under which it does nothing.

    def maybe_refresh(self) -> dict:
        """Re-crawl when the index has not been touched recently.

        A full incremental pass measured at 16 seconds for 597,000 files, so an index
        days old is not a cost the user chose - it was a button nobody pressed.

        Returns {"started": False} when auto-refresh is off, another crawler is running,
        or the index is younger than the threshold.
        """

⚠️ **The comments that record WHY are the most valuable thing in this codebase.** They
move with the code and are never deleted to make a file shorter.

## 20. Names

| Thing | Convention | Example |
|---|---|---|
| module | lowercase, the noun it holds | `multi_hop.py`, `vectors.py` |
| class | PascalCase, the thing | `Candidate`, `SqliteStore` |
| function | verb phrase | `follow`, `build_context` |
| predicate | `is_` / `has_` / `can_` | `is_text_file`, `has_text_query` |
| private | leading underscore | `_write_manifest` |
| constant | UPPER_SNAKE | `MAX_FILE_BYTES` |
| boolean | reads as a sentence | `pure_filter`, `auto_repair` |

**A name must not lie.** ⚠️ `image_index_built` once meant "the file exists" while the
interface read it as "the pictures are covered". If a name has two meanings, it is two
names.

## 21. Boundaries inside a file

**A function may only call:**
- functions defined below it in the same file,
- its dependencies injected into the object,
- the standard library.

**It may not reach across a module it does not own.** `domain/` importing `infra/` is
allowed only through `ports.py`. `infra/` importing `domain/` is allowed - it implements
the domain's interfaces.

⚠️ **No module-level mutable state** except a named cache with a lock. This cycle has
already produced a search cache, a fingerprint cache and a corpus cache; each one is
fine, but only because it was written down.

## 22. Errors

**Swallowing is a decision, and it must be justified in a comment.** A bare
`except: pass` that hides an IndexError made multi-hop look implemented for weeks.

**Every failure has three parts:** what failed, why (if known), and what the user can
do. A message without the third is a dead end.

**Return the reason, do not log it.** A caller that logs cannot show it; a caller that
receives it can.

## 23. What "done" looks like

A new file passes all of these before it is finished:

1. The first screen says what the file is for.
2. The public entry point is above the helpers it calls.
3. Every function is one verb, one job.
4. Every tuple that crosses a boundary has a name.
5. Every refusal is a guard clause at the top.
6. Every `except` says why it is not re-raised.
7. There are no two names for one thing, and no one name for two things.

---

# RESUMING THIS WORK

**Branch: `refactor/architecture`. Nothing is merged to `master` until every stage is
done and the app runs.**

## Why a branch

The refactor moves files that everything imports. On `master` a half-finished move is
an application that does not start. On a branch it is a commit nobody has taken yet.

## The rule for this branch

**One stage per commit. `npm test` green before each.** If a stage cannot be made green,
revert that stage and leave the rest — the stages were chosen to be independent for
exactly this reason.

    git checkout refactor/architecture
    npm test                       # must pass before you start
    # ... do stage N ...
    npm test                       # must pass before you commit
    git commit -m "Stage N: ..."

## Before merging

The branch merges only when **all** of these are true, measured not assumed:

1. `npm test` passes — jsdom suite, Python syntax, e2e harness.
2. `./bin/make-app.sh` completes and **`✓ ui/... embedded`** is printed for all five
   files. A stale UI is the failure this cycle spent a day on.
3. `./.venv/bin/python -m device_search.cli --help` works.
4. The app launches, answers `config.py` in under a second, and shows pictures for
   `a picture of a dog`.
5. **Every one of the five settings tabs renders its own content and nothing else.**

    git checkout master
    git merge --no-ff refactor/architecture

⚠️ **Use `--no-ff`.** The stages are worth seeing in the history as one deliberate
change, not as fifty commits that look like ordinary work.

## What a fresh session needs to know

- **`ARCHITECTURE.md` §11–23 is the specification.** Read it before moving anything.
- **`NOTES.md` is the memory.** It holds the measurements, the mistakes already made,
  and the invariants that must not be broken.
- **The comments recording WHY are not deleted** to make a file shorter. They are the
  most valuable thing in the codebase.
- **If a stage reveals something the spec did not anticipate, change the spec first, in
  its own commit, then do the work.** A refactor that silently improves on its own plan
  is a refactor nobody can review.

## Working preferences (carried over so a new session does not have to learn them)

- **No emoji in code or UI.** The codebase must not look generated.
- **Plain language in the interface.** Not "index coverage" — "11,149 of 12,566
  pictures searchable".
- **One action beside every message that reports missing data.** A gap with no button
  beside it is a dead end.
- **Short answers.** The user has asked repeatedly for less explanation, not more.
- **Never claim something works without running it.** This cycle produced four fixes
  that broke something else, and every one of them was written by reading code instead
  of rendering the result.
- **When a fix touches a shared name — a CSS class, a dict key, a cache — check who
  else uses it first.** Six class names were reused by accident in one afternoon.
- **Never kill a long job to investigate something else.** It cost a complete image
  index (11,149 vectors down to 862) in this cycle.
- **`master` is what runs. `refactor/architecture` is where moves happen.** Never mix
  them.
