"""Read immutable library defaults shipped with this exact SDK version.

This resource is part of the installed artifact, not another deployment source.
ConfigurationSnapshot and the existing typed owners still capture operator
overrides. Missing or malformed packaged defaults refuse the import rather than
silently choose replacement values.
"""

from collections.abc import Mapping
from functools import cache
from importlib.resources import files
from types import MappingProxyType
import tomllib


def _immutable(value: object) -> object:
    if isinstance(value, dict):
        return MappingProxyType({key: _immutable(item) for (key, item) in value.items()})

    if isinstance(value, list):
        return tuple(_immutable(item) for item in value)

    return value


@cache
def _defaults() -> Mapping[str, Mapping[str, object]]:
    return _immutable(tomllib.loads(files("provider_core").joinpath("defaults.toml").read_text(encoding="utf-8")))


def policy_default(section: str, field: str) -> object:
    """Return one frozen default without reopening operator configuration."""

    return _defaults()[section][field]
