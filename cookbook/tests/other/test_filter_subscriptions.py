"""Tests for CustomFilter subscription matching, notifications and privacy.

The notification contract verified here:

* only the false -> true matching edge creates a notification;
* baseline backfill, duplicate saves and retried events never re-notify;
* deleting recipes, revoking access or editing the filter updates the
  subscription state promptly;
* private recipes of another household never leak their title to a
  subscriber who cannot see them.
"""
import json

import pytest
from django.contrib.auth.models import Group
from django_scopes import scopes_disabled

from cookbook.helper.filter_subscription_helper import (
    evaluate_filter,
    process_recipe,
    reprocess_filter,
    reprocess_subscription,
    user_can_access_filter,
)
from cookbook.models import (
    CustomFilter,
    FilterMatchState,
    FilterNotification,
    FilterSubscription,
    Household,
    UserSpace,
)
from cookbook.tests.factories import KeywordFactory, RecipeFactory, UserFactory


def _user_in_space(space, group='user'):
    user = UserFactory(space=space)
    user_space = UserSpace.objects.create(user=user, space=space, active=True)
    user_space.groups.add(Group.objects.get(name=group))
    return user


def _recipe(space, user, name, *keywords, private=False):
    recipe = RecipeFactory.create(
        space=space, created_by=user, name=name,
        steps__count=0, keywords__count=0, private=private,
    )
    for keyword in keywords:
        recipe.keywords.add(keyword)
    return recipe


def _keyword_filter(space, user, keyword):
    return CustomFilter.objects.create(
        name=f'kw filter {keyword.pk}',
        type=CustomFilter.RECIPE,
        search=json.dumps({'keywords_or': [keyword.pk]}),
        space=space,
        created_by=user,
    )


def _notifications(subscription):
    return list(
        FilterNotification.objects.filter(subscription=subscription)
        .order_by('pk')
        .values_list('recipe_id', 'is_read')
    )


@pytest.fixture(autouse=True)
def disable_scopes():
    with scopes_disabled():
        yield


@pytest.fixture
def subscription_world(space_1):
    """Two households, two users, one shared keyword filter and three recipes."""
    with scopes_disabled():
        household_a = Household.objects.create(name='Household A', space=space_1)
        household_b = Household.objects.create(name='Household B', space=space_1)

        alice = _user_in_space(space_1)
        bob = _user_in_space(space_1)
        UserSpace.objects.filter(user=alice).update(household=household_a)
        UserSpace.objects.filter(user=bob).update(household=household_b)

        keyword = KeywordFactory.create(space=space_1)
        custom_filter = _keyword_filter(space_1, alice, keyword)
        # alice shares the filter so bob (second household) may subscribe too
        custom_filter.shared.add(bob)

        # r_public starts non-matching; r_private is bobs private recipe
        r_public = _recipe(space_1, alice, 'Public Stew')
        r_private = _recipe(space_1, bob, 'Bobs Secret Stew', private=True)
        r_other = _recipe(space_1, alice, 'Public Cake')

        subscription = FilterSubscription.objects.create(
            custom_filter=custom_filter, user=bob, space=space_1,
        )
        reprocess_subscription(subscription)

        return {
            'space': space_1,
            'household_a': household_a,
            'household_b': household_b,
            'alice': alice,
            'bob': bob,
            'keyword': keyword,
            'filter': custom_filter,
            'subscription': subscription,
            'r_public': r_public,
            'r_private': r_private,
            'r_other': r_other,
        }


class TestSubscriptionStateMachine:
    """The fixed-expression, three-modification, two-household scenario."""

    def test_baseline_backfill_creates_no_notifications(self, subscription_world):
        subscription = subscription_world['subscription']
        # baseline states exist for every recipe, but nothing is notified
        assert FilterMatchState.objects.filter(subscription=subscription).count() == 3
        assert FilterNotification.objects.filter(subscription=subscription).count() == 0

    def test_three_modifications_notify_only_on_edges(self, subscription_world):
        world = subscription_world
        subscription, keyword = world['subscription'], world['keyword']
        r_public, r_other = world['r_public'], world['r_other']

        # modification 1: public recipe becomes matching -> one notification
        r_public.keywords.add(keyword)
        process_recipe(r_public)
        assert _notifications(subscription) == [(r_public.id, False)]

        # modification 2: an unrelated save of the still matching recipe
        # (duplicate event / retry) must not create another notification
        r_public.name = 'Public Stew v2'
        r_public.save()
        process_recipe(r_public)
        assert _notifications(subscription) == [(r_public.id, False)]

        # modification 3: the recipe stops matching -> notification closes,
        # and a later re-match creates a fresh unread notification
        r_public.keywords.remove(keyword)
        process_recipe(r_public)
        assert _notifications(subscription) == [(r_public.id, True)]

        r_public.keywords.add(keyword)
        process_recipe(r_public)
        assert _notifications(subscription) == [(r_public.id, True), (r_public.id, False)]

        # r_other never matched, so it must never appear in the notifications
        assert r_other.id not in [row[0] for row in _notifications(subscription)]

    def test_idempotent_notification_creation(self, subscription_world):
        """Directly retrying notification creation cannot duplicate it."""
        world = subscription_world
        subscription = world['subscription']
        keyword = world['keyword']
        recipe = world['r_public']

        recipe.keywords.add(keyword)
        process_recipe(recipe)
        # simulate a signal retry / duplicated event
        process_recipe(recipe)
        process_recipe(recipe)
        unread = FilterNotification.objects.filter(
            subscription=subscription, recipe=recipe, is_read=False
        )
        assert unread.count() == 1

    def test_recipe_delete_removes_state_and_notifications(self, subscription_world):
        world = subscription_world
        subscription, keyword = world['subscription'], world['keyword']
        recipe = world['r_public']

        recipe.keywords.add(keyword)
        process_recipe(recipe)
        assert FilterNotification.objects.filter(subscription=subscription).count() == 1

        recipe.delete()
        assert not FilterMatchState.objects.filter(subscription=subscription, recipe_id=recipe.id).exists()
        assert not FilterNotification.objects.filter(subscription=subscription, recipe_id=recipe.id).exists()

    def test_filter_modification_re_evaluates_with_edges_only(self, subscription_world):
        """Editing the filter expression notifies only newly matching recipes."""
        world = subscription_world
        subscription = world['subscription']
        r_public, r_other = world['r_public'], world['r_other']
        # both non-matching at baseline, so no notifications exist
        assert FilterNotification.objects.filter(subscription=subscription).count() == 0

        # change the filter to match every recipe (empty expression)
        world['filter'].search = json.dumps({})
        world['filter'].save()

        # every recipe visible to bob crosses the false -> true edge
        # (bobs own private recipe is visible to bob, alices is not)
        visible_recipe_ids = {r_public.id, r_other.id, world['r_private'].id}
        notified = set(
            FilterNotification.objects.filter(subscription=subscription, is_read=False)
            .values_list('recipe_id', flat=True)
        )
        assert notified == visible_recipe_ids

        # restoring the expression closes all notifications
        world['filter'].search = json.dumps({'keywords_or': [world['keyword'].pk]})
        world['filter'].save()
        assert not FilterNotification.objects.filter(subscription=subscription, is_read=False).exists()

    def test_private_recipe_of_other_household_never_leaks(self, subscription_world):
        """Bob cannot see Alice's private recipe: no title leak, no notification."""
        world = subscription_world
        subscription, keyword = world['subscription'], world['keyword']
        alice = world['alice']

        secret = _recipe(world['space'], alice, 'Alice Private Secret', keyword, private=True)
        process_recipe(secret)

        # the subscriber has a state row but it records a non-match
        state = FilterMatchState.objects.get(subscription=subscription, recipe=secret)
        assert state.matched is False
        assert not FilterNotification.objects.filter(subscription=subscription, recipe=secret).exists()

        # even the matching machinery, evaluated as bob, must not surface it
        visible_ids = evaluate_filter(world['filter'], world['bob'], world['space'])
        assert secret.id not in visible_ids

        # and nothing in the notification table can resolve the secret title
        assert not FilterNotification.objects.filter(
            subscription=subscription, recipe__name='Alice Private Secret'
        ).exists()

    def test_private_recipe_becomes_visible_after_share(self, subscription_world):
        """Sharing the private recipe with the subscriber opens the edge."""
        world = subscription_world
        subscription, keyword = world['subscription'], world['keyword']
        alice, bob = world['alice'], world['bob']

        secret = _recipe(world['space'], alice, 'Shared Private', keyword, private=True)
        process_recipe(secret)
        assert not FilterNotification.objects.filter(subscription=subscription, recipe=secret).exists()

        secret.shared.add(bob)
        process_recipe(secret)
        assert FilterNotification.objects.filter(
            subscription=subscription, recipe=secret, is_read=False
        ).count() == 1

    def test_visibility_revoked_deletes_subscription(self, subscription_world):
        """Removing the user from the space deletes the subscription cascade."""
        world = subscription_world
        subscription, keyword = world['subscription'], world['keyword']
        recipe = world['r_public']

        recipe.keywords.add(keyword)
        process_recipe(recipe)
        assert FilterNotification.objects.filter(subscription=subscription, is_read=False).count() == 1

        UserSpace.objects.filter(user=world['bob']).delete()
        # the subscription and all its derived state/notifications are gone
        assert not FilterSubscription.objects.filter(pk=subscription.pk).exists()
        assert not FilterNotification.objects.filter(subscription=subscription).exists()
        assert not FilterMatchState.objects.filter(subscription=subscription).exists()

    def test_filter_access_revoked_through_unshare(self, subscription_world):
        """Unsharing the filter deletes the now inaccessible subscription."""
        world = subscription_world
        subscription, keyword = world['subscription'], world['keyword']
        bob, custom_filter = world['bob'], world['filter']
        recipe = world['r_public']

        recipe.keywords.add(keyword)
        process_recipe(recipe)
        assert FilterNotification.objects.filter(subscription=subscription, is_read=False).count() == 1
        assert user_can_access_filter(bob, custom_filter)

        custom_filter.shared.remove(bob)
        assert not user_can_access_filter(bob, custom_filter)
        assert not FilterSubscription.objects.filter(pk=subscription.pk).exists()
        assert not FilterNotification.objects.filter(subscription=subscription).exists()

    def test_new_recipe_matching_on_creation_notifies(self, subscription_world):
        """A recipe created after the subscription and matching immediately notifies."""
        world = subscription_world
        subscription, keyword = world['subscription'], world['keyword']

        new_recipe = _recipe(world['space'], world['alice'], 'Brand New Match', keyword)
        # the post_save signal already processed it, but assert via the helper too
        process_recipe(new_recipe, is_new_recipe=True)

        assert FilterNotification.objects.filter(
            subscription=subscription, recipe=new_recipe, is_read=False
        ).count() == 1

    def test_new_recipe_not_matching_on_creation_stays_silent(self, subscription_world):
        """A non matching new recipe must not notify, even after a save retry."""
        world = subscription_world
        subscription = world['subscription']

        new_recipe = _recipe(world['space'], world['alice'], 'Brand New Miss')
        process_recipe(new_recipe, is_new_recipe=True)
        process_recipe(new_recipe, is_new_recipe=True)

        assert FilterNotification.objects.filter(subscription=subscription).count() == 0
        assert FilterMatchState.objects.filter(
            subscription=subscription, recipe=new_recipe, matched=False
        ).exists()

    def test_signal_chain_end_to_end(self, subscription_world):
        """Real ORM saves (no direct helper calls) drive the full sequence."""
        world = subscription_world
        subscription, keyword = world['subscription'], world['keyword']

        # create matching recipe: the post_save signal alone must notify
        created = _recipe(world['space'], world['alice'], 'Signal Match', keyword)
        assert FilterNotification.objects.filter(
            subscription=subscription, recipe=created, is_read=False
        ).count() == 1

        # an unrelated save (duplicate event) does not duplicate
        created.name = 'Signal Match v2'
        created.save()
        assert FilterNotification.objects.filter(
            subscription=subscription, recipe=created
        ).count() == 1

        # losing the match closes the notification through the m2m signal
        created.keywords.remove(keyword)
        assert not FilterNotification.objects.filter(
            subscription=subscription, recipe=created, is_read=False
        ).exists()

    def test_two_households_get_independent_sequences(self, subscription_world):
        """Alice and Bob keep separate notification sequences for the same filter."""
        world = subscription_world
        keyword = world['keyword']
        r_public = world['r_public']

        alice_subscription = FilterSubscription.objects.create(
            custom_filter=world['filter'], user=world['alice'], space=world['space'],
        )
        reprocess_subscription(alice_subscription)
        bob_subscription = world['subscription']

        r_public.keywords.add(keyword)
        process_recipe(r_public)

        for subscription in (alice_subscription, bob_subscription):
            assert FilterNotification.objects.filter(
                subscription=subscription, recipe=r_public, is_read=False
            ).count() == 1

        # bobs private recipe is visible to bob (owner) but not alice
        r_private = world['r_private']
        r_private.keywords.add(keyword)
        process_recipe(r_private)

        assert FilterNotification.objects.filter(
            subscription=bob_subscription, recipe=r_private, is_read=False
        ).count() == 1
        assert not FilterNotification.objects.filter(
            subscription=alice_subscription, recipe=r_private
        ).exists()
        assert not FilterMatchState.objects.filter(
            subscription=alice_subscription, recipe=r_private, matched=True
        ).exists()


class TestReprocessFilterEntryPoint:
    def test_group_change_reopens_and_closes_edges(self, space_1):
        """Losing and regaining a space group flips visibility and notifications."""
        with scopes_disabled():
            owner = _user_in_space(space_1, group='admin')
            subscriber = _user_in_space(space_1, group='user')
            keyword = KeywordFactory.create(space=space_1)
            custom_filter = _keyword_filter(space_1, owner, keyword)
            custom_filter.shared.add(subscriber)

            public_recipe = _recipe(space_1, owner, 'Public', keyword)

            subscription = FilterSubscription.objects.create(
                custom_filter=custom_filter, user=subscriber, space=space_1,
            )
            reprocess_subscription(subscription)
            # a 'user' group member sees the public recipe -> baseline matched
            assert FilterMatchState.objects.get(
                subscription=subscription, recipe=public_recipe
            ).matched is True

            # demote to guest: guests still have read access, nothing changes;
            # removing every group removes visibility instead
            user_space = UserSpace.objects.get(user=subscriber, space=space_1)
            user_space.groups.clear()
            assert FilterMatchState.objects.get(
                subscription=subscription, recipe=public_recipe
            ).matched is False

            # restore the group: the false -> true edge notifies again
            user_space.groups.add(Group.objects.get(name='user'))
            assert FilterNotification.objects.filter(
                subscription=subscription, recipe=public_recipe, is_read=False
            ).count() == 1

    def test_reprocess_filter_covers_all_subscriptions(self, space_1):
        with scopes_disabled():
            owner = _user_in_space(space_1)
            subscriber = _user_in_space(space_1)
            keyword = KeywordFactory.create(space=space_1)
            custom_filter = _keyword_filter(space_1, owner, keyword)
            custom_filter.shared.add(subscriber)
            recipe = _recipe(space_1, owner, 'Soup')

            subscription = FilterSubscription.objects.create(
                custom_filter=custom_filter, user=subscriber, space=space_1,
            )
            reprocess_subscription(subscription)
            assert FilterNotification.objects.filter(subscription=subscription).count() == 0

            custom_filter.search = json.dumps({})
            custom_filter.save()
            reprocess_filter(custom_filter)

            assert FilterNotification.objects.filter(
                subscription=subscription, recipe=recipe, is_read=False
            ).count() == 1
