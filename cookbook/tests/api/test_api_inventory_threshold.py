import datetime
from decimal import Decimal

import pytest
from django.contrib import auth
from django.urls import reverse
from django_scopes import scopes_disabled

from cookbook.helper.inventory_threshold_helper import available_amount, evaluate_threshold
from cookbook.models import (
    Food,
    Household,
    InventoryAlert,
    InventoryEntry,
    InventoryLocation,
    InventoryThreshold,
    Unit,
    UnitConversion,
    UserSpace,
)

THRESHOLD_LIST_URL = 'api:inventorythreshold-list'
THRESHOLD_DETAIL_URL = 'api:inventorythreshold-detail'
ALERT_LIST_URL = 'api:inventoryalert-list'
ALERT_DETAIL_URL = 'api:inventoryalert-detail'
ENTRY_LIST_URL = 'api:inventoryentry-list'
ENTRY_DETAIL_URL = 'api:inventoryentry-detail'


@pytest.fixture
def household_setup(space_1, u1_s1, u2_s1):
    """Two households in space 1; u1 belongs to household A, u2 to household B."""
    with scopes_disabled():
        user1 = auth.get_user(u1_s1)
        user2 = auth.get_user(u2_s1)
        household_a = Household.objects.create(name='Household A', space=space_1)
        household_b = Household.objects.create(name='Household B', space=space_1)
        UserSpace.objects.filter(user=user1, space=space_1).update(household=household_a)
        UserSpace.objects.filter(user=user2, space=space_1).update(household=household_b)

        loc_a = InventoryLocation.objects.create(
            name='Pantry A', space=space_1, household=household_a, created_by=user1,
        )
        freezer_a = InventoryLocation.objects.create(
            name='Freezer A', space=space_1, household=household_a, created_by=user1, is_freezer=True,
        )
        loc_b = InventoryLocation.objects.create(
            name='Pantry B', space=space_1, household=household_b, created_by=user2,
        )
        food = Food.objects.create(name='Milk', space=space_1)
    return {
        'household_a': household_a,
        'household_b': household_b,
        'loc_a': loc_a,
        'freezer_a': freezer_a,
        'loc_b': loc_b,
        'food': food,
        'user1': user1,
        'user2': user2,
    }


@pytest.fixture
def gram_kg_units(space_1):
    with scopes_disabled():
        gram = Unit.objects.create(name='gram', base_unit='g', space=space_1)
        kg = Unit.objects.create(name='kg', base_unit='kg', space=space_1)
    return gram, kg


def make_entry(location, food, amount, unit=None, expires=None, created_by=None):
    with scopes_disabled():
        return InventoryEntry.objects.create(
            inventory_location=location,
            food=food,
            amount=amount,
            unit=unit,
            expires=expires,
            space=location.space,
            created_by=created_by or location.created_by,
        )


def make_threshold(location, food, amount, unit, created_by=None):
    with scopes_disabled():
        return InventoryThreshold.objects.create(
            inventory_location=location,
            food=food,
            amount=amount,
            unit=unit,
            space=location.space,
            created_by=created_by or location.created_by,
        )



def eval_threshold(threshold, today=None):
    # direct ORM/helper usage in tests runs outside the request scope middleware
    with scopes_disabled():
        return evaluate_threshold(threshold, today=today)


def alert_count(threshold=None, threshold_id=None, resolved=None):
    with scopes_disabled():
        qs = InventoryAlert.objects.all()
        if threshold is not None:
            qs = qs.filter(threshold=threshold)
        if threshold_id is not None:
            qs = qs.filter(threshold_id=threshold_id)
        if resolved is not None:
            qs = qs.filter(resolved=resolved)
        return qs.count()


def alert_first(threshold=None, threshold_id=None):
    with scopes_disabled():
        qs = InventoryAlert.objects.filter(resolved=False)
        if threshold is not None:
            qs = qs.filter(threshold=threshold)
        if threshold_id is not None:
            qs = qs.filter(threshold_id=threshold_id)
        return qs.first()


def threshold_count(inventory_location):
    with scopes_disabled():
        return InventoryThreshold.objects.filter(inventory_location=inventory_location).count()


# --------------------------------------------------------------------------- #
# available amount: unexpired + convertible only
# --------------------------------------------------------------------------- #

def test_available_amount_sums_unexpired_convertible_entries(household_setup, gram_kg_units):
    gram, kg = gram_kg_units
    food = household_setup['food']
    loc = household_setup['loc_a']
    today = datetime.date(2026, 12, 7)

    make_entry(loc, food, 500, gram)                                   # 0.5 kg
    make_entry(loc, food, 1, kg)                                      # 1.0 kg
    make_entry(loc, food, 250, gram, expires=today)                    # still edible today
    make_entry(loc, food, 1000, gram, expires=today - datetime.timedelta(days=1))  # expired
    make_entry(loc, food, 700, gram, expires=today + datetime.timedelta(days=2))   # future

    threshold = make_threshold(loc, food, 10, kg)
    # 0.5 + 1 + 0.25 + 0.7 = 2.45 kg
    with scopes_disabled():
        assert available_amount(threshold, today=today) == pytest.approx(Decimal('2.45'))


def test_available_amount_freezer_entries_also_expire(household_setup, gram_kg_units):
    """Freezer locations have no special expiry rule: expired stock never counts."""
    gram, kg = gram_kg_units
    food = household_setup['food']
    freezer = household_setup['freezer_a']
    today = datetime.date(2026, 12, 7)

    make_entry(freezer, food, 800, gram)
    make_entry(freezer, food, 200, gram, expires=today - datetime.timedelta(days=1))

    threshold = make_threshold(freezer, food, 1, kg)
    with scopes_disabled():
        assert available_amount(threshold, today=today) == pytest.approx(Decimal('0.8'))


def test_available_amount_ignores_unconvertible_and_unitless_entries(household_setup, gram_kg_units):
    gram, kg = gram_kg_units
    food = household_setup['food']
    loc = household_setup['loc_a']

    with scopes_disabled():
        pieces = Unit.objects.create(name='pieces', space=loc.space)  # no base unit, no conversion
    make_entry(loc, food, 10, pieces)
    make_entry(loc, food, 5, None)  # unitless entries cannot be converted
    make_entry(loc, food, 300, gram)

    threshold = make_threshold(loc, food, 1, kg)
    # only the gram entry counts: 0.3 kg
    with scopes_disabled():
        assert available_amount(threshold) == pytest.approx(Decimal('0.3'))


def test_available_amount_custom_unit_conversion(household_setup, gram_kg_units, space_1, u1_s1):
    gram, kg = gram_kg_units
    food = household_setup['food']
    loc = household_setup['loc_a']

    with scopes_disabled():
        pieces = Unit.objects.create(name='pieces', space=space_1)
        UnitConversion.objects.create(
            base_amount=1, base_unit=pieces, converted_amount=250, converted_unit=gram,
            food=food, space=space_1, created_by=auth.get_user(u1_s1),
        )
    make_entry(loc, food, 2, pieces)  # 2 pieces -> 500 g
    make_entry(loc, food, 500, gram)

    threshold = make_threshold(loc, food, 1, kg)
    with scopes_disabled():
        assert available_amount(threshold) == pytest.approx(Decimal('1.0'))


# --------------------------------------------------------------------------- #
# alert state machine: arm -> fire once -> re-arm only above threshold
# --------------------------------------------------------------------------- #

def test_alert_fires_once_and_rearms_only_above_threshold(household_setup, gram_kg_units):
    gram, kg = gram_kg_units
    food = household_setup['food']
    loc = household_setup['loc_a']
    threshold = make_threshold(loc, food, 1, kg)

    # stock above threshold: no alert
    entry = make_entry(loc, food, 2000, gram)
    assert eval_threshold(threshold) is None
    assert alert_count(threshold=threshold) == 0

    # first time below threshold: one alert
    entry.amount = 500
    entry.save()
    alert = eval_threshold(threshold)
    assert alert is not None and alert.resolved is False
    assert alert.available_amount == pytest.approx(Decimal('0.5'))
    first_alert_id = alert.id

    # repeated evaluations / saves while still low must not spam alerts
    eval_threshold(threshold)
    entry.amount = 400
    entry.save()
    eval_threshold(threshold)
    assert alert_count(threshold=threshold, resolved=False) == 1
    assert alert_count(threshold=threshold) == 1

    # recovering exactly to the threshold does NOT re-arm (must rise above it)
    entry.amount = 1000
    entry.save()
    result = eval_threshold(threshold)
    assert result.resolved is False
    assert alert_count(threshold=threshold, resolved=False) == 1

    # rising above the threshold resolves and re-arms
    entry.amount = 1500
    entry.save()
    result = eval_threshold(threshold)
    assert result.id == first_alert_id
    assert result.resolved is True
    assert result.resolved_at is not None

    # dropping below again fires a new, second alert
    entry.amount = 200
    entry.save()
    new_alert = eval_threshold(threshold)
    assert new_alert.resolved is False
    assert new_alert.id != first_alert_id
    assert alert_count(threshold=threshold) == 2
    assert alert_count(threshold=threshold, resolved=False) == 1


def test_alert_created_when_threshold_installed_on_already_low_stock(household_setup, gram_kg_units):
    gram, kg = gram_kg_units
    food = household_setup['food']
    loc = household_setup['loc_a']
    make_entry(loc, food, 100, gram)

    threshold = make_threshold(loc, food, 1, kg)
    alert = eval_threshold(threshold)
    assert alert is not None and alert.resolved is False


def test_expired_batch_dropping_below_threshold_fires_alert(household_setup, gram_kg_units):
    """Two batches of the same food: when one expires the family gets a low stock alert."""
    gram, kg = gram_kg_units
    food = household_setup['food']
    loc = household_setup['loc_a']
    today = datetime.date(2026, 12, 7)

    fresh = make_entry(loc, food, 400, gram)
    expiring = make_entry(loc, food, 800, gram, expires=today)
    threshold = make_threshold(loc, food, 1, kg)

    # 1.2 kg available, both batches still edible
    assert eval_threshold(threshold, today=today) is None

    # the second batch expires: only 0.4 kg remain -> alert fires
    expiring.expires = today - datetime.timedelta(days=1)
    expiring.save()
    alert = eval_threshold(threshold, today=today)
    assert alert is not None and alert.resolved is False
    assert alert.available_amount == pytest.approx(Decimal('0.4'))

    # restocking above the threshold with a fresh batch re-arms
    fresh.amount = 1400
    fresh.save()
    result = eval_threshold(threshold, today=today)
    assert result.resolved is True


def test_inventory_add_remove_sequence_through_api(household_setup, gram_kg_units, u1_s1):
    gram, kg = gram_kg_units
    food = household_setup['food']
    loc = household_setup['loc_a']

    # threshold of 1 kg, no stock yet -> alert immediately
    r = u1_s1.post(reverse(THRESHOLD_LIST_URL), {
        'inventory_location': {'id': loc.id, 'name': loc.name},
        'food': {'id': food.id, 'name': food.name},
        'unit': {'id': kg.id, 'name': kg.name},
        'amount': '1.000',
    }, content_type='application/json')
    assert r.status_code == 201, r.content
    threshold_id = r.json()['id']
    assert r.json()['is_below_threshold'] is True
    assert alert_count(threshold_id=threshold_id, resolved=False) == 1

    # add 2 kg of stock through the inventory API -> alert resolves
    r = u1_s1.post(reverse(ENTRY_LIST_URL), {
        'inventory_location': {'id': loc.id, 'name': loc.name},
        'food': {'id': food.id, 'name': food.name},
        'unit': {'id': gram.id, 'name': gram.name},
        'amount': '2000',
    }, content_type='application/json')
    assert r.status_code == 201, r.content
    entry_id = r.json()['id']
    assert alert_count(threshold_id=threshold_id, resolved=False) == 0

    # remove stock repeatedly while below threshold: still only the original, now-resolved alert history
    r = u1_s1.patch(reverse(ENTRY_DETAIL_URL, args=[entry_id]), {'amount': '800'}, content_type='application/json')
    assert r.status_code == 200
    assert alert_count(threshold_id=threshold_id, resolved=False) == 1
    second_alert = alert_first(threshold_id=threshold_id)

    # saving the same low amount again must not create another alert
    r = u1_s1.patch(reverse(ENTRY_DETAIL_URL, args=[entry_id]), {'amount': '700'}, content_type='application/json')
    assert r.status_code == 200
    r = u1_s1.patch(reverse(ENTRY_DETAIL_URL, args=[entry_id]), {'note': 'still low'}, content_type='application/json')
    assert r.status_code == 200
    assert alert_count(threshold_id=threshold_id, resolved=False) == 1
    assert alert_first(threshold_id=threshold_id).id == second_alert.id

    # deleting the last entry keeps the single open alert
    r = u1_s1.delete(reverse(ENTRY_DETAIL_URL, args=[entry_id]))
    assert r.status_code == 204
    assert alert_count(threshold_id=threshold_id, resolved=False) == 1


def test_moving_entry_between_locations_evaluates_both_locations(household_setup, gram_kg_units, u1_s1):
    gram, kg = gram_kg_units
    food = household_setup['food']
    loc_a = household_setup['loc_a']
    freezer_a = household_setup['freezer_a']

    threshold_pantry = make_threshold(loc_a, food, 1, kg)
    threshold_freezer = make_threshold(freezer_a, food, 1, kg)

    entry = make_entry(loc_a, food, 500, gram)
    eval_threshold(threshold_pantry)
    eval_threshold(threshold_freezer)
    # pantry low, freezer empty
    assert alert_count(threshold=threshold_pantry, resolved=False) == 1
    assert alert_count(threshold=threshold_freezer, resolved=False) == 1

    # move the entry to the freezer through the API
    r = u1_s1.patch(reverse(ENTRY_DETAIL_URL, args=[entry.id]), {
        'inventory_location': {'id': freezer_a.id, 'name': freezer_a.name},
    }, content_type='application/json')
    assert r.status_code == 200, r.content

    # pantry lost the entry (still low), freezer now has 0.5 kg (still low, single alert each)
    assert alert_count(threshold=threshold_pantry, resolved=False) == 1
    assert alert_count(threshold=threshold_freezer, resolved=False) == 1

    # add enough stock in the freezer through the API, then move it to the pantry
    r = u1_s1.patch(reverse(ENTRY_DETAIL_URL, args=[entry.id]), {'amount': '2000'}, content_type='application/json')
    assert r.status_code == 200
    assert alert_count(threshold=threshold_freezer, resolved=False) == 0

    r = u1_s1.patch(reverse(ENTRY_DETAIL_URL, args=[entry.id]), {
        'inventory_location': {'id': loc_a.id, 'name': loc_a.name},
    }, content_type='application/json')
    assert r.status_code == 200
    # pantry received the 2 kg and recovers, freezer is empty again and re-alerts
    assert alert_count(threshold=threshold_pantry, resolved=False) == 0
    assert alert_count(threshold=threshold_freezer, resolved=False) == 1


# --------------------------------------------------------------------------- #
# API permissions, household and space isolation
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize('arg', [
    ['a_u', 403],
    ['g1_s1', 403],
    ['u1_s1', 200],
    ['a1_s1', 200],
])
def test_threshold_list_permission(arg, request, household_setup):
    c = request.getfixturevalue(arg[0])
    assert c.get(reverse(THRESHOLD_LIST_URL)).status_code == arg[1]


def test_threshold_only_visible_for_own_household(household_setup, gram_kg_units, u1_s1, u2_s1):
    gram, kg = gram_kg_units
    food = household_setup['food']
    make_threshold(household_setup['loc_a'], food, 1, kg)
    make_threshold(household_setup['loc_b'], food, 1, kg)

    r = u1_s1.get(reverse(THRESHOLD_LIST_URL))
    assert r.status_code == 200
    data = r.json()
    assert data['count'] == 1
    assert data['results'][0]['inventory_location']['id'] == household_setup['loc_a'].id

    # user 2 sees only their own household's threshold
    r = u2_s1.get(reverse(THRESHOLD_LIST_URL))
    assert r.json()['count'] == 1
    assert r.json()['results'][0]['inventory_location']['id'] == household_setup['loc_b'].id


def test_threshold_cannot_target_foreign_household_location(household_setup, gram_kg_units, u1_s1):
    gram, kg = gram_kg_units
    food = household_setup['food']
    r = u1_s1.post(reverse(THRESHOLD_LIST_URL), {
        'inventory_location': {'id': household_setup['loc_b'].id, 'name': 'Pantry B'},
        'food': {'id': food.id, 'name': food.name},
        'unit': {'id': kg.id, 'name': kg.name},
        'amount': '1',
    }, content_type='application/json')
    assert r.status_code == 400
    assert threshold_count(household_setup['loc_b']) == 0


def test_user_without_household_cannot_configure_threshold(space_1, u1_s1, gram_kg_units):
    gram, kg = gram_kg_units
    with scopes_disabled():
        household = Household.objects.create(name='Lonely Household', space=space_1)
        loc = InventoryLocation.objects.create(
            name='Pantry', space=space_1, household=household, created_by=auth.get_user(u1_s1),
        )
        food = Food.objects.create(name='Butter', space=space_1)
        # u1_s1 has no household assigned
        assert UserSpace.objects.get(user=auth.get_user(u1_s1), space=space_1).household_id is None

    r = u1_s1.post(reverse(THRESHOLD_LIST_URL), {
        'inventory_location': {'id': loc.id, 'name': loc.name},
        'food': {'id': food.id, 'name': food.name},
        'unit': {'id': kg.id, 'name': kg.name},
        'amount': '1',
    }, content_type='application/json')
    assert r.status_code == 400


def test_foreign_household_receives_no_alert(household_setup, gram_kg_units, u1_s1, u2_s1):
    gram, kg = gram_kg_units
    food = household_setup['food']
    # low stock in household A creates an alert scoped to household A
    threshold = make_threshold(household_setup['loc_a'], food, 1, kg)
    make_entry(household_setup['loc_a'], food, 100, gram)
    eval_threshold(threshold)

    alerts_a = u1_s1.get(reverse(ALERT_LIST_URL)).json()
    assert alerts_a['count'] == 1

    # household B must not receive household A's alert, even inside the same space
    alerts_b = u2_s1.get(reverse(ALERT_LIST_URL)).json()
    assert alerts_b['count'] == 0

    # open=0 returns all alerts (open and resolved) of the own household, nothing for the other household
    r = u1_s1.get(reverse(ALERT_LIST_URL), {'open': '0'})
    assert r.json()['count'] == 1
    assert u2_s1.get(reverse(ALERT_LIST_URL), {'open': '0'}).json()['count'] == 0

    # restock above the threshold: the alert resolves and moves into household A's history only
    make_entry(household_setup['loc_a'], food, 2000, gram)
    eval_threshold(threshold)
    assert u1_s1.get(reverse(ALERT_LIST_URL)).json()['count'] == 0
    assert u1_s1.get(reverse(ALERT_LIST_URL), {'open': '0'}).json()['count'] == 1
    assert u2_s1.get(reverse(ALERT_LIST_URL), {'open': '0'}).json()['count'] == 0
    assert u2_s1.get(reverse(ALERT_LIST_URL)).json()['count'] == 0


def test_other_space_does_not_see_or_affect_alerts(household_setup, gram_kg_units, space_2, u1_s1, u1_s2):
    gram, kg = gram_kg_units
    food_s1 = household_setup['food']
    threshold = make_threshold(household_setup['loc_a'], food_s1, 1, kg)
    make_entry(household_setup['loc_a'], food_s1, 100, gram)
    eval_threshold(threshold)

    # the same user in another space sees nothing
    assert u1_s2.get(reverse(ALERT_LIST_URL)).json()['count'] == 0
    assert u1_s2.get(reverse(THRESHOLD_LIST_URL)).json()['count'] == 0

    # cross-space detail access returns 404
    r = u1_s2.get(reverse(THRESHOLD_DETAIL_URL, args=[threshold.id]))
    assert r.status_code == 404
    r = u1_s2.get(reverse(ALERT_LIST_URL), {'open': '0'})
    assert r.json()['count'] == 0


def test_threshold_delete_resolves_open_alert(household_setup, gram_kg_units, u1_s1):
    gram, kg = gram_kg_units
    food = household_setup['food']
    threshold = make_threshold(household_setup['loc_a'], food, 1, kg)
    make_entry(household_setup['loc_a'], food, 100, gram)
    eval_threshold(threshold)
    assert alert_count(threshold=threshold, resolved=False) == 1

    r = u1_s1.delete(reverse(THRESHOLD_DETAIL_URL, args=[threshold.id]))
    assert r.status_code == 204
    # no dangling open alerts and no open alerts shown anymore
    assert alert_count(threshold=threshold, resolved=False) == 0
    assert u1_s1.get(reverse(ALERT_LIST_URL)).json()['count'] == 0


def test_duplicate_threshold_same_location_food_rejected(household_setup, gram_kg_units, u1_s1):
    gram, kg = gram_kg_units
    food = household_setup['food']
    loc = household_setup['loc_a']
    r1 = u1_s1.post(reverse(THRESHOLD_LIST_URL), {
        'inventory_location': {'id': loc.id, 'name': loc.name},
        'food': {'id': food.id, 'name': food.name},
        'unit': {'id': kg.id, 'name': kg.name},
        'amount': '1',
    }, content_type='application/json')
    assert r1.status_code == 201
    r2 = u1_s1.post(reverse(THRESHOLD_LIST_URL), {
        'inventory_location': {'id': loc.id, 'name': loc.name},
        'food': {'id': food.id, 'name': food.name},
        'unit': {'id': gram.id, 'name': gram.name},
        'amount': '500',
    }, content_type='application/json')
    assert r2.status_code == 400


def test_update_threshold_amount_re_evaluates(household_setup, gram_kg_units, u1_s1):
    gram, kg = gram_kg_units
    food = household_setup['food']
    loc = household_setup['loc_a']
    make_entry(loc, food, 500, gram)

    r = u1_s1.post(reverse(THRESHOLD_LIST_URL), {
        'inventory_location': {'id': loc.id, 'name': loc.name},
        'food': {'id': food.id, 'name': food.name},
        'unit': {'id': kg.id, 'name': kg.name},
        'amount': '1',
    }, content_type='application/json')
    assert r.status_code == 201
    threshold_id = r.json()['id']
    assert alert_count(threshold_id=threshold_id, resolved=False) == 1

    # lower the threshold below the available 0.5 kg -> the open alert resolves
    r = u1_s1.patch(reverse(THRESHOLD_DETAIL_URL, args=[threshold_id]), {'amount': '0.2'},
                    content_type='application/json')
    assert r.status_code == 200
    assert Decimal(str(r.json()['amount'])) == Decimal('0.2')
    assert alert_count(threshold_id=threshold_id, resolved=False) == 0

    # patching the same threshold without changing its identity must not be treated as a duplicate
    r = u1_s1.patch(reverse(THRESHOLD_DETAIL_URL, args=[threshold_id]), {'amount': '0.3'},
                    content_type='application/json')
    assert r.status_code == 200


def test_cross_space_location_id_is_rejected(household_setup, gram_kg_units, space_2, u1_s1):
    gram, kg = gram_kg_units
    food = household_setup['food']
    with scopes_disabled():
        foreign_loc = InventoryLocation.objects.create(
            name='Foreign Pantry', space=space_2,
            household=Household.objects.create(name='Foreign HH', space=space_2),
            created_by=household_setup['user1'],
        )

    r = u1_s1.post(reverse(THRESHOLD_LIST_URL), {
        'inventory_location': {'id': foreign_loc.id, 'name': foreign_loc.name},
        'food': {'id': food.id, 'name': food.name},
        'unit': {'id': kg.id, 'name': kg.name},
        'amount': '1',
    }, content_type='application/json')
    assert r.status_code == 400
    assert r.json()['inventory_location'][0] == 'Inventory location not found in this space.'


def test_alert_endpoint_read_only(household_setup, gram_kg_units, u1_s1):
    assert u1_s1.post(reverse(ALERT_LIST_URL), {}, content_type='application/json').status_code == 405
