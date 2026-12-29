from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from threading import Event

from wardlens.llm.openrouter import OpenRouterClient, StreamEvent
from wardlens.llm.prompts import PromptBuilder, PromptEnvelope
from wardlens.models import EMR_TIMEZONE, LLMResult, ModelProfile, PatientBundle, PatientSummary
from wardlens.security.audit import AuditEvent, HashOnlyAuditLog
from wardlens.security.outbound import ApprovedPreview, OutboundGuard


@dataclass(slots=True, frozen=True)
class PreparedRequest:
    """The exact de-identified bytes a clinician has been shown for approval."""

    preview: ApprovedPreview
    workflow: str
    source_fetched_at: datetime | None = None

    def envelope(self) -> PromptEnvelope:
        return PromptEnvelope.parse(self.preview.text)


class AIWorkflowService:
    def __init__(
        self,
        *,
        builder: PromptBuilder | None = None,
        guard: OutboundGuard | None = None,
        client: OpenRouterClient | None = None,
        audit: HashOnlyAuditLog | None = None,
    ) -> None:
        self.builder = builder or PromptBuilder()
        self.guard = guard or OutboundGuard()
        self.client = client or OpenRouterClient()
        self.audit = audit

    def prepare(
        self,
        workflow: str,
        *,
        bundle: PatientBundle | None = None,
        question: str = "",
        emergency_text: str = "",
        emergency_mode: str = "brief",
        context_text: str | None = None,
    ) -> PreparedRequest:
        raw = self.builder.build(
            workflow,
            bundle=bundle,
            question=question,
            emergency_text=emergency_text,
            emergency_mode=emergency_mode,
            context_text=context_text,
        ).canonical()
        patient: PatientSummary | None = bundle.patient if bundle is not None else None
        return self.prepare_reviewed(
            raw,
            workflow=workflow,
            patient=patient,
            source_fetched_at=bundle.fetched_at if bundle is not None else None,
        )

    def prepare_reviewed(
        self,
        text: str,
        *,
        workflow: str,
        patient: PatientSummary | None = None,
        source_fetched_at: datetime | None = None,
    ) -> PreparedRequest:
        """Recheck a locally edited draft; this cannot send or bypass the guard."""
        raw = PromptEnvelope.parse(text).canonical()
        anchor = source_fetched_at.astimezone(EMR_TIMEZONE) if source_fetched_at else None
        preview = self.guard.prepare(raw, patient=patient, anchor_time=anchor)
        # Parse now as a structural integrity check, before the preview reaches UI.
        self.guard.verify(preview, PromptEnvelope.parse(preview.text).canonical(), patient)
        self._audit("preview_created", preview.sha256, outcome="success")
        return PreparedRequest(
            preview=preview,
            workflow=workflow,
            source_fetched_at=source_fetched_at,
        )

    def complete(
        self,
        api_key: str,
        prepared: PreparedRequest,
        profile: ModelProfile,
        *,
        require_zdr: bool = True,
    ) -> LLMResult:
        envelope = self._verified_envelope(prepared)
        try:
            result = self.client.complete(
                api_key,
                envelope,
                profile,
                require_zdr=require_zdr,
            )
        except Exception:
            self._audit(
                "llm_request", prepared.preview.sha256, model=profile.model, outcome="failed"
            )
            raise
        self._audit("llm_request", prepared.preview.sha256, model=profile.model, outcome="success")
        return result

    def stream(
        self,
        api_key: str,
        prepared: PreparedRequest,
        profile: ModelProfile,
        *,
        require_zdr: bool = True,
        cancel_event: Event | None = None,
    ) -> Iterator[StreamEvent]:
        envelope = self._verified_envelope(prepared)
        try:
            options = {"require_zdr": require_zdr}
            if cancel_event is not None:
                options["cancel_event"] = cancel_event
            yield from self.client.stream(api_key, envelope, profile, **options)
        except Exception:
            self._audit(
                "llm_request", prepared.preview.sha256, model=profile.model, outcome="failed"
            )
            raise
        self._audit("llm_request", prepared.preview.sha256, model=profile.model, outcome="success")

    def record_copy(self, prepared: PreparedRequest) -> None:
        self._verified_envelope(prepared)
        self._audit("prompt_copied", prepared.preview.sha256, outcome="success")

    def _verified_envelope(self, prepared: PreparedRequest) -> PromptEnvelope:
        envelope = prepared.envelope()
        self.guard.verify(prepared.preview, envelope.canonical())
        return envelope

    def _audit(
        self, event: str, payload_sha256: str, *, model: str = "", outcome: str = ""
    ) -> None:
        if self.audit is not None:
            self.audit.append(
                AuditEvent(
                    event=event,
                    payload_sha256=payload_sha256,
                    model=model,
                    outcome=outcome,
                )
            )
