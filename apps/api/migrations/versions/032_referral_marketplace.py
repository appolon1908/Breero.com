"""referral marketplace mode: requests, exclusive offers, professional profiles

Revision ID: 032_referral_marketplace
Revises: 031_provider_catalog

Additive only. The managed-service booking tables are untouched.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "032_referral_marketplace"
down_revision = "031_provider_catalog"
branch_labels = None
depends_on = None

REQUEST_STATUS = (
    "QUALIFIED",
    "OFFERING",
    "PRO_ACCEPTED",
    "CUSTOMER_ACCEPTED",
    "CONNECTED",
    "ESCALATED",
    "WAITLISTED",
    "CANCELLED",
)
OFFER_STATUS = ("PENDING", "ACCEPTED", "DECLINED", "EXPIRED", "REVOKED")
HOMEOWNER_PLAN = ("PER_MATCH", "MEMBERSHIP")
CUSTOMER_DECISION = ("ACCEPTED", "DECLINED")
MEMBERSHIP_KIND = ("MONTHLY", "LEAD_PACK")


def _enum(name: str, values: tuple[str, ...]) -> postgresql.ENUM:
    return postgresql.ENUM(*values, name=name, create_type=False)


def upgrade() -> None:
    bind = op.get_bind()
    for name, values in (
        ("referral_request_status", REQUEST_STATUS),
        ("referral_offer_status", OFFER_STATUS),
        ("referral_homeowner_plan", HOMEOWNER_PLAN),
        ("referral_customer_decision", CUSTOMER_DECISION),
        ("referral_membership_kind", MEMBERSHIP_KIND),
    ):
        postgresql.ENUM(*values, name=name).create(bind, checkfirst=False)

    op.create_table(
        "referral_requests",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("reference", sa.String(32), nullable=False),
        sa.Column("intake_idempotency_key", sa.String(128), nullable=False),
        sa.Column("status", _enum("referral_request_status", REQUEST_STATUS), nullable=False),
        sa.Column("trade", sa.String(80), nullable=False),
        sa.Column("specialty", sa.String(120)),
        sa.Column("zip_code", sa.String(5), nullable=False),
        sa.Column("state_code", sa.String(2)),
        sa.Column("estimated_budget", sa.Numeric(12, 2)),
        sa.Column(
            "insurance_required", sa.Boolean(), nullable=False, server_default=sa.text("true")
        ),
        sa.Column(
            "license_required", sa.Boolean(), nullable=False, server_default=sa.text("false")
        ),
        sa.Column(
            "homeowner_plan", _enum("referral_homeowner_plan", HOMEOWNER_PLAN), nullable=False
        ),
        sa.Column("agreed_fee", sa.Numeric(10, 2), nullable=False),
        sa.Column("rules_version", sa.String(32), nullable=False),
        sa.Column("crm_contact_id", sa.String(64)),
        sa.Column("crm_opportunity_id", sa.String(64)),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("connected_offer_id", postgresql.UUID(as_uuid=True)),
        sa.Column("connected_at", sa.DateTime(timezone=True)),
        sa.Column("fee_eligible_at", sa.DateTime(timezone=True)),
        sa.Column("fee_billed_at", sa.DateTime(timezone=True)),
        sa.Column("cancelled_at", sa.DateTime(timezone=True)),
        sa.Column("version", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "agreed_fee >= 0", name="ck_referral_requests_agreed_fee_non_negative"
        ),
        sa.CheckConstraint("attempts >= 0", name="ck_referral_requests_attempts_non_negative"),
        sa.UniqueConstraint("reference", name="uq_referral_requests_reference"),
        sa.UniqueConstraint(
            "intake_idempotency_key", name="uq_referral_requests_intake_idempotency_key"
        ),
        sa.UniqueConstraint(
            "crm_opportunity_id", name="uq_referral_requests_crm_opportunity_id"
        ),
    )
    op.create_index("ix_referral_requests_status", "referral_requests", ["status"])
    op.create_index("ix_referral_requests_trade", "referral_requests", ["trade"])
    op.create_index("ix_referral_requests_zip_code", "referral_requests", ["zip_code"])
    op.create_index(
        "ix_referral_requests_crm_contact_id", "referral_requests", ["crm_contact_id"]
    )

    op.create_table(
        "referral_offers",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "request_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("referral_requests.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "professional_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("vendors.id"),
            nullable=False,
        ),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("status", _enum("referral_offer_status", OFFER_STATUS), nullable=False),
        sa.Column("score", sa.Numeric(5, 2)),
        sa.Column(
            "score_detail",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("responded_at", sa.DateTime(timezone=True)),
        sa.Column("decline_reason", sa.String(200)),
        sa.Column(
            "customer_decision", _enum("referral_customer_decision", CUSTOMER_DECISION)
        ),
        sa.Column("customer_decided_at", sa.DateTime(timezone=True)),
        sa.Column("contact_released_at", sa.DateTime(timezone=True)),
        sa.Column("contact_confirmed_at", sa.DateTime(timezone=True)),
        sa.Column("created_by", postgresql.UUID(as_uuid=True)),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint(
            "request_id", "professional_id", name="uq_referral_offers_request_pro"
        ),
        sa.UniqueConstraint("request_id", "attempt", name="uq_referral_offers_request_attempt"),
    )
    op.create_index("ix_referral_offers_request_id", "referral_offers", ["request_id"])
    op.create_index(
        "ix_referral_offers_professional_id", "referral_offers", ["professional_id"]
    )
    op.create_index(
        "ix_referral_offers_pending_expiry", "referral_offers", ["status", "expires_at"]
    )
    op.create_index(
        "uq_referral_offers_one_active_per_request",
        "referral_offers",
        ["request_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('PENDING', 'ACCEPTED')"),
    )

    op.create_table(
        "referral_professional_profiles",
        sa.Column(
            "vendor_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("vendors.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("membership_kind", _enum("referral_membership_kind", MEMBERSHIP_KIND)),
        sa.Column(
            "membership_active", sa.Boolean(), nullable=False, server_default=sa.text("false")
        ),
        sa.Column("membership_renews_on", sa.Date()),
        sa.Column(
            "lead_credits_remaining", sa.Integer(), nullable=False, server_default=sa.text("0")
        ),
        sa.Column(
            "accepting_referrals", sa.Boolean(), nullable=False, server_default=sa.text("true")
        ),
        sa.Column("suspended", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column(
            "max_open_referrals", sa.Integer(), nullable=False, server_default=sa.text("5")
        ),
        sa.Column(
            "max_daily_referrals", sa.Integer(), nullable=False, server_default=sa.text("5")
        ),
        sa.Column("minimum_project_value", sa.Numeric(12, 2)),
        sa.Column("max_travel_miles", sa.Numeric(6, 1)),
        sa.Column("crm_contact_id", sa.String(64)),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "lead_credits_remaining >= 0",
            name="ck_referral_professional_profiles_lead_credits_non_negative",
        ),
        sa.CheckConstraint(
            "max_open_referrals > 0",
            name="ck_referral_professional_profiles_max_open_positive",
        ),
        sa.CheckConstraint(
            "max_daily_referrals > 0",
            name="ck_referral_professional_profiles_max_daily_positive",
        ),
        sa.UniqueConstraint(
            "crm_contact_id", name="uq_referral_professional_profiles_crm_contact_id"
        ),
    )


def downgrade() -> None:
    op.drop_table("referral_professional_profiles")
    op.drop_index("uq_referral_offers_one_active_per_request", table_name="referral_offers")
    op.drop_table("referral_offers")
    op.drop_table("referral_requests")
    for name in (
        "referral_membership_kind",
        "referral_customer_decision",
        "referral_homeowner_plan",
        "referral_offer_status",
        "referral_request_status",
    ):
        op.execute(f"DROP TYPE IF EXISTS {name}")
