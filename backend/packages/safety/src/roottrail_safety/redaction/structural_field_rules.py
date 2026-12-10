"""Stage 1 of the pipeline: structural rules for JSON logs, Kubernetes objects and alert labels.

Values under denied keys (``password``, ``secret``, ``token``, ``authorization``, ``cookie``,
``set-cookie``, ``api-key``, ``private-key``, plus the service's ``extra_denied_keys``) are replaced
whole; pod ``env`` values are masked except an allow-list (research R3).
"""

import re
from collections.abc import Iterable

from roottrail_safety.redaction.detection import SensitiveKind

__all__ = ["BUILT_IN_DENIED_KEYS", "FIELD_TOKEN", "JsonValue", "StructuralFieldRules"]

type JsonValue = bool | int | float | str | list[JsonValue] | dict[str, JsonValue] | None

FIELD_TOKEN = "<FIELD:masked>"  # noqa: S105 - the replacement token

BUILT_IN_DENIED_KEYS: tuple[str, ...] = (
    r"pass(?:word|wd|phrase)?",
    r"pwd",
    r"secret",
    r"token",
    r"authori[sz]ation",
    r"(?:set-)?cookie",
    r"api[-_]?key",
    r"private[-_]?key",
    r"credentials?",
    r"x-api-key",
    r"session[-_]?id",
    r"client[-_]?secret",
)
"""Matched case-insensitively anywhere in the key (``db_password``, ``X-Auth-Token``)."""


class StructuralFieldRules:
    def __init__(
        self, extra_denied_keys: Iterable[str] = (), env_allow_list: Iterable[str] = ()
    ) -> None:
        self._builtin = re.compile("|".join(BUILT_IN_DENIED_KEYS), re.IGNORECASE)
        extra = tuple(extra_denied_keys)
        self._extra = (
            re.compile("|".join(f"(?:{e})" for e in extra), re.IGNORECASE) if extra else None
        )
        self._env_allow = frozenset(env_allow_list)

    def is_denied(self, key: str) -> bool:
        if self._builtin.search(key):
            return True
        return self._extra is not None and self._extra.fullmatch(key) is not None

    def apply(self, value: JsonValue, counts: dict[SensitiveKind, int]) -> JsonValue:
        """Return ``value`` with denied fields masked; adds to ``counts[FIELD]``."""
        if isinstance(value, dict):
            out: dict[str, JsonValue] = {}
            for key, item in value.items():
                if self.is_denied(key) and item is not None:
                    out[key] = FIELD_TOKEN
                    counts[SensitiveKind.FIELD] = counts.get(SensitiveKind.FIELD, 0) + 1
                elif key == "env" and isinstance(item, list):
                    out[key] = self._mask_env(item, counts)
                else:
                    out[key] = self.apply(item, counts)
            return out
        if isinstance(value, list):
            return [self.apply(item, counts) for item in value]
        return value

    def _mask_env(self, items: list[JsonValue], counts: dict[SensitiveKind, int]) -> JsonValue:
        masked: list[JsonValue] = []
        for item in items:
            if isinstance(item, dict) and "value" in item:
                name = item.get("name")
                if not (isinstance(name, str) and name in self._env_allow):
                    rest: dict[str, JsonValue] = {k: v for k, v in item.items() if k != "value"}
                    applied = self.apply(rest, counts)
                    entry: dict[str, JsonValue] = dict(applied) if isinstance(applied, dict) else {}
                    entry["value"] = FIELD_TOKEN
                    masked.append(entry)
                    counts[SensitiveKind.FIELD] = counts.get(SensitiveKind.FIELD, 0) + 1
                    continue
            masked.append(self.apply(item, counts))
        return masked
