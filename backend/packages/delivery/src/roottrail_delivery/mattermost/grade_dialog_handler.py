"""The Mattermost grade dialog in ``roottrail-api`` (FR-028, FR-036, FR-039, FR-043; T140, T140a).

**Opening** (a **Correct** / **Partially correct** / **Wrong** opener on the RCA post, after the
opener checks of ``callback_handler``): a ``state`` bound to the clicking user and a fresh nonce
(action ``DIALOG``, valid 10 minutes) is signed, and the dialog is opened with the callback's
``trigger_id`` through ``POST /api/v4/actions/dialogs/open`` (``MattermostCallbackClient``,
``CALLBACK_ONLY`` guard; the dialog ``url`` must be in ``dialog_callback_urls``). The nonce is
stored only after Mattermost accepted the dialog; if Mattermost fails nothing is issued.

**Submission** (``POST /api/v1/integrations/mattermost/dialogs``): the ``state`` must be an
authentic, unexpired dialog state of the submitting user with an unused nonce (else 401
``SIGNATURE_INVALID``/``SIGNATURE_EXPIRED``/``USER_MISMATCH`` or 409 ``NONCE_REUSED``, recorded
nothing, ``CALLBACK_REJECTED`` audited like the buttons). Field errors (actual cause missing unless
Correct, postmortem text over 3,000 characters, a link that is not http(s)) are answered with
``{"errors": {field: message}}`` before the nonce is consumed, so the user can correct the dialog.
Then the user is resolved and checked again (FR-040), the nonce is consumed atomically, and the
grade goes as a ``GradeSubmission`` with ``channel=MATTERMOST`` to the ``GradeRecorder``
(``roottrail_knowledge.grading.GradeService``), which redacts the actual cause and the postmortem
before storing, never fetches the link and records the ``ROOTTRAIL_ACTION`` acknowledgement. The
submitted text is never logged or audited here.
"""

import logging
from collections.abc import Mapping
from datetime import datetime
from enum import StrEnum
from http import HTTPStatus
from typing import Any, Final

from pydantic import ValidationError

from roottrail_delivery.mattermost.callback_signer import (
    DIALOG_ACTION,
    CallbackRejectedError,
    CallbackSigner,
    dialog_state,
    new_nonce,
    parse_dialog_state,
)
from roottrail_delivery.mattermost.callback_support import (
    UNKNOWN_CALLER,
    CallbackResponse,
    CallbackSupport,
    Subject,
)
from roottrail_delivery.mattermost.nonce_store import IssuedNonce, NonceStore
from roottrail_delivery.spi import DeliveryError
from roottrail_domain.clock import Clock
from roottrail_domain.errors import (
    AccessDeniedError,
    ConflictError,
    DomainError,
    NotFoundError,
    ValidationFailedError,
)
from roottrail_domain.model import (
    Caller,
    GradeChannel,
    GradeSubmission,
    GradeVerdict,
    RootCauseCategory,
    Usefulness,
)
from roottrail_domain.ports import GradeRecorder
from roottrail_safety.trace import CallbackRejectReason

__all__ = [
    "ACTUAL_CAUSE_DIALOG_MAX",
    "DIALOGS_ENDPOINT",
    "DIALOG_CALLBACK_ID",
    "MSG_GRADED",
    "POSTMORTEM_TEXT_DIALOG_MAX",
    "POSTMORTEM_URL_DIALOG_MAX",
    "GradeDialogHandler",
    "grade_dialog",
    "parse_submission",
]

_log = logging.getLogger(__name__)
DIALOGS_ENDPOINT: Final = "/api/v1/integrations/mattermost/dialogs"
DIALOG_CALLBACK_ID: Final = "roottrail-grade"
ACTUAL_CAUSE_DIALOG_MAX: Final = 3_000
"""Mattermost's textarea limit (the web UI accepts 4,000)."""
POSTMORTEM_URL_DIALOG_MAX: Final = 2_048
POSTMORTEM_TEXT_DIALOG_MAX: Final = 3_000
"""Mattermost's textarea limit; longer postmortems go through the web UI (FR-043)."""

MSG_GRADED: Final = "Thank you, your grade was recorded."
MSG_GONE: Final = "This investigation is no longer available in RootTrail."
MSG_NOT_GRADABLE: Final = "This investigation cannot be graded in its current state."
MSG_FAILED: Final = "RootTrail could not record this grade. Nothing was recorded; grade again."
MSG_REQUIRED_CAUSE: Final = (
    "Describe the actual root cause (required unless the verdict is Correct)."
)

_VERDICT_LABELS: Final = {
    GradeVerdict.CORRECT: "Correct",
    GradeVerdict.PARTIALLY_CORRECT: "Partially correct",
    GradeVerdict.WRONG: "Wrong",
}
_USEFULNESS_LABELS: Final = {Usefulness.USEFUL: "Useful", Usefulness.NOT_USEFUL: "Not useful"}


def _options(labels: Mapping[Any, str]) -> list[dict[str, str]]:
    return [{"text": label, "value": str(value)} for value, label in labels.items()]


def grade_dialog(*, state: str, verdict: GradeVerdict, investigation_url: str) -> dict[str, Any]:
    """The ``dialog`` object of ``POST /api/v4/actions/dialogs/open`` (verdict preselected)."""
    categories = {c: c.value.capitalize() for c in RootCauseCategory}
    return {
        "callback_id": DIALOG_CALLBACK_ID,
        "title": "Grade the RootTrail RCA",
        "introduction_text": "Your grade feeds RootTrail's accuracy figures and its incident"
        " memory. Text you enter is redacted before it is stored.",
        "submit_label": "Submit grade",
        "notify_on_cancel": False,
        "state": state,
        "elements": [
            {
                "display_name": "Verdict",
                "name": "verdict",
                "type": "select",
                "default": verdict.value,
                "options": _options(_VERDICT_LABELS),
            },
            {
                "display_name": "Actual root cause",
                "name": "actual_root_cause",
                "type": "textarea",
                "optional": True,
                "max_length": ACTUAL_CAUSE_DIALOG_MAX,
                "help_text": "Required unless the verdict is Correct.",
            },
            {
                "display_name": "Root cause category",
                "name": "actual_category",
                "type": "select",
                "optional": True,
                "options": _options(categories),
            },
            {
                "display_name": "Was the RCA useful?",
                "name": "usefulness",
                "type": "select",
                "optional": True,
                "options": _options(_USEFULNESS_LABELS),
            },
            {
                "display_name": "Postmortem link",
                "name": "postmortem_url",
                "type": "text",
                "subtype": "url",
                "optional": True,
                "max_length": POSTMORTEM_URL_DIALOG_MAX,
                "help_text": "Optional http(s) link; RootTrail stores it and never opens it.",
            },
            {
                "display_name": "Postmortem text",
                "name": "postmortem_text",
                "type": "textarea",
                "optional": True,
                "max_length": POSTMORTEM_TEXT_DIALOG_MAX,
                "help_text": f"Optional, up to {POSTMORTEM_TEXT_DIALOG_MAX:,} characters. Attach"
                f" longer postmortems in the RootTrail web UI: {investigation_url}",
            },
        ],
    }


def _field(submission: Mapping[str, Any], name: str) -> str | None:
    value = submission.get(name)
    if value is None:
        return None
    if not isinstance(value, str):
        return ""  # not text: reported as invalid by the caller
    return value if value.strip() else None


def parse_submission(
    investigation_id: Any, submission: Mapping[str, Any]
) -> GradeSubmission | dict[str, str]:
    """The ``GradeSubmission`` of a dialog, or the field errors to show in the dialog."""
    errors: dict[str, str] = {}
    verdict_raw = _field(submission, "verdict")
    category_raw = _field(submission, "actual_category")
    usefulness_raw = _field(submission, "usefulness")
    cause = _field(submission, "actual_root_cause")
    url = _field(submission, "postmortem_url")
    text_value = _field(submission, "postmortem_text")
    verdict = _enum(GradeVerdict, verdict_raw)
    if verdict is None:
        errors["verdict"] = "Choose Correct, Partially correct or Wrong."
    category = _enum(RootCauseCategory, category_raw)
    if category_raw is not None and category is None:
        errors["actual_category"] = "Choose a category from the list."
    usefulness = _enum(Usefulness, usefulness_raw)
    if usefulness_raw is not None and usefulness is None:
        errors["usefulness"] = "Choose Useful or Not useful."
    if cause is None and verdict is not None and verdict is not GradeVerdict.CORRECT:
        errors["actual_root_cause"] = MSG_REQUIRED_CAUSE
    elif cause is not None and (cause == "" or len(cause) > ACTUAL_CAUSE_DIALOG_MAX):
        errors["actual_root_cause"] = (
            f"Keep the actual root cause within {ACTUAL_CAUSE_DIALOG_MAX:,} characters."
        )
    if url is not None and (
        len(url) > POSTMORTEM_URL_DIALOG_MAX
        or not url.lower().startswith(("http://", "https://"))
        or any(c.isspace() for c in url)
    ):
        errors["postmortem_url"] = (
            f"Enter an http or https link of at most {POSTMORTEM_URL_DIALOG_MAX:,} characters."
        )
    if text_value is not None and (
        text_value == "" or len(text_value) > POSTMORTEM_TEXT_DIALOG_MAX
    ):
        errors["postmortem_text"] = (
            f"The postmortem text is limited to {POSTMORTEM_TEXT_DIALOG_MAX:,} characters here;"
            " attach longer postmortems in the RootTrail web UI."
        )
    if errors:
        return errors
    try:
        return GradeSubmission(
            investigation_id=investigation_id,
            channel=GradeChannel.MATTERMOST,
            verdict=verdict,
            actual_root_cause=cause,
            actual_category=category,
            usefulness=usefulness,
            postmortem_url=url,
            postmortem_text=text_value,
        )
    except ValidationError as exc:
        fields = {str(e["loc"][0]) for e in exc.errors() if e.get("loc")}
        names = fields & set(submission) or {"verdict"}
        return dict.fromkeys(sorted(names), "This value is not accepted.")


def _enum[E: StrEnum](kind: type[E], raw: str | None) -> E | None:
    if raw is None:
        return None
    try:
        return kind(raw)
    except ValueError:
        return None


def _dialog_error(message: str) -> CallbackResponse:
    """A general error shown in the open dialog (Mattermost dialog protocol)."""
    return CallbackResponse(HTTPStatus.OK, {"error": message})


class GradeDialogHandler:
    def __init__(
        self,
        *,
        support: CallbackSupport,
        signer: CallbackSigner,
        nonces: NonceStore,
        grades: GradeRecorder,
        clock: Clock,
        dialogs_url: str,
        investigation_url_template: str,
    ) -> None:
        """``dialogs_url``: this endpoint as Mattermost reaches it (must be one of the guard's
        ``dialog_callback_urls``); ``investigation_url_template``: ``str.format`` template with
        ``investigation_id`` (help text pointing to the web UI)."""
        self._support = support
        self._signer = signer
        self._nonces = nonces
        self._grades = grades
        self._clock = clock
        self._dialogs_url = dialogs_url
        self._url_template = investigation_url_template

    # --- opening (from an opener press; the opener checks already passed) ---------------------

    async def open(
        self,
        subject: Subject,
        user_id: str,
        trigger_id: str,
        verdict: GradeVerdict,
        now: datetime,
    ) -> bool:
        """Open the dialog for ``user_id``; ``False`` (nothing issued) if Mattermost failed."""
        if not trigger_id:
            return False
        investigation_id = subject.investigation.id
        state = self._signer.issue(investigation_id, DIALOG_ACTION, user_id, new_nonce(), now)
        body = {
            "trigger_id": trigger_id,
            "url": self._dialogs_url,
            "dialog": grade_dialog(
                state=dialog_state(state),
                verdict=verdict,
                investigation_url=self._url_template.format(investigation_id=investigation_id),
            ),
        }
        try:
            await self._support.client.open_dialog(subject.target, body)
        except DeliveryError as exc:
            _log.warning("grade dialog not opened", extra={"error": exc.message})
            return False
        await self._nonces.issue(
            IssuedNonce(
                nonce=state.nonce,
                investigation_id=investigation_id,
                action=DIALOG_ACTION,
                mattermost_user_id=user_id,
                expires_at=state.expires_at,
            )
        )
        return True

    # --- submission (state-changing) ------------------------------------------------------------

    async def handle_submission(
        self, payload: Mapping[str, Any], caller_network: str | None = None
    ) -> CallbackResponse:
        """One dialog submission (the JSON body Mattermost posted)."""
        network = caller_network or UNKNOWN_CALLER
        raw_user = payload.get("user_id")
        user_id = raw_user if isinstance(raw_user, str) else ""
        try:
            ctx = parse_dialog_state(payload.get("state"))
        except CallbackRejectedError as rejected:
            return await self._reject(rejected.reason, network, None, None)
        now = self._clock.now()
        try:
            self._signer.verify_state(ctx, now)
        except CallbackRejectedError as rejected:
            authentic = rejected.reason is CallbackRejectReason.SIGNATURE_EXPIRED
            return await self._reject(
                rejected.reason, network, user_id, ctx.investigation_id if authentic else None
            )
        if user_id != ctx.mattermost_user_id:
            return await self._reject(
                CallbackRejectReason.USER_MISMATCH, network, user_id, ctx.investigation_id
            )
        if not await self._nonces.usable(ctx.nonce, now):
            return await self._reject(
                CallbackRejectReason.NONCE_REUSED, network, user_id, ctx.investigation_id
            )
        if payload.get("cancelled") is True:
            return CallbackResponse.ok()  # nothing recorded; the nonce simply expires
        raw_submission: object = payload.get("submission")
        submission: dict[str, Any] = {}
        if isinstance(raw_submission, Mapping):
            items: list[tuple[object, object]] = list(raw_submission.items())  # pyright: ignore[reportUnknownArgumentType]
            submission = {k: v for k, v in items if isinstance(k, str)}
        parsed = parse_submission(ctx.investigation_id, submission)
        if not isinstance(parsed, GradeSubmission):
            return CallbackResponse(HTTPStatus.OK, {"errors": parsed})
        subject = await self._support.subject(ctx.investigation_id)
        if subject is None:
            return _dialog_error(MSG_GONE)
        caller = await self._support.authorised_caller(subject, user_id)
        if isinstance(caller, str):
            return _dialog_error(caller)
        issued = IssuedNonce(
            nonce=ctx.nonce,
            investigation_id=ctx.investigation_id,
            action=ctx.action,
            mattermost_user_id=ctx.mattermost_user_id,
            expires_at=ctx.expires_at,
        )
        if not await self._nonces.consume(issued, user_id, now):
            return await self._reject(
                CallbackRejectReason.NONCE_REUSED, network, user_id, ctx.investigation_id
            )
        return await self._record(parsed, caller, user_id)

    async def _record(
        self, submission: GradeSubmission, caller: Caller, user_id: str
    ) -> CallbackResponse:
        try:
            await self._grades.record(submission, caller)
        except NotFoundError:
            return _dialog_error(MSG_GONE)
        except AccessDeniedError:
            return _dialog_error(
                "You are not allowed to grade this service's investigations. Nothing was recorded."
            )
        except ConflictError:
            return _dialog_error(MSG_NOT_GRADABLE)
        except ValidationFailedError:
            return _dialog_error(MSG_FAILED)
        except DomainError as exc:
            _log.warning("dialog grade not recorded", extra={"error": type(exc).__name__})
            return _dialog_error(MSG_FAILED)
        await self._support.remember_resolver(submission.investigation_id, caller, user_id)
        return CallbackResponse.ok()

    async def _reject(
        self,
        reason: CallbackRejectReason,
        network: str,
        user_id: str | None,
        investigation_id: Any,
    ) -> CallbackResponse:
        return await self._support.reject(
            DIALOGS_ENDPOINT, reason, network, user_id, DIALOG_ACTION, investigation_id
        )
