from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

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
        "langgraph",
        "app.ops.api",
        "app.knowledge",
        "app.shared.http",
    }
)

FORBIDDEN_RETRIEVAL_MODULES: frozenset[str] = frozenset(
    {
        "sqlalchemy",
        "alembic",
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

OPS_SLICE_NAMES: tuple[str, ...] = ("chat", "posts", "policies", "employees", "rag", "system")
KNOWLEDGE_SLICE_NAMES: tuple[str, ...] = ("search", "sync", "system")

EXPECTED_REPOSITORY_FILES: tuple[str, ...] = (
    "app/knowledge/api/search/repository.py",
    "app/knowledge/api/sync/repository.py",
    "app/knowledge/worker/repository.py",
    "app/ops/api/chat/repository.py",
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
    "app/ops/api/policies/router.py",
    "app/ops/api/posts/router.py",
    "app/ops/api/rag/router.py",
    "app/ops/api/system/router.py",
)


def _collect_ast_imports(tree: ast.AST) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend((node.lineno, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.append((node.lineno, node.module))
    return found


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
                if any(mod == prefix or mod.startswith(prefix + ".") for prefix in forbidden_prefixes):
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
            has_bad_prefix = any(mod == prefix or mod.startswith(prefix + ".") for prefix in forbidden_prefixes)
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


class TestApiImportIsolation:
    def test_ops_api_imports_do_not_load_forbidden_ml_or_broker_modules(self) -> None:
        probe_script = (
            "import json, sys\n"
            "import app.ops.common.config\n"
            "import app.ops.common.models\n"
            "import app.ops.api.server\n"
            "import app.ops.api.main\n"
            "import app.ops.api.core.auth\n"
            "import app.ops.api.core.errors\n"
            "import app.ops.api.core.metrics\n"
            "import app.ops.api.core.outbox\n"
            "import app.ops.api.core.runtime\n"
            "import app.ops.api.core.dependencies\n"
            "import app.ops.api.infra.llm\n"
            "import app.ops.api.infra.locks\n"
            "import app.ops.api.infra.mcp_client\n"
            "import app.ops.api.infra.observability\n"
            "import app.ops.api.infra.retrieval_client\n"
            "import app.ops.api.system.schemas\n"
            "import app.ops.api.system.router\n"
            "import app.ops.api.posts.models\n"
            "import app.ops.api.posts.schemas\n"
            "import app.ops.api.posts.repository\n"
            "import app.ops.api.posts.service\n"
            "import app.ops.api.posts.router\n"
            "import app.ops.api.policies.models\n"
            "import app.ops.api.policies.schemas\n"
            "import app.ops.api.policies.repository\n"
            "import app.ops.api.policies.service\n"
            "import app.ops.api.policies.router\n"
            "import app.ops.api.employees.models\n"
            "import app.ops.api.rag.schemas\n"
            "import app.ops.api.rag.repository\n"
            "import app.ops.api.rag.service\n"
            "import app.ops.api.rag.router\n"
            "import app.ops.api.chat.models\n"
            "import app.ops.api.chat.schemas\n"
            "import app.ops.api.chat.repository\n"
            "import app.ops.api.chat.dependencies\n"
            "import app.ops.api.chat.guards\n"
            "import app.ops.api.chat.service\n"
            "import app.ops.api.chat.sse_protocol\n"
            "import app.ops.api.chat.sse\n"
            "import app.ops.api.chat.router\n"
            "import app.ops.api.chat.agent.state\n"
            "import app.ops.api.chat.agent.prompts\n"
            "import app.ops.api.chat.agent.tools\n"
            "import app.ops.api.chat.agent.nodes.streaming\n"
            "import app.ops.api.chat.agent.nodes.tool_execution\n"
            "import app.ops.api.chat.agent.nodes.reasoning\n"
            "import app.ops.api.chat.agent.graph\n"
            "import app.shared.contracts.content\n"
            "import app.shared.contracts.enums\n"
            "import app.shared.contracts.events\n"
            "import app.shared.contracts.retrieval\n"
            "import app.shared.runtime.config\n"
            "import app.shared.runtime.heartbeat\n"
            "import app.shared.runtime.logging\n"
            "import app.shared.runtime.version\n"
            "import app.shared.http.errors\n"
            "import app.shared.http.middleware\n"
            "import app.shared.db.pool\n"
            "import app.shared.db.sqlalchemy\n"
            "import app.shared.broker.protocol\n"
            "import app.shared.broker.rabbitmq\n"
            f"forbidden = {sorted(FORBIDDEN_API_MODULES)!r}\n"
            "loaded = sorted(m for m in forbidden if m in sys.modules or any(k.startswith(m + '.') for k in sys.modules))\n"
            "print(json.dumps({'loaded': loaded}))\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", probe_script],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"Subprocess failed:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
        payload = json.loads(result.stdout.strip().splitlines()[-1])
        assert payload["loaded"] == [], f"Forbidden modules loaded in api process: {payload['loaded']}"

    def test_outbox_relay_imports_do_not_load_forbidden_modules(self) -> None:
        probe_script = (
            "import json, sys\n"
            "import app.ops.common.config\n"
            "import app.ops.common.models\n"
            "import app.ops.worker.repository\n"
            "import app.ops.worker.service\n"
            "import app.ops.worker.main\n"
            "import app.shared.contracts.enums\n"
            "import app.shared.contracts.events\n"
            "import app.shared.runtime.config\n"
            "import app.shared.runtime.heartbeat\n"
            "import app.shared.runtime.logging\n"
            "import app.shared.runtime.version\n"
            "import app.shared.db.sqlalchemy\n"
            "import app.shared.broker.protocol\n"
            "import app.shared.broker.rabbitmq\n"
            f"forbidden = {sorted(FORBIDDEN_RELAY_MODULES)!r}\n"
            "loaded = sorted(m for m in forbidden if m in sys.modules or any(k.startswith(m + '.') for k in sys.modules))\n"
            "print(json.dumps({'loaded': loaded}))\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", probe_script],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"Subprocess failed:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
        payload = json.loads(result.stdout.strip().splitlines()[-1])
        assert payload["loaded"] == [], f"Forbidden modules loaded in outbox-relay process: {payload['loaded']}"

    def test_retrieval_service_imports_do_not_load_sqlalchemy_or_alembic(self) -> None:
        probe_script = (
            "import json, sys\n"
            "import app.knowledge.common.config\n"
            "import app.knowledge.common.ml_client\n"
            "import app.knowledge.common.tokenizer\n"
            "import app.knowledge.api.core.auth\n"
            "import app.knowledge.api.core.dependencies\n"
            "import app.knowledge.api.core.errors\n"
            "import app.knowledge.api.core.runtime\n"
            "import app.knowledge.api.system.schemas\n"
            "import app.knowledge.api.system.router\n"
            "import app.knowledge.api.search.repository\n"
            "import app.knowledge.api.search.service\n"
            "import app.knowledge.api.search.router\n"
            "import app.knowledge.api.sync.repository\n"
            "import app.knowledge.api.sync.service\n"
            "import app.knowledge.api.sync.router\n"
            "import app.knowledge.api.main\n"
            "import app.shared.contracts.enums\n"
            "import app.shared.contracts.retrieval\n"
            "import app.shared.runtime.config\n"
            "import app.shared.runtime.heartbeat\n"
            "import app.shared.runtime.logging\n"
            "import app.shared.runtime.version\n"
            "import app.shared.http.errors\n"
            "import app.shared.http.middleware\n"
            "import app.shared.db.pool\n"
            f"forbidden = {sorted(FORBIDDEN_RETRIEVAL_MODULES)!r}\n"
            "loaded = sorted(m for m in forbidden if m in sys.modules or any(k.startswith(m + '.') for k in sys.modules))\n"
            "print(json.dumps({'loaded': loaded}))\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", probe_script],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"Subprocess failed:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
        payload = json.loads(result.stdout.strip().splitlines()[-1])
        assert payload["loaded"] == [], f"Forbidden modules loaded in retrieval-service process: {payload['loaded']}"

    def test_rag_worker_imports_do_not_load_forbidden_modules(self) -> None:
        probe_script = (
            "import json, sys\n"
            "import app.knowledge.common.config\n"
            "import app.knowledge.common.ml_client\n"
            "import app.knowledge.common.tokenizer\n"
            "import app.knowledge.worker.chunker\n"
            "import app.knowledge.worker.models\n"
            "import app.knowledge.worker.repository\n"
            "import app.knowledge.worker.service\n"
            "import app.knowledge.worker.main\n"
            "import app.shared.contracts.content\n"
            "import app.shared.contracts.enums\n"
            "import app.shared.contracts.events\n"
            "import app.shared.runtime.config\n"
            "import app.shared.runtime.heartbeat\n"
            "import app.shared.runtime.logging\n"
            "import app.shared.runtime.version\n"
            "import app.shared.db.sqlalchemy\n"
            "import app.shared.broker.protocol\n"
            "import app.shared.broker.rabbitmq\n"
            f"forbidden = {sorted(FORBIDDEN_RAG_WORKER_MODULES)!r}\n"
            "loaded = sorted(m for m in forbidden if m in sys.modules or any(k.startswith(m + '.') for k in sys.modules))\n"
            "print(json.dumps({'loaded': loaded}))\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", probe_script],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"Subprocess failed:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
        payload = json.loads(result.stdout.strip().splitlines()[-1])
        assert payload["loaded"] == [], f"Forbidden modules loaded in rag-worker process: {payload['loaded']}"

    def test_mcp_server_isolated_venv_imports_do_not_load_forbidden_modules(self) -> None:
        mcp_python = REPO_ROOT / "mcp_server" / ".venv" / "bin" / "python"
        assert mcp_python.exists(), f"Expected independent mcp_server venv at {mcp_python}. Run 'make setup' first."
        probe_script = (
            "import json, sys\n"
            "import mcp_server.core.config\n"
            "import mcp_server.core.database\n"
            "import mcp_server.core.logging\n"
            "import mcp_server.core.runtime\n"
            "import mcp_server.core.views\n"
            "import mcp_server.tools.rdb\n"
            "import mcp_server.tools.external\n"
            "import mcp_server.tools.registry\n"
            "import mcp_server.server\n"
            f"forbidden = {sorted(FORBIDDEN_MCP_MODULES)!r}\n"
            "loaded = sorted(m for m in forbidden if m in sys.modules or any(k.startswith(m + '.') for k in sys.modules))\n"
            "print(json.dumps({'loaded': loaded}))\n"
        )
        env = dict(os.environ)
        env["PYTHONPATH"] = str(REPO_ROOT)
        result = subprocess.run(
            [str(mcp_python), "-c", probe_script],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"Subprocess failed:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
        payload = json.loads(result.stdout.strip().splitlines()[-1])
        assert payload["loaded"] == [], f"Forbidden modules loaded in mcp-server process: {payload['loaded']}"

    def test_tests_conftest_does_not_eagerly_load_forbidden_modules(self) -> None:
        probe_script = (
            "import json, sys\n"
            "import tests.conftest\n"
            f"forbidden = {sorted(FORBIDDEN_API_MODULES)!r}\n"
            "loaded = sorted(m for m in forbidden if m in sys.modules or any(k.startswith(m + '.') for k in sys.modules))\n"
            "print(json.dumps({'loaded': loaded}))\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", probe_script],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"Subprocess failed:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
        payload = json.loads(result.stdout.strip().splitlines()[-1])
        assert payload["loaded"] == [], f"Forbidden modules loaded via tests.conftest: {payload['loaded']}"

    def test_ops_domain_slices_do_not_cross_import(self) -> None:
        """`app/ops/api/` 내 도메인·기능 슬라이스끼리 서로 직접 import하지 않음을 AST로 강제한다."""
        violations = _scan_cross_slice_violations("app/ops/api", OPS_SLICE_NAMES)
        assert violations == [], f"Cross-slice imports detected in app/ops/api: {violations}"

    def test_knowledge_domain_slices_do_not_cross_import(self) -> None:
        """`app/knowledge/api/` 내 도메인·기능 슬라이스끼리 서로 직접 import하지 않음을 AST로 강제한다."""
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
            "ops.domain_outbox",
            "ops.employees",
            "ops.policy_docs",
        ]
        assert payload["registered_by_env"] == expected
        assert payload["all_ops_tables"] == expected

    def test_layering_srp_boundaries(self) -> None:
        """전 프로젝트 repository / router / mcp registry의 SOLID SRP 계층 경계를 AST로 강제한다."""
        discovered_repos = tuple(
            sorted(p.relative_to(REPO_ROOT).as_posix() for p in (REPO_ROOT / "app").rglob("repository.py"))
        )
        discovered_routers = tuple(
            sorted(p.relative_to(REPO_ROOT).as_posix() for p in (REPO_ROOT / "app").rglob("router.py"))
        )
        assert discovered_repos == EXPECTED_REPOSITORY_FILES
        assert discovered_routers == EXPECTED_ROUTER_FILES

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
                forbidden_calls=("begin",),
                label="repository",
            ),
            *_scan_layer_violations(
                discovered_routers,
                forbidden_prefixes=("sqlalchemy", "psycopg", "psycopg_pool", "app.ops.api.core.outbox"),
                forbidden_suffixes=(".repository",),
                forbidden_calls=("begin",),
                label="router",
            ),
            *_scan_layer_violations(
                ("mcp_server/tools/registry.py",),
                forbidden_prefixes=("starlette",),
                forbidden_calls=("custom_route",),
                label="mcp_registry",
            ),
        ]
        assert violations == [], f"SRP layering boundary violations detected: {violations}"

    def test_symmetric_layout_invariants_zero_byte_inits_and_no_legacy_paths(self) -> None:
        """구 경로 완전 제거 및 app/·mcp_server/ 모든 __init__.py 0바이트 규칙을 검증한다."""
        legacy_paths = (
            "app/relay",
            "app/shared/db/outbox.py",
            "app/knowledge/api/retriever.py",
            "app/knowledge/api/router.py",
            "app/knowledge/api/runtime.py",
            "app/knowledge/api/schemas.py",
            "app/knowledge/api/sync_status.py",
            "app/knowledge/worker/indexer.py",
        )
        existing_legacy = [rel for rel in legacy_paths if (REPO_ROOT / rel).exists()]
        assert existing_legacy == [], f"Legacy paths still exist: {existing_legacy}"

        non_empty_inits: list[str] = []
        for root_name in ("app", "mcp_server"):
            for init_file in sorted((REPO_ROOT / root_name).rglob("__init__.py")):
                if ".venv" in init_file.parts:
                    continue
                if init_file.stat().st_size != 0:
                    non_empty_inits.append(f"{init_file.relative_to(REPO_ROOT)} ({init_file.stat().st_size} bytes)")
        assert non_empty_inits == [], f"Non-empty __init__.py files found: {non_empty_inits}"
