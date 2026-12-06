"""Independent server configurations and collectors for one floating window."""
import importlib.util
from pathlib import Path
import re
import sys
import uuid

from collector import Collector


WINDOW_KEYS = ('always_on_top', 'floating_opacity', 'hover_opacity', 'snap_to_edge',
               'remember_position', 'window_refresh_seconds', 'window_x', 'window_y')


def isolated_api(source_api, config_path):
    """Load separate module globals so profiles never share paths or mutexes."""
    name = '_ssh_profile_' + uuid.uuid4().hex
    spec = importlib.util.spec_from_file_location(name, source_api.__file__)
    api = importlib.util.module_from_spec(spec)
    sys.modules[name] = api
    try:
        spec.loader.exec_module(api)
        api.APP_DIR = source_api.APP_DIR
        api.configure_runtime(str(config_path))
    except Exception:
        sys.modules.pop(name, None)
        raise
    return api


class Profile:
    def __init__(self, profile_id, api, cfg, backend=None):
        self.id, self.api = profile_id, api
        self.backend = backend or Collector(api, cfg)

    @property
    def cfg(self):
        return self.backend.cfg


class ServerProfiles:
    def __init__(self, api, cfg, primary_backend, start_collectors=True):
        self.api = api
        self.manifest = Path(api.CONFIG_PATH).with_suffix('.servers.json')
        self.directory = Path(api.CONFIG_PATH).with_suffix('.servers')
        self.start_collectors = start_collectors
        self.profiles = [Profile('primary', api, cfg, primary_backend)]
        self.selected_id = 'primary'
        raw = api.read_json(self.manifest) or {}
        for profile_id in raw.get('servers', []) if isinstance(raw.get('servers'), list) else []:
            if not isinstance(profile_id, str) or not re.fullmatch('[0-9a-f]{32}', profile_id):
                continue
            if any(p.id == profile_id for p in self.profiles):
                continue
            path = self.directory/profile_id/'config.json'
            try:
                data = api.read_json(path)
                if data is None:
                    raise ValueError('配置不存在或已损坏')
                cfg = api.normalize_config(data, strict=True)
                other_api = isolated_api(api, path)
                profile = Profile(profile_id, other_api, cfg)
                self.profiles.append(profile)
                if start_collectors:
                    profile.backend.start_workers()
            except (OSError, ValueError) as exc:
                api.log(f'服务器 {profile_id} 未加载：{exc}')
        if raw.get('selected') in {p.id for p in self.profiles}:
            self.selected_id = raw['selected']
        self.view_mode = raw.get('view', 'all' if len(self.profiles) > 1 else 'single')
        if self.view_mode not in ('all', 'single'):
            self.view_mode = 'single'

    @property
    def selected(self):
        return next(p for p in self.profiles if p.id == self.selected_id)

    def _save(self):
        self.api.atomic_write_json(self.manifest, dict(version=1, selected=self.selected_id, view=self.view_mode,
            servers=[p.id for p in self.profiles if p.id != 'primary']))

    def set_view(self, mode):
        if mode not in ('all', 'single'):
            raise ValueError('显示模式不存在')
        previous = self.view_mode
        self.view_mode = mode
        try:
            self._save()
        except OSError:
            self.view_mode = previous
            raise

    def select(self, profile_id):
        if profile_id not in {p.id for p in self.profiles}:
            raise ValueError('服务器不存在')
        previous = self.selected_id
        self.selected_id = profile_id
        try:
            self._save()
        except OSError:
            self.selected_id = previous
            raise
        return self.selected

    def add(self, raw):
        cfg = self.api.normalize_config(raw, strict=True)
        if any(self.api.target_id(cfg) == self.api.target_id(p.cfg) for p in self.profiles):
            raise ValueError('该服务器与已有连接配置相同，请填写第二台的地址或 SSH 别名')
        profile_id = uuid.uuid4().hex
        path = self.directory/profile_id/'config.json'
        self.api.atomic_write_json(path, cfg)
        api = isolated_api(self.api, path)
        profile = Profile(profile_id, api, cfg)
        self.profiles.append(profile)
        previous = self.selected_id
        self.selected_id = profile_id
        try:
            self._save()
        except OSError:
            self.profiles.remove(profile)
            self.selected_id = previous
            profile.backend.close()
            raise
        if self.start_collectors:
            profile.backend.start_workers()
        return profile

    def remove(self, profile_id):
        if profile_id == 'primary':
            raise ValueError('第一台服务器可修改连接设置，保留为默认配置')
        profile = next(p for p in self.profiles if p.id == profile_id)
        old_profiles, old_selected = list(self.profiles), self.selected_id
        self.profiles.remove(profile)
        if self.selected_id == profile_id:
            self.selected_id = 'primary'
        try:
            self._save()
        except OSError:
            self.profiles, self.selected_id = old_profiles, old_selected
            raise
        profile.backend.close()
        sys.modules.pop(profile.api.__name__, None)
        # Keep the config and cache on disk so removing a profile is recoverable.

    def sync_window_preferences(self, cfg):
        for profile in self.profiles:
            raw = profile.api.read_json(profile.api.CONFIG_PATH) or dict(profile.cfg)
            changed = any(raw.get(k) != cfg[k] for k in WINDOW_KEYS)
            if changed:
                raw.update({k: cfg[k] for k in WINDOW_KEYS})
                profile.api.atomic_write_json(profile.api.CONFIG_PATH, raw)
                profile.backend.reload_config()

    def close(self):
        for profile in self.profiles:
            profile.backend.close()
