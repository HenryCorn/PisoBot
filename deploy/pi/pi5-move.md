# Move PisoBot from raspicuatro to raspicinco

**Owner/BOSS only for production commands.** `raspicuatro` is the live Pi 4
and its SD card is fragile. `raspicinco` is the Pi 5 (Raspberry Pi OS Lite
64-bit trixie). Leave the VPS fenced. Do not mount/format any new device on the
Pi 4, reboot it as part of this move, or run two watchers or Telegram pollers.
The backups here cover PisoBot only.

Run the shell blocks in order in Bash on the named host, with `set -euo
pipefail`. Never source or display `pisobot.env`. For administration from the
laptop use `ssh -n -o BatchMode=yes -o StrictHostKeyChecking=yes dwight@HOST
'COMMAND'`; SSH without a command is reserved for a physical console/manual
owner session. Pin each Pi's Ed25519 host key on the laptop using its
console-verified public key, especially after reflashing. Stop on any hostname,
host key, guard, status, or verification mismatch. Open a new block only after
the previous one succeeds.

Order on the Pi 5: **provision** (step 2; installs the kit and controller and
bootstraps the approved release into `/opt/pisobot/releases/<sha>` with
`current`/`runtime-venv`) → **import** (steps 3-4) → off-box backup (step 5)
→ **deployer** activation (step 6) → **timer** (last line of step 6).

## 1. Verify and stage the exact source release

**Pi 4, read-only:**

```sh
test "$(hostname -s)" = raspicuatro
test "$(uname -m)" = aarch64
systemctl show pisobot-watch.service -p ActiveState -p MainPID -p UnitFileState -p WorkingDirectory -p DropInPaths
APP4="$(systemctl show pisobot-watch.service -p WorkingDirectory --value)"
case "$APP4" in
  /opt/pisobot/app) VENV4=/opt/pisobot/venv ;;
  /opt/pisobot/current) VENV4=/opt/pisobot/runtime-venv ;;
  *) printf 'Unexpected source layout\n' >&2; exit 1 ;;
esac
sudo -n git -C "$APP4" rev-parse HEAD
sudo -n git --no-optional-locks -C "$APP4" status --porcelain --untracked-files=all
sudo -n test ! -e "$APP4/.env"
sudo -n test ! -L "$APP4/.env"
```

Require an active, enabled watcher and a clean checkout without an app-local
`.env`. Record the full verified SHA as `SHA` on each host. At writing, the
expected source SHA was `b8b3b38116353ddf2163140782afa3775f006094`. Do not
substitute `2a87b81` or the kit SHA: imports compare the exact commit, not tree
equivalence. If the reported revision differs, explicitly review it before
proceeding.

The source commit predates the hash-pinned `requirements*.lock` files, so the
Pi 5 cannot bootstrap it (provisioning requires a locked release). Bootstrap the
Pi 5 at the approved **locked** commit on `main` (`RELEASE`, which must descend
from `SHA`) and import with `--allow-newer-release`: the import then accepts
the snapshot when the installed release strictly descends from the snapshot
commit, refuses unrelated or older releases, and logs the accepted pair.
Review the state compatibility between `SHA` and `RELEASE` first (state files,
SQLite schemas and JSON keys); for `b8b3b38` → `4c64c2c` no persisted format
changed. Never deploy to the Pi 4 to make the commits match. Check space on both Pis with `df -h / /run`; the export needs
more than twice the state size plus 16 MiB in scratch. If `/run` is too small,
use a separate root-owned mode-700 disk scratch path with `PISOBOT_TMP_DIR`
and privately clean residual plaintext after a crash. Do not use the Pi 4 USB
stick.

**Laptop:** review and pin the commit of this kit (`KIT_SHA`); use that commit
when preparing the owner handoff, not a moving branch. Only transfer reviewed
tracked files here, not development artifacts, state or configuration:

```sh
cd /Users/quique/repo/PisoBot-pi5move
KIT_SHA="$(git rev-parse HEAD)"
STAGE="$(mktemp -d)"
git archive --format=tar --output="$STAGE/pisobot-pi5-kit.tar" "$KIT_SHA" deploy/pi
scp -B -o BatchMode=yes -o StrictHostKeyChecking=yes "$STAGE/pisobot-pi5-kit.tar" \
  dwight@raspicinco.local:
# Do this second copy only in the approved Pi 4 maintenance window.
scp -B -o BatchMode=yes -o StrictHostKeyChecking=yes "$STAGE/pisobot-pi5-kit.tar" \
  dwight@raspicuatro.local:
rm -- "$STAGE/pisobot-pi5-kit.tar"
rmdir -- "$STAGE"
```

On each Pi, create a new staging directory (stop if it already exists).
Copy/install only the reviewed kit to a root-owned directory. The `/opt`
path on the Pi 4 is new kit tooling, not a replacement application or venv.

```sh
test "$(uname -m)" = aarch64
sudo -n install -d -m 755 /opt/pisobot
sudo -n mkdir -m 755 /opt/pisobot/pi5-kit
sudo -n tar -xf /home/dwight/pisobot-pi5-kit.tar --no-same-owner --strip-components=2 \
  -C /opt/pisobot/pi5-kit
rm -- /home/dwight/pisobot-pi5-kit.tar
KIT=/opt/pisobot/pi5-kit
```

## 2. Provision the Pi 5 and exchange public keys

**Pi 5:** verify the host and passwordless sudo. Start with no PisoBot
installation or active watcher. Provisioning installs straight into the
auto-deployer's layout: it installs the kit, the controller
(`/opt/autodeploy`, `/etc/autodeploy/pisobot.conf`, template units) and then
runs `deploy.py bootstrap --sha "$RELEASE"`, which fetches `main` into
`/opt/pisobot/cache.git`, creates the worktree `releases/$RELEASE`, builds its venv
as `pisobot-build`, runs the full app suite in the isolated sandbox and only
then creates `current` and `runtime-venv`. There is no `/opt/pisobot/app` or
`/opt/pisobot/venv` on the Pi 5.

```sh
test "$(hostname -s)" = raspicinco
test "$(uname -m)" = aarch64
sudo -n true
umask 022
cat /etc/os-release
lsblk -o NAME,SIZE,FSTYPE,MOUNTPOINTS
sudo -n apt-get update
sudo -n apt-get install -y git ca-certificates
SHA=b8b3b38116353ddf2163140782afa3775f006094  # the verified Pi 4 source SHA (step 1)
RELEASE=REPLACE_WITH_APPROVED_LOCKED_MAIN_SHA  # locked commit on main that descends from SHA
git ls-remote https://github.com/HenryCorn/PisoBot.git refs/heads/main
KIT=/opt/pisobot/pi5-kit
test ! -e /opt/pisobot/current
sudo -n env PISOBOT_EXPECT_HOST=raspicinco PISOBOT_EXPECT_ARCH=aarch64 \
  bash "$KIT/pi-provision.sh" --root-disk --release "$RELEASE" --dry-run
sudo -n env PISOBOT_EXPECT_HOST=raspicinco PISOBOT_EXPECT_ARCH=aarch64 \
  bash "$KIT/pi-provision.sh" --root-disk --release "$RELEASE"
sudo -n test -x /usr/lib/chromium/chromium
node --version
timedatectl show -p NTPSynchronized --value
systemctl show pisobot-watch.service pisobot-backup.timer autodeploy@pisobot.timer -p Id -p ActiveState -p UnitFileState
grep -qw memory /sys/fs/cgroup/cgroup.controllers
```

Require `BOOTSTRAPPED`, the Pillow check, `PROVISION OK`, NTP `yes`, and the
watcher, backup and auto-deploy timers inactive/disabled. `RELEASE` must be
an ancestor of `main` (bootstrap refuses otherwise); the import later checks
that `RELEASE` descends from the snapshot's source `SHA`. The archive's age
encryption does not authenticate its sender: transfer it only over the pinned
SSH paths below and compare its `.sha256` on both Pis before importing. The OpenRent memory limits
and the deployer sandbox's `MemoryMax` are not enforced unless the last check
passes (raspicinco currently boots with `cgroup_disable=memory`). On Raspberry Pi OS, if the boot
command line has `cgroup_disable=memory`, remove that argument and add
`cgroup_enable=memory` to the existing single line in
`/boot/firmware/cmdline.txt` using `sudoedit -n`. Reboot **only the Pi 5**
before cutover, then rerun the cgroup and NTP checks. Do not relax the
Chromium sandbox.

The watcher's `autodeploy.conf` drop-in runs it from `current`/`runtime-venv`
after `autodeploy-recover@pisobot`. Bootstrap logs are in
`/opt/pisobot/deploy-logs/`. A re-run keeps the selected release (the deployer
owns upgrades) and only refreshes system configuration. Keep the auto-deploy
timer off throughout the migration. The Pi 5's age identity was generated locally in
`/etc/pisobot/backup.agekey` (root 0600); its private key never transits either
peer or the laptop. Arrange an owner-controlled disaster recovery recipient
whose private identity is already kept offline, not on Pi 4. Pi 5 nightly
archives must be decryptable by Pi 5 and this recovery identity **only**.

Bootstrap already ran the real app suite from the verified commit in the
isolated sandbox (`/opt/pisobot/deploy-logs/$RELEASE-test.log`). Before stopping
the Pi 4, run the fake-state kit suite as `dwight` on Pi 5 in a **separate
nonproduction checkout**. It includes real `age` and a `--restore-test
--expect-source` import and never uses the installed paths, production
credentials, or system units. Run it with the reviewed kit under `deploy/pi` in
the rehearsal checkout: the environment allowlist test also needs the
application source and `deploy/vps/pisobot.env.example`.

```sh
sudo -n grep -E '^Ran |^OK|^FAILED' "/opt/pisobot/deploy-logs/$RELEASE-test.log"
cd "$HOME"
git clone --no-checkout https://github.com/HenryCorn/PisoBot.git pisobot-pi5-rehearsal
cd pisobot-pi5-rehearsal
git checkout --detach "$RELEASE"
cp -R /opt/pisobot/pi5-kit/. deploy/pi/
log="$HOME/pisobot-pi5-kit.log"
python3 -m unittest discover -s deploy/pi >"$log" 2>&1 || {
  grep -E '^Ran |^FAILED' "$log"; exit 1;
}
grep -E '^Ran |^OK|^FAILED' "$log"
```

Generate the public file on **each Pi**:

```sh
umask 077
sudo -n age-keygen -y /etc/pisobot/backup.agekey > "$HOME/$(hostname -s).age.pub"
```

On the **laptop**, exchange only these public files using the pinned host keys:

```sh
scp -B -o StrictHostKeyChecking=yes dwight@raspicinco.local:raspicinco.age.pub /tmp/raspicinco.age.pub
scp -B -o StrictHostKeyChecking=yes dwight@raspicuatro.local:raspicuatro.age.pub /tmp/raspicuatro.age.pub
scp -B -o StrictHostKeyChecking=yes /tmp/raspicinco.age.pub dwight@raspicuatro.local:
scp -B -o StrictHostKeyChecking=yes /tmp/raspicuatro.age.pub dwight@raspicinco.local:
```

**Pi 4**, as part of the owner maintenance window:

```sh
test "$(hostname -s)" = raspicuatro
KIT=/opt/pisobot/pi5-kit
sudo -n install -o root -g root -m 644 "$HOME/raspicinco.age.pub" /etc/pisobot/raspicinco.age.pub
sudo -n install -o root -g root -m 644 "$KIT/pisobot-vps-handoff.conf" \
  /etc/systemd/system/pisobot-watch.service.d/handoff.conf
sudo -n systemctl daemon-reload
sudo -n python3 "$KIT/state.py" systemd-fence
```

Retain `/etc/pisobot/backup.recipients` unchanged; the peer CLI adds the
Pi 5 recipient to its existing entries. If Pi 4's system Python is older than
3.11, pass a reviewed system Python via `PISOBOT_PYTHON`; never run an untrusted
venv as root.

**Pi 5:** install the Pi 4 public recipient separately for rollback. Place
your **offline recovery public** age recipient in `$HOME/offline-recovery.age.pub`,
then build the new nightly recipients list:

```sh
test "$(hostname -s)" = raspicinco
sudo -n install -o root -g root -m 644 "$HOME/raspicuatro.age.pub" /etc/pisobot/raspicuatro.age.pub
sudo -n /bin/bash -euc 'umask 077; set -C; cat "$1" "$2" > /etc/pisobot/backup.recipients' \
  recipients "$HOME/raspicinco.age.pub" "$HOME/offline-recovery.age.pub"
```

Access to the Pi 4 age key does not decrypt Pi 5 nightlies. The Pi 4 key may
decrypt deliberately addressed rollback archives and must stay root-only.

## 3. Owner rehearsal from a quiesced Pi 4 export

On **Pi 4** confirm service health and record `APP4`/`VENV4` as in step 1.
Pause the auto-deployer and backup timers and wait for their services to
finish naturally before stopping the watcher; do not interrupt an active
deployment transaction or proceed with an unresolved transaction journal.
Keep these timers disabled during the move. Restart the watcher immediately after taking the rehearsal snapshot
even if the export fails; no handoff marker is set by `--quiesced`.

```sh
sudo -n systemctl disable --now pisobot-backup.timer
test "$(systemctl show pisobot-backup.service -p ActiveState --value)" = inactive
if [ "$(systemctl show autodeploy@pisobot.timer -p LoadState --value)" = loaded ]; then
  sudo -n systemctl disable --now autodeploy@pisobot.timer
  test "$(systemctl show autodeploy@pisobot.service -p ActiveState --value)" = inactive
  sudo -n test ! -e /opt/pisobot/transaction.json
fi
test "$(systemctl show pisobot-watch.service -p UnitFileState --value)" = enabled
sudo -n install -d -o root -g root -m 700 /var/backups/pisobot
sudo -n flock -n /run/lock/pisobot-maintenance.lock /bin/bash -euc '
  trap "systemctl start pisobot-watch.service" EXIT
  systemctl stop pisobot-watch.service
  PISOBOT_HOST_ROLE=pi PISOBOT_EXPECT_HOST=raspicuatro PISOBOT_EXPECT_ARCH=aarch64 \
    PISOBOT_APP_DIR="$1" PISOBOT_VENV_DIR="$2" PISOBOT_AGE_RECIPIENTS=/etc/pisobot/backup.recipients \
    bash /opt/pisobot/pi5-kit/vps-export.sh --quiesced --destination raspicinco \
    --destination-recipient /etc/pisobot/raspicinco.age.pub --archive /var/backups/pisobot/pi5-rehearsal.age
' export-drill "$APP4" "$VENV4"
systemctl is-active --quiet pisobot-watch.service
```

Use the transfer commands below with `ARCH=pi5-rehearsal.age`. Source staging
copies must be ciphertext plus checksum only.

**On the sending Pi** (`ARCH` is the named file):

```sh
ARCH=pi5-rehearsal.age
sudo -n install -o dwight -g "$(id -gn dwight)" -m 600 \
  "/var/backups/pisobot/$ARCH" "/var/backups/pisobot/$ARCH.sha256" /home/dwight/
```

**Laptop**, using a new private directory per transfer:

```sh
ARCH=pi5-rehearsal.age
FROM=raspicuatro
TO=raspicinco
STAGE="$(mktemp -d)"
scp -B -o StrictHostKeyChecking=yes "dwight@$FROM.local:$ARCH" "dwight@$FROM.local:$ARCH.sha256" "$STAGE/"
scp -B -o StrictHostKeyChecking=yes "$STAGE/$ARCH" "$STAGE/$ARCH.sha256" "dwight@$TO.local:"
```

**On the receiving Pi:**

```sh
ARCH=pi5-rehearsal.age
sudo -n install -d -o root -g root -m 700 /var/backups/pisobot
sudo -n install -o root -g root -m 600 "$HOME/$ARCH" "$HOME/$ARCH.sha256" /var/backups/pisobot/
sudo -n env PISOBOT_EXPECT_HOST=raspicinco PISOBOT_EXPECT_ARCH=aarch64 \
  PISOBOT_AGE_IDENTITY=/etc/pisobot/backup.agekey \
  bash /opt/pisobot/pi5-kit/pi-import.sh --restore-test --expect-source raspicuatro \
  --archive "/var/backups/pisobot/$ARCH"
```

Require `RESTORE TEST OK`; Pi 5 must remain disabled, with no imported
production state yet. No Telegram poll or live portal scan runs in the drill.
After verifying the protected ciphertext copy, remove the two staging files
from each `dwight` home and the laptop (`rm -- "$STAGE/$ARCH"
"$STAGE/$ARCH.sha256"; rmdir -- "$STAGE"`), not the owner backup directories.

## 4. Final cutover

Leave FlightWatch/Hermes migration to boss2. Do not run their Pi 5 copies
until the corresponding Pi 4 services and alternate start mechanisms are
stopped/disabled. Coordinate Pi 4 downtime and any firewall/SSH reloads.

1. **Pi 4:** reverify `APP4`, `VENV4`, source commit and guards. Stop any
   alternate starts and repeat the timer/service commands from step 3.
   Stop and disable the sole watcher:

   ```sh
   sudo -n systemctl disable --now pisobot-watch.service
   test "$(systemctl show pisobot-watch.service -p MainPID --value)" = 0
   test "$(systemctl show pisobot-watch.service -p UnitFileState --value)" = disabled
   ```

2. **Pi 4:** final export; the helper also stops/disables idempotently, then
   writes the persistent fence **before** collecting data. A failed export
   never authorizes startup on the Pi 5.

   ```sh
   sudo -n env PISOBOT_HOST_ROLE=pi PISOBOT_EXPECT_HOST=raspicuatro PISOBOT_EXPECT_ARCH=aarch64 \
     PISOBOT_APP_DIR="$APP4" PISOBOT_VENV_DIR="$VENV4" PISOBOT_AGE_RECIPIENTS=/etc/pisobot/backup.recipients \
     bash /opt/pisobot/pi5-kit/vps-export.sh --final --destination raspicinco \
     --destination-recipient /etc/pisobot/raspicinco.age.pub --archive /var/backups/pisobot/pi5-final.age
   ```

3. **Pi 4:** confirm the fence. Leave the handoff drop-in and marker installed
   and the unit disabled. Never manually run the old watcher.

   ```sh
   sudo -n python3 /opt/pisobot/pi5-kit/state.py systemd-fence
   sudo -n test -f /var/lib/pisobot/HANDED-OFF-TO-PI
   test "$(systemctl show pisobot-watch.service -p MainPID --value)" = 0
   test "$(systemctl show pisobot-watch.service -p UnitFileState --value)" = disabled
   ```

4. Transfer `ARCH=pi5-final.age` from `raspicuatro` to `raspicinco` using the
   same step 3 commands, including `--restore-test --expect-source
   raspicuatro`. On **Pi 5**, import (this validation includes a real
   one-shot dry scan, but does not poll Telegram or send messages):

   ```sh
   sudo -n env PISOBOT_EXPECT_HOST=raspicinco PISOBOT_EXPECT_ARCH=aarch64 \
     PISOBOT_APP_DIR=/opt/pisobot/current PISOBOT_VENV_DIR=/opt/pisobot/runtime-venv \
     PISOBOT_AGE_IDENTITY=/etc/pisobot/backup.agekey \
     bash /opt/pisobot/pi5-kit/pi-import.sh --source-stopped raspicuatro \
     --allow-newer-release --archive /var/backups/pisobot/pi5-final.age
   ```

   Require `IMPORT OK`. A new destination should be empty; don't pass
   `--replace-state` to bypass unexpected state. On failure keep both
   watchers stopped, see the kit README's failure procedure, and verify
   `pisobot-migration-tests.service` and `pisobot-migration-check.service`
   are stopped before any retry/rollback. Check the environment privately
   for Pi 5-specific settings (preserve `OPENRENT_WAF_BROWSER=1` if intended,
   use the installed `/usr/lib/chromium/chromium`); do not print secrets.

5. **Pi 5:** reconfirm the Pi 4 fence, then enable and start:

   ```sh
   sudo -n test ! -e /var/lib/pisobot/.import-in-progress
   sudo -n test ! -e /var/lib/pisobot/HANDED-OFF-TO-PI
   sudo -n systemctl enable --now pisobot-watch.service
   systemctl show pisobot-watch.service -p ActiveState -p MainPID -p NRestarts -p InvocationID
   ```

6. **Pi 5:** wait for a full live cycle in the same nonzero invocation and
   stable/restart-free process. Inspect only the relevant log lines:

   ```sh
   INVOCATION="$(systemctl show pisobot-watch.service -p InvocationID --value)"
   sudo -n journalctl "_SYSTEMD_INVOCATION_ID=$INVOCATION" --no-pager \
     --grep='Rental cycle complete|Rental cycle failed|Telegram polling stopped|Telegram listener failed'
   systemctl show pisobot-watch.service -p ActiveState -p MainPID -p NRestarts -p InvocationID
   ```

   Require `Rental cycle complete` without listener errors. From the owner
   chat send `/help` and check one response, then check `/saved` against the
   expected saved choices. Check hidden/profile state and no alert replay.
   Reconfirm Pi 4 is fenced. Don't enable the deployer yet.

## 5. Encrypted backup to the fenced Pi 4

Use ordinary OpenSSH (not Tailscale SSH for this account), preferably over
Tailscale. Choose a stable Pi 4 SSH hostname/address `BACKUP_TARGET` and the
exact Pi 5 source address seen by Pi 4 sshd (`PI5_BACKUP_IP`). Coordinate UFW
rules and any `AllowUsers`/`DenyUsers` with boss2; allow TCP 22 only across
the chosen LAN or `tailscale0`. No new forwarded port, daemon, or peer-check
credentials are needed.

**Pi 5:** generate one dedicated SSH key with no agent or fallback keys.

```sh
sudo -n ssh-keygen -q -t ed25519 -N '' -C pisobot-backup@raspicinco \
  -f /etc/pisobot/backup-ssh_ed25519
sudo -n cat /etc/pisobot/backup-ssh_ed25519.pub  # only the public half
```

**Pi 4:** add the dedicated account and receiver. `/bin/sh` lets sshd
execute the forced command; it does not grant an interactive shell.
Use `sudo -n cat /etc/ssh/ssh_host_ed25519_key.pub` and `sudo -n ssh-keygen -lf
/etc/ssh/ssh_host_ed25519_key.pub` on the verified Pi 4 console to obtain the
public host pin. Do not blindly trust `ssh-keyscan`.

```sh
sudo -n useradd --system --user-group --home-dir /nonexistent --shell /bin/sh pisobackup
sudo -n install -d -o pisobackup -g pisobackup -m 700 /srv/pisobot-backups
sudo -n install -d -o root -g root -m 755 /usr/local/libexec
sudo -n install -o root -g root -m 755 /opt/pisobot/pi5-kit/backup-receiver.py \
  /usr/local/libexec/pisobot-backup-receiver.py
sudo -n install -o root -g root -m 644 /opt/pisobot/pi5-kit/pisobackup-sshd.conf \
  /etc/ssh/sshd_config.d/92-pisobackup.conf
sudo -n install -o root -g root -m 644 /dev/null /etc/ssh/pisobackup.authorized_keys
sudoedit -n /etc/ssh/pisobackup.authorized_keys
sudo -n sshd -t
```

The authorized-keys file must contain exactly one line; substitute the actual
Pi 5 IP and public key. Install only on the initial setup (the `install
/dev/null` command would erase an existing key file):

```text
restrict,from="PI5_BACKUP_IP",command="/usr/bin/timeout 15m /usr/bin/python3 -I /usr/local/libexec/pisobot-backup-receiver.py" ssh-ed25519 PI5_PUBLIC_KEY pisobot-backup@raspicinco
```

Before reloading, run `sudo -n sshd -T -C
user=pisobackup,host=raspicinco,addr=PI5_BACKUP_IP` with the real address and
confirm `forcecommand`, `disableforwarding yes`, no passwords and the key
file. Retain your console/independent admin session:

```sh
sudo -n systemctl reload ssh.service
```

**Pi 5:** pin the Pi 4 host public key in a dedicated root file (mode 0600)
with a `BACKUP_TARGET ssh-ed25519 PI4_HOST_PUBLIC_KEY` line. Compare its
fingerprint with the one recorded on the Pi 4 console. The Pi 4 authenticates
the Pi 5 with the pinned client public key and source address; it initiates
no backup SSH connections, so it needs no client private key. Keep both host
pins on the operator laptop for the two-way cutover or rollback transfer. On
Pi 4, pin the console-verified Pi 5 Ed25519 host key separately for
Pi 4 → Pi 5 peer-check per boss2's runbook; never reuse the backup SSH key.

```sh
sudo -n install -o root -g root -m 600 /dev/null /etc/pisobot/backup-known_hosts
sudoedit -n /etc/pisobot/backup-known_hosts
sudo -n ssh-keygen -lf /etc/pisobot/backup-known_hosts
sudo -n install -o root -g root -m 600 /dev/null /etc/pisobot/backup.env
sudoedit -n /etc/pisobot/backup.env
```

Enter these settings; substitute the pinned destination for `BACKUP_TARGET`.
Use simple assignments only (the deploy backup hook also reads this file).
Add a private `HEALTHCHECK_URL` only if you configured an independent monitor.

```ini
PISOBOT_EXPECT_HOST=raspicinco
PISOBOT_EXPECT_ARCH=aarch64
PISOBOT_AGE_IDENTITY=/etc/pisobot/backup.agekey
PISOBOT_AGE_RECIPIENTS=/etc/pisobot/backup.recipients
PISOBOT_BACKUP_TARGET=pisobackup@BACKUP_TARGET
PISOBOT_BACKUP_HOST=raspicuatro
PISOBOT_BACKUP_SSH_KEY=/etc/pisobot/backup-ssh_ed25519
PISOBOT_BACKUP_KNOWN_HOSTS=/etc/pisobot/backup-known_hosts
```

Validate `info` and that shell commands are denied, substituting the same
hostname/address:

```sh
BACKUP_TARGET=REPLACE_WITH_PINNED_ADDRESS
SSH_BACKUP=(sudo -n ssh -n -F /dev/null -o BatchMode=yes -o StrictHostKeyChecking=yes
  -o GlobalKnownHostsFile=/dev/null -o UserKnownHostsFile=/etc/pisobot/backup-known_hosts
  -o IdentitiesOnly=yes -o IdentityAgent=none -o HostKeyAlgorithms=ssh-ed25519 -o ConnectTimeout=20
  -i /etc/pisobot/backup-ssh_ed25519 "pisobackup@$BACKUP_TARGET")
"${SSH_BACKUP[@]}" info
if "${SSH_BACKUP[@]}" id; then echo 'Receiver allowed an unexpected command' >&2; exit 1; fi
sudo -n systemctl start pisobot-backup.service
sudo -n journalctl -u pisobot-backup.service --since '15 minutes ago' --no-pager --grep='NIGHTLY BACKUP OK'
systemctl is-active --quiet pisobot-watch.service
sudo -n systemctl enable --now pisobot-backup.timer
systemctl list-timers pisobot-backup.timer --no-pager
```

Require a fresh `NIGHTLY BACKUP OK` before enabling the timer. The forced
command accepts only `info`, a named ciphertext upload, exact ciphertext
readback, and commit. The sender decrypts/verifies only on Pi 5 and commits
after readback. The receiver keeps the latest 14 verified publications (one
per nightly run, plus any controller/manual publications), at most one
pending upload, caps total ciphertext at 2 GiB and each archive at 512 MiB,
and preserves at least 1 GiB free. Alert on backup failure; if it reaches a
cap, resolve the disk budget without silently discarding good backups.
The backup account/receiver is not a defense against Pi 4 root or compromise
of the dedicated writer key. Keep a separately controlled recovery copy as
well. On the Pi 4, checks should list only ciphertext/checksums/publication
markers; never decrypt nightlies there.

## 6. Activate the auto-deployer, then the timer

The controller, its configuration (with `backup_hook`
`["/opt/pisobot/migration/backup-for-deploy.sh"]`), the recovery unit and the
watcher drop-in were installed by provisioning, and the release was
bootstrapped there; nothing is migrated. After a verified backup (step 5) and
a stable live cycle (step 4), with the watcher active and enabled:

```sh
sudo -n /usr/bin/python3 /opt/autodeploy/deploy.py --config /etc/autodeploy/pisobot.conf verify
systemctl show autodeploy-recover@pisobot.service -p ActiveState -p Result
```

Require `VERIFIED` and the recovery unit `active`/`success`. Run one controlled
approved `main` change and a `rollback` (see `autodeploy/README.md`), confirm a
real owner alert and an external dead-man monitor, and choose the health timeout
from observed cycle duration. Only then, last:

```sh
sudo -n systemctl start autodeploy@pisobot.service
sudo -n systemctl enable --now autodeploy@pisobot.timer
```

Follow boss2's FlightWatch/Hermes runbooks for their migration/backup/peer-check
(FlightWatch uses the same controller with `bootstrap`; see
`autodeploy/README.md`). Replace their placeholder `flightwatch-pi5` hostname with
`raspicinco`; skip the older VPS-layout PisoBot instructions. The provisioner
already creates `pisobot` and `pisobot-build`; don't recreate them or share
groups. FlightWatch/Hermes retain their distinct users, bots, services and
backups. Agree on journald limits and OS update windows; no UFW or Tailscale
settings are changed by this kit. Keep the Pi 4 as backup/peer-check only after
all old apps are fenced.

## Rollback: preserve the newest state

**Always stop the destination first.** Disable the Pi 5 backup and deploy
timers, wait for any active backup/deploy to finish, then stop/disable the
watcher on Pi 5.
Do not stop the watcher first because a backup teardown may restart it.
Stop any running transient import tests/dry scan. If the Pi 5 is unreachable,
an SSH timeout is not fencing: physically disconnect/turn it off and
prevent it from returning before considering a separately approved lossy
disaster recovery. Never use stale Pi 4 state for ordinary rollback.

```sh
# Pi 5; omit autodeploy units only if never installed.
if [ "$(systemctl show autodeploy@pisobot.timer -p LoadState --value)" = loaded ]; then
  sudo -n systemctl disable --now autodeploy@pisobot.timer
  test "$(systemctl show autodeploy@pisobot.service -p ActiveState --value)" = inactive
  sudo -n test ! -e /opt/pisobot/transaction.json
fi
sudo -n systemctl disable --now pisobot-backup.timer
test "$(systemctl show pisobot-backup.service -p ActiveState --value)" = inactive
sudo -n systemctl disable --now pisobot-watch.service
test "$(systemctl show pisobot-watch.service -p MainPID --value)" = 0
test "$(systemctl show pisobot-watch.service -p UnitFileState --value)" = disabled
```

Only if the Pi 5 **never started the live watcher or any write-capable
application run**, its private dry scan cannot advance the authoritative
Pi 4 state. With Pi 5 confirmed disabled, clear the Pi 4 fence explicitly:

```sh
# Pi 4, only for a pre-live rollback:
test "$(hostname -s)" = raspicuatro
sudo -n flock -n /run/lock/pisobot-maintenance.lock /bin/bash -euc '
  test ! -e /var/lib/pisobot/.import-in-progress
  python3 /opt/pisobot/pi5-kit/state.py handoff /var/lib/pisobot clear
  systemctl enable --now pisobot-watch.service
'
```

If the Pi 5 **has been live**, final-export its latest stopped state first.
The per-transfer Pi 4 recipient is added only to this rollback archive, not
the Pi 5 nightly recipients file:

```sh
# Pi 5:
sudo -n env PISOBOT_HOST_ROLE=pi PISOBOT_EXPECT_HOST=raspicinco PISOBOT_EXPECT_ARCH=aarch64 \
  PISOBOT_APP_DIR=/opt/pisobot/current PISOBOT_VENV_DIR=/opt/pisobot/runtime-venv \
  PISOBOT_AGE_RECIPIENTS=/etc/pisobot/backup.recipients \
  bash /opt/pisobot/pi5-kit/vps-export.sh --final --destination raspicuatro \
  --destination-recipient /etc/pisobot/raspicuatro.age.pub --archive /var/backups/pisobot/pi4-rollback.age
sudo -n test -f /var/lib/pisobot/HANDED-OFF-TO-PI
sudo -n git -C /opt/pisobot/current rev-parse HEAD
```

Use step 3 transfer commands with `ARCH=pi4-rollback.age`, `FROM=raspicinco`,
`TO=raspicuatro`. The Pi 4 must still have the exact same app revision and
compatible venv. If deployments advanced the Pi 5 or the Pi 4 SD is
unreliable, stage a reviewed matching release on healthy storage or use a
healthy replacement host; do not bypass the archive revision check or
restart the stale Pi 4. Confirm Pi 5 is fenced before the following:

```sh
# Pi 4, with APP4 and VENV4 from step 1 (and reviewed matching revision):
sudo -n env PISOBOT_EXPECT_HOST=raspicuatro PISOBOT_EXPECT_ARCH=aarch64 \
  PISOBOT_AGE_IDENTITY=/etc/pisobot/backup.agekey \
  bash /opt/pisobot/pi5-kit/pi-import.sh --restore-test --expect-source raspicinco \
  --archive /var/backups/pisobot/pi4-rollback.age
sudo -n env PISOBOT_EXPECT_HOST=raspicuatro PISOBOT_EXPECT_ARCH=aarch64 \
  PISOBOT_APP_DIR="$APP4" PISOBOT_VENV_DIR="$VENV4" \
  PISOBOT_AGE_IDENTITY=/etc/pisobot/backup.agekey PISOBOT_AGE_RECIPIENTS=/etc/pisobot/backup.recipients \
  bash /opt/pisobot/pi5-kit/pi-import.sh --source-stopped raspicinco --replace-state \
  --archive /var/backups/pisobot/pi4-rollback.age
sudo -n systemctl enable --now pisobot-watch.service
```

Because the Pi 5 runs a newer release than the Pi 4, an archive exported by
the Pi 5 records the newer commit and the Pi 4 import above refuses it
("deploy the source commit first"); `--allow-newer-release` never accepts an
older release. Shortly after cutover, prefer the no-import rollback: leave the
Pi 5 stopped and fenced and unfence the Pi 4 with its own pre-cutover state
(choices made on the Pi 5 since cutover are lost). Importing Pi 5 state back
into the Pi 4 needs a reviewed decision to update the Pi 4 to the same commit.

Run the same full cycle and Telegram checks on Pi 4. Keep the Pi 5 marker
and its watcher disabled, retain encrypted safety copies, and reconfigure
peer-check and backup expectations with boss2. If both copies are stopped
after an import failure, follow the kit README's failure procedure; never
erase a fence simply to get one service running.
