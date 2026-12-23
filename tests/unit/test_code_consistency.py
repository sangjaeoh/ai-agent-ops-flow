from __future__ import annotations

import ast
import hashlib
import re
import shutil
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
_INITIAL_MIGRATION_REL = "migrations/versions/0001_v0_1_0_initial.py"
_INITIAL_MIGRATION_SHA256 = "f43dadcc3a06beab78c21d385d7d2e02a08e72ddf5ef92bbc1fbee98f373e75e"
_FORBIDDEN_UNIT_SKIP_MARKERS: frozenset[str] = frozenset({"skip", "skipif", "xfail"})
_FORBIDDEN_UNIT_SKIP_CALLS: frozenset[str] = frozenset({"skip", "xfail"})

_FUTURE_ROOTS: tuple[str, ...] = ("app", "mcp_server", "migrations", "scripts")
_LOG_ROOTS: tuple[str, ...] = ("app", "mcp_server", "migrations")
_SETTINGS_ROOTS: tuple[str, ...] = ("app", "migrations")
_LOG_METHODS: frozenset[str] = frozenset({"debug", "info", "warning", "error", "exception", "critical"})
_SNAKE_CASE_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_KOREAN_CHAR_RE = re.compile(r"[가-힣]")
_ENGLISH_LOG_ALLOWLIST: frozenset[tuple[str, str]] = frozenset(
    {
        ("app/shared/http/errors.py", "Unhandled exception during %s %s: %s"),
    }
)
_BASE_SETTINGS_ALLOWED: frozenset[tuple[str, str]] = frozenset(
    {
        ("app/shared/runtime/config.py", "BaseServiceSettings"),
    }
)
_NON_STR_ENUM_ALLOWED: frozenset[tuple[str, str]] = frozenset(
    {
        ("app/ops/api/chat/agent/tools.py", "_Unset"),
    }
)
_NON_STR_ENUM_BASES: frozenset[str] = frozenset({"Enum", "IntEnum", "Flag", "IntFlag", "ReprEnum"})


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


def _is_get_logger_call(expr: ast.expr) -> bool:
    if not isinstance(expr, ast.Call):
        return False
    if isinstance(expr.func, ast.Name) and expr.func.id == "getLogger":
        return True
    return isinstance(expr.func, ast.Attribute) and expr.func.attr == "getLogger"


def _collect_logger_names(scope_nodes: list[ast.AST], inherited: frozenset[str]) -> frozenset[str]:
    names = set(inherited)
    for node in scope_nodes:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and _is_get_logger_call(node.value)
        ):
            names.add(node.targets[0].id)
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.value is not None
            and _is_get_logger_call(node.value)
        ):
            names.add(node.target.id)
    return frozenset(names)


def _is_logger_call(node: ast.AST, tracked_names: frozenset[str]) -> bool:
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in _LOG_METHODS):
        return False
    recv = node.func.value
    if isinstance(recv, ast.Name):
        return recv.id in tracked_names or recv.id == "logging"
    if _is_get_logger_call(recv):
        return True
    return (
        isinstance(recv, ast.Attribute)
        and isinstance(recv.value, ast.Name)
        and recv.value.id == "self"
        and "logger" in recv.attr.lower()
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


def _validate_log_message(call: ast.Call, rel_path: str) -> list[str]:
    if not call.args:
        return [f"{rel_path}:{call.lineno} logger call missing message argument"]
    msg_arg = call.args[0]
    if _is_eager_format_expr(msg_arg):
        return [f"{rel_path}:{call.lineno} eager log formatting forbidden (use lazy %s)"]
    if not (isinstance(msg_arg, ast.Constant) and isinstance(msg_arg.value, str)):
        return [f"{rel_path}:{call.lineno} logger message must be a constant format string"]
    msg = msg_arg.value
    if _KOREAN_CHAR_RE.search(msg) is None and (rel_path, msg) not in _ENGLISH_LOG_ALLOWLIST:
        return [f"{rel_path}:{call.lineno} logger message must follow Korean principle: {msg!r}"]
    return []


def _validate_logger_call(
    call: ast.Call,
    rel_path: str,
    local_dicts: dict[str, list[tuple[int, ast.Dict]]],
) -> list[str]:
    violations = _validate_log_message(call, rel_path)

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


def _scan_scope_logger_violations(
    scope: ast.AST,
    rel_path: str,
    inherited_loggers: frozenset[str],
) -> list[str]:
    scope_nodes = _iter_scope_nodes(scope)
    active_loggers = _collect_logger_names(scope_nodes, inherited_loggers)
    local_dicts = _collect_local_dict_assignments(scope_nodes)
    violations: list[str] = []

    for node in scope_nodes:
        if isinstance(node, ast.Call) and _is_logger_call(node, active_loggers):
            violations.extend(_validate_logger_call(node, rel_path, local_dicts))

    for node in scope_nodes:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            violations.extend(_scan_scope_logger_violations(node, rel_path, active_loggers))
    return violations


def _scan_logger_violations(py_file: Path) -> list[str]:
    rel_path = py_file.relative_to(REPO_ROOT).as_posix()
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    return _scan_scope_logger_violations(tree, rel_path, frozenset({"logger"}))


def _base_name(expr: ast.expr) -> str | None:
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        return expr.attr
    return None


def _scan_unit_test_skip_violations(py_file: Path) -> list[str]:
    rel_path = py_file.relative_to(REPO_ROOT).as_posix()
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    imported_pytest_marks: set[str] = set()
    imported_pytest_funcs: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "pytest":
            for alias in node.names:
                local = alias.asname or alias.name
                if alias.name == "mark":
                    imported_pytest_marks.add(local)
                elif alias.name in _FORBIDDEN_UNIT_SKIP_CALLS:
                    imported_pytest_funcs.add(local)

    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in _FORBIDDEN_UNIT_SKIP_MARKERS:
            recv = node.value
            is_pytest_mark = (
                isinstance(recv, ast.Attribute)
                and recv.attr == "mark"
                and isinstance(recv.value, ast.Name)
                and recv.value.id == "pytest"
            )
            is_direct_mark = isinstance(recv, ast.Name) and recv.id in imported_pytest_marks
            if is_pytest_mark or is_direct_mark:
                violations.append(f"{rel_path}:{node.lineno} forbidden unit test marker .{node.attr}")
        elif isinstance(node, ast.Call):
            func = node.func
            if (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id == "pytest"
                and func.attr in _FORBIDDEN_UNIT_SKIP_CALLS
            ):
                violations.append(f"{rel_path}:{node.lineno} forbidden unit test call pytest.{func.attr}()")
            elif isinstance(func, ast.Name) and func.id in imported_pytest_funcs:
                violations.append(f"{rel_path}:{node.lineno} forbidden unit test call {func.id}()")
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
        """`app/`, `mcp_server/`, `migrations/` 모든 logger 호출이 lazy `%s`, 한국어 원칙, `extra['event']` snake_case 규약을 따르는지 AST로 검증한다."""
        py_files = _iter_python_files(_LOG_ROOTS)
        assert py_files
        violations: list[str] = []
        for py_file in py_files:
            violations.extend(_scan_logger_violations(py_file))
        assert violations == [], f"Logger consistency violations detected: {violations}"

    def test_domain_settings_do_not_subclass_base_settings_directly(self) -> None:
        """`app/`, `migrations/` 내 설정 클래스는 `BaseServiceSettings` 외에 `BaseSettings`를 직접 상속하지 않음을 AST로 검증한다."""
        violations: list[str] = []
        for py_file in _iter_python_files(_SETTINGS_ROOTS):
            rel_path = py_file.relative_to(REPO_ROOT).as_posix()
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if not isinstance(node, ast.ClassDef):
                    continue
                base_names = {_base_name(base) for base in node.bases}
                if "BaseSettings" in base_names and (rel_path, node.name) not in _BASE_SETTINGS_ALLOWED:
                    violations.append(f"{rel_path}:{node.lineno} class {node.name} directly subclasses BaseSettings")
        assert violations == [], f"Direct BaseSettings subclasses forbidden outside BaseServiceSettings: {violations}"

    def test_domain_enums_use_str_enum(self) -> None:
        """`app/`, `mcp_server/`, `migrations/` 내 도메인 열거형이 `StrEnum`을 사용하는지 AST로 검증한다."""
        violations: list[str] = []
        for py_file in _iter_python_files(_LOG_ROOTS):
            rel_path = py_file.relative_to(REPO_ROOT).as_posix()
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if not isinstance(node, ast.ClassDef):
                    continue
                base_names = {_base_name(base) for base in node.bases}
                if (base_names & _NON_STR_ENUM_BASES) and (rel_path, node.name) not in _NON_STR_ENUM_ALLOWED:
                    violations.append(f"{rel_path}:{node.lineno} class {node.name} must inherit StrEnum")
        assert violations == [], f"Non-StrEnum domain enums detected: {violations}"

    def test_preserved_contract_symbols_remain_exported(self) -> None:
        """`AGENTS.md` §1 계약 보존 심볼(`OptionalOpsSessionFactoryDep`, `get_optional_ops_session_factory`)이 삭제되지 않았음을 검증한다."""
        from app.ops.api.core import dependencies as ops_deps

        assert hasattr(ops_deps, "OptionalOpsSessionFactoryDep")
        assert callable(getattr(ops_deps, "get_optional_ops_session_factory", None))

    def test_initial_migration_file_is_immutable(self) -> None:
        """`AGENTS.md` §1 절대 무변경 파일(`0001_v0_1_0_initial.py`)이 수정·삭제·이동되지 않았음을 SHA-256으로 검증한다."""
        mig_path = REPO_ROOT / _INITIAL_MIGRATION_REL
        assert mig_path.is_file(), f"Missing immutable migration file: {_INITIAL_MIGRATION_REL}"
        actual_sha256 = hashlib.sha256(mig_path.read_bytes()).hexdigest()
        assert actual_sha256 == _INITIAL_MIGRATION_SHA256, (
            f"Immutable migration modified ({_INITIAL_MIGRATION_REL}): {actual_sha256}"
        )

    def test_dotenv_secret_files_are_not_git_tracked(self) -> None:
        """`.env` 및 `.env.example`을 제외한 `.env.*` 시크릿 파일이 git에 추적되지 않음을 검증한다."""
        if not (REPO_ROOT / ".git").exists():
            return
        git_exe = shutil.which("git")
        assert git_exe is not None, "Expected 'git' executable in repository with .git directory"
        result = subprocess.run(
            [git_exe, "ls-files"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"git ls-files failed: {result.stderr}"
        tracked_secrets = [
            rel
            for rel in result.stdout.splitlines()
            if (name := Path(rel).name) == ".env" or (name.startswith(".env.") and name != ".env.example")
        ]
        assert tracked_secrets == [], f"Tracked dotenv secret files forbidden: {tracked_secrets}"

    def test_unit_tests_forbid_skip_skipif_and_xfail(self) -> None:
        """`tests/unit/` 내 `@pytest.mark.skip`/`skipif`/`xfail` 및 `pytest.skip()`/`xfail()` 무음 우회를 AST로 차단한다."""
        unit_files = sorted((REPO_ROOT / "tests" / "unit").rglob("*.py"))
        assert unit_files
        violations: list[str] = []
        for py_file in unit_files:
            if "__pycache__" in py_file.parts:
                continue
            violations.extend(_scan_unit_test_skip_violations(py_file))
        assert violations == [], f"Forbidden skip/skipif/xfail usage in tests/unit: {violations}"
