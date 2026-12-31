"""Jarvis owns report destinations. Worker briefs and output are never paths to write."""
import os
import re
import secrets
from pathlib import Path

from . import run_ledger

REPORT_NOTE = (
    "Chỉ điều tra, không ghi file. crew sẽ lưu báo cáo từ manifest. Nêu nguyên nhân trong summary, "
    "ghi các giả thuyết, căn cứ và kết quả kiểm chứng chi tiết trong evidence, "
    "ghi giới hạn trong risks và cách sửa trong next_action. Không bịa bằng chứng."
)
_WRITE_REPORT = re.compile(
    r"\b(?:write|save|store|export|ghi|lưu|xuất)\b[\w \t-]{0,64}\b(?:report|rca|báo cáo)\b"
    r"(?:[ \t]+(?:to|in|at|into|tại|vào|ra|ở|file|tệp)){0,3}[\s:`'\"=]*"
    r"(?:[^\s]*company-runs/|\$(?:RUN|\{RUN\})/)",
    re.IGNORECASE,
)


def check_request(pairs, run, name):
    if any(role == "debugger" and _WRITE_REPORT.search(brief) for role, brief, _ in pairs):
        raise ValueError("Không giao debugger ghi báo cáo ngoài dự án. Bỏ yêu cầu ghi file trong brief "
                         "và dùng crew --run <slug> --report <name.md> debugger:hard <brief>.")
    if name is None:
        return
    if not run or len(pairs) != 1 or pairs[0][0] not in {"debugger", "researcher"}:
        raise ValueError("--report requires --run <slug> and a single debugger or researcher task")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}\.md", name):
        raise ValueError("--report expects a plain Markdown filename, e.g. playback-rca.md")


def destination(directory: Path, name: str) -> Path:
    target = directory / name
    run_ledger._check_no_symlink_ancestors(target)
    if target.is_symlink() or target.exists():
        raise ValueError(f"report already exists: {target}")
    return target


def _markdown(manifest):
    if not all(isinstance(manifest.get(key), str) for key in ("task_id", "summary", "next_action")):
        raise ValueError("missing or invalid report fields")
    if not manifest["task_id"].strip() or not manifest["summary"].strip() or manifest.get("files_changed") != []:
        raise ValueError("expected a task ID, summary and no changed files for a read-only report")
    lines = [f"# {manifest['task_id']}", "", manifest["summary"]]
    for field, title in (("evidence", "Bằng chứng"), ("tests", "Kiểm thử"), ("risks", "Rủi ro")):
        items = manifest.get(field)
        if not isinstance(items, list) or (field == "evidence" and not any(str(item).strip() for item in items)):
            raise ValueError(f"invalid {field}")
        if items:
            lines.extend(["", f"## {title}", ""])
        for item in items:
            if (field == "tests" and isinstance(item, dict) and isinstance(item.get("command"), str)
                    and item.get("result") in ("pass", "fail", "not_run")):
                item = f"{item['result']} — {item['command']}"
            elif field == "tests" or not isinstance(item, str):
                raise ValueError(f"invalid entry in {field}")
            lines.append("- " + item)
    if manifest["next_action"]:
        lines.extend(["", "## Hướng khắc phục", "", manifest["next_action"]])
    return "\n".join(lines) + "\n"


def publish(target, manifest):
    """Publish only complete reports. A concurrent writer must never be overwritten."""
    if manifest.get("status") != "completed" or manifest.get("requires_decision") is not False:
        raise ValueError("report needs a completed manifest with no pending decision")
    content = _markdown(manifest)
    destination(target.parent, target.name)
    directory = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        temp = f".report-{secrets.token_hex(12)}"
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(content)
            os.link(temp, target.name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
        finally:
            os.unlink(temp, dir_fd=directory)
    finally:
        os.close(directory)
