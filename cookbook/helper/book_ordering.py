"""Manual ordering and versioned whole-book reordering for recipe books.

The ordering model is intentionally strict:

* every ``RecipeBookEntry`` has an explicit ``order`` position inside its book
  (the list API returns entries sorted by ``(order, pk)``);
* a reorder replaces the COMPLETE ordering of one book in a single atomic
  transaction;
* the submitted entry id list must cover exactly the currently sortable
  entries of that book -- duplicates, ids belonging to another book (or no
  longer existing) and omitted entries are all rejected with no partial write;
* the book carries an optimistic concurrency ``version``; a reorder must echo
  the version the client based its ordering on. A stale version raises
  :class:`BookReorderConflict` (HTTP 409) so two members editing the same book
  concurrently cannot silently overwrite each other's ordering.
"""

from django.db import transaction
from django.db.models import Case, F, IntegerField, Max, Value, When

from cookbook.models import RecipeBook, RecipeBookEntry


class BookReorderError(Exception):
    """The reorder request is invalid (mapped to HTTP 400)."""


class BookReorderConflict(BookReorderError):
    """The supplied book version is stale (mapped to HTTP 409)."""


def user_can_edit_book(user, book: RecipeBook) -> bool:
    """Return whether ``user`` may change the book's entries/order.

    This mirrors the authorization rule used by the recipe-book entry
    serializer: the book owner and users the book is shared with can edit its
    entries; superusers are allowed as well. Other space members and anonymous
    users cannot.
    """
    if not getattr(user, 'is_authenticated', False):
        return False
    if getattr(user, 'is_superuser', False):
        return True
    if book.created_by_id == getattr(user, 'pk', None):
        return True
    return book.shared.filter(pk=getattr(user, 'pk', None)).exists()


def next_entry_order(book: RecipeBook) -> int:
    """Return the position a newly added entry should receive (after all)."""
    current_max = RecipeBookEntry.objects.filter(book=book).aggregate(max_order=Max('order'))['max_order']
    return (current_max if current_max is not None else -1) + 1


def sortable_entry_ids(book: RecipeBook) -> list[int]:
    """Current sortable entry ids of the book in their visible order."""
    return list(
        RecipeBookEntry.objects.filter(book=book).order_by('order', 'pk').values_list('id', flat=True)
    )


def _validate_exact_cover(book: RecipeBook, entry_ids: list[int]) -> None:
    """Validate that ``entry_ids`` are a duplicate-free exact cover of the book's entries.

    Raises :class:`BookReorderError` describing the first violated rule. No
    database writes are performed here.
    """
    if not isinstance(entry_ids, list) or not entry_ids:
        # An empty list is only valid for a book that currently has no entries.
        current_count = RecipeBookEntry.objects.filter(book=book).count()
        if entry_ids == [] and current_count == 0:
            return
        raise BookReorderError('A reorder must list every entry of the book exactly once.')

    if len(entry_ids) != len(set(entry_ids)):
        seen: set[int] = set()
        duplicates: list[int] = []
        for entry_id in entry_ids:
            if entry_id in seen and entry_id not in duplicates:
                duplicates.append(entry_id)
            seen.add(entry_id)
        raise BookReorderError(f'Duplicate entry ids in reorder request: {", ".join(map(str, duplicates))}.')

    current_ids = set(RecipeBookEntry.objects.filter(book=book).values_list('id', flat=True))
    supplied_ids = set(entry_ids)

    cross_book_or_unknown = supplied_ids - current_ids
    missing = current_ids - supplied_ids

    if cross_book_or_unknown:
        raise BookReorderError(
            f'Entry ids {sorted(cross_book_or_unknown)} do not belong to book {book.pk} '
            '(cross-book or unknown entry ids are not allowed).'
        )
    if missing:
        raise BookReorderError(
            f'Reorder request must cover all {len(current_ids)} current entries of book {book.pk}; '
            f'missing entry ids: {sorted(missing)}.'
        )


def reorder_book_entries(book: RecipeBook, expected_version: int, entry_ids: list[int]) -> tuple[int, list[tuple[int, int]]]:
    """Atomically replace the full entry ordering of ``book``.

    :param book: the book to reorder (already authorization-checked by caller).
    :param expected_version: version the client loaded; must equal ``book.version``.
    :param entry_ids: every current entry id of the book, exactly once, in the
        desired new order.
    :return: ``(new_version, [(entry_id, position), ...])`` in applied order.
    :raises BookReorderError: validation failure (HTTP 400).
    :raises BookReorderConflict: stale version (HTTP 409).

    Validation is performed before opening the write transaction so a rejected
    request never touches any row. Inside the transaction the conditional
    version update is the first write statement: it is an atomic optimistic-lock
    compare-and-set that serializes concurrent reorders on both PostgreSQL and
    SQLite -- exactly one transaction matches the expected version; the loser
    updates zero rows and raises a conflict without writing any order. Entry
    membership changes bump ``RecipeBook.version`` via signals, so a validation
    snapshot racing an add/remove is covered by the same check.
    """
    # Validate the complete payload first; no database writes happen here.
    _validate_exact_cover(book, entry_ids)

    with transaction.atomic():
        version_bumped = RecipeBook.objects.filter(pk=book.pk, version=expected_version).update(
            version=F('version') + 1
        )
        if version_bumped == 0:
            current_version = RecipeBook.objects.filter(pk=book.pk).values_list('version', flat=True).first()
            raise BookReorderConflict(
                f'Book {book.pk} version conflict: expected version {expected_version}, '
                f'current version is {current_version}. Reload the book and resubmit the new order.'
            )

        # Apply all positions in a single UPDATE ... CASE statement. Together
        # with the surrounding transaction this is all-or-nothing.
        whens = [When(pk=entry_id, then=Value(position)) for position, entry_id in enumerate(entry_ids)]
        RecipeBookEntry.objects.filter(book=book, pk__in=entry_ids).update(
            order=Case(*whens, output_field=IntegerField())
        )

    new_version = expected_version + 1
    return new_version, [(entry_id, position) for position, entry_id in enumerate(entry_ids)]
