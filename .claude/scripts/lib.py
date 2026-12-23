"""Shared layer for every script: paths, UTF-8 file IO, locks, health log, hook IO,
background spawn, `claude -p` calls, secret detection.

Standard library only. Works on Windows, macOS and Linux.
Everything lives inside ROOT (the folder that holds `.claude/`). Nothing is written outside it.
"""
import io
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import time

SCRIPTS = os.path.dirname(os.path.abspath(__file__))
CLAUDE_DIR = os.path.dirname(SCRIPTS)
ROOT = os.environ.get("ASSISTANT_ROOT") or os.path.dirname(CLAUDE_DIR)
if os.environ.get("ASSISTANT_ROOT"):
    CLAUDE_DIR = os.path.join(ROOT, ".claude")

STATE_DIR = os.path.join(CLAUDE_DIR, ".state")          # machine-local, git-ignored
MEMORY_DIR = os.path.join(ROOT, "memory")               # Core, Last-Session, Threads, Rules, Journal
LESSONS_DIR = os.path.join(MEMORY_DIR, "lessons")       # one lesson per file + INDEX.md
ARCHIVE_DIR = os.path.join(MEMORY_DIR, "archive")
LOG_DIR = os.path.join(ROOT, "log")                     # append-only records (jsonl / md)
INBOX_DIR = os.path.join(ROOT, "inbox")
NOTES_DIR = os.path.join(ROOT, "notes")
HEALTH_PATH = os.path.join(STATE_DIR, "health.json")
INSTALLED = os.path.join(CLAUDE_DIR, "installed.json")
HOOK_LIMIT = 9500    # Claude Code caps additionalContext at 10,000 chars PER HOOK;
                     # past that the whole text goes to a file and only a preview is injected.
ENV_GUARD = "ASSISTANT_INVOKED_BY"
NO_WINDOW = 0x08000000 if os.name == "nt" else 0

for _s in (sys.stdout, sys.stderr):
    if _s is not None and hasattr(_s, "reconfigure"):
        try:
            _s.reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            pass


# ---------------------------------------------------------------- files
def read_text(path, default=None):
    try:
        with io.open(path, "r", encoding="utf-8-sig") as f:
            return f.read()
    except (OSError, UnicodeDecodeError):
        if default is None:
            raise
        return default


def write_text(path, text):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with io.open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def append_jsonl(path, row):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with io.open(path, "a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def read_jsonl(path):
    rows = []
    for line in read_text(path, "").splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows


def read_json(path, default=None):
    try:
        return json.loads(read_text(path))
    except (OSError, ValueError, UnicodeDecodeError):
        return {} if default is None else default


def write_json(path, obj):
    write_text(path, json.dumps(obj, ensure_ascii=False, indent=2) + "\n")


def frontmatter(text):
    """(dict, body). Flat `key: value` YAML only; nested keys are flattened by leaf name."""
    if not text.startswith("---"):
        return {}, text
    end = text.find("\n---", 3)
    if end < 0:
        return {}, text
    meta = {}
    for line in text[3:end].splitlines():
        m = re.match(r"^\s*([A-Za-z_][\w-]*):\s*(.*)$", line)
        if m and m.group(2).strip():
            meta[m.group(1)] = m.group(2).strip().strip("'\"")
    return meta, text[end + 4:].lstrip("\n")


# ---------------------------------------------------------------- identity / config
def machine_name():
    return re.sub(r"[^A-Za-z0-9]+", "", platform.node())[:12] or "machine"


def os_name():
    return {"Windows": "windows", "Darwin": "macos"}.get(platform.system(), "linux")


def config():
    """installed.json: {version, modules: [...], assistant_name, user_name, language, upstream}."""
    return read_json(INSTALLED)


def enabled(module):
    return module in (config().get("modules") or [])


def today():
    return time.strftime("%Y-%m-%d")


def month():
    return time.strftime("%Y-%m")


# ---------------------------------------------------------------- locks / health
def _rmdir(path):
    try:   # cloud-synced folders sometimes mark directories read-only
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
    except OSError:
        pass
    os.rmdir(path)


def acquire_lock(name, stale_seconds=600):
    os.makedirs(STATE_DIR, exist_ok=True)
    lock = os.path.join(STATE_DIR, "lock-" + name)
    try:
        os.mkdir(lock)
        return lock
    except FileExistsError:
        try:
            if time.time() - os.path.getmtime(lock) > stale_seconds:
                _rmdir(lock)
                os.mkdir(lock)
                return lock
        except OSError as e:   # never fail silently: a stuck lock once hid two days of lost logs
            write_health(name, False, "stale lock could not be removed: %s" % e)
        return None


def release_lock(lock):
    if lock and os.path.isdir(lock):
        try:
            _rmdir(lock)
        except OSError:
            pass


def write_health(source, ok, message=""):
    """Record (ok=False) or clear (ok=True) a problem. Shown at the next session start."""
    entries = [e for e in read_json(HEALTH_PATH, []) if e.get("source") != source]
    if not ok:
        entries.append({"source": source, "message": str(message)[:300],
                        "ts": time.strftime("%Y-%m-%d %H:%M")})
    try:
        write_json(HEALTH_PATH, entries)
    except OSError:
        pass


def read_health():
    return read_json(HEALTH_PATH, [])


# ---------------------------------------------------------------- hook IO
def read_hook_input():
    """Hook stdin JSON. Tolerates a BOM and unescaped Windows backslashes."""
    try:
        raw = sys.stdin.buffer.read().decode("utf-8-sig") or "{}"
    except (OSError, AttributeError):
        return {}
    try:
        return json.loads(raw)
    except ValueError:
        try:
            return json.loads(re.sub(r'\\(?![\\"/bfnrtu])', r"\\\\", raw))
        except ValueError:
            return {}


def emit(event, text=None, **extra):
    """Print a hook result. `text` becomes additionalContext (trimmed to the per-hook cap)."""
    out = {"hookEventName": event}
    if text:
        if len(text) > HOOK_LIMIT:
            text = text[:HOOK_LIMIT - 20] + "\n...(trimmed)"
        out["additionalContext"] = text
    out.update(extra)
    if len(out) == 1:
        return
    sys.stdout.buffer.write(json.dumps({"hookSpecificOutput": out}, ensure_ascii=False).encode("utf-8"))
    sys.stdout.buffer.flush()


def session_id(data):
    sid = str(data.get("session_id") or os.path.basename(str(data.get("transcript_path") or ""))[:36])
    return re.sub(r"[^\w-]", "", sid)[:64] or "none"


def safe_main(source, fn):
    """Run a hook body. A hook never crashes the session: errors go to health.json, exit 0."""
    try:
        fn()
    except Exception as e:   # noqa: BLE001
        try:
            write_health(source, False, "%s: %s" % (type(e).__name__, e))
        except Exception:    # noqa: BLE001
            pass
    return 0


# ---------------------------------------------------------------- processes
def already_invoked():
    """True inside a background `claude -p` call we started: hooks must not re-trigger."""
    return os.environ.get(ENV_GUARD) is not None


def probing():
    """True when a health check runs a hook just to look at its output: one-shot state
    (pending warnings, suggestions) must not be consumed and nothing may be synced."""
    return os.environ.get("ASSISTANT_PROBE") is not None


def spawn_detached(script, args=None, mark=False):
    if probing():
        return False
    """Start a script from .claude/scripts in the background, detached from the hook process."""
    path = script if os.path.isabs(script) else os.path.join(SCRIPTS, script)
    if not os.path.exists(path):
        return False
    env = dict(os.environ)
    if mark:
        env[ENV_GUARD] = "lib"
    kwargs = {"cwd": ROOT, "env": env, "close_fds": True, "stdin": subprocess.DEVNULL,
              "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    exe = sys.executable
    if os.name == "nt":
        pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
        exe = pyw if os.path.exists(pyw) else sys.executable
        kwargs["creationflags"] = 0x00000008 | 0x08000000   # DETACHED_PROCESS | CREATE_NO_WINDOW
    else:
        kwargs["start_new_session"] = True
    try:
        subprocess.Popen([exe, path] + list(args or []), **kwargs)
        return True
    except OSError as e:
        write_health("spawn", False, "%s: %s" % (script, e))
        return False


def run_claude_p(prompt, model="haiku", timeout=90):
    """One-shot background model call with tools disabled. Returns (text, error)."""
    env = dict(os.environ)
    env[ENV_GUARD] = "lib"
    exe = shutil.which("claude") or "claude"
    try:
        # prompt via stdin: on Windows `claude` is a .cmd shim and cmd.exe cuts multi-line argv
        r = subprocess.run([exe, "-p", "--model", model, "--output-format", "text", "--tools="],
                           input=prompt, env=env, capture_output=True, timeout=timeout,
                           encoding="utf-8", errors="replace", creationflags=NO_WINDOW)
    except FileNotFoundError:
        return None, "claude CLI not on PATH"
    except subprocess.TimeoutExpired:
        return None, "claude -p timed out"
    except OSError as e:
        return None, "claude -p failed: %s" % e
    if r.returncode != 0:
        return None, "claude -p rc=%d: %s" % (r.returncode, (r.stderr or "")[:300])
    return r.stdout.strip(), None


# ---------------------------------------------------------------- secrets
SECRET_RE = re.compile(
    r"(sk-[A-Za-z0-9_-]{20,}|ghp_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,}|AKIA[0-9A-Z]{16}|"
    r"AIza[0-9A-Za-z_-]{30,}|xox[baprs]-[A-Za-z0-9-]{10,}|-----BEGIN [A-Z ]*PRIVATE KEY-----|"
    # Stripe / RevenueCat, Hugging Face, npm, Groq, xAI, Replicate, Docker Hub, Supabase, Google OAuth, NVIDIA
    r"\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{20,}|\bhf_[A-Za-z0-9]{30,}|\bnpm_[A-Za-z0-9]{30,}|"
    r"\bgsk_[A-Za-z0-9]{30,}|\bxai-[A-Za-z0-9]{30,}|\br8_[A-Za-z0-9]{30,}|\bdckr_pat_[A-Za-z0-9_-]{20,}|"
    r"\bsbp_[A-Za-z0-9]{30,}|\bya29\.[A-Za-z0-9_-]{30,}|\bnvapi-[A-Za-z0-9_-]{30,}|"
    r"\bBearer\s+[A-Za-z0-9._~+/-]{20,}|\b(?:AccountKey|SharedAccessKey)=[A-Za-z0-9+/]{20,}|"
    r"(?i:\b(password|passwd|secret|api[_-]?key|token)\b\s*[:=]\s*['\"]?[^\s'\"]{8,}))")


def has_secret(text):
    return bool(SECRET_RE.search(text or ""))


def arg(argv, name, default=None):
    return argv[argv.index(name) + 1] if name in argv and argv.index(name) + 1 < len(argv) else default
