"""Filter subscription evaluation and notification bookkeeping.

A subscription lets a user receive notifications when a recipe changes from
not matching an accessible RECIPE :class:`CustomFilter` to matching it.

The design is built around four guarantees required by the feature:

* Notifications only fire on the false -> true matching edge. The current
  state of every (subscription, recipe) pair is persisted in
  :class:`FilterMatchState`, so repeat saves, retried requests and duplicate
  events cannot re-notify.
* A recipe created while a subscription exists and matching on creation is a
  real edge and notifies; matching recipes that already existed when the
  subscription was created are stored as a silent baseline instead.
* Evaluation always runs through the subscriber's eyes: a recipe that is not
  visible to a subscriber (private recipes of another household) is treated as
  non-matching, and only recipe ids, never titles, are ever written for it.
* All bookkeeping is idempotent and fault tolerant so notification handling
  can never break a recipe write.
"""
import json
import logging

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from django_scopes import scopes_disabled

from cookbook.helper.recipe_search import RecipeSearch
from cookbook.models import (
    CookLog,
    CustomFilter,
    FilterMatchState,
    FilterNotification,
    FilterSubscription,
    Ingredient,
    Recipe,
    Step,
    UserSpace,
    ViewLog,
)

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# Access helpers
# --------------------------------------------------------------------------- #

def user_can_access_filter(user, custom_filter):
    """Mirror the access rule used by the recipe search API for CustomFilters."""
    if not user or not user.is_authenticated or custom_filter is None:
        return False
    return CustomFilter.objects.filter(
        Q(pk=custom_filter.pk)
        & (Q(created_by=user) | Q(shared=user) | Q(recipebook__shared=user))
    ).exists()


def _user_in_space(user, space):
    return UserSpace.objects.filter(user=user, space=space).exists()


def _is_space_member(user, space):
    """Public recipes are visible to any user with a UserSpace in the space.

    Group membership is read straight from the database instead of going
    through :func:`has_group_permission`, whose result is cached and would lag
    behind a group change that just happened.
    """
    return UserSpace.objects.filter(
        user=user, space=space, groups__name__in=('guest', 'user', 'admin')
    ).exists()


def _is_recipe_visible(user, space, recipe, is_member=None):
    """Visibility check without an HTTP request.

    Equivalent to :func:`cookbook.helper.permission_helper.has_recipe_permission`
    for normal (non share-link) access. ``is_member`` may be supplied when many
    recipes are evaluated in one batch to avoid repeated permission lookups.
    """
    if recipe.space_id != space.pk:
        return False
    if recipe.private:
        if recipe.created_by_id == user.id:
            return True
        return recipe.shared.filter(pk=user.id).exists()
    if is_member is None:
        is_member = _is_space_member(user, space)
    return is_member


# --------------------------------------------------------------------------- #
# Filter evaluation
# --------------------------------------------------------------------------- #

def _build_subscriber_request(user, space):
    """Minimal request object accepted by :class:`RecipeSearch`."""
    user_space = UserSpace.objects.filter(user=user, space=space).first()
    return type('SubscriptionRequest', (), {
        'user': user,
        'space': space,
        'user_space': user_space,
    })()


def evaluate_filter(custom_filter, user, space, recipes=None):
    """Return the ids of ``recipes`` (or all space recipes) matching the filter.

    Reuses the exact same :class:`RecipeSearch` pipeline as the interactive
    recipe search, evaluating against a frozen copy of the filter expression.
    The interactive search applies visibility in the view layer, so it is
    enforced here explicitly: invisible recipes can never be returned.
    """
    params = json.loads(custom_filter.search)
    request = _build_subscriber_request(user, space)
    search = RecipeSearch(request, **params)
    if recipes is None:
        recipes = Recipe.objects.filter(space=space)
    candidate_ids = set(recipes.values_list('id', flat=True))
    matching_ids = set(search.get_queryset(
        Recipe.objects.filter(pk__in=candidate_ids)
    ).values_list('id', flat=True))
    is_member = _is_space_member(user, space)
    visible_ids = {
        recipe.pk for recipe in Recipe.objects.filter(pk__in=matching_ids)
        if _is_recipe_visible(user, space, recipe, is_member=is_member)
    }
    return matching_ids & candidate_ids & visible_ids


# --------------------------------------------------------------------------- #
# State / notification transitions
# --------------------------------------------------------------------------- #

def _close_unread_notifications(subscription, recipe_ids):
    """Mark unread notifications for the given recipes as read."""
    if not recipe_ids:
        return
    FilterNotification.objects.filter(
        subscription=subscription, recipe_id__in=recipe_ids, is_read=False
    ).update(is_read=True, read_at=timezone.now())


def _notify_on_edge(subscription, recipe):
    """Create an unread notification for a false -> true edge.

    The partial unique constraint on (subscription, recipe) where is_read is
    false makes this safe against duplicate signals and retries.
    """
    try:
        with transaction.atomic():
            FilterNotification.objects.create(
                subscription=subscription,
                recipe=recipe,
                space=subscription.space,
            )
    except IntegrityError:
        # an unread notification for this pair already exists - nothing to do
        pass


def _upsert_state(subscription, recipe, matched):
    """Persist the current match state and return ``(state, was_created)``."""
    try:
        with transaction.atomic():
            return FilterMatchState.objects.create(
                subscription=subscription,
                recipe=recipe,
                space=subscription.space,
                matched=matched,
            ), True
    except IntegrityError:
        state = FilterMatchState.objects.get(subscription=subscription, recipe=recipe)
        if state.matched != matched:
            state.matched = matched
            state.save(update_fields=['matched', 'updated_at'])
        return state, False


def _evaluate_subscription_for_recipe(subscription, recipe, is_new_recipe=False):
    """Run one (subscription, recipe) through the full state machine."""
    user = subscription.user
    space = subscription.space

    # defensive: access revocation normally deletes the subscription outright
    if not _user_in_space(user, space) or not user_can_access_filter(user, subscription.custom_filter):
        _upsert_state(subscription, recipe, False)
        _close_unread_notifications(subscription, [recipe.id])
        return

    is_member = _is_space_member(user, space)
    visible = _is_recipe_visible(user, space, recipe, is_member=is_member)
    matched = False
    if visible:
        try:
            matched = recipe.id in evaluate_filter(
                subscription.custom_filter, user, space,
                recipes=Recipe.objects.filter(pk=recipe.pk),
            )
        except Exception:
            logger.exception('filter subscription %s failed to evaluate recipe %s', subscription.pk, recipe.pk)
            return

    state, created = _upsert_state(subscription, recipe, matched)
    if created:
        # no prior state: a brand new recipe matching on creation is a genuine
        # edge, while a backfilled state must stay silent
        if is_new_recipe and matched:
            _notify_on_edge(subscription, recipe)
        return

    if matched:
        _notify_on_edge(subscription, recipe)
    else:
        _close_unread_notifications(subscription, [recipe.id])


# --------------------------------------------------------------------------- #
# Public entry points (called from signals and the API)
# --------------------------------------------------------------------------- #

def process_recipe(recipe, is_new_recipe=False):
    """Re-evaluate every active subscription in the recipe's space."""
    if recipe is None:
        return
    with scopes_disabled():
        subscription_ids = list(FilterSubscription.objects.filter(
            space_id=recipe.space_id
        ).values_list('id', flat=True))
        for subscription_id in subscription_ids:
            try:
                subscription = FilterSubscription.objects.select_related('custom_filter', 'user').get(pk=subscription_id)
                _evaluate_subscription_for_recipe(subscription, recipe, is_new_recipe=is_new_recipe)
            except Exception:
                logger.exception('failed to process subscription %s for recipe %s', subscription_id, recipe.pk)


def reprocess_subscription(subscription):
    """Re-evaluate every recipe of the space for one subscription.

    Used when a subscription is created (baseline backfill, no notifications)
    and when the underlying filter expression changes (edge notifications only
    for recipes that newly become matching and visible).
    """
    with scopes_disabled():
        subscription = FilterSubscription.objects.select_related('custom_filter', 'user').get(pk=subscription.pk)
        space = subscription.space
        user = subscription.user
        filter_obj = subscription.custom_filter

        if not _user_in_space(user, space) or not user_can_access_filter(user, filter_obj):
            subscription.delete()
            return

        is_member = _is_space_member(user, space)
        visible_recipes = [
            recipe for recipe in Recipe.objects.filter(space=space)
            if _is_recipe_visible(user, space, recipe, is_member=is_member)
        ]
        try:
            matching_ids = evaluate_filter(
                filter_obj, user, space,
                recipes=Recipe.objects.filter(pk__in=[r.pk for r in visible_recipes]),
            )
        except Exception:
            logger.exception('failed to re-evaluate subscription %s', subscription.pk)
            return

        for recipe in Recipe.objects.filter(space=space):
            matched = recipe.pk in matching_ids
            state, created = _upsert_state(subscription, recipe, matched)
            if created:
                # baseline backfill: never notify for pre-existing matches
                continue
            if matched:
                _notify_on_edge(subscription, recipe)
            else:
                _close_unread_notifications(subscription, [recipe.pk])

        # all currently non-matching (including invisible) states must not
        # carry an unread notification
        _close_unread_notifications(subscription, list(
            FilterMatchState.objects.filter(subscription=subscription, matched=False)
            .values_list('recipe_id', flat=True)
        ))


def reprocess_filter(custom_filter):
    """Re-evaluate every subscription of a filter whose expression changed."""
    with scopes_disabled():
        subscription_ids = list(
            FilterSubscription.objects.filter(custom_filter=custom_filter).values_list('id', flat=True)
        )
    for subscription_id in subscription_ids:
        try:
            reprocess_subscription(FilterSubscription.objects.get(pk=subscription_id))
        except Exception:
            logger.exception('failed to reprocess filter %s subscription %s', custom_filter.pk, subscription_id)


def prune_inaccessible_subscriptions(custom_filter):
    """Delete subscriptions whose user lost access to the filter."""
    with scopes_disabled():
        subscriptions = list(
            FilterSubscription.objects.filter(custom_filter=custom_filter).select_related('user')
        )
        for subscription in subscriptions:
            if not user_can_access_filter(subscription.user, custom_filter):
                subscription.delete()


def delete_user_subscriptions(user, space):
    """Remove all subscriptions of a user who left a space (cascade cleans up)."""
    with scopes_disabled():
        FilterSubscription.objects.filter(user=user, space=space).delete()


def recipes_for_related_ids(model, ids, space_id):
    """Resolve recipe ids affected by a save/delete on a related model."""
    if not ids:
        return []
    with scopes_disabled():
        if model is Ingredient:
            return list(Recipe.objects.filter(
                space_id=space_id, steps__ingredients__in=ids
            ).values_list('id', flat=True).distinct())
        if model is Step:
            return list(Recipe.objects.filter(
                space_id=space_id, steps__in=ids
            ).values_list('id', flat=True).distinct())
        if model in (CookLog, ViewLog):
            return list(Recipe.objects.filter(
                space_id=space_id, **{f'{model.__name__.lower()}__in': ids}
            ).values_list('id', flat=True).distinct())
    return []


def process_related(model, instance):
    """Re-evaluate subscriptions for every recipe touched by ``instance``."""
    if instance is None:
        return
    with scopes_disabled():
        recipe_ids = recipes_for_related_ids(model, [instance.pk], instance.space_id)
        recipes = list(Recipe.objects.filter(pk__in=recipe_ids))
    for recipe in recipes:
        process_recipe(recipe)


def process_space_recipes(space_id):
    """Re-evaluate every recipe of a space (used on UserSpace group changes)."""
    with scopes_disabled():
        recipes = list(Recipe.objects.filter(space_id=space_id))
    for recipe in recipes:
        process_recipe(recipe)


def get_filter_search(custom_filter_id):
    """Read a filter expression without relying on an active scope."""
    with scopes_disabled():
        return CustomFilter.objects.filter(pk=custom_filter_id).values_list('search', flat=True).first()


def prune_recipe_book_filters(recipe_book):
    """Refresh subscriptions of every filter attached to a shared book."""
    with scopes_disabled():
        filters = list(CustomFilter.objects.filter(recipebook=recipe_book))
    for custom_filter in filters:
        prune_inaccessible_subscriptions(custom_filter)
