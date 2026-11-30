# PlexMon

A single-page web dashboard for a Plex server on Rocky Linux 9.

- **System:** CPU (total plus per core, load, temperature), memory and swap, and GPU load. For Intel Quick Sync it shows the video engine; for NVIDIA it shows NVENC/NVDEC and VRAM; AMD is also supported. CPU, memory and GPU have 5‑minute sparklines.
- **Drives:** every disk in the system shows up automatically, keyed by model and serial number, so `/dev/sdX` renames don't cause false alarms. Each drive shows:
  - Total, used and free space across its mounted filesystems
  - SMART: overall pass/fail, temperature, power‑on time, reallocated/pending/uncorrectable sectors, and NVMe wear/spare
  - A health status (Healthy / Warning / Critical) with the reasons listed
- **New drives** are added automatically and marked **NEW** for 24 h.
- **Missing drives:** a drive that was seen before but isn't present now gets a red banner and a striped, pulsing card showing how long it has been gone, its serial and the path it was last seen at. It stays there until it comes back or you click **Forget drive**.
- **Pools:** mergerfs, NFS and CIFS mounts, ZFS pools and mdadm arrays show usage and health. A degraded array or a pool that isn't ONLINE is flagged.
- **Sleeping drives are never spun up** to read SMART data (`smartctl -n standby`). They show *zZ sleeping* with their last reading.
- **RAM drives:** `tmpfs`/`ramfs` mounts (such as a Plex transcode folder) and mounted `/dev/ramN` disks appear as **RAM** cards with usage. System tmpfs mounts like `/run` and `/dev/shm` are skipped. RAM drives aren't counted in the raw capacity or used/free totals.
- The layout is compact enough to fit a 1920×1080 screen. Press ▾ on a card, or **Details** for all cards, to see model, power-on time, sector counts and mounts. Add `?details=1` to the URL to open with everything expanded. Drives use 4 columns; `?cols=5` (or any number) changes that.
- You can rename drives, for example "Movies A".

It uses only the Python 3 standard library, so there is no pip and no database. State is kept in `/var/lib/plexmon/state.json`.

## Install

Copy this folder to the Plex server and run the installer:

```bash
scp -r plexmon user@plex-server:~
ssh user@plex-server
cd ~/plexmon && chmod +x install.sh && sudo ./install.sh
```

Then open `http://<server-ip>:8787/`.

The installer does the following:
- Installs `python3`, `smartmontools` and `pciutils`. If an Intel GPU is present, it also tries to install `igt-gpu-tools` from EPEL.
- Copies the app to `/opt/plexmon` and the config to `/etc/plexmon/config.json`.
- Enables the `plexmon` systemd service.
- Opens the port in firewalld.

NVIDIA GPUs appear automatically if the NVIDIA driver (`nvidia-smi`) is installed.

## Configure

Edit `/etc/plexmon/config.json`, then run `sudo systemctl restart plexmon`.

| Key | Default | Meaning |
|---|---|---|
| `port` / `bind` | `8787` / `0.0.0.0` | Where the web page listens |
| `username` / `password` | empty | Set both to require HTTP basic auth |
| `smart_interval` | `300` | Seconds between SMART reads per drive |
| `smart_wake_standby` | `false` | `true` lets SMART reads wake sleeping disks |
| `usage_warn_pct` / `usage_crit_pct` | `85` / `95` | Fullness thresholds |
| `hdd_temp_warn` / `hdd_temp_crit` | `45` / `55` | °C for spinning disks |
| `ssd_temp_warn` / `ssd_temp_crit` | `60` / `70` | °C for SATA SSD and NVMe |
| `new_drive_hours` | `24` | How long the NEW badge shows |
| `exclude_devices` | loop, zram… | Glob patterns of devices to ignore |
| `plex_service` | `plexmediaserver` | systemd unit shown in the header (`""` hides it) |
| `ram_drives` | `true` | Show tmpfs/ramfs and `/dev/ramN` RAM drives |
| `ram_exclude_mounts` | `/dev*`, `/run*`, `/sys*`, `/proc*` | tmpfs mount patterns to leave out |

## Health rules

- **Critical:** drive missing, SMART FAILED, a failing attribute, pending or uncorrectable sectors, an NVMe critical warning, spare capacity exhausted, temperature at or above the crit threshold, or usage at or above the crit threshold.
- **Warning:** reallocated sectors, CRC or media errors that *increased* since PlexMon first saw the drive (old historical counts don't trigger a warning), endurance at 90% or more, errors in the self-test log, temperature at or above the warn threshold, or usage at or above the warn threshold.

## Useful commands

```bash
journalctl -u plexmon -f          # logs (new/missing drives are logged too)
sudo systemctl restart plexmon
curl -s localhost:8787/api/status  # raw JSON, handy for scripts
```

To preview the page with fake data on any machine, run `python3 plexmon.py --demo --port 8787`.

## Notes

- The dashboard has no login by default. Keep it on your LAN or set a username and password.
- Some cheap USB enclosures don't pass SMART data through. PlexMon retries with `-d sat` and otherwise shows "SMART unavailable".
- A drive with no serial number or WWN falls back to its `/dev/disk/by-id` name.
