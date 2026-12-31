"""Require positive runner evidence in addition to a successful process."""

import re
from pathlib import Path


def verdict(argv, output):
    args = [Path(s).name.lower() for s in argv]
    while args and (
        args[0] in ("env", "command", "exec")
        or "=" in args[0]
        or args[0] in ("-i", "--ignore-environment", "--")
    ):
        args.pop(0)
    if not args:
        return "unverified", "empty command"
    command = args[0]
    log = re.sub(r"\x1b\[[0-9;]*m", "", output)
    runner = command
    if command.startswith("python") and "-m" in args:
        pos = args.index("-m") + 1
        if pos < len(args):
            runner = args[pos]
    if command == "uv" and "run" in args:
        runner = next((a for a in args if a in ["pytest", "unittest"]), runner)
    count = 0
    if runner == "unittest":
        matches = re.findall(
            r"(?m)^Ran (\d{1,9}) tests? in [\d.]+s\s+OK(?: \(([^)\n]*)\))?[ \t]*$", log
        )
        if re.search(r"(?m)^(?:FAILED|ERROR:|FAIL:)", log):
            return "failed", "unittest errors"
        if len(matches) == 1 and len(re.findall("(?m)^Ran ", log)) == 1:
            n, details = matches[0]
            count = int(n)
            seen = set()
            for item in details.split(", ") if details else []:
                m = re.fullmatch(r"(skipped|expected failures)=(\d{1,9})", item)
                if not m or m[1] in seen:
                    return "unverified", "ambiguous unittest result"
                seen.add(m[1])
                count -= int(m[2])
    elif runner in ("pytest", "py.test"):
        summaries = re.findall(
            r"(?m)^=*\s*((?:\d{1,9} [a-zA-Z]+(?:, )?)+) in [0-9.]+s(?: \([0-9:]+\))?[ =]*$",
            log,
        )
        if re.search(r"(?m)^(?:FAILED |ERROR )", log) or any(
            re.search(r"\b[1-9]\d* (?:failed|errors?)\b", s) for s in summaries
        ):
            return "failed", "pytest errors"
        if len(summaries) == 1:
            count = sum(map(int, re.findall(r"(\d{1,9}) passed\b", summaries[0])))
    elif runner == "cargo" and "test" in args:
        if "test result: FAILED" in log:
            return "failed", "cargo errors"
        count = sum(
            map(
                int,
                re.findall(r"(?m)^test result: ok\. (\d{1,9}) passed; 0 failed", log),
            )
        )
    elif runner == "go" and "test" in args:
        if re.search(r"(?m)^FAIL\b", log):
            return "failed", "go errors"
        count = len(re.findall(r"(?m)^--- PASS: ", log))
    elif runner in ("jest", "vitest") or (
        runner in ("npm", "pnpm", "yarn", "node", "npx")
        and set(args) & {"test", "--test", "jest", "vitest"}
    ):
        if re.search(r"(?m)^\s*Tests:?\s+.*\b[1-9]\d* failed|^# fail [1-9]", log):
            return "failed", "JS test errors"
        count = sum(
            map(int, re.findall(r"(?m)^(?:\s*Tests:?\s+.*?(\d{1,9}) passed)", log))
        )
        count += sum(map(int, re.findall(r"(?m)^# pass (\d{1,9})$", log)))
    elif re.search(r"(?m)^Ran [0-9]+ tests? in ", log):
        return verdict(["unittest"], log)
    elif re.search(
        r"(?m)^=* *[0-9]+ (?:passed|skipped|failed|errors?|xfailed)\b.* in [0-9.]+s",
        log,
    ):
        return verdict(["pytest"], log)
    else:
        return "passed", "exit 0 (command only)"
    return (
        ("passed", f"{runner}: {count} passed")
        if count > 0
        else ("unverified", f"{runner}: no confirmed passing tests")
    )
