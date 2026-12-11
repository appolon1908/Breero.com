"""Persistence for referral marketplace mode.

The partial unique index ``uq_referral_offers_one_active_per_request`` is the
database guarantee behind mission M28: at most one PENDING or ACCEPTED offer
can exist for a request, even if two dispatchers act at the same moment or a
webhook is replayed.
"""

import enum
import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.domains.referrals.policy import (
    HomeownerPlan,
    MembershipKind,
    ReferralOfferStatus,
    ReferralRequestStatus,
)


class CustomerDecision(str, enum.Enum):
    ACCEPTED = "ACCEPTED"
    DECLINED = "DECLINED"


class ReferralRequest(Base):
    __tablename__ = "referral_requests"
    __table_args__ = (
        CheckConstraint("agreed_fee >= 0", name="agreed_fee_non_negative"),
        CheckConstraint("attempts >= 0", name="attempts_non_negative"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    reference: Mapped[str] = mapped_column(String(32), unique=True)
    # Same intake delivered twice (form resubmission, webhook replay) maps to one request.
    intake_idempotency_key: Mapped[str] = mapped_column(String(128), unique=True)
    status: Mapped[ReferralRequestStatus] = mapped_column(
        Enum(ReferralRequestStatus, name="referral_request_status"), index=True
    )
    trade: Mapped[str] = mapped_column(String(80), index=True)
    specialty: Mapped[str | None] = mapped_column(String(120))
    zip_code: Mapped[str] = mapped_column(String(5), index=True)
    state_code: Mapped[str | None] = mapped_column(String(2))
    estimated_budget: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    insurance_required: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    license_required: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    homeowner_plan: Mapped[HomeownerPlan] = mapped_column(
        Enum(HomeownerPlan, name="referral_homeowner_plan")
    )
    # Fee disclosed to and agreed by the customer at intake; never raised later (M32).
    agreed_fee: Mapped[Decimal] = mapped_column(Numeric(10, 2))
    rules_version: Mapped[str] = mapped_column(String(32))
    crm_contact_id: Mapped[str | None] = mapped_column(String(64), index=True)
    crm_opportunity_id: Mapped[str | None] = mapped_column(String(64), unique=True)
    attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    connected_offer_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    connected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    fee_eligible_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    fee_billed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    version: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class ReferralOffer(Base):
    __tablename__ = "referral_offers"
    __table_args__ = (
        UniqueConstraint("request_id", "professional_id", name="uq_referral_offers_request_pro"),
        UniqueConstraint("request_id", "attempt", name="uq_referral_offers_request_attempt"),
        Index(
            "uq_referral_offers_one_active_per_request",
            "request_id",
            unique=True,
            postgresql_where=text("status IN ('PENDING', 'ACCEPTED')"),
        ),
        Index("ix_referral_offers_pending_expiry", "status", "expires_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    request_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("referral_requests.id", ondelete="CASCADE"), index=True
    )
    professional_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("vendors.id"), index=True)
    attempt: Mapped[int] = mapped_column(Integer)
    status: Mapped[ReferralOfferStatus] = mapped_column(
        Enum(ReferralOfferStatus, name="referral_offer_status")
    )
    score: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    score_detail: Mapped[dict] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    responded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decline_reason: Mapped[str | None] = mapped_column(String(200))
    customer_decision: Mapped[CustomerDecision | None] = mapped_column(
        Enum(CustomerDecision, name="referral_customer_decision")
    )
    customer_decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    contact_released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    contact_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class ReferralProfessionalProfile(Base):
    """Referral-mode membership and capacity for an existing provider (vendor)."""

    __tablename__ = "referral_professional_profiles"
    __table_args__ = (
        CheckConstraint("lead_credits_remaining >= 0", name="lead_credits_non_negative"),
        CheckConstraint("max_open_referrals > 0", name="max_open_positive"),
        CheckConstraint("max_daily_referrals > 0", name="max_daily_positive"),
    )

    vendor_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("vendors.id", ondelete="CASCADE"), primary_key=True
    )
    membership_kind: Mapped[MembershipKind | None] = mapped_column(
        Enum(MembershipKind, name="referral_membership_kind")
    )
    # Set only from the payment provider's settled status (M31), never by hand.
    membership_active: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    membership_renews_on: Mapped[date | None] = mapped_column(Date)
    lead_credits_remaining: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    accepting_referrals: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    suspended: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    max_open_referrals: Mapped[int] = mapped_column(Integer, server_default=text("5"))
    max_daily_referrals: Mapped[int] = mapped_column(Integer, server_default=text("5"))
    minimum_project_value: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    max_travel_miles: Mapped[Decimal | None] = mapped_column(Numeric(6, 1))
    crm_contact_id: Mapped[str | None] = mapped_column(String(64), unique=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
