"""Acceptance tests for attributing CookLog ratings/remarks to a MealPlan.

Scenario from the task: two household members share one meal plan; each leaves
their own cooking record; the same member's retries never produce a second
record; the plan exposes the visible aggregate. True multi-threaded contention
is covered by scripts/verify_mealplan_cooklog.py.
"""

import pytest
from django.contrib import auth
from django.urls import reverse
from django.utils import timezone
from django_scopes import scopes_disabled

from cookbook.models import CookLog, Household, MealPlan, MealType, UserSpace

COOKLOG_LIST = 'api:cooklog-list'
MEALPLAN_DETAIL = 'api:mealplan-detail'
MEALPLAN_COOKLOG = 'api:mealplan-cook-log'
MEALPLAN_COOKLOG_ALIAS = 'api:mealplan-cooklog'


@pytest.fixture()
def household_two(space_1, u1_s1, u2_s1):
    """Put the two same-space users into one household (family members)."""
    user1 = auth.get_user(u1_s1)
    user2 = auth.get_user(u2_s1)
    with scopes_disabled():
        household = Household.objects.create(name='family', space=space_1)
        UserSpace.objects.filter(user__in=[user1, user2], space=space_1).update(household=household)
    return household


@pytest.fixture()
def meal_type(space_1, u1_s1):
    return MealType.objects.get_or_create(
        name='dinner', space=space_1, created_by=auth.get_user(u1_s1))[0]


@pytest.fixture()
def meal_plan(space_1, u1_s1, recipe_1_s1, meal_type):
    now = timezone.now()
    with scopes_disabled():
        return MealPlan.objects.create(
            recipe=recipe_1_s1,
            space=space_1,
            meal_type=meal_type,
            from_date=now,
            to_date=now,
            created_by=auth.get_user(u1_s1),
            title='family dinner',
        )


def _post_cook(client, payload):
    return client.post(reverse(COOKLOG_LIST), payload, content_type='application/json')


def _linked_count(meal_plan, user=None):
    with scopes_disabled():
        qs = CookLog.objects.filter(meal_plan=meal_plan)
        if user is not None:
            qs = qs.filter(created_by=user)
        return qs.count()


def _plan_log_count(meal_plan_id):
    with scopes_disabled():
        return CookLog.objects.filter(meal_plan_id=meal_plan_id).count()


# ---------------------------------------------------------------------------
# Core scenario: two members, one plan, one record each; retries converge
# ---------------------------------------------------------------------------

def test_two_members_each_keep_their_own_record(u1_s1, u2_s1, meal_plan, household_two):
    user1 = auth.get_user(u1_s1)
    user2 = auth.get_user(u2_s1)

    r1 = _post_cook(u1_s1, {'meal_plan': meal_plan.id, 'rating': 5, 'comment': 'delicious'})
    assert r1.status_code in (200, 201), r1.content
    body1 = r1.json()
    assert body1['meal_plan'] == meal_plan.id
    assert body1['mealplan'] == meal_plan.id
    assert body1['recipe'] == meal_plan.recipe_id
    log1_id = body1['id']
    assert _linked_count(meal_plan, user1) == 1

    # Sequential retry by the same member with updated remark -> same record.
    r1_retry = _post_cook(u1_s1, {'meal_plan': meal_plan.id, 'rating': 5, 'comment': 'still great'})
    assert r1_retry.status_code in (200, 201), r1_retry.content
    assert r1_retry.json()['id'] == log1_id
    assert _linked_count(meal_plan, user1) == 1

    # The second household member leaves their own independent record.
    r2 = _post_cook(u2_s1, {'meal_plan': meal_plan.id, 'rating': 4, 'comment': 'good'})
    assert r2.status_code in (200, 201), r2.content
    body2 = r2.json()
    assert body2['id'] != log1_id
    assert _linked_count(meal_plan, user2) == 1

    # Exactly two linked records for the one meal plan.
    assert _linked_count(meal_plan) == 2
    with scopes_disabled():
        rows = list(CookLog.objects.filter(meal_plan=meal_plan).order_by('pk'))
        assert {r.created_by_id for r in rows} == {user1.id, user2.id}
        assert {r.rating for r in rows} == {5, 4}
        assert {r.comment for r in rows} == {'still great', 'good'}
        # The CookLog snapshots the recipe scheduled on the plan.
        assert all(r.recipe_id == meal_plan.recipe_id for r in rows)


def test_meal_plan_detail_exposes_visible_aggregate(u1_s1, u2_s1, meal_plan, household_two):
    _post_cook(u1_s1, {'meal_plan': meal_plan.id, 'rating': 5, 'comment': 'five stars'})
    _post_cook(u2_s1, {'meal_plan': meal_plan.id, 'rating': 4, 'comment': 'four stars'})

    for client in (u1_s1, u2_s1):
        r = client.get(reverse(MEALPLAN_DETAIL, args={meal_plan.id}))
        assert r.status_code == 200, r.content
        data = r.json()
        assert data['cook_log_count'] == 2
        assert data['cook_rating_count'] == 2
        assert data['cook_rating_average'] == 4.5
        assert data['average_rating'] == 4.5
        assert data['cook_summary']['cook_log_count'] == 2
        assert data['cook_summary']['cook_rating_average'] == 4.5
        assert len(data['cook_logs']) == 2
        ratings = sorted(log['rating'] for log in data['cook_logs'])
        assert ratings == [4, 5]
        comments = {log['comment'] for log in data['cook_logs']}
        assert comments == {'five stars', 'four stars'}

    # Each member sees their own record pointer.
    d1 = u1_s1.get(reverse(MEALPLAN_DETAIL, args={meal_plan.id})).json()
    d2 = u2_s1.get(reverse(MEALPLAN_DETAIL, args={meal_plan.id})).json()
    assert d1['my_cook_log']['rating'] == 5
    assert d2['my_cook_log']['rating'] == 4
    assert d1['my_cook_rating'] == 5
    assert d2['my_cook_rating'] == 4


def test_cook_log_list_filters_by_meal_plan(u1_s1, u2_s1, meal_plan, household_two, recipe_1_s1):
    _post_cook(u1_s1, {'meal_plan': meal_plan.id, 'rating': 5})
    _post_cook(u2_s1, {'meal_plan': meal_plan.id, 'rating': 3})
    # A standalone cook log on the same recipe must not be counted as plan log.
    _post_cook(u1_s1, {'recipe': recipe_1_s1.id, 'rating': 2})

    r = u1_s1.get(f'{reverse(COOKLOG_LIST)}?meal_plan={meal_plan.id}')
    assert r.status_code == 200
    payload = r.json()
    assert payload['count'] == 2
    assert {row['meal_plan'] for row in payload['results']} == {meal_plan.id}

    # Historical spelling of the filter works too.
    r_alias = u1_s1.get(f'{reverse(COOKLOG_LIST)}?mealplan={meal_plan.id}')
    assert r_alias.json()['count'] == 2


def test_meal_plan_scoped_action_creates_record(u1_s1, meal_plan, household_two):
    url = reverse(MEALPLAN_COOKLOG, args={meal_plan.id})
    r = u1_s1.post(url, {'rating': 5, 'comment': 'via plan action'}, content_type='application/json')
    assert r.status_code in (200, 201), r.content
    assert r.json()['meal_plan'] == meal_plan.id

    # Retry through the alias route yields the same single record.
    r2 = u1_s1.post(reverse(MEALPLAN_COOKLOG_ALIAS, args={meal_plan.id}),
                    {'rating': 4, 'comment': 'updated via alias'}, content_type='application/json')
    assert r2.status_code in (200, 201), r2.content
    assert r2.json()['id'] == r.json()['id']
    assert _linked_count(meal_plan, auth.get_user(u1_s1)) == 1


# ---------------------------------------------------------------------------
# Visibility / security boundaries
# ---------------------------------------------------------------------------

def test_non_household_same_space_member_cannot_attach_or_see(u1_s1, u2_s1, meal_plan):
    # No household link: u2 is a same-space stranger to u1's meal plan.
    r = _post_cook(u2_s1, {'meal_plan': meal_plan.id, 'rating': 5})
    assert r.status_code == 400, r.content
    assert _linked_count(meal_plan, auth.get_user(u2_s1)) == 0

    r_detail = u2_s1.get(reverse(MEALPLAN_DETAIL, args={meal_plan.id}))
    assert r_detail.status_code == 404

    r_action = u2_s1.post(
        reverse(MEALPLAN_COOKLOG, args={meal_plan.id}),
        {'rating': 5}, content_type='application/json',
    )
    assert r_action.status_code == 404
    assert _linked_count(meal_plan) == 0


def test_cross_space_plan_cannot_be_linked(u1_s1, u1_s2, meal_plan):
    # meal_plan lives in space_1; u1_s2 belongs to space_2.
    r = _post_cook(u1_s2, {'meal_plan': meal_plan.id, 'rating': 5})
    assert r.status_code == 400, r.content
    assert _linked_count(meal_plan) == 0

    assert u1_s2.get(reverse(MEALPLAN_DETAIL, args={meal_plan.id})).status_code == 404
    assert u1_s2.post(reverse(MEALPLAN_COOKLOG, args={meal_plan.id}),
                      {'rating': 5}, content_type='application/json').status_code == 404

    # The cross-space cook-log listing never exposes the space-1 records.
    assert u1_s2.get(f'{reverse(COOKLOG_LIST)}?meal_plan={meal_plan.id}').json()['count'] == 0


def test_anonymous_cannot_create(a_u, meal_plan):
    r = a_u.post(reverse(COOKLOG_LIST), {'meal_plan': meal_plan.id, 'rating': 5},
                 content_type='application/json')
    assert r.status_code == 403
    assert _linked_count(meal_plan) == 0


# ---------------------------------------------------------------------------
# Edge rules: recipe replacement and plan deletion
# ---------------------------------------------------------------------------

def test_recipe_replacement_keeps_historical_snapshot(u1_s1, meal_plan, recipe_2_s1, household_two):
    r = _post_cook(u1_s1, {'meal_plan': meal_plan.id, 'rating': 5, 'comment': 'cooked original'})
    assert r.status_code in (200, 201), r.content
    log_id = r.json()['id']
    original_recipe_id = meal_plan.recipe_id

    # The meal plan is switched to a different recipe after the cooking happened.
    patch = u1_s1.patch(
        reverse(MEALPLAN_DETAIL, args={meal_plan.id}),
        {'recipe': {'id': recipe_2_s1.id, 'name': recipe_2_s1.name, 'keywords': []}},
        content_type='application/json',
    )
    assert patch.status_code == 200, patch.content

    with scopes_disabled():
        meal_plan.refresh_from_db()
        cook_log = CookLog.objects.get(pk=log_id)
    assert meal_plan.recipe_id == recipe_2_s1.id
    # The record keeps the recipe that was actually cooked and the plan link.
    assert cook_log.recipe_id == original_recipe_id
    assert cook_log.meal_plan_id == meal_plan.id
    # Aggregate attribution is unaffected by the plan's recipe swap.
    data = u1_s1.get(reverse(MEALPLAN_DETAIL, args={meal_plan.id})).json()
    assert data['cook_log_count'] == 1
    assert data['cook_rating_average'] == 5.0


def test_deleting_meal_plan_removes_attributed_records(u1_s1, u2_s1, meal_plan, household_two):
    r1 = _post_cook(u1_s1, {'meal_plan': meal_plan.id, 'rating': 5})
    r2 = _post_cook(u2_s1, {'meal_plan': meal_plan.id, 'rating': 3})
    assert r1.status_code in (200, 201) and r2.status_code in (200, 201)
    log_ids = [r1.json()['id'], r2.json()['id']]
    assert _linked_count(meal_plan) == 2

    deleted = u1_s1.delete(reverse(MEALPLAN_DETAIL, args={meal_plan.id}))
    assert deleted.status_code == 204
    with scopes_disabled():
        assert MealPlan.objects.filter(pk=meal_plan.id).count() == 0
        # CASCADE rule: the attributed completion records die with the plan.
        assert CookLog.objects.filter(meal_plan_id=meal_plan.id).count() == 0
        assert CookLog.objects.filter(pk__in=log_ids).count() == 0


def test_invalid_rating_rejected(u1_s1, meal_plan, household_two):
    r = _post_cook(u1_s1, {'meal_plan': meal_plan.id, 'rating': 99})
    assert r.status_code == 400
    assert _linked_count(meal_plan) == 0


# ---------------------------------------------------------------------------
# Retry storm: many repeated submissions by the same member -> exactly one row.
# (True multi-threaded HTTP contention is exercised by
# scripts/verify_mealplan_cooklog.py against a file-backed SQLite database.)
# ---------------------------------------------------------------------------

def test_repeated_retries_never_duplicate(u1_s1, u2_s1, meal_plan, household_two):
    user1 = auth.get_user(u1_s1)
    first_id = None
    for i in range(10):
        r = _post_cook(u1_s1, {'meal_plan': meal_plan.id, 'rating': 5,
                               'comment': f'retry {i}'})
        assert r.status_code in (200, 201), r.content
        if first_id is None:
            first_id = r.json()['id']
        assert r.json()['id'] == first_id

    assert _linked_count(meal_plan, user1) == 1
    # The final payload won (last-write on the same record).
    with scopes_disabled():
        assert CookLog.objects.get(pk=first_id).comment == 'retry 9'

    # The other member is unaffected and keeps their own record.
    r2 = _post_cook(u2_s1, {'meal_plan': meal_plan.id, 'rating': 4, 'comment': 'member two'})
    assert r2.status_code in (200, 201), r2.content
    assert _linked_count(meal_plan) == 2
    assert _linked_count(meal_plan, auth.get_user(u2_s1)) == 1
