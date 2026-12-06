"""Read Codex, OpenCode Go, and DeepSeek account limits without model requests."""

from __future__ import annotations

import ctypes
import json
import os
import queue
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from account_transport import urlopen, codex_environment
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path


APP_DIR = Path(os.getenv("LOCALAPPDATA", Path.home())) / "QuotaGlass"
CONFIG_FILE = APP_DIR / "config.json"
GO_USAGE_URL = "https://opencode.ai/zen/go/v1/usage"
DEEPSEEK_BALANCE_URL = "https://api.deepseek.com/user/balance"
_CONFIG_LOCK = threading.Lock()


def reset_text(moment: datetime | None) -> str:
    if moment is None:
        return "重置时间未知"
    local = moment.astimezone()
    today = datetime.now().astimezone().date()
    diff = (local.date() - today).days
    day = "今天" if diff == 0 else "明天" if diff == 1 else local.strftime("%m/%d")
    return f"{day} {local:%H:%M} 重置"


def ensure_dashboard_config() -> Path:
    """Switch monitor.CONFIG_FILE to dashboard.json while migrating encrypted credentials."""
    global CONFIG_FILE
    legacy = load_config() if CONFIG_FILE.name == "config.json" else {}
    CONFIG_FILE = APP_DIR / "dashboard.json"
    if not CONFIG_FILE.exists():
        initial = dict(legacy)
        initial.update(width=470, height=870)
        save_config(initial)
    return CONFIG_FILE


@dataclass(frozen=True)
class Meter:
    label: str
    used: float
    resets_at: datetime | None
    limited: bool = False
    window_mins: int | None = None

    @property
    def remaining(self) -> float:
        return max(0.0, 100.0 - self.used)


def _format_eta(seconds: float) -> str:
    if seconds < 3600:
        return f"{max(1, round(seconds / 60))}m"
    if seconds < 86400:
        return f"{seconds / 3600:.1f}h"
    return f"{seconds / 86400:.1f}天"


def meter_pace(meter: Meter, now: datetime | None = None) -> dict | None:
    """Compare quota burn percentage against elapsed window time to warn early."""
    if meter.limited or meter.remaining <= 0:
        return {'level': 'danger', 'label': '已达上限', 'detail': '当前窗口额度已用尽'}
    if not meter.window_mins or meter.window_mins <= 0 or meter.resets_at is None:
        return None
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    reset_utc = meter.resets_at.astimezone(timezone.utc)
    window_sec = float(meter.window_mins) * 60.0
    rem_sec = (reset_utc - current).total_seconds()
    elapsed_sec = window_sec - rem_sec
    if not (0 < rem_sec < window_sec):
        return None
    if elapsed_sec < max(600.0, window_sec * 0.05) or meter.used < 15.0:
        return None
    time_pct = (elapsed_sec / window_sec) * 100.0
    ratio = meter.used / time_pct
    rate_per_sec = meter.used / elapsed_sec
    eta_sec = meter.remaining / rate_per_sec if rate_per_sec > 0 else float('inf')
    if ratio >= 1.35 and eta_sec < rem_sec:
        eta = _format_eta(eta_sec)
        level = 'danger' if (ratio >= 1.8 or meter.remaining < 25.0) else 'warn'
        return {
            'level': level,
            'label': f'偏快 · 约{eta}',
            'ratio': round(ratio, 2),
            'time_pct': round(time_pct, 1),
            'detail': f'已过 {time_pct:.0f}% 时间，消耗 {meter.used:.0f}% 额度 · 按当前节奏约 {eta} 后耗尽',
        }
    return {
        'level': 'ok',
        'label': '',
        'ratio': round(ratio, 2),
        'time_pct': round(time_pct, 1),
        'detail': f'已过 {time_pct:.0f}% 时间，消耗 {meter.used:.0f}% 额度 · 节奏正常',
    }


@dataclass(frozen=True)
class Limits:
    meters: tuple[Meter, ...]
    source: str
    checked_at: datetime


@dataclass(frozen=True)
class CurrencyBalance:
    currency: str
    total: Decimal
    granted: Decimal
    topped_up: Decimal


@dataclass(frozen=True)
class DeepSeekBalance:
    is_available: bool
    balances: tuple[CurrencyBalance, ...]
    checked_at: datetime


def _parse_time(value) -> datetime | None:
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, timezone.utc)
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def _percent(value) -> float:
    try:
        return max(0.0, min(100.0, float(value)))
    except (TypeError, ValueError):
        raise ValueError("额度响应缺少有效百分比") from None


def _duration_label(minutes) -> str:
    if isinstance(minutes, (int, float)):
        if minutes % 10080 == 0:
            return f"{int(minutes // 10080)} 周"
        if minutes % 1440 == 0:
            return f"{int(minutes // 1440)} 天"
        if minutes % 60 == 0:
            return f"{int(minutes // 60)} 小时"
        return f"{int(minutes)} 分钟"
    return "额度"


def parse_codex(payload: dict) -> Limits:
    by_id = payload.get("rateLimitsByLimitId") or {}
    item = by_id.get("codex") or payload.get("rateLimits")
    if not isinstance(item, dict) and by_id:
        item = next(iter(by_id.values()))
    if not isinstance(item, dict):
        raise ValueError("Codex 未返回订阅额度；请检查登录状态")
    meters = []
    for name in ("primary", "secondary"):
        window = item.get(name)
        if isinstance(window, dict) and window.get("usedPercent") is not None:
            used = _percent(window["usedPercent"])
            raw_mins = window.get("windowDurationMins")
            win_mins = int(raw_mins) if isinstance(raw_mins, (int, float)) and raw_mins > 0 else None
            meters.append(Meter(
                _duration_label(raw_mins),
                used,
                _parse_time(window.get("resetsAt")),
                used >= 100 or bool(item.get("rateLimitReachedType")),
                win_mins,
            ))
    if not meters:
        raise ValueError("Codex 当前没有可显示的额度窗口")
    return Limits(tuple(meters), "Codex 本地登录", datetime.now(timezone.utc))


def parse_opencode(payload: dict) -> Limits:
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        raise ValueError("OpenCode Go 返回了未知数据格式")
    labels = (("rolling", "5 小时", 300), ("weekly", "每周", 10080), ("monthly", "每月", 43200))
    meters = []
    for key, label, win_mins in labels:
        window = usage.get(key)
        if not isinstance(window, dict):
            continue
        used = _percent(window.get("percent"))
        meters.append(Meter(
            label,
            used,
            _parse_time(window.get("resetsAt")),
            window.get("status") == "rate-limited" or used >= 100,
            win_mins,
        ))
    if not meters:
        raise ValueError("OpenCode Go 未返回额度窗口")
    return Limits(tuple(meters), "OpenCode Go 官方接口", datetime.now(timezone.utc))


def _money(value: object) -> Decimal:
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError("DeepSeek 返回了无效金额") from None
    if not amount.is_finite() or amount < 0:
        raise ValueError("DeepSeek 返回了无效金额")
    return amount


def parse_deepseek_balance(payload: dict) -> DeepSeekBalance:
    infos = payload.get("balance_infos")
    if not isinstance(infos, list) or not infos or not isinstance(payload.get("is_available"), bool):
        raise ValueError("DeepSeek 返回了未知余额格式")
    balances = []
    for item in infos:
        if not isinstance(item, dict) or item.get("currency") not in ("CNY", "USD"):
            raise ValueError("DeepSeek 返回了未知币种")
        balances.append(CurrencyBalance(
            item["currency"],
            _money(item.get("total_balance")),
            _money(item.get("granted_balance")),
            _money(item.get("topped_up_balance")),
        ))
    return DeepSeekBalance(payload["is_available"], tuple(balances), datetime.now(timezone.utc))


def find_codex() -> str | None:
    # Windows which() prepends the process cwd. When launched by the Codex
    # desktop app, that cwd contains its GUI codex.exe, not the stdio CLI.
    base = Path(os.getenv("LOCALAPPDATA", "")) / "OpenAI" / "Codex" / "bin"
    if base.is_absolute() and base.exists():
        candidates = [p for p in base.glob("*/codex.exe") if p.is_file()]
        if candidates:
            return str(max(candidates, key=lambda path: path.stat().st_mtime))
    if os.name == 'nt':
        # Search explicit absolute PATH entries, never implicit cwd or '.'.
        for folder in os.get_exec_path():
            directory = Path(folder.strip('"'))
            if not directory.is_absolute():
                continue
            for name in ('codex.exe', 'codex.cmd', 'codex.bat'):
                candidate = directory / name
                if candidate.is_file():
                    return str(candidate)
        return None
    found = shutil.which('codex')
    if found:
        return found
    return None


def read_codex(timeout: float = 15) -> Limits:
    try:
        return _read_codex(timeout)
    except Exception as error:
        import traceback
        from app_diagnostics import record
        frames=traceback.extract_tb(error.__traceback__)
        record('codex_read_failed',kind=type(error).__name__,
               stage='>'.join(f'{Path(f.filename).name}:{f.lineno}' for f in frames[-3:]))
        raise


def _read_codex(timeout: float = 15) -> Limits:
    executable = find_codex()
    if not executable:
        raise RuntimeError("未找到 Codex，请先安装并登录 Codex 桌面版或 CLI")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.Popen(
        [executable, "app-server", "--stdio"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        creationflags=flags,
        env=codex_environment(),
    )
    messages: queue.Queue[dict] = queue.Queue()

    def collect() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            try:
                message = json.loads(line)
                if isinstance(message, dict):
                    messages.put(message)
            except json.JSONDecodeError:
                continue

    threading.Thread(target=collect, daemon=True).start()
    deadline = time.monotonic() + timeout

    def send(message: dict) -> None:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
        proc.stdin.flush()

    def response(request_id: int) -> dict:
        while time.monotonic() < deadline:
            try:
                message = messages.get(timeout=min(0.25, max(0.01, deadline - time.monotonic())))
            except queue.Empty:
                if proc.poll() is not None:
                    break
                continue
            if message.get("id") == request_id:
                if "error" in message:
                    raise RuntimeError(str(message["error"].get("message", "Codex 查询失败")))
                return message.get("result") or {}
        raise TimeoutError("Codex 额度读取超时")

    try:
        send({"method": "initialize", "id": 1, "params": {
            "clientInfo": {"name": "quota_glass", "title": "Quota Glass", "version": "1.0.0"},
        }})
        response(1)
        send({"method": "initialized", "params": {}})
        send({"method": "account/rateLimits/read", "id": 2})
        return parse_codex(response(2))
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            proc.kill()


class DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]


def _blob(data: bytes) -> tuple[DATA_BLOB, object]:
    buffer = ctypes.create_string_buffer(data)
    return DATA_BLOB(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte))), buffer


def _dpapi(data: bytes, encrypt: bool) -> bytes:
    if os.name != "nt":
        raise RuntimeError("密钥加密仅支持 Windows")
    source, source_buffer = _blob(data)
    result = DATA_BLOB()
    crypt = ctypes.windll.crypt32.CryptProtectData if encrypt else ctypes.windll.crypt32.CryptUnprotectData
    flags = 0x1  # CRYPTPROTECT_UI_FORBIDDEN
    if encrypt:
        ok = crypt(ctypes.byref(source), "Quota Glass", None, None, None, flags, ctypes.byref(result))
    else:
        ok = crypt(ctypes.byref(source), None, None, None, None, flags, ctypes.byref(result))
    _ = source_buffer
    if not ok:
        raise ctypes.WinError()
    try:
        return ctypes.string_at(result.pbData, result.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(result.pbData)


def load_config() -> dict:
    try:
        data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_config(data: dict) -> None:
    with _CONFIG_LOCK:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        temporary = CONFIG_FILE.with_name(f"{CONFIG_FILE.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            temporary.replace(CONFIG_FILE)
        finally:
            try:
                if temporary.exists():
                    temporary.unlink()
            except OSError:
                pass


def save_go_key(key: str) -> None:
    import base64
    data = load_config()
    data["go_key"] = base64.b64encode(_dpapi(key.strip().encode(), True)).decode() if key.strip() else ""
    save_config(data)


def save_deepseek_key(key: str) -> None:
    import base64
    data = load_config()
    data["deepseek_key"] = base64.b64encode(_dpapi(key.strip().encode(), True)).decode() if key.strip() else ""
    save_config(data)


def save_console_key(key: str) -> None:
    import base64
    data = load_config()
    data["console_key"] = base64.b64encode(_dpapi(key.strip().encode(), True)).decode() if key.strip() else ""
    save_config(data)


def load_go_key() -> str:
    import base64
    env_key = os.getenv("OPENCODE_GO_API_KEY") or os.getenv("OPENCODE_API_KEY")
    if env_key:
        return env_key.strip()
    saved = load_config().get("go_key")
    if saved:
        try:
            return _dpapi(base64.b64decode(saved), False).decode()
        except (ValueError, OSError, UnicodeDecodeError):
            pass
    auth = Path.home() / ".local" / "share" / "opencode" / "auth.json"
    if auth.exists():
        try:
            data = json.loads(auth.read_text(encoding="utf-8"))
            for provider in ("opencode-go", "opencode"):
                item = data.get(provider)
                if isinstance(item, dict):
                    key = item.get("key") or item.get("apiKey")
                    if isinstance(key, str) and key:
                        return key
        except (OSError, json.JSONDecodeError):
            pass
    return ""


def load_deepseek_key() -> str:
    import base64
    env_key = os.getenv("DEEPSEEK_API_KEY")
    if env_key:
        return env_key.strip()
    saved = load_config().get("deepseek_key")
    if saved:
        try:
            return _dpapi(base64.b64decode(saved), False).decode()
        except (ValueError, OSError, UnicodeDecodeError):
            pass
    return ""


def load_console_key() -> str:
    import base64
    env_key = os.getenv("OPENCODE_CONSOLE_SERVICE_KEY")
    if env_key:
        return env_key.strip()
    saved = load_config().get("console_key")
    if saved:
        try:
            return _dpapi(base64.b64decode(saved), False).decode()
        except (ValueError, OSError, UnicodeDecodeError):
            pass
    return ""


def read_opencode(timeout: float = 12) -> Limits:
    key = load_go_key()
    if not key:
        raise RuntimeError("未找到 OpenCode Go 密钥；点击设置添加")
    request = urllib.request.Request(
        GO_USAGE_URL,
        headers={"Authorization": f"Bearer {key}", "Accept": "application/json", "User-Agent": "QuotaGlass/1.0"},
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as error:
        if error.code == 401:
            raise RuntimeError("Go 密钥无效或已过期") from None
        if error.code == 403:
            raise RuntimeError("该密钥没有 OpenCode Go 订阅") from None
        raise RuntimeError(f"OpenCode 接口返回 HTTP {error.code}") from None
    except urllib.error.URLError as error:
        raise RuntimeError("无法连接 OpenCode，请检查网络或代理") from error
    return parse_opencode(payload)


def read_deepseek_balance(timeout: float = 12) -> DeepSeekBalance:
    key = load_deepseek_key()
    if not key:
        raise RuntimeError("未找到 DeepSeek API Key；点击设置添加")
    request = urllib.request.Request(
        DEEPSEEK_BALANCE_URL,
        headers={"Authorization": f"Bearer {key}", "Accept": "application/json", "User-Agent": "QuotaGlass/1.0"},
    )
    try:
        with urlopen(request, timeout=timeout, direct=True) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as error:
        if error.code in (401, 403):
            raise RuntimeError("DeepSeek API Key 无效或无权查询余额") from None
        raise RuntimeError(f"DeepSeek 接口返回 HTTP {error.code}") from None
    except urllib.error.URLError as error:
        raise RuntimeError("无法直连 DeepSeek，请检查本机网络或 DNS") from error
    except json.JSONDecodeError:
        raise RuntimeError("DeepSeek 返回了无法解析的数据") from None
    return parse_deepseek_balance(payload)
