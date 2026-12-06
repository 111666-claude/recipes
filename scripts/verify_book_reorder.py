#!/usr/bin/env python3
"""End-to-end verification for versioned whole-book recipe-book reordering.

Runs the exact acceptance scenario from the task against a real database:

  * three entries in one book get an explicit manual order and the list API
    returns them in that order;
  * a reorder payload must cover the current sortable entries exactly once:
    missing ids, unknown ids, cross-book ids and duplicate ids are rejected
    with HTTP 400 and leave every order/version untouched (no partial write);
  * a stale book version is rejected with HTTP 409 and the newer order wins;
  * two members (owner + shared member) reorder concurrently from the same
    version through real HTTP requests in two threads -- exactly one request
    succeeds (200) and the other gets a version conflict (409);
  * permission boundaries: anonymous -> 403, unrelated same-space member -> 403,
    guest -> 403, other-space user -> 404, shared member -> 200;
  * the 0244 data migration backfills positions in the old ``pk`` order so
    legacy books keep their visible order;
  * the entry-scoped alias route ``POST /api/recipe-book-entry/reorder/`` and
    the ``order_version`` / ``entry_ids`` field aliases work.

Default database is a fresh temporary file-based SQLite database (the shared
in-memory SQLite used by the pytest defaults cannot serialize concurrent
writer threads). For PostgreSQL run e.g.::

    TEST_DATABASE_URL=postgres://postgres:postgres@127.0.0.1:5432/tandoor14 \\
        python scripts/verify_book_reorder.py

Exit code 0 means every assertion passed.
"""

import importlib
import os
import shutil
import sys
import tempfile
import threading
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'recipes.test_settings')

import django  # noqa: E402

django.setup()

from django.apps import apps  # noqa: E402
from django.conf import settings  # noqa: E402
from django.core.management import call_command  # noqa: E402
from django.contrib.auth.models import Group, User  # noqa: E402
from django.urls import reverse  # noqa: E402
from django_scopes import scopes_disabled  # noqa: E402
from rest_framework.test import APIClient  # noqa: E402

from cookbook.models import Recipe, RecipeBook, RecipeBookEntry, Space, UserSpace  # noqa: E402

MIGRATION_0244 = importlib.import_module('cookbook.migrations.0244_recipebook_manual_order')

# The DRF OAuth2 authenticator builds an absolute URI while authenticating the
# test client's ``testserver`` host; standalone scripts do not get the test
# runner's automatic ALLOWED_HOSTS entry. This is a local verification script.
settings.ALLOWED_HOSTS = ['*']

FAILURES: list[str] = []
CHECKS = 0

# Standalone script: disable django-scopes for the whole main thread while the
# setup/assertion ORM calls run (API requests re-activate the space scope via
# ScopeMiddleware). Keep the context manager alive for the process lifetime.
_SCOPE_CM = scopes_disabled()
_SCOPE_CM.__enter__()

_TMP_DIR = None
_PG_URL = os.getenv('TEST_DATABASE_URL', '').startswith('postgres')
if not _PG_URL:
    _TMP_DIR = tempfile.mkdtemp(prefix='uid14-book-reorder-')
    settings.DATABASES['default']['NAME'] = os.path.join(_TMP_DIR, 'verify.db')


def check(name: str, condition: bool, detail: str = '') -> None:
    global CHECKS
    CHECKS += 1
    print(f'  [{"PASS" if condition else "FAIL"}] {name}' + (f' -- {detail}' if detail and not condition else ''))
    if not condition:
        FAILURES.append(f'{name}: {detail}')


def section(title: str) -> None:
    print(f'\n== {title} ==')


def make_user(username: str, space: Space, group: str = 'user') -> User:
    user = User.objects.create_user(username=f'{username}-{uuid.uuid4().hex[:8]}', password='password123')
    user_space = UserSpace.objects.create(user=user, space=space, active=True)
    group_obj, _ = Group.objects.get_or_create(name=group)
    user_space.groups.add(group_obj)
    return user


def make_recipe(space: Space, user: User, label: str) -> Recipe:
    return Recipe.objects.create(
        name=f'{label}-{uuid.uuid4().hex[:8]}',
        waiting_time=5,
        working_time=5,
        servings=2,
        created_by=user,
        space=space,
        internal=True,
    )


def make_book(space: Space, owner: User, count: int, name: str):
    book = RecipeBook.objects.create(name=name, created_by=owner, space=space)
    entries = []
    for i in range(count):
        recipe = make_recipe(space, owner, f'{name}-r{i}')
        entries.append(RecipeBookEntry.objects.create(book=book, recipe=recipe, order=i))
    book.refresh_from_db()
    return book, entries


def post_reorder(client: APIClient, book_id: int, version: int, entry_ids, route: str = 'api:recipebook-reorder',
                 url_kwargs=None, body_extra=None):
    url = reverse(route, kwargs=url_kwargs or {'pk': book_id})
    body = {'version': version, 'entries': list(entry_ids)}
    if body_extra:
        body.update(body_extra)
    return client.post(url, body, format='json')


def db_order(book_id: int):
    return list(
        RecipeBookEntry.objects.filter(book_id=book_id).order_by('order', 'pk').values_list('id', flat=True)
    )


def main() -> int:
    print('Running migrations on', settings.DATABASES['default']['NAME'])
    call_command('migrate', verbosity=0, run_syncdb=False)

    space = Space.objects.create(name='verify-space')
    space_2 = Space.objects.create(name='verify-space-2')
    owner = make_user('owner', space)
    member = make_user('member', space)
    outsider = make_user('outsider', space)
    other_space_user = make_user('other-space', space_2)

    owner_client = APIClient()
    owner_client.force_login(owner)
    member_client = APIClient()
    member_client.force_login(member)
    outsider_client = APIClient()
    outsider_client.force_login(outsider)
    other_space_client = APIClient()
    other_space_client.force_login(other_space_user)
    anon_client = APIClient()

    # ------------------------------------------------------------------ #
    section('1. Three entries: explicit manual order is applied and read back')
    book, entries = make_book(space, owner, 3, 'chapter-book')
    ids = [e.id for e in entries]
    base_version = book.version
    check('initial visible order is insertion order', db_order(book.id) == ids, f'{db_order(book.id)} != {ids}')

    desired = list(reversed(ids))
    r = post_reorder(owner_client, book.id, base_version, desired)
    check('reorder returns 200', r.status_code == 200, f'{r.status_code} {r.content[:300]!r}')
    body = r.json() if r.status_code == 200 else {}
    check('response reports new version', body.get('version') == base_version + 1, f'body={body}')
    check('response entries carry positions',
          [(e['id'], e['order']) for e in body.get('entries', [])] == [(desired[i], i) for i in range(3)],
          f'body={body}')
    check('database order matches requested order', db_order(book.id) == desired, f'{db_order(book.id)}')

    listing = owner_client.get(f"{reverse('api:recipebookentry-list')}?book={book.id}&limit=50")
    listing_json = listing.json() if listing.status_code == 200 else {}
    list_ids = [item['id'] for item in listing_json.get('results', [])]
    check('entry list API follows manual order', listing.status_code == 200 and list_ids == desired,
          f'status={listing.status_code} body={listing.content[:300]!r}')
    check('entry list exposes order positions',
          [item['order'] for item in listing_json.get('results', [])] == [0, 1, 2],
          f'body={listing.content[:300]!r}')

    # ------------------------------------------------------------------ #
    section('2. Exact-cover validation: all malformed requests rejected, no partial write')
    book.refresh_from_db()
    current_version = book.version
    before_order = db_order(book.id)

    r = post_reorder(owner_client, book.id, current_version, [desired[0], desired[1]])
    check('missing entry -> 400', r.status_code == 400, f'{r.status_code} {r.content[:200]!r}')
    check('missing-entry rejection leaves order untouched', db_order(book.id) == before_order)
    book.refresh_from_db()
    check('missing-entry rejection leaves version untouched', book.version == current_version)

    r = post_reorder(owner_client, book.id, current_version, [*desired, 9_999_999])
    check('unknown id -> 400', r.status_code == 400, f'{r.status_code} {r.content[:200]!r}')
    check('unknown-id rejection leaves order untouched', db_order(book.id) == before_order)

    r = post_reorder(owner_client, book.id, current_version, [desired[0], desired[1], desired[0], desired[2]])
    check('duplicate id -> 400', r.status_code == 400, f'{r.status_code} {r.content[:200]!r}')
    check('duplicate rejection leaves order untouched', db_order(book.id) == before_order)

    other_book, other_entries = make_book(space, owner, 1, 'external-book')
    foreign_id = other_entries[0].id
    other_before = db_order(other_book.id)
    cross_payload = [desired[0], desired[1], foreign_id]
    r = post_reorder(owner_client, book.id, current_version, cross_payload)
    check('cross-book id -> 400', r.status_code == 400, f'{r.status_code} {r.content[:200]!r}')
    check('cross-book error names the foreign id', str(foreign_id) in r.json().get('detail', ''), r.content.decode())
    check('cross-book rejection leaves target book order', db_order(book.id) == before_order)
    check('cross-book rejection leaves foreign book order', db_order(other_book.id) == other_before)

    # ------------------------------------------------------------------ #
    section('3. Stale version (old page) is a conflict and cannot overwrite new order')
    v = book.version
    newest = [ids[1], ids[2], ids[0]]
    r = post_reorder(owner_client, book.id, v, newest)
    check('current-version reorder -> 200', r.status_code == 200, f'{r.status_code} {r.content[:200]!r}')
    new_version = r.json()['version']

    stale_order = list(reversed(newest))
    r = post_reorder(owner_client, book.id, v, stale_order)
    check('stale version -> 409', r.status_code == 409, f'{r.status_code} {r.content[:200]!r}')
    check('conflict payload carries code/current_version',
          r.json().get('code') == 'version_conflict' and r.json().get('current_version') == new_version,
          r.content.decode())
    check('newer order still in place after stale submission', db_order(book.id) == newest, f'{db_order(book.id)}')
    book.refresh_from_db()
    check('version advanced exactly once', book.version == new_version)

    # ------------------------------------------------------------------ #
    section('4. Two members concurrently reorder the same book on one version')
    conc_book, conc_entries = make_book(space, owner, 3, 'concurrent-book')
    conc_book.shared.add(member)
    conc_book.refresh_from_db()
    cv = conc_book.version
    cids = [e.id for e in conc_entries]
    order_owner = list(reversed(cids))
    order_member = [cids[1], cids[2], cids[0]]

    barrier = threading.Barrier(2, timeout=20)
    outcomes = {}

    def concurrent_worker(key: str, client: APIClient, wanted: list[int]):
        try:
            from django.db import connections

            if connections['default'].vendor == 'sqlite':
                with connections['default'].cursor() as cursor:
                    cursor.execute('PRAGMA busy_timeout = 30000')
            barrier.wait()
            resp = client.post(
                reverse('api:recipebook-reorder', kwargs={'pk': conc_book.id}),
                {'version': cv, 'entries': wanted},
                format='json',
            )
            outcomes[key] = (resp.status_code, resp.json())
        except Exception as exc:  # pragma: no cover - reported below
            outcomes[key] = ('EXC', repr(exc))

    t1 = threading.Thread(target=concurrent_worker, args=('owner', owner_client, order_owner))
    t2 = threading.Thread(target=concurrent_worker, args=('member', member_client, order_member))
    t1.start()
    t2.start()
    t1.join(timeout=45)
    t2.join(timeout=45)

    check('both concurrent requests returned', set(outcomes) == {'owner', 'member'}, str(outcomes))
    codes = sorted(code for code, _ in outcomes.values() if isinstance(code, int))
    check('exactly one 200 and one 409', codes == [200, 409], str(outcomes))
    if codes == [200, 409]:
        winner = next(k for k, (code, _) in outcomes.items() if code == 200)
        loser = next(k for k, (code, _) in outcomes.items() if code == 409)
        check('loser received version_conflict', outcomes[loser][1].get('code') == 'version_conflict', str(outcomes))
        persisted = db_order(conc_book.id)
        check('winner order is persisted', persisted == (order_owner if winner == 'owner' else order_member),
              f'winner={winner} persisted={persisted}')
        conc_book.refresh_from_db()
        check('version advanced exactly once under concurrency', conc_book.version == cv + 1,
              f'version={conc_book.version} expected={cv + 1}')

    # ------------------------------------------------------------------ #
    section('5. Permissions: only editors of the book may reorder')
    perm_book, perm_entries = make_book(space, owner, 3, 'permission-book')
    pids = [e.id for e in perm_entries]
    pv = perm_book.version

    r = post_reorder(anon_client, perm_book.id, pv, pids)
    check('anonymous -> 403', r.status_code == 403, f'{r.status_code}')

    r = post_reorder(outsider_client, perm_book.id, pv, pids)
    check('unrelated same-space member -> 403', r.status_code == 403, f'{r.status_code} {r.content[:200]!r}')
    check('denied permission request writes nothing', db_order(perm_book.id) == pids)

    r = post_reorder(other_space_client, perm_book.id, pv, pids)
    check('other-space user -> 404', r.status_code == 404, f'{r.status_code}')

    perm_book.shared.add(member)
    perm_book.refresh_from_db()
    r = post_reorder(member_client, perm_book.id, perm_book.version, list(reversed(pids)))
    check('shared member -> 200', r.status_code == 200, f'{r.status_code} {r.content[:200]!r}')

    guest = make_user('guest', space, group='guest')
    guest_client = APIClient()
    guest_client.force_login(guest)
    r = post_reorder(guest_client, perm_book.id, perm_book.version, pids)
    check('guest group member -> 403', r.status_code == 403, f'{r.status_code}')

    # ------------------------------------------------------------------ #
    section('6. Compatibility route and field aliases')
    alias_book, alias_entries = make_book(space, owner, 3, 'alias-book')
    aids = [e.id for e in alias_entries]
    alias_desired = [aids[2], aids[0], aids[1]]
    r = owner_client.post(
        reverse('api:recipebookentry-reorder'),
        {'book': alias_book.id, 'order_version': alias_book.version, 'entry_ids': alias_desired},
        format='json',
    )
    check('entry-scoped alias route + aliased fields -> 200', r.status_code == 200,
          f'{r.status_code} {r.content[:200]!r}')
    check('alias route applied order', db_order(alias_book.id) == alias_desired)

    bare_book, bare_entries = make_book(space, owner, 3, 'bare-route-book')
    bare_ids = [e.id for e in bare_entries]
    bare_desired = [bare_ids[2], bare_ids[1], bare_ids[0]]
    r = owner_client.post(
        reverse('api:recipebook-reorder-list'),
        {'book': bare_book.id, 'version': bare_book.version, 'entries': bare_desired},
        format='json',
    )
    check('book list-level route /api/recipe-book/reorder/ -> 200', r.status_code == 200,
          f'{r.status_code} {r.content[:200]!r}')
    check('book list-level route applied order', db_order(bare_book.id) == bare_desired)

    # ------------------------------------------------------------------ #
    section('7. Migration backfill preserves the old pk visible order')
    legacy_book = RecipeBook.objects.create(name='legacy-book', created_by=owner, space=space)
    legacy_entries = []
    for i in range(3):
        recipe = make_recipe(space, owner, f'legacy-{i}')
        legacy_entries.append(RecipeBookEntry.objects.create(book=legacy_book, recipe=recipe, order=0))
    MIGRATION_0244.backfill_entry_order(apps, None)
    legacy_ok = all(RecipeBookEntry.objects.get(pk=e.pk).order == i for i, e in enumerate(legacy_entries))
    check('backfill assigns dense pk-rank positions', legacy_ok)
    legacy_listing = owner_client.get(
        f"{reverse('api:recipebookentry-list')}?book={legacy_book.id}")
    legacy_list_json = legacy_listing.json() if legacy_listing.status_code == 200 else {}
    check('backfilled API order equals insertion order',
          [item['id'] for item in legacy_list_json.get('results', [])] == [e.id for e in legacy_entries],
          f'status={legacy_listing.status_code} body={legacy_listing.content[:300]!r}')

    # ------------------------------------------------------------------ #
    print(f'\n{CHECKS - len(FAILURES)}/{CHECKS} checks passed.')
    if FAILURES:
        print('FAILURES:')
        for failure in FAILURES:
            print('  -', failure)
        return 1
    print('ALL ACCEPTANCE CHECKS PASSED')
    return 0


if __name__ == '__main__':
    exit_code = 1
    try:
        exit_code = main()
    finally:
        if _TMP_DIR and os.environ.get('KEEP_DB') != '1':
            shutil.rmtree(_TMP_DIR, ignore_errors=True)
    sys.exit(exit_code)
