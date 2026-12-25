from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from ops_api.main import create_app
from ops_common.config import OpsSettings

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT_PATH = REPO_ROOT / "frontend" / "web" / "openapi.json"


def build_openapi_schema() -> dict[str, Any]:
    app = create_app(
        settings=OpsSettings.model_construct(app_env="local"),
        open_db_pool=False,
        open_redis=False,
    )
    return app.openapi()


def serialize_openapi_schema(schema: dict[str, Any]) -> str:
    return json.dumps(schema, sort_keys=True, indent=2, ensure_ascii=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Export deterministic FastAPI OpenAPI schema for the Next.js frontend."
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT_PATH,
        help="Destination path for the OpenAPI JSON file.",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Fail with non-zero exit code if the existing OpenAPI JSON file is missing or out of sync.",
    )
    args = parser.parse_args(argv)

    rendered = serialize_openapi_schema(build_openapi_schema())
    output_path: Path = args.output

    if args.check:
        if not output_path.is_file():
            print(f"OpenAPI schema file not found: {output_path}", file=sys.stderr)
            return 1
        existing = output_path.read_text(encoding="utf-8")
        if existing != rendered:
            print(
                f"OpenAPI schema drift detected in {output_path}. Run 'make gen-openapi' to update.",
                file=sys.stderr,
            )
            return 1
        return 0

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(rendered, encoding="utf-8")
    print(f"Wrote OpenAPI schema to {output_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
