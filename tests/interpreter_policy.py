"""Use the public captured interpreter policy for scripted test conversations."""

from copy import deepcopy
from functools import cache
from pathlib import Path

from provider_core.configuration import ConfigurationSnapshot


@cache
def _configuration():
    example = Path(__file__).resolve().parents[1] / 'config/provider.toml.example'

    return ConfigurationSnapshot.from_toml(example.read_bytes()).document['interpreter']


def interpreter_configuration():
    return deepcopy(_configuration())


def interpreter_policy(*, timeout_seconds, context_bytes):
    return _configuration()['policy'] | {
        'interpretation_budget_seconds': timeout_seconds,
        'reject_combined_messages_and_tools_over_bytes': context_bytes,
    }
