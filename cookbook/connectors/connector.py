from abc import ABC, abstractmethod
from dataclasses import dataclass
from decimal import Decimal
from typing import Optional

from cookbook.models import ShoppingListEntry, User, ConnectorConfig


@dataclass
class UserDTO:
    username: str
    first_name: Optional[str]

    @staticmethod
    def create_from_user(instance: User) -> 'UserDTO':
        return UserDTO(
            username=instance.username,
            first_name=instance.first_name if instance.first_name else None
        )


@dataclass
class ShoppingListEntryDTO:
    food_name: str
    amount: Optional[float]
    base_unit: Optional[str]
    unit_name: Optional[str]
    created_by: UserDTO
    # Stable id of the ConnectorOutboxEvent this DTO is delivered for.
    # None for the legacy live-instance path (run_connectors); connectors
    # may use it for idempotency/logging but HomeAssistant ignores it.
    event_id: Optional[str] = None

    @staticmethod
    def try_create_from_entry(instance: ShoppingListEntry) -> Optional['ShoppingListEntryDTO']:
        if instance.food is None or instance.created_by is None:
            return None

        return ShoppingListEntryDTO(
            food_name=instance.food.name,
            amount=instance.amount if instance.amount else None,
            unit_name=instance.unit.name if instance.unit else None,
            base_unit=instance.unit.base_unit if instance.unit and instance.unit.base_unit else None,
            created_by=UserDTO.create_from_user(instance.created_by),
        )

    @staticmethod
    def from_outbox_payload(payload: dict, event_id: Optional[str] = None) -> 'ShoppingListEntryDTO':
        """Rebuild the DTO from the durable JSON snapshot stored in the outbox.

        The snapshot is taken when the change is recorded, so delivery (and
        retries after a restart or after the entry was deleted) uses exactly
        the data the event was created with.
        """
        raw_amount = payload.get('amount')
        amount = Decimal(raw_amount) if raw_amount is not None else None
        return ShoppingListEntryDTO(
            food_name=payload['food_name'],
            amount=amount,
            base_unit=payload.get('base_unit'),
            unit_name=payload.get('unit_name'),
            created_by=UserDTO(
                username=payload.get('created_by_username') or 'unknown',
                first_name=payload.get('created_by_first_name') or None,
            ),
            event_id=str(event_id) if event_id is not None else payload.get('event_id'),
        )


# A Connector is 'destroyed' & recreated each time 'any' ConnectorConfig in a space changes.
class Connector(ABC):
    @abstractmethod
    def __init__(self, config: ConnectorConfig):
        pass

    @abstractmethod
    async def on_shopping_list_entry_created(self, instance: ShoppingListEntryDTO) -> None:
        pass

    # This method might not trigger on 'direct' entry updates: https://stackoverflow.com/a/35238823
    @abstractmethod
    async def on_shopping_list_entry_updated(self, instance: ShoppingListEntryDTO) -> None:
        pass

    @abstractmethod
    async def on_shopping_list_entry_deleted(self, instance: ShoppingListEntryDTO) -> None:
        pass

    @abstractmethod
    async def close(self) -> None:
        pass
