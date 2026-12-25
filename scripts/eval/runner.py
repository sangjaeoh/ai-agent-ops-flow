from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from typing import Any

from app.shared.runtime.version import APP_VERSION_SHORT
from scripts.eval.config import (
    DEFAULT_GOLDEN_SET_PATH,
    DEFAULT_SEED_POSTS_PATH,
    _BenchmarkEnvSettings,
    load_golden_set,
    load_post_alias_maps,
    resolve_retrieval_url,
    validate_golden_set_aliases,
)
from scripts.eval.report import format_report_text
from scripts.eval.retrieval import run_retrieval_benchmark


async def run_retrieval_benchmarks(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    env_settings = _BenchmarkEnvSettings()
    retrieval_url = resolve_retrieval_url(
        env_settings,
        retrieval_url_override=args.retrieval_url,
    )
    seed_posts_path = Path(getattr(args, "seed_posts", DEFAULT_SEED_POSTS_PATH))
    golden_queries = load_golden_set(Path(args.golden_set))
    alias_to_uuid, uuid_to_alias, uuid_to_title = load_post_alias_maps(seed_posts_path)
    validate_golden_set_aliases(golden_queries, alias_to_uuid)

    ret_res = await run_retrieval_benchmark(
        retrieval_url=retrieval_url,
        internal_api_token=env_settings.internal_api_token,
        golden_queries=golden_queries,
        top_k=args.top_k,
        alias_to_uuid=alias_to_uuid,
        uuid_to_alias=uuid_to_alias,
        uuid_to_title=uuid_to_title,
    )
    overall_pass = bool(ret_res["gates"]["pass"])
    report: dict[str, Any] = {
        "config": {
            "retrieval_url": retrieval_url,
            "golden_set": str(args.golden_set),
            "seed_posts": str(seed_posts_path),
            "top_k": args.top_k,
        },
        "retrieval": ret_res,
        "overall_pass": overall_pass,
    }
    return (0 if overall_pass else 1), report


def main() -> None:
    parser = argparse.ArgumentParser(
        description=f"Run Hybrid RAG retrieval benchmark for ai-agent-ops-flow {APP_VERSION_SHORT}."
    )
    parser.add_argument(
        "--golden-set",
        default=str(DEFAULT_GOLDEN_SET_PATH),
        help="Path to 5-bucket 20-query eval_golden_set.json.",
    )
    parser.add_argument(
        "--seed-posts",
        default=str(DEFAULT_SEED_POSTS_PATH),
        help="Path to data/seed/posts.json for eval_alias <-> UUID mapping.",
    )
    parser.add_argument("--top-k", type=int, default=5, help="Top-K retrieval depth (default: 5).")
    parser.add_argument("--retrieval-url", default=None, help="Override RETRIEVAL_SERVICE_URL.")
    parser.add_argument(
        "--output-json",
        default=None,
        help="Optional path to save the full JSON benchmark report.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print full JSON report to stdout instead of formatted summary tables.",
    )
    args = parser.parse_args()

    exit_code, report = asyncio.run(run_retrieval_benchmarks(args))

    if args.output_json:
        out_path = Path(args.output_json)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_report_text(report))
        if args.output_json:
            print(f"Saved JSON report to: {args.output_json}")

    raise SystemExit(exit_code)
