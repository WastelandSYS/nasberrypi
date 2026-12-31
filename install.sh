#!/bin/bash
set -euo pipefail

INSTALL_DIR="/opt/nasberry"
APP_PATH="$INSTALL_DIR/nasberrypi.py"
BIN_PATH="/usr/local/bin/nasberry"
SYSTEM_BIN_PATH="/usr/bin/nasberry"
MOUNT_POINT="${NASBERRY_MOUNT_POINT:-/mnt/nasberry}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

log() { printf '%s\n' "$*"; }
die() { log "ERROR: $*" >&2; exit 1; }
# Every existing component must be a real directory. For install and launcher
# paths their owners must control edits to those directories.
check_directory_path() {
    local path="$1" allow_missing="$2" owned="$3" part current="" uid mode
    [[ "$path" = /* && "$path" != / && "$path" != */ && "$path" != *//* && "$path" != *[[:cntrl:]]* ]] ||
        die "Refusing unsafe directory path: $path"
    local -a parts
    IFS=/ read -r -a parts <<< "${path#/}"
    for part in "${parts[@]}"; do
        [[ "$part" != . && "$part" != .. ]] || die "Refusing noncanonical directory path: $path"
    done
    for part in "${parts[@]}"; do
        current="$current/$part"
        [ ! -L "$current" ] || die "Refusing symbolic link in directory path: $current"
        if [ ! -e "$current" ]; then
            "$allow_missing" && return 0
            die "Required directory does not exist: $current"
        fi
        [ -d "$current" ] || die "Refusing non-directory: $current"
        if "$owned"; then
            read -r uid mode < <(stat -c '%u %a' -- "$current") || die "Could not verify directory: $current"
            [[ "$uid" = "$EUID" && "$mode" =~ ^[0-7]+$ ]] && (( (8#$mode & 022) == 0 )) ||
                die "Refusing unowned or writable-by-others directory: $current"
        fi
    done
}

check_command_link() {
    local link_path="$1" target
    check_directory_path "${link_path%/*}" false true
    if [ -e "$link_path" ] || [ -L "$link_path" ]; then
        [ -L "$link_path" ] && target="$(readlink -n -- "$link_path" && printf .)" &&
            [ "$target" = "$APP_PATH." ] || die "Refusing existing command: $link_path"
    fi
}

check_application_file() {
    local path="$1" uid mode links
    [ ! -L "$path" ] || die "Refusing symbolic link at application destination: $path"
    if [ -e "$path" ]; then
        [ -f "$path" ] || die "Refusing non-file application destination: $path"
        read -r uid mode links < <(stat -c '%u %a %h' -- "$path") ||
            die "Could not verify application destination: $path"
        [[ "$uid" = "$EUID" && "$mode" =~ ^[0-7]+$ && "$links" = 1 ]] &&
            (( (8#$mode & 022) == 0 )) || die "Refusing unsafe application destination: $path"
    fi
}

installer_preflight() {
    check_command_link "$BIN_PATH"
    check_command_link "$SYSTEM_BIN_PATH"
    check_directory_path "${INSTALL_DIR%/*}" false true
    check_directory_path "$INSTALL_DIR" true true
    check_application_file "$APP_PATH"
    check_application_file "$INSTALL_DIR/uninstall.sh"
    check_directory_path "$MOUNT_POINT" true false
    if [ ! -e "$MOUNT_POINT" ]; then
        # Only create a leaf under an existing, trusted parent.
        check_directory_path "${MOUNT_POINT%/*}" false true
    fi
}

install_command_link() {
    local link_path="$1"
    check_command_link "$link_path"
    if [ ! -L "$link_path" ]; then
        ln -sT -- "$APP_PATH" "$link_path" || die "Could not create command without overwriting: $link_path"
    fi
}

install_application_file() (
    local source="$1" destination="$2" staged replacing=false
    staged="$(mktemp -- "$INSTALL_DIR/.nasberry-install.XXXXXXXX")"
    trap 'rm -f -- "$staged"' EXIT
    install -m 755 -- "$source" "$staged"
    if [ -e "$destination" ]; then
        replacing=true
    fi
    installer_preflight
    if "$replacing"; then
        mv -fT -- "$staged" "$destination"
    else
        mv -nT -- "$staged" "$destination"
        [ ! -e "$staged" ] || die "Application destination appeared during install: $destination"
    fi
)

publish_installation() {
    installer_preflight
    if [ ! -d "$INSTALL_DIR" ]; then
        mkdir -m 755 -- "$INSTALL_DIR"
    fi
    if [ ! -d "$MOUNT_POINT" ]; then
        mkdir -m 755 -- "$MOUNT_POINT"
    fi
    install_application_file "$SCRIPT_DIR/nasberrypi.py" "$APP_PATH"
    install_application_file "$SCRIPT_DIR/uninstall.sh" "$INSTALL_DIR/uninstall.sh"
    install_command_link "$BIN_PATH"
    # sudo's secure_path commonly omits /usr/local/bin, including on some Kali
    # installations. Retain both the conventional and compatibility links.
    install_command_link "$SYSTEM_BIN_PATH"
}

[ "$EUID" -eq 0 ] || die "Run this installer as root: sudo ./install.sh"

if [ "${1:-}" = "--uninstall" ]; then
    shift
    if [ -x "$SCRIPT_DIR/uninstall.sh" ]; then
        exec "$SCRIPT_DIR/uninstall.sh" "$@"
    elif [ -x "$INSTALL_DIR/uninstall.sh" ]; then
        exec "$INSTALL_DIR/uninstall.sh" "$@"
    fi
    die "uninstall.sh was not found; download it beside install.sh and try again"
fi

command -v apt-get >/dev/null || die "This installer currently supports Debian, Ubuntu, and Raspberry Pi OS (apt-get required)."
[ -f "$SCRIPT_DIR/nasberrypi.py" ] || die "nasberrypi.py was not found beside install.sh"
[ -f "$SCRIPT_DIR/uninstall.sh" ] || die "uninstall.sh was not found beside install.sh"

installer_preflight

log "Installing Nasberry dependencies..."
apt-get update
apt-get install -y python3 samba cifs-utils util-linux iproute2

for required_command in python3 smbd testparm smbpasswd pdbedit mount mountpoint lsblk ip; do
    command -v "$required_command" >/dev/null || die "Required command '$required_command' is still missing after dependency installation."
done
python3 "$SCRIPT_DIR/nasberrypi.py" --version >/dev/null || die "nasberrypi.py failed its pre-installation version check."

publish_installation
hash -r

log ""
log "Nasberry installation complete."
log "  Application: $APP_PATH"
log "  Command:     $BIN_PATH"
log "  Sudo command compatibility: $SYSTEM_BIN_PATH"
log "  Mount point: $MOUNT_POINT"
log "  Version:     $("$BIN_PATH" --version)"
log "  Source:      $SCRIPT_DIR"
log ""
log "Next step: run 'sudo nasberry setup' to select a drive, create a PIN, and configure Samba."
