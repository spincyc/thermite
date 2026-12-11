from django.urls import path, register_converter

from oh_routes import ALIASES, ROUTES

from . import appliances_api, climate_api, music_api, power_api, telemetry, views
from .addresses import RoomConverter
from .streams import events
from .topics import VIEWS

register_converter(RoomConverter, "room")

urlpatterns = [
    path("", views.home),
    *[path(route.lstrip("/"), views.asset, {"name": name}) for route, name in ROUTES.items() if route != "/"],
    *[path(route.lstrip("/"), views.page_alias, {"target": target}) for route, target in ALIASES.items()],
    path("api/v1/session", views.session), path("api/v1/logout", views.signout), path("api/v1/me", views.me),
    path("api/v1/security", views.security),
    path("api/v1/security/guests", views.guests),
    path("api/v1/token-login", views.token_login),
    path("api/v1/all-off", views.all_off),
    path("api/v1/telemetry", telemetry.report),
    path("api/v1/tokens", views.tokens), path("api/v1/tokens/<uuid:ident>", views.tokens),
    path("api/v1/users", views.users), path("api/v1/users/<int:ident>", views.users),
    path("api/v1/locks", views.locks),
    path("api/v1/history/rooms", views.room_history),
    path("api/v1/history/climate", climate_api.climate_history_view),
    path("api/v1/history/appliances", appliances_api.appliances_history_view),
    path("api/v1/history/power", power_api.power_history_view),
    path("api/v1/alerts", views.alerts),
    # Climate overview, per-zone control, named presets, schedules, calendar events and zone policies.
    path("api/v1/climate", climate_api.overview),
    path("api/v1/climate/zones/<slug:zone>/command", climate_api.zone_command),
    path("api/v1/climate/zones/<slug:zone>/policy", climate_api.zone_policy_detail),
    path("api/v1/climate/presets", climate_api.presets_collection),
    path("api/v1/climate/presets/apply", climate_api.preset_apply),
    path("api/v1/climate/presets/<slug:preset>", climate_api.preset_detail),
    path("api/v1/climate/schedules/<slug:building>", climate_api.schedule_detail),
    path("api/v1/climate/events", climate_api.events_collection),
    path("api/v1/climate/events/<uuid:ident>", climate_api.event_detail),
    path("api/v1/climate/providers/tekmar/auth", climate_api.tekmar_auth_view),
    path("api/v1/climate/providers/tekmar/sync", climate_api.tekmar_sync_view),
    # Appliances overview, control, refresh, and Liebherr SmartDevice HomeAPI auth/discover/sync.
    path("api/v1/appliances", appliances_api.overview),
    path("api/v1/appliances/<slug:appliance>/command", appliances_api.appliance_command),
    path("api/v1/appliances/<slug:appliance>/refresh", appliances_api.appliance_refresh),
    path("api/v1/appliances/providers/liebherr/auth", appliances_api.liebherr_auth_view),
    path("api/v1/appliances/providers/liebherr/discover", appliances_api.liebherr_discover_view),
    path("api/v1/appliances/providers/liebherr/sync", appliances_api.liebherr_sync_view),
    # Power overview, switch control, refresh, and Tuya Local discovery/commissioning/sync.
    path("api/v1/power", power_api.overview),
    path("api/v1/power/<slug:device>/command", power_api.device_command),
    path("api/v1/power/<slug:device>/refresh", power_api.device_refresh),
    path("api/v1/power/providers/tuya/discover", power_api.tuya_discover_view),
    path("api/v1/power/providers/tuya/commission", power_api.tuya_commission_view),
    path("api/v1/power/providers/tuya/sync", power_api.tuya_sync_view),
    path("api/v1/rooms/<room:room>/policy", views.room_policy),
    path("api/v1/rooms/<room:room>/lock", views.room_lock),
    path("api/v1/rooms/<room:room>/commands", views.command),
    path("api/v1/devices/<slug:device>/commands", views.device_command),
    # Music through Music Assistant (oh_identity.music).
    path("api/v1/music", music_api.overview), path("api/v1/music/search", music_api.search),
    path("api/v1/music/browse", music_api.browse), path("api/v1/music/item", music_api.item),
    path("api/v1/music/tidal", music_api.tidal), path("api/v1/music/tidal/start", music_api.tidal_start),
    path("api/v1/music/tidal/finish", music_api.tidal_finish),
    path("api/v1/music/<slug:speaker>/queue", music_api.queue), path("api/v1/music/<slug:speaker>/play", music_api.play),
    path("api/v1/music/<slug:speaker>/transport", music_api.transport),
    path("api/v1/music/<slug:speaker>/volume", music_api.volume),
    path("api/v1/music/<slug:speaker>/group", music_api.group),
    path("api/v1/music/<slug:speaker>/ungroup", music_api.ungroup),
    # After a speaker's: a speaker may be called art.
    path("api/v1/music/art/<str:image>", music_api.art),
    path("rest/items", views.pairing_items), path("rest/items/<slug:item>", views.item_resource),
    path("rest/items/<slug:item>/state", views.item_state),
    # One snapshot-first event stream per page, by view (topics.py VIEWS).
    *[path("api/v1/events/" + view, events, {"view": view}) for view in VIEWS],
    path("api/v1/events/music", music_api.events),
    path("api/v1/events/climate", climate_api.events_stream),
    path("api/v1/events/appliances", appliances_api.events_stream),
    path("api/v1/events/power", power_api.events_stream),
    path("unifi/media/<path:resource>", views.media),
    path("static/remote/", views.asset, {"name": "index.html"}),
    path("static/remote/<str:name>", views.asset),
]
