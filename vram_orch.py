#!/usr/bin/env python3
"""RTX 3080 10GB VRAM Direct NVML Orchestrator & OOM Guard.

Pure Python 3.12 stdlib + Windows native ctypes direct nvml.dll binding
(with read-only nvidia-smi graceful fallback and optional read-only WDDM PDH
per-process dedicated memory enrichment). Strictly read-only: never kills
processes, never restarts services, never launches AI servers.
"""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import ctypes
import ctypes.util
import datetime as _dt
import getpass
import html
import json
import os
import re
import socket
import statistics
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

# ---------------------------------------------------------------------------
# Constants & NVML C ABI Definitions
# ---------------------------------------------------------------------------

VERSION = "1.0.0"
__version__ = VERSION
MIB = 1024 * 1024

NVML_SUCCESS = 0
NVML_ERROR_UNINITIALIZED = 1
NVML_ERROR_INVALID_ARGUMENT = 2
NVML_ERROR_NOT_SUPPORTED = 3
NVML_ERROR_NO_PERMISSION = 4
NVML_ERROR_NOT_FOUND = 6
NVML_ERROR_INSUFFICIENT_SIZE = 7
NVML_ERROR_GPU_IS_LOST = 15

NVML_TEMPERATURE_GPU = 0
NVML_VALUE_NOT_AVAILABLE_64 = 0xFFFFFFFFFFFFFFFF
NVML_VALUE_NOT_AVAILABLE_32 = 0xFFFFFFFF

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TH32CS_SNAPPROCESS = 0x00000002
PDH_FMT_LARGE = 0x00000400

DEFAULT_PROFILES_PATH = Path(__file__).resolve().parent / "model_profiles.json"

DEFAULT_NVML_SEARCH_PATHS: tuple[str, ...] = (
    r"C:\Windows\System32\nvml.dll",
    r"C:\Program Files\NVIDIA Corporation\NVSMI\nvml.dll",
    "/usr/lib/x86_64-linux-gnu/libnvidia-ml.so.1",
    "/usr/lib64/libnvidia-ml.so.1",
    "/usr/lib/libnvidia-ml.so.1",
)

FALLBACK_BUILTIN_PROFILES: dict[str, Any] = {
    "schema_version": "1.0",
    "gpu_budget_default_mib": 10240,
    "reserve_mib": 768,
    "tight_headroom_mib": 1024,
    "models": {
        "comfyui_birefnet": {
            "display_name": "ComfyUI · BiRefNet",
            "vram_mib": 4500,
            "category": "ComfyUI",
            "priority": 70,
            "port": 8188,
            "startup_sec": 12,
            "description": "服装商拍高清抠图与精修（ComfyUI 8188）",
        },
        "comfyui_flux_fp8": {
            "display_name": "ComfyUI · FLUX FP8",
            "vram_mib": 8400,
            "category": "ComfyUI",
            "priority": 90,
            "port": 8188,
            "startup_sec": 28,
            "description": "高显存图像生成与重打光管线（ComfyUI 8188 独占级）",
        },
        "qwen3_asr_1.7b": {
            "display_name": "Qwen3-ASR 1.7B",
            "vram_mib": 4800,
            "category": "ASR",
            "priority": 60,
            "port": 8806,
            "startup_sec": 10,
            "description": "高精度本地中文语音转写引擎（按需 8806）",
        },
        "qwen3_vl_2b": {
            "display_name": "Qwen3-VL 2B",
            "vram_mib": 3900,
            "category": "VLM",
            "priority": 65,
            "port": 8807,
            "startup_sec": 9,
            "description": "本地轻量多模态视觉理解与商品判重（按需 8807）",
        },
        "minicpm_v_4.6": {
            "display_name": "MiniCPM-V 4.6",
            "vram_mib": 5400,
            "category": "VLM",
            "priority": 55,
            "port": None,
            "startup_sec": 14,
            "description": "高精度多模态图像质检与精细解析",
        },
        "sensevoice_small": {
            "display_name": "SenseVoice Small",
            "vram_mib": 650,
            "category": "ASR",
            "priority": 85,
            "port": 8798,
            "startup_sec": 3,
            "description": "低占用常驻语音听写引擎（8798）",
        },
        "paddleocr_vl": {
            "display_name": "PaddleOCR-VL",
            "vram_mib": 2600,
            "category": "VLM",
            "priority": 50,
            "port": None,
            "startup_sec": 7,
            "description": "本地文字识别与图文版面解析",
        },
    },
}


class NvmlMemory(ctypes.Structure):
    """nvmlMemory_t (24 bytes): total, free, used in bytes."""

    _fields_ = [
        ("total", ctypes.c_ulonglong),
        ("free", ctypes.c_ulonglong),
        ("used", ctypes.c_ulonglong),
    ]


class NvmlMemoryV2(ctypes.Structure):
    """nvmlMemory_v2_t (40 bytes): version, total, reserved, free, used."""

    _fields_ = [
        ("version", ctypes.c_uint),
        ("total", ctypes.c_ulonglong),
        ("reserved", ctypes.c_ulonglong),
        ("free", ctypes.c_ulonglong),
        ("used", ctypes.c_ulonglong),
    ]


class NvmlUtilization(ctypes.Structure):
    """nvmlUtilization_t (8 bytes): gpu %, memory %."""

    _fields_ = [
        ("gpu", ctypes.c_uint),
        ("memory", ctypes.c_uint),
    ]


class NvmlProcessInfoV1(ctypes.Structure):
    """nvmlProcessInfo_v1_t (16 bytes): used by unversioned NVML process calls."""

    _fields_ = [
        ("pid", ctypes.c_uint),
        ("usedGpuMemory", ctypes.c_ulonglong),
    ]


class NvmlProcessInfoV2(ctypes.Structure):
    """nvmlProcessInfo_t / v2 (24 bytes): used by _v2 and _v3 NVML process calls."""

    _fields_ = [
        ("pid", ctypes.c_uint),
        ("usedGpuMemory", ctypes.c_ulonglong),
        ("gpuInstanceId", ctypes.c_uint),
        ("computeInstanceId", ctypes.c_uint),
    ]


class _ProcessEntry32W(ctypes.Structure):
    """Win32 PROCESSENTRY32W for read-only fallback when OpenProcess is denied."""

    _fields_ = [
        ("dwSize", ctypes.c_uint32),
        ("cntUsage", ctypes.c_uint32),
        ("th32ProcessID", ctypes.c_uint32),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", ctypes.c_uint32),
        ("cntThreads", ctypes.c_uint32),
        ("th32ParentProcessID", ctypes.c_uint32),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", ctypes.c_uint32),
        ("szExeFile", ctypes.c_wchar * 260),
    ]


class _PdhFmtCounterValue(ctypes.Structure):
    _fields_ = [
        ("CStatus", ctypes.c_uint32),
        ("largeValue", ctypes.c_longlong),
    ]


class _PdhFmtCounterValueItemW(ctypes.Structure):
    _fields_ = [
        ("szName", ctypes.c_wchar_p),
        ("FmtValue", _PdhFmtCounterValue),
    ]


class NvmlError(RuntimeError):
    """Raised when a native NVML C API call returns a non-zero error code."""

    def __init__(self, func_name: str, code: int, detail: str = "") -> None:
        self.func_name = func_name
        self.code = code
        msg = f"NVML call {func_name} failed with code {code}"
        if detail:
            msg = f"{msg} ({detail})"
        super().__init__(msg)


# ---------------------------------------------------------------------------
# Path & Username Sanitization
# ---------------------------------------------------------------------------

_WIN_USER_PATH_RE = re.compile(r"(?i)([a-z]:[\\/]+users[\\/]+)([^\\/\r\n\"'<>|]+)")
_UNIX_USER_PATH_RE = re.compile(r"(?i)(/(?:home|users)/)([^/\r\n\"'<>|]+)")
_UNC_HOST_RE = re.compile(r"(\\\\)(?!\?\\)([^\\/\r\n]+)(\\[^\\/\r\n]+)")
_WIN_SID_RE = re.compile(r"\bS-1-5-21-\d+(?:-\d+)+\b", re.IGNORECASE)

_STATIC_TOKEN_CACHE: tuple[tuple[str, str, str], list[tuple[re.Pattern[str], str]]] | None = None


def _get_base_token_patterns() -> list[tuple[re.Pattern[str], str]]:
    """Cache compiled runtime username/hostname regexes keyed by current env snapshot."""
    global _STATIC_TOKEN_CACHE
    env_key = (
        os.environ.get("USERNAME", ""),
        os.environ.get("USER", ""),
        os.environ.get("COMPUTERNAME", ""),
    )
    if _STATIC_TOKEN_CACHE is not None and _STATIC_TOKEN_CACHE[0] == env_key:
        return _STATIC_TOKEN_CACHE[1]

    raw_tokens: list[tuple[str, str]] = []
    seen: set[str] = set()

    def _add(val: str | None, replacement: str) -> None:
        if not val:
            return
        cleaned = val.strip()
        if len(cleaned) < 2:
            return
        key = cleaned.lower()
        if key not in seen:
            seen.add(key)
            raw_tokens.append((cleaned, replacement))

    for k in ("USERNAME", "USER"):
        _add(os.environ.get(k), "<USER>")
    try:
        _add(getpass.getuser(), "<USER>")
    except Exception:
        pass
    try:
        _add(socket.gethostname(), "<HOST>")
    except Exception:
        pass
    _add(os.environ.get("COMPUTERNAME"), "<HOST>")

    raw_tokens.sort(key=lambda item: len(item[0]), reverse=True)
    compiled = [(re.compile(re.escape(tok), re.IGNORECASE), rep) for tok, rep in raw_tokens]
    _STATIC_TOKEN_CACHE = (env_key, compiled)
    return compiled


def sanitize_text(text: str | None, extra_tokens: Sequence[str] | None = None) -> str:
    """Redact local usernames, hostnames, Windows SIDs, and user home directory paths."""
    if not text:
        return ""
    out = str(text)
    out = _WIN_USER_PATH_RE.sub(r"\1<USER>", out)
    out = _UNIX_USER_PATH_RE.sub(r"\1<USER>", out)
    out = _UNC_HOST_RE.sub(r"\1<HOST>\3", out)
    out = _WIN_SID_RE.sub("<SID>", out)
    for pat, replacement in _get_base_token_patterns():
        out = pat.sub(replacement, out)
    if extra_tokens:
        for tok in sorted((t.strip() for t in extra_tokens if t and len(t.strip()) >= 2), key=len, reverse=True):
            out = re.sub(re.escape(tok), "<USER>", out, flags=re.IGNORECASE)
    return out


def sanitize_path(path: str | Path | None, extra_tokens: Sequence[str] | None = None) -> str:
    """Sanitize a filesystem path, hiding user profile names and local hostnames."""
    if path is None:
        return ""
    raw = str(path).strip()
    if not raw:
        return ""
    return sanitize_text(raw, extra_tokens=extra_tokens)


def normalize_nvml_memory_bytes(raw_value: int | None) -> int | None:
    """Convert NVML usedGpuMemory bytes into None when WDDM reports NOT_AVAILABLE."""
    if raw_value is None:
        return None
    if raw_value < 0:
        return None
    if raw_value >= NVML_VALUE_NOT_AVAILABLE_64 or raw_value == NVML_VALUE_NOT_AVAILABLE_32:
        return None
    return int(raw_value)


def bytes_to_mib(value: int | None) -> float | None:
    if value is None:
        return None
    return round(value / MIB, 1)


# ---------------------------------------------------------------------------
# Process Name Resolution (Read-Only, Zero Command-Line Inspection) & Classifier
# ---------------------------------------------------------------------------

_DESKTOP_EXES = frozenset(
    {
        "dwm.exe",
        "csrss.exe",
        "explorer.exe",
        "wallpaper64.exe",
        "wallpaper32.exe",
        "startmenuexperiencehost.exe",
        "shellexperiencehost.exe",
        "searchapp.exe",
        "searchhost.exe",
        "textinputhost.exe",
        "lockapp.exe",
        "applicationframehost.exe",
        "systemsettings.exe",
        "widgets.exe",
        "phoneexperiencehost.exe",
        "snippingtool.exe",
        "sihost.exe",
        "taskmgr.exe",
        "screenclippinghost.exe",
        "nvcontainer.exe",
        "nvidia overlay.exe",
        "nvidia share.exe",
    }
)

_BROWSER_EXES = frozenset(
    {
        "chrome.exe",
        "msedge.exe",
        "msedgewebview2.exe",
        "firefox.exe",
        "brave.exe",
        "opera.exe",
        "vivaldi.exe",
        "arc.exe",
        "chromium.exe",
        "waterfox.exe",
        "360chrome.exe",
    }
)

_GAME_EXES = frozenset(
    {
        "wrc7.exe",
        "wrc8.exe",
        "wrc9.exe",
        "cyberpunk2077.exe",
        "cs2.exe",
        "csgo.exe",
        "dota2.exe",
        "valorant-win64-shipping.exe",
        "genshinimpact.exe",
        "yuanshen.exe",
        "eldenring.exe",
        "b1-win64-shipping.exe",
        "gta5.exe",
        "rdr2.exe",
        "forzahorizon5.exe",
        "pubg.exe",
        "tslgame.exe",
        "steamwebhelper.exe",
    }
)


def classify_process(process_name: str | None, sanitized_path: str = "") -> str:
    """Classify a GPU-attached process into one of 7 operational buckets.

    Categories: 桌面渲染 / ComfyUI / ASR / VLM / 浏览器 / 游戏 / 其他.
    """
    name = (process_name or "").strip().lower()
    path = (sanitized_path or "").strip().lower().replace("/", "\\")

    if not name and path:
        name = path.rsplit("\\", 1)[-1]

    # 1. Explicit AI workload signatures (path or binary name)
    if "comfyui" in path or "comfyui" in name or "\\ai\\retouch\\" in path:
        return "ComfyUI"

    if any(
        kw in path or kw in name
        for kw in (
            "qwen3-asr",
            "qwen3_asr",
            "sensevoice",
            "whisper",
            "voice_daemon",
            "sherpa-onnx",
            "funasr",
            "asr-server",
            "asr_server",
        )
    ):
        return "ASR"

    if any(
        kw in path or kw in name
        for kw in (
            "qwen3-vl",
            "qwen3_vl",
            "minicpm",
            "paddleocr",
            "vlm",
            "llama-server",
            "ollama",
            "vllm",
            "lmstudio",
        )
    ):
        return "VLM"

    # 2. Desktop rendering & shell compositors (check before steamapps so wallpaper_engine maps here!)
    if name in _DESKTOP_EXES or "wallpaper_engine" in path or "\\windows\\systemapps\\" in path:
        return "桌面渲染"

    # 3. Browsers & WebViews
    if name in _BROWSER_EXES or "webview2" in name:
        return "浏览器"

    # 4. Games & launchers
    if name in _GAME_EXES or any(
        kw in path
        for kw in (
            "\\steamapps\\common\\",
            "\\epic games\\",
            "\\riot games\\",
            "\\ubisoft game launcher\\",
            "\\wegameapps\\",
            "\\ea games\\",
        )
    ):
        return "游戏"

    return "其他"


class Win32ProcessResolver:
    """Read-only process image resolver using Win32 kernel32 APIs.

    Uses OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION) + QueryFullProcessImageNameW
    and falls back to CreateToolhelp32Snapshot for protected system processes (e.g. dwm.exe).
    Never reads command-line arguments or process memory.
    """

    def __init__(self) -> None:
        self._kernel32: Any = None
        if os.name == "nt":
            try:
                k32 = ctypes.WinDLL("kernel32", use_last_error=True)
                k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
                k32.OpenProcess.restype = ctypes.c_void_p
                k32.QueryFullProcessImageNameW.argtypes = [
                    ctypes.c_void_p,
                    ctypes.c_uint32,
                    ctypes.c_wchar_p,
                    ctypes.POINTER(ctypes.c_uint32),
                ]
                k32.QueryFullProcessImageNameW.restype = ctypes.c_int
                k32.CloseHandle.argtypes = [ctypes.c_void_p]
                k32.CloseHandle.restype = ctypes.c_int
                k32.CreateToolhelp32Snapshot.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
                k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
                k32.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_ProcessEntry32W)]
                k32.Process32FirstW.restype = ctypes.c_int
                k32.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_ProcessEntry32W)]
                k32.Process32NextW.restype = ctypes.c_int
                self._kernel32 = k32
            except Exception:
                self._kernel32 = None
        self._snapshot_cache: dict[int, str] | None = None

    def reset_cache(self) -> None:
        self._snapshot_cache = None

    def _load_toolhelp_map(self) -> dict[int, str]:
        if self._snapshot_cache is not None:
            return self._snapshot_cache
        mapping: dict[int, str] = {}
        k32 = self._kernel32
        if k32 is None:
            self._snapshot_cache = mapping
            return mapping

        invalid_handle = ctypes.c_void_p(-1).value
        snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if not snap or snap == invalid_handle:
            self._snapshot_cache = mapping
            return mapping
        try:
            entry = _ProcessEntry32W()
            entry.dwSize = ctypes.sizeof(_ProcessEntry32W)
            ok = k32.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                mapping[int(entry.th32ProcessID)] = str(entry.szExeFile)
                ok = k32.Process32NextW(snap, ctypes.byref(entry))
        finally:
            k32.CloseHandle(snap)
        self._snapshot_cache = mapping
        return mapping

    def resolve(self, pid: int) -> tuple[str, str]:
        """Return (process_name, sanitized_image_path) for a PID, read-only."""
        if pid <= 0:
            return ("system", "")
        k32 = self._kernel32
        if k32 is None:
            return (f"pid_{pid}", "")

        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, int(pid))
        if handle:
            try:
                buf_len = ctypes.c_uint32(1024)
                buf = ctypes.create_unicode_buffer(buf_len.value)
                if k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_len)):
                    full_path = buf.value
                    name = full_path.rsplit("\\", 1)[-1] if "\\" in full_path else full_path
                    return (name, sanitize_path(full_path))
            finally:
                k32.CloseHandle(handle)

        # Fallback for protected system processes (e.g., dwm.exe)
        exe = self._load_toolhelp_map().get(int(pid))
        if exe:
            return (exe, "")
        return (f"pid_{pid}", "")


def query_wddm_pdh_dedicated_bytes() -> dict[int, int]:
    """Read-only Windows PDH query for per-PID WDDM Dedicated GPU Memory bytes.

    Returns {} cleanly on non-Windows or if the performance counter is unavailable.
    """
    if os.name != "nt":
        return {}
    try:
        pdh = ctypes.WinDLL("pdh")
    except Exception:
        return {}

    pdh.PdhOpenQueryW.argtypes = [ctypes.c_wchar_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_void_p)]
    pdh.PdhOpenQueryW.restype = ctypes.c_long
    pdh.PdhAddEnglishCounterW.argtypes = [
        ctypes.c_void_p,
        ctypes.c_wchar_p,
        ctypes.c_size_t,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    pdh.PdhAddEnglishCounterW.restype = ctypes.c_long
    pdh.PdhCollectQueryData.argtypes = [ctypes.c_void_p]
    pdh.PdhCollectQueryData.restype = ctypes.c_long
    pdh.PdhGetFormattedCounterArrayW.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint32),
        ctypes.POINTER(ctypes.c_uint32),
        ctypes.c_void_p,
    ]
    pdh.PdhGetFormattedCounterArrayW.restype = ctypes.c_long
    pdh.PdhCloseQuery.argtypes = [ctypes.c_void_p]
    pdh.PdhCloseQuery.restype = ctypes.c_long

    query = ctypes.c_void_p()
    counter = ctypes.c_void_p()
    if pdh.PdhOpenQueryW(None, 0, ctypes.byref(query)) != 0:
        return {}
    try:
        if (
            pdh.PdhAddEnglishCounterW(
                query,
                r"\GPU Process Memory(*)\Dedicated Usage",
                0,
                ctypes.byref(counter),
            )
            != 0
        ):
            return {}
        if pdh.PdhCollectQueryData(query) != 0:
            return {}

        buf_size = ctypes.c_uint32(0)
        item_count = ctypes.c_uint32(0)
        pdh.PdhGetFormattedCounterArrayW(
            counter, PDH_FMT_LARGE, ctypes.byref(buf_size), ctypes.byref(item_count), None
        )
        if buf_size.value == 0 or item_count.value == 0:
            return {}

        raw_buf = ctypes.create_string_buffer(buf_size.value)
        rc = pdh.PdhGetFormattedCounterArrayW(
            counter,
            PDH_FMT_LARGE,
            ctypes.byref(buf_size),
            ctypes.byref(item_count),
            ctypes.byref(raw_buf),
        )
        if rc != 0:
            return {}

        items = ctypes.cast(raw_buf, ctypes.POINTER(_PdhFmtCounterValueItemW))
        pid_mem: dict[int, int] = {}
        pid_re = re.compile(r"pid_(\d+)", re.IGNORECASE)
        for i in range(item_count.value):
            inst_name = items[i].szName or ""
            val = int(items[i].FmtValue.largeValue)
            if val <= 0:
                continue
            match = pid_re.search(inst_name)
            if match:
                pid = int(match.group(1))
                pid_mem[pid] = pid_mem.get(pid, 0) + val
        return pid_mem
    except Exception:
        return {}
    finally:
        try:
            pdh.PdhCloseQuery(query)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Native NVML Direct Driver Layer
# ---------------------------------------------------------------------------


def locate_nvml_dll(
    preferred_path: str | None = None,
    search_paths: Sequence[str] = DEFAULT_NVML_SEARCH_PATHS,
) -> str | None:
    """Locate nvml.dll via explicit override, well-known NVIDIA paths, or system PATH."""
    if preferred_path:
        if os.path.isfile(preferred_path):
            return preferred_path
        return None
    for candidate in search_paths:
        if os.path.isfile(candidate):
            return candidate
    found = ctypes.util.find_library("nvml") or ctypes.util.find_library("nvidia-ml")
    if found:
        return found
    return None


class NvmlDirectDriver:
    """Pure ctypes binding for native nvml.dll with versioned symbol fallback."""

    def __init__(
        self,
        dll: Any | None = None,
        dll_path: str | None = None,
        process_resolver: Callable[[int], tuple[str, str]] | None = None,
        wddm_pdh_provider: Callable[[], dict[int, int]] | None = None,
    ) -> None:
        self._dll = dll
        self._dll_path = dll_path
        self._initialized = False
        self._resolver_obj: Win32ProcessResolver | None = None
        if process_resolver is not None:
            self._resolve_process = process_resolver
        else:
            self._resolver_obj = Win32ProcessResolver()
            self._resolve_process = self._resolver_obj.resolve
        self._wddm_pdh_provider = (
            wddm_pdh_provider if wddm_pdh_provider is not None else query_wddm_pdh_dedicated_bytes
        )
        self._proc_api_versions: dict[str, str] = {}

    @property
    def dll_path(self) -> str:
        return sanitize_path(self._dll_path or "nvml.dll")

    def _get_symbol(self, *names: str) -> tuple[str, Any]:
        for name in names:
            fn = getattr(self._dll, name, None)
            if fn is not None:
                return name, fn
        raise NvmlError("/".join(names), NVML_ERROR_NOT_FOUND, "symbol not exported")

    def _configure_ctypes_signatures(self) -> None:
        """Bind C ABI argtypes/restype when using a real ctypes.CDLL object."""
        if not isinstance(self._dll, ctypes.CDLL):
            return

        def _bind(name: str, argtypes: list[Any], restype: Any = ctypes.c_uint) -> None:
            fn = getattr(self._dll, name, None)
            if fn is not None:
                fn.argtypes = argtypes
                fn.restype = restype

        _bind("nvmlInit_v2", [])
        _bind("nvmlInit", [])
        _bind("nvmlShutdown", [])
        _bind("nvmlSystemGetDriverVersion", [ctypes.c_char_p, ctypes.c_uint])
        _bind("nvmlDeviceGetCount_v2", [ctypes.POINTER(ctypes.c_uint)])
        _bind("nvmlDeviceGetCount", [ctypes.POINTER(ctypes.c_uint)])
        _bind("nvmlDeviceGetHandleByIndex_v2", [ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)])
        _bind("nvmlDeviceGetHandleByIndex", [ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)])
        _bind("nvmlDeviceGetName", [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint])
        _bind("nvmlDeviceGetMemoryInfo", [ctypes.c_void_p, ctypes.POINTER(NvmlMemory)])
        _bind("nvmlDeviceGetMemoryInfo_v2", [ctypes.c_void_p, ctypes.POINTER(NvmlMemoryV2)])
        _bind("nvmlDeviceGetTemperature", [ctypes.c_void_p, ctypes.c_uint, ctypes.POINTER(ctypes.c_uint)])
        _bind("nvmlDeviceGetPowerUsage", [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint)])
        _bind("nvmlDeviceGetPowerManagementLimit", [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint)])
        _bind("nvmlDeviceGetUtilizationRates", [ctypes.c_void_p, ctypes.POINTER(NvmlUtilization)])

        for base in (
            "nvmlDeviceGetComputeRunningProcesses",
            "nvmlDeviceGetGraphicsRunningProcesses",
        ):
            _bind(f"{base}_v3", [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint), ctypes.c_void_p])
            _bind(f"{base}_v2", [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint), ctypes.c_void_p])
            _bind(base, [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint), ctypes.c_void_p])

    def open(self) -> float:
        """Load nvml.dll (if needed) and call nvmlInit_v2. Returns init duration in ms."""
        t0 = time.perf_counter()
        if self._dll is None:
            path = locate_nvml_dll(self._dll_path)
            if not path:
                raise FileNotFoundError("nvml.dll not found in standard NVIDIA locations or PATH")
            self._dll_path = path
            self._dll = ctypes.CDLL(path)
        self._configure_ctypes_signatures()

        init_name, init_fn = self._get_symbol("nvmlInit_v2", "nvmlInit")
        rc = int(init_fn())
        if rc != NVML_SUCCESS:
            raise NvmlError(init_name, rc)
        self._initialized = True
        return round((time.perf_counter() - t0) * 1000.0, 3)

    def close(self) -> None:
        if self._initialized and self._dll is not None:
            try:
                fn = getattr(self._dll, "nvmlShutdown", None)
                if fn is not None:
                    fn()
            finally:
                self._initialized = False

    def __enter__(self) -> "NvmlDirectDriver":
        self.open()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def get_handle(self, gpu_index: int = 0) -> ctypes.c_void_p:
        fn_name, fn = self._get_symbol("nvmlDeviceGetHandleByIndex_v2", "nvmlDeviceGetHandleByIndex")
        handle = ctypes.c_void_p()
        rc = int(fn(ctypes.c_uint(gpu_index), ctypes.byref(handle)))
        if rc != NVML_SUCCESS:
            raise NvmlError(fn_name, rc)
        return handle

    def get_driver_version(self) -> str:
        fn = getattr(self._dll, "nvmlSystemGetDriverVersion", None)
        if fn is None:
            return "unknown"
        buf = ctypes.create_string_buffer(80)
        rc = int(fn(buf, ctypes.c_uint(len(buf))))
        if rc != NVML_SUCCESS:
            return "unknown"
        return buf.value.decode("utf-8", errors="replace").strip()

    def get_device_name(self, handle: ctypes.c_void_p) -> str:
        fn_name, fn = self._get_symbol("nvmlDeviceGetName")
        buf = ctypes.create_string_buffer(96)
        rc = int(fn(handle, buf, ctypes.c_uint(len(buf))))
        if rc != NVML_SUCCESS:
            raise NvmlError(fn_name, rc)
        return buf.value.decode("utf-8", errors="replace").strip()

    def get_memory_info(self, handle: ctypes.c_void_p) -> dict[str, Any]:
        """Read GPU memory via nvmlDeviceGetMemoryInfo (+ optional _v2 for reserved split)."""
        fn_name, fn_v1 = self._get_symbol("nvmlDeviceGetMemoryInfo")
        mem1 = NvmlMemory()
        rc1 = int(fn_v1(handle, ctypes.byref(mem1)))
        if rc1 != NVML_SUCCESS:
            raise NvmlError(fn_name, rc1)

        total_b = int(mem1.total)
        free_b = int(mem1.free)
        used_total_b = int(mem1.used)
        reserved_b = 0
        active_used_b = used_total_b
        mem_api = "nvmlDeviceGetMemoryInfo"

        fn_v2 = getattr(self._dll, "nvmlDeviceGetMemoryInfo_v2", None)
        if fn_v2 is not None:
            mem2 = NvmlMemoryV2()
            mem2.version = ctypes.sizeof(NvmlMemoryV2) | (2 << 24)
            try:
                rc2 = int(fn_v2(handle, ctypes.byref(mem2)))
                if rc2 == NVML_SUCCESS and int(mem2.total) > 0:
                    total_b = int(mem2.total)
                    free_b = int(mem2.free)
                    reserved_b = int(mem2.reserved)
                    active_used_b = int(mem2.used)
                    used_total_b = max(active_used_b + reserved_b, total_b - free_b)
                    mem_api = "nvmlDeviceGetMemoryInfo+v2"
            except Exception:
                pass

        return {
            "total_bytes": total_b,
            "used_total_bytes": used_total_b,
            "active_used_bytes": active_used_b,
            "reserved_bytes": reserved_b,
            "free_bytes": free_b,
            "total_mib": round(total_b / MIB, 1),
            "used_total_mib": round(used_total_b / MIB, 1),
            "active_used_mib": round(active_used_b / MIB, 1),
            "driver_reserved_mib": round(reserved_b / MIB, 1),
            "free_mib": round(free_b / MIB, 1),
            "mem_api": mem_api,
        }

    def get_temperature_c(self, handle: ctypes.c_void_p) -> int | None:
        fn = getattr(self._dll, "nvmlDeviceGetTemperature", None)
        if fn is None:
            return None
        val = ctypes.c_uint(0)
        rc = int(fn(handle, ctypes.c_uint(NVML_TEMPERATURE_GPU), ctypes.byref(val)))
        return int(val.value) if rc == NVML_SUCCESS else None

    def get_power_usage_w(self, handle: ctypes.c_void_p) -> tuple[float | None, float | None]:
        power_w: float | None = None
        limit_w: float | None = None
        fn = getattr(self._dll, "nvmlDeviceGetPowerUsage", None)
        if fn is not None:
            val = ctypes.c_uint(0)
            if int(fn(handle, ctypes.byref(val))) == NVML_SUCCESS:
                power_w = round(val.value / 1000.0, 2)
        fn_lim = getattr(self._dll, "nvmlDeviceGetPowerManagementLimit", None)
        if fn_lim is not None:
            lim = ctypes.c_uint(0)
            if int(fn_lim(handle, ctypes.byref(lim))) == NVML_SUCCESS:
                limit_w = round(lim.value / 1000.0, 1)
        return power_w, limit_w

    def get_utilization(self, handle: ctypes.c_void_p) -> dict[str, int | None]:
        fn = getattr(self._dll, "nvmlDeviceGetUtilizationRates", None)
        if fn is None:
            return {"gpu_pct": None, "memory_pct": None}
        util = NvmlUtilization()
        rc = int(fn(handle, ctypes.byref(util)))
        if rc != NVML_SUCCESS:
            return {"gpu_pct": None, "memory_pct": None}
        return {"gpu_pct": int(util.gpu), "memory_pct": int(util.memory)}

    def _query_running_processes_kind(
        self, handle: ctypes.c_void_p, base_name: str
    ) -> tuple[str, list[tuple[int, int | None]]]:
        """Query Compute or Graphics running processes with _v3 -> _v2 -> v1 fallback."""
        candidates = (
            (f"{base_name}_v3", NvmlProcessInfoV2),
            (f"{base_name}_v2", NvmlProcessInfoV2),
            (base_name, NvmlProcessInfoV1),
        )
        chosen_name = ""
        chosen_fn = None
        struct_cls = NvmlProcessInfoV2
        for sym_name, cls in candidates:
            fn = getattr(self._dll, sym_name, None)
            if fn is not None:
                chosen_name = sym_name
                chosen_fn = fn
                struct_cls = cls
                break

        if chosen_fn is None:
            return ("unavailable", [])

        capacity = 64
        for _ in range(4):
            count = ctypes.c_uint(capacity)
            arr = (struct_cls * capacity)()
            rc = int(chosen_fn(handle, ctypes.byref(count), arr))
            if rc == NVML_SUCCESS:
                out: list[tuple[int, int | None]] = []
                n = min(int(count.value), capacity)
                for i in range(n):
                    pid = int(arr[i].pid)
                    mem_b = normalize_nvml_memory_bytes(int(arr[i].usedGpuMemory))
                    if pid > 0:
                        out.append((pid, mem_b))
                return (chosen_name, out)
            if rc == NVML_ERROR_INSUFFICIENT_SIZE:
                capacity = max(int(count.value) + 16, capacity * 2)
                continue
            if rc in (NVML_ERROR_NOT_SUPPORTED, NVML_ERROR_NO_PERMISSION):
                return (chosen_name, [])
            raise NvmlError(chosen_name, rc)
        return (chosen_name, [])

    def sample_raw(
        self,
        gpu_index: int = 0,
        handle: ctypes.c_void_p | None = None,
        resolve_processes: bool = True,
        enrich_wddm_pdh: bool = True,
    ) -> dict[str, Any]:
        """Collect a single live GPU telemetry snapshot directly from nvml.dll."""
        t0 = time.perf_counter()
        if not self._initialized:
            self.open()
        dev = handle if handle is not None else self.get_handle(gpu_index)

        name = self.get_device_name(dev)
        driver_version = self.get_driver_version()
        mem = self.get_memory_info(dev)
        temp_c = self.get_temperature_c(dev)
        power_w, power_limit_w = self.get_power_usage_w(dev)
        util = self.get_utilization(dev)

        c_api, comp_procs = self._query_running_processes_kind(
            dev, "nvmlDeviceGetComputeRunningProcesses"
        )
        g_api, gfx_procs = self._query_running_processes_kind(
            dev, "nvmlDeviceGetGraphicsRunningProcesses"
        )
        nvml_only_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        self._proc_api_versions = {"compute": c_api, "graphics": g_api}

        merged: dict[int, dict[str, Any]] = {}
        for kind, proc_list in (("C", comp_procs), ("G", gfx_procs)):
            for pid, mem_b in proc_list:
                entry = merged.setdefault(
                    pid,
                    {
                        "pid": pid,
                        "types": set(),
                        "used_bytes": None,
                        "mem_source": "nvml_unavailable",
                    },
                )
                entry["types"].add(kind)
                if mem_b is not None:
                    prev = entry["used_bytes"]
                    entry["used_bytes"] = max(prev, mem_b) if prev is not None else mem_b
                    entry["mem_source"] = "nvml"

        pdh_used = False
        wddm_pdh_ms = 0.0
        if enrich_wddm_pdh and any(e["used_bytes"] is None for e in merged.values()):
            t_pdh = time.perf_counter()
            pdh_map = self._wddm_pdh_provider()
            wddm_pdh_ms = round((time.perf_counter() - t_pdh) * 1000.0, 3)
            if pdh_map:
                pdh_used = True
                for pid, entry in merged.items():
                    if entry["used_bytes"] is None and pid in pdh_map:
                        entry["used_bytes"] = pdh_map[pid]
                        entry["mem_source"] = "wddm_pdh"

        if self._resolver_obj is not None:
            self._resolver_obj.reset_cache()

        processes: list[dict[str, Any]] = []
        for pid, entry in merged.items():
            if resolve_processes:
                proc_name, san_path = self._resolve_process(pid)
                category = classify_process(proc_name, san_path)
            else:
                proc_name, san_path, category = (f"pid_{pid}", "", "其他")
            types_str = "+".join(sorted(entry["types"]))
            used_b = entry["used_bytes"]
            processes.append(
                {
                    "pid": pid,
                    "process_name": sanitize_text(proc_name),
                    "sanitized_path": sanitize_path(san_path),
                    "category": category,
                    "type": types_str,
                    "used_bytes": used_b,
                    "used_mib": bytes_to_mib(used_b),
                    "mem_source": entry["mem_source"],
                }
            )

        processes.sort(
            key=lambda p: (
                p["used_mib"] is None,
                -(p["used_mib"] if p["used_mib"] is not None else -1.0),
                p["pid"],
            )
        )

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return {
            "timestamp_utc": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "backend": "nvml_ctypes",
            "nvml_dll": self.dll_path,
            "nvml_apis": {
                "memory": mem["mem_api"],
                "compute_processes": c_api,
                "graphics_processes": g_api,
                "wddm_pdh_enriched": pdh_used,
            },
            "sample_ms": elapsed_ms,
            "nvml_sample_ms": nvml_only_ms,
            "wddm_pdh_ms": wddm_pdh_ms,
            "gpu_index": gpu_index,
            "gpu_name": sanitize_text(name),
            "driver_version": sanitize_text(driver_version),
            "memory": {
                "total_mib": mem["total_mib"],
                "used_total_mib": mem["used_total_mib"],
                "active_used_mib": mem["active_used_mib"],
                "driver_reserved_mib": mem["driver_reserved_mib"],
                "free_mib": mem["free_mib"],
                "utilization_pct": round(
                    (mem["used_total_mib"] / mem["total_mib"]) * 100.0, 1
                )
                if mem["total_mib"] > 0
                else 0.0,
            },
            "telemetry": {
                "temperature_c": temp_c,
                "power_draw_w": power_w,
                "power_limit_w": power_limit_w,
                "gpu_util_pct": util["gpu_pct"],
                "mem_ctrl_util_pct": util["memory_pct"],
            },
            "process_count": len(processes),
            "processes": processes,
        }


# ---------------------------------------------------------------------------
# Read-Only nvidia-smi Graceful Fallback
# ---------------------------------------------------------------------------


def _safe_float(val: str) -> float | None:
    cleaned = val.strip()
    if not cleaned or cleaned.upper() in ("N/A", "[N/A]", "NOT SUPPORTED", "[NOT SUPPORTED]"):
        return None
    cleaned = re.sub(r"[^0-9.\-+]", "", cleaned)
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def _safe_int(val: str) -> int | None:
    f = _safe_float(val)
    return int(round(f)) if f is not None else None


def _run_readonly_cmd(args: Sequence[str], timeout_sec: float = 8.0) -> subprocess.CompletedProcess[str]:
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    return subprocess.run(
        list(args),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_sec,
        check=False,
        creationflags=creationflags,
    )


def sample_via_nvidia_smi(
    gpu_index: int = 0,
    runner: Callable[[Sequence[str]], subprocess.CompletedProcess[str]] | None = None,
    fallback_reason: str = "",
) -> dict[str, Any]:
    """Read-only nvidia-smi fallback when nvml.dll cannot be loaded or initialized."""
    run_fn = runner if runner is not None else _run_readonly_cmd
    t0 = time.perf_counter()

    gpu_cmd = [
        "nvidia-smi",
        f"--id={gpu_index}",
        "--query-gpu=name,driver_version,memory.total,memory.used,memory.free,temperature.gpu,power.draw,power.limit,utilization.gpu,utilization.memory",
        "--format=csv,noheader,nounits",
    ]
    proc_gpu = run_fn(gpu_cmd)
    if proc_gpu.returncode != 0 or not proc_gpu.stdout.strip():
        raise RuntimeError(
            f"nvidia-smi fallback failed (rc={proc_gpu.returncode}): {sanitize_text(proc_gpu.stderr.strip())}"
        )

    line = proc_gpu.stdout.strip().splitlines()[0]
    parts = [p.strip() for p in line.split(",")]
    if len(parts) < 9:
        raise RuntimeError(f"Unexpected nvidia-smi CSV output: {sanitize_text(line)}")

    gpu_name = parts[0]
    driver_ver = parts[1]
    total_mib = _safe_float(parts[2]) or 0.0
    active_used_mib = _safe_float(parts[3]) or 0.0
    free_mib = _safe_float(parts[4]) or max(0.0, total_mib - active_used_mib)
    reserved_mib = round(max(0.0, total_mib - active_used_mib - free_mib), 1)
    used_total_mib = round(max(active_used_mib + reserved_mib, total_mib - free_mib), 1)
    temp_c = _safe_int(parts[5])
    power_w = _safe_float(parts[6])
    power_limit_w = _safe_float(parts[7])
    gpu_util = _safe_int(parts[8])
    mem_util = _safe_int(parts[9]) if len(parts) > 9 else None

    apps_cmd = [
        "nvidia-smi",
        f"--id={gpu_index}",
        "--query-compute-apps=pid,process_name,used_gpu_memory",
        "--format=csv,noheader,nounits",
    ]
    proc_apps = run_fn(apps_cmd)
    processes: list[dict[str, Any]] = []
    if proc_apps.returncode == 0 and proc_apps.stdout.strip():
        for raw_line in proc_apps.stdout.strip().splitlines():
            cols = [c.strip() for c in raw_line.split(",")]
            if len(cols) < 3:
                continue
            pid = _safe_int(cols[0])
            if pid is None or pid <= 0:
                continue
            san_path = sanitize_path(cols[1])
            proc_name = san_path.rsplit("\\", 1)[-1] if "\\" in san_path else san_path
            used_mib = _safe_float(cols[2])
            processes.append(
                {
                    "pid": pid,
                    "process_name": sanitize_text(proc_name),
                    "sanitized_path": san_path,
                    "category": classify_process(proc_name, san_path),
                    "type": "C",
                    "used_bytes": int(used_mib * MIB) if used_mib is not None else None,
                    "used_mib": round(used_mib, 1) if used_mib is not None else None,
                    "mem_source": "nvidia_smi" if used_mib is not None else "nvidia_smi_na",
                }
            )

    processes.sort(
        key=lambda p: (
            p["used_mib"] is None,
            -(p["used_mib"] if p["used_mib"] is not None else -1.0),
            p["pid"],
        )
    )
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

    return {
        "timestamp_utc": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "backend": "nvidia_smi_fallback",
        "fallback_reason": sanitize_text(fallback_reason),
        "nvml_dll": None,
        "nvml_apis": {
            "memory": "nvidia-smi",
            "compute_processes": "nvidia-smi",
            "graphics_processes": "unavailable",
            "wddm_pdh_enriched": False,
        },
        "sample_ms": elapsed_ms,
        "gpu_index": gpu_index,
        "gpu_name": sanitize_text(gpu_name),
        "driver_version": sanitize_text(driver_ver),
        "memory": {
            "total_mib": round(total_mib, 1),
            "used_total_mib": used_total_mib,
            "active_used_mib": round(active_used_mib, 1),
            "driver_reserved_mib": reserved_mib,
            "free_mib": round(free_mib, 1),
            "utilization_pct": round((used_total_mib / total_mib) * 100.0, 1)
            if total_mib > 0
            else 0.0,
        },
        "telemetry": {
            "temperature_c": temp_c,
            "power_draw_w": round(power_w, 2) if power_w is not None else None,
            "power_limit_w": round(power_limit_w, 1) if power_limit_w is not None else None,
            "gpu_util_pct": gpu_util,
            "mem_ctrl_util_pct": mem_util,
        },
        "process_count": len(processes),
        "processes": processes,
    }


def collect_gpu_snapshot(
    gpu_index: int = 0,
    dll: Any | None = None,
    dll_path: str | None = None,
    enrich_wddm_pdh: bool = True,
    smi_runner: Callable[[Sequence[str]], subprocess.CompletedProcess[str]] | None = None,
    process_resolver: Callable[[int], tuple[str, str]] | None = None,
    wddm_pdh_provider: Callable[[], dict[int, int]] | None = None,
) -> dict[str, Any]:
    """Primary telemetry entrypoint: native nvml.dll first, graceful nvidia-smi fallback."""
    try:
        driver = NvmlDirectDriver(
            dll=dll,
            dll_path=dll_path,
            process_resolver=process_resolver,
            wddm_pdh_provider=wddm_pdh_provider,
        )
        with driver:
            return driver.sample_raw(
                gpu_index=gpu_index,
                resolve_processes=True,
                enrich_wddm_pdh=enrich_wddm_pdh,
            )
    except Exception as exc:
        return sample_via_nvidia_smi(
            gpu_index=gpu_index,
            runner=smi_runner,
            fallback_reason=f"{type(exc).__name__}: {exc}",
        )


# ---------------------------------------------------------------------------
# Model Profiles, 10GB Budget Planner, Eviction / Staged Scheduler & Matrix
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ModelProfile:
    key: str
    display_name: str
    vram_mib: int
    category: str
    priority: int
    port: int | None
    startup_sec: int
    description: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "display_name": self.display_name,
            "vram_mib": self.vram_mib,
            "category": self.category,
            "priority": self.priority,
            "port": self.port,
            "startup_sec": self.startup_sec,
            "description": self.description,
        }


def load_model_profiles(path: str | Path | None = None) -> tuple[dict[str, Any], dict[str, ModelProfile]]:
    """Load model_profiles.json (or fall back to built-in profiles if default missing)."""
    target = Path(path) if path is not None else DEFAULT_PROFILES_PATH
    if target.is_file():
        raw = json.loads(target.read_text(encoding="utf-8"))
    elif path is None:
        raw = FALLBACK_BUILTIN_PROFILES
    else:
        raise FileNotFoundError(f"Profile config not found: {sanitize_path(target)}")

    meta = {
        "schema_version": str(raw.get("schema_version", "1.0")),
        "gpu_budget_default_mib": int(raw.get("gpu_budget_default_mib", 10240)),
        "reserve_mib": int(raw.get("reserve_mib", 768)),
        "tight_headroom_mib": int(raw.get("tight_headroom_mib", 1024)),
        "source_path": sanitize_path(target) if target.is_file() else "builtin",
    }
    models: dict[str, ModelProfile] = {}
    for key, item in raw.get("models", {}).items():
        models[key] = ModelProfile(
            key=key,
            display_name=str(item.get("display_name", key)),
            vram_mib=int(item["vram_mib"]),
            category=str(item.get("category", "其他")),
            priority=int(item.get("priority", 50)),
            port=item.get("port"),
            startup_sec=int(item.get("startup_sec", 10)),
            description=str(item.get("description", "")),
        )
    return meta, models


def parse_model_list(raw: str | Sequence[str] | None) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        items = [x.strip() for x in raw.split(",") if x.strip()]
    else:
        items = []
        for entry in raw:
            items.extend([x.strip() for x in str(entry).split(",") if x.strip()])
    deduped: list[str] = []
    seen: set[str] = set()
    for item in items:
        if item not in seen:
            seen.add(item)
            deduped.append(item)
    return deduped


def _suggest_desktop_reclaim(processes: Sequence[dict[str, Any]], deficit_mib: float) -> list[dict[str, Any]]:
    """Suggest read-only reclaimable user-space GPU processes (never dwm/csrss)."""
    non_reclaimable = {"dwm.exe", "csrss.exe", "explorer.exe", "sihost.exe"}
    candidates = [
        p
        for p in processes
        if p.get("used_mib") is not None
        and float(p["used_mib"]) >= 25.0
        and str(p.get("process_name", "")).lower() not in non_reclaimable
    ]
    candidates.sort(key=lambda p: -float(p["used_mib"]))

    suggestions: list[dict[str, Any]] = []
    accum = 0.0
    for proc in candidates:
        mib = float(proc["used_mib"])
        suggestions.append(
            {
                "pid": proc["pid"],
                "process_name": proc["process_name"],
                "category": proc["category"],
                "reclaimable_mib": round(mib, 1),
                "note": "仅只读建议，需人工确认关闭",
            }
        )
        accum += mib
        if accum >= deficit_mib and len(suggestions) >= 2:
            break
        if len(suggestions) >= 5:
            break
    return suggestions


def build_vram_plan(
    snapshot: dict[str, Any],
    want_keys: Sequence[str],
    profiles: dict[str, ModelProfile],
    reserve_mib: int = 768,
    tight_headroom_mib: int = 1024,
    active_keys: Sequence[str] = (),
) -> dict[str, Any]:
    """Compute VRAM feasibility, peak projection, eviction order, and staged schedule."""
    want_list = parse_model_list(want_keys)
    active_list = parse_model_list(active_keys)

    if not want_list:
        raise ValueError("At least one target model must be specified via --want")

    unknown = [k for k in (*want_list, *active_list) if k not in profiles]
    if unknown:
        valid = ", ".join(sorted(profiles.keys()))
        raise ValueError(f"Unknown model key(s): {', '.join(unknown)}. Available: {valid}")

    mem = snapshot["memory"]
    total_mib = float(mem["total_mib"])
    free_mib = float(mem["free_mib"])
    used_total_mib = float(mem["used_total_mib"])
    safe_ceiling_mib = round(max(0.0, total_mib - reserve_mib), 1)
    allocatable_mib = round(max(0.0, free_mib - reserve_mib), 1)

    want_set = set(want_list)
    active_set = set(active_list)
    already_loaded = [k for k in want_list if k in active_set]
    to_load = [k for k in want_list if k not in active_set]
    evictable_active = [k for k in active_list if k not in want_set]

    want_total_mib = sum(profiles[k].vram_mib for k in want_list)
    additional_needed_mib = sum(profiles[k].vram_mib for k in to_load)

    # Check immediate coexistence without evicting anything
    projected_peak_mib = round(used_total_mib + additional_needed_mib, 1)
    headroom_mib = round(allocatable_mib - additional_needed_mib, 1)
    physical_free_after_mib = round(free_mib - additional_needed_mib, 1)

    can_coexist_now = headroom_mib >= 0.0

    # Step A: Evaluate evicting non-target active models first
    evict_actions: list[dict[str, Any]] = []
    reclaimed_from_active = 0.0
    if not can_coexist_now and evictable_active:
        # Evict lowest priority first; tie-break by largest VRAM to minimize unload count.
        ordered_evict = sorted(
            evictable_active,
            key=lambda k: (profiles[k].priority, -profiles[k].vram_mib, k),
        )
        running_alloc = allocatable_mib
        for idx, mkey in enumerate(ordered_evict, start=1):
            prof = profiles[mkey]
            running_alloc += prof.vram_mib
            reclaimed_from_active += prof.vram_mib
            evict_actions.append(
                {
                    "order": idx,
                    "action": "unload_active_model",
                    "model": mkey,
                    "display_name": prof.display_name,
                    "priority": prof.priority,
                    "port": prof.port,
                    "freed_mib": prof.vram_mib,
                    "allocatable_after_mib": round(running_alloc, 1),
                    "reason": f"非本次目标且优先级({prof.priority})较低，优先卸载腾挪显存",
                }
            )
            if running_alloc >= additional_needed_mib:
                break

    effective_allocatable_mib = round(allocatable_mib + reclaimed_from_active, 1)
    effective_used_base_mib = round(max(0.0, used_total_mib - reclaimed_from_active), 1)
    effective_headroom_mib = round(effective_allocatable_mib - additional_needed_mib, 1)
    can_coexist_after_evict = effective_headroom_mib >= 0.0

    # Determine status & verdict
    if can_coexist_now:
        status = "ALLOW"
        advisory = "TIGHT_HEADROOM" if headroom_mib < tight_headroom_mib else "COMFORTABLE"
        can_coexist = True
        deficit_mib = 0.0
    elif can_coexist_after_evict:
        status = "EVICT_REQUIRED"
        advisory = "CAN_COEXIST_AFTER_EVICTING_ACTIVE"
        can_coexist = False
        deficit_mib = round(max(0.0, -headroom_mib), 1)
    elif physical_free_after_mib + reclaimed_from_active < 0.0:
        status = "OOM_CONFLICT"
        advisory = "EXCEEDS_PHYSICAL_10GB_LIMIT"
        can_coexist = False
        deficit_mib = round(max(0.0, -effective_headroom_mib), 1)
    else:
        status = "RESERVE_BREACH"
        advisory = "BREACHES_SAFETY_RESERVE_REDLINE"
        can_coexist = False
        deficit_mib = round(max(0.0, -effective_headroom_mib), 1)

    # Step B: Build optimal staged execution schedule (priority-aware FFD bin packing)
    # Only needed when even after evicting idle active models, the wanted set cannot coexist.
    staged_schedule: list[dict[str, Any]] = []
    desktop_reclaim_suggestions: list[dict[str, Any]] = []

    if can_coexist_now:
        staged_schedule.append(
            {
                "phase": 1,
                "mode": "concurrent",
                "models": [
                    {
                        "key": k,
                        "display_name": profiles[k].display_name,
                        "vram_mib": profiles[k].vram_mib,
                        "priority": profiles[k].priority,
                        "already_active": k in active_set,
                    }
                    for k in sorted(want_list, key=lambda x: (-profiles[x].priority, -profiles[x].vram_mib))
                ],
                "phase_load_mib": additional_needed_mib,
                "phase_peak_mib": projected_peak_mib,
                "phase_headroom_mib": headroom_mib,
                "unload_after_phase": [],
                "requires_background_reclaim_mib": 0.0,
            }
        )
    elif can_coexist_after_evict:
        staged_schedule.append(
            {
                "phase": 1,
                "mode": "concurrent_after_eviction",
                "pre_evict_models": [e["model"] for e in evict_actions],
                "models": [
                    {
                        "key": k,
                        "display_name": profiles[k].display_name,
                        "vram_mib": profiles[k].vram_mib,
                        "priority": profiles[k].priority,
                        "already_active": k in active_set,
                    }
                    for k in sorted(want_list, key=lambda x: (-profiles[x].priority, -profiles[x].vram_mib))
                ],
                "phase_load_mib": additional_needed_mib,
                "phase_peak_mib": round(effective_used_base_mib + additional_needed_mib, 1),
                "phase_headroom_mib": effective_headroom_mib,
                "unload_after_phase": [],
                "requires_background_reclaim_mib": 0.0,
            }
        )
    else:
        # Staged bin packing across phases:
        # Sort by highest priority first, then largest VRAM first to anchor heavy models cleanly.
        # Compute per-phase budget (when starting from cleared active-non-want baseline, also accounting
        # for already_loaded models that might need unloading between phases).
        base_free_for_phases = effective_allocatable_mib + sum(
            profiles[k].vram_mib for k in already_loaded
        )
        base_used_for_phases = round(
            max(0.0, effective_used_base_mib - sum(profiles[k].vram_mib for k in already_loaded)),
            1,
        )

        ordered_want = sorted(
            want_list,
            key=lambda k: (-profiles[k].priority, -profiles[k].vram_mib, k),
        )
        bins: list[list[str]] = []
        bin_sums: list[int] = []
        for mkey in ordered_want:
            need = profiles[mkey].vram_mib
            placed = False
            for idx, cur_sum in enumerate(bin_sums):
                if cur_sum + need <= base_free_for_phases:
                    bins[idx].append(mkey)
                    bin_sums[idx] = cur_sum + need
                    placed = True
                    break
            if not placed:
                bins.append([mkey])
                bin_sums.append(need)

        max_reclaim_needed = 0.0
        for idx, b_models in enumerate(bins, start=1):
            phase_mib = sum(profiles[k].vram_mib for k in b_models)
            phase_headroom = round(base_free_for_phases - phase_mib, 1)
            reclaim_need = round(max(0.0, -phase_headroom), 1)
            max_reclaim_needed = max(max_reclaim_needed, reclaim_need)
            # Determine unload order at end of phase (skip on last phase)
            unload_seq: list[dict[str, Any]] = []
            if idx < len(bins):
                # Unload largest/lowest-priority first to maximize contiguous VRAM recovery
                for u_order, uk in enumerate(
                    sorted(b_models, key=lambda k: (profiles[k].priority, -profiles[k].vram_mib)),
                    start=1,
                ):
                    unload_seq.append(
                        {
                            "order": u_order,
                            "model": uk,
                            "display_name": profiles[uk].display_name,
                            "freed_mib": profiles[uk].vram_mib,
                            "port": profiles[uk].port,
                        }
                    )

            staged_schedule.append(
                {
                    "phase": idx,
                    "mode": "requires_reclaim" if reclaim_need > 0 else "staged_exclusive",
                    "models": [
                        {
                            "key": k,
                            "display_name": profiles[k].display_name,
                            "vram_mib": profiles[k].vram_mib,
                            "priority": profiles[k].priority,
                        }
                        for k in b_models
                    ],
                    "phase_load_mib": phase_mib,
                    "phase_peak_mib": round(base_used_for_phases + phase_mib, 1),
                    "phase_headroom_mib": phase_headroom,
                    "unload_after_phase": unload_seq,
                    "requires_background_reclaim_mib": reclaim_need,
                }
            )

        if max_reclaim_needed > 0:
            desktop_reclaim_suggestions = _suggest_desktop_reclaim(
                snapshot.get("processes", []), max_reclaim_needed
            )

    return {
        "timestamp_utc": snapshot["timestamp_utc"],
        "gpu_name": snapshot["gpu_name"],
        "backend": snapshot["backend"],
        "budget": {
            "total_mib": total_mib,
            "used_total_mib": used_total_mib,
            "free_mib": free_mib,
            "reserve_mib": reserve_mib,
            "safe_ceiling_mib": safe_ceiling_mib,
            "allocatable_mib": allocatable_mib,
        },
        "request": {
            "want": [profiles[k].to_dict() for k in want_list],
            "active": [profiles[k].to_dict() for k in active_list],
            "already_loaded": already_loaded,
            "want_total_mib": want_total_mib,
            "additional_needed_mib": additional_needed_mib,
        },
        "evaluation": {
            "status": status,
            "advisory": advisory,
            "can_coexist": can_coexist,
            "can_coexist_after_evict": can_coexist_after_evict,
            "projected_peak_mib": projected_peak_mib,
            "headroom_mib": headroom_mib,
            "physical_free_after_mib": physical_free_after_mib,
            "deficit_mib": deficit_mib,
            "phase_count": len(staged_schedule),
        },
        "evict_actions": evict_actions,
        "staged_schedule": staged_schedule,
        "desktop_reclaim_suggestions": desktop_reclaim_suggestions,
    }


def build_compatibility_matrix(
    snapshot: dict[str, Any],
    profiles: dict[str, ModelProfile],
    reserve_mib: int = 768,
    tight_headroom_mib: int = 1024,
) -> dict[str, Any]:
    """Compute N x N pairwise model coexistence matrix against live free VRAM."""
    mem = snapshot["memory"]
    total_mib = float(mem["total_mib"])
    free_mib = float(mem["free_mib"])
    allocatable_mib = round(max(0.0, free_mib - reserve_mib), 1)
    keys = list(profiles.keys())

    rows: list[list[dict[str, Any]]] = []
    safe_pairs = 0
    tight_pairs = 0
    conflict_pairs = 0

    for i, ki in enumerate(keys):
        row: list[dict[str, Any]] = []
        pi = profiles[ki]
        for j, kj in enumerate(keys):
            pj = profiles[kj]
            is_diag = i == j
            combined = pi.vram_mib if is_diag else (pi.vram_mib + pj.vram_mib)
            headroom = round(allocatable_mib - combined, 1)
            phys_after = round(free_mib - combined, 1)
            if headroom >= tight_headroom_mib:
                level = "safe"
            elif headroom >= 0.0:
                level = "tight"
            elif phys_after >= 0.0:
                level = "reserve_breach"
            else:
                level = "oom"

            if j > i:
                if level == "safe":
                    safe_pairs += 1
                elif level == "tight":
                    tight_pairs += 1
                else:
                    conflict_pairs += 1

            row.append(
                {
                    "row_model": ki,
                    "col_model": kj,
                    "is_self": is_diag,
                    "combined_mib": combined,
                    "headroom_mib": headroom,
                    "physical_free_after_mib": phys_after,
                    "level": level,
                    "can_coexist": headroom >= 0.0,
                }
            )
        rows.append(row)

    return {
        "total_mib": total_mib,
        "free_mib": free_mib,
        "reserve_mib": reserve_mib,
        "allocatable_mib": allocatable_mib,
        "models": [profiles[k].to_dict() for k in keys],
        "summary": {
            "total_unique_pairs": len(keys) * (len(keys) - 1) // 2,
            "safe_pairs": safe_pairs,
            "tight_pairs": tight_pairs,
            "conflict_pairs": conflict_pairs,
        },
        "cells": rows,
    }


# ---------------------------------------------------------------------------
# Benchmark: Native nvml.dll vs nvidia-smi.exe
# ---------------------------------------------------------------------------


def run_benchmark(
    rounds: int = 20,
    smi_rounds: int = 3,
    gpu_index: int = 0,
    dll: Any | None = None,
    dll_path: str | None = None,
    smi_runner: Callable[[Sequence[str]], subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    """Compare native nvml.dll sampling latency against nvidia-smi.exe subprocess calls."""
    if rounds < 1:
        raise ValueError("rounds must be >= 1")
    if smi_rounds < 1:
        raise ValueError("smi_rounds must be >= 1")

    nvml_result: dict[str, Any] = {"available": False, "rounds": rounds}
    try:
        driver = NvmlDirectDriver(dll=dll, dll_path=dll_path)
        init_ms = driver.open()
        try:
            handle = driver.get_handle(gpu_index)
            # Warmup 1 pass
            _ = driver.sample_raw(
                gpu_index=gpu_index, handle=handle, resolve_processes=False, enrich_wddm_pdh=False
            )
            samples_ms: list[float] = []
            for _ in range(rounds):
                t0 = time.perf_counter()
                driver.sample_raw(
                    gpu_index=gpu_index,
                    handle=handle,
                    resolve_processes=False,
                    enrich_wddm_pdh=False,
                )
                samples_ms.append((time.perf_counter() - t0) * 1000.0)
            sorted_s = sorted(samples_ms)
            p95_idx = min(len(sorted_s) - 1, max(0, int(round(0.95 * (len(sorted_s) - 1)))))
            nvml_result = {
                "available": True,
                "dll_path": driver.dll_path,
                "rounds": rounds,
                "init_ms": init_ms,
                "avg_ms": round(statistics.mean(samples_ms), 3),
                "median_ms": round(statistics.median(samples_ms), 3),
                "p95_ms": round(sorted_s[p95_idx], 3),
                "min_ms": round(min(samples_ms), 3),
                "max_ms": round(max(samples_ms), 3),
                "samples_ms": [round(x, 3) for x in samples_ms],
            }
        finally:
            driver.close()
    except Exception as exc:
        nvml_result["error"] = sanitize_text(f"{type(exc).__name__}: {exc}")

    smi_result: dict[str, Any] = {"available": False, "rounds": smi_rounds}
    run_fn = smi_runner if smi_runner is not None else _run_readonly_cmd
    smi_cmd = [
        "nvidia-smi",
        f"--id={gpu_index}",
        "--query-gpu=name,driver_version,memory.total,memory.used,memory.free,temperature.gpu,power.draw,utilization.gpu",
        "--format=csv,noheader,nounits",
    ]
    try:
        smi_times: list[float] = []
        for _ in range(smi_rounds):
            t0 = time.perf_counter()
            res = run_fn(smi_cmd)
            elapsed = (time.perf_counter() - t0) * 1000.0
            if res.returncode != 0:
                raise RuntimeError(f"nvidia-smi exited with {res.returncode}")
            smi_times.append(elapsed)
        smi_result = {
            "available": True,
            "rounds": smi_rounds,
            "avg_ms": round(statistics.mean(smi_times), 3),
            "median_ms": round(statistics.median(smi_times), 3),
            "min_ms": round(min(smi_times), 3),
            "max_ms": round(max(smi_times), 3),
            "samples_ms": [round(x, 3) for x in smi_times],
        }
    except Exception as exc:
        smi_result["error"] = sanitize_text(f"{type(exc).__name__}: {exc}")

    speedup_x: float | None = None
    if nvml_result.get("available") and smi_result.get("available") and nvml_result["avg_ms"] > 0:
        speedup_x = round(smi_result["avg_ms"] / nvml_result["avg_ms"], 1)

    return {
        "timestamp_utc": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "gpu_index": gpu_index,
        "nvml_native": nvml_result,
        "nvidia_smi": smi_result,
        "speedup_factor": speedup_x,
    }


# ---------------------------------------------------------------------------
# Deep Slate-Blue Offline HTML Report Renderer (Pure Inline SVG, Zero External URLs)
# ---------------------------------------------------------------------------


def _esc(val: Any) -> str:
    return html.escape(sanitize_text(str(val if val is not None else "")), quote=True)


def _render_vram_bar_svg(snapshot: dict[str, Any], reserve_mib: int) -> str:
    mem = snapshot["memory"]
    total = max(1.0, float(mem["total_mib"]))
    active = max(0.0, float(mem["active_used_mib"]))
    reserved_drv = max(0.0, float(mem["driver_reserved_mib"]))
    used_total = max(active + reserved_drv, float(mem["used_total_mib"]))
    free = max(0.0, float(mem["free_mib"]))
    safety_used_slice = min(float(reserve_mib), free)
    allocatable = max(0.0, free - float(reserve_mib))

    bar_x = 24
    bar_y = 42
    bar_w = 872
    bar_h = 40

    def _px(mib: float) -> float:
        return round((max(0.0, min(mib, total)) / total) * bar_w, 2)

    w_active = _px(active)
    w_drv = _px(reserved_drv)
    w_alloc = _px(allocatable)
    w_safety = max(0.0, round(bar_w - (w_active + w_drv + w_alloc), 2))
    redline_x = round(bar_x + _px(max(0.0, total - reserve_mib)), 2)

    ticks = [0, 2048, 4096, 6144, 8192, int(round(total))]
    tick_svg = []
    for t in ticks:
        tx = round(bar_x + _px(float(t)), 2)
        anchor = "start" if t == 0 else ("end" if t >= total - 1 else "middle")
        tick_svg.append(
            f'<line x1="{tx}" y1="{bar_y + bar_h}" x2="{tx}" y2="{bar_y + bar_h + 6}" stroke="#475569" stroke-width="1"/>'
            f'<text x="{tx}" y="{bar_y + bar_h + 20}" fill="#94a3b8" font-size="11" text-anchor="{anchor}">{t} MiB</text>'
        )

    return f"""<svg viewBox="0 0 920 144" width="100%" role="img" aria-label="10GB 显存水位堆叠条">
  <defs>
    <clipPath id="vram-bar-clip">
      <rect x="{bar_x}" y="{bar_y}" width="{bar_w}" height="{bar_h}" rx="8" ry="8"/>
    </clipPath>
    <pattern id="safety-hatch" width="8" height="8" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">
      <rect width="8" height="8" fill="#451a03"/>
      <line x1="0" y1="0" x2="0" y2="8" stroke="#f59e0b" stroke-width="2.5" stroke-opacity="0.55"/>
    </pattern>
  </defs>
  <text x="{bar_x}" y="24" fill="#cbd5e1" font-size="13" font-weight="600">实时显存水位分布（总计 {total:.0f} MiB · 已占 {used_total:.0f} MiB · 可安全分配 {allocatable:.0f} MiB）</text>
  <rect x="{bar_x}" y="{bar_y}" width="{bar_w}" height="{bar_h}" rx="8" ry="8" fill="#0f172a" stroke="#334155" stroke-width="1.2"/>
  <g clip-path="url(#vram-bar-clip)">
    <rect x="{bar_x}" y="{bar_y}" width="{w_active}" height="{bar_h}" fill="#38bdf8"/>
    <rect x="{round(bar_x + w_active, 2)}" y="{bar_y}" width="{w_drv}" height="{bar_h}" fill="#818cf8"/>
    <rect x="{round(bar_x + w_active + w_drv, 2)}" y="{bar_y}" width="{w_alloc}" height="{bar_h}" fill="#1e3a5f"/>
    <rect x="{round(bar_x + w_active + w_drv + w_alloc, 2)}" y="{bar_y}" width="{w_safety}" height="{bar_h}" fill="url(#safety-hatch)"/>
  </g>
  <line x1="{redline_x}" y1="{bar_y - 8}" x2="{redline_x}" y2="{bar_y + bar_h + 6}" stroke="#f87171" stroke-width="2" stroke-dasharray="4 3"/>
  <text x="{min(redline_x, bar_x + bar_w - 6)}" y="{bar_y - 12}" fill="#fca5a5" font-size="11" font-weight="600" text-anchor="end">安全红线 {total - reserve_mib:.0f} MiB</text>
  {''.join(tick_svg)}
  <g transform="translate(24, 120)" font-size="12" fill="#cbd5e1">
    <rect x="0" y="-10" width="12" height="12" rx="3" fill="#38bdf8"/>
    <text x="18" y="0">活跃占用 {active:.0f} MiB</text>
    <rect x="175" y="-10" width="12" height="12" rx="3" fill="#818cf8"/>
    <text x="193" y="0">驱动保留 {reserved_drv:.0f} MiB</text>
    <rect x="350" y="-10" width="12" height="12" rx="3" fill="#1e3a5f" stroke="#38bdf8" stroke-width="0.8"/>
    <text x="368" y="0">可安全分配 {allocatable:.0f} MiB</text>
    <rect x="555" y="-10" width="12" height="12" rx="3" fill="url(#safety-hatch)" stroke="#f59e0b" stroke-width="0.8"/>
    <text x="573" y="0">防爆安全余量 {safety_used_slice:.0f} / {reserve_mib} MiB</text>
  </g>
</svg>"""


def _render_process_chart_svg(processes: Sequence[dict[str, Any]]) -> str:
    ranked = [p for p in processes if p.get("used_mib") is not None][:10]
    if not ranked:
        return (
            '<svg viewBox="0 0 920 76" width="100%" role="img" aria-label="进程显存排行">'
            '<rect x="1" y="1" width="918" height="74" rx="8" fill="#0f172a" stroke="#334155"/>'
            '<text x="460" y="42" fill="#94a3b8" font-size="13" text-anchor="middle">'
            "当前驱动模式下进程级显存返回 N/A（无可用细粒度数值），请查看下方进程清单"
            "</text></svg>"
        )

    cat_colors = {
        "ComfyUI": "#a78bfa",
        "ASR": "#34d399",
        "VLM": "#2dd4bf",
        "桌面渲染": "#38bdf8",
        "浏览器": "#fbbf24",
        "游戏": "#fb7185",
        "其他": "#94a3b8",
    }
    max_mib = max(1.0, max(float(p["used_mib"]) for p in ranked))
    row_h = 30
    top_pad = 16
    height = top_pad + len(ranked) * row_h + 16
    bar_start = 260
    bar_max_w = 540

    bars: list[str] = []
    for idx, proc in enumerate(ranked):
        y = top_pad + idx * row_h
        mib = float(proc["used_mib"])
        w = max(4.0, round((mib / max_mib) * bar_max_w, 2))
        cat = str(proc.get("category", "其他"))
        color = cat_colors.get(cat, "#94a3b8")
        label = f"{proc['process_name']} (PID {proc['pid']})"
        if len(label) > 32:
            label = label[:29] + "..."
        bars.append(
            f'<text x="{bar_start - 12}" y="{y + 16}" fill="#e2e8f0" font-size="12" text-anchor="end">{_esc(label)}</text>'
            f'<rect x="{bar_start}" y="{y + 4}" width="{bar_max_w}" height="18" rx="4" fill="#0f172a"/>'
            f'<rect x="{bar_start}" y="{y + 4}" width="{w}" height="18" rx="4" fill="{color}" fill-opacity="0.88"/>'
            f'<text x="{bar_start + bar_max_w + 10}" y="{y + 17}" fill="#cbd5e1" font-size="12">{mib:.1f} MiB · {_esc(cat)}</text>'
        )

    return (
        f'<svg viewBox="0 0 920 {height}" width="100%" role="img" aria-label="Top 10 GPU 进程显存占用">'
        + "".join(bars)
        + "</svg>"
    )


def _render_matrix_heatmap_svg(matrix: dict[str, Any]) -> str:
    models = matrix["models"]
    cells = matrix["cells"]
    n = len(models)
    if n == 0:
        return ""

    left_w = 185
    top_h = 84
    cell_w = 102
    cell_h = 52
    width = left_w + n * cell_w + 24
    height = top_h + n * cell_h + 44

    palette = {
        "safe": ("#064e3b", "#34d399", "#a7f3d0"),
        "tight": ("#1e3a5f", "#38bdf8", "#bae6fd"),
        "reserve_breach": ("#451a03", "#f59e0b", "#fde68a"),
        "oom": ("#4c0519", "#f87171", "#fecdd3"),
    }

    parts: list[str] = []
    # Column headers
    for j, m in enumerate(models):
        cx = left_w + j * cell_w + cell_w / 2
        short = m["display_name"].replace("ComfyUI · ", "")
        parts.append(
            f'<text x="{cx:.1f}" y="38" fill="#e2e8f0" font-size="11.5" font-weight="600" text-anchor="middle">{_esc(short)}</text>'
            f'<text x="{cx:.1f}" y="56" fill="#94a3b8" font-size="10.5" text-anchor="middle">{m["vram_mib"]} MiB</text>'
        )

    # Row headers + cells
    for i, m in enumerate(models):
        cy = top_h + i * cell_h
        short = m["display_name"].replace("ComfyUI · ", "")
        parts.append(
            f'<text x="{left_w - 12}" y="{cy + 23}" fill="#e2e8f0" font-size="12" font-weight="600" text-anchor="end">{_esc(short)}</text>'
            f'<text x="{left_w - 12}" y="{cy + 39}" fill="#94a3b8" font-size="10.5" text-anchor="end">{m["vram_mib"]} MiB · {_esc(m["category"])}</text>'
        )
        for j, cell in enumerate(cells[i]):
            x = left_w + j * cell_w + 3
            y = cy + 3
            cw = cell_w - 6
            ch = cell_h - 6
            bg, stroke, fg = palette.get(cell["level"], ("#1e293b", "#475569", "#e2e8f0"))
            comb_g = cell["combined_mib"] / 1024.0
            hd = cell["headroom_mib"]
            hd_str = f"+{hd:.0f}M" if hd >= 0 else f"{hd:.0f}M"
            dash = ' stroke-dasharray="3 2"' if cell["is_self"] else ""
            parts.append(
                f'<rect x="{x}" y="{y}" width="{cw}" height="{ch}" rx="6" fill="{bg}" stroke="{stroke}" stroke-width="1.2"{dash}/>'
                f'<text x="{x + cw / 2:.1f}" y="{y + 20}" fill="{fg}" font-size="12" font-weight="700" text-anchor="middle">{comb_g:.2f} GiB</text>'
                f'<text x="{x + cw / 2:.1f}" y="{y + 36}" fill="#cbd5e1" font-size="10.5" text-anchor="middle">余量 {hd_str}</text>'
            )

    # Legend
    ly = top_h + n * cell_h + 24
    legend = [
        ("safe", "安全并发 (余量≥1024M)"),
        ("tight", "紧凑并发 (0~1024M)"),
        ("reserve_breach", "触碰安全红线"),
        ("oom", "必爆 10GB OOM"),
    ]
    lx = left_w
    for lvl, label in legend:
        bg, stroke, _ = palette[lvl]
        parts.append(
            f'<rect x="{lx}" y="{ly - 11}" width="13" height="13" rx="3" fill="{bg}" stroke="{stroke}" stroke-width="1.2"/>'
            f'<text x="{lx + 19}" y="{ly}" fill="#cbd5e1" font-size="11.5">{_esc(label)}</text>'
        )
        lx += 168

    return (
        f'<svg viewBox="0 0 {width} {height}" width="100%" role="img" aria-label="模型并发兼容性矩阵热力图">'
        + "".join(parts)
        + "</svg>"
    )


def render_html_report(report_data: dict[str, Any]) -> str:
    """Render offline deep slate-blue HTML report (no external URLs, no pure black, no setInterval)."""
    snap = report_data["snapshot"]
    mem = snap["memory"]
    tel = snap["telemetry"]
    reserve_mib = int(report_data["reserve_mib"])
    allocatable_mib = round(max(0.0, float(mem["free_mib"]) - reserve_mib), 1)
    matrix = report_data["compatibility_matrix"]
    plans = report_data.get("scenario_plans", [])
    bench = report_data.get("benchmark")

    vram_svg = _render_vram_bar_svg(snap, reserve_mib)
    proc_svg = _render_process_chart_svg(snap["processes"])
    matrix_svg = _render_matrix_heatmap_svg(matrix)

    # Category summary badges
    cat_totals: dict[str, float] = {}
    cat_counts: dict[str, int] = {}
    for p in snap["processes"]:
        cat = str(p.get("category", "其他"))
        cat_counts[cat] = cat_counts.get(cat, 0) + 1
        if p.get("used_mib") is not None:
            cat_totals[cat] = cat_totals.get(cat, 0.0) + float(p["used_mib"])

    cat_badges_html = "".join(
        f'<span class="pill">{_esc(cat)} · {cnt} 进程'
        + (f" ({cat_totals[cat]:.0f} MiB)" if cat in cat_totals else "")
        + "</span>"
        for cat, cnt in sorted(cat_counts.items(), key=lambda kv: (-cat_totals.get(kv[0], 0.0), -kv[1]))
    )

    # Process rows
    proc_rows_html = []
    for p in snap["processes"]:
        used_str = f"{p['used_mib']:.1f} MiB" if p.get("used_mib") is not None else "N/A"
        src_map = {
            "nvml": "NVML",
            "wddm_pdh": "WDDM PDH",
            "nvml_unavailable": "WDDM N/A",
            "nvidia_smi": "nvidia-smi",
            "nvidia_smi_na": "N/A",
        }
        src_label = src_map.get(str(p.get("mem_source", "")), str(p.get("mem_source", "")))
        proc_rows_html.append(
            "<tr>"
            f'<td class="mono">{int(p["pid"])}</td>'
            f'<td class="strong">{_esc(p["process_name"])}</td>'
            f'<td><span class="tag">{_esc(p["category"])}</span></td>'
            f'<td class="mono">{_esc(p["type"])}</td>'
            f'<td class="mono right">{_esc(used_str)}</td>'
            f'<td class="muted">{_esc(src_label)}</td>'
            f'<td class="mono path-cell">{_esc(p.get("sanitized_path") or "—")}</td>'
            "</tr>"
        )
    if not proc_rows_html:
        proc_rows_html.append('<tr><td colspan="7" class="muted center">当前未检测到活跃 GPU 进程</td></tr>')

    # Scenario plan cards
    plan_cards_html = []
    status_meta = {
        "ALLOW": ("badge-ok", "可并发放行"),
        "EVICT_REQUIRED": ("badge-warn", "需先卸载旧模型"),
        "RESERVE_BREACH": ("badge-warn", "触碰安全红线 · 需错峰"),
        "OOM_CONFLICT": ("badge-err", "撞 10GB 红线 · 必须错峰"),
    }
    for sp in plans:
        ev = sp["evaluation"]
        badge_cls, badge_txt = status_meta.get(ev["status"], ("badge-warn", ev["status"]))
        want_names = " + ".join(m["display_name"] for m in sp["request"]["want"])
        phase_items = []
        for ph in sp["staged_schedule"]:
            m_str = " + ".join(f'{m["display_name"]} ({m["vram_mib"]}M)' for m in ph["models"])
            unload_str = ""
            if ph.get("unload_after_phase"):
                u_names = " → ".join(u["display_name"] for u in ph["unload_after_phase"])
                unload_str = f'<div class="phase-sub">阶段后卸载顺序：{_esc(u_names)}</div>'
            reclaim_str = ""
            if ph.get("requires_background_reclaim_mib", 0) > 0:
                reclaim_str = (
                    f'<div class="phase-warn">单模型超出当前可分配预算，建议先释放后台显存 ≥ '
                    f'{ph["requires_background_reclaim_mib"]:.0f} MiB</div>'
                )
            phase_items.append(
                '<div class="phase-item">'
                f'<div class="phase-head">阶段 {ph["phase"]}：{_esc(m_str)}</div>'
                f'<div class="phase-sub">预计峰值 {ph["phase_peak_mib"]:.0f} MiB · 阶段余量 {ph["phase_headroom_mib"]:+.0f} MiB</div>'
                f"{unload_str}{reclaim_str}"
                "</div>"
            )
        plan_cards_html.append(
            '<div class="plan-card">'
            '<div class="plan-top">'
            f'<div class="plan-title">{_esc(want_names)}</div>'
            f'<span class="badge {badge_cls}">{_esc(badge_txt)}</span>'
            "</div>"
            '<div class="plan-metrics">'
            f'<span>需求合计 <strong>{sp["request"]["want_total_mib"]} MiB</strong></span>'
            f'<span>预计峰值 <strong>{ev["projected_peak_mib"]:.0f} MiB</strong></span>'
            f'<span>相对安全线余量 <strong>{ev["headroom_mib"]:+.0f} MiB</strong></span>'
            f'<span>排程阶段 <strong>{ev["phase_count"]}</strong></span>'
            "</div>"
            f'<div class="phase-list">{"".join(phase_items)}</div>'
            "</div>"
        )

    bench_banner = ""
    if bench and bench.get("nvml_native", {}).get("available"):
        nv = bench["nvml_native"]
        sm = bench.get("nvidia_smi", {})
        sp_txt = f'{bench["speedup_factor"]}x' if bench.get("speedup_factor") else "N/A"
        smi_txt = f'{sm["avg_ms"]} ms' if sm.get("available") else "不可用"
        bench_banner = (
            '<div class="bench-strip">'
            f'<span>原生 nvml.dll 均值：<strong>{nv["avg_ms"]} ms</strong>（{nv["rounds"]} 轮）</span>'
            f'<span>nvidia-smi.exe 均值：<strong>{_esc(smi_txt)}</strong></span>'
            f'<span>实测加速比：<strong class="accent">{_esc(sp_txt)}</strong></span>'
            "</div>"
        )

    temp_str = f'{tel["temperature_c"]} °C' if tel.get("temperature_c") is not None else "N/A"
    pwr_str = f'{tel["power_draw_w"]} W' if tel.get("power_draw_w") is not None else "N/A"
    pwr_lim = f' / {tel["power_limit_w"]} W' if tel.get("power_limit_w") is not None else ""
    util_gpu = f'{tel["gpu_util_pct"]}%' if tel.get("gpu_util_pct") is not None else "N/A"
    util_mem = f'{tel["mem_ctrl_util_pct"]}%' if tel.get("mem_ctrl_util_pct") is not None else "N/A"

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>VRAM Orchestrator · {_esc(snap["gpu_name"])} 显存全景报告</title>
<style>
  :root {{
    --bg: #0f172a;
    --card: #162033;
    --elev: #1e293b;
    --border: #334155;
    --text: #f1f5f9;
    --muted: #94a3b8;
    --accent: #38bdf8;
    --ok: #34d399;
    --warn: #fbbf24;
    --err: #f87171;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    padding: 24px 20px 44px;
    background: var(--bg);
    color: var(--text);
    font-family: "Segoe UI", "PingFang SC", "Microsoft YaHei", system-ui, sans-serif;
    line-height: 1.5;
  }}
  .wrap {{ max-width: 1120px; margin: 0 auto; }}
  .header {{
    background: linear-gradient(135deg, #162033 0%, #1e293b 100%);
    border: 1px solid var(--border);
    border-radius: 14px;
    padding: 20px 24px;
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: center;
    gap: 14px;
    margin-bottom: 18px;
  }}
  .title {{ font-size: 20px; font-weight: 700; letter-spacing: 0.2px; margin: 0 0 4px; }}
  .subtitle {{ color: var(--muted); font-size: 13px; }}
  .meta-pills {{ display: flex; flex-wrap: wrap; gap: 8px; }}
  .pill {{
    display: inline-flex;
    align-items: center;
    padding: 4px 10px;
    border-radius: 999px;
    background: var(--elev);
    border: 1px solid var(--border);
    font-size: 12px;
    color: #cbd5e1;
  }}
  .pill.accent {{ border-color: #0284c7; color: #7dd3fc; background: #0c2640; }}
  .kpi-grid {{
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
    gap: 14px;
    margin-bottom: 18px;
  }}
  .kpi {{
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 16px 18px;
  }}
  .kpi-label {{ color: var(--muted); font-size: 12.5px; margin-bottom: 6px; }}
  .kpi-value {{ font-size: 24px; font-weight: 700; color: var(--text); }}
  .kpi-sub {{ color: var(--muted); font-size: 12px; margin-top: 4px; }}
  .card {{
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 14px;
    padding: 18px 20px;
    margin-bottom: 18px;
  }}
  .card h2 {{
    font-size: 15.5px;
    font-weight: 700;
    margin: 0 0 12px;
    color: #e2e8f0;
    display: flex;
    justify-content: space-between;
    align-items: center;
    flex-wrap: wrap;
    gap: 8px;
  }}
  .card h2 small {{ font-weight: 400; color: var(--muted); font-size: 12px; }}
  .bench-strip {{
    background: var(--elev);
    border: 1px solid #1d4ed8;
    border-radius: 10px;
    padding: 10px 16px;
    margin-bottom: 18px;
    display: flex;
    flex-wrap: wrap;
    gap: 20px;
    font-size: 13px;
    color: #cbd5e1;
  }}
  .accent {{ color: var(--accent); }}
  .svg-box {{ overflow-x: auto; }}
  .cat-bar {{ display: flex; flex-wrap: wrap; gap: 8px; margin: 10px 0 14px; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 12.5px; }}
  th {{
    text-align: left;
    color: var(--muted);
    font-weight: 600;
    padding: 9px 10px;
    border-bottom: 1px solid var(--border);
    background: #131d2f;
  }}
  td {{ padding: 8px 10px; border-bottom: 1px solid #243247; vertical-align: middle; }}
  tr:hover td {{ background: var(--elev); }}
  .mono {{ font-family: ui-monospace, SFMono-Regular, Consolas, monospace; }}
  .right {{ text-align: right; }}
  .center {{ text-align: center; }}
  .strong {{ font-weight: 600; color: #f8fafc; }}
  .muted {{ color: var(--muted); }}
  .path-cell {{ max-width: 340px; word-break: break-all; color: #94a3b8; font-size: 11.5px; }}
  .tag {{
    display: inline-block;
    padding: 2px 8px;
    border-radius: 6px;
    background: var(--elev);
    border: 1px solid var(--border);
    font-size: 11.5px;
    color: #cbd5e1;
  }}
  .plan-grid {{
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(320px, 1fr));
    gap: 14px;
  }}
  .plan-card {{
    background: var(--elev);
    border: 1px solid var(--border);
    border-radius: 11px;
    padding: 14px 16px;
  }}
  .plan-top {{ display: flex; justify-content: space-between; align-items: flex-start; gap: 10px; margin-bottom: 8px; }}
  .plan-title {{ font-weight: 700; font-size: 14px; color: #f8fafc; }}
  .badge {{
    flex-shrink: 0;
    font-size: 11.5px;
    font-weight: 600;
    padding: 3px 9px;
    border-radius: 999px;
  }}
  .badge-ok {{ background: #064e3b; color: #a7f3d0; border: 1px solid #10b981; }}
  .badge-warn {{ background: #451a03; color: #fde68a; border: 1px solid #f59e0b; }}
  .badge-err {{ background: #4c0519; color: #fecdd3; border: 1px solid #f43f5e; }}
  .plan-metrics {{ display: flex; flex-wrap: wrap; gap: 12px; font-size: 12px; color: var(--muted); margin-bottom: 10px; }}
  .plan-metrics strong {{ color: #e2e8f0; }}
  .phase-item {{
    background: var(--card);
    border-left: 3px solid var(--accent);
    border-radius: 6px;
    padding: 8px 10px;
    margin-top: 6px;
    font-size: 12px;
  }}
  .phase-head {{ font-weight: 600; color: #e2e8f0; }}
  .phase-sub {{ color: var(--muted); margin-top: 2px; }}
  .phase-warn {{ color: #fde68a; margin-top: 4px; font-weight: 500; }}
  .footer {{
    text-align: center;
    color: var(--muted);
    font-size: 11.5px;
    margin-top: 20px;
  }}
</style>
</head>
<body>
<div class="wrap">
  <div class="header">
    <div>
      <h1 class="title">RTX 3080 显存直连编排与防爆 OOM 全景报告</h1>
      <div class="subtitle">{_esc(snap["gpu_name"])} · 驱动 {_esc(snap["driver_version"])} · 采集时间 {_esc(snap["timestamp_utc"])} · 严格只读快照</div>
    </div>
    <div class="meta-pills">
      <span class="pill accent">后端：{_esc(snap["backend"])}</span>
      <span class="pill">NVML 采样：{snap.get("nvml_sample_ms", snap["sample_ms"])} ms</span>
      <span class="pill">安全余量：{reserve_mib} MiB</span>
    </div>
  </div>

  {bench_banner}

  <div class="kpi-grid">
    <div class="kpi">
      <div class="kpi-label">已用显存 / 总显存</div>
      <div class="kpi-value">{mem["used_total_mib"]:.0f} <span style="font-size:14px;color:#94a3b8">/ {mem["total_mib"]:.0f} MiB</span></div>
      <div class="kpi-sub">占比 {mem["utilization_pct"]}%（活跃 {mem["active_used_mib"]:.0f} + 驱动保留 {mem["driver_reserved_mib"]:.0f}）</div>
    </div>
    <div class="kpi">
      <div class="kpi-label">可安全分配净预算</div>
      <div class="kpi-value" style="color:#34d399">{allocatable_mib:.0f} <span style="font-size:14px;color:#94a3b8">MiB</span></div>
      <div class="kpi-sub">物理空闲 {mem["free_mib"]:.0f} MiB − 安全余量 {reserve_mib} MiB</div>
    </div>
    <div class="kpi">
      <div class="kpi-label">核心温度 &amp; 实时功耗</div>
      <div class="kpi-value">{_esc(temp_str)}</div>
      <div class="kpi-sub">功耗 {_esc(pwr_str)}{_esc(pwr_lim)}</div>
    </div>
    <div class="kpi">
      <div class="kpi-label">GPU / 显存控制器负载</div>
      <div class="kpi-value">{_esc(util_gpu)} <span style="font-size:14px;color:#94a3b8">/ {_esc(util_mem)}</span></div>
      <div class="kpi-sub">GPU 关联进程数：{snap["process_count"]} 个</div>
    </div>
  </div>

  <div class="card">
    <h2>显存水位与 10GB 防爆安全红线 <small>安全上限 {mem["total_mib"] - reserve_mib:.0f} MiB</small></h2>
    <div class="svg-box">{vram_svg}</div>
  </div>

  <div class="card">
    <h2>模型并发兼容性矩阵热力图 <small>基于实时可分配预算 {allocatable_mib:.0f} MiB · 可并发对 {matrix["summary"]["safe_pairs"] + matrix["summary"]["tight_pairs"]}/{matrix["summary"]["total_unique_pairs"]}</small></h2>
    <div class="svg-box">{matrix_svg}</div>
  </div>

  <div class="card">
    <h2>多模型编排与错峰排程预演 <small>只读规划，不执行任何进程终止或服务拉起</small></h2>
    <div class="plan-grid">{"".join(plan_cards_html)}</div>
  </div>

  <div class="card">
    <h2>活跃 GPU 进程占用排行 <small>进程路径已脱敏 · 零命令行读取</small></h2>
    <div class="cat-bar">{cat_badges_html}</div>
    <div class="svg-box" style="margin-bottom:14px">{proc_svg}</div>
    <div style="overflow-x:auto">
      <table>
        <thead>
          <tr>
            <th>PID</th>
            <th>进程名</th>
            <th>分类</th>
            <th>上下文</th>
            <th class="right">显存占用</th>
            <th>数据来源</th>
            <th>脱敏路径</th>
          </tr>
        </thead>
        <tbody>{"".join(proc_rows_html)}</tbody>
      </table>
    </div>
  </div>

  <div class="footer">
    VRAM Orchestrator v{_esc(VERSION)} · Pure Python 3.12 Stdlib + Native NVML ctypes · Offline Self-Contained Report
  </div>
</div>
</body>
</html>
"""


def build_full_report_payload(
    snapshot: dict[str, Any],
    profiles: dict[str, ModelProfile],
    reserve_mib: int = 768,
    tight_headroom_mib: int = 1024,
    custom_want: Sequence[str] = (),
    benchmark: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Assemble full structured report payload (JSON + HTML source data)."""
    matrix = build_compatibility_matrix(
        snapshot=snapshot,
        profiles=profiles,
        reserve_mib=reserve_mib,
        tight_headroom_mib=tight_headroom_mib,
    )

    scenario_sets: list[list[str]] = []
    if custom_want:
        scenario_sets.append(parse_model_list(custom_want))

    defaults = [
        ["comfyui_birefnet", "qwen3_asr_1.7b"],
        ["comfyui_birefnet", "sensevoice_small"],
        ["qwen3_vl_2b", "paddleocr_vl", "sensevoice_small"],
        ["comfyui_flux_fp8"],
    ]
    for s in defaults:
        if all(k in profiles for k in s) and s not in scenario_sets:
            scenario_sets.append(s)

    plans = [
        build_vram_plan(
            snapshot=snapshot,
            want_keys=s,
            profiles=profiles,
            reserve_mib=reserve_mib,
            tight_headroom_mib=tight_headroom_mib,
        )
        for s in scenario_sets
    ]

    return {
        "schema_version": "1.0",
        "tool_version": VERSION,
        "generated_utc": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "reserve_mib": reserve_mib,
        "snapshot": snapshot,
        "compatibility_matrix": matrix,
        "scenario_plans": plans,
        "benchmark": benchmark,
    }


# ---------------------------------------------------------------------------
# Human-Readable Formatters & CLI Entrypoint
# ---------------------------------------------------------------------------


def _format_status_text(snap: dict[str, Any], reserve_mib: int) -> str:
    mem = snap["memory"]
    tel = snap["telemetry"]
    alloc = max(0.0, float(mem["free_mib"]) - reserve_mib)
    lines = [
        f"GPU[{snap['gpu_index']}]: {snap['gpu_name']} (Driver {snap['driver_version']})",
        f"Backend: {snap['backend']} | Sample: {snap['sample_ms']} ms",
        f"VRAM: {mem['used_total_mib']:.1f} / {mem['total_mib']:.1f} MiB ({mem['utilization_pct']}%) "
        f"[active={mem['active_used_mib']:.1f}, driver_reserved={mem['driver_reserved_mib']:.1f}, free={mem['free_mib']:.1f}]",
        f"Safe Allocatable (reserve={reserve_mib} MiB): {alloc:.1f} MiB",
        f"Telemetry: temp={tel['temperature_c']}C, power={tel['power_draw_w']}W/{tel['power_limit_w']}W, "
        f"util_gpu={tel['gpu_util_pct']}%, util_mem={tel['mem_ctrl_util_pct']}%",
        f"Processes ({snap['process_count']}):",
    ]
    for p in snap["processes"][:15]:
        u = f"{p['used_mib']:.1f} MiB" if p["used_mib"] is not None else "N/A"
        lines.append(
            f"  PID {p['pid']:>6} | {p['process_name']:<28} | {p['category']:<6} | {p['type']:<3} | {u:>10} ({p['mem_source']})"
        )
    return "\n".join(lines)


def _format_plan_text(plan: dict[str, Any]) -> str:
    b = plan["budget"]
    ev = plan["evaluation"]
    req = plan["request"]
    want_str = ", ".join(f"{m['key']}({m['vram_mib']}M)" for m in req["want"])
    lines = [
        f"GPU: {plan['gpu_name']} ({plan['backend']})",
        f"Budget: free={b['free_mib']:.1f} MiB, reserve={b['reserve_mib']} MiB -> allocatable={b['allocatable_mib']:.1f} MiB",
        f"Want: {want_str} (total={req['want_total_mib']} MiB, additional={req['additional_needed_mib']} MiB)",
        f"Verdict: {ev['status']} ({ev['advisory']}) | can_coexist={ev['can_coexist']} | "
        f"projected_peak={ev['projected_peak_mib']:.1f} MiB | headroom={ev['headroom_mib']:+.1f} MiB",
    ]
    if plan["evict_actions"]:
        lines.append("Recommended Evictions (active non-target models):")
        for a in plan["evict_actions"]:
            lines.append(
                f"  [{a['order']}] unload {a['model']} (pri={a['priority']}, +{a['freed_mib']} MiB -> allocatable={a['allocatable_after_mib']} MiB)"
            )
    lines.append(f"Schedule ({len(plan['staged_schedule'])} phase(s)):")
    for ph in plan["staged_schedule"]:
        m_txt = ", ".join(f"{m['key']}({m['vram_mib']}M)" for m in ph["models"])
        lines.append(
            f"  Phase {ph['phase']} [{ph['mode']}]: {m_txt} | peak={ph['phase_peak_mib']} MiB | headroom={ph['phase_headroom_mib']:+.1f} MiB"
        )
        if ph.get("unload_after_phase"):
            u_txt = " -> ".join(f"{u['model']}({u['freed_mib']}M)" for u in ph["unload_after_phase"])
            lines.append(f"    Unload after phase: {u_txt}")
    return "\n".join(lines)


def _format_bench_text(bench: dict[str, Any]) -> str:
    nv = bench["nvml_native"]
    sm = bench["nvidia_smi"]
    lines = ["VRAM Telemetry Benchmark (Native nvml.dll vs nvidia-smi.exe):"]
    if nv.get("available"):
        lines.append(
            f"  Native nvml.dll ({nv['rounds']} rounds): avg={nv['avg_ms']} ms | "
            f"median={nv['median_ms']} ms | p95={nv['p95_ms']} ms | min={nv['min_ms']} ms | max={nv['max_ms']} ms | init={nv['init_ms']} ms"
        )
    else:
        lines.append(f"  Native nvml.dll: unavailable ({nv.get('error', '')})")
    if sm.get("available"):
        lines.append(
            f"  nvidia-smi.exe  ({sm['rounds']} rounds): avg={sm['avg_ms']} ms | "
            f"median={sm['median_ms']} ms | min={sm['min_ms']} ms | max={sm['max_ms']} ms"
        )
    else:
        lines.append(f"  nvidia-smi.exe: unavailable ({sm.get('error', '')})")
    lines.append(f"  Speedup Factor: {bench['speedup_factor']}x")
    return "\n".join(lines)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="vram_orch.py",
        description="Native NVML GPU VRAM Probe, FFD Staged Planner & OOM Guard (strictly read-only).",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    # status
    p_status = sub.add_parser("status", help="Read live GPU memory, telemetry, and classified processes.")
    p_status.add_argument("--gpu", type=int, default=0)
    p_status.add_argument("--reserve-mib", type=int, default=None)
    p_status.add_argument("--profiles", type=str, default=None)
    p_status.add_argument("--no-wddm-pdh", action="store_true")
    p_status.add_argument("--json", action="store_true")

    # plan
    p_plan = sub.add_parser("plan", help="Forecast VRAM fit & generate staged eviction/coexistence plan.")
    p_plan.add_argument("--want", required=True, help="Comma-separated model keys to run.")
    p_plan.add_argument("--active", default="", help="Optional comma-separated currently loaded model keys.")
    p_plan.add_argument("--gpu", type=int, default=0)
    p_plan.add_argument("--reserve-mib", type=int, default=None)
    p_plan.add_argument("--profiles", type=str, default=None)
    p_plan.add_argument("--no-wddm-pdh", action="store_true")
    p_plan.add_argument("--json", action="store_true")

    # guard-check
    p_guard = sub.add_parser("guard-check", help="OOM gate check: exits 0 if safe to coexist, 2 if conflict.")
    p_guard.add_argument("--want", required=True, help="Comma-separated model keys to guard-check.")
    p_guard.add_argument("--active", default="", help="Optional comma-separated currently loaded model keys.")
    p_guard.add_argument("--gpu", type=int, default=0)
    p_guard.add_argument("--reserve-mib", type=int, default=None)
    p_guard.add_argument("--profiles", type=str, default=None)
    p_guard.add_argument("--no-wddm-pdh", action="store_true")
    p_guard.add_argument("--json", action="store_true")

    # matrix
    p_mat = sub.add_parser("matrix", help="Print pairwise model coexistence compatibility matrix.")
    p_mat.add_argument("--gpu", type=int, default=0)
    p_mat.add_argument("--reserve-mib", type=int, default=None)
    p_mat.add_argument("--profiles", type=str, default=None)
    p_mat.add_argument("--json", action="store_true")

    # bench
    p_bench = sub.add_parser("bench", help="Benchmark native nvml.dll vs nvidia-smi.exe.")
    p_bench.add_argument("--rounds", type=int, default=20)
    p_bench.add_argument("--smi-rounds", type=int, default=3)
    p_bench.add_argument("--gpu", type=int, default=0)
    p_bench.add_argument("--json", action="store_true")

    # report
    p_rep = sub.add_parser("report", help="Generate offline deep slate-blue HTML & JSON VRAM report.")
    p_rep.add_argument("--html", default="state/vram-report.html")
    p_rep.add_argument("--json-out", default="state/vram-report.json")
    p_rep.add_argument("--want", default="", help="Optional comma-separated model keys to highlight in report.")
    p_rep.add_argument("--with-bench", action="store_true", help="Include live nvml vs nvidia-smi benchmark strip.")
    p_rep.add_argument("--bench-rounds", type=int, default=20)
    p_rep.add_argument("--gpu", type=int, default=0)
    p_rep.add_argument("--reserve-mib", type=int, default=None)
    p_rep.add_argument("--profiles", type=str, default=None)
    p_rep.add_argument("--no-wddm-pdh", action="store_true")
    p_rep.add_argument("--json", action="store_true")

    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    snapshot_provider: Callable[..., dict[str, Any]] | None = None,
    bench_provider: Callable[..., dict[str, Any]] | None = None,
) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    parser = build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    snap_fn = snapshot_provider if snapshot_provider is not None else collect_gpu_snapshot
    bench_fn = bench_provider if bench_provider is not None else run_benchmark

    try:
        if args.command == "bench":
            result = bench_fn(rounds=args.rounds, smi_rounds=args.smi_rounds, gpu_index=args.gpu)
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                print(_format_bench_text(result))
            return 0 if result["nvml_native"].get("available") or result["nvidia_smi"].get("available") else 1

        meta, profiles = load_model_profiles(getattr(args, "profiles", None))
        reserve_mib = args.reserve_mib if getattr(args, "reserve_mib", None) is not None else meta["reserve_mib"]
        tight_mib = meta["tight_headroom_mib"]

        if args.command == "status":
            snap = snap_fn(gpu_index=args.gpu, enrich_wddm_pdh=not args.no_wddm_pdh)
            snap["reserve_mib"] = reserve_mib
            snap["allocatable_mib"] = round(max(0.0, float(snap["memory"]["free_mib"]) - reserve_mib), 1)
            if args.json:
                print(json.dumps(snap, ensure_ascii=False, indent=2))
            else:
                print(_format_status_text(snap, reserve_mib))
            return 0

        if args.command in ("plan", "guard-check"):
            snap = snap_fn(gpu_index=args.gpu, enrich_wddm_pdh=not args.no_wddm_pdh)
            plan = build_vram_plan(
                snapshot=snap,
                want_keys=parse_model_list(args.want),
                profiles=profiles,
                reserve_mib=reserve_mib,
                tight_headroom_mib=tight_mib,
                active_keys=parse_model_list(args.active),
            )
            if args.json:
                print(json.dumps(plan, ensure_ascii=False, indent=2))
            else:
                print(_format_plan_text(plan))
            if args.command == "guard-check":
                return 0 if plan["evaluation"]["can_coexist"] else 2
            return 0

        if args.command == "matrix":
            snap = snap_fn(gpu_index=args.gpu, enrich_wddm_pdh=False)
            matrix = build_compatibility_matrix(
                snapshot=snap,
                profiles=profiles,
                reserve_mib=reserve_mib,
                tight_headroom_mib=tight_mib,
            )
            if args.json:
                print(json.dumps(matrix, ensure_ascii=False, indent=2))
            else:
                s = matrix["summary"]
                print(
                    f"Matrix allocatable={matrix['allocatable_mib']} MiB | "
                    f"safe={s['safe_pairs']} tight={s['tight_pairs']} conflict={s['conflict_pairs']}"
                )
            return 0

        if args.command == "report":
            snap = snap_fn(gpu_index=args.gpu, enrich_wddm_pdh=not args.no_wddm_pdh)
            bench_data = (
                bench_fn(rounds=args.bench_rounds, smi_rounds=3, gpu_index=args.gpu)
                if args.with_bench
                else None
            )
            payload = build_full_report_payload(
                snapshot=snap,
                profiles=profiles,
                reserve_mib=reserve_mib,
                tight_headroom_mib=tight_mib,
                custom_want=parse_model_list(args.want),
                benchmark=bench_data,
            )

            html_path = Path(args.html)
            json_path = Path(args.json_out)
            html_path.parent.mkdir(parents=True, exist_ok=True)
            json_path.parent.mkdir(parents=True, exist_ok=True)

            html_text = render_html_report(payload)
            html_path.write_text(html_text, encoding="utf-8")
            json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

            summary = {
                "ok": True,
                "html_out": sanitize_path(html_path.resolve()),
                "json_out": sanitize_path(json_path.resolve()),
                "html_bytes": len(html_text.encode("utf-8")),
                "json_bytes": json_path.stat().st_size,
                "gpu_name": snap["gpu_name"],
                "backend": snap["backend"],
                "free_mib": snap["memory"]["free_mib"],
                "allocatable_mib": payload["compatibility_matrix"]["allocatable_mib"],
                "process_count": snap["process_count"],
            }
            if args.json:
                print(json.dumps(summary, ensure_ascii=False, indent=2))
            else:
                print(
                    f"Report generated: HTML={summary['html_out']} ({summary['html_bytes']} B), "
                    f"JSON={summary['json_out']} ({summary['json_bytes']} B)"
                )
            return 0

    except ValueError as exc:
        err = {"error": sanitize_text(str(exc)), "exit_code": 1}
        if getattr(args, "json", False):
            print(json.dumps(err, ensure_ascii=False))
        else:
            print(f"ERROR: {err['error']}", file=sys.stderr)
        return 1
    except Exception as exc:
        err = {"error": sanitize_text(f"{type(exc).__name__}: {exc}"), "exit_code": 1}
        if getattr(args, "json", False):
            print(json.dumps(err, ensure_ascii=False))
        else:
            print(f"ERROR: {err['error']}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
