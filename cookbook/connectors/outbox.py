"""
Transactional outbox and recoverable dispatcher for shopping-list connectors.

The legacy :class:`cookbook.connectors.connector_manager.ConnectorManager`
handed every change to an in-process ``queue.Queue``. Events were lost when
the bounded queue was full (the handler simply logged and skipped) and when
the process restarted (the queue lived only in memory).

This module replaces that fire-and-forget path with a durable outbox:

* :func:`record_outbox_event` persists one
  :class:`~cookbook.models.ConnectorOutboxEvent` per shopping entry change.
  It is called from the post-save/post-delete signal (and the explicit
  bulk-create hand-off), so the record is written in the same transaction
  as the change whenever one is active.
* Every event has a stable ``event_id`` (UUID) and a per-space monotonic
  ``seq``. ``seq`` is assigned by :class:`~cookbook.models.ConnectorOutboxSequence`
  and is the explainable delivery order inside a space.
* :class:`OutboxDispatcher` claims due events in strict per-space FIFO order
  (the oldest non-terminal event of a space is its head and later events of
  that space wait for it), fans the immutable DTO snapshot out to the
  space's enabled connectors and applies bounded exponential backoff on
  failure. Rows left in ``processing`` by a crashed worker are recovered on
  startup, so a restart resumes delivery from the database.
* The bounded wake queue is only a latency hint. The database table is the
  real queue: a full wake queue can never lose an event because the periodic
  sweep (and the restart recovery) process every due row.
"""

from __future__ import annotations

import asyncio
import logging
import queue
import threading
import time
import uuid
from datetime import timedelta
from typing import Any, Callable, Dict, List, Optional

from django.conf import settings
from django.db import IntegrityError, OperationalError, transaction
from django.db.models import F
from django.utils import timezone
from django_scopes import scope, scopes_disabled

from cookbook.connectors.connector import Connector, ShoppingListEntryDTO
from cookbook.models import (
    ConnectorConfig,
    ConnectorOutboxEvent as OutboxEvent,
    ConnectorOutboxSequence as OutboxSequence,
    ShoppingListEntry,
    Space,
)

logger = logging.getLogger("recipes.connector.outbox")

# Action values mirror ConnectorOutboxEvent.Action but are kept as plain
# constants so callers (and the manager) do not need the model class.
ACTION_CREATED = OutboxEvent.Action.CREATED.value
ACTION_UPDATED = OutboxEvent.Action.UPDATED.value
ACTION_DELETED = OutboxEvent.Action.DELETED.value

ALL_ACTIONS = (ACTION_CREATED, ACTION_UPDATED, ACTION_DELETED)

# Bounded retry defaults; overridable via settings or constructor arguments
# (the constructor arguments are mainly used by tests).
DEFAULT_MAX_ATTEMPTS = 5
DEFAULT_BASE_DELAY_SECONDS = 1.0
DEFAULT_MAX_DELAY_SECONDS = 60.0
DEFAULT_POLL_INTERVAL_SECONDS = 0.5
MAX_RECORD_SEQUENCE_RETRIES = 3


class ConnectorDeliveryError(RuntimeError):
    """Raised when one or more connectors fail while delivering an event."""

    def __init__(self, message: str, failures: Optional[List[BaseException]] = None):
        super().__init__(message)
        self.failures = failures or []


def default_connector_factory(config: ConnectorConfig) -> Optional[Connector]:
    """Resolve a connector for a config using the manager's registry.

    Imported lazily to avoid an import cycle between connector_manager and
    this module.
    """
    from cookbook.connectors.connector_manager import ConnectorManager

    return ConnectorManager.get_connected_for_config(config)


def _safe_relation_value(instance: ShoppingListEntry, relation: str, attr: str, default: Any = None) -> Any:
    """Read a related attribute without letting a missing/deleted relation abort recording."""
    try:
        related = getattr(instance, relation)
    except Exception:  # pragma: no cover - defensive only
        return default
    if related is None:
        return default
    try:
        return getattr(related, attr)
    except Exception:  # pragma: no cover - defensive only
        return default


def snapshot_shopping_entry(entry: ShoppingListEntry) -> Dict[str, Any]:
    """Build the JSON-serializable delivery snapshot for an entry.

    The snapshot is taken while the signal handles the change, i.e. while the
    instance and its relations are still available, and it is the only data
    the dispatcher needs (in particular for delete events after the row and
    possibly its food have been removed).
    """
    food_name = _safe_relation_value(entry, "food", "name")
    if not food_name:
        # Fallback keeps the event identifiable even if the food row is gone
        # (e.g. cascade deletion); the connector layer treats it as a name.
        food_name = f"food#{getattr(entry, 'food_id', None)}"

    unit_name = _safe_relation_value(entry, "unit", "name")
    base_unit = _safe_relation_value(entry, "unit", "base_unit")

    username = _safe_relation_value(entry, "created_by", "username")
    first_name = _safe_relation_value(entry, "created_by", "first_name")
    if not username:
        username = f"user#{getattr(entry, 'created_by_id', None)}"
    if not first_name:
        first_name = None

    # Mirror ShoppingListEntryDTO.try_create_from_entry's truthiness rule
    # (amount 0 / None becomes None) and store Decimal as a string so JSON
    # round-trips the exact value.
    amount = getattr(entry, "amount", None)
    amount_text = str(amount) if amount else None

    return {
        "entry_id": getattr(entry, "pk", None),
        "food_name": food_name,
        "amount": amount_text,
        "unit_name": unit_name or None,
        "base_unit": base_unit or None,
        "created_by_username": username,
        "created_by_first_name": first_name or None,
    }


def dto_from_payload(payload: Dict[str, Any], event_id: Optional[uuid.UUID | str] = None) -> ShoppingListEntryDTO:
    return ShoppingListEntryDTO.from_outbox_payload(payload, event_id=event_id)


def assign_space_sequence(space_id: int) -> int:
    """Return the next per-space monotonic sequence number.

    The counter row is atomically incremented with an ``F()`` expression; the
    row lock held by the UPDATE (PostgreSQL) or the database write lock
    (SQLite) serializes concurrent assigners. The unique constraint on
    ``(space, seq)`` is the final guard against duplicates.
    """
    OutboxSequence.objects.get_or_create(space_id=space_id, defaults={"next_seq": 1})
    OutboxSequence.objects.filter(space_id=space_id).update(next_seq=F("next_seq") + 1)
    counter = OutboxSequence.objects.get(space_id=space_id)
    # The row stores the *next* assignable value; the increment just consumed
    # the previous value, so the assigned seq is new_value - 1.
    return int(counter.next_seq) - 1


def record_outbox_event(
    action: str,
    entry: ShoppingListEntry,
    *,
    max_attempts: Optional[int] = None,
) -> OutboxEvent:
    """Persist a recoverable delivery record for one entry change.

    Must be called from the signal receiver / explicit bulk hand-off while the
    change is being processed. When the caller runs inside a transaction the
    new rows join it (nested ``atomic`` is a savepoint), so a rolled-back
    change leaves no record; in autocommit mode the record is committed as
    its own short transaction immediately after the signal-time write.

    The dispatcher is only kicked via ``transaction.on_commit`` by the
    caller (ConnectorManager), so nothing is delivered before commit.
    """
    if action not in ALL_ACTIONS:
        raise ValueError(f"unknown connector outbox action: {action!r}")

    space_id = getattr(entry, "space_id", None)
    if space_id is None:
        raise ValueError("cannot record connector outbox event for an entry without a space")

    payload = snapshot_shopping_entry(entry)
    if max_attempts is None:
        max_attempts = getattr(settings, "EXTERNAL_CONNECTORS_OUTBOX_MAX_ATTEMPTS", DEFAULT_MAX_ATTEMPTS)

    # Sequence collisions are rare (the counter is atomically incremented) and
    # SQLite write locks can race with the dispatcher worker thread; retry
    # both with a short bounded backoff so recording never loses an event due
    # to a transient lock.
    last_error: Optional[Exception] = None
    for attempt in range(MAX_RECORD_SEQUENCE_RETRIES):
        try:
            with transaction.atomic():
                seq = assign_space_sequence(space_id)
                return OutboxEvent.objects.create(
                    event_id=uuid.uuid4(),
                    space_id=space_id,
                    seq=seq,
                    action=action,
                    entry_id=getattr(entry, "pk", None),
                    payload=payload,
                    status=OutboxEvent.Status.PENDING,
                    max_attempts=int(max_attempts),
                    next_attempt_at=timezone.now(),
                )
        except IntegrityError as exc:  # raced sequence assignment
            last_error = exc
            logger.warning("connector outbox sequence collision in space %s, retrying", space_id)
        except OperationalError as exc:
            if "locked" not in str(exc).lower() or attempt == MAX_RECORD_SEQUENCE_RETRIES - 1:
                raise
            last_error = exc
            time.sleep(0.02 * (attempt + 1))
    raise IntegrityError(f"failed to record connector outbox event for space {space_id}") from last_error


class OutboxDispatcher:
    """Claims durable outbox events and delivers them to space connectors.

    The dispatcher is thread-safe for the wake/kick and cache operations; the
    processing loop is intended to run from a single worker thread (the
    ConnectorManager starts one). ``process_due_events`` can also be called
    directly (e.g. tests or a management command) to drive the state machine
    synchronously.
    """

    def __init__(
        self,
        *,
        connector_factory: Optional[Callable[[ConnectorConfig], Optional[Connector]]] = None,
        queue_maxsize: Optional[int] = None,
        base_delay: Optional[float] = None,
        max_delay: Optional[float] = None,
        poll_interval: Optional[float] = None,
    ):
        self._connector_factory = connector_factory or default_connector_factory
        self.queue_maxsize = queue_maxsize if queue_maxsize is not None else settings.EXTERNAL_CONNECTORS_QUEUE_SIZE

        self.base_delay = base_delay if base_delay is not None else float(
            getattr(settings, "EXTERNAL_CONNECTORS_OUTBOX_BASE_DELAY", DEFAULT_BASE_DELAY_SECONDS)
        )
        self.max_delay = max_delay if max_delay is not None else float(
            getattr(settings, "EXTERNAL_CONNECTORS_OUTBOX_MAX_DELAY", DEFAULT_MAX_DELAY_SECONDS)
        )
        self.poll_interval = poll_interval if poll_interval is not None else float(
            getattr(settings, "EXTERNAL_CONNECTORS_OUTBOX_POLL_INTERVAL", DEFAULT_POLL_INTERVAL_SECONDS)
        )

        # Bounded wake queue: hints only. It carries event markers, never the
        # event payload or state, so filling it cannot lose delivery records.
        self._wake: "queue.Queue[Any]" = queue.Queue(maxsize=int(self.queue_maxsize))
        self.wake_dropped = 0

        self._stop_event = threading.Event()
        self._worker_thread: Optional[threading.Thread] = None

        self._connectors_cache: Dict[int, List[Connector]] = {}
        self._cache_lock = threading.Lock()

        # Simple counters for observability/tests.
        self.stats = {"attempts": 0, "delivered": 0, "retried": 0, "failed": 0, "skipped": 0}

    # ------------------------------------------------------------------ life cycle

    def start(self) -> "OutboxDispatcher":
        if self._worker_thread is not None and self._worker_thread.is_alive():
            return self
        self._stop_event.clear()
        self._worker_thread = threading.Thread(
            target=self._run_worker, name="connector-outbox-worker", daemon=True
        )
        self._worker_thread.start()
        return self

    def stop(self, timeout: float = 5.0) -> None:
        """Signal the worker to stop and wait for it. Idempotent."""
        self._stop_event.set()
        try:
            self._wake.put_nowait(None)  # stop sentinel; may be dropped if full
        except queue.Full:
            pass
        if self._worker_thread is not None:
            self._worker_thread.join(timeout=timeout)
        self._close_all_connectors()

    def kick(self, event_id: Optional[uuid.UUID | str | int] = None) -> None:
        """Wake the worker after new/committed work (best effort, non-blocking)."""
        try:
            self._wake.put_nowait(event_id if event_id is not None else 0)
        except queue.Full:
            # The durable rows are still pending and the periodic sweep /
            # restart recovery will pick them up; count the dropped wake.
            self.wake_dropped += 1
            logger.debug(
                "connector outbox wake queue full (maxsize=%s); durable outbox rows remain authoritative",
                self.queue_maxsize,
            )

    # ------------------------------------------------------------------ recovery

    def recover_stale(self) -> int:
        """Reset events left in ``processing`` by a worker that died mid-attempt."""
        with scopes_disabled():
            updated = OutboxEvent.objects.filter(status=OutboxEvent.Status.PROCESSING).update(
                status=OutboxEvent.Status.PENDING, next_attempt_at=timezone.now()
            )
        if updated:
            logger.warning("recovered %s stale processing connector outbox event(s)", updated)
        return int(updated)

    def wait_until_settled(self, timeout: float = 10.0, interval: float = 0.01) -> bool:
        """Block until no pending/processing events remain (test/helper use)."""
        deadline = timezone.now().timestamp() + timeout
        while timezone.now().timestamp() < deadline:
            with scopes_disabled():
                unsettled = OutboxEvent.objects.filter(
                    status__in=[OutboxEvent.Status.PENDING, OutboxEvent.Status.PROCESSING]
                ).count()
            if unsettled == 0:
                return True
            threading.Event().wait(interval)
        return False

    # ------------------------------------------------------------------ worker loop

    def _run_worker(self) -> None:
        logger.info("connector outbox worker started")
        try:
            try:
                self.recover_stale()
            except Exception:  # noqa: BLE001 - e.g. migrations not applied yet
                logger.exception("connector outbox startup recovery failed; will retry on sweep")
            while not self._stop_event.is_set():
                try:
                    item = self._wake.get(timeout=self.poll_interval)
                except queue.Empty:
                    item = 0
                if item is None:
                    break
                try:
                    self.process_due_events()
                except Exception:  # noqa: BLE001 - the loop must survive bad iterations
                    logger.exception("connector outbox processing iteration failed")
        finally:
            self._close_all_connectors()
            try:
                from django.db import connection

                connection.close()
            except Exception:  # pragma: no cover
                logger.debug("failed to close worker DB connection", exc_info=True)
            logger.info("connector outbox worker stopped")

    # ------------------------------------------------------------------ processing

    def process_due_events(self, max_events: int = 1000) -> int:
        """Claim and deliver all currently due per-space heads.

        Returns the number of events that were attempted. Strict per-space
        FIFO is enforced by :meth:`_claim_next_due`.
        """
        processed = 0
        while processed < max_events and not self._stop_event.is_set():
            event = self._claim_next_due()
            if event is None:
                break
            self._dispatch_event(event)
            processed += 1
        return processed

    def _claim_next_due(self) -> Optional[OutboxEvent]:
        """Atomically claim the next due event respecting per-space ordering.

        For every space we only consider its oldest non-terminal event (the
        head). A head waiting for its backoff deadline blocks later events of
        the same space (explainable FIFO), while due heads of other spaces
        remain eligible. Among due heads we pick ``(space_id, seq)`` order,
        which makes cross-space scheduling deterministic as well.
        """
        now = timezone.now()
        with scopes_disabled():
            rows = list(
                OutboxEvent.objects.filter(
                    status__in=[OutboxEvent.Status.PENDING, OutboxEvent.Status.PROCESSING]
                )
                .order_by("space_id", "seq")
                .values("id", "space_id", "seq", "next_attempt_at")
            )

        heads: Dict[int, Dict[str, Any]] = {}
        for row in rows:
            heads.setdefault(row["space_id"], row)

        due_heads = [
            row
            for row in heads.values()
            if row["next_attempt_at"] is None or row["next_attempt_at"] <= now
        ]
        if not due_heads:
            return None

        candidate = min(due_heads, key=lambda row: (row["space_id"], row["seq"]))

        # Conditional claim: only one dispatcher can move the row to processing.
        claimed = OutboxEvent.objects.filter(
            pk=candidate["id"],
            status__in=[OutboxEvent.Status.PENDING, OutboxEvent.Status.PROCESSING],
        ).update(status=OutboxEvent.Status.PROCESSING, updated_at=now)
        if not claimed:
            return None

        return OutboxEvent.objects.get(pk=candidate["id"])

    def _dispatch_event(self, event: OutboxEvent) -> None:
        try:
            connectors = self._resolve_connectors(event.space_id)
        except Exception:  # noqa: BLE001 - resolution failure is a delivery failure
            logger.exception("failed to resolve connectors for outbox event %s", event.event_id)
            connectors = []

        if not connectors:
            # Explicitly disabled (or removed) connector configuration means
            # the event must not be sent. Record the terminal state so the
            # record explains why and the space's queue can advance.
            self._mark_skipped(event, "no enabled connector configured for this space")
            self.stats["skipped"] += 1
            return

        # Count a delivery attempt only when connectors are actually invoked
        # (a claim that short-circuits on "no enabled connector" is not a
        # delivery attempt and must not consume the retry budget).
        OutboxEvent.objects.filter(pk=event.pk).update(attempts=F("attempts") + 1)
        event.attempts = (event.attempts or 0) + 1
        self.stats["attempts"] += 1

        dto = dto_from_payload(event.payload, event_id=event.event_id)
        try:
            self._fan_out(connectors, dto, event.action)
        except Exception as exc:  # noqa: BLE001 - captured for retry bookkeeping
            self._schedule_failure(event, exc)
            return

        self._mark_delivered(event)
        self.stats["delivered"] += 1
        logger.info(
            "connector outbox event %s delivered (space=%s seq=%s action=%s attempts=%s)",
            event.event_id, event.space_id, event.seq, event.action, event.attempts,
        )

    def _fan_out(self, connectors: List[Connector], dto: ShoppingListEntryDTO, action: str) -> None:
        """Invoke the matching handler of every connector concurrently.

        Unlike the legacy ``run_connectors`` helper (which logs and swallows
        connector errors), a failure of any connector raises so the event is
        retried with the same stable id. The HomeAssistant adapter keeps its
        own internal error handling for HTTP errors, so its observable
        behaviour is unchanged.
        """

        async def _run() -> None:
            handler_name = {
                ACTION_CREATED: "on_shopping_list_entry_created",
                ACTION_UPDATED: "on_shopping_list_entry_updated",
                ACTION_DELETED: "on_shopping_list_entry_deleted",
            }[action]
            tasks = [asyncio.create_task(getattr(connector, handler_name)(dto)) for connector in connectors]
            if not tasks:
                return
            results = await asyncio.gather(*tasks, return_exceptions=True)
            failures = [result for result in results if isinstance(result, BaseException)]
            if failures:
                raise ConnectorDeliveryError(
                    f"{len(failures)} of {len(tasks)} connector call(s) failed for {action}",
                    failures,
                )

        try:
            asyncio.run(_run())
        except ConnectorDeliveryError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ConnectorDeliveryError(f"connector fan-out failed for {action}", [exc]) from exc

    # ------------------------------------------------------------------ state transitions

    def _backoff_delay_seconds(self, attempts: int) -> float:
        """Bounded exponential backoff for the given (already incremented) attempt count."""
        delay = self.base_delay * (2 ** max(0, attempts - 1))
        return min(float(delay), float(self.max_delay))

    def _schedule_failure(self, event: OutboxEvent, error: BaseException) -> None:
        root: BaseException = error
        if isinstance(error, ConnectorDeliveryError) and error.failures:
            root = error.failures[0]
        error_text = f"{type(root).__name__}: {root}"
        if isinstance(error, ConnectorDeliveryError) and len(error.failures) > 1:
            error_text += f" [+{len(error.failures) - 1} more connector failure(s)]"
        error_text = error_text[:2000]

        if event.attempts >= event.max_attempts:
            event.status = OutboxEvent.Status.FAILED
            event.next_attempt_at = None
            event.last_error = error_text
            event.save(update_fields=["status", "next_attempt_at", "last_error", "updated_at"])
            self.stats["failed"] += 1
            logger.error(
                "connector outbox event %s exhausted %s attempts (space=%s seq=%s): %s",
                event.event_id, event.attempts, event.space_id, event.seq, error_text,
            )
            return

        delay = self._backoff_delay_seconds(event.attempts)
        event.status = OutboxEvent.Status.PENDING
        event.next_attempt_at = timezone.now() + timedelta(seconds=delay)
        event.last_error = error_text
        event.save(update_fields=["status", "next_attempt_at", "last_error", "updated_at"])
        self.stats["retried"] += 1
        logger.warning(
            "connector outbox event %s attempt %s failed (space=%s seq=%s); retry in %.3fs: %s",
            event.event_id, event.attempts, event.space_id, event.seq, delay, error_text,
        )

    def _mark_delivered(self, event: OutboxEvent) -> None:
        event.status = OutboxEvent.Status.DELIVERED
        event.next_attempt_at = None
        event.last_error = ""
        event.delivered_at = timezone.now()
        event.save(update_fields=["status", "next_attempt_at", "last_error", "delivered_at", "updated_at"])

    def _mark_skipped(self, event: OutboxEvent, reason: str) -> None:
        event.status = OutboxEvent.Status.SKIPPED
        event.next_attempt_at = None
        event.last_error = reason[:2000]
        event.save(update_fields=["status", "next_attempt_at", "last_error", "updated_at"])
        logger.info(
            "connector outbox event %s skipped (space=%s seq=%s): %s",
            event.event_id, event.space_id, event.seq, reason,
        )

    # ------------------------------------------------------------------ connector cache

    def invalidate_space_cache(self, space_id: int) -> None:
        """Drop cached connectors for a space after a ConnectorConfig change."""
        with self._cache_lock:
            cached = self._connectors_cache.pop(space_id, None)
        if cached:
            self._close_connectors(cached)
        self.kick()

    def _resolve_connectors(self, space_id: int) -> List[Connector]:
        with self._cache_lock:
            if space_id in self._connectors_cache:
                return list(self._connectors_cache[space_id])
        connectors = self._load_connectors(space_id)
        with self._cache_lock:
            self._connectors_cache[space_id] = connectors
        return list(connectors)

    def _load_connectors(self, space_id: int) -> List[Connector]:
        """Load enabled connectors for a space, preserving the legacy semantics."""
        connectors: List[Connector] = []
        try:
            space = Space.objects.get(pk=space_id)
        except Space.DoesNotExist:
            logger.warning("connector outbox: space %s no longer exists", space_id)
            return connectors

        # The ConnectorConfig manager is space-scoped; mirror the legacy worker.
        with scope(space=space):
            configs = list(space.connectorconfig_set.all())

        for config in configs:
            config: ConnectorConfig = config
            if not config.enabled:
                continue
            try:
                connector = self._connector_factory(config)
            except BaseException:  # noqa: BLE001 - one bad config must not block others
                logger.exception("failed to initialize connector %s", getattr(config, "name", config.pk))
                continue
            if connector is not None:
                connectors.append(connector)
        return connectors

    def _close_all_connectors(self) -> None:
        with self._cache_lock:
            cached = list(self._connectors_cache.values())
            self._connectors_cache.clear()
        for connectors in cached:
            self._close_connectors(connectors)

    @staticmethod
    def _close_connectors(connectors: List[Connector]) -> None:
        if not connectors:
            return

        async def _close() -> None:
            for connector in connectors:
                try:
                    await connector.close()
                except Exception:  # noqa: BLE001
                    logger.exception("received an exception while closing a connector")

        try:
            asyncio.run(_close())
        except Exception:  # noqa: BLE001
            logger.exception("failed to close connectors")
