from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date
from time import perf_counter

from sqlalchemy.orm import Session

from investment_agent.config import Settings, get_settings
from investment_agent.embeddings import (
    DeterministicHashEmbeddingProvider,
    EmbeddingProvider,
    EmbeddingService,
    GeminiEmbeddingProvider,
)
from investment_agent.harness import AgentLoop, ToolExecutionPolicy, ToolRegistry
from investment_agent.harness.agent_loop import AgentLoopResult
from investment_agent.providers import (
    DeterministicMockModelProvider,
    GeminiModelProvider,
    OpenAICompatibleModelProvider,
)
from investment_agent.providers.types import Deployment, ModelProvider
from investment_agent.repositories import (
    AgentRunRepository,
    DocumentRepository,
)
from investment_agent.research.claims import (
    ClaimEvidence,
    ClaimGenerator,
    GeneratedClaim,
)
from investment_agent.research.critic import (
    CriticReview,
    EvidenceCritic,
    include_claim_verification,
)
from investment_agent.research.semantic import (
    SemanticJudge,
    record_semantic_call,
    verify_claims_semantically,
)
from investment_agent.retrieval import (
    RETRIEVE_EVIDENCE_TOOL,
    make_retrieve_evidence_tool,
)
from investment_agent.retrieval.policy import EvidenceSlotSpec


class SemanticJudgeConfigurationError(RuntimeError):
    """The configured semantic judge model cannot be used."""


@dataclass(frozen=True)
class ResearchWorkflowResult:
    agent_result: AgentLoopResult
    critic: CriticReview
    claims: tuple[GeneratedClaim, ...]


class LocalResearchWorkflow:
    """Run retrieval locally and route public answers to an enabled cloud model."""

    def __init__(self, session: Session, settings: Settings | None = None) -> None:
        self._session = session
        self._settings = settings or get_settings()

    def run(
        self,
        *,
        query: str,
        sensitivity: str = "internal",
        as_of_date: date | None = None,
        document_id: int | None = None,
        selection_mode: str = "auto",
        requested_model: str | None = None,
        style_context: str | None = None,
        method_slots: tuple[EvidenceSlotSpec, ...] = (),
    ) -> ResearchWorkflowResult:
        embedding_provider = self._make_embedding_provider(
            sensitivity=sensitivity,
            selection_mode=selection_mode,
            requested_model=requested_model,
        )
        self._ensure_document_embeddings(
            embedding_provider,
            document_id=document_id,
        )

        registry = ToolRegistry(
            policy=ToolExecutionPolicy(
                timeout_seconds=self._settings.tool_timeout_ms / 1000,
                max_attempts=self._settings.tool_max_attempts,
                retry_backoff_seconds=self._settings.tool_retry_backoff_ms / 1000,
            )
        )
        registry.register(
            RETRIEVE_EVIDENCE_TOOL,
            make_retrieve_evidence_tool(
                self._session,
                embedding_provider,
                method_slots=method_slots,
            ),
        )

        answer_provider = self.model_provider(
            sensitivity=sensitivity,
            selection_mode=selection_mode,
            requested_model=requested_model,
        )
        # Resolve the judge first so a bad setting fails before any paid call.
        semantic_judge = self.semantic_judge(answer_provider)
        agent_result = AgentLoop(
            self._session,
            answer_provider,
            registry,
        ).run(
            objective=query,
            sensitivity=sensitivity,
            as_of_date=as_of_date,
            document_id=document_id,
            selection_mode=selection_mode,
            requested_model=requested_model,
            style_context=style_context,
        )
        critic = EvidenceCritic().review_answer(
            answer=agent_result.answer,
            sources=agent_result.sources,
        )
        claims = ClaimGenerator().generate(
            answer=agent_result.answer,
            sources=agent_result.sources,
        )
        if semantic_judge is not None and claims:
            agent_result, claims = self._check_meaning(
                agent_result, claims=claims, judge=semantic_judge
            )
        critic = include_claim_verification(critic, claims)
        return ResearchWorkflowResult(
            agent_result=agent_result,
            critic=critic,
            claims=claims,
        )

    def semantic_judge(self, answer_provider: ModelProvider) -> SemanticJudge | None:
        """Return the judge model, or None when no semantic check is needed.

        The local extractor copies source sentences, so only cloud answers need it.
        By default the user's selected model is the judge: Argus never sends data to a
        second provider unless ARGUS_SEMANTIC_JUDGE_MODEL names one.
        """

        if (
            not self._settings.enable_semantic_verification
            or answer_provider.deployment is not Deployment.CLOUD
        ):
            return None
        judge: object = answer_provider
        if self._settings.semantic_judge_model:
            judge = self.model_provider(
                sensitivity="public",
                selection_mode="manual",
                requested_model=self._settings.semantic_judge_model,
            )
        if not callable(getattr(judge, "complete", None)):
            raise SemanticJudgeConfigurationError(
                "ARGUS_SEMANTIC_JUDGE_MODEL must name a configured Gemini, DeepSeek, "
                "or Kimi model."
            )
        return judge  # type: ignore[return-value]

    def _check_meaning(
        self,
        agent_result: AgentLoopResult,
        *,
        claims: tuple[GeneratedClaim, ...],
        judge: SemanticJudge,
    ) -> tuple[AgentLoopResult, tuple[GeneratedClaim, ...]]:
        started = perf_counter()
        claims, review = verify_claims_semantically(
            claims,
            evidence=tuple(
                ClaimEvidence(
                    citation_id=f"E{source.evidence_id}",
                    text=source.excerpt,
                    display_name=source.display_name,
                    evidence_id=source.evidence_id,
                )
                for source in agent_result.sources
            ),
            judge=judge,
        )
        repository = AgentRunRepository(self._session)
        tokens, cost = record_semantic_call(
            repository,
            run_id=agent_result.run_id,
            review=review,
            latency_ms=int((perf_counter() - started) * 1000),
        )
        agent_result = replace(
            agent_result,
            total_tokens=agent_result.total_tokens + tokens,
            total_estimated_cost_usd=agent_result.total_estimated_cost_usd + cost,
        )
        run = repository.get_run(agent_result.run_id)
        if run is not None:
            metadata = dict(run.metadata_json or {})
            search = dict(metadata.get("search") or {})
            search["semantic_verification"] = review.metadata()
            gate = search.get("evidence_gate")
            if isinstance(gate, dict):
                search["evidence_gate"] = {
                    **gate,
                    "report_eligible": bool(
                        gate.get("report_eligible") and review.passed
                    ),
                }
            repository.update_run(
                run.id,
                status=run.status,
                total_tokens=agent_result.total_tokens,
                total_estimated_cost_usd=agent_result.total_estimated_cost_usd,
                metadata={**metadata, "search": search},
            )
        return agent_result, claims

    def model_provider(
        self,
        *,
        sensitivity: str,
        selection_mode: str,
        requested_model: str | None,
    ) -> ModelProvider:
        if selection_mode != "manual" or requested_model in {
            None,
            "local/deterministic-mock-researcher",
        }:
            return DeterministicMockModelProvider()

        manual_gemini = requested_model == f"google/{self._settings.gemini_model}"
        use_gemini = (
            self._settings.enable_cloud_services
            and self._settings.gemini_api_key is not None
            and sensitivity == "public"
            and manual_gemini
        )
        if use_gemini:
            return GeminiModelProvider(
                api_key=self._settings.gemini_api_key or "",
                model=self._settings.gemini_model,
                timeout_ms=self._settings.model_timeout_ms,
                max_attempts=self._settings.model_max_attempts,
                retry_backoff_ms=self._settings.model_retry_backoff_ms,
                input_cost_per_million=self._settings.gemini_input_cost_per_million,
                output_cost_per_million=self._settings.gemini_output_cost_per_million,
            )

        provider_configs = {
            f"deepseek/{self._settings.deepseek_model}": {
                "provider_name": "deepseek",
                "api_key": self._settings.deepseek_api_key,
                "model": self._settings.deepseek_model,
                "base_url": self._settings.deepseek_base_url,
                "serving_engine": "deepseek-api",
                "input_cost_per_million": self._settings.deepseek_input_cost_per_million,
                "output_cost_per_million": self._settings.deepseek_output_cost_per_million,
            },
            f"moonshot/{self._settings.kimi_model}": {
                "provider_name": "moonshot",
                "api_key": self._settings.kimi_api_key,
                "model": self._settings.kimi_model,
                "base_url": self._settings.kimi_base_url,
                "serving_engine": "kimi-api",
                "input_cost_per_million": self._settings.kimi_input_cost_per_million,
                "output_cost_per_million": self._settings.kimi_output_cost_per_million,
            },
        }
        config = provider_configs.get(requested_model or "")
        if (
            config is not None
            and config["api_key"] is not None
            and self._settings.enable_cloud_services
            and sensitivity == "public"
        ):
            return OpenAICompatibleModelProvider(
                **config,
                timeout_ms=(
                    self._settings.kimi_timeout_ms
                    if requested_model == f"moonshot/{self._settings.kimi_model}"
                    else self._settings.model_timeout_ms
                ),
                max_attempts=self._settings.model_max_attempts,
                retry_backoff_ms=self._settings.model_retry_backoff_ms,
            )
        return DeterministicMockModelProvider()

    def _make_embedding_provider(
        self,
        *,
        sensitivity: str,
        selection_mode: str,
        requested_model: str | None,
    ) -> EmbeddingProvider:
        if (
            sensitivity == "public"
            and selection_mode == "manual"
            and requested_model == f"google/{self._settings.gemini_model}"
            and self._settings.enable_cloud_services
            and self._settings.gemini_api_key is not None
        ):
            return GeminiEmbeddingProvider(
                api_key=self._settings.gemini_api_key,
                model=self._settings.gemini_embedding_model,
                dimensions=self._settings.gemini_embedding_dimensions,
                timeout_ms=self._settings.model_timeout_ms,
                max_attempts=self._settings.model_max_attempts,
                retry_backoff_ms=self._settings.model_retry_backoff_ms,
            )
        return DeterministicHashEmbeddingProvider(dimensions=16)

    def _ensure_document_embeddings(
        self,
        embedding_provider: EmbeddingProvider,
        *,
        document_id: int | None,
    ) -> None:
        embedding_service = EmbeddingService(self._session, embedding_provider)
        documents = DocumentRepository(self._session).list_documents()
        if document_id is not None:
            documents = [
                document for document in documents if document.id == document_id
            ]
        for document in documents:
            embedding_service.embed_document_chunks(document.id)
