from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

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
    }
)

FORBIDDEN_RETRIEVAL_MODULES: frozenset[str] = frozenset(
    {
        "sqlalchemy",
        "alembic",
        "langchain_core",
        "langgraph",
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
    }
)

FORBIDDEN_MCP_MODULES: frozenset[str] = frozenset(
    {
        "app.shared",
        "pgvector",
        "langgraph",
        "alembic",
    }
)


class TestApiImportIsolation:
    def test_ops_api_imports_do_not_load_forbidden_ml_or_broker_modules(self) -> None:
        probe_script = (
            "import json, sys\n"
            "import app.ops.server\n"
            "import app.ops.runtime\n"
            "import app.ops.main\n"
            "import app.ops.dependencies\n"
            "import app.ops.errors\n"
            "import app.ops.mcp_client\n"
            "import app.ops.retrieval_client\n"
            "import app.ops.chat.guards\n"
            "import app.ops.chat.service\n"
            "import app.ops.chat.sse_protocol\n"
            "import app.ops.chat.sse\n"
            "import app.ops.agent.state\n"
            "import app.ops.agent.prompts\n"
            "import app.ops.agent.tools\n"
            "import app.ops.agent.memory\n"
            "import app.ops.agent.nodes\n"
            "import app.ops.agent.graph\n"
            "import app.ops.domain.models\n"
            "import app.ops.domain.repository\n"
            "import app.ops.api.v1.chat\n"
            "import app.ops.api.v1.memory\n"
            "import app.ops.api.v1.posts\n"
            "import app.ops.api.v1.policies\n"
            "import app.ops.api.v1.rag\n"
            "import app.ops.api.v1.metrics\n"
            "import app.shared.broker\n"
            "import app.shared.broker.rabbitmq\n"
            "import app.shared.database\n"
            "import app.shared.sqlalchemy\n"
            "import app.shared.errors\n"
            "import app.shared.middleware\n"
            "import app.shared.enums\n"
            "import app.shared.version\n"
            "import app.shared.heartbeat\n"
            "import app.shared.retrieval_contracts\n"
            "import app.shared.events\n"
            "import app.shared.content\n"
            "import app.shared.logging\n"
            "import app.shared.ml_client\n"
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
            "import app.relay.worker\n"
            "import app.relay.main\n"
            "import app.shared.enums\n"
            "import app.shared.version\n"
            "import app.shared.heartbeat\n"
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
            "import app.knowledge.api.main\n"
            "import app.knowledge.api.retriever\n"
            "import app.knowledge.api.sync_status\n"
            "import app.shared.enums\n"
            "import app.shared.version\n"
            "import app.shared.heartbeat\n"
            "import app.shared.retrieval_contracts\n"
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
            "import app.knowledge.config\n"
            "import app.knowledge.chunker\n"
            "import app.knowledge.tokenizer\n"
            "import app.knowledge.models\n"
            "import app.knowledge.worker.indexer\n"
            "import app.knowledge.worker.main\n"
            "import app.shared.enums\n"
            "import app.shared.events\n"
            "import app.shared.ml_client\n"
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
        repo_root = Path(__file__).resolve().parents[2]
        mcp_python = repo_root / "mcp_server" / ".venv" / "bin" / "python"
        assert mcp_python.exists(), f"Expected independent mcp_server venv at {mcp_python}. Run 'make setup' first."
        probe_script = (
            "import json, sys\n"
            "import mcp_server.database\n"
            "import mcp_server.log_config\n"
            "import mcp_server.views\n"
            "import mcp_server.tools.rdb_tools\n"
            "import mcp_server.tools.external_tools\n"
            "import mcp_server.server\n"
            f"forbidden = {sorted(FORBIDDEN_MCP_MODULES)!r}\n"
            "loaded = sorted(m for m in forbidden if m in sys.modules or any(k.startswith(m + '.') for k in sys.modules))\n"
            "print(json.dumps({'loaded': loaded}))\n"
        )
        env = dict(os.environ)
        env["PYTHONPATH"] = str(repo_root)
        result = subprocess.run(
            [str(mcp_python), "-c", probe_script],
            cwd=str(repo_root),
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
