"""Bounded, local diagnostics. No credentials, proxy URIs or node data."""
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import threading

_logger = None
_lock = threading.Lock()


def record(event, **fields):
    global _logger
    try:
        with _lock:
            if _logger is None:
                folder = Path(os.getenv('LOCALAPPDATA', Path.home()))/'QuotaGlass'/'logs'
                folder.mkdir(parents=True, exist_ok=True)
                handler = RotatingFileHandler(folder/'reliability.log', maxBytes=256*1024,
                                              backupCount=2, encoding='utf-8')
                handler.setFormatter(logging.Formatter('%(asctime)s %(message)s'))
                _logger = logging.getLogger('agentglass.reliability')
                _logger.setLevel(logging.INFO)
                _logger.propagate = False
                _logger.addHandler(handler)
            # Callers pass enum-like stage/type names and simple counters only.
            safe = ' '.join(f'{k}={str(v)[:120]}' for k,v in fields.items()
                            if k in {'stage','kind','pid','elapsed','command','outcome','count'})
            _logger.info('%s %s', event, safe)
    except (OSError, ValueError):
        pass
