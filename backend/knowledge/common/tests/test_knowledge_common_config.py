from __future__ import annotations

from knowledge_common.config import KnowledgeWorkerSettings, RetrievalSettings
from knowledge_common.models import KnowledgeBase
from knowledge_common.tokenizer import build_tsquery, extract_tokens


class TestKnowledgeCommonPackage:
    def test_default_service_names_and_metadata_tables(self) -> None:
        assert RetrievalSettings(_env_file=None, app_env="local").service_name == "knowledge-api"
        assert KnowledgeWorkerSettings(_env_file=None, app_env="local").service_name == "index-worker"
        assert sorted(KnowledgeBase.metadata.tables.keys()) == [
            "knowledge.rag_chunks",
            "knowledge.source_documents",
        ]

    def test_tokenizer_handles_blank_and_clause_inputs(self) -> None:
        assert extract_tokens("   ") == []
        assert build_tsquery("   ") == ""
        tokens = extract_tokens("POL-LEAVE 제3조 1항 연차 이월")
        assert "POL-LEAVE" in tokens
        assert "제3조" in tokens
        assert build_tsquery("POL-LEAVE 연차") != ""
