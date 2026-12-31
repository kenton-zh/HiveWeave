"""Declarative, additive work-order rules. All rule authors use this validator."""
from __future__ import annotations

import hashlib
import json
import ntpath
from pathlib import PureWindowsPath
from typing import Any

from .acceptance_expr import verify_examples

MAX_CHECKS = 24
MAX_BYTES = 16 * 1024 * 1024
_FIELDS = {
    "file": {"minBytes", "maxBytes", "sha256"},
    "text": {"minChars", "maxChars", "minLines", "maxLines"},
    "image": {"width", "height", "format"},
    "log": {"where", "minCount", "maxCount"},
    "json": {"assert", "passSample", "failSample"},
    "attestation": {"kind"},
    "review": {"focus"},
}
_KINDS = {"test_run", "browse_e2e", "visual_check", "doc_review"}
RULE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "aliases": ["acceptance_rules"],
    "description": (
        "Optional additive acceptanceRules for NEW tasks. Frozen on dispatch. "
        "checks: [{id,type,path,...}], paths relative to assignee workspace. "
        "file(minBytes,maxBytes,sha256), text(minChars,maxChars,minLines,maxLines; UTF-8, "
        "non-whitespace chars), image(width,height,format PNG/JPEG/WEBP), "
        "log(JSONL where object with exact scalar fields,minCount/maxCount), "
        "json(assert: up to 1024 characters and 128 AST nodes per expression over value; scalar comparisons, "
        "len, + - *, and/or/not, if/else; supply passSample and failSample). "
        "No path for attestation(kind: test_run/browse_e2e/visual_check/doc_review) "
        "or review(focus; independent approval). Optional warning:true. "
        "Default all blocking checks. Optional passWhen: {all:[id,{any:[id,id]}]} "
        "or {atLeast:2,of:[id,id,id]}; use each blocking machine id exactly once. "
        'Example: {"checks":[{"id":"size","type":"text","path":"chapter.md","minChars":3000}]}.'
    ),
    "properties": {
        "checks": {"type": "array", "minItems": 1, "maxItems": MAX_CHECKS,
                   "items": {"type": "object"}},
        "passWhen": {"type": "object"},
    },
    "required": ["checks"],
}


def encode(data: Any) -> str:
    return json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":"))


def digest(data: Any) -> str:
    return hashlib.sha256(encode(data).encode("utf-8")).hexdigest()


def describe(rules: dict, task_id: str | None, *, full: bool = False) -> str:
    view = {**rules, "checks": [
        {k: v for k, v in c.items() if k not in ("passSample", "failSample")}
        for c in rules["checks"]
    ]}
    body = encode(rules if full else view)
    if len(body) > 1200 and not full:
        body = f"{len(view['checks'])} 项，get_tasks(taskId={task_id}) 查看完整判据"
    return (f"附加验收规则（冻结，不随凭证豁免） digest={digest(rules)} {body}\n"
            "用 submit_task(dryRun=true) 预检。规则或环境异常请联系发单人。")


def _reserved(part: str) -> bool:
    isreserved = getattr(ntpath, "isreserved", None)
    return isreserved(part) if isreserved else PureWindowsPath(part).is_reserved()


def relative_parts(path: str) -> list[str]:
    if not isinstance(path, str) or not path or len(path) > 320:
        raise ValueError("supply a workspace-relative path")
    parts = path.replace("\\", "/").split("/")
    for part in parts:
        if (part in ("", ".", "..") or part[-1] in " ."
                or part.casefold() in {".git", ".hiveweave", ".env", ".ssh", ".aws"}
                or part.casefold().startswith(".env.")
                or any(c in ':*?"<>|~' or ord(c) < 32 for c in part)
                or _reserved(part)):
            raise ValueError("path must name a regular, non-private workspace artifact")
    return parts


def _bounds(check: dict, name: str, limit: int) -> None:
    low, high = check.get("min" + name, 0), check.get("max" + name, limit)
    if type(low) is not int or type(high) is not int or not 0 <= low <= high <= limit:
        raise ValueError(f"invalid {name} interval (0..{limit})")


def _check(c: dict) -> None:
    kind = c.get("type")
    if not isinstance(kind, str) or kind not in _FIELDS:
        raise ValueError(f"choose a check type from {sorted(_FIELDS)}")
    allowed = {"id", "type", "warning"} | _FIELDS[kind]
    if kind not in ("attestation", "review"):
        relative_parts(c.get("path", ""))
        allowed.add("path")
    if set(c) - allowed or type(c.get("warning", False)) is not bool:
        raise ValueError(f"unexpected fields or invalid warning; allowed: {sorted(allowed)}")
    if kind == "file":
        _bounds(c, "Bytes", MAX_BYTES)
        if "sha256" in c:
            h = c["sha256"]
            if type(h) is not str or len(h) != 64 or set(h) - set("0123456789abcdef"):
                raise ValueError("sha256 requires 64 lowercase hex digits")
    if kind == "text":
        _bounds(c, "Chars", MAX_BYTES)
        _bounds(c, "Lines", MAX_BYTES)
    if kind == "image":
        for key in ("width", "height"):
            if key in c and (type(c[key]) is not int or not 0 < c[key] <= 16384):
                raise ValueError(f"invalid {key}")
        if "format" in c and c["format"] not in ("PNG", "JPEG", "WEBP"):
            raise ValueError("format must be PNG, JPEG or WEBP")
    if kind == "log":
        _bounds(c, "Count", 100000)
        where = c.get("where")
        if (not isinstance(where, dict) or not 1 <= len(where) <= 16
                or any(not k or type(v) not in (str, int, float, bool, type(None))
                       for k, v in where.items())
                or not ({"minCount", "maxCount"} & c.keys())):
            raise ValueError("log requires where with scalar fields and minCount or maxCount")
    if kind == "json":
        if "assert" not in c:
            raise ValueError("json requires assert, passSample and failSample")
        verify_examples(c)
    if kind == "attestation" and c.get("kind") not in tuple(_KINDS):
        raise ValueError(f"attestation kind must be one of {sorted(_KINDS)}")
    if kind == "review":
        focus = c.get("focus")
        if (not isinstance(focus, str) or not focus.strip() or len(focus) > 300
                or c.get("warning")):
            raise ValueError("review requires a focus (1..300 chars), always mandatory")


def combine(group: Any, passed: dict[str, bool], seen: set[str] | None = None,
            depth: int = 0) -> bool:
    if depth > 6:
        raise ValueError("passWhen nesting exceeds six levels")
    if isinstance(group, str):
        if group not in passed or (seen is not None and group in seen):
            raise ValueError(f"unknown, non-blocking or duplicate passWhen id: {group[:60]}")
        if seen is not None:
            seen.add(group)
        return passed[group]
    if not isinstance(group, dict) or set(group) not in ({"all"}, {"any"}, {"atLeast", "of"}):
        raise ValueError("passWhen expects all, any or atLeast + of")
    items = group.get("all", group.get("any", group.get("of")))
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_CHECKS:
        raise ValueError("passWhen groups must be non-empty lists")
    count = group.get("atLeast", len(items) if "all" in group else 1)
    if type(count) is not int or not 1 <= count <= len(items):
        raise ValueError("atLeast must be between 1 and number of children")
    return sum(combine(child, passed, seen, depth + 1) for child in items) >= count


def validate_rules(raw: Any) -> dict:
    """Reject bad or ineffective rules before any task or handoff is created."""
    try:
        if not isinstance(raw, dict) or set(raw) - {"checks", "passWhen"}:
            raise ValueError("expected an object with checks and optional passWhen")
        if len(encode(raw).encode()) > 16384:
            raise ValueError("rule set exceeds 16 KiB")
        checks = raw.get("checks")
        if not isinstance(checks, list) or not 1 <= len(checks) <= MAX_CHECKS:
            raise ValueError(f"provide 1..{MAX_CHECKS} checks")
        ids: set[str] = set()
        blocking: dict[str, bool] = {}
        for c in checks:
            key = c.get("id") if isinstance(c, dict) else None
            if (not isinstance(key, str) or not key.strip() or len(key) > 48
                    or not key.isprintable() or key in ids):
                raise ValueError("check ids must be unique, printable, 1..48 chars")
            ids.add(key)
            try:
                _check(c)
            except ValueError as exc:
                raise ValueError(f"{key}: {exc}") from exc
            if not c.get("warning") and c["type"] != "review":
                blocking[key] = True
        if "passWhen" in raw:
            seen: set[str] = set()
            if not isinstance(raw["passWhen"], dict):
                raise ValueError("passWhen must be an object")
            combine(raw["passWhen"], blocking, seen)
            if seen != set(blocking):
                raise ValueError("passWhen must use every blocking machine check exactly once")
        return raw
    except (TypeError, ValueError, RecursionError, OverflowError) as exc:
        raise ValueError(f"acceptanceRules: {str(exc)[:350]}") from exc
