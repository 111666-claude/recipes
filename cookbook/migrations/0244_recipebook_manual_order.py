from django.db import migrations, models
from django_scopes import scopes_disabled


def backfill_entry_order(apps, schema_editor):
    """Preserve the previous visible order of every existing book.

    RecipeBookEntry.Meta.ordering used to be ``('pk',)`` which made entries
    appear in insertion (join) order. Assign dense, zero-based positions per
    book ordered by pk so the new ``('order', 'pk')`` ordering reproduces the
    exact same sequence after the migration.
    """
    RecipeBookEntry = apps.get_model('cookbook', 'RecipeBookEntry')

    with scopes_disabled():
        book_ids = RecipeBookEntry.objects.values_list('book_id', flat=True).distinct()
        for book_id in book_ids:
            entries = RecipeBookEntry.objects.filter(book_id=book_id).order_by('pk')
            for position, entry in enumerate(entries):
                entry.order = position
                entry.save(update_fields=['order'])


def noop_reverse(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('cookbook', '0243_auto_20261018_1149'),
    ]

    operations = [
        migrations.AddField(
            model_name='recipebook',
            name='version',
            field=models.PositiveIntegerField(default=1),
        ),
        migrations.AddField(
            model_name='recipebookentry',
            name='order',
            field=models.IntegerField(db_index=True, default=0),
        ),
        migrations.RunPython(backfill_entry_order, noop_reverse),
        migrations.AlterModelOptions(
            name='recipebookentry',
            options={'ordering': ('order', 'pk')},
        ),
    ]
