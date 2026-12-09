#!/usr/bin/env bash
set -euo pipefail
# shellcheck source=deploy/pi/common.bash
source "$(dirname -- "$0")/common.bash"
[[ $# == 1 ]] || die "Usage: backup-offbox.sh /absolute/pisobot-TIMESTAMP-PID.age"
guard_host
[[ "$ROLE" == pi && -z "$TEST_ROOT" ]] || die "Off-box backup requires a production Pi; not fake-state mode."
ARCHIVE="$1"
NAME="$(basename -- "$ARCHIVE" .age)"
[[ "$ARCHIVE" == /*.age && "$NAME" =~ ^pisobot-[0-9]{8}T[0-9]{6}Z-[0-9]{1,12}$ ]] ||
    die "Use a named PisoBot ciphertext archive."
[[ "${PISOBOT_BACKUP_TARGET:-}" =~ ^pisobackup@[a-zA-Z0-9][a-zA-Z0-9.-]*$ &&
   -n "${PISOBOT_BACKUP_HOST:-}" ]] || die "Configure the restricted backup target and its literal hostname."
guard_peer "$PISOBOT_BACKUP_HOST"
[[ -n "${PISOBOT_BACKUP_SSH_KEY:-}" && -n "${PISOBOT_BACKUP_KNOWN_HOSTS:-}" ]] ||
    die "Configure a dedicated backup SSH key and pinned known-hosts file."
"$PYTHON" "$KIT_DIR/state.py" private-file "$PISOBOT_BACKUP_SSH_KEY"
"$PYTHON" "$KIT_DIR/state.py" private-file "$PISOBOT_BACKUP_KNOWN_HOSTS"
verify_checksum "$ARCHIVE"
CHECKSUM="$(<"$ARCHIVE.sha256")"
SSH_OPTS=(-F /dev/null -o BatchMode=yes -o StrictHostKeyChecking=yes
    -o IdentitiesOnly=yes -o IdentityAgent=none -o HostKeyAlgorithms=ssh-ed25519 -o UpdateHostKeys=no
    -o GlobalKnownHostsFile=/dev/null -o "UserKnownHostsFile=$PISOBOT_BACKUP_KNOWN_HOSTS"
    -o ConnectTimeout=20 -o ServerAliveInterval=30 -o ServerAliveCountMax=3 -i "$PISOBOT_BACKUP_SSH_KEY")
remote() { ssh -n "${SSH_OPTS[@]}" "$PISOBOT_BACKUP_TARGET" "$1"; }
REMOTE="$(remote info)"
[[ "$REMOTE" == "$PISOBOT_BACKUP_HOST "* && "${REMOTE#* }" =~ ^[a-f0-9]{32}$ &&
   "${REMOTE#* }" != "$(cat /etc/machine-id)" ]] || die "Remote backup identity does not match the separate Pi."
make_work
# The upload is the only invocation reading stdin, redirected from ciphertext.
ssh "${SSH_OPTS[@]}" "$PISOBOT_BACKUP_TARGET" "put $NAME $CHECKSUM" < "$ARCHIVE"
remote "get $NAME $CHECKSUM" |
    head -c "$(( $(stat -c %s -- "$ARCHIVE") + 1 ))" > "$WORK/$NAME.age"
cmp -- "$ARCHIVE" "$WORK/$NAME.age" || die "Off-box ciphertext differs from upload."
printf '%s\n' "$CHECKSUM" > "$WORK/$NAME.age.sha256"
bash "$KIT_DIR/pi-import.sh" --restore-test --archive "$WORK/$NAME.age"
remote "commit $NAME $CHECKSUM"
note "Off-box receiver published the read-back and restore-tested archive."
