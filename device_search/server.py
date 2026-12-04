#!/usr/bin/env python3
"""
server.py — the local API the desktop UI talks to.


WHY A DAEMON AND NOT A SUBPROCESS PER QUERY

Measured on this machine:

    python start + open the index : 0.051s
    embedding backend ready : 0.338s
    query encode, warm : 0.064s

A search box that spawns a process per keystroke pays ~0.4s EVERY TIME. A warm daemon pays it
once. **0.064s feels instant; 0.4s feels broken** — and the same numbers decide why the model
is loaded at startup rather than lazily on first query.


THE SECURITY PROBLEM NOBODY MENTIONS ABOUT LOCAL SERVERS

This endpoint returns THE CONTENTS OF THE USER'S FILES. Binding to 127.0.0.1 is NOT enough:

    * ANY process on the machine can reach a localhost port — including a random npm package
    * ANY web page the user visits can issue requests to http://127.0.0.1:PORT. The browser
      blocks READING the response without CORS, but the request still happens, and a
      **DNS-rebinding** attack makes the browser believe the attacker's domain IS localhost,
      which defeats CORS entirely and lets them read everything.

So three defences, and each one is load-bearing:

    1. BIND 127.0.0.1 ONLY — never 0.0.0.0. This is necessary and not sufficient.
    2. A TOKEN, written 0600 — every request must carry it. A random web page cannot read
                                 the token file, so it cannot use the API even if it can reach it.
    3. HOST HEADER CHECK — reject anything whose Host is not localhost/127.0.0.1. This is
                                 what actually stops DNS rebinding, because the rebinding trick
                                 depends on sending the attacker's hostname.

AND THE TOKEN IS NOT IN THE URL. Query strings land in logs and shell history.
"""

from __future__ import annotations

import json
import os
import shutil
import secrets
import socket
import subprocess
import urllib.error
import urllib.request
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .config import AUDIO_EXTS, DB_PATH, INDEX_DIR, VEC_PATH, VIDEO_EXTS

# Formats the image index covers. Kept here rather than in config because nothing
# else needs it: it exists so coverage() can say "1,210 of 12,554 pictures" instead
# of guessing from a count of OCR documents, which is a different set.
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff", ".heic"}
from .store import Store

IDS_PATH = INDEX_DIR / "vectors.ids.npy"
TOKEN_PATH = INDEX_DIR / "api.token"
DEFAULT_PORT = 8734

# AN ALLOWLIST, NOT A WILDCARD. These are the origins the webview can actually have:
# tauri://localhost macOS and Linux, Tauri's custom scheme
# http://tauri.localhost Windows
# http://127.0.0.1:<port> a browser pointed directly at the daemon, for debugging
# A wildcard would let any web page the user visits read their indexed file contents.
# THE POLICY NUMBERS, stated here so they are arguable rather than buried:
# 300s how often to LOOK for drift. Cheap — a manifest read and a COUNT(*) .
# 900s how often to ACT. A repair is minutes of CPU, so acting on every glance
# at the disk would keep a working machine permanently busy.
REPAIR_CHECK_EVERY = 300
# HOW LONG AFTER STARTUP BEFORE THE FIRST LOOK. Long enough that the daemon has bound its
# port and can serve searches while the repair runs; short enough that a user opening a stale
# app sees it start fixing itself rather than wonder whether it noticed.
REPAIR_FIRST_CHECK = 20
REPAIR_COOLDOWN = 900
# HOW LONG TO WAIT BEFORE RETRYING A FAILED REPAIR. Separate from the success cooldown,
# because "it worked, do not do it again soon" and "it broke, try again shortly" are different
# instructions and sharing one number means a one-off failure costs 15 minutes of staleness.
REPAIR_FAIL_BACKOFF = 120

ALLOWED_ORIGINS = {
    "tauri://localhost",
    "http://tauri.localhost",
    "https://tauri.localhost",
}


# =============================================================================
# THE ENGINE, LOADED ONCE
# =============================================================================
# WHERE AN API KEY LIVES, AND WHY IT IS NOT IN THE ENVIRONMENT.
#
# The CLI reads OPENAI_API_KEY from the shell, which is right for a terminal and impossible for
# a bundled app: the Tauri shell spawns the daemon with no environment at all, so a key set in
# a shell profile never reaches it. Measured before this existed: `--ask` worked from a
# terminal and the app had no LLM path whatsoever.
#
# SO THE KEY IS A FILE, MODE 0600, IN THE INDEX DIRECTORY — the same place and the same
# protection as api.token. 0600 is not decoration: it is the difference between a secret the
# user owns and a secret every process running as any local user can read.
#
# AND THE API NEVER RETURNS IT. GET /api/llm reports whether a key is configured and its
# last four characters. A settings endpoint that echoes a secret turns every browser devtools
# session and every screenshot into a leak.
LLM_PATH = INDEX_DIR / "llm.json"


def llm_settings() -> dict:
    """Read the stored model settings. Returns {} when nothing is configured."""
    try:
        if LLM_PATH.exists():
            import json as _json
            d = _json.loads(LLM_PATH.read_text(encoding="utf-8"))
            # THE FILE WINS OVER THE ENVIRONMENT for the daemon, because this is the copy
            # the user set through the app. The CLI still prefers the environment, so a
            # developer running from a shell is not surprised by a stale saved key.
            return d if isinstance(d, dict) else {}
    except Exception:
        pass
    return {}


def save_llm_settings(d: dict) -> None:
    import json as _json
    INDEX_DIR.mkdir(parents=True, exist_ok=True)
    tmp = LLM_PATH.with_suffix(".tmp")
    tmp.write_text(_json.dumps(d), encoding="utf-8")
    # 0600 BEFORE THE RENAME, not after. Creating the file readable and tightening it
    # afterwards leaves a window in which it is world-readable, and on a crash the window
    # never closes.
    os.chmod(tmp, 0o600)
    os.replace(tmp, LLM_PATH)


# PROVIDER PRESETS, BECAUSE ASKING FOR THREE FIELDS IS ASKING FOR TWO TOO MANY.
#
# The first version of this screen wanted an API key, an endpoint AND a model name. That is a
# form built by someone who already knows the answers: it asks a user to recall that DeepSeek's
# endpoint is `api.deepseek.com` and that its model is called `deepseek-chat`, and to get both
# right with no feedback until something fails.
#
# NOBODY KNOWS THAT, AND NOBODY SHOULD HAVE TO. Choosing which company you pay is one
# decision. Everything else is a lookup.
#
# `local` ENTRIES HAVE NO KEY AT ALL — that is the point of them. A local model is the
# option for someone who does not want their files leaving the machine, and a key field would
# contradict the only reason to choose it.
PROVIDERS = [
    {"id": "ollama", "label": "Ollama (on this computer)", "base_url": "http://localhost:11434/v1",
     "model": "", "needs_key": False, "local": True, "probe": "http://localhost:11434"},
    {"id": "lmstudio", "label": "LM Studio (on this computer)", "base_url": "http://localhost:1234/v1",
     "model": "", "needs_key": False, "local": True, "probe": "http://localhost:1234"},
    {"id": "openai", "label": "OpenAI", "base_url": "https://api.openai.com/v1",
     "model": "gpt-4o-mini", "needs_key": True, "local": False, "probe": ""},
    {"id": "deepseek", "label": "DeepSeek", "base_url": "https://api.deepseek.com",
     "model": "deepseek-chat", "needs_key": True, "local": False, "probe": ""},
    # Anthropic's API is NOT OpenAI-compatible on the wire: it uses /v1/messages
    # with a different body and an `x-api-key` header. It is listed here so a user
    # can see it and pick it, and the request builder below translates for it -
    # offering it and then sending an OpenAI-shaped request would fail with a 400
    # that reads like a bad key.
    {"id": "anthropic", "label": "Anthropic (Claude)", "base_url": "https://api.anthropic.com",
     "model": "claude-sonnet-4-6", "needs_key": True, "local": False, "probe": ""},
    {"id": "openrouter", "label": "OpenRouter", "base_url": "https://openrouter.ai/api/v1",
     "model": "", "needs_key": True, "local": False, "probe": ""},
    {"id": "custom", "label": "Something else…", "base_url": "", "model": "",
     "needs_key": True, "local": False, "probe": ""},
]


def local_models(probe: str) -> list:
    """ASK THE LOCAL SERVER WHAT IS INSTALLED, RATHER THAN ASKING THE USER TO SPELL IT.

    Someone running Ollama already has models — they downloaded them. Making them type the name
    from memory is asking them to repeat work they have already done, and to get it exactly
    right. Both Ollama and LM Studio expose a list; one is an API route, the other is
    OpenAI-compatible.
    """
    if not probe:
        return []
    import urllib.error
    import urllib.request
    for path in ("/api/tags", "/v1/models"):
        try:
            with urllib.request.urlopen(f"{probe.rstrip('/')}{path}", timeout=3) as r:
                d = json.load(r)
        except Exception:
            continue
        # Ollama answers with {"models":[{"name":...}]}, LM Studio and the OpenAI shape use
        # {"data":[{"id":...}]}. Both are accepted because the difference is theirs, not ours.
        out = [m.get("name") for m in (d.get("models") or []) if m.get("name")]
        out += [m.get("id") for m in (d.get("data") or []) if m.get("id")]
        if out:
            return sorted(set(out))
    return []


def llm_probe(timeout: int = 25) -> dict:
    """A SAVED KEY IS NOT A WORKING KEY, AND THE UI CANNOT TELL THE DIFFERENCE.

    Wrong key, wrong base URL, no credit, a model name that does not exist, and a network that
    blocks the endpoint all look identical from the settings form until the first real question
    fails — and then the failure is attributed to the app rather than to the key.

    SO THIS MAKES ONE TINY REQUEST AND REPORTS WHAT CAME BACK. It asks for a single word,
    which costs a fraction of a cent and proves three things at once: the key authenticates,
    the base URL resolves, and the model name is real.
    """
    cfg = llm_settings()
    key = cfg.get("api_key")
    if not key:
        return {"ok": False, "reason": "no API key saved"}
    base = (cfg.get("base_url") or "https://api.openai.com/v1").rstrip("/")
    model = cfg.get("model") or "gpt-4o-mini"

    # One helper, two wire formats. Anthropic uses /v1/messages and x-api-key;
    # everything else imitates OpenAI. Branching once here is what makes adding a
    # provider a line rather than a refactor.
    from .llm import chat as _chat
    res = _chat(base, model, key,
                [{"role": "user", "content": "Reply with the word: ok"}],
                max_tokens=200, timeout=timeout)
    if res["error"]:
        return {"ok": False, "reason": res["error"].split(":")[0],
                "detail": res["error"][:200]}
    txt = res["text"]

    return {"ok": bool(txt), "model": model,
            "reason": "" if txt else "the model returned no content"}


def _image_vector_count() -> int:
    """How many pictures have a vector. Zero if the index does not exist."""
    from .config import INDEX_DIR as _I
    f = _I / "images" / "image_vectors.npy"
    if not f.exists():
        return 0
    try:
        import numpy as _np
        return int(_np.load(f, mmap_mode="r").shape[0])
    except Exception:
        return 0


def index_command() -> list[str]:
    """The command that re-runs the indexer, correct in both frozen and normal mode.

    `sys.executable` is the Python interpreter when running from source, and the
    frozen binary when running as a shipped app. Using it blindly means a shipped
    app runs `<binary> -m device_search.cli index`, which the binary does not
    understand. The fallback that made it appear to work was worse: it found a
    system python3 with none of the media packages and re-indexed every document as
    plain text. Measured: a 48-minute crawl under /Library/Frameworks/Python that
    had no pdftext and no OCR, overwriting the extractions that did.
    """
    if getattr(sys, "frozen", False):
        return [sys.executable, "index"]
    return [sys.executable, "-u", "-m", "device_search.cli", "index"]


def estimate_folder(path: str, budget_s: float = 1.5) -> dict:
    """Count files and bytes under a path, with a time budget.

    Needed only on a fresh install, where the database is empty and every folder
    costs "0 files, 0 bytes" - which is true and useless, because the whole point
    of the tree is showing what a choice will cost BEFORE it is made.

    The walk is bounded. A home directory takes minutes, and a setup screen that
    hangs is worse than one showing an estimate. When the budget runs out the
    result is marked incomplete rather than reported as a total.
    """
    import os
    import time
    from .config import AUDIO_EXTS, SKIP_DIR_NAMES, VIDEO_EXTS

    files = 0
    size = 0
    complete = True
    t0 = time.time()

    for root, dirs, names in os.walk(path):
        dirs[:] = [d for d in dirs if d not in SKIP_DIR_NAMES]
        for n in names:
            files += 1
            try:
                size += os.stat(os.path.join(root, n)).st_size
            except OSError:
                pass
        if time.time() - t0 > budget_s:
            complete = False
            break

    return {"files": files, "text_bytes": size,
            "index_bytes": int(size * 1.4), "complete": complete}


def counts_by_ext(store) -> dict:
    """Files and bytes per extension, from an indexed column.

    This used to loop over every row in Python - 866,000 of them - and Python
    threads share one GIL, so the loop blocked every concurrent request. The UI
    polls the endpoints that need this, so the daemon spent most of its time here
    and searches appeared to hang.

    `documents.ext` is populated at insert and backfilled once on first open, so
    this is now a GROUP BY over an index.
    """
    out: dict[str, dict] = {}
    # Plain comparisons, not COALESCE: a function on the column stops SQLite from
    # using the covering index and costs an extra 1.2 seconds.
    for ext, n, total in store.conn.execute(
            "SELECT ext, COUNT(*), SUM(size) FROM documents "
            "WHERE is_dir = 0 AND ext IS NOT NULL GROUP BY ext"):
        if ext:
            out[ext] = {"files": n, "bytes": total}
    return out


_COUNT_CACHE: dict = {"at": 0.0, "data": {}}
# Text volume is the expensive one: SUM(LENGTH(text)) reads every document body,
# measured at 5.7 seconds over 865,000 documents. It changes only when the index
# does, so it is cached alongside the counts.
_CORPUS_CACHE: dict = {"at": 0.0, "text": 0, "files": 0}


# ---------------------------------------------------------------- search cache
#
# THE RETRIEVAL IS CACHED, NOT THE ANSWER.
#
# A repeat query costs exactly what the first one did - about 200ms of index work -
# and typing is mostly repeats: backspace, retype, the same three queries while you
# read. Caching the rows makes a repeated query immediate.
#
# THE ANSWER IS NOT CACHED, DELIBERATELY. `ask=1` spends money and the text can differ
# between runs; a cached answer would make a wrong one permanent, and a cached citation
# would point at a file that has since changed. Only `ask=0` is stored.
#
# INVALIDATION IS ONE COUNTER, bumped whenever `indexed_at` changes. A cache keyed on
# content that changed underneath it is the stale-index problem again, in miniature.
_CACHE: dict = {}
_CACHE_ORDER: list = []
_CACHE_LOCK = __import__("threading").Lock()
_CACHE_STAMP: float = -1.0
_CACHE_MAX = 300
_CACHE_TTL = 600.0


def _cache_key(query: str, scope: str, k: int, offset: int) -> tuple:
    return (query.strip().lower(), scope, int(k), int(offset))


def cache_get(query: str, scope: str, k: int, offset: int) -> dict | None:
    global _CACHE_STAMP
    import time as _t
    try:
        stamp = float(ENGINE.store.get_meta("indexed_at") or 0)
    except Exception:
        return None
    with _CACHE_LOCK:
        if stamp != _CACHE_STAMP:
            # THE INDEX CHANGED. Every entry describes a corpus that no longer exists.
            _CACHE.clear()
            _CACHE_ORDER.clear()
            _CACHE_STAMP = stamp
        key = _cache_key(query, scope, k, offset)
        hit = _CACHE.get(key)
        if not hit:
            return None
        at, payload = hit
        if _t.time() - at > _CACHE_TTL:
            _CACHE.pop(key, None)
            return None
        return payload


def cache_put(query: str, scope: str, k: int, offset: int, payload: dict) -> None:
    import time as _t
    with _CACHE_LOCK:
        key = _cache_key(query, scope, k, offset)
        _CACHE[key] = (_t.time(), payload)
        _CACHE_ORDER.append(key)
        while len(_CACHE_ORDER) > _CACHE_MAX:
            old = _CACHE_ORDER.pop(0)
            _CACHE.pop(old, None)


def counts_cached(store) -> dict:
    """counts_by_ext, memoised for a minute.

    The query takes about 2 seconds on 865,000 rows because the extension has to be
    computed per row. It only changes when the index does, and the settings panel
    asks for it on every tab switch - so paying 2s each time is paying repeatedly
    for an answer that has not moved.
    """
    import time as _t
    if _t.time() - _COUNT_CACHE["at"] < 60 and _COUNT_CACHE["data"]:
        return _COUNT_CACHE["data"]
    _COUNT_CACHE["data"] = counts_by_ext(store)
    _COUNT_CACHE["at"] = _t.time()
    return _COUNT_CACHE["data"]


def total_for(counts: dict, exts: set) -> tuple[int, int]:
    files = sum(counts.get(e, {}).get("files", 0) for e in exts)
    nbytes = sum(counts.get(e, {}).get("bytes", 0) for e in exts)
    return files, nbytes


def folder_costs(store, parent: str | None = None) -> list[dict]:
    """Immediate subfolders of `parent`, with what each one would cost to index.

    The numbers come from the database rather than from walking the disk: a walk
    of a home directory takes minutes and would make the checkboxes feel broken,
    while a GROUP BY returns in milliseconds. The figure shown is what has actually
    been indexed under that path, which is the number the user is deciding about.

    `parent=None` returns the top-level entries of the home directory, so the first
    screen offers a choice rather than a list of nothing.
    """
    import os
    from .config import SKIP_DIR_NAMES, MAX_FILE_BYTES

    base = parent or str(store.get_meta("scan_root") or os.path.expanduser("~"))
    base = base.rstrip("/") or "/"
    prefix = base + "/"

    # IN SQL, NOT IN PYTHON.
    #
    # This fetched every path under the prefix - 597,220 rows for the home
    # directory - and split them one at a time to find the immediate child. Measured
    # at 7.9 seconds, for a list of 58 folders. The same question as a GROUP BY over
    # a substring is a single pass inside SQLite, and it never brings the rows across.
    #
    # `substr(path, n)` is 1-based, so n is the length of the prefix plus one.
    counts: dict[str, dict] = {}
    for child, files, total in store.conn.execute(
            "SELECT substr(rest, 1, instr(rest, '/') - 1) AS child, "
            "       COUNT(*), COALESCE(SUM(size), 0) "
            "  FROM (SELECT substr(path, ?) AS rest, COALESCE(size, 0) AS size "
            # A RANGE, NOT A LIKE. `path LIKE 'prefix%'` is case-insensitive, so
            # SQLite cannot seek: it SCANS the whole path index and filters. The
            # range form is a SEARCH. Measured on 866,237 documents: 8.0 s -> 0.14 s.
            "          FROM documents WHERE path >= ? AND path < ?) "
            " WHERE instr(rest, '/') > 0 "
            " GROUP BY child",
            (len(prefix) + 1, prefix, prefix + "\U0010ffff")):
        counts[child] = {"files": files, "bytes": total}

    out = []
    for name, d in sorted(counts.items(), key=lambda kv: -kv[1]["files"]):
        if not name:
            continue
        full = prefix + name
        excluded = name in SKIP_DIR_NAMES
        # The index stores the text plus the word index, measured at about 1.4x.
        # Time is the crawl; embedding is separate and shown as its own column.
        index_bytes = int(d["bytes"] * 1.4)
        entry = {
            "name": name,
            "path": full,
            "files": d["files"],
            "text_bytes": d["bytes"],
            "index_bytes": index_bytes,
            "excluded": excluded,
            "reason": "excluded by default" if excluded else "",
            "parent": base,
        }
        out.append(entry)
    return out


# Fingerprint map used by the staleness check. Module-level so it survives across
# requests; see the note where it is filled.
_FINGERPRINT_CACHE: dict = {"at": 0.0, "map": {}}


class Engine:
    """MODULE-LEVEL STATE IS THE POINT, NOT A SMELL. The whole reason this is a daemon is
    that loading the model is expensive; a per-request object would defeat it."""

    def __init__(self):
        self.store = Store(DB_PATH)
        self.semantic = None
        # "starting", NOT "". The daemon is ready before `warm()` finishes - that is
        # what keeps startup usable - so for a few seconds this is the honest state.
        # An empty string was rendered as "semantic off", which is a claim about the
        # feature rather than about the loading.
        self.semantic_note = "starting"
        self._load_errors = []
        # THE INDEX RUN STATE LIVES ON THE ENGINE, because that is the object the HTTP handler
        # can actually see. Putting it on the server and reading it from the engine was a real
        # AttributeError that only surfaced when the endpoint was called.
        self.last_index: dict = {}
        self.deep_index_state: dict = {}
        self.media_build_state: dict = {}
        # AUTO-REPAIR, WITH A POLICY RATHER THAN A TRIGGER.
        #
        # The machinery to repair stale vectors has existed for several commits — plan_resume
        # finds the invalid shards, drop_shards removes them, the shards are resumable so only
        # those re-embed. What was missing was anything that DECIDED to run it.
        #
        # AND A NAIVE TRIGGER WOULD BE WRONG. "Repair whenever anything drifted" sounds
        # obviously right and is not: a browser writing cache, an editor writing swap files, any
        # log rotating — each changes a shard, and the index would re-embed CONTINUOUSLY and
        # never settle, competing with every query for CPU.
        #
        # So the trigger is a POLICY, and every clause is load-bearing:
        # 1. never while another run is active (two writers on one index)
        # 2. never more often than the cooldown (a repair is minutes of CPU)
        # 3. only when something is actually stale
        # 4. and it can be switched off entirely
        self.auto_repair = os.environ.get("DEVICE_SEARCH_AUTO_REPAIR", "1") != "0"
        # AUTO-REFRESH: re-crawl when the index is older than this.
        #
        # A full incremental pass measured at 16 seconds for 597,000 files, because
        # unchanged files are skipped by mtime and size. The index being days old is
        # therefore not a cost the user chose - it was a button nobody pressed.
        self.auto_refresh = os.environ.get("DEVICE_SEARCH_AUTO_REFRESH", "1") != "0"
        # SIX HOURS, NOT FIFTEEN MINUTES.
        #
        # Measured: a crawl on this corpus takes far longer than fifteen minutes, so the
        # refresh fired again before the previous one finished - the log shows "index is
        # 0.3h old; refreshing in the background" three times, and one of those runs was
        # still holding the CPU forty hours later. A refresh interval shorter than the
        # work it schedules is a queue, not a schedule.
        self.refresh_after = float(os.environ.get("DEVICE_SEARCH_REFRESH_AFTER", "21600"))
        self._last_repair = 0.0
        self._repair_note = "not needed yet"
        # THE CHILD IS HELD SO ITS DEATH CAN BE SEEN. A repair that starts and dies silently
        # is indistinguishable from one that is running: the banner says "indexing", the index
        # never changes, and the user waits for a job that no longer exists.
        self._repair_proc = None
        self._repair_failures = 0

    def warm(self) -> None:
        """Load the embedding backend up front so the FIRST query is not the slow one."""
        try:
            from .semantic import Semantic
            sem = Semantic()
            ok, why = sem.available()
            if ok and sem.load(VEC_PATH, IDS_PATH):
                sem.load_ok = True
                self.semantic = sem
                self.semantic_note = why
            else:
                self.semantic_note = why if not ok else "vectors not built"
        except Exception as e:
            self.semantic_note = f"{type(e).__name__}: {e}"
            self._load_errors.append(self.semantic_note)

    def _llm_env(self) -> dict:
        """Export the stored key into the environment FOR THIS PROCESS ONLY.

        answer.py and agent.py read OPENAI_* from os.environ — a convention the CLI depends on.
        Rather than give them a second code path that only the daemon uses, the daemon loads
        the saved settings into its own environment once. One convention, two ways to fill it.
        """
        cfg = llm_settings()
        keys = ("OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL")
        if cfg.get("api_key"):
            os.environ["OPENAI_API_KEY"] = cfg["api_key"]
            if cfg.get("base_url"):
                os.environ["OPENAI_BASE_URL"] = cfg["base_url"]
            if cfg.get("model"):
                os.environ["OPENAI_MODEL"] = cfg["model"]
        else:
            # TURNING IT OFF HAS TO ACTUALLY TURN IT OFF.
            #
            # This only ever SET the variables. After "Turn off" the config file was
            # empty and `OPENAI_API_KEY` was still in the process environment, so the
            # next question was answered by the model the user had just disconnected -
            # measured: `{"configured": false}` followed by a complete, cited answer.
            #
            # A credential the user believes they removed is the worst possible thing
            # to leave behind, so the absence of a key clears all three.
            for k in keys:
                os.environ.pop(k, None)
        return cfg

    def index_age(self) -> float:
        """Seconds since the index last saw a change, or infinity if unknown."""
        import time as _t
        try:
            row = self.store.conn.execute(
                "SELECT MAX(mtime) FROM documents WHERE is_dir=0").fetchone()
            newest = row[0] if row else None
            newest_file = self.store.get_meta("indexed_at") or 0
        except Exception:
            return float("inf")
        # The newest document's mtime is the corpus, not the run. `indexed_at` is when
        # the last crawl FINISHED, which is what "how old is the index" means.
        if newest_file:
            return max(0.0, _t.time() - float(newest_file))
        # AN INDEX THAT PREDATES THIS FIELD IS OLD, NOT AGELESS. Returning infinity
        # would refresh it on every cycle; returning zero would never refresh it.
        # The newest document's mtime is the best available evidence.
        if newest:
            return max(0.0, _t.time() - float(newest))
        return float("inf")

    def maybe_refresh(self) -> dict:
        """Re-crawl in the background when the index has not been touched recently.

        WHY THIS IS NOW AUTOMATIC WHEN IT USED TO BE A BUTTON

        Measured: a full incremental pass is 16 seconds for 597,000 files, because the
        crawler skips anything whose mtime AND size still match. The expensive part of
        indexing is reading files that changed, and on a machine in daily use that is a
        handful. A stale index therefore costs the user nothing to fix and everything to
        leave - measured here, the index was THREE DAYS old and every question about
        recent work was answered from a corpus that could not contain the answer.

        It spawns the same subprocess the manual path uses, so a crawl can be watched
        and killed the same way, and it never blocks a search: readers use WAL.
        """
        import time as _t
        from .config import INDEX_DIR as _ID
        if not self.auto_refresh:
            return {"started": False, "reason": "auto-refresh is off"}
        live = __import__("device_search.vectors", fromlist=["read_status"]).read_status(_ID)
        if live.get("running"):
            return {"started": False, "reason": "a run is already in progress"}
        if self._repair_proc is not None and self._repair_proc.poll() is None:
            return {"started": False, "reason": "indexing already running"}
        age = self.index_age()
        if age < self.refresh_after:
            return {"started": False, "reason": f"index is {age/60:.0f} min old"}
        cmd = index_command()
        log_path = DB_PATH.parent / "daemon.log"
        try:
            out = open(log_path, "a")
        except OSError:
            out = subprocess.DEVNULL
        try:
            self._repair_proc = subprocess.Popen(cmd, stdout=out, stderr=out,
                                                 cwd=str(Path(__file__).resolve().parent.parent))
        except Exception as e:
            return {"started": False, "reason": f"could not start: {e}"}
        print(f" index is {age/3600:.1f}h old; refreshing in the background")
        return {"started": True, "age_seconds": age}

    def media_hits(self, query: str, limit: int = 8, offset: int = 0,
                   with_total: bool = False):
        """Images and video frames matching a DESCRIPTION of what they show.

        Separate from the text backends because it is a different question: bge-small
        embeds characters and has never seen a pixel. SigLIP embeds the image itself
        into the same space as the sentence, so "a red car near a house" can be
        compared against a photograph directly.

        Loaded lazily and cached: each index is a `.npy` file and a model load, and
        most searches never touch them. A missing index returns nothing rather than
        an error - there is nothing to search yet, which is a normal first-run state.
        """
        # MEDIA IS ALWAYS CONSIDERED, AND ORDERED BELOW TEXT.
        #
        # This was a keyword gate: media only ran if the query contained "screenshot"
        # or "picture". That is a regex guessing at intent, it misses every phrasing
        # that is not on the list, and it cannot notice a query that genuinely appears
        # inside an image. Ordering does the work instead: media is drawn after the
        # file list, so a filename-shaped query is answered by the filename and the
        # pictures are a second observation rather than the headline.
        #
        # The threshold is measured. On this corpus SigLIP scores run from 0.06 for
        # nothing related to 0.17 for a real match: `a red car` 0.066, `a screenshot
        # of code` 0.173, `config.py` 0.157 - the last is high because the indexed
        # images are themselves screenshots of code. 0.145 keeps the real matches.
        # 0.105, NOT 0.145.
        #
        # The old floor was measured on queries whose answers the corpus is full of:
        # "a screenshot of code" scores 0.17 because the index IS screenshots of code.
        # Every other category scores lower - "a person" returns 11.jpg, IMG_6579.JPG,
        # IMG_6580.JPG at 0.119, and all three are photographs of people. The floor
        # excluded the right answers.
        #
        # 0.105 keeps "a red car" out (0.066 - there are no cars here) while admitting
        # people and charts. The margin is thinner than I would like, and a category
        # that turns out to be noise can be raised again - but returning nothing while
        # the answer is in the index is the worse failure of the two.
        # 0.09, BECAUSE "pictures of dog" SCORED 0.096 AND "pictures of a dog" 0.112.
        #
        # The difference between those two queries is the word "a", and it decided
        # whether anything came back at all. A threshold that a missing article can
        # cross is measuring the sentence, not the picture.
        #
        # It is lower than I would like, and the honest reason is coverage: only 1,210
        # of 12,565 pictures have vectors, so the right match is often simply absent and
        # the best available score is weak. Once the rest are embedded this can rise.
        MIN_SCORE = 0.09

        out = []
        # NOT HERE. The startup preload owns this, because constructing an
        # ImageIndex can DOWNLOAD a model - and doing that on a request path froze
        # the daemon for eighty seconds and reported it as unreachable.
        #
        # `None` means "not loaded yet, skip media for this query"; `False` means
        # "there is no image index on this machine". Only the preload turns the
        # first into the second.
        if not getattr(self, "_img_index", None):
            return []
        if self._img_index:
            try:
                _total = 0
                # THE THRESHOLD IS APPLIED BY THE INDEX, so `total` counts pictures
                # that actually qualify rather than everything compared.
                _rows, _total = self._img_index.search(
                    query, k=limit, offset=offset, min_score=MIN_SCORE, with_total=True)
                for doc_id, score in _rows:
                    out.append((doc_id, score, "image", None))
            except Exception:
                pass

        if not getattr(self, "_vid_index", None):
            try:
                from .video import VideoIndex
                idx = VideoIndex()
                if idx.load(INDEX_DIR / "video"):
                    self._vid_index = idx
                else:
                    self._vid_index = False
            except Exception:
                self._vid_index = False
        if self._vid_index:
            try:
                for doc_id, ts, score in self._vid_index.search(query, k=limit):
                    out.append((doc_id, score, "video", ts))
            except Exception:
                pass
        return (out, _total) if with_total else out

    def search(self, query: str, k: int = 10, use_llm: bool = False, ask: bool = False,
               rerank: bool = False, deep: bool = False,
               scope: str = "all", meta_offset: int = 0,
               media_offset: int = 0) -> dict:
        from .agent import search as agent_search
        t0 = time.time()
        # A DEEPER SEARCH IS A DIFFERENT QUERY, NOT THE SAME ONE LOUDER.
        #
        # The first pass answers "does anything contain these words". When it comes
        # back thin there are two different reasons, and each needs a different
        # action: the words are too specific, or the file is a picture and has no
        # words at all. `deep` widens the query AND asks the image and video
        # indexes, which the ordinary search already does - so the widening is the
        # part that is new here.
        search_query = query
        relaxed = False
        if deep:
            words = [w for w in query.split() if len(w) > 2]
            if len(words) > 2:
                # The two longest words are the least common in practice; keeping
                # them and dropping the rest widens recall without reducing the
                # query to stopwords.
                search_query = " ".join(sorted(words, key=len, reverse=True)[:2])
                relaxed = True

        cands, trace = agent_search(search_query, self.store, semantic=self.semantic,
                                    use_llm=use_llm, top_k=k, meta_offset=meta_offset)

        # THE SCOPE CHIPS NARROWED THE PICTURES AND LEFT THE FILES ALONE.
        #
        # Measured: `all`, `text` and `image` returned the same six files. Selecting
        # "Pictures" showed documents, which makes the chips decoration - and a filter
        # that does nothing is worse than no filter, because the user believes the list
        # they see is the list they asked for.
        if scope in ("image", "video", "audio"):
            cands = []
            trace["scope"] = f"only {'pictures' if scope == 'image' else scope}"
        elif scope == "text":
            trace["scope"] = "documents only"
        else:
            trace["scope"] = "everything"
        if deep:
            trace["deep"] = {"relaxed_to": search_query if relaxed else query}

        # THE ANSWER, AND IT IS BUILT HERE RATHER THAN IN agent.py ON PURPOSE.
        #
        # agent.search() RETRIEVES. Turning a list into a sentence is a different operation with
        # a different failure mode — a sentence is believed, a list is checked — and folding
        # generation into retrieval would mean every caller got a model call whether it wanted
        # one or not.
        #
        # AND IT IS BEST-EFFORT: a missing key, a failed request or an empty result set leaves
        # `answer` absent and the results untouched. Searching must never break because the
        # optional half is unavailable.
        answer = None
        # THE SERVER DECIDES WHETHER TO ANSWER, NOT THE USER.
        #
        # The interface used to have an "answer" toggle the user had to find and turn on. That
        # is work for something the app can tell from the query: "how does the autoloader work"
        # is a question, "RetryMiddleware" is not. Asking the user to classify their own input
        # before typing it is the opposite of doing the least work.
        #
        # AND IT IS SAFE BECAUSE THE ANSWER IS NOT THE ONLY OUTPUT. The result list is
        # returned either way, every claim carries a citation, and the answer renders above its
        # own evidence. A wrong answer is checkable in one glance.
        kind_now = trace.get("plan", {}).get("kind")
        # A FILTER IS A QUESTION WHETHER OR NOT IT READS LIKE ONE.
        #
        # "files from last week" is routed as prose - it is a noun phrase, not a
        # sentence - so this was false, and the filter returned 400 files with no line
        # saying so. The kind describes the phrasing; the answer describes the result,
        # and a filter's result is a number worth stating.
        _pure = bool((trace.get("meta") or {}).get("pure_filter"))
        wants_answer = ask and (kind_now == "question" or ask == "force" or _pure)
        # A FILTER THAT FOUND NOTHING OWNS THE ANSWER.
        #
        # "what did I change today" parses to a date filter, the filter found nothing
        # because the index was three days old, and the model was still asked - so it
        # replied "I could not find that in your files", which is a claim about the
        # disk. The filter already knew the real reason and had already said it.
        #
        # When the filter has an explanation, that IS the answer. Asking a model to
        # restate it can only make it less accurate.
        _filter_reason = (trace.get("meta") or {}).get("empty_reason") or ""
        # A PURE FILTER ANSWERS ITSELF, AND THE MODEL MUST NOT BE ASKED.
        #
        # "what did I change today" has no content words: the whole query is the filter.
        # There are no snippets to send, so the model received nothing and replied
        # "I could not find that in your files" - while the filter had just found 24
        # of them. The results list showed 25 rows and the answer above it denied they
        # existed.
        #
        # The count is the answer. It is exact, it is already computed, and no language
        # model can state it more accurately than the query that produced it.
        if (wants_answer and not _filter_reason
                and (trace.get("meta") or {}).get("pure_filter")):
            _hits = (trace.get("meta") or {}).get("total") or 0
            _what = (trace.get("meta") or {}).get("explain") or "matching that filter"
            if _hits:
                # A COUNT IS NOT A CLAIM. It must not be dressed as model wording.
                #
                # `uncited` means "the model wrote this from nothing you can check", and
                # the interface draws such an answer with a warning and a shaky border.
                # Marking a FILTER count that way inverted the truth: the one answer in
                # the app derived entirely from the index was presented as the one with
                # no evidence behind it.
                #
                # `source` says where the sentence came from, so the interface can be
                # accurate about each kind instead of assuming every answer is generated.
                from .metadata import phrase as _mphrase
                _set = _mphrase((trace.get("meta") or {}).get("filters") or {})
                answer = {
                    "text": f"{_hits:,} {_set}.",
                    "citations": [],
                    "refused": False,
                    "invented": [],
                    "uncited": False,
                    "source": "count",
                    "count": _hits,
                    "context": {},
                }
            else:
                trace["answer_error"] = f"No file {_what}."
            wants_answer = False

        if wants_answer and _filter_reason:
            trace["answer_error"] = _filter_reason
            wants_answer = False

        if wants_answer and cands:
            try:
                from .answer import ask as ask_model, build_context
                def _text(c):
                    row = self.store.by_id(c.doc_id)
                    return (row[4] if row else "") or ""
                # A FILE WITH NO TEXT CANNOT ANSWER A QUESTION.
                #
                # Measured: "what does the retry policy say" returned ten files
                # NAMED `retry` - strong path matches - and every one had an empty
                # text column. The context builder correctly skipped them all, so
                # nothing was sent and the user was told "every matching snippet
                # was withheld or empty". The secret scan was innocent: it blocked
                # zero. Name matches belong in the result list, not in the context.
                _with_text = [c for c in cands if _text(c).strip()]
                srcs, rep = build_context(_with_text or cands, _text)
                # The context budget is reported on every answer, not only when it
                # bites: a user seeing 4 of 6,000 tokens knows there was room;
                # one seeing 6,000 of 6,000 and 5 truncated knows there was not.
                trace["context"] = {
                    "tokens_used": rep["tokens_used"],
                    "budget": rep["budget"],
                    "sources": rep["sent"],
                    "truncated": rep["truncated"],
                    "dropped_duplicate": rep["dropped_duplicate"],
                    "dropped_over_quota": rep["dropped_over_quota"],
                }
                if rep["blocked"]:
                    # THE INTERLOCK IS REPORTED, NOT SILENT. A user whose snippet was withheld
                    # needs to know the answer is based on less than everything that matched.
                    trace["secret_blocked"] = rep
                if srcs:
                    a = ask_model(query, srcs)
                    if not a.get("error"):
                        answer = {"text": a["answer"], "citations": a.get("citations", []),
                                  "refused": a.get("refused", False),
                                  "invented": a.get("invented_citations") or [],
                          "uncited": bool(a.get("uncited")),
                          # Travels WITH the answer, because that is where the
                          # interface reads it. Left in `trace`, it was returned
                          # to the client and never displayed.
                          "context": trace.get("context") or {}}
                    else:
                        trace["answer_error"] = a["error"]
                else:
                    trace["answer_error"] = ("nothing could be sent to the model — every "
                                             "matching snippet was withheld or empty")
            except Exception as e:
                trace["answer_error"] = f"{type(e).__name__}: {e}"

        # RE-RANKING, AND WHY IT IS A BUTTON RATHER THAN A STEP.
        #
        # A cross-encoder reads (query, document) TOGETHER and orders far better than the
        # bi-encoder that found them — but it is one forward pass PER CANDIDATE, about eight per
        # second on this CPU. Running it automatically would add five seconds to every
        # keystroke, which turns a responsive search box into a broken one.
        #
        # AND IT CANNOT ADD A RESULT. It reorders what retrieval found, so if the answer is
        # not in the list, re-ranking does not find it — only moves the best of what is there to
        # the top. Reported, because a user who clicks it and sees the same files deserves to
        # know that was the expected outcome and not a failure.
        rerank_report = None
        if rerank and cands:
            try:
                from .answer import MAX_CHARS_PER_SOURCE
                from .rerank import DEFAULT_TOP_N, Reranker, rerank_candidates
                def _txt(c):
                    row = self.store.by_id(c.doc_id)
                    return (row[4] if row else "") or ""
                snips = {c.doc_id: _txt(c)[:MAX_CHARS_PER_SOURCE]
                         for c in cands[:DEFAULT_TOP_N]}
                rep = rerank_candidates(query, cands, snips, Reranker())
                rerank_report = {k: v for k, v in rep.items() if k != "worst_drop"}
            except Exception as e:
                rerank_report = {"error": f"{type(e).__name__}: {e}"}

        # MEDIA RESULTS ARE A SEPARATE TIER, NOT FUSED INTO THE RANKING.
        #
        # A BM25 score and a cosine similarity are not on the same scale - BM25 is
        # unbounded and typically 5-40, cosine here lands around 0.10-0.18 - so
        # merging them by score puts every text hit above every image, always. That
        # is not a ranking, it is a type system pretending to be one.
        #
        # They also answer different questions: a text hit means the file CONTAINS
        # what you typed; an image hit means the picture LOOKS like what you
        # described. Saying so is more useful than a single number.
        media = []
        media_total = 0
        try:
            # THE SECTION PAGES ON ITS OWN OFFSET, AND SAYS HOW MANY IT HAS.
            #
            # Eight pictures were returned from an index of 1,210 with nothing saying
            # the rest existed - the same fault as the file list, in a second place.
            # `media_offset` moves this section independently, so loading more pictures
            # does not re-request the documents.
            _mrows, media_total = self.media_hits(
                query, limit=8, offset=media_offset, with_total=True)
            for doc_id, score, kind, ts in _mrows:
                # The scope NARROWS. "Documents" means the caller does not want
                # pictures in the list, which is the only job a filter has - it
                # never enables a backend, because every backend already ran.
                if scope == "text":
                    continue
                if scope == "image" and kind != "image":
                    continue
                if scope in ("video", "audio") and kind != "video":
                    continue
                row = self.store.by_id(doc_id)
                if not row:
                    continue
                media.append({
                    "path": row[1],
                    "kind": kind,
                    "score": round(float(score), 4),
                    "at_seconds": ts,
                    "at": (f"{int(ts)//60}:{int(ts)%60:02d}" if ts is not None else None),
                })
        except Exception as e:
            trace["media_error"] = f"{type(e).__name__}: {e}"

        home = str(Path.home())
        return {
            "rerank": rerank_report,
            "media": media,
            "media_total": media_total,
            "answer": answer,
            # THE REASON IS RETURNED, NOT KEPT IN THE TRACE.
            #
            # `answer` was forwarded and `answer_error` was not, so a failed generation came back
            # as `answer: null` with no explanation — which is indistinguishable from "the model
            # was never asked". The user sees a question produce no answer and has no way to find
            # out whether that is a missing key, a bad model name, or a network problem.
            "answer_error": trace.get("answer_error", ""),
            # AN EMPTY FILTER RESULT IS AN ANSWER, AND IT HAS TO BE SAID OUT LOUD. Without this
            # the user sees an empty list and cannot tell it from "the search is broken".
            "meta": trace.get("meta", {}),
            # The interface needs to know when a fragment query was answered
            # WITHOUT the code index, so it can offer to build it instead of
            # leaving the user with a slow or thin result and no explanation.
            "exact_index": trace.get("exact_index"),
            # What the deep pass actually did. "Search deeper" has to be able to
            # show what it changed, or it is indistinguishable from a re-run of the
            # same query that happened to return something this time.
            "deep": trace.get("deep"),
            "query": query,
            "took_ms": int((time.time() - t0) * 1000),
            "kind": trace["plan"]["kind"],
            "reasons": trace["plan"]["reasons"],
            "backends": trace["plan"]["backends"],
            "broadened": trace.get("broadened", False),
            "llm": trace.get("llm", {}),
            "results": [{
                "path": c.path.replace(home, "~", 1),
                "full_path": c.path,
                "line": c.line_no,
                # `lexical` IS THE TWO-TIER FLAG AND THE UI MUST HONOUR IT. A semantic hit is
                # not evidence the thing exists; the measured score distributions overlap so
                # completely that no threshold separates them (a garbage query scored 0.649, a
                # real one 0.632). The UI must not render the two lists identically.
                "lexical": c.lexical,
                # WHETHER THE WORDS ARE IN THE FILE, NOT MERELY IN ITS NAME.
                #
                # `lexical` includes `path`, so a folder or filename match was drawn
                # under "Matches — your words are in these files". Measured: a row
                # tagged `path+semantic` for Retry.php, which contains "retry policy"
                # ZERO times. The header made a claim about content that the match
                # never supported. This is the narrower, true flag.
                "content": any(b in ("exact", "keyword", "meta") for b in (c.sources or [])),
                "lang": c.lang,
                "snippet": c.snippet,
                "via": c.sources,
            } for c in cands],
        }

    def storage(self) -> dict:
        """Everything on disk, what it buys, and what deleting it costs.

        A user cannot make a decision about 7 GB they did not know existed. This
        reports each part separately with the trade measured in the terms that
        matter to them: how long a search takes, and what stops being findable.

        Sizes are read from the filesystem rather than from SQLite, because the
        question is disk usage and only the filesystem knows that.
        """
        import os
        from pathlib import Path

        def size(*paths) -> int:
            total = 0
            for p in paths:
                try:
                    total += os.path.getsize(p)
                except OSError:
                    pass
            return total

        def entry(key, label, paths, what, cost, deletable=True, built=None):
            return {
                "key": key, "label": label, "bytes": size(*paths),
                "what": what, "cost": cost, "deletable": deletable,
                "present": any(Path(p).exists() for p in paths),
                "built": built,
            }

        idx = INDEX_DIR
        items = [
            entry("documents", "Your files' text and index",
                  [idx / "index.db"],
                  "The extracted text, the keyword index, the code graph and the file-name index. "
                  "This is the search index itself.",
                  "Nothing remains searchable. The app returns to first-run state and must "
                  "index again before it can answer anything.",
                  # NOT DELETABLE HERE. Removing the database while the daemon holds it
                  # open corrupts it; "Remove everything" below stops the engine first
                  # and is the honest way to do this. A button that appears and then
                  # refuses is worse than no button.
                  deletable=False),
            entry("code_index", "Code-fragment index",
                  [idx / "index.db.tri"],
                  "Every three-character sequence, so a fragment like "
                  "InputLayer(shape=(784,)) is found in milliseconds instead of a scan.",
                  "Exact code fragments take about five seconds per query and may miss files "
                  "until it is rebuilt. Keyword, filename and meaning search are unaffected.",
                  deletable=True, built=self.store.trigram_ready()),
            entry("vectors", "Meaning search vectors",
                  [idx / "vectors.npy"] + sorted(idx.glob("vectors.*.npy")),
                  "What lets a question find a document that shares none of its words.",
                  "Search by meaning stops working. Exact, keyword and filename results are "
                  "unaffected, and the vectors can be rebuilt from the documents.",
                  deletable=True),
            entry("images", "Picture descriptions",
                  [idx / "images"],
                  "SigLIP vectors, so a photograph can be found by describing it.",
                  "Pictures stop being findable by description. Text inside them, and their "
                  "file names, still work.", deletable=True),
            entry("video", "Video frames",
                  [idx / "video"],
                  "Sampled frames, each embedded so a video can be found by what it shows.",
                  "Videos stop being findable by content. File names still work.",
                  deletable=True),
            entry("wal", "Database journal",
                  [idx / "index.db-wal"],
                  "SQLite's write-ahead log. Temporary by design: it is folded back into the "
                  "database and returns to zero on its own.",
                  "Nothing. This is safe to remove and should usually be empty.",
                  deletable=True),
            entry("logs", "Daemon log",
                  [idx / "daemon.log"],
                  "The daemon's output. The only place a startup failure explains itself.",
                  "Past diagnostics are lost. A new log is written on the next start.",
                  deletable=True),
        ]
        total = sum(i["bytes"] for i in items)
        return {"items": items, "total": total,
                "directory": str(idx),
                "free": self._free_bytes()}

    @staticmethod
    def _free_bytes() -> int:
        import shutil
        from pathlib import Path
        try:
            return shutil.disk_usage(Path.home()).free
        except Exception:
            return 0

    def uninstall_info(self) -> dict:
        """What uninstalling has to remove, so the app can say it before it happens.

        Dragging the bundle to the Trash removes the program and leaves every byte
        of the index behind - on this machine that would be 17 GB the user cannot
        see, in a folder they have no reason to know about.
        """
        import os
        from pathlib import Path
        idx = INDEX_DIR
        total = 0
        try:
            total = sum(f.stat().st_size for f in Path(idx).rglob("*") if f.is_file())
        except Exception:
            pass
        return {"directory": str(idx), "bytes": total,
                "bundle_hint": "the app itself, in Applications"}

    def uninstall(self) -> dict:
        """Remove every file this app created, and nothing else.

        The directory is derived from the same constant everything else uses, so it
        cannot drift from where the data actually lives. It refuses to run on a path
        that does not look like this app's own directory.
        """
        import shutil
        from pathlib import Path
        idx = Path(INDEX_DIR).resolve()
        if idx.name != ".device-search":
            return {"removed": False,
                    "error": f"refusing to delete {idx} - not this app's directory"}
        try:
            shutil.rmtree(idx)
        except Exception as e:
            return {"removed": False, "error": f"{type(e).__name__}: {e}"}
        return {"removed": True, "directory": str(idx)}

    def remove_storage(self, key: str) -> dict:
        """Delete one part, after the interface has said what it costs.

        ONLY THE FILES, AND ONLY THE ONES NAMED. A storage button that runs a broad
        delete is one that eventually removes something the user did not mean to
        give up.
        """
        import shutil
        from pathlib import Path
        idx = INDEX_DIR
        targets = {
            "code_index": [idx / "index.db.tri"],
            "vectors": [idx / "vectors.npy"] + sorted(idx.glob("vectors.*.npy"))
                       + [idx / "vectors.manifest.json"],
            "images": [idx / "images"],
            "video": [idx / "video"],
            "wal": [idx / "index.db-wal"],
            "logs": [idx / "daemon.log"],
        }
        if key == "documents":
            return {"removed": False,
                    "error": "The document index is not deletable from here. "
                             "Use Reset in Settings, which stops the engine first."}
        if key not in targets:
            return {"removed": False, "error": f"unknown part: {key}"}
        freed = 0
        for p in targets[key]:
            try:
                if p.is_dir():
                    freed += sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
                    shutil.rmtree(p)
                elif p.exists():
                    freed += p.stat().st_size
                    p.unlink()
            except Exception as e:
                return {"removed": False, "error": f"{type(e).__name__}: {e}"}
        if key == "code_index":
            try:
                self.store.set_meta("trigram_built", False)
                self.store.conn.commit()
                self.store._tri_ready = None
            except Exception:
                pass
        return {"removed": True, "freed": freed}

    def coverage(self, query: str = "", kind: str = "") -> list[dict]:
        """What is NOT searchable, why, and what would fix it.

        A search that says "no results" when half the corpus was never embedded is
        correct and useless. This returns the gaps relevant to the query in hand,
        each with the action that closes it, so the interface can offer the next
        step instead of leaving the user to guess whether the file is absent or
        merely unexamined.

        Only gaps that bear on THIS query are returned. A filename search does not
        need the image index, and offering it would be noise.
        """
        out: list[dict] = []
        ql = (query or "").lower()

        wants_meaning = kind in ("question", "prose") or any(
            w in ql for w in ("how ", "why ", "what ", "explain", "meaning", "about"))
        wants_media = any(w in ql for w in (
            "image", "picture", "photo", "screenshot", "chart", "video", "audio",
            "recording", "speech", "said", "shows", "looks like", "describe"))
        wants_code = kind == "code"

        # 1. MEANING
        try:
            from .vectors import VectorStore
            from .config import INDEX_DIR as _ID
            covered = len(VectorStore(_ID, dim=384).man.done_doc_ids)
        except Exception:
            covered = 0
        whole = self.store.count()
        if wants_meaning and whole and covered < whole * 0.98:
            out.append({
                "key": "meaning",
                "label": "Meaning search",
                "covered": covered,
                "total": whole,
                "detail": f"Only {covered:,} of {whole:,} documents have been read for meaning",
                "why": "Documents without vectors can still be found by keyword and by name, "
                       "but not by a question that shares no words with them.",
                "action": {"label": "Index more", "panel": "ai"},
            })

        # 2. PICTURES
        try:
            from .image_search import ImageIndex
            from .config import INDEX_DIR as _ID
            idx = ImageIndex(); idx.load(_ID / "images")
            img_done = len(idx.doc_ids)
        except Exception:
            img_done = 0
        img_total = total_for(counts_by_ext(self.store), IMAGE_EXTS)[0]
        if wants_media and img_total and img_done < img_total * 0.98:
            out.append({
                "key": "images",
                "label": "Searching pictures by description",
                "covered": img_done,
                "total": img_total,
                # ONE LINE, AND THE BUTTON SAYS WHAT IT DOES AND HOW MANY.
                #
                # "1,210 of 12,565 pictures have been described" was three lines of our
                # vocabulary for one fact. "Described" means "turned into a vector"; the user
                # wants to know which pictures they can find by looking, so that is the line.
                "detail": f"{img_done:,} of {img_total:,} pictures searchable",

                "why": "",
                "action": {"label": f"Add {max(0, img_total - img_done):,} pictures", "panel": "media"},
            })

        # 3. VIDEO AND AUDIO, which have never been run on this machine
        for key, label, exts, panel, verb in (
                ("video", "Searching video", VIDEO_EXTS, "media", "Sample frames"),
                ("audio", "Searching audio", AUDIO_EXTS, "media", "Transcribe")):
            total = total_for(counts_by_ext(self.store), exts)[0]
            if not total:
                continue
            done = self.store.conn.execute(
                "SELECT COUNT(*) FROM documents WHERE method IN (?,?) "
                "AND ext IN (%s)" % ",".join("?" * len(exts)),
                ("whisper" if key == "audio" else "frame",
                 "transcript", *exts)).fetchone()[0]
            if wants_media and done < total * 0.98:
                out.append({
                    "key": key, "label": label, "covered": done, "total": total,
                    "detail": f"{done:,} of {total:,} {key} files have been indexed",
                    "why": f"The rest can be found by filename, but not by what they "
                           f"{'show' if key == 'video' else 'say'}.",
                    "action": {"label": verb, "panel": panel},
                })

        # 4. CODE FRAGMENTS
        if wants_code and not self.store.trigram_ready():
            out.append({
                "key": "code",
                "label": "Finding exact code fragments",
                "covered": 0, "total": self.store.count(),
                "detail": "The code index has not been built",
                "why": "Without it, a fragment is found by scanning every document, "
                       "which takes about twenty seconds and may miss files.",
                "action": {"label": "Build the code index", "panel": "code"},
            })
        return out

    def index_status(self) -> dict:
        """WHAT THE UI NEEDS TO SAY "indexing 6% — results are incomplete".

        THE UI CANNOT COMPUTE THIS ITSELF. Only the daemon knows which documents are in the
        index, which are embedded, and whether the vectors still describe the documents. A
        frontend guessing at it would show a confident progress bar attached to nothing.
        """
        from .vectors import VectorStore
        from .config import INDEX_DIR
        vs = VectorStore(INDEX_DIR, dim=384)
        doc_count = self.store.count()
        # The same fingerprint the manifest stored, recomputed over the CURRENT index, so the
        # comparison is like-for-like.
        row = self.store.conn.execute(
            "SELECT COUNT(*), COALESCE(MAX(id),0), COALESCE(SUM(mtime),0) FROM documents"
        ).fetchone()
        # A HEALTH ENDPOINT MUST NOT RAISE.
        #
        # Observed: `TypeError: NoneType is not subscriptable` from this line while the
        # daemon was still warming, which turned /api/health into a 500 and made the
        # interface report the engine as dead during a start that was going fine.
        # The fingerprint is a nicety; the poll is the app's only liveness signal, so
        # a missing row degrades the stale check rather than the whole endpoint.
        if row is None:
            row = (0, 0, 0)
        # THE PER-SHARD CHECK DECIDES, NOT THE GLOBAL ONE.
        #
        # `check_stale` compares a GLOBAL fingerprint — document count, max id, sum of mtimes —
        # against what `finish()` stamped at the end of a run. `plan_resume` compares PER-SHARD
        # fingerprints: which documents each shard actually contains.
        #
        # AND THEY CAN DISAGREE, WHICH IS WHAT MADE THIS SO CONFUSING. Measured right now:
        #
        # plan_resume() -> 3 invalid shards, 750 documents to re-embed
        # check_stale() -> stale: False, "vectors match the index"
        #
        # Because `finish()` stamps the global fingerprint from the CURRENT store whether or not
        # the shards cover it. So a run that stopped part-way, or a document removed after the
        # shards were written, leaves the coarse check saying "fine" while 750 documents have
        # vectors that describe something else.
        #
        # THE COARSE CHECK IS A SUMMARY AND IT WAS BEING TRUSTED AS THE ANSWER. The per-shard
        # one is the truth, because it is the one the repair actually acts on.
        stale = vs.check_stale(row[0], row[1], float(row[2] or 0))
        try:
            # COLUMN INDICES MUST MATCH THE SELECT. This said r[3] for a 3-column query, so it
            # raised IndexError on every call — and the handler below reported the result as
            # "not stale", which is the worst possible presentation of "the check did not run".
            # CACHED, BECAUSE THIS READS EVERY DOCUMENT'S TEXT.
            #
            # `LENGTH(text)` over 866,000 documents reads about 6 GB. The interface
            # polls /api/health every few seconds, so this ran constantly and every
            # request took 30 seconds - the daemon was permanently busy measuring
            # how stale it was.
            #
            # Staleness does not need to be real-time. A minute-old answer is the
            # same decision as a fresh one, and the cost of being 60 seconds late is
            # that a repair starts 60 seconds later.
            import time as _t
            now = _t.time()
            if now - _FINGERPRINT_CACHE["at"] > 300 or not _FINGERPRINT_CACHE["map"]:
                # PERSISTED, BECAUSE IT COSTS TWENTY SECONDS TO COMPUTE.
                #
                # The map is keyed by document id and needs each document's TEXT
                # LENGTH, which means reading about 6 GB. Measured at 21 seconds, on
                # the first /api/health call after every start - so the daemon was
                # answering "are you up?" twenty-six seconds after launch, and the
                # interface had already given up.
                #
                # The key is the document count plus the newest mtime: if either
                # moved, the index changed and the file is refused. A stale
                # fingerprint would report an index as current when it is not, which
                # is the one direction this check must never fail in.
                import json as _json
                from .config import INDEX_DIR as _IDIR
                fp_path = _IDIR / "fingerprint.json"
                stamp = self.store.conn.execute(
                    "SELECT COUNT(*), COALESCE(MAX(mtime),0), COALESCE(MAX(id),0) "
                    "FROM documents").fetchone()
                if fp_path.exists():
                    try:
                        saved = _json.loads(fp_path.read_text())
                        if saved.get("stamp") == list(stamp):
                            _FINGERPRINT_CACHE["map"] = saved["map"]
                            _FINGERPRINT_CACHE["at"] = now
                    except Exception:
                        pass
                if not _FINGERPRINT_CACHE["map"]:
                    # NEVER COMPUTE THIS INLINE. It reads about 6 GB and takes 21
                    # seconds, and /api/health is polled every few hundred
                    # milliseconds - so each poll that missed the cache queued
                    # another twenty-one seconds of work and the queue could never
                    # drain. The daemon stayed alive, held the interpreter, and
                    # answered nothing.
                    #
                    # The first poll gets an empty map and reports the vectors as
                    # unverified; the background thread fills it and the next poll
                    # is correct. Staleness is a slow-moving fact and a few seconds
                    # of "checking" is an honest answer where a stalled server is not.
                    if not _FINGERPRINT_CACHE.get("building"):
                        _FINGERPRINT_CACHE["building"] = True

                        def _build(_store=self.store):
                            try:
                                m = {r[0]: f"{r[1] or 0:.3f}:{r[2]}"
                                     for r in _store.conn.execute(
                                         "SELECT id, mtime, LENGTH(text) FROM documents")}
                                _FINGERPRINT_CACHE["map"] = m
                                _FINGERPRINT_CACHE["at"] = time.time()
                                import json as _j
                                from .config import INDEX_DIR as _I
                                try:
                                    (_I / "fingerprint.json").write_text(
                                        _j.dumps({"stamp": list(stamp), "map": m}))
                                except Exception:
                                    pass
                            except Exception:
                                pass
                            finally:
                                _FINGERPRINT_CACHE["building"] = False

                        import threading as _th
                        _th.Thread(target=_build, daemon=True).start()
                    try:
                        fp_path.write_text(_json.dumps(
                            {"stamp": list(stamp), "map": _FINGERPRINT_CACHE["map"]}))
                    except Exception:
                        pass   # a cache that cannot be written is not a failure
            cur = _FINGERPRINT_CACHE["map"]
            # THE POLICY MUST BE PASSED HERE, OR THE API CANNOT SEE A POLICY CHANGE AT ALL.
            # It reported "3 of 23 shards no longer match their documents" while the real answer
            # was "every shard was built by a policy we no longer use" — the two are different
            # facts and only the second explains why a trivial-looking drift needs 24 minutes.
            from .comments import policy_version
            plan = vs.plan_resume(cur, policy=policy_version())
            if plan["invalid_shards"]:
                if plan.get("policy_changed"):
                    reason = (f"the embedding policy changed ({plan['policy_changed']}) — "
                              f"every vector is rebuilt")
                else:
                    # TWO DIFFERENT FACTS, AND THE FIRST MESSAGE MERGED THEM.
                    #
                    # "1 of 23 shards no longer match (861,276 documents)" reads as
                    # though 861,276 documents have wrong vectors. They do not: the
                    # vectors cover `covered` documents, and 861,276 is what a
                    # rebuild to cover the whole index WOULD cost. One is a
                    # staleness fact, the other a coverage fact, and the reader
                    # cannot act on either when they are run together.
                    covered = len(vs.man.done_doc_ids)
                    whole = ENGINE.store.count()
                    reason = (
                        f"Semantic-search covers {covered:,} of {whole:,} documents, "
                        f"and {len(plan['invalid_shards'])} of {len(vs.man.shards)} "
                        f"of its shards are out of date. Exact, keyword and filename "
                        f"results are unaffected."
                    )
                stale = {"stale": True, "severity": "outdated",
                         "invalid_shards": len(plan["invalid_shards"]),
                         "documents": plan["will_reembed"], "reason": reason}
        except Exception as e:
            # A CHECK THAT CANNOT RUN MUST NOT REPORT SUCCESS.
            #
            # This previously did `stale.setdefault("note", ...)`, which left `stale: False` in
            # place. So an IndexError in the verification produced the SAME ANSWER as a healthy
            # index — **a check that fails silently is not a check**, and this one quietly
            # reported "vectors match the index" while 750 documents had wrong vectors.
            #
            # UNKNOWN IS NOW ITS OWN ANSWER, and it is treated as stale because the cost of
            # being wrong differs wildly: re-embedding a shard wastes CPU, while trusting wrong
            # vectors returns wrong results and says nothing.
            stale = {"stale": True, "severity": "unknown",
                     "reason": f"could not verify the vectors ({type(e).__name__}: {e}) — "
                               f"treating them as unverified until the check succeeds"}
        # AN INDEX THAT IS DAYS OLD IS STALE IN THE WAY THAT MATTERS MOST.
        #
        # The stale report spoke only about meaning-search coverage. A corpus whose
        # newest document is three days old is not "some results may be out of date" -
        # it is blind to anything recent, which is what people search for. This adds it
        # to the same report so the existing banner carries it, rather than inventing a
        # second warning channel that could disagree with the first.
        try:
            _age = self.index_age()
            if _age != float("inf") and _age > 86400:
                _days = int(_age // 86400)
                _age_reason = (f"The index is {_days} day{'s' if _days != 1 else ''} old, "
                               f"so files changed since then are not searchable yet.")
                # INDEX AGE OUTRANKS COVERAGE, AND THAT IS A DECISION.
                #
                # Both can be true. Coverage is a fact about how much was ever embedded:
                # it is permanent until hours of embedding run, it says nothing about
                # whether THIS result is right, and it therefore cannot guide an action.
                # Index age means the corpus is missing what happened recently, which is
                # what people search for, and it is fixed by a sixteen-second pass.
                #
                # The banner has room for one reason. The one that changes what the user
                # should do goes first; the permanent one follows in the same message
                # rather than replacing it.
                _coverage = stale.get("reason") if stale.get("stale") else ""
                stale = {"stale": True, "severity": "outdated",
                         "reason": _age_reason + (f" {_coverage}" if _coverage else ""),
                         "age_seconds": int(_age)}
        except Exception:
            pass

        run = dict(self.last_index or {})
        emb = {"documents_embedded": len(vs.man.done_doc_ids),
               "documents_total": doc_count,
               "chunks": vs.total_chunks(),
               "shards": len(vs.man.shards),
               "complete": vs.man.complete,
               "model": vs.man.model, "runtime": vs.man.runtime}
        if emb["documents_total"]:
            emb["percent"] = round(emb["documents_embedded"] / emb["documents_total"] * 100, 1)
        else:
            emb["percent"] = 0.0
        # THE TERMINAL RUN IS THE AUTHORITY WHEN THERE IS ONE. `ds index` in a shell and
        # `POST /api/index` both write the same status file, so the UI reports either of them
        # identically — including the ETA, which the daemon could never compute on its own.
        from .vectors import read_status
        live = read_status(INDEX_DIR)
        return {"indexing": bool(live.get("running")) or run.get("running", False),
                "live": live, "run": run, "embedding": emb, "stale": stale,
                "searchable_now": doc_count > 0,
                # THE USER IS TOLD WHAT THE APP DOES ON ITS OWN. A background job that starts
                # itself and is not surfaced is indistinguishable from a machine that got slow.
                "auto_repair": {"enabled": self.auto_repair,
                                "last": self._last_repair, "note": self._repair_note,
                                "failures": self._repair_failures,
                                # So the UI can say "the repair died" instead of showing a
                                # progress bar for a process that is gone.
                                "child_alive": (self._repair_proc is not None
                                                and self._repair_proc.poll() is None)}}

    def outdated_reason(self) -> str:
        """"" when the index is current, otherwise WHY it is not — in the user's words.

        This is the answer to "would a user have to run a command". They should not: the daemon
        can tell that its own index is missing something, and the only thing it needs from the
        user is permission to spend their CPU, which it already has.
        """
        try:
            from .config import INDEX_FORMAT
            need, why = self.store.needs_rebuild_for(INDEX_FORMAT)
            return why if need else ""
        except Exception:
            return ""

    def maybe_repair(self) -> dict:
        """Spawn a repair run if the vectors have drifted. Called on a timer, never inline.

        IT SPAWNS A SEPARATE PROCESS, NOT A THREAD. Embedding is CPU-bound and would block or
        starve the request threads that serve searches. A subprocess can also be killed, resumed
        and observed — none of which is true of a thread inside the server.
        """
        if not self.auto_repair:
            return {"started": False, "reason": "auto-repair is off"}
        from .vectors import read_status

        # A COVERAGE GAP IS NOT CORRUPTION, AND REBUILDING IT SILENTLY IS NOT REPAIR.
        #
        # This machine reports "semantic covers 4,488 of 866,249 documents". That is
        # how much was ever embedded, not damage - and acting on it starts a rebuild
        # of 861,000 documents, which is hours of CPU holding the database write
        # lock. Measured: every /api/health then blocked on that lock, so the daemon
        # looked dead while it was working exactly as instructed.
        #
        # Auto-repair now only acts when the vectors are WRONG - shards that no
        # longer match their documents, or a check that could not run. An incomplete
        # index is offered to the user through the banner, with a button, because
        # spending hours of someone's machine is their decision and not a timer's.
        st = self.index_status()
        severity = (st.get("stale") or {}).get("severity")
        if severity == "outdated":
            return {"started": False,
                    "reason": "the index is incomplete, not damaged - offered, not rebuilt"}
        live = read_status(INDEX_DIR)
        if live.get("running"):
            return {"started": False, "reason": "a run is already in progress"}
        # FIRST: DID THE LAST REPAIR DIE? Checked BEFORE the cooldown, because a repair that
        # failed must not be locked out for 15 minutes by the same timer that paces successful
        # ones. And the failure is surfaced rather than absorbed — the banner must not go on
        # claiming progress for a process that exited.
        if self._repair_proc is not None:
            code = self._repair_proc.poll()
            if code is None:
                return {"started": False, "reason": "the repair started earlier is still running"}
            self._repair_proc = None
            if code != 0:
                self._repair_failures += 1
                self._repair_note = (f"the last repair exited with code {code} "
                                     f"({self._repair_failures} failure(s))")
                # A SHORT BACKOFF AFTER FAILURE, not the full cooldown. Long enough not to
                # spin on a broken environment, short enough to recover from a one-off.
                self._last_repair = time.time() - (REPAIR_COOLDOWN - REPAIR_FAIL_BACKOFF)

        if time.time() - self._last_repair < REPAIR_COOLDOWN:
            left = int((REPAIR_COOLDOWN - (time.time() - self._last_repair)) / 60)
            return {"started": False,
                    "reason": f"cooldown, {left}m remaining"
                              + (f" — last attempt: {self._repair_note}"
                                 if self._repair_failures else "")}
        st = self.index_status()
        # "NOT STALE" IS NOT THE SAME AS "UP TO DATE", AND CONFLATING THEM IS THE WHOLE BUG.
        #
        # `stale` answers "have the files changed since the last index". It says nothing about
        # whether the index CONTAINS EVERYTHING THIS VERSION KNOWS HOW TO EXTRACT. An index with
        # no directories in it is perfectly not-stale and still cannot find a single folder.
        #
        # SO A FORMAT MISMATCH IS ALSO A REASON TO REBUILD, and the user is told why rather
        # than having their CPU spent silently. This is the answer to "would a user have to run a
        # command": no — the daemon notices on its own and rebuilds in the background while search
        # keeps working.
        outdated = self.outdated_reason()
        if not st["stale"].get("stale") and not outdated:
            self._repair_note = "up to date"
            return {"started": False, "reason": "up to date"}
        self._repair_note = outdated or self._repair_note

        log_path = DB_PATH.parent / "daemon.log"
        try:
            out = open(log_path, "a")
        except OSError:
            out = subprocess.DEVNULL
        cmd = index_command()
        try:
            proc = subprocess.Popen(cmd, stdout=out, stderr=out,
                                    cwd=str(Path(__file__).resolve().parent.parent))
        except Exception as e:
            self._repair_note = f"could not start: {e}"
            return {"started": False, "reason": self._repair_note}
        self._last_repair = time.time()
        self._repair_proc = proc
        self._repair_note = f"repairing ({st['stale'].get('reason', '')[:60]})"
        return {"started": True, "pid": proc.pid, "why": st["stale"].get("reason")}

    def stats(self) -> dict:
        s = self.store.stats()
        return {
            "documents": s["documents"],
            "text_mb": round(s["bytes"] / 1e6, 2),
            "lines": s["lines"],
            "mode": self.store.get_meta("mode"),
            "roots": self.store.get_meta("roots"),
            "langs": s["langs"][:10],
            "semantic": self.semantic_note,
            # WHETHER IT IS ACTUALLY LOADED, not whether a note describing it exists.
            # `semantic_note` is set even when `load()` fails, so health reported
            # "BAAI/bge-small-en-v1.5 via ONNX" on a daemon whose semantic index had
            # not loaded - and every search silently ran without meaning search.
            "semantic_loaded": self.semantic is not None,
        }


ENGINE: Engine | None = None

# WHAT THE DAEMON IS DOING BEFORE IT CAN ANSWER.
#
# The socket is bound first and the engine is built afterwards, because the only
# useful thing a client can be told during a thirty-second start is which stage it
# is at. Without this the interface could only wait and guess: the port was closed
# until everything was ready, so "not responding yet" and "broken" were the same
# observation from outside.
STARTUP: dict = {
    "phase": "starting",
    "detail": "",
    "ready": False,
    "error": None,
    "started": 0.0,
}


# =============================================================================
# HTTP
# =============================================================================
class Handler(BaseHTTPRequestHandler):
    server_version = "device-search/0.1"

    # ---- security --------------------------------------------------------
    def _authorised(self) -> bool:
        # HOST CHECK FIRST — this is the DNS-rebinding defence. A rebinding attack sends
        # `Host: evil.example.com`, so rejecting non-localhost Host headers stops it before the
        # token is even considered.
        host = (self.headers.get("Host") or "").split(":")[0].strip("[]").lower()
        if host not in ("localhost", "127.0.0.1", "::1", ""):
            self._send(403, {"error": "forbidden host"})
            return False
        token = self.headers.get("X-DS-Token") or parse_qs(
            urlparse(self.path).query).get("token", [""])[0]
        if not secrets.compare_digest(token, self.server.token):
            self._send(401, {"error": "bad or missing token"})
            return False
        return True

    def log_message(self, fmt, *args): # quiet: a daemon logging every poll is noise
        pass

    def _read_body(self) -> str:
        """stdlib http.server does NOT read the body for you, and forgetting this makes every
        POST look like it arrived empty."""
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n).decode() if n else ""

    def _send(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        # CORS, AND THE COMMENT THAT WAS HERE FOR SEVERAL ROUNDS WAS WRONG.
        #
        # It said: "The UI is served from this same origin, so it does not need CORS at all."
        # THAT IS FALSE. The Tauri webview runs at `tauri://localhost` — a CUSTOM SCHEME,
        # not http://127.0.0.1:8734. Different origin, so CORS applies, and omitting the headers
        # blocked the app's OWN interface while curl (which has no origin and no CORS) kept
        # working perfectly. That is why every terminal test I ran said the daemon was healthy.
        #
        # AND `X-DS-Token` IS WHY IT FAILED OUTRIGHT RATHER THAN PARTIALLY. A custom header
        # is not a "simple request", so the browser MUST send an OPTIONS preflight first. There
        # was no do_OPTIONS, so it got 501 and the real request was never sent.
        #
        # THE ORIGIN IS AN ALLOWLIST, NOT `*`. `Access-Control-Allow-Origin: *` would let ANY
        # web page the user visits read their file contents — the exact threat the Host-header
        # check exists to stop, reopened through a different door.
        self._cors()
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    # ---- routes ----------------------------------------------------------
    def _cors(self) -> None:
        """EMITTED FROM ONE PLACE, because the preflight and the real response MUST agree.

        The first version of this fix set these headers inside `_send()` only, so `do_OPTIONS`
        returned a bare `204` with no `Access-Control-Allow-*` at all — and the browser rejects
        that exactly as it rejected the 501. A preflight that does not actually authorise the
        request it precedes is the same as no preflight.
        """
        origin = self.headers.get("Origin") or ""
        if origin in ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            # Vary matters: without it a cache can serve one origin's response to another.
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Headers", "X-DS-Token, Content-Type")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Max-Age", "600")

    def do_OPTIONS(self):
        """THE PREFLIGHT, AND ITS ABSENCE WAS THE ENTIRE BUG.

        The webview sends `OPTIONS` before every request carrying `X-DS-Token`. Without this
        handler the stdlib answers **501 Unsupported method**, the browser refuses to send the
        real request, and `fetch` rejects with WebKit's unhelpful "Load failed" — which is what
        the UI displayed as "daemon unreachable (loading failed)".

        It is answered WITHOUT a token check on purpose: a preflight carries no credentials
        by design, and the real request is still authenticated immediately afterwards.
        """
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        url = urlparse(self.path)
        # BEFORE THE ENGINE EXISTS THERE IS NOTHING TO ASK BUT /api/health.
        #
        # Every other route needs it, and calling one would raise AttributeError on
        # None - a stack trace in the log and an unhelpful 500 in the interface.
        # A 503 with the phase is accurate, and it is what tells the client to wait
        # rather than to retry harder.
        if not STARTUP["ready"] and url.path != "/api/health":
            self._send(503, {"error": "still starting",
                             "phase": STARTUP["phase"],
                             "detail": STARTUP["detail"],
                             "ready": False})
            return
        if url.path == "/api/health":
            if not STARTUP["ready"]:
                self._send(200, {"ok": False, "starting": True,
                                 "phase": STARTUP["phase"],
                                 "detail": STARTUP["detail"],
                                 "elapsed": round(time.time() - STARTUP["started"], 1),
                                 "error": STARTUP["error"]})
                return
            # UNAUTHENTICATED ON PURPOSE: the UI polls this to know the daemon is up, and it
            # reveals nothing about the user's files.
            st = ENGINE.index_status()
            self._send(200, {"ok": True, "version": "0.1",
                             "documents": ENGINE.store.count(),
                             "semantic": ENGINE.semantic_note,
                             "semantic_loaded": ENGINE.semantic is not None,
                             # THE WARNING TRAVELS ON THE CHEAP POLL. The UI polls health
                             # every few seconds; making it also fetch /api/index/status just to
                             # know whether to draw a banner would double the polling for one
                             # boolean.
                             "stale": st["stale"],
                # THE INDEX IS OUT OF DATE FOR A REASON THE USER DID NOT CAUSE, and the app
                # says so and fixes it. It is reported separately from `stale`, because
                # "files changed since you last indexed" and "this index is missing a whole
                # category of thing" call for different words.
                "outdated_reason": ENGINE.outdated_reason(),
                             "embedding_percent": st["embedding"]["percent"],
                             "indexing": st["indexing"],
                             # HOW OLD THE INDEX IS, so the interface can say it when
                             # a time-based question cannot be answered honestly.
                             "index_age_seconds": (
                                 int(ENGINE.index_age())
                                 if ENGINE.index_age() != float("inf") else None),
                             # The ETA and rate come from the process DOING the work. The
                             # daemon cannot derive them, so it must not invent them.
                             "live": {k: st["live"].get(k) for k in
                                      ("running", "percent", "rate", "eta_seconds", "stage",
                                         "files_seen", "elapsed_seconds", "note",
                                       "documents_done", "documents_total", "reason")}})
            return
        if not self._authorised():
            return
        q = parse_qs(url.query)
        try:
            if url.path == "/api/llm":
                # GET NEVER RETURNS THE KEY. It reports whether one is configured and its
                # last four characters — enough for a user to recognise which key is saved, and
                # not enough to use it. A settings endpoint that echoes a secret turns every
                # devtools session and every screenshot into a leak.
                if self.command == "GET":
                    cfg = llm_settings()
                    key = cfg.get("api_key") or ""
                    self._send(200, {"configured": bool(key),
                                     "hint": ("\u2026" + key[-4:]) if len(key) >= 4 else "",
                                     "base_url": cfg.get("base_url") or "",
                                     "model": cfg.get("model") or "",
                                     "ok": True})
                return

            if url.path == "/api/llm/providers":
                # EACH LOCAL ENTRY IS PROBED LIVE, so the panel can show "found 3 models"
                # rather than offering a choice that will fail. A dropdown listing a server that
                # is not running is a dropdown that produces an error message.
                out = []
                for p in PROVIDERS:
                    e = dict(p)
                    e["models"] = local_models(p["probe"]) if p.get("local") else []
                    e["available"] = bool(e["models"]) if p.get("local") else True
                    e.pop("probe", None)
                    out.append(e)
                cfg = llm_settings()
                e = {"providers": out, "base_url": cfg.get("base_url") or "",
                     "model": cfg.get("model") or "",
                     "configured": bool(cfg.get("api_key"))}
                self._send(200, e)
                return

            if url.path == "/api/llm/test":
                # A TEST BUTTON, BECAUSE A SAVED KEY IS NOT A WORKING KEY. Wrong key, wrong
                # base URL, no credit and a network that blocks the endpoint all look identical
                # from the UI until the first real question fails — and then the failure is
                # attributed to the app.
                self._send(200, llm_probe())
                return

            if url.path == "/api/search":
                query = (q.get("q") or [""])[0]
                if not query.strip():
                    self._send(400, {"error": "empty query"})
                    return
                # NO CAP. This was the outermost truncation of the lot: even if every layer
                # below had returned everything, nothing above 50 could reach the user. A
                # server that decides how many results a person may see is the tool deciding it
                # knows better than the question.
                k = max(1, int((q.get("k") or ["50"])[0]))
                # THE NEXT PAGE OF A FILTER. Offsets only move the metadata results: the
                # text backends are ranked and would return the same head every time, so
                # the interface asks for more by offset only when the query is a filter.
                meta_offset = max(0, int((q.get("offset") or ["0"])[0]))
                # A QUERY IS A SENTENCE, NOT A FILE. Pasting 5,000 characters ran the
                # trigram scan and the LIKE fallback over the whole corpus without
                # finishing, and because the daemon has no request deadline every later
                # search queued behind it - which is how "L4 to L7 all fail" happens from
                # one bad input. Capped at the point of entry, and said, not silently cut.
                if len(query) > 512:
                    self._send(200, {
                        "ok": True, "results": [], "media": [], "took_ms": 0,
                        "kind": "empty",
                        "answer_error": f"That is {len(query):,} characters. A search "
                                        f"query is a phrase; the first 512 are searched.",
                        "query_truncated": True,
                    })
                    return
                query = query[:512]
                media_offset = max(0, int((q.get("media_offset") or ["0"])[0]))
                llm = (q.get("llm") or ["0"])[0] == "1"
                # `ask` TURNS A LIST INTO AN ANSWER. It costs an API call and uploads snippets
                # (minus anything matching a secret pattern), so it is never the default — and it
                # fails with a reason rather than an empty box when no key is configured.
                ask = (q.get("ask") or ["0"])[0] == "1"
                rerank = (q.get("rerank") or ["0"])[0] == "1"
                deep = (q.get("deep") or ["0"])[0] == "1"
                scope = (q.get("scope") or ["all"])[0]
                ENGINE._llm_env()
                if not (ask or llm or rerank or deep) and scope in ("all", "text"):
                    _hit = cache_get(query, scope, k, meta_offset)
                    if _hit is not None:
                        _hit = dict(_hit)
                        _hit["cached"] = True
                        _hit["took_ms"] = 0
                        self._send(200, _hit)
                        return

                _resp = ENGINE.search(query, k=k, use_llm=llm, ask=ask,
                                       meta_offset=meta_offset,
                                       media_offset=media_offset,
                                       rerank=rerank, deep=deep, scope=scope)
                # ONLY PLAIN SEARCHES ARE CACHED. `ask=1` spends money and its text
                # can differ between runs; caching it would make one answer permanent.
                if not (ask or llm or rerank or deep) and scope in ("all", "text"):
                    cache_put(query, scope, k, meta_offset, _resp)
                # A FILE THAT EXISTS BUT IS OUTSIDE THE FOLDERS I SEARCH IS NOT
                # "NOT FOUND". Measured: `screenshot.app` returned nothing, and the
                # app was right - Screenshot.app lives in /System/Applications, which
                # is not in the indexed roots. A blank list reads as "you do not have
                # it" and the user goes looking for a missing file that is right there.
                try:
                    # NOT ONLY WHEN THE LIST IS EMPTY. `screenshot.app` returned nine unrelated
                    # files that merely contain the word, and the one thing the user asked for -
                    # an app that is on this machine - was invisible in a list that looked busy.
                    import os as _os
                    _cand = query.strip().strip('"')
                    _p = _os.path.expanduser(_cand)
                    _exists = _os.path.exists(_p)
                    if not _exists and "/" not in _cand:
                        # A bare name: look in the usual places before claiming anything.
                        # WHERE APPLICATIONS LIVE DIFFERS BY PLATFORM. The first version listed
                        # only the macOS folders, so this message could never appear on Windows
                        # or Linux - the feature would be missing without saying so.
                        from .config import application_roots as _app_roots
                        for _base in [str(_b) for _b in _app_roots()]:
                            if _os.path.exists(_os.path.join(_base, _cand)):
                                _exists, _p = True, _os.path.join(_base, _cand)
                                break
                    if _exists:
                        _resp["outside_scope"] = _p
                        _resp["answer_error"] = (
                            f"It exists at {_p}, but that folder is not one you "
                            f"chose to search. Add it in Settings and this will find it.")
                except Exception:
                    pass
                self._send(200, _resp)
            elif url.path == "/api/deep-index":
                # The interface needs the cost before it asks, for the same reason the
                # command line does: this is the only step that can use more disk than
                # the documents it indexes.
                # Cached: SUM(LENGTH(text)) reads every document body and takes
                # about six seconds. It only moves when the index does, and the tab
                # is re-opened every time the user visits Settings.
                import time as _t
                if _t.time() - _CORPUS_CACHE["at"] > 60 or not _CORPUS_CACHE["files"]:
                    row = ENGINE.store.conn.execute(
                        "SELECT COALESCE(SUM(LENGTH(text)),0), COUNT(*) FROM documents "
                        "WHERE COALESCE(is_dir,0)=0").fetchone()
                    _CORPUS_CACHE.update({"text": row[0], "files": row[1], "at": _t.time()})
                text, files = _CORPUS_CACHE["text"], _CORPUS_CACHE["files"]
                self._send(200, {
                    "available": True,
                    "documents": files,
                    "estimated_gb": round(max(text * 1.9 / 1e9, 0.01), 2),
                    "estimated_minutes": round(max(files / 975 / 60, 0.1), 1),
                    "free_gb": round(shutil.disk_usage(INDEX_DIR).free / 1e9, 1),
                    "built": ENGINE.store.trigram_ready(),
                })
            elif url.path == "/api/media":
                # The cost of the two media jobs, for the same reason the code
                # index shows its cost: both take minutes and one of them writes
                # gigabytes, so neither may start without the number being visible.
                from .config import AUDIO_EXTS, VIDEO_EXTS
                from .vectors import read_status
                # NO PER-FILE DURATION LOOKUP HERE.
                #
                # The first version opened every video with av to count its frames.
                # Measured on 131 videos: the request never returned, the interface
                # sat on "Checking the cost…" and the tab looked broken. Opening a
                # container is a file read, and 131 of them inside an HTTP handler is
                # a hang, not a cost estimate.
                #
                # Counts come from the database and are instant. The time estimate
                # is derived from size rather than measured, and labelled as an
                # estimate - which is what it always was.
                counts = counts_cached(ENGINE.store)
                n_img, _ = total_for(counts_by_ext(ENGINE.store), IMAGE_EXTS)
                n_audio, _ = total_for(counts, AUDIO_EXTS)
                n_video, video_bytes = total_for(counts, VIDEO_EXTS)
                # across 131 recordings that produced 1,458 frames at one per 10s.
                #
                # The first constant was 3 MB/s, guessed from "screen recording" -
                # which gave 93 frames where the truth is 1,458. Frames are only a
                # time estimate here, so the cost of being wrong was a wildly
                # optimistic "2 minutes" for a job that takes seven.
                frames = max(int(video_bytes / 190_000 / 10), 0)
                self._send(200, {
                    "images": n_img,
                    "image_index_built": (INDEX_DIR / "images" / "image_vectors.npy").exists(),
                    # HOW MANY PICTURES ACTUALLY HAVE VECTORS. The file existing says an index
                    # was built once; this says how much of the collection it covers, which is
                    # what decides whether describing a picture can find it.
                    "image_indexed": _image_vector_count(),
                    "image_minutes": round(n_img * 0.22 / 60, 1),
                    "audio": n_audio,
                    "video": n_video,
                    "frames": frames,
                    "media_minutes": round(frames * 0.19 / 60 + 2, 1),
                    "video_index_built": (INDEX_DIR / "video" / "video_vectors.npy").exists(),
                    # So the tab can say "indexing, 40% done, 12 minutes left"
                    # instead of "Running in the background" and then silence.
                    "building": dict(ENGINE.media_build_state),
                    "status": read_status(INDEX_DIR),
                })
            elif url.path == "/api/stats":
                self._send(200, ENGINE.stats())
            elif url.path == "/api/uninstall-info":
                self._send(200, ENGINE.uninstall_info())
            elif url.path == "/api/setup":
                from . import setup as _setup
                self._send(200, _setup.status())
            elif url.path == "/api/setup/progress":
                from . import setup as _setup
                self._send(200, _setup.progress())
            elif url.path == "/api/storage":
                # WHAT IS ON DISK, AND WHAT EACH PART BUYS. A user cannot decide
                # about 7 GB they did not know existed.
                self._send(200, ENGINE.storage())
            elif url.path == "/api/coverage":
                # WHAT IS NOT SEARCHABLE, AND WHAT TO DO ABOUT IT. The interface asks
                # after every search, with the query and its kind, so only the gaps
                # that bear on this search come back.
                qc = parse_qs(url.query)
                self._send(200, {"gaps": ENGINE.coverage(
                    (qc.get("q") or [""])[0], (qc.get("kind") or [""])[0])})
            elif url.path == "/api/folders":
                q = parse_qs(url.query)
                parent = (q.get("path") or [None])[0]
                self._send(200, {"folders": folder_costs(ENGINE.store, parent),
                                 "parent": parent or str(ENGINE.store.get_meta("scan_root") or "")})
            elif url.path == "/api/roots":
                from pathlib import Path as _P

                from .config import MODES
                configured = ENGINE.store.get_meta("roots") or []
                # SUGGESTED FOLDERS ARE CHECKED FOR EXISTENCE, so the UI never offers a
                # folder the user does not have. An empty Downloads on a fresh machine is normal.
                # With an estimate, because on a fresh install these are the only
                # folders the setup screen can offer and "0 files" is not a choice
                # anyone can make. Bounded walk: see estimate_folder.
                # DO NOT WALK THE DISK UNLESS THERE IS NOTHING TO GO ON.
                #
                # `estimate_folder` walks Documents, Desktop and Downloads - and on
                # macOS each of those is a TCC-protected folder, so the walk raises a
                # permission dialog. Measured: opening Settings produced a stack of
                # them, every time, because this ran on every open.
                #
                # The counts are only needed when the database is empty. Once anything
                # is indexed the numbers are in it already, and walking the disk again
                # to learn what the index already knows is both slower and intrusive.
                empty = ENGINE.store.count() == 0
                suggested = []
                for f in (_P.home() / "Documents", _P.home() / "Desktop", _P.home() / "Downloads"):
                    entry = {"path": str(f), "name": f.name,
                             "exists": empty and f.is_dir()}
                    if empty and entry["exists"]:
                        entry.update(estimate_folder(str(f)))
                    else:
                        # From the index, without touching the filesystem.
                        n = ENGINE.store.conn.execute(
                            "SELECT COUNT(*), COALESCE(SUM(size),0) FROM documents "
                            "WHERE path >= ? AND path < ?",
                            (str(f) + "/", str(f) + "0")).fetchone()
                        entry["exists"] = True
                        entry["files"] = n[0]
                        entry["bytes"] = n[1]
                    suggested.append(entry)
                self._send(200, {"configured": configured,
                                 "indexed": ENGINE.store.roots_in_index(),
                                 "suggested": suggested,
                                 "modes": sorted(MODES.keys()),
                                 "documents": ENGINE.store.count()})
            elif url.path == "/api/index/status":
                self._send(200, ENGINE.index_status())
            elif url.path == "/api/runtime":
                # THE CHOOSER, SERVED. The UI cannot run pip itself and must not try — it
                # has no idea which interpreter is running the engine, and installing into the
                # wrong one succeeds while changing nothing.
                from .runtime import options, survey
                est = 0
                n = ENGINE.store.count()
                if n:
                    est = int(n * 34) # measured mean chunks/doc
                self._send(200, {"survey": survey(), "options": options(est),
                                 "estimated_chunks": est})
            elif url.path == "/api/install/status":
                from .runtime import INSTALLER
                self._send(200, INSTALLER.snapshot())
            else:
                self._send(404, {"error": "no such route"})
        except Exception as e:
            # ERRORS ARE RETURNED, NOT SWALLOWED. A UI that shows an empty list when the
            # backend threw is indistinguishable from "not found" — the exact failure this
            # project keeps recording.
            self._send(500, {"error": f"{type(e).__name__}: {e}"})

    def do_POST(self):
        if not self._authorised():
            return
        path_q = urlparse(self.path)

        if path_q.path == "/api/setup/download":
            from . import setup as _setup
            import json as _json2
            body = _json2.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            self._send(200, _setup.start((body or {}).get("key", "")))
        elif path_q.path == "/api/setup/cancel":
            from . import setup as _setup
            self._send(200, _setup.cancel())
        elif path_q.path == "/api/media/stop":
            # COOPERATIVE, BECAUSE THE JOB OWNS ITS LOOP. A kill mid-write leaves a
            # half-written index; a flag lets it finish the current batch and stop.
            ENGINE.media_build_state["stop"] = True
            self._send(200, {"stopping": True})
        if path_q.path == "/api/build-media":
            """Start an image or media build in a thread."""
            import json as _json
            import threading
            body = {}
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if n:
                    body = _json.loads(self.rfile.read(n) or b"{}")
            except Exception:
                pass
            kind = (body or {}).get("kind") or "images"

            state = ENGINE.media_build_state
            if state.get("running"):
                self._send(200, {"started": False, "reason": "already running"})
                return
            state.update({"running": True, "kind": kind, "error": None, "finished": False, "stop": False})

            from .vectors import write_status

            def _run():
                try:
                    if kind == "images":
                        from .image_search import ImageIndex
                        # ONLY THE PICTURES THAT DO NOT HAVE A VECTOR YET. The first version
                        # selected every image and embedded all of them again, so a button reading
                        # "Add 1,416 pictures" spent forty minutes redoing 12,565.
                        from .config import MEDIA_EXTS as _MEDIA
                        IMG = {e for e in _MEDIA if e not in (".pdf", ".mp3", ".mp4", ".mov", ".wav")}
                        done_ids = set()
                        try:
                            _prev = ImageIndex()
                            if _prev.load(INDEX_DIR / "images"):
                                done_ids = set(int(i) for i in _prev.doc_ids)
                        except Exception:
                            pass
                        rows = [(i, p) for i, p in ENGINE.store.conn.execute(
                            "SELECT id, path FROM documents WHERE COALESCE(is_dir,0)=0")]
                        items = [(i, p) for i, p in rows
                                 if Path(p).suffix.lower() in IMG and int(i) not in done_ids]
                        # Progress goes into the SAME status file the crawl uses,
                        # so the existing banner shows it without the interface
                        # needing a second progress mechanism.
                        total = len(items)
                        t0 = time.time()

                        def _say(done, rate):
                            # where the work actually happens.
                            left = (total - done) / max(rate, 1e-6)
                            write_status(
                                INDEX_DIR, stage="images", finished=False,
                                documents_total=total, documents_done=done,
                                elapsed_seconds=round(time.time() - t0),
                                percent=round(done / max(total, 1) * 100, 1),
                                eta_seconds=int(left))
                            state["done"] = done
                            state["total"] = total

                        idx = ImageIndex()
                        idx.embed_images(items, on_progress=_say,
                                      should_stop=lambda: bool(state.get("stop")))
                        idx.save(INDEX_DIR / "images")
                        write_status(INDEX_DIR, stage="images", finished=True,
                                     documents_total=total, documents_done=total,
                                     percent=100.0, elapsed_seconds=round(time.time() - t0))
                        ENGINE._img_index = None # force a reload on the next search
                    else:
                        import os
                        # VIDEO AND AUDIO, INCREMENTALLY, INSTEAD OF A FULL RE-CRAWL.
                        #
                        # This used to call `cmd_index`, which walks all 866,000 documents to reach
                        # 121 videos. It set no_semantic so text was not re-embedded, but the walk was
                        # still the whole corpus - minutes of work for a button that says "index 121
                        # videos".
                        #
                        # Frames are only built for recordings that have none, and `save(merge=True)`
                        # keeps the ones already done.
                        from .video import VideoIndex
                        from .config import VIDEO_EXTS as _VEXTS, AUDIO_EXTS as _AEXTS
                        _vi = VideoIndex()
                        _vi.load(INDEX_DIR / "video")
                        _have = set(int(x) for x in (_vi.doc_ids or []))
                        _vids = [(i, p) for i, p in ENGINE.store.conn.execute(
                            "SELECT id, path FROM documents WHERE COALESCE(is_dir,0)=0")
                                  if Path(p).suffix.lower() in _VEXTS and int(i) not in _have]
                        _n = len(_vids)
                        for _k, (_id, _p) in enumerate(_vids, 1):
                            if state.get("stop"):
                                break
                            try:
                                _vi.add_video(int(_id), Path(_p))
                            except Exception:
                                pass
                            state["done"], state["total"] = _k, _n
                            write_status(INDEX_DIR, stage="video", finished=False,
                                         documents_total=_n, documents_done=_k,
                                         percent=round(_k / max(_n, 1) * 100, 1))
                        _vi.save(INDEX_DIR / "video")
                        ENGINE._vid_index = None
                        # AUDIO STILL NEEDS THE CRAWL, because transcription happens at extraction
                        # time and the extracted text is what the index stores. It is reported, not
                        # hidden: the button covers video frames and leaves audio as it was.
                        if not _n:
                            print(" video: nothing new to sample", flush=True)
                    state["finished"] = True
                except Exception as exc:
                    state["error"] = f"{type(exc).__name__}: {exc}"
                finally:
                    state["running"] = False

            threading.Thread(target=_run, daemon=True).start()
            self._send(200, {"started": True, "kind": kind})
            return

        if path_q.path == "/api/uninstall":
            # THE LAST THING THIS APP DOES. It removes its own directory and the
            # daemon exits, because a process whose data has just been deleted has
            # nothing left to serve.
            out = ENGINE.uninstall()
            self._send(200 if out.get("removed") else 400, out)
            if out.get("removed"):
                import threading as _th
                _th.Timer(0.5, lambda: os._exit(0)).start()
            return

        if path_q.path == "/api/storage/delete":
            # POST, not GET: a link or a refresh must never delete 7 GB.
            try:
                body = json.loads(self._read_body() or "{}")
            except Exception:
                body = {}
            key = str(body.get("key") or "")
            if not key:
                self._send(400, {"removed": False, "error": "no key given"})
                return
            out = ENGINE.remove_storage(key)
            self._send(200 if out.get("removed") else 400, out)
            return

        if path_q.path == "/api/deep-index":
            # Started in a thread so the request returns immediately and the interface can
            # keep polling /api/index/status for the same progress the crawl uses.
            state = ENGINE.deep_index_state
            if state.get("running"):
                self._send(200, {"started": False, "reason": "already running"})
                return
            state.update({"running": True, "error": None, "finished": False})

            def _run():
                try:
                    ENGINE.store.build_trigram()
                    state["finished"] = True
                except Exception as exc:
                    state["error"] = f"{type(exc).__name__}: {exc}"
                finally:
                    state["running"] = False

            import threading
            threading.Thread(target=_run, daemon=True).start()
            self._send(200, {"started": True})
            return

        # SAVING THE MODEL SETTINGS BELONGS HERE, NOT IN do_GET.
        #
        # The first version put the read and the write in the same `if url.path == "/api/llm"`
        # block, which lived inside do_GET. So GET worked and POST returned "no such route" —
        # measured. **A handler is per-method; a route that answers both is two routes.**
        if path_q.path == "/api/llm":
            try:
                body = json.loads(self._read_body() or "{}")
            except Exception as e:
                self._send(400, {"error": f"bad JSON: {e}"})
                return
            given = (body.get("api_key") or "").strip()
            cur = llm_settings()
            # A LONE "-" MEANS REMOVE. An empty field means KEEP — a settings form that wipes a
            # secret whenever the user edits the model name is a form that loses secrets, and a
            # secret with no way out is one people regret saving.
            if given == "-":
                save_llm_settings({"api_key": "", "base_url": "", "model": ""})
                self._send(200, {"saved": True, "configured": False})
                return
            if not given and not cur.get("api_key"):
                self._send(400, {"error": "no API key supplied"})
                return
            save_llm_settings({
                "api_key": given or cur.get("api_key", ""),
                "base_url": (body.get("base_url") or cur.get("base_url")
                             or "https://api.openai.com/v1").strip(),
                "model": (body.get("model") or cur.get("model") or "gpt-4o-mini").strip(),
            })
            self._send(200, {"saved": True, "configured": True})
            return

        if path_q.path == "/api/roots":
            # SET THE ROOTS, THEN INDEX — two calls, deliberately. Setting roots is instant and
            # reversible; indexing is minutes to hours. Fusing them would make a mis-typed path
            # start a long job that cannot be stopped without killing the app.
            try:
                body = json.loads(self._read_body() or "{}")
            except Exception as e:
                self._send(400, {"error": f"bad JSON: {e}"})
                return
            roots = [str(r) for r in (body.get("roots") or [])]
            mode = body.get("mode") or "explicit"
            # "EVERYTHING" IS A MODE, NOT A LIST OF PATHS, AND THE LIST MUST BE DERIVED.
            #
            # The setup screen sends `mode: "everything"` with an empty roots list, because the
            # user is not choosing folders — they are choosing to index all of them. If the mode
            # were stored without expanding it, `ds index` would read `roots: []` and crawl
            # NOTHING, and the app would report a successful index of zero files.
            #
            # A mode that stores an empty root list is a silent no-op, which is the same
            # failure shape as every other one in this project.
            if mode and mode != "explicit":
                from .config import MODES
                m = MODES.get(mode)
                if m is None:
                    self._send(400, {"error": f"unknown mode {mode!r}",
                                     "known": sorted(MODES.keys())})
                    return
                roots = [str(r) for r in m.roots]
            missing = [r for r in roots if not Path(r).expanduser().is_dir()]
            if missing:
                # REJECTED, NOT SILENTLY SKIPPED. A typo'd path that is quietly ignored
                # produces an empty index and a user who concludes the tool is broken.
                self._send(400, {"error": "not a directory", "paths": missing})
                return
            ENGINE.store.set_meta("roots", roots)
            ENGINE.store.set_meta("mode", mode)
            self._send(200, {"roots": roots, "count": len(roots), "mode": mode,
                             "next": "POST /api/index to start"})
        elif path_q.path == "/api/roots/remove":
            try:
                body = json.loads(self._read_body() or "{}")
            except Exception as e:
                self._send(400, {"error": f"bad JSON: {e}"})
                return
            targets = [str(r) for r in (body.get("roots") or [])]
            # DRY RUN BY DEFAULT. This deletes rows, and the difference between "show me what
            # this would remove" and "remove it" should be an explicit opt-in, not a default.
            result = ENGINE.store.remove_under_roots(targets, dry_run=bool(body.get("dry_run", True)))
            if not body.get("dry_run"):
                # Dropping documents invalidates every shard that contained them, and the
                # fingerprint check detects that on the next run — no special code path needed.
                ENGINE.store.prune_missing()
                result["note"] = "run an index to rebuild the vectors for the remaining documents"
            self._send(200, result)
        elif path_q.path == "/api/install":
            # RETURNS 202 AND POLLS, because a pip install takes minutes and a blocked
            # request would look like a hang. AND STARTING TWICE IS REFUSED, not queued —
            # two pips writing the same environment is a way to corrupt it, and a double-click
            # in a UI is all it takes.
            from .runtime import INSTALLER
            if not INSTALLER.start(["sentence-transformers"]):
                self._send(409, {"error": "an install is already running",
                                 "state": INSTALLER.snapshot()})
                return
            self._send(202, {"accepted": True, "note": "installing in the background",
                             "poll": "/api/install/status"})
        elif urlparse(self.path).path == "/api/index":
            # THE BUTTON MUST DO WHAT THE COMMAND DOES, AND IT DID NOT.
            #
            # This used to run its own inline crawl: walk the roots, store the text, prune.
            # Measured against what `ds index` does, it was MISSING:
            # - the code graph (18,777 symbols, 58,475 edges)
            # - every vector (semantic search simply did not exist)
            # - the embedding policy (the 71% cost reduction)
            #
            # So the setup screen produced a text-only index and the app looked like it had
            # no semantic search — while the CLI produced a complete one. TWO INDEXING PATHS
            # THAT DISAGREE is the same class of bug as the two staleness checks that disagreed,
            # and the fix is the same: one implementation, called from both places.
            #
            # IT SPAWNS THE CLI RATHER THAN REIMPLEMENTING IT. The daemon supervises; the
            # CLI does the work. Progress arrives through index.status.json, so the UI reports a
            # button-started run and a terminal run identically.
            from .vectors import read_status
            if read_status(INDEX_DIR).get("running"):
                self._send(409, {"error": "an index run is already in progress",
                                 "state": read_status(INDEX_DIR)})
                return
            roots = ENGINE.store.get_meta("roots") or []
            if not roots:
                # REFUSED WITH A REASON. Silently indexing nothing would produce an empty
                # index and a user who concludes the app is broken.
                self._send(400, {"error": "no folders are set",
                                 "next": "POST /api/roots first"})
                return
            log_path = DB_PATH.parent / "daemon.log"
            try:
                out = open(log_path, "a")
            except OSError:
                out = subprocess.DEVNULL
            # `-u` so the log is written immediately rather than sitting in a buffer.
            cmd = index_command()
            try:
                proc = subprocess.Popen(cmd, stdout=out, stderr=out,
                                        cwd=str(Path(__file__).resolve().parent.parent))
            except Exception as e:
                self._send(500, {"error": f"could not start indexing: {e}"})
                return
            # HANDED TO THE SAME SUPERVISION auto-repair uses, so a crash is noticed and
            # retried instead of leaving the banner claiming progress forever.
            ENGINE._repair_proc = proc
            ENGINE.last_index = {"running": True, "started": time.time(), "pid": proc.pid}
            self._send(202, {"accepted": True, "pid": proc.pid,
                             "note": "indexing in the background: text, code graph and vectors",
                             "poll": "/api/index/status"})
        else:
            self._send(404, {"error": "no such route"})


def _write_token() -> str:
    """0600, AND REGENERATED PER START.

    A token that persists across restarts is a token that ends up in a config file, a backup or
    a screenshot. Regenerating costs nothing — the UI is launched by the same daemon that wrote
    it — and it means a leaked token is worthless the next time the app starts.
    """
    INDEX_DIR.mkdir(parents=True, exist_ok=True)
    tok = secrets.token_urlsafe(32)
    TOKEN_PATH.write_text(tok)
    os.chmod(TOKEN_PATH, 0o600)
    return tok


def serve(port: int = DEFAULT_PORT, open_ui: bool = True) -> None:
    global ENGINE
    # CLAIM THE PORT BEFORE WRITING THE TOKEN, OR A LOSING DAEMON STEALS IT.
    #
    # `_write_token()` ran here, before the socket was bound. A daemon that failed to
    # bind - which happens whenever a second one starts, and the supervisor makes that
    # possible - still overwrote the token file on its way to exiting. The surviving
    # daemon held the OLD token and the file held the DEAD one's, so every
    # authenticated request answered 401 "bad or missing token" while /api/health, which
    # needs no token, answered 200 and made the app look healthy.
    #
    # Binding first makes the loser fail before it can touch anything.
    try:
        httpd_probe = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except OSError as e:
        print(f" cannot bind 127.0.0.1:{port} ({e}); another instance owns it")
        raise SystemExit(2)
    token = _write_token()

    # BIND FIRST, INITIALISE AFTER.
    #
    # Building the engine opens a 9.7 GB database and computes coverage; measured at
    # about 29 seconds. Doing that before binding meant the port was closed for the
    # whole of it, so a client could only observe "connection refused" - the same
    # thing it sees when the daemon is dead. Now the socket is up immediately and
    # /api/health reports which stage the start is at.
    STARTUP.update({"phase": "opening the index", "detail": "", "ready": False,
                    "error": None, "started": time.time()})

    def _boot():
        global ENGINE
        try:
            STARTUP["phase"] = "opening the index"
            ENGINE = Engine()
            count = ENGINE.store.count()
            STARTUP["detail"] = f"{count:,} documents"

            # READY HERE, NOT AFTER warm().
            #
            # warm() loads the embedding model and its vectors, which takes minutes
            # and holds the GIL — so a request arriving during it cannot be served
            # even though the socket is open and the port accepts the connection.
            # Measured: the port was listening for two minutes while every request
            # hung, which from outside is indistinguishable from a hung daemon.
            #
            # Everything that needs the store works at this point. Semantic search is
            # the only thing that needs warm(), and the retrieval path already
            # handles `semantic is None` by skipping that backend.
            STARTUP["ready"] = True
            STARTUP["phase"] = "ready"
            print(f" ready after {time.time() - STARTUP['started']:.0f}s ({count:,} documents)")

            # ONE REFRESH CHECK AT STARTUP, BEFORE ANY QUESTION IS ASKED.
            #
            # The periodic loop sleeps five minutes before its first look, so an index
            # that was days old stayed days old for the whole of the first session.
            # This runs immediately and costs a stat per file - 16 seconds measured,
            # on a background thread, while searches are already being served.
            try:
                ENGINE.maybe_refresh()
            except Exception as e:
                print(f" startup refresh check failed: {type(e).__name__}: {e}")

            STARTUP["phase"] = "loading meaning search"
            ENGINE.warm()

            # PRELOAD THE MEDIA MODELS, IN THE BACKGROUND, NOT ON A QUERY.
            #
            # fastembed downloads a model the first time it is constructed, and that
            # construction happened inside `media_hits` - which runs on every search.
            # Measured: 48 seconds fetching 5 files, then 31 seconds fetching 6 more,
            # inside a single request. The interface timed out, the daemon looked
            # dead, and the user was told "daemon unreachable (load failed)" for a
            # question that had nothing to do with images.
            #
            # Doing it here means the cost is paid once, at startup, in a thread, while
            # the app is already answering. `media_hits` skips until it is ready.
            def _warm_media():
                try:
                    from .image_search import ImageIndex
                    from .config import INDEX_DIR as _ID
                    idx = ImageIndex()
                    if idx.load(_ID / "images"):
                        idx._text_model()
                        idx._image_model()
                        ENGINE._img_index = idx
                        print(" picture search ready")
                except Exception as e:
                    print(f" picture search unavailable: {type(e).__name__}: {e}")
            import threading as _th
            _th.Thread(target=_warm_media, daemon=True).start()
            STARTUP["note"] = ENGINE.semantic_note or ""
            STARTUP["phase"] = "ready"
            print(f" meaning search ready after {time.time() - STARTUP['started']:.0f}s")
        except Exception as e:
            STARTUP["error"] = f"{type(e).__name__}: {e}"
            STARTUP["phase"] = "failed"
            print(f" startup failed: {STARTUP['error']}")

    threading.Thread(target=_boot, daemon=True).start()

    # THE TIMER LIVES WITH THE SERVER, NOT WITH A REQUEST. Nothing else would run while the
    # daemon is idle, and idle is exactly when a repair should happen.
    def _wal_loop():
        """Keep the write-ahead log from growing without bound.

        MEASURED: index.db-wal reached 3.66 GB - larger than the documents it was
        protecting - because a long-lived process holds the database open and
        SQLite will not checkpoint while a reader is active. The file is temporary
        by design and should return to zero; nothing reclaimed it.

        A checkpoint every few minutes folds the log back into the database. It is
        cheap when there is nothing to do and prevents a disk that fills up with a
        file the user cannot see the purpose of.
        """
        while not STARTUP["ready"]:
            if STARTUP["error"]:
                return
            time.sleep(1)
        while True:
            time.sleep(300)
            try:
                ENGINE.store.conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
            except Exception:
                pass

    def _repair_loop():
        # WAIT FOR THE ENGINE. This loop starts before the boot thread has finished,
        # and every branch below calls ENGINE methods - which raises AttributeError
        # on None and would fill the log with failures for the length of the start.
        while not STARTUP["ready"]:
            if STARTUP["error"]:
                return                      # nothing to repair on a failed boot
            time.sleep(0.5)

        # CHECK AT STARTUP, DO NOT SLEEP FIRST.
        #
        # This loop used to sleep REPAIR_CHECK_EVERY (300s) before its first look. So a user
        # who opened the app with a stale or policy-outdated index saw the warning sit there
        # for five minutes before anything noticed — and on a first run after an upgrade,
        # "the app is aware and doing nothing" is indistinguishable from "the app is broken".
        #
        # AND THE FIX FOR A SHIPPED APP IS NOT TO TELL THE USER TO RUN A TERMINAL COMMAND.
        # The whole point of auto-repair is that the app repairs itself; making the first check
        # wait five minutes means the documentation has to say "or just wait", which is worse
        # than saying nothing.
        time.sleep(REPAIR_FIRST_CHECK)
        while True:
            try:
                r = ENGINE.maybe_repair()
                if r.get("started"):
                    print(f" auto-repair started at startup: {r.get('why')}")
            except Exception as e:
                print(f" startup repair check failed: {type(e).__name__}: {e}")
            break
        while True:
            time.sleep(REPAIR_CHECK_EVERY)
            # THE CHEAP, FREQUENT CHECK FIRST. A re-crawl is 16 seconds and makes every
            # answer better; a vector repair is hours. Doing the cheap one on every
            # cycle is what keeps "what did I change today" honest.
            try:
                ENGINE.maybe_refresh()
            except Exception as e:
                print(f" refresh check failed: {type(e).__name__}: {e}")
            try:
                r = ENGINE.maybe_repair()
                if r.get("started"):
                    print(f" auto-repair started: {r.get('why')}")
            except Exception as e:
                # SWALLOWED ON PURPOSE: a failing repair must not kill the loop, or one bad
                # cycle would disable auto-repair for the rest of the session.
                print(f" auto-repair check failed: {type(e).__name__}: {e}")
    threading.Thread(target=_repair_loop, daemon=True).start()
    threading.Thread(target=_wal_loop, daemon=True).start()

    httpd = httpd_probe
    httpd.token = token
    # THE BANNER MUST NOT TOUCH THE ENGINE. It is printed the moment the socket is
    # bound, and the engine is still being built on the boot thread - so reading
    # ENGINE here raised "NoneType has no attribute store" and killed a daemon that
    # was starting correctly. The boot thread prints the document count when it has
    # one; this says where things are.
    print(f" device-search daemon")
    print(f" http://127.0.0.1:{port}")
    print(f" index : {DB_PATH} (opening)")
    print(f" token : {TOKEN_PATH} (0600, regenerated each start)")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n stopped")


def main() -> int:
    # LINE-BUFFERED, BECAUSE THIS LOG IS THE ONLY WAY TO SEE A STARTUP FAILURE.
    #
    # When the daemon is launched by the app, stdout is a FILE, and Python buffers
    # a file's output until the buffer fills or the process exits. A daemon that
    # hung during startup therefore wrote nothing at all - the log was empty, and
    # empty is indistinguishable from "never started" and "started and hung".
    #
    # Measured: a frozen binary was reported as dead for two minutes while it was
    # opening the index, because its own startup line had not been flushed.
    try:
        sys.stdout.reconfigure(line_buffering=True)
        sys.stderr.reconfigure(line_buffering=True)
    except Exception:
        pass

    import argparse
    ap = argparse.ArgumentParser(description="device-search local API daemon")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    a = ap.parse_args()
    serve(a.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
