"""WebView2 floating dashboard with an isolated, unchanged collector backend."""
import sys

if '--web-backend' in sys.argv:
    from web_backend import main
    i=sys.argv.index('--web-backend');handle,parent,preview=map(int,sys.argv[i+1:i+4])
    main(handle,parent,bool(preview));raise SystemExit
if '--quit' in sys.argv:
    from headless_backend import send_pipe_command
    send_pipe_command('quit','AgentGlass-dashboard-local');raise SystemExit

import json
import math
import os
import secrets
from copy import deepcopy
from pathlib import Path
import threading
import time
import webbrowser

ROOT=Path(__file__).resolve().parent
DATA=Path(os.getenv('LOCALAPPDATA',Path.home()))/'QuotaGlass'
PREFS=DATA/'web-ui.json'
ALLOWED_URLS=frozenset({'https://opencode.ai/auth','https://platform.deepseek.com/'})
AUTOSTART_RUN_KEY=r'Software\Microsoft\Windows\CurrentVersion\Run'
AUTOSTART_VALUE='AgentGlass'


def _autostart_command():
    if getattr(sys,'frozen',False):
        return f'"{sys.executable}"'
    exe=Path(sys.executable)
    pythonw=exe.with_name('pythonw.exe')
    runner=str(pythonw if pythonw.is_file() else exe)
    return f'"{runner}" "{Path(__file__).resolve()}"'


def get_autostart():
    if os.name!='nt':
        return False
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,AUTOSTART_RUN_KEY,0,winreg.KEY_READ) as key:
            value,_=winreg.QueryValueEx(key,AUTOSTART_VALUE)
            return bool(isinstance(value,str) and value.strip())
    except OSError:
        return False


def set_autostart(enabled):
    if os.name!='nt':
        raise RuntimeError('开机自启动仅支持 Windows')
    import winreg
    enabled=bool(enabled)
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER,AUTOSTART_RUN_KEY) as key:
        if enabled:
            winreg.SetValueEx(key,AUTOSTART_VALUE,0,winreg.REG_SZ,_autostart_command())
        else:
            try:
                winreg.DeleteValue(key,AUTOSTART_VALUE)
            except FileNotFoundError:
                pass
    return enabled


def load_prefs():
    defaults={'theme':'dark','glass':'acrylic','style':'default','shadePins':['lowest','ssh'],'expanded':{'codex':True}}
    try:
        raw=json.loads(PREFS.read_text(encoding='utf-8'))
        if isinstance(raw,dict):
            clean={k:v for k,v in raw.items() if k in
                {'theme','glass','style','shadePins','expanded','server','serverExpanded','compact','beforeCompact','opacity','geometry',
                 'detailHeight','compactHeight','tokenView','windowMode','popoverTab','popoverExpanded',
                 'mainGeometry','floatGeometry','mainLayoutInit','floatStripReady','startMinimized','notifications'}}
            # A hand-edited or truncated file must not reach the page as a
            # wrong type: the front end writes booleans into these maps.
            if clean.get('theme') not in ('dark','light'):clean.pop('theme',None)
            if clean.get('glass') not in ('liquid','acrylic','mica','solid'):clean.pop('glass',None)
            if clean.get('style') not in ('default','aurora','bento'):clean.pop('style',None)
            if 'shadePins' in clean:
                pins=clean['shadePins']
                valid_pins=('tokens','lowest','deepseek','ssh')
                if not isinstance(pins,list) or len(pins)!=2 or len(set(pins))!=2 or any(p not in valid_pins for p in pins):
                    clean.pop('shadePins',None)
            if clean.get('tokenView')=='day':clean['tokenView']='agent'
            if clean.get('tokenView') not in ('agent','model'):clean.pop('tokenView',None)
            if clean.get('windowMode') not in ('main','float'):clean.pop('windowMode',None)
            if clean.get('popoverTab') not in ('agent','quotas','usage','ssh'):clean.pop('popoverTab',None)
            for key in ('expanded','serverExpanded','beforeCompact','popoverExpanded'):
                if key in clean:
                    value=clean[key]
                    if isinstance(value,dict):
                        clean[key]={k:v for k,v in value.items()
                                    if isinstance(k,str) and type(v) is bool}
                    else:clean.pop(key)
            for key in ('geometry','mainGeometry','floatGeometry'):
                if key in clean and not isinstance(clean[key],dict):clean.pop(key)
            for key in ('compact','mainLayoutInit','floatStripReady','startMinimized','notifications'):
                if key in clean and type(clean[key]) is not bool:clean.pop(key)
            if 'server' in clean and clean['server'] is not None and not isinstance(clean['server'],str):
                clean.pop('server')
            if 'opacity' in clean and (type(clean['opacity']) is not int or not 0<=clean['opacity']<=100):clean.pop('opacity')
            for key in ('detailHeight','compactHeight'):
                if key in clean and (type(clean[key]) is not int or not 260<=clean[key]<=1000):clean.pop(key)
            defaults.update(clean)
    except (OSError,ValueError):pass
    return defaults


def window_size(geometry,default=(460,720)):
    """Clamp persisted geometry; a bad value falls back instead of aborting start."""
    if not isinstance(geometry,dict):geometry={}
    def number(key,fallback,low,high):
        raw=geometry.get(key,fallback)
        if isinstance(raw,bool):return max(low,min(high,fallback))
        try:
            f=float(raw)
            if not math.isfinite(f):value=fallback
            else:value=int(f)
        except (TypeError,ValueError,OverflowError):value=fallback
        return max(low,min(high,value))
    return number('width',default[0],350,1000),number('height',default[1],260,1000)


class Bridge:
    def __init__(self,backend,preview=False,initial_mode=None):
        self._backend=backend;self._window=None;self._quitting=False;self._preview=preview
        self._visible=True
        self._prefs=load_prefs();self._prefs_lock=threading.Lock();self._native_refs=()
        saved_mode=self._prefs.get('windowMode')
        if initial_mode in ('main','popover','float'):
            self._mode=initial_mode
        elif not preview and saved_mode=='float':
            self._mode='float'
        else:
            self._mode='main'
        self._cleanup_lock=threading.Lock();self._cleanup_plan=None
        self._cleanup_status={'state':'idle'}

    def snapshot(self):
        result=self._backend.call('snapshot')
        with self._prefs_lock:result['prefs']=dict(self._prefs)
        result['mode']=self._mode
        return result

    def set_mode(self,mode,height=None):
        if mode not in ('main','popover','float'):raise ValueError('无效窗口模式')
        if height is not None:
            if type(height) is not int or not 260<=height<=1000:raise ValueError('无效窗口高度')
        self._mode=mode
        if mode in ('main','float'):
            with self._prefs_lock:
                self._prefs['windowMode']=mode
                self._save()
        if self._window is not None:
            from web_native import set_window_mode
            set_window_mode(self._window,mode,height=height)
        return {'mode':self._mode}

    def set_visible(self,visible):
        """Show/hide the HTML window and tell the collector and page what is on screen."""
        visible=bool(visible)
        self._visible=visible
        if visible:
            with self._prefs_lock:
                if self._prefs.get('opacity',100)==0:
                    self._prefs['opacity']=100
                    self._save()
                    from web_native import set_window_opacity
                    set_window_opacity(self._window,100)
            self._window.show()
        else:self._window.hide()
        if self._window is not None:
            from web_native import set_window_visible_js
            set_window_visible_js(self._window,visible)
        try:self._backend.call('visibility',{'visible':visible},timeout=3)
        except (OSError,EOFError):pass

    def _save(self):
        if self._preview:
            return
        DATA.mkdir(exist_ok=True)
        temp=PREFS.with_name(f'{PREFS.name}.{os.getpid()}.{threading.get_ident()}.tmp')
        try:
            temp.write_text(json.dumps(self._prefs,ensure_ascii=False),encoding='utf-8')
            temp.replace(PREFS)
        finally:
            try:
                if temp.exists():temp.unlink()
            except OSError:pass

    def action(self,command,args=None):
        args=args or {}
        if not isinstance(args,dict):raise ValueError('无效参数')
        if command in ('cleanup_start','cleanup_status'):
            if args:raise ValueError('清理不接受路径或其他参数')
            if self._preview:raise ValueError('预览模式不会清理文件')
            with self._cleanup_lock:
                if command=='cleanup_status':return deepcopy(self._cleanup_status)
                if self._cleanup_status['state']=='running':return deepcopy(self._cleanup_status)
                self._cleanup_plan=None
                self._cleanup_status={'state':'running','count':0,'bytes':0,'skipped':0,'current':'准备中'}
                def worker():
                    def update(value):
                        with self._cleanup_lock:self._cleanup_status={'state':'running',**deepcopy(value)}
                    try:
                        from script_cleanup import clean_script_now
                        from cache_cleanup import system_disk_free
                        result=clean_script_now(update)
                        result['system_free_bytes']=system_disk_free()
                        with self._cleanup_lock:self._cleanup_status={'state':'done',**deepcopy(result)}
                    except Exception as exc:
                        with self._cleanup_lock:
                            self._cleanup_status['state']='error';self._cleanup_status['error']=str(exc)
                threading.Thread(target=worker,name='temp-cleanup',daemon=True).start()
                return deepcopy(self._cleanup_status)
        if command in ('cleanup_scan','cleanup_page','cleanup','cleanup_execute_start'):
            allowed=({'age','categories','include_other','mode'} if command=='cleanup_scan' else
                     {'token','offset'} if command=='cleanup_page' else {'token'})
            if set(args)-allowed:raise ValueError('清理不接受路径或其他参数')
            if self._preview:raise ValueError('预览模式不会清理文件')
            from cache_cleanup import scan_selected,execute_plan,system_disk_free
            with self._cleanup_lock:
                if self._cleanup_status['state']=='running':raise ValueError('清理正在进行，请稍候')
                if command=='cleanup_scan':
                    if args.get('mode') == 'script':
                        if set(args) != {'mode'}:raise ValueError('无效的清理范围')
                        from script_cleanup import scan_script
                        self._cleanup_plan=None
                        plan=scan_script();token=secrets.token_urlsafe(24)
                        self._cleanup_plan=(token,time.monotonic(),plan,'script')
                        items=plan['items']
                        return {'token':token,'count':len(items),'bytes':sum(x['size'] for x in items),
                                'items':[{'name':str(plan['roots'][x['root_index']]['root']/x['name']),'size':x['size'],'category':x['category']} for x in items[:100]],
                                'omitted':max(0,len(items)-100),'categories':plan['categories'],
                                'system_free_bytes':system_disk_free(),'errors':plan['errors'],
                                'browser_skipped':plan['browser_skipped'],'incomplete':bool(plan.get('incomplete',False))}
                    if 'mode' in args:raise ValueError('无效的清理模式')
                    age=args.get('age','day')
                    if age!='day':raise ValueError('无效的时间范围')
                    categories=args.get('categories',['user'])
                    include_other=args.get('include_other',False)
                    if (not isinstance(categories,list) or not categories or
                            any(c not in ('user','system') for c in categories) or
                            type(include_other) is not bool):raise ValueError('无效的清理范围')
                    self._cleanup_plan=None
                    plan=scan_selected(categories,include_other=include_other,min_age=86400)
                    token=secrets.token_urlsafe(24)
                    self._cleanup_plan=(token,time.monotonic(),plan)
                    items=plan['items']
                    return {'token':token,'count':len(items),'bytes':sum(x['size'] for x in items),
                            'items':[{'name':x['name'],'size':x['size'],'modified':x['modified'],
                                      'category':x['category']} for x in items],
                            'categories':plan['categories'],
                            'system_free_bytes':system_disk_free(),
                            'errors':plan['errors'],'incomplete':plan['incomplete']}
                pending=self._cleanup_plan
                token=args.get('token')
                if (not pending or not isinstance(token,str) or
                    not secrets.compare_digest(token,pending[0]) or time.monotonic()-pending[1]>300):
                    self._cleanup_plan=None
                    raise ValueError('扫描结果已失效，请重新扫描')
                if command=='cleanup_page':
                    offset=args.get('offset')
                    if len(pending)<4 or pending[3]!='script' or type(offset) is not int or offset<0:
                        raise ValueError('无效的文件列表')
                    plan=pending[2];items=plan['items'][offset:offset+100]
                    return {'items':[{'name':str(plan['roots'][x['root_index']]['root']/x['name']),
                                     'size':x['size'],'category':x['category']} for x in items],
                            'total':len(plan['items'])}
                self._cleanup_plan=None
                if command=='cleanup_execute_start':
                    plan_to_run=pending[2];is_script=len(pending)>3 and pending[3]=='script'
                    self._cleanup_status={'state':'running','count':0,'bytes':0,'skipped':0,'current':'准备清理'}
                    def exec_worker():
                        def update(value):
                            with self._cleanup_lock:self._cleanup_status={'state':'running',**deepcopy(value)}
                        try:
                            if is_script:
                                from script_cleanup import execute_script
                                result=execute_script(plan_to_run,progress=update)
                            else:
                                result=execute_plan(plan_to_run)
                            result['system_free_bytes']=system_disk_free()
                            with self._cleanup_lock:self._cleanup_status={'state':'done',**deepcopy(result)}
                        except Exception as exc:
                            with self._cleanup_lock:
                                self._cleanup_status['state']='error';self._cleanup_status['error']=str(exc)
                    threading.Thread(target=exec_worker,name='temp-cleanup-exec',daemon=True).start()
                    return deepcopy(self._cleanup_status)
                if len(pending)>3 and pending[3]=='script':
                    from script_cleanup import execute_script
                    result=execute_script(pending[2])
                else:result=execute_plan(pending[2])
                result['system_free_bytes']=system_disk_free()
                return result
        if command=='hide':self.set_visible(False);return True
        if command=='quit':self._quitting=True;self._window.destroy();return True
        if command in ('drag','resize'):
            from web_native import native_drag,HT
            edge=args.get('edge') if command=='resize' else None
            if command=='resize' and edge not in HT:raise ValueError('无效缩放方向')
            pointer={k:float(args[k]) for k in ('x','y')} if 'x' in args and 'y' in args else None
            if pointer and any(not 0<=v<=4096 for v in pointer.values()):raise ValueError('无效拖动坐标')
            native_drag(self._window,edge,pointer);return True
        if command=='opacity':
            value=args.get('value')
            commit=args.get('commit',True)
            if type(value) is not int or not 0<=value<=100 or type(commit) is not bool:
                raise ValueError('无效不透明度')
            from web_native import set_window_opacity
            set_window_opacity(self._window,value)
            if commit:
                with self._prefs_lock:
                    self._prefs['opacity']=value;self._save()
            return True
        if command=='prefs':
            allowed={'theme','glass','style','shadePins','expanded','server','serverExpanded','compact','beforeCompact','opacity',
                     'detailHeight','compactHeight','tokenView','windowMode','popoverTab','popoverExpanded',
                     'mainLayoutInit','startMinimized','notifications'}
            updates={k:v for k,v in args.items() if k in allowed}
            if 'theme' in updates and updates['theme'] not in ('dark','light'):raise ValueError('未知主题')
            if 'glass' in updates and updates['glass'] not in ('liquid','acrylic','mica','solid'):raise ValueError('未知玻璃质感')
            if 'style' in updates and updates['style'] not in ('default','aurora','bento'):raise ValueError('未知界面风格')
            if 'shadePins' in updates:
                pins=updates['shadePins']
                valid_pins=('tokens','lowest','deepseek','ssh')
                if not isinstance(pins,list) or len(pins)!=2 or len(set(pins))!=2 or any(p not in valid_pins for p in pins):
                    raise ValueError('悬浮条固定指标需选择 2 项')
            if 'tokenView' in updates and updates['tokenView'] not in ('agent','model'):raise ValueError('未知 Tokens 视图')
            if 'windowMode' in updates and updates['windowMode'] not in ('main','float'):raise ValueError('无效窗口模式')
            if 'popoverTab' in updates and updates['popoverTab'] not in ('agent','quotas','usage','ssh'):raise ValueError('未知页签')
            for flag in ('mainLayoutInit','startMinimized','notifications'):
                if flag in updates and type(updates[flag]) is not bool:raise ValueError('无效开关参数')
            if 'opacity' in updates and (type(updates['opacity']) is not int or not 0<=updates['opacity']<=100):
                raise ValueError('无效不透明度')
            for key in ('expanded','serverExpanded','beforeCompact','popoverExpanded'):
                if key in updates and (not isinstance(updates[key],dict) or
                    any(type(v) is not bool for v in updates[key].values())):raise ValueError('无效展开状态')
            for key in ('detailHeight','compactHeight'):
                if key in updates and (type(updates[key]) is not int or not 260<=updates[key]<=1000):raise ValueError('无效窗口高度')
            if 'opacity' in updates:
                from web_native import set_window_opacity
                set_window_opacity(self._window,updates['opacity'])
            with self._prefs_lock:
                self._prefs.update(updates);self._save()
                glass=self._prefs.get('glass','acrylic')
                theme=self._prefs.get('theme','dark')
            if 'glass' in updates or 'theme' in updates:
                from web_native import set_window_glass
                set_window_glass(self._window,glass,theme)
            if 'notifications' in updates:
                try:self._backend.call('notifications',{'enabled':updates['notifications']},timeout=3)
                except (OSError,EOFError):pass
            return True
        if command=='autostart_get':
            return {'enabled':get_autostart(),'preview':self._preview}
        if command=='autostart_set':
            if self._preview:raise ValueError('预览模式不修改开机自启动')
            enabled=args.get('enabled')
            if type(enabled) is not bool:raise ValueError('无效自启动参数')
            return {'enabled':set_autostart(enabled)}
        if command=='open_url':
            url=args.get('url')
            if url not in ALLOWED_URLS:raise ValueError('不允许打开此链接')
            webbrowser.open(url)
            return True
        if command=='pick_ssh_key':
            from web_native import pick_ssh_key_file
            return {'path':pick_ssh_key_file(self._window)}
        if command=='set_mode':
            if set(args)-{'mode','height'}:raise ValueError('无效模式参数')
            return self.set_mode(args.get('mode'),args.get('height'))
        if command=='set_shade':
            shaded=args.get('shaded')
            if type(shaded) is not bool:raise ValueError('无效折叠状态')
            from web_native import set_window_shade
            set_window_shade(self._window,shaded)
            return {'shaded':shaded}
        if command=='fit':
            height=max(260,min(1000,int(args.get('height',560))))
            from web_native import set_window_fit
            if not set_window_fit(self._window,height):
                self._window.resize(self._window.width,height)
            return True
        if command not in ('refresh','settings','ssh_edit','credentials_status','save_credentials','ssh_get','ssh_save','ssh_remove','ssh_check'):
            raise ValueError('未知操作')
        if self._preview and command in ('save_credentials','ssh_save','ssh_remove'):
            raise ValueError('预览模式不修改正式配置')
        if command=='refresh':
            if set(args)-{'source'}:raise ValueError('无效刷新参数')
            if 'source' in args and args['source'] is not None and args['source'] not in ('codex','opencode','deepseek','antigravity_quota','tokens'):
                raise ValueError('不支持的刷新来源')
        if command=='ssh_check':
            if set(args)!={'id'} or not isinstance(args.get('id'),str) or not args['id']:
                raise ValueError('无效服务器参数')
        if command in ('settings','ssh_edit') and 'theme' not in args:
            with self._prefs_lock:
                args={**args,'theme':self._prefs.get('theme','dark')}
        return self._backend.call(command,args)


def main():
    import ctypes
    ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    from web_rpc import Backend
    preview='--preview' in sys.argv
    backend=Backend(preview)
    if backend.existing:return
    import webview
    initial_mode='popover' if preview and '--popover' in sys.argv else ('float' if preview and '--float' in sys.argv else None)
    bridge=Bridge(backend,preview=preview,initial_mode=initial_mode)
    prefs=bridge._prefs
    if prefs.get('notifications') is False:
        try:backend.call('notifications',{'enabled':False},timeout=3)
        except (OSError,EOFError):pass
    start_hidden=(not preview) and bool(prefs.get('startMinimized'))
    if bridge._mode=='float':
        raw_float=prefs.get('floatGeometry') if prefs.get('floatStripReady') else None
        float_geom=dict(raw_float) if isinstance(raw_float,dict) else {}
        if not isinstance(float_geom.get('width'),int) or float_geom.get('width',0)>440:
            float_geom['width']=385
        width,height=window_size(float_geom,default=(385,700))
    elif bridge._mode=='popover':
        width,height=(420,460)
    else:
        width,height=window_size(prefs.get('mainGeometry'),default=(860,620))
    title='汪汪工作台 · 拖动测试' if preview and '--move-preview' in sys.argv else '汪汪工作台'
    bg_color = (
        '#0b1026' if prefs.get('style')=='aurora'
        else '#f4f4f5' if (prefs.get('style')=='bento' and prefs.get('theme')=='light')
        else '#1b1c20' if prefs.get('theme')!='light'
        else '#f2f2f5'
    )
    window=webview.create_window(title,str(ROOT/'web_assets/index.html'),js_api=bridge,
        width=width,height=height,min_size=(350,260),frameless=True,easy_drag=False,
        resizable=True,shadow=True,on_top=(bridge._mode!='main'),background_color=bg_color,
        text_select=True)
    bridge._window=window
    webview.settings['DRAG_REGION_SELECTOR']='.native-drag-disabled'
    webview.settings['ALLOW_DOWNLOADS']=False
    webview.settings['ALLOW_FILE_URLS']=False
    webview.settings['OPEN_EXTERNAL_LINKS_IN_BROWSER']=False
    from web_native import install
    window.events.shown+=lambda:install(window,bridge,ROOT/'quota_glass.ico',start_hidden=start_hidden)
    def closing():
        if not bridge._quitting:bridge.set_visible(False);return False
    window.events.closing+=closing
    def health():
        if '--web-health' not in sys.argv:return
        idx=sys.argv.index('--web-health')
        raw_path=sys.argv[idx+1] if idx+1<len(sys.argv) and not sys.argv[idx+1].startswith('--') else ''
        path=Path(raw_path) if raw_path else Path(os.getenv('TEMP') or DATA)/'agentglass_health.json'
        deadline=time.monotonic()+40
        try:
            while time.monotonic()<deadline:
                if window.evaluate_js('Boolean(window.workbench && window.workbench.ready)'):break
                time.sleep(.3)
            if preview and '--move-preview' in sys.argv:
                window.evaluate_js("document.querySelector('.brand h1').textContent='拖动测试';document.querySelector('.brand p').textContent='隔离预览 · 不影响正式版'")
            time.sleep(3)
            result=window.evaluate_js('window.workbench.verify()')
            if preview and '--gesture-bridge-test' in sys.argv:
                # Test-only: prove native mouse gestures do not rely on the
                # general asynchronous pywebview action bridge.
                result['action_bridge_disabled']=bool(window.evaluate_js(
                    "window.pywebview.api.action=()=>Promise.reject(new Error('test bridge disabled'));true"))
            if '--dpi-check' in sys.argv:
                from System import Action
                import win32api,win32gui,win32con
                hwnd=int(window.native.Handle.ToInt64())
                original=win32gui.GetWindowRect(hwnd);records=[]
                try:
                    monitors=[win32api.GetMonitorInfo(m[0])['Work'] for m in win32api.EnumDisplayMonitors()]
                    for bounds in monitors*3+monitors[:1]:
                        x,y=bounds[0]+35,bounds[1]+35
                        def move(x=x,y=y):win32gui.SetWindowPos(hwnd,0,x,y,0,0,win32con.SWP_NOSIZE|win32con.SWP_NOZORDER|win32con.SWP_NOACTIVATE)
                        window.native.Invoke(Action(move));time.sleep(.8)
                        records.append(window.evaluate_js('({width:innerWidth,height:innerHeight,dpr:devicePixelRatio})'))
                finally:
                    window.native.Invoke(Action(lambda:win32gui.SetWindowPos(hwnd,0,original[0],original[1],0,0,win32con.SWP_NOSIZE|win32con.SWP_NOZORDER|win32con.SWP_NOACTIVATE)))
                    time.sleep(1)
                result['dpi_records']=records
                result['dpi_size_stable']=all(max(r[k] for r in records)-min(r[k] for r in records)<=1 for k in ('width','height'))
            result['backend_alive']=backend.process.poll() is None
            result['engine']='WebView2';result['real_proxy_toggled']=False
            path.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
        finally:
            if '--keep-open' not in sys.argv:
                bridge._quitting=True;window.destroy()
    window.events.loaded+=lambda:threading.Thread(target=health,daemon=True).start()
    try:webview.start(gui='edgechromium',http_server=True,private_mode=True,
        storage_path=str(DATA/('webview2-preview' if preview else 'webview2')),icon=str(ROOT/'quota_glass.ico'))
    finally:backend.close()


if __name__=='__main__':main()
