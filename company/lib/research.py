"""Source metadata checks. No URL requests or evaluation of factual correctness."""

import datetime
import re
from urllib.parse import urlsplit

REPORT_NOTE = (
    "Chỉ nghiên cứu, không ghi file. crew lưu báo cáo từ manifest. Nêu điều kiện áp dụng, "
    "đối chiếu tài liệu với mã tại commit cố định, ghi phần chưa kiểm chứng trong risks. "
    "Mỗi kết luận quan trọng phải có evidence theo mẫu của researcher."
)


def assess(manifest):
    missing, conflicts, sources = [], [], set()
    for i, item in enumerate(manifest.get("evidence", []), 1):
        try:
            claim, origin, date, location, verdict = (
                s.strip() for s in item.split("|")
            )
            if (
                not claim
                or not location
                or verdict not in {"supported", "disputed", "unknown"}
            ):
                raise ValueError
            url = urlsplit(origin)
            if not (
                url.scheme in {"http", "https"}
                and url.hostname
                and not url.username
                or re.fullmatch(r"local:[\w.-]+", origin)
            ):
                raise ValueError
            if not re.fullmatch(r"[0-9a-f]{40}", date):
                datetime.date.fromisoformat(date)
            sources.add(origin)
            if verdict != "supported":
                conflicts.append(i)
        except (ValueError, AttributeError):
            missing.append(i)
    return {
        "ready": bool(sources) and not (missing or conflicts),
        "sources": len(sources),
        "missing": missing,
        "needs_review": conflicts,
        "fact_checked": False,
    }


def verify(root, claims, db=None):
    """Verify local excerpts, keep only hashes and coordinates in shared state."""
    import hashlib
    import json

    from . import acceptance, memory_guard

    if not isinstance(claims, list) or not 1 <= len(claims) <= 100:
        raise ValueError("expected 1..100 claims")

    def key(value):
        return hashlib.sha256(value.encode()).hexdigest()

    checked = []
    budget = 16_000_000
    for claim in claims:
        if (
            not isinstance(claim, dict)
            or not isinstance(claim.get("claim"), str)
            or not claim["claim"].strip()
        ):
            raise ValueError("missing claim")
        sources = claim.get("sources")
        if not isinstance(sources, list) or len(sources) > 20:
            raise ValueError("expected sources")
        seen, contents, quotes, publishers = set(), set(), set(), set()
        matches = []
        for s in sources:
            if not isinstance(s, dict) or any(
                not isinstance(s.get(k), str) or not s[k].strip()
                for k in ("url", "quote", "file", "stance")
            ):
                raise ValueError("missing source fields")
            origin = urlsplit(s["url"])
            if (
                origin.scheme not in ("https", "http")
                or not origin.hostname
                or origin.username is not None
                or s["stance"] not in ("support", "dispute", "unknown")
            ):
                raise ValueError("invalid URL or stance")
            site = _site(origin)
            publisher = s.get("publisher", site)
            if not isinstance(publisher, str) or not publisher.strip():
                raise ValueError("expected nonempty publisher")
            publisher = key(" ".join(publisher.casefold().split()))
            path = acceptance.safe_path(root, s["file"])
            text = memory_guard._read_regular_file_bounded(
                path, max_bytes=min(2_000_000, budget), errors="strict"
            )
            budget -= len(text.encode())
            quote = s["quote"].strip()
            pos = text.find(quote)
            content = key(" ".join(text.split()))
            exact = key(" ".join(quote.split()))
            distinct = (
                site not in seen
                and publisher not in publishers
                and content not in contents
                and exact not in quotes
            )
            if pos >= 0 and distinct and s["stance"] == "support":
                seen.add(site)
                publishers.add(publisher)
                contents.add(content)
                quotes.add(exact)
            matches.append(
                {
                    "origin": key(s["url"]),
                    "publisher": publisher,
                    "file": key(s["file"]),
                    "content": content,
                    "quote": exact,
                    "line": text.count("\n", 0, pos) + 1 if pos >= 0 else None,
                    "stance": s["stance"],
                }
            )
        ready = len(seen) >= 2 and all(
            m["line"] and m["stance"] == "support" for m in matches
        )
        checked.append(
            {
                "claim": key(claim["claim"]),
                "ready": ready,
                "distinct_sources": len(seen),
                "matches": matches,
            }
        )
    report = {
        "ready": all(x["ready"] for x in checked),
        "fact_checked": False,
        "claims": checked,
    }
    raw = json.dumps(report, sort_keys=True)
    if db:

        def save(c):
            c.execute(
                "CREATE TABLE IF NOT EXISTS research_evidence(id TEXT PRIMARY KEY, evidence TEXT, stamp REAL)"
            )
            c.execute(
                "INSERT OR IGNORE INTO research_evidence VALUES(?,?,strftime('%s','now'))",
                (key(raw), raw),
            )

        db._run_write(save)
    return dict(report, id=key(raw))


def questions_for(question):
    if not question or len(question) > 1024:
        raise ValueError("provide a question of up to 1024 characters")
    result = list(
        dict.fromkeys(q.strip() for q in re.split(r"[?？;\n]+", question) if q.strip())
    )
    if not 1 <= len(result) <= 10:
        raise ValueError("expected 1..10 questions")
    return result


def synthesize(root, claims, question, db=None):
    """Match questions only against checked material. Never interpolate into a shell."""
    from .retrieval import tokens

    questions = questions_for(question)
    report = verify(root, claims, db)
    sections = []
    for q in questions:
        terms = tokens(q) - {
            "là",
            "gì",
            "có",
            "và",
            "ở",
            "cho",
            "tại",
            "sao",
            "không",
            "the",
            "is",
            "why",
            "how",
            "what",
            "are",
            "do",
        }
        selected = []
        status = set()
        for entry, checked in zip(claims, report["claims"]):
            if not terms.intersection(tokens(entry["claim"])):
                continue
            refs = [
                {"url": source["url"], "line": m["line"], "stance": m["stance"]}
                for source, m in zip(entry["sources"], checked["matches"])
            ]
            state = (
                "disputed"
                if any(r["line"] and r["stance"] == "dispute" for r in refs)
                else "corroborated"
                if checked["ready"]
                else "insufficient"
            )
            status.add(state)
            selected.append(
                {"text": entry["claim"], "key": checked["claim"], "sources": refs}
            )
        result = next(
            (s for s in ("disputed", "insufficient", "corroborated") if s in status),
            "missing",
        )
        sections.append({"question": q, "status": result, "conclusions": selected})
    return {
        "id": report["id"],
        "ready": all(s["status"] == "corroborated" for s in sections),
        "fact_checked": False,
        "questions": sections,
    }


def _site(origin):
    domain = origin.hostname.rstrip(".").lower().split(".")
    suffix = (
        3
        if len(domain[-1]) == 2
        and domain[-2:-1]
        and domain[-2] in {"co", "org", "com", "gov", "net", "edu"}
        else 2
    )
    return ".".join(domain[-suffix:])


def discover(question, search):
    """Group candidate citations. Only local verification can attest a quote."""
    from . import run_ledger

    def sensitive(text):
        return bool(
            re.search(r"[^\s@]+@[^\s@]+", text)
            or run_ledger.find_pii_or_secret_violations(text)
        )

    questions = questions_for(question)
    if sensitive(question):
        raise ValueError("only public questions without personal data or credentials")
    answers = []
    for index, q in enumerate(questions, 1):
        result = search(q, index)
        citations = {}
        sites = set()
        invalid = 0
        disputed = False
        for value in result.get("evidence", []):
            if assess({"evidence": [value]})["missing"]:
                invalid += 1
                continue
            claim, url, date, location, stance = (s.strip() for s in value.split("|"))
            origin = urlsplit(url)
            if not origin.hostname or origin.username is not None or sensitive(value):
                invalid += 1
                continue
            site = _site(origin)
            sites.add(site)
            disputed |= stance == "disputed"
            citations.setdefault(claim, []).append(
                {
                    "site": site,
                    "url": url,
                    "date": date,
                    "location": location,
                    "stance": stance,
                }
            )
        sufficient = (
            bool(citations)
            and not invalid
            and result.get("status") == "completed"
            and all(
                len({r["site"] for r in refs}) >= 2
                and all(r["stance"] == "supported" for r in refs)
                for refs in citations.values()
            )
        )
        status = (
            "disputed"
            if disputed
            else "needs_verification"
            if sufficient
            else "insufficient"
        )
        answers.append(
            {
                "question": q,
                "status": status,
                "sources": len(sites),
                "invalid": invalid,
                "claims": citations,
            }
        )
    return {"ready": False, "fact_checked": False, "questions": answers}


def command(argv, db, search=None):
    import argparse
    import json
    from pathlib import Path

    from .memory_guard import _read_regular_file_bounded

    parser = argparse.ArgumentParser(prog="crew research")
    parser.add_argument(
        "file",
        type=Path,
        nargs="?",
        help="JSON array of claims with local source excerpts",
    )
    parser.add_argument("--question", help="summarize checked claims by question")
    parser.add_argument(
        "--discover",
        action="store_true",
        help="ask a read-only researcher for public source candidates, one call per question",
    )
    parser.add_argument("--run", help="unique SLUG-research for discovery")
    args = parser.parse_args(argv)
    if args.discover:
        if not args.question or not args.run or args.file or not search:
            parser.error(
                "discovery requires --question and --run SLUG-research without a file"
            )
        report = discover(args.question, lambda q, i: search(q, i, args.run))
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return (
            0
            if all(q["status"] == "needs_verification" for q in report["questions"])
            else 1
        )
    if not args.file or args.run:
        parser.error("provide a file or use --discover")
    claims = json.loads(
        _read_regular_file_bounded(
            args.file.absolute(), max_bytes=512000, errors="strict"
        )
    )
    report = (
        verify(Path.cwd(), claims, db)
        if args.question is None
        else synthesize(Path.cwd(), claims, args.question, db)
    )
    print(json.dumps(report, indent=2))
    return 0 if report["ready"] else 1
