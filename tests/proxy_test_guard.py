"""Suite-wide backstop: real registry writes, process kills, and Popen are banned.

Discovery imports this before running any test. Unit tests may override with
fake registry/process objects, never with real system mutations.
"""
from unittest.mock import patch, MagicMock


def forbidden(*args, **kwargs):
    raise AssertionError('测试禁止操作真实注册表、进程或界面')


GUARDS = [
    patch('winreg.SetValueEx', side_effect=forbidden),
    patch('win32gui.ShowWindow', side_effect=forbidden),
    patch('app_diagnostics._logger', new=MagicMock()),
    patch('psutil.Process.terminate', side_effect=forbidden),
    patch('psutil.Process.kill', side_effect=forbidden),
    patch('subprocess.Popen', side_effect=forbidden),
]
for guard in GUARDS:
    guard.start()
