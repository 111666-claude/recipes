"""meal-plan inventory reservations and shopping gaps"""

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('cookbook', '0243_auto_20261018_1149'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='InventoryReservation',
            fields=[
                ('id', models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('status', models.CharField(
                    choices=[('active', 'Reserved'), ('released', 'Released'), ('consumed', 'Consumed')],
                    default='active', max_length=16)),
                ('servings', models.DecimalField(decimal_places=4, default=1, max_digits=8)),
                ('idempotency_key', models.CharField(blank=True, max_length=128, null=True, unique=True)),
                ('confirmed_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('released_at', models.DateTimeField(blank=True, null=True)),
                ('created_by', models.ForeignKey(
                    on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL)),
                ('meal_plan', models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name='inventory_reservations', to='cookbook.mealplan')),
                ('shopping_list', models.ForeignKey(
                    blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                    related_name='inventory_reservations', to='cookbook.shoppinglist')),
                ('space', models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE, to='cookbook.space')),
            ],
            options={
                'ordering': ('-confirmed_at', '-pk'),
            },
        ),
        migrations.AddField(
            model_name='shoppinglistentry',
            name='reservation',
            field=models.ForeignKey(
                blank=True, null=True, on_delete=django.db.models.deletion.CASCADE,
                related_name='shopping_gaps', to='cookbook.inventoryreservation'),
        ),
        migrations.CreateModel(
            name='InventoryReservationAllocation',
            fields=[
                ('id', models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('required_amount', models.DecimalField(decimal_places=16, default=0, max_digits=32)),
                ('allocated_amount', models.DecimalField(decimal_places=16, default=0, max_digits=32)),
                ('conversion_factor', models.DecimalField(decimal_places=16, default=1, max_digits=32)),
                ('expires', models.DateField(blank=True, null=True)),
                ('status', models.CharField(
                    choices=[('active', 'Reserved'), ('released', 'Released')],
                    default='active', max_length=16)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('entry', models.ForeignKey(
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name='reservation_allocations', to='cookbook.inventoryentry')),
                ('food', models.ForeignKey(
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name='reservation_allocations', to='cookbook.food')),
                ('ingredient', models.ForeignKey(
                    blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                    related_name='reservation_allocations', to='cookbook.ingredient')),
                ('required_unit', models.ForeignKey(
                    blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                    related_name='+', to='cookbook.unit')),
                ('reservation', models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name='allocations', to='cookbook.inventoryreservation')),
                ('space', models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE, to='cookbook.space')),
                ('unit', models.ForeignKey(
                    blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                    related_name='reservation_allocation_units', to='cookbook.unit')),
            ],
            options={
                'ordering': ('id',),
            },
        ),
        migrations.AddConstraint(
            model_name='inventoryreservation',
            constraint=models.UniqueConstraint(
                condition=models.Q(('status', 'active')),
                fields=('meal_plan',),
                name='unique_active_inventory_reservation_per_mealplan',
            ),
        ),
        migrations.AddIndex(
            model_name='inventoryreservationallocation',
            index=models.Index(fields=['reservation', 'status'], name='cookbook_in_reserva_e783e1_idx'),
        ),
        migrations.AddIndex(
            model_name='inventoryreservationallocation',
            index=models.Index(fields=['entry', 'status'], name='cookbook_in_entry_i_fb0fca_idx'),
        ),
    ]
