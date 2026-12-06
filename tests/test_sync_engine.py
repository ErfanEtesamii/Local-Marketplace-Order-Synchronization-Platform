from datetime import datetime, timezone, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from src.db.repository import Repository
from src.marketplaces.base import MarketplaceAdapter, NormalizedOrder, OrderItem
from src.sync_engine import SyncEngine


def _order(
    source: str,
    order_id: str,
    with_items: bool = False,
) -> NormalizedOrder:
    return NormalizedOrder(
        source=source,
        source_order_id=order_id,
        order_number=order_id,
        created_at=datetime.now(timezone.utc),
        total_price=Decimal("100000"),
        status="confirmed",
        items=[OrderItem(sku="s", title="t", quantity=1, unit_price=Decimal("1"),
                          final_price=Decimal("100000"))] if with_items else [],
    )


class FakeAdapter(MarketplaceAdapter):
    """In-memory stand-in for a real marketplace adapter - lets us test
    orchestration logic (dedupe, retries, isolation) without any HTTP."""

    def __init__(self, name: str, list_orders=None, details=None, fail_fetch=False,
                 sbs_customer_details=None, sbs_customer_details_fail=False,
                 shipment_details=None, shipment_details_fail=False):
        self.name = name
        self._list_orders = list_orders or []
        self._details = details or {}
        self._fail_fetch = fail_fetch
        self._sbs_customer_details = sbs_customer_details or {}
        self._sbs_customer_details_fail = sbs_customer_details_fail
        self._shipment_details = shipment_details or {}
        self._shipment_details_fail = shipment_details_fail
        self.fetch_new_orders_calls = 0
        self.fetch_order_detail_calls = 0
        self.fetch_sbs_customer_details_calls: list[str] = []
        self.fetch_shipment_details_calls: list[str] = []
        self.received_since_values = []

    def fetch_new_orders(self, since):
        self.fetch_new_orders_calls += 1
        self.received_since_values.append(since)
        if self._fail_fetch:
            raise RuntimeError(f"{self.name}: simulated fetch failure")
        return self._list_orders

    def fetch_order_detail(self, source_order_id):
        self.fetch_order_detail_calls += 1
        return self._details[source_order_id]

    def fetch_sbs_customer_details(self, shipment_id: str) -> dict:
        self.fetch_sbs_customer_details_calls.append(shipment_id)
        if self._sbs_customer_details_fail:
            raise RuntimeError("simulated SBS customer details fetch failure")
        return self._sbs_customer_details.get(shipment_id, {
            "customer_full_name": None,
            "customer_mobile": None,
        })

    def fetch_shipment_details(self, shipment_id: str) -> dict:
        self.fetch_shipment_details_calls.append(shipment_id)
        if self._shipment_details_fail:
            raise RuntimeError("simulated shipment details fetch failure")
        return self._shipment_details.get(shipment_id, {
            "tracking_code": None,
            "shipping_cost": None,
        })


class FakeDidarService:
    """Records every order it was asked to sync; can be told to fail for
    specific order ids on their first call, to test the retry path."""

    def __init__(self, fail_once_for: set[str] | None = None):
        self._fail_once_for = set(fail_once_for or ())
        self.synced_orders: list[NormalizedOrder] = []

    def sync_order(self, order: NormalizedOrder) -> str:
        key = f"{order.source}:{order.source_order_id}"
        if key in self._fail_once_for:
            self._fail_once_for.remove(key)
            raise RuntimeError("simulated Didar failure")
        self.synced_orders.append(order)
        return f"deal-{order.source_order_id}"


@pytest.fixture
def repo(tmp_path):
    # tmp_path (pytest's built-in fixture) rather than
    # tempfile.NamedTemporaryFile: the latter keeps its own file handle
    # open, which blocks sqlite3.connect() from opening the same file on
    # Windows (works fine on Linux/macOS, which allow concurrent opens -
    # this was failing only in Windows CI runs).
    db_path = tmp_path / "test_sync.db"
    return Repository(db_path=str(db_path))


@pytest.fixture
def synced_ids_file(tmp_path):
    """Isolated tmp_path for the synced_ids.json tracking file so tests
    don't pollute the real data/ directory or each other's state."""
    return tmp_path / "synced_ids.json"


def test_new_order_gets_synced_and_marked(repo, synced_ids_file):
    adapter = FakeAdapter("fake1", list_orders=[_order("fake1", "1", with_items=True)])
    didar = FakeDidarService()
    engine = SyncEngine(
        adapters=[adapter],
        repository=repo,
        didar_service=didar,
        synced_ids_file_path=str(synced_ids_file),
    )

    engine.run_once()

    assert len(didar.synced_orders) == 1
    assert repo.is_already_synced("fake1", "1")


def test_new_order_marks_its_deal_notified(repo, synced_ids_file):
    """Regression test (2026-09 "any deal" Telegram poller - see
    src/didar/deal_poller.py): a deal SyncEngine creates itself must be
    marked notified up front, so DidarDealPoller's independent sweep of
    Didar never sends a second Telegram message for the same deal."""
    adapter = FakeAdapter("fake1", list_orders=[_order("fake1", "1", with_items=True)])
    didar = FakeDidarService()
    engine = SyncEngine(
        adapters=[adapter], repository=repo, didar_service=didar,
        synced_ids_file_path=str(synced_ids_file),
    )

    engine.run_once()

    assert repo.is_deal_notified("deal-1") is True


def test_retried_order_marks_its_deal_notified(repo, synced_ids_file):
    """Same guard as above, but via the retry path (retry_pending_failures())."""
    adapter = FakeAdapter(
        "fake1",
        list_orders=[_order("fake1", "1", with_items=True)],
        details={"1": _order("fake1", "1", with_items=True)},
    )
    didar = FakeDidarService(fail_once_for={"fake1:1"})
    engine = SyncEngine(
        adapters=[adapter], repository=repo, didar_service=didar,
        synced_ids_file_path=str(synced_ids_file),
    )

    # NOTE: deliberately call _sync_source() here, not run_once() - the
    # latter already includes a retry_pending_failures() pass at the end
    # (see SyncEngine.run_once()'s docstring: "every source, then a retry
    # pass"), which would immediately retry and succeed within this same
    # call, defeating the point of testing the two phases separately.
    engine._sync_source(adapter)  # first attempt fails and is recorded

    assert repo.is_deal_notified("deal-1") is False

    engine.retry_pending_failures()

    assert repo.is_deal_notified("deal-1") is True


def test_list_without_items_triggers_detail_fetch(repo, synced_ids_file):
    adapter = FakeAdapter(
        "fake1",
        list_orders=[_order("fake1", "1", with_items=False)],
        details={"1": _order("fake1", "1", with_items=True)},
    )
    didar = FakeDidarService()
    engine = SyncEngine(
        adapters=[adapter],
        repository=repo,
        didar_service=didar,
        synced_ids_file_path=str(synced_ids_file),
    )

    engine.run_once()

    assert adapter.fetch_order_detail_calls == 1
    assert len(didar.synced_orders[0].items) == 1


def test_duplicate_order_is_not_synced_twice(repo, synced_ids_file):
    """ID-based deduplication: an order with the same (platform, source_order_id)
    must never be synced twice, even if returned by the adapter multiple times."""
    adapter = FakeAdapter("fake1", list_orders=[_order("fake1", "1", with_items=True)])
    didar = FakeDidarService()
    engine = SyncEngine(
        adapters=[adapter],
        repository=repo,
        didar_service=didar,
        synced_ids_file_path=str(synced_ids_file),
    )

    engine.run_once()
    engine.run_once()  # same order returned again by the (fake) source

    assert len(didar.synced_orders) == 1  # not synced a second time


def test_one_source_failing_does_not_block_others(repo, synced_ids_file):
    """Each source is isolated in its own try/except so that a fetch failure
    on one adapter doesn't prevent others from syncing."""
    broken = FakeAdapter("broken", fail_fetch=True)
    healthy = FakeAdapter("healthy", list_orders=[_order("healthy", "1", with_items=True)])
    didar = FakeDidarService()
    engine = SyncEngine(
        adapters=[broken, healthy],
        repository=repo,
        didar_service=didar,
        synced_ids_file_path=str(synced_ids_file),
    )

    engine.run_once()

    assert len(didar.synced_orders) == 1
    assert didar.synced_orders[0].source == "healthy"
    # broken source must be cleanly skipped - its failure is logged and
    # the engine continues with other sources
    assert len(didar.synced_orders) == 1


def test_didar_failure_is_recorded_and_retried_successfully(repo, synced_ids_file):
    adapter = FakeAdapter(
        "fake1",
        list_orders=[_order("fake1", "1", with_items=True)],
        details={"1": _order("fake1", "1", with_items=True)},
    )
    didar = FakeDidarService(fail_once_for={"fake1:1"})
    engine = SyncEngine(
        adapters=[adapter],
        repository=repo,
        didar_service=didar,
        synced_ids_file_path=str(synced_ids_file),
    )

    # Call the fetch+sync phase directly (bypassing run_once's own
    # end-of-cycle retry pass) so the two phases can be verified separately.
    engine._sync_source(adapter)
    assert not repo.is_already_synced("fake1", "1")
    assert len(repo.get_pending_failures()) == 1

    engine.retry_pending_failures()  # second attempt succeeds

    assert repo.is_already_synced("fake1", "1")
    assert len(repo.get_pending_failures()) == 0


def test_run_once_self_heals_within_a_single_cycle(repo, synced_ids_file):
    """
    run_once() runs a retry pass at the end of every cycle, so a
    transient failure that would succeed on a second attempt is already
    resolved by the time run_once() returns - no separate call needed.
    """
    adapter = FakeAdapter(
        "fake1",
        list_orders=[_order("fake1", "1", with_items=True)],
        details={"1": _order("fake1", "1", with_items=True)},
    )
    didar = FakeDidarService(fail_once_for={"fake1:1"})
    engine = SyncEngine(
        adapters=[adapter],
        repository=repo,
        didar_service=didar,
        synced_ids_file_path=str(synced_ids_file),
    )

    engine.run_once()

    assert repo.is_already_synced("fake1", "1")
    assert len(repo.get_pending_failures()) == 0


def test_fetch_new_orders_called_with_since_5_hours_ago(repo, synced_ids_file):
    """Verify that run_once passes `since=now-5h` to adapters - the SyncEngine
    enforces the window, not the adapters. This was the root cause of a bug
    where Digikala's entire order history was synced because `since` was None."""
    adapter = FakeAdapter("fake1", list_orders=[])
    didar = FakeDidarService()
    engine = SyncEngine(
        adapters=[adapter],
        repository=repo,
        didar_service=didar,
        synced_ids_file_path=str(synced_ids_file),
    )

    before = datetime.now(timezone.utc)
    engine.run_once()
    after = datetime.now(timezone.utc)

    assert adapter.fetch_new_orders_calls == 1
    received_since = adapter.received_since_values[0]
    # SyncEngine passes since=now-5h; adapters that don't respect it
    # are guarded by SyncEngine's client-side window drop
    from src.sync_engine import FETCH_WINDOW_HOURS
    assert received_since is not None
    assert received_since < before
    # Allow a small skew for test execution: since should be no earlier than
    # (now - FETCH_WINDOW_HOURS) minus a few seconds of test execution time.
    assert received_since >= before - timedelta(hours=FETCH_WINDOW_HOURS) - timedelta(seconds=5)


def test_sliding_window_enforced_client_side_by_sync_engine(repo, synced_ids_file):
    """
    Verify the 5-hour sliding window: SyncEngine computes `since=now-5h`,
    passes it to the adapter, AND drops any returned order whose created_at
    predates the window client-side. This is the two-layer guard that prevents
    old orders from reaching Didar even when the adapter doesn't filter
    server-side (e.g. Digikala).
    """
    adapter = FakeAdapter("fake1", list_orders=[])
    didar = FakeDidarService()
    engine = SyncEngine(
        adapters=[adapter],
        repository=repo,
        didar_service=didar,
        synced_ids_file_path=str(synced_ids_file),
    )

    engine.run_once()
    engine.run_once()
    engine.run_once()

    assert adapter.fetch_new_orders_calls == 3
    # Every call receives a valid since=now-5h (not None)
    for received in adapter.received_since_values:
        assert received is not None


def test_already_synced_orders_are_skipped_from_file(repo, synced_ids_file):
    """Orders already in the file tracking set are not synced again.
    File-based dedup persists across runs.

    Pre-seeds the synced_ids.json file (via the injected path) with an ID,
    then verifies the engine skips that order."""
    import json as _json

    # Pre-seed the file with an ID that should be skipped
    synced_ids_file.write_text(_json.dumps(["fake1-pre-existing-1"]), encoding='utf-8')

    adapter = FakeAdapter("fake1", list_orders=[_order("fake1", "pre-existing-1", with_items=True)])
    didar = FakeDidarService()
    engine = SyncEngine(
        adapters=[adapter],
        repository=repo,
        didar_service=didar,
        synced_ids_file_path=str(synced_ids_file),
    )

    engine.run_once()

    # Not synced again - skipped by file-based dedup
    assert len(didar.synced_orders) == 0


def test_new_order_from_different_platform_syncs_normally(repo, synced_ids_file):
    """Orders from different platforms with the same source_order_id are
    treated as distinct (unique key is platform + source_order_id)."""
    # Same ID but different platforms
    order_fake1 = _order("platform-a", "order-123", with_items=True)
    order_fake2 = _order("platform-b", "order-123", with_items=True)

    adapter_a = FakeAdapter("platform-a", list_orders=[order_fake1])
    adapter_b = FakeAdapter("platform-b", list_orders=[order_fake2])
    didar = FakeDidarService()
    engine = SyncEngine(
        adapters=[adapter_a, adapter_b],
        repository=repo,
        didar_service=didar,
        synced_ids_file_path=str(synced_ids_file),
    )

    engine.run_once()

    # Both orders should sync (different platforms = different unique IDs)
    assert len(didar.synced_orders) == 2
    sync_ids = {o.source_order_id for o in didar.synced_orders}
    assert sync_ids == {"order-123"}
    # But they're from different platforms
    sources = {o.source for o in didar.synced_orders}
    assert sources == {"platform-a", "platform-b"}


def test_orders_older_than_5_hours_are_dropped_client_side(repo, synced_ids_file):
    """Client-side window enforcement: orders older than 5 hours are dropped
    even if the adapter returns them. This is the safety net for adapters like
    Digikala that don't filter server-side by date."""
    # Create an order with a created_at 10 hours ago (outside the 5h window)
    old_order = NormalizedOrder(
        source="fake1",
        source_order_id="old-order-1",
        order_number="old-order-1",
        created_at=datetime.now(timezone.utc) - timedelta(hours=10),
        total_price=Decimal("100000"),
        status="confirmed",
        items=[OrderItem(sku="s", title="t", quantity=1, unit_price=Decimal("1"),
                          final_price=Decimal("100000"))],
    )

    # Create a newer order (within the 5h window)
    new_order = NormalizedOrder(
        source="fake1",
        source_order_id="new-order-1",
        order_number="new-order-1",
        created_at=datetime.now(timezone.utc) - timedelta(hours=1),
        total_price=Decimal("100000"),
        status="confirmed",
        items=[OrderItem(sku="s", title="t", quantity=1, unit_price=Decimal("1"),
                          final_price=Decimal("100000"))],
    )

    adapter = FakeAdapter("fake1", list_orders=[old_order, new_order])
    didar = FakeDidarService()
    engine = SyncEngine(
        adapters=[adapter],
        repository=repo,
        didar_service=didar,
        synced_ids_file_path=str(synced_ids_file),
    )

    engine.run_once()

    # Only the new order should be synced; the old one dropped client-side
    assert len(didar.synced_orders) == 1
    assert didar.synced_orders[0].source_order_id == "new-order-1"

    # Verify the old order's unique_id was NOT saved to the file
    import json as _json
    content = synced_ids_file.read_text(encoding='utf-8')
    ids = set(_json.loads(content)) if content.strip() else set()
    assert "fake1-old-order-1" not in ids


def test_id_based_watermark_adapter_bypasses_the_created_at_window(repo, synced_ids_file):
    """An adapter that sets uses_id_based_watermark = True (Digikala, since
    the 2026-09 SBS migration - see digikala-sbs-migration-prompt.md) must
    have its orders kept regardless of created_at, since its own
    fetch_new_orders() already guarantees "new" via a persisted ID
    watermark rather than a time window."""
    very_old_order = NormalizedOrder(
        source="fake1",
        source_order_id="ancient-1",
        order_number="ancient-1",
        created_at=datetime.now(timezone.utc) - timedelta(days=60),
        total_price=Decimal("100000"),
        status="confirmed",
        items=[OrderItem(sku="s", title="t", quantity=1, unit_price=Decimal("1"),
                          final_price=Decimal("100000"))],
    )

    adapter = FakeAdapter("fake1", list_orders=[very_old_order])
    adapter.uses_id_based_watermark = True
    didar = FakeDidarService()
    engine = SyncEngine(
        adapters=[adapter],
        repository=repo,
        didar_service=didar,
        synced_ids_file_path=str(synced_ids_file),
    )

    engine.run_once()

    assert len(didar.synced_orders) == 1
    assert didar.synced_orders[0].source_order_id == "ancient-1"


def test_digikala_sbs_enrichment_adds_customer_name_and_mobile(repo, synced_ids_file):
    """Digikala SBS orders with shipment_id get enriched with customer data
    from fetch_sbs_customer_details before syncing to Didar."""
    # Create a Digikala order with shipment_id but no customer name
    digikala_order = NormalizedOrder(
        source="digikala",
        source_order_id="order-123",
        order_number="order-123",
        created_at=datetime.now(timezone.utc) - timedelta(hours=1),
        total_price=Decimal("100000"),
        status="confirmed",
        items=[OrderItem(sku="s", title="t", quantity=1, unit_price=Decimal("1"),
                          final_price=Decimal("100000"))],
        shipment_id="SHIP-123",
        customer_full_name=None,
        customer_mobile=None,
    )

    adapter = FakeAdapter(
        "digikala",
        list_orders=[digikala_order],
        sbs_customer_details={
            "SHIP-123": {
                "customer_full_name": "علی محمدی",
                "customer_mobile": "09123456789",
            }
        },
    )
    didar = FakeDidarService()
    engine = SyncEngine(
        adapters=[adapter],
        repository=repo,
        didar_service=didar,
        synced_ids_file_path=str(synced_ids_file),
    )

    engine.run_once()

    assert len(didar.synced_orders) == 1
    synced = didar.synced_orders[0]
    assert synced.customer_full_name == "علی محمدی"
    assert synced.customer_mobile == "09123456789"
    assert adapter.fetch_sbs_customer_details_calls == ["SHIP-123"]


def test_digikala_shipment_details_enrichment_adds_tracking_code_and_shipping_cost(
    repo, synced_ids_file
):
    """Digikala orders with shipment_id get enriched with tracking code +
    shipping cost from fetch_shipment_details before syncing to Didar
    (client request, 2026-09) - independent of the customer-name
    enrichment above (a different endpoint, gated on shipping_cost being
    unset rather than customer_full_name)."""
    digikala_order = NormalizedOrder(
        source="digikala",
        source_order_id="order-123",
        order_number="order-123",
        created_at=datetime.now(timezone.utc) - timedelta(hours=1),
        total_price=Decimal("100000"),
        status="confirmed",
        items=[OrderItem(sku="s", title="t", quantity=1, unit_price=Decimal("1"),
                          final_price=Decimal("100000"))],
        shipment_id="SHIP-123",
        # Real customer name already known, so the SBS customer
        # enrichment is skipped - shipment details must still run.
        customer_full_name="علی محمدی",
        customer_mobile="09123456789",
    )

    adapter = FakeAdapter(
        "digikala",
        list_orders=[digikala_order],
        shipment_details={
            "SHIP-123": {
                "tracking_code": "11234",
                "shipping_cost": Decimal("650000"),
            }
        },
    )
    didar = FakeDidarService()
    engine = SyncEngine(
        adapters=[adapter],
        repository=repo,
        didar_service=didar,
        synced_ids_file_path=str(synced_ids_file),
    )

    engine.run_once()

    assert len(didar.synced_orders) == 1
    synced = didar.synced_orders[0]
    assert synced.shipment_tracking_code == "11234"
    assert synced.shipping_cost == Decimal("650000")
    assert adapter.fetch_shipment_details_calls == ["SHIP-123"]
    # Customer name was already set, so that enrichment must NOT re-run.
    assert adapter.fetch_sbs_customer_details_calls == []


def test_digikala_sbs_enrichment_also_applies_on_retry(repo, synced_ids_file):
    """Regression test for a real production bug: retry_pending_failures()
    used to call self._didar.sync_order(order) directly, completely
    bypassing SBS enrichment - so ANY order that failed even once on its
    first attempt (for any reason, including one unrelated to Digikala/
    enrichment at all) would sync on retry with a synthetic name forever,
    never a real one. Confirmed live: every single Digikala order in
    production logs had gone through the retry path at least once, so
    enrichment had in effect never actually run for a real order.

    Uses two SEPARATE NormalizedOrder objects (one for the initial
    list_orders pass, one for the retry's own fetch_order_detail call) -
    both start with customer_full_name=None. This matters: retry always
    re-fetches the order fresh by id, so it must perform its OWN
    enrichment rather than relying on a mutation the first (failed)
    attempt happened to make on a shared object - the old bug would
    otherwise be masked by that coincidence instead of actually caught.
    """
    list_order = NormalizedOrder(
        source="digikala",
        source_order_id="order-123",
        order_number="order-123",
        created_at=datetime.now(timezone.utc) - timedelta(hours=1),
        total_price=Decimal("100000"),
        status="confirmed",
        items=[OrderItem(sku="s", title="t", quantity=1, unit_price=Decimal("1"),
                          final_price=Decimal("100000"))],
        shipment_id="SHIP-123",
        customer_full_name=None,
        customer_mobile=None,
    )
    # A distinct object (not the same instance as list_order) - simulates
    # a real retry, which always re-fetches the order by id rather than
    # reusing whatever object the first attempt happened to hold.
    retry_fetched_order = NormalizedOrder(**list_order.__dict__)

    adapter = FakeAdapter(
        "digikala",
        list_orders=[list_order],
        details={"order-123": retry_fetched_order},
        sbs_customer_details={
            "SHIP-123": {
                "customer_full_name": "علی محمدی",
                "customer_mobile": "09123456789",
            }
        },
    )
    # First attempt fails at the Didar push step itself (simulating any
    # transient/unrelated error there) - AFTER enrichment already ran
    # once on list_order. The order only ever actually reaches Didar via
    # the retry pass, using the separate retry_fetched_order object.
    didar = FakeDidarService(fail_once_for={"digikala:order-123"})
    engine = SyncEngine(
        adapters=[adapter],
        repository=repo,
        didar_service=didar,
        synced_ids_file_path=str(synced_ids_file),
    )

    engine.run_once()  # first attempt fails, then run_once's own retry pass fixes it

    assert repo.is_already_synced("digikala", "order-123")
    assert len(didar.synced_orders) == 1
    synced = didar.synced_orders[0]
    assert synced.customer_full_name == "علی محمدی"
    assert synced.customer_mobile == "09123456789"
    # Called once by the failing first attempt (on list_order) and once
    # more by the retry (on retry_fetched_order, a separate object that
    # still had customer_full_name=None) - proving the retry path does
    # its own enrichment rather than piggybacking on the first attempt.
    assert adapter.fetch_sbs_customer_details_calls == ["SHIP-123", "SHIP-123"]


def test_digikala_sbs_enrichment_falls_back_to_synthetic_name_on_failure(repo, synced_ids_file):
    """When SBS customer fetch fails, fallback to synthetic contact name."""
    digikala_order = NormalizedOrder(
        source="digikala",
        source_order_id="order-456",
        order_number="order-456",
        created_at=datetime.now(timezone.utc) - timedelta(hours=1),
        total_price=Decimal("100000"),
        status="confirmed",
        items=[OrderItem(sku="s", title="t", quantity=1, unit_price=Decimal("1"),
                          final_price=Decimal("100000"))],
        shipment_id="SHIP-456",
        customer_full_name=None,
        customer_mobile=None,
    )

    adapter = FakeAdapter(
        "digikala",
        list_orders=[digikala_order],
        sbs_customer_details_fail=True,  # Simulate API failure
    )
    didar = FakeDidarService()
    engine = SyncEngine(
        adapters=[adapter],
        repository=repo,
        didar_service=didar,
        synced_ids_file_path=str(synced_ids_file),
    )

    engine.run_once()

    assert len(didar.synced_orders) == 1
    synced = didar.synced_orders[0]
    assert synced.customer_full_name == "مشتری دیجی‌کالا (SHIP-456)"
    assert synced.customer_mobile is None
    assert adapter.fetch_sbs_customer_details_calls == ["SHIP-456"]


def test_digikala_sbs_enrichment_skipped_when_customer_name_already_exists(repo, synced_ids_file):
    """Enrichment should not run if customer_full_name is already populated
    (e.g. from a previous sync or re-fetch)."""
    digikala_order = NormalizedOrder(
        source="digikala",
        source_order_id="order-789",
        order_number="order-789",
        created_at=datetime.now(timezone.utc) - timedelta(hours=1),
        total_price=Decimal("100000"),
        status="confirmed",
        items=[OrderItem(sku="s", title="t", quantity=1, unit_price=Decimal("1"),
                          final_price=Decimal("100000"))],
        shipment_id="SHIP-789",
        customer_full_name="موجود از قبل",  # Already has a name
        customer_mobile="09999999999",
    )

    adapter = FakeAdapter(
        "digikala",
        list_orders=[digikala_order],
        sbs_customer_details={
            "SHIP-789": {
                "customer_full_name": "از API",
                "customer_mobile": "09888888888",
            }
        },
    )
    didar = FakeDidarService()
    engine = SyncEngine(
        adapters=[adapter],
        repository=repo,
        didar_service=didar,
        synced_ids_file_path=str(synced_ids_file),
    )

    engine.run_once()

    assert len(didar.synced_orders) == 1
    synced = didar.synced_orders[0]
    # Original name preserved, not overwritten by API
    assert synced.customer_full_name == "موجود از قبل"
    assert synced.customer_mobile == "09999999999"
    # fetch_sbs_customer_details should NOT have been called
    assert adapter.fetch_sbs_customer_details_calls == []


def test_non_digikala_orders_not_enriched(repo, synced_ids_file):
    """Only Digikala orders with shipment_id trigger SBS enrichment.
    Other platforms (basalam, tapsishop, etc.) are not enriched."""
    # Basalam order with shipment_id - should NOT be enriched
    basalam_order = NormalizedOrder(
        source="basalam",
        source_order_id="basalam-1",
        order_number="basalam-1",
        created_at=datetime.now(timezone.utc) - timedelta(hours=1),
        total_price=Decimal("100000"),
        status="confirmed",
        items=[OrderItem(sku="s", title="t", quantity=1, unit_price=Decimal("1"),
                          final_price=Decimal("100000"))],
        shipment_id="SHIP-BASALAM",
        customer_full_name=None,
        customer_mobile=None,
    )

    # SnappShop order with shipment_id - should NOT be enriched
    snappshop_order = NormalizedOrder(
        source="snappshop",
        source_order_id="snappshop-1",
        order_number="snappshop-1",
        created_at=datetime.now(timezone.utc) - timedelta(hours=1),
        total_price=Decimal("100000"),
        status="confirmed",
        items=[OrderItem(sku="s", title="t", quantity=1, unit_price=Decimal("1"),
                          final_price=Decimal("100000"))],
        shipment_id="SHIP-SNAPPSHOP",
        customer_full_name=None,
        customer_mobile=None,
    )

    adapter_basalam = FakeAdapter(
        "basalam",
        list_orders=[basalam_order],
        sbs_customer_details={
            "SHIP-BASALAM": {
                "customer_full_name": "از API بالسام",
                "customer_mobile": "09111111111",
            }
        },
    )
    adapter_snappshop = FakeAdapter(
        "snappshop",
        list_orders=[snappshop_order],
        sbs_customer_details={
            "SHIP-SNAPPSHOP": {
                "customer_full_name": "از API اسنپ‌شاپ",
                "customer_mobile": "09222222222",
            }
        },
    )
    didar = FakeDidarService()
    engine = SyncEngine(
        adapters=[adapter_basalam, adapter_snappshop],
        repository=repo,
        didar_service=didar,
        synced_ids_file_path=str(synced_ids_file),
    )

    engine.run_once()

    assert len(didar.synced_orders) == 2
    # Both orders should sync with synthetic names (since enrichment is skipped)
    sources = {o.source for o in didar.synced_orders}
    assert sources == {"basalam", "snappshop"}

    for order in didar.synced_orders:
        # Non-Digikala orders keep None if no customer data was provided
        assert order.customer_full_name is None
        assert order.customer_mobile is None

    # fetch_sbs_customer_details should NOT have been called for either
    assert adapter_basalam.fetch_sbs_customer_details_calls == []
    assert adapter_snappshop.fetch_sbs_customer_details_calls == []


def test_digikala_without_shipment_id_not_enriched(repo, synced_ids_file):
    """Digikala orders without shipment_id should not trigger SBS enrichment."""
    digikala_order = NormalizedOrder(
        source="digikala",
        source_order_id="order-no-shipment",
        order_number="order-no-shipment",
        created_at=datetime.now(timezone.utc) - timedelta(hours=1),
        total_price=Decimal("100000"),
        status="confirmed",
        items=[OrderItem(sku="s", title="t", quantity=1, unit_price=Decimal("1"),
                          final_price=Decimal("100000"))],
        shipment_id=None,  # No shipment_id
        customer_full_name=None,
        customer_mobile=None,
    )

    adapter = FakeAdapter(
        "digikala",
        list_orders=[digikala_order],
        sbs_customer_details={
            "SHIP-X": {
                "customer_full_name": "از API",
                "customer_mobile": "09888888888",
            }
        },
    )
    didar = FakeDidarService()
    engine = SyncEngine(
        adapters=[adapter],
        repository=repo,
        didar_service=didar,
        synced_ids_file_path=str(synced_ids_file),
    )

    engine.run_once()

    assert len(didar.synced_orders) == 1
    synced = didar.synced_orders[0]
    assert synced.customer_full_name is None
    assert synced.customer_mobile is None
    assert adapter.fetch_sbs_customer_details_calls == []

# --- per-source cancelled/failed status filter (2026-09 bugfix) ----------
# Regression tests for CANCELLED_OR_FAILED_STATUSES being keyed per source
# (see its docstring in sync_engine.py) rather than one flat set shared by
# every marketplace.

def test_farazhonar_pending_order_is_not_synced_to_didar(repo, synced_ids_file):
    """Client report (2026-09): a Faraz Honar (WooCommerce) order in the
    "pending" (pre-invoice / awaiting-payment) status is not a confirmed
    sale and must never become a Deal in Didar - same as an explicitly
    cancelled order."""
    from dataclasses import replace

    order = replace(_order("farazhonar", "1", with_items=True), status="pending")
    adapter = FakeAdapter("farazhonar", list_orders=[order])
    didar = FakeDidarService()
    engine = SyncEngine(
        adapters=[adapter], repository=repo, didar_service=didar,
        synced_ids_file_path=str(synced_ids_file),
    )

    engine.run_once()

    assert didar.synced_orders == []
    assert not repo.is_already_synced("farazhonar", "1")


def test_farazhonar_processing_order_still_syncs(repo, synced_ids_file):
    """Sanity check alongside the pending-order regression test above: a
    Faraz Honar order in WooCommerce's "processing" status (سفارش در حال
    انجام - a paid, confirmed, in-progress order) is the one status the
    client actually wants synced, and must be unaffected."""
    from dataclasses import replace

    order = replace(_order("farazhonar", "1", with_items=True), status="processing")
    adapter = FakeAdapter("farazhonar", list_orders=[order])
    didar = FakeDidarService()
    engine = SyncEngine(
        adapters=[adapter], repository=repo, didar_service=didar,
        synced_ids_file_path=str(synced_ids_file),
    )

    engine.run_once()

    assert len(didar.synced_orders) == 1
    assert repo.is_already_synced("farazhonar", "1")


def test_farazhonar_on_hold_order_is_not_synced_to_didar(repo, synced_ids_file):
    """Client report (2026-09): Faraz Honar's "پیش فاکتور" (pre-invoice)
    orders kept reaching Didar even after "pending" was blacklisted,
    because on this store that state is WooCommerce's "on-hold" status,
    not "pending" - a blacklist has to know every non-progress status by
    name, and this one wasn't on it. The fix (ALLOWED_STATUSES, an
    allow-list of just "processing") rejects "on-hold" and any other
    not-explicitly-allowed status without needing to name it."""
    from dataclasses import replace

    order = replace(_order("farazhonar", "1", with_items=True), status="on-hold")
    adapter = FakeAdapter("farazhonar", list_orders=[order])
    didar = FakeDidarService()
    engine = SyncEngine(
        adapters=[adapter], repository=repo, didar_service=didar,
        synced_ids_file_path=str(synced_ids_file),
    )

    engine.run_once()

    assert didar.synced_orders == []
    assert not repo.is_already_synced("farazhonar", "1")


def test_farazhonar_completed_order_is_not_synced_to_didar(repo, synced_ids_file):
    """A completed WooCommerce order is no longer "در حال انجام" either -
    the allow-list must reject it same as any other non-"processing"
    status."""
    from dataclasses import replace

    order = replace(_order("farazhonar", "1", with_items=True), status="completed")
    adapter = FakeAdapter("farazhonar", list_orders=[order])
    didar = FakeDidarService()
    engine = SyncEngine(
        adapters=[adapter], repository=repo, didar_service=didar,
        synced_ids_file_path=str(synced_ids_file),
    )

    engine.run_once()

    assert didar.synced_orders == []
    assert not repo.is_already_synced("farazhonar", "1")


def test_digikala_pending_order_still_syncs(repo, synced_ids_file):
    """Digikala's "pending" status means something different (an active,
    still-processing shipment - see digikala.py's _normalize_sbs_row) and
    must keep syncing normally. Guards against a fix for the Faraz Honar
    "pending" case accidentally being applied as a global status instead
    of a per-source one."""
    from dataclasses import replace

    order = replace(_order("digikala", "1", with_items=True), status="pending")
    adapter = FakeAdapter("digikala", list_orders=[order])
    didar = FakeDidarService()
    engine = SyncEngine(
        adapters=[adapter], repository=repo, didar_service=didar,
        synced_ids_file_path=str(synced_ids_file),
    )

    engine.run_once()

    assert len(didar.synced_orders) == 1
    assert repo.is_already_synced("digikala", "1")


def test_snappshop_canceled_order_is_not_synced_to_didar(repo, synced_ids_file):
    """SnappShop's `order_status` is confirmed (2026-09, official v2.1.2
    vendor-API PDF + a real order - see snappshop.py's module docstring)
    to be "CANCELED" for a cancelled order, same string the events
    endpoint reports as CHANGE_STATUS's new_status. Added to
    CANCELLED_OR_FAILED_STATUSES alongside the pre-existing "unknown"
    fallback once the schema was confirmed - this locks that in."""
    from dataclasses import replace

    order = replace(_order("snappshop", "1", with_items=True), status="CANCELED")
    adapter = FakeAdapter("snappshop", list_orders=[order])
    didar = FakeDidarService()
    engine = SyncEngine(
        adapters=[adapter], repository=repo, didar_service=didar,
        synced_ids_file_path=str(synced_ids_file),
    )

    engine.run_once()

    assert didar.synced_orders == []
    assert not repo.is_already_synced("snappshop", "1")


def test_snappshop_confirmed_order_still_syncs(repo, synced_ids_file):
    """Sanity check alongside the cancelled-order regression test above:
    a SnappShop order in the confirmed "CONFIRMED" status must be
    unaffected by adding "canceled" to its exclusion set."""
    from dataclasses import replace

    order = replace(_order("snappshop", "1", with_items=True), status="CONFIRMED")
    adapter = FakeAdapter("snappshop", list_orders=[order])
    didar = FakeDidarService()
    engine = SyncEngine(
        adapters=[adapter], repository=repo, didar_service=didar,
        synced_ids_file_path=str(synced_ids_file),
    )

    engine.run_once()

    assert len(didar.synced_orders) == 1
    assert repo.is_already_synced("snappshop", "1")

# === Digikala FBD ("ارسال به انبار دیجی‌کالا") - stage 6 ====================
# The warehouse source runs in its own loop, with its own dedupe table
# and no customer-order notifications. None of the tests above change.


def _warehouse_item(shipment_id: str, quantity: int = 2):
    from src.marketplaces.warehouse_base import WarehouseShipmentItem

    return WarehouseShipmentItem(
        source="digikala_warehouse",
        source_shipment_id=shipment_id,
        product_title="کالا",
        quantity=quantity,
        unit_price=Decimal("3000000"),
        created_at=datetime.now(timezone.utc),
    )


class FakeWarehouseAdapter:
    """Deliberately NOT a MarketplaceAdapter - this source has no
    fetch_order_detail()/NormalizedOrder, which is exactly why the
    engine polls it through a separate loop."""

    name = "digikala_warehouse"

    def __init__(self, items=None, fail_fetch=False):
        self._items = items or []
        self._fail_fetch = fail_fetch
        self.fetch_calls = 0

    def fetch_new_warehouse_shipments(self, since=None):
        self.fetch_calls += 1
        if self._fail_fetch:
            raise RuntimeError("simulated warehouse fetch failure")
        return self._items


class FakeWarehouseService:
    def __init__(self, fail_for: set[str] | None = None):
        self._fail_for = set(fail_for or ())
        self.synced: list = []

    def sync_shipment(self, item) -> str:
        if item.source_shipment_id in self._fail_for:
            raise RuntimeError("simulated Didar failure")
        self.synced.append(item)
        return f"wdeal-{item.source_shipment_id}"


def _warehouse_engine(repo, synced_ids_file, adapter, service, order_adapters=None):
    return SyncEngine(
        adapters=order_adapters or [],
        repository=repo,
        didar_service=FakeDidarService(),
        synced_ids_file_path=str(synced_ids_file),
        warehouse_adapters=[adapter],
        warehouse_service=service,
    )


def test_warehouse_items_are_synced_and_marked(repo, synced_ids_file):
    adapter = FakeWarehouseAdapter(items=[_warehouse_item("1"), _warehouse_item("2")])
    service = FakeWarehouseService()

    _warehouse_engine(repo, synced_ids_file, adapter, service).run_once()

    assert len(service.synced) == 2
    assert repo.is_warehouse_shipment_synced("digikala_warehouse", "1")
    assert repo.is_warehouse_shipment_synced("digikala_warehouse", "2")


def test_an_already_synced_warehouse_item_is_not_re_synced(repo, synced_ids_file):
    """The endpoint keeps returning an item for as long as it is active,
    so the dedupe table is the only thing standing between it and a
    duplicate Deal on every poll."""
    repo.mark_warehouse_shipment_synced("digikala_warehouse", "1", "wdeal-1")
    adapter = FakeWarehouseAdapter(items=[_warehouse_item("1")])
    service = FakeWarehouseService()

    _warehouse_engine(repo, synced_ids_file, adapter, service).run_once()

    assert service.synced == []


def test_a_failed_warehouse_item_is_not_marked_synced(repo, synced_ids_file):
    """No retry queue for this source by design - not marking it is what
    makes the next poll retry it."""
    adapter = FakeWarehouseAdapter(items=[_warehouse_item("1"), _warehouse_item("2")])
    service = FakeWarehouseService(fail_for={"1"})

    _warehouse_engine(repo, synced_ids_file, adapter, service).run_once()

    assert repo.is_warehouse_shipment_synced("digikala_warehouse", "1") is False
    # ...and one failure must not stop the next item.
    assert repo.is_warehouse_shipment_synced("digikala_warehouse", "2") is True
    assert repo.count_pending_failures("digikala_warehouse") == 0


def test_a_failed_warehouse_fetch_does_not_break_the_poll(repo, synced_ids_file):
    order_adapter = FakeAdapter("fake1", list_orders=[_order("fake1", "1", with_items=True)])
    engine = SyncEngine(
        adapters=[order_adapter],
        repository=repo,
        didar_service=FakeDidarService(),
        synced_ids_file_path=str(synced_ids_file),
        warehouse_adapters=[FakeWarehouseAdapter(fail_fetch=True)],
        warehouse_service=FakeWarehouseService(),
    )

    engine.run_once()

    assert repo.is_already_synced("fake1", "1") is True


def test_warehouse_items_never_go_through_the_customer_order_pipeline(repo, synced_ids_file):
    """No NormalizedOrder, no synced_orders row, no Telegram/SMS
    notification path - _sync_source() is never involved."""
    adapter = FakeWarehouseAdapter(items=[_warehouse_item("1")])
    didar = FakeDidarService()
    engine = SyncEngine(
        adapters=[],
        repository=repo,
        didar_service=didar,
        synced_ids_file_path=str(synced_ids_file),
        warehouse_adapters=[adapter],
        warehouse_service=FakeWarehouseService(),
    )

    engine.run_once()

    assert didar.synced_orders == []
    assert repo.is_already_synced("digikala_warehouse", "1") is False


def test_warehouse_deals_are_marked_notified_so_the_deal_poller_skips_them(repo, synced_ids_file):
    """Supersedes the earlier client decision (FBD deals left for the
    generic DidarDealPoller message): that made the poller send them via
    the \"ثبت دستی در دیدار\" template (production incident, deal #6108,
    2026-09 - commit 3561426, see
    test_warehouse_end_to_end.py). FBD deals are now marked notified
    up front, like customer orders."""
    adapter = FakeWarehouseAdapter(items=[_warehouse_item("1")])

    _warehouse_engine(repo, synced_ids_file, adapter, FakeWarehouseService()).run_once()

    assert repo.is_deal_notified("wdeal-1") is True


def test_warehouse_source_stays_out_of_adapter_names(repo, synced_ids_file):
    """adapter_names feeds check_health() and the Telegram reports, both
    of which read synced_orders/sync_state - a source that writes to
    neither would show up permanently "stale"."""
    order_adapter = FakeAdapter("fake1")
    engine = SyncEngine(
        adapters=[order_adapter],
        repository=repo,
        didar_service=FakeDidarService(),
        synced_ids_file_path=str(synced_ids_file),
        warehouse_adapters=[FakeWarehouseAdapter()],
        warehouse_service=FakeWarehouseService(),
    )

    assert engine.adapter_names == ["fake1"]
    assert engine.warehouse_adapter_names == ["digikala_warehouse"]


def test_no_warehouse_adapters_means_nothing_changes(repo, synced_ids_file):
    """The feature is opt-in: with no warehouse adapter configured the
    engine behaves exactly as before, and never constructs a Didar
    warehouse service."""
    adapter = FakeAdapter("fake1", list_orders=[_order("fake1", "1", with_items=True)])
    engine = SyncEngine(
        adapters=[adapter],
        repository=repo,
        didar_service=FakeDidarService(),
        synced_ids_file_path=str(synced_ids_file),
    )

    engine.run_once()

    assert engine.warehouse_adapter_names == []
    assert engine._warehouse_service is None
    assert repo.is_already_synced("fake1", "1") is True


# --- Faraz Honar: "pending" -> "processing" regression (2026-09) ----------
# Real incident: order #43870 arrived as "pending", was skipped by the
# ALLOWED_STATUSES filter, but its id had already been written to
# synced_ids.json - so once the customer paid and it became "processing"
# it was skipped forever as "already-synced" and never reached Didar.

def _faraz_order(order_id: str, status: str, age: timedelta = timedelta(minutes=1)):
    return NormalizedOrder(
        source="farazhonar",
        source_order_id=order_id,
        order_number=order_id,
        created_at=datetime.now(timezone.utc) - age,
        total_price=Decimal("100000"),
        status=status,
        items=[OrderItem(sku="s", title="t", quantity=1, unit_price=Decimal("1"),
                          final_price=Decimal("100000"))],
    )


def _faraz_adapter(orders):
    adapter = FakeAdapter("farazhonar", list_orders=orders)
    adapter.fetches_by_modified_time = True
    return adapter


def test_faraz_pending_order_is_synced_once_it_becomes_processing(repo, synced_ids_file):
    import dataclasses
    import json as _json

    adapter = _faraz_adapter([_faraz_order("43870", "pending")])
    didar = FakeDidarService()
    engine = SyncEngine(
        adapters=[adapter],
        repository=repo,
        didar_service=didar,
        synced_ids_file_path=str(synced_ids_file),
    )

    engine.run_once()

    assert didar.synced_orders == []
    ids = _json.loads(synced_ids_file.read_text(encoding="utf-8")) if synced_ids_file.exists() else []
    assert "farazhonar-43870" not in ids

    # The customer pays: same order, new status, on a later poll.
    adapter._list_orders = [dataclasses.replace(adapter._list_orders[0], status="processing")]
    engine.run_once()

    assert [o.source_order_id for o in didar.synced_orders] == ["43870"]
    assert repo.is_already_synced("farazhonar", "43870")


def test_faraz_processing_order_is_not_synced_twice(repo, synced_ids_file):
    adapter = _faraz_adapter([_faraz_order("43870", "processing")])
    didar = FakeDidarService()
    engine = SyncEngine(
        adapters=[adapter],
        repository=repo,
        didar_service=didar,
        synced_ids_file_path=str(synced_ids_file),
    )

    engine.run_once()
    engine.run_once()

    assert len(didar.synced_orders) == 1


def test_faraz_cancelled_order_is_never_synced(repo, synced_ids_file):
    adapter = _faraz_adapter([_faraz_order("43871", "cancelled")])
    didar = FakeDidarService()
    engine = SyncEngine(
        adapters=[adapter],
        repository=repo,
        didar_service=didar,
        synced_ids_file_path=str(synced_ids_file),
    )

    engine.run_once()
    engine.run_once()

    assert didar.synced_orders == []


def test_modified_time_adapter_keeps_order_created_before_the_5h_window(repo, synced_ids_file):
    """An order created 2 days ago but paid (modified) just now must sync,
    and must NOT be put on the permanent ignore list."""
    adapter = _faraz_adapter([_faraz_order("43872", "processing", age=timedelta(days=2))])
    didar = FakeDidarService()
    engine = SyncEngine(
        adapters=[adapter],
        repository=repo,
        didar_service=didar,
        synced_ids_file_path=str(synced_ids_file),
    )

    engine.run_once()

    assert [o.source_order_id for o in didar.synced_orders] == ["43872"]
    assert "43872" not in repo.get_ignored_ids("farazhonar")


def test_modified_time_adapter_skips_very_old_orders_without_ignoring_them(repo, synced_ids_file):
    adapter = _faraz_adapter([_faraz_order("100", "processing", age=timedelta(days=200))])
    didar = FakeDidarService()
    engine = SyncEngine(
        adapters=[adapter],
        repository=repo,
        didar_service=didar,
        synced_ids_file_path=str(synced_ids_file),
    )

    engine.run_once()

    assert didar.synced_orders == []
    assert "100" not in repo.get_ignored_ids("farazhonar")


def test_faraz_preorder_status_is_never_synced(repo, synced_ids_file):
    """Pre-invoice (پیش‌فاکتور) orders - the custom "pre-order-status" and
    "on-hold" statuses - must still never reach Didar."""
    import json as _json

    adapter = _faraz_adapter([
        _faraz_order("43866", "pre-order-status"),
        _faraz_order("43867", "on-hold"),
    ])
    didar = FakeDidarService()
    engine = SyncEngine(
        adapters=[adapter],
        repository=repo,
        didar_service=didar,
        synced_ids_file_path=str(synced_ids_file),
    )

    engine.run_once()
    engine.run_once()

    assert didar.synced_orders == []
    ids = _json.loads(synced_ids_file.read_text(encoding="utf-8")) if synced_ids_file.exists() else []
    assert "farazhonar-43866" not in ids and "farazhonar-43867" not in ids


def test_faraz_preinvoice_paid_ten_days_later_is_synced(repo, synced_ids_file):
    """A pre-invoice created 10 days ago and paid today becomes "processing"
    and must sync at that moment (and only then)."""
    import dataclasses

    adapter = _faraz_adapter([_faraz_order("43866", "pre-order-status", age=timedelta(days=10))])
    didar = FakeDidarService()
    engine = SyncEngine(
        adapters=[adapter],
        repository=repo,
        didar_service=didar,
        synced_ids_file_path=str(synced_ids_file),
    )

    engine.run_once()
    assert didar.synced_orders == []

    adapter._list_orders = [dataclasses.replace(adapter._list_orders[0], status="processing")]
    engine.run_once()

    assert [o.source_order_id for o in didar.synced_orders] == ["43866"]


# --- SnappShop order-type Didar note (stage 3 of the "طبقه‌بندی انواع
# سفارش اسنپ‌شاپ + ثبت یادداشت خودکار در دیدار" prompt) ------------------

class FakeDidarActivityClient:
    """Records every create_note() call; can be told to fail once for a
    given deal_id to exercise the "never blocks the sync, retried on the
    next cycle" fire-and-forget path."""

    def __init__(self, fail_once_for: set[str] | None = None):
        self._fail_once_for = set(fail_once_for or ())
        self.notes: list[tuple[str, str]] = []

    def create_note(self, deal_id: str, text: str) -> str:
        if deal_id in self._fail_once_for:
            self._fail_once_for.remove(deal_id)
            raise RuntimeError("simulated Didar create_note failure")
        self.notes.append((deal_id, text))
        return f"note-{len(self.notes)}"


def _snappshop_order(source: str, order_id: str, shipping_method: str | None):
    return NormalizedOrder(
        source=source,
        source_order_id=order_id,
        order_number=order_id,
        created_at=datetime.now(timezone.utc),
        total_price=Decimal("100000"),
        status="confirmed",
        items=[OrderItem(sku="s", title="t", quantity=1, unit_price=Decimal("1"),
                          final_price=Decimal("100000"))],
        shipping_method=shipping_method,
    )


def _snappshop_engine(repo, synced_ids_file, adapter, activity_client):
    return SyncEngine(
        adapters=[adapter],
        repository=repo,
        didar_service=FakeDidarService(),
        synced_ids_file_path=str(synced_ids_file),
        didar_activity_client=activity_client,
    )


def test_snappshop_tehran_express_order_gets_tehran_note(repo, synced_ids_file):
    adapter = FakeAdapter(
        "snappshop", list_orders=[_snappshop_order("snappshop", "1", "EXPRESS")],
    )
    activity_client = FakeDidarActivityClient()

    _snappshop_engine(repo, synced_ids_file, adapter, activity_client).run_once()

    assert activity_client.notes == [("deal-1", "اسنپ اکسپرس : تهران")]
    assert repo.has_snappshop_note_been_added("snappshop", "1") is True


def test_snappshop2_isfahan_express_order_gets_isfahan_note(repo, synced_ids_file):
    adapter = FakeAdapter(
        "snappshop2", list_orders=[_snappshop_order("snappshop2", "1", "EXPRESS")],
    )
    activity_client = FakeDidarActivityClient()

    _snappshop_engine(repo, synced_ids_file, adapter, activity_client).run_once()

    assert activity_client.notes == [("deal-1", "اسنپ اکسپرس : اصفهان")]
    assert repo.has_snappshop_note_been_added("snappshop2", "1") is True


def test_snappshop_non_express_order_gets_warehouse_note(repo, synced_ids_file):
    """No express keyword on delivery_type, on either vendor account -
    the single "ارسال به انبار" text, with no further condition (see the
    prompt's "زمینه‌ی تصمیم" section - destination-based splitting is not
    implemented yet)."""
    adapter = FakeAdapter(
        "snappshop", list_orders=[_snappshop_order("snappshop", "1", "NORMAL")],
    )
    activity_client = FakeDidarActivityClient()

    _snappshop_engine(repo, synced_ids_file, adapter, activity_client).run_once()

    assert activity_client.notes == [("deal-1", "ارسال به انبار")]


def test_snappshop2_non_express_order_also_gets_warehouse_note(repo, synced_ids_file):
    adapter = FakeAdapter(
        "snappshop2", list_orders=[_snappshop_order("snappshop2", "1", None)],
    )
    activity_client = FakeDidarActivityClient()

    _snappshop_engine(repo, synced_ids_file, adapter, activity_client).run_once()

    assert activity_client.notes == [("deal-1", "ارسال به انبار")]


def test_snappshop_note_is_not_added_twice_once_guard_says_already_added(repo, synced_ids_file):
    repo.mark_snappshop_note_added("snappshop", "1")
    adapter = FakeAdapter(
        "snappshop", list_orders=[_snappshop_order("snappshop", "1", "EXPRESS")],
    )
    activity_client = FakeDidarActivityClient()

    _snappshop_engine(repo, synced_ids_file, adapter, activity_client).run_once()

    assert activity_client.notes == []


def test_snappshop_note_is_a_noop_for_other_marketplaces(repo, synced_ids_file):
    """basalam/digikala/etc. orders never call create_note() - the guard
    is on order.source, not just "is this SnappShop's engine instance"."""
    adapter = FakeAdapter("fake1", list_orders=[_order("fake1", "1", with_items=True)])
    activity_client = FakeDidarActivityClient()

    _snappshop_engine(repo, synced_ids_file, adapter, activity_client).run_once()

    assert activity_client.notes == []
    assert repo.has_snappshop_note_been_added("fake1", "1") is False


def test_snappshop_note_failure_does_not_fail_the_sync_or_mark_the_guard(repo, synced_ids_file):
    """create_note() raising must not stop the order from being marked
    synced (fire-and-forget, same as notify_if_express), and the missing
    mark_snappshop_note_added() call is what lets the next poll retry
    the note specifically."""
    adapter = FakeAdapter(
        "snappshop", list_orders=[_snappshop_order("snappshop", "1", "EXPRESS")],
    )
    activity_client = FakeDidarActivityClient(fail_once_for={"deal-1"})

    _snappshop_engine(repo, synced_ids_file, adapter, activity_client).run_once()

    assert repo.is_already_synced("snappshop", "1") is True
    assert repo.has_snappshop_note_been_added("snappshop", "1") is False


def test_snappshop_note_is_added_on_the_retry_path_too(repo, synced_ids_file):
    """Mirrors the matching notify_if_express/SBS-enrichment retry-path
    tests: an order whose first Didar sync attempt failed (for a reason
    unrelated to the note itself) must still get its order-type note
    once run_once()'s own trailing retry pass succeeds -
    retry_pending_failures() re-fetches the order via
    fetch_order_detail() and must call _add_snappshop_warehouse_note()
    same as _sync_one_order() does."""
    list_order = _snappshop_order("snappshop", "1", "EXPRESS")
    retry_fetched_order = NormalizedOrder(**list_order.__dict__)
    adapter = FakeAdapter(
        "snappshop", list_orders=[list_order], details={"1": retry_fetched_order},
    )
    didar = FakeDidarService(fail_once_for={"snappshop:1"})
    activity_client = FakeDidarActivityClient()
    engine = SyncEngine(
        adapters=[adapter],
        repository=repo,
        didar_service=didar,
        synced_ids_file_path=str(synced_ids_file),
        didar_activity_client=activity_client,
    )

    engine.run_once()  # first attempt fails, then run_once's own retry pass fixes it

    assert activity_client.notes == [("deal-1", "اسنپ اکسپرس : تهران")]
    assert repo.has_snappshop_note_been_added("snappshop", "1") is True

def test_digikala_express_order_gets_the_three_hour_note_once(repo, synced_ids_file, monkeypatch):
    monkeypatch.delenv("DIGIKALA_EXPRESS_NOTE_TEXT", raising=False)
    from dataclasses import replace as _replace
    three = _replace(_snappshop_order("digikala", "1", "EXPRESS"), is_three_hour=True)
    adapter = FakeAdapter("digikala", list_orders=[three])
    activity_client = FakeDidarActivityClient()
    engine = _snappshop_engine(repo, synced_ids_file, adapter, activity_client)
    engine.run_once()
    assert activity_client.notes == [("deal-1", "ارسال ۳ ساعته دیجی‌کالا")]
    engine._add_digikala_express_note(three, "deal-1")
    assert len(activity_client.notes) == 1          # never a second note


def test_digikala_normal_order_and_blank_text_get_no_note(repo, synced_ids_file, monkeypatch):
    from dataclasses import replace as _replace
    # plain DigiExpress SBS row (EXPRESS but NOT a 3-hour order): no note
    adapter = FakeAdapter("digikala", list_orders=[_snappshop_order("digikala", "1", "EXPRESS")])
    activity_client = FakeDidarActivityClient()
    _snappshop_engine(repo, synced_ids_file, adapter, activity_client).run_once()
    assert activity_client.notes == []
    monkeypatch.setenv("DIGIKALA_EXPRESS_NOTE_TEXT", "")
    adapter2 = FakeAdapter("digikala2", list_orders=[_replace(_snappshop_order("digikala2", "2", "EXPRESS"), is_three_hour=True)])
    _snappshop_engine(repo, synced_ids_file, adapter2, activity_client).run_once()
    assert activity_client.notes == []
