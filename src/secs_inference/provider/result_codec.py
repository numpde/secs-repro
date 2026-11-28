"""Encode SECS JSON reports at the SDK publication boundary."""

from dataclasses import dataclass
import json


@dataclass(frozen=True)
class ResultCodec:
    format: str
    value_type = dict

    def encode(self, value):
        return json.dumps(value, ensure_ascii=False, allow_nan=False,
                          sort_keys=True, separators=(",", ":")).encode("utf-8")

    def decode(self, payload):
        return json.loads(payload)
