"""Classify remote simulation server occupancy ('mine' vs 'other' vs 'idle').

Identifies Antigravity / Codex / manual runs for the current user, extracts
identifiable colleague directory/prefix names for other users' workloads, and
falls back cleanly to `未知` when ownership cannot be determined.
"""
from __future__ import annotations

import re
from typing import Any

_ANTI_RE = re.compile(r"(?:^|[\\/\s\"'])antigravity(?:[\\/\s\"']|$)", re.IGNORECASE)
_CODEX_RE = re.compile(r"codexsimulations", re.IGNORECASE)

_PATH_OR_FILE_RE = re.compile(
    r"(?:[a-z]:[\\/][^\s\"']+)|(?:\.(?:fsp|lms|ldev|mph|aedt|hfss|cst|m|py|ipynb)\b)",
    re.IGNORECASE,
)
_SYSTEM_PATH_RE = re.compile(
    r"[a-z]:[\\/](?:windows|program files(?:\s*\(x86\))?|programdata)[\\/]|\\appdata\\(?:local|roaming)\\",
    re.IGNORECASE,
)

_NON_OWNER_DIRS = frozenset({
    "windows", "program files", "program files (x86)", "programdata", "users",
    "administrator", "admin", "public", "default", "temp", "tmp", "log", "logs",
    "jobs", "results", "output", "data", "work", "workspace", "project", "projects",
    "sim", "simulation", "simulations", "comsol", "hfss", "lumerical", "ansys",
    "ansysem", "matlab", "klayout", "shared files", "baidunetdisk",
    "baidunetdiskdownload", "sunloginclient", "gameviewer", "picture", "pictures",
    "desktop", "documents", "downloads", "新建文件夹", "qoder cn", "awg", "项目", "文档",
})
_SOFTWARE_OR_NUM_DIR_RE = re.compile(
    r"^(?:comsol\d*|v\d+|klayout.*|\d+)$",
    re.IGNORECASE,
)
_GENERIC_PREFIXES = frozenset({
    "ec", "tfln", "sin", "lnoi", "dmd", "sim", "test", "run", "job", "new", "old",
    "tmp", "opt", "dev", "app", "src", "bin", "lib", "awg", "mzi", "mzm", "mux",
    "model", "demo", "case", "fig", "plot", "scan", "sweep",
})
_SIM_FILE_EXT_RE = re.compile(r"\.(?:fsp|lms|ldev|mph|aedt|hfss|cst|m|py|ipynb)$", re.IGNORECASE)

_MPI_LAUNCHER_STEMS = {"mpiexec", "hydra_pmi_proxy"}

_APP_PREFIX_MAP = (
    ("fdtd-engine", "FDTD"),
    ("fdtd-solutions", "FDTD"),
    ("mode-engine", "MODE"),
    ("mode-solutions", "MODE"),
    ("varfdtd-engine", "MODE"),
    ("device-engine", "Lumerical"),
    ("charge-engine", "Lumerical"),
    ("heat-engine", "Lumerical"),
    ("dgtd-engine", "Lumerical"),
    ("feem-engine", "Lumerical"),
    ("comsol", "COMSOL"),
    ("cslaunch", "COMSOL"),
    ("hfss", "HFSS"),
    ("hf3d", "HFSS"),
    ("g3dmesher", "HFSS"),
    ("comengine", "Ansys"),
    ("ansys", "Ansys"),
    ("maxwell", "Ansys"),
    ("matlab", "MATLAB"),
    ("cst", "CST"),
    ("python", "Python"),
    ("mpiexec", "MPI"),
    ("hydra_pmi_proxy", "MPI"),
    ("julia", "Julia"),
    ("octave", "Octave"),
    ("lmp", "LAMMPS"),
    ("vasp", "VASP"),
    ("gromacs", "GROMACS"),
)

_DAEMON_NOISE_RE = re.compile(
    r"^(ansyslmd|ansyscl|ansysli_.*|lmgrd|hasplms|comsolsetup)$",
    re.IGNORECASE,
)

_COMPUTE_ENGINE_RE = re.compile(
    r"^(fdtd-engine.*|mode-engine.*|varfdtd-engine.*|device-engine.*|"
    r"charge-engine.*|heat-engine.*|dgtd-engine.*|feem-engine.*|"
    r"comsolbatch.*|comsolcluster.*|hf3d.*|g3dmesher.*|comengine.*|"
    r"maxwell\d+.*|cst.*solver.*|mpiexec|hydra_pmi_proxy|lmp.*|vasp.*|gromacs.*)$",
    re.IGNORECASE,
)

_KNOWN_SOLVER_RE = re.compile(
    r"^(fdtd-engine.*|fdtd-solutions|mode-engine.*|mode-solutions|varfdtd-engine.*|"
    r"device-engine.*|charge-engine.*|heat-engine.*|dgtd-engine.*|feem-engine.*|"
    r"comsol.*|cslaunch|ansys.*|hfss.*|hf3d.*|g3dmesher.*|comengine.*|maxwell.*|"
    r"ansysedt|matlab|cst.*|pythonw?|mpiexec|hydra_pmi_proxy|julia|octave.*|"
    r"lmp.*|vasp.*|gromacs.*)$",
    re.IGNORECASE,
)


def _stem(name: str) -> str:
    clean = str(name or "").strip().rsplit("\\", 1)[-1].rsplit("/", 1)[-1]
    if clean.lower().endswith(".exe"):
        clean = clean[:-4]
    return clean


def _friendly_app(name: str) -> str:
    stem = _stem(name)
    low = stem.lower()
    for prefix, friendly in _APP_PREFIX_MAP:
        if low.startswith(prefix):
            return friendly
    return stem or "进程"


def _has_non_system_workspace_path(text: str) -> bool:
    if not text:
        return False
    # Check if there is a simulation file extension directly, or a Drive:\... path outside OS/Program folders.
    if re.search(r"\.(?:fsp|lms|ldev|mph|aedt|hfss|cst|m|py|ipynb)\b", text, re.IGNORECASE):
        # Ignore pure standard install script paths in Program Files if no project folder.
        non_sys = False
        for m in re.finditer(r"[a-z]:[\\/][^\r\n\"']+", text, re.IGNORECASE):
            seg = m.group(0)
            if not _SYSTEM_PATH_RE.search(seg):
                non_sys = True
                break
        if non_sys or ":" not in text:
            return True
    for m in re.finditer(r"[a-z]:[\\/][^\r\n\"']+", text, re.IGNORECASE):
        seg = m.group(0)
        if not _SYSTEM_PATH_RE.search(seg):
            return True
    return False


def _extract_my_job_hint(text: str) -> str:
    """Extract a short job/project name ONLY for the current user's own workloads."""
    if not text:
        return ""
    patterns = (
        r"codexsimulations[\\/](?:jobs[\\/])?([^\\/\s\"']+)",
        r"antigravity[\\/]([^\\/\s\"']+)",
    )
    for pat in patterns:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            hint = m.group(1).strip()
            if hint and hint.lower() not in ("jobs", "results", "output", "scripts"):
                return hint[:26] + ("…" if len(hint) > 26 else "")
    m_file = re.search(r"([^\\/\s\"']+\.(?:fsp|lms|ldev|mph|aedt|hfss|cst|m|py))", text, re.IGNORECASE)
    if m_file:
        hint = m_file.group(1).strip()
        return hint[:26] + ("…" if len(hint) > 26 else "")
    return ""


def _extract_other_owner(text: str) -> str:
    """Best-effort extract colleague folder/prefix name from path or filename; empty if unknown."""
    if not text:
        return ""
    for m in re.finditer(r"[a-z]:[\\/][^\r\n\"']+", text, re.IGNORECASE):
        seg = m.group(0).strip()
        if _SYSTEM_PATH_RE.search(seg):
            continue
        raw_parts = [p.strip() for p in re.split(r"[\\/]+", seg[2:]) if p.strip()]
        if not raw_parts:
            continue
        # If under C:\Users\<account>\(Desktop|Documents|Downloads)\..., inspect past shared account/desktop dirs.
        idx = 0
        if raw_parts[0].lower() == "users":
            idx = 2 if len(raw_parts) >= 2 else 1
            while idx < len(raw_parts) and raw_parts[idx].lower() in _NON_OWNER_DIRS:
                idx += 1
        while idx < len(raw_parts):
            part = raw_parts[idx]
            # Strip trailing CLI flags from an unquoted path token.
            if " " in part and idx == len(raw_parts) - 1:
                part = part.split()[0]
            low = part.lower()
            if low in _NON_OWNER_DIRS or _SOFTWARE_OR_NUM_DIR_RE.match(low):
                idx += 1
                continue
            is_file = bool(_SIM_FILE_EXT_RE.search(part)) or "." in part
            m_pref = re.match(r"^([a-zA-Z]{2,8})_[A-Za-z0-9]", part)
            if m_pref:
                pref = m_pref.group(1)
                pref_low = pref.lower()
                if pref_low not in _NON_OWNER_DIRS and pref_low not in _GENERIC_PREFIXES and not _SOFTWARE_OR_NUM_DIR_RE.match(pref_low):
                    return pref.lower() if is_file else pref_low
                if is_file:
                    break
                idx += 1
                continue
            if is_file:
                # Only treat plain filename (no initials_) as unidentifiable -> unknown.
                break
            if not part.startswith("-") and " " not in part and re.fullmatch(r"[A-Za-z0-9_\u4e00-\u9fff]{2,14}", part):
                if low not in _GENERIC_PREFIXES:
                    return part
            break
    return ""


def _parse_extra_keywords(extra_keywords: str) -> list[str]:
    if not extra_keywords:
        return []
    parts = re.split(r"[,;\n，；]+", str(extra_keywords))
    return [p.strip().lower() for p in parts if p and p.strip()]


def _match_mine(text: str, extra_list: list[str]) -> tuple[bool, str]:
    """Return (is_mine, source_tag) where source_tag is 'Antigravity' | 'Codex' | ''."""
    if not text:
        return False, ""
    if _ANTI_RE.search(text):
        return True, "Antigravity"
    if _CODEX_RE.search(text):
        return True, "Codex"
    low = text.lower()
    for kw in extra_list:
        if kw in low:
            return True, ""
    return False, ""


def _format_mem(mem_mb: float) -> str:
    if mem_mb >= 1024:
        return f"{mem_mb / 1024:.1f} GB"
    return f"{int(round(mem_mb))} MB"


def _workload_summary(item: dict[str, Any], owner: str, source: str = "") -> str:
    app = _friendly_app(str(item.get("name") or ""))
    count = int(item.get("count") or 1)
    mem_mb = float(item.get("mem_mb") or 0)
    parts = [f"{app} ×{count}" if count > 1 else app]
    if mem_mb >= 64:
        parts.append(_format_mem(mem_mb))
    if owner == "mine":
        combined = " ".join(
            str(item.get(k) or "") for k in ("cmd", "parent_cmd", "title")
        )
        hint = _extract_my_job_hint(combined)
        if hint:
            parts.append(hint)
    elif owner == "other":
        parts.append(source or "归属未知")
    elif owner == "unknown_busy":
        parts.append("归属未知")
    return " · ".join(parts)


def classify_occupancy(
    metrics: dict[str, Any] | None,
    *,
    cpu_percent: float | None = None,
    extra_keywords: str = "",
) -> dict[str, str]:
    """Classify server compute occupancy, naming other users when identifiable or `未知`."""
    if not metrics or not metrics.get("ok"):
        return {"status": "unknown", "label": "", "short": "", "summary": "", "detail": ""}

    if metrics.get("workloads_ok") is False:
        return {
            "status": "unknown",
            "label": "占用未知",
            "short": "占用未知",
            "summary": "占用未知（进程列表读取失败，已保留 CPU 与内存）",
            "detail": "远端进程列表读取失败，无法判断是否空闲",
        }

    raw_workloads = metrics.get("workloads")
    if isinstance(raw_workloads, dict):
        items = [raw_workloads]
    elif isinstance(raw_workloads, list):
        items = [w for w in raw_workloads if isinstance(w, dict)]
    else:
        items = []

    if cpu_percent is None:
        raw_cpu = metrics.get("cpu_percent")
        if isinstance(raw_cpu, (int, float)) and not isinstance(raw_cpu, bool):
            cpu_percent = float(raw_cpu)

    # Tier 1: dedicated batch/headless compute engines or heavy memory (>= 512 MB) workloads.
    # Tier 2: lightweight CAD GUIs / small scripts (< 512 MB) only count when CPU is elevated (>= 15%)
    # and no Tier-1 compute engine is present (avoids false "mixed" from idle desktop CAD windows).
    heavy_or_engine: list[dict[str, Any]] = []
    light_solvers: list[dict[str, Any]] = []
    for item in items:
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        stem = _stem(name).lower()
        if _DAEMON_NOISE_RE.match(stem):
            continue
        mem_mb = float(item.get("mem_mb") or 0)
        combined = " ".join(str(item.get(k) or "") for k in ("cmd", "parent_cmd", "title"))
        is_engine = bool(_COMPUTE_ENGINE_RE.match(stem))
        is_solver = bool(_KNOWN_SOLVER_RE.match(stem))
        if is_engine or mem_mb >= 512:
            heavy_or_engine.append(item)
        elif is_solver and (stem not in ("python", "pythonw") or _PATH_OR_FILE_RE.search(combined)):
            light_solvers.append(item)

    has_non_mpi_engine = any(
        _stem(str(w.get("name") or "")).lower() not in _MPI_LAUNCHER_STEMS
        for w in heavy_or_engine
    )
    if has_non_mpi_engine:
        active = [
            w for w in heavy_or_engine
            if _stem(str(w.get("name") or "")).lower() not in _MPI_LAUNCHER_STEMS
        ]
    elif heavy_or_engine:
        active = list(heavy_or_engine)
    elif cpu_percent is not None and cpu_percent >= 15 and light_solvers:
        active = list(light_solvers)
    else:
        active = []

    if not active:
        if cpu_percent is not None and cpu_percent >= 15:
            summary = f"CPU {cpu_percent:.0f}%（未知进程/路径）"
            return {
                "status": "busy",
                "label": "占用中 · 未知",
                "short": "占用·未知",
                "summary": summary,
                "detail": summary,
            }
        return {
            "status": "idle",
            "label": "空闲",
            "short": "空闲",
            "summary": "",
            "detail": "当前无高负载仿真任务",
        }

    extra_list = _parse_extra_keywords(extra_keywords)
    classified: list[tuple[dict[str, Any], str, str]] = []
    for item in active:
        combined = " ".join(str(item.get(k) or "") for k in ("cmd", "parent_cmd", "title"))
        is_mine, source = _match_mine(combined, extra_list)
        if is_mine:
            classified.append((item, "mine", source))
        elif _has_non_system_workspace_path(combined):
            classified.append((item, "other", _extract_other_owner(combined)))
        else:
            classified.append((item, "unknown_busy", ""))

    # Sort classified workloads by memory descending so top owner names match dominant tasks.
    priority = {"mine": 0, "other": 1, "unknown_busy": 2}
    ordered = sorted(
        classified,
        key=lambda entry: (-float(entry[0].get("mem_mb") or 0), priority.get(entry[1], 9)),
    )

    has_mine = any(owner == "mine" for _, owner, _ in ordered)
    has_other = any(owner == "other" for _, owner, _ in ordered)

    mine_sources: list[str] = []
    for src in ("Antigravity", "Codex"):
        if any(owner == "mine" and s == src for _, owner, s in ordered):
            mine_sources.append(src)

    other_names: list[str] = []
    seen_other: set[str] = set()
    for _, owner, src in ordered:
        if owner == "other" and src and src.lower() not in seen_other:
            seen_other.add(src.lower())
            other_names.append(src)

    if has_mine and has_other:
        status = "mixed"
        who = "+".join(other_names[:2]) if other_names else "未知"
        label = f"混跑 · 我+{who}"
        short = "混跑"
    elif has_mine:
        status = "mine"
        if mine_sources:
            label = "我在占用 · " + "+".join(mine_sources)
            if mine_sources == ["Antigravity"]:
                short = "我·反重力"
            elif mine_sources == ["Codex"]:
                short = "我·Codex"
            else:
                short = "我占用"
        else:
            label = "我在占用"
            short = "我占用"
    elif has_other:
        status = "other"
        if other_names:
            who = "+".join(other_names[:2])
            label = f"他人占用 · {who}"
            short = f"他·{other_names[0]}" if len(other_names) == 1 and len(other_names[0]) <= 8 else "他人占用"
        else:
            label = "他人占用 · 未知"
            short = "他·未知"
    else:
        status = "busy"
        label = "占用中 · 未知"
        short = "占用·未知"

    summary = _workload_summary(ordered[0][0], ordered[0][1], ordered[0][2])

    detail_lines: list[str] = [label]
    for item, owner, source in ordered[:3]:
        line = _workload_summary(item, owner, source)
        if owner == "mine":
            tag = f"我·{source}" if source else "我"
        elif owner == "other":
            tag = f"他人·{source}" if source else "他人·未知"
        else:
            tag = "未知"
        detail_lines.append(f"[{tag}] {line}")

    return {
        "status": status,
        "label": label,
        "short": short,
        "summary": summary,
        "detail": "\n".join(detail_lines),
    }
