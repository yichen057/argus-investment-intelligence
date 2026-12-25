"""Run the labeled semantic-verification cases against one real, paid model."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from pathlib import Path
from time import perf_counter

import yaml
from sqlalchemy.exc import SQLAlchemyError

from investment_agent.config import get_settings
from investment_agent.evaluation.usage import UsageRecorder, open_usage_recorder
from investment_agent.providers.types import Deployment
from investment_agent.research.claims import (
    ClaimEvidence,
    ClaimVerification,
    GeneratedClaim,
)
from investment_agent.research.semantic import (
    SemanticJudge,
    SemanticLabel,
    verify_claims_semantically,
)
from investment_agent.research.workflow import LocalResearchWorkflow


def evaluate_cases(
    cases: list[dict[str, str]],
    judge: SemanticJudge,
    *,
    record_usage: UsageRecorder | None = None,
) -> str:
    """Judge every case in one call and report missed errors and false alarms."""

    evidence = tuple(
        ClaimEvidence(citation_id=f"E{i}", text=case["passage"], display_name="case")
        for i, case in enumerate(cases)
    )
    claims = tuple(
        GeneratedClaim(
            claim_key=f"C{i}",
            claim_text=case["claim"],
            citation_ids=(f"E{i}",),
            evidence_ids=(),
            relations={},
            confidence=0.85,
            source_names=(),
            # Judge every case, including ones the word rules might already catch.
            verification=ClaimVerification("supported", (), 1.0),
        )
        for i, case in enumerate(cases)
    )
    started = perf_counter()
    _, review = verify_claims_semantically(claims, evidence=evidence, judge=judge)
    if record_usage is not None and review.response is not None:
        record_usage(review.response, int((perf_counter() - started) * 1000))
    lines = [f"Judge status: {review.status} ({review.detail or 'ok'})"]
    missed = false_alarms = no_verdict = 0
    for i, case in enumerate(cases):
        verdict = review.verdicts.get(f"C{i}")
        if verdict is None:
            no_verdict += 1
            lines.append(f"?    {case['id']}: no verdict")
            continue
        passed = verdict.label is SemanticLabel.SUPPORTED
        correct = passed == (case["expected"] == "pass")
        missed += int(not correct and passed)
        false_alarms += int(not correct and not passed)
        lines.append(
            f"{'OK  ' if correct else 'WRONG'} {case['id']}: {verdict.label.value}"
            f" - {verdict.reason}"
        )
    should_block = sum(case["expected"] == "block" for case in cases)
    lines += [
        f"Missed errors: {missed} of {should_block}",
        f"False alarms: {false_alarms} of {len(cases) - should_block}",
        f"No verdict: {no_verdict}",
    ]
    if review.response is not None:
        lines.append(f"Estimated cost: ${review.response.estimated_cost_usd:.6f}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", default="evals/semantic_verification.yaml")
    parser.add_argument(
        "--model", required=True, help="For example deepseek/deepseek-v4-flash"
    )
    args = parser.parse_args(argv)
    settings = get_settings()
    judge = LocalResearchWorkflow(
        None,  # type: ignore[arg-type]  # only the model factory is used
        settings=settings,
    ).model_provider(
        sensitivity="public", selection_mode="manual", requested_model=args.model
    )
    if judge.deployment is not Deployment.CLOUD:
        parser.error(
            f"{args.model} is not configured. Enable cloud services and set its API key."
        )
    try:
        record_usage = open_usage_recorder(settings, source="semantic-eval")
    except SQLAlchemyError as exc:
        parser.error(
            "The API usage ledger is not available, so no model was called. "
            f"Start PostgreSQL and apply migrations first ({type(exc).__name__})."
        )
    cases = yaml.safe_load(Path(args.dataset).read_text(encoding="utf-8"))["cases"]
    print(evaluate_cases(cases, judge, record_usage=record_usage))  # type: ignore[arg-type]


if __name__ == "__main__":
    main()
