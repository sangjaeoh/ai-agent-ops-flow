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
        "app.ops",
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


def _collect_ast_imports(tree: ast.AST) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend((node.lineno, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.append((node.lineno, node.module))
    return found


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
            "import app.ops.server\n"
            "import app.ops.main\n"
            "import app.ops.core.config\n"
            "import app.ops.core.auth\n"
            "import app.ops.core.errors\n"
            "import app.ops.core.metrics\n"
            "import app.ops.core.outbox\n"
            "import app.ops.core.runtime\n"
            "import app.ops.core.dependencies\n"
            "import app.ops.infra.llm\n"
            "import app.ops.infra.locks\n"
            "import app.ops.infra.mcp_client\n"
            "import app.ops.infra.observability\n"
            "import app.ops.infra.retrieval_client\n"
            "import app.ops.system.schemas\n"
            "import app.ops.system.router\n"
            "import app.ops.posts.models\n"
            "import app.ops.posts.schemas\n"
            "import app.ops.posts.repository\n"
            "import app.ops.posts.service\n"
            "import app.ops.posts.router\n"
            "import app.ops.policies.models\n"
            "import app.ops.policies.schemas\n"
            "import app.ops.policies.repository\n"
            "import app.ops.policies.service\n"
            "import app.ops.policies.router\n"
            "import app.ops.employees.models\n"
            "import app.ops.rag.schemas\n"
            "import app.ops.rag.service\n"
            "import app.ops.rag.router\n"
            "import app.ops.chat.models\n"
            "import app.ops.chat.schemas\n"
            "import app.ops.chat.repository\n"
            "import app.ops.chat.dependencies\n"
            "import app.ops.chat.guards\n"
            "import app.ops.chat.service\n"
            "import app.ops.chat.sse_protocol\n"
            "import app.ops.chat.sse\n"
            "import app.ops.chat.router\n"
            "import app.ops.chat.agent.state\n"
            "import app.ops.chat.agent.prompts\n"
            "import app.ops.chat.agent.tools\n"
            "import app.ops.chat.agent.nodes.streaming\n"
            "import app.ops.chat.agent.nodes.tool_execution\n"
            "import app.ops.chat.agent.nodes.reasoning\n"
            "import app.ops.chat.agent.graph\n"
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
            "import app.shared.db.outbox\n"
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
            "import app.relay.config\n"
            "import app.relay.repository\n"
            "import app.relay.worker\n"
            "import app.relay.main\n"
            "import app.shared.contracts.enums\n"
            "import app.shared.contracts.events\n"
            "import app.shared.runtime.config\n"
            "import app.shared.runtime.heartbeat\n"
            "import app.shared.runtime.logging\n"
            "import app.shared.runtime.version\n"
            "import app.shared.db.outbox\n"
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
            "import app.knowledge.api.schemas\n"
            "import app.knowledge.api.runtime\n"
            "import app.knowledge.api.router\n"
            "import app.knowledge.api.main\n"
            "import app.knowledge.api.retriever\n"
            "import app.knowledge.api.sync_status\n"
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
            "import app.knowledge.worker.indexer\n"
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
        """`app/ops/` 내 도메인·기능 슬라이스끼리 서로 직접 import하지 않음을 AST로 강제한다."""
        violations: list[str] = []
        ops_root = REPO_ROOT / "app" / "ops"
        for slice_name in OPS_SLICE_NAMES:
            slice_dir = ops_root / slice_name
            assert slice_dir.is_dir(), f"Missing expected slice directory: {slice_dir}"
            forbidden_prefixes = tuple(f"app.ops.{other}" for other in OPS_SLICE_NAMES if other != slice_name)
            for py_file in sorted(slice_dir.rglob("*.py")):
                tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
                for node in ast.walk(tree):
                    imported: list[str] = []
                    if isinstance(node, ast.Import):
                        imported = [alias.name for alias in node.names]
                    elif isinstance(node, ast.ImportFrom) and node.module:
                        imported = [node.module]
                    for mod in imported:
                        if any(mod == prefix or mod.startswith(prefix + ".") for prefix in forbidden_prefixes):
                            rel = py_file.relative_to(REPO_ROOT)
                            violations.append(f"{rel}:{node.lineno} imports {mod}")
        assert violations == [], f"Cross-slice imports detected in app/ops: {violations}"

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
            "from app.shared.db.outbox import OpsBase\n"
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
        violations = [
            *_scan_layer_violations(
                (
                    "app/ops/posts/repository.py",
                    "app/ops/policies/repository.py",
                    "app/ops/chat/repository.py",
                    "app/knowledge/worker/repository.py",
                    "app/relay/repository.py",
                ),
                forbidden_prefixes=(
                    "app.ops.core.outbox",
                    "app.shared.contracts.events",
                    "fastapi",
                    "starlette",
                ),
                forbidden_suffixes=(".schemas",),
                forbidden_calls=("begin",),
                label="repository",
            ),
            *_scan_layer_violations(
                (
                    "app/ops/posts/router.py",
                    "app/ops/policies/router.py",
                    "app/ops/rag/router.py",
                    "app/ops/chat/router.py",
                    "app/knowledge/api/router.py",
                ),
                forbidden_prefixes=("sqlalchemy", "app.ops.core.outbox"),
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
