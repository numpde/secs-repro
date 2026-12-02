"""Select SECS interpreter location and conversation policy."""

from pathlib import Path
import tomllib

INTERPRETER_DIRECTORY = Path('/run/config/provider/interpreter.d')


def interpreter_policy(*, timeout_seconds, context_bytes):
    """Select SECS interpretation limits, preserving its previous SDK allowances."""
    policy_path = Path(__file__).with_name("interpreter_policy.toml")
    return tomllib.loads(policy_path.read_text(encoding="utf-8")) | {
        "interpretation_budget_seconds": timeout_seconds,
        "reject_combined_messages_and_tools_over_bytes": context_bytes,
    }
