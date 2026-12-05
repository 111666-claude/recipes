"""
Verification suite for the recoverable connector outbox.

Covers the requirements for shopping-list entry create/update/delete sync:

* durable delivery records (ConnectorOutboxEvent) with a stable event_id and a
  per-space monotonic sequence (explainable same-space order);
* records are written from the signal path / explicit bulk hand-off and
  delivery is kicked only after commit;
* fault-injecting fake connector -> bounded exponential backoff retries,
  stable event id across attempts, bounded max attempts -> dead letter;
* a bounded full wake queue no longer loses events (the DB table is the queue);
* restart simulation via a fresh dispatcher over the same durable DB, including
  recovery of rows left in ``processing``;
* space isolation: per-space FIFO and independent sequences;
* disabled ConnectorConfig stops sending (also for events already retrying);
* the HomeAssistant adapter keeps its request/format/error-swallow behaviour.

The tests drive ``OutboxDispatcher.process_due_events()`` synchronously (same
DB connection as the test) for deterministic assertions; one test exercises the
real background worker thread with committed data.
"""

import asyncio
import time
import uuid
from datetime import timedelta
from decimal import Decimal
from typing import List, Optional
from unittest.mock import Mock, patch

import pytest
from aiohttp import ClientResponseError
from django.contrib import auth
from django.db.models.signals import post_delete, post_save
from django.utils import timezone
from django_scopes import scopes_disabled

from cookbook.connectors.connector import ShoppingListEntryDTO, UserDTO
from cookbook.connectors.connector_manager import ActionType, ConnectorManager
from cookbook.connectors.outbox import (
    ACTION_CREATED,
    ACTION_DELETED,
    ACTION_UPDATED,
    OutboxDispatcher,
    OutboxEvent,
    OutboxSequence,
    record_outbox_event,
)
from cookbook.models import ConnectorConfig, Food, ShoppingListEntry


# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------


class CallLog:
    """Thread-safe shared record of every connector invocation.

    Scripted faults are keyed by food name so a single fake connector can
    fail the first N attempts of one event and then succeed.
    """

    def __init__(self):
        self.calls: List[dict] = []
        self.fail_first_n = {}
        self.always_fail = set()

    def record(self, label: str, action: str, dto: ShoppingListEntryDTO) -> None:
        self.calls.append(
            {
                "label": label,
                "action": action,
                "food": dto.food_name,
                "event_id": dto.event_id,
            }
        )
        prior = sum(1 for c in self.calls if c["food"] == dto.food_name and c["action"] == action)
        if dto.food_name in self.always_fail:
            raise RuntimeError(f"injected permanent connector failure for {dto.food_name}")
        if prior <= self.fail_first_n.get(dto.food_name, 0):
            raise RuntimeError(f"injected transient connector failure for {dto.food_name} (attempt {prior})")


class FaultyFakeConnector:
    """A Connector implementation whose calls are logged and can be faulted."""

    def __init__(self, config: ConnectorConfig, log: CallLog, label: Optional[str] = None):
        self.config = config
        self.log = log
        self.label = label or config.name
        self.close_count = 0

    async def _handle(self, action: str, dto: ShoppingListEntryDTO) -> None:
        # Simulate connector latency/task boundary like the real adapters.
        await asyncio.sleep(0)
        self.log.record(self.label, action, dto)

    async def on_shopping_list_entry_created(self, instance: ShoppingListEntryDTO) -> None:
        await self._handle(ACTION_CREATED, instance)

    async def on_shopping_list_entry_updated(self, instance: ShoppingListEntryDTO) -> None:
        await self._handle(ACTION_UPDATED, instance)

    async def on_shopping_list_entry_deleted(self, instance: ShoppingListEntryDTO) -> None:
        await self._handle(ACTION_DELETED, instance)

    async def close(self) -> None:
        self.close_count += 1


def fake_connector_factory(log: CallLog):
    """Build a fresh fake per resolved config; keep the instances for inspection."""
    fakes: List[FaultyFakeConnector] = []

    def factory(config: ConnectorConfig) -> FaultyFakeConnector:
        fake = FaultyFakeConnector(config, log)
        fakes.append(fake)
        return fake

    factory.fakes = fakes
    return factory


# ---------------------------------------------------------------------------
# Factories / helpers
# ---------------------------------------------------------------------------


def make_user(client_fixture):
    return auth.get_user(client_fixture)


def create_entry(space, user, food_name: str, amount=1) -> ShoppingListEntry:
    with scopes_disabled():
        food = Food.objects.create(name=food_name, space=space)
        return ShoppingListEntry.objects.create(
            food=food,
            space=space,
            created_by=user,
            amount=Decimal(str(amount)),
        )


def create_config(space, user, name: str, *, enabled: bool = True) -> ConnectorConfig:
    with scopes_disabled():
        return ConnectorConfig.objects.create(
            name=name,
            type=ConnectorConfig.HOMEASSISTANT,
            enabled=enabled,
            url="http://ha.example/api/",
            token="secret-token",
            todo_entity="todo.shopping",
            on_shopping_list_entry_created_enabled=True,
            on_shopping_list_entry_updated_enabled=True,
            on_shopping_list_entry_deleted_enabled=True,
            supports_description_field=True,
            space=space,
            created_by=user,
        )


def refresh(event: OutboxEvent) -> OutboxEvent:
    return OutboxEvent.objects.get(pk=event.pk)


def force_due(event: OutboxEvent) -> None:
    OutboxEvent.objects.filter(pk=event.pk).update(next_attempt_at=timezone.now())


def drain(dispatcher: OutboxDispatcher, timeout: float = 5.0) -> None:
    """Drive synchronous sweeps with short real backoffs until the table settles."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        dispatcher.process_due_events()
        with scopes_disabled():
            unsettled = OutboxEvent.objects.filter(
                status__in=[OutboxEvent.Status.PENDING, OutboxEvent.Status.PROCESSING]
            ).count()
        if unsettled == 0:
            return
        time.sleep(0.01)
    raise AssertionError("outbox dispatcher did not settle within timeout")


@pytest.fixture()
def call_log():
    return CallLog()


# ---------------------------------------------------------------------------
# 1. Durable records, stable ids, per-space sequence and payload snapshot
# ---------------------------------------------------------------------------


def test_outbox_records_have_stable_ids_independent_per_space_sequence_and_snapshot(
    space_1, space_2, u1_s1, u1_s2
):
    user_1 = make_user(u1_s1)
    user_2 = make_user(u1_s2)

    e1 = create_entry(space_1, user_1, "snapshot-alpha")
    e2 = create_entry(space_1, user_1, "snapshot-beta", amount=2.5)
    e3 = create_entry(space_2, user_2, "snapshot-gamma")

    ev1 = record_outbox_event(ACTION_CREATED, e1)
    ev2 = record_outbox_event(ACTION_UPDATED, e2)
    ev3 = record_outbox_event(ACTION_DELETED, e3)

    # Stable unique event ids (UUID), distinct per event.
    assert isinstance(ev1.event_id, uuid.UUID)
    assert {ev1.event_id, ev2.event_id, ev3.event_id}.__len__() == 3

    # Per-space monotonic sequence, independent counters per space.
    assert (ev1.space_id, ev1.seq) == (space_1.id, 1)
    assert (ev2.space_id, ev2.seq) == (space_1.id, 2)
    assert (ev3.space_id, ev3.seq) == (space_2.id, 1)

    space1_seqs = list(
        OutboxEvent.objects.filter(space_id=space_1.id).order_by("seq").values_list("seq", flat=True)
    )
    space2_seqs = list(
        OutboxEvent.objects.filter(space_id=space_2.id).order_by("seq").values_list("seq", flat=True)
    )
    assert space1_seqs == [1, 2]
    assert space2_seqs == [1]
    assert OutboxSequence.objects.get(space_id=space_1.id).next_seq == 3
    assert OutboxSequence.objects.get(space_id=space_2.id).next_seq == 2

    # JSON snapshot reconstructs the same DTO data (Decimal amount preserved).
    dto2 = ShoppingListEntryDTO.from_outbox_payload(ev2.payload, event_id=ev2.event_id)
    assert dto2.food_name == e2.food.name
    assert dto2.amount == Decimal("2.5")
    assert dto2.base_unit is None
    assert dto2.created_by.username == user_1.username
    assert dto2.event_id == str(ev2.event_id)

    # A delete event remains deliverable from the snapshot after the entry row is gone.
    e3.delete()
    dto3 = ShoppingListEntryDTO.from_outbox_payload(ev3.payload)
    assert dto3.food_name == "snapshot-gamma"
    assert dto3.created_by.username == user_2.username


# ---------------------------------------------------------------------------
# 2. Happy path: explainable same-space order + stable id reaching connectors
# ---------------------------------------------------------------------------


def test_delivery_runs_in_per_space_sequence_order_with_stable_event_ids(
    space_1, u1_s1, call_log
):
    user = make_user(u1_s1)
    create_config(space_1, user, "cfg-order")
    names = ["order-apple", "order-banana", "order-cherry"]
    entries = [create_entry(space_1, user, name) for name in names]
    factory = fake_connector_factory(call_log)
    dispatcher = OutboxDispatcher(connector_factory=factory, base_delay=0.01, poll_interval=0.01)

    events = [record_outbox_event(ACTION_CREATED, entry) for entry in entries]

    processed = dispatcher.process_due_events()
    assert processed == 3

    for event in events:
        stored = refresh(event)
        assert stored.status == OutboxEvent.Status.DELIVERED
        assert stored.attempts == 1
        assert stored.delivered_at is not None

    # Connector invocations happened in seq order (the explainable order).
    assert [call["food"] for call in call_log.calls] == names
    by_food = {event.payload["food_name"]: event for event in events}
    for call in call_log.calls:
        assert call["event_id"] == str(by_food[call["food"]].event_id)

    # One cached fake connector served all three events.
    assert len(factory.fakes) == 1
    assert factory.fakes[0].close_count == 0


# ---------------------------------------------------------------------------
# 3. Faulty connector: bounded backoff, gating, stable id across attempts
# ---------------------------------------------------------------------------


def test_failing_connector_retries_with_bounded_backoff_and_stable_id(
    space_1, u1_s1, call_log
):
    user = make_user(u1_s1)
    create_config(space_1, user, "cfg-retry")
    call_log.fail_first_n["retry-flaky"] = 2  # first two attempts fail

    entry = create_entry(space_1, user, "retry-flaky", amount=3)
    event = record_outbox_event(ACTION_CREATED, entry, max_attempts=5)

    dispatcher = OutboxDispatcher(
        connector_factory=fake_connector_factory(call_log), base_delay=100.0, max_delay=100.0
    )

    # Backoff is exponential and capped (bounded).
    backoff = OutboxDispatcher(connector_factory=fake_connector_factory(call_log), base_delay=1.0, max_delay=60.0)
    assert [backoff._backoff_delay_seconds(attempt) for attempt in (1, 2, 3, 4, 5, 6, 7)] == [
        1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 60.0
    ]

    # Attempt 1 fails -> PENDING with a far-future next_attempt_at.
    assert dispatcher.process_due_events() == 1
    stored = refresh(event)
    assert stored.status == OutboxEvent.Status.PENDING
    assert stored.attempts == 1
    assert stored.next_attempt_at > timezone.now() + timedelta(seconds=90)
    assert "injected transient" in stored.last_error
    assert len(call_log.calls) == 1
    assert call_log.calls[0]["event_id"] == str(event.event_id)

    # Backoff deadline not reached: the head is not claimed again.
    assert dispatcher.process_due_events() == 0
    assert refresh(event).attempts == 1
    assert len(call_log.calls) == 1

    # Deadline passes -> attempt 2 fails.
    force_due(event)
    assert dispatcher.process_due_events() == 1
    stored = refresh(event)
    assert stored.status == OutboxEvent.Status.PENDING
    assert stored.attempts == 2
    assert len(call_log.calls) == 2

    # Attempt 3 succeeds (scripted failures exhausted).
    force_due(event)
    assert dispatcher.process_due_events() == 1
    stored = refresh(event)
    assert stored.status == OutboxEvent.Status.DELIVERED
    assert stored.attempts == 3
    assert stored.delivered_at is not None
    assert len(call_log.calls) == 3
    assert all(call["event_id"] == str(event.event_id) for call in call_log.calls)
    assert all(call["action"] == ACTION_CREATED for call in call_log.calls)


# ---------------------------------------------------------------------------
# 4. Exhausted retries -> FAILED dead letter; same-space successor unblocks
# ---------------------------------------------------------------------------


def test_exhausted_retries_dead_letters_and_unblocks_successor(space_1, u1_s1, call_log):
    user = make_user(u1_s1)
    create_config(space_1, user, "cfg-dead")
    call_log.always_fail.add("doomed-food")

    doomed_entry = create_entry(space_1, user, "doomed-food")
    ok_entry = create_entry(space_1, user, "ok-food")
    doomed = record_outbox_event(ACTION_CREATED, doomed_entry, max_attempts=2)
    ok = record_outbox_event(ACTION_CREATED, ok_entry)

    dispatcher = OutboxDispatcher(
        connector_factory=fake_connector_factory(call_log), base_delay=100.0, max_delay=100.0
    )

    # First sweep: seq1 (doomed) attempt 1 fails and backs off; seq2 (ok) is
    # held back by per-space head-of-line ordering.
    assert dispatcher.process_due_events(max_events=1) == 1
    assert refresh(doomed).status == OutboxEvent.Status.PENDING
    assert refresh(doomed).attempts == 1
    assert refresh(ok).status == OutboxEvent.Status.PENDING
    assert refresh(ok).attempts == 0

    # Second attempt exhausts the bounded budget -> FAILED (terminal), which
    # removes the head block and lets seq2 be delivered in the same sweep.
    force_due(doomed)
    assert dispatcher.process_due_events() == 2

    doomed_stored = refresh(doomed)
    ok_stored = refresh(ok)
    assert doomed_stored.status == OutboxEvent.Status.FAILED
    assert doomed_stored.attempts == 2
    assert doomed_stored.last_error
    assert ok_stored.status == OutboxEvent.Status.DELIVERED
    assert ok_stored.attempts == 1

    food_counts = {}
    for call in call_log.calls:
        food_counts[call["food"]] = food_counts.get(call["food"], 0) + 1
    assert food_counts == {"doomed-food": 2, "ok-food": 1}


# ---------------------------------------------------------------------------
# 5. Space isolation: independent FIFO per space, other spaces progress
#    while one space's head is in backoff.
# ---------------------------------------------------------------------------


def test_spaces_are_isolated_with_independent_explainable_order(
    space_1, space_2, u1_s1, u1_s2, call_log
):
    user_1 = make_user(u1_s1)
    user_2 = make_user(u1_s2)
    create_config(space_1, user_1, "cfg-space-1")
    create_config(space_2, user_2, "cfg-space-2")

    call_log.fail_first_n["s1-flaky"] = 1

    s1_flaky_entry = create_entry(space_1, user_1, "s1-flaky")
    s2_a_entry = create_entry(space_2, user_2, "s2-a")
    s1_ok_entry = create_entry(space_1, user_1, "s1-ok")
    s2_b_entry = create_entry(space_2, user_2, "s2-b")

    e_s1_flaky = record_outbox_event(ACTION_CREATED, s1_flaky_entry)  # space1 seq1
    e_s2_a = record_outbox_event(ACTION_CREATED, s2_a_entry)          # space2 seq1
    e_s1_ok = record_outbox_event(ACTION_CREATED, s1_ok_entry)        # space1 seq2
    e_s2_b = record_outbox_event(ACTION_CREATED, s2_b_entry)            # space2 seq2

    factory = fake_connector_factory(call_log)
    dispatcher = OutboxDispatcher(connector_factory=factory, base_delay=100.0, max_delay=100.0)

    # One sweep processes: space1 head attempt1 (fails -> long backoff), then
    # the due heads of space2 (both events). Space1 seq2 stays blocked.
    assert dispatcher.process_due_events() == 3
    assert refresh(e_s1_flaky).status == OutboxEvent.Status.PENDING
    assert refresh(e_s1_flaky).attempts == 1
    assert refresh(e_s1_ok).attempts == 0
    assert refresh(e_s2_a).status == OutboxEvent.Status.DELIVERED
    assert refresh(e_s2_b).status == OutboxEvent.Status.DELIVERED

    # Time passes; space1 head retries successfully, then its seq2 follows.
    force_due(e_s1_flaky)
    assert dispatcher.process_due_events() == 2
    drain(dispatcher, timeout=2)  # no-op settle check

    for event in (e_s1_flaky, e_s1_ok, e_s2_a, e_s2_b):
        assert refresh(event).status == OutboxEvent.Status.DELIVERED

    # Sequence layout is independent per space.
    assert (e_s1_flaky.space_id, e_s1_flaky.seq) == (space_1.id, 1)
    assert (e_s1_ok.space_id, e_s1_ok.seq) == (space_1.id, 2)
    assert (e_s2_a.space_id, e_s2_a.seq) == (space_2.id, 1)
    assert (e_s2_b.space_id, e_s2_b.seq) == (space_2.id, 2)

    s1_calls = [c for c in call_log.calls if c["label"] == "cfg-space-1"]
    s2_calls = [c for c in call_log.calls if c["label"] == "cfg-space-2"]

    # Space1 order at the delivery-result level: flaky (failed attempt, then
    # success) before ok; the retry keeps the same stable event id.
    assert [c["food"] for c in s1_calls] == ["s1-flaky", "s1-flaky", "s1-ok"]
    assert {c["event_id"] for c in s1_calls if c["food"] == "s1-flaky"} == {str(e_s1_flaky.event_id)}
    assert s1_calls[-1]["event_id"] == str(e_s1_ok.event_id)

    # Space2 is untouched by space1 faults and delivered strictly in seq order.
    assert [c["food"] for c in s2_calls] == ["s2-a", "s2-b"]
    assert [c["event_id"] for c in s2_calls] == [str(e_s2_a.event_id), str(e_s2_b.event_id)]

    # One connector instance per space cache.
    assert len(factory.fakes) == 2


# ---------------------------------------------------------------------------
# 6. Full bounded wake queue: events live in the DB, nothing is dropped
# ---------------------------------------------------------------------------


def test_full_wake_queue_does_not_lose_events(space_1, u1_s1, call_log):
    user = make_user(u1_s1)
    create_config(space_1, user, "cfg-full-queue")
    factory = fake_connector_factory(call_log)
    dispatcher = OutboxDispatcher(connector_factory=factory, queue_maxsize=3, base_delay=0.01)

    # Fill the tiny bounded wake queue; subsequent kicks are dropped+counted.
    for _ in range(10):
        dispatcher.kick()
    assert dispatcher._wake.qsize() == 3
    assert dispatcher.wake_dropped == 7

    names = [f"queue-item-{index:02d}" for index in range(12)]
    entries = [create_entry(space_1, user, name) for name in names]
    events = [record_outbox_event(ACTION_CREATED, entry) for entry in entries]

    # No worker thread is running; the sweep is exactly what the periodic
    # poll / restart recovery executes.
    processed = dispatcher.process_due_events()
    assert processed == 12

    for event in events:
        assert refresh(event).status == OutboxEvent.Status.DELIVERED
        assert refresh(event).attempts == 1
    assert [call["food"] for call in call_log.calls] == names
    assert len({event.event_id for event in events}) == 12


@pytest.mark.django_db(transaction=True)
def test_background_worker_thread_delivers_burst_despite_queue_pressure(
    space_1, u1_s1, call_log
):
    """Real worker thread + committed rows + a tiny wake queue under a burst."""
    user = make_user(u1_s1)
    create_config(space_1, user, "cfg-worker-burst")
    dispatcher = OutboxDispatcher(
        connector_factory=fake_connector_factory(call_log),
        queue_maxsize=2,
        poll_interval=0.01,
        base_delay=0.0,
    )
    dispatcher.start()
    try:
        # Hammer the wake queue while the worker drains it.
        for _ in range(24):
            dispatcher.kick()

        names = [f"burst-{index:02d}-{uuid.uuid4().hex[:6]}" for index in range(12)]
        entries = [create_entry(space_1, user, name) for name in names]
        events = [record_outbox_event(ACTION_CREATED, entry) for entry in entries]
        dispatcher.kick()

        assert dispatcher.wait_until_settled(timeout=30.0, interval=0.02)
        for event in events:
            assert refresh(event).status == OutboxEvent.Status.DELIVERED
        delivered_foods = [call["food"] for call in call_log.calls]
        for name in names:
            assert delivered_foods.count(name) == 1
    finally:
        dispatcher.stop(timeout=10)


# ---------------------------------------------------------------------------
# 7. Restart simulation: fresh dispatcher over the same durable DB recovers
#    pending and stale-processing records; attempt counters and stable ids
#    survive the "restart".
# ---------------------------------------------------------------------------


def test_restart_recovers_pending_and_processing_events(space_1, u1_s1, call_log):
    user = make_user(u1_s1)
    create_config(space_1, user, "cfg-restart")
    call_log.fail_first_n["restart-flaky"] = 2

    flaky_entry = create_entry(space_1, user, "restart-flaky")
    pending_entry = create_entry(space_1, user, "restart-pending")
    stuck_entry = create_entry(space_1, user, "restart-stuck")

    e_flaky = record_outbox_event(ACTION_CREATED, flaky_entry, max_attempts=5)
    e_pending = record_outbox_event(ACTION_UPDATED, pending_entry)
    e_stuck = record_outbox_event(ACTION_DELETED, stuck_entry)

    # --- Process "A": one attempt of the flaky event, then it "crashes".
    factory_a = fake_connector_factory(call_log)
    dispatcher_a = OutboxDispatcher(
        connector_factory=factory_a, base_delay=100.0, max_delay=100.0
    )
    assert dispatcher_a.process_due_events(max_events=1) == 1
    assert refresh(e_flaky).attempts == 1
    assert len(call_log.calls) == 1  # one failed attempt before the crash

    # Simulate a worker dying after claiming e_stuck (row left in processing).
    OutboxEvent.objects.filter(pk=e_stuck.pk).update(
        status=OutboxEvent.Status.PROCESSING, attempts=1
    )

    # Discard dispatcher A and its connector instances: this is the restart.
    del dispatcher_a

    # --- Process "B": brand-new dispatcher + brand-new connector objects,
    #     same database (the durable records are the only state carried over).
    factory_b = fake_connector_factory(call_log)
    dispatcher_b = OutboxDispatcher(
        connector_factory=factory_b, base_delay=0.01, max_delay=1.0, poll_interval=0.01
    )
    assert dispatcher_b.recover_stale() == 1
    assert refresh(e_stuck).status == OutboxEvent.Status.PENDING

    # The flaky head's backoff deadline has passed (time while restarting).
    force_due(e_flaky)
    drain(dispatcher_b, timeout=5.0)

    # Final state: every record delivered.
    for event in (e_flaky, e_pending, e_stuck):
        stored = refresh(event)
        assert stored.status == OutboxEvent.Status.DELIVERED, stored.last_error

    # Attempts persisted across the restart: 1 (A) + 2 (B) = 3 for flaky.
    assert refresh(e_flaky).attempts == 3
    flaky_calls = [c for c in call_log.calls if c["food"] == "restart-flaky"]
    assert len(flaky_calls) == 3
    assert all(c["event_id"] == str(e_flaky.event_id) for c in flaky_calls)

    # The recovered stale event and the ordinary pending event were delivered
    # by the new process, using new connector instances.
    assert [c["action"] for c in call_log.calls if c["food"] == "restart-pending"] == [ACTION_UPDATED]
    assert [c["action"] for c in call_log.calls if c["food"] == "restart-stuck"] == [ACTION_DELETED]
    assert len(factory_b.fakes) == 1
    assert len(factory_a.fakes) == 1


# ---------------------------------------------------------------------------
# 8. Disabled connector configuration: nothing is sent after disable,
#    including events that were waiting on retry. Re-enabling resumes.
# ---------------------------------------------------------------------------


def test_disabled_config_stops_delivery_and_reenable_resumes(space_1, u1_s1, call_log):
    user = make_user(u1_s1)
    config = create_config(space_1, user, "cfg-disable")
    factory = fake_connector_factory(call_log)
    dispatcher = OutboxDispatcher(connector_factory=factory, base_delay=0.01)

    before = create_entry(space_1, user, "disable-before")
    e_before = record_outbox_event(ACTION_CREATED, before)
    dispatcher.process_due_events()
    assert refresh(e_before).status == OutboxEvent.Status.DELIVERED
    assert [c["food"] for c in call_log.calls] == ["disable-before"]
    assert factory.fakes[0].close_count == 0

    # Operator disables the config and the config-save signal invalidates cache.
    config.enabled = False
    config.save()
    dispatcher.invalidate_space_cache(config.space_id)
    assert factory.fakes[0].close_count == 1  # cached connectors were closed

    after = create_entry(space_1, user, "disable-after")
    e_after = record_outbox_event(ACTION_CREATED, after)
    dispatcher.process_due_events()
    assert refresh(e_after).status == OutboxEvent.Status.SKIPPED
    assert "no enabled connector" in refresh(e_after).last_error
    # No connector call for the event created while disabled.
    assert [c["food"] for c in call_log.calls] == ["disable-before"]
    assert len(factory.fakes) == 1  # factory never invoked for disabled config

    # Re-enabling (with cache invalidation) makes a new event deliver again.
    config.enabled = True
    config.save()
    dispatcher.invalidate_space_cache(config.space_id)
    reenabled = create_entry(space_1, user, "disable-reenabled")
    e_reenabled = record_outbox_event(ACTION_CREATED, reenabled)
    dispatcher.process_due_events()
    assert refresh(e_reenabled).status == OutboxEvent.Status.DELIVERED
    assert [c["food"] for c in call_log.calls][-1] == "disable-reenabled"
    assert len(factory.fakes) == 2


def test_disabling_config_while_event_is_retrying_skips_further_calls(space_1, u1_s1, call_log):
    user = make_user(u1_s1)
    config = create_config(space_1, user, "cfg-disable-retry")
    call_log.fail_first_n["disable-retry-food"] = 10  # always faults within budget

    dispatcher = OutboxDispatcher(
        connector_factory=fake_connector_factory(call_log), base_delay=100.0, max_delay=100.0
    )
    entry = create_entry(space_1, user, "disable-retry-food")
    event = record_outbox_event(ACTION_CREATED, entry, max_attempts=5)

    dispatcher.process_due_events()  # attempt 1 fails -> long backoff
    assert refresh(event).attempts == 1
    assert len(call_log.calls) == 1

    config.enabled = False
    config.save()
    dispatcher.invalidate_space_cache(config.space_id)
    force_due(event)  # backoff deadline passes while disabled

    dispatcher.process_due_events()
    stored = refresh(event)
    assert stored.status == OutboxEvent.Status.SKIPPED
    assert stored.attempts == 1  # no further delivery attempt after disable
    assert len(call_log.calls) == 1


# ---------------------------------------------------------------------------
# 9. ConnectorManager signal / add_work integration (real Django signals)
# ---------------------------------------------------------------------------


def test_connector_manager_signal_and_add_work_route_to_outbox(space_1, u1_s1, call_log):
    user = make_user(u1_s1)
    create_config(space_1, user, "cfg-signal")

    # Build a real ConnectorManager signal receiver backed by a test dispatcher
    # without starting the production worker thread or touching the Singleton.
    dispatcher = OutboxDispatcher(
        connector_factory=fake_connector_factory(call_log), base_delay=0.01, poll_interval=0.01
    )
    manager = ConnectorManager.__new__(ConnectorManager)
    ConnectorManager.__init__(manager, dispatcher=dispatcher, start_worker=False)

    receiver_uid = "test-connector-outbox-signal"
    post_save.connect(manager, dispatch_uid=receiver_uid + "-save", sender=ShoppingListEntry)
    post_delete.connect(manager, dispatch_uid=receiver_uid + "-delete", sender=ShoppingListEntry)
    try:
        # Real post_save path: ORM create -> manager.__call__ -> outbox record.
        entry = create_entry(space_1, user, "signal-created-food")
        entry_pk = entry.pk  # Django clears instance.pk after delete(); capture it
        created_events = OutboxEvent.objects.filter(entry_id=entry_pk)
        assert created_events.count() == 1
        created_event = created_events.first()
        assert created_event.action == ACTION_CREATED

        # Real post_delete path (kwargs carry origin) -> DELETED record snapshot.
        entry.delete()
        deleted_events = OutboxEvent.objects.filter(entry_id=entry_pk, action=ACTION_DELETED)
        assert deleted_events.count() == 1

        # The explicit bulk hand-off (ConnectorManager.add_work) is used after
        # QuerySet.bulk_create, which does NOT emit post_save; mirror that so
        # the explicit routing creates exactly one additional record.
        with scopes_disabled():
            bulk_food = Food.objects.create(name="add-work-food", space=space_1)
            bulk_entry = ShoppingListEntry(
                food=bulk_food, space=space_1, created_by=user, amount=Decimal("1")
            )
            ShoppingListEntry.objects.bulk_create([bulk_entry])
        bulk_pk = bulk_entry.pk
        manager._handle_work(ActionType.CREATED, bulk_entry)
        assert OutboxEvent.objects.filter(entry_id=bulk_pk).count() == 1

        dispatcher.process_due_events()
        drain(dispatcher, timeout=3)

        assert refresh(created_event).status == OutboxEvent.Status.DELIVERED
        assert refresh(deleted_events.first()).status == OutboxEvent.Status.DELIVERED
        assert OutboxEvent.objects.get(entry_id=bulk_pk).status == OutboxEvent.Status.DELIVERED

        actions_foods = [(c["action"], c["food"]) for c in call_log.calls]
        assert (ACTION_CREATED, "signal-created-food") in actions_foods
        assert (ACTION_DELETED, "signal-created-food") in actions_foods
        assert (ACTION_CREATED, "add-work-food") in actions_foods
    finally:
        post_save.disconnect(manager, dispatch_uid=receiver_uid + "-save", sender=ShoppingListEntry)
        post_delete.disconnect(manager, dispatch_uid=receiver_uid + "-delete", sender=ShoppingListEntry)
        dispatcher.stop()


def test_add_work_is_noop_when_manager_never_initialized(space_1, u1_s1):
    """The static bulk hand-off must not start the singleton/worker by itself."""
    # This file constructs receivers via __new__ (not the Singleton), so the
    # class-level singleton registry must be empty in a fresh worker.
    if ConnectorManager.is_initialized():
        pytest.skip("ConnectorManager singleton was initialized by another test")
    user = make_user(u1_s1)
    entry = create_entry(space_1, user, "add-work-guard-food")
    ConnectorManager.add_work(ActionType.CREATED, entry)
    assert OutboxEvent.objects.filter(entry_id=entry.pk).count() == 0


# ---------------------------------------------------------------------------
# 10. HomeAssistant adapter behaviour is preserved (formatting, endpoints,
#     auth header, per-action flags and ClientResponseError swallowing).
# ---------------------------------------------------------------------------


class _FakeHAResponse:
    def __init__(self, raise_for: Optional[Exception] = None):
        self._raise_for = raise_for

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def raise_for_status(self):
        if self._raise_for is not None:
            raise self._raise_for

    async def json(self):
        return {}


def _ha_config(**overrides):
    defaults = dict(
        name="ha-adapter",
        type=ConnectorConfig.HOMEASSISTANT,
        enabled=True,
        url="http://ha.example/api",
        token="long-lived-token",
        todo_entity="todo.shopping",
        on_shopping_list_entry_created_enabled=True,
        on_shopping_list_entry_updated_enabled=False,
        on_shopping_list_entry_deleted_enabled=True,
        supports_description_field=True,
    )
    defaults.update(overrides)
    return ConnectorConfig(**defaults)


def _sample_dto():
    return ShoppingListEntryDTO(
        food_name="Milk",
        amount=Decimal("2.5"),
        base_unit="l",
        unit_name=None,
        created_by=UserDTO(username="alice", first_name="Alice"),
        event_id=str(uuid.uuid4()),
    )


@pytest.mark.asyncio
async def test_homeassistant_adapter_request_shape_and_action_flags():
    from cookbook.connectors.homeassistant import HomeAssistant

    calls = []

    def fake_request(method, url, headers=None, json=None):
        calls.append({"method": method, "url": str(url), "headers": headers, "json": json})
        return _FakeHAResponse()

    ha = HomeAssistant(_ha_config())
    dto = _sample_dto()

    with patch("cookbook.connectors.homeassistant.request", side_effect=fake_request):
        await ha.on_shopping_list_entry_created(dto)
        await ha.on_shopping_list_entry_updated(dto)  # flag disabled -> no HTTP call
        await ha.on_shopping_list_entry_deleted(dto)

    assert len(calls) == 2
    create_call, delete_call = calls

    assert create_call["method"] == "POST"
    assert create_call["url"].endswith("services/todo/add_item")
    assert create_call["headers"]["Authorization"] == "Bearer long-lived-token"
    assert create_call["json"]["entity_id"] == "todo.shopping"
    assert create_call["json"]["item"] == "Milk (2.5 l)"
    assert create_call["json"]["description"] == "From TandoorRecipes, by Alice"

    assert delete_call["url"].endswith("services/todo/remove_item")
    assert delete_call["json"]["entity_id"] == "todo.shopping"
    assert delete_call["json"]["item"] == "Milk (2.5 l)"
    # Delete payload does not include the optional description field.
    assert "description" not in delete_call["json"]


@pytest.mark.asyncio
async def test_homeassistant_adapter_swallows_client_response_errors():
    from cookbook.connectors.homeassistant import HomeAssistant

    request_info = Mock(url="http://ha.example/api/services/todo/remove_item", method="POST")
    http_error = ClientResponseError(request_info, (), status=404, message="item not found", headers=None)

    def failing_request(method, url, headers=None, json=None):
        return _FakeHAResponse(raise_for=http_error)

    ha = HomeAssistant(_ha_config())
    dto = _sample_dto()

    with patch("cookbook.connectors.homeassistant.request", side_effect=failing_request):
        # Neither handler may propagate the HA API error (legacy behaviour).
        await ha.on_shopping_list_entry_deleted(dto)
        await ha.on_shopping_list_entry_created(dto)
