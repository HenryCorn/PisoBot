# Pull-based auto-deployment on the Pi

One root-installed stdlib Python controller, one JSON configuration per app,
and five-minute systemd timers. Only outbound requests are used: public GitHub
HTTPS, or a private repo over SSH with a root-only read-only deploy key and a
pinned `known_hosts`. No runner, inbound ports or GitHub-held production
credentials. The controller does not update itself: install reviewed copies
separately. Configured apps: `pisobot.conf` and `flightwatch.conf`.

## Per-app configuration

| Key | Meaning |
| --- | --- |
| `ci_gate` (`ci_workflow`, `ci_job`) | Require the SHA's successful push run/job. `false`: the sandboxed suite is the only gate (it is always mandatory). |
| `repo_url`, `git_ssh_key`, `git_known_hosts` | HTTPS `https://github.com/<repo>.git`, or SSH `git@github.com:<repo>.git` with a key and known_hosts under `/etc/autodeploy`. Git runs with `GIT_SSH_COMMAND=ssh -F /dev/null -i KEY -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes ...`; the key is never read or printed by the controller. |
| `install_mode` (`lock_files`, `require_hashes`, `only_binary`) | `lock`: requires every configured lock file (`lock_files`, else `[lock_file]`) to exist and installs with `--no-deps` plus `--require-hashes` (`require_hashes: true` by default; PisoBot also sets `only_binary: true` for `--only-binary=:all:`). `lock-or-pyproject` (needs `app_install`, `require_hashes: false`): a shared dependency venv `venvs/deps-<sha256>` from `lock_file` if present, else static `[project].dependencies` plus `pyproject_extras` and the build backend; reused while those inputs (and Python version/arch) are unchanged. Each `app_install` release gets its own `venvs/<sha>` with `pip install --no-deps --force-reinstall --no-index` of the app, layered on the deps venv via a `.pth`, and `pip check`. `requirements`: unpinned `.txt` manifests for local/rehearsal fixtures. |
| `python_min` | Refuse to build/deploy on an older `/usr/bin/python3`. |
| `test_command`, `test_env`, `state_env` | Sandboxed suite; `{python}` is the candidate venv. `test_env` must not carry service-runtime settings. |
| `health_type` | `journal` (`health_message`/`health_failure`) or `http`: GET a loopback `health_url`, optional bearer token from one key (`health_token_key`) of a root-0600 file, matched exactly against `health_expect`, stable for `health_stable_seconds`. |
| `backup_hook` | Installed root-owned argv run with the service stopped, or `null`. |
| `restart_after` | Services restarted after a successful switch. A failure alerts; it never rolls the app back. |
| `test_timeout`, `build_timeout` | Bounds for sandbox phases (fall back to `command_timeout`). |
| `alert_env_file`, `alert_token_key`, `alert_chat_key` | Telegram alert credentials (only those keys are parsed). |

## Transaction

`deploy.py run` acquires the app's maintenance lock (PisoBot uses the existing
`/run/lock/pisobot-maintenance.lock`). It recovers any interrupted build or
switch before polling. It skips the current or failed SHA, checks the exact
SHA's successful `Tests` **push** run and `unittest` job, fetches the branch
into a bare cache, checks ancestry, and creates a detached real Git worktree
at `/opt/<app>/releases/<sha>`.

Unchanged requirements reuse the selected venv. Otherwise a venv is built at
its permanent `/opt/<app>/venvs/<sha>` path, installing all configured manifests
and running `pip check` (`lock-or-pyproject` apps: see the table above). Venvs
are built with `umask 022` and are never relocated or installed into live.
Builds/tests run in transient systemd units as a separate unprivileged account,
with `env -i`, isolated HOME/TMP/state, inaccessible real state/environment,
and writable scratch copies rather than writable releases. Tests additionally
have private networking. Build processes are stopped before artifacts are
root-owned and sealed (directories 0755, readable files, executable scripts).
An interrupted build record fences leftover transient units on the next run.
Every argument handed to `systemd-run` has `$` escaped as `$$`: systemd expands
`${VAR}` in transient `ExecStart` arguments, which once emptied the build
script's `${#requirements[@]}` so venv builds silently installed nothing.

Each phase writes `/opt/<app>/deploy-logs/<sha>-<phase>.log` (`deps`, `build`,
`install`, `test`, `backup`), truncated per run and bounded to its first 256 KiB
and last 1 MiB. It ends with `==== AUTODEPLOY <phase> <outcome> in N s ====`
and a filtered summary (failures, tracebacks, `Ran N tests`, `OK`/`FAILED`),
which is also the error/alert text. A phase stopped by its timeout says so.
PisoBot's suite runs with `-W ignore::ResourceWarning` and no `STORAGE`
override: `STORAGE=local` changed import-time config and caused the Pi 4's
sandbox-only failures.
After isolated tests and a final branch/preflight check, the controller:

1. Durably journals the previous release/venv **before stopping** the service.
2. Stops it and requires inactive/failed with `MainPID=0`.
3. Runs the installed backup hook under the same outer lock.
4. Atomically replaces `current` and `runtime-venv` separately, with the journal
   covering the interval between replacements.
5. Starts the service; requires the same PID/invocation, an unchanged restart
   counter, healthy journal/HTTP status, and `health_stable_seconds` of
   continuous stability. The old process is fully stopped before the new start.
6. Commits by removing the journal, alerts the owner, restarts `restart_after`
   units, and retains three releases, preferring successfully deployed
   releases. Referenced venvs and dependency venvs are kept; others are pruned.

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

`backup_hook` is the migration kit's `/opt/pisobot/migration/backup-for-deploy.sh`
(installed by `pi-provision.sh`). The controller runs it only after stopping the
watcher, under the maintenance lock, passing the previous release and venv as
`AUTODEPLOY_CURRENT`/`AUTODEPLOY_VENV` and the configured
`AUTODEPLOY_STATE_DIR`/`AUTODEPLOY_ENV_FILE`. It reads the owner's private
`/etc/pisobot/backup.env`, runs `vps-export.sh --quiesced` and publishes the
ciphertext through the same `backup-offbox.sh`/receiver flow as the nightly
backup (see `../pi5-move.md` step 5). A failed hook aborts the deployment and
restarts the previous release. Both backup paths force the system Python for the
stdlib migration helpers: root must not execute an application venv's package
startup hooks. The nightly `pisobot-backup.service` uses `current`/`runtime-venv`
via provisioning's `00-release-layout.conf` drop-in.

Every auto-deployable release must remain state-compatible with its predecessor,
including after a partial live cycle. Review schema/state changes manually;
disable the timer for incompatible migrations. Portal outages can cause the
30-minute health gate, and even the old-code rollback gate, to fail.

## Owner installation (not performed by this task)

First reconcile/merge the approved production lineage into `main`, enforce
reviewed PRs/current Tests checks/no force pushes, audit old schedulers, and
verify the Pi cutover/off-box backup. Keep the VPS fenced. Approve workflow
and deployment-code changes deliberately. Review this branch before installing.

PisoBot has one installation path, in `../pi5-move.md`:

1. **Provision** (step 2): `pi-provision.sh --release <approved-sha>` creates
   `pisobot`/`pisobot-build`, installs the kit, this controller
   (`/opt/autodeploy`, `/etc/autodeploy/pisobot.conf`, template units, the
   watcher's `autodeploy.conf` drop-in) and runs
   `deploy.py bootstrap --sha <approved-sha>`. The release is built and tested in
   the sandbox before `current`/`runtime-venv` exist; the service is not started.
2. **Import** state (steps 3-4); the watcher goes live after
   `autodeploy-recover@pisobot` has run.
3. **Deployer** activation (step 6): `deploy.py ... verify`, a controlled change
   and `rollback`, a real owner alert, an external dead-man monitor, and a health
   timeout chosen from observed cycles.
4. **Timer**, last:

```sh
sudo systemctl start autodeploy@pisobot.service
sudo systemctl enable --now autodeploy@pisobot.timer
```

On the Pi 5 (microSD), a PisoBot build plus sandboxed suite took about 4.5
minutes (648 tests in about 250 s) and FlightWatch about 80 s (176 tests in 53 s);
commands default to 30-minute bounds and the polling unit to four hours. Alert delivery failures
are logged without tokens/URLs, fail the polling oneshot without undoing a
healthy deployment, and are queued for the next run; Pi/network failure can
prevent all alerts.

Template units are app-agnostic; install another reviewed JSON file under
`/etc/autodeploy/<name>.conf`, use a different build user/state/lock/service and
installed backup hook, and point that app's service at its own pointers.

### FlightWatch (fresh install with `bootstrap`)

FlightWatch is private: create a read-only GitHub deploy key on the Pi and pin
GitHub's host keys (`known_hosts.github`, checked against
`https://api.github.com/meta`). `bootstrap --sha <approved>` fetches, builds,
tests and creates `releases/<sha>`, `current` and `runtime-venv`, but never
starts the service; it requires the service to be stopped and its state
directory to exist. Its drop-in points `flightwatch.service` at
`/opt/flightwatch/runtime-venv` and requires `autodeploy-recover@flightwatch`.
Anything else that imports FlightWatch (Hermes' fwmcp/pisomcp) must use
`/opt/flightwatch/runtime-venv` too and is restarted via `restart_after`.
HTTP health requires `blocked_until == null`, so a rate-limited FlightWatch
fails the gate and rolls back. Exact commands are in the autodeploy3 report.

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
There is no pre-deployer layout to revert to on the Pi 5; roll back between
retained releases. Never automatically restore a backup over newer application
state.

## Tests and isolated Pi rehearsal

```sh
python -m unittest discover -s tests
python -m unittest discover -s deploy/pi/autodeploy
python -m unittest discover -s deploy/pi   # kit suite; needs age
bash -n deploy/pi/pi-provision.sh deploy/pi/backup-for-deploy.sh
```

`rehearse_pi.py` requires Linux root, network (pip downloads tiny packages)
and `openssh-server`, and refuses pre-existing fixtures. Copy only the code into
a fresh `/tmp` directory, then run `sudo python3 rehearse_pi.py` there. It
creates **only** `/opt/autodeploy-test` and `autodeploy-fake-*` units, mocks
GitHub/Telegram, and removes its owned fixture/units. Never run it against a
production config. Two fake apps:

- PisoBot-style: CI-gated local repo, real sandboxed builds/tests, journal
  health, rollback, boot recovery, retention.
- FlightWatch-style: private repo served by a throwaway loopback `sshd` with a
  throwaway deploy key and pinned known_hosts, no CI gate, `bootstrap`,
  pyproject then lock dependency venvs, bearer-token HTTP health,
  `blocked_until` rollback, and a failing `restart_after` dependent.
