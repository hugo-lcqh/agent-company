"""Local diagnostics. Omit prompts, paths, question text, excerpts and artifact content."""

import argparse
import html
import json
import os

from .run_ledger import sanitize_error_excerpt


def rows(db, run=None):
    def read(c):
        tables = {
            r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }

        def query(sql):
            return [dict(r) for r in c.execute(sql, (run, run))]

        items = query("""SELECT run_id,task_id,role,status,fail_count,manifest_path IS NOT NULL AS has_manifest,
            (SELECT count(*) FROM attempts a WHERE a.run_id=t.run_id AND a.task_id=t.task_id) AS attempts,
            (SELECT sum(duration_ms) FROM attempts a WHERE a.run_id=t.run_id AND a.task_id=t.task_id) AS engine_ms,
            (SELECT outcome FROM attempts a WHERE a.run_id=t.run_id AND a.task_id=t.task_id
             ORDER BY started_at DESC LIMIT 1) AS last_outcome,
            CASE WHEN summary LIKE '%outcome_unknown%' THEN 'outcome_unknown' ELSE '' END AS alert
            FROM tasks t WHERE (? IS NULL OR run_id=?) ORDER BY updated_at DESC LIMIT 150""")
        result = {
            "tasks": items,
            "pending": query("""SELECT run_id,task_id,gate_id,source FROM decision_gates
            WHERE status='pending' AND (? IS NULL OR run_id=?) ORDER BY created_at DESC LIMIT 150"""),
        }
        has_usage = "model_usage" in tables
        usage = (
            """sum(input_tokens+output_tokens) AS tokens,sum(cost_usd) AS cost_usd,
                    count(cost_usd) AS billed_samples,sum(loop) AS repeated_calls"""
            if has_usage
            else "NULL AS tokens,NULL AS cost_usd"
        )
        join = "LEFT JOIN model_usage ON attempt_id=attempt" if has_usage else ""
        result["models"] = query(f"""SELECT engine,model,count(*) AS attempts,
                round(100.0*avg(outcome='ok'),1) AS success_pct,round(avg(duration_ms)) AS avg_ms,{usage}
                FROM attempts {join} WHERE (? IS NULL OR run_id=?) AND outcome NOT IN ('running','cooldown_skip')
                GROUP BY engine,model ORDER BY engine,model LIMIT 150""")
        if "dispatch_audit" in tables:
            result["audit"] = (
                query("""SELECT run, task, result, queue_ms, evidence AS worker_evidence, substr(output_sha,1,12) AS revision
                FROM dispatch_audit WHERE (? IS NULL OR run=?) ORDER BY recorded DESC LIMIT 150""")
            )
        if "plan_checks" in tables:
            result["checks"] = (
                query("""SELECT run,task,kind,state,reason,substr(token,1,10) AS attempt,
                substr(revision,1,12) AS revision FROM plan_checks
                WHERE (? IS NULL OR run=?) ORDER BY stamp DESC LIMIT 512""")
            )
        if "plan_jobs" in tables:
            result["plan"] = (
                query("""SELECT name,id,state AS acceptance,CASE WHEN state IN ('outcome_unknown','failed','unverified','blocked') THEN owner END AS token FROM plan_jobs WHERE (? IS NULL OR name=?)
                ORDER BY stamp DESC LIMIT 512""")
            )
        if "dispatch_receipts" in tables:
            result["dispatch"] = (
                query("""SELECT run,task,state,repeats,token FROM dispatch_receipts
                WHERE (? IS NULL OR run=?) AND state IN ('dispatched','outcome_unknown','failed','abort','accept','blocked','invalid')
                ORDER BY stamp DESC LIMIT 150""")
            )
        return result

    return db._run_read(read)


def command(argv, db):
    parser = argparse.ArgumentParser(prog="crew dashboard")
    parser.add_argument("--run")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--html")
    parser.add_argument("--watch", type=int, metavar="SECONDS")
    args = parser.parse_args(argv)
    if args.watch is not None:
        if args.html or not 1 <= args.watch <= 3600:
            parser.error("--watch accepts 1..3600 seconds with terminal or JSON")
        import sys
        import time

        try:
            while True:
                if sys.stdout.isatty() and not args.json:
                    print("\033[2J\033[H", end="")
                command(
                    (["--run", args.run] if args.run else [])
                    + (["--json"] if args.json else []),
                    db,
                )
                sys.stdout.flush()
                time.sleep(args.watch)
        except KeyboardInterrupt:
            return 0
    data = rows(db, args.run)
    for section in data.values():
        for row in section:
            for key, value in row.items():
                if isinstance(value, str) and key not in ("token", "gate_id"):
                    row[key] = sanitize_error_excerpt(value, max_len=100)
    if not args.html:
        if args.json:
            print(json.dumps(data, ensure_ascii=False, indent=2))
        else:
            for key, group in data.items():
                print(f"{key} ({len(group)})")
                for row in group:
                    print(
                        "  "
                        + "  ".join(
                            f"{k}={v}"
                            for k, v in row.items()
                            if v is not None and v != ""
                        )
                    )
        return 0
    doc = [
        """<!doctype html><html lang="vi"><meta charset="utf-8">
    <meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
    <meta name="viewport" content="width=device-width,initial-scale=1"><title>Jarvis · Điều phối</title>
    <style>body{margin:4%;background:#f3f5f4;color:#142537;font:16px system-ui}section{overflow:auto}
    table{width:100%;text-align:left;background:white;border-collapse:collapse}th,td{padding:12px;border-bottom:1px solid #dae3e3}
    th{background:#133249;color:white}td{font:14px monospace}.warn{color:#962f12;background:#fff3eb}</style>
    <h1>Jarvis · Điều phối</h1><p>Bản chụp cục bộ. Khi kết quả chưa rõ, kiểm tra thay đổi trước khi dùng crew reconcile.
    Xem quyết định đang chờ bằng crew needs-you. Có manifest chưa đủ để xác nhận đã nghiệm thu.</p>"""
    ]
    titles = {
        "models": "Hiệu suất theo mô hình",
        "tasks": "Tác vụ",
        "pending": "Đang chờ duyệt",
        "dispatch": "Lượt cần theo dõi",
        "plan": "Kế hoạch",
        "checks": "Tiêu chí và kiểm thử",
        "audit": "Kiểm chứng từng lượt",
    }
    for name, group in data.items():
        doc.append(f"<h2>{titles[name]} · {len(group)}</h2>")
        if not group:
            continue
        doc.append(
            "<section><table><tr>"
            + "".join(f"<th>{k}</th>" for k in group[0])
            + "</tr>"
        )
        for row in group:
            doc.append("<tr>")
            for cell in row.values():
                cls = (
                    "warn"
                    if cell
                    in {
                        "blocked",
                        "failed",
                        "outcome_unknown",
                        "needs_you",
                        "unverified",
                    }
                    else ""
                )
                doc.append(
                    f'<td class="{cls}">{html.escape(str(cell)) if cell is not None else "—"}</td>'
                )
            doc.append("</tr>")
        doc.append("</table></section>")
    with os.fdopen(
        os.open(args.html, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
        "w",
        encoding="utf-8",
    ) as stream:
        stream.write("".join(doc) + "</html>")
    print(args.html)
    return 0
