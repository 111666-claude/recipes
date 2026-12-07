"""Attribution of CookLog ratings/comments to a MealPlan occurrence.

A meal plan is the schedule ("what the family cooked on that occasion"); a
CookLog is a member's completed cooking record (rating + remark). This module
owns the link between the two and the invariant that each member leaves at most
one CookLog per meal plan while every member of the household may leave their
own.

The hard uniqueness guarantee is the partial unique constraint
``cooklog_unique_mealplan_user`` on ``(meal_plan, created_by)``; the upsert
helpers below make repeated (and concurrent) submissions converge on the same
row instead of surfacing a duplicate.
"""

import time

from django.db import IntegrityError, OperationalError, transaction
from django.db.models import Avg, Count

from cookbook.models import CookLog, MealPlan

# Rating scale used by the Tandoor star widget (1..5); null means "no rating".
MIN_RATING = 1
MAX_RATING = 5

# Transient SQLite writer contention under threaded concurrency is retried;
# PostgreSQL enforces the unique constraint and does not need this.
_LOCK_RETRIES = 5
_LOCK_RETRY_DELAY = 0.05


class MealPlanCookLogError(Exception):
    """Base class for meal-plan cook-log failures."""

    status_code = 400
    code = 'meal_plan_cook_log_error'


class MealPlanNotFoundError(MealPlanCookLogError):
    """The referenced meal plan does not exist in the active space."""

    status_code = 404
    code = 'meal_plan_not_found'


class MealPlanPermissionError(MealPlanCookLogError):
    """The requesting user may not see (or cook from) the meal plan."""

    status_code = 403
    code = 'meal_plan_permission_denied'


class InvalidCookLogPayloadError(MealPlanCookLogError):
    """Rating/servings payload is invalid."""

    status_code = 400
    code = 'invalid_cook_log_payload'


def validate_rating(rating):
    if rating is None:
        return None
    if isinstance(rating, bool) or not isinstance(rating, int):
        # DRF normally hands us an int; tolerate numeric strings/decimals.
        try:
            rating = int(rating)
        except (TypeError, ValueError):
            raise InvalidCookLogPayloadError('Rating must be an integer between 1 and 5.')
    if rating < MIN_RATING or rating > MAX_RATING:
        raise InvalidCookLogPayloadError(f'Rating must be between {MIN_RATING} and {MAX_RATING}.')
    return rating


def get_space_meal_plan(meal_plan_id, space):
    """Return the meal plan with ``id`` in ``space`` or raise NotFoundError.

    Looking the plan up through the space-filtered manager is the first line
    of the cross-space boundary: an id from another space is indistinguishable
    from a non-existent one.
    """
    if meal_plan_id is None:
        raise MealPlanNotFoundError('Meal plan is required.')
    try:
        meal_plan_id = int(meal_plan_id)
    except (TypeError, ValueError):
        raise MealPlanNotFoundError('Invalid meal plan id.')
    meal_plan = MealPlan.objects.filter(pk=meal_plan_id, space=space).first()
    if meal_plan is None:
        raise MealPlanNotFoundError('Meal plan not found.')
    return meal_plan


def _apply_fields(cook_log, rating=None, comment=None, servings=None, provided=None):
    """Apply only the fields the caller explicitly supplied.

    ``provided`` is the set of field names present in the request payload so
    that a retry which omits e.g. the comment does not wipe an earlier remark.
    """
    provided = provided or set()
    update_fields = []

    if 'rating' in provided:
        cook_log.rating = validate_rating(rating)
        update_fields.append('rating')
    if 'comment' in provided:
        cook_log.comment = comment or None
        update_fields.append('comment')
    if 'servings' in provided:
        cook_log.servings = servings
        update_fields.append('servings')
    return update_fields


def upsert_meal_plan_cook_log(*, meal_plan, user, rating=None, comment=None, servings=None,
                              provided=None):
    """Create or return the caller's CookLog for ``meal_plan``.

    Returns ``(cook_log, created)``. Concurrent callers for the same
    ``(meal_plan, user)`` converge on a single record thanks to the partial
    unique constraint and IntegrityError recovery.
    """
    provided = provided or set()
    validate_rating(rating)

    def _existing():
        return CookLog.objects.filter(meal_plan=meal_plan, created_by=user).first()

    # Fast path for the common sequential retry: the record already exists.
    existing = _existing()
    if existing is not None:
        update_fields = _apply_fields(existing, rating, comment, servings, provided)
        if update_fields:
            existing.save(update_fields=update_fields + ['updated_at'])
        return existing, False

    last_lock_error = None
    for attempt in range(_LOCK_RETRIES + 1):
        try:
            # The savepoint (nested atomic) lets us recover from the unique
            # violation without poisoning an outer transaction (e.g. pytest's
            # per-test transaction).
            with transaction.atomic():
                cook_log = CookLog.objects.create(
                    recipe=meal_plan.recipe,
                    meal_plan=meal_plan,
                    created_by=user,
                    space=meal_plan.space,
                    rating=validate_rating(rating),
                    comment=(comment or None) if 'comment' in provided else None,
                    servings=servings if 'servings' in provided else None,
                )
            return cook_log, True
        except IntegrityError:
            # A concurrent retry won the insert; converge to the persisted row
            # and make sure the latest payload is reflected on it.
            winner = _existing()
            if winner is None:  # pragma: no cover - constraint race should leave a row
                raise
            update_fields = _apply_fields(winner, rating, comment, servings, provided)
            if update_fields:
                winner.save(update_fields=update_fields + ['updated_at'])
            return winner, False
        except OperationalError as exc:  # SQLite "database is locked" under threads
            last_lock_error = exc
            if attempt >= _LOCK_RETRIES:
                break
            time.sleep(_LOCK_RETRY_DELAY * (attempt + 1))

    # Under sustained lock contention, fall back to reading the converged row;
    # the unique constraint still guarantees there is at most one.
    winner = _existing()
    if winner is not None:
        return winner, False
    raise last_lock_error or MealPlanCookLogError('Could not save cooking record.')


def meal_plan_cook_summary(meal_plan):
    """Visible aggregate of all member CookLogs attached to a meal plan."""
    qs = CookLog.objects.filter(meal_plan=meal_plan)
    agg = qs.aggregate(
        cook_log_count=Count('id'),
        cook_rating_count=Count('rating'),
        cook_rating_average=Avg('rating'),
    )
    average = agg['cook_rating_average']
    if average is not None:
        # Avg over integers may come back as float or Decimal depending on the
        # backend; normalize to a rounded JSON-friendly float.
        average = round(float(average), 2)
    return {
        'cook_log_count': agg['cook_log_count'] or 0,
        'cook_count': agg['cook_log_count'] or 0,
        'cook_rating_count': agg['cook_rating_count'] or 0,
        'cook_rating_average': average,
        'average_rating': average,
        'rating_average': average,
        'cook_rating': average,
    }
