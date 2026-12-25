from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shutil
import subprocess
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
_INITIAL_MIGRATION_REL = "db/migrations/src/db_migrations/versions/0001_v0_1_0_initial.py"
_INITIAL_MIGRATION_SHA256 = "7463ee7b68bd9993ab253beb23d80974f4c3eae566e276ad87b55ffa5047cc1c"
_FORBIDDEN_UNIT_SKIP_MARKERS: frozenset[str] = frozenset({"skip", "skipif", "xfail"})
_FORBIDDEN_UNIT_SKIP_CALLS: frozenset[str] = frozenset({"skip", "xfail"})

_WORKSPACE_SRC_ROOTS: tuple[str, ...] = (
    "backend/shared/src",
    "backend/ops/common/src",
    "backend/ops/api/src",
    "backend/ops/outbox-publisher/src",
    "backend/knowledge/common/src",
    "backend/knowledge/api/src",
    "backend/knowledge/index-worker/src",
    "db/migrations/src",
)
_LOG_ROOTS: tuple[str, ...] = (*_WORKSPACE_SRC_ROOTS, "backend/ops/mcp/src")
_FUTURE_ROOTS: tuple[str, ...] = (*_LOG_ROOTS, "tools")
_SETTINGS_ROOTS: tuple[str, ...] = _WORKSPACE_SRC_ROOTS
_UNIT_TEST_ROOTS: tuple[str, ...] = (
    "backend/shared/tests",
    "backend/ops/common/tests",
    "backend/ops/api/tests",
    "backend/ops/outbox-publisher/tests",
    "backend/ops/mcp/tests",
    "backend/knowledge/common/tests",
    "backend/knowledge/api/tests",
    "backend/knowledge/index-worker/tests",
    "tests/unit",
)
_LOG_METHODS: frozenset[str] = frozenset({"debug", "info", "warning", "error", "exception", "critical"})
_SNAKE_CASE_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_KOREAN_CHAR_RE = re.compile(r"[가-힣]")
_BASE_SETTINGS_ALLOWED: frozenset[tuple[str, str]] = frozenset(
    {
        ("backend/shared/src/shared/runtime/config.py", "BaseServiceSettings"),
    }
)
_NON_STR_ENUM_ALLOWED: frozenset[tuple[str, str]] = frozenset(
    {
        ("backend/ops/api/src/ops_api/chat/agent/tools.py", "_Unset"),
    }
)
_NON_STR_ENUM_BASES: frozenset[str] = frozenset({"Enum", "IntEnum", "Flag", "IntFlag", "ReprEnum"})
_FLOWS_DOC_REL = "docs/flows.md"
_FASTAPI_BUILTIN_DOC_PATHS: frozenset[str] = frozenset({"/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"})
_FLOW_RAIL_PREFIXES: tuple[str, ...] = (
    "ROUTER  | ",
    "SERVICE | ",
    "DOMAIN  | ",
    "REPO    | ",
    "AGENT   | ",
    "INFRA   | ",
    "        | ",
)
_FLOW_STAGE_HEADER_RE = re.compile(r"^# \d+\. ")
_FLOW_LEGACY_TAG_RE = re.compile(r"\[(?:라우터|서비스|도메인|리포지토리|인프라|에이전트|워커|브로커|도구|서버|SSE)")
_FLOW_ARROW_IN_PARENS_RE = re.compile(r"\([^)]*→[^)]*\)")
_FLOW_ROUTE_HEADING_RE = re.compile(r"^#### `(GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS) (/[^`]*)`(?:\s+—\s+.+)?$")
_FLOW_TOOL_HEADING_RE = re.compile(r"^#### `([a-z][a-z0-9_]*)`(?:\s+—\s+.+)?$")
_FLOW_LOCAL_ANCHOR_LINK_RE = re.compile(r"\[[^\]]+\]\(#([^)]+)\)")
_FLOW_HEADING_RE = re.compile(r"^#{1,6}\s+(.+?)\s*$")
_ANCHOR_STRIP_RE = re.compile(r"[^\w가-힣\s-]")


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
    if _KOREAN_CHAR_RE.search(msg) is None:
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


def _join_route_path(*parts: str) -> str:
    joined = "".join(part.strip() for part in parts if part)
    joined = re.sub(r"/{2,}", "/", joined)
    if not joined.startswith("/"):
        joined = f"/{joined}"
    return "/" if joined == "/" else joined.rstrip("/")


def _normalize_http_methods(raw_methods: Iterable[str] | None) -> set[str]:
    methods = {m.upper() for m in (raw_methods or ())}
    if "GET" in methods:
        methods.discard("HEAD")
    return methods


def _collect_fastapi_routes(routes: Iterable[Any], *, prefix: str = "") -> set[tuple[str, str]]:
    from fastapi.routing import APIRoute
    from fastapi.staticfiles import StaticFiles
    from starlette.routing import Mount, Route

    found: set[tuple[str, str]] = set()
    for route in routes:
        effective_iter = getattr(route, "effective_route_contexts", None)
        if callable(effective_iter):
            for ctx in effective_iter():
                orig = getattr(ctx, "original_route", None)
                ctx_path = getattr(ctx, "path", "")
                if isinstance(orig, (APIRoute, Route)):
                    full_path = _join_route_path(prefix, str(ctx_path))
                    if full_path not in _FASTAPI_BUILTIN_DOC_PATHS:
                        found.update((m, full_path) for m in _normalize_http_methods(orig.methods))
                elif isinstance(orig, Mount) and not isinstance(orig.app, StaticFiles):
                    found.update(_collect_fastapi_routes(orig.routes, prefix=_join_route_path(prefix, str(ctx_path))))
            continue

        if isinstance(route, (APIRoute, Route)):
            full_path = _join_route_path(prefix, route.path)
            if full_path not in _FASTAPI_BUILTIN_DOC_PATHS:
                found.update((m, full_path) for m in _normalize_http_methods(route.methods))
        elif isinstance(route, Mount) and not isinstance(route.app, StaticFiles):
            found.update(_collect_fastapi_routes(route.routes, prefix=_join_route_path(prefix, route.path)))
    return found


def _collect_mcp_routes_and_tools() -> tuple[set[tuple[str, str]], set[str]]:
    mcp_python = REPO_ROOT / "backend" / "ops" / "mcp" / ".venv" / "bin" / "python"
    assert mcp_python.exists(), f"Expected independent ops-mcp venv at {mcp_python}. Run 'make setup' first."

    probe_script = (
        "import asyncio, json\n"
        "from starlette.routing import Route\n"
        "from ops_mcp.core.config import McpServerSettings\n"
        "from ops_mcp.server import create_mcp_server\n"
        "mcp = create_mcp_server(\n"
        "    McpServerSettings(\n"
        "        _env_file=None,\n"
        "        app_env='local',\n"
        "        mcp_api_token='probe-token',\n"
        '        webhook_channels_json=\'{"general_affairs":""}\',\n'
        "        local_holidays_path='',\n"
        "    )\n"
        ")\n"
        "tools = sorted(t.name for t in asyncio.run(mcp.list_tools()))\n"
        "routes = []\n"
        "for r in mcp.http_app().routes:\n"
        "    if isinstance(r, Route) and r.path != '/mcp':\n"
        "        methods = {m.upper() for m in (r.methods or ())}\n"
        "        if 'GET' in methods:\n"
        "            methods.discard('HEAD')\n"
        "        for m in sorted(methods):\n"
        "            routes.append([m, r.path])\n"
        "print(json.dumps({'tools': tools, 'routes': sorted(routes)}))\n"
    )
    clean_env = {k: os.environ[k] for k in ("PATH", "HOME", "SYSTEMROOT") if k in os.environ}
    result = subprocess.run(
        [str(mcp_python), "-c", probe_script],
        cwd=str(REPO_ROOT),
        env=clean_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"MCP route/tool probe failed:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    routes = {(str(method), _join_route_path(str(path))) for method, path in payload["routes"]}
    tools = {str(name) for name in payload["tools"]}
    return routes, tools


def _slugify_heading(title: str) -> str:
    cleaned = _ANCHOR_STRIP_RE.sub("", title.strip().lower())
    return re.sub(r"\s+", "-", cleaned)


def _validate_flow_code_line(lineno: int, line: str) -> tuple[bool, list[str]]:
    if not line.strip() or _FLOW_STAGE_HEADER_RE.match(line):
        return False, []
    if not line.startswith(_FLOW_RAIL_PREFIXES):
        return False, [f"{_FLOWS_DOC_REL}:{lineno} invalid 10-col ASCII rail prefix: {line!r}"]
    body = line[10:]
    if not body.strip():
        return False, [f"{_FLOWS_DOC_REL}:{lineno} empty pseudocode body after rail: {line!r}"]
    violations: list[str] = []
    if ";" in body:
        violations.append(f"{_FLOWS_DOC_REL}:{lineno} semicolon forbidden in pseudocode: {line!r}")
    if _FLOW_LEGACY_TAG_RE.search(body):
        violations.append(f"{_FLOWS_DOC_REL}:{lineno} legacy bracket layer tag forbidden: {line!r}")
    if _FLOW_ARROW_IN_PARENS_RE.search(body):
        violations.append(f"{_FLOWS_DOC_REL}:{lineno} arrow inside parentheses forbidden: {line!r}")
    return True, violations


def _record_flow_heading(
    lineno: int,
    line: str,
    current_section: str,
    section_routes: dict[str, set[tuple[str, str]]],
    mcp_tools: set[str],
    violations: list[str],
) -> None:
    route_match = _FLOW_ROUTE_HEADING_RE.match(line)
    if route_match:
        route = (route_match.group(1), _join_route_path(route_match.group(2)))
        if route in section_routes[current_section]:
            violations.append(f"{_FLOWS_DOC_REL}:{lineno} duplicate documented route in '{current_section}': {route}")
        section_routes[current_section].add(route)
        return

    if current_section == "3. MCP":
        tool_match = _FLOW_TOOL_HEADING_RE.match(line)
        if tool_match:
            tool_name = tool_match.group(1)
            if tool_name in mcp_tools:
                violations.append(f"{_FLOWS_DOC_REL}:{lineno} duplicate documented MCP tool: {tool_name}")
            mcp_tools.add(tool_name)


def _close_active_flow_entry(
    active_entry: tuple[int, str] | None,
    rail_lines: int,
    violations: list[str],
) -> None:
    if active_entry is not None and rail_lines == 0:
        entry_lineno, heading = active_entry
        violations.append(f"{_FLOWS_DOC_REL}:{entry_lineno} missing pseudocode rail block under '{heading}'")


def _parse_flows_doc(
    text: str,
) -> tuple[dict[str, set[tuple[str, str]]], set[str], list[str]]:
    section_routes: dict[str, set[tuple[str, str]]] = {}
    mcp_tools: set[str] = set()
    violations: list[str] = []
    heading_anchors: set[str] = set()
    anchor_refs: list[tuple[int, str]] = []

    current_section: str | None = None
    active_entry: tuple[int, str] | None = None
    active_entry_rail_lines = 0
    in_code = False
    block_start_lineno = 0
    block_rail_lines = 0
    code_block_count = 0

    for lineno, line in enumerate(text.splitlines(), start=1):
        if line.startswith("```"):
            if in_code:
                if block_rail_lines == 0:
                    violations.append(f"{_FLOWS_DOC_REL}:{block_start_lineno} empty pseudocode block")
                in_code = False
            else:
                in_code = True
                block_start_lineno = lineno
                block_rail_lines = 0
                code_block_count += 1
            continue

        if in_code:
            is_rail, line_violations = _validate_flow_code_line(lineno, line)
            violations.extend(line_violations)
            if is_rail:
                block_rail_lines += 1
                active_entry_rail_lines += 1
            continue

        heading_match = _FLOW_HEADING_RE.match(line)
        if heading_match:
            heading_anchors.add(_slugify_heading(heading_match.group(1)))

        anchor_refs.extend((lineno, match.group(1)) for match in _FLOW_LOCAL_ANCHOR_LINK_RE.finditer(line))

        if line.startswith(("## ", "### ", "#### ")):
            _close_active_flow_entry(active_entry, active_entry_rail_lines, violations)
            active_entry = None
            active_entry_rail_lines = 0

        if line.startswith("## "):
            current_section = line[3:].strip()
            section_routes.setdefault(current_section, set())
        elif current_section is not None and line.startswith("#### "):
            active_entry = (lineno, line.strip())
            _record_flow_heading(lineno, line, current_section, section_routes, mcp_tools, violations)

    _close_active_flow_entry(active_entry, active_entry_rail_lines, violations)
    if in_code:
        violations.append(f"{_FLOWS_DOC_REL}: unclosed fenced code block")
    if code_block_count == 0:
        violations.append(f"{_FLOWS_DOC_REL}: no pseudocode blocks found")

    violations.extend(
        f"{_FLOWS_DOC_REL}:{lineno} broken local anchor link '#{anchor}'"
        for lineno, anchor in anchor_refs
        if anchor not in heading_anchors
    )
    return section_routes, mcp_tools, violations


class TestCodeConsistency:
    def test_all_python_modules_start_with_future_annotations(self) -> None:
        """전 백엔드 패키지, `db/migrations`, `tools/` 내 비-`__init__.py` 파일이 `from __future__ import annotations`로 시작하는지 검증한다."""
        py_files = _iter_python_files(_FUTURE_ROOTS)
        assert py_files
        missing: list[str] = []
        for py_file in py_files:
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            if not _has_leading_future_annotations(tree):
                missing.append(py_file.relative_to(REPO_ROOT).as_posix())
        assert missing == [], f"Files missing leading 'from __future__ import annotations': {missing}"

    def test_all_logger_calls_use_lazy_formatting_and_snake_case_event(self) -> None:
        """전 백엔드 패키지 및 `db/migrations` 모든 logger 호출이 lazy `%s`, 한국어 원칙, `extra['event']` snake_case 규약을 따르는지 AST로 검증한다."""
        py_files = _iter_python_files(_LOG_ROOTS)
        assert py_files
        violations: list[str] = []
        for py_file in py_files:
            violations.extend(_scan_logger_violations(py_file))
        assert violations == [], f"Logger consistency violations detected: {violations}"

    def test_domain_settings_do_not_subclass_base_settings_directly(self) -> None:
        """워크스페이스 패키지 및 `db/migrations` 내 설정 클래스는 `BaseServiceSettings` 외에 `BaseSettings`를 직접 상속하지 않음을 AST로 검증한다."""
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
        """전 백엔드 패키지 및 `db/migrations` 내 도메인 열거형이 `StrEnum`을 사용하는지 AST로 검증한다."""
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
        from ops_api.core import dependencies as ops_deps

        assert hasattr(ops_deps, "OptionalOpsSessionFactoryDep")
        assert callable(getattr(ops_deps, "get_optional_ops_session_factory", None))

    def test_initial_migration_file_is_immutable(self) -> None:
        """확정 마이그레이션 리비전(`0001_v0_1_0_initial.py`)의 내용이 1바이트도 수정되지 않았음을 SHA-256으로 검증한다."""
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
        """전 모듈 단위 테스트 및 `tests/unit/` 내 `@pytest.mark.skip`/`skipif`/`xfail` 및 `pytest.skip()`/`xfail()` 무음 우회를 AST로 차단한다."""
        unit_files = _iter_python_files(_UNIT_TEST_ROOTS)
        assert unit_files
        violations: list[str] = []
        for py_file in unit_files:
            violations.extend(_scan_unit_test_skip_violations(py_file))
        assert violations == [], f"Forbidden skip/skipif/xfail usage in unit tests: {violations}"

    def test_flows_doc_matches_code_routes_mcp_tools_and_rail_format(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """`docs/flows.md`가 실제 마운트된 API 라우트·MCP 도구와 1:1 일치하고 10칸 고정 레일 규약을 지키는지 검증한다."""
        from knowledge_api.main import create_retrieval_app
        from knowledge_common.config import RetrievalSettings
        from ops_api.main import create_app
        from ops_common.config import OpsSettings

        flows_path = REPO_ROOT / _FLOWS_DOC_REL
        assert flows_path.is_file(), f"Missing flow documentation: {_FLOWS_DOC_REL}"

        section_routes, doc_mcp_tools, format_violations = _parse_flows_doc(flows_path.read_text(encoding="utf-8"))
        assert format_violations == [], f"docs/flows.md format/alignment violations: {format_violations}"

        for required_section in ("1. Ops", "2. Knowledge", "3. MCP"):
            assert required_section in section_routes, (
                f"Missing required section '## {required_section}' in {_FLOWS_DOC_REL}"
            )

        for field_name in set(OpsSettings.model_fields) | set(RetrievalSettings.model_fields):
            monkeypatch.delenv(field_name.upper(), raising=False)
            monkeypatch.delenv(field_name, raising=False)

        ops_app = create_app(
            settings=OpsSettings(_env_file=None, app_env="local"),
            open_db_pool=False,
            open_redis=False,
        )
        knowledge_app = create_retrieval_app(
            settings=RetrievalSettings(_env_file=None, app_env="local"),
            open_db_pool=False,
        )

        ops_routes = _collect_fastapi_routes(ops_app.routes)
        knowledge_routes = _collect_fastapi_routes(knowledge_app.routes)
        mcp_routes, mcp_tools = _collect_mcp_routes_and_tools()

        assert ops_routes, "Runtime route discovery found no Ops API routes"
        assert knowledge_routes, "Runtime route discovery found no Knowledge API routes"
        assert mcp_routes, "Runtime route discovery found no MCP custom routes"
        assert mcp_tools, "Runtime tool discovery found no MCP tools"

        assert section_routes["1. Ops"] == ops_routes, (
            f"Ops routes drift between code and {_FLOWS_DOC_REL}: "
            f"missing_in_doc={sorted(ops_routes - section_routes['1. Ops'])}, "
            f"extra_in_doc={sorted(section_routes['1. Ops'] - ops_routes)}"
        )
        assert section_routes["2. Knowledge"] == knowledge_routes, (
            f"Knowledge routes drift between code and {_FLOWS_DOC_REL}: "
            f"missing_in_doc={sorted(knowledge_routes - section_routes['2. Knowledge'])}, "
            f"extra_in_doc={sorted(section_routes['2. Knowledge'] - knowledge_routes)}"
        )
        assert section_routes["3. MCP"] == mcp_routes, (
            f"MCP routes drift between code and {_FLOWS_DOC_REL}: "
            f"missing_in_doc={sorted(mcp_routes - section_routes['3. MCP'])}, "
            f"extra_in_doc={sorted(section_routes['3. MCP'] - mcp_routes)}"
        )
        assert doc_mcp_tools == mcp_tools, (
            f"MCP tools drift between code and {_FLOWS_DOC_REL}: "
            f"missing_in_doc={sorted(mcp_tools - doc_mcp_tools)}, "
            f"extra_in_doc={sorted(doc_mcp_tools - mcp_tools)}"
        )
