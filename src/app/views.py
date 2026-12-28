import json
import logging
import uuid
from collections import Counter
from pathlib import Path

import requests
from django.apps import apps
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_not_required
from django.core.cache import cache
from django.core.paginator import Page, Paginator
from django.db import IntegrityError, transaction
from django.db.models import Max, prefetch_related_objects
from django.http import (
    Http404,
    HttpResponse,
    HttpResponseBadRequest,
    JsonResponse,
    QueryDict,
)
from django.shortcuts import get_object_or_404, redirect, render
from django.templatetags.static import static
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.text import slugify
from django.utils.timezone import datetime
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from app import config, helpers, history_processor
from app import statistics as stats
from app.forms import EpisodeForm, ItemImageForm, ManualItemForm, get_form_class
from app.models import (
    TV,
    BasicMedia,
    GameLaunchers,
    GameOwnership,
    Genre,
    Item,
    MediaTypes,
    Season,
    Sources,
    Status,
    UserMessage,
    get_status_choices,
)
from app.providers import manual, services, tmdb
from app.tasks import (
    cache_item_image,
    compute_discover_feed,
    compute_trending_feed,
    compute_unfinished_collections,
)
from app.templatetags import app_tags
from users.models import (
    DateFormatChoices,
    HomeSortChoices,
    MediaSortChoices,
    MediaStatusChoices,
    User,
)

logger = logging.getLogger(__name__)


def _build_home_section(
    user,
    status,
    sort_by,
    items_limit,
    next_air_datetimes=None,
    *,
    include_hidden=False,
    public=False,
):
    """Build one homepage status section with its grouped media and count."""
    media_types = BasicMedia.objects.get_home_status(
        user=user,
        status=status,
        sort_by=sort_by,
        items_limit=items_limit,
        next_air_datetimes=next_air_datetimes,
        include_hidden=include_hidden,
    )
    if public:
        # Home implicitly includes seasons for TV even when the season list is off.
        enabled = user.get_enabled_media_types()
        media_types = {key: row for key, row in media_types.items() if key in enabled}
    return {
        "key": status,
        "id": slugify(status),
        "media_types": media_types,
        "count": sum(media_list["total"] for media_list in media_types.values()),
    }


def _build_home_in_progress_context(user):
    """Build the complete context for an in-progress homepage section."""
    items_limit = 14
    effective_items_limit = None if user.show_all_home_items else items_limit
    # filled while the section is built, instead of a second pass over the
    # same in-progress media just to find the next release
    next_air_datetimes = [] if user.home_aired_only else None
    return {
        "section": _build_home_section(
            user,
            Status.IN_PROGRESS.value,
            user.home_sort,
            effective_items_limit,
            next_air_datetimes,
        ),
        "current_sort": user.home_sort,
        "items_limit": items_limit,
        "next_home_air_datetime": min(next_air_datetimes or [], default=None),
    }


def _render_home_in_progress_update(request):
    """Render and target a complete in-progress section HTMX update."""
    response = render(
        request,
        "app/components/home_section_update.html",
        _build_home_in_progress_context(request.user),
    )
    response["HX-Retarget"] = "#in-progress"
    response["HX-Reswap"] = "outerHTML"
    return response


@require_GET
def home(request):
    """Home page with media items in progress and planning."""
    if request.user.needs_onboarding and not request.headers.get("HX-Request"):
        # a new account lands here after signing up; walk it through setup once
        return redirect("onboarding")
    sort_by = request.user.update_preference("home_sort", request.GET.get("sort"))
    aired_only = request.GET.get("aired_only")
    if aired_only in ("0", "1"):
        new_value = aired_only == "1"
        if request.user.home_aired_only != new_value:
            request.user.home_aired_only = new_value
            request.user.save(update_fields=["home_aired_only"])
    return render_home(request, request.user, sort_by)


def render_home(request, owner, sort_by, *, public=False):
    """Render Home using the library owner's preferences without changing them."""
    media_type_to_load = request.GET.get("load_media_type")
    status_to_load = request.GET.get("load_status", Status.IN_PROGRESS.value)
    items_limit = 14
    statuses = (Status.IN_PROGRESS.value, Status.PLANNING.value)
    context = {"public_home": public}
    if public:
        context["target_user"] = owner

    # If this is an HTMX request to load more items for a specific media type
    if request.headers.get("HX-Request") and media_type_to_load:
        if public and (
            status_to_load not in statuses
            or media_type_to_load not in owner.get_enabled_media_types()
            or media_type_to_load == MediaTypes.TV.value
        ):
            raise Http404
        list_by_type = BasicMedia.objects.get_home_status(
            user=owner,
            status=status_to_load,
            sort_by=sort_by,
            items_limit=items_limit,
            specific_media_type=media_type_to_load,
        )
        context.update(
            {
                "media_list": list_by_type.get(media_type_to_load, []),
                "home_status": status_to_load,
            }
        )
        return render(request, "app/components/home_grid.html", context)

    # the Custom-order editor lists every title, aired-only hidden ones too,
    # because saving a row replaces that row's whole order
    reordering = (
        not public
        and sort_by == HomeSortChoices.CUSTOM
        and request.GET.get("reorder") == "1"
    )
    next_air_datetimes = (
        [] if not public and owner.home_aired_only and not reordering else None
    )
    home_sections = [
        _build_home_section(
            owner,
            status,
            sort_by,
            None if owner.show_all_home_items or reordering else items_limit,
            next_air_datetimes,
            include_hidden=reordering,
            public=public,
        )
        for status in statuses
    ]

    context.update(
        {
            "home_sections": home_sections,
            "current_sort": sort_by,
            "sort_choices": HomeSortChoices.choices,
            "items_limit": items_limit,
            "next_home_air_datetime": min(next_air_datetimes or [], default=None),
            "reordering": reordering,
        }
    )
    template = "users/public_profile.html" if public else "app/home.html"
    return render(request, template, context)


HOME_ORDER_MAX_KEYS = 20000
HOME_ORDER_MAX_KEY_LENGTH = 200


@require_POST
def home_order(request):
    """Save one home row's Custom order, as arranged in the reorder editor.

    The editor shows every title in the row, so the posted keys replace the
    row's saved order outright; titles that have since left the row drop out.
    The keys arrive as one JSON array in ``order``, not one form field per
    title, so a big row stays under DATA_UPLOAD_MAX_NUMBER_FIELDS (1000).
    """
    status = request.POST.get("status")
    media_type = request.POST.get("media_type")
    try:
        keys = json.loads(request.POST.get("order", ""))
    except ValueError:
        keys = None
    if (
        status not in (Status.IN_PROGRESS.value, Status.PLANNING.value)
        or media_type not in MediaTypes.values
        or not isinstance(keys, list)
        or len(keys) > HOME_ORDER_MAX_KEYS
        or any(
            not isinstance(key, str) or not key or len(key) > HOME_ORDER_MAX_KEY_LENGTH
            for key in keys
        )
    ):
        return HttpResponseBadRequest("Invalid home order.")

    # every row lives in one JSON field: lock the user row so two rows saved
    # at once (two tabs) cannot each write back the other's stale copy
    with transaction.atomic():
        user = User.objects.select_for_update().get(pk=request.user.pk)
        user.set_home_custom_order(status, media_type, list(dict.fromkeys(keys)))
    return HttpResponse(status=204)


@require_GET
def home_in_progress(request):
    """Return the complete in-progress homepage section for an HTMX refresh."""
    return render(
        request,
        "app/components/home_section.html",
        _build_home_in_progress_context(request.user),
    )


def _queue_feed_build(pending_key, task, *task_args):
    """Queue a feed build unless one is already pending.

    The pending marker's value is a unique build id owned by this queueing;
    the task only clears the marker if it still holds its own id, so builds
    queued elsewhere (e.g. the daily beat fan-out) can't wipe a marker for a
    build that's still in flight.
    """
    build_id = str(uuid.uuid4())
    if cache.add(pending_key, build_id, helpers.DISCOVER_FEED_PENDING_TTL):
        task.delay(*task_args, build_id)


def _force_feed_rebuild(feed_key, pending_key, task, *task_args):
    """Queue a feed rebuild, taking over any pending marker.

    ``feed_key`` is deleted first when given. Pass ``None`` to keep serving
    the current feed until the rebuild replaces it (a feed shared by every
    user shouldn't go blank because one of them pressed Refresh). Returns the
    build id that now owns the pending marker.
    """
    build_id = str(uuid.uuid4())
    if feed_key is not None:
        cache.delete(feed_key)
    # set (not add): a refresh deliberately supersedes any in-flight build,
    # which loses ownership of the marker and won't clear it when it lands.
    cache.set(pending_key, build_id, helpers.DISCOVER_FEED_PENDING_TTL)
    task.delay(*task_args, build_id)
    return build_id


@require_GET
def unfinished_collections(request):
    """Return untracked sequels/follow-ups to the user's recently completed media.

    Served from the precomputed per-user cache; a miss queues a build and
    returns an invisible self-polling fragment (the widget shows nothing
    while loading).
    """
    if not request.user.show_continue_story:
        return HttpResponse()

    suggestions = helpers.get_cached_unfinished_collections(request.user)
    if suggestions is None:
        _queue_feed_build(
            helpers.unfinished_collections_pending_key(request.user.id),
            compute_unfinished_collections,
            request.user.id,
        )
        return render(request, "app/components/unfinished_collections_loading.html")

    context = {"suggestions": suggestions}
    return render(request, "app/components/home_unfinished_collections.html", context)


@require_GET
def discover(request):
    """Render the discover page shell; the feed itself loads lazily via HTMX."""
    return render(request, "app/discover.html")


@require_GET
def discover_recommendations(request):
    """Return the user's aggregated cross-library recommendation feed.

    The feed is precomputed by the "Compute discover feed" Celery task and
    served from the cache; on a miss this queues a build (guarded against
    duplicates) and returns a self-polling loading fragment instead.
    """
    suggestions = helpers.get_cached_discover_feed(request.user)
    if suggestions is None:
        _queue_feed_build(
            helpers.discover_feed_pending_key(request.user.id),
            compute_discover_feed,
            request.user.id,
        )
        return render(request, "app/components/discover_loading.html")

    counts = Counter(suggestion["item"]["media_type"] for suggestion in suggestions)
    media_type_counts = [
        (media_type, counts[media_type])
        for media_type in helpers.DISCOVER_MEDIA_TYPES
        if media_type in counts
    ]
    context = {"suggestions": suggestions, "media_type_counts": media_type_counts}
    return render(request, "app/components/discover_recommendations.html", context)


@require_POST
def discover_refresh(request):
    """Invalidate the cached discover feed and queue a rebuild."""
    _force_feed_rebuild(
        helpers.discover_feed_cache_key(request.user.id),
        helpers.discover_feed_pending_key(request.user.id),
        compute_discover_feed,
        request.user.id,
    )
    return render(request, "app/components/discover_loading.html")


@require_GET
def trending(request):
    """Render the trending page shell; the feed itself loads lazily via HTMX."""
    return render(request, "app/trending.html")


def _render_trending_loading(request, building=None):
    """Render the trending loading fragment (self-polls until the feed lands).

    ``building`` is the id of a refresh this user started; the poll carries
    it back so the fragment keeps waiting for that build rather than being
    handed the feed it is replacing.
    """
    return render(
        request,
        "app/components/discover_loading.html",
        {"poll_url_name": "trending_feed", "building": building},
    )


@require_GET
def trending_feed(request):
    """Return the trending feed, filtered to what this user doesn't track yet.

    The feed itself is global (one "Compute trending feed" build shared by all
    users); only the tracked-item/disabled-type filtering is per user.
    """
    building = request.GET.get("building")
    if building and cache.get(helpers.trending_feed_pending_key()) == building:
        # the refresh this user asked for is still running
        return _render_trending_loading(request, building)

    return _render_trending_feed(request)


def _render_trending_feed(request):
    """Render the cached trending feed, or the loading state on a cold cache."""
    suggestions = helpers.get_cached_trending_feed(request.user)
    if suggestions is None:
        _queue_feed_build(
            helpers.trending_feed_pending_key(),
            compute_trending_feed,
        )
        return _render_trending_loading(request)

    counts = Counter(suggestion["item"]["media_type"] for suggestion in suggestions)
    media_type_counts = [
        (media_type, counts[media_type])
        for media_type in helpers.TRENDING_MEDIA_TYPES
        if media_type in counts
    ]
    context = {
        "suggestions": suggestions,
        "media_type_counts": media_type_counts,
        "feed_id": "trending-feed",
        "refresh_url_name": "trending_refresh",
        # the feed is shared by every user, so demo accounts can't rebuild it
        "hide_refresh": request.user.is_demo,
        "empty_message": "Nothing trending right now. Try refreshing in a bit.",
    }
    return render(request, "app/components/discover_recommendations.html", context)


@require_POST
def trending_refresh(request):
    """Queue a rebuild of the trending feed.

    The feed is global, so the current one keeps being served to everyone
    (including this user, should the rebuild fail) until the new one lands.
    """
    if request.user.is_demo:
        return _render_trending_feed(request)

    build_id = _force_feed_rebuild(
        None,
        helpers.trending_feed_pending_key(),
        compute_trending_feed,
    )
    return _render_trending_loading(request, build_id)


@require_POST
def progress_edit(request, media_type, instance_id):
    """Increase or decrease the progress of a media item from home page."""
    operation = request.POST["operation"]

    media = helpers.get_owned_media_or_404(
        request, media_type, instance_id, prefetch=True
    )
    previous_status = media.status

    if operation == "increase":
        media.increase_progress()
    elif operation == "decrease":
        media.decrease_progress()

    if media_type == MediaTypes.SEASON.value:
        # clear prefetch cache to get the updated episodes
        media.refresh_from_db()
        prefetch_related_objects([media], "episodes")

    if (
        request.POST.get("home_section")
        and previous_status == Status.IN_PROGRESS.value
        and media.status != Status.IN_PROGRESS.value
    ):
        return _render_home_in_progress_update(request)

    if (
        request.user.home_aired_only
        and media_type in (MediaTypes.SEASON.value, MediaTypes.ANIME.value)
        and (
            request.POST.get("home_section")
            or request.POST.get("home_layout") == "list"
        )
    ):
        visible_media = BasicMedia.objects.get_home_status(
            user=request.user,
            status=Status.IN_PROGRESS.value,
            sort_by=request.user.home_sort,
            items_limit=0,
            specific_media_type=media_type,
        ).get(media_type, {"items": []})["items"]
        if not any(item.id == media.id for item in visible_media):
            return _render_home_in_progress_update(request)

    context = {
        "media": media,
    }
    if request.POST.get("home_layout") == "list":
        if media.status != Status.IN_PROGRESS.value:
            return HttpResponse()
        context["home_status"] = Status.IN_PROGRESS.value
        return render(
            request,
            "app/components/home_list_item.html",
            context,
        )

    return render(
        request,
        "app/components/progress_changer.html",
        context,
    )


@require_GET
def episode_info(request, media_type, instance_id):
    """Return details for the next episode of owned episodic media."""
    if media_type not in (MediaTypes.SEASON.value, MediaTypes.ANIME.value):
        message = "Episode information is unavailable for this media type"
        raise Http404(message)

    media = helpers.get_owned_media_or_404(
        request,
        media_type,
        instance_id,
        prefetch=True,
    )

    if media_type == MediaTypes.ANIME.value:
        metadata = services.get_media_metadata(
            media_type,
            media.item.media_id,
            media.item.source,
        )
        next_episode_number = media.progress + 1
        max_progress = metadata.get("max_progress")
        episode = None
        if max_progress is None or next_episode_number <= max_progress:
            episode = {
                "episode_number": next_episode_number,
                "title": metadata.get("title", media.item.title),
                "overview": metadata.get("synopsis"),
                "runtime": metadata.get("details", {}).get("runtime"),
                "item": media.item,
            }

        return render(
            request,
            "app/components/home_episode_info.html",
            {
                "media": media,
                "episode": episode,
                "home_status": Status.IN_PROGRESS.value,
            },
        )

    season_metadata = services.get_media_metadata(
        MediaTypes.SEASON.value,
        media.item.media_id,
        media.item.source,
        [media.item.season_number],
    )
    episodes = season_metadata.get("episodes", [])

    if media.progress == 0:
        next_episode_number = episodes[0]["episode_number"] if episodes else None
    else:
        next_episode_number = tmdb.find_next_episode(media.progress, episodes)

    episode = None
    if next_episode_number is not None:
        if media.item.source == Sources.MANUAL.value:
            processed_episodes = manual.process_episodes(
                season_metadata,
                media.episodes.all(),
            )
        else:
            processed_episodes = tmdb.process_episodes(
                season_metadata,
                media.episodes.all(),
            )

        episode = next(
            (
                candidate
                for candidate in processed_episodes
                if candidate["episode_number"] == next_episode_number
            ),
            None,
        )

    if episode is not None:
        episode_item = media.get_episode_item(next_episode_number, season_metadata)
        helpers.refresh_item_image_if_missing(episode_item, episode.get("image"))
        episode["item"] = episode_item

    return render(
        request,
        "app/components/home_episode_info.html",
        {
            "media": media,
            "episode": episode,
            "home_status": Status.IN_PROGRESS.value,
        },
    )


@login_not_required
@helpers.noindex
@require_GET
def media_list(request, username, media_type):
    """Return the media list page."""
    target_user = get_object_or_404(User, username=username)

    # A shared title's filters should never overwrite the owner's saved defaults.
    from_profile = request.GET.get("from_profile") == "1"
    is_owner = request.user == target_user
    if is_owner and not from_profile:
        layout = target_user.update_preference(
            f"{media_type}_layout",
            request.GET.get("layout"),
        )
        sort_filter = target_user.update_preference(
            f"{media_type}_sort",
            request.GET.get("sort"),
        )
        status_filter = target_user.update_preference(
            f"{media_type}_status",
            request.GET.get("status"),
        )
    else:
        # privacy check then media type check; owners always see their own library
        if not is_owner and (target_user.profile_private or not target_user.is_active):
            msg = "User not found"
            raise Http404(msg)

        enabled_media_types = target_user.get_enabled_media_types()
        if not enabled_media_types:
            msg = "User doesn't have any media types enabled"
            raise Http404(msg)

        if media_type not in enabled_media_types:
            return redirect(
                "medialist",
                username=target_user.username,
                media_type=enabled_media_types[0],
            )

        layout = target_user.get_valid_preference(
            f"{media_type}_layout",
            request.GET.get("layout"),
        )
        sort_filter = target_user.get_valid_preference(
            f"{media_type}_sort",
            request.GET.get("sort"),
        )
        status_filter = target_user.get_valid_preference(
            f"{media_type}_status",
            request.GET.get("status"),
        )

    filters = _get_library_filters(media_type, request.GET)
    page = request.GET.get("page", 1)
    removed = _get_removed_count(request)

    # Prepare status filter for database query
    if not status_filter:
        status_filter = MediaStatusChoices.ALL

    # Get media list with filters applied
    media_queryset = BasicMedia.objects.get_media_list(
        user=target_user,
        media_type=media_type,
        status_filter=status_filter,
        sort_filter=sort_filter,
        **filters,
    )

    media_page = _get_library_page(media_queryset, page, removed)

    BasicMedia.objects.annotate_max_progress(
        media_page.object_list,
        media_type,
    )

    context = {
        "media_type": media_type,
        "from_profile": from_profile,
        "media_type_plural": app_tags.media_type_readable_plural(media_type).lower(),
        "media_list": media_page,
        "current_layout": layout,
        "layout_class": ".media-grid" if layout == "grid" else "tbody",
        "current_sort": sort_filter,
        "current_status": status_filter,
        "current_genre": filters["genre_filter"],
        "genre_filter_label": (
            "All Brands"
            if media_type == MediaTypes.SNEAKER.value
            else "All Themes"
            if media_type == MediaTypes.LEGO.value
            else "All Genres"
        ),
        "current_format": filters["format_filter"],
        "current_launcher": filters["launcher_filter"],
        "launcher_choices": (
            GameLaunchers.choices if media_type == MediaTypes.GAME.value else []
        ),
        "sort_choices": MediaSortChoices.choices,
        "status_choices": get_status_choices(target_user, include_all=True),
        "target_user": target_user,
        "is_htmx": bool(request.headers.get("HX-Request")),
        "removed": removed,
    }

    # Handle HTMX requests for partial updates
    if request.headers.get("HX-Request"):
        # Filtering from empty list
        if request.headers.get("HX-Target") == "empty_list":
            # If still empty, keep user in the same page
            if not media_page.object_list:
                return HttpResponse(status=204)
            response = HttpResponse()
            response["HX-Redirect"] = reverse(
                "medialist", args=[target_user.username, media_type]
            )
            return response
        if layout == "grid":
            template_name = "app/components/media_grid_items.html"
        else:
            template_name = "app/components/media_table_items.html"
    else:
        template_name = "app/media_list.html"
        # only the full page renders the genre dropdown; partial swaps
        # (infinite scroll, search keystrokes) shouldn't pay the query
        context["genre_choices"] = list(
            Genre.objects.filter(
                **{f"items__{media_type}__user": target_user},
            )
            .distinct()
            .values_list("name", flat=True),
        )
        context["format_choices"] = _get_format_choices(media_type, target_user)

    return render(request, template_name, context)


LIBRARY_PAGE_SIZE = 32
NOTIFICATIONS_PAGE_SIZE = 50


def _get_library_filters(media_type, params):
    """Return the get_media_list filters carried in a library request's params.

    Shared by media_list and _render_library_item so an edited card is judged
    against exactly the filters the library page applied.
    """
    return {
        "search": params.get("search", ""),
        "genre_filter": params.get("genre", ""),
        "format_filter": params.get("format", ""),
        "launcher_filter": _get_launcher_filter(
            media_type,
            params.get("launcher", ""),
        ),
    }


class _OffsetPage(Page):
    """A library page pulled back by the cards removed in place on the client.

    Deleting a card, or editing it out of the active filter, drops it from the
    already-loaded pages without a reload, so every later page would start
    that many items too far and silently skip them.
    """

    def __init__(self, object_list, number, paginator, end):
        super().__init__(object_list, number, paginator)
        self._end = end

    def has_next(self):
        return self._end < self.paginator.count

    def next_page_number(self):
        return self.number + 1


def _get_removed_count(request):
    """Return how many cards the client removed from the loaded library pages."""
    try:
        return max(int(request.GET.get("removed", 0)), 0)
    except ValueError:
        return 0


def _get_library_page(queryset, page, removed):
    """Paginate the library, shifting later pages back by removed cards."""
    paginator = Paginator(queryset, LIBRARY_PAGE_SIZE)
    if not removed:
        return paginator.get_page(page)

    try:
        number = max(int(page), 1)
    except (TypeError, ValueError):
        number = 1
    start = max((number - 1) * LIBRARY_PAGE_SIZE - removed, 0)
    end = start + LIBRARY_PAGE_SIZE
    return _OffsetPage(queryset[start:end], number, paginator, end)


def _render_library_item(request, media_type, item_id):
    """Re-render one library card/row after an in-place edit or delete.

    The library shows one entry per item, so the card is keyed by item: after
    deleting a repeat the card shows the next-latest entry instead. When the
    item no longer matches the active filters the card is removed.
    """
    user = request.user
    filters = QueryDict(request.POST.get("library_filters", ""))
    status_filter = user.get_valid_preference(
        f"{media_type}_status",
        filters.get("status"),
    )
    media_queryset = BasicMedia.objects.get_media_list(
        user=user,
        media_type=media_type,
        status_filter=status_filter or MediaStatusChoices.ALL,
        sort_filter=user.get_valid_preference(
            f"{media_type}_sort",
            filters.get("sort"),
        ),
        **_get_library_filters(media_type, filters),
    )
    media = media_queryset.filter(item_id=item_id).first()
    if media:
        BasicMedia.objects.annotate_max_progress([media], media_type)

    response = render(
        request,
        "app/components/library_item_update.html",
        {
            "media": media,
            "media_type": media_type,
            "media_list": {"paginator": {"count": media_queryset.count()}},
            "layout": user.get_valid_preference(
                f"{media_type}_layout",
                filters.get("layout"),
            ),
            "target_user": user,
            "is_htmx": True,
        },
    )
    if not media:
        response["HX-Reswap"] = "delete"
    return response


def _get_format_choices(media_type, target_user):
    """Return the format-filter options for the user's library.

    The format filter is anime-only (TV vs Movie vs OVA...). A single-option
    filter is noise, so fewer than two distinct formats renders no dropdown.
    """
    if media_type != MediaTypes.ANIME.value:
        return []
    format_choices = sorted(
        Item.objects.filter(
            **{f"{media_type}__user": target_user},
        )
        .exclude(media_format="")
        .values_list("media_format", flat=True)
        # clear Item's default ordering: its column would join the DISTINCT
        # and duplicate each format once per item
        .order_by()
        .distinct(),
    )
    return format_choices if len(format_choices) > 1 else []


def _get_launcher_filter(media_type, requested_launcher):
    """Return a supported launcher only for the games library."""
    if (
        media_type == MediaTypes.GAME.value
        and requested_launcher in GameLaunchers.values
    ):
        return requested_launcher
    return ""


@require_GET
def media_search(request):
    """Return the media search page."""
    media_type = request.user.update_preference(
        "last_search_type",
        request.GET["media_type"],
    )
    query = request.GET["q"]
    page = int(request.GET.get("page", 1))
    layout = request.GET.get("layout", "grid")

    # only receives source when searching with secondary source
    source = request.GET.get(
        "source",
        config.get_default_source_name(media_type).value,
    )

    data = services.search(media_type, query, page, source)

    # Enrich search results with user tracking data
    if data.get("results"):
        data["results"] = helpers.enrich_items_with_user_data(
            request.user, data["results"], "search"
        )

    context = {
        "data": data,
        "source": source,
        "media_type": media_type,
        "layout": layout,
    }

    return render(request, "app/search.html", context)


@require_GET
def media_details(request, source, media_type, media_id, title):  # noqa: ARG001 title for URL
    """Return the details page for a media item."""
    media_metadata = services.get_media_metadata(media_type, media_id, source)
    user_medias = BasicMedia.objects.filter_media_prefetch(
        request.user,
        media_id,
        media_type,
        source,
    )
    current_instance = user_medias[0] if user_medias else None

    if current_instance is not None:
        helpers.refresh_item_image_if_missing(
            current_instance.item, media_metadata.get("image")
        )
        item = current_instance.item
    else:
        item = helpers.ensure_item_cached(media_metadata, media_type)

    item.set_genres_from_metadata(media_metadata)
    item.set_format_from_metadata(media_metadata)

    # Enrich related items with user tracking data
    if media_metadata.get("related"):
        for section_name, related_items in media_metadata["related"].items():
            if related_items:
                media_metadata["related"][section_name] = (
                    helpers.enrich_items_with_user_data(
                        request.user, related_items, section_name
                    )
                )

    if current_instance is not None and media_type == MediaTypes.SNEAKER.value:
        media_metadata["details"] = {
            "brand": current_instance.brand,
            "style_code": current_instance.style_code,
            "colorway": current_instance.colorway,
            "release_date": (
                current_instance.release_date.isoformat()
                if current_instance.release_date
                else None
            ),
        }

    if media_type in ["tv", "movie"]:
        watch_providers = tmdb.filter_providers(
            media_metadata.get("providers"), request.user.watch_provider_region
        )
    else:
        watch_providers = None

    context = {
        "media": media_metadata,
        "media_type": media_type,
        "user_medias": user_medias,
        "current_instance": current_instance,
        "watch_providers": watch_providers,
        "watch_provider_region": request.user.watch_provider_region,
    }
    return render(request, "app/media_details.html", context)


@require_GET
def season_details(request, source, media_id, title, season_number):  # noqa: ARG001 For URL
    """Return the details page for a season."""
    tv_with_seasons_metadata = services.get_media_metadata(
        "tv_with_seasons",
        media_id,
        source,
        [season_number],
    )
    season_metadata = tv_with_seasons_metadata[f"season/{season_number}"]

    user_medias = BasicMedia.objects.filter_media_prefetch(
        request.user,
        media_id,
        MediaTypes.SEASON.value,
        source,
        season_number=season_number,
    )

    current_instance = user_medias[0] if user_medias else None
    episodes_in_db = current_instance.episodes.all() if current_instance else []

    if current_instance is not None:
        helpers.refresh_item_image_if_missing(
            current_instance.item, season_metadata.get("image")
        )
    else:
        helpers.ensure_item_cached(season_metadata, MediaTypes.SEASON.value)

    if source == Sources.MANUAL.value:
        season_metadata["episodes"] = manual.process_episodes(
            season_metadata,
            episodes_in_db,
        )
    else:
        season_metadata["episodes"] = tmdb.process_episodes(
            season_metadata,
            episodes_in_db,
        )

    # Enrich related items with user tracking data
    if season_metadata.get("related"):
        for section_name, related_items in season_metadata["related"].items():
            if related_items:
                season_metadata["related"][section_name] = (
                    helpers.enrich_items_with_user_data(
                        request.user,
                        related_items,
                        section_name,
                    )
                )

    context = {
        "media": season_metadata,
        "tv": tv_with_seasons_metadata,
        "media_type": MediaTypes.SEASON.value,
        "user_medias": user_medias,
        "current_instance": current_instance,
        "watch_providers": tmdb.filter_providers(
            season_metadata.get("providers"), request.user.watch_provider_region
        ),
        "watch_provider_region": request.user.watch_provider_region,
    }
    return render(request, "app/media_details.html", context)


@require_POST
def update_media_score(request, media_type, instance_id):
    """Update the user's score for a media item."""
    media = helpers.get_owned_media_or_404(request, media_type, instance_id)

    score = float(request.POST.get("score"))
    media.score = score
    media.save()
    logger.info(
        "%s score updated to %s",
        media,
        score,
    )

    return JsonResponse(
        {
            "success": True,
            "score": score,
        },
    )


def _episode_image_changed(episode_item, episode_data):
    """Return True when a synced episode image should be replaced.

    User-set custom images (image_locked) are never replaced.
    """
    return not episode_item.image_locked and episode_item.image != episode_data["image"]


def _sync_item_defaults(media_id, source, media_type, season_number, metadata):
    """Build the item defaults for a metadata sync.

    Preserves a user-set custom image (image_locked) instead of overwriting
    it with the provider's.
    """
    defaults = {
        "title": metadata["title"],
        "image": metadata["image"],
    }
    if Item.objects.filter(
        media_id=media_id,
        source=source,
        media_type=media_type,
        season_number=season_number,
        image_locked=True,
    ).exists():
        del defaults["image"]
    return defaults


def _sync_existing_episodes(metadata, source, media_id, season_number, title):
    """Refresh existing episode Items from newly fetched season metadata."""
    episodes = tmdb.process_episodes(metadata, [])
    existing_episodes = {
        episode.episode_number: episode
        for episode in Item.objects.filter(
            source=source,
            media_type=MediaTypes.EPISODE.value,
            media_id=media_id,
            season_number=season_number,
        )
    }

    episodes_to_update = []
    episodes_with_new_image = []
    for episode_data in episodes:
        episode_item = existing_episodes.get(episode_data["episode_number"])
        if episode_item is None:
            continue

        episode_item.title = episode_data["title"]
        if _episode_image_changed(episode_item, episode_data):
            episode_item.image = episode_data["image"]
            episode_item.image_cached = False
            episodes_with_new_image.append(episode_item)
        episodes_to_update.append(episode_item)

    logger.info(
        "Found %s existing episodes to update for %s",
        len(episodes_to_update),
        title,
    )
    if not episodes_to_update:
        return

    updated_count = Item.objects.bulk_update(
        episodes_to_update,
        ["title", "image", "image_cached"],
        batch_size=100,
    )
    logger.info("Successfully updated %s episodes for %s", updated_count, title)
    for updated_item in episodes_with_new_image:
        if updated_item.image and updated_item.image != settings.IMG_NONE:
            cache_item_image.delay(updated_item.id, updated_item.image)


@require_POST
def sync_metadata(request, source, media_type, media_id, season_number=None):
    """Refresh the metadata for a media item."""
    if source == Sources.MANUAL.value:
        msg = "Manual items cannot be synced."
        messages.error(request, msg)
        return HttpResponse(
            msg,
            status=400,
            headers={"HX-Redirect": request.POST.get("next", "/")},
        )

    if source == Sources.TMDB.value and media_type in {
        MediaTypes.TV.value,
        MediaTypes.SEASON.value,
    }:
        cache_key = tmdb.metadata_cache_key(media_type, media_id, season_number)
    else:
        cache_key = f"{source}_{media_type}_{media_id}"
        if media_type == MediaTypes.SEASON.value:
            cache_key += f"_{season_number}"

    ttl = cache.ttl(cache_key)
    logger.debug("%s - Cache TTL for: %s", cache_key, ttl)

    if ttl is not None and ttl > (settings.CACHE_TIMEOUT - 3):
        msg = "The data was recently synced, please wait a few seconds."
        messages.error(request, msg)
        logger.error(msg)
    else:
        deleted = cache.delete(cache_key)
        logger.debug("%s - Old cache deleted: %s", cache_key, deleted)

        metadata = services.get_media_metadata(
            media_type,
            media_id,
            source,
            [season_number],
        )
        item, _ = Item.objects.update_or_create(
            media_id=media_id,
            source=source,
            media_type=media_type,
            season_number=season_number,
            defaults=_sync_item_defaults(
                media_id,
                source,
                media_type,
                season_number,
                metadata,
            ),
        )
        item.set_format_from_metadata(metadata)
        title = metadata["title"]
        if season_number:
            title += f" - Season {season_number}"

        if media_type == MediaTypes.SEASON.value:
            _sync_existing_episodes(
                metadata,
                source,
                media_id,
                season_number,
                title,
            )

        item.fetch_releases(delay=False)

        msg = f"{title} was synced to {Sources(source).label} successfully."
        messages.success(request, msg)

    if request.headers.get("HX-Request"):
        return HttpResponse(
            status=204,
            headers={
                "HX-Redirect": request.POST["next"],
            },
        )
    return helpers.redirect_back(request)


@require_GET
def image_modal(request, source, media_type, media_id, season_number=None):
    """Return the custom-image form for a media item."""
    if request.user.is_demo:
        return HttpResponse("Demo accounts cannot change images.", status=403)

    item = get_object_or_404(
        Item,
        media_id=media_id,
        source=source,
        media_type=media_type,
        season_number=season_number,
    )
    form = ItemImageForm(initial={"image": item.image})
    can_revert = item.image_locked and (
        item.image_original or source != Sources.MANUAL.value
    )
    return render(
        request,
        "app/components/fill_image.html",
        {
            "item": item,
            "form": form,
            "can_revert": can_revert,
            "return_url": request.GET["return_url"],
        },
    )


def _revert_item_image(request, item, source, media_type, media_id, season_number):
    """Restore the image the item had before the user's first custom image.

    Items locked before image_original existed have no stored original, so
    they fall back to the provider's current image.
    """
    if item.image_original:
        item.image = item.image_original
    elif source == Sources.MANUAL.value:
        messages.error(request, "This item has no original image to revert to.")
        return helpers.redirect_back(request)
    else:
        metadata = services.get_media_metadata(
            media_type,
            media_id,
            source,
            [season_number],
        )
        item.image = metadata["image"]

    item.image_original = ""
    item.image_locked = False
    item.save()
    msg = f"{item} image was reverted to the original."
    logger.info(msg)
    messages.success(request, msg)
    return helpers.redirect_back(request)


@require_POST
def image_save(request, source, media_type, media_id, season_number=None):
    """Save a custom image URL for an item, or revert to the original image.

    Item rows are global, so a custom image changes the poster for every user
    on the instance. Saving remembers the previous image and locks the item
    against metadata-sync overwrites; reverting restores the remembered image
    and unlocks it.
    """
    if request.user.is_demo:
        messages.error(request, "Demo accounts cannot change images.")
        return helpers.redirect_back(request)

    item = get_object_or_404(
        Item,
        media_id=media_id,
        source=source,
        media_type=media_type,
        season_number=season_number,
    )

    if request.POST.get("operation") == "revert":
        return _revert_item_image(
            request,
            item,
            source,
            media_type,
            media_id,
            season_number,
        )

    form = ItemImageForm(request.POST)
    if form.is_valid():
        if not item.image_locked:
            # remember the pre-custom image once; later custom saves keep it
            item.image_original = item.image
        item.image = form.cleaned_data["image"]
        item.image_locked = True
        item.save()
        msg = f"{item} image was updated."
        logger.info(msg)
        messages.success(request, msg)
    else:
        messages.error(request, "Enter a valid image URL.")
    return helpers.redirect_back(request)


@require_GET
def track_modal(
    request,
    source,
    media_type,
    media_id,
    season_number=None,
):
    """Return the tracking form for a media item."""
    instance_id = request.GET.get("instance_id")
    if instance_id:
        media = BasicMedia.objects.get_media(
            request.user,
            media_type,
            instance_id,
        )
    elif request.GET.get("is_create"):
        media = None
    else:
        # no specific instance, try to find the first one
        user_medias = BasicMedia.objects.filter_media(
            request.user,
            media_id,
            media_type,
            source,
            season_number=season_number,
        )
        media = user_medias.first()
        if media:
            instance_id = media.id

    initial_data = {
        "media_id": media_id,
        "source": source,
        "media_type": media_type,
        "season_number": season_number,
        "instance_id": instance_id,
    }

    if media:
        title = media.item
        if media_type in {MediaTypes.GAME.value, MediaTypes.LEGO.value}:
            initial_data["progress"] = helpers.minutes_to_hhmm(media.progress)
    else:
        title = services.get_media_metadata(
            media_type,
            media_id,
            source,
            [season_number],
        )["title"]
        if media_type == MediaTypes.SEASON.value:
            title += f" S{season_number}"

    form = get_form_class(media_type)(
        instance=media,
        initial=initial_data,
        user=request.user,
    )

    return render(
        request,
        "app/components/fill_track.html",
        {
            "title": title,
            "form": form,
            "media": media,
            "return_url": request.GET["return_url"],
            "library_item": bool(request.GET.get("library_item")),
        },
    )


@require_POST
def media_save(request):
    """Save or update media data to the database."""
    media_id = request.POST["media_id"]
    source = request.POST["source"]
    media_type = request.POST["media_type"]
    season_number = request.POST.get("season_number")
    instance_id = request.POST.get("instance_id")

    if instance_id:
        instance = helpers.get_owned_media_or_404(request, media_type, instance_id)
    else:
        metadata = services.get_media_metadata(
            media_type,
            media_id,
            source,
            [season_number],
        )
        item, _ = Item.objects.get_or_create(
            media_id=media_id,
            source=source,
            media_type=media_type,
            season_number=season_number,
            defaults={
                "title": metadata["title"],
                "image": metadata["image"],
            },
        )
        item.set_format_from_metadata(metadata)
        model = apps.get_model(app_label="app", model_name=media_type)
        instance = model(item=item, user=request.user)

    # Validate the form and save the instance if it's valid
    form_class = get_form_class(media_type)
    form = form_class(request.POST, instance=instance, user=request.user)
    if form.is_valid():
        form.save()
        logger.info("%s saved successfully.", form.instance)
    else:
        logger.error(form.errors.as_json())
        helpers.form_error_messages(form, request)

    if request.POST.get("library_item"):
        if not form.is_valid():
            # keep the modal open so the entry can be corrected
            response = render(
                request,
                "app/components/messages/messages_oob.html",
            )
            response["HX-Reswap"] = "none"
            return response
        return _render_library_item(request, media_type, instance.item_id)

    return helpers.redirect_back(request)


@require_POST
def media_delete(request):
    """Delete media data from the database."""
    instance_id = request.POST["instance_id"]
    media_type = request.POST["media_type"]
    media = helpers.get_owned_media_or_404(request, media_type, instance_id)
    media.delete()
    logger.info("%s deleted successfully.", media)

    if request.POST.get("library_item"):
        return _render_library_item(request, media_type, media.item_id)

    return helpers.redirect_back(request)


@require_GET
def notification_center(request):
    """List the user's saved notifications, newest first."""
    paginator = Paginator(
        UserMessage.objects.filter(user=request.user).order_by("-created_at", "-id"),
        NOTIFICATIONS_PAGE_SIZE,
    )
    notifications = paginator.get_page(request.GET.get("page"))
    context = {
        "notifications": notifications,
        "newest_id": UserMessage.objects.filter(user=request.user).aggregate(
            newest=Max("id"),
        )["newest"],
        "unread_ids": [
            notification.id
            for notification in notifications
            if notification.shown_at is None
        ],
    }
    return render(request, "app/notifications.html", context)


@require_POST
def clear_notifications(request):
    """Delete the notifications that existed when the page was opened."""
    up_to = request.POST.get("up_to", "")
    if not up_to.isdecimal():
        return HttpResponseBadRequest("Invalid notification.")

    UserMessage.objects.filter(user=request.user, id__lte=int(up_to)).delete()
    return redirect("notification_center")


@require_POST
def dismiss_notifications(request):
    """Mark every notification as read from Home, keeping them on their page."""
    UserMessage.objects.filter(user=request.user, shown_at__isnull=True).update(
        shown_at=timezone.now(),
    )
    return render(request, "app/components/messages/unread_badge_oob.html")


@require_POST
def mark_user_messages_shown(request):
    """Mark the posted notifications as read and return the refreshed badges."""
    message_ids = [
        int(message_id)
        for message_id in request.POST.getlist("message_ids")
        if message_id.isdigit()
    ]
    if message_ids:
        UserMessage.objects.filter(
            id__in=message_ids,
            user=request.user,
            shown_at__isnull=True,
        ).update(shown_at=timezone.now())
    return render(request, "app/components/messages/unread_badge_oob.html")


@require_POST
def episode_save(request):
    """Handle the creation, deletion, and updating of episodes for a season."""
    media_id = request.POST["media_id"]
    season_number = int(request.POST["season_number"])
    episode_number = int(request.POST["episode_number"])
    source = request.POST["source"]

    form = EpisodeForm(request.POST)
    if not form.is_valid():
        logger.error("Form validation failed: %s", form.errors)
        return HttpResponseBadRequest("Invalid form data")

    try:
        related_season = Season.objects.get(
            item__media_id=media_id,
            item__source=source,
            item__season_number=season_number,
            item__episode_number=None,
            user=request.user,
        )
    except Season.DoesNotExist:
        tv_with_seasons_metadata = services.get_media_metadata(
            "tv_with_seasons",
            media_id,
            source,
            [season_number],
        )
        season_metadata = tv_with_seasons_metadata[f"season/{season_number}"]

        item, _ = Item.objects.get_or_create(
            media_id=media_id,
            source=Sources.TMDB.value,
            media_type=MediaTypes.SEASON.value,
            season_number=season_number,
            defaults={
                "title": tv_with_seasons_metadata["title"],
                "image": season_metadata["image"],
            },
        )
        related_season = Season.objects.create(
            item=item,
            user=request.user,
            score=None,
            status=Status.IN_PROGRESS.value,
            notes="",
        )

        logger.info("%s did not exist, it was created successfully.", related_season)

    with transaction.atomic():
        if request.user.auto_mark_previous_episodes:
            try:
                with transaction.atomic():
                    related_season.mark_previous_episodes_watched(
                        episode_number,
                        form.cleaned_data["end_date"],
                    )
            except (
                KeyError,
                TypeError,
                ValueError,
                requests.RequestException,
                services.ProviderAPIError,
            ):
                logger.warning(
                    "Could not mark previous episodes for %s S%02dE%02d",
                    related_season.item.title,
                    season_number,
                    episode_number,
                    exc_info=True,
                )
                messages.warning(
                    request,
                    "The selected episode was tracked, but earlier episodes could "
                    "not be marked watched.",
                )

        related_season.watch(episode_number, form.cleaned_data["end_date"])

    return helpers.redirect_back(request)


@require_http_methods(["GET", "POST"])
def create_entry(request):
    """Return the form for manually adding media items."""
    if request.method == "GET":
        media_types = MediaTypes.values
        return render(
            request,
            "app/create_entry.html",
            {
                "media_types": media_types,
                "launcher_choices": GameLaunchers.choices,
                "default_launcher": GameLaunchers.STEAM.value,
                "ownership_choices": GameOwnership.choices,
                "default_ownership": GameOwnership.OWNED.value,
            },
        )

    # Process the form submission
    form = ManualItemForm(request.POST, user=request.user)
    if not form.is_valid():
        # Handle form validation errors
        logger.error(form.errors.as_json())
        helpers.form_error_messages(form, request)
        return redirect("create_entry")

    # Try to save the item
    try:
        item = form.save()
    except IntegrityError:
        # Handle duplicate item
        media_name = form.cleaned_data["title"]
        if form.cleaned_data.get("season_number"):
            media_name += f" - Season {form.cleaned_data['season_number']}"
        if form.cleaned_data.get("episode_number"):
            media_name += f" - Episode {form.cleaned_data['episode_number']}"

        logger.exception("%s already exists in the database.", media_name)
        messages.error(request, f"{media_name} already exists in the database.")
        return redirect("create_entry")

    # Prepare and validate the media form
    updated_request = request.POST.copy()
    updated_request.update({"source": item.source, "media_id": item.media_id})
    media_form = get_form_class(item.media_type)(updated_request, user=request.user)

    if not media_form.is_valid():
        # Handle media form validation errors
        logger.error(media_form.errors.as_json())
        helpers.form_error_messages(media_form, request)

        # Delete the item since the media creation failed
        item.delete()
        logger.info("%s was deleted due to media form validation failure", item)
        return redirect("create_entry")

    # Save the media instance
    media_form.instance.user = request.user
    media_form.instance.item = item

    # Handle relationships based on media type
    if item.media_type == MediaTypes.SEASON.value:
        media_form.instance.related_tv = form.cleaned_data["parent_tv"]
    elif item.media_type == MediaTypes.EPISODE.value:
        media_form.instance.related_season = form.cleaned_data["parent_season"]

    media_form.save()

    # Success message
    msg = f"{item} added successfully."
    messages.success(request, msg)
    logger.info(msg)

    return redirect("create_entry")


@require_GET
def search_parent_tv(request):
    """Return the search results for parent TV shows."""
    query = request.GET.get("q", "").strip()

    if len(query) <= 1:
        return render(request, "app/components/search_parent_tv.html")

    logger.debug(
        "%s - Searching for TV shows with query: %s",
        request.user.username,
        query,
    )

    parent_tvs = TV.objects.filter(
        user=request.user,
        item__source=Sources.MANUAL.value,
        item__media_type=MediaTypes.TV.value,
        item__title__icontains=query,
    )[:5]

    return render(
        request,
        "app/components/search_parent_tv.html",
        {"results": parent_tvs, "query": query},
    )


@require_GET
def search_parent_season(request):
    """Return the search results for parent seasons."""
    query = request.GET.get("q", "").strip()

    if len(query) <= 1:
        return render(request, "app/components/search_parent_tv.html")

    logger.debug(
        "%s - Searching for seasons with query: %s",
        request.user.username,
        query,
    )

    parent_seasons = Season.objects.filter(
        user=request.user,
        item__source=Sources.MANUAL.value,
        item__media_type=MediaTypes.SEASON.value,
        item__title__icontains=query,
    )[:5]

    return render(
        request,
        "app/components/search_parent_season.html",
        {"results": parent_seasons, "query": query},
    )


@require_GET
def history_modal(
    request,
    source,
    media_type,
    media_id,
    season_number=None,
    episode_number=None,
):
    """Return the history page for a media item."""
    user_medias = BasicMedia.objects.filter_media(
        request.user,
        media_id,
        media_type,
        source,
        season_number=season_number,
        episode_number=episode_number,
    )

    total_medias = user_medias.count()
    timeline_entries = []
    for index, media in enumerate(user_medias, start=1):
        if history := media.history.all():
            media_entry_number = total_medias - index + 1
            timeline_entries.extend(
                history_processor.process_history_entries(
                    history,
                    media_type,
                    media_entry_number,
                    request.user,
                ),
            )
    return render(
        request,
        "app/components/fill_history.html",
        {
            "media_type": media_type,
            "timeline": timeline_entries,
            "total_medias": total_medias,
            "return_url": request.GET["return_url"],
        },
    )


@require_http_methods(["DELETE"])
def delete_history_record(request, media_type, history_id):
    """Delete a specific history record."""
    try:
        historical_model = apps.get_model(
            app_label="app",
            model_name=f"historical{media_type.lower()}",
        )

        historical_model.objects.get(
            history_id=history_id,
            history_user=request.user,
        ).delete()

        logger.info(
            "Deleted history record %s",
            str(history_id),
        )

        # Return empty 200 response - the element will be removed by HTMX
        return HttpResponse()

    except historical_model.DoesNotExist:
        logger.exception(
            "History record %s not found for user %s",
            str(history_id),
            str(request.user),
        )
        return HttpResponse("Record not found", status=404)


@require_GET
def statistics(request):
    """Return the statistics page."""
    # Set default date range to last year
    timeformat = "%Y-%m-%d"
    today = timezone.localdate()
    try:
        one_year_ago = today.replace(year=today.year - 1)
    except ValueError:
        # 29 February has no counterpart in the previous year
        one_year_ago = today.replace(year=today.year - 1, day=28)

    # Get date parameters with defaults
    start_date_str = request.GET.get("start-date") or one_year_ago.strftime(timeformat)
    end_date_str = request.GET.get("end-date") or today.strftime(timeformat)

    if start_date_str == "all" and end_date_str == "all":
        start_date = None
        end_date = None
    else:
        start_date = parse_date(start_date_str)
        end_date = parse_date(end_date_str)

        if start_date and end_date:
            # Convert to datetime with timezone awareness
            start_date = timezone.make_aware(
                datetime.combine(start_date, datetime.min.time()),
            )

            # End date should be end of day
            end_date = timezone.make_aware(
                datetime.combine(end_date, datetime.max.time()),
            )

    # Get all user media data in a single operation
    user_media, media_count = stats.get_user_media(
        request.user,
        start_date,
        end_date,
    )

    # Calculate all statistics from the retrieved data
    media_type_distribution = stats.get_media_type_distribution(
        media_count,
    )
    score_distribution, top_rated = stats.get_score_distribution(user_media)
    status_distribution = stats.get_status_distribution(user_media, request.user)
    status_pie_chart_data = stats.get_status_pie_chart_data(
        status_distribution,
    )
    timeline = stats.get_timeline(user_media)

    activity_data = stats.get_activity_data(request.user, start_date, end_date)

    context = {
        "start_date": start_date,
        "end_date": end_date,
        "media_count": media_count,
        "activity_data": activity_data,
        "media_type_distribution": media_type_distribution,
        "score_distribution": score_distribution,
        "top_rated": top_rated,
        "status_distribution": status_distribution,
        "status_pie_chart_data": status_pie_chart_data,
        "timeline": timeline,
        "date_format_values": DateFormatChoices.values,
    }

    return render(request, "app/statistics.html", context)


def _deployment_path(request, path):
    """Ensure an app URL includes the configured reverse-proxy script prefix."""
    script_name = (
        request.META.get("SCRIPT_NAME")
        or getattr(
            settings,
            "FORCE_SCRIPT_NAME",
            "",
        )
        or ""
    )
    script_name = script_name.rstrip("/")
    if script_name and path != script_name and not path.startswith(f"{script_name}/"):
        return f"{script_name}/{path.lstrip('/')}"
    return path


@login_not_required
@require_GET
def webmanifest(request):
    """Return install metadata using this deployment's URL prefix."""

    def manifest_url(name):
        return _deployment_path(request, reverse(name))

    app_root = manifest_url("home")
    manifest = {
        "id": app_root,
        "name": "MyTrackz - Media Tracker",
        "short_name": "MyTrackz",
        "description": (
            "Track your movies, TV shows, anime, manga, games, books, "
            "comics, and board games."
        ),
        "start_url": app_root,
        "scope": app_root,
        "display": "standalone",
        "display_override": ["standalone"],
        "theme_color": "#000000",
        "background_color": "#000000",
        "lang": "en",
        "categories": ["entertainment", "productivity"],
        "prefer_related_applications": False,
        "icons": [
            {
                "src": static("favicon/android-chrome-192x192.png"),
                "sizes": "192x192",
                "type": "image/png",
                "purpose": "any",
            },
            {
                "src": static("favicon/android-chrome-512x512.png"),
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "any",
            },
            {
                "src": static("favicon/android-chrome-192x192-maskable.png"),
                "sizes": "192x192",
                "type": "image/png",
                "purpose": "maskable",
            },
            {
                "src": static("favicon/android-chrome-512x512-maskable.png"),
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "maskable",
            },
        ],
        "screenshots": [
            {
                "src": static("img/screenshots/home-mobile.png"),
                "sizes": "390x844",
                "type": "image/png",
                "label": "MyTrackz home screen",
            },
            {
                "src": static("img/screenshots/home-wide.png"),
                "sizes": "1440x900",
                "type": "image/png",
                "form_factor": "wide",
                "label": "MyTrackz home dashboard",
            },
        ],
        "shortcuts": [
            {
                "name": "Home",
                "short_name": "Home",
                "description": "Open your media library",
                "url": manifest_url("home"),
                "icons": [
                    {
                        "src": static("img/shortcuts/home.svg"),
                        "sizes": "192x192",
                        "type": "image/svg+xml",
                    }
                ],
            },
            {
                "name": "Discover",
                "short_name": "Discover",
                "description": "Find something new to track",
                "url": manifest_url("discover"),
            },
            {
                "name": "Trending",
                "short_name": "Trending",
                "description": "See what is trending",
                "url": manifest_url("trending"),
            },
            {
                "name": "Search",
                "short_name": "Search",
                "description": "Search for media",
                "url": manifest_url("search"),
            },
        ],
    }
    response = JsonResponse(
        manifest,
        content_type="application/manifest+json",
        json_dumps_params={"indent": 2},
    )
    response["Cache-Control"] = "public, max-age=3600"
    return response


@login_not_required
@require_GET
def offline(request):
    """Render the non-personalized fallback used for offline navigation."""
    return render(request, "offline.html")


@login_not_required
@require_GET
def service_worker(request):
    """Serve the service worker file."""
    sw_path = Path(settings.STATICFILES_DIRS[0]) / "js" / "serviceworker.js"
    with sw_path.open() as f:
        response = HttpResponse(f.read(), content_type="application/javascript")
        response["Cache-Control"] = "no-cache"
        response["Service-Worker-Allowed"] = _deployment_path(
            request,
            reverse("home"),
        )
        return response
