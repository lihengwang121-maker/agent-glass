"""Persistent user files and non-destructive first-run SSH migration."""
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import shutil
import uuid
from app_diagnostics import record


def data_root():
    return Path(os.getenv('LOCALAPPDATA',Path.home()))/'QuotaGlass'


@dataclass(frozen=True)
class SSHDataLocation:
    path: Path
    notice: str = ''


def prepare_ssh_data(legacy, destination=None, *, read_only=False):
    legacy=Path(legacy).resolve()
    target=Path(destination) if destination is not None else data_root()/'ssh'
    target=target.resolve()
    if target==legacy or (target/'config.json').is_file():
        return SSHDataLocation(target)
    if read_only:
        if target.is_dir():
            return SSHDataLocation(target)
        if (legacy/'config.json').is_file():
            return SSHDataLocation(legacy)
        return SSHDataLocation(target)
    staging = None
    renamed = False
    try:
        target.parent.mkdir(parents=True,exist_ok=True)
        if not (legacy/'config.json').is_file():
            # Fresh install (or subsequent launches before first SSH edit):
            # never fall back to the legacy/install directory when no legacy config exists.
            target.mkdir(exist_ok=True)
            return SSHDataLocation(target)
        if target.exists():
            raise OSError('目标目录存在但没有完整主配置，未覆盖任何数据')
        staging=target.with_name(target.name+'.migrating-'+uuid.uuid4().hex)
        shutil.copytree(legacy,staging)
        for source in legacy.rglob('*'):
            if source.is_file():
                copied=staging/source.relative_to(legacy)
                if hashlib.sha256(source.read_bytes()).digest()!=hashlib.sha256(copied.read_bytes()).digest():
                    raise OSError('迁移复制校验未通过')
        (staging/'migration.json').write_text(json.dumps({
            'source':str(legacy),'created_at':datetime.now().isoformat(),
            'originals_preserved':True},ensure_ascii=False,indent=2),encoding='utf-8')
        staging.rename(target)
        renamed = True
        record('ssh_data_migrated',outcome='copied_verified')
        return SSHDataLocation(target)
    except OSError as error:
        record('ssh_migration_failed',kind=type(error).__name__)
        return SSHDataLocation(legacy,'SSH 配置迁移未完成，继续使用原目录，原文件未删除。\n'+str(error))
    finally:
        if staging is not None and not renamed and staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
