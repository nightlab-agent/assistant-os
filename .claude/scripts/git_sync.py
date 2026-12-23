"""Vault sync: pull at session start, commit + push at session end.

Scope: every change in the folder, with these exceptions:
  - binary / archive files (SKIP_EXT) - those are committed by hand;
  - files larger than MAX_BYTES;
  - text files containing secrets (lib.has_secret) - not added, health warns
    (lesson secret-scan-before-commit).
A narrow scope (memory folder only) once caused project notes to pile up on one machine
while the other never saw them.

Safety: nothing is ever pushed to the public template repository. While the branch follows the
template (or nothing), the first push goes to `origin` if that is a private remote; without one,
health says to add it.

GIT_TERMINAL_PROMPT=0: if credentials are asked for, fail immediately instead of
hanging in the background (LESSON 3 - silence is the default failure mode).
"""

import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lib

# Avoid a CMD window flashing for every git call when invoked from pythonw (no console).
NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def _rel(path):
    return os.path.relpath(path, lib.ROOT).replace(os.sep, "/")


def _git(args, timeout=20):
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        r = subprocess.run(["git"] + args, cwd=lib.ROOT, env=env,
                           capture_output=True, timeout=timeout, creationflags=NO_WINDOW,
                           encoding="utf-8", errors="replace")
        return r.returncode, (r.stdout or "").strip(), (r.stderr or "").strip()
    except subprocess.TimeoutExpired:
        return 124, "", "timed out (%ss)" % timeout
    except OSError as e:
        return 1, "", "could not run git: %s" % e


def _is_repo():
    return os.path.isdir(os.path.join(lib.ROOT, ".git"))


def memory_paths():
    """Return memory and daily-log folders relative to the vault root.

    The old code found the memory folder by glob because macOS NFD normalization
    could encode the folder name differently. The new layout uses fixed paths.
    """
    out = []
    if os.path.isdir(lib.MEMORY_DIR):
        out.append(_rel(lib.MEMORY_DIR))
    daily = os.path.join(lib.LOG_DIR, "daily")
    if os.path.isdir(daily):
        out.append(_rel(daily))
    return out


SKIP_EXT = {
    ".zip", ".7z", ".rar",
    ".exe", ".dll", ".bin", ".elf", ".log", ".tmp",
}
MAX_BYTES = 5 * 1024 * 1024
TEXT_EXT = {".md", ".txt", ".py", ".ps1", ".sh", ".json", ".js", ".html", ".css",
            ".yml", ".yaml", ".toml", ".csv", ".ini", ".cfg"}


def changed_files():
    """List of (status, path); -z keeps Unicode/emoji paths intact."""
    # _git() strips output; the leading space of the first entry's " M" is lost, raw is needed here
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    r = subprocess.run(["git", "-c", "core.quotepath=false", "status", "--porcelain=v1",
                        "-z", "-uall"], cwd=lib.ROOT, env=env, capture_output=True,
                       creationflags=NO_WINDOW,
                       timeout=30, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise RuntimeError("git status: %s" % (r.stderr or "")[:200])
    items, parts, i = [], (r.stdout or "").split("\0"), 0
    while i < len(parts):
        e = parts[i]
        i += 1
        if len(e) < 4:
            continue
        st, path = e[:2], e[3:]
        if st[0] in "RC":  # rename: next part is the old path
            i += 1
        items.append((st, path))
    return items


def select_paths():
    """Paths to commit + those skipped because of secrets."""
    take, held = [], []
    for st, path in changed_files():
        full = os.path.join(lib.ROOT, path)
        ext = os.path.splitext(path)[1].lower()
        if ext in SKIP_EXT:
            continue
        if os.path.isfile(full):
            if os.path.getsize(full) > MAX_BYTES:
                continue
            if ext in TEXT_EXT:
                try:
                    text = lib.read_text(full)
                except (OSError, UnicodeDecodeError):
                    text = ""
                if lib.has_secret(text):
                    held.append(path)
                    continue
        take.append(path)  # deleted files also land here: git add -A removes them
    return take, held


MODIFIED_RE = None


def refresh_modified(items):
    """Refresh the frontmatter 'modified:' field of changed notes to today.

    A scan found 51 notes with changed content whose 'modified' was never updated, so
    Dataview tables and staleness checks read the wrong date. A manually maintained field rots; refresh it at commit time.
    Only tracked + changed (status M) .md; generated folders (daily logs, lessons,
    templates) are excluded.
    """
    import re
    global MODIFIED_RE
    MODIFIED_RE = MODIFIED_RE or re.compile(r"(?m)^modified:[ \t]*(\d{4}-\d{2}-\d{2})[^\r\n]*")
    today = time.strftime("%Y-%m-%d")
    n = 0
    daily_prefix = _rel(os.path.join(lib.LOG_DIR, "daily")) + "/"
    lessons_prefix = _rel(lib.LESSONS_DIR) + "/"
    for st, path in items:
        if "M" not in st or not path.endswith(".md"):
            continue
        norm = path.replace("\\", "/")
        if norm.startswith(daily_prefix) or norm.startswith(lessons_prefix) or "Templates/" in norm:
            continue
        full = os.path.join(lib.ROOT, path)
        try:
            raw = open(full, "rb").read().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if not raw.startswith("---"):
            continue
        end = raw.find("\n---", 3)
        m = MODIFIED_RE.search(raw, 0, end if end != -1 else 0)
        if not m or m.group(1) >= today:
            continue
        new = raw[:m.start()] + "modified: " + today + raw[m.end():]
        with open(full, "wb") as f:
            f.write(new.encode("utf-8"))
        n += 1
    return n


def _norm_url(u):
    u = (u or "").strip().lower().rstrip("/")
    if u.endswith(".git"):
        u = u[:-4]
    return u.replace("git@github.com:", "https://github.com/")


def template_url():
    return _norm_url(lib.config().get("upstream")
                     or lib.read_json(os.path.join(lib.CLAUDE_DIR, "upstream.json")).get("repo"))


def tracks_template():
    """True when the current branch follows the public template this folder was cloned from."""
    template = template_url()
    if not template:
        return False
    rc, ref, _ = _git(["rev-parse", "--abbrev-ref", "@{u}"], timeout=5)
    if rc != 0 or "/" not in ref:
        return False
    rc, url, _ = _git(["remote", "get-url", ref.split("/", 1)[0]], timeout=5)
    return rc == 0 and _norm_url(url) == template


def has_upstream():
    return _git(["rev-parse", "--abbrev-ref", "@{u}"], timeout=5)[0] == 0


def private_origin():
    """True when a remote `origin` exists and is not the public template."""
    rc, url, _ = _git(["remote", "get-url", "--push", "origin"], timeout=5)
    template = template_url()
    return rc == 0 and bool(url) and _norm_url(url) != template


def half_done():
    """A merge or rebase the user has not finished, or None. Committing now would record files with
    conflict markers in them as if they were notes, and `rebase --abort` would throw the work away."""
    rc, gitdir, _ = _git(["rev-parse", "--absolute-git-dir"], timeout=5)
    for name, what in (("rebase-merge", "rebase"), ("rebase-apply", "rebase"), ("MERGE_HEAD", "merge"),
                       ("CHERRY_PICK_HEAD", "cherry-pick")):
        if rc == 0 and os.path.exists(os.path.join(gitdir, name)):
            return "a %s is not finished" % what
    files = _names(["diff", "--name-only", "--diff-filter=U", "-z"])
    return "conflicts are not resolved in: %s" % ", ".join(files[:5]) if files else None


def _names(args):
    rc, out, _ = _git(["-c", "core.quotepath=false"] + args)
    return [f for f in out.split("\0") if f] if rc == 0 else []


def ahead_behind():
    rc, out, _ = _git(["rev-list", "--left-right", "--count", "HEAD...@{u}"], timeout=10)
    try:
        return tuple(int(x) for x in out.split()) if rc == 0 else (0, 0)
    except ValueError:
        return 0, 0


def rebase():
    """Put local commits on top of the fetched remote. -> None, or what the user has to resolve.

    Uncommitted edits travel through --autostash. When the other machine changed the same file,
    git cannot put them back: it leaves conflict markers in the note, the edit in a stash nobody
    looks at, and still exits 0. So that case is refused before anything moves."""
    dirty = set(_names(["diff", "--name-only", "--no-renames", "-z", "HEAD"]))
    both = sorted(dirty & set(_names(["diff", "--name-only", "--no-renames", "-z", "HEAD...@{u}"])))
    if both:
        return "changed here (not committed) and on the other machine: %s" % ", ".join(both[:5])
    rc, _, err = _git(["rebase", "--autostash", "@{u}"], timeout=40)
    if rc == 0:
        return None
    files = _names(["diff", "--name-only", "--diff-filter=U", "-z"])
    _git(["rebase", "--abort"], timeout=20)
    return "changed on both machines: %s" % ", ".join(files[:5]) if files else "rebase failed: %s" % err[:150]


BY_HAND = "nothing was lost or overwritten; merge by hand (git pull --rebase). "


def pull():
    if not _is_repo() or not has_upstream():
        return  # no upstream - pass silently, not an error
    if tracks_template():
        return  # system files come from update.py, never from a merge of the public repo
    busy = half_done()
    if busy:
        lib.write_health("gitsync-pull", False, "not pulled: %s" % busy)
        return
    rc, _, err = _git(["pull", "--ff-only", "--no-rebase"], timeout=12)
    if rc != 0 and all(ahead_behind()):
        # There are local unpushed commits + new remote commits: ff-only always rejects here
        # and the vault would open stale (3 Oct 2026: 8 days). Move local commits on top of
        # remote; if it conflicts, abort and report (14 Nov 2026).
        problem = rebase()
        lib.write_health("gitsync-pull", problem is None,
                         "this folder and the remote diverged, %s%s" % (BY_HAND, problem))
        return
    if rc != 0:
        lib.write_health("gitsync-pull", False,
                         "pull failed, vault may be stale: %s" % err[:200])
    else:
        lib.write_health("gitsync-pull", True, "")


def commit_memory():
    if not _is_repo():
        return
    busy = half_done()
    if busy:
        lib.write_health("gitsync-commit", False, "not committed: %s" % busy)
        return
    try:
        refresh_modified(changed_files())
    except Exception as e:  # date refresh must never stop the commit
        lib.write_health("gitsync-modified", False, str(e)[:200])
    take, held = select_paths()
    if held:
        lib.write_health("gitsync-secret", False,
                         "contains secret, not committed: %s" % ", ".join(held[:5]))
    else:
        lib.write_health("gitsync-secret", True, "")

    if take:
        # in chunks: Windows command line breaks around 32K characters
        for i in range(0, len(take), 100):
            rc, _, err = _git(["add", "-A", "--"] + take[i:i + 100], timeout=60)
            if rc != 0:
                lib.write_health("gitsync-commit", False, "git add: %s" % err[:200])
                return
        rc, _, _ = _git(["diff", "--cached", "--quiet"])
        if rc != 0:
            msg = ("Session log: %s\n\nAutomatic from SessionEnd hook (%d files).\n"
                   "Machine: %s" % (time.strftime("%Y-%m-%d %H:%M"), len(take),
                                    lib.machine_name()))
            rc, _, err = _git(["commit", "-m", msg])
            if rc != 0:
                lib.write_health("gitsync-commit", False, "git commit: %s" % err[:200])
                return
    lib.write_health("gitsync-commit", True, "")

    lib.write_health("gitsync-push", *push())


def push():
    """-> (ok, message). Runs even without a new commit: one whose push failed must not get stuck."""
    if not has_upstream() or tracks_template():
        if not private_origin():
            return False, ("notes are committed on this machine only. For sync add an EMPTY private repository: "
                           "git remote add origin <private url> (if origin is the public template, first: "
                           "git remote rename origin upstream)")
        # first push: also makes the branch follow the private remote from now on
        rc, _, err = _git(["push", "-u", "origin", "HEAD"], timeout=60)
        return rc == 0, "first push to origin failed: %s" % err[:200]
    if ahead_behind()[0] == 0:
        return True, ""
    rc, _, err = _git(["push"], timeout=40)
    if rc != 0 and _git(["fetch"], timeout=40)[0] == 0 and ahead_behind()[1]:
        # the other machine pushed first: rebase, and if it conflicts abort and report
        problem = rebase()
        if problem:
            return False, "not pushed, %s%s" % (BY_HAND, problem)
        rc, _, err = _git(["push"], timeout=40)
    return rc == 0, "commit created but push failed: %s" % err[:200]


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "pull":
        pull()
    elif cmd == "commit":
        commit_memory()
    else:
        sys.stderr.write("usage: git_sync.py pull|commit\n")
        sys.exit(2)
