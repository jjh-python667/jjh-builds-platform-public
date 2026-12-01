"""Deterministic response FSM and Python AST replacement with LSP coordinates."""

import ast
import json
from textwrap import dedent

from .service import APIError


class ObjectGrammar:
    """Finite field states shared by native constrained decoding and ingress."""

    def __init__(self, fields):
        self.fields = fields

    @property
    def schema(self):
        return {"type": "object", "properties": self.fields,
                "additionalProperties": False, "required": list(self.fields)}

    def decode(self, text):
        def parse_fields(pairs):
            remaining = set(self.fields)
            result = {}
            for key, value in pairs:
                if key not in remaining:
                    raise ValueError
                remaining.remove(key)
                rule = self.fields[key]
                if (not isinstance(value, str) or not value.strip() or len(value) > rule.get("maxLength", 8000)
                        or ("enum" in rule and value not in rule["enum"])):
                    raise ValueError
                result[key] = value
            if remaining:
                raise ValueError
            return result

        try:
            if not isinstance(text, str) or len(text) > 20000:
                raise ValueError
            result = json.loads(text, object_pairs_hook=parse_fields)
            if not isinstance(result, dict):
                raise ValueError
            return result
        except (ValueError, RecursionError):
            raise APIError(409, "STUDIO_GRAMMAR_REJECTED") from None


EDIT = ObjectGrammar({"old": {"type": "string", "maxLength": 8000}, "new": {"type": "string", "maxLength": 8000}})
REVIEW = ObjectGrammar({"decision": {"type": "string", "enum": ["accept", "revise"]},
                        "issue": {"type": "string", "enum": ["none", "scope", "behavior", "incomplete"]}})
_PURE = frozenset({"abs", "all", "any", "bool", "float", "int", "len", "max", "min", "range", "round", "str", "sum", "tuple"})
_DENY = (ast.Import, ast.ImportFrom, ast.Attribute, ast.Global, ast.Nonlocal, ast.ClassDef, ast.AsyncFunctionDef,
         ast.FunctionDef, ast.Lambda, ast.With, ast.AsyncWith, ast.Await, ast.Yield, ast.YieldFrom)


def scan_replacement(node):
    """Explicitly restrict accepted executable AST, before touching the worktree."""
    for child in ast.walk(node):
        if (isinstance(child, _DENY)
                or isinstance(child, ast.Name) and "__" in child.id
                or isinstance(child, ast.Call) and (
                    not isinstance(child.func, ast.Name) or child.func.id not in _PURE
                )):
            raise APIError(403, "STUDIO_POLICY_SHELL_DENIED")


def _lsp(lines, row, utf8_col):
    leading = lines[row - 1].encode("utf-8")[:utf8_col].decode("utf-8")
    return {"line": row - 1, "character": len(leading.encode("utf-16-le")) // 2}


def semantic_edit(source, old, new):
    if not old or old == new or source.count(old) != 1:
        raise APIError(409, "STUDIO_SEMANTIC_EDIT")
    try:
        original = ast.parse(source)
        location = source.index(old)
        lines = source.splitlines(keepends=True)
        prefix = [0]
        for line in lines:
            prefix.append(prefix[-1] + len(line))

        def offsets(node):
            start_line = lines[node.lineno - 1].encode()[:node.col_offset].decode()
            end_line = lines[node.end_lineno - 1].encode()[:node.end_col_offset].decode()
            return prefix[node.lineno - 1] + len(start_line), prefix[node.end_lineno - 1] + len(end_line)

        matches = [n for n in ast.walk(original) if isinstance(n, (ast.stmt, ast.expr))
                   and offsets(n) == (location, location + len(old))]
        if len(matches) != 1 or isinstance(matches[0], _DENY):
            raise ValueError
        target = matches[0]
        if isinstance(target, ast.stmt):
            replacement, = ast.parse(dedent(new)).body
        else:
            replacement = ast.parse(dedent(new), mode="eval").body
        scan_replacement(replacement)
        modified = ast.parse(source[:location] + new + source[location + len(old):])

        class Replace(ast.NodeTransformer):
            def visit(self, node):
                return replacement if node is target else super().visit(node)

        if ast.dump(Replace().visit(original)) != ast.dump(modified):
            raise ValueError
        return {"start": _lsp(lines, target.lineno, target.col_offset),
                "end": _lsp(lines, target.end_lineno, target.end_col_offset),
                "node": type(target).__name__}
    except (SyntaxError, TypeError, UnicodeError, ValueError, RecursionError):
        raise APIError(409, "STUDIO_SEMANTIC_EDIT") from None
