"""`roottrail.ui.*`: the web UI as seen from outside (T129; FR-021, US2-3).

`base-url` (`ROOTTRAIL__UI__BASE_URL`) is the public URL people open the web UI at, e.g.
`https://roottrail.internal`. It builds the investigation deep link
`<base-url>/investigations/<id>` (`RcaMessage.investigation_url`, the "Full investigation" /
"Open full investigation" link of every RCA post, and `RcaReport.rendered_json.investigationUrl`),
which the UI route `/investigations/$id` serves. The Helm chart sets it from `ui.baseUrl`, or from
the public Ingress host when that is empty; the local run (deploy/local) points it at the Vite dev
server. The default suits only a UI on the same local origin as the API.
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

    def investigation_url(self, investigation_id: object) -> str:
        """The UI deep link of one investigation."""
        return self.investigation_url_template.format(investigation_id=investigation_id)
