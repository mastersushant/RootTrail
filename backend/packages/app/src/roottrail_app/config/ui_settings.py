"""`roottrail.ui.*`: where people open an investigation (`RcaMessage.investigation_url`, FR-021).

`base-url` is the public URL of the web UI; an investigation is `<base-url>/investigations/<id>`.
(T129 owns the full `UiSettings`; this is the part RCA delivery needs.)
"""

from typing import Final

from pydantic import AnyHttpUrl, BaseModel, ConfigDict

INVESTIGATION_PATH: Final = "/investigations/{investigation_id}"


class UiSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    base_url: AnyHttpUrl = AnyHttpUrl("http://localhost:8080")

    @property
    def investigation_url_template(self) -> str:
        """`str.format` template with an `investigation_id` field."""
        return str(self.base_url).rstrip("/") + INVESTIGATION_PATH
