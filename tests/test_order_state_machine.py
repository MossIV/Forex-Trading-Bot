"""The order execution state machine.

Event shapes below are copied from a **real** response captured off the demo, so the
sequences are ones the server actually produces rather than ones invented to fit the code.

The bug being fixed: the adapter awaited a single execution event and treated anything that
was not a rejection as a fill. But `ORDER_ACCEPTED` (2) means "passed validation", and on
every market order it arrives *first*, carrying `price = 0.0` because nothing has filled
yet. The adapter then raised `ValueError: a successful OrderResult must carry ticket and
fill_price` — from inside a path that believed it had succeeded.
"""

from __future__ import annotations

import pytest

from broker.openapi_adapter import ExecutionType, _OrderTracker
from core.contracts import OrderResult, OrderStatus

DIGITS = 5
LOT_SIZE = 10_000_000
CLIENT_ID = "test-order-1"


def tracker() -> _OrderTracker:
    return _OrderTracker(
        client_order_id=CLIENT_ID, requested_volume=100_000,
        lot_size=LOT_SIZE, digits=DIGITS, requested_size=0.01,
    )


def accepted_event(order_id=30377429, position_id=39579531) -> dict:
    """Verbatim shape of the real ORDER_ACCEPTED event."""
    return {
        "executionType": ExecutionType.ORDER_ACCEPTED,
        "order": {"orderId": order_id, "orderStatus": 1, "executedVolume": 0,
                  "clientOrderId": CLIENT_ID},
        "position": {"positionId": position_id, "positionStatus": 3, "price": 0.0,
                     "volume": 0},
    }


def filled_event(order_id=30377429, position_id=39579531, price=1.12243,
                 executed=100_000) -> dict:
    return {
        "executionType": ExecutionType.ORDER_FILLED,
        "order": {"orderId": order_id, "orderStatus": 2, "executedVolume": executed,
                  "clientOrderId": CLIENT_ID},
        "position": {"positionId": position_id, "positionStatus": 1,
                     "price": price},
        "deal": {"dealId": 99, "executionPrice": price},
    }


# --------------------------------------------------------------------------- #
# The sequences that actually occur
# --------------------------------------------------------------------------- #

class TestTheRealSequence:
    def test_accepted_then_filled_is_a_fill(self):
        t = tracker()
        assert t.observe(accepted_event())
        assert not t.terminal, "ORDER_ACCEPTED is not terminal — the fill comes later"
        assert t.observe(filled_event())
        assert t.terminal
        result = t.to_result()
        assert result.success and result.status is OrderStatus.FILLED

    def test_the_fill_price_comes_from_the_filled_event_not_the_acceptance(self):
        t = tracker()
        t.observe(accepted_event())
        assert t.fill_price is None, "no fill has happened at acceptance"
        t.observe(filled_event(price=1.12243))
        assert t.to_result().fill_price == pytest.approx(1.12243)

    def test_a_zero_price_in_the_acceptance_is_not_read_as_a_price(self):
        # The acceptance event carries price = 0.0. Treating a zero as a price gives a
        # plausible-looking tiny value rather than the absence of one, which is exactly
        # the shape of the 1e-05 bug seen in position parsing.
        t = tracker()
        t.observe(accepted_event())
        assert t.fill_price is None

    def test_the_ticket_is_known_from_the_acceptance_onward(self):
        t = tracker()
        t.observe(accepted_event(position_id=39579531))
        assert t.ticket == 39579531

    def test_filled_size_reflects_the_executed_volume(self):
        t = tracker()
        t.observe(accepted_event())
        t.observe(filled_event(executed=100_000))
        assert t.to_result().filled_size == pytest.approx(0.01)


class TestAcceptedButNotFilled:
    def test_an_accepted_order_with_no_fill_is_NOT_a_failure_and_NOT_a_success(self):
        t = tracker()
        t.observe(accepted_event())
        result = t.to_result()
        assert not result.success
        assert result.status is OrderStatus.ACCEPTED
        assert not result.status.is_terminal
        assert result.status.needs_reconciliation
        assert result.ticket is not None

    def test_the_reason_says_do_not_resubmit(self):
        """The dangerous mistake here is retrying into a double fill."""
        t = tracker()
        t.observe(accepted_event())
        assert "do NOT resubmit" in (t.to_result().error_msg or "")

    def test_no_events_at_all_is_a_timeout_not_a_rejection(self):
        # Nothing was heard, so the order may or may not exist. Reporting failure would be
        # a claim we cannot support.
        result = tracker().to_result()
        assert result.status is OrderStatus.TIMEOUT
        assert result.status.needs_reconciliation

    def test_a_fill_with_no_readable_price_is_not_reported_as_success(self):
        t = tracker()
        body = {
            "executionType": ExecutionType.ORDER_FILLED,
            "order": {"orderId": 1, "executedVolume": 100_000, "clientOrderId": CLIENT_ID},
            "position": {"positionId": 5, "price": 0.0},
        }
        t.observe(body)
        result = t.to_result()
        assert not result.success
        assert result.status.needs_reconciliation
        assert "no readable fill price" in (result.error_msg or "")


class TestTerminalFailures:
    @pytest.mark.parametrize("execution_type,expected", [
        (ExecutionType.ORDER_REJECTED, OrderStatus.REJECTED),
        (ExecutionType.ORDER_CANCELLED, OrderStatus.CANCELLED),
        (ExecutionType.ORDER_EXPIRED, OrderStatus.EXPIRED),
    ])
    def test_terminal_failures_map_to_statuses(self, execution_type, expected):
        t = tracker()
        t.observe({"executionType": execution_type,
                   "order": {"orderId": 1, "clientOrderId": CLIENT_ID}})
        assert t.terminal
        result = t.to_result()
        assert not result.success and result.status is expected

    def test_a_rejection_surfaces_the_server_error_code(self):
        t = tracker()
        t.observe({"executionType": ExecutionType.ORDER_REJECTED,
                   "errorCode": "NOT_ENOUGH_MONEY",
                   "order": {"orderId": 1, "clientOrderId": CLIENT_ID}})
        assert "NOT_ENOUGH_MONEY" in (t.to_result().error_msg or "")

    def test_the_error_code_is_kept_as_text_not_hashed(self):
        # The old code stored `hash(str(error_code))`, which turned a readable server
        # reason into an integer nobody could act on.
        t = tracker()
        t.observe({"executionType": ExecutionType.ORDER_REJECTED,
                   "errorCode": "MARKET_CLOSED",
                   "order": {"orderId": 1, "clientOrderId": CLIENT_ID}})
        result = t.to_result()
        assert "MARKET_CLOSED" in (result.error_msg or "")
        assert result.error_code is None, "the code belongs in the message, not as a hash"


class TestPartialFills:
    def test_a_partial_is_not_terminal(self):
        t = tracker()
        t.observe(accepted_event())
        t.observe({"executionType": ExecutionType.ORDER_PARTIAL_FILL,
                   "order": {"orderId": 30377429, "executedVolume": 40_000,
                             "clientOrderId": CLIENT_ID},
                   "position": {"positionId": 39579531, "price": 1.12243}})
        assert not t.terminal
        assert t.status is OrderStatus.PARTIAL
        assert t.to_result().filled_size == pytest.approx(0.004)

    def test_partials_accumulate_but_a_full_fill_supersedes_them(self):
        t = tracker()
        t.observe(accepted_event())
        for _ in range(2):
            t.observe({"executionType": ExecutionType.ORDER_PARTIAL_FILL,
                       "order": {"orderId": 30377429, "executedVolume": 40_000,
                                 "clientOrderId": CLIENT_ID}})
        assert t.filled_volume == 80_000
        t.observe(filled_event(executed=100_000))
        assert t.status is OrderStatus.FILLED
        assert t.to_result().filled_size == pytest.approx(0.01)


class TestEventRouting:
    def test_a_cashflow_event_is_not_an_order_event(self):
        # SWAP / DEPOSIT_WITHDRAW / BONUS are execution events too, and adopting one as
        # our order would be a silent mis-attribution.
        t = tracker()
        assert t.observe({"executionType": 9, "isServerEvent": True}) is False
        assert t.observe({"executionType": 10}) is False
        assert t.observe({"executionType": 12}) is False
        assert t.events_seen == 0

    def test_another_orders_event_is_not_adopted(self):
        t = tracker()
        t.observe(accepted_event(order_id=111))
        other = filled_event(order_id=222)
        other["order"]["clientOrderId"] = "someone-else"
        assert t.observe(other) is False
        assert t.status is OrderStatus.ACCEPTED, "our order must not inherit another's fill"

    def test_client_order_id_wins_over_order_id(self):
        t = tracker()
        mismatched = {"executionType": ExecutionType.ORDER_FILLED,
                      "order": {"orderId": 999, "clientOrderId": CLIENT_ID,
                                "executedVolume": 100_000},
                      "deal": {"executionPrice": 1.1}}
        assert t.observe(mismatched) is True

    def test_an_order_less_event_cannot_adopt_an_unstarted_tracker(self):
        t = tracker()
        assert t.observe({"executionType": ExecutionType.ORDER_FILLED,
                          "order": {}, "position": {}}) is False

    def test_replaced_is_not_terminal(self):
        t = tracker()
        t.observe(accepted_event())
        t.observe({"executionType": ExecutionType.ORDER_REPLACED,
                   "order": {"orderId": 30377429, "clientOrderId": CLIENT_ID}})
        assert not t.terminal


# --------------------------------------------------------------------------- #
# The contract itself
# --------------------------------------------------------------------------- #

class TestOrderResultContract:
    def test_success_is_true_only_for_a_full_fill(self):
        with pytest.raises(ValueError, match="contradicts status"):
            OrderResult(client_order_id="x", success=True, status=OrderStatus.ACCEPTED,
                        ticket=1)

    def test_a_filled_result_needs_both_ticket_and_price(self):
        with pytest.raises(ValueError, match="must carry ticket and fill_price"):
            OrderResult(client_order_id="x", success=True, status=OrderStatus.FILLED,
                        ticket=1, fill_price=None)

    def test_an_accepted_result_needs_a_ticket_but_not_a_price(self):
        result = OrderResult(client_order_id="x", success=False, status=OrderStatus.ACCEPTED,
                             ticket=7, error_msg="accepted, awaiting fill")
        assert result.ticket == 7 and result.fill_price is None

    def test_an_accepted_result_without_a_ticket_is_refused(self):
        with pytest.raises(ValueError, match="must carry a ticket"):
            OrderResult(client_order_id="x", success=False, status=OrderStatus.ACCEPTED,
                        error_msg="accepted")

    @pytest.mark.parametrize("status", [OrderStatus.REJECTED, OrderStatus.CANCELLED,
                                        OrderStatus.EXPIRED, OrderStatus.TIMEOUT,
                                        OrderStatus.UNKNOWN])
    def test_failure_states_need_a_reason(self, status):
        with pytest.raises(ValueError, match="must carry error_msg"):
            OrderResult(client_order_id="x", success=False, status=status)

    def test_only_accepted_partial_and_timeout_need_reconciliation(self):
        assert OrderStatus.ACCEPTED.needs_reconciliation
        assert OrderStatus.PARTIAL.needs_reconciliation
        assert OrderStatus.TIMEOUT.needs_reconciliation
        assert not OrderStatus.FILLED.needs_reconciliation
        assert not OrderStatus.REJECTED.needs_reconciliation

    def test_terminal_flags(self):
        assert OrderStatus.FILLED.is_terminal and OrderStatus.REJECTED.is_terminal
        assert not OrderStatus.ACCEPTED.is_terminal
        assert not OrderStatus.PARTIAL.is_terminal
