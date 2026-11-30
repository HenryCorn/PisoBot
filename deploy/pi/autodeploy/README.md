# Pull-based auto-deployment on the Pi

One root-installed stdlib Python controller, one JSON configuration per app,
and five-minute systemd timers. Only public GitHub HTTPS and outbound requests
are used. No runner, inbound ports or GitHub-held production credentials.
The controller does not update itself: install reviewed copies separately.

## Transaction

`deploy.py run` acquires the app's maintenance lock (PisoBot uses the existing
`/run/lock/pisobot-maintenance.lock`). It recovers any interrupted build or
switch before polling. It skips the current or failed SHA, checks the exact
SHA's successful `Tests` **push** run and `unittest` job, fetches the branch
into a bare cache, checks ancestry, and creates a detached real Git worktree
at `/opt/<app>/releases/<sha>`.

Unchanged requirements reuse the selected venv. Otherwise a venv is built at
its permanent `/opt/<app>/venvs/<sha>` path, installing all configured manifests
and running `pip check`. It is never relocated or installed into live.
Builds/tests run in transient systemd units as a separate unprivileged account,
with `env -i`, isolated HOME/TMP/state, inaccessible real state/environment,
and writable scratch copies rather than writable releases. Tests additionally
have private networking. Build processes are stopped before artifacts are
root-owned and sealed (directories 0755, readable files, executable scripts).
An interrupted build record fences leftover transient units on the next run.

After isolated tests and a final branch/preflight check, the controller:

1. Durably journals the previous release/venv **before stopping** the service.
2. Stops it and requires inactive/failed with `MainPID=0`.
3. Runs the installed backup hook under the same outer lock.
4. Atomically replaces `current` and `runtime-venv` separately, with the journal
   covering the interval between replacements.
5. Starts the service; requires the same PID/invocation, zero restarts, a fresh
   configured journal message, and two further seconds of stability.
6. Commits by removing the journal, alerts the owner, and retains three releases,
   preferring successfully deployed releases. Shared venvs remain referenced.

Failure stops the candidate, restores both old pointers and health-checks the
old service. Rollback health failure leaves it stopped with the journal intact.
A failed stop cannot guarantee fencing: pointers remain unchanged and the
failure is reported for immediate operator intervention. Failed SHAs are
suppressed until a newer SHA or explicit `retry`. State is **never restored**:
partial candidate cycles may already have updated it.

`autodeploy-recover@.service` is required/ordered by the watcher drop-in and
remains active after its once-per-boot run. This avoids nested-lock recovery
when the controller starts the watcher inside a transaction. On boot an
unfinished journal reverts both pointers while the watcher is inactive, then
permits old-code startup. Malformed state or recovery failures block startup.

## PisoBot backup and compatibility

The installed `pisobot-backup.sh` reads the owner's existing private
`/etc/pisobot/backup.env`. It passes the previous real worktree and venv as
`PISOBOT_APP_DIR`/`PISOBOT_VENV_DIR` to the installed migration kit, runs
`vps-export.sh --quiesced --archive ...` with Pi role, checks the checksum,
uploads ciphertext to the configured separate SSH host, downloads it again,
compares it, and runs `pi-import.sh --restore-test` before switching.
Neither helper reacquires the maintenance lock in these modes.
Ciphertext is retained under `/var/backups/pisobot/autodeploy`; manage that
retention separately under the existing off-box backup policy.

Until an off-box host exists, `PISOBOT_BACKUP_LOCAL_ONLY=1` (with no
`PISOBOT_BACKUP_TARGET`) keeps the encrypted, checksum-verified and
restore-tested archive on the Pi only, retaining the five newest. That guards
against a bad release, not against losing the SD card.

Required existing backup settings: `PISOBOT_EXPECT_HOST`, age recipients and
restore-test identity, SSH target and private remote directory. No secret
values are shipped here. The installed migration kit must include the reviewed
`sync-main` OpenRent environment support; update older copies using its runbook.
The deployment hook pins state/environment paths to the app configuration.
`pisobot-backup-autodeploy.conf` keeps ordinary nightly
backups pointing at the actually selected release rather than the old checkout.
Both backup paths force the system Python for the stdlib migration helpers:
root must not execute an application venv's package startup hooks.

Every auto-deployable release must remain state-compatible with its predecessor,
including after a partial live cycle. Review schema/state changes manually;
disable the timer for incompatible migrations. Portal outages can cause the
30-minute health gate, and even the old-code rollback gate, to fail.

## Owner installation (not performed by this task)

First reconcile/merge the approved production lineage into `main`, enforce
reviewed PRs/current Tests checks/no force pushes, audit old schedulers, and
verify the Pi cutover/off-box backup. Keep the VPS fenced. Approve workflow
and deployment-code changes deliberately. Review this branch before installing.

On the laptop, copy only this directory to `/tmp/pisobot-autodeploy-install`
on the Pi. The commands below assume those reviewed files are in that directory.
Do not copy application state or credentials into the repository.

```sh
scp -r deploy/pi/autodeploy dwight@raspicuatro.local:/tmp/pisobot-autodeploy-install
```

On the Pi, ensure Python 3.13 venv support, Git, coreutils, and Node (needed by
the offline PisoBot suite) are installed:

```sh
sudo apt-get update
sudo apt-get install python3-venv git nodejs
```

CI uses Node 24; the isolated verification below checks the Pi's installed
version too. Verify the original venv satisfies both approved requirements
manifests before reuse. SD-card rehearsals took about 14-36 minutes; individual
commands default to 30-minute bounds and the polling unit to four hours. Review these
bounds alongside the health timeout before unattended use.

Create a dedicated build account with no access to the service's state/config:

```sh
sudo useradd --system --user-group --home-dir /nonexistent --shell /usr/sbin/nologin pisobot-build
sudo install -d -o root -g root -m 755 /opt/autodeploy /etc/autodeploy /opt/pisobot/migration/autodeploy
sudo install -o root -g root -m 644 /tmp/pisobot-autodeploy-install/deploy.py /tmp/pisobot-autodeploy-install/ci_gate.py /opt/autodeploy/
sudo install -o root -g root -m 755 /tmp/pisobot-autodeploy-install/pisobot-backup.sh /tmp/pisobot-autodeploy-install/migrate-pisobot.sh /opt/pisobot/migration/autodeploy/
sudo install -o root -g root -m 644 /tmp/pisobot-autodeploy-install/pisobot.conf /etc/autodeploy/pisobot.conf
sudo install -o root -g root -m 644 /tmp/pisobot-autodeploy-install/autodeploy@.service /tmp/pisobot-autodeploy-install/autodeploy@.timer /tmp/pisobot-autodeploy-install/autodeploy-recover@.service /etc/systemd/system/
sudo /opt/pisobot/migration/autodeploy/migrate-pisobot.sh
sudo /usr/bin/python3 /opt/autodeploy/deploy.py --config /etc/autodeploy/pisobot.conf verify
sudo systemctl daemon-reload
sudo systemctl start autodeploy-recover@pisobot.service
```

If the build account already exists, inspect it instead of recreating/changing
it. The migration insists on clean approved `b8b3b38`, leaves `/opt/pisobot/app`
and `/opt/pisobot/venv` intact, creates baseline worktree/pointers, and does not
stop/restart the live service or touch its state. A correct partial migration
can be rerun. Verification is isolated and does not poll Telegram.

Install the drop-ins during one locked service restart:

```sh
sudo flock -n /run/lock/pisobot-maintenance.lock /bin/bash -euc '
  systemctl stop pisobot-watch.service
  test "$(systemctl show pisobot-watch.service -p MainPID --value)" = 0
  install -d -o root -g root -m 755 /etc/systemd/system/pisobot-watch.service.d /etc/systemd/system/pisobot-backup.service.d
  install -o root -g root -m 644 /tmp/pisobot-autodeploy-install/pisobot-watch-autodeploy.conf /etc/systemd/system/pisobot-watch.service.d/autodeploy.conf
  install -o root -g root -m 644 /tmp/pisobot-autodeploy-install/pisobot-backup-autodeploy.conf /etc/systemd/system/pisobot-backup.service.d/autodeploy.conf
  systemctl daemon-reload
  systemctl start pisobot-watch.service
'
```

Check a fresh cycle and unchanged restart count yourself. Run a controlled
approved main change and rollback, verify a real owner alert, choose the
health timeout from observed cycle duration, and configure an independent
external dead-man monitor (not the nightly backup's monitor). Alert delivery
failures are logged without tokens/URLs, fail the polling oneshot without
undoing a healthy deployment, and are queued for the next run; Pi/network
failure can prevent all alerts. Only then enable:

```sh
sudo systemctl start autodeploy@pisobot.service
sudo systemctl enable --now autodeploy@pisobot.timer
```

Template units are app-agnostic; install another reviewed JSON file under
`/etc/autodeploy/<name>.conf`, use a different build user/state/lock/service and
installed backup hook, and point that app's service at its own pointers.
PisoBot's scripts/drop-ins are intentionally app-specific.

## Owner rollback

First stop scheduling and any in-flight controller; recovery fences leftover
builds and reverts unfinished transactions. Then select an actually retained
SHA. Successful manual rollback marks the departed SHA failed so the timer
cannot immediately re-upgrade it:

```sh
sudo systemctl disable --now autodeploy@pisobot.timer
sudo systemctl stop autodeploy@pisobot.service
sudo /usr/bin/python3 /opt/autodeploy/deploy.py --config /etc/autodeploy/pisobot.conf recover
sudo /usr/bin/python3 /opt/autodeploy/deploy.py --config /etc/autodeploy/pisobot.conf rollback <retained-40-character-SHA>
```

Do not restart a failed/fenced service or delete a journal/lock without resolving
the cause. `retry` explicitly clears SHA suppression/backoff; it does not deploy.
To revert the *layout* to the untouched original approved checkout, keep the
timer/controller stopped and remove **only** these two new drop-ins under the
maintenance lock, reload systemd, then start/check the old service. Preserve
the existing Pi fencing and OpenRent drop-ins. Never automatically restore a
backup over newer application state.

## Tests and isolated Pi rehearsal

```sh
python -m unittest discover -s tests
python -m unittest discover -s deploy/pi/autodeploy
bash -n deploy/pi/autodeploy/migrate-pisobot.sh deploy/pi/autodeploy/pisobot-backup.sh
```

`rehearse_pi.py` requires Linux root and refuses pre-existing fixtures. Copy
only the code into a fresh `/tmp` directory, then run `sudo python3
rehearse_pi.py` there. It creates **only** `/opt/autodeploy-test` and
`autodeploy-fake-*` units, mocks GitHub/Telegram, uses a local dummy Git repo,
real sandboxed builds/tests, real journal health and boot recovery, and removes
its owned fixture/units. Never run the rehearsal against a production config.
