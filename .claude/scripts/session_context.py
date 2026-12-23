"""SessionStart extra context: prints ONE section (threads | rules | compact).
Use: python session_context.py threads|rules|compact   -> SessionStart JSON on stdout

Why separate hooks: Claude Code cuts each hook's additionalContext at 10,000 characters - past
that the WHOLE text is saved to a file and only a small preview + path enters the context
(measured: 9,950 went in whole, 10,250 went to a file). The limit is per hook: 3 x 9,000 all
went in. So every section gets its own hook and its own budget.

Known limit: hooks of the same event run in parallel, so this may read before the sync pull of
hook.py finishes. A thread/rule change written on another machine arrives one session late.
"""
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lib  # noqa: E402

BUDGET = 9500          # hard cap 10,000; leave room for headers + JSON escapes
THREAD_MAX = 900       # the most one thread may take
COMPACT_MAX = 5        # work records given back after a compaction
LIMITS = {"Last-Session.md": 14000, "Threads.md": 45000}   # past this: archive before writing
SUGGESTION = os.path.join(lib.STATE_DIR, "memory-suggestion.md")
SUMMARY_DATE = re.compile(r"Summary \((\d{4})-(\d{2})-(\d{2})")


def budget(name, default):
    return min(BUDGET, int((lib.config().get("budgets") or {}).get(name, default)))


def read(name):
    return lib.read_text(os.path.join(lib.MEMORY_DIR, name), "")


def cut(text, limit, note):
    if len(text) <= limit:
        return text
    return text[: max(0, limit - len(note))].rsplit("\n", 1)[0] + note


def summary_key(line):
    m = SUMMARY_DATE.search(line or "")
    return tuple(int(x) for x in m.groups()) if m else (0, 0, 0)


def threads():
    b = budget("threads", BUDGET)
    if b <= 0:
        return ""
    text = read("Threads.md")
    m = re.search(r"^## Active.*?$(.*?)(?=^## (?:Paused|Closed)|\Z)", text, re.S | re.M)
    if not m:
        return ""
    blocks = [x.strip() for x in re.split(r"(?=^### )", m.group(1), flags=re.M) if x.strip().startswith("### ")]
    if not blocks:
        return ""
    header = "[Memory - Active Threads] (%d active; newest summary first - details in memory/Threads.md)\n" % len(blocks)
    # If a thread has a "> **Summary" line only heading + summary is injected: the first ~550
    # characters of every thread used to be the start of a chronological log, not its state.
    # Newest summary first, each cut at THREAD_MAX, the ones that do not fit are listed by title
    # on the last line - no thread ever disappears silently.
    share = min(THREAD_MAX, (b - len(header)) // max(1, len(blocks)) - 2)
    items = []
    for i, blk in enumerate(blocks):
        lines = blk.split("\n")
        summ = [l for l in lines[1:4] if l.startswith("> **Summary")]
        body = cut(summ[0], THREAD_MAX, " …") if summ else cut("\n".join(lines[1:]), share, "\n  ...")
        title = lines[0][4:].replace("Thread: ", "").split(" — ")[0]
        items.append((summary_key(summ[0] if summ else ""), i, lines[0] + "\n" + body, title))
    items.sort(key=lambda t: (t[0], -t[1]), reverse=True)

    parts, dropped = [], []
    used = len(header)
    reserve = sum(len(t[3]) + 2 for t in items) + 40   # room for the "titles only" line
    for _, _, txt, title in items:
        if not dropped and used + len(txt) + 2 + reserve <= b:
            parts.append(txt)
            used += len(txt) + 2
            reserve -= len(title) + 2
        else:
            dropped.append(title)
    out = header + "\n\n".join(parts)
    if dropped:
        out += "\n\n...(trimmed - title only): " + "; ".join(dropped)
    return cut(out, b, "\n...(trimmed)")


def head_tail(text, limit, name):
    """If it does not fit: the start and the end, cut at line boundaries, with a marker that says
    how much was skipped and which file to read. Never half a rule."""
    if len(text) <= limit:
        return text
    marker = "\n...(%d characters skipped - full text in %s; read it if needed)...\n"
    room = max(0, limit - len(marker % (len(text), name)))
    head = text[: room * 2 // 3].rsplit("\n", 1)[0]
    tail = text[len(text) - (room - len(head)):]
    tail = tail.split("\n", 1)[1] if "\n" in tail else ""
    return head + marker % (len(text) - len(head) - len(tail), name) + tail


def hygiene():
    """One line when a memory file is over its limit: do not read it top to bottom, run the archiver."""
    limits = dict(LIMITS, **(lib.config().get("limits") or {}))
    over = ["%s %d/%d" % (n, len(read(n)), lim) for n, lim in limits.items() if lim and len(read(n)) > lim]
    lines = []
    if over:
        lines.append("Memory hygiene: %s chars - do not read the file top to bottom; before writing to "
                     "memory run `python .claude/scripts/session_close.py archive --apply`." % ", ".join(over))
    s = suggestion()
    if s:
        lines.append("[Memory check - suggestion left by the background summariser of earlier session(s); "
                     "verify it, apply to Last-Session/Threads/Decisions if right, ignore if wrong]\n" + s)
    return "\n\n".join(lines)


def suggestion():
    """Left by daily_log.py. Shown once: moved to .seen so a parallel/compacted session does not repeat it."""
    try:
        t = lib.read_text(SUGGESTION).strip()
        if not lib.probing():
            os.replace(SUGGESTION, SUGGESTION + ".seen")
    except OSError:
        return ""
    return t[:1500]


def rules():
    b = budget("rules", 4000)
    h = hygiene()
    if b <= 0:
        return ("[Memory] Manual profile: automatic context is off. When needed read memory/Core.md, "
                "Rules.md, Last-Session.md, Threads.md.")
    _, text = lib.frontmatter(read("Rules.md"))
    if not text.strip():
        return h
    pre = (h + "\n\n" if h else "") + "[Memory - Rules]\n"
    return pre + head_tail(text, b - len(pre), "memory/Rules.md")


def compact():
    """After a compaction: the last work records of THIS session. The summary blurs what was just
    done, so the assistant repeats finished work; the other sections know only earlier sessions."""
    data = lib.read_hook_input()
    sid = str(data.get("session_id") or "")[:8]
    if data.get("source") != "compact" or not re.match(r"^[0-9a-f]{8}$", sid):
        return ""
    import work_log
    mine = [r for r in work_log.records() if r[1].get("session") == sid][:COMPACT_MAX]
    lines = []
    for when, meta, body, _ in reversed(mine):
        refs = [r for r in re.findall(r'"([^"]+)"', meta.get("refs", "")) if work_log.is_private(r) is False]
        lines.append("- %s %s%s" % (when.astimezone().strftime("%H:%M"), " ".join(body.split("\n\n", 1)[0].split())[:300],
                                    " (ref: %s)" % ", ".join(refs[:3]) if refs else ""))
    if not lines:
        return ""
    return ("[Memory - after compaction: this session's work records, oldest first]\n" + "\n".join(lines) +
            "\nThis is done; do not redo it. Before repeating an approach that failed, check this list.")


def main():
    if lib.already_invoked():
        return
    part = sys.argv[1] if len(sys.argv) > 1 else ""
    lib.emit("SessionStart", {"threads": threads, "rules": rules, "compact": compact}.get(part, lambda: "")())


if __name__ == "__main__":
    sys.exit(lib.safe_main("session-context", main))
