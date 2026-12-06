import json as _json
from datetime import datetime, timedelta, timezone

import pytest
import respx
import httpx

from src.config import DidarConfig
from src.didar.activity_client import DidarActivityClient, POST_SALE_CHECKLIST
from src.didar.scheduling import compute_checklist_due_dates

_CFG_WITH_TYPES = DidarConfig(
    base_url="https://app.didar.me/api", api_key="test-key",
    activity_type_new_call_id="type-new-call",
    activity_type_sms1_id="type-sms1",
    activity_type_sms2_id="type-sms2",
    activity_type_sms3_id="type-sms3",
    activity_type_ship_id="type-ship",
    activity_type_satisfaction_call_id="type-satisfaction-call",
)
_CFG_MISSING_SMS2 = DidarConfig(
    base_url="https://app.didar.me/api", api_key="test-key",
    activity_type_new_call_id="type-new-call",
    activity_type_sms1_id="type-sms1",
    activity_type_sms2_id="",
    activity_type_sms3_id="type-sms3",
    activity_type_ship_id="type-ship",
    activity_type_satisfaction_call_id="type-satisfaction-call",
)
_DUE = datetime(2026, 8, 27, 12, 0, tzinfo=timezone.utc)
_REGISTERED = datetime(2026, 8, 27, 6, 0, tzinfo=timezone.utc)
_SHIP = datetime(2026, 8, 29, 18, 0, tzinfo=timezone.utc)


@respx.mock
def test_create_activity_sends_confirmed_fields():
    route = respx.post("https://app.didar.me/api/activity/save").mock(
        return_value=httpx.Response(200, json={"Response": {"Id": "a-1"}})
    )

    client = DidarActivityClient(config=_CFG_WITH_TYPES)
    activity_id = client.create_activity(
        deal_id="deal-1", title="تماس جدید", activity_type_id="type-new-call", due_date=_DUE,
    )

    assert activity_id == "a-1"
    body = route.calls[0].request.content
    assert b'"ActivityTypeId":"type-new-call"' in body
    assert "تماس جدید".encode() in body
    assert b'"DealId":"deal-1"' in body
    assert b'"IsDone":false' in body
    assert b"OwnerId" not in body  # omitted when default_owner_id is unset


@respx.mock
def test_create_activity_includes_owner_id_when_configured():
    cfg = DidarConfig(
        base_url="https://app.didar.me/api", api_key="test-key",
        default_owner_id="owner-1",
    )
    route = respx.post("https://app.didar.me/api/activity/save").mock(
        return_value=httpx.Response(200, json={"Response": {"Id": "a-1"}})
    )

    client = DidarActivityClient(config=cfg)
    client.create_activity(deal_id="deal-1", title="x", activity_type_id="t", due_date=_DUE)

    body = route.calls[0].request.content
    assert b'"OwnerId":"owner-1"' in body


@respx.mock
def test_create_post_sale_checklist_creates_every_item_in_order():
    route = respx.post("https://app.didar.me/api/activity/save").mock(
        return_value=httpx.Response(200, json={"Response": {"Id": "a-x"}})
    )

    client = DidarActivityClient(config=_CFG_WITH_TYPES)
    client.create_post_sale_checklist(
        deal_id="deal-1", order_registered_at=_REGISTERED, ship_time=_SHIP,
    )

    assert route.call_count == len(POST_SALE_CHECKLIST)
    sent = [_json.loads(call.request.content)["Activity"] for call in route.calls]
    sent_titles = [a["Title"] for a in sent]
    assert sent_titles == [title for title, _ in POST_SALE_CHECKLIST]

    expected_due_dates = compute_checklist_due_dates(
        order_registered_at=_REGISTERED, ship_time=_SHIP,
    )
    for activity in sent:
        expected = expected_due_dates[activity["Title"]]
        expected_str = (
            expected.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.")
            + f"{expected.microsecond // 1000:03d}Z"
        )
        assert activity["DueDate"] == expected_str


@respx.mock
def test_create_post_sale_checklist_defaults_ship_time_when_missing():
    # Client instruction (2026-08-29): a source whose adapter doesn't
    # expose a real ship_time (everything except Basalam right now)
    # must still get the checklist, anchored to
    # order_registered_at + 2 days instead of being skipped.
    activity_route = respx.post("https://app.didar.me/api/activity/save").mock(
        return_value=httpx.Response(200, json={"Response": {"Id": "a-x"}})
    )

    client = DidarActivityClient(config=_CFG_WITH_TYPES)
    client.create_post_sale_checklist(
        deal_id="deal-1", order_registered_at=_REGISTERED, ship_time=None,
    )

    assert activity_route.call_count == 6
    expected_due_dates = compute_checklist_due_dates(
        order_registered_at=_REGISTERED,
        ship_time=_REGISTERED + timedelta(days=2),
    )
    for call in activity_route.calls:
        activity = _json.loads(call.request.content)["Activity"]
        expected = expected_due_dates[activity["Title"]]
        expected_str = (
            expected.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.")
            + f"{expected.microsecond // 1000:03d}Z"
        )
        assert activity["DueDate"] == expected_str


@respx.mock
def test_create_post_sale_checklist_attaches_photo_to_ship_item_only():
    """Confirmed 2026-09 flow: create the Activity first via
    /activity/save (no attachment fields in that body at all), THEN
    attach the photo via a separate /activity/AttachFilesToActivity
    call keyed by that Activity's own Id - see module docstring."""
    save_route = respx.post("https://app.didar.me/api/activity/save").mock(
        side_effect=[
            httpx.Response(200, json={"Response": {"Id": f"a-{i}"}}) for i in range(6)
        ]
    )
    attach_route = respx.post("https://app.didar.me/api/activity/AttachFilesToActivity").mock(
        return_value=httpx.Response(
            200, json={"Response": {"Key": "k1", "Size": 123, "Type": "image/jpeg", "Name": "photo.jpg"}}
        )
    )

    client = DidarActivityClient(config=_CFG_WITH_TYPES)
    client.create_post_sale_checklist(
        deal_id="deal-1",
        order_registered_at=_REGISTERED,
        ship_time=_SHIP,
        ship_attachments=[(b"fake-bytes", "photo.jpg", "image/jpeg")],
    )

    # /activity/save bodies never contain attachment fields anymore.
    for call in save_route.calls:
        body = _json.loads(call.request.content)
        assert "NewAttachments" not in body

    # exactly one attach call, for the ship item's own Activity Id.
    assert attach_route.call_count == 1
    ship_index = [title for title, _ in POST_SALE_CHECKLIST].index("ارسال محصول")
    expected_activity_id = f"a-{ship_index}"
    attach_call = attach_route.calls[0].request
    assert f'name="activityId"' in attach_call.content.decode("utf-8", errors="ignore")
    assert expected_activity_id.encode() in attach_call.content
    assert b'name="uploads"' in attach_call.content
    assert b"fake-bytes" in attach_call.content


@respx.mock
def test_create_post_sale_checklist_attaches_a_photo_per_line_item():
    """Regression test for a real production bug (client feedback,
    2026-09): an order with more than one product must get EVERY
    product's photo attached to the "ارسال محصول" Activity, not just
    the first one."""
    respx.post("https://app.didar.me/api/activity/save").mock(
        side_effect=[
            httpx.Response(200, json={"Response": {"Id": f"a-{i}"}}) for i in range(6)
        ]
    )
    attach_route = respx.post("https://app.didar.me/api/activity/AttachFilesToActivity").mock(
        return_value=httpx.Response(
            200, json={"Response": {"Key": "k1", "Size": 123, "Type": "image/jpeg", "Name": "photo.jpg"}}
        )
    )

    client = DidarActivityClient(config=_CFG_WITH_TYPES)
    client.create_post_sale_checklist(
        deal_id="deal-1",
        order_registered_at=_REGISTERED,
        ship_time=_SHIP,
        ship_attachments=[
            (b"fake-bytes-1", "photo1.jpg", "image/jpeg"),
            (b"fake-bytes-2", "photo2.jpg", "image/jpeg"),
            (b"fake-bytes-3", "photo3.jpg", "image/jpeg"),
        ],
    )

    # Photos are sent together in ONE request (Didar answered "417
    # Expectation Failed" to back-to-back single-photo requests - see
    # DidarActivityClient.attach_photos_to_activity).
    assert attach_route.call_count == 1
    ship_index = [title for title, _ in POST_SALE_CHECKLIST].index("ارسال محصول")
    expected_activity_id = f"a-{ship_index}"
    sent = attach_route.calls[0].request.content
    assert expected_activity_id.encode() in sent
    assert sent.count(b'name="uploads"') == 3
    for expected in (b"fake-bytes-1", b"fake-bytes-2", b"fake-bytes-3"):
        assert expected in sent


@respx.mock
def test_create_post_sale_checklist_continues_after_one_photo_attach_fails():
    """One bad/failing photo must not block the rest of the order's
    photos from being attached."""
    respx.post("https://app.didar.me/api/activity/save").mock(
        side_effect=[
            httpx.Response(200, json={"Response": {"Id": f"a-{i}"}}) for i in range(6)
        ]
    )
    attach_route = respx.post("https://app.didar.me/api/activity/AttachFilesToActivity").mock(
        side_effect=[
            httpx.Response(500, json={"Error": "boom"}),   # both photos in one request: rejected
            httpx.Response(400, json={"Error": "bad file"}),  # photo 1 on its own: rejected, not retried
            httpx.Response(
                200, json={"Response": {"Key": "k1", "Size": 123, "Type": "image/jpeg", "Name": "photo2.jpg"}}
            ),
        ]
    )

    client = DidarActivityClient(config=_CFG_WITH_TYPES)
    client.create_post_sale_checklist(
        deal_id="deal-1",
        order_registered_at=_REGISTERED,
        ship_time=_SHIP,
        ship_attachments=[
            (b"fake-bytes-1", "photo1.jpg", "image/jpeg"),
            (b"fake-bytes-2", "photo2.jpg", "image/jpeg"),
        ],
    )

    assert attach_route.call_count == 3
    assert b"fake-bytes-1" in attach_route.calls[1].request.content
    assert b"fake-bytes-2" in attach_route.calls[2].request.content


@respx.mock
def test_attach_photo_to_activity_posts_multipart_with_activity_id():
    attach_route = respx.post("https://app.didar.me/api/activity/AttachFilesToActivity").mock(
        return_value=httpx.Response(
            200, json={"Response": {"Key": "k1", "Size": 123, "Type": "image/jpeg", "Name": "photo.jpg"}}
        )
    )

    client = DidarActivityClient(config=_CFG_WITH_TYPES)
    client.attach_photo_to_activity(
        activity_id="a-42",
        file_bytes=b"fake-bytes",
        filename="photo.jpg",
        content_type="image/jpeg",
    )

    assert attach_route.call_count == 1
    sent = attach_route.calls[0].request.content
    assert b"a-42" in sent
    assert b"fake-bytes" in sent
    assert b'name="activityId"' in sent
    assert b'name="uploads"' in sent


@respx.mock
def test_create_post_sale_checklist_skipped_entirely_when_a_type_is_unconfigured():
    """All-or-nothing on config (see module docstring) - a half-built
    checklist would be more confusing than none."""
    route = respx.post("https://app.didar.me/api/activity/save")

    client = DidarActivityClient(config=_CFG_MISSING_SMS2)
    client.create_post_sale_checklist(
        deal_id="deal-1", order_registered_at=_REGISTERED, ship_time=_SHIP,
    )

    assert not route.called


@respx.mock
def test_create_post_sale_checklist_continues_after_one_item_fails():
    """One item's request failing must not stop the rest of the
    checklist from being attempted. Uses a 400 (non-retryable per
    http_utils.is_retryable_http_error) so the failure is immediate,
    rather than a 5xx which would trigger default_retry's real
    exponential-backoff sleeps and slow this test down."""
    call_count = {"n": 0}

    def _responder(request):
        call_count["n"] += 1
        if call_count["n"] == 2:
            return httpx.Response(400, json={"error": "boom"})
        return httpx.Response(200, json={"Response": {"Id": "a-x"}})

    route = respx.post("https://app.didar.me/api/activity/save").mock(side_effect=_responder)

    client = DidarActivityClient(config=_CFG_WITH_TYPES)
    client.create_post_sale_checklist(
        deal_id="deal-1", order_registered_at=_REGISTERED, ship_time=_SHIP,
    )

    # Every item was attempted (6 calls) despite the one 400 in the middle.
    assert route.call_count == len(POST_SALE_CHECKLIST)


@respx.mock
def test_photos_fall_back_to_one_request_each_and_retry_a_417():
    """Regression (2026-09, Digikala shipment 383265431): Didar answered
    "417 Expectation Failed" to the second photo of a 2-product order, so
    only one photo ever reached the CRM. If the combined upload is
    rejected, each photo is retried on its own, and a 417 is retried after
    a short wait."""
    attach_route = respx.post("https://app.didar.me/api/activity/AttachFilesToActivity").mock(
        side_effect=[
            httpx.Response(417),  # both photos together
            httpx.Response(200, json={"Response": {"Key": "k1"}}),  # photo 1
            httpx.Response(417),  # photo 2, first try
            httpx.Response(200, json={"Response": {"Key": "k2"}}),  # photo 2, retry
        ]
    )

    client = DidarActivityClient(config=_CFG_WITH_TYPES)
    client.attach_photos_to_activity(
        "a-42",
        [
            (b"fake-bytes-1", "photo1.jpg", "image/jpeg"),
            (b"fake-bytes-2", "photo2.jpg", "image/jpeg"),
        ],
    )

    assert attach_route.call_count == 4
    assert b"fake-bytes-2" in attach_route.calls[2].request.content
    assert b"fake-bytes-2" in attach_route.calls[3].request.content


@respx.mock
def test_photo_upload_that_keeps_failing_never_raises():
    attach_route = respx.post("https://app.didar.me/api/activity/AttachFilesToActivity").mock(
        return_value=httpx.Response(417)
    )

    client = DidarActivityClient(config=_CFG_WITH_TYPES)
    client.attach_photos_to_activity("a-42", [(b"fake-bytes", "photo.jpg", "image/jpeg")])

    assert attach_route.call_count == 3  # first try + 2 retries


# --- create_note() (stage 2 of the "طبقه‌بندی انواع سفارش اسنپ‌شاپ" prompt) -
# A separate method from create_activity() on purpose - see its docstring
# - so it gets its own dedicated coverage rather than being folded into
# the checklist tests above.

@respx.mock
def test_create_note_sends_the_exact_documented_body():
    route = respx.post("https://app.didar.me/api/activity/save").mock(
        return_value=httpx.Response(200, json={"Response": {"Id": "note-1"}})
    )

    client = DidarActivityClient(config=_CFG_WITH_TYPES)
    activity_id = client.create_note(deal_id="deal-9", text="ارسال به انبار")

    assert activity_id == "note-1"
    body = _json.loads(route.calls[0].request.content)
    assert body == {
        "Activity": {
            "ActivityTypeId": "00000000-0000-0000-0000-000000000000",
            "ResultNote": "ارسال به انبار",
            "IsDone": True,
            "DealId": "deal-9",
        }
    }
    # No Title/DueDate/OwnerId - this is a plain note, not a planned
    # checklist item (see create_activity()'s body for comparison).
    assert "Title" not in body["Activity"]
    assert "DueDate" not in body["Activity"]
    assert "OwnerId" not in body["Activity"]


@respx.mock
def test_create_note_propagates_a_failed_response():
    """create_note() does NOT catch its own errors (see its docstring) -
    a non-2xx response must reach the caller (sync_engine.py, stage 3)
    exactly like create_activity() does, so the caller's fire-and-forget
    wrapper is what decides not to fail the sync."""
    respx.post("https://app.didar.me/api/activity/save").mock(
        return_value=httpx.Response(400, json={"message": "invalid DealId"})
    )

    client = DidarActivityClient(config=_CFG_WITH_TYPES)
    with pytest.raises(httpx.HTTPStatusError):
        client.create_note(deal_id="bad-deal", text="ارسال به انبار")


@respx.mock
def test_ship_activity_advance_moves_only_ship_item_one_day_earlier():
    # Client request 2026-10: Digikala orders' "ارسال محصول" is due 1 day earlier.
    activity_route = respx.post("https://app.didar.me/api/activity/save").mock(
        return_value=httpx.Response(200, json={"Response": {"Id": "a-x"}})
    )
    client = DidarActivityClient(config=_CFG_WITH_TYPES)
    client.create_post_sale_checklist(
        deal_id="deal-1", order_registered_at=_REGISTERED, ship_time=_SHIP,
        ship_activity_advance=timedelta(days=1),
    )
    expected = compute_checklist_due_dates(order_registered_at=_REGISTERED, ship_time=_SHIP)
    expected["ارسال محصول"] = _SHIP - timedelta(days=1)
    assert activity_route.call_count == 6
    for call in activity_route.calls:
        activity = _json.loads(call.request.content)["Activity"]
        want = expected[activity["Title"]]
        want_str = want.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{want.microsecond // 1000:03d}Z"
        assert activity["DueDate"] == want_str


@respx.mock
def test_skip_titles_leaves_those_checklist_items_out():
    route = respx.post("https://app.didar.me/api/activity/save").mock(
        return_value=httpx.Response(200, json={"Response": {"Id": "a-x"}})
    )
    DidarActivityClient(config=_CFG_WITH_TYPES).create_post_sale_checklist(
        deal_id="deal-1", order_registered_at=_REGISTERED, ship_time=_SHIP,
        skip_titles=frozenset({"تماس جدید", "پیامک 2"}),
    )
    titles = [_json.loads(c.request.content)["Activity"]["Title"] for c in route.calls]
    assert titles == ["پیامک 1", "ارسال محصول", "پیامک 3", "تماس رضایت"]


@respx.mock
def test_a_skipped_item_with_an_unconfigured_type_does_not_cancel_the_checklist():
    route = respx.post("https://app.didar.me/api/activity/save").mock(
        return_value=httpx.Response(200, json={"Response": {"Id": "a-x"}})
    )
    DidarActivityClient(config=_CFG_MISSING_SMS2).create_post_sale_checklist(
        deal_id="deal-1", order_registered_at=_REGISTERED, ship_time=_SHIP,
        skip_titles=frozenset({"پیامک 2"}),
    )
    assert route.call_count == len(POST_SALE_CHECKLIST) - 1
