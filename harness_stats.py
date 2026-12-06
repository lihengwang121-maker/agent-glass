"""Read provider-reported Agent token usage from local DeepSeek Harness logs."""

from __future__ import annotations

import io
import json
import os
import re
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path

import zstandard


@dataclass(frozen=True)
class HarnessUsage:
    daily: Counter[date]
    available: bool
    error: str = ""
    models: Counter = None
    last_active_ts: float | None = None


def _count(value: object) -> int:
    return value if type(value) is int and value >= 0 else 0


def _usage_tokens(usage: dict) -> int:
    # Harness adapters report uncached input separately from cache traffic.
    # Reasoning is already included in outputTokens, not an additional bucket.
    buckets = ("inputTokens", "outputTokens", "cacheReadTokens", "cacheWriteTokens")
    if any(key in usage for key in buckets):
        return sum(_count(usage.get(key)) for key in buckets)
    return _count(usage.get("totalTokens"))


def _settled_usage(data: dict) -> dict | None:
    if isinstance(data.get("usage"), dict):
        return data["usage"]
    stream = data.get("stream")
    if isinstance(stream, list):
        for record in reversed(stream):
            if not isinstance(record, dict):
                continue
            chunk = record.get("chunk")
            if isinstance(chunk, dict) and chunk.get("type") == "usage" and isinstance(chunk.get("usage"), dict):
                return chunk["usage"]
    return None


def harness_events(path: Path, models=None) -> Counter[date]:
    counts: Counter[date] = Counter()
    # The final sample replaces earlier samples within one billed attempt.
    last = None
    model='Harness 未标明模型'
    header_seen = False
    seeded = False
    inherited_cut_seen = False
    legacy_cut = 0
    with path.open("rb") as raw:
        decoded = zstandard.ZstdDecompressor().stream_reader(raw) if path.suffix == ".zstd" else raw
        with io.TextIOWrapper(decoded, encoding="utf-8") as lines:
            for line in lines:
                if not line.strip():
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    # A live writer may not have finished the final JSON line.
                    if not line.endswith("\n"):
                        continue
                    raise RuntimeError("会话日志包含损坏记录") from None
                if not isinstance(event, dict):
                    raise RuntimeError("会话日志格式未知")
                kind = event.get("type")
                if kind == "session":
                    version = event.get("version", 0)
                    if type(version) is not int or not 0 <= version <= 4:
                        raise RuntimeError("暂不支持此 Harness 会话版本")
                    header_seen = True
                    seeded = event.get("isSeeded") is True
                    legacy_cut = _count(event.get("seedLength"))
                    continue
                if not header_seen:
                    raise RuntimeError("会话日志缺少头部")
                data = event.get("data")
                if not isinstance(data, dict):
                    continue
                if kind == 'request/context':
                    value=data.get('model')
                    model=value.strip()[:120] if isinstance(value,str) and value.strip() else 'Harness 未标明模型'
                    continue
                if kind == "session/end-seed" and data.get("inherited") is True:
                    counts.clear()
                    if models is not None:models.clear()
                    last = None
                    inherited_cut_seen = True
                    continue
                if legacy_cut and _count(event.get("seq")) < legacy_cut:
                    continue
                if kind == "llm/retry-started":
                    if last is not None and last[:2] == (data.get("turn"), data.get("step")):
                        last = None
                    continue
                if kind not in ("assistant/message", "assistant/attempt"):
                    continue
                usage = _settled_usage(data)
                if usage is None:
                    continue
                stamp = event.get("time")
                if type(stamp) not in (int, float) or stamp <= 0:
                    raise RuntimeError("Agent 用量记录缺少有效时间")
                day = datetime.fromtimestamp(stamp / 1000).astimezone().date()
                amount = _usage_tokens(usage)
                turn, step = data.get("turn"), data.get("step")
                if type(turn) is not int or type(step) is not int:
                    raise RuntimeError("Agent 用量记录缺少回合或步骤编号")
                if last is not None and last[:2] == (turn, step):
                    counts[last[2]] -= last[3]
                    if models is not None:models[(last[2],last[4])] -= last[3]
                counts[day] += amount
                if models is not None:models[(day,model)] += amount
                last = (turn, step, day, amount, model)
    if seeded and not inherited_cut_seen:
        raise RuntimeError("分叉会话缺少继承边界")
    return counts


class HarnessTokenReader:
    def __init__(self, home: Path | None = None) -> None:
        self.home = home if home is not None else Path(os.getenv("DSH_HOME", "").strip() or Path.home() / ".dsh").expanduser()
        self._cache: dict[Path, tuple[int, int, Counter[date]]] = {}

    def read(self, first_day: date) -> HarnessUsage:
        sessions = self.home / "sessions"
        if not sessions.is_dir():
            self._cache.clear()
            return HarnessUsage(Counter(), False)
        cutoff = datetime.combine(first_day, time.min).astimezone().timestamp()
        # A format migration retains old logs. Select one format per Session,
        # also covering a Session moved between workspace directories.
        selected: dict[str, tuple[tuple[int, int], Path]] = {}
        pattern = re.compile(r"session(?:\.v(\d+))?\.jsonl(?:\.zstd)?$")
        try:
            for path in sessions.rglob("session*.jsonl*"):
                match = pattern.fullmatch(path.name)
                if match is None or not path.is_file():
                    continue
                stat = path.stat()
                score = (int(match.group(1) or 0), stat.st_mtime_ns)
                previous = selected.get(path.parent.name)
                if previous is None or score > previous[0]:
                    selected[path.parent.name] = (score, path)
        except OSError:
            return HarnessUsage(Counter(), False, "DeepSeek Harness 会话目录无法读取")
        daily: Counter[date] = Counter()
        models = Counter()
        active={path for _,path in selected.values()}
        for path in list(self._cache):
            if path not in active:self._cache.pop(path,None)
        failed: list[str] = []
        readable = not selected
        last_active_ts: float | None = None
        for _, path in selected.values():
            try:
                stat = path.stat()
                if stat.st_mtime < cutoff:
                    self._cache.pop(path,None)
                    readable = True
                    continue
                if last_active_ts is None or stat.st_mtime > last_active_ts:
                    last_active_ts = stat.st_mtime
                cached = self._cache.get(path)
                if cached is None or cached[:2] != (stat.st_mtime_ns, stat.st_size):
                    detail=Counter();counts = harness_events(path,detail)
                    self._cache[path] = (stat.st_mtime_ns, stat.st_size, counts, detail)
                else:
                    counts = cached[2]
                    detail = cached[3]
                daily.update(counts)
                models.update(detail)
                readable = True
            except (OSError, UnicodeError, ValueError, OverflowError, RuntimeError, zstandard.ZstdError) as error:
                failed.append(str(error))
                cached = self._cache.get(path)
                if cached is not None:
                    daily.update(cached[2])
                    models.update(cached[3])
                    readable = True
        error = f"Harness {len(failed)} 个会话未更新：{failed[0]}" if failed else ""
        return HarnessUsage(daily, readable, error, models, last_active_ts)
