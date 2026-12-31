<!-- ========================================================= -->

<!--                        HERO IMAGE                         -->

<!-- ========================================================= -->

<img width="2172" height="724" alt="NasberryMainBnr" src="https://github.com/user-attachments/assets/9ebb7744-27e8-44f8-897c-b48323f7be36" />

# nasberrypi

Simple Raspberry Pi NAS management system with guided storage setup, Samba sharing, safe-mode controls, and one-command network storage deployment.

Turn a Raspberry Pi and a USB storage device into a personal network-attached storage server with guided setup, simplified administration, and built-in recovery tools.

---

# FEATURES

### Storage Management

* Guided storage setup wizard
* Automatic drive detection
* Mount and unmount controls
* NAS-mode and external mount awareness
* Storage validation and storage-only status reporting
* Safe storage handling and recovery

### Network Sharing

* Samba-based network file sharing
* Automatic multiple shared-folder configuration
* Cross-platform device compatibility
* Share status monitoring
* Share user management

### Safety & Recovery

* Panic Lock emergency shutdown
* Safe Mode protection
* Service validation checks
* Samba repair utilities
* Startup service management

### Administration

* Interactive terminal dashboard
* Storage and share status reporting
* Configuration management
* Mount point visibility
* Share user visibility

---

# NASBERRY STATES

| State      | Purpose                                          |
| ---------- | ------------------------------------------------ |
| Offline    | Storage safely unmounted and sharing offline     |
| Mounted    | Storage mounted in NAS mode or mounted elsewhere |
| Shared     | Storage mounted in NAS mode and sharing online    |
| Safe Mode  | Sharing services disabled until manually started |
| Panic Lock | Emergency shutdown of active shares              |

Each state is designed to provide visibility into the current status of your NAS while keeping storage management simple and predictable.

Eject checks the containing drive as well as the selected volume. If another partition or holder is active,
or physical eject is unverified, leave the drive connected. Nasberry does not unmount sibling partitions or
disable swap. Keep the drive connected if Samba is active or its shutdown cannot be verified.

In the state file, `MOUNTED` describes the selected volume, `EJECT_STATE` describes physical drive evidence,
and `SHARED` describes Samba daemon activity. `DISCONNECT_STATE` combines both checks. Only `clear` means
the volume was unmounted, the drive had no observed activity, and Samba was confirmed inactive or absent.
`blocked` means activity was observed and `unknown` means clearance could not be verified.
Recheck before disconnecting if anything changes.

---

# SCREENSHOTS

## Main Dashboard

```bash
sudo nasberry
```

<p align="center">
<img width="766" height="487" alt="NasberryPi v0.4.1 Main Dashboard" src="screenshots/NasberryPi-MainMenu.png" />
</p>

---

## Nasberry Setup

Configure storage devices, mount points, and NAS settings.

```bash
sudo nasberry setup
```

<p align="center">
<img width="818" height="632" alt="NasberrySetup" src="https://github.com/user-attachments/assets/fcd64ed3-f7d4-4220-8e53-fa0e27dbfa92" />
</p>

---

## Nasberry Diagnostics

Run a complete health check of storage, Samba, permissions, configuration, and system requirements.

```bash
sudo nasberry doctor
```

<p align="center">
<img width="694" height="810" alt="NasberryPi v0.4.1 Diagnostics (storage unmounted)" src="screenshots/NasberryPi-Diagnostics.png" />
</p>

---

## Active File Sharing

Network share running and accessible from other devices.

<p align="center">
<img width="900" height="972" alt="NasberryWorking" src="https://github.com/user-attachments/assets/09a76b4c-4807-45dc-814d-bbba1bac449c" />
</p>

---

## Emergency lock

Immediately stop sharing services and secure storage access.

<p align="center">
<img width="801" height="214" alt="NasberryEmergencyLock" src="https://github.com/user-attachments/assets/658e812e-0bc9-4776-a9c4-abdb8b0ee41a" />
</p>

---

# INSTALLATION

```bash
git clone https://github.com/WastelandSYS/nasberrypi.git
cd nasberrypi
chmod +x install.sh uninstall.sh
sudo ./install.sh
```

Launch with:

```bash
sudo nasberry
```

Nasberry currently supports Debian-family systems that provide `apt-get`, including Raspberry Pi OS, Debian, Ubuntu, and Kali Linux.

---

# UPGRADE

Update the repository, reinstall the application files, repair or migrate Nasberry-owned Samba state, then run diagnostics:

```bash
cd nasberrypi
git pull
sudo ./install.sh
sudo nasberry repair-samba
sudo nasberry doctor
```

Rerunning `install.sh` replaces Nasberry application files and keeps valid command links. It checks for launcher and application-path conflicts before installing dependencies and leaves existing mount-point permissions unchanged. It preserves `/etc/nasberry/config.ini`, preserves `/etc/nasberry/shares.json`, does not delete storage data, and does not replace your entire Samba configuration.

`sudo nasberry repair-samba` updates or migrates recognized Nasberry-owned Samba settings through Nasberry's backup-safe, candidate-validated writer. If `/etc/nasberry/shares.json` is genuinely missing, repair can reconstruct it only when historical Nasberry evidence proves the old installation used the default `Public` share layout. Ambiguous or custom legacy share state is refused instead of guessed; restore `/etc/nasberry/shares.json` from backup or run `sudo nasberry setup`.

---

# UNINSTALLATION

```bash
cd nasberrypi
sudo ./uninstall.sh
```

The normal uninstaller removes Nasberry application files and Nasberry-owned command links. It preserves `/etc/nasberry`, Samba configuration, storage data, installed packages, and your cloned repository folder. It does not stop Samba or unmount storage automatically.

Preview an uninstall without changing the system:

```bash
sudo ./uninstall.sh --dry-run
```

Use `--purge` to remove recognized Nasberry Samba settings and eligible `config.ini`, `shares.json` and `applied-shares.json` files from `/etc/nasberry`. Purge preserves unknown files, links, subdirectories, and backups. It removes the configuration directory only when empty and refuses when it cannot verify that the configuration and storage paths are separate and the configuration tree is unmounted. It validates a Samba candidate before replacing the live file and preserves unrelated Samba configuration. Storage data is never deleted.

Use `--remove-mount-point` to remove the mount-point directory only when it is unmounted and empty. Run `sudo ./uninstall.sh --help` for all options.

---

# QUICK START

### 1. Connect Storage

Attach a USB SSD, HDD, or flash drive to your Raspberry Pi.

### 2. Launch NasberryPi

```bash
sudo nasberry
```

### 3. Run Storage Setup

Use the setup wizard to configure your storage device and mount point.

Setup excludes drives backing system volumes. Unattended Setup requires one verified eligible
drive and will refuse to move an external mount. Interactive Setup shows the selected drive,
its UUID, mount locations and NAS target before asking for consent.

### 4. Configure Share Access

Create or configure your Samba share user.

### 5. Start File Sharing

Enable network sharing through the dashboard.

If storage status is **unknown**, Nasberry has not verified the configured drive or its mounts. Retry `sudo nasberry status` or `sudo nasberry doctor` and leave the drive connected until disconnection is verified. In the state file, `MOUNT_STATE=unknown`, `MOUNTED=unknown`, and `SHARED=unknown` represent missing evidence and cannot establish safe removal or active sharing.

### 6. Connect From Another Device

Nasberry displays connection hints for each enabled share and local IPv4 address, including whether each share is read-only or read-write. These addresses do not verify client connectivity or login.

Windows:

```text
\\hostname\Public
```

macOS/Linux:

```text
smb://hostname/Public
```

`Public` remains the default shared folder. Add more managed shares with:

```bash
sudo nasberry shares
```

Changes in Manage Shares are saved as desired settings. Choose **Apply Samba configuration** to validate the policy and restart Samba. Quitting or a failed Apply can leave previous access in effect, including after disabling, removing, or making a share read-only. All shares may be disabled. Once the empty policy is verified and applied, Nasberry reports no managed shares enabled. Use `sudo nasberry shares` to enable or create one.

Nasberry keeps private activation evidence in `applied-shares.json` beside `shares.json`. Status and connection hints distinguish verified applied settings from pending or unverified settings and show the Samba daemon separately. An already-running daemon alone does not establish that it loaded the saved policy. After upgrading from an installation without evidence, use Apply or `sudo nasberry repair-samba`. Verified activation does not measure client connectivity or authentication.

Disabled share folders are left untouched. Managed share paths must use real directories on the
selected NAS filesystem. Share aliases, nested mounts, overlapping shares with conflicting read/write
settings, and shares under the reserved `Private` and `Backups` directories are refused. Correct unsafe
entries in `/etc/nasberry/shares.json` before applying or retrying Setup. exFAT, FAT and NTFS use
mount-wide permissions and cannot provide the same per-folder Unix permissions as ext4.

Android:

Use an SMB-compatible file manager such as:

- CX File Explorer
- Solid Explorer
- X-plore File Manager

Server:

```text
hostname
```

Port:

```text
445
```

Sign in using your Nasberry username and password.

iPhone / iPad:

1. Open the Files app
2. Tap the menu button
3. Select **Connect to Server**
4. Enter:

```text
smb://hostname
```

5. Sign in using your Nasberry username and password.

---

# USAGE

Launch the dashboard:

```bash
sudo nasberry
```

Main management functions:

| Option           | Description                            |
| ---------------- | -------------------------------------- |
| Setup Storage    | Configure NAS storage device           |
| Mount Storage    | Mount configured storage in NAS mode   |
| Unmount Storage  | Safely unmount storage                 |
| Start Share      | Enable network file sharing            |
| Stop Share       | Disable network file sharing           |
| Manage Shares    | Add, remove, enable, disable, or toggle read-only shared folders |
| Repair Samba     | Repair Samba configuration             |
| Safe Mode CLI    | Explicitly disable sharing services    |
| Panic Lock       | Immediate shutdown of sharing services |
| Status Dashboard | View NAS health and status             |

Help menu:

```bash
nasberry -h
```

Storage-only status:

```bash
sudo nasberry storage
```

This reports the configured storage device, whether it is present, its filesystem, mount state, active mount point, configured Nasberry mount point, and disk space. Mount state is reported as **mounted in NAS mode**, **mounted elsewhere**, or **safely unmounted**.

If `nasberry mount` finds the configured drive mounted elsewhere, interactive use shows the current and configured Nasberry mount points and asks before moving the drive into NAS mode. Press Enter or answer `n` to leave the existing mount untouched.

Before a new NAS mount, Nasberry requires Samba to be confirmed stopped. If Samba was
running, use Start Sharing after the mount. Setup and Repair validate the generated
configuration before starting Samba. Nasberry uses Samba's effective settings to check
managed share access and refuses unmanaged name collisions or settings that prevent it
from verifying ownership. These checks cannot confirm client connectivity.

When `safe_mode_on_start=true`, automatic Safe Mode enforcement runs before entering the interactive dashboard with bare `sudo nasberry`. Explicit commands such as `status`, `doctor`, `online`, `setup`, `repair-samba`, and `shares` do not receive surprise startup Safe Mode enforcement. Use `sudo nasberry safe-mode --yes` to explicitly stop and disable configured sharing services once.

---

# COMPATIBILITY

Designed primarily for Linux systems.

Tested on:

* Raspberry Pi OS
* Kali Linux ARM
* Raspberry Pi 4B
* Raspberry Pi 5
* Raspberry Pi Zero 2w

Supported storage:

* USB SSD
* USB HDD
* USB Flash Drive

Supported clients:

* Windows
* Linux
* macOS
* Android
* iOS

Notes:

* Samba is installed automatically by the installer.
* ext4 is the recommended filesystem for Linux-based NAS deployments.
* Desktop environments may mount a configured drive outside the Nasberry mount point. Nasberry reports this as **mounted elsewhere** and asks before moving it into NAS mode.
* Setup creates a default `Public` share and stores managed shared folders in `/etc/nasberry/shares.json`.
* Nasberry manages only recognized Nasberry-owned Samba settings. Modern installations use a clearly marked NasberryPi section in `/etc/samba/smb.conf`; upgrade repair can migrate known legacy Nasberry formats while preserving unrelated Samba configuration.
* Network share discovery behavior may vary by operating system.

---

# RECOVERY

Nasberry saves a private backup before atomically installing a validated Samba candidate. Backups are named `smb.conf.nasberry.*.bak` for configuration updates and `smb.conf.nasberry-uninstall.*.bak` for purge, alongside `smb.conf`. Nasberry serializes its own writers and checks for outside edits before publishing or restoring. An external edit can still race the final check.

To inspect available backups:

```bash
sudo find /etc/samba -maxdepth 1 -type f -name 'smb.conf.nasberry*.bak'
```

A backup may predate unrelated Samba edits. Inspect and compare the files before deciding what to recover. For Nasberry's managed settings, prefer `sudo nasberry repair-samba`, which validates a staged candidate and preserves unrelated configuration. If an administrator needs to restore other settings manually, first reconcile newer edits, validate a candidate staged alongside `smb.conf`, and replace the live file atomically only after checking that it has not changed. Verify the result before restarting Samba.


Nasberry's system configuration is stored at `/etc/nasberry/config.ini`, and managed shared folders are stored at `/etc/nasberry/shares.json`. Run `sudo nasberry doctor` for diagnostics, `sudo nasberry shares` to manage folders, or `sudo nasberry repair-samba` to recreate and validate the managed Samba section.

Privileged commands should be run with `sudo` to operate on the system NAS configuration under `/etc/nasberry`. A non-root `nasberry` invocation uses the current user's `~/.config/nasberry/config.ini` and `~/.config/nasberry/shares.json`, so it may not show the root-managed system NAS state.

---

# SECURITY

The Nasberry PIN protects selected actions within Nasberry. It does not replace Linux account security, Samba passwords, SSH security, disk encryption, or physical security.

Nasberry performs privileged storage and Samba administration. Review release notes before upgrading, keep backups of important data, and test storage-related changes with a disposable drive first.

---

# WHY NASBERRYPI?

NasberryPi was built to simplify self-hosted network storage.

Instead of manually configuring Samba, mount points, permissions, and services, NasberryPi provides a guided interface that transforms a Raspberry Pi and a storage device into a reliable personal NAS in minutes.

The project focuses on:

* simple deployment
* safe storage handling
* reliable file sharing
* recovery and repair tools
* lightweight terminal administration

---

# LICENSE

NasberryPi is released under the GNU General Public License v3.0. See [`LICENSE`](LICENSE) for the full license text.

---

# AUTHOR

[WastelandSYS](https://github.com/WastelandSYS)
