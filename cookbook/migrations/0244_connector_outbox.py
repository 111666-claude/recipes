# Generated for connector outbox delivery records

import uuid

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("cookbook", "0243_auto_20261018_1149"),
    ]

    operations = [
        migrations.CreateModel(
            name="ConnectorOutboxSequence",
            fields=[
                (
                    "id",
                    models.AutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("next_seq", models.BigIntegerField(default=1)),
                (
                    "space",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="connector_outbox_sequence",
                        to="cookbook.space",
                    ),
                ),
            ],
            options={
                "ordering": ("space_id",),
            },
        ),
        migrations.CreateModel(
            name="ConnectorOutboxEvent",
            fields=[
                (
                    "id",
                    models.AutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "event_id",
                    models.UUIDField(default=uuid.uuid4, editable=False, unique=True),
                ),
                ("seq", models.BigIntegerField()),
                (
                    "action",
                    models.CharField(
                        choices=[
                            ("created", "Created"),
                            ("updated", "Updated"),
                            ("deleted", "Deleted"),
                        ],
                        max_length=16,
                    ),
                ),
                ("entry_id", models.IntegerField(blank=True, null=True)),
                ("payload", models.JSONField(default=dict)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("pending", "Pending"),
                            ("processing", "Processing"),
                            ("delivered", "Delivered"),
                            ("failed", "Failed"),
                            ("skipped", "Skipped"),
                        ],
                        db_index=True,
                        default="pending",
                        max_length=16,
                    ),
                ),
                ("attempts", models.PositiveIntegerField(default=0)),
                ("max_attempts", models.PositiveIntegerField(default=5)),
                ("next_attempt_at", models.DateTimeField(blank=True, null=True)),
                ("last_error", models.TextField(blank=True, default="")),
                ("delivered_at", models.DateTimeField(blank=True, null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "space",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="connector_outbox_events",
                        to="cookbook.space",
                    ),
                ),
            ],
            options={
                "ordering": ("space_id", "seq"),
                "indexes": [
                    models.Index(
                        fields=["status", "next_attempt_at"],
                        name="connector_outbox_due_idx",
                    )
                ],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("space", "seq"),
                        name="connector_outbox_event_space_seq_uniq",
                    )
                ],
            },
        ),
    ]
