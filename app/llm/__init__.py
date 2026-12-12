"""OpenAI-compatible LLM client for the configured (local) endpoint only."""

from app.llm.client import LLMClient, LLMErrorCode, LLMResult
from app.llm.egress import EgressPolicyError
from app.llm.messages import build_messages, wrap_user_input

__all__ = [
    "EgressPolicyError",
    "LLMClient",
    "LLMErrorCode",
    "LLMResult",
    "build_messages",
    "wrap_user_input",
]
