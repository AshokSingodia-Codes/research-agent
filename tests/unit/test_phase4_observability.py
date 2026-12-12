import json
import logging

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import settings
from app.main import app
from app.observability.logging import JsonLogFormatter, bind_log_context, clear_log_context
from app.observability.tracing import init_observability, trace_span


@pytest.mark.unit
def test_json_log_formatter_includes_correlation_fields():
    clear_log_context()
    bind_log_context(request_id="req_123", run_id="run_456", user_id="usr_alice", node="planner")
    formatter = JsonLogFormatter()
    record = logging.LogRecord(
        name="app.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=10,
        msg="step executed",
        args=(),
        exc_info=None,
    )
    rendered = json.loads(formatter.format(record))
    assert rendered["request_id"] == "req_123"
    assert rendered["run_id"] == "run_456"
    assert rendered["user_id"] == "usr_alice"
    assert rendered["node"] == "planner"
    assert rendered["message"] == "step executed"
    clear_log_context()


@pytest.mark.asyncio
@pytest.mark.unit
async def test_prometheus_metrics_and_request_id_header():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        r_health = await client.get("/health", headers={"X-Request-ID": "custom-req-99"})
        assert r_health.status_code == 200
        assert r_health.headers["x-request-id"] == "custom-req-99"

        r_metrics = await client.get(
            "/metrics",
            headers={"Authorization": f"Bearer {settings.metrics_token}"},
        )
        assert r_metrics.status_code == 200
        body = r_metrics.text
        for metric_name in (
            "http_requests_total",
            "http_request_duration_seconds",
            "research_active_runs",
            "queue_depth",
            "dlq_size",
            "worker_reclaims_total",
        ):
            assert metric_name in body


@pytest.mark.unit
def test_tracing_hooks_noop_safe():
    init_observability()
    with trace_span("test_span", {"run_id": "r1"}):
        pass


@pytest.mark.unit
def test_openai_compatible_provider_inline_schema_and_auth():
    from unittest.mock import MagicMock

    from pydantic import BaseModel

    from app.llm.base import AuthError
    from app.llm.openai_provider import OpenAICompatibleProvider, inline_schema_defs

    class Child(BaseModel):
        val: int

    class Parent(BaseModel):
        child: Child

    inlined = inline_schema_defs(Parent.model_json_schema())
    assert "$defs" not in inlined
    assert "$ref" not in str(inlined)

    no_key_provider = OpenAICompatibleProvider(api_key="", provider_name="openrouter")
    with pytest.raises(AuthError):
        no_key_provider._get_client()

    provider = OpenAICompatibleProvider(api_key="test-key", base_url="https://openrouter.ai/api/v1", provider_name="openrouter")
    mock_client = MagicMock()
    mock_msg = MagicMock()
    mock_msg.content = '{"child": {"val": 42}}'
    mock_msg.tool_calls = None
    mock_choice = MagicMock()
    mock_choice.message = mock_msg
    mock_usage = MagicMock()
    mock_usage.prompt_tokens = 15
    mock_usage.completion_tokens = 10
    mock_resp = MagicMock()
    mock_resp.choices = [mock_choice]
    mock_resp.usage = mock_usage
    mock_client.chat.completions.create.return_value = mock_resp
    provider._client = mock_client

    res = provider.generate_structured([{"role": "user", "content": "hi"}], Parent, model="meta-llama/llama-3.3-70b-instruct:free")
    assert res.parsed.child.val == 42
    assert res.tokens_in == 15
    assert res.tokens_out == 10


@pytest.mark.unit
def test_arxiv_search_with_mocked_client():
    from unittest.mock import MagicMock

    from app.tools.arxiv import search_arxiv

    xml_body = """<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <entry>
        <id>http://arxiv.org/abs/2401.12345v1</id>
        <title>Distributed Consensus Survey</title>
        <summary>A survey of Raft and Paxos protocols.</summary>
        <published>2024-01-15T00:00:00Z</published>
        <author><name>Alice Smith</name></author>
      </entry>
    </feed>"""

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.text = xml_body
    mock_resp.raise_for_status = MagicMock()
    mock_client = MagicMock()
    mock_client.get.return_value = mock_resp

    findings = search_arxiv("consensus", sub_question_id="sq_1", max_results=2, client=mock_client)
    assert len(findings) == 1
    assert "Distributed Consensus Survey" in findings[0].claim
    assert findings[0].domain == "arxiv.org"


