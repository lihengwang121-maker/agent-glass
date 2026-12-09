#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SSH 连接状态监控 —— Windows 托盘图标 + 置顶悬浮窗

模式：
    python ssh_status_tray.py                 # 托盘图标常驻（默认，推荐用 pythonw 启动）
    python ssh_status_tray.py --window        # 打开悬浮窗（= --floating，可单独使用）
    python ssh_status_tray.py --check         # 单次检测并打印结果（exit 0 = SSH 正常）
    python ssh_status_tray.py --check --json  # 单次检测，输出 JSON
    python ssh_status_tray.py --selftest      # 自检：配置 / 图标 / 托盘 / 检测链路
    python ssh_status_tray.py --test-notify   # 自检托盘图标 + 气泡通知（8 秒后退出）
    python ssh_status_tray.py --install-startup | --remove-startup

检测方式（两级）：
    1) TCP 探测 <host>:<port>       —— 端口通不通（sshd 是否在监听 / 防火墙是否放行）
    2) 完整 SSH 登录（BatchMode）   —— 密钥认证能否真的登录进去，并执行一条远端命令

状态色：
    绿色 = TCP 通 且 SSH 登录成功
    黄色 = TCP 通，但 SSH 登录失败（认证 / 主机密钥 / 握手问题）
    红色 = TCP 不通（主机离线、sshd 未启动、网络不通）
    灰色 = 未知 / 首次检测中

依赖：仅 Python 3.10+ 标准库（ctypes + tkinter），无需 pip 安装任何东西。
"""
from __future__ import annotations

import argparse
import base64
import ctypes
import hashlib
import json
import math
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from ctypes import wintypes
from datetime import datetime
from pathlib import Path

from collector import Collector

IS_WINDOWS = os.name == "nt"

def application_directory() -> Path:
    # One-file builds extract resources to a temporary folder. Keep user settings
    # beside the executable so they survive restarts and application updates.
    return Path(sys.executable if getattr(sys, 'frozen', False) else __file__).resolve().parent


APP_DIR = application_directory()
CONFIG_PATH = APP_DIR / "config.json"
LOG_PATH = APP_DIR / "ssh-status.log"
STATE_PATH = APP_DIR / "state.json"
WINDOW_STATE_PATH = APP_DIR / "window.json"   # 悬浮窗位置/折叠状态记忆
INSTANCE_ID = hashlib.sha256((os.path.normcase(str(APP_DIR)) + '|' +
                              os.path.normcase(str(CONFIG_PATH))).encode('utf-8')).hexdigest()[:12]
ICON_DIR = Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()) / "ssh-status-tray" / INSTANCE_ID / "icons"
LOG_MAX_BYTES = 512 * 1024

WINDOW_TITLE_SUFFIX = f"SSH 状态 [{INSTANCE_ID}]"
TRAY_MUTEX_NAME = f"Local\\DshSshStatusTrayMutex-{INSTANCE_ID}"
WINDOW_MUTEX_NAME = f"Local\\DshSshStatusWindowMutex-{INSTANCE_ID}"
COLLECTOR_MUTEX_NAME = f"Local\\DshSshStatusCollector-{INSTANCE_ID}"
REFRESH_EVENT_NAME = f"Local\\DshSshStatusRefresh-{INSTANCE_ID}"
TRAY_CLASS_NAME = f"DshSshStatusTrayWnd-{INSTANCE_ID}"
_MUTEX_HANDLES = []
_LOG_LOCK = threading.RLock()
_STATE_LOCK = threading.RLock()
_JSON_MODE = False

# --------------------------------------------------------------------------------------
# 状态定义
# --------------------------------------------------------------------------------------
STATE_OK = "ok"            # TCP 通 + SSH 登录成功
STATE_DEGRADED = "degraded"  # TCP 通，SSH 失败
STATE_DOWN = "down"        # TCP 不通
STATE_CHECKING = "checking"
STATE_UNKNOWN = "unknown"

STATE_LABEL = {
    STATE_OK: "SSH 正常",
    STATE_DEGRADED: "SSH 登录失败（端口通）",
    STATE_DOWN: "无法连接（端口不通）",
    STATE_CHECKING: "检测中…",
    STATE_UNKNOWN: "尚未检测",
}

# 图标主色 (R, G, B) 0..1
STATE_RGB = {
    STATE_OK: (0.13, 0.66, 0.31),
    STATE_DEGRADED: (0.95, 0.62, 0.07),
    STATE_DOWN: (0.85, 0.20, 0.20),
    STATE_CHECKING: (0.24, 0.50, 0.84),
    STATE_UNKNOWN: (0.55, 0.57, 0.60),
}
STATE_GLYPH = {
    STATE_OK: "ok",
    STATE_DEGRADED: "!",
    STATE_DOWN: "x",
    STATE_CHECKING: "dots",
    STATE_UNKNOWN: "dash",
}
# tkinter 调色板见 StatusWindow.PAL（浅色仪表盘风格）

DEFAULT_CONFIG = {
    "display_name": "示例服务器",
    "host": "192.0.2.10",
    "port": 22,
    "user": "user",
    "identity_file": str(Path.home() / '.ssh' / 'id_ed25519'),
    "ssh_alias": "",
    "interval_seconds": 20,
    "session_probe_enabled": True,
    "login_check_interval_seconds": 300,
    "tcp_timeout_seconds": 3,
    "ssh_timeout_seconds": 8,
    "remote_command": "echo DSH_SSH_OK",
    "expect_output": "DSH_SSH_OK",
    "notify_on_change": True,
    "window_refresh_seconds": 3,
    "metrics_enabled": True,
    "metrics_interval_seconds": 5,
    "metrics_stream": True,
    "metrics_timeout_seconds": 25,
    "window_x": None,
    "window_y": None,
    "always_on_top": True,
    "floating_opacity": 1.0,
    "hover_opacity": 1.0,
    "snap_to_edge": False,
    "remember_position": True,
    "my_keywords": "",
}


# --------------------------------------------------------------------------------------
# 小工具
# --------------------------------------------------------------------------------------
def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _clock() -> str:
    return datetime.now().strftime("%H:%M:%S")


def log(message: str) -> None:
    line = f"[{_now()}] {message}"
    with _LOG_LOCK:
        try:
            if LOG_PATH.exists() and LOG_PATH.stat().st_size > LOG_MAX_BYTES:
                os.replace(LOG_PATH, LOG_PATH.with_suffix('.log.1'))
            with LOG_PATH.open('a', encoding='utf-8') as fh:
                fh.write(line + '\n')
        except OSError:
            pass
    try:
        stream = sys.stderr if _JSON_MODE else sys.stdout
        if stream is not None:
            print(line, file=stream, flush=True)
    except Exception:
        pass


def decode_bytes(raw: bytes) -> str:
    """ssh 在中文 Windows 上可能输出 GBK，按序尝试解码。"""
    if not raw:
        return ""
    for enc in ("utf-8", "gbk", "cp936", "latin-1"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "replace")


def normalize_config(user_cfg: dict, strict: bool = False) -> dict:
    """错误的配置值不会杀死后台线程；设置对话框使用严格校验。"""
    cfg = dict(DEFAULT_CONFIG)
    cfg.update({k: v for k, v in user_cfg.items() if k in DEFAULT_CONFIG})
    errors = []
    bounds = {
        'port': (1, 65535, int), 'interval_seconds': (5, 3600, int),
        'login_check_interval_seconds': (60, 3600, int),
        'tcp_timeout_seconds': (0.5, 60, float), 'ssh_timeout_seconds': (2, 120, float),
        'window_refresh_seconds': (1, 60, int), 'metrics_interval_seconds': (2, 300, int),
        'metrics_timeout_seconds': (5, 180, float),
        'floating_opacity': (0, 1, float), 'hover_opacity': (0, 1, float),
    }
    for key, (lo, hi, cast) in bounds.items():
        try:
            value = float(cfg[key])
            if isinstance(cfg[key], bool) or not math.isfinite(value) or not lo <= value <= hi:
                raise ValueError()
            if cast is int and value != int(value):
                raise ValueError()
            cfg[key] = cast(value)
        except (ValueError, TypeError, OverflowError):
            errors.append(f'{key} 需要 {lo}–{hi} 范围内的数值')
            cfg[key] = DEFAULT_CONFIG[key]
    for key in ('metrics_stream', 'metrics_enabled', 'always_on_top', 'snap_to_edge',
                'remember_position', 'notify_on_change', 'session_probe_enabled'):
        value = cfg[key]
        if isinstance(value, str) and value.lower() in ('true', 'false'):
            value = value.lower() == 'true'
        if not isinstance(value, bool):
            errors.append(f'{key} 需要 true / false')
            value = DEFAULT_CONFIG[key]
        cfg[key] = value
    for key in ('display_name', 'host', 'user', 'identity_file', 'ssh_alias',
                'remote_command', 'expect_output', 'my_keywords'):
        if not isinstance(cfg[key], str):
            errors.append(f'{key} 需要文字')
            cfg[key] = DEFAULT_CONFIG[key]
        cfg[key] = cfg[key].strip()
    for key in ('host', 'user', 'ssh_alias'):
        value = cfg[key]
        required = key != 'ssh_alias' and not cfg.get('ssh_alias')
        if (required and not value) or value.startswith('-') or any(c.isspace() for c in value):
            errors.append(f'{key} 为空或包含无效字符')
            cfg[key] = DEFAULT_CONFIG[key]
    cfg['identity_file'] = os.path.expandvars(os.path.expanduser(cfg['identity_file']))
    for key in ('window_x', 'window_y'):
        try:
            if cfg[key] is not None:
                cfg[key] = int(cfg[key])
        except (ValueError, TypeError, OverflowError):
            errors.append(f'{key} 需要整数或 null')
            cfg[key] = None
    if errors:
        if strict:
            raise ValueError('\n'.join(errors))
        log('配置已采用默认值：' + '；'.join(errors))
    return cfg


def target_id(cfg: dict) -> str:
    keys = ('host', 'port', 'user', 'identity_file', 'ssh_alias', 'remote_command', 'expect_output')
    raw = json.dumps([cfg.get(k) for k in keys], ensure_ascii=False)
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def cache_matches(data: dict | None, cfg: dict) -> bool:
    return bool(data and data.get('target_id') == target_id(cfg))


def metrics_expired(data: dict | None, cfg: dict, now: float | None = None) -> bool:
    try:
        age = (time.time() if now is None else now) - float((data or {}).get('timestamp', 0))
        return not data or not data.get('ok') or not 0 <= age <= max(15, cfg['metrics_interval_seconds'] * 3)
    except (TypeError, ValueError):
        return True


def subprocess_options() -> dict:
    if not IS_WINDOWS:
        return {}
    info = subprocess.STARTUPINFO()
    info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    info.wShowWindow = 0
    return {'startupinfo': info, 'creationflags': subprocess.CREATE_NO_WINDOW}


def resolve_tcp_target(cfg: dict, ssh_exe: str | None = None) -> tuple:
    """别名的探测地址来自 ssh -G，不能仍然探测配置中的旧 host。"""
    if not cfg.get('ssh_alias'):
        return cfg['host'], cfg['port'], False
    exe = ssh_exe or find_ssh_exe()
    if not exe:
        raise ValueError('找不到 ssh.exe，无法解析 SSH 别名')
    proc = subprocess.run([exe, '-G', '--', cfg['ssh_alias']], stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, timeout=5, **subprocess_options())
    if proc.returncode:
        raise ValueError(classify_ssh_error(decode_bytes(proc.stderr)))
    options = {}
    for line in decode_bytes(proc.stdout).splitlines():
        key, _, value = line.partition(' ')
        options.setdefault(key.lower(), value.strip())
    # 经跳板/ProxyCommand 时，本机无法直接测目标端口，应由完整 SSH 判断可达性。
    proxy = any(options.get(k, 'none').lower() not in ('', 'none') for k in ('proxyjump', 'proxycommand'))
    return options.get('hostname', cfg['ssh_alias']), int(options.get('port', 22)), proxy


def atomic_write_json(path: Path, payload: dict) -> None:
    """唯一临时文件 + 原子替换，避免并发采集相互覆盖 .tmp 文件。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                         prefix=path.name + '.', suffix='.tmp', delete=False) as fh:
            tmp = Path(fh.name)
            json.dump(payload, fh, ensure_ascii=False, indent=1, allow_nan=False)
        # Windows 中目标文件正被读取时，短暂的 sharing violation 可重试。
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.02 * (attempt + 1))
    finally:
        if tmp and tmp.exists():
            tmp.unlink()


def read_json(path: Path) -> dict | None:
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8-sig'))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError, UnicodeError):
        return None


def acquire_instance(name: str):
    if not IS_WINDOWS:
        return True
    ctypes.set_last_error(0)
    handle = kernel32.CreateMutexW(None, False, name)
    error = ctypes.get_last_error()
    if not handle:
        raise OSError(error, 'CreateMutexW failed')
    if error == 183:
        kernel32.CloseHandle(handle)
        return None
    return handle


def configure_runtime(config_path: str | None) -> None:
    """按目录和配置隔离实例；--config 也传递给窗口和自启。"""
    global CONFIG_PATH, STATE_PATH, WINDOW_STATE_PATH, LOG_PATH, INSTANCE_ID, ICON_DIR
    global WINDOW_TITLE_SUFFIX, TRAY_MUTEX_NAME, WINDOW_MUTEX_NAME, COLLECTOR_MUTEX_NAME
    global REFRESH_EVENT_NAME, TRAY_CLASS_NAME, STARTUP_FILES
    CONFIG_PATH = Path(config_path).resolve() if config_path else APP_DIR / 'config.json'
    raw = os.path.normcase(str(APP_DIR)) + '|' + os.path.normcase(str(CONFIG_PATH))
    INSTANCE_ID = hashlib.sha256(raw.encode('utf-8')).hexdigest()[:12]
    runtime = APP_DIR if CONFIG_PATH == APP_DIR / 'config.json' else APP_DIR / 'runtime' / INSTANCE_ID
    runtime.mkdir(parents=True, exist_ok=True)
    STATE_PATH = runtime / 'state.json'
    WINDOW_STATE_PATH = runtime / 'window.json'
    LOG_PATH = runtime / 'ssh-status.log'
    ICON_DIR = Path(os.environ.get('LOCALAPPDATA') or tempfile.gettempdir()) / 'ssh-status-tray' / INSTANCE_ID / 'icons'
    WINDOW_TITLE_SUFFIX = f'SSH 状态 [{INSTANCE_ID}]'
    TRAY_MUTEX_NAME = f'Local\\DshSshStatusTrayMutex-{INSTANCE_ID}'
    WINDOW_MUTEX_NAME = f'Local\\DshSshStatusWindowMutex-{INSTANCE_ID}'
    COLLECTOR_MUTEX_NAME = f'Local\\DshSshStatusCollector-{INSTANCE_ID}'
    REFRESH_EVENT_NAME = f'Local\\DshSshStatusRefresh-{INSTANCE_ID}'
    TRAY_CLASS_NAME = f'DshSshStatusTrayWnd-{INSTANCE_ID}'
    STARTUP_FILES = {kind: f'ssh-status-{kind}-{INSTANCE_ID}.vbs' for kind in ('tray', 'window')}


def load_config(path: Path | None = None) -> dict:
    path = Path(path) if path else CONFIG_PATH
    if not path.exists():
        return normalize_config({})
    try:
        data = json.loads(path.read_text(encoding='utf-8-sig'))
        if not isinstance(data, dict):
            raise ValueError('配置必须是 JSON 对象')
    except (OSError, ValueError, UnicodeError) as exc:
        log(f'配置读取失败，使用默认配置：{exc}')
        return normalize_config({})
    return normalize_config(data)


def target_text(cfg: dict) -> str:
    if cfg.get('ssh_alias'):
        return f"SSH 别名：{cfg['ssh_alias']}"
    return f"{cfg.get('user','?')}@{cfg.get('host','?')}:{cfg.get('port',22)}"


def find_ssh_exe() -> str | None:
    """Locate ssh.exe without consulting relative PATH entries or the current working directory."""
    sys_ssh = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "OpenSSH", "ssh.exe")
    if os.path.isfile(sys_ssh):
        return sys_ssh
    names = ("ssh.exe",) if IS_WINDOWS else ("ssh",)
    for folder in os.get_exec_path():
        directory = Path(folder.strip('"'))
        if not directory.is_absolute():
            continue
        for name in names:
            candidate = directory / name
            if candidate.is_file():
                return str(candidate)
    return None


_SECRET_FLAG_RE = re.compile(
    r"(?i)(--?(?:api[-_]?key|access[-_]?token|auth[-_]?token|token|secret|password|passwd|pwd|bearer|license[-_]?key|private[-_]?key))"
    r"(\s*=\s*|\s+)(\"[^\"]*\"|'[^']*'|[^\s]+)"
)
_SECRET_ASSIGN_RE = re.compile(
    r"(?i)\b([A-Z0-9_]*(?:API_KEY|ACCESS_TOKEN|AUTH_TOKEN|TOKEN|SECRET|PASSWORD|PASSWD|LICENSE_KEY))\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s;]+)"
)
_SECRET_PREFIX_RE = re.compile(
    r"(?i)\b(?:Bearer|Basic)\s+[A-Za-z0-9._\-+/=]{8,}"
    r"|\b(?:sk-[A-Za-z0-9_\-]{12,}|gh[pousr]_[A-Za-z0-9]{12,}|AIza[0-9A-Za-z_\-]{20,})"
)
_URL_CRED_RE = re.compile(r"(https?://)([^:@/\s]+):([^@/\s]+)@")


def sanitize_workload_text(text: str) -> str:
    """Redact credentials/tokens from remote process command lines while preserving workspace paths."""
    if not text:
        return ""
    out = _URL_CRED_RE.sub(r"\1***:***@", str(text))
    out = _SECRET_FLAG_RE.sub(r"\1\2[REDACTED]", out)
    out = _SECRET_ASSIGN_RE.sub(r"\1=[REDACTED]", out)
    out = _SECRET_PREFIX_RE.sub("[REDACTED]", out)
    return out


def sanitize_metrics(metrics: dict | None) -> dict | None:
    """Return a copy of metrics with remote process command lines redacted before persistence."""
    if not isinstance(metrics, dict):
        return metrics
    workloads = metrics.get("workloads")
    if not isinstance(workloads, list):
        return metrics
    clean = dict(metrics)
    clean_workloads = []
    for item in workloads:
        if not isinstance(item, dict):
            continue
        entry = dict(item)
        if "cmd" in entry:
            entry["cmd"] = sanitize_workload_text(entry.get("cmd") or "")
        if "parent_cmd" in entry:
            entry["parent_cmd"] = sanitize_workload_text(entry.get("parent_cmd") or "")
        clean_workloads.append(entry)
    clean["workloads"] = clean_workloads
    return clean


# --------------------------------------------------------------------------------------
# 检测核心：TCP + SSH
# --------------------------------------------------------------------------------------
def tcp_check(host: str, port: int, timeout: float) -> tuple[bool, int, str]:
    started = time.perf_counter()
    try:
        with socket.create_connection((host, port), timeout=timeout):
            pass
        return True, int((time.perf_counter() - started) * 1000), ''
    except OSError as exc:
        return False, int((time.perf_counter() - started) * 1000), str(exc)


def classify_ssh_error(text: str) -> str:
    low = text.lower()
    table = (
        ("permission denied", "认证失败：公钥被服务端拒绝（检查 authorized_keys / ACL）"),
        ("host key verification failed", "主机密钥校验失败（服务端重装或换机，需 ssh-keygen -R 后重连）"),
        ("kex_exchange_identification", "SSH 握手失败：22 端口被非 sshd 服务占用或连接被重置"),
        ("connection refused", "连接被拒绝：主机在线但 22 端口没有服务在监听"),
        ("connection timed out", "连接超时：sshd 未启动或防火墙丢弃"),
        ("network is unreachable", "网络不可达：路由问题"),
        ("no route to host", "无法到达主机：路由或防火墙问题"),
        ("could not resolve hostname", "域名解析失败"),
        ("no such identity", "找不到私钥文件"),
        ("load key", "私钥无法加载（路径错误或无权限）"),
        ("too many authentication failures", "认证尝试次数过多（IdentitiesOnly 未生效）"),
    )
    for needle, message in table:
        if needle in low:
            return message
    stripped = " / ".join(line.strip() for line in text.strip().splitlines() if line.strip())
    return stripped or "SSH 登录失败（无错误输出）"


def _ssh_command(cfg: dict, ssh_exe: str, remote_command: str, timeout: float) -> list:
    """拼出一次非交互 ssh 调用的完整命令行（别名 / 显式参数两种模式）。"""
    cmd = [
        ssh_exe,
        "-o", "BatchMode=yes",
        "-o", "NumberOfPasswordPrompts=0",
        "-o", f"ConnectTimeout={int(max(2, round(timeout)))}",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "LogLevel=ERROR",
        "-o", "ServerAliveInterval=5",
        "-o", "ServerAliveCountMax=2",
    ]
    if cfg.get("ssh_alias"):
        return cmd + ["--", str(cfg["ssh_alias"]), remote_command]
    identity = str(cfg.get("identity_file") or "").strip()
    cmd += ["-o", "IdentitiesOnly=yes", "-p", str(int(cfg["port"]))]
    if identity:
        cmd += ["-i", identity]
    return cmd + ["--", f"{cfg['user']}@{cfg['host']}", remote_command]


def _run_ssh(cfg: dict, ssh_exe: str, remote_command: str, timeout: float, *, register_proc=None):
    """执行 ssh，返回 (返回码, 毫秒, stdout, stderr, 错误信息)。"""
    cmd = _ssh_command(cfg, ssh_exe, remote_command, timeout)
    started = time.perf_counter()
    kwargs = {}
    if IS_WINDOWS:
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = 0  # SW_HIDE，避免闪黑框
        kwargs["startupinfo"] = startupinfo
        kwargs["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
    proc = None
    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs,
        )
        if register_proc is not None:
            register_proc(proc)
        stdout, stderr = proc.communicate(timeout=timeout + 4)
    except subprocess.TimeoutExpired:
        if proc is not None:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.communicate(timeout=2)
            except (subprocess.TimeoutExpired, OSError):
                pass
        return None, int((time.perf_counter() - started) * 1000), "", "", f"ssh 执行超时（>{timeout + 4:g}s）"
    except OSError as exc:
        return None, int((time.perf_counter() - started) * 1000), "", "", f"无法执行 ssh：{exc}"
    finally:
        if proc is not None:
            if register_proc is not None:
                try:
                    register_proc(None, proc)
                except TypeError:
                    register_proc(None)
            for stream in (proc.stdout, proc.stderr):
                if stream:
                    try:
                        stream.close()
                    except OSError:
                        pass
    ms = int((time.perf_counter() - started) * 1000)
    return proc.returncode, ms, decode_bytes(stdout), decode_bytes(stderr), ""


def ssh_check(cfg: dict, ssh_exe: str | None = None, timeout: float | None = None, *, register_proc=None) -> tuple[bool, int, str, str]:
    """完整 SSH 登录验证。返回 (是否成功, 毫秒, 远端输出, 错误信息)"""
    ssh_exe = ssh_exe or find_ssh_exe()
    if not ssh_exe:
        return False, 0, "", "找不到 ssh.exe（需要 Windows 10/11 自带的 OpenSSH 客户端）"

    timeout = timeout or cfg["ssh_timeout_seconds"]
    remote_cmd = cfg.get("remote_command") or "echo DSH_SSH_OK"
    rc, ms, out, err, failure = _run_ssh(cfg, ssh_exe, remote_cmd, timeout, register_proc=register_proc)
    if rc is None:
        return False, ms, "", failure

    out, err = out.strip(), err.strip()
    if rc == 0:
        expect = str(cfg.get("expect_output") or "").strip()
        if expect and expect not in out:
            return False, ms, out, f"登录成功但回显异常（未看到 {expect}）：{out[:120] or '无输出'}"
        return True, ms, out, ""
    return False, ms, out, classify_ssh_error(err or out)


# 远端资源采集脚本模板。
# 关键：CPU 必须用现代计数器 "\Processor Information(_Total)" —— 旧版
# "Win32_PerfFormattedData_PerfOS_Processor" 只覆盖第 0 个 processor group，
# 双路/多组机器（本机共 48 物理核、96 线程）会漏掉部分处理器，CPU% 明显偏低。
# "% Processor Utility" 就是任务管理器显示的那个值；内存用 "\Memory\Available MBytes"
# （与任务管理器的“可用”一致，WMI FreePhysicalMemory 数值相同）。
METRICS_PS_TEMPLATE = r"""
$ProgressPreference='SilentlyContinue';$ErrorActionPreference='SilentlyContinue'
try{[Console]::OutputEncoding=[Text.Encoding]::UTF8}catch{}
$os0=Get-CimInstance Win32_OperatingSystem
$cores=[int](Get-CimInstance Win32_ComputerSystem).NumberOfLogicalProcessors
$pc=[int]((@(Get-CimInstance Win32_Processor)|Measure-Object -Property NumberOfCores -Sum).Sum)
if($pc -le 0){$pc=$null}
$tMb=[int]($os0.TotalVisibleMemorySize/1024);$boot=$os0.LastBootUpTime;$lw=@();$wOk=$false
$sRe='^(fdtd|mode-|varfdtd|device-|charge-|heat-|dgtd-|feem-|comsol|cslaunch|ansys|hfss|hf3d|g3dmesher|comengine|maxwell|matlab|cst|python|mpiexec|hydra_pmi|julia|octave|lmp|vasp|gromacs)'
$nRe='^(system|registry|memory compression|msmpeng|explorer|search|dwm|csrss|svchost|msedge|chrome|firefox|sunlogin|awesun|todesk|gameviewer|powershell|pwsh|conhost|sshd|ds bot|startmenu|phoneexperience|mspcmanager|taskmgr|ansyslmd|ansyscl|ansysli|lmgrd|hasplms)'
for($i=0;$i -lt __MAX__;$i++){
$u=$null;$tm=$null;$aMb=$null;$cMb=$null
$set=Get-Counter '\Processor Information(_Total)\% Processor Utility','\Processor Information(_Total)\% Processor Time','\Memory\Available MBytes','\Memory\Committed Bytes' -MaxSamples 1
if($set){foreach($s in $set.CounterSamples){$p="$($s.Path)".ToLower();if($p -like '*utility*'){$u=[int][math]::Round($s.CookedValue)}elseif($p -like '*processor time*'){$tm=[int][math]::Round($s.CookedValue)}elseif($p -like '*available*'){$aMb=[int]$s.CookedValue}elseif($p -like '*committed*'){$cMb=[int]($s.CookedValue/1MB)}}}
$src='counter';if($null -eq $u -and $null -ne $tm){$u=$tm;$src='counter-time'}
if($null -eq $u){$pf=Get-CimInstance Win32_PerfFormattedData_PerfOS_Processor -Filter "Name='_Total'";if($pf){$u=[int]$pf.PercentProcessorTime;$tm=$u};$src='cim-legacy'}
if($null -eq $aMb){$o2=Get-CimInstance Win32_OperatingSystem;if($o2){$aMb=[int]($o2.FreePhysicalMemory/1024)}}
if($null -eq $u -or $null -eq $aMb -or $tMb -le 0 -or $cores -le 0){@{ok=$false;error='CPU or memory counters unavailable'}|ConvertTo-Json -Compress;[Console]::Out.Flush();break}
$aMb=[math]::Max(0,[math]::Min($tMb,$aMb));$u=[math]::Max(0,[math]::Min(100,$u));$uMb=$tMb-$aMb;$mPct=[int][math]::Round($uMb/$tMb*100);$up=if($boot){[int]((Get-Date)-$boot).TotalHours}else{0}
if($i%2 -eq 0){try{
$ps=@(Get-CimInstance Win32_Process);$bp=@{};foreach($x in $ps){$bp[[int]$x.ProcessId]=$x}
$tt=@{};foreach($g in (Get-Process|Where-Object{$_.MainWindowTitle})){$tt[[int]$g.Id]="$($g.MainWindowTitle)"}
$wm=@{}
foreach($x in $ps){$id0=[int]$x.ProcessId;if($id0 -eq $PID){continue};$nm="$($x.Name)";if(!$nm){continue};$st=($nm -replace '\.exe$','').ToLower();if($st -match $nRe){continue};$mb=[math]::Round([double]$x.WorkingSetSize/1MB,1);if(!($st -match $sRe -or $mb -ge 512)){continue};$cs0=if($x.CommandLine){[string]$x.CommandLine}else{''};$pc0='';$pp=[int]$x.ParentProcessId;if($pp -and $bp[$pp] -and $bp[$pp].CommandLine){$pc0=[string]$bp[$pp].CommandLine};$ts=if($tt[$id0]){$tt[$id0]}else{''};$gk="$($nm.ToLower())|$(if($cs0.Length -gt 120){$cs0.Substring(0,120)}else{$cs0})";if(!$wm[$gk]){$wm[$gk]=@{name=$nm;count=1;mem_mb=$mb;cmd=if($cs0.Length -gt 240){$cs0.Substring(0,240)}else{$cs0};parent_cmd=if($pc0.Length -gt 240){$pc0.Substring(0,240)}else{$pc0};title=if($ts.Length -gt 120){$ts.Substring(0,120)}else{$ts}}}else{$e=$wm[$gk];$e.count+=1;$e.mem_mb=[math]::Round($e.mem_mb+$mb,1);if(!$e.title -and $ts){$e.title=if($ts.Length -gt 120){$ts.Substring(0,120)}else{$ts}}}}
$lw=@($wm.Values|Sort-Object mem_mb -Descending|Select-Object -First 8);$wOk=$true
}catch{$lw=@();$wOk=$false}}
@{ok=$true;host="$($os0.CSName)";cpu_percent=$u;cpu_utility=$u;cpu_time=$tm;cpu_source=$src;cores=$cores;physical_cores=$pc;logical_processors=$cores;mem_total_mb=$tMb;mem_used_mb=$uMb;mem_available_mb=$aMb;mem_committed_mb=$cMb;mem_percent=$mPct;uptime_hours=$up;workloads=@($lw);workloads_ok=$wOk}|ConvertTo-Json -Compress -Depth 4;[Console]::Out.Flush()
if(__SLEEP__ -gt 0 -and $i -lt (__MAX__-1)){Start-Sleep -Seconds __SLEEP__}
}
"""


def build_metrics_script(iterations: int, sleep_seconds: int = 0) -> str:
    body = "\n".join(line.strip() for line in METRICS_PS_TEMPLATE.strip().splitlines() if line.strip())
    return (body
            .replace("__MAX__", str(max(1, int(iterations))))
            .replace("__SLEEP__", str(max(0, int(sleep_seconds)))))


def encode_ps_command(script: str) -> str:
    """Encode PowerShell script for -EncodedCommand, compressing with gzip if needed for cmd.exe 8191 limit."""
    direct = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    if len(direct) <= 7000:
        return direct
    import gzip
    gz_b64 = base64.b64encode(gzip.compress(script.encode("utf-8"), compresslevel=9)).decode("ascii")
    loader = (
        f"$m=New-Object IO.MemoryStream(,[Convert]::FromBase64String('{gz_b64}'));"
        "$g=New-Object IO.Compression.GzipStream($m,[IO.Compression.CompressionMode]0);"
        "$r=New-Object IO.StreamReader($g,[Text.Encoding]::UTF8);"
        "$s=$r.ReadToEnd();$r.Dispose();&([scriptblock]::Create($s))"
    )
    return base64.b64encode(loader.encode("utf-16-le")).decode("ascii")


def _extract_json(text: str):
    decoder = json.JSONDecoder()
    for index, ch in enumerate(text):
        if ch != '{':
            continue
        try:
            data, _end = decoder.raw_decode(text[index:])
            if isinstance(data, dict):
                return data
        except ValueError:
            continue
    return None


def valid_metrics(data: dict) -> bool:
    try:
        required = ('cpu_percent', 'mem_percent', 'mem_total_mb',
                    'mem_used_mb', 'mem_available_mb', 'cores')
        optional = ('cpu_time', 'cpu_utility', 'mem_committed_mb', 'uptime_hours')
        for key in required + optional:
            value = data.get(key)
            if key in optional and value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                return False
        values = [float(data[k]) for k in ('cpu_percent', 'mem_percent', 'mem_total_mb',
                                          'mem_used_mb', 'mem_available_mb', 'cores')]
        if not all(math.isfinite(v) for v in values):
            return False
        cpu, mem, total, used, available, cores = values
        for key in ('physical_cores', 'logical_processors'):
            count = data.get(key)
            if count is not None and (isinstance(count, bool) or not isinstance(count, (int, float))
                                      or not math.isfinite(count) or count < 1 or int(count) != count):
                return False
        if (data.get('physical_cores') or 0) > (data.get('logical_processors') or cores):
            return False
        return (0 <= cpu <= 100 and 0 <= mem <= 100 and total > 0 and cores >= 1
                and 0 <= used <= total and 0 <= available <= total)
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def cpu_topology_text(metrics: dict) -> str:
    """The legacy 'cores' field counts logical processors, never physical cores."""
    physical = metrics.get('physical_cores')
    threads = metrics.get('logical_processors') or metrics.get('cores')
    parts = []
    if physical:
        parts.append(f'{physical:g} 核')
    if threads:
        parts.append(f'{threads:g} 线程')
    return ' / '.join(parts) or 'CPU 拓扑未知'


def metrics_check(cfg: dict, ssh_exe: str | None = None, timeout: float | None = None) -> dict:
    """通过 SSH 采集一次远端 Windows 的 CPU / 内存 / 运行时长（一次性）。"""
    base = {"ok": False, "timestamp": time.time(), "time": _now(), "ms": 0, "error": ""}
    ssh_exe = ssh_exe or find_ssh_exe()
    if not ssh_exe:
        base["error"] = "找不到 ssh.exe"
        return base

    timeout = timeout or cfg.get("metrics_timeout_seconds", 25)
    encoded = encode_ps_command(build_metrics_script(1))
    remote_cmd = f"powershell -NoProfile -ExecutionPolicy Bypass -EncodedCommand {encoded}"
    rc, ms, out, err, failure = _run_ssh(cfg, ssh_exe, remote_cmd, timeout)
    base["ms"] = ms
    if rc is None:
        base["error"] = failure
        return base

    base['timestamp'] = time.time()
    data = _extract_json(out)
    if rc == 0 and data and data.get("ok") and valid_metrics(data):
        base.update(sanitize_metrics(data))
        base["time"] = _now()
        base["ms"] = ms
        return base
    if data and data.get("error"):
        base["error"] = str(data["error"])
        return base
    detail = (err or out).strip() or "无输出"
    base["error"] = f"资源查询失败：{classify_ssh_error(detail) if rc != 0 else detail[:160]}"
    return base


def metrics_line(metrics: dict | None) -> str:
    """一行资源摘要，用于日志 / 托盘提示。"""
    if not metrics or not metrics.get("ok"):
        return ""
    return (f"CPU {metrics.get('cpu_percent', '?')}% · "
            f"内存 {metrics.get('mem_percent', '?')}% "
            f"({metrics.get('mem_used_mb', 0) / 1024:.1f}/{metrics.get('mem_total_mb', 0) / 1024:.1f} GB)")


def run_check(cfg: dict, ssh_exe: str | None = None, *, register_proc=None) -> dict:
    result = {'timestamp': time.time(), 'time': _now(), 'display_name': cfg['display_name'],
              'target': target_text(cfg), 'target_id': target_id(cfg), 'tcp_ok': False,
              'tcp_ms': 0, 'tcp_error': '', 'ssh_ok': False, 'ssh_ms': 0,
              'ssh_output': '', 'ssh_error': '', 'state': STATE_UNKNOWN}
    try:
        host, port, proxy = resolve_tcp_target(cfg, ssh_exe)
        result.update(tcp_host=host, tcp_port=port, tcp_skipped=proxy)
        if proxy:
            tcp_ok, tcp_ms, tcp_err = False, 0, '经 SSH 代理连接，跳过直接 TCP 探测'
        else:
            tcp_ok, tcp_ms, tcp_err = tcp_check(host, port, cfg['tcp_timeout_seconds'])
        result.update(tcp_ok=tcp_ok, tcp_ms=tcp_ms, tcp_error=tcp_err)
        if not tcp_ok and not proxy:
            result.update(state=STATE_DOWN, ssh_error='端口不通，跳过 SSH 登录检测')
            return result
        ok, ms, out, err = ssh_check(cfg, ssh_exe, register_proc=register_proc)
        result.update(ssh_ok=ok, ssh_ms=ms, ssh_output=out, ssh_error=err)
        result['state'] = STATE_OK if ok else (STATE_DOWN if proxy else STATE_DEGRADED)
        return result
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        result.update(state=STATE_UNKNOWN, ssh_error=f'检测失败：{exc}', error=str(exc))
        return result


def summarize(result: dict) -> str:
    """单行摘要，用于托盘提示 / 控制台。"""
    state = result.get("state", STATE_UNKNOWN)
    if state == STATE_OK:
        if result.get('history_metric') == 'session_response':
            return f"SSH 正常 · TCP {result['tcp_ms']}ms · 会话响应 {result['session_response_ms']}ms · 最近新建登录 {result.get('login_ms')}ms"
        return f"{STATE_LABEL[STATE_OK]} · TCP {result['tcp_ms']}ms · SSH {result['ssh_ms']}ms"
    if state == STATE_DEGRADED:
        return f"{STATE_LABEL[STATE_DEGRADED]} · {result.get('ssh_error','')[:60]}"
    if state == STATE_DOWN:
        return f"{STATE_LABEL[STATE_DOWN]} · {result.get('tcp_error','')[:60]}"
    return STATE_LABEL.get(state, state)


def write_state(result: dict, history: list, metrics: dict | None = None) -> None:
    with _STATE_LOCK:
        payload = dict(result)
        payload['history'] = [list(h) for h in history[-60:]]
        payload['publisher_pid'] = os.getpid()
        if metrics is None:
            prev = read_state() or {}
            if prev.get('target_id') and prev.get('target_id') == payload.get('target_id'):
                metrics = prev.get('metrics')
        if not payload.get('ssh_ok'):
            metrics = {'ok': False, 'timestamp': time.time(), 'time': _now(),
                       'error': 'SSH 不可用，资源采集已暂停'}
        if metrics:
            payload['metrics'] = sanitize_metrics(metrics)
        try:
            atomic_write_json(STATE_PATH, payload)
        except (OSError, ValueError) as exc:
            log(f'state.json 写入失败：{exc}')


def read_state() -> dict | None:
    data = read_json(STATE_PATH)
    if not data:
        return None
    try:
        stamp = float(data['timestamp'])
        if not math.isfinite(stamp) or data.get('state') not in STATE_LABEL:
            return None
        data['timestamp'] = stamp
        history = data.get('history', [])
        data['history'] = [h for h in history[-60:] if isinstance(h, list) and len(h) == 3
                           and isinstance(h[0], (int, float)) and isinstance(h[2], (int, float))]
        if data.get('metrics') is not None and not isinstance(data['metrics'], dict):
            data.pop('metrics')
        return data
    except (ValueError, TypeError, KeyError):
        return None


# --------------------------------------------------------------------------------------
# 悬浮窗位置记忆
# --------------------------------------------------------------------------------------
def read_window_state() -> dict:
    data = read_json(WINDOW_STATE_PATH) or {}
    try:
        if 'x' in data and 'y' in data:
            data['x'], data['y'] = int(data['x']), int(data['y'])
        return data
    except (ValueError, TypeError, OverflowError):
        return {}


def write_window_state(data: dict) -> None:
    try:
        atomic_write_json(WINDOW_STATE_PATH, data)
    except (OSError, ValueError) as exc:
        log(f'window.json 写入失败：{exc}')


# --------------------------------------------------------------------------------------
# 托盘图标位图（纯 Python 画像素 + 写 .ico）
# --------------------------------------------------------------------------------------
def _clamp(v: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return lo if v < lo else (hi if v > hi else v)


def _seg_alpha(px: float, py: float, x1: float, y1: float, x2: float, y2: float, half: float) -> float:
    dx, dy = x2 - x1, y2 - y1
    length2 = dx * dx + dy * dy
    t = 0.0 if length2 == 0 else _clamp(((px - x1) * dx + (py - y1) * dy) / length2)
    qx, qy = x1 + t * dx, y1 + t * dy
    dist = ((px - qx) ** 2 + (py - qy) ** 2) ** 0.5
    return _clamp(half - dist + 0.5)


def _dot_alpha(px: float, py: float, cx: float, cy: float, radius: float) -> float:
    dist = ((px - cx) ** 2 + (py - cy) ** 2) ** 0.5
    return _clamp(radius - dist + 0.5)


def _glyph_alpha(glyph: str, x: float, y: float, size: float) -> float:
    hw = max(1.1, size * 0.052)
    if glyph == "ok":
        return max(
            _seg_alpha(x, y, 0.30 * size, 0.52 * size, 0.43 * size, 0.655 * size, hw),
            _seg_alpha(x, y, 0.43 * size, 0.655 * size, 0.72 * size, 0.335 * size, hw),
        )
    if glyph == "x":
        return max(
            _seg_alpha(x, y, 0.335 * size, 0.335 * size, 0.665 * size, 0.665 * size, hw),
            _seg_alpha(x, y, 0.665 * size, 0.335 * size, 0.335 * size, 0.665 * size, hw),
        )
    if glyph == "!":
        return max(
            _seg_alpha(x, y, 0.5 * size, 0.28 * size, 0.5 * size, 0.565 * size, hw),
            _dot_alpha(x, y, 0.5 * size, 0.725 * size, hw * 1.05),
        )
    if glyph == "dots":
        return max(
            _dot_alpha(x, y, 0.325 * size, 0.5 * size, hw * 1.05),
            _dot_alpha(x, y, 0.5 * size, 0.5 * size, hw * 1.05),
            _dot_alpha(x, y, 0.675 * size, 0.5 * size, hw * 1.05),
        )
    return _seg_alpha(x, y, 0.36 * size, 0.5 * size, 0.64 * size, 0.5 * size, hw)


def _render_rgba(size: int, rgb: tuple, glyph: str) -> bytes:
    """画一个带状态符号的圆形图标，返回 top-down BGRA 字节。"""
    cx = cy = size / 2.0
    radius = size * 0.43
    ring = size * 0.315
    buf = bytearray(size * size * 4)
    base_r, base_g, base_b = rgb
    for y in range(size):
        py = y + 0.5
        for x in range(size):
            px = x + 0.5
            dist = ((px - cx) ** 2 + (py - cy) ** 2) ** 0.5
            alpha = _clamp(radius - dist + 0.5)
            r, g, b = base_r, base_g, base_b
            if dist > ring:  # 外圈稍暗，做出立体感
                r, g, b = r * 0.74, g * 0.74, b * 0.74
            hl = ((px - cx * 0.70) ** 2 + (py - cy * 0.70) ** 2) ** 0.5
            if hl < size * 0.17:  # 左上高光
                r, g, b = min(1.0, r * 1.30 + 0.10), min(1.0, g * 1.30 + 0.10), min(1.0, b * 1.30 + 0.10)
            ga = _glyph_alpha(glyph, px, py, size)
            if ga > 0.0:
                r = r * (1 - ga) + ga
                g = g * (1 - ga) + ga
                b = b * (1 - ga) + ga
            i = (y * size + x) * 4
            buf[i] = int(_clamp(b) * 255 + 0.5)
            buf[i + 1] = int(_clamp(g) * 255 + 0.5)
            buf[i + 2] = int(_clamp(r) * 255 + 0.5)
            buf[i + 3] = int(alpha * 255 + 0.5)
    return bytes(buf)


def build_ico(path: Path, sizes=(16, 20, 24, 28, 32, 40, 48, 64), rgb=(0.5, 0.5, 0.5), glyph: str = "dash") -> None:
    images: list[bytes] = []
    for size in sizes:
        pixels = _render_rgba(size, rgb, glyph)
        header = struct.pack(
            "<IiiHHIIiiII", 40, size, size * 2, 1, 32, 0, len(pixels), 0, 0, 0, 0,
        )
        rows = b"".join(pixels[y * size * 4:(y + 1) * size * 4] for y in range(size - 1, -1, -1))
        mask_stride = ((size + 31) // 32) * 4
        images.append(header + rows + b"\x00" * (mask_stride * size))

    count = len(images)
    offset = 6 + 16 * count
    directory = struct.pack("<HHH", 0, 1, count)
    entries = b""
    for size, data in zip(sizes, images):
        entries += struct.pack(
            "<BBBBHHII", size if size < 256 else 0, size if size < 256 else 0,
            0, 0, 1, 32, len(data), offset,
        )
        offset += len(data)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as fh:
        fh.write(directory + entries + b"".join(images))


def icon_path_for(state: str) -> Path:
    state = state if state in STATE_RGB else STATE_UNKNOWN
    return ICON_DIR / f"{state}.ico"


def ensure_icons() -> dict:
    if not IS_WINDOWS:
        return {}
    made = {}
    for state in STATE_RGB:
        path = icon_path_for(state)
        if not path.exists():
            try:
                build_ico(path, rgb=STATE_RGB[state], glyph=STATE_GLYPH[state])
            except OSError as exc:
                log(f"图标生成失败 {state}: {exc}")
                continue
        made[state] = path
    return made


# --------------------------------------------------------------------------------------
# Win32 常量与结构
# --------------------------------------------------------------------------------------
if IS_WINDOWS:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    WM_DESTROY = 0x0002
    WM_CLOSE = 0x0010
    WM_NULL = 0x0000
    WM_LBUTTONUP = 0x0202
    WM_LBUTTONDBLCLK = 0x0203
    WM_RBUTTONUP = 0x0205
    WM_CONTEXTMENU = 0x007B
    WM_APP = 0x8000
    WM_TRAY_CALLBACK = WM_APP + 1
    WM_CHECK_DONE = WM_APP + 2

    NIM_ADD, NIM_MODIFY, NIM_DELETE = 0, 1, 2
    NIF_MESSAGE, NIF_ICON, NIF_TIP, NIF_INFO = 0x01, 0x02, 0x04, 0x10
    NIIF_INFO, NIIF_WARNING, NIIF_ERROR, NIIF_NOSOUND = 0x1, 0x2, 0x3, 0x10
    NIIF_FLAGS = {STATE_OK: NIIF_INFO, STATE_DEGRADED: NIIF_WARNING, STATE_DOWN: NIIF_ERROR}

    MF_STRING, MF_CHECKED, MF_SEPARATOR, MF_GRAYED = 0x0, 0x8, 0x800, 0x1
    TPM_RIGHTBUTTON, TPM_RETURNCMD, TPM_NONOTIFY = 0x2, 0x100, 0x80
    LR_LOADFROMFILE = 0x0010
    IMAGE_ICON = 1
    SM_CXSMICON, SM_CYSMICON = 49, 50
    SW_RESTORE = 9
    IDI_APPLICATION = 32512

    MENU_CHECK_NOW = 1001
    MENU_OPEN_WINDOW = 1002
    MENU_COPY_DIAG = 1003
    MENU_OPEN_LOG = 1004
    MENU_AUTOSTART = 1005
    MENU_ABOUT = 1006
    MENU_EXIT = 1007
    MENU_AUTOSTART_WINDOW = 1008

    WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT,
                                 wintypes.WPARAM, wintypes.LPARAM)

    class WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.UINT),
            ("style", wintypes.UINT),
            ("lpfnWndProc", WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HANDLE),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
            ("hIconSm", wintypes.HICON),
        ]

    class GUID(ctypes.Structure):
        _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                    ("Data3", wintypes.WORD), ("Data4", ctypes.c_byte * 8)]

    class NOTIFYICONDATAW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("hWnd", wintypes.HWND),
            ("uID", wintypes.UINT),
            ("uFlags", wintypes.UINT),
            ("uCallbackMessage", wintypes.UINT),
            ("hIcon", wintypes.HICON),
            ("szTip", wintypes.WCHAR * 128),
            ("dwState", wintypes.DWORD),
            ("dwStateMask", wintypes.DWORD),
            ("szInfo", wintypes.WCHAR * 256),
            ("uVersion", wintypes.UINT),
            ("szInfoTitle", wintypes.WCHAR * 64),
            ("dwInfoFlags", wintypes.DWORD),
            ("guidItem", GUID),
            ("hBalloonIcon", wintypes.HICON),
        ]

    class RECT(ctypes.Structure):
        _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                    ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

    class MONITORINFOEXW(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", RECT), ("rcWork", RECT),
                    ("dwFlags", wintypes.DWORD), ("szDevice", wintypes.WCHAR * 32)]

    MONITORENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC,
                                         ctypes.POINTER(RECT), wintypes.LPARAM)
    user32.EnumDisplayMonitors.restype = wintypes.BOOL
    user32.EnumDisplayMonitors.argtypes = [wintypes.HDC, ctypes.c_void_p, MONITORENUMPROC, wintypes.LPARAM]
    user32.GetMonitorInfoW.restype = wintypes.BOOL
    user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MONITORINFOEXW)]

    # ---- 全部显式声明签名：x64 下句柄/指针按默认 c_int 会被截断 ----
    user32.DefWindowProcW.restype = ctypes.c_ssize_t
    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.RegisterClassExW.restype = wintypes.ATOM
    user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
    ]
    user32.DestroyWindow.restype = wintypes.BOOL
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.GetMessageW.restype = ctypes.c_int
    user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.restype = ctypes.c_ssize_t
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.PostQuitMessage.argtypes = [ctypes.c_int]
    user32.PostMessageW.restype = wintypes.BOOL
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    user32.RegisterWindowMessageW.restype = wintypes.UINT
    user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
    user32.CreatePopupMenu.restype = wintypes.HMENU
    user32.CreatePopupMenu.argtypes = []
    user32.DestroyMenu.restype = wintypes.BOOL
    user32.DestroyMenu.argtypes = [wintypes.HMENU]
    user32.AppendMenuW.restype = wintypes.BOOL
    user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
    user32.TrackPopupMenu.restype = ctypes.c_int
    user32.TrackPopupMenu.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int,
                                      ctypes.c_int, wintypes.HWND, wintypes.LPVOID]
    user32.LoadImageW.restype = wintypes.HANDLE
    user32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT,
                                  ctypes.c_int, ctypes.c_int, wintypes.UINT]
    user32.LoadIconW.restype = wintypes.HICON
    user32.LoadIconW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR]
    user32.GetSystemMetrics.restype = ctypes.c_int
    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.FindWindowW.restype = wintypes.HWND
    user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    user32.GetParent.restype = wintypes.HWND
    user32.GetParent.argtypes = [wintypes.HWND]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL
    user32.CloseClipboard.argtypes = []
    user32.SetClipboardData.restype = wintypes.HANDLE
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.DestroyIcon.restype = wintypes.BOOL
    user32.DestroyIcon.argtypes = [wintypes.HICON]

    shell32.Shell_NotifyIconW.restype = wintypes.BOOL
    shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]

    kernel32.GetModuleHandleW.restype = wintypes.HMODULE
    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CreateEventW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateEventW.restype = wintypes.HANDLE
    kernel32.SetEvent.argtypes = [wintypes.HANDLE]
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.restype = wintypes.HGLOBAL
    user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
    user32.UnregisterClassW.restype = wintypes.BOOL
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalLock.restype = wintypes.LPVOID
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]


def find_status_window(title: str):
    """精确查找 Tk / Qt 状态小窗口。

    必须带窗口类名搜索：托盘自己也持有一个隐藏窗口，若只按标题找，
    会命中那个隐藏窗口，导致「左键点了没反应」。
    """
    if not IS_WINDOWS:
        return None
    handle = user32.FindWindowW("TkTopLevel", title)
    if handle:
        return handle
    handle = user32.FindWindowW(None, title)  # 兜底：确认不是托盘的隐藏窗口
    if not handle:
        return None
    buf = ctypes.create_unicode_buffer(64)
    user32.GetClassNameW(handle, buf, 64)
    return handle if buf.value.startswith(("Tk", "Qt")) else None


def list_monitors() -> list:
    """所有显示器的物理区域 / 工作区 / 各自 DPI（多屏且缩放不同时必须逐个算）。"""
    if not IS_WINDOWS:
        return []
    result = []
    try:
        shcore = ctypes.WinDLL("shcore")
        shcore.GetDpiForMonitor.argtypes = [wintypes.HMONITOR, ctypes.c_int,
                                            ctypes.POINTER(wintypes.UINT), ctypes.POINTER(wintypes.UINT)]
    except Exception:
        shcore = None

    def _callback(hmon, hdc, lprc, data):
        info = MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(MONITORINFOEXW)
        if not user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            return True
        dpi = 96
        if shcore:
            dx, dy = wintypes.UINT(), wintypes.UINT()
            try:
                if shcore.GetDpiForMonitor(hmon, 0, ctypes.byref(dx), ctypes.byref(dy)) == 0 and dx.value:
                    dpi = dx.value
            except Exception:
                pass
        result.append({
            "rect": (info.rcMonitor.left, info.rcMonitor.top, info.rcMonitor.right, info.rcMonitor.bottom),
            "work": (info.rcWork.left, info.rcWork.top, info.rcWork.right, info.rcWork.bottom),
            "dpi": dpi,
            "primary": bool(info.dwFlags & 1),
        })
        return True

    try:
        user32.EnumDisplayMonitors(None, None, MONITORENUMPROC(_callback), 0)
    except Exception:
        pass
    if not result:  # 兜底：只有主屏
        w, h = user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
        result.append({"rect": (0, 0, w, h), "work": (0, 0, w, h), "dpi": 96, "primary": True})
    return result


def monitor_at(x: int, y: int, monitors: list | None = None) -> dict | None:
    """点所在的显示器；不在任何显示器上时返回最近的那个。"""
    monitors = monitors if monitors is not None else list_monitors()
    if not monitors:
        return None
    for mon in monitors:
        l, t, r, b = mon["rect"]
        if l <= x < r and t <= y < b:
            return mon
    def _dist(mon):
        l, t, r, b = mon["rect"]
        return ((l + r) // 2 - x) ** 2 + ((t + b) // 2 - y) ** 2
    return min(monitors, key=_dist)


def virtual_bounds(monitors: list | None = None) -> tuple:
    """整个虚拟桌面（所有显示器并集）的边界。"""
    monitors = monitors if monitors is not None else list_monitors()
    if not monitors:
        return (0, 0, user32.GetSystemMetrics(0), user32.GetSystemMetrics(1))
    return (min(m["rect"][0] for m in monitors), min(m["rect"][1] for m in monitors),
            max(m["rect"][2] for m in monitors), max(m["rect"][3] for m in monitors))


def single_instance(name: str) -> bool:
    handle = acquire_instance(name)
    if handle and IS_WINDOWS:
        _MUTEX_HANDLES.append(handle)
    return bool(handle)


def copy_to_clipboard(hwnd, text: str) -> bool:
    if not IS_WINDOWS:
        return False
    data = (text + '\x00').encode('utf-16-le')
    handle = kernel32.GlobalAlloc(0x0002, len(data))
    if not handle:
        return False
    transferred = False
    try:
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return False
        ctypes.memmove(ptr, data, len(data))
        kernel32.GlobalUnlock(handle)
        if not user32.OpenClipboard(hwnd):
            return False
        try:
            user32.EmptyClipboard()
            transferred = bool(user32.SetClipboardData(13, handle))
            return transferred
        finally:
            user32.CloseClipboard()
    finally:
        if not transferred:
            kernel32.GlobalFree(handle)


# --------------------------------------------------------------------------------------
# 开机自启（往“启动”文件夹放一个静默 vbs）
# --------------------------------------------------------------------------------------
STARTUP_FILES = {kind: f"ssh-status-{kind}-{INSTANCE_ID}.vbs" for kind in ("tray", "window")}


def startup_shortcut_path(kind: str = "tray") -> Path:
    base = os.environ.get("APPDATA") or str(Path.home())
    name = STARTUP_FILES.get(kind, STARTUP_FILES["tray"])
    return Path(base) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / name


def vbs_launcher_text(mode: str = '--tray', portable: bool = False) -> str:
    def quote(value):
        return '"' + str(value).replace('"', '""') + '"'
    if getattr(sys, 'frozen', False) and not portable:
        command = subprocess.list2cmdline(application_command(mode, '--config', str(CONFIG_PATH)))
        return '\r\n'.join(('Option Explicit', 'Dim sh',
            'Set sh = CreateObject("WScript.Shell")',
            'sh.CurrentDirectory = ' + quote(APP_DIR),
            'sh.Run ' + quote(command) + ', 0, False', ''))
    candidates = ([] if portable else [str(Path(sys.executable).with_name('pythonw.exe'))]) + [
        r'%LOCALAPPDATA%\Programs\Python\Python314\pythonw.exe',
        r'%LOCALAPPDATA%\Programs\Python\Python313\pythonw.exe',
        r'%LOCALAPPDATA%\Programs\Python\Python312\pythonw.exe',
        r'%LOCALAPPDATA%\Programs\Python\Python311\pythonw.exe',
        r'%LOCALAPPDATA%\Programs\Python\Python310\pythonw.exe',
        r'%USERPROFILE%\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\pythonw.exe',
    ]
    lines = [
        'Option Explicit',
        'Dim fso, sh, exe, c, cands, script, folder, args',
        'Set fso = CreateObject("Scripting.FileSystemObject")',
        'Set sh = CreateObject("WScript.Shell")',
        ('folder = fso.GetParentFolderName(WScript.ScriptFullName)' if portable else 'folder = ' + quote(APP_DIR)),
        'script = fso.BuildPath(folder, "ssh_status_tray.py")',
        'cands = Array(' + ', '.join(quote(v) for v in candidates) + ')',
        'exe = ""',
        'For Each c In cands',
        '  c = sh.ExpandEnvironmentStrings(c)',
        '  If exe = "" And fso.FileExists(c) Then exe = c',
        'Next',
        'If exe = "" Then exe = "pythonw.exe"',
        'sh.CurrentDirectory = folder',
        'args = " ' + mode + '"',
    ]
    if not portable:
        lines.append('args = args & " --config " & Chr(34) & ' + quote(CONFIG_PATH) + ' & Chr(34)')
    lines += [
        'On Error Resume Next',
        'sh.Run Chr(34) & exe & Chr(34) & " " & Chr(34) & script & Chr(34) & args, 0, False',
        'If Err.Number <> 0 Then MsgBox "Python could not start. Install Python 3.10+ with Tcl/Tk, or run ssh_status_tray.py manually.", 16, "SSH Status"',
        '',
    ]
    return '\r\n'.join(lines)


def application_command(*arguments: str) -> list[str]:
    if getattr(sys, 'frozen', False):
        return [sys.executable, *arguments]
    pythonw = Path(sys.executable).with_name('pythonw.exe')
    executable = str(pythonw) if pythonw.exists() else sys.executable
    return [executable, str(APP_DIR/'ssh_status_tray.py'), *arguments]


def install_startup(kind: str = "tray") -> Path:
    """kind: tray（托盘）| window（悬浮窗）| both"""
    kinds = {"tray": ["tray"], "window": ["window"], "both": ["tray", "window"]}.get(kind, ["tray"])
    last = startup_shortcut_path(kinds[0])
    for item in kinds:
        path = startup_shortcut_path(item)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(vbs_launcher_text("--tray" if item == "tray" else "--window"),
                        encoding="utf-16", newline="")
        last = path
        log(f"已开启开机自启（{'托盘' if item == 'tray' else '悬浮窗'}）：{path}")
    return last


def remove_startup() -> None:
    for item in ("tray", "window"):
        path = startup_shortcut_path(item)
        try:
            if path.exists():
                path.unlink()
                log(f"已关闭开机自启（{'托盘' if item == 'tray' else '悬浮窗'}）：{path}")
        except OSError as exc:
            log(f"关闭开机自启失败：{exc}")


def startup_enabled(kind: str = "tray") -> bool:
    return startup_shortcut_path(kind).exists()


# --------------------------------------------------------------------------------------
# 托盘应用
# --------------------------------------------------------------------------------------
class TrayApp(Collector):
    def __init__(self, cfg: dict):
        super().__init__(sys.modules[__name__], cfg)
        self.title = f"{cfg.get('display_name', '服务器')} {WINDOW_TITLE_SUFFIX}"
        self.hwnd = None
        self.wm_taskbar_created = 0
        self._hicons = {}
        self._wndproc_ref = None
        self._class_atom = None

    # ---------------- 图标 ----------------
    def _load_icons(self) -> None:
        small = user32.GetSystemMetrics(SM_CXSMICON) or 16
        for state, path in ensure_icons().items():
            handle = user32.LoadImageW(None, str(path), IMAGE_ICON, small, small, LR_LOADFROMFILE)
            if handle:
                self._hicons[state] = handle
        if not self._hicons:
            # MAKEINTRESOURCE(IDI_APPLICATION) 作为兜底图标
            self._hicons[STATE_UNKNOWN] = user32.LoadIconW(
                None, ctypes.cast(ctypes.c_void_p(IDI_APPLICATION), wintypes.LPCWSTR)
            )

    def _icon(self, state: str):
        return self._hicons.get(state) or self._hicons.get(STATE_UNKNOWN)

    # ---------------- 窗口与消息 ----------------
    def run(self, notify_test: bool = False) -> int:
        if not single_instance(TRAY_MUTEX_NAME):
            log("已有托盘实例在运行，退出。")
            return 0
        hinstance = kernel32.GetModuleHandleW(None)
        self._load_icons()

        self._wndproc_ref = WNDPROC(self._wndproc)
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.style = 0
        wc.lpfnWndProc = self._wndproc_ref
        wc.cbClsExtra = 0
        wc.cbWndExtra = 0
        wc.hInstance = hinstance
        wc.hIcon = self._icon(STATE_UNKNOWN)
        wc.hCursor = None
        wc.hbrBackground = None
        wc.lpszMenuName = None
        wc.lpszClassName = TRAY_CLASS_NAME
        wc.hIconSm = self._icon(STATE_UNKNOWN)
        self._class_atom = user32.RegisterClassExW(ctypes.byref(wc))
        if not self._class_atom:
            log(f"RegisterClassExW 失败：{ctypes.get_last_error()}")
            return 1

        self.hwnd = user32.CreateWindowExW(
            0, TRAY_CLASS_NAME, f"DshSshStatusTrayHidden-{INSTANCE_ID}", 0, 0, 0, 0, 0, None, None, hinstance, None,
        )
        if not self.hwnd:
            log(f"CreateWindowExW 失败：{ctypes.get_last_error()}")
            return 1

        self.wm_taskbar_created = user32.RegisterWindowMessageW("TaskbarCreated")
        self._add_icon()
        if notify_test:
            self._balloon_queue = (
                "SSH 状态托盘自检",
                f"气泡通知正常。已在监控 {target_text(self.cfg)}，每 {self.cfg['interval_seconds']}s 检测一次。",
                NIIF_INFO,
            )
            self._refresh_icon()
            log("已发送测试气泡：通知区域可见即表示托盘通知可用（8 秒后自动退出）")
            timer = threading.Timer(8.0, lambda: self.hwnd and user32.PostMessageW(self.hwnd, WM_CLOSE, 0, 0))
            timer.daemon = True
            timer.start()
        else:
            log(f"托盘已启动：{target_text(self.cfg)}，每 {self.cfg['interval_seconds']}s 检测一次")
            self.start_workers()

        msg = wintypes.MSG()
        while True:
            ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if ret in (0, -1):
                break
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        self.close()
        self.hwnd = None
        for icon in self._hicons.values():
            user32.DestroyIcon(icon)
        self._hicons.clear()
        user32.UnregisterClassW(TRAY_CLASS_NAME, hinstance)
        return 0

    def _add_icon(self) -> None:
        nid = self._make_nid(NIF_MESSAGE | NIF_ICON | NIF_TIP)
        if not shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)):
            log(f"托盘图标添加失败（explorer 未运行？）：{ctypes.get_last_error()}")
        else:
            log("托盘图标已添加")

    def _make_nid(self, flags: int) -> NOTIFYICONDATAW:
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self.hwnd
        nid.uID = 1
        nid.uFlags = flags
        nid.uCallbackMessage = WM_TRAY_CALLBACK
        nid.hIcon = self._icon(self.state)
        nid.szTip = self._tip_text()
        return nid

    def _tip_text(self) -> str:
        parts = [f"{self.cfg.get('display_name','服务器')} {target_text(self.cfg)}"]
        parts.append(summarize(self.result) if self.result else STATE_LABEL[self.state])
        line = metrics_line(self.metrics) if not metrics_expired(self.metrics, self.cfg) else ""
        if line:
            parts.append(line)
        elif self.cfg.get("metrics_enabled"):
            parts.append("资源：数据过期/采集暂停" if self.metrics else "资源：采集中…")
        if self.result:
            parts.append(self.result.get("time", "")[-8:])
        return " · ".join(parts)[:127]

    def _refresh_icon(self) -> None:
        if not self.hwnd:
            return
        nid = self._make_nid(NIF_ICON | NIF_TIP)
        if self._balloon_queue:
            title, body, kind = self._balloon_queue
            self._balloon_queue = None
            nid.uFlags |= NIF_INFO
            nid.szInfoTitle = title[:63]
            nid.szInfo = body[:255]
            nid.dwInfoFlags = kind
        if not shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid)):
            log(f"托盘图标更新失败：{ctypes.get_last_error()}")

    def _wndproc(self, hwnd, msg, wparam, lparam):
        try:
            if msg == self.wm_taskbar_created:
                log("检测到任务栏重建（explorer 重启），重新添加托盘图标")
                self._add_icon()
                return 0
            if msg == WM_TRAY_CALLBACK:
                event = lparam & 0xFFFF if IS_WINDOWS else lparam
                if event in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                    self._open_window()
                elif event in (WM_RBUTTONUP, WM_CONTEXTMENU):
                    self._show_menu()
                return 0
            if msg == WM_CHECK_DONE:
                self._refresh_icon()
                return 0
            if msg == WM_CLOSE:
                user32.DestroyWindow(hwnd)
                return 0
            if msg == WM_DESTROY:
                nid = NOTIFYICONDATAW()
                nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
                nid.hWnd = hwnd
                nid.uID = 1
                shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
                user32.PostQuitMessage(0)
                return 0
        except Exception as exc:  # 绝不让异常穿出 wndproc
            log(f"托盘回调异常：{exc!r}")
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    # ---------------- 菜单 ----------------
    def _show_menu(self) -> None:
        menu = user32.CreatePopupMenu()
        if not menu:
            return
        try:
            user32.AppendMenuW(menu, MF_STRING, MENU_CHECK_NOW, "立即检测")
            user32.AppendMenuW(menu, MF_STRING, MENU_OPEN_WINDOW, "打开悬浮窗")
            user32.AppendMenuW(menu, MF_STRING | MF_GRAYED, 0, f"状态：{STATE_LABEL[self.state]}")
            user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            user32.AppendMenuW(menu, MF_STRING, MENU_COPY_DIAG, "复制诊断信息")
            user32.AppendMenuW(menu, MF_STRING, MENU_OPEN_LOG, "查看日志")
            flags = MF_STRING | (MF_CHECKED if startup_enabled("tray") else 0)
            user32.AppendMenuW(menu, flags, MENU_AUTOSTART, "开机自启：托盘图标")
            flags_win = MF_STRING | (MF_CHECKED if startup_enabled("window") else 0)
            user32.AppendMenuW(menu, flags_win, MENU_AUTOSTART_WINDOW, "开机自启：悬浮窗")
            user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            user32.AppendMenuW(menu, MF_STRING, MENU_EXIT, "退出")

            point = wintypes.POINT()
            user32.GetCursorPos(ctypes.byref(point))
            user32.SetForegroundWindow(self.hwnd)
            cmd = user32.TrackPopupMenu(
                menu, TPM_RIGHTBUTTON | TPM_RETURNCMD | TPM_NONOTIFY,
                point.x, point.y, 0, self.hwnd, None,
            )
            user32.PostMessageW(self.hwnd, WM_NULL, 0, 0)
        finally:
            user32.DestroyMenu(menu)

        if not cmd:
            return
        if cmd == MENU_CHECK_NOW:
            self.request_check()
        elif cmd == MENU_OPEN_WINDOW:
            self._open_window()
        elif cmd == MENU_COPY_DIAG:
            self._copy_diagnostics()
        elif cmd == MENU_OPEN_LOG:
            try:
                if not LOG_PATH.exists():
                    log("（日志文件创建）")
                os.startfile(str(LOG_PATH))  # noqa: S606
            except OSError as exc:
                log(f"打开日志失败：{exc}")
        elif cmd == MENU_AUTOSTART:
            self._toggle_startup("tray")
        elif cmd == MENU_AUTOSTART_WINDOW:
            self._toggle_startup("window")
        elif cmd == MENU_EXIT:
            self._close_window()
            user32.DestroyWindow(self.hwnd)

    # ---------------- 动作 ----------------
    def _window_title(self) -> str:
        return f"{self.cfg.get('display_name', '服务器')} {WINDOW_TITLE_SUFFIX}"

    def _open_window(self) -> None:
        existing = find_status_window(self._window_title())
        if existing:
            user32.ShowWindow(existing, SW_RESTORE)
            user32.SetForegroundWindow(existing)
            return
        cmd = application_command('--window', '--config', str(CONFIG_PATH))
        try:
            kwargs = {}
            if IS_WINDOWS:
                kwargs["creationflags"] = 0x08000000 | 0x00000008  # NO_WINDOW | DETACHED_PROCESS
            subprocess.Popen(cmd, close_fds=True, **kwargs)
            log("已打开状态小窗口")
        except OSError as exc:
            log(f"打开小窗口失败：{exc}")

    def _close_window(self) -> None:
        existing = find_status_window(self._window_title())
        if existing:
            user32.PostMessageW(existing, WM_CLOSE, 0, 0)

    def _copy_diagnostics(self) -> None:
        lines = [
            f"{self.cfg.get('display_name','服务器')} SSH 连接诊断",
            f"目标         : {target_text(self.cfg)}",
            f"检测时间     : {self.result.get('time') if self.result else '尚未检测'}",
            f"状态         : {STATE_LABEL[self.state]}",
            f"连续失败     : {self.failures} 次",
        ]
        if self.result:
            r = self.result
            lines += [
                f"TCP {self.cfg['host']}:{self.cfg['port']} : {'通' if r['tcp_ok'] else '不通'} {r['tcp_ms']}ms {r.get('tcp_error','')}",
                f"SSH 登录     : {'成功' if r['ssh_ok'] else '失败'} {r['ssh_ms']}ms {r.get('ssh_error','')}",
                f"远端回显     : {r.get('ssh_output','')[:200]}",
            ]
        if self.metrics and self.metrics.get("ok"):
            m = self.metrics
            lines += [
                f"CPU          : {m.get('cpu_percent')}% / {cpu_topology_text(m)}",
                f"内存         : {m.get('mem_percent')}%  "
                f"{m.get('mem_used_mb', 0) / 1024:.1f}/{m.get('mem_total_mb', 0) / 1024:.1f} GB",
                f"已运行       : {m.get('uptime_hours', 0) / 24:.1f} 天",
            ]
        elif self.metrics:
            lines.append(f"资源         : 采集失败 {self.metrics.get('error', '')}")
        lines += [
            f"ssh.exe      : {find_ssh_exe() or '未找到'}",
            f"检测间隔     : {self.cfg['interval_seconds']}s",
            f"配置文件     : {CONFIG_PATH}",
        ]
        text = "\n".join(lines)
        if copy_to_clipboard(self.hwnd, text):
            log("诊断信息已复制到剪贴板")
        else:
            log("复制到剪贴板失败")

    def request_check(self) -> None:
        log('手动触发检测')
        super().request_check()

    def _toggle_startup(self, kind: str) -> None:
        path = startup_shortcut_path(kind)
        try:
            if path.exists():
                path.unlink()
                log(f"已关闭开机自启：{path}")
            else:
                install_startup(kind)
        except OSError as exc:
            log(f"设置开机自启失败：{exc}")

    # ---------------- 检测线程 ----------------


    def _refresh_icon_safe(self) -> None:
        if self.hwnd:
            user32.PostMessageW(self.hwnd, WM_CHECK_DONE, 0, 0)








# --------------------------------------------------------------------------------------
# 状态小窗口（tkinter + Canvas 手绘仪表盘，DPI 感知保证高清）
# --------------------------------------------------------------------------------------
def enable_dpi_awareness() -> None:
    """让进程声明 DPI 感知。

    不声明的话，在 4K/175% 这类缩放下整个窗口会被系统位图拉伸，字就糊了。
    """
    if not IS_WINDOWS:
        return
    try:
        ctypes.WinDLL("shcore").SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


class StatusWindow:
    """仪表盘式状态窗口：浅色卡片、圆角、进度条、延迟趋势，全部 Canvas 手绘。"""

    PAL = {
        "bg": "#eef1f5",          # 面板底色
        "card": "#ffffff",
        "card_border": "#e4e9f0",
        "text": "#1f2328",
        "sub": "#5b6472",
        "muted": "#8b949e",
        "faint": "#b6bdc7",
        "pill": "#f1f3f7",
        "pill_hover": "#e5eaf2",
        "pill_border": "#e2e6ee",
        "track": "#e9edf3",
        "accent": "#3b82f6",
        "accent2": "#7c5cff",
        "green": "#12b76a",
        "amber": "#f79009",
        "red": "#f04438",
        "gray": "#98a2b3",
    }
    STATE_COLOR = {
        STATE_OK: PAL["green"], STATE_DEGRADED: PAL["amber"], STATE_DOWN: PAL["red"],
        STATE_CHECKING: PAL["accent"], STATE_UNKNOWN: PAL["gray"],
    }
    KEY_COLOR = "#ff00fe"  # 抠图色，用来做圆角透明

    def __init__(self, cfg: dict, debug_window: bool = False):
        enable_dpi_awareness()
        import tkinter as tk
        from tkinter import font as tkfont

        self.cfg = cfg
        self.tk = tk
        self.tkfont = tkfont
        self.state = STATE_UNKNOWN
        self.result = None
        self.metrics = None
        self.history: list = []
        self._busy = False
        self._backend = Collector(sys.modules[__name__], cfg)
        self._view_key = None
        self._pressed_pill = None
        self._geometry_key = None
        self._pills: dict = {}
        self._pill_items: dict = {}
        self._hover: str | None = None
        self._drag = None
        self._flash = ""
        self.failures = 0
        self._alpha_applied = False
        self._saved = read_window_state() if cfg.get("remember_position", True) else {}
        self._pos: list | None = None
        self.collapsed = bool(self._saved.get("collapsed"))
        self.stale = False

        self.root = tk.Tk()
        self.root.title(f"{cfg.get('display_name','服务器')} {WINDOW_TITLE_SUFFIX}")
        self.root.overrideredirect(not debug_window)  # 调试模式保留标题栏，方便定位窗口
        if cfg.get("always_on_top", True):
            self.root.attributes("-topmost", True)
        opacity = float(cfg.get("floating_opacity", 1.0))
        if opacity < 0.999:   # 只有真要半透明时才启用分层窗口
            try:
                self.root.attributes("-alpha", opacity)
                self._alpha_applied = True
            except Exception:
                pass

        # 圆角优先交给 Windows 11 的 DWM 做（带抗锯齿、无彩边）；不支持时才退回抠图色方案
        self.dwm_round = self._enable_dwm_round()
        if self.dwm_round:
            self.panel_key = self.PAL["bg"]
        else:
            try:
                self.root.attributes("-transparentcolor", self.KEY_COLOR)
                self.panel_key = self.KEY_COLOR
            except Exception:
                self.panel_key = self.PAL["bg"]
        self.root.configure(bg=self.panel_key)

        # —— 高清关键：按窗口所在显示器的真实 DPI 缩放所有尺寸与字号（用像素字号，不用磅）——
        self._manual_pos = cfg.get("window_x") is not None and cfg.get("window_y") is not None
        if self._manual_pos:
            self._pos = [int(cfg["window_x"]), int(cfg["window_y"])]
        elif self._saved.get("x") is not None and self._saved.get("y") is not None:
            self._pos = [int(self._saved["x"]), int(self._saved["y"])]  # 上次拖到哪就还在哪
        start_monitor = monitor_at(self._pos[0] + 200, self._pos[1] + 100) if self._pos else None
        base_dpi = start_monitor["dpi"] if start_monitor else self.root.winfo_fpixels("1i")
        self.scale = max(1.0, round(base_dpi / 96.0, 2))
        fam = self._pick_font(("Microsoft YaHei UI", "Segoe UI Variable Display", "Segoe UI"))
        mono = self._pick_font(("Cascadia Mono", "Consolas", "Courier New"))
        self.f_title = tkfont.Font(family=fam, size=-self.px(15), weight="bold")
        self.f_sub = tkfont.Font(family=mono, size=-self.px(10))
        self.f_hero = tkfont.Font(family=fam, size=-self.px(19), weight="bold")
        self.f_sec = tkfont.Font(family=fam, size=-self.px(11.5), weight="bold")
        self.f_body = tkfont.Font(family=fam, size=-self.px(10.5))
        self.f_val = tkfont.Font(family=mono, size=-self.px(11))
        self.f_big = tkfont.Font(family=mono, size=-self.px(21), weight="bold")
        self.f_small = tkfont.Font(family=fam, size=-self.px(9.5))
        self.f_pill = tkfont.Font(family=fam, size=-self.px(10))
        self._font_specs = ((self.f_title, 15), (self.f_sub, 10), (self.f_hero, 19),
                            (self.f_sec, 11.5), (self.f_body, 10.5), (self.f_val, 11),
                            (self.f_big, 21), (self.f_small, 9.5), (self.f_pill, 10))

        self.canvas = tk.Canvas(self.root, bg=self.panel_key, highlightthickness=0, bd=0)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Button-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_motion_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        self.canvas.bind("<Motion>", self._on_hover)
        self.canvas.bind("<Button-3>", lambda _e: self._copy())
        # 鼠标移入变实、移出半透明（悬浮窗手感）
        self.canvas.bind("<Enter>", lambda _e: self._set_alpha(self.cfg.get("hover_opacity", 1.0)))
        self.canvas.bind("<Leave>", lambda _e: self._set_alpha(self.cfg.get("floating_opacity", 1.0)))
        self.root.bind("<Escape>", lambda _e: self.root.destroy())
        self.root.bind("<Destroy>", self._on_destroy)
        self.root.after(60, self.root.focus_force)

        self._card_items: list = []
        self._card_y0 = 0
        log(f"悬浮窗已打开：{self.scale:.2f}× 缩放（DPI {int(self.scale * 96)}），"
            f"圆角={'DWM' if self.dwm_round else '抠图色'}，"
            f"共 {len(list_monitors())} 个显示器，位置 {self._pos or '默认右下角'}")
        self._load_cache()
        if self.result is None:
            self._draw()
        self._backend.start_workers()
        self.root.after(200, self._auto_tick)

    # ---------------- 尺寸与绘制基础 ----------------
    def px(self, value: float) -> int:
        return int(round(value * self.scale))

    def _enable_dwm_round(self) -> bool:
        """让 Windows 11 的 DWM 给无边框窗口做圆角（带抗锯齿，不依赖抠图色）。"""
        if not IS_WINDOWS:
            return False
        try:
            self.root.update_idletasks()
            hwnd = int(self.root.winfo_id())
            parent = user32.GetParent(wintypes.HWND(hwnd))
            if parent:
                hwnd = int(parent)
            pref = ctypes.c_int(2)  # DWMWCP_ROUND
            dwmapi = ctypes.WinDLL("dwmapi")
            dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long
            dwmapi.DwmSetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD,
                                                     ctypes.c_void_p, wintypes.DWORD]
            return dwmapi.DwmSetWindowAttribute(wintypes.HWND(hwnd), 33,
                                                ctypes.byref(pref), ctypes.sizeof(pref)) == 0
        except Exception:
            return False

    def _pick_font(self, candidates) -> str:
        try:
            families = set(self.tkfont.families())
        except Exception:
            return candidates[0]
        for name in candidates:
            if name in families:
                return name
        return candidates[0]

    def _rrect_points(self, x0, y0, x1, y1, r) -> list:
        """圆角矩形的平滑多边形顶点（配合 smooth=True 得到抗锯齿圆角）。"""
        r = max(1, int(min(r, (x1 - x0) // 2, (y1 - y0) // 2)))
        return [
            x0 + r, y0, x1 - r, y0, x1 - r, y0, x1, y0, x1, y0 + r, x1, y0 + r,
            x1, y1 - r, x1, y1 - r, x1, y1, x1 - r, y1, x1 - r, y1, x0 + r, y1,
            x0 + r, y1, x0, y1, x0, y1 - r, x0, y1 - r, x0, y0 + r, x0, y0 + r, x0, y0,
        ]

    def _rrect(self, x0, y0, x1, y1, r, fill=None, outline=None) -> list:
        """抗锯齿圆角矩形：卡片 / 进度条 / 按钮统一用它，边缘平滑无锯齿。"""
        item = self.canvas.create_polygon(
            self._rrect_points(x0, y0, x1, y1, r), smooth=True, splinesteps=24,
            fill=fill if fill else "", outline=outline if outline else "",
            width=1 if outline else 0,
        )
        return [item]

    def _rrect_aliased(self, x0, y0, x1, y1, r, fill=None, outline=None) -> list:
        """硬边圆角矩形：只在“抠图色透明”兜底方案里画最外层面板用。

        （抗锯齿会把面板色和抠图色混出彩边，所以那条路径必须用硬边。）
        """
        c = self.canvas
        items = []
        d = 2 * r
        if fill:
            items.append(c.create_rectangle(x0 + r, y0, x1 - r, y1, fill=fill, outline="", width=0))
            items.append(c.create_rectangle(x0, y0 + r, x1, y1 - r, fill=fill, outline="", width=0))
            for sx, sy, start in ((x0, y0, 90), (x1 - d, y0, 0), (x0, y1 - d, 180), (x1 - d, y1 - d, 270)):
                items.append(c.create_arc(sx, sy, sx + d, sy + d, start=start, extent=90,
                                          fill=fill, outline="", style="pieslice"))
        if outline:
            items.append(c.create_line(x0 + r, y0, x1 - r, y0, fill=outline))
            items.append(c.create_line(x0 + r, y1, x1 - r, y1, fill=outline))
            items.append(c.create_line(x0, y0 + r, x0, y1 - r, fill=outline))
            items.append(c.create_line(x1, y0 + r, x1, y1 - r, fill=outline))
            for sx, sy, start in ((x0, y0, 90), (x1 - d, y0, 0), (x0, y1 - d, 180), (x1 - d, y1 - d, 270)):
                items.append(c.create_arc(sx, sy, sx + d, sy + d, start=start, extent=90,
                                          style="arc", outline=outline))
        return items

    def _text(self, x, y, text, font, fill, anchor="nw"):
        return self.canvas.create_text(x, y, text=text, font=font, fill=fill, anchor=anchor)

    def _bar(self, x0, y0, x1, y1, ratio, color, radius=None) -> None:
        radius = radius if radius is not None else (y1 - y0) // 2
        self._rrect(x0, y0, x1, y1, radius, fill=self.PAL["track"])
        level = max(0.0, min(1.0, float(ratio or 0)))
        width = (x1 - x0) * level
        if width >= 2:
            self._rrect(x0, y0, x0 + max(width, (y1 - y0)), y1, radius, fill=color)

    def _section_dot(self, x, cy, color) -> None:
        r = self.px(3.5)
        self.canvas.create_oval(x, cy - r, x + r * 2, cy + r, fill=color, outline="")

    def _threshold_color(self, value) -> str:
        value = value or 0
        return self.PAL["green"] if value < 70 else (self.PAL["amber"] if value < 90 else self.PAL["red"])

    # ---------------- 仪表盘绘制 ----------------
    def _draw(self) -> None:
        view_key = repr((self.cfg, self.result, self.metrics, self.history, self.collapsed,
                         self.stale, self._flash, self._busy, self.scale))
        if view_key == self._view_key:
            return
        self._view_key = view_key
        c = self.canvas
        c.delete("all")
        self._pills = {}
        self._pill_items = {}
        P = self.PAL
        pad = self.px(15)
        W = self.px(404)
        card_pad = self.px(13)
        inner = pad + card_pad
        inner_w = W - pad * 2 - card_pad * 2
        y = self.px(13)

        # 标题 / 地址
        self._text(pad, y, self.cfg.get("display_name", "服务器"), self.f_title, P["text"])
        self._text(pad + self.px(4), y + self.px(22), target_text(self.cfg), self.f_sub, P["muted"])

        # 右上角按钮：刷新 / 设置 / 收起 / ×
        pill_h = self.px(24)
        right = W - pad
        specs = [("close", "×", self.px(24)), ("collapse", "展开" if self.collapsed else "收起", self.px(46)),
                 ("settings", "设置", self.px(42)), ("refresh", "检测中" if self._busy else "刷新", self.px(44))]
        for key, label, width in specs:
            right -= width
            self._pill(key, label, right, y, width, pill_h)
            right -= self.px(6)

        # 状态主行
        hero_y = y + self.px(50)
        color = self.STATE_COLOR.get(self.state, P["gray"])
        r = self.px(6)
        c.create_oval(pad, hero_y + self.px(4), pad + r * 2, hero_y + self.px(4) + r * 2, fill=color, outline="")
        self._text(pad + r * 2 + self.px(9), hero_y, STATE_LABEL.get(self.state, self.state),
                   self.f_hero, color)
        if self.result and self.result.get("ssh_ok"):
            self._text(W - pad, hero_y + self.px(7), f"{self.result.get('ssh_ms', 0)} ms",
                       self.f_val, P["muted"], anchor="ne")
        y = hero_y + self.px(34)

        if not self.collapsed:
            y = self._card_connection(y, pad, W)
            y = self._card_resources(y, pad, W)
            y = self._card_trend(y, pad, W)

        # 页脚
        stamp = (self.result or {}).get("time", "—")
        stamp = stamp[11:] if len(stamp) > 11 else stamp
        if self._flash:
            footer = self._flash
        elif self.stale:
            footer = f"{stamp} · 缓存状态，正在重新检测…"
        else:
            footer = f"{stamp} 更新 · 每 {self.cfg.get('interval_seconds', 20)} 秒自动检测 · 右键复制状态 JSON"
        self._text(pad, y + self.px(2), footer, self.f_small, P["muted"])
        h = y + self.px(20)

        # 面板底最后画，然后压到最下层（保证在卡片和文字下面）
        panel_radius = self.px(8) if self.dwm_round else self.px(14)
        if self.dwm_round:
            panel = self._rrect(0, 0, W - 1, h - 1, panel_radius, fill=P["bg"], outline=P["card_border"])
            for item in panel:
                c.tag_lower(item)
        else:
            panel = self._rrect_aliased(0, 0, W - 1, h - 1, panel_radius, fill=P["bg"], outline=P["card_border"])
            for item in reversed(panel):
                c.tag_lower(item)
        self._last_size = (W, h)      # winfo_width 要等事件循环才更新，这里自己记准确尺寸
        self._apply_geometry(W, h)

    def _pill(self, key: str, label: str, x, y, w, h) -> None:
        P = self.PAL
        fill = P["pill_hover"] if self._hover == key else P["pill"]
        items = self._rrect(x, y, x + w, y + h, h // 2, fill=fill, outline=P["pill_border"])
        self._text(x + w // 2, y + h // 2, label, self.f_pill, P["text"], anchor="center")
        self._pills[key] = (x, y, x + w, y + h)
        self._pill_items[key] = items

    def _card_start(self, y, pad, W) -> int:
        """先铺卡片底（占位高度），内容随后画在上面，最后再校正卡片高度。"""
        self._card_y0 = y
        self._card_items = self._rrect(pad, y, W - pad, y + self.px(40), self.px(12),
                                       fill=self.PAL["card"], outline=self.PAL["card_border"])
        return y + self.px(13)

    def _card_end(self, y, pad, W) -> int:
        y1 = y + self.px(12)
        self._set_rrect(self._card_items, pad, self._card_y0, W - pad, y1, self.px(12))
        return y1 + self.px(10)

    def _set_rrect(self, items, x0, y0, x1, y1, r) -> None:
        """给卡片底定高（重算多边形顶点）。"""
        if not items:
            return
        self.canvas.coords(items[0], *self._rrect_points(x0, y0, x1, y1, r))

    def _card_header(self, y, pad, dot_color, title, right_text) -> int:
        self._section_dot(pad + self.px(13), y + self.px(6), dot_color)
        self._text(pad + self.px(25), y, title, self.f_sec, self.PAL["text"])
        if right_text:
            self._text(self.px(404) - pad - self.px(13), y + self.px(2), right_text,
                       self.f_small, self.PAL["muted"], anchor="ne")
        return y + self.px(24)

    def _row(self, y, x0, x1, label, value, value_color=None, font=None) -> int:
        self._text(x0, y, label, self.f_body, self.PAL["sub"])
        self._text(x1, y + self.px(1), value, font or self.f_val,
                   value_color or self.PAL["text"], anchor="ne")
        return y + self.px(19)

    def _card_connection(self, y, pad, W) -> int:
        P = self.PAL
        r = self.result or {}
        inner, inner_w = pad + self.px(13), W - pad * 2 - self.px(26)
        y = self._card_start(y, pad, W)
        self._card_header(y, pad, self.STATE_COLOR.get(self.state, P["gray"]), "连接",
                          (r.get("time") or "—")[11:])
        y += self.px(24)
        if r:
            ok = bool(r.get("ssh_ok"))
            big_color = P["green"] if ok else (P["amber"] if r.get("tcp_ok") else P["red"])
            self._text(inner, y, "SSH 登录往返", self.f_body, P["muted"])
            self._text(inner + inner_w, y - self.px(5), f"{r.get('ssh_ms', 0)} ms", self.f_big,
                       big_color, anchor="ne")
            y += self.px(32)
            y = self._row(y, inner, inner + inner_w, f"TCP {r.get('tcp_port', self.cfg['port'])} 握手",
                          '经 SSH 代理' if r.get('tcp_skipped') else f"{'通' if r.get('tcp_ok') else '不通'} · {r.get('tcp_ms', 0)} ms",
                          P["text"] if r.get("tcp_ok") or r.get('tcp_skipped') else P["red"])
            y = self._row(y, inner, inner + inner_w, "SSH 密钥登录",
                          f"{'成功' if ok else '失败'} · {r.get('ssh_ms', 0)} ms",
                          P["text"] if ok else P["red"])
            y = self._row(y, inner, inner + inner_w, "远端回显",
                          (r.get("ssh_output") or "—")[:16], P["text"])
            y = self._row(y, inner, inner + inner_w, "连续失败",
                          f"{self.failures} 次", P["text"] if not self.failures else P["amber"])
            err = ((r.get('tcp_error') if not r.get('tcp_skipped') else '') or
                   (r.get('ssh_error') if not ok else ''))
            if err:
                wrapped = self._wrap(err, 44)
                self._text(inner, y + self.px(3), wrapped, self.f_small, P["amber"])
                y += self.px(15) * (wrapped.count("\n") + 1)
        else:
            self._text(inner, y, "正在检测…", self.f_body, P["muted"])
            y += self.px(18)
        return self._card_end(max(y + self.px(3), self._card_y0 + self.px(158)), pad, W)

    def _card_resources(self, y, pad, W) -> int:
        P = self.PAL
        m = self.metrics
        inner, inner_w = pad + self.px(13), W - pad * 2 - self.px(26)
        y = self._card_start(y, pad, W)
        self._card_header(y, pad, P["accent"], "资源",
                          cpu_topology_text(m) if m and m.get('ok') else ("采集失败" if m else "采集中…"))
        y += self.px(24)
        if m and m.get("ok"):
            cpu = m.get("cpu_percent") or 0
            mem = m.get("mem_percent") or 0
            used = (m.get("mem_used_mb") or 0) / 1024
            total = (m.get("mem_total_mb") or 0) / 1024
            avail = (m.get("mem_available_mb") or 0) / 1024
            committed = (m.get("mem_committed_mb") or 0) / 1024
            self._text(inner, y, "CPU", self.f_body, P["sub"])
            self._text(inner + inner_w, y, f"{cpu}%", self.f_sec, self._threshold_color(cpu), anchor="ne")
            cpu_time = m.get("cpu_time")
            if cpu_time is not None and abs(int(cpu_time) - int(cpu)) >= 3:
                self._text(inner + inner_w - self.px(112), y + self.px(1), f"Time {cpu_time}%",
                           self.f_small, P["muted"], anchor="ne")
            y += self.px(19)
            self._bar(inner, y, inner + inner_w, y + self.px(7), cpu / 100.0, self._threshold_color(cpu))
            y += self.px(20)
            self._text(inner, y, "内存", self.f_body, P["sub"])
            self._text(inner + inner_w, y, f"可用 {avail:.1f} GB", self.f_small,
                       P["muted"], anchor="ne")
            self._text(inner + inner_w - self.px(112), y - self.px(1), f"{mem}%", self.f_sec,
                       self._threshold_color(mem), anchor="ne")
            y += self.px(19)
            self._bar(inner, y, inner + inner_w, y + self.px(7), mem / 100.0, self._threshold_color(mem))
            y += self.px(20)
            days = (m.get("uptime_hours") or 0) / 24
            self._text(inner, y, f"{cpu_topology_text(m)} · 已运行 {days:.1f} 天",
                       self.f_small, P["muted"])
            y += self.px(15)
            detail = f"已用 {used:.1f}/{total:.1f} GB · 已提交 {committed:.0f} GB · 采样 {str(m.get('time', ''))[-8:]}"
            if m.get("cpu_source") == "cim-legacy":
                detail += " · CPU=旧计数器口径"
            self._text(inner, y, detail, self.f_small, P["muted"])
            y += self.px(15)
        else:
            msg = (m or {}).get("error") or "等待首次采集（约 1 秒）"
            self._text(inner, y, self._wrap(msg, 44), self.f_small, P["muted"])
            y += self.px(16) * (self._wrap(msg, 44).count('\n') + 1)
        return self._card_end(max(y + self.px(3), self._card_y0 + self.px(172)), pad, W)

    def _card_trend(self, y, pad, W) -> int:
        P = self.PAL
        inner, inner_w = pad + self.px(13), W - pad * 2 - self.px(26)
        values = [h for h in self.history][-40:]
        peak = max([(v[2] or 0) for v in values] + [200])
        y = self._card_start(y, pad, W)
        self._card_header(y, pad, P["accent2"], "延迟趋势",
                          f"峰值 {peak} ms · 最近 {len(values)} 次" if values else "暂无数据")
        y += self.px(24)
        height = self.px(36)
        if values:
            slots = max(1, int(inner_w // self.px(8)))
            for index, (_ts, state, ms) in enumerate(reversed(values[-slots:])):
                x0 = inner + inner_w - (index + 1) * self.px(8)
                if x0 < inner:
                    break
                bar_h = max(self.px(3), min(1.0, (ms or 0) / peak) * height)
                self._rrect(x0, y + height - bar_h, x0 + self.px(5), y + height,
                            self.px(2), fill=self.STATE_COLOR.get(state, P["gray"]))
            self.canvas.create_line(inner, y + height, inner + inner_w, y + height,
                                    fill=P["card_border"])
        else:
            self._text(inner, y + self.px(8), "还没有历史数据", self.f_small, P["muted"])
        y += height + self.px(6)
        return self._card_end(y + self.px(3), pad, W)

    def _wrap(self, text: str, per_line: int) -> str:
        text = str(text)
        out, line = [], ""
        for ch in text:
            line += ch
            if len(line) >= per_line:
                out.append(line)
                line = ""
        if line:
            out.append(line)
        return "\n".join(out[:3])

    def _apply_geometry(self, width: int, height: int) -> None:
        """悬浮窗：位置一旦确定就保持不变（拖动后不会被刷新弹回去），并支持多显示器。"""
        geometry_key = (width, height, tuple(self._pos or ()))
        if geometry_key == self._geometry_key:
            return
        self.canvas.configure(width=width, height=height)
        monitors = list_monitors()
        if self._pos is None:
            primary = next((m for m in monitors if m["primary"]), monitors[0])
            l, t, r, b = primary["work"]
            self._pos = [r - width - self.px(18), b - height - self.px(58)]  # 首次贴主屏右下角
        x, y = int(self._pos[0]), int(self._pos[1])
        # 夹在“整个虚拟桌面”范围内，而不是只夹主屏 —— 否则永远拖不到副屏
        vx0, vy0, vx1, vy1 = virtual_bounds(monitors)
        keep_x, keep_y = self.px(150), self.px(70)
        x = max(vx0 - width + keep_x, min(x, vx1 - keep_x))
        y = max(vy0 - height + keep_y, min(y, vy1 - keep_y))
        target = monitor_at(x + width // 2, y + height // 2, monitors)
        if target:  # 完全落在显示器之外时拉回来
            l, t, r, b = target["rect"]
            if x + width < l or x > r:
                x = max(l, min(x, r - width))
            if y + height < t or y > b:
                y = max(t, min(y, b - height))
            # 显示器缩小或内容变长时，保证顶部按钮和页脚仍在工作区内。
            wl, wt, wr, wb = target['work']
            if height <= wb - wt:
                y = max(wt, min(y, wb - height))
        self._pos = [x, y]
        self.root.geometry(f"{width}x{height}+{x}+{y}")
        self._geometry_key = (width, height, tuple(self._pos))

    def _size(self) -> tuple:
        """窗口当前尺寸（优先用绘制时算出的，避免 winfo_width 的延迟）。"""
        if getattr(self, "_last_size", None):
            return self._last_size
        return (self.root.winfo_width() or self.px(404), self.root.winfo_height() or self.px(200))

    def _apply_scale(self, dpi: int) -> bool:
        """跨屏到不同缩放的显示器时重建字号（否则 1080p 副屏上会大得离谱）。"""
        scale = max(1.0, round((dpi or 96) / 96.0, 2))
        if abs(scale - self.scale) < 0.01:
            return False
        self.scale = scale
        for font, logical in self._font_specs:
            font.configure(size=-self.px(logical))
        return True

    def _sync_monitor_scale(self) -> None:
        """按窗口当前所在显示器校正缩放，必要时重画。"""
        if self._pos is None:
            return
        w, h = self._size()
        mon = monitor_at(self._pos[0] + w // 2, self._pos[1] + h // 2)
        if not mon or not self._apply_scale(mon["dpi"]):
            return
        cx, cy = self._pos[0] + w // 2, self._pos[1] + h // 2
        log(f"跨屏切换：DPI {mon['dpi']}（{self.scale:.2f}×）")
        self._draw()
        w2, h2 = self._size()
        self._pos = [cx - w2 // 2, cy - h2 // 2]   # 保持中心不跳
        self._apply_geometry(w2, h2)
        self._save_window_state()

    def _set_alpha(self, value) -> None:
        """鼠标移入/移出时的透明度；1.0 时不动分层样式，避免影响 DWM 圆角。"""
        try:
            if float(value) >= 0.999 and not self._alpha_applied:
                return
            self.root.attributes("-alpha", float(value))
            self._alpha_applied = float(value) < 0.999
        except Exception:
            pass

    def _snap(self) -> None:
        """松手后吸附到窗口所在显示器的边缘（阈值内）。"""
        if not self.cfg.get("snap_to_edge", True) or self._pos is None:
            return
        w, h = self._size()
        mon = monitor_at(self._pos[0] + w // 2, self._pos[1] + h // 2)
        if not mon:
            return
        l, t, r, b = mon["work"]
        margin, snap = self.px(12), self.px(28)
        x, y = self._pos
        if x - l <= snap:
            x = l + margin
        elif r - (x + w) <= snap:
            x = r - w - margin
        if y - t <= snap:
            y = t + margin
        elif b - (y + h) <= snap:
            y = b - h - margin
        self._pos = [x, y]
        self.root.geometry(f"+{x}+{y}")

    def _save_window_state(self) -> None:
        if not self.cfg.get("remember_position", True) or self._pos is None:
            return
        write_window_state({"x": int(self._pos[0]), "y": int(self._pos[1]),
                            "collapsed": bool(self.collapsed), "updated": _now()})

    def _on_destroy(self, event) -> None:
        if event.widget is self.root:
            self._save_window_state()
            self._backend._stop.set()
            self._backend._wake.set()
            self._backend._kill_stream()

    # ---------------- 交互 ----------------
    def _pill_at(self, x, y):
        for key, (x0, y0, x1, y1) in self._pills.items():
            if x0 <= x <= x1 and y0 <= y <= y1:
                return key
        return None

    def _on_hover(self, event) -> None:
        key = self._pill_at(event.x, event.y)
        if key == self._hover:
            return
        self._hover = key
        self.canvas.configure(cursor="hand2" if key else "")
        for name, items in self._pill_items.items():
            fill = self.PAL["pill_hover"] if name == key else self.PAL["pill"]
            for item in items:
                try:
                    self.canvas.itemconfigure(item, fill=fill)
                except Exception:
                    pass

    def _on_press(self, event) -> None:
        """除按钮以外的任何地方按住都能拖动（悬浮窗手感）。"""
        self._pressed_pill = self._pill_at(event.x, event.y)
        if self._pressed_pill:
            self._drag = None
            return
        self._drag = (event.x_root - self.root.winfo_x(), event.y_root - self.root.winfo_y())

    def _on_motion_drag(self, event) -> None:
        if not self._drag:
            return
        dx, dy = self._drag
        self._pos = [event.x_root - dx, event.y_root - dy]
        self.root.geometry(f"+{self._pos[0]}+{self._pos[1]}")

    def _on_release(self, event) -> None:
        if self._drag:
            self._drag = None
            self._sync_monitor_scale()   # 拖到别的显示器就按那台的 DPI 重建字号
            self._snap()
            self._save_window_state()
            return
        key = self._pill_at(event.x, event.y)
        pressed, self._pressed_pill = self._pressed_pill, None
        if not key or key != pressed:
            return
        log(f"窗口按钮：{key}")
        if key == "refresh":
            self._start_check()
        elif key == "settings":
            self._open_settings()
        elif key == "collapse":
            self.collapsed = not self.collapsed
            self._save_window_state()
            self._draw()
        elif key == "close":
            self._save_window_state()
            self.root.destroy()

    def _open_settings(self) -> None:
        from tkinter import ttk, messagebox
        if getattr(self, '_settings', None) and self._settings.winfo_exists():
            self._settings.lift()
            return
        dialog = self.tk.Toplevel(self.root)
        self._settings = dialog
        dialog.title('SSH 状态 · 设置')
        dialog.resizable(False, False)
        dialog.attributes('-topmost', True)
        frame = ttk.Frame(dialog, padding=18)
        frame.pack(fill='both', expand=True)
        fields = [
            ('display_name', '显示名称'), ('ssh_alias', 'SSH 别名（可留空）'),
            ('host', '服务器地址'), ('port', 'SSH 端口'), ('user', '用户名'),
            ('identity_file', '私钥文件路径'), ('interval_seconds', '连接检测间隔（秒）'),
            ('metrics_interval_seconds', '资源采样间隔（秒）'),
        ]
        values = {}
        for row, (key, label) in enumerate(fields):
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky='w', padx=(0, 14), pady=4)
            var = self.tk.StringVar(value=str(self.cfg[key]))
            values[key] = var
            ttk.Entry(frame, textvariable=var, width=36).grid(row=row, column=1, sticky='ew', pady=4)
        row = len(fields)
        ttk.Label(frame, text='填写别名时，地址、端口和身份由 SSH 配置决定。').grid(
            row=row, column=0, columnspan=2, sticky='w', pady=(6, 10))
        for key, label in (('floating_opacity', '不透明度'), ('hover_opacity', '悬停不透明度')):
            row += 1
            var = self.tk.DoubleVar(value=self.cfg[key] * 100)
            values[key] = var
            label_var = self.tk.StringVar(value=f'{label} {round(var.get())}%')
            ttk.Label(frame, textvariable=label_var).grid(row=row, column=0, sticky='w')
            ttk.Scale(frame, from_=30, to=100, variable=var,
                      command=lambda val, v=label_var, text=label: v.set(f'{text} {round(float(val))}%')).grid(
                          row=row, column=1, sticky='ew', pady=5)
        for key, label in (('metrics_enabled', '采集 CPU / 内存'), ('metrics_stream', '使用 SSH 长连接采样'),
                           ('always_on_top', '窗口置顶'), ('notify_on_change', '连接变化时通知')):
            row += 1
            var = self.tk.BooleanVar(value=self.cfg[key])
            values[key] = var
            ttk.Checkbutton(frame, text=label, variable=var).grid(row=row, column=0, columnspan=2, sticky='w', pady=4)
        row += 1
        status = self.tk.StringVar(value='保存后自动生效；高级选项保留在 config.json 中。')
        ttk.Label(frame, textvariable=status).grid(row=row, column=0, columnspan=2, sticky='w', pady=(10, 4))

        def save():
            try:
                raw = read_json(CONFIG_PATH) or dict(self.cfg)
                for key, var in values.items():
                    raw[key] = var.get() / 100 if key.endswith('opacity') else var.get()
                cfg = normalize_config(raw, strict=True)
                raw.update(cfg)
                atomic_write_json(CONFIG_PATH, raw)
                self._backend.reload_config()
                self._flash = '设置已保存并生效'
                dialog.destroy()
                self._view_key = None
                # 当前窗口立即应用，后台通过命名事件同步通知其他实例。
                self.root.after_idle(self._refresh_settings)
            except (ValueError, OSError, self.tk.TclError) as exc:
                messagebox.showerror('设置未保存', str(exc), parent=dialog)

        row += 1
        buttons = ttk.Frame(frame)
        buttons.grid(row=row, column=0, columnspan=2, sticky='e', pady=(12, 0))
        ttk.Button(buttons, text='取消', command=dialog.destroy).pack(side='left', padx=8)
        ttk.Button(buttons, text='保存', command=save).pack(side='left')
        dialog.bind('<Escape>', lambda _e: dialog.destroy())

    def _refresh_settings(self) -> None:
        self.cfg = dict(self._backend.cfg)
        self.root.title(f"{self.cfg['display_name']} {WINDOW_TITLE_SUFFIX}")
        self.root.attributes('-topmost', self.cfg['always_on_top'])
        self._set_alpha(self.cfg['floating_opacity'])
        self.result = self._cached_state_for_us()
        self.history = list((self.result or {}).get('history') or [])
        self._render(self.result or {'state': STATE_UNKNOWN})


    # ---------------- 数据 ----------------
    def _cached_state_for_us(self) -> dict | None:
        cached = read_state()
        return cached if cache_matches(cached, self.cfg) else None

    def _load_cache(self) -> None:
        cached = self._cached_state_for_us()
        if not cached:
            return
        self.history = list(cached.get("history") or [])
        self.result = cached
        self.metrics = cached.get("metrics")
        self._render(cached, stale=True)

    def _note_sample(self, result: dict) -> None:
        ts = result.get('timestamp')
        if any(h[0] == ts for h in self.history):
            return
        self.history.append([ts, result.get('state'), result.get('ssh_ms', 0) if result.get('ssh_ok') else 0])
        self.history = self.history[-60:]

    def _auto_tick(self) -> None:
        try:
            if self._backend.cfg != self.cfg:
                changed_target = target_id(self.cfg) != target_id(self._backend.cfg)
                self.cfg = dict(self._backend.cfg)
                self.root.title(f"{self.cfg['display_name']} {WINDOW_TITLE_SUFFIX}")
                self.root.attributes('-topmost', self.cfg['always_on_top'])
                self._set_alpha(self.cfg['floating_opacity'])
                if changed_target:
                    self.result = self.metrics = None
                    self.history = []
                    self.state = STATE_UNKNOWN
                self._view_key = None
            self._sync_monitor_scale()
            cached = self._cached_state_for_us()
            if cached:
                age = time.time() - cached['timestamp']
                self._busy = False if not self._busy else cached['timestamp'] < self._refresh_since
                self.result = cached
                self.failures = cached.get('failures', 0)
                self.history = list(cached.get('history') or self.history)
                self._render(cached, stale=not 0 <= age <= self.cfg['interval_seconds'] + self.cfg['ssh_timeout_seconds'] + 5)
            else:
                self._draw()
        except Exception as exc:
            log(f'窗口自动刷新异常：{exc!r}')
        finally:
            if self.root.winfo_exists():
                self.root.after(int(self.cfg['window_refresh_seconds'] * 1000), self._auto_tick)

    def _start_check(self) -> None:
        if self._busy:
            return
        self._busy = True
        self._refresh_since = time.time()
        self._flash = ''
        self._backend.request_check()
        self._draw()







    def _render(self, result: dict, stale: bool = False) -> None:
        self.state = result.get('state', STATE_UNKNOWN)
        self.stale = stale
        metrics = result.get('metrics')
        if not self.cfg['metrics_enabled']:
            metrics = {'ok': False, 'error': '资源采集已关闭'}
        elif not result.get('ssh_ok'):
            metrics = {'ok': False, 'error': 'SSH 不可用，资源采集已暂停'}
        elif metrics and metrics.get('ok') and (not valid_metrics(metrics) or metrics_expired(metrics, self.cfg)):
            metrics = {'ok': False, 'error': '资源数据已过期，等待重新连接'}
        self.metrics = metrics
        self._draw()

    # ---------------- 按钮 ----------------
    def _copy(self) -> None:
        payload = dict(self.result or {})
        if self.metrics:
            payload["metrics"] = self.metrics
        self.root.clipboard_clear()
        self.root.clipboard_append(json.dumps(payload, ensure_ascii=False, indent=2))
        self._flash = "状态 JSON 已复制到剪贴板"
        self._draw()

    def _open_log(self) -> None:
        try:
            if LOG_PATH.exists():
                os.startfile(str(LOG_PATH))  # noqa: S606
                self._flash = "已打开日志"
            else:
                self._flash = "日志文件尚未生成"
        except OSError:
            self._flash = "打开日志失败"
        self._draw()

    def run(self) -> int:
        try:
            self.root.mainloop()
        finally:
            self._backend.close()
        return 0


# --------------------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------------------
def cmd_check(cfg: dict, as_json: bool, with_metrics: bool = False) -> int:
    result = run_check(cfg)
    metrics = metrics_check(cfg) if with_metrics and result.get('ssh_ok') else None
    cached = read_state()
    history = list((cached or {}).get('history') or []) if cache_matches(cached, cfg) else []
    history.append([result["timestamp"], result["state"], result["ssh_ms"] if result["ssh_ok"] else 0])
    write_state(result, history, metrics)
    if as_json:
        payload = dict(result)
        if metrics:
            payload["metrics"] = metrics
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"{cfg.get('display_name','服务器')}  {target_text(cfg)}")
        print(f"  状态        {STATE_LABEL.get(result['state'], result['state'])}")
        tcp_label = '代理' if result.get('tcp_skipped') else '通' if result['tcp_ok'] else '不通'
        print(f"  TCP {result.get('tcp_port',cfg['port']):<6} {tcp_label:<4} {result['tcp_ms']} ms  {result.get('tcp_error','')}")
        print(f"  SSH 登录    {'成功' if result['ssh_ok'] else '失败':<4} {result['ssh_ms']} ms  {result.get('ssh_error','')}")
        print(f"  远端回显    {result.get('ssh_output','')[:80]}")
        if metrics:
            print_metrics(metrics, indent="  ")
        print(f"  时间        {result['time']}")
    if result["ssh_ok"]:
        return 0
    return 2 if result["tcp_ok"] else 1


def print_metrics(metrics: dict, indent: str = "  ") -> None:
    if not metrics or not metrics.get("ok"):
        print(f"{indent}资源        采集失败  {metrics.get('error', '') if metrics else '无数据'}")
        return
    m = metrics
    source = {"counter": "任务管理器口径 % Processor Utility", "cim-legacy": "旧计数器（只覆盖部分核心！）"}
    print(f"{indent}CPU         {m.get('cpu_percent')}%   （{cpu_topology_text(m)} · "
          f"{source.get(m.get('cpu_source'), '未知口径')}）")
    if m.get("cpu_time") is not None and m.get("cpu_time") != m.get("cpu_percent"):
        print(f"{indent}            {m.get('cpu_time')}% 为 % Processor Time（不含睿频折算）")
    print(f"{indent}内存        {m.get('mem_percent')}%   "
          f"已用 {m.get('mem_used_mb', 0) / 1024:.1f} / {m.get('mem_total_mb', 0) / 1024:.1f} GB · "
          f"可用 {m.get('mem_available_mb', 0) / 1024:.1f} GB"
          + (f" · 已提交 {m.get('mem_committed_mb', 0) / 1024:.0f} GB" if m.get("mem_committed_mb") else ""))
    print(f"{indent}运行时长    {(m.get('uptime_hours') or 0) / 24:.1f} 天")
    print(f"{indent}主机名      {m.get('host', '?')}   采样耗时 {m.get('ms', 0)} ms")


def cmd_metrics(cfg: dict, as_json: bool) -> int:
    metrics = metrics_check(cfg)
    if as_json:
        print(json.dumps(metrics, ensure_ascii=False, indent=2))
    elif metrics.get("ok"):
        print(f"{cfg.get('display_name','服务器')}  {target_text(cfg)}")
        print_metrics(metrics)
    else:
        print(f"{cfg.get('display_name','服务器')}  资源采集失败：{metrics.get('error','')}")
    return 0 if metrics.get("ok") else 1


def cmd_selftest(cfg: dict) -> int:
    print("== 自检 ==")
    failures = 0

    print(f"1) 配置      : {CONFIG_PATH} -> {target_text(cfg)}")
    ssh_exe = find_ssh_exe()
    print(f"2) ssh.exe   : {ssh_exe or '未找到'}")
    failures += 0 if ssh_exe else 1

    result = run_check(cfg, ssh_exe=ssh_exe)
    tcp_ok, tcp_ms, tcp_err = result['tcp_ok'], result['tcp_ms'], result.get('tcp_error', '')
    tcp_label = '经 SSH 代理' if result.get('tcp_skipped') else '通' if tcp_ok else '不通'
    print(f"3) TCP 探测  : {tcp_label} {tcp_ms} ms {tcp_err}")
    ok, ms, out, err = result['ssh_ok'], result['ssh_ms'], result.get('ssh_output', ''), result.get('ssh_error', '')
    print(f"4) SSH 登录  : {'成功' if ok else '失败'} {ms} ms out={out[:40]!r} err={err[:80]!r}")

    metrics = metrics_check(cfg, ssh_exe=ssh_exe) if ok else {"ok": False, "error": "登录失败，跳过资源采集"}
    if metrics.get("ok"):
        print(f"5) 资源采集  : CPU {metrics.get('cpu_percent')}%({metrics.get('cpu_source')}) · "
              f"内存 {metrics.get('mem_percent')}% 可用 {metrics.get('mem_available_mb', 0) / 1024:.1f} GB · "
              f"{cpu_topology_text(metrics)} · {metrics.get('ms')} ms")
    else:
        print(f"5) 资源采集  : 失败 {metrics.get('error', '')}")

    if IS_WINDOWS:
        ic = ensure_icons()
        print(f"6) 图标生成  : {len(ic)}/{len(STATE_RGB)} 个 -> {ICON_DIR}")
        failures += 0 if len(ic) == len(STATE_RGB) else 1
        small = user32.GetSystemMetrics(SM_CXSMICON) or 16
        handle = user32.LoadImageW(None, str(icon_path_for(STATE_OK)), IMAGE_ICON, small, small, LR_LOADFROMFILE)
        print(f"7) 图标加载  : {'OK' if handle else '失败'}")
        failures += 0 if handle else 1
        if handle:
            user32.DestroyIcon(handle)
        print(f"8) 开机自启  : {'已开启' if startup_enabled() else '未开启'} ({startup_shortcut_path()})")
        print(f"9) 启动脚本  : {APP_DIR / '启动 SSH 状态托盘.vbs'}")
    failures += int(not ok) + int(not metrics.get('ok'))
    print(f"== 自检完成：{'全部通过' if failures == 0 else f'{failures} 项异常'}；SSH 链路 {'通' if ok else '不通'} ==")
    return 0 if failures == 0 else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="SSH 连接状态监控（托盘图标 + 置顶悬浮窗）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--window", "--floating", action="store_true", dest="window",
                        help="打开悬浮窗（仪表盘，置顶可拖动）")
    parser.add_argument("--tray", action="store_true", help="以托盘图标常驻（默认）")
    parser.add_argument("--debug-window", action="store_true", help="悬浮窗保留系统标题栏（调试/辅助功能）")
    parser.add_argument('--classic-window', action='store_true', help='使用经典 Tk 面板（兼容模式）')
    parser.add_argument('--stop', action='store_true', help='关闭当前副本/配置对应的托盘与悬浮窗')
    parser.add_argument("--check", action="store_true", help="单次检测并打印结果")
    parser.add_argument("--metrics", action="store_true", help="通过 SSH 采集服务器 CPU / 内存（配 --check 一起用则附带资源行）")
    parser.add_argument("--json", action="store_true", help="配合 --check / --metrics 输出 JSON")
    parser.add_argument("--selftest", action="store_true", help="自检配置 / 图标 / 检测链路")
    parser.add_argument("--test-notify", action="store_true", help="自检托盘图标与气泡通知（8 秒后自动退出）")
    parser.add_argument("--install-startup", nargs="?", const="tray", default=None,
                        choices=["tray", "window", "both"],
                        help="开机自启：tray=托盘 / window=悬浮窗 / both=都要（默认 tray）")
    parser.add_argument("--remove-startup", action="store_true", help="关闭开机自启")
    parser.add_argument("--config", default=None, help="指定配置文件路径")
    args = parser.parse_args(argv)

    if not args.window or args.classic_window:
        enable_dpi_awareness()  # Qt 自行管理 DPI，Win32 / Tk 模式使用原有声明。

    try:
        if sys.stdout is not None:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    global _JSON_MODE
    _JSON_MODE = args.json
    configure_runtime(args.config)
    cfg = load_config()

    if args.stop:
        if IS_WINDOWS:
            for hwnd in (user32.FindWindowW(TRAY_CLASS_NAME, None),
                         find_status_window(f"{cfg['display_name']} {WINDOW_TITLE_SUFFIX}")):
                if hwnd:
                    user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
        print('已通知本副本退出')
        return 0

    if args.install_startup:
        path = install_startup(args.install_startup)
        names = {"tray": "托盘图标", "window": "悬浮窗", "both": "托盘图标 + 悬浮窗"}
        print(f"已开启开机自启（{names.get(args.install_startup, args.install_startup)}）：{path}")
        return 0
    if args.remove_startup:
        remove_startup()
        print("已关闭开机自启")
        return 0
    if args.selftest:
        return cmd_selftest(cfg)
    if args.test_notify:
        if not IS_WINDOWS:
            print("托盘通知自检仅支持 Windows", file=sys.stderr)
            return 1
        return TrayApp(cfg).run(notify_test=True)
    if args.check:
        return cmd_check(cfg, args.json, with_metrics=args.metrics)
    if args.metrics:
        return cmd_metrics(cfg, args.json)
    if args.window:
        if not single_instance(WINDOW_MUTEX_NAME):
            # 已有窗口：把它拉到前台
            if IS_WINDOWS:
                existing = find_status_window(f"{cfg.get('display_name','服务器')} {WINDOW_TITLE_SUFFIX}")
                if existing:
                    user32.ShowWindow(existing, SW_RESTORE)
                    user32.SetForegroundWindow(existing)
            return 0
        cfg = dict(cfg, floating_opacity=max(0.3, cfg['floating_opacity']),
                   hover_opacity=max(0.3, cfg['hover_opacity']))
        return StatusWindow(cfg, debug_window=args.debug_window).run()

    if not IS_WINDOWS:
        print("托盘模式仅支持 Windows；请使用 --check 或 --window。", file=sys.stderr)
        return 1
    return TrayApp(cfg).run()


if __name__ == "__main__":
    sys.exit(main())
