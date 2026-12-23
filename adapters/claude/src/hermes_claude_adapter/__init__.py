"""Claude Messages API adapter for the hermes agent loop. See agent/docs/AGENT_MODEL_ADAPTER.md."""
from .adapter import EFFORTS, MAX_OUTPUT_TOKENS, CallInfo, ClaudeModel, MessagesClient
from .convert import POLICY
from .errors import KINDS, ModelCallFailed

__all__ = ["ClaudeModel", "CallInfo", "ModelCallFailed", "MessagesClient", "KINDS", "EFFORTS", "MAX_OUTPUT_TOKENS", "POLICY"]
__version__ = "0.1.0"
