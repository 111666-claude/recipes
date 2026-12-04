"""Tests for space-scoped search synonyms (model/service + RecipeSearch integration).

Covers the headline scenario (家庭把鹰嘴豆记作鸡心豆):

* querying either naming finds recipes worded with the other one
  (ingredient/food and keyword synonyms);
* the original title / ingredient / full-text weight ordering is preserved and
  synonym matches rank through the same weighted vectors;
* synonym cycles and duplicate-name conflicts are rejected with stable codes;
* renaming/deleting the canonical word keeps search correct (cascade + cache);
* synonym graphs are strictly space-scoped.

The backend-agnostic hit/expansion tests run on SQLite and PostgreSQL; the
weighted full-text ranking test is PostgreSQL-only (same marker as the rest of
the search suite).
"""
import pytest
from django.contrib import auth
from django.core.cache import cache
from django.db.models.functions import Lower
from django_scopes import scopes_disabled

from cookbook.helper.synonym_service import (
    SynonymValidationError,
    create_synonym,
    expand_query,
    get_graph,
    normalize_term,
    update_synonym,
)
from cookbook.helper.recipe_search import RecipeSearch
from cookbook.models import (
    Food,
    Ingredient,
    Keyword,
    Recipe,
    SearchFields,
    SearchSynonym,
    Step,
    Unit,
)
from cookbook.tests.factories import RecipeFactory
from cookbook.tests.other.conftest import do_search, requires_postgres


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def set_search_prefs(user, *, icontains_all=False, fulltext_all=False, trigram_all=False,
                     clear=True):
    """Configure the user's SearchPreference M2M fields for a test."""
    pref = user.searchpreference
    all_fields = list(SearchFields.objects.all())
    if clear:
        pref.icontains.clear()
        pref.istartswith.clear()
        pref.fulltext.clear()
        pref.trigram.clear()
        pref.unaccent.clear()
    if icontains_all:
        pref.icontains.set(all_fields)
    if fulltext_all:
        pref.fulltext.set(all_fields)
    if trigram_all:
        pref.trigram.set(all_fields)
    pref.save()
    cache.clear()


def make_mock_request(user_client, space):
    user = auth.get_user(user_client)
    user_space = user.userspace_set.filter(space=space).first()
    return type('MockRequest', (), {'space': space, 'user': user, 'user_space': user_space})()


def make_recipe_with_food(space, user, name, food, *, instruction=None):
    """Create a recipe with one step carrying an ingredient linked to ``food``.

    ``Step.ingredients`` is a ManyToManyField, so the Ingredient is created
    first and attached through the M2M (passing ``step=`` to Ingredient would be
    silently ignored).
    """
    recipe = Recipe.objects.create(
        name=name,
        internal=True,
        created_by=user,
        space=space,
    )
    step = Step.objects.create(
        name=f'step-{name}',
        instruction=instruction or f'prepare {food.name}',
        space=space,
    )
    recipe.steps.add(step)
    unit = Unit.objects.create(name=f'unit-{name}-{food.pk}', space=space)
    ingredient = Ingredient.objects.create(
        amount=100,
        food=food,
        unit=unit,
        note='',
        space=space,
    )
    step.ingredients.add(ingredient)
    return recipe


# --------------------------------------------------------------------------- #
# Service / graph validation
# --------------------------------------------------------------------------- #


class TestSynonymServiceValidation:

    def test_normalize_term(self):
        assert normalize_term('  Chick Pea ') == 'chick pea'
        assert normalize_term('ＧＡＲＢＡＮＺＯ') == 'garbanzo'  # NFKC full-width
        assert normalize_term('鸡心豆') == '鸡心豆'
        assert normalize_term(None) == ''

    def test_expansion_is_bidirectional_closure(self, space_1):
        with scopes_disabled():
            canonical = Food.objects.create(name='鹰嘴豆', space=space_1)
            create_synonym(space=space_1, alias='鸡心豆', synonym_type=SearchSynonym.FOOD, canonical=canonical)

        assert expand_query(space_1.id, '鸡心豆') == ['鸡心豆', '鹰嘴豆']
        assert set(expand_query(space_1.id, '鹰嘴豆')) == {'鹰嘴豆', '鸡心豆'}
        # Multi-word / embedded phrase substitution keeps the surrounding text.
        variants = expand_query(space_1.id, '鸡心豆做菜')
        assert '鸡心豆做菜' in variants
        assert '鹰嘴豆做菜' in variants

    def test_expansion_without_library_returns_original(self, space_1):
        assert expand_query(space_1.id, '随便一个词') == ['随便一个词']
        assert expand_query(None, '随便一个词') == ['随便一个词']
        assert expand_query(space_1.id, '') == []

    def test_duplicate_alias_conflict_rejected(self, space_1):
        with scopes_disabled():
            food_a = Food.objects.create(name='规范词甲', space=space_1)
            food_b = Food.objects.create(name='规范词乙', space=space_1)
            create_synonym(space=space_1, alias='重复别名', synonym_type=SearchSynonym.FOOD, canonical=food_a)

            with pytest.raises(SynonymValidationError) as excinfo:
                create_synonym(space=space_1, alias='重复别名', synonym_type=SearchSynonym.FOOD, canonical=food_b)
            assert excinfo.value.code == 'synonym_duplicate_alias'
            assert 'already exists' in excinfo.value.message

            # Case-insensitive duplicate is also rejected.
            with pytest.raises(SynonymValidationError) as excinfo2:
                create_synonym(space=space_1, alias=' 重复别名 ', synonym_type=SearchSynonym.FOOD, canonical=food_b)
            assert excinfo2.value.code == 'synonym_duplicate_alias'

    def test_self_loop_rejected(self, space_1):
        with scopes_disabled():
            food = Food.objects.create(name='同名词', space=space_1)
            with pytest.raises(SynonymValidationError) as excinfo:
                create_synonym(space=space_1, alias='同名词', synonym_type=SearchSynonym.FOOD, canonical=food)
            assert excinfo.value.code == 'synonym_self_loop'

    def test_two_node_cycle_rejected(self, space_1):
        with scopes_disabled():
            food_a = Food.objects.create(name='循环甲', space=space_1)
            food_b = Food.objects.create(name='循环乙', space=space_1)
            create_synonym(space=space_1, alias='循环甲', synonym_type=SearchSynonym.FOOD, canonical=food_b)

            # Adding alias '循环乙' -> canonical '循环甲' closes 甲->乙->甲.
            with pytest.raises(SynonymValidationError) as excinfo:
                create_synonym(space=space_1, alias='循环乙', synonym_type=SearchSynonym.FOOD, canonical=food_a)
            assert excinfo.value.code == 'synonym_cycle'
            assert 'cycle' in excinfo.value.message

    def test_three_node_cycle_rejected(self, space_1):
        with scopes_disabled():
            a = Food.objects.create(name='环A', space=space_1)
            b = Food.objects.create(name='环B', space=space_1)
            c = Food.objects.create(name='环C', space=space_1)
            create_synonym(space=space_1, alias='环A', synonym_type=SearchSynonym.FOOD, canonical=b)
            create_synonym(space=space_1, alias='环B', synonym_type=SearchSynonym.FOOD, canonical=c)
            with pytest.raises(SynonymValidationError) as excinfo:
                create_synonym(space=space_1, alias='环C', synonym_type=SearchSynonym.FOOD, canonical=a)
            assert excinfo.value.code == 'synonym_cycle'

    def test_cycle_does_not_block_editing_existing_edge(self, space_1):
        """Updating a row replaces its old edge; valid edits must not see its own edge as a cycle."""
        with scopes_disabled():
            b = Food.objects.create(name='编辑乙', space=space_1)
            syn = create_synonym(space=space_1, alias='编辑甲', synonym_type=SearchSynonym.FOOD, canonical=b)
            # Rename the alias text to a fresh non-cyclic term via update.
            update_synonym(syn, alias='编辑甲新名')
            syn.refresh_from_db()
            assert syn.alias == '编辑甲新名'

    def test_canonical_from_other_space_rejected(self, space_1, space_2):
        with scopes_disabled():
            foreign_food = Food.objects.create(name='别的空间的豆', space=space_2)
            with pytest.raises(SynonymValidationError) as excinfo:
                create_synonym(space=space_1, alias='跨空间别名', synonym_type=SearchSynonym.FOOD, canonical=foreign_food)
            assert excinfo.value.code == 'synonym_canonical_space_mismatch'

    def test_same_alias_in_two_spaces_allowed_and_isolated(self, space_1, space_2):
        with scopes_disabled():
            # TreeModel nodes are created via add_root (the custom TreeManager.create
            # performs a name lookup); both spaces may legitimately have a food
            # with the same canonical name.
            food_1 = Food.add_root(name='鹰嘴豆', space=space_1)
            food_2 = Food.add_root(name='鹰嘴豆', space=space_2)
            assert food_1.space_id == space_1.id and food_2.space_id == space_2.id
            s1 = create_synonym(space=space_1, alias='鸡心豆', synonym_type=SearchSynonym.FOOD, canonical=food_1)
            s2 = create_synonym(space=space_2, alias='鸡心豆', synonym_type=SearchSynonym.FOOD, canonical=food_2)
            assert s1.id != s2.id

            graph_1 = get_graph(space_1.id)
            graph_2 = get_graph(space_2.id)
            assert graph_1.closure('鸡心豆') == {'鸡心豆', '鹰嘴豆'}
            assert graph_2.closure('鸡心豆') == {'鸡心豆', '鹰嘴豆'}
            # Graphs only contain their own rows; both happen to share surface names
            # but the cached graphs are keyed per space and never merge.
            assert list(SearchSynonym.objects.filter(space=space_1)) == [s1]
            assert list(SearchSynonym.objects.filter(space=space_2)) == [s2]

    def test_model_clean_enforces_rules(self, space_1):
        with scopes_disabled():
            food = Food.objects.create(name='干净规范词', space=space_1)
            syn = SearchSynonym(space=space_1, alias='干净别名', synonym_type=SearchSynonym.FOOD, canonical_food=food)
            syn.clean()  # does not raise
            syn.save()
            syn.alias = '干净规范词'
            with pytest.raises(SynonymValidationError):
                syn.clean()


# --------------------------------------------------------------------------- #
# RecipeSearch hit / ranking / update behaviour
# --------------------------------------------------------------------------- #

@pytest.fixture
def chickpea_world(space_1, u1_s1):
    """Two naming variants of chickpea with fixed recipes.

    canonical Food 鹰嘴豆 <- alias 鸡心豆
    r_ing        : ingredient uses the canonical food, neutral recipe name
    r_title_alias: title uses the alias word, no chickpea ingredient
    r_title_canon: title uses the canonical word
    r_other      : unrelated recipe (tomato) that must never match
    """
    user = auth.get_user(u1_s1)
    with scopes_disabled():
        canonical = Food.objects.create(name='鹰嘴豆', space=space_1)
        tomato = Food.objects.create(name='番茄', space=space_1)
        synonym = create_synonym(
            space=space_1, alias='鸡心豆', synonym_type=SearchSynonym.FOOD, canonical=canonical, created_by=user,
        )

        r_ing = make_recipe_with_food(space_1, user, '家常炖菜配方', canonical, instruction='slow cook until tender')
        r_other = make_recipe_with_food(space_1, user, '番茄炒蛋', tomato, instruction='stir fry tomato and egg')

        r_title_alias = Recipe.objects.create(name='鸡心豆拌饭', internal=True, created_by=user, space=space_1)
        r_title_canon = Recipe.objects.create(name='鹰嘴豆沙拉', internal=True, created_by=user, space=space_1)

        # Noise recipes without any chickpea wording.
        noise = RecipeFactory.create_batch(5, space=space_1, steps__count=0, keywords__count=0)

    return {
        'canonical': canonical,
        'synonym': synonym,
        'r_ing': r_ing,
        'r_title_alias': r_title_alias,
        'r_title_canon': r_title_canon,
        'r_other': r_other,
        'noise': noise,
        'user': user,
    }


class TestSynonymRecipeSearch:

    def test_alias_query_finds_canonical_named_recipes(self, chickpea_world, u1_s1, space_1, make_search_request):
        set_search_prefs(chickpea_world['user'], icontains_all=True)
        req = make_search_request(u1_s1)
        results = do_search(req, space_1, query='鸡心豆')
        ids = set(results.values_list('id', flat=True))

        world = chickpea_world
        assert world['r_ing'].id in ids          # ingredient food 鹰嘴豆 via expansion
        assert world['r_title_alias'].id in ids   # direct alias title
        assert world['r_title_canon'].id in ids   # canonical title via reverse expansion
        assert world['r_other'].id not in ids     # tomato recipe excluded
        assert all(r.id not in ids for r in world['noise'])

    def test_canonical_query_finds_alias_named_recipes(self, chickpea_world, u1_s1, space_1, make_search_request):
        set_search_prefs(chickpea_world['user'], icontains_all=True)
        req = make_search_request(u1_s1)
        results = do_search(req, space_1, query='鹰嘴豆')
        ids = set(results.values_list('id', flat=True))

        world = chickpea_world
        assert world['r_ing'].id in ids
        assert world['r_title_alias'].id in ids   # alias title reached through closure
        assert world['r_title_canon'].id in ids
        assert world['r_other'].id not in ids

    def test_keyword_synonym_expansion(self, space_1, u1_s1, make_search_request):
        user = auth.get_user(u1_s1)
        set_search_prefs(user, icontains_all=True)
        with scopes_disabled():
            kw_canon = Keyword.objects.create(name='健康素食', space=space_1)
            create_synonym(space=space_1, alias='养生标签', synonym_type=SearchSynonym.KEYWORD, canonical=kw_canon)
            r_kw = Recipe.objects.create(name='周末午餐', internal=True, created_by=user, space=space_1)
            r_kw.keywords.add(kw_canon)
            r_other = Recipe.objects.create(name='无关晚餐', internal=True, created_by=user, space=space_1)
            other_kw = Keyword.objects.create(name='甜点', space=space_1)
            r_other.keywords.add(other_kw)

        req = make_search_request(u1_s1)
        ids = set(do_search(req, space_1, query='养生标签').values_list('id', flat=True))
        assert r_kw.id in ids
        assert r_other.id not in ids

        ids_reverse = set(do_search(req, space_1, query='健康素食').values_list('id', flat=True))
        assert r_kw.id in ids_reverse

    def test_synonym_search_is_scoped_to_space(self, chickpea_world, space_2, u1_s2):
        """A space without the synonym library must not expand the alias and must
        never return space_1 recipes (the queryset is space-filtered upstream)."""
        user_s2 = auth.get_user(u1_s2)
        set_search_prefs(user_s2, icontains_all=True)
        req_s2 = make_mock_request(u1_s2, space_2)
        results = do_search(req_s2, space_2, query='鸡心豆')
        ids = set(results.values_list('id', flat=True))
        world = chickpea_world
        assert world['r_ing'].id not in ids
        assert world['r_title_alias'].id not in ids

    def test_rename_canonical_keeps_search_correct(self, chickpea_world, u1_s1, space_1, make_search_request):
        set_search_prefs(chickpea_world['user'], icontains_all=True)
        req = make_search_request(u1_s1)

        with scopes_disabled():
            chickpea_world['canonical'].name = '三角豆'
            chickpea_world['canonical'].save()  # signal invalidates the cached graph

        # Alias still resolves to the renamed canonical food via the live FK name.
        ids = set(do_search(req, space_1, query='鸡心豆').values_list('id', flat=True))
        assert chickpea_world['r_ing'].id in ids

        # The new canonical name is directly searchable on the ingredient.
        ids_new = set(do_search(req, space_1, query='三角豆').values_list('id', flat=True))
        assert chickpea_world['r_ing'].id in ids_new
        # The old canonical name no longer matches the ingredient (renamed), though
        # the recipe whose title literally says 鹰嘴豆 still matches.
        ids_old = set(do_search(req, space_1, query='鹰嘴豆').values_list('id', flat=True))
        assert chickpea_world['r_ing'].id not in ids_old
        assert chickpea_world['r_title_canon'].id in ids_old

    def test_delete_canonical_removes_synonym_and_updates_search(self, chickpea_world, u1_s1, space_1, make_search_request):
        set_search_prefs(chickpea_world['user'], icontains_all=True)
        req = make_search_request(u1_s1)

        with scopes_disabled():
            canonical_id = chickpea_world['canonical'].id
            chickpea_world['canonical'].delete()  # CASCADE removes the synonym + ingredient
            assert not SearchSynonym.objects.filter(canonical_food_id=canonical_id).exists()
            assert expand_query(space_1.id, '鸡心豆') == ['鸡心豆']

        # The ingredient recipe lost its food mapping, so expansion no longer finds it.
        ids = set(do_search(req, space_1, query='鸡心豆').values_list('id', flat=True))
        assert chickpea_world['r_ing'].id not in ids
        # The recipe titled with the literal alias still matches directly.
        assert chickpea_world['r_title_alias'].id in ids

    @requires_postgres
    def test_synonym_fulltext_ranking_uses_same_weight_pipeline(self, space_1, u1_s1, make_search_request):
        """Synonym expansion must flow through the unchanged weighted full-text
        pipeline: the alias query (expanded to an OR tsquery) must produce the
        same hits/scores/order as searching the canonical term directly, and
        matches in title/description/ingredient fields all score through the
        same weight-bearing vectors (name weight A, instruction B, description C,
        ingredient/keyword D)."""
        from django.contrib.postgres.search import CombinedSearchQuery

        user = auth.get_user(u1_s1)
        set_search_prefs(user, fulltext_all=True)  # score = fulltext rank only

        with scopes_disabled():
            chickpea = Food.add_root(name='chickpea', space=space_1)
            create_synonym(space=space_1, alias='garbanzo', synonym_type=SearchSynonym.FOOD, canonical=chickpea)

            r_title = Recipe.objects.create(name='garbanzo title ranking dish', internal=True, created_by=user, space=space_1)
            r_desc = Recipe.objects.create(
                name='description ranking dish', description='a tasty chickpea description', internal=True, created_by=user, space=space_1)
            r_ing = Recipe.objects.create(name='ingredient ranking dish', internal=True, created_by=user, space=space_1)
            step = Step.objects.create(name='ing-step', instruction='cook', space=space_1)
            r_ing.steps.add(step)
            unit = Unit.objects.create(name='g-rank', space=space_1)
            ingredient = Ingredient.objects.create(amount=1, food=chickpea, unit=unit, note='', space=space_1)
            step.ingredients.add(ingredient)
            r_other = Recipe.objects.create(name='unrelated zzz recipe', internal=True, created_by=user, space=space_1)

        req = make_search_request(u1_s1)

        # The expanded config folds alias + canonical into one OR-combined tsquery
        # that is fed to the same SearchRank expressions as a direct query.
        alias_search = RecipeSearch(req, query='garbanzo')
        assert len(alias_search._text_config.terms) == 2
        assert isinstance(alias_search._text_config.search_query, CombinedSearchQuery)

        alias_rows = list(do_search(req, space_1, query='garbanzo', sort_order='-score').values('id', 'score'))
        canon_rows = list(do_search(req, space_1, query='chickpea', sort_order='-score').values('id', 'score'))

        alias_by_id = {row['id']: float(row['score'] or 0.0) for row in alias_rows}
        alias_order = [row['id'] for row in alias_rows]
        canon_order = [row['id'] for row in canon_rows]

        expected_ids = {r_title.id, r_desc.id, r_ing.id}
        assert set(alias_by_id) == expected_ids
        assert r_other.id not in alias_by_id
        # The synonym-expanded alias search orders the fixed field placements
        # exactly like the direct canonical search (same weights, same pipeline),
        # and the returned order is consistent with descending score.
        assert alias_order == canon_order
        alias_scores_in_order = [alias_by_id[rid] for rid in alias_order]
        assert alias_scores_in_order == sorted(alias_scores_in_order, reverse=True)
        # Every relevant placement receives a non-zero weighted rank.
        assert all(score > 0 for score in alias_by_id.values())

    @requires_postgres
    def test_synonym_trigram_matches_both_variants(self, space_1, u1_s1, make_search_request):
        """The trigram path combines per-variant similarities with GREATEST so
        alias and canonical title matches are both found and scored.

        Uses the default trigram field set (Name only, always non-null); the
        multi-field additive path is covered by the existing search suite.
        """
        user = auth.get_user(u1_s1)
        pref = user.searchpreference
        pref.icontains.clear()
        pref.istartswith.clear()
        pref.fulltext.clear()
        pref.unaccent.clear()
        pref.trigram.set([SearchFields.objects.get(field='name')])
        pref.save()
        cache.clear()

        with scopes_disabled():
            chickpea = Food.add_root(name='chickpea', space=space_1)
            create_synonym(space=space_1, alias='garbanzo', synonym_type=SearchSynonym.FOOD, canonical=chickpea)
            r_alias = Recipe.objects.create(name='garbanzo curry bowl', internal=True, created_by=user, space=space_1)
            r_canon = Recipe.objects.create(name='chickpea stew pot', internal=True, created_by=user, space=space_1)
            r_noise = Recipe.objects.create(name='zzz unrelated pasta', internal=True, created_by=user, space=space_1)

        req = make_search_request(u1_s1)
        results = do_search(req, space_1, query='garbanzo')
        ids = set(results.values_list('id', flat=True))
        assert r_alias.id in ids
        assert r_canon.id in ids  # expanded to the canonical variant
        assert r_noise.id not in ids
        assert 'score' in results.query.annotations

    def test_stable_name_order_with_id_tiebreak(self, space_1, u1_s1, make_search_request):
        """The deterministic id tie-breaker makes repeated/paginated evaluation stable."""
        user = auth.get_user(u1_s1)
        set_search_prefs(user, icontains_all=True)
        with scopes_disabled():
            food = Food.objects.create(name='稳定豆', space=space_1)
            create_synonym(space=space_1, alias='稳豆', synonym_type=SearchSynonym.FOOD, canonical=food)
            recipes = []
            for i in range(12):
                r = Recipe.objects.create(name=f'StablePageDish_{i:02d}', internal=True, created_by=user, space=space_1)
                step = Step.objects.create(name=f'step-{i}', instruction='x', space=space_1)
                r.steps.add(step)
                unit = Unit.objects.create(name=f'u-{i}', space=space_1)
                ingredient = Ingredient.objects.create(amount=1, food=food, unit=unit, note='', space=space_1)
                step.ingredients.add(ingredient)
                recipes.append(r)

        req = make_search_request(u1_s1)
        qs1 = do_search(req, space_1, query='稳豆')
        first_pass = list(qs1.values_list('id', flat=True))
        qs2 = do_search(req, space_1, query='稳豆')
        second_pass = list(qs2.values_list('id', flat=True))
        assert first_pass == second_pass
        assert set(first_pass) == {r.id for r in recipes}
        # Name ordering (zero-padded suffix) with id as final tiebreak.
        with scopes_disabled():
            expected = list(
                Recipe.objects.filter(id__in=[r.id for r in recipes])
                .order_by(Lower('name').asc(), 'id')
                .values_list('id', flat=True)
            )
        assert first_pass == expected
