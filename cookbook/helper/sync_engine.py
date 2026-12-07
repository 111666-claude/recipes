"""Versioned storage sync: diff preview, conflict decisions and resumable apply.

The legacy Storage/Sync flow (:meth:`cookbook.provider.Provider.import_all`)
only discovered file paths and created ``RecipeImport`` inbox rows. It had no
notion of external revisions, so an interrupted full re-scan could not tell a
fresh file from a changed one and retries could create duplicate recipes.

This module adds the versioned layer on top of the same Storage/Sync models:

* :class:`RemoteEntry` is the normalized external file identity plus its
  revision marker (WebDAV etag, Dropbox ``rev`` or a local cloud manifest rev).
* :func:`build_preview` snapshots a remote manifest and classifies every file
  as ``new`` / ``unchanged`` / ``updated`` / ``conflict`` by comparing the
  external revision with the durable :class:`SyncFileState` marker and the
  local recipe's modification timestamp.
* :func:`apply_preview` applies exactly the revisions captured in the preview.
  Conflicts require an explicit ``keep_remote`` / ``keep_local`` decision.
  Every item is fetched to a staging area, checkpointed and published in its
  own database transaction. A connection interruption leaves all progress in
  the checkpoint rows while no half-published recipe is visible; calling
  ``apply`` again resumes and never creates a second recipe for an identity.

All remote access keeps going through the existing providers /
``safe_request`` SSRF-hardened HTTP manager and the local provider's
``LOCAL_STORAGE_PATHS`` containment check.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from cookbook.helper.HelperFunctions import safe_request
from cookbook.provider.local import Local
from cookbook.models import (
    Recipe,
    Sync,
    SyncFileState,
    SyncLog,
    SyncPreview,
    SyncPreviewItem,
    Storage,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants / error types
# ---------------------------------------------------------------------------

CHANGE_NEW = SyncPreviewItem.NEW
CHANGE_UNCHANGED = SyncPreviewItem.UNCHANGED
CHANGE_UPDATED = SyncPreviewItem.UPDATED
CHANGE_CONFLICT = SyncPreviewItem.CONFLICT

DECISION_PENDING = SyncPreviewItem.DECISION_PENDING
DECISION_REMOTE = SyncPreviewItem.DECISION_REMOTE
DECISION_LOCAL = SyncPreviewItem.DECISION_LOCAL
DECISION_SKIP = SyncPreviewItem.DECISION_SKIP

VALID_DECISIONS = {DECISION_REMOTE, DECISION_LOCAL, DECISION_SKIP}
# Decisions accepted from API payloads (short aliases are tolerated).
DECISION_ALIASES = {
    'remote': DECISION_REMOTE,
    'keep_remote': DECISION_REMOTE,
    'keep-remote': DECISION_REMOTE,
    'local': DECISION_LOCAL,
    'keep_local': DECISION_LOCAL,
    'keep-local': DECISION_LOCAL,
    'skip': DECISION_SKIP,
    'ignore': DECISION_SKIP,
}

STATE_PENDING = SyncPreviewItem.STATE_PENDING
STATE_FETCHING = SyncPreviewItem.STATE_FETCHING
STATE_STAGED = SyncPreviewItem.STATE_STAGED
STATE_PUBLISHED = SyncPreviewItem.STATE_PUBLISHED
STATE_SKIPPED = SyncPreviewItem.STATE_SKIPPED
STATE_FAILED = SyncPreviewItem.STATE_FAILED

PREVIEW_READY = SyncPreview.READY
PREVIEW_APPLYING = SyncPreview.APPLYING
PREVIEW_COMPLETED = SyncPreview.COMPLETED
PREVIEW_INTERRUPTED = SyncPreview.INTERRUPTED
PREVIEW_FAILED = SyncPreview.FAILED

#: Manifest file name understood by the local drive source. A fake local cloud
#: drive (and real local sync folders that ship a manifest) can declare stable
#: file ids and revision markers here instead of relying on mtime/size.
LOCAL_MANIFEST_NAMES = ('cloud-manifest.json', '.tandoor-sync-manifest.json')

#: Tolerance when comparing auto_now timestamps from separate writes.
_DIRTY_GRACE_SECONDS = 0.001


class SyncPreviewError(Exception):
    """Base class for preview/apply failures that map to a 4xx response."""

    code = 'sync_preview_error'
    http_status = 400


class InvalidDecisionError(SyncPreviewError):
    code = 'invalid_decision'
    http_status = 400


class UnresolvedConflictsError(SyncPreviewError):
    code = 'unresolved_conflicts'
    http_status = 409

    def __init__(self, conflicts: list[dict[str, Any]]):
        self.conflicts = conflicts
        super().__init__('One or more conflicts require an explicit keep_remote/keep_local decision.')


class StalePreviewError(SyncPreviewError):
    code = 'preview_revision_stale'
    http_status = 409

    def __init__(self, stale: list[dict[str, Any]]):
        self.stale = stale
        super().__init__('The remote revision changed after the preview was created; re-run the preview.')


class SyncSourceError(Exception):
    """The remote source could not be listed or read."""

    code = 'source_error'
    http_status = 502


class SyncConnectionError(SyncSourceError):
    """A connection was interrupted while talking to the remote source."""

    code = 'connection_interrupted'
    http_status = 502


# ---------------------------------------------------------------------------
# Normalized remote file representation
# ---------------------------------------------------------------------------


@dataclass
class RemoteEntry:
    """A single external file as seen by a storage source."""

    identity: str
    path: str
    name: str
    revision: str = ''
    size: int | None = None
    modified: str = ''
    extra: dict[str, Any] = field(default_factory=dict)

    def as_snapshot(self) -> dict[str, Any]:
        return {
            'identity': self.identity,
            'path': self.path,
            'name': self.name,
            'revision': self.revision,
            'size': self.size,
            'modified': self.modified,
        }


# ---------------------------------------------------------------------------
# Remote sources
# ---------------------------------------------------------------------------


class RemoteSource:
    """Protocol every storage adapter implements."""

    def list_entries(self) -> list[RemoteEntry]:
        raise NotImplementedError

    def fetch(self, entry: RemoteEntry, dest_path: str) -> None:
        """Download/copy ``entry`` bytes to ``dest_path``.

        Implementations must raise :class:`SyncConnectionError` when the
        transfer is interrupted so the engine can checkpoint and resume.
        """
        raise NotImplementedError

    def current_revision(self, entry: RemoteEntry) -> str:
        """Return the revision currently advertised for ``entry``.

        Defaults to a fresh listing matched by identity/path; adapters may use
        a cheaper metadata request.
        """
        for candidate in self.list_entries():
            if candidate.identity == entry.identity or candidate.path == entry.path:
                return candidate.revision
        return ''


class LocalDriveSource(RemoteSource):
    """Filesystem-backed source for ``Storage.LOCAL`` (also the fake cloud).

    The sync root must be inside one of ``settings.LOCAL_STORAGE_PATHS`` --
    the same containment policy used by :class:`cookbook.provider.local.Local`.
    An optional ``cloud-manifest.json`` at the root provides stable identities
    and explicit revision markers (this is how the local fake cloud drive
    models two revision rounds deterministically). Without a manifest the
    source lists regular files and derives a revision from mtime/size.
    """

    manifest_name = 'cloud-manifest.json'

    def __init__(self, sync: Sync):
        self.sync = sync
        self.root = os.path.abspath(sync.path or sync.storage.path or '')
        if not self.root or not Local.is_path_allowed(self.root):
            raise SyncSourceError(f'Local sync path is not within allowed LOCAL_STORAGE_PATHS: {self.root!r}')

    # -- helpers -----------------------------------------------------------

    def _resolve_inside_root(self, relative_path: str) -> str:
        """Resolve a manifest-relative path and guarantee it stays in root."""
        if not relative_path:
            raise SyncSourceError('Manifest entry without a path.')
        # Manifest paths are remote-relative (POSIX style); also accept
        # absolute paths that point inside the root.
        candidate = relative_path.replace('/', os.sep)
        if os.path.isabs(candidate):
            resolved = os.path.normpath(candidate)
        else:
            resolved = os.path.normpath(os.path.join(self.root, candidate))
        root = os.path.normpath(self.root)
        if resolved != root and not resolved.startswith(root + os.sep):
            raise SyncSourceError(f'Manifest path escapes the sync root: {relative_path!r}')
        if not Local.is_path_allowed(resolved):
            raise SyncSourceError(f'Path is not within allowed LOCAL_STORAGE_PATHS: {relative_path!r}')
        return resolved

    def _read_manifest(self) -> dict[str, Any] | None:
        for name in LOCAL_MANIFEST_NAMES:
            manifest_path = os.path.join(self.root, name)
            if os.path.isfile(manifest_path):
                try:
                    with open(manifest_path, 'r', encoding='utf-8') as handle:
                        data = json.load(handle)
                except (OSError, json.JSONDecodeError) as exc:
                    raise SyncSourceError(f'Could not read cloud manifest {manifest_path}: {exc}') from exc
                if not isinstance(data, dict) or not isinstance(data.get('files'), list):
                    raise SyncSourceError(f'Cloud manifest {manifest_path} must contain a "files" list.')
                return data
        return None

    @staticmethod
    def _fs_revision(stat_result: os.stat_result) -> str:
        return f'fs:{stat_result.st_mtime_ns}:{stat_result.st_size}'

    # -- RemoteSource API --------------------------------------------------

    def list_entries(self) -> list[RemoteEntry]:
        manifest = self._read_manifest()
        if manifest is not None:
            entries: list[RemoteEntry] = []
            seen: set[str] = set()
            for raw in manifest['files']:
                if not isinstance(raw, dict):
                    continue
                rel_path = str(raw.get('path') or raw.get('name') or '').strip()
                if not rel_path or rel_path in LOCAL_MANIFEST_NAMES:
                    continue
                abs_path = self._resolve_inside_root(rel_path)
                if not os.path.isfile(abs_path):
                    raise SyncSourceError(f'Manifest references missing file: {rel_path}')
                stat_result = os.stat(abs_path)
                identity = str(raw.get('id') or raw.get('uid') or os.path.abspath(abs_path))
                revision = str(raw.get('revision') or raw.get('rev') or self._fs_revision(stat_result))
                name = str(raw.get('name') or os.path.splitext(os.path.basename(abs_path))[0])
                key = identity
                if key in seen:
                    raise SyncSourceError(f'Duplicate file identity in manifest: {identity!r}')
                seen.add(key)
                entries.append(RemoteEntry(
                    identity=identity,
                    path=os.path.abspath(abs_path),
                    name=name[:128],
                    revision=revision[:256],
                    size=int(raw.get('size') or stat_result.st_size),
                    modified=str(raw.get('modified') or timezone.datetime.fromtimestamp(
                        stat_result.st_mtime, tz=timezone.get_current_timezone()).isoformat()),
                    extra={'relative_path': rel_path},
                ))
            return entries

        # Plain directory listing (legacy Local provider behaviour, but with
        # revision markers and deterministic ordering).
        try:
            names = sorted(
                name for name in os.listdir(self.root)
                if os.path.isfile(os.path.join(self.root, name)) and name not in LOCAL_MANIFEST_NAMES
            )
        except OSError as exc:
            raise SyncSourceError(f'Could not list local sync path {self.root!r}: {exc}') from exc

        entries = []
        for name in names:
            abs_path = os.path.abspath(os.path.join(self.root, name))
            if not Local.is_path_allowed(abs_path):
                continue
            stat_result = os.stat(abs_path)
            entries.append(RemoteEntry(
                identity=abs_path,
                path=abs_path,
                name=os.path.splitext(name)[0][:128],
                revision=self._fs_revision(stat_result),
                size=stat_result.st_size,
                modified=timezone.datetime.fromtimestamp(
                    stat_result.st_mtime, tz=timezone.get_current_timezone()).isoformat(),
            ))
        return entries

    def fetch(self, entry: RemoteEntry, dest_path: str) -> None:
        source_path = entry.path
        if not os.path.isfile(source_path) or not Local.is_path_allowed(source_path):
            raise SyncSourceError(f'Local source file is not accessible: {source_path!r}')
        try:
            shutil.copyfile(source_path, dest_path)
        except OSError as exc:
            raise SyncConnectionError(f'Interrupted while copying {entry.identity}: {exc}') from exc


class NextcloudDriveSource(RemoteSource):
    """WebDAV source for ``Storage.NEXTCLOUD`` using the existing provider client."""

    def __init__(self, sync: Sync):
        self.sync = sync
        self.storage = sync.storage
        # Imported lazily so the module stays importable without webdav3 in
        # lightweight tooling; the package is a project dependency anyway.
        from cookbook.provider.nextcloud import Nextcloud
        self._Nextcloud = Nextcloud
        try:
            self.client = Nextcloud.get_client(self.storage)
        except Exception as exc:  # network / config failures surface as source errors
            raise SyncSourceError(f'Could not connect to Nextcloud storage: {exc}') from exc

    def _remote_dir(self) -> str:
        return self.sync.path or ''

    def list_entries(self) -> list[RemoteEntry]:
        try:
            infos = self.client.list(self._remote_dir(), get_info=True)
        except Exception as exc:
            raise SyncSourceError(f'Nextcloud listing failed for {self._remote_dir()!r}: {exc}') from exc

        base = (self.sync.path or '').rstrip('/')
        entries: list[RemoteEntry] = []
        for info in infos:
            if info.get('isdir'):
                continue
            name = str(info.get('name') or '').strip()
            if not name:
                continue
            remote_path = str(info.get('path') or (f'{base}/{name}' if base else name))
            # webdav3 returns paths rooted at the webdav root; normalize to the
            # monitor-relative style used by the legacy provider.
            if base and remote_path.startswith(base + '/') is False and not remote_path.startswith('/'):
                remote_path = f'{base}/{remote_path}'
            etag = str(info.get('etag') or '').strip('"')
            modified = str(info.get('modified') or '')
            revision = etag or modified or ''
            entries.append(RemoteEntry(
                identity=remote_path,
                path=remote_path,
                name=os.path.splitext(name)[0][:128],
                revision=revision[:256],
                size=None if info.get('size') is None else int(info['size']),
                modified=modified,
                extra={'etag': etag},
            ))
        return entries

    def fetch(self, entry: RemoteEntry, dest_path: str) -> None:
        try:
            self.client.download_file(remote_path=entry.path, local_path=dest_path)
        except Exception as exc:
            raise SyncConnectionError(f'Nextcloud download interrupted for {entry.identity}: {exc}') from exc


class DropboxDriveSource(RemoteSource):
    """Dropbox HTTP source using the SSRF-hardened ``safe_request`` manager."""

    LIST_URL = 'https://api.dropboxapi.com/2/files/list_folder'
    CONTINUE_URL = 'https://api.dropboxapi.com/2/files/list_folder/continue'
    DOWNLOAD_URL = 'https://content.dropboxapi.com/2/files/download'

    def __init__(self, sync: Sync):
        self.sync = sync
        self.storage = sync.storage
        if not self.storage.token:
            raise SyncSourceError('Dropbox storage is missing an access token.')

    def _headers(self) -> dict[str, str]:
        return {
            'Authorization': 'Bearer ' + (self.storage.token or ''),
            'Content-Type': 'application/json',
        }

    def list_entries(self) -> list[RemoteEntry]:
        try:
            response = safe_request(
                'POST',
                self.LIST_URL,
                headers=self._headers(),
                data=json.dumps({'path': self.sync.path or '', 'recursive': False}),
            )
            payload = response.json()
        except Exception as exc:
            raise SyncSourceError(f'Dropbox listing failed: {exc}') from exc

        entries: list[RemoteEntry] = []
        self._collect_entries(payload, entries)
        cursor = payload.get('cursor')
        while payload.get('has_more') and cursor:
            try:
                response = safe_request(
                    'POST',
                    self.CONTINUE_URL,
                    headers=self._headers(),
                    data=json.dumps({'cursor': cursor}),
                )
                payload = response.json()
            except Exception as exc:
                raise SyncConnectionError(f'Dropbox listing continuation interrupted: {exc}') from exc
            self._collect_entries(payload, entries)
            cursor = payload.get('cursor')
        return entries

    @staticmethod
    def _collect_entries(payload: dict[str, Any], entries: list[RemoteEntry]) -> None:
        for item in payload.get('entries', []):
            if item.get('.tag') == 'folder':
                continue
            path = str(item.get('path_lower') or item.get('path_display') or '')
            name = str(item.get('name') or os.path.basename(path))
            entries.append(RemoteEntry(
                identity=str(item.get('id') or path),
                path=path,
                name=os.path.splitext(name)[0][:128],
                revision=str(item.get('rev') or item.get('content_hash') or ''),
                size=item.get('size'),
                modified=str(item.get('server_modified') or ''),
                extra={'content_hash': item.get('content_hash')},
            ))

    def fetch(self, entry: RemoteEntry, dest_path: str) -> None:
        headers = {
            'Authorization': 'Bearer ' + (self.storage.token or ''),
            'Dropbox-API-Arg': json.dumps({'path': entry.path}),
        }
        try:
            response = safe_request('POST', self.DOWNLOAD_URL, headers=headers)
            with open(dest_path, 'wb') as handle:
                handle.write(response.content)
        except Exception as exc:
            raise SyncConnectionError(f'Dropbox download interrupted for {entry.identity}: {exc}') from exc


def get_remote_source(sync: Sync) -> RemoteSource:
    """Return the source adapter for a monitor's storage method."""
    method = sync.storage.method
    if method == Storage.LOCAL:
        return LocalDriveSource(sync)
    if method == Storage.NEXTCLOUD:
        return NextcloudDriveSource(sync)
    if method == Storage.DROPBOX:
        return DropboxDriveSource(sync)
    raise SyncSourceError(f'Unsupported storage method: {method!r}')


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------


def _find_local_counterpart(sync: Sync, entry: RemoteEntry) -> tuple[Recipe | None, SyncFileState | None]:
    """Find the local recipe and durable cursor for an external identity."""
    cursor = SyncFileState.objects.filter(sync=sync, identity=entry.identity).first()
    recipe: Recipe | None = None
    if cursor is not None and cursor.recipe_id:
        recipe = Recipe.objects.filter(pk=cursor.recipe_id, space=sync.space).first()

    if recipe is None:
        lookup = Recipe.objects.filter(space=sync.space, storage=sync.storage)
        conditions = Q(file_path__iexact=entry.path)
        if entry.identity:
            conditions |= Q(file_uid=entry.identity)
        recipe = lookup.filter(conditions).order_by('pk').first()

    return recipe, cursor


def _classify(sync: Sync, entry: RemoteEntry) -> tuple[str, str, bool]:
    """Return ``(change_type, local_revision, local_dirty)`` for one entry."""
    recipe, cursor = _find_local_counterpart(sync, entry)

    base_revision = ''
    if cursor is not None and cursor.synced_revision:
        base_revision = cursor.synced_revision
    elif recipe is not None and recipe.synced_file_revision:
        base_revision = recipe.synced_file_revision

    local_dirty = False
    if recipe is not None:
        if cursor is not None and cursor.synced_local_updated_at is not None:
            # The baseline stores the exact updated_at captured at publish time;
            # any later recipe save (local edit) changes it.
            local_dirty = recipe.updated_at != cursor.synced_local_updated_at
        elif recipe.synced_at is not None:
            local_dirty = recipe.updated_at > recipe.synced_at + timezone.timedelta(seconds=_DIRTY_GRACE_SECONDS)

    if recipe is None and cursor is None:
        return CHANGE_NEW, '', False

    # The user already adjudicated this exact remote revision and chose to keep
    # the local version; do not re-flag it as a conflict on later previews until
    # the cloud moves to a newer revision.
    if cursor is not None and cursor.resolved_remote_revision and entry.revision == cursor.resolved_remote_revision:
        return CHANGE_UNCHANGED, base_revision, local_dirty

    if not entry.revision or not base_revision:
        # Either side lacks markers: we cannot prove a change, so treat the
        # file as unchanged until a revision baseline exists.
        return CHANGE_UNCHANGED, base_revision, local_dirty

    if entry.revision == base_revision:
        return CHANGE_UNCHANGED, base_revision, local_dirty

    # External revision moved. If the local recipe also changed since the
    # last synced baseline we have a real conflict the user must adjudicate.
    if local_dirty:
        return CHANGE_CONFLICT, base_revision, True
    return CHANGE_UPDATED, base_revision, False


# ---------------------------------------------------------------------------
# Preview construction
# ---------------------------------------------------------------------------


def _write_sync_log(sync: Sync, status: str, msg: str) -> SyncLog:
    log_entry = SyncLog(sync=sync, status=status[:32], msg=msg[:4000])
    log_entry.save()
    return log_entry


def build_preview(sync: Sync, user: Any, source: RemoteSource | None = None) -> SyncPreview:
    """List the remote manifest and create a classified :class:`SyncPreview`.

    This is a read-only scan against the remote source plus local state; it
    never creates or modifies recipes.
    """
    source = source or get_remote_source(sync)
    entries = source.list_entries()

    preview = SyncPreview.objects.create(
        sync=sync,
        space=sync.space,
        created_by=user,
        status=PREVIEW_READY,
    )

    counts = {CHANGE_NEW: 0, CHANGE_UNCHANGED: 0, CHANGE_UPDATED: 0, CHANGE_CONFLICT: 0}
    items: list[SyncPreviewItem] = []
    for entry in entries:
        change_type, local_revision, local_dirty = _classify(sync, entry)
        counts[change_type] += 1
        items.append(SyncPreviewItem(
            preview=preview,
            space=sync.space,
            identity=entry.identity[:256],
            file_path=entry.path[:512],
            name=entry.name[:128],
            remote_revision=entry.revision[:256],
            local_revision=local_revision[:256],
            size=entry.size,
            modified=entry.modified[:64],
            change_type=change_type,
            local_dirty=local_dirty,
        ))

    SyncPreviewItem.objects.bulk_create(items)

    preview.count_new = counts[CHANGE_NEW]
    preview.count_unchanged = counts[CHANGE_UNCHANGED]
    preview.count_updated = counts[CHANGE_UPDATED]
    preview.count_conflict = counts[CHANGE_CONFLICT]
    preview.save(update_fields=['count_new', 'count_unchanged', 'count_updated', 'count_conflict', 'updated_at'])

    sync.last_checked = timezone.now()
    sync.save(update_fields=['last_checked', 'updated_at'])

    _write_sync_log(
        sync,
        'SUCCESS',
        f'Diff preview {preview.uuid}: {counts[CHANGE_NEW]} new, '
        f'{counts[CHANGE_UNCHANGED]} unchanged, {counts[CHANGE_UPDATED]} updated, '
        f'{counts[CHANGE_CONFLICT]} conflict(s) across {len(entries)} file(s).',
    )

    return refresh_preview(preview)


def refresh_preview(preview: SyncPreview) -> SyncPreview:
    """Reload a preview with its items prefetched for serialization."""
    return SyncPreview.objects.prefetch_related('items').get(pk=preview.pk)


# ---------------------------------------------------------------------------
# Decisions
# ---------------------------------------------------------------------------


def normalize_decisions(decisions: Any) -> dict[int, str]:
    """Normalize request payloads to ``{item_pk: canonical_decision}``."""
    if decisions is None:
        return {}
    if isinstance(decisions, dict):
        raw_pairs = list(decisions.items())
    elif isinstance(decisions, (list, tuple)):
        raw_pairs = []
        for entry in decisions:
            if not isinstance(entry, dict):
                raise InvalidDecisionError('Decisions must be objects with "item" and "decision".')
            raw_pairs.append((entry.get('item') or entry.get('id'), entry.get('decision')))
    else:
        raise InvalidDecisionError('Decisions must be an object or a list of {item, decision}.')

    normalized: dict[int, str] = {}
    for raw_item, raw_decision in raw_pairs:
        try:
            item_pk = int(raw_item)
        except (TypeError, ValueError) as exc:
            raise InvalidDecisionError(f'Invalid preview item id: {raw_item!r}') from exc
        canonical = DECISION_ALIASES.get(str(raw_decision or '').strip().lower())
        if canonical not in VALID_DECISIONS:
            raise InvalidDecisionError(f'Invalid decision {raw_decision!r} for item {item_pk}.')
        normalized[item_pk] = canonical
    return normalized


def save_decisions(preview: SyncPreview, decisions: dict[int, str] | list | None) -> SyncPreview:
    """Persist user decisions for preview items."""
    normalized = normalize_decisions(decisions)
    if not normalized:
        return preview
    items_by_pk = {item.pk: item for item in preview.items.all()}
    for item_pk, decision in normalized.items():
        item = items_by_pk.get(item_pk)
        if item is None:
            raise InvalidDecisionError(f'Item {item_pk} does not belong to preview {preview.uuid}.')
        if item.apply_state == STATE_PUBLISHED:
            # Already applied; decisions on published items are irrelevant.
            continue
        item.decision = decision
        item.save(update_fields=['decision', 'updated_at'])
    return preview


# ---------------------------------------------------------------------------
# Apply / resume
# ---------------------------------------------------------------------------


def _staging_dir(preview: SyncPreview) -> Path:
    root = getattr(settings, 'SYNC_STAGING_ROOT', None) or os.path.join(tempfile.gettempdir(), 'tandoor_sync_staging')
    path = Path(root) / f'preview-{preview.pk}'
    path.mkdir(parents=True, exist_ok=True)
    return path


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _effective_decision(item: SyncPreviewItem) -> str:
    if item.decision != DECISION_PENDING:
        return item.decision
    if item.change_type in (CHANGE_NEW, CHANGE_UPDATED):
        return DECISION_REMOTE
    if item.change_type == CHANGE_UNCHANGED:
        return DECISION_SKIP
    return DECISION_PENDING  # conflict without a decision


def _verify_preview_revisions(source: RemoteSource, items: Iterable[SyncPreviewItem]) -> list[dict[str, Any]]:
    """Ensure the source still advertises exactly the previewed revisions.

    The confirm/apply path is only allowed to apply the revisions captured in
    the preview; a remote change since the preview forces a fresh preview.
    """
    stale: list[dict[str, Any]] = []
    for item in items:
        decision = _effective_decision(item)
        if decision != DECISION_REMOTE or not item.remote_revision:
            continue
        entry = RemoteEntry(identity=item.identity, path=item.file_path, name=item.name,
                            revision=item.remote_revision, size=item.size, modified=item.modified)
        try:
            current = source.current_revision(entry)
        except SyncSourceError:
            raise
        except Exception as exc:  # metadata failures must not silently apply
            raise SyncSourceError(f'Could not verify revision for {item.identity}: {exc}') from exc
        if current and current != item.remote_revision:
            stale.append({
                'item': item.pk,
                'identity': item.identity,
                'expected_revision': item.remote_revision,
                'current_revision': current,
            })
    return stale


def _get_or_create_cursor(sync: Sync, item: SyncPreviewItem) -> SyncFileState:
    cursor, created = SyncFileState.objects.get_or_create(
        sync=sync,
        identity=item.identity[:256],
        defaults={
            'space': sync.space,
            'storage': sync.storage,
            'file_path': item.file_path,
            'name': item.name,
            'last_remote_revision': item.remote_revision,
        },
    )
    if not created:
        cursor.file_path = item.file_path[:512]
        cursor.name = item.name[:128]
        cursor.last_remote_revision = item.remote_revision[:256]
        cursor.save(update_fields=['file_path', 'name', 'last_remote_revision', 'updated_at'])
    return cursor


def _publish_remote(sync: Sync, preview: SyncPreview, item: SyncPreviewItem, user: Any,
                    staged_path: str, checksum: str) -> Recipe:
    """Publish one staged file as a Recipe inside a single transaction.

    The item checkpoint transition to ``published`` and the cursor ledger row
    commit together with the Recipe, so a failure can never leave a
    half-imported recipe behind. Identity lookup plus the
    ``recipe_sync_identity_unique`` constraint make retries idempotent.
    """
    now = timezone.now()
    with transaction.atomic():
        cursor = _get_or_create_cursor(sync, item)
        recipe, _ = _find_local_counterpart(sync, RemoteEntry(
            identity=item.identity, path=item.file_path, name=item.name, revision=item.remote_revision))

        if recipe is None:
            try:
                # Nested savepoint so a racing duplicate (the partial unique
                # constraint) rolls back only the insert and stays recoverable.
                with transaction.atomic():
                    recipe = Recipe.objects.create(
                        name=(item.name or os.path.splitext(os.path.basename(item.file_path))[0] or item.identity)[:128],
                        storage=sync.storage,
                        file_uid=item.identity[:256],
                        file_path=item.file_path[:512],
                        created_by=user,
                        space=sync.space,
                        synced_file_revision=item.remote_revision[:256],
                        synced_at=now,
                    )
            except IntegrityError:
                # Concurrent/duplicate retry won the race; reuse the winner.
                recipe, _ = _find_local_counterpart(sync, RemoteEntry(
                    identity=item.identity, path=item.file_path, name=item.name))
                if recipe is None:
                    raise
        else:
            # Advance the external identity/revision markers without bumping
            # updated_at: the local metadata edits (the user's version) are
            # preserved and the stored timestamp stays the local baseline.
            Recipe.objects.filter(pk=recipe.pk).update(
                storage=sync.storage,
                file_uid=item.identity[:256],
                file_path=item.file_path[:512],
                synced_file_revision=item.remote_revision[:256],
                synced_at=now,
            )
            recipe.refresh_from_db()

        cursor.recipe = recipe
        cursor.synced_revision = item.remote_revision[:256]
        cursor.synced_local_updated_at = recipe.updated_at
        cursor.last_status = SyncPreviewItem.STATE_PUBLISHED
        cursor.save(update_fields=['recipe', 'synced_revision', 'synced_local_updated_at', 'last_status', 'updated_at'])

        item.cursor = cursor
        item.recipe = recipe
        item.apply_state = STATE_PUBLISHED
        item.applied_at = now
        item.checksum = checksum
        item.error = ''
        item.save(update_fields=['cursor', 'recipe', 'apply_state', 'applied_at', 'checksum', 'error', 'updated_at'])

    return recipe


def _resolve_keep_local(sync: Sync, item: SyncPreviewItem) -> None:
    """Record a user decision to keep the local version of a conflict."""
    cursor = _get_or_create_cursor(sync, item)
    cursor.resolved_remote_revision = item.remote_revision[:256]
    cursor.last_status = DECISION_LOCAL
    cursor.save(update_fields=['resolved_remote_revision', 'last_status', 'updated_at'])

    item.cursor = cursor
    item.apply_state = STATE_SKIPPED
    item.applied_at = timezone.now()
    item.error = ''
    item.save(update_fields=['cursor', 'apply_state', 'applied_at', 'error', 'updated_at'])


def apply_preview(preview: SyncPreview, user: Any, decisions: dict[int, str] | list | None = None,
                  source: RemoteSource | None = None) -> SyncPreview:
    """Apply (or resume applying) a preview.

    Safe to call repeatedly: published items are skipped, failed/staged items
    are retried and pending items continue from the first unfinished position.
    """
    if decisions is not None:
        save_decisions(preview, decisions)

    preview = SyncPreview.objects.prefetch_related('items').get(pk=preview.pk)
    sync = preview.sync

    # 1) Conflicts must be adjudicated before anything is applied.
    unresolved = [
        {
            'item': item.pk,
            'identity': item.identity,
            'name': item.name,
            'remote_revision': item.remote_revision,
            'local_revision': item.local_revision,
        }
        for item in preview.items.all()
        if item.change_type == CHANGE_CONFLICT and item.decision == DECISION_PENDING
        and item.apply_state not in (STATE_PUBLISHED, STATE_SKIPPED)
    ]
    if unresolved:
        raise UnresolvedConflictsError(unresolved)

    source = source or get_remote_source(sync)

    # 2) Only the previewed revisions may be applied; refuse if the manifest moved.
    actionable = [item for item in preview.items.all() if item.apply_state not in (STATE_PUBLISHED, STATE_SKIPPED)]
    stale = _verify_preview_revisions(source, actionable)
    if stale:
        raise StalePreviewError(stale)

    preview.status = PREVIEW_APPLYING
    preview.error = ''
    preview.save(update_fields=['status', 'error', 'updated_at'])

    staging_dir = _staging_dir(preview)
    published_now = 0
    failed_now = 0
    interrupted = False

    for item in preview.items.order_by('pk'):
        if item.apply_state == STATE_PUBLISHED:
            continue
        if item.apply_state == STATE_SKIPPED:
            continue

        decision = _effective_decision(item)

        if decision == DECISION_SKIP:
            item.apply_state = STATE_SKIPPED
            item.save(update_fields=['apply_state', 'updated_at'])
            continue

        if decision == DECISION_LOCAL:
            try:
                _resolve_keep_local(sync, item)
            except Exception as exc:  # pragma: no cover - defensive
                logger.exception('Failed to record keep_local decision for item %s', item.pk)
                item.apply_state = STATE_FAILED
                item.error = f'{type(exc).__name__}: {exc}'[:2000]
                item.save(update_fields=['apply_state', 'error', 'updated_at'])
                failed_now += 1
            continue

        if decision != DECISION_REMOTE:
            # Defensive: conflict without decision should have been caught above.
            item.apply_state = STATE_FAILED
            item.error = 'Conflict has no user decision.'
            item.save(update_fields=['apply_state', 'error', 'updated_at'])
            failed_now += 1
            continue

        # 3) Fetch with checkpointing. A fully staged file is reused on resume.
        item.attempts += 1
        item.apply_state = STATE_FETCHING
        item.error = ''
        item.save(update_fields=['attempts', 'apply_state', 'error', 'updated_at'])

        ext = Path(item.file_path or item.name).suffix[:16]
        final_staged = staging_dir / f'item-{item.pk}{ext}'
        part_path = staging_dir / f'item-{item.pk}.part'
        checksum = ''
        try:
            if item.apply_state == STATE_STAGED and item.staged_path and os.path.isfile(item.staged_path):
                staged_path = item.staged_path
                checksum = item.checksum or _sha256_file(staged_path)
            else:
                if os.path.exists(part_path):
                    os.remove(part_path)
                source.fetch(RemoteEntry(
                    identity=item.identity, path=item.file_path, name=item.name,
                    revision=item.remote_revision, size=item.size, modified=item.modified,
                ), str(part_path))

                if item.size is not None and os.path.getsize(part_path) != int(item.size):
                    raise SyncSourceError(
                        f'Size mismatch for {item.identity}: expected {item.size}, '
                        f'got {os.path.getsize(part_path)}')
                checksum = _sha256_file(str(part_path))
                shutil.move(str(part_path), str(final_staged))
                staged_path = str(final_staged)

                item.apply_state = STATE_STAGED
                item.staged_path = staged_path[:512]
                item.checksum = checksum
                item.save(update_fields=['apply_state', 'staged_path', 'checksum', 'updated_at'])

            # 4) Publish atomically (recipe + cursor + item checkpoint).
            _publish_remote(sync, preview, item, user, staged_path, checksum)
            published_now += 1
            try:
                if os.path.isfile(staged_path):
                    os.remove(staged_path)
            except OSError:
                logger.debug('Could not remove staged file %s', staged_path, exc_info=True)

        except SyncConnectionError as exc:
            # Connection dropped: persist the failure checkpoint and stop the
            # run so the remaining files stay pending for the resume call.
            interrupted = True
            failed_now += 1
            item.apply_state = STATE_FAILED
            item.error = f'connection_interrupted: {exc}'[:2000]
            item.save(update_fields=['apply_state', 'error', 'updated_at'])
            if os.path.exists(part_path):
                try:
                    os.remove(part_path)
                except OSError:
                    pass
            logger.warning('Sync preview %s interrupted at item %s: %s', preview.uuid, item.pk, exc)
            break
        except Exception as exc:  # per-item isolation: one bad file does not roll back others
            failed_now += 1
            item.apply_state = STATE_FAILED
            item.error = f'{type(exc).__name__}: {exc}'[:2000]
            item.save(update_fields=['apply_state', 'error', 'updated_at'])
            logger.exception('Sync item %s failed', item.pk)
            if os.path.exists(part_path):
                try:
                    os.remove(part_path)
                except OSError:
                    pass

    # 5) Derive the run status from durable item states.
    preview.refresh_from_db()
    states = list(preview.items.values_list('apply_state', flat=True))
    terminal_ok = all(state in (STATE_PUBLISHED, STATE_SKIPPED) for state in states)
    if terminal_ok:
        preview.status = PREVIEW_COMPLETED
        preview.applied_at = timezone.now()
        preview.error = ''
    elif interrupted:
        preview.status = PREVIEW_INTERRUPTED
        preview.error = 'Connection interrupted; progress is checkpointed and the apply can be resumed.'
    else:
        preview.status = PREVIEW_FAILED
        preview.error = 'One or more files failed; inspect item errors and retry the apply.'

    preview.applied_count = preview.items.filter(apply_state=STATE_PUBLISHED).count()
    preview.failed_count = preview.items.filter(apply_state=STATE_FAILED).count()
    preview.save(update_fields=['status', 'error', 'applied_at', 'applied_count', 'failed_count', 'updated_at'])

    sync.last_checked = timezone.now()
    sync.save(update_fields=['last_checked', 'updated_at'])

    _write_sync_log(
        sync,
        'SUCCESS' if preview.status == PREVIEW_COMPLETED else ('WARNING' if preview.status == PREVIEW_INTERRUPTED else 'ERROR'),
        f'Apply preview {preview.uuid}: status={preview.status}, published={preview.applied_count}, '
        f'failed={preview.failed_count} (this call published {published_now}).',
    )

    # Remove an empty staging directory after a fully successful run.
    if preview.status == PREVIEW_COMPLETED:
        try:
            shutil.rmtree(staging_dir, ignore_errors=True)
        except OSError:
            pass

    return refresh_preview(preview)


# ---------------------------------------------------------------------------
# Query helpers
# ---------------------------------------------------------------------------


def get_preview_or_404(preview_id: int, space_id: int) -> SyncPreview:
    return SyncPreview.objects.prefetch_related('items').get(pk=preview_id, space_id=space_id)
