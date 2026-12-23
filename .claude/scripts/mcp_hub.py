"""MCP hub: put rarely used MCP servers behind ONE local proxy (avelino/mcp, MIT) that starts each
server on its first call and shuts it down when idle. Every Claude Code terminal then shares one
backend instead of starting its own copy of every server.

THIS IS THE ONE SCRIPT THAT WORKS OUTSIDE THE PROJECT FOLDER. It touches:
  ~/.mcp-proxy/                the proxy binary, its log, the list of servers it took over (for undo)
  ~/.config/mcp/servers.json   the proxy's server list
  ~/.chrondb/                  a library the proxy itself downloads on its first start (94 MB on Linux)
  ~/.claude.json               your global Claude Code config (backed up before every change)
  autostart entry              Startup folder (Windows) / LaunchAgent (macOS) / systemd user unit (Linux)
Nothing changes without --apply. Every command prints what it will do first.

  python mcp_hub.py status                     binary, proxy running?, servers behind the hub
  python mcp_hub.py plan                       your global MCP servers + 30-day usage + recommendation
  python mcp_hub.py install [--apply] [--tag T]   download the proxy binary from GitHub releases
  python mcp_hub.py move <server> [...] [--apply] move servers behind the hub, add the `hub` entry
  python mcp_hub.py move --port N [--apply]    use another port than 8765 (also together with servers)
  python mcp_hub.py start                      start the proxy now (detached); the first start can take minutes
  python mcp_hub.py stop | restart             the proxy reads its server list only when it starts
  python mcp_hub.py autostart [--remove] [--apply]   start the proxy at login
  python mcp_hub.py restore [<server> ...] [--apply] undo `move` (all servers if none named)

After `move`, tools are named mcp__hub__<server>__<tool>. Restart Claude Code to see them.
Rule of thumb (measured): remote HTTP server -> keep direct (no local process to save);
>= 300 calls in 30 days -> keep direct (used in almost every session); everything else -> hub.

Windows note: releases up to v0.7.0 could not spawn npx/uvx (.cmd shims). The fix was merged
upstream on 2026-11-09; use a release newer than that (install picks the newest release,
pre-releases included, on Windows).
"""
import hashlib
import http.client
import json
import os
import platform
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lib  # noqa: E402

HOME = os.path.expanduser("~")
PROXY_DIR = os.path.join(HOME, ".mcp-proxy")
BIN = os.path.join(PROXY_DIR, "mcp.exe" if os.name == "nt" else "mcp")
SERVERS = os.path.join(HOME, ".config", "mcp", "servers.json")
CLAUDE_JSON = os.path.join(HOME, ".claude.json")
REMOVED = os.path.join(PROXY_DIR, "removed-servers.json")
LOGFILE = os.path.join(PROXY_DIR, "serve.log")
DEFAULT_PORT = 8765
REPO = "avelino/mcp"
FREQUENT_CALLS = 300
START_NOTICE = 10       # seconds without an answer before `start` says what it is waiting for
START_WAIT = 600        # the first start downloads a library; 198 s was measured on a slow line


def addr():
    """The `hub` entry in ~/.claude.json is the one place that says where the proxy listens."""
    url = ((lib.read_json(CLAUDE_JSON).get("mcpServers") or {}).get("hub") or {}).get("url") or ""
    m = re.match(r"http://(127\.0\.0\.1:\d+)/", url)
    return m.group(1) if m else "127.0.0.1:%d" % DEFAULT_PORT


def probe():
    """-> ("proxy", health dict) | ("other", None): some other program has the port | ("free", None)"""
    try:
        with urllib.request.urlopen("http://%s/health" % addr(), timeout=2) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
            return ("proxy", d) if isinstance(d, dict) and "backends_configured" in d else ("other", None)
    except (urllib.error.HTTPError, ValueError, http.client.HTTPException):
        return "other", None
    except OSError:
        pass
    host, port = addr().split(":")
    try:      # nothing useful over HTTP: is anybody there at all?
        socket.create_connection((host, int(port)), timeout=2).close()
        return "other", None
    except OSError:
        return "free", None


def running():
    return probe()[0] == "proxy"


def behind():
    return sorted((lib.read_json(SERVERS).get("mcpServers") or {}).keys())


def status():
    cj = lib.read_json(CLAUDE_JSON)
    state, health = probe()
    return {"binary": BIN if os.path.exists(BIN) else None, "running": state == "proxy", "address": addr(),
            "port_taken_by_another_program": state == "other",
            "needs_restart": state == "proxy" and health["backends_configured"] != len(behind()),
            "servers": behind(),
            "hub_registered": "hub" in (cj.get("mcpServers") or {}),
            "direct": sorted(k for k in (cj.get("mcpServers") or {}) if k != "hub")}


def asset_name():
    arch = {"amd64": "x86_64", "x86_64": "x86_64", "arm64": "aarch64", "aarch64": "aarch64"}.get(
        platform.machine().lower(), platform.machine().lower())
    osn = lib.os_name()
    if osn == "windows":
        return "mcp-%s-pc-windows-msvc.exe" % arch
    if osn == "macos":
        return "mcp-%s-apple-darwin" % arch
    return "mcp-%s-unknown-linux-gnu" % arch


def api(path):
    req = urllib.request.Request("https://api.github.com/repos/%s/%s" % (REPO, path),
                                 headers={"Accept": "application/vnd.github+json", "User-Agent": "mcp-hub-install"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


def pick_release(tag=None):
    if tag:
        return api("releases/tags/" + tag)
    rels = api("releases?per_page=10")
    if lib.os_name() != "windows":      # stable first everywhere except Windows (see module docstring)
        stable = [r for r in rels if not r.get("prerelease")]
        rels = stable or rels
    want = asset_name()
    for r in rels:
        if any(a["name"] == want for a in r.get("assets") or []):
            return r
    raise SystemExit("no release has an asset named %s" % want)


def install(apply, tag=None):
    rel = pick_release(tag)
    want = asset_name()
    asset = next(a for a in rel["assets"] if a["name"] == want)
    print("release %s (%s) · asset %s · %.1f MB\n-> %s" % (rel["tag_name"], rel.get("published_at", "")[:10], want,
                                                             asset["size"] / 2**20, BIN))
    if not apply:
        print("(dry run - add --apply to download)")
        return 0
    os.makedirs(PROXY_DIR, exist_ok=True)
    if os.path.exists(BIN):
        shutil.copy2(BIN, BIN + time.strftime(".bak-%Y%m%d-%H%M%S"))
    req = urllib.request.Request(asset["browser_download_url"], headers={"User-Agent": "mcp-hub-install"})
    with urllib.request.urlopen(req, timeout=300) as r, open(BIN + ".part", "wb") as f:
        shutil.copyfileobj(r, f)
    if os.path.getsize(BIN + ".part") != asset["size"]:
        os.remove(BIN + ".part")
        raise SystemExit("download size mismatch; nothing installed")
    os.replace(BIN + ".part", BIN)
    if os.name != "nt":
        os.chmod(BIN, 0o755)
    with open(BIN, "rb") as f:
        print("installed. sha256 %s" % hashlib.sha256(f.read()).hexdigest())
    return 0


def plan():
    import mcp_placement
    s = status()
    cj = lib.read_json(CLAUDE_JSON)
    print("proxy binary: %s · running: %s · behind hub: %s" % (s["binary"] or "not installed", s["running"],
                                                               ", ".join(s["servers"]) or "-"))
    print("\n%-28s %-7s %9s  recommendation" % ("global server", "kind", "calls/30d"))
    for name, cfg in sorted((cj.get("mcpServers") or {}).items()):
        if name == "hub":
            continue
        remote = "url" in cfg and "command" not in cfg
        calls = mcp_placement.usage_count(name)
        rec = "keep direct (remote)" if remote else ("keep direct (used constantly)" if calls >= FREQUENT_CALLS
                                                     else "HUB")
        print("%-28s %-7s %9d  %s" % (name, "remote" if remote else "stdio", calls, rec))
    print("\nmove:  python .claude/scripts/mcp_hub.py move <server> [...] --apply")
    return 0


def backup(path):
    if os.path.exists(path):
        b = path + time.strftime(".bak-hub-%Y%m%d-%H%M%S")
        shutil.copy2(path, b)
        return b
    return None


def move(names, apply, port=None):
    cj = lib.read_json(CLAUDE_JSON)
    g = cj.get("mcpServers") or {}
    missing = [n for n in names if n not in g]
    if missing:
        raise SystemExit("not in ~/.claude.json global mcpServers: %s" % ", ".join(missing))
    if port and not (port.isdigit() and 1024 <= int(port) <= 65535):
        raise SystemExit("--port must be a number from 1024 to 65535")
    if not names and not port:
        raise SystemExit("name at least one server (see `plan`)")
    if names:
        print("will move behind the hub: %s" % ", ".join(names))
    if port:
        print("the proxy will listen on 127.0.0.1:%s" % port)
    print("will write: %s, %s, %s" % (SERVERS, REMOVED, CLAUDE_JSON))
    if not apply:
        print("(dry run - add --apply)")
        return 0
    where = "127.0.0.1:%s" % port if port else addr()
    was_running = running()
    b = backup(CLAUDE_JSON)
    backup(SERVERS)
    servers = lib.read_json(SERVERS)
    removed = lib.read_json(REMOVED)
    for n in names:
        entry = g.pop(n)
        removed[n] = entry
        servers.setdefault("mcpServers", {})[n] = dict(entry, idle_timeout="adaptive")
    g["hub"] = {"type": "sse", "url": "http://%s/mcp/sse" % where}
    cj["mcpServers"] = g
    for pv in (cj.get("projects") or {}).values():      # a disabled-list entry for a moved server is now stale
        if pv.get("disabledMcpServers"):
            pv["disabledMcpServers"] = [x for x in pv["disabledMcpServers"] if x not in names]
    os.makedirs(PROXY_DIR, exist_ok=True)
    lib.write_json(SERVERS, servers)
    lib.write_json(REMOVED, removed)
    with open(CLAUDE_JSON, "w", encoding="utf-8") as f:
        json.dump(cj, f, indent=2, ensure_ascii=False)
    print("done. backup of ~/.claude.json: %s\nNext: `mcp_hub.py %s`, then restart Claude Code."
          % (b, "restart" if was_running else "start"))
    if port and os.path.exists(autostart_target()):
        print("The login entry still names the old port: `mcp_hub.py autostart --apply` rewrites it.")
    return 0


def restore(names, apply):
    removed = lib.read_json(REMOVED)
    names = names or sorted(removed)
    names = [n for n in names if n in removed]
    if not names:
        print("nothing to restore")
        return 0
    print("will move back to ~/.claude.json: %s" % ", ".join(names))
    if not apply:
        print("(dry run - add --apply)")
        return 0
    b = backup(CLAUDE_JSON)
    cj = lib.read_json(CLAUDE_JSON)
    servers = lib.read_json(SERVERS)
    for n in names:
        cj.setdefault("mcpServers", {})[n] = removed.pop(n)
        (servers.get("mcpServers") or {}).pop(n, None)
    if not (servers.get("mcpServers") or {}):
        (cj.get("mcpServers") or {}).pop("hub", None)
    lib.write_json(SERVERS, servers)
    lib.write_json(REMOVED, removed)
    with open(CLAUDE_JSON, "w", encoding="utf-8") as f:
        json.dump(cj, f, indent=2, ensure_ascii=False)
    print("restored. backup: %s. Restart Claude Code." % b)
    return 0


def start():
    state, health = probe()
    if state == "other":
        print("port %s is used by another program. Pick a free one: "
              "python .claude/scripts/mcp_hub.py move --port %d --apply, then start again"
              % (addr().split(":")[1], int(addr().split(":")[1]) + 1))
        return 1
    if state == "proxy":
        n, want = health["backends_configured"], len(behind())
        if n != want and not proxy_pids():
            print("another MCP proxy (not started from %s) answers on %s. Pick a free port: "
                  "python .claude/scripts/mcp_hub.py move --port %d --apply, then start again"
                  % (BIN, addr(), int(addr().split(":")[1]) + 1))
            return 1
        print("proxy already running on %s" % addr())
        if n != want:
            print("but it was started with %d server(s) and the list now has %d. It reads the list only at "
                  "start: python .claude/scripts/mcp_hub.py restart" % (n, want))
            return 1
        return 0
    if not os.path.exists(BIN):
        raise SystemExit("proxy binary missing: python .claude/scripts/mcp_hub.py install --apply")
    log = open(LOGFILE, "ab")
    kwargs = {"stdin": subprocess.DEVNULL, "stdout": log, "stderr": log, "cwd": PROXY_DIR}
    if os.name == "nt":
        kwargs["creationflags"] = 0x00000008 | 0x08000000
    else:
        kwargs["start_new_session"] = True
    proc = None
    if not proxy_pids():      # on Windows a second copy does not fail: both end up on the same port
        proc = subprocess.Popen([BIN, "serve", "--http", addr()], **kwargs)
    began, notice = time.time(), START_NOTICE
    while time.time() - began < START_WAIT:
        time.sleep(0.5)
        if running():
            print("proxy started on %s (log: %s)" % (addr(), LOGFILE))
            return 0
        waited = time.time() - began
        if proc:
            gone = proc.poll() is not None
        else:      # started earlier by somebody else; listing processes is slow, so not on every round
            gone = waited >= notice and not proxy_pids()
        if gone:
            print("the proxy stopped before it answered on %s%s; see %s"
                  % (addr(), " (exit code %s)" % proc.returncode if proc else "", LOGFILE))
            return 1
        if waited >= notice:
            print("the proxy is running but does not answer yet (%d s). On its first start it downloads a "
                  "library (about 32 MB) to ~/.chrondb; waiting up to %d minutes. It keeps running if you "
                  "stop this command." % (waited, START_WAIT // 60) if notice == START_NOTICE
                  else "still waiting (%d s)" % waited, flush=True)
            notice += 30
    print("the proxy is still running but did not answer on %s within %d minutes. Look at the end of %s, "
          "then `mcp_hub.py status`" % (addr(), START_WAIT // 60, LOGFILE))
    return 1


def proxy_pids():
    """Processes started from OUR binary path; a proxy installed elsewhere is not ours to stop."""
    if os.name == "nt":
        cmd = ["powershell", "-NoProfile", "-Command",
               "Get-CimInstance Win32_Process -Filter \"Name='%s'\" | ForEach-Object "
               "{ \"$($_.ProcessId)|$($_.ExecutablePath)\" }" % os.path.basename(BIN)]
    else:
        cmd = ["ps", "-axo", "pid=,args="]
    r = subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace", timeout=30,
                       creationflags=lib.NO_WINDOW)
    pids = []
    for line in (r.stdout or "").splitlines():
        pid, _, path = line.strip().partition("|" if os.name == "nt" else " ")
        ours = os.path.normcase(path) == os.path.normcase(BIN) if os.name == "nt" \
            else path.strip().startswith(BIN + " serve")
        if pid.isdigit() and ours:
            pids.append(int(pid))
    return pids


def end_process(pid, force=False):
    if os.name == "nt":      # /T: the servers it started go with it
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True,
                       creationflags=lib.NO_WINDOW)
        return
    try:
        os.kill(pid, signal.SIGKILL if force else signal.SIGTERM)
    except ProcessLookupError:
        pass


def stop():
    pids = proxy_pids()
    if not pids:
        print("no proxy started from %s is running" % BIN)
        return 0
    for force in (False, True):      # v0.7.0 on Linux logs "shutting down" on SIGTERM and then never exits
        for pid in pids:
            end_process(pid, force)
        for _ in range(20):
            pids = proxy_pids()
            if not pids:
                print("proxy stopped")
                return 0
            time.sleep(0.5)
    print("could not stop the proxy: process %s is still running" % ", ".join(map(str, pids)))
    return 1


def autostart_target():
    osn = lib.os_name()
    if osn == "windows":
        return os.path.join(os.environ.get("APPDATA", HOME), "Microsoft", "Windows", "Start Menu", "Programs",
                            "Startup", "mcp-hub.vbs")
    if osn == "macos":
        return os.path.join(HOME, "Library", "LaunchAgents", "local.mcp-hub.plist")
    return os.path.join(HOME, ".config", "systemd", "user", "mcp-hub.service")


def autostart_body():
    osn = lib.os_name()
    if osn == "windows":
        # hidden window
        return ("' MCP hub: starts the proxy hidden at login.\r\n"
                "Set sh = CreateObject(\"WScript.Shell\")\r\n"
                "sh.Run \"cmd /c \"\"\"\"%s\"\" serve --http %s 2>> \"\"%s\"\"\"\"\", 0, False\r\n" % (BIN, addr(), LOGFILE))
    if osn == "macos":
        return ("<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n<!DOCTYPE plist PUBLIC \"-//Apple//DTD PLIST 1.0//EN\" "
                "\"http://www.apple.com/DTDs/PropertyList-1.0.dtd\">\n<plist version=\"1.0\"><dict>\n"
                "<key>Label</key><string>local.mcp-hub</string>\n<key>ProgramArguments</key><array>"
                "<string>%s</string><string>serve</string><string>--http</string><string>%s</string></array>\n"
                "<key>RunAtLoad</key><true/>\n<key>KeepAlive</key><true/>\n"
                "<key>StandardErrorPath</key><string>%s</string>\n</dict></plist>\n" % (BIN, addr(), LOGFILE))
    return ("[Unit]\nDescription=MCP hub proxy\n\n[Service]\nExecStart=%s serve --http %s\nRestart=on-failure\n\n"
            "[Install]\nWantedBy=default.target\n" % (BIN, addr()))


def autostart(remove, apply):
    target = autostart_target()
    print("%s autostart entry: %s" % ("remove" if remove else "write", target))
    if not apply:
        print("(dry run - add --apply)")
        return 0
    if remove:
        try:
            os.remove(target)
        except OSError:
            pass
        return 0
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, "w", encoding="utf-8", newline="") as f:
        f.write(autostart_body())
    if lib.os_name() == "macos":
        print("load now: launchctl load %s" % target)
    elif lib.os_name() == "linux":
        print("enable: systemctl --user enable --now mcp-hub.service")
    return 0


def main(argv):
    cmd = argv[0] if argv else "status"
    apply = "--apply" in argv
    names = [a for a in argv[1:] if not a.startswith("--") and a not in (lib.arg(argv, "--tag"), lib.arg(argv, "--port"))]
    if cmd == "status":
        print(json.dumps(status(), indent=2))
        return 0
    if cmd == "plan":
        return plan()
    if cmd == "install":
        return install(apply, lib.arg(argv, "--tag"))
    if cmd == "move":
        return move(names, apply, lib.arg(argv, "--port"))
    if cmd == "restore":
        return restore(names, apply)
    if cmd == "start":
        return start()
    if cmd == "stop":
        return stop()
    if cmd == "restart":
        return stop() or start()
    if cmd == "autostart":
        return autostart("--remove" in argv, apply)
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
