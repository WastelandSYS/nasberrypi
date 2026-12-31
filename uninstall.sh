#!/bin/bash
set -euo pipefail

INSTALL_DIR="${NASBERRY_INSTALL_DIR:-/opt/nasberry}"
BIN_PATH="${NASBERRY_BIN_PATH:-/usr/local/bin/nasberry}"
SYSTEM_BIN_PATH="${NASBERRY_SYSTEM_BIN_PATH:-/usr/bin/nasberry}"
CONFIG_DIR="${NASBERRY_CONFIG_DIR:-/etc/nasberry}"
SMB_CONF="${NASBERRY_SMB_CONF:-/etc/samba/smb.conf}"
MOUNT_POINT="${NASBERRY_MOUNT_POINT:-/mnt/nasberry}"
SHARE_NAME="${NASBERRY_SHARE_NAME:-Public}"
PURGE=false
REMOVE_MOUNT_POINT=false
DRY_RUN=false
ASSUME_YES=false

log() { printf '%s\n' "$*"; }
die() { log "ERROR: $*" >&2; exit 1; }
require_command() { command -v "$1" >/dev/null || die "Required command '$1' was not found."; }
safe_removal_path() {
    local path="$1"
    local expected_name="${2:-}"
    case "$path" in
        ""|/|.) die "Refusing unsafe removal path: ${path:-<empty>}" ;;
        /*) ;;
        *) die "Refusing non-absolute removal path: $path" ;;
    esac
    case "$path" in
        *"/.."|*"/../"*|*"//"*) die "Refusing unsafe removal path: $path" ;;
    esac
    if [ -n "$expected_name" ] && [ "$(basename "$path")" != "$expected_name" ]; then
        die "Refusing unexpected Nasberry path: $path"
    fi
}
safe_mount_point_path() {
    local path="$1"
    safe_removal_path "$path"
    case "$path" in
        /bin|/boot|/dev|/etc|/home|/lib|/lib64|/mnt|/opt|/proc|/root|/run|/sbin|/srv|/sys|/tmp|/usr|/usr/bin|/usr/local|/usr/local/bin|/var)
            die "Refusing unsafe mount-point path: $path"
            ;;
    esac
}
usage() {
    cat <<'EOF'
Usage: sudo ./uninstall.sh [options]

Safely removes Nasberry application files. Storage data is never deleted.

Options:
  --purge               Also remove known Nasberry settings and managed Samba shares
  --remove-mount-point  Remove the mount-point directory only when it is unmounted and empty
  --dry-run             Show actions without changing anything
  --yes                  Skip the confirmation prompt
  -h, --help             Show this help
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --purge) PURGE=true ;;
        --remove-mount-point) REMOVE_MOUNT_POINT=true ;;
        --dry-run) DRY_RUN=true ;;
        --yes) ASSUME_YES=true ;;
        -h|--help) usage; exit 0 ;;
        *) die "Unknown option: $1" ;;
    esac
    shift
done

[ "$EUID" -eq 0 ] || die "Run this uninstaller as root: sudo ./uninstall.sh"
require_command mountpoint
safe_removal_path "$INSTALL_DIR" "nasberry"
safe_removal_path "$BIN_PATH" "nasberry"
safe_removal_path "$SYSTEM_BIN_PATH" "nasberry"
safe_removal_path "$CONFIG_DIR" "nasberry"
safe_mount_point_path "$MOUNT_POINT"
run_action() {
    if "$DRY_RUN"; then
        printf 'Would run:'
        printf ' %q' "$@"
        printf '\n'
    else
        "$@"
    fi
}

remove_command_link() {
    local path="$1"
    local target="$INSTALL_DIR/nasberrypi.py"
    if [ ! -e "$path" ] && [ ! -L "$path" ]; then
        return 0
    fi
    if [ -L "$path" ] && [ "$(readlink "$path")" = "$target" ]; then
        run_action rm -f -- "$path"
        return 0
    fi
    log "WARNING: Not removing $path because it is not Nasberry's command link."
}

remove_known_install_file() {
    local path="$1"
    if [ ! -e "$path" ] && [ ! -L "$path" ]; then
        return 0
    fi
    if [ -d "$path" ] && [ ! -L "$path" ]; then
        log "WARNING: Not removing $path because it is not a Nasberry application file."
        return 0
    fi
    run_action rm -f -- "$path"
}

remove_application_files() {
    if [ ! -e "$INSTALL_DIR" ] && [ ! -L "$INSTALL_DIR" ]; then
        return 0
    fi
    if [ -L "$INSTALL_DIR" ]; then
        log "WARNING: Not removing $INSTALL_DIR because it is a symbolic link."
        return 0
    fi
    if [ ! -d "$INSTALL_DIR" ]; then
        log "WARNING: Not removing $INSTALL_DIR because it is not a directory."
        return 0
    fi

    remove_known_install_file "$INSTALL_DIR/nasberrypi.py"
    remove_known_install_file "$INSTALL_DIR/uninstall.sh"

    if "$DRY_RUN"; then
        log "Would remove $INSTALL_DIR if empty after known Nasberry application files are removed."
    elif rmdir -- "$INSTALL_DIR" 2>/dev/null; then
        :
    else
        log "WARNING: Preserving $INSTALL_DIR because it contains files not removed by Nasberry."
    fi
}

purge_nasberry() {
    require_command python3
    python3 - "$SMB_CONF" "$CONFIG_DIR" "$MOUNT_POINT" "$DRY_RUN" <<'PY'
import configparser
import errno
import fcntl
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
from collections import namedtuple
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import datetime
from pathlib import Path


# BEGIN SAMBA TRANSACTION HELPERS (identical in nasberrypi.py and uninstall.sh)
class SambaFileError(OSError):
    pass


FileSnapshot = namedtuple("FileSnapshot", "data info")


def checked_absolute_path(value):
    path = os.fspath(value)
    if (not path.startswith("/") or path.startswith("//") or path == "/"
            or path != os.path.normpath(path) or any(ord(char) < 32 or ord(char) == 127 for char in path)):
        raise SambaFileError(f"unsafe path: {path!r}")
    return path


@contextmanager
def secure_directory(path, *, trusted=True, missing=False):
    path = os.fspath(path)
    if path != "/":
        path = checked_absolute_path(path)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open("/", flags)
    try:
        parts = path.strip("/").split("/") if path != "/" else ()
        for part in parts:
            try:
                child = os.open(part, flags, dir_fd=fd)
            except FileNotFoundError:
                if not missing:
                    raise
                yield None
                return
            except OSError as exc:
                raise SambaFileError(f"cannot verify directory {path} without following links: {exc}") from exc
            os.close(fd)
            fd = child
            info = os.fstat(fd)
            if trusted and (info.st_uid not in {0, os.geteuid()}
                            or (info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX)):
                raise SambaFileError(f"untrusted directory on path to {path}")
        yield fd
    finally:
        os.close(fd)


def inode(info):
    return info.st_dev, info.st_ino


def file_signature(info):
    return (*inode(info), info.st_mode, info.st_uid, info.st_gid, info.st_nlink,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def regular_file(info):
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1


def read_snapshot(directory, name):
    initial = os.stat(name, dir_fd=directory, follow_symlinks=False)
    if not regular_file(initial):
        raise SambaFileError(f"refusing a link or unsupported file: {name}")
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=directory)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(fd)
        if file_signature(info) != file_signature(initial):
            raise SambaFileError(f"file changed while opening: {name}")
        data = handle.read()
        if (file_signature(os.fstat(fd)) != file_signature(info)
                or file_signature(os.stat(name, dir_fd=directory, follow_symlinks=False)) != file_signature(info)):
            raise SambaFileError(f"file changed while reading: {name}")
    return FileSnapshot(data, info)


def same_snapshot(left, right, *, renamed=False):
    if left.data != right.data:
        return False
    a, b = file_signature(left.info), file_signature(right.info)
    return a[:-1] == b[:-1] if renamed else a == b


class SambaTransaction:
    def __init__(self, path, directory):
        self.directory = directory
        self.path = checked_absolute_path(path)
        self.parent, self.name = os.path.split(self.path)
        self.lock_name = f".{self.name}.nasberry.lock"
        self.lock_fd = None

    @staticmethod
    def safe_lock(info):
        if not regular_file(info) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise SambaFileError("Samba lock must be a private regular file owned by the effective user")

    @contextmanager
    def locked(self):
        # Leave the lock inode in place, including on failure, so waiters and
        # later invocations can't acquire different inodes for the same path.
        info = os.fstat(self.directory)
        if info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise SambaFileError("Samba directory must be writable only by its owner")
        flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        try:
            fd = os.open(self.lock_name, flags | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=self.directory)
        except FileExistsError:
            self.safe_lock(os.stat(self.lock_name, dir_fd=self.directory, follow_symlinks=False))
            fd = os.open(self.lock_name, flags, dir_fd=self.directory)
        try:
            self.lock_fd = fd
            self.guard()
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise SambaFileError("another Nasberry operation holds the Samba lock") from exc
            self.guard()
            yield self
        finally:
            self.lock_fd = None
            os.close(fd)

    def guard(self):
        with secure_directory(self.parent) as current:
            info = os.fstat(current)
            if (inode(info) != inode(os.fstat(self.directory)) or info.st_uid != os.geteuid()
                    or info.st_mode & 0o022):
                raise SambaFileError("Samba directory changed or is not private to its owner")
        lock = os.fstat(self.lock_fd)
        named = os.stat(self.lock_name, dir_fd=self.directory, follow_symlinks=False)
        self.safe_lock(lock)
        self.safe_lock(named)
        if inode(lock) != inode(named):
            raise SambaFileError("Samba lock was replaced during the operation")

    def read_live(self):
        self.guard()
        return read_snapshot(self.directory, self.name)

    def require_live(self, expected):
        if not same_snapshot(self.read_live(), expected):
            raise SambaFileError("Samba configuration changed since it was read; newer bytes were preserved")

    def unlink_own(self, name, info):
        try:
            current = os.stat(name, dir_fd=self.directory, follow_symlinks=False)
            if inode(current) == inode(info):
                os.unlink(name, dir_fd=self.directory)
        except FileNotFoundError:
            pass
        except OSError as exc:
            print(f"WARNING: Could not clean up Samba temporary file {name}: {exc}", file=sys.stderr)

    def write_file(self, name, data, metadata=None):
        self.guard()
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600, dir_fd=self.directory)
        created = os.fstat(fd)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                if metadata is not None:
                    if (created.st_uid, created.st_gid) != (metadata.st_uid, metadata.st_gid):
                        os.fchown(fd, metadata.st_uid, metadata.st_gid)
                    os.fchmod(fd, stat.S_IMODE(metadata.st_mode))
                else:
                    os.fchmod(fd, 0o600)
                os.fsync(fd)
                written = os.fstat(fd)
            verified = read_snapshot(self.directory, name)
            if verified.data != data or file_signature(verified.info) != file_signature(written):
                raise SambaFileError(f"staged Samba file could not be verified: {name}")
            if metadata is None:
                expected = (os.geteuid(), written.st_gid, 0o600)
            else:
                expected = (metadata.st_uid, metadata.st_gid, stat.S_IMODE(metadata.st_mode))
            if (written.st_uid, written.st_gid, stat.S_IMODE(written.st_mode)) != expected:
                raise SambaFileError(f"staged Samba metadata could not be verified: {name}")
            return verified
        except BaseException:
            self.unlink_own(name, created)
            raise

    def backup(self, original, label):
        stamp = datetime.now().strftime("%Y%m%d%H%M%S%f")
        name = f"{self.name}.{label}.{stamp}.{secrets.token_hex(4)}.bak"
        saved = self.write_file(name, original.data)
        try:
            os.fsync(self.directory)
        except OSError as exc:
            raise SambaFileError(f"backup stored at {self.parent}/{name}, directory sync failed: {exc}") from exc
        return name, saved

    @contextmanager
    def staged(self, data, metadata):
        name = f".{self.name}.nasberry.{secrets.token_hex(12)}"
        staged = self.write_file(name, data, metadata)
        try:
            yield name, staged
        finally:
            self.unlink_own(name, staged.info)

    def publish(self, name, staged, expected):
        self.guard()
        if not same_snapshot(read_snapshot(self.directory, name), staged):
            raise SambaFileError("Samba candidate changed after staging")
        self.require_live(expected)
        try:
            os.replace(name, self.name, src_dir_fd=self.directory, dst_dir_fd=self.directory)
        except OSError as exc:
            try:
                unchanged = same_snapshot(self.read_live(), expected)
            except OSError:
                unchanged = False
            if not unchanged:
                raise SambaFileError(f"Samba replacement outcome is unverified: {exc}") from exc
            raise SambaFileError(f"could not atomically replace Samba configuration: {exc}") from exc
        try:
            installed = self.read_live()
            if not same_snapshot(installed, staged, renamed=True):
                raise SambaFileError("live Samba configuration no longer matches the published candidate")
            os.fsync(self.directory)
        except OSError as exc:
            raise SambaFileError(f"Samba was replaced but the result is unverified: {exc}") from exc
        return installed

    def restore(self, backup, saved, published, original):
        verified = read_snapshot(self.directory, backup)
        if not same_snapshot(verified, saved):
            raise SambaFileError("verified Samba backup has changed")
        self.require_live(published)
        with self.staged(verified.data, original.info) as (name, staged):
            return self.publish(name, staged, published)
@contextmanager
def settings_locks(*directories, missing=False):
    # Lock the real settings directories themselves. Purge keeps the lock
    # through all removals and may remove a directory only once it is empty.
    with ExitStack() as stack:
        for path in sorted({os.path.abspath(directory) for directory in directories}):
            fd = stack.enter_context(secure_directory(path, missing=missing))
            if fd is None:
                continue
            info = os.fstat(fd)
            if info.st_uid != os.geteuid() or info.st_mode & 0o022:
                raise SambaFileError(f"settings directory is not private to its owner: {path}")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise SambaFileError(f"another Nasberry operation holds the settings lock: {path}") from exc
        yield


# END SAMBA TRANSACTION HELPERS


def strip_managed_samba(text, mount_point):
    marker_prefix = "# Managed by Nasberry: "
    appliance_header = "# Managed by Nasberry appliance mode. Previous config is saved before replacement."
    appliance_marker = "# Managed by Nasberry appliance mode"
    appliance_begin = "# BEGIN Managed by Nasberry appliance mode"
    appliance_end = "# END Managed by Nasberry appliance mode"
    disable_comment = "# Nasberry appliance mode: disable share"
    shares_begin = "# BEGIN NasberryPi managed shares"
    shares_end = "# END NasberryPi managed shares"
    lines = text.splitlines(keepends=True)
    user_share_limit = "usershare max shares = 0"
    default_public_path = os.path.join(mount_point, "Public")

    def fail(message):
        raise SambaFileError(message)


    def section_name(line):
        match = re.match(r"^\s*\[([^\]]*)\]", line)
        return match[1].strip() if match else None


    def boolean(value):
        value = value.casefold()
        if value in {"yes", "true", "1", "on"}:
            return True
        if value in {"no", "false", "0", "off"}:
            return False
        return None


    def option(line):
        key, separator, value = line.strip().partition("=")
        if not separator or not key or key.startswith(("#", ";")):
            return None
        key, value = " ".join(key.casefold().split()), value.strip()
        if key in {"writable", "writeable", "write ok"}:
            writable = boolean(value)
            return "read only", "no" if writable is True else ("yes" if writable is False else "")
        return key, value

    def marker_bounds(begin_marker, end_marker, label):
        begins = [index for index, line in enumerate(lines) if line.strip() == begin_marker]
        ends = [index for index, line in enumerate(lines) if line.strip() == end_marker]
        if not begins and not ends:
            return None
        if len(begins) != 1 or len(ends) != 1:
            fail(f"{label} markers are malformed")
        begin, end = begins[0], ends[0]
        if begin >= end:
            fail(f"{label} markers are out of order")
        return begin, end


    def add_range(ranges, start, end, label):
        if start >= end:
            fail(f"{label} ownership range is empty")
        for existing_start, existing_end, existing_label in ranges:
            if start < existing_end and existing_start < end:
                fail(f"{label} overlaps {existing_label}")
        ranges.append((start, end, label))


    def section_end(start, *, owned=True):
        end = start + 1
        while end < len(lines) and section_name(lines[end]) is None:
            if owned and ownership_marker(lines[end]):
                break
            end += 1
        if owned:
            while end > start + 1 and (not lines[end - 1].strip() or lines[end - 1].lstrip().startswith(("#", ";"))):
                end -= 1
        return end


    def legacy_marker_name(line):
        stripped = line.strip()
        if stripped == marker_prefix.rstrip():
            return ""
        if stripped.startswith(marker_prefix):
            return stripped[len(marker_prefix):].strip()
        return None


    def ownership_marker(line):
        return legacy_marker_name(line) is not None or line.strip() in {
            shares_begin, shares_end, appliance_begin, appliance_end,
            appliance_header, appliance_marker, disable_comment,
        }


    def marked_share_range(marker_index, share_name):
        section_index = marker_index + 1
        while section_index < len(lines) and not lines[section_index].strip():
            section_index += 1
        found = section_name(lines[section_index]) if section_index < len(lines) else None
        if (not found or found.casefold() != share_name.casefold()
                or found.casefold() in {"global", "homes", "printers", "ipc$", "admin$"}):
            detail = share_name or "<empty>"
            fail(f"legacy Nasberry share marker is ambiguous: {detail}")
        return marker_index, section_end(section_index)


    def contains_index(ranges, index):
        return any(start <= index < end for start, end, _label in ranges)


    def samba_sections_outside(ranges):
        sections = []
        index = 0
        while index < len(lines):
            name = section_name(lines[index])
            if name is None:
                index += 1
                continue
            end = section_end(index, owned=False)
            if not contains_index(ranges, index):
                options, duplicates = {}, set()
                for raw_line in lines[index + 1:end]:
                    parsed = option(raw_line)
                    if parsed is not None:
                        key, value = parsed
                        if key in options:
                            duplicates.add(key)
                        options[key] = value
                sections.append({"name": name, "start": index, "end": section_end(index),
                                 "options": options, "duplicates": duplicates})
            index = end
        return sections


    def section_is_default_public(section):
        options = section["options"]
        path = options.get("path", "")
        return (
            section["name"].casefold() == "public"
            and bool(path) and "%" not in path
            and os.path.abspath(path) == os.path.abspath(default_public_path)
            and not {"path", "read only", "available"} & section["duplicates"]
            and boolean(options.get("read only", "no")) is False
            and boolean(options.get("available", "yes")) is True
        )


    ranges = []
    current_bounds = marker_bounds(shares_begin, shares_end, "NasberryPi managed Samba section")
    if current_bounds is not None:
        add_range(ranges, current_bounds[0], current_bounds[1] + 1, "current NasberryPi managed section")

    legacy_bounds = marker_bounds(appliance_begin, appliance_end, "legacy Nasberry appliance section")
    if legacy_bounds is not None:
        add_range(ranges, legacy_bounds[0], legacy_bounds[1] + 1, "legacy Nasberry appliance section")

    bounded = list(ranges)
    marked_names = set()
    for index, line in enumerate(lines):
        if contains_index(bounded, index):
            continue
        share_name = legacy_marker_name(line)
        if share_name is not None:
            key = share_name.casefold()
            if key in marked_names:
                fail(f"duplicate legacy Nasberry share marker: {share_name}")
            marked_names.add(key)
            start, end = marked_share_range(index, share_name)
            add_range(ranges, start, end, f"legacy Nasberry share {share_name}")

    for index, line in enumerate(lines):
        if contains_index(ranges, index):
            continue
        stripped = line.strip()
        if stripped == disable_comment:
            if (index + 1 >= len(lines) or contains_index(bounded, index + 1)
                    or lines[index + 1].strip().casefold() != "available = no"):
                fail("legacy Nasberry appliance disable marker is ambiguous")
            add_range(ranges, index, index + 2, "legacy Nasberry disable directive")
        elif stripped == appliance_marker:
            fail("standalone legacy Nasberry appliance marker is ambiguous")

    headers = [i for i, line in enumerate(lines)
               if not contains_index(bounded, i) and line.strip() == appliance_header]
    if len(headers) > 1 or (headers and any(section_name(line) for line in lines[:headers[0]])):
        fail("legacy Nasberry appliance header is ambiguous")
    if headers:
        header = headers[0]
        outside = samba_sections_outside(ranges)
        public = [section for section in outside if section["name"].casefold() == "public"]
        if len(public) > 1 or (public and not section_is_default_public(public[0])):
            fail("legacy Nasberry appliance Public share is ambiguous")
        add_range(ranges, header, header + 1, "legacy Nasberry appliance header")
        if public:
            add_range(ranges, public[0]["start"], public[0]["end"], "legacy Nasberry appliance Public share")
        for section in outside:
            if section["name"].casefold() == "global" and section["start"] > header:
                for i in range(section["start"] + 1, section["end"]):
                    if lines[i].strip().casefold() == user_share_limit:
                        add_range(ranges, i, i + 1, "legacy Nasberry usershare limit")
                break

    for i, line in enumerate(lines[:-1]):
        stripped = line.strip()
        if (stripped.endswith("\\") and not stripped.startswith(("#", ";"))
                and contains_index(ranges, i) != contains_index(ranges, i + 1)):
            fail("Samba continuation crosses a Nasberry ownership boundary")
    for i, line in enumerate(lines):
        if section_name(line) is None or not contains_index(ranges, i):
            continue
        for j in range(i + 1, section_end(i, owned=False)):
            if not contains_index(ranges, j) and option(lines[j]) is not None:
                fail("Nasberry share has unowned trailing parameters")

    output = [
        line for index, line in enumerate(lines)
        if not contains_index(ranges, index)
    ]
    return "".join(output)


def decoded_mount_path(value):
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), value)


def purge_mountinfo():
    # Read Linux's actual mount table rather than inferring mount boundaries
    # from device numbers, which cannot distinguish same-device bind mounts.
    try:
        entries = []
        ids = set()
        for line in Path("/proc/self/mountinfo").read_text().splitlines():
            head, tail = line.split(" - ", 1)
            fields = head.split()
            number, parent = int(fields[0]), int(fields[1])
            device = fields[2]
            if (number <= 0 or parent < 0 or number in ids or len(fields) < 6 or len(tail.split()) < 3
                    or not re.fullmatch(r"[0-9]+:[0-9]+", device)):
                raise ValueError("invalid mount entry")
            root, path = (decoded_mount_path(value) for value in (fields[3], fields[4]))
            if not root.startswith("/") or not path.startswith("/"):
                raise ValueError("invalid mount path")
            entries.append((os.path.normpath(path), os.path.normpath(root), device))
            ids.add(number)
        if not any(path == "/" for path, _, _ in entries):
            raise ValueError("missing root mount")
        return entries
    except (OSError, UnicodeError, ValueError, IndexError) as exc:
        raise SambaFileError("purge refused because the Linux mount table could not be verified") from exc


def path_within(path, base):
    return path == base or path.startswith(base.rstrip("/") + "/")


def paths_overlap(a, b):
    return path_within(a, b) or path_within(b, a)


def mount_view(path, mounts):
    ancestors = [item for item in mounts if path_within(path, item[0])]
    length = max(len(item[0]) for item in ancestors)
    winner = [item for item in ancestors if len(item[0]) == length]
    if len(winner) != 1:
        raise SambaFileError(f"purge refused because mount ancestry is ambiguous at {path}")
    point, root, device = winner[0]
    return device, os.path.normpath(os.path.join(root, os.path.relpath(path, point)))


def check_purge_roots(config, storage, mounts):
    if any(path_within(point, config) for point, _, _ in mounts):
        raise SambaFileError(f"purge refused because {config} or its subtree is mounted")
    config_view = mount_view(config, mounts)
    for path in storage:
        if paths_overlap(path, config):
            raise SambaFileError(f"purge refused because configuration and storage overlap at {path}")
        with secure_directory(path, trusted=False, missing=True):
            pass  # Reject symlinks and non-directories along the storage path.
        storage_view = mount_view(path, mounts)
        if config_view[0] == storage_view[0] and paths_overlap(config_view[1], storage_view[1]):
            raise SambaFileError(f"purge refused because configuration and storage share an underlying path at {path}")


def configured_storage_root(config_file):
    parent, name = os.path.split(config_file)
    with secure_directory(parent, missing=True) as directory:
        if directory is None:
            return None
        try:
            os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            return None
        snapshot = read_snapshot(directory, name)
    try:
        config = configparser.ConfigParser(interpolation=None)
        config.read_string(snapshot.data.decode("utf-8"))
        mount = config["nasberry"].get("mount_point", "/mnt/nasberry").strip()
        return checked_absolute_path(mount), snapshot.data, file_signature(snapshot.info)
    except (configparser.Error, UnicodeError, KeyError, OSError) as exc:
        raise SambaFileError(f"purge refused because the configured storage in {config_file} could not be verified: {exc}") from exc


def purge_plan(config, requested_storage):
    mounts = purge_mountinfo()
    storage = {requested_storage}
    check_purge_roots(config, storage, mounts)
    runtime = checked_absolute_path(os.path.expanduser(os.environ.get("NASBERRY_CONFIG_FILE", "/etc/nasberry/config.ini")))
    sources = []
    for config_file in sorted({os.path.join(config, "config.ini"), runtime}):
        observed = configured_storage_root(config_file)
        sources.append((config_file, observed))
        if observed is not None:
            storage.add(observed[0])
    check_purge_roots(config, storage, mounts)
    files = {}
    with secure_directory(config, missing=True) as directory:
        identity = None if directory is None else inode(os.fstat(directory))
        if directory is not None:
            for name in ("config.ini", "shares.json", "applied-shares.json"):
                try:
                    info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if regular_file(info) and info.st_uid == os.geteuid():
                    files[name] = file_signature(info)
    return identity, files, sources, frozenset(storage)


def recheck_purge_plan(config, requested_storage, original):
    if purge_plan(config, requested_storage) != original:
        raise SambaFileError("purge refused because configuration or storage evidence changed")


def remove_purge_settings(config, plan, begin_removal):
    identity, files, _, storage = plan
    if identity is None:
        return
    parent, basename = os.path.split(config)
    with secure_directory(config) as directory, secure_directory(parent) as parent_fd:
        if inode(os.fstat(directory)) != identity or inode(
            os.stat(basename, dir_fd=parent_fd, follow_symlinks=False)
        ) != identity:
            raise SambaFileError("the purge configuration directory was replaced")
        check_purge_roots(config, storage, purge_mountinfo())
        for name, expected in files.items():
            if file_signature(os.stat(name, dir_fd=directory, follow_symlinks=False)) != expected:
                raise SambaFileError(f"refusing to remove changed configuration file {name}")
        for name, expected in files.items():
            if file_signature(os.stat(name, dir_fd=directory, follow_symlinks=False)) != expected:
                raise SambaFileError(f"refusing to remove changed configuration file {name}")
            begin_removal()
            os.unlink(name, dir_fd=directory)
        if inode(os.stat(basename, dir_fd=parent_fd, follow_symlinks=False)) != identity:
            raise SambaFileError("the purge configuration directory changed during removal")
        begin_removal()
        try:
            os.rmdir(basename, dir_fd=parent_fd)
        except OSError as exc:
            if exc.errno not in {errno.ENOTEMPTY, errno.EEXIST}:
                raise
            print(f"WARNING: Preserving {config} and its other contents.")


def purge_reload_samba():
    if shutil.which("systemctl") is None:
        return
    try:
        if subprocess.run(["systemctl", "is-active", "--quiet", "smbd"], check=False,
                          stderr=subprocess.DEVNULL, timeout=15).returncode == 0:
            if subprocess.run(["systemctl", "reload", "smbd"], check=False, timeout=30).returncode:
                print("WARNING: Could not reload smbd; reload it manually.")
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"WARNING: Could not verify Samba reload: {exc}")


def purge(smb, config, requested_storage, dry_run):
    smb = checked_absolute_path(smb)
    config = checked_absolute_path(config)
    requested_storage = checked_absolute_path(requested_storage)
    plan = purge_plan(config, requested_storage)
    parent, name = os.path.split(smb)
    backup_path = None
    publication_started = False
    removal_started = False

    def verify_samba():
        expected = published if changed else original
        if expected is not None:
            transaction.require_live(expected)
            return
        if directory is not None:
            transaction.guard()
        with secure_directory(parent, missing=True) as current:
            if ((current is None) != (directory is None) or
                    (current is not None and inode(os.fstat(current)) != inode(os.fstat(directory)))):
                raise SambaFileError("Samba directory changed since the purge started")
            if current is not None:
                try:
                    os.stat(name, dir_fd=current, follow_symlinks=False)
                except FileNotFoundError:
                    return
                raise SambaFileError("Samba configuration appeared since the purge started")

    def begin_removal():
        nonlocal removal_started
        verify_samba()
        removal_started = True

    try:
        lock_settings = nullcontext() if dry_run else settings_locks(config, missing=True)
        with lock_settings, secure_directory(parent, missing=True) as directory:
            if directory is None:
                session = nullcontext(None)
            elif dry_run:
                session = nullcontext(SambaTransaction(smb, directory))
            else:
                session = SambaTransaction(smb, directory).locked()
            with session as transaction:
                original = None
                if directory is not None:
                    try:
                        os.stat(name, dir_fd=directory, follow_symlinks=False)
                    except FileNotFoundError:
                        pass
                    else:
                        original = read_snapshot(directory, name) if dry_run else transaction.read_live()
                updated = None if original is None else strip_managed_samba(
                    original.data.decode("utf-8"), requested_storage
                ).encode("utf-8")
                changed = original is not None and original.data != updated

                if dry_run:
                    if changed:
                        print(f"Would remove Nasberry-managed Samba settings from {smb} after backup and validation.")
                    for settings_name in plan[1]:
                        print(f"Would remove {config}/{settings_name}.")
                    if plan[0] is not None:
                        print(f"Would remove {config} if empty. Other contents would be preserved.")
                    return

                if changed:
                    if shutil.which("testparm") is None:
                        raise SambaFileError("testparm is required to validate Samba cleanup")
                    backup, saved = transaction.backup(original, "nasberry-uninstall")
                    backup_path = os.path.join(parent, backup)
                    print(f"Preserved previous Samba configuration at {backup_path}")
                    with transaction.staged(updated, original.info) as (candidate, staged):
                        try:
                            result = subprocess.run(["testparm", "-s", os.path.join(parent, candidate)],
                                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                                    check=False, timeout=30)
                        except (OSError, subprocess.TimeoutExpired) as exc:
                            raise SambaFileError(f"Samba candidate validation could not complete: {exc}") from exc
                        if result.returncode:
                            raise SambaFileError("Samba validation failed; live configuration was not changed")
                        recheck_purge_plan(config, requested_storage, plan)
                        publication_started = True
                        published = transaction.publish(candidate, staged, original)
                try:
                    recheck_purge_plan(config, requested_storage, plan)
                    verify_samba()
                    remove_purge_settings(config, plan, begin_removal)
                except OSError as exc:
                    if changed and not removal_started:
                        try:
                            transaction.restore(backup, saved, published, original)
                        except OSError as restore_error:
                            raise SambaFileError(f"{exc}. Automatic Samba restoration failed: {restore_error}") from exc
                        publication_started = False
                        print("Restored the previous Samba configuration after the purge safety check failed.")
                    raise
                verify_samba()
                if changed:
                    print(f"Removed Nasberry-managed Samba share. Backup: {backup_path}")
                    purge_reload_samba()
                elif original is None:
                    print("Samba config not found; skipping managed-share cleanup.")
                else:
                    print("No Nasberry-managed Samba settings found; leaving Samba configuration unchanged.")
    except (OSError, UnicodeError, KeyboardInterrupt) as exc:
        print(f"ERROR: Samba cleanup could not be performed safely. {exc}", file=sys.stderr)
        if backup_path is not None:
            print(f"Preserved backup: {backup_path}", file=sys.stderr)
        if publication_started and backup_path is not None:
            print(f"Compare {smb} with the preserved backup before restoring it. Validate any restore with testparm.",
                  file=sys.stderr)
        if publication_started or removal_started:
            print("Purge did not complete. Verify the live configuration and remaining Nasberry files before retrying.",
                  file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    try:
        purge(sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4] == "true")
    except (OSError, UnicodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
PY
}

log "Nasberry uninstall plan:"
log "  Remove application: $INSTALL_DIR, $BIN_PATH, and $SYSTEM_BIN_PATH"
log "  Purge known settings and managed Samba shares: $PURGE"
log "  Remove empty, unmounted mount point: $REMOVE_MOUNT_POINT"
log "  Storage data will never be deleted."

if ! "$ASSUME_YES" && ! "$DRY_RUN"; then
    read -r -p "Continue? [y/N] " answer
    case "$answer" in y|Y|yes|YES) ;; *) log "Cancelled."; exit 0 ;; esac
fi

# Do not stop Samba or unmount storage automatically: both can disrupt unrelated
# shares or active file operations. The user can take Nasberry offline first.
if mountpoint -q "$MOUNT_POINT" 2>/dev/null; then
    log "WARNING: $MOUNT_POINT is mounted; leaving it and all storage data untouched."
fi

if "$PURGE"; then
    purge_nasberry
else
    log "Preserving configuration in $CONFIG_DIR and Samba configuration."
fi

remove_command_link "$BIN_PATH"
remove_command_link "$SYSTEM_BIN_PATH"
remove_application_files

if "$REMOVE_MOUNT_POINT"; then
    if mountpoint -q "$MOUNT_POINT" 2>/dev/null; then
        log "WARNING: Not removing mounted directory $MOUNT_POINT."
    elif [ -d "$MOUNT_POINT" ] && [ -z "$(find "$MOUNT_POINT" -mindepth 1 -maxdepth 1 -print -quit)" ]; then
        run_action rmdir -- "$MOUNT_POINT"
    elif [ -e "$MOUNT_POINT" ]; then
        log "WARNING: Not removing non-empty mount point $MOUNT_POINT."
    fi
fi

log "Nasberry application uninstall complete."
log "Installed packages were preserved because Samba or utilities may be used by other applications."
