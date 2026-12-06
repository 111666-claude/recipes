# Recipe Books: Manual Ordering and Versioned Reorder

Recipe books (`RecipeBook`) collect recipes as `RecipeBookEntry` rows. Historically
entries were ordered by their primary key, i.e. the order in which they were
added ("join time"), which made it impossible to arrange chapters or a table of
contents manually.

Each book entry now has an explicit `order` position inside its book, and the
entry list API returns entries sorted by `(order, pk)`. Books carry an
optimistic-concurrency `version` that identifies the current ordering
generation.

## Reordering a whole book

Ordering is changed through a single versioned, whole-book reorder endpoint.
The request replaces the **complete** ordering of the book in one atomic
transaction:

```http
POST /api/recipe-book/{id}/reorder/
Content-Type: application/json

{
  "version": 4,
  "entries": [101, 103, 102]
}
```

- `version` is the book's current `version`, as returned by
  `GET /api/recipe-book/{id}` (or by the reorder response). The client must
  base its ordering on the version it loaded.
- `entries` is the list of **all currently sortable `RecipeBookEntry` ids of
  that book, exactly once**, in the desired new order.

On success the version is incremented and the positions `0..n-1` are assigned
in the submitted order:

```json
{
  "id": 12,
  "version": 5,
  "order_version": 5,
  "entries": [
    {"id": 101, "order": 0},
    {"id": 103, "order": 1},
    {"id": 102, "order": 2}
  ]
}
```

A compatible entry-scoped route is also available:

```http
POST /api/recipe-book-entry/reorder/
{ "book": 12, "order_version": 4, "entry_ids": [101, 103, 102] }
```

The field names `order_version` (instead of `version`) and `entry_ids` / `ids`
(instead of `entries`) are accepted as aliases.

## Validation and conflict semantics

Every request is validated before any row is written, and the apply step runs
inside a database transaction, so a rejected request never produces a partial
ordering:

| Condition | Status | Meaning |
| --- | --- | --- |
| Missing entries (list does not cover every current entry) | `400` | The request must be an exact cover of the current sortable entries. |
| Unknown id or id belonging to another book ("cross-book id") | `400` | Entry ids are scoped to the target book. |
| Duplicate ids in the list | `400` | Each entry may appear exactly once. |
| Stale `version` (another reorder/add/remove happened first) | `409` | `code: "version_conflict"`, with `current_version`; reload and resubmit. |
| Anonymous request | `403` | Handled by the API scope middleware. |
| Authenticated user without edit access to the book | `403` | Owner, shared members and superusers may reorder. |
| Book outside the user's active space / unknown book | `404` | No existence disclosure across spaces. |

The version compare-and-set (`UPDATE ... WHERE id = ? AND version = ?`) is
atomic at the database level. When two members submit reorders concurrently
based on the same version, exactly one transaction succeeds; the other receives
`409` and its ordering is not applied. Entry additions and removals bump the
book version via signals as well, so an old page that loaded before a membership
change is rejected instead of overwriting newer state.

## Permissions

A user may reorder a book when they are authenticated and one of:

- they created the book (`RecipeBook.created_by`);
- the book is shared with them (`RecipeBook.shared`);
- they are a superuser.

This is the same edit rule used when adding entries to a shared book. Other
members of the same space (including the `guest` group) and users active in a
different space are denied.

## Migration and backward compatibility

Migration `0244_recipebook_manual_order` adds `RecipeBookEntry.order` and
`RecipeBook.version`, then backfills dense per-book positions ordered by the
old `pk` ordering (`0, 1, 2, ...` per book). Because the model ordering changed
from `('pk',)` to `('order', 'pk')`, every existing book keeps exactly its
previous visible order after the upgrade. New entries added through the entry
API are appended at `max(order) + 1`, matching the old join-time tail
behaviour.

## Verification

The acceptance scenarios are covered by
`cookbook/tests/api/test_api_recipe_book_reorder.py` (three entries, exact-cover
rejections, stale-version conflict, two-member concurrent reorder, cross-book
id and permission boundaries, migration backfill, alias route).

A standalone end-to-end script runs the same matrix over real HTTP requests
with two concurrent threads and exits non-zero on any failed assertion:

```bash
# default: fresh temporary file-based SQLite database
python scripts/verify_book_reorder.py

# against PostgreSQL
TEST_DATABASE_URL=postgres://postgres:postgres@127.0.0.1:5432/tandoor14 \
    python scripts/verify_book_reorder.py
```

> The default pytest SQLite configuration uses a shared-cache in-memory
> database whose table locks reject concurrent writer threads; the threaded
> pytest case skips there and runs for real on PostgreSQL or file-based SQLite
> (the standalone script defaults to a file-based SQLite).
