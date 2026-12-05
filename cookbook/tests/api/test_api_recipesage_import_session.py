import base64
import json
import os
from io import BytesIO
from zipfile import ZipFile

import pytest
from django.contrib import auth
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django_scopes import scope, scopes_disabled
from PIL import Image

from cookbook.models import ImportLog, Ingredient, Keyword, Recipe, Step

PREVIEW_URL = 'api_recipesage_import_preview'
SESSION_URL = 'api_recipesage_import_session'
CONFIRM_URL = 'api_recipesage_import_confirm'


def png_data_url():
    data = BytesIO()
    Image.new('RGB', (8, 8)).save(data, 'PNG')
    return 'data:image/png;base64,' + base64.b64encode(data.getvalue()).decode('ascii')


def recipesage_recipe(name, image=None):
    return {
        '@context': 'http://schema.org',
        '@type': 'Recipe',
        'name': name,
        'description': '',
        'recipeYield': '2',
        'prepTime': '',
        'totalTime': '',
        'isBasedOn': '',
        'image': [image] if image else [],
        'recipeCategory': [],
        'recipeIngredient': ['1 kg flour'],
        'recipeInstructions': [{'@type': 'HowToStep', 'text': 'Mix everything.'}],
    }


def recipesage_zip(corrupt=True):
    """Fixed RecipeSage backup with two valid recipes and, if corrupt, one broken JSON file."""
    buffer = BytesIO()
    with ZipFile(buffer, 'w') as z:
        z.writestr('recipe_one.json', json.dumps(recipesage_recipe('Preview Recipe One', png_data_url())))
        z.writestr('recipe_two.json', json.dumps(recipesage_recipe('Preview Recipe Two')))
        if corrupt:
            z.writestr('recipe_three.json', '{ this is not valid json')
        else:
            z.writestr('recipe_three.json', json.dumps(recipesage_recipe('Preview Recipe Three')))
    return buffer.getvalue()


def upload_file(content, name='recipesage_export.zip'):
    return SimpleUploadedFile(name, content, content_type='application/zip')


def preview(client, content, **extra):
    return client.post(reverse(PREVIEW_URL), {'files': [upload_file(content)], **extra})


def confirm(client, session_id):
    return client.post(reverse(CONFIRM_URL, args=[session_id]))


def media_files(media_root):
    return [f for _, _, files in os.walk(media_root) for f in files]


@pytest.fixture
def media_root(settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path)
    return tmp_path


def test_preview_lists_new_duplicates_and_errors_without_side_effects(u1_s1, space_1, media_root):
    with scope(space=space_1):
        Recipe.objects.create(name='Preview Recipe Two', created_by=auth.get_user(u1_s1), space=space_1, internal=True)
    with scopes_disabled():
        keyword_count = Keyword.objects.count()

    r = preview(u1_s1, recipesage_zip(corrupt=True))

    assert r.status_code == 200
    data = json.loads(r.content)
    assert data['preview']['new'] == ['Preview Recipe One']
    assert data['preview']['duplicates'] == ['Preview Recipe Two']
    assert len(data['preview']['errors']) == 1
    assert data['preview']['errors'][0]['file'] == 'recipe_three.json'

    # preview must not write anything: no recipes, no keywords, no import logs, no files
    with scope(space=space_1):
        assert Recipe.objects.count() == 1  # only the pre-existing recipe
    with scopes_disabled():
        assert Keyword.objects.count() == keyword_count
        assert ImportLog.objects.count() == 0
    assert media_files(media_root) == []


def test_confirm_rolls_back_whole_batch_on_failure(u1_s1, space_1, media_root):
    session_id = json.loads(preview(u1_s1, recipesage_zip(corrupt=True)).content)['session_id']

    r = confirm(u1_s1, session_id)

    assert r.status_code == 200
    assert json.loads(r.content)['status'] == 'failed'
    # nothing may be left behind: no recipes, steps, ingredients or orphaned images
    with scope(space=space_1):
        assert Recipe.objects.count() == 0
        assert Step.objects.count() == 0
        assert Ingredient.objects.count() == 0
    assert media_files(media_root) == []
    with scopes_disabled():
        il = ImportLog.objects.get()
        assert il.running is False
        assert 'ERROR' in il.msg


def test_confirm_after_fix_imports_all_recipes(u1_s1, space_1, media_root):
    session_id = json.loads(preview(u1_s1, recipesage_zip(corrupt=False)).content)['session_id']

    r = confirm(u1_s1, session_id)

    assert r.status_code == 200
    data = json.loads(r.content)
    assert data['status'] == 'done'
    assert data['imported_recipes'] == 3
    with scope(space=space_1):
        assert Recipe.objects.count() == 3
        recipe_one = Recipe.objects.get(name='Preview Recipe One')
        assert recipe_one.image
        assert recipe_one.steps.get().instruction == 'Mix everything.'
    assert len(media_files(media_root)) == 1


def test_confirm_is_idempotent(u1_s1, space_1, media_root):
    session_id = json.loads(preview(u1_s1, recipesage_zip(corrupt=False)).content)['session_id']

    first = json.loads(confirm(u1_s1, session_id).content)
    second = json.loads(confirm(u1_s1, session_id).content)

    assert first == second
    assert first['status'] == 'done'
    with scope(space=space_1):
        assert Recipe.objects.count() == 3
    with scopes_disabled():
        assert ImportLog.objects.count() == 1


def test_failed_confirm_returns_same_result_on_retry(u1_s1, space_1, media_root):
    session_id = json.loads(preview(u1_s1, recipesage_zip(corrupt=True)).content)['session_id']

    first = json.loads(confirm(u1_s1, session_id).content)
    second = json.loads(confirm(u1_s1, session_id).content)

    assert first == second
    assert first['status'] == 'failed'
    with scope(space=space_1):
        assert Recipe.objects.count() == 0
    with scopes_disabled():
        assert ImportLog.objects.count() == 1


def test_session_detail_is_readable_by_owner(u1_s1, media_root):
    preview_response = json.loads(preview(u1_s1, recipesage_zip(corrupt=True)).content)

    r = u1_s1.get(reverse(SESSION_URL, args=[preview_response['session_id']]))

    assert r.status_code == 200
    data = json.loads(r.content)
    assert data['status'] == 'pending'
    assert data['preview'] == preview_response['preview']


def test_other_space_user_cannot_read_or_confirm_session(u1_s1, u1_s2, space_1, media_root):
    session_id = json.loads(preview(u1_s1, recipesage_zip(corrupt=False)).content)['session_id']

    assert u1_s2.get(reverse(SESSION_URL, args=[session_id])).status_code == 404
    assert confirm(u1_s2, session_id).status_code == 404

    with scope(space=space_1):
        assert Recipe.objects.count() == 0


def test_other_user_same_space_cannot_read_or_confirm_session(u1_s1, u2_s1, space_1, media_root):
    session_id = json.loads(preview(u1_s1, recipesage_zip(corrupt=False)).content)['session_id']

    assert u2_s1.get(reverse(SESSION_URL, args=[session_id])).status_code == 404
    assert confirm(u2_s1, session_id).status_code == 404


def test_unknown_session_returns_404(u1_s1, media_root):
    unknown = '12345678-1234-1234-1234-123456789012'
    assert u1_s1.get(reverse(SESSION_URL, args=[unknown])).status_code == 404
    assert confirm(u1_s1, unknown).status_code == 404


def test_guest_cannot_preview_or_confirm(g1_s1, media_root):
    assert preview(g1_s1, recipesage_zip()).status_code == 403
    assert confirm(g1_s1, '12345678-1234-1234-1234-123456789012').status_code == 403


def test_preview_without_files_is_rejected(u1_s1, media_root):
    r = u1_s1.post(reverse(PREVIEW_URL), {})
    assert r.status_code == 400
