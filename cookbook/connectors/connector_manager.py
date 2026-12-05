import asyncio
import logging
from asyncio import Task
from enum import Enum
from logging import Logger
from types import UnionType
from typing import Any, Dict, List, Optional, Type

from django.db import transaction

from cookbook.connectors.connector import Connector, ShoppingListEntryDTO
from cookbook.connectors.homeassistant import HomeAssistant
from cookbook.connectors.outbox import (
    ACTION_CREATED,
    ACTION_DELETED,
    ACTION_UPDATED,
    OutboxDispatcher,
    record_outbox_event,
)
from cookbook.models import ShoppingListEntry, ConnectorConfig

REGISTERED_CLASSES: UnionType | Type = ShoppingListEntry

# ActionType is the stable public enum used by signals and the explicit
# ConnectorManager.add_work(...) hand-offs (shopping helper / bulk API).
class ActionType(Enum):
    CREATED = 1
    UPDATED = 2
    DELETED = 3


_ACTION_TYPE_TO_OUTBOX = {
    ActionType.CREATED: ACTION_CREATED,
    ActionType.UPDATED: ACTION_UPDATED,
    ActionType.DELETED: ACTION_DELETED,
}


class Singleton(type):
    _instances = {}

    def __call__(cls, *args, **kwargs):
        if cls not in cls._instances:
            cls._instances[cls] = super(Singleton, cls).__call__(*args, **kwargs)
        return cls._instances[cls]


# The ConnectorManager is the signal-facing facade for connector delivery.
#
# Delivery is no longer an in-process queue of Work objects: every shopping
# entry change is first persisted as a recoverable ConnectorOutboxEvent (see
# cookbook.connectors.outbox), keyed by a stable event_id and a per-space
# sequence. The OutboxDispatcher worker claims those records in per-space
# FIFO order, retries failures with bounded backoff and recovers after
# restarts. The bounded wake queue inside the dispatcher is only a latency
# hint - a full wake queue can never drop an event because the database
# table is the source of truth and is swept periodically / on startup.
#
# ConnectorConfig changes still invalidate the per-space connector cache so
# enabling/disabling or editing a connector takes effect on the next event.
# The Singleton keeps the manager instance (and hence the signal receiver)
# alive for the whole process; apps.py connects this instance to the signals.
class ConnectorManager(metaclass=Singleton):
    _logger: Logger
    _dispatcher: OutboxDispatcher

    def __init__(self, dispatcher: Optional[OutboxDispatcher] = None, *, start_worker: bool = True):
        self._logger = logging.getLogger("recipes.connector")
        self._logger.debug("ConnectorManager initializing")
        # Tests may inject a custom dispatcher (e.g. a fault-injecting
        # factory); production uses the default DB-backed one.
        self._dispatcher = dispatcher or OutboxDispatcher()
        if start_worker:
            self._dispatcher.start()

    # Called by post save & post delete signals (connected without a sender
    # filter in cookbook.apps, so every model save/delete arrives here).
    def __call__(self, instance: Any, **kwargs) -> None:
        action_type = self._action_type_from_kwargs(kwargs)
        if action_type is None:
            return
        self._handle_work(action_type, instance)

    @staticmethod
    def _action_type_from_kwargs(kwargs: Dict[str, Any]) -> Optional[ActionType]:
        if "created" in kwargs and kwargs["created"]:
            return ActionType.CREATED
        if "created" in kwargs and not kwargs["created"]:
            return ActionType.UPDATED
        if "origin" in kwargs:
            # post_delete sends ``origin`` (the model class / queryset origin)
            return ActionType.DELETED
        return None

    def _handle_work(self, action_type: ActionType, instance: Any) -> None:
        # A ConnectorConfig change only refreshes the cached connector set
        # for its space; it is not a shopping event.
        if isinstance(instance, ConnectorConfig):
            if hasattr(instance, "space_id") and instance.space_id is not None:
                self._dispatcher.invalidate_space_cache(instance.space_id)
            return

        if not isinstance(instance, self._listening_to_classes) or not hasattr(instance, "space"):
            return

        action = _ACTION_TYPE_TO_OUTBOX[action_type]
        try:
            record_outbox_event(action, instance)
        except Exception:
            # Recording failures must not break the user's save/delete request;
            # the error is logged and the change itself is already committed
            # (or will roll back with the caller's transaction).
            self._logger.exception(
                "failed to persist connector outbox record for %s action %s",
                type(instance).__name__, action_type.name,
            )
            return

        # Wake the worker only after the producing transaction commits. In
        # autocommit mode on_commit runs immediately (the outbox row was
        # committed by record_outbox_event's own atomic block). The worker
        # additionally sweeps periodically, so a missed/coalesced wake is
        # harmless.
        transaction.on_commit(self._dispatcher.kick)

    @property
    def _listening_to_classes(self) -> UnionType | Type:
        return REGISTERED_CLASSES | ConnectorConfig

    def stop(self) -> None:
        self._dispatcher.stop()

    @classmethod
    def is_initialized(cls):
        return cls in cls._instances

    @staticmethod
    def add_work(action_type: ActionType, *instances: REGISTERED_CLASSES):
        """
        Manually hand work that did not come through a signal (e.g. entries
        created via QuerySet.bulk_create, which does not emit signals).

        Before the work is recorded we check that the ConnectorManager is
        initialized so we do not accidentally start it (and its worker
        thread) from a code path that only wanted to notify an existing
        manager. Be careful calling it: it may result in an instance being
        processed twice if a signal also fires for the same instance.
        """
        if not ConnectorManager.is_initialized():
            return
        manager = ConnectorManager()
        for instance in instances:
            manager._handle_work(action_type, instance)

    @staticmethod
    def get_connected_for_config(config: ConnectorConfig) -> Optional[Connector]:
        match config.type:
            case ConnectorConfig.HOMEASSISTANT:
                return HomeAssistant(config)
            case _:
                return None


async def _close_connectors(connectors: List[Connector]):
    tasks: List[Task] = [asyncio.create_task(connector.close()) for connector in connectors]

    if len(tasks) == 0:
        return

    try:
        await asyncio.gather(*tasks, return_exceptions=False)
    except BaseException:
        logging.exception("received an exception while closing one of the connectors")


async def run_connectors(connectors: List[Connector], instance: REGISTERED_CLASSES, action_type: ActionType):
    """Legacy direct fan-out used by tests and the historical worker path.

    Builds the DTO from a live instance and invokes the matching handler on
    every connector concurrently. Connector exceptions are logged (and the
    other tasks still run), preserving the original fire-and-forget semantics
    of this helper. The durable outbox dispatcher uses its own strict
    failure-propagating fan-out so failed deliveries are retried.
    """
    tasks: List[Task] = list()

    if isinstance(instance, ShoppingListEntry):
        shopping_list_entry = ShoppingListEntryDTO.try_create_from_entry(instance)
        if shopping_list_entry is None:
            return

        match action_type:
            case ActionType.CREATED:
                for connector in connectors:
                    tasks.append(asyncio.create_task(connector.on_shopping_list_entry_created(shopping_list_entry)))
            case ActionType.UPDATED:
                for connector in connectors:
                    tasks.append(asyncio.create_task(connector.on_shopping_list_entry_updated(shopping_list_entry)))
            case ActionType.DELETED:
                for connector in connectors:
                    tasks.append(asyncio.create_task(connector.on_shopping_list_entry_deleted(shopping_list_entry)))

    if len(tasks) == 0:
        return

    try:
        # Wait for all async tasks to finish, if one fails, the others still continue.
        await asyncio.gather(*tasks, return_exceptions=False)
    except BaseException:
        logging.exception("received an exception from one of the connectors")
