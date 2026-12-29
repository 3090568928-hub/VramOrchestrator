#!/usr/bin/env python3
"""Offline unit test suite for vram_orch.py (>= 16 tests, pure stdlib + mocks)."""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import ctypes
import io
import json
import os
import re
import subprocess
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import vram_orch as vo


class FakeNvmlDll:
    """In-memory ctypes-compatible NVML DLL mock supporting v1/v2/v3 ABI modes."""

    def __init__(
        self,
        *,
        gpu_name: str = "NVIDIA GeForce RTX 3080",
        driver_version: str = "621.47",
        total_mib: int = 10240,
        active_used_mib: int = 1016,
        reserved_mib: int = 189,
        temp_c: int = 33,
        power_mw: int = 32500,
        power_limit_mw: int = 370000,
        gpu_util: int = 2,
        mem_util: int = 4,
        compute_procs: Sequence[tuple[int, int]] = (),
        graphics_procs: Sequence[tuple[int, int]] = (),
        export_mem_v2: bool = True,
        proc_api_mode: str = "v3",  # "v3" | "v2" | "v1"
        init_rc: int = vo.NVML_SUCCESS,
        force_insufficient_once: bool = False,
    ) -> None:
        self.gpu_name = gpu_name.encode("utf-8")
        self.driver_version = driver_version.encode("utf-8")
        self.total_b = total_mib * vo.MIB
        self.active_used_b = active_used_mib * vo.MIB
        self.reserved_b = reserved_mib * vo.MIB
        self.free_b = max(0, self.total_b - self.active_used_b - self.reserved_b)
        self.temp_c = temp_c
        self.power_mw = power_mw
        self.power_limit_mw = power_limit_mw
        self.gpu_util = gpu_util
        self.mem_util = mem_util
        self.compute_procs = list(compute_procs)
        self.graphics_procs = list(graphics_procs)
        self.init_rc = init_rc
        self.force_insufficient_once = force_insufficient_once
        self._insufficient_triggered: set[str] = set()

        self.init_calls = 0
        self.shutdown_calls = 0

        if export_mem_v2:
            self.nvmlDeviceGetMemoryInfo_v2 = self._get_mem_v2

        if proc_api_mode == "v3":
            self.nvmlDeviceGetComputeRunningProcesses_v3 = self._make_proc_fn(
                "compute_v3", self.compute_procs
            )
            self.nvmlDeviceGetGraphicsRunningProcesses_v3 = self._make_proc_fn(
                "graphics_v3", self.graphics_procs
            )
        elif proc_api_mode == "v2":
            self.nvmlDeviceGetComputeRunningProcesses_v2 = self._make_proc_fn(
                "compute_v2", self.compute_procs
            )
            self.nvmlDeviceGetGraphicsRunningProcesses_v2 = self._make_proc_fn(
                "graphics_v2", self.graphics_procs
            )
        elif proc_api_mode == "v1":
            self.nvmlDeviceGetComputeRunningProcesses = self._make_proc_fn(
                "compute_v1", self.compute_procs
            )
            self.nvmlDeviceGetGraphicsRunningProcesses = self._make_proc_fn(
                "graphics_v1", self.graphics_procs
            )

    def nvmlInit_v2(self) -> int:
        self.init_calls += 1
        return self.init_rc

    def nvmlShutdown(self) -> int:
        self.shutdown_calls += 1
        return vo.NVML_SUCCESS

    def nvmlSystemGetDriverVersion(self, buf: Any, length: Any) -> int:
        n = min(len(self.driver_version), int(length.value) - 1)
        buf.value = self.driver_version[:n]
        return vo.NVML_SUCCESS

    def nvmlDeviceGetHandleByIndex_v2(self, idx: Any, handle_ref: Any) -> int:
        if int(idx.value) != 0:
            return vo.NVML_ERROR_INVALID_ARGUMENT
        handle_ref._obj.value = 0x12345678
        return vo.NVML_SUCCESS

    def nvmlDeviceGetName(self, handle: Any, buf: Any, length: Any) -> int:
        n = min(len(self.gpu_name), int(length.value) - 1)
        buf.value = self.gpu_name[:n]
        return vo.NVML_SUCCESS

    def nvmlDeviceGetMemoryInfo(self, handle: Any, mem_ref: Any) -> int:
        m = mem_ref._obj
        m.total = self.total_b
        m.free = self.free_b
        m.used = self.active_used_b + self.reserved_b
        return vo.NVML_SUCCESS

    def _get_mem_v2(self, handle: Any, mem_ref: Any) -> int:
        m = mem_ref._obj
        expected_ver = ctypes.sizeof(vo.NvmlMemoryV2) | (2 << 24)
        if m.version != expected_ver:
            return vo.NVML_ERROR_INVALID_ARGUMENT
        m.total = self.total_b
        m.reserved = self.reserved_b
        m.used = self.active_used_b
        m.free = self.free_b
        return vo.NVML_SUCCESS

    def nvmlDeviceGetTemperature(self, handle: Any, sensor: Any, out_ref: Any) -> int:
        out_ref._obj.value = self.temp_c
        return vo.NVML_SUCCESS

    def nvmlDeviceGetPowerUsage(self, handle: Any, out_ref: Any) -> int:
        out_ref._obj.value = self.power_mw
        return vo.NVML_SUCCESS

    def nvmlDeviceGetPowerManagementLimit(self, handle: Any, out_ref: Any) -> int:
        out_ref._obj.value = self.power_limit_mw
        return vo.NVML_SUCCESS

    def nvmlDeviceGetUtilizationRates(self, handle: Any, out_ref: Any) -> int:
        u = out_ref._obj
        u.gpu = self.gpu_util
        u.memory = self.mem_util
        return vo.NVML_SUCCESS

    def _make_proc_fn(self, tag: str, rows: list[tuple[int, int]]):
        def _fn(handle: Any, count_ref: Any, arr: Any) -> int:
            cap = int(count_ref._obj.value)
            if self.force_insufficient_once and tag not in self._insufficient_triggered:
                self._insufficient_triggered.add(tag)
                count_ref._obj.value = max(len(rows), cap + 8)
                return vo.NVML_ERROR_INSUFFICIENT_SIZE
            if cap < len(rows):
                count_ref._obj.value = len(rows)
                return vo.NVML_ERROR_INSUFFICIENT_SIZE
            count_ref._obj.value = len(rows)
            for idx, (pid, used_b) in enumerate(rows):
                arr[idx].pid = pid
                arr[idx].usedGpuMemory = used_b
                if hasattr(arr[idx], "gpuInstanceId"):
                    arr[idx].gpuInstanceId = vo.NVML_VALUE_NOT_AVAILABLE_32
                    arr[idx].computeInstanceId = vo.NVML_VALUE_NOT_AVAILABLE_32
            return vo.NVML_SUCCESS

        return _fn


def make_mock_snapshot(
    *,
    total_mib: float = 10240.0,
    active_used_mib: float = 1016.0,
    driver_reserved_mib: float = 190.0,
    gpu_name: str = "NVIDIA GeForce RTX 3080",
    processes: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    used_total = round(active_used_mib + driver_reserved_mib, 1)
    free_mib = round(max(0.0, total_mib - used_total), 1)
    procs = (
        processes
        if processes is not None
        else [
            {
                "pid": 2044,
                "process_name": "dwm.exe",
                "sanitized_path": r"C:\Windows\System32\dwm.exe",
                "category": "桌面渲染",
                "type": "G",
                "used_bytes": int(280 * vo.MIB),
                "used_mib": 280.0,
                "mem_source": "wddm_pdh",
            },
            {
                "pid": 8932,
                "process_name": "wallpaper64.exe",
                "sanitized_path": r"C:\Program Files (x86)\Steam\steamapps\common\wallpaper_engine\wallpaper64.exe",
                "category": "桌面渲染",
                "type": "C+G",
                "used_bytes": int(190 * vo.MIB),
                "used_mib": 190.0,
                "mem_source": "wddm_pdh",
            },
            {
                "pid": 7212,
                "process_name": "chrome.exe",
                "sanitized_path": r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                "category": "浏览器",
                "type": "C+G",
                "used_bytes": int(140 * vo.MIB),
                "used_mib": 140.0,
                "mem_source": "wddm_pdh",
            },
        ]
    )
    return {
        "timestamp_utc": "2026-12-29T10:00:00Z",
        "backend": "nvml_ctypes",
        "nvml_dll": r"C:\Windows\System32\nvml.dll",
        "nvml_apis": {
            "memory": "nvmlDeviceGetMemoryInfo+v2",
            "compute_processes": "nvmlDeviceGetComputeRunningProcesses_v3",
            "graphics_processes": "nvmlDeviceGetGraphicsRunningProcesses_v3",
            "wddm_pdh_enriched": True,
        },
        "sample_ms": 0.21,
        "gpu_index": 0,
        "gpu_name": gpu_name,
        "driver_version": "621.47",
        "memory": {
            "total_mib": total_mib,
            "used_total_mib": used_total,
            "active_used_mib": active_used_mib,
            "driver_reserved_mib": driver_reserved_mib,
            "free_mib": free_mib,
            "utilization_pct": round((used_total / total_mib) * 100.0, 1),
        },
        "telemetry": {
            "temperature_c": 33,
            "power_draw_w": 32.5,
            "power_limit_w": 370.0,
            "gpu_util_pct": 2,
            "mem_ctrl_util_pct": 4,
        },
        "process_count": len(procs),
        "processes": procs,
    }


class TestVramOrchestrator(unittest.TestCase):
    def setUp(self) -> None:
        self.meta, self.profiles = vo.load_model_profiles()

    def test_01_nvml_struct_abi_sizes(self) -> None:
        self.assertEqual(ctypes.sizeof(vo.NvmlMemory), 24)
        self.assertEqual(ctypes.sizeof(vo.NvmlMemoryV2), 40)
        self.assertEqual(ctypes.sizeof(vo.NvmlUtilization), 8)
        self.assertEqual(ctypes.sizeof(vo.NvmlProcessInfoV1), 16)
        self.assertEqual(ctypes.sizeof(vo.NvmlProcessInfoV2), 24)

    def test_02_nvml_direct_driver_v3_and_mem_v2(self) -> None:
        fake_dll = FakeNvmlDll(
            compute_procs=[
                (1001, 450 * vo.MIB),
                (2002, vo.NVML_VALUE_NOT_AVAILABLE_64),
            ],
            graphics_procs=[
                (2002, vo.NVML_VALUE_NOT_AVAILABLE_64),
                (3003, vo.NVML_VALUE_NOT_AVAILABLE_64),
            ],
            export_mem_v2=True,
            proc_api_mode="v3",
        )
        proc_map = {
            1001: ("python.exe", r"C:\AI\ComfyUI\python\python.exe"),
            2002: ("chrome.exe", r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
            3003: ("dwm.exe", r"C:\Windows\System32\dwm.exe"),
        }
        pdh_map = {2002: 180 * vo.MIB, 3003: 260 * vo.MIB}

        driver = vo.NvmlDirectDriver(
            dll=fake_dll,
            dll_path=r"C:\Windows\System32\nvml.dll",
            process_resolver=lambda pid: proc_map[pid],
            wddm_pdh_provider=lambda: pdh_map,
        )
        with driver:
            snap = driver.sample_raw(gpu_index=0)

        self.assertEqual(fake_dll.init_calls, 1)
        self.assertEqual(fake_dll.shutdown_calls, 1)
        self.assertEqual(snap["backend"], "nvml_ctypes")
        self.assertIn("nvml_sample_ms", snap)
        self.assertGreaterEqual(snap["nvml_sample_ms"], 0.0)
        self.assertEqual(snap["gpu_name"], "NVIDIA GeForce RTX 3080")
        self.assertEqual(snap["driver_version"], "621.47")
        self.assertEqual(snap["memory"]["total_mib"], 10240.0)
        self.assertEqual(snap["memory"]["active_used_mib"], 1016.0)
        self.assertEqual(snap["memory"]["driver_reserved_mib"], 189.0)
        self.assertEqual(snap["memory"]["free_mib"], 9035.0)
        self.assertEqual(snap["telemetry"]["temperature_c"], 33)
        self.assertEqual(snap["telemetry"]["power_draw_w"], 32.5)
        self.assertEqual(snap["telemetry"]["gpu_util_pct"], 2)
        self.assertEqual(snap["process_count"], 3)
        # Sorted descending by used_mib: 1001 (450) -> 3003 (260) -> 2002 (180)
        self.assertEqual([p["pid"] for p in snap["processes"]], [1001, 3003, 2002])
        self.assertEqual(snap["processes"][0]["category"], "ComfyUI")
        self.assertEqual(snap["processes"][0]["mem_source"], "nvml")
        self.assertEqual(snap["processes"][2]["type"], "C+G")
        self.assertEqual(snap["processes"][2]["mem_source"], "wddm_pdh")

    def test_03_nvml_process_api_fallback_v2_and_v1_with_resize(self) -> None:
        for mode, expected_c_api in (
            ("v2", "nvmlDeviceGetComputeRunningProcesses_v2"),
            ("v1", "nvmlDeviceGetComputeRunningProcesses"),
        ):
            fake_dll = FakeNvmlDll(
                compute_procs=[(5001, 1200 * vo.MIB)],
                graphics_procs=[(5002, 200 * vo.MIB)],
                proc_api_mode=mode,
                force_insufficient_once=True,
            )
            driver = vo.NvmlDirectDriver(
                dll=fake_dll,
                process_resolver=lambda pid: (f"proc_{pid}.exe", ""),
                wddm_pdh_provider=lambda: {},
            )
            with driver:
                snap = driver.sample_raw()
            self.assertEqual(snap["nvml_apis"]["compute_processes"], expected_c_api)
            self.assertEqual(snap["process_count"], 2)
            self.assertEqual(snap["processes"][0]["used_mib"], 1200.0)

    def test_04_nvml_memory_v1_only_fallback(self) -> None:
        fake_dll = FakeNvmlDll(export_mem_v2=False, active_used_mib=1000, reserved_mib=200)
        driver = vo.NvmlDirectDriver(
            dll=fake_dll,
            process_resolver=lambda pid: ("x.exe", ""),
            wddm_pdh_provider=lambda: {},
        )
        with driver:
            snap = driver.sample_raw()
        self.assertEqual(snap["nvml_apis"]["memory"], "nvmlDeviceGetMemoryInfo")
        self.assertEqual(snap["memory"]["used_total_mib"], 1200.0)
        self.assertEqual(snap["memory"]["driver_reserved_mib"], 0.0)
        self.assertEqual(snap["memory"]["free_mib"], 9040.0)

    def test_05_nvml_failure_graceful_nvidia_smi_fallback(self) -> None:
        failing_dll = FakeNvmlDll(init_rc=vo.NVML_ERROR_GPU_IS_LOST)

        def fake_smi_runner(cmd: Sequence[str]) -> subprocess.CompletedProcess[str]:
            if any("--query-gpu=" in a for a in cmd):
                stdout = "NVIDIA GeForce RTX 3080, 621.47, 10240, 1050, 9000, 35, 34.2, 370, 3, 5\n"
            else:
                fake_chrome = "\\".join(["C:", "Users", "TestOwner", "AppData", "Local", "Programs", "chrome.exe"])
                stdout = (
                    f"4321, {fake_chrome}, 256\n"
                    r"8888, C:\Windows\explorer.exe, [N/A]" + "\n"
                )
            return subprocess.CompletedProcess(list(cmd), 0, stdout, "")

        snap = vo.collect_gpu_snapshot(dll=failing_dll, smi_runner=fake_smi_runner)
        self.assertEqual(snap["backend"], "nvidia_smi_fallback")
        self.assertIn("NvmlError", snap["fallback_reason"])
        self.assertEqual(snap["memory"]["total_mib"], 10240.0)
        self.assertEqual(snap["memory"]["driver_reserved_mib"], 190.0)
        self.assertEqual(snap["process_count"], 2)
        self.assertEqual(snap["processes"][0]["used_mib"], 256.0)
        self.assertIsNone(snap["processes"][1]["used_mib"])
        self.assertNotIn("TestOwner", snap["processes"][0]["sanitized_path"])
        self.assertIn("<USER>", snap["processes"][0]["sanitized_path"])

    def test_06_nvml_value_not_available_normalization(self) -> None:
        self.assertIsNone(vo.normalize_nvml_memory_bytes(vo.NVML_VALUE_NOT_AVAILABLE_64))
        self.assertIsNone(vo.normalize_nvml_memory_bytes(vo.NVML_VALUE_NOT_AVAILABLE_32))
        self.assertIsNone(vo.normalize_nvml_memory_bytes(-1))
        self.assertIsNone(vo.normalize_nvml_memory_bytes(None))
        self.assertEqual(vo.normalize_nvml_memory_bytes(512 * vo.MIB), 512 * vo.MIB)
        self.assertEqual(vo.bytes_to_mib(512 * vo.MIB), 512.0)

    def test_07_process_classifier_all_seven_categories(self) -> None:
        cases = [
            ("dwm.exe", r"C:\Windows\System32\dwm.exe", "桌面渲染"),
            (
                "wallpaper64.exe",
                r"C:\Program Files (x86)\Steam\steamapps\common\wallpaper_engine\wallpaper64.exe",
                "桌面渲染",
            ),
            ("python.exe", r"C:\AI\ComfyUI\venv\Scripts\python.exe", "ComfyUI"),
            ("python.exe", r"C:\AI\voice\qwen3-asr\server.exe", "ASR"),
            ("llama-server.exe", r"C:\AI\models\qwen3-vl-2b\llama-server.exe", "VLM"),
            ("chrome.exe", r"C:\Program Files\Google\Chrome\Application\chrome.exe", "浏览器"),
            ("wrc7.exe", r"D:\SteamLibrary\steamapps\common\WRC 7\wrc7.exe", "游戏"),
            ("Orca.exe", r"C:\Users\<USER>\AppData\Local\Programs\orca\Orca.exe", "其他"),
        ]
        for proc_name, path, expected in cases:
            with self.subTest(proc_name=proc_name, expected=expected):
                self.assertEqual(vo.classify_process(proc_name, path), expected)

    def test_08_sanitize_path_and_text_redaction(self) -> None:
        alice_p = "\\".join(["C:", "Users", "SecretAlice", "AppData", "Local", "tool.exe"])
        expected_alice = "\\".join(["C:", "Users", "<USER>", "AppData", "Local", "tool.exe"])
        raw = (
            f"{alice_p} & /home/bob/run.sh & "
            r"\\MY-PC\share\file & C:\Program Files\App\S-1-5-21-2000698144-2612662680-2906585573-1001\a.exe"
        )
        san = vo.sanitize_text(raw, extra_tokens=["SecretAlice"])
        self.assertNotIn("SecretAlice", san)
        self.assertNotIn("bob", san)
        self.assertNotIn("MY-PC", san)
        self.assertNotIn("2000698144", san)
        self.assertIn(expected_alice, san)
        self.assertIn("/home/<USER>/run.sh", san)
        self.assertIn(r"\\<HOST>\share\file", san)
        self.assertIn("<SID>", san)

    def test_09_model_profiles_schema_and_values(self) -> None:
        self.assertEqual(self.meta["reserve_mib"], 768)
        expected = {
            "comfyui_birefnet": 4500,
            "comfyui_flux_fp8": 8400,
            "qwen3_asr_1.7b": 4800,
            "qwen3_vl_2b": 3900,
            "minicpm_v_4.6": 5400,
            "sensevoice_small": 650,
            "paddleocr_vl": 2600,
        }
        for key, mib in expected.items():
            self.assertIn(key, self.profiles)
            self.assertEqual(self.profiles[key].vram_mib, mib)

    def test_10_plan_allow_comfortable_and_tight(self) -> None:
        snap = make_mock_snapshot(active_used_mib=1016.0, driver_reserved_mib=190.0)
        # free = 9034, reserve = 768 -> allocatable = 8266 MiB
        plan_ok = vo.build_vram_plan(
            snap, ["comfyui_birefnet", "sensevoice_small"], self.profiles, reserve_mib=768
        )
        self.assertTrue(plan_ok["evaluation"]["can_coexist"])
        self.assertEqual(plan_ok["evaluation"]["status"], "ALLOW")
        self.assertEqual(plan_ok["evaluation"]["advisory"], "COMFORTABLE")
        self.assertEqual(plan_ok["evaluation"]["headroom_mib"], 3116.0)
        self.assertEqual(len(plan_ok["staged_schedule"]), 1)

        # 4500 + 2600 + 650 = 7750 -> headroom = 516 (< 1024 -> TIGHT_HEADROOM)
        plan_tight = vo.build_vram_plan(
            snap,
            ["comfyui_birefnet", "paddleocr_vl", "sensevoice_small"],
            self.profiles,
            reserve_mib=768,
        )
        self.assertTrue(plan_tight["evaluation"]["can_coexist"])
        self.assertEqual(plan_tight["evaluation"]["status"], "ALLOW")
        self.assertEqual(plan_tight["evaluation"]["advisory"], "TIGHT_HEADROOM")
        self.assertEqual(plan_tight["evaluation"]["headroom_mib"], 516.0)

    def test_11_plan_oom_conflict_staged_schedule(self) -> None:
        snap = make_mock_snapshot(active_used_mib=1016.0, driver_reserved_mib=190.0)
        # comfyui_birefnet (4500) + qwen3_asr_1.7b (4800) = 9300 > 9034 free -> OOM_CONFLICT
        plan = vo.build_vram_plan(
            snap, ["comfyui_birefnet", "qwen3_asr_1.7b"], self.profiles, reserve_mib=768
        )
        self.assertFalse(plan["evaluation"]["can_coexist"])
        self.assertEqual(plan["evaluation"]["status"], "OOM_CONFLICT")
        self.assertEqual(plan["evaluation"]["deficit_mib"], 1034.0)
        self.assertEqual(plan["evaluation"]["phase_count"], 2)
        p1, p2 = plan["staged_schedule"]
        # Higher priority comfyui_birefnet (70) runs first, then unloads before qwen3_asr_1.7b (60)
        self.assertEqual(p1["models"][0]["key"], "comfyui_birefnet")
        self.assertEqual(p1["unload_after_phase"][0]["model"], "comfyui_birefnet")
        self.assertEqual(p2["models"][0]["key"], "qwen3_asr_1.7b")
        self.assertEqual(p2["unload_after_phase"], [])

    def test_12_plan_reserve_breach_and_reclaim_suggestions(self) -> None:
        # free = 9034, allocatable = 8266; comfyui_flux_fp8 = 8400 -> physical fits (634 left) but breaches 768 reserve!
        snap = make_mock_snapshot(active_used_mib=1016.0, driver_reserved_mib=190.0)
        plan = vo.build_vram_plan(snap, ["comfyui_flux_fp8"], self.profiles, reserve_mib=768)
        self.assertFalse(plan["evaluation"]["can_coexist"])
        self.assertEqual(plan["evaluation"]["status"], "RESERVE_BREACH")
        self.assertEqual(plan["evaluation"]["deficit_mib"], 134.0)
        self.assertEqual(plan["staged_schedule"][0]["mode"], "requires_reclaim")
        # Suggestions must exclude protected dwm.exe and include wallpaper64.exe / chrome.exe
        reclaim_names = [s["process_name"] for s in plan["desktop_reclaim_suggestions"]]
        self.assertNotIn("dwm.exe", reclaim_names)
        self.assertIn("wallpaper64.exe", reclaim_names)

    def test_13_plan_active_model_eviction_order(self) -> None:
        # Suppose paddleocr_vl (2600, pri 50) + qwen3_asr_1.7b (4800, pri 60) are active -> used=8600, free=1640, alloc=872
        snap = make_mock_snapshot(active_used_mib=8410.0, driver_reserved_mib=190.0)
        plan = vo.build_vram_plan(
            snap,
            want_keys=["comfyui_birefnet"],
            active_keys=["paddleocr_vl", "qwen3_asr_1.7b"],
            profiles=self.profiles,
            reserve_mib=768,
        )
        self.assertFalse(plan["evaluation"]["can_coexist"])
        self.assertTrue(plan["evaluation"]["can_coexist_after_evict"])
        self.assertEqual(plan["evaluation"]["status"], "EVICT_REQUIRED")
        # Lowest priority paddleocr_vl (50) evicted first, then qwen3_asr_1.7b (60) to clear 4500 MiB
        evicted = [a["model"] for a in plan["evict_actions"]]
        self.assertEqual(evicted, ["paddleocr_vl", "qwen3_asr_1.7b"])
        self.assertEqual(plan["staged_schedule"][0]["mode"], "concurrent_after_eviction")

    def test_14_plan_four_heavy_models_packing(self) -> None:
        snap = make_mock_snapshot(active_used_mib=1016.0, driver_reserved_mib=190.0)
        want = ["comfyui_birefnet", "qwen3_asr_1.7b", "qwen3_vl_2b", "minicpm_v_4.6"]
        plan = vo.build_vram_plan(snap, want, self.profiles, reserve_mib=768)
        self.assertFalse(plan["evaluation"]["can_coexist"])
        # Verify every wanted model appears exactly once across phases and no phase exceeds allocatable_mib
        scheduled: list[str] = []
        for ph in plan["staged_schedule"]:
            self.assertLessEqual(ph["phase_load_mib"], plan["budget"]["allocatable_mib"])
            scheduled.extend(m["key"] for m in ph["models"])
        self.assertEqual(sorted(scheduled), sorted(want))

    def test_15_plan_invalid_inputs_raise(self) -> None:
        snap = make_mock_snapshot()
        with self.assertRaises(ValueError):
            vo.build_vram_plan(snap, [], self.profiles)
        with self.assertRaises(ValueError):
            vo.build_vram_plan(snap, ["nonexistent_model_xyz"], self.profiles)

    def test_16_compatibility_matrix_7x7_symmetry_and_levels(self) -> None:
        snap = make_mock_snapshot(active_used_mib=1016.0, driver_reserved_mib=190.0)
        mat = vo.build_compatibility_matrix(snap, self.profiles, reserve_mib=768)
        n = len(self.profiles)
        self.assertEqual(n, 7)
        self.assertEqual(len(mat["cells"]), n)
        self.assertEqual(mat["summary"]["total_unique_pairs"], n * (n - 1) // 2)
        self.assertEqual(
            mat["summary"]["safe_pairs"]
            + mat["summary"]["tight_pairs"]
            + mat["summary"]["conflict_pairs"],
            21,
        )
        for i in range(n):
            self.assertTrue(mat["cells"][i][i]["is_self"])
            for j in range(n):
                self.assertEqual(mat["cells"][i][j]["combined_mib"], mat["cells"][j][i]["combined_mib"])
                self.assertEqual(mat["cells"][i][j]["level"], mat["cells"][j][i]["level"])

    def test_17_benchmark_mock_speedup_calculation(self) -> None:
        fake_dll = FakeNvmlDll()

        def slow_smi_runner(cmd: Sequence[str]) -> subprocess.CompletedProcess[str]:
            time.sleep(0.015)
            return subprocess.CompletedProcess(
                list(cmd), 0, "RTX 3080, 621.47, 10240, 1000, 9000, 33, 30, 1\n", ""
            )

        res = vo.run_benchmark(rounds=20, smi_rounds=3, dll=fake_dll, smi_runner=slow_smi_runner)
        self.assertTrue(res["nvml_native"]["available"])
        self.assertTrue(res["nvidia_smi"]["available"])
        self.assertEqual(res["nvml_native"]["rounds"], 20)
        self.assertEqual(len(res["nvml_native"]["samples_ms"]), 20)
        self.assertEqual(res["nvidia_smi"]["rounds"], 3)
        self.assertIsNotNone(res["speedup_factor"])
        self.assertGreater(res["speedup_factor"], 5.0)

    def test_18_html_report_slate_theme_no_black_no_cdn_no_interval(self) -> None:
        snap = make_mock_snapshot()
        payload = vo.build_full_report_payload(snap, self.profiles, reserve_mib=768)
        html_doc = vo.render_html_report(payload)

        # Required deep slate-blue palette & inline SVGs
        self.assertIn("#0f172a", html_doc)
        self.assertIn("#162033", html_doc)
        self.assertIn("#1e293b", html_doc)
        self.assertGreaterEqual(html_doc.count("<svg "), 3)

        # Strictly forbid pure black, external URLs, CDN, and setInterval
        self.assertNotRegex(html_doc, re.compile(r"#000000\b", re.IGNORECASE))
        self.assertNotRegex(html_doc, re.compile(r"#000(?![0-9a-fA-F])", re.IGNORECASE))
        self.assertNotRegex(html_doc, re.compile(r"rgba?\(\s*0\s*,\s*0\s*,\s*0", re.IGNORECASE))
        self.assertNotRegex(html_doc, re.compile(r"https?://", re.IGNORECASE))
        self.assertNotIn("setInterval", html_doc)
        self.assertNotIn("@import", html_doc)

    def test_19_html_report_xss_escape_and_redaction(self) -> None:
        xss_proc = {
            "pid": 9999,
            "process_name": '<script>alert("xss")</script>.exe',
            "sanitized_path": vo.sanitize_path(
                "\\".join(["C:", "Users", "SecretOwner99", "AppData", '" onmouseover="alert(1)', "evil.exe"]),
                extra_tokens=["SecretOwner99"],
            ),
            "category": "其他",
            "type": "C",
            "used_bytes": 100 * vo.MIB,
            "used_mib": 100.0,
            "mem_source": "nvml",
        }
        snap = make_mock_snapshot(
            gpu_name='RTX 3080 <img src=x onerror=alert(1)>',
            processes=[xss_proc],
        )
        payload = vo.build_full_report_payload(snap, self.profiles, reserve_mib=768)
        html_doc = vo.render_html_report(payload)

        self.assertNotIn("<script>alert", html_doc)
        self.assertNotIn("<img src=x", html_doc)
        self.assertNotIn("SecretOwner99", html_doc)
        self.assertIn("&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;", html_doc)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", html_doc)

    def test_20_cli_guard_check_exit_codes(self) -> None:
        snap = make_mock_snapshot(active_used_mib=1016.0, driver_reserved_mib=190.0)
        provider = lambda **kw: snap

        # 0: safe coexistence
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc_ok = vo.main(
                ["guard-check", "--want", "comfyui_birefnet,sensevoice_small", "--json"],
                snapshot_provider=provider,
            )
        self.assertEqual(rc_ok, 0)
        self.assertTrue(json.loads(buf.getvalue())["evaluation"]["can_coexist"])

        # 2: OOM conflict
        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc_conflict = vo.main(
                ["guard-check", "--want", "comfyui_birefnet,qwen3_asr_1.7b", "--json"],
                snapshot_provider=provider,
            )
        self.assertEqual(rc_conflict, 2)
        self.assertEqual(json.loads(buf2.getvalue())["evaluation"]["status"], "OOM_CONFLICT")

        # 1: unknown model error
        buf3 = io.StringIO()
        with redirect_stdout(buf3):
            rc_err = vo.main(
                ["guard-check", "--want", "does_not_exist", "--json"],
                snapshot_provider=provider,
            )
        self.assertEqual(rc_err, 1)
        self.assertIn("error", json.loads(buf3.getvalue()))

    def test_21_cli_report_writes_files_sanitized(self) -> None:
        snap = make_mock_snapshot()
        with tempfile.TemporaryDirectory() as tmp:
            html_out = Path(tmp) / "sub" / "vram-report.html"
            json_out = Path(tmp) / "sub" / "vram-report.json"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = vo.main(
                    [
                        "report",
                        "--html",
                        str(html_out),
                        "--json-out",
                        str(json_out),
                        "--json",
                    ],
                    snapshot_provider=lambda **kw: snap,
                )
            self.assertEqual(rc, 0)
            self.assertTrue(html_out.is_file())
            self.assertTrue(json_out.is_file())
            summary = json.loads(buf.getvalue())
            self.assertTrue(summary["ok"])
            user_env = os.environ.get("USERNAME", "")
            if len(user_env) >= 2:
                self.assertNotIn(user_env, summary["html_out"])
                self.assertNotIn(user_env, html_out.read_text(encoding="utf-8"))
            data = json.loads(json_out.read_text(encoding="utf-8"))
            self.assertEqual(data["snapshot"]["gpu_name"], "NVIDIA GeForce RTX 3080")
            self.assertEqual(len(data["compatibility_matrix"]["cells"]), 7)

    def test_22_cli_status_plan_matrix_bench_json(self) -> None:
        snap = make_mock_snapshot()
        fake_bench = {
            "timestamp_utc": "2026-12-29T10:00:00Z",
            "gpu_index": 0,
            "nvml_native": {"available": True, "rounds": 20, "avg_ms": 0.2},
            "nvidia_smi": {"available": True, "rounds": 3, "avg_ms": 80.0},
            "speedup_factor": 400.0,
        }
        for cmd in (
            ["status", "--json"],
            ["plan", "--want", "comfyui_birefnet,qwen3_asr_1.7b", "--json"],
            ["matrix", "--json"],
            ["bench", "--rounds", "20", "--json"],
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = vo.main(
                    cmd,
                    snapshot_provider=lambda **kw: snap,
                    bench_provider=lambda **kw: fake_bench,
                )
            self.assertEqual(rc, 0, msg=f"Command failed: {cmd}")
            parsed = json.loads(buf.getvalue())
            self.assertIsInstance(parsed, dict)


if __name__ == "__main__":
    unittest.main(verbosity=2)
