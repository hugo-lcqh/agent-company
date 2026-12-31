"""Extract relevant, dated records before fencing. Never mix memory stores."""

import re
import unicodedata


def tokens(value):
    return set(re.findall(r"\w+", unicodedata.normalize("NFC", value).casefold()))


def select(text, query, filename, limit, budget, committed):
    lines = text.splitlines()
    terms = tokens(query or "")
    if query is not None and (not terms or len(query) > 512):
        raise ValueError("query must contain keywords and be at most 512 characters")
    fixed = committed or filename == "DECISIONS.md"
    if fixed:
        ordered = [(i, line, 0) for i, line in enumerate(lines)]
        if filename == "DECISIONS.md" and len(lines) > limit:
            raise ValueError("increase --max-lines to include all decisions")
    else:
        ordered = []
        for i, line in enumerate(lines):
            if not line.strip():
                continue
            score = len(tokens(line) & terms)
            if query and (
                not score
                or re.search(
                    r"\b(obsolete|superseded|hết hiệu lực|đã thay thế)\b",
                    line,
                    re.IGNORECASE,
                )
            ):
                continue
            ordered.append((i, line, score))

        def rank(row):
            date = re.search(r"\b\d{4}-\d{2}-\d{2}\b", row[1]) if query else None

            def weight(field):
                tag = (
                    re.search(r"\[" + field + r"=([0-5])\]", row[1], re.IGNORECASE)
                    if query
                    else None
                )
                return int(tag[1]) if tag else 2

            return (
                row[2],
                weight("priority"),
                weight("confidence"),
                date[0] if date else "",
                row[0],
            )

        ordered.sort(key=rank, reverse=True)
    selected, info = [], []
    for index, line, score in ordered:
        if len(selected) >= limit:
            break
        if len(line) + 1 > budget:
            if fixed or not selected:
                raise ValueError("insufficient budget for required context")
            continue
        date = re.search(r"\b\d{4}-\d{2}-\d{2}\b", line)
        info.append(
            {
                "line": index + 1,
                "date": date[0] if date else None,
                "matched_terms": score,
                "reason": "decision"
                if filename == "DECISIONS.md"
                else "index"
                if committed
                else "keyword"
                if score
                else "recent",
            }
        )
        selected.append(line)
        budget -= len(line) + 1
    return "\n".join(selected), info


def worker_context(root, store, query):
    """Opt-in context for this checkout only. No global or customer store."""
    from . import memory_guard

    report = memory_guard.load_memory_context(
        "repo",
        repo_path=root,
        memory_root=store,
        include_repo_committed=False,
        query=query[:512],
        max_chars=3600,
        wrap_untrusted=True,
    )
    content = report["context"]
    if len(content) > 4000:
        raise ValueError("context too large")
    return content


def excerpts(root, paths):
    """Dispatcher-selected text only. Do not infer filenames from untrusted prompts."""
    from pathlib import Path

    from . import acceptance, memory_guard, run_ledger

    if not 1 <= len(paths) <= 5 or len(set(paths)) != len(paths):
        raise ValueError("expected one to five distinct context files")
    chunks = []
    for rel in paths:
        p = acceptance.safe_path(root, rel)
        if (
            any(part.startswith(".") for part in Path(rel).parts)
            or re.search(
                r"secret|credential|passwd|password|token|private|auth[.]|[.](pem|p12|key|env|sh)$",
                rel,
                re.IGNORECASE,
            )
            or not re.fullmatch(r"[\w./ -]{1,240}", rel)
            or not p.is_file()
            or p.stat().st_nlink != 1
            or p.stat().st_size > 8000
        ):
            raise ValueError("unsafe or oversized context file")
        text = memory_guard._read_regular_file_bounded(
            p, max_bytes=8000, errors="strict"
        )
        if (
            not text.strip()
            or "\0" in text
            or run_ledger.find_pii_or_secret_violations(text)
        ):
            raise ValueError("empty, binary or sensitive context file")
        lines = "\n".join(
            f"{i} | {line}" for i, line in enumerate(text.splitlines(), 1)
        )
        chunks.append(memory_guard.quote_untrusted_text(rel, lines, escape_dollar=True))
    result = "\n".join(chunks)
    if len(result) > 10000:
        raise ValueError("context exceeds 10000 characters")
    return result
