"""End-to-end tests. Each test class works in a fresh temporary COPY of this repository, installs
the system there and calls the hooks the way Claude Code does (subprocess, JSON on stdin,
CLAUDE_PROJECT_DIR set). Nothing in the real folder is touched, no network is used.

  python .claude/tests/test_system.py            # all
  python .claude/tests/test_system.py -k guard   # by name
"""
import ast
import http.client
import http.server
import json
import os
import re
import shutil
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
PY = sys.executable
SID = "abcdef12-1111-2222-3333-444455556666"
INSTALLED_HERE = os.path.exists(os.path.join(REPO, ".claude", "installed.json"))   # running inside a user's folder
USER_TOP = {".git", "memory", "log", "inbox", "notes", "private", "CLAUDE.md"}
USER_CLAUDE = {".state", "settings.local.json", "installed.json", "hooks.json", "hooks.local.json", "machines",
               "tools.json", "projects.json", "guards.json", "workers.json", "skills"}


def pristine_copy(src, dst):
    """Copy only what a fresh clone has: system files, never the user's data or settings."""
    def ignore(d, names):
        rel = os.path.relpath(d, src).replace("\\", "/")
        skip = {"__pycache__"}
        if rel == ".":
            skip |= USER_TOP
        elif rel == ".claude":
            skip |= USER_CLAUDE
        return [n for n in names if n in skip]
    shutil.copytree(src, dst, ignore=ignore)
    shutil.copy2(os.path.join(dst, ".claude", "templates", "CLAUDE.bootstrap.md"), os.path.join(dst, "CLAUDE.md"))
    shutil.copytree(os.path.join(dst, ".claude", "modules", "core", "skills", "setup"),
                    os.path.join(dst, ".claude", "skills", "setup"))


class Base(unittest.TestCase):
    modules = "project-cards,scorecard,decisions,inbox,weekly-review"

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="assistant-test-")
        cls.root = os.path.join(cls.tmp, "brain")
        pristine_copy(REPO, cls.root)
        subprocess.run(["git", "init", "-q", cls.root], capture_output=True)
        for k, v in (("user.email", "test@example.invalid"), ("user.name", "test")):
            subprocess.run(["git", "config", k, v], cwd=cls.root, capture_output=True)
        r = cls.run_script("setup.py", ["init", "--assistant", "Ada", "--user", "Sam", "--modules", cls.modules])
        assert r.returncode == 0, r.stdout + r.stderr

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @classmethod
    def env(cls):
        e = dict(os.environ, CLAUDE_PROJECT_DIR=cls.root, ASSISTANT_NO_JOBS="1", PYTHONIOENCODING="utf-8",
                 PYTHONUTF8="1")
        for k in ("ASSISTANT_ROOT", "ASSISTANT_INVOKED_BY", "ASSISTANT_PROBE", "CLAUDE_CODE_SESSION_ID"):
            e.pop(k, None)
        return e

    @classmethod
    def run_script(cls, script, args=(), payload=None, env=None, timeout=120):
        return subprocess.run([PY, os.path.join(cls.root, ".claude", "scripts", script)] + list(args),
                              cwd=cls.root, env=env or cls.env(), capture_output=True, timeout=timeout,
                              input=(json.dumps(payload) if payload is not None else "").encode("utf-8"))

    def hook(self, script, args=(), payload=None):
        """-> (hookSpecificOutput dict, CompletedProcess)"""
        r = self.run_script(script, args, payload if payload is not None else {"session_id": SID})
        self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace"))
        out = r.stdout.decode("utf-8").strip()
        return (json.loads(out)["hookSpecificOutput"] if out else {}), r

    def path(self, *p):
        return os.path.join(self.root, *p)

    def read(self, *p):
        with open(self.path(*p), encoding="utf-8") as f:
            return f.read()

    def write(self, rel, text):
        os.makedirs(os.path.dirname(self.path(rel)), exist_ok=True)
        with open(self.path(rel), "w", encoding="utf-8", newline="\n") as f:
            f.write(text)

    def jsonl(self, *p):
        if not os.path.exists(self.path(*p)):
            return []
        return [json.loads(l) for l in self.read(*p).splitlines() if l.strip()]

    def month(self):
        return time.strftime("%Y-%m")

    def machine(self):
        return os.path.splitext(os.listdir(self.path(".claude", "machines"))[0])[0]


class TestSetup(Base):
    def test_skeleton_and_claude_md(self):
        for f in ("Core.md", "Last-Session.md", "Threads.md", "Rules.md", "Journal.md", "Decisions.md"):
            self.assertTrue(os.path.exists(self.path("memory", f)), f)
        md = self.read("CLAUDE.md")
        self.assertIn("Ada", md)
        self.assertIn("Sam", md)
        self.assertNotIn("{{", md)
        self.assertNotIn("assistant-os:bootstrap", md)
        self.assertIn("Project cards", md)

    def test_settings_are_project_scoped(self):
        s = json.loads(self.read(".claude", "settings.local.json"))
        cmds = [h["command"] for v in s["hooks"].values() for g in v for h in g["hooks"]]
        self.assertEqual(len(cmds), 13)
        self.assertTrue(all("$CLAUDE_PROJECT_DIR" in c for c in cmds))
        self.assertEqual(s["env"]["PYTHONUTF8"], "1")

    def test_skills_follow_modules(self):
        skills = set(os.listdir(self.path(".claude", "skills")))
        self.assertTrue({"setup", "update", "session-close", "doctor", "inbox-process", "weekly-review"} <= skills)
        self.assertNotIn("orchestrate", skills)
        r = self.run_script("setup.py", ["enable", "workers"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("orchestrate", os.listdir(self.path(".claude", "skills")))
        hooks = json.loads(self.read(".claude", "hooks.json"))["hooks"]
        self.assertTrue(any(h["script"] == "worker_task.py" for h in hooks))
        self.run_script("setup.py", ["disable", "workers"])
        self.assertNotIn("orchestrate", os.listdir(self.path(".claude", "skills")))
        self.assertFalse(any(h["script"] == "worker_task.py"
                             for h in json.loads(self.read(".claude", "hooks.json"))["hooks"]))

    def test_init_never_overwrites_memory(self):
        self.write("memory/Core.md", "MINE\n")
        self.run_script("setup.py", ["init", "--assistant", "Ada", "--user", "Sam"])
        self.assertEqual(self.read("memory", "Core.md"), "MINE\n")

    def test_user_edits_to_claude_md_survive_apply(self):
        self.write("CLAUDE.md", self.read("CLAUDE.md") + "\n## My own section\nkeep me\n")
        self.run_script("setup.py", ["apply"])
        self.assertIn("keep me", self.read("CLAUDE.md"))

    def test_detach_leaves_nothing_a_plain_push_could_reach(self):
        template = os.path.join(self.tmp, "template.git")
        clone = os.path.join(self.tmp, "detached")
        env = dict(self.env(), CLAUDE_PROJECT_DIR=clone, GIT_TERMINAL_PROMPT="0")

        def git(*args):
            return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"] + list(args),
                                  cwd=clone if os.path.isdir(clone) else self.tmp, env=env, capture_output=True)
        git("init", "-q", "--bare", "-b", "main", template)
        pristine_copy(REPO, clone)
        for args in (("init", "-q", "-b", "main"), ("add", "-A"), ("commit", "-qm", "template"),
                     ("remote", "add", "origin", template), ("push", "-qu", "origin", "main")):
            self.assertEqual(git(*args).returncode, 0, args)
        before = git("--git-dir", template, "rev-parse", "main").stdout
        r = subprocess.run([PY, os.path.join(clone, ".claude", "scripts", "setup.py"), "init", "--detach"],
                           cwd=clone, env=env, capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(git("remote").stdout.split(), [b"upstream"])
        git("add", "-A")
        self.assertEqual(git("commit", "-qm", "private notes").returncode, 0)
        for args in (("push",), ("push", "upstream", "main"), ("push", "-u", "upstream", "HEAD:main")):
            self.assertNotEqual(git(*args).returncode, 0, args)
        self.assertEqual(git("--git-dir", template, "rev-parse", "main").stdout, before)
        self.assertEqual(git("fetch", "upstream").returncode, 0)      # reading from it still works

        # a folder detached by an older version: renamed, but still tracking and pushing
        self.assertEqual(git("remote", "set-url", "--push", "upstream", template).returncode, 0)
        self.assertEqual(git("branch", "--set-upstream-to=upstream/main").returncode, 0)
        cfg = os.path.join(clone, ".claude", "installed.json")
        with open(cfg, encoding="utf-8") as f:
            data = json.load(f)
        with open(cfg, "w", encoding="utf-8") as f:
            json.dump(dict(data, upstream=template), f)
        r = subprocess.run([PY, os.path.join(clone, ".claude", "scripts", "setup.py"), "apply"],
                           cwd=clone, env=env, capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotEqual(git("push", "upstream", "HEAD:main").returncode, 0)
        self.assertNotEqual(git("push").returncode, 0)
        self.assertEqual(git("--git-dir", template, "rev-parse", "main").stdout, before)

    def test_a_new_user_is_not_kept_waiting_by_the_test_suite(self):
        for f in (".claude/skills/setup/SKILL.md", ".claude/modules/core/skills/setup/SKILL.md", "README.md",
                  "README.tr.md"):
            with open(os.path.join(REPO, f), encoding="utf-8") as fh:
                blocks = re.findall(r"(?ms)^```\w*\n(.*?)^```", fh.read())
            self.assertFalse([b for b in blocks if "tests/test_system.py" in b], f)
            self.assertTrue([b for b in blocks if "scripts/doctor.py" in b], f)

    def test_memory_is_saved_without_asking_only_after_consent(self):
        def settings():
            return json.loads(self.read(".claude", "settings.local.json"))
        before = settings()
        self.assertNotIn("permissions", before)                  # never by itself
        self.write(".claude/settings.local.json", json.dumps(dict(before, permissions={"allow": ["Bash(ls *)"],
                                                                                       "deny": ["WebFetch"]})))
        for _ in range(2):                                       # twice: no double entries
            self.assertEqual(self.run_script("setup.py", ["allow-memory"]).returncode, 0)
        allow = settings()["permissions"]["allow"]
        self.assertEqual(allow[:2], ["Bash(ls *)", "Edit(/memory/**)"])
        self.assertRegex(allow[2], r"^Bash\(python3? \.claude/scripts/work_log\.py add \*\)$")
        self.assertEqual(len(allow), 3)
        self.run_script("setup.py", ["apply"])                   # an update keeps the choice
        self.assertEqual(settings()["permissions"]["allow"], allow)
        self.assertIn(" 0 FAIL", self.run_script("doctor.py").stdout.decode("utf-8"))
        self.assertEqual(self.run_script("setup.py", ["allow-memory", "off"]).returncode, 0)
        self.assertEqual(settings()["permissions"], {"allow": ["Bash(ls *)"], "deny": ["WebFetch"]})
        self.assertEqual(settings()["hooks"], before["hooks"])
        self.write(".claude/settings.local.json", json.dumps(before))

    def test_doctor_is_green(self):
        r = self.run_script("doctor.py")
        out = r.stdout.decode("utf-8")
        self.assertEqual(r.returncode, 0, out)
        self.assertIn(" 0 FAIL", out)


class TestSessionHooks(Base):
    def test_start_injects_bridge_threads_rules(self):
        out, _ = self.hook("hook.py", ["start"])
        ctx = out["additionalContext"]
        self.assertIn("[Memory - Last Session]", ctx)
        self.assertIn("[Machine]", ctx)
        self.assertIn("Identity: Ada", ctx)
        self.assertLess(len(ctx), 10000)
        t, _ = self.hook("session_context.py", ["threads"])
        self.assertIn("> **Summary (", t["additionalContext"])
        r, _ = self.hook("session_context.py", ["rules"])
        self.assertIn("[Memory - Rules]", r["additionalContext"])

    def test_big_bridge_is_trimmed_not_dumped(self):
        old = self.read("memory", "Last-Session.md")
        self.write("memory/Last-Session.md", old + "\n## [Z] old\n" + ("- filler line\n" * 2000))
        out, _ = self.hook("hook.py", ["start"])
        self.assertLess(len(out["additionalContext"]), 10000)
        self.assertIn("continues in memory/Last-Session.md", out["additionalContext"])
        self.write("memory/Last-Session.md", old)

    def test_interim_note_reminder_and_silence_after_record(self):
        p = {"session_id": "11111111-aaaa"}
        time.sleep(1.1)   # a record another test wrote in this second would count as ours
        self.hook("hook.py", ["start"], p)
        outs = [self.hook("hook.py", ["prompt"], p)[0] for _ in range(6)]
        self.assertTrue(all(not o for o in outs[:5]))
        self.assertIn("[Interim note]", outs[5]["additionalContext"])
        r = self.run_script("work_log.py", ["add", "--summary", "did a thing", "--ref", "memory/Core.md"])
        self.assertEqual(r.returncode, 0, r.stdout)
        outs = [self.hook("hook.py", ["prompt"], p)[0] for _ in range(6)]
        self.assertTrue(all(not o for o in outs), outs)

    def test_long_session_without_records_leaves_an_empty_auto_note(self):
        p = {"session_id": "22222222-bbbb", "transcript_path": ""}
        time.sleep(1.1)   # records of earlier tests carry no session id: keep them out of this second
        self.hook("hook.py", ["start"], p)
        for _ in range(9):
            self.hook("hook.py", ["prompt"], p)
        self.hook("hook.py", ["end"], p)
        rows = self.jsonl("log", "sessions", self.month(), self.machine() + ".jsonl")
        mine = [r for r in rows if r["session"].startswith("22222222")]
        self.assertEqual(mine[-1]["memory"], "auto-empty")
        self.assertEqual(mine[-1]["prompts"], 9)
        text = self.read("memory", "Last-Session.md")
        self.assertIn("[auto·22222222]", text)
        self.assertIn("No work record", text)
        out, _ = self.hook("hook.py", ["start"], {"session_id": "33333333-cccc"})
        self.assertIn("ended without being closed", out["additionalContext"])   # the bridge itself says so

    def test_session_that_left_nothing_is_flagged_once(self):
        p = {"session_id": "not-a-hex-id", "transcript_path": ""}   # no automatic note possible
        self.hook("hook.py", ["start"], p)
        for _ in range(9):
            self.hook("hook.py", ["prompt"], p)
        self.hook("hook.py", ["end"], p)
        rows = self.jsonl("log", "sessions", self.month(), self.machine() + ".jsonl")
        self.assertEqual([r for r in rows if r["session"] == "not-a-hex-id"][-1]["memory"], "none")
        out, _ = self.hook("hook.py", ["start"], {"session_id": "34343434"})
        self.assertIn("ended without a memory update", out["additionalContext"])
        out, _ = self.hook("hook.py", ["start"], {"session_id": "34343434"})
        self.assertNotIn("ended without a memory update", out["additionalContext"])   # shown once

    def test_auto_note_built_from_work_records(self):
        sid = "0a1b2c3d-dddd"
        p = {"session_id": sid, "transcript_path": ""}
        self.hook("hook.py", ["start"], p)
        env = dict(self.env(), CLAUDE_CODE_SESSION_ID=sid)   # same second as the start: must still count
        self.run_script("work_log.py", ["add", "--summary", "Wired the auto note", "--ref", "memory/Core.md",
                                        "--project", "demo"], env=env)
        self.hook("hook.py", ["prompt"], p)
        self.hook("hook.py", ["end"], p)
        text = self.read("memory", "Last-Session.md")
        self.assertIn("## [auto·0a1b2c3d]", text)
        self.assertIn("Wired the auto note", text)
        self.assertLess(text.index("[auto·0a1b2c3d]"), text.index("## [A]"))
        rows = self.jsonl("log", "sessions", self.month(), self.machine() + ".jsonl")
        self.assertEqual([r for r in rows if r["session"].startswith("0a1b2c3d")][-1]["memory"], "auto")
        r = self.run_script("auto_note.py", ["clear", "--session", sid])
        self.assertNotIn("[auto·0a1b2c3d]", self.read("memory", "Last-Session.md"))

    def end_with_transcript(self, sid, tool, tool_input, started=True, memory=None):
        """One session with a work record and one tool call; -> what its log line says about memory."""
        self.write("t-%s.jsonl" % sid[:8], json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "name": tool, "input": tool_input}]}}) + "\n")
        p = {"session_id": sid, "transcript_path": self.path("t-%s.jsonl" % sid[:8])}
        if started:
            self.hook("hook.py", ["start"], p)
            if memory:                                # written while the session runs
                self.write("memory/Last-Session.md", memory)
            self.run_script("work_log.py", ["add", "--summary", "A piece of work", "--ref", "memory/Core.md"],
                            env=dict(self.env(), CLAUDE_CODE_SESSION_ID=sid))
        self.hook("hook.py", ["prompt"], p)
        self.hook("hook.py", ["end"], p)
        rows = self.jsonl("log", "sessions", self.month(), self.machine() + ".jsonl")
        return [r for r in rows if r["session"] == sid][-1]["memory"]

    def test_session_closed_from_the_shell_gets_no_automatic_note(self):
        head = "## [M] 2026-01-02 \u00b7 laptop: closed by a script"
        old = self.read("memory", "Last-Session.md")
        new = old.replace("## [A]", head + "\n\n- done\n\n## [A]", 1)
        try:
            closed = "python - <<'EOF'\nsec = %r\nEOF" % head
            self.assertEqual(self.end_with_transcript("ab000001-1", "Bash", {"command": closed}, memory=new),
                             "written")
            self.assertNotIn("[auto\u00b7ab000001]", self.read("memory", "Last-Session.md"))
            self.assertEqual(self.end_with_transcript("ab000002-1", "Bash", {"command": "cat memory/Last-Session.md"}),
                             "auto")                      # reading it is not closing the session
        finally:
            self.write("memory/Last-Session.md", old)

    def test_setup_session_counts_as_one_that_wrote_its_memory(self):
        edit = {"file_path": self.path("memory", "Last-Session.md")}
        self.assertEqual(self.end_with_transcript("ab000003-1", "Edit", edit, started=False), "written")
        self.assertEqual(self.end_with_transcript("ab000004-1", "Read", edit, started=False), "none")

    def test_after_compaction_the_session_gets_its_own_records_back(self):
        def add(sid, text, *ref):
            r = self.run_script("work_log.py", ["add", "--summary", text] + list(ref),
                                env=dict(self.env(), CLAUDE_CODE_SESSION_ID=sid))
            self.assertEqual(r.returncode, 0, r.stdout)
        sid = "c0c0c0c0-1111-2222-3333-444455556666"
        self.write("private/diary.md", "mine\n")
        add(sid, "Parser rewritten", "--ref", "memory/Threads.md", "--ref", "private/diary.md")
        add("d1d1d1d1-1111-2222-3333-444455556666", "Work of another session")

        def context(**payload):
            return self.hook("session_context.py", ["compact"], payload)[0].get("additionalContext", "")
        ctx = context(session_id=sid, source="compact")
        self.assertIn("Parser rewritten (ref: memory/Threads.md)", ctx)
        self.assertNotIn("diary", ctx)
        self.assertNotIn("another session", ctx)
        time.sleep(1.1)      # records are stamped to the second
        for i in range(6):
            add(sid, "Later step %d" % i)
        ctx = context(session_id=sid, source="compact")
        self.assertEqual(ctx.count("\n- "), 5)
        self.assertNotIn("Parser", ctx)
        self.assertEqual(context(session_id=sid, source="startup"), "")
        self.assertEqual(context(session_id="eeeeeeee-1", source="compact"), "")
        groups = json.loads(self.read(".claude", "settings.local.json"))["hooks"]["SessionStart"]
        self.assertEqual([g["matcher"] for g in groups if any("compact" in h["command"] for h in g["hooks"])],
                         ["compact"])

    def test_hook_never_crashes_on_garbage_input(self):
        r = subprocess.run([PY, self.path(".claude", "scripts", "hook.py"), "start"], cwd=self.root,
                           env=self.env(), input=b"\xef\xbb\xbf{not json", capture_output=True)
        self.assertEqual(r.returncode, 0)
        r = subprocess.run([PY, self.path(".claude", "scripts", "guard.py"), "pre"], cwd=self.root,
                           env=self.env(), input=b'{"tool_input": {"command": "C:\\Users\\x"}}', capture_output=True)
        self.assertEqual(r.returncode, 0)


class TestMemoryAudit(Base):
    def test_distinguishes_orphan_from_missing_description(self):
        for slug in ("valid-note", "no-description", "unlisted-note"):
            description = "" if slug == "no-description" else f"description: {slug}\n"
            self.write(f"memory/lessons/{slug}.md",
                       f"---\nname: {slug}\n{description}metadata:\n  type: reference\n---\n{slug}\n")
        self.write("memory/lessons/INDEX.md",
                   self.read("memory", "lessons", "INDEX.md") +
                   "\n[Valid](valid-note.md)\n[Incomplete](no-description.md)\n")

        result = self.run_script("memory_audit.py", ["--threshold", "1.1"])
        self.assertEqual(result.returncode, 0, result.stderr)
        report = result.stdout.decode("utf-8")
        findings = [line for line in report.splitlines() if line.startswith("- ") and line != "- none"]
        self.assertEqual(findings, ["- unlisted-note", "- no-description: missing field description"])


class TestRecallAndLessons(Base):
    def test_recall_injects_once_per_session_and_logs(self):
        p = {"session_id": "44444444-eeee",
             "prompt": "write the config file with python inside a bash heredoc and escape the backslash"}
        out, _ = self.hook("recall.py", [], p)
        self.assertIn("heredoc-escape-corruption", out["additionalContext"])
        out2, _ = self.hook("recall.py", [], p)
        self.assertEqual(out2, {})
        rows = self.jsonl("log", "recall", self.month(), self.machine() + ".jsonl")
        self.assertIn("heredoc-escape-corruption", rows[-1]["lessons"])

    def test_synthetic_top_three_recall(self):
        with open(os.path.join(HERE, "fixtures", "recall_cases.json"), encoding="utf-8") as f:
            cases = json.load(f)

        # These invented lessons belong only to the harness's temporary installed copy.
        invented_lessons = {
            "charger-cable-variable": (
                "---\nname: charger-cable-variable\n"
                "description: Compare charger output with the USB-C cable and wattmeter recorded because cable resistance changes readings\n---\n"
                "A charger comparison is meaningful only when the USB-C cable and wattmeter are recorded together; a high-resistance cable can make a good charger look weak.\n"),
            "serial-log-before-settings": (
                "---\nname: serial-log-before-settings\n"
                "description: Capture timestamped serial logs before changing firmware settings to separate reboot failures from command responses\n---\n"
                "Capture the serial console with timestamps before changing firmware settings; this separates reboot errors from command responses and makes the sequence reproducible.\n"),
            "backup-before-schema-migration": (
                "---\nname: backup-before-schema-migration\n"
                "description: Export and verify a separate database backup before schema migration because an in-place migration is not a backup\n---\n"
                "Export the current database to a separate file and verify its checksum before running a schema migration; an in-place migration is not a backup.\n"),
        }
        for lesson_name, lesson_text in invented_lessons.items():
            self.write("memory/lessons/" + lesson_name + ".md", lesson_text)

        def hits_for(items, start):
            hits = 0
            for offset, case in enumerate(items):
                out, _ = self.hook("recall.py", [], {
                    "session_id": "recall-benchmark-%02d" % (start + offset), "prompt": case["query"]})
                hits += case["expected"] in out.get("additionalContext", "")
            return hits

        hits = hits_for(cases, 0)
        print("synthetic top-three recall: %d/%d" % (hits, len(cases)))
        # The clean baseline is 19/20 through the hook; require that full 95% result.
        self.assertGreaterEqual(hits, 19, "synthetic expected lessons should appear in at least 19/20 prompts")

        expected_lesson = "heredoc-escape-corruption"
        lesson_path = self.path("memory", "lessons", expected_lesson + ".md")
        with open(lesson_path, encoding="utf-8") as f:
            lesson = f.read()
        missing_cases = [case for case in cases if case["expected"] == expected_lesson]
        cache = self.path(".claude", ".state", "recall-index.json")
        try:
            os.remove(lesson_path)
            if os.path.exists(cache):
                os.remove(cache)
            mutation_hits = hits_for(missing_cases, 100)
        finally:
            self.write("memory/lessons/" + expected_lesson + ".md", lesson)
            if os.path.exists(cache):
                os.remove(cache)
        print("missing-lesson mutation recall: %d/%d" % (mutation_hits, len(missing_cases)))
        self.assertEqual(mutation_hits, 0, "removing the expected lesson must remove its benchmark hits")
        self.assertGreater(hits, mutation_hits, "the benchmark must detect a missing expected lesson")

    def test_small_talk_injects_nothing(self):
        out, _ = self.hook("recall.py", [], {"session_id": "55555555", "prompt": "ok thanks, go on please"})
        self.assertEqual(out, {})

    CJK_LESSONS = {
        "zh-backup": ("部署服务器之前先备份数据库", "重启或部署服务器之前，必须先备份数据库。上次没有备份，丢了一天的订单数据。"),
        "zh-nginx": ("修改 nginx 配置后要重启 nginx 服务", "改完配置文件先运行 nginx -t 检查语法，再重启服务，否则网站会中断。"),
        "zh-ask": ("不清楚需求的时候先问用户", "如果我们不知道用户想要什么，可以先问一个问题，不要自己猜。"),
        "ja-backup": ("デプロイ前にデータベースのバックアップを取る",
                      "サーバーにデプロイする前に、必ずデータベースのバックアップを取ってください。"),
        "ja-font": ("PDFの日本語フォントを埋め込む", "請求書のPDFを作るときは、日本語フォントを埋め込まないと文字化けします。"),
        "ja-screen": ("画面の設定を保存する", "画面の設定を変えたら、必ず保存してから閉じます。"),
        "zh-rust": ("Rust 所有权 规则", "Rust 的所有权规则：每个值只有一个所有者。"),
        "ko-backup": ("서버 배포 전에 데이터베이스 백업", "서버를 배포하기 전에 데이터베이스를 백업하세요."),
        "en-zebra": ("zebra migration checklist", "Run the zebra migration checklist twice."),
        "ru-backup": ("резервная копия базы данных перед деплоем",
                      "Перед деплоем сервера всегда нужна резервная копия базы данных."),
    }

    def recalled(self, prompt):
        """The lessons of CJK_LESSONS that the hook adds for this message, in a session of its own."""
        for name, (desc, body) in self.CJK_LESSONS.items():
            if not os.path.exists(self.path("memory", "lessons", name + ".md")):
                self.write("memory/lessons/%s.md" % name, "---\nname: %s\ndescription: %s\n---\n%s\n" % (name, desc, body))
        out, _ = self.hook("recall.py", [], {"session_id": uuid.uuid4().hex, "prompt": prompt})
        return [n for n in self.CJK_LESSONS if "### lesson: %s " % n in out.get("additionalContext", "")]

    def test_chinese_and_japanese_questions_find_their_lesson(self):
        for prompt, expected in (
                ("重启服务器之前要备份数据库吗", "zh-backup"),
                ("备份 数据库", "zh-backup"),
                ("数据库怎么备份", "zh-backup"),            # 7 characters, a whole question
                ("上次丢了订单数据是什么原因", "zh-backup"),
                ("重启 nginx 服务", "zh-nginx"),             # two scripts in one line
                ("重启nginx服务要注意什么", "zh-nginx"),
                ("データベースのバックアップは必要ですか", "ja-backup"),
                ("請求書のPDFが文字化けしています", "ja-font"),
                ("画面の設定を変更したい", "ja-screen"),
                ("什么是所有权", "zh-rust"),                  # 所有权 contains the common word 所有
                ("데이터베이스 백업 서버 배포", "ko-backup"),
                ("do we need the zebra migration checklist before the quokka release", "en-zebra"),
                ("нужна ли резервная копия базы данных перед деплоем", "ru-backup")):
            with self.subTest(prompt=prompt):
                self.assertIn(expected, self.recalled(prompt))

    def test_unrelated_chinese_and_japanese_messages_find_nothing(self):
        for prompt in (
                "你好，今天天气怎么样",
                "好的，谢谢，请继续",
                "没有问题，我们可以继续",        # words that are in almost every text
                "服务器太慢了",                  # one shared word, two pairs
                "これはどういう意味ですか",
                "もう一度やり直してください",      # shares only grammar with a lesson
                "カメラの設定を教えて",            # one shared word between two particles
                "メニューのフォントを大きくして"):   # one shared word, four pairs
            with self.subTest(prompt=prompt):
                self.assertEqual(self.recalled(prompt), [])

    def test_index_with_other_tokens_is_built_again(self):
        question = "数据库怎么备份"
        self.assertEqual(self.recalled(question), ["zh-backup"])
        cache = self.path(".claude", ".state", "recall-index.json")
        with open(cache, encoding="utf-8") as f:
            index = json.load(f)
        # what the version before this one left behind: no version, and no pairs of characters
        del index["version"]
        for doc in index["docs"]:
            doc["tf"], doc["ps"] = {"old": 1}, []
        with open(cache, "w", encoding="utf-8") as f:
            json.dump(index, f)
        self.assertEqual(self.recalled(question), ["zh-backup"])

    def test_private_note_and_private_folder_are_never_recalled(self):
        self.write("notes/zebra-plan.md", "---\ntitle: Zebra plan\nvisibility: private\n---\nquokka wombat zebra migration plan\n")
        self.write("private/quokka.md", "---\ntitle: Quokka\n---\nquokka wombat zebra migration plan\n")
        self.write("notes/open-zebra.md", "---\ntitle: Open zebra\n---\nquokka wombat zebra migration plan, public part\n")
        out, _ = self.hook("recall.py", [], {"session_id": "66666666", "prompt": "what was the quokka wombat zebra migration plan"})
        ctx = out.get("additionalContext", "")
        self.assertIn("open-zebra", ctx)
        self.assertNotIn("zebra-plan", ctx)
        self.assertNotIn("private/", ctx)

    def test_lesson_with_secret_is_not_injected_with_body(self):
        self.write("memory/lessons/vendor-portal-login.md",
                   "---\nname: vendor-portal-login\ndescription: how to log in to the vendor portal dashboard\n---\n"
                   "Vendor portal dashboard login. " "password" ": hunter2hunter2hunter2\n")
        out, _ = self.hook("recall.py", [], {"session_id": "77777777", "prompt": "log in to the vendor portal dashboard"})
        ctx = out.get("additionalContext", "")
        self.assertIn("vendor-portal-login", ctx)
        self.assertNotIn("hunter2", ctx)

    def test_verdicts_and_report(self):
        r = self.run_script("lesson_tracker.py", ["add", "--lesson", "heredoc-escape-corruption", "--verdict",
                                                  "recurred", "--note", "did it again", "--session", "s1"])
        self.assertEqual(r.returncode, 0, r.stdout)
        out = self.run_script("lesson_tracker.py", ["report"]).stdout.decode("utf-8")
        self.assertIn("heredoc-escape-corruption (x", out)
        self.assertIn("named in a guard/skill", out)
        r = self.run_script("lesson_tracker.py", ["add", "--lesson", "no-such", "--verdict", "helped"])
        self.assertEqual(r.returncode, 1)

    def test_auto_verdict_needs_evidence(self):
        sid = "88888888-ffff"
        self.hook("recall.py", [], {"session_id": sid, "prompt": "scan staged changes for keys tokens passwords before commit secret"})
        tr = self.path("transcript.jsonl")
        with open(tr, "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "assistant", "message": {"content": [
                {"type": "text", "text": "Applying secret-scan-before-commit: scanning staged files."}]}}) + "\n")
        self.run_script("lesson_tracker.py", ["auto", "--transcript", tr, "--session", sid])
        fb = self.jsonl("log", "lesson-feedback", self.month(), self.machine() + ".jsonl")
        auto = [r for r in fb if r.get("auto")]
        self.assertEqual([r["lesson"] for r in auto], ["secret-scan-before-commit"])
        self.assertTrue(all(r["verdict"] == "helped" for r in auto))   # never an automatic "irrelevant"


class TestGuards(Base):
    def decide(self, command, tool="Bash", event="pre", sid="99999999"):
        out, _ = self.hook("guard.py", [event], {"session_id": sid, "tool_name": tool, "cwd": self.root,
                                                 "tool_input": {"command": command}})
        return out

    def test_harmless_command_passes(self):
        self.assertEqual(self.decide("ls -la && git status"), {})
        self.assertEqual(self.decide("git push origin main"), {})
        self.assertEqual(self.decide("git push --force-with-lease origin main"), {})
        self.assertEqual(self.decide("rm -rf node_modules"), {})

    def test_destructive_commands_ask(self):
        for cmd in ("git push --force origin main", "git push -f", "git reset --hard HEAD~1",
                    "git checkout -- notes/a.md", "rm -rf notes", "Remove-Item notes -Recurse -Force"):
            self.assertEqual(self.decide(cmd).get("permissionDecision"), "ask", cmd)

    def test_force_push_and_discard_forms(self):
        for cmd in ("git push origin +main", 'git push origin "+main:main"', "git push -uf origin main",
                    "git push -fu origin main", "git push --force-with-lease --force",
                    "git push \\\n  --force origin main", 'git -C "my dir" push -f', 'git -c user.name="A B" push -f',
                    "git checkout .", "git checkout ./", "git checkout -f", "git checkout -f main",
                    "git checkout HEAD -- notes/a.md", "cd notes && git checkout . && ls", "bash -c 'git checkout .'",
                    "git switch --discard-changes main", "git switch -f main", "git clean --force", "git clean -d -f",
                    "git clean -fdx", "git reset HEAD~1 --hard", "git --no-pager reset --hard", "git restore notes/a.md",
                    "git stash drop", "git stash clear", "git branch -D x", "git branch -rD origin/x",
                    "git branch --delete --force x", 'git -C "$PWD"/repo reset --hard', "git checkout .; git status",
                    "git checkout -fq main", "git checkout -qf main", "git checkout --force main",
                    "git switch --force main",
                    # A quoted git, a command substitution as an option value, and lines continued with CRLF.
                    '& "C:\\Program Files\\Git\\cmd\\git.exe" push -f origin main',
                    '"C:/Program Files/Git/bin/git.exe" reset --hard', "'git' push --force",
                    "git -C $(git rev-parse --show-toplevel) reset --hard", "git \\\n push --force",
                    "git push \\\r\n  --force origin main", "git push `\r\n  --force origin main",
                    '& "C:\\Program Files\\Git\\cmd\\git.exe" checkout .',
                    '"C:/Program Files/Git/bin/git.exe" stash drop', "'git' branch -D x",
                    "git -C $(git rev-parse --show-toplevel) checkout .",
                    "git -C `git rev-parse --show-toplevel` checkout .", "git \\\r\n checkout -f",
                    "git checkout \\\r\n  -f main", "git checkout `\r\n  .",
                    'git -C $(dirname "$(pwd)") checkout .', "git stash \\\n drop",
                    "git branch \\\n --delete \\\n --force x",
                    # Many continued lines: the hook has a time limit, so a slow pattern is a lost question.
                    "git --no-pager log" + " \\\n  --grep=a" * 40 + "\ngit reset --hard"):
            self.assertEqual(self.decide(cmd).get("permissionDecision"), "ask", cmd)
        for cmd in ("git checkout main", "git checkout -b x", "git checkout -bf", 'git -C "$PWD"/repo status', "git checkout main\ngit add .", "git checkout -b fix-f",
                    "git push -u origin main", "git push origin feature-f", "git push origin a+b",
                    "git checkout main\r\ngit add .", "git -C $(git rev-parse --show-toplevel) status",
                    '"C:/Program Files/Git/bin/git.exe" status', "git stash", "git stash pop", "git branch -d x", "git branch --delete x",
                    "git branch feature-D", "git branch --sort -committerDate", "git switch -c x", "git clean -n", "git reset --soft HEAD~1",
                    "git restore --staged notes/a.md", "git add src/checkout .", "git add -f src/checkout",
                    "git commit -m 'Fix checkout -f'",
                    "git --no-pager log" + " \\\n  --grep=a" * 40):
            self.assertEqual(self.decide(cmd), {}, cmd)

    def test_recursive_delete_reads_flags_and_targets(self):
        for cmd in ("rm -r notes", "rm -r -f notes", "rm --recursive --force notes", "rm -f -vR notes", "rm notes -r",
                    "find notes -delete", "find . -name '*.md' -delete", "find . ! -name dist -delete",
                    "find notes -exec rm -rf {} +", "rm -rf notes && npm run build", "npm run build; rm -rf notes",
                    "rm -rf dist notes", "rm -rf dist \\\n  notes", "rm -rf dist 2>&1 notes", "ls dist | xargs rm -rf",
                    "bash -c 'rm -rf notes'", "git rm -rf notes", "Remove-Item -Recurse:$true dist, notes",
                    "rmdir /s /q notes", "rmdir /q /s notes", "echo 'a # b'; rm -rf notes", "rm -rf dist\nrm -rf notes",
                    "if (Test-Path .git) { Remove-Item .git -Recurse -Force }", "find . -name .git -exec rm -r {} +",
                    'Remove-Item "notes #1" -Recurse', 'Remove-Item "Q&A" -Recurse', "ls -->\nrm -rf notes",
                    'powershell -Command "Remove-Item notes -Recurse"', "# the old `notes`\nrm -rf notes",
                    "# in C:\\work\\\nrm -rf notes", "bash <<< 'rm -rf notes'", "Remove-Item dist,\nnotes -Recurse",
                    'Remove-Item "C:\\notes\\" -Recurse; Write-Host "done"'):
            self.assertEqual(self.decide(cmd).get("permissionDecision"), "ask", cmd)
        for cmd in ("rm -rf dist build", "rm -rf ./dist 2>/dev/null || true", "rm -r dist # old notes", "(rm -rf dist)", "rm -rf dist; ls notes", "bash -c 'rm -rf dist && ls notes'", "git -C x rm -r notes",
                    "if (Test-Path dist) { Remove-Item dist -Recurse }", "find dist -name '*.map' -delete", "rm -rf dist \\\n  build && ls notes",
                    'rm -rf "/tmp/my notes"', "find . -name __pycache__ -exec rm -rf {} +", "find dist -delete",
                    "find notes -name '*.md'", "rm notes/a.md", "rm -f notes/a.md", "tool run --rm -r notes",
                    "git rm -r --cached notes", "rmdir /s /q dist", "Remove-Item -Force notes/a.md",
                    "Remove-Item -Recurse -Force dist -ErrorAction SilentlyContinue"):
            self.assertEqual(self.decide(cmd), {}, cmd)

    def test_heredoc_python_write_is_denied_and_counted(self):
        cmd = "python - <<'EOF'\nopen('x.cs','w').write('a\\nb')\nEOF"
        out = self.decide(cmd)
        self.assertEqual(out.get("permissionDecision"), "deny")
        self.assertIn("heredoc", out["permissionDecisionReason"])
        fb = self.jsonl("log", "lesson-feedback", self.month(), self.machine() + ".jsonl")
        self.assertTrue(any(r["lesson"] == "heredoc-escape-corruption" and r["verdict"] == "recurred" for r in fb))
        # reading with a heredoc is fine
        self.assertEqual(self.decide("python - <<'EOF'\nprint(open('x').read().replace('\\n',' '))\nEOF"), {})

    def test_heredoc_guard_looks_only_at_what_python_runs(self):
        write = "open('x', 'w').write(s)\n"
        allowed = {
            "raw string": "python - <<'EOF'\ns = r'a\\nb'\n" + write + "EOF",
            "raw f-string": "python - <<'EOF'\ns = rf'a\\d{1}'\n" + write + "EOF",
            "escape in a later command": "python - <<'EOF'\ns = 1\n" + write + "EOF\nprintf 'a\\n'",
            "file written by cat": "cat > p.py <<'EOF'\ns = 'a\\n'\n" + write + "EOF\npython p.py",
            "python only in a path": "cat > lib/python3/p.py <<'EOF'\ns = 'a\\n'\n" + write + "EOF",
            "text for another program": "python x.py --note \"$(cat <<'EOF'\ns = 'a\\n'\n" + write + "EOF\n)\"",
            "escape in a comment": "python - <<'EOF'\ns = 1  # not \\n here\n" + write + "EOF",
        }
        denied = {
            "plain string": "python - <<'EOF'\ns = 'a\\n'\n" + write + "EOF",
            "f-string": "python3 - <<'EOF'\ns = f'a\\n{1}'\n" + write + "EOF",
            "r'..' inside a plain string": "python - <<'EOF'\ns = \"\"\"x r'a\\n' y\"\"\"\n" + write + "EOF",
            "unquoted tag": "python - <<EOF\ns = r'a\\nb'\n" + write + "EOF",
            "code that cannot be parsed": "python - <<'EOF'\ns = 'a\\n\n" + write + "EOF",
            "piped into python": "cat <<'EOF' | python -\ns = 'a\\n'\n" + write + "EOF",
            "second heredoc": "cat > a <<'A'\nx\nA\npython - <<'B'\ns = 'a\\n'\n" + write + "B",
            "quoted path": "\"/opt/my tools/python3.12\" - \"a|b\" <<'EOF'\ns = 'a\\n'\n" + write + "EOF",
            "continued line": "python - \\\n  <<'EOF'\ns = 'a\\n'\n" + write + "EOF",
        }
        for name, cmd in allowed.items():
            self.assertEqual(self.decide(cmd), {}, name)
        for name, cmd in denied.items():
            self.assertEqual(self.decide(cmd).get("permissionDecision"), "deny", name)

    def test_commit_with_staged_secret_is_denied(self):
        self.write("notes/cfg.md", "api_key = 'sk-" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4" + "'\n")
        subprocess.run(["git", "add", "notes/cfg.md"], cwd=self.root, capture_output=True)
        out = self.decide("git commit -m 'add config'")
        self.assertEqual(out.get("permissionDecision"), "deny")
        self.assertNotIn("a1B2c3D4", json.dumps(out))            # the value is never echoed
        subprocess.run(["git", "reset", "-q", "notes/cfg.md"], cwd=self.root, capture_output=True)
        os.remove(self.path("notes", "cfg.md"))
        self.assertEqual(self.decide("git commit -m 'clean'"), {})

    def test_commit_that_stages_by_itself_is_scanned(self):
        def git(*args):
            r = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"] + list(args),
                               cwd=repo, capture_output=True)
            self.assertEqual(r.returncode, 0, r.stderr)

        def decision(command, sub=""):
            out, _ = self.hook("guard.py", ["pre"], {"session_id": "c0c0c0c0", "tool_name": "Bash",
                                                     "cwd": os.path.join(repo, sub), "tool_input": {"command": command}})
            self.assertNotIn("a1B2c3D4", json.dumps(out))        # the value is never echoed
            return out.get("permissionDecision")

        def put(name, body):
            with open(os.path.join(repo, name), "wb") as f:
                f.write(body)

        fake = ("key = 'sk-" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4" + "'\n").encode()
        repo = tempfile.mkdtemp(prefix="guard-repo-")
        self.addCleanup(shutil.rmtree, repo, True)
        git("init", "-q")
        os.mkdir(os.path.join(repo, "sub"))

        put("leak.py", fake)                                      # untracked, and no commit yet
        for cmd in ("git add leak.py && git commit -m x", "git add -A; git commit -m x", "git add .\ngit commit -m x",
                    "# Don't add junk\ngit add -A\ngit commit -m 'x'",
                    "git commit -m one && git add -A && git commit -m two",
                    "cat > a.md <<EOF\nDon't\nEOF\ngit add -A && git commit -m x"):
            self.assertEqual(decision(cmd), "deny", cmd)
        self.assertEqual(decision("git add -A && git commit -m x", "sub"), "deny")
        for cmd in ("git commit -m x", "git commit -am x", "git commit -m x && git add leak.py",
                    "git commit -m 'git add leak.py; then -a'"):
            self.assertIsNone(decision(cmd), cmd)                 # leak.py is not part of these

        put("leak.py", b"key = None\n")
        git("add", "leak.py")
        git("commit", "-q", "-m", "clean")
        put("leak.py", fake)                                      # tracked and changed
        for cmd in ("git commit -am x", "git commit -qam x", "git commit -a -m x", "git commit --all -m x",
                    "git commit \\\n  -am x", "git add leak.py && git commit -m x"):
            self.assertEqual(decision(cmd), "deny", cmd)
        for cmd in ("git commit -m x", "git commit -m 'use -a'", "git commit -ma", "git commit --amend -m x", "git commit --dry-run -a",
                    "cat > a.md <<EOF\ngit commit -am x\nEOF"):
            self.assertIsNone(decision(cmd), cmd)

        other = os.path.join(repo, "other repo")                  # the folder that is committed counts
        subprocess.run(["git", "clone", "-q", repo, other], capture_output=True)
        for cmd in ('cd "other repo" && git commit -am x', 'git -C "other repo" commit -am x'):
            self.assertIsNone(decision(cmd), cmd)
        self.assertEqual(decision("cd .. && git commit -am x", "sub"), "deny")
        git("add", "leak.py")
        for cmd in ("(cd .. && git commit)", "cd .. && bash -c 'git commit -m x'"):
            self.assertEqual(decision(cmd, "other repo"), "deny", cmd)
        git("reset", "-q")
        git("config", "diff.relative", "true")
        self.assertEqual(decision("git commit -am x", "sub"), "deny")
        self.assertEqual(decision("git -C .. commit -am x", "other repo"), "deny")
        shutil.rmtree(other, True)

        put("leak.py", b"key = None\n")
        put("image.bin", b"\0" + fake)
        put("big.txt", b"x" * (1024 * 1024) + fake)
        put(".gitignore", b"local.env\n")
        put("local.env", fake)
        self.assertIsNone(decision("git add -A && git commit -m x"))    # binary, too large, ignored

    def test_commit_with_another_git_email_warns(self):
        def warning(command):
            out, _ = self.hook("guard.py", ["pre"], {"session_id": "d1d1d1d1", "tool_name": "Bash", "cwd": repo,
                                                     "tool_input": {"command": command}})
            self.assertNotIn("permissionDecision", out, command)            # it warns, it never blocks
            return out.get("additionalContext", "")

        repo = tempfile.mkdtemp(prefix="guard-identity-")
        self.addCleanup(shutil.rmtree, repo, True)
        for folder, email in ((repo, "work@example.com"), (os.path.join(repo, "my blog"), "Me@example.com")):
            subprocess.run(["git", "init", "-q", folder], check=True)
            subprocess.run(["git", "config", "user.email", email], cwd=folder, check=True)
        before = self.read(".claude", "installed.json")
        self.addCleanup(self.write, ".claude/installed.json", before)

        self.assertEqual(warning("git commit -m x"), "")                    # no git_email: no check
        self.write(".claude/installed.json", json.dumps(dict(json.loads(before), git_email="me@example.com")))
        for cmd in ("git commit -m x", "git add -A && git commit -am 'x'", "git -c user.email=a@example.com commit -m x"):
            self.assertIn("git_email is me@example.com", warning(cmd), cmd)
        self.assertIn("user.email is work@example.com", warning("git commit -m x"))
        for cmd in ('cd "my blog" && git commit -m x', 'git -C "my blog" commit -m x', "git status", "git commit --dry-run",
                    "git log --grep commit", 'git -c "user.email=me@example.com" commit -m x', "echo 'git commit'",
                    "git config user.email me@example.com && git commit -m x"):
            self.assertEqual(warning(cmd), "", cmd)

    def test_commit_reminder_is_quiet_after_work_log(self):
        out = self.decide("git commit -m x", event="post", sid="a0a0a0a0")
        self.assertIn("[Assume interruption]", out["additionalContext"])
        self.assertEqual(self.decide("git commit -m y", event="post", sid="a0a0a0a0"), {})   # quiet window
        self.decide("python .claude/scripts/work_log.py add --summary s", event="post", sid="b0b0b0b0")
        self.assertEqual(self.decide("git commit -m z", event="post", sid="b0b0b0b0"), {})

    def test_user_guard_from_json(self):
        g = json.loads(self.read(".claude", "guards.json"))
        g["guards"].append({"id": "no-prod-db", "event": "pre", "tools": ["Bash"], "pattern": "psql .*prod",
                            "action": "deny", "message": "never touch prod from here"})
        self.write(".claude/guards.json", json.dumps(g))
        self.assertEqual(self.decide("psql -h prod-db -c 'drop table x'").get("permissionDecision"), "deny")

    def test_broken_guards_file_never_blocks(self):
        good = self.read(".claude", "guards.json")
        self.write(".claude/guards.json", "{ not json")
        self.assertEqual(self.decide("git push --force"), {})
        self.write(".claude/guards.json", good)


class TestWorkAndArchive(Base):
    def test_work_log_rejects_bad_refs(self):
        r = self.run_script("work_log.py", ["add", "--summary", "x", "--ref", "nope/missing.md"])
        self.assertEqual(r.returncode, 1)
        r = self.run_script("work_log.py", ["add", "--summary", "x", "--ref", "../outside.md"])
        self.assertEqual(r.returncode, 1)
        r = self.run_script("work_log.py", ["add", "--summary", "token" + ": abcdefgh12345678", "--ref", "memory/Core.md"])
        self.assertEqual(r.returncode, 1)
        r = self.run_script("work_log.py", ["add", "--summary", "Shipped it", "--ref", "memory/Core.md"])
        self.assertEqual(r.returncode, 0)
        self.assertIn("Shipped it", self.run_script("work_log.py", ["recap", "--days", "1"]).stdout.decode("utf-8"))

    def test_work_log_recap_reports_invalid_arguments(self):
        for args, expected in [
            (["--since", "1 December"], "ISO"),
            (["--days", "x"], "integer"),
            (["--until", "yesterday"], "ISO"),
            (["--limit", "x"], "integer"),
            (["--since"], "expected"),
        ]:
            with self.subTest(args=args):
                r = self.run_script("work_log.py", ["recap"] + args)
                error = r.stderr.decode("utf-8")
                self.assertEqual(r.returncode, 1)
                self.assertIn(args[0], error)
                self.assertIn(expected, error)
                self.assertEqual(len(error.strip().splitlines()), 1, error)

    def test_work_log_recap_filters_project_before_limit(self):
        for day, project in enumerate(["Outside", "Alpha", "Alpha", "Beta"], 1):
            self.write("log/work/2000-01/%d.md" % day,
                       "---\ncreated: 2000-01-0%dT10:00:00\nproject: %s\n---\n\nRecord %d\n"
                       % (day, project, day))
        args = ["recap", "--since", "2000-01-02", "--until", "2000-01-04", "--limit", "1"]
        result = self.run_script("work_log.py", args + ["--project", "aLPHa"])
        self.assertEqual(result.returncode, 0, result.stderr)
        out = result.stdout.decode("utf-8")
        self.assertIn("Record 3", out)
        self.assertNotIn("Record 2", out)
        self.assertNotIn("Record 4", out)
        missing = self.run_script("work_log.py", args + ["--project", "Gamma"])
        self.assertEqual(missing.returncode, 0, missing.stderr)
        out = missing.stdout.decode("utf-8")
        self.assertIn("Alpha", out)
        self.assertIn("Beta", out)
        self.assertNotIn("Outside", out)

    def test_work_log_recap_treats_naive_dates_as_local(self):
        self.write("log/work/2000-01/naive.md",
                   "---\ncreated: 2000-01-02T10:00:00\n---\n\nManual local record\n")
        self.write("log/work/1999-12/aware.md",
                   "---\ncreated: 1999-12-31T02:00:00+00:00\n---\n\nEarlier aware record\n")
        r = self.run_script("work_log.py", ["recap", "--since", "2000-01-02T09:59",
                                           "--until", "2000-01-02T10:01"])
        self.assertEqual(r.returncode, 0, r.stderr)
        out = r.stdout.decode("utf-8")
        self.assertIn("Manual local record", out)
        self.assertNotIn("Earlier aware record", out)

    def test_archive_moves_old_sections_and_collects_decisions(self):
        head = self.read("memory", "Last-Session.md").split("## [A]")[0]
        secs = []
        for i, name in enumerate(["D", "C", "B"]):
            secs.append("## [%s] 2026-01-0%d · test\n\n- **Decision (db):** use engine %s\n%s\n" % (
                name, 9 - i, name, "- filler text for size\n" * 150))
        self.write("memory/Last-Session.md", head + "".join(secs))
        dry = self.run_script("session_close.py", ["archive"]).stdout.decode("utf-8")
        self.assertIn("dry run", dry)
        self.assertIn("## [B]", self.read("memory", "Last-Session.md"))
        self.run_script("session_close.py", ["archive", "--apply"])
        now = self.read("memory", "Last-Session.md")
        self.assertIn("## [D]", now)
        self.assertIn("## [C]", now)
        self.assertNotIn("## [B]", now)
        arch = [f for f in os.listdir(self.path("memory", "archive")) if f.startswith("Last-Session-")]
        self.assertEqual(len(arch), 1)
        a = self.read("memory", "archive", arch[0])
        self.assertIn("## [B]", a)
        self.assertIn("visibility: private", a)
        self.assertIn("use engine B", self.read("memory", "Decisions.md"))

    def test_record_decisions_strikes_replaced_topic_and_allows_reversion(self):
        script = os.path.join(self.root, ".claude", "scripts")
        env = dict(self.env())
        code = (
            "import sys; sys.path.insert(0, %r); import session_close; "
            "session_close.record_decisions('- **Decision (db):** use SQLite', 'test'); "
            "session_close.record_decisions('- **Decision (db):** use Postgres', 'test'); "
            "session_close.record_decisions('- **Decision (db):** use SQLite', 'test')"
            % script
        )
        r = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        decisions = self.read("memory", "Decisions.md")
        self.assertIn("- ~~**Decision (db):** use SQLite~~  _(test,", decisions)
        self.assertIn("- ~~**Decision (db):** use Postgres~~  _(test,", decisions)
        self.assertIn("- **Decision (db):** use SQLite  _(test,", decisions)

    def test_decision_network_flags_stale_note(self):
        self.write("notes/pricing.md", "---\ntitle: pricing\nmodified: 2026-01-01\n---\nold price 10\n")
        self.write("notes/meeting.md", "---\ntitle: meeting\nmodified: %s\n---\n- **Decision (price):** 12 from now on "
                   "(%s) · affects: [[pricing]]\n- `**Decision:** example in code` · affects: [[ghost]]\n"
                   % (time.strftime("%Y-%m-%d"), time.strftime("%Y-%m-%d")))
        r = self.run_script("decision_impact.py", ["check", "--days", "3"])
        out = r.stdout.decode("utf-8")
        self.assertEqual(r.returncode, 1)
        self.assertIn("STALE", out)
        self.assertIn("pricing.md", out)
        self.assertNotIn("ghost", out)

    def test_project_card_once_per_session(self):
        self.write(".claude/projects.json", json.dumps({"projects": {"rocket": {
            "title": "Rocket", "paths": ["notes/rocket"], "aliases": ["rocket app"],
            "rules": ["Run the tests before every commit."], "lessons": ["secret-scan-before-commit"]}}}))
        self.write("notes/rocket/plan.md", "---\ntitle: plan\n---\nplan\n")
        p = {"session_id": "c0c0c0c0", "tool_name": "Read", "cwd": self.root,
             "tool_input": {"file_path": self.path("notes", "rocket", "plan.md")}}
        out, _ = self.hook("project_context.py", ["tool"], p)
        self.assertIn("[Project] Rocket", out["additionalContext"])
        self.assertIn("Run the tests", out["additionalContext"])
        self.assertIn("secret-scan-before-commit", out["additionalContext"])
        self.assertEqual(self.hook("project_context.py", ["tool"], p)[0], {})
        out, _ = self.hook("project_context.py", ["prompt"], {"session_id": "d0d0d0d0", "prompt": "is the Rocket App build green?"})
        self.assertIn("[Project] Rocket", out["additionalContext"])
        out, _ = self.hook("project_context.py", ["prompt"], {"session_id": "e0e0e0e0", "prompt": "what about rockets in general"})
        self.assertEqual(out, {})

    def test_scorecard_counts_recurrence(self):
        self.run_script("lesson_tracker.py", ["add", "--lesson", "heredoc-escape-corruption", "--verdict",
                                              "recurred", "--session", "s9"])
        c = json.loads(self.run_script("scorecard.py", ["--json"]).stdout.decode("utf-8"))
        m = {l["measure"]: l for l in c["lines"]}
        self.assertGreaterEqual(m["repeated_mistakes"]["value"], 1)
        self.assertIsNone(m["lesson_undecided"]["value"])     # too small a sample to judge


@unittest.skipIf(os.environ.get("ASSISTANT_UPDATE_RUNNING"), "already inside an update run")
class TestUpdate(Base):
    def make_source(self, version="9.9.9"):
        src = os.path.join(self.tmp, "upstream-%s" % version)
        pristine_copy(REPO, src)
        with open(os.path.join(src, ".claude", "VERSION"), "w") as f:
            f.write(version + "\n")
        with open(os.path.join(src, ".claude", "scripts", "new_feature.py"), "w") as f:
            f.write("print('new')\n")
        with open(os.path.join(src, ".claude", "scripts", "work_log.py"), "a") as f:
            f.write("\n# upstream change\n")
        gp = os.path.join(src, ".claude", "templates", "root", ".claude", "guards.json")
        with open(gp, encoding="utf-8") as f:
            g = json.load(f)
        g["guards"].append({"id": "brand-new-guard", "event": "pre", "pattern": "zzz", "action": "remind", "message": "m"})
        with open(gp, "w", encoding="utf-8") as f:
            json.dump(g, f)
        with open(os.path.join(src, "CHANGELOG.md"), "a", encoding="utf-8") as f:
            f.write("\n## v9.9.9\n- A shiny thing.\n")
        return src

    def test_apply_keeps_user_data_and_rollback_restores(self):
        self.write("memory/Core.md", "MY CORE\n")
        self.write("CLAUDE.md", self.read("CLAUDE.md") + "\nMY LINE\n")
        g = json.loads(self.read(".claude", "guards.json"))
        g["guards"][0]["message"] = "MY EDITED MESSAGE"
        self.write(".claude/guards.json", json.dumps(g))
        before = self.read(".claude", "scripts", "work_log.py")
        r = self.run_script("update.py", ["apply", "--from", self.make_source()], timeout=900)
        out = r.stdout.decode("utf-8")
        self.assertEqual(r.returncode, 0, out + r.stderr.decode("utf-8", "replace"))
        self.assertIn('"tests": "passed"', out)
        self.assertIn("A shiny thing", out)
        self.assertEqual(self.read(".claude", "VERSION").strip(), "9.9.9")
        self.assertEqual(json.loads(self.read(".claude", "installed.json"))["version"], "9.9.9")
        self.assertTrue(os.path.exists(self.path(".claude", "scripts", "new_feature.py")))
        self.assertIn("# upstream change", self.read(".claude", "scripts", "work_log.py"))
        self.assertEqual(self.read("memory", "Core.md"), "MY CORE\n")
        self.assertIn("MY LINE", self.read("CLAUDE.md"))
        ids = {x["id"]: x for x in json.loads(self.read(".claude", "guards.json"))["guards"]}
        self.assertIn("brand-new-guard", ids)
        self.assertEqual(ids[g["guards"][0]["id"]]["message"], "MY EDITED MESSAGE")
        r = self.run_script("update.py", ["rollback"])
        self.assertEqual(r.returncode, 0, r.stdout.decode("utf-8") + r.stderr.decode("utf-8", "replace"))
        self.assertEqual(self.read(".claude", "scripts", "work_log.py"), before)
        self.assertFalse(os.path.exists(self.path(".claude", "scripts", "new_feature.py")))
        with open(os.path.join(REPO, ".claude", "VERSION")) as f:
            self.assertEqual(self.read(".claude", "VERSION").strip(), f.read().strip())
        self.assertEqual(self.read("memory", "Core.md"), "MY CORE\n")

    def test_rollback_keeps_a_guard_written_after_the_update(self):
        src = self.make_source("9.9.8")
        self.without_tests(src)
        r = self.run_script("update.py", ["apply", "--from", src])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        g = json.loads(self.read(".claude", "guards.json"))
        g["guards"].append({"id": "written-later", "event": "pre", "pattern": "qqq", "action": "ask", "message": "m"})
        self.write(".claude/guards.json", json.dumps(g))
        self.assertEqual(self.run_script("update.py", ["rollback"]).returncode, 0)
        ids = [x["id"] for x in json.loads(self.read(".claude", "guards.json"))["guards"]]
        self.assertIn("written-later", ids)
        self.assertNotIn("brand-new-guard", ids)

    def test_update_killed_half_way_can_be_rolled_back(self):
        """The copy fails after a few files, as when the disk is full or the terminal is closed."""
        src = self.make_source("9.9.7")
        self.without_tests(src)
        old = {rel: self.read(*rel.split("/")) for rel in (".claude/VERSION", ".claude/scripts/work_log.py", "CHANGELOG.md")}
        kill = ("import os, shutil, sys\n"
                "sys.path.insert(0, os.path.join(%r, '.claude', 'scripts'))\n"
                "import update\n"
                "real, n = shutil.copy2, [0]\n"
                "def copy2(a, b, **k):\n"
                "    if os.path.basename(b) == 'work_log.py' and '.state' not in b:\n"
                "        real(a, b)\n"
                "        os._exit(9)\n"
                "    return real(a, b, **k)\n"
                "shutil.copy2 = copy2\n"
                "update.apply(%r)\n" % (self.root, src))
        r = subprocess.run([PY, "-c", kill], cwd=self.root, env=self.env(), capture_output=True)
        self.assertEqual(r.returncode, 9, r.stderr)
        self.assertIn("# upstream change", self.read(".claude", "scripts", "work_log.py"))
        r = self.run_script("update.py", ["rollback"])
        self.assertEqual(r.returncode, 0, r.stderr)
        for rel, text in old.items():
            self.assertEqual(self.read(*rel.split("/")), text, rel)

    def test_an_edited_system_skill_is_kept_aside(self):
        self.write(".claude/skills/doctor/SKILL.md", self.read(".claude", "skills", "doctor", "SKILL.md") + "\nMY STEP\n")
        self.assertEqual(self.run_script("setup.py", ["apply"]).returncode, 0)
        self.assertNotIn("MY STEP", self.read(".claude", "skills", "doctor", "SKILL.md"))
        kept = [d for d in os.listdir(self.path(".claude", ".state")) if d.startswith("skills-")]
        self.assertEqual(len(kept), 1)
        self.assertIn("MY STEP", self.read(".claude", ".state", kept[0], "doctor", "SKILL.md"))
        time.sleep(1.1)
        self.assertEqual(self.run_script("setup.py", ["apply"]).returncode, 0)     # nothing edited: nothing kept
        self.assertEqual(len([d for d in os.listdir(self.path(".claude", ".state")) if d.startswith("skills-")]), 1)

    def test_applying_the_same_version_leaves_the_real_backup_last(self):
        before = os.listdir(self.path(".claude", ".state"))
        clean = os.path.join(self.tmp, "same")
        pristine_copy(REPO, clean)
        r = self.run_script("update.py", ["apply", "--from", clean])
        self.assertIn(b"already up to date", r.stdout)
        self.assertEqual([d for d in os.listdir(self.path(".claude", ".state")) if d.startswith("backup-")],
                         [d for d in before if d.startswith("backup-")])

    @staticmethod
    def without_tests(src):
        """The suite run inside an update is covered by the first test; skip its two minutes here."""
        with open(os.path.join(src, ".claude", "tests", "test_system.py"), "w") as f:
            f.write("")

    def test_brief_uses_cache_only(self):
        self.write(".claude/.state/update-check.json", json.dumps({"ts": time.time(), "newer": True,
                                                                    "remote": "99.0.0", "local": "0.1.0"}))
        out = self.run_script("update.py", ["brief"]).stdout.decode("utf-8")
        self.assertIn("99.0.0", out)


class TestBrainWeb(Base):
    def get(self, port, host, path="/"):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            c.putrequest("GET", path, skip_host=True)
            if host is not None:
                c.putheader("Host", host)
            c.endheaders()
            r = c.getresponse()
            return r.status, r.read()
        finally:
            c.close()

    def test_answers_only_to_local_host_names(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        self.write("memory/Last-Session.md", "## Bridge\n- REBIND-CANARY\n")
        proc = subprocess.Popen([PY, self.path(".claude", "scripts", "brain_web.py"), "serve", "--port", str(port)],
                                cwd=self.root, env=self.env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            for _ in range(100):
                try:
                    self.get(port, "127.0.0.1", "/ping")
                    break
                except OSError:
                    time.sleep(0.1)
            for host in ("127.0.0.1:%d" % port, "localhost:%d" % port, "LOCALHOST"):
                status, body = self.get(port, host)
                self.assertEqual(status, 200, host)
                self.assertIn(b"REBIND-CANARY", body)
            for host in ("example.com", "127.0.0.1.example.com:%d" % port, "localhost.example.com", "", None):
                for path in ("/", "/ping"):
                    status, body = self.get(port, host, path)
                    self.assertEqual(status, 403, (host, path))
                    self.assertNotIn(b"REBIND-CANARY", body)
        finally:
            proc.terminate()
            proc.wait(10)

    STATE = (".claude", ".state", "brain-web.json")

    def web(self, *args):
        r = self.run_script("brain_web.py", args)
        self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace"))
        return r.stdout.decode("utf-8")

    def bystander(self):
        """A process that is not the web view."""
        proc = subprocess.Popen([PY, "-c", "import time; time.sleep(120)"])
        self.addCleanup(proc.wait, 10)
        self.addCleanup(proc.kill)
        return proc

    def other_server(self, body):
        """A program that is not the web view and answers every GET with `body`. -> its port"""
        class Other(http.server.BaseHTTPRequestHandler):
            def do_GET(self):   # noqa: N802
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass
        srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Other)   # HTTPServer would look up a name
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv.server_address[1]

    def test_stop_leaves_a_process_that_is_not_the_server_alone(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            free = s.getsockname()[1]
        token = "0" * 32
        for name, state, says in (
                ("nothing on the port", {"port": free, "token": token}, "was not running"),
                ("another program on the port", {"port": self.other_server(b"ok"), "token": token}, "was not running"),
                ("another token", {"port": self.other_server(b"ok " + b"1" * 32), "token": token}, "was not running"),
                ("written by an older version", {"port": self.other_server(b"ok")}, "older version")):
            with self.subTest(name):
                proc = self.bystander()
                self.write("/".join(self.STATE), json.dumps(dict(state, pid=proc.pid)))
                out = self.web("stop")
                with self.assertRaises(subprocess.TimeoutExpired, msg="stop ended a process that is not the server"):
                    proc.wait(1)
                self.assertIn(says, out)
                self.assertFalse(os.path.exists(self.path(*self.STATE)))

    def test_stop_without_a_state_file(self):
        self.assertFalse(os.path.exists(self.path(*self.STATE)))
        self.assertIn("was not running", self.web("stop", "--port", str(self.other_server(b"ok"))))

    def test_stop_keeps_the_state_file_of_a_server_that_does_not_answer_in_time(self):
        s = socket.socket()
        self.addCleanup(s.close)
        s.bind(("127.0.0.1", 0))
        s.listen(1)     # connects, but never answers
        proc = self.bystander()
        state = {"pid": proc.pid, "port": s.getsockname()[1], "token": "0" * 32}
        self.write("/".join(self.STATE), json.dumps(state))
        self.addCleanup(os.remove, self.path(*self.STATE))
        r = self.run_script("brain_web.py", ["stop"])
        self.assertEqual(r.returncode, 1)
        self.assertIn(b"did not answer in time", r.stdout)
        self.assertEqual(json.loads(self.read(*self.STATE)), state)
        self.assertIsNone(proc.poll())

    @unittest.skipIf(os.name == "nt" or not hasattr(os, "geteuid") or os.geteuid() == 0, "needs a process we may not end")
    def test_stop_says_when_it_could_not_end_the_server(self):
        token = "0" * 32
        self.write("/".join(self.STATE), json.dumps(
            {"pid": 1, "port": self.other_server(b"ok " + token.encode()), "token": token}))
        self.addCleanup(os.remove, self.path(*self.STATE))
        r = self.run_script("brain_web.py", ["stop"])
        self.assertEqual(r.returncode, 1)
        self.assertIn(b"could not end the server, process 1", r.stdout)
        self.assertTrue(os.path.exists(self.path(*self.STATE)))

    def test_open_names_the_process_of_a_server_from_an_older_version(self):
        port = self.other_server(b"ok")
        self.write("/".join(self.STATE), json.dumps({"pid": 4242, "port": port}))
        self.addCleanup(os.remove, self.path(*self.STATE))
        out = self.web("open", "--no-browser")
        self.assertIn("older version", out)
        self.assertIn("process 4242", out)

    def test_private_notes_stay_out_of_the_web_view(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        self.web("open", "--no-browser", "--port", str(port))
        self.addCleanup(self.web, "stop")

        def page(tab):
            status, body = self.get(port, "127.0.0.1", "/?tab=" + tab)
            self.assertEqual(status, 200)
            return body.decode("utf-8").split("<main>")[1].split("</main>")[0]

        self.addCleanup(self.write, "memory/Last-Session.md", self.read("memory/Last-Session.md"))
        self.write("memory/Last-Session.md", "---\nvisibility: PRIVATE\n---\nBRIDGE-CANARY\n")
        self.assertNotIn("BRIDGE-CANARY", page("bridge"))
        self.assertIn("private", page("bridge"))

        self.write("memory/lessons/public-example.md", "---\ndescription: Visible example\n---\nBody\n")
        self.addCleanup(os.remove, self.path("memory/lessons/public-example.md"))
        self.assertNotIn("hidden", page("lessons"))
        for count, visibility in enumerate(("Private", "private"), 1):
            path = "memory/lessons/hidden-example-%d.md" % count
            self.write(path, "---\nvisibility: %s\ndescription: LESSON-CANARY\n---\nBody\n" % visibility)
            self.addCleanup(os.remove, self.path(path))
            lessons = page("lessons")
            self.assertIn("Visible example", lessons)
            self.assertNotIn("LESSON-CANARY", lessons)
            self.assertNotIn("hidden-example", lessons)
            self.assertIn("%d private lesson%s hidden" % (count, "" if count == 1 else "s"), lessons)

    def test_open_stop_and_open_again(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        self.addCleanup(self.web, "stop")
        tokens = []
        for _ in range(2):
            self.assertIn("http://127.0.0.1:%d/" % port, self.web("open", "--no-browser", "--port", str(port)))
            state = json.loads(self.read(*self.STATE))
            self.web("open", "--no-browser", "--port", str(port))
            self.assertEqual(json.loads(self.read(*self.STATE)), state, "a second open starts no second server")
            tokens.append(state["token"])
            status, body = self.get(port, "127.0.0.1:%d" % port, "/ping")
            self.assertEqual((status, body), (200, b"ok " + state["token"].encode()))
            status, body = self.get(port, "example.com", "/ping")
            self.assertEqual(status, 403)
            self.assertNotIn(state["token"].encode(), body)
            self.assertIn("stopped", self.web("stop"))
            with self.assertRaises(OSError):
                for _ in range(50):     # the process gets the signal; it may take a moment to end
                    self.get(port, "127.0.0.1", "/ping")
                    time.sleep(0.1)
        self.assertNotEqual(tokens[0], tokens[1])

    def test_the_server_starts_without_looking_up_a_name(self):
        """Where that lookup is slow, the server started later than `open` waits. Here it ends the server."""
        patch = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, patch, True)
        with open(os.path.join(patch, "sitecustomize.py"), "w", encoding="utf-8") as f:
            f.write("import os, socket\nsocket.getfqdn = lambda name='': os._exit(3)\n")
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        self.addCleanup(self.web, "stop")
        r = self.run_script("brain_web.py", ["open", "--no-browser", "--port", str(port)],
                            env=dict(self.env(), PYTHONPATH=patch))
        self.assertIn(b"http://127.0.0.1:%d/" % port, r.stdout)

    def test_open_does_not_take_another_program_for_the_server(self):
        port = self.other_server(b"ok")
        out = self.web("open", "--no-browser", "--port", str(port))
        self.assertNotIn("http://", out)
        self.assertIn("another program", out)


@unittest.skipIf(INSTALLED_HERE, "this is an installed folder, not the public repository")
class TestRepositoryHygiene(unittest.TestCase):
    """The public repository must not carry anything personal or machine-specific."""
    FORBIDDEN = ["batuhan", "batuos", "dayı", "850-", "kasa", "ozkan", "bileklik", "rönesans", "ronesans",
                 "evren", "avenoxbeyin", "c:\\\\users", "c:/users", "d:/40-", "onedrive"]
    ALLOW = {  # file -> words allowed there (attribution, upstream URL)
        "README.md": {"avenoxbeyin", "ozkan", "batuhan"}, "README.tr.md": {"avenoxbeyin", "ozkan", "batuhan", "kasa"},
        "LICENSE": {"avenoxbeyin", "ozkan", "batuhan"}, "upstream.json": {"ozkan", "batuhan"},
        "CHANGELOG.md": {"avenoxbeyin"}, "CONTRIBUTING.md": {"ozkan", "batuhan"},
        "test_system.py": set(FORBIDDEN),
    }

    def test_no_personal_leftovers(self):
        bad = []
        for base, dirs, files in os.walk(REPO):
            dirs[:] = [d for d in dirs if d not in (".git", ".state", "__pycache__", "memory", "log", "private",
                                                    "machines", "notes", "inbox")]
            for f in files:
                if not f.endswith((".py", ".md", ".json", ".tmpl", ".txt")) or f in ("settings.local.json", "installed.json"):
                    continue
                with open(os.path.join(base, f), encoding="utf-8", errors="replace") as fh:
                    text = fh.read().lower()
                for w in self.FORBIDDEN:
                    if w in text and w not in self.ALLOW.get(f, set()):
                        bad.append("%s: %s" % (os.path.relpath(os.path.join(base, f), REPO), w))
        self.assertEqual(bad, [])

    def test_no_shipped_file_looks_like_a_secret(self):
        """`sync` holds such a file back, so after an update the other machine would never get it."""
        sys.path.insert(0, os.path.join(REPO, ".claude", "scripts"))
        import lib
        bad = []
        for base, dirs, files in os.walk(REPO):
            dirs[:] = [d for d in dirs if d not in (".git", ".state", "__pycache__", "private")]
            for f in files:
                with open(os.path.join(base, f), encoding="utf-8", errors="replace") as fh:
                    if lib.has_secret(fh.read()):
                        bad.append(os.path.relpath(os.path.join(base, f), REPO))
        self.assertEqual(bad, [])

    def test_python_files_use_python38_grammar(self):
        root = Path(REPO)
        for path in sorted((root / ".claude").rglob("*.py")):
            if not path.is_file():
                continue
            relative = path.relative_to(root).as_posix()
            with self.subTest(path=relative):
                try:
                    ast.parse(path.read_bytes(), filename=relative, feature_version=(3, 8))
                except SyntaxError as exc:
                    self.fail(f"{relative}:{exc.lineno}: {exc.msg}")

    @staticmethod
    def calls_without_window_flag(name, source):
        """["file:function"] of subprocess calls that would open a console window on Windows: a hook
        or background job has no console of its own, so every such call flashes one on the screen."""
        found = []

        def walk(node, function):
            for child in ast.iter_child_nodes(node):
                f = child.func if isinstance(child, ast.Call) else None
                if (isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id == "subprocess"
                        and f.attr in ("run", "Popen", "call", "check_call", "check_output")
                        and not {"creationflags", None} & {k.arg for k in child.keywords}):     # None: **kwargs
                    found.append("%s:%s" % (name, function))
                walk(child, child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else function)
        walk(ast.parse(source), "<module>")
        return found

    def test_no_subprocess_opens_a_console_window(self):
        self.assertEqual(self.calls_without_window_flag("x.py", "import subprocess\n"
                                                        "def bad():\n    subprocess.run(['a'])\n"
                                                        "def good(**kw):\n    subprocess.run(['a'], creationflags=1)\n"
                                                        "    subprocess.Popen(['a'], **kw)\n"), ["x.py:bad"])
        scripts, bad = os.path.join(REPO, ".claude", "scripts"), []
        for f in sorted(os.listdir(scripts)):
            if f.endswith(".py"):
                with open(os.path.join(scripts, f), encoding="utf-8") as fh:
                    bad += self.calls_without_window_flag(f, fh.read())
        self.assertEqual(bad, [], "pass creationflags=lib.NO_WINDOW")

    def test_fresh_clone_state(self):
        with open(os.path.join(REPO, ".claude", "templates", "CLAUDE.bootstrap.md"), encoding="utf-8") as f:
            boot = f.read()
        self.assertIn("assistant-os:bootstrap", boot)
        with open(os.path.join(REPO, "CLAUDE.md"), encoding="utf-8") as f:
            self.assertEqual(f.read(), boot, "root CLAUDE.md must be the bootstrap file in the public repo")
        self.assertEqual(os.listdir(os.path.join(REPO, ".claude", "skills")), ["setup"])
        with open(os.path.join(REPO, ".claude", "modules.json"), encoding="utf-8") as f:
            reg = json.load(f)["modules"]
        for name, mod in reg.items():
            for sk in mod.get("skills") or []:
                self.assertTrue(os.path.exists(os.path.join(REPO, ".claude", "modules", name, "skills", sk, "SKILL.md")),
                                "%s/%s" % (name, sk))
            for h in mod.get("hooks") or []:
                self.assertTrue(os.path.exists(os.path.join(REPO, ".claude", "scripts", h["script"])), h["script"])


class TestOnboarding(Base):
    def test_incomplete_profile_is_reminded_until_filled(self):
        out, _ = self.hook("hook.py", ["start"])
        self.assertIn("[Onboarding]", out["additionalContext"])
        self.assertIn("address_as", out["additionalContext"])
        r = self.run_script("onboarding.py", ["set", "address_as=Sam", "tone=short and direct",
                                              "role=hardware engineer", "current_work=a PCB", "goals=ship v2",
                                              "devices=Windows laptop", "language=English"])
        self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace"))
        self.assertIn("profile complete", r.stdout.decode("utf-8"))
        out, _ = self.hook("hook.py", ["start"])
        self.assertNotIn("[Onboarding]", out["additionalContext"])
        core = self.read("memory", "Core.md")
        self.assertIn("**Role:** hardware engineer", core)
        self.assertEqual(core.count("<!-- profile:start -->"), 1)

    def test_skip_stops_the_reminder_for_that_field(self):
        self.run_script("onboarding.py", ["skip", "goals"])
        r = self.run_script("onboarding.py", ["missing"])
        self.assertNotIn("goals", r.stdout.decode("utf-8").split())

    def test_renaming_the_assistant_regenerates_identity(self):
        self.run_script("onboarding.py", ["set", "assistant_name=Mentor"])
        cfg = json.loads(self.read(".claude", "installed.json"))
        self.assertEqual(cfg["assistant_name"], "Mentor")
        out, _ = self.hook("hook.py", ["start"])
        self.assertIn("Identity: Mentor", out["additionalContext"])
        self.run_script("onboarding.py", ["set", "assistant_name=Ada"])

    def test_renaming_reaches_claude_md_and_core_but_not_edited_lines(self):
        self.write("CLAUDE.md", self.read("CLAUDE.md").replace("- Speak **English** with Sam",
                                                               "- Speak **English** with Sam, slowly")
                   + "\n## Mine\nAda is also the name of Sam's cat.\n")
        r = self.run_script("onboarding.py", ["set", "assistant_name=Mentor", "user_name=Dee", "language=German"])
        self.assertEqual(r.returncode, 0, r.stderr)
        md, core = self.read("CLAUDE.md"), self.read("memory", "Core.md")
        self.assertIn("# Mentor — second brain for Dee", md)
        self.assertIn("You are Mentor: Dee's AI partner", md)
        self.assertIn("- Speak **English** with Sam, slowly", md)         # the user's own wording stays
        self.assertIn("Ada is also the name of Sam's cat.", md)
        self.assertEqual(md.count("Ada"), 1)
        self.assertIn("I am Mentor: Dee's thinking partner", core)
        self.assertIn("I speak German", core)
        self.assertNotIn("Ada", core)
        self.run_script("onboarding.py", ["set", "assistant_name=Ada", "user_name=Sam", "language=English"])
        self.assertIn("# Ada — second brain for Sam", self.read("CLAUDE.md"))


class TestSync(Base):
    """Two clones of one private repository stand for two machines."""
    modules = "sync,daily-log"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.bare = os.path.join(cls.tmp, "private.git")
        cls.git(cls.tmp, "init", "-q", "--bare", "-b", "main", cls.bare)
        cls.git(cls.root, "checkout", "-q", "-b", "main")
        cls.git(cls.root, "remote", "add", "origin", cls.bare)

    @classmethod
    def git(cls, cwd, *args):
        r = subprocess.run(["git"] + list(args), cwd=cwd, env=cls.env(), capture_output=True, encoding="utf-8")
        return r.returncode, (r.stdout + r.stderr).strip()

    def sync(self, root, what="commit"):
        """-> what the next session start would show about sync."""
        r = subprocess.run([PY, os.path.join(root, ".claude", "scripts", "git_sync.py"), what], cwd=root,
                           env=dict(self.env(), CLAUDE_PROJECT_DIR=root), capture_output=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        path = os.path.join(root, ".claude", ".state", "health.json")
        if not os.path.exists(path):
            return ""
        with open(path, encoding="utf-8") as f:
            return "\n".join(e["message"] for e in json.load(f) if e["source"].startswith("gitsync"))

    def pair(self):
        """-> (a, b, note): two up-to-date folders holding the same new note."""
        note = "notes/%s.md" % self._testMethodName
        self.write(note, "one\ntwo\nthree\n")
        self.sync(self.root, "pull")
        self.assertEqual(self.sync(self.root), "")
        b = os.path.join(self.tmp, self._testMethodName)
        self.assertEqual(self.git(self.tmp, "clone", "-q", self.bare, b)[0], 0)
        for k, v in (("user.email", "b@example.invalid"), ("user.name", "b")):
            self.git(b, "config", k, v)
        return self.root, b, note

    @staticmethod
    def put(root, rel, text):
        with open(os.path.join(root, rel), "w", encoding="utf-8", newline="\n") as f:
            f.write(text)

    @staticmethod
    def get(root, rel):
        with open(os.path.join(root, rel), encoding="utf-8") as f:
            return f.read()

    def remote_head(self):
        return self.git(self.tmp, "--git-dir", self.bare, "rev-parse", "main")[1]

    def test_first_session_end_reaches_a_new_private_remote(self):
        _, b, note = self.pair()          # nobody ran `git push -u`
        self.assertEqual(self.get(b, note), "one\ntwo\nthree\n")

    def test_without_a_private_remote_nothing_is_pushed_and_the_user_is_told(self):
        _, lone, _ = self.pair()
        cfg = os.path.join(lone, ".claude", "installed.json")
        with open(cfg, encoding="utf-8") as f:
            data = json.load(f)
        with open(cfg, "w", encoding="utf-8") as f:       # the remote it follows IS the template
            json.dump(dict(data, upstream=self.bare), f)
        before = self.remote_head()
        self.assertIn("git remote add origin", self.sync(lone))
        self.git(lone, "remote", "remove", "origin")
        self.assertIn("git remote add origin", self.sync(lone))
        self.assertEqual(self.remote_head(), before)

    def test_same_line_changed_on_both_machines(self):
        a, b, note = self.pair()
        self.put(a, note, "one\ntwo A\nthree\n")
        self.assertEqual(self.sync(a), "")
        self.put(b, note, "one\ntwo B\nthree\n")
        self.assertIn(note, self.sync(b))                 # names the file, not git's "Rebasing (1/1)"
        self.assertEqual(self.get(b, note), "one\ntwo B\nthree\n")
        self.assertIn("two A", self.git(a, "show", "origin/main:" + note)[1])

    def test_edit_of_a_killed_session_does_not_become_conflict_markers(self):
        a, b, note = self.pair()
        self.put(b, "notes/other-b.md", "b\n")
        self.git(b, "add", "-A")
        self.git(b, "commit", "-qm", "local commit that was never pushed")
        self.put(b, note, "one\ntwo B\nthree\n")          # the session died before this was committed
        self.put(a, note, "one\ntwo A\nthree\n")
        self.assertEqual(self.sync(a), "")
        self.assertIn(note, self.sync(b, "pull"))
        self.assertEqual(self.get(b, note), "one\ntwo B\nthree\n")
        self.assertEqual(self.git(b, "stash", "list")[1], "")
        self.assertIn(note, self.sync(b))
        self.git(b, "fetch", "-q")
        self.assertNotIn("<<<<<<<", self.git(b, "show", "origin/main:" + note)[1])

    def test_unfinished_merge_is_neither_committed_nor_thrown_away(self):
        a, b, note = self.pair()
        self.put(a, note, "one\ntwo A\nthree\n")
        self.assertEqual(self.sync(a), "")
        self.put(b, note, "one\ntwo B\nthree\n")
        self.git(b, "commit", "-qam", "b")
        self.assertNotEqual(self.git(b, "pull", "--rebase")[0], 0)      # by hand, stopped half way
        head = self.git(b, "rev-parse", "HEAD")
        for what in ("commit", "pull"):
            self.assertIn("not finished", self.sync(b, what))
        self.assertEqual(self.git(b, "rev-parse", "HEAD"), head)
        self.assertTrue(os.path.isdir(os.path.join(b, ".git", "rebase-merge")))

    def test_file_held_back_for_a_secret_does_not_block_the_rest(self):
        a, b, note = self.pair()
        held = "one\ntwo\nthree\n" + "password" + ": abcdefgh1234\n"
        self.put(b, note, held)
        self.put(b, "notes/fresh-b.md", "new on b\n")
        self.put(a, "notes/fresh-a.md", "new on a\n")
        self.assertEqual(self.sync(a), "")
        health = self.sync(b)
        self.assertIn("contains secret", health)
        self.assertNotIn("push", health)
        self.assertEqual(self.get(b, note), held)
        self.assertEqual(self.get(b, "notes/fresh-a.md"), "new on a\n")
        self.assertEqual(self.sync(a, "pull"), "")
        self.assertEqual(self.get(a, "notes/fresh-b.md"), "new on b\n")


class TestSecretFormats(Base):
    """The commit guard, sync, the work log and workers all ask lib.has_secret."""

    def has(self, *texts):
        code = "import json, sys; import lib; print(json.dumps([lib.has_secret(t) for t in json.load(sys.stdin)]))"
        r = subprocess.run([PY, "-c", code], cwd=self.path(".claude", "scripts"), env=self.env(),
                           input=json.dumps(texts).encode(), capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def test_common_token_formats(self):
        body = "a1B2" * 10       # joined here, so this file holds nothing that looks like a token
        heads = ("sk_" + "live_", "hf" + "_", "npm" + "_", "gsk" + "_", "xai" + "-", "r8" + "_", "dckr_" + "pat_",
                 "sbp" + "_", "ya29" + ".", "nvapi" + "-", "Authorization: Bea" + "rer ", "Account" + "Key=")
        for head, found in zip(heads, self.has(*[h + body for h in heads])):
            self.assertTrue(found, head)

    def test_ordinary_text_is_not_a_secret(self):
        texts = ("the bearer of this letter", "npm_config_cache is set", '"Bearer " + token_from_env',
                 "run npm install, then hf_hub_download", "the sk_test_ prefix marks a test key")
        self.assertEqual(self.has(*texts), [False] * len(texts))


class TestDailyLog(Base):
    modules = "daily-log"

    def setUp(self):
        shutil.rmtree(self.path("log", "daily"), ignore_errors=True)
        self.addCleanup(shutil.rmtree, self.path("log", "daily"), ignore_errors=True)

    def transcript(self, name, *messages):
        self.write(name, "".join(json.dumps({
            "type": "user", "timestamp": timestamp, "message": {"role": "user", "content": content},
        }) + "\n" for timestamp, content in messages))
        return self.path(name)

    def run_log(self, transcript):
        result = self.run_script("daily_log.py", [transcript])
        self.assertEqual(result.returncode, 0, result.stderr)

    def log_path(self, date):
        return "log/daily/%s-%s.md" % (date, self.machine())

    def test_later_summary_replaces_only_its_session_and_uses_the_start_date(self):
        self.write(self.log_path("2026-01-02"), "# Existing log\n\n## Session 12:00\n\n- Legacy entry\n")
        first = "2026-01-02T23:55:00"
        second = "2026-01-03T00:05:00"
        self.run_log(self.transcript("a.jsonl", (first, "first session")))
        note = b"\r\n## My notes\r\n\r\nKeep this note between the two sessions.\r\n\r\n"
        with open(self.path(self.log_path("2026-01-02")), "ab") as log:
            log.write(note)
        self.run_log(self.transcript("b.jsonl", (first, "second session")))
        self.run_log(self.transcript("a.jsonl", (first, "first session"), (second, "after midnight")))

        self.assertEqual(os.listdir(self.path("log", "daily")), [os.path.basename(self.log_path("2026-01-02"))])
        log = self.read(self.log_path("2026-01-02"))
        self.assertEqual(log.count("## Session "), 3)
        self.assertNotIn("23:55–23:55 · 1 messages\n- First message: first session", log)
        self.assertIn("23:55–00:05 · 2 messages\n- First message: first session", log)
        self.assertIn("- First message: second session", log)
        self.assertIn("- Legacy entry", log)
        with open(self.path(self.log_path("2026-01-02")), "rb") as raw:
            self.assertIn(note, raw.read())
        self.assertLess(log.index("- First message: first session"), log.index("## My notes"))
        self.assertLess(log.index("## My notes"), log.index("- First message: second session"))

    def test_failed_model_refresh_keeps_the_previous_entry(self):
        first = "2026-01-02T08:00:00"
        self.run_log(self.transcript("a.jsonl", (first, "keep this entry")))
        filenames = os.listdir(self.path("log", "daily"))
        self.assertEqual(len(filenames), 1)
        log_path = "log/daily/" + filenames[0]
        before = self.read(log_path)
        self.assertIn("- First message: keep this entry", before)

        config = self.read(".claude", "installed.json")
        self.addCleanup(self.write, ".claude/installed.json", config)
        self.write(".claude/installed.json", json.dumps(dict(json.loads(config), daily_summary="model")))
        transcript = self.transcript("a.jsonl", (first, "keep this entry"),
                                     ("2026-01-02T08:10:00", "later message"))
        code = """
import runpy
import sys
from unittest.mock import patch

sys.argv = sys.argv[1:]
with patch("lib.run_claude_p", return_value=(None, "test model error")):
    runpy.run_path(sys.argv[0], run_name="__main__")
"""
        result = subprocess.run([PY, "-c", code, "daily_log.py", transcript],
                                cwd=self.path(".claude", "scripts"), env=self.env(),
                                capture_output=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.read(log_path), before)
        health = json.loads(self.read(".claude", ".state", "health.json"))
        self.assertTrue(any(row["source"] == "daily_log" and "model summary failed" in row["message"]
                            for row in health))


class TestSyncedLogs(Base):
    modules = "sync,daily-log"

    def test_daily_log_file_belongs_to_one_machine(self):
        self.write("t.jsonl", json.dumps({"type": "user", "timestamp": "2026-01-02T08:00:00",
                                          "message": {"role": "user", "content": "hello log"}}) + "\n")
        r = self.run_script("daily_log.py", [self.path("t.jsonl")])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(os.listdir(self.path("log", "daily")),
                         ["2026-01-02-%s.md" % self.machine()])


    def test_doctor_does_not_warn_on_a_passing_line(self):
        rows = json.loads(self.run_script("doctor.py", ["--json"]).stdout.decode("utf-8"))
        row = [r for r in rows if r["check"] == "sync remote is private"][0]
        self.assertEqual((row["status"], row["detail"]), ("ok", ""))

    def test_clone_on_a_second_machine_says_it_has_no_hooks(self):
        """settings.local.json is git-ignored: a clone of the private repo has everything but the hooks."""
        self.assertIn("machine.py setup", self.read("CLAUDE.md"))
        os.remove(self.path(".claude", "settings.local.json"))
        st = json.loads(self.run_script("setup.py", ["status"]).stdout.decode("utf-8"))
        self.assertEqual((st["installed"], st["hooks_on_this_machine"]), (True, False))
        self.assertEqual(self.run_script("machine.py", ["setup"]).returncode, 0)
        st = json.loads(self.run_script("setup.py", ["status"]).stdout.decode("utf-8"))
        self.assertTrue(st["hooks_on_this_machine"])


class TestDoctorMemoryLinks(Base):
    def test_reports_broken_memory_wikilinks_in_text_only(self):
        clean = self.run_script("doctor.py")
        clean_json = self.run_script("doctor.py", ["--json"])
        self.assertEqual(clean.returncode, 0, clean.stderr)
        self.assertEqual(clean_json.returncode, 0, clean_json.stderr)
        self.assertNotIn(b"memory wikilinks", clean.stdout)

        self.write("memory/details/Kept.md", "# A kept note\n\n[[../Doctor Links]]\n")
        self.write("memory/details/attachment.txt", "[[Not a Markdown source]]")
        self.write(
            "memory/Doctor Links.md",
            "[[Kept#Heading|Nice]] [[details/Kept.md]] [[attachment.txt]] [[Missing#Heading|Alias]]\n\n"
            "```md\n[[Backtick example]]\n```\n\n"
            "~~~\n[[Tilde example]]\n~~~\n\n"
            "    [[Indented example]]\n\n"
            "`[[Inline example]]`\n\n"
            "# Heading [[ATX heading link]]\n    [[ATX code example]]\n\n"
            "Heading [[Setext heading link]]\n-------\n    [[Setext code example]]\n\n"
            "Paragraph text\n    [[Legitimate continuation]]\n",
        )
        result = self.run_script("doctor.py")
        self.assertEqual(result.returncode, clean.returncode, result.stderr)
        link_lines = [line for line in result.stdout.decode("utf-8").splitlines() if "memory wikilinks" in line]
        self.assertEqual(len(link_lines), 1, result.stdout)
        self.assertTrue(link_lines[0].startswith("warn"))
        self.assertIn("4 broken link", link_lines[0])
        for target in ("Missing", "ATX heading link", "Setext heading link", "Legitimate continuation"):
            self.assertIn("memory/Doctor Links.md -> " + target, link_lines[0])
        self.assertNotIn("code example", link_lines[0])

        result_json = self.run_script("doctor.py", ["--json"])
        self.assertEqual(result_json.returncode, clean_json.returncode, result_json.stderr)
        self.assertEqual(json.loads(result_json.stdout), json.loads(clean_json.stdout))


class TestWorkers(Base):
    modules = "workers"

    def worker(self, *args):
        # no CLI on PATH, no desktop app: what a new user has
        env = dict(self.env(), PATH=os.path.join(self.tmp, "empty"), APPDATA=self.tmp, HOME=self.tmp,
                   USERPROFILE=self.tmp)
        r = self.run_script("worker_task.py", args, env=env)
        out = (r.stdout + r.stderr).decode("utf-8", "replace")
        self.assertNotIn("Traceback", out)
        return out

    def test_each_missing_piece_is_named(self):
        run = ("run", "--task", "t", "--prompt", "count the lines")
        out = self.worker(*run)
        self.assertIn("opencode.ai", out)
        self.assertIn("no api.url", out)
        key = os.path.join(self.tmp, "my-key")
        self.write(".claude/workers.json", json.dumps({"api": {"url": "http://127.0.0.1:9", "key_file": key,
                                                               "models": {"default": "m"}}}))
        for args in (("check",), run, run + ("--backend", "api")):
            self.assertIn("key file not found: " + key, self.worker(*args))
        open(key, "w").close()
        self.assertIn("key file is empty", self.worker("check"))
        self.write(".claude/workers.json", "{ broken")
        self.assertIn("not valid JSON", self.worker("check"))
        self.assertIn("cannot read --file notes/nope.txt", self.worker(*run, "--file", "notes/nope.txt"))


class TestMcpHub(Base):
    """Everything here runs with a home folder of its own; no proxy binary, no download."""
    modules = "mcp-hub"

    def setUp(self):
        self.home = tempfile.mkdtemp(dir=self.tmp)
        self.hub_env = dict(self.env(), HOME=self.home, USERPROFILE=self.home, APPDATA=self.home)
        code = ("import sys, json; sys.path.insert(0, sys.argv[1]); import mcp_hub as h; "
                "paths = [v for k, v in vars(h).items() if k.isupper() and k != 'REPO' and isinstance(v, str)]; "
                "print(json.dumps(paths + [h.autostart_target()]))")
        paths = subprocess.check_output([PY, "-c", code, self.path(".claude", "scripts")],
                                        cwd=self.root, env=self.hub_env, timeout=60)
        home = os.path.realpath(self.home)
        for path in json.loads(paths):
            self.assertEqual(os.path.commonpath([home, os.path.realpath(path)]), home, path)
        self.config = Path(self.home, ".claude.json")
        self.put(".claude.json", {"mcpServers": {"one": {"command": "x"}, "two": {"command": "y"}}, "keep": 1})

    def put(self, rel, data):
        os.makedirs(os.path.dirname(os.path.join(self.home, rel)), exist_ok=True)
        with open(os.path.join(self.home, rel), "w", encoding="utf-8") as f:
            json.dump(data, f)

    def get(self, *rel):
        with open(os.path.join(self.home, *rel), encoding="utf-8") as f:
            return json.load(f)

    def hub(self, *args):
        r = self.run_script("mcp_hub.py", args, env=self.hub_env)
        return r.returncode, (r.stdout + r.stderr).decode("utf-8", "replace")

    def snapshot(self):
        return {p: (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                for p in Path(self.home).rglob("*")}

    def test_move_and_restore_dry_runs_and_exact_bytes(self):
        original = b'{\r\n "mcpServers": {"one":{"command":"x"}, "two":{"command":"y"}}\r\n}\r\n'
        self.config.write_bytes(original)
        for args in (("move", "one"), ("restore",)):
            before = self.snapshot()
            rc, out = self.hub(*args)
            self.assertEqual(rc, 0, out)
            self.assertIn("dry run", out)
            self.assertEqual(self.snapshot(), before)
            self.assertEqual(self.hub(*args, "--apply")[0], 0)
            if args[0] == "move":
                self.assertNotIn("one", self.get(".claude.json")["mcpServers"])
        self.assertEqual(self.config.read_bytes(), original)

    def test_restore_preserves_disabled_servers_and_later_edits(self):
        cj = self.get(".claude.json")
        cj["projects"] = {"p": {"disabledMcpServers": ["two", "one"]}}
        self.put(".claude.json", cj)
        self.assertEqual(self.hub("move", "one", "--apply")[0], 0)
        moved = self.get(".claude.json")
        moved["projects"]["p"]["disabledMcpServers"].append("new")
        moved["keep"] = 2
        self.put(".claude.json", moved)
        self.assertEqual(self.hub("move", "two", "--apply")[0], 0)
        self.assertEqual(self.hub("restore", "--apply")[0], 0)
        restored = self.get(".claude.json")
        self.assertEqual(restored["projects"]["p"]["disabledMcpServers"], ["two", "one", "new"])
        self.assertEqual(list(restored["mcpServers"]), ["one", "two"])
        self.assertEqual(restored["keep"], 2)

    def test_move_refuses_existing_hub(self):
        cj = self.get(".claude.json")
        cj["mcpServers"]["hub"] = {"command": "mine"}
        self.put(".claude.json", cj)
        before = self.snapshot()
        rc, out = self.hub("move", "one", "--apply")
        self.assertNotEqual(rc, 0)
        self.assertIn("hub", out)
        self.assertEqual(self.snapshot(), before)

    def test_a_hub_set_up_by_an_older_version_still_moves_and_restores(self):
        hub = {"type": "sse", "url": "http://127.0.0.1:8765/mcp/sse"}
        self.put(".claude.json", {"mcpServers": {"two": {"command": "y"}, "hub": hub}})
        self.put(os.path.join(".mcp-proxy", "removed-servers.json"), {"one": {"command": "x"}})
        self.put(os.path.join(".config", "mcp", "servers.json"), {"mcpServers": {"one": {"command": "x"}}})
        rc, out = self.hub("move", "two", "--port", "9001", "--apply")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.hub("restore", "--apply")[0], 0)
        self.assertEqual(self.get(".claude.json")["mcpServers"], {"one": {"command": "x"}, "two": {"command": "y"}})

    def test_restore_leaves_a_hub_it_never_wrote(self):
        self.put(".claude.json", {"mcpServers": {"hub": {"type": "sse", "url": "http://127.0.0.1:9000/mcp/sse"}}})
        before = self.snapshot()
        rc, out = self.hub("restore", "--apply")
        self.assertEqual((rc, self.snapshot()), (0, before), out)

    def test_restore_copes_with_what_the_config_may_hold(self):
        self.assertEqual(self.hub("move", "one", "--apply")[0], 0)
        cj = self.get(".claude.json")
        cj["projects"] = {"list": [], "none": None, "text": {"disabledMcpServers": "one"}, "cut": "\ud83d"}
        self.put(".claude.json", cj)
        for args in (("move", "two"), ("restore",)):
            rc, out = self.hub(*args, "--apply")
            self.assertEqual(rc, 0, out)
        restored = self.get(".claude.json")
        self.assertEqual(restored["projects"], cj["projects"])
        self.assertEqual(list(restored["mcpServers"]), ["one", "two"])

    def test_a_config_that_cannot_be_replaced(self):
        original = self.config.read_bytes()
        code = ("import errno, os, sys; sys.path.insert(0, sys.argv[1]); import mcp_hub as h; real = os.replace\n"
                "def no(a, b):\n"
                "    if b != os.path.realpath(h.CLAUDE_JSON): return real(a, b)\n"
                "    raise OSError(getattr(errno, sys.argv[2]), 'no', b)\n"
                "h.os.replace = no; h.time.sleep = lambda s: None; sys.exit(h.move(['one'], True))")
        for name, written in (("EACCES", False), ("EBUSY", True)):
            with self.subTest(error=name):
                r = subprocess.run([PY, "-c", code, self.path(".claude", "scripts"), name], stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, cwd=self.root, env=self.hub_env, timeout=60)
                self.assertNotIn(b"Traceback", r.stdout)
                self.assertEqual(r.returncode == 0, written, r.stdout)
                self.assertEqual(self.config.read_bytes() != original, written)
                self.assertEqual([p for p in Path(self.home).rglob("*.tmp-hub-*")], [])
        self.assertEqual(self.hub("restore", "--apply")[0], 0)
        self.assertEqual(self.config.read_bytes(), original)

    def test_backups_in_the_same_second(self):
        original = self.config.read_bytes()
        code = ("import sys; sys.path.insert(0, sys.argv[1]); import mcp_hub as h; "
                "h.time.strftime = lambda fmt: '.bak-hub-fixed'; "
                "sys.exit(h.move(['one'], True) or h.restore([], True))")
        subprocess.check_output([PY, "-c", code, self.path(".claude", "scripts")],
                                cwd=self.root, env=self.hub_env, timeout=60)
        backups = list(Path(self.home).glob(".claude.json.bak-hub-*"))
        self.assertEqual(len(backups), 2)
        self.assertIn(original, [p.read_bytes() for p in backups])

    def test_invalid_config_refuses_move_and_restore(self):
        self.assertEqual(self.hub("move", "one", "--apply")[0], 0)
        for args in (("move", "--port", "9001"), ("restore",)):
            with self.subTest(args=args):
                self.config.write_bytes(b"{")
                before = self.snapshot()
                rc, out = self.hub(*args, "--apply")
                self.assertNotEqual(rc, 0)
                self.assertIn(".claude.json", out)
                self.assertNotIn("Traceback", out)
                self.assertEqual(self.snapshot(), before)

    def test_partial_restore_then_rest(self):
        original = self.config.read_bytes()
        self.assertEqual(self.hub("move", "one", "two", "--apply")[0], 0)
        self.assertEqual(self.hub("restore", "one", "--apply")[0], 0)
        self.assertEqual(set(self.get(".claude.json")["mcpServers"]), {"one", "hub"})
        self.assertEqual(self.hub("restore", "--apply")[0], 0)
        self.assertEqual(self.config.read_bytes(), original)

    def serve(self, body):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass
        srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return str(srv.server_address[1])

    def test_move_on_another_port_and_restore(self):
        original = self.config.read_bytes()
        rc, out = self.hub("move", "one", "--port", "18999", "--apply")
        self.assertEqual(rc, 0, out)
        cj = self.get(".claude.json")
        self.assertEqual(cj["mcpServers"]["hub"]["url"], "http://127.0.0.1:18999/mcp/sse")
        self.assertNotIn("one", cj["mcpServers"])
        self.assertIn("one", self.get(".config", "mcp", "servers.json")["mcpServers"])
        self.assertEqual(self.hub("move", "two", "--apply")[0], 0)       # a later move keeps the port
        self.assertIn(":18999/", self.get(".claude.json")["mcpServers"]["hub"]["url"])
        self.assertEqual(self.hub("restore", "--apply")[0], 0)
        self.assertEqual(self.get(".claude.json"),
                         {"mcpServers": {"one": {"command": "x"}, "two": {"command": "y"}}, "keep": 1})
        self.assertEqual(self.config.read_bytes(), original)

    def test_move_says_restart_only_when_our_own_proxy_runs(self):
        foreign = self.serve(b'{"backends_configured": 3}')      # a proxy, but not started from our folder
        self.assertEqual(self.hub("move", "one", "--port", foreign, "--apply")[0], 0)
        rc, out = self.hub("move", "--port", "18998", "--apply")
        self.assertEqual(rc, 0, out)
        self.assertIn("`mcp_hub.py start`", out)
        code = ("import sys; sys.path.insert(0, sys.argv[1]); import mcp_hub; mcp_hub.proxy_pids = lambda: [7]; "
                "sys.exit(mcp_hub.main(['move', '--port', '18997', '--apply']))")
        r = subprocess.run([PY, "-c", code, self.path(".claude", "scripts")], cwd=self.root, capture_output=True,
                           env=dict(self.env(), HOME=self.home, USERPROFILE=self.home), timeout=60)
        self.assertIn(b"`mcp_hub.py restart`", r.stdout, r.stderr)

    def test_port_used_by_another_program_is_not_taken_for_the_proxy(self):
        port = self.serve(b"<html>I am a media server</html>")
        self.assertEqual(self.hub("move", "one", "--port", port, "--apply")[0], 0)
        self.assertFalse(json.loads(self.hub("status")[1])["running"])
        rc, out = self.hub("start")
        self.assertEqual(rc, 1)
        self.assertIn("used by another program", out)
        self.assertIn("--port", out)

    def start_with_fake_clock(self, answers_after, alive=True, ours=True):
        """`start` with a stand-in proxy process that answers after so many (pretended) seconds."""
        code = """if 1:
            import subprocess, sys, time
            sys.path.insert(0, sys.argv[1])
            import mcp_hub
            after, alive, ours = float(sys.argv[2]), sys.argv[3] == "True", sys.argv[4] == "True"
            class Clock:
                now = 0.0
                strftime = staticmethod(time.strftime)
                def time(self): return self.now
                def sleep(self, s): self.now += s
            class Child:
                returncode = None if alive else 3
                def __init__(self, *a, **k): print("CHILD STARTED")
                def poll(self): return self.returncode
            clock = mcp_hub.time = Clock()
            mcp_hub.subprocess = type("S", (), dict(Popen=Child, DEVNULL=subprocess.DEVNULL))
            mcp_hub.BIN = sys.executable
            mcp_hub.LOGFILE = sys.argv[5]
            mcp_hub.proxy_pids = lambda: [] if ours else [1] if alive else ([1] if clock.now < 1 else [])
            mcp_hub.probe = lambda: ("proxy", {"backends_configured": 0}) if clock.now >= after else ("free", None)
            sys.exit(mcp_hub.start())
        """
        r = subprocess.run([PY, "-c", code, self.path(".claude", "scripts"), str(answers_after), str(alive),
                            str(ours), os.path.join(self.home, "serve.log")], cwd=self.root,
                           env=dict(self.env(), HOME=self.home, USERPROFILE=self.home), capture_output=True, timeout=60)
        self.assertEqual(r.stderr, b"")
        return r.returncode, r.stdout.decode("utf-8", "replace")

    def test_first_start_waits_for_the_library_download(self):
        rc, out = self.start_with_fake_clock(198)
        self.assertEqual(rc, 0, out)
        self.assertIn("downloads a library", out)
        self.assertIn("proxy started", out)
        rc, out = self.start_with_fake_clock(198, ours=False)      # `start` again while the first one still loads
        self.assertEqual(rc, 0, out)
        self.assertNotIn("CHILD STARTED", out)
        rc, out = self.start_with_fake_clock(2)                    # the normal case stays quiet
        self.assertEqual(rc, 0, out)
        self.assertNotIn("downloads", out)

    def test_start_reports_a_proxy_that_stopped_or_never_answers(self):
        for ours in (True, False):
            rc, out = self.start_with_fake_clock(10 ** 6, alive=False, ours=ours)
            self.assertEqual(rc, 1, out)
            self.assertIn("stopped before it answered", out)
        rc, out = self.start_with_fake_clock(10 ** 6)
        self.assertEqual(rc, 1, out)
        self.assertIn("still running", out)

    def test_stop_does_not_claim_a_proxy_that_is_still_there(self):
        code = """if 1:
            import os, subprocess, sys
            sys.path.insert(0, sys.argv[1])
            import mcp_hub
            attempts = []
            def end(*a, **k): attempts.append(1)
            mcp_hub.time = type("T", (), dict(sleep=staticmethod(lambda s: None)))
            mcp_hub.os.kill = end
            mcp_hub.subprocess = type("S", (), dict(run=staticmethod(end)))
            mcp_hub.start = lambda: print("START") or 0
            mcp_hub.proxy_pids = lambda: [7] if len(attempts) < int(sys.argv[2]) else []
            sys.exit(mcp_hub.main([sys.argv[3]]))
        """
        for needed, cmd, want, text in ((2, "stop", 0, "proxy stopped"), (99, "stop", 1, "still running"),
                                        (99, "restart", 1, "still running"), (2, "restart", 0, "START")):
            r = subprocess.run([PY, "-c", code, self.path(".claude", "scripts"), str(needed), cmd], cwd=self.root,
                               env=dict(self.env(), HOME=self.home, USERPROFILE=self.home),
                               capture_output=True, timeout=60)
            out = (r.stdout + r.stderr).decode("utf-8", "replace")
            self.assertEqual(r.returncode, want, out)
            self.assertIn(text, out)
            self.assertEqual("START" in out, text == "START", out)

    def test_every_place_it_touches_is_listed_for_the_user(self):
        for f in (".claude/scripts/mcp_hub.py", ".claude/modules.json", "README.md", "README.tr.md",
                  ".claude/modules/mcp-hub/skills/mcp-hub/SKILL.md"):
            with open(os.path.join(REPO, f), encoding="utf-8") as fh:
                text = fh.read()
            for place in ("~/.claude.json", "~/.config/mcp", "~/.mcp-proxy", "~/.chrondb"):
                self.assertIn(place, text, f)

    def test_doctor_wants_a_running_proxy_only_when_a_server_is_behind_it(self):
        env = dict(self.env(), HOME=self.home, USERPROFILE=self.home, APPDATA=self.home)

        def line():
            r = self.run_script("doctor.py", ["--json"], env=env)
            return next(c for c in json.loads(r.stdout.decode("utf-8")) if c["check"] == "mcp hub running")
        with socket.socket() as s:      # a port nobody listens on
            s.bind(("127.0.0.1", 0))
            port = str(s.getsockname()[1])
        self.assertEqual(self.hub("move", "one", "--port", port, "--apply")[0], 0)
        self.assertEqual(line()["status"], "warn")
        self.assertEqual(self.hub("restore", "--apply")[0], 0)
        self.assertEqual(line(), {"check": "mcp hub running", "status": "ok",
                                  "detail": "not needed: no server is behind the hub"})

    def test_server_moved_while_the_proxy_runs_asks_for_a_restart(self):
        port = self.serve(b'{"status": "ok", "backends_configured": 1}')
        self.assertEqual(self.hub("move", "one", "--port", port, "--apply")[0], 0)
        self.assertEqual(self.hub("start")[0], 0)
        out = self.hub("move", "two", "--apply")[1]
        self.assertIn("restart", out)
        rc, out = self.hub("start")
        self.assertEqual(rc, 1)
        self.assertIn("another MCP proxy", out)       # nothing runs from this home, so it is not ours
        self.assertTrue(json.loads(self.hub("status")[1])["needs_restart"])


class TestNumberedLayout(Base):
    modules = "lesson-areas"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        r = cls.run_script("setup.py", ["init", "--layout", "numbered"])
        assert r.returncode == 0, r.stdout + r.stderr

    def test_numbered_folders_exist(self):
        for name in ("100-Command-Center", "300-Projects", "500-Knowledge", "900-Archive"):
            self.assertTrue(os.path.exists(self.path("notes", name, "README.md")), name)

    def test_area_index_injected_once_per_session(self):
        self.write("memory/lessons/areas.json", json.dumps({"areas": {
            "hardware": {"extensions": [".kicad_pcb"], "path_pattern": "datasheet"}}}))
        self.write("memory/lessons/INDEX-hardware.md", "# Hardware\n- [Read the stackup](x.md) — never assume it\n")
        payload = {"session_id": SID, "tool_name": "Read",
                   "tool_input": {"file_path": "C:\\work\\board\\main.kicad_pcb"}}
        out, _ = self.hook("area_lessons.py", payload=payload)
        self.assertIn("never assume it", out["additionalContext"])
        out, _ = self.hook("area_lessons.py", payload=payload)
        self.assertEqual(out, {})
        out, _ = self.hook("area_lessons.py", payload={"session_id": SID, "tool_name": "Read",
                                                        "tool_input": {"file_path": "C:/notes/todo.md"}})
        self.assertEqual(out, {})


class TestContextFill(Base):
    def transcript(self, tokens, sid, extra=None):
        p = self.path("log", "t.jsonl")
        rows = [{"type": "user", "sessionId": sid, "message": {"content": extra or "hi"}},
                {"type": "assistant", "sessionId": sid,
                 "message": {"usage": {"input_tokens": 10, "cache_read_input_tokens": tokens}}}]
        self.write("log/t.jsonl", "\n".join(json.dumps(r) for r in rows) + "\n")
        return p

    def stop(self, path, sid=SID, active=False):
        r = self.run_script("context_fill.py", payload={"session_id": sid, "transcript_path": path,
                                                        "stop_hook_active": active})
        out = r.stdout.decode("utf-8").strip()
        return json.loads(out) if out else {}

    def test_reminds_once_past_threshold_then_after_repeat(self):
        sid = "ctx-1"
        p = self.transcript(120000, sid)
        self.assertEqual(self.stop(p, sid), {})
        p = self.transcript(210000, sid)
        self.assertEqual(self.stop(p, sid).get("decision"), "block")
        self.assertEqual(self.stop(p, sid), {})            # same size: no second reminder
        self.assertEqual(self.stop(p, sid, active=True), {})

    def test_opt_out_message(self):
        p = self.transcript(300000, "ctx-2", extra="quick one [no-save]")
        self.assertEqual(self.stop(p, "ctx-2"), {})
        p = self.transcript(300000, "ctx-3")
        self.assertEqual(self.stop(p, "ctx-3").get("decision"), "block")


if __name__ == "__main__":
    unittest.main(verbosity=1)
