import json
import logging
import threading
import time
from typing import Annotated, Any, Dict, List, Optional, Sequence, TypedDict
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from pydantic import ValidationError
from app.agent.llm import create_agent_llm, get_agent_model_name
from app.agent.tools import ALL_TOOLS
from app.agent.tracing import log_agent_step
from app.schemas import Finding

logger = logging.getLogger(__name__)

TOOLS_BY_NAME = {t.name: t for t in ALL_TOOLS}
TOOL_CALL_CAP = 6
MAX_OUTPUT_RETRIES = 1

_THREAD_LOCAL = threading.local()


def _set_last_meta(meta: Dict[str, Any]) -> None:
    _THREAD_LOCAL.last_meta = meta


def get_last_investigation_meta() -> Optional[Dict[str, Any]]:
    return getattr(_THREAD_LOCAL, "last_meta", None)


def pop_last_investigation_meta() -> Optional[Dict[str, Any]]:
    meta = getattr(_THREAD_LOCAL, "last_meta", None)
    _THREAD_LOCAL.last_meta = None
    return meta


def _extract_text_content(content: Any) -> str:
    """Normalize string or block-list AIMessage content to plain text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "\n".join(parts)
    return str(content) if content is not None else ""


def _clean_json_str(text: str) -> str:
    """Strip markdown code fences if present."""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()
    return cleaned


def _parse_finding_from_message(msg: BaseMessage, original_finding: Finding) -> Optional[Finding]:
    """Parse and validate a Pydantic Finding from an AIMessage."""
    if not isinstance(msg, AIMessage):
        return None
    raw_text = _extract_text_content(msg.content)
    if not raw_text.strip():
        return None
    cleaned = _clean_json_str(raw_text)
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    data.setdefault("package", original_finding.package)
    try:
        return Finding.model_validate(data)
    except ValidationError:
        return None


def _extract_tokens(msg: BaseMessage) -> Optional[int]:
    """Extract total token count from LangChain AIMessage metadata if present."""
    usage = getattr(msg, "usage_metadata", None)
    if isinstance(usage, dict):
        total = usage.get("total_tokens")
        if isinstance(total, int):
            return total
        inp = usage.get("input_tokens")
        out = usage.get("output_tokens")
        if isinstance(inp, int) and isinstance(out, int):
            return inp + out

    resp_meta = getattr(msg, "response_metadata", None)
    if isinstance(resp_meta, dict):
        token_usage = resp_meta.get("token_usage") or resp_meta.get("usage_metadata")
        if isinstance(token_usage, dict):
            total = token_usage.get("total_tokens") or token_usage.get("total_token_count")
            if isinstance(total, int):
                return total
    return None


class AgentState(TypedDict):
    finding: Finding
    code: str
    package: str
    tool_call_count: int
    retry_count: int
    total_tokens: Optional[int]
    model_failed: bool
    messages: Annotated[Sequence[BaseMessage], add_messages]
    final_finding: Optional[Finding]


def create_agent_node(llm: Optional[Any] = None):
    effective_llm = llm if llm is not None else create_agent_llm()
    if effective_llm is not None and hasattr(effective_llm, "bind_tools") and not hasattr(effective_llm, "bound"):
        bound_llm = effective_llm.bind_tools(ALL_TOOLS)
    else:
        bound_llm = effective_llm

    def agent_node(state: AgentState) -> Dict[str, Any]:
        if bound_llm is None:
            logger.warning("agent_llm: none (GEMINI_API_KEY not configured); returning rule-based finding.")
            return {"model_failed": True}

        messages = state["messages"]
        try:
            response = bound_llm.invoke(messages)
        except Exception as exc:
            logger.warning("Agent LLM invocation failed for %s: %s", state.get("package"), exc)
            return {"model_failed": True}

        msg_tokens = _extract_tokens(response)
        prev_tokens = state.get("total_tokens")
        if msg_tokens is not None:
            updated_tokens = (prev_tokens or 0) + msg_tokens
        else:
            updated_tokens = prev_tokens

        return {
            "messages": [response],
            "total_tokens": updated_tokens,
        }

    return agent_node


def tools_node(state: AgentState) -> Dict[str, Any]:
    messages = state["messages"]
    last_msg = messages[-1]
    tool_calls = getattr(last_msg, "tool_calls", []) or []

    current_count = state.get("tool_call_count", 0)
    remaining_budget = max(0, TOOL_CALL_CAP - current_count)
    calls_to_execute = tool_calls[:remaining_budget]
    skipped_calls = tool_calls[remaining_budget:]

    tool_messages: List[ToolMessage] = []
    executed_count = 0

    for call in calls_to_execute:
        tool_name = call.get("name")
        args = call.get("args", {})
        call_id = call.get("id", f"call_{current_count + executed_count}")

        tool_fn = TOOLS_BY_NAME.get(tool_name)
        start_time = time.time()
        status = "success"
        if not tool_fn:
            content = f"Error: Tool '{tool_name}' not found."
            status = "error"
        else:
            try:
                result = tool_fn.invoke(args)
                content = str(result)
            except Exception as e:
                content = f"Tool execution failed for '{tool_name}': {e}"
                status = "error"

        latency = time.time() - start_time
        try:
            log_agent_step(
                tool=tool_name or "unknown",
                latency=latency,
                status=status,
                args=args,
                output=content,
            )
        except Exception:
            pass

        tool_messages.append(ToolMessage(content=content, tool_call_id=call_id, name=tool_name))
        executed_count += 1

    for idx, call in enumerate(skipped_calls):
        tool_name = call.get("name")
        call_id = call.get("id", f"call_skipped_{current_count + executed_count + idx}")
        tool_messages.append(
            ToolMessage(
                content=f"Skipped: tool call cap ({TOOL_CALL_CAP}) reached.",
                tool_call_id=call_id,
                name=tool_name,
            )
        )

    return {
        "messages": tool_messages,
        "tool_call_count": current_count + executed_count,
    }


def retry_node(state: AgentState) -> Dict[str, Any]:
    retry_prompt = (
        "Your previous response was not a valid Finding JSON object. "
        "Respond ONLY with valid JSON matching the Finding schema: "
        '{"package": "<name>", "verdict": "ok|suspicious|hallucinated", '
        '"risk_score": <0.0-1.0>, "confidence": <0.0-1.0>, '
        '"reasons": ["..."], "suggested_fix": "<string or null>"}.'
    )
    return {
        "messages": [HumanMessage(content=retry_prompt)],
        "retry_count": state.get("retry_count", 0) + 1,
    }


def _make_should_continue(is_legacy_fake_llm: bool):
    def should_continue(state: AgentState) -> str:
        if state.get("model_failed"):
            return "finalize"

        messages = state.get("messages", [])
        if not messages:
            return "finalize"

        last_msg = messages[-1]
        has_tool_calls = hasattr(last_msg, "tool_calls") and bool(last_msg.tool_calls)

        if has_tool_calls and state.get("tool_call_count", 0) < TOOL_CALL_CAP:
            return "tools"

        if has_tool_calls:
            return "finalize"

        if is_legacy_fake_llm:
            return "finalize"

        parsed = _parse_finding_from_message(last_msg, state["finding"])
        if parsed is not None:
            return "finalize"

        if state.get("retry_count", 0) < MAX_OUTPUT_RETRIES:
            return "retry"

        return "finalize"

    return should_continue


def _make_finalize_node(is_legacy_fake_llm: bool):
    def finalize_node(state: AgentState) -> Dict[str, Any]:
        original_finding = state["finding"]
        if state.get("model_failed"):
            return {"final_finding": original_finding}

        messages = state.get("messages", [])
        last_msg = messages[-1] if messages else None

        if not is_legacy_fake_llm:
            if last_msg is not None:
                parsed = _parse_finding_from_message(last_msg, original_finding)
                if parsed is not None:
                    return {"final_finding": parsed}
            logger.warning(
                "Agent produced invalid Finding output for %s; falling back to rule-based finding.",
                original_finding.package,
            )
            return {"final_finding": original_finding}

        suggested_fix = original_finding.suggested_fix
        reasons = list(original_finding.reasons)

        for msg in messages:
            if isinstance(msg, ToolMessage) and msg.name == "find_similar_package":
                try:
                    import ast
                    similar_pkgs = ast.literal_eval(msg.content)
                    if isinstance(similar_pkgs, list) and similar_pkgs and not suggested_fix:
                        suggested_fix = f"Did you mean '{similar_pkgs[0]}'?"
                except Exception:
                    pass

        if isinstance(last_msg, AIMessage):
            text = _extract_text_content(last_msg.content)
            if text:
                reasons.append(f"Agent analysis: {text}")

        final_finding = Finding(
            package=original_finding.package,
            verdict=original_finding.verdict,
            risk_score=original_finding.risk_score,
            confidence=min(0.95, round(original_finding.confidence + 0.1, 2)),
            reasons=reasons,
            suggested_fix=suggested_fix,
        )

        return {"final_finding": final_finding}

    return finalize_node


def build_investigation_graph(llm: Optional[Any] = None):
    """Build LangGraph StateGraph for investigating suspicious packages."""
    effective_llm = llm if llm is not None else create_agent_llm()
    is_legacy_fake_llm = getattr(effective_llm, "_llm_type", "") == "scripted_fake_llm"

    workflow = StateGraph(AgentState)

    workflow.add_node("agent", create_agent_node(effective_llm))
    workflow.add_node("tools", tools_node)
    workflow.add_node("retry", retry_node)
    workflow.add_node("finalize", _make_finalize_node(is_legacy_fake_llm))

    workflow.add_edge(START, "agent")
    workflow.add_conditional_edges(
        "agent",
        _make_should_continue(is_legacy_fake_llm),
        {
            "tools": "tools",
            "retry": "retry",
            "finalize": "finalize",
        },
    )
    workflow.add_edge("tools", "agent")
    workflow.add_edge("retry", "agent")
    workflow.add_edge("finalize", END)

    return workflow.compile()


def investigate_package(finding: Finding, code: str, llm: Optional[Any] = None) -> Finding:
    """
    Investigate suspicious or hallucinated findings with a tool-calling LLM.
    Caps at 6 tool calls per package, validates output as a Pydantic Finding
    (retrying once on invalid output), and falls back to the rule-based finding
    if GEMINI_API_KEY is missing or the model fails.
    """
    start_time = time.perf_counter()

    if finding.verdict == "ok":
        _set_last_meta({
            "agent_llm": "skipped",
            "tool_calls": 0,
            "tokens": None,
            "latency": round(time.perf_counter() - start_time, 4),
        })
        return finding

    effective_llm = llm if llm is not None else create_agent_llm()
    if effective_llm is None:
        logger.warning("agent_llm: none (GEMINI_API_KEY is missing); returning rule-based finding for %s", finding.package)
        try:
            log_agent_step(
                tool="agent_llm",
                latency=0.0,
                status="none",
                args={"package": finding.package},
                output="agent_llm: none",
            )
        except Exception:
            pass
        _set_last_meta({
            "agent_llm": "none",
            "tool_calls": 0,
            "tokens": None,
            "latency": round(time.perf_counter() - start_time, 4),
        })
        return finding

    if llm is None:
        llm_label = get_agent_model_name()
    else:
        llm_label = getattr(effective_llm, "_llm_type", None) or type(effective_llm).__name__

    graph = build_investigation_graph(llm=effective_llm)
    system_prompt = (
        "You are a Python supply-chain security investigator. "
        "Verify the flagged dependency using the available tools: "
        "check_registry, search_docs, check_osv, find_similar_package, verify_api_call. "
        "You may make at most 6 tool calls. "
        "When finished, respond ONLY with a JSON object matching the Finding schema: "
        '{"package": string, "verdict": "ok"|"suspicious"|"hallucinated", '
        '"risk_score": float (0.0-1.0), "confidence": float (0.0-1.0), '
        '"reasons": list[string], "suggested_fix": string or null}.'
    )
    user_prompt = (
        f"Investigate flagged dependency:\n"
        f"Package: {finding.package}\n"
        f"Initial Verdict: {finding.verdict}\n"
        f"Initial Risk Score: {finding.risk_score}\n"
        f"Initial Reasons: {'; '.join(finding.reasons)}\n\n"
        f"Code Context:\n{code}\n"
    )

    initial_state: AgentState = {
        "finding": finding,
        "code": code,
        "package": finding.package,
        "tool_call_count": 0,
        "retry_count": 0,
        "total_tokens": None,
        "model_failed": False,
        "messages": [SystemMessage(content=system_prompt), HumanMessage(content=user_prompt)],
        "final_finding": None,
    }

    try:
        result = graph.invoke(initial_state)
        final_finding = result.get("final_finding") or finding
        tool_calls = int(result.get("tool_call_count", 0))
        tokens = result.get("total_tokens")
    except Exception as exc:
        logger.warning("Agent graph execution failed for %s: %s", finding.package, exc)
        final_finding = finding
        tool_calls = 0
        tokens = None

    _set_last_meta({
        "agent_llm": llm_label,
        "tool_calls": tool_calls,
        "tokens": tokens,
        "latency": round(time.perf_counter() - start_time, 4),
    })
    return final_finding
