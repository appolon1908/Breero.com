"""Transactional referral workflow (missions M28-M30).

Every mutation locks the request row first (``SELECT ... FOR UPDATE``), so two
dispatchers, a replayed webhook and the expiry sweeper are serialized per
request. The partial unique index on ``referral_offers`` is the second line of
defence: if a lock is ever bypassed, PostgreSQL still refuses a second active
offer.

Nothing here sends messages, charges cards or dispatches automatically. The
service records state; communication and payment collection stay outside it.
"""

from __future__ import annotations

import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import DomainError
from app.domains.common.outbox import AuditLog
from app.domains.referrals.models import (
    CustomerDecision,
    ReferralOffer,
    ReferralProfessionalProfile,
    ReferralRequest,
)
from app.domains.referrals.policy import (
    ACTIVE_OFFER_STATUSES,
    DEFAULT_RULES,
    ConnectionFacts,
    HomeownerPlan,
    NextStep,
    OfferAction,
    OfferState,
    ProfessionalSnapshot,
    ReferralEvent,
    ReferralOfferStatus,
    ReferralRequestStatus,
    ReferralRuleError,
    ReferralRules,
    RequestSnapshot,
    StaleOfferError,
    check_eligibility,
    connection_verified,
    customer_fee_due,
    lead_credit_to_consume,
    next_step,
    normalize_trade,
    normalize_zip,
    offer_expires_at,
    resolve_offer_response,
    score_professional,
)

ACTIVE_STATUSES = sorted(ACTIVE_OFFER_STATUSES, key=lambda status: status.value)

OFFERABLE_REQUEST_STATUSES = frozenset(
    {
        ReferralRequestStatus.QUALIFIED,
        ReferralRequestStatus.OFFERING,
        ReferralRequestStatus.ESCALATED,
    }
)


@dataclass(frozen=True)
class NewReferralRequest:
    trade: str
    zip_code: str
    homeowner_plan: HomeownerPlan
    agreed_fee: Decimal
    specialty: str | None = None
    state_code: str | None = None
    estimated_budget: Decimal | None = None
    insurance_required: bool = True
    license_required: bool = False
    crm_contact_id: str | None = None
    crm_opportunity_id: str | None = None


@dataclass(frozen=True)
class ResponseOutcome:
    offer: ReferralOffer
    next_step: NextStep


def _aware(now: datetime | None) -> datetime:
    value = now or datetime.now(UTC)
    if value.tzinfo is None:
        raise ValueError("timestamps must be timezone-aware")
    return value


def _reference() -> str:
    return "BR-" + secrets.token_hex(4).upper()


class ReferralService:
    def __init__(self, session: AsyncSession, rules: ReferralRules = DEFAULT_RULES) -> None:
        self.session = session
        self.rules = rules

    # ------------------------------------------------------------------ intake
    async def create_request(
        self,
        data: NewReferralRequest,
        *,
        idempotency_key: str,
        actor_id: uuid.UUID | None = None,
        now: datetime | None = None,
    ) -> ReferralRequest:
        """Create a qualified request; the same intake key always returns one request."""

        now = _aware(now)
        if not idempotency_key or len(idempotency_key) > 128:
            raise DomainError("INVALID_IDEMPOTENCY_KEY", "An intake key is required", 422)
        existing = await self.session.scalar(
            select(ReferralRequest).where(
                ReferralRequest.intake_idempotency_key == idempotency_key
            )
        )
        if existing:
            return existing
        zip_code = normalize_zip(data.zip_code)
        if len(zip_code) != 5:
            raise DomainError("INVALID_ZIP", "A 5-digit US ZIP code is required", 422)
        if data.agreed_fee < 0:
            raise DomainError("INVALID_FEE", "The agreed fee cannot be negative", 422)
        request = ReferralRequest(
            reference=_reference(),
            intake_idempotency_key=idempotency_key,
            status=ReferralRequestStatus.QUALIFIED,
            trade=normalize_trade(data.trade),
            specialty=data.specialty,
            zip_code=zip_code,
            state_code=data.state_code,
            estimated_budget=data.estimated_budget,
            insurance_required=data.insurance_required,
            license_required=data.license_required,
            homeowner_plan=data.homeowner_plan,
            agreed_fee=data.agreed_fee.quantize(Decimal("0.01")),
            rules_version=self.rules.version,
            crm_contact_id=data.crm_contact_id,
            crm_opportunity_id=data.crm_opportunity_id,
            attempts=0,
            version=1,
            created_at=now,
            updated_at=now,
        )
        self.session.add(request)
        try:
            await self.session.flush()
        except IntegrityError:
            await self.session.rollback()
            existing = await self.session.scalar(
                select(ReferralRequest).where(
                    ReferralRequest.intake_idempotency_key == idempotency_key
                )
            )
            if existing:
                return existing
            raise
        self._audit(actor_id, "referral.request_created", request.id, {"trade": request.trade})
        await self.session.commit()
        return request

    # ------------------------------------------------------------------ offers
    async def offer(
        self,
        request_id: uuid.UUID,
        professional: ProfessionalSnapshot,
        *,
        busiest_recent_volume: int = 0,
        actor_id: uuid.UUID | None = None,
        now: datetime | None = None,
    ) -> ReferralOffer:
        """Offer the request exclusively to one eligible professional."""

        now = _aware(now)
        request = await self._lock_request(request_id)
        if request.status not in OFFERABLE_REQUEST_STATUSES:
            raise DomainError(
                "REQUEST_NOT_OFFERABLE",
                f"Request is {request.status.value} and cannot be offered",
                409,
            )
        await self._expire_pending_for_request(request, now)
        active = await self.session.scalar(
            select(ReferralOffer.id).where(
                ReferralOffer.request_id == request.id,
                ReferralOffer.status.in_(ACTIVE_STATUSES),
            )
        )
        if active:
            raise DomainError(
                "ACTIVE_OFFER_EXISTS", "This request already has an active offer", 409
            )
        snapshot = await self._request_snapshot(request)
        eligibility = check_eligibility(professional, snapshot, now.date())
        if not eligibility.eligible:
            raise DomainError(
                "PROFESSIONAL_NOT_ELIGIBLE",
                "The professional does not meet the mandatory referral rules",
                422,
                fields={"reasons": [r.value for r in eligibility.reasons]},
            )
        if request.attempts >= self.rules.max_offer_attempts:
            raise DomainError(
                "OFFER_ATTEMPTS_EXHAUSTED", "Escalate this request to dispatch", 409
            )
        score = score_professional(
            professional,
            snapshot,
            busiest_recent_volume=busiest_recent_volume,
            rules=self.rules,
        )
        attempt = request.attempts + 1
        offer = ReferralOffer(
            request_id=request.id,
            professional_id=professional.professional_id,
            attempt=attempt,
            status=ReferralOfferStatus.PENDING,
            score=score.total,
            score_detail=dict(score.components),
            expires_at=offer_expires_at(now, self.rules),
            created_by=actor_id,
            created_at=now,
        )
        self.session.add(offer)
        request.attempts = attempt
        request.status = ReferralRequestStatus.OFFERING
        self._touch(request, now)
        try:
            await self.session.flush()
        except IntegrityError as exc:
            await self.session.rollback()
            raise DomainError(
                "ACTIVE_OFFER_EXISTS", "This request already has an active offer", 409
            ) from exc
        self._audit(
            actor_id,
            "referral.offer_created",
            offer.id,
            {"request_id": str(request.id), "attempt": attempt, "score": str(score.total)},
        )
        await self.session.commit()
        return offer

    async def respond(
        self,
        offer_id: uuid.UUID,
        *,
        professional_id: uuid.UUID,
        action: OfferAction,
        reason: str | None = None,
        candidates_remaining: int = 1,
        now: datetime | None = None,
    ) -> ResponseOutcome:
        """Professional accepts or declines; stale links and replays are rejected."""

        now = _aware(now)
        request_id = await self.session.scalar(
            select(ReferralOffer.request_id).where(ReferralOffer.id == offer_id)
        )
        if request_id is None:
            raise DomainError("OFFER_NOT_FOUND", "Referral not found", 404)
        request = await self._lock_request(request_id)
        offer = await self.session.scalar(
            select(ReferralOffer).where(ReferralOffer.id == offer_id).with_for_update()
        )
        assert offer is not None
        state = OfferState(
            offer.id, offer.request_id, offer.professional_id, offer.status, offer.expires_at
        )
        try:
            new_status = resolve_offer_response(
                state,
                professional_id=professional_id,
                action=action,
                now=now,
                request_status=request.status,
            )
        except StaleOfferError as exc:
            if offer.status is ReferralOfferStatus.PENDING and now >= offer.expires_at:
                offer.status = ReferralOfferStatus.EXPIRED
                await self.session.commit()
            raise DomainError(exc.code.upper(), str(exc), 409) from exc
        except ReferralRuleError as exc:
            # Never reveal another professional's referral.
            raise DomainError("OFFER_NOT_FOUND", "Referral not found", 404) from exc
        offer.status = new_status
        offer.responded_at = now
        if new_status is ReferralOfferStatus.ACCEPTED:
            request.status = ReferralRequestStatus.PRO_ACCEPTED
            event = ReferralEvent.PRO_ACCEPTED
        else:
            offer.decline_reason = (reason or "")[:200] or None
            event = ReferralEvent.PRO_DECLINED
        step = next_step(
            event,
            attempts_made=request.attempts,
            candidates_remaining=candidates_remaining,
            rules=self.rules,
        )
        if step is NextStep.ESCALATE_TO_DISPATCH:
            request.status = ReferralRequestStatus.ESCALATED
        self._touch(request, now)
        self._audit(
            professional_id,
            f"referral.offer_{new_status.value.lower()}",
            offer.id,
            {"request_id": str(request.id), "next_step": step.value},
            actor_type="professional",
        )
        await self.session.commit()
        return ResponseOutcome(offer, step)

    async def expire_due(self, *, now: datetime | None = None, limit: int = 100) -> list[uuid.UUID]:
        """Expire pending offers past their deadline; return request IDs to re-offer."""

        now = _aware(now)
        offers = (
            await self.session.scalars(
                select(ReferralOffer)
                .where(
                    ReferralOffer.status == ReferralOfferStatus.PENDING,
                    ReferralOffer.expires_at <= now,
                )
                .order_by(ReferralOffer.expires_at)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        ).all()
        requests: list[uuid.UUID] = []
        for offer in offers:
            offer.status = ReferralOfferStatus.EXPIRED
            self._audit(
                None,
                "referral.offer_expired",
                offer.id,
                {"request_id": str(offer.request_id)},
                actor_type="system",
            )
            requests.append(offer.request_id)
        await self.session.commit()
        return requests

    # ---------------------------------------------------------------- customer
    async def customer_decision(
        self,
        request_id: uuid.UUID,
        *,
        accept: bool,
        actor_id: uuid.UUID | None = None,
        now: datetime | None = None,
    ) -> ReferralRequest:
        now = _aware(now)
        request = await self._lock_request(request_id)
        if request.status is not ReferralRequestStatus.PRO_ACCEPTED:
            raise DomainError(
                "NO_PENDING_INTRODUCTION", "There is no introduction waiting for a decision", 409
            )
        offer = await self._active_offer(request.id)
        if offer is None or offer.status is not ReferralOfferStatus.ACCEPTED:
            raise DomainError(
                "NO_PENDING_INTRODUCTION", "There is no introduction waiting for a decision", 409
            )
        offer.customer_decided_at = now
        if accept:
            offer.customer_decision = CustomerDecision.ACCEPTED
            offer.contact_released_at = now
            request.status = ReferralRequestStatus.CUSTOMER_ACCEPTED
        else:
            offer.customer_decision = CustomerDecision.DECLINED
            offer.status = ReferralOfferStatus.REVOKED
            request.status = ReferralRequestStatus.OFFERING
        self._touch(request, now)
        self._audit(
            actor_id,
            "referral.customer_" + ("accepted" if accept else "declined"),
            request.id,
            {"offer_id": str(offer.id)},
            actor_type="customer",
        )
        await self.session.commit()
        return request

    async def confirm_contact(
        self,
        request_id: uuid.UUID,
        *,
        actor_id: uuid.UUID | None = None,
        now: datetime | None = None,
    ) -> Decimal:
        """Record that both sides spoke. Returns the fee that became collectible."""

        now = _aware(now)
        request = await self._lock_request(request_id)
        if request.status is ReferralRequestStatus.CONNECTED:
            return Decimal("0.00")  # replay: nothing new becomes collectible
        if request.status is not ReferralRequestStatus.CUSTOMER_ACCEPTED:
            raise DomainError(
                "CONNECTION_NOT_READY", "The customer has not accepted an introduction", 409
            )
        offer = await self._active_offer(request.id)
        assert offer is not None
        offer.contact_confirmed_at = now
        facts = ConnectionFacts(
            professional_accepted=offer.status is ReferralOfferStatus.ACCEPTED,
            customer_accepted=offer.customer_decision is CustomerDecision.ACCEPTED,
            contact_released=offer.contact_released_at is not None,
            contact_confirmed=True,
            already_billed=request.fee_eligible_at is not None,
        )
        if not connection_verified(facts, self.rules):
            raise DomainError("CONNECTION_NOT_VERIFIED", "Connection conditions are not met", 409)
        fee = customer_fee_due(
            facts,
            homeowner_plan=request.homeowner_plan,
            agreed_fee=request.agreed_fee,
            rules=self.rules,
        )
        profile = await self.session.scalar(
            select(ReferralProfessionalProfile)
            .where(ReferralProfessionalProfile.vendor_id == offer.professional_id)
            .with_for_update()
        )
        credits = lead_credit_to_consume(
            profile.membership_kind if profile else None, facts, self.rules
        )
        if profile is not None and credits:
            if profile.lead_credits_remaining < credits:
                raise DomainError(
                    "NO_LEAD_CREDITS", "The professional has no lead credits left", 409
                )
            profile.lead_credits_remaining -= credits
            profile.updated_at = now
        request.status = ReferralRequestStatus.CONNECTED
        request.connected_offer_id = offer.id
        request.connected_at = now
        if fee > 0:
            request.fee_eligible_at = now
        self._touch(request, now)
        self._audit(
            actor_id,
            "referral.connection_verified",
            request.id,
            {"offer_id": str(offer.id), "fee_due": str(fee), "lead_credits_used": credits},
        )
        await self.session.commit()
        return fee

    async def mark_fee_collected(
        self, request_id: uuid.UUID, *, actor_id: uuid.UUID, now: datetime | None = None
    ) -> ReferralRequest:
        """Record a settled payment taken outside the platform; idempotent."""

        now = _aware(now)
        request = await self._lock_request(request_id)
        if request.fee_eligible_at is None:
            raise DomainError(
                "FEE_NOT_ELIGIBLE", "No connection fee is collectible for this request", 409
            )
        if request.fee_billed_at is None:
            request.fee_billed_at = now
            self._touch(request, now)
            self._audit(actor_id, "referral.fee_collected", request.id, {})
            await self.session.commit()
        return request

    async def cancel(
        self,
        request_id: uuid.UUID,
        *,
        actor_id: uuid.UUID | None = None,
        now: datetime | None = None,
    ) -> ReferralRequest:
        now = _aware(now)
        request = await self._lock_request(request_id)
        if request.status in {ReferralRequestStatus.CANCELLED, ReferralRequestStatus.CONNECTED}:
            return request
        offers = (
            await self.session.scalars(
                select(ReferralOffer)
                .where(
                    ReferralOffer.request_id == request.id,
                    ReferralOffer.status.in_(ACTIVE_STATUSES),
                )
                .with_for_update()
            )
        ).all()
        for offer in offers:
            offer.status = ReferralOfferStatus.REVOKED
        request.status = ReferralRequestStatus.CANCELLED
        request.cancelled_at = now
        self._touch(request, now)
        self._audit(actor_id, "referral.request_cancelled", request.id, {"revoked": len(offers)})
        await self.session.commit()
        return request

    # ----------------------------------------------------------------- helpers
    async def _lock_request(self, request_id: uuid.UUID) -> ReferralRequest:
        request = await self.session.scalar(
            select(ReferralRequest).where(ReferralRequest.id == request_id).with_for_update()
        )
        if request is None:
            raise DomainError("REQUEST_NOT_FOUND", "Referral request not found", 404)
        return request

    async def _active_offer(self, request_id: uuid.UUID) -> ReferralOffer | None:
        return await self.session.scalar(
            select(ReferralOffer)
            .where(
                ReferralOffer.request_id == request_id,
                ReferralOffer.status.in_(ACTIVE_STATUSES),
            )
            .with_for_update()
        )

    async def _expire_pending_for_request(self, request: ReferralRequest, now: datetime) -> None:
        pending = await self.session.scalar(
            select(ReferralOffer)
            .where(
                ReferralOffer.request_id == request.id,
                ReferralOffer.status == ReferralOfferStatus.PENDING,
                ReferralOffer.expires_at <= now,
            )
            .with_for_update()
        )
        if pending is not None:
            pending.status = ReferralOfferStatus.EXPIRED

    async def _request_snapshot(self, request: ReferralRequest) -> RequestSnapshot:
        offered = set(
            (
                await self.session.scalars(
                    select(ReferralOffer.professional_id).where(
                        ReferralOffer.request_id == request.id
                    )
                )
            ).all()
        )
        rejected = set(
            (
                await self.session.scalars(
                    select(ReferralOffer.professional_id).where(
                        ReferralOffer.request_id == request.id,
                        ReferralOffer.customer_decision == CustomerDecision.DECLINED,
                    )
                )
            ).all()
        )
        return RequestSnapshot(
            request_id=request.id,
            trade=request.trade,
            zip_code=request.zip_code,
            specialty=request.specialty,
            estimated_budget=request.estimated_budget,
            insurance_required=request.insurance_required,
            license_required=request.license_required,
            previously_offered_ids=frozenset(offered),
            rejected_by_customer_ids=frozenset(rejected),
        )

    def _touch(self, request: ReferralRequest, now: datetime) -> None:
        request.updated_at = now
        request.version = (request.version or 1) + 1

    def _audit(
        self,
        actor_id: uuid.UUID | None,
        action: str,
        resource_id: uuid.UUID,
        metadata: dict,
        *,
        actor_type: str = "user",
    ) -> None:
        self.session.add(
            AuditLog(
                actor_id=actor_id,
                actor_type=actor_type,
                action=action,
                resource_type="referral",
                resource_id=resource_id,
                metadata_json=metadata,
                created_at=datetime.now(UTC),
            )
        )


async def open_offer_count(session: AsyncSession, professional_id: uuid.UUID) -> int:
    """Open referrals for capacity checks (M24/M26)."""

    return int(
        await session.scalar(
            select(func.count(ReferralOffer.id)).where(
                ReferralOffer.professional_id == professional_id,
                ReferralOffer.status.in_(ACTIVE_STATUSES),
            )
        )
        or 0
    )


__all__ = [
    "NewReferralRequest",
    "ReferralService",
    "ResponseOutcome",
    "open_offer_count",
]
