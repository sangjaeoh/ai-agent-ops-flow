from __future__ import annotations

import ast
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

_FUTURE_ROOTS: tuple[str, ...] = ("app", "mcp_server", "migrations", "scripts")
_LOG_ROOTS: tuple[str, ...] = ("app", "mcp_server", "migrations")
_LOG_METHODS: frozenset[str] = frozenset({"debug", "info", "warning", "error", "exception", "critical"})
_SNAKE_CASE_RE = re.compile(r"^[a-z][a-z0-9_]*$")


def _iter_python_files(roots: tuple[str, ...]) -> list[Path]:
    files: list[Path] = []
    for root_name in roots:
        root_dir = REPO_ROOT / root_name
        for py_file in sorted(root_dir.rglob("*.py")):
            if ".venv" in py_file.parts or "__pycache__" in py_file.parts or py_file.name == "__init__.py":
                continue
            files.append(py_file)
    return files


def _has_leading_future_annotations(tree: ast.Module) -> bool:
    body = list(tree.body)
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body = body[1:]
    if not body:
        return False
    first = body[0]
    return (
        isinstance(first, ast.ImportFrom)
        and first.module == "__future__"
        and any(alias.name == "annotations" for alias in first.names)
    )


def _is_eager_format_expr(expr: ast.expr) -> bool:
    if isinstance(expr, ast.JoinedStr):
        return True
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute) and expr.func.attr == "format":
        return True
    return isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Mod)


def _extract_event_values(expr: ast.expr) -> list[str] | None:
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return [expr.value]
    if isinstance(expr, ast.IfExp):
        body_vals = _extract_event_values(expr.body)
        else_vals = _extract_event_values(expr.orelse)
        if body_vals is None or else_vals is None:
            return None
        return [*body_vals, *else_vals]
    return None


def _is_logger_call(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "logger"
        and node.func.attr in _LOG_METHODS
    )


def _iter_scope_nodes(node: ast.AST) -> list[ast.AST]:
    """하위 함수·클래스 경계를 넘지 않고 현재 스코프의 AST 노드만 순회한다."""
    collected: list[ast.AST] = []
    stack: list[ast.AST] = list(ast.iter_child_nodes(node))
    while stack:
        current = stack.pop()
        collected.append(current)
        if isinstance(current, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            continue
        stack.extend(ast.iter_child_nodes(current))
    return collected


def _collect_local_dict_assignments(scope_nodes: list[ast.AST]) -> dict[str, list[tuple[int, ast.Dict]]]:
    assignments: dict[str, list[tuple[int, ast.Dict]]] = {}
    for node in scope_nodes:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and isinstance(node.value, ast.Dict)
        ):
            assignments.setdefault(node.targets[0].id, []).append((node.lineno, node.value))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and isinstance(node.value, ast.Dict):
            assignments.setdefault(node.target.id, []).append((node.lineno, node.value))
    for entries in assignments.values():
        entries.sort(key=lambda item: item[0])
    return assignments


def _resolve_extra_dict(
    expr: ast.expr,
    call_lineno: int,
    local_dicts: dict[str, list[tuple[int, ast.Dict]]],
) -> ast.Dict | None:
    if isinstance(expr, ast.Dict):
        return expr
    if isinstance(expr, ast.Name):
        candidates = [dict_node for lineno, dict_node in local_dicts.get(expr.id, []) if lineno < call_lineno]
        return candidates[-1] if candidates else None
    return None


def _validate_logger_call(
    call: ast.Call,
    rel_path: str,
    local_dicts: dict[str, list[tuple[int, ast.Dict]]],
) -> list[str]:
    violations: list[str] = []
    if not call.args:
        violations.append(f"{rel_path}:{call.lineno} logger call missing message argument")
    elif _is_eager_format_expr(call.args[0]):
        violations.append(f"{rel_path}:{call.lineno} eager log formatting forbidden (use lazy %s)")

    extra_kw = next((kw for kw in call.keywords if kw.arg == "extra"), None)
    if extra_kw is None:
        violations.append(f"{rel_path}:{call.lineno} logger call missing extra={{'event': ...}}")
        return violations

    extra_dict = _resolve_extra_dict(extra_kw.value, call.lineno, local_dicts)
    if extra_dict is None:
        violations.append(f"{rel_path}:{call.lineno} logger extra must be a dict literal or local dict variable")
        return violations

    event_value: ast.expr | None = None
    for key_node, val_node in zip(extra_dict.keys, extra_dict.values, strict=True):
        if isinstance(key_node, ast.Constant) and key_node.value == "event":
            event_value = val_node
            break

    if event_value is None:
        violations.append(f"{rel_path}:{call.lineno} logger extra missing 'event' key")
        return violations

    event_names = _extract_event_values(event_value)
    if event_names is None or not event_names:
        violations.append(f"{rel_path}:{call.lineno} logger extra['event'] must be a constant snake_case string")
        return violations

    bad_names = [name for name in event_names if _SNAKE_CASE_RE.fullmatch(name) is None]
    if bad_names:
        violations.append(f"{rel_path}:{call.lineno} non-snake_case logger event(s): {bad_names}")
    return violations


def _scan_logger_violations(py_file: Path) -> list[str]:
    rel_path = py_file.relative_to(REPO_ROOT).as_posix()
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    violations: list[str] = []

    scopes: list[ast.AST] = [tree]
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            scopes.append(node)

    for scope in scopes:
        scope_nodes = _iter_scope_nodes(scope)
        local_dicts = _collect_local_dict_assignments(scope_nodes)
        for node in scope_nodes:
            if isinstance(node, ast.Call) and _is_logger_call(node):
                violations.extend(_validate_logger_call(node, rel_path, local_dicts))
    return violations


class TestCodeConsistency:
    def test_all_python_modules_start_with_future_annotations(self) -> None:
        """`app/`, `mcp_server/`, `migrations/`, `scripts/` 내 모든 비-`__init__.py` 파일이 `from __future__ import annotations`로 시작하는지 검증한다."""
        py_files = _iter_python_files(_FUTURE_ROOTS)
        assert py_files
        missing: list[str] = []
        for py_file in py_files:
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            if not _has_leading_future_annotations(tree):
                missing.append(py_file.relative_to(REPO_ROOT).as_posix())
        assert missing == [], f"Files missing leading 'from __future__ import annotations': {missing}"

    def test_all_logger_calls_use_lazy_formatting_and_snake_case_event(self) -> None:
        """`app/`, `mcp_server/`, `migrations/` 모든 logger 호출이 lazy `%s`와 `extra['event']` snake_case 규약을 따르는지 AST로 검증한다."""
        py_files = _iter_python_files(_LOG_ROOTS)
        assert py_files
        violations: list[str] = []
        for py_file in py_files:
            violations.extend(_scan_logger_violations(py_file))
        assert violations == [], f"Logger consistency violations detected: {violations}"
