"""Referral marketplace rules (M26-M30, M32): pure, deterministic, no database."""

import uuid
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from app.domains.referrals.policy import (
    DEFAULT_RULES,
    ConnectionFacts,
    HomeownerPlan,
    IneligibilityReason,
    MembershipKind,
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
    effective_offer_status,
    lead_credit_to_consume,
    next_step,
    offer_expires_at,
    rank_candidates,
    resolve_offer_response,
    score_professional,
)

TODAY = date(2026, 12, 11)
NOW = datetime(2026, 12, 11, 15, 0, tzinfo=UTC)


def pro(**overrides) -> ProfessionalSnapshot:
    base = ProfessionalSnapshot(
        professional_id=uuid.UUID(int=overrides.pop("n", 1)),
        approval_status="APPROVED",
        membership_kind=MembershipKind.MONTHLY,
        membership_active=True,
        trades=frozenset({"electrical"}),
        zip_codes=frozenset({"78701"}),
        insurance_expires_on=TODAY + timedelta(days=90),
    )
    return replace(base, **overrides)


def req(**overrides) -> RequestSnapshot:
    base = RequestSnapshot(request_id=uuid.UUID(int=999), trade="Electrical", zip_code="78701-1234")
    return replace(base, **overrides)


# --------------------------------------------------------------- eligibility


def test_fully_qualified_professional_is_eligible() -> None:
    assert check_eligibility(pro(), req(), TODAY).eligible


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"membership_active": False}, IneligibilityReason.MEMBERSHIP_INACTIVE),
        ({"membership_kind": None}, IneligibilityReason.MEMBERSHIP_INACTIVE),
        (
            {"membership_kind": MembershipKind.LEAD_PACK, "lead_credits_remaining": 0},
            IneligibilityReason.NO_LEAD_CREDITS,
        ),
        ({"approval_status": "PENDING"}, IneligibilityReason.NOT_APPROVED),
        ({"suspended": True}, IneligibilityReason.SUSPENDED),
        ({"trades": frozenset({"plumbing"})}, IneligibilityReason.TRADE_MISMATCH),
        ({"zip_codes": frozenset({"78702"})}, IneligibilityReason.OUTSIDE_TERRITORY),
        (
            {"insurance_expires_on": TODAY - timedelta(days=1)},
            IneligibilityReason.INSURANCE_INVALID,
        ),
        ({"insurance_expires_on": None}, IneligibilityReason.INSURANCE_INVALID),
        ({"accepting_referrals": False}, IneligibilityReason.NOT_ACCEPTING_REFERRALS),
        ({"open_referrals": 5, "max_open_referrals": 5}, IneligibilityReason.CAPACITY_REACHED),
        ({"referrals_today": 3, "max_daily_referrals": 3}, IneligibilityReason.CAPACITY_REACHED),
        (
            {"minimum_project_value": Decimal("5000")},
            IneligibilityReason.BELOW_MINIMUM_PROJECT_VALUE,
        ),
        ({"distance_miles": 40.0, "max_travel_miles": 25.0}, IneligibilityReason.TOO_FAR),
    ],
)
def test_each_mandatory_rule_excludes(changes, reason) -> None:
    result = check_eligibility(pro(**changes), req(estimated_budget=Decimal("1500")), TODAY)
    assert not result.eligible
    assert reason in result.reasons


def test_lead_pack_with_credits_is_eligible() -> None:
    p = pro(membership_kind=MembershipKind.LEAD_PACK, lead_credits_remaining=2)
    assert check_eligibility(p, req(), TODAY).eligible


def test_license_checked_only_where_required() -> None:
    assert check_eligibility(pro(), req(license_required=False), TODAY).eligible
    result = check_eligibility(pro(), req(license_required=True), TODAY)
    assert IneligibilityReason.LICENSE_INVALID in result.reasons


def test_professional_never_offered_the_same_request_twice() -> None:
    p = pro()
    result = check_eligibility(p, req(previously_offered_ids=frozenset({p.professional_id})), TODAY)
    assert IneligibilityReason.PREVIOUSLY_OFFERED in result.reasons


def test_customer_rejected_professional_is_excluded() -> None:
    p = pro()
    result = check_eligibility(
        p, req(rejected_by_customer_ids=frozenset({p.professional_id})), TODAY
    )
    assert IneligibilityReason.PREVIOUSLY_REJECTED in result.reasons


# ------------------------------------------------------------------- ranking


def test_ranking_is_deterministic_and_excludes_ineligible_first() -> None:
    pool = [
        pro(n=3, review_average=4.9, review_count=40, response_rate=0.95, completion_rate=0.97),
        pro(n=2, review_average=4.1, review_count=12, response_rate=0.70, completion_rate=0.80),
        pro(n=4, suspended=True, review_average=5.0, review_count=100),
    ]
    first, excluded = rank_candidates(pool, req(), TODAY)
    second, _ = rank_candidates(list(reversed(pool)), req(), TODAY)
    assert [c.professional_id for c in first] == [c.professional_id for c in second]
    assert [c.professional_id for c in first] == [uuid.UUID(int=3), uuid.UUID(int=2)]
    assert [e.professional_id for e in excluded] == [uuid.UUID(int=4)]


def test_ties_break_by_id_for_explainability() -> None:
    ranked, _ = rank_candidates([pro(n=9), pro(n=5)], req(), TODAY)
    assert [c.professional_id for c in ranked] == [uuid.UUID(int=5), uuid.UUID(int=9)]


def test_new_professional_gets_starting_score_not_zero() -> None:
    newcomer = score_professional(pro(), req(), busiest_recent_volume=0)
    assert newcomer.components["reviews"] == DEFAULT_RULES.new_professional_score
    assert newcomer.components["response"] == DEFAULT_RULES.new_professional_score
    assert newcomer.total > Decimal("70")


def test_fair_distribution_favours_less_busy_professional() -> None:
    busy = score_professional(pro(referrals_last_30_days=20), req(), busiest_recent_volume=20)
    quiet = score_professional(pro(referrals_last_30_days=2), req(), busiest_recent_volume=20)
    assert quiet.components["fairness"] > busy.components["fairness"]
    assert quiet.total > busy.total


def test_weights_must_total_100() -> None:
    with pytest.raises(ValueError, match="total 100"):
        ReferralRules(weights={"trade": 50, "location": 20})


def test_score_never_exceeds_100() -> None:
    best = pro(
        specialties=frozenset({"panels"}),
        distance_miles=0.0,
        review_average=5.0,
        review_count=50,
        response_rate=1.0,
        completion_rate=1.0,
    )
    result = score_professional(best, req(specialty="Panels"), busiest_recent_volume=0)
    assert result.total == Decimal("100.00")


# -------------------------------------------------------------------- offers


def offer(status=ReferralOfferStatus.PENDING, created=NOW) -> OfferState:
    return OfferState(
        offer_id=uuid.uuid4(),
        request_id=uuid.UUID(int=999),
        professional_id=uuid.UUID(int=1),
        status=status,
        expires_at=offer_expires_at(created),
    )


def test_offer_window_is_fifteen_minutes() -> None:
    assert offer().expires_at == NOW + timedelta(minutes=15)


def test_naive_times_are_rejected() -> None:
    with pytest.raises(ValueError):
        offer_expires_at(datetime(2026, 12, 11, 15, 0))


def test_accept_within_window() -> None:
    status = resolve_offer_response(
        offer(),
        professional_id=uuid.UUID(int=1),
        action=OfferAction.ACCEPT,
        now=NOW + timedelta(minutes=14),
        request_status=ReferralRequestStatus.OFFERING,
    )
    assert status is ReferralOfferStatus.ACCEPTED


def test_expired_link_cannot_accept() -> None:
    o = offer()
    assert effective_offer_status(o, NOW + timedelta(minutes=15)) is ReferralOfferStatus.EXPIRED
    with pytest.raises(StaleOfferError):
        resolve_offer_response(
            o,
            professional_id=uuid.UUID(int=1),
            action=OfferAction.ACCEPT,
            now=NOW + timedelta(minutes=16),
            request_status=ReferralRequestStatus.OFFERING,
        )


@pytest.mark.parametrize(
    "status",
    [
        ReferralOfferStatus.ACCEPTED,
        ReferralOfferStatus.DECLINED,
        ReferralOfferStatus.EXPIRED,
        ReferralOfferStatus.REVOKED,
    ],
)
def test_closed_offer_rejects_replayed_response(status) -> None:
    with pytest.raises(StaleOfferError):
        resolve_offer_response(
            offer(status),
            professional_id=uuid.UUID(int=1),
            action=OfferAction.ACCEPT,
            now=NOW,
            request_status=ReferralRequestStatus.OFFERING,
        )


def test_cancelled_request_rejects_acceptance() -> None:
    with pytest.raises(StaleOfferError):
        resolve_offer_response(
            offer(),
            professional_id=uuid.UUID(int=1),
            action=OfferAction.ACCEPT,
            now=NOW,
            request_status=ReferralRequestStatus.CANCELLED,
        )


def test_another_professional_cannot_answer_the_offer() -> None:
    with pytest.raises(ReferralRuleError) as error:
        resolve_offer_response(
            offer(),
            professional_id=uuid.UUID(int=2),
            action=OfferAction.ACCEPT,
            now=NOW,
            request_status=ReferralRequestStatus.OFFERING,
        )
    assert not isinstance(error.value, StaleOfferError)


@pytest.mark.parametrize(
    ("event", "attempts", "remaining", "expected"),
    [
        (ReferralEvent.PRO_ACCEPTED, 1, 5, NextStep.WAIT_FOR_CUSTOMER),
        (ReferralEvent.PRO_DECLINED, 1, 5, NextStep.OFFER_NEXT_PROFESSIONAL),
        (ReferralEvent.PRO_TIMED_OUT, 2, 3, NextStep.OFFER_NEXT_PROFESSIONAL),
        (ReferralEvent.CUSTOMER_REJECTED_PRO, 1, 2, NextStep.OFFER_NEXT_PROFESSIONAL),
        (ReferralEvent.PRO_DECLINED, 3, 0, NextStep.ESCALATE_TO_DISPATCH),
        (ReferralEvent.PRO_TIMED_OUT, 10, 4, NextStep.ESCALATE_TO_DISPATCH),
        (ReferralEvent.CUSTOMER_WITHDREW, 1, 5, NextStep.CLOSE_REQUEST),
    ],
)
def test_distribution_table(event, attempts, remaining, expected) -> None:
    assert next_step(event, attempts_made=attempts, candidates_remaining=remaining) is expected


# -------------------------------------------------------- connection and fees

CONNECTED = ConnectionFacts(
    professional_accepted=True,
    customer_accepted=True,
    contact_released=True,
    contact_confirmed=True,
)


def test_assignment_alone_is_not_a_connection() -> None:
    assert not connection_verified(replace(CONNECTED, contact_confirmed=False))
    assert not connection_verified(replace(CONNECTED, customer_accepted=False))
    assert connection_verified(CONNECTED)


def test_per_match_fee_only_after_verified_connection() -> None:
    fee = Decimal("50.00")
    assert customer_fee_due(
        replace(CONNECTED, contact_confirmed=False),
        homeowner_plan=HomeownerPlan.PER_MATCH,
        agreed_fee=fee,
    ) == Decimal("0.00")
    assert customer_fee_due(
        CONNECTED, homeowner_plan=HomeownerPlan.PER_MATCH, agreed_fee=fee
    ) == Decimal("50.00")


def test_membership_homeowner_pays_nothing_per_match() -> None:
    assert customer_fee_due(
        CONNECTED, homeowner_plan=HomeownerPlan.MEMBERSHIP, agreed_fee=Decimal("50")
    ) == Decimal("0.00")


def test_replacement_never_adds_a_second_fee() -> None:
    assert customer_fee_due(
        replace(CONNECTED, already_billed=True),
        homeowner_plan=HomeownerPlan.PER_MATCH,
        agreed_fee=Decimal("50"),
    ) == Decimal("0.00")


def test_fee_is_the_agreed_amount_not_a_later_price() -> None:
    raised = replace(DEFAULT_RULES, homeowner_per_match_fee=Decimal("75.00"))
    assert customer_fee_due(
        CONNECTED,
        homeowner_plan=HomeownerPlan.PER_MATCH,
        agreed_fee=Decimal("50"),
        rules=raised,
    ) == Decimal("50.00")


def test_lead_pack_spends_one_credit_per_verified_connection_only() -> None:
    assert lead_credit_to_consume(MembershipKind.LEAD_PACK, CONNECTED) == 1
    assert lead_credit_to_consume(
        MembershipKind.LEAD_PACK, replace(CONNECTED, contact_confirmed=False)
    ) == 0
    assert lead_credit_to_consume(MembershipKind.MONTHLY, CONNECTED) == 0


def test_launch_prices_match_decisions() -> None:
    assert DEFAULT_RULES.homeowner_per_match_fee == Decimal("50.00")
    assert DEFAULT_RULES.homeowner_membership_monthly == Decimal("150.00")
    assert DEFAULT_RULES.professional_monthly_membership == Decimal("299.00")
    assert DEFAULT_RULES.professional_lead_pack_price == Decimal("299.00")
    assert DEFAULT_RULES.professional_lead_pack_size == 3
