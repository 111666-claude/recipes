"""End-to-end API tests for space-scoped search synonyms.

Verifies the acceptance criteria through the real DRF stack (middleware space
resolution + permissions + RecipeViewSet pagination):

* space admins maintain the library; regular users/guests can read but not write;
* duplicate alias and synonym cycle / self-loop are rejected with 400 + code;
* two spaces may keep the same alias text ("鸡心豆") pointing at their own
  canonical word and search never crosses space boundaries;
* multi-page fixed recipe sets are returned with stable, duplicate-free pages.

The hit/pagination scenarios use icontains preferences and therefore run on
both SQLite and PostgreSQL.
"""
import json

import pytest
from django.contrib import auth
from django.core.cache import cache
from django.urls import reverse
from django.db.models.functions import Lower
from django_scopes import scopes_disabled

from cookbook.helper.synonym_service import create_synonym
from cookbook.models import Food, Ingredient, Recipe, SearchFields, Step, Unit

LIST_URL = 'api:search-synonym-list'
DETAIL_URL = 'api:search-synonym-detail'
RECIPE_LIST_URL = 'api:recipe-list'


def _json(response):
    return json.loads(response.content)


def _set_text_prefs(client, *, icontains_all=True):
    """Give the client's user deterministic text-search preferences."""
    user = auth.get_user(client)
    pref = user.searchpreference
    all_fields = list(SearchFields.objects.all())
    pref.icontains.clear()
    pref.istartswith.clear()
    pref.fulltext.clear()
    pref.trigram.clear()
    pref.unaccent.clear()
    if icontains_all:
        pref.icontains.set(all_fields)
    pref.save()
    cache.clear()
    return user


def _make_food(name, space):
    # Food/Keyword are treebeard MP nodes; the project TreeManager.create
    # performs a global name lookup, so create same-named nodes per space via
    # add_root directly.
    with scopes_disabled():
        return Food.add_root(name=name, space=space)


def _make_recipe_with_food(name, space, user, food):
    with scopes_disabled():
        recipe = Recipe.objects.create(name=name, internal=False, created_by=user, space=space)
        step = Step.objects.create(name=f'step-{name}', instruction='cook', space=space)
        recipe.steps.add(step)
        unit = Unit.objects.create(name=f'unit-{name}', space=space)
        ingredient = Ingredient.objects.create(amount=1, food=food, unit=unit, note='', space=space)
        step.ingredients.add(ingredient)
        return recipe


# --------------------------------------------------------------------------- #
# Permission matrix for the synonym library endpoint
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize('arg', [
    ['a_u', 403],      # anonymous -> middleware/permission denies
    ['g1_s1', 200],    # guest of the space may read the library
    ['u1_s1', 200],    # regular member may read
    ['a1_s1', 200],    # space admin may read
])
def test_synonym_list_permission(arg, request):
    client = request.getfixturevalue(arg[0])
    response = client.get(reverse(LIST_URL))
    assert response.status_code == arg[1]


def test_regular_user_cannot_create_synonym(u1_s1, space_1):
    food = _make_food('权限规范词', space_1)
    _set_text_prefs(u1_s1)
    response = u1_s1.post(
        reverse(LIST_URL),
        data=json.dumps({'synonym_type': 'food', 'alias': '无权别名', 'canonical': food.id}),
        content_type='application/json',
    )
    assert response.status_code == 403
    # Nothing was created.
    from cookbook.models import SearchSynonym
    with scopes_disabled():
        assert SearchSynonym.objects.filter(alias='无权别名').count() == 0


def test_admin_can_create_and_read_synonym(a1_s1, space_1):
    food = _make_food('鹰嘴豆', space_1)
    response = a1_s1.post(
        reverse(LIST_URL),
        data=json.dumps({'synonym_type': 'food', 'alias': '鸡心豆', 'canonical': food.id}),
        content_type='application/json',
    )
    assert response.status_code == 201, response.content
    body = _json(response)
    assert body['alias'] == '鸡心豆'
    assert body['synonym_type'] == 'food'
    assert body['canonical_name'] == '鹰嘴豆'
    assert body['space'] == space_1.id
    assert body['canonical_id'] == food.id

    listing = _json(a1_s1.get(reverse(LIST_URL)))
    assert listing['count'] == 1
    assert listing['results'][0]['id'] == body['id']


# --------------------------------------------------------------------------- #
# Validation: duplicate names, cycles, self loops, cross-space targets
# --------------------------------------------------------------------------- #


def _create_synonym_api(client, alias, canonical_id, synonym_type='food'):
    return client.post(
        reverse(LIST_URL),
        data=json.dumps({'synonym_type': synonym_type, 'alias': alias, 'canonical': canonical_id}),
        content_type='application/json',
    )


def test_duplicate_alias_conflict_rejected(a1_s1, space_1):
    food_a = _make_food('冲突规范甲', space_1)
    food_b = _make_food('冲突规范乙', space_1)
    assert _create_synonym_api(a1_s1, '重复别名', food_a.id).status_code == 201

    response = _create_synonym_api(a1_s1, '重复别名', food_b.id)
    assert response.status_code == 400
    body = _json(response)
    assert body['code'] == 'synonym_duplicate_alias'
    assert 'already exists' in body['detail']


def test_self_loop_rejected(a1_s1, space_1):
    food = _make_food('自环词', space_1)
    response = _create_synonym_api(a1_s1, '自环词', food.id)
    assert response.status_code == 400
    assert _json(response)['code'] == 'synonym_self_loop'


def test_cycle_rejected_via_api(a1_s1, space_1):
    food_a = _make_food('循环甲', space_1)
    food_b = _make_food('循环乙', space_1)
    assert _create_synonym_api(a1_s1, '循环甲', food_b.id).status_code == 201

    # Adding 循环乙 -> 循环甲 closes 甲->乙->甲.
    response = _create_synonym_api(a1_s1, '循环乙', food_a.id)
    assert response.status_code == 400
    body = _json(response)
    assert body['code'] == 'synonym_cycle'
    assert 'cycle' in body['detail'].lower()


def test_cross_space_canonical_rejected(a1_s1, a1_s2, space_1, space_2):
    foreign_food = _make_food('空间二的豆', space_2)
    # a1_s1 operates in space_1; the canonical id belongs to space_2.
    response = _create_synonym_api(a1_s1, '跨空间别名', foreign_food.id)
    assert response.status_code == 400
    assert 'synonym_canonical_not_found' in json.dumps(_json(response))

    # The space_2 admin can still use that food for its own library.
    assert _create_synonym_api(a1_s2, '跨空间别名', foreign_food.id).status_code == 201


def test_synonym_object_isolation_between_spaces(a1_s1, a1_s2, space_1, space_2):
    food_1 = _make_food('隔离豆一', space_1)
    food_2 = _make_food('隔离豆二', space_2)
    s1 = _create_synonym_api(a1_s1, '隔离别名一', food_1.id)
    s2 = _create_synonym_api(a1_s2, '隔离别名二', food_2.id)
    assert s1.status_code == 201 and s2.status_code == 201
    id_1 = _json(s1)['id']

    # Space_2 list only shows its own row.
    list_s2 = _json(a1_s2.get(reverse(LIST_URL)))
    assert [row['id'] for row in list_s2['results']] == [_json(s2)['id']]

    # Space_2 admin cannot read or delete space_1's synonym by primary key.
    assert a1_s2.get(reverse(DETAIL_URL, args=[id_1])).status_code == 404
    assert a1_s2.delete(reverse(DETAIL_URL, args=[id_1])).status_code == 404

    # Owner-space admin can delete its own row.
    assert a1_s1.delete(reverse(DETAIL_URL, args=[id_1])).status_code == 204
    assert a1_s1.get(reverse(DETAIL_URL, args=[id_1])).status_code == 404


# --------------------------------------------------------------------------- #
# Two spaces, same alias name, end-to-end recipe search + permissions
# --------------------------------------------------------------------------- #


def test_two_spaces_same_alias_search_hits_and_isolation(
    space_1, space_2, a1_s1, a1_s2, u1_s1, u1_s2
):
    food_1 = _make_food('鹰嘴豆', space_1)
    food_2 = _make_food('鹰嘴豆', space_2)

    # Same alias text "鸡心豆" maintained independently in both spaces.
    assert _create_synonym_api(a1_s1, '鸡心豆', food_1.id).status_code == 201
    assert _create_synonym_api(a1_s2, '鸡心豆', food_2.id).status_code == 201

    user_1 = _set_text_prefs(u1_s1)
    user_2 = _set_text_prefs(u1_s2)

    r_s1_ing = _make_recipe_with_food('SpaceOneChickpeaIngredientDish', space_1, user_1, food_1)
    with scopes_disabled():
        r_s1_alias_title = Recipe.objects.create(
            name='空间一鸡心豆饭', internal=False, created_by=user_1, space=space_1)
    r_s2_ing = _make_recipe_with_food('SpaceTwoChickpeaIngredientDish', space_2, user_2, food_2)
    with scopes_disabled():
        r_s2_alias_title = Recipe.objects.create(
            name='空间二鸡心豆粥', internal=False, created_by=user_2, space=space_2)

    # Search the alias in space_1: finds both the canonical-ingredient recipe
    # (expansion to 鹰嘴豆) and the alias-titled recipe; never space_2 data.
    resp_1 = _json(u1_s1.get(reverse(RECIPE_LIST_URL) + '?query=鸡心豆'))
    ids_1 = {row['id'] for row in resp_1['results']}
    assert resp_1['count'] == 2
    assert ids_1 == {r_s1_ing.id, r_s1_alias_title.id}
    assert r_s2_ing.id not in ids_1 and r_s2_alias_title.id not in ids_1

    # Search the same alias in space_2 returns exactly space_2's recipes.
    resp_2 = _json(u1_s2.get(reverse(RECIPE_LIST_URL) + '?query=鸡心豆'))
    ids_2 = {row['id'] for row in resp_2['results']}
    assert resp_2['count'] == 2
    assert ids_2 == {r_s2_ing.id, r_s2_alias_title.id}
    assert r_s1_ing.id not in ids_2 and r_s1_alias_title.id not in ids_2

    # Searching the canonical word in space_1 also reaches the alias-titled recipe
    # through the bidirectional closure.
    resp_canon = _json(u1_s1.get(reverse(RECIPE_LIST_URL) + '?query=鹰嘴豆'))
    canon_ids = {row['id'] for row in resp_canon['results']}
    assert {r_s1_ing.id, r_s1_alias_title.id} <= canon_ids
    assert r_s2_ing.id not in canon_ids

    # A space_1 regular member can read the space_1 synonym library but the
    # library payload never contains space_2 rows.
    lib_1 = _json(u1_s1.get(reverse(LIST_URL)))
    assert {row['alias'] for row in lib_1['results']} == {'鸡心豆'}
    assert all(row['space'] == space_1.id for row in lib_1['results'])


# --------------------------------------------------------------------------- #
# Multi-page fixed recipes: stable, duplicate-free pagination
# --------------------------------------------------------------------------- #


def test_multipage_fixed_recipes_stable_pagination(space_1, u1_s1):
    user = _set_text_prefs(u1_s1)
    food = _make_food('分页鹰嘴豆', space_1)
    with scopes_disabled():
        create_synonym(space=space_1, alias='分页豆', synonym_type='food', canonical=food, created_by=user)

    fixed = []
    with scopes_disabled():
        for i in range(26):
            r = Recipe.objects.create(
                name=f'PageFixedRecipe_{i:02d}', internal=False, created_by=user, space=space_1)
            step = Step.objects.create(name=f'page-step-{i}', instruction='x', space=space_1)
            r.steps.add(step)
            unit = Unit.objects.create(name=f'page-unit-{i}', space=space_1)
            ingredient = Ingredient.objects.create(amount=1, food=food, unit=unit, note='', space=space_1)
            step.ingredients.add(ingredient)
            fixed.append(r)
    fixed_ids = [r.id for r in fixed]

    def fetch_page(page, page_size=10):
        url = reverse(RECIPE_LIST_URL) + f'?query=分页豆&page_size={page_size}&page={page}'
        body = _json(u1_s1.get(url))
        return body, [row['id'] for row in body['results']]

    first, page1_ids = fetch_page(1)
    assert first['count'] == 26
    assert len(page1_ids) == 10

    all_page_ids = list(page1_ids)
    _, page2_ids = fetch_page(2)
    _, page3_ids = fetch_page(3)
    assert len(page2_ids) == 10
    assert len(page3_ids) == 6
    all_page_ids += page2_ids + page3_ids

    # Every fixed recipe appears exactly once across the three pages.
    assert sorted(all_page_ids) == sorted(fixed_ids)
    assert len(set(all_page_ids)) == 26

    # Re-fetching page 1 yields the identical order (stable pagination).
    _, page1_again = fetch_page(1)
    assert page1_again == page1_ids

    # Page order follows the deterministic name + id ordering of the search.
    with scopes_disabled():
        expected_order = list(
            Recipe.objects.filter(id__in=fixed_ids)
            .order_by(Lower('name').asc(), 'id')
            .values_list('id', flat=True)
        )
    assert all_page_ids == expected_order
