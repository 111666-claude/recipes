"""API tests for filter subscriptions and notifications."""
import json

import pytest
from django.contrib import auth
from django.urls import reverse
from django_scopes import scopes_disabled

from cookbook.models import CustomFilter, FilterNotification, FilterSubscription
from cookbook.tests.factories import KeywordFactory, RecipeFactory

SUB_URL = 'api:filtersubscription-list'
NOTIF_URL = 'api:filternotification-list'


@pytest.fixture(autouse=True)
def disable_scopes():
    with scopes_disabled():
        yield


def _filter(space, user, keyword):
    return CustomFilter.objects.create(
        name='subscription filter',
        type=CustomFilter.RECIPE,
        search=json.dumps({'keywords_or': [keyword.pk]}),
        space=space,
        created_by=user,
    )


def _recipe(space, user, *keywords, private=False):
    recipe = RecipeFactory.create(
        space=space, created_by=user, steps__count=0,
        keywords__count=0, private=private,
    )
    for keyword in keywords:
        recipe.keywords.add(keyword)
    return recipe


class TestFilterSubscriptionAPI:
    def test_anonymous_cannot_subscribe(self, a_u, space_1, u1_s1):
        keyword = KeywordFactory.create(space=space_1)
        custom_filter = _filter(space_1, auth.get_user(u1_s1), keyword)
        response = a_u.post(reverse(SUB_URL), {'custom_filter_id': custom_filter.id})
        assert response.status_code == 403

    def test_user_can_subscribe_and_baseline_is_backfilled(self, u1_s1, space_1):
        user = auth.get_user(u1_s1)
        keyword = KeywordFactory.create(space=space_1)
        custom_filter = _filter(space_1, user, keyword)
        matching = _recipe(space_1, user, keyword)

        response = u1_s1.post(reverse(SUB_URL), {'custom_filter_id': custom_filter.id})
        assert response.status_code == 201
        subscription = FilterSubscription.objects.get(pk=response.json()['id'])
        # baseline state exists for the matching recipe but produced no notification
        assert subscription.match_states.filter(recipe=matching, matched=True).exists()
        assert FilterNotification.objects.filter(subscription=subscription).count() == 0

    def test_cannot_subscribe_to_inaccessible_filter(self, u1_s1, u2_s1, space_1):
        keyword = KeywordFactory.create(space=space_1)
        custom_filter = _filter(space_1, auth.get_user(u1_s1), keyword)

        response = u2_s1.post(reverse(SUB_URL), {'custom_filter_id': custom_filter.id})
        assert response.status_code == 400
        assert FilterSubscription.objects.filter(user=auth.get_user(u2_s1)).count() == 0

    def test_can_subscribe_to_shared_filter(self, u1_s1, u2_s1, space_1):
        owner = auth.get_user(u1_s1)
        subscriber = auth.get_user(u2_s1)
        keyword = KeywordFactory.create(space=space_1)
        custom_filter = _filter(space_1, owner, keyword)
        custom_filter.shared.add(subscriber)

        response = u2_s1.post(reverse(SUB_URL), {'custom_filter_id': custom_filter.id})
        assert response.status_code == 201

    def test_duplicate_subscription_rejected(self, u1_s1, space_1):
        user = auth.get_user(u1_s1)
        keyword = KeywordFactory.create(space=space_1)
        custom_filter = _filter(space_1, user, keyword)

        first = u1_s1.post(reverse(SUB_URL), {'custom_filter_id': custom_filter.id})
        assert first.status_code == 201
        second = u1_s1.post(reverse(SUB_URL), {'custom_filter_id': custom_filter.id})
        assert second.status_code == 400

    def test_only_own_subscriptions_listed(self, u1_s1, u2_s1, space_1):
        owner = auth.get_user(u1_s1)
        other = auth.get_user(u2_s1)
        keyword = KeywordFactory.create(space=space_1)
        custom_filter = _filter(space_1, owner, keyword)
        custom_filter.shared.add(other)

        u1_s1.post(reverse(SUB_URL), {'custom_filter_id': custom_filter.id})
        u2_s1.post(reverse(SUB_URL), {'custom_filter_id': custom_filter.id})

        assert u1_s1.get(reverse(SUB_URL)).json()['count'] == 1
        assert u2_s1.get(reverse(SUB_URL)).json()['count'] == 1

    def test_subscriber_can_delete_own_subscription(self, u1_s1, space_1):
        user = auth.get_user(u1_s1)
        keyword = KeywordFactory.create(space=space_1)
        custom_filter = _filter(space_1, user, keyword)
        created = u1_s1.post(reverse(SUB_URL), {'custom_filter_id': custom_filter.id})
        subscription_id = created.json()['id']

        response = u1_s1.delete(reverse('api:filtersubscription-detail', args=[subscription_id]))
        assert response.status_code == 204
        assert not FilterSubscription.objects.filter(user=user).exists()

    def test_matching_edge_creates_listed_notification(self, u1_s1, space_1):
        user = auth.get_user(u1_s1)
        keyword = KeywordFactory.create(space=space_1)
        custom_filter = _filter(space_1, user, keyword)
        u1_s1.post(reverse(SUB_URL), {'custom_filter_id': custom_filter.id})

        recipe = _recipe(space_1, user)
        assert u1_s1.get(reverse(NOTIF_URL)).json()['count'] == 0

        recipe.keywords.add(keyword)
        response = u1_s1.get(reverse(NOTIF_URL))
        assert response.status_code == 200
        payload = response.json()
        assert payload['count'] == 1
        notification = payload['results'][0]
        assert notification['recipe'] == recipe.id
        # the visible recipe title is included for the legitimate subscriber
        assert notification['recipe_name'] == recipe.name
        assert notification['is_read'] is False

    def test_notification_mark_read_and_filter(self, u1_s1, space_1):
        user = auth.get_user(u1_s1)
        keyword = KeywordFactory.create(space=space_1)
        custom_filter = _filter(space_1, user, keyword)
        u1_s1.post(reverse(SUB_URL), {'custom_filter_id': custom_filter.id})
        recipe = _recipe(space_1, user)
        recipe.keywords.add(keyword)

        listing = u1_s1.get(f'{reverse(NOTIF_URL)}?unread=true').json()
        assert listing['count'] == 1
        notification_id = listing['results'][0]['id']

        patched = u1_s1.patch(
            reverse('api:filternotification-detail', args=[notification_id]),
            json.dumps({'is_read': True}),
            content_type='application/json',
        )
        assert patched.status_code == 200
        assert patched.json()['is_read'] is True
        assert patched.json()['read_at'] is not None
        assert u1_s1.get(f'{reverse(NOTIF_URL)}?unread=true').json()['count'] == 0

    def test_mark_all_read(self, u1_s1, space_1):
        user = auth.get_user(u1_s1)
        keyword = KeywordFactory.create(space=space_1)
        custom_filter = _filter(space_1, user, keyword)
        u1_s1.post(reverse(SUB_URL), {'custom_filter_id': custom_filter.id})
        for _ in range(2):
            recipe = _recipe(space_1, user)
            recipe.keywords.add(keyword)

        response = u1_s1.post(reverse('api:filternotification-mark-all-read'))
        assert response.status_code == 200
        assert response.json()['updated'] == 2
        assert u1_s1.get(f'{reverse(NOTIF_URL)}?unread=true').json()['count'] == 0

    def test_other_users_notifications_not_listed(self, u1_s1, u2_s1, space_1):
        owner = auth.get_user(u1_s1)
        other = auth.get_user(u2_s1)
        keyword = KeywordFactory.create(space=space_1)
        custom_filter = _filter(space_1, owner, keyword)
        custom_filter.shared.add(other)
        u1_s1.post(reverse(SUB_URL), {'custom_filter_id': custom_filter.id})

        recipe = _recipe(space_1, owner)
        recipe.keywords.add(keyword)

        # u2 has a subscription but no notification of u1s filter event
        u2_s1.post(reverse(SUB_URL), {'custom_filter_id': custom_filter.id})
        assert u2_s1.get(reverse(NOTIF_URL)).json()['count'] == 0
        assert u1_s1.get(reverse(NOTIF_URL)).json()['count'] == 1
