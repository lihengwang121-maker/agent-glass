"""Persistent 26-week (6-month) daily token heatmap cache and live overlay."""
from __future__ import annotations

from datetime import date, datetime, timedelta
import json
import math
import os
from pathlib import Path
import tempfile
import threading
from typing import Any, Callable

from token_stats import TokenStatsReader
from user_data import data_root

HEATMAP_WEEKS = 26
HEATMAP_DAYS = HEATMAP_WEEKS * 7
CACHE_VERSION = 2

_AGENT_KEYS = ('codex', 'workbuddy', 'zcode', 'opencode', 'harness', 'antigravity')


def _day_to_dict(day_tokens: Any) -> dict[str, Any]:
    return {
        'day': str(day_tokens.day),
        'total': int(day_tokens.total),
        'codex': int(day_tokens.codex),
        'workbuddy': int(day_tokens.workbuddy),
        'zcode': int(day_tokens.zcode),
        'opencode': int(day_tokens.opencode_agent),
        'harness': int(day_tokens.harness),
        'antigravity': int(day_tokens.antigravity),
    }


def _safe_nonneg_int(val: Any, fallback: int = 0) -> int:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return fallback
    try:
        if isinstance(val, float) and not math.isfinite(val):
            return fallback
        if val < 0:
            return fallback
        return int(val)
    except (ValueError, TypeError, OverflowError):
        return fallback


def _normalize_day_entry(raw: dict[str, Any], day_str: str) -> dict[str, Any]:
    entry: dict[str, Any] = {'day': day_str}
    agent_sum = 0
    for key in _AGENT_KEYS:
        n = _safe_nonneg_int(raw.get(key, 0), 0)
        entry[key] = n
        agent_sum += n
    total = _safe_nonneg_int(raw.get('total', agent_sum), agent_sum)
    entry['total'] = max(total, agent_sum)
    return entry


def _is_missing_only_notice(err: str) -> bool:
    parts = [p.strip() for p in str(err or '').split('；') if p.strip()]
    return bool(parts) and all(p.startswith('未找到') for p in parts)


def _source_failure_map(stats: Any) -> tuple[dict[str, bool], bool]:
    """Return (per_agent_failed_or_unavailable, has_explicit_read_error)."""
    codex_err = str(getattr(stats, 'codex_error', '') or '').strip()
    opencode_err = str(getattr(stats, 'opencode_error', '') or '').strip()
    harness_err = str(getattr(stats, 'harness_error', '') or '').strip()
    wb_err = str(getattr(stats, 'workbuddy_error', '') or '').strip()
    anti_err = str(getattr(stats, 'antigravity_error', '') or '').strip()

    codex_avail = getattr(stats, 'codex_available', True)
    opencode_avail = getattr(stats, 'opencode_available', True)
    harness_avail = getattr(stats, 'harness_available', True)
    wb_avail = getattr(stats, 'workbuddy_available', True)
    anti_avail = getattr(stats, 'antigravity_available', True)

    op_parts = [p.strip() for p in opencode_err.split('；') if p.strip()]
    zcode_bad = any('ZCode' in p for p in op_parts) or not opencode_avail
    opencode_bad = any('OpenCode' in p for p in op_parts) or not opencode_avail

    failed = {
        'codex': bool(codex_err) or not codex_avail,
        'workbuddy': bool(wb_err) or not wb_avail,
        'zcode': zcode_bad,
        'opencode': opencode_bad,
        'harness': bool(harness_err) or not harness_avail,
        'antigravity': bool(anti_err) or not anti_avail,
    }
    explicit_error = any(
        bool(err) and not _is_missing_only_notice(err)
        for err in (codex_err, opencode_err, harness_err, wb_err, anti_err)
    )
    return failed, explicit_error


def compute_streak(days_map: dict[date, int], today: date) -> int:
    """Count consecutive active days ending at today (or yesterday if today is still 0)."""
    cursor = today if days_map.get(today, 0) > 0 else today - timedelta(days=1)
    streak = 0
    while days_map.get(cursor, 0) > 0:
        streak += 1
        cursor -= timedelta(days=1)
    return streak


class HeatmapStore:
    """Stores finalized historical day totals on disk and overlays live recent 7 days."""

    def __init__(
        self,
        cache_path: Path | None = None,
        reader_factory: Callable[[], TokenStatsReader] | None = None,
        *,
        read_only: bool = False,
    ) -> None:
        self.cache_path = Path(cache_path) if cache_path is not None else (data_root() / 'heatmap_cache_v1.json')
        self._reader_factory = reader_factory or TokenStatsReader
        self._read_only = bool(read_only)
        self._lock = threading.Lock()
        self._days: dict[str, dict[str, Any]] = {}
        self._built_until = ''
        self._loaded_from_disk = False
        self._incomplete = False
        self._load()

    def _backup_corrupt_cache(self) -> None:
        if self._read_only or not self.cache_path.is_file():
            return
        try:
            backup = self.cache_path.with_name(self.cache_path.name + '.corrupt')
            os.replace(self.cache_path, backup)
        except OSError:
            pass

    def _load(self) -> None:
        try:
            raw = json.loads(self.cache_path.read_text(encoding='utf-8-sig'))
        except FileNotFoundError:
            return
        except (OSError, ValueError, UnicodeError, OverflowError):
            self._backup_corrupt_cache()
            return
        if not isinstance(raw, dict):
            self._backup_corrupt_cache()
            return
        if raw.get('version') != CACHE_VERSION:
            return
        days = raw.get('days')
        if isinstance(days, dict):
            loaded: dict[str, dict[str, Any]] = {}
            for day_str, item in days.items():
                if not isinstance(day_str, str) or not isinstance(item, dict):
                    continue
                try:
                    date.fromisoformat(day_str)
                except ValueError:
                    continue
                loaded[day_str] = _normalize_day_entry(item, day_str)
            self._days = loaded
        built_until = raw.get('built_until')
        if isinstance(built_until, str):
            self._built_until = built_until
        self._loaded_from_disk = True

    def _persist(self, cutoff_day: date, built_until: str) -> None:
        finalized = {
            day_str: dict(entry)
            for day_str, entry in sorted(self._days.items())
            if day_str <= built_until and day_str >= cutoff_day.isoformat()
        }
        payload = {
            'version': CACHE_VERSION,
            'built_until': built_until,
            'days': finalized,
        }
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode='w',
                encoding='utf-8',
                dir=self.cache_path.parent,
                prefix=self.cache_path.name + '.',
                suffix='.tmp',
                delete=False,
            ) as fh:
                tmp = Path(fh.name)
                json.dump(payload, fh, ensure_ascii=False, separators=(',', ':'))
            for attempt in range(5):
                try:
                    os.replace(tmp, self.cache_path)
                    break
                except PermissionError:
                    if attempt == 4:
                        raise
        finally:
            if tmp and tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    def needs_backfill(self, today: date | None = None) -> bool:
        cur = today or datetime.now().astimezone().date()
        yesterday = (cur - timedelta(days=1)).isoformat()
        with self._lock:
            return self._incomplete or not self._built_until or self._built_until < yesterday

    def read(self, today: date | None = None) -> dict[str, Any]:
        cur = today or datetime.now().astimezone().date()
        scan_days = HEATMAP_DAYS
        with self._lock:
            if self._built_until and self._days and not self._incomplete:
                try:
                    last_built = date.fromisoformat(self._built_until)
                    gap = (cur - last_built).days
                    if 0 <= gap < HEATMAP_DAYS:
                        scan_days = min(HEATMAP_DAYS, max(2, gap + 2))
                except ValueError:
                    pass
        stats = self._reader_factory().read(days=scan_days)
        failed_sources, explicit_error = _source_failure_map(stats)
        cutoff = cur - timedelta(days=HEATMAP_DAYS + 14)
        yesterday_str = (cur - timedelta(days=1)).isoformat()
        with self._lock:
            had_regression = False
            for d in stats.days:
                if d.day < cutoff:
                    continue
                day_str = str(d.day)
                fresh = _day_to_dict(d)
                prev = self._days.get(day_str)
                if prev is not None and any(failed_sources.values()):
                    merged = {'day': day_str}
                    agent_sum = 0
                    for key in _AGENT_KEYS:
                        new_val = fresh.get(key, 0)
                        old_val = prev.get(key, 0)
                        if failed_sources.get(key) and new_val == 0 and old_val > 0:
                            merged[key] = old_val
                            had_regression = True
                        else:
                            merged[key] = new_val
                        agent_sum += merged[key]
                    merged['total'] = max(agent_sum, fresh['total'] if not had_regression else agent_sum)
                    self._days[day_str] = merged
                else:
                    self._days[day_str] = fresh
            for old_key in [k for k in self._days if k < cutoff.isoformat()]:
                del self._days[old_key]
            incomplete_read = explicit_error or had_regression
            self._incomplete = incomplete_read
            if not incomplete_read:
                self._built_until = yesterday_str
            if not self._read_only and self._built_until:
                try:
                    self._persist(cutoff, self._built_until)
                except OSError:
                    pass
        return self.snapshot(today=cur)

    def snapshot(
        self,
        recent_days: list[dict[str, Any]] | None = None,
        today: date | None = None,
    ) -> dict[str, Any]:
        cur = today or datetime.now().astimezone().date()
        cur_monday = cur - timedelta(days=cur.weekday())
        start_day = cur_monday - timedelta(weeks=HEATMAP_WEEKS - 1)
        with self._lock:
            merged = dict(self._days)
            ready = bool(self._built_until or self._days or self._loaded_from_disk)

        if isinstance(recent_days, list):
            for item in recent_days:
                if not isinstance(item, dict):
                    continue
                day_str = str(item.get('day') or '')
                if not day_str:
                    continue
                merged[day_str] = _normalize_day_entry(item, day_str)

        days_out: list[dict[str, Any]] = []
        totals_map: dict[date, int] = {}
        active_days = 0
        total_sum = 0
        cursor = start_day
        while cursor <= cur:
            key = cursor.isoformat()
            entry = merged.get(key)
            if entry is None:
                entry = _normalize_day_entry({}, key)
            days_out.append(entry)
            tot = int(entry['total'])
            totals_map[cursor] = tot
            if tot > 0:
                active_days += 1
                total_sum += tot
            cursor += timedelta(days=1)

        return {
            'ready': ready,
            'start': start_day.isoformat(),
            'end': cur.isoformat(),
            'weeks': HEATMAP_WEEKS,
            'active_days': active_days,
            'streak': compute_streak(totals_map, cur),
            'total': total_sum,
            'days': days_out,
        }
