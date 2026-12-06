"""Pure-Python headless collector backend behind the private JSON pipe.

No PySide6/Qt runtime is imported here. Account secrets remain DPAPI-encrypted
on disk and never cross the pipe into the WebView2 process.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime
import math
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable

import monitor
from antigravity_quota import read_antigravity_quota
from heatmap_cache import HeatmapStore
from model_identity import model_key, model_name
from refresh_tasks import RefreshTasks
from server_occupancy import classify_occupancy
from token_stats import SOURCE_NAMES, TokenStatsReader
from ui_theme import STATUS_COLORS, quota_health
from user_data import prepare_ssh_data

FOREGROUND_REFRESH_S = 30.0
BACKGROUND_REFRESH_S = 300.0
ANTIGRAVITY_FOREGROUND_S = 300.0
ANTIGRAVITY_BACKGROUND_S = 900.0
REFRESHABLE_SOURCES = frozenset({'codex', 'opencode', 'deepseek', 'antigravity_quota', 'tokens'})
HEALTH_SOURCES = (
    ('tokens', '本机 Tokens'),
    ('codex', 'GPT / Codex'),
    ('opencode', 'OpenCode Go'),
    ('antigravity_quota', '反重力额度'),
    ('deepseek', 'DeepSeek API'),
)
SSH_EDIT_FIELDS = (
    'display_name',
    'ssh_alias',
    'host',
    'port',
    'user',
    'identity_file',
    'interval_seconds',
    'metrics_interval_seconds',
    'my_keywords',
)


def _finite_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def history_for_display(history: Any) -> list[dict[str, Any]]:
    """Keep actual sample times; represent failed samples as None gaps."""
    if not isinstance(history, list):
        return []
    output: list[dict[str, Any]] = []
    for item in history[-20:]:
        if not isinstance(item, (list, tuple)) or len(item) != 3:
            continue
        timestamp, state, value = item
        if not _finite_number(timestamp):
            continue
        valid = _finite_number(value) and value >= 0 and (state == 'ok' or (state == 'degraded' and value > 0))
        output.append({'time': timestamp, 'ms': round(value, 1) if valid else None})
    return output


def display_models(rows: Any) -> list[dict[str, Any]]:
    return [
        {
            'name': model_name(name),
            'key': model_key(name),
            'original_name': name,
            'source': source,
            'tokens': amount,
        }
        for name, source, amount in rows
    ]


def _short_tokens(value: int) -> str:
    return f'{value / 1_000_000:.2f}M' if value >= 1_000_000 else f'{value:,}'


def _safe_ssh_connect_cmd(cfg: dict[str, Any], host: Any, port: Any) -> str:
    """Return a display-only `ssh ...` command without private key paths or secrets."""
    alias = str(cfg.get('ssh_alias') or '').strip()
    if alias:
        return f'ssh {alias}'
    host_str = str(host or '').strip()
    if not host_str:
        return ''
    user = str(cfg.get('user') or '').strip()
    target = f'{user}@{host_str}' if user else host_str
    try:
        port_num = int(port) if _finite_number(port) else int(str(port).strip() or 22)
    except (TypeError, ValueError):
        port_num = 22
    if port_num != 22 and 1 <= port_num <= 65535:
        return f'ssh {target} -p {port_num}'
    return f'ssh {target}'


def _collect_token_source_issues(tokens: Any) -> list[str]:
    """Collect non-empty read errors from local token sub-sources."""
    if tokens is None:
        return []
    issues: list[str] = []
    for attr, label in (
        ('codex_error', 'Codex'),
        ('opencode_error', 'OpenCode / ZCode'),
        ('harness_error', 'DeepSeek Harness'),
        ('workbuddy_error', 'WorkBuddy'),
        ('antigravity_error', '反重力'),
    ):
        err = str(getattr(tokens, attr, '') or '').strip()
        if err:
            issues.append(f'{label}：{err}')
    return issues


def _ssh_health(state_text: str) -> str:
    if '异常' in state_text or '过期' in state_text:
        return 'warn'
    if '连接正常' in state_text or ('正常' in state_text and '异常' not in state_text):
        return 'ok'
    if any(word in state_text for word in ('检测', '未知')):
        return 'unknown'
    return 'danger'


def _format_ssh_row(profile: Any) -> dict[str, Any]:
    cfg, source = profile.cfg, profile.api
    result = source.read_state()
    if not source.cache_matches(result, cfg):
        result = None
    r = result or {}
    history = history_for_display(r.get('history'))
    history_metric = '会话响应' if r.get('history_metric') == 'session_response' else 'SSH 登录'
    login_ms = r.get('login_ms')
    if not _finite_number(login_ms) or login_ms < 0:
        login_ms = None
    recent_login = {
        'ok': r.get('login_ok') if type(r.get('login_ok')) is bool else None,
        'ms': round(login_ms, 1) if login_ms is not None else None,
        'time': str(r.get('login_time') or '')[:32],
    }
    expired = bool(result and time.time() - r['timestamp'] > cfg['interval_seconds'] + cfg['ssh_timeout_seconds'] + 5)
    persistent = r.get('history_metric') == 'session_response'
    good = bool(r.get('ssh_ok') if persistent else r.get('state') == 'ok') and not expired
    warning = good and persistent and r.get('login_ok') is False
    title = (
        '会话正常 · 登录异常'
        if warning
        else '连接正常'
        if good
        else '状态已过期'
        if expired
        else source.STATE_LABEL.get(r.get('state'), '正在检测…')
    )
    metrics = r.get('metrics')
    valid = (
        bool(good and cfg['metrics_enabled'] and source.valid_metrics(metrics) and not source.metrics_expired(metrics, cfg))
        if metrics
        else False
    )
    response = r.get('session_response_ms') if persistent else r.get('ssh_ms')
    kind = '会话' if persistent else '登录'
    tcp = (
        'TCP 代理'
        if r.get('tcp_skipped')
        else f"TCP {r.get('tcp_ms', 0):g} ms"
        if good and r.get('tcp_ok')
        else 'TCP —'
    )
    latency = f'{tcp} · {kind} {response:g} ms' if good and response is not None else f'{tcp} · {kind} —'
    if valid:
        cpu = f"CPU {metrics['cpu_percent']:.0f}%"
        memory = f"内存 {metrics['mem_percent']:.0f}%"
        available_gb: float | None = round(float(metrics['mem_available_mb']) / 1024.0, 1)
        available = f"可用 {available_gb:.1f} GB"
    else:
        cpu = 'CPU —'
        memory = '内存 —'
        available_gb = None
        available = (
            '资源已关闭'
            if not cfg['metrics_enabled']
            else '连接中断，采集暂停'
            if r and not good
            else '数据过期 / 等待采样'
        )
    topology = f" · {source.cpu_topology_text(metrics)}" if valid else ''
    host = r.get('tcp_host') or cfg.get('host')
    port = r.get('tcp_port') or cfg['port']
    if host:
        host_fmt = f'[{host}]' if ':' in host and not host.startswith('[') else host
        endpoint = f'{host_fmt}:{port}'
    else:
        endpoint = source.target_text(cfg)
    target = endpoint + topology
    connect_cmd = _safe_ssh_connect_cmd(cfg, host, port)
    stamp = str(r.get('time', ''))[-8:] or '—'
    updated = f'更新 {stamp}'
    occupancy = classify_occupancy(
        metrics if valid else None,
        cpu_percent=metrics.get('cpu_percent') if valid else None,
        extra_keywords=str(cfg.get('my_keywords') or ''),
    )
    return {
        'id': profile.id,
        'name': cfg['display_name'],
        'state': title,
        'latency': latency,
        'cpu': cpu,
        'memory': memory,
        'available': available,
        'available_gb': available_gb,
        'target': target,
        'connect_cmd': connect_cmd,
        'updated': updated,
        'updated_ts': float(r['timestamp']) if _finite_number(r.get('timestamp')) else None,
        'health': _ssh_health(title),
        'history': history,
        'history_metric': history_metric,
        'login': recent_login,
        'occupancy': occupancy,
    }


def _user_only_security_attributes():
    """Return Windows SECURITY_ATTRIBUTES granting GENERIC_ALL only to current user."""
    import win32api
    import win32con
    import win32security

    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        user_sid = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
    finally:
        win32api.CloseHandle(token)
    dacl = win32security.ACL()
    dacl.AddAccessAllowedAce(win32security.ACL_REVISION, win32con.GENERIC_ALL, user_sid)
    sd = win32security.SECURITY_DESCRIPTOR()
    sd.SetSecurityDescriptorDacl(1, dacl, 0)
    sa = win32security.SECURITY_ATTRIBUTES()
    sa.SECURITY_DESCRIPTOR = sd
    sa.bInheritHandle = False
    return sa


def _pipe_io_wait(handle, ov, timeout_s: float) -> int:
    import pywintypes
    import win32event
    import win32file

    ms = max(1, int(timeout_s * 1000))
    rc = win32event.WaitForSingleObject(ov.hEvent, ms)
    if rc != win32event.WAIT_OBJECT_0:
        try:
            win32file.CancelIoEx(handle, ov)
        except (AttributeError, pywintypes.error):
            try:
                win32file.CancelIo(handle)
            except pywintypes.error:
                pass
        win32event.WaitForSingleObject(ov.hEvent, 100)
        raise TimeoutError('named pipe I/O timed out')
    return win32file.GetOverlappedResult(handle, ov, False)


def _pipe_read_timeout(handle, size: int, timeout_s: float) -> bytes:
    import pywintypes
    import win32api
    import win32event
    import win32file
    import winerror

    ov = pywintypes.OVERLAPPED()
    ov.hEvent = win32event.CreateEvent(None, True, False, None)
    try:
        buf = win32file.AllocateReadBuffer(size)
        try:
            hr, data = win32file.ReadFile(handle, buf, ov)
        except pywintypes.error as exc:
            if exc.winerror != winerror.ERROR_IO_PENDING:
                raise
            hr, data = winerror.ERROR_IO_PENDING, buf
        if hr == winerror.ERROR_IO_PENDING:
            n = _pipe_io_wait(handle, ov, timeout_s)
            return bytes(buf[:n])
        return bytes(data)
    finally:
        win32api.CloseHandle(ov.hEvent)


def _pipe_write_timeout(handle, payload: bytes, timeout_s: float) -> None:
    import pywintypes
    import win32api
    import win32event
    import win32file
    import winerror

    ov = pywintypes.OVERLAPPED()
    ov.hEvent = win32event.CreateEvent(None, True, False, None)
    try:
        try:
            hr, _ = win32file.WriteFile(handle, payload, ov)
        except pywintypes.error as exc:
            if exc.winerror != winerror.ERROR_IO_PENDING:
                raise
            hr = winerror.ERROR_IO_PENDING
        if hr == winerror.ERROR_IO_PENDING:
            _pipe_io_wait(handle, ov, timeout_s)
    finally:
        win32api.CloseHandle(ov.hEvent)


def send_pipe_command(command: str, socket_name: str, timeout: float = 1.5) -> bool:
    """Send 'show' or 'quit' to the Windows named pipe with strict overlapped I/O deadlines."""
    if os.name != 'nt':
        return False
    import pywintypes
    import win32file
    import win32pipe

    pipe_name = r'\\.\pipe\\' + socket_name
    deadline = time.monotonic() + timeout
    handle = None
    while time.monotonic() < deadline:
        try:
            handle = win32file.CreateFile(
                pipe_name,
                win32file.GENERIC_READ | win32file.GENERIC_WRITE,
                0,
                None,
                win32file.OPEN_EXISTING,
                win32file.FILE_FLAG_OVERLAPPED,
                None,
            )
            break
        except pywintypes.error as exc:
            if exc.winerror == 231:  # ERROR_PIPE_BUSY
                remaining_ms = max(50, int((deadline - time.monotonic()) * 1000))
                try:
                    win32pipe.WaitNamedPipe(pipe_name, min(250, remaining_ms))
                except pywintypes.error:
                    time.sleep(0.05)
                continue
            return False
    if handle is None:
        return False
    try:
        rem = deadline - time.monotonic()
        if rem <= 0:
            return False
        _pipe_write_timeout(handle, (command + '\n').encode('ascii'), rem)
        rem = deadline - time.monotonic()
        if rem <= 0:
            return False
        data = _pipe_read_timeout(handle, 16, rem)
        return data in (b'ok', b'ok\n')
    except (pywintypes.error, TimeoutError, OSError):
        return False
    finally:
        try:
            win32file.CloseHandle(handle)
        except pywintypes.error:
            pass


class SingleInstancePipe:
    """Windows named mutex + per-user named pipe server for single-instance IPC."""

    def __init__(self, socket_name: str, mutex_name: str | None = None):
        self.socket_name = socket_name
        self.mutex_name = mutex_name or f'Local\\{socket_name}-mutex'
        self._mutex = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._pipe_name = r'\\.\pipe\\' + socket_name

    def acquire(self) -> bool:
        if os.name != 'nt':
            return True
        import win32api
        import win32event
        import winerror

        handle = win32event.CreateMutex(None, False, self.mutex_name)
        if win32api.GetLastError() == winerror.ERROR_ALREADY_EXISTS:
            win32api.CloseHandle(handle)
            send_pipe_command('show', self.socket_name, timeout=1.5)
            return False
        self._mutex = handle
        return True

    def start(self, on_command: Callable[[str], None]) -> None:
        if os.name != 'nt':
            return
        self._thread = threading.Thread(target=self._serve, args=(on_command,), name='instance-pipe', daemon=True)
        self._thread.start()

    def _serve(self, on_command: Callable[[str], None]) -> None:
        import pywintypes
        import win32api
        import win32event
        import win32file
        import win32pipe
        import winerror

        sa = _user_only_security_attributes()
        while not self._stop.is_set():
            pipe = None
            conn_ov = None
            try:
                pipe = win32pipe.CreateNamedPipe(
                    self._pipe_name,
                    win32pipe.PIPE_ACCESS_DUPLEX | win32file.FILE_FLAG_OVERLAPPED,
                    win32pipe.PIPE_TYPE_BYTE | win32pipe.PIPE_READMODE_BYTE | win32pipe.PIPE_WAIT,
                    4,
                    512,
                    512,
                    0,
                    sa,
                )
                conn_ov = pywintypes.OVERLAPPED()
                conn_ov.hEvent = win32event.CreateEvent(None, True, False, None)
                connected = False
                try:
                    hr = win32pipe.ConnectNamedPipe(pipe, conn_ov)
                    if hr == 0 or hr == winerror.ERROR_PIPE_CONNECTED:
                        connected = True
                except pywintypes.error as exc:
                    if exc.winerror == winerror.ERROR_PIPE_CONNECTED:
                        connected = True
                    elif exc.winerror != winerror.ERROR_IO_PENDING:
                        raise
                while not connected and not self._stop.is_set():
                    rc = win32event.WaitForSingleObject(conn_ov.hEvent, 200)
                    if rc == win32event.WAIT_OBJECT_0:
                        win32file.GetOverlappedResult(pipe, conn_ov, False)
                        connected = True
                        break
                if self._stop.is_set() or not connected:
                    try:
                        win32file.CancelIoEx(pipe, conn_ov)
                    except (AttributeError, pywintypes.error):
                        pass
                    break
                raw = _pipe_read_timeout(pipe, 64, 1.0)
                line = raw.split(b'\n', 1)[0] if b'\n' in raw else raw
                if line in (b'show', b'quit') and len(raw) <= 64:
                    _pipe_write_timeout(pipe, b'ok\n', 1.0)
                    cmd = line.decode('ascii')
                    try:
                        on_command(cmd)
                    except Exception:
                        pass
                else:
                    try:
                        _pipe_write_timeout(pipe, b'error\n', 1.0)
                    except (pywintypes.error, TimeoutError):
                        pass
                try:
                    win32pipe.DisconnectNamedPipe(pipe)
                except pywintypes.error:
                    pass
            except (pywintypes.error, TimeoutError):
                if self._stop.is_set():
                    break
                time.sleep(0.05)
            finally:
                if conn_ov is not None and conn_ov.hEvent:
                    try:
                        win32api.CloseHandle(conn_ov.hEvent)
                    except pywintypes.error:
                        pass
                if pipe is not None:
                    try:
                        win32file.CloseHandle(pipe)
                    except pywintypes.error:
                        pass

    def close(self) -> None:
        self._stop.set()
        if os.name == 'nt':
            import pywintypes
            import win32api
            import win32file

            # Poke the pipe as a backup wakeup if a client is connecting, then join the server thread.
            try:
                poke = win32file.CreateFile(
                    self._pipe_name,
                    win32file.GENERIC_READ | win32file.GENERIC_WRITE,
                    0,
                    None,
                    win32file.OPEN_EXISTING,
                    win32file.FILE_FLAG_OVERLAPPED,
                    None,
                )
                win32file.CloseHandle(poke)
            except pywintypes.error:
                pass
            if self._thread is not None and self._thread.is_alive() and self._thread is not threading.current_thread():
                self._thread.join(timeout=1.5)
            if self._mutex is not None:
                try:
                    win32api.CloseHandle(self._mutex)
                except pywintypes.error:
                    pass
                self._mutex = None


class HeadlessService:
    """Pure-Python collector coordinator for WebView2 without PySide6."""

    def __init__(
        self,
        *,
        start_collectors: bool = True,
        ssh_directory: Path | None = None,
        on_event: Callable[[Any], None] | None = None,
        readers: dict[str, Callable[[], Any]] | None = None,
        configure_config: bool = True,
        token_reader: TokenStatsReader | None = None,
        preview: bool = False,
    ):
        self._preview = bool(preview)
        if configure_config and not self._preview:
            monitor.ensure_dashboard_config()
        self._lock = threading.RLock()
        self._on_event = on_event
        self._quitting = False
        self._background_polling = False
        self._notifications_enabled = True
        self._refreshing = False
        self._last_refresh: datetime | None = None
        self._attempted_sources: set[str] = set()
        self._last_success_times: dict[str, datetime] = {}
        self.results: dict[str, Any] = {'codex': None, 'opencode': None, 'deepseek': None, 'tokens': None, 'antigravity_quota': None, 'heatmap': None}
        self.errors: dict[str, str] = {'codex': '', 'opencode': '', 'deepseek': '', 'tokens': '', 'antigravity_quota': '', 'heatmap': ''}
        self._antigravity_last_attempt = 0.0
        self._low_quota_notified: set[tuple[str, str, str]] = set()
        self._low_quota_active: set[tuple[str, str]] = set()
        self.token_reader = token_reader or TokenStatsReader()
        self._heatmap_store = (
            HeatmapStore(reader_factory=lambda: self.token_reader, read_only=self._preview)
            if (readers is None and (configure_config or self._preview))
            else None
        )
        if readers is not None:
            self._readers = readers
        elif self._preview:
            # Preview mode is strictly local/read-only: no external API calls or disk mutations.
            self._readers = {
                'tokens': self.token_reader.read,
                'heatmap': self._heatmap_store.read,
            }
        else:
            self._readers = {
                'codex': monitor.read_codex,
                'opencode': monitor.read_opencode,
                'deepseek': monitor.read_deepseek_balance,
                'tokens': self.token_reader.read,
                'antigravity_quota': read_antigravity_quota,
                'heatmap': self._heatmap_store.read,
            }
        self._refresh_tasks = RefreshTasks(self._on_result, self._on_source_done)
        self._stop = threading.Event()
        self._cadence_changed = threading.Event()
        self._profiles = None
        self._ssh_api = None
        self._init_ssh(ssh_directory, start_collectors)
        self._scheduler: threading.Thread | None = None
        if start_collectors:
            self._scheduler = threading.Thread(target=self._schedule_loop, name='headless-scheduler', daemon=True)
            self._scheduler.start()
            self.refresh()

    def _init_ssh(self, ssh_directory: Path | None, start_collectors: bool) -> None:
        if ssh_directory is None:
            return
        import ssh_status_tray as api
        from collector import Collector
        from server_profiles import ServerProfiles

        api.APP_DIR = Path(ssh_directory)
        api.configure_runtime(str(api.APP_DIR / 'config.json'))
        cfg = api.load_config()
        primary = Collector(api, cfg)
        self._profiles = ServerProfiles(api, cfg, primary, start_collectors=start_collectors)
        if start_collectors:
            primary.start_workers()
        self._ssh_api = api

    def _emit_event(self, payload: Any) -> None:
        if self._on_event and not self._quitting:
            try:
                self._on_event(payload)
            except Exception:
                pass

    def _schedule_loop(self) -> None:
        while not self._stop.is_set():
            interval = BACKGROUND_REFRESH_S if self._background_polling else FOREGROUND_REFRESH_S
            deadline = time.monotonic() + interval
            while not self._stop.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                if self._cadence_changed.wait(timeout=min(1.0, remaining)):
                    self._cadence_changed.clear()
                    break
                self.drain_balloons()
            if not self._stop.is_set() and time.monotonic() >= deadline:
                self.refresh(force=False)

    def drain_balloons(self) -> None:
        """Forward SSH Collector disconnect/recovery alerts to the tray icon."""
        if not self._profiles:
            return
        for profile in list(self._profiles.profiles):
            balloon = getattr(profile.backend, '_balloon_queue', None)
            if balloon:
                profile.backend._balloon_queue = None
                if self._notifications_enabled:
                    title, body, icon_kind = balloon
                    level = 'error' if icon_kind == 2 else 'info'
                    self._emit_event({'type': 'balloon', 'title': str(title), 'body': str(body), 'level': level})

    def _check_low_quota_alerts(self, source: str, data: Any) -> None:
        if not self._notifications_enabled or data is None or source not in ('codex', 'opencode', 'antigravity_quota'):
            return
        label_map = {'codex': 'GPT / Codex', 'opencode': 'OpenCode Go', 'antigravity_quota': '反重力'}
        events: list[dict[str, str]] = []
        current_keys: set[tuple[str, str, str]] = set()
        current_labels: set[tuple[str, str]] = set()
        with self._lock:
            meters = getattr(data, 'meters', ())
            for meter in meters:
                reset_key = meter.resets_at.isoformat() if meter.resets_at else 'none'
                alert_key = (source, meter.label, reset_key)
                active_key = (source, meter.label)
                current_keys.add(alert_key)
                current_labels.add(active_key)
                if meter.limited or meter.remaining < 20:
                    self._low_quota_active.add(active_key)
                    if alert_key not in self._low_quota_notified:
                        self._low_quota_notified.add(alert_key)
                        status = '已触发限流' if meter.limited else f'仅剩 {meter.remaining:.0f}%'
                        events.append({
                            'type': 'balloon',
                            'title': f'{label_map[source]} 额度预警',
                            'body': f'{meter.label}窗口{status}（{monitor.reset_text(meter.resets_at)}）',
                            'level': 'warn',
                        })
                else:
                    self._low_quota_notified.discard(alert_key)
                    if meter.remaining >= 50 and active_key in self._low_quota_active:
                        self._low_quota_active.discard(active_key)
                        events.append({
                            'type': 'balloon',
                            'title': f'{label_map[source]} 额度已恢复',
                            'body': f'{meter.label}窗口当前剩余 {meter.remaining:.0f}%',
                            'level': 'info',
                        })
            # Prune expired reset windows for this source so the set never grows unboundedly.
            self._low_quota_notified = {
                key for key in self._low_quota_notified
                if key[0] != source or key in current_keys
            }
            if meters:
                self._low_quota_active = {
                    key for key in self._low_quota_active
                    if key[0] != source or key in current_labels
                }
        for payload in events:
            self._emit_event(payload)

    def set_visibility(self, visible: bool) -> None:
        if self._quitting:
            return
        with self._lock:
            was_bg = self._background_polling
            self._background_polling = not bool(visible)
            last_refresh = self._last_refresh
        self._cadence_changed.set()
        if was_bg and not self._background_polling and not self._quitting:
            age = (
                (datetime.now(last_refresh.tzinfo) - last_refresh).total_seconds()
                if last_refresh is not None
                else None
            )
            if age is None or age < 0 or age >= FOREGROUND_REFRESH_S:
                self.refresh(force=False)

    def refresh(self, *, force: bool = True, sources: set[str] | None = None) -> None:
        if self._quitting:
            return
        now = time.monotonic()
        with self._lock:
            if sources is not None:
                readers = {k: v for k, v in self._readers.items() if k in sources}
                if not readers:
                    return
                self._refreshing = True
                if 'antigravity_quota' in readers:
                    self._antigravity_last_attempt = now
            else:
                self._refreshing = True
                readers = dict(self._readers)
                if 'antigravity_quota' in readers and not force:
                    min_gap = ANTIGRAVITY_BACKGROUND_S if self._background_polling else ANTIGRAVITY_FOREGROUND_S
                    if self._antigravity_last_attempt > 0 and (now - self._antigravity_last_attempt) < min_gap:
                        readers.pop('antigravity_quota', None)
                if 'antigravity_quota' in readers:
                    self._antigravity_last_attempt = now
                if 'heatmap' in readers and self._heatmap_store is not None and not self._heatmap_store.needs_backfill():
                    readers.pop('heatmap', None)
        self._refresh_tasks.request(readers)
        if sources is None and not self._preview and self._profiles:
            for profile in list(self._profiles.profiles):
                profile.backend.request_check()

    def _on_result(self, source: str, data: Any, error: str) -> None:
        if self._quitting:
            return
        with self._lock:
            self._attempted_sources.add(source)
            if data is not None:
                self._last_success_times[source] = getattr(data, 'checked_at', None) or datetime.now().astimezone()
            self.errors[source] = error
            previous = self.results.get(source)
            if data is None and previous is not None and source in ('codex', 'opencode', 'deepseek', 'antigravity_quota', 'heatmap'):
                return
            self.results[source] = data
        self._check_low_quota_alerts(source, data)

    def _on_source_done(self, _source: str) -> None:
        if self._quitting:
            return
        active = self._refresh_tasks.active
        with self._lock:
            self._refreshing = bool(active)
            if not active:
                self._last_refresh = datetime.now()

    def _stale_threshold(self, source: str) -> float:
        if source == 'antigravity_quota':
            return max(ANTIGRAVITY_BACKGROUND_S * 2, 1800.0) if self._background_polling else max(ANTIGRAVITY_FOREGROUND_S * 3, 900.0)
        return max(BACKGROUND_REFRESH_S * 2, 600.0) if self._background_polling else max(FOREGROUND_REFRESH_S * 10, 300.0)

    def _build_sources_health(
        self,
        *,
        results: dict[str, Any],
        errors: dict[str, str],
        attempted: set[str],
        last_times: dict[str, datetime],
        active_tasks: set[str],
        token_issues: list[str],
    ) -> list[dict[str, Any]]:
        now_ts = time.time()
        rows: list[dict[str, Any]] = []
        for key, label in HEALTH_SOURCES:
            err = str(errors.get(key) or '').strip()
            is_active = key in active_tasks
            data = results.get(key)
            checked = last_times.get(key)
            if checked is None and data is not None:
                checked = getattr(data, 'checked_at', None)
            updated_ts = checked.timestamp() if checked is not None else None
            updated = checked.astimezone().strftime('%H:%M:%S') if checked is not None else ''
            threshold = self._stale_threshold(key)
            stale = bool(updated_ts is not None and (now_ts - updated_ts) > threshold)
            detail = err
            if key == 'tokens' and not err and token_issues:
                detail = '；'.join(token_issues)
            if err and key in attempted:
                state = 'error'
            elif key == 'tokens' and token_issues:
                state = 'warn'
            elif stale:
                state = 'stale'
            elif is_active and updated_ts is None:
                state = 'loading'
            elif updated_ts is not None:
                state = 'ok'
            else:
                state = 'pending'
            rows.append({
                'key': key,
                'label': label,
                'state': state,
                'updated': updated,
                'updated_ts': updated_ts,
                'stale': stale,
                'error': err,
                'detail': detail,
                'refreshing': is_active,
            })
        return rows

    def _footer_text(self, sources_health: list[dict[str, Any]] | None = None) -> str:
        with self._lock:
            active = self._refresh_tasks.active
            if active:
                stamp = self._last_success_times.get('tokens')
                local = '本机 ' + stamp.astimezone().strftime('%H:%M:%S') if stamp else '本机读取中'
                return f'{local} · {len(active)} 项查询中（各项独立刷新）'
            if self._last_refresh is None:
                return '正在更新额度…'
            failures = [s for s, err in self.errors.items() if err and s in self._attempted_sources and s != 'heatmap']
            if failures:
                return f'! {self._last_refresh:%H:%M:%S} · {len(failures)} 项更新失败 · 详情'
            if sources_health:
                warn_items = [item for item in sources_health if item.get('state') == 'warn']
                stale_items = [item for item in sources_health if item.get('state') == 'stale']
                if warn_items:
                    return f'! {self._last_refresh:%H:%M:%S} · 本机用量部分异常 · 详情'
                if stale_items:
                    return f'! {self._last_refresh:%H:%M:%S} · {len(stale_items)} 项数据已过期 · 详情'
            cadence = '5 分钟后台刷新' if self._background_polling else '30 秒刷新'
            return f'{self._last_refresh:%H:%M:%S} 更新  ·  {cadence}'

    def _token_note(self, tokens: Any) -> str:
        if tokens is None:
            return '本机用量'
        return (
            '本机已记录用量，包含缓存；未标明模型的记录单列。\n'
            '反重力采用本机记录，不代表账单。'
            + ('\n' + tokens.antigravity_error if tokens.antigravity_error else '')
        )

    def snapshot(self) -> dict[str, Any]:
        self.drain_balloons()
        with self._lock:
            results = dict(self.results)
            errors = dict(self.errors)
            attempted = set(self._attempted_sources)
            last_times = dict(self._last_success_times)
            refreshing = self._refreshing
            active_tasks = set(self._refresh_tasks.active)

        tokens = results.get('tokens')
        token_issues = _collect_token_source_issues(tokens)
        sources_health = self._build_sources_health(
            results=results,
            errors=errors,
            attempted=attempted,
            last_times=last_times,
            active_tasks=active_tasks,
            token_issues=token_issues,
        )
        footer = self._footer_text(sources_health)
        tok_checked = last_times.get('tokens')
        token_data: dict[str, Any] = {
            'total': None,
            'sources': {},
            'active_ts': {},
            'days': [],
            'note': self._token_note(tokens),
            'complete': False,
            'source_issues': token_issues,
            'updated_ts': tok_checked.timestamp() if tok_checked else None,
        }
        sections: dict[str, dict[str, str]] = {}

        if tokens is not None:
            today = tokens.today
            complete = bool(
                tokens.codex_available
                and tokens.opencode_available
                and tokens.harness_available
                and tokens.workbuddy_available
                and tokens.antigravity_available
                and not getattr(tokens, 'codex_error', '')
                and not tokens.opencode_error
                and not tokens.harness_error
                and not tokens.workbuddy_error
                and not tokens.antigravity_error
            )
            token_data.update(
                total=today.total,
                complete=complete,
                sources={label: getattr(today, key) for key, label in SOURCE_NAMES.items()},
                active_ts={
                    SOURCE_NAMES[key]: round(float(ts), 1)
                    for key, ts in getattr(tokens, 'last_active', ())
                    if key in SOURCE_NAMES and _finite_number(ts) and ts > 0
                },
                models=display_models(today.models),
                model_note=tokens.antigravity_error or ('未找到反重力记录' if not tokens.antigravity_available else ''),
                days=[
                    {
                        'day': str(day.day),
                        'total': day.total,
                        'opencode': day.opencode_agent,
                        'models': display_models(day.models),
                        **{key: getattr(day, key) for key in SOURCE_NAMES},
                    }
                    for day in tokens.days
                ],
            )
            by_model: Counter[str] = Counter()
            labels: dict[str, str] = {}
            for name, _src, amount in today.models:
                k = model_key(name)
                by_model[k] += amount
                labels.setdefault(k, model_name(name))
            model_summary = ' · '.join(
                f'{labels[k]} {_short_tokens(amount)}' for k, amount in by_model.most_common(3)
            ) or '尚无可归属模型的记录'
            partial = not complete
            tok_level = 'danger' if (errors.get('tokens') and 'tokens' in attempted) else ('warn' if partial else 'ok')
            sections['tokens'] = {
                'summary': model_summary,
                'badge': '! 更新失败' if tok_level == 'danger' else _short_tokens(today.total),
                'level': STATUS_COLORS.get(tok_level, ''),
                'health': tok_level,
            }
        else:
            tok_err = errors.get('tokens') if 'tokens' in attempted else ''
            tok_level = 'danger' if tok_err else 'unknown'
            sections['tokens'] = {
                'summary': tok_err or '正在读取本机记录',
                'badge': '! 更新失败' if tok_err else '读取中',
                'level': STATUS_COLORS.get(tok_level, ''),
                'health': tok_level,
            }

        quotas: dict[str, Any] = {}
        for out_key, src_key in (('codex', 'codex'), ('opencode', 'opencode'), ('antigravity', 'antigravity_quota')):
            data = results.get(src_key)
            err = errors.get(src_key, '')
            quotas[out_key] = {
                'meters': [
                    {
                        'label': m.label,
                        'remaining': m.remaining,
                        'reset': (
                            monitor.reset_text(m.resets_at)
                            if m.resets_at is not None
                            else ('额度充足' if m.remaining >= 99.9 else '重置时间未知')
                        ),
                        'limited': m.limited,
                        'pace': monitor.meter_pace(m),
                    }
                    for m in data.meters
                ]
                if data
                else [],
                'error': err,
                'updated': data.checked_at.astimezone().strftime('%H:%M:%S') if data else '',
                'updated_ts': data.checked_at.timestamp() if data else None,
            }
            if data:
                text = '  ·  '.join(f'{m.label.replace(" ", "")} {m.remaining:.0f}%' for m in data.meters)
                level, hint, remaining = quota_health(data)
                badge = f'{remaining:.0f}% {hint}' if remaining is not None else hint
            else:
                text = err or '正在读取额度'
                level, badge = ('danger', '! 更新失败') if (err and src_key in attempted) else ('unknown', '待更新')
            if err and src_key in attempted:
                level, badge = 'danger', '! 更新失败'
            if out_key in ('codex', 'opencode'):
                sections[out_key] = {
                    'summary': text,
                    'badge': badge,
                    'level': STATUS_COLORS.get(level, ''),
                    'health': level,
                }

        balance = results.get('deepseek')
        ds_err = errors.get('deepseek', '')
        ds_updated = last_times.get('deepseek')
        money: dict[str, Any] = {
            'available': None,
            'balances': [],
            'error': ds_err,
            'updated': ds_updated.astimezone().strftime('%H:%M:%S') if ds_updated else '',
            'updated_ts': ds_updated.timestamp() if ds_updated else None,
        }
        if balance is not None:
            money.update(
                available=balance.is_available,
                balances=[
                    {
                        'currency': b.currency,
                        'total': str(b.total),
                        'granted': str(b.granted),
                        'topped_up': str(b.topped_up),
                    }
                    for b in balance.balances
                ],
            )
            first = balance.balances[0]
            sign = '¥' if first.currency == 'CNY' else '$'
            ds_level = 'danger' if (ds_err and 'deepseek' in attempted) else ('ok' if balance.is_available else 'danger')
            sections['deepseek'] = {
                'summary': f"{'可调用' if balance.is_available else '不可调用'} · 赠金 {sign}{first.granted:.2f} · 充值 {sign}{first.topped_up:.2f}",
                'badge': '! 更新失败' if (ds_err and 'deepseek' in attempted) else f'{sign}{first.total:.2f}',
                'level': STATUS_COLORS.get(ds_level, ''),
                'health': ds_level,
            }
        else:
            ds_level = 'danger' if (ds_err and 'deepseek' in attempted) else 'unknown'
            sections['deepseek'] = {
                'summary': ds_err or '正在读取余额',
                'badge': '! 更新失败' if ds_level == 'danger' else '待更新',
                'level': STATUS_COLORS.get(ds_level, ''),
                'health': ds_level,
            }

        ssh: list[dict[str, Any]] = []
        ssh_lines: list[str] = []
        healthy = 0
        unknown = 0
        login_warning = False
        if self._profiles:
            for profile in list(self._profiles.profiles):
                row = _format_ssh_row(profile)
                ssh.append(row)
                st = row['state']
                online = st == '连接正常' or st.startswith('会话正常')
                healthy += int(online)
                login_warning = login_warning or (online and st != '连接正常')
                unknown += int(any(w in st for w in ('检测', '过期', '未知')))
                occ_short = (row.get('occupancy') or {}).get('short') or ''
                occ_part = f' · {occ_short}' if online and occ_short else ''
                ssh_lines.append(f"{row['name']} · {st}{occ_part} · {row['cpu']} / {row['memory']}")
        total_ssh = len(ssh)
        ssh_level = (
            'ok'
            if healthy == total_ssh and total_ssh and not login_warning
            else 'warn'
            if healthy
            else 'unknown'
            if not total_ssh or unknown == total_ssh
            else 'danger'
        )
        ssh_badge = f'{healthy}/{total_ssh} 在线' if ssh_level != 'unknown' else (f'{total_ssh} 台待确认' if total_ssh else '待检测')
        if login_warning:
            ssh_badge += ' · 注意'
        sections['ssh'] = {
            'summary': '\n'.join(ssh_lines) or '正在读取服务器',
            'badge': ssh_badge,
            'level': STATUS_COLORS.get(ssh_level, ''),
            'health': ssh_level,
        }

        antigravity: dict[str, Any] = {'today': None, 'available': False, 'error': '', 'models': 0, 'updated': ''}
        if tokens is not None:
            anti_models = {
                model_key(name)
                for name, src, amount in getattr(tokens.today, 'models', ())
                if src == SOURCE_NAMES['antigravity'] and amount > 0
            }
            checked = last_times.get('tokens')
            antigravity = {
                'today': tokens.today.antigravity,
                'available': bool(tokens.antigravity_available),
                'error': tokens.antigravity_error or '',
                'models': len(anti_models),
                'updated': checked.astimezone().strftime('%H:%M:%S') if checked else '',
                'updated_ts': checked.timestamp() if checked else None,
            }

        heatmap = (
            self._heatmap_store.snapshot(recent_days=token_data.get('days') or [])
            if self._heatmap_store is not None
            else {'ready': False, 'days': [], 'active_days': 0, 'streak': 0, 'total': 0}
        )
        return {
            'sections': sections,
            'tokens': token_data,
            'heatmap': heatmap,
            'quotas': quotas,
            'balance': money,
            'antigravity': antigravity,
            'ssh': ssh,
            'sources_health': sources_health,
            'errors': {k: str(v) for k, v in errors.items() if v},
            'footer': footer,
            'refreshing': refreshing,
            'time': time.strftime('%H:%M:%S'),
        }

    def dispatch(self, command: str, args: dict[str, Any]) -> Any:
        """Explicit allowlist. Secrets never leave this process."""
        if not isinstance(args, dict):
            raise ValueError('无效参数')
        if command == 'snapshot':
            if args:
                raise ValueError('无效快照参数')
            return self.snapshot()
        if command == 'refresh':
            if set(args) - {'source'}:
                raise ValueError('无效刷新参数')
            source = args.get('source')
            if source is not None:
                if not isinstance(source, str) or source not in REFRESHABLE_SOURCES:
                    raise ValueError('不支持的刷新来源')
                self.refresh(force=True, sources={source})
                return {'accepted': True, 'source': source}
            self.refresh(force=True)
            return {'accepted': True}
        if command == 'ssh_check':
            if not self._profiles:
                raise ValueError('SSH 管理不可用')
            if set(args) - {'id'}:
                raise ValueError('无效服务器检测参数')
            profile_id = args.get('id')
            profile = (
                next((p for p in self._profiles.profiles if p.id == profile_id), None)
                if isinstance(profile_id, str)
                else None
            )
            if profile is None:
                raise ValueError('服务器不存在')
            profile.backend.request_check()
            return {'accepted': True, 'id': profile.id}
        if command == 'visibility':
            if set(args) != {'visible'}:
                raise ValueError('无效可见性参数')
            visible = args.get('visible')
            if type(visible) is not bool:
                raise ValueError('无效可见性参数')
            self.set_visibility(visible)
            return {'accepted': True}
        if command == 'notifications':
            if set(args) != {'enabled'}:
                raise ValueError('无效通知开关')
            enabled = args.get('enabled')
            if type(enabled) is not bool:
                raise ValueError('无效通知开关')
            self._notifications_enabled = enabled
            return {'accepted': True}
        if command == 'credentials_status':
            if args:
                raise ValueError('无效凭据状态参数')
            return {
                'go_configured': bool(monitor.load_go_key()),
                'deepseek_configured': bool(monitor.load_deepseek_key()),
            }
        if command == 'save_credentials':
            if self._preview:
                raise ValueError('预览模式不修改正式配置')
            if set(args) - {'go_key', 'deepseek_key'}:
                raise ValueError('无效密钥参数')
            go_key = args.get('go_key')
            ds_key = args.get('deepseek_key')
            if go_key is not None:
                if not isinstance(go_key, str):
                    raise ValueError('OpenCode Go 密钥格式无效')
                if go_key.strip():
                    monitor.save_go_key(go_key.strip())
            if ds_key is not None:
                if not isinstance(ds_key, str):
                    raise ValueError('DeepSeek 密钥格式无效')
                if ds_key.strip():
                    monitor.save_deepseek_key(ds_key.strip())
            self.refresh()
            return {
                'go_configured': bool(monitor.load_go_key()),
                'deepseek_configured': bool(monitor.load_deepseek_key()),
            }
        if command == 'ssh_get':
            if not self._profiles:
                raise ValueError('SSH 管理不可用')
            if set(args) != {'id'}:
                raise ValueError('无效服务器查询参数')
            profile_id = args.get('id')
            if profile_id == 'new':
                base = dict(self._profiles.profiles[0].cfg)
                return {
                    'id': 'new',
                    'removable': False,
                    'config': {
                        k: ('' if k in ('display_name', 'ssh_alias', 'host', 'user') else base.get(k, ''))
                        for k in SSH_EDIT_FIELDS
                    },
                }
            profile = next((p for p in self._profiles.profiles if p.id == profile_id), None)
            if profile is None:
                raise ValueError('服务器不存在')
            return {
                'id': profile.id,
                'removable': profile.id != 'primary',
                'config': {k: profile.cfg.get(k, '') for k in SSH_EDIT_FIELDS},
            }
        if command == 'ssh_save':
            if self._preview:
                raise ValueError('预览模式不修改正式配置')
            if not self._profiles or not self._ssh_api:
                raise ValueError('SSH 管理不可用')
            if set(args) != {'id', 'config'}:
                raise ValueError('无效服务器保存参数')
            profile_id = args.get('id')
            fields = args.get('config')
            if not isinstance(fields, dict) or set(fields) - set(SSH_EDIT_FIELDS):
                raise ValueError('服务器配置字段无效')
            profile = (
                None
                if profile_id == 'new'
                else next((p for p in self._profiles.profiles if p.id == profile_id), None)
            )
            if profile_id != 'new' and profile is None:
                raise ValueError('服务器不存在')
            cfg = dict((profile or self._profiles.profiles[0]).cfg)
            for k, v in fields.items():
                if not isinstance(v, (str, int, float)):
                    raise ValueError(f'配置项 {k} 格式无效')
                cfg[k] = str(v)
            clean = self._ssh_api.normalize_config(cfg, strict=True)
            if profile is not None:
                profile.api.atomic_write_json(profile.api.CONFIG_PATH, clean)
                profile.backend.reload_config()
                saved_id = profile.id
            else:
                added = self._profiles.add(clean)
                saved_id = added.id
            self.refresh()
            return {'id': saved_id, 'saved': True}
        if command == 'ssh_remove':
            if self._preview:
                raise ValueError('预览模式不修改正式配置')
            if not self._profiles:
                raise ValueError('SSH 管理不可用')
            if set(args) != {'id'}:
                raise ValueError('无效服务器移除参数')
            profile_id = args.get('id')
            if not isinstance(profile_id, str) or not any(p.id == profile_id for p in self._profiles.profiles):
                raise ValueError('服务器不存在')
            self._profiles.remove(profile_id)
            return {'removed': True}
        if command == 'quit':
            if args:
                raise ValueError('无效退出参数')
            self.close()
            return {'accepted': True}
        raise ValueError('未知操作')

    def close(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        self._stop.set()
        self._cadence_changed.set()
        self._refresh_tasks.close()
        if self._profiles:
            self._profiles.close()


def main(handle: int, parent_pid: int, preview: bool = False) -> None:
    from multiprocessing.connection import PipeConnection
    import psutil
    from web_rpc import recv_json, send_json

    connection = PipeConnection(handle)
    send_lock = threading.Lock()

    def safe_send(payload: Any) -> None:
        with send_lock:
            send_json(connection, payload)

    socket_name = 'AgentGlass-web-preview' if preview else 'AgentGlass-dashboard-local'
    mutex_name = 'Local\\AgentGlass-web-preview-mutex' if preview else 'Local\\AgentGlass-dashboard-mutex'
    instance = SingleInstancePipe(socket_name, mutex_name)
    if not instance.acquire():
        safe_send({'existing': True})
        connection.close()
        return

    location = prepare_ssh_data(Path(__file__).resolve().parent / 'ssh', read_only=preview)
    service = HeadlessService(
        start_collectors=not preview,
        ssh_directory=location.path,
        on_event=lambda ev: safe_send({'event': ev}),
        configure_config=not preview,
        preview=preview,
    )
    if preview:
        service.refresh()

    stop_loop = threading.Event()

    def on_pipe_command(cmd: str) -> None:
        try:
            safe_send({'event': cmd})
        except (OSError, EOFError):
            pass
        if cmd == 'quit':
            stop_loop.set()

    instance.start(on_pipe_command)

    parent_proc = psutil.Process(parent_pid)
    born = parent_proc.create_time()
    next_parent_check = time.monotonic() + 2.0
    next_balloon_check = time.monotonic() + 1.0

    safe_send({'ready': True})
    try:
        while not stop_loop.is_set() and not service._quitting:
            now = time.monotonic()
            if now >= next_parent_check:
                next_parent_check = now + 2.0
                try:
                    if parent_proc.create_time() != born:
                        break
                except psutil.Error:
                    break
            if now >= next_balloon_check:
                next_balloon_check = now + 1.0
                service.drain_balloons()
            try:
                if not connection.poll(0.25):
                    continue
                for _ in range(16):
                    request = recv_json(connection)
                    try:
                        result = service.dispatch(request['command'], request.get('args') or {})
                        response = {'id': request['id'], 'result': result}
                    except Exception as error:
                        response = {'id': request.get('id'), 'error': str(error)}
                    safe_send(response)
                    if request.get('command') == 'quit':
                        stop_loop.set()
                        break
                    if not connection.poll(0):
                        break
            except (EOFError, OSError):
                break
    finally:
        service.close()
        instance.close()
        try:
            connection.close()
        except OSError:
            pass
