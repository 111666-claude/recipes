"""Service-level tests for meal-plan inventory reservation.

Covers the acceptance scenario from the task:

* two stock batches with different expiry dates are allocated FEFO;
* a fixed unit conversion (kg <-> g via UnitConversion) scales the recipe
  demand by the meal-plan servings;
* two meal plans confirmed concurrently never over-allocate and produce the
  exact remaining batch quantities and shopping gap;
* repeated confirmation is idempotent;
* releasing / deleting a meal plan returns unconsumed stock;
* household permission boundaries and expiry/conversion/space filters.

The threaded concurrency test runs on PostgreSQL only (row locks + real
transactions); the standalone ``scripts/verify_inventory_reservation.py``
re-runs the same scenario outside pytest against PostgreSQL.
"""

import threading
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

import pytest
from django.contrib import auth
from django.db import connections
from django.utils import timezone
from django_scopes import scopes_disabled

from cookbook.helper.inventory_reservation import (
    ReservationError,
    ReservationStateError,
    confirm_meal_plan_reservation,
    preview_meal_plan_reservation,
    release_meal_plan_reservations,
    release_reservation,
)
from cookbook.models import (
    Household,
    InventoryEntry,
    InventoryLocation,
    InventoryLog,
    InventoryReservation,
    InventoryReservationAllocation,
    MealPlan,
    MealType,
    Recipe,
    ShoppingList,
    ShoppingListEntry,
    Step,
    Food,
    Ingredient,
    Unit,
    UnitConversion,
    UserSpace,
)
from cookbook.tests.other.conftest import requires_postgres

KG = Decimal('1000')  # 1 kg = 1000 g fixed conversion


@pytest.fixture(autouse=True)
def _disable_django_scopes_for_test_body():
    # Test bodies call the ORM directly without the ScopeMiddleware active;
    # the service layer manages scopes itself for its own queries.
    with scopes_disabled():
        yield


@dataclass
class Scenario:
    space: object
    user: object
    user_space: UserSpace
    household_a: Household
    household_b: Household | None
    location_a: InventoryLocation
    location_b: InventoryLocation | None
    food: Food
    unit_kg: Unit
    unit_g: Unit
    recipe: Recipe
    ingredient: Ingredient
    meal_type: MealType
    shopping_list: ShoppingList
    early: InventoryEntry
    late: InventoryEntry
    other_hh: InventoryEntry | None = None
    today: object = None

    def make_meal_plan(self, servings='1', title='meal-plan', created_by=None):
        now = timezone.now()
        with scopes_disabled():
            return MealPlan.objects.create(
                recipe=self.recipe,
                servings=Decimal(str(servings)),
                title=title,
                created_by=created_by or self.user,
                meal_type=self.meal_type,
                from_date=now,
                to_date=now + timedelta(days=1),
                space=self.space,
            )


def build_scenario(space, client, *, second_household=True, conversion=True,
                   early_amount='1200', late_amount='2000', other_amount='1000'):
    """Create the fixed two-batch / fixed-conversion world used by the tests."""
    user = auth.get_user(client)
    today = timezone.localdate()
    with scopes_disabled():
        user_space = UserSpace.objects.get(user=user, space=space)

        household_a = Household.objects.create(name='household-A', space=space)
        user_space.household = household_a
        user_space.save()

        household_b = Household.objects.create(name='household-B', space=space) if second_household else None

        meal_type = MealType.objects.create(name='dinner', created_by=user, space=space)
        shopping_list = ShoppingList.objects.create(name='test-shopping-list', space=space)

        unit_kg = Unit.objects.create(name='kg', space=space)
        unit_g = Unit.objects.create(name='g', space=space)
        food = Food.objects.create(name='rice', space=space)

        if conversion:
            UnitConversion.objects.create(
                space=space, created_by=user,
                base_amount=Decimal('1'), base_unit=unit_kg,
                converted_amount=Decimal('1000'), converted_unit=unit_g,
            )

        recipe = Recipe.objects.create(
            name='rice-recipe', servings=1, internal=True, created_by=user, space=space)
        step = Step.objects.create(name='cook', instruction='cook', space=space)
        recipe.steps.add(step)
        ingredient = Ingredient.objects.create(
            amount=Decimal('2'), food=food, unit=unit_kg, space=space)
        step.ingredients.add(ingredient)

        location_a = InventoryLocation.objects.create(
            name='pantry-A', household=household_a, created_by=user, space=space)
        location_b = InventoryLocation.objects.create(
            name='pantry-B-other-household', household=household_b or household_a,
            created_by=user, space=space) if second_household else None

        early = InventoryEntry.objects.create(
            inventory_location=location_a, food=food, unit=unit_g, amount=Decimal(early_amount),
            expires=today + timedelta(days=2), code='EARLY1', created_by=user, space=space)
        late = InventoryEntry.objects.create(
            inventory_location=location_a, food=food, unit=unit_g, amount=Decimal(late_amount),
            expires=today + timedelta(days=20), code='LATE1', created_by=user, space=space)
        other_hh = None
        if second_household:
            other_hh = InventoryEntry.objects.create(
                inventory_location=location_b, food=food, unit=unit_g, amount=Decimal(other_amount),
                expires=today + timedelta(days=1), code='OTHER1', created_by=user, space=space)

    return Scenario(
        space=space, user=user, user_space=user_space,
        household_a=household_a, household_b=household_b,
        location_a=location_a, location_b=location_b,
        food=food, unit_kg=unit_kg, unit_g=unit_g,
        recipe=recipe, ingredient=ingredient, meal_type=meal_type,
        shopping_list=shopping_list, early=early, late=late, other_hh=other_hh, today=today,
    )


def entry_amount(entry_id):
    with scopes_disabled():
        return Decimal(InventoryEntry.objects.get(pk=entry_id).amount)


# --------------------------------------------------------------------------- #
# Preview / FEFO / conversion
# --------------------------------------------------------------------------- #


def test_preview_is_readonly_fefo_with_fixed_conversion(space_1, u1_s1):
    s = build_scenario(space_1, u1_s1)
    mp = s.make_meal_plan(servings='1')

    lines = preview_meal_plan_reservation(mp, actor=s.user, user_space=s.user_space)
    assert len(lines) == 1
    line = lines[0]

    # Recipe is 2 kg for 1 serving; meal plan is 1 serving -> 2 kg = 2000 g.
    assert line.required_amount == Decimal('2')
    assert line.unit_name == 'kg'
    assert line.convertible is True
    assert line.gap_amount == 0

    # FEFO: early batch (expires +2d) first, then late batch (+20d).
    assert [a.entry_id for a in line.allocations] == [s.early.id, s.late.id]
    first, second = line.allocations
    assert first.allocated_amount == Decimal('1200')      # whole early batch in g
    assert first.covered_amount == Decimal('1.2')         # 1200 g = 1.2 kg
    assert first.conversion_factor == KG
    assert second.allocated_amount == Decimal('800')
    assert second.covered_amount == Decimal('0.8')
    assert line.reserved_amount == Decimal('2')

    # Preview must not mutate stock.
    assert entry_amount(s.early.id) == Decimal('1200')
    assert entry_amount(s.late.id) == Decimal('2000')
    assert InventoryReservation.objects.count() == 0


def test_preview_scales_by_meal_plan_servings(space_1, u1_s1):
    s = build_scenario(space_1, u1_s1, early_amount='500', late_amount='500')
    # Recipe yields 1 serving with 2 kg; meal plan for 3 servings -> 6 kg = 6000 g.
    mp = s.make_meal_plan(servings='3')

    line = preview_meal_plan_reservation(mp, actor=s.user, user_space=s.user_space)[0]
    assert line.required_amount == Decimal('6')
    assert [a.entry_id for a in line.allocations] == [s.early.id, s.late.id]
    assert sum((a.allocated_amount for a in line.allocations), Decimal(0)) == Decimal('1000')
    assert line.reserved_amount == Decimal('1')        # 1000 g = 1 kg covered
    assert line.gap_amount == Decimal('5')             # 5 kg short


def test_expired_and_non_convertible_and_cross_space_stock_excluded(space_1, u1_s1, space_2, u1_s2):
    s = build_scenario(space_1, u1_s1)  # explicit kg <-> g conversion + early/late g batches
    today = s.today
    with scopes_disabled():
        # Expired batch of the same food/unit must be ignored.
        expired = InventoryEntry.objects.create(
            inventory_location=s.location_a, food=s.food, unit=s.unit_g, amount=Decimal('900'),
            expires=today - timedelta(days=1), code='EXPIRED1', created_by=s.user, space=space_1)
        # A batch in a unit with no conversion path to the recipe kg unit.
        unit_box = Unit.objects.create(name='box', space=space_1)
        box_batch = InventoryEntry.objects.create(
            inventory_location=s.location_a, food=s.food, unit=unit_box, amount=Decimal('7'),
            expires=today + timedelta(days=30), code='BOX1', created_by=s.user, space=space_1)
        # Rogue entry in another space referencing the same food id must be ignored.
        cross_location = InventoryLocation.objects.create(
            name='other-space-pantry',
            household=Household.objects.create(name='h2', space=space_2),
            created_by=auth.get_user(u1_s2), space=space_2)
        cross = InventoryEntry.objects.create(
            inventory_location=cross_location, food=s.food, unit=s.unit_g, amount=Decimal('5000'),
            expires=today + timedelta(days=30), code='CROSS1',
            created_by=auth.get_user(u1_s2), space=space_2)

    mp = s.make_meal_plan(servings='1')
    line = preview_meal_plan_reservation(mp, actor=s.user, user_space=s.user_space)[0]
    allocated_ids = [a.entry_id for a in line.allocations]
    # Only the two eligible FEFO batches (same space, fresh, convertible).
    assert allocated_ids == [s.early.id, s.late.id]
    assert expired.id not in allocated_ids
    assert box_batch.id not in allocated_ids
    assert cross.id not in allocated_ids
    assert line.gap_amount == 0

    # A recipe expressed in custom units with no UnitConversion path and names
    # outside the built-in weight/volume table cannot use any stock batch.
    with scopes_disabled():
        unit_bag = Unit.objects.create(name='bag', space=space_1)
        unit_carton = Unit.objects.create(name='carton', space=space_1)
        food_custom = Food.objects.create(name='custom-flour', space=space_1)
        recipe_custom = Recipe.objects.create(
            name='custom-unit-recipe', servings=1, internal=True, created_by=s.user, space=space_1)
        step_custom = Step.objects.create(name='cook', instruction='cook', space=space_1)
        recipe_custom.steps.add(step_custom)
        Ingredient.objects.create(
            amount=Decimal('3'), food=food_custom, unit=unit_bag, space=space_1)
        custom_ingredient = Ingredient.objects.get(food=food_custom)
        step_custom.ingredients.add(custom_ingredient)
        batch_non_convertible = InventoryEntry.objects.create(
            inventory_location=s.location_a, food=food_custom, unit=unit_carton, amount=Decimal('10'),
            expires=today + timedelta(days=30), code='NC1', created_by=s.user, space=space_1)
        now = timezone.now()
        mp_custom = MealPlan.objects.create(
            recipe=recipe_custom, servings=1, title='custom-units', created_by=s.user,
            meal_type=s.meal_type, from_date=now, to_date=now + timedelta(days=1), space=space_1)

    line2 = preview_meal_plan_reservation(mp_custom, actor=s.user, user_space=s.user_space)[0]
    assert line2.convertible is False
    assert line2.allocations == []
    assert line2.gap_amount == Decimal('3')
    assert entry_amount(batch_non_convertible.id) == Decimal('10')


def test_preview_without_recipe_raises(space_1, u1_s1):
    s = build_scenario(space_1, u1_s1)
    with scopes_disabled():
        mp = MealPlan.objects.create(
            recipe=None, servings=1, title='no-recipe', created_by=s.user,
            meal_type=s.meal_type, from_date=timezone.now(), to_date=timezone.now(), space=space_1)
    with pytest.raises(ReservationError):
        preview_meal_plan_reservation(mp, actor=s.user, user_space=s.user_space)


# --------------------------------------------------------------------------- #
# Confirm / atomic writes / idempotency
# --------------------------------------------------------------------------- #


def test_confirm_writes_reservation_deduction_logs_and_gap(space_1, u1_s1):
    s = build_scenario(space_1, u1_s1, early_amount='500', late_amount='500')
    mp = s.make_meal_plan(servings='1')  # needs 2000 g, stock 1000 g

    report = confirm_meal_plan_reservation(
        mp, s.user, shopping_list=s.shopping_list, user_space=s.user_space)
    assert report.already_confirmed is False
    r = report.reservation
    assert r.status == InventoryReservation.STATUS_ACTIVE
    assert r.meal_plan_id == mp.id
    assert r.shopping_list_id == s.shopping_list.id
    assert r.servings == Decimal('1')

    # FEFO allocation: early 500 g + late 500 g -> 1 kg covered, 1 kg gap.
    allocs = list(r.allocations.order_by('id'))
    assert [a.entry_id for a in allocs] == [s.early.id, s.late.id]
    assert sum((a.allocated_amount for a in allocs), Decimal(0)) == Decimal('1000')
    assert all(a.status == InventoryReservationAllocation.STATUS_ACTIVE for a in allocs)
    assert all(a.ingredient_id == s.ingredient.id for a in allocs)

    # Stock deducted.
    assert entry_amount(s.early.id) == Decimal('0')
    assert entry_amount(s.late.id) == Decimal('0')

    # Audit logs for the two deductions.
    logs = InventoryLog.objects.filter(note__contains=f'Reservation #{r.id}')
    assert logs.count() == 2
    assert set(logs.values_list('booking_type', flat=True)) == {InventoryLog.B_REMOVE}

    # Shopping gap: 1 kg in the recipe unit, linked to reservation + list.
    gaps = list(ShoppingListEntry.objects.filter(reservation=r))
    assert len(gaps) == 1
    gap = gaps[0]
    assert gap.amount == Decimal('1')
    assert gap.unit_id == s.unit_kg.id
    assert gap.food_id == s.food.id
    assert gap.ingredient_id == s.ingredient.id
    assert list(gap.shopping_lists.values_list('id', flat=True)) == [s.shopping_list.id]
    assert report.lines[0].gap_amount == Decimal('1')


def test_repeated_confirm_is_idempotent(space_1, u1_s1):
    s = build_scenario(space_1, u1_s1)
    mp = s.make_meal_plan(servings='1')

    first = confirm_meal_plan_reservation(
        mp, s.user, shopping_list=s.shopping_list, user_space=s.user_space)
    assert first.already_confirmed is False
    r_id = first.reservation.id

    early_before = entry_amount(s.early.id)
    late_before = entry_amount(s.late.id)
    alloc_count = InventoryReservationAllocation.objects.count()
    gap_count = ShoppingListEntry.objects.filter(reservation__isnull=False).count()

    second = confirm_meal_plan_reservation(
        mp, s.user, shopping_list=s.shopping_list, user_space=s.user_space)
    third = confirm_meal_plan_reservation(
        mp, s.user, shopping_list=s.shopping_list, user_space=s.user_space)

    assert second.already_confirmed is True
    assert third.already_confirmed is True
    assert second.reservation.id == r_id
    assert third.reservation.id == r_id
    assert entry_amount(s.early.id) == early_before
    assert entry_amount(s.late.id) == late_before
    assert InventoryReservationAllocation.objects.count() == alloc_count
    assert ShoppingListEntry.objects.filter(reservation__isnull=False).count() == gap_count
    assert InventoryReservation.objects.filter(meal_plan=mp).count() == 1


def test_two_sequential_meal_plans_share_fefo_stock_and_produce_one_gap(space_1, u1_s1):
    s = build_scenario(space_1, u1_s1)  # early 1200 (+2d), late 2000 (+20d); demand 2000 g each
    mp1 = s.make_meal_plan(servings='1', title='mp-1')
    mp2 = s.make_meal_plan(servings='1', title='mp-2')

    r1 = confirm_meal_plan_reservation(mp1, s.user, shopping_list=s.shopping_list, user_space=s.user_space)
    # First plan takes the whole early batch (1200) + 800 of the late batch.
    a1 = list(r1.reservation.allocations.order_by('id'))
    assert [(a.entry_id, a.allocated_amount) for a in a1] == [
        (s.early.id, Decimal('1200')), (s.late.id, Decimal('800'))]
    assert r1.lines[0].gap_amount == 0

    r2 = confirm_meal_plan_reservation(mp2, s.user, shopping_list=s.shopping_list, user_space=s.user_space)
    # Second plan only finds 1200 g left in the late batch; 800 g (0.8 kg) is the gap.
    a2 = list(r2.reservation.allocations.order_by('id'))
    assert [(a.entry_id, a.allocated_amount) for a in a2] == [(s.late.id, Decimal('1200'))]
    assert r2.lines[0].gap_amount == Decimal('0.8')

    # Remaining quantities: both batches exhausted, unauthorized household batch untouched.
    assert entry_amount(s.early.id) == Decimal('0')
    assert entry_amount(s.late.id) == Decimal('0')
    assert entry_amount(s.other_hh.id) == Decimal('1000')

    gaps = ShoppingListEntry.objects.filter(reservation__isnull=False)
    assert gaps.count() == 1
    assert gaps.first().amount == Decimal('0.8')
    assert gaps.first().unit_id == s.unit_kg.id


@requires_postgres
@pytest.mark.django_db(transaction=True)
def test_concurrent_confirm_two_meal_plans_is_safe(space_1, u1_s1):
    """Two meal plans confirmed in parallel against the same FEFO batches."""
    s = build_scenario(space_1, u1_s1)
    mp1 = s.make_meal_plan(servings='1', title='concurrent-1')
    mp2 = s.make_meal_plan(servings='1', title='concurrent-2')

    outcomes = {}
    errors = {}
    barrier = threading.Barrier(2)

    def worker(key, mp):
        try:
            barrier.wait(timeout=30)
            outcomes[key] = confirm_meal_plan_reservation(
                mp, s.user, shopping_list=s.shopping_list, user_space=s.user_space)
        except Exception as exc:  # pragma: no cover - reported below
            errors[key] = repr(exc)
        finally:
            connections['default'].close()

    t1 = threading.Thread(target=worker, args=('mp1', mp1))
    t2 = threading.Thread(target=worker, args=('mp2', mp2))
    t1.start()
    t2.start()
    t1.join(timeout=120)
    t2.join(timeout=120)

    assert not errors, errors
    assert set(outcomes) == {'mp1', 'mp2'}
    assert all(not r.already_confirmed for r in outcomes.values())

    # Aggregate invariants regardless of which thread won the lock race.
    assert entry_amount(s.early.id) == Decimal('0')
    assert entry_amount(s.late.id) == Decimal('0')
    assert entry_amount(s.other_hh.id) == Decimal('1000')

    reservations = list(InventoryReservation.objects.filter(
        meal_plan__in=[mp1, mp2], status='active'))
    assert len(reservations) == 2
    allocs = InventoryReservationAllocation.objects.filter(reservation__in=reservations)
    # 1200 (early) + 800 + 1200 (late) = 3 allocation rows, 3200 g deducted.
    assert allocs.count() == 3
    assert sum((Decimal(a.allocated_amount) for a in allocs), Decimal(0)) == Decimal('3200')

    # Every reservation's allocations are in FEFO expiry order.
    for r in reservations:
        expiries = [a.expires for a in r.allocations.order_by('id')]
        assert expiries == sorted(expiries, key=lambda d: (d is None, d))

    gaps = list(ShoppingListEntry.objects.filter(reservation__in=reservations))
    assert len(gaps) == 1
    assert gaps[0].amount == Decimal('0.8')

    # No stock ever went negative (DB check on the locked column values).
    for entry_id in (s.early.id, s.late.id):
        assert entry_amount(entry_id) >= 0


# --------------------------------------------------------------------------- #
# Release / cancel
# --------------------------------------------------------------------------- #


def test_release_restores_stock_and_removes_unchecked_gaps(space_1, u1_s1):
    s = build_scenario(space_1, u1_s1, early_amount='500', late_amount='500')
    mp = s.make_meal_plan(servings='1')
    report = confirm_meal_plan_reservation(
        mp, s.user, shopping_list=s.shopping_list, user_space=s.user_space)
    r = report.reservation

    release = release_reservation(r, actor=s.user)
    assert release.already_released is False
    assert release.released_allocations == 2
    assert release.returned_total == Decimal('1000')
    assert release.deleted_gap_entries == 1

    r.refresh_from_db()
    assert r.status == InventoryReservation.STATUS_RELEASED
    assert r.released_at is not None
    assert InventoryReservationAllocation.objects.filter(reservation=r, status='active').count() == 0

    assert entry_amount(s.early.id) == Decimal('500')
    assert entry_amount(s.late.id) == Decimal('500')
    assert ShoppingListEntry.objects.filter(reservation=r).count() == 0

    # Add logs for the release (B_ADD).
    release_logs = InventoryLog.objects.filter(note__contains=f'Reservation #{r.id} released')
    assert release_logs.count() == 2
    assert set(release_logs.values_list('booking_type', flat=True)) == {InventoryLog.B_ADD}

    # Releasing again is a safe no-op.
    again = release_reservation(r, actor=s.user)
    assert again.already_released is True
    assert again.returned_total == Decimal('0')
    assert entry_amount(s.early.id) == Decimal('500')


def test_release_keeps_checked_gap_entries(space_1, u1_s1):
    s = build_scenario(space_1, u1_s1, early_amount='100', late_amount='100')
    mp = s.make_meal_plan(servings='1')
    r = confirm_meal_plan_reservation(
        mp, s.user, shopping_list=s.shopping_list, user_space=s.user_space).reservation
    gap = ShoppingListEntry.objects.get(reservation=r)
    gap.checked = True
    gap.save()

    release = release_reservation(r, actor=s.user)
    assert release.deleted_gap_entries == 0
    assert ShoppingListEntry.objects.filter(reservation=r, checked=True).count() == 1
    assert entry_amount(s.early.id) == Decimal('100')


def test_consumed_reservation_cannot_be_released(space_1, u1_s1):
    s = build_scenario(space_1, u1_s1)
    mp = s.make_meal_plan(servings='1')
    r = confirm_meal_plan_reservation(
        mp, s.user, shopping_list=s.shopping_list, user_space=s.user_space).reservation
    r.status = InventoryReservation.STATUS_CONSUMED
    r.save(update_fields=['status'])
    with pytest.raises(ReservationStateError):
        release_reservation(r, actor=s.user)
    # Stock stays deducted.
    assert entry_amount(s.early.id) == Decimal('0')


def test_deleting_meal_plan_releases_active_reservation(space_1, u1_s1):
    s = build_scenario(space_1, u1_s1)
    mp = s.make_meal_plan(servings='1')
    r = confirm_meal_plan_reservation(
        mp, s.user, shopping_list=s.shopping_list, user_space=s.user_space).reservation
    assert InventoryReservation.objects.filter(id=r.id).exists()

    # Canceling the meal plan through the ORM (as the API DELETE would) triggers
    # the pre_delete signal that releases unconsumed reservations.
    with scopes_disabled():
        mp.delete()

    assert not MealPlan.objects.filter(id=mp.id).exists()
    # Reservation cascaded away with the meal plan; stock was returned first.
    assert not InventoryReservation.objects.filter(id=r.id).exists()
    assert entry_amount(s.early.id) == Decimal('1200')
    assert entry_amount(s.late.id) == Decimal('2000')
    assert not ShoppingListEntry.objects.filter(reservation_id=r.id).exists()
    assert InventoryLog.objects.filter(note__contains='released').count() >= 2


def test_release_meal_plan_reservations_helper(space_1, u1_s1):
    s = build_scenario(space_1, u1_s1)
    mp = s.make_meal_plan(servings='1')
    confirm_meal_plan_reservation(mp, s.user, shopping_list=s.shopping_list, user_space=s.user_space)
    reports = release_meal_plan_reservations(mp)
    assert len(reports) == 1
    assert reports[0].returned_total == Decimal('2000')
    assert entry_amount(s.early.id) == Decimal('1200')
    assert entry_amount(s.late.id) == Decimal('2000')
