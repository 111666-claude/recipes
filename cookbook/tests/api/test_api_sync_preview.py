"""End-to-end tests for the versioned storage diff-preview / resume flow.

A local directory with a JSON manifest acts as the fake external cloud drive
(two manifest rounds + a fetch that simulates a mid-transfer connection reset).
The production engine and HTTP stack are exercised through the real API; only
the remote source factory is swapped for the fake drive.
"""

import json

import pytest
from django.contrib import auth
from django.test import override_settings
from django.urls import reverse
from django_scopes import scopes_disabled

from cookbook.helper import sync_engine
from cookbook.helper.sync_engine import SyncConnectionError
from cookbook.models import Recipe, Storage, Sync, SyncFileState, SyncPreview, SyncPreviewItem


PREVIEW_URL = 'api:sync-preview'
PREVIEW_LIST_URL = 'api:syncpreview-list'
PREVIEW_DETAIL_URL = 'api:syncpreview-detail'
DECIDE_URL = 'api:syncpreview-decide'
APPLY_URL = 'api:syncpreview-apply'


class FakeCloudDrive(sync_engine.LocalDriveSource):
    """Fake cloud drive backed by a directory + ``cloud-manifest.json``.

    Revisions come from the manifest so the two listing rounds are fully
    deterministic. ``fail_identity``/``fail_times`` model a connection drop
    mid-transfer: the configured file raises :class:`SyncConnectionError` on
    its first attempts and then succeeds, exactly like a reconnect + resume.
    """

    def __init__(self, sync, root, files, fail_identity=None, fail_times=0):
        self._fake_root = root
        self._fake_files = files
        self.fail_identity = fail_identity
        self.fail_times_left = fail_times
        self.fetched_identities = []
        # Bypass LocalDriveSource.__init__'s settings check until the test has
        # activated LOCAL_STORAGE_PATHS; set the attributes it needs directly.
        self.sync = sync
        self.root = str(root)
        self._write_manifest()

    def _write_manifest(self):
        self._fake_root.mkdir(parents=True, exist_ok=True)
        manifest_files = []
        for spec in self._fake_files:
            rel = spec['path']
            target = self._fake_root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            content = spec['content']
            if isinstance(content, str):
                target.write_text(content, encoding='utf-8')
            else:
                target.write_bytes(content)
            manifest_files.append({
                'id': spec['id'],
                'path': rel,
                'name': spec.get('name', target.stem),
                'revision': spec['rev'],
                'size': target.stat().st_size,
            })
        (self._fake_root / 'cloud-manifest.json').write_text(
            json.dumps({'files': manifest_files}), encoding='utf-8')

    def update_round(self, files):
        self._fake_files = files
        self._write_manifest()

    def fetch(self, entry, dest_path):
        self.fetched_identities.append(entry.identity)
        if self.fail_identity == entry.identity and self.fail_times_left > 0:
            self.fail_times_left -= 1
            # A dropped transfer may leave a partial file behind.
            with open(dest_path, 'wb') as handle:
                handle.write(b'partial-transfer')
            raise SyncConnectionError(f'simulated connection reset while fetching {entry.identity}')
        source_path = entry.path
        with open(source_path, 'rb') as src, open(dest_path, 'wb') as dst:
            dst.write(src.read())


def make_cloud_file(file_id, path, rev, content, name=None):
    return {'id': file_id, 'path': path, 'rev': rev, 'content': content, 'name': name or path.rsplit('.', 1)[0]}


@pytest.fixture()
def cloud_sync(space_1, a1_s1, tmp_path):
    """Create a LOCAL Storage + Sync pointed at a fresh fake cloud root."""
    root = tmp_path / 'fake-cloud'
    with scopes_disabled():
        storage = Storage.objects.create(
            name='Fake Cloud', method=Storage.LOCAL,
            created_by=auth.get_user(a1_s1), space=space_1,
            path=str(root),
        )
        sync = Sync.objects.create(storage=storage, path=str(root), space=space_1, active=True)
    return {'sync': sync, 'storage': storage, 'root': root, 'tmp': tmp_path}


def round_one_files():
    return [
        make_cloud_file('cloud-soup', 'soup.pdf', 'rev-1', 'SOUP-CONTENT-R1', 'Tomato Soup'),
        make_cloud_file('cloud-bread', 'bread.pdf', 'rev-1', 'BREAD-CONTENT-R1', 'Bread'),
        make_cloud_file('cloud-cake', 'cake.pdf', 'rev-1', 'CAKE-CONTENT-R1', 'Cake'),
    ]


def preview_map(preview_json):
    return {item['identity']: item for item in preview_json['items']}


def call_preview(client, sync_id):
    return client.post(reverse(PREVIEW_URL, args=[sync_id]), {}, content_type='application/json')


def call_apply(client, preview_id, decisions=None):
    body = {'decisions': decisions} if decisions is not None else {}
    return client.post(reverse(APPLY_URL, args=[preview_id]), body, content_type='application/json')


# ---------------------------------------------------------------------------
# Permissions / space isolation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize('client_fixture,expected', [
    ('a_u', 403),        # anonymous
    ('g1_s1', 403),     # guest
    ('u1_s1', 403),     # plain user (sync configuration is admin-only)
    ('a1_s1', 201),     # space admin
])
def test_preview_permissions(client_fixture, expected, request, cloud_sync, monkeypatch, tmp_path):
    client = request.getfixturevalue(client_fixture)
    fake = FakeCloudDrive(cloud_sync['sync'], cloud_sync['root'], round_one_files())
    monkeypatch.setattr(sync_engine, 'get_remote_source', lambda sync: fake)
    with override_settings(LOCAL_STORAGE_PATHS=[str(cloud_sync['root'])],
                           SYNC_STAGING_ROOT=str(tmp_path / 'staging')):
        r = call_preview(client, cloud_sync['sync'].id)
    assert r.status_code == expected, f'{r.status_code} {r.content[:300]!r}'


@pytest.mark.parametrize('client_fixture,expected', [
    ('a_u', 403),
    ('g1_s1', 403),
    ('u1_s1', 403),
    ('a1_s1', 200),
])
def test_preview_list_permissions(client_fixture, expected, request, cloud_sync):
    client = request.getfixturevalue(client_fixture)
    r = client.get(reverse(PREVIEW_LIST_URL))
    assert r.status_code == expected, f'{r.status_code} {r.content[:300]!r}'


def test_preview_cross_space_is_404(a1_s2, cloud_sync):
    r = call_preview(a1_s2, cloud_sync['sync'].id)
    assert r.status_code == 404, r.content[:300]


# ---------------------------------------------------------------------------
# Two-round manifest: new -> apply -> local edit + remote update -> conflict
# ---------------------------------------------------------------------------


def test_two_round_diff_conflict_decision_and_idempotent_retry(a1_s1, cloud_sync, monkeypatch, tmp_path):
    sync = cloud_sync['sync']
    root = cloud_sync['root']
    fake = FakeCloudDrive(sync, root, round_one_files())
    monkeypatch.setattr(sync_engine, 'get_remote_source', lambda s: fake)

    with override_settings(LOCAL_STORAGE_PATHS=[str(root)], SYNC_STAGING_ROOT=str(tmp_path / 'staging')):
        # ---- Round 1: all three files are new ---------------------------
        r = call_preview(a1_s1, sync.id)
        assert r.status_code == 201, r.content[:500]
        preview = r.json()
        assert preview['count_new'] == 3
        assert preview['count_conflict'] == 0
        items = preview_map(preview)
        assert set(items) == {'cloud-soup', 'cloud-bread', 'cloud-cake'}
        assert all(i['change_type'] == 'new' for i in items.values())

        # The preview is queryable through the list/detail API.
        listing = a1_s1.get(f"{reverse(PREVIEW_LIST_URL)}?sync={sync.id}")
        assert listing.status_code == 200
        assert listing.json()['count'] == 1
        detail = a1_s1.get(reverse(PREVIEW_DETAIL_URL, args=[preview['id']]))
        assert detail.status_code == 200
        assert len(detail.json()['items']) == 3

        # ---- Confirm apply: exactly the previewed revisions are published
        r = call_apply(a1_s1, preview['id'])
        assert r.status_code == 200, r.content[:500]
        applied = r.json()
        assert applied['status'] == SyncPreview.COMPLETED
        assert applied['applied_count'] == 3
        assert {i['apply_state'] for i in applied['items']} == {'published'}

        with scopes_disabled():
            recipes = list(Recipe.objects.filter(space=cloud_sync['sync'].space_id, storage=sync.storage))
            assert len(recipes) == 3
            by_uid = {r.file_uid: r for r in recipes}
            assert set(by_uid) == {'cloud-soup', 'cloud-bread', 'cloud-cake'}
            assert all(r.synced_file_revision == 'rev-1' for r in recipes)
            assert SyncFileState.objects.filter(sync=sync).count() == 3

        # ---- Retry the same apply: no duplicate recipes ------------------
        r = call_apply(a1_s1, preview['id'])
        assert r.status_code == 200, r.content[:500]
        with scopes_disabled():
            assert Recipe.objects.filter(space=sync.space_id, storage=sync.storage).count() == 3
            assert SyncFileState.objects.filter(sync=sync).count() == 3

        # ---- Round 2 manifest: soup unchanged, bread updated, cake clash,
        #      salad is brand new ------------------------------------------
        fake.update_round([
            make_cloud_file('cloud-soup', 'soup.pdf', 'rev-1', 'SOUP-CONTENT-R1', 'Tomato Soup'),
            make_cloud_file('cloud-bread', 'bread.pdf', 'rev-2', 'BREAD-CONTENT-R2-CHANGED', 'Bread'),
            make_cloud_file('cloud-cake', 'cake.pdf', 'rev-2', 'CAKE-CONTENT-R2-CHANGED', 'Cake'),
            make_cloud_file('cloud-salad', 'salad.pdf', 'rev-1', 'SALAD-CONTENT-R1', 'Salad'),
        ])

        # User edits the cake recipe locally after round 1.
        with scopes_disabled():
            cake = Recipe.objects.get(file_uid='cloud-cake', space=sync.space_id)
            cake.name = 'Cake - locally edited version'
            cake.description = 'My local decoration notes'
            cake.save()
            cake_updated_at = cake.updated_at

        r = call_preview(a1_s1, sync.id)
        assert r.status_code == 201, r.content[:500]
        preview2 = r.json()
        assert (preview2['count_new'], preview2['count_unchanged'],
                preview2['count_updated'], preview2['count_conflict']) == (1, 1, 1, 1)
        p2 = preview_map(preview2)
        assert p2['cloud-soup']['change_type'] == 'unchanged'
        assert p2['cloud-bread']['change_type'] == 'updated'
        assert p2['cloud-bread']['local_dirty'] is False
        assert p2['cloud-cake']['change_type'] == 'conflict'
        assert p2['cloud-cake']['local_dirty'] is True
        assert p2['cloud-cake']['local_revision'] == 'rev-1'
        assert p2['cloud-salad']['change_type'] == 'new'

        # ---- Applying without adjudicating the conflict is refused ------
        r = call_apply(a1_s1, preview2['id'])
        assert r.status_code == 409, r.content[:500]
        body = r.json()
        assert body['code'] == 'unresolved_conflicts'
        assert [c['identity'] for c in body['conflicts']] == ['cloud-cake']
        # Nothing was applied by the gated call.
        with scopes_disabled():
            assert Recipe.objects.filter(space=sync.space_id, storage=sync.storage).count() == 3
            assert not Recipe.objects.filter(file_uid='cloud-salad').exists()

        # ---- User decides: keep the local cake version -------------------
        cake_item_id = p2['cloud-cake']['id']
        r = a1_s1.post(reverse(DECIDE_URL, args=[preview2['id']]),
                       {'decisions': [{'item': cake_item_id, 'decision': 'keep_local'}]},
                       content_type='application/json')
        assert r.status_code == 200, r.content[:500]
        assert preview_map(r.json())['cloud-cake']['decision'] == 'keep_local'

        # Invalid decision values / foreign items are rejected.
        r = a1_s1.post(reverse(DECIDE_URL, args=[preview2['id']]),
                       {'decisions': [{'item': cake_item_id, 'decision': 'nuke'}]},
                       content_type='application/json')
        assert r.status_code == 400
        r = a1_s1.post(reverse(DECIDE_URL, args=[preview2['id']]),
                       {'decisions': {'999999': 'keep_remote'}},
                       content_type='application/json')
        assert r.status_code == 400

        # ---- Apply the confirmed preview --------------------------------
        r = call_apply(a1_s1, preview2['id'])
        assert r.status_code == 200, r.content[:600]
        applied2 = r.json()
        assert applied2['status'] == SyncPreview.COMPLETED
        p2_after = preview_map(applied2)
        assert p2_after['cloud-salad']['apply_state'] == 'published'
        assert p2_after['cloud-bread']['apply_state'] == 'published'
        assert p2_after['cloud-cake']['apply_state'] == 'skipped'
        assert p2_after['cloud-cake']['decision'] == 'keep_local'

        with scopes_disabled():
            assert Recipe.objects.filter(space=sync.space_id, storage=sync.storage).count() == 4
            salad = Recipe.objects.get(file_uid='cloud-salad')
            assert salad.name == 'Salad'
            bread = Recipe.objects.get(file_uid='cloud-bread')
            assert bread.synced_file_revision == 'rev-2'
            cake = Recipe.objects.get(file_uid='cloud-cake')
            # Local edit and the old external baseline are preserved.
            assert cake.name == 'Cake - locally edited version'
            assert cake.description == 'My local decoration notes'
            assert cake.synced_file_revision == 'rev-1'
            cursor = SyncFileState.objects.get(sync=sync, identity='cloud-cake')
            assert cursor.resolved_remote_revision == 'rev-2'
            assert cursor.synced_revision == 'rev-1'
            assert cursor.synced_local_updated_at is not None
            # The baseline is the round-1 publish timestamp, before the local edit.
            assert cursor.synced_local_updated_at != cake_updated_at

        # ---- A third preview does not re-flag the adjudicated cake ------
        r = call_preview(a1_s1, sync.id)
        assert r.status_code == 201, r.content[:500]
        p3 = preview_map(r.json())
        assert p3['cloud-soup']['change_type'] == 'unchanged'
        assert p3['cloud-bread']['change_type'] == 'unchanged'
        assert p3['cloud-salad']['change_type'] == 'unchanged'
        assert p3['cloud-cake']['change_type'] == 'unchanged'


# ---------------------------------------------------------------------------
# Mid-transfer disconnect: progress checkpointed, no half records, resume ok
# ---------------------------------------------------------------------------


def test_disconnect_preserves_progress_and_resumes_without_duplicates(a1_s1, cloud_sync, monkeypatch, tmp_path):
    sync = cloud_sync['sync']
    root = cloud_sync['root']
    files = [make_cloud_file(f'd-{i}', f'dir/file-{i}.pdf', 'rev-1', f'CONTENT-{i}', f'File {i}')
             for i in range(1, 6)]
    fake = FakeCloudDrive(sync, root, files, fail_identity='d-3', fail_times=1)
    monkeypatch.setattr(sync_engine, 'get_remote_source', lambda s: fake)

    staging = tmp_path / 'staging'
    with override_settings(LOCAL_STORAGE_PATHS=[str(root)], SYNC_STAGING_ROOT=str(staging)):
        r = call_preview(a1_s1, sync.id)
        assert r.status_code == 201, r.content[:500]
        preview_id = r.json()['id']
        assert r.json()['count_new'] == 5

        # First apply: connection drops while fetching d-3.
        r = call_apply(a1_s1, preview_id)
        assert r.status_code == 200, r.content[:500]
        interrupted = r.json()
        assert interrupted['status'] == SyncPreview.INTERRUPTED, interrupted['status']
        states = {i['identity']: i['apply_state'] for i in interrupted['items']}
        assert states == {
            'd-1': 'published', 'd-2': 'published', 'd-3': 'failed',
            'd-4': 'pending', 'd-5': 'pending',
        }
        d3 = next(i for i in interrupted['items'] if i['identity'] == 'd-3')
        assert 'connection_interrupted' in d3['error']
        assert d3['attempts'] == 1

        # Only the two completed recipes are published; nothing half-imported.
        with scopes_disabled():
            assert Recipe.objects.filter(space=sync.space_id, storage=sync.storage).count() == 2
            assert not Recipe.objects.filter(file_uid__in=['d-3', 'd-4', 'd-5']).exists()
            assert SyncPreviewItem.objects.get(preview_id=preview_id, identity='d-3').apply_state == 'failed'
            assert SyncPreviewItem.objects.get(preview_id=preview_id, identity='d-4').apply_state == 'pending'

        # Progress is queryable again through the detail endpoint.
        detail = a1_s1.get(reverse(PREVIEW_DETAIL_URL, args=[preview_id])).json()
        assert detail['status'] == SyncPreview.INTERRUPTED
        assert detail['applied_count'] == 2
        assert detail['failed_count'] == 1

        # ---- Reconnect + resume: the failed file retries, rest continue --
        r = call_apply(a1_s1, preview_id)
        assert r.status_code == 200, r.content[:600]
        resumed = r.json()
        assert resumed['status'] == SyncPreview.COMPLETED, resumed['error']
        states = {i['identity']: i['apply_state'] for i in resumed['items']}
        assert all(state == 'published' for state in states.values()), states
        d3_after = next(i for i in resumed['items'] if i['identity'] == 'd-3')
        assert d3_after['attempts'] == 2

        with scopes_disabled():
            recipes = Recipe.objects.filter(space=sync.space_id, storage=sync.storage)
            assert recipes.count() == 5
            # Exactly one recipe per external identity (no duplicate creation).
            uids = list(recipes.values_list('file_uid', flat=True))
            assert sorted(uids) == [f'd-{i}' for i in range(1, 6)]
            assert len(set(uids)) == 5
            assert SyncFileState.objects.filter(sync=sync).count() == 5

        # ---- A third apply is a pure no-op retry ------------------------
        r = call_apply(a1_s1, preview_id)
        assert r.status_code == 200
        assert r.json()['status'] == SyncPreview.COMPLETED
        with scopes_disabled():
            assert Recipe.objects.filter(space=sync.space_id, storage=sync.storage).count() == 5

        # The staging area for the finished run was cleaned up.
        assert not list(staging.glob('preview-*')) or all(not p.exists() for p in staging.glob('preview-*/*'))


# ---------------------------------------------------------------------------
# Preview pinning: apply refuses revisions that moved after the preview
# ---------------------------------------------------------------------------


def test_apply_refuses_revisions_changed_after_preview(a1_s1, cloud_sync, monkeypatch, tmp_path):
    sync = cloud_sync['sync']
    root = cloud_sync['root']
    fake = FakeCloudDrive(sync, root, round_one_files())
    monkeypatch.setattr(sync_engine, 'get_remote_source', lambda s: fake)

    with override_settings(LOCAL_STORAGE_PATHS=[str(root)], SYNC_STAGING_ROOT=str(tmp_path / 'staging')):
        preview = call_preview(a1_s1, sync.id).json()
        # Cloud moves to a new revision before the user confirms.
        fake.update_round([
            make_cloud_file('cloud-soup', 'soup.pdf', 'rev-2', 'SOUP-CONTENT-R2', 'Tomato Soup'),
            make_cloud_file('cloud-bread', 'bread.pdf', 'rev-1', 'BREAD-CONTENT-R1', 'Bread'),
            make_cloud_file('cloud-cake', 'cake.pdf', 'rev-1', 'CAKE-CONTENT-R1', 'Cake'),
        ])
        r = call_apply(a1_s1, preview['id'])
        assert r.status_code == 409, r.content[:500]
        body = r.json()
        assert body['code'] == 'preview_revision_stale'
        assert body['stale'][0]['identity'] == 'cloud-soup'
        with scopes_disabled():
            assert Recipe.objects.filter(space=sync.space_id).count() == 0
        # A fresh preview sees the new revision and can be applied.
        preview2 = call_preview(a1_s1, sync.id).json()
        soup = preview_map(preview2)['cloud-soup']
        assert soup['change_type'] == 'new'  # still no local baseline
        r = call_apply(a1_s1, preview2['id'])
        assert r.status_code == 200, r.content[:500]
        assert r.json()['status'] == SyncPreview.COMPLETED


# ---------------------------------------------------------------------------
# Local source containment / manifest security
# ---------------------------------------------------------------------------


def test_local_manifest_traversal_is_rejected(space_1, a1_s1, tmp_path):
    root = tmp_path / 'allowed-cloud'
    root.mkdir()
    (root / 'cloud-manifest.json').write_text(json.dumps({'files': [
        {'id': 'evil', 'path': '../../../../etc/passwd', 'revision': 'r1'},
    ]}), encoding='utf-8')
    with scopes_disabled():
        storage = Storage.objects.create(name='Local', method=Storage.LOCAL,
                                         created_by=auth.get_user(a1_s1), space=space_1)
        sync = Sync.objects.create(storage=storage, path=str(root), space=space_1)
    with override_settings(LOCAL_STORAGE_PATHS=[str(root)]):
        source = sync_engine.LocalDriveSource(sync)
        with pytest.raises(sync_engine.SyncSourceError):
            source.list_entries()


def test_plain_local_directory_uses_fs_revision(space_1, a1_s1, tmp_path):
    root = tmp_path / 'plain-cloud'
    root.mkdir()
    (root / 'recipe.pdf').write_bytes(b'pdf-bytes')
    with scopes_disabled():
        storage = Storage.objects.create(name='Local2', method=Storage.LOCAL,
                                         created_by=auth.get_user(a1_s1), space=space_1)
        sync = Sync.objects.create(storage=storage, path=str(root), space=space_1)
    with override_settings(LOCAL_STORAGE_PATHS=[str(root)]):
        entries = sync_engine.LocalDriveSource(sync).list_entries()
    assert len(entries) == 1
    assert entries[0].identity == str((root / 'recipe.pdf').resolve())
    assert entries[0].revision.startswith('fs:')
    assert entries[0].size == len(b'pdf-bytes')
