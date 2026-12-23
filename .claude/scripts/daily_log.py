"""Daily log: one entry per session in log/daily/YYYY-MM-DD-<machine>.md (a file of its own per
machine, so two of them never conflict in `sync`). Runs detached at session end
and before compaction (started by hook.py when the `daily-log` module is on).

  python daily_log.py <transcript path>

Two modes (installed.json -> "daily_summary"):
  "local" (default)  no model call: duration, message count, first message, this session's work records.
  "model"            a background `claude -p` (Haiku, tools off) condenses the conversation into at
                     most 8 bullets AND compares it with memory: decisions / open items / stale thread
                     summaries that are missing from memory are left as a SUGGESTION for the next
                     session (shown once at session start). The model never writes to memory itself.
                     If the model call fails, the local entry is written and health turns red.
"""
import datetime as dt
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lib  # noqa: E402

DAILY_DIR = os.path.join(lib.LOG_DIR, "daily")
SUGGESTION = os.path.join(lib.STATE_DIR, "memory-suggestion.md")
MAX_CHARS = 24000
HEAD_CHARS = 6000
SEPARATOR = "=== MEMORY ==="


def transcript_text(path):
    out = []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                msg = e.get("message") or {}
                role = msg.get("role") or e.get("type")
                c = msg.get("content")
                if isinstance(c, list):
                    c = " ".join(x.get("text", "") for x in c if isinstance(x, dict) and x.get("type") == "text")
                if isinstance(c, str) and c.strip() and role in ("user", "assistant"):
                    out.append("%s: %s" % (role, c.strip()))
    except OSError:
        return ""
    joined = "\n".join(out)
    if len(joined) > MAX_CHARS:
        # head + tail: with only the tail, the request itself (the first message) was lost
        joined = joined[:HEAD_CHARS] + "\n[... middle skipped ...]\n" + joined[-(MAX_CHARS - HEAD_CHARS):]
    return joined


def transcript_meta(path):
    """(start, end, user message count, first real message) - no model call."""
    start = end = None
    n, first = 0, ""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                ts = e.get("timestamp")
                if ts:
                    try:
                        t = dt.datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone()
                        start = start or t
                        end = t
                    except ValueError:
                        pass
                c = (e.get("message") or {}).get("content")
                if isinstance(c, list) and not e.get("isMeta"):
                    # a message with an image arrives as a list; a tool_result list has no text block
                    c = " ".join(x.get("text", "") for x in c if isinstance(x, dict) and x.get("type") == "text")
                if e.get("type") == "user" and isinstance(c, str):
                    c = c.strip()
                    if c and not c.startswith(("<", "[Request interrupted")):
                        n += 1
                        first = first or c
    except OSError:
        pass
    return start, end, n, first


def local_summary(path):
    import work_log
    start, end, n, first = transcript_meta(path)
    if not start or n == 0:
        return ""
    lines = ["- Time: %s–%s · %d messages" % (start.strftime("%H:%M"), end.strftime("%H:%M"), n),
             "- First message: %s" % first.replace("\n", " ")[:160]]
    recs = work_log.session_records(start)
    if recs:
        lines.append("- Work records:")
        lines += ["  - %s" % s for _, s in reversed(recs)]
    return "\n".join(lines)


def memory_part(name, n):
    t = lib.read_text(os.path.join(lib.MEMORY_DIR, name), "(unreadable)")
    if name == "Threads.md":   # headings + summary lines only
        t = "\n".join(l for l in t.splitlines() if l.startswith(("### ", "> **Summary")))
    else:
        i = t.find("\n## ")
        t = t[i:] if i != -1 else t
    return t[:n]


def write_entry(summary, label=""):
    path = os.path.join(DAILY_DIR, "%s-%s.md" % (lib.today(), lib.machine_name()))
    old = lib.read_text(path, "")
    head = old or "---\ntype: daily-log\ncreated: %s\n---\n\n# %s\n\n" % (lib.today(), lib.today())
    lib.write_text(path, head + "## Session %s%s\n\n%s\n\n" % (time.strftime("%H:%M"), label, summary))


def write_suggestion(text):
    if not text:
        return
    block = "## %s\n%s\n\n" % (time.strftime("%Y-%m-%d %H:%M"), text[:900])
    lib.write_text(SUGGESTION, (lib.read_text(SUGGESTION, "") + block)[-2500:])


def model_summary(path):
    convo = transcript_text(path)
    if not convo.strip():
        return None, "", "transcript empty"
    language = lib.config().get("language") or "English"
    prompt = (
        "TASK: the text below is the record of a FINISHED conversation from the past. Do NOT reply to "
        "it, do not join it, do not continue it. Your only job: condense it into a log entry in %s, "
        "past tense, at most 8 bullets - what was done, which decisions were taken, what was left "
        "unfinished. Write only the bullet list; no heading, no greeting, no question.\n\n"
        "=== CONVERSATION RECORD START ===\n%s\n=== CONVERSATION RECORD END ===\n\n"
        "SECOND TASK (after the summary, separate section): compare the conversation with the memory "
        "files below. Put a line containing only '%s' where the summary ends, and under it write at "
        "most 3 items: a decision the user took in the conversation that is NOT in memory; a thread "
        "summary that is stale given this conversation (name the thread); an open item missing from "
        "memory. One concrete line each. If unsure, leave it out. If nothing is missing write only "
        "'NONE'.\n\n--- Last-Session (newest section) ---\n%s\n--- Thread summaries ---\n%s\n\nLog entry:"
        % (language, convo, SEPARATOR, memory_part("Last-Session.md", 1800), memory_part("Threads.md", 3000)))
    out, err = lib.run_claude_p(prompt, model="haiku", timeout=90)
    if err:
        return None, "", err
    if SEPARATOR in out:
        summary, sug = out.split(SEPARATOR, 1)
        sug = sug.strip()
        return summary.strip(), ("" if sug.upper().startswith("NONE") else sug), None
    return out.strip(), "", None


def run():
    if lib.already_invoked():
        return
    path = sys.argv[1] if len(sys.argv) > 1 else ""
    lock = lib.acquire_lock("daily_log")
    if not lock:
        return
    try:
        if not path or not os.path.exists(path):
            lib.write_health("daily_log", False, "transcript missing, no log written")
            return
        if transcript_meta(path)[2] == 0:
            lib.write_health("daily_log", True)    # opened and closed, or only a slash command: nothing to write
            return
        if lib.config().get("daily_summary") == "model":
            summary, suggestion, err = model_summary(path)
            if err:
                # the log must not stay empty when the model fails: fall back, keep health red
                lib.write_health("daily_log", False, "model summary failed: %s (local entry written)" % err)
                local = local_summary(path)
                if local:
                    write_entry(local, " (local, model error)")
                return
            write_entry(summary)
            write_suggestion(suggestion)
        else:
            write_entry(local_summary(path), " (local)")
        lib.write_health("daily_log", True)
    finally:
        lib.release_lock(lock)


if __name__ == "__main__":
    sys.exit(lib.safe_main("daily_log", run))
