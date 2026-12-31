"""Bounded expression interpreter for acceptance rules. No Python execution.

Only structured JSON values enter this interpreter. No globals, attribute access,
loop, regex, dynamic function lookup or string operations. Type errors in the
artifact fail a predicate rather than satisfying a negative comparison.
"""
from __future__ import annotations

import ast
import math
import operator
from typing import Any


class WrongShape(ValueError):
    """The input is missing a field or has a different type than expected."""


_OPS = {
    ast.Eq: operator.eq, ast.NotEq: operator.ne,
    ast.Lt: operator.lt, ast.LtE: operator.le, ast.Gt: operator.gt,
    ast.GtE: operator.ge, ast.Add: operator.add, ast.Sub: operator.sub,
    ast.Mult: operator.mul,
}
_ALLOWED = (
    ast.Name, ast.Load, ast.Constant, ast.Subscript, ast.Compare, ast.BinOp,
    ast.UnaryOp, ast.Not, ast.USub, ast.BoolOp, ast.And, ast.Or, ast.IfExp,
    ast.Call, *_OPS.keys(),
)


def _number(value: Any) -> int | float:
    if type(value) not in (int, float) or abs(value) > 10**30 or not math.isfinite(value):
        raise WrongShape("expected a finite number within ±10^30")
    return value


def _boolean(value: Any) -> bool:
    if type(value) is not bool:
        raise WrongShape("expected a boolean result")
    return value


def parse(source: str) -> ast.expr:
    if type(source) is not str or not 1 <= len(source) <= 1024:
        raise ValueError("assert must be a nonempty expression of at most 1024 characters")
    try:
        tree = ast.parse(source.strip(), mode="eval").body
    except (SyntaxError, RecursionError, ValueError, OverflowError) as exc:
        raise ValueError("invalid acceptance expression syntax") from exc
    for i, node in enumerate(ast.walk(tree)):
        if i >= 128:
            raise ValueError("assert exceeds 128 AST nodes. Split into smaller json checks, "
                             "each with its own passSample and failSample.")
        if not isinstance(node, _ALLOWED):
            raise ValueError(f"unsupported expression ({type(node).__name__})")
        if isinstance(node, ast.Name) and node.id not in {"value", "len"}:
            raise ValueError("only value and len(value) are available")
        if isinstance(node, ast.Call) and not (
            isinstance(node.func, ast.Name) and node.func.id == "len"
            and len(node.args) == 1 and not node.keywords
        ):
            raise ValueError("only len(collection) calls are available")
        if isinstance(node, ast.Constant) and type(node.value) not in (
            str, int, float, bool, type(None)
        ):
            raise ValueError("only JSON literals are allowed")
    return tree


def evaluate(tree: ast.expr, value: Any) -> bool:
    def visit(node: ast.expr) -> Any:
        if isinstance(node, ast.Name) and node.id == "value":
            return value
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Subscript):
            obj, key = visit(node.value), visit(node.slice)
            if isinstance(obj, dict) and type(key) is str and key in obj:
                return obj[key]
            if isinstance(obj, list) and type(key) is int and 0 <= key < len(obj):
                return obj[key]
            raise WrongShape("missing field or invalid array index")
        if isinstance(node, ast.Call):
            arg = visit(node.args[0])
            if not isinstance(arg, (dict, list, str)):
                raise WrongShape("len requires an array, object or string")
            return len(arg)
        if isinstance(node, ast.BoolOp):
            reduce_values = all if isinstance(node.op, ast.And) else any
            return reduce_values(_boolean(visit(n)) for n in node.values)
        if isinstance(node, ast.IfExp):
            return visit(node.body if _boolean(visit(node.test)) else node.orelse)
        if isinstance(node, ast.UnaryOp):
            v = visit(node.operand)
            return not _boolean(v) if isinstance(node.op, ast.Not) else -_number(v)
        if isinstance(node, ast.BinOp):
            a, b = _number(visit(node.left)), _number(visit(node.right))
            return _number(_OPS[type(node.op)](a, b))
        if isinstance(node, ast.Compare):
            lhs = visit(node.left)
            for op, rhs_node in zip(node.ops, node.comparators, strict=True):
                rhs = visit(rhs_node)
                if type(lhs) in (int, float) and type(rhs) in (int, float):
                    _number(lhs)
                    _number(rhs)
                elif not (isinstance(op, (ast.Eq, ast.NotEq)) and type(lhs) is type(rhs)
                          and type(lhs) in (str, bool, type(None))):
                    raise WrongShape("incompatible scalar comparison")
                if not _OPS[type(op)](lhs, rhs):
                    return False
                lhs = rhs
            return True
        raise ValueError("invalid expression operand")
    return _boolean(visit(tree))


def verify_examples(check: dict[str, Any]) -> None:
    expr = parse(check["assert"])
    for name, expected in (("passSample", True), ("failSample", False)):
        if name not in check or evaluate(expr, check[name]) is not expected:
            raise ValueError(f"assert must return {expected} for {name}")
