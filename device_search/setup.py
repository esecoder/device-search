"""What this app needs, what is here, and what it costs to get the rest.

THE PROBLEM THIS SOLVES IS NOT INSTALLATION. It is knowing that a search was weak
because a component was never set up, rather than because nothing matched.

Measured: picture search returns nothing on a machine without SigLIP - no error, no
hint, an ordinary empty list. `novel pdfs` did the same before the PDFs were embedded.
Both look identical to "there is no such file", which is the one answer a search tool
must never give by accident.

So every component declares its size, how to detect it, and how to fetch it. The
interface can then say "picture search is not set up (2.4 GB)" and offer the button,
which is a different sentence from "I could not find that".
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

from .config import MODELS_DIR

# HOW BIG EACH DOWNLOAD IS, MEASURED FROM THE CACHE THIS APP ACTUALLY WRITES.
#
# SigLIP is 2.4 GB, not the 1.5 GB its model card suggests: the ONNX build carries its
# own weights. Telling someone "1.5 GB" and delivering 2.4 is the kind of number that
# makes a person distrust every other number in the interface.
COMPONENTS = {
    "text": {
        "name": "Meaning search",
        "detail": "Finds documents by what they are about, not the words they contain.",
        "size": 64 * 1024 * 1024,
        "dirs": ["models--Qdrant--bge-small-en-v1.5-onnx-Q"],
        "needed_for": "questions about content",
    },
    "images": {
        "name": "Picture search",
        "detail": "Matches a description against what photographs and screenshots show.",
        "size": 2_400 * 1024 * 1024,
        "dirs": ["models--onnx-community--siglip2-base-patch16-224-ONNX"],
        "needed_for": "searching for pictures",
    },
    "audio": {
        "name": "Audio transcription",
        "detail": "Turns speech in recordings into searchable text.",
        "size": 3 * 1024 * 1024,
        "dirs": ["models--Systran--faster-whisper-tiny"],
        "needed_for": "searching inside audio",
    },
}


def _dir_size(p: Path) -> int:
    """Bytes actually on disk, counting each blob once.

    HuggingFace caches keep weights in `blobs/` and SYMLINK to them from `snapshots/`,
    so a walk that follows links counts every weight twice - measured: SigLIP reported
    4.1 GB when `du` said 2.4. A doubled figure in a "this download is N GB" prompt is
    a lie in the direction that stops people installing anything.
    """
    seen: set[str] = set()
    total = 0
    for root, _dirs, files in os.walk(p):
        for f in files:
            full = os.path.join(root, f)
            try:
                real = os.path.realpath(full)
                if real in seen:
                    continue
                seen.add(real)
                total += os.path.getsize(real)
            except OSError:
                pass
    return total


def status() -> dict:
    """Every component, its state, and how much of its download is present."""
    out = {"models_dir": str(MODELS_DIR), "components": {}}
    for key, c in COMPONENTS.items():
        have = 0
        for name in c["dirs"]:
            d = MODELS_DIR / name
            if d.exists():
                have = max(have, _dir_size(d))
        # A PARTIAL DOWNLOAD IS NEITHER PRESENT NOR ABSENT, and saying "not installed"
        # about 1.9 of 2.4 GB is how someone concludes the feature is broken.
        pct = min(100, int(have * 100 / c["size"])) if c["size"] else 0
        out["components"][key] = {
            "name": c["name"], "detail": c["detail"],
            "size_bytes": c["size"], "have_bytes": have,
            "percent": pct,
            # Anything above 90% is complete for practical purposes: the size estimate
            # is a measurement, not a promise, and tokenizer files vary.
            # PRESENCE IS THE TEST, NOT SIZE. Whisper tiny is 2.6 MB where a guess
            # would have said 75; a threshold on an estimate marks a complete download
            # incomplete and sends the user to fetch something they already have.
            "installed": have > 1_000_000,
            "partial": have > 0 and have <= 1_000_000,
            "needed_for": c["needed_for"],
        }
    return out


def missing_for(query_kind: str) -> list[dict]:
    """Components a search of this kind would use, which are not set up."""
    st = status()["components"]
    out = []
    if query_kind in ("image", "picture", "media") and not st["images"]["installed"]:
        out.append({"key": "images", **st["images"]})
    return out


# --------------------------------------------------------------- downloading
#
# IN A SUBPROCESS, BECAUSE CANCEL HAS TO BE REAL.
#
# A model download inside this process cannot be stopped: fastembed owns the request,
# and there is no supported way to abort it. A child process can be killed, and the
# partial files it leaves are exactly what a resume needs. "Cancel" that only hides the
# progress bar is worse than no button.
_PROC: subprocess.Popen | None = None
_STARTED: float = 0.0
_KEY: str = ""


def _loader_command(key: str) -> list[str]:
    """How to run this app's own model loader.

    In a frozen build `sys.executable` is the app binary, so the command is the binary
    running its hidden `setup-model` subcommand - not `python -c`, which does not exist
    inside a bundle.
    """
    if getattr(sys, "frozen", False):
        return [sys.executable, "setup-model", key]
    return [sys.executable, "-m", "device_search.cli", "setup-model", key]


def start(key: str) -> dict:
    global _PROC, _STARTED, _KEY
    if key not in COMPONENTS:
        return {"started": False, "reason": f"unknown component {key}"}
    if _PROC is not None and _PROC.poll() is None:
        return {"started": False, "reason": "a download is already running"}
    if status()["components"][key]["installed"]:
        return {"started": False, "reason": "already installed"}
    _STARTED = time.time()
    _KEY = key
    log = MODELS_DIR / "download.log"
    try:
        out = open(log, "a")
    except OSError:
        out = subprocess.DEVNULL
    _PROC = subprocess.Popen(_loader_command(key), stdout=out, stderr=out)
    return {"started": True, "key": key}


def progress() -> dict:
    """Percent from bytes on disk, which is true regardless of what the library reports."""
    running = _PROC is not None and _PROC.poll() is None
    key = _KEY
    pct, have, want = 0, 0, 0
    if key in COMPONENTS:
        st = status()["components"][key]
        have, want = st["have_bytes"], st["size_bytes"]
        pct = min(99, int(have * 100 / want)) if want else 0
        if st["installed"]:
            pct = 100
    return {
        "running": running, "key": key, "percent": pct,
        "have_bytes": have, "size_bytes": want,
        "elapsed": int(time.time() - _STARTED) if _STARTED else 0,
        "done": (not running) and pct >= 100,
        # A download that stopped short is reported, not silently retried next time.
        "failed": (not running) and _STARTED > 0 and 0 < pct < 100,
    }


def cancel() -> dict:
    """Kill the child. Completed files stay; the next start resumes from them."""
    global _PROC
    if _PROC is None or _PROC.poll() is not None:
        return {"cancelled": False, "reason": "nothing running"}
    _PROC.terminate()
    try:
        _PROC.wait(timeout=5)
    except subprocess.TimeoutExpired:
        _PROC.kill()
    return {"cancelled": True}
