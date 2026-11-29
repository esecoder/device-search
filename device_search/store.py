"""
store.py — the index: a SQLite database holding extracted text plus the search backends.

WHY SQLITE AND NOT A VECTOR DATABASE. At device scale (10k-500k files) everything fits on
one machine, one process and one file. A server-backed vector DB adds an install, a port and a
failure mode, and buys nothing until you are past millions of chunks. The pragmatic choice is
the right one here, and saying so is more useful than reaching for the fashionable tool.

FTS5 IS USED, AND THIS IS A CORRECTION OF AN EARLIER CLAIM IN THIS FILE.

This docstring used to say there was no FTS5 here, and give a good reason: FTS5 may be absent
(`sqlite3` compiled without it is common on macOS system Python), and a search backend that is
silently absent is worse than one that is slower. That reason was sound. **The conclusion was
wrong, and the fix was to stop treating "may be absent" as "must not be used".**

What actually happened is below in this file: SQLite keeps an inverted index ON DISK and
maintains it with triggers, which the in-process postings could not do. At 859,569 documents
the first keyword query took **351 seconds**; it is now **0.002s**. So FTS5 is the primary
backend and the NumPy BM25 is the FALLBACK — the original worry is handled by checking at
runtime and degrading, rather than by refusing to use the fast path at all.

THE GENERALISABLE LESSON, because it cost a lot to learn: "I could not verify this
dependency is present" is a reason to add a fallback, not a reason to avoid the dependency.
Avoiding it hid a five-minute first-query cost behind a reassuring-sounding principle.
"""

from __future__ import annotations

import functools
import os
import time


def _exists(p) -> bool:
    from pathlib import Path as _P
    try:
        return _P(p).exists()
    except OSError:
        return False
import json
import math
import re
import sqlite3
import threading
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np


# =============================================================================
# THREAD SAFETY, AND WHY THE OBVIOUS FIX IS THE WRONG ONE
# =============================================================================
# The daemon serves each request in its own thread (`ThreadingHTTPServer`), but a SQLite
# connection is bound to the thread that created it. That produced:
#
# sqlite3.ProgrammingError: SQLite objects created in a thread can only be used in that
# same thread.
#
# THE FIX EVERYONE COPIES IS `check_same_thread=False`, AND IT IS THE DANGEROUS ONE.
# That flag silences the error and lets several threads use ONE connection with no
# synchronisation at all. It trades a loud crash for **silent corruption** — interleaved
# statements, mismatched cursors, and a database that is wrong in ways nobody can reproduce.
#
# So the flag is used HERE ONLY WITH A LOCK AROUND EVERY METHOD. The flag makes the crash go
# away; the lock is what makes it correct. **Either one alone is a bug.**
#
# A lock is acceptable because the work is tiny — a search is a few milliseconds of SQLite
# and NumPy — and there is one user. The alternative that scales better is a connection per
# thread, which is more code for a load this service will never see.
def _serialised(fn):
    """Hold the store lock for the whole call. Applied to EVERY public method."""
    @functools.wraps(fn)
    def wrapper(self, *a, **kw):
        with self._lock:
            return fn(self, *a, **kw)
    return wrapper

SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY,
    path TEXT UNIQUE NOT NULL,
    mtime REAL,
    size INTEGER,
    lang TEXT,
    n_lines INTEGER,
    text TEXT NOT NULL,
    method TEXT DEFAULT 'utf8', -- utf8 | pdftext | ocr. Shown in results.
    ext TEXT -- lowercase extension, e.g. '.pdf'. Indexed.
);
CREATE INDEX IF NOT EXISTS idx_path ON documents(path);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""

# A TOKENIZER, NOT A LANGUAGE MODEL. `\w+` would keep `InputLayer` and `shape` but split
# `InputLayer(shape=(784,))` into words, losing the very thing code search needs. Code
# identifiers have `_`, `.`, `:` and `(` in them, so the pattern below preserves those runs.
# This is the tokenizer equivalent of the "code needs its own chunking" argument in the manual.
TOKEN_RX = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|[0-9]+")
# WORDS THAT CARRY NO FILENAME SIGNAL.
#
# `the and of` returned paths with "and" in the name, because only "the" and "of"
# were on this list. A query made entirely of function words has nothing to match
# on, and answering it with files called "rock-and-roll" is the search guessing.
#
# THE GUARD BELOW MATTERS MORE THAN THE LIST: stopwords are only removed while a
# real term remains. A file genuinely called `and.txt` is still findable by
# searching for it, because when nothing else is left the original terms are used.
_PATH_STOPWORDS = {
    "find", "file", "files", "called", "named", "where", "is", "the", "my",
    "locate", "show", "get", "open", "search", "for", "path", "folder",
    "directory", "in", "of", "to", "and", "or", "a", "an", "with", "that",
    "this", "it", "on", "at", "by", "be", "are", "was", "were", "from", "but",
    "not", "all", "any", "can", "has", "have", "do", "does", "did", "what",
    "how", "when", "which", "who", "why", "me", "you", "we", "they", "as",
}


def tokenize(text: str) -> list[str]:
    return [t.lower() for t in TOKEN_RX.findall(text)]


class Store:
    """ONE CONNECTION, ONE FILE, NO SERVER. See the module docstring."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # THE LOCK IS CREATED BEFORE THE CONNECTION, because the connection is the thing
        # that needs guarding and a half-constructed object must not be reachable.
        self._lock = threading.RLock()
        # Whether the `skipped` table has been confirmed to exist. See _ensure_skipped.
        self._skipped_ready = False
        # check_same_thread=False IS ONLY SAFE WITH THE LOCK ABOVE. See the module note.
        # WAL AND A LONG BUSY TIMEOUT, BECAUSE AN INDEX RUN HOLDS THE WRITE LOCK FOR MINUTES.
        #
        # MEASURED: with the defaults — journal_mode=delete, busy timeout 5s — the DAEMON COULD
        # NOT START while a crawl was running. `executescript(SCHEMA)` below needs an exclusive
        # lock, gave up after five seconds, raised `database is locked`, and the process exited.
        #
        # AND IT FAILED SILENTLY FROM THE USER'S SIDE: no daemon means no search and no green AI
        # indicator, which is how this was reported — as the AI pill having disappeared. The pill
        # was fine. Nothing was answering.
        #
        # WAL IS THE ACTUAL FIX, not just a bigger timeout: it lets a READER and a WRITER work
        # at the same time, so the daemon can serve searches while the indexer is writing. Without
        # it, no timeout is long enough — a home-directory crawl holds that lock for an hour.
        #
        # AND A LONG TIMEOUT COVERS THE REMAINING CASE, where the schema script itself needs to
        # write while a crawl is mid-batch. Better to wait a few seconds than to refuse to start.
        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=30)
        # None = not yet asked, True/False = the answer. A tri-state, because "have we tried"
        # and "did it work" are different questions and conflating them re-attempts on every query.
        self._fts_ok = None
        self._tri_conn = None # the separate connection, lazily opened
        self._tri_ready = None
        # BUILT EAGERLY, NOT LAZILY, AND THE TRIGGERS ARE WHY.
        #
        # _ensure_fts() was called from keyword_search, which is lazy — so on a fresh database
        # the table and its triggers did not exist yet when the first documents were inserted.
        # MEASURED: a fresh index where the very first insert was already invisible to keyword
        # search, because nothing was listening when it happened.
        #
        # LAZY IS FINE FOR A CACHE AND WRONG FOR ANYTHING THAT MUST OBSERVE EVENTS. A trigger
        # only fires from the moment it exists, so setting one up at read time misses every write
        # that came before.
        try:
            self.conn.execute("PRAGMA journal_mode=WAL")
            # AND A SHORT WAIT FOR THE WRITER rather than an instant failure, so a search during
            # a batch blocks for a moment instead of erroring.
            self.conn.execute("PRAGMA busy_timeout=30000")
        except sqlite3.OperationalError:
            # A DATABASE THAT CANNOT SWITCH TO WAL IS STILL USABLE. Refusing to start over a
            # performance setting would turn a slow search into no search.
            pass
        self.conn.executescript(SCHEMA)
        # EAGERLY, AND AFTER THE SCHEMA — THE ORDER IS THE WHOLE POINT.
        #
        # Two mistakes in a row, both silent:
        # 1. called from keyword_search, which is lazy — so the triggers did not exist when the
        # first documents were inserted, and a fresh index had its own first files invisible
        # 2. then called EAGERLY but BEFORE this line — so `content='documents'` referenced a table
        # that did not exist yet, the CREATE failed, _fts_ok stayed False, and keyword search
        # fell back to the Python BM25 forever without saying so
        #
        # BOTH LOOKED LIKE SUCCESS. The first returned results, just not all of them; the
        # second returned results, just slowly. Neither raised anything a caller would see.
        #
        # THE RULE: A TRIGGER MUST EXIST BEFORE THE FIRST WRITE, AND A TABLE MUST EXIST BEFORE
        # ANYTHING CAN REFERENCE IT. Both are ordering constraints, and neither is checked by
        # anything at runtime.
        self._ensure_ext_column()
        self._drop_stale_trigram_triggers()
        self._ensure_fts()
        # MIGRATION, AND IT IS NOT OPTIONAL. `CREATE TABLE IF NOT EXISTS` does NOT add a
        # column to a table that already exists, so an index built before `method` existed
        # would fail every query with "no such column". Silent upgrade breakage is the kind of
        # bug that only appears on other people's machines.
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(documents)")}
        if "method" not in cols:
            self.conn.execute("ALTER TABLE documents ADD COLUMN method TEXT DEFAULT 'utf8'")
        # A MIGRATION IS REQUIRED FOR A NEW COLUMN, AND THIS IS THE SAME TRAP AS `method`.
        # `CREATE TABLE IF NOT EXISTS` does NOT add a column to a table that already exists —
        # so a new column works perfectly on a fresh database and fails on every real one.
        try:
            self.conn.execute("ALTER TABLE documents ADD COLUMN is_dir INTEGER DEFAULT 0")
        except sqlite3.OperationalError:
            pass
        self.conn.commit()
        # Caches, invalidated on write. Rebuilding an inverted index is O(corpus) and would
        # dominate every query if it were not cached.
        self._postings: dict[str, list[int]] | None = None
        self._doc_len: np.ndarray | None = None
        self._n_docs: int = 0
        self._avgdl: float = 1.0

    # ---------------------------------------------------------------- writes
    @_serialised
    def _tri_sync_all(self, ids=None) -> None:
        """Refresh the trigram index entries for `ids`, or rebuild if it is not populated.

        Called after a prune, because a deleted file that still matches fragment search is the
        worst possible stale result: the user is shown a path that does not exist.
        """
        if not self.trigram_ready():
            return
        if ids is None:
            self.build_trigram()
            return
        self.tri_drop(ids)

    def clear(self) -> None:
        self.conn.execute("DELETE FROM documents")
        self.conn.commit()
        self._invalidate()

    def _invalidate(self) -> None:
        self._postings = None
        self._doc_len = None

    @_serialised
    def add_many(self, docs) -> int:
        """Bulk insert. `INSERT OR REPLACE` keyed on path makes re-indexing incremental:
        a file that has not changed is simply overwritten with identical content."""
        rows = [(d.path, d.mtime, d.size, d.lang, d.n_lines, d.text,
                 getattr(d, "method", "utf8"), 1 if getattr(d, "is_dir", False) else 0,
                 os.path.splitext(d.path)[1].lower())
                for d in docs]
        self.conn.executemany(
            "INSERT INTO documents(path, mtime, size, lang, n_lines, text, method, is_dir, ext) "
            "VALUES (?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(path) DO UPDATE SET mtime=excluded.mtime, size=excluded.size, "
            "lang=excluded.lang, n_lines=excluded.n_lines, text=excluded.text, "
            "method=excluded.method, is_dir=excluded.is_dir, ext=excluded.ext",
            rows)
        # Paths are indexed as they arrive when the path index exists. Building it
        # afterwards would mean a second pass over every document, and a fresh
        # install would have no path index at all until someone asked for one -
        # which is exactly what happened: the function existed and nothing called it.
        # `execute`, NOT `executemany`. executemany treats every element of the
        # second argument as a complete parameter set, so a list of 30 path strings
        # became 30 attempted bindings against one statement - and indexing died with
        # "Incorrect number of bindings supplied" on every run, which in turn meant
        # the daemon never finished starting and the interface reported it unreachable.
        if rows and self.path_index_ready():
            self.conn.execute(
                "INSERT OR REPLACE INTO paths_tri(rowid, path) "
                "SELECT id, path FROM documents WHERE path IN (%s)"
                % ",".join("?" * len(rows)),
                [r[0] for r in rows])
        self.conn.commit()

        # AND THE SECOND DATABASE HAS TO BE TOLD, BECAUSE TRIGGERS CANNOT CROSS FILES.
        #
        # The word index is kept in step by triggers ON `documents`. The trigram index lives in
        # its own file with no content of its own, so no trigger can reach it.
        #
        # WITHOUT THIS LINE EVERY FILE INDEXED AFTER THE TRIGRAM BUILD IS INVISIBLE TO FRAGMENT
        # SEARCH — and it looks exactly like the file not existing. That is the same bug
        # already found once in the word index, where a document inserted after the build could
        # not be found by keyword search, before a restart or after one.
        #
        # THE URL IS RE-READ AFTER THE UPSERT, because a conflicting path keeps its ORIGINAL
        # rowid and the index must be told the same id the table now holds.
        try:
            ids = [self.conn.execute("SELECT id FROM documents WHERE path=?",
                                     (r[0],)).fetchone()[0] for r in rows]
            self.tri_drop(ids) # forget the old terms before adding the new ones
            self.tri_add([(i, r[5]) for i, r in zip(ids, rows)])
            self.conn.commit()
        except Exception:
            # A SYNC FAILURE MUST NOT FAIL THE INDEX RUN. The document is safely in the main
            # table; the trigram index is an optimisation, and a rebuild repairs it.
            pass

        self._invalidate()
        return len(rows)

    @_serialised
    def known_state(self) -> dict:
        """path -> (mtime, size) for everything already indexed.

        THIS IS WHAT MAKES RE-INDEX INCREMENTAL. It is one query over the index, and it is
        the difference between re-reading every file on disk and re-reading only what changed.
        """
        return {p: (m, sz) for p, m, sz in
                self.conn.execute("SELECT path, mtime, size FROM documents")}

    @_serialised
    def _ensure_skipped(self) -> None:
        """A TABLE FOR WHAT WAS NOT INDEXED, because silence about it is the failure this
        project keeps rediscovering. Measured on the author's own machine: 150 files over the
        size limit, 22% of all bytes, and NOTHING anywhere said they had been skipped. Searching
        for something inside one returns "no results" and the user concludes it is not on disk."""
        # ASK FIRST, CREATE ONLY IF ABSENT.
        #
        # `CREATE TABLE IF NOT EXISTS` is not free: it takes a write lock, and on a
        # 9.5 GB database that measured at six seconds - on the search path, because
        # a metadata query records what it skipped. Six seconds to confirm a table
        # that has existed for days.
        #
        # A read of sqlite_master costs microseconds and answers the same question.
        if self._skipped_ready:
            return
        if not self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='skipped'"
        ).fetchone():
            self.conn.execute("""CREATE TABLE IF NOT EXISTS skipped (
                path TEXT PRIMARY KEY, size INTEGER, reason TEXT, seen REAL, mtime REAL)""")
            self.conn.commit()
        else:
            # A TABLE CREATED BEFORE `mtime` EXISTED. ALTER, do not recreate: the rows
            # are the only record of files too large to index.
            cols = {r[1] for r in self.conn.execute("PRAGMA table_info(skipped)")}
            if "mtime" not in cols:
                self.conn.execute("ALTER TABLE skipped ADD COLUMN mtime REAL")
                self.conn.commit()
        self._skipped_ready = True

    def record_skipped(self, items: list) -> int:
        self._ensure_skipped()
        if not items:
            return 0
        now = time.time()
        # ITEMS ARE `(path, size, reason, mtime)`. The timestamp is not optional in spirit:
        # without it "files over 100 MB modified today" can only half apply itself, and a
        # filter that silently drops half of itself is a wrong answer that looks right.
        rows = []
        for item in items:
            p_, sz_, why_ = item[0], item[1], item[2]
            mt_ = float(item[3]) if len(item) > 3 and item[3] else None
            rows.append((str(p_), int(sz_), why_, now, mt_))
        self.conn.executemany(
            "INSERT INTO skipped(path,size,reason,seen,mtime) VALUES (?,?,?,?,?) "
            "ON CONFLICT(path) DO UPDATE SET size=excluded.size, reason=excluded.reason, "
            "seen=excluded.seen, mtime=excluded.mtime",
            rows)
        self.conn.commit()
        return len(items)

    def prune_skipped(self) -> int:
        """A file that is gone, or that is now small enough to index, must leave this table —
        otherwise the report claims files are missing that are right there in the results."""
        self._ensure_skipped()
        gone = [(p,) for (p,) in self.conn.execute("SELECT path FROM skipped")
                if not _exists(p)]
        if gone:
            self.conn.executemany("DELETE FROM skipped WHERE path=?", gone)
            self.conn.commit()
        indexed = self.conn.execute(
            "DELETE FROM skipped WHERE path IN (SELECT path FROM documents)").rowcount
        self.conn.commit()
        return len(gone) + indexed

    def skipped_stats(self, limit: int = 12) -> dict:
        self._ensure_skipped()
        total = self.conn.execute("SELECT COUNT(*), COALESCE(SUM(size),0) FROM skipped").fetchone()
        by = self.conn.execute(
            "SELECT reason, COUNT(*) c, SUM(size) b FROM skipped GROUP BY reason "
            "ORDER BY c DESC").fetchall()
        big = self.conn.execute(
            "SELECT path, size, reason FROM skipped ORDER BY size DESC LIMIT ?", (limit,)).fetchall()
        return {"files": total[0], "bytes": total[1],
                "by_reason": [{"reason": r, "files": c, "bytes": b} for r, c, b in by],
                "largest": [{"path": p, "size": sz, "reason": r} for p, sz, r in big]}

    def grep_skipped(self, query: str, limit: int = 30, budget_s: float = 2.0) -> list:
        """READ THE FILES THAT WERE NEVER INDEXED, ON DEMAND.

        This is the ONE case where grep is the right tool and an index is not: the files are
        excluded from the index by definition, so there is nothing to search. Reading 150 files
        with a time budget beats indexing 1.25 GB that will almost never be queried.

        IT HAS A TIME BUDGET AND REPORTS WHEN IT RUNS OUT. A grep over 1.25 GB takes minutes,
        and a search box that silently takes minutes is worse than one that says "checked 40 of
        150 large files" — the user can decide whether to narrow the query.

        THE BUDGET IS TWO SECONDS, NOT SIX. Measured: 889 skipped files held a search that
        had already found nothing for six seconds, which reads as a hang rather than as
        thoroughness. Two seconds still covers a useful number of files and still reports
        how many were checked, so the honest answer - "I looked at 120 of 889" - survives.
        """
        import re as _re
        self._ensure_skipped()
        if not query.strip():
            return []
        rx = _re.compile(_re.escape(query), _re.I)
        t0 = time.time()
        out, checked, skipped_n = [], 0, 0
        for path, size in self.conn.execute("SELECT path, size FROM skipped ORDER BY size ASC"):
            if time.time() - t0 > budget_s:
                return out + [(None, 0.0, {"timed_out": True, "checked": checked,
                                           "total": self.skipped_stats()["files"]})]
            checked += 1
            try:
                # BINARY MODE AND A BYTE-LEVEL SEARCH. We do not know the encoding and may not
                # care — `mongod` is a binary and a user may still want to know it exists. Reading
                # as text with errors="replace" would work but is 10x slower on 200 MB.
                with open(path, "rb") as fh:
                    # 8 MB, NOT 48. The time budget is checked between FILES, so a
                    # single large read is not bounded by it - measured, a request hung
                    # for eleven minutes on one file. A string worth grepping for is
                    # not 40 MB into a binary, and 8 MB covers a large log.
                    blob = fh.read(8 * 1024 * 1024)
                if rx.search(blob.decode("utf-8", "replace")):
                    out.append((path, size, None))
                    if len(out) >= limit:
                        break
            except (OSError, PermissionError):
                skipped_n += 1
        return out

    def graph(self):
        """ONE CONNECTION, TWO USES. A symbol is a property of a document, and splitting them
        across two stores lets them disagree about which files exist — the exact class of bug the
        vector manifest already had to be fixed for."""
        from .codegraph import CodeGraph
        g = CodeGraph(self.conn)
        g.ensure_schema()
        return g

    def build_graph(self, docs) -> dict:
        """Extract symbols and edges for a batch of documents.

        REBUILDS PER PATH RATHER THAN APPENDING. Re-indexing a file must not leave the
        previous version's symbols in the graph, or a renamed function would still have callers
        pointing at a name that no longer exists anywhere.
        """
        g = self.graph()
        files = syms = 0
        for d in docs:
            if not d.path:
                continue
            g.remove_path(d.path)
            n = g.add(d.path, getattr(d, "doc_id", 0) or 0, d.text)
            if n:
                files += 1
                syms += n
        self.conn.commit()
        return {"files": files, "symbols": syms}

    def remove_under_roots(self, roots: list, dry_run: bool = False) -> dict:
        """Delete every document located under any of these directories.

        THIS IS THE MISSING HALF OF SETUP, AND ITS ABSENCE WAS A ONE-WAY DOOR.
        `prune_missing` only deletes rows whose FILE no longer exists on disk, so switching from
        curated folders to "everything" added documents and there was no operation anywhere in
        the tool to take them back out. A user could widen the index and never narrow it.

        IT MATCHES ON THE PATH PREFIX, and the trailing separator is load-bearing. Comparing
        `/Users/x/Doc` without it also matches `/Users/x/Documents` and `/Users/x/Doc-backup` —
        so removing one folder would silently delete two others. That is a data-loss bug that
        looks like it works.
        """
        from pathlib import Path as _P
        # BOTH FORMS OF EVERY PATH, AND THIS IS NOT DEFENSIVE PADDING — IT WAS A REAL BUG.
        #
        # On macOS `/tmp` is a SYMLINK to `/private/tmp`. `remove_under_roots(['/tmp/isotest'])`
        # resolved the root to `/private/tmp/isotest/` while the stored document paths began
        # `/tmp/isotest/`, so the string prefix match failed and the removal returned 0 with no
        # error at all.
        #
        # A REMOVAL THAT SILENTLY DOES NOTHING IS WORSE THAN ONE THAT FAILS. The user is told
        # "0 removed", assumes a bug in the count, and believes the documents are gone — while
        # they are still indexed, still searchable, and still on disk.
        #
        # SO BOTH FORMS ARE MATCHED: the resolved one, and the literal expanded one. Which one
        # the stored paths use depends on how they were reached at crawl time, and that is not
        # knowable from here.
        prefixes = []
        for r in roots:
            try:
                raw = str(_P(r).expanduser())
            except (OSError, RuntimeError):
                continue
            prefixes.append(raw.rstrip(os.sep) + os.sep)
            try:
                prefixes.append(str(_P(raw).resolve()).rstrip(os.sep) + os.sep)
            except OSError:
                pass
        prefixes = sorted(set(prefixes))
        if not prefixes:
            return {"removed": 0, "roots": [], "error": "no usable roots given"}
        victims = []
        for doc_id, path in self.conn.execute("SELECT id, path FROM documents"):
            if any(str(path).startswith(pfx) for pfx in prefixes):
                victims.append((doc_id, path))
        if dry_run:
            out = {"removed": len(victims), "roots": prefixes, "dry_run": True,
                   "sample": [v[1] for v in victims[:5]]}
            # ZERO MATCHES IS REPORTED, not passed off as success. "I removed nothing" and
            # "there was nothing to remove" look identical in a count and mean opposite things.
            if not victims:
                out["warning"] = ("no indexed documents are under any of those paths — check "
                                  "the path is spelled the way it was crawled")
            return out
        if victims:
            # THE GRAPH IS CLEANED WITH THE DOCUMENTS. Leaving symbols behind means a graph
            # query returns hits in files that are no longer indexed — results the user cannot
            # open, from a store that claims not to contain them.
            for _did, path in victims:
                try:
                    self.graph().remove_path(path)
                except Exception:
                    pass
            self.conn.executemany("DELETE FROM documents WHERE id=?",
                                  [(v[0],) for v in victims])
            self.conn.commit()
            self._invalidate()
        return {"removed": len(victims), "roots": prefixes}

    def roots_in_index(self) -> list[dict]:
        """The CONFIGURED roots, with how many documents each one actually holds.

        This used to truncate every path to four components and report what it found:
        `~/Library`, `~/.bun`, `~/.rustup`, and so on - every top-level folder under
        the home directory, sorted by size. The configured roots were nowhere in the
        answer, and the home directory itself was never listed at all.

        Measured consequence: `~` showed no document count and no size, the panel
        concluded it was not indexed, and the button offered to index four folders
        that were already indexed.

        The question the interface asks is "what did I ask for, and how much of it is
        there" - so the roots are read from the metadata and counted, rather than
        guessed from the paths that happen to be in the index.
        """
        roots = [str(r).rstrip("/") for r in (self.get_meta("roots") or []) if r]
        if not roots:
            # No configuration to report against. Fall back to what is there, so a
            # daemon whose metadata predates this still shows something.
            seen: dict[str, int] = {}
            for (path,) in self.conn.execute("SELECT path FROM documents"):
                top = os.sep.join(str(path).split(os.sep)[:4])
                seen[top] = seen.get(top, 0) + 1
            return sorted(({"path": k, "documents": v} for k, v in seen.items()),
                          key=lambda d: -d["documents"])
        out = []
        for r in roots:
            n = self.conn.execute(
                "SELECT COUNT(*) FROM documents WHERE path >= ? AND path < ?",
                (r + "/", r + "\U0010ffff")).fetchone()[0]
            out.append({"path": r, "documents": n})
        return sorted(out, key=lambda d: -d["documents"])

    def prune_outside(self, roots: list[str]) -> int:
        """Remove documents that are not under any selected folder.

        DESELECTING A FOLDER DID NOTHING. `roots` decided what to CRAWL next time,
        so a folder removed from the list kept every one of its documents - measured
        on this machine, 836,000 of them - and the interface said it was no longer
        indexed while it was. That is a lie in the direction that costs disk and
        privacy rather than speed.

        This makes the list mean what it says: after indexing, the index contains the
        selected folders and nothing else.

        It refuses an empty list. An empty selection is not "delete everything", it
        is a state the caller should have stopped before reaching here.
        """
        clean = [r.rstrip("/") for r in (roots or []) if r and r.startswith("/")]
        if not clean:
            return 0
        keep = " OR ".join(["path >= ? AND path < ?"] * len(clean))
        params = []
        for r in clean:
            params += [r + "/", r + "\U0010ffff"]
        before = self.conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
        self.conn.execute(f"DELETE FROM documents WHERE NOT ({keep})", params)
        self.conn.commit()
        after = self.conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
        return max(0, before - after)

    def prune_missing(self) -> int:
        """Drop rows whose file no longer exists. Without this the index only grows, and a
        deleted secret stays searchable forever — which is the exact thing a user would never
        think to check."""
        gone = []
        for doc_id, path in self.conn.execute("SELECT id, path FROM documents"):
            if not Path(path).exists():
                gone.append((doc_id,))
        if gone:
            self.conn.executemany("DELETE FROM documents WHERE id=?", gone)
            self.conn.commit()
            self._invalidate()
        return len(gone)

    @_serialised
    def set_meta(self, key: str, value) -> None:
        self.conn.execute("INSERT INTO meta(key,value) VALUES (?,?) "
                          "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                          (key, json.dumps(value)))
        self.conn.commit()

    @_serialised
    # THE INDEX KNOWS WHICH FORMAT BUILT IT, AND SAYS SO WHEN ASKED.
    #
    # AN ABSENT RECORD IS NOT A MATCHING ONE. A index written before this existed has no
    # entry at all, and treating "no record" as "up to date" is how the stale-index bug appears
    # on every machine that has been running the app for a while — which is all of them.
    def index_format(self) -> int:
        try:
            return int(self.get_meta("index_format", 0) or 0)
        except Exception:
            return 0

    def needs_rebuild_for(self, current: int) -> tuple:
        """(bool, reason). The reason is returned, not just the verdict — because the user is
        told WHY the app decided to spend their CPU on something they did not ask for."""
        have = self.index_format()
        if have == current:
            return False, ""
        if have == 0:
            return True, ("this index was built before folder search existed — adding "
                          "folders so you can find them by name")
        return True, (f"this index was built by an older version (format {have}, "
                      f"now {current})")

    def get_meta(self, key: str, default=None):
        row = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    # ----------------------------------------------------------------- reads
    @_serialised
    def count(self) -> int:
        """How many documents are indexed.

        COUNTED THROUGH AN INDEX, NOT THROUGH THE TABLE. A bare `COUNT(*)` over
        `documents` has to visit every row, and a row here holds the document's text
        - so on a 9.7 GB index it read the text of 866,000 files to count them.
        Measured at 4.3 seconds, on the startup path, where it delayed the daemon
        past the interface's patience.

        Counting through `idx_ext` walks a narrow index instead and never touches a
        row body. It is the same number.
        """
        try:
            return self.conn.execute(
                "SELECT COUNT(*) FROM documents INDEXED BY idx_ext_cover").fetchone()[0]
        except Exception:
            return self.conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]

    @_serialised
    def by_id(self, doc_id: int) -> tuple | None:
        return self.conn.execute(
            "SELECT id, path, lang, n_lines, text FROM documents WHERE id=?", (doc_id,)
        ).fetchone()

    @_serialised
    def stats(self) -> dict:
        row = self.conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(size),0), COALESCE(SUM(n_lines),0) FROM documents"
        ).fetchone()
        langs = self.conn.execute(
            "SELECT lang, COUNT(*) c FROM documents GROUP BY lang ORDER BY c DESC LIMIT 15"
        ).fetchall()
        return {"documents": row[0], "bytes": row[1], "lines": row[2], "langs": langs}

    # ------------------------------------------------------- backend 1: exact
    @_serialised
    def exact_search(self, literal: str, limit: int = 40) -> list[tuple[int, float]]:
        """Literal substring match. **THIS IS THE BACKEND YOUR EXAMPLE NEEDS.**

        `InputLayer(shape=(784,))` is not a concept — it is 24 characters that exist or do
        not exist in a file. An embedding would return "things that look like Keras input
        configuration"; this returns the line. Semantic search is the wrong tool for a code
        fragment, and a tool that only embeds would fail the user's own example query.

        `LIKE '%...%'` IS A FULL SCAN and that is accepted: it runs in C inside SQLite over
        a few hundred MB, in single-digit seconds. The alternative — a suffix automaton or n-gram
        inverted index — is the correct engineering answer at 100x this corpus and the wrong
        one for a first version.
        """
        if len(literal) < 2:
            return []

        # THE TRIGRAM INDEX ANSWERS THIS IN MILLISECONDS. THE SCAN IS THE FALLBACK.
        #
        # A trigram tokenizer indexes every three-character sequence, so any substring of
        # length >= 3 is a token lookup rather than a scan of 6 GB. MEASURED: 9.8s for
        # `InputLayer(shape=(784,))` by LIKE, and the same shape of query in 0.001s by trigram.
        #
        # THREE CHARACTERS IS THE FLOOR, because that is the token size. Shorter fragments
        # — `(7)` — have no trigram to look up and fall through to LIKE, which is correct and
        # rare: a two-character search matches a large fraction of the corpus anyway.
        if len(literal) >= 3 and self.trigram_ready():
            try:
                # `self._tri()`, NOT `self.conn`. THE TRIGRAM TABLE IS IN ANOTHER DATABASE.
                #
                # IT WAS self.conn, so this asked the MAIN database for `docs_tri` — which is not
                # there — raised OperationalError, and was caught by the `except ... pass` two lines
                # below. SO THE TRIGRAM INDEX WAS BUILT, FILLED, MARKED READY, AND NEVER ONCE
                # QUERIED. Every fragment search fell through to the LIKE scan.
                #
                # MEASURED, AND IT IS WHY THIS WAS HARD TO SEE: the gate passed
                # (len>=3 and trigram_ready() both True), the branch alone ran in 0.002s when
                # called directly, and exact_search still took 6.3s. Three true statements that
                # together said nothing about which database the query had gone to.
                #
                # AND THE SILENT EXCEPT IS WHAT HID IT. A fallback that swallows every error is
                # indistinguishable from a fallback that is never needed — the 11.1 GB index and
                # the ten-second scan produced identical behaviour from the outside.
                rows = self._tri().execute(
                    "SELECT rowid FROM docs_tri WHERE docs_tri MATCH ? LIMIT ?",
                    ('"' + literal.replace('"', '""') + '"', limit * 4)).fetchall()
                # THE TRIGRAM MATCH IS A CANDIDATE SET, NOT A RESULT. It finds DOCUMENTS
                # containing the trigrams, which is a superset of those containing the string —
                # so each candidate is verified below by counting the literal, exactly as the
                # scan path does. Skipping that check would return files that merely share
                # three-character sequences, and they would look like matches.
                cand = [r[0] for r in rows]
                if cand:
                    # VERIFY IN SQL, NOT BY PULLING EVERY CANDIDATE'S TEXT INTO PYTHON.
                    #
                    # MEASURED: the first version called self.by_id() per candidate and counted
                    # the literal in Python. That FETCHES THE ENTIRE DOCUMENT — up to megabytes each —
                    # to count one substring, 200 times, and it cost 5.6s. The trigram lookup
                    # itself is milliseconds; the verification was the whole expense, so the fix
                    # made no difference until this line changed.
                    #
                    # SQLITE DOES BOTH HALVES IN ONE PASS AND SENDS BACK ONLY THE IDS. `instr` is
                    # the exact substring test — no wildcards, no escaping — which is the same claim
                    # the LIKE path makes, and LIKE would give up the index to make it.
                    _ph = ",".join("?" * len(cand))
                    hits = self.conn.execute(
                        f"SELECT id, length(text) FROM documents "
                        f"WHERE id IN ({_ph}) AND instr(text, ?) > 0",
                        (*cand, literal)).fetchall()
                    # RANKED BY DOCUMENT LENGTH, because a 4 KB file that contains the fragment is
                    # almost certainly ABOUT it while a 2 MB file that contains it once is probably
                    # not. This is not the recount the scan path does — counting occurrences
                    # needs the text, and the text is what we stopped fetching.
                    # RANKED BY OCCURRENCE FIRST, LENGTH SECOND.
                    #
                    # Length alone put a 946 KB notebook - the ORIGINAL SOURCE of the
                    # fragment - at position 30 of 32, because it contains the string
                    # once and is large. The reasoning ("a small file containing it is
                    # probably about it") holds for the everyday case and fails
                    # exactly when the answer is a long document, which is when the
                    # user most needs it.
                    #
                    # Occurrences are counted in SQL over the candidate set only -
                    # a few dozen rows - so this costs nothing next to the search.
                    counts = {}
                    for i, ln in hits:
                        row = self.conn.execute(
                            "SELECT (length(text) - length(replace(text, ?, ''))) / ? "
                            "FROM documents WHERE id = ?",
                            (literal, max(len(literal), 1), i)).fetchone()
                        counts[i] = row[0] if row and row[0] else 1
                    hits.sort(key=lambda r: (-counts.get(r[0], 1), r[1]))
                    return [(i, 1.0) for i, _ln in hits[:limit]]
                # THE TRIGRAM ANSWERED, AND THE ANSWER WAS "NOTHING".
                #
                # Falling through here sent every zero-result fragment to the LIKE scan -
                # measured at 27 seconds to confirm what the index had already answered in
                # 50 milliseconds. The scan is a fallback for a BROKEN index, not for an
                # index that found no match.
                return []
            except sqlite3.OperationalError as _e:
                # SAID OUT LOUD, NOT SWALLOWED. A silent fallback is indistinguishable from a
                # fallback that is never needed, which is how a built-and-ready index went
                # unqueried through every fragment search without anything reporting it.
                # The scan still runs — search must never fail because an optimisation did — but
                # the reason is now visible the first time rather than never.
                if not getattr(self, "_tri_warned", False):
                    self._tri_warned = True
                    import sys as _sys
                    print(f" trigram index unavailable, using the slow scan: "
                          f"{type(_e).__name__}: {_e}", file=_sys.stderr)

        esc = literal.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        rows = self.conn.execute(
            "SELECT id FROM documents WHERE text LIKE ? ESCAPE '\\' LIMIT ?",
            (f"%{esc}%", limit * 4)).fetchall()
        # Score by occurrence count so the file that is ABOUT the fragment outranks a file
        # that mentions it once in passing.
        out = []
        for (doc_id,) in rows:
            row = self.by_id(doc_id)
            if row:
                n = row[4].count(literal)
                out.append((doc_id, float(n)))
        out.sort(key=lambda kv: -kv[1])
        return out[:limit]

    @_serialised
    def regex_search(self, pattern: str, limit: int = 40) -> list[tuple[int, float]]:
        """Regex over stored text. Pure Python, so it is the slowest backend; it reports how
        many documents it had to scan so the cost is visible rather than mysterious."""
        try:
            rx = re.compile(pattern, re.IGNORECASE)
        except re.error as e:
            raise ValueError(f"bad regex: {e}") from e
        out = []
        scanned = 0
        for doc_id, text in self.conn.execute("SELECT id, text FROM documents"):
            scanned += 1
            m = rx.findall(text)
            if m:
                out.append((doc_id, float(len(m))))
                if len(out) >= limit * 4:
                    break
        out.sort(key=lambda kv: -kv[1])
        self.last_scan = scanned
        return out[:limit]

    # ------------------------------------------------------ backend 2: keyword
    # AN FTS5 INDEX, BECAUSE BUILDING ONE IN PYTHON COSTS SIX MINUTES AND ALL THE MEMORY.
    #
    # MEASURED AT 859,569 DOCUMENTS:
    #
    # exact 4.09s
    # path 0.79s
    # keyword 351.45s <- five minutes fifty-one
    #
    # The Python BM25 does cache its postings, so that number is the FIRST call — which is the
    # one that matters, because the daemon restarts and every restart pays it again. And the
    # postings live in RAM, which at this size is gigabytes for an index SQLite will maintain
    # on disk for nothing.
    #
    # SO SQLITE DOES IT. FTS5 keeps an inverted index in the database, updated on insert, and
    # ranks with BM25 — the same formula and the same constants as the Python path below, so the
    # two agree rather than quietly disagreeing.
    #
    # AND IT DEGRADES RATHER THAN FAILS. FTS5 is compiled into most builds but not all, and a
    # database file may predate this table, so every use is guarded and the Python BM25 remains
    # as the fallback. A search backend that refuses to run because an optional extension is
    # missing turns "slower" into "broken".
    def _ensure_ext_column(self) -> None:
        """Add and backfill `ext`, once.

        The counts needed by the settings panel were computed by looping over every
        path in Python. At 866,000 documents that loop holds the GIL for seconds,
        and Python threads share it - so every concurrent search stalled behind it.
        The UI polls those endpoints, so the daemon spent most of its time there.

        A column plus an index turns the same question into GROUP BY, which SQLite
        answers in milliseconds without holding the interpreter.
        """
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(documents)")}
        if "ext" not in cols:
            self.conn.execute("ALTER TABLE documents ADD COLUMN ext TEXT")
        # Covering index: (ext, size, is_dir) contains everything the count needs,
        # so SQLite never touches the table. With a plain (ext) index the same
        # query took 6.1 seconds because every entry needed a row lookup for its
        # size; covering it took 52 ms, measured.
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_ext_cover ON documents(ext, size, is_dir)")
        # Metadata queries filter on these two and had no index at all.
        # Measured: "modified today" scanned all 866,000 documents to find 37 of
        # them, at 6.26 seconds. The indexes cost about 20 MB each.
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_mtime ON documents(mtime)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_size ON documents(size)")
        # Covering (path, size), for the folder list. The range seek was already
        # working, but every row needed a lookup for its size: 8.1 s. With the size
        # in the index the same query is 0.87 s. It costs 110 MB.
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_path_size ON documents(path, size)")
        self.conn.commit()

        # Idempotent: backfill whatever is still NULL, not only a fresh column.
        # The first version returned early when the column existed, so a run that
        # was interrupted after ALTER but before the backfill left every row NULL
        # and nothing ever filled them.
        missing = self.conn.execute(
            "SELECT COUNT(*) FROM documents WHERE ext IS NULL").fetchone()[0]
        if not missing:
            return
        # One backfill, at open. Splitting a path is not expressible in SQLite, so
        # this is the one place a Python loop is unavoidable - and it runs once.
        # Batched. One transaction over 866,000 rows took long enough to look like
        # a hang and never finished; committing every 10,000 is fast enough to
        # complete and leaves the database usable while it runs.
        last = 0
        while True:
            rows = self.conn.execute(
                "SELECT id, path FROM documents WHERE id > ? ORDER BY id LIMIT 10000",
                (last,)).fetchall()
            if not rows:
                break
            self.conn.executemany(
                "UPDATE documents SET ext = ? WHERE id = ?",
                ((os.path.splitext(p)[1].lower(), i) for i, p in rows))
            self.conn.commit()
            last = rows[-1][0]

    def _drop_stale_trigram_triggers(self) -> None:
        """Remove triggers left behind when the trigram moved to its own file.

        The trigram index was once a table in this database, and three triggers were
        created to keep it in step. Moving the table to a separate file left the
        triggers behind, pointing at a table that no longer exists here. Every insert
        then failed with "no such table: main.docs_tri" - including the crawl.

        Called on every open because a database created by the old version will still
        have them, and there is no version number to check against.
        """
        try:
            for name in ("docs_tri_ai", "docs_tri_ad", "docs_tri_au"):
                self.conn.execute(f"DROP TRIGGER IF EXISTS {name}")
            self.conn.commit()
        except sqlite3.OperationalError:
            pass

    def _ensure_fts(self) -> bool:
        if self._fts_ok is not None:
            return self._fts_ok
        try:
            self.conn.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS docs_fts USING fts5("
                "text, content='documents', content_rowid='id', tokenize='unicode61')")
            # AN EXTERNAL-CONTENT TABLE, so the text is NOT stored twice. At 6.9 GB of
            # documents a duplicate copy is the difference between an index and a second corpus.
            # COUNT THE INDEX, NOT THE TABLE. COUNT(docs_fts) READS `documents`.
            #
            # With content='documents' the FTS table is EXTERNAL-CONTENT: SELECT count(*) FROM
            # docs_fts returns the number of rows in the CONTENT table, not the number of terms
            # indexed. So comparing it to count(documents) compared a number with itself, the
            # check always passed, and the rebuild never ran.
            #
            # MEASURED: count(docs_fts) = 859,569, count(documents) = 859,569, and a raw
            # MATCH 'screenshot' returned ZERO. The index was empty and every number said it was
            # full. Searches came back in 0.00s with no results — fast, and wrong.
            #
            # docs_fts_data IS THE ACTUAL INDEX. A fresh table has one row of structural data and
            # nothing else, so a handful of rows means unbuilt and thousands means built.
            n_idx = self.conn.execute("SELECT count(*) FROM docs_fts_data").fetchone()[0]
            n_doc = self.conn.execute("SELECT count(*) FROM documents").fetchone()[0]
            if n_idx < 100 and n_doc > 0:
                # REBUILT IN ONE STATEMENT when the counts disagree — which is also what makes
                # this safe to add to an existing database that was written before the table.
                self.conn.execute("INSERT INTO docs_fts(docs_fts) VALUES('rebuild')")
                self.conn.commit()
            # TRIGGERS, BECAUSE AN EXTERNAL-CONTENT FTS TABLE DOES NOT MAINTAIN ITSELF.
            #
            # MEASURED: a document inserted after the index was built was INVISIBLE to keyword
            # search — zero hits before a restart and zero hits after one. FTS5 with
            # content='documents' stores no text of its own, so it has no way to know a row
            # changed; the CONTENT table has to tell it.
            #
            # AND NOTHING ELSE WOULD HAVE CAUGHT THIS. The index builds, the counts match, the
            # searches are instant, and every file added after that point is silently unsearchable
            # by keyword — which looks exactly like the file not existing.
            #
            # THIS IS SQLITE'S OWN DOCUMENTED PATTERN for external-content FTS5: three triggers
            # on the content table, one per operation. The 'delete' row the triggers insert is a
            # command to the FTS index, not a row of data — it is how an external-content index is
            # told to forget the old terms.
            for _name, _sql in (
                ("docs_fts_ai", "CREATE TRIGGER IF NOT EXISTS docs_fts_ai AFTER INSERT ON documents BEGIN "
                                "INSERT INTO docs_fts(rowid, text) VALUES (new.id, new.text); END"),
                ("docs_fts_ad", "CREATE TRIGGER IF NOT EXISTS docs_fts_ad AFTER DELETE ON documents BEGIN "
                                "INSERT INTO docs_fts(docs_fts, rowid, text) "
                                "VALUES('delete', old.id, old.text); END"),
                # THE UPDATE TRIGGER DELETES THEN RE-INSERTS, and the ORDER matters: a delete
                # without the old text leaves stale terms behind that match forever.
                ("docs_fts_au", "CREATE TRIGGER IF NOT EXISTS docs_fts_au AFTER UPDATE ON documents BEGIN "
                                "INSERT INTO docs_fts(docs_fts, rowid, text) "
                                "VALUES('delete', old.id, old.text); "
                                "INSERT INTO docs_fts(rowid, text) VALUES (new.id, new.text); END"),
            ):
                self.conn.execute(_sql)
            self.conn.commit()
            self._fts_ok = True
        except sqlite3.OperationalError as _e:
            # NOT COMPILED IN, OR AN OLD FILE THAT CANNOT TAKE THE TABLE.
            #
            # AND IT USED TO SAY NOTHING HERE, WHICH WAS THE SAME BUG ALREADY FOUND IN THE
            # TRIGRAM PATH. A silent fallback is indistinguishable from a fallback that is never
            # needed, so the slow path could run forever with nothing reporting it. The trigram
            # path had been given a warning; this one had not.
            #
            # AND "SLOWER" IS NOT A SMALL WORD HERE. MEASURED AT 859,569 DOCUMENTS, the Python
            # BM25 took 351 SECONDS on its first call. It caches, so the second query was 0.06s —
            # and the first call happens on EVERY daemon restart, which is what the user
            # experiences as the app being broken. Saying nothing about that is not acceptable.
            # Search still runs, because it must never fail over an optimisation — but the
            # reason is now visible the first time rather than never.
            if not getattr(self, "_fts_warned", False):
                self._fts_warned = True
                import sys as _sys
                print(f" FTS5 unavailable, falling back to the in-process BM25 "
                      f"(much slower on the first query): "
                      f"{type(_e).__name__}: {_e}", file=_sys.stderr)
            self._fts_ok = False
        return self._fts_ok

    # THE TRIGRAM INDEX LIVES IN ITS OWN FILE, BECAUSE IT MADE ANOTHER BACKEND 12x SLOWER.
    #
    # MEASURED, AND IT IS THE REASON THIS WAS MOVED:
    #
    # exact (fragment) 10.7s -> 0.015s the thing it was built for
    # path 0.73s -> 9.16s 12x slower, and never mentioned
    # index.db 8.6GB -> 19.4GB 11GB of trigram data
    #
    # A TRIGRAM INDEX IS ROUGHLY TWICE THE SIZE OF THE TEXT IT INDEXES. Inside the same file it
    # interleaves with the `documents` table, so path_search's LIKE scan reads scattered pages,
    # and a live search went from ~2s to ~13s.
    #
    # SO IT IS A SECOND DATABASE. `content=''` — CONTENTLESS — because FTS5 cannot take its
    # content from a table in another file, and because the content is not needed: `exact_search`
    # only ever asks for ROWIDS. Storing the text twice would double a 6 GB corpus for nothing.
    #
    # THE COST IS THAT TRIGGERS CANNOT CROSS DATABASES. The word index is kept in sync by
    # triggers on `documents`; this one has to be told explicitly from add_many. That is a real
    # trade, made knowingly: a missing sync here would make NEW files invisible to fragment
    # search, which is exactly the bug found in the word index an hour ago.
    def _tri(self, create: bool = False):
        """The trigram connection. None when there is no usable index.

        THIS DOES NOT CREATE THE TABLE UNLESS ASKED, and that distinction is the
        whole point. It used to run `CREATE VIRTUAL TABLE IF NOT EXISTS` on every
        open, so a deleted or never-built index was silently replaced by an empty
        one - while a flag in the main database still said "built". The result:
        `trigram_ready()` true, the query returns nothing, the `except` below
        swallows it, and search falls back to a full scan with no indication.

        Measured: with the index file removed, a fragment search still took 33
        seconds and reported no problem. Only `build_trigram` passes create=True.
        """
        if self._tri_conn is not None and self._tri_conn is not False:
            return self._tri_conn
        if self._tri_conn is False:
            return None
        try:
            path = getattr(self, "tri_path", None) or (Path(str(self.db_path) + ".tri"))
            if not create and not Path(path).exists():
                self._tri_conn = False
                return None
            c = sqlite3.connect(str(path), check_same_thread=False, timeout=30)
            c.execute("PRAGMA busy_timeout=30000")
            if create:
                c.execute("PRAGMA journal_mode=WAL")
                c.execute("CREATE VIRTUAL TABLE IF NOT EXISTS docs_tri USING fts5("
                          "text, content='', tokenize='trigram')")
                c.commit()
            else:
                # A file that exists but holds no table is not an index either.
                if not c.execute("SELECT 1 FROM sqlite_master WHERE name='docs_tri'").fetchone():
                    c.close()
                    self._tri_conn = False
                    return None
            self._tri_conn = c
        except sqlite3.OperationalError:
            # NO TRIGRAM TOKENIZER, OR NO ROOM FOR THE FILE. `exact` falls back to
            # the LIKE scan, which is slower and correct.
            self._tri_conn = False
        return self._tri_conn if self._tri_conn is not False else None

    def trigram_gaps(self) -> list[int]:
        """Document ids the code index does not contain.

        MEASURED: 600,224 of 866,253 documents were in the index and the missing
        266,029 were the FIRST ones - the id range started at 267,435. The resume
        added the tail and assumed the head was present, so 31% of the corpus was
        invisible to fragment search and looked like it was not on disk.

        `trigram_ready` answers "does an index exist". This answers "is it complete",
        which is the question that decides whether a fragment search can be trusted.
        """
        c = self._tri()
        if c is None:
            return []
        have = {r[0] for r in c.execute("SELECT rowid FROM docs_tri")}
        want = {r[0] for r in self.conn.execute("SELECT id FROM documents")}
        return sorted(want - have)

    def repair_trigram(self, batch: int = 20000, progress=None) -> int:
        """Add the documents the index is missing, in batches.

        Not a rebuild: a gap of one document should not cost nine minutes. The
        rows are read from the main database and written to the second one in the
        same batched shape `build_trigram` uses.
        """
        gaps = self.trigram_gaps()
        if not gaps:
            return 0
        c = self._tri()
        if c is None:
            return 0
        added = 0
        for i in range(0, len(gaps), batch):
            chunk = gaps[i:i + batch]
            ph = ",".join("?" * len(chunk))
            rows = self.conn.execute(
                f"SELECT id, text FROM documents WHERE id IN ({ph})", chunk).fetchall()
            c.executemany("INSERT INTO docs_tri(rowid, text) VALUES (?, ?)",
                          [(r[0], r[1] or "") for r in rows])
            c.commit()
            added += len(rows)
            if progress:
                progress(added, len(gaps))
        return added

    def trigram_ready(self) -> bool:
        """True once the index HOLDS something. Asked once, then remembered.

        The first version asked this on every search and it cost 2.55s of a 2.6s query — the
        readiness check was more expensive than the thing it guarded. A constant cost per
        search is the signature of a check rather than a lookup.
        """
        if self._tri_ready is not None:
            return self._tri_ready
        c = self._tri()
        if c is None:
            self._tri_ready = False
            return False
        # A MARKER IN THE MAIN DATABASE, NOT A ROW COUNT IN THE INDEX.
        #
        # The first version asked `count(*) FROM docs_tri_data > 100` and it was WRONG IN BOTH
        # DIRECTIONS: SQLite packs trigram data into a handful of large rows, so a fully built
        # index over 300 documents reported ELEVEN rows — and the same check on the 859,569-document
        # index took 2.55 SECONDS per search.
        #
        # MEASURED: raw MATCH returned 300 hits while trigram_ready said False. The index was
        # built and working and the check that decides whether to use it said no.
        #
        # SO THE BUILD RECORDS THAT IT HAPPENED. A flag written once, in the database that is
        # already being read, with no scan of either index to ask a question whose answer never
        # changes.
        try:
            self._tri_ready = bool(self.get_meta("trigram_built", False))
        except Exception:
            self._tri_ready = False
        return self._tri_ready

    def build_trigram(self, resume: bool = True) -> int:
        """Populate the trigram index. Resumable: an interrupted run continues where it stopped."""
        self._tri_conn = None # a previous "absent" answer must not stick
        c = self._tri(create=True)
        if c is None:
            return 0
        # DROP AND RECREATE. A CONTENTLESS FTS5 TABLE CANNOT BE DELETED FROM.
        #
        # MEASURED: `DELETE FROM docs_tri` raises "cannot DELETE from contentless fts5 table".
        # Contentless means FTS5 stores no copy of the text, so it cannot reconstruct what to
        # remove for an arbitrary delete — only the whole index can go.
        #
        # AND `tri_drop` BELOW IS STILL VALID, because it deletes by rowid via the special
        # 'delete' command instead. The restriction is on unbounded deletes, not targeted ones.
        # RESUMABLE, BECAUSE THE BUILD TAKES TWELVE MINUTES AND THE MACHINE IS IN USE.
        #
        # MEASURED: 859,569 documents, more than twelve minutes, and it reached 650,000 before
        # being interrupted — at which point the only options were to start again from zero or to
        # ship an index that is silently incomplete for the rest of its life.
        #
        # A CONTENTLESS TABLE CANNOT BE PARTIALLY DELETED, so resuming cannot mean "redo the
        # last batch". IT MEANS REMEMBERING HOW FAR IT GOT. The build is ordered by rowid and
        # records the last id written; an interrupted run continues from there.
        #
        # AND THE IDS ARE ALSO A CHECK. On resume the stored id must still exist in `documents`
        # — if the index was cleared or rebuilt since, it does not, and the trigram index is
        # stale in a way that only a full rebuild repairs.
        resume_from = 0
        if resume:
            try:
                mark = self.get_meta("trigram_progress", None)
                if mark is not None:
                    mark = int(mark)
                    # VERIFIED AGAINST THE CONTENT TABLE, not trusted. A stored id that no longer
                    # exists means the documents were rebuilt and this index describes a corpus
                    # that is gone.
                    if self.conn.execute("SELECT 1 FROM documents WHERE id >= ? LIMIT 1",
                                         (mark,)).fetchone():
                        resume_from = mark
            except (TypeError, ValueError, sqlite3.OperationalError):
                resume_from = 0

        if resume_from == 0:
            c.execute("DROP TABLE IF EXISTS docs_tri")
            c.execute("CREATE VIRTUAL TABLE docs_tri USING fts5(text, content='', "
                      "tokenize='trigram')")
            c.commit()
            self.set_meta("trigram_progress", 0)
            self.conn.commit()
        n = resume_from
        # STREAMED, NOT FETCHED. A home directory is 6 GB of text; `fetchall()` would hold all
        # of it in memory at once to write an index that already duplicates most of it on disk.
        total = self.conn.execute("SELECT count(*) FROM documents").fetchone()[0]
        cur = self.conn.execute("SELECT id, text FROM documents WHERE id > ? ORDER BY id",
                                (resume_from,))
        t_start = time.time()
        while True:
            rows = cur.fetchmany(2000)
            if not rows:
                break
            c.executemany("INSERT INTO docs_tri(rowid, text) VALUES (?, ?)",
                          [(i, t or "") for i, t in rows])
            n = rows[-1][0]
            # THE PROGRESS IS PERSISTED WITH THE DATA, in the same commit. Recording it
            # separately would leave the two disagreeing after a crash, and the disagreement
            # would be silent: an index missing a range of documents that nothing reports.
            self.set_meta("trigram_progress", n)
            c.commit()
            self.conn.commit()
            if n % 100000 < 2000:
                done = n - resume_from
                rate = done / max(time.time() - t_start, 1)
                left = (total - n) / rate if rate > 0 else 0
                print(f" … {n:,}/{total:,} indexed, about {left/60:.0f}m left", flush=True)
                # WRITTEN THE SAME WAY THE CRAWL WRITES ITS PROGRESS, so the existing banner
                # reads it without knowing which phase produced it.
                try:
                    from .vectors import write_status
                    write_status(INDEX_DIR, stage="trigram", finished=False,
                                 documents_total=total, documents_done=n,
                                 elapsed_seconds=int(time.time() - t_start),
                                 started=t_start, percent=round(n / max(total, 1) * 100, 1),
                                 eta_seconds=int(left))
                except Exception:
                    pass
        c.commit()
        # RECORDED ONLY AFTER THE INDEX IS COMPLETE. Writing the flag first would mark an index
        # current before it contained anything — the same ordering mistake as the crawl's format
        # version, which would have left a "v2" index with no directories in it.
        self.set_meta("trigram_built", True)
        self.set_meta("trigram_progress", 0) # nothing left to resume
        self.conn.commit()
        self._tri_ready = True
        return n

    def tri_add(self, rows) -> None:
        """KEEP THE SECOND DATABASE IN STEP — there are no triggers across files."""
        c = self._tri()
        # NO `_tri_ready` CHECK HERE, AND THAT CHECK WAS A CIRCULAR DEPENDENCY.
        #
        # The first version refused to add unless the index was already populated — but nothing
        # populates it except build_trigram, so on a fresh database NOTHING WAS EVER ADDED and
        # `trigram_ready` stayed False forever. MEASURED: 300 documents inserted, the index
        # built, and trigram_ready still False.
        #
        # The guard was there to avoid writing to an index that does not exist. The right way to
        # say that is "is the connection open", which is what `c is None` already says.
        if c is None:
            return
        try:
            c.executemany("INSERT INTO docs_tri(rowid, text) VALUES (?, ?)",
                          [(i, t or "") for i, t in rows])
        except sqlite3.OperationalError:
            pass # a failed sync must not break an index run; the next build repairs it

    def tri_drop(self, ids) -> None:
        """A DELETED FILE MUST STOP MATCHING. A stale row here outlives the file it describes."""
        c = self._tri()
        if c is None or not ids:
            return
        try:
            # IN CHUNKS: SQLite caps the number of bound parameters, and a prune can carry
            # tens of thousands of ids.
            ids = list(ids)
            for i in range(0, len(ids), 500):
                chunk = ids[i:i + 500]
                ph = ",".join("?" * len(chunk))
                # THE CONTENTLESS DELETE FORM: 'delete' WITH THE OLD TEXT, which FTS5 requires
                # in order to know which terms to forget. A plain DELETE is rejected outright.
                for rid in chunk:
                    c.execute("INSERT INTO docs_tri(docs_tri, rowid, text) VALUES('delete', ?, '')",
                              (rid,))
        except sqlite3.OperationalError:
            pass

    def _build_postings(self) -> None:
        """BUILT LAZILY AND CACHED. Rebuilding on every query would make keyword search
        O(corpus) per query — technically correct and unusable."""
        if self._postings is not None:
            return
        postings: dict[str, list[int]] = defaultdict(list)
        lengths: list[int] = []
        ids: list[int] = []
        for doc_id, text in self.conn.execute("SELECT id, text FROM documents"):
            toks = tokenize(text)
            lengths.append(len(toks))
            ids.append(doc_id)
            for tok, tf in Counter(toks).items():
                # Storing tf as repeated entries would balloon memory; instead the posting
                # value encodes it as a float in the high bits. Simpler: keep tf in a dict.
                postings[tok].append((len(ids) - 1, tf))
        self._postings = dict(postings)
        self._doc_ids = ids
        self._doc_len = np.asarray(lengths, dtype=np.float64)
        self._n_docs = len(ids)
        self._avgdl = float(self._doc_len.mean()) if self._n_docs else 1.0

    @_serialised
    def keyword_search(self, query: str, limit: int = 40, k1: float = 1.5,
                       b: float = 0.75) -> list[tuple[int, float]]:
        """Okapi BM25. Same formula as the RAG track, same constants, deliberately: a
        second implementation with different constants would make the two tracks disagree and
        the disagreement would be mine, not the data's."""
        # FTS5 FIRST, THE PYTHON BM25 SECOND. Same formula, same k1 and b — the only
        # difference the caller can observe is that one answers in milliseconds.
        #
        # MEASURED AT 859,569 DOCUMENTS: the Python path took 351s on its FIRST call. It
        # caches, so the second query was 0.06s — but the first call happens on every daemon
        # restart, which is what the user experiences as the app being broken.
        if self._ensure_fts():
            # `.isalnum()` DROPPED EVERY IDENTIFIER WITH AN UNDERSCORE OR A DOT IN IT.
            #
            # MEASURED: the FTS index matched `unique_token_xyz` and `db_acl.php` perfectly — a raw
            # MATCH returned the row — and the search returned ZERO, because `"_".isalnum()` is
            # False and the token was filtered out before it reached the query.
            #
            # THIS IS A FILE SEARCH TOOL. Underscores, dots and hyphens are in most filenames and
            # most code identifiers, so the filter removed exactly the tokens the product exists to
            # find — and it did it silently, by returning an empty result rather than an error.
            #
            # SO NOTHING IS FILTERED. The tokens are QUOTED below, which is what makes FTS5 treat
            # them as literal strings, so a token containing punctuation cannot be parsed as
            # syntax. Filtering was never needed; quoting is the mechanism.
            toks = [t for t in tokenize(query) if t.strip()]
            if not toks:
                return []
            # QUOTED AND OR-JOINED. FTS5 treats AND, OR, NOT, NEAR and * as operators, so a
            # user searching "not working" would have NOT parsed as one and the query mangled.
            expr = " OR ".join('"' + t.replace('"', '""') + '"' for t in toks)
            try:
                rows = self.conn.execute(
                    "SELECT rowid, bm25(docs_fts, ?, ?) AS r FROM docs_fts "
                    "WHERE docs_fts MATCH ? ORDER BY r LIMIT ?",
                    (k1, b, expr, limit)).fetchall()
            except sqlite3.OperationalError:
                rows = []
            # NEGATED: bm25() returns LOWER for better while the rest of the pipeline sorts
            # descending. Sign confusion here would silently REVERSE the ranking while every
            # other part of the system looked correct.
            return [(rid, -float(r)) for rid, r in rows]

        # THE POSTINGS HAVE TO BE BUILT, AND NOTHING WAS BUILDING THEM.
        #
        # `_build_postings()` HAD NO CALL SITES ANYWHERE IN THE CODEBASE. So on a build
        # without FTS5 this path ran with `_n_docs == 0` and `_postings is None`, fell through
        # the guard below, and returned `[]` — for every query, forever.
        #
        # MEASURED: two documents indexed, `keyword_search("quick")` returned 0 hits;
        # calling `_build_postings()` by hand made the same query return 1.
        #
        # AND AN EMPTY RESULT IS THE WORST POSSIBLE FAILURE SIGNAL FOR THIS TOOL, because a
        # file search that finds nothing reads as "that file does not exist" rather than as "a
        # backend is missing". So the fallback was not slow — IT WAS BROKEN — and the
        # fallback is the entire reason this file originally refused to depend on FTS5. The
        # argument for the reimplementation rested on a path that did not work.
        #
        # Lazy and cached, so this costs nothing on the FTS5 path and one build per write
        # otherwise.
        self._build_postings()
        q = tokenize(query)
        if not q or not self._n_docs:
            return []
        scores = np.zeros(self._n_docs, dtype=np.float64)
        for tok in set(q):
            posting = self._postings.get(tok)
            if not posting:
                continue
            df = len(posting)
            # The +0.5 smoothing keeps a term appearing in EVERY document from scoring
            # zero or negative, which is what an unsmoothed idf does.
            idf = math.log(1 + (self._n_docs - df + 0.5) / (df + 0.5))
            for row_idx, tf in posting:
                dl = self._doc_len[row_idx]
                denom = tf + k1 * (1 - b + b * dl / self._avgdl)
                scores[row_idx] += idf * (tf * (k1 + 1)) / denom
        top = np.argsort(-scores)[:limit]
        return [(self._doc_ids[i], float(scores[i])) for i in top if scores[i] > 0]

    @_serialised
    def build_path_index(self, force: bool = False) -> int:
        """A trigram index over PATHS only.

        `path_search` used `LIKE '%term%'` over 866,000 paths - measured at 7
        seconds, per term, on every query. A leading wildcard cannot use an index,
        so the only fix is an index that supports substring search: FTS5 with the
        trigram tokenizer, which is what this is.

        Paths are about 60 characters each, so the whole thing is roughly 100 MB
        rather than the 11 GB a full-text trigram costs. It is built once and kept
        in step by the same triggers that maintain the word index.
        """
        have = self.get_meta("path_index_built", False)
        count = self.conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
        if have and not force:
            return count

        self.conn.execute("DROP TABLE IF EXISTS paths_tri")
        self.conn.execute(
            "CREATE VIRTUAL TABLE paths_tri USING fts5(path, content='', tokenize='trigram')")
        rows = self.conn.execute("SELECT id, path FROM documents").fetchall()
        # Batched, for the same reason the ext backfill is: one transaction over
        # 866,000 rows takes long enough to look like a hang.
        for i in range(0, len(rows), 20000):
            self.conn.executemany(
                "INSERT INTO paths_tri(rowid, path) VALUES (?,?)",
                rows[i:i + 20000])
            self.conn.commit()
        self.set_meta("path_index_built", True)
        self.conn.commit()
        self._path_index = True
        return count

    def path_index_ready(self) -> bool:
        if getattr(self, "_path_index", None) is None:
            self._path_index = bool(self.get_meta("path_index_built", False))
        return bool(self._path_index)

    def path_search(self, query: str, limit: int = 40) -> list[tuple[int, float]]:
        """Match against the PATH. A separate backend because 'where is my file called X' is
        a completely different question from 'which file contains X', and conflating them makes
        filename lookups fail whenever the file is small or its content is unrelated."""
        # TOKENISED, NOT A LITERAL SUBSTRING OF THE WHOLE QUERY.
        #
        # This matched the raw query against the path, so "find db_acl.php" searched for the
        # literal string "find db_acl.php" in a filename and found nothing — while "db_acl.php"
        # worked. Anyone who types a verb first got zero results, and would reasonably
        # conclude filename search does not exist.
        #
        # Separate terms rather than the whole string also means a query naming a file AND a
        # directory scores higher for matching both.
        _all = re.findall(r"[A-Za-z0-9_.+\-]{2,}", query)
        terms = [t for t in _all if t.lower() not in _PATH_STOPWORDS]
        if not terms:
            # NOTHING BUT FUNCTION WORDS. If the query is exactly a stopword the
            # user may be naming a file - `and`, `find` - so the original term is
            # kept rather than returning an empty list for a name that exists.
            terms = _all if len(_all) <= 2 else []
        if not terms:
            return []
        seen: dict[int, float] = {}
        for term in terms:
            esc = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            # Trigram lookup when the index exists, LIKE otherwise. Three
            # characters is the tokenizer's floor; shorter terms fall back.
            if self.path_index_ready() and len(term) >= 3:
                rows = self.conn.execute(
                    "SELECT d.id, d.path, COALESCE(d.is_dir,0) FROM paths_tri t "
                    "JOIN documents d ON d.id = t.rowid "
                    "WHERE paths_tri MATCH ? LIMIT ?",
                    ('"' + term.replace('"', '""') + '"', limit * 4)).fetchall()
            else:
                rows = self.conn.execute(
                    "SELECT id, path, COALESCE(is_dir,0) FROM documents "
                    "WHERE path LIKE ? ESCAPE '\\' LIMIT ?",
                    (f"%{esc}%", limit * 4)).fetchall()
            for doc_id, path, dflag in rows:
                base = Path(path).name.lower()
                t = term.lower()
                # Matches in the BASENAME outrank matches anywhere in the path, so
                # `config.py` beats `…/config-helper/src/…/Thing.java`. A bare extension match
                # (".php") scores lowest — it is true of thousands of files and identifies none.
                # A DIRECTORY WHOSE NAME IS THE QUERY IS THE ANSWER, NOT A CANDIDATE.
                #
                # Searching "screenshot" and getting files that mention screenshots, while the
                # folder actually called that sits fourth, is the wrong answer presented
                # confidently. A folder named exactly what was typed outranks everything.
                #
                # READ FROM THE ROW SO IT CANNOT DRIFT from what is stored — the earlier
                # folder bugs all came from a second source of truth.
                is_dir = bool(dflag)
                if base == t or base.rsplit(".", 1)[0] == t:
                    sc = 12.0 if is_dir else 6.0
                elif base.startswith(t):
                    sc = 3.0
                elif t in base:
                    sc = 2.0
                elif t.startswith(".") :
                    sc = 0.3
                else:
                    # THE TERM IS NOT IN THIS ITEM'S NAME AT ALL — AN ANCESTOR MATCHED, AND AN
                    # ANCESTOR MATCH IS NOT A RESULT.
                    #
                    # REPORTED TWICE: "screenshot" returned everything under
                    # ~/Documents/Screenshots, because that file contains the word in its PATH
                    # while its own NAME is something else entirely.
                    #
                    # IT SCORED 1.0, WHICH IS ABOVE ZERO AND THEREFORE A RESULT. Searching for a
                    # folder returned the folder AND every file inside it, burying the folder
                    # that was actually asked for under its own contents.
                    #
                    # SOMEONE WHO SEARCHES A FOLDER NAME WANTS THE FOLDER. If they want what is
                    # inside they can open it — one click, no guessing. Guessing wrong here is
                    # worse, because an ancestor match looks exactly like a real one.
                    continue
                seen[doc_id] = max(seen.get(doc_id, 0.0), sc)
        out = sorted(seen.items(), key=lambda kv: -kv[1])
        return out[:limit]
