from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import select

from investment_agent.config import get_settings
from investment_agent.evaluation import model_benchmark_cli, semantic_cli
from investment_agent.evaluation.model_benchmark import ModelBenchmarkRunner
from investment_agent.evaluation.usage import open_usage_recorder
from investment_agent.providers.types import Deployment, ModelRequest, ModelResponse
from investment_agent.repositories import AgentRunRepository
from investment_agent.storage import (
    ApiUsageLedger,
    Base,
    ModelCall,
    make_engine,
    make_session_factory,
)

DATASET = Path("evals/model_stage_benchmark.yaml")


class FakeProvider:
    provider_name = "fake"
    model_name = "paid"
    deployment = Deployment.CLOUD
    serving_engine = "fake-api"
    input_cost_per_million_usd = 1.0
    output_cost_per_million_usd = 2.0

    def __init__(
        self, *, crash_on_call: int | None = None, success: bool = True
    ) -> None:
        self.calls = 0
        self._crash_on_call = crash_on_call
        self._success = success

    def generate(self, request: ModelRequest) -> ModelResponse:
        del request
        return self._respond("Revenue grew 12% in 2025 [source:W1].")

    def complete(
        self, *, system_instruction: str, prompt: str, max_tokens: int
    ) -> ModelResponse:
        del system_instruction, prompt, max_tokens
        return self._respond('[{"id": "C0", "label": "supported", "reason": "same"}]')

    def _respond(self, content: str) -> ModelResponse:
        self.calls += 1
        if self.calls == self._crash_on_call:
            raise RuntimeError("script stopped")
        return ModelResponse(
            provider=self.provider_name,
            model=self.model_name,
            deployment=self.deployment,
            serving_engine=self.serving_engine,
            content=content if self._success else "",
            prompt_tokens=100,
            completion_tokens=30,
            estimated_cost_usd=0.001,
            success=self._success,
            error_code=None if self._success else "provider_error",
            input_cost_per_million_usd=self.input_cost_per_million_usd,
            output_cost_per_million_usd=self.output_cost_per_million_usd,
        )


@pytest.fixture
def database(tmp_path: Path):
    settings = replace(
        get_settings(), database_url=f"sqlite:///{tmp_path / 'ledger.db'}"
    )
    engine = make_engine(settings)
    Base.metadata.create_all(engine)
    return settings, make_session_factory(engine)


def _run_benchmark(settings, provider: FakeProvider) -> None:
    ModelBenchmarkRunner(
        settings,
        providers={"fake/paid": provider},
        record_usage=open_usage_recorder(settings, source="benchmark"),
    ).run(dataset_path=DATASET, model_ids=("fake/paid",), max_cost_usd=1.0)


def test_every_benchmark_call_reaches_the_usage_ledger(database) -> None:
    settings, session_factory = database
    provider = FakeProvider()

    _run_benchmark(settings, provider)

    with session_factory() as session:
        rows = list(session.scalars(select(ApiUsageLedger)))
        totals = AgentRunRepository(session).api_usage_totals()
        assert list(session.scalars(select(ModelCall))) == []
    assert provider.calls == len(rows) == totals.call_count == 6
    assert totals.prompt_tokens == 600
    assert totals.completion_tokens == 180
    assert float(totals.total_estimated_cost_usd) == pytest.approx(0.006)
    assert {row.source for row in rows} == {"benchmark"}
    assert {row.run_id_snapshot for row in rows} == {None}
    assert {float(row.input_cost_per_million_usd) for row in rows} == {1.0}


def test_failed_benchmark_calls_are_recorded_as_failed(database) -> None:
    settings, session_factory = database

    _run_benchmark(settings, FakeProvider(success=False))

    with session_factory() as session:
        rows = list(session.scalars(select(ApiUsageLedger)))
    assert len(rows) == 6
    assert not any(row.success for row in rows)


def test_a_crash_keeps_the_calls_already_made(database) -> None:
    settings, session_factory = database

    with pytest.raises(RuntimeError, match="script stopped"):
        _run_benchmark(settings, FakeProvider(crash_on_call=3))

    with session_factory() as session:
        assert len(list(session.scalars(select(ApiUsageLedger)))) == 2


def test_semantic_eval_call_reaches_the_usage_ledger(database) -> None:
    settings, session_factory = database

    semantic_cli.evaluate_cases(
        [
            {
                "id": "exact",
                "expected": "pass",
                "passage": "Revenue rose 10 percent.",
                "claim": "Revenue rose 10 percent.",
            }
        ],
        FakeProvider(),
        record_usage=open_usage_recorder(settings, source="semantic-eval"),
    )

    with session_factory() as session:
        rows = list(session.scalars(select(ApiUsageLedger)))
    assert [(row.source, row.prompt_tokens) for row in rows] == [("semantic-eval", 100)]


def test_benchmark_stops_before_paying_when_the_ledger_is_missing(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    settings = replace(
        get_settings(), database_url=f"sqlite:///{tmp_path / 'empty.db'}"
    )
    monkeypatch.setattr(model_benchmark_cli, "get_settings", lambda: settings)

    def fail_if_called(*args, **kwargs):
        raise AssertionError("the benchmark must not start")

    monkeypatch.setattr(model_benchmark_cli, "ModelBenchmarkRunner", fail_if_called)

    with pytest.raises(SystemExit):
        model_benchmark_cli.main(["--models", "deepseek/deepseek-v4-flash"])
    assert "no model was called" in capsys.readouterr().err
