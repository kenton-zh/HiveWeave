"""Read-only artifact checks. An author supplies data and predicates, never a shell."""
from __future__ import annotations

import hashlib
import io
import json
import math
import os
from pathlib import Path
import stat
from typing import Any

from . import acceptance_expr
from .acceptance_rules import MAX_BYTES, relative_parts


class BadArtifact(ValueError):
    pass


def _read(root: Path, path: str, limit: int) -> bytes:
    if not root.is_dir():
        raise OSError("workspace unavailable")
    p = root.resolve(strict=True)
    for part in relative_parts(path):
        p = p / part
        st = p.lstat()
        if (stat.S_ISLNK(st.st_mode) or getattr(st, "st_file_attributes", 0)
                & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise BadArtifact("links and reparse points are not artifacts")
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        raise BadArtifact("supply a regular, non-linked file")
    if st.st_size > limit:
        raise BadArtifact("artifact exceeds the input budget")
    with p.open("rb") as f:
        if not os.path.samestat(st, os.fstat(f.fileno())):
            raise OSError("artifact changed while opening")
        data = f.read(limit + 1)
    if len(data) > limit:
        raise BadArtifact("artifact exceeds the input budget")
    return data


def _read_json(text: str) -> Any:
    def fields(pairs: list[tuple[str, Any]]) -> dict:
        result = dict(pairs)
        if len(result) != len(pairs):
            raise BadArtifact("duplicate JSON keys")
        return result

    def number(string: str) -> float:
        n = float(string)
        if not math.isfinite(n):
            raise BadArtifact("non-finite JSON number")
        return n

    return json.loads(text, object_pairs_hook=fields, parse_constant=number, parse_float=number)


def _image(data: bytes) -> dict:
    from PIL import Image

    try:
        with Image.open(io.BytesIO(data), formats=("PNG", "JPEG", "WEBP")) as img:
            if img.width * img.height > 16_000_000 or img.n_frames != 1:
                raise BadArtifact("expected a single image up to 16 MP")
            img.load()
            return {"format": img.format, "width": img.width, "height": img.height}
    except (OSError, SyntaxError, Image.DecompressionBombError) as exc:
        raise BadArtifact("unreadable PNG/JPEG/WEBP") from exc


def _measure(c: dict, data: bytes, sha: str) -> tuple[bool, dict]:
    kind = c["type"]
    if kind == "file":
        return (c.get("minBytes", 0) <= len(data) <= c.get("maxBytes", MAX_BYTES)
                and c.get("sha256", sha) == sha), {"bytes": len(data)}
    if kind == "image":
        info = _image(data)
        return all(c.get(k, v) == v for k, v in info.items()), info
    text = data.decode("utf-8-sig")
    if kind == "text":
        chars = sum(not ch.isspace() for ch in text)
        lines = sum(1 for _ in io.StringIO(text, newline=None))
        return (c.get("minChars", 0) <= chars <= c.get("maxChars", MAX_BYTES)
                and c.get("minLines", 0) <= lines <= c.get("maxLines", MAX_BYTES)), {
                    "chars": chars, "lines": lines,
                }
    if kind == "json":
        return acceptance_expr.evaluate(acceptance_expr.parse(c["assert"]), _read_json(text)), {}
    if kind == "log":
        total = count = 0
        for line in io.StringIO(text):
            if not line.strip():
                continue
            total += 1
            if total > 100000:
                raise BadArtifact("log exceeds 100000 events")
            event = _read_json(line)
            if not isinstance(event, dict):
                raise BadArtifact("each JSONL event must be an object")
            if all(k in event and type(event[k]) is type(v) and event[k] == v
                   for k, v in c["where"].items()):
                count += 1
        if not total:
            raise BadArtifact("empty event stream")
        return c.get("minCount", 0) <= count <= c.get("maxCount", 100000), {
            "events": total, "matches": count,
        }
    raise RuntimeError("unregistered check type")


def inspect_artifacts(workspace: str, checks: list[dict], *, workspace_mode: str = "isolated") -> dict[str, dict]:
    """One bounded snapshot per file. Never include raw file contents in a receipt."""
    cache: dict[str, tuple[bytes, str]] = {}
    remaining = 32 * 1024 * 1024
    results = {}
    for c in checks:
        if c["type"] in ("attestation", "review"):
            continue
        path = c["path"]
        row: dict[str, Any] = {"status": "FAILED"}
        try:
            if not workspace:
                raise OSError("missing workspace")
            if path not in cache:
                if workspace_mode != "isolated":
                    from .workspace_files import workspace_parts

                    try:
                        workspace_parts(path, workspace_mode)
                    except ValueError as exc:
                        raise BadArtifact("文件不在当前工单的工作区。") from exc
                data = _read(Path(workspace), path, min(remaining, MAX_BYTES))
                remaining -= len(data)
                cache[path] = (data, hashlib.sha256(data).hexdigest())
            data, sha = cache[path]
            row["sha256"] = sha
            if c["type"] in ("log", "json") and len(data) > 2 * 1024 * 1024:
                raise BadArtifact("structured input exceeds 2 MiB")
            ok, info = _measure(c, data, sha)
            row["actual"] = info
            if ok:
                row["status"] = "PASSED"
            else:
                row["reason"] = "condition not satisfied"
        except (FileNotFoundError, NotADirectoryError):
            row["reason"] = "artifact missing"
        except (BadArtifact, acceptance_expr.WrongShape) as exc:
            row["reason"] = str(exc)
        except (ValueError, RecursionError, OverflowError):
            row["reason"] = "invalid artifact format"
        except (OSError, ImportError) as exc:
            row.update(status="ENV_ERROR", reason=type(exc).__name__)
        except Exception as exc:
            row.update(status="CHECK_ERROR", reason=type(exc).__name__)
        results[c["id"]] = row
    return results
