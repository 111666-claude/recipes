#!/usr/bin/env python3
"""End-to-end verification for the meal-plan inventory reservation feature.

Runs the exact acceptance scenario from the task against a real PostgreSQL
database (pass DATABASE_URL, e.g.
``DATABASE_URL=postgres://postgres:postgres@127.0.0.1:5432/tandoor487``):

  * two stock batches with different expiry dates (FEFO ordering);
  * a fixed unit conversion (1 kg = 1000 g via UnitConversion);
  * two meal plans confirmed concurrently by two threads;
  * asserts the remaining batch quantities and the shopping-list gap;
  * checks idempotent re-confirmation, release (cancel) restoration and
    household permission isolation (an earlier-expiry batch in another
    household must never be read or allocated).

Exit code 0 means every assertion passed.
"""

import os
import sys
import threading
import traceback
from datetime import timedelta
from decimal import Decimal

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'recipes.settings')

import django  # noqa: E402

django.setup()

from django.contrib.auth.models import Group, User  # noqa: E402
from django.db import connections  # noqa: E402
from django.utils import timezone  # noqa: E402
from django_scopes import scopes_disabled  # noqa: E402

# Standalone script: disable django-scopes for the whole main thread while
# keeping the context manager alive (a bare scopes_disabled().__enter__()
# temporary would be garbage-collected and restore the scope state).
_SCOPE_DISABLE_CM = scopes_disabled()
_SCOPE_DISABLE_CM.__enter__()

from cookbook.helper.inventory_reservation import (  # noqa: E402
    confirm_meal_plan_reservation,
    preview_meal_plan_reservation,
    release_reservation,
)
from cookbook.models import (  # noqa: E402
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
    Space,
)

TAG = timezone.now().strftime('%Y%m%d%H%M%S')
FAILURES: list[str] = []


def check(name: str, actual, expected) -> None:
    ok = actual == expected
    print(f'  [{"PASS" if ok else "FAIL"}] {name}: actual={actual!r} expected={expected!r}')
    if not ok:
        FAILURES.append(f'{name}: {actual!r} != {expected!r}')


def section(title: str) -> None:
    print(f'\n=== {title} ===')


def build_world():
    today = timezone.localdate()
    with scopes_disabled():
        admin_group, _ = Group.objects.get_or_create(name='admin')
        user_group, _ = Group.objects.get_or_create(name='user')

        space = Space.objects.create(name=f'VERIFY-SPACE-{TAG}', created_by=None)

        user = User.objects.create(username=f'verify-user-{TAG}', email=f'{TAG}@verify.local')
        us = UserSpace.objects.create(user=user, space=space, active=True)
        us.groups.add(user_group, admin_group)

        household_a = Household.objects.create(name=f'VERIFY-HA-{TAG}', space=space)
        household_b = Household.objects.create(name=f'VERIFY-HB-{TAG}', space=space)
        us.household = household_a
        us.save()

        meal_type = MealType.objects.create(name=f'VERIFY-Dinner-{TAG}', created_by=user, space=space)
        shopping_list = ShoppingList.objects.create(name=f'VERIFY-SHOP-{TAG}', space=space)

        unit_kg = Unit.objects.create(name='kg', space=space)
        unit_g = Unit.objects.create(name='g', space=space)
        food = Food.objects.create(name=f'VERIFY-大米-{TAG}', space=space)

        # Fixed conversion: 1 kg -> 1000 g (exact Decimal ratio).
        UnitConversion.objects.create(
            space=space, created_by=user,
            base_amount=Decimal('1'), base_unit=unit_kg,
            converted_amount=Decimal('1000'), converted_unit=unit_g,
        )

        recipe = Recipe.objects.create(
            name=f'VERIFY-Recipe-{TAG}', servings=1, internal=True, created_by=user, space=space)
        step = Step.objects.create(name='cook', instruction='cook rice', space=space)
        recipe.steps.add(step)
        ingredient = Ingredient.objects.create(
            amount=Decimal('2'), food=food, unit=unit_kg, space=space)
        step.ingredients.add(ingredient)

        location_a = InventoryLocation.objects.create(
            name=f'VERIFY-储物柜A-{TAG}', household=household_a, created_by=user, space=space)
        location_b = InventoryLocation.objects.create(
            name=f'VERIFY-储物柜B-OTHER-HOUSEHOLD-{TAG}', household=household_b, created_by=user, space=space)

        # Two batches with different expiry dates, both in household A.
        batch_early = InventoryEntry.objects.create(
            inventory_location=location_a, food=food, unit=unit_g, amount=Decimal('1200'),
            expires=today + timedelta(days=2), code=f'E{TAG[-8:]}', created_by=user, space=space)
        batch_late = InventoryEntry.objects.create(
            inventory_location=location_a, food=food, unit=unit_g, amount=Decimal('2000'),
            expires=today + timedelta(days=20), code=f'L{TAG[-8:]}', created_by=user, space=space)

        # Unauthorized household batch: earlier expiry but in household B.
        batch_other = InventoryEntry.objects.create(
            inventory_location=location_b, food=food, unit=unit_g, amount=Decimal('1000'),
            expires=today + timedelta(days=1), code=f'X{TAG[-8:]}', created_by=user, space=space)

        now = timezone.now()
        mp1 = MealPlan.objects.create(
            recipe=recipe, servings=Decimal('1'), title=f'VERIFY-MP1-{TAG}', created_by=user,
            meal_type=meal_type, from_date=now, to_date=now, space=space)
        mp2 = MealPlan.objects.create(
            recipe=recipe, servings=Decimal('1'), title=f'VERIFY-MP2-{TAG}', created_by=user,
            meal_type=meal_type, from_date=now, to_date=now, space=space)
        mp3 = MealPlan.objects.create(
            recipe=recipe, servings=Decimal('1'), title=f'VERIFY-MP3-PERM-{TAG}', created_by=user,
            meal_type=meal_type, from_date=now, to_date=now, space=space)

    return dict(locals())


def run_concurrent_confirm(mp1, mp2, user, us, shopping_list):
    results = {}
    errors = {}
    barrier = threading.Barrier(2)

    def worker(key, mp):
        try:
            barrier.wait(timeout=30)
            report = confirm_meal_plan_reservation(
                mp, user, shopping_list=shopping_list, user_space=us)
            results[key] = report
        except Exception:  # noqa: BLE001
            errors[key] = traceback.format_exc()
        finally:
            connections['default'].close()

    t1 = threading.Thread(target=worker, args=('mp1', mp1), name='confirm-mp1')
    t2 = threading.Thread(target=worker, args=('mp2', mp2), name='confirm-mp2')
    t1.start()
    t2.start()
    t1.join(timeout=120)
    t2.join(timeout=120)
    return results, errors


def main() -> int:
    w = build_world()
    print(f'Verification run tag: {TAG}')

    # ---- 1. Preview (read-only) shows FEFO order and scaled demand ---------
    section('1. Preview for MP1 (2 kg demand -> 2000 g, FEFO)')
    with scopes_disabled():
        preview = preview_meal_plan_reservation(w['mp1'], actor=w['user'], user_space=w['us'])
    line = preview[0]
    print('  line:', line.to_dict())
    check('preview required (kg)', line.required_amount, Decimal('2.0000000000000000'))
    check('preview first batch is early expiry', line.allocations[0].entry_id, w['batch_early'].id)
    check('preview early batch take (g)', line.allocations[0].allocated_amount, Decimal('1200.0000000000000000'))
    check('preview second batch is late expiry', line.allocations[1].entry_id, w['batch_late'].id)
    check('preview late batch take (g)', line.allocations[1].allocated_amount, Decimal('800.0000000000000000'))
    check('preview gap', line.gap_amount, Decimal('0'))
    check('preview did not mutate stock',
          InventoryEntry.objects.get(pk=w['batch_early'].pk).amount, Decimal('1200'))

    # ---- 2. Permission preview: earlier-expiry other-household batch ignored -
    section('2. Household permission isolation (MP3, actor in household A)')
    with scopes_disabled():
        perm_preview = preview_meal_plan_reservation(w['mp3'], actor=w['user'], user_space=w['us'])
    p_alloc_locations = {a.location_id for a in perm_preview[0].allocations}
    print('  allocation locations:', p_alloc_locations, 'unauthorized loc:', w['location_b'].id)
    check('no unauthorized location read/used', p_alloc_locations, {w['location_a'].id})
    check('other-household batch untouched by preview',
          InventoryEntry.objects.get(pk=w['batch_other'].pk).amount, Decimal('1000'))

    # ---- 3. Two concurrent confirmations -----------------------------------
    section('3. Concurrent confirm of MP1 and MP2 (threads + row locks)')
    results, errors = run_concurrent_confirm(
        w['mp1'], w['mp2'], w['user'], w['us'], w['shopping_list'])
    for key, err in errors.items():
        print(f'  WORKER {key} ERROR:\n{err}')
    check('both concurrent confirms succeeded', sorted(results), ['mp1', 'mp2'])

    with scopes_disabled():
        early = InventoryEntry.objects.get(pk=w['batch_early'].pk)
        late = InventoryEntry.objects.get(pk=w['batch_late'].pk)
        other = InventoryEntry.objects.get(pk=w['batch_other'].pk)
        gaps = list(ShoppingListEntry.objects.filter(reservation__isnull=False))
        reservations = list(InventoryReservation.objects.filter(
            meal_plan__in=[w['mp1'], w['mp2']], status='active'))
        all_allocs = list(
            InventoryReservationAllocation.objects
            .filter(reservation__in=reservations).order_by('reservation_id', 'id'))

    print(f'  batch early remaining: {early.amount} (expires {early.expires})')
    print(f'  batch late  remaining: {late.amount} (expires {late.expires})')
    print(f'  other HH    remaining: {other.amount}')
    print(f'  active reservations: {len(reservations)}, allocations: {len(all_allocs)}, gap entries: {len(gaps)}')
    for r in reservations:
        print(f'    reservation #{r.id} mp={r.meal_plan_id} already={r.id is None} '
              f'allocs={[(a.entry_id, str(a.allocated_amount), str(a.expires)) for a in r.allocations.all().order_by("id")]} '
              f'gaps={[(str(g.amount), g.unit_id) for g in r.shopping_gaps.all()]}')

    check('early batch remaining', Decimal(early.amount), Decimal('0'))
    check('late batch remaining', Decimal(late.amount), Decimal('0'))
    check('unauthorized batch never occupied', Decimal(other.amount), Decimal('1000'))
    check('two active reservations', len(reservations), 2)
    check('three FEFO allocation rows total (1200+800 then 1200)', len(all_allocs), 3)
    check('total deducted from batches (g)',
          sum((Decimal(a.allocated_amount) for a in all_allocs), Decimal(0)), Decimal('3200'))

    # FEFO order inside every reservation: expiry dates non-decreasing by allocation id.
    for r in reservations:
        expiries = [a.expires for a in r.allocations.all().order_by('id')]
        check(f'reservation #{r.id} FEFO expiry order', expiries, sorted(expiries, key=lambda d: (d is None, d)))

    # Shopping gap: exactly one entry of 0.8 kg attached to the shared list.
    check('exactly one shopping gap row', len(gaps), 1)
    gap = gaps[0]
    check('gap amount (kg)', Decimal(gap.amount), Decimal('0.8'))
    check('gap unit is kg', gap.unit_id, w['unit_kg'].id)
    check('gap attached to shopping list',
          list(gap.shopping_lists.values_list('id', flat=True)), [w['shopping_list'].id])
    print(f'  gap entry #{gap.id}: {gap.amount} {gap.unit.name} food={gap.food.name} '
          f'on list {list(gap.shopping_lists.values_list("name", flat=True))}')

    # ---- 4. Idempotent re-confirmation --------------------------------------
    section('4. Repeated confirmation must not deduct twice')
    before = {
        'early': Decimal(InventoryEntry.objects.get(pk=w['batch_early'].pk).amount),
        'late': Decimal(InventoryEntry.objects.get(pk=w['batch_late'].pk).amount),
        'allocs': InventoryReservationAllocation.objects.count(),
        'gaps': ShoppingListEntry.objects.filter(reservation__isnull=False).count(),
    }
    with scopes_disabled():
        r1_again = confirm_meal_plan_reservation(w['mp1'], w['user'], shopping_list=w['shopping_list'], user_space=w['us'])
        r2_again = confirm_meal_plan_reservation(w['mp2'], w['user'], shopping_list=w['shopping_list'], user_space=w['us'])
    check('re-confirm MP1 reports already_confirmed', r1_again.already_confirmed, True)
    check('re-confirm MP2 reports already_confirmed', r2_again.already_confirmed, True)
    after = {
        'early': Decimal(InventoryEntry.objects.get(pk=w['batch_early'].pk).amount),
        'late': Decimal(InventoryEntry.objects.get(pk=w['batch_late'].pk).amount),
        'allocs': InventoryReservationAllocation.objects.count(),
        'gaps': ShoppingListEntry.objects.filter(reservation__isnull=False).count(),
    }
    check('stock unchanged after repeat', after, before)
    check('only one active reservation per meal plan',
          InventoryReservation.objects.filter(meal_plan__in=[w['mp1'], w['mp2']], status='active').count(), 2)

    # ---- 5. Release (cancel) both meal plans -> stock restored --------------
    section('5. Release reservations (cancel meal plans) restores stock and removes gaps')
    with scopes_disabled():
        for r in InventoryReservation.objects.filter(
                meal_plan__in=[w['mp1'], w['mp2']], status='active').order_by('id'):
            rep = release_reservation(r, actor=w['user'])
            print(f'  released reservation #{r.id}: allocs={rep.released_allocations} '
                  f'returned={rep.returned_total} deleted_gaps={rep.deleted_gap_entries}')
        early = InventoryEntry.objects.get(pk=w['batch_early'].pk)
        late = InventoryEntry.objects.get(pk=w['batch_late'].pk)
        active_left = InventoryReservation.objects.filter(
            meal_plan__in=[w['mp1'], w['mp2']], status='active').count()
        gaps_left = ShoppingListEntry.objects.filter(reservation__isnull=False).count()
        logs = InventoryLog.objects.filter(note__contains='Reservation #').count()

    check('early batch restored to 1200 g', Decimal(early.amount), Decimal('1200'))
    check('late batch restored to 2000 g', Decimal(late.amount), Decimal('2000'))
    check('no active reservations left', active_left, 0)
    check('generated gap entries removed', gaps_left, 0)
    check('reservation audit logs written (deduct + release)', logs >= 6, True)

    # Releasing again is a no-op success.
    with scopes_disabled():
        first_released = InventoryReservation.objects.filter(meal_plan=w['mp1'], status='released').first()
        again = release_reservation(first_released, actor=w['user'])
    check('double release is idempotent no-op', (again.already_released, again.returned_total), (True, Decimal('0')))
    check('stock still restored after double release',
          (Decimal(InventoryEntry.objects.get(pk=w['batch_early'].pk).amount),
           Decimal(InventoryEntry.objects.get(pk=w['batch_late'].pk).amount)),
          (Decimal('1200'), Decimal('2000')))

    section('RESULT')
    if FAILURES:
        print(f'VERIFICATION FAILED with {len(FAILURES)} failure(s):')
        for f in FAILURES:
            print(' -', f)
        return 1
    print('ALL CHECKS PASSED: FEFO allocation, concurrent safety, fixed conversion,')
    print('remaining quantities, shopping gap, idempotency, release restore and')
    print('household permission isolation are all correct.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
