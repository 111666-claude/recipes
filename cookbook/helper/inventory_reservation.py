"""Meal-plan inventory reservation service.

Implements the "use the pantry stock first, put the shortage on the shopping
list" flow for :class:`cookbook.models.MealPlan`:

* :func:`preview_meal_plan_reservation` performs a read-only, per-servings
  FEFO (first-expiry-first-out) allocation preview;
* :func:`confirm_meal_plan_reservation` atomically writes the reservation and
  its per-batch allocations, deducts the allocated amounts from the
  ``InventoryEntry`` batches (with ``InventoryLog`` audit rows) and creates
  ``ShoppingListEntry`` rows for the uncovered demand (the shopping gaps);
* :func:`release_reservation` / :func:`release_meal_plan_reservations` return
  still-unconsumed allocated stock to the batches and remove the unchecked
  gap entries generated for the reservation.

Allocation rules enforced here:

* only stock of the same space as the meal plan is considered;
* only non-expired batches (``expires`` is NULL or >= today);
* only batches whose unit is convertible to the recipe ingredient unit via a
  space ``UnitConversion`` graph (or the built-in weight/volume table) count;
* batches are allocated ordered by expiry ascending (NULLs last), then id;
* only inventory locations visible to the acting user's household are read
  (the same boundary as ``food_availability_helper``); actors without a
  household keep the space-wide visibility of the inventory API;
* confirmation is idempotent per meal plan: a second confirmation returns the
  existing active reservation without touching stock or the shopping list;
* concurrent confirmations are safe because candidate batches are locked with
  ``select_for_update`` inside a single transaction and the active-reservation
  partial unique constraint is the final race guard.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, ROUND_HALF_UP, getcontext

from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone
from django_scopes import scopes_disabled

from cookbook.helper.unit_conversion_helper import CONVERSION_TABLE
from cookbook.models import (
    Ingredient,
    InventoryEntry,
    InventoryLog,
    InventoryReservation,
    InventoryReservationAllocation,
    MealPlan,
    ShoppingList,
    ShoppingListEntry,
    Unit,
    UnitConversion,
    UserSpace,
)

getcontext().prec = 50

ZERO = Decimal('0')
#: Quantization used for persisted/stored quantities (model decimal_places=16).
Q16 = Decimal('0.0000000000000001')
#: Quantization for comparison / gap thresholds.
EPS = Decimal('0.00000001')


class ReservationError(Exception):
    """Base class for reservation flow errors (rendered as 400 by the API)."""


class ReservationStateError(ReservationError):
    """The reservation is in a state that does not allow the requested action."""


# --------------------------------------------------------------------------- #
# Conversion
# --------------------------------------------------------------------------- #


class UnitRateResolver:
    """Decimal conversion graph for one food in one space.

    Edges come from space-scoped :class:`UnitConversion` rows (food-specific
    rows take precedence over global ones) and the built-in weight/volume
    tables keyed by unit name (or ``Unit.base_unit``). BFS finds a path and
    multiplies the exact Decimal factors.
    """

    def __init__(self, space_id: int, food_id: int | None = None):
        self.space_id = space_id
        self.food_id = food_id
        self._graph: dict[int, dict[int, Decimal]] = {}
        self._table_key: dict[int, str] = {}
        self._build()

    def _add_edge(self, src: int | None, dst: int | None, factor: Decimal, *, overwrite: bool = True) -> None:
        if not src or not dst or factor is None or factor == ZERO:
            return
        edges = self._graph.setdefault(src, {})
        if overwrite or dst not in edges:
            edges[dst] = factor

    def _build(self) -> None:
        with scopes_disabled():
            units = list(Unit.objects.filter(space_id=self.space_id).only('id', 'name', 'base_unit'))
            name_by_id = {u.id: (u.name or '').strip().lower() for u in units}
            base_by_id = {u.id: (u.base_unit or '').strip().lower() for u in units}

            for uid, name in name_by_id.items():
                for system, table in CONVERSION_TABLE.items():
                    if name in table:
                        self._table_key[uid] = name
                        break
                else:
                    base = base_by_id.get(uid)
                    if base:
                        for system, table in CONVERSION_TABLE.items():
                            if base in table:
                                self._table_key[uid] = base
                                break

            conversions = list(
                UnitConversion.objects.filter(space_id=self.space_id)
                .filter(Q(food_id__isnull=True) | Q(food_id=self.food_id))
                .order_by('food_id')  # NULL food sorts first in ASC on PostgreSQL/SQLite
            )
            # Apply global edges first, then food-specific ones so the latter win.
            conversions.sort(key=lambda c: 0 if c.food_id is None else 1)
            for uc in conversions:
                try:
                    factor = Decimal(uc.converted_amount) / Decimal(uc.base_amount)
                except Exception:
                    continue
                self._add_edge(uc.base_unit_id, uc.converted_unit_id, factor)
                self._add_edge(uc.converted_unit_id, uc.base_unit_id, Decimal(1) / factor)

            # Built-in weight/volume name table edges (do not override explicit UC edges).
            for system, table in CONVERSION_TABLE.items():
                unit_to_key = {uid: key for uid, key in self._table_key.items() if key in table}
                for src_id, src_key in unit_to_key.items():
                    for dst_id, dst_key in unit_to_key.items():
                        if src_id == dst_id:
                            continue
                        factor = Decimal(table[dst_key]) / Decimal(table[src_key])
                        self._add_edge(src_id, dst_id, factor, overwrite=False)

    def rate(self, src_unit_id: int | None, dst_unit_id: int | None) -> Decimal | None:
        """Return the factor converting one unit of ``src`` into ``dst``."""
        if not src_unit_id or not dst_unit_id:
            return None
        if src_unit_id == dst_unit_id:
            return Decimal(1)
        queue = deque([(src_unit_id, Decimal(1))])
        seen = {src_unit_id}
        while queue:
            node, factor = queue.popleft()
            for nxt, edge_factor in self._graph.get(node, {}).items():
                next_factor = factor * edge_factor
                if nxt == dst_unit_id:
                    return next_factor
                if nxt not in seen:
                    seen.add(nxt)
                    queue.append((nxt, next_factor))
        return None

    def convert(self, amount: Decimal | int | str, src_unit_id: int | None, dst_unit_id: int | None) -> Decimal | None:
        rate = self.rate(src_unit_id, dst_unit_id)
        if rate is None:
            return None
        return Decimal(amount) * rate


def quantize_q16(value: Decimal) -> Decimal:
    return Decimal(value).quantize(Q16, rounding=ROUND_HALF_UP)


# --------------------------------------------------------------------------- #
# Data structures
# --------------------------------------------------------------------------- #


@dataclass
class RequirementLine:
    ingredient_id: int | None
    food_id: int
    food_name: str
    unit_id: int | None
    unit_name: str | None
    amount: Decimal  # scaled demand in the recipe (ingredient) unit
    factor: Decimal  # meal plan servings / recipe servings


@dataclass
class Allocation:
    entry_id: int
    location_id: int
    location_name: str
    entry_code: str | None
    expires: date | None
    entry_unit_id: int | None
    entry_unit_name: str | None
    required_unit_id: int | None
    required_unit_name: str | None
    allocated_amount: Decimal  # deducted from the batch, in the batch unit
    covered_amount: Decimal    # demand covered, in the recipe unit
    conversion_factor: Decimal  # recipe unit -> batch unit
    entry_old_amount: Decimal = ZERO
    entry_new_amount: Decimal = ZERO

    def to_dict(self) -> dict:
        return {
            'entry_id': self.entry_id,
            'location_id': self.location_id,
            'location_name': self.location_name,
            'entry_code': self.entry_code,
            'expires': self.expires.isoformat() if self.expires else None,
            'entry_unit_id': self.entry_unit_id,
            'entry_unit_name': self.entry_unit_name,
            'required_unit_id': self.required_unit_id,
            'required_unit_name': self.required_unit_name,
            'allocated_amount': str(self.allocated_amount),
            'covered_amount': str(self.covered_amount),
            'conversion_factor': str(self.conversion_factor),
            'entry_remaining_amount': str(self.entry_new_amount),
        }


@dataclass
class LineReport:
    ingredient_id: int | None
    food_id: int
    food_name: str
    unit_id: int | None
    unit_name: str | None
    required_amount: Decimal
    reserved_amount: Decimal
    gap_amount: Decimal
    convertible: bool
    allocations: list[Allocation] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            'ingredient_id': self.ingredient_id,
            'food_id': self.food_id,
            'food_name': self.food_name,
            'unit_id': self.unit_id,
            'unit_name': self.unit_name,
            'required_amount': str(self.required_amount),
            'reserved_amount': str(self.reserved_amount),
            'gap_amount': str(self.gap_amount),
            'convertible': self.convertible,
            'allocations': [a.to_dict() for a in self.allocations],
        }


@dataclass
class ConfirmReport:
    reservation: InventoryReservation
    lines: list[LineReport]
    already_confirmed: bool = False

    def to_dict(self) -> dict:
        return {
            'reservation_id': self.reservation.id,
            'meal_plan_id': self.reservation.meal_plan_id,
            'status': self.reservation.status,
            'already_confirmed': self.already_confirmed,
            'lines': [line.to_dict() for line in self.lines],
        }


@dataclass
class ReleaseReport:
    reservation_id: int
    released_allocations: int
    returned_total: Decimal
    deleted_gap_entries: int
    already_released: bool = False


# --------------------------------------------------------------------------- #
# Access helpers / permission boundary
# --------------------------------------------------------------------------- #


def resolve_user_space(meal_plan: MealPlan, actor=None, user_space: UserSpace | None = None) -> UserSpace | None:
    if user_space is not None:
        return user_space
    if actor is None or not getattr(actor, 'is_authenticated', False):
        return None
    us = UserSpace.objects.filter(user=actor, space_id=meal_plan.space_id, active=True).first()
    if us is None:
        us = UserSpace.objects.filter(user=actor, space_id=meal_plan.space_id).first()
    return us


def household_scope_q(user_space: UserSpace | None) -> Q:
    """Restrict inventory locations to the actor's household when known.

    Users without a household (e.g. freshly created test users) retain the
    space-wide visibility the inventory API already provides; space isolation
    is always enforced by the explicit ``space`` filters.
    """
    if user_space is not None and user_space.household_id:
        return Q(inventory_location__household_id=user_space.household_id)
    return Q()


# --------------------------------------------------------------------------- #
# Requirement calculation (scaled to meal plan servings)
# --------------------------------------------------------------------------- #


def get_requirement_lines(meal_plan: MealPlan) -> list[RequirementLine]:
    """Return the scaled ingredient demand lines of a meal plan.

    Scaling mirrors ``RecipeShoppingEditor``: ``meal_plan.servings /
    recipe.servings``. Ingredients flagged ``ignore_shopping`` are excluded
    exactly as they are from the shopping-list generation pipeline.
    """
    if meal_plan.recipe_id is None:
        raise ReservationError('Meal plan has no recipe, cannot reserve inventory for it.')

    recipe = meal_plan.recipe
    recipe_servings = Decimal(recipe.servings or 1) or Decimal(1)
    factor = Decimal(meal_plan.servings or 1) / recipe_servings

    ingredients = (
        Ingredient.objects
        .filter(step__recipe=recipe, space_id=meal_plan.space_id)
        .filter(food__isnull=False)
        .filter(food__ignore_shopping=False)
        .select_related('food', 'unit')
        .order_by('order', 'pk')
    )

    lines: list[RequirementLine] = []
    for ingredient in ingredients:
        amount = quantize_q16(Decimal(ingredient.amount or ZERO) * factor)
        if amount <= ZERO:
            continue
        lines.append(RequirementLine(
            ingredient_id=ingredient.id,
            food_id=ingredient.food_id,
            food_name=ingredient.food.name if ingredient.food else '',
            unit_id=ingredient.unit_id,
            unit_name=ingredient.unit.name if ingredient.unit else None,
            amount=amount,
            factor=factor,
        ))
    return lines


# --------------------------------------------------------------------------- #
# FEFO allocation engine (pure over in-memory batch state)
# --------------------------------------------------------------------------- #


@dataclass
class _Batch:
    entry: InventoryEntry
    amount: Decimal  # remaining available amount in the batch unit


def _eligible_batches(food_id: int, space_id: int, user_space: UserSpace | None,
                      today: date, *, lock: bool) -> list[_Batch]:
    qs = (
        InventoryEntry.objects
        .filter(space_id=space_id, food_id=food_id, amount__gt=ZERO)
        .filter(Q(expires__isnull=True) | Q(expires__gte=today))
        .filter(household_scope_q(user_space))
        .order_by(F('expires').asc(nulls_last=True), 'id')
    )
    if lock:
        # Lock only the inventory entry rows. Joining nullable relations
        # (e.g. unit via select_related) makes PostgreSQL reject
        # "FOR UPDATE ... nullable side of an outer join"; FK ids are read from
        # the locked rows and relation names are loaded lazily in the txn.
        qs = qs.select_for_update()
        entries = list(qs)
    else:
        entries = list(qs.select_related('unit', 'inventory_location'))
    return [_Batch(entry=entry, amount=Decimal(entry.amount or ZERO)) for entry in entries]


def _allocate(lines: list[RequirementLine], space_id: int, user_space: UserSpace | None,
              today: date, *, lock: bool) -> list[LineReport]:
    """Run FEFO allocation for all lines, sharing batch stock across lines."""
    batches_by_food: dict[int, list[_Batch]] = {}
    resolvers: dict[int, UnitRateResolver] = {}
    reports: list[LineReport] = []

    for line in lines:
        if line.food_id not in batches_by_food:
            batches_by_food[line.food_id] = _eligible_batches(
                line.food_id, space_id, user_space, today, lock=lock)
            resolvers[line.food_id] = UnitRateResolver(space_id, line.food_id)

        resolver = resolvers[line.food_id]
        batches = batches_by_food[line.food_id]
        remaining = line.amount
        allocations: list[Allocation] = []
        reserved_total = ZERO
        # Informational: is there any eligible batch whose unit can be converted?
        convertible = line.unit_id is not None and any(
            batch.entry.unit_id is not None and resolver.rate(line.unit_id, batch.entry.unit_id) is not None
            for batch in batches
        )

        for batch in batches:
            if remaining <= EPS:
                break
            if batch.amount <= EPS:
                continue
            entry = batch.entry
            if line.unit_id is None or entry.unit_id is None:
                continue

            factor = resolver.rate(line.unit_id, entry.unit_id)
            if factor is None:
                # This batch's unit is not convertible to the recipe unit.
                continue

            need_in_entry = remaining * factor
            take = min(batch.amount, need_in_entry)
            take = quantize_q16(take)
            if take <= EPS:
                continue

            covered = quantize_q16(take / factor) if factor != ZERO else ZERO
            if covered > remaining:
                covered = quantize_q16(remaining)

            old_amount = batch.amount
            batch.amount = quantize_q16(batch.amount - take)
            remaining = quantize_q16(remaining - covered)
            reserved_total = quantize_q16(reserved_total + covered)

            allocations.append(Allocation(
                entry_id=entry.id,
                location_id=entry.inventory_location_id,
                location_name=entry.inventory_location.name if entry.inventory_location else '',
                entry_code=entry.code,
                expires=entry.expires,
                entry_unit_id=entry.unit_id,
                entry_unit_name=entry.unit.name if entry.unit else None,
                required_unit_id=line.unit_id,
                required_unit_name=line.unit_name,
                allocated_amount=take,
                covered_amount=covered,
                conversion_factor=quantize_q16(factor),
                entry_old_amount=quantize_q16(old_amount),
                entry_new_amount=batch.amount,
            ))

        gap = quantize_q16(max(line.amount - reserved_total, ZERO))
        if gap < EPS:
            gap = ZERO
        reports.append(LineReport(
            ingredient_id=line.ingredient_id,
            food_id=line.food_id,
            food_name=line.food_name,
            unit_id=line.unit_id,
            unit_name=line.unit_name,
            required_amount=line.amount,
            reserved_amount=reserved_total,
            gap_amount=gap,
            convertible=convertible,
            allocations=allocations,
        ))
    return reports


# --------------------------------------------------------------------------- #
# Preview (read-only)
# --------------------------------------------------------------------------- #


def preview_meal_plan_reservation(meal_plan: MealPlan, actor=None, user_space: UserSpace | None = None,
                                  today: date | None = None) -> list[LineReport]:
    """Calculate the FEFO reservation preview for a meal plan without writing."""
    user_space = resolve_user_space(meal_plan, actor, user_space)
    today = today or timezone.localdate()
    with scopes_disabled():
        lines = get_requirement_lines(meal_plan)
        return _allocate(lines, meal_plan.space_id, user_space, today, lock=False)


# Backwards/intuitive alias.
preview_reservation = preview_meal_plan_reservation


# --------------------------------------------------------------------------- #
# Confirm (atomic write)
# --------------------------------------------------------------------------- #


def _active_reservation(meal_plan_id: int) -> InventoryReservation | None:
    return (
        InventoryReservation.objects
        .filter(meal_plan_id=meal_plan_id, status=InventoryReservation.STATUS_ACTIVE)
        .first()
    )


def _reports_from_reservation(reservation: InventoryReservation) -> list[LineReport]:
    """Rebuild line reports from a persisted reservation (idempotent replay)."""
    reports: dict[tuple, LineReport] = {}
    for alloc in reservation.allocations.all().select_related('food', 'unit', 'required_unit', 'entry__inventory_location'):
        key = (alloc.ingredient_id, alloc.food_id, alloc.required_unit_id)
        report = reports.get(key)
        if report is None:
            report = LineReport(
                ingredient_id=alloc.ingredient_id,
                food_id=alloc.food_id,
                food_name=alloc.food.name if alloc.food else '',
                unit_id=alloc.required_unit_id,
                unit_name=alloc.required_unit.name if alloc.required_unit else None,
                required_amount=ZERO,  # not snapshotted per line; summed below
                reserved_amount=ZERO,
                gap_amount=ZERO,
                convertible=True,
            )
            reports[key] = report
        report.reserved_amount = quantize_q16(report.reserved_amount + alloc.required_amount)
        report.allocations.append(Allocation(
            entry_id=alloc.entry_id,
            location_id=alloc.entry.inventory_location_id if alloc.entry else None,
            location_name=(alloc.entry.inventory_location.name if alloc.entry and alloc.entry.inventory_location else ''),
            entry_code=alloc.entry.code if alloc.entry else None,
            expires=alloc.expires,
            entry_unit_id=alloc.unit_id,
            entry_unit_name=alloc.unit.name if alloc.unit else None,
            required_unit_id=alloc.required_unit_id,
            required_unit_name=alloc.required_unit.name if alloc.required_unit else None,
            allocated_amount=Decimal(alloc.allocated_amount),
            covered_amount=Decimal(alloc.required_amount),
            conversion_factor=Decimal(alloc.conversion_factor),
        ))
    for gap in reservation.shopping_gaps.all().select_related('food', 'unit'):
        key = (gap.ingredient_id, gap.food_id, gap.unit_id)
        report = reports.get(key)
        if report is None:
            report = LineReport(
                ingredient_id=gap.ingredient_id,
                food_id=gap.food_id,
                food_name=gap.food.name if gap.food else '',
                unit_id=gap.unit_id,
                unit_name=gap.unit.name if gap.unit else None,
                required_amount=ZERO,
                reserved_amount=ZERO,
                gap_amount=ZERO,
                convertible=True,
            )
            reports[key] = report
        report.gap_amount = quantize_q16(report.gap_amount + Decimal(gap.amount))
    # Required = reserved + gap per line.
    for report in reports.values():
        report.required_amount = quantize_q16(report.reserved_amount + report.gap_amount)
    return list(reports.values())


def confirm_meal_plan_reservation(meal_plan: MealPlan, actor, shopping_list: ShoppingList | None = None,
                                  user_space: UserSpace | None = None, idempotency_key: str | None = None,
                                  today: date | None = None) -> ConfirmReport:
    """Preview + atomically confirm the reservation and write shopping gaps.

    Repeated calls for the same meal plan return the existing active
    reservation without deducting stock or creating duplicate list entries.
    """
    if actor is None or not getattr(actor, 'is_authenticated', False):
        raise ReservationError('An authenticated user is required to confirm a reservation.')

    user_space = resolve_user_space(meal_plan, actor, user_space)
    today = today or timezone.localdate()

    with scopes_disabled():
        existing = _active_reservation(meal_plan.id)
        if existing is not None:
            return ConfirmReport(reservation=existing, lines=_reports_from_reservation(existing), already_confirmed=True)

        if idempotency_key:
            by_key = InventoryReservation.objects.filter(idempotency_key=idempotency_key).first()
            if by_key is not None:
                return ConfirmReport(reservation=by_key, lines=_reports_from_reservation(by_key), already_confirmed=True)

        try:
            with transaction.atomic():
                lines = get_requirement_lines(meal_plan)
                reports = _allocate(lines, meal_plan.space_id, user_space, today, lock=True)

                reservation = InventoryReservation.objects.create(
                    meal_plan=meal_plan,
                    shopping_list=shopping_list,
                    status=InventoryReservation.STATUS_ACTIVE,
                    servings=meal_plan.servings,
                    idempotency_key=idempotency_key or None,
                    created_by=actor,
                    space_id=meal_plan.space_id,
                )

                gap_entries: list[ShoppingListEntry] = []
                for report in reports:
                    for alloc in report.allocations:
                        InventoryReservationAllocation.objects.create(
                            reservation=reservation,
                            ingredient_id=report.ingredient_id,
                            entry_id=alloc.entry_id,
                            food_id=report.food_id,
                            unit_id=alloc.entry_unit_id,
                            required_unit_id=alloc.required_unit_id,
                            required_amount=alloc.covered_amount,
                            allocated_amount=alloc.allocated_amount,
                            conversion_factor=alloc.conversion_factor,
                            expires=alloc.expires,
                            status=InventoryReservationAllocation.STATUS_ACTIVE,
                            space_id=meal_plan.space_id,
                        )

                        # Apply the deduction to the batch and write the audit log.
                        InventoryEntry.objects.filter(pk=alloc.entry_id).update(
                            amount=F('amount') - alloc.allocated_amount)
                        entry = InventoryEntry.objects.select_related('inventory_location').get(pk=alloc.entry_id)
                        InventoryLog.objects.create(
                            space_id=meal_plan.space_id,
                            entry=entry,
                            booking_type=InventoryLog.B_REMOVE,
                            old_amount=alloc.entry_old_amount,
                            new_amount=alloc.entry_new_amount,
                            old_inventory_location=entry.inventory_location,
                            new_inventory_location=entry.inventory_location,
                            note=f'Reservation #{reservation.pk} for meal plan #{meal_plan.pk}',
                        )

                    if report.gap_amount > EPS:
                        gap_entries.append(ShoppingListEntry(
                            list_recipe=None,
                            food_id=report.food_id,
                            unit_id=report.unit_id,
                            ingredient_id=report.ingredient_id,
                            amount=report.gap_amount,
                            created_by=actor,
                            space_id=meal_plan.space_id,
                            reservation=reservation,
                        ))

                if gap_entries:
                    ShoppingListEntry.objects.bulk_create(gap_entries)
                    if shopping_list is not None:
                        target_lists = [shopping_list]
                    else:
                        default_list = (
                            ShoppingList.objects.filter(space_id=meal_plan.space_id)
                            .order_by('pk').first()
                        )
                        if default_list is None:
                            default_list = ShoppingList.objects.create(
                                name=f'Meal plan {meal_plan.pk} shopping',
                                space_id=meal_plan.space_id,
                            )
                        target_lists = [default_list]
                        # Persist the resolved list on the reservation for later inspection.
                        reservation.shopping_list = default_list
                        reservation.save(update_fields=['shopping_list', 'updated_at'])

                    for entry in gap_entries:
                        for sl in target_lists:
                            entry.shopping_lists.add(sl)
                        # Mirror RecipeShoppingEditor: entries inherit the food's default lists.
                        for sl in entry.food.shopping_lists.all():
                            entry.shopping_lists.add(sl)
        except Exception:
            # Race loser on the partial unique constraint (or any failure): roll back and
            # replay the winning reservation if a concurrent confirmation created it.
            existing = _active_reservation(meal_plan.id)
            if existing is not None:
                return ConfirmReport(reservation=existing, lines=_reports_from_reservation(existing), already_confirmed=True)
            raise

        return ConfirmReport(reservation=reservation, lines=reports, already_confirmed=False)


# Intuitive aliases.
confirm_reservation = confirm_meal_plan_reservation


# --------------------------------------------------------------------------- #
# Release (cancel)
# --------------------------------------------------------------------------- #


def release_reservation(reservation: InventoryReservation, actor=None) -> ReleaseReport:
    """Return all active allocations of a reservation to their batches.

    Stock is credited back with ``InventoryLog`` add rows; active allocations
    and the reservation are marked released. Unchecked gap entries created for
    the reservation are deleted (checked gaps are kept as already-purchased
    items). Releasing an already-released reservation is a no-op success.
    """
    with scopes_disabled(), transaction.atomic():
        locked_reservation = InventoryReservation.objects.select_for_update().get(pk=reservation.pk)

        if locked_reservation.status == InventoryReservation.STATUS_RELEASED:
            return ReleaseReport(
                reservation_id=locked_reservation.pk,
                released_allocations=0,
                returned_total=ZERO,
                deleted_gap_entries=0,
                already_released=True,
            )
        if locked_reservation.status == InventoryReservation.STATUS_CONSUMED:
            raise ReservationStateError('Consumed reservations cannot be released.')

        allocations = list(
            InventoryReservationAllocation.objects
            .filter(reservation=locked_reservation, status=InventoryReservationAllocation.STATUS_ACTIVE)
            .select_related('entry', 'entry__inventory_location')
        )
        entry_ids = [a.entry_id for a in allocations]
        locked_entries = {
            e.id: e for e in InventoryEntry.objects.select_for_update().filter(id__in=entry_ids)
        }

        returned_total = ZERO
        for alloc in allocations:
            entry = locked_entries.get(alloc.entry_id)
            if entry is None:
                continue
            old_amount = Decimal(entry.amount or ZERO)
            returned = Decimal(alloc.allocated_amount)
            new_amount = quantize_q16(old_amount + returned)

            InventoryEntry.objects.filter(pk=entry.pk).update(amount=F('amount') + returned)
            InventoryLog.objects.create(
                space_id=locked_reservation.space_id,
                entry=entry,
                booking_type=InventoryLog.B_ADD,
                old_amount=old_amount,
                new_amount=new_amount,
                old_inventory_location=entry.inventory_location,
                new_inventory_location=entry.inventory_location,
                note=f'Reservation #{locked_reservation.pk} released (meal plan #{locked_reservation.meal_plan_id})',
            )
            alloc.status = InventoryReservationAllocation.STATUS_RELEASED
            alloc.save(update_fields=['status'])
            returned_total = quantize_q16(returned_total + returned)

        gap_queryset = ShoppingListEntry.objects.filter(reservation=locked_reservation, checked=False)
        deleted_gap_count = gap_queryset.count()
        gap_queryset.delete()

        locked_reservation.status = InventoryReservation.STATUS_RELEASED
        locked_reservation.released_at = timezone.now()
        locked_reservation.save()

        return ReleaseReport(
            reservation_id=locked_reservation.pk,
            released_allocations=len(allocations),
            returned_total=returned_total,
            deleted_gap_entries=deleted_gap_count,
        )


def release_meal_plan_reservations(meal_plan: MealPlan) -> list[ReleaseReport]:
    """Release every active reservation of a meal plan (used by meal-plan deletion)."""
    reports: list[ReleaseReport] = []
    with scopes_disabled():
        reservations = list(
            InventoryReservation.objects
            .filter(meal_plan=meal_plan, status=InventoryReservation.STATUS_ACTIVE)
            .order_by('pk')
        )
    for reservation in reservations:
        reports.append(release_reservation(reservation))
    return reports
