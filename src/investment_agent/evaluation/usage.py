"""Record paid calls made by evaluation scripts in the API usage ledger.

Evaluation scripts have no Run, so nothing else would store their provider calls.
"""

from __future__ import annotations

from collections.abc import Callable

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from investment_agent.config import Settings
from investment_agent.providers.types import ModelResponse
from investment_agent.repositories.runs import AgentRunRepository, ApiUsageCreate
from investment_agent.storage import make_engine, make_session_factory, session_scope
from investment_agent.storage.models import ApiUsageLedger

UsageRecorder = Callable[[ModelResponse, int], None]


def ledger_usage_recorder(
    session_factory: sessionmaker[Session],
    *,
    source: str,
) -> UsageRecorder:
    """Return a recorder that commits each call on its own.

    A later failure in the script therefore cannot undo usage already recorded.
    """

    def record(response: ModelResponse, latency_ms: int) -> None:
        with session_scope(session_factory) as session:
            AgentRunRepository(session).record_api_usage(
                ApiUsageCreate(
                    provider=response.provider,
                    model=response.model,
                    deployment=response.deployment.value,
                    serving_engine=response.serving_engine,
                    prompt_tokens=response.prompt_tokens,
                    completion_tokens=response.completion_tokens,
                    estimated_cost_usd=response.estimated_cost_usd,
                    input_cost_per_million_usd=response.input_cost_per_million_usd,
                    output_cost_per_million_usd=response.output_cost_per_million_usd,
                    latency_ms=latency_ms,
                    success=response.success,
                    source=source,
                )
            )

    return record


def open_usage_recorder(settings: Settings, *, source: str) -> UsageRecorder:
    """Check that the ledger is readable before any paid call, then return a recorder."""

    session_factory = make_session_factory(make_engine(settings))
    with session_scope(session_factory) as session:
        session.execute(select(ApiUsageLedger.id).limit(1))
    return ledger_usage_recorder(session_factory, source=source)
