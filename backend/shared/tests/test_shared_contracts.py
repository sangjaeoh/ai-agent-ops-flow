from __future__ import annotations

import pytest

from shared.contracts.content import compute_content_hash, normalize_content
from shared.contracts.ids import new_uuidv7
from shared.db.sqlalchemy import to_sqlalchemy_psycopg_dsn
from shared.http.schemas import compute_page_meta
from shared.runtime.version import APP_VERSION, APP_VERSION_SHORT


class TestSharedKernelUtilities:
    def test_uuidv7_is_monotonic_and_version_7(self) -> None:
        generated = [new_uuidv7() for _ in range(32)]
        assert all(u.version == 7 for u in generated)
        assert generated == sorted(generated)
        assert len(set(generated)) == len(generated)

    def test_to_sqlalchemy_psycopg_dsn_normalizes_and_rejects_invalid_schemes(self) -> None:
        assert (
            to_sqlalchemy_psycopg_dsn("postgresql://u:p@db:5432/ops_flow")
            == "postgresql+psycopg://u:p@db:5432/ops_flow"
        )
        assert (
            to_sqlalchemy_psycopg_dsn("postgres://u:p@db:5432/ops_flow") == "postgresql+psycopg://u:p@db:5432/ops_flow"
        )
        assert (
            to_sqlalchemy_psycopg_dsn("postgresql+psycopg://u:p@db:5432/ops_flow")
            == "postgresql+psycopg://u:p@db:5432/ops_flow"
        )
        for bad in ("", "   ", "mysql://u:p@db:3306/ops_flow"):
            with pytest.raises(ValueError):
                to_sqlalchemy_psycopg_dsn(bad)

    def test_content_hash_version_and_page_meta(self) -> None:
        assert normalize_content("  a\r\nb \n ") == "a\nb"
        assert compute_content_hash("a\r\nb") == compute_content_hash("a\nb")
        assert APP_VERSION_SHORT.startswith("v")
        assert APP_VERSION.startswith(APP_VERSION_SHORT.removeprefix("v"))
        assert compute_page_meta(page=1, size=10, total_items=0) == (0, False, False)
        assert compute_page_meta(page=2, size=10, total_items=25) == (3, True, True)
