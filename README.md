# home-ai-bench-runner

私有。家用 AI 硬件代价测评的 B 路线：在 GitHub Actions macOS 虚拟机上测本地模型（qwen2.5 3B/7B）做同一任务时的写盘、换页、内存峰值与用时。

- 语料：Python 3.14 官方文档的公开文本（`bench/tasks/T1` 为 50 篇标准库文档，`T3` 为语言参考三章）。
- 不含任何个人数据；所有测量只读。
- 运行：Actions → local-model-bench → Run workflow。
