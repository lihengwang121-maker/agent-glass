"""Script-equivalent Temp and browser-cache cleanup."""
import os
from pathlib import Path
import stat
import sys
import time
import psutil
from cache_cleanup import REPARSE, delete_unlocked, system_temp

LABELS = {'user':'用户 Temp', 'system':'Windows Temp', 'chrome':'Chrome 缓存', 'edge':'Edge 缓存'}
MAX_SCRIPT_SCANNED = 100_000


def _protected_runtime_dir():
    meipass = getattr(sys, '_MEIPASS', None)
    if not meipass:
        return None
    try:
        return os.path.normcase(str(Path(meipass).resolve()))
    except OSError:
        return os.path.normcase(os.path.abspath(str(meipass)))


def _is_protected_temp_entry(category, entry_path, entry_name, is_dir, protected_meipass=None):
    """Never delete PyInstaller onefile extraction dirs (_MEI*) or active AgentGlass lock files."""
    if category not in ('user', 'system'):
        return False
    low = entry_name.lower()
    if is_dir:
        if low.startswith('_mei'):
            return True
        if protected_meipass and os.path.normcase(os.path.abspath(entry_path)) == protected_meipass:
            return True
        return False
    return low.startswith('agentglass-') and low.endswith('.lock')

def running_browsers():
    names = set()
    for proc in psutil.process_iter(['name']):
        try:
            name = (proc.info.get('name') or '').lower()
            if name in ('chrome.exe','msedge.exe'):
                names.add('chrome' if name == 'chrome.exe' else 'edge')
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return names

def _norm_resolved(path: Path) -> str | None:
    try:
        return os.path.normcase(str(path.resolve()))
    except OSError:
        return None


def _is_allowed_user_temp(candidate: Path, profiles: list[Path]) -> bool:
    """Only allow TEMP paths inside a real user's AppData\\Local\\Temp directory."""
    if not candidate.is_absolute():
        return False
    resolved = _norm_resolved(candidate)
    if not resolved:
        return False
    allowed: set[str] = set()
    for profile in profiles:
        norm = _norm_resolved(profile / 'AppData/Local/Temp')
        if norm:
            allowed.add(norm)
    home_temp = _norm_resolved(Path.home() / 'AppData/Local/Temp')
    if home_temp:
        allowed.add(home_temp)
    return resolved in allowed


def script_roots(_users=None, _temp=None, _system=None):
    users = Path(_users) if _users is not None else Path('C:/Users')
    temp_raw = _temp if _temp is not None else os.environ.get('TEMP', '')
    system = Path(_system) if _system is not None else system_temp()
    roots=[]
    try: profiles=[p for p in users.iterdir() if p.is_dir()]
    except OSError: profiles=[]
    for profile in profiles:
        roots.append(('user',profile/'AppData/Local/Temp'))
    if temp_raw and str(temp_raw).strip() not in ('', '.'):
        temp = Path(temp_raw)
        if _is_allowed_user_temp(temp, profiles):
            roots.append(('user', temp))
    roots.append(('system',system))
    for category,subdir in (('chrome','Google/Chrome'),('edge','Microsoft/Edge')):
        for profile in profiles:
            data=profile/'AppData/Local'/subdir/'User Data'
            try: browser_profiles=[p for p in data.iterdir() if p.is_dir() and (p.name=='Default' or p.name.startswith('Profile '))]
            except OSError: browser_profiles=[]
            for bp in browser_profiles:
                roots.extend((category,bp/name) for name in ('Cache','Code Cache','GPUCache'))
            roots.append((category,data/'GPUCache'))
    return roots

def scan_script(*, _roots=None, _running=None):
    running=running_browsers() if _running is None else set(_running)
    protected_meipass=_protected_runtime_dir()
    roots=[]; items=[]; directories=[]; errors=0; seen=set(); scanned=0; incomplete=False
    counts={k:{'count':0,'bytes':0} for k in LABELS}
    for category,path in (script_roots() if _roots is None else _roots):
        if category not in LABELS: raise ValueError('未知清理范围')
        if category in running: continue
        if scanned>=MAX_SCRIPT_SCANNED: incomplete=True; break
        try:
            root=Path(path); info=root.lstat()
            if not stat.S_ISDIR(info.st_mode) or getattr(info,'st_file_attributes',0)&REPARSE:
                errors+=1; continue
            root=root.resolve(strict=True); key=os.path.normcase(str(root))
            if key in seen: continue
            if protected_meipass and key == protected_meipass: continue
            seen.add(key); info=root.stat(); idx=len(roots)
            roots.append({'root':root,'identity':(info.st_dev,info.st_ino),'category':category})
            stack=[root]
            while stack:
                folder=stack.pop()
                try:
                    if os.path.normcase(os.path.abspath(folder)) != os.path.normcase(str(folder.resolve(strict=True))):
                        errors+=1; continue
                    with os.scandir(folder) as entries:
                        for entry in entries:
                            scanned+=1
                            if scanned>MAX_SCRIPT_SCANNED:
                                incomplete=True; stack.clear(); break
                            try:
                                info=os.stat(entry.path,follow_symlinks=False)
                                if getattr(info,'st_file_attributes',0)&REPARSE or stat.S_ISLNK(info.st_mode):
                                    errors+=1; continue
                                is_dir=stat.S_ISDIR(info.st_mode)
                                if _is_protected_temp_entry(category, entry.path, entry.name, is_dir, protected_meipass):
                                    continue
                                relative=str(Path(entry.path).relative_to(root))
                                identity=(info.st_ino,info.st_size,info.st_mtime_ns)
                                if is_dir:
                                    directories.append({'name':relative,'root_index':idx,'identity':(info.st_dev,info.st_ino)})
                                    stack.append(Path(entry.path))
                                elif stat.S_ISREG(info.st_mode) and info.st_ino:
                                    items.append({'name':relative,'size':info.st_size,'identity':identity,'root_index':idx,'category':category})
                                    counts[category]['count']+=1; counts[category]['bytes']+=info.st_size
                            except OSError: errors+=1
                except OSError: errors+=1
        except FileNotFoundError: continue
        except OSError: errors+=1
    return {'roots':roots,'items':items,'directories':directories,'categories':counts,'errors':errors,
            'browser_skipped':sorted(running & {'chrome','edge'}),'incomplete':incomplete}

def execute_script(plan, progress=None, *, _running=None, _delete=None):
    # Check again after the user confirms: never clean a browser that was started meanwhile.
    running=running_browsers() if _running is None else set(_running)
    protected_meipass=_protected_runtime_dir()
    delete=_delete or delete_unlocked
    valid={}; groups={k:{'count':0,'bytes':0,'skipped':0} for k in LABELS}
    skipped=0; count=0; size=0; last_progress=0.0
    for index,entry in enumerate(plan['roots']):
        try:
            st=entry['root'].lstat()
            valid[index]=(entry['category'] not in running and stat.S_ISDIR(st.st_mode)
                          and not getattr(st,'st_file_attributes',0)&REPARSE
                          and (st.st_dev,st.st_ino)==entry['identity'])
        except OSError: valid[index]=False
    def emit(current, force=False):
        nonlocal last_progress
        if not progress: return
        now=time.monotonic()
        if force or now-last_progress>=0.25:
            progress({'count':count,'bytes':size,'skipped':skipped,'categories':groups,
                      'browser_skipped':sorted((running | set(plan['browser_skipped'])) & {'chrome','edge'}),
                      'current':current})
            last_progress=now
    emit('准备清理', True)
    for item in plan['items']:
        entry=plan['roots'][item['root_index']]; group=groups[item['category']]
        target=entry['root']/item['name']
        parts=Path(item['name']).parts
        is_protected=(item['category'] in ('user','system') and (
            any(p.lower().startswith('_mei') for p in parts[:-1])
            or _is_protected_temp_entry(item['category'], str(target), parts[-1] if parts else '', False, protected_meipass)
            or (protected_meipass and os.path.normcase(os.path.abspath(target)).startswith(protected_meipass + os.sep))
        ))
        result=None
        if valid[item['root_index']] and not is_protected:
            try: result=delete(target,time.time(),expected=item['identity'],min_age=None,script_mode=True)
            except OSError: pass
        if result is None: skipped+=1; group['skipped']+=1
        else: count+=1; size+=result; group['count']+=1; group['bytes']+=result
        emit(LABELS.get(item['category'], item['category']))
    # Remove only empty, originally scanned directories, from deepest upward.
    for directory in sorted(plan['directories'],key=lambda d:len(Path(d['name']).parts),reverse=True):
        if not valid[directory['root_index']]: continue
        entry=plan['roots'][directory['root_index']]
        root=entry['root']; path=root/directory['name']
        parts=Path(directory['name']).parts
        if entry['category'] in ('user','system') and any(p.lower().startswith('_mei') for p in parts):
            continue
        try:
            st=path.lstat()
            if ((st.st_dev,st.st_ino)==directory['identity'] and stat.S_ISDIR(st.st_mode)
                and not getattr(st,'st_file_attributes',0)&REPARSE
                and os.path.normcase(os.path.abspath(path))==os.path.normcase(str(path.resolve(strict=True)))):
                path.rmdir()
        except OSError: pass
    emit('完成', True)
    return {'count':count,'bytes':size,'skipped':skipped,'categories':groups,
            'browser_skipped':sorted((running | set(plan['browser_skipped'])) & {'chrome','edge'}),
            'limited':bool(plan.get('incomplete', False))}

def clean_script_now(progress=None, *, _roots=None, _running=None, _delete=None):
    """Walk fixed roots and delete as we go; never build a candidate list first."""
    delete = _delete or delete_unlocked
    protected_meipass = _protected_runtime_dir()
    groups = {key:{'count':0,'bytes':0,'skipped':0} for key in LABELS}
    result = {'count':0,'bytes':0,'skipped':0,'categories':groups,
              'browser_skipped':[],'current':'准备中'}
    seen=set(); last_progress=0; last_browser_check=0; active=set()

    def update(force=False):
        nonlocal last_progress
        now=time.monotonic()
        if progress and (force or now-last_progress>=0.25):
            progress(result); last_progress=now

    def browser_active(category, force=False):
        nonlocal last_browser_check,active
        if category not in ('chrome','edge'): return False
        now=time.monotonic()
        if force or now-last_browser_check>=2:
            active=running_browsers() if _running is None else set(_running()) if callable(_running) else set(_running)
            last_browser_check=now
        if category in active:
            if category not in result['browser_skipped']: result['browser_skipped'].append(category)
            return True
        return False

    for category,path in (script_roots() if _roots is None else _roots):
        if category not in LABELS: raise ValueError('未知清理范围')
        result['current']=LABELS[category];update(True)
        if browser_active(category,True): continue
        try:
            root=Path(path); root_info=root.lstat()
            if not stat.S_ISDIR(root_info.st_mode) or getattr(root_info,'st_file_attributes',0)&REPARSE:
                result['skipped']+=1;groups[category]['skipped']+=1;continue
            root=root.resolve(strict=True);key=os.path.normcase(str(root))
            if key in seen: continue
            if protected_meipass and key == protected_meipass: continue
            seen.add(key);root_identity=(root_info.st_dev,root_info.st_ino)
            stack=[(root,False,None)]
            while stack:
                if browser_active(category): break
                folder,post,folder_identity=stack.pop()
                try:
                    root_now=root.lstat()
                    if ((root_now.st_dev,root_now.st_ino)!=root_identity or
                        getattr(root_now,'st_file_attributes',0)&REPARSE):
                        result['skipped']+=1;groups[category]['skipped']+=1;break
                    if os.path.normcase(os.path.abspath(folder))!=os.path.normcase(str(folder.resolve(strict=True))):
                        result['skipped']+=1;groups[category]['skipped']+=1;continue
                    if post:
                        info=folder.lstat()
                        if ((info.st_dev,info.st_ino)==folder_identity and stat.S_ISDIR(info.st_mode)
                            and not getattr(info,'st_file_attributes',0)&REPARSE):
                            try: folder.rmdir()
                            except OSError: pass
                        continue
                    if folder!=root:
                        info=folder.lstat()
                        if (getattr(info,'st_file_attributes',0)&REPARSE or not stat.S_ISDIR(info.st_mode)
                            or (info.st_dev,info.st_ino)!=folder_identity):
                            result['skipped']+=1;groups[category]['skipped']+=1;continue
                        stack.append((folder,True,folder_identity))
                    with os.scandir(folder) as entries:
                        for entry in entries:
                            if browser_active(category): break
                            try:
                                info=os.stat(entry.path,follow_symlinks=False)
                                if getattr(info,'st_file_attributes',0)&REPARSE or stat.S_ISLNK(info.st_mode):
                                    result['skipped']+=1;groups[category]['skipped']+=1
                                else:
                                    is_dir=stat.S_ISDIR(info.st_mode)
                                    if _is_protected_temp_entry(category, entry.path, entry.name, is_dir, protected_meipass):
                                        result['skipped']+=1;groups[category]['skipped']+=1
                                    elif is_dir:
                                        stack.append((Path(entry.path),False,(info.st_dev,info.st_ino)))
                                    elif stat.S_ISREG(info.st_mode) and info.st_ino:
                                        identity=(info.st_ino,info.st_size,info.st_mtime_ns)
                                        size=delete(Path(entry.path),time.time(),expected=identity,min_age=None,script_mode=True)
                                        if size is None:
                                            result['skipped']+=1;groups[category]['skipped']+=1
                                        else:
                                            result['count']+=1;result['bytes']+=size
                                            groups[category]['count']+=1;groups[category]['bytes']+=size
                                    else:
                                        result['skipped']+=1;groups[category]['skipped']+=1
                            except OSError:
                                result['skipped']+=1;groups[category]['skipped']+=1
                            update()
                except OSError:
                    result['skipped']+=1;groups[category]['skipped']+=1;update()
        except FileNotFoundError: continue
        except OSError:
            result['skipped']+=1;groups[category]['skipped']+=1
    result['current']='完成'; update(True)
    return result
