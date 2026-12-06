from decimal import Decimal

from django.db.models import Q
from django.utils import timezone

from cookbook.helper.unit_conversion_helper import UnitConversionHelper
from cookbook.models import (
    Ingredient,
    InventoryAlert,
    InventoryEntry,
    InventoryThreshold,
)


def _convert_entry_amount(entry, threshold_unit, conversion_helper):
    """
    Convert one inventory entry into the threshold unit.
    Returns None when the entry carries no unit, no food, a non positive
    amount or when no conversion path between the units exists.
    """
    if entry.unit_id is None or entry.food_id is None or entry.amount <= 0:
        return None
    try:
        conversions = conversion_helper.get_conversions(
            Ingredient(amount=entry.amount, unit=entry.unit, food=entry.food, space=entry.space)
        )
    except Exception:
        return None

    for ingredient in conversions:
        if ingredient.unit_id == threshold_unit.id:
            return ingredient.amount
        # the conversion helper may return units matched by name instead of pk
        if ingredient.unit and ingredient.unit.name == threshold_unit.name:
            return ingredient.amount
    return None


def available_amount(threshold, today=None):
    """
    Sum of all unexpired, convertible inventory entries for the threshold food
    at the threshold location, expressed in the threshold unit.
    Entries that cannot be converted into the threshold unit are ignored.
    """
    if today is None:
        today = timezone.now().date()

    conversion_helper = UnitConversionHelper(threshold.space)
    total = Decimal('0')
    entries = InventoryEntry.objects.filter(
        space=threshold.space,
        inventory_location=threshold.inventory_location,
        food=threshold.food,
        amount__gt=0,
    ).filter(
        # unexpired: entries without an expiry date never count as expired
        Q(expires__isnull=True) | Q(expires__gte=today)
    )

    for entry in entries:
        converted = _convert_entry_amount(entry, threshold.unit, conversion_helper)
        if converted is not None:
            total += converted
    return total


def evaluate_threshold(threshold, user=None, today=None):
    """
    Evaluate a single threshold against the current available amount.

    - creates an alert the first time the available amount drops below the
      threshold (only while no open alert exists)
    - resolves the open alert once the available amount rises above the
      threshold, which re-arms the threshold
    - amounts exactly equal to the threshold change nothing so that repeated
      saves do not create duplicate alerts

    Returns the created/updated InventoryAlert or None.
    """
    amount = available_amount(threshold, today=today)
    open_alert = threshold.alerts.filter(resolved=False).first()

    if open_alert is None and amount < threshold.amount:
        return InventoryAlert.objects.create(
            space=threshold.space,
            threshold=threshold,
            inventory_location=threshold.inventory_location,
            food=threshold.food,
            household=threshold.inventory_location.household,
            available_amount=amount,
            threshold_amount=threshold.amount,
            created_by=user or threshold.created_by,
        )

    if open_alert is not None and amount > threshold.amount:
        open_alert.resolved = True
        open_alert.resolved_at = timezone.now()
        open_alert.available_amount = amount
        open_alert.save(update_fields=['resolved', 'resolved_at', 'available_amount', 'updated_at'])
        return open_alert

    if open_alert is not None:
        # keep the snapshot of the available amount current while still low
        if open_alert.available_amount != amount:
            open_alert.available_amount = amount
            open_alert.save(update_fields=['available_amount', 'updated_at'])
    return open_alert


def evaluate_location_thresholds(inventory_location, user=None, food=None, today=None):
    """Evaluate every threshold configured on an inventory location."""
    thresholds = InventoryThreshold.objects.filter(
        space=inventory_location.space,
        inventory_location=inventory_location,
    )
    if food is not None:
        thresholds = thresholds.filter(food=food)
    return [evaluate_threshold(threshold, user=user, today=today) for threshold in thresholds]
