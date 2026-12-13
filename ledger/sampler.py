"""采样函数精简版（只读）：磁盘计数、vm_stat、每进程 rusage。供 bench/run.py 导入。"""
import ctypes, json, os, re, subprocess

lib = ctypes.CDLL("/usr/lib/libproc.dylib")


class RU(ctypes.Structure):  # rusage_info_v2
    _fields_ = [("uuid", ctypes.c_uint8 * 16)] + [(n, ctypes.c_uint64) for n in (
        "user", "system", "pkg_idle_wkups", "interrupt_wkups", "pageins", "wired",
        "resident", "phys_footprint", "start_abstime", "exit_abstime", "child_user",
        "child_system", "child_pkg_idle", "child_int", "child_pageins", "child_elapsed",
        "diskio_read", "diskio_written")]


# 先按命令行匹配（只用于分类，不落盘），再按可执行文件名匹配
RULES = [("claude", "Claude"), ("codex", "Codex"), ("ollama", "本地模型"), ("llama", "本地模型"), ("python", "python其他")]

def run(cmd, timeout=120):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except Exception:
        return ""


def classify(comm, args):
    hay = (args + " " + comm).lower()
    for key, cat in RULES:
        if key in hay:
            return cat
    return "其他"


def disk():
    """按 BSD 名记录每块物理盘的驱动层累计计数，例如 {"disk0": {...}, "disk4": {...}}。
    v1 曾取所有盘里的最大值，混进了外接备份盘，已修正。"""
    import plistlib
    try:
        raw = subprocess.run(["ioreg", "-r", "-c", "IOBlockStorageDriver", "-a", "-l"],
                             capture_output=True, timeout=60).stdout
        out = {}
        for e in plistlib.loads(raw):
            for c in e.get("IORegistryEntryChildren", []):
                if "BSD Name" in c:
                    st = e.get("Statistics", {})
                    out[c["BSD Name"]] = {k: st.get(k) for k in ("Bytes (Write)", "Bytes (Read)", "Operations (Write)", "Operations (Read)")}
        return out
    except Exception:
        return {}


def vm():
    s = run(["vm_stat"])
    page = int(re.search(r"page size of (\d+)", s).group(1)) if "page size" in s else 16384
    out = {"page_size": page}
    for k, v in re.findall(r'^"?([^:"]+)"?:\s+(\d+)\.', s, re.M):
        out[k.strip()] = int(v)
    sw = run(["sysctl", "-n", "vm.swapusage"])
    m = re.search(r"total = ([\d.]+)M\s+used = ([\d.]+)M", sw)
    if m:
        out["swap_total_mb"], out["swap_used_mb"] = float(m.group(1)), float(m.group(2))
    lvl = run(["sysctl", "-n", "kern.memorystatus_level"]).strip()
    out["mem_free_pct"] = int(lvl) if lvl.isdigit() else None
    return out


def procs():
    """返回 {pid: (start_abstime, comm, cat, written, read, footprint)}"""
    out = {}
    comms, argv = {}, {}
    for line in run(["ps", "-axo", "pid=,comm="]).splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2:
            comms[int(parts[0])] = parts[1]
    for line in run(["ps", "-axo", "pid=,args="]).splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2:
            argv[int(parts[0])] = parts[1]
    for pid, comm in comms.items():
        r = RU()
        if lib.proc_pid_rusage(pid, 2, ctypes.byref(r)) != 0:
            continue
        out[pid] = (r.start_abstime, os.path.basename(comm)[:40], classify(comm, argv.get(pid, "")),
                    r.diskio_written, r.diskio_read, r.phys_footprint)
    return out


