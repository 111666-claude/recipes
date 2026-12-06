"""Acceptance tests for explicit manual ordering and versioned whole-book reorder.

Covers the required scenario set:

* three entries with an explicit manual order;
* a whole-book reorder whose payload must exactly cover the current sortable
  entries -- missing ids, unknown ids, cross-book ids and duplicate ids are
  rejected (HTTP 400) with no partial write;
* stale book versions are rejected with HTTP 409 and the old ordering is kept;
* two members of one shared book reorder concurrently -- exactly one wins and
  the loser gets a version conflict;
* only users who can edit the book (owner / shared member / superuser) may
  reorder; anonymous, unrelated space members and other-space users are denied;
* the 0244 data migration backfills positions in the old ``pk`` order so
  pre-existing books keep their visible order.
"""

import importlib
import json
import threading
import uuid

import pytest
from django.apps import apps as django_apps
from django.contrib import auth
from django.urls import reverse
from django_scopes import scopes_disabled
from rest_framework.test import APIClient

from cookbook.models import Recipe, RecipeBook, RecipeBookEntry

REORDER_URL = 'api:recipebook-reorder'
BOOK_REORDER_LIST_URL = 'api:recipebook-reorder-list'
ENTRY_REORDER_URL = 'api:recipebookentry-reorder'
BOOK_DETAIL_URL = 'api:recipebook-detail'
ENTRY_LIST_URL = 'api:recipebookentry-list'

MIGRATION_0244 = importlib.import_module('cookbook.migrations.0244_recipebook_manual_order')


@pytest.fixture(autouse=True)
def _disable_scopes_for_direct_orm():
    # Test bodies inspect/create rows directly; the API requests re-activate
    # the space scope themselves via ScopeMiddleware.
    with scopes_disabled():
        yield


def _user_of(client):
    return auth.get_user(client)


def _make_recipe(space, user, name=None):
    return Recipe.objects.create(
        name=name or f'recipe-{uuid.uuid4()}',
        waiting_time=5,
        working_time=5,
        servings=2,
        created_by=user,
        space=space,
        internal=True,
    )


def _make_book(space, owner, entry_count=3, name='ordered-book', with_order=True):
    """Create a book with ``entry_count`` entries in insertion/visible order."""
    book = RecipeBook.objects.create(name=name, created_by=owner, space=space)
    entries = []
    for index in range(entry_count):
        recipe = _make_recipe(space, owner, name=f'{name}-recipe-{index}-{uuid.uuid4().hex[:8]}')
        entry = RecipeBookEntry.objects.create(
            book=book,
            recipe=recipe,
            order=index if with_order else 0,
        )
        entries.append(entry)
    book.refresh_from_db()
    return book, entries


def _entry_order_snapshot(book):
    return list(RecipeBookEntry.objects.filter(book=book).order_by('pk').values_list('id', 'order'))


def _reorder(client, book, version, entry_ids, url_name=REORDER_URL, url_kwargs=None, extra_body=None):
    url = reverse(url_name, kwargs=url_kwargs or {'pk': book.id})
    body = {'version': version, 'entries': list(entry_ids)}
    if extra_body:
        body.update(extra_body)
    return client.post(url, body, content_type='application/json')


# --------------------------------------------------------------------------- #
# Order application and read side
# --------------------------------------------------------------------------- #

def test_reorder_three_entries_applies_explicit_manual_order(space_1, u1_s1):
    user = _user_of(u1_s1)
    book, entries = _make_book(space_1, user, entry_count=3)
    initial_ids = [e.id for e in entries]
    assert initial_ids == sorted(initial_ids)

    # The book detail exposes the optimistic-concurrency version.
    detail = json.loads(u1_s1.get(reverse(BOOK_DETAIL_URL, args={book.id})).content)
    assert detail['version'] == book.version

    # New desired chapter order: reverse the three entries.
    new_order_ids = list(reversed(initial_ids))
    response = _reorder(u1_s1, book, book.version, new_order_ids)
    assert response.status_code == 200, response.content
    payload = json.loads(response.content)

    assert payload['version'] == book.version + 1
    assert payload['order_version'] == payload['version']
    assert [(item['id'], item['order']) for item in payload['entries']] == [
        (new_order_ids[0], 0), (new_order_ids[1], 1), (new_order_ids[2], 2),
    ]

    # The database now stores the explicit manual positions.
    db_rows = list(RecipeBookEntry.objects.filter(book=book).order_by('order', 'pk'))
    assert [e.id for e in db_rows] == new_order_ids
    assert [e.order for e in db_rows] == [0, 1, 2]

    # The entry list API (used by the book view / table of contents) follows it.
    listing = json.loads(
        u1_s1.get(f'{reverse(ENTRY_LIST_URL)}?book={book.id}&limit=50').content
    )
    assert [item['id'] for item in listing['results']] == new_order_ids
    assert [item['order'] for item in listing['results']] == [0, 1, 2]

    # The book version was advanced exactly once.
    book.refresh_from_db()
    assert book.version == payload['version']


def test_entry_list_default_order_is_manual_then_pk(space_1, u1_s1):
    user = _user_of(u1_s1)
    book, entries = _make_book(space_1, user, entry_count=3)
    # Deliberately store non-sequential positions to prove ordering is by `order`.
    positions = {entries[0].id: 20, entries[1].id: 0, entries[2].id: 10}
    for entry_id, position in positions.items():
        RecipeBookEntry.objects.filter(pk=entry_id).update(order=position)

    listing = json.loads(
        u1_s1.get(f'{reverse(ENTRY_LIST_URL)}?book={book.id}').content
    )
    assert [item['id'] for item in listing['results']] == [
        entries[1].id, entries[2].id, entries[0].id,
    ]


# --------------------------------------------------------------------------- #
# Exact-cover validation: every failure is a 400 with no partial write
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize('mutate', ['missing', 'unknown', 'duplicate'])
def test_reorder_invalid_payloads_rejected_without_partial_write(space_1, u1_s1, mutate):
    user = _user_of(u1_s1)
    book, entries = _make_book(space_1, user, entry_count=3)
    ids = [e.id for e in entries]
    before_orders = _entry_order_snapshot(book)
    before_version = book.version

    if mutate == 'missing':
        submitted = [ids[0], ids[1]]  # omits the third current entry
    elif mutate == 'unknown':
        submitted = [ids[0], ids[1], 9_999_999]
    else:
        submitted = [ids[0], ids[1], ids[0], ids[2]]  # duplicate id

    response = _reorder(u1_s1, book, book.version, submitted)
    assert response.status_code == 400, (mutate, response.content)
    body = json.loads(response.content)
    assert body['detail']

    # Nothing was written: positions and version are untouched.
    assert _entry_order_snapshot(book) == before_orders
    book.refresh_from_db()
    assert book.version == before_version


def test_reorder_cross_book_id_rejected(space_1, u1_s1):
    """An entry id belonging to a different book must be rejected as cross-book."""
    user = _user_of(u1_s1)
    book, entries = _make_book(space_1, user, entry_count=3, name='book-a')
    other_book, other_entries = _make_book(space_1, user, entry_count=1, name='book-b')
    foreign_id = other_entries[0].id
    ids = [e.id for e in entries]

    before_orders_a = _entry_order_snapshot(book)
    before_orders_b = _entry_order_snapshot(other_book)
    before_version_a = book.version

    # Payload mixes two of book A's ids with book B's entry; book A's third
    # entry is therefore also uncovered, but the cross-book id must be reported.
    submitted = [ids[0], ids[1], foreign_id]
    response = _reorder(u1_s1, book, book.version, submitted)
    assert response.status_code == 400, response.content
    detail = json.loads(response.content)['detail']
    assert str(foreign_id) in detail
    assert str(book.id) in detail

    assert _entry_order_snapshot(book) == before_orders_a
    assert _entry_order_snapshot(other_book) == before_orders_b
    book.refresh_from_db()
    other_book.refresh_from_db()
    assert book.version == before_version_a


def test_reorder_empty_list_only_valid_for_empty_book(space_1, u1_s1):
    user = _user_of(u1_s1)
    book, _ = _make_book(space_1, user, entry_count=0)
    response = _reorder(u1_s1, book, book.version, [])
    assert response.status_code == 200, response.content
    assert json.loads(response.content)['entries'] == []

    book_with_entries, _ = _make_book(space_1, user, entry_count=2, name='non-empty')
    response = _reorder(u1_s1, book_with_entries, book_with_entries.version, [])
    assert response.status_code == 400


# --------------------------------------------------------------------------- #
# Versioned concurrency / stale pages
# --------------------------------------------------------------------------- #

def test_stale_version_conflicts_and_does_not_overwrite_new_order(space_1, u1_s1):
    user = _user_of(u1_s1)
    book, entries = _make_book(space_1, user, entry_count=3)
    ids = [e.id for e in entries]
    base_version = book.version

    # Member A (the owner) reorders to reverse using version base_version.
    first = _reorder(u1_s1, book, base_version, list(reversed(ids)))
    assert first.status_code == 200, first.content
    new_version = json.loads(first.content)['version']
    assert new_version == base_version + 1

    # An old page still holding base_version submits a different order.
    stale = _reorder(u1_s1, book, base_version, ids)
    assert stale.status_code == 409, stale.content
    conflict = json.loads(stale.content)
    assert conflict['code'] == 'version_conflict'
    assert conflict['current_version'] == new_version

    # The newer ordering from the first request remains in place.
    db_ids = list(RecipeBookEntry.objects.filter(book=book).order_by('order', 'pk').values_list('id', flat=True))
    assert db_ids == list(reversed(ids))
    book.refresh_from_db()
    assert book.version == new_version


@pytest.mark.django_db(transaction=True)
def test_two_members_concurrent_reorder_exactly_one_wins(space_1, u1_s1, u2_s1):
    """Two shared members submit different whole-book orders on the same version.

    The conditional version update makes the database serialize the two
    transactions: one request succeeds (200) and advances the version; the
    other receives 409 and its order is not applied.

    Note: the default pytest SQLite configuration uses a shared-cache
    in-memory database (``file:memorydb_*?mode=memory&cache=shared``), whose
    table-level locks reject concurrent writers from threads with
    SQLITE_LOCKED instead of queueing them. On PostgreSQL or a file-based
    SQLite (the supported deployment databases) this test runs for real; the
    same concurrent acceptance scenario is also exercised end-to-end by
    ``scripts/verify_book_reorder.py``.
    """
    from django.db import connections

    db_name = connections['default'].settings_dict.get('NAME', '')
    if connections['default'].vendor == 'sqlite' and 'mode=memory' in str(db_name):
        pytest.skip('Shared-cache in-memory SQLite cannot serialize concurrent writer threads; '
                    'run scripts/verify_book_reorder.py on a file SQLite/PostgreSQL database.')

    user1 = _user_of(u1_s1)
    user2 = _user_of(u2_s1)
    book, entries = _make_book(space_1, user1, entry_count=3)
    book.shared.add(user2)
    book.refresh_from_db()
    base_version = book.version
    ids = [e.id for e in entries]

    order_user1 = list(reversed(ids))          # [3, 2, 1]
    order_user2 = [ids[1], ids[2], ids[0]]     # [2, 3, 1]

    barrier = threading.Barrier(2, timeout=15)
    outcomes = {}

    # Authenticate both clients in the main thread first so the worker
    # threads only issue the concurrent reorder requests (avoids concurrent
    # session-row writes on SQLite).
    client_u1 = APIClient()
    client_u1.force_login(user1)
    client_u2 = APIClient()
    client_u2.force_login(user2)

    def worker(key, client, desired):
        try:
            # Give the per-thread SQLite connection a generous lock wait.
            from django.db import connections

            if connections['default'].vendor == 'sqlite':
                with connections['default'].cursor() as cursor:
                    cursor.execute('PRAGMA busy_timeout = 30000')
            barrier.wait()
            response = client.post(
                reverse(REORDER_URL, kwargs={'pk': book.id}),
                {'version': base_version, 'entries': desired},
                format='json',
            )
            outcomes[key] = (response.status_code, json.loads(response.content))
        except Exception as exc:  # pragma: no cover - surfaced as assertion failure
            outcomes[key] = ('EXC', repr(exc))

    threads = [
        threading.Thread(target=worker, args=('u1', client_u1, order_user1)),
        threading.Thread(target=worker, args=('u2', client_u2, order_user2)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=45)

    assert set(outcomes) == {'u1', 'u2'}, outcomes
    assert not any(code == 'EXC' for code, _ in outcomes.values()), outcomes
    statuses = sorted(code for code, _ in outcomes.values())
    assert statuses == [200, 409], outcomes

    winner_key = next(key for key, (code, _) in outcomes.items() if code == 200)
    winner_payload = outcomes[winner_key][1]
    loser_payload = outcomes[('u2' if winner_key == 'u1' else 'u1')][1]
    assert loser_payload['code'] == 'version_conflict'
    assert loser_payload['current_version'] == base_version + 1
    assert winner_payload['version'] == base_version + 1

    # Exactly the winner's permutation is persisted; version advanced once.
    persisted = list(RecipeBookEntry.objects.filter(book=book).order_by('order', 'pk').values_list('id', flat=True))
    assert persisted == (order_user1 if winner_key == 'u1' else order_user2)
    book.refresh_from_db()
    assert book.version == base_version + 1


# --------------------------------------------------------------------------- #
# Permissions
# --------------------------------------------------------------------------- #

def test_reorder_requires_authentication(a_u, space_1, u1_s1):
    user = _user_of(u1_s1)
    book, entries = _make_book(space_1, user, entry_count=3)
    response = _reorder(a_u, book, book.version, [e.id for e in entries])
    assert response.status_code == 403


def test_reorder_denies_outsider_in_same_space(u1_s1, u2_s1, space_1):
    owner = _user_of(u1_s1)
    outsider = _user_of(u2_s1)
    book, entries = _make_book(space_1, owner, entry_count=3)
    assert not book.shared.filter(pk=outsider.pk).exists()

    before = _entry_order_snapshot(book)
    response = _reorder(u2_s1, book, book.version, [e.id for e in entries])
    assert response.status_code == 403, response.content
    assert _entry_order_snapshot(book) == before


def test_reorder_denies_guest_group_member(g1_s1, u1_s1, space_1):
    owner = _user_of(u1_s1)
    book, entries = _make_book(space_1, owner, entry_count=3)
    response = _reorder(g1_s1, book, book.version, [e.id for e in entries])
    assert response.status_code == 403


def test_reorder_other_space_user_gets_404(u1_s1, u1_s2, space_1):
    owner = _user_of(u1_s1)
    book, entries = _make_book(space_1, owner, entry_count=3)
    # u1_s2 is authenticated against space_2, so the book is outside their space.
    response = _reorder(u1_s2, book, book.version, [e.id for e in entries])
    assert response.status_code == 404


def test_shared_member_can_reorder(u1_s1, u2_s1, space_1):
    owner = _user_of(u1_s1)
    member = _user_of(u2_s1)
    book, entries = _make_book(space_1, owner, entry_count=3)
    book.shared.add(member)

    # The shared member can read the book and its current version.
    detail = json.loads(u2_s1.get(reverse(BOOK_DETAIL_URL, args={book.id})).content)
    assert detail['id'] == book.id

    desired = [entries[2].id, entries[0].id, entries[1].id]
    response = _reorder(u2_s1, book, detail['version'], desired)
    assert response.status_code == 200, response.content
    assert [item['id'] for item in json.loads(response.content)['entries']] == desired


def test_superuser_can_reorder_any_book(space_1, u1_s1):
    owner = _user_of(u1_s1)
    book, entries = _make_book(space_1, owner, entry_count=3)

    super_client = APIClient()
    from django.contrib.auth.models import User as DjangoUser

    admin_user = DjangoUser.objects.create_superuser(
        username=f'super-{uuid.uuid4().hex[:8]}', email='super@example.com', password='password123'
    )
    # Give the superuser an active UserSpace in the book's space so the
    # scope middleware resolves request.space to space_1.
    from cookbook.models import UserSpace

    UserSpace.objects.create(user=admin_user, space=space_1, active=True)
    super_client.force_login(admin_user)

    response = _reorder(super_client, book, book.version, list(reversed([e.id for e in entries])))
    assert response.status_code == 200, response.content


# --------------------------------------------------------------------------- #
# Compatibility route / field aliases
# --------------------------------------------------------------------------- #

def test_entry_scoped_reorder_route_and_field_aliases(space_1, u1_s1):
    user = _user_of(u1_s1)
    book, entries = _make_book(space_1, user, entry_count=3)
    ids = [e.id for e in entries]
    desired = [ids[2], ids[0], ids[1]]

    url = reverse(ENTRY_REORDER_URL)
    response = u1_s1.post(
        url,
        {'book': book.id, 'order_version': book.version, 'entry_ids': desired},
        content_type='application/json',
    )
    assert response.status_code == 200, response.content
    assert [item['id'] for item in json.loads(response.content)['entries']] == desired

    # Missing book id on the entry-scoped route is a 400.
    bad = u1_s1.post(url, {'version': book.version + 1, 'entries': desired}, content_type='application/json')
    assert bad.status_code == 400


def test_book_list_level_reorder_route(space_1, u1_s1):
    """POST /api/recipe-book/reorder/ with the book id in the body also works."""
    user = _user_of(u1_s1)
    book, entries = _make_book(space_1, user, entry_count=3)
    ids = [e.id for e in entries]
    desired = [ids[1], ids[2], ids[0]]

    url = reverse(BOOK_REORDER_LIST_URL)
    response = u1_s1.post(
        url,
        {'book': book.id, 'version': book.version, 'entries': desired},
        content_type='application/json',
    )
    assert response.status_code == 200, response.content
    assert [item['id'] for item in json.loads(response.content)['entries']] == desired

    missing_book = u1_s1.post(
        url, {'version': book.version + 1, 'entries': desired}, content_type='application/json'
    )
    assert missing_book.status_code == 400

    # The bare route must not be swallowed by the book detail route (pk='reorder').
    assert reverse(BOOK_REORDER_LIST_URL) == '/api/recipe-book/reorder/'


# --------------------------------------------------------------------------- #
# Migration: legacy books keep their original (pk / join-time) visible order
# --------------------------------------------------------------------------- #

def test_0244_backfill_preserves_pk_visible_order(space_1, u1_s1):
    user = _user_of(u1_s1)
    book = RecipeBook.objects.create(name='legacy-book', created_by=user, space=space_1)
    legacy_entries = []
    for index in range(3):
        recipe = _make_recipe(space_1, user, name=f'legacy-{index}-{uuid.uuid4().hex[:8]}')
        # Simulate rows as they existed before 0244: the order column holds
        # the default and no manual positions were ever assigned.
        legacy_entries.append(RecipeBookEntry.objects.create(book=book, recipe=recipe, order=0))

    # The migration backfill assigns dense positions in pk order.
    MIGRATION_0244.backfill_entry_order(django_apps, None)

    for rank, entry in enumerate(legacy_entries):
        entry.refresh_from_db()
        assert entry.order == rank

    ordered_ids = list(
        RecipeBookEntry.objects.filter(book=book).order_by('order', 'pk').values_list('id', flat=True)
    )
    assert ordered_ids == [entry.id for entry in legacy_entries]

    # And the API presents the same sequence.
    listing = json.loads(
        u1_s1.get(f'{reverse(ENTRY_LIST_URL)}?book={book.id}').content
    )
    assert [item['id'] for item in listing['results']] == [entry.id for entry in legacy_entries]


def test_new_entry_is_appended_after_existing_manual_order(space_1, u1_s1, recipe_2_s1):
    user = _user_of(u1_s1)
    book, entries = _make_book(space_1, user, entry_count=3)
    # Put the book into a known manual order and advance the version.
    desired = list(reversed([e.id for e in entries]))
    response = _reorder(u1_s1, book, book.version, desired)
    assert response.status_code == 200, response.content

    # Adding a fourth entry through the standard entry API assigns the next
    # position and therefore appears last without touching the reorder endpoint.
    add = u1_s1.post(
        reverse(ENTRY_LIST_URL),
        {'book': book.id, 'recipe': recipe_2_s1.pk},
        content_type='application/json',
    )
    assert add.status_code == 201, add.content
    new_entry_id = json.loads(add.content)['id']

    listing = json.loads(u1_s1.get(f'{reverse(ENTRY_LIST_URL)}?book={book.id}').content)
    assert [item['id'] for item in listing['results']] == desired + [new_entry_id]
    assert listing['results'][-1]['order'] == 3
