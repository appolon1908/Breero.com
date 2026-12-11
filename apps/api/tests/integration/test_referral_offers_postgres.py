"""Referral marketplace mode against real PostgreSQL (M28-M30, M57-M58)."""

import asyncio
import os
import uuid
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.core.errors import DomainError
from app.db.session import SessionLocal
from app.domains.referrals.models import (
    ReferralOffer,
    ReferralProfessionalProfile,
    ReferralRequest,
)
from app.domains.referrals.policy import (
    HomeownerPlan,
    MembershipKind,
    OfferAction,
    ProfessionalSnapshot,
    ReferralOfferStatus,
    ReferralRequestStatus,
)
from app.domains.referrals.service import NewReferralRequest, ReferralService
from app.domains.workforce.models import Vendor, VendorStatus

pytestmark = pytest.mark.skipif(
    not os.getenv("DATABASE_URL", "").startswith("postgresql"),
    reason="referral integration requires PostgreSQL",
)

NOW = datetime.now(UTC).replace(microsecond=0)


async def _vendor(session, marker: str, *, lead_credits: int | None = None) -> uuid.UUID:
    vendor = Vendor(
        legal_name=f"Referral Pro {marker}",
        display_name=f"Referral Pro {marker}",
        email=f"referral-{marker}-{uuid.uuid4().hex}@example.test",
        phone="+15550000000",
        status=VendorStatus.ACTIVE,
        capabilities=[],
    )
    session.add(vendor)
    await session.flush()
    session.add(
        ReferralProfessionalProfile(
            vendor_id=vendor.id,
            membership_kind=(
                MembershipKind.LEAD_PACK if lead_credits is not None else MembershipKind.MONTHLY
            ),
            membership_active=True,
            lead_credits_remaining=lead_credits or 0,
        )
    )
    await session.commit()
    return vendor.id


def _snapshot(vendor_id: uuid.UUID, **overrides) -> ProfessionalSnapshot:
    base = ProfessionalSnapshot(
        professional_id=vendor_id,
        approval_status="APPROVED",
        membership_kind=MembershipKind.MONTHLY,
        membership_active=True,
        trades=frozenset({"electrical"}),
        zip_codes=frozenset({"78701"}),
        insurance_expires_on=date.today() + timedelta(days=60),
    )
    return replace(base, **overrides)


def _intake(**overrides) -> NewReferralRequest:
    base = NewReferralRequest(
        trade="Electrical",
        zip_code="78701",
        homeowner_plan=HomeownerPlan.PER_MATCH,
        agreed_fee=Decimal("50.00"),
    )
    return replace(base, **overrides)


@pytest.mark.asyncio
async def test_intake_is_idempotent() -> None:
    key = f"intake-{uuid.uuid4().hex}"
    async with SessionLocal() as session:
        first = await ReferralService(session).create_request(_intake(), idempotency_key=key)
        second = await ReferralService(session).create_request(_intake(), idempotency_key=key)
        assert first.id == second.id
        count = await session.scalar(
            select(func.count(ReferralRequest.id)).where(
                ReferralRequest.intake_idempotency_key == key
            )
        )
        assert count == 1


@pytest.mark.asyncio
async def test_full_journey_bills_once_after_verified_connection() -> None:
    async with SessionLocal() as session:
        pro_a = await _vendor(session, "a")
        pro_b = await _vendor(session, "b")
        service = ReferralService(session)
        request = await service.create_request(
            _intake(), idempotency_key=f"journey-{uuid.uuid4().hex}", now=NOW
        )

        first = await service.offer(request.id, _snapshot(pro_a), now=NOW)
        with pytest.raises(DomainError) as duplicate:
            await service.offer(request.id, _snapshot(pro_b), now=NOW)
        assert duplicate.value.code == "ACTIVE_OFFER_EXISTS"

        declined = await service.respond(
            first.id, professional_id=pro_a, action=OfferAction.DECLINE, now=NOW
        )
        assert declined.offer.status is ReferralOfferStatus.DECLINED

        with pytest.raises(DomainError) as reoffer:
            await service.offer(request.id, _snapshot(pro_a), now=NOW)
        assert reoffer.value.code == "PROFESSIONAL_NOT_ELIGIBLE"

        second = await service.offer(request.id, _snapshot(pro_b), now=NOW)
        assert second.attempt == 2
        accepted = await service.respond(
            second.id, professional_id=pro_b, action=OfferAction.ACCEPT, now=NOW
        )
        assert accepted.offer.status is ReferralOfferStatus.ACCEPTED

        with pytest.raises(DomainError) as replay:
            await service.respond(
                second.id, professional_id=pro_b, action=OfferAction.ACCEPT, now=NOW
            )
        assert replay.value.status_code == 409

        with pytest.raises(DomainError) as early:
            await service.confirm_contact(request.id, now=NOW)
        assert early.value.code == "CONNECTION_NOT_READY"

        await service.customer_decision(request.id, accept=True, now=NOW)
        fee = await service.confirm_contact(request.id, now=NOW)
        assert fee == Decimal("50.00")
        assert await service.confirm_contact(request.id, now=NOW) == Decimal("0.00")

        refreshed = await session.get(ReferralRequest, request.id)
        await session.refresh(refreshed)
        assert refreshed.status is ReferralRequestStatus.CONNECTED
        assert refreshed.fee_eligible_at is not None
        billed = await service.mark_fee_collected(request.id, actor_id=uuid.uuid4(), now=NOW)
        stamp = billed.fee_billed_at
        again = await service.mark_fee_collected(request.id, actor_id=uuid.uuid4(), now=NOW)
        assert again.fee_billed_at == stamp


@pytest.mark.asyncio
async def test_expired_offer_link_is_rejected_and_request_reoffered() -> None:
    async with SessionLocal() as session:
        pro_a = await _vendor(session, "exp-a")
        pro_b = await _vendor(session, "exp-b")
        service = ReferralService(session)
        request = await service.create_request(
            _intake(), idempotency_key=f"expiry-{uuid.uuid4().hex}", now=NOW
        )
        offer = await service.offer(request.id, _snapshot(pro_a), now=NOW)
        late = NOW + timedelta(minutes=16)
        with pytest.raises(DomainError) as stale:
            await service.respond(
                offer.id, professional_id=pro_a, action=OfferAction.ACCEPT, now=late
            )
        assert stale.value.status_code == 409
        await session.refresh(offer)
        assert offer.status is ReferralOfferStatus.EXPIRED
        replacement = await service.offer(request.id, _snapshot(pro_b), now=late)
        assert replacement.status is ReferralOfferStatus.PENDING


@pytest.mark.asyncio
async def test_another_professional_cannot_answer_an_offer() -> None:
    async with SessionLocal() as session:
        pro_a = await _vendor(session, "own-a")
        pro_b = await _vendor(session, "own-b")
        service = ReferralService(session)
        request = await service.create_request(
            _intake(), idempotency_key=f"own-{uuid.uuid4().hex}", now=NOW
        )
        offer = await service.offer(request.id, _snapshot(pro_a), now=NOW)
        with pytest.raises(DomainError) as hidden:
            await service.respond(
                offer.id, professional_id=pro_b, action=OfferAction.ACCEPT, now=NOW
            )
        assert hidden.value.status_code == 404


@pytest.mark.asyncio
async def test_customer_decline_revokes_and_does_not_charge() -> None:
    async with SessionLocal() as session:
        pro_a = await _vendor(session, "cd-a")
        service = ReferralService(session)
        request = await service.create_request(
            _intake(), idempotency_key=f"decline-{uuid.uuid4().hex}", now=NOW
        )
        offer = await service.offer(request.id, _snapshot(pro_a), now=NOW)
        await service.respond(offer.id, professional_id=pro_a, action=OfferAction.ACCEPT, now=NOW)
        updated = await service.customer_decision(request.id, accept=False, now=NOW)
        assert updated.status is ReferralRequestStatus.OFFERING
        assert updated.fee_eligible_at is None
        await session.refresh(offer)
        assert offer.status is ReferralOfferStatus.REVOKED


@pytest.mark.asyncio
async def test_lead_pack_credit_spent_only_on_connection() -> None:
    async with SessionLocal() as session:
        pro_a = await _vendor(session, "lp", lead_credits=3)
        service = ReferralService(session)
        request = await service.create_request(
            _intake(homeowner_plan=HomeownerPlan.MEMBERSHIP),
            idempotency_key=f"pack-{uuid.uuid4().hex}",
            now=NOW,
        )
        snapshot = _snapshot(
            pro_a, membership_kind=MembershipKind.LEAD_PACK, lead_credits_remaining=3
        )
        offer = await service.offer(request.id, snapshot, now=NOW)
        await service.respond(offer.id, professional_id=pro_a, action=OfferAction.ACCEPT, now=NOW)
        profile = await session.get(ReferralProfessionalProfile, pro_a)
        assert profile.lead_credits_remaining == 3
        await service.customer_decision(request.id, accept=True, now=NOW)
        fee = await service.confirm_contact(request.id, now=NOW)
        assert fee == Decimal("0.00")  # homeowner membership covers the match
        await session.refresh(profile)
        assert profile.lead_credits_remaining == 2


@pytest.mark.asyncio
async def test_cancel_revokes_active_offer() -> None:
    async with SessionLocal() as session:
        pro_a = await _vendor(session, "cancel")
        service = ReferralService(session)
        request = await service.create_request(
            _intake(), idempotency_key=f"cancel-{uuid.uuid4().hex}", now=NOW
        )
        offer = await service.offer(request.id, _snapshot(pro_a), now=NOW)
        await service.cancel(request.id, now=NOW)
        await session.refresh(offer)
        assert offer.status is ReferralOfferStatus.REVOKED
        with pytest.raises(DomainError):
            await service.respond(
                offer.id, professional_id=pro_a, action=OfferAction.ACCEPT, now=NOW
            )


@pytest.mark.asyncio
async def test_simultaneous_dispatchers_create_only_one_active_offer() -> None:
    async with SessionLocal() as setup:
        pros = [await _vendor(setup, f"race-{i}") for i in range(4)]
        request = await ReferralService(setup).create_request(
            _intake(), idempotency_key=f"race-{uuid.uuid4().hex}", now=NOW
        )
        request_id = request.id

    async def attempt(vendor_id: uuid.UUID) -> str:
        async with SessionLocal() as session:
            try:
                await ReferralService(session).offer(request_id, _snapshot(vendor_id), now=NOW)
                return "ok"
            except DomainError as exc:
                return exc.code

    results = await asyncio.gather(*(attempt(p) for p in pros))
    assert results.count("ok") == 1
    assert set(results) - {"ok"} == {"ACTIVE_OFFER_EXISTS"}
    async with SessionLocal() as session:
        active = await session.scalar(
            select(func.count(ReferralOffer.id)).where(
                ReferralOffer.request_id == request_id,
                ReferralOffer.status.in_(
                    [ReferralOfferStatus.PENDING, ReferralOfferStatus.ACCEPTED]
                ),
            )
        )
        assert active == 1
