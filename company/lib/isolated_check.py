"""Run a local image against an explicit allowlist of disposable source copies."""

import argparse
import json
import re
import subprocess
import tempfile
import uuid
from pathlib import Path

from . import acceptance, memory_guard, run_ledger


def command(argv):
    parser = argparse.ArgumentParser(
        prog="crew isolate",
        description="No pull, network, credentials or writable project mount.",
    )
    parser.add_argument("--image", required=True)
    parser.add_argument("--file", action="append", required=True)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--timeout", type=int, default=60)
    parser.add_argument("cmd", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[a-z0-9][a-zA-Z0-9._/:@-]{0,255}", args.image):
        parser.error("invalid image reference")
    if len(args.cmd) < 2 or args.cmd[0] != "--" or not 1 <= args.timeout <= 300:
        parser.error("specify -- COMMAND and timeout 1..300")
    try:
        return run(
            Path.cwd(),
            args.file,
            args.image,
            args.cmd[1:],
            args.timeout,
            dry_run=args.dry_run,
        )
    except subprocess.TimeoutExpired:
        return 124


def validate_image(image):
    if not re.fullmatch(r"[a-z0-9][a-zA-Z0-9._/:@-]{0,255}", image):
        raise ValueError("invalid image reference")


def run(root, files, image, argv, timeout, dry_run=False, **streams):
    validate_image(image)
    if not files or not argv or not argv[0] or not 1 <= timeout <= 300:
        raise ValueError("provide source files, command and timeout")
    with tempfile.TemporaryDirectory(prefix="crew-check-") as tmp:
        base = Path(tmp).resolve()
        base.chmod(0o755)
        total = 0
        for rel in files:
            path = acceptance.safe_path(root, rel)
            if any(part.startswith(".") for part in Path(rel).parts) or re.search(
                "secret|credential|passwd|password|token|private|auth[.]|[.](pem|p12|key|env)$",
                rel,
                re.IGNORECASE,
            ):
                raise ValueError("secret or hidden file")
            if not path.is_file() or path.stat().st_nlink != 1:
                raise ValueError("expected a single regular source file")
            text = memory_guard._read_regular_file_bounded(
                path, max_bytes=1_000_000, errors="strict"
            )
            total += len(text.encode())
            if total > 5_000_000 or run_ledger.find_pii_or_secret_violations(text):
                raise ValueError("source too large or sensitive")
            target = base / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            for directory in target.parents:
                if directory == base:
                    break
                directory.chmod(0o755)
            with target.open("x", encoding="utf-8") as out:
                out.write(text)
            target.chmod(0o444)
        name = "crew-check-" + uuid.uuid4().hex
        cmd = [
            "docker",
            "run",
            "--rm",
            "--name",
            name,
            "--pull=never",
            "--network=none",
            "--read-only",
            "--user=65534:65534",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--pids-limit=64",
            "--memory=256m",
            "--cpus=1",
            "--tmpfs=/tmp:rw,nosuid,nodev,noexec,size=64m",
            "--mount",
            f"type=bind,src={base},dst=/input,readonly",
            "--workdir=/input",
            "--entrypoint",
            argv[0],
            image,
            *argv[1:],
        ]
        if dry_run:
            print(json.dumps(cmd))
            return 0
        # Docker client uses its local configuration. Never pass host env flags to the container.
        try:
            return subprocess.run(
                cmd, stdin=subprocess.DEVNULL, timeout=timeout, check=False, **streams
            ).returncode
        except subprocess.TimeoutExpired:
            subprocess.run(["docker", "rm", "-f", name], timeout=15, check=False)
            raise
