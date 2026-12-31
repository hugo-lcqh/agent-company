"""Check structured claims locally. Worker text is data, never a command."""

import hashlib
import json
import re
from functools import lru_cache
from pathlib import Path

from .memory_guard import _check_no_symlink_ancestors, _read_regular_file_bounded

ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}")


@lru_cache(maxsize=2)
def schema(name):
    return json.loads(
        (Path(__file__).resolve().parents[1] / "schemas" / (name + ".json")).read_text()
    )


def validate(value, spec, path="manifest"):
    kind = spec["type"]
    expected = {"object": dict, "array": list, "string": str, "boolean": bool}[kind]
    if not isinstance(value, expected):
        return [f"{path} must be {kind}"]
    if kind == "object":
        fields = spec["properties"]
        errors = [f"{path}.{k} missing" for k in spec["required"] if k not in value]
        if spec.get("additionalProperties") is False and value.keys() - fields.keys():
            errors.append(f"{path} contains unknown fields")
        for key in fields.keys() & value.keys():
            errors.extend(validate(value[key], fields[key], path + "." + key))
        return errors
    if kind == "array":
        if len(value) > 512:
            return [f"{path} exceeds 512 items"]
        return [
            error
            for i, item in enumerate(value)
            for error in validate(item, spec["items"], f"{path}[{i}]")
        ]
    if "enum" in spec and value not in spec["enum"]:
        return [f"{path} invalid choice"]
    return []


def layers(tasks):
    errors = validate(tasks, schema("architect")["properties"]["tasks"], "tasks")
    if errors:
        raise ValueError(errors[0])
    pending = {}
    for item in tasks:
        key = item["id"]
        if (
            not ID.fullmatch(key)
            or not key[-1].isalnum()
            or key in pending
            or not item["goal"].strip()
        ):
            raise ValueError("invalid/duplicate task or missing goal")
        deps = set(item["depends_on"])
        if len(deps) != len(item["depends_on"]):
            raise ValueError("duplicate dependency")
        pending[key] = deps
    if any(deps - pending.keys() for deps in pending.values()):
        raise ValueError("unknown dependency")
    groups = []
    while pending:
        ready = [k for k, deps in pending.items() if not deps]
        if not ready:
            raise ValueError("cyclic task dependencies")
        groups.append(ready)
        for k in ready:
            del pending[k]
        for deps in pending.values():
            deps.difference_update(ready)
    return groups


def problems(data, role=None, expected=None):
    architect = role == "architect" or (role is None and "tasks" in data)
    errors = validate(data, schema("architect" if architect else "manifest"))
    if not errors:
        if not data["task_id"].strip() or not data["summary"].strip():
            errors.append("empty task or summary")
        if expected and expected != data["task_id"]:
            errors.append("wrong task ID")
        if architect:
            try:
                layers(data["tasks"])
            except ValueError as exc:
                errors.append(str(exc))
    return errors[:12]


def safe_path(root, relative):
    path = Path(relative)
    if path.is_absolute() or ".." in path.parts or not path.parts or "\0" in relative:
        raise ValueError("expected a relative file path")
    absolute = Path(root).resolve(strict=True) / path
    _check_no_symlink_ancestors(absolute)
    if absolute.is_symlink():
        raise ValueError("refusing symbolic link")
    return absolute


def file_match(claim):
    return re.fullmatch(
        r"file:(.+?) (exists|non-empty|json-valid|json-keys|markdown-headings)(?::(.+))?",
        claim,
    )


def revision(root, tasks):
    """Bind review to declared inputs and files the acceptance checks read."""
    paths = set()
    for item in tasks:
        paths.update(item["files"])
        paths.update(m[1] for c in item["acceptance"] if (m := file_match(c)))
    if not paths or len(paths) > 512:
        raise ValueError("review requires 1..512 explicit files")
    versions = {}
    total = 0
    for name in sorted(paths):
        path = safe_path(root, name)
        if not path.exists():
            versions[name] = None
            continue
        total += path.stat().st_size
        if total > 32_000_000:
            raise ValueError("review input exceeds 32 MB")
        content = _read_regular_file_bounded(
            path, max_bytes=8_000_000, errors="surrogateescape"
        )
        versions[name] = hashlib.sha256(
            content.encode(errors="surrogateescape")
        ).hexdigest()
    return hashlib.sha256(json.dumps(versions, sort_keys=True).encode()).hexdigest()


def _criterion(root, claim):
    match = file_match(claim)
    if not match:
        return "unverified"
    rel, kind, arg = match.groups()
    try:
        path = safe_path(root, rel)
        if not path.is_file():
            return "failed"
        if kind in {"json-keys", "markdown-headings"}:
            keys = json.loads(arg or "[]")
            if (
                not isinstance(keys, list)
                or not keys
                or not all(isinstance(k, str) for k in keys)
            ):
                return "unverified"
        elif arg is not None:
            return "unverified"
        if kind == "exists":
            return "passed"
        text = _read_regular_file_bounded(
            path, max_bytes=50000, label="acceptance", errors="strict"
        )
    except (OSError, ValueError, RecursionError):
        return "unverified"
    if kind == "non-empty":
        ok = bool(text.strip())
    elif kind == "markdown-headings":
        ok = set(keys) <= set(re.findall(r"^#{1,6}[ \t]+(.+)$", text, re.MULTILINE))
    else:
        try:
            obj = json.loads(text, parse_constant=lambda name: json.loads("INVALID"))
        except (ValueError, RecursionError):
            return "failed"
        ok = kind == "json-valid" or (isinstance(obj, dict) and set(keys) <= obj.keys())
    return "passed" if ok else "failed"


def evaluate(root, claims):
    outcomes = {_criterion(root, c) for c in claims}
    if "failed" in outcomes:
        return "failed"
    return "passed" if outcomes == {"passed"} else "unverified"
