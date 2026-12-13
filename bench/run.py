#!/usr/bin/env python3
"""家用 AI 综合测评：跑一次“方式 × 任务”，输出代价卡（只读测量）。

用法：
  python3 run.py --mode claude|codex|local3b|local7b|idle --task T1|T2|T3 [--rep 1] [--label 试跑]
         [--idle-seconds 300] [--power]
--power：同时用 `sudo -n powermetrics` 记录功耗（需要该终端里 sudo 已验证过，否则自动跳过）。

测量（全部只读）：内置盘 disk0 主机写入、换出量、每类进程的写入（运行中每 2 秒轮询，进程退出前的最后计数也能记到）、
内存空闲百分比和 swap 峰值、每进程网络收发（nettop）、~/.claude 和 ~/.codex 的大小增量、耗时、退出码。
"""
import argparse, ctypes, json, os, random, re, shutil, signal, subprocess, sys, threading, time, urllib.request
from datetime import datetime

BENCH = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(BENCH, "..", "ledger"))
import sampler as S  # 复用采样器里的 disk() / vm() / procs()

HOME = os.path.expanduser("~")
CLAUDE = os.path.join(HOME, ".local/bin/claude")
CATS = ("Claude", "Codex", "本地模型")
NET_NAMES = ("claude", "codex", "ollama", "node")


def du(p):
    out = S.run(["du", "-sk", p], timeout=600).split()
    return int(out[0]) * 1024 if out and out[0].isdigit() else 0


def nettop():
    """{ 'name.pid': (in, out) }，只取关心的进程名"""
    s = S.run(["nettop", "-P", "-L", "1", "-J", "bytes_in,bytes_out"], timeout=30)
    res = {}
    for line in s.splitlines()[1:]:
        parts = line.rstrip(",").split(",")
        if len(parts) >= 3 and any(n in parts[0].lower() for n in NET_NAMES):
            try:
                res[parts[0]] = (int(parts[1]), int(parts[2]))
            except ValueError:
                pass
    return res



def bootdisk():
    """启动盘所在的物理盘 BSD 名（实体机上通常是 disk0；虚拟机上可能不同）。"""
    import plistlib
    try:
        info = plistlib.loads(subprocess.run(["diskutil", "info", "-plist", "/"], capture_output=True, timeout=30).stdout)
        stores = info.get("APFSPhysicalStores") or []
        dev = stores[0].get("APFSPhysicalStore") if stores else info.get("ParentWholeDisk", "")
        m = re.match(r"(disk\d+)", dev or "")
        if m:
            return m.group(1)
    except Exception:
        pass
    return "disk0"


class Tree:
    """按进程树计账：只统计被测进程及其全部子孙（或本地模式下名字含 ollama 的进程），
    不受同时运行的其他同名进程干扰。0.5 秒轮询；寿命短于轮询间隔的子进程会漏记（写入局限）。"""

    def __init__(self, roots=(), name_match=None):
        self.roots, self.name_match = set(roots), name_match
        self.seen = {}      # (pid, start) -> {comm, w0, w, r0, r}
        self.fp_peak = 0    # 树内同时刻物理内存占用之和的峰值
        self.rss_peak = 0
        self.max_members = 0
        self.net = {}       # pid -> [in0, out0, in, out]
        self.first = True
        self.fail = set()

    def members(self):
        kids, comm, rss = {}, {}, {}
        for line in S.run(["ps", "-axo", "pid=,ppid=,rss=,comm="]).splitlines():
            parts = line.split(None, 3)
            if len(parts) == 4 and parts[0].isdigit():
                pid, pp = int(parts[0]), int(parts[1])
                kids.setdefault(pp, []).append(pid); comm[pid] = parts[3]; rss[pid] = int(parts[2]) * 1024
        if self.name_match:
            mem = {p for p, c in comm.items() if self.name_match in c.lower()}
        else:
            mem, stack = set(), [r for r in self.roots if r in comm]
            while stack:
                x = stack.pop()
                if x not in mem:
                    mem.add(x); stack.extend(kids.get(x, []))
        return mem, comm, rss

    def update(self):
        mem, comm, rss = self.members()
        fp = 0
        for pid in mem:
            r = S.RU()
            if S.lib.proc_pid_rusage(pid, 2, ctypes.byref(r)) != 0:
                self.fail.add(f"{pid}:{os.path.basename(comm.get(pid, '?'))[:30]}")
                continue
            k = (pid, r.start_abstime)
            if k not in self.seen:   # 运行前已存在的进程（本地模式的 ollama serve）以首次所见为基线
                pre = self.first and self.name_match is not None
                self.seen[k] = {"comm": os.path.basename(comm.get(pid, "?"))[:40],
                                "w0": r.diskio_written if pre else 0, "r0": r.diskio_read if pre else 0}
            self.seen[k]["w"], self.seen[k]["r"] = r.diskio_written, r.diskio_read
            self.seen[k]["comm"] = os.path.basename(comm.get(pid, "?"))[:40]  # 进程 exec 后名字会变（codex 的 node 包装器）
            fp += r.phys_footprint
        self.fp_peak = max(self.fp_peak, fp)
        self.rss_peak = max(self.rss_peak, sum(rss.get(p, 0) for p in mem))
        self.max_members = max(self.max_members, len(mem))
        self.first = False
        return mem

    def update_net(self, mem):
        s = S.run(["nettop", "-P", "-L", "1", "-J", "bytes_in,bytes_out"], timeout=30)
        for line in s.splitlines()[1:]:
            parts = line.rstrip(",").split(",")
            if len(parts) >= 3:
                m = re.search(r"\.(\d+)$", parts[0])
                if m and int(m.group(1)) in mem:
                    pid = int(m.group(1))
                    try:
                        i, o = int(parts[1]), int(parts[2])
                    except ValueError:
                        continue
                    if pid not in self.net:
                        pre = self.name_match is not None and not self.net_started
                        self.net[pid] = [i if pre else 0, o if pre else 0, i, o]
                    self.net[pid][2:] = [i, o]
        self.net_started = True

    net_started = False

    def result(self):
        w = sum(max(0, v.get("w", 0) - v["w0"]) for v in self.seen.values())
        r = sum(max(0, v.get("r", 0) - v["r0"]) for v in self.seen.values())
        by = {}
        for v in self.seen.values():
            by[v["comm"]] = by.get(v["comm"], 0) + max(0, v.get("w", 0) - v["w0"])
        return {"tree_write": w, "tree_read": r, "tree_write_by_comm": dict(sorted(by.items(), key=lambda x: -x[1])[:10]),
                "tree_members": [[k[0], v["comm"], max(0, v.get("w", 0) - v["w0"])] for k, v in self.seen.items()],
                "tree_rusage_fail": sorted(self.fail), "tree_procs_seen": len(self.seen), "tree_max_live": self.max_members,
                "tree_peak_footprint": self.fp_peak, "tree_peak_rss": self.rss_peak,
                "tree_net_in": sum(max(0, v[2] - v[0]) for v in self.net.values()),
                "tree_net_out": sum(max(0, v[3] - v[1]) for v in self.net.values())}


def session_files(mode, works, t0):
    """本次运行新留下的会话记录（只记路径和大小）。Claude 按工作目录名定位项目目录；Codex 按会话首行里的工作目录。"""
    out = []
    if mode == "claude":
        for w in works:
            d = os.path.join(HOME, ".claude", "projects", re.sub(r"[^A-Za-z0-9]", "-", w))
            if os.path.isdir(d):
                for root, _, fs in os.walk(d):
                    out += [(os.path.join(root, f), os.path.getsize(os.path.join(root, f))) for f in fs]
    elif mode == "codex":
        base = os.path.join(HOME, ".codex", "sessions")
        for root, _, fs in os.walk(base):
            for f in fs:
                fp = os.path.join(root, f)
                try:
                    if os.path.getmtime(fp) >= t0 - 5:
                        with open(fp, errors="replace") as fh:
                            head = fh.read(20000)
                        if any(w in head for w in works):
                            out.append((fp, os.path.getsize(fp)))
                except OSError:
                    pass
    return out

# ---------- 各方式的执行 ----------
def cmd_for(mode, prompt):
    if mode == "claude":
        return [CLAUDE, "-p", prompt, "--model", "sonnet", "--permission-mode", "acceptEdits",
                "--allowedTools", "Read", "Glob", "Grep", "Edit", "Write", "Bash(python3:*)", "Bash(ls:*)", "Bash(wc:*)"]
    if mode == "codex":
        # 固定模型与推理档（与本机日常派活一致）
        return ["codex", "exec", "--skip-git-repo-check", "-s", "workspace-write", "-m", "gpt-6.2-sol",
                "-c", 'model_reasoning_effort="medium"', prompt]
    return None


def ollama(model, prompt, num_ctx):
    opts = {"num_ctx": num_ctx, "temperature": 0}
    if os.environ.get("BENCH_NUM_GPU") not in (None, ""):  # 虚拟机的半虚拟化 GPU 只有约 6 token/s，改用 CPU
        opts["num_gpu"] = int(os.environ["BENCH_NUM_GPU"])
    body = json.dumps({"model": model, "prompt": prompt, "stream": False, "options": opts}).encode()
    req = urllib.request.Request("http://127.0.0.1:11434/api/generate", body, {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=int(os.environ.get("BENCH_HTTP_TIMEOUT", "3600"))) as r:
        j = json.load(r)
    return j.get("response", ""), {k: j.get(k) for k in ("prompt_eval_count", "eval_count", "total_duration")}


def run_local(model, task, work):
    stats = []
    if task == "T1":
        lines = []
        for f in sorted(os.listdir(os.path.join(work, "docs"))):
            text = open(os.path.join(work, "docs", f), errors="replace").read()[:24000]
            out, st = ollama(model, f"下面是 Python 标准库文档 {f}。用一句中文说明这个模块是做什么的，只输出这一句。\n\n{text}", 8192)
            lines.append(f"- {f}：{out.strip()}"); stats.append(st)
        out, st = ollama(model, "下面是 50 个 Python 模块的一句话说明。写一段 150 字左右的中文总结，概括它们可以分成哪几类。\n\n" + "\n".join(lines), 8192)
        stats.append(st)
        open(os.path.join(work, "summary.md"), "w").write("\n".join(lines) + "\n\n## 总结\n\n" + out)
    elif task == "T3":
        prompt = open(os.path.join(work, "PROMPT.txt")).read().split("\n", 1)[1]
        text = open(os.path.join(work, "long.txt")).read()
        out, st = ollama(model, "只根据下面的材料回答问题，每题一两句中文。\n\n材料：\n" + text + "\n\n问题：\n" + prompt, 32768)
        stats.append(st)
        open(os.path.join(work, "answers.md"), "w").write(out)
    else:
        raise SystemExit("本地模型不做 T2（改代码需要 Agent 能力）")
    return stats


# ---------- 主流程 ----------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", required=True, choices=["claude", "codex", "local3b", "local7b", "idle"])
    ap.add_argument("--task", required=True, choices=["T1", "T2", "T3"])
    ap.add_argument("--rep", type=int, default=1)
    ap.add_argument("--label", default="")
    ap.add_argument("--idle-seconds", type=int, default=300)
    ap.add_argument("--power", action="store_true")
    ap.add_argument("--parallel", type=int, default=1, help="云端方式同时开几个 Agent，各用一份独立工作目录")
    a = ap.parse_args()

    rid = f"{datetime.now():%Y%m%d-%H%M%S}_{a.mode}_{a.task}_r{a.rep}" + (f"_x{a.parallel}" if a.parallel > 1 else "")
    rdir = os.path.join(BENCH, "runs", rid); work = os.path.join(rdir, "work")
    shutil.copytree(os.path.join(BENCH, "tasks", a.task), work)
    print(f"[{rid}] 开始", flush=True)

    # 前快照
    dirs0 = {k: du(os.path.join(HOME, k)) for k in (".claude", ".codex")}
    d0, v0 = S.disk(), S.vm()
    p0 = S.procs()
    net0 = nettop()

    # 轮询线程：记录进程写入、内存、网络的最后值与峰值
    seen = {}   # pid -> (start, cat, base_w, last_w, comm)
    for pid, (st, comm, cat, w, r, fp) in p0.items():
        seen[pid] = [st, cat, w, w, comm]
    netseen = dict((k, [v[0], v[1], v[0], v[1]]) for k, v in net0.items())  # base_in, base_out, last_in, last_out
    peak = {"min_mem_free_pct": 100, "max_swap_mb": 0, "max_cat_fp": {}}
    stop = threading.Event()
    BOOT = bootdisk()
    tree = Tree(name_match="ollama" if a.mode.startswith("local") else None)
    tree_mem = [set()]

    def tree_poll():
        while not stop.is_set():
            try:
                tree_mem[0] = tree.update()
            except Exception as e:
                print("进程树轮询出错", e, flush=True)
            stop.wait(0.5)

    def poll():
        while not stop.is_set():
            try:
                p = S.procs()
                fpcat = {}
                for pid, (st, comm, cat, w, r, fp) in p.items():
                    if pid in seen and seen[pid][0] == st:
                        seen[pid][3] = w
                    else:
                        seen[pid] = [st, cat, 0, w, comm]
                    fpcat[cat] = fpcat.get(cat, 0) + fp
                for c, v in fpcat.items():
                    peak["max_cat_fp"][c] = max(peak["max_cat_fp"].get(c, 0), v)
                rss = 0
                for line in S.run(["ps", "-axo", "rss=,comm="]).splitlines():
                    parts = line.strip().split(None, 1)
                    if len(parts) == 2 and ("ollama" in parts[1].lower() or "llama" in parts[1].lower()):
                        rss += int(parts[0]) * 1024
                peak["max_local_rss"] = max(peak.get("max_local_rss", 0), rss)
                v = S.vm()
                if v.get("mem_free_pct") is not None:
                    peak["min_mem_free_pct"] = min(peak["min_mem_free_pct"], v["mem_free_pct"])
                peak["max_swap_mb"] = max(peak["max_swap_mb"], v.get("swap_used_mb", 0))
                tree.update_net(tree_mem[0])
                for k, (i, o) in nettop().items():
                    if k in netseen:
                        netseen[k][2], netseen[k][3] = i, o
                    else:
                        netseen[k] = [0, 0, i, o]
            except Exception as e:
                print("轮询出错", e, flush=True)
            stop.wait(2)

    if a.mode.startswith("local"):
        tree_mem[0] = tree.update()
    th = threading.Thread(target=poll, daemon=True); th.start()
    th2 = threading.Thread(target=tree_poll, daemon=True); th2.start()

    power = None
    if a.power:
        pf = os.path.join(rdir, "powermetrics.txt")
        power = subprocess.Popen(["sudo", "-n", "powermetrics", "--samplers", "cpu_power,gpu_power,ane_power,thermal",
                                  "-i", "1000", "-o", pf], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    t0 = time.time(); rc = None; local_stats = None
    prompt = open(os.path.join(work, "PROMPT.txt")).read() if os.path.exists(os.path.join(work, "PROMPT.txt")) else ""
    log = open(os.path.join(rdir, "agent_output.txt"), "w")
    try:
        if a.mode == "idle":
            time.sleep(a.idle_seconds); rc = 0
        elif a.mode in ("local3b", "local7b"):
            local_stats = run_local("qwen2.5:3b" if a.mode == "local3b" else "qwen2.5:7b", a.task, work); rc = 0
        else:
            env = dict(os.environ)
            for k in list(env):  # 不把本会话的 Claude Code 身份传给被测进程
                if k.startswith(("CLAUDE_CODE_", "CLAUDECODE")):
                    env.pop(k)
            works = [work] + [shutil.copytree(work, work + f"_{i}") for i in range(2, a.parallel + 1)]
            procs_ = []
            for w in works:
                procs_.append(subprocess.Popen(cmd_for(a.mode, prompt), cwd=w, stdout=log, stderr=subprocess.STDOUT, env=env))
                tree.roots.add(procs_[-1].pid)
            rcs = [pp.wait(timeout=3600) for pp in procs_]
            rc = rcs[0] if len(rcs) == 1 else rcs
    except subprocess.TimeoutExpired:
        rc = "timeout"
    except Exception as e:
        rc = f"error: {e!r}"
    dt = time.time() - t0
    time.sleep(3)  # 让最后的写入落到计数里
    try:
        tree_mem[0] = tree.update(); tree.update_net(tree_mem[0] | set(tree.net))
    except Exception:
        pass
    stop.set(); th.join(10); th2.join(10)
    if power:
        power.send_signal(signal.SIGINT)
        try:
            power.wait(10)
        except subprocess.TimeoutExpired:  # 虚拟机里 powermetrics 不响应 SIGINT（B 试跑实测）
            power.kill(); power.wait(10)

    # 后快照
    d1, v1 = S.disk(), S.vm()
    dirs1 = {k: du(os.path.join(HOME, k)) for k in (".claude", ".codex")}
    disk_w = (d1.get(BOOT, {}).get("Bytes (Write)") or 0) - (d0.get(BOOT, {}).get("Bytes (Write)") or 0)
    disk_r = (d1.get(BOOT, {}).get("Bytes (Read)") or 0) - (d0.get(BOOT, {}).get("Bytes (Read)") or 0)
    all_works = sorted(os.path.join(rdir, x) for x in os.listdir(rdir) if x.startswith("work"))
    sess = session_files(a.mode, all_works, t0)
    swapout = (v1.get("Swapouts", 0) - v0.get("Swapouts", 0)) * v1.get("page_size", 16384)
    catw = {}
    for pid, (st, cat, base, last, comm) in seen.items():
        catw[cat] = catw.get(cat, 0) + max(0, last - base)
    net = {}
    for k, (bi, bo, li, lo) in netseen.items():
        name = k.rsplit(".", 1)[0].lower()
        key = next((n for n in NET_NAMES if n in name), name)
        n = net.setdefault(key, [0, 0]); n[0] += max(0, li - bi); n[1] += max(0, lo - bo)

    card = {"run": rid, "mode": a.mode, "task": a.task, "rep": a.rep, "label": a.label,
            "start": datetime.fromtimestamp(t0).isoformat(timespec="seconds"), "seconds": round(dt, 1), "exit": rc,
            "disk0_write": disk_w, "disk0_read": disk_r, "swapout": swapout,
            "cat_write": catw, "net": net, "dir_growth": {k: dirs1[k] - dirs0[k] for k in dirs0},
            "min_mem_free_pct": peak["min_mem_free_pct"], "max_swap_mb": peak["max_swap_mb"],
            "peak_footprint": peak["max_cat_fp"], "max_local_rss": peak.get("max_local_rss", 0), "parallel": a.parallel, "local_stats": local_stats,
            "num_gpu_env": os.environ.get("BENCH_NUM_GPU"),
            "outputs": sorted(f for f in os.listdir(work) if f.endswith(".md")),
            "boot_disk": BOOT, "disk_names": sorted(d1), "swapouts_pages": v1.get("Swapouts", 0) - v0.get("Swapouts", 0),
            "swap_used_mb_before": v0.get("swap_used_mb"), "swap_used_mb_after": v1.get("swap_used_mb"),
            "session_files": [{"path": p_.replace(HOME, "~"), "bytes": b} for p_, b in sess],
            "session_bytes": sum(b for _, b in sess), "accounting": "v2-tree"}
    card.update(tree.result())
    json.dump(card, open(os.path.join(rdir, "card.json"), "w"), ensure_ascii=False, indent=1)
    mb = lambda b: f"{b/1e6:,.0f} MB" if abs(b) >= 1e6 else f"{b/1e3:,.0f} KB"
    print(f"[{rid}] 完成 {dt:.0f}s 退出码 {rc}")
    print(f"  内置盘写入 {mb(disk_w)}（其中换出 {mb(swapout)}），读取 {mb(disk_r)}")
    print(f"  进程树（{card['tree_procs_seen']} 个进程）写入 {mb(card['tree_write'])}，读取 {mb(card['tree_read'])}，"
          f"收/发 {mb(card['tree_net_in'])}/{mb(card['tree_net_out'])}，内存峰值 {card['tree_peak_footprint']/1e9:.2f} GB，会话记录 {mb(card['session_bytes'])}")
    print(f"  被测类进程写入：" + "，".join(f"{c} {mb(catw.get(c, 0))}" for c in CATS))
    print(f"  网络（收/发）：" + "，".join(f"{k} {mb(v[0])}/{mb(v[1])}" for k, v in net.items() if v[0] or v[1]))
    print(f"  会话目录增量：" + "，".join(f"{k} {mb(v)}" for k, v in card["dir_growth"].items()))
    print(f"  内存空闲最低 {peak['min_mem_free_pct']}%，swap 峰值 {peak['max_swap_mb']/1024:.1f} GB，本地模型常驻内存峰值 {peak.get('max_local_rss', 0)/1e9:.1f} GB")


if __name__ == "__main__":
    main()
