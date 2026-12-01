#!/usr/bin/env python3
"""
MP4Vault v4 Explorer TUI
Professional terminal app for hiding encrypted files inside video files.

Design:
    output_video = carrier_video + encrypted_capsule + public_footer + trailer

Extraction requires only:
    1. the vault video
    2. the passphrase

No offset key is required. The public footer only stores recovery parameters.
The original filename, file size, SHA-256, user note, and payload bytes are
inside the encrypted capsule.

Dependency:
    Universal crypto backend: Python cryptography if available; otherwise system OpenSSL CLI.
"""

from __future__ import annotations

import atexit
import base64
import getpass
import hashlib
import hmac
import json
import mimetypes
import os
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import textwrap
import time
import unicodedata
import uuid
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import BinaryIO, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

# Universal crypto backend.
# - Desktop/server: use Python `cryptography` if it is already installed.
# - Termux/Android: avoid building `cryptography`; fall back to system OpenSSL CLI.
# - The vault file format stays identical: AES-256-CTR + HMAC-SHA256 + scrypt.
try:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    _CRYPTOGRAPHY_IMPORT_ERROR = None
except Exception as _crypto_exc:  # pragma: no cover - environment dependent
    Cipher = algorithms = modes = None  # type: ignore[assignment]
    _CRYPTOGRAPHY_IMPORT_ERROR = _crypto_exc


APP_NAME = "MP4Vault"
APP_TITLE = "MP4 VAULT"
APP_VERSION = "2.3.36"
APP_VERSION_LABEL = f"Version: {APP_VERSION}"
APP_GITHUB = "https://github.com/nostafobic-dev/mp4vault/"
APP_AUTHOR = "Made by Mr. Root"
AUTHOR = "Mr. Root"
FORMAT_VERSION = 2
TRAILER_MAGIC = b"MP4V2END"  # compatible with mp4vault_v2.py
TRAILER_STRUCT = ">Q8s"      # footer_len:uint64 + magic:8
TRAILER_SIZE = struct.calcsize(TRAILER_STRUCT)
META_LEN_STRUCT = ">I"       # encrypted metadata length:uint32
META_LEN_SIZE = struct.calcsize(META_LEN_STRUCT)
DEFAULT_CHUNK_SIZE = 1024 * 1024
LIVE_CLOCK_REFRESH_SECONDS = 1.0
DASHBOARD_METRIC_CACHE_SECONDS = 3.0

# Touch/scroll gestures in mobile terminals can emit escape sequences.
# Only clean keyboard arrow sequences should move the menu selection.
IGNORED_INPUT = "__ignored__"
TIMEOUT_INPUT = "__timeout__"
TOUCH_INPUT_PREFIX = "touch:"
TOUCH_SWIPE_VERTICAL_CELLS = 4
TOUCH_SWIPE_HORIZONTAL_CELLS = 8
TOUCH_SWIPE_DOMINANCE_NUM = 4
TOUCH_SWIPE_DOMINANCE_DEN = 3
TOUCH_SWIPE_COOLDOWN_SECONDS = 0.16
TOUCH_DOUBLE_TAP_SECONDS = 0.34
TOUCH_GESTURE_PACKET_WAIT_SECONDS = 0.035
TOUCH_GESTURE_MAX_PACKETS = 42
TOUCH_WHEEL_BURST_SECONDS = 0.018
TOUCH_GESTURE_LOCK_SECONDS = 0.065
TOUCH_NORMAL_SETTLE_SECONDS = 0.002
TOUCH_EXPLORER_DRAIN_LIMIT = 180
TOUCH_EXPLORER_DRAIN_WAIT_SECONDS = 0.004
TOUCH_EXPLORER_SETTLE_SECONDS = 0.006
RUNTIME_SWIPE_SENSITIVITY = 21
_TOUCH_START: Optional[Tuple[int, int]] = None
_TOUCH_LAST: Optional[Tuple[int, int]] = None
_TOUCH_SWIPED = False
_TOUCH_LAST_SWIPE_AT = 0.0
_TOUCH_GESTURE_LOCK_UNTIL = 0.0
_TOUCH_LAST_TAP_AT = 0.0
_TOUCH_LAST_TAP_POINT: Optional[Tuple[int, int]] = None
_TOUCH_TERMIOS_STACK: List[Tuple[int, list]] = []

# File explorer performance: avoid running the external `file` command or
# opening every large video while merely moving the cursor in huge Downloads
# folders. Final workflow validation still uses detect_video()/is_vault_video().
FAST_VIDEO_EXTENSIONS = {
    ".mp4", ".m4v", ".mov", ".mkv", ".webm", ".avi", ".3gp",
    ".3g2", ".ts", ".m2ts", ".mts", ".flv", ".wmv", ".mpeg",
    ".mpg", ".ogv",
}

# Runtime temp registry.  This protects large hide/restore operations on
# Termux: if the user presses Ctrl+C, Python raises KeyboardInterrupt, which
# is not an Exception.  Every large temporary path is registered as soon as it
# is created and removed during shutdown/interruption.
_TEMP_PATH_LOCK = threading.RLock()
_TEMP_PATHS: set[Path] = set()


def register_temp_path(path: Optional[Path]) -> Optional[Path]:
    if path is None:
        return None
    try:
        with _TEMP_PATH_LOCK:
            _TEMP_PATHS.add(Path(path))
    except Exception:
        pass
    return path


def unregister_temp_path(path: Optional[Path]) -> None:
    if path is None:
        return
    try:
        with _TEMP_PATH_LOCK:
            _TEMP_PATHS.discard(Path(path))
    except Exception:
        pass


def cleanup_registered_temp_paths() -> None:
    try:
        with _TEMP_PATH_LOCK:
            paths = list(_TEMP_PATHS)
            _TEMP_PATHS.clear()
    except Exception:
        paths = []
    for path in paths:
        try:
            p = Path(path)
            if p.exists() and p.is_file():
                p.unlink(missing_ok=True)
        except Exception:
            pass


atexit.register(cleanup_registered_temp_paths)

DEFAULT_SCRYPT_N = 2 ** 15
DEFAULT_SCRYPT_R = 8
DEFAULT_SCRYPT_P = 1
DERIVED_KEY_LEN = 64          # 32-byte encryption key + 32-byte MAC key

# Fixed-offset presets for UI display. Vault metadata still stores UTC internally.
# Custom timezone remains available at the end of the Timezone menu.
TIMEZONE_PRESETS: Tuple[Tuple[str, str, int, str], ...] = (
    ("bd", "Bangladesh / Dhaka", 360, "UTC+06:00"),
    ("india", "India / New Delhi", 330, "UTC+05:30"),
    ("pakistan", "Pakistan / Karachi", 300, "UTC+05:00"),
    ("nepal", "Nepal / Kathmandu", 345, "UTC+05:45"),
    ("uae", "UAE / Dubai", 240, "UTC+04:00"),
    ("saudi", "Saudi Arabia / Riyadh", 180, "UTC+03:00"),
    ("turkey", "Turkey / Istanbul", 180, "UTC+03:00"),
    ("uk", "United Kingdom / London", 0, "UTC+00:00"),
    ("europe", "Germany/France/Italy", 60, "UTC+01:00"),
    ("china", "China / Beijing", 480, "UTC+08:00"),
    ("singapore", "Singapore / Malaysia", 480, "UTC+08:00"),
    ("japan", "Japan / Tokyo", 540, "UTC+09:00"),
    ("korea", "South Korea / Seoul", 540, "UTC+09:00"),
    ("australia", "Australia / Sydney", 600, "UTC+10:00"),
    ("usa_eastern", "USA / Eastern", -300, "UTC-05:00"),
    ("usa_central", "USA / Central", -360, "UTC-06:00"),
    ("usa_pacific", "USA / Pacific", -480, "UTC-08:00"),
    ("utc", "UTC", 0, "UTC+00:00"),
)
INDEX_SCHEMA_VERSION = 1


# ─────────────────────────────────────────────────────────────────────────────
# Errors
# ─────────────────────────────────────────────────────────────────────────────

class VaultError(Exception):
    """Base class for clean user-facing errors."""


class NoVaultError(VaultError):
    """Raised when a video does not contain an MP4Vault v2 footer."""


class BadPassphraseError(VaultError):
    """Raised when authentication fails."""


class CorruptVaultError(VaultError):
    """Raised when the vault structure is malformed or damaged."""


class Cancelled(VaultError):
    """Raised when user cancels an interactive flow."""


# ─────────────────────────────────────────────────────────────────────────────
# Dataclasses
# ─────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class VaultLocation:
    footer: Dict[str, object]
    footer_len: int
    footer_start: int
    ciphertext_start: int
    ciphertext_len: int


@dataclass(frozen=True)
class Keys:
    enc_key: bytes
    mac_key: bytes


@dataclass
class Config:
    default_scan_dir: str = ""
    default_output_dir: str = ""
    page_size: int = 20
    show_sizes: bool = True
    recursive_scan: bool = False
    remember_public_history: bool = True
    confirm_overwrite: bool = True
    color: bool = True
    crypto_backend: str = "auto"
    startup_auto_install: bool = True
    swipe_sensitivity: int = 21
    swipe_sensitivity_scale: int = 30
    theme: str = "aura"
    timezone_offset_minutes: int = 360
    timezone_label: str = "UTC+06:00"
    last_operation: str = ""


@dataclass(frozen=True)
class PackageManager:
    name: str
    update_commands: Tuple[Tuple[str, ...], ...]
    install_command_prefix: Tuple[str, ...]
    package_map: Dict[str, str]

    def package_name(self, tool: str) -> str:
        return self.package_map.get(tool, tool)


# ─────────────────────────────────────────────────────────────────────────────
# UI helpers
# ─────────────────────────────────────────────────────────────────────────────

class UI:
    def __init__(self, enable_color: bool = True, quiet: bool = False):
        self.enable_color = enable_color and not os.environ.get("NO_COLOR") and sys.stdout.isatty()
        self.quiet = quiet
        self.colors = {
            "reset": "\033[0m",
            "dim": "\033[2m",
            "bold": "\033[1m",
            "cyan": "\033[1;36m",
            "blue": "\033[1;34m",
            "green": "\033[1;32m",
            "yellow": "\033[1;33m",
            "red": "\033[1;31m",
            "purple": "\033[1;35m",
            "white": "\033[1;37m",
        }

    def c(self, color: str, text: str) -> str:
        if not self.enable_color:
            return text
        return f"{self.colors.get(color, '')}{text}{self.colors['reset']}"

    def clear(self) -> None:
        if sys.stdout.isatty():
            os.system("cls" if os.name == "nt" else "clear")

    def banner(self, subtitle: str = "Encrypted file vault inside videos") -> None:
        if self.quiet:
            return
        self.clear()
        art = _manual_banner_lines(80, compact=False)
        for line in art:
            print(self.c("cyan", "  " + line))
        print(self.c("white", f"  {APP_TITLE} v{APP_VERSION}"))
        print(self.c("dim", f"  {subtitle}\n"))

    def divider(self) -> None:
        if not self.quiet:
            print(self.c("dim", "  ──────────────────────────────────────────────────"))

    def section(self, title: str) -> None:
        if not self.quiet:
            print()
            self.divider()
            print(self.c("white", f"  {title}"))
            print()

    def ok(self, text: str) -> None:
        if not self.quiet:
            print(self.c("green", f"  -> {text}"))

    def info(self, text: str) -> None:
        if not self.quiet:
            print(self.c("blue", f"   (i) {text}"))

    def warn(self, text: str) -> None:
        if not self.quiet:
            print(self.c("yellow", f"  ⓘ {text}"))

    def step(self, text: str) -> None:
        if not self.quiet:
            print(self.c("purple", f"  ⌯⌲ {text}"))

    def err(self, text: str) -> None:
        print(self.c("red", f"  ⊘ {text}"), file=sys.stderr)

    def kv(self, key: str, value: object) -> None:
        print(f"  {self.c('dim', f'{key:<22}')} {value}")

    def summary_box(self, title: str, rows: Sequence[Tuple[str, object]]) -> None:
        print()
        print(self.c("green", "  ╔══════════════════════════════════════════════════╗"))
        print(self.c("green", f"  ║ {title:^48} ║"))
        print(self.c("green", "  ╚══════════════════════════════════════════════════╝"))
        print()
        for k, v in rows:
            self.kv(k + ":", v)
        print()

    def progress(self, label: str, done: int, total: int, width: int = 30) -> None:
        if self.quiet:
            return
        total = max(0, total)
        pct = 100 if total == 0 and done > 0 else (0 if total <= 0 else min(100, int(done * 100 / total)))
        term_w = _progress_usable_width()
        label_w = max(8, min(24, term_w - 20))
        bar_w = max(8, min(width, term_w - label_w - 10))
        filled = int(bar_w * pct / 100)
        bar = "█" * filled + "░" * (bar_w - filled)
        label_text = _cell_fit(label, label_w, pad=False)
        line = self.c("green", f"  {bar}") + f" {pct:3d}%  {label_text}"
        _progress_write_line(self, line, label=label, done=done, total=total)

    def spinner(self, label: str, seconds: float = 0.2) -> None:
        if self.quiet:
            return
        frames = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]
        end = time.time() + seconds
        i = 0
        while time.time() < end:
            sys.stdout.write("\r" + self.c("green", f"  {frames[i % len(frames)]}") + f" {label}")
            sys.stdout.flush()
            time.sleep(0.05)
            i += 1
        sys.stdout.write("\r" + self.c("green", "  [OK]") + f" {label}\n")
        sys.stdout.flush()


def command_exists(name: str) -> bool:
    return shutil.which(name) is not None


def is_termux() -> bool:
    prefix = os.environ.get("PREFIX", "")
    return bool(os.environ.get("TERMUX_VERSION") or "com.termux" in prefix or prefix.endswith("/usr")) and command_exists("pkg")


def _sudo_prefix() -> Tuple[str, ...]:
    if os.name != "nt" and hasattr(os, "geteuid") and os.geteuid() != 0 and command_exists("sudo"):
        return ("sudo",)
    return ()


def detect_package_manager() -> Optional[PackageManager]:
    """Detect a supported package manager for startup dependency installation."""
    if is_termux():
        if command_exists("pkg"):
            return PackageManager(
                name="pkg",
                update_commands=(("pkg", "update", "-y"),),
                install_command_prefix=("pkg", "install", "-y"),
                package_map={"openssl": "openssl-tool", "file": "file"},
            )
        if command_exists("apt"):
            return PackageManager(
                name="apt-termux",
                update_commands=(("apt", "update"),),
                install_command_prefix=("apt", "install", "-y"),
                package_map={"openssl": "openssl-tool", "file": "file"},
            )

    sudo = _sudo_prefix()
    if command_exists("apt"):
        return PackageManager(
            name="apt",
            update_commands=(sudo + ("apt", "update"),),
            install_command_prefix=sudo + ("apt", "install", "-y"),
            package_map={"openssl": "openssl", "file": "file"},
        )
    if command_exists("pacman"):
        return PackageManager(
            name="pacman",
            update_commands=(sudo + ("pacman", "-Sy", "--noconfirm"),),
            install_command_prefix=sudo + ("pacman", "-S", "--noconfirm"),
            package_map={"openssl": "openssl", "file": "file"},
        )
    if command_exists("dnf"):
        return PackageManager(
            name="dnf",
            update_commands=(sudo + ("dnf", "makecache"),),
            install_command_prefix=sudo + ("dnf", "install", "-y"),
            package_map={"openssl": "openssl", "file": "file"},
        )
    if command_exists("yum"):
        return PackageManager(
            name="yum",
            update_commands=(sudo + ("yum", "makecache"),),
            install_command_prefix=sudo + ("yum", "install", "-y"),
            package_map={"openssl": "openssl", "file": "file"},
        )
    if command_exists("brew"):
        return PackageManager(
            name="brew",
            update_commands=(("brew", "update"),),
            install_command_prefix=("brew", "install"),
            package_map={"openssl": "openssl", "file": "file"},
        )
    return None


def dependency_status() -> Dict[str, object]:
    requested = requested_crypto_backend()
    missing_required: List[str] = []

    # All external startup tools are required. There is no separate
    # recommended-tools lane anymore: MP4Vault should not expose any workflow
    # until these are ready. The banner is now handcrafted, so figlet is not a
    # runtime dependency anymore.
    for tool in ("file", "openssl"):
        if not command_exists(tool):
            missing_required.append(tool)

    # Python cryptography is only required when the user explicitly forces that
    # backend. Auto/OpenSSL mode remains Termux-friendly but OpenSSL itself is
    # still required as the universal crypto backend.
    if requested == "cryptography" and not cryptography_available():
        missing_required.append("cryptography")

    pm = detect_package_manager()
    installable_required = [t for t in missing_required if t in {"openssl", "file"}]
    non_installable_required = [t for t in missing_required if t not in {"openssl", "file"}]
    return {
        "requested_crypto_backend": requested,
        "cryptography_available": cryptography_available(),
        "openssl_path": shutil.which("openssl"),
        "file_path": shutil.which("file"),
        "package_manager": pm.name if pm else None,
        "missing_required": missing_required,
        "installable_required": installable_required,
        "non_installable_required": non_installable_required,
    }

def run_command_checked(cmd: Sequence[str], ui: UI) -> None:
    ui.step("Running: " + " ".join(cmd))
    proc = subprocess.run(list(cmd))
    if proc.returncode != 0:
        raise VaultError(f"Command failed with exit code {proc.returncode}: {' '.join(cmd)}")


def install_tools(tools: Sequence[str], pm: PackageManager, ui: UI) -> None:
    if not tools:
        return
    packages = [pm.package_name(t) for t in tools]
    ui.info(f"Package manager detected: {pm.name}")
    for cmd in pm.update_commands:
        run_command_checked(cmd, ui)
    install_cmd = list(pm.install_command_prefix) + packages
    run_command_checked(install_cmd, ui)


def prompt_install(ui: UI, question: str, default_yes: bool = True, assume_yes: bool = False) -> bool:
    if assume_yes:
        ui.ok(f"{question} Yes")
        return True
    if not sys.stdin.isatty():
        return False
    suffix = "Y/n" if default_yes else "y/N"
    raw = input(f"  > {question} ({suffix}): ").strip().lower()
    if not raw:
        return default_yes
    return raw in {"y", "yes"}


def tool_check_spinner(ui: UI, label: str = "Checking required tools", seconds: float = 0.55) -> None:
    """Small one-line spinner used before the dependency matrix appears."""
    if getattr(ui, "quiet", False) or not sys.stdout.isatty():
        return
    frames = ["◐", "◓", "◑", "◒"]
    end = time.time() + max(0.0, seconds)
    i = 0
    while time.time() < end:
        frame = frames[i % len(frames)]
        if hasattr(ui, "st"):
            rendered = "  " + ui.st("accent", frame) + " " + ui.st("primary", label)
        else:
            rendered = f"  {frame} {label}"
        sys.stdout.write("\r\033[2K" + rendered)
        sys.stdout.flush()
        time.sleep(0.07)
        i += 1
    sys.stdout.write("\r\033[2K")
    sys.stdout.flush()


def ensure_dependencies(
    ui: UI,
    assume_yes: bool = False,
    no_auto_install: bool = False,
) -> Dict[str, object]:
    """Startup tool check: spinner → required tools → install/recheck → continue or exit."""
    tool_check_spinner(ui)
    status = dependency_status()
    if hasattr(ui, "tool_check_report"):
        getattr(ui, "tool_check_report")(status, title="Tool Check / Dependency Matrix")
    else:
        ui.section("[CHECK] Tool Check")

    missing_required = list(status["missing_required"])
    pm = detect_package_manager()

    if not missing_required:
        ui.ok("All required tools are present.")
        try:
            active = select_crypto_backend()
            ui.ok(f"Active crypto backend: {active}")
        except VaultError as exc:
            raise VaultError(f"Crypto backend unavailable after tool check: {exc}") from exc
        return dependency_status()

    ui.warn("Missing required: " + ", ".join(missing_required))

    non_installable = list(status["non_installable_required"])
    if non_installable:
        # Do not auto-pip-install cryptography because Termux may fail through Rust/maturin.
        raise VaultError(
            "Required Python crypto backend is unavailable: " + ", ".join(non_installable) + "\n"
            "Open Startup Menu → Crypto Backend and choose Auto/OpenSSL, or install cryptography manually on desktop with:\n"
            "  python3 -m pip install cryptography"
        )

    if no_auto_install:
        raise VaultError(
            "Required tools are missing and auto-install is disabled: " + ", ".join(missing_required)
        )
    if pm is None:
        raise VaultError(
            "No supported package manager found. Install manually: " + ", ".join(missing_required)
        )
    if not prompt_install(ui, "Install required tools now?", default_yes=True, assume_yes=assume_yes):
        raise Cancelled("Required tools missing — cannot continue.")

    install_tools(status["installable_required"], pm, ui)

    tool_check_spinner(ui, "Rechecking required tools")
    status = dependency_status()
    if hasattr(ui, "tool_check_report"):
        getattr(ui, "tool_check_report")(status, title="Tool Check / Recheck")
    still_missing = list(status["missing_required"])
    if still_missing:
        raise VaultError("Still missing after install: " + ", ".join(still_missing))
    ui.ok("Required tools installed successfully.")

    try:
        active = select_crypto_backend()
        ui.ok(f"Active crypto backend: {active}")
    except VaultError as exc:
        raise VaultError(f"Crypto backend unavailable after tool check: {exc}") from exc
    return status


# ─────────────────────────────────────────────────────────────────────────────
# Paths, config, index
# ─────────────────────────────────────────────────────────────────────────────

def app_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME")
    if base:
        root = Path(base)
    else:
        root = Path.home() / ".config"
    return root / "mp4vault"


def config_path() -> Path:
    return app_dir() / "config.json"


def index_path() -> Path:
    return app_dir() / "index.sqlite3"


def load_config() -> Config:
    path = config_path()
    if not path.exists():
        return Config()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        config = Config(**{k: v for k, v in data.items() if k in Config.__annotations__})

        # v2.3.36 migration: old Android swipe sensitivity was 1-10.
        # The new scale is 1-30, so preserve the user's old feel by mapping
        # old values to approximately 3x their previous level once.
        if int(data.get("swipe_sensitivity_scale", 10) or 10) < 30:
            try:
                old_level = int(data.get("swipe_sensitivity", config.swipe_sensitivity))
            except Exception:
                old_level = 7
            config.swipe_sensitivity = _clamp_swipe_sensitivity(old_level * 3)
            config.swipe_sensitivity_scale = 30
        else:
            config.swipe_sensitivity = _clamp_swipe_sensitivity(config.swipe_sensitivity)
            config.swipe_sensitivity_scale = 30
        return config
    except Exception:
        return Config()


def save_config(config: Config) -> None:
    app_dir().mkdir(parents=True, exist_ok=True)
    config_path().write_text(json.dumps(config.__dict__, indent=2), encoding="utf-8")


class IndexDB:
    """
    Minimal public index. It does not store passphrases and does not need to store
    private metadata. Private metadata stays encrypted inside each vault video.
    """

    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path))
        self.conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        cur = self.conn.cursor()
        cur.execute(
            "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS entries (
                backup_id TEXT PRIMARY KEY,
                vault_path TEXT NOT NULL,
                created_utc TEXT NOT NULL,
                cipher TEXT NOT NULL,
                ciphertext_len INTEGER NOT NULL,
                footer_len INTEGER NOT NULL,
                output_size INTEGER NOT NULL,
                status TEXT NOT NULL,
                added_utc TEXT NOT NULL,
                last_seen_utc TEXT NOT NULL
            )
            """
        )
        cur.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
            (str(INDEX_SCHEMA_VERSION),),
        )
        self.conn.commit()

    def upsert_public(self, record: Dict[str, object]) -> None:
        now = now_utc()
        self.conn.execute(
            """
            INSERT INTO entries(
                backup_id, vault_path, created_utc, cipher, ciphertext_len, footer_len,
                output_size, status, added_utc, last_seen_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(backup_id) DO UPDATE SET
                vault_path = excluded.vault_path,
                created_utc = excluded.created_utc,
                cipher = excluded.cipher,
                ciphertext_len = excluded.ciphertext_len,
                footer_len = excluded.footer_len,
                output_size = excluded.output_size,
                status = excluded.status,
                last_seen_utc = excluded.last_seen_utc
            """,
            (
                str(record.get("backup_id", "")),
                str(record.get("vault_path") or record.get("output") or record.get("video") or ""),
                str(record.get("created_utc", "")),
                str(record.get("cipher", "")),
                int(record.get("ciphertext_len", 0)),
                int(record.get("footer_len", 0)),
                int(record.get("output_size", 0)),
                str(record.get("status", "indexed")),
                now,
                now,
            ),
        )
        self.conn.commit()

    def list_entries(self) -> List[sqlite3.Row]:
        return list(
            self.conn.execute(
                "SELECT * FROM entries ORDER BY created_utc DESC, added_utc DESC"
            )
        )

    def delete_entry(self, backup_id: str) -> bool:
        cur = self.conn.execute("DELETE FROM entries WHERE backup_id = ?", (backup_id,))
        self.conn.commit()
        return cur.rowcount > 0


# ─────────────────────────────────────────────────────────────────────────────
# Utility functions
# ─────────────────────────────────────────────────────────────────────────────

def now_utc() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def format_tz_offset(minutes: int) -> str:
    sign = "+" if minutes >= 0 else "-"
    absolute = abs(int(minutes))
    hours = absolute // 60
    mins = absolute % 60
    return f"UTC{sign}{hours:02d}:{mins:02d}"


def configured_timezone(config: Config) -> timezone:
    minutes = int(getattr(config, "timezone_offset_minutes", 360))
    label = str(getattr(config, "timezone_label", "") or format_tz_offset(minutes))
    return timezone(timedelta(minutes=minutes), label)


def local_now(config: Config) -> datetime:
    return datetime.now(configured_timezone(config)).replace(microsecond=0)


def ui_clock(config: Config) -> str:
    zone = str(getattr(config, "timezone_label", "") or format_tz_offset(int(getattr(config, "timezone_offset_minutes", 360))))
    return f"{local_now(config).strftime('%I:%M:%S %p')} {zone}"


def local_stamp(config: Config) -> str:
    return local_now(config).strftime("%Y%m%d_%H%M%S")


def display_offset(config: Config) -> str:
    """Return selected timezone offset as +06:00, not ISO's raw +00:00."""
    minutes = int(getattr(config, "timezone_offset_minutes", 360))
    return format_tz_offset(minutes).replace("UTC", "")


def display_time(value: object, config: Config) -> str:
    """Display stored UTC/ISO timestamps in the timezone selected in Settings.

    Output format:
        2026-07-05 16:09:01 +06:00

    This intentionally removes the ISO `T` separator for better TUI readability.
    """
    text = str(value or "").strip()
    if not text:
        return "unknown"
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        local = dt.astimezone(configured_timezone(config))
        return f"{local.strftime('%Y-%m-%d %H:%M:%S')} {display_offset(config)}"
    except Exception:
        return text.replace("T", " ")


def display_record_value(key: object, value: object, config: Config) -> str:
    """Format public/history values for TUI display without breaking tables."""
    name = str(key or "").lower()
    if name.endswith("_utc") or name in {"created", "created_at", "updated_at", "added_utc", "last_seen_utc"}:
        return display_time(value, config)
    return str(value)


def parse_utc_offset(raw: str) -> int:
    text = raw.strip().upper()
    if text.startswith("UTC"):
        text = text[3:].strip()
    if not text:
        raise ValueError("Timezone offset cannot be empty.")
    sign = 1
    if text[0] == "+":
        text = text[1:]
    elif text[0] == "-":
        sign = -1
        text = text[1:]
    if not text:
        raise ValueError("Invalid timezone offset.")
    if ":" in text:
        h, m = text.split(":", 1)
        if not h.isdigit() or not m.isdigit():
            raise ValueError("Use offset format like +06:00 or -04:30.")
        hours = int(h)
        minutes = int(m)
    else:
        if "." in text:
            hours_float = float(text)
            hours = int(hours_float)
            minutes = int(round((hours_float - hours) * 60))
        elif text.isdigit():
            hours = int(text)
            minutes = 0
        else:
            raise ValueError("Use offset format like +6, +06:00, or -04:30.")
    if hours > 14 or minutes >= 60:
        raise ValueError("Timezone offset is outside the normal UTC range.")
    return sign * (hours * 60 + minutes)


def b64e(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii")


def b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text.encode("ascii"))


def human_size(num: int) -> str:
    units = ["B", "KB", "MB", "GB", "TB"]
    value = float(num)
    for unit in units:
        if value < 1024 or unit == units[-1]:
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{num} B"


def secure_output_name(filename: str, fallback: str = "extracted_payload") -> str:
    name = Path(filename).name.strip()
    if not name or name in {".", ".."}:
        return fallback
    return name.replace("/", "_").replace("\\", "_")


def expand_path(text: str) -> Path:
    return Path(os.path.expandvars(os.path.expanduser(text))).resolve()


def sha256_file(path: Path, chunk_size: int = DEFAULT_CHUNK_SIZE, ui: Optional[UI] = None, label: str = "Hashing") -> str:
    digest = hashlib.sha256()
    total = path.stat().st_size
    done = 0
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(chunk_size), b""):
            digest.update(chunk)
            done += len(chunk)
            if ui:
                ui.progress(label, done, total)
    return digest.hexdigest()


def detect_video(path: Path) -> bool:
    if not path.is_file():
        return False
    mime, _ = mimetypes.guess_type(str(path))
    if mime and mime.startswith("video/"):
        return True
    # Optional UNIX file check for extensionless videos.
    file_cmd = shutil.which("file")
    if file_cmd:
        try:
            out = subprocess.check_output(
                [file_cmd, "--mime-type", "-b", str(path)],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=2,
            ).strip()
            return out.startswith("video/")
        except Exception:
            pass
    return False


def looks_like_video_path(path: Path) -> bool:
    """Fast extension/mimetype check for listing huge folders.

    The normal detect_video() may spawn the external `file` command. That is
    accurate, but expensive when the explorer redraws inside Downloads with
    hundreds of files and very large videos. This helper is used only for
    file-explorer listing; the selected carrier/vault is still validated before
    the workflow continues.
    """
    if not path.is_file() or path.name.startswith("."):
        return False
    if path.suffix.lower() in FAST_VIDEO_EXTENSIONS:
        return True
    mime, _ = mimetypes.guess_type(str(path))
    return bool(mime and mime.startswith("video/"))


def is_probably_payload(path: Path) -> bool:
    return path.is_file() and not looks_like_video_path(path)


def check_space(directory: Path, needed: int) -> bool:
    try:
        usage = shutil.disk_usage(directory)
        return usage.free >= needed
    except Exception:
        return True


def canonical_public_footer(footer: Dict[str, object]) -> bytes:
    clone = dict(footer)
    clone.pop("hmac", None)
    return json.dumps(clone, sort_keys=True, separators=(",", ":")).encode("utf-8")


def derive_keys(passphrase: str, salt: bytes, n: int, r: int, p: int) -> Keys:
    if not passphrase:
        raise VaultError("Passphrase cannot be empty.")
    try:
        key_material = hashlib.scrypt(
            passphrase.encode("utf-8"),
            salt=salt,
            n=n,
            r=r,
            p=p,
            dklen=DERIVED_KEY_LEN,
            maxmem=256 * 1024 * 1024,
        )
    except (ValueError, TypeError, AttributeError) as exc:
        raise CorruptVaultError("Unsupported KDF parameters in footer.") from exc
    return Keys(enc_key=key_material[:32], mac_key=key_material[32:])


def cryptography_available() -> bool:
    return Cipher is not None and algorithms is not None and modes is not None


def openssl_available() -> bool:
    return shutil.which("openssl") is not None


def requested_crypto_backend() -> str:
    value = os.environ.get("MP4VAULT_CRYPTO_BACKEND", "auto").strip().lower()
    aliases = {
        "": "auto",
        "auto": "auto",
        "py": "cryptography",
        "python": "cryptography",
        "cryptography": "cryptography",
        "openssl": "openssl-cli",
        "openssl-cli": "openssl-cli",
    }
    if value not in aliases:
        raise VaultError("Invalid crypto backend. Use auto, cryptography, or openssl.")
    return aliases[value]


def select_crypto_backend() -> str:
    requested = requested_crypto_backend()
    if requested == "cryptography":
        if cryptography_available():
            return "cryptography"
        raise VaultError(
            f"Requested cryptography backend is unavailable: {_CRYPTOGRAPHY_IMPORT_ERROR}. "
            "Install it with: python3 -m pip install cryptography"
        )
    if requested == "openssl-cli":
        if openssl_available():
            return "openssl-cli"
        raise VaultError("Requested OpenSSL backend is unavailable. On Termux run: pkg install openssl-tool")
    if cryptography_available():
        return "cryptography"
    if openssl_available():
        return "openssl-cli"
    raise VaultError(
        "No crypto backend available. Install one of these:\n"
        "  Desktop: python3 -m pip install cryptography\n"
        "  Termux:  pkg update && pkg install openssl-tool"
    )


def openssl_path() -> str:
    path = shutil.which("openssl")
    if not path:
        raise VaultError(
            "OpenSSL command not found. On Termux run: pkg update && pkg install openssl-tool"
        )
    return path


def _spinner_frame(ui: Optional[UI], label: str, frame: str) -> None:
    if ui is None or getattr(ui, "quiet", False):
        return
    if hasattr(ui, "st"):
        styled_frame = ui.st("accent", frame)  # type: ignore[attr-defined]
        styled_label = ui.st("primary", label)  # type: ignore[attr-defined]
    else:
        styled_frame = ui.c("green", frame)
        styled_label = label
    sys.stdout.write("\r  " + styled_frame + " " + styled_label + "   ")
    sys.stdout.flush()


def _spinner_done(ui: Optional[UI], label: str) -> None:
    if ui is None or getattr(ui, "quiet", False):
        return
    if hasattr(ui, "st"):
        styled_ok = ui.st("ok", "[OK]")  # type: ignore[attr-defined]
        styled_label = ui.st("primary", label)  # type: ignore[attr-defined]
    else:
        styled_ok = ui.c("green", "[OK]")
        styled_label = label
    sys.stdout.write("\r  " + styled_ok + " " + styled_label + "   \n")
    sys.stdout.flush()


def openssl_crypt_file(
    input_path: Path,
    output_path: Path,
    enc_key: bytes,
    iv: bytes,
    decrypt: bool = False,
    ui: Optional[UI] = None,
    spinner_label: Optional[str] = None,
) -> None:
    cmd = [
        openssl_path(),
        "enc",
        "-aes-256-ctr",
        "-nosalt",
        "-K",
        enc_key.hex(),
        "-iv",
        iv.hex(),
        "-in",
        str(input_path),
        "-out",
        str(output_path),
    ]
    if decrypt:
        cmd.insert(2, "-d")

    label = spinner_label or ("Decrypting capsule with openssl-cli" if decrypt else "Encrypting capsule with openssl-cli")
    frames = ["◐", "◓", "◑", "◒"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    i = 0
    while proc.poll() is None:
        _spinner_frame(ui, label, frames[i % len(frames)])
        time.sleep(0.08)
        i += 1
    stdout, stderr = proc.communicate()
    if proc.returncode != 0:
        if ui is not None and not getattr(ui, "quiet", False):
            sys.stdout.write("\n")
            sys.stdout.flush()
        detail = (stderr or stdout or "OpenSSL failed").strip()
        action = "decryption" if decrypt else "encryption"
        raise VaultError(f"OpenSSL {action} failed: {detail}")
    _spinner_done(ui, label)


def cryptography_crypt_file(input_path: Path, output_path: Path, enc_key: bytes, iv: bytes, decrypt: bool = False, chunk_size: int = DEFAULT_CHUNK_SIZE) -> None:
    if not cryptography_available():
        raise VaultError("Python cryptography backend is not available.")
    assert Cipher is not None and algorithms is not None and modes is not None
    cipher = Cipher(algorithms.AES(enc_key), modes.CTR(iv))
    ctx = cipher.decryptor() if decrypt else cipher.encryptor()
    try:
        with input_path.open("rb") as src, output_path.open("wb") as dst:
            for chunk in iter(lambda: src.read(chunk_size), b""):
                dst.write(ctx.update(chunk))
            final = ctx.finalize()
            if final:
                dst.write(final)
    except Exception as exc:
        action = "decryption" if decrypt else "encryption"
        raise VaultError(f"Python cryptography {action} failed: {exc}") from exc


def crypt_file(
    input_path: Path,
    output_path: Path,
    enc_key: bytes,
    iv: bytes,
    decrypt: bool = False,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    ui: Optional[UI] = None,
    spinner_label: Optional[str] = None,
) -> str:
    backend = select_crypto_backend()
    if backend == "cryptography":
        # The Python backend can stream internally, but there is no stable byte-progress hook
        # at this layer yet. Keep a brief status cue so the UI does not look frozen.
        if ui and spinner_label:
            ui.spinner(spinner_label)
        cryptography_crypt_file(input_path, output_path, enc_key, iv, decrypt=decrypt, chunk_size=chunk_size)
    else:
        openssl_crypt_file(input_path, output_path, enc_key, iv, decrypt=decrypt, ui=ui, spinner_label=spinner_label)
    return backend


def copy_stream(src: BinaryIO, dst: BinaryIO, chunk_size: int, total: int = 0, ui: Optional[UI] = None, label: str = "Copying") -> int:
    done = 0
    while True:
        chunk = src.read(chunk_size)
        if not chunk:
            break
        dst.write(chunk)
        done += len(chunk)
        if ui and total:
            ui.progress(label, done, total)
    return done


def copy_file_region_to_file(
    src_path: Path,
    start: int,
    length: int,
    dst_path: Path,
    chunk_size: int,
    ui: Optional[UI] = None,
    label: str = "Copying region",
) -> None:
    remaining = length
    done = 0
    with src_path.open("rb") as src, dst_path.open("wb") as dst:
        src.seek(start)
        while remaining > 0:
            chunk = src.read(min(chunk_size, remaining))
            if not chunk:
                raise CorruptVaultError("Unexpected end of source file while copying ciphertext.")
            dst.write(chunk)
            remaining -= len(chunk)
            done += len(chunk)
            if ui:
                ui.progress(label, done, length)


def hmac_update_file(mac: hmac.HMAC, path: Path, chunk_size: int) -> None:
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(chunk_size), b""):
            mac.update(chunk)


def get_passphrase(value: Optional[str], confirm: bool = False, prompt: str = "Passphrase") -> str:
    if value is not None:
        if not value:
            raise VaultError("Passphrase cannot be empty.")
        return value
    first = getpass.getpass(f"  > {prompt}: ")
    if not first:
        raise VaultError("Passphrase cannot be empty.")
    if confirm:
        second = getpass.getpass("  > Confirm passphrase: ")
        if first != second:
            raise VaultError("Passphrases do not match.")
    return first


def validate_video(path: Path, strict: bool = False) -> None:
    if not path.exists():
        raise VaultError(f"Carrier video not found: {path}")
    if not path.is_file():
        raise VaultError(f"Carrier path is not a file: {path}")
    if path.stat().st_size == 0:
        raise VaultError("Carrier video is empty.")
    if strict and not detect_video(path):
        raise VaultError(f"Carrier does not look like a video file: {path}")


def validate_payload(path: Path) -> None:
    if not path.exists():
        raise VaultError(f"Payload not found: {path}")
    if not path.is_file():
        raise VaultError(f"Payload path is not a file: {path}")
    if path.stat().st_size == 0:
        raise VaultError("Payload file is empty.")


def read_exact(fh: BinaryIO, count: int) -> bytes:
    data = fh.read(count)
    if len(data) != count:
        raise CorruptVaultError("Unexpected end of encrypted payload.")
    return data


def build_footer(
    *,
    backup_id: str,
    created_utc: str,
    salt: bytes,
    iv: bytes,
    ciphertext_len: int,
    scrypt_n: int,
    scrypt_r: int,
    scrypt_p: int,
) -> Dict[str, object]:
    return {
        "app": APP_NAME,
        "tool": APP_TITLE,
        "version": FORMAT_VERSION,
        "tool_version": APP_VERSION,
        "backup_id": backup_id,
        "created_utc": created_utc,
        "cipher": "AES-256-CTR+HMAC-SHA256",
        "kdf": "scrypt",
        "kdf_params": {
            "n": scrypt_n,
            "r": scrypt_r,
            "p": scrypt_p,
            "derived_len": DERIVED_KEY_LEN,
        },
        "salt": b64e(salt),
        "iv": b64e(iv),
        "ciphertext_len": ciphertext_len,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Vault format operations
# ─────────────────────────────────────────────────────────────────────────────

def read_footer(video_path: Path) -> VaultLocation:
    file_size = video_path.stat().st_size
    if file_size < TRAILER_SIZE:
        raise NoVaultError("No MP4Vault footer found.")
    with video_path.open("rb") as fh:
        fh.seek(file_size - TRAILER_SIZE)
        raw = fh.read(TRAILER_SIZE)
    try:
        footer_len, magic = struct.unpack(TRAILER_STRUCT, raw)
    except struct.error as exc:
        raise NoVaultError("No MP4Vault footer found.") from exc
    if magic != TRAILER_MAGIC:
        raise NoVaultError("No MP4Vault v2 payload found in this video.")
    if footer_len <= 0 or footer_len > file_size - TRAILER_SIZE:
        raise CorruptVaultError("Invalid footer length.")
    footer_start = file_size - TRAILER_SIZE - footer_len
    with video_path.open("rb") as fh:
        fh.seek(footer_start)
        footer_bytes = fh.read(footer_len)
    try:
        footer = json.loads(footer_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CorruptVaultError("Footer JSON is damaged.") from exc
    if footer.get("app") != APP_NAME or footer.get("version") != FORMAT_VERSION:
        raise CorruptVaultError("Unsupported or invalid MP4Vault footer.")
    try:
        ciphertext_len = int(footer["ciphertext_len"])
    except (KeyError, TypeError, ValueError) as exc:
        raise CorruptVaultError("Footer is missing ciphertext length.") from exc
    ciphertext_start = footer_start - ciphertext_len
    if ciphertext_len <= 0 or ciphertext_start < 0:
        raise CorruptVaultError("Invalid ciphertext location.")
    return VaultLocation(
        footer=footer,
        footer_len=int(footer_len),
        footer_start=footer_start,
        ciphertext_start=ciphertext_start,
        ciphertext_len=ciphertext_len,
    )


def authenticate(location: VaultLocation, passphrase: str, video_path: Path, chunk_size: int, ui: Optional[UI] = None) -> Keys:
    footer = location.footer
    try:
        salt = b64d(str(footer["salt"]))
        expected_tag = b64d(str(footer["hmac"]))
        params = footer["kdf_params"]
        if not isinstance(params, dict):
            raise TypeError("kdf_params must be an object")
        n = int(params["n"])
        r = int(params["r"])
        p = int(params["p"])
    except (KeyError, TypeError, ValueError) as exc:
        raise CorruptVaultError("Footer is missing cryptographic parameters.") from exc

    if ui:
        ui.spinner("Deriving keys with scrypt")
    keys = derive_keys(passphrase, salt, n=n, r=r, p=p)

    mac = hmac.new(keys.mac_key, digestmod=hashlib.sha256)
    mac.update(canonical_public_footer(footer))
    with video_path.open("rb") as fh:
        fh.seek(location.ciphertext_start)
        remaining = location.ciphertext_len
        done = 0
        while remaining > 0:
            chunk = fh.read(min(chunk_size, remaining))
            if not chunk:
                raise CorruptVaultError("Unexpected end of ciphertext.")
            mac.update(chunk)
            remaining -= len(chunk)
            done += len(chunk)
            if ui:
                ui.progress("Authenticating vault", done, location.ciphertext_len)

    if not hmac.compare_digest(mac.digest(), expected_tag):
        raise BadPassphraseError("Authentication failed: wrong passphrase or corrupted video.")
    return keys


def decrypt_capsule_to_plain_temp(
    video_path: Path,
    location: VaultLocation,
    keys: Keys,
    temp_dir: Path,
    chunk_size: int,
    ui: Optional[UI] = None,
) -> Tuple[Dict[str, object], int, Path]:
    iv = b64d(str(location.footer["iv"]))
    cipher_tmp: Optional[Path] = None
    plain_tmp: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile("wb", delete=False, dir=str(temp_dir), prefix=".mp4vault_cipher_", suffix=".bin") as ctmp:
            cipher_tmp = register_temp_path(Path(ctmp.name))
        with tempfile.NamedTemporaryFile("wb", delete=False, dir=str(temp_dir), prefix=".mp4vault_plain_", suffix=".bin") as ptmp:
            plain_tmp = register_temp_path(Path(ptmp.name))

        copy_file_region_to_file(
            video_path,
            location.ciphertext_start,
            location.ciphertext_len,
            cipher_tmp,
            chunk_size,
            ui=ui,
            label="Preparing encrypted capsule",
        )
        crypt_file(
            cipher_tmp,
            plain_tmp,
            keys.enc_key,
            iv,
            decrypt=True,
            chunk_size=chunk_size,
            ui=ui,
            spinner_label=f"Decrypting capsule with {select_crypto_backend()}",
        )

        with plain_tmp.open("rb") as fh:
            raw_len = read_exact(fh, META_LEN_SIZE)
            metadata_len = struct.unpack(META_LEN_STRUCT, raw_len)[0]
            if metadata_len <= 0 or metadata_len > plain_tmp.stat().st_size - META_LEN_SIZE:
                raise CorruptVaultError("Invalid encrypted metadata length.")
            raw_metadata = read_exact(fh, metadata_len)
        try:
            metadata = json.loads(raw_metadata.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise CorruptVaultError("Encrypted metadata is damaged.") from exc
        return metadata, META_LEN_SIZE + metadata_len, plain_tmp
    except Exception:
        if plain_tmp:
            plain_tmp.unlink(missing_ok=True)
        raise
    finally:
        if cipher_tmp:
            cipher_tmp.unlink(missing_ok=True)


def decrypt_metadata(video_path: Path, location: VaultLocation, keys: Keys) -> Tuple[Dict[str, object], int]:
    metadata, consumed, plain_tmp = decrypt_capsule_to_plain_temp(
        video_path,
        location,
        keys,
        video_path.parent,
        DEFAULT_CHUNK_SIZE,
        ui=None,
    )
    plain_tmp.unlink(missing_ok=True)
    return metadata, consumed

def _zip_file_streaming(
    zf: zipfile.ZipFile,
    file_path: Path,
    arcname: object,
    *,
    ui: Optional[UI],
    label: str,
    done: int,
    total: int,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
) -> int:
    """Write one file into a ZIP while reporting byte progress.

    `ZipFile.write()` blocks until the whole file is compressed, so large files
    make the TUI look frozen. This streams the file into the ZIP member in chunks
    and updates the progress bar after each chunk.
    """
    info = zipfile.ZipInfo.from_file(file_path, arcname)
    info.compress_type = zipfile.ZIP_DEFLATED
    with file_path.open("rb") as src, zf.open(info, "w") as dst:
        while True:
            chunk = src.read(chunk_size)
            if not chunk:
                break
            dst.write(chunk)
            done += len(chunk)
            if ui:
                ui.progress(label, min(done, total), total)
    return done


def zip_directory(source_dir: Path, output_zip: Path, ui: Optional[UI] = None) -> Path:
    if not source_dir.is_dir():
        raise VaultError(f"Folder not found: {source_dir}")
    files = [p for p in sorted(source_dir.rglob("*")) if p.is_file()]
    if not files:
        raise VaultError("Selected folder has no files to package.")
    total_bytes = sum(p.stat().st_size for p in files)
    progress_total = max(1, total_bytes)
    done = 0
    label = f"Packaging folder as ZIP ({len(files)} file{'s' if len(files) != 1 else ''})"
    if ui:
        ui.progress(label, 0, progress_total)
    register_temp_path(output_zip)
    try:
        with zipfile.ZipFile(output_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for file_path in files:
                arcname = file_path.relative_to(source_dir.parent)
                done = _zip_file_streaming(
                    zf,
                    file_path,
                    arcname,
                    ui=ui,
                    label=label,
                    done=done,
                    total=progress_total,
                )
    except BaseException:
        output_zip.unlink(missing_ok=True)
        unregister_temp_path(output_zip)
        raise
    # Do not print a second completed progress line.
    # _zip_file_streaming() already emits the 100% line when the final
    # non-empty byte chunk is written. Only finalize here for edge cases such
    # as folders/files containing empty files only, where no chunk update ran.
    if ui and done < progress_total:
        ui.progress(label, progress_total, progress_total)
    return output_zip


def zip_multiple(files: Sequence[Path], output_zip: Path, ui: Optional[UI] = None) -> Path:
    clean_files = [p for p in files if p.is_file()]
    if not clean_files:
        raise VaultError("No valid files selected for packaging.")
    total_bytes = sum(p.stat().st_size for p in clean_files)
    progress_total = max(1, total_bytes)
    done = 0
    label = f"Packaging files as ZIP ({len(clean_files)} file{'s' if len(clean_files) != 1 else ''})"
    if ui:
        ui.progress(label, 0, progress_total)
    register_temp_path(output_zip)
    try:
        with zipfile.ZipFile(output_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for file_path in clean_files:
                done = _zip_file_streaming(
                    zf,
                    file_path,
                    file_path.name,
                    ui=ui,
                    label=label,
                    done=done,
                    total=progress_total,
                )
    except BaseException:
        output_zip.unlink(missing_ok=True)
        unregister_temp_path(output_zip)
        raise
    # Do not print a second completed progress line.
    # _zip_file_streaming() already emits the 100% line when the final
    # non-empty byte chunk is written. Only finalize here for edge cases such
    # as folders/files containing empty files only, where no chunk update ran.
    if ui and done < progress_total:
        ui.progress(label, progress_total, progress_total)
    return output_zip


def confirm_overwrite_path(output_path: Path, ui: Optional[UI], overwrite: bool) -> bool:
    """Return True when an existing output path may be overwritten.

    In TUI mode this asks the user instead of throwing a raw error like
    "use --force". In non-interactive mode it preserves the safe default.
    """
    if not output_path.exists() or overwrite:
        return True
    confirm = getattr(ui, "confirm", None) if ui is not None else None
    if callable(confirm):
        return bool(confirm(
            "File Already Exists",
            f"File already exists:\n{output_path}\n\nOverwrite?",
            default_yes=False,
        ))
    return False


def hide_file(
    carrier_path: Path,
    payload_path: Path,
    output_path: Path,
    passphrase: str,
    note: str = "",
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    overwrite: bool = False,
    strict_video: bool = False,
    ui: Optional[UI] = None,
) -> Dict[str, object]:
    validate_video(carrier_path, strict=strict_video)
    validate_payload(payload_path)
    if output_path.exists() and not confirm_overwrite_path(output_path, ui, overwrite):
        raise Cancelled("Operation cancelled. Existing file was not overwritten.")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if output_path.resolve() == carrier_path.resolve():
        raise VaultError("Output path cannot overwrite the carrier video.")

    carrier_size = carrier_path.stat().st_size
    payload_size = payload_path.stat().st_size
    backup_id = str(uuid.uuid4())
    created_utc = now_utc()

    if ui:
        ui.step("Calculating payload SHA-256")
    payload_sha256 = sha256_file(payload_path, chunk_size=chunk_size, ui=ui, label="Hashing payload")

    encrypted_metadata = {
        "app": APP_NAME,
        "version": FORMAT_VERSION,
        "tool_version": APP_VERSION,
        "backup_id": backup_id,
        "created_utc": created_utc,
        "original_name": payload_path.name,
        "original_size": payload_size,
        "original_sha256": payload_sha256,
        "note": note,
    }
    metadata_bytes = json.dumps(encrypted_metadata, sort_keys=True, separators=(",", ":")).encode("utf-8")
    if len(metadata_bytes) > 2 ** 32 - 1:
        raise VaultError("Encrypted metadata is too large.")

    plaintext_prefix = struct.pack(META_LEN_STRUCT, len(metadata_bytes)) + metadata_bytes
    plaintext_len = len(plaintext_prefix) + payload_size
    estimated_output = carrier_size + plaintext_len + 4096
    estimated_temp = plaintext_len * 2 + estimated_output
    if not check_space(output_path.parent, estimated_temp):
        raise VaultError(
            f"Not enough disk space in {output_path.parent}. Need about {human_size(estimated_temp)} during processing."
        )

    salt = os.urandom(16)
    iv = os.urandom(16)
    if ui:
        ui.spinner("Preparing encryption keys")
    keys = derive_keys(passphrase, salt, n=DEFAULT_SCRYPT_N, r=DEFAULT_SCRYPT_R, p=DEFAULT_SCRYPT_P)

    plain_tmp: Optional[Path] = None
    cipher_tmp: Optional[Path] = None
    output_tmp: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile("wb", delete=False, dir=str(output_path.parent), prefix=f".{output_path.name}.plain.", suffix=".bin") as tmp:
            plain_tmp = register_temp_path(Path(tmp.name))
            tmp.write(plaintext_prefix)
            with payload_path.open("rb") as payload:
                copy_stream(payload, tmp, chunk_size, total=payload_size, ui=ui, label="Building encrypted capsule")

        with tempfile.NamedTemporaryFile("wb", delete=False, dir=str(output_path.parent), prefix=f".{output_path.name}.cipher.", suffix=".bin") as tmp:
            cipher_tmp = register_temp_path(Path(tmp.name))
        crypto_backend = crypt_file(
            plain_tmp,
            cipher_tmp,
            keys.enc_key,
            iv,
            decrypt=False,
            chunk_size=chunk_size,
            ui=ui,
            spinner_label=f"Encrypting capsule with {select_crypto_backend()}",
        )
        ciphertext_len = cipher_tmp.stat().st_size
        if ciphertext_len != plaintext_len:
            raise CorruptVaultError("Ciphertext length mismatch after encryption.")

        footer_without_hmac = build_footer(
            backup_id=backup_id,
            created_utc=created_utc,
            salt=salt,
            iv=iv,
            ciphertext_len=ciphertext_len,
            scrypt_n=DEFAULT_SCRYPT_N,
            scrypt_r=DEFAULT_SCRYPT_R,
            scrypt_p=DEFAULT_SCRYPT_P,
        )
        mac = hmac.new(keys.mac_key, digestmod=hashlib.sha256)
        mac.update(canonical_public_footer(footer_without_hmac))
        hmac_update_file(mac, cipher_tmp, chunk_size)

        footer = dict(footer_without_hmac)
        footer["hmac"] = b64e(mac.digest())
        footer_bytes = json.dumps(footer, sort_keys=True, separators=(",", ":")).encode("utf-8")

        with tempfile.NamedTemporaryFile("wb", delete=False, dir=str(output_path.parent), prefix=f".{output_path.name}.", suffix=".tmp") as tmp:
            output_tmp = register_temp_path(Path(tmp.name))
            total_write = carrier_size + ciphertext_len
            done = 0
            with carrier_path.open("rb") as carrier:
                done += copy_stream(carrier, tmp, chunk_size, total=total_write, ui=ui, label="Writing carrier")
            with cipher_tmp.open("rb") as cipher:
                done += copy_stream(cipher, tmp, chunk_size, total=total_write, ui=ui, label="Writing encrypted capsule")
            tmp.write(footer_bytes)
            tmp.write(struct.pack(TRAILER_STRUCT, len(footer_bytes), TRAILER_MAGIC))

        os.replace(output_tmp, output_path)
        unregister_temp_path(output_tmp)

    except BaseException:
        if output_tmp:
            output_tmp.unlink(missing_ok=True)
            unregister_temp_path(output_tmp)
        raise
    finally:
        if plain_tmp:
            plain_tmp.unlink(missing_ok=True)
            unregister_temp_path(plain_tmp)
        if cipher_tmp:
            cipher_tmp.unlink(missing_ok=True)
            unregister_temp_path(cipher_tmp)

    result = {
        "backup_id": backup_id,
        "vault_path": str(output_path),
        "output": str(output_path),
        "carrier": str(carrier_path),
        "payload": str(payload_path),
        "carrier_size": carrier_size,
        "payload_size": payload_size,
        "ciphertext_len": ciphertext_len,
        "footer_len": len(footer_bytes),
        "output_size": output_path.stat().st_size,
        "original_name": payload_path.name,
        "original_sha256": payload_sha256,
        "created_utc": created_utc,
        "cipher": "AES-256-CTR+HMAC-SHA256",
        "crypto_backend": crypto_backend,
        "status": "created",
    }
    return result

def extract_file(
    video_path: Path,
    output_dir: Path,
    passphrase: str,
    output_name: Optional[str] = None,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    overwrite: bool = False,
    ui: Optional[UI] = None,
) -> Dict[str, object]:
    location = read_footer(video_path)
    keys = authenticate(location, passphrase, video_path, chunk_size, ui=ui)
    output_dir.mkdir(parents=True, exist_ok=True)

    plain_tmp: Optional[Path] = None
    try:
        metadata, payload_offset, plain_tmp = decrypt_capsule_to_plain_temp(
            video_path,
            location,
            keys,
            output_dir,
            chunk_size,
            ui=ui,
        )

        original_name = secure_output_name(str(metadata.get("original_name", "")))
        final_name = secure_output_name(output_name or original_name)
        output_path = output_dir / final_name
        if output_path.exists() and not confirm_overwrite_path(output_path, ui, overwrite):
            raise Cancelled("Operation cancelled. Existing file was not overwritten.")

        expected_size = int(metadata.get("original_size", -1))
        expected_hash = str(metadata.get("original_sha256", ""))
        if expected_size < 0 or not expected_hash:
            raise CorruptVaultError("Encrypted metadata is missing integrity fields.")
        if not check_space(output_dir, expected_size):
            raise VaultError(f"Not enough disk space in {output_dir}. Need {human_size(expected_size)}.")

        digest = hashlib.sha256()
        bytes_written = 0
        tmp_path: Optional[Path] = None
        try:
            with tempfile.NamedTemporaryFile("wb", delete=False, dir=str(output_dir), prefix=f".{final_name}.", suffix=".tmp") as out_tmp:
                tmp_path = Path(out_tmp.name)
                with plain_tmp.open("rb") as capsule:
                    capsule.seek(payload_offset)
                    remaining = expected_size
                    while remaining > 0:
                        chunk = capsule.read(min(chunk_size, remaining))
                        if not chunk:
                            raise CorruptVaultError("Unexpected end of decrypted capsule during extraction.")
                        digest.update(chunk)
                        out_tmp.write(chunk)
                        bytes_written += len(chunk)
                        remaining -= len(chunk)
                        if ui:
                            ui.progress("Writing extracted payload", bytes_written, expected_size)
            actual_hash = digest.hexdigest()
            if bytes_written != expected_size or actual_hash != expected_hash:
                raise CorruptVaultError("Decrypted payload failed SHA-256 or size verification.")
            os.replace(tmp_path, output_path)
        except Exception:
            if tmp_path:
                tmp_path.unlink(missing_ok=True)
            raise

    finally:
        if plain_tmp:
            plain_tmp.unlink(missing_ok=True)

    return {
        "backup_id": metadata.get("backup_id"),
        "output": str(output_path),
        "original_name": metadata.get("original_name"),
        "original_size": expected_size,
        "original_sha256": expected_hash,
        "created_utc": metadata.get("created_utc"),
        "note": metadata.get("note", ""),
        "status": "extracted",
    }

def info_file(video_path: Path) -> Dict[str, object]:
    location = read_footer(video_path)
    footer = location.footer
    return {
        "has_vault": True,
        "vault_path": str(video_path),
        "backup_id": footer.get("backup_id"),
        "created_utc": footer.get("created_utc"),
        "version": footer.get("version"),
        "tool_version": footer.get("tool_version", "unknown"),
        "cipher": footer.get("cipher"),
        "kdf": footer.get("kdf"),
        "ciphertext_len": location.ciphertext_len,
        "footer_len": location.footer_len,
        "output_size": video_path.stat().st_size,
        "status": "detected",
    }


def verify_file(video_path: Path, passphrase: str, chunk_size: int = DEFAULT_CHUNK_SIZE, ui: Optional[UI] = None) -> Dict[str, object]:
    location = read_footer(video_path)
    keys = authenticate(location, passphrase, video_path, chunk_size, ui=ui)
    plain_tmp: Optional[Path] = None
    try:
        metadata, payload_offset, plain_tmp = decrypt_capsule_to_plain_temp(
            video_path,
            location,
            keys,
            video_path.parent,
            chunk_size,
            ui=ui,
        )
        expected_size = int(metadata.get("original_size", -1))
        expected_hash = str(metadata.get("original_sha256", ""))
        digest = hashlib.sha256()
        read_size = 0
        with plain_tmp.open("rb") as fh:
            fh.seek(payload_offset)
            remaining = expected_size
            while remaining > 0:
                chunk = fh.read(min(chunk_size, remaining))
                if not chunk:
                    raise CorruptVaultError("Unexpected end of decrypted capsule during verification.")
                digest.update(chunk)
                read_size += len(chunk)
                remaining -= len(chunk)
        if read_size != expected_size or digest.hexdigest() != expected_hash:
            raise CorruptVaultError("Decrypted payload failed SHA-256 or size verification.")
        return {
            "backup_id": metadata.get("backup_id"),
            "vault_path": str(video_path),
            "original_name": metadata.get("original_name"),
            "original_size": metadata.get("original_size"),
            "original_sha256": metadata.get("original_sha256"),
            "created_utc": metadata.get("created_utc"),
            "note": metadata.get("note", ""),
            "ciphertext_len": location.ciphertext_len,
            "footer_len": location.footer_len,
            "output_size": video_path.stat().st_size,
            "cipher": location.footer.get("cipher"),
            "status": "verified",
        }
    finally:
        if plain_tmp:
            plain_tmp.unlink(missing_ok=True)

def scan_directory(directory: Path, recursive: bool = False) -> Iterable[Dict[str, object]]:
    if not directory.is_dir():
        raise VaultError(f"Directory not found: {directory}")
    pattern = "**/*" if recursive else "*"
    for path in sorted(directory.glob(pattern)):
        if not path.is_file():
            continue
        try:
            yield info_file(path)
        except VaultError:
            continue




# ─────────────────────────────────────────────────────────────────────────────
# MP4Vault v4 Lumen TUI — full screen rebuild, no command mode
# ─────────────────────────────────────────────────────────────────────────────

import select
import termios
import tty


@dataclass(frozen=True)
class MenuItem:
    key: str
    title: str
    desc: str
    badge: str = ""


class LumenTUI(UI):
    """Screen-based, arrow-controlled terminal UI with Termux-safe fallbacks."""

    THEMES = {
        # Core / existing families
        "aura": {
            "bg": "",
            "fg": "[38;2;226;232;240m",
            "muted": "[38;2;125;145;165m",
            "border": "[38;2;22;78;99m",
            "primary": "[38;2;36;244;255m",
            "accent": "[38;2;168;85;247m",
            "ok": "[38;2;89;255;159m",
            "warn": "[38;2;255;190;64m",
            "err": "[38;2;255;91;116m",
            "selected": "[48;2;10;84;104m[38;2;240;253;255m",
            "selected_border": "[38;2;37;244;255m",
            "brand": "[38;2;55;235;255m",
        },
        "lumen": {
            "bg": "",
            "fg": "[38;2;226;232;240m",
            "muted": "[38;2;148;163;184m",
            "border": "[38;2;71;85;105m",
            "primary": "[38;2;34;211;238m",
            "accent": "[38;2;167;139;250m",
            "ok": "[38;2;52;211;153m",
            "warn": "[38;2;251;191;36m",
            "err": "[38;2;251;113;133m",
            "selected": "[48;2;15;23;42m[38;2;236;253;245m",
            "selected_border": "[38;2;52;211;153m",
            "brand": "[38;2;103;232;249m",
        },
        "pulse": {
            "bg": "",
            "fg": "[38;2;245;243;255m",
            "muted": "[38;2;196;181;253m",
            "border": "[38;2;91;33;182m",
            "primary": "[38;2;217;70;239m",
            "accent": "[38;2;56;189;248m",
            "ok": "[38;2;74;222;128m",
            "warn": "[38;2;250;204;21m",
            "err": "[38;2;244;63;94m",
            "selected": "[48;2;49;46;129m[38;2;255;255;255m",
            "selected_border": "[38;2;217;70;239m",
            "brand": "[38;2;232;121;249m",
        },
        "mono": {
            "bg": "",
            "fg": "[38;2;229;231;235m",
            "muted": "[38;2;156;163;175m",
            "border": "[38;2;75;85;99m",
            "primary": "[38;2;209;213;219m",
            "accent": "[38;2;209;213;219m",
            "ok": "[38;2;229;231;235m",
            "warn": "[38;2;229;231;235m",
            "err": "[38;2;229;231;235m",
            "selected": "[7m",
            "selected_border": "[38;2;229;231;235m",
            "brand": "[38;2;229;231;235m",
        },

        # Neon / cyber palettes
        "cyberpunk": {
            "bg": "",
            "fg": "[38;2;248;250;252m",
            "muted": "[38;2;170;139;255m",
            "border": "[38;2;126;34;206m",
            "primary": "[38;2;0;245;255m",
            "accent": "[38;2;255;0;128m",
            "ok": "[38;2;57;255;20m",
            "warn": "[38;2;255;211;0m",
            "err": "[38;2;255;49;49m",
            "selected": "[48;2;78;17;119m[38;2;255;255;255m",
            "selected_border": "[38;2;255;0;128m",
            "brand": "[38;2;0;245;255m",
        },
        "ultraviolet": {
            "bg": "",
            "fg": "[38;2;250;245;255m",
            "muted": "[38;2;196;181;253m",
            "border": "[38;2;109;40;217m",
            "primary": "[38;2;167;139;250m",
            "accent": "[38;2;236;72;153m",
            "ok": "[38;2;134;239;172m",
            "warn": "[38;2;253;224;71m",
            "err": "[38;2;251;113;133m",
            "selected": "[48;2;88;28;135m[38;2;255;255;255m",
            "selected_border": "[38;2;216;180;254m",
            "brand": "[38;2;216;180;254m",
        },
        "plasma": {
            "bg": "",
            "fg": "[38;2;255;247;237m",
            "muted": "[38;2;253;186;116m",
            "border": "[38;2;194;65;12m",
            "primary": "[38;2;251;146;60m",
            "accent": "[38;2;244;63;94m",
            "ok": "[38;2;34;197;94m",
            "warn": "[38;2;250;204;21m",
            "err": "[38;2;239;68;68m",
            "selected": "[48;2;154;52;18m[38;2;255;247;237m",
            "selected_border": "[38;2;251;146;60m",
            "brand": "[38;2;253;186;116m",
        },
        "laser": {
            "bg": "",
            "fg": "[38;2;236;253;245m",
            "muted": "[38;2;94;234;212m",
            "border": "[38;2;20;184;166m",
            "primary": "[38;2;45;212;191m",
            "accent": "[38;2;244;114;182m",
            "ok": "[38;2;16;185;129m",
            "warn": "[38;2;251;191;36m",
            "err": "[38;2;248;113;113m",
            "selected": "[48;2;19;78;74m[38;2;240;253;250m",
            "selected_border": "[38;2;45;212;191m",
            "brand": "[38;2;94;234;212m",
        },

        # Dark / stealth palettes
        "matrix": {
            "bg": "",
            "fg": "[38;2;187;247;208m",
            "muted": "[38;2;74;222;128m",
            "border": "[38;2;22;101;52m",
            "primary": "[38;2;34;197;94m",
            "accent": "[38;2;132;204;22m",
            "ok": "[38;2;134;239;172m",
            "warn": "[38;2;250;204;21m",
            "err": "[38;2;248;113;113m",
            "selected": "[48;2;20;83;45m[38;2;240;253;244m",
            "selected_border": "[38;2;74;222;128m",
            "brand": "[38;2;34;197;94m",
        },
        "midnight": {
            "bg": "",
            "fg": "[38;2;219;234;254m",
            "muted": "[38;2;147;197;253m",
            "border": "[38;2;30;58;138m",
            "primary": "[38;2;96;165;250m",
            "accent": "[38;2;129;140;248m",
            "ok": "[38;2;52;211;153m",
            "warn": "[38;2;251;191;36m",
            "err": "[38;2;248;113;113m",
            "selected": "[48;2;30;64;175m[38;2;239;246;255m",
            "selected_border": "[38;2;96;165;250m",
            "brand": "[38;2;147;197;253m",
        },
        "obsidian": {
            "bg": "",
            "fg": "[38;2;231;229;228m",
            "muted": "[38;2;168;162;158m",
            "border": "[38;2;87;83;78m",
            "primary": "[38;2;214;211;209m",
            "accent": "[38;2;251;113;133m",
            "ok": "[38;2;74;222;128m",
            "warn": "[38;2;250;204;21m",
            "err": "[38;2;248;113;113m",
            "selected": "[48;2;41;37;36m[38;2;250;250;249m",
            "selected_border": "[38;2;214;211;209m",
            "brand": "[38;2;245;245;244m",
        },
        "stealth": {
            "bg": "",
            "fg": "[38;2;203;213;225m",
            "muted": "[38;2;100;116;139m",
            "border": "[38;2;51;65;85m",
            "primary": "[38;2;148;163;184m",
            "accent": "[38;2;71;85;105m",
            "ok": "[38;2;34;197;94m",
            "warn": "[38;2;234;179;8m",
            "err": "[38;2;239;68;68m",
            "selected": "[48;2;30;41;59m[38;2;248;250;252m",
            "selected_border": "[38;2;100;116;139m",
            "brand": "[38;2;226;232;240m",
        },
        "deepsea": {
            "bg": "",
            "fg": "[38;2;207;250;254m",
            "muted": "[38;2;103;232;249m",
            "border": "[38;2;21;94;117m",
            "primary": "[38;2;34;211;238m",
            "accent": "[38;2;14;165;233m",
            "ok": "[38;2;45;212;191m",
            "warn": "[38;2;250;204;21m",
            "err": "[38;2;251;113;133m",
            "selected": "[48;2;22;78;99m[38;2;236;254;255m",
            "selected_border": "[38;2;103;232;249m",
            "brand": "[38;2;34;211;238m",
        },

        # Warm palettes
        "ember": {
            "bg": "",
            "fg": "[38;2;255;247;237m",
            "muted": "[38;2;253;186;116m",
            "border": "[38;2;124;45;18m",
            "primary": "[38;2;251;146;60m",
            "accent": "[38;2;248;113;113m",
            "ok": "[38;2;132;204;22m",
            "warn": "[38;2;251;191;36m",
            "err": "[38;2;239;68;68m",
            "selected": "[48;2;124;45;18m[38;2;255;247;237m",
            "selected_border": "[38;2;251;146;60m",
            "brand": "[38;2;253;186;116m",
        },
        "sunset": {
            "bg": "",
            "fg": "[38;2;255;241;242m",
            "muted": "[38;2;253;164;175m",
            "border": "[38;2;159;18;57m",
            "primary": "[38;2;251;113;133m",
            "accent": "[38;2;251;146;60m",
            "ok": "[38;2;134;239;172m",
            "warn": "[38;2;253;224;71m",
            "err": "[38;2;248;113;113m",
            "selected": "[48;2;136;19;55m[38;2;255;241;242m",
            "selected_border": "[38;2;251;113;133m",
            "brand": "[38;2;253;164;175m",
        },
        "desert": {
            "bg": "",
            "fg": "[38;2;254;243;199m",
            "muted": "[38;2;217;119;6m",
            "border": "[38;2;146;64;14m",
            "primary": "[38;2;245;158;11m",
            "accent": "[38;2;234;88;12m",
            "ok": "[38;2;101;163;13m",
            "warn": "[38;2;202;138;4m",
            "err": "[38;2;220;38;38m",
            "selected": "[48;2;120;53;15m[38;2;255;251;235m",
            "selected_border": "[38;2;245;158;11m",
            "brand": "[38;2;252;211;77m",
        },
        "coffee": {
            "bg": "",
            "fg": "[38;2;245;245;244m",
            "muted": "[38;2;168;162;158m",
            "border": "[38;2;87;83;78m",
            "primary": "[38;2;217;119;6m",
            "accent": "[38;2;180;83;9m",
            "ok": "[38;2;132;204;22m",
            "warn": "[38;2;234;179;8m",
            "err": "[38;2;239;68;68m",
            "selected": "[48;2;68;64;60m[38;2;250;250;249m",
            "selected_border": "[38;2;214;211;209m",
            "brand": "[38;2;251;191;36m",
        },
        "rose": {
            "bg": "",
            "fg": "[38;2;255;241;242m",
            "muted": "[38;2;251;113;133m",
            "border": "[38;2;159;18;57m",
            "primary": "[38;2;244;63;94m",
            "accent": "[38;2;236;72;153m",
            "ok": "[38;2;74;222;128m",
            "warn": "[38;2;251;191;36m",
            "err": "[38;2;225;29;72m",
            "selected": "[48;2;136;19;55m[38;2;255;241;242m",
            "selected_border": "[38;2;251;113;133m",
            "brand": "[38;2;253;164;175m",
        },

        # Cool palettes
        "ocean": {
            "bg": "",
            "fg": "[38;2;224;242;254m",
            "muted": "[38;2;125;211;252m",
            "border": "[38;2;3;105;161m",
            "primary": "[38;2;56;189;248m",
            "accent": "[38;2;45;212;191m",
            "ok": "[38;2;34;197;94m",
            "warn": "[38;2;250;204;21m",
            "err": "[38;2;248;113;113m",
            "selected": "[48;2;12;74;110m[38;2;240;249;255m",
            "selected_border": "[38;2;56;189;248m",
            "brand": "[38;2;125;211;252m",
        },
        "arctic": {
            "bg": "",
            "fg": "[38;2;240;249;255m",
            "muted": "[38;2;186;230;253m",
            "border": "[38;2;14;116;144m",
            "primary": "[38;2;103;232;249m",
            "accent": "[38;2;147;197;253m",
            "ok": "[38;2;94;234;212m",
            "warn": "[38;2;253;224;71m",
            "err": "[38;2;251;113;133m",
            "selected": "[48;2;21;94;117m[38;2;240;249;255m",
            "selected_border": "[38;2;103;232;249m",
            "brand": "[38;2;186;230;253m",
        },
        "nord": {
            "bg": "",
            "fg": "[38;2;216;222;233m",
            "muted": "[38;2;136;192;208m",
            "border": "[38;2;76;86;106m",
            "primary": "[38;2;129;161;193m",
            "accent": "[38;2;180;142;173m",
            "ok": "[38;2;163;190;140m",
            "warn": "[38;2;235;203;139m",
            "err": "[38;2;191;97;106m",
            "selected": "[48;2;67;76;94m[38;2;236;239;244m",
            "selected_border": "[38;2;136;192;208m",
            "brand": "[38;2;143;188;187m",
        },
        "glacier": {
            "bg": "",
            "fg": "[38;2;241;245;249m",
            "muted": "[38;2;203;213;225m",
            "border": "[38;2;100;116;139m",
            "primary": "[38;2;125;211;252m",
            "accent": "[38;2;196;181;253m",
            "ok": "[38;2;94;234;212m",
            "warn": "[38;2;253;224;71m",
            "err": "[38;2;251;113;133m",
            "selected": "[48;2;51;65;85m[38;2;248;250;252m",
            "selected_border": "[38;2;186;230;253m",
            "brand": "[38;2;224;242;254m",
        },
        "mint": {
            "bg": "",
            "fg": "[38;2;236;253;245m",
            "muted": "[38;2;110;231;183m",
            "border": "[38;2;4;120;87m",
            "primary": "[38;2;52;211;153m",
            "accent": "[38;2;45;212;191m",
            "ok": "[38;2;134;239;172m",
            "warn": "[38;2;253;224;71m",
            "err": "[38;2;251;113;133m",
            "selected": "[48;2;6;95;70m[38;2;236;253;245m",
            "selected_border": "[38;2;52;211;153m",
            "brand": "[38;2;110;231;183m",
        },

        # Light / soft palettes
        "paper": {
            "bg": "",
            "fg": "[38;2;31;41;55m",
            "muted": "[38;2;71;85;105m",
            "border": "[38;2;148;163;184m",
            "primary": "[38;2;2;132;199m",
            "accent": "[38;2;124;58;237m",
            "ok": "[38;2;22;163;74m",
            "warn": "[38;2;180;83;9m",
            "err": "[38;2;220;38;38m",
            "selected": "[48;2;219;234;254m[38;2;15;23;42m",
            "selected_border": "[38;2;2;132;199m",
            "brand": "[38;2;29;78;216m",
        },
        "pearl": {
            "bg": "",
            "fg": "[38;2;30;41;59m",
            "muted": "[38;2;100;116;139m",
            "border": "[38;2;203;213;225m",
            "primary": "[38;2;14;165;233m",
            "accent": "[38;2;168;85;247m",
            "ok": "[38;2;34;197;94m",
            "warn": "[38;2;217;119;6m",
            "err": "[38;2;225;29;72m",
            "selected": "[48;2;226;232;240m[38;2;15;23;42m",
            "selected_border": "[38;2;14;165;233m",
            "brand": "[38;2;37;99;235m",
        },
        "daylight": {
            "bg": "",
            "fg": "[38;2;24;24;27m",
            "muted": "[38;2;82;82;91m",
            "border": "[38;2;161;161;170m",
            "primary": "[38;2;37;99;235m",
            "accent": "[38;2;190;24;93m",
            "ok": "[38;2;22;163;74m",
            "warn": "[38;2;202;138;4m",
            "err": "[38;2;220;38;38m",
            "selected": "[48;2;254;240;138m[38;2;24;24;27m",
            "selected_border": "[38;2;37;99;235m",
            "brand": "[38;2;30;64;175m",
        },
        "solarized": {
            "bg": "",
            "fg": "[38;2;147;161;161m",
            "muted": "[38;2;101;123;131m",
            "border": "[38;2;88;110;117m",
            "primary": "[38;2;38;139;210m",
            "accent": "[38;2;211;54;130m",
            "ok": "[38;2;133;153;0m",
            "warn": "[38;2;181;137;0m",
            "err": "[38;2;220;50;47m",
            "selected": "[48;2;7;54;66m[38;2;253;246;227m",
            "selected_border": "[38;2;42;161;152m",
            "brand": "[38;2;38;139;210m",
        },
    }

    THEME_MENU_GROUPS = (
        ("core", "Core Themes", "Original polished MP4Vault palettes", ("aura", "lumen", "pulse", "mono")),
        ("neon", "Neon / Cyber", "Bright terminal colors for a hacker-style interface", ("cyberpunk", "ultraviolet", "plasma", "laser")),
        ("dark", "Dark / Stealth", "Low-light palettes for night work", ("matrix", "midnight", "obsidian", "stealth", "deepsea")),
        ("warm", "Warm", "Fire, sunset, coffee, and rose tones", ("ember", "sunset", "desert", "coffee", "rose")),
        ("cool", "Cool", "Ocean, arctic, nord, glacier, and mint tones", ("ocean", "arctic", "nord", "glacier", "mint")),
        ("light", "Light / Soft", "Readable lighter palettes for desktop terminals", ("paper", "pearl", "daylight", "solarized")),
    )

    RESET = "\033[0m"

    def __init__(self, config: Config):
        super().__init__(enable_color=config.color, quiet=False)
        self.config = config
        self.theme = config.theme if config.theme in self.THEMES else "lumen"
        self.palette = self.THEMES[self.theme]
        self.enable_color = bool(config.color and not os.environ.get("NO_COLOR") and sys.stdout.isatty())

    def st(self, name: str, text: str) -> str:
        if not self.enable_color:
            return text
        return f"{self.palette.get(name, '')}{text}{self.RESET}"

    def clear(self) -> None:
        if sys.stdout.isatty():
            # Smooth menu mode: keep the terminal in the alternate screen and
            # repaint from the top instead of forcing a full terminal clear on
            # every arrow-key movement. The caller clears leftover rows with ESC[J.
            if getattr(self, "_smooth_screen_active", False):
                sys.stdout.write("\033[H")
            else:
                sys.stdout.write("\033[2J\033[H")
            sys.stdout.flush()
        else:
            print("\n" * 2)

    def term_size(self) -> Tuple[int, int]:
        s = shutil.get_terminal_size((82, 26))
        return s.columns, s.lines

    def width(self) -> int:
        cols, _ = self.term_size()
        return max(58, min(cols, 104))

    def compact(self) -> bool:
        cols, _ = self.term_size()
        return cols < 76

    def line(self, left: str, fill: str = "─", right: str = "", width: Optional[int] = None, color: str = "border") -> str:
        w = width or self.width()
        middle = max(0, w - len(left) - len(right))
        return self.st(color, left + fill * middle + right)

    def header(self, title: str, subtitle: str = "") -> None:
        self.clear()
        w = self.width()
        print(self.line("╭", "─", "╮", w, "border"))
        for line in _brand_credit_lines(w - 4, compact=w < 96):
            color = "muted" if _is_banner_identity_line(line) else "brand"
            print(self._pad_row(" " + line, w, color))
        if title:
            print(self._pad_row(" " + title + " ", w, "accent"))
        if subtitle:
            print(self._pad_row(" " + subtitle + " ", w, "muted"))
        print(self.line("├", "─", "┤", w, "border"))

    def _pad_row(self, text: str, w: int, color: str = "fg") -> str:
        raw = _cell_fit(str(text), max(0, w - 2))
        return self.st("border", "│") + self.st(color, raw) + self.st("border", "│")

    def footer(self, hint: str = "↑↓ Move • Enter/→ Select • B/← Back • Q Quit • W/S fallback") -> None:
        w = self.width()
        print(self.line("├", "─", "┤", w, "border"))
        print(self._pad_row(" " + hint, w, "muted"))
        print(self.line("╰", "─", "╯", w, "border"))

    def paragraph(self, text: str, color: str = "fg") -> None:
        w = self.width() - 8
        for line in textwrap.wrap(text, width=max(40, w)):
            print(self._pad_row("   " + line, self.width(), color))

    def _status_cell_text(self, icon: object, key: object, value: object, width: int) -> str:
        """Build one clean `ICON  Label : value` cell for tables.

        The older UI allowed callers to pass labels with manual spaces such as
        `" Version   "`, which made screens look crooked. This central formatter
        strips those spaces and aligns every colon consistently.
        """
        cell_w = max(0, int(width))
        icon_text = _cell_fit(str(icon or "•").strip(), 7)
        label = str(key or "Info").strip().rstrip(":") or "Info"
        label_w = 13 if cell_w < 46 else 16
        label_text = _cell_fit(label, label_w)
        prefix = f" {icon_text} {label_text} : "
        value_w = max(0, cell_w - _cell_len(prefix))
        value_text = _cell_fit(str(value), value_w, pad=False)
        return _cell_fit(prefix + value_text, cell_w)

    def status_grid(self, rows: Sequence[Tuple[object, object, object]]) -> None:
        """Render a cell-safe, colon-aligned status table."""
        w = self.width()
        inner = max(10, w - 2)

        if self.compact() or w < 86:
            for icon, key, value in rows:
                text = self._status_cell_text(icon, key, value, inner)
                print(self.st("border", "│") + self.st("fg", text) + self.st("border", "│"))
            return

        sep_w = 1
        left_w = max(24, (inner - sep_w) // 2)
        right_w = max(24, inner - sep_w - left_w)

        for i in range(0, len(rows), 2):
            icon, key, value = rows[i]
            left = self._status_cell_text(icon, key, value, left_w)
            if i + 1 < len(rows):
                icon2, key2, value2 = rows[i + 1]
                right = self._status_cell_text(icon2, key2, value2, right_w)
            else:
                right = " " * right_w
            print(
                self.st("border", "│")
                + self.st("fg", left)
                + self.st("muted", "│")
                + self.st("fg", right)
                + self.st("border", "│")
            )

    def menu_card(self, item: MenuItem, selected: bool, index: int, total: int) -> None:
        w = self.width()
        border_color = "selected_border" if selected else "border"
        title_color = "selected" if selected else "fg"
        prefix = "▶" if selected else " "
        raw_badge = str(item.badge or "").strip()
        if item.key == "back" or item.title.lower() == "back":
            raw_badge = raw_badge or ".."
        if raw_badge.startswith("[") and raw_badge.endswith("]"):
            raw_badge = raw_badge[1:-1].strip()
        badge = f" [{raw_badge}]" if raw_badge else ""
        number = f"{index + 1:02d}/{total:02d}"
        top = "╭" + "─" * (w - 2) + "╮"
        bottom = "╰" + "─" * (w - 2) + "╯"
        print(self.st(border_color, top))
        main = f" {prefix} {number}  {item.title}"
        if badge:
            available = w - 2 - len(main) - len(badge)
            main = main + " " * max(1, available) + badge
        print(self.st(border_color, "│") + self.st(title_color, main[:w-2].ljust(w-2)) + self.st(border_color, "│"))
        desc = "     " + item.desc
        print(self.st(border_color, "│") + self.st("muted", desc[:w-2].ljust(w-2)) + self.st(border_color, "│"))
        print(self.st(border_color, bottom))

    def _touch_menu_index(self, title: str, items: Sequence[MenuItem], touch_key: str) -> Optional[int]:
        """Basic touch mapping for the base card menu."""
        point = _parse_touch_key(touch_key)
        if point is None or not is_termux():
            return None
        _x, y = point
        header_rows = len(_brand_credit_lines(self.width() - 4, compact=self.width() < 96)) + 6
        first_card_row = header_rows + 1
        if y < first_card_row:
            return None
        idx = (y - first_card_row) // 4
        if 0 <= idx < len(items):
            return idx
        return None

    def choose(self, title: str, subtitle: str, items: Sequence[MenuItem], *, allow_back: bool = True, allow_quit: bool = True) -> Optional[str]:
        if not items:
            self.message_screen(title, "No selectable items.")
            return None
        selected = 0
        alt = _explorer_enter_screen()
        previous_smooth_state = getattr(self, "_smooth_screen_active", False)
        self._smooth_screen_active = bool(alt)
        try:
            while True:
                self.header(title, subtitle)
                for idx, item in enumerate(items):
                    self.menu_card(item, selected == idx, idx, len(items))
                self.footer()
                if sys.stdout.isatty():
                    sys.stdout.write("\033[J")
                    sys.stdout.flush()
                key = read_action_key(timeout=LIVE_CLOCK_REFRESH_SECONDS)
                if key == TIMEOUT_INPUT:
                    continue
                if key.startswith(TOUCH_INPUT_PREFIX):
                    tapped = self._touch_menu_index(title, items, key)
                    if tapped is None:
                        continue
                    if tapped == selected:
                        return items[selected].key
                    selected = tapped
                    continue
                if key in {"up", "k", "w"}:
                    selected = (selected - 1) % len(items)
                elif key in {"down", "j", "s"}:
                    selected = (selected + 1) % len(items)
                elif key in {"enter", "right", " "}:
                    return items[selected].key
                elif key in {"b", "backspace", "left", "esc"} and allow_back:
                    return None
                elif key == "q" and allow_quit:
                    return "__quit__"
                elif key.isdigit():
                    n = int(key)
                    if 1 <= n <= min(9, len(items)):
                        return items[n - 1].key
        finally:
            self._smooth_screen_active = previous_smooth_state
            _explorer_leave_screen(alt)

    def input_line(self, title: str, prompt: str, default: str = "", allow_blank: bool = True) -> str:
        self.header(title, "Text input mode")
        if default:
            self.paragraph(f"Default: {default}", "muted")
        print(self.line("├", "─", "┤", self.width(), "border"))
        while True:
            raw = input(self.st("primary", f"  {prompt}: "))
            value = raw.strip() or default
            if value or allow_blank:
                return value
            print(self.st("err", "  Value cannot be blank."))

    def confirm(self, title: str, question: str, default_yes: bool = True) -> bool:
        yes = "Yes" + ("  default" if default_yes else "")
        no = "No" + ("  default" if not default_yes else "")
        key = self.choose(title, question, [MenuItem("yes", yes, "Proceed with this action", "OK"), MenuItem("no", no, "Cancel and go back", "BACK")], allow_back=True, allow_quit=False)
        if key is None:
            return default_yes
        return key == "yes"

    def password_pair(self, title: str) -> str:
        self.header(title, "Passphrase setup")
        guidance = "Use a strong passphrase. It is never printed, stored, or written into the local history database."
        w = self.width()
        guide_width = max(24, w - 8)
        print(self.line("╭", "─", "╮", w, "border"))
        print(self._pad_row("  Passphrase guidance", w, "accent"))
        print(self.line("├", "─", "┤", w, "border"))
        for line in textwrap.wrap(guidance, width=guide_width):
            print(self._pad_row("  " + line, w, "muted"))
        print(self.line("╰", "─", "╯", w, "border"))
        while True:
            p1 = getpass.getpass(self.st("primary", "  Enter passphrase: "))
            p2 = getpass.getpass(self.st("primary", "  Confirm passphrase: "))
            if not p1:
                print(self.st("err", "  Passphrase cannot be empty."))
                continue
            if p1 != p2:
                print(self.st("err", "  Passphrases do not match."))
                continue
            return p1

    def password_once(self, title: str) -> str:
        self.header(title, "Passphrase required")
        return getpass.getpass(self.st("primary", "  Enter passphrase: "))

    def message_screen(self, title: str, message: str, kind: str = "fg") -> None:
        self.header(title, "")
        self.paragraph(message, kind)
        self.footer("Enter/→/B/←/Q = continue")
        wait_continue()
        return

    def tool_check_report(self, status: Dict[str, object], title: str = "Tool Check") -> None:
        self.header(title, "MP4Vault pre-flight dependency matrix")
        rows = [
            ("[PY]", "Python", sys.version.split()[0]),
            ("[KEY]", "Crypto request", str(status.get("requested_crypto_backend"))),
            ("[PY]", "cryptography", "available" if status.get("cryptography_available") else "not installed"),
            ("[SSL]", "OpenSSL", str(status.get("openssl_path") or "missing")),
            ("[FMT]", "file", str(status.get("file_path") or "missing")),
            ("[PKG]", "Package manager", str(status.get("package_manager") or "not detected")),
        ]
        self.status_grid(rows)
        missing = list(status.get("missing_required") or [])
        print(self.line("├", "─", "┤", self.width(), "border"))
        if missing:
            self.paragraph("Missing required tools: " + ", ".join(missing), "err")
        else:
            self.paragraph("All required tools are ready. MP4Vault can continue.", "ok")
        print(self.line("╰", "─", "╯", self.width(), "border"))

    # compatibility with old engine UI calls
    def c(self, color: str, text: str) -> str:
        mapping = {"green": "ok", "yellow": "warn", "red": "err", "purple": "accent", "cyan": "primary", "blue": "primary", "white": "fg", "dim": "muted"}
        return self.st(mapping.get(color, color), text)

    def section(self, title: str) -> None:
        self.header(title, "")

    def ok(self, text: str) -> None:
        print(self.st("ok", f"  [OK] {text}"))

    def info(self, text: str) -> None:
        print(self.st("primary", f"  i {text}"))

    def warn(self, text: str) -> None:
        print(self.st("warn", f"  ! {text}"))

    def err(self, text: str) -> None:
        print(self.st("err", f"  [X] {text}"), file=sys.stderr)

    def step(self, text: str) -> None:
        print(self.st("accent", f"  ◆ {text}"))

    def spinner(self, label: str, seconds: float = 0.15) -> None:
        print(self.st("accent", f"  ◆ {label} ..."))

    def progress(self, label: str, done: int, total: int, width: int = 26) -> None:
        total = max(0, total)
        pct = 100 if total == 0 and done > 0 else (0 if total <= 0 else min(100, int(done * 100 / total)))
        term_w = _progress_usable_width()
        label_w = max(8, min(24, term_w - 20))
        bar_w = max(8, min(width, term_w - label_w - 10))
        filled = int(bar_w * pct / 100)
        bar = "█" * filled + "░" * (bar_w - filled)
        label_text = _cell_fit(label, label_w, pad=False)
        line = self.st("ok", f"  {bar}") + f" {pct:3d}%  {label_text}"
        _progress_write_line(self, line, label=label, done=done, total=total)

    def summary_box(self, title: str, rows: Sequence[Tuple[str, object]]) -> None:
        self.header(title, "Operation summary")
        self.status_grid([("•", k.rstrip(":"), str(v)) for k, v in rows])
        self.footer("Enter/→ = continue")
        wait_continue()



def _strip_ansi(text: str) -> str:
    import re
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def _char_cells(ch: str) -> int:
    """Return a conservative terminal cell width for one character.

    Termux/Android terminals render many emoji and CJK symbols as two cells.
    Using len(text) breaks box alignment, so all UI crop/pad helpers use this.
    """
    if not ch:
        return 0
    if unicodedata.combining(ch):
        return 0
    code = ord(ch)
    if code == 0xFE0F:  # emoji variation selector
        return 0
    if code > 0xFFFF:
        return 2
    if unicodedata.east_asian_width(ch) in {"W", "F"}:
        return 2
    return 1


def _cell_len(text: str) -> int:
    return sum(_char_cells(ch) for ch in text)


def _cell_fit(text: str, width: int, *, pad: bool = True, ellipsis: str = "…") -> str:
    """Crop/pad text by terminal cell width, not Python string length."""
    width = max(0, width)
    if width == 0:
        return ""
    if _cell_len(text) <= width:
        return text + (" " * max(0, width - _cell_len(text)) if pad else "")
    ell_w = _cell_len(ellipsis)
    if width <= ell_w:
        return ellipsis[:1] if width else ""
    out: List[str] = []
    used = 0
    limit = width - ell_w
    for ch in text:
        cw = _char_cells(ch)
        if used + cw > limit:
            break
        out.append(ch)
        used += cw
    fitted = "".join(out) + ellipsis
    if pad:
        fitted += " " * max(0, width - _cell_len(fitted))
    return fitted


def _ansi_cell_len(text: str) -> int:
    return _cell_len(_strip_ansi(text))


def _progress_usable_width() -> int:
    """Return a safe one-line progress width for desktop and Termux.

    Termux can clip or wrap the last column, especially with the extra-key row
    or soft keyboard visible. Reserve columns so progress output never wraps.
    """
    cols, _rows = shutil.get_terminal_size((80, 24))
    reserve = 3 if is_termux() else 1
    return max(36, int(cols) - reserve)


def _progress_write_line(owner: object, rendered_line: str, *, label: str, done: int, total: int) -> None:
    """Repaint progress on exactly one terminal line.

    The old renderer used only carriage return. If the progress text became
    wider than the Termux viewport, Android wrapped it and every update became
    a new line. This helper clears the current row first, keeps the output short,
    and throttles duplicate percent updates during large-file writes.
    """
    total = max(0, int(total))
    done = max(0, int(done))
    pct = 100 if total == 0 and done > 0 else (0 if total <= 0 else min(100, int(done * 100 / total)))
    complete = pct >= 100 or (total > 0 and done >= total)

    now = time.monotonic()
    state = getattr(owner, "_progress_render_state", {})
    if not isinstance(state, dict):
        state = {}
    key = str(label or "progress")
    previous = state.get(key)
    if not complete and isinstance(previous, tuple) and len(previous) == 2:
        prev_pct, prev_time = previous
        if prev_pct == pct and now - float(prev_time) < 0.08:
            return
    state[key] = (pct, now)
    setattr(owner, "_progress_render_state", state)

    if sys.stdout.isatty():
        sys.stdout.write("\r\033[2K" + rendered_line)
    else:
        sys.stdout.write("\r" + rendered_line)
    sys.stdout.flush()
    if complete:
        if key in state:
            state.pop(key, None)
        sys.stdout.write("\n")
        sys.stdout.flush()



MANUAL_BANNER_WIDE: Tuple[str, ...] = (
    "███╗   ███╗██████╗ ██╗  ██╗██╗   ██╗ █████╗ ██╗   ██╗██╗  ████████╗",
    "████╗ ████║██╔══██╗██║  ██║██║   ██║██╔══██╗██║   ██║██║  ╚══██╔══╝",
    "██╔████╔██║██████╔╝███████║██║   ██║███████║██║   ██║██║     ██║   ",
    "██║╚██╔╝██║██╔═══╝ ╚════██║╚██╗ ██╔╝██╔══██║██║   ██║██║     ██║   ",
    "██║ ╚═╝ ██║██║          ██║ ╚████╔╝ ██║  ██║╚██████╔╝███████╗██║   ",
    "╚═╝     ╚═╝╚═╝          ╚═╝  ╚═══╝  ╚═╝  ╚═╝ ╚═════╝ ╚══════╝╚═╝   ",
)

MANUAL_BANNER_COMPACT: Tuple[str, ...] = (
    "███╗   ███╗██████╗ ██╗  ██╗██╗   ██╗ █████╗ ██╗   ██╗██╗",
    "████╗ ████║██╔══██╗██║  ██║██║   ██║██╔══██╗██║   ██║██║",
    "██╔████╔██║██████╔╝███████║██║   ██║███████║██║   ██║██║",
    "██║╚██╔╝██║██╔═══╝ ╚════██║╚██╗ ██╔╝██╔══██║██║   ██║██║",
    "██║ ╚═╝ ██║██║          ██║ ╚████╔╝ ██║  ██║╚██████╔╝███████╗",
    "╚═╝     ╚═╝╚═╝          ╚═╝  ╚═══╝  ╚═╝  ╚═╝ ╚═════╝ ╚══════╝",
)


def _manual_banner_lines(width: int, *, compact: bool = False) -> List[str]:
    """Return the handcrafted dense 3-D MP4Vault banner centered in the panel.

    This deliberately does not call figlet or any external banner tool. It keeps
    the logo deterministic on Termux, desktop Linux, and offline environments.
    """
    available = max(20, int(width))
    art = MANUAL_BANNER_COMPACT if compact or available < 72 else MANUAL_BANNER_WIDE
    return [_cell_center(line, available) for line in art]


def _brand_credit_lines(width: int, *, compact: bool = False) -> List[str]:
    """Return centered handcrafted banner and centered identity metadata."""
    available = max(20, int(width))
    art = _manual_banner_lines(available, compact=compact or available < 72)
    identity = [
        _cell_center(f"Version : {APP_VERSION}", available),
        _cell_center(f"Author  : {AUTHOR}", available),
        _cell_center(f"Github  : {APP_GITHUB}", available),
    ]
    return art + identity


def _is_banner_identity_line(line: str) -> bool:
    """True for centered Version/Author/Github rows under the logo."""
    return str(line).strip().startswith(("Version :", "Author  :", "Github  :"))


def _cell_center(text: str, width: int) -> str:
    """Center text by terminal cell width and crop safely when needed.

    Used by the manual MP4Vault banner so the dense logo sits in the middle of
    the branded panel on both Termux and desktop terminals.
    """
    width = max(0, int(width))
    fitted = _cell_fit(str(text), width, pad=False)
    used = _cell_len(fitted)
    if used >= width:
        return fitted
    left = (width - used) // 2
    right = width - used - left
    return (" " * left) + fitted + (" " * right)


def _startup_banner_lines(width: int) -> List[str]:
    """Startup banner generated from the centered handcrafted dense 3-D art."""
    available = max(20, int(width))
    art = _manual_banner_lines(available, compact=available < 72)
    identity = [
        _cell_center(f"Version : {APP_VERSION}", available),
        _cell_center(f"Author  : {AUTHOR}", available),
        _cell_center(f"Github  : {APP_GITHUB}", available),
    ]
    return art + identity



class AuraTUI(LumenTUI):
    """Image-inspired MP4Vault v4.1 interface.

    This class keeps the engine untouched and replaces the presentation layer with
    a dashboard-style, arrow-key TUI: left navigation, readiness cards, refined
    progress bars, and denser professional panels.
    """

    ICONS = {
        "Dashboard": "[DB]", "New Vault": "[NEW]", "Restore Vault": "[RST]", "Vault Scanner": "[SCN]",
        "History / Records": "[HIS]", "Settings": "[CFG]", "UI Settings": "[⊞]", "Tools": "[TLS]", "About / Version": "[i]",
        "Back": "[..]", "Exit": "[X]", "Start MP4Vault": "[⌂]", "Crypto Backend": "[KEY]",
        "Display Theme": "[THEME]", "Theme": "◆", "Timezone": "◆", "Default Folders": "[DIR]", "Dependency Behavior": "[DEP]",
        "Workflow Guide": "[?]",
    }

    def __init__(self, config: Config):
        if config.theme == "neon":
            config.theme = "aura"
        super().__init__(config)

    def width(self) -> int:
        cols, _ = self.term_size()
        return max(64, min(cols, 156))

    def _visible_crop(self, text: str, width: int) -> str:
        # Cell-aware crop/pad keeps box borders aligned on Termux and desktop.
        return _cell_fit(text, width)

    def _rule(self, left: str = "╭", fill: str = "─", right: str = "╮", width: Optional[int] = None, color: str = "border") -> str:
        w = width or self.width()
        return self.st(color, left + fill * max(0, w - 2) + right)

    def _row(self, text: str, width: Optional[int] = None, color: str = "fg") -> str:
        w = width or self.width()
        raw = self._visible_crop(text, max(0, w - 2))
        return self.st("border", "│") + self.st(color, raw) + self.st("border", "│")

    def header(self, title: str, subtitle: str = "") -> None:
        self.clear()
        w = self.width()
        clock = ui_clock(self.config)
        print(self._rule("╔", "═", "╗", w, "border"))
        for line in _brand_credit_lines(w - 4, compact=(self.compact() or w < 96)):
            color = "muted" if _is_banner_identity_line(line) else "brand"
            print(self._row("  " + line, w, color))
        print(self._row("  Time    : " + clock, w, "primary"))
        sub = subtitle or "Hide & Extract Files Inside Videos  •  AES-256 Encryption  •  Passphrase-only Restore"
        print(self._row("  Task    : " + sub, w, "muted"))
        if title:
            print(self.st("border", "╠") + self.st("border", "═" * (w - 2)) + self.st("border", "╣"))
            print(self._row(f"  Section : {title}", w, "accent"))
        print(self._rule("╠", "═", "╣", w, "border"))

    def startup_header(self, title: str, subtitle: str = "") -> None:
        """Large banner for Startup Menu only."""
        self.clear()
        w = self.width()
        clock = ui_clock(self.config)
        print(self._rule("╔", "═", "╗", w, "border"))
        for line in _startup_banner_lines(w - 4):
            color = "muted" if _is_banner_identity_line(line) else "brand"
            print(self._row("  " + line, w, color))
        print(self._row("  Time    : " + clock, w, "primary"))
        sub = subtitle or "Pre-flight setup before mode selection"
        print(self._row("  Task    : " + sub, w, "muted"))
        if title:
            print(self.st("border", "╠") + self.st("border", "═" * (w - 2)) + self.st("border", "╣"))
            print(self._row(f"  Section : {title}", w, "accent"))
        print(self._rule("╠", "═", "╣", w, "border"))

    def footer(self, hint: str = "Tap row   ↑↓ Navigate   Enter/→ Select   B/←/Esc Back   Q Quit") -> None:
        w = self.width()
        print(self._rule("╠", "═", "╣", w, "border"))
        print(self._row("  " + hint, w, "muted"))
        print(self._rule("╚", "═", "╝", w, "border"))

    def _mini_card(self, title: str, value: str, sub: str, width: int, color: str = "primary") -> List[str]:
        inner = width - 2
        return [
            self.st("border", "╭" + "─" * inner + "╮"),
            self.st("border", "│") + self.st(color, self._visible_crop("  " + title.upper(), inner)) + self.st("border", "│"),
            self.st("border", "│") + self.st("fg", self._visible_crop("  " + value, inner)) + self.st("border", "│"),
            self.st("border", "│") + self.st("muted", self._visible_crop("  " + sub, inner)) + self.st("border", "│"),
            self.st("border", "╰" + "─" * inner + "╯"),
        ]

    def _plain_panel(self, title: str, lines: Sequence[str], width: int, height: int, title_color: str = "primary") -> List[str]:
        inner = width - 2
        out = [self.st("border", "╭" + "─" * inner + "╮")]
        out.append(self.st("border", "│") + self.st(title_color, self._visible_crop("  " + title.upper(), inner)) + self.st("border", "│"))
        out.append(self.st("border", "├" + "─" * inner + "┤"))
        body_height = max(0, height - 4)
        for i in range(body_height):
            line = lines[i] if i < len(lines) else ""
            out.append(self.st("border", "│") + self.st("fg", self._visible_crop("  " + line, inner)) + self.st("border", "│"))
        out.append(self.st("border", "╰" + "─" * inner + "╯"))
        return out

    def _join_columns(self, *cols: List[str], sep: str = "  ") -> List[str]:
        h = max(len(c) for c in cols)
        widths = [_ansi_cell_len(c[0]) if c else 0 for c in cols]
        rows = []
        for i in range(h):
            parts = []
            for col, w in zip(cols, widths):
                part = col[i] if i < len(col) else " " * w
                parts.append(part)
            rows.append(sep.join(parts))
        return rows

    def _menu_left_symbol(self, item: MenuItem) -> str:
        """Return the restored left-side menu icon, with Start/UI polished."""
        return self.ICONS.get(item.title, "◆")

    def _menu_right_badge(self, item: MenuItem) -> str:
        """Normalize right-side badges and prevent double brackets such as [[..]]."""
        badge = str(item.badge or "").strip()
        if item.key == "back" or item.title.lower() == "back":
            badge = badge or ".."
        if badge.startswith("[") and badge.endswith("]"):
            badge = badge[1:-1].strip()
        return badge

    def _format_right_badge(self, badge: str, width: int = 0) -> str:
        if not badge:
            return ""
        rendered = f"[{badge}]"
        return _cell_fit(rendered, width, pad=False) if width else rendered

    def _main_nav_text(self, item: MenuItem, inner_width: int, selected: bool) -> str:
        """Compact Main Interface navigation row: Title [BADGE].

        This is intentionally separate from Startup Menu navigation. Startup
        keeps the polished left icons such as [⌂] and [⊞], while the Main
        Interface uses mobile-safe text labels with short right badges.
        """
        marker = "▶" if selected else " "
        badge = self._format_right_badge(self._menu_right_badge(item))
        prefix = f" {marker} "
        # Keep the Main Interface nav compact on Termux: title + one aligned
        # badge column, instead of pushing badges to the far right edge.
        title_width = min(15, max(6, inner_width - _cell_len(prefix) - 1 - _cell_len(badge)))
        title = _cell_fit(item.title, title_width)
        line = prefix + title + (" " + badge if badge else "")
        return _cell_fit(line, inner_width)

    def _render_main_nav_card(self, item: MenuItem, selected: bool, index: int, total: int) -> None:
        """Legacy compact card renderer kept for non-panel menu fallbacks."""
        w = self.width()
        border_color = "selected_border" if selected else "border"
        title_color = "selected" if selected else ("err" if item.key == "exit" else "fg")
        pointer = "▶" if selected else " "
        number = f"{index + 1:02d}/{total:02d}"
        badge = self._format_right_badge(self._menu_right_badge(item))
        fixed_title_width = min(15, max(6, w - 18 - _cell_len(badge)))
        title = _cell_fit(item.title, fixed_title_width)
        main = f" {pointer} {number}  {title}" + (f" {badge}" if badge else "")
        top = "╭" + "─" * (w - 2) + "╮"
        bottom = "╰" + "─" * (w - 2) + "╯"
        print(self.st(border_color, top))
        print(self.st(border_color, "│") + self.st(title_color, self._visible_crop(main, w - 2)) + self.st(border_color, "│"))
        desc = "     " + item.desc
        print(self.st(border_color, "│") + self.st("muted", self._visible_crop(desc, w - 2)) + self.st(border_color, "│"))
        print(self.st(border_color, bottom))

    def _mobile_panel_lines(self, title: str, rows: Sequence[Tuple[str, str]], width: int, title_color: str = "primary") -> List[str]:
        """Dynamic mobile-first panel; every row stays inside the border."""
        inner = max(0, width - 2)
        out = [self.st("border", "╭" + "─" * inner + "╮")]
        out.append(self.st("border", "│") + self.st(title_color, self._visible_crop(" " + title.upper(), inner)) + self.st("border", "│"))
        out.append(self.st("border", "├" + "─" * inner + "┤"))
        for text, color in rows:
            out.append(self.st("border", "│") + self.st(color, self._visible_crop(" " + text, inner)) + self.st("border", "│"))
        out.append(self.st("border", "╰" + "─" * inner + "╯"))
        return out

    def _main_mobile_nav_row(self, item: MenuItem, selected: bool, title_width: int, badge_width: int, inner_width: int) -> str:
        """One row for the Main Interface panel: Title [BADGE], aligned for Termux."""
        pointer = "▶" if selected else " "
        badge = self._format_right_badge(self._menu_right_badge(item))
        title = _cell_fit(item.title, title_width)
        badge_cell = _cell_fit(badge, badge_width, pad=False)
        return _cell_fit(f" {pointer} {title} {badge_cell}", inner_width)

    def _render_main_mobile_panels(self, title: str, subtitle: str, items: Sequence[MenuItem], selected: int) -> None:
        """Mobile Panel UI for the Main Interface: status, menu table, selected preview."""
        w = self.width()
        inner = max(0, w - 2)
        selected_item = items[selected]
        metrics = self._dashboard_metrics()
        crypto = str(metrics.get("crypto_backend") or "unknown")
        folder = str(metrics.get("folder") or "current folder")
        status_rows = [
            (f"Crypto : {crypto}", "ok" if crypto not in {"not ready", "unknown"} else "warn"),
            (f"Scan   : {folder}", "muted"),
            (f"Vaults : {metrics.get('hidden_files', 0)} detected  •  Videos : {metrics.get('total_videos', 0)}", "primary"),
            (f"Now    : {subtitle}", "accent"),
        ]

        lines: List[str] = []
        lines.extend(self._mobile_panel_lines("Status", status_rows, w, "ok"))

        badges = [self._format_right_badge(self._menu_right_badge(item)) for item in items]
        badge_width = max([_cell_len(b) for b in badges] + [0])
        # Leave space for: leading space + pointer + space + title + space + badge.
        title_width = max(8, inner - 4 - badge_width)
        title_width = min(title_width, max([_cell_len(item.title) for item in items] + [8]))
        if title_width + badge_width + 4 > inner:
            title_width = max(8, inner - badge_width - 4)

        lines.append(self.st("border", "╭" + "─" * inner + "╮"))
        lines.append(self.st("border", "│") + self.st("primary", self._visible_crop(" MAIN MENU", inner)) + self.st("border", "│"))
        lines.append(self.st("border", "├" + "─" * inner + "┤"))

        header_rows = self._touch_header_line_count(title)
        touch_map: List[Tuple[int, int]] = []
        for idx, item in enumerate(items):
            row_no = header_rows + len(lines) + 1
            active = idx == selected
            row = self._main_mobile_nav_row(item, active, title_width, badge_width, inner)
            color = "selected" if active else ("err" if item.key == "exit" else "fg")
            lines.append(self.st("border", "│") + self.st(color, row) + self.st("border", "│"))
            touch_map.append((row_no, idx))
        lines.append(self.st("border", "╰" + "─" * inner + "╯"))

        selected_rows = [
            (f"Action : {selected_item.title}", "primary"),
            (f"Info   : {selected_item.desc}", "muted"),
            ("Touch  : tap once to select • tap again to open", "accent"),
        ]
        lines.extend(self._mobile_panel_lines("Selected", selected_rows, w, "accent"))

        self._menu_touch_title = title
        self._menu_touch_map = list(touch_map)
        for line in lines:
            print(line)

    def _touch_header_line_count(self, title: str) -> int:
        """Return printed header rows before menu cards/sidebar rows."""
        w = self.width()
        if title == "Startup Menu":
            return len(_startup_banner_lines(w - 4)) + 6
        if title in {"Main Interface"}:
            return len(_brand_credit_lines(w - 4, compact=(self.compact() or w < 96))) + 6
        return len(_brand_credit_lines(w - 4, compact=(self.compact() or w < 96))) + 6

    def _touch_menu_index(self, title: str, items: Sequence[MenuItem], touch_key: str) -> Optional[int]:
        """Map a Termux touch row to a menu item index. Desktop is unchanged."""
        point = _parse_touch_key(touch_key)
        if point is None or not is_termux():
            return None
        x, y = point
        cached_title = getattr(self, "_menu_touch_title", "")
        if cached_title == title:
            for row_no, idx in getattr(self, "_menu_touch_map", []):
                if row_no == y and 0 <= idx < len(items):
                    return idx
        w = self.width()
        header_rows = self._touch_header_line_count(title)

        # Wide hub layout: touch only the left navigation panel.
        if title in {"Main Interface", "Startup Menu"} and not (self.compact() or w < 118):
            side_w = 27
            if x > side_w:
                return None
            first_item_row = header_rows + 4
            idx = y - first_item_row
            if 0 <= idx < len(items):
                return idx
            return None

        card_height = 4 if title in {"Main Interface", "Startup Menu"} else 5
        first_card_row = header_rows + 1
        if y < first_card_row:
            return None
        idx = (y - first_card_row) // card_height
        row_in_card = (y - first_card_row) % card_height
        # Avoid activating blank space between/around cards; title and description
        # rows are the safest touch targets on mobile.
        if row_in_card == card_height - 1 and title not in {"Main Interface", "Startup Menu"}:
            return None
        if 0 <= idx < len(items):
            return idx
        return None

    def _render_sidebar(self, items: Sequence[MenuItem], selected: int, width: int, height: int, hub_title: str = "") -> List[str]:
        inner = width - 2
        out = [self.st("border", "╭" + "─" * inner + "╮")]
        out.append(self.st("border", "│") + self.st("primary", self._visible_crop("  NAVIGATION", inner)) + self.st("border", "│"))
        out.append(self.st("border", "├" + "─" * inner + "┤"))
        body_height = max(0, height - 4)
        for i in range(body_height):
            if i < len(items):
                item = items[i]
                marker = "▶" if i == selected else " "
                if hub_title == "Main Interface":
                    label = self._main_nav_text(item, inner, i == selected)
                else:
                    icon = self._menu_left_symbol(item)
                    # Startup Menu keeps the left icon style, including [⌂] and [⊞].
                    icon_cell = _cell_fit(icon, 5)
                    label = f" {marker} {icon_cell}  {item.title}"
                color = "selected" if i == selected else ("err" if item.key == "exit" else "fg")
                out.append(self.st("border", "│") + self.st(color, self._visible_crop(label, inner)) + self.st("border", "│"))
            elif i == body_height - 5 and body_height > 12:
                out.append(self.st("border", "│") + self.st("muted", self._visible_crop("", inner)) + self.st("border", "│"))
            elif i >= body_height - 4 and body_height > 12:
                hints = ["  ARROW-KEY CONTROL", "    ↑ / ↓  Move", "    Enter/→ Select", "    B/← Back"]
                idx = i - (body_height - 4)
                out.append(self.st("border", "│") + self.st("muted", self._visible_crop(hints[idx], inner)) + self.st("border", "│"))
            else:
                out.append(self.st("border", "│") + " " * inner + self.st("border", "│"))
        out.append(self.st("border", "╰" + "─" * inner + "╯"))
        return out

    def _render_dashboard_content(self, width: int, selected_item: MenuItem) -> List[str]:
        # Dashboard values must be real, not demo placeholders. Values are cached
        # briefly so the live clock can refresh without rescanning storage every second.
        metrics = self._dashboard_metrics()
        scan_scope = "recursive scan" if self.config.recursive_scan else "current folder"
        last_operation = str(metrics.get("last_operation") or "None")

        # Top stats row.
        card_w = max(20, (width - 6) // 4)
        cards = [
            self._mini_card("Total Videos", str(metrics.get("total_videos", 0)), scan_scope, card_w, "accent"),
            self._mini_card("Total Files", str(metrics.get("total_files", 0)), scan_scope, card_w, "primary"),
            self._mini_card("Hidden Files", str(metrics.get("hidden_files", 0)), "vault videos found", card_w, "ok"),
            self._mini_card("Last Operation", last_operation, "completed action", card_w, "warn"),
        ]
        rows = self._join_columns(*cards)

        # Middle panels.
        left_w = max(40, (width - 2) // 2)
        right_w = width - left_w - 2
        recent = list(metrics.get("recent_lines") or ["No local operations yet."])
        status = [
            "Encryption        AES-256-CTR + HMAC-SHA256",
            f"Scan Folder       {metrics.get('folder', 'unknown')}",
            f"Output Directory  {self.config.default_output_dir or 'current folder'}",
            f"Disk Space        {metrics.get('disk_bar', self._inline_bar(0, 16))}  {metrics.get('disk_text', 'unknown')}",
            f"Crypto Backend    {metrics.get('crypto_backend', 'unknown')}",
            f"History Records   {metrics.get('history_count', 0)} local record(s)",
        ]
        rows.extend(self._join_columns(
            self._plain_panel("Recent Operations", recent, left_w, 10, "primary"),
            self._plain_panel("System Status", status, right_w, 10, "ok"),
        ))

        # Tool check / workflow panel without fake filenames.
        tool = [
            f"Python            {sys.version.split()[0]}",
            f"OpenSSL           {'Ready' if openssl_available() else 'Missing'}",
            f"file              {'Ready' if command_exists('file') else 'Missing'}",
            f"Crypto Backend    {metrics.get('crypto_backend', 'unknown')}",
        ]
        workflow = [
            self._wizard_line(1, "Select Video", 1),
            "",
            "No demo filenames are shown here anymore.",
            "Use New Vault to choose a real clean carrier video.",
            "Use Restore Vault to unlock a real MP4Vault video.",
            f"Current action highlight: {selected_item.title}",
        ]
        bottom_left_w = max(46, width - 38)
        rows.extend(self._join_columns(
            self._plain_panel("Quick Workflow", workflow, bottom_left_w, 10, "accent"),
            self._plain_panel("Required Tools", tool, width - bottom_left_w - 2, 10, "ok"),
        ))
        features = "  [SEC] AES-256 Encryption   [FAST] Efficient   [NAV] Arrow-Key TUI   [SAFE] Real Dashboard Data   [KEY] Keep Passphrase Safe"
        rows.append(self.st("border", "╭" + "─" * (width - 2) + "╮"))
        rows.append(self.st("border", "│") + self.st("primary", self._visible_crop(features, width - 2)) + self.st("border", "│"))
        rows.append(self.st("border", "╰" + "─" * (width - 2) + "╯"))
        return rows

    def _dashboard_metrics(self) -> Dict[str, object]:
        now = time.time()
        cache = getattr(self, "_dashboard_metrics_cache", None)
        if isinstance(cache, dict) and now - float(cache.get("time", 0.0)) < DASHBOARD_METRIC_CACHE_SECONDS:
            return dict(cache.get("data", {}))

        data = collect_dashboard_metrics(self.config, self)
        self._dashboard_metrics_cache = {"time": now, "data": dict(data)}
        return data

    def _render_startup_content(self, width: int, selected_item: MenuItem) -> List[str]:
        # v4.1.9: width-aware startup panels. Long labels are shortened and
        # narrow terminals stack panels vertically to avoid broken borders.
        startup = [
            "Boot Flow     Startup → Check → Main",
            f"Selected      {selected_item.title}",
            "Command Mode  Removed; TUI only",
            "Navigation    ↑↓ + →/← + W/S",
            "UI Settings   Theme + timezone",
            "Install       Ask → install → recheck",
        ]
        readiness = [
            "[OK] Python       Runtime ready",
            "[OK] Banner       Manual dense 3-D renderer",
            "[OK] OpenSSL      Required crypto backend",
            "[OK] file         Required video detection",
            "[OK] Crypto       Auto-selected",
        ]
        if width < 92:
            rows = []
            rows.extend(self._plain_panel("Startup Control", startup, width, 10, "accent"))
            rows.extend(self._plain_panel("Required Tool Matrix", readiness, width, 9, "ok"))
        else:
            left_w = max(40, min((width - 2) // 2, width - 42))
            right_w = max(38, width - left_w - 2)
            rows = self._join_columns(
                self._plain_panel("Startup Control", startup, left_w, 10, "accent"),
                self._plain_panel("Required Tool Matrix", readiness, right_w, 10, "ok"),
            )
        guide = [
            "1. Start MP4Vault from this startup menu.",
            "2. Accept or run the required tool check.",
            "3. Create an encrypted MP4 from New Vault.",
            "4. Upload using the official Photos app if desired.",
            "5. Restore later with the video and passphrase.",
        ]
        rows.extend(self._plain_panel("Workflow Preview", guide, width, 9, "primary"))
        return rows

    def _inline_bar(self, pct: int, width: int = 20) -> str:
        pct = max(0, min(100, pct))
        filled = int(width * pct / 100)
        return "▰" * filled + "▱" * (width - filled)

    def _wizard_line(self, active: int, label: str, step: int) -> str:
        parts = []
        names = ["Select Video", "Select File(s)", "Encryption", "Output", "Build Vault"]
        for i, name in enumerate(names, 1):
            circle = f"●{i}" if i == active else f"○{i}"
            parts.append(f"{circle} {name}")
        return "  ━━ ".join(parts)

    def render_hub(self, title: str, subtitle: str, items: Sequence[MenuItem], selected: int) -> None:
        self.clear()
        w = self.width()
        if title == "Startup Menu":
            self.startup_header(title, subtitle)
        else:
            # Keep the full Main Interface inside the same bordered frame as
            # other screens. The previous wide hub printed raw identity/status
            # lines, which looked like they had escaped the layout box.
            self.header(title, subtitle)
        if self.compact() or w < 118:
            if title == "Main Interface":
                self._render_main_mobile_panels(title, subtitle, items, selected)
                self.footer("Tap row   ↑↓ Move   Enter/→ Open   B/← Back   Q Quit")
                return
            self._menu_touch_title = ""
            self._menu_touch_map = []
            for idx, item in enumerate(items):
                self.menu_card(item, selected == idx, idx, len(items))
            self.footer()
            return
        side_w = 27
        content_w = w - side_w - 3
        selected_item = items[selected]
        side = self._render_sidebar(items, selected, side_w, 34, title)
        if title == "Startup Menu":
            content = self._render_startup_content(content_w, selected_item)
        else:
            content = self._render_dashboard_content(content_w, selected_item)
        h = max(len(side), len(content))
        for i in range(h):
            l = side[i] if i < len(side) else " " * side_w
            r = content[i] if i < len(content) else ""
            print(l + "  " + r)
        self.footer("↑↓ Navigate   Enter/→ Select   B/←/Esc Back   Q Quit   W/S fallback")

    def choose(self, title: str, subtitle: str, items: Sequence[MenuItem], *, allow_back: bool = True, allow_quit: bool = True) -> Optional[str]:
        if not items:
            self.message_screen(title, "No selectable items.")
            return None
        selected = 0
        alt = _explorer_enter_screen()
        previous_smooth_state = getattr(self, "_smooth_screen_active", False)
        self._smooth_screen_active = bool(alt)
        try:
            while True:
                if title in {"Main Interface", "Startup Menu"}:
                    self.render_hub(title, subtitle, items, selected)
                else:
                    self.header(title, subtitle)
                    self._render_refined_cards(items, selected)
                    self.footer()
                if sys.stdout.isatty():
                    sys.stdout.write("\033[J")
                    sys.stdout.flush()
                key = read_action_key(timeout=LIVE_CLOCK_REFRESH_SECONDS)
                if key == TIMEOUT_INPUT:
                    continue
                if key.startswith(TOUCH_INPUT_PREFIX):
                    tapped = self._touch_menu_index(title, items, key)
                    if tapped is None:
                        continue
                    if tapped == selected:
                        return items[selected].key
                    selected = tapped
                    continue
                if key in {"up", "k", "w"}:
                    selected = (selected - 1) % len(items)
                elif key in {"down", "j", "s"}:
                    selected = (selected + 1) % len(items)
                elif key in {"enter", "right", " "}:
                    return items[selected].key
                elif key in {"b", "backspace", "left", "esc"} and allow_back:
                    return None
                elif key == "q" and allow_quit:
                    return "__quit__"
                elif key.isdigit():
                    n = int(key)
                    if 1 <= n <= min(9, len(items)):
                        return items[n - 1].key
        finally:
            self._smooth_screen_active = previous_smooth_state
            _explorer_leave_screen(alt)

    def _render_refined_cards(self, items: Sequence[MenuItem], selected: int) -> None:
        w = self.width()
        for idx, item in enumerate(items):
            active = idx == selected
            border = "selected_border" if active else "border"
            body = "selected" if active else "fg"
            icon = self._menu_left_symbol(item)
            right_badge = self._format_right_badge(self._menu_right_badge(item))
            top = "╭" + "─" * (w - 2) + "╮"
            print(self.st(border, top))
            main = f" {'▶' if active else ' '} {idx+1:02d}  {icon}  {item.title}"
            if right_badge:
                available = w - 2 - _cell_len(main) - _cell_len(right_badge)
                main = main + " " * max(1, available) + right_badge
            print(self.st(border, "│") + self.st(body, self._visible_crop(main, w - 2)) + self.st(border, "│"))
            desc = f"     {item.desc}"
            print(self.st(border, "│") + self.st("muted", self._visible_crop(desc, w - 2)) + self.st(border, "│"))
            strip = "     " + (self._inline_bar(100 if active else 18, min(32, w - 12)) if active else "")
            print(self.st(border, "│") + self.st("accent" if active else "muted", self._visible_crop(strip, w - 2)) + self.st(border, "│"))
            print(self.st(border, "╰" + "─" * (w - 2) + "╯"))

    def tool_check_report(self, status: Dict[str, object], title: str = "Tool Check") -> None:
        self.header(title, "Branded MP4Vault pre-flight • all items are required")
        w = self.width()
        missing = set(status.get("missing_required") or [])
        matrix_color = "err" if missing else "ok"
        rows = [
            ("Python", sys.version.split()[0], "python" not in missing),
            ("OpenSSL", str(status.get("openssl_path") or "missing"), "openssl" not in missing),
            ("file", str(status.get("file_path") or "missing"), "file" not in missing),
            ("Package Manager", str(status.get("package_manager") or "not detected"), bool(status.get("package_manager"))),
            ("Crypto Backend", str(status.get("requested_crypto_backend")), not missing),
        ]

        # Matrix rule:
        # - all required tools ready  -> full matrix green
        # - any required tool missing -> full matrix red
        print(self.st(matrix_color, "╭" + "─" * (w - 2) + "╮"))
        print(self.st(matrix_color, "│") + self.st(matrix_color, self._visible_crop("  [CHECK] REQUIRED TOOL MATRIX", w - 2)) + self.st(matrix_color, "│"))
        print(self.st(matrix_color, "├" + "─" * (w - 2) + "┤"))
        for name, value, ok in rows:
            mark = "[OK]" if ok else "[X]"
            line = f"  {mark} {name:<18} {value}"
            print(self.st(matrix_color, "│") + self.st(matrix_color, self._visible_crop(line, w - 2)) + self.st(matrix_color, "│"))
        print(self.st(matrix_color, "├" + "─" * (w - 2) + "┤"))
        if missing:
            msg = "Missing required tools: " + ", ".join(sorted(missing))
            print(self.st(matrix_color, "│") + self.st(matrix_color, self._visible_crop("  " + msg, w - 2)) + self.st(matrix_color, "│"))
        else:
            print(self.st(matrix_color, "│") + self.st(matrix_color, self._visible_crop("  [OK] All required systems operational", w - 2)) + self.st(matrix_color, "│"))
        print(self.st(matrix_color, "╰" + "─" * (w - 2) + "╯"))

    def progress(self, label: str, done: int, total: int, width: int = 34) -> None:
        total = max(0, total)
        pct = 100 if total == 0 and done > 0 else (0 if total <= 0 else min(100, int(done * 100 / total)))
        term_w = _progress_usable_width()

        sizes = ""
        if total > 1024:
            raw_sizes = f" {human_size(done)}/{human_size(total)}"
            sizes_w = max(0, min(18, term_w // 4, _cell_len(raw_sizes)))
            sizes = _cell_fit(raw_sizes, sizes_w, pad=False) if sizes_w else ""

        label_w = max(8, min(24, term_w - _cell_len(sizes) - 20))
        bar_w = max(8, min(width, term_w - label_w - _cell_len(sizes) - 10))
        bar_w = max(8, min(bar_w, 28 if is_termux() else 42))
        filled = int(bar_w * pct / 100)

        # Single-line progress: cropped to terminal width and cleared before repaint.
        # This prevents Termux from wrapping each update into a new line.
        if pct >= 100:
            bar = self.st("ok", "▰" * bar_w)
        else:
            filled_part = self.st("ok", "▰" * max(0, filled))
            cursor = self.st("accent", "◉")
            empty_part = self.st("muted", "▱" * max(0, bar_w - filled - 1))
            bar = filled_part + cursor + empty_part

        label_text = _cell_fit(label, label_w, pad=False)
        line = (
            "  "
            + bar
            + f" {pct:3d}%  "
            + self.st("primary", label_text)
            + self.st("muted", sizes)
        )
        _progress_write_line(self, line, label=label, done=done, total=total)

    def spinner(self, label: str, seconds: float = 0.15) -> None:
        frames = ["◐", "◓", "◑", "◒"]
        end = time.time() + seconds
        i = 0
        while time.time() < end:
            sys.stdout.write("\r  " + self.st("accent", frames[i % 4]) + " " + self.st("primary", label))
            sys.stdout.flush()
            time.sleep(0.05)
            i += 1
        sys.stdout.write("\r  " + self.st("ok", "[OK]") + " " + self.st("primary", label) + "\n")
        sys.stdout.flush()

def _drain_pending_input(fd: int, limit: int = 192, idle_wait: float = 0.003) -> None:
    """Discard leftover bytes from a touch/scroll escape burst.

    Mobile terminals may send a burst of drag packets for one physical swipe.
    Draining after an accepted gesture prevents queued packets from being read
    on the next frame and making the selected row jump/glitch.
    """
    if not sys.stdin.isatty():
        return
    drained = 0
    try:
        while drained < limit:
            r, _, _ = select.select([sys.stdin], [], [], max(0.0, float(idle_wait)))
            if not r:
                break
            chunk = os.read(fd, 1)
            if not chunk:
                break
            drained += 1
    except Exception:
        pass


def _flush_pending_input(fd: int) -> None:
    """Hard-clear queued terminal input after a completed touch gesture."""
    try:
        termios.tcflush(fd, termios.TCIFLUSH)
    except Exception:
        pass


def _parse_touch_key(key: str) -> Optional[Tuple[int, int]]:
    """Parse internal touch key format into 1-based terminal x/y."""
    if not key.startswith(TOUCH_INPUT_PREFIX):
        return None
    try:
        _prefix, x_text, y_text = key.split(":", 2)
        return int(x_text), int(y_text)
    except Exception:
        return None


SWIPE_SENSITIVITY_MIN = 1
SWIPE_SENSITIVITY_MAX = 30
SWIPE_SENSITIVITY_DEFAULT = 21


def _clamp_swipe_sensitivity(value: object) -> int:
    """Clamp Android swipe sensitivity to the user-facing 1-30 range."""
    try:
        level = int(value)
    except Exception:
        level = SWIPE_SENSITIVITY_DEFAULT
    return max(SWIPE_SENSITIVITY_MIN, min(SWIPE_SENSITIVITY_MAX, level))


def _swipe_thresholds() -> Tuple[int, int, int, int]:
    """Return dynamic vertical/horizontal thresholds from sensitivity.

    The expanded 1-30 scale gives Android users a real tuning range. Higher
    levels accept shorter finger movement, relax diagonal dominance, and feel
    closer to quick arrow-key navigation on Termux.
    """
    level = _clamp_swipe_sensitivity(RUNTIME_SWIPE_SENSITIVITY)

    # Level 1 is deliberate/stable. Level 30 is ultra-sensitive: a tiny
    # one-cell vertical/horizontal movement can navigate.
    vertical_cells = max(1, 10 - ((level + 1) // 2))
    horizontal_cells = max(1, 15 - ((level + 1) // 2))

    if level <= 8:
        dominance_num = 5
    elif level <= 18:
        dominance_num = 4
    elif level <= 26:
        dominance_num = 3
    else:
        dominance_num = 2
    dominance_den = 3
    return vertical_cells, horizontal_cells, dominance_num, dominance_den


def _swipe_cooldown_seconds() -> float:
    """Return repeat cooldown for accepted swipe events."""
    level = _clamp_swipe_sensitivity(RUNTIME_SWIPE_SENSITIVITY)
    return max(0.035, 0.23 - (level * 0.006))


def _swipe_gesture_lock_seconds() -> float:
    """Return lock window that absorbs late packets after a gesture."""
    level = _clamp_swipe_sensitivity(RUNTIME_SWIPE_SENSITIVITY)
    return max(0.020, 0.105 - (level * 0.0025))


def _swipe_sensitivity_bar(level: int, width: int = 15) -> str:
    """Render a compact progress-bar style sensitivity meter."""
    level = _clamp_swipe_sensitivity(level)
    filled = int(round((level / SWIPE_SENSITIVITY_MAX) * width))
    filled = max(0, min(width, filled))
    return "▰" * filled + "▱" * (width - filled)


def _swipe_sensitivity_desc(level: int) -> str:
    level = _clamp_swipe_sensitivity(level)
    if level <= 6:
        label = "Stable"
    elif level <= 12:
        label = "Balanced"
    elif level <= 20:
        label = "Fast"
    elif level <= 26:
        label = "Very fast"
    else:
        label = "Ultra"
    return f"{_swipe_sensitivity_bar(level)}  {level}/{SWIPE_SENSITIVITY_MAX}  {label}"


def _touch_navigation_event(nav: str) -> str:
    """Convert one touch gesture into one keyboard-like navigation event.

    Keyboard arrows feel stable because the terminal receives one clean key at a
    predictable repeat rate. Fast swipes are different: Termux can send a burst
    of press/motion/wheel/release packets. This lock makes accepted touch
    gestures behave like arrow-key repeat instead of raw packet spam.
    """
    global _TOUCH_LAST_SWIPE_AT, _TOUCH_GESTURE_LOCK_UNTIL
    if not nav:
        return ""
    now = time.monotonic()
    if now < _TOUCH_GESTURE_LOCK_UNTIL:
        return IGNORED_INPUT
    if now - _TOUCH_LAST_SWIPE_AT < _swipe_cooldown_seconds():
        return IGNORED_INPUT
    _TOUCH_LAST_SWIPE_AT = now
    _TOUCH_GESTURE_LOCK_UNTIL = now + _swipe_gesture_lock_seconds()
    return nav


def _touch_tap_event(point: Tuple[int, int]) -> str:
    """Return ENTER on Android/Termux double-tap, otherwise a normal tap key.

    A single tap keeps the existing behaviour: it selects the row under the
    finger. A second tap within the threshold triggers Enter anywhere on-screen,
    so the user does not need to tap the exact selected card again.
    """
    global _TOUCH_LAST_TAP_AT, _TOUCH_LAST_TAP_POINT
    x, y = point
    now = time.monotonic()
    is_double_tap = (
        _TOUCH_LAST_TAP_POINT is not None
        and now - _TOUCH_LAST_TAP_AT <= TOUCH_DOUBLE_TAP_SECONDS
    )
    _TOUCH_LAST_TAP_AT = now
    _TOUCH_LAST_TAP_POINT = point
    return "enter" if is_double_tap else f"{TOUCH_INPUT_PREFIX}{x}:{y}"


def _touch_swipe_key(start: Tuple[int, int], current: Tuple[int, int]) -> str:
    """Translate a completed gesture into one precise navigation key.

    Coordinates are terminal cells. Y grows downward, but mobile users expect a
    finger swipe upward to move down through a list, so vertical gestures are
    mapped using normal phone scroll behaviour. The dominance check rejects
    diagonal/noisy movements instead of guessing the direction too early.
    """
    sx, sy = start
    x, y = current
    dx = x - sx
    dy = y - sy
    abs_dx = abs(dx)
    abs_dy = abs(dy)

    vertical_cells, horizontal_cells, dominance_num, dominance_den = _swipe_thresholds()
    vertical_is_dominant = (
        abs_dy >= vertical_cells
        and abs_dy * dominance_den >= max(1, abs_dx) * dominance_num
    )
    horizontal_is_dominant = (
        abs_dx >= horizontal_cells
        and abs_dx * dominance_den >= max(1, abs_dy) * dominance_num
    )

    if vertical_is_dominant:
        return "down" if dy < 0 else "up"
    if horizontal_is_dominant:
        return "right" if dx > 0 else "left"
    return ""


def _decode_sgr_mouse(seq: bytes) -> str:
    """Decode xterm SGR mouse/touch events used by Termux when enabled.

    Tap is emitted on release, not press. Swipe direction is also decided on
    release from the full gesture vector. That avoids mid-drag direction flips
    and prevents fast Termux packet bursts from moving the menu more than once.
    """
    global _TOUCH_START, _TOUCH_LAST, _TOUCH_SWIPED

    if not is_termux() or not seq.startswith(b"\x1b[<") or len(seq) < 7:
        return IGNORED_INPUT
    final = seq[-1:]
    if final not in {b"M", b"m"}:
        return IGNORED_INPUT
    try:
        payload = seq[3:-1].decode("ascii", errors="strict")
        button_text, x_text, y_text = payload.split(";", 2)
        button = int(button_text)
        x = int(x_text)
        y = int(y_text)
    except Exception:
        return IGNORED_INPUT
    if x <= 0 or y <= 0:
        return IGNORED_INPUT

    # Mouse wheel / terminal scroll packets. Some Termux builds emit these for
    # short vertical swipes rather than drag packets. Throttle them because a
    # single finger swipe can emit several wheel packets in Termux.
    if final == b"M" and button in {64, 65}:
        return _touch_navigation_event("up" if button == 64 else "down")

    current = (x, y)
    is_motion = bool(button & 32)
    is_left_press = final == b"M" and (button & 3) == 0 and not is_motion

    if is_left_press:
        _TOUCH_START = current
        _TOUCH_LAST = current
        _TOUCH_SWIPED = False
        return IGNORED_INPUT

    if is_motion:
        if _TOUCH_START is None:
            _TOUCH_START = current
        _TOUCH_LAST = current
        return IGNORED_INPUT

    if final == b"m":
        start = _TOUCH_START
        last = _TOUCH_LAST or current
        _TOUCH_START = None
        _TOUCH_LAST = None
        _TOUCH_SWIPED = False
        if start is None:
            return IGNORED_INPUT
        nav = _touch_swipe_key(start, last)
        if nav:
            _TOUCH_SWIPED = True
            return _touch_navigation_event(nav)
        return _touch_tap_event(current)

    return IGNORED_INPUT

def _termux_touch_sequence(enable: bool) -> str:
    """Enable/disable lightweight SGR touch reporting inside Termux.

    Enable press, drag-motion, and SGR coordinate reporting. Drag mode is
    required for short thumb swipes; no-echo touch mode prevents raw packets
    from printing if Android sends a burst during redraw.
    """
    if not is_termux() or not sys.stdout.isatty():
        return ""
    mode = "h" if enable else "l"
    return f"[?1000{mode}[?1002{mode}[?1006{mode}"


def _begin_termux_touch_mode() -> str:
    """Enable touch reporting and keep stdin no-echo until the screen exits.

    read_key() only owns the terminal while it is actively waiting for a key.
    A fast Android swipe can arrive during a redraw gap; if ECHO is on, Termux
    prints the raw SGR packet into the UI. Keeping stdin in cbreak/no-echo for
    the whole touch-enabled screen prevents those packets from ever being
    painted as text.
    """
    if not is_termux() or not sys.stdin.isatty() or not sys.stdout.isatty():
        return ""
    try:
        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        new_attrs = termios.tcgetattr(fd)
        new_attrs[3] = new_attrs[3] & ~(termios.ECHO | termios.ICANON)
        new_attrs[6][termios.VMIN] = 1
        new_attrs[6][termios.VTIME] = 0
        termios.tcsetattr(fd, termios.TCSADRAIN, new_attrs)
        _TOUCH_TERMIOS_STACK.append((fd, old))
    except Exception:
        pass
    return _termux_touch_sequence(True)


def _end_termux_touch_mode() -> str:
    """Disable Termux touch reporting and restore the terminal state."""
    seq = _termux_touch_sequence(False)
    try:
        if sys.stdin.isatty():
            fd = sys.stdin.fileno()
            try:
                termios.tcflush(fd, termios.TCIFLUSH)
            except Exception:
                pass
            for i in range(len(_TOUCH_TERMIOS_STACK) - 1, -1, -1):
                saved_fd, saved_attrs = _TOUCH_TERMIOS_STACK[i]
                if saved_fd == fd:
                    _TOUCH_TERMIOS_STACK.pop(i)
                    termios.tcsetattr(fd, termios.TCSADRAIN, saved_attrs)
                    break
    except Exception:
        pass
    return seq


def _decode_escape_key(seq: bytes) -> str:
    """Decode only trusted keyboard escape sequences.

    The old reader accepted any escape sequence ending with A/B/C/D as an arrow.
    On mobile terminals, swipe/touch/scroll packets can also contain those final
    bytes, so they accidentally moved the menu selection. This decoder is strict:
    real arrows are accepted; mouse/touch/scroll/unknown sequences are ignored.
    """
    if seq == b"\x1b":
        return "esc"

    touch = _decode_sgr_mouse(seq)
    if touch != IGNORED_INPUT:
        return touch

    # Common arrows: ESC [ A/B/C/D and ESC O A/B/C/D.
    exact = {
        b"\x1b[A": "up",
        b"\x1b[B": "down",
        b"\x1b[C": "right",
        b"\x1b[D": "left",
        b"\x1bOA": "up",
        b"\x1bOB": "down",
        b"\x1bOC": "right",
        b"\x1bOD": "left",
        b"\x1b[5~": "pageup",
        b"\x1b[6~": "pagedown",
    }
    if seq in exact:
        return exact[seq]

    # Modified arrows from desktop terminals, e.g. ESC [ 1 ; 5 A.
    if seq.startswith(b"\x1b[") and len(seq) >= 4:
        final = seq[-1:]
        body = seq[2:-1]
        if final in b"ABCD" and body and all(ch in b"0123456789;" for ch in body):
            if final == b"A":
                return "up"
            if final == b"B":
                return "down"
            if final == b"C":
                return "right"
            if final == b"D":
                return "left"
        if final == b"~" and body in {b"5", b"6"}:
            return "pageup" if body == b"5" else "pagedown"

    # Explicitly ignore mouse/touch/focus/scroll sequences.
    if seq.startswith((b"\x1b[M", b"\x1b[<", b"\x1b[?", b"\x1b[I", b"\x1b[O")):
        return IGNORED_INPUT

    return IGNORED_INPUT


def _read_ansi_packet(fd: int, first: bytes = b"\x1b", per_byte_timeout: float = 0.045) -> bytes:
    """Read one complete ANSI/SGR packet without swallowing the next gesture."""
    seq = first
    while True:
        r, _, _ = select.select([sys.stdin], [], [], max(0.0, float(per_byte_timeout)))
        if not r:
            break
        b = os.read(fd, 1)
        seq += b
        if not b:
            break
        # CSI/SS3 sequence final byte. Do not use "endswith(A/B)" later;
        # decoding stays strict in _decode_escape_key().
        if len(seq) >= 3 and 64 <= b[0] <= 126:
            if seq.startswith((b"\x1b[", b"\x1bO")):
                if b in b"ABCD~MmIOPQRSFHZm":
                    break
            else:
                break
        if len(seq) >= 48:
            break
    return seq


def _touch_wheel_nav_from_seq(seq: bytes) -> str:
    """Return navigation direction from a Termux SGR wheel packet, if any."""
    if not seq.startswith(b"\x1b[<") or len(seq) < 7 or seq[-1:] != b"M":
        return ""
    try:
        payload = seq[3:-1].decode("ascii", errors="strict")
        button_text, _x_text, _y_text = payload.split(";", 2)
        button = int(button_text)
    except Exception:
        return ""
    if button == 64:
        return "up"
    if button == 65:
        return "down"
    return ""


def _read_wheel_burst_result(fd: int, seq: bytes, decoded: str) -> Tuple[bytes, str]:
    """Coalesce a fast Termux wheel-style swipe into one keyboard-like key.

    Some Android/Termux builds report a finger swipe as several SGR wheel
    packets instead of a clean press-drag-release sequence. Arrow-key hold does
    not glitch because it is rate-limited by the terminal. This helper applies
    the same idea: collect the tiny wheel burst briefly, pick one direction, and
    return one synthetic navigation key.
    """
    first_nav = _touch_wheel_nav_from_seq(seq)
    if not first_nav or decoded not in {"up", "down", IGNORED_INPUT}:
        return seq, decoded

    counts = {"up": 0, "down": 0}
    counts[first_nav] += 1
    current_seq = seq
    deadline = time.monotonic() + TOUCH_WHEEL_BURST_SECONDS

    while time.monotonic() < deadline:
        wait = max(0.0, deadline - time.monotonic())
        r, _, _ = select.select([sys.stdin], [], [], wait)
        if not r:
            break
        first = os.read(fd, 1)
        if not first:
            break
        if first != b"\x1b":
            continue
        packet = _read_ansi_packet(fd, first)
        nav = _touch_wheel_nav_from_seq(packet)
        if nav:
            counts[nav] += 1
            current_seq = packet
            continue
        other = _decode_escape_key(packet)
        if other != IGNORED_INPUT:
            return packet, other

    chosen = "down" if counts["down"] >= counts["up"] else "up"
    return current_seq, _touch_navigation_event(chosen)


def _settle_touch_burst(fd: int, *, explorer_touch: bool, accepted: bool) -> None:
    """Lightly drain late Android touch bytes before redraw.

    The previous hard ``tcflush`` + long explorer wait removed most glitches but
    made navigation feel slow. Now that touch screens stay in no-echo mode and
    1002 drag reporting is disabled, a short drain is enough and does not make
    the explorer feel stuck.
    """
    if not accepted:
        return
    time.sleep(TOUCH_EXPLORER_SETTLE_SECONDS if explorer_touch else TOUCH_NORMAL_SETTLE_SECONDS)
    _drain_pending_input(
        fd,
        limit=TOUCH_EXPLORER_DRAIN_LIMIT if explorer_touch else 120,
        idle_wait=TOUCH_EXPLORER_DRAIN_WAIT_SECONDS if explorer_touch else 0.002,
    )


def _read_stable_touch_result(fd: int, seq: bytes, decoded: str) -> Tuple[bytes, str]:
    """Swallow Termux drag-motion packets until release produces one result.

    The file explorer is redraw-heavy. Returning IGNORED_INPUT for every motion
    packet causes visible flicker/glitching while the finger is still moving.
    This helper keeps reading the same physical touch gesture and returns only
    the final tap/swipe decision.
    """
    if not seq.startswith(b"\x1b[<") or decoded != IGNORED_INPUT:
        return seq, decoded
    if _TOUCH_START is None:
        return seq, decoded

    current_seq = seq
    current_decoded = decoded
    for _ in range(TOUCH_GESTURE_MAX_PACKETS):
        r, _, _ = select.select([sys.stdin], [], [], TOUCH_GESTURE_PACKET_WAIT_SECONDS)
        if not r:
            break
        first = os.read(fd, 1)
        if not first:
            break
        if first != b"\x1b":
            # Non-escape input during a touch gesture is noise; ignore it.
            continue
        current_seq = _read_ansi_packet(fd, first)
        current_decoded = _decode_escape_key(current_seq)
        if not current_seq.startswith(b"\x1b[<"):
            return current_seq, current_decoded
        if current_decoded != IGNORED_INPUT:
            return current_seq, current_decoded
    return current_seq, current_decoded


def read_key(timeout: Optional[float] = None, *, touch_profile: str = "normal") -> str:
    """Read one key with robust Termux touch handling and live-clock timeout.

    For touch gestures, drag-motion packets are absorbed until a final tap/swipe
    result is available. This prevents redraw-heavy screens such as the file
    explorer from repainting on every intermediate Termux motion packet.
    """
    if not sys.stdin.isatty():
        raw = input().strip().lower()
        return raw[:1] if raw else "enter"
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    explorer_touch = touch_profile == "explorer"
    try:
        tty.setcbreak(fd)
        if timeout is not None:
            r, _, _ = select.select([sys.stdin], [], [], max(0.0, float(timeout)))
            if not r:
                return TIMEOUT_INPUT
        first = os.read(fd, 1)
        if not first:
            return ""
        if first in {b"\r", b"\n"}:
            return "enter"
        if first == b" ":
            return " "
        if first in {b"\x7f", b"\b"}:
            return "backspace"
        if first == b"\x1b":
            seq = _read_ansi_packet(fd, first)
            decoded = _decode_escape_key(seq)
            is_touch_packet = seq.startswith(b"\x1b[<")
            if is_touch_packet:
                seq, decoded = _read_wheel_burst_result(fd, seq, decoded)
                seq, decoded = _read_stable_touch_result(fd, seq, decoded)
                accepted_touch = decoded in {"up", "down", "left", "right", "enter"} or decoded.startswith(TOUCH_INPUT_PREFIX)
                _settle_touch_burst(fd, explorer_touch=explorer_touch, accepted=accepted_touch)
                if not accepted_touch and decoded == IGNORED_INPUT:
                    _drain_pending_input(
                        fd,
                        limit=260 if explorer_touch else 160,
                        idle_wait=0.006 if explorer_touch else 0.003,
                    )
            elif decoded == IGNORED_INPUT:
                _drain_pending_input(fd, limit=260 if explorer_touch else 192, idle_wait=0.004 if explorer_touch else 0.003)
            return decoded
        try:
            ch = first.decode("utf-8", errors="ignore").lower()
        except Exception:
            ch = ""
        return ch
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


def read_action_key(timeout: Optional[float] = None, *, touch_profile: str = "normal") -> str:
    """Read the next meaningful key without repainting on touch noise.

    Arrow-key hold feels smooth because each repeat is a real navigation key.
    Touch gestures can produce ignored press/motion packets before the final
    swipe/tap result. Returning to the caller on those ignored packets causes a
    heavy menu/explorer redraw with no state change, which looks like a glitch.
    This wrapper keeps consuming ignored touch noise inside the same frame and
    returns only timeout or an actionable key.
    """
    while True:
        key = read_key(timeout=timeout, touch_profile=touch_profile)
        if key != IGNORED_INPUT:
            return key



def _reset_touch_tap_state() -> None:
    """Reset double-tap memory when entering a non-menu wait screen."""
    global _TOUCH_LAST_TAP_AT, _TOUCH_LAST_TAP_POINT
    _TOUCH_LAST_TAP_AT = 0.0
    _TOUCH_LAST_TAP_POINT = None


def wait_continue(accepted: Sequence[str] = ("enter", "right", " ", "q", "b", "left", "esc")) -> str:
    """Wait for a continue key and enable Android/Termux double-tap.

    Menu screens already enable SGR touch while drawing cards. Static screens
    such as About and Workflow Guide do not enter that menu loop, so touch
    reporting must be enabled here as well. Single taps are ignored; double tap
    anywhere is decoded by read_key() as Enter.
    """
    accepted_keys = set(accepted)
    _reset_touch_tap_state()
    touch_enabled = False
    try:
        if is_termux() and sys.stdout.isatty():
            sys.stdout.write(_begin_termux_touch_mode())
            sys.stdout.flush()
            touch_enabled = True
        while True:
            key = read_action_key()
            if key == TIMEOUT_INPUT or key.startswith(TOUCH_INPUT_PREFIX):
                continue
            if key in accepted_keys:
                return key
    finally:
        if touch_enabled:
            try:
                sys.stdout.write(_end_termux_touch_mode())
                sys.stdout.flush()
            except Exception:
                pass


def apply_runtime_preferences(config: Config) -> None:
    global RUNTIME_SWIPE_SENSITIVITY
    aliases = {"auto": "auto", "cryptography": "cryptography", "openssl": "openssl-cli", "openssl-cli": "openssl-cli"}
    os.environ["MP4VAULT_CRYPTO_BACKEND"] = aliases.get(config.crypto_backend, "auto")
    config.swipe_sensitivity = _clamp_swipe_sensitivity(getattr(config, "swipe_sensitivity", SWIPE_SENSITIVITY_DEFAULT))
    RUNTIME_SWIPE_SENSITIVITY = config.swipe_sensitivity
    if not config.color:
        os.environ["NO_COLOR"] = "1"
    else:
        os.environ.pop("NO_COLOR", None)


def resolve_path_input(text: str) -> Path:
    return expand_path(text.strip())


def is_vault_video(path: Path) -> bool:
    """Return True when a video already contains an MP4Vault footer."""
    if not path.is_file():
        return False
    try:
        read_footer(path)
        return True
    except Exception:
        return False


def dashboard_scan_folder(config: Config) -> Path:
    """Folder used for dashboard counts: configured scan folder, then current folder."""
    if config.default_scan_dir:
        try:
            candidate = resolve_path_input(config.default_scan_dir)
            if candidate.exists() and candidate.is_dir():
                return candidate.resolve()
        except Exception:
            pass
    return Path.cwd().resolve()


def collect_dashboard_metrics(config: Config, tui: Optional[LumenTUI] = None) -> Dict[str, object]:
    """Collect real dashboard values without demo placeholders.

    Total videos/files/hidden files are counted from the configured scan folder
    or the current working directory. Hidden files means MP4Vault videos with a
    valid public footer. The scan respects the Recursive scan setting.
    """
    folder = dashboard_scan_folder(config)
    pattern = "**/*" if config.recursive_scan else "*"
    total_files = 0
    total_videos = 0
    hidden_files = 0

    try:
        iterator = folder.glob(pattern)
        for path in iterator:
            try:
                if not path.is_file() or path.name.startswith("."):
                    continue
                total_files += 1
                if detect_video(path):
                    total_videos += 1
                    if is_vault_video(path):
                        hidden_files += 1
            except Exception:
                continue
    except Exception:
        pass

    history_count = 0
    recent_lines: List[str] = []
    try:
        entries = IndexDB(index_path()).list_entries()
        history_count = len(entries)
        for row in entries[:5]:
            path = Path(str(row["vault_path"]))
            status = str(row["status"] or "indexed").upper()
            created = display_time(row["created_utc"], config)
            recent_lines.append(f"[{status[:6]}] {path.name} • {created}")
    except Exception:
        recent_lines = []

    if not recent_lines:
        recent_lines = ["No local operations yet."]

    try:
        usage = shutil.disk_usage(folder)
        used = max(0, usage.total - usage.free)
        pct = int(used * 100 / usage.total) if usage.total else 0
        disk_bar = (tui._inline_bar(pct, 16) if tui is not None and hasattr(tui, "_inline_bar") else "")
        disk_text = f"{human_size(usage.free)} free"
    except Exception:
        disk_bar = ""
        disk_text = "unknown"

    try:
        crypto_backend = select_crypto_backend()
    except Exception:
        crypto_backend = "not ready"

    return {
        "folder": str(folder),
        "total_files": total_files,
        "total_videos": total_videos,
        "hidden_files": hidden_files,
        "history_count": history_count,
        "recent_lines": recent_lines,
        "last_operation": str(getattr(config, "last_operation", "") or "").strip(),
        "disk_bar": disk_bar,
        "disk_text": disk_text,
        "crypto_backend": crypto_backend,
    }


def set_last_operation(config: Config, label: str, tui: Optional[LumenTUI] = None) -> None:
    """Store the last completed workflow for the dashboard card."""
    config.last_operation = label.strip() or "None"
    save_config(config)
    if tui is not None and hasattr(tui, "_dashboard_metrics_cache"):
        try:
            delattr(tui, "_dashboard_metrics_cache")
        except Exception:
            pass


def _safe_rel(path: Path, base: Path) -> str:
    try:
        return str(path.relative_to(base))
    except Exception:
        return path.name


def _path_badge(path: Path, mode: str) -> str:
    if path.is_dir():
        return "DIR"
    if mode == "carrier":
        return "CARRIER"
    if mode == "vault":
        return "VAULT"
    return "FILE"


def _path_title(path: Path, current: Path, mode: str) -> str:
    name = _safe_rel(path, current)
    if path.is_dir():
        return "📁 [DIR] " + name
    if mode == "carrier":
        return "🎬 [VID] " + name
    if mode == "vault":
        return "🎬 [VLT] " + name
    return "📄 [FILE] " + name


def _path_desc(path: Path, mode: str) -> str:
    if path.is_dir():
        try:
            count = sum(1 for x in path.iterdir())
            return f"Open folder • {count} item(s)"
        except Exception:
            return "Open folder • permission may be required"
    try:
        size = human_size(path.stat().st_size)
    except Exception:
        size = "unknown size"
    if mode == "carrier":
        return f"Carrier candidate • {size} • clean video only"
    if mode == "vault":
        return f"MP4Vault video detected • {size} • passphrase-only restore"
    return f"Payload candidate • {size} • {path.suffix or 'file'}"


def _default_browser_start(config: Config) -> Path:
    candidates: List[Path] = []
    if config.default_scan_dir:
        candidates.append(resolve_path_input(config.default_scan_dir))
    if is_termux():
        candidates.extend([
            Path("/sdcard"),
            Path.home() / "storage" / "shared",
            Path("/storage/emulated/0"),
        ])
    candidates.extend([Path.cwd(), Path.home()])
    for candidate in candidates:
        try:
            if candidate.exists() and candidate.is_dir():
                return candidate.resolve()
        except Exception:
            continue
    return Path.cwd().resolve()


def _browser_roots(config: Config) -> List[Path]:
    roots: List[Path] = []
    def add(path: Path) -> None:
        try:
            resolved = path.expanduser().resolve()
            if resolved.exists() and resolved.is_dir() and resolved not in roots:
                roots.append(resolved)
        except Exception:
            pass

    if config.default_scan_dir:
        add(resolve_path_input(config.default_scan_dir))
    if config.default_output_dir:
        add(resolve_path_input(config.default_output_dir))
    add(Path.cwd())
    add(Path.home())
    if is_termux():
        add(Path("/sdcard"))
        add(Path.home() / "storage" / "shared")
        add(Path("/storage/emulated/0"))
    else:
        if os.name != "nt":
            add(Path("/"))
        else:
            # Windows drive roots when running from desktop Python.
            for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
                add(Path(f"{letter}:/"))
    return roots


def _root_location_badge(path: Path) -> str:
    """Right-side badge for location picker. Only true/system roots get ROOT."""
    try:
        resolved = path.expanduser().resolve()
    except Exception:
        resolved = path
    text = str(resolved)
    if text == "/" or text.startswith("/data/data/") or text.startswith("/system") or text.startswith("/vendor"):
        return "ROOT"
    if text.startswith("/storage") or text.startswith("/sdcard"):
        return "STORAGE"
    if resolved == Path.home().resolve():
        return "HOME"
    return "FOLDER"


def choose_browser_root(tui: LumenTUI, config: Config, title: str) -> Optional[Path]:
    roots = _browser_roots(config)
    items = [MenuItem(str(path), str(path), "Jump to this location", _root_location_badge(path)) for path in roots]
    items.append(MenuItem("__back__", "Back", "Return to file explorer", "BACK"))
    key = tui.choose(title, "Choose a starting location", items)
    if key in {None, "__back__", "__quit__"}:
        return None
    return Path(key)


def _file_matches_mode(path: Path, mode: str) -> bool:
    if not path.is_file() or path.name.startswith("."):
        return False
    if mode == "carrier":
        # Fast listing only. Do not call is_vault_video() for every 10GB video
        # while browsing; selected carrier validation still rejects vault videos.
        return looks_like_video_path(path)
    if mode == "vault":
        # Restore mode genuinely needs to show vault videos only, so it checks the
        # tiny public footer, but only after a cheap video-extension/mimetype pass.
        return looks_like_video_path(path) and is_vault_video(path)
    if mode == "payload":
        # Preserve the original Bash behavior: payload list excludes videos.
        # Folders are handled separately through the "Use this folder as payload" action.
        return not looks_like_video_path(path)
    if mode == "any":
        return True
    return False



@dataclass
class ExplorerEntry:
    key: str
    title: str
    desc: str
    badge: str
    kind: str
    path: Optional[Path] = None


def _term_crop(text: str, width: int) -> str:
    """Cell-width-safe crop for explorer rows. ANSI sequences are avoided here."""
    return _cell_fit(text, width)


def _plain_entry_title(item: ExplorerEntry) -> str:
    """Return a clean user-facing title without icon/prefix noise."""
    text = item.title.strip()
    for prefix in (
        "📁 [DIR] ", "🎬 [VID] ", "🎬 [VLT] ", "📄 [FILE] ",
        "[OK] ", "[SELECT] ", "[ZIP] ", "[UP] ", "[ROOT] ", "[REF] ",
        "[DIR] ", "[VID] ", "[VLT] ", "[FILE] ", "[KEY] ", "[..] ",
    ):
        if text.startswith(prefix):
            return text[len(prefix):].strip()
    return text


def _compact_entry_name(item: ExplorerEntry) -> str:
    """Prefer useful names in explorer rows; actions keep their action labels."""
    if item.kind in {"dir", "file"} and item.path is not None:
        return item.path.name or str(item.path)
    return _plain_entry_title(item)


def _entry_icon(item: ExplorerEntry) -> str:
    """ASCII-first visual markers; clearer on Termux than wide emoji."""
    if item.kind == "section":
        return ""
    if item.kind == "nav":
        if item.key == "__parent__":
            return ".."
        if item.key == "__roots__":
            return "LOC"
        if item.key == "__refresh__":
            return "REF"
        if item.key == "__back__":
            return "BACK"
        return "NAV"
    if item.kind == "dir":
        return "DIR"
    if item.kind == "file":
        if item.badge == "CARRIER":
            return "VID"
        if item.badge == "VAULT":
            return "VLT"
        return "FILE"
    if item.key == "__select_current__":
        return "USE"
    if item.key == "__parent__":
        return "UP"
    if item.key == "__roots__":
        return "ROOT"
    if item.key == "__refresh__":
        return "REF"
    if item.key == "__back__":
        return "BACK"
    return "ACT"


def _entry_emoji(item: ExplorerEntry) -> str:
    """Compatibility wrapper used by selected-detail text."""
    return _entry_icon(item)


def _entry_group_label(item: ExplorerEntry) -> str:
    if item.kind == "section":
        return ""
    if item.kind == "nav":
        if item.key == "__parent__":
            return "FOLDER"
        return "CONTROL"
    if item.kind == "action":
        return "ACTION"
    if item.kind == "dir":
        return "FOLDER"
    if item.kind == "file":
        if item.badge == "CARRIER":
            return "VIDEO"
        if item.badge == "VAULT":
            return "VAULT"
        return "FILE"
    return item.badge or "ITEM"


def _entry_selectable(item: ExplorerEntry) -> bool:
    return item.kind != "section"


def _nearest_selectable_index(entries: Sequence[ExplorerEntry], index: int) -> int:
    if not entries:
        return 0
    index = max(0, min(index, len(entries) - 1))
    if _entry_selectable(entries[index]):
        return index
    for step in range(1, len(entries) + 1):
        down = index + step
        up = index - step
        if down < len(entries) and _entry_selectable(entries[down]):
            return down
        if up >= 0 and _entry_selectable(entries[up]):
            return up
    return 0


def _next_selectable_index(entries: Sequence[ExplorerEntry], index: int) -> int:
    if not entries:
        return 0
    for step in range(1, len(entries) + 1):
        nxt = (index + step) % len(entries)
        if _entry_selectable(entries[nxt]):
            return nxt
    return index


def _previous_selectable_index(entries: Sequence[ExplorerEntry], index: int) -> int:
    if not entries:
        return 0
    for step in range(1, len(entries) + 1):
        prv = (index - step) % len(entries)
        if _entry_selectable(entries[prv]):
            return prv
    return index


def _section_entry(title: str, desc: str = "") -> ExplorerEntry:
    return ExplorerEntry("section:" + title.lower().replace(" ", "_"), title.upper(), desc, "", "section")


def _file_section_title(mode: str) -> str:
    if mode == "carrier":
        return "Clean Carrier Videos"
    if mode == "vault":
        return "Vault Videos"
    if mode == "payload":
        return "Payload Files"
    if mode == "directory":
        return "Files"
    return "Files"


def _explorer_header_mode_label(mode: str) -> str:
    return {
        "carrier": "Choose a clean video to use as the carrier",
        "vault": "Choose an MP4Vault video to restore",
        "payload": "Choose a file, or use this folder as a ZIP payload",
        "directory": "Choose a folder",
    }.get(mode, "Browse files")


def _explorer_enter_screen() -> bool:
    """Enter an alternate-screen browser so Termux does not scroll/flicker."""
    if not sys.stdout.isatty():
        return False
    try:
        sys.stdout.write("\033[?1049h\033[?25l\033[H" + _begin_termux_touch_mode())
        sys.stdout.flush()
        return True
    except Exception:
        return False


def _explorer_leave_screen(active: bool) -> None:
    if not active or not sys.stdout.isatty():
        return
    try:
        sys.stdout.write(_end_termux_touch_mode() + "\033[?25h\033[?1049l")
        sys.stdout.flush()
    except Exception:
        pass


def _explorer_visible_height(tui: LumenTUI) -> int:
    """Calculate viewport height while every explorer section stays boxed.

    The 2.3.2 mobile panel cap was too small on Termux: payload files could sit
    just below the visible slice until the user scrolled. Keep desktop dense, but
    let Android/compact mode show enough rows for navigation, current-folder
    actions, and the first files in the same view.
    """
    _, rows = tui.term_size()
    if tui.compact() or is_termux():
        return max(8, min(18, rows - 18))
    return max(6, min(18, rows - 29))


def _explorer_visible_window(entries: Sequence[ExplorerEntry], top: int, view_h: int, compact: bool) -> Tuple[List[ExplorerEntry], int]:
    """Return the explorer rows to render without cutting after a section title.

    Mobile Panel UI uses multiple boxes, so a strict entry slice can end on a
    section header such as PAYLOAD FILES and hide the actual file rows below it.
    On compact/Termux screens, allow a few extra rows so the first items of the
    next panel are visible immediately.
    """
    if not entries:
        return [], 0
    top = max(0, min(top, len(entries) - 1))
    end = min(len(entries), top + max(1, view_h))
    if not compact:
        return list(entries[top:end]), end

    extra = 0
    while end < len(entries) and extra < 6:
        last = entries[end - 1] if end > top else None
        if last is not None and last.kind == "section":
            end += 1
            extra += 1
            continue
        if entries[end].kind == "section" and end + 1 < len(entries):
            end = min(len(entries), end + 2)
            extra += 2
            continue
        break
    return list(entries[top:end]), end


def _explorer_path_crumbs(path: Path, max_parts: int = 5) -> str:
    """Readable breadcrumb path for the explorer header."""
    try:
        parts = [p for p in path.resolve().parts if p not in {"/", ""}]
    except Exception:
        parts = [p for p in str(path).split(os.sep) if p]
    if not parts:
        return "/"
    if len(parts) > max_parts:
        parts = ["…"] + parts[-max_parts:]
    prefix = "/" if str(path).startswith("/") else ""
    return prefix + " › ".join(parts)


def _explorer_size_text(path: Optional[Path]) -> str:
    if path is None:
        return ""
    try:
        if path.is_dir():
            count = sum(1 for x in path.iterdir() if not x.name.startswith("."))
            return f"{count} item(s)"
        return human_size(path.stat().st_size)
    except Exception:
        return "unknown"


def _entry_left_symbol(item: ExplorerEntry) -> str:
    """Explorer rows: bracket text normally belongs on the right only."""
    if item.key in {"__parent__", "__back__"}:
        return "[..]"
    return "◆"


def _entry_visual_badge(item: ExplorerEntry) -> str:
    if item.key in {"__parent__", "__back__"}:
        return "[BACK]"
    if item.kind == "nav":
        if item.key == "__roots__":
            return "[LOC]"
        if item.key == "__refresh__":
            return "[REF]"
        return "[NAV]"
    if item.kind == "dir":
        return "[DIR]"
    if item.kind == "file":
        if item.badge == "CARRIER":
            return "[MP4]"
        if item.badge == "VAULT":
            return "[VLT]"
        return "[FILE]"
    if item.key == "__select_current__":
        return "[USE]" if item.badge == "SELECT" else "[ZIP]"
    return "[ACT]"


def _entry_action_hint(item: ExplorerEntry) -> str:
    if item.kind == "nav":
        if item.key == "__parent__":
            return "Enter goes back to the parent folder"
        if item.key == "__roots__":
            return "Enter opens storage locations"
        if item.key == "__refresh__":
            return "Enter refreshes this folder"
        if item.key == "__back__":
            return "Enter returns to the previous MP4Vault screen"
        return "Enter opens this navigation option"
    if item.kind == "dir":
        return "Enter opens this folder"
    if item.kind == "file":
        if item.badge == "CARRIER":
            return "Enter selects this clean carrier video"
        if item.badge == "VAULT":
            return "Enter selects this vault video for restore"
        return "Enter selects this payload file"
    if item.key == "__select_current__":
        return "Enter uses the current folder"
    return "Enter selects this item"


def _explorer_file_section_title(mode: str, files_count: int) -> str:
    base = _file_section_title(mode)
    if files_count == 0:
        return base
    return f"{base} ({files_count})"


def _build_explorer_entries(current: Path, mode: str, query: str = "") -> Tuple[List[ExplorerEntry], int, int]:
    """Build explorer entries with a restored navigation section.

    Navigation controls are grouped at the top again, so the explorer keeps the
    familiar MP4Vault/ZArchiver-style control block. The badge rules from the
    final polish stay intact: bracket badges are shown on the right only, except
    the `[..]` left marker for back/parent rows.
    """
    entries: List[ExplorerEntry] = []

    parent = current.parent
    entries.append(_section_entry("Back / Navigation", "Move around without mixing this with real files"))
    if parent != current:
        entries.append(ExplorerEntry("__parent__", "..", f"Go back to {parent}", "BACK", "nav", parent))
    entries.append(ExplorerEntry("__roots__", "Storage locations", "Jump to storage, home, current folder, or system roots", "LOC", "nav"))
    entries.append(ExplorerEntry("__refresh__", "Refresh folder", "Reload this location", "REFRESH", "nav", current))
    entries.append(ExplorerEntry("__back__", "Back to MP4Vault", "Return to the previous MP4Vault screen", "BACK", "nav"))

    try:
        children = [x for x in current.iterdir() if not x.name.startswith(".")]
    except Exception:
        children = []

    q = query.strip().lower()
    dirs = sorted([x for x in children if x.is_dir()], key=lambda x: x.name.lower())
    files = sorted([x for x in children if _file_matches_mode(x, mode)], key=lambda x: x.name.lower())
    total_children = len(dirs) + len(files)
    if q:
        dirs = [x for x in dirs if q in x.name.lower()]
        files = [x for x in files if q in x.name.lower()]
    matched_children = len(dirs) + len(files)

    if mode == "directory":
        entries.append(_section_entry("Current Folder", "Use this exact folder"))
        entries.append(ExplorerEntry("__select_current__", "Use this folder", str(current), "SELECT", "action", current))
    elif mode == "payload":
        entries.append(_section_entry("Current Folder", "Package this folder as one ZIP payload"))
        entries.append(ExplorerEntry("__select_current__", "Use this folder as ZIP payload", "Package the whole folder into one ZIP capsule", "ZIP", "action", current))

    if dirs:
        entries.append(_section_entry(f"Folders ({len(dirs)})", "Open a folder to browse inside it"))
        for d in dirs:
            entries.append(ExplorerEntry("dir:" + str(d), d.name, _path_desc(d, mode), "OPEN", "dir", d))

    if files:
        entries.append(_section_entry(_explorer_file_section_title(mode, len(files)), "Selectable content for this workflow"))
        for f in files:
            entries.append(ExplorerEntry("file:" + str(f), f.name, _path_desc(f, mode), _path_badge(f, mode), "file", f))

    if not dirs and not files:
        msg = "No matching files or folders for this workflow."
        if q:
            msg = f"No result for filter: {query}"
        entries.append(_section_entry("Empty Content", msg))

    return entries, matched_children, total_children


def _render_preview_panel(tui: LumenTUI, item: Optional[ExplorerEntry], width: int) -> List[str]:
    inner = max(0, width - 2)
    lines: List[str] = []
    lines.append(tui.st("border", "╭" + "─" * inner + "╮"))
    lines.append(tui.st("border", "│") + tui.st("primary", _term_crop(" SELECTED ITEM", inner)) + tui.st("border", "│"))
    lines.append(tui.st("border", "├" + "─" * inner + "┤"))
    if item is None or item.kind == "section":
        body = ["No selectable item in this folder.", "Use U for parent, G for roots, / for search."]
    else:
        name = _compact_entry_name(item)
        kind = _entry_group_label(item)
        size = _explorer_size_text(item.path)
        action = _entry_action_hint(item)
        path_text = str(item.path) if item.path is not None else item.desc
        body = [
            f"Name   : {name}",
            f"Type   : {kind}    Size : {size}",
            f"Action : {action}",
            f"Path   : {path_text}",
        ]
    for raw in body[:4]:
        lines.append(tui.st("border", "│") + tui.st("fg", _term_crop(" " + raw, inner)) + tui.st("border", "│"))
    while len(lines) < 7:
        lines.append(tui.st("border", "│") + " " * inner + tui.st("border", "│"))
    lines.append(tui.st("border", "╰" + "─" * inner + "╯"))
    return lines


def _render_boxed_lines(
    tui: LumenTUI,
    title: str,
    rows: Sequence[Tuple[str, str]],
    width: int,
    *,
    title_color: str = "primary",
) -> List[str]:
    """Build a boxed one-column table for explorer/header helper text."""
    inner = max(0, width - 2)
    out = [tui.st("border", "╭" + "─" * inner + "╮")]
    if title:
        out.append(tui.st("border", "│") + tui.st(title_color, _term_crop(" " + title, inner)) + tui.st("border", "│"))
        out.append(tui.st("border", "├" + "─" * inner + "┤"))
    for text, color in rows:
        out.append(tui.st("border", "│") + tui.st(color, _term_crop(" " + text, inner)) + tui.st("border", "│"))
    out.append(tui.st("border", "╰" + "─" * inner + "╯"))
    return out


def _boxed_row(tui: LumenTUI, text: str, width: int, color: str = "fg") -> str:
    """Render one cropped row inside a table/list border."""
    inner = max(0, width - 2)
    return tui.st("border", "│") + tui.st(color, _term_crop(text, inner)) + tui.st("border", "│")


def _render_smooth_explorer(
    tui: LumenTUI,
    title: str,
    current: Path,
    mode: str,
    entries: Sequence[ExplorerEntry],
    selected: int,
    top: int,
    query: str,
    matched: int,
    total_children: int,
) -> None:
    cols, rows = tui.term_size()
    compact = tui.compact() or is_termux()

    # Termux/mobile can hide or wrap the final terminal column, especially when
    # the extra-key row or soft keyboard is visible. Reserve one column so the
    # right border/corner of the last panel never gets clipped.
    usable_cols = max(38, cols - 1) if compact else cols
    w = max(38, min(usable_cols, 112))
    view_h = _explorer_visible_height(tui)
    visible, end = _explorer_visible_window(entries, top, view_h, compact)

    # Paint in-place inside alternate buffer. Synchronized update is ignored by
    # terminals that do not support it, but on supported terminals it prevents
    # visible partial frames during heavy explorer redraws.
    sync = "\033[?2026h" if sys.stdout.isatty() else ""
    unsync = "\033[?2026l" if sys.stdout.isatty() else ""
    lines: List[str] = []
    touch_map: List[Tuple[int, int]] = []

    mode_label = _explorer_header_mode_label(mode)
    filter_text = query if query else "none"
    folder_count = sum(1 for item in entries if item.kind == "dir")
    file_count = sum(1 for item in entries if item.kind == "file")
    nav_count = sum(1 for item in entries if item.kind == "nav")
    clock = ui_clock(tui.config)
    crumbs = _explorer_path_crumbs(current, max_parts=4 if compact else 6)
    selected_item = entries[selected] if entries and 0 <= selected < len(entries) else None

    # Mobile Panel UI: identity, location, and counters stay in a compact top panel.
    counters = f"Showing : {top + 1 if entries else 0}-{end}/{len(entries)}   Folders : {folder_count}   Files : {file_count}   Nav : {nav_count}   Filter : {filter_text}"
    if compact:
        header_rows = [
            (f"Version : {APP_VERSION}", "brand"),
            (f"Time    : {clock}", "primary"),
            (f"Action  : {title}", "primary"),
            (f"Path    : {crumbs}", "accent"),
            (counters, "muted"),
        ]
        header_title = "MP4Vault Explorer"
    else:
        header_rows = [
            (f"Time    : {clock}", "primary"),
            (f"Action  : {title}", "primary"),
            (f"Task    : {mode_label}", "muted"),
            (f"Path    : {crumbs}", "accent"),
            (counters, "muted"),
            ("Shortcuts: Tap Row • U Parent • G Storage • R Refresh • / Search • B Back", "selected"),
        ]
        header_title = f"MP4Vault Explorer  •  Version : {APP_VERSION}"
    lines.extend(_render_boxed_lines(tui, header_title, header_rows, w, title_color="brand"))

    inner = max(0, w - 2)
    if compact:
        # Mobile Panel UI file explorer: section entries become separate panels,
        # matching how Android file managers visually separate navigation, folders, and files.
        current_title = "Items"
        panel_open = False
        rendered_rows = 0

        def open_panel(panel_title: str) -> None:
            nonlocal panel_open
            if panel_open:
                lines.append(tui.st("border", "╰" + "─" * inner + "╯"))
            lines.append(tui.st("border", "╭" + "─" * inner + "╮"))
            lines.append(tui.st("border", "│") + tui.st("primary", _term_crop(" " + panel_title.upper(), inner)) + tui.st("border", "│"))
            lines.append(tui.st("border", "├" + "─" * inner + "┤"))
            panel_open = True

        for local_pos, (idx, item) in enumerate(zip(range(top, top + len(visible)), visible)):
            if item.kind == "section":
                has_visible_item = False
                for later in visible[local_pos + 1:]:
                    if later.kind == "section":
                        break
                    has_visible_item = True
                    break
                if not has_visible_item:
                    continue
                current_title = item.title.title()
                open_panel(current_title)
                continue
            if not panel_open:
                open_panel(current_title)
            rendered_rows += 1
            active = idx == selected
            pointer = "▶" if active else " "
            if item.kind == "nav":
                left_symbol = _entry_visual_badge(item)
                suffix = ""
            else:
                left_symbol = _entry_left_symbol(item)
                suffix = f" {_entry_visual_badge(item)}"
            name = _compact_entry_name(item)
            marker_color = "selected" if active else ("warn" if item.kind in {"action", "nav"} else "fg")
            prefix = f"{pointer} {left_symbol:<7} " if item.kind == "nav" else f"{pointer} {left_symbol:<4} "
            name_width = max(0, inner - _cell_len(prefix) - _cell_len(suffix))
            row = prefix + _term_crop(name, name_width) + suffix
            row_no = len(lines) + 1
            lines.append(_boxed_row(tui, row, w, marker_color))
            touch_map.append((row_no, idx))

        if panel_open:
            lines.append(tui.st("border", "╰" + "─" * inner + "╯"))
        if rendered_rows == 0:
            lines.extend(_render_boxed_lines(tui, "Empty", [("No selectable item in this folder.", "warn")], w, title_color="warn"))

        if selected_item is not None and selected_item.kind != "section":
            selected_rows = [
                (f"Name   : {_compact_entry_name(selected_item)}", "primary"),
                (f"Type   : {_entry_group_label(selected_item)}  Size : {_explorer_size_text(selected_item.path)}", "muted"),
                (f"Action : {_entry_action_hint(selected_item)}", "accent"),
            ]
        else:
            selected_rows = [("No selectable item in this folder.", "warn")]
        lines.extend(_render_boxed_lines(tui, "Selected", selected_rows, w, title_color="accent"))
        hints = "Tap row • Enter open/select • U parent • G storage • / search • B back"
        lines.extend(_render_boxed_lines(tui, "Controls", [(hints, "muted")], w, title_color="primary"))
    else:
        # Desktop/wide layout keeps the denser boxed table.
        lines.append(tui.st("border", "╭" + "─" * inner + "╮"))
        lines.append(tui.st("border", "│") + tui.st("primary", _term_crop(" FILE BROWSER", inner)) + tui.st("border", "│"))
        lines.append(tui.st("border", "├" + "─" * inner + "┤"))
        name_w = max(34, int(w * 0.52))
        detail_w = max(18, w - name_w - 25)
        lines.append(_boxed_row(tui, "     TYPE      NAME" + (" " * max(1, name_w - 4)) + "DETAILS", w, "muted"))

        rendered_rows = 0
        for idx, item in enumerate(visible, start=top):
            rendered_rows += 1
            if item.kind == "section":
                label = f" ╭─ {item.title} "
                line = label + "─" * max(0, inner - _cell_len(label) - 1) + "╮"
                lines.append(_boxed_row(tui, line, w, "border"))
                continue

            active = idx == selected
            pointer = "▶" if active else " "
            if item.kind == "nav":
                left_symbol = _entry_visual_badge(item)
                suffix = ""
            else:
                left_symbol = _entry_left_symbol(item)
                suffix = f" {_entry_visual_badge(item)}"
            name = _compact_entry_name(item)
            marker_color = "selected" if active else ("warn" if item.kind in {"action", "nav"} else "fg")
            row_no = len(lines) + 1
            prefix = f" {pointer} {left_symbol:<8} " if item.kind == "nav" else f" {pointer} {left_symbol:<4} "
            detail = _explorer_size_text(item.path)
            if item.kind in {"action", "nav"}:
                detail = item.desc
            detail_width = max(0, detail_w - _cell_len(suffix))
            row = prefix + _term_crop(name, name_w) + " " + _term_crop(detail, detail_width) + suffix
            lines.append(_boxed_row(tui, row, w, marker_color))
            touch_map.append((row_no, idx))

        while rendered_rows < view_h:
            lines.append(_boxed_row(tui, "", w, "fg"))
            rendered_rows += 1
        lines.append(tui.st("border", "╰" + "─" * inner + "╯"))
        lines.extend(_render_preview_panel(tui, selected_item, w))
        hints = "Tap Row • ↑↓ Move • Enter/→ Open/Select • U Parent • G Storage • / Search • B/← Back"
        lines.extend(_render_boxed_lines(tui, "Controls", [(hints, "muted")], w, title_color="primary"))

    tui._explorer_touch_map = list(touch_map)
    output = "\n".join(lines[: max(1, rows - 1)])
    sys.stdout.write(sync + "\033[H" + output + "\033[J" + unsync)
    sys.stdout.flush()

def _smooth_explorer_prompt(tui: LumenTUI, active_alt: bool, title: str, prompt: str, default: str = "") -> str:
    _explorer_leave_screen(active_alt)
    try:
        return tui.input_line(title, prompt, default=default, allow_blank=True)
    finally:
        if active_alt:
            _explorer_enter_screen()


def file_explorer(
    tui: LumenTUI,
    config: Config,
    title: str,
    *,
    mode: str,
    start: Optional[Path] = None,
) -> Optional[Path]:
    """Smooth arrow-key file explorer with fixed viewport and Termux-friendly rendering.

    This replaces the older card-list browser. It does not render hundreds of files at once;
    it uses a scrollable viewport and alternate-screen rendering to avoid scroll/flicker.
    """
    current = (start or _default_browser_start(config)).expanduser()
    try:
        current = current.resolve()
    except Exception:
        current = Path.cwd().resolve()

    selected = 0
    top = 0
    query = ""
    refresh_token = 0
    cached_key: Optional[Tuple[str, str, str, int]] = None
    cached_entries: List[ExplorerEntry] = []
    cached_matched = 0
    cached_total_children = 0
    alt = _explorer_enter_screen()
    try:
        while True:
            if not current.exists() or not current.is_dir():
                _explorer_leave_screen(alt)
                tui.message_screen(title, f"Folder is not accessible:\n{current}", "err")
                alt = _explorer_enter_screen()
                current = _default_browser_start(config)
                selected = top = 0
                cached_key = None
                continue

            cache_key = (str(current), mode, query, refresh_token)
            try:
                if cached_key != cache_key:
                    cached_entries, cached_matched, cached_total_children = _build_explorer_entries(current, mode, query)
                    cached_key = cache_key
                entries = list(cached_entries)
                matched = cached_matched
                total_children = cached_total_children
            except PermissionError:
                parent = current.parent
                _explorer_leave_screen(alt)
                tui.message_screen(title, f"Permission denied:\n{current}", "err")
                alt = _explorer_enter_screen()
                current = parent if parent != current else _default_browser_start(config)
                selected = top = 0
                cached_key = None
                continue

            if not entries:
                entries = [ExplorerEntry("__back__", "Back", "Return to previous screen", "BACK", "action")]

            selected = _nearest_selectable_index(entries, selected)
            view_h = _explorer_visible_height(tui)
            if selected < top:
                top = selected
            elif selected >= top + view_h:
                top = selected - view_h + 1
            top = max(0, min(top, max(0, len(entries) - view_h)))

            _render_smooth_explorer(tui, title, current, mode, entries, selected, top, query, matched, total_children)
            key = read_action_key(timeout=LIVE_CLOCK_REFRESH_SECONDS, touch_profile="explorer")

            if key == TIMEOUT_INPUT:
                continue
            if key.startswith(TOUCH_INPUT_PREFIX):
                point = _parse_touch_key(key)
                touched_index = None
                if point is not None:
                    _x, y = point
                    for row_no, entry_index in getattr(tui, "_explorer_touch_map", []):
                        if row_no == y:
                            touched_index = entry_index
                            break
                if touched_index is None or not (0 <= touched_index < len(entries)):
                    continue
                touched_index = _nearest_selectable_index(entries, touched_index)
                if touched_index == selected:
                    key = "enter"
                else:
                    selected = touched_index
                    continue
            if key in {"up", "k", "w"}:
                selected = _previous_selectable_index(entries, selected)
            elif key in {"down", "j", "s"}:
                selected = _next_selectable_index(entries, selected)
            elif key in {"n", "pagedown"}:
                selected = _nearest_selectable_index(entries, min(len(entries) - 1, selected + view_h))
            elif key in {"p", "pageup"}:
                selected = _nearest_selectable_index(entries, max(0, selected - view_h))
            elif key == "u":
                if current.parent != current:
                    current = current.parent.resolve()
                    selected = top = 0
                    query = ""
                    cached_key = None
                continue
            elif key == "g":
                _explorer_leave_screen(alt)
                root = choose_browser_root(tui, config, title + " / Locations")
                alt = _explorer_enter_screen()
                if root:
                    current = root
                    selected = top = 0
                    query = ""
                    cached_key = None
            elif key == "/":
                query = _smooth_explorer_prompt(tui, alt, title + " / Search", "Filter by name", default=query).strip()
                selected = top = 0
                cached_key = None
            elif key == "c":
                query = ""
                selected = top = 0
                cached_key = None
            elif key in {"r"}:
                refresh_token += 1
                cached_key = None
                continue
            elif key in {"b", "backspace", "left", "esc", "q"}:
                return None
            elif key.isdigit():
                n = int(key)
                target = top + n - 1
                if 0 <= target < len(entries):
                    selected = _nearest_selectable_index(entries, target)
                    # Digit selects the visible row immediately on small terminals.
                    item = entries[selected]
                    key = "enter"
                else:
                    continue
            if key in {"enter", "right", " ", "select"}:
                selected = _nearest_selectable_index(entries, selected)
                item = entries[selected]
                if not _entry_selectable(item):
                    continue
                item_key = item.key
                if item_key == "__back__":
                    return None
                if item_key == "__select_current__":
                    return current.resolve()
                if item_key == "__parent__":
                    current = current.parent.resolve()
                    selected = top = 0
                    query = ""
                    cached_key = None
                    continue
                if item_key == "__roots__":
                    _explorer_leave_screen(alt)
                    root = choose_browser_root(tui, config, title + " / Locations")
                    alt = _explorer_enter_screen()
                    if root:
                        current = root
                        selected = top = 0
                        query = ""
                        cached_key = None
                    continue
                if item_key == "__refresh__":
                    refresh_token += 1
                    cached_key = None
                    continue
                if item_key.startswith("dir:"):
                    current = Path(item_key[4:]).resolve()
                    selected = top = 0
                    query = ""
                    cached_key = None
                    continue
                if item_key.startswith("file:"):
                    return Path(item_key[5:]).resolve()
    finally:
        _explorer_leave_screen(alt)

def choose_directory(tui: LumenTUI, config: Config, title: str) -> Optional[Path]:
    return file_explorer(tui, config, title, mode="directory")


def list_video_files(directory: Path, recursive: bool, *, include_vault: bool = False) -> List[Path]:
    pattern = "**/*" if recursive else "*"
    files = []
    for p in sorted(directory.glob(pattern)):
        if p.is_file() and detect_video(p):
            if include_vault or not is_vault_video(p):
                files.append(p)
    return files


def list_payload_candidates(directory: Path, recursive: bool) -> List[Path]:
    pattern = "**/*" if recursive else "*"
    items: List[Path] = []
    for p in sorted(directory.glob(pattern)):
        if p.name.startswith("."):
            continue
        if p.is_file() and not detect_video(p):
            items.append(p)
        elif not recursive and p.is_dir():
            items.append(p)
    return items


def file_item(path: Path, base: Optional[Path] = None) -> MenuItem:
    rel = _safe_rel(path, base) if base else path.name
    if path.is_dir():
        try:
            count = sum(1 for x in path.rglob("*") if x.is_file())
        except Exception:
            count = 0
        return MenuItem(str(path), "[DIR] " + rel, f"Folder payload • {count} file(s) • auto-packaged as ZIP", "FOLDER")
    size = human_size(path.stat().st_size)
    if detect_video(path) and is_vault_video(path):
        return MenuItem(str(path), "[KEY] " + rel, f"MP4Vault video • {size}", "VAULT")
    return MenuItem(str(path), "[FILE] " + rel, f"{size} • {path.suffix or 'file'}", "FILE")


def select_carrier_video(tui: LumenTUI, config: Config) -> Optional[Path]:
    path = file_explorer(tui, config, "New Vault / Carrier Video", mode="carrier")
    if path and path.is_file() and detect_video(path) and not is_vault_video(path):
        return path.resolve()
    if path:
        tui.message_screen("Carrier Video", "This video is not a valid clean carrier. MP4Vault-injected videos cannot be used as carriers.", "err")
    return None


def select_payload(tui: LumenTUI, config: Config) -> Optional[Path]:
    path = file_explorer(tui, config, "New Vault / Payload", mode="payload")
    if path and path.exists() and (path.is_file() or path.is_dir()):
        return path.resolve()
    if path:
        tui.message_screen("Payload", "Selected payload path does not exist.", "err")
    return None


def choose_output_path(tui: LumenTUI, config: Config, carrier: Path, payload: Path) -> Optional[Path]:
    out_dir = resolve_path_input(config.default_output_dir) if config.default_output_dir else carrier.parent
    if not out_dir.exists():
        create = tui.confirm("Output Folder", f"Output folder does not exist:\n{out_dir}\nCreate it now?", True)
        if create:
            out_dir.mkdir(parents=True, exist_ok=True)
        else:
            return None
    stem = payload.name if payload.is_file() else payload.name + "_folder"
    safe_stem = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in Path(stem).stem)[:36] or "payload"
    name = f"vault_{safe_stem}_{local_stamp(config)}{carrier.suffix or '.mp4'}"
    default = str(out_dir / name)
    raw = tui.input_line("New Vault / Output", "Output vault video path", default=default, allow_blank=False)
    return resolve_path_input(raw)


def package_payload_if_needed(payload: Path, output_parent: Path, tui: LumenTUI) -> Tuple[Path, Optional[Path]]:
    if payload.is_file():
        return payload, None
    zip_path = output_parent / f".mp4vault_payload_{payload.name}_{int(time.time())}.zip"
    tui.header("Packaging Folder", "Folder payloads are converted into a temporary ZIP capsule")
    packaged = zip_directory(payload, zip_path, ui=tui)
    return packaged, zip_path


def new_vault_wizard(config: Config, tui: LumenTUI, db: IndexDB) -> None:
    carrier = select_carrier_video(tui, config)
    if not carrier:
        return
    payload = select_payload(tui, config)
    if not payload:
        return
    passphrase = tui.password_pair("New Vault / Encryption")
    note = tui.input_line("New Vault / Note", "Optional private note", default="", allow_blank=True)
    output = choose_output_path(tui, config, carrier, payload)
    if not output:
        return
    rows = [
        ("Carrier", f"{carrier.name} • {human_size(carrier.stat().st_size)}"),
        ("Payload", f"{payload.name} • {'folder' if payload.is_dir() else human_size(payload.stat().st_size)}"),
        ("Output", str(output)),
        ("Restore", "Passphrase only • no offset key"),
    ]
    tui.header("New Vault / Review", "Confirm before MP4Vault writes anything")
    tui.status_grid([("🎬", "Carrier", rows[0][1]), ("[PKG]", "Payload", rows[1][1]), ("[SAVE]", "Output", str(output)), ("[KEY]", "Security", "AES-256-CTR + HMAC-SHA256")])
    tui.footer("Enter/→ = continue to confirm")
    wait_continue(("enter", " "))
    if not tui.confirm("Build Vault", "Create encrypted vault video now?", True):
        return
    temp_zip: Optional[Path] = None
    try:
        actual_payload, temp_zip = package_payload_if_needed(payload, output.parent, tui)
        result = hide_file(carrier, actual_payload, output, passphrase, note=note, overwrite=config.confirm_overwrite is False, ui=tui)
        if config.remember_public_history:
            db.upsert_public(result)
        set_last_operation(config, "New Vault", tui)
        tui.header("Vault Created", "Operation completed successfully")
        tui.status_grid([
            ("[ID]", "Backup ID", str(result.get("backup_id"))),
            ("🎬", "Vault video", str(output)),
            ("[PKG]", "Payload size", human_size(int(result.get("payload_size", 0)))),
            ("[SAVE]", "Output size", human_size(int(result.get("output_size", 0)))),
            ("[KEY]", "Crypto", str(result.get("crypto_backend"))),
            ("[CLOUD]", "Next step", "Upload this video with official Photos app"),
        ])
        tui.footer("Enter/→ = continue")
        wait_continue()
    except Exception as exc:
        tui.message_screen("New Vault Failed", str(exc), "err")
    finally:
        if temp_zip:
            temp_zip.unlink(missing_ok=True)
            unregister_temp_path(temp_zip)


def choose_vault_video(tui: LumenTUI, config: Config, db: IndexDB) -> Optional[Path]:
    entries = db.list_entries()
    items: List[MenuItem] = []
    for row in entries[:20]:
        path = Path(str(row["vault_path"]))
        badge = "OK" if path.exists() else "MISSING"
        items.append(MenuItem("hist:" + str(path), "[HIS] " + path.name, f"History • {display_time(row['created_utc'], config)} • {path}", badge))
    items.extend([
        MenuItem("browse", "Browse with file explorer", "Arrow-key explorer showing MP4Vault videos only", "EXPLORE"),
        MenuItem("back", "Back", "Return to previous menu", "BACK"),
    ])
    key = tui.choose("Restore Vault / Source", "Choose the vault video to restore", items)
    if key in {None, "back", "__quit__"}:
        return None
    if key.startswith("hist:"):
        path = Path(key[5:])
        if path.exists():
            return path
        tui.message_screen("Restore Vault", f"History file is missing:\n{path}", "err")
        return None
    path = file_explorer(tui, config, "Restore Vault / Explorer", mode="vault")
    if path and path.is_file() and is_vault_video(path):
        return path.resolve()
    if path:
        tui.message_screen("Restore Vault", "Selected video does not contain a valid MP4Vault payload.", "err")
    return None


def restore_wizard(config: Config, tui: LumenTUI, db: IndexDB) -> None:
    video = choose_vault_video(tui, config, db)
    if not video:
        return
    try:
        public = info_file(video)
    except VaultError as exc:
        tui.message_screen("Restore Vault", f"This video does not contain a valid MP4Vault payload.\n\n{exc}", "err")
        return
    tui.header("Restore Vault / Public Check", "Vault payload detected")
    tui.status_grid([
        ("[ID]", "Backup ID", str(public.get("backup_id"))),
        ("🎬", "Video", video.name),
        ("[KEY]", "Cipher", str(public.get("cipher"))),
        ("[PKG]", "Encrypted size", human_size(int(public.get("ciphertext_len", 0)))),
    ])
    tui.footer("Enter/→ = continue")
    wait_continue(("enter", " "))

    passphrase = tui.password_once("Restore Vault / Unlock")
    if not passphrase:
        tui.message_screen("Restore Vault", "Passphrase cannot be empty.", "err")
        return

    default_out = config.default_output_dir or str(Path.cwd())
    out_raw = tui.input_line("Restore Vault / Output", "Output folder", default=default_out, allow_blank=False)
    out_dir = resolve_path_input(out_raw)
    if not tui.confirm("Extract Payload", f"Extract to:\n{out_dir}", True):
        return

    try:
        result = extract_file(video, out_dir, passphrase, ui=tui, overwrite=not config.confirm_overwrite)
        set_last_operation(config, "Restore Vault", tui)
        tui.header("Restore Complete", "File recovered successfully")
        tui.status_grid([
            ("📄", "Output", str(result.get("output"))),
            ("[NAME]", "Original name", str(result.get("original_name"))),
            ("[PKG]", "Size", human_size(int(result.get("original_size", 0)))),
            ("[TIME]", "Created", display_time(result.get("created_utc"), config)),
            ("[HASH]", "SHA-256", str(result.get("original_sha256", ""))[:24] + "…"),
            ("[NOTE]", "Note", str(result.get("note") or "none")),
        ])
        tui.footer("Enter/→ = continue")
        wait_continue()
    except Exception as exc:
        tui.message_screen("Restore Failed", str(exc), "err")

def scanner_screen(config: Config, tui: LumenTUI, db: IndexDB) -> None:
    directory = choose_directory(tui, config, "Vault Scanner")
    if not directory:
        return
    tui.header("Vault Scanner", "Scanning for MP4Vault public footers")
    print(tui._pad_row(f" Folder: {directory}", tui.width(), "fg"))
    print(tui._pad_row(f" Recursive: {'yes' if config.recursive_scan else 'no'}", tui.width(), "muted"))
    print(tui.line("╰", "─", "╯", tui.width(), "border"))
    vaults = list(scan_directory(directory, config.recursive_scan))
    if not vaults:
        tui.message_screen("Vault Scanner", "No MP4Vault videos were detected.", "warn")
        return
    while True:
        items = [MenuItem(str(i), "[VLT] " + Path(str(v["vault_path"])).name, f"{human_size(int(v.get('output_size', 0)))} • ID {v.get('backup_id')}", "VAULT") for i, v in enumerate(vaults)]
        items.append(MenuItem("back", "Back", "Return to main menu", "BACK"))
        key = tui.choose("Vault Scanner", f"Detected {len(vaults)} vault video(s)", items)
        if key in {None, "back", "__quit__"}:
            return
        v = vaults[int(key)]
        path = Path(str(v["vault_path"]))
        action = tui.choose("Vault Scanner / Selected", path.name, [
            MenuItem("add", "Add to local history", "Stores public vault record only", "INDEX"),
            MenuItem("restore", "Restore this vault", "Unlock and extract payload", "OPEN"),
            MenuItem("info", "Show public info", "Display footer-level metadata", "INFO"),
            MenuItem("back", "Back", "Return to scan result list", "BACK"),
        ])
        if action == "add":
            db.upsert_public(v)
            set_last_operation(config, "Vault Scanner", tui)
            tui.message_screen("Vault Scanner", "Added to local history.", "ok")
        elif action == "restore":
            # put it in history to make restore screen show it too
            db.upsert_public(v)
            # direct restore with selected video; decrypt only once during extract_file()
            try:
                passphrase = tui.password_once("Restore Selected Vault")
                if not passphrase:
                    tui.message_screen("Restore Selected Vault", "Passphrase cannot be empty.", "err")
                    continue
                out_raw = tui.input_line("Restore Selected Vault", "Output folder", default=config.default_output_dir or str(Path.cwd()), allow_blank=False)
                result = extract_file(path, resolve_path_input(out_raw), passphrase, ui=tui, overwrite=not config.confirm_overwrite)
                set_last_operation(config, "Restore Vault", tui)
                tui.message_screen("Restore Complete", f"Recovered:\n{result.get('output')}", "ok")
            except Exception as exc:
                tui.message_screen("Restore Failed", str(exc), "err")
        elif action == "info":
            tui.header("Vault Public Info", path.name)
            tui.status_grid([("•", k, display_record_value(k, val, config)) for k, val in v.items()])
            tui.footer("Enter/→ = continue")
            wait_continue()


def history_screen(config: Config, tui: LumenTUI, db: IndexDB) -> None:
    while True:
        entries = db.list_entries()
        if not entries:
            tui.message_screen("History", "No local vault records yet. Create or scan vault videos first.", "warn")
            return
        items = []
        for row in entries:
            path = Path(str(row["vault_path"]))
            badge = "OK" if path.exists() else "MISSING"
            items.append(MenuItem(str(row["backup_id"]), "[HIS] " + path.name, f"{display_time(row['created_utc'], config)} • {path}", badge))
        items.append(MenuItem("back", "Back", "Return to main menu", "BACK"))
        key = tui.choose("History / Records", f"{len(entries)} public record(s) • no passphrases stored", items)
        if key in {None, "back", "__quit__"}:
            return
        row = next((r for r in entries if str(r["backup_id"]) == key), None)
        if row is None:
            continue
        path = Path(str(row["vault_path"]))
        action = tui.choose("History / Selected", path.name, [
            MenuItem("restore", "Restore", "Unlock and extract this vault", "OPEN"),
            MenuItem("info", "Show public record", "View stored non-sensitive info", "INFO"),
            MenuItem("delete", "Remove from history", "Does not delete the video file", "DEL"),
            MenuItem("back", "Back", "Return to history", "BACK"),
        ])
        if action == "restore":
            if not path.exists():
                tui.message_screen("History", "Vault video file is missing from this path.", "err")
                continue
            try:
                passphrase = tui.password_once("History Restore")
                if not passphrase:
                    tui.message_screen("History Restore", "Passphrase cannot be empty.", "err")
                    continue
                out_raw = tui.input_line("History Restore", "Output folder", default=config.default_output_dir or str(Path.cwd()), allow_blank=False)
                result = extract_file(path, resolve_path_input(out_raw), passphrase, ui=tui, overwrite=not config.confirm_overwrite)
                set_last_operation(config, "Restore Vault", tui)
                tui.message_screen("Restore Complete", f"Recovered:\n{result.get('output')}", "ok")
            except Exception as exc:
                tui.message_screen("Restore Failed", str(exc), "err")
        elif action == "info":
            tui.header("History / Public Record", "Local index data")
            tui.status_grid([("•", k, display_record_value(k, row[k], config)) for k in row.keys()])
            tui.footer("Enter/→ = continue")
            wait_continue()
        elif action == "delete":
            if tui.confirm("Remove History Record", "Remove this public record? Video file stays untouched.", False):
                db.delete_entry(key)
                set_last_operation(config, "History Cleanup", tui)



def ui_settings_screen(config: Config, tui: LumenTUI) -> None:
    """Startup-level visual settings. Changes are saved immediately."""
    while True:
        key = tui.choose("UI Settings", "Visual and navigation preferences • changes save automatically", [
            MenuItem("theme", "Theme", config.theme if config.color else "no color", "THEME"),
            MenuItem("timezone", "Timezone", str(getattr(config, "timezone_label", "UTC+06:00")), "CLOCK"),
            MenuItem("back", "Back", "Return to Startup Menu", "BACK"),
        ])
        if key in {None, "back", "__quit__"}:
            save_config(config)
            apply_runtime_preferences(config)
            return
        if key == "theme":
            choose_theme(config, tui)
            tui = AuraTUI(config)
        elif key == "timezone":
            choose_timezone(config, tui)
            tui = AuraTUI(config)

def swipe_sensitivity_screen(config: Config, tui: LumenTUI) -> None:
    """Interactive Android swipe sensitivity slider."""
    config.swipe_sensitivity = _clamp_swipe_sensitivity(getattr(config, "swipe_sensitivity", SWIPE_SENSITIVITY_DEFAULT))
    while True:
        apply_runtime_preferences(config)
        level = _clamp_swipe_sensitivity(config.swipe_sensitivity)
        v_cells, h_cells, dom_num, dom_den = _swipe_thresholds()
        tui.header("Swipe Sensitivity", "Android/Termux touch tuning • saved automatically")
        tui.status_grid([
            ("[TOUCH]", "Sensitivity", _swipe_sensitivity_desc(level)),
            ("[VERT]", "Vertical trigger", f"{v_cells} terminal cell(s)"),
            ("[HORZ]", "Horizontal trigger", f"{h_cells} terminal cell(s)"),
            ("[LOCK]", "Noise filter", f"dominance {dom_num}:{dom_den}"),
            ("[RATE]", "Swipe delay", f"{_swipe_cooldown_seconds():.3f}s"),
        ])
        tui.footer("← slower   → faster   Enter/B/Esc Back")
        if sys.stdout.isatty():
            sys.stdout.write("[J")
            sys.stdout.flush()
        key = read_action_key(timeout=LIVE_CLOCK_REFRESH_SECONDS)
        if key == TIMEOUT_INPUT:
            continue
        if key in {"right", "l", "+", "="}:
            config.swipe_sensitivity = _clamp_swipe_sensitivity(level + 1)
            save_config(config)
        elif key in {"left", "h", "-", "_"}:
            config.swipe_sensitivity = _clamp_swipe_sensitivity(level - 1)
            save_config(config)
        elif key in {"enter", "b", "backspace", "esc", "q"}:
            save_config(config)
            apply_runtime_preferences(config)
            return


def settings_screen(config: Config, tui: LumenTUI) -> None:
    """Main-interface technical settings. Changes are saved immediately."""
    while True:
        items = [
            MenuItem("scan", "Default scan folder", config.default_scan_dir or "Not configured", "PATH"),
            MenuItem("out", "Default output folder", config.default_output_dir or "Not configured", "PATH"),
            MenuItem("recursive", "Recursive scan", "Enabled" if config.recursive_scan else "Disabled", "TOGGLE"),
            MenuItem("overwrite", "Confirm overwrite", "Enabled" if config.confirm_overwrite else "Disabled", "TOGGLE"),
            MenuItem("history", "Remember public history", "Enabled" if config.remember_public_history else "Disabled", "TOGGLE"),
            MenuItem("crypto", "Crypto backend", config.crypto_backend, "ENGINE"),
            MenuItem("swipe", "Swipe sensitivity", _swipe_sensitivity_desc(config.swipe_sensitivity), "TOUCH"),
            MenuItem("deps", "Dependency auto-install", "Enabled" if config.startup_auto_install else "Disabled", "TOGGLE"),
            MenuItem("back", "Back", "Return to Main Interface", "BACK"),
        ]
        key = tui.choose("Settings", "Technical fundamentals • changes save automatically", items)
        if key in {None, "back", "__quit__"}:
            save_config(config)
            apply_runtime_preferences(config)
            return
        if key == "scan":
            raw = tui.input_line("Settings", "Default scan folder", default=config.default_scan_dir or str(Path.cwd()), allow_blank=False)
            config.default_scan_dir = str(resolve_path_input(raw))
        elif key == "out":
            raw = tui.input_line("Settings", "Default output folder", default=config.default_output_dir or str(Path.cwd()), allow_blank=False)
            config.default_output_dir = str(resolve_path_input(raw))
        elif key == "recursive":
            config.recursive_scan = not config.recursive_scan
        elif key == "overwrite":
            config.confirm_overwrite = not config.confirm_overwrite
        elif key == "history":
            config.remember_public_history = not config.remember_public_history
        elif key == "deps":
            config.startup_auto_install = not config.startup_auto_install
        elif key == "crypto":
            choose_crypto_backend(config, tui)
        elif key == "swipe":
            swipe_sensitivity_screen(config, tui)
        if key in {"scan", "out", "recursive", "overwrite", "history", "deps", "swipe"}:
            save_config(config)
            apply_runtime_preferences(config)


def choose_crypto_backend(config: Config, tui: LumenTUI) -> None:
    key = tui.choose("Crypto Backend", "Auto is recommended. Termux normally uses OpenSSL.", [
        MenuItem("auto", "Auto", "Use cryptography if present, otherwise OpenSSL", "BEST"),
        MenuItem("openssl", "OpenSSL", "Best for Termux; no pip cryptography build needed", "TERMUX"),
        MenuItem("cryptography", "Python cryptography", "Clean desktop Python backend", "DESKTOP"),
        MenuItem("back", "Back", "Return", "BACK"),
    ])
    if key not in {None, "back", "__quit__"}:
        config.crypto_backend = key or "auto"
        apply_runtime_preferences(config)
        save_config(config)


def _theme_title(theme_key: str) -> str:
    return theme_key.replace("_", " ").replace("-", " ").title()


def choose_theme(config: Config, tui: LumenTUI) -> None:
    """Choose a theme from a grouped theme gallery. Changes are saved immediately."""
    while True:
        current = "no color" if not config.color else config.theme
        groups = [
            MenuItem(group_key, title, desc, "THEME")
            for group_key, title, desc, _theme_keys in LumenTUI.THEME_MENU_GROUPS
        ]
        groups.extend([
            MenuItem("coloroff", "No color", "Disable ANSI color output", "SAFE"),
            MenuItem("back", "Back", "Return", "BACK"),
        ])
        group_key = tui.choose("Display Theme", f"Current: {current} • {len(LumenTUI.THEMES)} themes available", groups)
        if group_key in {None, "back", "__quit__"}:
            return
        if group_key == "coloroff":
            config.color = False
            save_config(config)
            apply_runtime_preferences(config)
            tui.message_screen("Display Theme", "Color output disabled.", "ok")
            return

        group = next((g for g in LumenTUI.THEME_MENU_GROUPS if g[0] == group_key), None)
        if group is None:
            continue

        _key, title, desc, theme_keys = group
        theme_items = []
        for theme_key in theme_keys:
            badge = "ACTIVE" if config.color and config.theme == theme_key else "THEME"
            theme_items.append(MenuItem(theme_key, _theme_title(theme_key), f"Apply {theme_key} palette", badge))
        theme_items.append(MenuItem("back", "Back", "Return to theme groups", "BACK"))

        selected = tui.choose(title, desc, theme_items)
        if selected in {None, "back", "__quit__"}:
            continue
        if selected in LumenTUI.THEMES:
            config.color = True
            config.theme = selected
            save_config(config)
            apply_runtime_preferences(config)
            tui = AuraTUI(config)
            tui.message_screen("Display Theme", f"Theme changed to {_theme_title(selected)}.", "ok")
            return


def choose_timezone(config: Config, tui: LumenTUI) -> None:
    """Configure display timezone. Vault metadata remains stored in UTC."""
    while True:
        current = f"{getattr(config, 'timezone_label', 'UTC+06:00')} ({int(getattr(config, 'timezone_offset_minutes', 360))} min)"
        preset_items = [
            MenuItem(key, country, f"{label} fixed-offset display", "TIME")
            for key, country, minutes, label in TIMEZONE_PRESETS
        ]
        preset_items.extend([
            MenuItem("custom", "Custom UTC offset", "Examples: +6, +06:00, -04:30", "EDIT"),
            MenuItem("back", "Back", "Return", "BACK"),
        ])
        key = tui.choose("Timezone", f"Current display timezone: {current}", preset_items)
        if key in {None, "back", "__quit__"}:
            save_config(config)
            return
        if key == "custom":
            raw = tui.input_line("Timezone", "UTC offset (+6, +06:00, -04:30)", default="+06:00", allow_blank=False).strip()
            try:
                minutes = parse_utc_offset(raw)
            except ValueError as exc:
                tui.message_screen("Timezone", str(exc), "err")
                continue
            config.timezone_offset_minutes = minutes
            config.timezone_label = format_tz_offset(minutes)
        else:
            preset = next((p for p in TIMEZONE_PRESETS if p[0] == key), None)
            if preset is None:
                continue
            _, _country, minutes, label = preset
            config.timezone_offset_minutes = minutes
            config.timezone_label = label
        save_config(config)
        tui.message_screen("Timezone", f"Display timezone set to {config.timezone_label}.\nVault metadata continues to store UTC internally.", "ok")


def system_install_targets() -> List[Tuple[str, str, Path, bool]]:
    """Return install target choices: key, label, target path, needs_sudo."""
    script_name = "mp4vault"
    targets: List[Tuple[str, str, Path, bool]] = []
    prefix = os.environ.get("PREFIX")
    if is_termux() and prefix:
        targets.append(("termux", "Termux system install", Path(prefix) / "bin" / script_name, False))
    targets.append(("user", "User install", Path.home() / ".local" / "bin" / script_name, False))
    if not is_termux():
        targets.append(("system", "Linux/macOS system install", Path("/usr/local/bin") / script_name, True))
    return targets


def _copy_with_optional_sudo(source: Path, target: Path, needs_sudo: bool) -> None:
    target_parent = target.parent
    if needs_sudo and os.name == "posix" and os.geteuid() != 0 and not os.access(str(target_parent), os.W_OK):
        if shutil.which("sudo"):
            subprocess.run(["sudo", "mkdir", "-p", str(target_parent)], check=True)
            subprocess.run(["sudo", "cp", str(source), str(target)], check=True)
            subprocess.run(["sudo", "chmod", "+x", str(target)], check=True)
            return
        # Fall through to normal copy, which will raise a clear PermissionError.
    target_parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)
    target.chmod(0o755)


def install_systemwide_screen(config: Config, tui: LumenTUI) -> None:
    """Install the current MP4Vault script as an executable launcher."""
    source = Path(__file__).resolve()
    if not source.exists():
        tui.message_screen("Install System-wide", "Could not locate the running script file.", "err")
        return

    targets = system_install_targets()
    items = [
        MenuItem(key, label, str(path), "SYS")
        for key, label, path, _needs_sudo in targets
    ]
    items.append(MenuItem("back", "Back", "Return", "BACK"))

    key = tui.choose("Install System-wide", "Create an `mp4vault` launcher in PATH", items)
    if key in {None, "back", "__quit__"}:
        return
    choice = next((t for t in targets if t[0] == key), None)
    if choice is None:
        return

    _key, label, target, needs_sudo = choice
    details = f"Source:\n{source}\n\nTarget:\n{target}\n\nAfter install, run:\nmp4vault"
    if not tui.confirm("Install System-wide", details + "\n\nProceed?", True):
        return

    try:
        _copy_with_optional_sudo(source, target, needs_sudo)
    except Exception as exc:
        fallback = Path.home() / ".local" / "bin" / "mp4vault"
        msg = f"Install failed:\n{exc}"
        if target != fallback:
            msg += f"\n\nFallback suggestion:\nChoose User install, or run:\nmkdir -p ~/.local/bin && cp '{source}' '{fallback}' && chmod +x '{fallback}'"
        tui.message_screen("Install Failed", msg, "err")
        return

    path_hint = ""
    if str(target.parent) not in os.environ.get("PATH", ""):
        path_hint = f"\n\nNote: add this folder to PATH if needed:\n{target.parent}"
    tui.message_screen("Install Complete", f"Installed:\n{target}\n\nLaunch with:\nmp4vault{path_hint}", "ok")


def tools_screen(config: Config, tui: LumenTUI, db: IndexDB) -> None:
    while True:
        items = [
            MenuItem("doctor", "System Doctor", "Show backend, paths, platform, and config", "INFO"),
            MenuItem("export", "Export history JSON", "Save local public records for backup", "JSON"),
            MenuItem("cleanup", "Clean temp files", "Remove leftover MP4Vault temp files", "CLEAN"),
            MenuItem("install", "Install system-wide", "Create mp4vault launcher in PATH", "SYS"),
            MenuItem("back", "Back", "Return to main menu", "BACK"),
        ]
        key = tui.choose("Tools", "Maintenance utilities", items)
        if key in {None, "back", "__quit__"}:
            return
        if key == "doctor":
            status = dependency_status()
            tui.header("System Doctor", "Runtime environment")
            tui.status_grid([
                ("[VER]", "Version", APP_VERSION),
                ("[SYS]", "Platform", sys.platform),
                ("[TMX]", "Termux", "yes" if is_termux() else "no"),
                ("[CFG]", "Config", str(config_path())),
                ("[DB]", "Index DB", str(index_path())),
                ("[KEY]", "Active backend", select_crypto_backend() if not status.get("missing_required") else "unavailable"),
            ])
            tui.footer("Enter/→ = continue")
            wait_continue()
        elif key == "export":
            export_history(config, tui, db)
        elif key == "cleanup":
            clean_temp_files(tui)
        elif key == "install":
            install_systemwide_screen(config, tui)




def export_history(config: Config, tui: LumenTUI, db: IndexDB) -> None:
    default = str((resolve_path_input(config.default_output_dir) if config.default_output_dir else Path.cwd()) / f"mp4vault_history_{int(time.time())}.json")
    raw = tui.input_line("Export History", "Output JSON path", default=default, allow_blank=False)
    path = resolve_path_input(raw)
    data = [dict(row) for row in db.list_entries()]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tui.message_screen("Export History", f"Exported {len(data)} record(s):\n{path}", "ok")


def clean_temp_files(tui: LumenTUI) -> None:
    roots = [Path(tempfile.gettempdir()), Path.cwd()]
    patterns = ["mp4vault_*.zip", ".mp4vault_payload_*.zip", ".mp4vault_cipher_*.bin", ".mp4vault_plain_*.bin", ".*.plain.*.bin", ".*.cipher.*.bin", ".vault_*.tmp", ".*.tmp"]
    found: List[Path] = []
    for root in roots:
        for pat in patterns:
            found.extend(root.glob(pat))
    if not found:
        tui.message_screen("Clean Temp Files", "No MP4Vault temporary files found.", "ok")
        return
    if tui.confirm("Clean Temp Files", f"Delete {len(found)} temporary file(s)?", False):
        deleted = 0
        for p in found:
            try:
                p.unlink(missing_ok=True)
                deleted += 1
            except Exception:
                pass
        tui.message_screen("Clean Temp Files", f"Deleted {deleted} file(s).", "ok")


def workflow_guide(tui: LumenTUI) -> None:
    tui.header("Google Photos Workflow Guide", "Official Google Photos app flow")
    lines = [
        "1. Create an encrypted vault video with New Vault.",
        "2. Upload the generated MP4 using the official Google Photos app, folder backup, or share menu.",
        "3. Keep your passphrase safe. MP4Vault never stores it.",
        "4. Later, download/select the vault video and use Restore Vault.",
        "5. Restore needs only the vault video and passphrase. No offset key is required.",
    ]
    for line in lines:
        tui.paragraph(line, "fg")
    tui.footer("Enter/→ = continue")
    wait_continue()


def about_screen(tui: LumenTUI) -> None:
    tui.header("About MP4Vault", "Version identity")
    tui.status_grid([
        ("[VER]", "Version", APP_VERSION),
        ("[DEV]", "Author", AUTHOR),
        ("[GIT]", "Github", APP_GITHUB),
        ("[FMT]", "Format", f"v{FORMAT_VERSION}"),
        ("[KEY]", "Security", "AES-256-CTR + HMAC-SHA256 + scrypt"),
        ("[UI]", "UI", "v2 full-screen Lumen TUI"),
        ("[PIN]", "Offset key", "removed"),
        ("[MODE]", "Mode", "interactive only; no command mode"),
        ("[TIME]", "Timezone", str(getattr(tui.config, "timezone_label", "UTC+06:00"))),
        ("[THEME]", "Themes", f"{len(LumenTUI.THEMES)} available"),
    ])
    tui.footer("Enter/→ = continue")
    wait_continue()


def main_menu(config: Config, tui: LumenTUI, db: IndexDB) -> int:
    while True:
        try:
            active = select_crypto_backend()
        except Exception:
            active = "not ready"
        rows = [
            ("[KEY]", "Crypto", active),
            ("📁", "Scan", config.default_scan_dir or "not configured"),
            ("[SAVE]", "Output", config.default_output_dir or "current folder"),
            ("[DB]", "History", f"{len(db.list_entries())} record(s)"),
        ]
        tui.header("Main Interface", "Choose a workflow")
        tui.status_grid(rows)
        tui.footer("Enter/→ = open action menu")
        # render main cards after header/status/footer style separator
        items = [
            MenuItem("new", "New Vault", "Hide a file or folder inside an encrypted video", "NEW"),
            MenuItem("restore", "Restore Vault", "Verify, unlock, and extract a hidden file", "RST"),
            MenuItem("scan", "Scanner", "Find MP4Vault videos inside a folder", "SCN"),
            MenuItem("history", "History / Reco…", "Browse local public backup records", "HIS"),
            MenuItem("settings", "Settings", "Technical fundamentals, folders, crypto", "CFG"),
            MenuItem("tools", "Tools", "Doctor, cleanup, install", "TLS"),
            MenuItem("back", "Back", "Return to Startup Menu", ".."),
            MenuItem("exit", "Exit", "Close MP4Vault", "×"),
        ]
        key = tui.choose("Main Interface", "MP4Vault is ready", items, allow_back=False, allow_quit=True)
        if key in {"exit", "__quit__"}:
            return 0
        if key == "back":
            return 2
        if key == "new":
            new_vault_wizard(config, tui, db)
        elif key == "restore":
            restore_wizard(config, tui, db)
        elif key == "scan":
            scanner_screen(config, tui, db)
        elif key == "history":
            history_screen(config, tui, db)
        elif key == "settings":
            settings_screen(config, tui)
            tui = AuraTUI(config)
        elif key == "tools":
            tools_screen(config, tui, db)


def startup_menu(config: Config, tui: LumenTUI, db: IndexDB, ignored_args: Sequence[str]) -> int:
    if ignored_args:
        tui.message_screen("Command Mode Removed", "MP4Vault v4 is interactive only. All options are inside Startup Menu and Settings.", "warn")
    apply_runtime_preferences(config)
    try:
        ensure_dependencies(tui, assume_yes=False, no_auto_install=not config.startup_auto_install)
    except Cancelled as exc:
        tui.message_screen("Startup Cancelled", str(exc), "warn")
        return 1
    except Exception as exc:
        tui.message_screen("Startup Failed", str(exc), "err")
        return 1
    while True:
        items = [
            MenuItem("start", "Start MP4Vault", "Open the main interface", "BOOT"),
            MenuItem("ui", "UI Settings", "Theme and timezone display preferences", "UI"),
            MenuItem("guide", "Google Photos Workflow Guide", "Official upload/restore workflow", "GUIDE"),
            MenuItem("about", "About / Version", "Confirm you are running the current build", "VER"),
            MenuItem("exit", "Exit", "Close MP4Vault", "QUIT"),
        ]
        key = tui.choose("Startup Menu", "Pre-flight setup before mode selection", items, allow_back=False, allow_quit=True)
        if key in {"exit", "__quit__"}:
            return 0
        if key == "start":
            result = main_menu(config, tui, db)
            if result == 2:
                tui = AuraTUI(config)
                continue
            return result
        if key == "ui":
            ui_settings_screen(config, tui)
            tui = AuraTUI(config)
        elif key == "guide":
            workflow_guide(tui)
        elif key == "about":
            about_screen(tui)



def main(argv: Optional[Iterable[str]] = None) -> int:
    args = list(argv if argv is not None else sys.argv[1:])
    config = load_config()
    # v4.1 defaults are intentionally more polished.
    if config.theme not in LumenTUI.THEMES:
        config.theme = "aura"
    apply_runtime_preferences(config)
    tui = AuraTUI(config)
    try:
        db = IndexDB(index_path())
        return startup_menu(config, tui, db, args)
    except KeyboardInterrupt:
        cleanup_registered_temp_paths()
        print("\nInterrupted — temporary files cleaned up.")
        return 130
    except Exception as exc:
        try:
            tui.message_screen("Fatal Error", str(exc), "err")
        except Exception:
            print(f"Fatal error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
