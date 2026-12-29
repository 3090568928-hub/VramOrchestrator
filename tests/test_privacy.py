"""Generic structural privacy & repository hygiene gate (zero personal literals)."""

from __future__ import annotations

import os
import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

_SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", ".venv", "dist", "build", "state"}
_TEXT_EXTS = {
    ".py",
    ".md",
    ".txt",
    ".toml",
    ".yml",
    ".yaml",
    ".json",
    ".cfg",
    ".ini",
    ".gitignore",
}
_FORBIDDEN_BINARY_EXTS = {".exe", ".dll", ".pyd", ".pyc", ".pyo", ".vbs", ".ico", ".bat", ".so"}

_GENERIC_HOSTNAME_RE = re.compile(r"\bDESKTOP-[A-Z0-9]{7}\b")
_RFC1918_IPV4_RE = re.compile(
    r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|"
    r"192\.168\.\d{1,3}\.\d{1,3}|"
    r"172\.(?:1[6-9]|2\d|3[0-1])\.\d{1,3}\.\d{1,3})\b"
)
_USER_PROFILE_PATH_RE = re.compile(r"(?i)[A-Z]:\\Users\\[^\\/:*?\"<>|\s]+")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")
_ALLOWED_EMAIL_DOMAINS = {"example.com", "example.org", "example.net", "users.noreply.github.com"}


def _iter_repo_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for p in root.rglob("*"):
        if any(part in _SKIP_DIRS for part in p.parts):
            continue
        if p.is_file():
            files.append(p)
    return sorted(files)


def _load_runtime_denylist(root: Path) -> list[str]:
    terms: list[str] = []
    env_raw = os.environ.get("VRAMORCH_PRIVACY_DENYLIST", "")
    for item in env_raw.split(","):
        s = item.strip()
        if s:
            terms.append(s)
    denylist_file = root / ".privacy-denylist"
    if denylist_file.is_file():
        for line in denylist_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            s = line.strip()
            if s and not s.startswith("#"):
                terms.append(s)
    return terms


class TestPrivacyAndHygiene(unittest.TestCase):
    def test_no_forbidden_binaries_or_scripts(self) -> None:
        bad = [
            str(p.relative_to(REPO_ROOT))
            for p in _iter_repo_files(REPO_ROOT)
            if p.suffix.lower() in _FORBIDDEN_BINARY_EXTS
        ]
        self.assertEqual(bad, [], f"Forbidden binary/script files found: {bad}")

    def test_no_generic_private_hostnames_ips_or_user_paths(self) -> None:
        hits: list[str] = []
        for p in _iter_repo_files(REPO_ROOT):
            if p.name in ("LICENSE", ".gitignore") or p.suffix.lower() in _TEXT_EXTS:
                text = p.read_text(encoding="utf-8", errors="ignore")
                rel = str(p.relative_to(REPO_ROOT))
                if _GENERIC_HOSTNAME_RE.search(text):
                    hits.append(f"{rel}: hostname pattern")
                if _RFC1918_IPV4_RE.search(text):
                    hits.append(f"{rel}: RFC1918 IPv4")
                for m in _USER_PROFILE_PATH_RE.finditer(text):
                    if not m.group(0).lower().endswith(("\\<name>", "\\<user>")):
                        hits.append(f"{rel}: concrete user profile path")
        self.assertEqual(hits, [], f"Structural privacy hits: {hits}")

    def test_no_private_email_addresses(self) -> None:
        hits: list[str] = []
        for p in _iter_repo_files(REPO_ROOT):
            if p.name == "LICENSE" or p.suffix.lower() in _TEXT_EXTS:
                text = p.read_text(encoding="utf-8", errors="ignore")
                for m in _EMAIL_RE.finditer(text):
                    domain = m.group(1).lower()
                    if domain not in _ALLOWED_EMAIL_DOMAINS:
                        hits.append(f"{p.relative_to(REPO_ROOT)}: disallowed email domain ({domain})")
        self.assertEqual(hits, [], f"Disallowed emails: {hits}")

    def test_runtime_denylist_extension_clean(self) -> None:
        terms = _load_runtime_denylist(REPO_ROOT)
        if not terms:
            self.assertNotIn("SYNTHETIC_FORBIDDEN_MARKER", "VramOrchestrator clean repo text")
            return
        hits: list[str] = []
        for p in _iter_repo_files(REPO_ROOT):
            if p.name == "LICENSE" or p.suffix.lower() in _TEXT_EXTS:
                low = p.read_text(encoding="utf-8", errors="ignore").lower()
                for t in terms:
                    if t.lower() in low:
                        hits.append(f"{p.relative_to(REPO_ROOT)}: denylist match")
        self.assertEqual(hits, [], f"Runtime denylist hits: {hits}")


if __name__ == "__main__":
    unittest.main()
