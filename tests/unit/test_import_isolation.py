from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

_NON_SLICE_DIRS: frozenset[str] = frozenset({"core", "domain", "infra", "__pycache__"})

_WORKSPACE_SRC_ROOTS: tuple[str, ...] = (
    "backend/shared/src",
    "backend/ops/common/src",
    "backend/ops/api/src",
    "backend/ops/outbox-publisher/src",
    "backend/knowledge/common/src",
    "backend/knowledge/api/src",
    "backend/knowledge/index-worker/src",
)

_ALL_BACKEND_SRC_ROOTS: tuple[str, ...] = (
    *_WORKSPACE_SRC_ROOTS,
    "backend/ops/mcp/src",
)


def _discover_slice_names(api_root_rel: str) -> tuple[str, ...]:
    api_root = REPO_ROOT / api_root_rel
    return tuple(
        sorted(
            entry.name
            for entry in api_root.iterdir()
            if entry.is_dir() and not entry.name.startswith(".") and entry.name not in _NON_SLICE_DIRS
        )
    )


def _discover_package_modules(*src_roots_rel: str) -> tuple[str, ...]:
    modules: list[str] = []
    for rel_root in src_roots_rel:
        src_root = REPO_ROOT / rel_root
        for py_file in sorted(src_root.rglob("*.py")):
            if ".venv" in py_file.parts or "__pycache__" in py_file.parts or py_file.name == "__init__.py":
                continue
            modules.append(".".join(py_file.relative_to(src_root).with_suffix("").parts))
    return tuple(modules)


FORBIDDEN_API_MODULES: frozenset[str] = frozenset(
    {
        "kiwipiepy",
        "aio_pika",
        "shared.broker",
        "sentence_transformers",
        "optimum",
        "onnxruntime",
        "torch",
        "alembic",
        "pgvector",
        "ops_outbox_publisher",
        "ops_mcp",
        "knowledge_common",
        "knowledge_api",
        "knowledge_index_worker",
        "db_migrations",
    }
)

FORBIDDEN_OUTBOX_PUBLISHER_MODULES: frozenset[str] = frozenset(
    {
        "pgvector",
        "kiwipiepy",
        "alembic",
        "fastapi",
        "httpx",
        "langgraph",
        "redis",
        "ops_api",
        "ops_common.models.entities",
        "ops_mcp",
        "knowledge_common",
        "knowledge_api",
        "knowledge_index_worker",
        "shared.http",
        "db_migrations",
    }
)

FORBIDDEN_KNOWLEDGE_API_MODULES: frozenset[str] = frozenset(
    {
        "aio_pika",
        "alembic",
        "psycopg_pool",
        "redis",
        "langchain_core",
        "langgraph",
        "shared.broker.rabbitmq",
        "ops_common",
        "ops_api",
        "ops_outbox_publisher",
        "ops_mcp",
        "knowledge_index_worker",
        "db_migrations",
    }
)

FORBIDDEN_INDEX_WORKER_MODULES: frozenset[str] = frozenset(
    {
        "fastapi",
        "uvicorn",
        "starlette",
        "redis",
        "langgraph",
        "langchain_core",
        "alembic",
        "torch",
        "optimum",
        "onnxruntime",
        "ops_common",
        "ops_api",
        "ops_outbox_publisher",
        "ops_mcp",
        "knowledge_api",
        "shared.http",
        "db_migrations",
    }
)

FORBIDDEN_MIGRATIONS_MODULES: frozenset[str] = frozenset(
    {
        "fastapi",
        "uvicorn",
        "kiwipiepy",
        "pgvector",
        "aio_pika",
        "redis",
        "ops_api",
        "ops_outbox_publisher",
        "ops_mcp",
        "knowledge_common",
        "knowledge_api",
        "knowledge_index_worker",
        "shared.http",
    }
)

FORBIDDEN_MCP_MODULES: frozenset[str] = frozenset(
    {
        "shared",
        "ops_common",
        "ops_api",
        "ops_outbox_publisher",
        "knowledge_common",
        "knowledge_api",
        "knowledge_index_worker",
        "db_migrations",
        "pgvector",
        "langgraph",
        "alembic",
    }
)

FORBIDDEN_CONFTEST_MODULES: frozenset[str] = FORBIDDEN_API_MODULES | frozenset(
    {
        "shared",
        "ops_common",
        "ops_api",
        "db_migrations",
        "ops_mcp",
        "langgraph",
        "langchain_core",
        "sqlalchemy",
    }
)

_API_ERROR_ALLOWED_FILES: frozenset[str] = frozenset(
    {
        "backend/ops/api/src/ops_api/chat/service.py",
        "backend/ops/api/src/ops_api/chat/guards.py",
    }
)
_API_ERROR_ALLOWED_PREFIXES: tuple[str, ...] = (
    "backend/ops/api/src/ops_api/core/",
    "backend/knowledge/api/src/knowledge_api/core/",
)
_GRANT_SELECT_RE = re.compile(
    r"\bGRANT\s+SELECT\s+ON\s+(?P<targets>.+?)\s+TO\s+(?P<grantees>.+?)\s*$",
    flags=re.IGNORECASE | re.DOTALL,
)

EXPECTED_OPS_SLICE_NAMES: tuple[str, ...] = ("chat", "directory", "policies", "posts", "rag", "system")
EXPECTED_KNOWLEDGE_SLICE_NAMES: tuple[str, ...] = ("search", "sync", "system")

OPS_SLICE_NAMES: tuple[str, ...] = _discover_slice_names("backend/ops/api/src/ops_api")
KNOWLEDGE_SLICE_NAMES: tuple[str, ...] = _discover_slice_names("backend/knowledge/api/src/knowledge_api")

_API_SHARED_ALLOWLIST: tuple[str, ...] = (
    "shared.contracts.content",
    "shared.contracts.enums",
    "shared.contracts.events",
    "shared.contracts.ids",
    "shared.contracts.retrieval",
    "shared.runtime.config",
    "shared.runtime.heartbeat",
    "shared.runtime.logging",
    "shared.runtime.version",
    "shared.http.errors",
    "shared.http.middleware",
    "shared.http.schemas",
    "shared.db.pool",
    "shared.db.sqlalchemy",
)

_OUTBOX_PUBLISHER_SHARED_ALLOWLIST: tuple[str, ...] = (
    "shared.contracts.enums",
    "shared.contracts.events",
    "shared.contracts.ids",
    "shared.runtime.config",
    "shared.runtime.heartbeat",
    "shared.runtime.logging",
    "shared.runtime.version",
    "shared.db.sqlalchemy",
    "shared.broker.protocol",
    "shared.broker.rabbitmq",
)

_KNOWLEDGE_API_SHARED_ALLOWLIST: tuple[str, ...] = (
    "shared.contracts.enums",
    "shared.contracts.ids",
    "shared.contracts.retrieval",
    "shared.runtime.config",
    "shared.runtime.heartbeat",
    "shared.runtime.logging",
    "shared.runtime.version",
    "shared.http.errors",
    "shared.http.middleware",
    "shared.http.schemas",
    "shared.db.sqlalchemy",
)

_INDEX_WORKER_SHARED_ALLOWLIST: tuple[str, ...] = (
    "shared.contracts.content",
    "shared.contracts.enums",
    "shared.contracts.events",
    "shared.contracts.ids",
    "shared.runtime.config",
    "shared.runtime.heartbeat",
    "shared.runtime.logging",
    "shared.runtime.version",
    "shared.db.sqlalchemy",
    "shared.broker.protocol",
    "shared.broker.rabbitmq",
)

EXPECTED_REPOSITORY_FILES: tuple[str, ...] = (
    "backend/knowledge/api/src/knowledge_api/search/repository.py",
    "backend/knowledge/api/src/knowledge_api/sync/repository.py",
    "backend/knowledge/index-worker/src/knowledge_index_worker/repository.py",
    "backend/ops/api/src/ops_api/chat/repository.py",
    "backend/ops/api/src/ops_api/directory/repository.py",
    "backend/ops/api/src/ops_api/policies/repository.py",
    "backend/ops/api/src/ops_api/posts/repository.py",
    "backend/ops/api/src/ops_api/rag/repository.py",
    "backend/ops/outbox-publisher/src/ops_outbox_publisher/repository.py",
)

EXPECTED_ROUTER_FILES: tuple[str, ...] = (
    "backend/knowledge/api/src/knowledge_api/search/router.py",
    "backend/knowledge/api/src/knowledge_api/sync/router.py",
    "backend/knowledge/api/src/knowledge_api/system/router.py",
    "backend/ops/api/src/ops_api/chat/router.py",
    "backend/ops/api/src/ops_api/directory/router.py",
    "backend/ops/api/src/ops_api/policies/router.py",
    "backend/ops/api/src/ops_api/posts/router.py",
    "backend/ops/api/src/ops_api/rag/router.py",
    "backend/ops/api/src/ops_api/system/router.py",
)

EXPECTED_WORKSPACE_MEMBERS: tuple[str, ...] = (
    "backend/shared",
    "backend/ops/common",
    "backend/ops/api",
    "backend/ops/outbox-publisher",
    "backend/knowledge/common",
    "backend/knowledge/api",
    "backend/knowledge/index-worker",
    "db/migrations",
)

FORBIDDEN_SERVICE_SYMBOLS: frozenset[str] = frozenset(
    {"APIRouter", "FastAPI", "Request", "Depends", "Query", "Path", "Header"}
)


def _collect_ast_imports(tree: ast.AST) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend((node.lineno, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.append((node.lineno, node.module))
    return found


def _collect_ast_import_details(tree: ast.AST) -> list[tuple[int, str, tuple[str, ...]]]:
    found: list[tuple[int, str, tuple[str, ...]]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend((node.lineno, alias.name, ()) for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names = tuple(alias.name for alias in node.names)
            found.append((node.lineno, node.module, names))
    return found


def _matches_prefix(mod: str, prefixes: tuple[str, ...]) -> bool:
    return any(mod == prefix or mod.startswith(prefix + ".") for prefix in prefixes)


def _run_import_probe(
    modules: tuple[str, ...],
    forbidden: frozenset[str],
    *,
    label: str,
    python_exe: Path | None = None,
) -> None:
    assert modules, f"No modules discovered for {label}"
    import_lines = "\n".join(f"import {mod}" for mod in modules)
    probe_script = (
        "import json, sys\n"
        f"{import_lines}\n"
        f"forbidden = {sorted(forbidden)!r}\n"
        "loaded = sorted(m for m in forbidden if m in sys.modules or any(k.startswith(m + '.') for k in sys.modules))\n"
        "print(json.dumps({'loaded': loaded}))\n"
    )
    exe = str(python_exe) if python_exe is not None else sys.executable
    env = dict(os.environ)
    result = subprocess.run(
        [exe, "-c", probe_script],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"Subprocess failed ({label}):\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    assert payload["loaded"] == [], f"Forbidden modules loaded in {label} process: {payload['loaded']}"


def _scan_cross_slice_violations(api_pkg_rel: str, module_prefix: str, slice_names: tuple[str, ...]) -> list[str]:
    violations: list[str] = []
    api_root = REPO_ROOT / api_pkg_rel
    for slice_name in slice_names:
        slice_dir = api_root / slice_name
        assert slice_dir.is_dir(), f"Missing expected slice directory: {slice_dir}"
        forbidden_prefixes = tuple(f"{module_prefix}.{other}" for other in slice_names if other != slice_name)
        for py_file in sorted(slice_dir.rglob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for lineno, mod in _collect_ast_imports(tree):
                if _matches_prefix(mod, forbidden_prefixes):
                    rel = py_file.relative_to(REPO_ROOT)
                    violations.append(f"{rel}:{lineno} imports {mod}")
    return violations


def _scan_layer_violations(
    rel_paths: tuple[str, ...],
    *,
    forbidden_prefixes: tuple[str, ...],
    forbidden_suffixes: tuple[str, ...] = (),
    forbidden_calls: tuple[str, ...] = (),
    label: str,
) -> list[str]:
    violations: list[str] = []
    for rel_path in rel_paths:
        path = REPO_ROOT / rel_path
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for lineno, mod in _collect_ast_imports(tree):
            has_bad_suffix = any(mod.endswith(suffix) for suffix in forbidden_suffixes)
            has_bad_prefix = _matches_prefix(mod, forbidden_prefixes)
            if has_bad_suffix or has_bad_prefix:
                violations.append(f"{rel_path}:{lineno} forbidden {label} import {mod}")
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in forbidden_calls
            ):
                violations.append(f"{rel_path}:{node.lineno} forbidden {label} call .{node.func.attr}()")
    return violations


def _scan_service_violations(rel_paths: tuple[str, ...]) -> list[str]:
    violations: list[str] = []
    for rel_path in rel_paths:
        path = REPO_ROOT / rel_path
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        allow_fastapi = rel_path == "backend/ops/api/src/ops_api/chat/service.py"
        for lineno, mod, names in _collect_ast_import_details(tree):
            if not allow_fastapi and _matches_prefix(mod, ("fastapi",)):
                violations.append(f"{rel_path}:{lineno} forbidden service import {mod}")
            if _matches_prefix(mod, ("starlette", "ops_mcp")):
                violations.append(f"{rel_path}:{lineno} forbidden service import {mod}")
            if mod == "router" or mod.endswith(".router"):
                violations.append(f"{rel_path}:{lineno} forbidden service router import {mod}")
            if mod == "core.dependencies" or mod.endswith(".core.dependencies") or ".core.dependencies." in mod:
                violations.append(f"{rel_path}:{lineno} forbidden service dependencies import {mod}")
            if _matches_prefix(mod, ("fastapi", "starlette")):
                bad_names = [name for name in names if name in FORBIDDEN_SERVICE_SYMBOLS]
                if bad_names or mod.split(".")[-1] in FORBIDDEN_SERVICE_SYMBOLS:
                    violations.append(f"{rel_path}:{lineno} forbidden service FastAPI symbol {bad_names or mod}")
    return violations


def _scan_core_boundary_violations() -> list[str]:
    violations: list[str] = []
    ops_core_files = tuple(
        p
        for p in _discover_non_init_files("backend/ops/api/src/ops_api/core")
        if p != "backend/ops/api/src/ops_api/core/runtime.py"
    )
    assert ops_core_files
    ops_forbidden = (*(f"ops_api.{name}" for name in OPS_SLICE_NAMES), "ops_api.infra")
    for rel_path in ops_core_files:
        tree = ast.parse((REPO_ROOT / rel_path).read_text(encoding="utf-8"), filename=rel_path)
        for lineno, mod, names in _collect_ast_import_details(tree):
            if rel_path == "backend/ops/api/src/ops_api/core/errors.py" and mod == "ops_api.infra.locks":
                if names != ("ThreadLockUnavailableError",):
                    violations.append(f"{rel_path}:{lineno} unexpected infra import names {names}")
                continue
            if _matches_prefix(mod, ops_forbidden):
                violations.append(f"{rel_path}:{lineno} forbidden core import {mod}")

    knowledge_core_files = tuple(
        p
        for p in _discover_non_init_files("backend/knowledge/api/src/knowledge_api/core")
        if p != "backend/knowledge/api/src/knowledge_api/core/runtime.py"
    )
    assert knowledge_core_files
    knowledge_forbidden = (*(f"knowledge_api.{name}" for name in KNOWLEDGE_SLICE_NAMES), "knowledge_api.infra")
    violations.extend(
        _scan_layer_violations(
            knowledge_core_files,
            forbidden_prefixes=knowledge_forbidden,
            label="knowledge_core",
        )
    )
    return violations


def _is_api_error_allowed(rel_path: str) -> bool:
    return rel_path in _API_ERROR_ALLOWED_FILES or rel_path.startswith(_API_ERROR_ALLOWED_PREFIXES)


def _scan_api_error_boundary_violations() -> list[str]:
    violations: list[str] = []
    domain_files = (
        *_discover_non_init_files("backend/ops/api/src"),
        *_discover_non_init_files("backend/knowledge/api/src"),
        *_discover_non_init_files("backend/ops/outbox-publisher/src"),
        *_discover_non_init_files("backend/knowledge/index-worker/src"),
    )
    for rel_path in domain_files:
        if _is_api_error_allowed(rel_path):
            continue
        tree = ast.parse((REPO_ROOT / rel_path).read_text(encoding="utf-8"), filename=rel_path)
        for lineno, mod, names in _collect_ast_import_details(tree):
            if mod == "shared.http.errors" or "ApiError" in names:
                violations.append(f"{rel_path}:{lineno} forbidden ApiError import from {mod}")

    workspace_files = tuple(p for root in _WORKSPACE_SRC_ROOTS for p in _discover_non_init_files(root))
    for rel_path in workspace_files:
        if rel_path == "backend/shared/src/shared/http/errors.py":
            continue
        tree = ast.parse((REPO_ROOT / rel_path).read_text(encoding="utf-8"), filename=rel_path)
        for lineno, mod, names in _collect_ast_import_details(tree):
            if "HTTPException" in names or mod.endswith(".HTTPException"):
                violations.append(f"{rel_path}:{lineno} forbidden HTTPException import from {mod}")
    return violations


def _scan_migrations_and_tools_violations() -> list[str]:
    migration_files = tuple(
        p
        for p in _discover_non_init_files("db/migrations/src/db_migrations")
        if not p.startswith("db/migrations/src/db_migrations/versions/")
    )
    assert migration_files
    runtime_files = (
        *(p for root in _ALL_BACKEND_SRC_ROOTS for p in _discover_non_init_files(root)),
        *migration_files,
    )
    return [
        *_scan_layer_violations(
            migration_files,
            forbidden_prefixes=(
                "knowledge_common",
                "knowledge_api",
                "knowledge_index_worker",
                "ops_api",
                "ops_outbox_publisher",
                "ops_mcp",
                "fastapi",
                "aio_pika",
                "kiwipiepy",
                "pgvector",
                "redis",
                "tools",
                "tests",
            ),
            forbidden_suffixes=(".router", ".service", ".repository"),
            label="migrations",
        ),
        *_scan_layer_violations(
            runtime_files,
            forbidden_prefixes=("tools", "tests"),
            label="runtime_no_tools_or_tests",
        ),
    ]


def _extract_mcp_view_names_ast() -> set[str]:
    tree = ast.parse((REPO_ROOT / "backend/ops/mcp/src/ops_mcp/core/views.py").read_text(encoding="utf-8"))
    views: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        is_table = (isinstance(node.func, ast.Name) and node.func.id == "Table") or (
            isinstance(node.func, ast.Attribute) and node.func.attr == "Table"
        )
        if not is_table or len(node.args) < 2:
            continue
        if (
            isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
            and isinstance(node.args[1], ast.Name)
            and node.args[1].id == "ops_views_metadata"
        ):
            views.add(node.args[0].value)
    return views


def _extract_module_constant_ast(rel_path: str, var_name: str) -> ast.expr | None:
    tree = ast.parse((REPO_ROOT / rel_path).read_text(encoding="utf-8"), filename=rel_path)
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == var_name
        ):
            return node.value
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == var_name:
            return node.value
    return None


def _extract_mcp_granted_views_ast() -> tuple[set[str], list[str]]:
    sql_node = _extract_module_constant_ast("db/migrations/src/db_migrations/runner.py", "POST_MIGRATION_GRANTS_SQL")
    assert isinstance(sql_node, ast.Constant) and isinstance(sql_node.value, str)
    granted_views: set[str] = set()
    non_view_grants: list[str] = []
    for raw_stmt in sql_node.value.split(";"):
        stmt = raw_stmt.strip()
        if not stmt:
            continue
        match = _GRANT_SELECT_RE.match(stmt)
        if not match:
            continue
        grantees = {g.strip().lower() for g in match.group("grantees").split(",") if g.strip()}
        if "mcp_readonly" not in grantees:
            continue
        for raw_target in match.group("targets").split(","):
            target = raw_target.strip()
            if not target:
                continue
            if target.startswith("ops.v_"):
                granted_views.add(target.removeprefix("ops."))
            else:
                non_view_grants.append(target)
    return granted_views, non_view_grants


def _extract_env_excluded_views_ast() -> set[str]:
    expr = _extract_module_constant_ast("db/migrations/src/db_migrations/env.py", "EXCLUDED_OPS_TABLES")
    assert isinstance(expr, ast.Call) and expr.args
    container = expr.args[0]
    assert isinstance(container, (ast.Set, ast.List, ast.Tuple))
    return {
        elt.value
        for elt in container.elts
        if isinstance(elt, ast.Constant) and isinstance(elt.value, str) and elt.value.startswith("v_")
    }


def _discover_non_init_files(rel_root: str) -> tuple[str, ...]:
    return tuple(
        sorted(
            p.relative_to(REPO_ROOT).as_posix()
            for p in (REPO_ROOT / rel_root).rglob("*.py")
            if ".venv" not in p.parts and "__pycache__" not in p.parts and p.name != "__init__.py"
        )
    )


def _discover_workspace_files_by_name(filename: str) -> tuple[str, ...]:
    found: list[str] = []
    for rel_root in _WORKSPACE_SRC_ROOTS:
        found.extend(p.relative_to(REPO_ROOT).as_posix() for p in (REPO_ROOT / rel_root).rglob(filename))
    return tuple(sorted(found))


class TestApiImportIsolation:
    def test_ops_api_imports_do_not_load_forbidden_ml_or_broker_modules(self) -> None:
        modules = _discover_package_modules("backend/ops/api/src", "backend/ops/common/src") + _API_SHARED_ALLOWLIST
        _run_import_probe(modules, FORBIDDEN_API_MODULES, label="ops-api")

    def test_outbox_publisher_imports_do_not_load_forbidden_modules(self) -> None:
        modules = (
            *_discover_package_modules("backend/ops/outbox-publisher/src"),
            "ops_common.config",
            "ops_common.models.outbox",
            *_OUTBOX_PUBLISHER_SHARED_ALLOWLIST,
        )
        _run_import_probe(modules, FORBIDDEN_OUTBOX_PUBLISHER_MODULES, label="outbox-publisher")

    def test_knowledge_api_imports_do_not_load_forbidden_modules(self) -> None:
        modules = (
            _discover_package_modules("backend/knowledge/api/src", "backend/knowledge/common/src")
            + _KNOWLEDGE_API_SHARED_ALLOWLIST
        )
        _run_import_probe(modules, FORBIDDEN_KNOWLEDGE_API_MODULES, label="knowledge-api")

    def test_index_worker_imports_do_not_load_forbidden_modules(self) -> None:
        modules = (
            _discover_package_modules("backend/knowledge/index-worker/src", "backend/knowledge/common/src")
            + _INDEX_WORKER_SHARED_ALLOWLIST
        )
        _run_import_probe(modules, FORBIDDEN_INDEX_WORKER_MODULES, label="index-worker")

    def test_db_migrations_imports_do_not_load_forbidden_modules(self) -> None:
        modules = (
            "db_migrations.runner",
            "ops_common.models.outbox",
            "ops_common.models.entities",
            "shared.db.sqlalchemy",
            "shared.runtime.config",
            "shared.runtime.logging",
        )
        _run_import_probe(modules, FORBIDDEN_MIGRATIONS_MODULES, label="db-migrations")

    def test_ops_mcp_isolated_venv_imports_do_not_load_forbidden_modules(self) -> None:
        mcp_python = REPO_ROOT / "backend" / "ops" / "mcp" / ".venv" / "bin" / "python"
        assert mcp_python.exists(), f"Expected independent ops-mcp venv at {mcp_python}. Run 'make setup' first."
        modules = _discover_package_modules("backend/ops/mcp/src")
        _run_import_probe(modules, FORBIDDEN_MCP_MODULES, label="ops-mcp", python_exe=mcp_python)

    def test_tests_conftest_does_not_eagerly_load_forbidden_modules(self) -> None:
        _run_import_probe(("tests.conftest",), FORBIDDEN_CONFTEST_MODULES, label="tests.conftest")

    def test_ops_domain_slices_do_not_cross_import(self) -> None:
        """`backend/ops/api/src/ops_api/` 내 도메인·기능 슬라이스끼리 서로 직접 import하지 않음을 AST로 강제한다."""
        assert OPS_SLICE_NAMES == EXPECTED_OPS_SLICE_NAMES
        violations = _scan_cross_slice_violations("backend/ops/api/src/ops_api", "ops_api", OPS_SLICE_NAMES)
        assert violations == [], f"Cross-slice imports detected in ops_api: {violations}"

    def test_knowledge_domain_slices_do_not_cross_import(self) -> None:
        """`backend/knowledge/api/src/knowledge_api/` 내 도메인·기능 슬라이스끼리 서로 직접 import하지 않음을 AST로 강제한다."""
        assert KNOWLEDGE_SLICE_NAMES == EXPECTED_KNOWLEDGE_SLICE_NAMES
        violations = _scan_cross_slice_violations(
            "backend/knowledge/api/src/knowledge_api",
            "knowledge_api",
            KNOWLEDGE_SLICE_NAMES,
        )
        assert violations == [], f"Cross-slice imports detected in knowledge_api: {violations}"

    def test_alembic_env_registers_all_ops_orm_models(self) -> None:
        """`db/migrations/src/db_migrations/env.py`가 모든 `OpsBase` ORM 모델을 빠짐없이 등록하는지 서브프로세스로 검증한다."""
        probe_script = (
            "import ast, importlib, json\n"
            "from pathlib import Path\n"
            "env_tree = ast.parse(Path('db/migrations/src/db_migrations/env.py').read_text(encoding='utf-8'))\n"
            "env_imports = set()\n"
            "for node in ast.walk(env_tree):\n"
            "    if isinstance(node, ast.Import):\n"
            "        for alias in node.names:\n"
            "            env_imports.add(alias.name)\n"
            "    elif isinstance(node, ast.ImportFrom) and node.module:\n"
            "        env_imports.add(node.module)\n"
            "for mod in sorted(m for m in env_imports if m.startswith('ops_common')):\n"
            "    importlib.import_module(mod)\n"
            "from ops_common.models.outbox import OpsBase\n"
            "registered_by_env = sorted(OpsBase.metadata.tables.keys())\n"
            "for src_root in (Path('backend/ops/common/src'), Path('backend/ops/api/src'), Path('backend/ops/outbox-publisher/src')):\n"
            "    for p in sorted(src_root.rglob('*.py')):\n"
            "        if p.name == '__init__.py' or '__pycache__' in p.parts:\n"
            "            continue\n"
            "        if p.name == 'models.py' or 'models' in p.parts:\n"
            "            mod_name = '.'.join(p.relative_to(src_root).with_suffix('').parts)\n"
            "            importlib.import_module(mod_name)\n"
            "all_ops_tables = sorted(OpsBase.metadata.tables.keys())\n"
            "print(json.dumps({'registered_by_env': registered_by_env, 'all_ops_tables': all_ops_tables}))\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", probe_script],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"Subprocess failed:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
        payload = json.loads(result.stdout.strip().splitlines()[-1])
        expected = [
            "ops.board_posts",
            "ops.chat_audit_logs",
            "ops.chat_threads",
            "ops.departments",
            "ops.domain_outbox",
            "ops.employees",
            "ops.policies",
            "ops.policy_revisions",
            "ops.users",
        ]
        assert payload["registered_by_env"] == expected
        assert payload["all_ops_tables"] == expected

    def test_layering_srp_boundaries(self) -> None:
        """전 프로젝트 repository / router / service / schemas / models / common / shared / core / mcp 계층 경계를 AST로 강제한다."""
        discovered_repos = _discover_workspace_files_by_name("repository.py")
        discovered_routers = _discover_workspace_files_by_name("router.py")
        discovered_services = _discover_workspace_files_by_name("service.py")
        discovered_schemas = _discover_workspace_files_by_name("schemas.py")
        discovered_models = tuple(
            sorted(
                {
                    *_discover_workspace_files_by_name("models.py"),
                    *_discover_non_init_files("backend/ops/common/src/ops_common/models"),
                }
            )
        )
        assert discovered_repos == EXPECTED_REPOSITORY_FILES
        assert discovered_routers == EXPECTED_ROUTER_FILES
        assert discovered_services
        assert discovered_schemas
        assert discovered_models

        violations = [
            *_scan_layer_violations(
                discovered_repos,
                forbidden_prefixes=(
                    "ops_api.core.outbox",
                    "shared.contracts.events",
                    "fastapi",
                    "starlette",
                ),
                forbidden_suffixes=(".schemas",),
                forbidden_calls=("begin", "commit", "rollback"),
                label="repository",
            ),
            *_scan_layer_violations(
                discovered_routers,
                forbidden_prefixes=("sqlalchemy", "psycopg", "psycopg_pool", "ops_api.core.outbox"),
                forbidden_suffixes=(".repository",),
                forbidden_calls=("begin", "commit", "rollback"),
                label="router",
            ),
            *_scan_service_violations(discovered_services),
            *_scan_layer_violations(
                discovered_schemas,
                forbidden_prefixes=("sqlalchemy", "psycopg", "psycopg_pool", "fastapi", "starlette"),
                label="schemas",
            ),
            *_scan_layer_violations(
                discovered_models,
                forbidden_prefixes=("fastapi", "starlette", "pydantic", "aio_pika"),
                label="models",
            ),
            *_scan_layer_violations(
                _discover_non_init_files("backend/shared/src"),
                forbidden_prefixes=(
                    "ops_common",
                    "ops_api",
                    "ops_outbox_publisher",
                    "ops_mcp",
                    "knowledge_common",
                    "knowledge_api",
                    "knowledge_index_worker",
                    "db_migrations",
                ),
                label="shared",
            ),
            *_scan_layer_violations(
                _discover_non_init_files("backend/ops/common/src"),
                forbidden_prefixes=(
                    "ops_api",
                    "ops_outbox_publisher",
                    "ops_mcp",
                    "knowledge_common",
                    "knowledge_api",
                    "knowledge_index_worker",
                    "fastapi",
                    "langgraph",
                    "aio_pika",
                ),
                label="ops_common",
            ),
            *_scan_layer_violations(
                _discover_non_init_files("backend/ops/outbox-publisher/src"),
                forbidden_prefixes=(
                    "ops_api",
                    "ops_common.models.entities",
                    "ops_mcp",
                    "knowledge_common",
                    "knowledge_api",
                    "knowledge_index_worker",
                    "shared.http",
                    "fastapi",
                    "starlette",
                    "langgraph",
                    "kiwipiepy",
                    "pgvector",
                    "alembic",
                ),
                label="ops_outbox_publisher",
            ),
            *_scan_layer_violations(
                _discover_non_init_files("backend/knowledge/common/src"),
                forbidden_prefixes=(
                    "knowledge_api",
                    "knowledge_index_worker",
                    "ops_common",
                    "ops_api",
                    "ops_outbox_publisher",
                    "ops_mcp",
                    "fastapi",
                    "langgraph",
                    "aio_pika",
                ),
                label="knowledge_common",
            ),
            *_scan_layer_violations(
                tuple(
                    p
                    for p in _discover_non_init_files("backend/knowledge/common/src")
                    if p != "backend/knowledge/common/src/knowledge_common/models.py"
                ),
                forbidden_prefixes=("sqlalchemy",),
                label="knowledge_common_non_models",
            ),
            *_scan_layer_violations(
                _discover_non_init_files("backend/ops/api/src/ops_api/domain"),
                forbidden_prefixes=(
                    "ops_api.core",
                    "ops_api.infra",
                    *(f"ops_api.{name}" for name in OPS_SLICE_NAMES),
                    "ops_outbox_publisher",
                    "knowledge_common",
                    "knowledge_api",
                    "knowledge_index_worker",
                    "fastapi",
                    "starlette",
                    "pydantic",
                    "aio_pika",
                ),
                label="ops_domain_leaf",
            ),
            *_scan_core_boundary_violations(),
            *_scan_api_error_boundary_violations(),
            *_scan_migrations_and_tools_violations(),
            *_scan_layer_violations(
                ("backend/ops/mcp/src/ops_mcp/tools/registry.py",),
                forbidden_prefixes=("starlette",),
                forbidden_calls=("custom_route",),
                label="mcp_registry",
            ),
            *_scan_layer_violations(
                (
                    "backend/ops/mcp/src/ops_mcp/tools/rdb.py",
                    "backend/ops/mcp/src/ops_mcp/tools/external.py",
                ),
                forbidden_prefixes=("fastmcp", "starlette"),
                label="mcp_tools_impl",
            ),
        ]
        assert violations == [], f"SRP layering boundary violations detected: {violations}"

    def test_workspace_members_zero_byte_inits_and_no_legacy_paths(self) -> None:
        """구 경로 완전 제거, uv workspace 멤버 정합 및 모든 패키지 `__init__.py` 0바이트 규칙을 검증한다."""
        pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        ws = pyproject["tool"]["uv"]["workspace"]
        assert tuple(ws["members"]) == EXPECTED_WORKSPACE_MEMBERS
        assert tuple(ws["exclude"]) == ("backend/ops/mcp",)

        legacy_paths = (
            "app",
            "mcp_server",
            "migrations",
            "scripts",
            "docker",
            "web",
            "Dockerfile",
            "alembic.ini",
        )
        existing_legacy = [rel for rel in legacy_paths if (REPO_ROOT / rel).exists()]
        assert existing_legacy == [], f"Legacy paths still exist: {existing_legacy}"

        non_empty_inits: list[str] = []
        for root_name in ("backend", "db/migrations/src", "tools"):
            for init_file in sorted((REPO_ROOT / root_name).rglob("__init__.py")):
                if ".venv" in init_file.parts:
                    continue
                if init_file.stat().st_size != 0:
                    non_empty_inits.append(f"{init_file.relative_to(REPO_ROOT)} ({init_file.stat().st_size} bytes)")
        assert non_empty_inits == [], f"Non-empty __init__.py files found: {non_empty_inits}"

    def test_mcp_views_grants_and_alembic_exclusions_are_in_sync(self) -> None:
        """`ops_mcp/core/views.py`, `db_migrations/runner.py` GRANT, `db_migrations/env.py` 제외 목록의 VIEW 정합을 AST로 검증한다."""
        defined_views = _extract_mcp_view_names_ast()
        granted_views, non_view_grants = _extract_mcp_granted_views_ast()
        excluded_views = _extract_env_excluded_views_ast()

        assert defined_views, "Expected ops.v_* views in ops_mcp/core/views.py"
        assert all(name.startswith("v_") for name in defined_views), f"Non-view table in views.py: {defined_views}"
        assert non_view_grants == [], f"mcp_readonly granted SELECT on non-view objects: {non_view_grants}"
        assert defined_views == granted_views == excluded_views, (
            f"MCP view drift detected: views.py={sorted(defined_views)}, "
            f"runner.py={sorted(granted_views)}, env.py={sorted(excluded_views)}"
        )

    def test_pyproject_dependency_isolation_matrix(self) -> None:
        """9개 패키지 `pyproject.toml`의 직접 의존성·extra 선언이 도메인·프로세스 물리 격리 매트릭스를 위반하지 않음을 검증한다."""
        dep_re = re.compile(r"^\s*([A-Za-z0-9._-]+)(?:\[([^\]]+)\])?")

        def _parse_deps(rel_pyproject: str) -> tuple[set[str], dict[str, set[str]]]:
            cfg = tomllib.loads((REPO_ROOT / rel_pyproject).read_text(encoding="utf-8"))
            names: set[str] = set()
            extras_by_pkg: dict[str, set[str]] = {}
            for spec in cfg["project"].get("dependencies", []):
                match = dep_re.match(spec)
                assert match, f"Unparseable dependency spec '{spec}' in {rel_pyproject}"
                pkg = match.group(1).lower().replace("_", "-")
                names.add(pkg)
                raw_extras = match.group(2)
                if raw_extras:
                    extras_by_pkg.setdefault(pkg, set()).update(
                        e.strip().lower() for e in raw_extras.split(",") if e.strip()
                    )
            return names, extras_by_pkg

        forbidden_deps: dict[str, set[str]] = {
            "backend/shared/pyproject.toml": {
                "fastapi",
                "uvicorn",
                "aio-pika",
                "langgraph",
                "kiwipiepy",
                "pgvector",
                "alembic",
                "redis",
                "langfuse",
            },
            "backend/ops/common/pyproject.toml": {
                "fastapi",
                "uvicorn",
                "aio-pika",
                "langgraph",
                "redis",
                "kiwipiepy",
                "pgvector",
                "alembic",
                "ops-api",
                "knowledge-common",
            },
            "backend/ops/api/pyproject.toml": {
                "kiwipiepy",
                "pgvector",
                "aio-pika",
                "alembic",
                "ops-outbox-publisher",
                "ops-mcp",
                "knowledge-common",
                "knowledge-api",
                "knowledge-index-worker",
                "db-migrations",
            },
            "backend/ops/outbox-publisher/pyproject.toml": {
                "fastapi",
                "uvicorn",
                "langgraph",
                "redis",
                "kiwipiepy",
                "pgvector",
                "alembic",
                "httpx",
                "ops-api",
                "ops-mcp",
                "knowledge-common",
                "knowledge-api",
                "knowledge-index-worker",
                "db-migrations",
            },
            "backend/ops/mcp/pyproject.toml": {
                "shared",
                "ops-common",
                "ops-api",
                "ops-outbox-publisher",
                "knowledge-common",
                "knowledge-api",
                "knowledge-index-worker",
                "db-migrations",
                "fastapi",
                "langgraph",
                "kiwipiepy",
                "pgvector",
                "aio-pika",
                "alembic",
            },
            "backend/knowledge/common/pyproject.toml": {
                "fastapi",
                "uvicorn",
                "aio-pika",
                "langgraph",
                "redis",
                "alembic",
                "ops-common",
                "ops-api",
                "ops-outbox-publisher",
                "ops-mcp",
            },
            "backend/knowledge/api/pyproject.toml": {
                "aio-pika",
                "langgraph",
                "redis",
                "alembic",
                "ops-common",
                "ops-api",
                "ops-outbox-publisher",
                "ops-mcp",
                "knowledge-index-worker",
                "db-migrations",
            },
            "backend/knowledge/index-worker/pyproject.toml": {
                "fastapi",
                "uvicorn",
                "langgraph",
                "redis",
                "alembic",
                "ops-common",
                "ops-api",
                "ops-outbox-publisher",
                "ops-mcp",
                "knowledge-api",
                "db-migrations",
            },
            "db/migrations/pyproject.toml": {
                "fastapi",
                "uvicorn",
                "kiwipiepy",
                "pgvector",
                "aio-pika",
                "redis",
                "ops-api",
                "ops-outbox-publisher",
                "ops-mcp",
                "knowledge-common",
                "knowledge-api",
                "knowledge-index-worker",
            },
        }
        forbidden_shared_extras: dict[str, set[str]] = {
            "backend/ops/common/pyproject.toml": {"http", "broker", "pg-pool"},
            "backend/ops/api/pyproject.toml": {"broker"},
            "backend/ops/outbox-publisher/pyproject.toml": {"http", "pg-pool"},
            "backend/knowledge/common/pyproject.toml": {"http", "broker", "pg-pool"},
            "backend/knowledge/api/pyproject.toml": {"broker", "pg-pool"},
            "backend/knowledge/index-worker/pyproject.toml": {"http", "pg-pool"},
            "db/migrations/pyproject.toml": {"http", "broker", "pg-pool"},
        }

        for rel_path, banned in forbidden_deps.items():
            declared, extras_by_pkg = _parse_deps(rel_path)
            leaked = sorted(declared & banned)
            assert leaked == [], f"Forbidden dependencies declared in {rel_path}: {leaked}"
            banned_extras = forbidden_shared_extras.get(rel_path, set())
            leaked_extras = sorted(extras_by_pkg.get("shared", set()) & banned_extras)
            assert leaked_extras == [], f"Forbidden shared extras declared in {rel_path}: {leaked_extras}"
