#!/usr/bin/env bash
set -euo pipefail
PISOBOT_HOST_ROLE="${PISOBOT_HOST_ROLE:-vps}"
# shellcheck source=deploy/pi/common.bash
source "$(dirname -- "$0")/common.bash"

ARCHIVE="${PISOBOT_ARCHIVE:-}"
FINAL=0
QUIESCED=0
DEST_HOST=""
DEST_RECIPIENT=""
while (( $# )); do
    case "$1" in
        --dry-run) DRY_RUN=1; shift ;;
        --final) FINAL=1; QUIESCED=1; shift ;;
        --quiesced) QUIESCED=1; shift ;;
        --archive) [[ $# -ge 2 ]] || die "--archive needs a path"; ARCHIVE="$2"; shift 2 ;;
        --destination) [[ $# -ge 2 && -n "$2" ]] || die "--destination needs a hostname"; DEST_HOST="$2"; shift 2 ;;
        --destination-recipient) [[ $# -ge 2 && -n "$2" ]] || die "--destination-recipient needs a file"; DEST_RECIPIENT="$2"; shift 2 ;;
        --help)
            note "Usage: vps-export.sh --archive /absolute/file.age [--final|--quiesced] [--dry-run]"
            note "Required: PISOBOT_EXPECT_HOST, PISOBOT_EXPECT_ARCH (VPS), PISOBOT_AGE_RECIPIENTS."
            note "Pi-to-Pi: set PISOBOT_HOST_ROLE=pi and PISOBOT_EXPECT_ARCH=aarch64;"
            note "add --destination HOST --destination-recipient PUBLIC_FILE to --quiesced or --final."
            note "--final fences source state under the application locks, even if export later fails."
            note "Install the handoff drop-in first; see cutover.md for failed-export recovery."
            exit 0 ;;
        *) die "Unknown option: $1" ;;
    esac
done
guard_host
RECIPIENT_OPTS=()
if [[ -n "$DEST_HOST" || -n "$DEST_RECIPIENT" ]]; then
    [[ "$ROLE" == pi && "$QUIESCED" == 1 && -n "$DEST_HOST" && -n "$DEST_RECIPIENT" ]] ||
        die "Pi peer transfer requires Pi role, both destination options, and --quiesced or --final."
    [[ -n "${PISOBOT_EXPECT_ARCH:-}" ]] || die "Set PISOBOT_EXPECT_ARCH for Pi peer transfer."
    guard_peer "$DEST_HOST"
    guard_test_paths "$DEST_RECIPIENT"
    RECIPIENT="$("$PYTHON" "$KIT_DIR/state.py" age-recipient "$DEST_RECIPIENT")"
    RECIPIENT_OPTS=(-r "$RECIPIENT")
fi
[[ "$ARCHIVE" == /*.age ]] || die "Choose an absolute .age archive path."
[[ -n "${PISOBOT_AGE_RECIPIENTS:-}" ]] || die "Set PISOBOT_AGE_RECIPIENTS to an age public recipients file."
guard_test_paths "$ARCHIVE" "$PISOBOT_AGE_RECIPIENTS"
if (( DRY_RUN )); then
    note "Would verify host/storage, source commit and loaded startup guards; dry-run changes nothing."
    note "A final Pi peer transfer stops/disables the source; other final exports require it already disabled/masked."
    note "Would reject app .env and untracked non-ignored files; --final checks the loaded systemd handoff fence."
    note "For --final, would persist HANDED-OFF-TO-PI under application locks before snapshotting."
    note "Would retain that startup fence on later failure; see cutover.md for recovery."
    note "Would snapshot ALL SQLite databases via online backup, copy JSON/users/tiles and private env."
    note "Would encrypt to $ARCHIVE using the recipients file; publish a digest-only .sha256 sidecar."
    note "Would omit WAL/SHM/journal/lock/pending files. No credentials read in --dry-run."
    exit 0
fi
need age
need git
guard_storage
[[ ! -e "$APP/.env" && ! -L "$APP/.env" ]] ||
    die "Application .env exists; consolidate effective configuration into the exported environment file first."
if ! UNTRACKED="$(git -c safe.directory="$APP" -C "$APP" ls-files --others --exclude-standard)"; then
    die "Cannot inspect untracked application files."
fi
[[ -z "$UNTRACKED" ]] || die "Application has untracked non-ignored files; inspect and resolve them before export."
[[ ! -e "$ARCHIVE" && ! -L "$ARCHIVE" && ! -e "$ARCHIVE.sha256" && ! -L "$ARCHIVE.sha256" ]] ||
    die "Output already exists; choose a fresh name (no overwrite)."
[[ -d "$(dirname -- "$ARCHIVE")" && ! -L "$(dirname -- "$ARCHIVE")" ]] || die "Create the private output directory first."
[[ -f "$PISOBOT_AGE_RECIPIENTS" ]] || die "Recipients file is missing."
[[ ! -e "$STATE/.import-in-progress" ]] || die "State has an incomplete import; resolve it first."
REVISION="$(revision)"
if (( FINAL )); then
    guard_maintenance
    guard_fence
    if [[ -n "$DEST_HOST" && -z "$TEST_ROOT" ]]; then
        age --encrypt -R "$PISOBOT_AGE_RECIPIENTS" "${RECIPIENT_OPTS[@]}" </dev/null >/dev/null 2>&1 ||
            die "Check the public recipient files before stopping the source."
        systemctl disable --now pisobot-watch.service
    fi
    guard_stopped fenced
    note "FINAL EXPORT: a fail-closed handoff fence is established under application locks."
    note "It remains on any later failure; do not restart either host without the cutover.md recovery checks."
elif (( QUIESCED )); then
    guard_stopped
else
    note "LIVE EXPORT: each SQLite DB is consistent; DB/JSON files are NOT one cross-file transaction."
    note "This rehearsal snapshot cannot be used for cutover. Use --final after stopping and disabling."
fi
make_work
"$PYTHON" "$KIT_DIR/state.py" snapshot "$STATE" "$ENV_FILE" "$WORK/snapshot" \
    "$REVISION" "$PISOBOT_EXPECT_HOST" "$QUIESCED" "$FINAL" "$DEST_HOST"
"$PYTHON" "$KIT_DIR/state.py" pack "$WORK/snapshot" |
    age --encrypt -R "$PISOBOT_AGE_RECIPIENTS" ${RECIPIENT_OPTS[@]+"${RECIPIENT_OPTS[@]}"} -o "$WORK/export.age"
# noclobber also protects a simultaneous export to the same filename.
(set -C; cat "$WORK/export.age" > "$ARCHIVE")
"$PYTHON" "$KIT_DIR/state.py" checksum-write "$ARCHIVE"
if (( FINAL )); then
    "$PYTHON" "$KIT_DIR/state.py" persist "$ARCHIVE" "$ARCHIVE.sha256"
    note "Source marked HANDED-OFF-TO-PI; keep its handoff drop-in installed until deliberate rollback."
fi
note "Encrypted export complete. Transfer only the .age archive and .sha256 sidecar."
