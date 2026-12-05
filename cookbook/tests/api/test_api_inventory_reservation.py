"""API tests for meal-plan inventory reservation endpoints.

Covers POST /api/inventory-reservation/preview|confirm and
POST /api/inventory-reservation/{pk}/release/, plus list filtering and the
space/group permission boundaries (anonymous, guest, other-space user).
The household isolation scenario is exercised end-to-end through HTTP: an
earlier-expiry batch in another household must never be allocated.
"""

import json
from decimal import Decimal

import pytest
from django.urls import reverse
from django_scopes import scopes_disabled

from cookbook.models import InventoryEntry, InventoryReservation, InventoryReservationAllocation, ShoppingListEntry
from cookbook.tests.other.test_inventory_reservation import build_scenario

PREVIEW_URL = 'api:inventoryreservation-preview'
CONFIRM_URL = 'api:inventoryreservation-confirm'
LIST_URL = 'api:inventoryreservation-list'
DETAIL_URL = 'api:inventoryreservation-detail'
RELEASE_URL = 'api:inventoryreservation-release'


@pytest.fixture(autouse=True)
def _disable_scopes_for_test_body():
    with scopes_disabled():
        yield


def post_json(client, url, payload):
    return client.post(url, json.dumps(payload), content_type='application/json')


def test_preview_api_returns_fefo_allocation_and_respects_household(space_1, u1_s1):
    s = build_scenario(space_1, u1_s1)
    mp = s.make_meal_plan(servings='1')

    response = post_json(u1_s1, reverse(PREVIEW_URL), {'meal_plan': mp.id})
    assert response.status_code == 200, response.content
    data = response.json()
    assert data['meal_plan_id'] == mp.id
    assert Decimal(data['servings']) == Decimal('1')

    lines = data['lines']
    assert len(lines) == 1
    line = lines[0]
    assert line['required_amount'].startswith('2')
    assert line['gap_amount'] == '0'
    allocations = line['allocations']
    assert [a['entry_id'] for a in allocations] == [s.early.id, s.late.id]
    # The other-household batch (earlier expiry) is never exposed.
    assert {a['location_id'] for a in allocations} == {s.location_a.id}
    assert s.location_b is not None
    assert all(a['location_id'] != s.location_b.id for a in allocations)

    # Preview is read-only.
    assert InventoryReservation.objects.count() == 0
    assert InventoryEntry.objects.get(pk=s.other_hh.id).amount == Decimal('1000')


def test_confirm_api_atomic_creates_reservation_and_gap(space_1, u1_s1):
    # Only 1000 g in household A (500 early + 500 late); demand is 2000 g.
    # Household B also holds 1000 g with the earliest expiry but is forbidden.
    s = build_scenario(space_1, u1_s1, early_amount='500', late_amount='500')
    mp = s.make_meal_plan(servings='1')

    response = post_json(u1_s1, reverse(CONFIRM_URL), {
        'meal_plan': mp.id,
        'shopping_list': s.shopping_list.id,
    })
    assert response.status_code == 201, response.content
    body = response.json()
    assert body['already_confirmed'] is False
    reservation = body['reservation']
    assert reservation['meal_plan'] == mp.id
    assert reservation['status'] == 'active'
    assert reservation['shopping_list'] == s.shopping_list.id
    assert len(reservation['allocations']) == 2
    assert len(reservation['gaps']) == 1
    gap = reservation['gaps'][0]
    assert Decimal(gap['amount']) == Decimal('1')
    assert gap['unit'] == s.unit_kg.id

    # Stock of the accessible batches is deducted; forbidden batch untouched.
    assert InventoryEntry.objects.get(pk=s.early.id).amount == 0
    assert InventoryEntry.objects.get(pk=s.late.id).amount == 0
    assert InventoryEntry.objects.get(pk=s.other_hh.id).amount == 1000

    # The gap is a persisted ShoppingListEntry linked to the reservation/list.
    gap_entry = ShoppingListEntry.objects.get(pk=gap['id'])
    assert gap_entry.reservation_id == reservation['id']
    assert list(gap_entry.shopping_lists.values_list('id', flat=True)) == [s.shopping_list.id]
    assert InventoryReservation.objects.filter(meal_plan=mp, status='active').count() == 1


def test_confirm_api_repeat_is_idempotent(space_1, u1_s1):
    s = build_scenario(space_1, u1_s1)
    mp = s.make_meal_plan(servings='1')
    payload = {'meal_plan': mp.id, 'shopping_list': s.shopping_list.id}

    first = post_json(u1_s1, reverse(CONFIRM_URL), payload)
    assert first.status_code == 201, first.content
    first_id = first.json()['reservation']['id']

    second = post_json(u1_s1, reverse(CONFIRM_URL), payload)
    assert second.status_code == 200, second.content
    body = second.json()
    assert body['already_confirmed'] is True
    assert body['reservation']['id'] == first_id

    assert InventoryReservation.objects.filter(meal_plan=mp).count() == 1
    # The single confirmed plan has the two FEFO allocations (early 1200 + late 800).
    assert InventoryReservationAllocation.objects.count() == 2
    # Re-confirmation changed nothing: early batch exhausted, late has 1200 left,
    # and no shopping gap was created for this fully-covered plan.
    assert InventoryEntry.objects.get(pk=s.early.id).amount == 0
    assert InventoryEntry.objects.get(pk=s.late.id).amount == 1200
    assert ShoppingListEntry.objects.filter(reservation__isnull=False).count() == 0


def test_release_api_returns_stock_and_removes_gap(space_1, u1_s1):
    s = build_scenario(space_1, u1_s1, early_amount='500', late_amount='500')
    mp = s.make_meal_plan(servings='1')
    confirm = post_json(u1_s1, reverse(CONFIRM_URL), {
        'meal_plan': mp.id, 'shopping_list': s.shopping_list.id})
    assert confirm.status_code == 201, confirm.content
    reservation_id = confirm.json()['reservation']['id']
    assert ShoppingListEntry.objects.filter(reservation_id=reservation_id).count() == 1

    release = u1_s1.post(reverse(RELEASE_URL, args=[reservation_id]), content_type='application/json')
    assert release.status_code == 200, release.content
    body = release.json()
    assert body['released'] is True
    assert body['released_allocations'] == 2
    assert body['deleted_gap_entries'] == 1
    assert body['reservation']['status'] == 'released'

    assert InventoryEntry.objects.get(pk=s.early.id).amount == 500
    assert InventoryEntry.objects.get(pk=s.late.id).amount == 500
    assert ShoppingListEntry.objects.filter(reservation_id=reservation_id).count() == 0

    detail = u1_s1.get(reverse(DETAIL_URL, args=[reservation_id]))
    assert detail.status_code == 200
    assert detail.json()['status'] == 'released'


def test_list_api_filters_by_meal_plan(space_1, u1_s1):
    s = build_scenario(space_1, u1_s1)
    mp1 = s.make_meal_plan(servings='1', title='list-me-1')
    mp2 = s.make_meal_plan(servings='1', title='list-me-2')
    post_json(u1_s1, reverse(CONFIRM_URL), {'meal_plan': mp1.id})

    response = u1_s1.get(f"{reverse(LIST_URL)}?meal_plan={mp1.id}")
    assert response.status_code == 200, response.content
    data = response.json()
    assert data['count'] == 1
    assert data['results'][0]['meal_plan'] == mp1.id

    # The second meal plan has no reservation yet -> filtered list is empty.
    response_mp2 = u1_s1.get(f"{reverse(LIST_URL)}?meal_plan={mp2.id}")
    assert response_mp2.status_code == 200
    assert response_mp2.json()['count'] == 0

    response_all = u1_s1.get(reverse(LIST_URL))
    assert response_all.status_code == 200
    assert response_all.json()['count'] == 1  # only mp1 confirmed


def test_preview_api_validation_error(space_1, u1_s1):
    response = post_json(u1_s1, reverse(PREVIEW_URL), {})
    assert response.status_code == 400


@pytest.mark.parametrize('client_fixture,expected', [
    ('a_u', 403),       # anonymous
    ('g1_s1', 403),     # guest group cannot use reservation actions
])
def test_reservation_api_permissions(client_fixture, expected, request, space_1, u1_s1):
    client = request.getfixturevalue(client_fixture)
    s = build_scenario(space_1, u1_s1)
    mp = s.make_meal_plan(servings='1')

    preview = post_json(client, reverse(PREVIEW_URL), {'meal_plan': mp.id})
    assert preview.status_code == expected
    confirm = post_json(client, reverse(CONFIRM_URL), {'meal_plan': mp.id})
    assert confirm.status_code == expected


def test_other_space_user_gets_404(space_1, u1_s1, u1_s2):
    s = build_scenario(space_1, u1_s1)
    mp = s.make_meal_plan(servings='1')

    response = post_json(u1_s2, reverse(PREVIEW_URL), {'meal_plan': mp.id})
    assert response.status_code == 404
    response = post_json(u1_s2, reverse(CONFIRM_URL), {'meal_plan': mp.id})
    assert response.status_code == 404


def test_release_unknown_reservation_404(space_1, u1_s1):
    response = u1_s1.post(reverse(RELEASE_URL, args=[999999]), content_type='application/json')
    assert response.status_code == 404
