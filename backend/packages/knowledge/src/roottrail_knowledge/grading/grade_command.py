"""`GradeCommand`: a grade or usefulness rating normalised from any channel (contracts/
chat-delivery-spi.md, FR-028, FR-043).

The web API (`POST /api/v1/investigations/{id}/grades`) builds one with `channel=WEB`. The
Mattermost grade dialog and the Useful/Not useful Confirm (T140) pass a `GradeSubmission` with
`channel=MATTERMOST` through the `GradeRecorder` port after the callback checks, and
`GradeService.record` builds the command from it. Text fields are raw human input here;
`GradeService` redacts them before anything is stored. The grader is never part of the command: it
is the authenticated caller passed to `GradeService.grade`.

Rules (data-model.md Grade):

- a verdict or a usefulness rating is required; a usefulness-only rating carries no actual cause,
  category or postmortem;
- `actual_cause` is required unless the verdict is `CORRECT` (max 4,000 characters);
- `postmortem_url`: `http`/`https` with a host, max 2,048 characters, no whitespace;
- `postmortem_text`: max 20,000 characters from the web, 3,000 from the Mattermost dialog.
"""

from typing import Final, Self
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, ConfigDict, model_validator

from roottrail_domain.model import GradeChannel, GradeVerdict, RootCauseCategory, Usefulness

__all__ = [
    "ACTUAL_CAUSE_MAX",
    "MATTERMOST_POSTMORTEM_TEXT_MAX",
    "POSTMORTEM_URL_MAX",
    "WEB_POSTMORTEM_TEXT_MAX",
    "GradeCommand",
    "postmortem_text_limit",
]

ACTUAL_CAUSE_MAX: Final = 4_000
POSTMORTEM_URL_MAX: Final = 2_048
WEB_POSTMORTEM_TEXT_MAX: Final = 20_000
MATTERMOST_POSTMORTEM_TEXT_MAX: Final = 3_000
"""The Mattermost textarea limit; longer postmortems go through the web UI (FR-043)."""


def postmortem_text_limit(channel: GradeChannel) -> int:
    if channel is GradeChannel.MATTERMOST:
        return MATTERMOST_POSTMORTEM_TEXT_MAX
    return WEB_POSTMORTEM_TEXT_MAX


def _blank_to_none(value: str | None) -> str | None:
    return value if value is not None and value.strip() else None


class GradeCommand(BaseModel):
    """A validated grade request (frozen). Construction raises `pydantic.ValidationError`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    investigation_id: UUID
    channel: GradeChannel
    verdict: GradeVerdict | None = None
    actual_cause: str | None = None
    category: RootCauseCategory | None = None
    usefulness: Usefulness | None = None
    postmortem_url: str | None = None
    postmortem_text: str | None = None
    platform_user_id: str | None = None
    """The Mattermost user id of a dialog or Confirm callback (informational; not the grader)."""

    @model_validator(mode="before")
    @classmethod
    def _blanks(cls, data: object) -> object:
        # Empty dialog/form fields mean "not given".
        if isinstance(data, dict):
            fields = ("actual_cause", "postmortem_url", "postmortem_text")
            return {
                k: (_blank_to_none(v) if k in fields and isinstance(v, str) else v)
                for k, v in data.items()  # pyright: ignore[reportUnknownVariableType]
            }
        return data

    @model_validator(mode="after")
    def _rules(self) -> Self:
        if self.verdict is None:
            if self.usefulness is None:
                msg = "a grade needs a verdict or a usefulness rating"
                raise ValueError(msg)
            details = (self.actual_cause, self.category, self.postmortem_url, self.postmortem_text)
            if any(v is not None for v in details):
                msg = "a usefulness-only rating carries no actual cause, category or postmortem"
                raise ValueError(msg)
        elif self.verdict is not GradeVerdict.CORRECT and self.actual_cause is None:
            msg = "the actual root cause is required unless the verdict is CORRECT"
            raise ValueError(msg)
        if self.actual_cause is not None and len(self.actual_cause) > ACTUAL_CAUSE_MAX:
            msg = f"the actual root cause is longer than {ACTUAL_CAUSE_MAX} characters"
            raise ValueError(msg)
        if self.postmortem_url is not None:
            _check_url(self.postmortem_url)
        limit = postmortem_text_limit(self.channel)
        if self.postmortem_text is not None and len(self.postmortem_text) > limit:
            msg = f"the postmortem text is longer than {limit} characters"
            raise ValueError(msg)
        return self

    @property
    def postmortem_attached(self) -> bool:
        return self.postmortem_url is not None or self.postmortem_text is not None


def _check_url(url: str) -> None:
    if len(url) > POSTMORTEM_URL_MAX:
        msg = f"the postmortem link is longer than {POSTMORTEM_URL_MAX} characters"
        raise ValueError(msg)
    if any(c.isspace() or ord(c) < 0x20 or ord(c) == 0x7F for c in url):
        msg = "the postmortem link must not contain whitespace or control characters"
        raise ValueError(msg)
    try:
        parts = urlsplit(url)
    except ValueError:
        msg = "the postmortem link is not a valid URL"
        raise ValueError(msg) from None
    if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
        msg = "the postmortem link must be an http or https URL with a host"
        raise ValueError(msg)
