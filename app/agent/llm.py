import os
from typing import Any, List, Optional
from dotenv import load_dotenv
from langchain_google_genai import ChatGoogleGenerativeAI
from app.agent.tools import ALL_TOOLS

DEFAULT_GEMINI_MODEL = "gemini-flash-latest"


def get_agent_model_name() -> str:
    """Return the configured Gemini model name for agent mode."""
    load_dotenv()
    return os.getenv("GEMINI_MODEL", "").strip() or DEFAULT_GEMINI_MODEL


def create_agent_llm(
    tools: Optional[List[Any]] = None,
    temperature: float = 0,
    model_name: Optional[str] = None,
    api_key: Optional[str] = None,
) -> Optional[Any]:
    """
    Create a ChatGoogleGenerativeAI instance bound to agent tools.
    Returns None if GEMINI_API_KEY is not set.
    """
    load_dotenv()
    key = (api_key if api_key is not None else os.getenv("GEMINI_API_KEY", "")).strip()
    if not key:
        return None

    selected_model = (model_name or get_agent_model_name()).strip() or DEFAULT_GEMINI_MODEL
    llm = ChatGoogleGenerativeAI(
        model=selected_model,
        google_api_key=key,
        temperature=temperature,
    )
    effective_tools = ALL_TOOLS if tools is None else tools
    if effective_tools:
        return llm.bind_tools(effective_tools)
    return llm
