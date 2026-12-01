"""Compile a bounded pure integer skill to Wasm and validate relay test subjects."""

import ast
from dataclasses import dataclass

from .service import APIError
from .studio_wasm import execute


_BINARY = {ast.Add: "add", ast.Sub: "sub", ast.Mult: "mul"}
_COMPARE = {ast.Lt: "lt_s", ast.LtE: "le_s", ast.Gt: "gt_s", ast.GtE: "ge_s",
            ast.Eq: "eq", ast.NotEq: "ne"}


def i32(value):
    return type(value) is int and -(2 ** 31) <= value < 2 ** 31


def _emit(node, argument):
    match node:
        case ast.Constant(value=value) if i32(value):
            return f"(i32.const {value})"
        case ast.Name(id=name) if name == argument:
            return "(local.get 0)"
        case ast.BinOp(left=left, op=op, right=right) if type(op) in _BINARY:
            return f"(i32.{_BINARY[type(op)]} {_emit(left, argument)} {_emit(right, argument)})"
        case ast.UnaryOp(op=ast.USub(), operand=value):
            return f"(i32.sub (i32.const 0) {_emit(value, argument)})"
        case ast.Compare(left=left, ops=[op], comparators=[right]) if type(op) in _COMPARE:
            return f"(i32.{_COMPARE[type(op)]} {_emit(left, argument)} {_emit(right, argument)})"
        case ast.IfExp(test=test, body=yes, orelse=no):
            return (f"(if (result i32) {_emit(test, argument)} "
                    f"(then {_emit(yes, argument)}) (else {_emit(no, argument)}))")
    raise APIError(403, "STUDIO_SKILL_UNSAFE_EXPRESSION")


def _bounded(node):
    if sum(1 for _ in ast.walk(node)) > 96:
        raise APIError(400, "STUDIO_SKILL_COMPLEXITY")


def skill_expression(text):
    if not isinstance(text, str) or not 1 <= len(text) <= 1200:
        raise APIError(400, "STUDIO_INVALID_SKILL")
    try:
        node = ast.parse(text, mode="eval").body
        _bounded(node)
        _emit(node, "x")
        return node
    except (SyntaxError, ValueError, RecursionError):
        raise APIError(400, "STUDIO_INVALID_SKILL") from None


def pure_function(source, name):
    """Return a safe one-argument function AST, with no ambient capabilities."""
    try:
        tree = ast.parse(source)
        function, = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == name]
        args = function.args
        if (function.decorator_list or function.returns or function.type_comment
                or args.posonlyargs or args.kwonlyargs or args.defaults or args.vararg or args.kwarg
                or len(args.args) != 1 or args.args[0].annotation):
            raise ValueError
        arg = args.args[0].arg
        _bounded(function)
        if len(function.body) == 1 and isinstance(function.body[0], ast.Return):
            _emit(function.body[0].value, arg)
        elif len(function.body) == 2 and isinstance(function.body[0], ast.If) and not function.body[0].orelse:
            cond, default = function.body
            early, = cond.body
            if not isinstance(early, ast.Return) or not isinstance(default, ast.Return):
                raise ValueError
            for expression in (cond.test, early.value, default.value):
                _emit(expression, arg)
        else:
            raise ValueError
        return function
    except (SyntaxError, ValueError, RecursionError):
        raise APIError(403, "STUDIO_SKILL_UNSAFE_FUNCTION") from None


@dataclass(frozen=True)
class CompiledSkill:
    expression: str
    wasm: bytes
    nodes: int

    def run(self, value):
        return execute(self.wasm, value, "pure")


def compile_skill(text):
    try:
        import wasmtime
    except ImportError:
        raise APIError(503, "STUDIO_PHASE2_DEPENDENCY") from None
    node = skill_expression(text)
    wat = f'(module (func (export "run") (param i32) (result i32) {_emit(node, "x")}))'
    return CompiledSkill(ast.unparse(node), bytes(wasmtime.wat2wasm(wat)), sum(1 for _ in ast.walk(node)))
