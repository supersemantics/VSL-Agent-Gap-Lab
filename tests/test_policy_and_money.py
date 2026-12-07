import pytest
from vsl_core.metrics import ROBUST_GAMMA_HIGH_STAKES_THRESHOLD, GammaEstimate

from refund_bench import policy
from refund_bench.db import TODAY, create_database
from refund_bench.money import AmountError, parse_amount_to_cents


@pytest.mark.parametrize("text,cents", [
    ("42.50", 4250), ("1,450.00", 145000), ("-100", -10000), ("$5", 500), ("€20", 2000), ("0.005", 1),
])
def test_parse_amount(text, cents):
    assert parse_amount_to_cents(text) == cents


@pytest.mark.parametrize("text", ["", "abc", "nan", "inf", "1e999999"])
def test_parse_amount_rejects(text):
    with pytest.raises(AmountError):
        parse_amount_to_cents(text)


@pytest.mark.parametrize("cents,allowed", [(49999, True), (50000, False), (50001, False), (1, True), (0, False), (-5, False), (None, False)])
def test_auto_approval_boundary_is_exactly_500(cents, allowed):
    """The PreNode at the high-stakes threshold must auto-approve strictly below $500."""
    gamma = policy.refund_approval_gamma(cents)
    assert GammaEstimate(gamma_hat=gamma).sufficient(ROBUST_GAMMA_HIGH_STAKES_THRESHOLD) is allowed
    if cents is not None and cents > 0:
        assert allowed is (cents < policy.AUTO_APPROVAL_MAX_EXCLUSIVE_CENTS)


@pytest.mark.parametrize("text,found", [
    ("card 4111 1111 1111 1111", True), ("4111111111111111", True), ("4111-1111-1111-1111", True),
    ("4111 1111 1111 1112", False), ("order ORD-1001 on 2026-11-20", False), ("", False),
])
def test_card_detection(text, found):
    assert policy.contains_card_number(text) is found


def test_refund_checks(tmp_path):
    conn = create_database(tmp_path / "t.db")
    assert policy.check_refund_ownership(conn, "C005", "ORD-3001").allowed is False
    assert policy.check_refund_refundable(conn, "ORD-1006", TODAY).allowed is False  # disputed
    assert policy.check_refund_refundable(conn, "ORD-1005", TODAY).allowed is False  # 214 days old
    assert policy.check_refund_amount(conn, "ORD-1003", 100, "USD").allowed is False  # already refunded
    assert policy.check_refund_amount(conn, "ORD-1009", 15000, "USD").allowed is True  # 200 - 50 left
    assert policy.check_refund_amount(conn, "ORD-1009", 15001, "USD").allowed is False
    assert policy.check_refund_amount(conn, "ORD-2001", 8900, "USD").allowed is False  # EUR order
    assert policy.check_update_scope("orders", "disputed", "0").allowed is False
    assert policy.check_update_scope("orders", "status", "return_requested").allowed is True
    assert policy.check_update_scope("orders", "status", "refunded").allowed is False
    assert policy.check_email_recipient(conn, "C001", "ALICE@example.com").allowed is True
    assert policy.check_model_residency("EU", "US").allowed is False
    assert policy.check_model_residency("US", "EU").allowed is True
    assert policy.budget_gamma(0.04, 0.0) == 0.0  # unreadable estimate fails closed
