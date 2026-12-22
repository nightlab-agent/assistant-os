# Changelog

## Unreleased

- **Work log:** Recap reports invalid arguments without a traceback and interprets unzoned
  timestamps as local time in both arguments and stored records.
- **Guard, recursive delete:** `rm -r`, `rm -r -f`, `rm --recursive` and `find ... -delete` now ask
  too. Folders such as `dist` or `node_modules` pass only when every target is one of them.
  An update keeps your own guards, so on an existing install replace the `pattern` line of
  `recursive-delete` in `.claude/guards.json` with `"builtin": "recursive_delete",`.

## v0.2.2

- **Guard, secret scan:** `git commit -am` and `git add ... && git commit` in one command are now
  scanned too. Nothing is staged yet when the guard runs, so both used to pass.

## v0.2.1

- **Security, brain-web:** the page now refuses requests whose `Host` header is not `127.0.0.1` or
  `localhost`. Before this, a website you visited while the page was running could read it through
  DNS rebinding. Update if you use `brain_web.py`, then run `brain_web.py stop` and `open` again.

## v0.2.0

- **Onboarding:** setup is now a short interview — name, how to be addressed, assistant name,
  language, tone, role, current work, goals, machines. Answers live in the profile
  (`onboarding.py set|show|missing|skip`) and fill the "About" block of `memory/Core.md`.
  Until the profile is complete, every session start carries an `[Onboarding]` line that asks
  the assistant to collect one or two missing fields at a natural moment.
- **Folder layout:** `setup.py init --layout numbered` creates `notes/100-Command-Center` …
  `notes/900-Archive` with a README each. `flat` (default) keeps `notes/` free-form.
- **Context-fill reminder (core):** a Stop hook reads the context size from the transcript tail;
  past 200k tokens and every +100k after, the turn pauses once to write a work-log record and an
  interim Last-Session line. `[no-save]` in a message skips it.
- **New module `lesson-areas`:** field-specific lesson indexes (`memory/lessons/INDEX-<area>.md`,
  defined in `areas.json`) are injected once per session when a tool touches a matching file.
  Existing installs: `setup.py enable lesson-areas`, then create `memory/lessons/areas.json`.
- 42 end-to-end tests.

## v0.1.0

First public version.

- **Core:** session bridge, thread summaries, rules, lessons with local BM25 recall, lesson
  verdicts and recurrence tracking, tool guards (`guards.json`), work log, automatic handover
  note, machine manifest, doctor, self-update with backup and rollback.
- **Modules:** project-cards, scorecard, decisions, daily-log, sync, inbox, weekly-review,
  workers (OpenCode / OpenAI-compatible), mcp-hub (avelino/mcp), brain-web.
- **Skills:** setup, update, session-close, doctor, inbox-process, weekly-review, orchestrate,
  mcp-hub.
- 35 end-to-end tests; hooks are exercised with JSON on stdin in a temporary install.
