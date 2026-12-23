"""MCP placement decision: hub (open on demand, close when idle) or direct (open in every terminal)?

  python .claude/scripts/mcp_placement.py --name X -- <command> [arg...]   # new stdio server
  python .claude/scripts/mcp_placement.py --name X --remote                # HTTP/SSE server (no local process)
  python .claude/scripts/mcp_placement.py --name X                       # usage count only

Measures: (1) RAM of the process tree after starting the server (Windows, CIM), (2) how many times
it was called in transcripts over the last 30 days (`mcp__X__` and `mcp__hub__X__`). Decision rule below.
Part of the `mcp-hub` module (see mcp_hub.py). RAM measurement is Windows-only for now; on other
systems the decision uses the call count alone.
"""
import argparse
import glob
import json
import os
import subprocess
import sys
import time

TRANSCRIPTS = os.path.expanduser("~/.claude/projects")
DAYS = 30
# RAM per terminal x average number of open terminals (3 in the measurement this rule came from).
TERMINALS = 3
FREQUENT_CALLS = 300   # more than this in 30 days: used in almost every session
HEAVY_MB = 60          # heavier than this per terminal is a hub candidate
NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def usage_count(name):
    """Number of tool calls to this server in the last DAYS days (direct + via hub)."""
    cutoff = time.time() - DAYS * 86400
    needles = ['"name":"mcp__%s__' % name, '"name":"mcp__hub__%s__' % name]
    count = 0
    # recursive: subagent transcripts live under <session>/subagents/. Only tool_use lines are
    # counted; a plain grep also counts tool-list attachments and inflates by ~5x (17 Oct).
    for f in glob.glob(os.path.join(TRANSCRIPTS, "**", "*.jsonl"), recursive=True):
        try:
            if os.path.getmtime(f) < cutoff:
                continue
            with open(f, encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    if '"tool_use"' in line:
                        count += sum(line.count(n) for n in needles)
        except OSError:
            pass
    return count


def tree_ram_mb(pid):
    """Total working set of pid and all descendants (MB)."""
    if os.name != "nt":
        return None
    ps = (
        "$all=Get-CimInstance Win32_Process; $ids=@(%d); $n=0; "
        "while($ids.Count -ne $n){$n=$ids.Count; "
        "$ids=@($ids + ($all|?{$ids -contains $_.ParentProcessId}|%%{$_.ProcessId})|select -Unique)}; "
        "($all|?{$ids -contains $_.ProcessId}|Measure-Object WorkingSetSize -Sum).Sum" % pid
    )
    out = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                         capture_output=True, text=True, timeout=60, creationflags=NO_WINDOW).stdout.strip()
    try:
        return int(float(out) / 2**20)
    except ValueError:
        return None


def measure(command, wait):
    """Start the server, send initialize, wait, measure tree RAM, kill."""
    p = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, shell=(os.name == "nt"), creationflags=NO_WINDOW)
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                       "clientInfo": {"name": "mcp_placement", "version": "1"}}}
    try:
        p.stdin.write((json.dumps(init) + "\n").encode())
        p.stdin.flush()
    except OSError:
        pass
    time.sleep(wait)
    mb = tree_ram_mb(p.pid)
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True,
                       creationflags=NO_WINDOW)
    else:
        try:
            p.kill()
        except OSError:
            pass
    return mb


def decide(remote, mb, calls):
    if remote:
        return "DIRECT", "remote server starts no local process; hub saves no RAM"
    if calls >= FREQUENT_CALLS:
        return "DIRECT", "30 days: %d calls - needed in almost every session, hub would open it every time" % calls
    if mb is not None and mb < 20 and calls > 50:
        return "DIRECT", "light (%d MB) and frequently used" % mb
    return "HUB", ("~%s MB per terminal x %d terminals; "
                   "30 days: %d calls - open on demand, close when idle" % (
                       mb if mb is not None else "?", TERMINALS, calls))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", required=True)
    ap.add_argument("--remote", action="store_true", help="HTTP/SSE server")
    ap.add_argument("--wait", type=float, default=10.0, help="seconds before measuring")
    ap.add_argument("command", nargs=argparse.REMAINDER)
    a = ap.parse_args()
    command = a.command[1:] if a.command[:1] == ["--"] else a.command

    calls = usage_count(a.name)
    mb = measure(command, a.wait) if (command and not a.remote) else None
    verdict, reason = decide(a.remote, mb, calls)

    print("server       : %s" % a.name)
    print("RAM (1 copy) : %s" % ("-" if mb is None else "%d MB" % mb)
          + ("" if mb is None else "  -> direct connection ~%d MB (%d terminals)" % (mb * TERMINALS, TERMINALS)))
    print("usage        : %d calls in the last %d days" % (calls, DAYS))
    print("DECISION     : %s - %s" % (verdict, reason))
    if verdict == "HUB":
        print("how          : add it globally first (claude mcp add ...), then "
              "`python .claude/scripts/mcp_hub.py move " + a.name + " --apply` and restart Claude Code;"
              " tool name becomes mcp__hub__" + a.name + "__<tool>")
    else:
        print("how          : claude mcp add ... (global) or ~/.claude.json mcpServers")


if __name__ == "__main__":
    sys.exit(main())
