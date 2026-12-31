#!/bin/bash
set -euo pipefail
umask 077
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

mkdir -p "$TMP/bin" "$TMP/opt/nasberry" "$TMP/usr/local/bin" "$TMP/usr/bin" "$TMP/etc/nasberry" "$TMP/etc/samba" "$TMP/mnt/nasberry"
TEST_FIXTURE_PYTHON="$(command -v python3)"
export TEST_FIXTURE_PYTHON
export TEST_FIXTURE_ROOT="$TMP"
export TEST_MOUNTINFO="$TMP/mountinfo"
printf '%s\n' '1 0 8:1 / / rw - ext4 /dev/fixture rw' > "$TEST_MOUNTINFO"
cat > "$TMP/bin/python3" <<'EOF'
#!/bin/sh
[ "$#" -eq 5 ] && [ "$1" = - ] || exit 99
for arg in "$2" "$3" "$4"; do
    case "$arg" in "$TEST_FIXTURE_ROOT"/*) ;; *) exit 99 ;; esac
done
[ "$NASBERRY_CONFIG_FILE" = "$TEST_FIXTURE_ROOT/etc/nasberry/config.ini" ] || exit 99
shift
exec "$TEST_FIXTURE_PYTHON" -IB -c '
import os, sys
from pathlib import Path
original = Path.read_text
def fixture_read_text(path, *args, **kwargs):
    if str(path) == "/proc/self/mountinfo":
        path = Path(os.environ["TEST_MOUNTINFO"])
    return original(path, *args, **kwargs)
Path.read_text = fixture_read_text
exec(compile(sys.stdin.read(), "embedded purge", "exec"), {"__name__": "__main__"})
' "$@"
EOF
cat > "$TMP/bin/testparm" <<'EOF'
#!/bin/sh
[ "$#" -eq 2 ] && [ "$1" = -s ] || exit 99
case "$2" in "$TEST_FIXTURE_ROOT"/etc/samba/.smb.conf.nasberry.*) ;; *) exit 99 ;; esac
[ -f "$2" ] || exit 99
[ "${TESTPARM_FAIL:-0}" != 1 ]
EOF
cat > "$TMP/bin/mountpoint" <<'EOF'
#!/bin/sh
[ "$#" -eq 2 ] && [ "$1" = -q ] && [ "$2" = "$TEST_FIXTURE_ROOT/mnt/nasberry" ] || exit 99
exit 1
EOF
cat > "$TMP/bin/mount" <<'EOF'
#!/bin/sh
printf '%s\n' 'Unexpected mount or unmount' >&2
exit 99
EOF
cp "$TMP/bin/mount" "$TMP/bin/umount"
cat > "$TMP/bin/systemctl" <<'EOF'
#!/bin/sh
printf '%s\n' "$*" >> "$TEST_SYSTEMCTL_LOG" || exit 99
if [ "$#" -eq 3 ] && [ "$1" = is-active ] && [ "$2" = --quiet ] && [ "$3" = smbd ]; then
    [ "$TEST_SYSTEMCTL_ACTIVE" = 1 ]
elif [ "$#" -eq 2 ] && [ "$1" = reload ] && [ "$2" = smbd ]; then
    [ "$TEST_SYSTEMCTL_ACTIVE" = 1 ]
else
    printf '%s\n' "Unexpected systemctl invocation: $*" >&2
    exit 99
fi
EOF
chmod +x "$TMP/bin/"*
export PATH="$TMP/bin:$PATH"
for tool in python3 testparm systemctl mountpoint mount umount; do
    [ "$(command -v "$tool")" = "$TMP/bin/$tool" ]
done
: > "$TMP/systemctl.log"

assert_systemctl_calls() {
    local expected="$1"
    local actual
    actual="$(cat "$TMP/systemctl.log")" || return 1
    if [ "$actual" != "$expected" ]; then
        printf '%s\n' "Unexpected systemctl trace:" >&2
        cat "$TMP/systemctl.log" >&2
        exit 1
    fi
    : > "$TMP/systemctl.log"
}

assert_no_match() {
    local status
    if grep -F -- "$1" "$2" >/dev/null; then
        printf '%s\n' "Forbidden text '$1' found in $2" >&2
        return 1
    else
        status=$?
        if [ "$status" -ne 1 ]; then
            printf '%s\n' "Could not check $2 for forbidden text '$1'" >&2
            return "$status"
        fi
    fi
}

# Qualify the assertion itself for an actual match and for a read error.
printf '%s\n' 'forbidden' > "$TMP/assertion-fixture"
assert_no_match absent "$TMP/assertion-fixture"
if assert_no_match forbidden "$TMP/assertion-fixture" 2>/dev/null; then
    echo 'forbidden text was accepted' >&2
    exit 1
fi
if assert_no_match forbidden "$TMP/nonexistent" 2>/dev/null; then
    echo 'grep read failure was accepted' >&2
    exit 1
fi
write_fixture_config() {
    printf '[nasberry]\nmount_point = %s\n' "${1:-$TMP/mnt/nasberry}" > "$TMP/etc/nasberry/config.ini"
}

printf 'app\n' > "$TMP/opt/nasberry/nasberrypi.py"
printf 'uninstaller\n' > "$TMP/opt/nasberry/uninstall.sh"
ln -s "$TMP/opt/nasberry/nasberrypi.py" "$TMP/usr/local/bin/nasberry"
ln -s "$TMP/opt/nasberry/nasberrypi.py" "$TMP/usr/bin/nasberry"
write_fixture_config
cat > "$TMP/etc/samba/smb.conf" <<'EOF'
[global]
   workgroup = WORKGROUP

# BEGIN Managed by Nasberry appliance mode
[homes]
   # Nasberry appliance mode: disable share
   available = no
[Public]
   path = /mnt/nasberry/Public
# END Managed by Nasberry appliance mode

[OtherShare]
   path = /srv/other
EOF

run_uninstall() {
    env \
        PATH="$PATH" \
        TEST_SYSTEMCTL_LOG="$TMP/systemctl.log" \
        TEST_SYSTEMCTL_ACTIVE="${TEST_SYSTEMCTL_ACTIVE:-0}" \
        NASBERRY_INSTALL_DIR="$TMP/opt/nasberry" \
        NASBERRY_BIN_PATH="$TMP/usr/local/bin/nasberry" \
        NASBERRY_SYSTEM_BIN_PATH="$TMP/usr/bin/nasberry" \
        NASBERRY_CONFIG_DIR="$TMP/etc/nasberry" \
        NASBERRY_CONFIG_FILE="$TMP/etc/nasberry/config.ini" \
        NASBERRY_SMB_CONF="$TMP/etc/samba/smb.conf" \
        NASBERRY_MOUNT_POINT="$TMP/mnt/nasberry" \
        bash "$ROOT_DIR/uninstall.sh" "$@"
}

reset_installed_app() {
    rm -rf "$TMP/opt/nasberry" "$TMP/etc/nasberry"
    rm -rf "$TMP/usr/local/bin/nasberry" "$TMP/usr/bin/nasberry"
    mkdir -p "$TMP/opt/nasberry" "$TMP/usr/local/bin" "$TMP/usr/bin" "$TMP/etc/nasberry" "$TMP/mnt/nasberry"
    printf 'app\n' > "$TMP/opt/nasberry/nasberrypi.py"
    printf 'uninstaller\n' > "$TMP/opt/nasberry/uninstall.sh"
    write_fixture_config
    ln -s "$TMP/opt/nasberry/nasberrypi.py" "$TMP/usr/local/bin/nasberry"
}

assert_purge_refuses_smb_cleanup() {
    local name="$1"
    cat > "$TMP/etc/samba/smb.conf"
    cp "$TMP/etc/samba/smb.conf" "$TMP/etc/samba/smb.conf.before-$name"
    if run_uninstall --yes --purge >"$TMP/$name.out" 2>&1; then
        echo "unsafe Samba cleanup was accepted: $name" >&2
        exit 1
    fi
    cmp -s "$TMP/etc/samba/smb.conf.before-$name" "$TMP/etc/samba/smb.conf"
    grep -Fq "Samba cleanup could not be performed safely" "$TMP/$name.out"
    assert_systemctl_calls ""
}

run_uninstall --yes
[ ! -e "$TMP/opt/nasberry" ]
[ ! -e "$TMP/usr/local/bin/nasberry" ]
[ ! -e "$TMP/usr/bin/nasberry" ]
[ -f "$TMP/etc/nasberry/config.ini" ]
grep -Fq '[Public]' "$TMP/etc/samba/smb.conf"

mkdir -p "$TMP/opt/nasberry" "$TMP/usr/local/bin" "$TMP/usr/bin"
printf 'app\n' > "$TMP/opt/nasberry/nasberrypi.py"
printf 'uninstaller\n' > "$TMP/opt/nasberry/uninstall.sh"
printf 'do not remove\n' > "$TMP/usr/local/bin/nasberry"
ln -s "$TMP/elsewhere/nasberry" "$TMP/usr/bin/nasberry"
run_uninstall --yes >/dev/null
grep -Fq 'do not remove' "$TMP/usr/local/bin/nasberry"
[ -L "$TMP/usr/bin/nasberry" ]
[ "$(readlink "$TMP/usr/bin/nasberry")" = "$TMP/elsewhere/nasberry" ]
[ ! -e "$TMP/opt/nasberry" ]
rm -f "$TMP/usr/local/bin/nasberry" "$TMP/usr/bin/nasberry"

mkdir -p "$TMP/opt/nasberry" "$TMP/usr/local/bin" "$TMP/usr/bin"
printf 'app\n' > "$TMP/opt/nasberry/nasberrypi.py"
printf 'uninstaller\n' > "$TMP/opt/nasberry/uninstall.sh"
ln -s "$TMP/other-target" "$TMP/usr/local/bin/nasberry"
ln -s "$TMP/opt/nasberry/nasberrypi.py" "$TMP/usr/bin/nasberry"
run_uninstall --yes >/dev/null
[ -L "$TMP/usr/local/bin/nasberry" ]
[ "$(readlink "$TMP/usr/local/bin/nasberry")" = "$TMP/other-target" ]
[ ! -e "$TMP/usr/bin/nasberry" ]
[ ! -e "$TMP/opt/nasberry" ]
rm -f "$TMP/usr/local/bin/nasberry"

mkdir -p "$TMP/opt/nasberry/unexpected-dir" "$TMP/usr/local/bin"
printf 'app\n' > "$TMP/opt/nasberry/nasberrypi.py"
printf 'uninstaller\n' > "$TMP/opt/nasberry/uninstall.sh"
printf 'keep me\n' > "$TMP/opt/nasberry/my-notes.txt"
printf 'nested\n' > "$TMP/opt/nasberry/unexpected-dir/sentinel.txt"
ln -s "$TMP/opt/nasberry/nasberrypi.py" "$TMP/usr/local/bin/nasberry"
run_uninstall --yes >/dev/null
[ -d "$TMP/opt/nasberry" ]
[ -f "$TMP/opt/nasberry/my-notes.txt" ]
[ -f "$TMP/opt/nasberry/unexpected-dir/sentinel.txt" ]
[ ! -e "$TMP/opt/nasberry/nasberrypi.py" ]
[ ! -e "$TMP/opt/nasberry/uninstall.sh" ]
[ ! -e "$TMP/usr/local/bin/nasberry" ]
rm -rf "$TMP/opt/nasberry" "$TMP/usr/local/bin/nasberry"
mkdir -p "$TMP/opt/nasberry"

rm -rf "$TMP/opt/nasberry"
mkdir -p "$TMP/real-install-target" "$TMP/usr/local/bin"
printf 'outside app\n' > "$TMP/real-install-target/nasberrypi.py"
printf 'outside uninstall\n' > "$TMP/real-install-target/uninstall.sh"
ln -s "$TMP/real-install-target" "$TMP/opt/nasberry"
run_uninstall --yes >/dev/null
[ -L "$TMP/opt/nasberry" ]
grep -Fq 'outside app' "$TMP/real-install-target/nasberrypi.py"
grep -Fq 'outside uninstall' "$TMP/real-install-target/uninstall.sh"
rm "$TMP/opt/nasberry"
mkdir -p "$TMP/opt/nasberry"

rm -rf "$TMP/opt/nasberry"
printf 'not a directory\n' > "$TMP/opt/nasberry"
run_uninstall --yes >/dev/null
grep -Fq 'not a directory' "$TMP/opt/nasberry"
rm -f "$TMP/opt/nasberry"
mkdir -p "$TMP/opt/nasberry"

mkdir -p "$TMP/opt/nasberry" "$TMP/usr/local/bin" "$TMP/etc/nasberry"
printf 'app\n' > "$TMP/opt/nasberry/nasberrypi.py"
printf 'uninstaller\n' > "$TMP/opt/nasberry/uninstall.sh"
ln -s "$TMP/opt/nasberry/nasberrypi.py" "$TMP/usr/local/bin/nasberry"
write_fixture_config
run_uninstall --yes --purge --remove-mount-point
assert_systemctl_calls "is-active --quiet smbd"
[ ! -e "$TMP/etc/nasberry" ]
[ ! -e "$TMP/mnt/nasberry" ]
assert_no_match '[Public]' "$TMP/etc/samba/smb.conf"
grep -Fq '[OtherShare]' "$TMP/etc/samba/smb.conf"
assert_no_match 'usershare max shares = 0' "$TMP/etc/samba/smb.conf"
assert_no_match 'Nasberry appliance mode: disable share' "$TMP/etc/samba/smb.conf"
assert_no_match 'available = no' "$TMP/etc/samba/smb.conf"

# Purge the exact Public-only appliance configuration generated by current Nasberry.
mkdir -p "$TMP/opt/nasberry" "$TMP/usr/local/bin" "$TMP/etc/nasberry" "$TMP/mnt/nasberry"
printf 'app\n' > "$TMP/opt/nasberry/nasberrypi.py"
printf 'uninstaller\n' > "$TMP/opt/nasberry/uninstall.sh"
write_fixture_config
cat > "$TMP/etc/samba/smb.conf" <<EOF
# Managed by Nasberry appliance mode. Previous config is saved before replacement.
[global]
   workgroup = WORKGROUP
   usershare max shares = 0

[Public]
   path = $TMP/mnt/nasberry/Public
EOF
cp "$TMP/etc/samba/smb.conf" "$TMP/etc/samba/smb.conf.before-failed-purge"
if TESTPARM_FAIL=1 run_uninstall --yes --purge >/dev/null 2>&1; then
    echo 'invalid Samba purge candidate was accepted' >&2
    exit 1
fi
cmp -s "$TMP/etc/samba/smb.conf.before-failed-purge" "$TMP/etc/samba/smb.conf"
assert_systemctl_calls ""
[ -e "$TMP/opt/nasberry/nasberrypi.py" ]
TEST_SYSTEMCTL_ACTIVE=1 run_uninstall --yes --purge
assert_systemctl_calls $'is-active --quiet smbd\nreload smbd'
assert_no_match '[Public]' "$TMP/etc/samba/smb.conf"
assert_no_match 'usershare max shares = 0' "$TMP/etc/samba/smb.conf"
grep -Fq '[global]' "$TMP/etc/samba/smb.conf"

mkdir -p "$TMP/opt/nasberry" "$TMP/usr/local/bin" "$TMP/etc/nasberry" "$TMP/mnt/nasberry"
printf 'app\n' > "$TMP/opt/nasberry/nasberrypi.py"
printf 'uninstaller\n' > "$TMP/opt/nasberry/uninstall.sh"
write_fixture_config
cat > "$TMP/etc/samba/smb.conf" <<'EOF'
[global]
   workgroup = WORKGROUP

[BeforeShare]
   path = /srv/before

# BEGIN NasberryPi managed shares
[Public]
   path = /mnt/nasberry/Public
[Media]
   path = /mnt/nasberry/Media
# END NasberryPi managed shares

[OtherShare]
   path = /srv/other
EOF
run_uninstall --yes --purge
assert_systemctl_calls "is-active --quiet smbd"
assert_no_match '[Media]' "$TMP/etc/samba/smb.conf"
assert_no_match 'BEGIN NasberryPi managed shares' "$TMP/etc/samba/smb.conf"
grep -Fq '[BeforeShare]' "$TMP/etc/samba/smb.conf"
grep -Fq '[OtherShare]' "$TMP/etc/samba/smb.conf"

reset_installed_app
assert_purge_refuses_smb_cleanup current-begin-without-end <<'EOF'
[global]
   workgroup = WORKGROUP

# BEGIN NasberryPi managed shares
[Public]
   path = /mnt/nasberry/Public

[UnrelatedShare]
   path = /srv/unrelated
EOF
grep -Fq '[UnrelatedShare]' "$TMP/etc/samba/smb.conf"

reset_installed_app
assert_purge_refuses_smb_cleanup current-end-without-begin <<'EOF'
[global]
   workgroup = WORKGROUP

# END NasberryPi managed shares

[UnrelatedShare]
   path = /srv/unrelated
EOF

reset_installed_app
assert_purge_refuses_smb_cleanup duplicate-current-begin <<'EOF'
[global]
   workgroup = WORKGROUP

# BEGIN NasberryPi managed shares
# BEGIN NasberryPi managed shares
[Public]
   path = /mnt/nasberry/Public
# END NasberryPi managed shares
EOF

reset_installed_app
assert_purge_refuses_smb_cleanup duplicate-current-end <<'EOF'
[global]
   workgroup = WORKGROUP

# BEGIN NasberryPi managed shares
[Public]
   path = /mnt/nasberry/Public
# END NasberryPi managed shares
# END NasberryPi managed shares
EOF

reset_installed_app
assert_purge_refuses_smb_cleanup current-markers-out-of-order <<'EOF'
[global]
   workgroup = WORKGROUP

# END NasberryPi managed shares
[Public]
   path = /mnt/nasberry/Public
# BEGIN NasberryPi managed shares
EOF

reset_installed_app
assert_purge_refuses_smb_cleanup legacy-begin-without-end <<'EOF'
[global]
   workgroup = WORKGROUP

# BEGIN Managed by Nasberry appliance mode
[Public]
   path = /mnt/nasberry/Public

[UnrelatedShare]
   path = /srv/unrelated
EOF

reset_installed_app
assert_purge_refuses_smb_cleanup legacy-end-without-begin <<'EOF'
[global]
   workgroup = WORKGROUP

# END Managed by Nasberry appliance mode

[UnrelatedShare]
   path = /srv/unrelated
EOF

reset_installed_app
assert_purge_refuses_smb_cleanup duplicate-legacy-begin <<'EOF'
[global]
   workgroup = WORKGROUP

# BEGIN Managed by Nasberry appliance mode
# BEGIN Managed by Nasberry appliance mode
[Public]
   path = /mnt/nasberry/Public
# END Managed by Nasberry appliance mode
EOF

reset_installed_app
assert_purge_refuses_smb_cleanup duplicate-legacy-end <<'EOF'
[global]
   workgroup = WORKGROUP

# BEGIN Managed by Nasberry appliance mode
[Public]
   path = /mnt/nasberry/Public
# END Managed by Nasberry appliance mode
# END Managed by Nasberry appliance mode
EOF

reset_installed_app
assert_purge_refuses_smb_cleanup legacy-markers-out-of-order <<'EOF'
[global]
   workgroup = WORKGROUP

# END Managed by Nasberry appliance mode
[Public]
   path = /mnt/nasberry/Public
# BEGIN Managed by Nasberry appliance mode
EOF

reset_installed_app
cat > "$TMP/etc/samba/smb.conf" <<'EOF'
[global]
   workgroup = WORKGROUP
   usershare max shares = 0

# BEGIN NasberryPi managed shares
[Public]
   path = /mnt/nasberry/Public
# END NasberryPi managed shares

[OtherShare]
   path = /srv/other
EOF
run_uninstall --yes --purge
assert_systemctl_calls "is-active --quiet smbd"
grep -Fq 'usershare max shares = 0' "$TMP/etc/samba/smb.conf"
grep -Fq '[OtherShare]' "$TMP/etc/samba/smb.conf"
assert_no_match 'BEGIN NasberryPi managed shares' "$TMP/etc/samba/smb.conf"

reset_installed_app
assert_purge_refuses_smb_cleanup ambiguous-legacy-public <<'EOF'
# Managed by Nasberry appliance mode. Previous config is saved before replacement.
[global]
   workgroup = WORKGROUP
   usershare max shares = 0

[Public]
   path = /mnt/nasberry/Public

[Public]
   path = /srv/unrelated-public
EOF

reset_installed_app
assert_purge_refuses_smb_cleanup appliance-public-wrong-path <<'EOF'
# Managed by Nasberry appliance mode. Previous config is saved before replacement.
[global]
   workgroup = WORKGROUP
   usershare max shares = 0

[Public]
   path = /srv/unrelated-public

[OtherShare]
   path = /srv/other
EOF

reset_installed_app
assert_purge_refuses_smb_cleanup appliance-public-read-only <<EOF
# Managed by Nasberry appliance mode. Previous config is saved before replacement.
[global]
   workgroup = WORKGROUP
   usershare max shares = 0

[Public]
   path = $TMP/mnt/nasberry/Public
   read only = yes

[OtherShare]
   path = /srv/other
EOF

reset_installed_app
assert_purge_refuses_smb_cleanup malformed-disable-comment <<'EOF'
[global]
   workgroup = WORKGROUP

# Nasberry appliance mode: disable share
   some unrelated setting = value

[OtherShare]
   path = /srv/other
EOF

write_current_samba_fixture() {
    cat > "$TMP/etc/samba/smb.conf" <<'EOF'
[global]
    usershare max shares = 0
# BEGIN NasberryPi managed shares
[Public]
    path = /mnt/nasberry/Public
# END NasberryPi managed shares
[Other]
    path = /srv/other
EOF
}

assert_unsafe_purge_unchanged() {
    cp "$TMP/etc/samba/smb.conf" "$TMP/purge-live.before"
    cp "$TMP/etc/nasberry/config.ini" "$TMP/purge-config.before"
    if run_uninstall --yes --purge >"$TMP/unsafe-purge.out" 2>&1; then
        echo 'unsafe purge was accepted' >&2
        exit 1
    fi
    grep -Fq 'purge refused' "$TMP/unsafe-purge.out"
    cmp "$TMP/purge-live.before" "$TMP/etc/samba/smb.conf"
    cmp "$TMP/purge-config.before" "$TMP/etc/nasberry/config.ini"
    [ -f "$TMP/opt/nasberry/nasberrypi.py" ]
    assert_systemctl_calls ""
}

reset_installed_app
write_current_samba_fixture
for unsafe_root in "$TMP/etc" "$TMP/etc/nasberry" "$TMP/etc/nasberry/nested"; do
    write_fixture_config "$unsafe_root"
    assert_unsafe_purge_unchanged
done
write_fixture_config
mkdir "$TMP/etc/nasberry/nested"
printf 'foreign data\n' > "$TMP/etc/nasberry/nested/keep"
printf '2 1 8:1 /foreign %s rw - ext4 /dev/fixture rw\n' "$TMP/etc/nasberry/nested" >> "$TEST_MOUNTINFO"
assert_unsafe_purge_unchanged
printf '%s\n' 'ambiguous mount evidence' > "$TEST_MOUNTINFO"
assert_unsafe_purge_unchanged
printf '%s\n' '1 0 8:1 / / rw - ext4 /dev/fixture rw' > "$TEST_MOUNTINFO"

printf 'unknown\n' > "$TMP/etc/nasberry/backup"
ln -s "$TMP/etc/nasberry/nested/keep" "$TMP/etc/nasberry/shares.json"
run_uninstall --yes --purge
[ ! -e "$TMP/etc/nasberry/config.ini" ]
[ -L "$TMP/etc/nasberry/shares.json" ]
grep -Fxq 'foreign data' "$TMP/etc/nasberry/nested/keep"
grep -Fxq 'unknown' "$TMP/etc/nasberry/backup"
grep -Fq '[Other]' "$TMP/etc/samba/smb.conf"
assert_no_match '[Public]' "$TMP/etc/samba/smb.conf"
assert_systemctl_calls "is-active --quiet smbd"

reset_installed_app
write_current_samba_fixture
cp "$TMP/etc/samba/smb.conf" "$TMP/dry-run.before"
printf 'keep me\n' > "$TMP/mnt/nasberry/user-file.txt"
run_uninstall --dry-run --purge --remove-mount-point --yes >/dev/null
cmp "$TMP/dry-run.before" "$TMP/etc/samba/smb.conf"
[ -e "$TMP/opt/nasberry/nasberrypi.py" ]
[ -e "$TMP/opt/nasberry/uninstall.sh" ]
[ -L "$TMP/usr/local/bin/nasberry" ]
[ -e "$TMP/etc/nasberry" ]
run_uninstall --yes --remove-mount-point >/dev/null
[ -e "$TMP/mnt/nasberry/user-file.txt" ]

if env PATH="$TMP/bin:$PATH" NASBERRY_INSTALL_DIR=/ NASBERRY_BIN_PATH="$TMP/usr/local/bin/nasberry" NASBERRY_CONFIG_DIR="$TMP/etc/nasberry" NASBERRY_MOUNT_POINT="$TMP/mnt/nasberry" bash "$ROOT_DIR/uninstall.sh" --yes >/dev/null 2>&1; then
    echo 'unsafe removal path was not rejected' >&2
    exit 1
fi

assert_systemctl_calls ""
echo 'uninstall integration tests passed'
