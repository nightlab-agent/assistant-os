"""Tool guard: stops repeated mistakes with a hook instead of an instruction.

  python guard.py pre     PreToolUse   deny / ask / remind, driven by .claude/guards.json
  python guard.py post    PostToolUse  reminders after a tool ran
  python guard.py list    show active guards
  python guard.py test --tool Bash --command "git push --force"     dry run, prints the decision

Every deny/ask whose guard names a `lesson` is logged as a `recurred` verdict: the lesson was in
memory and the mistake was still attempted. That number is what the scorecard watches.

A guard never crashes the tool call: on any internal error it stays silent (exit 0) and writes
the error to health.json. Blocking a tool must always be a deliberate rule, never a bug.
"""
import io
import json
import os
import re
import subprocess
import sys
import time
import tokenize

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lib  # noqa: E402

GUARDS_FILE = os.path.join(lib.CLAUDE_DIR, "guards.json")
QUIET_DIR = os.path.join(lib.STATE_DIR, "guard-quiet")
COMMIT_RE = re.compile(r"\bgit\b[^|;&]*\bcommit\b")

# ---------------------------------------------------------------- builtins
HEREDOC = re.compile(r"(?<!<)<<-?[ \t]*(['\"]?)(\w+)\1")
PYTHON = re.compile(r"(?:^|[\s/\\])python[\d.]*(?:\.exe)?(?=\s|$)")
QUOTED = re.compile(r"'[^']*'|\"[^\"]*\"")
# `.replace(` is deliberately absent: read-only one-liners like print(s.replace('\n',' '))
# were 9 of 236 past blocks, all false alarms, each one costing a turn.
WRITES = re.compile(r"\.write\(|write_text\(|open\([^)]*['\"][wa]\+?['\"]")
ESCAPE = re.compile(r"\\[nrtdsbwx0'\"]")


def escape_in_plain_string(code):
    """Is there a backslash escape in a string that is NOT raw? None if the code cannot be read.
    A raw string keeps its backslashes, so its text reaches the file as written."""
    starts = {getattr(tokenize, n, None) for n in ("FSTRING_START", "TSTRING_START")} - {None}
    middles = {getattr(tokenize, n, None) for n in ("FSTRING_MIDDLE", "TSTRING_MIDDLE")} - {None}
    ends = {getattr(tokenize, n, None) for n in ("FSTRING_END", "TSTRING_END")} - {None}
    raw = []                        # Python 3.12+ splits an f-string into start, middle and end
    try:
        for t in tokenize.generate_tokens(io.StringIO(code).readline):
            if t.type == tokenize.ERRORTOKEN:      # before 3.12 broken code gives this, not an exception
                return None
            if t.type == tokenize.STRING:
                if "r" not in re.match(r"[A-Za-z]*", t.string).group(0).lower() and ESCAPE.search(t.string):
                    return True
            elif t.type in starts:
                raw.append("r" in t.string.lower())
            elif t.type in ends:
                raw.pop()
            elif t.type in middles and not raw[-1] and ESCAPE.search(t.string):
                return True
        return False
    except (tokenize.TokenError, SyntaxError):
        return None


def heredoc_python_write(data, guard):
    """A heredoc whose body Python runs, that writes a file and has an escape Python would interpret.
    `cat > x.py <<'EOF'` stores the text as it is: that is the way around this guard, not a mistake."""
    cmd = ((data.get("tool_input") or {}).get("command") or "").replace("\r\n", "\n")
    pos = 0
    while True:
        m = HEREDOC.search(cmd, pos)
        line_end = cmd.find("\n", m.end()) if m else -1
        if line_end < 0:
            return False
        end = re.compile(r"^[ \t]*%s[ \t]*$" % re.escape(m.group(2)), re.M).search(cmd, line_end + 1)
        body = cmd[line_end + 1:end.start() if end else len(cmd)]      # what follows is not Python's input
        before, after = (QUOTED.sub(lambda q: re.sub(r"[;&|$]", " ", q.group(0)[1:-1]), text) for text in
                         (cmd[pos:m.start()].replace("\\\n", " ").rsplit("\n", 1)[-1], cmd[m.end():line_end]))
        fed = [re.split(r"\$\(|[;&|]", before)[-1]] + re.findall(r"(?<!\|)\|(?!\|)([^;&|]*)", after)
        if any(PYTHON.search(command) for command in fed) and WRITES.search(body):
            # quoted tag: the shell leaves the body alone, so only Python's own reading matters
            found = escape_in_plain_string(body) if m.group(1) else None
            if ESCAPE.search(body) if found is None else found:
                return True
        pos = end.end() if end else len(cmd)


HEREDOC_BODY = re.compile(r"(<<-?\s*(['\"]?)(\w+)\2[^\n]*)\n(?:[\s\S]*?\n)??[ \t]*\3(?!\w)")
QUOTED_OR_COMMENT = re.compile(r"'([^']*)'|\"((?:\\[\s\S]|[^\"\\])*)\"|(?<!\S)#[^\n]*")
GIT_SUB = re.compile(r"\bgit(?:\.exe)?((?:\s+-[Cc]\s+\S+|\s+-(?![Cc]\s)\S+)*)\s+(add|stage|commit)(?=\s|$)(.*)")
GIT_FOLDER = re.compile(r"\s-C\s+(\S+)")
CD = re.compile(r"^[\s({]*(?:cd|pushd|Set-Location)\s+(\S+)", re.I)
# -a alone or in a cluster (-am, -qam). Letters after -m, -F, -c, -C, -t, -S or -u are its value.
COMMIT_ALL = re.compile(r"(?:^|\s)(?:--all|-[^-\smFcCtSu]*a\S*)(?=\s|$)")
SCAN_FILE_MAX = 1024 * 1024
SCAN_SECONDS = 3.5          # for all git calls and reads together: the hook is killed after 5 s


def commit_scans(cmd, cwd):
    """What to read for each commit in the command: (folder, tracked changes too, untracked too, git options).
    The options are None when no commit could be read from the command: then it is a guess."""
    quoted = []

    def hide(m):
        # A message may hold "-a", ";" or the words "git add"; a quoted folder is still needed.
        if m.group(0).startswith("#"):
            return ""
        quoted.append(m.group(1) if m.group(1) is not None else m.group(2))
        return "QUOTED%d" % (len(quoted) - 1)

    def folder(base, word):
        m = re.match(r"QUOTED(\d+)$", word)
        path = os.path.join(base, os.path.expanduser(quoted[int(m.group(1))] if m else word.rstrip(")")))
        return path if os.path.isdir(path) else base

    def plain(options):
        return re.sub(r"QUOTED(\d+)", lambda m: "".join(quoted[int(m.group(1)):][:1]), options)

    text = QUOTED_OR_COMMENT.sub(hide, HEREDOC_BODY.sub(r"\1", cmd))
    text = re.sub(r"[\\`]\r?\n", " ", text)              # a continued line is one command
    scans, staged = [], False
    for part in re.split(r"[;&|\n]", text):
        m = CD.search(part)
        if m:
            cwd = folder(cwd, m.group(1))
        m = GIT_SUB.search(part)
        if not m:
            continue
        if m.group(2) != "commit":
            staged = True                   # `git add` with any path: all of it, no path parsing
            continue
        if "--dry-run" in m.group(3).split():
            continue
        where = cwd
        for word in GIT_FOLDER.findall(m.group(1)):
            where = folder(where, word)
        scans.append((where, staged or bool(COMMIT_ALL.search(m.group(3))), staged, plain(m.group(1))))
    return scans or [(cwd, False, False, None)]


def git_out(args, cwd, deadline):
    r = subprocess.run(["git"] + args, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                       timeout=max(0.05, deadline - time.time()), creationflags=lib.NO_WINDOW)
    return r.stdout or b""


def diff_has_secret(cwd, deadline, *args):
    # diff.relative would hide changes outside the current subfolder.
    out = git_out(["-c", "diff.relative=false", "diff", "--unified=0", "--no-color"] + list(args),
                  cwd, deadline).decode("utf-8", "replace")
    return lib.has_secret("\n".join(l[1:] for l in out.splitlines()
                                    if l.startswith("+") and not l.startswith("+++")))


def untracked_has_secret(cwd, deadline):
    # From the top of the repository: `git add -A` in a subfolder stages the whole tree.
    top = os.fsdecode(git_out(["rev-parse", "--show-toplevel"], cwd, deadline)).rstrip("\r\n")
    if not top:
        return False
    for name in git_out(["ls-files", "--others", "--exclude-standard", "-z"], top, deadline).split(b"\0"):
        if time.time() > deadline:
            return False
        path = os.path.join(top, os.fsdecode(name))
        try:
            if not name or os.path.islink(path) or not os.path.isfile(path) \
                    or os.path.getsize(path) > SCAN_FILE_MAX:
                continue
            with open(path, "rb") as f:
                body = f.read()
        except OSError:
            continue
        if b"\0" not in body[:8192] and lib.has_secret(body.decode("utf-8", "replace")):
            return True
    return False


def secret_in_staged(data, guard):
    """On `git commit`: do the lines it would add contain something that looks like a secret?

    The guard runs before the command, so `commit -a` and `git add ... && git commit` have staged
    nothing yet. For those the working tree is read as well.
    """
    cmd = (data.get("tool_input") or {}).get("command") or ""
    if not COMMIT_RE.search(cmd):
        return False
    deadline = time.time() + SCAN_SECONDS
    try:
        for cwd, changed, untracked, _ in commit_scans(cmd, data.get("cwd") or lib.ROOT):
            # Index and working tree apart, not `diff HEAD`: that fails before the first commit.
            if (diff_has_secret(cwd, deadline, "--cached")
                    or changed and diff_has_secret(cwd, deadline)
                    or untracked and untracked_has_secret(cwd, deadline)):
                return True
    except (OSError, subprocess.TimeoutExpired):
        pass
    return False


EMAIL_OPTION = re.compile(r"\s-c\s+user\.email=(\S*)", re.I)
# The command sets the address itself: what `git config` says now is not what the commit will use.
EMAIL_SET = re.compile(r"\bconfig\b[^;&|\n]*\buser\.email[ \t]+[^\s;&|<>-]|\bGIT_(?:AUTHOR|COMMITTER)_EMAIL\b", re.I)
IDENTITY_SECONDS = 1        # comes on top of SCAN_SECONDS, and the hook is killed after 5 s


def git_identity(data, guard):
    """On `git commit`: both addresses, when the repository's user.email is not the configured `git_email`."""
    cmd = (data.get("tool_input") or {}).get("command") or ""
    expected = lib.config().get("git_email")
    if not isinstance(expected, str) or not expected.strip() or not COMMIT_RE.search(cmd) or EMAIL_SET.search(cmd):
        return False
    expected = expected.strip()
    deadline = time.time() + IDENTITY_SECONDS
    try:
        for cwd, _, _, options in commit_scans(cmd, data.get("cwd") or lib.ROOT):
            if options is None:
                continue
            given = EMAIL_OPTION.findall(options)       # `git -c user.email=...` wins over the config
            actual = given[-1] if given else \
                git_out(["config", "user.email"], cwd, deadline).decode("utf-8", "replace").strip()
            if "$" not in actual and actual.lower() != expected.lower():
                return "user.email is %s, git_email is %s." % (actual or "not set", expected)
    except (OSError, subprocess.TimeoutExpired):
        pass
    return False


DELETE = re.compile(r"(?<![\w.-])(?:rm|rmdir|del|Remove-Item)\s+(.*)", re.I)
FIND = re.compile(r"(?<![\w.-])find\s+(.*)")
# -r alone or in a cluster (-rf, -vR), --recursive, PowerShell's -Recurse, cmd's /s. Not -Force.
RECURSIVE = re.compile(r"(?:-[dfivx]*r[a-z]*(?::\$true)?|--r[a-z]*|(?:/[a-z])*/s(?:/[a-z])*)[\\_\"')}]*$", re.I)
WORD = re.compile(r"(?:\"[^\"]*\"|'[^']*'|[^\s,\"']|[\"'])+")
GIT_BEFORE = re.compile(r"(?<![\w.-])git(?:\.exe)?(?:\s+-[Cc]\s+\S+|\s+-\S+)*\s+$")
NOT_A_TARGET = re.compile(r"(?<![\d<])(?!<<<)&?\d*[<>]+&?[ \t]*[^\s;&|]*|\s-(?:ErrorAction|EA)\s+\w+", re.I)


def recursive_delete(data, guard):
    """A recursive delete, unless every target matches the guard's `unless`."""
    def plain(m):
        # A quoted name may hold "#" or "&". A quoted command (bash -c "rm ...") is read as it is.
        text = m.group(0)
        if text.startswith("#"):
            return ""
        return text if DELETE.search(text) else re.sub(r"[#;&|<>\n]", "_", text)

    def listed(words):
        return bool(words) and all(re.search(guard.get("unless") or r"(?!)", w, re.I) for w in words)

    cmd = (data.get("tool_input") or {}).get("command") or ""
    if not (DELETE.search(cmd) or FIND.search(cmd)):
        return False
    # Comments go first: the shell does not continue one, even when it ends in a backtick.
    text = re.sub(r"(?:[\\`]|(?<=,))\r?\n", " ", QUOTED_OR_COMMENT.sub(plain, cmd))
    # Redirections go before the split: the & in 2>&1 does not end the command.
    for part in re.split(r"[;&|\n]", NOT_A_TARGET.sub(" ", text)):
        rm, find = DELETE.search(part), FIND.search(part)
        words = WORD.findall(rm.group(1)) if rm else []
        if any(RECURSIVE.match(w) for w in words):
            # `git rm -r` refuses to drop changed files unless it is forced.
            if GIT_BEFORE.search(part[:rm.start()]) and not re.search(r"\s(-\w*f|--force)", part):
                continue
        elif not (find and re.search(r"\s-delete\b", part)):
            continue
        if find and (not rm or find.start() < rm.start()):
            folders, names = find_targets(WORD.findall(find.group(1)))
            if not listed(folders) and not listed(names):
                return True
        elif not listed([w for w in words if not re.match(r"-|(?:/[a-z])+$|[(){}]+$", w, re.I)]):
            return True
    return False


def find_targets(words):
    """The folders `find` starts from, and the names it is limited to (none if it can match others)."""
    start = next((i for i, w in enumerate(words) if re.match(r"[-(!\\]", w)), len(words))
    names = [b for a, b in zip(words, words[1:]) if a in ("-name", "-iname", "-path", "-ipath")]
    return words[:start], [] if {"!", "\\!", "-not", "-o", "-or"} & set(words) else names


MCP_ADD = re.compile(r"\bclaude\s+mcp\s+add\b|\bmcp(\.exe)?\s+add\b")
MCP_WRITE = re.compile(r"mcpServers[\s\S]*(json\.dump|\.write\(|Set-Content|Out-File)")
MCP_FILE = re.compile(r"\.claude\.json$|\.mcp\.json$|[\\/]\.config[\\/]mcp[\\/]servers\.json$")


def mcp_add(data, guard):
    ti = data.get("tool_input") or {}
    if data.get("tool_name") in ("Edit", "Write"):
        return bool(MCP_FILE.search(ti.get("file_path") or ""))
    cmd = ti.get("command") or ""
    return bool(MCP_ADD.search(cmd) or MCP_WRITE.search(cmd)) and not COMMIT_RE.search(cmd)


BUILTINS = {"heredoc_python_write": heredoc_python_write, "secret_in_staged": secret_in_staged,
            "mcp_add": mcp_add, "recursive_delete": recursive_delete, "git_identity": git_identity}


# ---------------------------------------------------------------- engine
def guards(event):
    out = []
    for g in lib.read_json(GUARDS_FILE).get("guards") or []:
        if g.get("event", "pre") != event or g.get("off"):
            continue
        if g.get("module") and not lib.enabled(g["module"]):
            continue
        out.append(g)
    return out


def matches(g, data):
    """Truthy when the guard applies. A builtin may return a text: it is added to the guard's message."""
    tools = g.get("tools")
    if tools and data.get("tool_name") not in tools:
        return False
    if g.get("builtin"):
        fn = BUILTINS.get(g["builtin"])
        return fn(data, g) if fn else False
    text = str((data.get("tool_input") or {}).get(g.get("field", "command")) or "")
    if not text or not g.get("pattern"):
        return False
    if not re.search(g["pattern"], text, re.I):
        return False
    return not (g.get("unless") and re.search(g["unless"], text, re.I))


def quiet_path(g, data):
    return os.path.join(QUIET_DIR, "%s-%s" % (g["id"], lib.session_id(data)))


def is_quiet(g, data):
    minutes = g.get("quiet_minutes")
    if not minutes:
        return False
    try:
        return time.time() - os.path.getmtime(quiet_path(g, data)) < minutes * 60
    except OSError:
        return False


def touch_quiet(g, data):
    try:
        lib.write_text(quiet_path(g, data), str(time.time()))
    except OSError:
        pass


def log_recurrence(g, data):
    if not g.get("lesson") or data.get("dry_run"):
        return
    try:
        lib.append_jsonl(os.path.join(lib.LOG_DIR, "lesson-feedback", lib.month(),
                                      lib.machine_name() + ".jsonl"),
                         {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "session": lib.session_id(data),
                          "lesson": g["lesson"], "verdict": "recurred",
                          "note": "guard %s (%s)" % (g["id"], g.get("action"))})
    except OSError:
        pass


def decide(event, data):
    """First deny wins, then first ask; reminders are concatenated. Returns kwargs for lib.emit."""
    hook_event = "PreToolUse" if event == "pre" else "PostToolUse"
    cmd = str((data.get("tool_input") or {}).get("command") or "")
    reminders, ask = [], None
    for g in guards(event):
        if g.get("quiet_if_command") and re.search(g["quiet_if_command"], cmd):
            touch_quiet(g, data)      # e.g. the work log was just written: stay quiet for a while
            continue
        found = matches(g, data)
        if not found:
            continue
        action = g.get("action", "remind")
        message = g.get("message", "") + (" " + found if isinstance(found, str) else "")
        msg = "guard[%s]: %s" % (g["id"], message)
        if action == "deny" and event == "pre":
            log_recurrence(g, data)
            return hook_event, None, {"permissionDecision": "deny", "permissionDecisionReason": msg}
        if action == "ask" and event == "pre":
            ask = ask or (g, msg)
            continue
        if not is_quiet(g, data):
            touch_quiet(g, data)
            reminders.append(message)
    if ask:
        log_recurrence(ask[0], data)
        return hook_event, None, {"permissionDecision": "ask", "permissionDecisionReason": ask[1]}
    if reminders:
        return hook_event, "\n".join(reminders), {}
    return hook_event, None, {}


def run(event):
    data = lib.read_hook_input()
    hook_event, text, extra = decide(event, data)
    lib.emit(hook_event, text, **extra)


def main(argv):
    mode = argv[0] if argv else ""
    if mode in ("pre", "post"):
        return lib.safe_main("guard", lambda: run(mode))
    if mode == "list":
        for ev in ("pre", "post"):
            for g in guards(ev):
                print("%-4s %-7s %-24s %s" % (ev, g.get("action"), g["id"], g.get("lesson", "")))
        return 0
    if mode == "test":
        data = {"tool_name": lib.arg(argv, "--tool", "Bash"), "session_id": "test", "cwd": os.getcwd(),
                "dry_run": True,
                "tool_input": {"command": lib.arg(argv, "--command", ""),
                               "file_path": lib.arg(argv, "--file", "")}}
        _, text, extra = decide(lib.arg(argv, "--event", "pre"), data)
        print(json.dumps({"context": text, **extra}, ensure_ascii=False, indent=2))
        return 0
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
