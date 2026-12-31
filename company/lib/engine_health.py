"""Engine telemetry, failure classification, cooldown parsing, and chain health summary.

Pure Python 3.12+ standard library implementation providing:
- Failure classification separating `account_blocked` from `quota_exceeded`,
  `permission_denied`, `timeout`, and generic `failed`.
- Cooldown duration parsing (`Resets in ...`, `CREW_COOLDOWN`, `CREW_BLOCKED_COOLDOWN`)
  compatible with `bin/crew` and `cooldowns.json`.
- Sliding-window aggregation over SQLite Run Ledger `attempts`, active `cooldowns.json`,
  and effective `chains.json` + `chains.local.json` chains.
- Compact text formatting for `crew health`.
"""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

try:
    from . import run_ledger
except ImportError:  # pragma: no cover - direct module import fallback
    import run_ledger  # type: ignore[no-redef]

DEFAULT_QUOTA_COOLDOWN = "15m"
DEFAULT_BLOCKED_COOLDOWN = "4h"
MIN_PARSED_RESET_SEC = 60
MAX_QUOTA_COOLDOWN_SEC = 4 * 3600
MAX_ERROR_CLASSIFY_CHARS = 2_000
MAX_ERROR_CLASSIFY_LINES = 20

COMPANY_DIR_ENV = "CREW_COMPANY_DIR"
RUNS_DIR_ENV = "CREW_RUNS_DIR"
COOLDOWN_ENV = "CREW_COOLDOWN"
BLOCKED_COOLDOWN_ENV = "CREW_BLOCKED_COOLDOWN"

DEFAULT_COMPANY_DIR = Path("~/.claude/company")
DEFAULT_RUNS_DIR = Path("~/.cache/company-runs")
COOLDOWNS_FILENAME = "cooldowns.json"
CHAINS_FILENAME = "chains.json"
CHAINS_LOCAL_FILENAME = "chains.local.json"

ACCOUNT_BLOCKED_RE = re.compile(
    r"violation of terms of service|"
    r"disabled in this account|"
    r"account[\s_-]*(?:is\s+|has\s+been\s+)?(?:suspended|disabled|banned)",
    re.IGNORECASE,
)

PERMISSION_DENIED_RE = re.compile(
    r"\b(?:user denied permission for|permission check failed for)\s+[a-z_]+"
    r"|\b(?:write_file|edit_file)\b[^\n]{0,100}\bpermission denied\b",
    re.IGNORECASE,
)

QUOTA_RE = re.compile(
    r"usage limit|"
    r"quota reached|"
    r"quota exceeded|"
    r"rate limit|"
    r"too many requests|"
    r"\b429\b|"
    r"resource_exhausted",
    re.IGNORECASE,
)

RESET_RE = re.compile(
    r"resets in\s+(?:(\d+)\s*h)?\s*(?:(\d+)\s*m)?\s*(?:(\d+)\s*s)?",
    re.IGNORECASE,
)

_DURATION_RE = re.compile(r"(\d+)([smh]?)", re.IGNORECASE)

_NON_TERMINAL_OUTCOMES = frozenset({"running", "cooldown_skip"})


def parse_duration_seconds(value: str | int | float, *, label: str = "duration") -> int:
    """Parse a duration like '15m', '4h', '90s', '0', or numeric seconds into non-negative int seconds."""
    if isinstance(value, bool):
        raise ValueError(f"Invalid {label}: {value!r}")
    if isinstance(value, (int, float)):
        if math.isnan(value) or math.isinf(value) or value < 0:
            raise ValueError(f"Invalid {label}: {value!r}")
        return int(value)
    if not isinstance(value, str):
        raise ValueError(f"Invalid {label}: {value!r}")
    match = _DURATION_RE.fullmatch(value.strip())
    if not match:
        raise ValueError(f"Bad {label} {value!r} (use e.g. 15m, 90s, 4h, or 0)")
    unit = match.group(2).lower()
    multiplier = {"": 1, "s": 1, "m": 60, "h": 3600}[unit]
    return int(match.group(1)) * multiplier


def classify_failure(text: str | None, timed_out: bool = False) -> str:
    """Tool denials are terminal for this task, not a provider cooldown."""
    if timed_out:
        return "timeout"
    body = text or ""
    if PERMISSION_DENIED_RE.search(body):
        return "permission_denied"
    if ACCOUNT_BLOCKED_RE.search(body):
        return "account_blocked"
    if QUOTA_RE.search(body):
        return "quota_exceeded"
    return "failed"


def parse_cooldown_policy(
    error_text: str | None,
    *,
    timed_out: bool = False,
    default_cooldown: str | int | None = None,
    blocked_cooldown: str | int | None = None,
) -> tuple[str, int]:
    """Return `(outcome, cooldown_seconds)` based on the tail of the CLI error."""
    lines = [line for line in (error_text or "").splitlines() if line.strip()]
    error_tail = "\n".join(lines[-MAX_ERROR_CLASSIFY_LINES:])[-MAX_ERROR_CLASSIFY_CHARS:]
    outcome = classify_failure(error_tail, timed_out=timed_out)
    if outcome == "account_blocked":
        raw_blocked = (
            os.environ.get(BLOCKED_COOLDOWN_ENV, DEFAULT_BLOCKED_COOLDOWN)
            if blocked_cooldown is None
            else blocked_cooldown
        )
        duration = parse_duration_seconds(raw_blocked, label=BLOCKED_COOLDOWN_ENV)
        return outcome, duration

    if outcome == "quota_exceeded":
        raw_quota = (
            os.environ.get(COOLDOWN_ENV, DEFAULT_QUOTA_COOLDOWN)
            if default_cooldown is None
            else default_cooldown
        )
        default_cd = parse_duration_seconds(raw_quota, label=COOLDOWN_ENV)
        if default_cd <= 0:
            return outcome, 0
        match = RESET_RE.search(error_tail)
        if match and any(match.groups()):
            hrs, mins, secs = (int(g or 0) for g in match.groups())
            parsed = hrs * 3600 + mins * 60 + secs
            if parsed > 0:
                return outcome, max(MIN_PARSED_RESET_SEC, min(parsed, MAX_QUOTA_COOLDOWN_SEC))
        return outcome, default_cd

    return outcome, 0


def parse_cooldown_seconds(
    error_text: str | None,
    *,
    timed_out: bool = False,
    default_cooldown: str | int | None = None,
    blocked_cooldown: str | int | None = None,
) -> int:
    """Return cooldown duration in seconds for an engine error, or 0 if no cooldown applies."""
    _, duration = parse_cooldown_policy(
        error_text,
        timed_out=timed_out,
        default_cooldown=default_cooldown,
        blocked_cooldown=blocked_cooldown,
    )
    return duration


def _resolve_cooldowns_path(cooldowns_path: str | Path | None) -> Path:
    if cooldowns_path is not None and str(cooldowns_path).strip():
        return Path(cooldowns_path).expanduser()
    runs_dir = Path(os.environ.get(RUNS_DIR_ENV, str(DEFAULT_RUNS_DIR))).expanduser()
    return runs_dir / COOLDOWNS_FILENAME


def _resolve_chains_paths(
    chains_path: str | Path | None,
    chains_local_path: str | Path | None,
) -> tuple[Path, Path]:
    if chains_path is not None and str(chains_path).strip():
        base = Path(chains_path).expanduser()
    else:
        env_co = os.environ.get(COMPANY_DIR_ENV, "").strip()
        if env_co:
            base = Path(env_co).expanduser() / CHAINS_FILENAME
        else:
            installed = DEFAULT_COMPANY_DIR.expanduser() / CHAINS_FILENAME
            repo_local = Path(__file__).resolve().parent.parent / CHAINS_FILENAME
            base = installed if installed.is_file() else repo_local

    if chains_local_path is not None and str(chains_local_path).strip():
        local = Path(chains_local_path).expanduser()
    else:
        local = base.parent / CHAINS_LOCAL_FILENAME

    return base, local


def _load_active_cooldowns(
    path: Path,
    now_ts: float,
    warnings: list[str],
) -> dict[str, dict[str, Any]]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        warnings.append(f"Failed to read cooldowns file {path}: {exc}")
        return {}
    if not isinstance(raw, dict):
        warnings.append(f"Cooldowns file {path} does not contain a JSON object")
        return {}

    active: dict[str, dict[str, Any]] = {}
    for label, info in raw.items():
        if not isinstance(label, str) or "/" not in label or not isinstance(info, dict):
            continue
        engine, _, model = label.partition("/")
        if not engine.strip() or not model.strip():
            continue
        try:
            until = float(info.get("until", 0))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(until) or until <= now_ts:
            continue

        raw_reason = str(info.get("reason") or "").strip()
        explicit_kind = str(
            info.get("outcome") or info.get("kind") or info.get("category") or ""
        ).strip().lower()
        if explicit_kind == "account_blocked":
            kind = "account_blocked"
        elif explicit_kind == "quota_exceeded":
            kind = "quota_exceeded"
        elif raw_reason.lower() == "account_blocked" or ACCOUNT_BLOCKED_RE.search(raw_reason):
            kind = "account_blocked"
        else:
            kind = "quota_exceeded"

        active[label] = {
            "engine": engine.strip(),
            "model": model.strip(),
            "until": until,
            "remaining_sec": max(0.0, round(until - now_ts, 1)),
            "kind": kind,
            "reason": raw_reason or kind,
        }
    return active


def _normalize_chain_entries(raw_entries: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_entries, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw_entries:
        if not isinstance(item, dict):
            continue
        engine = str(item.get("engine") or "").strip()
        model = str(item.get("model") or "").strip()
        if not engine or not model:
            continue
        entry: dict[str, Any] = {"engine": engine, "model": model}
        effort = item.get("effort")
        if isinstance(effort, str) and effort.strip():
            entry["effort"] = effort.strip()
        out.append(entry)
    return out


def load_effective_chains(
    chains_path: str | Path | None = None,
    chains_local_path: str | Path | None = None,
    *,
    warnings: list[str] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Load `chains.json` merged with `chains.local.json`, matching `bin/crew` precedence."""
    warn_list = warnings if warnings is not None else []
    base_path, local_path = _resolve_chains_paths(chains_path, chains_local_path)

    merged: dict[str, Any] = {}
    if base_path.is_file():
        try:
            data = json.loads(base_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                merged.update(data)
            else:
                warn_list.append(f"Chains file {base_path} does not contain a JSON object")
        except (OSError, ValueError) as exc:
            warn_list.append(f"Failed to read chains file {base_path}: {exc}")

    if local_path.is_file():
        try:
            local_data = json.loads(local_path.read_text(encoding="utf-8"))
            if isinstance(local_data, dict):
                merged.update(local_data)
            else:
                warn_list.append(f"Local chains file {local_path} does not contain a JSON object")
        except (OSError, ValueError) as exc:
            warn_list.append(f"Failed to read local chains file {local_path}: {exc}")

    effective: dict[str, list[dict[str, Any]]] = {}
    for key, value in merged.items():
        if key == "roles" and isinstance(value, dict):
            continue
        entries = _normalize_chain_entries(value)
        if entries:
            effective[str(key)] = entries

    # Expand `roles: {role: [...]}` overrides (highest precedence per `bin/crew:chain_for_role`)
    roles_map = merged.get("roles")
    if isinstance(roles_map, dict):
        for role_name, role_entries in roles_map.items():
            entries = _normalize_chain_entries(role_entries)
            if entries:
                effective[f"role:{role_name}"] = entries

    return effective


def _compute_p95(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil(0.95 * len(ordered)) - 1))
    return round(ordered[idx], 3)


def _load_attempts_in_window(
    db_path: str | Path | None,
    window_hours: float,
    now_ts: float,
    use_custom_now: bool,
    warnings: list[str],
) -> list[dict[str, Any]]:
    try:
        resolved_db = run_ledger.resolve_ledger_db_path(db_path)
        run_ledger._check_no_symlink_ancestors(resolved_db)
        run_ledger._reject_symlink(resolved_db, "Ledger DB path")
    except ValueError as exc:
        warnings.append(f"Invalid ledger db_path: {exc}")
        return []

    # Do not create an empty SQLite DB on a read-only health check if it doesn't exist yet.
    if not resolved_db.exists():
        return []

    try:
        ledger = run_ledger.RunLedger(resolved_db)
        if use_custom_now:
            all_attempts = ledger.list_attempts(window_hours=None)
            cutoff = now_ts - window_hours * 3600.0
            return [
                a
                for a in all_attempts
                if a.get("started_at") is not None
                and float(a["started_at"]) >= cutoff
                and float(a["started_at"]) <= now_ts + 1.0
            ]
        return ledger.list_attempts(window_hours=window_hours)
    except (sqlite3.Error, OSError, ValueError) as exc:
        warnings.append(f"Failed to read ledger attempts from {resolved_db}: {exc}")
        return []


def get_engine_health(
    window_hours: float = 24.0,
    db_path: str | Path | None = None,
    cooldowns_path: str | Path | None = None,
    chains_path: str | Path | None = None,
    chains_local_path: str | Path | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Compute sliding-window engine/model telemetry and effective chain readiness."""
    if (
        isinstance(window_hours, bool)
        or not isinstance(window_hours, (int, float))
        or not math.isfinite(float(window_hours))
        or float(window_hours) <= 0.0
    ):
        raise ValueError(f"window_hours must be a finite number > 0, got {window_hours!r}")
    if now is not None:
        if (
            isinstance(now, bool)
            or not isinstance(now, (int, float))
            or not math.isfinite(float(now))
        ):
            raise ValueError(f"now must be a finite timestamp, got {now!r}")

    use_custom_now = now is not None
    now_ts = time.time() if now is None else float(now)
    window = float(window_hours)
    warnings: list[str] = []

    attempts = _load_attempts_in_window(db_path, window, now_ts, use_custom_now, warnings)
    cooldowns = _load_active_cooldowns(_resolve_cooldowns_path(cooldowns_path), now_ts, warnings)
    effective_chains = load_effective_chains(
        chains_path=chains_path,
        chains_local_path=chains_local_path,
        warnings=warnings,
    )

    # Collect every known (engine, model) pair across chains, attempts, and active cooldowns
    known_pairs: set[tuple[str, str]] = set()
    for entries in effective_chains.values():
        for entry in entries:
            known_pairs.add((entry["engine"], entry["model"]))

    attempts_by_pair: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for att in attempts:
        engine = str(att.get("engine") or "").strip()
        model = str(att.get("model") or "").strip()
        if not engine or not model:
            continue
        pair = (engine, model)
        known_pairs.add(pair)
        attempts_by_pair.setdefault(pair, []).append(att)

    for cd in cooldowns.values():
        known_pairs.add((cd["engine"], cd["model"]))

    models_list: list[dict[str, Any]] = []
    models_by_label: dict[str, dict[str, Any]] = {}
    status_totals = {"healthy": 0, "degraded": 0, "cooled_down": 0, "blocked": 0}

    for engine, model in sorted(known_pairs):
        label = f"{engine}/{model}"
        pair_attempts = list(attempts_by_pair.get((engine, model), []))
        # Sort newest first for consecutive failure & latest outcome calculations
        pair_attempts.sort(
            key=lambda a: (float(a.get("started_at") or 0.0), str(a.get("attempt_id") or "")),
            reverse=True,
        )

        ok_count = 0
        quota_count = 0
        blocked_count = 0
        timeout_count = 0
        failed_count = 0
        other_count = 0
        finished_count = 0
        durations_sec: list[float] = []

        for att in pair_attempts:
            outcome = str(att.get("outcome") or "")
            if outcome == "ok":
                ok_count += 1
                finished_count += 1
            elif outcome == "quota_exceeded":
                quota_count += 1
                finished_count += 1
            elif outcome == "account_blocked":
                blocked_count += 1
                finished_count += 1
            elif outcome == "timeout":
                timeout_count += 1
                finished_count += 1
            elif outcome == "failed":
                failed_count += 1
                finished_count += 1
            else:
                other_count += 1
                if outcome not in _NON_TERMINAL_OUTCOMES:
                    finished_count += 1

            dur_ms = att.get("duration_ms")
            if dur_ms is not None and outcome not in _NON_TERMINAL_OUTCOMES:
                try:
                    ms_val = float(dur_ms)
                    if ms_val >= 0:
                        durations_sec.append(ms_val / 1000.0)
                except (TypeError, ValueError):
                    pass

        success_rate = round(ok_count / finished_count, 4) if finished_count > 0 else None
        avg_duration_sec = (
            round(sum(durations_sec) / len(durations_sec), 3) if durations_sec else None
        )
        p95_duration_sec = _compute_p95(durations_sec)

        # Consecutive failures from newest finished attempt backward; resets on 'ok'
        consecutive_failures = 0
        latest_finished_outcome: str | None = None
        for att in pair_attempts:
            outcome = str(att.get("outcome") or "")
            if outcome in _NON_TERMINAL_OUTCOMES:
                continue
            if latest_finished_outcome is None:
                latest_finished_outcome = outcome
            if outcome == "ok":
                break
            consecutive_failures += 1

        cd_info = cooldowns.get(label)
        if cd_info is not None:
            cooldown_remaining_sec = float(cd_info["remaining_sec"])
            cooldown_reason: str | None = str(cd_info["reason"])
            cooldown_is_blocked = cd_info["kind"] == "account_blocked"
        else:
            cooldown_remaining_sec = 0.0
            cooldown_reason = None
            cooldown_is_blocked = False

        if cooldown_is_blocked or latest_finished_outcome == "account_blocked":
            model_status = "blocked"
        elif cooldown_remaining_sec > 0:
            model_status = "cooled_down"
        elif consecutive_failures >= 2 or (
            finished_count >= 2 and success_rate is not None and success_rate < 0.5
        ):
            model_status = "degraded"
        else:
            model_status = "healthy"

        status_totals[model_status] += 1

        record = {
            "engine": engine,
            "model": model,
            "label": label,
            "attempts_total": len(pair_attempts),
            "ok_count": ok_count,
            "quota_count": quota_count,
            "blocked_count": blocked_count,
            "timeout_count": timeout_count,
            "failed_count": failed_count,
            "other_count": other_count,
            "success_rate": success_rate,
            "avg_duration_sec": avg_duration_sec,
            "p95_duration_sec": p95_duration_sec,
            "consecutive_failures": consecutive_failures,
            "cooldown_remaining_sec": cooldown_remaining_sec,
            "cooldown_reason": cooldown_reason,
            "status": model_status,
        }
        models_list.append(record)
        models_by_label[label] = record

    chains_out: dict[str, dict[str, Any]] = {}
    chain_totals = {"ready": 0, "degraded": 0, "exhausted": 0}

    for chain_name, raw_entries in effective_chains.items():
        chain_entries_out: list[dict[str, Any]] = []
        ready_entry: dict[str, Any] | None = None
        healthy_count = 0
        degraded_count = 0
        cooled_count = 0
        blocked_count_chain = 0

        for entry in raw_entries:
            label = f"{entry['engine']}/{entry['model']}"
            m = models_by_label[label]
            m_status = str(m["status"])
            if m_status == "healthy":
                healthy_count += 1
            elif m_status == "degraded":
                degraded_count += 1
            elif m_status == "cooled_down":
                cooled_count += 1
            elif m_status == "blocked":
                blocked_count_chain += 1

            entry_view: dict[str, Any] = {
                "engine": entry["engine"],
                "model": entry["model"],
                "label": label,
                "status": m_status,
                "cooldown_remaining_sec": m["cooldown_remaining_sec"],
                "cooldown_reason": m["cooldown_reason"],
                "success_rate": m["success_rate"],
                "consecutive_failures": m["consecutive_failures"],
            }
            if "effort" in entry:
                entry_view["effort"] = entry["effort"]

            chain_entries_out.append(entry_view)
            if ready_entry is None and m_status not in ("cooled_down", "blocked"):
                ready_entry = entry_view

        if ready_entry is None:
            chain_status = "exhausted"
        elif ready_entry["status"] == "degraded" or (healthy_count == 0 and degraded_count > 0):
            chain_status = "degraded"
        else:
            chain_status = "ready"

        chain_totals[chain_status] += 1
        chains_out[chain_name] = {
            "entries": chain_entries_out,
            "ready_entry": ready_entry,
            "healthy_count": healthy_count,
            "degraded_count": degraded_count,
            "cooled_count": cooled_count,
            "blocked_count": blocked_count_chain,
            "chain_status": chain_status,
        }

    return {
        "status": "ok",
        "generated_at": round(now_ts, 3),
        "window_hours": window,
        "summary": {
            "models_total": len(models_list),
            "healthy": status_totals["healthy"],
            "degraded": status_totals["degraded"],
            "cooled_down": status_totals["cooled_down"],
            "blocked": status_totals["blocked"],
            "attempts_total": len(attempts),
            "chains_ready": chain_totals["ready"],
            "chains_degraded": chain_totals["degraded"],
            "chains_exhausted": chain_totals["exhausted"],
        },
        "models": models_list,
        "models_by_label": models_by_label,
        "chains": chains_out,
        "warnings": warnings,
    }


def _fmt_sec(sec: float) -> str:
    total = max(0, int(round(sec)))
    if total >= 3600:
        hrs, rem = divmod(total, 3600)
        mins = rem // 60
        return f"{hrs}h{mins}m" if mins else f"{hrs}h"
    if total >= 60:
        mins, rem = divmod(total, 60)
        return f"{mins}m{rem}s" if rem else f"{mins}m"
    return f"{total}s"


def format_engine_health_text(report: dict[str, Any]) -> str:
    """Format a `get_engine_health()` report as concise multi-line text for `crew health`."""
    summary = report.get("summary") or {}
    window_hours = report.get("window_hours", 24.0)
    lines: list[str] = [
        f"Engine Health (window={window_hours:g}h): "
        f"{summary.get('healthy', 0)} healthy, "
        f"{summary.get('degraded', 0)} degraded, "
        f"{summary.get('cooled_down', 0)} cooled_down, "
        f"{summary.get('blocked', 0)} blocked "
        f"({summary.get('attempts_total', 0)} attempts)"
    ]

    chains = report.get("chains") or {}
    if chains:
        lines.append("")
        lines.append("Chains:")
        for name, info in chains.items():
            ready = info.get("ready_entry")
            ready_label = ready["label"] if isinstance(ready, dict) else "NONE"
            lines.append(
                f"  {name:<12} [{info.get('chain_status', '?'):<9}] "
                f"ready={ready_label} "
                f"(healthy={info.get('healthy_count', 0)}, "
                f"degraded={info.get('degraded_count', 0)}, "
                f"cooled={info.get('cooled_count', 0)}, "
                f"blocked={info.get('blocked_count', 0)})"
            )

    models = report.get("models") or []
    if models:
        lines.append("")
        lines.append("Models:")
        for m in models:
            sr = m.get("success_rate")
            sr_txt = f"{sr * 100:.0f}%" if isinstance(sr, (int, float)) else "-"
            avg_s = m.get("avg_duration_sec")
            p95_s = m.get("p95_duration_sec")
            lat_txt = (
                f"avg={avg_s:.1f}s p95={p95_s:.1f}s"
                if isinstance(avg_s, (int, float)) and isinstance(p95_s, (int, float))
                else "lat=-"
            )
            extras: list[str] = []
            consec = int(m.get("consecutive_failures") or 0)
            if consec > 0:
                extras.append(f"consec_fail={consec}")
            cd_rem = float(m.get("cooldown_remaining_sec") or 0.0)
            if cd_rem > 0:
                reason = m.get("cooldown_reason") or "cooldown"
                extras.append(f"cd={_fmt_sec(cd_rem)} ({reason})")
            if m.get("status") == "blocked":
                extras.append("check chains.local.json")
            extra_str = f" | {', '.join(extras)}" if extras else ""
            lines.append(
                f"  {m.get('label', '?'):<28} [{m.get('status', '?'):<11}] "
                f"n={m.get('attempts_total', 0)} ok={sr_txt} {lat_txt}{extra_str}"
            )

    warnings = report.get("warnings") or []
    if warnings:
        lines.append("")
        lines.append("Warnings:")
        for w in warnings:
            lines.append(f"  - {w}")

    return "\n".join(lines)
