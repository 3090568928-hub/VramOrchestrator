# GPU 显存直采与分阶段排程编排器（VramOrchestrator）

> 原生 NVML 亚毫秒级显存采集、OOM 共存守卫与优先级 FFD 分阶段模型排程工具。

[![CI](https://github.com/3090568928-hub/VramOrchestrator/actions/workflows/ci.yml/badge.svg)](https://github.com/3090568928-hub/VramOrchestrator/actions/workflows/ci.yml)
[![Release](https://img.shields.io/badge/release-v1.0.0-38bdf8)](CHANGELOG.md)
[![Deps](https://img.shields.io/badge/deps-Python%203.10%2B%20stdlib%20%2B%20ctypes-475569)](#安装与依赖)
[![License: MIT](https://img.shields.io/badge/license-MIT-475569)](LICENSE)

## 项目定位与核心价值

本地并行调度多个 AI 模型（图像生成、抠图、语音识别、视觉理解）时，频繁启动 `nvidia-smi.exe` 子进程存在约 `43 ms` 的进程开销，且 Windows WDDM 驱动模式下难以通过单一接口准确获取每进程专用显存。

`VramOrchestrator` 基于纯 Python 3.10+ 标准库与原生 `ctypes` 直接调用驱动 ABI（Windows `nvml.dll` / Linux `libnvidia-ml.so.1`），实现亚毫秒级显存直采、只读 OOM 守卫与 First-Fit-Decreasing（FFD）分阶段排程，零第三方依赖、严格只读且可在无物理 GPU 的 CI 环境全量离线单测。

## 目录导航

- [架构与排程流程图](#架构与排程流程图)
- [核心功能与实测基准](#核心功能与实测基准)
- [安装与依赖](#安装与依赖)
- [完整 CLI 参考与实战示例](#完整-cli-参考与实战示例)
- [核心结构与 API 概览](#核心结构与-api-概览)
- [设计原则与安全边界](#设计原则与安全边界)
- [目录结构与离线单测](#目录结构与离线单测)
- [常见问题排障](#常见问题排障)
- [English Documentation](#english-documentation)

## 架构与排程流程图

```mermaid
flowchart LR
    DRV["NVML 原生驱动 ABI (nvml.dll / libnvidia-ml.so.1)"] --> CHK{"NVML 可用?"}
    CHK -->|"是 (~0.31 ms)"| PDH["WDDM PDH 只读补充 (可选, Windows)"]
    CHK -->|"否"| SMI["nvidia-smi 只读回退"]
    PDH --> SNAP["collect_gpu_snapshot (Free - Reserve = 可分配 MiB)"]
    SMI --> SNAP
    SNAP --> PLAN["build_vram_plan (ALLOW / TIGHT / EVICT_REQUIRED / OOM)"]
    PLAN --> FFD["优先级 FFD 分阶段排程"]
    PLAN --> MAT["NxN 兼容性矩阵 & 离线深蓝灰 HTML 报告"]
```

## 核心功能与实测基准

### 直采性能对比（RTX 3080 10GB 基准）

| 采集后端 | 平均耗时 | 相对速度 | 说明 |
| :--- | :---: | :---: | :--- |
| **`nvidia-smi.exe` 子进程** | `~43.7 ms` | `1.0x` | 受进程拉起与文本解析开销限制 |
| **原生 NVML（`ctypes`）** | **`0.311 ms`** | **`140.5x`** | 直调驱动 ABI（`nvmlDeviceGetMemoryInfo_v2` / `_v3`） |

### 子命令能力矩阵

| 子命令 | 核心作用 | 退出码语义 |
| :--- | :--- | :--- |
| **`status`** | 读取实时显存总量、已用/剩余、利用率、温度与分类后进程列表 | `0` 成功，`1` 异常 |
| **`guard-check`** | OOM 共存门禁判定（`ALLOW` / `TIGHT` / `EVICT_REQUIRED` / `RESERVE_BREACH` / `OOM_CONFLICT`） | `0` 安全，`2` 冲突，`1` 参数错误 |
| **`plan`** | 基于 `--want` 与可选 `--active` 生成分阶段 FFD 排程与驱逐建议 | `0` 成功 |
| **`matrix`** | 输出配置文件中全部模型两两共存兼容性矩阵 | `0` 成功 |
| **`bench`** | 实测原生 NVML 直采对比 `nvidia-smi` 子进程延迟分布 | `0` 成功 |
| **`report`** | 生成离线深蓝灰 HTML 报表与 JSON 数据（可选附带基准条带 `--with-bench`） | `0` 成功 |

## 安装与依赖

零第三方包依赖，仅需 Python 3.10+ 标准库与系统 `ctypes`：

```bash
git clone https://github.com/3090568928-hub/VramOrchestrator.git
cd VramOrchestrator
python -B vram_orch.py --version
```

复制 `model_profiles.example.json` 为 `model_profiles.json`（已被 `.gitignore` 排除）即可配置本地模型显存预算。

## 完整 CLI 参考与实战示例

### 参数速查表

| 子命令 | 必填参数 | 可选参数与默认值 |
| :--- | :--- | :--- |
| **`status`** | 无 | `--gpu`（默认 `0`）、`--reserve-mib`、`--profiles`、`--no-wddm-pdh`、`--json` |
| **`plan`** | `--want <k1,k2>` | `--active`（默认 `""`）、`--gpu`（`0`）、`--reserve-mib`、`--profiles`、`--no-wddm-pdh`、`--json` |
| **`guard-check`** | `--want <k1,k2>` | `--active`（默认 `""`）、`--gpu`（`0`）、`--reserve-mib`、`--profiles`、`--no-wddm-pdh`、`--json` |
| **`matrix`** | 无 | `--gpu`（`0`）、`--reserve-mib`、`--profiles`、`--json` |
| **`bench`** | 无 | `--rounds`（默认 `20`）、`--smi-rounds`（默认 `3`）、`--gpu`（`0`）、`--json` |
| **`report`** | 无 | `--html`（默认 `state/vram-report.html`）、`--json-out`（默认 `state/vram-report.json`）、`--want`、`--with-bench`、`--bench-rounds`（`20`）、`--gpu`（`0`）、`--reserve-mib`、`--profiles`、`--no-wddm-pdh`、`--json` |

### 实战命令示例

```bash
# 1. 只读查看 0 号 GPU 显存快照与分类进程
python -B vram_orch.py status --gpu 0 --json

# 2. OOM 防爆门禁（安全返回 0，冲突返回 2）
python -B vram_orch.py guard-check --want birefnet,sensevoice_small \
  --profiles ./model_profiles.example.json --json

# 3. 对冲突模型组合生成分阶段 FFD 排程（声明当前已加载模型）
python -B vram_orch.py plan --want flux_fp8,qwen_asr_1.7b,qwen_vl_2b \
  --active sensevoice_small --profiles ./model_profiles.example.json --json

# 4. 生成两两共存兼容性矩阵与离线 HTML 报告（附带直采基准）
python -B vram_orch.py matrix --profiles ./model_profiles.example.json --json
python -B vram_orch.py report --profiles ./model_profiles.example.json \
  --with-bench --html ./state/vram-report.html --json-out ./state/vram-report.json

# 5. 运行原生 NVML vs nvidia-smi 延迟对标基准
python -B vram_orch.py bench --rounds 20 --smi-rounds 3 --json
```

## 核心结构与 API 概览

- **驱动与数据结构**：`NvmlMemory`、`NvmlMemoryV2`、`NvmlUtilization`、`NvmlProcessInfoV1`、`NvmlProcessInfoV2`、`NvmlError`、`Win32ProcessResolver`、`NvmlDirectDriver`、`ModelProfile`。
- **核心函数**：`locate_nvml_dll`、`query_wddm_pdh_dedicated_bytes`、`sample_via_nvidia_smi`、`collect_gpu_snapshot`、`load_model_profiles`、`build_vram_plan`、`build_compatibility_matrix`、`run_benchmark`、`render_html_report`。

## 设计原则与安全边界

- **严格只读**：绝不终止任何进程，不修改驱动设置，也不主动分配或抢占 GPU 显存。
- **优雅降级**：非 NVIDIA 或缺少 NVML 动态库时可回退至只读 `nvidia-smi` 子进程；Windows 上可通过 `--no-wddm-pdh` 关闭 PDH 补充采样。
- **离线报告与隐私门禁**：HTML 报告采用深蓝灰配色，零外部 CDN 与远程字体，输出经 `sanitize_text` / `sanitize_path` 脱敏；`tests/test_privacy.py` 支持 `VRAMORCH_PRIVACY_DENYLIST` 与 `.privacy-denylist` 扩展。

## 目录结构与离线单测

```text
VramOrchestrator/
├── .github/workflows/ci.yml     # Windows + Linux 无卡离线 CI
├── tests/
│   ├── __init__.py
│   ├── test_vram_orch.py        # 基于内存 ABI Mock 的全量离线单测
│   └── test_privacy.py          # 结构化隐私正则门禁
├── CHANGELOG.md
├── LICENSE                      # MIT
├── model_profiles.example.json  # 通用开源模型显存配置示例
├── pyproject.toml
├── README.md
└── vram_orch.py                 # 单文件引擎与 CLI（2,739 行）
```

运行字节编译与无 GPU 离线单测：

```bash
python -B -m compileall -q vram_orch.py tests
python -B -m unittest discover -s tests -v
```

## 常见问题排障

| 现象 | 常见原因 | 处理方式 |
| :--- | :--- | :--- |
| 报错找不到 `nvml.dll` / `libnvidia-ml.so.1` | 无 NVIDIA 驱动或未在系统路径 | 确认已安装显卡驱动；自动回退 `nvidia-smi` 或仅跑离线单测 |
| `guard-check` 返回退出码 `2` | 所选模型叠加后触及保留显存或 OOM | 改用 `plan` 获取分阶段排程，或调整 `--reserve-mib` |
| Windows 下每进程显存显示为 `N/A` | WDDM 驱动模型限制了 NVML 进程明细 | 保持默认启用 WDDM PDH 补充（勿加 `--no-wddm-pdh`） |
| 报模型键不存在 | 未传入自定义配置文件 | 使用 `--profiles ./model_profiles.example.json` 或本地 `model_profiles.json` |
| 多卡主机想指定其他卡 | 默认探测 `0` 号卡 | 传入 `--gpu <索引>` |

## 开源协议

基于 [MIT License](LICENSE) 开源。

---

<details>
<summary>English Documentation</summary>

# VramOrchestrator (v1.0.0)

**Repository:** <https://github.com/3090568928-hub/VramOrchestrator>

Zero-dependency, strictly read-only GPU VRAM telemetry probe, OOM coexistence guard, and priority-aware FFD staged scheduler built directly on native NVML `ctypes` bindings (`nvml.dll` / `libnvidia-ml.so.1`).

## Highlights

- **Sub-Millisecond Native NVML Sampling**: Measured `0.311 ms` avg on RTX 3080 vs `~43.7 ms` for `nvidia-smi.exe` (`140.5×` faster), with automatic read-only `nvidia-smi` fallback and optional Windows WDDM PDH per-process enrichment.
- **OOM Guard (`guard-check`)**: Evaluates `ALLOW` / `TIGHT` / `EVICT_REQUIRED` / `RESERVE_BREACH` / `OOM_CONFLICT` against `Free - Reserve` budget (exit `0` safe, `2` conflict).
- **FFD Staged Scheduling & Matrix (`plan` / `matrix` / `report`)**: Packs conflicting workloads across phases and outputs self-contained dark slate-blue offline HTML reports.
- **Hardware-Free CI**: All unit tests run offline using an in-memory ABI mock (`FakeNvmlDll`).

## Quick Start & Tests

```bash
python -B vram_orch.py status --json
python -B vram_orch.py guard-check --want birefnet,sensevoice_small --profiles ./model_profiles.example.json --json
python -B vram_orch.py plan --want flux_fp8,qwen_asr_1.7b,qwen_vl_2b --profiles ./model_profiles.example.json --json
python -B vram_orch.py bench --rounds 20 --json

python -B -m unittest discover -s tests -v
```

## License

[MIT](LICENSE)

</details>
