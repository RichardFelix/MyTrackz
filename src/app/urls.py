from django.urls import path, register_converter

from app import converters, views

register_converter(converters.MediaTypeChecker, "media_type")
register_converter(converters.SourceChecker, "source")


urlpatterns = [
    path("", views.home, name="home"),
    path("home/in-progress", views.home_in_progress, name="home_in_progress"),
    path("home/order", views.home_order, name="home_order"),
    path("manifest.webmanifest", views.webmanifest, name="webmanifest"),
    path("offline/", views.offline, name="offline"),
    path("serviceworker.js", views.service_worker, name="service_worker"),
    path(
        "home/unfinished-collections",
        views.unfinished_collections,
        name="unfinished_collections",
    ),
    path("discover", views.discover, name="discover"),
    path(
        "discover/recommendations",
        views.discover_recommendations,
        name="discover_recommendations",
    ),
    path(
        "discover/refresh",
        views.discover_refresh,
        name="discover_refresh",
    ),
    path("trending", views.trending, name="trending"),
    path("trending/feed", views.trending_feed, name="trending_feed"),
    path("trending/refresh", views.trending_refresh, name="trending_refresh"),
    path("<str:username>/<media_type:media_type>", views.media_list, name="medialist"),
    path("search", views.media_search, name="search"),
    path(
        "details/<source:source>/<media_type:media_type>/<str:media_id>/<str:title>",
        views.media_details,
        name="media_details",
    ),
    path(
        "details/<source:source>/tv/<str:media_id>/<str:title>/season/<int:season_number>",
        views.season_details,
        name="season_details",
    ),
    path(
        "update-score/<media_type:media_type>/<int:instance_id>",
        views.update_media_score,
        name="update_media_score",
    ),
    path(
        "details/sync/<source:source>/<media_type:media_type>/<str:media_id>",
        views.sync_metadata,
        name="sync_metadata",
    ),
    path(
        "details/sync/<source:source>/<media_type:media_type>/<str:media_id>/<int:season_number>",
        views.sync_metadata,
        name="sync_metadata",
    ),
    path(
        "image_modal/<source:source>/<media_type:media_type>/<str:media_id>",
        views.image_modal,
        name="image_modal",
    ),
    path(
        "image_modal/<source:source>/<media_type:media_type>/<str:media_id>/<int:season_number>",
        views.image_modal,
        name="image_modal",
    ),
    path(
        "image_save/<source:source>/<media_type:media_type>/<str:media_id>",
        views.image_save,
        name="image_save",
    ),
    path(
        "image_save/<source:source>/<media_type:media_type>/<str:media_id>/<int:season_number>",
        views.image_save,
        name="image_save",
    ),
    path(
        "track_modal/<source:source>/<media_type:media_type>/<str:media_id>",
        views.track_modal,
        name="track_modal",
    ),
    path(
        "track_modal/<source:source>/<media_type:media_type>/<str:media_id>/<int:season_number>",
        views.track_modal,
        name="track_modal",
    ),
    path(
        "progress_edit/<media_type:media_type>/<int:instance_id>",
        views.progress_edit,
        name="progress_edit",
    ),
    path(
        "episode_info/<media_type:media_type>/<int:instance_id>",
        views.episode_info,
        name="episode_info",
    ),
    path("media_save", views.media_save, name="media_save"),
    path("media_delete", views.media_delete, name="media_delete"),
    path("alerts", views.notification_center, name="notification_center"),
    path(
        "alerts/clear",
        views.clear_notifications,
        name="clear_notifications",
    ),
    path(
        "alerts/dismiss",
        views.dismiss_notifications,
        name="dismiss_notifications",
    ),
    path(
        "user_messages/mark_shown",
        views.mark_user_messages_shown,
        name="mark_user_messages_shown",
    ),
    path("episode_save", views.episode_save, name="episode_save"),
    path(
        "history_modal/<source:source>/<media_type:media_type>/<str:media_id>",
        views.history_modal,
        name="history_modal",
    ),
    path(
        "history_modal/<source:source>/<media_type:media_type>/<str:media_id>/<int:season_number>",
        views.history_modal,
        name="history_modal",
    ),
    path(
        "history_modal/<source:source>/<media_type:media_type>/<str:media_id>/<int:season_number>/<int:episode_number>",
        views.history_modal,
        name="history_modal",
    ),
    path(
        "history/<str:media_type>/<int:history_id>/delete/",
        views.delete_history_record,
        name="delete_history_record",
    ),
    path("create", views.create_entry, name="create_entry"),
    path("search/parent_tv", views.search_parent_tv, name="search_parent_tv"),
    path(
        "search/parent_season",
        views.search_parent_season,
        name="search_parent_season",
    ),
    path("statistics", views.statistics, name="statistics"),
]
