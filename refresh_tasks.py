"""One worker per source; a blocked online reader cannot block local refreshes."""
import threading


class RefreshTasks:
    def __init__(self,result,finished):
        self.result=result;self.finished=finished
        self._active=set();self._lock=threading.Lock();self._closed=False

    @property
    def active(self):
        with self._lock:return set(self._active)

    def request(self,readers):
        for source,reader in readers.items():
            with self._lock:
                if self._closed or source in self._active:continue
                self._active.add(source)
            def run(key=source,fetch=reader):
                try:
                    try:data,error=fetch(),''
                    except Exception as exc:data,error=None,str(exc)
                    if not self._closed:self.result(key,data,error)
                finally:
                    with self._lock:self._active.discard(key)
                    if not self._closed:self.finished(key)
            try:threading.Thread(target=run,name='refresh-'+source,daemon=True).start()
            except Exception:
                with self._lock:self._active.discard(source)
                raise

    def close(self):
        with self._lock:self._closed=True
