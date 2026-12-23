"""Health check of the whole system. Read-only: it reports, it does not fix.

  python doctor.py            every check, one line each; exit 1 if any FAIL
  python doctor.py --json

Checks are done by OUTSIDE OBSERVATION where possible: a hook is run the way Claude Code runs it
(stdin JSON, project directory) and its real output is inspected - a component's own "I am fine"
is not evidence. (A health check once passed 8/8 while the log it guarded had never been written.)
"""
import json
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lib  # noqa: E402


def run_hook(script, args, payload):
    """Run a hook like the harness does. Returns (rc, parsed json or None, stderr tail)."""
    env = dict(os.environ, CLAUDE_PROJECT_DIR=lib.ROOT, ASSISTANT_NO_JOBS="1", ASSISTANT_PROBE="1",
               PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    env.pop(lib.ENV_GUARD, None)
    try:
        r = subprocess.run([sys.executable, os.path.join(lib.SCRIPTS, script)] + args, cwd=lib.ROOT, env=env,
                           input=json.dumps(payload).encode("utf-8"), capture_output=True, timeout=40,
                           creationflags=lib.NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, None, str(e)
    out = r.stdout.decode("utf-8", "replace").strip()
    try:
        return r.returncode, (json.loads(out) if out else None), r.stderr.decode("utf-8", "replace")[-200:]
    except ValueError:
        return r.returncode, None, "output is not JSON: " + out[:120]


def checks():
    out = []

    def add(name, ok, detail="", warn=False):
        out.append({"check": name, "status": "ok" if ok else ("warn" if warn else "FAIL"), "detail": detail})

    cfg = lib.config()
    add("installed", bool(cfg), "version %s" % cfg.get("version") if cfg else "run the setup skill")
    if not cfg:
        return out
    import machine
    import setup
    mods = setup.enabled_modules(cfg)
    add("modules", True, ", ".join(mods))

    for f in ("Core.md", "Last-Session.md", "Threads.md", "Rules.md"):
        p = os.path.join(lib.MEMORY_DIR, f)
        add("memory/" + f, os.path.exists(p) and os.path.getsize(p) > 0, "" if os.path.exists(p) else "missing")

    problems = machine.check()
    add("machine manifest + settings", not problems, "; ".join(problems))

    settings = lib.read_json(os.path.join(lib.CLAUDE_DIR, "settings.local.json"))
    n = sum(len(g.get("hooks") or []) for v in (settings.get("hooks") or {}).values() for g in v)
    want = len(machine.hook_defs())
    add("hooks registered", n == want and n > 0, "%d in settings, %d defined" % (n, want))

    missing = [h["script"] for h in machine.hook_defs() if not os.path.exists(os.path.join(lib.SCRIPTS, h["script"]))]
    add("hook scripts exist", not missing, ", ".join(sorted(set(missing))))

    sid = "doctor-%d" % time.time()
    rc, js, err = run_hook("hook.py", ["start"], {"session_id": sid})
    ctx = ((js or {}).get("hookSpecificOutput") or {}).get("additionalContext", "")
    add("SessionStart injects the bridge", rc == 0 and "[Memory - Last Session]" in ctx,
        "%d chars injected" % len(ctx) if ctx else (err or "no output"))
    add("SessionStart under the 10K cap", len(ctx) < 10000, "%d chars" % len(ctx))
    for part in ("threads", "rules"):
        rc, js, err = run_hook("session_context.py", [part], {"session_id": sid})
        c = ((js or {}).get("hookSpecificOutput") or {}).get("additionalContext", "")
        add("SessionStart " + part, rc == 0 and len(c) < 10000, "%d chars" % len(c) if c else "empty", warn=not c and rc == 0)
    rc, js, err = run_hook("guard.py", ["pre"], {"session_id": sid, "tool_name": "Bash", "dry_run": True,
                                                  "tool_input": {"command": "git push --force origin main"}})
    dec = ((js or {}).get("hookSpecificOutput") or {}).get("permissionDecision")
    add("guard stops a force push", dec in ("ask", "deny"), "decision: %s" % dec)
    rc, js, err = run_hook("recall.py", [], {"session_id": sid, "prompt": "heredoc python write file escape backslash"})
    c = ((js or {}).get("hookSpecificOutput") or {}).get("additionalContext", "")
    add("recall finds a lesson", "heredoc-escape-corruption" in c, "%d chars" % len(c),
        warn=not os.path.exists(os.path.join(lib.LESSONS_DIR, "heredoc-escape-corruption.md")))
    for leftover in ("session/start-" + sid, "session/count-" + sid, "recall-seen/%s.json" % sid):
        try:
            os.remove(os.path.join(lib.STATE_DIR, leftover))
        except OSError:
            pass
    # the doctor's own recall call must not count as an injection
    rl = os.path.join(lib.LOG_DIR, "recall", lib.month(), lib.machine_name() + ".jsonl")
    if os.path.exists(rl):
        keep = [l for l in lib.read_text(rl, "").splitlines() if sid not in l]
        lib.write_text(rl, "\n".join(keep) + ("\n" if keep else ""))

    health = lib.read_health()
    add("background health", not health, "; ".join("[%s] %s" % (e.get("source"), e.get("message")) for e in health[:5]))

    import session_close
    for name in ("Last-Session.md", "Threads.md"):
        size = len(lib.read_text(os.path.join(lib.MEMORY_DIR, name), ""))
        add("size " + name, size <= session_close.limit(name) * 2,
            "%d chars (archive limit %d): session_close.py archive --apply" % (size, session_close.limit(name)),
            warn=True)

    index = lib.read_text(os.path.join(lib.LESSONS_DIR, "INDEX.md"), "")
    lessons = [f[:-3] for f in os.listdir(lib.LESSONS_DIR) if f.endswith(".md") and f != "INDEX.md"] \
        if os.path.isdir(lib.LESSONS_DIR) else []
    unindexed = [l for l in lessons if "(%s.md)" % l not in index]
    add("lessons indexed", not unindexed, "not in INDEX.md: " + ", ".join(unindexed[:6]) if unindexed else
        "%d lessons" % len(lessons), warn=True)

    if "project-cards" in mods:
        import project_context
        pr = project_context.check()
        add("project registry", not pr, "; ".join(pr[:4]), warn=True)
    if "workers" in mods:
        import worker_task
        up = worker_task.available()
        add("worker channel", any(up.values()), "opencode: %s, api: %s" % (up["opencode"], up["api"]), warn=True)
    if "sync" in mods:
        import git_sync
        bad = git_sync.tracks_template()
        add("sync remote is private", not bad,
            "branch tracks the public template: add your own private remote" if bad else "")
    if "mcp-hub" in mods:
        import mcp_hub
        s = mcp_hub.status()
        if not s["servers"] and not s["hub_registered"]:      # nothing moved yet, or everything restored
            add("mcp hub running", True, "not needed: no server is behind the hub")
        else:
            add("mcp hub running", s["running"], "binary: %s, servers: %d" % (s["binary"] or "missing", len(s["servers"])),
                warn=True)
    return out


def main(argv):
    res = checks()
    if "--json" in argv:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        for r in res:
            print("%-5s %-34s %s" % (r["status"], r["check"], r["detail"]))
        bad = sum(1 for r in res if r["status"] == "FAIL")
        warn = sum(1 for r in res if r["status"] == "warn")
        print("\n%d checks: %d ok, %d warn, %d FAIL" % (len(res), len(res) - bad - warn, warn, bad))
    return 1 if any(r["status"] == "FAIL" for r in res) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
