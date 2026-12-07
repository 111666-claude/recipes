#!/usr/bin/env python3
"""End-to-end verification for meal-plan-attributed CookLogs (UID30).

Runs the exact acceptance scenario from the task against a real database:

  * two family members (one household) share one meal plan; each creates one
    CookLog with rating + remark from the visible meal plan;
  * the same member's sequential retries and a simultaneous threaded retry
    storm converge on a SINGLE record (partial unique constraint + race-safe
    upsert); other members keep their own records;
  * the meal-plan detail API exposes the visible aggregate (count + average)
    and the per-member records; the cook-log list filters by meal plan;
  * a concurrent first-submit race from one member against a fresh plan also
    yields exactly one row; a two-member concurrent race yields exactly two;
  * rules for recipe replacement (CookLog.recipe is a snapshot), meal-plan
    deletion (CASCADE removes the attributed records) and cross-space /
    non-household / anonymous access (404/400/403, no leakage);
  * payload/route aliases (``mealplan`` key, ``note`` remark,
    ``/api/meal-plan/<id>/cooklog/`` and ``/cook/`` routes) work.

Default database is a fresh temporary file-based SQLite database (the shared
in-memory SQLite used by the pytest defaults cannot serialize concurrent writer
threads). For PostgreSQL run e.g.::

    TEST_DATABASE_URL=postgres://postgres:postgres@127.0.0.1:5432/tandoor30 \\
        python scripts/verify_mealplan_cooklog.py

Exit code 0 means every assertion passed.
"""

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

from django.conf import settings  # noqa: E402
from django.contrib.auth.models import Group, User  # noqa: E402
from django.utils import timezone  # noqa: E402
from django.urls import reverse  # noqa: E402
from django_scopes import scopes_disabled  # noqa: E402
from rest_framework.test import APIClient  # noqa: E402

from cookbook.models import (CookLog, Household, MealPlan, MealType, Recipe,  # noqa: E402
                             Space, UserSpace)

settings.ALLOWED_HOSTS = ['*']

FAILURES = []
CHECKS = 0

# Setup/assertion ORM calls in the main thread run unscoped; API requests
# re-activate the space scope through ScopeMiddleware.
_SCOPE_CM = scopes_disabled()
_SCOPE_CM.__enter__()

_TMP_DIR = None
if not os.getenv('TEST_DATABASE_URL', '').startswith('postgres'):
    _TMP_DIR = tempfile.mkdtemp(prefix='uid30-mealplan-cooklog-')
    settings.DATABASES['default']['NAME'] = os.path.join(_TMP_DIR, 'verify.db')
    settings.DATABASES['default'].setdefault('OPTIONS', {})['timeout'] = 30
    settings.DATABASES['default']['CONN_MAX_AGE'] = 0


def check(name, condition, detail=''):
    global CHECKS
    CHECKS += 1
    print(f'  [{"PASS" if condition else "FAIL"}] {name}' + (f' -- {detail}' if detail and not condition else ''))
    if not condition:
        FAILURES.append(f'{name}: {detail}')


def section(title):
    print(f'\n== {title} ==')


def make_user(username, space, group='user', household=None):
    user = User.objects.create_user(username=f'{username}-{uuid.uuid4().hex[:8]}', password='password123')
    user_space = UserSpace.objects.create(user=user, space=space, active=True, household=household)
    group_obj, _ = Group.objects.get_or_create(name=group)
    user_space.groups.add(group_obj)
    return user, user_space


def make_recipe(space, user, label):
    return Recipe.objects.create(name=f'{label}-{uuid.uuid4().hex[:8]}', created_by=user,
                                 space=space, internal=True, servings=4)


def make_meal_plan(space, user, meal_type, recipe, title):
    now = timezone.now()
    return MealPlan.objects.create(recipe=recipe, space=space, meal_type=meal_type,
                                  from_date=now, to_date=now, created_by=user, title=title)


def cook_post(client, plan_id, payload, route='api:cooklog-list', route_kwargs=None):
    url = reverse(route, kwargs=route_kwargs or {})
    return client.post(url, payload, format='json')


def mp_detail_url(plan_id):
    return reverse('api:mealplan-detail', args=[plan_id])


def mp_action_url(plan_id, action='cook-log'):
    return reverse(f'api:mealplan-{action}', args=[plan_id])


def linked_count(plan_id, user_id=None):
    qs = CookLog.objects.filter(meal_plan_id=plan_id)
    if user_id is not None:
        qs = qs.filter(created_by_id=user_id)
    return qs.count()


def run_concurrent(name, clients, payload_factory, barrier_count=None):
    """Fire ``len(clients)`` simultaneous POSTs; return list of (code, body)."""
    barrier = threading.Barrier(len(clients), timeout=30)
    outcomes = []
    lock = threading.Lock()

    def worker(idx, client):
        from django.db import connections
        try:
            if connections['default'].vendor == 'sqlite':
                with connections['default'].cursor() as cursor:
                    cursor.execute('PRAGMA busy_timeout = 30000')
        except Exception:
            pass
        try:
            barrier.wait()
            resp = client.post(reverse('api:cooklog-list'), payload_factory(idx), format='json')
            body = resp.json() if resp.content else {}
            with lock:
                outcomes.append((resp.status_code, body))
        except Exception as exc:  # reported below
            with lock:
                outcomes.append(('EXC', repr(exc)))

    threads = [threading.Thread(target=worker, args=(i, c)) for i, c in enumerate(clients)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    check(f'{name}: all threads returned', len(outcomes) == len(clients), str(outcomes))
    return outcomes


def main():
    from django.core.management import call_command
    print('Running migrations on', settings.DATABASES['default']['NAME'])
    call_command('migrate', verbosity=0, run_syncdb=False)

    space = Space.objects.create(name='family-space')
    space2 = Space.objects.create(name='other-space')

    household = Household.objects.create(name='family', space=space)
    owner, owner_us = make_user('owner', space, household=household)
    member, member_us = make_user('member', space, household=household)
    outsider, _ = make_user('outsider', space)  # same space, no household
    other_space_user, _ = make_user('other-space', space2)

    owner_c = APIClient(); owner_c.force_login(owner)
    member_c = APIClient(); member_c.force_login(member)
    outsider_c = APIClient(); outsider_c.force_login(outsider)
    other_c = APIClient(); other_c.force_login(other_space_user)
    anon_c = APIClient()

    recipe = make_recipe(space, owner, 'family-recipe')
    recipe_replacement = make_recipe(space, owner, 'replacement-recipe')
    meal_type = MealType.objects.create(name='Dinner', space=space, created_by=owner)
    plan = make_meal_plan(space, owner, meal_type, recipe, 'Sunday dinner')

    # ------------------------------------------------------------------ #
    section('1. Two members, one meal plan: each leaves one attributed record')
    r = cook_post(owner_c, plan.id, {'meal_plan': plan.id, 'rating': 5, 'comment': 'loved it'})
    check('member1 create -> 201', r.status_code == 201, f'{r.status_code} {r.content[:300]!r}')
    b1 = r.json() if r.status_code < 300 else {}
    log1_id = b1.get('id')
    check('response carries meal_plan association', b1.get('meal_plan') == plan.id, str(b1))
    check('response carries mealplan alias id', b1.get('mealplan') == plan.id, str(b1))
    check('CookLog.recipe snapshots the plan recipe', b1.get('recipe') == recipe.id, str(b1))
    check('member1 has exactly one linked record', linked_count(plan.id, owner.id) == 1)

    # Sequential retries by the same member converge on the same record.
    for i, comment in enumerate(['retry 1', 'retry 2', 'final remark']):
        rr = cook_post(owner_c, plan.id, {'meal_plan': plan.id, 'rating': 5, 'comment': comment})
        ok = rr.status_code in (200, 201) and rr.json().get('id') == log1_id
        check(f'member1 sequential retry {i+1} reuses record', ok, f'{rr.status_code} {rr.content[:200]!r}')
    check('member1 still has exactly one record after retries', linked_count(plan.id, owner.id) == 1)
    check('retry updated the remark (last-write on same row)',
          CookLog.objects.get(pk=log1_id).comment == 'final remark')

    r2 = cook_post(member_c, plan.id, {'meal_plan': plan.id, 'rating': 4, 'comment': 'pretty good'})
    check('member2 create -> 201', r2.status_code == 201, f'{r2.status_code} {r2.content[:300]!r}')
    b2 = r2.json() if r2.status_code < 300 else {}
    log2_id = b2.get('id')
    check('member2 got a distinct record', log2_id is not None and log2_id != log1_id, str(b2))
    check('member2 has exactly one linked record', linked_count(plan.id, member.id) == 1)
    check('the one plan has exactly two records total', linked_count(plan.id) == 2)
    rows = list(CookLog.objects.filter(meal_plan_id=plan.id).order_by('pk'))
    check('records belong to the two distinct members',
          {r.created_by_id for r in rows} == {owner.id, member.id}, str([(r.id, r.created_by_id) for r in rows]))
    check('ratings are 5 and 4', sorted(r.rating for r in rows) == [4, 5])

    # ------------------------------------------------------------------ #
    section('2. Visible aggregate on the meal plan and via the cook-log list')
    for label, client, expected_my in [('owner', owner_c, 5), ('member', member_c, 4)]:
        dr = client.get(mp_detail_url(plan.id))
        check(f'{label}: meal-plan detail -> 200', dr.status_code == 200, f'{dr.status_code} {dr.content[:200]!r}')
        d = dr.json()
        check(f'{label}: cook_log_count == 2', d.get('cook_log_count') == 2, str({k: d.get(k) for k in ('cook_log_count',)}))
        check(f'{label}: cook_rating_count == 2', d.get('cook_rating_count') == 2)
        check(f'{label}: average rating == 4.5', d.get('cook_rating_average') == 4.5, str(d.get('cook_rating_average')))
        check(f'{label}: average_rating alias == 4.5', d.get('average_rating') == 4.5)
        check(f'{label}: cook_summary aggregate ==', d.get('cook_summary', {}).get('cook_log_count') == 2
              and d['cook_summary'].get('cook_rating_average') == 4.5)
        check(f'{label}: embedded cook_logs has 2 entries', len(d.get('cook_logs', [])) == 2)
        check(f'{label}: embedded ratings {[l["rating"] for l in d["cook_logs"]]}',
              sorted(l['rating'] for l in d['cook_logs']) == [4, 5])
        check(f'{label}: my_cook_rating == {expected_my}', d.get('my_cook_rating') == expected_my,
              str(d.get('my_cook_rating')))

    lr = owner_c.get(f"{reverse('api:cooklog-list')}?meal_plan={plan.id}")
    check('cook-log list ?meal_plan= -> count 2', lr.status_code == 200 and lr.json()['count'] == 2,
          f'{lr.status_code} {lr.content[:200]!r}')
    check('listed rows all carry the plan id',
          all(row['meal_plan'] == plan.id for row in lr.json()['results']))
    lr_alias = member_c.get(f"{reverse('api:cooklog-list')}?mealplan={plan.id}")
    check('cook-log list ?mealplan= alias -> count 2', lr_alias.status_code == 200 and lr_alias.json()['count'] == 2)

    # Meal-plan-scoped action route and its aliases.
    ar = owner_c.post(mp_action_url(plan.id),
                      {'rating': 5, 'comment': 'via plan action'}, format='json')
    check('POST /api/meal-plan/<id>/cook-log/ -> 201 and reuses record',
          ar.status_code == 201 and ar.json().get('id') == log1_id, f'{ar.status_code} {ar.content[:200]!r}')
    ar2 = member_c.post(mp_action_url(plan.id, 'cooklog'),
                        {'rating': 4, 'comment': 'via cooklog alias route'}, format='json')
    check('POST /api/meal-plan/<id>/cooklog/ alias reuses member record',
          ar2.status_code == 201 and ar2.json().get('id') == log2_id, f'{ar2.status_code} {ar2.content[:200]!r}')
    ar3 = owner_c.post(mp_action_url(plan.id, 'cook'),
                       {'rating': 5}, format='json')
    check('POST /api/meal-plan/<id>/cook/ short alias works',
          ar3.status_code == 201 and ar3.json().get('meal_plan') == plan.id,
          f'{ar3.status_code} {ar3.content[:200]!r}')

    # ORM naming compatibility: the codebase's ``mealplan`` spelling resolves
    # to the same association (filter/get/property aliases).
    check('ORM filter(mealplan=...) alias resolves',
          CookLog.objects.filter(mealplan=plan).count() == 2)
    check('ORM filter(mealplan_id=...) alias resolves',
          CookLog.objects.filter(mealplan_id=plan.id).count() == 2)
    alias_log = CookLog.objects.get(pk=log1_id)
    check('instance.mealplan property aliases meal_plan', alias_log.mealplan_id == plan.id
          and alias_log.meal_plan_id == plan.id)

    # Payload key aliases: mealplan + note on a fresh plan.
    plan_alias = make_meal_plan(space, owner, meal_type, recipe, 'alias plan')
    na = member_c.post(reverse('api:cooklog-list'),
                       {'mealplan': plan_alias.id, 'note': 'remark via note alias', 'rating': 3},
                       format='json')
    check('payload aliases mealplan/note -> 201 and mapped',
          na.status_code == 201 and na.json().get('meal_plan') == plan_alias.id
          and na.json().get('comment') == 'remark via note alias', f'{na.status_code} {na.content[:300]!r}')

    # ------------------------------------------------------------------ #
    section('3. Concurrent retries: same member storm -> one record')
    plan_storm = make_meal_plan(space, owner, meal_type, recipe, 'storm plan')
    storm_clients = []
    for _ in range(8):
        c = APIClient(); c.force_login(owner)
        storm_clients.append(c)
    outcomes = run_concurrent(
        'same-member insert race on fresh plan', storm_clients,
        lambda _i: {'meal_plan': plan_storm.id, 'rating': 5, 'comment': 'storm'})
    codes = [code for code, _ in outcomes if isinstance(code, int)]
    check('all storm responses are success', all(c in (200, 201) for c in codes), str(outcomes))
    ids = {body.get('id') for code, body in outcomes if isinstance(body, dict)}
    check('all storm responses return the same record id', len(ids) == 1, str(ids))
    check('fresh plan has exactly ONE owner record after 8 concurrent submits',
          linked_count(plan_storm.id, owner.id) == 1, f'count={linked_count(plan_storm.id, owner.id)}')

    # Concurrent retries against the plan that already has the owner's record.
    retry_clients = []
    for _ in range(8):
        c = APIClient(); c.force_login(owner)
        retry_clients.append(c)
    outcomes2 = run_concurrent(
        'same-member retry storm on existing record', retry_clients,
        lambda i: {'meal_plan': plan.id, 'rating': 5, 'comment': f'concurrent {i}'})
    check('all retry-storm responses are success',
          all(code in (200, 201) for code, _ in outcomes2 if isinstance(code, int)), str(outcomes2))
    check('main plan still has exactly one owner record', linked_count(plan.id, owner.id) == 1)
    check('main plan still has exactly two records (owner+member)', linked_count(plan.id) == 2)

    # Two different members racing on one fresh plan -> one each, two total.
    plan_race2 = make_meal_plan(space, owner, meal_type, recipe, 'two-member race')
    c_owner = APIClient(); c_owner.force_login(owner)
    c_member = APIClient(); c_member.force_login(member)
    race_outcomes = run_concurrent(
        'two members concurrent first submit', [c_owner, c_member],
        lambda i: {'meal_plan': plan_race2.id, 'rating': 5 if i == 0 else 4, 'comment': f'race {i}'})
    check('both member races succeed',
          all(code in (200, 201) for code, _ in race_outcomes if isinstance(code, int)), str(race_outcomes))
    check('owner has one record on raced plan', linked_count(plan_race2.id, owner.id) == 1)
    check('member has one record on raced plan', linked_count(plan_race2.id, member.id) == 1)
    check('raced plan has exactly two records', linked_count(plan_race2.id) == 2)

    # ------------------------------------------------------------------ #
    section('4. Recipe replacement: history snapshot preserved')
    plan_replace = make_meal_plan(space, owner, meal_type, recipe, 'replace plan')
    rr = owner_c.post(reverse('api:cooklog-list'),
                      {'meal_plan': plan_replace.id, 'rating': 5, 'comment': 'cooked original'}, format='json')
    check('replace-plan record created', rr.status_code == 201, f'{rr.status_code} {rr.content[:200]!r}')
    replace_log_id = rr.json()['id']
    patch = owner_c.patch(mp_detail_url(plan_replace.id),
                          {'recipe': {'id': recipe_replacement.id, 'name': recipe_replacement.name, 'keywords': []}},
                          format='json')
    check('meal plan recipe replaced -> 200', patch.status_code == 200, f'{patch.status_code} {patch.content[:300]!r}')
    plan_replace.refresh_from_db()
    replace_log = CookLog.objects.get(pk=replace_log_id)
    check('plan now points at the replacement recipe', plan_replace.recipe_id == recipe_replacement.id)
    check('CookLog keeps the originally cooked recipe snapshot', replace_log.recipe_id == recipe.id,
          f'log recipe={replace_log.recipe_id} original={recipe.id}')
    check('CookLog stays linked to the plan', replace_log.meal_plan_id == plan_replace.id)
    d = owner_c.get(mp_detail_url(plan_replace.id)).json()
    check('aggregate attribution survives recipe replacement',
          d['cook_log_count'] == 1 and d['cook_rating_average'] == 5.0, str(d.get('cook_summary')))

    # ------------------------------------------------------------------ #
    section('5. Meal plan deletion: attributed records are removed with it')
    plan_delete = make_meal_plan(space, owner, meal_type, recipe, 'delete plan')
    d1 = owner_c.post(reverse('api:cooklog-list'), {'meal_plan': plan_delete.id, 'rating': 5}, format='json')
    d2 = member_c.post(reverse('api:cooklog-list'), {'meal_plan': plan_delete.id, 'rating': 2}, format='json')
    del_ids = [d1.json()['id'], d2.json()['id']]
    check('two records exist before deletion', linked_count(plan_delete.id) == 2)
    deleted = owner_c.delete(mp_detail_url(plan_delete.id))
    check('delete meal plan -> 204', deleted.status_code == 204, f'{deleted.status_code}')
    check('meal plan row gone', not MealPlan.objects.filter(pk=plan_delete.id).exists())
    check('linked CookLogs cascade away with the plan',
          CookLog.objects.filter(meal_plan_id=plan_delete.id).count() == 0
          and CookLog.objects.filter(pk__in=del_ids).count() == 0)

    # ------------------------------------------------------------------ #
    section('6. Access boundaries: cross-space, non-household, anonymous')
    # Cross-space user referencing the space-1 plan.
    xr = other_c.post(reverse('api:cooklog-list'), {'meal_plan': plan.id, 'rating': 5}, format='json')
    check('cross-space create -> 400', xr.status_code == 400, f'{xr.status_code} {xr.content[:200]!r}')
    check('cross-space attempt wrote nothing', linked_count(plan.id) == 2)
    check('cross-space meal-plan detail -> 404',
          other_c.get(mp_detail_url(plan.id)).status_code == 404)
    check('cross-space meal-plan action -> 404',
          other_c.post(mp_action_url(plan.id), {'rating': 5},
                       format='json').status_code == 404)
    check('cross-space cook-log filter sees zero space-1 rows',
          other_c.get(f"{reverse('api:cooklog-list')}?meal_plan={plan.id}").json()['count'] == 0)

    # Same-space user outside the household cannot see or attach to the plan.
    or_ = outsider_c.post(reverse('api:cooklog-list'), {'meal_plan': plan.id, 'rating': 5}, format='json')
    check('non-household same-space create -> 400', or_.status_code == 400, f'{or_.status_code} {or_.content[:200]!r}')
    check('outsider attempt wrote nothing', linked_count(plan.id) == 2)
    check('non-household meal-plan detail -> 404',
          outsider_c.get(mp_detail_url(plan.id)).status_code == 404)
    check('non-household meal-plan action -> 404',
          outsider_c.post(mp_action_url(plan.id), {'rating': 5},
                          format='json').status_code == 404)

    # Anonymous.
    ar = anon_c.post(reverse('api:cooklog-list'), {'meal_plan': plan.id, 'rating': 5}, format='json')
    check('anonymous create -> 403', ar.status_code == 403, f'{ar.status_code}')

    # Invalid rating is rejected and writes nothing.
    bad = owner_c.post(reverse('api:cooklog-list'), {'meal_plan': plan_alias.id, 'rating': 99}, format='json')
    check('rating out of range -> 400', bad.status_code == 400, f'{bad.status_code} {bad.content[:200]!r}')
    check('invalid rating wrote no duplicate', linked_count(plan_alias.id, owner.id) == 0)

    print(f'\n{CHECKS - len(FAILURES)}/{CHECKS} checks passed.')
    if FAILURES:
        print('FAILURES:')
        for failure in FAILURES:
            print('  -', failure)
        print('ACCEPTANCE VERIFICATION FAILED')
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
