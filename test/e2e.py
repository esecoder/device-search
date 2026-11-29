#!/usr/bin/env python3
"""End-to-end: start the real daemon, ask it real questions, check the answers.

WHY THIS EXISTS

Every serious failure in this project was found by a person using the app, and every
one of them passed the unit tests:

  the trigram was missing 266,029 documents and `trigram_ready` said True
  `openPath` was called from two places and defined in none
  a filename outranked a literal match four to one
  quoting the query changed nothing because the quotes were searched for
  the health endpoint read 6 GB and blocked for twenty-one seconds

Each one is a SEAM failure: two parts that work alone and disagree. No test in this
repository crossed a seam. This one does - it speaks HTTP to a separate process, the
way the interface does, and checks what comes back.

WHAT IT CHECKS

  start     the daemon reaches ready within the budget, or the run fails here
  queries   each returns at least one result, and the expected file is among them
  integrity the code index covers the document index
  speed     no query exceeds its budget

WHAT IT DOES NOT CHECK

  appearance          no pixels
  ranking quality     "present in the top N", not "in the right order"
  a fresh install     it uses the existing index, and will skip if there is none

USAGE

    ./.venv/bin/python test/e2e.py              all checks
    ./.venv/bin/python test/e2e.py --keep       leave the daemon running afterwards
    ./.venv/bin/python test/e2e.py --quick      skip the slow integrity check
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PORT = int(os.environ.get("DS_E2E_PORT", "8791"))
BASE = f"http://127.0.0.1:{PORT}"
TOKEN_PATH = Path.home() / ".device-search" / "api.token"
STARTUP_BUDGET = 180      # seconds; measured at about 30 on a large index
QUERY_BUDGET = 20         # seconds per query; anything slower is a regression

PASS, FAIL, SKIP = "PASS", "FAIL", "SKIP"
results: list[tuple[str, str, str]] = []


def record(state: str, name: str, detail: str = "") -> None:
    results.append((state, name, detail))
    mark = {PASS: " PASS", FAIL: " FAIL", SKIP: " SKIP"}[state]
    print(f"{mark}  {name}" + (f"  — {detail}" if detail else ""))


def http(path: str, *, token: str | None = None, timeout: float = QUERY_BUDGET):
    """Return (status, body, seconds). Never raises; a failure is an answer here."""
    req = urllib.request.Request(BASE + path)
    if token:
        req.add_header("X-DS-Token", token)
    started = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
        return r.status, (json.loads(raw) if raw else {}), time.time() - started
    except urllib.error.HTTPError as e:
        return e.code, {}, time.time() - started
    except Exception as e:
        return None, {"error": type(e).__name__}, time.time() - started


def start_daemon() -> subprocess.Popen | None:
    """Start the daemon as a separate process, exactly as the app does.

    The frozen binary is preferred because that is what ships; the module is the
    fallback so this can run without a build.
    """
    frozen = ROOT / "dist" / "device-search-daemon"
    if frozen.exists():
        cmd = [str(frozen), "--port", str(PORT)]
    else:
        cmd = [sys.executable, "-u", "-m", "device_search.server", "--port", str(PORT)]
    log = open("/tmp/ds-e2e.log", "w")
    proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, cwd=str(ROOT))
    print(f"  started pid {proc.pid}: {' '.join(cmd[:2])} …")
    return proc


def wait_ready(proc: subprocess.Popen) -> bool:
    """Wait for the engine, reporting the phase it is in.

    THE PHASE IS THE POINT. "It did not start" is unactionable; "it was still opening
    the index after 180 seconds" says which part to look at.
    """
    started = time.time()
    last = ""
    while time.time() - started < STARTUP_BUDGET:
        if proc.poll() is not None:
            record(FAIL, "daemon started", f"exited with code {proc.returncode}")
            return False
        status, body, _ = http("/api/health", timeout=5)
        if status == 200 and body.get("ok") is True:
            record(PASS, "daemon ready", f"{time.time() - started:.0f}s, "
                                         f"{body.get('documents', 0):,} documents")
            return True
        phase = body.get("phase") or last or "starting"
        if phase != last:
            print(f"        … {phase}")
            last = phase
        time.sleep(1.5)
    record(FAIL, "daemon ready", f"not ready after {STARTUP_BUDGET}s (last phase: {last})")
    return False


def check_index_integrity(token: str) -> None:
    """The code index must cover the document index.

    THIS IS THE CHECK THAT WAS MISSING. `trigram_ready` only asked whether an index
    existed; 266,029 documents were absent from it and every fragment search silently
    agreed that they did not contain the text.
    """
    status, body, _ = http("/api/storage", token=token)
    if status != 200:
        record(SKIP, "index integrity", "storage endpoint unavailable")
        return
    items = {i["key"]: i for i in body.get("items", [])}
    code = items.get("code_index") or {}
    if not code.get("built"):
        record(SKIP, "index integrity", "code index is not built on this machine")
        return
    # Build the same comparison the repair uses.
    sys.path.insert(0, str(ROOT))
    from device_search.store import Store
    from device_search.config import DB_PATH
    store = Store(DB_PATH)
    gaps = store.trigram_gaps()
    if gaps:
        record(FAIL, "code index covers every document",
               f"{len(gaps):,} missing, e.g. ids {gaps[:3]}")
    else:
        record(PASS, "code index covers every document")


def check_queries(token: str) -> None:
    """Real queries, each with the file it must be able to find.

    EXPECTED_FILE IS A SUBCASE, NOT AN EXACT ORDER. The question this answers is
    "can the app find the thing", not "is it first" - ordering is a separate concern
    and pinning it here would make the test fail on every tuning change.
    """
    cases = [
        ("config.py", "config.py", "filename"),
        ("README.md", "README.md", "filename"),
        ("package.json", "package.json", "filename"),
        ("db_acl.php", "db_acl.php", "filename with punctuation"),
        ("find db_acl.php", "db_acl.php", "filename with a leading verb"),
        ("InputLayer(shape=(784,))", "IBM Generative", "code fragment, the original source"),
        ("def __init__(self", "py", "code fragment"),
        ("useEffect(() => {", "__CONTENT__", "fragment with brackets"),
        ("files over 100 MB", None, "metadata filter"),
        ("what did I change today", None, "date filter"),
        ("a screenshot of code", None, "media description"),
    ]
    for query, expect, label in cases:
        status, body, seconds = http(
            "/api/search?q=" + urllib.parse.quote(query) + "&k=25", token=token)
        name = f"{query!r} ({label})"
        if status != 200:
            record(FAIL, name, f"HTTP {status} {body.get('error', '')}")
            continue
        paths = [r.get("path", "") for r in (body.get("results") or [])]
        media = body.get("media") or []
        if not paths and not media:
            record(FAIL, name, "no results at all")
            continue
        # A FRAGMENT IS FOUND IN A FILE'S CONTENT, NOT IN ITS NAME.
        #
        # Asserting that a file is NAMED `useEffect` would be wrong - the right answer
        # is any file that CONTAINS the line. This reads the first result and checks
        # the literal is in it, which is the claim the feature actually makes.
        if expect == "__CONTENT__":
            literal = query
            # `full_path` IS THE REAL ONE. `path` is the display form with `~`
            # substituted, which is not a filesystem location.
            full = [r.get("full_path") or r.get("path", "")
                    for r in (body.get("results") or [])]
            hit = next((Path(f) for f in full if f and Path(f).is_file()), None)
            if hit is None:
                record(FAIL, name, "no readable result to verify")
                continue
            try:
                body_text = hit.read_text(encoding="utf-8", errors="replace")
            except Exception as e:
                record(SKIP, name, f"cannot read {hit.name}: {type(e).__name__}")
                continue
            if literal not in body_text:
                record(FAIL, name, f"{hit.name} is a result but does not contain the fragment")
                continue
            record(PASS, name, f"{len(paths)} results, verified in {hit.name}, {seconds:.2f}s")
            continue

        if expect and not any(expect in p for p in paths):
            tail = ", ".join(Path(p).name for p in paths[:3]) or "none"
            record(FAIL, name, f"expected {expect!r}; got {tail}")
            continue
        if seconds > QUERY_BUDGET:
            record(FAIL, name, f"{seconds:.1f}s, over the {QUERY_BUDGET}s budget")
            continue
        record(PASS, name, f"{len(paths)} results, {seconds:.2f}s")


def check_answers(token: str) -> None:
    """A question must produce an answer, and an unanswerable one must refuse.

    THIS WAS THE GAP THAT MATTERED. Every unit test passed while a question took the
    daemon down: the first search after startup constructed the SigLIP models, which
    DOWNLOAD, and the download ran inside the request - 80 seconds, then
    "daemon unreachable". Nothing here ran a question end to end, so nothing noticed.

    The refusal case is the important one. A system that answers a question its
    sources cannot support is not grounded, and every citation it produces becomes
    worthless.
    """
    cases = [
        ("what does the retry policy say", "answer expected"),
        ("what is the default batch size", "answer expected"),
    ]
    for query, label in cases:
        status, body, seconds = http(
            "/api/search?q=" + urllib.parse.quote(query) + "&k=10&ask=1", token=token,
            timeout=90)
        name = f"{query!r} ({label})"
        if status != 200:
            record(FAIL, name, f"HTTP {status} after {seconds:.1f}s")
            continue
        answer = body.get("answer") or {}
        if not answer.get("text"):
            record(FAIL, name, f"no answer (error: {body.get('answer_error') or 'none'})")
        elif not answer.get("citations"):
            record(FAIL, name, "an answer with no citation is an assertion")
        elif seconds > 30:
            record(FAIL, name, f"{seconds:.1f}s, over the 30s answer budget")
        else:
            record(PASS, name, f"{seconds:.1f}s, {len(answer['citations'])} citation(s)")

    # THE MODEL MUST NOT INVENT. An answer it cannot ground is refused.
    status, body, seconds = http(
        "/api/search?q=" + urllib.parse.quote("what is the airspeed of an unladen swallow")
        + "&k=5&ask=1", token=token, timeout=90)
    answer = body.get("answer") or {}
    if status != 200:
        record(FAIL, "an unanswerable question is refused", f"HTTP {status}")
    elif not answer.get("refused"):
        record(FAIL, "an unanswerable question is refused",
               f"answered instead: {(answer.get('text') or '')[:60]}")
    else:
        record(PASS, "an unanswerable question is refused",
               (answer.get("text") or "")[:48])


def check_failure_modes(token: str) -> None:
    """Queries that must return nothing, and must say why."""
    cases = [
        ('"exact phrase that appears nowhere in this corpus"', "quoted, absent"),
        ("the and of", "only function words"),
    ]
    for query, label in cases:
        status, body, seconds = http(
            "/api/search?q=" + urllib.parse.quote(query) + "&k=10", token=token)
        name = f"{query!r} ({label})"
        if status != 200:
            record(FAIL, name, f"HTTP {status}")
            continue
        results_ = body.get("results") or []
        reason = (body.get("meta") or {}).get("empty_reason") or ""
        if results_:
            record(FAIL, name, f"returned {len(results_)} results; it should return none")
        elif not reason:
            record(FAIL, name, "returned nothing and gave no reason")
        else:
            record(PASS, name, reason[:64])


def main() -> int:
    keep = "--keep" in sys.argv
    quick = "--quick" in sys.argv

    if not TOKEN_PATH.exists():
        print("  no API token — run the app once so the daemon writes one")
        return 2

    # A daemon already on this port would be tested instead of the one we start.
    status, _, _ = http("/api/health", timeout=2)
    if status is not None:
        print(f"  something is already listening on {PORT}; stop it first")
        return 2

    proc = start_daemon()
    try:
        if not wait_ready(proc):
            return 1
        token = TOKEN_PATH.read_text().strip()

        check_queries(token)
        check_failure_modes(token)
        check_answers(token)
        if not quick:
            check_index_integrity(token)

        # The daemon must still be the one we started, and still answering.
        if proc.poll() is not None:
            record(FAIL, "daemon survived the query set",
                   f"exited with code {proc.returncode}")
        else:
            status, _, seconds = http("/api/health", timeout=10)
            record(PASS if status == 200 else FAIL, "daemon survived the query set",
                   f"{seconds:.2f}s")
    finally:
        if not keep:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        else:
            print(f"  left running on port {PORT} (pid {proc.pid})")

    failed = [r for r in results if r[0] == FAIL]
    passed = [r for r in results if r[0] == PASS]
    skipped = [r for r in results if r[0] == SKIP]
    print()
    print(f"  {len(passed)} passed, {len(failed)} failed, {len(skipped)} skipped")
    if failed:
        print("  failures:")
        for _, name, detail in failed:
            print(f"    {name}: {detail}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
