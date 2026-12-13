#!/bin/bash
# 虚拟机可测性探测：机型、内存、系统版本；磁盘计数、换页计数、swap 是否可读、是否随写入变化；powermetrics 是否可用。
set -x
sw_vers; uname -a
sysctl hw.memsize hw.model hw.ncpu machdep.cpu.brand_string hw.optional.arm64 kern.hv_vmm_present
sysctl vm.swapusage kern.memorystatus_level
diskutil info / | grep -E "Device Node|Part of Whole|APFS Physical Store|Solid State|Disk Size|Volume Free"
diskutil list physical
df -h /
python3 - <<'PY'
import sys, os, time, subprocess
sys.path.insert(0, "ledger"); sys.path.insert(0, "bench")
import sampler as S, run as R
b = R.bootdisk(); print("bootdisk", b)
d0 = S.disk(); v0 = S.vm(); print("disks", d0); print("vm keys", sorted(v0)[:40])
subprocess.run("dd if=/dev/urandom of=$HOME/probe.bin bs=1m count=1024 && sync", shell=True)
time.sleep(3)
d1 = S.disk(); v1 = S.vm()
w = (d1.get(b, {}).get("Bytes (Write)") or 0) - (d0.get(b, {}).get("Bytes (Write)") or 0)
print(f"PROBE_WRITE_1GiB_DELTA {w} bytes on {b} (expect >= 1073741824)")
print("swapouts", v0.get("Swapouts"), v1.get("Swapouts"), "swap", v1.get("swap_used_mb"), "free%", v1.get("mem_free_pct"))
os.remove(os.path.expanduser("~/probe.bin"))
print("procs readable", len(S.procs()))
PY
sudo -n powermetrics --samplers cpu_power,gpu_power,ane_power,thermal -i 1000 -n 2 2>&1 | head -60 || echo "POWERMETRICS_UNAVAILABLE"
smartctl -a disk0 2>&1 | head -5 || true
system_profiler SPHardwareDataType SPDisplaysDataType 2>/dev/null | grep -vE "Serial|UUID|Provisioning" | head -40
