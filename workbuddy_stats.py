"""Read WorkBuddy per-model-step usage without counting mirrors or tool copies twice."""
import json
from collections import Counter
from datetime import datetime, time as dt_time
from pathlib import Path


def positive(value):
    if isinstance(value, bool):
        return 0
    try:
        return max(0, int(value))
    except (ValueError, TypeError, OverflowError):
        return 0


def usage_tokens(data):
    # Each projection describes the same request. Cache and reasoning are already
    # included in the published totals; never add detail buckets again.
    for usage, total, inp, out in (
        (data.get('rawUsage'), 'total_tokens', 'prompt_tokens', 'completion_tokens'),
        (data.get('usage'), 'totalTokens', 'inputTokens', 'outputTokens'),
    ):
        if isinstance(usage, dict):
            amount = positive(usage.get(total))
            if amount:
                return amount
            amount = positive(usage.get(inp)) + positive(usage.get(out))
            if amount:
                return amount
    return 0


class WorkBuddyReader:
    def __init__(self, home=None):
        self.home = Path(home) if home is not None else Path.home() / '.workbuddy'
        self.cache = {}
        self.models = Counter()
        self.last_active_ts = None

    def read(self, first_day):
        self.models = Counter()
        self.last_active_ts = None
        root = self.home / 'projects'
        if not root.is_dir():
            return Counter(), False, '未找到 WorkBuddy 本机记录'
        errors = []
        unique = {}
        cutoff = datetime.combine(first_day, dt_time.min).astimezone().timestamp()
        paths = list(root.rglob('*.jsonl'))
        active = set()
        for path in paths:
            try:
                stat = path.stat()
                if stat.st_mtime < cutoff:
                    self.cache.pop(path, None)
                    continue
                if self.last_active_ts is None or stat.st_mtime > self.last_active_ts:
                    self.last_active_ts = stat.st_mtime
                active.add(path)
                cached = self.cache.get(path)
                if cached is None or cached[:2] != (stat.st_mtime_ns, stat.st_size):
                    def parse_wb_line(raw_line):
                        try:
                            record = json.loads(raw_line.decode('utf-8'))
                            if record.get('type') not in ('message', 'function_call'):
                                return None
                            if record.get('type') == 'message' and record.get('role') != 'assistant':
                                return None
                            data = record.get('providerData') or {}
                            amount = usage_tokens(data)
                            if not amount:
                                return None
                            stamp = record.get('timestamp')
                            moment = (datetime.fromtimestamp(stamp / 1000).astimezone()
                                      if isinstance(stamp, (int, float)) else
                                      datetime.fromisoformat(stamp.replace('Z', '+00:00')).astimezone())
                            session = record.get('sessionId') or path.stem
                            request, step = data.get('conversationRequestId'), data.get('stepSeq')
                            if request and step is not None:
                                key = (session, request, str(step))
                            else:
                                identifier = data.get('messageId') or record.get('id')
                                if not identifier:
                                    return None
                                key = (session, identifier)
                            model = data.get('model')
                            if not isinstance(model, str) or not model.strip():
                                model = 'WorkBuddy 未标明模型'
                            return (key, moment.date(), amount, model.strip()[:120])
                        except (ValueError, TypeError, AttributeError, OverflowError, OSError, UnicodeError):
                            return None

                    with path.open('rb') as stream:
                        head = stream.read(64)
                        if (
                            cached is not None
                            and len(cached) == 6
                            and cached[3]
                            and stat.st_size >= cached[2]
                            and head.startswith(cached[3])
                        ):
                            offset = cached[2]
                            header_sig = cached[3]
                            base_rows = list(cached[4])
                            stream.seek(offset)
                        else:
                            offset = 0
                            header_sig = head
                            base_rows = []
                            stream.seek(0)

                        trailing_line = b''
                        while True:
                            raw_line = stream.readline()
                            if not raw_line:
                                break
                            if not raw_line.endswith(b'\n'):
                                trailing_line = raw_line
                                break
                            offset += len(raw_line)
                            parsed = parse_wb_line(raw_line)
                            if parsed is not None:
                                base_rows.append(parsed)

                    ret_rows = list(base_rows)
                    if trailing_line:
                        parsed_tail = parse_wb_line(trailing_line)
                        if parsed_tail is not None:
                            ret_rows.append(parsed_tail)
                    self.cache[path] = (stat.st_mtime_ns, stat.st_size, offset, header_sig, base_rows, ret_rows)
                for key, day, amount, model in self.cache[path][5]:
                    # Tool-call copies, inherited history, and mirrored files share
                    # model-step identity. Retain the final/largest usage only.
                    if key not in unique or amount >= unique[key][1]:
                        unique[key] = (day, amount, model)
            except (OSError, UnicodeError):
                errors.append('部分 WorkBuddy 记录读取失败')
        self.cache = {p: v for p, v in self.cache.items() if p in active}
        daily = Counter()
        for day, amount, model in unique.values():
            if day >= first_day:
                daily[day] += amount
                self.models[(day,model)] += amount
        return daily, True, '；'.join(sorted(set(errors)))
