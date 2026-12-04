# Generated for the space-scoped search synonym library.
import cookbook.models
import django.core.validators
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("cookbook", "0243_auto_20261018_1149"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="SearchSynonym",
            fields=[
                ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("synonym_type", models.CharField(
                    choices=[("food", "Ingredient (Food)"), ("keyword", "Keyword")],
                    default="food", max_length=16)),
                ("alias", models.CharField(max_length=128, validators=[django.core.validators.MinLengthValidator(1)])),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("canonical_food", models.ForeignKey(
                    blank=True, null=True, on_delete=django.db.models.deletion.CASCADE,
                    related_name="search_synonyms", to="cookbook.food")),
                ("canonical_keyword", models.ForeignKey(
                    blank=True, null=True, on_delete=django.db.models.deletion.CASCADE,
                    related_name="search_synonyms", to="cookbook.keyword")),
                ("created_by", models.ForeignKey(
                    blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                    related_name="search_synonyms_created", to=settings.AUTH_USER_MODEL)),
                ("space", models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name="search_synonyms", to="cookbook.space")),
            ],
            options={
                "ordering": ("synonym_type", "alias"),
                "indexes": [
                    models.Index(fields=["space", "alias"], name="cookbook_se_space_i_594eb9_idx"),
                    models.Index(fields=["space", "synonym_type"], name="cookbook_se_space_i_95f97f_idx"),
                ],
                "constraints": [
                    models.UniqueConstraint(fields=("space", "alias"), name="ssyn_alias_unique_per_space"),
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(("canonical_food__isnull", False), ("canonical_keyword__isnull", True),
                                     ("synonym_type", "food")),
                            models.Q(("canonical_food__isnull", True), ("canonical_keyword__isnull", False),
                                     ("synonym_type", "keyword")),
                            _connector="OR",
                        ),
                        name="ssyn_canonical_target_matches_type",
                    ),
                ],
            },
            bases=(models.Model, cookbook.models.PermissionModelMixin),
        ),
    ]
