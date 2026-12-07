# Meal Plan Cooking Records

When a household cooks a recipe that is scheduled on a **Meal Plan** entry, each
member can attach their rating and remark directly to that meal-plan occurrence
instead of leaving an isolated `CookLog` on the recipe.

## Data model

`CookLog` gained an optional association to `MealPlan`:

- `CookLog.meal_plan` (`meal_plan_id`, also accepted as the `mealplan` alias) is a
  nullable foreign key with `on_delete=CASCADE` and reverse accessor
  `MealPlan.cook_logs`.
- A partial unique constraint
  `cooklog_unique_mealplan_user (meal_plan, created_by) WHERE meal_plan IS NOT NULL`
  guarantees **at most one cooking record per member per meal plan**. Standalone
  cook logs created directly on a recipe (without a meal plan) are unaffected.
- The `CookLog.recipe` is a snapshot of `MealPlan.recipe` at creation time, so a
  later replacement of the meal plan's recipe does not rewrite what was
  actually cooked.

## Creating a record

Two equivalent API entry points are supported:

1. `POST /api/cook-log/` with `{"meal_plan": <id>, "rating": 1-5, "comment": "..."}`
   (the `mealplan` key and a `note` alias for `comment` are also accepted).
2. `POST /api/meal-plan/<id>/cook-log/` (aliases `/cooklog/` and `/cook/`),
   with the same rating/comment/servings payload.

The request is idempotent per `(meal_plan, user)`: a repeated or concurrent
submission updates and returns the member's existing record (same `id`, HTTP
201) instead of creating a second row. The database constraint plus race-safe
`get-or-create`/`IntegrityError` recovery make concurrent retries converge.

Other household members are independent: each gets their own `CookLog` for the
same meal plan.

## Visible summary

`GET /api/meal-plan/<id>/` (and the list endpoint) now embeds:

- `cook_logs`: the full per-member records (rating, comment, user, timestamps);
- `cook_log_count` / `cook_count`: number of attributed records;
- `cook_rating_count`: number of records with a rating;
- `cook_rating_average` (aliases `average_rating`, `rating_average`, `cook_rating`):
  mean of the ratings, rounded to two decimals;
- `cook_summary`: the same aggregates as one object;
- `my_cook_log` / `my_cook_rating`: the requesting member's own record.

`GET /api/cook-log/?meal_plan=<id>` (or `?mealplan=<id>`) filters cook logs to
one occurrence.

## Access and lifecycle rules

- **Visibility**: a meal plan (and therefore its cooking records) is visible to
  its owner and to members of the owner's household — the same rule as the meal
  plan list/detail endpoints (`has_meal_plan_permission`). A same-space user
  outside the household gets 404 on the meal plan and 400/404 when trying to
  attach a record; nothing is written.
- **Cross-space**: the association is pinned to the meal plan's space. A meal
  plan id from another space cannot be linked (validation rejects it), the meal
  plan endpoints return 404, and the cook-log list is space-scoped so records
  from another space are never exposed through it.
- **Private recipes**: creating a record from a plan also requires permission
  to view the plan's recipe (public recipe for space users, or owner/shared for
  private recipes).
- **Recipe replaced**: changing `MealPlan.recipe` to another recipe leaves the
  existing `CookLog.recipe` snapshot and the plan association intact; the
  aggregate keeps attributing the ratings to the occurrence.
- **Meal plan deleted**: the linked `CookLog`s are deleted with the plan
  (`CASCADE`), so a deleted occurrence leaves no orphan association that could
  leak the plan. Standalone cook logs without a plan are never affected.
- **Anonymous** requests are rejected with 403.

## Verification

- `cookbook/tests/api/test_api_mealplan_cooklog_attribution.py` covers the
  two-member/one-plan scenario, retry idempotency, aggregates, filters,
  aliases, permission boundaries, recipe replacement and deletion.
- `scripts/verify_mealplan_cooklog.py` runs the full acceptance scenario over
  real HTTP with threaded concurrent retries against a temporary file-backed
  SQLite database (79 checks), including an 8-thread same-member insert race
  and a two-member concurrent race.
