#!/usr/bin/env python3
"""ssh-gui: TUI menu to quickly SSH using a local YAML inventory."""

from __future__ import annotations

import argparse
import curses
import errno
import fcntl
import locale
import os
import pty
import re
import select
import shlex
import signal
import struct
import subprocess
import sys
import termios
import threading
import time
import tty
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

try:
    locale.setlocale(locale.LC_ALL, "")
except locale.Error:
    pass

try:
    import yaml
except ImportError:  # pragma: no cover
    print(
        "PyYAML is missing. Set up the project venv:\n"
        "  python3 -m venv .venv && .venv/bin/pip install -r requirements.txt",
        file=sys.stderr,
    )
    sys.exit(1)

try:
    import vault as _vault
except ImportError as _vault_exc:  # pragma: no cover
    print(
        "Vault dependencies missing (argon2-cffi, cryptography).\n"
        "  cd ~/ssh-gui && ./install.sh\n"
        f"Detail: {_vault_exc}",
        file=sys.stderr,
    )
    sys.exit(1)

APP_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG = APP_DIR / "servers.yaml"
EXAMPLE_CONFIG = APP_DIR / "servers.example.yaml"

ADD_ACTION = "__add_host__"
SETTINGS_ACTION = "__settings__"
UPDATE_ACTION = "__update__"
MenuItem = Union[str, "Server"]  # Server, ADD/SETTINGS/UPDATE actions
TITLE_ART = [
    "  " + line
    for line in r"""
              __                      _ 
   __________/ /_        ____ ___  __(_)
  / ___/ ___/ __ \______/ __ `/ / / / / 
 (__  |__  ) / / /_____/ /_/ / /_/ / /  
/____/____/_/ /_/      \__, /\__,_/_/   
                      /____/            
""".splitlines()[1:]
]

SUBTITLE_TEXT = "  By Walker #61899"
# Banner = title lines (subtitle shares the last title row) + blank before list
BANNER_LINE_COUNT = len(TITLE_ART) + 1
COMPACT_TITLE = "ssh-gui"
# Spacing between NAME / HOST / NOTES (tripled from the original 2 spaces)
COL_GAP = "      "  # 6 spaces
COL_GAP_LEN = len(COL_GAP)


def _home_tilde(path: str) -> str:
    home = str(Path.home())
    if path.startswith(home + os.sep):
        return "~" + path[len(home) :]
    return path


@dataclass
class Server:
    name: str
    host: str
    user: str
    password: Optional[str] = None
    port: int = 22
    identity: Optional[str] = None
    notes: Optional[str] = None
    web_remote: Optional[str] = None
    web_local: Optional[str] = None
    git_user: Optional[str] = None
    git_token: Optional[str] = None
    remi_php: Optional[str] = None  # e.g. php83 — cached Remi enable from Vendor Drush
    # MySQL (optional — secrets encrypted at rest when vault is configured)
    mysql_host: Optional[str] = None
    mysql_db: Optional[str] = None
    mysql_user: Optional[str] = None
    mysql_pass: Optional[str] = None

    @property
    def label(self) -> str:
        return f"{self.name}  ({self.host})"

    def to_yaml_dict(self, raw_for_vault: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        Serialize host for YAML. Secret fields are AES-GCM-encrypted when the
        vault is configured and unlocked; otherwise written as plaintext
        (migration will encrypt on next start).
        """
        data: Dict[str, Any] = {
            "host": self.host,
            "user": self.user,
        }
        if self.port != 22:
            data["port"] = self.port
        vault_raw = raw_for_vault if raw_for_vault is not None else {}
        if self.password:
            data["pass"] = _vault.encode_secret_field(self.password, vault_raw) or self.password
        if self.identity:
            data["identity"] = _home_tilde(self.identity)
        if self.notes:
            data["notes"] = self.notes
        if self.web_remote:
            data["web_remote"] = self.web_remote
        if self.web_local:
            data["web_local"] = _home_tilde(self.web_local)
        if self.git_user:
            data["git_user"] = self.git_user
        if self.git_token:
            data["git_token"] = (
                _vault.encode_secret_field(self.git_token, vault_raw) or self.git_token
            )
        if self.remi_php:
            data["remi_php"] = self.remi_php
        if self.mysql_host:
            data["mysql_host"] = self.mysql_host
        if self.mysql_db:
            data["mysql_db"] = self.mysql_db
        if self.mysql_user:
            data["mysql_user"] = self.mysql_user
        if self.mysql_pass:
            data["mysql_pass"] = (
                _vault.encode_secret_field(self.mysql_pass, vault_raw) or self.mysql_pass
            )
        return data


def expand_path(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    return str(Path(value).expanduser())


def load_raw(config_path: Path) -> Dict[str, Any]:
    if not config_path.is_file():
        raise FileNotFoundError(
            f"Config not found: {config_path}\n"
            f"Copy the example and fill it in:\n"
            f"  cp {EXAMPLE_CONFIG} {DEFAULT_CONFIG}\n"
            f"  chmod 600 {DEFAULT_CONFIG}"
        )
    with config_path.open("r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}
    if not isinstance(raw, dict):
        raise ValueError("YAML must be a map of servers (key = name).")
    return raw


def _parse_secret(value: Any) -> Optional[str]:
    """Decrypt vault ciphertext when unlocked; pass plaintext through."""
    if value is None or value == "":
        return None
    try:
        return _vault.decode_secret_field(value, require_unlock=True)
    except _vault.VaultLocked:
        # Inventory stays readable; secret consumers must unlock first.
        return None


def parse_servers(raw: Dict[str, Any]) -> List[Server]:
    servers: List[Server] = []
    for name, data in raw.items():
        if _vault.is_meta_key(str(name)):
            continue
        if not isinstance(data, dict):
            raise ValueError(f"Invalid entry for '{name}': expected a mapping.")
        host = data.get("host")
        user = data.get("user")
        if not host or not user:
            raise ValueError(f"'{name}' requires 'host' and 'user'.")
        port = int(data.get("port", 22))
        servers.append(
            Server(
                name=str(name),
                host=str(host),
                user=str(user),
                password=_parse_secret(data.get("pass")),
                port=port,
                identity=expand_path(data.get("identity") or data.get("key")),
                notes=(str(data["notes"]) if data.get("notes") else None),
                web_remote=(str(data["web_remote"]) if data.get("web_remote") else None),
                web_local=expand_path(str(data["web_local"])) if data.get("web_local") else None,
                git_user=(str(data["git_user"]) if data.get("git_user") else None),
                git_token=_parse_secret(data.get("git_token")),
                remi_php=(str(data["remi_php"]) if data.get("remi_php") else None),
                mysql_host=(str(data["mysql_host"]) if data.get("mysql_host") else None),
                mysql_db=(str(data["mysql_db"]) if data.get("mysql_db") else None),
                mysql_user=(str(data["mysql_user"]) if data.get("mysql_user") else None),
                mysql_pass=_parse_secret(data.get("mysql_pass")),
            )
        )
    return servers


def load_servers(config_path: Path) -> List[Server]:
    """Load hosts sorted alphabetically by name (case-insensitive)."""
    raw = load_raw(config_path)
    # Encrypt any hand-edited plaintext leftovers while unlocked
    if _vault.needs_plaintext_sweep(raw) and _vault.get_session().is_unlocked():
        swept = _vault.migrate_leftover_plaintext(raw)
        _write_raw_map(config_path, swept)
        raw = swept
    return sorted(
        parse_servers(raw),
        key=lambda s: s.name.casefold(),
    )


def _read_raw_map(config_path: Path) -> Dict[str, Any]:
    raw: Dict[str, Any] = {}
    if config_path.is_file():
        with config_path.open("r", encoding="utf-8") as fh:
            loaded = yaml.safe_load(fh) or {}
        if loaded and not isinstance(loaded, dict):
            raise ValueError("Existing YAML is not a server map; refusing to overwrite.")
        raw = loaded if isinstance(loaded, dict) else {}
    return raw


def _write_raw_map(config_path: Path, raw: Dict[str, Any]) -> None:
    config_path.parent.mkdir(parents=True, exist_ok=True)
    with config_path.open("w", encoding="utf-8") as fh:
        yaml.safe_dump(raw, fh, default_flow_style=False, allow_unicode=True, sort_keys=False)
    try:
        os.chmod(config_path, 0o600)
    except OSError:
        pass


def _ensure_vault_for_secret_write(config_path: Path, server: Server) -> Dict[str, Any]:
    """
    Before writing a host that carries secrets: ensure vault exists + unlocked.
    Creates vault on first secret when none is configured (CLI path uses getpass).
    """
    raw = _read_raw_map(config_path)
    has_secrets = bool(server.password or server.git_token or server.mysql_pass)
    if not has_secrets:
        return raw
    if _vault.vault_configured(raw):
        if not _vault.get_session().is_unlocked():
            raise _vault.VaultLocked(
                "Vault is locked. Open ssh-gui and unlock, then try again."
            )
        return raw
    # First secret ever — set up vault via terminal prompts (no TUI here)
    import getpass

    print()
    print("First secret in servers.yaml — create a vault passphrase.")
    print("(Argon2id + AES-GCM; non-secrets stay readable in the file.)")
    while True:
        a = getpass.getpass("New passphrase: ")
        b = getpass.getpass("Confirm passphrase: ")
        if not a:
            print("Passphrase cannot be empty.")
            continue
        if a != b:
            print("Passphrases did not match. Try again.")
            continue
        break
    new_raw, _key = _vault.bootstrap_vault(raw, a)
    _write_raw_map(config_path, new_raw)
    return new_raw


def save_server(config_path: Path, server: Server) -> None:
    """Append a new server entry to the YAML file."""
    raw = _ensure_vault_for_secret_write(config_path, server)
    if server.name in raw and not _vault.is_meta_key(server.name):
        raise ValueError(f"A host named '{server.name}' already exists.")
    if _vault.is_meta_key(server.name):
        raise ValueError(f"Host name '{server.name}' is reserved.")
    raw[server.name] = server.to_yaml_dict(raw_for_vault=raw)
    _write_raw_map(config_path, raw)


def update_server(config_path: Path, original_name: str, server: Server) -> None:
    """Update an existing server; supports renaming while preserving order."""
    raw = _ensure_vault_for_secret_write(config_path, server)
    if original_name not in raw:
        raise ValueError(f"Host '{original_name}' was not found in the config.")
    if server.name != original_name and server.name in raw:
        raise ValueError(f"A host named '{server.name}' already exists.")
    if _vault.is_meta_key(server.name):
        raise ValueError(f"Host name '{server.name}' is reserved.")

    new_raw: Dict[str, Any] = {}
    for key, value in raw.items():
        if key == original_name:
            new_raw[server.name] = server.to_yaml_dict(raw_for_vault=raw)
        else:
            new_raw[key] = value
    _write_raw_map(config_path, new_raw)


def delete_server(config_path: Path, name: str) -> None:
    """Remove a server entry from the YAML file."""
    raw = _read_raw_map(config_path)
    if name not in raw or _vault.is_meta_key(name):
        raise ValueError(f"Host '{name}' was not found in the config.")
    del raw[name]
    _write_raw_map(config_path, raw)


def action_toggles(config_path: Path) -> Dict[str, bool]:
    """Global host-action visibility toggles from vault settings."""
    return _vault.read_settings_from_path(config_path).normalized_actions()


def _identity_display(path: Optional[str]) -> str:
    if not path:
        return ""
    home = str(Path.home())
    if path.startswith(home + os.sep):
        return "~" + path[len(home) :]
    return path


def uses_yaml_password(server: Server) -> bool:
    """Use YAML password when set and no identity key is configured."""
    return bool(server.password) and not server.identity


def build_ssh_argv(server: Server) -> List[str]:
    ssh: List[str] = ["ssh", "-p", str(server.port)]
    if server.identity:
        ssh.extend(["-i", server.identity])
    elif uses_yaml_password(server):
        # Force password auth so OpenSSH does not hang on keys first.
        ssh.extend(
            [
                "-o",
                "PreferredAuthentications=password,keyboard-interactive",
                "-o",
                "PubkeyAuthentication=no",
                "-o",
                "NumberOfPasswordPrompts=1",
            ]
        )
    remote_cd = (server.web_remote or "").strip()
    if len(remote_cd) > 1:
        remote_cd = remote_cd.rstrip("/")
    if remote_cd:
        ssh.append("-t")
    ssh.append(f"{server.user}@{server.host}")
    if remote_cd:
        # Start interactive shell in web_remote when set.
        ssh.append(f"cd {shlex.quote(remote_cd)} && exec $SHELL -l")
    return ssh


def describe_auth(server: Server) -> str:
    if server.identity:
        return f"key: {server.identity}"
    if uses_yaml_password(server):
        return "YAML password (auto-typed at SSH prompt, no sshpass)"
    return "interactive SSH auth (no pass/key in YAML)"


_PASSWORD_RE = re.compile(
    rb"(?:password:|passphrase for key|verification code:)\s*$",
    re.IGNORECASE | re.MULTILINE,
)
_HOSTKEY_RE = re.compile(
    rb"are you sure you want to continue connecting",
    re.IGNORECASE,
)


def _copy_winsize(master_fd: int) -> None:
    if not sys.stdin.isatty():
        return
    try:
        packed = fcntl.ioctl(sys.stdin.fileno(), termios.TIOCGWINSZ, b"\x00" * 8)
        fcntl.ioctl(master_fd, termios.TIOCSWINSZ, packed)
    except OSError:
        pass


def _wait_exit(pid: int) -> int:
    _, status = os.waitpid(pid, 0)
    if hasattr(os, "waitstatus_to_exitcode"):
        return os.waitstatus_to_exitcode(status)
    if os.WIFEXITED(status):
        return os.WEXITSTATUS(status)
    if os.WIFSIGNALED(status):
        return 128 + os.WTERMSIG(status)
    return 1


def ssh_with_auto_password(argv: List[str], password: str, prompt_timeout: float = 45.0) -> int:
    """
    Spawn ssh on a PTY, wait for the password prompt, send the YAML password + Enter,
    then relay the interactive session. Uses only the Python standard library.
    """
    pid, master = pty.fork()
    if pid == 0:  # child
        try:
            os.execvp(argv[0], argv)
        except OSError as exc:
            sys.stderr.write(f"Failed to exec {argv[0]}: {exc}\n")
            os._exit(127)

    # parent
    _copy_winsize(master)

    def _on_winch(_signum: int, _frame: Any) -> None:
        _copy_winsize(master)

    prev_winch = signal.signal(signal.SIGWINCH, _on_winch) if hasattr(signal, "SIGWINCH") else None

    stdin_fd = sys.stdin.fileno()
    stdout_fd = sys.stdout.fileno()
    old_tty: Optional[list] = None
    if sys.stdin.isatty():
        old_tty = termios.tcgetattr(stdin_fd)
        tty.setraw(stdin_fd)

    buf = b""
    password_sent = False
    deadline = time.time() + prompt_timeout

    try:
        # Phase 1: auto-answer host-key / password prompts
        while not password_sent:
            if time.time() > deadline:
                sys.stderr.write("\nTimed out waiting for the SSH password prompt.\n")
                os.kill(pid, signal.SIGTERM)
                return 1

            try:
                exited_pid, status = os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                return 1
            if exited_pid == pid:
                # Drain remaining output; child already reaped
                try:
                    while True:
                        chunk = os.read(master, 4096)
                        if not chunk:
                            break
                        os.write(stdout_fd, chunk)
                except OSError:
                    pass
                if hasattr(os, "waitstatus_to_exitcode"):
                    return os.waitstatus_to_exitcode(status)
                if os.WIFEXITED(status):
                    return os.WEXITSTATUS(status)
                return 1

            ready, _, _ = select.select([master], [], [], 0.2)
            if not ready:
                continue
            try:
                data = os.read(master, 4096)
            except OSError as exc:
                if exc.errno == errno.EIO:
                    break
                raise
            if not data:
                break

            # Show remote output (including "Password:") so the session looks normal
            os.write(stdout_fd, data)
            buf += data
            # Keep a sliding window so prompts at chunk boundaries still match
            if len(buf) > 8192:
                buf = buf[-4096:]

            if _HOSTKEY_RE.search(buf):
                os.write(master, b"yes\n")
                buf = b""
                continue

            if _PASSWORD_RE.search(buf):
                os.write(master, password.encode("utf-8", errors="surrogateescape") + b"\n")
                password_sent = True
                buf = b""
                deadline = time.time() + prompt_timeout  # unused after this, but clear intent

        # Phase 2: full interactive relay until ssh exits
        while True:
            try:
                exited_pid, status = os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                return 0
            if exited_pid == pid:
                # Flush leftover PTY output
                while True:
                    r, _, _ = select.select([master], [], [], 0)
                    if not r:
                        break
                    try:
                        data = os.read(master, 4096)
                    except OSError:
                        data = b""
                    if not data:
                        break
                    os.write(stdout_fd, data)
                if hasattr(os, "waitstatus_to_exitcode"):
                    return os.waitstatus_to_exitcode(status)
                if os.WIFEXITED(status):
                    return os.WEXITSTATUS(status)
                if os.WIFSIGNALED(status):
                    return 128 + os.WTERMSIG(status)
                return 1

            fds = [master]
            if sys.stdin.isatty():
                fds.append(stdin_fd)
            ready, _, _ = select.select(fds, [], [], 0.2)
            if master in ready:
                try:
                    data = os.read(master, 4096)
                except OSError as exc:
                    if exc.errno == errno.EIO:
                        break
                    raise
                if not data:
                    break
                os.write(stdout_fd, data)
            if stdin_fd in ready:
                try:
                    data = os.read(stdin_fd, 4096)
                except OSError:
                    data = b""
                if not data:
                    # stdin closed
                    try:
                        os.write(master, b"\x04")  # EOT
                    except OSError:
                        pass
                else:
                    os.write(master, data)

        return _wait_exit(pid)
    finally:
        if prev_winch is not None:
            signal.signal(signal.SIGWINCH, prev_winch)
        if old_tty is not None:
            termios.tcsetattr(stdin_fd, termios.TCSADRAIN, old_tty)
        try:
            os.close(master)
        except OSError:
            pass


def connect(server: Server, dry_run: bool = False) -> int:
    argv = build_ssh_argv(server)
    auto_pass = uses_yaml_password(server)

    print(f"→ {server.label}")
    print(f"  auth: {describe_auth(server)}")
    if server.notes:
        print(f"  notes: {server.notes}")
    print(f"  cmd: {' '.join(argv)}")
    if auto_pass:
        print("  password: (will be entered automatically at the prompt)")

    if dry_run:
        print("(dry-run: connection not opened)")
        return 0

    if auto_pass:
        assert server.password is not None
        return ssh_with_auto_password(argv, server.password)

    os.execvp(argv[0], argv)
    return 1  # unreachable


def _init_colors() -> None:
    if not curses.has_colors():
        return
    curses.start_color()
    curses.use_default_colors()
    curses.init_pair(1, curses.COLOR_BLACK, curses.COLOR_CYAN)  # selected row (blue/cyan)
    curses.init_pair(2, curses.COLOR_YELLOW, -1)  # hints
    curses.init_pair(3, curses.COLOR_GREEN, -1)  # [+]
    curses.init_pair(4, curses.COLOR_WHITE, -1)  # white text / title
    curses.init_pair(5, curses.COLOR_GREEN, curses.COLOR_CYAN)  # [+] on cyan
    curses.init_pair(6, curses.COLOR_WHITE, curses.COLOR_CYAN)  # text on cyan
    curses.init_pair(7, curses.COLOR_RED, -1)  # errors / red mark / [-]
    # Gray subtitle: prefer color 8 (bright black) when available
    gray = 8 if curses.COLORS >= 16 else curses.COLOR_WHITE
    curses.init_pair(8, gray, -1)  # gray fg on default (subtitle)
    # Search strip — Cursor CLI “elevated” charcoal on near-black (not bright 252).
    # agent-cli tokens: --bg #0a0a0a, --bg-elevated #111111 / surfaces ~#1c1c1c–#303030.
    if curses.COLORS >= 256:
        charcoal = 236  # xterm #303030 — soft raised panel
        placeholder_fg = 247  # muted light gray on charcoal
    elif curses.can_change_color():
        charcoal = 20
        placeholder_fg = 21
        try:
            curses.init_color(charcoal, 120, 120, 120)  # ~#1f1f1f
            curses.init_color(placeholder_fg, 620, 620, 620)
        except curses.error:
            charcoal = gray
            placeholder_fg = curses.COLOR_WHITE
    else:
        charcoal = gray  # bright-black best 16-color approx
        placeholder_fg = curses.COLOR_WHITE
    curses.init_pair(16, curses.COLOR_WHITE, charcoal)  # typed text on charcoal
    curses.init_pair(17, placeholder_fg, charcoal)  # magnifier / placeholder
    curses.init_pair(9, curses.COLOR_WHITE, curses.COLOR_RED)  # remove focused
    curses.init_pair(10, curses.COLOR_RED, curses.COLOR_RED)  # [-] on red bg
    curses.init_pair(11, curses.COLOR_WHITE, curses.COLOR_GREEN)  # save focused
    curses.init_pair(12, curses.COLOR_GREEN, curses.COLOR_GREEN)  # [+] on green bg
    curses.init_pair(13, curses.COLOR_BLACK, curses.COLOR_CYAN)  # asterisk on selected row
    curses.init_pair(14, curses.COLOR_YELLOW, -1)  # [-] discard
    curses.init_pair(15, curses.COLOR_WHITE, curses.COLOR_YELLOW)  # discard focused
    curses.init_pair(18, curses.COLOR_BLACK, curses.COLOR_YELLOW)  # update banner (idle)


# ⌕ U+2315 TELEPHONE RECORDER — classic single-cell magnifier in macOS Terminal
SEARCH_GLYPH = "\u2315"
UPDATE_BANNER_TEXT = "  ( ! ) Update available      "
_UPDATE_CHECK_TIMEOUT = 4.0  # seconds for background git fetch
_MENU_POLL_MS = 250  # main-list getch wake for update-banner poll


def _curses_blocking_input(stdscr: "curses._CursesWindow") -> None:
    """Blocking keyed input for forms/actions (clears menu timeout/nodelay)."""
    try:
        stdscr.nodelay(False)
    except curses.error:
        pass
    try:
        stdscr.keypad(True)
    except curses.error:
        pass
    stdscr.timeout(-1)


def _curses_menu_poll_input(stdscr: "curses._CursesWindow") -> None:
    """Restore main-menu poll timeout after leaving a form/actions."""
    try:
        stdscr.nodelay(False)
    except curses.error:
        pass
    try:
        stdscr.keypad(True)
    except curses.error:
        pass
    stdscr.timeout(_MENU_POLL_MS)


def _curses_getch(stdscr: "curses._CursesWindow") -> int:
    """Blocking getch; retries on timeout (-1) or curses.error ('no input')."""
    _curses_blocking_input(stdscr)
    while True:
        try:
            key = stdscr.getch()
        except curses.error:
            _curses_blocking_input(stdscr)
            continue
        if key == -1:
            _curses_blocking_input(stdscr)
            continue
        return key


def _curses_get_wch(stdscr: "curses._CursesWindow"):
    """Blocking get_wch; retries when timeout/nodelay raises 'no input'."""
    _curses_blocking_input(stdscr)
    while True:
        try:
            return stdscr.get_wch()
        except curses.error:
            _curses_blocking_input(stdscr)
            continue


class _UpdateCheckState:
    """Shared flag for background update probe (silent on failure)."""

    def __init__(self) -> None:
        self.ready = False
        self.available = False
        self.lock = threading.Lock()


def _menu_items(
    servers: List[Server],
    *,
    show_update: bool = False,
) -> List[MenuItem]:
    items: List[MenuItem] = list(servers)
    items.append(ADD_ACTION)
    items.append(SETTINGS_ACTION)
    if show_update:
        items.append(UPDATE_ACTION)
    return items


def _git_upstream_ref(app_dir: Path) -> Optional[str]:
    """Prefer tracking upstream (@{u}); else origin/main if it exists."""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"],
            cwd=str(app_dir),
            capture_output=True,
            text=True,
            timeout=2,
        )
        if proc.returncode == 0:
            ref = (proc.stdout or "").strip()
            if ref:
                return ref
    except (OSError, subprocess.TimeoutExpired):
        pass
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--verify", "origin/main"],
            cwd=str(app_dir),
            capture_output=True,
            text=True,
            timeout=2,
        )
        if proc.returncode == 0:
            return "origin/main"
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def check_update_available(
    app_dir: Path = APP_DIR,
    *,
    timeout: float = _UPDATE_CHECK_TIMEOUT,
) -> bool:
    """
    True when remote tip is ahead of local HEAD.
    Silent False on offline, missing git, timeouts, or any error.
    """
    try:
        app_dir = app_dir.resolve()
        if not (app_dir / ".git").is_dir():
            return False
        upstream = _git_upstream_ref(app_dir)
        if not upstream:
            return False
        remote = upstream.split("/", 1)[0] if "/" in upstream else "origin"
        fetch = subprocess.run(
            ["git", "fetch", "--quiet", remote],
            cwd=str(app_dir),
            capture_output=True,
            timeout=timeout,
        )
        if fetch.returncode != 0:
            return False
        # Re-check upstream after fetch (origin/main may have moved)
        upstream = _git_upstream_ref(app_dir) or upstream
        count = subprocess.run(
            ["git", "rev-list", "--count", f"HEAD..{upstream}"],
            cwd=str(app_dir),
            capture_output=True,
            text=True,
            timeout=2,
        )
        if count.returncode != 0:
            return False
        n = int((count.stdout or "0").strip() or "0")
        return n > 0
    except Exception:  # noqa: BLE001 — intentional silent fail
        return False


def start_update_check(app_dir: Path = APP_DIR) -> _UpdateCheckState:
    """Kick off a daemon thread; menu polls state without blocking startup."""
    state = _UpdateCheckState()

    def _worker() -> None:
        avail = check_update_available(app_dir)
        with state.lock:
            state.available = avail
            state.ready = True

    threading.Thread(target=_worker, daemon=True, name="ssh-gui-update-check").start()
    return state


def _filter_servers(servers: List[Server], query: str) -> List[Server]:
    q = (query or "").strip().lower()
    if not q:
        return list(servers)
    out: List[Server] = []
    for s in servers:
        blob = f"{s.name} {s.host} {s.notes or ''}".lower()
        if q in blob:
            out.append(s)
    return out


def _draw_search_box(
    stdscr: "curses._CursesWindow",
    y: int,
    term_w: int,
    query: str,
) -> int:
    """
    Cursor-CLI-style soft charcoal input strip (no ▄/▀ brick borders):
    side margins; empty charcoal row, text row, empty charcoal row.
    Returns next free row (table header follows).
    """
    margin = 2
    box_w = max(8, term_w - 1 - margin * 2)
    x0 = margin
    text_attr = curses.color_pair(16)  # white on charcoal
    mute_attr = curses.color_pair(17)  # muted on charcoal
    if curses.COLORS < 16:
        mute_attr |= curses.A_DIM
    fill = " " * box_w

    # Top empty charcoal row (same margins / fill)
    _safe_add(stdscr, y, x0, fill, mute_attr)

    # Middle text row
    text_y = y + 1
    prefix = f" {SEARCH_GLYPH} "
    placeholder = "Search hosts…"
    if query:
        avail = max(0, box_w - len(prefix))
        shown = query[-avail:] if len(query) > avail else query
        # Magnifier muted, typed query white — same charcoal bg
        glyph_part = prefix
        rest = shown + (" " * max(0, box_w - len(prefix) - len(shown)))
        _safe_add(stdscr, text_y, x0, glyph_part[:box_w], mute_attr)
        _safe_add(
            stdscr,
            text_y,
            x0 + len(glyph_part),
            rest[: max(0, box_w - len(glyph_part))],
            text_attr,
        )
    else:
        body = prefix + placeholder
        pad = max(0, box_w - len(body))
        _safe_add(stdscr, text_y, x0, (body + (" " * pad))[:box_w], mute_attr)

    # Bottom empty charcoal row
    _safe_add(stdscr, y + 2, x0, fill, mute_attr)

    # y+3 left unpainted (default/black) as a visual gap before the table header
    return y + 4


def _draw_passphrase_box(
    stdscr: "curses._CursesWindow",
    y: int,
    term_w: int,
    typed: str,
    *,
    placeholder: str = "Enter passphrase…",
    error: str = "",
) -> int:
    """
    Same charcoal strip as live search, but no magnifying glass.
    Masks typed characters. Title art already shows «SSH-GUI By Walker #61899».
    Returns next free row.
    """
    margin = 2
    box_w = max(8, term_w - 1 - margin * 2)
    x0 = margin
    text_attr = curses.color_pair(16)
    mute_attr = curses.color_pair(17)
    if curses.COLORS < 16:
        mute_attr |= curses.A_DIM
    fill = " " * box_w
    _safe_add(stdscr, y, x0, fill, mute_attr)
    text_y = y + 1
    prefix = "  "
    if typed:
        masked = "•" * len(typed)
        avail = max(0, box_w - len(prefix))
        shown = masked[-avail:] if len(masked) > avail else masked
        rest = shown + (" " * max(0, box_w - len(prefix) - len(shown)))
        _safe_add(stdscr, text_y, x0, prefix[:box_w], mute_attr)
        _safe_add(
            stdscr,
            text_y,
            x0 + len(prefix),
            rest[: max(0, box_w - len(prefix))],
            text_attr,
        )
    else:
        body = prefix + placeholder
        pad = max(0, box_w - len(body))
        _safe_add(stdscr, text_y, x0, (body + (" " * pad))[:box_w], mute_attr)
    _safe_add(stdscr, y + 2, x0, fill, mute_attr)
    next_y = y + 4
    if error:
        _safe_add(stdscr, next_y, x0, error[: max(0, box_w)], curses.color_pair(7))
        next_y += 1
    return next_y


def _prompt_passphrase_box(
    stdscr: "curses._CursesWindow",
    *,
    placeholder: str,
    hint: str = "",
) -> Optional[str]:
    """Modal charcoal passphrase entry. Enter submits; Esc cancels."""
    _curses_blocking_input(stdscr)
    buf: List[str] = []
    error = ""
    while True:
        stdscr.clear()
        h, w = stdscr.getmaxyx()
        list_top = draw_banner(stdscr, h, w)
        if hint:
            _safe_add(stdscr, list_top, 2, hint[: max(0, w - 3)], curses.color_pair(2))
            list_top += 2
        _draw_passphrase_box(
            stdscr,
            list_top,
            w,
            "".join(buf),
            placeholder=placeholder,
            error=error,
        )
        _safe_add(
            stdscr,
            h - 1,
            0,
            "Enter confirm · Esc cancel · wrong passphrase retries (never wipes)",
            curses.A_DIM,
        )
        stdscr.refresh()
        key = _curses_getch(stdscr)
        if key == 27:
            return None
        if key in (curses.KEY_ENTER, 10, 13):
            return "".join(buf)
        if key in (curses.KEY_BACKSPACE, 127, 8):
            if buf:
                buf.pop()
            error = ""
            continue
        if 32 <= key <= 126:
            buf.append(chr(key))
            error = ""


def _vault_setup_passphrase(stdscr: "curses._CursesWindow") -> Optional[str]:
    """Prompt new passphrase twice. Returns passphrase or None if cancelled."""
    while True:
        a = _prompt_passphrase_box(
            stdscr,
            placeholder="Choose a new passphrase…",
            hint="Encrypt secrets in servers.yaml (Argon2id → AES-GCM). Hosts/paths stay readable.",
        )
        if a is None:
            return None
        if not a:
            continue
        b = _prompt_passphrase_box(
            stdscr,
            placeholder="Confirm passphrase…",
            hint="Type the same passphrase again.",
        )
        if b is None:
            return None
        if a == b:
            return a
        # Mismatch — show briefly then retry
        stdscr.clear()
        h, w = stdscr.getmaxyx()
        y = draw_banner(stdscr, h, w)
        _safe_add(stdscr, y, 2, "Passphrases did not match. Try again.", curses.color_pair(7))
        _safe_add(stdscr, y + 2, 2, "Press any key…", curses.A_DIM)
        stdscr.refresh()
        _curses_getch(stdscr)


def require_vault_unlock(
    stdscr: "curses._CursesWindow",
    config_path: Path,
) -> bool:
    """
    If the vault session expired (or needs unlock), show the same passphrase
    UI as startup. On success the caller continues in place (same menu/focus).
    Returns False if the user cancels unlock.
    """
    if not config_path.is_file():
        return True
    try:
        raw = _read_raw_map(config_path)
    except (ValueError, yaml.YAMLError):
        return True
    if not isinstance(raw, dict) or not raw:
        return True
    if not _vault.vault_configured(raw):
        return True
    # Touch TTL; if expired, session clears and needs_unlock becomes true
    if _vault.get_session().is_unlocked():
        return True
    if not _vault.needs_unlock(raw):
        return True
    return ensure_vault_ready(stdscr, config_path, session_expired=True)


def ensure_vault_ready(
    stdscr: "curses._CursesWindow",
    config_path: Path,
    *,
    session_expired: bool = False,
) -> bool:
    """
    Migration + unlock gate before the main list.
    Returns False if user cancels setup/unlock (caller should quit).
    Wrong unlock passphrase retries — never wipes the file.
    """
    if not config_path.is_file():
        return True
    try:
        raw = load_raw(config_path)
    except (ValueError, yaml.YAMLError, FileNotFoundError):
        return True

    # 1) First-time migration: plaintext secrets → create vault
    if _vault.needs_setup(raw):
        while True:
            pw = _vault_setup_passphrase(stdscr)
            if pw is None:
                return False
            try:
                new_raw, _key = _vault.bootstrap_vault(raw, pw)
                _write_raw_map(config_path, new_raw)
                raw = new_raw
                break
            except _vault.VaultError as exc:
                stdscr.clear()
                h, w = stdscr.getmaxyx()
                y = draw_banner(stdscr, h, w)
                _safe_add(stdscr, y, 2, f"Vault setup failed: {exc}", curses.color_pair(7))
                _safe_add(stdscr, y + 2, 2, "Press any key to retry…", curses.A_DIM)
                stdscr.refresh()
                _curses_getch(stdscr)

    # 2) Unlock when ciphertext present / session expired
    while _vault.needs_unlock(raw):
        typed = _prompt_passphrase_box(
            stdscr,
            placeholder="Enter passphrase…",
            hint=(
                "Session expired — unlock to continue where you left off."
                if session_expired
                else "Unlock encrypted secrets (cached in memory for a few minutes)."
            ),
        )
        if typed is None:
            return False
        try:
            _vault.unlock_raw(raw, typed)
            break
        except _vault.WrongPassphrase:
            stdscr.clear()
            h, w = stdscr.getmaxyx()
            y = draw_banner(stdscr, h, w)
            _safe_add(stdscr, y, 2, "Wrong passphrase. Try again — nothing was wiped.", curses.color_pair(7))
            _safe_add(stdscr, y + 2, 2, "Press any key…", curses.A_DIM)
            stdscr.refresh()
            _curses_getch(stdscr)
            # reload in case file changed externally
            try:
                raw = load_raw(config_path)
            except (ValueError, yaml.YAMLError, FileNotFoundError):
                return False
        except _vault.VaultError as exc:
            stdscr.clear()
            h, w = stdscr.getmaxyx()
            y = draw_banner(stdscr, h, w)
            _safe_add(stdscr, y, 2, f"Unlock failed: {exc}", curses.color_pair(7))
            _safe_add(stdscr, y + 2, 2, "Press any key…", curses.A_DIM)
            stdscr.refresh()
            _curses_getch(stdscr)

    # 3) Sweep leftover plaintext while unlocked
    if _vault.needs_plaintext_sweep(raw) and _vault.get_session().is_unlocked():
        try:
            swept = _vault.migrate_leftover_plaintext(raw)
            _write_raw_map(config_path, swept)
        except _vault.VaultError:
            pass
    return True


def _draw_settings_label(stdscr: "curses._CursesWindow", y: int, w: int, selected: bool) -> None:
    """Draw '[⛯] Settings' under Add host."""
    prefix = "  "
    mark = "[⛯]"
    rest = " Settings"
    if selected:
        mark_attr = curses.color_pair(5) | curses.A_BOLD
        rest_attr = curses.color_pair(6) | curses.A_BOLD
        try:
            stdscr.addnstr(y, 0, " " * max(0, w - 1), w - 1, curses.color_pair(1))
        except curses.error:
            pass
    else:
        mark_attr = curses.color_pair(2) | curses.A_BOLD
        rest_attr = curses.color_pair(4)
    x = 0
    try:
        stdscr.addnstr(y, x, prefix[: max(0, w - 1)], w - 1, rest_attr if selected else curses.A_NORMAL)
        x += len(prefix)
        if x < w - 1:
            stdscr.addnstr(y, x, mark[: max(0, w - 1 - x)], w - 1 - x, mark_attr)
            x += len(mark)
        if x < w - 1:
            stdscr.addnstr(y, x, rest[: max(0, w - 1 - x)], w - 1 - x, rest_attr)
    except curses.error:
        pass


def settings_menu(stdscr: "curses._CursesWindow", config_path: Path) -> None:
    """
    [⛯] Settings: cache minutes, change passphrase, global action toggles.
    """
    _curses_blocking_input(stdscr)
    focus = 0
    status = ""

    def _load() -> _vault.VaultSettings:
        return _vault.read_settings_from_path(config_path)

    while True:
        if not require_vault_unlock(stdscr, config_path):
            return
        settings = _load()
        actions = settings.normalized_actions()
        action_keys = list(_vault.DEFAULT_ACTIONS.keys())
        # rows: cache, change_pass, toggles..., back
        rows: List[Tuple[str, str]] = [
            ("cache", f"Cache duration: {settings.cache_minutes} minute(s)"),
            ("pass", "Change passphrase…"),
        ]
        for ak in action_keys:
            on = actions.get(ak, True)
            mark = "[x]" if on else "[ ]"
            rows.append((f"act:{ak}", f"{mark} {_vault.ACTION_LABELS.get(ak, ak)}"))
        rows.append(("back", "← Back"))

        stdscr.clear()
        h, w = stdscr.getmaxyx()
        _safe_add(stdscr, 0, 2, "Settings", curses.color_pair(4) | curses.A_BOLD)
        _safe_add(
            stdscr,
            1,
            2,
            "Enter edit/toggle · ← / q back · applies to ALL hosts",
            curses.color_pair(2),
        )
        if status:
            _safe_add(stdscr, 2, 2, status[: max(0, w - 3)], curses.A_DIM)
        top = 4
        focus = max(0, min(focus, len(rows) - 1))
        for i, (_rid, label) in enumerate(rows):
            y = top + i
            if y >= h - 1:
                break
            selected = i == focus
            if selected:
                try:
                    stdscr.addnstr(y, 0, " " * max(0, w - 1), w - 1, curses.color_pair(1))
                except curses.error:
                    pass
                attr = curses.color_pair(1) | curses.A_BOLD
            else:
                attr = curses.color_pair(4)
            _safe_add(stdscr, y, 0, ("  " + label)[: max(0, w - 1)], attr)
        stdscr.refresh()
        # Wake when cache TTL ends so unlock appears without a keypress
        ms_left = _vault.get_session().ms_until_lock()
        wake = 1000 if ms_left is None else (max(50, min(1000, ms_left)) if ms_left > 0 else 200)
        try:
            stdscr.timeout(wake)
            stdscr.keypad(True)
            key = stdscr.getch()
        except curses.error:
            key = -1
        if key == -1:
            continue
        if not require_vault_unlock(stdscr, config_path):
            return
        if key in (curses.KEY_UP, ord("k")):
            focus = (focus - 1) % len(rows)
        elif key in (curses.KEY_DOWN, ord("j")):
            focus = (focus + 1) % len(rows)
        elif key in (curses.KEY_LEFT, 27, ord("q")):
            return
        elif key in (curses.KEY_ENTER, 10, 13):
            rid, _label = rows[focus]
            if rid == "back":
                return
            if rid == "cache":
                raw = _read_raw_map(config_path)
                if not _vault.vault_configured(raw):
                    pw = _vault_setup_passphrase(stdscr)
                    if pw is None:
                        status = "Cancelled."
                        continue
                    try:
                        new_raw, _k = _vault.bootstrap_vault(
                            raw, pw, cache_minutes=settings.cache_minutes
                        )
                        _write_raw_map(config_path, new_raw)
                        raw = new_raw
                        status = "Vault created."
                    except _vault.VaultError as exc:
                        status = f"Vault setup failed: {exc}"
                        continue
                curses.def_prog_mode()
                curses.endwin()
                try:
                    print()
                    print(f"Current unlock cache: {settings.cache_minutes} minute(s)")
                    raw_in = input("New cache duration in minutes [1–1440]: ").strip()
                    if raw_in:
                        minutes = max(1, min(int(raw_in), 24 * 60))
                        raw = _read_raw_map(config_path)
                        patched = _vault.patch_meta_settings(raw, cache_minutes=minutes)
                        _write_raw_map(config_path, patched)
                        status = f"Cache set to {minutes} minute(s)."
                    else:
                        status = "Cache unchanged."
                except (ValueError, EOFError, KeyboardInterrupt, _vault.VaultError) as exc:
                    status = f"Cache not changed ({exc})."
                finally:
                    curses.reset_prog_mode()
                    _curses_blocking_input(stdscr)
                    stdscr.clear()
                    stdscr.refresh()
                continue
            if rid == "pass":
                raw = _read_raw_map(config_path)
                if not _vault.vault_configured(raw):
                    status = "No vault yet — add a secret or set cache first."
                    continue
                current = _prompt_passphrase_box(
                    stdscr,
                    placeholder="Current passphrase…",
                    hint="Verify current passphrase before changing.",
                )
                if current is None:
                    status = "Cancelled."
                    continue
                new_pw = _vault_setup_passphrase(stdscr)
                if new_pw is None:
                    status = "Cancelled."
                    continue
                try:
                    new_raw, _k = _vault.change_passphrase(raw, current, new_pw)
                    _write_raw_map(config_path, new_raw)
                    status = "Passphrase changed."
                except _vault.WrongPassphrase:
                    status = "Wrong current passphrase — nothing changed."
                except _vault.VaultError as exc:
                    status = f"Could not change passphrase: {exc}"
                continue
            if rid.startswith("act:"):
                ak = rid.split(":", 1)[1]
                raw = _read_raw_map(config_path)
                new_actions = dict(actions)
                new_actions[ak] = not new_actions.get(ak, True)
                try:
                    if not _vault.vault_configured(raw):
                        status = "Create vault first (set cache or add a secret)."
                        continue
                    patched = _vault.patch_meta_settings(raw, actions=new_actions)
                    _write_raw_map(config_path, patched)
                    status = "Action visibility updated for all hosts."
                except _vault.VaultError as exc:
                    status = str(exc)
                continue
    """Compact strip, left-aligned with 2-space indent (not centered). Returns (x0, box_w)."""
    x0 = 2
    text_w = len(UPDATE_BANNER_TEXT)
    box_w = max(text_w, min(40, max(8, term_w - 1 - x0 * 2)))
    box_w = min(box_w, max(0, term_w - 1 - x0))
    return x0, box_w


def _draw_update_banner_row(
    stdscr: "curses._CursesWindow",
    y: int,
    term_w: int,
    *,
    text: Optional[str] = None,
    selected: bool = False,
) -> None:
    """One row of the update strip (empty pad or middle label). Yellow or cyan when selected."""
    x0, box_w = _update_banner_geometry(term_w)
    if box_w <= 0:
        return
    # Idle: black on yellow; selected: same cyan pair as host rows (pair 1)
    attr = (curses.color_pair(1) | curses.A_BOLD) if selected else curses.color_pair(18)
    if text:
        body = text[:box_w]
        pad = max(0, box_w - len(body))
        _safe_add(stdscr, y, x0, body + (" " * pad), attr)
    else:
        _safe_add(stdscr, y, x0, " " * box_w, attr)


def _run_in_app_dir(argv: List[str], *, cwd: Path) -> int:
    """Run a command in APP_DIR; stream output to the terminal. Returns exit code."""
    print(f"$ {' '.join(argv)}")
    try:
        proc = subprocess.run(argv, cwd=str(cwd))
        return int(proc.returncode)
    except OSError as exc:
        print(f"Failed to run {argv[0]}: {exc}", file=sys.stderr)
        return 127


def run_self_update(app_dir: Path = APP_DIR) -> int:
    """
    Update ssh-gui from git in app_dir, then reinstall.

    Prefer `git fetch` + `git pull --ff-only` (never reset --hard).
    If the working tree is dirty, refuse and report — do not discard local changes.
    """
    app_dir = app_dir.resolve()
    print()
    print("=" * 56)
    print(f"  Updating ssh-gui in {app_dir}")
    print("=" * 56)
    print()

    if not (app_dir / ".git").exists():
        print(f"Not a git checkout: {app_dir}", file=sys.stderr)
        print("Clone the repo or update manually.")
        return 1

    # Dirty check — report and stop (no hard reset)
    try:
        st = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(app_dir),
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"git status failed: {exc}", file=sys.stderr)
        return 1
    dirty = (st.stdout or "").strip()
    if dirty:
        print("Working tree is dirty — refusing to update (no reset --hard).")
        print("Commit or stash local changes, then try again.")
        print()
        print(dirty)
        print()
        return 1

    code = _run_in_app_dir(["git", "fetch"], cwd=app_dir)
    if code != 0:
        print(f"git fetch failed (exit {code})", file=sys.stderr)
        return code

    code = _run_in_app_dir(["git", "pull", "--ff-only"], cwd=app_dir)
    if code != 0:
        print(f"git pull --ff-only failed (exit {code})", file=sys.stderr)
        print("Tree may have diverged; resolve manually (no hard reset).")
        return code

    install = app_dir / "install.sh"
    if not install.is_file():
        print(f"Missing {install}", file=sys.stderr)
        return 1
    code = _run_in_app_dir(["./install.sh"], cwd=app_dir)
    if code != 0:
        print(f"install.sh failed (exit {code})", file=sys.stderr)
        return code

    print()
    print("=" * 56)
    print("  Update finished.")
    print("  Restart ssh-gui to load the new code:")
    print("    exit this session (Ctrl+C), then run:  ssh-gui")
    print("=" * 56)
    print()
    return 0


def _fit_cell(text: str, width: int) -> str:
    """Pad or truncate text to an exact column width."""
    if width <= 0:
        return ""
    text = text or ""
    if len(text) <= width:
        return text.ljust(width)
    if width == 1:
        return text[:1]
    return text[: width - 1] + "…"


def _column_widths(servers: List[Server], term_w: int) -> Tuple[int, int, int]:
    """
    Compute name / host / notes column widths for the menu.
    Leading indent (2) + two COL_GAP gaps are reserved outside these widths.
    """
    gaps = COL_GAP_LEN * 2
    usable = max(16, term_w - 1 - 2 - gaps)  # row budget minus indent/gaps
    name_needed = max((len(s.name) for s in servers), default=4)
    host_needed = max((len(s.host) for s in servers), default=4)
    name_w = min(max(name_needed, 8), 24)
    host_w = min(max(host_needed, 12), 32)
    min_notes = 8
    if name_w + host_w > usable - min_notes:
        # Shrink proportionally on narrow terminals
        overflow = name_w + host_w - (usable - min_notes)
        cut_name = min(name_w - 6, overflow // 2)
        name_w -= max(0, cut_name)
        host_w = max(8, host_w - (overflow - max(0, cut_name)))
    notes_w = max(0, usable - name_w - host_w)
    return name_w, host_w, notes_w


def format_server_row(server: Server, name_w: int, host_w: int, notes_w: int) -> str:
    name = _fit_cell(server.name, name_w)
    host = _fit_cell(server.host, host_w)
    notes = _fit_cell(server.notes or "", notes_w) if notes_w > 0 else ""
    if notes_w > 0:
        return f"  {name}{COL_GAP}{host}{COL_GAP}{notes}"
    return f"  {name}{COL_GAP}{host}"


def format_header_row(name_w: int, host_w: int, notes_w: int) -> str:
    name = _fit_cell("NAME", name_w)
    host = _fit_cell("HOST", host_w)
    if notes_w > 0:
        notes = _fit_cell("NOTES", notes_w)
        return f"  {name}{COL_GAP}{host}{COL_GAP}{notes}"
    return f"  {name}{COL_GAP}{host}"


def _safe_add(stdscr: "curses._CursesWindow", y: int, x: int, text: str, attr: int = 0) -> None:
    h, w = stdscr.getmaxyx()
    if y < 0 or y >= h or x >= w - 1:
        return
    try:
        stdscr.addnstr(y, x, text[: max(0, w - 1 - x)], w - 1 - x, attr)
    except curses.error:
        pass


def draw_banner(stdscr: "curses._CursesWindow", term_h: int, term_w: int) -> int:
    """
    Draw white TITLE_ART; gray subtitle shares the last title row, then a blank spacer.
    Returns the next free row index (top of list chrome).
    Falls back to a one-line compact title when the terminal is too short.
    """
    need = BANNER_LINE_COUNT + 3  # banner + header + ≥2 list rows
    use_full = term_h >= need and term_w >= 40

    title_attr = curses.color_pair(4) | curses.A_BOLD
    # Gray: color pair 8; dim further when we fell back to white
    sub_attr = curses.color_pair(8)
    if curses.COLORS < 16:
        sub_attr |= curses.A_DIM

    y = 0
    if not use_full:
        _safe_add(stdscr, y, 0, COMPACT_TITLE[: max(0, term_w - 1)], title_attr)
        return 2  # blank row 1 for spacing

    last_i = len(TITLE_ART) - 1
    for i, line in enumerate(TITLE_ART):
        if i != last_i:
            _safe_add(stdscr, y, 0, line, title_attr)
        else:
            # e.g. "  By Walker #61899      /____/"
            art_tail = line.lstrip()
            _safe_add(stdscr, y, 0, SUBTITLE_TEXT, sub_attr)
            _safe_add(stdscr, y, len(SUBTITLE_TEXT), COL_GAP + art_tail, title_attr)
        y += 1
    y += 1  # blank before list / column header
    return y


def _draw_add_label(stdscr: "curses._CursesWindow", y: int, w: int, selected: bool) -> None:
    """Draw '[+] Add host' with green [+] and white remaining text."""
    prefix = "  "
    plus = "[+]"
    rest = " Add host"
    x = 0
    if selected:
        plus_attr = curses.color_pair(5) | curses.A_BOLD
        rest_attr = curses.color_pair(6) | curses.A_BOLD
        # Fill selection background across the line
        try:
            stdscr.addnstr(y, 0, " " * max(0, w - 1), w - 1, curses.color_pair(1))
        except curses.error:
            pass
    else:
        plus_attr = curses.color_pair(3) | curses.A_BOLD
        rest_attr = curses.color_pair(4)

    try:
        stdscr.addnstr(y, x, prefix[: max(0, w - 1)], w - 1, rest_attr if selected else curses.A_NORMAL)
        x += len(prefix)
        if x < w - 1:
            stdscr.addnstr(y, x, plus[: max(0, w - 1 - x)], w - 1 - x, plus_attr)
            x += len(plus)
        if x < w - 1:
            stdscr.addnstr(y, x, rest[: max(0, w - 1 - x)], w - 1 - x, rest_attr)
    except curses.error:
        pass


# Form field keys / labels. required → red asterisk while empty. secret → mask value.
FORM_FIELDS: List[Tuple[str, str, bool, bool]] = [
    # SSH
    ("name", "Name", True, False),
    ("host", "Host", True, False),
    ("user", "User", True, False),
    ("port", "Port", False, False),
    ("password", "Password", False, True),
    ("identity", "Identity", False, False),
    ("notes", "Notes", False, False),
    # Paths
    ("web_remote", "Web remote", False, False),
    ("web_local", "Web local", False, False),
    # Git
    ("git_user", "Git user", False, False),
    ("git_token", "Git token", False, True),
    # MySQL (optional plaintext; prefer Vendor/Drush when possible)
    ("mysql_host", "DB host", False, False),
    ("mysql_db", "DB name", False, False),
    ("mysql_user", "DB user", False, False),
    ("mysql_pass", "DB pass", False, True),
]
# Section header drawn immediately before this field index (gray group label).
FORM_SECTION_AT: Dict[int, str] = {
    0: "SSH",
    7: "Paths",
    9: "Git",
    11: "MySQL",
}
FORM_LABEL_W = 12
FORM_SECRET_KEYS = frozenset({"password", "git_token", "mysql_pass"})
ACTION_REMOVE = "remove"
ACTION_DISCARD = "discard"
ACTION_SAVE = "save"


def _confirm_dialog(stdscr: "curses._CursesWindow", message: str) -> bool:
    """Simple Enter=yes / Esc=no confirm strip at the bottom."""
    _curses_blocking_input(stdscr)
    h, w = stdscr.getmaxyx()
    prompt = f"{message}  Enter=yes  Esc=no"
    try:
        stdscr.addnstr(
            h - 1,
            0,
            prompt[: max(0, w - 1)].ljust(w - 1),
            w - 1,
            curses.color_pair(2) | curses.A_BOLD,
        )
        stdscr.refresh()
    except curses.error:
        pass
    while True:
        key = _curses_getch(stdscr)
        if key in (curses.KEY_ENTER, 10, 13, ord("y"), ord("Y")):
            return True
        if key in (27, ord("n"), ord("N"), ord("q")):
            return False
        # Ignore arrows / other keys (avoid raw escapes on confirm)


def _commit_field_buf(values: Dict[str, str], key: str, buf: List[str]) -> None:
    text = "".join(buf)
    values[key] = text if key in FORM_SECRET_KEYS else text.strip()


def _build_server_from_values(
    values: Dict[str, str],
    blocked_names: set,
    *,
    remi_php: Optional[str] = None,
) -> Tuple[Optional[Server], Optional[str]]:
    """Validate form values → (Server, None) or (None, error)."""
    name = values["name"].strip()
    host = values["host"].strip()
    user = values["user"].strip()
    port_s = values["port"].strip()
    password = values.get("password", "")
    identity = values.get("identity", "").strip()
    notes = values.get("notes", "").strip()
    web_remote = values.get("web_remote", "").strip()
    web_local = values.get("web_local", "").strip()
    git_user = values.get("git_user", "").strip()
    git_token = values.get("git_token", "")
    mysql_host = values.get("mysql_host", "").strip()
    mysql_db = values.get("mysql_db", "").strip()
    mysql_user = values.get("mysql_user", "").strip()
    mysql_pass = values.get("mysql_pass", "")

    if not name:
        return None, "Name is required."
    if name in blocked_names:
        return None, f"Name '{name}' already exists."
    if not host:
        return None, "Host is required."
    if not user:
        return None, "User is required."
    try:
        port = int(port_s) if port_s else 22
        if port < 1 or port > 65535:
            raise ValueError
    except ValueError:
        return None, "Port must be a number between 1 and 65535."

    return (
        Server(
            name=name,
            host=host,
            user=user,
            password=password or None,
            port=port,
            identity=expand_path(identity) if identity else None,
            notes=notes or None,
            web_remote=web_remote or None,
            web_local=expand_path(web_local) if web_local else None,
            git_user=git_user or None,
            git_token=git_token or None,
            remi_php=remi_php or None,
            mysql_host=mysql_host or None,
            mysql_db=mysql_db or None,
            mysql_user=mysql_user or None,
            mysql_pass=mysql_pass or None,
        ),
        None,
    )


def host_form(
    stdscr: "curses._CursesWindow",
    existing_names: set,
    initial: Optional[Server] = None,
    config_path: Optional[Path] = None,
) -> Optional[Tuple[str, Optional[Server]]]:
    """
    Navigate fields with ↑↓; typing edits the focused field immediately.
    Enter commits the field and moves to the next row (or runs an action).
    Returns ('save', Server), ('remove', None), or None if cancelled.
    """
    # Menu may leave timeout/nodelay on; get_wch then raises "no input".
    _curses_blocking_input(stdscr)
    editing = initial is not None
    if initial:
        values: Dict[str, str] = {
            "name": initial.name,
            "host": initial.host,
            "user": initial.user,
            "port": str(initial.port),
            "password": initial.password or "",
            "identity": _identity_display(initial.identity),
            "notes": initial.notes or "",
            "web_remote": initial.web_remote or "",
            "web_local": _identity_display(initial.web_local),
            "git_user": initial.git_user or "",
            "git_token": initial.git_token or "",
            "mysql_host": initial.mysql_host or "",
            "mysql_db": initial.mysql_db or "",
            "mysql_user": initial.mysql_user or "",
            "mysql_pass": initial.mysql_pass or "",
        }
        blocked_names = set(existing_names) - {initial.name}
        original_name = initial.name
    else:
        values = {key: "" for key, *_ in FORM_FIELDS}
        values["port"] = "22"
        blocked_names = set(existing_names)
        original_name = ""

    # Selectable rows: fields then actions (Save first)
    # Edit → Save + Remove Host; Add → Save + Discard changes
    actions: List[str] = (
        [ACTION_SAVE, ACTION_REMOVE] if editing else [ACTION_SAVE, ACTION_DISCARD]
    )
    n_fields = len(FORM_FIELDS)
    n_items = n_fields + len(actions)
    idx = 0
    error: Optional[str] = None

    # Live buffer for the focused field (typing applies immediately)
    buf: List[str] = list(values[FORM_FIELDS[0][0]])
    pos = len(buf)
    curses.curs_set(1)

    def focus_row(new_idx: int) -> None:
        nonlocal idx, buf, pos
        if idx < n_fields:
            _commit_field_buf(values, FORM_FIELDS[idx][0], buf)
        idx = new_idx % n_items
        if idx < n_fields:
            buf = list(values[FORM_FIELDS[idx][0]])
            pos = len(buf)
            curses.curs_set(1)
        else:
            buf = []
            pos = 0
            curses.curs_set(0)

    while True:
        if config_path is not None and not require_vault_unlock(stdscr, config_path):
            return None
        stdscr.clear()
        h, w = stdscr.getmaxyx()
        title = "Edit host" if editing else "Add host"
        focused_key = FORM_FIELDS[idx][0] if idx < n_fields else ""
        if focused_key == "web_local":
            hint = "↑↓ move  type path  Enter browse folders  Esc cancel"
        else:
            hint = "↑↓ move  type to edit  Enter next/action  Esc cancel"
        _safe_add(stdscr, 0, 0, title, curses.A_BOLD)
        _safe_add(stdscr, 1, 0, hint, curses.color_pair(2))

        label_w = FORM_LABEL_W
        # Section headers at x=2; field rows indented +2 like → actions items
        field_x = 4
        value_x = field_x + label_w + 3  # "    LABEL  " + gap before value
        mark_x = field_x + label_w

        field_top = 3
        cursor_y = field_top
        cursor_x = value_x
        y = field_top
        for i, (key, label, required, secret) in enumerate(FORM_FIELDS):
            section = FORM_SECTION_AT.get(i)
            if section:
                if y >= h - 1:
                    break
                _safe_add(
                    stdscr,
                    y,
                    2,
                    section,
                    curses.color_pair(8) | curses.A_BOLD,
                )
                y += 1
            if y >= h - 1:
                break
            selected = idx == i
            if selected:
                raw_val = "".join(buf)
            else:
                raw_val = values[key]
            display_val = ("*" * len(raw_val)) if secret and raw_val else raw_val
            if key == "port" and not display_val:
                display_val = "22"

            if selected:
                try:
                    stdscr.addnstr(y, 0, " " * max(0, w - 1), w - 1, curses.color_pair(1))
                except curses.error:
                    pass
                lab_attr = curses.color_pair(1) | curses.A_BOLD
                val_attr = curses.color_pair(1) | curses.A_BOLD
                star_attr = curses.color_pair(13) | curses.A_BOLD
            else:
                lab_attr = curses.A_NORMAL
                val_attr = curses.color_pair(4)
                star_attr = curses.color_pair(7) | curses.A_BOLD

            _safe_add(stdscr, y, field_x, _fit_cell(label, label_w), lab_attr)
            needs_star = required and not raw_val.strip()
            if needs_star:
                _safe_add(stdscr, y, mark_x, "*", star_attr)
            else:
                _safe_add(stdscr, y, mark_x, " ", lab_attr if selected else curses.A_NORMAL)

            avail = max(1, w - 1 - value_x)
            if selected:
                view_start = max(0, pos - avail + 1)
                view = display_val[view_start : view_start + avail]
                _safe_add(stdscr, y, value_x, view.ljust(avail)[:avail], val_attr)
                cursor_y = y
                cursor_x = value_x + min(pos - view_start, avail - 1)
            else:
                _safe_add(stdscr, y, value_x, display_val[:avail], val_attr)
            y += 1

        # Blank line, then actions
        action_top = y + 1
        for a_i, action in enumerate(actions):
            y = action_top + a_i
            item_i = n_fields + a_i
            selected = idx == item_i
            if y >= h - 1:
                break
            if action == ACTION_REMOVE:
                mark, rest = "[-]", " Remove Host"
                if selected:
                    try:
                        stdscr.addnstr(y, 0, " " * max(0, w - 1), w - 1, curses.color_pair(9))
                    except curses.error:
                        pass
                    _safe_add(stdscr, y, 2, mark, curses.color_pair(9) | curses.A_BOLD)
                    _safe_add(stdscr, y, 2 + len(mark), rest, curses.color_pair(9) | curses.A_BOLD)
                else:
                    _safe_add(stdscr, y, 2, mark, curses.color_pair(7) | curses.A_BOLD)
                    _safe_add(stdscr, y, 2 + len(mark), rest, curses.color_pair(4))
            elif action == ACTION_DISCARD:
                mark, rest = "[-]", " Discard changes"
                if selected:
                    try:
                        stdscr.addnstr(y, 0, " " * max(0, w - 1), w - 1, curses.color_pair(15))
                    except curses.error:
                        pass
                    _safe_add(stdscr, y, 2, mark, curses.color_pair(15) | curses.A_BOLD)
                    _safe_add(stdscr, y, 2 + len(mark), rest, curses.color_pair(15) | curses.A_BOLD)
                else:
                    _safe_add(stdscr, y, 2, mark, curses.color_pair(14) | curses.A_BOLD)
                    _safe_add(stdscr, y, 2 + len(mark), rest, curses.color_pair(4))
            else:  # SAVE
                mark, rest = "[+]", " Save changes"
                if selected:
                    try:
                        stdscr.addnstr(y, 0, " " * max(0, w - 1), w - 1, curses.color_pair(11))
                    except curses.error:
                        pass
                    _safe_add(stdscr, y, 2, mark, curses.color_pair(11) | curses.A_BOLD)
                    _safe_add(stdscr, y, 2 + len(mark), rest, curses.color_pair(11) | curses.A_BOLD)
                else:
                    _safe_add(stdscr, y, 2, mark, curses.color_pair(3) | curses.A_BOLD)
                    _safe_add(stdscr, y, 2 + len(mark), rest, curses.color_pair(4))

        if error:
            try:
                stdscr.addnstr(
                    h - 1,
                    0,
                    error[: max(0, w - 1)].ljust(w - 1),
                    w - 1,
                    curses.color_pair(7) | curses.A_BOLD,
                )
            except curses.error:
                pass

        if idx < n_fields:
            try:
                stdscr.move(cursor_y, max(0, min(cursor_x, w - 2)))
            except curses.error:
                pass
        stdscr.refresh()

        if config_path is not None:
            ms_left = _vault.get_session().ms_until_lock()
            wake = (
                1000
                if ms_left is None
                else (max(50, min(1000, ms_left)) if ms_left > 0 else 200)
            )
            try:
                stdscr.timeout(wake)
                stdscr.keypad(True)
                key = stdscr.get_wch()
            except curses.error:
                continue
            if not require_vault_unlock(stdscr, config_path):
                return None
        else:
            key = _curses_get_wch(stdscr)

        if key in (curses.KEY_UP,):
            focus_row(idx - 1)
            error = None
        elif key in (curses.KEY_DOWN,):
            focus_row(idx + 1)
            error = None
        elif key == "\x1b":
            return None
        elif key in ("\n", "\r", curses.KEY_ENTER):
            if idx < n_fields:
                key_name = FORM_FIELDS[idx][0]
                _commit_field_buf(values, key_name, buf)
                if key_name == "web_local":
                    # Directory picker owns durable web_local config
                    from host_actions import pick_local_directory

                    _curses_blocking_input(stdscr)
                    start = values["web_local"] or None
                    picked = pick_local_directory(stdscr, start)
                    _curses_blocking_input(stdscr)
                    if picked is not None:
                        values["web_local"] = _identity_display(picked) or picked
                        buf = list(values["web_local"])
                        pos = len(buf)
                    else:
                        buf = list(values["web_local"])
                        pos = len(buf)
                    curses.curs_set(1)
                    error = None
                else:
                    focus_row(idx + 1)
                    error = None
            else:
                action = actions[idx - n_fields]
                if action == ACTION_DISCARD:
                    return None  # cancel add → back to main menu, nothing saved
                if action == ACTION_REMOVE:
                    label = values["name"].strip() or original_name or "this host"
                    if _confirm_dialog(stdscr, f"Remove '{label}'?"):
                        return ("remove", None)
                    error = None
                    curses.curs_set(0)
                elif action == ACTION_SAVE:
                    missing = [
                        label
                        for key, label, required, _s in FORM_FIELDS
                        if required and not values[key].strip()
                    ]
                    if missing:
                        error = f"Required: {', '.join(missing)}"
                        for i, (key, _l, required, _s) in enumerate(FORM_FIELDS):
                            if required and not values[key].strip():
                                focus_row(i)
                                break
                        continue
                    server, err = _build_server_from_values(
                        values,
                        blocked_names,
                        remi_php=(initial.remi_php if initial else None),
                    )
                    if err or server is None:
                        error = err or "Could not save."
                        continue
                    return ("save", server)
        elif idx < n_fields:
            # Immediate inline editing on the focused field
            if key in (curses.KEY_BACKSPACE, "\x7f", "\b"):
                if pos > 0:
                    del buf[pos - 1]
                    pos -= 1
                error = None
            elif key == curses.KEY_LEFT:
                pos = max(0, pos - 1)
            elif key == curses.KEY_RIGHT:
                pos = min(len(buf), pos + 1)
            elif key == curses.KEY_DC:
                if pos < len(buf):
                    del buf[pos]
                error = None
            elif key == curses.KEY_HOME:
                pos = 0
            elif key == curses.KEY_END:
                pos = len(buf)
            elif isinstance(key, str) and key.isprintable():
                buf.insert(pos, key)
                pos += 1
                error = None
        else:
            # On action rows, allow j/k as vim-style navigation
            if key in ("k", "K"):
                focus_row(idx - 1)
                error = None
            elif key in ("j", "J"):
                focus_row(idx + 1)
                error = None
            elif key in ("q", "Q"):
                return None


def add_host_form(
    stdscr: "curses._CursesWindow",
    existing_names: set,
    config_path: Optional[Path] = None,
) -> Optional[Tuple[str, Optional[Server]]]:
    return host_form(
        stdscr, existing_names, initial=None, config_path=config_path
    )


def edit_host_form(
    stdscr: "curses._CursesWindow",
    existing_names: set,
    server: Server,
    config_path: Optional[Path] = None,
) -> Optional[Tuple[str, Optional[Server]]]:
    return host_form(
        stdscr, existing_names, initial=server, config_path=config_path
    )


def menu_loop(config_path: Path, dry_run: bool = False) -> Tuple[str, Optional[Server]]:
    """
    Run the TUI. Returns (action, server):
      ('connect', Server) | ('quit', None)
    """

    def _run(stdscr: "curses._CursesWindow") -> Tuple[str, Optional[Server]]:
        # Cut ESC meta-key wait (default ~1000ms); arrows use keypad codes so they stay instant.
        if hasattr(curses, "set_escdelay"):
            try:
                curses.set_escdelay(25)
            except curses.error:
                pass
        curses.curs_set(0)
        _init_colors()
        # Periodic wake so the background update probe can show the banner without a keypress
        _curses_menu_poll_input(stdscr)
        idx = 0
        search_open = False
        search_query = ""
        update_state = start_update_check(APP_DIR)
        show_update = False
        vault_ready = False

        while True:
            # Gate: migrate plaintext / unlock before inventory secrets are used
            if not vault_ready:
                _curses_blocking_input(stdscr)
                if not ensure_vault_ready(stdscr, config_path):
                    return ("quit", None)
                vault_ready = True
                _curses_menu_poll_input(stdscr)

            # Re-prompt unlock immediately when the in-memory cache expires
            _curses_blocking_input(stdscr)
            if not require_vault_unlock(stdscr, config_path):
                return ("quit", None)
            # Wake before TTL so unlock appears without waiting for a key
            ms_left = _vault.get_session().ms_until_lock()
            if ms_left is not None and 0 < ms_left < _MENU_POLL_MS:
                try:
                    stdscr.timeout(max(50, ms_left))
                except curses.error:
                    _curses_menu_poll_input(stdscr)
            else:
                _curses_menu_poll_input(stdscr)

            try:
                servers = load_servers(config_path)
            except FileNotFoundError:
                # Allow empty/missing: create skeleton so Add host works
                config_path.write_text("{}\n", encoding="utf-8")
                os.chmod(config_path, 0o600)
                servers = []
            except (ValueError, yaml.YAMLError) as exc:
                stdscr.clear()
                stdscr.addstr(0, 0, f"Config error: {exc}")
                stdscr.addstr(2, 0, "Press any key to quit.")
                _curses_getch(stdscr)
                return ("quit", None)
            except _vault.VaultLocked:
                vault_ready = False
                continue

            with update_state.lock:
                if update_state.ready:
                    show_update = update_state.available

            visible_servers = (
                _filter_servers(servers, search_query) if search_open else servers
            )
            items = _menu_items(visible_servers, show_update=show_update)
            if idx >= len(items):
                idx = max(0, len(items) - 1)
            # Visual rows: servers, blank separator (if any servers), add / settings / update
            # Navigation index maps over items only (not the blank line)

            stdscr.clear()
            h, w = stdscr.getmaxyx()
            list_top = draw_banner(stdscr, h, w)

            # Search box between title and table header (only while open)
            if search_open:
                list_top = _draw_search_box(stdscr, list_top, w, search_query)

            name_w, host_w, notes_w = _column_widths(visible_servers, w)
            show_header = bool(visible_servers) and (h - list_top) > 2
            content_top = list_top
            if show_header:
                header = format_header_row(name_w, host_w, notes_w)
                _safe_add(
                    stdscr,
                    list_top,
                    0,
                    header.ljust(min(w - 1, max(len(header), 2))),
                    curses.A_DIM | curses.A_BOLD,
                )
                content_top = list_top + 1

            # Build display rows: (item_index or None for blank, kind)
            # kind: 'server' | 'blank' | 'add' | 'settings' | 'update_gap' | 'update_pad' | 'update'
            display_rows: List[Tuple[Optional[int], str]] = []
            for i, item in enumerate(items):
                if item == ADD_ACTION:
                    if visible_servers:
                        display_rows.append((None, "blank"))
                    display_rows.append((i, "add"))
                elif item == SETTINGS_ACTION:
                    display_rows.append((i, "settings"))
                elif item == UPDATE_ACTION:
                    # 2 blank lines, then 3-row strip (all tied to this selectable item)
                    display_rows.append((None, "update_gap"))
                    display_rows.append((None, "update_gap"))
                    display_rows.append((i, "update_pad"))
                    display_rows.append((i, "update"))
                    display_rows.append((i, "update_pad"))
                else:
                    display_rows.append((i, "server"))

            # Find which display row corresponds to idx for scrolling
            focus_row = next(r for r, (ii, _) in enumerate(display_rows) if ii == idx)
            visible = max(1, h - content_top - 1)
            # Pin bottom when Add host / Settings / Update strip is focused
            if items and items[idx] in (ADD_ACTION, SETTINGS_ACTION, UPDATE_ACTION):
                start_row = max(0, len(display_rows) - visible)
            else:
                start_row = max(
                    0, min(focus_row - visible + 1, len(display_rows) - visible)
                )

            for row_i, (item_i, kind) in enumerate(display_rows[start_row : start_row + visible]):
                y = content_top + row_i
                if y >= h:
                    break
                if kind in ("blank", "update_gap"):
                    continue
                selected = item_i == idx
                if kind == "update_pad":
                    _draw_update_banner_row(stdscr, y, w, selected=selected)
                    continue
                if kind == "update":
                    _draw_update_banner_row(
                        stdscr, y, w, text=UPDATE_BANNER_TEXT, selected=selected
                    )
                    continue
                if kind == "add":
                    _draw_add_label(stdscr, y, w, selected)
                elif kind == "settings":
                    _draw_settings_label(stdscr, y, w, selected)
                else:
                    server = items[item_i]  # type: ignore[index]
                    assert isinstance(server, Server)
                    line = format_server_row(server, name_w, host_w, notes_w)
                    attr = curses.color_pair(1) | curses.A_BOLD if selected else curses.A_NORMAL
                    _safe_add(
                        stdscr,
                        y,
                        0,
                        line.ljust(min(w - 1, max(len(line), 2))),
                        attr,
                    )

            stdscr.refresh()
            try:
                key = stdscr.getch()
            except curses.error:
                _curses_menu_poll_input(stdscr)
                continue
            if key == -1:
                # timeout tick — redraw (may reveal Update banner)
                continue
            n = len(items) if items else 1

            # Esc: clear/close search only — never quit the main list
            if key == 27:
                if search_open:
                    search_open = False
                    search_query = ""
                    idx = 0
                continue

            # Search box input
            if search_open and key in (curses.KEY_BACKSPACE, 127, 8):
                search_query = search_query[:-1]
                idx = 0
                continue
            if 32 <= key <= 126:
                ch = chr(key)
                if search_open:
                    search_query += ch
                    idx = 0
                    continue
                # Closed: keep e/j/k as shortcuts; other printable (incl. q) opens search
                if ch.lower() not in ("e", "j", "k"):
                    search_open = True
                    search_query = ch
                    idx = 0
                    continue

            if key == curses.KEY_UP or (not search_open and key == ord("k")):
                idx = (idx - 1) % n
                continue
            if key == curses.KEY_DOWN or (not search_open and key == ord("j")):
                idx = (idx + 1) % n
                continue
            if key == curses.KEY_RIGHT:
                chosen = items[idx]
                if chosen in (ADD_ACTION, SETTINGS_ACTION, UPDATE_ACTION):
                    continue
                assert isinstance(chosen, Server)
                # Late import avoids circular load at startup
                from host_actions import host_actions_menu

                _curses_blocking_input(stdscr)
                host_actions_menu(stdscr, config_path, chosen)
                _curses_menu_poll_input(stdscr)
                # Reload in case actions patched yaml
                servers = load_servers(config_path)
                items = _menu_items(servers, show_update=show_update)
                # Keep selection on same host name when possible
                for i, it in enumerate(items):
                    if isinstance(it, Server) and it.name == chosen.name:
                        idx = i
                        break
                else:
                    idx = min(idx, max(0, len(items) - 1))
                continue
            elif key in (curses.KEY_ENTER, 10, 13):
                chosen = items[idx]
                if chosen == SETTINGS_ACTION:
                    _curses_blocking_input(stdscr)
                    settings_menu(stdscr, config_path)
                    _curses_menu_poll_input(stdscr)
                    continue
                if chosen == UPDATE_ACTION:
                    # Leave curses, run git ff-only + install.sh, then resume menu
                    curses.def_prog_mode()
                    curses.endwin()
                    try:
                        code = run_self_update(APP_DIR)
                    except KeyboardInterrupt:
                        print("\nUpdate cancelled.")
                        code = 1
                    try:
                        input("Press Enter to return to the menu…")
                    except (EOFError, KeyboardInterrupt):
                        pass
                    curses.reset_prog_mode()
                    _curses_blocking_input(stdscr)
                    _curses_menu_poll_input(stdscr)
                    stdscr.clear()
                    stdscr.refresh()
                    if code == 0:
                        with update_state.lock:
                            update_state.available = False
                            update_state.ready = True
                        show_update = False
                        idx = max(0, len(_menu_items(servers, show_update=False)) - 1)
                    continue
                if chosen == ADD_ACTION:
                    existing = {s.name for s in servers}
                    _curses_blocking_input(stdscr)
                    result = add_host_form(stdscr, existing, config_path=config_path)
                    _curses_menu_poll_input(stdscr)
                    if result is None:
                        continue
                    action, new_server = result
                    if action != "save" or new_server is None:
                        continue
                    try:
                        save_server(config_path, new_server)
                    except ValueError as exc:
                        stdscr.clear()
                        stdscr.addstr(0, 0, f"Could not save: {exc}")
                        _curses_getch(stdscr)
                        _curses_menu_poll_input(stdscr)
                        continue
                    servers = load_servers(config_path)
                    items = _menu_items(servers, show_update=show_update)
                    for i, it in enumerate(items):
                        if isinstance(it, Server) and it.name == new_server.name:
                            idx = i
                            break
                    continue
                assert isinstance(chosen, Server)
                return ("connect", chosen)
            elif key in (ord("e"), ord("E")):
                chosen = items[idx]
                if chosen in (ADD_ACTION, SETTINGS_ACTION, UPDATE_ACTION):
                    continue  # edit only applies to host rows
                assert isinstance(chosen, Server)
                existing = {s.name for s in servers}
                _curses_blocking_input(stdscr)
                result = edit_host_form(
                    stdscr, existing, chosen, config_path=config_path
                )
                _curses_menu_poll_input(stdscr)
                if result is None:
                    continue
                action, edited = result
                if action == "remove":
                    try:
                        delete_server(config_path, chosen.name)
                    except ValueError as exc:
                        stdscr.clear()
                        stdscr.addstr(0, 0, f"Could not remove: {exc}")
                        _curses_getch(stdscr)
                        _curses_menu_poll_input(stdscr)
                        continue
                    servers = load_servers(config_path)
                    items = _menu_items(servers, show_update=show_update)
                    idx = min(idx, max(0, len(items) - 1))
                    continue
                if action != "save" or edited is None:
                    continue
                try:
                    update_server(config_path, chosen.name, edited)
                except ValueError as exc:
                    stdscr.clear()
                    stdscr.addstr(0, 0, f"Could not save: {exc}")
                    _curses_getch(stdscr)
                    _curses_menu_poll_input(stdscr)
                    continue
                servers = load_servers(config_path)
                items = _menu_items(servers, show_update=show_update)
                for i, it in enumerate(items):
                    if isinstance(it, Server) and it.name == edited.name:
                        idx = i
                        break
                continue
            # Quit is Ctrl+C only (caught at top level after curses cleanup).

    return curses.wrapper(_run)


def ensure_vault_ready_cli(config_path: Path) -> int:
    """
    Non-TUI migration/unlock for --list / --connect / --add.
    Returns 0 on success, non-zero on cancel/failure.
    """
    import getpass

    if not config_path.is_file():
        return 0
    try:
        raw = load_raw(config_path)
    except (ValueError, yaml.YAMLError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if _vault.needs_setup(raw):
        print("Plaintext secrets found — create a vault passphrase (confirm twice).")
        while True:
            a = getpass.getpass("New passphrase: ")
            b = getpass.getpass("Confirm passphrase: ")
            if not a:
                print("Passphrase cannot be empty.")
                continue
            if a != b:
                print("Passphrases did not match. Try again.")
                continue
            try:
                new_raw, _k = _vault.bootstrap_vault(raw, a)
                _write_raw_map(config_path, new_raw)
                raw = new_raw
                print("Vault created; secrets encrypted in place.")
                break
            except _vault.VaultError as exc:
                print(f"Vault setup failed: {exc}", file=sys.stderr)
                return 1

    while _vault.needs_unlock(raw):
        typed = getpass.getpass("Unlock passphrase: ")
        if typed == "":
            print("Cancelled.", file=sys.stderr)
            return 1
        try:
            _vault.unlock_raw(raw, typed)
            break
        except _vault.WrongPassphrase:
            print("Wrong passphrase. Try again — nothing was wiped.")
            continue
        except _vault.VaultError as exc:
            print(f"Unlock failed: {exc}", file=sys.stderr)
            return 1

    if _vault.needs_plaintext_sweep(raw) and _vault.get_session().is_unlocked():
        try:
            swept = _vault.migrate_leftover_plaintext(raw)
            _write_raw_map(config_path, swept)
        except _vault.VaultError:
            pass
    return 0


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="ssh-gui",
        description="TUI menu to SSH using a local YAML inventory.",
    )
    p.add_argument(
        "-c",
        "--config",
        type=Path,
        default=DEFAULT_CONFIG,
        help=f"YAML config file (default: {DEFAULT_CONFIG})",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Show the command without running ssh.",
    )
    p.add_argument(
        "--list",
        action="store_true",
        help="List servers and exit (no TUI).",
    )
    p.add_argument(
        "--connect",
        metavar="NAME",
        help="Connect directly to this server name (no menu).",
    )
    p.add_argument(
        "--add",
        action="store_true",
        help="Add a host via prompts (no TUI menu).",
    )
    return p.parse_args(argv)


def add_host_cli(config_path: Path) -> int:
    """Non-TUI prompts to add a host (for scripting / dry terminals)."""
    try:
        existing = {s.name for s in load_servers(config_path)} if config_path.is_file() else set()
    except (ValueError, yaml.YAMLError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    def ask(label: str, default: str = "") -> str:
        suffix = f" [{default}]" if default else ""
        val = input(f"{label}{suffix}: ").strip()
        return val if val else default

    print("Add host (leave optional fields empty to skip)")
    name = ask("Name (unique id)")
    host = ask("Host (IP/hostname)")
    user = ask("User")
    port_s = ask("Port", "22")
    password = ask("Password (optional)")
    identity = ask("Identity key path (optional)")
    notes = ask("Notes (optional)")

    if not name or not host or not user:
        print("Name, host and user are required.", file=sys.stderr)
        return 1
    if name in existing:
        print(f"A host named '{name}' already exists.", file=sys.stderr)
        return 1
    try:
        port = int(port_s)
    except ValueError:
        print("Invalid port.", file=sys.stderr)
        return 1

    server = Server(
        name=name,
        host=host,
        user=user,
        password=password or None,
        port=port,
        identity=expand_path(identity) if identity else None,
        notes=notes or None,
    )
    try:
        save_server(config_path, server)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(f"Saved '{name}' to {config_path}")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    # Must be set before curses.initscr/wrapper reads it (ncurses ESCDELAY).
    os.environ.setdefault("ESCDELAY", "25")

    args = parse_args(argv)

    if args.add:
        code = ensure_vault_ready_cli(args.config)
        if code != 0:
            return code
        return add_host_cli(args.config)

    if args.list:
        if not args.config.is_file():
            print(f"Error: config not found: {args.config}", file=sys.stderr)
            return 1
        code = ensure_vault_ready_cli(args.config)
        if code != 0:
            return code
        try:
            servers = load_servers(args.config)
        except (ValueError, yaml.YAMLError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        for s in servers:
            extra = []
            if s.identity:
                extra.append("key")
            elif s.password:
                extra.append("pass")
            note = f" — {s.notes}" if s.notes else ""
            auth = f" [{', '.join(extra)}]" if extra else ""
            print(f"{s.name}\t{s.user}@{s.host}:{s.port}{auth}{note}")
        return 0

    if args.connect:
        code = ensure_vault_ready_cli(args.config)
        if code != 0:
            return code
        try:
            servers = load_servers(args.config)
        except (FileNotFoundError, ValueError, yaml.YAMLError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        by_name = {s.name: s for s in servers}
        server = by_name.get(args.connect)
        if not server:
            print(f"Unknown server '{args.connect}'.", file=sys.stderr)
            return 1
        return connect(server, dry_run=args.dry_run)

    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print(
            "No TTY. Use --list, --connect NAME, --add, or open an interactive terminal.",
            file=sys.stderr,
        )
        return 1

    try:
        action, chosen = menu_loop(args.config, dry_run=args.dry_run)
    except KeyboardInterrupt:
        return 0
    if action == "quit" or chosen is None:
        return 0
    return connect(chosen, dry_run=args.dry_run)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(0) from None
