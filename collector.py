"""共享采集器：每个副本/配置只保留一组 SSH 检测和资源长连接。"""
import os
import subprocess
import threading
import time
from collections import deque
from session_probe import PersistentProbe


class Collector:
    def __init__(self, api, cfg):
        self.api = api
        self.cfg = dict(cfg)
        self.state = api.STATE_UNKNOWN
        self.result = None
        self.metrics = None
        self.history = []
        self.failures = 0
        self._metrics_count = 0
        self._balloon_queue = None
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._lock = threading.RLock()
        self._process_lock = threading.RLock()
        self._process = None
        self._aux_procs = set()
        self._threads = []
        self._lease = None
        self._refresh_event = None
        self._config_stamp = self._stamp()
        self._generation = 0
        self._closed = False
        self._probe = None
        self._probe_target = None
        self._login_result = None
        self._login_checked_at = 0

    def _stamp(self):
        try:
            stat = self.api.CONFIG_PATH.stat()
            return stat.st_mtime_ns, stat.st_size
        except OSError:
            return None

    def _refresh_icon_safe(self):
        """托盘覆盖此回调；采集线程不会直接操作 Tk。"""

    def start_workers(self):
        if self._threads or self._closed:
            return
        if self.api.IS_WINDOWS:
            self._refresh_event = self.api.kernel32.CreateEventW(
                None, False, False, self.api.REFRESH_EVENT_NAME)
        thread = threading.Thread(target=self._controller_loop, name='collector-controller', daemon=True)
        self._threads.append(thread)
        thread.start()

    def request_check(self):
        if self._refresh_event:
            self.api.kernel32.SetEvent(self._refresh_event)
        else:
            self._wake.set()

    def reload_config(self):
        stamp = self._stamp()
        if stamp == self._config_stamp:
            return False
        self._config_stamp = stamp
        raw = self.api.read_json(self.api.CONFIG_PATH)
        if raw is None:
            self.api.log('配置暂时无法读取，继续使用上次有效配置')
            return False
        try:
            cfg = self.api.normalize_config(raw, strict=True)
        except ValueError as exc:
            self.api.log(f'新配置未生效，继续使用上次有效配置：{exc}')
            return False
        with self._lock:
            if cfg == self.cfg:
                return False
            changed_target = self.api.target_id(cfg) != self.api.target_id(self.cfg)
            reset_stream = changed_target or any(cfg[k] != self.cfg[k] for k in (
                'metrics_enabled', 'metrics_stream', 'metrics_interval_seconds', 'metrics_timeout_seconds'))
            check_changed = changed_target or any(cfg[k] != self.cfg[k] for k in (
                'interval_seconds', 'tcp_timeout_seconds', 'ssh_timeout_seconds',
                'session_probe_enabled', 'login_check_interval_seconds'))
            self.cfg = cfg
            if reset_stream:
                self._generation += 1
            if changed_target:
                self.result = self.metrics = None
                self.history = []
                self.failures = 0
                self.state = self.api.STATE_UNKNOWN
        if changed_target:
            self._close_probe()
            self._login_result = None
        if reset_stream:
            self._kill_stream()
        if reset_stream or check_changed:
            self.request_check()
        self._refresh_icon_safe()
        self.api.log('配置已自动生效' + ('，已清空旧目标缓存' if changed_target else ''))
        return True

    def _controller_loop(self):
        while not self._stop.is_set():
            try:
                self.reload_config()
                if self._lease is None:
                    self._lease = self.api.acquire_instance(self.api.COLLECTOR_MUTEX_NAME)
                    if self._lease:
                        self.api.log('已接管本副本的采集；其他界面复用此结果')
                        for name, fn in (('connection-checker', self._checker_loop),
                                         ('metrics-collector', self._metrics_loop)):
                            thread = threading.Thread(target=fn, name=name, daemon=True)
                            self._threads.append(thread)
                            thread.start()
                    else:
                        self._consume_cache()
            except Exception as exc:
                self.api.log(f'采集控制异常（稍后重试）：{exc!r}')
            self._stop.wait(1)

    def _consume_cache(self):
        cached = self.api.read_state()
        if not self.api.cache_matches(cached, self.cfg):
            return
        with self._lock:
            self.result = cached
            self.state = cached.get('state', self.api.STATE_UNKNOWN)
            self.history = list(cached.get('history') or [])
            self.failures = cached.get('failures', 0)
            self.metrics = cached.get('metrics')
        self._refresh_icon_safe()

    def _wait_check(self, seconds):
        deadline = time.monotonic() + seconds
        while not self._stop.is_set():
            if self._wake.is_set():
                self._wake.clear()
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            if self._refresh_event:
                if self.api.kernel32.WaitForSingleObject(self._refresh_event, int(min(0.5, remaining)*1000)) == 0:
                    return
            else:
                self._stop.wait(min(0.5, remaining))

    def _checker_loop(self):
        while not self._stop.is_set():
            cfg, generation = dict(self.cfg), self._generation
            previous = (self.result or {}).get('state', self.api.STATE_UNKNOWN)
            try:
                result = self._connection_check(cfg)
            except Exception as exc:
                result = {'state': self.api.STATE_UNKNOWN, 'target': self.api.target_text(cfg),
                          'target_id': self.api.target_id(cfg), 'timestamp': time.time(),
                          'time': self.api._now(), 'ssh_ok': False, 'tcp_ok': False,
                          'ssh_ms': 0, 'tcp_ms': 0, 'ssh_error': str(exc), 'tcp_error': ''}
            if self._stop.is_set():
                break
            with self._lock:
                if generation != self._generation:
                    continue
                self.failures = 0 if result.get('ssh_ok') else self.failures + 1
                result['failures'] = self.failures
                if (self.result or {}).get('history_metric') != result.get('history_metric'):
                    self.history = []
                self.result = result
                self.state = result['state']
                self.history.append([result['timestamp'], result['state'],
                                     (result.get('session_response_ms') if result.get('history_metric') == 'session_response'
                                      else result.get('ssh_ms', 0)) or 0 if result.get('ssh_ok') else 0])
                self.history = self.history[-60:]
                if not result.get('ssh_ok'):
                    self.metrics = self._failure('SSH 不可用，资源采集已暂停')
                    self._kill_stream()
                self.api.write_state(result, self.history, self.metrics)
                if cfg['notify_on_change'] and previous != self.state and previous != self.api.STATE_UNKNOWN:
                    if self.state == self.api.STATE_OK:
                        self._balloon_queue = ('SSH 已恢复', f"{cfg['display_name']} 连接恢复正常", 1 | 0x10)
                    else:
                        detail = result.get('tcp_error') or result.get('ssh_error') or '检测失败'
                        self._balloon_queue = ('SSH 连接异常', f"{cfg['display_name']}：{detail[:150]}", 2)
            self.api.log(self.api.summarize(result))
            self._refresh_icon_safe()
            self._wait_check(cfg['interval_seconds'])

    def _close_probe(self):
        probe, self._probe = self._probe, None
        if probe:
            probe.close()

    def _track_proc(self, proc, finished_proc=None):
        with self._process_lock:
            if finished_proc is not None:
                self._aux_procs.discard(finished_proc)
                return
            if proc is None:
                return
            if self._stop.is_set() or self._closed:
                try:
                    proc.kill()
                except OSError:
                    pass
                return
            self._aux_procs.add(proc)

    def _call_ssh_api(self, fn, *args):
        try:
            return fn(*args, register_proc=self._track_proc)
        except TypeError:
            return fn(*args)

    def _connection_check(self, cfg):
        if not cfg.get('session_probe_enabled', True):
            self._close_probe()
            return self._call_ssh_api(self.api.run_check, cfg)
        api = self.api
        target = api.target_id(cfg)
        if target != self._probe_target:
            self._close_probe()
            self._probe_target = target
            self._login_result = None
        result = dict(timestamp=time.time(), time=api._now(), display_name=cfg['display_name'],
                      target=api.target_text(cfg), target_id=target, tcp_ok=False, tcp_ms=0,
                      tcp_error='', ssh_ok=False, ssh_ms=0, ssh_output='', ssh_error='',
                      state=api.STATE_UNKNOWN, history_metric='session_response', session_response_ms=None)
        host, port, proxy = api.resolve_tcp_target(cfg)
        result.update(tcp_host=host, tcp_port=port, tcp_skipped=proxy)
        tcp_ok, tcp_ms, tcp_error = (False, 0, '经 SSH 代理，跳过直接 TCP 探测') if proxy else api.tcp_check(host, port, cfg['tcp_timeout_seconds'])
        result.update(tcp_ok=tcp_ok, tcp_ms=tcp_ms, tcp_error=tcp_error)
        if not tcp_ok and not proxy:
            self._close_probe()
            result.update(state=api.STATE_DOWN, ssh_error='端口不通，会话已关闭')
            return result
        # Independent authentication test, not part of the persistent round-trip timer.
        if self._login_result is None or time.monotonic()-self._login_checked_at >= cfg['login_check_interval_seconds']:
            login_ok, login_ms, output, error = self._call_ssh_api(api.ssh_check, cfg)
            self._login_result = dict(login_ok=login_ok, login_ms=login_ms, login_output=output,
                                      login_error=error, login_time=api._now(), login_timestamp=time.time())
            self._login_checked_at = time.monotonic()
        result.update(self._login_result)
        if self._probe is None:
            self._probe = PersistentProbe(api, cfg)
        ok, ms, error, connect_ms = self._probe.check()
        if not ok:
            self._close_probe()
        result.update(timestamp=time.time(), time=api._now(), ssh_ok=ok,
                      ssh_ms=result['login_ms'], ssh_output='SESSION_REPLY_OK' if ok else '',
                      session_response_ms=ms, session_connect_ms=connect_ms,
                      ssh_error=error or (result['login_error'] if not result['login_ok'] else ''),
                      state=api.STATE_OK if ok and result['login_ok'] else api.STATE_DEGRADED)
        return result

    def _failure(self, error):
        return {'ok': False, 'error': error, 'timestamp': time.time(), 'time': self.api._now()}

    def _metrics_loop(self):
        backoff = 2
        paused = None
        while not self._stop.is_set():
            cfg, generation = dict(self.cfg), self._generation
            if not cfg['metrics_enabled'] or not (self.result or {}).get('ssh_ok'):
                reason = '资源采集已关闭' if not cfg['metrics_enabled'] else 'SSH 不可用，资源采集已暂停'
                if reason != paused:
                    self._publish_metrics(self._failure(reason), generation)
                    paused = reason
                self._stop.wait(0.5)
                continue
            paused = None
            try:
                if cfg['metrics_stream']:
                    sampled = self._metrics_stream_once(cfg, generation)
                else:
                    metrics = self.api.metrics_check(cfg)
                    sampled = metrics.get('ok', False)
                    self._publish_metrics(metrics, generation)
            except Exception as exc:
                sampled = False
                self._publish_metrics(self._failure(f'资源采集异常：{exc}'), generation)
            if generation != self._generation:
                backoff = 2
                continue
            delay = cfg['metrics_interval_seconds'] if not cfg['metrics_stream'] and sampled else backoff
            if sampled:
                backoff = 2
            else:
                backoff = min(30, backoff * 2)
            # 配置变化立即中断等待；失败最多每 30 秒重试，避免重复认证刷日志。
            end = time.monotonic() + delay
            while not self._stop.is_set() and generation == self._generation and time.monotonic() < end:
                self._stop.wait(min(0.5, max(0, end - time.monotonic())))

    def _kill_stream(self):
        with self._process_lock:
            proc = self._process
            if proc and proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass

    def _metrics_stream_once(self, cfg, generation):
        import base64
        api = self.api
        exe = api.find_ssh_exe()
        if not exe:
            self._publish_metrics(self._failure('找不到 ssh.exe'), generation)
            return False
        interval = cfg['metrics_interval_seconds']
        script = api.build_metrics_script(max(12, int(3600/interval)), max(1, interval-1))
        encoded = api.encode_ps_command(script)
        cmd = api._ssh_command(cfg, exe, f'powershell -NoProfile -ExecutionPolicy Bypass -EncodedCommand {encoded}',
                               cfg['metrics_timeout_seconds'])
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **api.subprocess_options())
        with self._process_lock:
            self._process = proc
        finished = threading.Event()
        beat = [time.monotonic()]
        errors = deque(maxlen=8)
        timeout_reason = []

        def stderr_reader():
            try:
                for raw in iter(proc.stderr.readline, b''):
                    errors.append(api.decode_bytes(raw).strip()[:300])
            except (ValueError, OSError):
                pass

        def watchdog():
            while not finished.wait(0.25) and proc.poll() is None:
                limit = max(15, interval*3) if sampled[0] else cfg['metrics_timeout_seconds']
                reason = None
                if self._stop.is_set() or generation != self._generation:
                    reason = '采集已停止或配置已更新'
                elif not (self.result or {}).get('ssh_ok'):
                    reason = 'SSH 不可用，资源采集已暂停'
                elif time.monotonic() - beat[0] > limit:
                    reason = f'资源流 {limit:g} 秒无有效数据，将重连'
                if reason:
                    timeout_reason.append(reason)
                    try:
                        proc.kill()
                    except OSError:
                        pass
                    return

        sampled = [False]
        reader = threading.Thread(target=stderr_reader, name='ssh-stderr', daemon=True)
        guard = threading.Thread(target=watchdog, name='ssh-watchdog', daemon=True)
        reader.start()
        guard.start()
        api.log(f'资源 SSH 已启动：每 {interval}s 一条，等待有效采样')
        try:
            for raw in iter(proc.stdout.readline, b''):
                if self._stop.is_set() or generation != self._generation:
                    break
                data = api._extract_json(api.decode_bytes(raw))
                if not isinstance(data, dict):
                    continue
                if not data.get('ok'):
                    errors.append(str(data.get('error', '远端资源数据不完整')))
                    break
                if not api.valid_metrics(data):
                    errors.append('远端资源数据缺失或数值无效')
                    continue
                now = time.monotonic()
                data.update(timestamp=time.time(), time=api._now(), ms=int((now-beat[0])*1000), stream=True)
                beat[0] = now
                sampled[0] = True
                self._publish_metrics(data, generation)
        finally:
            finished.set()
            with self._process_lock:
                if proc.poll() is None:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
                if self._process is proc:
                    self._process = None
            reader.join(timeout=1)
            guard.join(timeout=1)
            for stream in (proc.stdout, proc.stderr):
                if stream:
                    try:
                        stream.close()
                    except OSError:
                        pass
        if not self._stop.is_set() and generation == self._generation:
            detail = timeout_reason[-1] if timeout_reason else api.classify_ssh_error(' '.join(errors)) if errors else '资源 SSH 流已断开，将重连'
            self._publish_metrics(self._failure(detail), generation)
        return sampled[0]

    def _publish_metrics(self, metrics, generation=None):
        if isinstance(metrics, dict) and hasattr(self.api, 'sanitize_metrics'):
            metrics = self.api.sanitize_metrics(metrics)
        with self._lock:
            if self._stop.is_set() or (generation is not None and generation != self._generation):
                return
            previous = self.metrics
            self.metrics = metrics
            self._metrics_count += 1
            if self._metrics_count % 6 == 1 or (previous or {}).get('ok') != metrics.get('ok'):
                self.api.log('资源 · ' + self.api.metrics_line(metrics) if metrics.get('ok')
                             else f"资源采集暂停/失败：{metrics.get('error', '')}")
            if self.result:
                self.api.write_state(self.result, self.history, self.metrics)
        self._refresh_icon_safe()

    def _kill_aux_procs(self):
        with self._process_lock:
            procs = list(self._aux_procs)
            self._aux_procs.clear()
        for proc in procs:
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=2)
                except (subprocess.TimeoutExpired, OSError):
                    pass

    def close(self):
        if self._closed:
            return
        self._closed = True
        self._stop.set()
        self._wake.set()
        self._close_probe()
        self._kill_stream()
        self._kill_aux_procs()
        deadline = time.monotonic() + 3
        for thread in list(self._threads):
            if thread is not threading.current_thread():
                thread.join(timeout=max(0, deadline-time.monotonic()))
        if self.api.IS_WINDOWS:
            for handle in (self._lease, self._refresh_event):
                if handle:
                    self.api.kernel32.CloseHandle(handle)
        self._lease = self._refresh_event = None
