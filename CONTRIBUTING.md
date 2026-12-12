# How changes get made (agents and humans)

Every change to the bot goes through a branch and a pull request. Nothing is committed straight to
`main` any more. The bot that plays the real game account runs from the main working directory
(`<live-checkout>`, the "live checkout"), so that directory must only
ever change by a reviewed merge.

## Who does what
- **Author agent** (software-dev): works in a worktree, commits, pushes the branch, opens the PR.
  Never runs the bot, `adb` or `kingshot.py`, never touches the game or the emulator, never edits the
  live checkout.
- **Reviewer** (software-orchestrator): must be a different agent from the author. Reviews and posts
  the verdict. Never merges, never pushes, never edits files, never runs the bot.
- **Coordinating session** (the conversation with the user): the only one that merges, deploys and
  restarts the bot, and the only one that talks to the user about holds.

## 1. Work on a branch, in its own worktree
- One branch per change: `feature/<short-name>`, `fix/<short-name>` or `docs/<short-name>`.
- Never edit files in the live checkout and never switch its branch. Use a separate worktree:
  `git worktree add ..\kingshot-worktrees\<name> -b <branch> main`
  (agents launched with worktree isolation get one automatically).
- Run tests with the shared virtualenv from inside the worktree:
  `<live-checkout>\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider`
  Run only targeted test files locally. Do NOT run the full suite on the User's PC while the bot is live: it
  stalls the emulator. The full suite runs on GitHub Actions (`.github/workflows/tests.yml`, check name
  `tests`) for every pull request and every push to `main`.

## 2. Commit
- Small, clear commits. End every commit message with the attribution lines the session gives you
  (a `Co-Authored-By:` line and a `Claude-Session:` line); do not invent or hard-code them.
- Never commit private data (see section 6) or any image. Never commit `captures/`, `logs/`, `screenshots/`, `user_screenshots/`, `state.json`, `.venv/`,
  lock files, the STOP / NO_RECONNECT files, or file-sync conflict copies (`.gitignore` covers them).

## 3. Open a pull request
- Push the branch and open a PR against `main` with the template (`gh pr create --base main`).
- Fill in: what changed and why, how it was tested, **what is not verified on the real game**, and the
  **Safety impact** section.

## 4. Review (required, by a different agent)
The reviewer must:
1. Read the diff (`gh pr diff`) and the files around it.
2. **CI has no images and skips about 500 image-based tests**, so a parser, screen or vision change is only
   gated if the author ran the affected files on a machine that has the fixtures with `KSBOT_REQUIRE_FIXTURES=1`
   (section 6) and the PR says so. The reviewer must check that statement and run those files the same way.
   Run the relevant tests locally (targeted files only, never the full suite on the User's PC), and verify
   the required full-suite gate: the GitHub Actions `tests` check must have passed on the PR's exact head
   commit. Use `gh pr checks <n>` and/or `gh run list --branch <branch> --workflow tests.yml`, and confirm
   the run's `headSha` equals the PR head (`gh pr view <n> --json headRefOid`). A passing run on an older
   commit does not count; any new push needs a new passing run on the new head.
3. Check the safety rules explicitly and say so in the review:
   - no new way to tap Finish, Speedups, Stop, Buy, the red cancel button, gem or price buttons;
   - no coordinate-only taps; every tap still goes through `TapGate`;
   - no loosened allowlist, deny rule, gem check or budget (a gem-check exemption or margin change
     counts as a loosening and must be called out);
   - dry-run still the default (it lives in the code: the bot only taps with the `--live` flag, there is
     no config switch); tasks that have never run on the real game stay off in `config.yml` until the user approves switching them on;
   - any process-closing code can only target the identified bot instance (see "Emulator recovery"): no
     widening of what may be closed, no kills by image name, no `adb kill-server`. A widening counts as a
     loosened safety rule.
4. Post the verdict as a PR review comment that starts with exactly one of
   `ORCHESTRATOR VERDICT: APPROVED` or `ORCHESTRATOR VERDICT: CHANGES REQUESTED`, followed by the lines
   `Reviewed commit: <full head sha>` and `Safety rules loosened: NONE` (or the list), the tests that were
   run, and any suggestions. Then set the label `orchestrator-approved` (or `needs-changes`).
   GitHub does not let the account that opened a PR approve it, so the comment and the label are the
   approval.
5. **An approval covers the commit that was reviewed.** A label without a verdict comment whose
   `Reviewed commit:` equals the current head is not an approval. Any push after the verdict needs a fresh review
   and label. The author removes the `orchestrator-approved` label with every new push, and the merge
   checks that the verdict's `Reviewed commit:` equals the PR's current head (branch protection is not
   available on this plan, so this is a written rule).

## 5. Merge and deploy (coordinating session only)
There is no staging environment: the independent review is the gate (the User, 2026-12-09). Merge and
deploy without asking when ALL hold: the latest verdict is APPROVED for the current head commit, the
label is set, the GitHub Actions `tests` check passed on the PR's exact head commit (section 4 step 2),
and the review says `Safety rules loosened: NONE`.

**The merge still waits for the user** when ANY of these is true:
- a safety rule was loosened (allowlist, deny rule, gem check, budget, what emulator recovery may close);
- the PR switches on a task that was off or has never run on the real game.

Note: `supervisor.py` always starts the bot with `--live`, so every restart is live (there is no
dry-run restart). Record how the bot and supervisor are currently running before you stop them.

> **ONE-TIME DEPLOY STEP FOR THE PRIVACY-CLEANUP PR (images leave git). DO NOT SKIP.**
> The pull that brings in this change makes git DELETE every image under `tests/fixtures`, `ksbot/templates`
> and `templates/` from the live checkout, and the bot cannot run without `ksbot/templates/*.png`.
> 1. Stop first: create `STOP`, wait until the bot and the supervisor have exited (deploy step 2). Never pull while the bot runs.
> 2. BEFORE the pull, back up the images. The script is not in the live checkout yet, so take it from `origin`:
>    `git fetch origin`, then `git show origin/main:tools/preserve_assets.py > <backup-dir>-script.py`, then
>    `python <backup-dir>-script.py backup <backup-dir> --repo <live-checkout>` (`<backup-dir>` is outside the repo).
>    It covers `tests/fixtures`, `ksbot/templates`, `templates/` and `private/`; it only copies and never deletes.
>    (`private/` is git-ignored, so the pull does not touch it; it is in the backup anyway.)
> 3. `git pull --ff-only` (deploy step 3).
> 4. AFTER the pull and BEFORE starting the supervisor, restore: `python tools/preserve_assets.py restore <backup-dir>`.
> 5. Check that `ksbot/templates` has its six images again, and that `local.yml` exists (copy `local.example.yml`;
>    without it no notification is sent). Only then delete `STOP` and start the supervisor.

Deploy order (never pull into the live checkout while the bot is running):
1. `gh pr merge <n> --squash --delete-branch`
2. Create the `STOP` file and wait until the bot and supervisor have exited. The bot checks for `STOP`
   between actions and while sleeping, so it normally exits within a minute. If either is still running
   after 5 minutes, stop and tell the user. Never kill processes and never delete lock files (the emulator
   recovery exception below is for the bot's own code only, not for people or agents).
   Record first whether the bot is paused (`PAUSED` exists; this includes a timed "I'm playing" pause):
   a paused supervisor does not exit on `STOP`, so if it is paused, stop and tell the user. Do not press Restart: it ends the pause and starts the bot.
3. In the live checkout: `git pull --ff-only`. If it fails, stop and tell the user; never reset or force.
4. Delete the `STOP` file, then start `supervisor.py` with the same flags as before. If `PAUSED` exists,
   the bot stays stopped: press Start on the page (or write `start` to `CONTROL`) only if the bot was
   running before the deploy. A playing pause that has run out by then ends by itself and the bot starts.
5. Watch the first cycle and report to the user, including anything the PR listed under
   "Not verified on the real game".

## Nothing runs unmanaged

Every process, server or background job has exactly one owner, and nothing is left running by hand.

- The **supervisor** (`supervisor.py`) owns the bot and the status page. On start it stops any
  `status_server.py` it does not own (a hand-started or leftover copy would keep serving old code),
  starts its own, and starts it again if it dies. It stops the page when it exits.
- So **restart = stop the supervisor, wait for it to exit, start the supervisor.** Do not start the bot or
  the status page directly, and do not restart the status page on its own. One restart picks up all new code.
- The status page has **Stop / Start / Restart everything** buttons. They only write a `CONTROL` file;
  the supervisor does the work (Stop keeps the supervisor and page up and writes `PAUSED`; Restart relaunches
  the whole stack). Restarting by hand with a STOP file still works.
  `PAUSED` survives a supervisor restart or a reboot: a supervisor started while it exists brings up the page
  but no bot until Start (or Restart) is pressed. A Stop pressed while no supervisor was running is honoured
  at the next start.
- **"I'm playing"** (status page button with a minutes field, or `play 90` in `CONTROL`; plain `play` is 60
  minutes, the most is 240) is a Stop with an expiry: the supervisor stops the bot (no taps at all) and
  `PAUSED` records the resume time. The supervisor starts the bot again then, whether or not the page is up,
  and a new supervisor does the same. `resume` (the page's "Resume now") or Start ends it early; Stop turns it
  into an ordinary indefinite Stop; `resume` does nothing on an ordinary Stop. A playing `PAUSED` that is
  unreadable or more than 240 minutes ahead counts as expired, so it cannot keep the bot down for good.
  Emulator recovery stays off while `PAUSED` exists, a playing pause included. A `STOP` file that is not the supervisor's own holds the resume back (logged once) until it is removed.
- Anything started for a quick look (a preview server, a test run in the background, a worktree) is
  stopped or removed in the same task, and the process list is checked at the end: exactly one supervisor,
  one bot and one status page, no conflict-copy files in the project folder.
- If something has to be started outside the supervisor, say so in the pull request and say how it will
  be brought under the supervisor.

## Emulator recovery (approved exception)
the User, 2026-12-09: the bot itself (`ksbot/recovery.py`, using `ksbot/emulator.py`) may close and reopen
BlueStacks, only its own instance. It is switched on (`recovery.enabled: true` in `config.yml`) once an
independent review approves. This is the one narrow exception to "never kill processes".

The bot's instance is `Pie64_2`, window title set in `local.yml` (`recovery.window_title`), ADB `127.0.0.1:5575`.

**What it may close**
- Only that instance's `HD-Player.exe` process, identified by several agreeing signals: it listens on ADB
  port 5575, its image is `HD-Player.exe`, its window carries that configured title, and it does not listen on
  another instance's port. If identification is ambiguous, the bot refuses and raises a red flag.
- Never the other instance (`Pie64`, port 5555: another account), BlueStacks
  services, the multi-instance manager or the shared HD-Adb server (no `adb kill-server`).
- Never anything selected by image name alone, and never a process tree.
- It terminates that exact PID straight away and never asks the window to close: that only opens
  BlueStacks' "Close <instance>" confirmation window, and the bot never clicks or touches a dialog. The
  process can take minutes to exit; the bot waits up to 5 minutes.

**When it acts**
- Gentlest first: reconnect ADB, then force-stop and relaunch the game through adb, then restart the
  instance. Relaunching the game never taps outside `TapGate`.
- One quiet preventive restart a day, at a configured time.
- Cooldown and per-day limits; after those it stops trying and shows a red flag on the status page.
- Once the instance is gone it is started again, even if closing it reported an error. `STOP` or `PAUSED`
  ends the wait for it to close; if it has already gone by then it is still started.
- A BlueStacks found not running is started at the next cycle or bot start, whatever the cooldown, restart
  limits or their flags say, up to `max_emulator_launches_per_day` (3). So to keep it closed, press Stop
  first. Like a restart, this is held back while `NO_RECONNECT` exists or after a recent disconnect,
  because starting it logs the account in.
- A window with nothing yet listening on port 5575 (still booting) is waited for, not flagged.
- A terminated player can release its port and window before it exits, so its PID is saved before it is
  terminated. While that PID is still `HD-Player.exe` nothing is started or restarted, so a second player is
  never launched on top of it. After 15 minutes the record is dropped (Windows may have reused the PID).
- Never while `STOP` or `PAUSED` exists. Recovery state is persisted, so restarts cannot make it loop.

**What does not change**
- People and agents still never kill processes by hand, never start the bot by hand and never delete lock
  files.
- Agents never test recovery against the real emulator; tests use fakes only.
- Any change that widens what the bot may close needs the User's explicit approval again.

## Rollback
If a live run fails after a merge: create `STOP` first, tell the user, then revert through a PR
(`git revert` on a branch, reviewed like any other change). After a rollback the bot stays stopped
until the user agrees to a restart, because every restart is live. Then deploy as above.

## Watchdog
`watchdog.py` is run every 5 minutes (and at logon) by the Windows scheduled task "Kingshot watchdog" (`tools/install_watchdog.ps1`). It starts the supervisor only if it is not running, never while `STOP` exists, and at most 3 times an hour. It is how a dead supervisor comes back; it is not a second way to run the bot, so do not start the bot by hand.

The one `STOP` it removes is the supervisor's own temporary one (its text is `control.OWN_STOP_TEXT`), left by a supervisor that died while stopping its bot, and only when no supervisor is running and the file is at least 5 minutes old. A `STOP` that the User or an agent creates is never removed.

The supervisor writes `logs/supervisor.heartbeat` each loop. If it is stale (15 minutes) on two watchdog runs in a row, the watchdog logs it and sends one message; it never kills the supervisor. Watchdog failures are logged to `logs/watchdog.log`.

Silent-stop evidence (observe only, `docs/INCIDENT_2026-12-07.md`): the bot rewrites `bot.heartbeat` (pid, time, phase) in the local lock folder at most every 30 seconds, while asleep as well as while working. The status page shows a red flag when a supervisor is running, the bot is not paused and that heartbeat is older than 20 minutes; with two consecutive stale watchdog runs the watchdog logs it and sends one message (once per hang), and never kills anything. No heartbeat file means no flag. The supervisor appends to `logs/supervisor.log` (start with parent process names, bot start and exit, an `ending:` line on every exit), and before starting a supervisor the watchdog logs one line to `logs/watchdog.log` with the last heartbeats, the last bot log time, STOP / PAUSED, and whether the previous supervisor ended cleanly or was a "silent stop".

Watchdog visibility and alerts (`ksbot/watchdog_state.py`, `ksbot/alerts.py`). The status page reads `logs/watchdog.json` (the list of start times the watchdog writes; no other state) and shows when the watchdog last started the supervisor and how many starts fell in the last hour. It turns RED at 2 or more starts within the last hour (a second death in an hour is a restart loop, not a one-off); at 3 (`MAX_STARTS_PER_HOUR`) the text also says the watchdog has hit its limit and will not start the supervisor again this hour. A missing or corrupt file shows nothing. When the watchdog finds the supervisor down and starts it, it logs and then sends one short message (the same `notify:` settings of `local.yml` as the supervisor's reports; `ksbot/alerts.py` is the one place that sends). When the hourly limit stops it from starting the supervisor, it sends one message saying the stack is down and will stay down for now. Each kind is sent at most once per 60 minutes; the record is `watchdog.alert.json` in the local lock folder of the checkout (`ksbot.lock.lock_dir`, outside the synced project folder). Every alert and every one held back is logged to `logs/watchdog.log` first. If the record cannot be read or written the alert is held back (it never spams), and the supervisor is started regardless.

The task runs at priority 4 (normal), because the supervisor, bot and status page inherit it; the Task Scheduler default (7) made the status page several times slower. After pulling a change to `tools/install_watchdog.ps1` (including the one that added the priority), the user re-runs the script once to re-register the task; agents do not run it. Until then `supervisor.py` raises its own priority to normal at startup.

## 6. Private data and images stay out of the repo
This repository is public. Never commit: email addresses, hostnames or ssh aliases, IP addresses, account /
player / alliance names or IDs, server or kingdom numbers, map coordinates, local user paths, or any
image or screenshot (not even redacted). Use placeholders (`<status-page-host>`, `<notify-ssh-host>`,
`<player-name>`, `<alliance-tag>`, `<live-checkout>`).

- Machine-specific settings (notification ssh host and command, status page address, paths) go in the
  untracked `local.yml` (see `local.example.yml`). Without it the supervisor sends no notifications.
- Private terms to block (player name, alliance, IDs, host aliases...) go in the untracked
  `private_denylist.txt`, one per line. `tests/test_no_private_data.py` fails on any tracked image, private
  IP, email address or denylisted term.
- Fixtures and templates live outside the repo, in `<private-fixtures-location>` (for example a private
  fixtures repository cloned into `tests/fixtures`; the User decides). `.gitignore` ignores every image
  extension. To add a fixture: save the native 720x1280 capture into `tests/fixtures`, add it to the tables in
  `tests/test_training_screens.py` / `tests/test_hand_dismiss.py` as before, store it in the private location,
  and commit only the test code. Tests skip with a clear reason when an image is absent
  (`require_fixture` in `tests/conftest.py`; every `cv2.imread` of a fixture or template does the same).
- **`KSBOT_REQUIRE_FIXTURES=1` (opt-in).** It turns every missing-fixture skip into a failure: `require_fixture`,
  every `cv2.imread` of a fixture or template (including `private/`), and the loops over `glob("*.png")`
  (`fixture_glob` in `tests/conftest.py`). `tests/test_fixture_manifest.py` also checks that every fixture named
  in the regression tables exists. **Any change to a parser, screen or vision code must be run, targeted files
  only, on a machine with the fixtures and this flag set, and the PR must say which files and the result**,
  because CI skips the image tests. With the flag set and the images absent the run fails by design.
- `tools/preserve_assets.py backup|restore <dir>` copies all fixture and template images to / from a folder
  outside the repo (copy only, never deletes).
