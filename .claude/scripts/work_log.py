"""Work receipts + recap. No model call.

When a meaningful piece of work is finished the assistant records it: source-linked, immutable,
one file per record.

  python .claude/scripts/work_log.py add --summary "Phase 1 done: archive limits ..." \
      --ref ".claude/scripts/session_close.py" --ref "memory/Decisions.md" \
      [--link https://github.com/...] [--project "name"] [--summary-file path.txt]

  python .claude/scripts/work_log.py recap [--project NAME] [--days 7] [--since 2026-10-01] [--until 2026-10-13] [--limit 30]

File: log/work/YYYY-MM/<YYYYMMDD-HHMMSS>-<machine>-<short hash>.md. One file per record, so two
machines writing at the same moment never produce a git conflict (appending to one monthly file did).
Records are the agent's CLAIM, not a verified fact; recap says so. A --ref must exist inside this
folder (otherwise the record is rejected); refs to `visibility: private` notes are hidden in recap
and counted. If the summary says "Learned: <sentence>" and no ref points at a lesson or note, it warns.
"""
import argparse
import datetime as dt
import hashlib
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lib  # noqa: E402

WORK_DIR = os.path.join(lib.LOG_DIR, "work")


def _arg(argv, name, many=False):
    vals = [argv[i + 1] for i, a in enumerate(argv[:-1]) if a == name]
    return vals if many else (vals[-1] if vals else None)


def resolve_ref(ref):
    """Relative path inside the folder -> normalised relative path, or ValueError."""
    p = ref.strip().strip('"').replace("\\", "/")
    if p.startswith("[[") and p.endswith("]]"):
        p = p[2:-2]
    full = os.path.normpath(os.path.join(lib.ROOT, p))
    root = os.path.normpath(lib.ROOT)
    if os.path.normcase(full) != os.path.normcase(root) and \
            not os.path.normcase(full).startswith(os.path.normcase(root) + os.sep):
        raise ValueError("ref outside the folder: %s" % ref)
    if not os.path.exists(full):
        raise ValueError("ref does not exist: %s" % ref)
    return os.path.relpath(full, lib.ROOT).replace("\\", "/")


def add(argv):
    summary = _arg(argv, "--summary")
    f = _arg(argv, "--summary-file")
    if f:
        summary = lib.read_text(f)
    if not summary or not summary.strip():
        print("--summary or --summary-file is required")
        return 1
    try:
        refs = [resolve_ref(r) for r in _arg(argv, "--ref", many=True)]
    except ValueError as e:
        print("REJECTED: %s" % e)
        return 1
    links = _arg(argv, "--link", many=True)
    bad = [u for u in links if not re.match(r"https?://", u)]
    if bad:
        print("REJECTED: --link must be http(s): %s" % bad)
        return 1
    if lib.has_secret(summary):
        print("REJECTED: the summary looks like it contains a secret; remove the value")
        return 1
    project = _arg(argv, "--project") or ""
    now = dt.datetime.now().astimezone()
    h = hashlib.sha1((now.isoformat() + summary).encode("utf-8")).hexdigest()[:6]
    name = "%s-%s-%s.md" % (now.strftime("%Y%m%d-%H%M%S"), lib.machine_name(), h)
    path = os.path.join(WORK_DIR, now.strftime("%Y-%m"), name)
    fm = ["---", "type: work", "created: %s" % now.isoformat(timespec="seconds"),
          "machine: %s" % lib.machine_name()]
    if project:
        fm.append("project: %s" % project)
    sid = os.environ.get("CLAUDE_CODE_SESSION_ID", "")[:8]   # the automatic handover note filters by session
    if re.match(r"^[0-9a-f]{8}$", sid):
        fm.append("session: %s" % sid)
    fm.append("refs: [%s]" % ", ".join('"%s"' % r for r in refs))
    if links:
        fm.append("links: [%s]" % ", ".join('"%s"' % u for u in links))
    fm.append("---")
    body = "\n".join(fm) + "\n\n" + summary.strip() + "\n"
    if refs:
        body += "\n" + "\n".join("- [[%s]]" % r[:-3] if r.endswith(".md") else "- `%s`" % r for r in refs) + "\n"
    lib.write_text(path, body)
    print("recorded: %s" % os.path.relpath(path, lib.ROOT).replace("\\", "/"))
    m = re.search(r"(?im)^\s*Learned:\s*(.+)$", summary)
    if m and m.group(1).strip().lower() not in ("none", "-", "no"):
        if not [r for r in refs if r.startswith(("memory/", "notes/"))]:
            print("WARNING: 'Learned' was declared but no ref points at a lesson or note - write the "
                  "lesson (memory/lessons/ or notes/) and pass it as --ref, or say it is not needed.")
    return 0


def _timestamp(value, end=False):
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"  # Python 3.8 does not accept Z.
    when = dt.datetime.fromisoformat(value)
    if end and len(value) == 10:  # Resolve the local offset at the end of that day.
        when = when.replace(hour=23, minute=59, second=59, microsecond=999999)
    return when.astimezone() if when.tzinfo is None else when


def _date(value, end=False):
    try:
        return _timestamp(value, end=end)
    except (ValueError, OverflowError, OSError) as exc:
        raise argparse.ArgumentTypeError(
            "expected an ISO date (YYYY-MM-DD) or timestamp (YYYY-MM-DDTHH:MM)"
        ) from exc


def _integer(value):
    try:
        return int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected an integer") from exc


class _RecapParser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def records():
    """[(when, meta, body, path)] newest first."""
    out = []
    if not os.path.isdir(WORK_DIR):
        return out
    for dp, _, fn in os.walk(WORK_DIR):
        for f in fn:
            if not f.endswith(".md"):
                continue
            p = os.path.join(dp, f)
            text = lib.read_text(p, "")
            meta, body = lib.frontmatter(text)
            try:
                when = _timestamp(meta.get("created", ""))
            except (ValueError, OverflowError, OSError):
                continue
            out.append((when, meta, body.strip(), p))
    out.sort(key=lambda x: x[0], reverse=True)
    return out


def is_private(rel):
    p = os.path.join(lib.ROOT, rel)
    if not os.path.exists(p):
        return None   # deleted
    if rel.startswith("private/"):
        return True
    if rel.endswith(".md"):
        return lib.frontmatter(lib.read_text(p, ""))[0].get("visibility", "").lower() == "private"
    return False


def recap(argv):
    parser = _RecapParser(prog="work_log.py recap", allow_abbrev=False)
    parser.add_argument("--days", type=_integer)
    parser.add_argument("--since", type=_date)
    parser.add_argument("--until", type=lambda value: _date(value, end=True))
    parser.add_argument("--project", help="filter by project name, ignoring case, before limiting records")
    parser.add_argument("--limit", type=_integer, default=30)
    try:
        args = parser.parse_args(argv)
        if args.days is not None and (args.since is not None or args.until is not None):
            parser.error("--days cannot be combined with --since/--until")
        now = dt.datetime.now().astimezone()
        low, high = args.since, args.until or now
        if low is None and args.until is None:
            try:
                low = now - dt.timedelta(days=7 if args.days is None else args.days)
            except OverflowError:
                parser.error("--days is outside the supported date range")
    except ValueError as exc:
        print("work_log.py recap: %s" % exc, file=sys.stderr)
        return 1
    chosen = [k for k in records() if (low is None or k[0] >= low) and k[0] <= high]
    if args.project is not None:
        projects = {meta["project"] for _, meta, _, _ in chosen if meta.get("project")}
        chosen = [record for record in chosen
                  if record[1].get("project", "").casefold() == args.project.casefold()]
        if not chosen and projects:
            print("No records for %s in this range. Available projects: %s" %
                  (args.project, ", ".join(sorted(projects, key=str.casefold))))
            return 0
    chosen = chosen[:args.limit]
    if not chosen:
        print("No records in this range.")
        return 0
    print("Work results (the agent's claim, not a verified fact) - %d records:\n" % len(chosen))
    for when, meta, body, _ in chosen:
        refs = re.findall(r'"([^"]+)"', meta.get("refs", ""))
        visible, hidden, deleted = [], 0, 0
        for r in refs:
            o = is_private(r)
            if o is None:
                deleted += 1
            elif o:
                hidden += 1
            else:
                visible.append(r)
        first = body.split("\n", 1)[0][:200]
        print("- %s · %s%s: %s" % (when.strftime("%Y-%m-%d %H:%M"), meta.get("machine", "?"),
                                   " · " + meta["project"] if meta.get("project") else "", first))
        if visible:
            print("    ref: " + ", ".join(visible[:5]))
        if hidden or deleted:
            print("    (%d private refs hidden, %d deleted refs)" % (hidden, deleted))
    return 0


def session_records(start):
    """First lines of the records written since `start` (aware datetime)."""
    return [(w, b.split("\n", 1)[0][:200]) for w, _, b, _ in records() if w >= start]


def main(argv):
    cmd = argv[0] if argv else ""
    if cmd == "add":
        return add(argv[1:])
    if cmd == "recap":
        return recap(argv[1:])
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
