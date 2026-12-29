# GPU 显存直采与分阶段排程编排器（VramOrchestrator）

> 原生 NVML 亚毫秒级显存采集、OOM 共存守卫与 FFD 分阶段模型排程工具。

[![CI](https://github.com/3090568928-hub/VramOrchestrator/actions/workflows/ci.yml/badge.svg)](https://github.com/3090568928-hub/VramOrchestrator/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-475569)](LICENSE)

## 核心能力

- **原生 NVML `ctypes` 亚毫秒直采**：直接调用 Windows `nvml.dll` / Linux `libnvidia-ml.so.1`（`nvmlDeviceGetMemoryInfo_v2` + `_v3`）；RTX 3080 实测平均 `0.311 ms`，较 `nvidia-smi.exe` 子进程（`~43.7 ms`）快 `140.5x`。
- **WDDM 补充与平滑降级**：Windows 下可选只读采集 PDH 补充每进程显存；无 NVML 时自动回退只读 `nvidia-smi` 子进程。
- **OOM 共存守卫（`guard-check`）**：按 `Free - Reserve = Allocatable MiB` 预算模型实时判定 `ALLOW` / `TIGHT` / `EVICT_REQUIRED` / `RESERVE_BREACH` / `OOM_CONFLICT`，冲突时返回退出码 `2`。
- **FFD 分阶段排程与矩阵报告**：基于优先级的 First-Fit-Decreasing 排程（`plan`），生成两两兼容性矩阵（`matrix`）与离线深蓝灰 HTML 报告（`report`）。

## 快速开始

零第三方依赖（纯 Python 3.10+ 标准库 + `ctypes`）：

```bash
# 实时显存快照与进程分类（严格只读）
python -B vram_orch.py status --json

# OOM 防爆守卫门禁（0 安全，2 冲突，1 参数错误）
python -B vram_orch.py guard-check \
  --want birefnet,sensevoice_small --profiles model_profiles.example.json --json

# 为冲突工作负载生成 FFD 分阶段排程
python -B vram_orch.py plan \
  --want flux_fp8,qwen_asr_1.7b,qwen_vl_2b --profiles model_profiles.example.json --json

# 生成离线兼容矩阵报告与直采基准测试
python -B vram_orch.py report --html state/vram-report.html --json-out state/vram-report.json \
  --profiles model_profiles.example.json
python -B vram_orch.py bench --rounds 20 --json
```

复制 `model_profiles.example.json` 为 `model_profiles.json`（已 git-ignore）即可自定义本地模型显存预算。

## 设计原则与安全边界

- **严格只读**：绝不终止任何进程，不修改驱动状态或抢占 GPU 显存。
- **零物理卡离线单测**：内置内存 ABI Mock（`FakeNvmlDll`），CI 与本地单测在无 GPU 环境下完整执行。
- **零外部依赖与离线报告**：HTML 报告无外部 CDN 与远程字体，并内置隐私正则门禁测试。

---

<details>
<summary>English Documentation</summary>

# VramOrchestrator

**Repository:** <https://github.com/3090568928-hub/VramOrchestrator>

A zero-dependency, strictly read-only GPU VRAM telemetry probe, OOM coexistence guard, and First-Fit-Decreasing (FFD) staged model scheduler using direct native NVML `ctypes` bindings.

## Architecture & FFD Scheduling Flow

```mermaid
flowchart LR
    A["GPU Telemetry Probe\nDirect NVML ctypes\nnvml.dll / libnvidia-ml.so.1"] --> B{"NVML Available?"}
    B -- "Yes (~0.3 ms)" --> C["WDDM PDH Enrichment\n(Optional, Windows read-only)"]
    B -- "No" --> D["nvidia-smi Fallback\n(Read-only subprocess)"]
    C --> E["Budget Snapshot\nFree - Reserve = Allocatable MiB"]
    D --> E
    E --> F["build_vram_plan\nALLOW / TIGHT / EVICT_REQUIRED\nRESERVE_BREACH / OOM_CONFLICT"]
    F --> G["FFD Staged Scheduler\nPriority-aware phase packing"]
    F --> H["Pairwise NxN Matrix\n& Offline Slate-Blue HTML"]
```

## Benchmark (RTX 3080 10GB)

| Probe Backend | Avg Latency | Relative Speed | Notes |
| :--- | :---: | :---: | :--- |
| **`nvidia-smi.exe` subprocess** | ~43.7 ms | 1.0x | Process spawn + text parsing overhead |
| **Native NVML (`ctypes`)** | **0.311 ms** | **140.5x faster** | Direct driver ABI (`nvmlDeviceGetMemoryInfo_v2` + `_v3`) |

> All unit tests and CI checks run 100% offline with an in-memory ABI mock (`FakeNvmlDll`) requiring zero physical GPU.

## Quick Start

```bash
# Version & help (0 GPU required)
python -B vram_orch.py --version
python -B vram_orch.py --help

# Live GPU snapshot & classified processes (read-only)
python -B vram_orch.py status --json

# OOM guard gate (exit 0 safe, exit 2 conflict, exit 1 invalid input)
python -B vram_orch.py guard-check --want birefnet,sensevoice_small --profiles model_profiles.example.json --json

# Staged FFD schedule for conflicting workloads
python -B vram_orch.py plan --want flux_fp8,qwen_asr_1.7b,qwen_vl_2b --profiles model_profiles.example.json --json

# Pairwise compatibility matrix & offline HTML report
python -B vram_orch.py matrix --profiles model_profiles.example.json --json
python -B vram_orch.py report --html state/vram-report.html --json-out state/vram-report.json --profiles model_profiles.example.json

# Direct NVML vs nvidia-smi benchmark
python -B vram_orch.py bench --rounds 20 --json
```

Copy `model_profiles.example.json` to `model_profiles.json` (git-ignored) to customize your own local model VRAM budgets.

## Testing

```bash
python -B -m compileall -q vram_orch.py tests
python -B -m unittest discover -s tests -v
```

`tests/test_privacy.py` scans the repository using generic structural patterns (Windows default hostnames, RFC1918 IPv4 literals, concrete user-profile paths, non-example emails) and supports runtime extensions via `VRAMORCH_PRIVACY_DENYLIST` or a git-ignored `.privacy-denylist` file.

## License

[MIT](LICENSE)

</details>
