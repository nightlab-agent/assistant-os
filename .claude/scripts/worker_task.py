"""Run free / cheap models as workers. The assistant hands out the job, VERIFIES the answer and
writes to the folder itself. A worker never touches a file: it runs in an empty temporary
directory and sees only the text it was given.

  python worker_task.py run --task "short label" --prompt "..." [--file F ...] [--prompt-file F]
        [--kind read|classify|extract|code|reason] [--backend auto|opencode|api] [--model M]
        [--timeout 300] [--cross]
  python worker_task.py check              which channel is up (sends one tiny request each)
  python worker_task.py rate <id> good|partial|bad [--note "..."]   the assistant's verdict
  python worker_task.py stats [--days 7]
  python worker_task.py nudge              (PreToolUse hook on Agent|Task) remind: try a worker first

Channels:
  opencode  the OpenCode CLI (https://opencode.ai) and its free models. No key needed.
  api       any OpenAI-compatible endpoint, configured in .claude/workers.json:
            {"api": {"url": "https://host/v1", "key_file": "~/.config/my-key", "models": {"default": "model-id"}}}
            The key lives OUTSIDE this folder and is never written into it.
Model choice per job kind is in .claude/workers.json ({"models": {"opencode": {"default": "...",
"classify": "..."}}}); change it when measurements say so.

PRIVACY: the text you send goes to a third party. Files under private/, notes with
`visibility: private`, and anything that looks like a secret are REFUSED. Employer or customer
documents must not be sent - the script cannot know that, the one handing out the job does.
Log: .claude/.state/worker-log.jsonl · output: .claude/.state/worker-out/<id>.md (both git-ignored).
"""
import argparse
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lib  # noqa: E402

LOG = os.path.join(lib.STATE_DIR, "worker-log.jsonl")
OUT_DIR = os.path.join(lib.STATE_DIR, "worker-out")
CONFIG = os.path.join(lib.CLAUDE_DIR, "workers.json")
MAX_CHARS = 600000
_CTRL_TABLE = {c: None for c in list(range(0, 32)) + [127] if c not in (9, 10, 13)}
KINDS = ("read", "classify", "extract", "code", "reason")
BLOCK_PATH = re.compile(r"(^|/)(private|\.ssh|\.aws|\.gnupg)(/|$)|settings\.local\.json$|\.env(\.|$)|auth\.json$")
GUARD = ("You are a worker. You have no tools and no memory; you see only this text. Answer only from "
         "the given material. If the material is missing or the task does not fit it, do not invent: "
         "say what is missing. Follow the requested output format exactly.\n\n")
VERDICTS = ("good", "partial", "bad")


def config():
    # Free model ids change often: run `opencode models` and set yours in .claude/workers.json.
    cfg = {"order": ["opencode", "api"],
           "models": {"opencode": {"default": "opencode/deepseek-v4.1-flash-free"}}}
    user = lib.read_json(CONFIG)
    for k, v in user.items():
        if isinstance(v, dict) and isinstance(cfg.get(k), dict):
            cfg[k].update(v)
        else:
            cfg[k] = v
    return cfg


def opencode_exe():
    exe = shutil.which("opencode") or shutil.which("opencode-cli")
    if exe:
        return exe
    found = sorted(glob.glob(os.path.join(os.environ.get("APPDATA", "") or "~", "ai.opencode.desktop", "cli",
                                          "*", "opencode-cli.exe")))
    found += sorted(glob.glob(os.path.expanduser("~/.opencode/bin/opencode")))
    return found[-1] if found else None


def api_cfg():
    a = config().get("api") or {}
    if not a.get("url") or not a.get("key_file"):
        return None
    key = lib.read_text(os.path.expanduser(a["key_file"]), "").strip()
    return dict(a, key=key) if key else None


def why_missing(backend):
    """The next step for the user, not just "missing"."""
    if backend == "opencode":
        return "CLI not found: install OpenCode (https://opencode.ai)"
    try:
        with open(CONFIG, encoding="utf-8-sig") as f:
            a = (json.load(f) or {}).get("api") or {}
    except FileNotFoundError:
        a = {}
    except ValueError as e:
        return ".claude/workers.json is not valid JSON: %s" % e
    for k in ("url", "key_file"):
        if not a.get(k):
            return "not configured: no api.%s in .claude/workers.json" % k
    path = os.path.expanduser(a["key_file"])
    return "key file %s: %s" % ("is empty" if os.path.exists(path) else "not found", path)


def available():
    return {"opencode": bool(opencode_exe()), "api": bool(api_cfg())}


def refuse(path, text):
    """Should this file stay home? Returns the reason or None."""
    if BLOCK_PATH.search(path.replace("\\", "/")):
        return "sensitive path"
    if re.search(r"(?m)^visibility:\s*private", text[:2000]):
        return "visibility: private"
    if lib.has_secret(text):
        return "looks like it contains a secret (key/password)"
    return None


def build_prompt(a):
    prompt = lib.read_text(a.prompt_file) if a.prompt_file else (a.prompt or "")
    if not prompt.strip():
        raise SystemExit("--prompt or --prompt-file is required")
    if lib.has_secret(prompt):
        raise SystemExit("REFUSED: the prompt looks like it contains a secret")
    parts = [GUARD, "# Task\n", prompt.strip(), "\n"]
    for f in a.file or []:
        try:
            with open(f, encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError as e:
            raise SystemExit("cannot read --file %s: %s" % (f, e.strerror))
        why = refuse(os.path.abspath(f), text)
        if why:
            raise SystemExit("REFUSED (%s): %s" % (why, f))
        parts.append("\n# File: %s\n```\n%s\n```\n" % (os.path.basename(f), text))
    # control characters (form feed from PDF text...) make the CLI treat the attachment as binary
    # and drop it; the worker then says "no file was given". Tab / LF / CR stay.
    full = "".join(parts).translate(_CTRL_TABLE)
    if len(full) > MAX_CHARS:
        raise SystemExit("too big: %d chars (limit %d). Split the input." % (len(full), MAX_CHARS))
    return full


def run_opencode(full, model, timeout):
    exe = opencode_exe()
    if not exe:
        return None, why_missing("opencode"), {}
    work = tempfile.mkdtemp(prefix="worker-")   # empty directory: the worker cannot see this folder
    try:
        pf = os.path.join(work, "task.md")
        lib.write_text(pf, full)
        cmd = [exe, "run", "--format", "json", "-m", model, "-f", pf,
               "Do the task in the attached file task.md. Do not use tools; answer directly."]
        p = subprocess.run(cmd, cwd=work, capture_output=True, timeout=timeout,
                           creationflags=lib.NO_WINDOW, stdin=subprocess.DEVNULL)
        text, usage = [], {}
        for line in p.stdout.decode("utf-8", "replace").split("\n"):
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            part = ev.get("part") or {}
            if ev.get("type") == "text" and part.get("text"):
                text.append(part["text"])
            elif ev.get("type") == "step_finish":
                usage = part.get("tokens") or usage
            elif ev.get("type") == "error":
                return None, json.dumps(ev, ensure_ascii=False)[:300], {}
        out = "".join(text).strip()
        if not out:
            return None, (p.stderr.decode("utf-8", "replace").strip()[-300:] or "empty answer"), usage
        return out, "", {"in": usage.get("input"), "out": usage.get("output")}
    except subprocess.TimeoutExpired:
        return None, "timed out (%ds)" % timeout, {}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def run_api(full, model, timeout):
    a = api_cfg()
    if not a:
        return None, why_missing("api"), {}
    body = {"model": model, "temperature": 0.2, "messages": [{"role": "user", "content": full}]}
    req = urllib.request.Request(a["url"].rstrip("/") + "/chat/completions",
                                 data=json.dumps(body).encode("utf-8"),
                                 headers={"Authorization": "Bearer " + a["key"],
                                          "Content-Type": "application/json", "User-Agent": "worker-task/1"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        return None, "HTTP %d: %s" % (e.code, e.read().decode("utf-8", "replace")[:200]), {}
    except Exception as e:   # noqa: BLE001
        return None, str(e)[:200], {}
    out = ((d.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    u = d.get("usage") or {}
    if not out.strip():
        return None, "empty answer", {}
    return out.strip(), "", {"in": u.get("prompt_tokens"), "out": u.get("completion_tokens")}


RUNNERS = {"opencode": run_opencode, "api": run_api}


def model_for(backend, kind, override=None):
    if override:
        return override
    m = (config().get("models") or {}).get(backend) or {}
    if backend == "api" and not m:
        m = (config().get("api") or {}).get("models") or {}
    return m.get(kind) or m.get("default")


def one_run(a, full, exclude=()):
    up = available()
    order = [a.backend] if a.backend != "auto" else [b for b in config()["order"] if up.get(b)]
    order = [b for b in order if b not in exclude]
    errors = []
    for b in order:
        model = model_for(b, a.kind, a.model)
        if not model:
            errors.append("%s: no model configured" % b)
            continue
        t0 = time.time()
        out, err, usage = RUNNERS[b](full, model, a.timeout)
        row = {"id": time.strftime("%m%d-%H%M%S-") + uuid.uuid4().hex[:4], "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
               "task": a.task, "kind": a.kind, "backend": b, "model": model, "chars": len(full),
               "seconds": round(time.time() - t0, 1), "ok": bool(out), "error": err or None, "usage": usage}
        lib.append_jsonl(LOG, row)
        if out:
            lib.write_text(os.path.join(OUT_DIR, row["id"] + ".md"), out + "\n")
            return row, out
        errors.append("%s/%s: %s" % (b, model, err))
        sys.stderr.write("failed -> %s/%s: %s\n" % (b, model, err))
    raise SystemExit("ERROR: no channel answered. " + " | ".join(
        errors or ["%s: %s" % (b, why_missing(b)) for b in RUNNERS]))


def cmd_run(a):
    full = build_prompt(a)
    row, out = one_run(a, full)
    print(out)
    print("\n[worker %s · %s · %s · %ss · verify, then: worker_task.py rate %s good|partial|bad]"
          % (row["id"], row["backend"], row["model"], row["seconds"], row["id"]))
    if a.cross:
        try:
            row2, out2 = one_run(a, full, exclude=(row["backend"],))
            same = re.sub(r"\s+", " ", out).strip() == re.sub(r"\s+", " ", out2).strip()
            print("\n===== second opinion (%s · %s) — %s =====\n%s" % (
                row2["backend"], row2["model"], "SAME" if same else "DIFFERENT: open the source", out2))
        except SystemExit as e:
            print("\n(second opinion unavailable: %s)" % e)
    return 0


def cmd_check(a):
    up = available()
    for b in ("opencode", "api"):
        if not up[b]:
            print("%-9s MISSING (%s)" % (b, why_missing(b)))
            continue
        model = model_for(b, "read")
        t0 = time.time()
        out, err, _ = RUNNERS[b]("Reply with exactly: OK", model, 90) if model else (None, "no model", {})
        print("%-9s %s  %s  %ds  %s" % (b, "OK " if out else "ERR", model, time.time() - t0, "" if out else err[:120]))
    return 0


def cmd_rate(a):
    rows = lib.read_jsonl(LOG)
    if not any(r.get("id") == a.id for r in rows):
        print("no such job: %s" % a.id)
        return 1
    lib.append_jsonl(LOG, {"rate": a.id, "verdict": a.verdict, "note": a.note or "",
                           "ts": time.strftime("%Y-%m-%dT%H:%M:%S")})
    print("recorded: %s -> %s" % (a.id, a.verdict))
    return 0


def summary(days=7):
    since = time.time() - days * 86400
    rows = lib.read_jsonl(LOG)
    rates = {r["rate"]: r["verdict"] for r in rows if r.get("rate")}
    jobs = [r for r in rows if r.get("id") and time.mktime(time.strptime(r["ts"], "%Y-%m-%dT%H:%M:%S")) >= since]
    ok = [r for r in jobs if r.get("ok")]
    return {"jobs": len(jobs), "ok": len(ok), "rated": sum(1 for r in ok if r["id"] in rates),
            "bad": sum(1 for r in ok if rates.get(r["id"]) == "bad"), "rows": jobs, "rates": rates}


def cmd_stats(a):
    s = summary(a.days)
    print("last %d days: %d jobs, %d answered, %d rated, %d bad" % (a.days, s["jobs"], s["ok"], s["rated"], s["bad"]))
    by = {}
    for r in s["rows"]:
        k = "%s · %s" % (r["backend"], r["model"])
        d = by.setdefault(k, {"ok": 0, "err": 0, "good": 0, "partial": 0, "bad": 0, "sec": 0.0})
        d["ok" if r.get("ok") else "err"] += 1
        d["sec"] += r.get("seconds") or 0
        v = s["rates"].get(r["id"])
        if v:
            d[v] += 1
    for k, d in by.items():
        print("  %-48s ok %d · err %d · good %d · partial %d · bad %d · avg %ds" % (
            k, d["ok"], d["err"], d["good"], d["partial"], d["bad"], d["sec"] / max(1, d["ok"] + d["err"])))
    return 0


def cmd_nudge(a):
    """PreToolUse on Agent|Task: a reminder, never a block. Once per session."""
    def body():
        data = lib.read_hook_input()
        mark = os.path.join(lib.STATE_DIR, "worker-nudge-" + lib.session_id(data))
        if os.path.exists(mark) or not any(available().values()):
            return
        lib.write_text(mark, "1")
        lib.emit("PreToolUse", "[Workers] A sub-agent is about to start. If the job is long reading, counting, "
                 "classifying, extraction or mechanical conversion, a free worker does it without spending "
                 "Claude quota: `python .claude/scripts/worker_task.py run --task \"...\" --kind read "
                 "--file <f> --prompt \"...\"`, then verify and `rate`. Use a Claude sub-agent when the job "
                 "needs tools or judgement. Details: orchestrate skill.")
    return lib.safe_main("worker-nudge", body)


def main(argv):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd")
    r = sub.add_parser("run")
    r.add_argument("--task", required=True)
    r.add_argument("--prompt")
    r.add_argument("--prompt-file")
    r.add_argument("--file", action="append")
    r.add_argument("--kind", choices=KINDS, default="read")
    r.add_argument("--backend", choices=("auto", "opencode", "api"), default="auto")
    r.add_argument("--model")
    r.add_argument("--timeout", type=int, default=300)
    r.add_argument("--cross", action="store_true", help="ask a second channel too and compare")
    sub.add_parser("check")
    ra = sub.add_parser("rate")
    ra.add_argument("id")
    ra.add_argument("verdict", choices=VERDICTS)
    ra.add_argument("--note")
    st = sub.add_parser("stats")
    st.add_argument("--days", type=int, default=7)
    sub.add_parser("nudge")
    a = ap.parse_args(argv)
    fn = {"run": cmd_run, "check": cmd_check, "rate": cmd_rate, "stats": cmd_stats, "nudge": cmd_nudge}.get(a.cmd)
    if not fn:
        print(__doc__)
        return 1
    return fn(a)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
