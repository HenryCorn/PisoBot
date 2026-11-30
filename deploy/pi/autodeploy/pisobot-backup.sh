#!/usr/bin/env bash
set -euo pipefail
umask 077
# Installed owner-controlled settings, never the candidate checkout.
set -a
source /etc/pisobot/backup.env
set +a
export PISOBOT_HOST_ROLE=pi
export PISOBOT_APP_DIR="${AUTODEPLOY_CURRENT:?}"
export PISOBOT_VENV_DIR="${AUTODEPLOY_VENV:?}"
export PISOBOT_STATE_DIR="${AUTODEPLOY_STATE_DIR:?}"
export PISOBOT_ENV_FILE="${AUTODEPLOY_ENV_FILE:?}"
export PISOBOT_PYTHON=/usr/bin/python3
unset PYTHONPATH PYTHONHOME VIRTUAL_ENV
KIT=/opt/pisobot/migration
source "$KIT/common.bash"
guard_host
guard_storage
guard_stopped
[[ -n "${PISOBOT_AGE_RECIPIENTS:-}" && -n "${PISOBOT_AGE_IDENTITY:-}" ]] ||
    die "Configure encryption recipients and restore-test identity."
if [[ -z "${PISOBOT_BACKUP_TARGET:-}" && "${PISOBOT_BACKUP_LOCAL_ONLY:-0}" == 1 ]]; then
    # No off-box host yet: keep a verified, restore-tested encrypted copy on the Pi.
    # It protects against a bad release, not against losing the SD card.
    install -d -m 700 /var/backups/pisobot/autodeploy
    WORK="$(mktemp -d /var/backups/pisobot/autodeploy/deploy.XXXXXXXX)"
    NAME="pisobot-$(date -u +%Y%m%dT%H%M%SZ)-$$"
    ARCHIVE="$WORK/$NAME.age"
    bash "$KIT/vps-export.sh" --quiesced --archive "$ARCHIVE"
    verify_checksum "$ARCHIVE"
    bash "$KIT/pi-import.sh" --restore-test --archive "$ARCHIVE"
    touch "$WORK/RESTORE-VERIFIED"
    # Keep the five newest verified local copies.
    mapfile -t OLD < <(ls -1dt /var/backups/pisobot/autodeploy/deploy.* | tail -n +6)
    for dir in "${OLD[@]}"; do
        [[ -f "$dir/RESTORE-VERIFIED" ]] && rm -rf -- "$dir"
    done
    note "AUTO-DEPLOY BACKUP OK (LOCAL ONLY): encrypted copy restore-tested at $ARCHIVE."
    exit 0
fi
[[ -n "${PISOBOT_BACKUP_TARGET:-}" && -n "${PISOBOT_BACKUP_DIR:-}" ]] ||
    die "Configure the existing off-box backup target, or set PISOBOT_BACKUP_LOCAL_ONLY=1."
[[ "$PISOBOT_BACKUP_TARGET" =~ ^[a-zA-Z0-9][a-zA-Z0-9@._-]*$ ]] ||
    die "Invalid backup SSH target."
[[ "$PISOBOT_BACKUP_DIR" =~ ^/[a-zA-Z0-9_./-]+$ && "$PISOBOT_BACKUP_DIR" != *..* ]] ||
    die "Invalid backup directory."
[[ -n "${PISOBOT_AGE_RECIPIENTS:-}" && -n "${PISOBOT_AGE_IDENTITY:-}" ]] ||
    die "Configure encryption recipients and restore-test identity."
install -d -m 700 /var/backups/pisobot/autodeploy
WORK="$(mktemp -d /var/backups/pisobot/autodeploy/deploy.XXXXXXXX)"
# Keep ciphertext after failure; no automatic application-state restoration.
NAME="pisobot-$(date -u +%Y%m%dT%H%M%SZ)-$$"
ARCHIVE="$WORK/$NAME.age"
bash "$KIT/vps-export.sh" --quiesced --archive "$ARCHIVE"
verify_checksum "$ARCHIVE"
SSH_OPTS=(-o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=20
    -o ServerAliveInterval=30 -o ServerAliveCountMax=3)
REMOTE_ID="$(ssh "${SSH_OPTS[@]}" "$PISOBOT_BACKUP_TARGET" \
    "test -d '$PISOBOT_BACKUP_DIR' && test \"\$(stat -c %a '$PISOBOT_BACKUP_DIR')\" = 700 && cat /etc/machine-id")"
[[ "$REMOTE_ID" =~ ^[a-f0-9]{32}$ && "$REMOTE_ID" != "$(cat /etc/machine-id)" ]] ||
    die "Backup target must be a separate Linux host with a private directory."
REMOTE="$PISOBOT_BACKUP_DIR/$NAME"
ssh "${SSH_OPTS[@]}" "$PISOBOT_BACKUP_TARGET" "umask 077; mkdir '$REMOTE'"
scp "${SSH_OPTS[@]}" "$ARCHIVE" "$ARCHIVE.sha256" "$PISOBOT_BACKUP_TARGET:$REMOTE/"
mkdir -m 700 "$WORK/readback"
scp "${SSH_OPTS[@]}" "$PISOBOT_BACKUP_TARGET:$REMOTE/$NAME.age" \
    "$PISOBOT_BACKUP_TARGET:$REMOTE/$NAME.age.sha256" "$WORK/readback/"
cmp -- "$ARCHIVE" "$WORK/readback/$NAME.age" || die "Off-box ciphertext mismatch."
cmp -- "$ARCHIVE.sha256" "$WORK/readback/$NAME.age.sha256" || die "Off-box checksum mismatch."
bash "$KIT/pi-import.sh" --restore-test --archive "$WORK/readback/$NAME.age"
ssh "${SSH_OPTS[@]}" "$PISOBOT_BACKUP_TARGET" "umask 077; touch '$REMOTE/RESTORE-VERIFIED'"
note "AUTO-DEPLOY BACKUP OK: encrypted off-box readback and restore test."
