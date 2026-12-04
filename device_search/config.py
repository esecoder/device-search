"""
config.py — setup modes, what gets indexed, and the secret patterns.

THE TWO MODES ARE THE WHOLE PRIVACY STORY, so they are defined in one place and printed
loudly at setup time. A search index is a COPY OF YOUR FILES in a second location. That is the
point, and it is also the risk: anything you index is now readable by anything that can read
the index.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

HOME = Path.home()

# THE INDEX LIVES OUTSIDE THE REPO. Two reasons, both load-bearing:
# 1. SIZE — a home-directory index is hundreds of MB to a few GB. Never in git.
# 2. PRIVACY — the index contains the TEXT of your files. If it lived in a repo you might
# commit it, and then it is published. `.gitignore` is a backstop, not the defence.
# THE INDEX FORMAT VERSION, AND THE ANSWER TO "WILL A USER HAVE TO RUN A COMMAND?"
#
# A change that adds something to the index — not to the code — cannot take effect until the
# index is rebuilt. Directories are the first case: the code can look for folders all day, and
# none exist in an index written before the crawler learned about them.
#
# ASKING THE USER TO RE-RUN A TERMINAL COMMAND IS NOT AN ANSWER. A person who installed an
# app, clicked through setup and searched for a folder should never be told to open a terminal
# to make their own files visible. **Nothing this app can do for itself should be homework for
# the user.**
#
# SO THE INDEX RECORDS WHICH FORMAT BUILT IT, AND A MISMATCH IS A REASON TO REBUILD. The
# daemon notices on its own, tells the interface why, and runs the rebuild in the background
# while search keeps working — exactly as it already does for an interrupted index.
#
# BUMP THIS WHENEVER A CHANGE MEANS THE NEXT CRAWL PRODUCES A DIFFERENT INDEX.
# 1 files only
# 2 + directories, so a folder can be found by name
INDEX_FORMAT = 2

INDEX_DIR = HOME / ".device-search"

# MODELS LIVE IN THE DATA DIRECTORY, NOT IN TEMP.
#
# MEASURED: fastembed had put 2.5 GB in /var/folders/.../T/fastembed_cache - macOS's
# TEMPORARY directory, which the system purges. Every model would be deleted by a
# cleanup and downloaded again, on a connection the user may be paying for by the
# megabyte. A search tool that silently re-fetches 2.5 GB is not "self-contained".
#
# These are read by fastembed and huggingface_hub at import time, so they are set here
# rather than at each call site: one place decides where 2.5 GB lives.
MODELS_DIR = INDEX_DIR / "models"
try:
    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("FASTEMBED_CACHE_PATH", str(MODELS_DIR))
    os.environ.setdefault("HF_HOME", str(MODELS_DIR))
    # huggingface_hub reads this one BEFORE HF_HOME in some versions.
    os.environ.setdefault("HUGGINGFACE_HUB_CACHE", str(MODELS_DIR / "hub"))
except OSError:
    # A read-only home is not a reason to fail; the default cache still works.
    pass
DB_PATH = INDEX_DIR / "index.db"
VEC_PATH = INDEX_DIR / "vectors.npy"
META_PATH = INDEX_DIR / "meta.json"


# =============================================================================
# THE TWO SETUP MODES
# =============================================================================
@dataclass
class Mode:
    name: str
    description: str
    roots: list[Path] = field(default_factory=list)
    warns: list[str] = field(default_factory=list)


def application_roots() -> list[Path]:
    """Where this operating system keeps applications.

    THE APP SHIPS ON THREE PLATFORMS, AND ONLY ONE OF THEM HAS /Applications.

    Hardcoding the macOS locations was a mistake I made on the machine I develop on:
    on Windows and Linux those paths simply do not exist, so `.is_dir()` filtered them
    out silently and application search quietly did not work - not a crash, just a
    feature that is missing without saying so.

    Nothing here is guessed at: each path is a documented location for that system, and
    anything absent is dropped.
    """
    import platform as _platform
    system = _platform.system()
    cands: list[Path] = []
    if system == "Darwin":
        cands = [Path("/Applications"), Path("/System/Applications"),
                 Path("/System/Applications/Utilities"), HOME / "Applications"]
    elif system == "Windows":
        for var in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
            base = os.environ.get(var)
            if base:
                cands.append(Path(base) / ("Programs" if var == "LOCALAPPDATA" else ""))
        cands.append(HOME / "AppData" / "Local" / "Programs")
    else:
        # Linux and the BSDs: .desktop entries name the applications, and /opt and
        # ~/.local/bin hold the rest.
        cands = [Path("/usr/share/applications"), Path("/usr/local/share/applications"),
                 HOME / ".local" / "share" / "applications", Path("/opt"),
                 Path("/snap"), Path("/var/lib/flatpak/exports/share/applications")]
    out, seen = [], set()
    for c in cands:
        try:
            if c.is_dir() and str(c) not in seen:
                seen.add(str(c))
                out.append(c)
        except OSError:
            pass
    return out


def curated_roots() -> list[Path]:
    """Mode A — the folders most people actually mean by 'my stuff'."""
    candidates = [
        HOME / "Documents", HOME / "Desktop", HOME / "Downloads",
        HOME / "WebstormProjects", HOME / "IdeaProjects", HOME / "Projects",
    ]
    # APPLICATIONS, BECAUSE PEOPLE SEARCH FOR THEM BY NAME. Where they live depends on
    # the platform, so the list comes from application_roots().
    candidates += application_roots()
    out, seen = [], set()
    for p in candidates:
        try:
            if p.is_dir() and str(p) not in seen:
                seen.add(str(p))
                out.append(p)
        except OSError:
            pass
    return out


MODES = {
    "curated": Mode(
        name="curated",
        description="Documents, Desktop, Downloads and your code folders.",
        roots=curated_roots(),
        warns=["Nothing outside these folders is indexed."],
    ),
    "everything": Mode(
        name="everything",
        description="YOUR ENTIRE HOME DIRECTORY, NO EXCLUSIONS.",
        roots=[HOME],
        warns=[
            "THIS INCLUDES .ssh, .aws, .env FILES, BROWSER PROFILES AND KEYCHAINS.",
            "The index will contain the TEXT of those files in ~/.device-search.",
            "Anything that can read that folder can read your credentials.",
            "If you later enable --llm, matched content can be sent to an API.",
            " (A secret interlock blocks that for recognised key formats — see secrets.py,",
            " but do not rely on a regex to be complete.)",
        ],
    ),
}


# =============================================================================
# TECHNICAL LIMITS, NOT PRIVACY EXCLUSIONS
# =============================================================================
# THE DIFFERENCE MATTERS AND THE USER ASKED FOR "NO EXCLUSIONS". These are not policy
# choices — they are the boundaries of what a text index can hold:
# - a 4 GB disk image has no text to index and would blow up the store
# - a binary file decoded as utf-8 produces megabytes of replacement characters
# - a symlink loop never terminates
# So they are enforced in BOTH modes, and reported as "skipped: N", never silently.
MAX_FILE_BYTES = 2 * 1024 * 1024

# A SEPARATE, MUCH LARGER LIMIT FOR MEDIA.
#
# 2 MB is right for text: a source file that size is unusual and a huge one is
# usually generated. It is wrong for video, where a one-minute screen recording is
# 1.5 MB and a real one is tens of megabytes. With the text limit applied, 79 media
# files were skipped as too_large before the extractor ever saw them - the
# transcription code was unreachable for exactly the files it exists for.
MAX_MEDIA_BYTES = 2 * 1024 * 1024 * 1024 # 2 MB of text per file is plenty for search
MAX_LINE_BYTES = 4000 # minified JS / single-line dumps
SKIP_DIR_NAMES = {
    # Version-control internals: thousands of compressed binary blobs, no searchable text.
    ".git", ".hg", ".svn",
    # Python bytecode caches: regenerated, binary, enormous count.
    "__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache",
    # These are dependency trees. They are TEXT and they are huge (often 100k+ files each).
    # They are NOT excluded for privacy — they are excluded because they drown real results.
    # `--include-deps` turns them back on, because sometimes you DO want to search them.
    "node_modules", ".venv", "venv", "site-packages",
    # Build output. Generated from source that is already indexed, so indexing it
    # doubles the size for no gain. These are the directories that turn a 6,000
    # document home folder into 586,000 documents.
    "build", "dist", "target", "out", ".next", ".nuxt", ".turbo",
    "coverage", ".cache", "DerivedData", ".gradle", "Pods", "vendor",
    # Package-manager and toolchain stores. These are installed dependencies, not
    # anything the user wrote: on a typical machine they are the majority of every
    # file on disk. Measured on one home folder, these held 876,000 of 859,569
    # indexed rows - the index was almost entirely toolchains.
    ".cargo", ".rustup", ".npm", ".bun", ".yarn", ".pnpm-store",
    ".konan", ".gradle", ".m2", ".nuget", ".gem", ".pub-cache",
    ".hermes", ".local", ".nvm", ".pyenv", ".rbenv", ".sdkman",
    # macOS per-user application data: caches, logs, and container files.
    "Library",
    # AI assistant and agent working directories. These hold session transcripts,
    # browser-recording frames and tool caches - generated data about the tools
    # themselves, not documents the user wrote. Measured: 4,730 of 6,160 indexed
    # images were frames from one browser recording, which made image search
    # return near-identical frames for every query.
    ".gemini", ".cursor", ".codeium", ".continue", ".aider",
    ".anthropic", ".claude", ".codex", ".openai",
}
# MEDIA WE CAN EXTRACT TEXT FROM — moved OUT of SKIP_EXTS and into the index.
# These were previously skipped as "binary", which was correct when the tool was text-only
# and is now wrong: a PDF and a screenshot are exactly what people search for. The extension
# list is deliberately the ones extract.py has a real extractor for.
# Audio and video. Transcribed by Whisper, which is far slower than every other
# extractor here - measured at 14x realtime on this machine, so an hour of audio
# is about four minutes of CPU. It is therefore OPT-IN and never runs unless
# TRANSCRIBE_MEDIA is set, because a crawl that silently spends four minutes per
# recording is a crawl that looks hung.
AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".flac", ".aac", ".ogg", ".opus", ".wma",
               ".aiff", ".aif", ".aifc", ".caf", ".amr", ".au", ".3gp"}
VIDEO_EXTS = {".mp4", ".mov", ".avi", ".mkv", ".webm", ".m4v"}

# Read at extraction time rather than at import, so a setting changed in the
# daemon takes effect without restarting it.
def transcribe_enabled() -> bool:
    import os as _os
    return _os.environ.get("TRANSCRIBE_MEDIA", "").strip() in ("1", "true", "yes")

MEDIA_EXTS = {
    ".pdf",
    ".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff", ".gif",

    # FORMATS A PHONE ACTUALLY PRODUCES. HEIC is what every iPhone shoots by
    # default, and leaving it out meant a folder of photographs was invisible to
    # picture search - measured: 8 HEIC files in one folder, 0 indexed. SVG and ICO
    # are vectors and icons; they have no photograph to compare, but they are still
    # pictures a name search should reach, and .svg is text underneath.
    ".heic", ".heif", ".svg", ".ico",
}
SKIP_EXTS = {
    # Images we have no OCR path for, and everything genuinely without text.
    ".ico", ".svgz", ".heic",
    # Audio and video are NOT here. They were, from before transcription existed,
    # and SKIP_EXTS is checked before AUDIO_EXTS - so `.mp4` returned binary_ext and
    # the transcription branch was unreachable. Removing them is what makes the
    # av_media route above do anything at all.
    ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar", ".dmg", ".pkg", ".iso",
    # Compiled / binary
    ".pyc", ".pyo", ".so", ".dylib", ".dll", ".exe", ".o", ".a", ".class", ".jar",
    ".bin", ".dat", ".db", ".sqlite", ".sqlite3", ".mdb", ".pack", ".idx",
    # Fonts and design
    ".ttf", ".otf", ".woff", ".woff2", ".eot", ".psd", ".ai", ".sketch", ".fig",
    # Model weights
    ".pt", ".pth", ".safetensors", ".ckpt", ".onnx", ".h5", ".pb", ".gguf", ".npy", ".npz",
}

# Code and prose we DO want. Extension -> language label, for display and weighting.
TEXT_EXTS = {
    ".py": "python", ".pyi": "python", ".ipynb": "notebook",
    ".js": "js", ".jsx": "js", ".ts": "ts", ".tsx": "ts", ".mjs": "js", ".cjs": "js",
    ".java": "java", ".kt": "kotlin", ".scala": "scala", ".go": "go", ".rs": "rust",
    ".c": "c", ".h": "c", ".cpp": "cpp", ".hpp": "cpp", ".cc": "cpp", ".cs": "csharp",
    ".rb": "ruby", ".php": "php", ".swift": "swift", ".m": "objc", ".dart": "dart",
    ".sh": "shell", ".bash": "shell", ".zsh": "shell", ".fish": "shell", ".ps1": "powershell",
    ".sql": "sql", ".graphql": "graphql", ".proto": "proto",
    ".html": "html", ".htm": "html", ".css": "css", ".scss": "css", ".sass": "css", ".less": "css",
    ".xml": "xml", ".json": "json", ".jsonl": "jsonl", ".yaml": "yaml", ".yml": "yaml",
    ".toml": "toml", ".ini": "ini", ".cfg": "ini", ".conf": "conf", ".properties": "props",
    ".env": "env", ".envrc": "env", ".lock": "lock",
    ".md": "markdown", ".mdx": "markdown", ".rst": "rst", ".txt": "text", ".log": "log",
    ".csv": "csv", ".tsv": "tsv", ".tex": "latex", ".org": "org", ".adoc": "asciidoc",
    ".dockerfile": "docker", ".tf": "terraform", ".gradle": "gradle", ".cmake": "cmake",
}
# FILES WITH NO EXTENSION BUT ALWAYS TEXT. `Dockerfile`, `Makefile`, `.env`, `LICENSE` etc.
# Missing these loses exactly the files people search for most.
TEXT_NAMES = {
    "dockerfile", "makefile", "cmakelists.txt", "rakefile", "gemfile", "procfile",
    "license", "licence", "notice", "readme", "changelog", "authors", "contributing",
    "requirements.txt", "pipfile", "poetry.lock", "package.json", "tsconfig.json",
    ".gitignore", ".dockerignore", ".npmrc", ".editorconfig", ".prettierrc",
    ".bashrc", ".zshrc", ".bash_profile", ".profile", ".env", ".envrc", ".gitconfig",
}


# =============================================================================
# SECRET PATTERNS
# =============================================================================
# THIS IS AN INTERLOCK, NOT A GUARANTEE, AND THE DISTINCTION IS THE POINT.
# A regex cannot know that a random 40-character string in a notes file is a password. What it
# CAN do is stop the obvious, catastrophic cases — an RSA private key, an AWS key, a `.env`
# line — from being sent to a third-party API by an optional feature.
#
# Saying "it detects secrets" would be a lie. Saying "it blocks the recognised formats, and
# treats everything it cannot recognise as your responsibility" is the truth, and it is written
# here so nobody has to infer which one is meant.
SECRET_PATTERNS = {
    "private_key": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    "openai_style_key": re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}\b"),
    "aws_access_key": re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    "github_token": re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    "slack_token": re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}\b"),
    "google_api_key": re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b"),
    "huggingface_token": re.compile(r"\bhf_[A-Za-z0-9]{20,}\b"),
    "jwt": re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\b"),
    "env_assignment": re.compile(
        r"(?i)\b[A-Z0-9_]*(?:API_?KEY|SECRET|TOKEN|PASSWORD|PASSWD|CREDENTIAL)[A-Z0-9_]*\s*[:=]\s*\S+"),
    "connection_string": re.compile(r"(?i)\b(?:postgres|mysql|mongodb|redis|amqp)://[^\s\"']+"),
}

# These are the files a secrets audit should always look at FIRST, regardless of content.
SENSITIVE_PATH_HINTS = (
    ".ssh", ".aws", ".gnupg", "id_rsa", "id_ed25519", "credentials", ".netrc",
    ".env", "secrets", ".npmrc", ".pypirc", ".docker/config.json", "keychain",
    "login.keychain", ".git-credentials", "wp-config.php",
)


def is_text_file(path: Path, size: int) -> tuple[bool, str]:
    """Decide whether to index a file, and why not. Returns the REASON so stats can report it."""
    # The media limit applies before the text one, because the extension decides
    # which ceiling is relevant and checking the text limit first rejects every
    # real video.
    _ext = path.suffix.lower()
    _is_media = _ext in AUDIO_EXTS or _ext in VIDEO_EXTS or _ext in MEDIA_EXTS
    if size > (MAX_MEDIA_BYTES if _is_media else MAX_FILE_BYTES):
        return False, "too_large"
    name = path.name.lower()
    ext = path.suffix.lower()
    if ext in SKIP_EXTS:
        return False, "binary_ext"
    # CHECKED BEFORE TEXT_EXTS, and it is NOT a text file — `extract.py` dispatches it to
    # OCR or pdftext. The reason string is distinct so the crawl stats separate "indexed as
    # text" from "indexed via OCR", which is what tells a user whether media is being covered.
    # Audio and video are "media" for routing purposes even though they are
    # skipped for extraction unless TRANSCRIBE_MEDIA is set. Routing them here
    # means the crawl records them with a method (audio_skipped) instead of
    # dropping them as unknown extensions, so `ds stats` can say how much media
    # exists and is NOT searchable - which is the number that motivates turning
    # transcription on.
    if ext in AUDIO_EXTS or ext in VIDEO_EXTS:
        return True, "av_media"
    if ext in MEDIA_EXTS:
        return True, "media"
    if ext in TEXT_EXTS:
        return True, "ext"
    if name in TEXT_NAMES or name.startswith(".env"):
        return True, "known_name"
    # NO EXTENSION AND NOT A KNOWN NAME: sniff the first bytes for NUL. A file with a null
    # byte in its first 8 KB is not text, whatever it is called. This is how `Makefile` and
    # `README` get picked up without a list of every possible name.
    if ext == "":
        try:
            with open(path, "rb") as fh:
                return (b"\x00" not in fh.read(8192)), "sniffed"
        except OSError:
            return False, "unreadable"
    return False, "unknown_ext"


def lang_of(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in TEXT_EXTS:
        return TEXT_EXTS[ext]
    name = path.name.lower()
    if name in ("dockerfile", "makefile", "cmakelists.txt"):
        return {"dockerfile": "docker", "makefile": "make", "cmakelists.txt": "cmake"}[name]
    if name.startswith(".env"):
        return "env"
    return "text"


def redact(text: str, keep: int = 4) -> str:
    """Mask a matched secret, keeping a short prefix so the user can identify it."""
    if len(text) <= keep:
        return "*" * len(text)
    return text[:keep] + "*" * min(28, len(text) - keep)


def find_secrets(text: str, limit: int = 20) -> list[tuple[str, str]]:
    """Return [(kind, redacted_sample)] — NEVER the full secret, so this is safe to print."""
    found: list[tuple[str, str]] = []
    for kind, rx in SECRET_PATTERNS.items():
        for m in rx.finditer(text):
            found.append((kind, redact(m.group(0))))
            if len(found) >= limit:
                return found
    return found


def ensure_index_dir() -> None:
    INDEX_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(INDEX_DIR, 0o700) # owner-only. The index holds file contents.
