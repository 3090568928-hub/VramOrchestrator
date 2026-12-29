# Changelog

## 1.0.0 - 2026-12-29

### Added
- **Direct Native NVML Binding (`NvmlDirectDriver`)**: pure `ctypes` binding supporting Windows (`nvml.dll`) and Linux (`libnvidia-ml.so.1`) with versioned symbol fallback (`v3 -> v2 -> v1`), `nvidia-smi` graceful fallback, and optional read-only Windows WDDM PDH per-process dedicated memory enrichment.
- **VRAM Budget Planner & FFD Staged Scheduler (`build_vram_plan`)**: evaluates `ALLOW` (`COMFORTABLE` / `TIGHT_HEADROOM`), `RESERVE_BREACH`, `EVICT_REQUIRED`, and `OOM_CONFLICT`; generates priority-aware eviction order and First-Fit-Decreasing staged phases.
- **Pairwise Coexistence Matrix (`build_compatibility_matrix`)**: symmetric NxN compatibility matrix across configured model profiles.
- **CLI & Offline HTML Report**: `status`, `plan`, `guard-check` (exit `0` safe / `2` conflict / `1` error), `matrix`, `bench`, and `report` (deep slate-blue self-contained SVG HTML, zero CDN, XSS-safe, path/user/SID redaction).
- **Generic Example Profiles (`model_profiles.example.json`)**: `sdxl_base`, `flux_fp8`, `birefnet`, `whisper_large`, `qwen_asr_1.7b`, `qwen_vl_2b`, `sensevoice_small`, `llama3_8b_q4`.
- **Cross-Platform GPU-Free CI** (`ubuntu-latest` + `windows-latest`, Python 3.12), 22+ mock offline unit tests, and 4 generic structural privacy tests.
