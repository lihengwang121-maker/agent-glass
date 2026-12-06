"""Private pipe transport from the WebView2 host to the collector process (JSON-framed, no pickle)."""
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import queue
from multiprocessing import Pipe


def send_json(connection, payload):
    connection.send_bytes(json.dumps(payload, ensure_ascii=False).encode('utf-8'))


def recv_json(connection):
    return json.loads(connection.recv_bytes().decode('utf-8'))


class Backend:
    def __init__(self,preview=False):
        self._lock=threading.Lock();self._pending={};self._serial=0
        self.events=queue.Queue();self.closed=False
        parent,child=Pipe(duplex=True);handle=child.fileno()
        startup=subprocess.STARTUPINFO();startup.lpAttributeList={'handle_list':[handle]}
        args=([sys.executable] if getattr(sys,'frozen',False) else
              [sys.executable,str(Path(__file__).with_name('web_dashboard.py'))])
        os.set_handle_inheritable(handle,True)
        try:
            self.process=subprocess.Popen(args+['--web-backend',str(handle),str(os.getpid()),str(int(preview))],
                startupinfo=startup,close_fds=True,creationflags=subprocess.CREATE_NO_WINDOW)
        finally:os.set_handle_inheritable(handle,False);child.close()
        self._connection=parent
        try:
            if not parent.poll(25):raise OSError('采集后台启动超时')
            self.existing=bool(recv_json(parent).get('existing'))
        except BaseException:
            # A child that never completes the handshake still owns the
            # single-instance lock; reap it instead of leaving a stuck helper.
            self._abort_startup()
            raise
        if self.existing:return
        threading.Thread(target=self._receive,name='web-backend-pipe',daemon=True).start()

    def _abort_startup(self):
        try:self._connection.close()
        except (OSError,AttributeError):pass
        process=getattr(self,'process',None)
        if process is None:return
        try:
            if process.poll() is None:
                process.terminate();process.wait(timeout=3)
        except (OSError,subprocess.TimeoutExpired):pass

    def _receive(self):
        try:
            while not self.closed:
                message=recv_json(self._connection)
                if 'event' in message:self.events.put(message['event']);continue
                with self._lock:future=self._pending.pop(message.get('id'),None)
                if future:future.put(message)
        except (EOFError,OSError,ValueError):
            self.events.put('backend_closed')
            with self._lock:
                for future in self._pending.values():future.put({'error':'采集后台已退出'})
                self._pending.clear()

    def call(self,command,args=None,timeout=15):
        with self._lock:
            if self.closed:raise OSError('后台已关闭')
            self._serial+=1;number=self._serial;future=queue.Queue(maxsize=1)
            self._pending[number]=future
            try:send_json(self._connection,{'id':number,'command':command,'args':args or {}})
            except Exception:self._pending.pop(number,None);raise
        try:reply=future.get(timeout=timeout)
        except queue.Empty:
            with self._lock:self._pending.pop(number,None)
            raise OSError('后台响应超时，请稍后刷新') from None
        if reply.get('error'):raise OSError(reply['error'])
        return reply.get('result')

    def close(self):
        if self.closed:return
        try:self.call('quit',timeout=3)
        except (OSError,EOFError):pass
        self.closed=True;self._connection.close()
        try:self.process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            # Only the child created here, never a proxy or SSH server process.
            self.process.terminate()
            try:self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:pass
