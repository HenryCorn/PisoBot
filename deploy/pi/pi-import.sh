#!/usr/bin/env bash
set -euo pipefail
# shellcheck source=deploy/pi/common.bash
source "$(dirname -- "$0")/common.bash"

ARCHIVE="${PISOBOT_ARCHIVE:-}"
SOURCE_HOST=""
EXPECT_SOURCE=""
RESTORE_TEST=0
RECOVERY=0
LOCAL_RECOVERY=0
REPLACE_STATE=0
ALLOW_OLDER=0
ALLOW_NEWER=0
COPY=""
while (( $# )); do
    case "$1" in
        --dry-run) DRY_RUN=1; shift ;;
        --restore-test) RESTORE_TEST=1; shift ;;
        --recovery) RECOVERY=1; shift ;;
        --recover-local) LOCAL_RECOVERY=1; shift ;;
        --replace-state) REPLACE_STATE=1; shift ;;
        --allow-older-archive) ALLOW_OLDER=1; shift ;;
        --allow-newer-release) ALLOW_NEWER=1; shift ;;
        --archive) [[ $# -ge 2 ]] || die "--archive needs a path"; ARCHIVE="$2"; shift 2 ;;
        --source-stopped) [[ $# -ge 2 ]] || die "--source-stopped needs a hostname"; SOURCE_HOST="$2"; shift 2 ;;
        --expect-source) [[ $# -ge 2 && -n "$2" ]] || die "--expect-source needs a hostname"; EXPECT_SOURCE="$2"; shift 2 ;;
        --help)
            note "Usage: pi-import.sh --archive /absolute/file.age --source-stopped SOURCE [--recovery] [--dry-run]"
            note "       [--replace-state [--allow-older-archive]]   (only when the destination already holds state)"
            note "       [--allow-newer-release]   (installed release may strictly descend from the snapshot commit)"
            note "Or: pi-import.sh --archive /absolute/file.age --restore-test [--expect-source HOST] [--dry-run]"
            note "Or: pi-import.sh --archive /absolute/file.age --recover-local [--replace-state]"
            note "Required: PISOBOT_EXPECT_HOST, PISOBOT_AGE_IDENTITY. Never enables the service."
            note "--replace-state also needs PISOBOT_AGE_RECIPIENTS: the existing state is first stored as a"
            note "verified encrypted copy in \$PISOBOT_PREVIOUS_DIR (default /var/backups/pisobot)."
            exit 0 ;;
        *) die "Unknown option: $1" ;;
    esac
done
(( REPLACE_STATE || ! ALLOW_OLDER )) || die "--allow-older-archive only applies together with --replace-state."
(( ! RESTORE_TEST || ! REPLACE_STATE )) || die "--replace-state does not apply to --restore-test (it never installs)."
(( ! ALLOW_NEWER || ( ! RESTORE_TEST && ! LOCAL_RECOVERY ) )) ||
    die "--allow-newer-release only applies to a peer import with --source-stopped."
[[ -z "$EXPECT_SOURCE" || "$RESTORE_TEST" == 1 ]] || die "--expect-source is for restore drills; use --source-stopped for real imports."
[[ "$LOCAL_RECOVERY" == 0 || ( "$RECOVERY" == 0 && "$RESTORE_TEST" == 0 && -z "$SOURCE_HOST" ) ]] ||
    die "--recover-local is separate from peer import and restore drills."
guard_host
[[ "$ARCHIVE" == /*.age ]] || die "Choose an absolute .age archive path."
guard_test_paths "$ARCHIVE"
if (( ! RESTORE_TEST )); then
    guard_test_paths "$PREVIOUS_DIR"
    if (( ! LOCAL_RECOVERY )); then
        [[ -n "$SOURCE_HOST" ]] || die "Acknowledge the fenced source with --source-stopped HOST."
        guard_peer "$SOURCE_HOST"
    fi
elif [[ -n "$EXPECT_SOURCE" ]]; then
    guard_peer "$EXPECT_SOURCE"
fi
if (( DRY_RUN )); then
    note "Would verify encrypted SHA256, decrypt privately and check all hashes/SQLite/JSON."
    if (( RESTORE_TEST )); then
        note "Would discard the restored scratch copy; no production writes, tests, network or scans."
    else
        note "Would require destination stopped/disabled, source fenced, matching app commit (or, with --allow-newer-release,"
        note "a release descending from it) and mounted state."
        note "Would refuse a destination that already holds state unless --replace-state; then would first store a"
        note "verified encrypted copy of it under $PREVIOUS_DIR (needs PISOBOT_AGE_RECIPIENTS) and refuse an"
        note "archive older than the existing state unless --allow-older-archive."
        note "Would replace (not merge) state/env, set owner/modes, run isolated unit tests and one dry-run scan."
        note "On failure would keep only the logs (plaintext copies are scrubbed); never enable/start pisobot-watch."
    fi
    exit 0
fi
need age
if (( ! RESTORE_TEST )); then
    guard_maintenance
    if [[ "$ROLE" == vps ]]; then
        guard_stopped fenced
    else
        guard_stopped disabled
    fi
    guard_storage
    if [[ "$ROLE" != vps || -n "$TEST_ROOT" ||
          "$(systemctl show pisobot-watch.service -p LoadState --value)" != masked ]]; then
        guard_fence
    fi
fi
verify_checksum "$ARCHIVE"
make_work
decrypt_archive "$ARCHIVE" "$WORK/restored"
if (( RESTORE_TEST )); then
    if [[ -n "$EXPECT_SOURCE" ]]; then
        "$PYTHON" "$KIT_DIR/state.py" verify "$WORK/restored" drill "$EXPECT_SOURCE" "" "$PISOBOT_EXPECT_HOST"
    else
        "$PYTHON" "$KIT_DIR/state.py" verify "$WORK/restored"
    fi
    note "Restore-only drill complete; application compatibility and home-network access were not tested."
    exit 0
fi
MODE=final
(( ! RECOVERY )) || MODE=recovery
REVISION="$(revision)"
EXPECT_REVISION="$REVISION"
if (( ALLOW_NEWER )); then
    SNAP_REVISION="$("$PYTHON" "$KIT_DIR/state.py" snapshot-revision "$WORK/restored")"
    if [[ "$SNAP_REVISION" != "$REVISION" ]]; then
        git -c safe.directory="$APP" -C "$APP" cat-file -e "$SNAP_REVISION^{commit}" 2>/dev/null ||
            die "Snapshot commit $SNAP_REVISION is not in the installed release's history."
        git -c safe.directory="$APP" -C "$APP" merge-base --is-ancestor "$SNAP_REVISION" "$REVISION" ||
            die "Installed release $REVISION does not descend from snapshot commit $SNAP_REVISION."
        note "Accepting newer release $REVISION: it descends from snapshot commit $SNAP_REVISION (--allow-newer-release)."
        EXPECT_REVISION="$SNAP_REVISION"
    fi
fi
if (( LOCAL_RECOVERY )); then
    "$PYTHON" "$KIT_DIR/state.py" verify "$WORK/restored" local-recovery "$PISOBOT_EXPECT_HOST" "$REVISION"
else
    "$PYTHON" "$KIT_DIR/state.py" verify "$WORK/restored" "$MODE" "$SOURCE_HOST" "$EXPECT_REVISION" "$PISOBOT_EXPECT_HOST"
fi
"$PYTHON" "$KIT_DIR/state.py" env-check "$WORK/restored/env/pisobot.env" "$STATE"
[[ -x "$VENV/bin/python" ]] || die "Provision the virtualenv first."
if [[ -z "$TEST_ROOT" ]]; then
    runuser -u pisobot -- "$VENV/bin/python" -I -c 'import sys; assert sys.version_info[:2] in ((3, 12), (3, 13)), "Python 3.12 or 3.13 required"'
    runuser -u pisobot -- "$VENV/bin/python" -I -c 'import anthropic' ||
        die "Install requirements-extract.txt before importing the configured extractor."
    [[ "$(timedatectl show -p NTPSynchronized --value)" == yes ]] || die "Wait for time synchronization first."
fi

# Replacing existing state is the one irreversible step. Store a verified encrypted copy on
# durable storage (never the tmpfs scratch) first, and refuse to move the live state back in
# time without an explicit flag. Every failure here happens before anything is changed.
INSTALL_REPLACE=0
INSTALL_FP=""
store_existing_state() {
    local fstype
    [[ -n "${PISOBOT_AGE_RECIPIENTS:-}" && -f "$PISOBOT_AGE_RECIPIENTS" ]] ||
        die "--replace-state needs PISOBOT_AGE_RECIPIENTS (an age public recipients file) for the safety copy."
    guard_test_paths "$PISOBOT_AGE_RECIPIENTS"
    "$PYTHON" "$KIT_DIR/state.py" durable-path "$PREVIOUS_DIR" "$STATE" "$SCRATCH"
    # Fingerprint BEFORE the snapshot: a write after this point makes the install refuse.
    INSTALL_FP="$("$PYTHON" "$KIT_DIR/state.py" fingerprint "$STATE")"
    "$PYTHON" "$KIT_DIR/state.py" snapshot "$STATE" "$ENV_FILE" "$WORK/existing" "$REVISION" \
        "$PISOBOT_EXPECT_HOST" 1 0 ||
        die "Cannot take a verified copy of the existing state; nothing changed."
    "$PYTHON" "$KIT_DIR/state.py" replace-check "$WORK/existing" "$WORK/restored" "$ALLOW_OLDER"
    install -d -m 700 "$PREVIOUS_DIR"
    if [[ $EUID -eq 0 ]]; then
        chown root:root "$PREVIOUS_DIR"
    fi
    if [[ -z "$TEST_ROOT" ]]; then
        need findmnt
        fstype="$(findmnt -no FSTYPE -T "$PREVIOUS_DIR")" || die "Cannot determine the filesystem of $PREVIOUS_DIR."
        [[ "$fstype" != tmpfs && "$fstype" != ramfs ]] ||
            die "$PREVIOUS_DIR is memory-backed; set PISOBOT_PREVIOUS_DIR to durable storage."
    fi
    COPY="$PREVIOUS_DIR/replaced-$(date -u +%Y%m%dT%H%M%SZ)-$$.age"
    "$PYTHON" "$KIT_DIR/state.py" pack "$WORK/existing" |
        age --encrypt -R "$PISOBOT_AGE_RECIPIENTS" -o "$WORK/existing.age"
    # noclobber: never overwrite an earlier copy.
    (set -C; cat "$WORK/existing.age" > "$COPY")
    # A copy that cannot be decrypted and verified is not a copy: remove it and refuse.
    if ! { "$PYTHON" "$KIT_DIR/state.py" checksum-write "$COPY" &&
           verify_checksum "$COPY" &&
           decrypt_archive "$COPY" "$WORK/existing-check" &&
           "$PYTHON" "$KIT_DIR/state.py" verify "$WORK/existing-check" > /dev/null; }; then
        rm -f -- "$COPY" "$COPY.sha256"
        die "The encrypted copy of the existing state could not be verified; nothing changed."
    fi
    "$PYTHON" "$KIT_DIR/state.py" persist "$COPY" "$COPY.sha256" ||
        die "Cannot synchronize the verified safety copy and directory ancestry; nothing replaced. Keep services stopped and resolve storage errors before retrying."
    "$PYTHON" "$KIT_DIR/state.py" discard "$WORK" existing existing.age existing-check
    INSTALL_REPLACE=1
    note "Existing state stored as a verified encrypted copy: $COPY (keep it until the next verified nightly backup)."
}
STATE_STATUS="$("$PYTHON" "$KIT_DIR/state.py" state-status "$STATE")"
if [[ "$STATE_STATUS" == occupied ]]; then
    (( REPLACE_STATE )) || die "Destination state already holds data; nothing changed. Re-run with --replace-state to replace it (a verified encrypted copy is stored first)."
    store_existing_state
else
    note "Destination state is empty; nothing to preserve."
fi

# Failed validation must never look like a completed import. The marker stays and also gates
# Pi startup. Only the logs are kept: plaintext copies of state and secrets must not linger in
# /run, and the previous state is already stored as a verified encrypted copy.
import_cleanup() {
    local result=$?
    if (( result != 0 )); then
        "$PYTHON" "$KIT_DIR/state.py" retain "$WORK" unit-tests.log dry-run.log ||
            note "WARNING: could not scrub plaintext copies; delete $WORK manually." >&2
        note "IMPORT FAILED: service remains disabled. Only the logs are kept, at $WORK" >&2
        if [[ -e "$STATE/.import-in-progress" ]]; then
            note "The state directory is marked incomplete (.import-in-progress); follow README \"Failure procedure\" before retrying." >&2
        fi
        if [[ -n "$COPY" ]]; then
            note "The state that was replaced is stored encrypted at $COPY (check it with --restore-test)." >&2
        fi
    else
        cleanup
    fi
}
trap import_cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
"$PYTHON" "$KIT_DIR/state.py" install "$WORK/restored" "$STATE" "$ENV_FILE" "$INSTALL_REPLACE" "$INSTALL_FP"
UID_STATE="$(id -u)"
GID_STATE="$(id -g)"
if [[ -z "$TEST_ROOT" ]]; then
    UID_STATE="$(id -u pisobot)"
    GID_STATE="$(id -g pisobot)"
fi
"$PYTHON" "$KIT_DIR/state.py" permissions "$STATE" "$ENV_FILE" "$UID_STATE" "$GID_STATE"
"$PYTHON" "$KIT_DIR/state.py" installed-check "$WORK/restored" "$STATE" "$ENV_FILE"
cd -- "$APP"
if [[ -n "$TEST_ROOT" ]]; then
    env -i PATH="$PATH" HOME="$TEST_ROOT" PYTHONDONTWRITEBYTECODE=1 \
        "$VENV/bin/python" -m unittest discover -s tests > "$WORK/unit-tests.log" 2>&1
    env -i PATH="$PATH" HOME="$TEST_ROOT" PYTHONDONTWRITEBYTECODE=1 STORAGE=local PISOBOT_STATE_DIR="$STATE" \
        "$VENV/bin/python" -m pisobot.watch --once --dry-run > "$WORK/dry-run.log" 2>&1
else
    # Older VPS/Pi installs predate the build account; provisioned Pis use it.
    TEST_USER=pisobot
    if id pisobot-build >/dev/null 2>&1; then
        TEST_USER=pisobot-build
    fi
    systemd-run --quiet --wait --pipe --collect --unit=pisobot-migration-tests \
        -p "User=$TEST_USER" -p "WorkingDirectory=$APP" \
        -p PrivateTmp=true -p PrivateNetwork=true -p ProtectHome=true -p ProtectSystem=strict \
        -p "InaccessiblePaths=$STATE $ENV_FILE" -p NoNewPrivileges=true -p RuntimeMaxSec=30min \
        /usr/bin/env -i PATH=/usr/bin:/bin PYTHONDONTWRITEBYTECODE=1 \
        /bin/bash -euc 'export HOME="$(mktemp -d)" PISOBOT_STATE_DIR="$(mktemp -d)"
            exec "$1" -W ignore::ResourceWarning -m unittest discover -s tests' \
        migration-tests "$VENV/bin/python" > "$WORK/unit-tests.log" 2>&1
    systemd-run --quiet --wait --pipe --collect --unit=pisobot-migration-check \
        -p User=pisobot -p Group=pisobot -p "WorkingDirectory=$APP" \
        -p "EnvironmentFile=$ENV_FILE" -p Environment=PYTHONDONTWRITEBYTECODE=1 \
        -p UMask=0077 -p NoNewPrivileges=true -p ProtectSystem=strict -p ProtectHome=true \
        -p PrivateTmp=true -p RestrictSUIDSGID=true -p "ReadWritePaths=$STATE" \
        -p RuntimeMaxSec=30min -p TimeoutStopSec=180s \
        "$VENV/bin/python" -m pisobot.watch --once --dry-run > "$WORK/dry-run.log" 2>&1
fi
"$PYTHON" "$KIT_DIR/state.py" seen-check "$WORK/restored/state" "$STATE"
"$PYTHON" "$KIT_DIR/state.py" permissions "$STATE" "$ENV_FILE" "$UID_STATE" "$GID_STATE"
"$PYTHON" "$KIT_DIR/state.py" complete-import "$STATE" "$ENV_FILE"
note "IMPORT OK: unit tests and dry-run scan passed; seen state unchanged; permissions applied."
if [[ -n "$COPY" ]]; then
    note "Replaced state remains available only as the encrypted copy $COPY; delete it after the next verified nightly backup."
fi
note "pisobot-watch remains disabled. Follow cutover.md before enabling either host."
