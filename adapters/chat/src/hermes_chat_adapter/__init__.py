"""hermes-chat-adapter: the agent loop's model callable over Groq's or Gemini's chat completions, with an injected client."""
from .adapter import EFFORTS, MAX_OUTPUT_TOKENS, CallInfo, ChatClient, ChatModel
from .convert import FINISH_REASONS, USABLE_FINISH, build_request, turn_from
from .errors import KINDS, ModelCallFailed
from .profiles import GEMINI, GROQ, Profile

__all__ = ["ChatModel", "ChatClient", "CallInfo", "EFFORTS", "MAX_OUTPUT_TOKENS", "Profile", "GROQ", "GEMINI", "ModelCallFailed",
           "KINDS", "FINISH_REASONS", "USABLE_FINISH", "build_request", "turn_from"]

__version__ = "0.1.0"
