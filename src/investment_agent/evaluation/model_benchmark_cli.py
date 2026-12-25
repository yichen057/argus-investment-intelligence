from __future__ import annotations

import argparse
from pathlib import Path
from typing import Sequence

from sqlalchemy.exc import SQLAlchemyError

from investment_agent.config import get_settings
from investment_agent.evaluation.model_benchmark import (
    ModelBenchmarkRunner,
    save_model_benchmark,
)
from investment_agent.evaluation.usage import open_usage_recorder


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Run an explicit, cost-capped Argus model-stage benchmark."
    )
    parser.add_argument(
        "--dataset",
        default="evals/model_stage_benchmark.yaml",
    )
    parser.add_argument(
        "--models",
        nargs="+",
        required=True,
        help="Explicit model IDs; Argus never adds a hidden fallback.",
    )
    parser.add_argument("--max-cost-usd", type=float, default=None)
    parser.add_argument("--output-dir", default="eval-results")
    args = parser.parse_args(argv)
    settings = get_settings()
    try:
        record_usage = open_usage_recorder(settings, source="benchmark")
    except SQLAlchemyError as exc:
        parser.error(
            "The API usage ledger is not available, so no model was called. "
            f"Start PostgreSQL and apply migrations first ({type(exc).__name__})."
        )
    result = ModelBenchmarkRunner(settings, record_usage=record_usage).run(
        dataset_path=Path(args.dataset),
        model_ids=tuple(args.models),
        max_cost_usd=args.max_cost_usd,
    )
    paths = save_model_benchmark(result, output_dir=Path(args.output_dir))
    print(result.to_markdown())
    print(f"Artifacts: {paths}")


if __name__ == "__main__":
    main()
