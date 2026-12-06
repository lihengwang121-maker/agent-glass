"""Authenticated SSH round trips over one persistent Windows PowerShell process."""
import base64
from collections import deque
import json
import queue
import subprocess
import threading
import time
import uuid


REMOTE_PROBE = r'''
$ProgressPreference = 'SilentlyContinue'
$ErrorActionPreference = 'Stop'
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class ProbeStdin {
    [DllImport("kernel32.dll", SetLastError=true)]
    public static extern IntPtr GetStdHandle(int id);
}
'@
$handle = [Microsoft.Win32.SafeHandles.SafeFileHandle]::new([ProbeStdin]::GetStdHandle(-10), $false)
$stream = [IO.FileStream]::new($handle, [IO.FileAccess]::Read)
$reader = [IO.StreamReader]::new($stream, [Text.UTF8Encoding]::new($false))
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
[Console]::WriteLine('{"type":"ready"}')
while ($null -ne ($request = $reader.ReadLine())) {
    $message = $request | ConvertFrom-Json
    @{type='reply'; token=$message.token} | ConvertTo-Json -Compress | ForEach-Object { [Console]::WriteLine($_) }
}
'''


class PersistentProbe:
    def __init__(self, api, cfg):
        self.api = api
        self.cfg = dict(cfg)
        self.proc = None
        self.connect_ms = None
        self._lines = queue.Queue()
        self._errors = deque(maxlen=8)
        self._threads = []

    def _read_stdout(self, proc):
        try:
            for raw in iter(proc.stdout.readline, b''):
                self._lines.put(self.api.decode_bytes(raw).strip())
        except (OSError, ValueError):
            pass
        finally:
            self._lines.put(None)

    def _read_stderr(self, proc):
        try:
            for raw in iter(proc.stderr.readline, b''):
                self._errors.append(self.api.decode_bytes(raw).strip()[:300])
        except (OSError, ValueError):
            pass

    def _message(self, timeout):
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('SSH 会话响应超时，将在下次检测时重连')
            try:
                line = self._lines.get(timeout=remaining)
            except queue.Empty:
                raise TimeoutError('SSH 会话响应超时，将在下次检测时重连') from None
            if line is None:
                detail = self.api.classify_ssh_error(' '.join(self._errors)) if self._errors else 'SSH 会话已断开'
                raise ConnectionError(detail)
            try:
                return json.loads(line)
            except ValueError:
                # Ignore startup noise, while keeping an overall timeout.
                continue

    def _connect(self):
        exe = self.api.find_ssh_exe()
        if not exe:
            raise FileNotFoundError('找不到 ssh.exe')
        encoded = base64.b64encode(REMOTE_PROBE.encode('utf-16-le')).decode('ascii')
        cmd = self.api._ssh_command(self.cfg, exe,
            f'powershell.exe -NoLogo -NoProfile -NonInteractive -EncodedCommand {encoded}',
            self.cfg['ssh_timeout_seconds'])
        # No PTY: stdout is a framed protocol, independent of console formatting.
        cmd.insert(1, '-T')
        start = time.perf_counter()
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, **self.api.subprocess_options())
        for fn in (self._read_stdout, self._read_stderr):
            thread = threading.Thread(target=fn, args=(self.proc,), daemon=True)
            self._threads.append(thread)
            thread.start()
        if self._message(self.cfg['ssh_timeout_seconds'] + 4) != {'type': 'ready'}:
            raise ConnectionError('SSH 会话启动回显异常')
        self.connect_ms = round((time.perf_counter() - start) * 1000, 1)

    def check(self):
        try:
            if self.proc is None:
                self._connect()
            proc = self.proc
            token = uuid.uuid4().hex
            started = time.perf_counter()
            proc.stdin.write((json.dumps({'token': token}) + '\n').encode('ascii'))
            proc.stdin.flush()
            message = self._message(self.cfg['ssh_timeout_seconds'])
            elapsed = round((time.perf_counter() - started) * 1000, 1)
            if message != {'type': 'reply', 'token': token}:
                raise ConnectionError('SSH 会话回显不匹配')
            return True, elapsed, '', self.connect_ms
        except (OSError, ValueError, TimeoutError, ConnectionError) as exc:
            self.close()
            return False, None, str(exc), self.connect_ms

    def close(self):
        proc, self.proc = self.proc, None
        if proc is None:
            return
        try:
            if proc.stdin:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            try:
                proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass
        finally:
            for thread in self._threads:
                thread.join(timeout=0.5)
            for stream in (proc.stdout, proc.stderr):
                if stream:
                    try:
                        stream.close()
                    except OSError:
                        pass
            self._threads.clear()
            self._lines = queue.Queue()
