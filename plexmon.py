#!/usr/bin/env python3
"""
PlexMon - single-pane-of-glass monitor for a Plex server.

Pure Python 3 standard library (works with the stock python3.9 on Rocky 9).
Data sources: /proc, /sys, lsblk, smartctl, and optionally nvidia-smi,
intel_gpu_top, zpool and /proc/mdstat.

Run:  sudo python3 plexmon.py            (root is needed for SMART data)
      python3 plexmon.py --demo          (fake data, runs anywhere)
"""
import argparse
import base64
import fnmatch
import glob
import json
import os
import random
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse

VERSION = "1.2.0"
HERE = os.path.dirname(os.path.abspath(__file__))

DEFAULTS = {
    "bind": "0.0.0.0",
    "port": 8787,
    "state_file": "/var/lib/plexmon/state.json",
    # Optional HTTP basic auth. Leave both empty to disable.
    "username": "",
    "password": "",
    "system_interval": 2,        # seconds between CPU/mem/GPU samples
    "drive_interval": 10,        # seconds between drive/usage scans
    "smart_interval": 300,       # seconds between SMART reads per drive
    "smart_wake_standby": False, # False = never spin up a sleeping disk for SMART
    "history_points": 150,       # sparkline length (150 x 2s = 5 min)
    "new_drive_hours": 24,       # how long a newly detected drive is badged NEW
    "usage_warn_pct": 85,
    "usage_crit_pct": 95,
    "hdd_temp_warn": 45,
    "hdd_temp_crit": 55,
    "ssd_temp_warn": 60,
    "ssd_temp_crit": 70,
    "exclude_devices": ["loop*", "ram*", "zram*", "nbd*", "sr*", "fd*"],
    "pool_fstypes": ["fuse.mergerfs", "mergerfs", "nfs", "nfs4", "cifs", "smb3",
                     "fuse.rclone", "fuse.sshfs", "fuse.unionfs"],
    "plex_service": "plexmediaserver",
    # RAM drives: tmpfs/ramfs mounts and mounted /dev/ramN block devices.
    "ram_drives": True,
    "ram_exclude_mounts": ["/dev", "/dev/*", "/run", "/run/*", "/sys", "/sys/*", "/proc", "/proc/*"],
}

CFG = dict(DEFAULTS)
LOCK = threading.Lock()


def log(*a):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, file=sys.stderr, flush=True)


def run(cmd, timeout=15):
    """Run a command, return (returncode, stdout). returncode None = not runnable."""
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           universal_newlines=True, timeout=timeout)
        return p.returncode, p.stdout
    except (OSError, subprocess.TimeoutExpired):
        return None, ""


def read(path, default=None):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default


def to_int(v, default=None):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


def to_float(v, default=None):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def to_bool(v):
    if isinstance(v, bool):
        return v
    return str(v).strip() in ("1", "true", "True")


# --------------------------------------------------------------------------
# Data sources (swapped out wholesale by --demo)
# --------------------------------------------------------------------------

class Source:
    """Everything that touches the real machine lives here."""

    def host_info(self):
        osname = "Linux"
        for line in (read("/etc/os-release", "") or "").splitlines():
            if line.startswith("PRETTY_NAME="):
                osname = line.split("=", 1)[1].strip('"')
        cpu_model = ""
        for line in (read("/proc/cpuinfo", "") or "").splitlines():
            if line.startswith("model name"):
                cpu_model = line.split(":", 1)[1].strip()
                break
        return {
            "hostname": socket.gethostname(),
            "os": osname,
            "kernel": os.uname().release,
            "cpu_model": cpu_model,
            "cores": os.cpu_count(),
        }

    def uptime(self):
        return to_float((read("/proc/uptime", "0") or "0").split()[0], 0)

    def loadavg(self):
        parts = (read("/proc/loadavg", "0 0 0") or "0 0 0").split()
        return [to_float(x, 0) for x in parts[:3]]

    def cpu_times(self):
        """{'cpu': (total, idle), 'cpu0': (...), ...}"""
        out = {}
        with open("/proc/stat") as f:
            for line in f:
                if not line.startswith("cpu"):
                    break
                parts = line.split()
                vals = [int(x) for x in parts[1:9]]  # guest time is already in user
                idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
                out[parts[0]] = (sum(vals), idle)
        return out

    def meminfo(self):
        m = {}
        for line in (read("/proc/meminfo", "") or "").splitlines():
            k, _, v = line.partition(":")
            m[k] = to_int(v.split()[0] if v.split() else 0, 0) * 1024
        return m

    def cpu_temp(self):
        best = None
        for hw in glob.glob("/sys/class/hwmon/hwmon*"):
            name = read(os.path.join(hw, "name"), "")
            if name not in ("coretemp", "k10temp", "zenpower", "cpu_thermal", "acpitz"):
                continue
            temps, preferred = [], None
            for inp in glob.glob(os.path.join(hw, "temp*_input")):
                t = to_int(read(inp), None)
                if t is None:
                    continue
                t = t / 1000.0
                temps.append(t)
                label = read(inp.replace("_input", "_label"), "") or ""
                if label.startswith(("Package", "Tctl", "Tdie")):
                    preferred = t
            val = preferred if preferred is not None else (max(temps) if temps else None)
            if val is not None and name != "acpitz":
                return round(val, 1)
            if val is not None:
                best = val
        return round(best, 1) if best is not None else None

    def plex_state(self):
        svc = CFG["plex_service"]
        if not svc:
            return None
        rc, out = run(["systemctl", "is-active", svc], timeout=5)
        if rc is None:
            return {"name": svc, "state": "unknown"}
        return {"name": svc, "state": out.strip() or "unknown"}

    def lsblk(self):
        cols = "NAME,KNAME,PATH,SIZE,TYPE,MODEL,SERIAL,WWN,VENDOR,TRAN,ROTA,RM,HOTPLUG,FSTYPE,LABEL"
        for mcol in ("MOUNTPOINTS", "MOUNTPOINT"):  # MOUNTPOINTS needs util-linux >= 2.37
            rc, out = run(["lsblk", "-J", "-b", "-o", cols + "," + mcol])
            if rc == 0 and out.strip():
                try:
                    return json.loads(out).get("blockdevices", [])
                except ValueError:
                    pass
        return []

    def by_id_links(self):
        """kname -> list of /dev/disk/by-id names (whole disks only)."""
        m = {}
        for link in glob.glob("/dev/disk/by-id/*"):
            base = os.path.basename(link)
            if "-part" in base:
                continue
            m.setdefault(os.path.basename(os.path.realpath(link)), []).append(base)
        return m

    def fs_usage(self, mount, timeout=3.0):
        """statvfs with a timeout so a dead network mount can't hang us."""
        res = {}

        def work():
            try:
                st = os.statvfs(mount)
                res["dev"] = os.stat(mount).st_dev
                res["total"] = st.f_blocks * st.f_frsize
                res["free"] = st.f_bavail * st.f_frsize
                res["used"] = (st.f_blocks - st.f_bfree) * st.f_frsize
            except OSError:
                pass

        t = threading.Thread(target=work, daemon=True)
        t.start()
        t.join(timeout)
        return res if "total" in res else None

    def mounts(self):
        out = []
        for line in (read("/proc/self/mounts", "") or "").splitlines():
            p = line.split()
            if len(p) >= 3:
                out.append((p[0], p[1].replace("\\040", " "), p[2]))
        return out

    def zpools(self):
        if not shutil.which("zpool"):
            return []
        rc, out = run(["zpool", "list", "-Hp", "-o", "name,size,alloc,free,health"])
        pools = []
        if rc == 0:
            for line in out.splitlines():
                p = line.split("\t")
                if len(p) >= 5:
                    pools.append({"name": p[0], "total": to_int(p[1], 0), "used": to_int(p[2], 0),
                                  "free": to_int(p[3], 0), "health": p[4]})
        return pools

    def mdstat(self):
        text = read("/proc/mdstat", "") or ""
        arrays, cur = [], None
        for line in text.splitlines():
            m = re.match(r"^(md\S+)\s*:\s*(\S+)\s+(\S+)?\s*(.*)$", line)
            if m:
                cur = {"name": m.group(1), "state": m.group(2), "level": m.group(3) or "",
                       "members": re.findall(r"(\w+)\[\d+\]", m.group(4)), "status": "", "action": ""}
                arrays.append(cur)
                continue
            if cur is None:
                continue
            s = re.search(r"\[([U_]+)\]", line)
            if s:
                cur["status"] = s.group(1)
            a = re.search(r"(recovery|resync|reshape|check)\s*=\s*([\d.]+%)", line)
            if a:
                cur["action"] = a.group(1) + " " + a.group(2)
        return arrays

    def smart(self, path):
        base = ["smartctl", "-j", "-a"]
        if not CFG["smart_wake_standby"]:
            base += ["-n", "standby"]
        rc, out = run(base + [path], timeout=60)
        if rc is None:
            return {"available": False, "error": "smartctl not installed or timed out"}
        j = self._json(out)
        if self._is_standby(j, out):
            return {"standby": True}
        if rc & 2 and not self._has_data(j):
            # Many USB enclosures need SAT pass-through spelled out.
            rc2, out2 = run(base + ["-d", "sat", path], timeout=60)
            j2 = self._json(out2)
            if self._is_standby(j2, out2):
                return {"standby": True}
            if rc2 is not None and self._has_data(j2):
                return parse_smart(j2, rc2)
            msgs = self._msgs(j)
            return {"available": False, "error": msgs[0] if msgs else "SMART not available"}
        return parse_smart(j, rc)

    @staticmethod
    def _json(out):
        try:
            return json.loads(out) if out.strip() else {}
        except ValueError:
            return {}

    @staticmethod
    def _msgs(j):
        return [m.get("string", "") for m in j.get("smartctl", {}).get("messages", [])]

    def _is_standby(self, j, raw):
        text = " ".join(self._msgs(j)) + " " + raw[:2000]
        return "STANDBY" in text or "SLEEP mode" in text

    @staticmethod
    def _has_data(j):
        return any(k in j for k in ("smart_status", "temperature", "ata_smart_attributes",
                                    "nvme_smart_health_information_log"))


def parse_smart(j, rc):
    s = {"available": True, "updated": time.time(), "exit_status": rc}
    s["passed"] = j.get("smart_status", {}).get("passed")
    s["temp"] = j.get("temperature", {}).get("current")
    s["power_on_hours"] = j.get("power_on_time", {}).get("hours")
    s["power_cycles"] = j.get("power_cycle_count")
    s["firmware"] = j.get("firmware_version")
    s["rpm"] = j.get("rotation_rate")
    s["model"] = j.get("model_name")
    attrs = {a.get("id"): a for a in j.get("ata_smart_attributes", {}).get("table", [])}

    def raw(i):
        a = attrs.get(i)
        return to_int(a.get("raw", {}).get("value")) if a else None

    s["reallocated"] = raw(5)
    s["reported_uncorrect"] = raw(187)
    s["pending"] = raw(197)
    s["offline_uncorrectable"] = raw(198)
    s["crc_errors"] = raw(199)
    if s["temp"] is None and 194 in attrs:
        s["temp"] = (raw(194) or 0) & 0xFF
    s["failing_now"] = [a.get("name") for a in attrs.values() if a.get("when_failed") == "now"]
    nv = j.get("nvme_smart_health_information_log")
    if nv:
        s["nvme"] = True
        s["percentage_used"] = nv.get("percentage_used")
        s["available_spare"] = nv.get("available_spare")
        s["spare_threshold"] = nv.get("available_spare_threshold")
        s["media_errors"] = nv.get("media_errors")
        s["critical_warning"] = nv.get("critical_warning")
        s["unsafe_shutdowns"] = nv.get("unsafe_shutdowns")
        if s["temp"] is None:
            s["temp"] = nv.get("temperature")
        if s["power_on_hours"] is None:
            s["power_on_hours"] = nv.get("power_on_hours")
    scsi_defects = j.get("scsi_grown_defect_list")
    if scsi_defects is not None and s["reallocated"] is None:
        s["reallocated"] = scsi_defects
    return s


# --------------------------------------------------------------------------
# GPU
# --------------------------------------------------------------------------

class GpuMonitor:
    def __init__(self, src):
        self.src = src
        self.nvidia = bool(shutil.which("nvidia-smi"))
        self.cards = []   # (vendor, card_dir, name)
        for card in sorted(glob.glob("/sys/class/drm/card[0-9]*")):
            if "-" in os.path.basename(card):
                continue  # connector entries like card0-HDMI-A-1
            vendor = read(os.path.join(card, "device", "vendor"), "")
            v = {"0x8086": "intel", "0x1002": "amd"}.get(vendor)
            if v:
                self.cards.append((v, card, self._pci_name(card, v)))
        self._igt = None
        if any(c[0] == "intel" for c in self.cards) and shutil.which("intel_gpu_top"):
            threading.Thread(target=self._igt_reader, daemon=True).start()

    @staticmethod
    def _pci_name(card, vendor):
        slot = os.path.basename(os.path.realpath(os.path.join(card, "device")))
        rc, out = run(["lspci", "-s", slot], timeout=5)
        if rc == 0 and ":" in out:
            name = out.split(":", 2)[-1].strip()
            name = re.sub(r"\s*\(rev \w+\)", "", name)
            return name
        return "Intel GPU" if vendor == "intel" else "AMD GPU"

    def _igt_reader(self):
        """Keep intel_gpu_top running and parse its JSON stream."""
        failures = 0
        while failures < 5:
            started = time.time()
            try:
                p = subprocess.Popen(["intel_gpu_top", "-J", "-s", "2000"], stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, universal_newlines=True)
                buf, depth = [], 0
                while True:
                    ch = p.stdout.read(1)
                    if not ch:
                        break
                    if ch == "{":
                        depth += 1
                    if depth > 0:
                        buf.append(ch)
                    if ch == "}":
                        depth -= 1
                        if depth == 0:
                            try:
                                self._igt = (time.time(), json.loads("".join(buf)))
                            except ValueError:
                                pass
                            buf = []
                p.wait()
            except OSError:
                return
            failures = failures + 1 if time.time() - started < 30 else 0
            time.sleep(15)

    def sample(self):
        gpus = []
        if self.nvidia:
            gpus += self._nvidia()
        for vendor, card, name in self.cards:
            if vendor == "amd":
                gpus.append(self._amd(card, name))
            elif vendor == "intel":
                gpus.append(self._intel(card, name))
        return gpus

    def _nvidia(self):
        q = "name,utilization.gpu,utilization.encoder,utilization.decoder,memory.used,memory.total,temperature.gpu,power.draw"
        rc, out = run(["nvidia-smi", "--query-gpu=" + q, "--format=csv,noheader,nounits"], timeout=10)
        res = []
        if rc != 0:
            return res
        for line in out.strip().splitlines():
            p = [x.strip() for x in line.split(",")]
            if len(p) < 8:
                continue
            res.append({
                "vendor": "NVIDIA", "name": p[0], "util": to_float(p[1]),
                "enc": to_float(p[2]), "dec": to_float(p[3]),
                "mem_used": (to_float(p[4]) or 0) * 1048576 if to_float(p[4]) is not None else None,
                "mem_total": (to_float(p[5]) or 0) * 1048576 if to_float(p[5]) is not None else None,
                "temp": to_float(p[6]), "power": to_float(p[7]), "source": "nvidia-smi",
            })
        return res

    def _amd(self, card, name):
        dev = os.path.join(card, "device")
        temp = None
        for t in glob.glob(os.path.join(dev, "hwmon", "hwmon*", "temp1_input")):
            temp = (to_int(read(t), 0) or 0) / 1000.0
        return {"vendor": "AMD", "name": name,
                "util": to_float(read(os.path.join(dev, "gpu_busy_percent"))),
                "mem_used": to_int(read(os.path.join(dev, "mem_info_vram_used"))),
                "mem_total": to_int(read(os.path.join(dev, "mem_info_vram_total"))),
                "temp": temp, "source": "sysfs"}

    def _intel(self, card, name):
        g = {"vendor": "Intel", "name": name, "util": None, "video": None, "source": ""}
        if self._igt and time.time() - self._igt[0] < 10:
            obj = self._igt[1]
            engines = obj.get("engines", {})
            busy = [to_float(e.get("busy"), 0) for e in engines.values()]
            video = [to_float(e.get("busy"), 0) for k, e in engines.items()
                     if k.startswith("Video") and not k.startswith("VideoEnhance")]
            g["util"] = round(max(busy), 1) if busy else None
            g["video"] = round(max(video), 1) if video else None
            g["freq"] = to_float(obj.get("frequency", {}).get("actual"))
            pw = obj.get("power", {})
            g["power"] = to_float(pw.get("GPU", pw.get("value")))
            g["source"] = "intel_gpu_top"
            return g
        # Fallback: current vs max clock is a rough busy indicator.
        pairs = [("gt_act_freq_mhz", "gt_RP0_freq_mhz"),
                 ("gt/gt0/rps_act_freq_mhz", "gt/gt0/rps_RP0_freq_mhz"),
                 ("device/tile0/gt0/freq0/act_freq", "device/tile0/gt0/freq0/rp0_freq")]
        for act, mx in pairs:
            a, m = to_float(read(os.path.join(card, act))), to_float(read(os.path.join(card, mx)))
            if a is not None and m:
                g["freq"] = a
                g["util"] = round(min(100.0, 100.0 * a / m), 1)
                g["source"] = "clock (install igt-gpu-tools for real load)"
                break
        return g


# --------------------------------------------------------------------------
# Persistent drive registry
# --------------------------------------------------------------------------

class State:
    def __init__(self, path):
        self.path = path
        self.fresh = not os.path.exists(path)
        self.data = {"drives": {}}
        if not self.fresh:
            try:
                with open(path) as f:
                    self.data = json.load(f)
                self.data.setdefault("drives", {})
            except (OSError, ValueError) as e:
                log("state file unreadable, starting over:", e)

    def save(self):
        d = os.path.dirname(self.path) or "."
        os.makedirs(d, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=d, prefix=".state")
        with os.fdopen(fd, "w") as f:
            json.dump(self.data, f, indent=2, sort_keys=True)
        os.replace(tmp, self.path)


# --------------------------------------------------------------------------
# Collectors
# --------------------------------------------------------------------------

class Monitor:
    def __init__(self, src, state):
        self.src = src
        self.state = state
        self.gpu = GpuMonitor(src)
        self.host = src.host_info()
        n = CFG["history_points"]
        self.hist = {k: deque(maxlen=n) for k in ("t", "cpu", "mem", "gpu")}
        self.system = {}
        self.gpus = []
        self.plex = None
        self.drives = []
        self.pools = []
        self.smart = {}          # drive id -> smart dict
        self.present = {}        # drive id -> device path
        self.smart_wakeup = threading.Event()

    def start(self):
        for fn in (self._system_loop, self._drive_loop, self._smart_loop, self._plex_loop):
            threading.Thread(target=fn, daemon=True).start()

    # ---- system ----
    def _system_loop(self):
        prev = self.src.cpu_times()
        while True:
            time.sleep(CFG["system_interval"])
            try:
                cur = self.src.cpu_times()
                pct = {}
                for k, (tot, idle) in cur.items():
                    if k in prev:
                        dt, di = tot - prev[k][0], idle - prev[k][1]
                        pct[k] = round(100.0 * (1 - di / dt), 1) if dt > 0 else 0.0
                prev = cur
                cores = [pct[k] for k in sorted((k for k in pct if k != "cpu"), key=lambda x: int(x[3:]))]
                m = self.src.meminfo()
                total, avail = m.get("MemTotal", 0), m.get("MemAvailable", 0)
                swap_t, swap_f = m.get("SwapTotal", 0), m.get("SwapFree", 0)
                mem = {"total": total, "used": total - avail, "available": avail,
                       "cached": m.get("Cached", 0) + m.get("Buffers", 0),
                       "pct": round(100.0 * (total - avail) / total, 1) if total else 0,
                       "swap_total": swap_t, "swap_used": swap_t - swap_f}
                gpus = self.gpu.sample()
                sysd = {"cpu": {"pct": pct.get("cpu", 0), "cores": cores, "load": self.src.loadavg(),
                                "temp": self.src.cpu_temp()},
                        "mem": mem, "uptime": self.src.uptime()}
                with LOCK:
                    self.system, self.gpus = sysd, gpus
                    self.hist["t"].append(int(time.time()))
                    self.hist["cpu"].append(sysd["cpu"]["pct"])
                    self.hist["mem"].append(mem["pct"])
                    self.hist["gpu"].append(gpus[0]["util"] if gpus and gpus[0].get("util") is not None else None)
            except Exception as e:  # never let the sampler die
                log("system sample failed:", repr(e))

    def _plex_loop(self):
        while True:
            try:
                p = self.src.plex_state()
                with LOCK:
                    self.plex = p
            except Exception as e:
                log("plex check failed:", repr(e))
            time.sleep(30)

    # ---- drives ----
    def _drive_loop(self):
        while True:
            try:
                self.scan_drives()
            except Exception as e:
                log("drive scan failed:", repr(e))
            time.sleep(CFG["drive_interval"])

    @staticmethod
    def _disk_id(d, by_id):
        model = (d.get("model") or "").strip()
        serial = (d.get("serial") or "").strip()
        wwn = (d.get("wwn") or "").strip()
        if serial:
            key = model + "_" + serial if model else serial
        elif wwn:
            key = "wwn_" + wwn
        else:
            links = sorted(by_id.get(d.get("kname") or d.get("name"), []))
            links = [l for l in links if not l.startswith("wwn-")] or links
            key = links[0] if links else "dev_" + (d.get("kname") or d.get("name"))
        return re.sub(r"[^A-Za-z0-9._-]+", "_", key).strip("_")

    def _collect_fs(self, node, out, seen):
        mps = node.get("mountpoints")
        if mps is None:
            mps = [node.get("mountpoint")]
        mps = [m for m in mps if m and m != "[SWAP]"]
        if node.get("type") != "disk" or not node.get("children"):
            if mps:
                for mp in sorted(mps, key=len):
                    u = self.src.fs_usage(mp)
                    if not u:
                        continue
                    if u["dev"] in seen:
                        seen[u["dev"]]["mounts"].append(mp)
                        continue
                    fs = {"name": node.get("name"), "fstype": node.get("fstype"), "label": node.get("label"),
                          "mounts": [mp], "total": u["total"], "used": u["used"], "free": u["free"]}
                    seen[u["dev"]] = fs
                    out.append(fs)
            elif node.get("type") in ("part", "disk") and not node.get("children"):
                out.append({"name": node.get("name"), "fstype": node.get("fstype"), "label": node.get("label"),
                            "mounts": [], "size": to_int(node.get("size"), 0),
                            "note": "swap" if node.get("fstype") == "swap" else
                                    ("ZFS pool " + node["label"] if node.get("fstype") == "zfs_member" and node.get("label")
                                     else "not mounted")})
        for ch in node.get("children") or []:
            self._collect_fs(ch, out, seen)

    @staticmethod
    def _ram_drive(rid, path, model, fs):
        t, u, fr = fs["total"], fs["used"], fs["free"]
        return {"id": rid, "present": True, "path": path, "kname": path, "model": model, "serial": "",
                "wwn": None, "tran": "", "usb": False, "kind": "RAM", "ram": True, "rota": False,
                "removable": False, "size": t, "filesystems": [fs],
                "usage": {"total": t, "used": u, "free": fr, "pct": round(100.0 * u / t, 1) if t else 0}}

    def scan_drives(self):
        now = time.time()
        tree = self.src.lsblk()
        by_id = self.src.by_id_links()
        found = {}
        for d in tree:
            if d.get("type") != "disk":
                continue
            name = d.get("kname") or d.get("name")
            is_brd = bool(re.match(r"^ram\d+$", name))
            if is_brd:
                # brd creates idle /dev/ramN devices; only show the ones in use
                if not CFG["ram_drives"]:
                    continue
            elif any(fnmatch.fnmatch(name, p) for p in CFG["exclude_devices"]):
                continue
            if is_brd:
                fs = []
                self._collect_fs(d, fs, {})
                mounted = [f for f in fs if f.get("mounts")]
                if mounted:
                    rd = self._ram_drive("ram_" + name, "/dev/" + name, "RAM disk (brd)", mounted[0])
                    found[rd["id"]] = rd
                continue
            did = self._disk_id(d, by_id)
            if did in found:  # duplicate serial (cheap USB bridge) - keep them apart
                did = did + "_" + name
            tran = (d.get("tran") or "").lower()
            rota = to_bool(d.get("rota"))
            if tran == "nvme" or name.startswith("nvme"):
                kind = "NVMe"
            else:
                kind = "HDD" if rota else "SSD"
            fs = []
            self._collect_fs(d, fs, {})
            mounted = [f for f in fs if f.get("mounts")]
            usage = None
            if mounted:
                t = sum(f["total"] for f in mounted)
                u = sum(f["used"] for f in mounted)
                fr = sum(f["free"] for f in mounted)
                usage = {"total": t, "used": u, "free": fr, "pct": round(100.0 * u / t, 1) if t else 0}
            found[did] = {
                "id": did, "present": True, "path": d.get("path") or "/dev/" + name, "kname": name,
                "model": (d.get("model") or "").strip() or (d.get("vendor") or "").strip() or "Unknown disk",
                "serial": (d.get("serial") or "").strip(), "wwn": d.get("wwn"),
                "tran": tran, "usb": tran == "usb", "kind": kind, "rota": rota,
                "removable": to_bool(d.get("rm")) or to_bool(d.get("hotplug")),
                "size": to_int(d.get("size"), 0), "filesystems": fs, "usage": usage,
            }

        if CFG["ram_drives"]:
            for src_dev, mp, fstype in self.src.mounts():
                if fstype not in ("tmpfs", "ramfs"):
                    continue
                if any(fnmatch.fnmatch(mp, p) for p in CFG["ram_exclude_mounts"]):
                    continue
                u = self.src.fs_usage(mp)
                if not u:
                    continue
                fs = {"name": src_dev, "fstype": fstype, "label": "", "mounts": [mp],
                      "total": u["total"], "used": u["used"], "free": u["free"]}
                rid = "ram_" + (re.sub(r"[^A-Za-z0-9._-]+", "_", mp).strip("_") or "root")
                found[rid] = self._ram_drive(rid, fstype, "RAM disk (%s)" % fstype, fs)

        changed = False
        reg = self.state.data["drives"]
        for did, d in found.items():
            r = reg.get(did)
            if r is None:
                r = {"first_seen": now, "label": "",
                     "new_until": 0 if self.state.fresh else now + CFG["new_drive_hours"] * 3600}
                reg[did] = r
                log("new drive detected:", did, d["path"])
                self.smart_wakeup.set()
                changed = True
            if r.get("missing_since"):
                log("drive returned:", did, d["path"])
                r.pop("missing_since", None)
                changed = True
            if (r.get("last_path") != d["path"] or r.get("model") != d["model"]
                    or r.get("size") != d["size"] or now - r.get("last_seen", 0) > 3600):
                changed = True
            mounts = [m for f in d["filesystems"] for m in f.get("mounts", [])]
            r.update({"last_seen": now, "last_path": d["path"], "model": d["model"], "serial": d["serial"],
                      "size": d["size"], "kind": d["kind"], "usb": d["usb"], "ram": bool(d.get("ram")),
                      "mount": mounts[0] if mounts else r.get("mount", "")})

        for did, r in reg.items():
            if did not in found and not r.get("missing_since"):
                r["missing_since"] = now
                log("drive MISSING:", did, r.get("last_path"))
                changed = True

        if self.state.fresh:
            self.state.fresh = False
            changed = True
        if changed:
            self.state.save()

        pools = self._pools()

        drives = []
        with LOCK:
            self.present = {did: d["path"] for did, d in found.items() if not d.get("ram")}
            for did, r in reg.items():
                d = found.get(did) or {
                    "id": did, "present": False, "path": r.get("last_path"), "model": r.get("model", "Unknown"),
                    "serial": r.get("serial", ""), "kind": r.get("kind", ""), "usb": r.get("usb", False),
                    "ram": r.get("ram", False), "size": r.get("size", 0), "filesystems": [], "usage": None}
                d = dict(d)
                d["mount"] = r.get("mount", "")
                d["label"] = r.get("label", "")
                d["first_seen"] = r.get("first_seen")
                d["last_seen"] = r.get("last_seen")
                d["missing_since"] = r.get("missing_since")
                d["new"] = bool(d["present"] and r.get("new_until", 0) > now)
                d["smart"] = self.smart.get(did)
                d["health"] = evaluate(d, r)
                drives.append(d)
            self.drives = drives
            self.pools = pools

    def _pools(self):
        pools = []
        for src_dev, mp, fstype in self.src.mounts():
            if fstype in CFG["pool_fstypes"]:
                u = self.src.fs_usage(mp)
                kind = "Network" if fstype in ("nfs", "nfs4", "cifs", "smb3", "fuse.sshfs", "fuse.rclone") else "Pool"
                p = {"kind": kind, "name": src_dev, "mount": mp, "fstype": fstype}
                if u:
                    p.update(total=u["total"], used=u["used"], free=u["free"],
                             pct=round(100.0 * u["used"] / u["total"], 1) if u["total"] else 0)
                    p["health"] = usage_level(p["pct"])
                else:
                    p["health"] = {"level": "crit", "reasons": ["Mount not responding"]}
                pools.append(p)
        for z in self.src.zpools():
            pct = round(100.0 * z["used"] / z["total"], 1) if z["total"] else 0
            h = usage_level(pct)
            if z["health"] != "ONLINE":
                h = {"level": "crit" if z["health"] in ("FAULTED", "UNAVAIL", "SUSPENDED") else "warn",
                     "reasons": ["Pool " + z["health"]] + h["reasons"]}
            pools.append({"kind": "ZFS", "name": z["name"], "mount": "", "fstype": "zfs", "total": z["total"],
                          "used": z["used"], "free": z["free"], "pct": pct, "state": z["health"], "health": h})
        for md in self.src.mdstat():
            reasons, level = [], "ok"
            if "_" in md["status"]:
                level, reasons = "crit", ["Array degraded [" + md["status"] + "]"]
            if md["action"]:
                level = "warn" if level == "ok" else level
                reasons.append(md["action"])
            if md["state"] != "active":
                level = "warn" if level == "ok" else level
                reasons.append("State: " + md["state"])
            pools.append({"kind": "RAID", "name": md["name"], "mount": "", "fstype": md["level"],
                          "state": md["status"], "members": md["members"],
                          "health": {"level": level, "reasons": reasons}})
        return pools

    # ---- SMART ----
    def _smart_loop(self):
        last = {}
        while True:
            with LOCK:
                todo = list(self.present.items())
            now = time.time()
            for did, path in todo:
                if now - last.get(did, 0) < CFG["smart_interval"]:
                    continue
                try:
                    res = self.src.smart(path)
                except Exception as e:
                    res = {"available": False, "error": repr(e)}
                last[did] = time.time()
                with LOCK:
                    prev = self.smart.get(did)
                    if res.get("standby"):
                        # keep last known values, just flag the power state
                        res = dict(prev or {"available": False, "error": "Not read yet (drive asleep)"})
                        res["standby"] = True
                        last[did] = time.time() - CFG["smart_interval"] + 120  # retry sooner
                    self.smart[did] = res
                self._track_baseline(did, res)
            self.smart_wakeup.wait(15)
            self.smart_wakeup.clear()

    def _track_baseline(self, did, s):
        """Remember the first CRC/media error counts so we only warn when they grow."""
        if not s.get("available"):
            return
        r = self.state.data["drives"].get(did)
        if r is None:
            return
        b = r.setdefault("baseline", {})
        dirty = False
        for k in ("crc_errors", "media_errors"):
            if s.get(k) is not None and k not in b:
                b[k] = s[k]
                dirty = True
        if dirty:
            self.state.save()

    # ---- API helpers ----
    def snapshot(self):
        with LOCK:
            drives = sorted(self.drives, key=drive_sort_key)
            summary = {
                "total": len(drives),
                "present": sum(1 for d in drives if d["present"]),
                "missing": sum(1 for d in drives if not d["present"]),
                "crit": sum(1 for d in drives if d["health"]["level"] == "crit"),
                "warn": sum(1 for d in drives if d["health"]["level"] == "warn"),
                "new": sum(1 for d in drives if d.get("new")),
                "capacity": sum(d["size"] or 0 for d in drives if d["present"] and not d.get("ram")),
                "fs_total": sum(d["usage"]["total"] for d in drives if d.get("usage") and not d.get("ram")),
                "fs_used": sum(d["usage"]["used"] for d in drives if d.get("usage") and not d.get("ram")),
                "fs_free": sum(d["usage"]["free"] for d in drives if d.get("usage") and not d.get("ram")),
            }
            alerts = []
            for d in drives:
                nm = d["label"] or d["model"]
                if not d["present"]:
                    alerts.append({"level": "crit", "drive": d["id"],
                                   "text": "MISSING: %s (S/N %s, last seen as %s)" % (nm, d["serial"] or "?", d["path"])})
                elif d["health"]["level"] in ("warn", "crit"):
                    alerts.append({"level": d["health"]["level"], "drive": d["id"],
                                   "text": "%s (%s): %s" % (nm, d["path"], "; ".join(d["health"]["reasons"]))})
            for p in self.pools:
                if p["health"]["level"] in ("warn", "crit"):
                    alerts.append({"level": p["health"]["level"],
                                   "text": "%s %s: %s" % (p["kind"], p["mount"] or p["name"], "; ".join(p["health"]["reasons"]))})
            alerts.sort(key=lambda a: a["level"] != "crit")
            return {
                "version": VERSION, "time": time.time(), "host": self.host, "plex": self.plex,
                "system": self.system, "gpus": self.gpus, "history": {k: list(v) for k, v in self.hist.items()},
                "drives": drives, "pools": self.pools, "summary": summary, "alerts": alerts,
                "thresholds": {"usage_warn": CFG["usage_warn_pct"], "usage_crit": CFG["usage_crit_pct"],
                               "hdd_temp_warn": CFG["hdd_temp_warn"], "hdd_temp_crit": CFG["hdd_temp_crit"],
                               "ssd_temp_warn": CFG["ssd_temp_warn"], "ssd_temp_crit": CFG["ssd_temp_crit"]},
            }

    def drive_action(self, did, action, body):
        reg = self.state.data["drives"]
        if did not in reg:
            return False
        if action == "forget":
            reg.pop(did)
        elif action == "ack":
            reg[did]["new_until"] = 0
        elif action == "label":
            reg[did]["label"] = str(body.get("label", ""))[:60].strip()
        else:
            return False
        self.state.save()
        self.scan_drives()
        return True


def drive_sort_key(d):
    missing = 0 if not d["present"] else 1
    # Natural sort on device name: sda, sdb ... sdz, sdaa; nvme after; RAM drives last.
    path = d.get("path") or ""
    return (missing, 1 if d.get("ram") else 0, len(path), path)


def usage_level(pct):
    if pct is None:
        return {"level": "ok", "reasons": []}
    if pct >= CFG["usage_crit_pct"]:
        return {"level": "crit", "reasons": ["%.0f%% full" % pct]}
    if pct >= CFG["usage_warn_pct"]:
        return {"level": "warn", "reasons": ["%.0f%% full" % pct]}
    return {"level": "ok", "reasons": []}


def evaluate(d, reg):
    """Return {'level': ok|warn|crit, 'reasons': [...]}."""
    reasons = []
    lvl = [0]

    def add(level, msg):
        lvl[0] = max(lvl[0], level)
        reasons.append(msg)

    if not d["present"]:
        add(2, "Drive missing")
        return {"level": "crit", "reasons": reasons}

    s = d.get("smart") or {}
    if s.get("available"):
        ex = s.get("exit_status") or 0
        if s.get("passed") is False or ex & 8:
            add(2, "SMART health FAILED")
        if ex & 16 or s.get("failing_now"):
            add(2, "Failing attribute: " + (", ".join(s.get("failing_now") or []) or "pre-fail below threshold"))
        if s.get("pending"):
            add(2, "%d pending sector(s)" % s["pending"])
        if s.get("offline_uncorrectable"):
            add(2, "%d uncorrectable sector(s)" % s["offline_uncorrectable"])
        if s.get("reallocated"):
            add(1, "%d reallocated sector(s)" % s["reallocated"])
        if s.get("reported_uncorrect"):
            add(1, "%d reported uncorrectable error(s)" % s["reported_uncorrect"])
        base = reg.get("baseline", {})
        if s.get("crc_errors") is not None and s["crc_errors"] > base.get("crc_errors", s["crc_errors"]):
            add(1, "CRC errors increasing (check cable)")
        if s.get("nvme"):
            if s.get("critical_warning"):
                add(2, "NVMe critical warning 0x%x" % s["critical_warning"])
            if s.get("available_spare") is not None and s.get("spare_threshold") is not None \
                    and s["available_spare"] <= s["spare_threshold"]:
                add(2, "Spare capacity exhausted")
            pu = s.get("percentage_used")
            if pu is not None and pu >= 100:
                add(2, "Endurance used %d%%" % pu)
            elif pu is not None and pu >= 90:
                add(1, "Endurance used %d%%" % pu)
            if s.get("media_errors") and s["media_errors"] > base.get("media_errors", s["media_errors"]):
                add(1, "Media errors increasing")
        if ex & 128:
            add(1, "Self-test log has errors")
        t = s.get("temp")
        if t is not None:
            hdd = d.get("kind") == "HDD"
            warn = CFG["hdd_temp_warn"] if hdd else CFG["ssd_temp_warn"]
            crit = CFG["hdd_temp_crit"] if hdd else CFG["ssd_temp_crit"]
            if t >= crit:
                add(2, "Temperature %d°C" % t)
            elif t >= warn:
                add(1, "Temperature %d°C" % t)
    u = usage_level((d.get("usage") or {}).get("pct"))
    for r in u["reasons"]:
        add(2 if u["level"] == "crit" else 1, r)
    return {"level": ["ok", "warn", "crit"][lvl[0]], "reasons": reasons}


# --------------------------------------------------------------------------
# Demo data (python3 plexmon.py --demo)
# --------------------------------------------------------------------------

class DemoSource(Source):
    TB = 1000 ** 4

    def __init__(self):
        self.t0 = time.time()
        models = [("HUH721008AL4200", 8.0), ("ST6000NM0095", 6.0), ("HUH728080AL420", 8.0), ("HUS726040AL4210", 4.0)]
        rnd = random.Random(7)
        self.disks = []
        for i in range(13):
            model, tb = models[i % 4] if i % 3 else models[1]
            serial = "ZAD0X%s%d" % ("ABCDEFGHJKLMN"[i], i)
            fill = [0.42, 0.58, 0.26, 0.32, 0.51, 0.47, 0.88, 0.61, 0.37, 0.72, 0.96, 0.45, 0.55][i]
            self.disks.append(("sd" + "abcdefghijklm"[i], model, serial, "sas", True, tb,
                               "/Plex_media/" + serial, "xfs", fill, rnd.randint(29, 38) if i != 10 else 47))
        self.disks.append(("sdn", "ST8000DM004-2CX188", "WCT0DDDD", "usb", True, 8.0, "/mnt/usb", "ext4", 0.40, None))
        self.disks.append(("nvme0n1", "Samsung SSD 980 PRO 500GB", "S69ENF0R200002", "nvme", False, 0.5, "/",
                           "xfs", 0.22, 41))

    def host_info(self):
        return {"hostname": "plex-demo", "os": "Rocky Linux 9.8 (Blue Onyx)", "kernel": "5.14.0-570.el9.x86_64",
                "cpu_model": "Intel(R) Xeon(R) CPU E5-2697 v3 @ 2.60GHz", "cores": 28}

    def uptime(self):
        return 864000 + time.time() - self.t0

    def loadavg(self):
        return [round(random.uniform(1, 4), 2), 2.1, 1.8]

    def cpu_times(self):
        prev = getattr(self, "_p", {})
        res, gidle = {}, 0
        for i in range(28):
            idle = 100 - random.uniform(5, 70)
            p = prev.get("cpu%d" % i, (0, 0))
            res["cpu%d" % i] = (p[0] + 100, p[1] + idle)
            gidle += idle
        p = prev.get("cpu", (0, 0))
        res["cpu"] = (p[0] + 2800, p[1] + gidle)
        self._p = res
        return res

    def meminfo(self):
        tot = 64 * 1024 ** 3
        return {"MemTotal": tot, "MemAvailable": int(tot * random.uniform(0.55, 0.6)),
                "Cached": 20 * 1024 ** 3, "Buffers": 1024 ** 3, "SwapTotal": 8 * 1024 ** 3, "SwapFree": 7 * 1024 ** 3}

    def cpu_temp(self):
        return round(random.uniform(48, 62), 1)

    def plex_state(self):
        return {"name": "plexmediaserver", "state": "active"}

    def lsblk(self):
        out = []
        for name, model, serial, tran, rota, tb, mp, fst, _, _ in self.disks:
            size = int(tb * self.TB)
            child = {"name": name + ("p1" if name.startswith("nvme") else "1"), "type": "part", "size": size,
                     "fstype": fst, "mountpoints": [mp]}
            out.append({"name": name, "kname": name, "path": "/dev/" + name, "type": "disk", "size": size,
                        "model": model, "serial": serial, "tran": tran, "rota": rota, "rm": False,
                        "children": [child]})
        return out

    def by_id_links(self):
        return {}

    def fs_usage(self, mount, timeout=3.0):
        for d in self.disks:
            if d[6] == mount:
                total = int(d[5] * self.TB * 0.98)
                used = int(total * d[8])
                return {"dev": hash(mount), "total": total, "used": used, "free": total - used}
        if mount == "/mnt/storage":
            total = int(85 * self.TB)
            return {"dev": 1, "total": total, "used": int(total * 0.46), "free": int(total * 0.54)}
        if mount in ("/transcode", "/dev/shm", "/run"):
            total = 16 * 1024 ** 3
            used = int(total * random.uniform(0.1, 0.3))
            return {"dev": hash(mount), "total": total, "used": used, "free": total - used}
        return None

    def mounts(self):
        return [("mergerfs", "/mnt/storage", "fuse.mergerfs"), ("tmpfs", "/dev/shm", "tmpfs"),
                ("tmpfs", "/run", "tmpfs"), ("tmpfs", "/transcode", "tmpfs")]

    def zpools(self):
        return []

    def mdstat(self):
        return []

    def smart(self, path):
        for name, model, serial, tran, rota, tb, mp, fst, _, temp in self.disks:
            if "/dev/" + name == path:
                if tran == "usb":
                    return {"standby": True}
                s = {"available": True, "updated": time.time(), "exit_status": 0, "passed": True,
                     "temp": temp, "power_on_hours": random.randint(8000, 30000), "power_cycles": 112,
                     "reallocated": 8 if name == "sdg" else 0, "pending": 0, "offline_uncorrectable": 0,
                     "crc_errors": 0, "failing_now": []}
                if tran == "nvme":
                    s.update(nvme=True, percentage_used=7, available_spare=100, spare_threshold=10,
                             media_errors=0, critical_warning=0)
                return s
        return {"available": False, "error": "no such device"}


def demo_state(path):
    now = time.time()
    st = {"drives": {
        "ST6000NM0095_ZAD0XZZZ": {"first_seen": now - 86400 * 200, "last_seen": now - 5400,
                                  "missing_since": now - 5400, "last_path": "/dev/sdo", "label": "",
                                  "mount": "/Plex_media/ZAD0XZZZ", "model": "ST6000NM0095", "serial": "ZAD0XZZZ",
                                  "size": 6 * 1000 ** 4, "kind": "HDD", "usb": False},
        "Samsung_SSD_980_PRO_500GB_S69ENF0R200002": {"first_seen": now - 86400 * 400, "label": "Boot"},
        "ram_transcode": {"first_seen": now - 86400 * 400, "label": ""},
    }}
    d = DemoSource()
    for name, model, serial, *_ in d.disks:
        if name != "sdn":
            st["drives"].setdefault(re.sub(r"[^A-Za-z0-9._-]+", "_", model + "_" + serial), {"first_seen": now - 86400 * 300, "label": ""})
    with open(path, "w") as f:
        json.dump(st, f)


class DemoGpu(GpuMonitor):
    def __init__(self, src):
        self.src = src

    def sample(self):
        return [{"vendor": "Intel", "name": "Intel UHD Graphics 770", "util": round(random.uniform(10, 45), 1),
                 "video": round(random.uniform(20, 60), 1), "freq": 1450, "power": 6.2, "source": "intel_gpu_top"},
                {"vendor": "NVIDIA", "name": "NVIDIA GeForce RTX 3060", "util": round(random.uniform(5, 30), 1),
                 "enc": round(random.uniform(10, 40), 1), "dec": round(random.uniform(10, 50), 1),
                 "mem_used": 1.8 * 1024 ** 3, "mem_total": 12 * 1024 ** 3, "temp": 51, "power": 38.5,
                 "source": "nvidia-smi"}]


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

MON = None


class Handler(BaseHTTPRequestHandler):
    server_version = "PlexMon/" + VERSION

    def log_message(self, fmt, *args):
        pass

    def _authed(self):
        if not CFG["username"] and not CFG["password"]:
            return True
        h = self.headers.get("Authorization", "")
        if h.startswith("Basic "):
            try:
                user, _, pw = base64.b64decode(h[6:]).decode().partition(":")
                if user == CFG["username"] and pw == CFG["password"]:
                    return True
            except ValueError:
                pass
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="PlexMon"')
        self.end_headers()
        return False

    def _send(self, code, body, ctype="application/json"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body)
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self._authed():
            return
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            with open(os.path.join(HERE, "static", "index.html"), "rb") as f:
                return self._send(200, f.read(), "text/html; charset=utf-8")
        if path == "/api/status":
            return self._send(200, MON.snapshot())
        if path == "/healthz":
            return self._send(200, {"ok": True})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self._authed():
            return
        m = re.match(r"^/api/drives/([^/]+)/(forget|ack|label)$", urlparse(self.path).path)
        if not m:
            return self._send(404, {"error": "not found"})
        n = to_int(self.headers.get("Content-Length"), 0) or 0
        try:
            body = json.loads(self.rfile.read(n) or b"{}") if n else {}
        except ValueError:
            body = {}
        ok = MON.drive_action(unquote(m.group(1)), m.group(2), body)
        self._send(200 if ok else 404, {"ok": ok})


def main():
    global MON
    ap = argparse.ArgumentParser(description="PlexMon server monitor")
    ap.add_argument("-c", "--config", default=os.environ.get("PLEXMON_CONFIG", "/etc/plexmon/config.json"))
    ap.add_argument("--port", type=int)
    ap.add_argument("--demo", action="store_true", help="serve fake data (for previewing the UI)")
    args = ap.parse_args()

    if os.path.exists(args.config):
        with open(args.config) as f:
            CFG.update(json.load(f))
    if args.port:
        CFG["port"] = args.port

    if args.demo:
        src = DemoSource()
        CFG["state_file"] = os.path.join(tempfile.gettempdir(), "plexmon-demo-state.json")
        demo_state(CFG["state_file"])
        globals()["GpuMonitor"] = DemoGpu
    else:
        src = Source()
        if os.geteuid() != 0:
            log("warning: not running as root - SMART data will be unavailable")
        if not shutil.which("smartctl"):
            log("warning: smartctl not found - install smartmontools")

    MON = Monitor(src, State(CFG["state_file"]))
    MON.scan_drives()
    MON.start()
    httpd = ThreadingHTTPServer((CFG["bind"], CFG["port"]), Handler)
    httpd.daemon_threads = True
    log("PlexMon %s listening on http://%s:%d/" % (VERSION, CFG["bind"], CFG["port"]))
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
