---
name: setup
description: Install or reconfigure assistant-os in this folder. Run on the first session in a fresh clone (CLAUDE.md says "not installed yet"), or when the user says "set up", "install", "onboarding", "turn on / turn off a module", "what modules are there", "reconfigure". Introduces the system, runs a short onboarding interview (name, how to address them, assistant name, tone, what they do, folder layout), installs the chosen modules, verifies with real hook calls.
---

# Setup

Everything stays inside this folder. Never write to `~/.claude` or other projects (the `mcp-hub`
module is the single, announced exception). Use `python` on Windows and `python3` elsewhere
(below: `PY`). Speak the user's language from the first message on.

## 1. Check the ground
```
PY --version                         # 3.8+
git --version
PY .claude/scripts/setup.py status   # JSON: installed?, modules, missing tools
```
If Python is missing, stop and tell the user how to install it. If `installed` is true but
`hooks_on_this_machine` is false, this is a clone of their own repository on another machine: run
`PY .claude/scripts/machine.py setup`, ask them to open a new session, and stop. If `installed` is
already true, skip to step 6 (reconfigure); if only the profile is incomplete, do step 3 and stop.

## 2. Introduce yourself and the system (short)
In about ten lines, in their language:
- What it is: Claude Code that **remembers** across sessions and **stops repeating mistakes**.
- How: hooks inject the last-session bridge, thread summaries, rules and relevant lessons;
  guards block known mistakes before they run; a work log and scorecard measure outcomes.
- **The folders** — show the tree and one line each: `memory/` (my memory: Core, Last-Session,
  Threads, Rules, Journal, lessons), `notes/` (your knowledge and projects), `inbox/` (raw
  capture), `log/` (records scripts write), `private/` (never searched, never injected).
- Everything is plain Markdown in this folder; they can read and edit all of it.
- Core is always on; list each optional module from `status` with its one-line `summary`.
  Mention `missing_tools` and `touches_outside_folder` where present.
Full descriptions are in `README.md`; do not paste the README.

## 3. Onboarding interview
Ask as a conversation, two or three questions per message, not a form. Save every answer as soon
as you have it: `PY .claude/scripts/onboarding.py set key="value" ...` (before `init` has run,
keep the answers and save them right after step 4).

1. **Who** — `user_name` (their name), `address_as` (how to address them).
2. **Me** — `assistant_name` (what I am called; offer a couple of ideas, default "Assistant"),
   `language`, `tone` (short and direct / detailed / playful / formal...).
3. **Their world** — ask them to introduce themselves: `role` (job, field, company),
   `current_work` (what they are on right now), `goals` (what matters most in the next months),
   `devices` (which machines, which is main), optionally `tools` and `boundaries`.
   If they have a CV, a website or a project README, offer to read it instead of asking.
4. **Folder layout** — `flat` (organise `notes/` freely) or `numbered` (`notes/100-Command-Center`,
   `200-Goals`, `300-Projects`, `500-Knowledge`, `600-Arsenal`, `700-Body`, `800-Mind`,
   `900-Archive`; sensitive material always goes to `private/`). Recommend `numbered` for
   someone who wants the full "second brain".
5. **Modules** — AskUserQuestion, multi-select. Recommend for a first install: `project-cards`,
   `scorecard`, `decisions`, `inbox`, `weekly-review`, `lesson-areas`. Offer `workers`,
   `mcp-hub`, `sync`, `daily-log`, `brain-web` with their cost stated (external tool, touches
   files outside the folder, needs a private remote, uses Claude quota, opens a local port).
6. **Detach from the public repo?** — recommended yes: renames git remote `origin` to
   `upstream` and disables pushing to it, so private notes cannot reach the public template.

Anything they do not want to answer now is fine: leave it. **Missing required fields are
reminded at every session start** until filled; a field they refuse outright →
`onboarding.py skip <key>`.

## 4. Install
```
PY .claude/scripts/setup.py init --assistant "<name>" --user "<name>" --language "<lang>" \
     --layout flat|numbered --modules a,b,c [--detach]
PY .claude/scripts/onboarding.py set address_as="..." tone="..." role="..." ...
PY .claude/scripts/onboarding.py show        # "missing" should be empty or what they skipped
```
`init` creates `memory/` from templates (existing files are never overwritten), the chosen
`notes/` layout, the real `CLAUDE.md`, `.claude/hooks.json` and `.claude/settings.local.json`,
copies the skills of the enabled modules, and probes this machine's tools.

Then, per module the user picked:
- `workers` and OpenCode is missing → tell them how to install it (https://opencode.ai), then
  `PY .claude/scripts/machine.py setup`.
- `mcp-hub` → open the `mcp-hub` skill and follow it (it shows what it will change first).
- `sync` → ask for the URL of an **empty private** repository: `git remote add origin <url>`. Never the
  public one. Check that `git config user.name` and `user.email` are set; without them git cannot commit.

If the user arrived with a setup brief from their team (a pasted onboarding prompt or a file it
points to), follow it after this step: it may add skills, MCP servers or a shared-brain connection.
Those additions go where the brief says; this skill's folder-only rule covers assistant-os itself.

## 5. Verify — in the caller's conditions, not by trusting the installer
```
PY .claude/tests/test_system.py              # all green
PY .claude/scripts/machine.py check          # "machine: healthy"
echo {} | PY .claude/scripts/hook.py start   # JSON with additionalContext
PY .claude/scripts/guard.py test --tool Bash --command "git push --force origin main"   # "ask"
```
If any of these fails, show the output and fix it before saying setup is done.

## 6. Reconfigure (already installed)
```
PY .claude/scripts/setup.py enable <module> [...]
PY .claude/scripts/setup.py disable <module> [...]
PY .claude/scripts/onboarding.py set key="value"     # identity changes regenerate CLAUDE.md
```
Disabling keeps all notes and logs; it only removes the hooks and the module's skills.

## 7. First memory
- The profile already fills the "About" block of `memory/Core.md`. Add anything richer they told
  you under "More about".
- Add one real thread to `memory/Threads.md` for each piece of ongoing work they named, with a
  `> **Summary (date):**` line.
- Write a `memory/Last-Session.md` section for this setup session.

## 8. Hand over
Say plainly: **hooks start working in the next session — close this one and open Claude Code
again in this folder.** The first lines of the new session should show `[Memory - Last Session]`
and `[Machine] …` (and `[Onboarding]` while the profile is incomplete). Mention: `doctor` skill
for health, `update` skill for new versions (a session-start line announces them).
