"""Daily token counts from local Codex, ZCode, OpenCode, and Harness records."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import threading
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path

import zstandard

from harness_stats import HarnessTokenReader
from workbuddy_stats import WorkBuddyReader
from antigravity_stats import AntigravityReader

SOURCE_NAMES = {
    'codex': 'Codex',
    'workbuddy': 'WorkBuddy',
    'zcode': 'ZCode',
    'opencode_agent': 'OpenCode',
    'harness': 'DeepSeek Harness',
    'antigravity': '反重力',
}


def _db_signature(path: Path) -> tuple[int, int, int, int]:
    st = path.stat()
    wal = path.with_name(path.name + '-wal')
    ws = wal.stat() if wal.exists() else None
    return (st.st_mtime_ns, st.st_size, ws.st_mtime_ns if ws else 0, ws.st_size if ws else 0)

@dataclass(frozen=True)
class DayTokens:
    day: date
    codex: int = 0
    opencode: int = 0
    deepseek: int = 0
    harness: int = 0
    workbuddy: int = 0
    antigravity: int = 0
    models: tuple = ()
    zcode: int = 0

    @property
    def total(self) -> int:
        return self.codex + self.opencode + self.deepseek + self.harness + self.workbuddy + self.antigravity

    @property
    def opencode_agent(self) -> int:
        return self.opencode - self.zcode + self.deepseek


@dataclass(frozen=True)
class DailyTokenStats:
    days: tuple[DayTokens, ...]
    codex_available: bool
    opencode_available: bool
    opencode_error: str = ""
    opencode_scope: str = ""
    harness_available: bool = False
    harness_error: str = ""
    workbuddy_available: bool = False
    workbuddy_error: str = ""
    antigravity_available: bool = False
    antigravity_error: str = ""
    last_active: tuple[tuple[str, float], ...] = ()
    codex_error: str = ""

    @property
    def today(self) -> DayTokens:
        return self.days[0]


def _nonnegative_int(value: object) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError, OverflowError):
        return 0


def _codex_session_files(codex_home: Path) -> tuple[bool, list[Path]]:
    sessions = codex_home / "sessions"
    archived = codex_home / "archived_sessions"
    available = sessions.is_dir() or archived.is_dir()
    if not available:
        return False, []
    candidates: list[tuple[int, Path]] = []
    if sessions.is_dir():
        for path in sessions.glob("*/*/*/rollout-*.jsonl*"):
            candidates.append((1, path))
    if archived.is_dir():
        for pattern in ("rollout-*.jsonl*", "*/*/*/rollout-*.jsonl*"):
            for path in archived.glob(pattern):
                candidates.append((0, path))
    selected: dict[str, tuple[tuple[int, int], Path]] = {}
    for dir_prio, path in candidates:
        name = path.name
        if name.endswith(".jsonl.zst"):
            stem, ext_prio = name[:-10], 0
        elif name.endswith(".jsonl"):
            stem, ext_prio = name[:-6], 1
        else:
            continue
        if not path.is_file():
            continue
        score = (dir_prio, ext_prio)
        prev = selected.get(stem)
        if prev is None or score > prev[0]:
            selected[stem] = (score, path)
    return True, [item[1] for item in selected.values()]


def _iter_codex_lines(path: Path):
    if path.suffix == ".zst":
        with path.open("rb") as raw:
            with zstandard.ZstdDecompressor().stream_reader(raw, read_across_frames=True) as decompressed:
                for line in io.BufferedReader(decompressed):
                    yield line
        return
    with path.open("rb") as stream:
        for line in stream:
            yield line


def _parse_codex_lines(lines, counts: Counter[date], models: Counter, previous: int | None, model: str):
    for line in lines:
        if b'"token_count"' not in line and b'"turn_context"' not in line:
            continue
        try:
            event = json.loads(line)
            payload = event.get("payload") or {}
            if event.get('type') == 'turn_context':
                current=payload.get('model')
                model=current.strip()[:120] if isinstance(current,str) and current.strip() else 'Codex 未标明模型'
                continue
            if payload.get("type") != "token_count":
                continue
            info = payload.get("info") or {}
            cumulative = (info.get("total_token_usage") or {}).get("total_tokens")
            last = (info.get("last_token_usage") or {}).get("total_tokens")
            if cumulative is not None:
                cumulative = _nonnegative_int(cumulative)
                # A resumed thread can begin with a large cumulative total.
                # The first event contributes only its last request.
                amount = _nonnegative_int(last) if previous is None else max(0, cumulative - previous)
                previous = cumulative
            else:
                amount = _nonnegative_int(last)
            if not amount:
                continue
            stamp = datetime.fromisoformat(event["timestamp"].replace("Z", "+00:00"))
            day=stamp.astimezone().date()
            counts[day] += amount
            models[(day,model)] += amount
        except (ValueError, TypeError, KeyError, AttributeError):
            continue
    return previous, model


def _codex_detail(path: Path):
    counts: Counter[date] = Counter()
    models = Counter()
    _parse_codex_lines(_iter_codex_lines(path), counts, models, None, 'Codex 未标明模型')
    return counts, models


def _codex_detail_incremental(path: Path, cached: tuple | None, mtime_ns: int, size: int):
    """Incrementally parse appended complete lines for uncompressed .jsonl files."""
    if path.suffix == ".zst":
        if cached is not None and cached[0] == mtime_ns and cached[1] == size:
            return cached
        counts, detail = _codex_detail(path)
        return (mtime_ns, size, size, b"", None, 'Codex 未标明模型', counts, detail, counts, detail)

    if cached is not None and cached[0] == mtime_ns and cached[1] == size:
        return cached

    with path.open("rb") as stream:
        head = stream.read(64)
        if (
            cached is not None
            and len(cached) == 10
            and cached[3]
            and size >= cached[2]
            and head.startswith(cached[3])
        ):
            offset = cached[2]
            previous = cached[4]
            model = cached[5]
            base_counts = Counter(cached[6])
            base_detail = Counter(cached[7])
            header_sig = cached[3]
            stream.seek(offset)
        else:
            offset = 0
            previous = None
            model = 'Codex 未标明模型'
            base_counts = Counter()
            base_detail = Counter()
            header_sig = head
            stream.seek(0)

        complete_lines = []
        trailing_line = b""
        while True:
            line = stream.readline()
            if not line:
                break
            if not line.endswith(b"\n"):
                trailing_line = line
                break
            offset += len(line)
            complete_lines.append(line)
        if complete_lines:
            previous, model = _parse_codex_lines(complete_lines, base_counts, base_detail, previous, model)
        if trailing_line:
            ret_counts = Counter(base_counts)
            ret_detail = Counter(base_detail)
            _parse_codex_lines([trailing_line], ret_counts, ret_detail, previous, model)
        else:
            ret_counts = base_counts
            ret_detail = base_detail
    return (mtime_ns, size, offset, header_sig, previous, model, base_counts, base_detail, ret_counts, ret_detail)

def _codex_events(path: Path) -> Counter[date]:
    return _codex_detail(path)[0]


def _opencode_tokens(data: dict) -> int:
    tokens = data.get("tokens") or {}
    if not isinstance(tokens, dict):
        return 0
    total = _nonnegative_int(tokens.get("total"))
    if total:
        return total
    cache = tokens.get("cache") or {}
    if not isinstance(cache, dict):
        cache = {}
    # OpenCode stores uncached input, output excluding reasoning, reasoning,
    # and cache reads/writes as separate buckets.
    return sum(_nonnegative_int(item) for item in (
        tokens.get("input"), tokens.get("output"), tokens.get("reasoning"),
        cache.get("read"), cache.get("write"),
    ))


def _opencode_events(path: Path, first_day: date, models=None) -> tuple[Counter[date], Counter[date]]:
    go: Counter[date] = Counter()
    deepseek: Counter[date] = Counter()
    cutoff = int(datetime.combine(first_day, time.min).astimezone().timestamp() * 1000)
    connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=3)
    try:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        table = "session_message" if "session_message" in tables else "message" if "message" in tables else None
        if table is None:
            raise RuntimeError("OpenCode 数据库没有消息记录")
        fields = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
        if not {"time_created", "data"}.issubset(fields):
            raise RuntimeError("OpenCode 消息记录格式未知")
        event_time = "COALESCE(time_updated, time_created)" if "time_updated" in fields else "time_created"
        sql = f"SELECT {event_time}, data FROM {table} WHERE {event_time} >= ?"
        if "type" in fields:
            sql += " AND type = 'assistant'"
        for stamp, raw in connection.execute(sql, (cutoff,)):
            try:
                record = json.loads(raw)
                if ("type" not in fields and record.get("role") != "assistant") or not record.get("agent"):
                    continue
                finished = (record.get("time") or {}).get("completed")
                if isinstance(finished, (int, float)) and finished > 0:
                    stamp = finished
                if stamp < cutoff:
                    continue
                model = record.get("model") or {}
                provider = model.get("providerID") if isinstance(model, dict) else None
                provider = provider or record.get("providerID")
                amount = _opencode_tokens(record)
                if amount:
                    day = datetime.fromtimestamp(stamp / 1000).date()
                    # Count agent messages only. Session totals would overlap.
                    bucket = deepseek if provider == "deepseek" else go
                    bucket[day] += amount
                    if models is not None:
                        name = model.get('modelID') or model.get('id') if isinstance(model,dict) else None
                        name = name or record.get('modelID')
                        if not isinstance(name,str) or not name.strip():name='OpenCode 未标明模型'
                        models[(day,name.strip()[:120], 'OpenCode')] += amount
            except (ValueError, TypeError, AttributeError, OSError):
                continue
    finally:
        connection.close()
    return go, deepseek


def _zcode_events(path: Path, first_day: date, models=None) -> Counter[date]:
    """Count ZCode agent turns across all models and completion outcomes."""
    counts: Counter[date] = Counter()
    cutoff = int(datetime.combine(first_day, time.min).astimezone().timestamp() * 1000)
    connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=3)
    try:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "turn_usage" not in tables:
            raise RuntimeError("ZCode 数据库没有 Agent 用量记录")
        fields = {row[1] for row in connection.execute("PRAGMA table_info(turn_usage)")}
        required = {"started_at", "completed_at", "computed_total_tokens"}
        if not required.issubset(fields):
            raise RuntimeError("ZCode Agent 用量格式未知")
        has_ids={'session_id','turn_id'}.issubset(fields)
        model_fields = {row[1] for row in connection.execute('PRAGMA table_info(model_usage)')} if 'model_usage' in tables else set()
        can_attribute=has_ids and {'session_id','turn_id','model_id','computed_total_tokens'}.issubset(model_fields)
        sql = (
            "SELECT COALESCE(completed_at, started_at), computed_total_tokens" + (", session_id, turn_id " if has_ids else " ") +
            "FROM turn_usage WHERE COALESCE(completed_at, started_at) >= ?"
        )
        by_turn: dict[tuple[object, object], list[tuple[object, object]]] = {}
        if models is not None and can_attribute:
            # Batch-load matching model_usage rows in one query instead of N+1 per-turn queries.
            join_sql = (
                "SELECT m.session_id, m.turn_id, m.model_id, m.computed_total_tokens "
                "FROM model_usage m INNER JOIN turn_usage t "
                "ON m.session_id = t.session_id AND m.turn_id = t.turn_id "
                "WHERE COALESCE(t.completed_at, t.started_at) >= ?"
            )
            for sid, tid, mid, mtok in connection.execute(join_sql, (cutoff,)):
                by_turn.setdefault((sid, tid), []).append((mid, mtok))
        for row in connection.execute(sql, (cutoff,)):
            stamp,computed=row[:2]
            amount = _nonnegative_int(computed)
            if amount:
                day=datetime.fromtimestamp(stamp / 1000).date();counts[day] += amount
                if models is not None:
                    detail=by_turn.get((row[2],row[3]),[]) if can_attribute else []
                    if detail and all(isinstance(name,str) and name.strip() for name,value in detail) and sum(_nonnegative_int(value) for name,value in detail)==amount:
                        for name,value in detail:models[(day,name.strip()[:120],'ZCode')]+=_nonnegative_int(value)
                    else:models[(day,'ZCode 未标明模型','ZCode')]+=amount
    finally:
        connection.close()
    return counts


class TokenStatsReader:
    def __init__(self, codex_home: Path | None = None, opencode_db: Path | None = None,
                 zcode_db: Path | None = None, harness_home: Path | None = None,
                 workbuddy_home: Path | None = None, antigravity_home: Path | None = None) -> None:
        self.codex_home = codex_home or Path(os.getenv("CODEX_HOME", Path.home() / ".codex"))
        self.opencode_db = opencode_db or Path.home() / ".local" / "share" / "opencode" / "opencode.db"
        zcode_home = Path(os.getenv("ZCODE_USER_DATA_DIR", Path.home() / ".zcode"))
        self.zcode_db = zcode_db or zcode_home / "cli" / "db" / "db.sqlite"
        self.harness_reader = HarnessTokenReader(harness_home)
        self.workbuddy_reader = WorkBuddyReader(workbuddy_home)
        self.antigravity_reader = AntigravityReader(antigravity_home)
        self._cache: dict[Path, tuple[int, int, Counter[date], Counter]] = {}
        self._db_cache: dict[str, tuple[tuple[int, int, int, int], date, object]] = {}
        self._cache_day: date | None = None
        self._lock = threading.Lock()

    def read(self, days: int = 7) -> DailyTokenStats:
        today = datetime.now().astimezone().date()
        first_day = today - timedelta(days=days - 1)
        with self._lock:
            if self._cache_day != today:
                self._cache.clear()
                self._db_cache.clear()
                self._cache_day = today
            codex: Counter[date] = Counter()
            model_counts=Counter()
            active_ts: dict[str, float] = {}
            codex_failed = 0
            codex_available, codex_files = _codex_session_files(self.codex_home)
            if codex_available:
                cutoff = datetime.combine(first_day, time.min).astimezone().timestamp()
                for path in codex_files:
                    try:
                        stat = path.stat()
                        if stat.st_mtime < cutoff:
                            continue
                        if stat.st_mtime > active_ts.get('codex', 0.0):
                            active_ts['codex'] = stat.st_mtime
                        cached = self._cache.get(path)
                        updated = _codex_detail_incremental(path, cached, stat.st_mtime_ns, stat.st_size)
                        self._cache[path] = updated
                        counts = updated[8]
                        detail = updated[9]
                        codex.update(counts)
                        for (day,name),amount in detail.items():model_counts[(day,name,SOURCE_NAMES['codex'])]+=amount
                    except (OSError, zstandard.ZstdError):
                        codex_failed += 1
                        continue
            codex_error = f"Codex {codex_failed} 个会话日志读取失败" if codex_failed else ""
            go: Counter[date] = Counter()
            deepseek: Counter[date] = Counter()
            zcode: Counter[date] = Counter()
            sources: list[str] = []
            problems: list[str] = []
            if self.zcode_db.is_file():
                try:
                    sig = _db_signature(self.zcode_db)
                    z_mtime = max(sig[0], sig[2]) / 1e9
                    if z_mtime > 0:
                        active_ts['zcode'] = z_mtime
                    cached_z = self._db_cache.get('zcode')
                    if cached_z is not None and cached_z[0] == sig and cached_z[1] == first_day:
                        zcode, z_models = cached_z[2]
                    else:
                        z_models = Counter()
                        zcode = _zcode_events(self.zcode_db, first_day, z_models)
                        self._db_cache['zcode'] = (sig, first_day, (zcode, z_models))
                    go.update(zcode)
                    model_counts.update(z_models)
                    sources.append("ZCode")
                except (sqlite3.Error, OSError, RuntimeError, ValueError) as error:
                    problems.append(f"ZCode：{error}")
            else:
                self._db_cache.pop('zcode', None)
                problems.append("未找到 ZCode 记录")
            if self.opencode_db.is_file():
                try:
                    sig = _db_signature(self.opencode_db)
                    o_mtime = max(sig[0], sig[2]) / 1e9
                    if o_mtime > 0:
                        active_ts['opencode_agent'] = o_mtime
                    cached_o = self._db_cache.get('opencode')
                    if cached_o is not None and cached_o[0] == sig and cached_o[1] == first_day:
                        local_go, local_deepseek, o_models = cached_o[2]
                    else:
                        o_models = Counter()
                        local_go, local_deepseek = _opencode_events(self.opencode_db, first_day, o_models)
                        self._db_cache['opencode'] = (sig, first_day, (local_go, local_deepseek, o_models))
                    go.update(local_go)
                    deepseek.update(local_deepseek)
                    model_counts.update(o_models)
                    sources.append("OpenCode")
                except (sqlite3.Error, OSError, RuntimeError, ValueError) as error:
                    problems.append(f"OpenCode：{error}")
            else:
                self._db_cache.pop('opencode', None)
                problems.append("未找到 OpenCode 记录")
            harness = self.harness_reader.read(first_day)
            if harness.last_active_ts:
                active_ts['harness'] = harness.last_active_ts
            buddy, buddy_available, buddy_error = self.workbuddy_reader.read(first_day)
            if self.workbuddy_reader.last_active_ts:
                active_ts['workbuddy'] = self.workbuddy_reader.last_active_ts
            for (day,name),amount in self.workbuddy_reader.models.items():model_counts[(day,name,SOURCE_NAMES['workbuddy'])]+=amount
            for (day,name),amount in (harness.models or {}).items():model_counts[(day,name,SOURCE_NAMES['harness'])]+=amount
            anti, anti_models, anti_available, anti_error = self.antigravity_reader.read(first_day)
            if self.antigravity_reader.last_active_ts:
                active_ts['antigravity'] = self.antigravity_reader.last_active_ts
            for (day,name),amount in anti_models.items():model_counts[(day,name,SOURCE_NAMES['antigravity'])]+=amount
            rows = tuple(DayTokens(
                day=today - timedelta(days=offset),
                codex=codex[today - timedelta(days=offset)],
                opencode=go[today - timedelta(days=offset)],
                deepseek=deepseek[today - timedelta(days=offset)],
                harness=harness.daily[today - timedelta(days=offset)],
                workbuddy=buddy[today - timedelta(days=offset)],
                antigravity=anti[today - timedelta(days=offset)],
                zcode=zcode[today - timedelta(days=offset)],
                models=tuple(sorted(((name,source,amount) for (day,name,source),amount in model_counts.items()
                                     if day==today-timedelta(days=offset) and amount),key=lambda item:(-item[2],item[0],item[1]))),
            ) for offset in range(days))
            return DailyTokenStats(
                rows, codex_available, bool(sources),
                "；".join(problems), " + ".join(sources),
                harness.available, harness.error, buddy_available, buddy_error, anti_available, anti_error,
                tuple(sorted(active_ts.items())),
                codex_error,
            )
