# Kingshot bot (ksbot): rules for Claude

Read this first. Details live in the files named below; this file holds the standing rules.

## What this is
`ksbot` automates the Kingshot mobile game through ADB on BlueStacks (720x1280): RapidOCR reads the
screen, tasks (construction, tech research, troop training and promotion, auto-join, infirmary) act
through one safety chokepoint (`TapGate`), a policy engine runs in shadow mode. The goal is that the
bot completes the daily goals and collects rewards so the User stops babysitting the account and can
add more accounts. Plan and task list: `TASKS.md` (tick a box when its PR is merged and running).
Design: `PLAN.md`, `HANDOVER.md`, and the "KingShot Bot: Updated Development Plan" doc.

## Hard rules (never break these)
- **Never spend gems.** Never tap Finish, Speedups, Buy, Stop, the red cancel button, or any gem or
  price button. Every tap goes through `TapGate` (allowlist, gem guard, budget); no coordinate-only
  taps; never loosen the allowlist, deny rules, gem check or budget without the User's say-so.
- **The bot plays the real account.** It starts live (`supervisor.py` always uses `--live`), so every
  restart is live. A task that has never run on the real game stays off in `config.yml` until the User
  approves switching it on.
- **Nothing private or identifying is ever committed** (this repository is public): no email addresses,
  hostnames or ssh aliases, IP addresses, account / player / alliance names or IDs, server or kingdom
  numbers, map coordinates, local user paths, and **no images or screenshots at all**. Machine-specific values
  live in the untracked `local.yml` (template: `local.example.yml`); use placeholders such as
  `<status-page-host>`, `<notify-ssh-host>`, `<player-name>`, `<alliance-tag>` and `<live-checkout>` in docs.
  `tests/test_no_private_data.py` enforces this (and reads the untracked `private_denylist.txt`).
- **Merge and deploy without asking once review and tests pass** (the User, 2026-12-09: there is no
  staging environment, so the independent orchestrator review is the gate). Needs an APPROVED verdict from
  an agent that did not write the change, for the current head, with the GitHub Actions `tests` check passed
  on that head. Then
  merge, deploy and report. The exceptions that still wait for the User are in `CONTRIBUTING.md` section 5.
- **Report faithfully.** Say what was verified on the real game and what was not. If tests fail, say so.
  Do not state a cause or severity you have not checked against the logs or a screenshot.

## How development is done
- **Use the `software-orchestrator` agent for development work.** Give it the task; it splits the work,
  briefs `software-dev` agents (in parallel where independent), then independently checks the result
  (git diff, tests, review) and sends fixes back. Do not hand-write code in the coordinating session
  except trivial edits to docs or `TASKS.md`.
- The pull request's **review verdict must come from a different agent than the author** (a fresh
  `software-orchestrator` run that did not write the change). Verdict format, safety checklist and the
  `orchestrator-approved` label: `CONTRIBUTING.md` section 4.
- One branch and one worktree per feature (`../kingshot-wt-<name>`), never edit or switch branches in the
  live checkout (`<live-checkout>`, which the running bot reads). Remove the
  worktree and branch once the PR is merged or abandoned. A PR is only "ready" once it exists on GitHub:
  give the User the URL.
- Commits end with the attribution lines the session provides. Never commit `captures/`, `logs/`,
  `screenshots/`, `user_screenshots/`, `state.json`, `.venv/`, lock files, STOP / NO_RECONNECT files.
- Tests: locally run only targeted files: `.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider <file>`
  (from a worktree use the live checkout's `.venv`). **Never run the full suite on the User's PC while the bot
  is live** (it stalls the emulator). The full suite runs on GitHub Actions (the `tests` check); it must pass
  on the PR's exact head commit (`gh pr checks <n>`; the run's headSha must equal the PR head), and every new
  push needs a new passing run.
  Setting CPU affinity on the `.venv` launcher process does not help: the real interpreter it spawns does not inherit it.
- A new screen parser or fix needs a regression test on a real capture (`tests/fixtures/*_native.png`; add
  new native fixtures to the tables in `tests/test_training_screens.py` and `tests/test_hand_dismiss.py`).
  Images are never tracked: fixtures and the bot's templates live in `<private-fixtures-location>` and are
  copied into `tests/fixtures`, `ksbot/templates` and `templates/` (all git-ignored). Tests skip when an image
  is absent. Any parser, screen or vision change must be run (targeted files) on a machine with the fixtures
  and `KSBOT_REQUIRE_FIXTURES=1`, and the PR must say so: CI skips about 500 image tests. `CONTRIBUTING.md` section 6.
- Placeholders: `<live-checkout>` is the main checkout on the bot PC (its path is in `local.yml`);
  `<status-page-host>` is that PC's LAN address.
## Running the bot: nothing runs unmanaged
- The **supervisor** (`supervisor.py`) owns the bot and the status page (http://<status-page-host>:8765/, open
  on the LAN, no auth, by the User's choice). The scheduled task "Kingshot watchdog" restarts a dead
  supervisor (`watchdog.py`; never while `STOP` exists).
- **Restart** = the status page's Restart button, or write `restart` to the `CONTROL` file
  (`ksbot.control.request`). Never start the bot or `status_server.py` by hand, never kill processes, never
  delete lock files. Deploy order and rollback: `CONTRIBUTING.md` section 5.
- **One exception** (the User, 2026-12-09): the bot's own emulator recovery may close and reopen its BlueStacks
  instance (`Pie64_2`, window title set in `local.yml` `recovery.window_title`, ADB 5575), never anything else. It does not extend to agents or people,
  and widening it needs the User's approval again. Limits: `CONTRIBUTING.md`, "Emulator recovery".
- Anything started for a quick look (preview server, background test run, worktree) is stopped or removed in
  the same task. At the end: exactly one supervisor, one bot, one status page, no `*conflicted*` files.

## Working with the User
- Plain, concise summaries: what changed, what is verified, what is not. No jargon dumps.
- Order of work: keep it running by itself, then troops, then daily goals and rewards, then the foundation
  uplift (policy enforcement, double-read numbers, events, advisor), then a second account.
- A game-imposed wait (for example a building blocked by a prerequisite) is not a failure and must not show
  as one on the status page.
- Windows: Git Bash has no `grep` (use the Grep tool); source files are CRLF, so edit with
  `newline=''` and keep line endings; use `.venv/Scripts/python.exe`.
