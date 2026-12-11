"""Pure referral-marketplace rules (no database, no I/O).

Referral mode offers one homeowner request to ONE professional at a time. The
professional accepts or declines inside a response window; the homeowner then
accepts the introduction; contact details are released; and only a verified
connection makes BREERO's customer fee collectible.

Everything here is deterministic for identical inputs so operations staff can
explain every decision, and so manual dispatch and automated dispatch apply the
same rules (missions M26-M30).
"""

from __future__ import annotations

import enum
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal

# ---------------------------------------------------------------------------
# Enumerations
# ---------------------------------------------------------------------------


class ReferralRequestStatus(str, enum.Enum):
    QUALIFIED = "QUALIFIED"
    OFFERING = "OFFERING"
    PRO_ACCEPTED = "PRO_ACCEPTED"
    CUSTOMER_ACCEPTED = "CUSTOMER_ACCEPTED"
    CONNECTED = "CONNECTED"
    ESCALATED = "ESCALATED"
    WAITLISTED = "WAITLISTED"
    CANCELLED = "CANCELLED"


OPEN_REQUEST_STATUSES = frozenset(
    {
        ReferralRequestStatus.QUALIFIED,
        ReferralRequestStatus.OFFERING,
        ReferralRequestStatus.PRO_ACCEPTED,
        ReferralRequestStatus.CUSTOMER_ACCEPTED,
        ReferralRequestStatus.ESCALATED,
    }
)


class ReferralOfferStatus(str, enum.Enum):
    PENDING = "PENDING"
    ACCEPTED = "ACCEPTED"
    DECLINED = "DECLINED"
    EXPIRED = "EXPIRED"
    REVOKED = "REVOKED"


# An offer in one of these states reserves the request for that professional.
ACTIVE_OFFER_STATUSES = frozenset({ReferralOfferStatus.PENDING, ReferralOfferStatus.ACCEPTED})


class OfferAction(str, enum.Enum):
    ACCEPT = "ACCEPT"
    DECLINE = "DECLINE"


class MembershipKind(str, enum.Enum):
    """How a professional pays BREERO."""

    MONTHLY = "MONTHLY"  # $299 per month
    LEAD_PACK = "LEAD_PACK"  # $299 for a pack of 3 leads


class HomeownerPlan(str, enum.Enum):
    PER_MATCH = "PER_MATCH"  # $50 per verified match
    MEMBERSHIP = "MEMBERSHIP"  # $150 per month, matches included


class IneligibilityReason(str, enum.Enum):
    MEMBERSHIP_INACTIVE = "MEMBERSHIP_INACTIVE"
    NO_LEAD_CREDITS = "NO_LEAD_CREDITS"
    NOT_APPROVED = "NOT_APPROVED"
    SUSPENDED = "SUSPENDED"
    TRADE_MISMATCH = "TRADE_MISMATCH"
    OUTSIDE_TERRITORY = "OUTSIDE_TERRITORY"
    INSURANCE_INVALID = "INSURANCE_INVALID"
    LICENSE_INVALID = "LICENSE_INVALID"
    NOT_ACCEPTING_REFERRALS = "NOT_ACCEPTING_REFERRALS"
    CAPACITY_REACHED = "CAPACITY_REACHED"
    BELOW_MINIMUM_PROJECT_VALUE = "BELOW_MINIMUM_PROJECT_VALUE"
    PREVIOUSLY_OFFERED = "PREVIOUSLY_OFFERED"
    PREVIOUSLY_REJECTED = "PREVIOUSLY_REJECTED"
    TOO_FAR = "TOO_FAR"


class ReferralRuleError(ValueError):
    """A referral action that the business rules do not allow."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class StaleOfferError(ReferralRuleError):
    """An old link or a replayed response tried to act on a closed offer."""


# ---------------------------------------------------------------------------
# Versioned business rules (mission M05)
# ---------------------------------------------------------------------------

DEFAULT_WEIGHTS: Mapping[str, int] = {
    "trade": 25,
    "location": 20,
    "availability": 20,
    "reviews": 15,
    "response": 10,
    "reliability": 5,
    "fairness": 5,
}


@dataclass(frozen=True)
class ReferralRules:
    version: str = "2026-12-11.1"
    response_window: timedelta = timedelta(minutes=15)
    max_offer_attempts: int = 10
    weights: Mapping[str, int] = field(default_factory=lambda: dict(DEFAULT_WEIGHTS))
    # New professionals start here instead of at zero (M27).
    new_professional_score: int = 80
    minimum_reviews_for_rating: int = 3
    # A connection is billable only after the two sides actually talked (M30).
    require_confirmed_contact: bool = True
    homeowner_per_match_fee: Decimal = Decimal("50.00")
    homeowner_membership_monthly: Decimal = Decimal("150.00")
    professional_monthly_membership: Decimal = Decimal("299.00")
    professional_lead_pack_price: Decimal = Decimal("299.00")
    professional_lead_pack_size: int = 3

    def __post_init__(self) -> None:
        if sum(self.weights.values()) != 100:
            raise ValueError("ranking weights must total 100")
        if self.response_window <= timedelta(0):
            raise ValueError("response window must be positive")


DEFAULT_RULES = ReferralRules()


# ---------------------------------------------------------------------------
# Snapshots used by eligibility and ranking
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ProfessionalSnapshot:
    professional_id: uuid.UUID
    approval_status: str
    membership_kind: MembershipKind | None
    membership_active: bool
    trades: frozenset[str]
    zip_codes: frozenset[str]
    specialties: frozenset[str] = frozenset()
    lead_credits_remaining: int = 0
    suspended: bool = False
    accepting_referrals: bool = True
    insurance_expires_on: date | None = None
    license_expires_on: date | None = None
    open_referrals: int = 0
    max_open_referrals: int = 5
    referrals_today: int = 0
    max_daily_referrals: int = 5
    minimum_project_value: Decimal | None = None
    distance_miles: float | None = None
    max_travel_miles: float | None = None
    review_average: float | None = None  # 0-5 stars
    review_count: int = 0
    response_rate: float | None = None  # 0-1, None when no history
    completion_rate: float | None = None  # 0-1, None when no history
    referrals_last_30_days: int = 0


@dataclass(frozen=True)
class RequestSnapshot:
    request_id: uuid.UUID
    trade: str
    zip_code: str
    specialty: str | None = None
    estimated_budget: Decimal | None = None
    insurance_required: bool = True
    license_required: bool = False
    previously_offered_ids: frozenset[uuid.UUID] = frozenset()
    rejected_by_customer_ids: frozenset[uuid.UUID] = frozenset()


@dataclass(frozen=True)
class EligibilityResult:
    professional_id: uuid.UUID
    reasons: tuple[IneligibilityReason, ...]

    @property
    def eligible(self) -> bool:
        return not self.reasons


@dataclass(frozen=True)
class ScoreBreakdown:
    components: Mapping[str, int]  # each 0-100
    total: Decimal  # weighted, 0-100, two decimals


@dataclass(frozen=True)
class RankedCandidate:
    professional_id: uuid.UUID
    score: ScoreBreakdown


def normalize_zip(value: str) -> str:
    digits = "".join(ch for ch in value if ch.isdigit())
    return digits[:5]


def normalize_trade(value: str) -> str:
    return value.strip().lower().replace("&", "and").replace(" ", "-")


# ---------------------------------------------------------------------------
# Mission M26: mandatory eligibility before any ranking
# ---------------------------------------------------------------------------


def check_eligibility(
    professional: ProfessionalSnapshot,
    request: RequestSnapshot,
    today: date,
) -> EligibilityResult:
    reasons: list[IneligibilityReason] = []
    if not professional.membership_active or professional.membership_kind is None:
        reasons.append(IneligibilityReason.MEMBERSHIP_INACTIVE)
    elif (
        professional.membership_kind is MembershipKind.LEAD_PACK
        and professional.lead_credits_remaining <= 0
    ):
        reasons.append(IneligibilityReason.NO_LEAD_CREDITS)
    if professional.approval_status != "APPROVED":
        reasons.append(IneligibilityReason.NOT_APPROVED)
    if professional.suspended:
        reasons.append(IneligibilityReason.SUSPENDED)
    if normalize_trade(request.trade) not in {normalize_trade(t) for t in professional.trades}:
        reasons.append(IneligibilityReason.TRADE_MISMATCH)
    if normalize_zip(request.zip_code) not in {normalize_zip(z) for z in professional.zip_codes}:
        reasons.append(IneligibilityReason.OUTSIDE_TERRITORY)
    if request.insurance_required and (
        professional.insurance_expires_on is None or professional.insurance_expires_on < today
    ):
        reasons.append(IneligibilityReason.INSURANCE_INVALID)
    if request.license_required and (
        professional.license_expires_on is None or professional.license_expires_on < today
    ):
        reasons.append(IneligibilityReason.LICENSE_INVALID)
    if not professional.accepting_referrals:
        reasons.append(IneligibilityReason.NOT_ACCEPTING_REFERRALS)
    if (
        professional.open_referrals >= professional.max_open_referrals
        or professional.referrals_today >= professional.max_daily_referrals
    ):
        reasons.append(IneligibilityReason.CAPACITY_REACHED)
    if (
        professional.minimum_project_value is not None
        and request.estimated_budget is not None
        and request.estimated_budget < professional.minimum_project_value
    ):
        reasons.append(IneligibilityReason.BELOW_MINIMUM_PROJECT_VALUE)
    if (
        professional.max_travel_miles is not None
        and professional.distance_miles is not None
        and professional.distance_miles > professional.max_travel_miles
    ):
        reasons.append(IneligibilityReason.TOO_FAR)
    if professional.professional_id in request.previously_offered_ids:
        reasons.append(IneligibilityReason.PREVIOUSLY_OFFERED)
    if professional.professional_id in request.rejected_by_customer_ids:
        reasons.append(IneligibilityReason.PREVIOUSLY_REJECTED)
    return EligibilityResult(professional.professional_id, tuple(reasons))


# ---------------------------------------------------------------------------
# Mission M27: deterministic, explainable ranking
# ---------------------------------------------------------------------------


def _pct(value: float) -> int:
    return max(0, min(100, round(value * 100)))


def score_professional(
    professional: ProfessionalSnapshot,
    request: RequestSnapshot,
    *,
    busiest_recent_volume: int,
    rules: ReferralRules = DEFAULT_RULES,
) -> ScoreBreakdown:
    trade = 70
    if request.specialty is None:
        trade = 100
    elif normalize_trade(request.specialty) in {
        normalize_trade(s) for s in professional.specialties
    }:
        trade = 100

    if professional.distance_miles is None:
        location = 75  # ZIP is covered but distance is unknown
    else:
        reach = professional.max_travel_miles or 50.0
        location = _pct(1 - min(professional.distance_miles, reach) / max(reach, 1.0) * 0.6)

    open_share = professional.open_referrals / max(professional.max_open_referrals, 1)
    daily_share = professional.referrals_today / max(professional.max_daily_referrals, 1)
    availability = _pct(1 - max(open_share, daily_share))

    if (
        professional.review_average is None
        or professional.review_count < rules.minimum_reviews_for_rating
    ):
        reviews = rules.new_professional_score
    else:
        reviews = _pct(professional.review_average / 5)

    response = (
        rules.new_professional_score
        if professional.response_rate is None
        else _pct(professional.response_rate)
    )
    reliability = (
        rules.new_professional_score
        if professional.completion_rate is None
        else _pct(professional.completion_rate)
    )
    if busiest_recent_volume <= 0:
        fairness = 100
    else:
        fairness = _pct(1 - professional.referrals_last_30_days / busiest_recent_volume)

    components = {
        "trade": trade,
        "location": location,
        "availability": availability,
        "reviews": reviews,
        "response": response,
        "reliability": reliability,
        "fairness": fairness,
    }
    weighted = sum(Decimal(components[name] * weight) for name, weight in rules.weights.items())
    total = (weighted / Decimal(100)).quantize(Decimal("0.01"))
    return ScoreBreakdown(components=components, total=total)


def rank_candidates(
    professionals: Iterable[ProfessionalSnapshot],
    request: RequestSnapshot,
    today: date,
    *,
    rules: ReferralRules = DEFAULT_RULES,
) -> tuple[list[RankedCandidate], list[EligibilityResult]]:
    """Return (ranked eligible candidates, excluded professionals with reasons)."""

    pool = list(professionals)
    results = [check_eligibility(p, request, today) for p in pool]
    eligible = [p for p, r in zip(pool, results, strict=True) if r.eligible]
    excluded = [r for r in results if not r.eligible]
    busiest = max((p.referrals_last_30_days for p in eligible), default=0)
    ranked = [
        RankedCandidate(
            p.professional_id,
            score_professional(p, request, busiest_recent_volume=busiest, rules=rules),
        )
        for p in eligible
    ]
    ranked.sort(key=lambda c: (-c.score.total, str(c.professional_id)))
    return ranked, excluded


# ---------------------------------------------------------------------------
# Missions M28-M29: exclusive offers, expiry and stale links
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OfferState:
    offer_id: uuid.UUID
    request_id: uuid.UUID
    professional_id: uuid.UUID
    status: ReferralOfferStatus
    expires_at: datetime


def offer_expires_at(created_at: datetime, rules: ReferralRules = DEFAULT_RULES) -> datetime:
    if created_at.tzinfo is None:
        raise ValueError("offer times must be timezone-aware")
    return created_at + rules.response_window


def effective_offer_status(offer: OfferState, now: datetime) -> ReferralOfferStatus:
    """A pending offer past its deadline is expired even before the sweeper runs."""

    if offer.status is ReferralOfferStatus.PENDING and now >= offer.expires_at:
        return ReferralOfferStatus.EXPIRED
    return offer.status


def resolve_offer_response(
    offer: OfferState,
    *,
    professional_id: uuid.UUID,
    action: OfferAction,
    now: datetime,
    request_status: ReferralRequestStatus,
) -> ReferralOfferStatus:
    """Validate a professional's response against the CURRENT offer state.

    An expired, revoked or already-answered offer can never be re-activated by
    an old link; the same answer repeated is reported as a stale replay.
    """

    if professional_id != offer.professional_id:
        raise ReferralRuleError("offer_not_found", "This referral was not offered to you.")
    current = effective_offer_status(offer, now)
    if current is not ReferralOfferStatus.PENDING:
        raise StaleOfferError(
            "offer_closed",
            f"This referral is no longer available (status {current.value}).",
        )
    if request_status is not ReferralRequestStatus.OFFERING:
        raise StaleOfferError("request_closed", "This customer request is no longer open.")
    return (
        ReferralOfferStatus.ACCEPTED
        if action is OfferAction.ACCEPT
        else ReferralOfferStatus.DECLINED
    )


class NextStep(str, enum.Enum):
    OFFER_NEXT_PROFESSIONAL = "OFFER_NEXT_PROFESSIONAL"
    ESCALATE_TO_DISPATCH = "ESCALATE_TO_DISPATCH"
    WAIT_FOR_CUSTOMER = "WAIT_FOR_CUSTOMER"
    CLOSE_REQUEST = "CLOSE_REQUEST"


class ReferralEvent(str, enum.Enum):
    PRO_ACCEPTED = "PRO_ACCEPTED"
    PRO_DECLINED = "PRO_DECLINED"
    PRO_TIMED_OUT = "PRO_TIMED_OUT"
    CUSTOMER_REJECTED_PRO = "CUSTOMER_REJECTED_PRO"
    PRO_CANCELLED = "PRO_CANCELLED"
    PRO_NO_CONTACT = "PRO_NO_CONTACT"
    PRO_BECAME_INELIGIBLE = "PRO_BECAME_INELIGIBLE"
    CUSTOMER_WITHDREW = "CUSTOMER_WITHDREW"


def next_step(
    event: ReferralEvent,
    *,
    attempts_made: int,
    candidates_remaining: int,
    rules: ReferralRules = DEFAULT_RULES,
) -> NextStep:
    """The single-referral distribution table (plan section 9, mission M29)."""

    if event is ReferralEvent.CUSTOMER_WITHDREW:
        return NextStep.CLOSE_REQUEST
    if event is ReferralEvent.PRO_ACCEPTED:
        return NextStep.WAIT_FOR_CUSTOMER
    if attempts_made >= rules.max_offer_attempts or candidates_remaining <= 0:
        return NextStep.ESCALATE_TO_DISPATCH
    return NextStep.OFFER_NEXT_PROFESSIONAL


# ---------------------------------------------------------------------------
# Mission M30 and M32: verified connection and fee eligibility
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ConnectionFacts:
    professional_accepted: bool
    customer_accepted: bool
    contact_released: bool
    contact_confirmed: bool  # both sides confirmed they actually spoke
    already_billed: bool = False


def connection_verified(facts: ConnectionFacts, rules: ReferralRules = DEFAULT_RULES) -> bool:
    base = facts.professional_accepted and facts.customer_accepted and facts.contact_released
    if rules.require_confirmed_contact:
        return base and facts.contact_confirmed
    return base


def customer_fee_due(
    facts: ConnectionFacts,
    *,
    homeowner_plan: HomeownerPlan,
    agreed_fee: Decimal,
    rules: ReferralRules = DEFAULT_RULES,
) -> Decimal:
    """Fee that becomes collectible now. Never more than the fee agreed at intake.

    Replacing a professional never adds a second fee: the fee belongs to the
    request, and ``already_billed`` stays true for every later attempt.
    """

    if agreed_fee < 0:
        raise ValueError("agreed fee cannot be negative")
    if facts.already_billed or not connection_verified(facts, rules):
        return Decimal("0.00")
    if homeowner_plan is HomeownerPlan.MEMBERSHIP:
        return Decimal("0.00")
    return agreed_fee.quantize(Decimal("0.01"))


def lead_credit_to_consume(
    membership_kind: MembershipKind | None,
    facts: ConnectionFacts,
    rules: ReferralRules = DEFAULT_RULES,
) -> int:
    """Lead-pack professionals spend one credit per verified connection only."""

    if membership_kind is not MembershipKind.LEAD_PACK or facts.already_billed:
        return 0
    return 1 if connection_verified(facts, rules) else 0
