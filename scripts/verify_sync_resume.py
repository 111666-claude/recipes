#!/usr/bin/env python3
"""End-to-end verification for versioned Storage/Sync diff preview + resume.

This is the acceptance check for the sync hardening task. It drives the REAL
Django/DRF stack (real migrations, real HTTP routing and permissions) against a
*local fake cloud drive*: a directory that acts as the cloud and ships a
``cloud-manifest.json`` listing files with stable identities and revision
markers. The remote source factory of ``cookbook.helper.sync_engine`` is
swapped for the fake drive; the engine, checkpointing, transactions, API
views, permissions and serializers are all production code.

Scenarios checked:

  1. Two manifest rounds on one monitor:
       round 1: soup/bread/cake all revision r1 -> preview classifies all as
                ``new``; confirm apply publishes exactly three recipes with
                their revision markers; repeating apply creates no duplicates.
       round 2: soup stays r1 (unchanged); bread moves to r2 with no local
                edit (updated); cake moves to r2 AND the local recipe was
                edited (conflict); salad appears as new.
       Applying while a conflict is pending -> HTTP 409 with the conflict
       list and zero new records. The user decides ``keep_local`` for cake;
       apply then keeps the edited local recipe and its r1 marker, advances
       bread to r2 and creates salad. A third preview no longer re-flags the
       adjudicated cake.
  2. Mid-transfer disconnect on a second monitor with five files: the fetch of
     file 3 raises a simulated connection reset. The first apply returns
     ``interrupted`` with files 1-2 published, file 3 failed (checkpoint +
     error) and files 4-5 pending; exactly two recipes exist and no record
     exists for the unfinished files (no half-imported records). Resuming
     applies the remaining files; the run completes with exactly five recipes
     (one per external identity); a further retry changes nothing.
  3. Revision pinning: a manifest revision change between preview and apply
     is rejected with HTTP 409 ``preview_revision_stale``.
  4. Space permissions: anonymous/guest/plain-user -> 403, admin of another
     space -> 404, space admin -> 201/200.
  5. Local storage containment (LOCAL_STORAGE_PATHS) rejects manifest paths
     escaping the sync root; the sync engine performs no raw outbound HTTP
     and the cloud providers keep using the SSRF-hardened safe_request path.

Default database is a fresh temporary file-based SQLite database. Exit code 0
means every assertion passed. Set ``KEEP_TMP=1`` to retain the temp directory.
"""

import json
import os
import shutil
import sys
import tempfile
import uuid
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'recipes.test_settings')

import django  # noqa: E402

django.setup()

from django.conf import settings  # noqa: E402
from django.contrib.auth.models import Group, User  # noqa: E402
from django.core.management import call_command  # noqa: E402
from django.db import connections  # noqa: E402
from django.urls import reverse  # noqa: E402
from django_scopes import scopes_disabled  # noqa: E402
from rest_framework.test import APIClient  # noqa: E402

from cookbook.helper import sync_engine  # noqa: E402
from cookbook.models import (  # noqa: E402
    Recipe, Space, Storage, Sync, SyncFileState, SyncPreview,
    SyncPreviewItem, SyncLog, UserSpace,
)

# The DRF OAuth2 authenticator builds an absolute URI while authenticating the
# test client's ``testserver`` host; standalone scripts do not get the test
# runner's automatic ALLOWED_HOSTS entry. Local verification script only.
settings.ALLOWED_HOSTS = ['*']

FAILURES: list[str] = []
CHECKS = 0

# Standalone script: disable django-scopes for the main thread while setup and
# assertion ORM calls run. API requests re-activate the space scope through
# ScopeMiddleware; the engine also filters explicitly by space everywhere.
_SCOPE_CM = scopes_disabled()
_SCOPE_CM.__enter__()

_TMP_DIR = tempfile.mkdtemp(prefix='uid31-sync-verify-')
settings.DATABASES['default']['NAME'] = os.path.join(_TMP_DIR, 'verify.db')
_CLOUD_BASE = Path(_TMP_DIR) / 'clouds'
_STAGING_ROOT = Path(_TMP_DIR) / 'staging'
_CLOUD_BASE.mkdir(parents=True, exist_ok=True)
_STAGING_ROOT.mkdir(parents=True, exist_ok=True)
# Every fake cloud root lives under _CLOUD_BASE, which is the only allowed
# local storage root for this verification run.
settings.LOCAL_STORAGE_PATHS = [str(_CLOUD_BASE)]
settings.SYNC_STAGING_ROOT = str(_STAGING_ROOT)


def check(name: str, condition: bool, detail: str = '') -> None:
    global CHECKS
    CHECKS += 1
    print(f'  [{"PASS" if condition else "FAIL"}] {name}' + (f' -- {detail}' if detail and not condition else ''))
    if not condition:
        FAILURES.append(f'{name}: {detail}')


def section(title: str) -> None:
    print(f'\n== {title} ==')


def make_user(username: str, space: Space, group: str = 'admin') -> User:
    user = User.objects.create_user(username=f'{username}-{uuid.uuid4().hex[:8]}', password='password123')
    user_space = UserSpace.objects.create(user=user, space=space, active=True)
    group_obj, _ = Group.objects.get_or_create(name=group)
    user_space.groups.add(group_obj)
    return user


def make_client(user: User | None = None) -> APIClient:
    client = APIClient()
    if user is not None:
        client.force_login(user)
    return client


def cloud_file(file_id: str, path: str, rev: str, content: str, name: str | None = None) -> dict:
    return {'id': file_id, 'path': path, 'rev': rev, 'content': content,
            'name': name or Path(path).stem}


def round_one_files() -> list[dict]:
    return [
        cloud_file('cloud-soup', 'soup.pdf', 'rev-1', 'SOUP-R1', 'Tomato Soup'),
        cloud_file('cloud-bread', 'bread.pdf', 'rev-1', 'BREAD-R1', 'Bread'),
        cloud_file('cloud-cake', 'cake.pdf', 'rev-1', 'CAKE-R1', 'Cake'),
    ]


class FakeCloudDrive(sync_engine.LocalDriveSource):
    """Local directory fake cloud with a manifest and disconnect injection."""

    def __init__(self, sync, root: Path, files: list[dict], fail_identity: str | None = None, fail_times: int = 0):
        self._fake_root = root
        self._fake_files = files
        self.fail_identity = fail_identity
        self.fail_times_left = fail_times
        self.fetched: list[str] = []
        self.sync = sync
        self.root = str(root)
        self._write_manifest()

    def _write_manifest(self) -> None:
        self._fake_root.mkdir(parents=True, exist_ok=True)
        manifest = []
        for spec in self._fake_files:
            target = self._fake_root / spec['path']
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(spec['content'], encoding='utf-8')
            manifest.append({
                'id': spec['id'],
                'path': spec['path'],
                'name': spec['name'],
                'revision': spec['rev'],
                'size': target.stat().st_size,
            })
        (self._fake_root / 'cloud-manifest.json').write_text(json.dumps({'files': manifest}), encoding='utf-8')

    def update_round(self, files: list[dict]) -> None:
        self._fake_files = files
        self._write_manifest()

    def fetch(self, entry, dest_path) -> None:
        self.fetched.append(entry.identity)
        if self.fail_identity == entry.identity and self.fail_times_left > 0:
            self.fail_times_left -= 1
            Path(dest_path).write_bytes(b'partial-transfer-bytes')
            raise sync_engine.SyncConnectionError(f'simulated connection reset while fetching {entry.identity}')
        with open(entry.path, 'rb') as src, open(dest_path, 'wb') as dst:
            dst.write(src.read())


def make_monitor(space: Space, owner: User, name: str, root: Path) -> tuple[Sync, Storage]:
    storage = Storage.objects.create(
        name=f'Fake Cloud {name}', method=Storage.LOCAL,
        created_by=owner, space=space, path=str(root),
    )
    sync = Sync.objects.create(storage=storage, path=str(root), space=space, active=True)
    return sync, storage


def post_preview(client: APIClient, sync_id: int):
    return client.post(reverse('api:sync-preview', args=[sync_id]), {}, format='json')


def post_apply(client: APIClient, preview_id: int, decisions=None):
    body = {'decisions': decisions} if decisions is not None else {}
    return client.post(reverse('api:syncpreview-apply', args=[preview_id]), body, format='json')


def post_decide(client: APIClient, preview_id: int, decisions):
    return client.post(reverse('api:syncpreview-decide', args=[preview_id]),
                       {'decisions': decisions}, format='json')


def item_map(preview_json: dict) -> dict[str, dict]:
    return {item['identity']: item for item in preview_json['items']}


def main() -> int:
    print('Running migrations on', settings.DATABASES['default']['NAME'])
    call_command('migrate', verbosity=0, run_syncdb=False)

    space = Space.objects.create(name='verify-sync-space')
    space_2 = Space.objects.create(name='verify-sync-other-space')
    owner = make_user('owner', space, 'admin')
    plain_user = make_user('editor', space, 'user')
    guest = make_user('guest', space, 'guest')
    other_admin = make_user('other-admin', space_2, 'admin')

    owner_client = make_client(owner)
    user_client = make_client(plain_user)
    guest_client = make_client(guest)
    other_client = make_client(other_admin)
    anon_client = make_client()

    # Dispatch the engine's source factory to the fake drives per monitor.
    drives: dict[int, FakeCloudDrive] = {}
    original_factory = sync_engine.get_remote_source

    def factory(sync: Sync):
        return drives[sync.id]

    sync_engine.get_remote_source = factory

    # ------------------------------------------------------------------ #
    section('1. Round 1 manifest: three new files -> preview -> apply')
    root1 = _CLOUD_BASE / 'round-one'
    sync1, storage1 = make_monitor(space, owner, 'round1', root1)
    round1 = [
        cloud_file('cloud-soup', 'soup.pdf', 'rev-1', 'SOUP-R1', 'Tomato Soup'),
        cloud_file('cloud-bread', 'bread.pdf', 'rev-1', 'BREAD-R1', 'Bread'),
        cloud_file('cloud-cake', 'cake.pdf', 'rev-1', 'CAKE-R1', 'Cake'),
    ]
    drives[sync1.id] = FakeCloudDrive(sync1, root1, round1)

    r = post_preview(owner_client, sync1.id)
    check('POST /api/sync/{id}/preview/ -> 201', r.status_code == 201, f'{r.status_code} {r.content[:300]!r}')
    preview1 = r.json() if r.status_code == 201 else {}
    check('preview classifies 3 files as new',
          preview1.get('count_new') == 3 and preview1.get('count_conflict') == 0, f'body={preview1}')
    m1 = item_map(preview1)
    check('preview rows carry identity + revision markers',
          all(m1[k]['remote_revision'] == 'rev-1' and m1[k]['change_type'] == 'new' for k in m1)
          and set(m1) == {'cloud-soup', 'cloud-bread', 'cloud-cake'}, f'map={m1}')

    r = owner_client.get(f"{reverse('api:syncpreview-list')}?sync={sync1.id}")
    check('preview list is queryable by sync -> 200 count=1',
          r.status_code == 200 and r.json().get('count') == 1, f'{r.status_code} {r.content[:200]!r}')
    r = owner_client.get(reverse('api:syncpreview-detail', args=[preview1['id']]))
    check('preview detail returns the three items', r.status_code == 200 and len(r.json().get('items', [])) == 3,
          f'{r.status_code} {r.content[:200]!r}')

    r = post_apply(owner_client, preview1['id'])
    check('apply round 1 -> 200 completed', r.status_code == 200 and r.json().get('status') == SyncPreview.COMPLETED,
          f'{r.status_code} {r.content[:400]!r}')
    check('all three items published',
          {i['apply_state'] for i in r.json().get('items', [])} == {'published'})
    recipes_r1 = list(Recipe.objects.filter(space=space, storage=storage1))
    check('exactly three recipes created with revisions',
          len(recipes_r1) == 3 and {x.file_uid: x.synced_file_revision for x in recipes_r1} ==
          {'cloud-soup': 'rev-1', 'cloud-bread': 'rev-1', 'cloud-cake': 'rev-1'},
          f'recipes={[(x.file_uid, x.synced_file_revision) for x in recipes_r1]}')
    check('three durable cursor rows written', SyncFileState.objects.filter(sync=sync1).count() == 3)
    sync1.refresh_from_db()
    check('monitor last_checked advanced', sync1.last_checked is not None)

    r = post_apply(owner_client, preview1['id'])
    check('retry apply is idempotent -> completed',
          r.status_code == 200 and r.json().get('status') == SyncPreview.COMPLETED,
          f'{r.status_code} {r.content[:300]!r}')
    check('retry created no duplicate recipes',
          Recipe.objects.filter(space=space, storage=storage1).count() == 3
          and len(set(Recipe.objects.filter(storage=storage1).values_list('file_uid', flat=True))) == 3)

    # ------------------------------------------------------------------ #
    section('2. Round 2 manifest: unchanged / remote-updated / conflict / new')
    drives[sync1.id].update_round([
        cloud_file('cloud-soup', 'soup.pdf', 'rev-1', 'SOUP-R1', 'Tomato Soup'),
        cloud_file('cloud-bread', 'bread.pdf', 'rev-2', 'BREAD-R2-CHANGED', 'Bread'),
        cloud_file('cloud-cake', 'cake.pdf', 'rev-2', 'CAKE-R2-CHANGED', 'Cake'),
        cloud_file('cloud-salad', 'salad.pdf', 'rev-1', 'SALAD-R1', 'Salad'),
    ])

    # The user edits the cake recipe locally after round 1.
    cake = Recipe.objects.get(file_uid='cloud-cake', space=space)
    cake.name = 'Cake - 本地刚改过的版本'
    cake.description = 'local decoration notes'
    cake.save()
    cake_local_updated = cake.updated_at

    r = post_preview(owner_client, sync1.id)
    check('round 2 preview -> 201', r.status_code == 201, f'{r.status_code} {r.content[:400]!r}')
    preview2 = r.json()
    count_keys = ('count_new', 'count_unchanged', 'count_updated', 'count_conflict')
    counts2 = {k: preview2.get(k) for k in count_keys}
    check('classification counts new=1 unchanged=1 updated=1 conflict=1',
          tuple(counts2[k] for k in count_keys) == (1, 1, 1, 1),
          f'counts={counts2}')
    m2 = item_map(preview2)
    check('soup unchanged at rev-1', m2['cloud-soup']['change_type'] == 'unchanged')
    check('bread remote-updated, local clean',
          m2['cloud-bread']['change_type'] == 'updated' and m2['cloud-bread']['local_dirty'] is False)
    check('cake conflict with dirty local marker and rev-1 baseline',
          m2['cloud-cake']['change_type'] == 'conflict' and m2['cloud-cake']['local_dirty'] is True
          and m2['cloud-cake']['local_revision'] == 'rev-1')
    check('salad detected as new', m2['cloud-salad']['change_type'] == 'new')

    r = post_apply(owner_client, preview2['id'])
    check('apply with unresolved conflict -> 409', r.status_code == 409, f'{r.status_code} {r.content[:300]!r}')
    check('409 payload names the cake conflict',
          r.json().get('code') == 'unresolved_conflicts'
          and [c['identity'] for c in r.json().get('conflicts', [])] == ['cloud-cake'], r.content.decode()[:300])
    check('gated apply published nothing (still 3 recipes, no salad)',
          Recipe.objects.filter(space=space, storage=storage1).count() == 3
          and not Recipe.objects.filter(file_uid='cloud-salad').exists())

    cake_item_id = m2['cloud-cake']['id']
    r = post_decide(owner_client, preview2['id'], [{'item': cake_item_id, 'decision': 'keep_local'}])
    check('decide keep_local -> 200', r.status_code == 200 and item_map(r.json())['cloud-cake']['decision'] == 'keep_local',
          f'{r.status_code} {r.content[:300]!r}')
    r = post_decide(owner_client, preview2['id'], [{'item': cake_item_id, 'decision': 'destroy'}])
    check('invalid decision -> 400', r.status_code == 400, f'{r.status_code}')
    r = post_decide(owner_client, preview2['id'], {'999999': 'keep_remote'})
    check('decision for foreign item -> 400', r.status_code == 400, f'{r.status_code}')

    r = post_apply(owner_client, preview2['id'])
    check('apply after decision -> 200 completed',
          r.status_code == 200 and r.json().get('status') == SyncPreview.COMPLETED, f'{r.status_code} {r.content[:500]!r}')
    m2_after = item_map(r.json())
    check('salad + bread published, cake skipped (local kept)',
          m2_after['cloud-salad']['apply_state'] == 'published'
          and m2_after['cloud-bread']['apply_state'] == 'published'
          and m2_after['cloud-cake']['apply_state'] == 'skipped', str({k: v['apply_state'] for k, v in m2_after.items()}))

    bread = Recipe.objects.get(file_uid='cloud-bread', space=space)
    cake = Recipe.objects.get(file_uid='cloud-cake', space=space)
    salad = Recipe.objects.get(file_uid='cloud-salad', space=space)
    check('bread advanced to remote rev-2', bread.synced_file_revision == 'rev-2')
    check('cake keeps the locally edited version and rev-1 marker',
          cake.name == 'Cake - 本地刚改过的版本' and cake.description == 'local decoration notes'
          and cake.synced_file_revision == 'rev-1', f'name={cake.name!r} rev={cake.synced_file_revision!r}')
    check('salad recipe created with manifest name', salad.name == 'Salad')
    cake_cursor = SyncFileState.objects.get(sync=sync1, identity='cloud-cake')
    check('keep_local decision recorded as resolved rev-2',
          cake_cursor.resolved_remote_revision == 'rev-2' and cake_cursor.synced_revision == 'rev-1')
    check('local baseline timestamp predates the local edit',
          cake_cursor.synced_local_updated_at is not None and cake_cursor.synced_local_updated_at != cake_local_updated)
    check('round 2 ended with exactly 4 recipes', Recipe.objects.filter(space=space, storage=storage1).count() == 4)

    r = post_preview(owner_client, sync1.id)
    m3 = item_map(r.json())
    check('third preview: adjudicated cake no longer conflicts (all unchanged)',
          r.status_code == 201 and all(v['change_type'] == 'unchanged' for v in m3.values()),
          str({k: v['change_type'] for k, v in m3.items()}))

    # ------------------------------------------------------------------ #
    section('3. Mid-transfer disconnect: checkpointed progress + resume')
    root2 = _CLOUD_BASE / 'disconnect-round'
    sync2, storage2 = make_monitor(space, owner, 'disconnect', root2)
    five_files = [cloud_file(f'd-{i}', f'dir/file-{i}.pdf', 'rev-1', f'CONTENT-{i}', f'File {i}')
                  for i in range(1, 6)]
    drives[sync2.id] = FakeCloudDrive(sync2, root2, five_files, fail_identity='d-3', fail_times=1)

    r = post_preview(owner_client, sync2.id)
    check('disconnect scenario preview -> 201 with 5 new', r.status_code == 201 and r.json()['count_new'] == 5,
          f'{r.status_code} {r.content[:300]!r}')
    preview_dc = r.json()['id']

    r = post_apply(owner_client, preview_dc)
    check('first apply returns 200 with interrupted status',
          r.status_code == 200 and r.json().get('status') == SyncPreview.INTERRUPTED,
          f'{r.status_code} {r.content[:500]!r}')
    dc_states = {i['identity']: i['apply_state'] for i in r.json()['items']}
    check('checkpoint states: 1-2 published, 3 failed, 4-5 pending',
          dc_states == {'d-1': 'published', 'd-2': 'published', 'd-3': 'failed',
                        'd-4': 'pending', 'd-5': 'pending'}, str(dc_states))
    d3 = next(i for i in r.json()['items'] if i['identity'] == 'd-3')
    check('failed item records connection error and one attempt',
          'connection_interrupted' in d3['error'] and d3['attempts'] == 1, d3.get('error', ''))

    check('no half-imported records: only d-1/d-2 recipes exist',
          Recipe.objects.filter(space=space, storage=storage2).count() == 2
          and not Recipe.objects.filter(storage=storage2, file_uid__in=['d-3', 'd-4', 'd-5']).exists())
    check('checkpoint rows persisted in DB',
          SyncPreviewItem.objects.get(preview_id=preview_dc, identity='d-3').apply_state == 'failed'
          and SyncPreviewItem.objects.get(preview_id=preview_dc, identity='d-4').apply_state == 'pending')

    r = owner_client.get(reverse('api:syncpreview-detail', args=[preview_dc]))
    check('progress is queryable after the failure',
          r.status_code == 200 and r.json()['status'] == SyncPreview.INTERRUPTED
          and r.json()['applied_count'] == 2 and r.json()['failed_count'] == 1, r.content[:300].decode())

    r = post_apply(owner_client, preview_dc)
    check('resume apply -> 200 completed',
          r.status_code == 200 and r.json().get('status') == SyncPreview.COMPLETED,
          f'{r.status_code} {r.content[:600]!r}')
    resumed_states = {i['identity']: i['apply_state'] for i in r.json()['items']}
    check('resume publishes every remaining file', all(s == 'published' for s in resumed_states.values()),
          str(resumed_states))
    d3_after = next(i for i in r.json()['items'] if i['identity'] == 'd-3')
    check('failed file retried exactly once more (attempts=2)', d3_after['attempts'] == 2)

    dc_recipes = list(Recipe.objects.filter(space=space, storage=storage2))
    uids = sorted(x.file_uid for x in dc_recipes)
    check('all five recipes exist with unique external identities',
          len(dc_recipes) == 5 and uids == [f'd-{i}' for i in range(1, 6)] and len(set(uids)) == 5, str(uids))
    check('five cursor rows for the disconnect monitor', SyncFileState.objects.filter(sync=sync2).count() == 5)

    r = post_apply(owner_client, preview_dc)
    check('post-completion retry changes nothing and stays completed',
          r.status_code == 200 and r.json()['status'] == SyncPreview.COMPLETED
          and Recipe.objects.filter(storage=storage2).count() == 5)

    # ------------------------------------------------------------------ #
    section('4. Revision pinning: stale preview cannot apply new revisions')
    root3 = _CLOUD_BASE / 'stale-round'
    sync3, storage3 = make_monitor(space, owner, 'stale', root3)
    drives[sync3.id] = FakeCloudDrive(sync3, root3, round_one_files())
    preview_stale = post_preview(owner_client, sync3.id).json()
    drives[sync3.id].update_round([
        cloud_file('cloud-soup', 'soup.pdf', 'rev-2', 'SOUP-R2', 'Tomato Soup'),
        cloud_file('cloud-bread', 'bread.pdf', 'rev-1', 'BREAD-R1', 'Bread'),
        cloud_file('cloud-cake', 'cake.pdf', 'rev-1', 'CAKE-R1', 'Cake'),
    ])
    r = post_apply(owner_client, preview_stale['id'])
    check('apply after remote revision move -> 409 stale',
          r.status_code == 409 and r.json().get('code') == 'preview_revision_stale'
          and r.json()['stale'][0]['identity'] == 'cloud-soup', f'{r.status_code} {r.content[:300]!r}')
    check('stale apply published nothing', Recipe.objects.filter(storage=storage3).count() == 0)
    preview_fresh = post_preview(owner_client, sync3.id).json()
    r = post_apply(owner_client, preview_fresh['id'])
    check('fresh preview applies the current revisions -> 200 completed',
          r.status_code == 200 and r.json().get('status') == SyncPreview.COMPLETED, f'{r.content[:300]!r}')

    # ------------------------------------------------------------------ #
    section('5. Space permissions and role boundaries')
    r = post_preview(anon_client, sync1.id)
    check('anonymous preview -> 403', r.status_code == 403, f'{r.status_code}')
    r = post_preview(guest_client, sync1.id)
    check('guest preview -> 403', r.status_code == 403, f'{r.status_code}')
    r = post_preview(user_client, sync1.id)
    check('plain user preview -> 403 (sync stays admin-only)', r.status_code == 403, f'{r.status_code}')
    r = owner_client.get(reverse('api:syncpreview-list'))
    check('admin list preview -> 200', r.status_code == 200, f'{r.status_code}')
    r = other_client.post(reverse('api:sync-preview', args=[sync1.id]), {}, format='json')
    check('admin of another space -> 404 on the monitor', r.status_code == 404, f'{r.status_code}')
    r = other_client.get(reverse('api:syncpreview-detail', args=[preview1['id']]))
    check('admin of another space -> 404 on the preview', r.status_code == 404, f'{r.status_code}')
    r = user_client.get(reverse('api:syncpreview-list'))
    check('plain user preview list -> 403', r.status_code == 403, f'{r.status_code}')

    # ------------------------------------------------------------------ #
    section('6. Storage containment and outbound security policy')
    evil_root = _CLOUD_BASE / 'evil'
    evil_root.mkdir(exist_ok=True)
    (evil_root / 'cloud-manifest.json').write_text(json.dumps({'files': [
        {'id': 'evil', 'path': '../../../../etc/passwd', 'revision': 'r1'}]}), encoding='utf-8')
    evil_storage = Storage.objects.create(name='Evil Local', method=Storage.LOCAL,
                                          created_by=owner, space=space, path=str(evil_root))
    evil_sync = Sync.objects.create(storage=evil_storage, path=str(evil_root), space=space)
    try:
        sync_engine.LocalDriveSource(evil_sync).list_entries()
        check('manifest path traversal outside root is rejected', False, 'no error raised')
    except sync_engine.SyncSourceError:
        check('manifest path traversal outside root is rejected', True)
    check('Local.is_path_allowed denies /etc/passwd',
          sync_engine.Local.is_path_allowed('/etc/passwd') is False)
    engine_source = Path(sync_engine.__file__).read_text(encoding='utf-8')
    check('engine does not use raw requests/urllib for outbound transfers',
          'import requests' not in engine_source and 'urllib.request' not in engine_source)
    check('cloud adapters route through the SSRF-hardened safe_request',
          'safe_request(' in engine_source and sync_engine.safe_request.__module__ == 'cookbook.helper.HelperFunctions')
    # The legacy sync log stream received audit entries from the new flow.
    check('SyncLog audit entries were written for previews/applies',
          SyncLog.objects.filter(sync_id=sync1.id).count() >= 3,
          f"count={SyncLog.objects.filter(sync_id=sync1.id).count()}")

    sync_engine.get_remote_source = original_factory

    # ------------------------------------------------------------------ #
    print(f'\n{CHECKS - len(FAILURES)}/{CHECKS} checks passed.')
    if FAILURES:
        print('FAILURES:')
        for failure in FAILURES:
            print('  -', failure)
        return 1
    print('ALL SYNC RESUME / DIFF-PREVIEW ACCEPTANCE CHECKS PASSED')
    return 0


if __name__ == '__main__':
    exit_code = 1
    try:
        exit_code = main()
    except Exception:
        import traceback
        traceback.print_exc()
        exit_code = 2
    finally:
        try:
            connections.close_all()
        except Exception:
            pass
        if os.environ.get('KEEP_TMP') != '1':
            shutil.rmtree(_TMP_DIR, ignore_errors=True)
    sys.exit(exit_code)
