"""Self-update: bring the system files to the latest published version, keep everything yours.

  python update.py check [--force]      is there a newer version? (network; cached for 24 h)
  python update.py apply [--from SRC]   update. SRC = git URL or local folder (default: upstream)
  python update.py rollback             restore the files replaced by the last `apply`
  python update.py brief                one line for session start (reads the cache only)

What is replaced (system-owned): .claude/scripts, .claude/modules, .claude/templates, .claude/tests,
.claude/modules.json, .claude/VERSION, README*.md, CHANGELOG.md, LICENSE, docs/.
What is merged: .claude/guards.json (new guard ids are added; yours are kept as they are).
What is never touched: memory/, notes/, inbox/, log/, private/, CLAUDE.md, installed.json,
settings.local.json, machines/, projects.json, hooks.local.json, tools.json, your own skills.

Every replaced file that differed is copied to .claude/.state/backup-<timestamp>/ first.
After copying: `setup.py apply` regenerates hooks and skills, then the tests run. If the tests
fail the update is NOT rolled back automatically; the output says how.
"""
import filecmp
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lib  # noqa: E402

SYSTEM_DIRS = [".claude/scripts", ".claude/modules", ".claude/templates", ".claude/tests", "docs"]
SYSTEM_FILES = [".claude/modules.json", ".claude/VERSION", ".claude/upstream.json", "README.md",
                "README.tr.md", "CHANGELOG.md", "LICENSE", "NOTICE"]
SKIP_NAMES = {"__pycache__", ".state"}
CACHE = os.path.join(lib.STATE_DIR, "update-check.json")
CHECK_EVERY = 24 * 3600


def upstream():
    repo = lib.config().get("upstream") or lib.read_json(os.path.join(lib.CLAUDE_DIR, "upstream.json")).get("repo")
    return (repo or "").strip().rstrip("/")


def local_version(root=None):
    return lib.read_text(os.path.join(root or lib.ROOT, ".claude", "VERSION"), "0.0.0").strip()


def vkey(v):
    return tuple(int(x) for x in re.findall(r"\d+", v)[:3]) or (0,)


def remote_version():
    """Reads only the public VERSION file. Sends nothing about you: generic User-Agent, no ids."""
    repo = upstream()
    m = re.match(r"https://github\.com/([^/]+/[^/]+?)(\.git)?$", repo)
    if not m:
        return None, "upstream is not a GitHub URL: %r" % repo
    for branch in ("main", "master"):
        url = "https://raw.githubusercontent.com/%s/%s/.claude/VERSION" % (m.group(1), branch)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "update-check"})
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.read().decode("utf-8").strip(), None
        except Exception as e:   # noqa: BLE001  (offline, 404, proxy...)
            err = str(e)
    return None, err


def check(force=False):
    cache = lib.read_json(CACHE)
    if not force and time.time() - cache.get("ts", 0) < CHECK_EVERY:
        return cache
    remote, err = remote_version()
    cache = {"ts": time.time(), "local": local_version(), "remote": remote, "error": err,
             "newer": bool(remote and vkey(remote) > vkey(local_version()))}
    lib.write_json(CACHE, cache)
    return cache


def brief():
    """Session-start line. Never touches the network: a stale cache triggers a background check."""
    cache = lib.read_json(CACHE)
    if time.time() - cache.get("ts", 0) > CHECK_EVERY and not lib.already_invoked():
        lib.spawn_detached("update.py", ["check"])
    if cache.get("newer") and vkey(cache.get("remote") or "0") > vkey(local_version()):
        return ("[Update] Version %s is available (installed: %s). Tell the user once; if they agree, "
                "use the `update` skill." % (cache["remote"], local_version()))
    return ""


def fetch(src, tmp):
    if os.path.isdir(src):
        return os.path.abspath(src), None
    dst = os.path.join(tmp, "src")
    try:
        r = subprocess.run(["git", "clone", "--depth", "1", src, dst], capture_output=True, timeout=180,
                           encoding="utf-8", errors="replace", creationflags=lib.NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired) as e:
        return None, "git clone failed: %s" % e
    if r.returncode != 0:
        return None, "git clone failed: %s" % (r.stderr or "")[-300:]
    return dst, None


def system_files(root):
    out = []
    for d in SYSTEM_DIRS:
        for base, dirs, files in os.walk(os.path.join(root, d)):
            dirs[:] = [x for x in dirs if x not in SKIP_NAMES]
            for f in files:
                if not f.endswith(".pyc"):
                    out.append(os.path.relpath(os.path.join(base, f), root))
    out += [f for f in SYSTEM_FILES if os.path.exists(os.path.join(root, f))]
    return sorted(set(p.replace("\\", "/") for p in out))


GUARDS = os.path.join(lib.CLAUDE_DIR, "guards.json")


def new_guards(src_root):
    """-> (whole upstream file, the guards the user does not have yet)."""
    new = lib.read_json(os.path.join(src_root, ".claude", "templates", "root", ".claude", "guards.json"))
    have = {g.get("id") for g in lib.read_json(GUARDS).get("guards") or []}
    return new, [g for g in new.get("guards") or [] if g.get("id") not in have]


def merge_guards(new, add, backup):
    """Add guards that are new upstream; never change or remove the user's."""
    cur = lib.read_json(GUARDS)
    if add and cur:
        shutil.copy2(GUARDS, os.path.join(backup, "guards.json"))
        cur.setdefault("guards", []).extend(add)
        lib.write_json(GUARDS, cur)
    elif add:
        lib.write_json(GUARDS, new)


def changelog_between(root, old, new):
    text = lib.read_text(os.path.join(root, "CHANGELOG.md"), "")
    out, keep = [], False
    for line in text.splitlines():
        m = re.match(r"^##\s+v?(\d+\.\d+\.\d+)", line)
        if m:
            keep = vkey(old) < vkey(m.group(1)) <= vkey(new)
        if keep:
            out.append(line)
    return "\n".join(out).strip()


def apply(src=None):
    if not lib.config():
        raise SystemExit("not installed: run the setup skill first")
    src = src or upstream()
    if not src:
        raise SystemExit("no upstream configured (installed.json -> upstream)")
    old = local_version()
    tmp = tempfile.mkdtemp(prefix="assistant-update-")
    try:
        root, err = fetch(src, tmp)
        if err:
            raise SystemExit(err)
        new = local_version(root)
        if os.path.abspath(root) == os.path.abspath(lib.ROOT):
            raise SystemExit("source is this folder")
        half = last_backup()
        if half and lib.read_json(os.path.join(half, "manifest.json")).get("done") is False:
            print("the previous update stopped half way; undoing it first")
            undo(half)
            old = local_version()
        replaced, added = [], []
        for rel in system_files(root):
            d = os.path.join(lib.ROOT, rel)
            if not os.path.exists(d):
                added.append(rel)
            elif not filecmp.cmp(os.path.join(root, rel), d, shallow=False):
                replaced.append(rel)
        upstream_guards, add = new_guards(root)
        if not (replaced or added or add):
            print("already up to date (%s); nothing changed" % old)      # no empty backup to roll back to
            return 0
        backup = os.path.join(lib.STATE_DIR, "backup-" + time.strftime("%Y%m%d-%H%M%S"))
        os.makedirs(backup, exist_ok=True)
        for rel in replaced:
            b = os.path.join(backup, rel)
            os.makedirs(os.path.dirname(b), exist_ok=True)
            shutil.copy2(os.path.join(lib.ROOT, rel), b)
        # The manifest is written before the first file changes: an update killed half way can be undone.
        man = {"from": old, "to": new, "replaced": replaced, "added": added, "source": str(src),
               "guards_added": [g.get("id") for g in add], "done": False}
        lib.write_json(os.path.join(backup, "manifest.json"), man)
        for rel in replaced + added:
            d = os.path.join(lib.ROOT, rel)
            os.makedirs(os.path.dirname(d), exist_ok=True)
            shutil.copy2(os.path.join(root, rel), d)
        merge_guards(upstream_guards, add, backup)
        lib.write_json(os.path.join(backup, "manifest.json"), dict(man, done=True))
        notes = changelog_between(root, old, new)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    py = sys.executable
    env = dict(os.environ, ASSISTANT_ROOT=lib.ROOT)
    r1 = subprocess.run([py, os.path.join(lib.SCRIPTS, "setup.py"), "apply"], cwd=lib.ROOT, env=env,
                        capture_output=True, encoding="utf-8", errors="replace", creationflags=lib.NO_WINDOW)
    test = os.path.join(lib.CLAUDE_DIR, "tests", "test_system.py")
    # ASSISTANT_UPDATE_RUNNING: the suite's own update tests must not start another update
    r2 = subprocess.run([py, test], cwd=lib.ROOT, capture_output=True, encoding="utf-8", errors="replace",
                        creationflags=lib.NO_WINDOW,
                        env=dict(os.environ, ASSISTANT_UPDATE_RUNNING="1")) if os.path.exists(test) else None
    lib.write_json(CACHE, {"ts": time.time(), "local": new, "remote": new, "newer": False, "error": None})
    out = {"from": old, "to": new, "replaced": len(replaced), "added": len(added), "new_guards": len(add),
           "backup": os.path.relpath(backup, lib.ROOT).replace("\\", "/"),
           "setup_apply": "ok" if r1.returncode == 0 else (r1.stderr or r1.stdout)[-400:],
           "tests": "not found" if r2 is None else ("passed" if r2.returncode == 0
                                                    else "FAILED\n" + (r2.stdout + r2.stderr)[-800:])}
    print(json.dumps(out, ensure_ascii=False, indent=2))
    if notes:
        print("\n--- What changed ---\n" + notes)
    if r1.returncode != 0 or (r2 is not None and r2.returncode != 0):
        print("\nSomething failed. To go back: python .claude/scripts/update.py rollback")
        return 1
    print("\nUpdated. Open a NEW Claude Code session for changed hooks to take effect.")
    return 0


def last_backup():
    names = sorted(d for d in os.listdir(lib.STATE_DIR) if d.startswith("backup-")) \
        if os.path.isdir(lib.STATE_DIR) else []
    return os.path.join(lib.STATE_DIR, names[-1]) if names else None


def undo(backup):
    """Put the files of one backup back. -> its manifest"""
    man = lib.read_json(os.path.join(backup, "manifest.json"))
    if not man:      # written by a version before 0.2.3 that was killed half way
        man = {"replaced": [os.path.relpath(os.path.join(b, f), backup) for b, _, fs in os.walk(backup)
                            for f in fs if os.path.join(b, f) != os.path.join(backup, "guards.json")]}
    for rel in man.get("replaced") or []:
        s = os.path.join(backup, rel)
        if os.path.exists(s):
            shutil.copy2(s, os.path.join(lib.ROOT, rel))
    for rel in man.get("added") or []:
        try:
            os.remove(os.path.join(lib.ROOT, rel))
        except OSError:
            pass
    old_guards = os.path.join(backup, "guards.json")
    if "guards_added" in man:      # take out what the update put in; guards edited since then stay
        cur, gone = lib.read_json(GUARDS), set(man["guards_added"])
        if gone and cur:
            cur["guards"] = [g for g in cur.get("guards") or [] if g.get("id") not in gone]
            lib.write_json(GUARDS, cur)
    elif os.path.exists(old_guards):
        shutil.copy2(old_guards, GUARDS)
    shutil.move(backup, backup.replace("backup-", "rolledback-"))
    return man


def rollback():
    backup = last_backup()
    if not backup:
        raise SystemExit("no backup found")
    man = undo(backup)
    subprocess.run([sys.executable, os.path.join(lib.SCRIPTS, "setup.py"), "apply"], cwd=lib.ROOT,
                   env=dict(os.environ, ASSISTANT_ROOT=lib.ROOT), capture_output=True, creationflags=lib.NO_WINDOW)
    print("rolled back to %s (%d files restored, %d removed)" % (
        man.get("from") or local_version(), len(man.get("replaced") or []), len(man.get("added") or [])))
    return 0


def main(argv):
    cmd = argv[0] if argv else "check"
    if cmd == "check":
        c = check(force="--force" in argv)
        if c.get("error") and not c.get("remote"):
            print("could not check (%s). Installed: %s" % (c["error"], local_version()))
        elif c.get("newer"):
            print("update available: %s -> %s" % (local_version(), c["remote"]))
        else:
            print("up to date (%s)" % local_version())
        return 0
    if cmd == "brief":
        print(brief())
        return 0
    if cmd == "apply":
        return apply(lib.arg(argv, "--from"))
    if cmd == "rollback":
        return rollback()
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
