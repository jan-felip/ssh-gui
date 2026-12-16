#!/usr/bin/env python3
"""Host actions submenu: runtime ops (git pull/log, rsync, chmod). Config lives in Edit."""

from __future__ import annotations

import curses
import getpass
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import termios
import tty
import urllib.parse
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Set, TextIO, Tuple

import ssh_gui as core

# Preset permission mode applied after upload (and available alone)
PERM_PRESET_DIRS = "755"
PERM_PRESET_FILES = "644"

# Local dump folder under web_local (keep *.sql* out of git — see .gitignore)
DB_DUMPS_SUBDIR = "db-dumps"
_DUMP_NAME_RE = re.compile(r"^[\w.-]+\.sql(\.gz)?$", re.IGNORECASE)
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _suspend_curses(stdscr: "curses._CursesWindow") -> None:
    curses.def_prog_mode()
    curses.endwin()


def _resume_curses(stdscr: "curses._CursesWindow") -> None:
    """Restore TUI after endwin; always re-enable blocking keypad input."""
    curses.reset_prog_mode()
    core._curses_blocking_input(stdscr)
    stdscr.clear()
    stdscr.refresh()


def _getch_blocking(stdscr: "curses._CursesWindow") -> int:
    """Blocking getch shared by actions/pickers; ignores timeout/-1/no-input."""
    return core._curses_getch(stdscr)


def _getch_vault_aware(
    stdscr: "curses._CursesWindow",
    config_path: Path,
) -> Optional[int]:
    """
    getch that wakes when the vault cache TTL ends and re-prompts unlock
    before delivering a key. Returns None if unlock is cancelled (leave section).
    """
    import vault as _vault

    while True:
        if not core.require_vault_unlock(stdscr, config_path):
            return None
        ms_left = _vault.get_session().ms_until_lock()
        wake = (
            1000
            if ms_left is None
            else (max(50, min(1000, ms_left)) if ms_left > 0 else 200)
        )
        try:
            stdscr.timeout(wake)
            stdscr.keypad(True)
            key = stdscr.getch()
        except curses.error:
            key = -1
        if key == -1:
            # TTL wake or idle poll — loop to unlock/redraw
            continue
        if not core.require_vault_unlock(stdscr, config_path):
            return None
        return key


_CANCEL_HINT = "Cancelled. Press Esc or ← to leave the actions menu."
_RUN_KEYS_NOTE = "keys:  Enter to run · Esc / ← in menu to cancel"


def _pause(msg: str = "Press Enter to continue…") -> bool:
    """Wait for Enter; swallow arrow escapes (no ^[[D dump). Ctrl+C cancels."""
    try:
        sys.stdout.write(msg)
        sys.stdout.flush()
        if not sys.stdin.isatty():
            sys.stdin.readline()
            return True
        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        try:
            tty.setcbreak(fd)
            while True:
                ch = sys.stdin.read(1)
                if ch in ("\n", "\r"):
                    sys.stdout.write("\n")
                    sys.stdout.flush()
                    return True
                if ch == "\x03":
                    raise KeyboardInterrupt
                if ch == "\x1b":
                    # Drain CSI / SS3 (arrows) without echoing
                    nxt = sys.stdin.read(1)
                    if nxt == "[":
                        while True:
                            c = sys.stdin.read(1)
                            if not c or c.isalpha() or c == "~":
                                break
                    elif nxt == "O":
                        sys.stdin.read(1)
                # ignore other keys (no echo)
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)
        return True
    except EOFError:
        return True
    except KeyboardInterrupt:
        print(f"\n{_CANCEL_HINT}")
        return False


# ANSI helpers for suspended-curses stdout panels (TTY only).
_ANSI_RST = "\033[0m"
_ANSI_RED = "\033[1;31m"
_ANSI_GREEN = "\033[1;32m"
_ANSI_YELLOW = "\033[1;33m"
_ANSI_CYAN = "\033[1;36m"
_ANSI_CYAN_DIM = "\033[0;36m"
_ANSI_SUCCESS_TAG = "\033[1;30;42m"  # bold black on green

_GIT_FILE_STAT_RE = re.compile(r"\|\s*\d+\s+([+\-]+)\s*$")


def _c(code: str, text: str) -> str:
    if not sys.stdout.isatty():
        return text
    return f"{code}{text}{_ANSI_RST}"


def _colorize_git_pull_line(line: str) -> str:
    """
    Diff colors: + / +++ always green; - / --- always red (never yellow).
    New-file paths/text green; modified paths/text yellow.
    """
    s = line.rstrip("\n")
    stripped = s.lstrip()
    low = stripped.lower()

    # +++ / --- headers and hunk +/- lines — symbol color wins over “modified”
    if stripped.startswith("+++"):
        return _c(_ANSI_GREEN, s)
    if stripped.startswith("---"):
        return _c(_ANSI_RED, s)
    if stripped.startswith("+"):
        return _c(_ANSI_GREEN, s)
    if stripped.startswith("-"):
        return _c(_ANSI_RED, s)

    if "create mode" in low or "new file" in low or "[new branch]" in low:
        return _c(_ANSI_GREEN, s)
    if "delete mode" in low or "deleted file" in low or "deleted branch" in low:
        return _c(_ANSI_RED, s)

    m = _GIT_FILE_STAT_RE.search(stripped)
    if m:
        marks = m.group(1)
        has_plus = "+" in marks
        has_minus = "-" in marks
        # Pure adds → new file (green path); pure deletes → red; both → modified yellow
        if has_plus and not has_minus:
            return _c(_ANSI_GREEN, s)
        if has_minus and not has_plus:
            return _c(_ANSI_RED, s)
        return _c(_ANSI_YELLOW, s)

    if "insertion" in low and "deletion" not in low:
        return _c(_ANSI_GREEN, s)
    if "deletion" in low and "insertion" not in low:
        return _c(_ANSI_RED, s)

    # Modified / other status text (paths, "Updating …", etc.)
    return _c(_ANSI_YELLOW, s)


def _print_git_pull_output(out: str) -> None:
    """Blank/separator lines around colorized git pull output."""
    sep = "-" * 56
    print()
    print(_c(_ANSI_CYAN, sep))
    print()
    text = (out or "").rstrip()
    if not text:
        print(_c(_ANSI_YELLOW, "(no output)"))
    else:
        for line in text.splitlines():
            print(_colorize_git_pull_line(line))
    print()
    print(_c(_ANSI_CYAN, sep))
    print()


def _print_info_panel(title: str, lines: List[str]) -> None:
    """Blank / asterisks / colored info / asterisks / blank — intentional confirm look."""
    bar = "*" * 56
    print()
    print(_c(_ANSI_CYAN, bar))
    print(_c(_ANSI_CYAN, f"  {title}"))
    print(_c(_ANSI_CYAN, bar))
    print()
    for line in lines:
        print(_c(_ANSI_CYAN_DIM, f"  {line}"))
    print()
    print(_c(_ANSI_CYAN, bar))
    print()


def _print_error_panel(title: str, details: List[str], output: str) -> None:
    """Clear RED failure block with pasteable command output."""
    bar = "*" * 56
    print()
    print(_c(_ANSI_RED, bar))
    print(_c(_ANSI_RED, f"  ERROR: {title}"))
    print(_c(_ANSI_RED, bar))
    print()
    for line in details:
        print(_c(_ANSI_RED, f"  {line}"))
    print()
    body = (output or "").rstrip() or "(no command output / stderr captured)"
    print(_c(_ANSI_RED, body))
    print()
    print(_c(_ANSI_RED, bar))
    print()


def _confirm_yn(prompt: str, *, default_yes: bool = False) -> bool:
    """Ask (y/N) or (Y/n). Empty input uses default. Ctrl+C → False (cancel)."""
    suffix = " [Y/n]: " if default_yes else " [y/N]: "
    try:
        ans = input(prompt + suffix).strip().lower()
    except EOFError:
        return default_yes
    except KeyboardInterrupt:
        print(f"\n{_CANCEL_HINT}")
        return False
    if not ans:
        return default_yes
    return ans in ("y", "yes")


def _ssh_target(server: core.Server) -> str:
    return f"{server.user}@{server.host}"


def _ssh_opts(server: core.Server) -> List[str]:
    """ssh options only (no user@host)."""
    opts = ["-p", str(server.port)]
    if server.identity:
        opts.extend(["-i", server.identity])
    elif core.uses_yaml_password(server):
        opts.extend(
            [
                "-o",
                "PreferredAuthentications=password,keyboard-interactive",
                "-o",
                "PubkeyAuthentication=no",
                "-o",
                "NumberOfPasswordPrompts=1",
            ]
        )
    opts.extend(["-o", "StrictHostKeyChecking=accept-new"])
    return opts


def _rsync_ssh_argv(server: core.Server) -> List[str]:
    """
    ssh argv for rsync -e transport.

    Hardened vs interactive SSH:
    - no TTY (rsync protocol must not ride a PTY)
    - ServerAlive* so mid-transfer stalls do not silently die
    - IPQoS=none — macOS default QoS is a known cause of SSH resets
      that surface as openrsync “child exited with status 10” (socket I/O)
    """
    argv = [
        "ssh",
        "-T",
        "-o",
        "RequestTTY=no",
        "-o",
        "ServerAliveInterval=15",
        "-o",
        "ServerAliveCountMax=4",
        "-o",
        "ConnectTimeout=30",
        "-o",
        "IPQoS=none",
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-p",
        str(server.port),
    ]
    if server.identity:
        argv.extend(["-i", server.identity, "-o", "BatchMode=yes"])
    elif core.uses_yaml_password(server):
        argv.extend(
            [
                "-o",
                "PreferredAuthentications=password,keyboard-interactive",
                "-o",
                "PubkeyAuthentication=no",
                "-o",
                "NumberOfPasswordPrompts=1",
            ]
        )
    else:
        argv.extend(["-o", "BatchMode=yes"])
    return argv


def _rsync_ssh_e(server: core.Server) -> str:
    """Shell string for rsync -e."""
    return " ".join(shlex.quote(a) for a in _rsync_ssh_argv(server))


def _rsync_reliability_flags() -> List[str]:
    """I/O + connect timeouts (openrsync and GNU both accept these)."""
    return ["--timeout=120", "--contimeout=30"]


def run_argv(argv: List[str], server: core.Server, interactive: bool = True) -> int:
    """Run argv; auto-type YAML password when needed."""
    password = server.password if core.uses_yaml_password(server) else None
    if password:
        return core.ssh_with_auto_password(argv, password)
    return subprocess.call(argv)


def ssh_remote(server: core.Server, remote_cmd: str, interactive: bool = False) -> int:
    argv = ["ssh", *_ssh_opts(server), _ssh_target(server), remote_cmd]
    if interactive or core.uses_yaml_password(server):
        return run_argv(argv, server, interactive=True)
    return subprocess.call(argv)


def ssh_remote_capture(server: core.Server, remote_cmd: str, timeout: float = 60.0) -> Tuple[int, str]:
    """Run a short remote command and capture stdout+stderr."""
    argv = ["ssh", *_ssh_opts(server), _ssh_target(server), remote_cmd]
    if not core.uses_yaml_password(server):
        try:
            proc = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            out = (proc.stdout or "") + (proc.stderr or "")
            return proc.returncode, out
        except subprocess.TimeoutExpired:
            return 124, "Timed out."

    return _ssh_capture_with_password(argv, server.password or "", timeout)


_remote_sudo_cache: Dict[str, bool] = {}


def _server_cache_key(server: core.Server) -> str:
    return f"{server.user}@{server.host}:{server.port}"


def remote_has_sudo(server: core.Server) -> bool:
    """True when remote `sudo` binary exists (cached per host)."""
    key = _server_cache_key(server)
    if key in _remote_sudo_cache:
        return _remote_sudo_cache[key]
    code, _out = ssh_remote_capture(
        server, "command -v sudo >/dev/null 2>&1", timeout=20.0
    )
    _remote_sudo_cache[key] = code == 0
    return _remote_sudo_cache[key]


def _mark_sudo_missing(server: core.Server) -> None:
    _remote_sudo_cache[_server_cache_key(server)] = False


def _sudo_missing_output(out: str) -> bool:
    low = (out or "").lower()
    return (
        "sudo: not found" in low
        or "sudo: command not found" in low
        or ("command not found" in low and "sudo" in low)
    )


def _can_sudo(server: core.Server) -> bool:
    """sudo -S needs YAML password and a remote sudo binary."""
    return bool(server.password) and remote_has_sudo(server)


def wrap_sudo(remote_cmd: str, password: str) -> str:
    """
    Run remote_cmd via `sudo -S` (password on stdin, quiet prompt).
    Uses bash -lc so pipelines/scripts work.
    """
    return (
        f"printf '%s\\n' {shlex.quote(password)} | "
        f"sudo -S -p '' bash -lc {shlex.quote(remote_cmd)}"
    )


def _looks_like_privilege_failure(code: int, out: str = "") -> bool:
    if code == 0:
        return False
    low = (out or "").lower()
    if _sudo_missing_output(out):
        return False
    # Missing binaries (php/drush) are not privilege errors
    if "command not found" in low or "no such file" in low:
        return False
    needles = (
        "permission denied",
        "operation not permitted",
        "not permitted",
        "access denied",
        "must be root",
        "password is required",
        "a password is required",
        "sudo: ",
    )
    return any(n in low for n in needles)


def ssh_remote_capture_sudo_fallback(
    server: core.Server,
    remote_cmd: str,
    timeout: float = 60.0,
    *,
    always_retry: bool = False,
) -> Tuple[int, str, bool]:
    """
    Try remote_cmd without sudo; on failure retry with sudo -S when available
    (privilege-like errors, or always_retry=True for detect).
    Returns (code, output, used_sudo). Skips sudo when binary is missing.
    """
    code, out = ssh_remote_capture(server, remote_cmd, timeout=timeout)
    if code == 0:
        return code, out, False
    if not _can_sudo(server):
        return code, out, False
    if not always_retry and not _looks_like_privilege_failure(code, out):
        return code, out, False
    assert server.password is not None
    sudo_cmd = wrap_sudo(remote_cmd, server.password)
    code2, out2 = ssh_remote_capture(server, sudo_cmd, timeout=timeout)
    if _sudo_missing_output(out2) or (
        code2 == 127 and "sudo" in (out2 or "").lower()
    ):
        _mark_sudo_missing(server)
        # Keep the original non-sudo failure as the useful result
        return code, out, False
    return code2, out2, True


def ssh_remote_sudo_fallback(
    server: core.Server,
    remote_cmd: str,
    interactive: bool = True,
) -> Tuple[int, bool]:
    """
    Run remote_cmd; if it fails and sudo is available, retry with sudo -S.
    Returns (exit_code, used_sudo).
    """
    code = ssh_remote(server, remote_cmd, interactive=interactive)
    if code == 0:
        return code, False
    if not _can_sudo(server):
        return code, False
    assert server.password is not None
    print("  retrying with sudo -S …")
    sudo_cmd = wrap_sudo(remote_cmd, server.password)
    code2 = ssh_remote(server, sudo_cmd, interactive=interactive)
    return code2, True


def _exit_status_code(status: int) -> int:
    if hasattr(os, "waitstatus_to_exitcode"):
        return os.waitstatus_to_exitcode(status)
    if os.WIFEXITED(status):
        return os.WEXITSTATUS(status)
    if os.WIFSIGNALED(status):
        return 128 + os.WTERMSIG(status)
    return 1


def _drain_pty(master: int) -> bytes:
    import select

    out = b""
    while True:
        r, _, _ = select.select([master], [], [], 0)
        if not r:
            break
        try:
            chunk = os.read(master, 4096)
        except OSError:
            break
        if not chunk:
            break
        out += chunk
    return out


def _ssh_capture_with_password(argv: List[str], password: str, timeout: float) -> Tuple[int, str]:
    """
    Run argv on a PTY, auto-answer the SSH password prompt, capture output.
    Important: on PTY EOF/EIO after the remote command finishes, reap the real
    exit code — do not report timeout (124) just because the master hit EOF.
    """
    import errno
    import pty
    import select
    import signal
    import time

    pid, master = pty.fork()
    if pid == 0:
        try:
            os.execvp(argv[0], argv)
        except OSError:
            os._exit(127)

    buf = b""
    collected = b""
    password_sent = False
    deadline = time.time() + timeout
    timed_out = False
    try:
        while True:
            now = time.time()
            if now >= deadline:
                timed_out = True
                break

            try:
                exited, status = os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                collected += _drain_pty(master)
                return 1, collected.decode("utf-8", errors="replace")
            if exited == pid:
                collected += _drain_pty(master)
                return _exit_status_code(status), collected.decode("utf-8", errors="replace")

            r, _, _ = select.select([master], [], [], 0.2)
            if not r:
                continue
            try:
                data = os.read(master, 4096)
            except OSError as exc:
                if exc.errno == errno.EIO:
                    # Child closed the PTY — fall through to waitpid
                    break
                raise
            if not data:
                # EOF — remote command finished; reap below
                break

            collected += data
            buf += data
            if len(buf) > 8192:
                buf = buf[-4096:]
            if not password_sent and core._HOSTKEY_RE.search(buf):
                os.write(master, b"yes\n")
                buf = b""
            elif not password_sent and core._PASSWORD_RE.search(buf):
                os.write(
                    master,
                    password.encode("utf-8", errors="surrogateescape") + b"\n",
                )
                password_sent = True
                buf = b""

        if timed_out:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass

        # Reap after EOF/EIO/timeout (blocking wait with short grace on timeout)
        try:
            if timed_out:
                # Give process a moment to die after SIGTERM
                end = time.time() + 2
                status = None
                while time.time() < end:
                    exited, status = os.waitpid(pid, os.WNOHANG)
                    if exited == pid:
                        break
                    time.sleep(0.05)
                else:
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except OSError:
                        pass
                    _, status = os.waitpid(pid, 0)
                    collected += _drain_pty(master)
                    return 124, collected.decode("utf-8", errors="replace")
                collected += _drain_pty(master)
                # Timed out waiting for prompt/command — still prefer real code if reaped
                return 124, collected.decode("utf-8", errors="replace")
            _, status = os.waitpid(pid, 0)
            collected += _drain_pty(master)
            return _exit_status_code(status), collected.decode("utf-8", errors="replace")
        except ChildProcessError:
            collected += _drain_pty(master)
            return (124 if timed_out else 1), collected.decode("utf-8", errors="replace")
    finally:
        try:
            os.close(master)
        except OSError:
            pass


def normalize_remote_path(path: str) -> str:
    """Strip whitespace and trailing slashes (keep root '/')."""
    p = (path or "").strip()
    if len(p) > 1:
        p = p.rstrip("/")
    return p


def remote_detect_flags(server: core.Server) -> Tuple[bool, bool]:
    """Return (is_git, has_vendor) for web_remote. Non-sudo first, then sudo -S."""
    if not server.web_remote:
        return False, False
    path = normalize_remote_path(server.web_remote)
    if not path:
        return False, False
    quoted = shlex.quote(path)
    # Prefer explicit checks; .git may be a dir or a gitfile (worktrees).
    cmd = (
        f"git=0; vendor=0; "
        f"if [ -e {quoted}/.git ] || git -C {quoted} rev-parse --is-inside-work-tree >/dev/null 2>&1; "
        f"then git=1; fi; "
        f"if [ -d {quoted}/vendor ]; then vendor=1; fi; "
        f"printf 'GIT=%s VENDOR=%s\\n' \"$git\" \"$vendor\""
    )
    code, out, _sudo = ssh_remote_capture_sudo_fallback(
        server, cmd, always_retry=True
    )
    if code != 0:
        return False, False
    return ("GIT=1" in out), ("VENDOR=1" in out)


def remote_is_git(server: core.Server) -> bool:
    return remote_detect_flags(server)[0]


REMI_PHP_ENABLE_CANDIDATES = tuple(
    f"/opt/remi/php{v}/enable" for v in ("81", "82", "83", "84")
)
_REMI_PHP_RE = re.compile(r"^php8[1-4]$")
_REMI_USING_RE = re.compile(r"Using Remi:\s*source\s+(\S+)")
_DRUSH_SUCCESS_RE = re.compile(r"\[success\]", re.IGNORECASE)


def remi_php_label(enable_path: str) -> str:
    """'/opt/remi/php83/enable' → 'php83'."""
    name = Path(enable_path).parent.name
    return name if _REMI_PHP_RE.match(name) else ""


def remi_enable_for(remi_php: str) -> str:
    return f"/opt/remi/{remi_php}/enable"


def remi_shell_cmd(
    path_q: str,
    shell_after_cd: str,
    *,
    preferred: Optional[str] = None,
    quiet: bool = False,
) -> str:
    """
    Activate Remi PHP as the SSH user (no sudo), then run shell_after_cd.
    Tries: source enable → scl enable → module → direct
    /opt/remi/php8x/root/usr/bin/php on PATH.
    preferred=php83 → that version only; else first existing php81→php84.
    """
    checks = " ".join(shlex.quote(p) for p in REMI_PHP_ENABLE_CANDIDATES)
    preferred_q = shlex.quote(preferred) if preferred and _REMI_PHP_RE.match(preferred) else "''"
    quiet_flag = "1" if quiet else "0"
    # shell_after_cd is embedded as a quoted script for scl/module subshells
    body_q = shlex.quote(shell_after_cd)
    return f"""
set -e
cd {path_q}
QUIET={quiet_flag}
PREFERRED={preferred_q}
announce() {{
  if [ "$QUIET" = "0" ]; then
    echo "Using Remi: $*" >&2
  fi
}}
run_body() {{
  eval {body_q}
}}
pick_label() {{
  if [ -n "$PREFERRED" ] && [ -d "/opt/remi/$PREFERRED" ]; then
    echo "$PREFERRED"
    return 0
  fi
  for f in {checks}; do
    if [ -f "$f" ] || [ -x "$(dirname "$f")/root/usr/bin/php" ]; then
      basename "$(dirname "$f")"
      return 0
    fi
  done
  return 1
}}
label=$(pick_label) || {{
  echo "No Remi PHP found (tried php81–php84 under /opt/remi/)." >&2
  exit 127
}}
enable="/opt/remi/$label/enable"
php_bin="/opt/remi/$label/root/usr/bin/php"
# 1) source enable script (user-level)
if [ -f "$enable" ]; then
  announce "source $enable"
  set +e
  # shellcheck disable=SC1090
  source "$enable"
  src_rc=$?
  set -e
  if [ "$src_rc" -eq 0 ]; then
    run_body
    exit $?
  fi
  echo "Remi source failed (exit $src_rc); trying other methods…" >&2
fi
# 2) scl enable
if command -v scl >/dev/null 2>&1; then
  announce "scl enable $label"
  if scl enable "$label" -- bash -lc {body_q}; then
    exit 0
  fi
fi
# 3) environment module
if command -v module >/dev/null 2>&1; then
  announce "module load $label"
  set +e
  module load "$label" >/dev/null 2>&1
  mod_rc=$?
  set -e
  if [ "$mod_rc" -eq 0 ]; then
    run_body
    exit $?
  fi
fi
# 4) direct Remi php binary on PATH (vendor/bin/drush shebang uses env php)
if [ -x "$php_bin" ]; then
  announce "direct $php_bin"
  export PATH="$(dirname "$php_bin"):$PATH"
  run_body
  exit $?
fi
echo "Remi $label found but could not activate (source/scl/module/direct php)." >&2
exit 127
"""


def remi_drush_cmd(
    path_q: str,
    drush_args: str,
    *,
    preferred: Optional[str] = None,
    quiet: bool = False,
) -> str:
    """Source Remi enable then run vendor/bin/drush <args>."""
    return remi_shell_cmd(
        path_q,
        f"vendor/bin/drush {drush_args}",
        preferred=preferred,
        quiet=quiet,
    )


# Explicit PHP binary + Drush entrypoint (before Remi / sudo).
_PHP84_BIN = "/usr/local/bin/php84"
_DRUSH_PHP = "vendor/bin/drush.php"


def _shell_as_php84_drush(shell_after_cd: str) -> Optional[str]:
    """
    Rewrite vendor/bin/drush → /usr/local/bin/php84 vendor/bin/drush.php.
    Returns None when shell_after_cd has no Drush invocation to rewrite.
    """
    if "vendor/bin/drush" not in shell_after_cd:
        return None
    rewritten = re.sub(
        r"(?<![\w./])vendor/bin/drush(?!\.php)\b",
        f"{_PHP84_BIN} {_DRUSH_PHP}",
        shell_after_cd,
    )
    if rewritten == shell_after_cd:
        return None
    return rewritten


def _safe_dump_stem(server_name: str) -> str:
    return _SAFE_NAME_RE.sub("_", server_name).strip("._") or "host"


def _dump_stamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def _local_dumps_dir(server: core.Server) -> Optional[Path]:
    if not server.web_local:
        return None
    return Path(server.web_local).expanduser().resolve() / DB_DUMPS_SUBDIR


def _is_dump_filename(name: str) -> bool:
    return bool(_DUMP_NAME_RE.match(name))


_RSYNC_PROGRESS_RE = re.compile(
    r"^\s*([\d,]+)\s+(\d+)%\s+(\S+)\s+([\d:]+)(?:\s+\((.+)\))?\s*$"
)
_RSYNC_PROGRESS2_RE = re.compile(
    r"^\s*([\d,]+)\s+(\d+)%\s+(\S+)\s+([\d:]+)\s*$"
)
_RSYNC_TO_CHECK_RE = re.compile(r"to-check=(\d+)/(\d+)")

_rsync_progress2_cached: Optional[bool] = None


def _rsync_supports_progress2() -> bool:
    global _rsync_progress2_cached
    if _rsync_progress2_cached is not None:
        return _rsync_progress2_cached
    try:
        proc = subprocess.run(
            ["rsync", "--help"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        text = (proc.stdout or "") + (proc.stderr or "")
        _rsync_progress2_cached = "progress2" in text
    except (OSError, subprocess.TimeoutExpired):
        _rsync_progress2_cached = False
    return _rsync_progress2_cached


def _progress_bar(pct: int, width: int = 26) -> str:
    pct = max(0, min(100, int(pct)))
    filled = int(round(width * pct / 100))
    return "█" * filled + "░" * (width - filled)


def _rsync_progress_flags() -> List[str]:
    """Prefer overall progress2 on GNU rsync; classic --progress on openrsync."""
    if _rsync_supports_progress2():
        return ["--info=progress2", "--human-readable"]
    return ["--progress", "-h"]


def _rsync_is_noise_line(line: str) -> bool:
    """
    openrsync/SSH chatter that must never become the HUD 'file:' line.
    Typical: rsync(123): warning: child 456 exited with status 10
    """
    s = line.strip()
    if not s:
        return False
    low = s.lower()
    if "exited with status" in low and "child" in low:
        return True
    if re.match(r"^rsync\(\d+\):\s*(warning|error):", low):
        return True
    if low.startswith("rsync: ") or low.startswith("rsync error:"):
        return True
    if low.startswith("warning: ") or low.startswith("error: "):
        return True
    if "connection reset" in low or "broken pipe" in low:
        return True
    if "permission denied" in low and "rsync" in low:
        return True
    return False


def _rsync_socket_glitch(code: int, warnings: List[str]) -> bool:
    """True when exit/warnings look like transient SSH/socket I/O (status 10)."""
    if code == 10:
        return True
    blob = " ".join(warnings).lower()
    return "status 10" in blob or "error in socket" in blob or "connection reset" in blob


def _rsync_term_width() -> int:
    try:
        return max(48, shutil.get_terminal_size((80, 24)).columns)
    except OSError:
        return 80


def _rsync_clip(text: str, width: int) -> str:
    if width <= 0:
        return ""
    if len(text) <= width:
        return text
    if width == 1:
        return "…"
    return "…" + text[-(width - 1) :]


def _colorize_rsync_name_line(line: str) -> str:
    s = line.rstrip("\n")
    stripped = s.lstrip()
    low = stripped.lower()
    if not stripped:
        return s
    if stripped.startswith("sending ") or stripped.startswith("receiving "):
        return _c(_ANSI_CYAN_DIM, s)
    if stripped.startswith("sent ") or stripped.startswith("total size"):
        return _c(_ANSI_CYAN, s)
    if "speedup" in low:
        return _c(_ANSI_CYAN, s)
    if stripped.startswith("deleting ") or low.startswith("*deleting"):
        return _c(_ANSI_RED, s)
    if stripped.startswith(">f+++++++++") or stripped.startswith("<f+++++++++"):
        return _c(_ANSI_GREEN, s)
    if stripped.startswith(">f") or stripped.startswith("<f") or stripped.startswith("c"):
        return _c(_ANSI_YELLOW, s)
    if stripped.startswith("./") or stripped.endswith("/"):
        return _c(_ANSI_CYAN_DIM, s)
    return _c(_ANSI_GREEN, s)


def _iter_rsync_output_chunks(stream: TextIO) -> Iterator[str]:
    """Yield text chunks split on CR/LF (rsync progress rewrites with \\r)."""
    buf = ""
    while True:
        block = stream.read(1024)
        if not block:
            if buf:
                yield buf
            break
        buf += block
        while True:
            m = re.search(r"[\r\n]", buf)
            if not m:
                break
            part, buf = buf[: m.start()], buf[m.end() :]
            if part:
                yield part


def _iter_rsync_read_chunks(read_fn: Callable[[], bytes]) -> Iterator[str]:
    """Like _iter_rsync_output_chunks but for a bytes read() callback (PTY)."""
    buf = ""
    while True:
        raw = read_fn()
        if raw is None:
            if buf:
                yield buf
            break
        if not raw:
            continue
        buf += raw.decode("utf-8", errors="replace")
        while True:
            m = re.search(r"[\r\n]", buf)
            if not m:
                break
            part, buf = buf[: m.start()], buf[m.end() :]
            if part:
                yield part


def _rsync_is_meta_line(line: str) -> bool:
    low = line.lstrip().lower()
    return (
        low.startswith("sending ")
        or low.startswith("receiving ")
        or low.startswith("sent ")
        or low.startswith("total ")
        or "speedup" in low
        or low.startswith("building file list")
        or low.startswith("created directory")
    )


def _rsync_is_progress_line(line: str) -> Optional[re.Match]:
    return _RSYNC_PROGRESS_RE.match(line) or _RSYNC_PROGRESS2_RE.match(line)


def _rsync_parse_progress(
    m: re.Match,
    *,
    direction: str = "upload",
) -> Tuple[int, str, str, str, int]:
    """
    Return (bar_pct, rate, eta, files_extra, file_pct).

    bar_pct uses overall to-check when present, else per-file %.
    direction:
      upload   → fill 0→100 (done/total)
      download → shrink 100→0 (left/total) — sense Walker likes for prod→local
    """
    file_pct = int(m.group(2))
    rate = m.group(3)
    eta = m.group(4)
    extra = ""
    # Default from per-file % until/unless to-check is available
    if direction == "download":
        bar_pct = 100 - file_pct
    else:
        bar_pct = file_pct
    if m.lastindex and m.lastindex >= 5 and m.group(5):
        raw_extra = m.group(5)
        tc = _RSYNC_TO_CHECK_RE.search(raw_extra)
        if tc:
            left = int(tc.group(1))
            total = int(tc.group(2))
            done = max(0, total - left)
            if total > 0:
                if direction == "download":
                    bar_pct = int(round(100.0 * left / total))
                else:
                    bar_pct = int(round(100.0 * done / total))
            extra = f"{done}/{total}"
        else:
            extra = raw_extra.strip()
    bar_pct = max(0, min(100, int(bar_pct)))
    return bar_pct, rate, eta, extra, file_pct


def _rsync_hud_lines(
    *,
    pct: int,
    rate: str,
    eta: str,
    extra: str,
    filename: str,
    width: int,
) -> Tuple[str, str]:
    """Two fixed HUD lines: overall bar+rate, then current file."""
    bar_w = min(28, max(12, width // 4))
    bar = _progress_bar(pct, bar_w)
    rate_s = rate or "—"
    eta_s = eta or "—"
    prog = f"  [{bar}]  {pct:3d}%   {rate_s:>9}   eta {eta_s}"
    if extra:
        prog += f"   {extra}"
    line1 = _c(_ANSI_CYAN, _rsync_clip(prog, width - 1))
    name = filename.strip() if filename.strip() else "…"
    file_plain = f"  file: {name}"
    line2 = _c(_ANSI_GREEN, _rsync_clip(file_plain, width - 1))
    return line1, line2


def _rsync_hud_draw(
    state: Dict[str, Any],
    *,
    pct: int,
    rate: str,
    eta: str,
    extra: str,
    filename: str,
) -> None:
    """Draw/update the fixed 2-line HUD in place (no scroll)."""
    width = _rsync_term_width()
    line1, line2 = _rsync_hud_lines(
        pct=pct, rate=rate, eta=eta, extra=extra, filename=filename, width=width
    )
    if not state.get("drawn"):
        sys.stdout.write(line1 + "\n" + line2 + "\n")
        sys.stdout.flush()
        state["drawn"] = True
        return
    # Move to start of HUD (2 lines up), clear each line, rewrite.
    sys.stdout.write("\033[2A")
    sys.stdout.write("\r\033[K" + line1 + "\n")
    sys.stdout.write("\r\033[K" + line2 + "\n")
    sys.stdout.flush()


def _drive_rsync_hud(
    chunks: Iterator[str],
    *,
    direction: str = "upload",
) -> Tuple[List[str], List[str]]:
    """
    Consume rsync output: keep a fixed progress bar + one current-file line.
    Returns (meta_tail, warnings) — warnings are openrsync/SSH noise filtered
    out of the file line.
    """
    state: Dict[str, Any] = {"drawn": False}
    current_name = ""
    # Download starts "full" (remaining); upload starts empty (filling)
    pct = 100 if direction == "download" else 0
    rate, eta, extra = "—", "—", ""
    meta_tail: List[str] = []
    warnings: List[str] = []
    saw_progress = False
    # Seed empty HUD so the UI is visible before first progress tick
    _rsync_hud_draw(
        state, pct=pct, rate=rate, eta=eta, extra=extra, filename=current_name
    )

    for chunk in chunks:
        line = chunk.rstrip()
        if not line.strip():
            continue
        m = _rsync_is_progress_line(line)
        if m:
            pct, rate, eta, extra, _file_pct = _rsync_parse_progress(
                m, direction=direction
            )
            saw_progress = True
            _rsync_hud_draw(
                state,
                pct=pct,
                rate=rate,
                eta=eta,
                extra=extra,
                filename=current_name,
            )
            continue

        stripped = line.strip()
        if _rsync_is_noise_line(stripped):
            if stripped not in warnings:
                warnings.append(stripped)
            continue
        if _rsync_is_meta_line(stripped):
            # Keep summary for after HUD; ignore list-building chatter mid-run
            low = stripped.lower()
            if (
                low.startswith("sent ")
                or low.startswith("total size")
                or "speedup" in low
            ):
                meta_tail.append(stripped)
            continue

        # Itemize / verbose path → update file line only (no scroll)
        # Strip itemize prefixes like >f.st...... when present
        name = stripped
        if re.match(r"^[<>ch\*].{9}\s+", stripped):
            name = stripped[11:].lstrip() or stripped
        elif stripped.startswith("*deleting "):
            name = stripped
        current_name = name
        _rsync_hud_draw(
            state,
            pct=pct,
            rate=rate,
            eta=eta,
            extra=extra,
            filename=current_name,
        )

    # Final paint: upload ends full; download ends empty
    if state.get("drawn") and saw_progress:
        final_pct = 0 if direction == "download" else 100
        _rsync_hud_draw(
            state,
            pct=final_pct,
            rate=rate,
            eta=eta or "0:00:00",
            extra=extra,
            filename=current_name or "done",
        )
    return meta_tail, warnings


def _run_rsync_pretty_pipe(
    argv: List[str],
    *,
    direction: str = "upload",
) -> Tuple[int, List[str], List[str]]:
    try:
        proc = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=0,
        )
    except OSError as exc:
        print(_c(_ANSI_RED, f"  failed to start rsync: {exc}"))
        return 127, [], []
    assert proc.stdout is not None
    try:
        meta, warnings = _drive_rsync_hud(
            _iter_rsync_output_chunks(proc.stdout), direction=direction
        )
        code = proc.wait()
    except KeyboardInterrupt:
        try:
            proc.terminate()
        except OSError:
            pass
        try:
            proc.wait(timeout=2)
        except Exception:  # noqa: BLE001
            try:
                proc.kill()
            except OSError:
                pass
        raise
    return code, meta, warnings


def _run_rsync_pretty_pty(
    argv: List[str],
    password: str,
    *,
    direction: str = "upload",
) -> Tuple[int, List[str], List[str]]:
    """Password hosts: PTY for SSH auth, same fixed HUD as pipe mode."""
    import errno
    import pty
    import select
    import signal

    pid, master = pty.fork()
    if pid == 0:
        try:
            os.execvp(argv[0], argv)
        except OSError:
            os._exit(127)

    auth_buf = b""
    password_sent = False
    closed = False
    child_status: Optional[int] = None

    def read_fn() -> Optional[bytes]:
        nonlocal auth_buf, password_sent, closed, child_status
        if closed:
            return None
        try:
            exited, status = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            closed = True
            return None
        if exited == pid:
            child_status = status
            leftover = _drain_pty(master)
            closed = True
            return leftover if leftover else None

        r, _, _ = select.select([master], [], [], 0.2)
        if not r:
            return b""
        try:
            data = os.read(master, 4096)
        except OSError as exc:
            if exc.errno == errno.EIO:
                closed = True
                return None
            raise
        if not data:
            closed = True
            return None

        auth_buf += data
        if len(auth_buf) > 8192:
            auth_buf = auth_buf[-4096:]
        if not password_sent and core._HOSTKEY_RE.search(auth_buf):
            os.write(master, b"yes\n")
            auth_buf = b""
        elif not password_sent and core._PASSWORD_RE.search(auth_buf):
            os.write(
                master,
                password.encode("utf-8", errors="surrogateescape") + b"\n",
            )
            password_sent = True
            auth_buf = b""
        return data

    meta: List[str] = []
    warnings: List[str] = []
    try:
        meta, warnings = _drive_rsync_hud(
            _iter_rsync_read_chunks(read_fn), direction=direction
        )
    except KeyboardInterrupt:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
        raise
    finally:
        try:
            os.close(master)
        except OSError:
            pass

    if child_status is None:
        try:
            _exited, child_status = os.waitpid(pid, 0)
        except ChildProcessError:
            return 1, meta, warnings
    return _exit_status_code(child_status), meta, warnings


def _run_rsync_once(
    argv: List[str],
    server: core.Server,
    *,
    direction: str,
) -> Tuple[int, List[str], List[str]]:
    if core.uses_yaml_password(server):
        assert server.password is not None
        return _run_rsync_pretty_pty(
            argv, server.password, direction=direction
        )
    return _run_rsync_pretty_pipe(argv, direction=direction)


def run_rsync_pretty(
    argv: List[str],
    server: core.Server,
    *,
    direction: str = "upload",
) -> int:
    """
    Run rsync with a fixed 2-line HUD: overall progress bar (+ rate/eta) and
    one current-file line updated in place (no per-file scroll dump).
    Password hosts use PTY auth with the same HUD.

    direction: "upload" fills the bar; "download" shrinks it (prod→local).
    Retries once on transient SSH/socket status 10 (common on macOS openrsync).
    """
    if direction not in ("upload", "download"):
        direction = "upload"
    print()
    print(_c(_ANSI_CYAN, "-" * 56))
    print(_c(_ANSI_CYAN_DIM, "  overall progress (bar + rate) · current file on line below"))
    print(_c(_ANSI_CYAN, "-" * 56))

    meta: List[str] = []
    warnings: List[str] = []
    try:
        code, meta, warnings = _run_rsync_once(argv, server, direction=direction)
        if code != 0 and _rsync_socket_glitch(code, warnings):
            print()
            print(
                _c(
                    _ANSI_YELLOW,
                    "  SSH/socket glitch (status 10). Retrying once…",
                )
            )
            print(_c(_ANSI_CYAN, "-" * 56))
            code2, meta2, warn2 = _run_rsync_once(
                argv, server, direction=direction
            )
            # Prefer second attempt outcome; keep unique warnings
            code = code2
            if meta2:
                meta = meta2
            for w in warn2:
                if w not in warnings:
                    warnings.append(w)
    except KeyboardInterrupt:
        print(f"\n{_CANCEL_HINT}")
        raise

    print(_c(_ANSI_CYAN, "-" * 56))
    for line in meta:
        print(_colorize_rsync_name_line(line))
    for w in warnings:
        print(_c(_ANSI_YELLOW, f"  ! {w}"))
    if code == 0:
        print()  # blank row above success
        _print_success_line("[success] rsync finished")
        if any("status 10" in w.lower() for w in warnings):
            print(
                _c(
                    _ANSI_CYAN_DIM,
                    "  note: openrsync reported a transient SSH child warning; "
                    "transfer completed OK",
                )
            )
    else:
        print(_c(_ANSI_RED, f"  rsync exit: {code}"))
        if _rsync_socket_glitch(code, warnings):
            print(
                _c(
                    _ANSI_YELLOW,
                    "  hint: status 10 = SSH/socket I/O (macOS openrsync). "
                    "Check network; IPQoS/keepalive flags are already set.",
                )
            )
    print()
    return code


def _rsync_file(
    server: core.Server,
    *,
    src: str,
    dest: str,
) -> int:
    """rsync a single file (src/dest may be local paths or user@host:path)."""
    argv = [
        "rsync",
        "-avz",
        *_rsync_reliability_flags(),
        *_rsync_progress_flags(),
        "-e",
        _rsync_ssh_e(server),
        src,
        dest,
    ]
    # Heuristic: remote in src → download; remote in dest → upload
    direction = "download" if "@" in src.split(":", 1)[0] else "upload"
    return run_rsync_pretty(argv, server, direction=direction)


def _exec_vendor_shell(
    server: core.Server,
    path: str,
    shell_after_cd: str,
    *,
    config_path: Optional[Path] = None,
    timeout: float = 600.0,
) -> Tuple[core.Server, int, str, bool]:
    """
    Run shell_after_cd in web_remote.

    Chain (sudo skipped when missing):
      plain → php84+drush.php (when Drush) → cached Remi (user) → Remi probe
      → same steps with sudo -S only if sudo exists + YAML password.

    Returns (server, code, output, used_remi).
    """
    path_q = shlex.quote(path)
    plain_cmd = f"cd {path_q} && {shell_after_cd}"
    php84_shell = _shell_as_php84_drush(shell_after_cd)
    php84_cmd = f"cd {path_q} && {php84_shell}" if php84_shell else None
    cached = server.remi_php if (server.remi_php and _REMI_PHP_RE.match(server.remi_php)) else None
    used_remi = False
    remi_enable_used = ""
    out = ""
    code = 1

    def _run(cmd: str, *, try_sudo: bool) -> Tuple[int, str]:
        if try_sudo:
            c, o, _s = ssh_remote_capture_sudo_fallback(
                server, cmd, timeout=timeout, always_retry=True
            )
            return c, o
        return ssh_remote_capture(server, cmd, timeout=timeout)

    def _try_remi(*, preferred: Optional[str], quiet: bool, try_sudo: bool) -> Tuple[int, str]:
        cmd = remi_shell_cmd(
            path_q, shell_after_cd, preferred=preferred, quiet=quiet
        )
        return _run(cmd, try_sudo=try_sudo)

    def _try_php84(*, try_sudo: bool) -> Tuple[int, str]:
        assert php84_cmd is not None
        return _run(php84_cmd, try_sudo=try_sudo)

    # Pass 1: user-level only (no sudo)
    # Order: plain → php84+drush.php → Remi (cached then probe)
    code, out1 = _run(plain_cmd, try_sudo=False)
    if code == 0:
        out = out1
        used_remi = False
        remi_enable_used = ""
    else:
        fail_lines = [ln for ln in (out1 or "").splitlines() if ln.strip()]
        if php84_cmd:
            fail_lines.append(
                f"retrying {_PHP84_BIN} {_DRUSH_PHP} (before Remi)…"
            )
            _print_red_block(fail_lines)
            code, out2 = _try_php84(try_sudo=False)
            if code == 0:
                out = out2
                used_remi = False
                remi_enable_used = ""
            else:
                fail_lines = [ln for ln in (out2 or "").splitlines() if ln.strip()]
                fail_lines.append(
                    "retrying Remi php81–84 (source / scl / module / direct php)…"
                )
                _print_red_block(fail_lines)
                if cached:
                    code, out = _try_remi(
                        preferred=cached, quiet=True, try_sudo=False
                    )
                    used_remi = True
                    remi_enable_used = remi_enable_for(cached)
                    if code != 0:
                        code, out = _try_remi(
                            preferred=None, quiet=False, try_sudo=False
                        )
                        remi_enable_used = (
                            _parse_remi_enable_used(out) or remi_enable_used
                        )
                else:
                    code, out = _try_remi(
                        preferred=None, quiet=False, try_sudo=False
                    )
                    used_remi = True
                    remi_enable_used = _parse_remi_enable_used(out)
        else:
            fail_lines.append(
                "retrying Remi php81–84 (source / scl / module / direct php)…"
            )
            _print_red_block(fail_lines)
            if cached:
                code, out = _try_remi(preferred=cached, quiet=True, try_sudo=False)
                used_remi = True
                remi_enable_used = remi_enable_for(cached)
                if code != 0:
                    code, out = _try_remi(
                        preferred=None, quiet=False, try_sudo=False
                    )
                    remi_enable_used = (
                        _parse_remi_enable_used(out) or remi_enable_used
                    )
            else:
                code, out = _try_remi(preferred=None, quiet=False, try_sudo=False)
                used_remi = True
                remi_enable_used = _parse_remi_enable_used(out)

    # Pass 2: sudo only when still failing and sudo is actually available
    # Same order: plain → php84 → Remi
    if code != 0 and _can_sudo(server):
        _print_red_block(
            ["User-level attempts failed; retrying with sudo -S …"]
        )
        code, out1 = _run(plain_cmd, try_sudo=True)
        if code == 0:
            out = out1
            used_remi = False
            remi_enable_used = ""
        else:
            if php84_cmd:
                code, out2 = _try_php84(try_sudo=True)
                if code == 0:
                    out = out2
                    used_remi = False
                    remi_enable_used = ""
                else:
                    if cached:
                        code, out = _try_remi(
                            preferred=cached, quiet=True, try_sudo=True
                        )
                        used_remi = True
                        remi_enable_used = remi_enable_for(cached)
                    if code != 0:
                        code, out = _try_remi(
                            preferred=None, quiet=False, try_sudo=True
                        )
                        used_remi = True
                        remi_enable_used = (
                            _parse_remi_enable_used(out) or remi_enable_used
                        )
            else:
                if cached:
                    code, out = _try_remi(
                        preferred=cached, quiet=True, try_sudo=True
                    )
                    used_remi = True
                    remi_enable_used = remi_enable_for(cached)
                if code != 0:
                    code, out = _try_remi(
                        preferred=None, quiet=False, try_sudo=True
                    )
                    used_remi = True
                    remi_enable_used = (
                        _parse_remi_enable_used(out) or remi_enable_used
                    )

    if code == 0 and used_remi and remi_enable_used:
        label = remi_php_label(remi_enable_used)
        if label:
            server = _persist_remi_php(config_path, server, label)
    return server, code, out, used_remi


def _print_red_block(lines: List[str]) -> None:
    """Failed-attempt lines in red, then a blank line under the block."""
    for line in lines:
        text = line.rstrip("\n")
        if text.strip():
            print(_c(_ANSI_RED, text))
    print()


def _print_success_line(line: str) -> None:
    """[success] black on green; rest of line uses default terminal colors."""
    text = line.rstrip("\n")
    m = _DRUSH_SUCCESS_RE.search(text)
    if not m:
        print(text)
        return
    before = text[: m.start()]
    tag = text[m.start() : m.end()]
    after = text[m.end() :]
    if not sys.stdout.isatty():
        print(text)
        return
    print(f"{before}{_ANSI_SUCCESS_TAG}{tag}{_ANSI_RST}{after}")


def _print_drush_output_line(line: str, *, quiet: bool = False) -> None:
    text = line.rstrip("\n")
    if not text.strip():
        return
    if _REMI_USING_RE.search(text):
        if quiet:
            return
        print(_c(_ANSI_YELLOW, text))
        return
    if _DRUSH_SUCCESS_RE.search(text):
        _print_success_line(text)
        return
    if quiet:
        return
    print(text)


def _parse_remi_enable_used(out: str) -> str:
    """Return enable path or empty; also accepts scl/direct announce lines."""
    for line in (out or "").splitlines():
        m = _REMI_USING_RE.search(line)
        if m:
            token = m.group(1).strip()
            if token.startswith("/opt/remi/") and token.endswith("/enable"):
                return token
            # "direct /opt/remi/php83/root/usr/bin/php"
            m_php = re.search(r"/opt/remi/(php8[1-4])/", token)
            if m_php:
                return remi_enable_for(m_php.group(1))
        # "Using Remi: scl enable php83" / "module load php83" / "source /opt/..."
        m_lab = re.search(
            r"Using Remi:.*\b(php8[1-4])\b", line, re.IGNORECASE
        )
        if m_lab:
            return remi_enable_for(m_lab.group(1).lower())
        for cand in REMI_PHP_ENABLE_CANDIDATES:
            if cand in line and "Using Remi" in line:
                return cand
    return ""


def _success_lines_from(out: str, title: str) -> List[str]:
    found = [ln for ln in (out or "").splitlines() if _DRUSH_SUCCESS_RE.search(ln)]
    if found:
        return found
    return [f"[success] {title} finished."]


def _persist_remi_php(
    config_path: Optional[Path],
    server: core.Server,
    remi_php: str,
) -> core.Server:
    if not remi_php or not config_path:
        return server
    if server.remi_php == remi_php:
        return server
    updated = replace(server, remi_php=remi_php)
    try:
        core.update_server(config_path, server.name, updated)
    except Exception:  # noqa: BLE001
        return server
    return updated


def action_drush(
    server: core.Server,
    title: str,
    drush_args: str,
    config_path: Optional[Path] = None,
) -> core.Server:
    """Run vendor/bin/drush <args> in web_remote (php84 → Remi → sudo)."""
    if not server.web_remote:
        return server
    path = normalize_remote_path(server.web_remote)
    cached = server.remi_php if (server.remi_php and _REMI_PHP_RE.match(server.remi_php)) else None
    quiet = bool(cached)
    has_sudo = _can_sudo(server)

    note = (
        f"note:  plain → {_PHP84_BIN} {_DRUSH_PHP} → "
        + (f"Remi {cached} (cached) → Remi probe" if cached else "Remi php81–84")
    )
    if has_sudo:
        note += " → sudo -S last"
    else:
        note += " · no sudo on host (skipped)"

    _print_info_panel(
        title,
        [
            f"host:  {server.label}",
            f"path:  {path}",
            f"cmd:   vendor/bin/drush {drush_args}",
            note,
            _RUN_KEYS_NOTE,
        ],
    )
    if not _pause("Press Enter to run…"):
        return server
    print()  # blank after first Press Enter

    try:
        server, code, out, used_remi = _exec_vendor_shell(
            server,
            path,
            f"vendor/bin/drush {drush_args}",
            config_path=config_path,
            timeout=180.0,
        )
    except KeyboardInterrupt:
        print(f"\n{_CANCEL_HINT}")
        return server

    if code == 0:
        if quiet and used_remi:
            for line in _success_lines_from(out, title):
                _print_success_line(line)
        else:
            for line in (out or "").splitlines():
                _print_drush_output_line(line, quiet=False)
            if not any(_DRUSH_SUCCESS_RE.search(ln) for ln in (out or "").splitlines()):
                _print_success_line(f"[success] {title} finished.")
        print()  # blank before final Press Enter
        _pause()
        return server

    for line in (out or "").splitlines():
        _print_drush_output_line(line, quiet=False)
    _print_error_panel(
        f"{title} failed",
        [
            f"host: {server.label}",
            f"path: {path}",
            f"exit: {code}",
            f"cmd:  vendor/bin/drush {drush_args}",
            "Tried: plain → php84+drush.php → Remi (source/scl/module/direct php)"
            + (" → sudo -S" if has_sudo else " (sudo skipped — not installed)"),
            "Copy the output below for debugging.",
        ],
        out,
    )
    print()
    _pause("Press Enter to return…")
    return server


def pick_dump_source(stdscr: "curses._CursesWindow") -> Optional[str]:
    """Pick Local / Remote dump. Returns 'local', 'remote', or None."""
    options = [
        ("local", "Local dump (.sql / .sql.gz)"),
        ("remote", "Remote dump on host"),
        ("cancel", "← Cancel"),
    ]
    focus = 0
    curses.curs_set(0)
    while True:
        stdscr.clear()
        h, w = stdscr.getmaxyx()
        core._safe_add(stdscr, 0, 2, "Database import — pick dump source", curses.A_BOLD)
        core._safe_add(
            stdscr,
            1,
            2,
            "↑↓ move · Enter select · Esc cancel",
            curses.color_pair(2),
        )
        for i, (_id, label) in enumerate(options):
            y = 3 + i
            selected = i == focus
            if selected:
                try:
                    stdscr.addnstr(y, 0, " " * max(0, w - 1), w - 1, curses.color_pair(1))
                except curses.error:
                    pass
                attr = curses.color_pair(1) | curses.A_BOLD
            else:
                attr = curses.A_NORMAL
            core._safe_add(stdscr, y, 2, label[: max(0, w - 3)], attr)
        stdscr.refresh()
        key = _getch_blocking(stdscr)
        if key in (curses.KEY_UP, ord("k")):
            focus = (focus - 1) % len(options)
        elif key in (curses.KEY_DOWN, ord("j")):
            focus = (focus + 1) % len(options)
        elif key in (27,):
            return None
        elif key in (curses.KEY_ENTER, 10, 13):
            chosen = options[focus][0]
            return None if chosen == "cancel" else chosen


def pick_local_dump_file(
    stdscr: "curses._CursesWindow",
    start: Optional[str] = None,
) -> Optional[str]:
    """Browse local dirs; Enter on .sql/.sql.gz selects the file."""
    cwd = Path(start or Path.home()).expanduser().resolve()
    if not cwd.is_dir():
        cwd = Path.home()
    idx = 0
    curses.curs_set(0)

    while True:
        try:
            dirs = sorted(
                [p for p in cwd.iterdir() if p.is_dir() and not p.name.startswith(".")],
                key=lambda p: p.name.lower(),
            )
            dumps = sorted(
                [
                    p
                    for p in cwd.iterdir()
                    if p.is_file() and _is_dump_filename(p.name)
                ],
                key=lambda p: p.name.lower(),
            )
        except PermissionError:
            dirs, dumps = [], []

        rows: List[Tuple[str, Optional[Path], str]] = []
        if cwd.parent != cwd:
            rows.append(("[..]", cwd.parent, "dir"))
        for p in dirs:
            rows.append((p.name + "/", p, "dir"))
        for p in dumps:
            rows.append((p.name, p, "file"))

        stdscr.clear()
        h, w = stdscr.getmaxyx()
        core._safe_add(stdscr, 0, 0, "Pick local dump (.sql / .sql.gz)", curses.A_BOLD)
        core._safe_add(
            stdscr,
            1,
            0,
            "↑↓ move · Enter open/select · ← up · Esc cancel",
            curses.color_pair(2),
        )
        core._safe_add(stdscr, 2, 0, str(cwd)[: max(0, w - 1)], curses.A_DIM)

        if not rows:
            core._safe_add(stdscr, 4, 2, "(no folders or dumps here)", curses.A_DIM)

        top = 4
        visible = max(1, h - top - 1)
        idx = max(0, min(idx, max(0, len(rows) - 1)))
        start_i = max(0, min(idx - visible + 1, max(0, len(rows) - visible)))
        for row_i, (label, _path, _kind) in enumerate(rows[start_i : start_i + visible]):
            y = top + row_i
            selected = (start_i + row_i) == idx
            attr = curses.color_pair(1) | curses.A_BOLD if selected else curses.A_NORMAL
            if selected:
                try:
                    stdscr.addnstr(y, 0, " " * max(0, w - 1), w - 1, curses.color_pair(1))
                except curses.error:
                    pass
            core._safe_add(stdscr, y, 2, label[: max(0, w - 3)], attr)

        stdscr.refresh()
        key = _getch_blocking(stdscr)
        if not rows:
            if key in (27, ord("q"), curses.KEY_LEFT):
                if cwd.parent != cwd:
                    cwd = cwd.parent
                    idx = 0
                else:
                    return None
            continue
        if key in (curses.KEY_UP, ord("k")):
            idx = (idx - 1) % len(rows)
        elif key in (curses.KEY_DOWN, ord("j")):
            idx = (idx + 1) % len(rows)
        elif key in (curses.KEY_LEFT,):
            if cwd.parent != cwd:
                cwd = cwd.parent
                idx = 0
        elif key in (27, ord("q")):
            return None
        elif key in (curses.KEY_ENTER, 10, 13):
            _label, path, kind = rows[idx]
            if path is None:
                continue
            if kind == "dir":
                cwd = path
                idx = 0
            else:
                return str(path)


def _remote_list_entries(
    server: core.Server, remote_dir: str
) -> Tuple[int, List[Tuple[str, str]]]:
    """List remote dir → (code, [(name, 'dir'|'file'), ...]). Dumps + dirs only."""
    path_q = shlex.quote(remote_dir)
    # Portable listing (no GNU find -printf). Emits name<TAB>d|f
    cmd = f"""
d={path_q}
if [ ! -d "$d" ]; then
  echo "NOTDIR" >&2
  exit 2
fi
python3 -c 'import os,sys
root=sys.argv[1]
for name in sorted(os.listdir(root), key=str.lower):
  if name.startswith("."): continue
  p=os.path.join(root,name)
  print(name+"\\t"+("d" if os.path.isdir(p) else "f"))
' "$d" 2>/dev/null || {{
  for p in "$d"/* "$d"/.[!.]* "$d"/..?*; do
    [ -e "$p" ] || continue
    n=$(basename "$p")
    case "$n" in .|..) continue ;; esac
    if [ -d "$p" ]; then printf '%s\\td\\n' "$n"
    elif [ -f "$p" ]; then printf '%s\\tf\\n' "$n"
    fi
  done
}}
"""
    code, out, _sudo = ssh_remote_capture_sudo_fallback(
        server, cmd, timeout=60.0, always_retry=True
    )
    if code != 0:
        return code, []
    entries: List[Tuple[str, str]] = []
    for line in (out or "").splitlines():
        line = line.strip()
        if not line or "\t" not in line:
            continue
        name, kind = line.split("\t", 1)
        name = name.strip()
        if not name or name.startswith("."):
            continue
        if kind.startswith("d"):
            entries.append((name, "dir"))
        elif kind.startswith("f") and _is_dump_filename(name):
            entries.append((name, "file"))
    entries.sort(key=lambda t: (0 if t[1] == "dir" else 1, t[0].lower()))
    return 0, entries


def pick_remote_dump_file(
    stdscr: "curses._CursesWindow",
    server: core.Server,
    start: Optional[str] = None,
) -> Optional[str]:
    """Browse remote dirs over SSH; Enter selects a .sql/.sql.gz file."""
    cwd = normalize_remote_path(start or "/tmp") or "/tmp"
    idx = 0
    status = ""
    curses.curs_set(0)

    while True:
        code, entries = _remote_list_entries(server, cwd)
        if code != 0:
            status = f"List failed (exit {code}). ← up or Esc."
            entries = []
        else:
            status = ""

        rows: List[Tuple[str, Optional[str], str]] = []
        parent = str(Path(cwd).parent) if cwd not in ("/", "") else None
        if parent and parent != cwd:
            rows.append(("[..]", parent, "dir"))
        for name, kind in entries:
            label = name + ("/" if kind == "dir" else "")
            path = cwd.rstrip("/") + "/" + name if cwd != "/" else "/" + name
            rows.append((label, path, kind))

        stdscr.clear()
        h, w = stdscr.getmaxyx()
        core._safe_add(stdscr, 0, 0, "Pick remote dump (.sql / .sql.gz)", curses.A_BOLD)
        core._safe_add(
            stdscr,
            1,
            0,
            "↑↓ move · Enter open/select · ← up · Esc cancel",
            curses.color_pair(2),
        )
        core._safe_add(stdscr, 2, 0, f"{server.label}:{cwd}"[: max(0, w - 1)], curses.A_DIM)
        if status:
            core._safe_add(stdscr, 3, 0, status[: max(0, w - 1)], curses.color_pair(7))

        top = 5
        visible = max(1, h - top - 1)
        idx = max(0, min(idx, max(0, len(rows) - 1)))
        start_i = max(0, min(idx - visible + 1, max(0, len(rows) - visible)))
        if not rows:
            core._safe_add(stdscr, top, 2, "(empty — no dumps/dirs)", curses.A_DIM)
        for row_i, (label, _path, _kind) in enumerate(rows[start_i : start_i + visible]):
            y = top + row_i
            selected = (start_i + row_i) == idx
            attr = curses.color_pair(1) | curses.A_BOLD if selected else curses.A_NORMAL
            if selected:
                try:
                    stdscr.addnstr(y, 0, " " * max(0, w - 1), w - 1, curses.color_pair(1))
                except curses.error:
                    pass
            core._safe_add(stdscr, y, 2, label[: max(0, w - 3)], attr)

        stdscr.refresh()
        key = _getch_blocking(stdscr)
        if not rows:
            if key in (27, ord("q")):
                return None
            if key in (curses.KEY_LEFT,) and parent:
                cwd = parent
                idx = 0
            continue
        if key in (curses.KEY_UP, ord("k")):
            idx = (idx - 1) % len(rows)
        elif key in (curses.KEY_DOWN, ord("j")):
            idx = (idx + 1) % len(rows)
        elif key in (curses.KEY_LEFT,):
            if parent:
                cwd = parent
                idx = 0
        elif key in (27, ord("q")):
            return None
        elif key in (curses.KEY_ENTER, 10, 13):
            _label, path, kind = rows[idx]
            if not path:
                continue
            if kind == "dir":
                cwd = path
                idx = 0
            else:
                return path


def _mysql_creds_from_server(server: core.Server) -> Optional[Dict[str, str]]:
    """Build runtime creds from YAML fields when user+db are set."""
    if not server.mysql_user or not server.mysql_db:
        return None
    return {
        "host": (server.mysql_host or "127.0.0.1").strip() or "127.0.0.1",
        "port": "3306",
        "username": server.mysql_user,
        "database": server.mysql_db,
        "password": server.mysql_pass or "",
    }


def _prompt_mysql_creds_manual(
    defaults: Optional[Dict[str, str]] = None,
) -> Optional[Dict[str, str]]:
    """Interactive MySQL connection. Prefills from defaults/YAML when present."""
    d = defaults or {}
    def_host = (d.get("host") or "127.0.0.1").strip() or "127.0.0.1"
    def_port = (d.get("port") or "3306").strip() or "3306"
    def_user = (d.get("username") or "").strip()
    def_db = (d.get("database") or "").strip()
    has_pass = bool(d.get("password"))

    print("MySQL credentials:")
    print(_c(_ANSI_CYAN_DIM, "  (prefer Vendor/Drush when available; save to YAML only if you choose)"))
    try:
        host_in = input(f"  host [{def_host}]: ").strip()
        host = host_in or def_host
        port_in = input(f"  port [{def_port}]: ").strip()
        port = port_in or def_port
        user_hint = f" [{def_user}]" if def_user else ""
        user = input(f"  user{user_hint}: ").strip() or def_user
        db_hint = f" [{def_db}]" if def_db else ""
        database = input(f"  database{db_hint}: ").strip() or def_db
        if has_pass:
            password = getpass.getpass("  password [saved — Enter to keep]: ")
            if not password:
                password = d.get("password") or ""
        else:
            password = getpass.getpass("  password: ")
    except (EOFError, KeyboardInterrupt):
        print(f"\n{_CANCEL_HINT}")
        return None
    if not user or not database:
        print("user and database are required.")
        return None
    return {
        "host": host,
        "port": port,
        "username": user,
        "database": database,
        "password": password,
    }


def _mysql_creds_match_server(server: core.Server, creds: Dict[str, str]) -> bool:
    saved = _mysql_creds_from_server(server)
    if not saved:
        return False
    return (
        saved["host"] == (creds.get("host") or "127.0.0.1")
        and saved["username"] == creds.get("username")
        and saved["database"] == creds.get("database")
        and (saved.get("password") or "") == (creds.get("password") or "")
    )


def _maybe_persist_mysql_creds(
    server: core.Server,
    creds: Dict[str, str],
    config_path: Optional[Path],
) -> core.Server:
    """After successful MySQL auth, offer y/N to save into servers.yaml."""
    if not config_path:
        return server
    if _mysql_creds_match_server(server, creds):
        return server
    print()
    print(
        _c(
            _ANSI_YELLOW,
            "Save MySQL creds to servers.yaml? (secrets encrypted when vault is unlocked)",
        )
    )
    if not _confirm_yn("Save mysql_host / mysql_db / mysql_user / mysql_pass?", default_yes=False):
        return server
    updated = replace(
        server,
        mysql_host=(creds.get("host") or None),
        mysql_db=(creds.get("database") or None),
        mysql_user=(creds.get("username") or None),
        mysql_pass=(creds.get("password") or None),
    )
    try:
        core.update_server(config_path, server.name, updated)
    except Exception as exc:  # noqa: BLE001
        print(_c(_ANSI_RED, f"  Could not save MySQL creds: {exc}"))
        return server
    _print_success_line("[success] MySQL creds saved to servers.yaml")
    print()
    return updated


def _parse_drush_sql_conf(out: str) -> Optional[Dict[str, str]]:
    text = (out or "").strip()
    if not text:
        return None
    # Drush may print warnings before JSON — take last {...} block
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    # Flatten possible nested default.default
    if "database" not in data and isinstance(data.get("default"), dict):
        inner = data["default"]
        if isinstance(inner.get("default"), dict):
            data = inner["default"]
        else:
            data = inner
    db = str(data.get("database") or data.get("databaseName") or "").strip()
    user = str(data.get("username") or data.get("user") or "").strip()
    if not db or not user:
        return None
    return {
        "database": db,
        "username": user,
        "password": str(data.get("password") or ""),
        "host": str(data.get("host") or "127.0.0.1"),
        "port": str(data.get("port") or "3306"),
    }


def resolve_mysql_creds(
    server: core.Server,
    *,
    config_path: Optional[Path] = None,
    has_vendor: bool = False,
) -> Tuple[core.Server, Optional[Dict[str, str]]]:
    """
    Resolve DB creds for mysqldump/mysql.
    Prefer Drush (no plaintext) → YAML saved → interactive prompt (prefilled).
    """
    saved = _mysql_creds_from_server(server)

    if has_vendor and server.web_remote:
        path = normalize_remote_path(server.web_remote)
        server, code, out, _remi = _exec_vendor_shell(
            server,
            path,
            "vendor/bin/drush sql:conf --show-passwords --format=json",
            config_path=config_path,
            timeout=60.0,
        )
        if code == 0:
            creds = _parse_drush_sql_conf(out)
            if creds and creds.get("password") is not None and creds.get("database"):
                print(_c(_ANSI_CYAN_DIM, "  creds: Drush sql:conf"))
                return server, creds
        print(_c(_ANSI_YELLOW, "Could not read DB password via Drush — trying YAML / prompt."))

    if saved and saved.get("username") and saved.get("database"):
        print(
            _c(
                _ANSI_CYAN_DIM,
                f"  creds: YAML ({saved['username']}@{saved['host']}/{saved['database']})",
            )
        )
        return server, saved

    defaults = saved or {}
    if server.mysql_host and "host" not in defaults:
        defaults = {**defaults, "host": server.mysql_host}
    if server.mysql_user and "username" not in defaults:
        defaults = {**defaults, "username": server.mysql_user}
    if server.mysql_db and "database" not in defaults:
        defaults = {**defaults, "database": server.mysql_db}
    if server.mysql_pass and "password" not in defaults:
        defaults = {**defaults, "password": server.mysql_pass}
    return server, _prompt_mysql_creds_manual(defaults or None)


def _mysql_defaults_file_remote_script(creds: Dict[str, str], conf_path: str) -> str:
    """Write a chmod 600 mysql defaults file on the remote (then caller deletes)."""
    # Avoid echoing password in process list / shell history via quoted heredoc
    user_q = shlex.quote(creds["username"])
    host_q = shlex.quote(creds["host"])
    port_q = shlex.quote(str(creds["port"]))
    pass_q = shlex.quote(creds.get("password") or "")
    conf_q = shlex.quote(conf_path)
    return f"""
umask 077
printf '%s\\n' '[client]' > {conf_q}
printf 'user=%s\\n' {user_q} >> {conf_q}
printf 'password=%s\\n' {pass_q} >> {conf_q}
printf 'host=%s\\n' {host_q} >> {conf_q}
printf 'port=%s\\n' {port_q} >> {conf_q}
chmod 600 {conf_q}
"""


# Walker list — Drupal bin caches (TRUNCATE, not DROP).
_MYSQL_CACHE_TRUNCATE_TABLES: Tuple[str, ...] = (
    "cachetags",
    "cache_access_policy",
    "cache_bootstrap",
    "cache_config",
    "cache_container",
    "cache_data",
    "cache_default",
    "cache_discovery",
    "cache_dynamic_page_cache",
    "cache_entity",
    "cache_file_parsing",
    "cache_menu",
    "cache_page",
    "cache_render",
    "cache_routes",
    "cache_toolbar",
)


def action_db_export_drush(
    server: core.Server,
    *,
    config_path: Optional[Path] = None,
) -> core.Server:
    """Drush sql:dump on remote → rsync into web_local/db-dumps/."""
    if not server.web_remote or not server.web_local:
        return server
    path = normalize_remote_path(server.web_remote)
    local_dir = _local_dumps_dir(server)
    assert local_dir is not None
    stamp = _dump_stamp()
    fname = f"{_safe_dump_stem(server.name)}_{stamp}.sql.gz"
    remote_dump = f"/tmp/{fname}"
    local_path = local_dir / fname

    _print_info_panel(
        "Database: Export (Vendor / Drush)",
        [
            f"host:    {server.label}",
            f"remote:  {path}",
            f"dump:    {remote_dump}",
            f"local:   {local_path}",
            "cmd:     vendor/bin/drush sql:dump --gzip --result-file=…",
            "note:    dump written under /tmp then rsynced; remote file removed",
            "confirm: y to run · Enter/N cancels",
        ],
    )
    if not _confirm_yn("Export database via Drush + rsync to local?", default_yes=False):
        return server

    try:
        local_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"Cannot create {local_dir}: {exc}")
        _pause()
        return server

    remote_q = shlex.quote(remote_dump)
    shell = (
        f"vendor/bin/drush sql:dump --gzip --result-file={remote_q} "
        f"&& test -f {remote_q}"
    )
    print()
    try:
        server, code, out, _remi = _exec_vendor_shell(
            server, path, shell, config_path=config_path, timeout=900.0
        )
    except KeyboardInterrupt:
        print(f"\n{_CANCEL_HINT}")
        return server

    if code != 0:
        _print_error_panel(
            "Drush dump failed",
            [f"host: {server.label}", f"path: {path}", f"exit: {code}"],
            out,
        )
        _pause("Press Enter to return…")
        return server

    for line in (out or "").splitlines():
        _print_drush_output_line(line, quiet=False)
    print(_c(_ANSI_CYAN_DIM, f"  rsync → {local_path}"))
    try:
        rc = _rsync_file(
            server,
            src=f"{_ssh_target(server)}:{remote_dump}",
            dest=str(local_path),
        )
    except KeyboardInterrupt:
        print(f"\n{_CANCEL_HINT}")
        return server

    # Best-effort remote cleanup (never leave dump in /tmp longer than needed)
    ssh_remote_capture_sudo_fallback(
        server, f"rm -f {remote_q}", timeout=30.0, always_retry=True
    )

    if rc != 0:
        _print_error_panel(
            "rsync of dump failed",
            [f"src: {remote_dump}", f"dest: {local_path}", f"exit: {rc}"],
            "",
        )
        _pause("Press Enter to return…")
        return server

    _print_success_line(f"[success] Exported → {local_path}")
    print()
    _pause()
    return server


def action_db_import_drush(
    server: core.Server,
    dump_path: str,
    *,
    source: str,
    config_path: Optional[Path] = None,
) -> core.Server:
    """Import dump via Drush sql:drop + sql:cli (destructive)."""
    if not server.web_remote:
        return server
    path = normalize_remote_path(server.web_remote)
    is_local = source == "local"
    stamp = _dump_stamp()
    base = Path(dump_path).name
    if not _is_dump_filename(base):
        print(f"Not a dump file: {base}")
        _pause()
        return server
    remote_dump = f"/tmp/ssh-gui-import-{_safe_dump_stem(server.name)}-{stamp}-{base}"

    _print_info_panel(
        "Database: Import (Vendor / Drush)",
        [
            f"host:    {server.label}",
            f"path:    {path}",
            f"source:  {source} → {dump_path}",
            f"remote:  {remote_dump}",
            "cmd:     drush sql:drop -y && drush sql:cli < dump",
            "warn:    DESTRUCTIVE — replaces the remote database",
            "confirm: y to run · Enter/N cancels",
        ],
    )
    if not _confirm_yn("DROP remote DB and import this dump?", default_yes=False):
        return server

    remote_q = shlex.quote(remote_dump)
    try:
        if is_local:
            local = Path(dump_path).expanduser().resolve()
            if not local.is_file():
                print(f"Missing local file: {local}")
                _pause()
                return server
            print(_c(_ANSI_CYAN_DIM, f"  rsync {local} → {remote_dump}"))
            rc = _rsync_file(
                server,
                src=str(local),
                dest=f"{_ssh_target(server)}:{remote_dump}",
            )
            if rc != 0:
                _print_error_panel("rsync upload failed", [f"exit: {rc}"], "")
                _pause()
                return server
        else:
            src_q = shlex.quote(dump_path)
            code, out, _s = ssh_remote_capture_sudo_fallback(
                server,
                f"cp -f {src_q} {remote_q} && chmod 600 {remote_q}",
                timeout=120.0,
                always_retry=True,
            )
            if code != 0:
                _print_error_panel("Copy remote dump failed", [f"exit: {code}"], out)
                _pause()
                return server

        if base.lower().endswith(".gz"):
            ingest = f"gunzip -c {remote_q} | vendor/bin/drush sql:cli"
        else:
            ingest = f"vendor/bin/drush sql:cli < {remote_q}"
        shell = f"vendor/bin/drush sql:drop -y && {ingest}"
        server, code, out, _remi = _exec_vendor_shell(
            server, path, shell, config_path=config_path, timeout=900.0
        )
    except KeyboardInterrupt:
        print(f"\n{_CANCEL_HINT}")
        ssh_remote_capture_sudo_fallback(
            server, f"rm -f {remote_q}", timeout=30.0, always_retry=True
        )
        return server

    ssh_remote_capture_sudo_fallback(
        server, f"rm -f {remote_q}", timeout=30.0, always_retry=True
    )

    if code != 0:
        _print_error_panel(
            "Drush import failed",
            [f"host: {server.label}", f"path: {path}", f"exit: {code}"],
            out,
        )
        _pause("Press Enter to return…")
        return server

    for line in (out or "").splitlines():
        _print_drush_output_line(line, quiet=False)
    _print_success_line("[success] Database import finished.")
    print()
    _pause()
    return server


def action_db_export_mysql(
    server: core.Server,
    *,
    config_path: Optional[Path] = None,
    has_vendor: bool = False,
) -> core.Server:
    """mysqldump on remote (Walker flags) → rsync to web_local/db-dumps/."""
    if not server.web_remote or not server.web_local:
        return server
    local_dir = _local_dumps_dir(server)
    assert local_dir is not None
    stamp = _dump_stamp()
    fname = f"{_safe_dump_stem(server.name)}_{stamp}.sql.gz"
    remote_dump = f"/tmp/{fname}"
    conf_path = f"/tmp/ssh-gui-my-{_safe_dump_stem(server.name)}-{stamp}.cnf"
    local_path = local_dir / fname

    _print_info_panel(
        "Database: Export (MySQL)",
        [
            f"host:    {server.label}",
            f"dump:    {remote_dump}",
            f"local:   {local_path}",
            "cmd:     mysqldump --single-transaction --quick --lock-tables=false | gzip",
            "creds:   Drush → YAML → prompt (optional save after success)",
            "confirm: y to run · Enter/N cancels",
        ],
    )
    if not _confirm_yn("Export database via mysqldump + rsync?", default_yes=False):
        return server

    server, creds = resolve_mysql_creds(
        server, config_path=config_path, has_vendor=has_vendor
    )
    if not creds:
        _pause()
        return server

    try:
        local_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"Cannot create {local_dir}: {exc}")
        _pause()
        return server

    db_q = shlex.quote(creds["database"])
    remote_q = shlex.quote(remote_dump)
    conf_q = shlex.quote(conf_path)
    script = _mysql_defaults_file_remote_script(creds, conf_path) + f"""
set -e
mysqldump --defaults-extra-file={conf_q} --single-transaction --quick --lock-tables=false {db_q} \
  | gzip > {remote_q}
test -s {remote_q}
rm -f {conf_q}
"""
    print()
    try:
        code, out, used_sudo = ssh_remote_capture_sudo_fallback(
            server, script, timeout=900.0, always_retry=True
        )
    except KeyboardInterrupt:
        print(f"\n{_CANCEL_HINT}")
        ssh_remote_capture(
            server, f"rm -f {shlex.quote(conf_path)} {remote_q}", timeout=30.0
        )
        return server

    # Always scrub defaults file
    ssh_remote_capture(server, f"rm -f {conf_q}", timeout=15.0)

    if code != 0:
        # Redact password-looking lines just in case
        safe_out = re.sub(r"(?i)password\s*=\s*.*", "password=***", out or "")
        _print_error_panel(
            "mysqldump failed",
            [f"host: {server.label}", f"db: {creds['database']}", f"exit: {code}",
             f"sudo: {used_sudo}"],
            safe_out,
        )
        _pause()
        return server

    print(_c(_ANSI_CYAN_DIM, f"  rsync → {local_path}"))
    try:
        rc = _rsync_file(
            server,
            src=f"{_ssh_target(server)}:{remote_dump}",
            dest=str(local_path),
        )
    except KeyboardInterrupt:
        print(f"\n{_CANCEL_HINT}")
        return server

    ssh_remote_capture_sudo_fallback(
        server, f"rm -f {remote_q}", timeout=30.0, always_retry=True
    )
    if rc != 0:
        _print_error_panel("rsync of dump failed", [f"exit: {rc}"], "")
        _pause()
        return server

    _print_success_line(f"[success] Exported → {local_path}")
    server = _maybe_persist_mysql_creds(server, creds, config_path)
    print()
    _pause()
    return server


def action_db_import_mysql(
    server: core.Server,
    dump_path: str,
    *,
    source: str,
    config_path: Optional[Path] = None,
    has_vendor: bool = False,
) -> core.Server:
    """Import dump with mysql client (DROP/CREATE database first)."""
    if not server.web_remote:
        return server
    is_local = source == "local"
    stamp = _dump_stamp()
    base = Path(dump_path).name
    if not _is_dump_filename(base):
        print(f"Not a dump file: {base}")
        _pause()
        return server
    remote_dump = f"/tmp/ssh-gui-import-{_safe_dump_stem(server.name)}-{stamp}-{base}"
    conf_path = f"/tmp/ssh-gui-my-{_safe_dump_stem(server.name)}-{stamp}.cnf"

    _print_info_panel(
        "Database: Import (MySQL)",
        [
            f"host:    {server.label}",
            f"source:  {source} → {dump_path}",
            f"remote:  {remote_dump}",
            "cmd:     DROP/CREATE database · mysql < dump",
            "warn:    DESTRUCTIVE — replaces the remote database",
            "confirm: y to run · Enter/N cancels",
        ],
    )
    if not _confirm_yn("DROP remote DB and import this dump via mysql?", default_yes=False):
        return server

    server, creds = resolve_mysql_creds(
        server, config_path=config_path, has_vendor=has_vendor
    )
    if not creds:
        _pause()
        return server

    remote_q = shlex.quote(remote_dump)
    conf_q = shlex.quote(conf_path)
    db_q = shlex.quote(creds["database"])
    db_ident = creds["database"].replace("`", "``")
    drop_sql_q = shlex.quote(
        f"DROP DATABASE IF EXISTS `{db_ident}`; CREATE DATABASE `{db_ident}`;"
    )
    try:
        if is_local:
            local = Path(dump_path).expanduser().resolve()
            if not local.is_file():
                print(f"Missing local file: {local}")
                _pause()
                return server
            print(_c(_ANSI_CYAN_DIM, f"  rsync {local} → {remote_dump}"))
            rc = _rsync_file(
                server,
                src=str(local),
                dest=f"{_ssh_target(server)}:{remote_dump}",
            )
            if rc != 0:
                _print_error_panel("rsync upload failed", [f"exit: {rc}"], "")
                _pause()
                return server
        else:
            src_q = shlex.quote(dump_path)
            code, out, _s = ssh_remote_capture_sudo_fallback(
                server,
                f"cp -f {src_q} {remote_q} && chmod 600 {remote_q}",
                timeout=120.0,
                always_retry=True,
            )
            if code != 0:
                _print_error_panel("Copy remote dump failed", [f"exit: {code}"], out)
                _pause()
                return server

        if base.lower().endswith(".gz"):
            load = f"gunzip -c {remote_q} | mysql --defaults-extra-file={conf_q} {db_q}"
        else:
            load = f"mysql --defaults-extra-file={conf_q} {db_q} < {remote_q}"
        script = _mysql_defaults_file_remote_script(creds, conf_path) + f"""
set -e
mysql --defaults-extra-file={conf_q} -e {drop_sql_q}
{load}
rm -f {conf_q} {remote_q}
"""
        code, out, used_sudo = ssh_remote_capture_sudo_fallback(
            server, script, timeout=900.0, always_retry=True
        )
    except KeyboardInterrupt:
        print(f"\n{_CANCEL_HINT}")
        ssh_remote_capture(
            server, f"rm -f {conf_q} {remote_q}", timeout=30.0
        )
        return server

    ssh_remote_capture(server, f"rm -f {conf_q} {remote_q}", timeout=15.0)

    if code != 0:
        safe_out = re.sub(r"(?i)password\s*=\s*.*", "password=***", out or "")
        _print_error_panel(
            "mysql import failed",
            [f"host: {server.label}", f"db: {creds['database']}", f"exit: {code}",
             f"sudo: {used_sudo}"],
            safe_out,
        )
        _pause()
        return server

    _print_success_line("[success] MySQL import finished.")
    server = _maybe_persist_mysql_creds(server, creds, config_path)
    print()
    _pause()
    return server


def action_mysql_clear_cache(
    server: core.Server,
    *,
    config_path: Optional[Path] = None,
    has_vendor: bool = False,
) -> core.Server:
    """
    TRUNCATE Walker’s Drupal cache table list via non-interactive mysql
    (defaults-extra-file). Creds: Drush → YAML → prompt (same as export/import).
    """
    tables = _MYSQL_CACHE_TRUNCATE_TABLES
    _print_info_panel(
        "MySQL: Clear cache",
        [
            f"host:    {server.label}",
            f"tables:  {len(tables)} (cachetags + cache_*)",
            "cmd:     mysql --defaults-extra-file … -e 'TRUNCATE …'",
            "creds:   Drush → YAML → prompt (optional save after success)",
            "confirm: y to run · Enter/N cancels",
        ],
    )
    print(_c(_ANSI_CYAN_DIM, "  Tables:"))
    for t in tables:
        print(_c(_ANSI_CYAN_DIM, f"    · {t}"))
    print()
    if not _confirm_yn("TRUNCATE listed cache tables on remote MySQL?", default_yes=False):
        return server

    server, creds = resolve_mysql_creds(
        server, config_path=config_path, has_vendor=has_vendor
    )
    if not creds:
        _pause()
        return server

    stamp = _dump_stamp()
    conf_path = f"/tmp/ssh-gui-my-cc-{_safe_dump_stem(server.name)}-{stamp}.cnf"
    conf_q = shlex.quote(conf_path)
    db_q = shlex.quote(creds["database"])
    # One statement list; identifiers backtick-escaped (names are fixed constants).
    sql = "; ".join(f"TRUNCATE `{t}`" for t in tables) + ";"
    sql_q = shlex.quote(sql)
    script = _mysql_defaults_file_remote_script(creds, conf_path) + f"""
set -e
mysql --defaults-extra-file={conf_q} --batch --raw {db_q} -e {sql_q}
rm -f {conf_q}
"""
    print()
    try:
        code, out, used_sudo = ssh_remote_capture_sudo_fallback(
            server, script, timeout=120.0, always_retry=True
        )
    except KeyboardInterrupt:
        print(f"\n{_CANCEL_HINT}")
        ssh_remote_capture(server, f"rm -f {conf_q}", timeout=15.0)
        return server

    ssh_remote_capture(server, f"rm -f {conf_q}", timeout=15.0)

    if code != 0:
        safe_out = re.sub(r"(?i)password\s*=\s*.*", "password=***", out or "")
        _print_error_panel(
            "MySQL clear cache failed",
            [
                f"host: {server.label}",
                f"db: {creds['database']}",
                f"exit: {code}",
                f"sudo: {used_sudo}",
            ],
            safe_out,
        )
        _pause()
        return server

    _print_success_line(
        f"[success] Truncated {len(tables)} cache table(s) on {creds['database']}"
    )
    server = _maybe_persist_mysql_creds(server, creds, config_path)
    print()
    _pause()
    return server


def pick_local_directory(
    stdscr: "curses._CursesWindow",
    start: Optional[str] = None,
) -> Optional[str]:
    """
    Terminal folder browser (used from Edit form for web_local).
    ↑↓ move · Enter open dir · s select current · ← up · Esc cancel
    """
    cwd = Path(start or Path.home()).expanduser().resolve()
    if not cwd.is_dir():
        cwd = Path.home()
    idx = 0
    curses.curs_set(0)

    while True:
        try:
            entries = sorted(
                [p for p in cwd.iterdir() if p.is_dir() and not p.name.startswith(".")],
                key=lambda p: p.name.lower(),
            )
        except PermissionError:
            entries = []

        rows: List[Tuple[str, Optional[Path]]] = [
            (f"[Select this folder]  {cwd}", None),
        ]
        if cwd.parent != cwd:
            rows.append(("[..]", cwd.parent))
        for p in entries:
            rows.append((p.name + "/", p))

        stdscr.clear()
        h, w = stdscr.getmaxyx()
        core._safe_add(stdscr, 0, 0, "Pick local project directory", curses.A_BOLD)
        core._safe_add(
            stdscr,
            1,
            0,
            "↑↓ move · Enter open · s select folder · ← up · Esc cancel",
            curses.color_pair(2),
        )
        core._safe_add(stdscr, 2, 0, str(cwd)[: max(0, w - 1)], curses.A_DIM)

        top = 4
        visible = max(1, h - top - 1)
        idx = max(0, min(idx, len(rows) - 1))
        start_i = max(0, min(idx - visible + 1, len(rows) - visible))
        for row_i, (label, _path) in enumerate(rows[start_i : start_i + visible]):
            y = top + row_i
            selected = (start_i + row_i) == idx
            attr = curses.color_pair(1) | curses.A_BOLD if selected else curses.A_NORMAL
            if selected:
                try:
                    stdscr.addnstr(y, 0, " " * max(0, w - 1), w - 1, curses.color_pair(1))
                except curses.error:
                    pass
            core._safe_add(stdscr, y, 2, label[: max(0, w - 3)], attr)

        stdscr.refresh()
        key = _getch_blocking(stdscr)
        if key in (curses.KEY_UP, ord("k")):
            idx = (idx - 1) % len(rows)
        elif key in (curses.KEY_DOWN, ord("j")):
            idx = (idx + 1) % len(rows)
        elif key in (curses.KEY_LEFT,):
            if cwd.parent != cwd:
                cwd = cwd.parent
                idx = 0
        elif key in (27, ord("q")):
            return None
        elif key in (ord("s"), ord("S")):
            return str(cwd)
        elif key in (curses.KEY_ENTER, 10, 13):
            _label, path = rows[idx]
            if path is None:
                return str(cwd)
            cwd = path
            idx = 0


def chmod_preset_cmd(web_remote: str) -> str:
    path = shlex.quote(web_remote)
    return (
        f"find {path} -type d -exec chmod {PERM_PRESET_DIRS} {{}} + && "
        f"find {path} -type f -exec chmod {PERM_PRESET_FILES} {{}} +"
    )


def action_fix_permissions(server: core.Server) -> None:
    if not server.web_remote:
        return
    remote = normalize_remote_path(server.web_remote)
    cmd = chmod_preset_cmd(remote)
    _print_info_panel(
        "Fix permissions",
        [
            f"host:    {server.label}",
            f"remote:  {remote}",
            f"preset:  dirs {PERM_PRESET_DIRS} / files {PERM_PRESET_FILES}",
            "note:    non-sudo first; sudo -S fallback if password in YAML",
            _RUN_KEYS_NOTE,
        ],
    )
    if not _pause("Press Enter to run…"):
        return
    try:
        code, used_sudo = ssh_remote_sudo_fallback(server, cmd, interactive=True)
    except KeyboardInterrupt:
        print(f"\n{_CANCEL_HINT}")
        return
    if used_sudo:
        print("  used: sudo -S")
    print(f"Exit: {code}")
    _pause()


# Names skipped in selective upload/download browsers and subtree expand.
_SELECTIVE_SKIP_NAMES = frozenset(
    {
        ".git",
        ".svn",
        ".hg",
        ".DS_Store",
        "node_modules",
        ".idea",
        ".vscode",
        "__pycache__",
    }
)


def _selective_rel_join(rel: str, name: str) -> str:
    name = name.strip().strip("/")
    if not rel:
        return name
    return f"{rel.rstrip('/')}/{name}"


def _list_local_dir_entries(local_abs: Path) -> List[Tuple[str, bool]]:
    """Return [(name, is_dir), ...] for one directory level, dirs first."""
    rows: List[Tuple[str, bool]] = []
    try:
        for p in local_abs.iterdir():
            if p.name in _SELECTIVE_SKIP_NAMES:
                continue
            try:
                is_dir = p.is_dir() and not p.is_symlink()
            except OSError:
                continue
            rows.append((p.name, is_dir))
    except OSError:
        return []
    rows.sort(key=lambda t: (not t[1], t[0].lower()))
    return rows


def _list_remote_dir_entries(
    server: core.Server,
    remote_abs: str,
) -> Tuple[List[Tuple[str, bool]], str]:
    """
    One-level listing on remote. Returns ([(name, is_dir), ...], error).
    Uses GNU find -printf (Cdmon/Linux); empty list + err on failure.
    """
    remote_abs = normalize_remote_path(remote_abs)
    rq = shlex.quote(remote_abs)
    # %y: type letter; %f: basename. Links treated as files for display.
    cmd = (
        f"if [ ! -d {rq} ]; then echo 'ERR:missing'; exit 0; fi; "
        f"find {rq} -maxdepth 1 -mindepth 1 -printf '%y\\t%f\\n' 2>/dev/null | "
        f"LC_ALL=C sort"
    )
    code, out, _sudo = ssh_remote_capture_sudo_fallback(
        server, cmd, timeout=45.0, always_retry=True
    )
    payload = _ssh_out_payload(out)
    if "ERR:missing" in payload:
        return [], "(path missing on remote)"
    if code != 0:
        return [], (payload.strip() or f"list failed (exit {code})")[:80]
    rows: List[Tuple[str, bool]] = []
    for raw in payload.splitlines():
        line = raw.strip()
        if not line or "\t" not in line:
            continue
        kind, name = line.split("\t", 1)
        name = name.strip()
        if not name or name in _SELECTIVE_SKIP_NAMES:
            continue
        is_dir = kind.startswith("d")
        rows.append((name, is_dir))
    rows.sort(key=lambda t: (not t[1], t[0].lower()))
    return rows, ""


def pick_selective_upload_paths(
    stdscr: "curses._CursesWindow",
    server: core.Server,
    local_root: Path,
    remote_root: str,
    config_path: Optional[Path] = None,
) -> Optional[List[str]]:
    """
    Two-pane browser: local (toggle upload) | remote (compare only).
    Returns sorted relative paths to upload, or None if cancelled.
    Space toggle · Enter open dir · ← up · a/n all/none in view · r confirm · Esc cancel
    """
    local_root = local_root.expanduser().resolve()
    remote_root = normalize_remote_path(remote_root)
    rel = ""
    focus = 0
    selected: Set[str] = set()
    remote_err = ""
    curses.curs_set(0)
    core._curses_blocking_input(stdscr)

    def local_abs() -> Path:
        return local_root if not rel else local_root / rel

    def remote_abs() -> str:
        if not rel:
            return remote_root
        return f"{remote_root.rstrip('/')}/{rel}"

    while True:
        loc_rows = _list_local_dir_entries(local_abs())
        rem_rows, remote_err = _list_remote_dir_entries(server, remote_abs())
        rem_map = {n: d for n, d in rem_rows}
        local_is_dir = {n: d for n, d in loc_rows}
        remote_only = sorted(
            (n for n, _ in rem_rows if n not in local_is_dir),
            key=lambda n: (not rem_map.get(n, False), n.lower()),
        )
        # Focus navigates local rows only (selectable). Remote-only shown on right.
        if not loc_rows:
            focus = 0
        else:
            focus = max(0, min(focus, len(loc_rows) - 1))

        stdscr.clear()
        h, w = stdscr.getmaxyx()
        mid = max(20, w // 2)
        left_w = mid - 1
        right_x = mid + 1
        right_w = max(10, w - right_x - 1)

        core._safe_add(
            stdscr,
            0,
            0,
            "Selective upload — Space toggle · Enter open · ← up · a/n · r run · Esc",
            curses.A_BOLD,
        )
        path_line = f"rel: /{rel}" if rel else "rel: /"
        core._safe_add(stdscr, 1, 0, path_line[: max(0, w - 1)], curses.A_DIM)
        n_sel = len(selected)
        core._safe_add(
            stdscr,
            2,
            0,
            f"selected: {n_sel} path(s)  ·  folder = full subtree  ·  remote compare-only",
            curses.color_pair(2),
        )

        # Column headers
        loc_hdr = f"Local  {local_abs()}"
        rem_hdr = f"Remote {remote_abs()}"
        core._safe_add(stdscr, 3, 0, loc_hdr[: left_w], curses.A_BOLD)
        core._safe_add(stdscr, 3, right_x, rem_hdr[:right_w], curses.A_BOLD)
        try:
            for y in range(3, h - 1):
                if mid < w:
                    stdscr.addch(y, mid, curses.ACS_VLINE)
        except curses.error:
            pass

        top = 4
        visible = max(1, h - top - 2)
        start_i = 0
        if loc_rows:
            start_i = max(0, min(focus - visible + 1, max(0, len(loc_rows) - visible)))

        # Left: local rows
        if not loc_rows:
            core._safe_add(stdscr, top, 2, "(empty)", curses.A_DIM)
        for row_i, (name, is_dir) in enumerate(loc_rows[start_i : start_i + visible]):
            y = top + row_i
            i = start_i + row_i
            rel_path = _selective_rel_join(rel, name)
            marked = rel_path in selected
            mark = "[x]" if marked else "[ ]"
            suffix = "/" if is_dir else ""
            # Hint if also on remote
            hint = ""
            if name in rem_map:
                hint = " ="
            else:
                hint = " +"  # local-only (new on prod if uploaded)
            label = f"{mark} {name}{suffix}{hint}"
            is_focus = i == focus
            if is_focus:
                try:
                    stdscr.addnstr(
                        y, 0, " " * left_w, left_w, curses.color_pair(1)
                    )
                except curses.error:
                    pass
                attr = curses.color_pair(1) | curses.A_BOLD
            else:
                attr = curses.A_NORMAL
            core._safe_add(stdscr, y, 1, label[: max(0, left_w - 2)], attr)

        # Right: align by name with visible local window + remote-only footer
        for row_i, (name, is_dir) in enumerate(loc_rows[start_i : start_i + visible]):
            y = top + row_i
            if name in rem_map:
                r_dir = rem_map[name]
                suffix = "/" if r_dir else ""
                rlabel = f"  {name}{suffix}"
                attr = curses.A_DIM
            else:
                rlabel = "  —"
                attr = curses.A_DIM
            core._safe_add(stdscr, y, right_x, rlabel[:right_w], attr)

        # Remote-only names (exist on prod, not in this local dir)
        ro_y = top + min(visible, len(loc_rows)) + (1 if loc_rows else 0)
        if remote_err:
            core._safe_add(
                stdscr,
                min(ro_y, h - 2),
                right_x,
                remote_err[:right_w],
                curses.A_DIM,
            )
        elif remote_only and ro_y < h - 1:
            core._safe_add(
                stdscr,
                ro_y,
                right_x,
                "remote-only:"[:right_w],
                curses.A_DIM,
            )
            for j, name in enumerate(remote_only[: max(0, h - 2 - ro_y)]):
                y = ro_y + 1 + j
                if y >= h - 1:
                    break
                suffix = "/" if rem_map.get(name) else ""
                core._safe_add(
                    stdscr,
                    y,
                    right_x,
                    f"  {name}{suffix}"[:right_w],
                    curses.A_DIM,
                )

        footer = "r = upload selected · Esc cancel"
        core._safe_add(stdscr, h - 1, 0, footer[: max(0, w - 1)], curses.color_pair(2))
        stdscr.refresh()

        if config_path is not None:
            key = _getch_vault_aware(stdscr, config_path)
            if key is None:
                return None
        else:
            key = _getch_blocking(stdscr)
        if key in (27, ord("q")):
            return None
        if key in (curses.KEY_UP, ord("k")):
            if loc_rows:
                focus = (focus - 1) % len(loc_rows)
        elif key in (curses.KEY_DOWN, ord("j")):
            if loc_rows:
                focus = (focus + 1) % len(loc_rows)
        elif key in (curses.KEY_LEFT,):
            if rel:
                parent = str(Path(rel).parent)
                rel = "" if parent in (".", "") else parent.replace("\\", "/")
                focus = 0
        elif key == ord(" "):
            if loc_rows:
                name, _is_dir = loc_rows[focus]
                rp = _selective_rel_join(rel, name)
                if rp in selected:
                    selected.discard(rp)
                else:
                    selected.add(rp)
        elif key in (ord("a"), ord("A")):
            for name, _is_dir in loc_rows:
                selected.add(_selective_rel_join(rel, name))
        elif key in (ord("n"), ord("N")):
            for name, _is_dir in loc_rows:
                selected.discard(_selective_rel_join(rel, name))
        elif key in (curses.KEY_ENTER, 10, 13):
            if not loc_rows:
                continue
            name, is_dir = loc_rows[focus]
            if is_dir:
                rel = _selective_rel_join(rel, name)
                focus = 0
            else:
                # Enter on file toggles
                rp = _selective_rel_join(rel, name)
                if rp in selected:
                    selected.discard(rp)
                else:
                    selected.add(rp)
        elif key in (ord("r"), ord("R")):
            if not selected:
                # flash status via brief message on header next loop
                continue
            return sorted(selected)


def action_rsync_upload(server: core.Server) -> None:
    local = server.web_local
    remote = server.web_remote
    if not local or not remote:
        return
    local_path = Path(local).expanduser()
    if not local_path.is_dir():
        print(f"Local path is not a directory: {local_path}")
        _pause()
        return

    src = str(local_path) + os.sep
    dest = f"{_ssh_target(server)}:{remote.rstrip('/')}/"
    argv = [
        "rsync",
        "-avz",
        "--delete",
        *_rsync_reliability_flags(),
        *_rsync_progress_flags(),
        "-e",
        _rsync_ssh_e(server),
        src,
        dest,
    ]
    _print_info_panel(
        "Rsync upload + fix permissions",
        [
            f"host:    {server.label}",
            f"local:   {src}",
            f"remote:  {dest}",
            f"after:   chmod dirs {PERM_PRESET_DIRS} / files {PERM_PRESET_FILES}",
            "confirm: y to run · Enter/N cancels · Esc / ← in menu to leave",
        ],
    )
    if not _confirm_yn("Run upload rsync+chmod?", default_yes=False):
        return
    try:
        code = run_rsync_pretty(argv, server, direction="upload")
    except KeyboardInterrupt:
        print(f"\n{_CANCEL_HINT}")
        return
    if code == 0:
        print(_c(_ANSI_CYAN_DIM, "  Applying permission preset…"))
        try:
            chmod_code, used_sudo = ssh_remote_sudo_fallback(
                server, chmod_preset_cmd(normalize_remote_path(remote)), interactive=True
            )
        except KeyboardInterrupt:
            print(f"\n{_CANCEL_HINT}")
            return
        if used_sudo:
            print(_c(_ANSI_CYAN_DIM, "  chmod used: sudo -S"))
        if chmod_code == 0:
            _print_success_line("[success] permissions applied")
        else:
            print(_c(_ANSI_RED, f"  chmod exit: {chmod_code}"))
        print()
    _pause()


def _expand_selective_upload_paths(
    local_root: Path,
    relative_paths: List[str],
) -> Tuple[List[str], List[str]]:
    """
    Validate selection and expand directories to a full subtree path list.

    Returns (selection_roots, files_from_paths).
    files_from_paths includes every file and directory under each selected
    folder (skipping _SELECTIVE_SKIP_NAMES), so openrsync/GNU --files-from
    always uploads the whole tree even when recursion into listed dirs is weak.
    """
    local_root = local_root.expanduser().resolve()
    roots: List[str] = []
    expanded: Set[str] = set()

    def add_rel(rel: str) -> None:
        rel = rel.replace("\\", "/").strip().lstrip("/")
        if rel:
            expanded.add(rel)

    for raw in relative_paths:
        p = raw.replace("\\", "/").strip().lstrip("/")
        if not p or p.startswith("../") or "/../" in f"/{p}/":
            continue
        abs_p = (local_root / p).resolve()
        try:
            abs_p.relative_to(local_root)
        except ValueError:
            continue
        if not abs_p.exists():
            continue
        roots.append(p)
        add_rel(p)
        if not abs_p.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(abs_p, followlinks=False):
            # Prune skipped directory names in-place
            dirnames[:] = [d for d in dirnames if d not in _SELECTIVE_SKIP_NAMES]
            base = Path(dirpath)
            try:
                rel_dir = base.relative_to(local_root).as_posix()
            except ValueError:
                continue
            if rel_dir != ".":
                add_rel(rel_dir)
            for d in dirnames:
                add_rel(f"{rel_dir}/{d}" if rel_dir != "." else d)
            for f in filenames:
                if f in _SELECTIVE_SKIP_NAMES:
                    continue
                add_rel(f"{rel_dir}/{f}" if rel_dir != "." else f)

    # Stable unique roots (user selection order preserved)
    seen_roots: Set[str] = set()
    uniq_roots: List[str] = []
    for r in roots:
        if r not in seen_roots:
            seen_roots.add(r)
            uniq_roots.append(r)
    return uniq_roots, sorted(expanded)


def action_rsync_upload_selective(
    server: core.Server,
    relative_paths: List[str],
) -> None:
    """
    Upload only the given relative paths (no --delete). Uses same progress HUD.
    Selected folders always include their full subtree.
    Optional chmod on uploaded selection roots only.
    """
    local = server.web_local
    remote = server.web_remote
    if not local or not remote or not relative_paths:
        return
    local_path = Path(local).expanduser().resolve()
    if not local_path.is_dir():
        print(f"Local path is not a directory: {local_path}")
        _pause()
        return
    remote_n = normalize_remote_path(remote)
    clean, transfer_paths = _expand_selective_upload_paths(local_path, relative_paths)
    if not clean or not transfer_paths:
        print(_c(_ANSI_YELLOW, "  No valid local paths to upload."))
        _pause()
        return

    dest = f"{_ssh_target(server)}:{remote_n.rstrip('/')}/"
    list_file = None
    try:
        fd, list_file = tempfile.mkstemp(prefix="ssh-gui-rsync-", suffix=".txt")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            for p in transfer_paths:
                fh.write(p + "\n")
        argv = [
            "rsync",
            "-avz",
            "--files-from",
            list_file,
            # Explicit -r: transfer full contents of any directory still listed
            "-r",
            *_rsync_reliability_flags(),
            *_rsync_progress_flags(),
            "-e",
            _rsync_ssh_e(server),
            str(local_path) + os.sep,
            dest,
        ]
        _print_info_panel(
            "Rsync upload (selective)",
            [
                f"host:    {server.label}",
                f"local:   {local_path}{os.sep}",
                f"remote:  {dest}",
                f"paths:   {len(clean)} selected → {len(transfer_paths)} "
                "after folder expand (no --delete)",
                "note:    selected folders include full subtree",
                "after:   optional chmod on uploaded paths only",
                "confirm: y to run · Enter/N cancels",
            ],
        )
        print(_c(_ANSI_CYAN_DIM, "  Selected:"))
        for p in clean[:40]:
            marker = "/" if (local_path / p).is_dir() else ""
            print(_c(_ANSI_CYAN_DIM, f"    · {p}{marker}"))
        if len(clean) > 40:
            print(_c(_ANSI_CYAN_DIM, f"    · … +{len(clean) - 40} more"))
        print()
        if not _confirm_yn("Upload selected paths (folders = full subtree)?", default_yes=False):
            return
        try:
            code = run_rsync_pretty(argv, server, direction="upload")
        except KeyboardInterrupt:
            print(f"\n{_CANCEL_HINT}")
            return
        if code != 0:
            _pause()
            return
        if _confirm_yn(
            "Apply permission preset on uploaded path(s)?",
            default_yes=False,
        ):
            # chmod each selection root under remote (find recurses into folders)
            parts: List[str] = []
            for p in clean:
                rp = shlex.quote(f"{remote_n.rstrip('/')}/{p}")
                parts.append(
                    f"( [ -d {rp} ] && find {rp} -type d -exec chmod {PERM_PRESET_DIRS} {{}} +; "
                    f"[ -e {rp} ] && find {rp} -type f -exec chmod {PERM_PRESET_FILES} {{}} +; true )"
                )
            cmd = " && ".join(parts) if parts else "true"
            print(_c(_ANSI_CYAN_DIM, "  Applying permission preset on selection…"))
            try:
                chmod_code, used_sudo = ssh_remote_sudo_fallback(
                    server, cmd, interactive=True
                )
            except KeyboardInterrupt:
                print(f"\n{_CANCEL_HINT}")
                return
            if used_sudo:
                print(_c(_ANSI_CYAN_DIM, "  chmod used: sudo -S"))
            if chmod_code == 0:
                _print_success_line("[success] permissions applied")
            else:
                print(_c(_ANSI_RED, f"  chmod exit: {chmod_code}"))
            print()
    finally:
        if list_file:
            try:
                os.unlink(list_file)
            except OSError:
                pass
    _pause()


def pick_selective_download_paths(
    stdscr: "curses._CursesWindow",
    server: core.Server,
    local_root: Path,
    remote_root: str,
    config_path: Optional[Path] = None,
) -> Optional[List[str]]:
    """
    Two-pane browser: remote (toggle download) | local (compare only).
    Mirrors selective upload with panes swapped for prod → local.

    Performance: remote listings are cached per relative dir (SSH only on
    enter/up into a new folder). Local listings cached the same way. Arrow /
    Space / a/n redraw from cache without remote calls.
    """
    local_root = local_root.expanduser().resolve()
    remote_root = normalize_remote_path(remote_root)
    rel = ""
    focus = 0
    selected: Set[str] = set()
    # Cache key = rel path ("" for roots)
    rem_cache: Dict[str, Tuple[List[Tuple[str, bool]], str]] = {}
    loc_cache: Dict[str, List[Tuple[str, bool]]] = {}
    rem_rows: List[Tuple[str, bool]] = []
    loc_rows: List[Tuple[str, bool]] = []
    remote_err = ""
    prev_focus = -1
    prev_start = -1
    prev_sel_n = -1
    curses.curs_set(0)
    core._curses_blocking_input(stdscr)

    def local_abs_for(r: str) -> Path:
        return local_root if not r else local_root / r

    def remote_abs_for(r: str) -> str:
        if not r:
            return remote_root
        return f"{remote_root.rstrip('/')}/{r}"

    def ensure_listings(force_remote: bool = False) -> None:
        nonlocal rem_rows, loc_rows, remote_err
        if rel not in loc_cache:
            la = local_abs_for(rel)
            loc_cache[rel] = (
                _list_local_dir_entries(la) if la.is_dir() else []
            )
        loc_rows = loc_cache[rel]
        if force_remote or rel not in rem_cache:
            # Brief status so SSH wait does not look frozen
            try:
                h, w = stdscr.getmaxyx()
                core._safe_add(
                    stdscr,
                    2,
                    0,
                    ("Listing remote…" + (" " * max(0, w - 16)))[: max(0, w - 1)],
                    curses.color_pair(2),
                )
                stdscr.refresh()
            except curses.error:
                pass
            rem_cache[rel] = _list_remote_dir_entries(server, remote_abs_for(rel))
        rem_rows, remote_err = rem_cache[rel]

    def paint(*, chrome: bool) -> None:
        nonlocal prev_focus, prev_start, prev_sel_n
        h, w = stdscr.getmaxyx()
        mid = max(20, w // 2)
        left_w = mid - 1
        right_x = mid + 1
        right_w = max(10, w - right_x - 1)
        top = 4
        visible = max(1, h - top - 2)

        loc_map = {n: d for n, d in loc_rows}
        rem_is_dir = {n: d for n, d in rem_rows}
        local_only = sorted(
            (n for n, _ in loc_rows if n not in rem_is_dir),
            key=lambda n: (not loc_map.get(n, False), n.lower()),
        )
        start_i = 0
        if rem_rows:
            start_i = max(
                0, min(focus - visible + 1, max(0, len(rem_rows) - visible))
            )

        # Full chrome only when directory changes (or first paint)
        if chrome:
            stdscr.clear()
            core._safe_add(
                stdscr,
                0,
                0,
                "Selective download — Space toggle · Enter open · ← up · a/n · r run · Esc",
                curses.A_BOLD,
            )
            path_line = f"rel: /{rel}" if rel else "rel: /"
            core._safe_add(stdscr, 1, 0, path_line[: max(0, w - 1)], curses.A_DIM)
            rem_hdr = f"Remote  {remote_abs_for(rel)}"
            loc_hdr = f"Local {local_abs_for(rel)}"
            core._safe_add(stdscr, 3, 0, rem_hdr[: left_w], curses.A_BOLD)
            core._safe_add(stdscr, 3, right_x, loc_hdr[:right_w], curses.A_BOLD)
            try:
                for y in range(3, h - 1):
                    if mid < w:
                        stdscr.addch(y, mid, curses.ACS_VLINE)
            except curses.error:
                pass
            footer = "r = download selected · Esc cancel"
            core._safe_add(
                stdscr, h - 1, 0, footer[: max(0, w - 1)], curses.color_pair(2)
            )

        # Selection count line (cheap; always refresh)
        n_sel = len(selected)
        if chrome or n_sel != prev_sel_n:
            core._safe_add(
                stdscr,
                2,
                0,
                (
                    f"selected: {n_sel} path(s)  ·  folder = full subtree  ·  "
                    "local compare-only"
                    + (" " * 8)
                )[: max(0, w - 1)],
                curses.color_pair(2),
            )
            prev_sel_n = n_sel

        # Clear list region when scrolling or chrome refresh
        if chrome or start_i != prev_start:
            for y in range(top, h - 1):
                try:
                    stdscr.addnstr(y, 0, " " * left_w, left_w)
                    stdscr.addnstr(y, right_x, " " * right_w, right_w)
                    if mid < w:
                        stdscr.addch(y, mid, curses.ACS_VLINE)
                except curses.error:
                    pass

        if not rem_rows:
            msg = remote_err or "(empty)"
            core._safe_add(stdscr, top, 2, msg[: max(0, left_w - 2)], curses.A_DIM)
        else:
            # When only focus moved inside the same window, redraw just 2 rows
            if (
                not chrome
                and start_i == prev_start
                and prev_focus >= start_i
                and prev_focus < start_i + visible
                and focus >= start_i
                and focus < start_i + visible
                and prev_focus != focus
                and prev_sel_n == n_sel
            ):
                redraw_idxs = {prev_focus, focus}
            else:
                redraw_idxs = set(range(start_i, start_i + min(visible, len(rem_rows))))

            for i in sorted(redraw_idxs):
                if i < start_i or i >= start_i + visible or i >= len(rem_rows):
                    continue
                y = top + (i - start_i)
                name, is_dir = rem_rows[i]
                rel_path = _selective_rel_join(rel, name)
                mark = "[x]" if rel_path in selected else "[ ]"
                suffix = "/" if is_dir else ""
                hint = " =" if name in loc_map else " +"
                label = f"{mark} {name}{suffix}{hint}"
                is_focus = i == focus
                if is_focus:
                    try:
                        stdscr.addnstr(
                            y, 0, " " * left_w, left_w, curses.color_pair(1)
                        )
                    except curses.error:
                        pass
                    attr = curses.color_pair(1) | curses.A_BOLD
                else:
                    try:
                        stdscr.addnstr(y, 0, " " * left_w, left_w)
                        if mid < w:
                            stdscr.addch(y, mid, curses.ACS_VLINE)
                    except curses.error:
                        pass
                    attr = curses.A_NORMAL
                core._safe_add(stdscr, y, 1, label[: max(0, left_w - 2)], attr)
                if name in loc_map:
                    llabel = f"  {name}{'/' if loc_map[name] else ''}"
                else:
                    llabel = "  —"
                core._safe_add(stdscr, y, right_x, llabel[:right_w], curses.A_DIM)

        lo_y = top + min(visible, len(rem_rows)) + (1 if rem_rows else 0)
        if chrome or start_i != prev_start:
            if remote_err and rem_rows:
                core._safe_add(
                    stdscr,
                    min(lo_y, h - 2),
                    1,
                    remote_err[: max(0, left_w - 2)],
                    curses.A_DIM,
                )
            elif local_only and lo_y < h - 1:
                core._safe_add(
                    stdscr,
                    lo_y,
                    right_x,
                    "local-only:"[:right_w],
                    curses.A_DIM,
                )
                for j, name in enumerate(local_only[: max(0, h - 2 - lo_y)]):
                    y = lo_y + 1 + j
                    if y >= h - 1:
                        break
                    suffix = "/" if loc_map.get(name) else ""
                    core._safe_add(
                        stdscr,
                        y,
                        right_x,
                        f"  {name}{suffix}"[:right_w],
                        curses.A_DIM,
                    )

        prev_focus = focus
        prev_start = start_i
        stdscr.refresh()

    # Initial load
    ensure_listings(force_remote=True)
    if rem_rows:
        focus = 0
    paint(chrome=True)

    while True:
        if config_path is not None:
            key = _getch_vault_aware(stdscr, config_path)
            if key is None:
                return None
        else:
            key = _getch_blocking(stdscr)
        if key in (27, ord("q")):
            return None

        moved_dir = False
        sel_changed = False
        focus_changed = False

        if key in (curses.KEY_UP, ord("k")):
            if rem_rows:
                focus = (focus - 1) % len(rem_rows)
                focus_changed = True
        elif key in (curses.KEY_DOWN, ord("j")):
            if rem_rows:
                focus = (focus + 1) % len(rem_rows)
                focus_changed = True
        elif key in (curses.KEY_LEFT,):
            if rel:
                parent = str(Path(rel).parent)
                rel = "" if parent in (".", "") else parent.replace("\\", "/")
                focus = 0
                moved_dir = True
        elif key == ord(" "):
            if rem_rows:
                name, _is_dir = rem_rows[focus]
                rp = _selective_rel_join(rel, name)
                if rp in selected:
                    selected.discard(rp)
                else:
                    selected.add(rp)
                sel_changed = True
        elif key in (ord("a"), ord("A")):
            for name, _is_dir in rem_rows:
                selected.add(_selective_rel_join(rel, name))
            sel_changed = True
        elif key in (ord("n"), ord("N")):
            for name, _is_dir in rem_rows:
                selected.discard(_selective_rel_join(rel, name))
            sel_changed = True
        elif key in (curses.KEY_ENTER, 10, 13):
            if not rem_rows:
                continue
            name, is_dir = rem_rows[focus]
            if is_dir:
                rel = _selective_rel_join(rel, name)
                focus = 0
                moved_dir = True
            else:
                rp = _selective_rel_join(rel, name)
                if rp in selected:
                    selected.discard(rp)
                else:
                    selected.add(rp)
                sel_changed = True
        elif key in (ord("r"), ord("R")):
            if not selected:
                continue
            return sorted(selected)
        else:
            continue

        if moved_dir:
            ensure_listings(force_remote=False)  # cache hit if visited before
            if rem_rows:
                focus = max(0, min(focus, len(rem_rows) - 1))
            else:
                focus = 0
            paint(chrome=True)
            continue

        if sel_changed:
            # Toggle marks need row redraw; force full list strip when a/n
            prev_focus = -1  # disable 2-row shortcut so marks refresh
            paint(chrome=False)
            continue

        if focus_changed:
            paint(chrome=False)


def _selective_prune_find_expr() -> str:
    """GNU find prune expression for _SELECTIVE_SKIP_NAMES."""
    parts = [f"-name {shlex.quote(n)}" for n in sorted(_SELECTIVE_SKIP_NAMES)]
    return "\\( " + " -o ".join(parts) + " \\) -prune"


def _expand_selective_download_paths(
    server: core.Server,
    remote_root: str,
    relative_paths: List[str],
) -> Tuple[List[str], List[str], str]:
    """
    Validate remote selection and expand directories to a full subtree path list.

    Returns (selection_roots, files_from_paths, error).
    Expansion runs once over SSH so openrsync --files-from gets every descendant.
    """
    remote_root = normalize_remote_path(remote_root)
    roots: List[str] = []
    for raw in relative_paths:
        p = raw.replace("\\", "/").strip().lstrip("/")
        if not p or p.startswith("../") or "/../" in f"/{p}/":
            continue
        if p not in roots:
            roots.append(p)
    if not roots:
        return [], [], "No valid paths selected."

    # One remote script: emit "ROOT\\trel" then "PATH\\trel" lines
    root_q = shlex.quote(remote_root)
    prune = _selective_prune_find_expr()
    lines = [
        "set +e",
        f"root={root_q}",
        'emit_root() { printf "ROOT\\t%s\\n" "$1"; }',
        'emit_path() { printf "PATH\\t%s\\n" "$1"; }',
    ]
    for p in roots:
        pq = shlex.quote(p)
        lines.append(f"rel={pq}")
        lines.append('target="$root/$rel"')
        lines.append(
            'if [ -f "$target" ] || [ -L "$target" ]; then '
            'emit_root "$rel"; emit_path "$rel"; '
            'elif [ -d "$target" ]; then '
            'emit_root "$rel"; emit_path "$rel"; '
            f'find "$target" -mindepth 1 {prune} -o -print 2>/dev/null | '
            'while IFS= read -r f; do '
            'case "$f" in "$root"/*) emit_path "${f#"$root"/}" ;; esac; '
            "done; "
            'else printf "MISS\\t%s\\n" "$rel"; fi'
        )
    cmd = "\n".join(lines)
    code, out, _sudo = ssh_remote_capture_sudo_fallback(
        server, cmd, timeout=120.0, always_retry=True
    )
    payload = _ssh_out_payload(out)
    if code != 0 and not payload.strip():
        return [], [], (f"Remote expand failed (exit {code})")[:120]

    found_roots: List[str] = []
    expanded: Set[str] = set()
    missing: List[str] = []
    for raw in payload.splitlines():
        line = raw.strip()
        if not line or "\t" not in line:
            continue
        kind, path = line.split("\t", 1)
        path = path.replace("\\", "/").strip().lstrip("/")
        if not path or path.startswith("../") or "/../" in f"/{path}/":
            continue
        if kind == "ROOT":
            if path not in found_roots:
                found_roots.append(path)
            expanded.add(path)
        elif kind == "PATH":
            # Skip if any path component is in skip set
            if any(part in _SELECTIVE_SKIP_NAMES for part in path.split("/")):
                continue
            expanded.add(path)
        elif kind == "MISS":
            missing.append(path)

    if not found_roots or not expanded:
        hint = ""
        if missing:
            hint = f" Missing: {', '.join(missing[:5])}"
        return [], [], ("No valid remote paths to download." + hint)[:160]
    return found_roots, sorted(expanded), ""


def action_rsync_download_selective(
    server: core.Server,
    relative_paths: List[str],
) -> None:
    """
    Download only the given remote relative paths (no --delete).
    Selected folders always include their full subtree.
    Progress HUD uses direction=download (shrinking bar).
    """
    local = server.web_local
    remote = server.web_remote
    if not local or not remote or not relative_paths:
        return
    local_path = Path(local).expanduser().resolve()
    try:
        local_path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"Cannot create local dir: {exc}")
        _pause()
        return
    remote_n = normalize_remote_path(remote)
    clean, transfer_paths, err = _expand_selective_download_paths(
        server, remote_n, relative_paths
    )
    if err or not clean or not transfer_paths:
        print(_c(_ANSI_YELLOW, f"  {err or 'No valid remote paths to download.'}"))
        _pause()
        return

    src = f"{_ssh_target(server)}:{remote_n.rstrip('/')}/"
    dest = str(local_path) + os.sep
    list_file = None
    try:
        fd, list_file = tempfile.mkstemp(prefix="ssh-gui-rsync-dl-", suffix=".txt")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            for p in transfer_paths:
                fh.write(p + "\n")
        argv = [
            "rsync",
            "-avz",
            "--files-from",
            list_file,
            "-r",
            *_rsync_reliability_flags(),
            *_rsync_progress_flags(),
            "-e",
            _rsync_ssh_e(server),
            src,
            dest,
        ]
        _print_info_panel(
            "Rsync download (selective)",
            [
                f"host:    {server.label}",
                f"remote:  {src}",
                f"local:   {dest}",
                f"paths:   {len(clean)} selected → {len(transfer_paths)} "
                "after folder expand (no --delete)",
                "note:    selected folders include full subtree",
                "confirm: y to run · Enter/N cancels",
            ],
        )
        print(_c(_ANSI_CYAN_DIM, "  Selected:"))
        for p in clean[:40]:
            print(_c(_ANSI_CYAN_DIM, f"    · {p}"))
        if len(clean) > 40:
            print(_c(_ANSI_CYAN_DIM, f"    · … +{len(clean) - 40} more"))
        print()
        if not _confirm_yn(
            "Download selected paths (folders = full subtree)?",
            default_yes=False,
        ):
            return
        try:
            run_rsync_pretty(argv, server, direction="download")
        except KeyboardInterrupt:
            print(f"\n{_CANCEL_HINT}")
            return
    finally:
        if list_file:
            try:
                os.unlink(list_file)
            except OSError:
                pass
    _pause()


# Backup dir for Keep-local-changes pull (listed in .git/info/exclude).
_PULL_KEEP_DIR = ".ssh-gui-pull-keep"


def _ssh_out_payload(out: str) -> str:
    """Drop ssh password prompts / CR noise from captured remote output."""
    lines: List[str] = []
    for ln in (out or "").splitlines():
        low = ln.lower()
        if "password:" in low and ("'s password" in low or "password: " in low):
            continue
        lines.append(ln.replace("\r", ""))
    return "\n".join(lines)


def _porcelain_paths(porcelain: str) -> List[str]:
    """Parse `git status --porcelain` into relative paths (handles renames)."""
    paths: List[str] = []
    for raw in (porcelain or "").splitlines():
        line = raw.rstrip("\r")
        if len(line) < 4:
            continue
        path = line[3:]
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        path = path.strip().strip('"')
        if not path or path.startswith(_PULL_KEEP_DIR):
            continue
        paths.append(path)
    # stable unique
    seen = set()
    out: List[str] = []
    for p in paths:
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out


def _dirty_path_kind(path: str) -> str:
    """Bucket dirty paths for the pull UX summary."""
    p = path.replace("\\", "/")
    if p == "core" or p.startswith("core/"):
        return "core"
    if (
        p.startswith("vendor/")
        or p in ("composer.lock", "composer.json", "composer.phar")
    ):
        return "vendor"
    return "site"


def _prompt_dirty_pull_choice(prompt: str = "Choice") -> Optional[str]:
    """Return 'discard' | 'keep' | 'select' | None (cancel)."""
    try:
        ans = input(
            f"{prompt} [D]iscard / [K]eep all / [S]elect / [C]ancel: "
        ).strip().lower()
    except (EOFError, KeyboardInterrupt):
        print(f"\n{_CANCEL_HINT}")
        return None
    if not ans or ans in ("c", "cancel", "q"):
        return None
    if ans in ("d", "discard"):
        return "discard"
    if ans in ("k", "keep"):
        return "keep"
    if ans in ("s", "select"):
        return "select"
    print(_c(_ANSI_YELLOW, "  Unknown choice — cancelled."))
    return None


def _kind_label(kind: str) -> str:
    if kind == "core":
        return "core"
    if kind == "vendor":
        return "vendor"
    return "site"


def pick_dirty_keep_paths(
    stdscr: "curses._CursesWindow",
    paths: List[str],
) -> Optional[List[str]]:
    """
    Multi-select dirty paths to KEEP after pull.
    Space toggles, Enter confirms, Esc cancels.
    Returns selected paths (may be empty), or None if cancelled.
    """
    if not paths:
        return []
    # Default: all selected (same as Keep all until user untoggles)
    selected = [True] * len(paths)
    focus = 0
    curses.curs_set(0)
    core._curses_blocking_input(stdscr)

    while True:
        stdscr.clear()
        h, w = stdscr.getmaxyx()
        core._safe_add(
            stdscr,
            0,
            0,
            "Select files to KEEP (unchecked → discarded by reset)",
            curses.A_BOLD,
        )
        core._safe_add(
            stdscr,
            1,
            0,
            "↑↓ move · Space toggle · a all · n none · Enter confirm · Esc cancel",
            curses.color_pair(2),
        )
        n_keep = sum(1 for s in selected if s)
        core._safe_add(
            stdscr,
            2,
            0,
            f"Keeping {n_keep}/{len(paths)}",
            curses.A_DIM,
        )
        top = 4
        visible = max(1, h - top - 1)
        focus = max(0, min(focus, len(paths) - 1))
        start_i = max(0, min(focus - visible + 1, max(0, len(paths) - visible)))
        for row_i, path in enumerate(paths[start_i : start_i + visible]):
            y = top + row_i
            i = start_i + row_i
            mark = "[x]" if selected[i] else "[ ]"
            kind = _kind_label(_dirty_path_kind(path))
            label = f"{mark} {path}  ({kind})"
            is_focus = i == focus
            if is_focus:
                try:
                    stdscr.addnstr(
                        y, 0, " " * max(0, w - 1), w - 1, curses.color_pair(1)
                    )
                except curses.error:
                    pass
                attr = curses.color_pair(1) | curses.A_BOLD
            else:
                attr = curses.A_NORMAL
            core._safe_add(stdscr, y, 2, label[: max(0, w - 3)], attr)
        stdscr.refresh()

        key = _getch_blocking(stdscr)
        if key in (curses.KEY_UP, ord("k")):
            focus = (focus - 1) % len(paths)
        elif key in (curses.KEY_DOWN, ord("j")):
            focus = (focus + 1) % len(paths)
        elif key == ord(" "):
            selected[focus] = not selected[focus]
        elif key in (ord("a"), ord("A")):
            selected = [True] * len(paths)
        elif key in (ord("n"), ord("N")):
            selected = [False] * len(paths)
        elif key in (27, ord("q")):
            return None
        elif key in (curses.KEY_ENTER, 10, 13):
            return [p for p, on in zip(paths, selected) if on]


def _pull_keep_cleanup_script(path_q: str) -> str:
    """Remove leftover Keep dir + .git/info/exclude entry (idempotent)."""
    keep_root = shlex.quote(_PULL_KEEP_DIR)
    return f"""
cd {path_q} 2>/dev/null || exit 0
KEEP_ROOT={keep_root}
rm -rf -- "$KEEP_ROOT"
EXCLUDE=.git/info/exclude
if [ -f "$EXCLUDE" ]; then
  grep -vxF "$KEEP_ROOT/" "$EXCLUDE" > "$EXCLUDE.tmp" 2>/dev/null \\
    && mv "$EXCLUDE.tmp" "$EXCLUDE" \\
    || rm -f "$EXCLUDE.tmp"
fi
"""


def _cleanup_remote_pull_keep(server: core.Server, path: str) -> None:
    """Best-effort remote cleanup of .ssh-gui-pull-keep after keep/abort."""
    path_q = shlex.quote(normalize_remote_path(path))
    try:
        ssh_remote_capture_sudo_fallback(
            server,
            _pull_keep_cleanup_script(path_q),
            timeout=60.0,
            always_retry=True,
        )
    except Exception:  # noqa: BLE001 — never block the UI on cleanup
        pass


def _git_pull_keep_script(
    path_q: str,
    pull_snip: str,
    keep_paths: List[str],
) -> str:
    """
    Backup only keep_paths → exclude dir → reset --hard → pull → restore.
    Unlisted dirty files are discarded by the reset.
    Always removes .ssh-gui-pull-keep + exclude entry on script EXIT (success or fail).
    """
    keep_root = shlex.quote(_PULL_KEEP_DIR)
    copy_lines: List[str] = []
    for p in keep_paths:
        pq = shlex.quote(p)
        copy_lines.append(
            f"""
if [ -e {pq} ] || [ -L {pq} ]; then
  mkdir -p "$KEEP/$(dirname -- {pq})"
  cp -a -- {pq} "$KEEP"/{pq}
  printf '%s\\n' {pq} >> "$KEEP/MANIFEST"
fi
"""
        )
    copies = "\n".join(copy_lines) if copy_lines else "true\n"
    return f"""
set -e
cd {path_q}
KEEP_ROOT={keep_root}
STAMP=$(date +%Y%m%d-%H%M%S)
KEEP="$KEEP_ROOT/$STAMP"
EXCLUDE=.git/info/exclude
cleanup_keep() {{
  rm -rf -- "$KEEP_ROOT"
  if [ -f "$EXCLUDE" ]; then
    grep -vxF "$KEEP_ROOT/" "$EXCLUDE" > "$EXCLUDE.tmp" 2>/dev/null \\
      && mv "$EXCLUDE.tmp" "$EXCLUDE" \\
      || rm -f "$EXCLUDE.tmp"
  fi
}}
trap cleanup_keep EXIT
mkdir -p "$KEEP"
mkdir -p .git/info
touch "$EXCLUDE"
grep -qxF "$KEEP_ROOT/" "$EXCLUDE" 2>/dev/null || echo "$KEEP_ROOT/" >> "$EXCLUDE"
: > "$KEEP/MANIFEST"
git status --porcelain > "$KEEP/status.before" || true
{copies}
echo "Keep: backed up $(wc -l < "$KEEP/MANIFEST" | tr -d ' ') path(s) -> $KEEP"
git reset --hard HEAD
{pull_snip}
if [ -f "$KEEP/MANIFEST" ]; then
  while IFS= read -r path || [ -n "$path" ]; do
    [ -z "$path" ] && continue
    if [ -e "$KEEP/$path" ] || [ -L "$KEEP/$path" ]; then
      mkdir -p "$(dirname -- "$path")"
      cp -a -- "$KEEP/$path" "$path"
    fi
  done < "$KEEP/MANIFEST"
  echo "Keep: restored overwrite from $KEEP"
fi
echo "Keep: cleaned $KEEP_ROOT"
"""


def _git_pull_ff_snippet(server: core.Server) -> str:
    """Shell fragment: ff-only pull (auth URL when git_user/token set)."""
    if server.git_user and server.git_token:
        u = urllib.parse.quote(server.git_user, safe="")
        t = urllib.parse.quote(server.git_token, safe="")
        return f"""
ORIGIN=$(git remote get-url origin)
case "$ORIGIN" in
  https://*)
    REST=${{ORIGIN#https://}}
    REST=${{REST#*@}}
    AUTH_URL="https://{u}:{t}@$REST"
    git pull --ff-only "$AUTH_URL"
    ;;
  *)
    git pull --ff-only
    ;;
esac
"""
    return "git pull --ff-only\n"


def remote_git_dirty_list(
    server: core.Server,
) -> Tuple[int, List[str], str]:
    """
    Return (code, porcelain paths, raw payload). code!=0 → probe failed.
    Does not modify the remote.
    """
    if not server.web_remote:
        return 1, [], "no web_remote"
    path_q = shlex.quote(normalize_remote_path(server.web_remote))
    cmd = f"cd {path_q} && git status --porcelain"
    code, out, _sudo = ssh_remote_capture_sudo_fallback(
        server, cmd, timeout=60.0, always_retry=True
    )
    payload = _ssh_out_payload(out)
    if code != 0:
        return code, [], payload
    return 0, _porcelain_paths(payload), payload


def action_git_pull(
    server: core.Server,
    stdscr: Optional["curses._CursesWindow"] = None,
) -> None:
    """
    git pull --ff-only on web_remote.
    If dirty: Discard (reset --hard + pull, y/N), Keep all, or Select
    (curses multi-select: kept → same exclude/backup/restore; unkept →
    discarded by reset). Never pushes.
    """
    if not server.web_remote:
        return
    path = normalize_remote_path(server.web_remote)
    path_q = shlex.quote(path)
    pull_snip = _git_pull_ff_snippet(server)

    info_lines = [
        f"host:  {server.label}",
        f"path:  {path}",
        f"mode:  git pull --ff-only",
    ]
    if server.git_user:
        info_lines.append(f"auth:  {server.git_user} (token: set)")
    else:
        info_lines.append("auth:  none in Edit (OK for public/SSH remotes)")
    info_lines.append("note:  non-sudo first; sudo -S fallback if password in YAML")
    info_lines.append(_RUN_KEYS_NOTE)
    _print_info_panel("Git pull", info_lines)

    print(_c(_ANSI_CYAN_DIM, "  Checking remote working tree…"))
    try:
        probe_code, dirty_paths, probe_out = remote_git_dirty_list(server)
    except KeyboardInterrupt:
        print(f"\n{_CANCEL_HINT}")
        return
    if probe_code != 0:
        _print_error_panel(
            "Could not read git status",
            [f"host: {server.label}", f"path: {path}"],
            probe_out,
        )
        _pause()
        return

    mode = "clean"  # clean | discard | keep
    keep_paths: List[str] = []
    if dirty_paths:
        by_kind: Dict[str, List[str]] = {"core": [], "vendor": [], "site": []}
        for p in dirty_paths:
            by_kind[_dirty_path_kind(p)].append(p)
        lines = [
            f"{len(dirty_paths)} dirty path(s) on remote — pull needs a clean tree.",
            "Discard = git reset --hard HEAD, then pull (loses all local edits).",
            f"Keep    = backup all to {_PULL_KEEP_DIR}/, reset, pull, restore.",
            "Select  = choose which files to keep (Space); rest discarded by reset.",
            "",
        ]
        for kind, label in (
            ("core", "Drupal core"),
            ("vendor", "Composer / vendor"),
            ("site", "Site-specific"),
        ):
            group = by_kind[kind]
            if not group:
                continue
            lines.append(f"{label}:")
            for p in group:
                lines.append(f"  · {p}")
            lines.append("")
        _print_info_panel("Local changes on remote", lines)
        choice = _prompt_dirty_pull_choice()
        if choice is None:
            return
        if choice == "discard":
            if not _confirm_yn(
                "Discard ALL listed local changes on the remote?",
                default_yes=False,
            ):
                print(_c(_ANSI_YELLOW, "  Cancelled — nothing discarded."))
                _pause()
                return
            mode = "discard"
        elif choice == "keep":
            mode = "keep"
            keep_paths = list(dirty_paths)
        else:  # select
            if stdscr is None:
                print(
                    _c(
                        _ANSI_RED,
                        "  Select needs the TUI window — use Keep/Discard, or reopen →.",
                    )
                )
                _pause()
                return
            # Picker needs curses; we are suspended (endwin) for stdout panels
            curses.reset_prog_mode()
            core._curses_blocking_input(stdscr)
            try:
                picked = pick_dirty_keep_paths(stdscr, dirty_paths)
            finally:
                curses.def_prog_mode()
                curses.endwin()
            if picked is None:
                print(_c(_ANSI_YELLOW, "  Select cancelled."))
                _pause()
                return
            if not picked:
                if not _confirm_yn(
                    "No files selected — discard ALL local changes?",
                    default_yes=False,
                ):
                    print(_c(_ANSI_YELLOW, "  Cancelled."))
                    _pause()
                    return
                mode = "discard"
            else:
                mode = "keep"
                keep_paths = picked
                print(
                    _c(
                        _ANSI_CYAN_DIM,
                        f"  Keeping {len(keep_paths)}/{len(dirty_paths)} path(s); "
                        "rest discarded by reset.",
                    )
                )
    else:
        print(_c(_ANSI_GREEN, "  Working tree clean."))

    if mode == "discard":
        remote_script = f"""
set -e
cd {path_q}
echo "Discard: git reset --hard HEAD"
git reset --hard HEAD
{pull_snip}
"""
    elif mode == "keep":
        remote_script = _git_pull_keep_script(path_q, pull_snip, keep_paths)
    else:
        remote_script = f"""
set -e
cd {path_q}
{pull_snip}
"""

    # Blank after clean/dirty status before confirm wait
    print()
    if not _pause("Press Enter to run…"):
        return
    try:
        code, out, used_sudo = ssh_remote_capture_sudo_fallback(
            server, remote_script, timeout=300.0, always_retry=True
        )
    except KeyboardInterrupt:
        print(f"\n{_CANCEL_HINT}")
        if mode == "keep":
            print(_c(_ANSI_CYAN_DIM, f"  Cleaning leftover {_PULL_KEEP_DIR}/…"))
            _cleanup_remote_pull_keep(server, path)
        return
    _print_git_pull_output(_ssh_out_payload(out))
    if used_sudo:
        print("  used: sudo -S")
    print(f"Exit: {code}")
    # Belt-and-suspenders: remote trap should have cleaned; sweep again after keep
    if mode == "keep":
        _cleanup_remote_pull_keep(server, path)
    _pause()


def _colorize_git_log_line(line: str) -> str:
    """Light colorization: yellow hash, rest default (else whole line yellow)."""
    s = line.rstrip("\n")
    m = re.match(r"^([0-9a-f]{7,40})(\s.*)?$", s, re.IGNORECASE)
    if m:
        rest = m.group(2) or ""
        return _c(_ANSI_YELLOW, m.group(1)) + rest
    return _c(_ANSI_YELLOW, s)


def _parse_git_log_rows(out: str) -> List[Dict[str, str]]:
    """
    Parse `git log --pretty=format:%h%x09%H%x09%ad%x09%an%x09%s` rows.
    Returns list of {short, full, date, author, subject}.
    """
    rows: List[Dict[str, str]] = []
    for raw in (out or "").splitlines():
        line = raw.strip()
        if not line or "password:" in line.lower():
            continue
        parts = line.split("\t")
        if len(parts) < 5:
            # Fallback: "%h %ad %an %s" style (space-separated hash first)
            m = re.match(
                r"^([0-9a-f]{7,40})\s+(\S+)\s+(\S+)\s+(.*)$",
                line,
                re.IGNORECASE,
            )
            if not m:
                continue
            rows.append(
                {
                    "short": m.group(1),
                    "full": m.group(1),
                    "date": m.group(2),
                    "author": m.group(3),
                    "subject": m.group(4),
                }
            )
            continue
        rows.append(
            {
                "short": parts[0].strip(),
                "full": parts[1].strip(),
                "date": parts[2].strip(),
                "author": parts[3].strip(),
                "subject": "\t".join(parts[4:]).strip(),
            }
        )
    return rows


def _confirm_type_token(prompt: str, expected: str) -> bool:
    """Second confirmation: user must type `expected` exactly (case-insensitive for hashes)."""
    try:
        ans = input(prompt).strip()
    except (EOFError, KeyboardInterrupt):
        print(f"\n{_CANCEL_HINT}")
        return False
    return ans.lower() == expected.lower()


def action_git_restore_commit(
    server: core.Server,
    *,
    path: str,
    commit_short: str,
    commit_full: str,
    subject: str,
) -> None:
    """
    Restore remote site to an old commit for deploy rollback.
    Creates a local backup branch, then `git reset --hard <commit>`.
    Double confirm: y/N, then type the short hash. Never pushes.
    """
    path_q = shlex.quote(path)
    full_q = shlex.quote(commit_full)
    _print_info_panel(
        "Restore commit (rollback)",
        [
            f"host:     {server.label}",
            f"path:     {path}",
            f"commit:   {commit_short}  {subject}",
            "action:   git branch ssh-gui-backup-…  then  git reset --hard <commit>",
            "effect:   moves branch tip; working tree matches that commit",
            "safety:   backup branch kept on remote (no push)",
            "warn:     discards uncommitted local changes on the remote tree",
        ],
    )
    print(
        _c(
            _ANSI_YELLOW,
            "  This is a hard rollback on the remote deploy tree. Later commits stay",
        )
    )
    print(
        _c(
            _ANSI_YELLOW,
            "  reachable via the backup branch / reflog until pruned — nothing is pushed.",
        )
    )
    print()
    # Confirm 1 — explicit y/N (default no)
    if not _confirm_yn(
        f"Confirm 1/2 — reset --hard to {commit_short}?",
        default_yes=False,
    ):
        print(_c(_ANSI_YELLOW, "  Cancelled — nothing changed."))
        return
    # Confirm 2 — must type the short hash (not a second accidental 'y')
    print()
    print(
        _c(
            _ANSI_YELLOW,
            f"  Confirm 2/2 — type the commit hash exactly to proceed: {commit_short}",
        )
    )
    if not _confirm_type_token("  Hash: ", commit_short):
        print(_c(_ANSI_YELLOW, "  Hash mismatch — cancelled. Nothing changed."))
        return

    script = f"""
set -e
cd {path_q}
BEFORE=$(git rev-parse --short HEAD)
BEFORE_FULL=$(git rev-parse HEAD)
TARGET=$(git rev-parse --verify {full_q})
STAMP=$(date +%Y%m%d-%H%M%S)
BACKUP="ssh-gui-backup-${{BEFORE}}-${{STAMP}}"
echo "HEAD before: $BEFORE_FULL"
echo "Backup branch: $BACKUP"
git branch "$BACKUP"
echo "Reset --hard -> {commit_short}"
git reset --hard "$TARGET"
echo "HEAD after:  $(git rev-parse HEAD)"
git log -1 --oneline --decorate
git status -sb
"""
    print()
    try:
        code, out, used_sudo = ssh_remote_capture_sudo_fallback(
            server, script, timeout=120.0, always_retry=True
        )
    except KeyboardInterrupt:
        print(f"\n{_CANCEL_HINT}")
        return
    text = _ssh_out_payload(out)
    if text.strip():
        for line in text.splitlines():
            print(_c(_ANSI_CYAN_DIM, f"  {line}"))
    if used_sudo:
        print(_c(_ANSI_CYAN_DIM, "  used: sudo -S"))
    if code == 0:
        _print_success_line(
            f"[success] Restored to {commit_short} (backup branch created on remote)"
        )
    else:
        _print_error_panel(
            "Restore failed",
            [f"host: {server.label}", f"commit: {commit_short}", f"exit: {code}"],
            text,
        )


def action_commit_history(server: core.Server, limit: int = 20) -> None:
    """
    Show recent commits; optional restore (reset --hard) with double confirmation.
    """
    if not server.web_remote:
        return
    path = normalize_remote_path(server.web_remote)
    path_q = shlex.quote(path)
    # Tab-separated so we can parse hash/date/author/subject reliably
    fmt = "%h%x09%H%x09%ad%x09%an%x09%s"
    fmt_q = shlex.quote(fmt)
    cmd = (
        f"git -C {path_q} log -n {int(limit)} --date=short --pretty=format:{fmt_q}"
    )
    _print_info_panel(
        "Git history",
        [
            f"host:  {server.label}",
            f"path:  {path}",
            f"cmd:   git log -n {limit} --pretty=…",
            "next:  pick a number to restore that commit (reset --hard), or leave blank",
            "note:  non-sudo first; sudo -S fallback if password in YAML",
            _RUN_KEYS_NOTE,
        ],
    )
    if not _pause("Press Enter to run…"):
        return
    print()  # blank after top Enter
    try:
        code, out, used_sudo = ssh_remote_capture_sudo_fallback(
            server, cmd, timeout=60.0, always_retry=True
        )
    except KeyboardInterrupt:
        print(f"\n{_CANCEL_HINT}")
        return
    payload = _ssh_out_payload(out)
    rows = _parse_git_log_rows(payload)
    if code != 0:
        _print_error_panel(
            "Git history failed",
            [
                f"host: {server.label}",
                f"path: {path}",
                f"exit: {code}",
            ],
            payload,
        )
        _pause()
        return
    if not rows:
        print(_c(_ANSI_YELLOW, "(no commits)"))
        print()
        _pause()
        return

    print(_c(_ANSI_CYAN, "-" * 56))
    for i, row in enumerate(rows, start=1):
        label = f"{row['short']}  {row['date']}  {row['author']}  {row['subject']}"
        num = f"{i:2d}."
        print(f"  {_c(_ANSI_CYAN_DIM, num)} {_colorize_git_log_line(label)}")
    print(_c(_ANSI_CYAN, "-" * 56))
    if used_sudo:
        print(_c(_ANSI_CYAN_DIM, "  used: sudo -S"))
    print()
    print(
        _c(
            _ANSI_CYAN_DIM,
            "  Restore: enter commit number · Enter / q leaves without changes",
        )
    )
    try:
        choice = input("  # ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print(f"\n{_CANCEL_HINT}")
        _pause()
        return
    if not choice or choice in ("q", "quit"):
        _pause()
        return
    if not choice.isdigit():
        print(_c(_ANSI_YELLOW, "  Not a number — cancelled."))
        _pause()
        return
    idx = int(choice)
    if idx < 1 or idx > len(rows):
        print(_c(_ANSI_YELLOW, "  Out of range — cancelled."))
        _pause()
        return
    row = rows[idx - 1]
    print()
    action_git_restore_commit(
        server,
        path=path,
        commit_short=row["short"],
        commit_full=row["full"],
        subject=row["subject"],
    )
    print()
    _pause()


def action_rsync_download(server: core.Server) -> None:
    """Download remote web_remote → local web_local (simple rsync output, like upload)."""
    local = server.web_local
    remote = server.web_remote
    if not local or not remote:
        return
    local_path = Path(local).expanduser()
    try:
        local_path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"Cannot create local dir: {exc}")
        _pause()
        return

    remote = normalize_remote_path(remote)
    src = f"{_ssh_target(server)}:{remote}/"
    dest = str(local_path) + os.sep
    argv = [
        "rsync",
        "-avz",
        "--delete",
        *_rsync_reliability_flags(),
        *_rsync_progress_flags(),
        "-e",
        _rsync_ssh_e(server),
        src,
        dest,
    ]
    _print_info_panel(
        "Rsync download",
        [
            f"host:    {server.label}",
            f"remote:  {src}",
            f"local:   {dest}",
            "confirm: y to run · Enter/N cancels · Esc / ← in menu to leave",
        ],
    )
    if not _confirm_yn("Run download rsync?", default_yes=False):
        return
    try:
        run_rsync_pretty(argv, server, direction="download")
    except KeyboardInterrupt:
        print(f"\n{_CANCEL_HINT}")
        return
    _pause()



def host_actions_menu(
    stdscr: "curses._CursesWindow",
    config_path: Path,
    server: core.Server,
) -> core.Server:
    """
    Runtime actions only. Paths/creds are configured via Edit (e).
    ← / q returns to main list.
    Vault cache expiry interrupts in place with the unlock screen.
    """
    focus = 0  # index into selectable action list
    status = ""
    is_git: Optional[bool] = None
    has_vendor: Optional[bool] = None
    detected = False
    core._curses_blocking_input(stdscr)

    while True:
        if not core.require_vault_unlock(stdscr, config_path):
            return server
        for s in core.load_servers(config_path):
            if s.name == server.name:
                server = s
                break

        has_remote = bool(server.web_remote)
        has_local = bool(server.web_local)
        can_upload = has_remote and has_local
        can_chmod = has_remote

        if has_remote and not detected:
            status = "Detecting remote git / vendor…"
            stdscr.clear()
            core._safe_add(stdscr, 0, 2, server.name, curses.color_pair(4) | curses.A_BOLD)
            core._safe_add(stdscr, 2, 2, status, curses.color_pair(2))
            stdscr.refresh()
            try:
                is_git, has_vendor = remote_detect_flags(server)
                bits = []
                bits.append("git" if is_git else "no git")
                bits.append("vendor" if has_vendor else "no vendor")
                status = "Remote: " + ", ".join(bits) + "."
            except Exception as exc:  # noqa: BLE001
                is_git = False
                has_vendor = False
                status = f"Detect failed: {exc}"
            detected = True
        elif not has_remote:
            is_git = False
            has_vendor = False
            status = "Set web_remote (and web_local) in Edit (e) to enable actions."

        # Global toggles from [⛯] Settings (apply to ALL hosts)
        toggles = core.action_toggles(config_path)
        show_git = toggles.get("git", True)
        show_deploy = toggles.get("deploy", True)
        show_vendor = toggles.get("vendor", True)
        show_mysql = toggles.get("mysql", True)

        # Selectable actions only (section labels are visual)
        # (id, label, enabled)
        git_actions: List[Tuple[str, str, bool]] = []
        if show_git:
            if is_git:
                git_actions.append(("git_pull", "Pull", True))
                git_actions.append(("git_log", "History", True))
            elif has_remote:
                git_actions.append(("git_pull", "Pull  (not a git repo)", False))
                git_actions.append(("git_log", "History  (not a git repo)", False))
            else:
                git_actions.append(("git_pull", "Pull  (set web_remote in Edit)", False))
                git_actions.append(("git_log", "History  (set web_remote in Edit)", False))

        deploy_actions: List[Tuple[str, str, bool]] = []
        if show_deploy:
            if can_upload:
                deploy_actions.append(("upload", "Rsync upload + fix permissions", True))
                deploy_actions.append(
                    ("upload_selective", "Rsync upload (selective)", True)
                )
                deploy_actions.append(("download", "Rsync download", True))
                deploy_actions.append(
                    ("download_selective", "Rsync download (selective)", True)
                )
            else:
                deploy_actions.append(
                    ("upload", "Rsync upload + fix permissions  (set web_local + web_remote in Edit)", False)
                )
                deploy_actions.append(
                    (
                        "upload_selective",
                        "Rsync upload (selective)  (set web_local + web_remote in Edit)",
                        False,
                    )
                )
                deploy_actions.append(
                    ("download", "Rsync download  (set web_local + web_remote in Edit)", False)
                )
                deploy_actions.append(
                    (
                        "download_selective",
                        "Rsync download (selective)  (set web_local + web_remote in Edit)",
                        False,
                    )
                )
            if can_chmod:
                deploy_actions.append(("chmod", "Fix permissions only (dirs 755 / files 644)", True))
            else:
                deploy_actions.append(("chmod", "Fix permissions only  (set web_remote in Edit)", False))

        # Vendor group only when remote web_remote/vendor exists
        vendor_actions: List[Tuple[str, str, bool]] = []
        if show_vendor and has_vendor:
            can_db_xfer = bool(has_local)
            vendor_actions = [
                ("drush_cr", "Rebuild cache", True),
                ("drush_updb", "Database: Update", True),
                (
                    "drush_db_export",
                    "Database: Export"
                    if can_db_xfer
                    else "Database: Export  (set web_local in Edit)",
                    can_db_xfer,
                ),
                ("drush_db_import", "Database: Import", True),
                ("drush_uli", "Admin login", True),
                ("drush_cim", "Config: Import", True),
                ("drush_cex", "Config: Export", True),
            ]

        # MySQL group when web_remote is set (raw mysqldump/mysql)
        mysql_actions: List[Tuple[str, str, bool]] = []
        if show_mysql and has_remote:
            can_db_xfer = bool(has_local)
            mysql_actions = [
                ("mysql_clear_cache", "Clear cache", True),
                (
                    "mysql_db_export",
                    "Database: Export"
                    if can_db_xfer
                    else "Database: Export  (set web_local in Edit)",
                    can_db_xfer,
                ),
                ("mysql_db_import", "Database: Import", True),
            ]

        selectable: List[Tuple[str, str, bool]] = [
            *git_actions,
            *deploy_actions,
            *vendor_actions,
            *mysql_actions,
            ("back", "← Back to host list", True),
        ]

        # Display rows: ('section', title) | ('item', selectable_index)
        git_n = len(git_actions)
        deploy_n = len(deploy_actions)
        vendor_n = len(vendor_actions)
        mysql_n = len(mysql_actions)
        display: List[Tuple[str, Any]] = []
        if git_n:
            display.append(("section", "Git"))
            display.extend(("item", i) for i in range(git_n))
        if deploy_n:
            display.append(("section", "Deploy"))
            display.extend(("item", git_n + i) for i in range(deploy_n))
        if vendor_n:
            display.append(("section", "Vendor"))
            display.extend(("item", git_n + deploy_n + i) for i in range(vendor_n))
        if mysql_n:
            display.append(("section", "MySQL"))
            display.extend(
                ("item", git_n + deploy_n + vendor_n + i) for i in range(mysql_n)
            )
        display.append(("blank", None))
        display.append(("item", len(selectable) - 1))  # back

        stdscr.clear()
        h, w = stdscr.getmaxyx()
        # Header: host name prominent
        core._safe_add(stdscr, 0, 2, server.name, curses.color_pair(4) | curses.A_BOLD)
        core._safe_add(stdscr, 1, 2, f"{server.user}@{server.host}:{server.port}", curses.A_DIM)
        core._safe_add(
            stdscr,
            2,
            2,
            "Enter run · ← / q back · paths in Edit (e)",
            curses.color_pair(2),
        )
        if status:
            core._safe_add(stdscr, 3, 2, status[: max(0, w - 3)], curses.A_DIM)

        summary = f"remote {server.web_remote or '—'}   local {server.web_local or '—'}"
        core._safe_add(stdscr, 4, 2, summary[: max(0, w - 3)], curses.A_DIM)

        top = 6
        focus = max(0, min(focus, len(selectable) - 1))
        for row_i, (kind, payload) in enumerate(display):
            y = top + row_i
            if y >= h - 1:
                break
            if kind == "blank":
                continue
            if kind == "section":
                # Gray group label
                core._safe_add(
                    stdscr,
                    y,
                    2,
                    str(payload),
                    curses.color_pair(8) | curses.A_BOLD,
                )
                continue

            item_i = int(payload)
            action_id, label, enabled = selectable[item_i]
            selected = item_i == focus
            if selected and enabled:
                try:
                    stdscr.addnstr(y, 0, " " * max(0, w - 1), w - 1, curses.color_pair(1))
                except curses.error:
                    pass
                attr = curses.color_pair(1) | curses.A_BOLD
            elif selected and not enabled:
                try:
                    stdscr.addnstr(y, 0, " " * max(0, w - 1), w - 1, curses.A_DIM)
                except curses.error:
                    pass
                attr = curses.A_DIM | curses.A_BOLD
            elif not enabled:
                attr = curses.A_DIM
            else:
                attr = curses.color_pair(4) if action_id != "back" else curses.A_NORMAL
            prefix = "    " if enabled else "    · "
            core._safe_add(stdscr, y, 0, (prefix + label)[: max(0, w - 1)], attr)

        stdscr.refresh()
        key = _getch_vault_aware(stdscr, config_path)
        if key is None:
            return server
        if key in (curses.KEY_UP, ord("k")):
            focus = (focus - 1) % len(selectable)
        elif key in (curses.KEY_DOWN, ord("j")):
            focus = (focus + 1) % len(selectable)
        elif key in (curses.KEY_LEFT, 27, ord("q")):
            return server
        elif key in (curses.KEY_ENTER, 10, 13):
            if not core.require_vault_unlock(stdscr, config_path):
                return server
            action, _label, enabled = selectable[focus]
            if action == "back":
                return server
            if not enabled:
                status = "Disabled — set paths in Edit (e), then reopen →."
                continue
            if action == "git_pull":
                _suspend_curses(stdscr)
                try:
                    action_git_pull(server, stdscr=stdscr)
                finally:
                    _resume_curses(stdscr)
                status = "Git pull finished."
            elif action == "git_log":
                _suspend_curses(stdscr)
                try:
                    action_commit_history(server)
                finally:
                    _resume_curses(stdscr)
                status = "Commit history finished."
            elif action == "upload":
                _suspend_curses(stdscr)
                try:
                    action_rsync_upload(server)
                finally:
                    _resume_curses(stdscr)
                status = "Upload finished."
            elif action == "upload_selective":
                local_root = Path(server.web_local or "").expanduser()
                remote_root = normalize_remote_path(server.web_remote or "")
                picked = pick_selective_upload_paths(
                    stdscr,
                    server,
                    local_root,
                    remote_root,
                    config_path=config_path,
                )
                if picked:
                    _suspend_curses(stdscr)
                    try:
                        action_rsync_upload_selective(server, picked)
                    finally:
                        _resume_curses(stdscr)
                    status = f"Selective upload finished ({len(picked)} path(s))."
                else:
                    status = "Selective upload cancelled."
            elif action == "download":
                _suspend_curses(stdscr)
                try:
                    action_rsync_download(server)
                finally:
                    _resume_curses(stdscr)
                status = "Download finished."
            elif action == "download_selective":
                local_root = Path(server.web_local or "").expanduser()
                remote_root = normalize_remote_path(server.web_remote or "")
                picked = pick_selective_download_paths(
                    stdscr,
                    server,
                    local_root,
                    remote_root,
                    config_path=config_path,
                )
                if picked:
                    _suspend_curses(stdscr)
                    try:
                        action_rsync_download_selective(server, picked)
                    finally:
                        _resume_curses(stdscr)
                    status = f"Selective download finished ({len(picked)} path(s))."
                else:
                    status = "Selective download cancelled."
            elif action == "chmod":
                _suspend_curses(stdscr)
                try:
                    action_fix_permissions(server)
                finally:
                    _resume_curses(stdscr)
                status = "Permissions fix finished."
            elif action == "drush_cr":
                _suspend_curses(stdscr)
                try:
                    server = action_drush(
                        server, "Rebuild cache", "cr", config_path=config_path
                    )
                finally:
                    _resume_curses(stdscr)
                status = "Rebuild cache finished."
            elif action == "drush_updb":
                _suspend_curses(stdscr)
                try:
                    server = action_drush(
                        server,
                        "Database: Update",
                        "updatedb -y",
                        config_path=config_path,
                    )
                finally:
                    _resume_curses(stdscr)
                status = "Database: Update finished."
            elif action == "drush_db_export":
                _suspend_curses(stdscr)
                try:
                    server = action_db_export_drush(server, config_path=config_path)
                finally:
                    _resume_curses(stdscr)
                status = "Database: Export (Vendor) finished."
            elif action == "drush_db_import":
                source = pick_dump_source(stdscr)
                dump: Optional[str] = None
                if source == "local":
                    start = None
                    dumps = _local_dumps_dir(server)
                    if dumps and dumps.is_dir():
                        start = str(dumps)
                    elif server.web_local:
                        start = server.web_local
                    dump = pick_local_dump_file(stdscr, start)
                elif source == "remote":
                    start_r = "/tmp"
                    if server.web_remote:
                        parent = str(Path(normalize_remote_path(server.web_remote)).parent)
                        if parent:
                            start_r = parent
                    dump = pick_remote_dump_file(stdscr, server, start_r)
                if source and dump:
                    _suspend_curses(stdscr)
                    try:
                        server = action_db_import_drush(
                            server,
                            dump,
                            source=source,
                            config_path=config_path,
                        )
                    finally:
                        _resume_curses(stdscr)
                    status = "Database: Import (Vendor) finished."
                else:
                    status = "Import cancelled."
            elif action == "drush_uli":
                _suspend_curses(stdscr)
                try:
                    server = action_drush(
                        server, "Admin login", "uli", config_path=config_path
                    )
                finally:
                    _resume_curses(stdscr)
                status = "Admin login finished."
            elif action == "drush_cim":
                _suspend_curses(stdscr)
                try:
                    server = action_drush(
                        server, "Config: Import", "cim", config_path=config_path
                    )
                finally:
                    _resume_curses(stdscr)
                status = "Config import finished."
            elif action == "drush_cex":
                _suspend_curses(stdscr)
                try:
                    server = action_drush(
                        server, "Config: Export", "cex", config_path=config_path
                    )
                finally:
                    _resume_curses(stdscr)
                status = "Config export finished."
            elif action == "mysql_clear_cache":
                _suspend_curses(stdscr)
                try:
                    server = action_mysql_clear_cache(
                        server,
                        config_path=config_path,
                        has_vendor=bool(has_vendor),
                    )
                finally:
                    _resume_curses(stdscr)
                status = "MySQL: Clear cache finished."
            elif action == "mysql_db_export":
                _suspend_curses(stdscr)
                try:
                    server = action_db_export_mysql(
                        server,
                        config_path=config_path,
                        has_vendor=bool(has_vendor),
                    )
                finally:
                    _resume_curses(stdscr)
                status = "Database: Export (MySQL) finished."
            elif action == "mysql_db_import":
                source = pick_dump_source(stdscr)
                dump = None
                if source == "local":
                    start = None
                    dumps = _local_dumps_dir(server)
                    if dumps and dumps.is_dir():
                        start = str(dumps)
                    elif server.web_local:
                        start = server.web_local
                    dump = pick_local_dump_file(stdscr, start)
                elif source == "remote":
                    start_r = "/tmp"
                    if server.web_remote:
                        parent = str(Path(normalize_remote_path(server.web_remote)).parent)
                        if parent:
                            start_r = parent
                    dump = pick_remote_dump_file(stdscr, server, start_r)
                if source and dump:
                    _suspend_curses(stdscr)
                    try:
                        server = action_db_import_mysql(
                            server,
                            dump,
                            source=source,
                            config_path=config_path,
                            has_vendor=bool(has_vendor),
                        )
                    finally:
                        _resume_curses(stdscr)
                    status = "Database: Import (MySQL) finished."
                else:
                    status = "Import cancelled."
