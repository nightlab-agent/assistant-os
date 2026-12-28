# Changelog

## Unreleased

- **MCP hub:** Undo restores disabled servers and, without intervening edits, the exact original config.
  `move` refuses when you already have a server of your own named `hub`.
- **Guard, git identity:** with `git_email` set in `.claude/installed.json` (or `setup.py init --git-email`),
  a `git commit` in a repository with another `user.email` gets a warning that shows both addresses. It
  does not block. Without `git_email` nothing changes.
- **Web view:** hide private memory notes and lessons and show how many private lessons are hidden.
- **Doctor:** warns about broken wikilinks in memory in its text report.
- **Work log:** use `recap --project NAME` to filter by project before applying the record limit.
- **Daily log:** compaction and session end update the same session entry. Sessions that cross midnight
  stay on their start date, and a failed model refresh keeps the previous summary.
- **Guard, force push and discarded work:** `git push origin +main`, `git push -uf`, `git checkout .`,
  `git checkout -f`, `git switch --discard-changes`, `git clean --force`, `git stash drop` and
  `git branch -D` now ask too. On an existing install, copy the `pattern` lines of `force-push` and
  `discard-work` from `.claude/templates/root/.claude/guards.json` into `.claude/guards.json`.
- **Brain-web:** `brain_web.py stop` ends a process only when the web view answers with the token from its state
  file. After a restart or a crash, the saved process id could belong to another program, and `stop` ended that one.
  `open` no longer takes another program on the port for the web view. A server started before this update has
  no token: run `stop` before you update, or end it by hand. `open` also no longer gives up on a computer that
  is slow to look up the name of 127.0.0.1.
- **Recall, Chinese and Japanese:** questions in these languages now find their lessons and notes. The text is
  matched by pairs of characters. The search index is built again by itself after the update.

## v0.2.5

- **Session close:** a session closed with a shell command no longer gets an "ended without being closed"
  note on top of its own section, and the setup session is no longer counted as one that left no memory.
- **Setup** checks the installation with `doctor.py` (seconds) instead of the test suite (over four silent
  minutes on a busy Windows laptop).
- **Fewer permission questions:** setup asks whether the assistant may save to `memory/` without a question
  each time (`setup.py allow-memory`, `allow-memory off`). Nothing changes unless you say yes.
- **MCP hub:** `move --port` says "start" and not "restart" when the proxy on the old port is not ours.
- **Guard, recursive delete:** `rm -r`, `rm -r -f`, `rm --recursive` and `find ... -delete` now ask
  too. Folders such as `dist` or `node_modules` pass only when every target is one of them.
  An update keeps your own guards, so on an existing install replace the `pattern` line of
  `recursive-delete` in `.claude/guards.json` with `"builtin": "recursive_delete",`.

## v0.2.4

- **MCP hub:** the first `start` downloads a library before the proxy answers; `start` now waits for it and
  says so instead of failing after 10 seconds. A proxy that stops at once is reported right away.
  `stop` no longer says "stopped" while the proxy is still there: on Linux it ignored the polite signal.
  The list of places the module touches now includes `~/.chrondb/`.
- **Doctor:** no longer asks for a running hub when no server is behind it, for example after `restore`.
- **After a compaction** the session gets its own last five work records back, so finished work is not redone.
- **Heredoc guard:** fewer false alarms. It reads only the text Python runs, and leaves raw strings,
  comments and `cat > file` alone.
- **Windows:** update, `brain_web.py stop` and the MCP measurement no longer flash console windows; a test
  keeps it that way.

## v0.2.3

- **Work log:** Recap reports invalid arguments without a traceback and interprets unzoned
  timestamps as local time in both arguments and stored records.
- **Security, setup `--detach`:** a plain `git push` could still reach the public template, because git
  moves the branch's tracking along with a renamed remote. Pushing to `upstream` is now disabled. The
  update repairs folders that were detached earlier. Update if you used `--detach` or `sync`.
- **Sync:** the documented setup (`git remote add origin <url>`) never pushed; it now does. When two
  machines changed the same lines, sync no longer leaves conflict markers in notes or commits them, and
  one skipped file no longer holds back the rest.
- **Daily log:** one file per machine and day (`YYYY-MM-DD-<machine>.md`), so two machines do not conflict.
- **Update:** an update that was interrupted half way can be rolled back; a rollback keeps guards you
  wrote after the update; applying the version you already have changes nothing.
- **Setup:** an installed skill you edited is kept in `.claude/.state/skills-<timestamp>/` before it is
  replaced. `status` tells when this machine has no hooks yet.
- **Onboarding:** changing a name or the language later also updates `CLAUDE.md` and `Core.md`.
- **MCP hub:** `move --port N`, `stop` and `restart`. `start` tells another program on the port from the
  proxy, and says when a server moved later needs a restart.
- **Secret check:** recognises more token formats (Stripe, Hugging Face, npm, Groq, xAI, Replicate, Docker
  Hub, Supabase, Google OAuth, NVIDIA, `Bearer ...`, Azure account keys).
- **Workers:** the message names the missing piece: no key file, empty key file, broken `workers.json`,
  missing `--file`.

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
