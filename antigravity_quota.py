"""Read official Antigravity quota percentages via the documented `agy` CLI `/usage` command.

Uses a hidden Windows ConPTY (stdlib ctypes only) to run `agy.exe`, invoke `/usage`,
parse the official TUI quota summary, and exit cleanly with zero model token usage.
No undocumented local services or private OAuth extraction are used.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import threading
import time

from account_transport import codex_environment
from monitor import Limits, Meter

_AGY_LOCK = threading.Lock()
_PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE = 0x00020016
_EXTENDED_STARTUPINFO_PRESENT = 0x00080000


def find_agy() -> str | None:
    """Locate the official Antigravity CLI binary without consulting implicit cwd."""
    local_app = os.getenv("LOCALAPPDATA", "")
    if local_app:
        default_bin = Path(local_app) / "agy" / "bin" / "agy.exe"
        if default_bin.is_file():
            return str(default_bin)
    if os.name == "nt":
        cmd_fallback: str | None = None
        for folder in os.get_exec_path():
            directory = Path(folder.strip('"'))
            if not directory.is_absolute():
                continue
            exe_cand = directory / "agy.exe"
            if exe_cand.is_file():
                return str(exe_cand)
            if cmd_fallback is None:
                cmd_cand = directory / "agy.cmd"
                if cmd_cand.is_file():
                    cmd_fallback = str(cmd_cand)
        return cmd_fallback
    import shutil
    return shutil.which("agy")


def _find_trusted_workdir(settings_path: Path | None = None) -> str:
    """Pick an existing workspace directory the user already trusted in `agy` settings."""
    cfg_path = settings_path or (Path.home() / ".gemini" / "antigravity-cli" / "settings.json")
    candidates: list[Path] = []
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        workspaces = raw.get("trustedWorkspaces") if isinstance(raw, dict) else None
        if isinstance(workspaces, list):
            for entry in workspaces:
                if not isinstance(entry, str) or not entry.strip():
                    continue
                p = Path(entry.strip())
                if p.is_dir():
                    candidates.append(p)
    except Exception:
        pass
    if candidates:
        # Prefer the most specific (deepest) trusted workspace so agy doesn't scan a huge parent folder.
        candidates.sort(key=lambda p: (len(p.parts), len(str(p))), reverse=True)
        return str(candidates[0])
    return str(Path.home())


def _strip_ansi(raw: str) -> str:
    # Convert absolute cursor positioning into newlines so TUI rows stay separated.
    text = re.sub(r"\x1b\[\d+;\d+H", "\n", raw)
    text = re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", " ", text)
    text = re.sub(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)", " ", text)
    text = re.sub(r"\x1b[@-Z\\-_]", " ", text)
    return text


def _parse_refresh_delta(line: str) -> timedelta | None:
    if "refreshes in" not in line.lower() and "resets in" not in line.lower():
        return None
    days = hours = minutes = seconds = 0
    matched = False
    for num, unit in re.findall(r"(\d+)\s*([dhms])\b", line, flags=re.IGNORECASE):
        val = int(num)
        u = unit.lower()
        if u == "d":
            days += val
        elif u == "h":
            hours += val
        elif u == "m":
            minutes += val
        elif u == "s":
            seconds += val
        matched = True
    if not matched:
        return None
    return timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)


def parse_agy_usage(raw_text: str, now: datetime | None = None) -> Limits:
    """Parse the official `agy` `/usage` TUI panel into `Limits` meters."""
    clean = _strip_ansi(raw_text)
    low_all = clean.lower()
    if "you are currently not signed in" in low_all and "models & quota" not in low_all:
        raise RuntimeError("请先在终端运行 agy 完成登录")
    if ("choose your color scheme" in low_all or "terms of service & data use" in low_all) and "models & quota" not in low_all:
        raise RuntimeError("请先在终端运行 agy 完成首次向导")
    if "do you trust the contents of this project" in low_all and "models & quota" not in low_all:
        raise RuntimeError("请先在终端运行一次 agy 信任工作区目录")

    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    lines = [re.sub(r"\s+", " ", line).strip() for line in clean.splitlines()]
    lines = [line for line in lines if line]

    group: str | None = None
    # Keyed by (group_key, window_kind) -> Meter
    found: dict[tuple[str, str], Meter] = {}
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        upper = line.upper()
        if "GEMINI MODELS" in upper:
            group = "gemini"
            idx += 1
            continue
        if "CLAUDE AND GPT MODELS" in upper or "CLAUDE" in upper and "MODELS" in upper and "WITHIN THIS GROUP" not in upper:
            group = "claude"
            idx += 1
            continue
        if group is not None:
            win_kind = None
            if "five hour limit remaining" in line.lower() or "5-hour limit remaining" in line.lower():
                win_kind = "5h"
            elif "weekly limit remaining" in line.lower():
                win_kind = "7d"
            if win_kind is not None:
                rem: float | None = None
                resets_at: datetime | None = None
                limited = False
                for look in range(idx, min(len(lines), idx + 5)):
                    probe = lines[look]
                    if look > idx and any(
                        marker in probe.lower()
                        for marker in (
                            "weekly limit remaining",
                            "five hour limit remaining",
                            "5-hour limit remaining",
                            "gemini models",
                            "claude and gpt models",
                            "within each group",
                        )
                    ):
                        break
                    if rem is None:
                        m_pct = re.search(r"(\d+(?:\.\d+)?)\s*%", probe)
                        if m_pct:
                            rem = max(0.0, min(100.0, float(m_pct.group(1))))
                    if resets_at is None:
                        delta = _parse_refresh_delta(probe)
                        if delta is not None:
                            resets_at = current + delta
                    if any(w in probe.lower() for w in ("limit reached", "exhausted", "rate limited")):
                        limited = True
                if rem is not None:
                    prefix = "Gemini" if group == "gemini" else "Claude"
                    win_mins = 300 if win_kind == "5h" else 10080
                    label = f"{prefix} {win_kind}"
                    used = max(0.0, min(100.0, round(100.0 - rem, 2)))
                    found[(group, win_kind)] = Meter(
                        label=label,
                        used=used,
                        resets_at=resets_at,
                        limited=limited or rem <= 0.0,
                        window_mins=win_mins,
                    )
        idx += 1

    ordered_keys = [("gemini", "5h"), ("gemini", "7d"), ("claude", "5h"), ("claude", "7d")]
    meters = [found[k] for k in ordered_keys if k in found]
    if not meters:
        raise ValueError("未能从 agy /usage 解析到反重力额度")
    return Limits(tuple(meters), "Antigravity CLI (/usage)", current)


def _capture_agy_usage_windows(executable: str, timeout: float = 26.0) -> str:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class COORD(ctypes.Structure):
        _fields_ = [("X", ctypes.c_short), ("Y", ctypes.c_short)]

    class STARTUPINFOW(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR),
            ("lpDesktop", wintypes.LPWSTR), ("lpTitle", wintypes.LPWSTR),
            ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
            ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD),
            ("dwXCountChars", wintypes.DWORD), ("dwYCountChars", wintypes.DWORD),
            ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
            ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
            ("lpReserved2", ctypes.POINTER(ctypes.c_byte)),
            ("hStdInput", wintypes.HANDLE), ("hStdOutput", wintypes.HANDLE),
            ("hStdError", wintypes.HANDLE),
        ]

    class STARTUPINFOEXW(ctypes.Structure):
        _fields_ = [("StartupInfo", STARTUPINFOW), ("lpAttributeList", ctypes.c_void_p)]

    class PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
            ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD),
        ]

    kernel32.CreatePipe.argtypes = [ctypes.POINTER(wintypes.HANDLE), ctypes.POINTER(wintypes.HANDLE), ctypes.c_void_p, wintypes.DWORD]
    kernel32.CreatePseudoConsole.argtypes = [COORD, wintypes.HANDLE, wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    kernel32.CreatePseudoConsole.restype = ctypes.c_long
    kernel32.ClosePseudoConsole.argtypes = [wintypes.HANDLE]
    kernel32.InitializeProcThreadAttributeList.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.c_size_t)]
    kernel32.UpdateProcThreadAttribute.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p]
    kernel32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
    kernel32.CreateProcessW.argtypes = [
        wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p,
        wintypes.BOOL, wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR,
        ctypes.POINTER(STARTUPINFOEXW), ctypes.POINTER(PROCESS_INFORMATION),
    ]
    kernel32.ReadFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    kernel32.WriteFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    in_read, in_write = wintypes.HANDLE(), wintypes.HANDLE()
    out_read, out_write = wintypes.HANDLE(), wintypes.HANDLE()
    if not kernel32.CreatePipe(ctypes.byref(in_read), ctypes.byref(in_write), None, 0):
        raise OSError("创建 ConPTY 输入管道失败")
    if not kernel32.CreatePipe(ctypes.byref(out_read), ctypes.byref(out_write), None, 0):
        kernel32.CloseHandle(in_read)
        kernel32.CloseHandle(in_write)
        raise OSError("创建 ConPTY 输出管道失败")

    hpc = wintypes.HANDLE()
    hr = kernel32.CreatePseudoConsole(COORD(120, 60), in_read, out_write, 0, ctypes.byref(hpc))
    kernel32.CloseHandle(in_read)
    kernel32.CloseHandle(out_write)
    if hr != 0:
        kernel32.CloseHandle(in_write)
        kernel32.CloseHandle(out_read)
        raise OSError(f"创建 ConPTY 失败 (0x{hr & 0xffffffff:x})")

    attr_size = ctypes.c_size_t(0)
    kernel32.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(attr_size))
    attr_buf = ctypes.create_string_buffer(attr_size.value)
    attr_init = False
    pi = PROCESS_INFORMATION()
    proc_created = False
    reader_thread: threading.Thread | None = None

    try:
        if not kernel32.InitializeProcThreadAttributeList(attr_buf, 1, 0, ctypes.byref(attr_size)):
            raise OSError("初始化 ConPTY 属性列表失败")
        attr_init = True
        if not kernel32.UpdateProcThreadAttribute(
            attr_buf, 0, _PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE, hpc.value, ctypes.sizeof(wintypes.HANDLE), None, None
        ):
            raise OSError("绑定 ConPTY 句柄失败")

        si = STARTUPINFOEXW()
        si.StartupInfo.cb = ctypes.sizeof(STARTUPINFOEXW)
        si.lpAttributeList = ctypes.cast(attr_buf, ctypes.c_void_p)

        env_dict = codex_environment()
        sorted_env = sorted(
            ((k, v) for k, v in env_dict.items() if k and "=" not in k),
            key=lambda kv: kv[0].upper(),
        )
        env_block = "\0".join(f"{k}={v}" for k, v in sorted_env) + "\0\0"
        env_buf = ctypes.create_unicode_buffer(env_block)
        CREATE_UNICODE_ENVIRONMENT = 0x00000400
        workdir = _find_trusted_workdir()

        if executable.lower().endswith((".cmd", ".bat")):
            comspec = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "cmd.exe")
            if not os.path.isfile(comspec):
                raise OSError("找不到系统 cmd.exe，无法执行 agy.cmd")
            cmd_line = f'"{comspec}" /d /c ""{executable}""'
        else:
            cmd_line = f'"{executable}"'
        cmd_buf = ctypes.create_unicode_buffer(cmd_line)
        if not kernel32.CreateProcessW(
            None, cmd_buf, None, None, False,
            _EXTENDED_STARTUPINFO_PRESENT | CREATE_UNICODE_ENVIRONMENT,
            ctypes.cast(env_buf, ctypes.c_void_p),
            workdir,
            ctypes.byref(si), ctypes.byref(pi),
        ):
            raise OSError(f"启动 agy 失败 (err={ctypes.get_last_error()})")
        proc_created = True

        buf_lock = threading.Lock()
        chunks: list[bytes] = []

        def write_pty(text: str) -> None:
            data = text.encode("utf-8")
            written = wintypes.DWORD()
            kernel32.WriteFile(in_write, data, len(data), ctypes.byref(written), None)

        def reader() -> None:
            buf = ctypes.create_string_buffer(4096)
            read_n = wintypes.DWORD()
            while True:
                if not kernel32.ReadFile(out_read, buf, 4096, ctypes.byref(read_n), None) or read_n.value == 0:
                    break
                data = buf.raw[:read_n.value]
                with buf_lock:
                    chunks.append(data)
                if b"\x1b[6n" in data:
                    write_pty("\x1b[1;1R")

        reader_thread = threading.Thread(target=reader, name="agy-pty-reader", daemon=True)
        reader_thread.start()

        def current_text() -> str:
            with buf_lock:
                raw = b"".join(chunks)
            return raw.decode("utf-8", errors="replace")

        started_at = time.monotonic()
        deadline = started_at + timeout
        # Phase 1: wait for interactive TUI prompt to be ready.
        # Note: when the 1h access token expires, agy briefly displays
        # "You are currently not signed in." + "Signing in..." for 3-6s while
        # silently refreshing via refresh token — wait for silent auth to finish!
        ready_deadline = min(deadline, started_at + 13.0)
        while time.monotonic() < ready_deadline:
            snap = _strip_ansi(current_text()).lower()
            if "? for shortcuts" in snap or "auto mode:" in snap:
                break
            if (
                "choose your color scheme" in snap
                or "terms of service & data use" in snap
                or "do you trust the contents of this project" in snap
            ):
                return current_text()
            if (
                "you are currently not signed in" in snap
                and "signing in..." not in snap
                and any(k in snap for k in ("sign in with google", "enter to sign in", "press enter"))
            ):
                return current_text()
            if kernel32.WaitForSingleObject(pi.hProcess, 100) == 0:
                break
        snap_after_ready = _strip_ansi(current_text()).lower()
        if "? for shortcuts" not in snap_after_ready and "auto mode:" not in snap_after_ready:
            if "you are currently not signed in" in snap_after_ready:
                return current_text()
        time.sleep(0.45)
        # Dismiss any one-off announcement toast cleanly before typing /usage.
        write_pty("\x1b")
        time.sleep(0.2)

        # Phase 2: issue /usage, wait for autocomplete match, then confirm with Enter.
        with buf_lock:
            chunks.clear()
        write_pty("/usage")
        menu_deadline = min(deadline, time.monotonic() + 2.0)
        while time.monotonic() < menu_deadline:
            if "view model quota usage" in _strip_ansi(current_text()).lower():
                break
            time.sleep(0.08)
        time.sleep(0.15)
        write_pty("\r")

        retried_enter = False
        enter_sent_at = time.monotonic()
        while time.monotonic() < deadline:
            snap = _strip_ansi(current_text()).lower()
            has_gemini = "gemini models" in snap and "five hour limit remaining" in snap
            has_end = ("within each group" in snap) or ("claude and gpt models" in snap and snap.count("%") >= 4)
            if has_gemini and has_end:
                time.sleep(0.15)
                break
            if not retried_enter and time.monotonic() - enter_sent_at > 2.2 and "models & quota" not in snap:
                retried_enter = True
                write_pty("\r")
            if kernel32.WaitForSingleObject(pi.hProcess, 120) == 0:
                break

        captured = current_text()
        # Phase 3: ask agy to quit cleanly before teardown.
        try:
            write_pty("\x1b")
            time.sleep(0.15)
            write_pty("/quit\r")
            kernel32.WaitForSingleObject(pi.hProcess, 400)
        except Exception:
            pass
        return captured
    finally:
        if proc_created:
            try:
                kernel32.TerminateProcess(pi.hProcess, 0)
                kernel32.WaitForSingleObject(pi.hProcess, 500)
            except Exception:
                pass
            kernel32.CloseHandle(pi.hProcess)
            kernel32.CloseHandle(pi.hThread)
        kernel32.ClosePseudoConsole(hpc)
        kernel32.CloseHandle(in_write)
        kernel32.CloseHandle(out_read)
        if attr_init:
            kernel32.DeleteProcThreadAttributeList(attr_buf)
        if reader_thread is not None:
            reader_thread.join(timeout=1.0)


def read_antigravity_quota(timeout: float = 26.0) -> Limits:
    """Query official Antigravity remaining quotas via `agy` `/usage` (0 LLM tokens)."""
    executable = find_agy()
    if not executable:
        raise RuntimeError("未找到 agy CLI，请先安装并登录 Antigravity CLI")
    if os.name != "nt":
        raise RuntimeError("当前仅支持 Windows ConPTY 读取 agy 额度")
    with _AGY_LOCK:
        raw = _capture_agy_usage_windows(executable, timeout=timeout)
    return parse_agy_usage(raw)
