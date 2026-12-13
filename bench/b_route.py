#!/usr/bin/env python3
"""B 路线：在 GitHub Actions 的 macOS 虚拟机上按给定顺序跑本地模型组。
用法：python3 b_route.py [--power] [--gap 60] RUN [RUN ...]，RUN 形如 local3b:T3:1 或 idle:T1:1:120
每次运行前卸载已加载的模型（keep_alive=0），保证每次都包含从磁盘加载权重这一步。"""
import argparse, json, os, subprocess, sys, time, urllib.request
from datetime import datetime

BENCH = os.path.dirname(os.path.abspath(__file__))


def unload():
    for m in ("qwen2.5:3b", "qwen2.5:7b"):
        try:
            body = json.dumps({"model": m, "keep_alive": 0}).encode()
            urllib.request.urlopen(urllib.request.Request("http://127.0.0.1:11434/api/generate", body,
                                                          {"Content-Type": "application/json"}), timeout=120).read()
        except Exception as e:
            print("卸载", m, e, flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--power", action="store_true")
    ap.add_argument("--gap", type=int, default=60)
    ap.add_argument("runs", nargs="+")
    a = ap.parse_args()
    for i, spec in enumerate(a.runs, 1):
        p = spec.split(":")
        mode, task, rep = p[0], p[1], p[2]
        extra = ["--idle-seconds", p[3]] if mode == "idle" and len(p) > 3 else []
        unload(); time.sleep(a.gap)
        print(f"\n===== {i}/{len(a.runs)} {spec} {datetime.now():%H:%M:%S} =====", flush=True)
        subprocess.run([sys.executable, os.path.join(BENCH, "run.py"), "--mode", mode, "--task", task, "--rep", rep,
                        "--label", "B-actions"] + (["--power"] if a.power else []) + extra)
        subprocess.run(["ollama", "ps"])


if __name__ == "__main__":
    main()
