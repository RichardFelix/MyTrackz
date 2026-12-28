from django.urls import path

from users import instance_admin, onboarding, views

urlpatterns = [
    path("profiles/", views.public_profiles, name="public_profiles"),
    path("profiles/<str:username>/", views.public_profile, name="named_profile"),
    path("settings/account", views.account, name="account"),
    path("settings/notifications", views.notifications, name="notifications"),
    path("notifications/search/", views.search_items, name="search_notification_items"),
    path(
        "notifications/exclude/",
        views.exclude_item,
        name="exclude_notification_item",
    ),
    path(
        "notifications/include/",
        views.include_item,
        name="include_notification_item",
    ),
    path("test_notification", views.test_notification, name="test_notification"),
    path("settings/preferences", views.preferences, name="preferences"),
    path("settings/integrations", views.integrations, name="integrations"),
    path("settings/import", views.import_data, name="import_data"),
    path("settings/export", views.export_data, name="export_data"),
    path("settings/advanced", views.advanced, name="advanced"),
    path("settings/about", views.about, name="about"),
    path("settings/admin", instance_admin.instance_admin, name="instance_admin"),
    path(
        "settings/admin/users/<int:user_id>",
        instance_admin.instance_admin_user_action,
        name="instance_admin_user_action",
    ),
    path(
        "settings/admin/run_task",
        instance_admin.instance_admin_run_task,
        name="instance_admin_run_task",
    ),
    path(
        "change_temporary_password",
        instance_admin.change_temporary_password,
        name="change_temporary_password",
    ),
    path("welcome", onboarding.onboarding, name="onboarding"),
    path("welcome/skip", onboarding.onboarding_skip, name="onboarding_skip"),
    path(
        "welcome/providers/test/<slug:slug>",
        onboarding.onboarding_test_provider,
        name="onboarding_test_provider",
    ),
    path("welcome/<slug:step>", onboarding.onboarding_step, name="onboarding_step"),
    path(
        "delete_import_schedule",
        views.delete_import_schedule,
        name="delete_import_schedule",
    ),
    path("regenerate_token", views.regenerate_token, name="regenerate_token"),
    path("clear_search_cache", views.clear_search_cache, name="clear_search_cache"),
    path("purge_image_cache", views.purge_image_cache, name="purge_image_cache"),
    path(
        "update_plex_usernames",
        views.update_plex_usernames,
        name="update_plex_usernames",
    ),
    path(
        "update_jellyfin_webhook_events",
        views.update_jellyfin_webhook_events,
        name="update_jellyfin_webhook_events",
    ),
]
