from __future__ import annotations

from ops_common.config import OpsSettings, RelaySettings
from ops_common.models import entities as _entities  # noqa: F401 - OpsBase.metadata 테이블 등록용
from ops_common.models.outbox import DomainOutbox, OpsBase


class TestOpsCommonModelsAndConfig:
    def test_ops_base_registers_exact_nine_tables(self) -> None:
        assert DomainOutbox.__tablename__ == "domain_outbox"
        assert sorted(OpsBase.metadata.tables.keys()) == [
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

    def test_ops_and_relay_default_service_names_and_internal_urls(self) -> None:
        ops = OpsSettings(_env_file=None, app_env="local")
        relay = RelaySettings(_env_file=None, app_env="local")
        assert ops.service_name == "ops-api"
        assert ops.retrieval_service_url == "http://knowledge-api:8002"
        assert ops.mcp_server_url == "http://ops-mcp:8001/mcp"
        assert relay.service_name == "outbox-publisher"
