import uuid

from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    """Climate presets, weekly schedules, dated calendar events, zone policies and boundary receipts."""

    dependencies = [("oh_identity", "0006_audit_indexes")]
    operations = [
        migrations.CreateModel(
            name="ClimatePreset",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("slug", models.SlugField(max_length=64, unique=True)),
                ("name", models.CharField(max_length=80)),
                ("scope", models.CharField(default="all", max_length=64)),
                ("targets", models.JSONField(default=dict)),
                ("revision", models.PositiveIntegerField(default=1)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("updated_by", models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, to=settings.AUTH_USER_MODEL)),
            ],
        ),
        migrations.CreateModel(
            name="ClimateSchedule",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("building", models.CharField(max_length=64, unique=True)),
                ("enabled", models.BooleanField(default=False)),
                ("rules", models.JSONField(default=list)),
                ("active_preset", models.CharField(blank=True, default="", max_length=64)),
                ("active_preset_at", models.DateTimeField(blank=True, null=True)),
                ("revision", models.PositiveIntegerField(default=1)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("updated_by", models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, to=settings.AUTH_USER_MODEL)),
            ],
        ),
        migrations.CreateModel(
            name="ClimateCalendarEvent",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("building", models.CharField(default="all", max_length=64)),
                ("name", models.CharField(max_length=80)),
                ("preset", models.CharField(max_length=64)),
                ("starts_at", models.DateTimeField()),
                ("ends_at", models.DateTimeField()),
                ("preheat_hours", models.PositiveSmallIntegerField(default=0)),
                ("preheat_preset", models.CharField(blank=True, default="", max_length=64)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_by", models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, to=settings.AUTH_USER_MODEL)),
            ],
        ),
        migrations.AddIndex(
            model_name="climatecalendarevent",
            index=models.Index(fields=["building", "starts_at", "ends_at"], name="oh_id_clim_evt_bldg_window"),
        ),
        migrations.CreateModel(
            name="ClimateZonePolicy",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("zone_id", models.CharField(max_length=100, unique=True)),
                ("participation", models.CharField(default="normal", max_length=24)),
                ("schedule_owner", models.CharField(default="observe_only", max_length=24)),
                ("hold_kind", models.CharField(default="none", max_length=24)),
                ("hold_until", models.DateTimeField(blank=True, null=True)),
                ("hold_target", models.JSONField(default=dict)),
                ("revision", models.PositiveIntegerField(default=1)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("updated_by", models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, to=settings.AUTH_USER_MODEL)),
            ],
        ),
        migrations.CreateModel(
            name="ClimateBoundaryReceipt",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("key", models.CharField(max_length=240, unique=True)),
                ("building", models.CharField(max_length=64)),
                ("revision", models.PositiveIntegerField()),
                ("status", models.CharField(default="claimed", max_length=24)),
                ("reason", models.CharField(blank=True, default="", max_length=40)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
        ),
    ]
