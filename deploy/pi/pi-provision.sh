#!/usr/bin/env bash
set -euo pipefail
# shellcheck source=deploy/pi/common.bash
source "$(dirname -- "$0")/common.bash"

STORAGE_CHOICE=""
RELEASE=""
while (( $# )); do
    case "$1" in
        --dry-run) DRY_RUN=1; shift ;;
        --root-disk) [[ -z "$STORAGE_CHOICE" ]] || die "Choose one storage option"; STORAGE_CHOICE=root-disk; shift ;;
        --release)
            [[ $# -ge 2 && -z "$RELEASE" && "$2" =~ ^[a-f0-9]{40}$ ]] || die "--release needs a full commit SHA."
            RELEASE="$2"; shift 2 ;;
        --state-uuid)
            [[ $# -ge 2 && -z "$STORAGE_CHOICE" ]] || die "--state-uuid requires one UUID and no other storage option"
            STORAGE_CHOICE="$2"; shift 2 ;;
        --help)
            note "Usage: pi-provision.sh [--state-uuid EXT4-UUID | --root-disk] [--release SHA] [--dry-run]"
            note "First run requires a storage choice. Re-runs reuse it. Never formats a disk or starts the bot."
            exit 0 ;;
        *) die "Unknown option: $1" ;;
    esac
done
guard_host
[[ "$ROLE" == pi ]] || die "Provisioning is Pi-only."
[[ -z "$TEST_ROOT" ]] || die "Provisioning cannot run in fake-state mode."
[[ "$STATE" == /var/lib/pisobot && "$ENV_FILE" == /etc/pisobot/pisobot.env &&
   "$APP" == /opt/pisobot/app && "$VENV" == /opt/pisobot/venv ]] || die "Provisioning uses the canonical VPS-compatible paths."
# shellcheck disable=SC1091
source /etc/os-release
if [[ "$ID" == ubuntu && "$VERSION_ID" == 24.04 ]]; then
    PYTHON_VERSION=3.12
    PYTHON_PACKAGES=(python3.12 python3.12-venv)
elif [[ ( "$ID" == debian || "$ID" == raspbian ) && "$VERSION_ID" == 13 ]]; then
    PYTHON_VERSION=3.13
    PYTHON_PACKAGES=(python3 python3-venv)
else
    die "Use Raspberry Pi OS/Debian 13 or Ubuntu Server 24.04 ARM64; see the OS/Python section."
fi
PACKAGES=(ca-certificates age git nodejs openssh-client unattended-upgrades systemd-timesyncd)
if [[ "$PYTHON_VERSION" == 3.13 ]]; then
    PACKAGES+=(chromium)
elif [[ -n "$RELEASE" ]]; then
    die "The release-layout installation requires Raspberry Pi OS Lite/Debian 13."
fi
if [[ -n "$RELEASE" ]]; then
    APP="/opt/pisobot/releases/$RELEASE"
fi
if [[ -f /etc/pisobot/pi-storage ]]; then
    EXISTING="$(cat /etc/pisobot/pi-storage)"
    [[ -z "$STORAGE_CHOICE" || "$STORAGE_CHOICE" == "$EXISTING" ]] || die "Changing existing storage requires a separate stopped-state migration."
    STORAGE_CHOICE="$EXISTING"
fi
[[ -n "$STORAGE_CHOICE" ]] || die "Inspect lsblk; choose --state-uuid for SSD or acknowledge --root-disk."
[[ "$STORAGE_CHOICE" == root-disk ||
   "$STORAGE_CHOICE" =~ ^[a-fA-F0-9]{8}-[a-fA-F0-9]{4}-[a-fA-F0-9]{4}-[a-fA-F0-9]{4}-[a-fA-F0-9]{12}$ ]] ||
    die "Expected an ext4 filesystem UUID, not a device name."
if (( DRY_RUN )); then
    note "Would require any existing watcher stopped/disabled, and a root-owned app checkout."
    note "Would install ${PYTHON_PACKAGES[*]} ${PACKAGES[*]} (no automatic reboot)."
    note "Would create pisobot and pisobot-build, mode-700 state/config; configure storage=$STORAGE_CHOICE without formatting."
    note "Would configure persistent journald, wait for time sync, and generate a host-local age identity if missing."
    [[ -z "$RELEASE" ]] || note "Would point current at $APP and runtime-venv at $VENV."
    note "Would create a Python $PYTHON_VERSION venv, install both requirements files using ARM64 wheels and check Pillow JPEG/PNG."
    note "Would install the VPS unit plus Pi mount/import guards, migration kit and backup timer; leave BOTH disabled."
    exit 0
fi
guard_maintenance
case "$(systemctl show pisobot-watch.service -p LoadState --value)" in
    not-found) ;;
    loaded) guard_stopped disabled ;;
    *) die "Unexpected watcher unit load state; inspect it first." ;;
esac
[[ ! -e "$STATE/.import-in-progress" && ! -e "$STATE/HANDED-OFF-TO-PI" ]] ||
    die "Resolve the incomplete import or fenced handoff before provisioning."
[[ -f "$APP/requirements.txt" && -f "$APP/deploy/vps/pisobot-watch.service" && -d "$APP/tests" ]] ||
    die "Install the source application commit at $APP first."
"$PYTHON" "$KIT_DIR/state.py" secure-dir "$APP"
[[ -z "$(find "$APP" \( ! -user root -o -perm /022 \) -print -quit)" ]] ||
    die "The application checkout must be root-owned and not group/world writable."
if [[ -n "$RELEASE" ]]; then
    [[ "$(revision)" == "$RELEASE" ]] || die "Release HEAD does not match --release."
    [[ -z "$(git -C "$APP" status --porcelain)" && ! -e "$APP/.env" && ! -L "$APP/.env" ]] ||
        die "Release must be clean and must not contain .env."
fi
apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y "${PYTHON_PACKAGES[@]}" "${PACKAGES[@]}"
if [[ "$PYTHON_VERSION" == 3.13 ]]; then
    [[ -x /usr/lib/chromium/chromium ]] || die "Missing Debian Chromium executable at /usr/lib/chromium/chromium."
fi

for account in pisobot pisobot-build; do
    if ! getent group "$account" >/dev/null; then
        groupadd --system "$account"
    fi
    if ! id "$account" >/dev/null 2>&1; then
        useradd --system --gid "$account" --home-dir /nonexistent --shell /usr/sbin/nologin "$account"
    fi
    [[ "$(id -gn "$account")" == "$account" && "$(id -Gn "$account")" == "$account" &&
       "$(id -u "$account")" -lt 1000 && "$(id -u "$account")" -gt 0 &&
       "$(getent passwd "$account" | cut -d: -f7)" == /usr/sbin/nologin ]] ||
        die "Existing $account does not match a dedicated service account."
done
install -d -m 755 /opt/pisobot
install -d -m 700 /etc/pisobot
"$PYTHON" "$KIT_DIR/state.py" secure-dir /etc/pisobot
IDENTITY=/etc/pisobot/backup.agekey
if [[ ! -e "$IDENTITY" && ! -L "$IDENTITY" ]]; then
    # age-keygen writes the public recipient to stderr; keep both streams out of logs.
    age-keygen -o "$IDENTITY" >/dev/null 2>&1 || die "Could not generate the local age identity."
fi
"$PYTHON" "$KIT_DIR/state.py" private-file "$IDENTITY"
if [[ "$STORAGE_CHOICE" != root-disk ]]; then
    DEVICE="$(blkid -U "$STORAGE_CHOICE")"
    [[ -b "$DEVICE" && "$(blkid -s TYPE -o value "$DEVICE")" == ext4 ]] || die "SSD UUID must identify an existing ext4 filesystem."
    if mountpoint -q "$STATE"; then
        [[ "$(findmnt -rn -M "$STATE" -o UUID)" == "$STORAGE_CHOICE" ]] || die "A different disk is mounted at the state directory."
    else
        [[ ! -d "$STATE" || -z "$(find "$STATE" -mindepth 1 -maxdepth 1 -print -quit)" ]] ||
            die "State directory is not empty; refusing to hide existing state under a mount."
        if findmnt -rn -S "UUID=$STORAGE_CHOICE" >/dev/null; then
            die "SSD is mounted elsewhere; unmount it deliberately before provisioning."
        fi
    fi
    FSTAB_LINE="UUID=$STORAGE_CHOICE /var/lib/pisobot ext4 defaults,noatime,nofail,x-systemd.device-timeout=30s 0 2"
    OLD_LINE="$(awk '$1 !~ /^#/ && $2 == "/var/lib/pisobot" {print}' /etc/fstab)"
    [[ -z "$OLD_LINE" || "$OLD_LINE" == "$FSTAB_LINE" ]] || die "Existing fstab entry conflicts; review it manually."
    if [[ -z "$OLD_LINE" ]]; then
        printf '%s\n' "$FSTAB_LINE" >> /etc/fstab
    fi
    install -d -m 700 "$STATE"
    systemctl daemon-reload
    if ! mountpoint -q "$STATE"; then
        mount "$STATE"
    fi
    [[ "$(findmnt -rn -M "$STATE" -o UUID)" == "$STORAGE_CHOICE" ]] || die "SSD mount verification failed."
else
    if mountpoint -q "$STATE"; then
        die "--root-disk refuses a separate state mount; select its UUID instead."
    fi
    note "State will use the root filesystem. If it is on microSD, use a high-endurance card and nightly off-box backups."
fi
install -d -o pisobot -g pisobot -m 700 "$STATE"
printf '%s\n' "$STORAGE_CHOICE" > /etc/pisobot/pi-storage
chmod 600 /etc/pisobot/pi-storage

(
    umask 022
    if [[ ! -e "$VENV" && ! -L "$VENV" ]]; then
        "/usr/bin/python$PYTHON_VERSION" -m venv "$VENV"
    fi
    "$PYTHON" "$KIT_DIR/state.py" secure-dir "$VENV"
    "$VENV/bin/python" -c "import sys; assert sys.version_info[:2] == tuple(map(int, '$PYTHON_VERSION'.split('.'))), 'Existing venv has the wrong Python version'"
    "$VENV/bin/python" -m pip install --only-binary=:all: -r "$APP/requirements.txt" -r "$APP/requirements-extract.txt"
    "$VENV/bin/python" -m pip check
    "$VENV/bin/python" -c 'import anthropic'
)
cd -- "$APP"
runuser -u pisobot -- "$VENV/bin/python" - <<'PY'
from io import BytesIO
from PIL import Image, features
assert features.check("jpg") and features.check("zlib"), "Pillow JPEG/PNG support missing"
for fmt in ("JPEG", "PNG"):
    data = BytesIO()
    Image.new("RGB", (4, 4), "red").save(data, format=fmt)
    data.seek(0)
    with Image.open(data) as image:
        image.load()
        assert image.size == (4, 4)
print("Pillow JPEG/PNG encode/decode OK as pisobot")
PY

cat > /etc/apt/apt.conf.d/52pisobot-periodic <<'CONF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
Unattended-Upgrade::Automatic-Reboot "false";
CONF
chmod 644 /etc/apt/apt.conf.d/52pisobot-periodic
systemctl enable --now apt-daily.timer apt-daily-upgrade.timer
install -d -m 755 /etc/systemd/journald.conf.d
install -m 644 /dev/stdin /etc/systemd/journald.conf.d/90-pisobot-persistent.conf <<'CONF'
[Journal]
Storage=persistent
SystemMaxUse=64M
SystemMaxFileSize=8M
CONF
systemctl restart systemd-journald.service
journalctl --flush
systemctl enable --now systemd-timesyncd.service
timedatectl set-ntp true
timeout 120s systemctl start systemd-time-wait-sync.service
[[ "$(timedatectl show -p NTPSynchronized --value)" == yes ]] || die "Clock is not synchronized; fix NTP/network and re-run."

install -m 644 "$APP/deploy/vps/pisobot-watch.service" /etc/systemd/system/pisobot-watch.service
install -d -m 755 /etc/systemd/system/pisobot-watch.service.d
cat > /etc/systemd/system/pisobot-watch.service.d/pi.conf <<'UNIT'
[Unit]
Wants=time-sync.target systemd-time-wait-sync.service
After=time-sync.target systemd-time-wait-sync.service
RequiresMountsFor=/var/lib/pisobot
ConditionPathExists=!/var/lib/pisobot/.import-in-progress
ConditionPathExists=!/var/lib/pisobot/HANDED-OFF-TO-PI

[Service]
ExecStartPre=/usr/bin/test ! -e /var/lib/pisobot/.import-in-progress
ExecStartPre=/usr/bin/test ! -e /var/lib/pisobot/HANDED-OFF-TO-PI
UNIT
if [[ "$STORAGE_CHOICE" != root-disk ]]; then
    cat >> /etc/systemd/system/pisobot-watch.service.d/pi.conf <<'UNIT'

[Unit]
BindsTo=var-lib-pisobot.mount
After=var-lib-pisobot.mount
ConditionPathIsMountPoint=/var/lib/pisobot
UNIT
fi
chmod 644 /etc/systemd/system/pisobot-watch.service.d/pi.conf
if [[ "$PYTHON_VERSION" == 3.13 ]]; then
    install -m 644 "$KIT_DIR/pisobot-watch-openrent.conf" /etc/systemd/system/pisobot-watch.service.d/openrent.conf
fi
if [[ -n "$RELEASE" ]]; then
    link_release() {
        if [[ -e "$1" || -L "$1" ]]; then
            [[ -L "$1" && "$(readlink -- "$1")" == "$2" ]] || die "Refusing to replace existing $1."
        else
            ln -s -- "$2" "$1"
        fi
    }
    link_release /opt/pisobot/current "$APP"
    link_release /opt/pisobot/runtime-venv "$VENV"
    install -m 644 /dev/stdin /etc/systemd/system/pisobot-watch.service.d/00-release-layout.conf <<'UNIT'
[Service]
WorkingDirectory=/opt/pisobot/current
ExecStart=
ExecStart=/opt/pisobot/runtime-venv/bin/python -m pisobot.watch
UNIT
    install -d -m 755 /etc/systemd/system/pisobot-backup.service.d
    install -m 644 /dev/stdin /etc/systemd/system/pisobot-backup.service.d/00-release-layout.conf <<'UNIT'
[Service]
Environment=PISOBOT_APP_DIR=/opt/pisobot/current
Environment=PISOBOT_VENV_DIR=/opt/pisobot/runtime-venv
Environment=PISOBOT_PYTHON=/usr/bin/python3
UNIT
fi
install -d -m 755 /opt/pisobot/migration
if [[ "$KIT_DIR" != /opt/pisobot/migration ]]; then
    for file in common.bash state.py pi-provision.sh vps-export.sh pi-import.sh nightly-backup.sh backup-offbox.sh README.md cutover.md pi5-move.md pisobot-backup.service pisobot-backup.timer pisobot-vps-handoff.conf pisobot-watch-openrent.conf; do
        install -m 644 "$KIT_DIR/$file" "/opt/pisobot/migration/$file"
    done
    install -m 755 "$KIT_DIR/backup-for-deploy.sh" /opt/pisobot/migration/backup-for-deploy.sh
fi
install -m 644 "$KIT_DIR/pisobot-backup.service" "$KIT_DIR/pisobot-backup.timer" /etc/systemd/system/
systemctl daemon-reload
systemctl disable pisobot-watch.service
systemctl disable --now pisobot-backup.timer
note "PROVISION OK: watcher and backup timer are disabled. Configuration/state will come from encrypted import."
