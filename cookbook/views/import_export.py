import io
import re
import threading
import uuid

from django.core.cache import cache
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, render, redirect
from django.urls import reverse
from django.utils.translation import gettext as _
from rest_framework import status
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from cookbook.forms import ExportForm, ImportExportBase
from cookbook.helper.permission_helper import CustomIsUser, CustomTokenHasReadWriteScope, has_group_permission
from cookbook.helper.recipe_search import RecipeSearch
from cookbook.integration.cheftap import ChefTap
from cookbook.integration.chowdown import Chowdown
from cookbook.integration.cookbookapp import CookBookApp
from cookbook.integration.cooklang import Cooklang
from cookbook.integration.cookmate import Cookmate
from cookbook.integration.copymethat import CopyMeThat
from cookbook.integration.default import Default
from cookbook.integration.domestica import Domestica
from cookbook.integration.gourmet import Gourmet
from cookbook.integration.mealie import Mealie
from cookbook.integration.mealie1 import Mealie1
from cookbook.integration.mealmaster import MealMaster
from cookbook.integration.melarecipes import MelaRecipes
from cookbook.integration.nextcloud_cookbook import NextcloudCookbook
from cookbook.integration.openeats import OpenEats
from cookbook.integration.paprika import Paprika
# from cookbook.integration.pdfexport import PDFexport  # pyppeteer dependency removed
from cookbook.integration.pepperplate import Pepperplate
from cookbook.integration.pestle import Pestle
from cookbook.integration.plantoeat import Plantoeat
from cookbook.integration.recettetek import RecetteTek
from cookbook.integration.recipekeeper import RecipeKeeper
from cookbook.integration.recipesage import RecipeSage
from cookbook.integration.rezeptsuitede import Rezeptsuitede
from cookbook.integration.rezkonv import RezKonv
from cookbook.integration.saffron import Saffron
from cookbook.models import ExportLog, ImportLog, Recipe
from recipes import settings

IMPORT_SESSION_CACHE_PREFIX = 'recipesage_import_session_'
IMPORT_SESSION_CACHE_DURATION = 60 * 60  # preview sessions are valid for one hour


def get_integration(request, export_type):
    if export_type == ImportExportBase.DEFAULT:
        return Default(request, export_type)
    if export_type == ImportExportBase.PAPRIKA:
        return Paprika(request, export_type)
    if export_type == ImportExportBase.NEXTCLOUD:
        return NextcloudCookbook(request, export_type)
    if export_type == ImportExportBase.MEALIE:
        return Mealie(request, export_type)
    if export_type == ImportExportBase.MEALIE1:
        return Mealie1(request, export_type)
    if export_type == ImportExportBase.CHOWDOWN:
        return Chowdown(request, export_type)
    if export_type == ImportExportBase.SAFFRON:
        return Saffron(request, export_type)
    if export_type == ImportExportBase.CHEFTAP:
        return ChefTap(request, export_type)
    if export_type == ImportExportBase.PEPPERPLATE:
        return Pepperplate(request, export_type)
    if export_type == ImportExportBase.DOMESTICA:
        return Domestica(request, export_type)
    if export_type == ImportExportBase.RECIPEKEEPER:
        return RecipeKeeper(request, export_type)
    if export_type == ImportExportBase.RECETTETEK:
        return RecetteTek(request, export_type)
    if export_type == ImportExportBase.RECIPESAGE:
        return RecipeSage(request, export_type)
    if export_type == ImportExportBase.REZKONV:
        return RezKonv(request, export_type)
    if export_type == ImportExportBase.MEALMASTER:
        return MealMaster(request, export_type)
    if export_type == ImportExportBase.OPENEATS:
        return OpenEats(request, export_type)
    if export_type == ImportExportBase.PLANTOEAT:
        return Plantoeat(request, export_type)
    if export_type == ImportExportBase.COOKBOOKAPP:
        return CookBookApp(request, export_type)
    if export_type == ImportExportBase.COOKLANG:
        return Cooklang(request, export_type)
    if export_type == ImportExportBase.COPYMETHAT:
        return CopyMeThat(request, export_type)
    if export_type == ImportExportBase.PDF:
    #     return PDFexport(request, export_type)  # pyppeteer dependency removed
        raise NotImplementedError('PDF export is no longer available. Use your browser\'s print function (Ctrl+P) to save recipes as PDF.')
    if export_type == ImportExportBase.MELARECIPES:
        return MelaRecipes(request, export_type)
    if export_type == ImportExportBase.COOKMATE:
        return Cookmate(request, export_type)
    if export_type == ImportExportBase.REZEPTSUITEDE:
        return Rezeptsuitede(request, export_type)
    if export_type == ImportExportBase.GOURMET:
        return Gourmet(request, export_type)
    if export_type == ImportExportBase.PESTLE:
        return Pestle(request, export_type)


def export_file(request, pk):
    if not has_group_permission(request, ['user']):
        return redirect(reverse('index'))

    el = get_object_or_404(ExportLog, pk=pk, space=request.space, created_by=request.user)

    cacheData = cache.get(f'export_file_{el.pk}')

    if cacheData is None:
        el.possibly_not_expired = False
        el.save()
        return JsonResponse({'msg': 'Export Expired or not found'}, status=404)

    response = HttpResponse(cacheData['file'], content_type='application/force-download')
    response['Content-Disposition'] = 'attachment; filename="' + cacheData['filename'] + '"'
    return response


def get_import_session(request, session_id):
    """
    Returns the RecipeSage import session with the given id if it belongs to the
    current user and space, None otherwise (so other users/spaces cannot even
    tell that a session exists).
    """
    session = cache.get(f'{IMPORT_SESSION_CACHE_PREFIX}{session_id}')
    if session is None or session['user_id'] != request.user.pk or session['space_id'] != request.space.pk:
        return None
    return session


class RecipeSageImportPreviewView(APIView):
    """
    Side effect free preview of a RecipeSage zip backup import.
    Parses the uploaded files and returns which recipes would be created, which
    would be skipped as duplicates and which files are broken, without writing
    anything to the database or file storage. The uploaded files and options are
    stored in an import session so a later confirm uses exactly the data that was previewed.
    """
    parser_classes = [MultiPartParser]
    permission_classes = [CustomIsUser & CustomTokenHasReadWriteScope]

    def post(self, request, *args, **kwargs):
        files = []
        for f in request.FILES.getlist('files'):
            files.append({'file': io.BytesIO(f.read()), 'name': f.name})
        if not files:
            return Response({'error': True, 'msg': _('No files were uploaded')}, status=status.HTTP_400_BAD_REQUEST)

        duplicates = str(request.POST.get('duplicates', '')).lower() in ('true', '1', 'on')

        integration = RecipeSage(request, ImportExportBase.RECIPESAGE)
        preview = integration.preview_import(files, import_duplicates=duplicates)

        session_id = str(uuid.uuid4())
        cache.set(f'{IMPORT_SESSION_CACHE_PREFIX}{session_id}', {
            'user_id': request.user.pk,
            'space_id': request.space.pk,
            'files': [{'name': f['name'], 'content': f['file'].getvalue()} for f in files],
            'options': {'duplicates': duplicates},
            'preview': preview,
            'status': 'pending',
            'result': None,
        }, IMPORT_SESSION_CACHE_DURATION)

        return Response({'session_id': session_id, 'preview': preview}, status=status.HTTP_200_OK)


class RecipeSageImportSessionView(APIView):
    """
    Returns the preview (and once confirmed the result) of a RecipeSage import session.
    Sessions can only be read by the user that created them in the same space.
    """
    permission_classes = [CustomIsUser & CustomTokenHasReadWriteScope]

    def get(self, request, session_id, *args, **kwargs):
        session = get_import_session(request, session_id)
        if session is None:
            return Response({'error': True, 'msg': _('Import session not found')}, status=status.HTTP_404_NOT_FOUND)
        return Response({
            'session_id': str(session_id),
            'status': session['status'],
            'preview': session['preview'],
            'result': session['result'],
        }, status=status.HTTP_200_OK)


class RecipeSageImportConfirmView(APIView):
    """
    Confirms a RecipeSage import session. Imports exactly the files and options that
    were used for the preview, in a single transaction: if anything fails the whole
    batch is rolled back. Confirming an already confirmed session returns the original
    result again instead of importing twice.
    """
    permission_classes = [CustomIsUser & CustomTokenHasReadWriteScope]

    def post(self, request, session_id, *args, **kwargs):
        session = get_import_session(request, session_id)
        if session is None:
            return Response({'error': True, 'msg': _('Import session not found')}, status=status.HTTP_404_NOT_FOUND)

        if session['status'] != 'pending':
            # repeated confirm returns the result of the first confirm
            return Response(session['result'], status=status.HTTP_200_OK)

        integration = RecipeSage(request, ImportExportBase.RECIPESAGE)
        il = ImportLog.objects.create(type=ImportExportBase.RECIPESAGE, created_by=request.user, space=request.space)
        files = [{'file': io.BytesIO(f['content']), 'name': f['name']} for f in session['files']]

        try:
            integration.do_import_atomic(files, il, import_duplicates=session['options']['duplicates'])
            session['status'] = 'done'
            session['result'] = {
                'status': 'done',
                'import_id': il.pk,
                'imported_recipes': il.imported_recipes,
                'ignored_recipes': integration.ignored_recipes,
            }
        except Exception as e:
            session['status'] = 'failed'
            session['result'] = {
                'status': 'failed',
                'import_id': il.pk,
                'error': str(e),
            }

        cache.set(f'{IMPORT_SESSION_CACHE_PREFIX}{session_id}', session, IMPORT_SESSION_CACHE_DURATION)
        return Response(session['result'], status=status.HTTP_200_OK)
