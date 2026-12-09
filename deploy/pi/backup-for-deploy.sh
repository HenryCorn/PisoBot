#!/usr/bin/env bash
# Run only from the controller, which has already stopped the watcher and holds the lock.
set -euo pipefail
umask 077
set -a
# shellcheck disable=SC1091
source /etc/pisobot/backup.env
set +a
unset PYTHONPATH PYTHONHOME VIRTUAL_ENV
export PISOBOT_HOST_ROLE=pi PISOBOT_PYTHON=/usr/bin/python3
export PISOBOT_APP_DIR="${AUTODEPLOY_CURRENT:?}" PISOBOT_VENV_DIR="${AUTODEPLOY_VENV:?}"
export PISOBOT_STATE_DIR="${AUTODEPLOY_STATE_DIR:?}" PISOBOT_ENV_FILE="${AUTODEPLOY_ENV_FILE:?}"
source "$(dirname -- "$0")/common.bash"
guard_host
[[ -z "$TEST_ROOT" ]] || die "The deploy backup hook is not a fake-state command."
guard_storage
guard_stopped
make_work
ARCHIVE="$WORK/pisobot-$(date -u +%Y%m%dT%H%M%SZ)-$$.age"
bash "$KIT_DIR/vps-export.sh" --quiesced --archive "$ARCHIVE"
bash "$KIT_DIR/backup-offbox.sh" "$ARCHIVE"
