import base64
import html
import json
from io import BytesIO

from django.db import transaction
from django.utils.translation import gettext as _
from django_scopes import scope

from cookbook.helper.HelperFunctions import safe_request
from cookbook.helper.ingredient_parser import IngredientParser
from cookbook.helper.recipe_url_import import parse_servings, parse_servings_text, parse_time
from cookbook.integration.integration import Integration
from cookbook.models import Ingredient, Keyword, Recipe, Step


class RecipeSage(Integration):

    # keys that get_recipe_from_file() relies on, used to detect broken recipes during preview
    REQUIRED_RECIPE_KEYS = ('name', 'recipeYield', 'recipeInstructions', 'recipeIngredient', 'image')

    def validate_recipe_data(self, data):
        """
        Checks that a parsed recipe object contains everything needed for the import.
        :param data: parsed recipe dict
        :raises ValueError: if the recipe cannot be imported
        """
        if not isinstance(data, dict):
            raise ValueError(_('Recipe is not a valid RecipeSage recipe object'))
        missing_keys = [k for k in self.REQUIRED_RECIPE_KEYS if k not in data]
        if missing_keys:
            raise ValueError(_('Recipe is missing required fields') + ': ' + ', '.join(missing_keys))
        if not str(data.get('name') or '').strip():
            raise ValueError(_('Recipe does not have a name'))

    def split_recipe_file_strict(self, file):
        """
        Like split_recipe_file() but raises instead of returning None when the data cannot be parsed.
        :param file: bytes or file like object containing the recipe JSON
        :return: list of recipe dicts
        """
        if isinstance(file, bytes):
            file = BytesIO(file)
        data_list = self.split_recipe_file(file)
        if not data_list:
            raise ValueError(_('File does not contain valid RecipeSage JSON data'))
        if isinstance(data_list, dict):
            # a file can contain a single recipe object instead of a list of recipes
            data_list = [data_list]
        return data_list

    def preview_import(self, files, import_duplicates=False):
        """
        Parses the given RecipeSage zip backups without writing anything to the database or file storage.
        :param files: list of {'file': in memory file, 'name': filename} dicts
        :param import_duplicates: if true recipes that already exist would be imported anyway
        :return: dict with recipes that would be created ('new'), skipped ('duplicates') and broken files ('errors')
        """
        preview = {'new': [], 'duplicates': [], 'errors': []}
        with scope(space=self.request.space):
            for f in files:
                try:
                    import_zip = self.get_zip_file(f['file'])
                except Exception as e:
                    preview['errors'].append({'file': f['name'], 'error': str(e)})
                    continue
                with import_zip:
                    for z in import_zip.filelist:
                        if not self.import_file_name_filter(z):
                            continue
                        try:
                            data_list = self.split_recipe_file_strict(self.safe_read(import_zip, z.filename))
                            for d in data_list:
                                self.validate_recipe_data(d)
                                name = d['name'].strip()
                                if not import_duplicates and Recipe.objects.filter(space=self.request.space, name=name).exists():
                                    preview['duplicates'].append(name)
                                else:
                                    preview['new'].append(name)
                        except Exception as e:
                            preview['errors'].append({'file': z.filename, 'error': str(e)})
        return preview

    def do_import_atomic(self, files, il, import_duplicates=False):
        """
        Imports all recipes from the given RecipeSage zip backups in a single database transaction.
        If anything fails the whole batch is rolled back and images already written to storage are
        deleted again, so no partially imported recipes or orphaned images remain.
        :param files: list of {'file': in memory file, 'name': filename} dicts
        :param il: ImportLog object
        :param import_duplicates: if true duplicates are imported as well
        :raises Exception: re-raises whatever caused the import to fail after rolling back
        """
        with scope(space=self.request.space):
            self.import_log = il
            self.import_duplicates = import_duplicates
            il.keyword = self.get_import_keyword()

            recipe_images = []
            try:
                with transaction.atomic():
                    for f in files:
                        import_zip = self.get_zip_file(f['file'])
                        with import_zip:
                            for z in import_zip.filelist:
                                if not self.import_file_name_filter(z):
                                    continue
                                data_list = self.split_recipe_file_strict(self.safe_read(import_zip, z.filename))
                                il.total_recipes += len(data_list)
                                for d in data_list:
                                    self.validate_recipe_data(d)
                                    recipe = self.get_recipe_from_file(d)
                                    if recipe.image:
                                        recipe_images.append(recipe.image)
                                    recipe.keywords.add(self.keyword)
                                    il.msg += self.get_recipe_processed_msg(recipe)
                                    self.handle_duplicates(recipe, import_duplicates)
                                    il.imported_recipes += 1
            except Exception as e:
                # the database transaction was rolled back, remove images that were already written to storage
                for image in recipe_images:
                    try:
                        image.delete(save=False)
                    except Exception:
                        pass
                self.handle_exception(e, log=il, message='-------------------- \nERROR \n' + str(e) + '\n' + _(
                    'The import failed and was completely rolled back, no recipes were imported.') + '\n--------------------\n')
                il.imported_recipes = 0
                il.running = False
                il.save()
                raise

            if len(self.ignored_recipes) > 0:
                il.msg += '\n' + _('The following recipes were ignored because they already existed:') + ' ' + ', '.join(self.ignored_recipes) + '\n\n'

            il.msg += (_('Imported %s recipes.') % Recipe.objects.filter(keywords=self.keyword).count()) + '\n'
            il.running = False
            il.save()

    def get_recipe_from_file(self, file):

        recipe = Recipe.objects.create(
            name=file['name'].strip(),
            created_by=self.request.user, internal=True,
            space=self.request.space)

        if file['recipeYield'] != '':
            recipe.servings = parse_servings(file['recipeYield'])
            recipe.servings_text = parse_servings_text(file['recipeYield'])

        try:
            if 'totalTime' in file and file['totalTime'] != '':
                recipe.working_time = parse_time(file['totalTime'])

            if 'timePrep' in file and file['prepTime'] != '':
                recipe.working_time = parse_time(file['timePrep'])
                recipe.waiting_time = parse_time(file['totalTime']) - parse_time(file['timePrep'])
        except Exception as e:
            print('failed to parse time ', str(e))

        if 'isBasedOn' in file and file['isBasedOn']!="":
            recipe.source_url = file['isBasedOn'].strip()
        if 'description' in file and file['description'].strip()!="" and len(file['description'])<500:
            recipe.description = html.unescape(file['description'].strip())

        recipe.save()

        ingredient_parser = IngredientParser(self.request, True)
        ingredients_added = False
        for s in file['recipeInstructions']:
            txt=html.unescape(s['text'].strip())
            if txt != "":
                if txt[0]=='[' and txt[-1]==']':
                    step = Step.objects.create(
                            instruction=txt[1:-1], space=self.request.space, show_ingredients_table=self.request.user.userpreference.show_step_ingredients,
                    )
                else:
                    step = Step.objects.create(
                            instruction=txt, space=self.request.space, show_ingredients_table=self.request.user.userpreference.show_step_ingredients,
                    )
            if not ingredients_added:
                ingredients_added = True

                for ingredient in file['recipeIngredient']:
                    ingredient=html.unescape(ingredient.strip())
                    if ingredient!="":
                        if ingredient[0]=='[' and ingredient[-1]==']':
                            step.ingredients.add(Ingredient.objects.create(is_header=True, original_text=ingredient[1:-1],space=self.request.space,note=ingredient[1:-1],))
                        else:
                            amount, unit, food, note = ingredient_parser.parse(ingredient.strip())
                            f = ingredient_parser.get_food(food)
                            u = ingredient_parser.get_unit(unit)
                            step.ingredients.add(Ingredient.objects.create(
                                food=f, unit=u, amount=amount, note=note, original_text=ingredient, space=self.request.space,
                            ))
            recipe.steps.add(step)

                

        if len(file['image']) > 0:
            try:
                url = file['image'][0]
                if url.startswith('data:image/') and ';base64,' in url:
                    metadata, encoded = url.split(';base64,', 1)
                    filetype = '.' + metadata.removeprefix('data:image/')
                    if filetype not in ('.jpeg', '.jpg', '.png', '.gif', '.webp'):
                        raise ValueError('Unsupported embedded image format')
                    self.import_recipe_image(recipe, BytesIO(base64.b64decode(encoded, validate=True)), filetype=filetype)
                else:
                    response = safe_request('GET', url)
                    self.import_recipe_image(recipe, BytesIO(response.content))
            except Exception as e:
                print('failed to import image ', str(e))


        if 'recipeCategory' in file and file['recipeCategory']!=[]:
            try:
                for k in file['recipeCategory']:
                    recipe.keywords.add(Keyword.objects.get_or_create(space=self.request.space, name=k)[0])
            except Exception as e:
                print("Failed to import keywords", str(e))
        return recipe

    def get_file_from_recipe(self, recipe):
        data = {
            '@context': 'http://schema.org',
            '@type': 'Recipe',
            'creditText': '',
            'isBasedOn': '',
            'name': recipe.name,
            'description': recipe.description,
            'prepTime': str(recipe.working_time),
            'totalTime': str(recipe.waiting_time + recipe.working_time),
            'recipeYield': str(recipe.servings),
            'image': [],
            'recipeCategory': [],
            'comment': [],
            'recipeIngredient': [],
            'recipeInstructions': [],
        }

        for s in recipe.steps.all():
            data['recipeInstructions'].append({
                '@type': 'HowToStep',
                'text': s.instruction
            })

            for i in s.ingredients.all():
                data['recipeIngredient'].append(f'{float(i.amount)} {i.unit} {i.food}')

        return data

    def get_files_from_recipes(self, recipes, el, cookie):
        json_list = []
        for r in recipes:
            json_list.append(self.get_file_from_recipe(r))

            el.exported_recipes += 1
            el.msg += self.get_recipe_processed_msg(r)
            el.save()

        return [[self.get_export_file_name('json'), json.dumps(json_list)]]

    def split_recipe_file(self, file):
        try:
            data=json.loads(file.read().decode("utf-8"))
            if 'recipes' in data:
                return data['recipes']
            else:
                return data
        except Exception as e:
            print("Failed to split file ", str(e))
