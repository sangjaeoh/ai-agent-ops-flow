from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

_NON_SLICE_DIRS: frozenset[str] = frozenset({"core", "domain", "infra", "__pycache__"})


def _discover_slice_names(api_root_rel: str) -> tuple[str, ...]:
    api_root = REPO_ROOT / api_root_rel
    return tuple(
        sorted(
            entry.name
            for entry in api_root.iterdir()
            if entry.is_dir() and not entry.name.startswith(".") and entry.name not in _NON_SLICE_DIRS
        )
    )


def _discover_package_modules(*rel_roots: str) -> tuple[str, ...]:
    modules: list[str] = []
    for rel_root in rel_roots:
        root_dir = REPO_ROOT / rel_root
        for py_file in sorted(root_dir.rglob("*.py")):
            if ".venv" in py_file.parts or "__pycache__" in py_file.parts or py_file.name == "__init__.py":
                continue
            modules.append(".".join(py_file.relative_to(REPO_ROOT).with_suffix("").parts))
    return tuple(modules)


FORBIDDEN_API_MODULES: frozenset[str] = frozenset(
    {
        "kiwipiepy",
        "aio_pika",
        "sentence_transformers",
        "optimum",
        "onnxruntime",
        "torch",
        "alembic",
        "pgvector",
        "app.ops.worker",
        "app.knowledge",
    }
)

FORBIDDEN_RELAY_MODULES: frozenset[str] = frozenset(
    {
        "pgvector",
        "kiwipiepy",
        "alembic",
        "fastapi",
        "httpx",
        "langgraph",
        "app.ops.api",
        "app.knowledge",
        "app.shared.http",
    }
)

FORBIDDEN_RETRIEVAL_MODULES: frozenset[str] = frozenset(
    {
        "alembic",
        "psycopg_pool",
        "langchain_core",
        "langgraph",
        "app.ops",
        "app.knowledge.worker",
    }
)

FORBIDDEN_RAG_WORKER_MODULES: frozenset[str] = frozenset(
    {
        "fastapi",
        "langgraph",
        "langchain_core",
        "alembic",
        "torch",
        "optimum",
        "onnxruntime",
        "app.ops",
        "app.knowledge.api",
        "app.shared.http",
    }
)

FORBIDDEN_MCP_MODULES: frozenset[str] = frozenset(
    {
        "app.shared",
        "app.ops",
        "app.knowledge",
        "pgvector",
        "langgraph",
        "alembic",
    }
)

FORBIDDEN_CONFTEST_MODULES: frozenset[str] = FORBIDDEN_API_MODULES | frozenset(
    {
        "app",
        "migrations",
        "mcp_server",
        "langgraph",
        "langchain_core",
        "sqlalchemy",
    }
)

_API_ERROR_ALLOWED_FILES: frozenset[str] = frozenset(
    {
        "app/ops/api/chat/service.py",
        "app/ops/api/chat/guards.py",
    }
)
_API_ERROR_ALLOWED_PREFIXES: tuple[str, ...] = (
    "app/ops/api/core/",
    "app/knowledge/api/core/",
)
_GRANT_SELECT_RE = re.compile(
    r"\bGRANT\s+SELECT\s+ON\s+(?P<targets>.+?)\s+TO\s+(?P<grantees>.+?)\s*$",
    flags=re.IGNORECASE | re.DOTALL,
)

EXPECTED_OPS_SLICE_NAMES: tuple[str, ...] = ("chat", "directory", "policies", "posts", "rag", "system")
EXPECTED_KNOWLEDGE_SLICE_NAMES: tuple[str, ...] = ("search", "sync", "system")

OPS_SLICE_NAMES: tuple[str, ...] = _discover_slice_names("app/ops/api")
KNOWLEDGE_SLICE_NAMES: tuple[str, ...] = _discover_slice_names("app/knowledge/api")

_API_SHARED_ALLOWLIST: tuple[str, ...] = (
    "app.shared.contracts.content",
    "app.shared.contracts.enums",
    "app.shared.contracts.events",
    "app.shared.contracts.ids",
    "app.shared.contracts.retrieval",
    "app.shared.runtime.config",
    "app.shared.runtime.heartbeat",
    "app.shared.runtime.logging",
    "app.shared.runtime.version",
    "app.shared.http.errors",
    "app.shared.http.middleware",
    "app.shared.http.schemas",
    "app.shared.db.pool",
    "app.shared.db.sqlalchemy",
    "app.shared.broker.protocol",
    "app.shared.broker.rabbitmq",
)

_RELAY_SHARED_ALLOWLIST: tuple[str, ...] = (
    "app.shared.contracts.enums",
    "app.shared.contracts.events",
    "app.shared.contracts.ids",
    "app.shared.runtime.config",
    "app.shared.runtime.heartbeat",
    "app.shared.runtime.logging",
    "app.shared.runtime.version",
    "app.shared.db.sqlalchemy",
    "app.shared.broker.protocol",
    "app.shared.broker.rabbitmq",
)

_RETRIEVAL_SHARED_ALLOWLIST: tuple[str, ...] = (
    "app.shared.contracts.enums",
    "app.shared.contracts.ids",
    "app.shared.contracts.retrieval",
    "app.shared.runtime.config",
    "app.shared.runtime.heartbeat",
    "app.shared.runtime.logging",
    "app.shared.runtime.version",
    "app.shared.http.errors",
    "app.shared.http.middleware",
    "app.shared.http.schemas",
    "app.shared.db.sqlalchemy",
)

_RAG_WORKER_SHARED_ALLOWLIST: tuple[str, ...] = (
    "app.shared.contracts.content",
    "app.shared.contracts.enums",
    "app.shared.contracts.events",
    "app.shared.contracts.ids",
    "app.shared.runtime.config",
    "app.shared.runtime.heartbeat",
    "app.shared.runtime.logging",
    "app.shared.runtime.version",
    "app.shared.db.sqlalchemy",
    "app.shared.broker.protocol",
    "app.shared.broker.rabbitmq",
)

EXPECTED_REPOSITORY_FILES: tuple[str, ...] = (
    "app/knowledge/api/search/repository.py",
    "app/knowledge/api/sync/repository.py",
    "app/knowledge/worker/repository.py",
    "app/ops/api/chat/repository.py",
    "app/ops/api/directory/repository.py",
    "app/ops/api/policies/repository.py",
    "app/ops/api/posts/repository.py",
    "app/ops/api/rag/repository.py",
    "app/ops/worker/repository.py",
)

EXPECTED_ROUTER_FILES: tuple[str, ...] = (
    "app/knowledge/api/search/router.py",
    "app/knowledge/api/sync/router.py",
    "app/knowledge/api/system/router.py",
    "app/ops/api/chat/router.py",
    "app/ops/api/directory/router.py",
    "app/ops/api/policies/router.py",
    "app/ops/api/posts/router.py",
    "app/ops/api/rag/router.py",
    "app/ops/api/system/router.py",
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
    if python_exe is not None:
        env["PYTHONPATH"] = str(REPO_ROOT)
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


def _scan_cross_slice_violations(api_root_rel: str, slice_names: tuple[str, ...]) -> list[str]:
    violations: list[str] = []
    api_root = REPO_ROOT / api_root_rel
    module_prefix = api_root_rel.replace("/", ".")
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
        allow_fastapi = rel_path == "app/ops/api/chat/service.py"
        for lineno, mod, names in _collect_ast_import_details(tree):
            if not allow_fastapi and _matches_prefix(mod, ("fastapi",)):
                violations.append(f"{rel_path}:{lineno} forbidden service import {mod}")
            if _matches_prefix(mod, ("starlette", "mcp_server")):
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
        p for p in _discover_non_init_files("app/ops/api/core") if p != "app/ops/api/core/runtime.py"
    )
    assert ops_core_files
    ops_forbidden = (*(f"app.ops.api.{name}" for name in OPS_SLICE_NAMES), "app.ops.api.infra")
    for rel_path in ops_core_files:
        tree = ast.parse((REPO_ROOT / rel_path).read_text(encoding="utf-8"), filename=rel_path)
        for lineno, mod, names in _collect_ast_import_details(tree):
            if rel_path == "app/ops/api/core/errors.py" and mod == "app.ops.api.infra.locks":
                if names != ("ThreadLockUnavailableError",):
                    violations.append(f"{rel_path}:{lineno} unexpected infra import names {names}")
                continue
            if _matches_prefix(mod, ops_forbidden):
                violations.append(f"{rel_path}:{lineno} forbidden core import {mod}")

    knowledge_core_files = tuple(
        p for p in _discover_non_init_files("app/knowledge/api/core") if p != "app/knowledge/api/core/runtime.py"
    )
    assert knowledge_core_files
    knowledge_forbidden = (*(f"app.knowledge.api.{name}" for name in KNOWLEDGE_SLICE_NAMES), "app.knowledge.api.infra")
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
        *_discover_non_init_files("app/ops/api"),
        *_discover_non_init_files("app/knowledge/api"),
        *_discover_non_init_files("app/ops/worker"),
        *_discover_non_init_files("app/knowledge/worker"),
    )
    for rel_path in domain_files:
        if _is_api_error_allowed(rel_path):
            continue
        tree = ast.parse((REPO_ROOT / rel_path).read_text(encoding="utf-8"), filename=rel_path)
        for lineno, mod, names in _collect_ast_import_details(tree):
            if mod == "app.shared.http.errors" or "ApiError" in names:
                violations.append(f"{rel_path}:{lineno} forbidden ApiError import from {mod}")

    for rel_path in _discover_non_init_files("app"):
        if rel_path == "app/shared/http/errors.py":
            continue
        tree = ast.parse((REPO_ROOT / rel_path).read_text(encoding="utf-8"), filename=rel_path)
        for lineno, mod, names in _collect_ast_import_details(tree):
            if "HTTPException" in names or mod.endswith(".HTTPException"):
                violations.append(f"{rel_path}:{lineno} forbidden HTTPException import from {mod}")
    return violations


def _scan_migrations_and_scripts_violations() -> list[str]:
    migration_files = tuple(
        p for p in _discover_non_init_files("migrations") if not p.startswith("migrations/versions/")
    )
    assert migration_files
    runtime_files = (
        *_discover_non_init_files("app"),
        *_discover_non_init_files("mcp_server"),
        *migration_files,
    )
    return [
        *_scan_layer_violations(
            migration_files,
            forbidden_prefixes=(
                "app.knowledge",
                "app.ops.worker",
                "app.ops.api.core",
                "app.ops.api.infra",
                "fastapi",
                "aio_pika",
                "mcp_server",
                "scripts",
                "tests",
            ),
            forbidden_suffixes=(".router", ".service", ".repository"),
            label="migrations",
        ),
        *_scan_layer_violations(
            runtime_files,
            forbidden_prefixes=("scripts", "tests"),
            label="runtime_no_scripts_or_tests",
        ),
    ]


def _extract_mcp_view_names_ast() -> set[str]:
    tree = ast.parse((REPO_ROOT / "mcp_server/core/views.py").read_text(encoding="utf-8"))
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
    sql_node = _extract_module_constant_ast("migrations/runner.py", "POST_MIGRATION_GRANTS_SQL")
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
    expr = _extract_module_constant_ast("migrations/env.py", "EXCLUDED_OPS_TABLES")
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


class TestApiImportIsolation:
    def test_ops_api_imports_do_not_load_forbidden_ml_or_broker_modules(self) -> None:
        modules = _discover_package_modules("app/ops/api", "app/ops/common") + _API_SHARED_ALLOWLIST
        _run_import_probe(modules, FORBIDDEN_API_MODULES, label="api")

    def test_outbox_relay_imports_do_not_load_forbidden_modules(self) -> None:
        modules = _discover_package_modules("app/ops/worker", "app/ops/common") + _RELAY_SHARED_ALLOWLIST
        _run_import_probe(modules, FORBIDDEN_RELAY_MODULES, label="outbox-relay")

    def test_retrieval_service_imports_do_not_load_forbidden_modules(self) -> None:
        modules = _discover_package_modules("app/knowledge/api", "app/knowledge/common") + _RETRIEVAL_SHARED_ALLOWLIST
        _run_import_probe(modules, FORBIDDEN_RETRIEVAL_MODULES, label="retrieval-service")

    def test_rag_worker_imports_do_not_load_forbidden_modules(self) -> None:
        modules = (
            _discover_package_modules("app/knowledge/worker", "app/knowledge/common") + _RAG_WORKER_SHARED_ALLOWLIST
        )
        _run_import_probe(modules, FORBIDDEN_RAG_WORKER_MODULES, label="rag-worker")

    def test_mcp_server_isolated_venv_imports_do_not_load_forbidden_modules(self) -> None:
        mcp_python = REPO_ROOT / "mcp_server" / ".venv" / "bin" / "python"
        assert mcp_python.exists(), f"Expected independent mcp_server venv at {mcp_python}. Run 'make setup' first."
        modules = _discover_package_modules("mcp_server")
        _run_import_probe(modules, FORBIDDEN_MCP_MODULES, label="mcp-server", python_exe=mcp_python)

    def test_tests_conftest_does_not_eagerly_load_forbidden_modules(self) -> None:
        _run_import_probe(("tests.conftest",), FORBIDDEN_CONFTEST_MODULES, label="tests.conftest")

    def test_ops_domain_slices_do_not_cross_import(self) -> None:
        """`app/ops/api/` 내 도메인·기능 슬라이스끼리 서로 직접 import하지 않음을 AST로 강제한다."""
        assert OPS_SLICE_NAMES == EXPECTED_OPS_SLICE_NAMES
        violations = _scan_cross_slice_violations("app/ops/api", OPS_SLICE_NAMES)
        assert violations == [], f"Cross-slice imports detected in app/ops/api: {violations}"

    def test_knowledge_domain_slices_do_not_cross_import(self) -> None:
        """`app/knowledge/api/` 내 도메인·기능 슬라이스끼리 서로 직접 import하지 않음을 AST로 강제한다."""
        assert KNOWLEDGE_SLICE_NAMES == EXPECTED_KNOWLEDGE_SLICE_NAMES
        violations = _scan_cross_slice_violations("app/knowledge/api", KNOWLEDGE_SLICE_NAMES)
        assert violations == [], f"Cross-slice imports detected in app/knowledge/api: {violations}"

    def test_alembic_env_registers_all_ops_orm_models(self) -> None:
        """`migrations/env.py`가 모든 `OpsBase` ORM 모델을 빠짐없이 등록하는지 서브프로세스로 검증한다."""
        probe_script = (
            "import ast, importlib, json\n"
            "from pathlib import Path\n"
            "env_tree = ast.parse(Path('migrations/env.py').read_text(encoding='utf-8'))\n"
            "env_imports = set()\n"
            "for node in ast.walk(env_tree):\n"
            "    if isinstance(node, ast.Import):\n"
            "        for alias in node.names:\n"
            "            env_imports.add(alias.name)\n"
            "    elif isinstance(node, ast.ImportFrom) and node.module:\n"
            "        env_imports.add(node.module)\n"
            "for mod in sorted(m for m in env_imports if m.startswith('app.')):\n"
            "    importlib.import_module(mod)\n"
            "from app.ops.common.models import OpsBase\n"
            "registered_by_env = sorted(OpsBase.metadata.tables.keys())\n"
            "for p in sorted(Path('app/ops').rglob('models.py')):\n"
            "    mod_name = '.'.join(p.with_suffix('').parts)\n"
            "    importlib.import_module(mod_name)\n"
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
        discovered_repos = tuple(
            sorted(p.relative_to(REPO_ROOT).as_posix() for p in (REPO_ROOT / "app").rglob("repository.py"))
        )
        discovered_routers = tuple(
            sorted(p.relative_to(REPO_ROOT).as_posix() for p in (REPO_ROOT / "app").rglob("router.py"))
        )
        discovered_services = tuple(
            sorted(p.relative_to(REPO_ROOT).as_posix() for p in (REPO_ROOT / "app").rglob("service.py"))
        )
        discovered_schemas = tuple(
            sorted(p.relative_to(REPO_ROOT).as_posix() for p in (REPO_ROOT / "app").rglob("schemas.py"))
        )
        discovered_models = tuple(
            sorted(p.relative_to(REPO_ROOT).as_posix() for p in (REPO_ROOT / "app").rglob("models.py"))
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
                    "app.ops.api.core.outbox",
                    "app.shared.contracts.events",
                    "fastapi",
                    "starlette",
                ),
                forbidden_suffixes=(".schemas",),
                forbidden_calls=("begin", "commit", "rollback"),
                label="repository",
            ),
            *_scan_layer_violations(
                discovered_routers,
                forbidden_prefixes=("sqlalchemy", "psycopg", "psycopg_pool", "app.ops.api.core.outbox"),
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
                _discover_non_init_files("app/shared"),
                forbidden_prefixes=("app.ops", "app.knowledge", "mcp_server"),
                label="shared",
            ),
            *_scan_layer_violations(
                _discover_non_init_files("app/ops/common"),
                forbidden_prefixes=("app.ops.api", "app.ops.worker", "fastapi", "langgraph", "aio_pika"),
                label="ops_common",
            ),
            *_scan_layer_violations(
                _discover_non_init_files("app/knowledge/common"),
                forbidden_prefixes=(
                    "app.knowledge.api",
                    "app.knowledge.worker",
                    "fastapi",
                    "langgraph",
                    "aio_pika",
                ),
                label="knowledge_common",
            ),
            *_scan_layer_violations(
                tuple(
                    p for p in _discover_non_init_files("app/knowledge/common") if p != "app/knowledge/common/models.py"
                ),
                forbidden_prefixes=("sqlalchemy",),
                label="knowledge_common_non_models",
            ),
            *_scan_layer_violations(
                _discover_non_init_files("app/ops/api/domain"),
                forbidden_prefixes=(
                    "app.ops.api.core",
                    "app.ops.api.infra",
                    *(f"app.ops.api.{name}" for name in OPS_SLICE_NAMES),
                    "app.ops.worker",
                    "app.knowledge",
                    "fastapi",
                    "starlette",
                    "pydantic",
                    "aio_pika",
                ),
                label="ops_domain_leaf",
            ),
            *_scan_core_boundary_violations(),
            *_scan_api_error_boundary_violations(),
            *_scan_migrations_and_scripts_violations(),
            *_scan_layer_violations(
                ("mcp_server/tools/registry.py",),
                forbidden_prefixes=("starlette",),
                forbidden_calls=("custom_route",),
                label="mcp_registry",
            ),
            *_scan_layer_violations(
                ("mcp_server/tools/rdb.py", "mcp_server/tools/external.py"),
                forbidden_prefixes=("fastmcp", "starlette"),
                label="mcp_tools_impl",
            ),
        ]
        assert violations == [], f"SRP layering boundary violations detected: {violations}"

    def test_symmetric_layout_invariants_zero_byte_inits_and_no_legacy_paths(self) -> None:
        """구 경로 완전 제거 및 app/·mcp_server/·migrations/·scripts/ 모든 __init__.py 0바이트 규칙을 검증한다."""
        legacy_paths = (
            "app/relay",
            "app/ops/api/employees",
            "migrations/versions/0002_add_chat_threads.py",
            "app/shared/db/outbox.py",
            "app/knowledge/api/retriever.py",
            "app/knowledge/api/router.py",
            "app/knowledge/api/runtime.py",
            "app/knowledge/api/schemas.py",
            "app/knowledge/api/sync_status.py",
            "app/knowledge/worker/indexer.py",
            "app/knowledge/worker/models.py",
        )
        existing_legacy = [rel for rel in legacy_paths if (REPO_ROOT / rel).exists()]
        assert existing_legacy == [], f"Legacy paths still exist: {existing_legacy}"

        non_empty_inits: list[str] = []
        for root_name in ("app", "mcp_server", "migrations", "scripts"):
            for init_file in sorted((REPO_ROOT / root_name).rglob("__init__.py")):
                if ".venv" in init_file.parts:
                    continue
                if init_file.stat().st_size != 0:
                    non_empty_inits.append(f"{init_file.relative_to(REPO_ROOT)} ({init_file.stat().st_size} bytes)")
        assert non_empty_inits == [], f"Non-empty __init__.py files found: {non_empty_inits}"

    def test_mcp_views_grants_and_alembic_exclusions_are_in_sync(self) -> None:
        """`mcp_server/core/views.py`, `migrations/runner.py` GRANT, `migrations/env.py` 제외 목록의 VIEW 정합을 AST로 검증한다."""
        defined_views = _extract_mcp_view_names_ast()
        granted_views, non_view_grants = _extract_mcp_granted_views_ast()
        excluded_views = _extract_env_excluded_views_ast()

        assert defined_views, "Expected ops.v_* views in mcp_server/core/views.py"
        assert all(name.startswith("v_") for name in defined_views), f"Non-view table in views.py: {defined_views}"
        assert non_view_grants == [], f"mcp_readonly granted SELECT on non-view objects: {non_view_grants}"
        assert defined_views == granted_views == excluded_views, (
            f"MCP view drift detected: views.py={sorted(defined_views)}, "
            f"runner.py={sorted(granted_views)}, env.py={sorted(excluded_views)}"
        )
