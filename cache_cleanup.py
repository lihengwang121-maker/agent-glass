"""One-click cleanup of old, unlocked files in the user's Temp directory.

The public entry point takes no path from the web UI.  Only top-level .tmp
files are eligible; links, hidden/system files, and active files are skipped.
"""
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import shutil
import stat
import threading
import time

MIN_AGE_SECONDS = 7 * 24 * 60 * 60
MAX_FILES = 2000
EXCLUDED = ('codex', 'openai', 'chatgpt', 'workbuddy', 'agentglass')
PROTECTED_DIRS = EXCLUDED + ('_mei', 'quotaglass')
REPARSE = 0x400
HIDDEN_SYSTEM = 0x2 | 0x4
_lock = threading.Lock()
MAX_SCANNED = 20000


def user_temp():
    from win32com.shell import shell,shellcon
    local=shell.SHGetFolderPath(0,shellcon.CSIDL_LOCAL_APPDATA,None,0)
    if not local:raise OSError('无法确定当前用户临时目录')
    return Path(local)/'Temp'


def system_temp():
    buffer=ctypes.create_unicode_buffer(32768)
    length=ctypes.windll.kernel32.GetWindowsDirectoryW(buffer,len(buffer))
    if not length or length>=len(buffer):raise OSError('无法确定 Windows 临时目录')
    return Path(buffer.value)/'Temp'


def system_disk_free():
    try:return shutil.disk_usage(system_temp().anchor).free
    except OSError:return None


def eligible(name, info, now, min_age=MIN_AGE_SECONDS):
    attrs = getattr(info, 'st_file_attributes', 0)
    return (name.lower().endswith('.tmp') and
            not any(word in name.lower() for word in EXCLUDED) and
            stat.S_ISREG(info.st_mode) and not stat.S_ISLNK(info.st_mode) and
            not attrs & (REPARSE | HIDDEN_SYSTEM) and
            info.st_mtime <= now - min_age)


class FileTime(ctypes.Structure):
    _fields_ = [('low', wintypes.DWORD), ('high', wintypes.DWORD)]


class FileInfo(ctypes.Structure):
    _fields_ = [('attributes', wintypes.DWORD), ('created', FileTime),
                ('accessed', FileTime), ('modified', FileTime),
                ('volume', wintypes.DWORD), ('size_high', wintypes.DWORD),
                ('size_low', wintypes.DWORD), ('links', wintypes.DWORD),
                ('index_high', wintypes.DWORD), ('index_low', wintypes.DWORD)]


class Disposition(ctypes.Structure):
    _fields_ = [('delete', ctypes.c_ubyte)]


def delete_unlocked(path, now, *, expected=None, min_age=MIN_AGE_SECONDS, script_mode=False):
    """Delete by an exclusive Windows handle after checking its attributes/age.

    This prevents following a file reparse point and avoids deleting a path
    that is replaced after the handle is opened. Failure always means skip.
    """
    api = ctypes.WinDLL('kernel32', use_last_error=True)
    api.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    api.CreateFileW.restype = wintypes.HANDLE
    api.GetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.POINTER(FileInfo)]
    api.GetFileInformationByHandle.restype = wintypes.BOOL
    api.SetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    api.SetFileInformationByHandle.restype = wintypes.BOOL
    api.CloseHandle.argtypes = [wintypes.HANDLE]
    api.GetFinalPathNameByHandleW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    api.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    handle = api.CreateFileW(str(path), 0x10000 | 0x80 | (0x100 if script_mode else 0), 0, None, 3, 0x00200000, None)
    if handle == wintypes.HANDLE(-1).value:
        return None
    try:
        info = FileInfo()
        if not api.GetFileInformationByHandle(handle, ctypes.byref(info)):
            return None
        if info.attributes & (REPARSE | 0x10 | (0 if script_mode else HIDDEN_SYSTEM)) or (not script_mode and info.links != 1):
            return None
        ticks = (info.modified.high << 32) | info.modified.low
        modified = ticks / 10_000_000 - 11644473600
        if min_age is not None and modified > now - min_age:
            return None
        final_path = ctypes.create_unicode_buffer(32768)
        length = api.GetFinalPathNameByHandleW(handle, final_path, len(final_path), 0)
        if not length or length >= len(final_path):
            return None
        final = final_path.value
        if final.startswith('\\\\?\\UNC\\'):
            final = '\\\\' + final[8:]
        elif final.startswith('\\\\?\\'):
            final = final[4:]
        if os.path.normcase(os.path.abspath(final)) != os.path.normcase(os.path.abspath(path)):
            return None
        size = (info.size_high << 32) | info.size_low
        file_id = (info.index_high << 32) | info.index_low
        modified_ns = (ticks - 116444736000000000) * 100
        if expected is not None and (file_id, size, modified_ns) != expected:
            return None
        if script_mode and info.attributes & 1:
            class BasicInfo(ctypes.Structure):
                _fields_ = [('created', ctypes.c_longlong), ('accessed', ctypes.c_longlong),
                            ('modified', ctypes.c_longlong), ('changed', ctypes.c_longlong),
                            ('attributes', wintypes.DWORD)]
            basic = BasicInfo(0, 0, 0, 0, info.attributes & ~1 or 0x80)
            if not api.SetFileInformationByHandle(handle, 0, ctypes.byref(basic), ctypes.sizeof(basic)):
                return None
        disposition = Disposition(1)
        if not api.SetFileInformationByHandle(handle, 4, ctypes.byref(disposition), ctypes.sizeof(disposition)):
            return None
        return size
    finally:
        api.CloseHandle(handle)


def scan_temp(*, min_age=MIN_AGE_SECONDS, _root=None, _now=None):
    """Read-only snapshot; path and identity stay in the Python process."""
    root = Path(_root) if _root is not None else user_temp()
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or getattr(info, 'st_file_attributes', 0) & REPARSE:
        raise OSError('临时目录不可用或是链接，已停止扫描')
    root = root.resolve(strict=True)
    now = time.time() if _now is None else _now
    items = []
    errors = scanned = 0
    incomplete = False
    with os.scandir(root) as entries:
        for entry in entries:
            scanned += 1
            if scanned > MAX_SCANNED:
                incomplete = True
                break
            try:
                info = entry.stat(follow_symlinks=False)
                if not eligible(entry.name, info, now, min_age):
                    continue
                info = os.stat(entry.path, follow_symlinks=False)
                if not info.st_ino or not eligible(entry.name, info, now, min_age):
                    errors += 1
                    continue
                items.append({'name':entry.name,'size':info.st_size,
                              'modified':info.st_mtime,
                              'identity':(info.st_ino,info.st_size,info.st_mtime_ns)})
            except OSError:
                errors += 1
    return {'root':root,'root_identity':(root.stat().st_dev,root.stat().st_ino),
            'min_age':min_age,'items':items,'errors':errors,'incomplete':incomplete}


def scan_selected(categories, *, include_other=False, min_age=86400,
                  _targets=None, _now=None):
    """Scan fixed Temp locations, without traversing links or deleting data."""
    allowed={'user','system'}
    if not categories or any(c not in allowed for c in categories):
        raise ValueError('未知清理范围')
    targets=(_targets if _targets is not None else {
        'user':user_temp(), 'system':system_temp()})
    now=time.time() if _now is None else _now
    roots=[];items=[];errors=0;scanned=0;incomplete=False;seen_roots=set()
    counts={key:{'count':0,'bytes':0} for key in categories}
    for category in dict.fromkeys(categories):
        try:
            root=Path(targets[category]);st=root.lstat()
            if not stat.S_ISDIR(st.st_mode) or getattr(st,'st_file_attributes',0)&REPARSE:
                errors+=1;continue
            root=root.resolve(strict=True)
            normalized=os.path.normcase(str(root))
            if normalized in seen_roots:continue
            seen_roots.add(normalized)
            st=root.stat();idx=len(roots)
            roots.append({'root':root,'root_identity':(st.st_dev,st.st_ino),'category':category})
            stack=[(root,0)]
            while stack:
                folder,depth=stack.pop()
                # A replaced junction must not redirect a recursive scan.
                if os.path.normcase(os.path.abspath(folder))!=os.path.normcase(str(folder.resolve(strict=True))):
                    errors+=1;continue
                try:
                    with os.scandir(folder) as entries:
                        for entry in entries:
                            scanned+=1
                            if scanned>MAX_SCANNED:
                                incomplete=True;stack.clear();break
                            try:
                                info=entry.stat(follow_symlinks=False)
                                attrs=getattr(info,'st_file_attributes',0)
                                if attrs&(REPARSE|HIDDEN_SYSTEM):continue
                                name=entry.name.lower()
                                if stat.S_ISDIR(info.st_mode):
                                    if any(word in name for word in PROTECTED_DIRS):continue
                                    if depth>=12:incomplete=True;continue
                                    stack.append((Path(entry.path),depth+1));continue
                                if (not stat.S_ISREG(info.st_mode) or
                                    any(word in name for word in EXCLUDED) or
                                    (not include_other and not name.endswith('.tmp')) or
                                    info.st_mtime>now-min_age):continue
                                info=os.stat(entry.path,follow_symlinks=False)
                                if (not info.st_ino or not stat.S_ISREG(info.st_mode) or
                                    getattr(info,'st_file_attributes',0)&(REPARSE|HIDDEN_SYSTEM) or
                                    info.st_mtime>now-min_age):
                                    errors+=1;continue
                                relative=Path(entry.path).relative_to(root)
                                items.append({'name':str(relative),'size':info.st_size,'modified':info.st_mtime,
                                    'identity':(info.st_ino,info.st_size,info.st_mtime_ns),'root_index':idx,
                                    'category':category})
                                counts[category]['count']+=1;counts[category]['bytes']+=info.st_size
                            except OSError:errors+=1
                except OSError:errors+=1
                if incomplete and scanned>MAX_SCANNED:break
        except (OSError,KeyError):errors+=1
        if scanned>MAX_SCANNED:break
    return {'roots':roots,'min_age':min_age,'items':items,'errors':errors,
            'incomplete':incomplete,'categories':counts}


def execute_plan(plan, *, _now=None, _delete=None):
    """Delete only the scanned identities, after explicit user confirmation."""
    if not _lock.acquire(blocking=False):
        raise RuntimeError('清理正在进行，请稍候')
    try:
        roots=(plan['roots'] if 'roots' in plan else
               [{'root':plan['root'],'root_identity':plan['root_identity'],'category':'user'}])
        for entry in roots:
            info=entry['root'].lstat()
            if (not stat.S_ISDIR(info.st_mode) or getattr(info,'st_file_attributes',0)&REPARSE
                    or (info.st_dev,info.st_ino)!=entry['root_identity']):
                raise OSError('临时目录已变化，请重新扫描')
        now=time.time() if _now is None else _now
        delete=_delete or delete_unlocked
        count=size=skipped=0
        limited=False
        categories={entry['category']:{'count':0,'bytes':0,'skipped':0} for entry in roots}
        for item in plan['items']:
            if count>=MAX_FILES:
                limited=True
                break
            try:
                entry=roots[item.get('root_index',0)];root=entry['root'];group=categories[entry['category']]
                result=delete(root/item['name'],now,expected=item['identity'],min_age=plan['min_age'])
                if result is None:skipped+=1;group['skipped']+=1
                else:count+=1;size+=result;group['count']+=1;group['bytes']+=result
            except OSError:
                skipped+=1;group['skipped']+=1
        return {'count':count,'bytes':size,'skipped':skipped,'categories':categories,
                'limited':limited or plan['incomplete']}
    finally:
        _lock.release()


def clean_temp(*, _root=None, _delete=delete_unlocked, _now=None):
    """Delete eligible files; private parameters exist only for isolated tests."""
    if not _lock.acquire(blocking=False):
        raise RuntimeError('清理正在进行，请稍候')
    try:
        root = Path(_root) if _root is not None else user_temp()
        info = root.lstat()
        if not stat.S_ISDIR(info.st_mode) or getattr(info, 'st_file_attributes', 0) & REPARSE:
            raise OSError('临时目录不可用或是链接，已停止清理')
        root = root.resolve(strict=True)
        now = time.time() if _now is None else _now
        count = size = skipped = 0
        limited = False
        with os.scandir(root) as entries:
            for entry in entries:
                try:
                    info = entry.stat(follow_symlinks=False)
                    if not eligible(entry.name, info, now):
                        continue
                    # DirEntry.stat on Windows may report st_ino as zero;
                    # os.stat obtains the file identity needed for rechecking.
                    info = os.stat(entry.path, follow_symlinks=False)
                    if not info.st_ino or not eligible(entry.name, info, now):
                        skipped += 1
                        continue
                    if count >= MAX_FILES:
                        limited = True
                        break
                    expected=(info.st_ino, info.st_size, info.st_mtime_ns)
                    deleted = (_delete(root / entry.name, now, expected=expected)
                               if _delete is delete_unlocked else _delete(root / entry.name, now))
                    if deleted is None:
                        skipped += 1
                    else:
                        count += 1
                        size += deleted
                except OSError:
                    skipped += 1
        return {'count': count, 'bytes': size, 'skipped': skipped, 'limited': limited}
    finally:
        _lock.release()
