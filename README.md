# assistant-os

[![CI](https://github.com/ozkanerbatuhan/assistant-os/actions/workflows/ci.yml/badge.svg)](https://github.com/ozkanerbatuhan/assistant-os/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.8+](https://img.shields.io/badge/python-3.8%2B-blue.svg)
![Dependencies: none](https://img.shields.io/badge/dependencies-stdlib%20only-brightgreen.svg)
[![Good first issues](https://img.shields.io/github/issues/ozkanerbatuhan/assistant-os/good%20first%20issue?label=good%20first%20issues&color=7057ff)](https://github.com/ozkanerbatuhan/assistant-os/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22)

A memory and self-correction system for [Claude Code](https://claude.com/claude-code).
Clone it into a folder, open Claude Code there, and that folder becomes an assistant that
remembers what happened last time and stops making the same mistake twice.

Türkçe: [README.tr.md](README.tr.md)

It is plain Markdown plus Python hooks. No server, no database, no dependencies beyond the
Python standard library. Everything lives in the one folder you install it in.

## What problem it solves

Claude Code starts every session with no memory. You re-explain the project, it repeats a
mistake you corrected last week, and work done in a session that ended abruptly is gone.

Writing rules into `CLAUDE.md` helps until the file is long enough that rules get skipped.
This system takes a different line: **an instruction is advice, a hook is certain.**

- What must be remembered is injected by hooks at session start, within a measured budget.
- What must not happen again is blocked by a guard before the command runs.
- Whether any of it works is measured weekly, from the system's own logs.

## Install

Requirements: Claude Code, Python 3.8+ and git on PATH. Windows, macOS, Linux. The commands below
say `python`; on macOS and most Linux systems type `python3`.

**Give this to Claude Code** (in any folder):

```text
Clone https://github.com/ozkanerbatuhan/assistant-os into a new folder called "brain" in my
home directory. Then tell me to open Claude Code inside that folder. Do not change anything
outside that folder.
```

Then open Claude Code **inside the new folder**. Its `CLAUDE.md` says the system is not installed
yet and starts the `setup` skill, which:

1. explains what the system does,
2. asks which optional modules you want, what to call the assistant, and your language,
3. installs: memory skeleton, the real `CLAUDE.md`, hooks, skills,
4. verifies by running each hook the way Claude Code runs it,
5. asks a few questions to write the first memory.

Close the session and open a new one. Hooks only load at session start. The first lines should
show `[Memory - Last Session]` and `[Machine] …`.

By hand, if you prefer:

```bash
git clone https://github.com/ozkanerbatuhan/assistant-os brain && cd brain
python .claude/scripts/setup.py init --assistant "Ada" --user "Sam" --language English \
    --modules project-cards,scorecard,decisions,inbox,weekly-review --detach
python .claude/scripts/doctor.py
```

Claude Code asks before every file edit, also when the assistant saves a note. To let it write to
`memory/` in this folder without asking, run `python .claude/scripts/setup.py allow-memory` (`off` undoes
it). Setup asks you about this; everything else keeps asking.

### It works only in that folder

Hooks are registered in `.claude/settings.local.json`, which Claude Code loads only when it is
opened in this folder. Nothing is written to `~/.claude`, to global settings or to other
projects. Other folders behave exactly as before.

One module is the exception and says so before acting: `mcp-hub` edits your global MCP
configuration (see below).

`--detach` renames the git remote `origin` to `upstream` and disables pushing to it, so your private
notes cannot be pushed to this public repository by accident. Add your own private remote if you want
backups or sync.

## What is in the folder

```
CLAUDE.md             who the assistant is, the memory protocol (generated at setup, then yours)
memory/
  Core.md             identity, who you are, priorities
  Last-Session.md     bridge: one section per session, newest on top
  Threads.md          ongoing story lines, each with a one-line Summary
  Rules.md            corrections that became standing rules
  Decisions.md        decisions, collected automatically; superseded ones struck through
  Journal.md          the few things that really mattered
  lessons/            one fact per file + INDEX.md
  archive/            overflow, verbatim, never searched
notes/                your knowledge and project notes, any structure
inbox/                raw capture
log/                  append-only records written by scripts
private/              git-ignored, never searched, never injected
.claude/              scripts, skills, module registry, tests
```

## Core (always on)

### Session bridge
At session start a hook injects the newest section of `Last-Session.md`, the Summary line of
every active thread (newest first), and `Rules.md`. Each part has its own hook because Claude
Code cuts a hook's injected context at 10,000 characters and, past that, replaces the whole
text with a file preview. Budgets are measured, and a thread that does not fit is listed by
title instead of disappearing.

### Interrupted sessions leave a trace
While working, the assistant records each finished piece with `work_log.py add` (one small
file per record, source-linked). After six messages without a record it is reminded. If the
session ends without being closed, an automatic section is built from those records and placed
at the top of `Last-Session.md`, labelled as automatic. Closing properly (`session-close` skill)
replaces it with a full section.

Long sessions are the ones most likely to be lost, so a Stop hook watches the context size from
the transcript tail: past 200k tokens, and again every +100k, the turn pauses once so the
assistant writes a record and an interim Last-Session line. Put `[no-save]` in a message to skip.

### Onboarding profile
Setup is a short interview, not a form: your name and how to be addressed, the assistant's name,
language and tone, what you do, what you are working on, your goals and machines, and a folder
layout (`flat`, or `numbered`: `100-Command-Center` … `900-Archive`). Answers go to the profile
(`onboarding.py`) and fill the "About" block of `memory/Core.md`. Skipped a question on day one?
Every session start reminds the assistant to ask for one or two missing fields at a natural
moment, until the profile is complete or you decline a field (`onboarding.py skip <field>`).

### Lessons and local recall
A lesson is one Markdown file: the fact, why (the incident), how to apply it. On every message a
local BM25 search (no model call, nothing leaves your machine) adds the few lessons and note
excerpts that match, at most once per session each. Thresholds were tuned on real messages so
small talk injects nothing. Lessons that contain a secret are never injected with their body.
Notes marked `visibility: private` and everything in `private/` are never searched.

### Verdicts: did the lesson help?
Every injection is logged. A lesson can get a verdict: `helped`, `irrelevant`, `misled`, or
`recurred` — the lesson was in memory and the mistake happened anyway. At session end an
automatic pass writes `helped` only when there is evidence (the lesson's name appears in what
the assistant wrote or ran). It never writes `irrelevant` automatically. `lesson_tracker.py
report` lists lessons that recur, mislead, never help, or could become a script.

### Guards
`.claude/guards.json` holds rules that run before and after tool calls:

| Guard | Action |
|---|---|
| Python writing a file from inside a shell heredoc, with backslash escapes | deny |
| `git commit` while staged lines look like a key, token or password | deny |
| `git push --force` | ask |
| `git reset --hard`, `git clean -f`, `git checkout -- …` | ask |
| recursive delete outside build/cache folders | ask |
| `git commit` with another `user.email` than your `git_email` | reminder |
| a commit without a work-log record | reminder |

A guard is a regex on the command or file path (or a small Python function) with an action:
`deny`, `ask` or `remind`. When a lesson gets a `recurred` verdict, the next step is to turn it
into a guard; that is the loop that makes mistakes stop. Every block is itself logged as a
recurrence, so you can see which habits persist. A guard never crashes a tool call: a broken
`guards.json` means no guards, not a blocked session.

### Machine manifest
`machine.py setup` probes which tools exist on this machine and writes
`.claude/machines/<name>.json`. Session start shows what this machine has and lacks, and what
your other machines have. Skills whose tool is missing are switched off on that machine. Hook
settings are generated from one definition file, so two machines never drift apart.

### Doctor and tests
`doctor.py` checks health by outside observation: it runs each hook with JSON on stdin and
inspects the real output. `test_system.py` installs the system in a temporary copy
and exercises it end to end. Background failures are written to a health file and shown at
the next session start instead of failing silently.

## Optional modules

Choose at setup; change later with `python .claude/scripts/setup.py enable|disable <module>`.

| Module | What it adds | Cost |
|---|---|---|
| `project-cards` | Register projects (paths, aliases, rules, lessons). Touch a project's file or name it and its card is injected once per session. | none |
| `scorecard` | Weekly outcome metrics: repeated mistakes, guard blocks, lesson hit rate, sessions that left nothing behind, health problems. Red lines appear at session start with what to do. | none |
| `decisions` | `**Decision:**` lines are collected; `· affects: [[Note]]` links a decision to notes, and a check lists linked notes that went stale. | none |
| `inbox` | Session start counts items in `inbox/`; a skill files each one and archives the original. | none |
| `weekly-review` | One guided maintenance pass: recurring lessons → guards, contradicting lessons, stale threads, old open items. | none |
| `daily-log` | A log entry per session in `log/daily/`. Optional model mode also compares the conversation with memory and leaves a suggestion for next time. | model mode uses a little Claude quota |
| `sync` | Pull at session start, commit and push at session end, to your private remote. Reports divergence; refuses to push to the public template. | needs a private git remote |
| `workers` | Long reading, counting, classifying and mechanical conversion go to free models through the [OpenCode](https://opencode.ai) CLI or any OpenAI-compatible endpoint. Claude plans, verifies, rates and writes. | text is sent to a third party; free tiers have limits |
| `mcp-hub` | Rarely used MCP servers move behind one local proxy ([avelino/mcp](https://github.com/avelino/mcp)) that starts them on first call and stops them when idle. | **changes global config**: `~/.claude.json`, `~/.config/mcp/`, `~/.mcp-proxy/`, `~/.chrondb/` (backed up, dry run by default, one command to undo) |
| `lesson-areas` | Field-specific lessons go to `memory/lessons/INDEX-<area>.md`; touching a matching file (extension or path pattern from `areas.json`) injects that index once per session, so `INDEX.md` stays short as lessons grow. | none |
| `brain-web` | Read-only local web view of memory, lessons, work log, scorecard and health. | opens `127.0.0.1:8787` |

### Sync between machines

Create an **empty private** repository, then in the folder:

```bash
python .claude/scripts/setup.py enable sync
git remote add origin <your private repository>
```

The next session end makes the first push. On another machine, clone that private repository, run
`python .claude/scripts/machine.py setup` in it once, and open Claude Code there: hooks are written per
machine and are not in git. When both machines changed the same lines, sync stops, leaves both versions
in place and tells you what to do; it never picks a side. Archives, media and other binary files, and
anything over 5 MB, are not synced: commit those by hand.

## Skills

| Skill | When |
|---|---|
| `setup` | first run; turning modules on or off |
| `session-close` | "close the session" — writes the bridge, refreshes thread summaries, gives lesson verdicts, archives overflow |
| `doctor` | something is off, after an update, on a new machine |
| `update` | a new version is available |
| `inbox-process`, `weekly-review`, `orchestrate`, `mcp-hub` | with their modules |

## Updating

Session start tells you when a newer version exists (a background check of one public file,
at most once a day, sending nothing about you). Then say "update", or:

```bash
python .claude/scripts/update.py check
python .claude/scripts/update.py apply
python .claude/scripts/update.py rollback    # if you want the previous version back
```

An update replaces system files (scripts, module skills, templates, tests), adds new guards
without touching yours, regenerates hooks and runs the tests. It never touches `memory/`,
`notes/`, `inbox/`, `log/`, `private/`, `CLAUDE.md` or your own skills. Every replaced file is
backed up first.

## Customising

- **Guards:** `.claude/guards.json`. Test one with
  `python .claude/scripts/guard.py test --tool Bash --command "…"`.
- **Git identity:** set `git_email` in `.claude/installed.json` (or `setup.py init --git-email`) and a
  commit from another address gets a warning that shows both. Without it nothing is checked.
- **Budgets and limits:** `.claude/installed.json` (`budgets`, `archive_limits`, `recall.stem`,
  `scorecard_targets`). The `doctor` skill lists them.
- **Your own hooks:** `.claude/hooks.local.json`, then `setup.py apply`.
- **Your own tools to probe:** `.claude/tools.json`.
- **Your own skills:** put them in `.claude/skills/`; updates leave them alone.

## Privacy

- No telemetry. The only network calls are the daily version check, `update.py apply`, and the
  modules that are network features by nature (`sync`, `workers`, `mcp-hub install`).
- Recall, guards, scorecard and logs are local.
- Secrets: a commit with a staged secret is blocked; work-log summaries and worker prompts that
  look like they contain one are refused; `private/` is git-ignored and never read automatically.
- `workers` sends the text you give it to a third party. The script refuses private notes and
  secrets; it cannot know a document belongs to your employer. You can.

## Uninstall

Delete `.claude/settings.local.json` and the hooks stop. Your notes are plain Markdown and stay
readable without the system. If you used `mcp-hub`: `python .claude/scripts/mcp_hub.py restore
--apply`, `autostart --remove --apply` and `stop` first.

## Limits, stated plainly

- Hooks of the same event run in parallel; with `sync`, a change made on another machine can
  arrive one session late.
- Recall is keyword search with stemming, not embeddings. It finds what shares words with your
  message. Chinese and Japanese are matched by pairs of characters, so a word of one
  character, or a Japanese word written only in hiragana, is not found.
- Scorecard measures are proxies counted from logs. They show where to look, not a verdict.
- The RAM measurement in `mcp_placement.py` is Windows-only for now.
- Free worker models hit rate limits and time out. The orchestration skill says what to do then.
- Tested on Windows 11. macOS and Linux code paths exist and the tests are platform-neutral, but
  they have had less use. Reports welcome.

## Contributing

Contributions are welcome, including ones written with AI tools. Start with
[CONTRIBUTING.md](CONTRIBUTING.md), then pick an issue labelled
[good first issue](https://github.com/ozkanerbatuhan/assistant-os/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22)
and say in a comment that you are taking it. Coding agents: read [AGENTS.md](AGENTS.md) first.

## Credits

The session bridge, work log and browser view began as adaptations from
[AvenoxBeyin](https://github.com/avenoxai/avenoxbeyin) (MIT), an Obsidian + Claude Code second
brain. If you want that shape, use it. This project went a different way: guards, lesson
verdicts and recurrence tracking, the scorecard, machine manifests, project cards and the MCP
hub. The hub drives [avelino/mcp](https://github.com/avelino/mcp) (MIT).

## License

MIT. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
