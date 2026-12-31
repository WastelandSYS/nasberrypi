#!/usr/bin/env python3

# =========================================================
# nasberrypi
# NASBERRY NETWORK STORAGE SYSTEM 
#
# Copyright (c) 2026 WastelandSYS
# Licensed under GPLv3
# =========================================================

import argparse
import configparser
import fcntl
import getpass
import hashlib
import hmac
import ipaddress
import json
import os
import pwd
import re
import secrets
import select
import shutil
import socket
import stat
import subprocess
import sys
import termios
import tempfile
import textwrap
import tty
import time
from collections import namedtuple
from contextlib import ExitStack, contextmanager
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

APP_VERSION = "0.4.1"
DASHBOARD_STATUS_TTL = 1.0
SERVICE_UNCHECKED = object()
SETTINGS_UNCHECKED = object()
DEFAULT_CONFIG_FILE = "/etc/nasberry/config.ini" if os.geteuid() == 0 else "~/.config/nasberry/config.ini"
CONFIG_FILE = Path(os.path.expanduser(os.environ.get("NASBERRY_CONFIG_FILE", DEFAULT_CONFIG_FILE)))
DEFAULT_SHARES_FILE = "/etc/nasberry/shares.json" if os.geteuid() == 0 else "~/.config/nasberry/shares.json"
SHARES_FILE = Path(os.path.expanduser(os.environ.get("NASBERRY_SHARES_FILE", DEFAULT_SHARES_FILE)))
SAMBA_CONFIG_FILE = Path("/etc/samba/smb.conf")
NASBERRY_SAMBA_BEGIN = "# BEGIN NasberryPi managed shares"
NASBERRY_SAMBA_END = "# END NasberryPi managed shares"
LEGACY_SAMBA_SHARE_PREFIX = "# Managed by Nasberry: "
LEGACY_APPLIANCE_HEADER = "# Managed by Nasberry appliance mode. Previous config is saved before replacement."
LEGACY_APPLIANCE_MARKER = "# Managed by Nasberry appliance mode"
LEGACY_APPLIANCE_BEGIN = "# BEGIN Managed by Nasberry appliance mode"
LEGACY_APPLIANCE_END = "# END Managed by Nasberry appliance mode"
LEGACY_APPLIANCE_DISABLE_COMMENT = "# Nasberry appliance mode: disable share"
LEGACY_APPLIANCE_USER_SHARE_LIMIT = "usershare max shares = 0"
DEFAULTS = {
    "device": "/dev/disk/by-label/NasberryDRV",
    "mount_point": "/mnt/nasberry",
    "share_name": "Public",
    "share_user": "",
    "samba_service": "smbd",
    "samba_services": "smbd,nmbd,winbind",
    "state_file": "~/.nasberry_state.log",
    "check_delay": "2",
    "safe_mode_on_start": "false",
    "pin_hash": "",
}


class ConfigError(Exception):
    pass


def default_config():
    loaded = configparser.ConfigParser(interpolation=None)
    loaded["nasberry"] = DEFAULTS.copy()
    return loaded


def has_control_character(value):
    return any(ord(character) < 32 or character == "\x7f" for character in value)


def parse_config_bool(value, name):
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"invalid {name} value: {value!r}")


def parse_config_delay(value):
    try:
        parsed = int(value)
    except ValueError as exc:
        raise ConfigError(f"invalid check_delay value: {value!r}") from exc
    if parsed < 0:
        raise ConfigError("invalid check_delay value: must be >= 0")
    return parsed


def validate_path_value(value, name, absolute=False, reject_root=False):
    if not value or has_control_character(value):
        raise ConfigError(f"invalid {name} value")
    if absolute and not os.path.isabs(value):
        raise ConfigError(f"invalid {name} value: must be an absolute path")
    if reject_root and os.path.abspath(value) == os.path.sep:
        raise ConfigError(f"invalid {name} value: must not be /")
    return value


def validate_device_path(value):
    validate_path_value(value, "device", absolute=True, reject_root=True)
    if value.startswith("//") or value != os.path.normpath(value):
        raise ConfigError("invalid device value: use a normalized absolute device path")
    return value


def valid_share_user_value(value):
    return bool(value) and not any(
        character.isspace() or character in "[]#;=,"
        for character in value
    )


def valid_service_token(value):
    return bool(value) and not value.startswith("-") and not has_control_character(value) and all(
        character.isalnum() or character in "_.@:-"
        for character in value
    )


def validate_config_section(section, path):
    for name in section:
        value = section[name]
        if name == "check_delay":
            parse_config_delay(value)
        elif name == "safe_mode_on_start":
            parse_config_bool(value, name)
        elif name == "mount_point":
            validate_path_value(value, name, absolute=True, reject_root=True)
        elif name == "device":
            validate_device_path(value)
        elif name == "share_user":
            if value and not valid_share_user_value(value):
                raise ConfigError(f"invalid share_user value in {path}")
        elif name == "samba_service":
            if not valid_service_token(value):
                raise ConfigError(f"invalid samba_service value in {path}")
        elif name == "samba_services":
            services = [item.strip() for item in value.split(",")]
            if not services or not any(services):
                raise ConfigError(f"invalid samba_services value in {path}")
            for service in services:
                if not valid_service_token(service):
                    raise ConfigError(f"invalid samba_services value in {path}")
        elif name == "state_file":
            validate_path_value(value, name)
        elif name == "share_name":
            if has_control_character(value):
                raise ConfigError(f"invalid share_name value in {path}")


def merge_config_defaults(parsed):
    loaded = configparser.ConfigParser(interpolation=None)
    for section in parsed.sections():
        loaded.add_section(section)
        for key, value in parsed.items(section, raw=True):
            loaded[section][key] = value
    for key, value in DEFAULTS.items():
        if key not in loaded["nasberry"]:
            loaded["nasberry"][key] = value
    return loaded


def load_config_with_status(path, *, remember=False):
    global settings_origin, parsed_stop_service
    parsed = configparser.ConfigParser(interpolation=None)
    if remember:
        settings_origin = path, None
        parsed_stop_service = None
    try:
        with path.open("rb") as handle:
            content = handle.read()
        parsed.read_string(content.decode("utf-8"))
        if remember:
            settings_origin = path, content
    except FileNotFoundError:
        return default_config(), "missing", f"not configured: {path}"
    except (OSError, UnicodeError, configparser.Error) as exc:
        return default_config(), "invalid", f"invalid configuration {path}: {exc}"
    if not parsed.has_section("nasberry"):
        return default_config(), "invalid", f"configuration {path} is missing [nasberry]"
    if remember:
        explicit = parsed._sections["nasberry"].get("samba_service")
        if valid_service_token(explicit):
            parsed_stop_service = explicit
    try:
        validate_config_section(parsed["nasberry"], path)
        loaded = merge_config_defaults(parsed)
    except ConfigError as exc:
        return default_config(), "invalid", f"invalid configuration {path}: {exc}"
    if "device" not in parsed._sections["nasberry"]:
        # A DEFAULT directive cannot select this installation's storage.
        loaded["nasberry"].pop("device", None)
        return loaded, "incomplete", f"configuration {path} has no explicit storage device"
    return loaded, "valid", None


def load_config(path):
    return load_config_with_status(path)[0]


state = {"running": True}
config, CONFIG_STATUS, CONFIG_ERROR = load_config_with_status(CONFIG_FILE, remember=True)
settings = config["nasberry"]
CONFIG_RUNTIME_ERROR = None


def publish_config_from_disk():
    global config, settings, CONFIG_STATUS, CONFIG_ERROR
    config, CONFIG_STATUS, CONFIG_ERROR = load_config_with_status(CONFIG_FILE, remember=True)
    settings = config["nasberry"]
    refresh_settings()
    return config_ready()


def setting(name, env_name=None):
    return os.environ.get(env_name or f"NASBERRY_{name.upper()}", settings.get(name, DEFAULTS[name]))


def apply_default_runtime_settings():
    global DEVICE, MOUNT_POINT, SHARE_NAME, SHARE_USER, SAMBA_SERVICE, SAMBA_SERVICES, STATE_FILE, CHECK_DELAY, SAFE_MODE_ON_START
    DEVICE = ""
    MOUNT_POINT = DEFAULTS["mount_point"]
    SHARE_NAME = DEFAULTS["share_name"]
    SHARE_USER = DEFAULTS["share_user"]
    SAMBA_SERVICE = DEFAULTS["samba_service"]
    SAMBA_SERVICES = [item.strip() for item in DEFAULTS["samba_services"].split(",") if item.strip()]
    STATE_FILE = os.path.expanduser(DEFAULTS["state_file"])
    CHECK_DELAY = parse_config_delay(DEFAULTS["check_delay"])
    SAFE_MODE_ON_START = parse_config_bool(DEFAULTS["safe_mode_on_start"], "safe_mode_on_start")


def refresh_settings():
    global DEVICE, MOUNT_POINT, SHARE_NAME, SHARE_USER, SAMBA_SERVICE, SAMBA_SERVICES, STATE_FILE, CHECK_DELAY, SAFE_MODE_ON_START, CONFIG_RUNTIME_ERROR
    try:
        device = os.environ.get("NASBERRY_DEVICE", settings.get("device"))
        DEVICE = validate_device_path(device) if device and CONFIG_STATUS == "valid" else ""
        if CONFIG_STATUS == "valid" and not DEVICE:
            raise ConfigError("invalid device value: missing configured storage identity")
        MOUNT_POINT = validate_path_value(setting("mount_point"), "mount_point", absolute=True, reject_root=True)
        SHARE_NAME = setting("share_name")
        if has_control_character(SHARE_NAME):
            raise ConfigError("invalid share_name value")
        SHARE_USER = setting("share_user")
        if SHARE_USER and not valid_share_user_value(SHARE_USER):
            raise ConfigError("invalid share_user value")
        SAMBA_SERVICE = setting("samba_service")
        if not valid_service_token(SAMBA_SERVICE):
            raise ConfigError("invalid samba_service value")
        raw_services = setting("samba_services")
        SAMBA_SERVICES = [item.strip() for item in raw_services.split(",") if item.strip()]
        if not SAMBA_SERVICES or not all(valid_service_token(item) for item in SAMBA_SERVICES):
            raise ConfigError("invalid samba_services value")
        STATE_FILE = os.path.expanduser(validate_path_value(setting("state_file"), "state_file"))
        CHECK_DELAY = parse_config_delay(setting("check_delay"))
        SAFE_MODE_ON_START = parse_config_bool(setting("safe_mode_on_start"), "safe_mode_on_start")
        CONFIG_RUNTIME_ERROR = None
    except ConfigError as exc:
        CONFIG_RUNTIME_ERROR = f"invalid runtime configuration override: {exc}"
        apply_default_runtime_settings()


refresh_settings()


def log(msg):
    if msg.startswith("✔"):
        msg = styled(msg, "1", "32")
    elif msg.startswith("✖"):
        msg = styled(msg, "1", "31")
    elif msg.startswith("⚠"):
        msg = styled(msg, "1", "33")
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}")


def config_ready():
    return CONFIG_STATUS == "valid" and CONFIG_RUNTIME_ERROR is None


def config_problem():
    if CONFIG_RUNTIME_ERROR:
        return CONFIG_RUNTIME_ERROR, "Inspect the NASBERRY_* environment overrides."
    if CONFIG_STATUS == "missing":
        return f"Nasberry has not been configured: {CONFIG_FILE}", "Run 'sudo nasberry setup'."
    if CONFIG_STATUS == "incomplete":
        return CONFIG_ERROR, "Run 'sudo nasberry setup' to select storage explicitly."
    if CONFIG_STATUS == "invalid":
        return CONFIG_ERROR or f"invalid configuration: {CONFIG_FILE}", f"Inspect or repair {CONFIG_FILE}."
    return "configuration is valid", ""


def require_valid_config(operation=None):
    if config_ready():
        return True
    detail, fix = config_problem()
    action = f" for {operation}" if operation else ""
    log(f"✖ Configuration unavailable{action}: {detail}")
    if fix:
        log(f"  {fix}")
    return False


def configuration_check():
    if config_ready():
        return True, str(CONFIG_FILE), ""
    detail, fix = config_problem()
    return False, detail, fix


def run(cmd, timeout=30, *, log_failure=True):
    try:
        return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        if log_failure:
            log(f"Command failed: {exc}")
        return subprocess.CompletedProcess(cmd, 1, "", str(exc))


def running_as_root():
    return os.geteuid() == 0


def sudo_cmd(*cmd):
    return list(cmd) if os.geteuid() == 0 else ["sudo", *cmd]


def command_exists(command):
    return shutil.which(command) is not None


def clear():
    if sys.stdout.isatty():
        sys.stdout.write("\033[H\033[2J\033[H")
        sys.stdout.flush()


def draw_screen(text):
    if sys.stdout.isatty():
        sys.stdout.write("\033[H\033[2J\033[H")
        sys.stdout.write(text)
        sys.stdout.flush()
    else:
        print(text)


def pause():
    input("\n  Press Enter to continue...")


def save_config():
    ensure_settings_directory(CONFIG_FILE.parent)
    with settings_locks(CONFIG_FILE.parent):
        original = settings_file_snapshot(CONFIG_FILE)
        if CONFIG_FILE == settings_origin[0] and (original.data if original else None) != settings_origin[1]:
            raise SambaFileError(f"core configuration changed on disk: {CONFIG_FILE}")
        write_settings_file(CONFIG_FILE, config.write, lambda: require_settings_file(CONFIG_FILE, original))


class StorageProbeError(Exception):
    pass


STORAGE_RECHECK = "Retry status or doctor; do not disconnect until verified."
MENU_STORAGE_UNKNOWN = "Storage      ✖ unknown"
MENU_EJECT_UNVERIFIED = "Storage      ○ volume unmounted"
SYS_BLOCK = Path("/sys/dev/block")


def terminal_safe_detail(text):
    return "".join(character if character.isprintable() else "?" for character in text[:160])


MOUNTINFO = Path("/proc/self/mountinfo")
FDINFO = Path("/proc/self/fdinfo")
SYSTEM_MOUNT_ROOTS = ("/boot", "/usr", "/var", "/etc", "/home", "/root", "/opt",
                      "/bin", "/sbin", "/lib", "/lib64", "/sys", "/proc", "/dev")


def kernel_path(value):
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), value)


def mount_table():
    """Read a snapshot of Linux mounts in this process's namespace."""
    mounts = {}
    try:
        for line in MOUNTINFO.read_text().splitlines():
            left, right = line.split(" - ", 1)
            fields, detail = left.split(), right.split()
            number, device = int(fields[0]), fields[2]
            root, path, source = (kernel_path(value) for value in (fields[3], fields[4], detail[1]))
            if (number in mounts or number <= 0 or not os.path.isabs(path)
                    or not re.fullmatch(r"[0-9]+:[0-9]+", device)):
                raise ValueError("invalid mount entry")
            mounts[number] = (path, root, device, source)
        if not mounts:
            raise ValueError("empty mount table")
        return mounts
    except (OSError, ValueError, IndexError) as exc:
        raise StorageProbeError("Linux mount table could not be verified") from exc


def system_mount_path(path):
    return path in {"/", "/run"} or any(
        path == base or path.startswith(base + "/") for base in SYSTEM_MOUNT_ROOTS
    )


def setup_system_disks(records):
    # A logical system volume can occur under multiple physical disks in lsblk.
    paths, numbers, uuids = {}, {}, {}
    blocked = set()

    def walk(record, root):
        path = os.path.realpath(record.get("path") or record.get("name") or "")
        paths.setdefault(path, set()).add(root)
        number = record.get("maj:min")
        uuid = record.get("uuid")
        if uuid:
            uuids.setdefault(uuid, set()).add(path)
        if isinstance(number, str):
            numbers.setdefault(number, set()).add(root)
        points = record.get("mountpoints")
        if isinstance(points, list) and any(
            isinstance(point, str) and (point == "[SWAP]" or system_mount_path(os.path.realpath(point)))
            for point in points
        ):
            blocked.add(root)
        for child in record.get("children", ()):
            walk(child, root)

    for record in records:
        walk(record, os.path.realpath(record.get("path") or record.get("name") or ""))
    root_found = False
    for point, _root, number, source in mount_table().values():
        # Pseudo-filesystems have no block device. A block-backed source may have
        # an anonymous mount device number (for example, btrfs).
        if not system_mount_path(point):
            continue
        source_is_block_path = source.startswith("/dev/")
        owners = numbers.get(number, set())
        if source_is_block_path:
            owners = owners | paths.get(os.path.realpath(source), set())
        if point == "/" or source_is_block_path or not number.startswith("0:"):
            if not owners:
                raise StorageProbeError(f"could not identify the disk backing system mount {point}")
            blocked.update(owners)
            root_found |= point == "/"
    if not root_found:
        raise StorageProbeError("could not identify the disk backing the root mount")
    return blocked, uuids


def lsblk_devices(*, check_nas_mount=False, for_setup=False):
    if not command_exists("lsblk"):
        raise StorageProbeError("lsblk is unavailable")
    try:
        result = run(
            ["lsblk", "--json", "--paths", "--fs", "--output", "NAME,PATH,LABEL,UUID,MOUNTPOINTS,RM,TYPE,FSTYPE,SIZE,MAJ:MIN"],
            log_failure=False,
        )
    except UnicodeError as exc:
        raise StorageProbeError("lsblk output could not be decoded") from exc
    if result.returncode != 0:
        raise StorageProbeError("lsblk could not complete the storage scan")
    try:
        data = json.loads(result.stdout)
    except (json.JSONDecodeError, UnicodeError, RecursionError) as exc:
        raise StorageProbeError("lsblk returned invalid JSON") from exc
    if not isinstance(data, dict) or not isinstance(data.get("blockdevices"), list):
        raise StorageProbeError("lsblk did not return a valid blockdevices list")

    devices = []
    occupants = {}
    protected_paths = set()

    def walk(items, parent_removable=False, disk_root=None):
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("type"), str):
                raise StorageProbeError("lsblk returned an invalid device record")
            for key in ("path", "name", "fstype", "label", "uuid"):
                if item.get(key) is not None and not isinstance(item[key], str):
                    raise StorageProbeError("lsblk returned invalid device metadata")
            root = disk_root if disk_root is not None else item
            children = item.get("children", [])
            if not isinstance(children, list):
                raise StorageProbeError("lsblk returned invalid child devices")
            removable = bool(item.get("rm")) or parent_removable
            path = item.get("path") or item.get("name") or ""
            filesystem = (item.get("fstype") or "").lower()
            points = item.get("mountpoints")
            if isinstance(points, list):
                for point in points:
                    if isinstance(point, str) and os.path.isabs(point) and not has_control_character(point):
                        occupants.setdefault(os.path.realpath(point), set()).add(os.path.realpath(path))
            if (
                item["type"] in {"part", "disk"}
                and filesystem not in {"", "swap"}
                and not path.startswith("/dev/zram")
            ):
                if not os.path.isabs(path) or not path.isprintable() or not filesystem.isprintable() or not filesystem.strip():
                    raise StorageProbeError("lsblk returned invalid device identity or filesystem")
                if not isinstance(points, list) or any(
                    point is not None and (
                        not isinstance(point, str) or not os.path.isabs(point) or not point.isprintable()
                    ) for point in points
                ):
                    raise StorageProbeError("lsblk did not report valid device mountpoints")
                resolved_points = [os.path.realpath(point) for point in points if point is not None]
                if len(resolved_points) != len(set(resolved_points)):
                    raise StorageProbeError("lsblk reported duplicate device mountpoints")
                if any(
                    point in {"/", "/boot", "/boot/firmware", "/home"}
                    or os.path.realpath(point) in {"/", "/boot", "/boot/firmware", "/home"}
                    for point in points if point is not None
                ):
                    protected_paths.add(os.path.realpath(path))
                else:
                    device = {**item, "removable": removable}
                    if check_nas_mount or for_setup:
                        device["_disk_root"] = root
                    devices.append(device)
            walk(children, removable, root)

    try:
        walk(data["blockdevices"])
    except (OSError, ValueError, RecursionError) as exc:
        raise StorageProbeError("lsblk device evidence could not be resolved") from exc
    devices = [
        device for device in devices
        if os.path.realpath(device.get("path") or device["name"]) not in protected_paths
    ]
    for device in devices:
        for point in device["mountpoints"]:
            if point is not None and len(occupants.get(os.path.realpath(point), ())) != 1:
                raise StorageProbeError("lsblk reported conflicting mount occupants")
    if for_setup:
        system_disks, uuids = setup_system_disks(data["blockdevices"])
        eligible = []
        for device in devices:
            root = device.pop("_disk_root")
            path = os.path.realpath(root.get("path") or root.get("name") or "")
            if path in system_disks or len(uuids.get(device.get("uuid"), ())) != 1:
                continue
            evidence = disk_eject_evidence(root, device)
            if evidence[0] is not None:
                device["disk_evidence"] = evidence
                device["setup_verified"] = True
                eligible.append(device)
        devices = eligible
    if check_nas_mount and os.path.realpath(MOUNT_POINT) in occupants:
        eligible_paths = {os.path.realpath(device.get("path") or device["name"]) for device in devices}
        if not occupants[os.path.realpath(MOUNT_POINT)] <= eligible_paths:
            raise StorageProbeError("Nasberry mount point is occupied by unverified storage")
    return devices


def candidate_score(device):
    label = (device.get("label") or "").lower()
    score = 100 if device.get("removable") else 0
    if any(word in label for word in ("nasberry", "nas", "storage", "share")):
        score += 50
    if device.get("uuid"):
        score += 10
    return score


def detect_storage_devices(*, for_setup=False):
    return sorted(lsblk_devices(for_setup=for_setup), key=candidate_score, reverse=True)


def configured_storage_device(device_path=None, *, expected_uuid=None, for_setup=False):
    try:
        target_path = validate_device_path(DEVICE if device_path is None else device_path)
    except ConfigError as exc:
        raise StorageProbeError("no verified storage device is configured; run Setup") from exc
    devices = lsblk_devices(check_nas_mount=True, for_setup=True) if for_setup else lsblk_devices(check_nas_mount=True)
    target = os.path.realpath(target_path)
    matches = [
        device for device in devices
        if os.path.realpath(device.get("path") or device.get("name") or "") == target
    ]
    if len(matches) != 1:
        if is_mounted():
            raise StorageProbeError("Nasberry mount point is occupied by unverified storage")
        raise StorageProbeError(
            "configured storage device was not detected as eligible" if not matches
            else "configured storage device is ambiguous"
        )
    device = matches[0]
    mounted_at_nas = device_mounted_at_nas(device)
    path_mounted = is_mounted()
    if mounted_at_nas and not path_mounted:
        raise StorageProbeError("lsblk and mount-point check disagree about the Nasberry mount")
    if not mounted_at_nas and (
        path_mounted or any(other is not device and device_mounted_at_nas(other) for other in devices)
    ):
        raise StorageProbeError("Nasberry mount point is occupied by unverified storage")
    uuid = expected_uuid
    if target_path.startswith("/dev/disk/by-uuid/"):
        uuid = os.path.basename(target_path)
    if uuid and (device.get("uuid") != uuid or sum(item.get("uuid") == uuid for item in devices) != 1):
        raise StorageProbeError("configured storage UUID is unverified or ambiguous")
    root = device.get("_disk_root")
    if root is not None:
        device = {key: value for key, value in device.items() if key != "_disk_root"}
        device["disk_evidence"] = disk_eject_evidence(root, device)
    return device


def disk_eject_evidence(root, selected):
    """Inspect the physical disk and partitions, independently of selection eligibility."""
    try:
        if root.get("type") != "disk":
            raise ValueError("no containing disk")
        children = root.get("children", [])
        partitions_at_scan = [child for child in children if child.get("type") == "part"]
        records = [root, *partitions_at_scan]
        # Stacked devices reported under the disk or a partition are also activity.
        busy = len(children) != len(partitions_at_scan) or any(
            partition.get("children") for partition in partitions_at_scan
        )
        members = {}
        identities = []
        disk = None
        for record in records:
            number = record.get("maj:min")
            if not isinstance(number, str) or not re.fullmatch(r"[0-9]+:[0-9]+", number):
                raise ValueError("missing device number")
            node = (SYS_BLOCK / number).resolve(strict=True)
            if (node / "dev").read_text().strip() != number or number in members:
                raise ValueError("ambiguous device number")
            path = record.get("path") or record.get("name")
            if not isinstance(path, str) or Path(path).name != node.name:
                raise ValueError("ambiguous block device name")
            members[number] = node
            if disk is None:
                disk = node
            elif node.parent != disk or not (node / "partition").read_text().strip().isdigit():
                raise ValueError("inconsistent partition ancestry")
            points = record.get("mountpoints")
            if not isinstance(points, list) or any(
                point is not None and point != "[SWAP]" and (
                    not isinstance(point, str) or not os.path.isabs(point) or not point.isprintable()
                ) for point in points
            ):
                raise ValueError("invalid activity evidence")
            # The selected volume's own mounts are reported separately.
            if any(point == "[SWAP]" or (point is not None and number != selected.get("maj:min"))
                   for point in points):
                busy = True
            if any((node / "holders").iterdir()):
                busy = True
            identities.append((number, path, record.get("uuid") or "", record.get("fstype") or ""))
        uuids = [uuid for _, _, uuid, _ in identities if uuid]
        if (selected.get("maj:min") not in members or len(set(members.values())) != len(members)
                or len(set(uuids)) != len(uuids)):
            raise ValueError("disk members have ambiguous identities")
        partitions = set()
        for child in disk.iterdir():
            try:
                (child / "partition").stat()
            except (FileNotFoundError, NotADirectoryError):
                continue
            partitions.add(child)
        if partitions != set(members.values()) - {disk}:
            raise ValueError("partition inventory does not match")
        try:
            sequence = (disk / "diskseq").read_text().strip()
        except FileNotFoundError:
            sequence = ""  # Older kernels do not expose diskseq.
        if sequence and not sequence.isdigit():
            raise ValueError("invalid disk sequence")
    except (OSError, ValueError, RuntimeError):
        return None, "unknown"
    return (str(disk), sequence, tuple(sorted(identities))), "busy" if busy else "clear"


def eject_state(device):
    if device is None:
        return "unknown"
    if device_mount_points(device=device):
        return "mounted"
    return device.get("disk_evidence", (None, "unknown"))[1]


def eject_state_label(device):
    return {
        "unknown": "unverified; do not disconnect",
        "mounted": "volume still mounted; do not disconnect",
        "busy": "other device activity; do not disconnect",
        "clear": "no mounts or holders observed on the device",
    }[eject_state(device)]


def disconnect_state(device, activity):
    physical = eject_state(device)
    if physical in {"mounted", "busy"} or activity is True:
        return "blocked"
    if physical == "clear" and activity is False:
        return "clear"
    return "unknown"


def samba_activity_label(activity):
    return {True: "active", False: "inactive", None: "unknown"}[activity]


def device_mount_points(device_path=None, *, device=None):
    if device is None:
        device = configured_storage_device(device_path)
    return [point for point in device["mountpoints"] if point is not None]


def storage_filesystem(device=None):
    if device is None:
        device = configured_storage_device()
    return device["fstype"].lower()


def filesystem_uses_mount_permissions(device=None):
    filesystem = storage_filesystem() if device is None else storage_filesystem(device)
    return filesystem in {"exfat", "fat", "msdos", "ntfs", "ntfs3", "fuseblk", "vfat"}


def storage_mount_options(device=None):
    uses_mount_permissions = (
        filesystem_uses_mount_permissions() if device is None else filesystem_uses_mount_permissions(device)
    )
    if not uses_mount_permissions:
        return []
    if not SHARE_USER:
        return None
    try:
        owner = pwd.getpwnam(SHARE_USER)
    except (KeyError, TypeError):
        return None
    return ["-o", f"uid={owner.pw_uid},gid={owner.pw_gid},umask=0002"]


def is_mounted():
    return os.path.ismount(MOUNT_POINT)


def device_mounted_at_nas(device=None):
    configured = os.path.realpath(MOUNT_POINT)
    return any(os.path.realpath(point) == configured for point in device_mount_points(device=device))


def active_mount_point(device=None):
    mounts = device_mount_points(device=device)
    configured = os.path.realpath(MOUNT_POINT)
    return next((point for point in mounts if os.path.realpath(point) == configured), mounts[0] if mounts else "")


def storage_mount_state(device=None, *, activity=None):
    if device is None:
        device = configured_storage_device()
    mount_point = active_mount_point(device)
    if not mount_point:
        return "safely_unmounted" if disconnect_state(device, activity) == "clear" else "selected_unmounted"
    if os.path.realpath(mount_point) == os.path.realpath(MOUNT_POINT):
        return "mounted_nas"
    return "mounted_elsewhere"


def storage_mount_state_label(device=None, *, activity=None):
    return {
        "safely_unmounted": "safely unmounted",
        "selected_unmounted": "selected volume unmounted",
        "mounted_nas": "mounted in NAS mode",
        "mounted_elsewhere": "mounted elsewhere",
    }[storage_mount_state(device, activity=activity)]


def storage_identity(device):
    return tuple(device.get(field) for field in ("path", "name", "uuid", "fstype", "maj:min"))


def verify_storage_identity(previous, current):
    if storage_identity(previous) != storage_identity(current):
        raise StorageProbeError("configured storage identity changed during the operation")
    before = previous.get("disk_evidence", (None, "unknown"))[0]
    after = current.get("disk_evidence", (None, "unknown"))[0]
    if before is not None and after is not None and before != after:
        raise StorageProbeError("containing disk or partition identities changed during the operation")


def recheck_storage(previous, expected_mounts=None, *, before_detach=False, after_detach=False):
    current = configured_storage_device(for_setup=True) if previous.get("setup_verified") else configured_storage_device()
    verify_storage_identity(previous, current)
    before = previous.get("disk_evidence", (None, "unknown"))[0]
    after = current.get("disk_evidence", (None, "unknown"))[0]
    if (before_detach or after_detach) and before is not None and after is None:
        phase = "before" if before_detach else "after"
        raise StorageProbeError(f"containing disk topology could not be verified {phase} unmount")
    if expected_mounts is not None and set(device_mount_points(device=current)) != set(expected_mounts):
        raise StorageProbeError("configured storage mounts changed during the operation")
    return current

def recheck_nas_storage(previous):
    current = recheck_storage(previous)
    if previous.get("disk_evidence", (None, "unknown"))[0] is not None and current.get(
        "disk_evidence", (None, "unknown")
    )[0] is None:
        raise StorageProbeError("containing disk topology is no longer verified")
    if not device_mounted_at_nas(current):
        raise StorageProbeError("storage is no longer verified at the NAS mount point")
    return current


def report_storage_failure(error, *, attempted=False, publish=False):
    if attempted:
        log(f"✖ Operation attempted, result unverified: {error}")
        log("Do not retry the operation blindly.")
    else:
        log(f"✖ Storage state unknown: {error}")
    log(STORAGE_RECHECK)
    if publish:
        write_state(None, None)
    return False


def ensure_mount_point():
    try:
        Path(MOUNT_POINT).mkdir(parents=True, exist_ok=True)
        return True
    except OSError as exc:
        log(f"✖ Could not create mount point {MOUNT_POINT}: {exc}")
        return False


def device_exists():
    return os.path.exists(DEVICE)


def cleanup_other_mounts(*, device=None, setup_consent=None):
    attempted = False
    try:
        if device is None:
            device = configured_storage_device()
        remaining = device_mount_points(device=device)
        mounts = [point for point in remaining if os.path.realpath(point) != os.path.realpath(MOUNT_POINT)]
        if setup_consent is not None and setup_consent != setup_storage_consent(device):
            raise StorageProbeError("the storage identity, mounts or NAS target no longer match Setup consent")
        if mounts and setup_consent is None:
            log("⚠ Storage is mounted outside the Nasberry mount point.")
            log(f"Current mount point : {', '.join(mounts)}")
            log(f"Nasberry mount point: {MOUNT_POINT}")
            if not sys.stdin.isatty():
                log("✖ Confirmation is required before moving externally mounted storage.")
                log("Run this command interactively to continue.")
                return False
            try:
                answer = input("Move it into NAS mode? [y/N]: ").strip().lower()
            except EOFError:
                log("✖ Confirmation is required before moving externally mounted storage.")
                return False
            if answer not in {"y", "yes"}:
                log("Mount cancelled; storage remains mounted elsewhere")
                return False
        if mounts:
            device = recheck_storage(device, remaining, before_detach=True)
        for point in mounts:
            if service_active() is not False:
                if not stop_share():
                    log("✖ Refusing to move storage without verified sharing shutdown")
                    return False
                attempted = True
            log(f"Moving storage from {point} into NAS mode...")
            checked = recheck_storage(device, remaining, before_detach=True)
            attempted = True
            result = run(sudo_cmd("umount", point))
            observed = recheck_storage(checked, after_detach=True)
            if result.returncode != 0:
                log(f"✖ Could not unmount {point}: {terminal_safe_detail(result.stderr.strip()) or 'device may be busy'}")
                write_state(observed, service_active())
                return False
            remaining = [mount for mount in remaining if mount != point]
            if set(device_mount_points(device=observed)) != set(remaining):
                raise StorageProbeError("external unmount did not leave the expected mount state")
            device = observed
        return True
    except StorageProbeError as exc:
        return report_storage_failure(exc, attempted=attempted, publish=True)


def mount_storage(repair_permissions=False, *, expected_device=None, setup_consent=None):
    operation_header("MOUNT STORAGE", "Preparing storage for NAS access")
    attempted = False
    stopped_share_for_repair = False
    try:
        if setup_consent is not None and expected_device is None:
            raise StorageProbeError("Setup consent requires a verified device")
        device = configured_storage_device() if expected_device is None else recheck_storage(
            expected_device, setup_consent[1] if setup_consent is not None else None
        )
        if setup_consent is not None and setup_consent != setup_storage_consent(device):
            raise StorageProbeError("the storage identity, mounts or NAS target changed after Setup consent")
        options = storage_mount_options(device)
        if options is None:
            if SHARE_USER:
                log(f"✖ Cannot mount this filesystem safely because the configured Linux share user does not exist: {SHARE_USER!r}")
            else:
                log("✖ Cannot mount this filesystem safely because no Linux share user is configured.")
            log("This filesystem requires mount ownership options.")
            log("Run 'sudo nasberry setup' to select a valid share user.")
            return False
        if not ensure_mount_point():
            write_state(device, service_active())
            return False
        mounts = device_mount_points(device=device)
        at_nas = device_mounted_at_nas(device)
        external = [point for point in mounts if os.path.realpath(point) != os.path.realpath(MOUNT_POINT)]
        if not cleanup_other_mounts(device=device, setup_consent=setup_consent):
            return False
        if external:
            attempted = True
            device = recheck_storage(device, [point for point in mounts if point not in external])
        if at_nas and repair_permissions and options:
            previous_activity = service_active()
            if previous_activity is not False:
                if not stop_share():
                    log("✖ Could not stop sharing before repairing storage permissions")
                    return False
                attempted = True
                stopped_share_for_repair = previous_activity is True
            mount_point = active_mount_point(device)
            checked = recheck_storage(device, device_mount_points(device=device), before_detach=True)
            if not device_mounted_at_nas(checked):
                raise StorageProbeError("storage is no longer verified at the NAS mount point")
            attempted = True
            result = run(sudo_cmd("umount", mount_point))
            observed = recheck_storage(checked, after_detach=True)
            if result.returncode != 0:
                log(f"✖ Could not remount storage: {terminal_safe_detail(result.stderr.strip()) or 'device may be busy'}")
                restore_share_after_failed_remount(stopped_share_for_repair, observed)
                return False
            if device_mount_points(device=observed):
                raise StorageProbeError("storage mounts remain after permission unmount")
            device = observed
        elif at_nas:
            if not external:
                device = recheck_storage(device, mounts)
            log("✔ Storage is already mounted in NAS mode")
            write_state(device, service_active())
            return True
        if service_active() is not False:
            log("⚠ Stopping Samba before exposing the NAS mount path.")
            if not stop_share():
                log("✖ Refusing to mount storage without verified sharing shutdown.")
                return False
            attempted = True
        log(f"Mounting {DEVICE} at {MOUNT_POINT}...")
        device = recheck_storage(device, [])
        attempted = True
        result = run(sudo_cmd("mount", *options, DEVICE, MOUNT_POINT))
        time.sleep(CHECK_DELAY)
        observed = recheck_storage(device)
        mounted = result.returncode == 0 and device_mounted_at_nas(observed)
        if mounted:
            log(f"✔ Storage mounted in NAS mode at {MOUNT_POINT}")
        else:
            detail = terminal_safe_detail(result.stderr.strip() or result.stdout.strip())
            log(f"✖ Mount failed: {detail or 'configured storage was not confirmed at the NAS mount point'}")
            log("Run 'nasberry doctor' for suggested fixes.")
            if stopped_share_for_repair:
                restore_share_after_failed_remount(stopped_share_for_repair, observed)
                return False
        write_state(observed, service_active())
        return mounted
    except StorageProbeError as exc:
        return report_storage_failure(exc, attempted=attempted, publish=True)


def service_evidence(service):
    """Return a verified activity state and the unit file state, if known."""
    if not command_exists("systemctl"):
        return "unknown", ""
    try:
        result = run(
            ["systemctl", "show", "--no-pager", "--property=LoadState,ActiveState,UnitFileState",
             "--", service],
            timeout=5, log_failure=False,
        )
    except UnicodeError:
        return "unknown", ""
    if result.returncode not in {0, 4} or result.stderr.strip():
        return "unknown", ""
    properties = {}
    for line in result.stdout.splitlines():
        key, separator, value = line.partition("=")
        if not separator or key not in {"LoadState", "ActiveState", "UnitFileState"} or key in properties:
            return "unknown", ""
        properties[key] = value
    load = properties.get("LoadState")
    active = properties.get("ActiveState")
    if load == "not-found" and active == "inactive":
        return "absent", ""
    if result.returncode != 0 or load not in {"loaded", "masked"}:
        return "unknown", ""
    if active not in {"active", "inactive"}:
        return "unknown", ""
    return active, properties.get("UnitFileState", "")


def service_exists(service):
    state, _ = service_evidence(service)
    return None if state == "unknown" else state != "absent"


def service_active():
    """Return raw daemon activity, with None for an unverified state."""
    state, _ = service_evidence(SAMBA_SERVICE)
    if state == "unknown":
        return None
    return state == "active"


def change_service(action, service):
    command = sudo_cmd("systemctl", action, service)
    try:
        return run(command)
    except UnicodeError:
        return subprocess.CompletedProcess(command, 1, "", "systemctl output could not be decoded")


def stop_service_verified(service, *, before=None):
    if before is None:
        before, _ = service_evidence(service)
    if before == "absent":
        return True, False
    result = change_service("stop", service)
    after, _ = service_evidence(service)
    stopped = result.returncode == 0 and after in {"inactive", "absent"}
    if not stopped:
        detail = terminal_safe_detail(result.stderr.strip())
        log(f"✖ Could not verify stop of {service} ({after})" + (f": {detail}" if detail else ""))
    return stopped, None if after == "unknown" else after == "active"


def enforce_boot_safety():
    log("Enforcing requested NAS safe-mode policy...")
    success = True
    for service in SAMBA_SERVICES:
        before, _ = service_evidence(service)
        if before == "absent":
            continue
        stopped, _ = stop_service_verified(service, before=before)
        result = change_service("disable", service)
        after, unit_file = service_evidence(service)
        disabled = after == "absent" or (
            after == "inactive" and unit_file in {"disabled", "masked"}
        )
        if result.returncode != 0 or not disabled:
            detail = terminal_safe_detail(result.stderr.strip())
            log(f"✖ Could not verify Safe Mode for {service} ({after})" + (f": {detail}" if detail else ""))
            success = False
        if not stopped:
            success = False
    log("✔ Safe-mode policy enforced" if success else "⚠ Safe-mode policy was only partially applied")
    return success


def unmount_storage():
    operation_header("UNMOUNT STORAGE", "Safely disconnecting NAS storage")
    attempted = False
    try:
        device = configured_storage_device()
        mount_point = active_mount_point(device)
        initial_topology = device.get("disk_evidence", (None, "unknown"))[0]
        if mount_point and not device_mounted_at_nas(device):
            log("⚠ Storage is mounted outside the Nasberry mount point")
            log(f"Current mount point : {mount_point}")
            log(f"Nasberry mount point: {MOUNT_POINT}")
            if not sys.stdin.isatty():
                log("✖ Confirmation is required before unmounting externally mounted storage.")
                log("Run this command interactively to continue.")
                return False
            try:
                answer = input("Unmount this drive anyway? [y/N]: ").strip().lower()
            except EOFError:
                log("✖ Confirmation is required before unmounting externally mounted storage.")
                return False
            if answer not in {"y", "yes"}:
                log("Unmount cancelled")
                write_state(device, service_active())
                return False
            device = recheck_storage(device, device_mount_points(device=device), before_detach=True)

        active = service_active()
        if active is not False:
            if not stop_share():
                log("✖ Refusing to eject without verified sharing shutdown. Do not disconnect.")
                return False
            attempted = True
            # stop_share() independently verified shutdown. Recheck before a no-op clearance.
            active = False if mount_point else service_active()

        if mount_point:
            log(f"Safely unmounting storage from {mount_point}...")
        checked = recheck_storage(device, device_mount_points(device=device), before_detach=True)
        if mount_point:
            attempted = True
            result = run(sudo_cmd("umount", mount_point))
            time.sleep(CHECK_DELAY)
            active = service_active()
            observed = recheck_storage(checked)
            if result.returncode != 0 or device_mount_points(device=observed):
                detail = terminal_safe_detail(result.stderr.strip()) or "device may be busy or mounts remain"
                log(f"✖ Unmount failed: {detail}. Do not disconnect.")
                write_state(observed, active)
                return False
        else:
            observed = checked

        topology_verified = initial_topology is not None and checked.get("disk_evidence", (None, "unknown"))[0] is not None
        if not topology_verified or disconnect_state(observed, active) != "clear":
            if not topology_verified:
                # Later evidence cannot tie a previously unknown physical disk to this operation.
                observed = {**observed, "disk_evidence": (None, "unknown")}
            log("⚠ Selected volume is unmounted.")
            if active is not False:
                log(f"✖ Samba service is {samba_activity_label(active)}. Do not disconnect.")
            if not topology_verified or eject_state(observed) != "clear":
                log(f"✖ Physical eject: {eject_state_label(observed)}.")
            write_state(observed, active)
            return False
        log("✔ Storage safely unmounted" if mount_point else "✔ Storage is already unmounted")
        write_state(observed, active)
        return True
    except StorageProbeError as exc:
        return report_storage_failure(exc, attempted=attempted, publish=True)


def public_share_path():
    return os.path.join(MOUNT_POINT, "Public")


def default_share():
    return {"name": "Public", "path": public_share_path(), "enabled": True, "read_only": False}


class ShareConfigError(Exception):
    pass


class SambaConfigError(Exception):
    pass


def parse_bool(value, default=False):
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
        return default
    return bool(value)


def load_share_string(item, index, field, default=""):
    if field not in item:
        return default
    value = item[field]
    if isinstance(value, str):
        return value.strip()
    raise ShareConfigError(f"share {index}: {field} must be a string")


def load_share_bool(item, index, field, default):
    if field not in item or item[field] is None:
        return default
    value = item[field]
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    elif isinstance(value, int) and value in {0, 1}:
        return bool(value)
    raise ShareConfigError(f"share {index}: {field} must be a boolean")


def load_shares(check_filesystem=True):
    try:
        text = SHARES_FILE.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ShareConfigError(f"share configuration file is missing: {SHARES_FILE}") from exc
    except (OSError, UnicodeError) as exc:
        raise ShareConfigError(f"could not read share configuration {SHARES_FILE}: {exc}") from exc
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ShareConfigError(
            f"invalid JSON in {SHARES_FILE}: {exc.msg} at line {exc.lineno} column {exc.colno}"
        ) from exc
    if isinstance(raw, dict):
        if "shares" not in raw:
            raise ShareConfigError("share configuration must contain a 'shares' list")
        items = raw["shares"]
    elif isinstance(raw, list):
        items = raw
    else:
        raise ShareConfigError("share configuration must be an object with a 'shares' list or a list of shares")
    if not isinstance(items, list):
        raise ShareConfigError("share configuration must contain a list of shares")
    shares = []
    for index, item in enumerate(items, 1):
        if not isinstance(item, dict):
            raise ShareConfigError(f"share {index} is not an object")
        share = {
            "name": load_share_string(item, index, "name"),
            "path": load_share_string(item, index, "path"),
            "enabled": load_share_bool(item, index, "enabled", True),
            "read_only": load_share_bool(item, index, "read_only", False),
        }
        ok, reason = validate_share(share, shares, check_filesystem=check_filesystem)
        if not ok:
            raise ShareConfigError(f"share {index}: {reason}")
        shares.append(share)
    return shares


def ensure_default_shares_file():
    if os.path.lexists(SHARES_FILE):
        return True
    try:
        save_shares([default_share()], expected=None)
    except OSError as exc:
        log(f"✖ Could not create share configuration {SHARES_FILE}: {exc}")
        return False
    return True


def save_shares(shares, *, expected=SETTINGS_UNCHECKED, expected_core=SETTINGS_UNCHECKED):
    ensure_settings_directory(SHARES_FILE.parent)
    directories = [SHARES_FILE.parent]
    if expected_core is not SETTINGS_UNCHECKED:
        directories.append(CONFIG_FILE.parent)
    with settings_locks(*directories):
        original = settings_file_snapshot(SHARES_FILE) if expected is SETTINGS_UNCHECKED else expected

        def verify():
            if expected_core is not SETTINGS_UNCHECKED:
                require_settings_file(CONFIG_FILE, expected_core)
            require_settings_file(SHARES_FILE, original)

        verify()
        return write_settings_file(SHARES_FILE, settings_json_writer({"shares": shares}), verify)


def share_path_from_input(value):
    value = value.strip()
    return os.path.normpath(value if os.path.isabs(value) else os.path.join(MOUNT_POINT, value))


PROTECTED_FOLDERS = {"private", "backups"}
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def share_path_parts(path):
    mount = Path(os.path.abspath(MOUNT_POINT))
    absolute = Path(share_path_from_input(path))
    parts = absolute.relative_to(mount).parts
    if not parts:
        raise ValueError("share must be a subfolder")
    return parts


def fd_mount_id(fd):
    try:
        lines = (FDINFO / str(fd)).read_text().splitlines()
        ids = [int(line.partition(":")[2]) for line in lines if line.startswith("mnt_id:")]
        if len(ids) == 1 and ids[0] > 0:
            return ids[0]
    except (OSError, ValueError) as exc:
        raise StorageProbeError("directory mount identity could not be verified") from exc
    raise StorageProbeError("directory mount identity could not be verified")


@contextmanager
def directory_tree(parts, *, root=None, mount_id=None, mkdir_guard=None, mkdir_mode=0o755):
    """Walk directories by descriptor. A symlink or mount crossing is a refusal."""
    fd = os.open("/", DIRECTORY_FLAGS) if root is None else os.dup(root)
    try:
        for index, name in enumerate(parts):
            try:
                child = os.open(name, DIRECTORY_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                if mkdir_guard is None:
                    yield None
                    return
                mkdir_guard(fd, parts[:index])
                os.mkdir(name, mkdir_mode if index == len(parts) - 1 else 0o755, dir_fd=fd)
                child = os.open(name, DIRECTORY_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
            if mount_id is not None and fd_mount_id(fd) != mount_id:
                raise StorageProbeError("folder path crosses a foreign or bind mount")
        yield fd
    finally:
        os.close(fd)


def mount_path_parts():
    return Path(os.path.abspath(MOUNT_POINT)).parts[1:]


def validate_share(share, existing=None, check_filesystem=True):
    name = str(share.get("name", "")).strip()
    if not name:
        return False, "share name cannot be empty"
    if any(character in name for character in "[]/\\#;=\n\r"):
        return False, "share name contains unsupported characters"
    raw_path = str(share.get("path") or name)
    if has_control_character(raw_path):
        return False, "share path contains unsupported characters"
    if ".." in Path(raw_path).parts:
        return False, "share path must not contain .."
    try:
        parts = share_path_parts(raw_path)
        folded = tuple(part.casefold() for part in parts)
        if folded[0] in PROTECTED_FOLDERS:
            return False, "Private and Backups are reserved storage folders"
        for item in existing or ():
            if item["name"].casefold() == name.casefold():
                return False, f"duplicate share name: {name}"
            other = tuple(part.casefold() for part in share_path_parts(item["path"]))
            if folded == other:
                return False, "duplicate or case-insensitive share path"
            prefix = min(len(folded), len(other))
            if folded[:prefix] == other[:prefix] and bool(share.get("read_only")) != bool(item.get("read_only")):
                return False, "overlapping shares have different read-only settings"
    except ValueError:
        return False, f"share path must be under {MOUNT_POINT}"
    if check_filesystem:
        try:
            with directory_tree(mount_path_parts()) as root:
                if root is not None:
                    with directory_tree(parts, root=root, mount_id=fd_mount_id(root)):
                        pass
        except StorageProbeError as exc:
            return False, str(exc)
        except OSError as exc:
            return False, f"share path under {MOUNT_POINT} must use real directories, without symbolic links: {exc.strerror}"
    share["name"] = name
    share["path"] = share_path_from_input(raw_path)
    return True, "ok"

def enabled_shares():
    return [share for share in load_shares() if share.get("enabled", True)]


def nasberry_sharing_online(enabled=None, *, device=None, activity=SERVICE_UNCHECKED):
    if enabled is None:
        enabled = enabled_shares()
    if not enabled or not device_mounted_at_nas(device):
        return False
    return service_active() if activity is SERVICE_UNCHECKED else activity


def storage_folder_path(name):
    return os.path.join(MOUNT_POINT, name)


def filesystem_number(device_number):
    return f"{os.major(device_number)}:{os.minor(device_number)}"


def block_device_number(path):
    entry = os.stat(path)
    return filesystem_number(entry.st_rdev) if stat.S_ISBLK(entry.st_mode) else None


def mounted_folder_identity(root, device, mounts):
    identity = fd_mount_id(root)
    entry = mounts.get(identity)
    if entry is None:
        raise StorageProbeError("NAS mount was not found in the mount table")
    path, fs_root, number, source = entry
    expected = device.get("maj:min")
    if (path != os.path.abspath(MOUNT_POINT) or fs_root != "/" or not expected
            or not source.startswith("/dev/") or block_device_number(source) != expected
            or os.path.realpath(source) != os.path.realpath(device.get("path") or device["name"])
            or filesystem_number(os.fstat(root).st_dev) != number):
        raise StorageProbeError("NAS directory is not the verified root of the selected filesystem")
    return identity


def folder_inode(fd):
    info = os.fstat(fd)
    return info.st_dev, info.st_ino


def refuse_nested_mounts(mounts, root_id, paths):
    for identity, (path, _fs_root, _number, _source) in mounts.items():
        if identity == root_id:
            continue
        if any(path == folder or path.startswith(folder + "/") or
               (folder.startswith(path + "/") and path.startswith(os.path.abspath(MOUNT_POINT) + "/"))
               for folder in paths):
            raise StorageProbeError(f"folder overlaps another mount: {terminal_safe_detail(path)}")


def prepare_folders(device, *, layout=False, verify_only=False):
    shares = load_shares(check_filesystem=False)
    for index, share in enumerate(shares):
        ok, reason = validate_share(share, shares[:index], check_filesystem=False)
        if not ok:
            raise ShareConfigError(reason)
    protected = [(name, storage_folder_path(name), 0o700, True) for name in ("Private", "Backups")]
    folders = [
        (share["name"], share["path"], 0o755 if share.get("read_only") else 0o775,
         not share.get("read_only"))
        for share in shares if share.get("enabled", True)
    ]
    layout_folders = protected.copy()
    public = next((folder for folder in folders if share_path_parts(folder[1]) == ("Public",)), None)
    if public is not None:
        layout_folders.insert(0, public)
    elif not any(share_path_parts(share["path"])[0].casefold() == "public" for share in shares):
        layout_folders.insert(0, ("Public", public_share_path(), 0o775, True))
    targets = layout_folders if layout else folders
    all_paths = list(dict.fromkeys(
        [share["path"] for share in shares] +
        [path for _, path, _, _ in (layout_folders if layout else protected)]
    ))
    mounts = mount_table()
    mount_permissions = filesystem_uses_mount_permissions(device)
    owner = pwd.getpwnam(SHARE_USER)
    root_parts = mount_path_parts()
    with directory_tree(root_parts) as root:
        if root is None:
            raise StorageProbeError("NAS mount directory is missing")
        mount_id = mounted_folder_identity(root, device, mounts)
        refuse_nested_mounts(mounts, mount_id, all_paths)
        seen = set()
        existing = {}
        for path in all_paths:
            with directory_tree(share_path_parts(path), root=root, mount_id=mount_id) as fd:
                identity = folder_inode(fd) if fd is not None else None
                if identity is not None and identity in seen:
                    raise ShareConfigError("share or protected folders refer to the same directory")
                if identity is not None:
                    seen.add(identity)
                existing[path] = identity
        for share in shares:
            path = share["path"]
            if not share.get("enabled", True) and existing[path] is None:
                parent = path.casefold() + "/"
                if any(target.casefold().startswith(parent) for _, target, _, _ in targets):
                    raise ShareConfigError("an enabled share requires creating a disabled share's folder")

        def verify_path(fd, parts):
            # Confirm that both the mount and the descriptor are still the objects
            # reached by their checked names before mutating through the descriptor.
            with directory_tree(root_parts) as current_root:
                if (current_root is None or fd_mount_id(current_root) != mount_id
                        or folder_inode(current_root) != folder_inode(root)):
                    raise StorageProbeError("NAS mount changed while preparing folders")
            with directory_tree(parts, root=root, mount_id=mount_id) as named:
                if named is None or folder_inode(named) != folder_inode(fd):
                    raise StorageProbeError("folder path changed while preparing folders")

        for name, path, mode, writable in targets:
            parts = share_path_parts(path)
            with directory_tree(parts, root=root, mount_id=mount_id,
                                mkdir_guard=None if verify_only else verify_path, mkdir_mode=mode) as fd:
                if fd is None:
                    raise OSError(f"{name} folder is missing")
                if existing[path] is not None and folder_inode(fd) != existing[path]:
                    raise StorageProbeError(f"{name} folder identity changed before preparation")
                verify_path(fd, parts)
                refuse_nested_mounts(mount_table(), mount_id, [path])
                if not verify_only and not mount_permissions:
                    os.fchown(fd, owner.pw_uid, owner.pw_gid)
                    verify_path(fd, parts)
                    os.fchmod(fd, mode)
                entry = os.fstat(fd)
                if entry.st_uid != owner.pw_uid:
                    raise OSError(f"{name} folder is owned by UID {entry.st_uid}, expected {owner.pw_uid} ({SHARE_USER})")
                if writable and not (entry.st_mode & 0o200):
                    raise OSError(f"{name} folder is not writable by {SHARE_USER}")
    return shares


def prepare_mounted_folders(expected_device=None, *, layout=False):
    if not SHARE_USER:
        log("✖ No Samba user is configured")
        return False
    try:
        device = configured_storage_device() if expected_device is None else recheck_nas_storage(expected_device)
        if not device_mounted_at_nas(device):
            log("✖ Refusing to prepare folders while storage is unmounted")
            return False
        prepare_folders(device, layout=layout)
        return True
    except StorageProbeError as exc:
        if expected_device is not None:
            raise
        return report_storage_failure(exc, publish=True)
    except (KeyError, OSError, ShareConfigError) as exc:
        log(f"✖ Could not prepare storage folders: {exc}")
        log("Inspect the share configuration and folder paths, then retry. No folders are deleted.")
        return False


def ensure_share_folders(*, expected_device=None):
    return prepare_mounted_folders(expected_device)


def ensure_storage_layout(*, expected_device=None):
    return prepare_mounted_folders(expected_device, layout=True)

def ensure_public_folder(*, expected_device=None):
    """Compatibility wrapper used by the online path; setup/repair manage the full layout."""
    return ensure_share_folders(expected_device=expected_device)


SAMBA_OPTION_ALIASES = {
    "public": "guest ok", "only guest": "guest only", "print ok": "printable",
}
SAMBA_WRITE_ALIASES = {"writable", "writeable", "write ok"}
SAMBA_RESERVED_SHARES = {"global", "homes", "printers", "ipc$", "admin$"}
SAMBA_CLEAR_OPTIONS = (
    "admin users", "read list", "write list", "invalid users", "force group",
    "preexec", "postexec", "root preexec", "root postexec", "msdfs proxy", "vfs objects",
)
SAMBA_OFF_OPTIONS = (
    "guest ok", "guest only", "follow symlinks", "wide links",
    "printable", "msdfs root", "dos filemode", "acl group control", "force unknown acl user",
)


def samba_boolean(value):
    value = value.casefold()
    if value in {"yes", "true", "1", "on"}:
        return True
    if value in {"no", "false", "0", "off"}:
        return False
    return None


def samba_option(line):
    key, separator, value = line.strip().partition("=")
    if not separator or not key or key.startswith(("#", ";")):
        return None
    key, value = " ".join(key.casefold().split()), value.strip()
    if key in SAMBA_WRITE_ALIASES:
        writable = samba_boolean(value)
        return "read only", "no" if writable is True else ("yes" if writable is False else "")
    return SAMBA_OPTION_ALIASES.get(key, key), value


def samba_shares(config_file=None):
    """Get canonical settings and service defaults from one verbose testparm dump."""
    if config_file is None:
        config_file = Path("/etc/samba/smb.conf")
        if not command_exists("testparm"):
            raise SambaConfigError("testparm is unavailable")
    try:
        result = run(["testparm", "-s", "-v", str(config_file)])
    except UnicodeError as exc:
        raise SambaConfigError("testparm output could not be decoded") from exc
    if result.returncode != 0:
        detail = terminal_safe_detail(result.stderr.strip() or result.stdout.strip())
        raise SambaConfigError(detail or "testparm could not read the Samba configuration")
    sections = {}
    options = None
    for raw_line in result.stdout.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("["):
            name = samba_section_name(raw_line)
            if not name or name.casefold() in sections:
                raise SambaConfigError("testparm returned ambiguous section names")
            options = sections[name.casefold()] = {}
            continue
        option = samba_option(raw_line)
        if option is None or options is None or option[0] in options:
            raise SambaConfigError("testparm returned ambiguous parameters")
        key, value = option
        options[key] = value
    if "global" not in sections:
        raise SambaConfigError("testparm did not report the service defaults")
    return sections


def check_usershare_names(defaults, expected):
    # testparm dumps smb.conf services but doesn't enumerate usershare files.
    limit = defaults.get("usershare max shares", "")
    if not re.fullmatch(r"[0-9]+", limit):
        raise SambaConfigError("usershare settings could not be verified")
    if not limit.strip("0"):
        return
    path = defaults.get("usershare path", "")
    if not os.path.isabs(path) or "%" in path:
        raise SambaConfigError("usershare directory could not be verified")
    wanted = {share["name"].casefold() for share in expected}
    try:
        for entry in Path(path).iterdir():
            if entry.name.casefold() in wanted:
                raise SambaConfigError(f"unmanaged usershare collides with [{entry.name}]")
    except FileNotFoundError:
        return
    except OSError as exc:
        raise SambaConfigError("usershare directory could not be inspected") from exc


def samba_effective_policy(actual, expected):
    if actual is None or "global" not in actual:
        return False, "testparm did not report the service defaults"
    defaults = actual["global"]
    if expected:
        try:
            check_usershare_names(defaults, expected)
        except SambaConfigError as exc:
            return False, str(exc)
        if samba_boolean(defaults.get("null passwords", "")) is not False:
            return False, "Samba null passwords policy could not be verified as disabled"
        # Username mapping changes which authenticated identity reaches valid users.
        for key in ("username map", "username map script"):
            if defaults.get(key) != "":
                return False, f"Samba setting {key} must be verified empty for Nasberry shares"
        if not re.fullmatch(r"[\w][\w.\-]*\$?", SHARE_USER):
            return False, "configured Samba user cannot be verified as a single account"
    for share in expected:
        label = f"share [{share['name']}]"
        overrides = actual.get(share["name"].casefold())
        if overrides is None:
            return False, f"{label} was not found"
        values = {**defaults, **overrides}
        path = values.get("path", "")
        if not os.path.isabs(path) or "%" in path or os.path.abspath(path) != os.path.abspath(share["path"]):
            return False, f"{label} points to {path or 'no path'}, not {share['path']}"
        required = {"available": True, "read only": bool(share.get("read_only")),
                    "acl check permissions": True, **dict.fromkeys(SAMBA_OFF_OPTIONS, False)}
        for key, wanted in required.items():
            if key not in values or samba_boolean(values[key]) is not wanted:
                return False, f"{label} has missing or incompatible {key} policy"
        for key, wanted in (("valid users", SHARE_USER), ("force user", SHARE_USER),
                            *((key, "") for key in SAMBA_CLEAR_OPTIONS)):
            if values.get(key) != wanted:
                return False, f"{label} has missing or incompatible {key} policy"
    return True, f"{len(expected)} enabled share(s) configured"

def managed_samba_share_names(text=None):
    try:
        if text is None:
            with Path("/etc/samba/smb.conf").open(newline="") as handle:
                text = handle.read()
        lines = text.splitlines()
        bounds = current_managed_marker_bounds(lines)
        if bounds is None:
            return False, [], "Nasberry managed Samba section was not found"
        begin, end = bounds
        names, seen = [], set()
        for line in lines[begin + 1:end]:
            name = samba_section_name(line)
            if name is None:
                continue
            key = name.casefold()
            if key in seen or key in SAMBA_RESERVED_SHARES:
                raise SambaConfigError(f"duplicate or reserved Nasberry share name: {name}")
            names.append(name)
            seen.add(key)
        if seen:
            check_verifiable_samba_source(lines)
            for index, line in enumerate(lines):
                if not bounds_contain(bounds, index) and (samba_section_name(line) or "").casefold() in seen:
                    raise SambaConfigError(f"unmanaged Samba section collides with [{samba_section_name(line)}]")
        return True, names, "ok"
    except (SambaConfigError, OSError, UnicodeError) as exc:
        return False, [], str(exc)


def samba_section_name(line):
    # Samba accepts trailing text on a section header and merges case-only names.
    match = re.match(r"^\s*\[([^\]]*)\]", line)
    return match[1].strip() if match else None


def check_verifiable_samba_source(lines):
    pending = ""
    for line in lines:
        stripped = line.strip()
        if not pending and (not stripped or stripped.startswith(("#", ";"))):
            continue
        logical = pending + stripped
        if logical.endswith("\\"):
            if samba_option(logical) is None:
                raise SambaConfigError("continued Samba section or parameter name is ambiguous")
            pending = logical[:-1]
            continue
        pending = ""
        option = samba_option(logical)
        if option is None:
            continue
        name, value = option
        if ((name in {"include", "config file"} and value)
                or (name == "config backend" and value.casefold() != "file")
                or (name == "registry shares" and samba_boolean(value) is not False)):
            raise SambaConfigError(f"Samba {name} prevents verification of managed share ownership")
    if pending:
        raise SambaConfigError("unfinished Samba line continuation")

def samba_section_blocks(lines, start=0, end=None):
    end = len(lines) if end is None else end
    blocks = []
    current = None
    for index in range(start, end):
        name = samba_section_name(lines[index])
        if name is not None:
            if current is not None:
                current["end"] = index
                blocks.append(current)
            current = {"name": name, "start": index, "end": end, "options": {}, "duplicates": set()}
        elif current is not None:
            option = samba_option(lines[index])
            if option is None:
                continue
            key, value = option
            if key in current["options"]:
                current["duplicates"].add(key)
            current["options"][key] = value
    if current is not None:
        blocks.append(current)
    return blocks

def current_managed_marker_bounds(lines):
    begins = [index for index, line in enumerate(lines) if line.strip() == NASBERRY_SAMBA_BEGIN]
    ends = [index for index, line in enumerate(lines) if line.strip() == NASBERRY_SAMBA_END]
    if not begins and not ends:
        return None
    if len(begins) != 1 or len(ends) != 1:
        raise SambaConfigError("Nasberry managed Samba section markers are malformed")
    begin, end = begins[0], ends[0]
    if begin >= end:
        raise SambaConfigError("Nasberry managed Samba section markers are out of order")
    return begin, end


def legacy_appliance_marker_bounds(lines):
    begins = [index for index, line in enumerate(lines) if line.strip() == LEGACY_APPLIANCE_BEGIN]
    ends = [index for index, line in enumerate(lines) if line.strip() == LEGACY_APPLIANCE_END]
    if not begins and not ends:
        return None
    if len(begins) != 1 or len(ends) != 1:
        raise SambaConfigError("legacy Nasberry appliance markers are malformed")
    begin, end = begins[0], ends[0]
    if begin >= end:
        raise SambaConfigError("legacy Nasberry appliance markers are out of order")
    return begin, end


def legacy_share_marker_name(line):
    stripped = line.strip()
    if stripped == LEGACY_SAMBA_SHARE_PREFIX.rstrip():
        return ""
    if stripped.startswith(LEGACY_SAMBA_SHARE_PREFIX):
        return stripped[len(LEGACY_SAMBA_SHARE_PREFIX):].strip()
    return None


def ownership_marker(line):
    return legacy_share_marker_name(line) is not None or line.strip() in {
        NASBERRY_SAMBA_BEGIN, NASBERRY_SAMBA_END, LEGACY_APPLIANCE_BEGIN, LEGACY_APPLIANCE_END,
        LEGACY_APPLIANCE_HEADER, LEGACY_APPLIANCE_MARKER, LEGACY_APPLIANCE_DISABLE_COMMENT,
    }


def ownership_section_end(lines, start):
    end = start + 1
    while end < len(lines) and samba_section_name(lines[end]) is None and not ownership_marker(lines[end]):
        end += 1
    while end > start + 1 and (not lines[end - 1].strip() or lines[end - 1].lstrip().startswith(("#", ";"))):
        end -= 1
    return end


def marked_legacy_share_end(lines, marker_index, share_name):
    index = marker_index + 1
    while index < len(lines) and not lines[index].strip():
        index += 1
    section_name = samba_section_name(lines[index]) if index < len(lines) else None
    if not section_name or section_name.casefold() != share_name.casefold() or section_name.casefold() in SAMBA_RESERVED_SHARES:
        return None
    return ownership_section_end(lines, index)


def bounds_contain(bounds, index):
    return bounds is not None and bounds[0] <= index <= bounds[1]


def appliance_header_index(lines, ignored):
    headers = [i for i, line in enumerate(lines) if line.strip() == LEGACY_APPLIANCE_HEADER and not ignored(i)]
    if len(headers) > 1 or (headers and any(samba_section_name(line) for line in lines[:headers[0]])):
        raise SambaConfigError("legacy Nasberry appliance header is ambiguous")
    return headers[0] if headers else None


def remove_legacy_nasberry_samba_content(text):
    lines = text.splitlines(keepends=True)
    current = current_managed_marker_bounds(lines)
    legacy = legacy_appliance_marker_bounds(lines)
    if current and legacy and max(current[0], legacy[0]) <= min(current[1], legacy[1]):
        raise SambaConfigError("Nasberry ownership markers overlap")
    bounded = lambda index: bounds_contain(current, index) or bounds_contain(legacy, index)
    header = appliance_header_index(lines, bounded)
    removed = set(range(legacy[0], legacy[1] + 1)) if legacy else set()
    names = set()
    for i, line in enumerate(lines):
        if bounded(i):
            continue
        marked = legacy_share_marker_name(line)
        if marked is not None:
            end = marked_legacy_share_end(lines, i, marked)
            if end is None or marked.casefold() in names or any(bounded(j) for j in range(i, end)):
                raise SambaConfigError(f"legacy Nasberry share marker is ambiguous: {marked or '<empty>'}")
            names.add(marked.casefold())
            removed.update(range(i, end))
        elif line.strip() == LEGACY_APPLIANCE_DISABLE_COMMENT:
            if (i + 1 >= len(lines) or bounded(i + 1)
                    or lines[i + 1].strip().casefold() != "available = no"):
                raise SambaConfigError("legacy Nasberry appliance disable marker is ambiguous")
            removed.update((i, i + 1))
        elif line.strip() == LEGACY_APPLIANCE_MARKER:
            raise SambaConfigError("standalone legacy Nasberry appliance marker is ambiguous")
    if header is not None:
        removed.add(header)
        sections = [section for section in samba_section_blocks(lines)
                    if not bounded(section["start"]) and section["start"] not in removed]
        public = [section for section in sections if section["name"].casefold() == "public"]
        if len(public) > 1 or (public and not section_is_default_public(public[0])):
            raise SambaConfigError("legacy Nasberry appliance Public share is ambiguous")
        if public:
            start = public[0]["start"]
            removed.update(range(start, ownership_section_end(lines, start)))
        for section in sections:
            if section["name"].casefold() == "global" and section["start"] > header:
                for i in range(section["start"] + 1, ownership_section_end(lines, section["start"])):
                    if lines[i].strip().casefold() == LEGACY_APPLIANCE_USER_SHARE_LIMIT:
                        removed.add(i)
                break
    # Samba comments are not section boundaries. Refuse cleanup when it would
    # leave outside parameters attributed to a different section.
    def owned(index):
        return bounded(index) or index in removed

    for i, line in enumerate(lines[:-1]):
        stripped = line.strip()
        if stripped.endswith("\\") and not stripped.startswith(("#", ";")) and owned(i) != owned(i + 1):
            raise SambaConfigError("Samba continuation crosses a Nasberry ownership boundary")
    for section in samba_section_blocks(lines):
        if owned(section["start"]):
            for index in range(section["start"] + 1, section["end"]):
                if not owned(index) and samba_option(lines[index]) is not None:
                    raise SambaConfigError("Nasberry share has unowned trailing parameters")
    return "".join(line for i, line in enumerate(lines) if i not in removed)


def section_is_default_public(section, defaults=None):
    if section["name"].casefold() != "public":
        return False
    local = section["options"]
    values = {**(defaults or {}), **local}
    path = local.get("path", "")
    if not path or "%" in path or os.path.abspath(path) != os.path.abspath(public_share_path()):
        return False
    if {"path", "read only", "available"} & section["duplicates"]:
        return False
    if "read only" in values and samba_boolean(values["read only"]) is not False:
        return False
    if "available" in values and samba_boolean(values["available"]) is not True:
        return False
    if defaults is None:  # Ownership check. Reconstruction requires positive access evidence below.
        return True
    if samba_boolean(local.get("read only", "")) is not False:
        return False
    off = set(SAMBA_OFF_OPTIONS)
    empty = set(SAMBA_CLEAR_OPTIONS) | {"username map", "username map script", "copy"}
    if (off | empty | {"valid users", "force user", "acl check permissions"}) & section["duplicates"]:
        return False
    if any(key in values and samba_boolean(values[key]) is not False for key in off):
        return False
    if any(values.get(key, "") for key in empty):
        return False
    if "acl check permissions" in values and samba_boolean(values["acl check permissions"]) is not True:
        return False
    identities = {values[key] for key in ("valid users", "force user") if key in values}
    return len(identities) <= 1 and (not identities or not SHARE_USER or identities == {SHARE_USER})

def sections_contain_only_default_public(sections, defaults, allow_homes=False):
    exported = [section for section in sections if section["name"].lower() not in {"global"}]
    if allow_homes:
        exported = [section for section in exported if section["name"].lower() != "homes"]
    return len(exported) == 1 and section_is_default_public(exported[0], defaults)


def sections_contain_no_or_only_default_public(sections, defaults, allow_homes=False):
    exported = [section for section in sections if section["name"].lower() not in {"global"}]
    if allow_homes:
        exported = [section for section in exported if section["name"].lower() != "homes"]
    return not exported or (len(exported) == 1 and section_is_default_public(exported[0], defaults))


def legacy_default_public_share_evidence(text):
    lines = text.splitlines(keepends=True)
    try:
        cleaned = remove_legacy_nasberry_samba_content(text)
        check_verifiable_samba_source(lines)
        current = current_managed_marker_bounds(lines)
        legacy = legacy_appliance_marker_bounds(lines)
        header = appliance_header_index(lines, lambda i: bounds_contain(current, i) or bounds_contain(legacy, i))
    except SambaConfigError as exc:
        return False, str(exc)

    sections = samba_section_blocks(lines)
    defaults = {}
    preamble_end = sections[0]["start"] if sections else len(lines)
    preamble = samba_section_blocks(["[global]", *lines[:preamble_end]])
    for section in preamble + sections:
        if section["name"].casefold() == "global":
            if section["duplicates"] or defaults.keys() & section["options"].keys():
                return False, "ambiguous Samba defaults at migration"
            defaults.update(section["options"])

    bounded_sections = {
        bounds: [s for s in sections if bounds_contain(bounds, s["start"])]
        for bounds in (current, legacy) if bounds is not None
    }
    if current and not sections_contain_only_default_public(bounded_sections[current], defaults):
        return False, "current managed section is not the default Public share"
    if legacy and not sections_contain_no_or_only_default_public(bounded_sections[legacy], defaults, allow_homes=True):
        return False, "legacy appliance block contains non-default shares"

    marked_public = False
    for i, line in enumerate(lines):
        if bounds_contain(current, i) or bounds_contain(legacy, i):
            continue
        marked = legacy_share_marker_name(line)
        if marked is None:
            continue
        end = marked_legacy_share_end(lines, i, marked)
        owned = [s for s in sections if end is not None and i < s["start"] < end]
        if not sections_contain_only_default_public(owned, defaults):
            return False, "legacy marked share is not the default Public share"
        marked_public = True
    if header is not None:
        for section in sections:
            if (section["name"].casefold() == "public" and not bounds_contain(current, section["start"])
                    and not bounds_contain(legacy, section["start"]) and not section_is_default_public(section, defaults)):
                return False, "legacy appliance Public share has contradictory access settings"

    clean_lines = cleaned.splitlines()
    clean_bounds = current_managed_marker_bounds(clean_lines)
    if any(s["name"].casefold() == "public" and not bounds_contain(clean_bounds, s["start"])
           for s in samba_section_blocks(clean_lines)):
        return False, "unmanaged Public share makes reconstruction ambiguous"
    if current:
        return True, "current managed Public share"
    if marked_public:
        return True, "legacy marked Public share"
    if legacy and sections_contain_only_default_public(bounded_sections[legacy], defaults, allow_homes=True):
        return True, "legacy appliance Public share"
    if header is not None and any(section_is_default_public(s, defaults) for s in sections):
        return True, "legacy appliance Public share"
    return False, "no known legacy Nasberry default Public share was found"

def check_managed_policy(text, actual, expected):
    managed_ok, managed_names, reason = managed_samba_share_names(text)
    if not managed_ok:
        return False, reason
    desired = {share["name"].casefold(): share["name"] for share in expected}
    managed = {name.casefold(): name for name in managed_names}
    if set(managed) != set(desired):
        detail = []
        missing = [name for key, name in desired.items() if key not in managed]
        stale = [name for key, name in managed.items() if key not in desired]
        if missing:
            detail.append(f"missing managed share(s): {', '.join(missing)}")
        if stale:
            detail.append(f"stale managed share(s): {', '.join(stale)}")
        return False, "; ".join(detail)
    return samba_effective_policy(actual, expected)


def samba_config_valid():
    try:
        expected = enabled_shares()
        return check_managed_policy(None, samba_shares(), expected)
    except (OSError, UnicodeError, SambaConfigError, ShareConfigError) as exc:
        return False, str(exc)

def start_share():
    operation_header("START SHARING", "Bringing Nasberry shared folders online")
    try:
        enabled = enabled_shares()
    except ShareConfigError as exc:
        log(f"✖ Share configuration error: {exc}")
        return False
    if not enabled:
        log("✖ No Nasberry shared folders are enabled.")
        log("Enable or create one with 'sudo nasberry shares'.")
        return False
    available = service_exists(SAMBA_SERVICE)
    if not available:
        detail = "could not be verified" if available is None else "was not found"
        log(f"✖ Samba service '{SAMBA_SERVICE}' {detail}. Run 'nasberry doctor'.")
        record_samba_state(available)
        return False
    if not share_user_preflight(SHARE_USER):
        return False
    attempted = False
    try:
        device = configured_storage_device()
        desired = observe_desired_settings()
        if enabled != enabled_shares():
            raise SambaFileError("share settings changed before starting Samba")
        if not device_mounted_at_nas(device):
            if not mount_storage(expected_device=device):
                log("✖ Refusing to start sharing without mounted storage")
                return False
            attempted = True
        with settings_locks(CONFIG_FILE.parent, SHARES_FILE.parent):
            require_desired_settings(desired)
            if not ensure_public_folder(expected_device=device):
                log("✖ Refusing to start sharing without safe shared folders")
                return False
            attempted = True
            if not activate_verified_sharing("start", device, desired):
                return False
        log("✔ Sharing online with verified applied settings")
        print_connection_info(enabled)
        return True
    except StorageProbeError as exc:
        return report_storage_failure(exc, attempted=attempted, publish=True)
    except (OSError, ShareConfigError) as exc:
        log(f"✖ Could not verify sharing startup: {exc}")
        return False


def stop_share():
    operation_header("STOP SHARING", "Taking Nasberry shared folders offline")
    log("Stopping file sharing...")
    configured = (settings.get("samba_service") if CONFIG_STATUS in {"valid", "incomplete"} else
                  parsed_stop_service if settings_origin[0] == CONFIG_FILE else None)
    service = SAMBA_SERVICE if config_ready() else os.environ.get("NASBERRY_SAMBA_SERVICE", configured)
    if not valid_service_token(service):
        log("✖ Samba service identity is unverified. Do not disconnect.")
        return False
    stopped, active = stop_service_verified(service)
    if stopped:
        log("✔ Sharing offline")
    record_samba_state(active)
    return stopped


def hash_pin(pin, salt=None):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", pin.encode(), bytes.fromhex(salt), 200_000).hex()
    return f"pbkdf2_sha256${salt}${digest}"


def verify_pin_value(pin, stored):
    try:
        algorithm, salt, expected = stored.split("$", 2)
        return algorithm == "pbkdf2_sha256" and hmac.compare_digest(hash_pin(pin, salt).split("$", 2)[2], expected)
    except ValueError:
        return False


def verify_pin():
    stored = settings.get("pin_hash", "")
    if not stored:
        log("✖ No security PIN has been configured. Run 'nasberry setup'.")
        return False
    return verify_pin_value(getpass.getpass("Enter NAS PIN: ").strip(), stored)


def panic_lock():
    operation_header("EMERGENCY LOCK", "Stopping sharing and securing storage")
    log("⚠ Emergency lock activated")
    return stop_share() and unmount_after_stop()


def unmount_after_stop():
    if not config_ready():
        log("✖ Storage identity is unverified. Do not disconnect.")
        return False
    return unmount_storage()


def write_state(device, shared):
    if device is None:
        mounted = shared = mount_state = "unknown"
        active = ""
    else:
        active = active_mount_point(device)
        mount_state = storage_mount_state(device, activity=shared)
        mounted = int(bool(active))
    clearance = disconnect_state(device, shared)
    shared = "unknown" if device is None or shared is None else int(shared)
    try:
        Path(STATE_FILE).parent.mkdir(parents=True, exist_ok=True)
        Path(STATE_FILE).write_text(
            f"MOUNTED={mounted}\nSHARED={shared}\nDEVICE={DEVICE}\nMOUNT_POINT={MOUNT_POINT}\n"
            f"MOUNT_STATE={mount_state}\nACTIVE_MOUNT_POINT={active}\nNAS_MOUNT_POINT={MOUNT_POINT}\n"
            f"EJECT_STATE={eject_state(device)}\nDISCONNECT_STATE={clearance}\n"
            f"UPDATED_AT={datetime.now().isoformat(timespec='seconds')}\n"
        )
    except OSError as exc:
        log(f"⚠ Could not write state file: {exc}")


def record_samba_state(shared):
    # A protective stop is independent of storage verification.
    try:
        device = configured_storage_device()
    except StorageProbeError as exc:
        report_storage_failure(exc, publish=True)
    else:
        write_state(device, shared)


def disk_usage(device=None):
    try:
        mount_point = active_mount_point(device)
    except StorageProbeError as exc:
        return f"Unknown: {exc}. {STORAGE_RECHECK}"

    if not mount_point:
        return "Not mounted"

    try:
        usage = shutil.disk_usage(mount_point)
        return f"{usage.free / (1024 ** 3):.1f}G free / {usage.total / (1024 ** 3):.1f}G"
    except OSError:
        return "Unavailable"


def usable_address(address):
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return False
    return parsed.version == 4 and not (parsed.is_loopback or parsed.is_link_local)


def local_addresses():
    addresses = []

    if command_exists("ip"):
        result = run(["ip", "-json", "-4", "address", "show", "scope", "global"])
        if result.returncode == 0:
            try:
                interfaces = json.loads(result.stdout)
                for interface in interfaces:
                    for info in interface.get("addr_info", []):
                        address = info.get("local")
                        if usable_address(address) and address not in addresses:
                            addresses.append(address)
            except json.JSONDecodeError:
                pass

    if not addresses and command_exists("hostname"):
        result = run(["hostname", "-I"])
        if result.returncode == 0:
            addresses.extend(address for address in result.stdout.split() if usable_address(address))

    if not addresses:
        try:
            for item in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                address = item[4][0]
                if usable_address(address) and address not in addresses:
                    addresses.append(address)
        except socket.gaierror:
            pass
    return addresses


def print_connection_info(enabled=None):
    try:
        if enabled is None:
            enabled = enabled_shares()
    except ShareConfigError as exc:
        print(f"\nConnection information unavailable: {terminal_safe_detail(str(exc))}")
        return
    if not enabled:
        print("\nConnection information: no Nasberry shared folders are enabled.")
        return
    addresses = list(dict.fromkeys(
        address for address in local_addresses() if isinstance(address, str) and usable_address(address)
    ))
    if not addresses:
        log("Network address unavailable; run 'nasberry doctor'.")
        return

    print("\nConnection hints for another device:")
    for share in enabled:
        name = share["name"]
        if not name.isprintable():
            print("  Connection address unavailable: a share name cannot be displayed safely.")
            continue
        segment = quote(name, safe="")
        print(f"  {name} ({'read-only' if share['read_only'] else 'read-write'})")
        for address in addresses:
            print(f"  Windows      : \\\\{address}\\{name}")
            print(f"  macOS/Linux  : smb://{address}/{segment}")
            print(f"  Android/iOS  : smb://{address}/{segment}")


def check(label, ok, detail, fix="", label_width=0):
    symbol = "✔" if ok else "✖"
    symbol = styled(symbol, "1", "32" if ok else "31")
    label = f"{label:<{label_width}}" if label_width else label
    print(f"{symbol} {label}  {detail}")
    if not ok and fix:
        print(f"  {styled('Fix:', '1', '33')} {fix}")
    return ok


def section_header(title):
    print(f"\n{styled(title, '1', '36')}")


def operation_header(title, subtitle):
    if not state.get("dashboard_action"):
        print("\n".join(panel(title, [subtitle])))


def public_folder_access_valid():
    try:
        device = configured_storage_device()
    except StorageProbeError as exc:
        return False, f"storage unknown: {exc}. {STORAGE_RECHECK}"
    if not device_mounted_at_nas(device):
        if not device_mount_points(device=device):
            return True, "not checked while selected volume is unmounted"
        return True, f"not checked while storage is {storage_mount_state_label(device)}"
    folder = Path(public_share_path())
    if folder.is_symlink():
        return False, "Public folder is a symbolic link"
    if not folder.is_dir():
        return False, f"missing: {folder}"
    if not SHARE_USER:
        return False, "no configured share user"
    try:
        owner = pwd.getpwnam(SHARE_USER)
        entry = folder.stat()
    except (KeyError, OSError) as exc:
        return False, str(exc)
    if entry.st_uid != owner.pw_uid:
        return False, f"owned by UID {entry.st_uid}, expected {owner.pw_uid} ({SHARE_USER})"
    if not (entry.st_mode & 0o200):
        return False, f"not writable by owner {SHARE_USER}"
    return True, f"writable by {SHARE_USER}"


def share_folder_status(share, device=None):
    if not device_mounted_at_nas(device):
        return True, "not checked while storage is outside NAS mode"
    ok, reason = validate_share(dict(share), [])
    if not ok:
        return False, reason
    folder = Path(share["path"])
    if folder.is_symlink():
        return False, "folder is a symbolic link"
    if not folder.is_dir():
        return False, f"missing: {folder}"
    if not SHARE_USER:
        return False, "no configured share user"
    try:
        owner = pwd.getpwnam(SHARE_USER)
        entry = folder.stat()
    except (KeyError, OSError) as exc:
        return False, str(exc)
    if entry.st_uid != owner.pw_uid and not filesystem_uses_mount_permissions(device):
        return False, f"owned by UID {entry.st_uid}, expected {owner.pw_uid} ({SHARE_USER})"
    return True, f"{'read-only' if share.get('read_only') else 'read-write'} at {folder}"


def protected_folder_status(name, device=None):
    if not device_mounted_at_nas(device):
        return True, "not checked while storage is outside NAS mode"
    folder = Path(storage_folder_path(name))
    if folder.is_symlink():
        return False, f"{name} folder is a symbolic link"
    if not folder.is_dir():
        return False, f"missing: {folder}"
    if filesystem_uses_mount_permissions(device):
        filesystem = storage_filesystem(device)
        return True, f"local-only; {filesystem} has no per-folder Unix permissions"
    if not SHARE_USER:
        return False, "no configured share user"
    try:
        owner = pwd.getpwnam(SHARE_USER)
        entry = folder.stat()
    except (KeyError, OSError) as exc:
        return False, str(exc)
    mode = entry.st_mode & 0o777
    if entry.st_uid != owner.pw_uid or mode != 0o700:
        return False, f"expected owner {SHARE_USER} and mode 0700; found UID {entry.st_uid} mode {mode:04o}"
    return True, f"local-only, owned by {SHARE_USER}, mode 0700"


def samba_account_valid():
    if not SHARE_USER:
        return False, "no configured share user"
    if not command_exists("pdbedit"):
        return False, "pdbedit is unavailable"
    result = run(["pdbedit", "-L", "-v", SHARE_USER])
    if result.returncode != 0:
        return False, f"Samba account {SHARE_USER!r} was not found"
    flags = next((line.split(":", 1)[1].strip() for line in result.stdout.splitlines() if line.strip().lower().startswith("account flags:")), "")
    if "D" in flags:
        return False, f"Samba account {SHARE_USER!r} is disabled"
    return True, f"enabled for {SHARE_USER}"


def print_windows_credential_hint():
    print("\nWindows connection help:")
    print("  If Windows cached an old Samba password, disconnect only the affected share in Explorer.")
    print("  Use the addresses shown by 'sudo nasberry status' to reconnect to an enabled share.")


def doctor():
    if not state.get("dashboard_action"):
        print("\n".join(panel("DIAGNOSTICS", ["Storage, Samba, and system health"])))
    results = []
    label_width = 27
    app_path = str(Path(__file__).resolve())
    section_header("SYSTEM")
    results.append(check("Application version", True, f"v{APP_VERSION} at {app_path}", label_width=label_width))
    config_ok, config_detail, config_fix = configuration_check()
    results.append(check("Configuration", config_ok, config_detail, config_fix, label_width))
    results.append(check("Privileges", os.geteuid() == 0 or command_exists("sudo"), "root/sudo available" if os.geteuid() == 0 or command_exists("sudo") else "sudo unavailable", "Run Nasberry as root.", label_width))
    for command in ("mount", "umount", "lsblk", "systemctl", "smbd", "testparm", "ip", "smbpasswd", "pdbedit"):
        results.append(check(f"Required command: {command}", command_exists(command), shutil.which(command) or "missing", "Re-run install.sh.", label_width))
    section_header("STORAGE")
    device = None
    if config_ok:
        try:
            device = configured_storage_device()
        except StorageProbeError as exc:
            results.append(check("Mount state", False, f"unknown: {exc}", STORAGE_RECHECK, label_width))
        else:
            results.append(check("Storage device", True, DEVICE, label_width=label_width))
            active = active_mount_point(device)
            label = storage_mount_state_label(device)
            detail = f"{label} at {active}" if active else label
            if active and not device_mounted_at_nas(device):
                detail += f"; configured Nasberry mount point: {MOUNT_POINT}"
            elif not active and eject_state(device) != "clear":
                detail += f"; physical eject {eject_state_label(device)}"
            results.append(check("Mount state", True, detail, label_width=label_width))
        results.append(check("Mount point", os.path.isdir(MOUNT_POINT), MOUNT_POINT, f"Create it with: sudo mkdir -p {MOUNT_POINT}", label_width))
        try:
            shares = load_shares()
            enabled = [share for share in shares if share.get("enabled", True)]
            detail = f"{len(enabled)} enabled of {len(shares)} configured"
            if not enabled:
                detail = f"{detail}; no Nasberry shares enabled"
            results.append(check("Share configuration", True, detail, label_width=label_width))
            if device is not None:
                for share in enabled:
                    share_ok, share_detail = share_folder_status(share, device)
                    results.append(check(f"[{share['name']}] folder", share_ok, share_detail, "Run 'sudo nasberry repair-samba' to repair it.", label_width))
        except ShareConfigError as exc:
            detail = str(exc)
            fix = "Run 'sudo nasberry setup'." if "missing" in detail else f"Inspect or repair {SHARES_FILE}."
            results.append(check("Share configuration", False, detail, fix, label_width))
        if device is not None:
            for folder_name in ("Private", "Backups"):
                protected_ok, protected_detail = protected_folder_status(folder_name, device)
                results.append(check(f"{folder_name} folder protection", protected_ok, protected_detail, "Run 'sudo nasberry repair-samba' to create or repair it.", label_width))
    else:
        results.append(check("Storage configuration", False, "not checked without valid configuration", config_fix, label_width))
    section_header("SAMBA")
    if config_ok:
        available = service_exists(SAMBA_SERVICE)
        detail = f"{SAMBA_SERVICE} (unverified)" if available is None else SAMBA_SERVICE
        fix = "Check the service manager, then retry." if available is None else "Install Samba or choose the correct service in setup."
        results.append(check("Samba service", bool(available), detail, fix, label_width))
        valid, reason = samba_config_valid()
        results.append(check("Samba shares", valid, reason, "Run 'sudo nasberry repair-samba' to recreate it.", label_width))
        account_ok, account_detail = samba_account_valid()
        results.append(check("Samba account", account_ok, account_detail, f"Run 'sudo smbpasswd -a {SHARE_USER}' to create or reset it." if SHARE_USER else "Run 'sudo nasberry setup'.", label_width))
    else:
        results.append(check("Samba configuration", False, "not checked without valid configuration", config_fix, label_width))
    section_header("NETWORK")
    if device is not None:
        print_connection_info()
    elif config_ok:
        print("Connection information: not checked while storage is unverified")
    else:
        print("Connection information: not checked without valid configuration")
    section_header("RESULT")
    passed = sum(results)
    symbol, color = ("✔", "32") if passed == len(results) else (("⚠", "33") if passed >= len(results) * 0.75 else ("✖", "31"))
    print(styled(f"{symbol} Result: {passed}/{len(results)} checks passed", "1", color))
    return all(results)


def choose_device(non_interactive=False):
    try:
        candidates = detect_storage_devices(for_setup=True)
    except StorageProbeError as exc:
        report_storage_failure(exc)
        return None
    if not candidates:
        log("✖ No suitable formatted storage drives were detected.")
        return None
    if non_interactive:
        if len(candidates) != 1:
            log("✖ More than one eligible drive. Run Setup interactively to select the drive.")
            return None
        return candidates[0]
    print("\nDetected storage drives:")
    for index, item in enumerate(candidates, 1):
        print(f"  {index}) {item.get('path') or item.get('name')}  "
              f"label={terminal_safe_detail(item.get('label') or '-')}  "
              f"size={terminal_safe_detail(str(item.get('size') or '-'))}  filesystem={item.get('fstype')}")
    try:
        answer = input(f"Select drive [1-{len(candidates)}] (default 1): ").strip() or "1"
        if answer.isascii() and answer.isdecimal():
            index = int(answer)
            if 1 <= index <= len(candidates):
                return candidates[index - 1]
    except (ValueError, EOFError):
        pass
    log("✖ Invalid drive selection")
    return None


def setup_device_observation(selected):
    path = selected.get("path") or selected.get("name")
    uuid = selected.get("uuid")
    if not path or not uuid:
        raise StorageProbeError("selected drive has no verified path or UUID")
    # Re-resolve the alias Setup will actually publish. The Setup scan excludes
    # the entire backing disk for each system volume, including stacked roots.
    future = os.environ.get("NASBERRY_DEVICE", f"/dev/disk/by-uuid/{uuid}")
    observed = configured_storage_device(future, expected_uuid=uuid, for_setup=True)
    verify_storage_identity(selected, observed)
    if set(device_mount_points(device=selected)) != set(device_mount_points(device=observed)):
        raise StorageProbeError("the selected drive's mounts changed during Setup")
    return observed


def setup_storage_consent(device):
    return (MOUNT_POINT, frozenset(device_mount_points(device=device)),
            storage_identity(device), device.get("disk_evidence", (None, "unknown"))[0])


def confirm_setup_storage(selected, non_interactive):
    mounts = device_mount_points(device=selected)
    if any(os.path.realpath(point) != os.path.realpath(MOUNT_POINT) for point in mounts):
        if non_interactive or not sys.stdin.isatty():
            log("✖ Setup cannot move externally mounted storage without interactive consent.")
            return None
        log(f"Selected drive: {selected.get('path') or selected['name']!r}")
        log(f"UUID: {selected['uuid']!r}")
        for point in mounts:
            log(f"Current mount: {point}")
        log(f"NAS target: {MOUNT_POINT}")
        try:
            answer = input("Move this selected drive into NAS mode? [y/N]: ").strip().lower()
        except EOFError:
            answer = ""
        if answer not in {"y", "yes"}:
            log("Setup cancelled. The selected drive was left where it was mounted.")
            return None
    return setup_storage_consent(selected)


def print_filesystem_guidance(filesystem):
    filesystem = (filesystem or "unknown").lower()
    print(f"\nSelected filesystem: {filesystem}")
    print("  ext4 is recommended for best reliability and Linux permissions.")
    if filesystem in {"exfat", "fat", "msdos", "ntfs", "ntfs3", "fuseblk", "vfat"}:
        print("  exFAT/NTFS may work for basic sharing but cannot enforce Linux folder permissions as reliably.")
    print("  Nasberry exports enabled shared folders over Samba; Public is created by default.")


def print_shares(shares=None):
    if shares is None:
        shares = load_shares()
    print("\nManaged shared folders (saved settings):")
    if not shares:
        print("  (none configured)")
        return
    for share in shares:
        state_text = "enabled" if share.get("enabled", True) else "disabled"
        mode = "read-only" if share.get("read_only") else "read-write"
        print(f"  - {share['name']}: {state_text}, {mode}, {share['path']}")


def choose_share(shares):
    print_shares(shares)
    name = input("Share name: ").strip()
    return next((share for share in shares if share["name"].lower() == name.lower()), None)


def manage_shares():
    operation_header("MANAGE SHARED FOLDERS", f"Configuration: {SHARES_FILE}")
    if not running_as_root():
        log("✖ Shared folder management must run as root: sudo nasberry shares")
        return False
    if not migrate_missing_legacy_shares_file():
        return False
    try:
        desired = observe_desired_settings()
        shares = load_shares()
        require_desired_settings(desired)
    except (OSError, ShareConfigError) as exc:
        log(f"✖ Share configuration error: {exc}")
        log("Inspect or repair the shares file, or run 'sudo nasberry setup' if this is a new install.")
        return False

    def save_managed_shares():
        nonlocal desired
        try:
            saved = save_shares(shares, expected=desired[1], expected_core=desired[0])
            desired = desired[0], saved
            log("✔ Desired settings saved. Use Apply to change the Samba policy.")
            return True
        except OSError as exc:
            log(f"✖ Could not save share configuration {SHARES_FILE}: {exc}")
            return False

    while True:
        print_shares(shares)
        print("\n  1) Create share")
        print("  2) Enable/disable share")
        print("  3) Set read-only/read-write")
        print("  4) Remove from Nasberry management")
        print("  5) Apply Samba configuration")
        print("  Q) Return")
        print("")
        choice = input("Select an action: ").strip().lower()
        if choice in {"q", ""}:
            return True
        if choice == "1":
            name = input("New share name: ").strip()
            path = input(f"Folder under {MOUNT_POINT} [{name}]: ").strip() or name
            share = {"name": name, "path": path, "enabled": True, "read_only": False}
            ok, reason = validate_share(share, shares)
            if not ok:
                log(f"✖ {reason}")
                continue
            shares.append(share)
            if not save_managed_shares():
                return False
            log(f"Saved new share [{share['name']}]")
        elif choice in {"2", "3", "4"}:
            share = choose_share(shares)
            if not share:
                log("✖ Share not found")
                continue
            if choice == "2":
                share["enabled"] = not share.get("enabled", True)
                if not save_managed_shares():
                    return False
                log(f"Saved [{share['name']}] as {'enabled' if share['enabled'] else 'disabled'}")
            elif choice == "3":
                candidate = {**share, "read_only": not share.get("read_only", False)}
                ok, reason = validate_share(candidate, [item for item in shares if item is not share])
                if not ok:
                    log(f"✖ {reason}")
                    continue
                share["read_only"] = candidate["read_only"]
                if not save_managed_shares():
                    return False
                log(f"Saved [{share['name']}] as {'read-only' if share['read_only'] else 'read-write'}")
            else:
                answer = input(f"Remove [{share['name']}] from Nasberry management? Data is not deleted. [y/N]: ").strip().lower()
                if answer in {"y", "yes"}:
                    shares.remove(share)
                    if not save_managed_shares():
                        return False
                    log(f"Saved removal of [{share['name']}] from Nasberry management")
        elif choice == "5":
            if apply_managed_shares(expected_settings=desired):
                log("✔ Samba configuration applied")
            else:
                log("⚠ Apply did not verify the saved settings. Previous live access may persist.")
        else:
            log("✖ Unknown selection")


def apply_managed_shares(*, expected_settings=None):
    attempted = False
    try:
        with settings_locks(CONFIG_FILE.parent, SHARES_FILE.parent):
            desired = observe_desired_settings()
            if expected_settings is not None:
                require_desired_settings(expected_settings)
            device = configured_storage_device()
            if not device_mounted_at_nas(device):
                raise StorageProbeError("storage is not verified in NAS mode")
            attempted = True
            if not ensure_share_folders(expected_device=device):
                return False
            require_desired_settings(desired)
            recheck_nas_storage(device)
            if not configure_samba_share(expected_device=device, expected_settings=desired):
                return False
        return restart_samba_service(expected_device=device, expected_settings=desired)
    except StorageProbeError as exc:
        return report_storage_failure(exc, attempted=attempted, publish=attempted)
    except OSError as exc:
        log(f"✖ Saved settings could not be applied: {exc}")
        return False


def samba_config_preflight():
    smb_file = Path("/etc/samba/smb.conf")
    missing = [command for command in ("smbd", "testparm") if not command_exists(command)]
    if missing:
        log(f"✖ Required Samba tools are missing: {', '.join(missing)}. Re-run install.sh to install Samba.")
        return False
    if not smb_file.is_file():
        log(f"✖ Samba configuration was not found at {smb_file}. Re-run install.sh to install Samba.")
        return False
    if not os.access(smb_file, os.R_OK | os.W_OK) or not os.access(smb_file.parent, os.W_OK):
        log(f"✖ Samba configuration is not writable/backuppable: {smb_file}")
        return False
    return True


def share_config_preflight():
    try:
        load_shares(check_filesystem=False)
        return True
    except ShareConfigError as exc:
        log(f"✖ Share configuration error: {exc}")
        return False


def migrate_missing_legacy_shares_file():
    if os.path.lexists(SHARES_FILE):
        return True
    smb_file = Path("/etc/samba/smb.conf")
    try:
        with smb_file.open(newline="") as handle:
            text = handle.read()
    except (OSError, UnicodeError) as exc:
        log(f"✖ Could not inspect Samba configuration for legacy share migration: {exc}")
        return False
    ok, reason = legacy_default_public_share_evidence(text)
    if not ok:
        log("✖ Could not safely reconstruct the missing share configuration.")
        log(f"  Reason: {reason}")
        log(f"Restore {SHARES_FILE} from backup or run 'sudo nasberry setup'.")
        return False
    try:
        save_shares([default_share()], expected=None)
    except OSError as exc:
        log(f"✖ Could not migrate legacy share configuration to {SHARES_FILE}: {exc}")
        return False
    log(f"✔ Migrated legacy Nasberry share configuration to {SHARES_FILE}")
    return True


def setup_share_config_preflight():
    if not os.path.lexists(SHARES_FILE):
        return True
    if share_config_preflight():
        return True
    log(f"Inspect or repair {SHARES_FILE}; Setup will not overwrite it automatically.")
    return False


def valid_share_user(share_user):
    return valid_share_user_value(share_user)


def share_user_exists(share_user):
    try:
        pwd.getpwnam(share_user)
        return True
    except (KeyError, TypeError):
        return False


def share_user_preflight(share_user):
    if share_user_exists(share_user):
        return True
    log(f"✖ Configured Linux user does not exist: {share_user!r}")
    log("Run 'sudo nasberry setup' to select a valid share user.")
    return False


def setup_preflight(selected, share_user):
    failures = []
    if os.geteuid() != 0:
        failures.append("setup must run as root: sudo nasberry setup")
    for command in ("smbd", "testparm", "mount", "lsblk", "ip", "smbpasswd", "pdbedit"):
        if not command_exists(command):
            failures.append(f"required command is missing: {command}")

    device_path = selected.get("path") or selected.get("name") or ""
    if not device_path or not os.path.exists(device_path):
        failures.append(f"selected storage device does not exist: {device_path or 'unknown'}")
    if not selected.get("uuid"):
        failures.append(f"no UUID was found for selected storage device: {device_path or 'unknown'}")

    mount_path = Path(MOUNT_POINT)
    if mount_path.is_symlink() or (mount_path.exists() and not mount_path.is_dir()):
        failures.append(f"mount point is unsafe (must be a real directory): {MOUNT_POINT}")
    elif device_path and selected.get("uuid") and os.path.exists(device_path):
        try:
            setup_device_observation(selected)
        except StorageProbeError as exc:
            failures.append(f"storage state unknown: {exc}. {STORAGE_RECHECK}")
    if mount_path.is_dir() and not is_mounted():
        try:
            if any(mount_path.iterdir()):
                failures.append(f"unmounted mount point is not empty: {MOUNT_POINT}")
        except OSError as exc:
            failures.append(f"mount point cannot be inspected safely: {exc}")

    if not valid_share_user(share_user):
        failures.append(f"Linux user is unsafe for Samba configuration: {share_user!r}")
    try:
        pwd.getpwnam(share_user)
    except (KeyError, TypeError):
        failures.append(f"Linux user does not exist: {share_user!r}")

    smb_file = Path("/etc/samba/smb.conf")
    if not smb_file.is_file():
        failures.append(f"Samba configuration was not found: {smb_file}")
    elif not os.access(smb_file, os.R_OK | os.W_OK) or not os.access(smb_file.parent, os.W_OK):
        failures.append(f"Samba configuration is not writable/backuppable: {smb_file}")

    if failures:
        log("✖ Setup preflight failed before any configuration or storage changes:")
        for failure in failures:
            log(f"  - {failure}")
        log("Re-run install.sh for missing Samba/tools, then run 'sudo nasberry doctor'.")
        return False
    log("✔ Setup preflight passed")
    return True


def activate_verified_sharing(action, device, desired):
    """Check the exact policy before the service operation and before recording proof."""
    smb = SAMBA_CONFIG_FILE
    with secure_directory(smb.parent) as directory, SambaTransaction(smb, directory).locked() as transaction:
        samba = transaction.read_live()
        require_desired_settings(desired)
        valid, reason = samba_config_valid()
        if not valid:
            log(f"✖ Refusing to {action} Samba with unverified policy: {reason}")
            log("Run 'sudo nasberry repair-samba' to validate and apply the saved settings.")
            active = service_active()
            log(f"Samba service was observed {samba_activity_label(active)}.")
            write_state(device, active)
            return False
        before = service_active() if action == "start" else None
        fresh_activation = action == "restart" or before is False
        if action == "restart" or before is not True:
            # An unsuccessful or unverified attempt cannot carry forward proof.
            save_applied_policy(desired, transaction, samba, confirmed=False)
        require_desired_settings(desired)
        transaction.require_live(samba)
        device = recheck_nas_storage(device)
        result = change_service(action, SAMBA_SERVICE)
        active = service_active()
        observed = recheck_nas_storage(device)
        write_state(observed, active)
        if result.returncode != 0 or active is not True:
            detail = terminal_safe_detail(result.stderr.strip()) or "activation was not verified"
            log(f"✖ Samba {action} failed: {detail}")
            return False
        require_desired_settings(desired)
        transaction.require_live(samba)
        if fresh_activation:
            save_applied_policy(desired, transaction, samba, confirmed=True)
        elif applied_policy_state(desired, samba) != "applied":
            log("⚠ Samba is active. Applied sharing settings are unverified. Use Apply or Repair Samba.")
            return False
        return True


def restart_samba_service(*, expected_device=None, expected_settings=None):
    attempted = expected_device is not None
    try:
        device = configured_storage_device() if expected_device is None else recheck_nas_storage(expected_device)
        if not device_mounted_at_nas(device):
            log("✖ Refusing to restart sharing without verified NAS storage")
            return False
        available = service_exists(SAMBA_SERVICE)
        if not available:
            detail = "could not be verified" if available is None else "was not found"
            log(f"✖ Samba service '{SAMBA_SERVICE}' {detail}. Run 'sudo nasberry doctor'.")
            write_state(device, available)
            return False
        with settings_locks(CONFIG_FILE.parent, SHARES_FILE.parent):
            desired = observe_desired_settings()
            if expected_settings is not None:
                require_desired_settings(expected_settings)
            attempted = True
            return activate_verified_sharing("restart", device, desired)
    except StorageProbeError as exc:
        return report_storage_failure(exc, attempted=attempted, publish=True)
    except OSError as exc:
        log(f"✖ Could not verify or record the Samba restart: {exc}")
        return False


def restore_share_after_failed_remount(stopped_by_operation, device=None):
    if not stopped_by_operation:
        if device is not None:
            write_state(device, service_active())
        return False
    try:
        if device is None:
            device = configured_storage_device()
        if not device_mounted_at_nas(device):
            log("⚠ Previous sharing service was not restored because storage is not mounted in NAS mode")
            write_state(device, service_active())
            return False
        available = service_exists(SAMBA_SERVICE)
        if not available:
            detail = "could not be verified" if available is None else "was not found"
            log(f"⚠ Previous sharing service could not be restored because '{SAMBA_SERVICE}' {detail}")
            write_state(device, available)
            return False
        valid, reason = samba_config_valid()
        if not valid:
            log(f"⚠ Previous sharing service was not restored because Samba configuration is not safe: {reason}")
            write_state(device, service_active())
            return False
        device = recheck_nas_storage(device)
        result = change_service("start", SAMBA_SERVICE)
        active = service_active()
        observed = recheck_nas_storage(device)
        started = result.returncode == 0 and active is True
        if started:
            log("✔ Previous sharing service restored")
        else:
            log(f"⚠ Previous sharing service could not be restored: {result.stderr.strip() or 'check systemctl status'}")
        write_state(observed, active)
        return started
    except StorageProbeError as exc:
        return report_storage_failure(exc, attempted=True, publish=True)


def prepare_storage_and_configure_samba(device, desired):
    with settings_locks(CONFIG_FILE.parent, SHARES_FILE.parent):
        require_desired_settings(desired)
        if not ensure_storage_layout(expected_device=device) or not ensure_share_folders(expected_device=device):
            return False
        require_desired_settings(desired)
        recheck_nas_storage(device)
        return configure_samba_share(expected_device=device, expected_settings=desired)


def repair_samba_share():
    operation_header("REPAIR SAMBA", "Validating and restoring Nasberry shared folders")
    if not running_as_root():
        log("✖ Samba repair must run as root: sudo nasberry repair-samba")
        return False
    if not SHARE_USER:
        log("✖ No Samba user is configured. Run 'sudo nasberry setup' first.")
        return False
    if not valid_share_user(SHARE_USER):
        log("✖ Configured Samba user contains unsupported characters. Run 'sudo nasberry setup' again.")
        return False
    if not share_user_preflight(SHARE_USER):
        return False
    try:
        device = configured_storage_device()
    except StorageProbeError as exc:
        return report_storage_failure(exc, publish=True)
    if not migrate_missing_legacy_shares_file():
        return False
    if not share_config_preflight():
        return False
    if not samba_config_preflight():
        return False
    try:
        desired = observe_desired_settings()
        if not mount_storage(repair_permissions=True, expected_device=device):
            log("✖ Samba repair failed. Review the validation error above.")
            return False
        prepared = prepare_storage_and_configure_samba(device, desired)
    except StorageProbeError as exc:
        return report_storage_failure(exc, attempted=True, publish=True)
    except OSError as exc:
        log(f"✖ Samba repair could not verify saved settings: {exc}")
        return False
    if not prepared:
        log("✖ Samba repair failed. Review the validation error above.")
        if service_active() is False:
            log("⚠ File sharing remains offline because the repair did not complete safely.")
        return False
    if not restart_samba_service(expected_device=device, expected_settings=desired):
        return False
    log("✔ Samba shares repaired and validated")
    return True


def samba_share_block(share):
    return f"""[{share['name']}]
   path = {share['path']}
   browseable = yes
   available = yes
   read only = {'yes' if share.get('read_only') else 'no'}
   guest ok = no
   valid users = {SHARE_USER}
   force user = {SHARE_USER}
   follow symlinks = no
   wide links = no
   create mask = 0664
   directory mask = 0775
"""


def appliance_samba_config(shares=None):
    if shares is None:
        shares = enabled_shares()
    blocks = "\n".join(samba_share_block(share) for share in shares if share.get("enabled", True))
    return f"{NASBERRY_SAMBA_BEGIN}\n# Managed by NasberryPi. Edit with 'sudo nasberry shares'.\n{blocks}{NASBERRY_SAMBA_END}\n"


def replace_managed_samba_section(text, section):
    cleaned = remove_legacy_nasberry_samba_content(text)
    lines = cleaned.splitlines(keepends=True)
    bounds = current_managed_marker_bounds(lines)
    if bounds is not None:
        begin, end = bounds
        updated = "".join(lines[:begin]) + section + "".join(lines[end + 1:])
    else:
        separator = "" if not cleaned or cleaned.endswith(("\n", "\r")) else "\n"
        updated = cleaned + separator + section
    valid, _, reason = managed_samba_share_names(updated)
    if not valid:
        raise SambaConfigError(reason)
    return updated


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


def settings_file_snapshot(path):
    path = Path(os.path.abspath(path))
    with secure_directory(path.parent, missing=True) as directory:
        if directory is None:
            return None
        try:
            os.stat(path.name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            return None
        return read_snapshot(directory, path.name)


def unchanged_file(current, expected):
    if current is None or expected is None:
        return current is expected
    return same_snapshot(current, expected)


def require_settings_file(path, expected):
    if not unchanged_file(settings_file_snapshot(path), expected):
        raise SambaFileError(f"newer settings at {path} were preserved; reopen the operation")


def observe_desired_settings():
    core = settings_file_snapshot(CONFIG_FILE)
    shares = settings_file_snapshot(SHARES_FILE)
    if core is None or shares is None:
        raise SambaFileError("core or share settings are missing")
    # Interactive commands can outlive the configuration they loaded.
    if CONFIG_FILE == settings_origin[0] and core.data != settings_origin[1]:
        raise SambaFileError(f"core settings changed; restart Nasberry to load {CONFIG_FILE}")
    return core, shares


def require_desired_settings(expected):
    require_settings_file(CONFIG_FILE, expected[0])
    require_settings_file(SHARES_FILE, expected[1])


def ensure_settings_directory(path):
    with secure_directory(os.path.abspath(path), missing=True) as directory:
        if directory is None:
            path.mkdir(mode=0o700, parents=True, exist_ok=True)


def write_settings_file(path, write, verify, *, sync_directory=False):
    descriptor, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temp = Path(temp_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            write(handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp, 0o600)
        staged = settings_file_snapshot(temp)
        verify()
        temp.replace(path)
        published = settings_file_snapshot(path)
        if staged is None or published is None or not same_snapshot(published, staged, renamed=True):
            raise SambaFileError(f"{path} changed during publication; reopen the operation")
        if sync_directory:
            with secure_directory(os.path.abspath(path.parent)) as directory:
                os.fsync(directory)
        return published
    except BaseException:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def settings_json_writer(data):
    def write(handle):
        json.dump(data, handle, indent=2)
        handle.write("\n")
    return write


def applied_settings_path():
    path = SHARES_FILE.with_name("applied-shares.json")
    if os.path.abspath(path) in {os.path.abspath(CONFIG_FILE), os.path.abspath(SHARES_FILE)}:
        raise SambaFileError("applied evidence path conflicts with a settings file")
    return path


def file_fingerprint(snapshot):
    return hashlib.sha256(repr(file_signature(snapshot.info)).encode() + b"\0" + snapshot.data).hexdigest()


def desired_fingerprint(desired):
    context = (DEVICE, MOUNT_POINT, SHARE_USER, SAMBA_SERVICE, *(file_fingerprint(item) for item in desired))
    return hashlib.sha256(json.dumps(context).encode()).hexdigest()


def applied_policy_state(desired, samba):
    """Compare previously verified activation with the desired and live files."""
    if samba is None:
        return "unverified"
    try:
        evidence = settings_file_snapshot(applied_settings_path())
        if (evidence is None or evidence.info.st_uid != os.geteuid()
                or stat.S_IMODE(evidence.info.st_mode) != 0o600):
            return "unverified"
        record = json.loads(evidence.data.decode("utf-8"))
        if not isinstance(record, dict) or set(record) != {"desired", "samba"} or not all(
            isinstance(value, str) and re.fullmatch("[a-f0-9]{64}", value) for value in record.values()
        ):
            return "unverified"
        if record["samba"] != file_fingerprint(samba):
            return "unverified"
        return "applied" if record["desired"] == desired_fingerprint(desired) else "pending"
    except (OSError, UnicodeError, ValueError, RecursionError):
        return "unverified"


def save_applied_policy(desired, transaction, samba, *, confirmed):
    path = applied_settings_path()
    original = settings_file_snapshot(path)
    payload = None
    if confirmed:
        payload = {"desired": desired_fingerprint(desired), "samba": file_fingerprint(samba)}

    def verify():
        require_settings_file(path, original)
        require_desired_settings(desired)
        transaction.require_live(samba)

    write_settings_file(path, settings_json_writer(payload), verify, sync_directory=True)


def sharing_label(enabled, device, activity, policy):
    if activity is None:
        return "sharing unknown"
    if policy == "pending":
        return "changes pending" if activity else "offline; changes pending"
    if not activity or (enabled and not nasberry_sharing_online(enabled, device=device, activity=activity)):
        return "sharing offline"
    if policy != "applied":
        return "sharing unverified"
    return "sharing online" if enabled else "no shares enabled"


def observed_share_status():
    # The status cache already bounds this work. No testparm or service control.
    try:
        desired = observe_desired_settings()
    except OSError:
        return enabled_shares(), "unverified"
    enabled = enabled_shares()
    try:
        samba = settings_file_snapshot(SAMBA_CONFIG_FILE)
        require_desired_settings(desired)
    except OSError:
        return enabled, "unverified"
    return enabled, applied_policy_state(desired, samba)


def configure_samba_share(*, expected_device=None, expected_settings=None):
    smb_file = Path("/etc/samba/smb.conf")
    if not valid_share_user(SHARE_USER):
        log("✖ Refusing to create Samba configuration with an unsafe share user")
        return False
    if not share_user_preflight(SHARE_USER):
        return False
    try:
        if expected_settings is not None:
            require_desired_settings(expected_settings)
        expected = enabled_shares()
        managed_section = appliance_samba_config(expected)
    except (OSError, ShareConfigError) as exc:
        log(f"✖ Share configuration error: {exc}")
        return False
    if not samba_config_preflight():
        return False

    backup_path = None
    publication_started = False
    try:
        with secure_directory(smb_file.parent) as directory, SambaTransaction(smb_file, directory).locked() as transaction:
            original = transaction.read_live()
            try:
                updated = replace_managed_samba_section(original.data.decode("utf-8"), managed_section)
            except SambaConfigError as exc:
                log(f"✖ Samba configuration cannot be updated safely: {exc}")
                return False
            log("Updating the NasberryPi managed Samba section only.")
            try:
                backup, saved = transaction.backup(original, "nasberry")
            except OSError as exc:
                log(f"✖ Could not preserve Samba configuration backup: {exc}")
                return False
            backup_path = smb_file.parent / backup
            log(f"Preserved previous Samba configuration at {backup_path}")

            with transaction.staged(updated.encode("utf-8"), original.info) as (name, staged):
                candidate = smb_file.parent / name
                valid, detail = check_managed_policy(updated, samba_shares(candidate), expected)
                if not valid:
                    log(f"✖ Samba config validation failed: {detail}")
                    return False
                if expected_settings is not None:
                    require_desired_settings(expected_settings)
                if expected_device is not None:
                    fresh = recheck_nas_storage(expected_device)
                    try:
                        verified_shares = prepare_folders(fresh, verify_only=True)
                        if appliance_samba_config(verified_shares) != managed_section:
                            raise ShareConfigError("share settings changed while preparing the Samba candidate")
                    except (KeyError, OSError, ShareConfigError) as exc:
                        log(f"✖ Samba configuration was not installed: {exc}")
                        return False
                    if expected_settings is not None:
                        require_desired_settings(expected_settings)
                    recheck_nas_storage(fresh)
                publication_started = True
                published = transaction.publish(name, staged, original)

            valid, reason = samba_config_valid()
            if valid:
                transaction.require_live(published)
                log("✔ Samba configured with Nasberry managed shares")
                return True
            log(f"✖ Samba config validation failed: {reason}")
            try:
                transaction.restore(backup, saved, published, original)
            except OSError as exc:
                log(f"✖ Automatic restore from backup failed: {exc}")
                log(f"Preserved backup: {backup_path}")
                log("Review the live file and the backup before restoring or running 'sudo nasberry repair-samba'.")
                return False
            log("✔ Restored the previous Samba configuration")
            return False
    except SambaConfigError as exc:
        log(f"✖ Samba config validation failed: {exc}")
        return False
    except (OSError, UnicodeError) as exc:
        log(f"✖ Could not update Samba configuration {smb_file}: {exc}")
        if backup_path is not None:
            log(f"Preserved backup: {backup_path}")
            if publication_started:
                log("Review the live file and the backup before restoring or retrying.")
        return False
    except KeyboardInterrupt:
        if publication_started:
            log(f"⚠ Samba publication or recovery was interrupted. Verify the live file. Backup: {backup_path}")
        raise


def setup(non_interactive=False, skip_pin=False, share_user_arg=None):
    operation_header("SETUP", "Configuring Nasberry appliance storage and sharing")
    if not running_as_root():
        log("✖ Setup changes system files and must run as root: sudo nasberry setup")
        return False
    if CONFIG_STATUS == "invalid" or CONFIG_RUNTIME_ERROR:
        require_valid_config("setup")
        log(f"Refusing to overwrite {CONFIG_FILE} automatically.")
        return False
    selected = choose_device(non_interactive)
    if not selected:
        return False
    if not non_interactive:
        default_user = os.environ.get("SUDO_USER") or getpass.getuser()
        share_user = input(f"Linux user allowed to access the share [{default_user}]: ").strip() or default_user
    else:
        share_user = share_user_arg or os.environ.get("NASBERRY_SHARE_USER") or settings.get("share_user")
    print_filesystem_guidance(selected.get("fstype"))
    if not setup_preflight(selected, share_user):
        return False
    if not setup_share_config_preflight():
        return False
    consent = confirm_setup_storage(selected, non_interactive)
    if consent is None:
        return False
    try:
        selected = setup_device_observation(selected)
        if consent != setup_storage_consent(selected):
            raise StorageProbeError("the storage identity, mounts or NAS target changed after Setup consent")
    except StorageProbeError as exc:
        log("✖ Setup stopped before writing settings or moving storage.")
        return report_storage_failure(exc)
    if not ensure_default_shares_file() or not share_config_preflight():
        return False
    pin_hash = settings.get("pin_hash", "")
    if not skip_pin:
        if non_interactive:
            log("✖ Non-interactive setup requires --skip-pin; run interactive setup afterward to set a PIN.")
            return False
        first = getpass.getpass("Create a new NAS PIN (at least 4 characters): ").strip()
        second = getpass.getpass("Confirm NAS PIN: ").strip()
        if len(first) < 4 or first != second:
            log("✖ PINs did not match or were too short")
            return False
        pin_hash = hash_pin(first)
    try:
        selected = setup_device_observation(selected)
        if consent != setup_storage_consent(selected):
            raise StorageProbeError("the storage identity, mounts or NAS target changed after Setup consent")
    except StorageProbeError as exc:
        log("✖ Setup stopped before publishing NAS settings or moving storage.")
        return report_storage_failure(exc)
    previous_settings = dict(settings)
    settings["device"] = f"/dev/disk/by-uuid/{selected['uuid']}"
    settings["mount_point"] = MOUNT_POINT
    settings["share_name"] = "Public"
    settings["share_user"] = share_user
    if not skip_pin:
        settings["pin_hash"] = pin_hash
    try:
        save_config()
    except OSError as exc:
        settings.clear()
        for key, value in previous_settings.items():
            settings[key] = value
        log(f"✖ Could not save configuration {CONFIG_FILE}: {exc}")
        return False
    if not publish_config_from_disk():
        detail, fix = config_problem()
        log(f"✖ Saved configuration could not be validated: {detail}")
        if fix:
            log(f"  {fix}")
        return False
    if not share_config_preflight():
        return False
    password_updated = False
    try:
        desired = observe_desired_settings()
        configured = (
            mount_storage(repair_permissions=True, expected_device=selected, setup_consent=consent)
            and prepare_storage_and_configure_samba(selected, desired)
        )
        if configured and settings.get("share_user") and not non_interactive and command_exists("smbpasswd"):
            recheck_nas_storage(selected)
            log(f"Set the Samba network password for {settings['share_user']}:")
            password_result = subprocess.run(["smbpasswd", "-a", settings["share_user"]], check=False)
            account_ok, account_detail = samba_account_valid() if password_result.returncode == 0 else (False, "smbpasswd failed")
            configured = password_result.returncode == 0 and account_ok
            password_updated = configured
            if not configured:
                log(f"✖ Samba password/account setup failed: {account_detail}")
        if configured:
            configured = restart_samba_service(expected_device=selected, expected_settings=desired)
    except StorageProbeError as exc:
        configured = report_storage_failure(exc, attempted=True, publish=True)
    except OSError as exc:
        log(f"✖ Setup could not verify saved settings: {exc}")
        configured = False
    if configured:
        log(f"✔ Setup complete; configuration saved to {CONFIG_FILE}")
        if password_updated:
            try:
                has_enabled_shares = bool(enabled_shares())
            except ShareConfigError as exc:
                log(f"⚠ Connection help unavailable: {exc}")
                has_enabled_shares = False
            if has_enabled_shares:
                print_windows_credential_hint()
    else:
        log(f"✖ Setup incomplete. Core settings were saved to {CONFIG_FILE}, but Samba is not ready.")
        log("Run 'sudo nasberry doctor' before retrying. Use 'sudo nasberry setup' to select storage again or 'sudo nasberry repair-samba' to finish configuring verified storage.")
    return configured


def terminal_size():
    return shutil.get_terminal_size(fallback=(80, 24))


def terminal_width(viewport=None):
    columns = max(1, (terminal_size() if viewport is None else viewport).columns)
    width = min(max(1, columns - 2), 100)
    if width > 1 and (columns - width) % 2:
        width -= 1
    return max(1, width)


def terminal_height():
    return max(8, terminal_size().lines)


def fit_text(text, width):
    if width <= 0:
        return ""
    if width == 1 and len(text) > 1:
        return "…"
    return text if len(text) <= width else text[:max(1, width - 1)] + "…"


def color_enabled():
    return (
        sys.stdout.isatty()
        and os.environ.get("TERM", "dumb") != "dumb"
        and "NO_COLOR" not in os.environ
    )


def styled(text, *codes):
    if color_enabled() and codes:
        return f"\033[{';'.join(codes)}m{text}\033[0m"
    return text


def highlight(text):
    return styled(text, "1", "30", "46")


def panel(title, lines, width=None, selected=None, accent="36", wrap=True):
    width = width or terminal_width()
    inner = width - 4
    rule = "─" * (width - len(title) - 5)
    output = [styled(f"┌─ {title} {rule}┐", "1", accent)]
    for index, line in enumerate(lines):
        wrapped = (
            textwrap.wrap(str(line), inner, break_long_words=True, break_on_hyphens=False) or [""]
            if wrap
            else [fit_text(str(line), inner)]
        )
        for part in wrapped:
            content = f" {fit_text(part, inner):<{inner}} "
            left_edge = styled("│", accent)
            right_edge = styled("│", accent)
            output.append(f"{left_edge}{highlight(content) if index == selected else content}{right_edge}")
    output.append(styled(f"└{'─' * (width - 2)}┘", "1", accent))
    return output


def centered_line(text, width=None):
    width = width or terminal_width()
    return fit_text(text, width).center(width)


def centered(lines, viewport=None):
    width = terminal_width() if viewport is None else terminal_width(viewport)
    size = terminal_size() if viewport is None else viewport
    indent = " " * max(0, (size.columns - width) // 2)
    return "\n".join(indent + line for line in lines)


def menu_mount_status(device=None, *, activity=None):
    try:
        if device is None:
            device = configured_storage_device()
    except StorageProbeError as exc:
        return "✖ unknown", f"{exc}. {STORAGE_RECHECK}"
    if device_mounted_at_nas(device):
        return "● mounted in NAS mode", active_mount_point(device)
    mounts = device_mount_points(device=device)
    if mounts:
        return "● mounted elsewhere", ", ".join(mounts)
    if disconnect_state(device, activity) != "clear":
        return "○ volume unmounted", "Do not disconnect"
    return "○ safely unmounted", f"{MOUNT_POINT} (configured)"


def menu_status_lines():
    if not config_ready():
        detail, _fix = config_problem()
        state_text = "○ not configured" if CONFIG_STATUS == "missing" and not CONFIG_RUNTIME_ERROR else "✖ configuration error"
        return [
            f"Configuration {state_text}",
            fit_text(detail, terminal_width() - 4),
            "Storage      not checked",
            "Sharing      not checked",
            "Setup        run setup" if CONFIG_STATUS == "missing" and not CONFIG_RUNTIME_ERROR else f"Config file  {CONFIG_FILE}",
            "Diagnostics  available",
        ]
    try:
        device = configured_storage_device()
    except StorageProbeError as exc:
        return [
            MENU_STORAGE_UNKNOWN,
            f"Details      {exc}",
            "Sharing      not verified",
            "Space        unknown",
            "Retry status or doctor.",
            "Do not disconnect until verified.",
        ]
    activity = service_active()
    mount_state, mount_location = menu_mount_status(device, activity=activity)
    eject_unverified = eject_state(device) != "mounted" and disconnect_state(device, activity) != "clear"
    service_detail = ("Share mode   Multiple shared folders" if activity is False else
                      f"Samba service  {samba_activity_label(activity)}")
    try:
        enabled, policy = observed_share_status()
        share_detail = f"{len(enabled)} enabled share(s)"
        label = sharing_label(enabled, device, activity, policy)
        symbol = "●" if label == "sharing online" else "○" if label != "sharing unknown" else "✖"
        sharing_text = f"{symbol} {label}"
        if label == "sharing online":
            service_detail += "   Multiple shared folders"
    except ShareConfigError:
        share_detail = "share config error"
        sharing_text = "✖ share config error"
    return [
        MENU_EJECT_UNVERIFIED if eject_unverified else f"Storage      ● present   {mount_state}",
        f"Sharing      {sharing_text}   {share_detail}",
        "Eject        Do not disconnect" if eject_unverified else f"Mount point  {mount_location}",
        f"Share user   {SHARE_USER or 'not configured'}",
        service_detail,
        f"Space        {disk_usage(device)}",
    ]


class DashboardStatusCache:
    def __init__(self, ttl=DASHBOARD_STATUS_TTL, clock=None):
        self.ttl = ttl
        self.clock = clock
        self.lines = None
        self.refreshed_at = None

    def get(self):
        now = self.clock() if self.clock else time.monotonic()
        if self.lines is None or self.refreshed_at is None or now - self.refreshed_at >= self.ttl:
            self.lines = menu_status_lines()
            self.refreshed_at = now
        return self.lines

    def invalidate(self):
        self.lines = None
        self.refreshed_at = None


def compact_menu(actions, selected, width, height, *, warning="", service_detail="", viewport=None):
    tiny = height <= len(actions) + 3
    title = service_detail if tiny and service_detail else f"NASBERRY v{APP_VERSION}"
    lines = [styled(centered_line(title, width), "1", "36")]
    if not tiny:
        lines.append(styled(centered_line(service_detail or "NETWORK STORAGE CONSOLE", width), "2", "37"))
    for index, (shortcut, (label, _)) in enumerate(actions.items()):
        marker = "❯" if index == selected else " "
        lines.append(f"{marker} {shortcut} {fit_text(label, width - 4)}")
    marker = "❯" if selected == len(actions) else " "
    lines.append(f"{marker} Q Exit")
    help_text = "↑/↓ Navigate  Enter Select  1–9 Shortcut  Q Exit"
    if tiny:
        help_text = "↑/↓ Enter  1–9  Q"
    if warning:
        help_text = warning
        if warning == "DO NOT DISCONNECT" and width < len(warning):
            help_text = "DON'T EJECT"
        elif width < len(help_text) and warning not in {"Sharing unknown", "Samba unknown", "Samba active"}:
            help_text = "UNKNOWN: DON'T EJECT"
    lines.append(centered_line(help_text, width))
    return centered(lines, viewport)


def menu_frame(actions, selected, width, status_lines, compact=False, viewport=None):
    lines = [
        styled(centered_line("NASBERRY", width), "1", "36"),
        styled(centered_line(f"VERSION {APP_VERSION}", width), "1", "35"),
        styled(centered_line("◆  NETWORK STORAGE CONSOLE  ◆", width), "2", "37"),
    ]
    if not compact:
        lines.append("")
    lines.extend(panel("SYSTEM STATUS", status_lines, width, accent="34", wrap=not compact))
    if not compact:
        lines.append("")
    menu_lines = []
    for index, (shortcut, (label, _)) in enumerate(actions.items()):
        marker = "❯" if index == selected else " "
        menu_lines.append(f"{marker}  {shortcut}   {label}")
    menu_lines.append("   Q   Exit")
    lines.extend(panel("MAIN MENU", menu_lines, width, selected, accent="36", wrap=False))
    if not compact:
        lines.append("")
    help_text = "↑/↓ Navigate  •  Enter Select  •  1–9 Shortcut  •  Q Exit"
    lines.append(styled(centered_line(help_text, width), "2", "37"))
    return centered(lines, viewport)


def dashboard_too_small(actions, viewport):
    return viewport.columns < 12 or viewport.lines < len(actions) + 3


def tiny_dashboard(actions, viewport, status_lines):
    width = terminal_width(viewport)
    height = max(1, viewport.lines)
    warning = None
    if status_lines:
        if status_lines[0] in {MENU_STORAGE_UNKNOWN, MENU_EJECT_UNVERIFIED}:
            warning = "DO NOT DISCONNECT" if width >= 17 else "DON'T EJECT"
        elif any("sharing unknown" in line for line in status_lines):
            warning = "Samba unknown"
    lines = ([warning] if warning else []) + ["Resize terminal", "Q Exit"]
    return centered([centered_line(line, width) for line in lines[:height]], viewport)


def render_menu(actions, selected=0, status_lines=None, *, viewport=None):
    width = terminal_width() if viewport is None else terminal_width(viewport)
    height = terminal_height() if viewport is None else max(1, viewport.lines)
    if viewport is not None and dashboard_too_small(actions, viewport):
        return tiny_dashboard(actions, viewport, status_lines)

    def render_compact():
        warning = ""
        service_detail = next(
            (line.replace("Samba service  ", "Samba ", 1)
             for line in status_lines or () if line.startswith("Samba service  ")),
            "",
        )
        if status_lines and status_lines[0] == MENU_STORAGE_UNKNOWN:
            warning = "Storage unknown · Do not disconnect"
        elif status_lines and status_lines[0] == MENU_EJECT_UNVERIFIED:
            warning = "DO NOT DISCONNECT" if service_detail else "Eject unverified · Do not disconnect"
        elif status_lines and any("sharing unknown" in line for line in status_lines):
            warning = "Sharing unknown"
        elif status_lines and any("changes pending" in line for line in status_lines):
            warning = "Changes pending"
        elif status_lines and any("sharing unverified" in line for line in status_lines):
            warning = "Sharing unverified"
        elif service_detail:
            warning, service_detail = service_detail, ""
        return compact_menu(actions, selected, width, height, warning=warning, service_detail=service_detail, viewport=viewport)

    if width < 40 or height < len(actions) + 6:
        return render_compact()

    status_lines = status_lines if status_lines is not None else menu_status_lines()
    full = menu_frame(actions, selected, width, status_lines, compact=False, viewport=viewport)
    if len(full.splitlines()) <= height:
        return full
    compact = menu_frame(actions, selected, width, status_lines, compact=True, viewport=viewport)
    if len(compact.splitlines()) <= height:
        return compact
    return render_compact()


def read_menu_key():
    if not sys.stdin.isatty():
        return input("\n  Select an action [1-9]: ").strip().lower()
    key = sys.stdin.read(1)
    if key == "\x1b":
        key += sys.stdin.read(2)
    return key.lower()


DASHBOARD_INPUT_TIMEOUT = 0.15
DASHBOARD_ESCAPE_TIMEOUT = 0.08


def dashboard_viewport(terminal):
    """Use the actual output TTY, not stale LINES/COLUMNS environment values."""
    try:
        if terminal.alternate_enabled and os.isatty(terminal.descriptor):
            size = os.get_terminal_size(terminal.output_stream.fileno())
            if size.columns > 0 and size.lines > 0:
                return size
    except (AttributeError, OSError, ValueError):
        pass
    return None


def read_live_menu_key(descriptor):
    """Wait briefly for a key; never block redraw waiting for a lone Escape."""
    def read_byte(timeout):
        if not select.select([descriptor], [], [], timeout)[0]:
            return None
        return os.read(descriptor, 1)

    first = read_byte(DASHBOARD_INPUT_TIMEOUT)
    if first is None:
        return None  # Idle: size may have changed but no action was requested.
    if first == b"":
        return "q"  # The actual terminal closed.
    if first != b"\x1b":
        return first.decode("ascii", errors="ignore").lower()
    end = time.monotonic() + DASHBOARD_ESCAPE_TIMEOUT
    def next_byte():
        return read_byte(max(0, end - time.monotonic()))
    prefix = next_byte()
    if prefix not in {b"[", b"O"}:
        return ""
    tail = bytearray()
    while time.monotonic() < end and len(tail) < 128:
        part = next_byte()
        if not part:
            return ""
        tail.extend(part)
        if 0x40 <= part[0] <= 0x7e:
            # Legacy X10 mouse packets include three more bytes after CSI M.
            if prefix == b"[" and tail == b"M":
                for _ in range(3):
                    if not next_byte():
                        break
                return ""
            if tail in (b"A", b"B"):
                return "\x1b[" + tail.decode("ascii").lower()
            return ""  # Other escape sequences are not menu shortcuts.
    return ""


class DashboardTerminal:
    def __init__(self, input_stream=None, output_stream=None):
        self.input_stream = input_stream or sys.stdin
        self.output_stream = output_stream or sys.stdout
        self.input_tty = self.input_stream.isatty()
        self.output_tty = self.output_stream.isatty()
        self.alternate_enabled = self.input_tty and self.output_tty
        self.descriptor = self.input_stream.fileno() if self.input_tty else None
        self.original = termios.tcgetattr(self.descriptor) if self.input_tty else None
        self.navigation_active = False
        self.alternate_active = False
        self.cursor_hidden = False
        self.title_enabled = self.alternate_enabled and os.environ.get("TERM", "dumb") != "dumb"
        self.title_saved = False

    def set_dashboard_title(self):
        if self.title_enabled and not self.title_saved:
            try:
                self.output_stream.write("\033[22;0t")
                self.title_saved = True
                self.output_stream.write("\033]0;NasberryPi\007")
                self.output_stream.flush()
            except Exception:
                pass  # Optional terminal metadata must not prevent dashboard use.

    def restore_title(self):
        if self.title_saved:
            try:
                self.output_stream.write("\033[23;0t")
                self.output_stream.flush()
            except Exception:
                pass
            finally:
                self.title_saved = False

    def enable_navigation_mode(self):
        if self.input_tty and not self.navigation_active:
            tty.setcbreak(self.descriptor, termios.TCSANOW)
            self.navigation_active = True

    def restore_normal_mode(self, flush_input=False, suppress_errors=False):
        if self.input_tty and self.original is not None and self.navigation_active:
            when = termios.TCSAFLUSH if flush_input else termios.TCSADRAIN
            try:
                termios.tcsetattr(self.descriptor, when, self.original)
            except Exception:
                if not suppress_errors:
                    raise
            finally:
                self.navigation_active = False

    def enter_alternate_screen(self):
        if self.alternate_enabled and not self.alternate_active:
            self.alternate_active = True
            self.output_stream.write("\033[?1049h")
            self.output_stream.flush()

    def leave_alternate_screen(self, suppress_errors=False):
        if self.alternate_enabled and self.alternate_active:
            try:
                self.output_stream.write("\033[?1049l")
                self.output_stream.flush()
            except Exception:
                if not suppress_errors:
                    raise
            finally:
                self.alternate_active = False

    def hide_cursor(self):
        if self.alternate_enabled and not self.cursor_hidden:
            self.output_stream.write("\033[?25l")
            self.cursor_hidden = True
            self.output_stream.flush()

    def show_cursor(self, suppress_errors=False):
        if self.output_tty and self.cursor_hidden:
            try:
                self.output_stream.write("\033[?25h")
                self.output_stream.flush()
            except Exception:
                if not suppress_errors:
                    raise
            finally:
                self.cursor_hidden = False

    def close(self, flush_input=True, suppress_errors=False):
        first_error = None
        for cleanup in (
            lambda: self.restore_normal_mode(flush_input=flush_input, suppress_errors=suppress_errors),
            lambda: self.show_cursor(suppress_errors=suppress_errors),
            lambda: self.leave_alternate_screen(suppress_errors=suppress_errors),
            self.restore_title,
        ):
            try:
                cleanup()
            except Exception as exc:
                if first_error is None:
                    first_error = exc
        if first_error is not None and not suppress_errors:
            raise first_error

    def __enter__(self):
        try:
            self.enter_alternate_screen()
            self.set_dashboard_title()
            self.hide_cursor()
            self.enable_navigation_mode()
            return self
        except BaseException:
            self.close(flush_input=True, suppress_errors=True)
            raise

    def __exit__(self, exc_type, _exc, _traceback):
        self.close(flush_input=True, suppress_errors=exc_type is not None)
        return False


def show_action_feedback(label, mode="action"):
    messages = {
        "action": "Executing requested operation. Status updates will appear below.",
        "prompt": "Complete the prompts below, then return to the dashboard.",
        "report": "Review the report below, then return to the dashboard.",
    }
    clear()
    print(centered(panel("NASBERRY", [label, messages.get(mode, messages["action"])])))


def show_menu_exit():
    clear()
    print(centered(panel("NASBERRY", ["Dashboard closed safely.", "No shutdown or unmount action was run."])))
    print()


def banner():
    print(f"\nNASBERRY NETWORK STORAGE SYSTEM v{APP_VERSION}\n")


def print_disconnect_warning(device, activity, *, width=15):
    physical = eject_state(device)
    if physical == "mounted" or disconnect_state(device, activity) == "clear":
        return
    print(f"{'Physical eject':<{width}}: {eject_state_label(device)}")
    if physical == "clear":
        print(f"{'Disconnect':<{width}}: DO NOT DISCONNECT")


def status():
    if not config_ready():
        detail, fix = config_problem()
        print(f"Configuration : {CONFIG_STATUS}")
        print(f"Details       : {detail}")
        if fix:
            print(f"Next step     : {fix}")
        return False
    try:
        device = configured_storage_device()
    except StorageProbeError as exc:
        device = None
        problem = str(exc)
    activity = service_active()
    policy = "unverified"
    try:
        enabled, policy = observed_share_status()
        share_count = str(len(enabled))
        sharing_text = sharing_label(enabled, device, activity, policy) if device is not None else "not verified"
    except ShareConfigError as exc:
        enabled = None
        share_count = f"configuration error: {exc}"
        sharing_text = "share config error"
    print(f"Storage device : {DEVICE} ({'present' if device is not None else 'unverified'})")
    mount_label = storage_mount_state_label(device, activity=activity) if device is not None else "unknown"
    print(f"Mount state    : {mount_label}")
    if device is not None:
        print_disconnect_warning(device, activity)
    print(f"Samba service  : {samba_activity_label(activity)}")
    print(f"File sharing   : {sharing_text}")
    print("Share mode     : Multiple shared folders")
    print(f"Enabled shares : {share_count} (saved settings)")
    if enabled is not None and policy != "applied":
        print("Apply status   : " + ("changes pending" if policy == "pending" else "unverified") +
              ". Use Apply in Manage Shares or run 'sudo nasberry repair-samba'.")
    print(f"Disk space     : {disk_usage(device) if device is not None else 'unknown'}")
    mount_point = active_mount_point(device) if device is not None else ""
    print(f"Mount point    : {mount_point or MOUNT_POINT}")
    print(f"Share user     : {SHARE_USER or 'not configured'}")
    if device is None:
        print(f"Details        : {problem}")
        print(f"Next step      : {STORAGE_RECHECK}")
        return False
    if enabled and sharing_text == "sharing online":
        print_connection_info(enabled)
    return enabled is not None and activity is not None


def storage_info():
    if not config_ready():
        detail, fix = config_problem()
        print(f"Configuration       : {CONFIG_STATUS}")
        print(f"Details             : {detail}")
        if fix:
            print(f"Next step           : {fix}")
        return False
    print(f"Storage device      : {DEVICE}")
    try:
        device = configured_storage_device()
    except StorageProbeError as exc:
        print(f"Mount state         : unknown ({exc})")
        print(f"Next step           : {STORAGE_RECHECK}")
        return False
    print("Device              : present")
    print(f"Filesystem          : {storage_filesystem(device)}")
    activity = service_active() if eject_state(device) != "mounted" else None
    print(f"Mount state         : {storage_mount_state_label(device, activity=activity)}")
    print_disconnect_warning(device, activity, width=20)
    if eject_state(device) != "mounted" and activity is not False:
        print(f"Samba service       : {samba_activity_label(activity)}")
    print(f"Active mount point  : {active_mount_point(device) or '-'}")
    print(f"Nasberry mount point: {MOUNT_POINT}")
    print(f"Disk space          : {disk_usage(device)}")
    return eject_state(device) == "mounted" or activity is not None


def protected(action):
    if verify_pin():
        return action()
    log("ACCESS DENIED")
    return False


def run_dashboard_action(action):
    state["dashboard_action"] = True
    try:
        return action()
    finally:
        state.pop("dashboard_action", None)


def menu():
    actions = {
        "1": ("Start sharing files", lambda: protected(start_share)),
        "2": ("Stop sharing files", lambda: protected(stop_share)),
        "3": ("Connect storage drive", mount_storage),
        "4": ("Safely eject storage drive", unmount_storage),
        "5": ("Emergency lock", panic_lock),
        "6": ("Diagnostics", doctor),
        "7": ("Setup / change drive", setup),
        "8": ("Repair Samba share", repair_samba_share),
        "9": ("Manage shared folders", manage_shares),
    }

    action_modes = {
        "1": "action",
        "2": "action",
        "3": "action",
        "4": "action",
        "5": "action",
        "6": "report",
        "7": "prompt",
        "8": "prompt",
        "9": "prompt",
    }

    selected = 0
    action_keys = list(actions)
    clean_exit = False
    terminal = DashboardTerminal()
    status_cache = DashboardStatusCache()
    config_dependent_actions = {"1", "3", "4", "8", "9"}

    def run_selected_action(key):
        label, action = actions[key]
        terminal.restore_normal_mode(flush_input=True)
        terminal.show_cursor()
        terminal.leave_alternate_screen()
        show_action_feedback(label, action_modes.get(key, "action"))
        if key in config_dependent_actions and not require_valid_config(label):
            pass
        else:
            run_dashboard_action(action)
        status_cache.invalidate()
        pause()
        terminal.enter_alternate_screen()
        terminal.hide_cursor()
        terminal.enable_navigation_mode()

    try:
        with terminal:
            live = dashboard_viewport(terminal) is not None
            last_viewport = None
            redraw = True
            while state["running"]:
                if live:
                    viewport = dashboard_viewport(terminal)
                    if viewport is None:
                        viewport = terminal_size()
                    if redraw or viewport != last_viewport:
                        frame = render_menu(actions, selected, status_cache.get(), viewport=viewport)
                        latest = dashboard_viewport(terminal)
                        if latest is not None and latest != viewport:
                            continue  # Resize during frame construction; do not draw stale geometry.
                        draw_screen(frame)
                        last_viewport, redraw = viewport, False
                    choice = read_live_menu_key(terminal.descriptor)
                    if choice is None or choice == "":
                        continue
                    # If the viewport changed since the draw, no hidden numeric or
                    # Enter shortcut should activate an action in a tiny window.
                    current = dashboard_viewport(terminal) or viewport
                    if (dashboard_too_small(actions, current) or dashboard_too_small(actions, last_viewport)) and choice not in {"q", "\x03"}:
                        continue
                    redraw = True
                else:
                    draw_screen(render_menu(actions, selected, status_cache.get()))
                    choice = read_menu_key()
                if choice in {"q", "\x03"}:
                    clean_exit = True
                    state["running"] = False
                elif choice in {"\x1b[a", "k", "w"}:
                    selected = (selected - 1) % (len(actions) + 1)
                elif choice in {"\x1b[b", "j", "s"}:
                    selected = (selected + 1) % (len(actions) + 1)
                elif choice in {"\r", "\n"}:
                    if selected == len(actions):
                        clean_exit = True
                        state["running"] = False
                    else:
                        run_selected_action(action_keys[selected])
                elif choice in actions:
                    selected = action_keys.index(choice)
                    run_selected_action(choice)
    except KeyboardInterrupt:
        clean_exit = True
        state["running"] = False
    finally:
        terminal.close(flush_input=True, suppress_errors=sys.exc_info()[0] is not None)
        if clean_exit:
            show_menu_exit()


def parse_args():
    parser = argparse.ArgumentParser(description="Manage a removable-drive Samba NAS")
    parser.add_argument("--version", action="version", version=f"Nasberry {APP_VERSION}")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("status", help="show NAS status")
    sub.add_parser("storage", help="show storage status")
    sub.add_parser("online", help="mount storage and start sharing")
    sub.add_parser("offline", help="stop sharing and safely unmount")
    sub.add_parser("mount", help="mount storage")
    sub.add_parser("unmount", help="safely unmount storage")
    sub.add_parser("lock", help="immediately stop sharing and unmount")
    sub.add_parser("doctor", help="run diagnostics")
    sub.add_parser("repair-samba", help="recreate and validate the configured Samba share")
    sub.add_parser("shares", help="manage Nasberry shared folders")
    setup_parser = sub.add_parser("setup", help="detect and configure a storage drive")
    setup_parser.add_argument("--non-interactive", action="store_true")
    setup_parser.add_argument("--skip-pin", action="store_true")
    setup_parser.add_argument("--share-user", help="Linux user allowed to access shares during non-interactive setup")
    safe = sub.add_parser("safe-mode", help="stop and disable configured Samba services")
    safe.add_argument("--yes", action="store_true", help="confirm this potentially disruptive action")
    return parser.parse_args()


def main():
    args = parse_args()
    def guarded(operation, action):
        return require_valid_config(operation) and action()
    commands = {
        "status": status,
        "storage": storage_info,
        "online": lambda: guarded("start sharing", lambda: protected(start_share)),
        "offline": lambda: protected(lambda: stop_share() and unmount_after_stop()),
        "mount": lambda: guarded("mount storage", mount_storage),
        "unmount": lambda: guarded("unmount storage", unmount_storage),
        "lock": panic_lock,
        "doctor": doctor,
        "repair-samba": lambda: guarded("repair Samba", repair_samba_share),
        "shares": lambda: guarded("manage shares", manage_shares),
    }
    if args.command == "setup":
        return setup(args.non_interactive, args.skip_pin, args.share_user)
    if args.command == "safe-mode":
        if not args.yes:
            log("Refusing to disable services without --yes")
            return False
        return guarded("safe mode", enforce_boot_safety)
    if args.command in commands:
        return commands[args.command]()
    if config_ready() and SAFE_MODE_ON_START and not enforce_boot_safety():
        return False
    menu()
    return True


if __name__ == "__main__":
    try:
        raise SystemExit(0 if main() else 1)
    except KeyboardInterrupt:
        log("Interrupted; operation stopped. Run 'nasberry status' to verify the current state before retrying.")
        raise SystemExit(130)
