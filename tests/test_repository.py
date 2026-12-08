from datetime import datetime, timedelta, timezone

import pytest

from src.db.repository import Repository


@pytest.fixture
def repo(tmp_path):
    return Repository(db_path=str(tmp_path / "test.db"))


def test_dedupe_marks_and_checks_synced_orders(repo):
    assert repo.is_already_synced("tapsishop", "123") is False
    repo.mark_synced("tapsishop", "123", "deal-abc")
    assert repo.is_already_synced("tapsishop", "123") is True


def test_failure_tracking_increments_attempt_count(repo):
    repo.record_failure("digikala", "456", "timeout")
    repo.record_failure("digikala", "456", "timeout again")

    failures = repo.get_pending_failures()
    assert len(failures) == 1
    assert failures[0].attempt_count == 2
    assert failures[0].error_message == "timeout again"


def test_marking_synced_clears_a_prior_failure(repo):
    repo.record_failure("digikala", "456", "timeout")
    repo.mark_synced("digikala", "456", "deal-xyz")

    assert repo.get_pending_failures() == []


def test_sync_watermark_roundtrip(repo):
    assert repo.get_last_sync_time("tapsishop") is None

    now = datetime.now(timezone.utc)
    repo.set_last_sync_time("tapsishop", now)

    stored = repo.get_last_sync_time("tapsishop")
    assert stored == now


def test_shipment_watermark_roundtrip(repo):
    assert repo.get_last_shipment_id("digikala") is None

    repo.set_last_shipment_id("digikala", 42)
    assert repo.get_last_shipment_id("digikala") == 42


def test_notified_deals_dedup_roundtrip(repo):
    """See src/didar/deal_poller.py - this is the guard that stops a
    Deal from ever being sent to Telegram twice."""
    assert repo.is_deal_notified("deal-1") is False
    repo.mark_deal_notified("deal-1")
    assert repo.is_deal_notified("deal-1") is True


def test_marking_a_deal_notified_twice_does_not_raise(repo):
    repo.mark_deal_notified("deal-1")
    repo.mark_deal_notified("deal-1")  # INSERT OR IGNORE - must not raise
    assert repo.is_deal_notified("deal-1") is True


def test_deal_poll_watermark_roundtrip(repo):
    assert repo.get_deal_poll_watermark() is None

    now = datetime.now(timezone.utc)
    repo.set_deal_poll_watermark(now)
    assert repo.get_deal_poll_watermark() == now

    later = now + timedelta(minutes=2)
    repo.set_deal_poll_watermark(later)
    assert repo.get_deal_poll_watermark() == later

    repo.set_last_shipment_id("digikala", 99)
    assert repo.get_last_shipment_id("digikala") == 99


def test_shipment_watermark_is_scoped_per_platform(repo):
    repo.set_last_shipment_id("digikala", 10)
    assert repo.get_last_shipment_id("tapsishop") is None
    assert repo.get_last_shipment_id("digikala") == 10


def test_count_synced_since_only_counts_within_window(repo):
    repo.mark_synced("farazhonar", "1", "deal-1")

    since_far_future = datetime.now(timezone.utc) + timedelta(hours=1)
    since_recent_past = datetime.now(timezone.utc) - timedelta(hours=1)

    assert repo.count_synced_since("farazhonar", since_recent_past) == 1
    assert repo.count_synced_since("farazhonar", since_far_future) == 0


def test_count_pending_failures_is_scoped_per_source(repo):
    repo.record_failure("basalam", "1", "err")
    repo.record_failure("snappshop", "2", "err")

    assert repo.count_pending_failures("basalam") == 1
    assert repo.count_pending_failures("snappshop") == 1
    assert repo.count_pending_failures("digikala") == 0


# --- new_customer_stage_deals -----------------------------------------

def test_record_new_stage_deal_is_idempotent_on_deal_id(repo):
    now = datetime.now(timezone.utc)
    later = now + timedelta(minutes=5)

    repo.record_new_stage_deal("deal-1", "label-1", "کالای دیجیتال", 100000, now)
    # Same deal seen again on a later poll cycle: must not overwrite
    # entered_at or create a second row.
    repo.record_new_stage_deal("deal-1", "label-1", "کالای دیجیتال", 100000, later)

    rows = repo.get_new_stage_deals(since=now - timedelta(minutes=1))
    assert len(rows) == 1
    assert rows[0].deal_id == "deal-1"
    assert rows[0].entered_at == now.isoformat()


def test_get_new_stage_deals_filters_by_since_until_window(repo):
    base = datetime.now(timezone.utc)
    before = base - timedelta(days=2)
    inside = base - timedelta(hours=1)
    after = base + timedelta(days=2)

    repo.record_new_stage_deal("deal-before", None, None, None, before)
    repo.record_new_stage_deal("deal-inside", None, None, None, inside)
    repo.record_new_stage_deal("deal-after", None, None, None, after)

    rows = repo.get_new_stage_deals(since=base - timedelta(days=1), until=base + timedelta(days=1))
    ids = {row.deal_id for row in rows}
    assert ids == {"deal-inside"}


def test_get_new_stage_deals_since_is_inclusive_and_until_is_exclusive(repo):
    t0 = datetime.now(timezone.utc)
    t1 = t0 + timedelta(hours=1)

    repo.record_new_stage_deal("deal-at-since", None, None, None, t0)
    repo.record_new_stage_deal("deal-at-until", None, None, None, t1)

    rows = repo.get_new_stage_deals(since=t0, until=t1)
    ids = {row.deal_id for row in rows}
    # since boundary included, until boundary excluded
    assert ids == {"deal-at-since"}


def test_get_new_stage_deals_without_until_has_no_upper_bound(repo):
    now = datetime.now(timezone.utc)
    far_future = now + timedelta(days=365)

    repo.record_new_stage_deal("deal-now", None, None, None, now)
    repo.record_new_stage_deal("deal-far-future", None, None, None, far_future)

    rows = repo.get_new_stage_deals(since=now)
    ids = {row.deal_id for row in rows}
    assert ids == {"deal-now", "deal-far-future"}


def test_new_stage_deals_never_exposes_a_delete_or_reset_method(repo):
    """Architectural invariant from the design prompt: no row in this
    table is ever removed or reset - every report period is just a
    since/until filter over the same ever-growing table."""
    assert not hasattr(repo, "delete_new_stage_deal")
    assert not hasattr(repo, "reset_new_stage_deals")
    assert not hasattr(repo, "clear_new_stage_deals")

# --- Digikala FBD ("ارسال به انبار دیجی‌کالا") dedup guard (2026-09) -------
# New table, new methods - none of the tests above change. See
# synced_warehouse_shipments in repository.py's module docstring (item 12).


def test_warehouse_shipment_dedupe_marks_and_checks(repo):
    assert repo.is_warehouse_shipment_synced("digikala_warehouse", "55123") is False
    repo.mark_warehouse_shipment_synced("digikala_warehouse", "55123", "deal-abc")
    assert repo.is_warehouse_shipment_synced("digikala_warehouse", "55123") is True


def test_warehouse_shipment_dedupe_is_scoped_per_source_and_id(repo):
    repo.mark_warehouse_shipment_synced("digikala_warehouse", "55123", "deal-abc")

    assert repo.is_warehouse_shipment_synced("digikala_warehouse", "55124") is False
    assert repo.is_warehouse_shipment_synced("digikala2_warehouse", "55123") is False


def test_marking_a_warehouse_shipment_twice_keeps_the_first_deal_id(repo):
    """INSERT OR IGNORE: two poll cycles racing on the same item must be
    a harmless no-op, not an error and not an overwrite."""
    repo.mark_warehouse_shipment_synced("digikala_warehouse", "55123", "deal-first")
    repo.mark_warehouse_shipment_synced("digikala_warehouse", "55123", "deal-second")

    with repo._connect() as conn:
        rows = conn.execute(
            "SELECT didar_deal_id FROM synced_warehouse_shipments "
            "WHERE source = ? AND source_shipment_id = ?",
            ("digikala_warehouse", "55123"),
        ).fetchall()

    assert rows == [("deal-first",)]


def test_warehouse_shipments_do_not_appear_in_the_customer_order_tables(repo):
    """FBD items must stay out of synced_orders, or every report and
    health check that aggregates over it silently changes meaning."""
    repo.mark_warehouse_shipment_synced("digikala_warehouse", "55123", "deal-abc", 6000000)

    assert repo.is_already_synced("digikala_warehouse", "55123") is False
    assert repo.count_synced_since(
        "digikala_warehouse", datetime.now(timezone.utc) - timedelta(days=1)
    ) == 0


def test_warehouse_shipment_total_amount_is_optional(repo):
    repo.mark_warehouse_shipment_synced("digikala_warehouse", "1", "deal-1")
    repo.mark_warehouse_shipment_synced("digikala_warehouse", "2", "deal-2", 6000000)

    with repo._connect() as conn:
        rows = dict(
            conn.execute(
                "SELECT source_shipment_id, total_amount FROM synced_warehouse_shipments"
            ).fetchall()
        )

    assert rows == {"1": None, "2": 6000000}


def test_warehouse_shipments_have_no_retry_queue(repo):
    """Deliberate design decision (repository.py item 12): a failed FBD
    item is simply re-seen on the next poll, because
    retry_pending_failures() rebuilds orders via
    adapter.fetch_order_detail(), which this source does not have."""
    assert not hasattr(repo, "record_warehouse_failure")
    assert not hasattr(repo, "get_pending_warehouse_failures")


# --- SnappShop order-type Didar note dedup guard (2026-11) -----------------
# New table, new methods - none of the tests above change. See
# snappshop_notes_added in repository.py's module docstring (item 13) and
# the "طبقه‌بندی انواع سفارش اسنپ‌شاپ" prompt. Same shape as the
# express-alert dedup guard tested in test_modir_payamak.py, exercised
# directly here (rather than through notify_if_express/create_note) the
# same way the warehouse-shipment guard above is.


def test_snappshop_note_dedupe_marks_and_checks(repo):
    assert repo.has_snappshop_note_been_added("snappshop", "847837753") is False
    repo.mark_snappshop_note_added("snappshop", "847837753")
    assert repo.has_snappshop_note_been_added("snappshop", "847837753") is True


def test_snappshop_note_dedupe_is_scoped_per_source_and_id(repo):
    repo.mark_snappshop_note_added("snappshop", "847837753")

    assert repo.has_snappshop_note_been_added("snappshop", "999999999") is False
    assert repo.has_snappshop_note_been_added("snappshop2", "847837753") is False


def test_marking_a_snappshop_note_twice_is_a_harmless_no_op(repo):
    """INSERT OR IGNORE: _sync_one_order() and retry_pending_failures()
    can both see the same order, so a repeated call must never raise or
    duplicate the row."""
    repo.mark_snappshop_note_added("snappshop", "847837753")
    repo.mark_snappshop_note_added("snappshop", "847837753")

    with repo._connect() as conn:
        rows = conn.execute(
            "SELECT platform, source_order_id FROM snappshop_notes_added "
            "WHERE platform = ? AND source_order_id = ?",
            ("snappshop", "847837753"),
        ).fetchall()

    assert rows == [("snappshop", "847837753")]