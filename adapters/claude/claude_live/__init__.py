"""A4.2: the opt-in evaluation against the real Claude API. It costs money and never runs in CI. See README.md.

Kept apart from `claude_evals`, which is offline and stays so: this package is the only place that reads the environment or builds
a provider client, and the adapter itself (`src/`) does neither.
"""
import claude_evals  # noqa: F401  (import paths from a checkout, as for the offline evaluation)
