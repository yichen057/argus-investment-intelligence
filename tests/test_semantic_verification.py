from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from sqlalchemy import select

from investment_agent.app import create_app
from investment_agent.config import Settings
from investment_agent.evaluation.semantic_cli import evaluate_cases
from investment_agent.providers.openai_compatible import OpenAICompatibleModelProvider
from investment_agent.providers.types import Deployment, ModelResponse
from investment_agent.research.claims import ClaimEvidence, generate_structured_claims
from investment_agent.research.critic import claim_warning_message
from investment_agent.research.semantic import verify_claims_semantically
from investment_agent.storage import Base, ModelCall

EVIDENCE = (
    ClaimEvidence(
        citation_id="W1",
        text="Revenue grew 12 percent and net income grew 4 percent.",
        display_name="Annual report",
    ),
)


class ScriptedJudge:
    def __init__(self, content: str, *, success: bool = True) -> None:
        self.content = content
        self.success = success
        self.prompts: list[str] = []

    def complete(self, *, system_instruction, prompt, max_tokens) -> ModelResponse:
        del system_instruction, max_tokens
        self.prompts.append(prompt)
        return ModelResponse(
            provider="test",
            model="judge",
            deployment=Deployment.CLOUD,
            content=self.content,
            prompt_tokens=10,
            completion_tokens=5,
            estimated_cost_usd=0.001,
            success=self.success,
            error_code=None if self.success else "provider_timeout",
        )


def _claims(answer: str):
    return generate_structured_claims(
        answer=answer, evidence=EVIDENCE, require_explicit_citations=True
    )


def _verdict(label: str, claim_id: str = "C1") -> str:
    return json.dumps([{"id": claim_id, "label": label, "reason": "because"}])


def test_swapped_metric_passes_the_rules_but_fails_the_semantic_check() -> None:
    claims = _claims("Net income grew 12 percent [source:W1].")
    assert claims[0].verification.status == "supported"

    checked, review = verify_claims_semantically(
        claims, evidence=EVIDENCE, judge=ScriptedJudge(_verdict("contradicted"))
    )

    assert checked[0].verification.status == "unsupported"
    assert checked[0].verification.findings == ("semantic_contradicted",)
    assert "conflicts with the source" in claim_warning_message(checked[0])
    assert review.passed is False


def test_not_enough_information_is_also_unsupported() -> None:
    checked, review = verify_claims_semantically(
        _claims("Profit grew 12 percent [source:W1]."),
        evidence=EVIDENCE,
        judge=ScriptedJudge(_verdict("not_enough_information")),
    )

    assert checked[0].verification.status == "unsupported"
    assert review.passed is False


def test_supported_claim_is_unchanged() -> None:
    claims = _claims("Net income grew 4 percent [source:W1].")

    checked, review = verify_claims_semantically(
        claims,
        evidence=EVIDENCE,
        judge=ScriptedJudge(f"```json\n{_verdict('supported')}\n```"),
    )

    assert checked == claims
    assert review.passed is True


@pytest.mark.parametrize(
    "judge",
    [
        ScriptedJudge("", success=False),
        ScriptedJudge("I think it is fine."),
        ScriptedJudge("[]"),
        ScriptedJudge(_verdict("probably")),
        ScriptedJudge(_verdict("supported", claim_id="C99")),
        ScriptedJudge(
            json.dumps(
                [
                    {"id": "C1", "label": "supported"},
                    {"id": "C1", "label": "contradicted"},
                ]
            )
        ),
    ],
    ids=["call_failed", "prose", "empty", "bad_label", "unknown_id", "conflict"],
)
def test_unusable_verdict_never_counts_as_a_pass(judge: ScriptedJudge) -> None:
    checked, review = verify_claims_semantically(
        _claims("Net income grew 4 percent [source:W1]."),
        evidence=EVIDENCE,
        judge=judge,
    )

    assert checked[0].verification.status == "weak"
    assert checked[0].verification.findings == ("semantic_check_incomplete",)
    assert review.passed is False


def test_judge_only_sees_rule_supported_claims_and_their_own_passages() -> None:
    evidence = (
        *EVIDENCE,
        ClaimEvidence(citation_id="W2", text="UNRELATED PASSAGE", display_name="B"),
    )
    claims = generate_structured_claims(
        answer=(
            "Net income grew 4 percent [source:W1].\n"
            "Net income grew 55 percent [source:W1]."
        ),
        evidence=evidence,
        require_explicit_citations=True,
    )
    judge = ScriptedJudge(_verdict("supported"))

    checked, _ = verify_claims_semantically(claims, evidence=evidence, judge=judge)

    items = json.loads(judge.prompts[0].split("\n", 1)[1])
    assert [item["id"] for item in items] == ["C1"]
    assert "UNRELATED PASSAGE" not in judge.prompts[0]
    # The rule failure stays a failure: the judge cannot rescue it.
    assert checked[1].verification.status == "unsupported"


def test_no_call_when_the_rules_already_rejected_everything() -> None:
    judge = ScriptedJudge(_verdict("supported"))

    _, review = verify_claims_semantically(
        _claims("Net income grew 55 percent [source:W1]."),
        evidence=EVIDENCE,
        judge=judge,
    )

    assert judge.prompts == []
    assert review.status == "skipped"


# --- Through the API, with an uploaded document and DeepSeek as the answer model.

SETTINGS = Settings(
    env="test",
    api_host="127.0.0.1",
    api_port=8000,
    api_reload=False,
    cors_origins=("http://localhost:5173",),
    database_url="",
    enable_cloud_services=True,
    enable_gmail=False,
    enable_robinhood=False,
    default_model_selection_mode="auto",
    self_hosted_model_base_url=None,
    self_hosted_model_name=None,
    deepseek_api_key="test",
)
SOURCE_TEXT = (
    "Apple revenue grew 12 percent in 2024 and Apple net income grew 4 percent in "
    "2024. Apple said services demand was the main reason revenue grew during the "
    "year, while higher costs held back net income."
)
WRONG_ANSWER = (
    "Apple net income grew 12 percent in 2024, and services demand was the main reason "
    "for that growth during the year, while higher costs held back results [source:E1]."
)


def _ask(tmp_path, monkeypatch, *, label: str, settings=SETTINGS, **overrides):
    payloads: list[dict] = []

    def fake_post(self, payload):
        payloads.append(payload)
        prompt = payload["messages"][1]["content"]
        if prompt.startswith("Items JSON:"):
            items = json.loads(prompt.split("\n", 1)[1])
            content = json.dumps([{"id": i["id"], "label": label} for i in items])
        else:
            content = WRONG_ANSWER
        return {
            "choices": [{"message": {"content": content}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20},
        }

    monkeypatch.setattr(OpenAICompatibleModelProvider, "_post_json", fake_post)
    app = create_app(
        replace(settings, database_url=f"sqlite:///{tmp_path / 'semantic.db'}")
    )
    Base.metadata.create_all(app.state.engine)
    client = TestClient(app)
    source = tmp_path / "apple.md"
    source.write_text(SOURCE_TEXT, encoding="utf-8")
    document_id = client.post("/documents/ingest", json={"path": str(source)}).json()[
        "document_id"
    ]
    response = client.post(
        "/chat/query",
        json={
            "query": "How much did Apple net income grow in 2024?",
            "document_id": document_id,
            "sensitivity": "public",
            "selection_mode": "manual",
            "requested_model": "deepseek/deepseek-v4-flash",
            **overrides,
        },
    )
    return client, app, response, payloads


def _report(client: TestClient, run_id: int):
    return client.post(
        "/reports/generate",
        json={"topic": "Apple net income", "source_run_id": run_id},
    )


def test_api_warns_and_blocks_the_report_when_meaning_is_wrong(
    tmp_path, monkeypatch
) -> None:
    client, app, response, payloads = _ask(
        tmp_path, monkeypatch, label="contradicted"
    )

    payload = response.json()
    assert response.status_code == 200
    assert len(payloads) == 2
    assert payload["critic"]["status"] == "failed"
    assert "conflicts with the source" in payload["critic"]["findings"][0]["message"]
    assert payload["search"]["semantic_verification"]["passed"] is False
    assert payload["provider_tokens"] == 240
    with app.state.session_factory() as session:
        cloud_calls = [
            call
            for call in session.scalars(select(ModelCall)).all()
            if call.deployment == "cloud"
        ]
    assert len(cloud_calls) == 2

    report = _report(client, payload["run_id"])
    assert report.status_code == 422
    assert "not supported in meaning" in report.json()["detail"]


def test_api_passes_when_the_judge_supports_every_claim(tmp_path, monkeypatch) -> None:
    client, _, response, _ = _ask(tmp_path, monkeypatch, label="supported")

    payload = response.json()
    assert payload["critic"]["status"] == "passed"
    assert payload["search"]["semantic_verification"]["passed"] is True
    assert _report(client, payload["run_id"]).status_code == 201


def test_private_question_never_reaches_the_judge(tmp_path, monkeypatch) -> None:
    _, _, response, payloads = _ask(
        tmp_path, monkeypatch, label="supported", sensitivity="internal"
    )

    assert payloads == []
    assert "semantic_verification" not in response.json().get("search", {})


def test_check_can_be_turned_off(tmp_path, monkeypatch) -> None:
    _, _, response, payloads = _ask(
        tmp_path,
        monkeypatch,
        label="contradicted",
        settings=replace(SETTINGS, enable_semantic_verification=False),
    )

    assert response.status_code == 200
    assert len(payloads) == 1


def test_unusable_judge_setting_fails_before_any_paid_call(
    tmp_path, monkeypatch
) -> None:
    _, _, response, payloads = _ask(
        tmp_path,
        monkeypatch,
        label="supported",
        settings=replace(SETTINGS, semantic_judge_model="moonshot/kimi-k2.6"),
    )

    assert response.status_code == 422
    assert "ARGUS_SEMANTIC_JUDGE_MODEL" in response.json()["detail"]
    assert payloads == []


def test_labeled_cases_report_missed_errors_and_false_alarms() -> None:
    cases = [
        {"id": "good", "expected": "pass", "passage": "A rose.", "claim": "A rose."},
        {"id": "bad", "expected": "block", "passage": "A rose.", "claim": "A fell."},
    ]
    verdicts = [
        {"id": "C0", "label": "contradicted"},
        {"id": "C1", "label": "supported"},
    ]

    report = evaluate_cases(cases, ScriptedJudge(json.dumps(verdicts)))

    assert "Missed errors: 1 of 1" in report
    assert "False alarms: 1 of 1" in report


def test_shipped_labeled_cases_are_valid() -> None:
    cases = yaml.safe_load(
        Path("evals/semantic_verification.yaml").read_text(encoding="utf-8")
    )["cases"]

    assert len({case["id"] for case in cases}) == len(cases)
    assert {case["expected"] for case in cases} == {"pass", "block"}
