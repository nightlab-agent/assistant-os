"""Brain in the browser: a local, read-only view of memory, threads, lessons, work log and scorecard.

  python brain_web.py open [--port 8787]    start (detached) and open the browser
  python brain_web.py serve [--port 8787]   run in the foreground
  python brain_web.py stop

Binds to 127.0.0.1 only and refuses requests for any other host name. Serves nothing from private/ and no note with `visibility: private`.
No JavaScript dependencies, no network calls: one page rendered by the standard library.
"""
import html
import http.client
import http.server
import json
import os
import re
import secrets
import socket
import socketserver
import sys
import urllib.parse
import webbrowser

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lib  # noqa: E402

PID_FILE = os.path.join(lib.STATE_DIR, "brain-web.json")
TABS = [("bridge", "Last session"), ("threads", "Threads"), ("rules", "Rules"), ("lessons", "Lessons"),
        ("work", "Work log"), ("decisions", "Decisions"), ("scorecard", "Scorecard"), ("health", "Health")]
CSS = """
:root{--bg:#fbfaf7;--fg:#1d1c1a;--mut:#6b675f;--line:#e4e0d6;--acc:#9a3412;--card:#fff;--ok:#166534;--bad:#b91c1c;--warn:#a16207}
@media (prefers-color-scheme:dark){:root{--bg:#161513;--fg:#ece9e2;--mut:#a09b90;--line:#2e2c28;--acc:#fb923c;--card:#1e1d1a;--ok:#4ade80;--bad:#f87171;--warn:#facc15}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.6 Georgia,'Iowan Old Style',serif}
header{padding:20px 16px 0;max-width:920px;margin:0 auto}h1{font-size:22px;margin:0 0 4px}.sub{color:var(--mut);font:13px system-ui,sans-serif}
nav{display:flex;gap:4px;flex-wrap:wrap;margin:16px 0 0;border-bottom:1px solid var(--line)}
nav a{font:14px system-ui,sans-serif;padding:8px 12px;color:var(--mut);text-decoration:none;border-bottom:2px solid transparent}
nav a.on{color:var(--fg);border-color:var(--acc)}main{max-width:920px;margin:0 auto;padding:20px 16px 64px}
h2{font-size:18px;margin:28px 0 8px}h3{font-size:16px;margin:20px 0 6px}code{font:13px ui-monospace,Consolas,monospace;background:var(--line);padding:1px 4px;border-radius:3px}
pre{background:var(--card);border:1px solid var(--line);padding:12px;overflow-x:auto;border-radius:6px}pre code{background:none;padding:0}
blockquote{margin:8px 0;padding:6px 12px;border-left:3px solid var(--acc);background:var(--card)}
table{border-collapse:collapse;width:100%;font:14px system-ui,sans-serif}td,th{border-bottom:1px solid var(--line);padding:6px 8px;text-align:left;vertical-align:top}
.ok{color:var(--ok)}.red,.FAIL{color:var(--bad)}.amber,.warn{color:var(--warn)}.mut{color:var(--mut)}ul{padding-left:20px}del{color:var(--mut)}
"""


def inline(s):
    s = html.escape(s)
    s = re.sub(r"`([^`]+)`", r"<code>\1</code>", s)
    s = re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", s)
    s = re.sub(r"~~([^~]+)~~", r"<del>\1</del>", s)
    s = re.sub(r"\[\[([^\]|]+)(?:\|([^\]]+))?\]\]", lambda m: "<i>%s</i>" % (m.group(2) or m.group(1)), s)
    s = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r'<a href="\2" rel="noreferrer">\1</a>', s)
    return s


def md(text):
    """Small Markdown subset: headings, lists, quotes, fenced code, paragraphs."""
    text = re.sub(r"<!--.*?-->", "", text, flags=re.S)
    out, in_code, in_list = [], False, False
    for line in text.split("\n"):
        if line.strip().startswith("```"):
            out.append("</code></pre>" if in_code else "<pre><code>")
            in_code = not in_code
            continue
        if in_code:
            out.append(html.escape(line))
            continue
        is_item = re.match(r"^\s*[-*]\s+", line)
        if in_list and not is_item:
            out.append("</ul>")
            in_list = False
        h = re.match(r"^(#{1,4})\s+(.*)", line)
        if h:
            n = min(4, len(h.group(1)) + 1)
            out.append("<h%d>%s</h%d>" % (n, inline(h.group(2)), n))
        elif is_item:
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append("<li>%s</li>" % inline(line[is_item.end():]))
        elif line.startswith(">"):
            out.append("<blockquote>%s</blockquote>" % inline(line.lstrip("> ")))
        elif line.strip():
            out.append("<p>%s</p>" % inline(line))
    if in_list:
        out.append("</ul>")
    if in_code:
        out.append("</code></pre>")
    return "\n".join(out)


def memory_file(name):
    meta, body = lib.frontmatter(lib.read_text(os.path.join(lib.MEMORY_DIR, name), "*(%s is missing)*" % name))
    if meta.get("visibility", "").lower() == "private":
        return "<p>This note is private.</p>"
    return md(body)


def tab_lessons():
    rows = []
    hidden = 0
    if os.path.isdir(lib.LESSONS_DIR):
        for f in sorted(os.listdir(lib.LESSONS_DIR)):
            if f.endswith(".md") and f != "INDEX.md":
                meta, body = lib.frontmatter(lib.read_text(os.path.join(lib.LESSONS_DIR, f), ""))
                if meta.get("visibility", "").lower() == "private":
                    hidden += 1
                    continue
                if lib.has_secret(body):
                    continue
                rows.append("<tr><td><b>%s</b><br><span class=mut>%s</span></td><td>%s</td></tr>" % (
                    html.escape(f[:-3]), html.escape(meta.get("confidence", "unknown")),
                    html.escape(meta.get("description", ""))))
    notice = ""
    if hidden:
        notice = "<p class=mut>%d private lesson%s hidden.</p>" % (hidden, "" if hidden == 1 else "s")
    if not rows:
        return notice or "<p>No lessons yet.</p>"
    return notice + "<table><tr><th>Lesson</th><th>What it says</th></tr>%s</table>" % "".join(rows)


def tab_work():
    import work_log
    rows = []
    for when, meta, body, _ in work_log.records()[:80]:
        rows.append("<tr><td class=mut>%s</td><td>%s</td><td>%s</td></tr>" % (
            when.strftime("%Y-%m-%d %H:%M"), html.escape(meta.get("project", "")), inline(body.split("\n", 1)[0][:400])))
    return ("<p class=mut>The agent's own records, not verified facts.</p><table><tr><th>When</th><th>Project</th>"
            "<th>Summary</th></tr>%s</table>" % "".join(rows)) if rows else "<p>No work records yet.</p>"


def tab_scorecard():
    import scorecard
    c = scorecard.card(7)
    rows = "".join("<tr><td class=%s>%s</td><td>%s</td><td>%s</td><td class=mut>%s</td></tr>" % (
        l["status"].replace(" ", ""), l["status"], l["measure"], "-" if l["value"] is None else "%s%s" % (l["value"], l["unit"]),
        html.escape(l["todo"]) if l["status"] in ("red", "amber") else "") for l in c["lines"])
    return ("<p class=mut>%s · last 7 days · %d sessions (8+ messages) · %d work records</p><table><tr><th>Status</th>"
            "<th>Measure</th><th>Value</th><th>What to do</th></tr>%s</table>"
            % (c["week"], c["context"]["sessions"], c["context"]["work_records"], rows))


def tab_health():
    import doctor
    rows = "".join("<tr><td class=%s>%s</td><td>%s</td><td class=mut>%s</td></tr>" % (
        r["status"], r["status"], html.escape(r["check"]), html.escape(r["detail"])) for r in doctor.checks())
    return "<table><tr><th>Status</th><th>Check</th><th>Detail</th></tr>%s</table>" % rows


def page(tab):
    cfg = lib.config()
    body = {"bridge": lambda: memory_file("Last-Session.md"), "threads": lambda: memory_file("Threads.md"),
            "rules": lambda: memory_file("Rules.md"), "decisions": lambda: memory_file("Decisions.md"),
            "lessons": tab_lessons, "work": tab_work, "scorecard": tab_scorecard, "health": tab_health}.get(tab)
    try:
        content = body() if body else "<p>Unknown tab.</p>"
    except Exception as e:   # noqa: BLE001
        content = "<p class=red>Could not render: %s</p>" % html.escape(str(e))
    nav = "".join('<a href="/?tab=%s"%s>%s</a>' % (k, ' class="on"' if k == tab else "", t) for k, t in TABS)
    return ("<!doctype html><html lang=en><meta charset=utf-8><meta name=viewport content='width=device-width,"
            "initial-scale=1'><title>%s</title><style>%s</style><header><h1>%s</h1><div class=sub>%s · v%s · %s</div>"
            "<nav>%s</nav></header><main>%s</main></html>" % (
                html.escape(cfg.get("assistant_name") or "Assistant"), CSS,
                html.escape(cfg.get("assistant_name") or "Assistant"), html.escape(lib.ROOT),
                html.escape(str(cfg.get("version"))), html.escape(lib.machine_name()), nav, content))


class Handler(http.server.BaseHTTPRequestHandler):
    def local_host(self):
        """The Host header must be this machine's own name. Another name that resolves to
        127.0.0.1 (DNS rebinding) would let a website read these pages."""
        host = (self.headers.get("Host") or "").strip().lower()
        return re.match(r"(127\.0\.0\.1|localhost)(:\d+)?\Z", host) is not None

    def do_GET(self):   # noqa: N802
        if not self.local_host():
            self.send_error(403)
            return
        u = urllib.parse.urlparse(self.path)
        if u.path == "/ping":
            data, ctype = b"ok " + self.server.run_id.encode("ascii"), "text/plain"
        elif u.path == "/":
            tab = (urllib.parse.parse_qs(u.query).get("tab") or ["bridge"])[0]
            data, ctype = page(tab).encode("utf-8"), "text/html; charset=utf-8"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")   # no page may load /ping as a script
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


class Server(http.server.ThreadingHTTPServer):
    def server_bind(self):
        """HTTPServer looks up the name of 127.0.0.1 before it listens. Where that lookup is slow it takes longer
        than `open` waits, and nothing here uses the name."""
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


SLOW = "no answer in time"
OLD_SERVER = ("port %s answers like a server from an older version, which cannot be told from another program. "
              "If process %s is that server, end it yourself.")


def ping(port, timeout=1):
    """What the program on this port answers to /ping; SLOW after the timeout, None when nothing is there."""
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        c.request("GET", "/ping")
        return c.getresponse().read(100)
    except http.client.HTTPException:
        return b""
    except socket.timeout:   # a busy server is still running; Windows also takes seconds to refuse a closed port
        return SLOW
    except OSError:
        return None
    finally:
        c.close()


def is_ours(answer, state):
    """Only the server that wrote the state file knows its token, so its process id is still its own."""
    return bool(state.get("token")) and answer == ("ok %s" % state["token"]).encode("utf-8")


def is_old(answer, state):
    """Before the token, the server answered "ok" and wrote only its process id and port."""
    return bool(state.get("pid")) and not state.get("token") and answer == b"ok"


def alive(port):
    return is_ours(ping(port), lib.read_json(PID_FILE))


def main(argv):
    cmd = argv[0] if argv else "open"
    port = int(lib.arg(argv, "--port", (lib.read_json(PID_FILE).get("port") or 8787)))
    if cmd == "serve":
        srv = Server(("127.0.0.1", port), Handler)
        srv.run_id = secrets.token_hex(16)
        lib.write_json(PID_FILE, {"pid": os.getpid(), "port": port, "token": srv.run_id})
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        return 0
    if cmd == "open":
        if not alive(port):
            state, answer = lib.read_json(PID_FILE), ping(port)
            if is_old(answer, state) and state.get("port") == port:
                print(OLD_SERVER % (port, state["pid"]))
                return 0
            if isinstance(answer, bytes):
                print("port %d is used by another program, or by a server that this folder did not start last; "
                      "end it, or choose another port with --port" % port)
                return 0
            lib.spawn_detached("brain_web.py", ["serve", "--port", str(port)])
            import time
            for _ in range(20):
                time.sleep(0.25)
                if alive(port):
                    break
        url = "http://127.0.0.1:%d/" % port
        print(url if alive(port) else "server did not start on port %d" % port)
        if alive(port) and "--no-browser" not in argv:
            webbrowser.open(url)
        return 0
    if cmd == "stop":
        state = lib.read_json(PID_FILE)
        pid, port = state.get("pid"), state.get("port") or port
        # The system can give the number of an ended process to another program, so the number alone proves nothing.
        answer = ping(port, timeout=5)
        if answer is SLOW:
            print("port %s did not answer in time; no process was ended. Try again." % port)
            return 1
        ours = is_ours(answer, state)
        if pid and ours:
            try:
                if os.name == "nt":
                    import subprocess
                    ended = subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True,
                                           creationflags=lib.NO_WINDOW).returncode == 0
                else:
                    os.kill(pid, 15)
                    ended = True
            except OSError:
                ended = False
            if not ended:
                print("could not end the server, process %s" % pid)
                return 1
        try:
            os.remove(PID_FILE)
        except OSError:
            pass
        if ours:
            print("stopped")
        elif is_old(answer, state):
            print(OLD_SERVER % (port, pid))
        else:
            print("the server was not running; no process was ended")
        return 0
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
