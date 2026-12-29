# VramOrchestrator

[![CI](https://github.com/3090568928-hub/VramOrchestrator/actions/workflows/ci.yml/badge.svg)](https://github.com/3090568928-hub/VramOrchestrator/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.10%2B-blue)
![Dependencies](https://img.shields.io/badge/deps-stdlib%20%2B%20ctypes-34d399)
![License](https://img.shields.io/badge/license-MIT-slate)

**Repository:** <https://github.com/3090568928-hub/VramOrchestrator>

零第三方依赖（纯 Python 标准库 + 原生 `ctypes`）、严格只读的跨平台（Windows `nvml.dll` / Linux `libnvidia-ml.so.1`）GPU 显存直采、防爆 OOM 守卫与 FFD 分阶段排程编排器。

A zero-dependency, strictly read-only GPU VRAM telemetry probe, OOM coexistence guard, and First-Fit-Decreasing (FFD) staged model scheduler using direct native NVML `ctypes` bindings.

---

## Architecture & FFD Scheduling Flow / 显存编排与 FFD 分阶段排程流程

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

---

## Benchmark / 实测基准（RTX 3080 10GB）

| Probe Backend | Avg Latency | Relative Speed | Notes |
| :--- | :---: | :---: | :--- |
| **`nvidia-smi.exe` subprocess** | ~43.7 ms | 1.0x | Process spawn + text parsing overhead |
| **Native NVML (`ctypes`)** | **0.311 ms** | **140.5x faster** | Direct driver ABI (`nvmlDeviceGetMemoryInfo_v2` + `_v3`) |

> All unit tests and CI checks run 100% offline with an in-memory ABI mock (`FakeNvmlDll`) requiring zero physical GPU.

---

## Quick Start / 快速开始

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

---

## Testing / 离线无卡测试

```bash
python -B -m compileall -q vram_orch.py tests
python -B -m unittest discover -s tests -v
```

`tests/test_privacy.py` scans the repository using generic structural patterns (Windows default hostnames, RFC1918 IPv4 literals, concrete user-profile paths, non-example emails) and supports runtime extensions via `VRAMORCH_PRIVACY_DENYLIST` or a git-ignored `.privacy-denylist` file.

---

## License

[MIT](LICENSE)
