# Meal Plan Inventory Reservations

After planning meals for a household, Tandoor can first cover the recipe
ingredients from the existing pantry stock and only put the remaining
shortages on the shopping list. The reservation flow is available as a
backend service and REST API; it is used by the meal-plan and inventory
workflows.

## How it works

For a meal plan with `servings`, every non-`ignore_shopping` recipe
ingredient is scaled by `meal_plan.servings / recipe.servings` (the same
factor used by the shopping-list generator). For each required food the
reservation engine then looks at the stock batches (`InventoryEntry`) and
allocates them with **first-expiry-first-out (FEFO)** ordering.

A stock batch is only considered when all of the following hold:

* it belongs to the **same space** as the meal plan;
* its amount is positive;
* it is **not expired** (`expires` is empty or on/after today);
* its unit is **convertible** to the recipe ingredient unit through the
  space's `UnitConversion` graph (food-specific conversions take
  precedence over global ones; the built-in weight/volume tables such as
  `kg`/`g` are also supported);
* its inventory location is visible to the acting user's household (the
  same household boundary used by the "available stock" filters). Users
  without a household keep the space-wide visibility of the inventory API.

Batches are locked with `SELECT ... FOR UPDATE` inside a single database
transaction, so two meal plans confirmed at the same time can never
over-allocate the same batch.

## Preview and confirm

* `POST /api/inventory-reservation/preview/` with
  `{"meal_plan": <id>}` returns the read-only allocation plan per ingredient
  line: required amount, amount covered from stock, the shopping gap and the
  per-batch FEFO allocations (batch, expiry, allocated amount in the batch
  unit and the converted covered amount).
* `POST /api/inventory-reservation/confirm/` with
  `{"meal_plan": <id>, "shopping_list"?: <id>}` atomically:
  1. creates an `InventoryReservation` and one
     `InventoryReservationAllocation` per touched batch;
  2. deducts the allocated amounts from the `InventoryEntry` batches and
     writes `InventoryLog` (`remove`) audit rows;
  3. creates `ShoppingListEntry` rows for every uncovered gap, linked to the
     reservation (`ShoppingListEntry.reservation`) and attached to the given
     shopping list (or the space's first list / an auto-created list).

The response of a new confirmation is `201`; repeating the confirmation for
the same meal plan returns `200` with `already_confirmed: true` and the
existing reservation. Stock is never deducted twice: at most one **active**
reservation exists per meal plan (partial unique constraint), and the
confirmation reuses it.

`GET /api/inventory-reservation/?meal_plan=<id>` lists reservations with
their allocations and generated gap entries; `GET
/api/inventory-reservation/<id>/` returns a single reservation.

## Cancelling / releasing

* `POST /api/inventory-reservation/<id>/release/` returns every active
  allocation to its batch (crediting the amount back with `add` inventory
  logs), marks the reservation and its allocations `released`, and deletes
  the unchecked gap entries generated for it. Already checked gap entries
  (items already purchased) are kept. Releasing an already released
  reservation is an idempotent no-op; a `consumed` reservation cannot be
  released (`409`).
* Deleting a meal plan through the normal API/UI triggers a `pre_delete`
  signal that releases its active reservations first, so cancelling a meal
  plan always returns still-unconsumed stock.

## Data model

* `InventoryReservation` — one active reservation per meal plan, status
  `active`/`released`/`consumed`, snapshot of the planned servings and the
  target shopping list.
* `InventoryReservationAllocation` — one FEFO allocation per batch with the
  deducted amount (batch unit), the covered requirement amount (recipe unit),
  the conversion factor and the expiry snapshot.
* `ShoppingListEntry.reservation` — links shopping-gap rows to the
  reservation that created them.

The service layer lives in
`cookbook/helper/inventory_reservation.py` and is covered by
`cookbook/tests/other/test_inventory_reservation.py` and
`cookbook/tests/api/test_api_inventory_reservation.py`.
`scripts/verify_inventory_reservation.py` runs the headline scenario
(two batches with different expiry dates, two concurrently confirmed meal
plans and a fixed `1 kg = 1000 g` conversion) against PostgreSQL and
asserts the remaining quantities and the shopping-list gap.
