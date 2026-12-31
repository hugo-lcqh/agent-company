"""Local measurements, opt-in ordering, and repeated tool result detection."""

import json
import math

from .dispatch_guard import digest


def loop_detected(events):
    for size in (1, 2, 3):
        if len(events) >= 4 * size and events[-4 * size :] == events[-size:] * 4:
            return True
    return False


def metrics(lines):
    history = []
    repeated = False
    counts = {}
    for line in lines.splitlines():
        if not line.startswith("{") or len(line) > 2_000_000:
            continue
        try:
            data = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(data, dict):
            continue
        if data.get("type") == "turn.completed" and isinstance(data.get("usage"), dict):
            counts = data["usage"]
        item = data.get("item")
        if data.get("type") != "item.completed" or not isinstance(item, dict):
            continue
        if item.get("type") == "command_execution" and "aggregated_output" in item:
            call = [
                item.get("command"),
                item["aggregated_output"],
                item.get("exit_code"),
            ]
        elif item.get("type") == "mcp_tool_call" and (
            "result" in item or "error" in item
        ):
            call = [
                item.get("server"),
                item.get("tool"),
                item.get("arguments"),
                item.get("result"),
                item.get("error"),
            ]
        else:
            continue
        history.append(digest(json.dumps(call, sort_keys=True)))
        repeated |= loop_detected(history)
    return dict(counts, loop_detected=repeated)


def record(db, attempt, values):
    def number(name):
        value = values.get(name)
        if (
            type(value) in ((float, int) if name == "cost_usd" else (int,))
            and 0 <= value < 10**12
            and math.isfinite(value)
        ):
            return value

    def write(c):
        c.execute("""CREATE TABLE IF NOT EXISTS model_usage(
             attempt TEXT PRIMARY KEY REFERENCES attempts(attempt_id) ON DELETE CASCADE,
             input_tokens INTEGER,output_tokens INTEGER,cost_usd REAL,loop INTEGER)""")
        c.execute(
            "INSERT OR REPLACE INTO model_usage VALUES(?,?,?,?,?)",
            (
                attempt,
                number("input_tokens"),
                number("output_tokens"),
                number("cost_usd"),
                int(values.get("loop_detected") is True),
            ),
        )

    db._run_write(write)


def order(db, entries, chain):
    if chain not in ("fast", "code") or len(entries) < 2:
        return entries
    stats = db._run_read(
        lambda c: list(
            c.execute("""SELECT engine,model,count(*),avg(outcome='ok'),avg(duration_ms)
      FROM attempts WHERE started_at>strftime('%s','now')-86400 AND outcome NOT IN ('running','cooldown_skip')
      AND duration_ms IS NOT NULL GROUP BY engine,model HAVING count(*)>=3""")
        )
    )
    scores = {
        (e, m): success - min(ms / 600000, 1) * (0.35 if chain == "fast" else 0.1)
        for e, m, n, success, ms in stats
    }
    return sorted(
        entries, key=lambda item: -scores.get((item["engine"], item["model"]), 0.75)
    )
