import json
import logging
from typing import Any, List, Optional
from unittest.mock import MagicMock, patch
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from app.agent.graph import (
    build_investigation_graph,
    get_last_investigation_meta,
    investigate_package,
)
from app.agent.llm import create_agent_llm
from app.agent.tools import ALL_TOOLS
from app.schemas import Finding, PackageSignals


class ScriptedFakeLLM(BaseChatModel):
    responses: List[AIMessage]
    index: int = 0

    def _generate(
        self,
        messages: List[BaseMessage],
        stop: Optional[List[str]] = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        if self.index < len(self.responses):
            resp = self.responses[self.index]
            self.index += 1
            return ChatResult(generations=[ChatGeneration(message=resp)])
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="Done"))])

    @property
    def _llm_type(self) -> str:
        return "scripted_fake_llm"

    def bind_tools(self, tools: List[Any], **kwargs: Any) -> "ScriptedFakeLLM":
        return self


class MockStructuredAgentLLM(BaseChatModel):
    responses: List[AIMessage]
    index: int = 0
    seen_messages: List[List[BaseMessage]] = []

    def _generate(
        self,
        messages: List[BaseMessage],
        stop: Optional[List[str]] = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        self.seen_messages.append(list(messages))
        if self.index < len(self.responses):
            resp = self.responses[self.index]
            self.index += 1
            return ChatResult(generations=[ChatGeneration(message=resp)])
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="invalid"))])

    @property
    def _llm_type(self) -> str:
        return "mock_structured_agent_llm"

    def bind_tools(self, tools: List[Any], **kwargs: Any) -> "MockStructuredAgentLLM":
        return self


class FailingAgentLLM(BaseChatModel):
    def _generate(
        self,
        messages: List[BaseMessage],
        stop: Optional[List[str]] = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        raise RuntimeError("Gemini API error")

    @property
    def _llm_type(self) -> str:
        return "failing_agent_llm"

    def bind_tools(self, tools: List[Any], **kwargs: Any) -> "FailingAgentLLM":
        return self


def test_investigate_package_ok_bypasses_graph():
    finding = Finding(
        package="requests",
        verdict="ok",
        risk_score=0.0,
        confidence=0.85,
        reasons=[],
    )
    result = investigate_package(finding, "import requests")
    assert result == finding
    assert result.confidence == 0.85


def test_investigate_package_suspicious_runs_graph():
    finding = Finding(
        package="reqeusts",
        verdict="suspicious",
        risk_score=0.6,
        confidence=0.85,
        reasons=["Name is similar to requests"],
        suggested_fix="Did you mean 'requests'?",
    )
    fake_llm = ScriptedFakeLLM(
        responses=[AIMessage(content="Verified typosquat similarity against requests.")]
    )
    result = investigate_package(finding, "import reqeusts", llm=fake_llm)
    assert result.package == "reqeusts"
    assert result.verdict == "suspicious"
    assert result.confidence > 0.85
    assert result.suggested_fix == "Did you mean 'requests'?"
    assert any("Agent analysis" in r for r in result.reasons)


def test_investigate_package_missing_api_key_returns_rule_finding(monkeypatch, caplog, tmp_path):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr("app.agent.llm.load_dotenv", lambda *a, **kw: False)
    monkeypatch.setattr("app.agent.tracing.TRACES_FILE", str(tmp_path / "traces.jsonl"))

    finding = Finding(
        package="reqeusts",
        verdict="suspicious",
        risk_score=0.6,
        confidence=0.85,
        reasons=["Name is similar to requests"],
        suggested_fix="Did you mean 'requests'?",
    )
    with caplog.at_level(logging.WARNING):
        result = investigate_package(finding, "import reqeusts")

    assert result == finding
    meta = get_last_investigation_meta()
    assert meta is not None
    assert meta["agent_llm"] == "none"
    assert meta["tool_calls"] == 0
    assert any("agent_llm: none" in rec.message for rec in caplog.records)


def test_create_agent_llm_factory(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    monkeypatch.setattr("app.agent.llm.load_dotenv", lambda *a, **kw: False)
    assert create_agent_llm() is None

    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    mock_model = MagicMock()
    mock_bound = MagicMock()
    mock_model.bind_tools.return_value = mock_bound

    with patch("app.agent.llm.ChatGoogleGenerativeAI", return_value=mock_model) as mock_cls:
        llm = create_agent_llm()
        assert llm is mock_bound
        mock_cls.assert_called_once_with(
            model="gemini-flash-latest",
            google_api_key="test-gemini-key",
            temperature=0,
        )
        mock_model.bind_tools.assert_called_once_with(ALL_TOOLS)

    monkeypatch.setenv("GEMINI_MODEL", "gemini-2.5-flash")
    with patch("app.agent.llm.ChatGoogleGenerativeAI", return_value=mock_model) as mock_cls:
        create_agent_llm()
        mock_cls.assert_called_once_with(
            model="gemini-2.5-flash",
            google_api_key="test-gemini-key",
            temperature=0,
        )


def test_agent_graph_actually_invokes_tools_and_validates_finding(tmp_path, monkeypatch):
    monkeypatch.setattr("app.agent.tracing.TRACES_FILE", str(tmp_path / "traces.jsonl"))

    step1 = AIMessage(
        content="",
        tool_calls=[
            {"id": "call_1", "name": "check_registry", "args": {"package": "reqeusts"}},
            {"id": "call_2", "name": "find_similar_package", "args": {"package": "reqeusts"}},
        ],
        usage_metadata={"input_tokens": 50, "output_tokens": 20, "total_tokens": 70},
    )
    final_payload = {
        "package": "reqeusts",
        "verdict": "hallucinated",
        "risk_score": 0.95,
        "confidence": 0.98,
        "reasons": ["Tool check_registry confirmed nonexistent package; similar to requests."],
        "suggested_fix": "Replace 'reqeusts' with 'requests'.",
    }
    step2 = AIMessage(
        content=json.dumps(final_payload),
        usage_metadata={"input_tokens": 90, "output_tokens": 40, "total_tokens": 130},
    )
    llm = MockStructuredAgentLLM(responses=[step1, step2])

    finding = Finding(
        package="reqeusts",
        verdict="hallucinated",
        risk_score=0.95,
        confidence=0.95,
        reasons=["Package 'reqeusts' does not exist on PyPI."],
    )

    with patch("app.agent.tools.get_package_signals", return_value=PackageSignals(name="reqeusts", exists=False)) as mock_reg:
        with patch("app.agent.tools._find_similar", return_value=["requests"]) as mock_sim:
            result = investigate_package(finding, "import reqeusts", llm=llm)

    assert mock_reg.call_count == 1
    assert mock_sim.call_count == 1
    # Tool results were fed back to the model in step 2
    assert len(llm.seen_messages) == 2
    assert any(isinstance(m, ToolMessage) and m.name == "check_registry" for m in llm.seen_messages[1])
    assert any(isinstance(m, ToolMessage) and m.name == "find_similar_package" for m in llm.seen_messages[1])

    assert result.verdict == "hallucinated"
    assert result.confidence == 0.98
    assert result.suggested_fix == "Replace 'reqeusts' with 'requests'."

    meta = get_last_investigation_meta()
    assert meta is not None
    assert meta["tool_calls"] == 2
    assert meta["tokens"] == 200


def test_agent_graph_retries_once_on_invalid_output_then_succeeds():
    valid_json = json.dumps({
        "package": "badpkg",
        "verdict": "suspicious",
        "risk_score": 0.7,
        "confidence": 0.91,
        "reasons": ["Confirmed suspicious after retry."],
        "suggested_fix": "Use 'goodpkg' instead.",
    })
    llm = MockStructuredAgentLLM(
        responses=[
            AIMessage(content="not valid json at all"),
            AIMessage(content=f"```json\n{valid_json}\n```"),
        ]
    )
    finding = Finding(
        package="badpkg",
        verdict="suspicious",
        risk_score=0.6,
        confidence=0.85,
        reasons=["Initial reason"],
    )
    result = investigate_package(finding, "import badpkg", llm=llm)
    assert len(llm.seen_messages) == 2
    assert result.confidence == 0.91
    assert result.suggested_fix == "Use 'goodpkg' instead."


def test_agent_graph_falls_back_to_rule_finding_on_repeated_invalid_or_error():
    llm_invalid = MockStructuredAgentLLM(
        responses=[
            AIMessage(content="bad output 1"),
            AIMessage(content='{"package": "badpkg", "verdict": "invalid_verdict"}'),
        ]
    )
    finding = Finding(
        package="badpkg",
        verdict="suspicious",
        risk_score=0.6,
        confidence=0.85,
        reasons=["Initial reason"],
        suggested_fix="Did you mean 'goodpkg'?",
    )
    result_invalid = investigate_package(finding, "import badpkg", llm=llm_invalid)
    # Exactly 1 retry -> 2 model calls, then fallback
    assert len(llm_invalid.seen_messages) == 2
    assert result_invalid == finding

    result_err = investigate_package(finding, "import badpkg", llm=FailingAgentLLM())
    assert result_err == finding


def test_agent_graph_scripted_fake_llm():
    step1 = AIMessage(
        content="",
        tool_calls=[{
            "id": "c1",
            "name": "find_similar_package",
            "args": {"package": "reqeusts"},
        }],
    )
    step2 = AIMessage(content="Package reqeusts is a typosquat for requests.")
    fake_llm = ScriptedFakeLLM(responses=[step1, step2])

    finding = Finding(
        package="reqeusts",
        verdict="suspicious",
        risk_score=0.6,
        confidence=0.7,
        reasons=["Initial suspicious flags"],
    )
    result = investigate_package(finding, "import reqeusts", llm=fake_llm)
    assert result.package == "reqeusts"
    assert result.suggested_fix == "Did you mean 'requests'?"
    assert any("typosquat for requests" in r for r in result.reasons)


def test_agent_graph_tool_call_cap():
    many_calls = [
        {"id": f"c_{i}", "name": "find_similar_package", "args": {"package": "testpkg"}}
        for i in range(8)
    ]
    step1 = AIMessage(content="", tool_calls=many_calls)
    step2 = AIMessage(content="Investigation complete.")
    fake_llm = ScriptedFakeLLM(responses=[step1, step2])

    finding = Finding(
        package="testpkg",
        verdict="suspicious",
        risk_score=0.6,
        confidence=0.5,
        reasons=[],
    )
    graph = build_investigation_graph(llm=fake_llm)
    state = {
        "finding": finding,
        "code": "import testpkg",
        "package": "testpkg",
        "tool_call_count": 0,
        "messages": [HumanMessage(content="Investigate")],
        "final_finding": None,
    }
    final_state = graph.invoke(state)
    assert final_state["tool_call_count"] == 6


def test_agent_graph_failing_tool():
    step1 = AIMessage(
        content="",
        tool_calls=[{
            "id": "c_fail",
            "name": "check_registry",
            "args": {"package": "failingpkg"},
        }],
    )
    step2 = AIMessage(content="Recovered from tool failure, confirmed suspicious.")
    fake_llm = ScriptedFakeLLM(responses=[step1, step2])

    finding = Finding(
        package="failingpkg",
        verdict="suspicious",
        risk_score=0.7,
        confidence=0.5,
        reasons=[],
    )
    with patch("app.agent.tools.get_package_signals", side_effect=RuntimeError("Database down")):
        result = investigate_package(finding, "import failingpkg", llm=fake_llm)
        assert result.package == "failingpkg"
        assert any("Recovered from tool failure" in r for r in result.reasons)
