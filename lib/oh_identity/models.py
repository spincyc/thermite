"""Persistent identity and policy state; no device credential is a model field."""

import uuid

from django.contrib.auth.models import AbstractUser
from django.db import models

class SecurityState(models.Model):
    """The site's one row of settings (oh_identity.security states the access
    model) and the owner's setup capability, never stored in plaintext."""
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    setup_digest = models.CharField(max_length=64, blank=True)
    setup_expires_at = models.DateTimeField(null=True, blank=True)
    # Whether a Guest sees free-text Items (titles, artists, apps).
    guest_text = models.BooleanField(default=True)
    # Whether a Guest sees the cameras, as an account does.
    guest_cameras = models.BooleanField(default=False)

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(id=1), name="security_singleton")]


class User(AbstractUser):
    admin = models.BooleanField(default=False)
    auth_revision = models.PositiveIntegerField(default=1)


class PersonalToken(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    name = models.CharField(max_length=80)
    digest = models.CharField(max_length=64, unique=True)
    auth_revision = models.PositiveIntegerField()
    expires_at = models.DateTimeField()
    revoked = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)


class RoomPolicy(models.Model):
    room_id = models.CharField(max_length=100, unique=True)
    config = models.JSONField(default=dict)
    revision = models.PositiveIntegerField(default=1)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(User, null=True, on_delete=models.SET_NULL)


class BoundaryReceipt(models.Model):
    key = models.CharField(max_length=240, unique=True)
    room_id = models.CharField(max_length=100)
    revision = models.PositiveIntegerField()
    status = models.CharField(max_length=24, default="claimed")
    reason = models.CharField(max_length=40, blank=True)
    updated_at = models.DateTimeField(auto_now=True)


class ReconcileState(models.Model):
    room_id = models.CharField(max_length=100, unique=True)
    revision = models.PositiveIntegerField()
    state = models.JSONField(default=dict)
    updated_at = models.DateTimeField(auto_now=True)


class Audit(models.Model):
    """Security events. principal is guest/session/token/password/setup/
    local/anonymous; peer is a keyed digest of the peer's address bucket,
    never the address itself."""
    at = models.DateTimeField(auto_now_add=True)
    actor_id = models.PositiveBigIntegerField(null=True)
    action = models.CharField(max_length=40)
    target = models.CharField(max_length=100, blank=True)
    outcome = models.CharField(max_length=32)
    principal = models.CharField(max_length=16, blank=True, default="")
    peer = models.CharField(max_length=32, blank=True, default="")

    class Meta:
        indexes = [
            models.Index(fields=["outcome", "id"], name="oh_identity_audit_outcome_id"),
            models.Index(fields=["at"], name="oh_identity_audit_at"),
        ]


class LoginThrottle(models.Model):
    key = models.CharField(max_length=64, unique=True)
    attempts = models.PositiveIntegerField(default=0)
    until = models.DateTimeField()


class ClimatePreset(models.Model):
    """A named house-wide or building-wide climate target scene (Home Day, Sleep, Away, ...)."""
    slug = models.SlugField(max_length=64, unique=True)
    name = models.CharField(max_length=80)
    scope = models.CharField(max_length=64, default="all")
    targets = models.JSONField(default=dict)
    revision = models.PositiveIntegerField(default=1)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(User, null=True, on_delete=models.SET_NULL)


class ClimateSchedule(models.Model):
    """Per-building 7-day time-of-day climate schedule placing Named Presets on time blocks."""
    building = models.CharField(max_length=64, unique=True)
    enabled = models.BooleanField(default=False)
    rules = models.JSONField(default=list)
    active_preset = models.CharField(max_length=64, blank=True, default="")
    active_preset_at = models.DateTimeField(null=True, blank=True)
    revision = models.PositiveIntegerField(default=1)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(User, null=True, on_delete=models.SET_NULL)


class ClimateCalendarEvent(models.Model):
    """A dated climate override (Vacation, Guest Arrival) with optional slab-aware pre-heat."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    building = models.CharField(max_length=64, default="all")
    name = models.CharField(max_length=80)
    preset = models.CharField(max_length=64)
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    preheat_hours = models.PositiveSmallIntegerField(default=0)
    preheat_preset = models.CharField(max_length=64, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_by = models.ForeignKey(User, null=True, on_delete=models.SET_NULL)

    class Meta:
        indexes = [
            models.Index(fields=["building", "starts_at", "ends_at"], name="oh_id_clim_evt_bldg_window"),
        ]


class ClimateZonePolicy(models.Model):
    """Per-zone preset participation, schedule ownership, and active hold/override state."""
    zone_id = models.CharField(max_length=100, unique=True)
    participation = models.CharField(max_length=24, default="normal")
    schedule_owner = models.CharField(max_length=24, default="observe_only")
    hold_kind = models.CharField(max_length=24, default="none")
    hold_until = models.DateTimeField(null=True, blank=True)
    hold_target = models.JSONField(default=dict)
    revision = models.PositiveIntegerField(default=1)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(User, null=True, on_delete=models.SET_NULL)


class ClimateBoundaryReceipt(models.Model):
    """At-most-once receipt fencing a climate schedule/event boundary across DST and restarts."""
    key = models.CharField(max_length=240, unique=True)
    building = models.CharField(max_length=64)
    revision = models.PositiveIntegerField()
    status = models.CharField(max_length=24, default="claimed")
    reason = models.CharField(max_length=40, blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)
