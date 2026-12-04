# Search Synonyms (space-scoped)

Tandoor can maintain a **space-scoped synonym library** for ingredients
(`Food`) and keywords (`Keyword`). When a recipe search is executed, the query
is expanded through the synonym graph so that different household names for the
same ingredient or tag still find the same recipes.

A typical example is a family that writes chickpea as ``鸡心豆`` while the
canonical ingredient is named ``鹰嘴豆``. With a synonym mapping
``鸡心豆 -> 鹰嘴豆`` in the space, searching either term returns recipes
worded with the other one.

## Scope and permissions

* Every synonym belongs to exactly one **Space**. Graphs, caches and search
  expansion are resolved per active space; a space can never see or use another
  space's library or search results.
* Space members (guest / user / admin) can **read** the library and benefit
  from expansion in recipe search.
* Only **space administrators** (users with the `admin` group in the space, or
  the space owner / superuser) can create, update or delete synonyms.
* The canonical target must be a `Food` (ingredient) or `Keyword` of the same
  space and match the synonym type.

## Rules enforced on write

The service layer (`cookbook.helper.synonym_service`) and the DRF serializer
reject invalid mappings with HTTP 400 and a stable `code`:

| Code                          | Meaning |
|-------------------------------|---------|
| `synonym_alias_empty`         | Alias is blank. |
| `synonym_duplicate_alias`     | The alias already exists (case-insensitive) in the space and maps to another canonical word. Duplicate/conflicting names are rejected. |
| `synonym_self_loop`           | The alias is identical to its canonical word (a cycle of length 1). |
| `synonym_cycle`               | The directed alias -> canonical graph would contain a cycle (e.g. `A -> B` and `B -> A`). Cycles are rejected so expansion always terminates. |
| `synonym_canonical_required`  | No canonical Food/Keyword was supplied. |
| `synonym_canonical_space_mismatch` / `synonym_canonical_not_found` | The canonical target does not exist in the current space. |

Aliases are unique per space (case-insensitive); the same alias text may be
used independently in different spaces (for example both spaces keep
``鸡心豆`` but point it at their own ``鹰嘴豆``).

## How search uses synonyms

`RecipeSearch` (`cookbook/helper/recipe_search.py`) asks the synonym service
for the query variants of the active space. The original query always remains
the primary term and drives the existing search configuration unchanged;
additional variants are combined with OR semantics through the **same** search
pipeline:

* `icontains` / `istartswith` lookups are issued for every variant on the
  configured fields;
* on PostgreSQL the per-variant `SearchQuery` objects are OR-combined into one
  `tsquery` that is used for both the `@@` filter and `SearchRank`, so the
  existing field weights are preserved (recipe name weight `A`, instructions
  `B`, description `C`, ingredient food / keyword names default weight);
* trigram similarity takes the best similarity across variants.

The final ordering keeps the established score / name order and appends the
primary key as a deterministic tie-breaker, which makes paginated result pages
stable (no duplicate or skipped rows on tied sort keys).

The synonym graph is cached per space and invalidated whenever a synonym is
created/updated/deleted or a referenced canonical Food/Keyword is renamed or
deleted. The canonical word is a foreign key, so renaming a Food/Keyword is
reflected immediately; deleting it removes the mapping via cascade.

## API

The library is exposed at `/api/search-synonym/` (DRF router,
`api:search-synonym-list` / `api:search-synonym-detail`).

Create a food synonym:

```http
POST /api/search-synonym/
Content-Type: application/json

{
  "synonym_type": "food",
  "alias": "鸡心豆",
  "canonical": 123
}
```

`canonical` is the id of the `Food` (for `synonym_type: "food"`) or
`Keyword` (for `synonym_type: "keyword"`) in the active space. Responses include
`canonical_id` and `canonical_name`. List / retrieve / update / delete behave
like the other space-scoped DRF views; the queryset is always restricted to
`request.space` and object permissions re-check the space.

The same records are also manageable in the Django admin
(`SearchSynonym`), where the model `clean()` applies the same cycle and
duplicate validation.

## Tests

* `cookbook/tests/other/test_search_synonyms.py` — graph validation, cycle /
  duplicate rejection, bidirectional expansion, rename/delete index updates,
  space isolation, weighted full-text parity and stable ordering.
* `cookbook/tests/api/test_api_search_synonym.py` — permission matrix, HTTP
  validation codes, cross-space object isolation, two spaces with the same alias
  and multi-page fixed-recipe pagination through `/api/recipe/`.
