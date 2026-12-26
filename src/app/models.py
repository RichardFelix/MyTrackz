import functools
import hashlib
import logging
import uuid
from datetime import date, datetime, time

from django.apps import apps
from django.conf import settings
from django.core.validators import (
    DecimalValidator,
    MaxValueValidator,
    MinValueValidator,
)
from django.db import models
from django.db.models import (
    CheckConstraint,
    Count,
    F,
    Max,
    Prefetch,
    Q,
    UniqueConstraint,
    Window,
)
from django.db.models.functions import RowNumber
from django.templatetags.static import static
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from model_utils import FieldTracker
from model_utils.fields import MonitorField
from simple_history.models import HistoricalRecords
from simple_history.utils import bulk_create_with_history, bulk_update_with_history

import app
import events
import users
from app import providers
from app.mixins import CalendarTriggerMixin

logger = logging.getLogger(__name__)


class Sources(models.TextChoices):
    """Choices for the source of the item."""

    TMDB = "tmdb", "The Movie Database"
    MAL = "mal", "MyAnimeList"
    MANGAUPDATES = "mangaupdates", "MangaUpdates"
    IGDB = "igdb", "Internet Game Database"
    OPENLIBRARY = "openlibrary", "Open Library"
    HARDCOVER = "hardcover", "Hardcover"
    COMICVINE = "comicvine", "Comic Vine"
    BGG = "bgg", "BoardGameGeek"
    REBRICKABLE = "rebrickable", "Rebrickable"
    KICKSDB = "kicksdb", "KicksDB"
    MANUAL = "manual", "Manual"


class MediaTypes(models.TextChoices):
    """Choices for the media type of the item."""

    TV = "tv", "TV Show"
    SEASON = "season", "TV Season"
    EPISODE = "episode", "Episode"
    MOVIE = "movie", "Movie"
    ANIME = "anime", "Anime"
    MANGA = "manga", "Manga"
    GAME = "game", "Game"
    BOOK = "book", "Book"
    COMIC = "comic", "Comic"
    BOARDGAME = "boardgame", "Boardgame"
    LEGO = "lego", "Lego"
    SNEAKER = "sneaker", "Sneaker"


class ImageCacheFormat(models.TextChoices):
    """Choices for the on-disk format of a cached item image."""

    JPEG = "jpg", "JPEG"
    WEBP = "webp", "WebP"


@functools.lru_cache(maxsize=4096)
def _cached_image_relpath(image_url, image_cache_format):
    """Return a cached image's media-relative path.

    Pure function of its arguments, memoized because it's evaluated for every
    media card on every page render.
    """
    digest = hashlib.sha256(image_url.encode()).hexdigest()
    return f"{settings.IMAGE_CACHE_DIR}/{digest[:2]}/{digest}.{image_cache_format}"


class Genre(models.Model):
    """A genre name shared by items, sourced from provider metadata."""

    name = models.CharField(max_length=100, unique=True)

    class Meta:
        """Meta options for the model."""

        ordering = ["name"]

    def __str__(self):
        """Return the genre name."""
        return self.name


class ProviderKey(models.Model):
    """An API key saved from the app, overriding the environment value.

    Read and written through ``app.provider_keys`` only: ``value`` holds the
    encrypted text, never the key itself.
    """

    name = models.CharField(max_length=40, unique=True)
    value = models.TextField()
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        """Meta options for the model."""

        ordering = ["name"]

    def __str__(self):
        """Return the setting name the key stands in for."""
        return self.name


class Item(CalendarTriggerMixin, models.Model):
    """Model to store basic information about media items."""

    # limited by uuid for manual entries
    media_id = models.CharField(max_length=36)
    source = models.CharField(
        max_length=20,
        choices=Sources,
    )
    media_type = models.CharField(
        max_length=10,
        choices=MediaTypes,
        default=MediaTypes.MOVIE.value,
    )
    title = models.TextField()
    image = models.URLField(max_length=2000)
    image_cached = models.BooleanField(default=False)
    # Cached images predating this field are JPEGs; new ones are saved as WebP.
    image_cache_format = models.CharField(
        max_length=4,
        choices=ImageCacheFormat,
        default=ImageCacheFormat.JPEG.value,
    )
    # True when a user set a custom image; metadata sync must not overwrite it.
    image_locked = models.BooleanField(default=False)
    # The image URL the item had before the user's first custom image,
    # restored by "Revert to original"; empty when no custom image is set.
    # Same length as ``image``: it holds a copy of that field's value.
    image_original = models.URLField(max_length=2000, blank=True, default="")
    genres = models.ManyToManyField(Genre, blank=True, related_name="items")
    # Provider release format (e.g. MAL: TV/Movie/OVA, IGDB: Main game/DLC),
    # captured from metadata like genres; empty until first details view/backfill.
    media_format = models.CharField(max_length=30, blank=True, default="")
    season_number = models.PositiveIntegerField(null=True, blank=True)
    episode_number = models.PositiveIntegerField(null=True, blank=True)

    tracker = FieldTracker(fields=["image"])

    class Meta:
        """Meta options for the model."""

        constraints = [
            # Ensures items without season/episode numbers are unique
            UniqueConstraint(
                fields=["media_id", "source", "media_type"],
                condition=Q(season_number__isnull=True, episode_number__isnull=True),
                name="unique_item_without_season_episode",
            ),
            # Ensures seasons are unique within a show
            UniqueConstraint(
                fields=["media_id", "source", "media_type", "season_number"],
                condition=Q(season_number__isnull=False, episode_number__isnull=True),
                name="unique_item_with_season",
            ),
            # Ensures episodes are unique within a season
            UniqueConstraint(
                fields=[
                    "media_id",
                    "source",
                    "media_type",
                    "season_number",
                    "episode_number",
                ],
                condition=Q(season_number__isnull=False, episode_number__isnull=False),
                name="unique_item_with_season_episode",
            ),
            # Enforces that season items must have a season number but no episode number
            CheckConstraint(
                condition=Q(
                    media_type=MediaTypes.SEASON.value,
                    season_number__isnull=False,
                    episode_number__isnull=True,
                )
                | ~Q(media_type=MediaTypes.SEASON.value),
                name="season_number_required_for_season",
            ),
            # Enforces that episode items must have both season and episode numbers
            CheckConstraint(
                condition=Q(
                    media_type=MediaTypes.EPISODE.value,
                    season_number__isnull=False,
                    episode_number__isnull=False,
                )
                | ~Q(media_type=MediaTypes.EPISODE.value),
                name="season_and_episode_required_for_episode",
            ),
            # Prevents season/episode numbers from being set on non-TV media types
            CheckConstraint(
                condition=Q(
                    ~Q(
                        media_type__in=[
                            MediaTypes.SEASON.value,
                            MediaTypes.EPISODE.value,
                        ],
                    ),
                    season_number__isnull=True,
                    episode_number__isnull=True,
                )
                | Q(media_type__in=[MediaTypes.SEASON.value, MediaTypes.EPISODE.value]),
                name="no_season_episode_for_other_types",
            ),
            # Validate source choices
            CheckConstraint(
                condition=Q(source__in=Sources.values),
                name="%(app_label)s_%(class)s_source_valid",
            ),
            # Validate media_type choices
            CheckConstraint(
                condition=Q(media_type__in=MediaTypes.values),
                name="%(app_label)s_%(class)s_media_type_valid",
            ),
        ]
        ordering = ["media_id"]

    def __str__(self):
        """Return the name of the item."""
        name = self.title
        if self.season_number is not None:
            name += f" S{self.season_number}"
            if self.episode_number is not None:
                name += f"E{self.episode_number}"
        return name

    @tracker
    def save(self, *args, **kwargs):
        """Save the item and queue a local image-cache refresh when the URL changes."""
        image_changed = self.tracker.has_changed("image")
        if image_changed:
            self.image_cached = False
            # a caller's update_fields=["image"] must not silently skip the flag
            if (update_fields := kwargs.get("update_fields")) is not None:
                kwargs["update_fields"] = {"image_cached", *update_fields}

        super().save(*args, **kwargs)

        if image_changed and self.image and self.image != settings.IMG_NONE:
            from app.tasks import cache_item_image  # noqa: PLC0415 avoid import cycle

            cache_item_image.delay(self.id, self.image)

    @property
    def home_order_key(self):
        """Identify this title in the home screen's saved Custom order.

        A season's item carries its show's ``media_id``, so the key stays the
        same when the home row moves on to the next season.
        """
        return f"{self.source}:{self.media_id}"

    @property
    def cached_image_url(self):
        """Return the cached image URL, or the original/fallback URL."""
        if self.image_cached:
            relpath = _cached_image_relpath(self.image, self.image_cache_format)
            return f"{settings.MEDIA_URL}{relpath}"
        if not self.image or self.image == settings.IMG_NONE:
            return static("img/no-image.svg")
        return self.image

    @classmethod
    def generate_manual_id(cls):
        """Generate a new ID for manual items.

        Uses a UUID to ensure uniqueness.
        """
        return str(uuid.uuid4())

    def set_genres_from_metadata(self, metadata):
        """Sync this item's genres from a provider metadata dict.

        Metadata without genres is a no-op, so a flaky provider response
        can't wipe genres that were stored before.
        """
        names = metadata.get("genres") or []
        if not names:
            return
        current = set(self.genres.values_list("name", flat=True))
        if current == set(names):
            return
        self.genres.set(
            [Genre.objects.get_or_create(name=name)[0] for name in names],
        )

    def set_format_from_metadata(self, metadata):
        """Sync this item's release format from a provider metadata dict.

        Anime-only: the format only drives anime UI (movie checkmark,
        list-page format filter), which only ever distinguishes Movie vs TV -
        MAL's finer categories (OVA, Special, Music, Unknown...) collapse to
        TV, same as the details page's separate "TV"/"ONA" merge. Metadata
        without a format is a no-op, so a flaky provider response can't wipe
        a format that was stored before.
        """
        if self.media_type != MediaTypes.ANIME.value:
            return
        raw_format = metadata.get("details", {}).get("format") or ""
        if not raw_format:
            return
        media_format = "Movie" if raw_format == "Movie" else "TV"
        if media_format == self.media_format:
            return
        self.media_format = media_format
        self.save(update_fields=["media_format"])

    def fetch_releases(self, delay):
        """Fetch releases for the item."""
        if self._disable_calendar_triggers or self.media_type == MediaTypes.SNEAKER:
            return

        if self.media_type == MediaTypes.SEASON.value:
            # Get or create the TV item for this season
            try:
                tv_item = Item.objects.get(
                    media_id=self.media_id,
                    source=self.source,
                    media_type=MediaTypes.TV.value,
                )
            except Item.DoesNotExist:
                # Get metadata for the TV show
                tv_metadata = providers.services.get_media_metadata(
                    MediaTypes.TV.value,
                    self.media_id,
                    self.source,
                )
                tv_item = Item.objects.create(
                    media_id=self.media_id,
                    source=self.source,
                    media_type=MediaTypes.TV.value,
                    title=tv_metadata["title"],
                    image=tv_metadata["image"],
                )
                logger.info("Created TV item %s for season %s", tv_item, self)

            # Process the TV item instead of the season
            items_to_process = [tv_item]
        else:
            items_to_process = [self]

        if delay:
            events.tasks.reload_calendar.delay(items_to_process=items_to_process)
        else:
            events.tasks.reload_calendar(items_to_process=items_to_process)


class MediaManager(models.Manager):
    """Custom manager for media models."""

    def get_historical_models(self):
        """Return list of historical model names."""
        return [f"historical{media_type}" for media_type in MediaTypes.values]

    def get_media_list(
        self,
        user,
        media_type,
        status_filter,
        sort_filter,
        search=None,
        genre_filter=None,
        format_filter=None,
        launcher_filter=None,
    ):
        """Get media list based on filters, sorting and search."""
        model = apps.get_model(app_label="app", model_name=media_type)
        queryset = model.objects.filter(user=user.id)

        if status_filter != users.models.MediaStatusChoices.ALL:
            queryset = queryset.filter(status=status_filter)

        if search:
            queryset = queryset.filter(item__title__icontains=search)

        if genre_filter:
            queryset = queryset.filter(item__genres__name=genre_filter)

        if format_filter:
            queryset = queryset.filter(item__media_format=format_filter)

        if launcher_filter and media_type == MediaTypes.GAME.value:
            queryset = queryset.filter(launcher=launcher_filter)

        queryset = queryset.annotate(
            repeats=Window(
                expression=Count("id"),
                partition_by=[F("item")],
            ),
            row_number=Window(
                expression=RowNumber(),
                partition_by=[F("item")],
                order_by=F("created_at").desc(),
            ),
        ).filter(row_number=1)

        queryset = queryset.select_related("item")
        queryset = self._apply_prefetch_related(queryset, media_type)

        if sort_filter:
            return self._sort_media_list(queryset, sort_filter, media_type)
        return queryset

    def _apply_prefetch_related(self, queryset, media_type):
        """Apply appropriate prefetch_related based on media type."""
        base_queryset = queryset.prefetch_related(
            Prefetch(
                "item__event_set",
                queryset=events.models.Event.objects.all(),
                to_attr="prefetched_events",
            ),
        )

        # Apply media-specific prefetches
        if media_type == MediaTypes.TV.value:
            return base_queryset.prefetch_related(
                Prefetch(
                    "seasons",
                    queryset=Season.objects.select_related("item"),
                ),
                Prefetch(
                    "seasons__episodes",
                    queryset=Episode.objects.select_related("item"),
                ),
            )

        if media_type == MediaTypes.SEASON.value:
            return base_queryset.prefetch_related(
                Prefetch(
                    "episodes",
                    queryset=Episode.objects.select_related("item"),
                ),
            )

        return base_queryset

    def _sort_media_list(self, queryset, sort_filter, media_type=None):
        """Sort media list using SQL sorting with annotations for calculated fields."""
        if media_type == MediaTypes.TV.value:
            return self._sort_tv_media_list(queryset, sort_filter)
        if media_type == MediaTypes.SEASON.value:
            return self._sort_season_media_list(queryset, sort_filter)

        return self._sort_generic_media_list(queryset, sort_filter)

    def _sort_tv_media_list(self, queryset, sort_filter):
        """Sort TV media list based on the sort criteria."""
        if sort_filter == "start_date":
            # Annotate with the minimum start_date from related seasons/episodes
            queryset = queryset.annotate(
                calculated_start_date=models.Min(
                    "seasons__episodes__end_date",
                    filter=models.Q(seasons__item__season_number__gt=0),
                ),
            )
            return queryset.order_by(
                models.F("calculated_start_date").asc(nulls_last=True),
                models.functions.Lower("item__title"),
            )

        if sort_filter == "end_date":
            # Annotate with the maximum end_date from related seasons/episodes
            queryset = queryset.annotate(
                calculated_end_date=models.Max(
                    "seasons__episodes__end_date",
                    filter=models.Q(seasons__item__season_number__gt=0),
                ),
            )
            return queryset.order_by(
                models.F("calculated_end_date").desc(nulls_last=True),
                models.functions.Lower("item__title"),
            )

        if sort_filter == "progress":
            # Annotate with the sum of episodes watched (excluding season 0)
            queryset = queryset.annotate(
                # Count episodes in regular seasons (season_number > 0)
                calculated_progress=models.Count(
                    "seasons__episodes",
                    filter=models.Q(seasons__item__season_number__gt=0),
                ),
            )
            return queryset.order_by(
                "-calculated_progress",
                models.functions.Lower("item__title"),
            )

        # Default to generic sorting
        return self._sort_generic_media_list(queryset, sort_filter)

    def _sort_season_media_list(self, queryset, sort_filter):
        """Sort Season media list based on the sort criteria."""
        if sort_filter == "start_date":
            # Annotate with the minimum end_date from related episodes
            queryset = queryset.annotate(
                calculated_start_date=models.Min("episodes__end_date"),
            )
            return queryset.order_by(
                models.F("calculated_start_date").asc(nulls_last=True),
                models.functions.Lower("item__title"),
            )

        if sort_filter == "end_date":
            # Annotate with the maximum end_date from related episodes
            queryset = queryset.annotate(
                calculated_end_date=models.Max("episodes__end_date"),
            )
            return queryset.order_by(
                models.F("calculated_end_date").desc(nulls_last=True),
                models.functions.Lower("item__title"),
            )

        if sort_filter == "progress":
            # Annotate with the maximum episode number
            queryset = queryset.annotate(
                calculated_progress=models.Max("episodes__item__episode_number"),
            )
            return queryset.order_by(
                "-calculated_progress",
                models.functions.Lower("item__title"),
            )

        # Default to generic sorting
        return self._sort_generic_media_list(queryset, sort_filter)

    def _sort_generic_media_list(self, queryset, sort_filter):
        """Apply generic sorting logic for all media types."""
        # Handle sorting by date fields with special null handling
        if sort_filter in ("start_date", "end_date"):
            # For start_date, sort ascending (earliest first)
            if sort_filter == "start_date":
                return queryset.order_by(
                    models.F(sort_filter).asc(nulls_last=True),
                    models.functions.Lower("item__title"),
                )
            # For other date fields, sort descending (latest first)
            return queryset.order_by(
                models.F(sort_filter).desc(nulls_last=True),
                models.functions.Lower("item__title"),
            )

        # Handle sorting by Item fields
        item_fields = [f.name for f in Item._meta.fields]
        if sort_filter in item_fields:
            if sort_filter == "title":
                # Case-insensitive title sorting
                return queryset.order_by(models.functions.Lower("item__title"))
            # Default sorting for other Item fields
            return queryset.order_by(
                f"-item__{sort_filter}",
                models.functions.Lower("item__title"),
            )

        # Default sorting by media field
        return queryset.order_by(
            models.F(sort_filter).desc(nulls_last=True),
            models.functions.Lower("item__title"),
        )

    def get_home_status(
        self,
        user,
        status,
        sort_by,
        items_limit,
        specific_media_type=None,
        next_air_datetimes=None,
        *,
        include_hidden=False,
    ):
        """Get a home media list for a specific status grouped by media type.

        Pass a list as ``next_air_datetimes`` to have it filled with the
        release times of in-progress media the aired-only filter hid, so the
        home page can schedule its refresh without querying everything twice.
        ``include_hidden`` skips the aired-only filter, so the Custom-order
        editor can place every title, not just the ones on screen today.
        """
        list_by_type = {}
        media_types = self._get_media_types_to_process(user, specific_media_type)

        for media_type in media_types:
            # Get base media list for the requested status
            media_list = self.get_media_list(
                user=user,
                media_type=media_type,
                status_filter=status,
                sort_filter=None,
            )

            if media_type == MediaTypes.SEASON.value:
                media_list = self._filter_home_to_earliest_seasons(media_list, user)

            if not media_list:
                continue

            # Annotate with max_progress and next_event
            self.annotate_max_progress(media_list, media_type)
            self._annotate_next_event(media_list)

            if (
                user.home_aired_only
                and status == Status.IN_PROGRESS.value
                and not include_hidden
            ):
                visible_media = self._filter_home_to_aired(media_list, media_type)
                if next_air_datetimes is not None:
                    next_air_datetimes.extend(
                        self._hidden_air_datetimes(media_list, visible_media),
                    )
                media_list = visible_media

            if not media_list:
                continue

            # Sort the media list
            custom_order = (
                user.get_home_custom_order(status, media_type)
                if sort_by == users.models.HomeSortChoices.CUSTOM
                else None
            )
            sorted_list = self._sort_home_media(media_list, sort_by, custom_order)

            # Apply pagination
            total_count = len(sorted_list)
            if specific_media_type:
                paginated_list = sorted_list[items_limit:]
            elif items_limit is None:
                paginated_list = sorted_list
            else:
                paginated_list = sorted_list[:items_limit]

            list_by_type[media_type] = {
                "items": paginated_list,
                "total": total_count,
            }

        return list_by_type

    def get_next_home_air_datetime(self, user):
        """Return the next release that can reveal aired-only home media."""
        next_air_datetimes = []
        episodic_types = (MediaTypes.SEASON.value, MediaTypes.ANIME.value)
        enabled_types = self._get_media_types_to_process(user, None)

        for media_type in episodic_types:
            if media_type not in enabled_types:
                continue

            media_list = list(
                self.get_media_list(
                    user=user,
                    media_type=media_type,
                    status_filter=Status.IN_PROGRESS.value,
                    sort_filter=None,
                ),
            )
            if media_type == MediaTypes.SEASON.value:
                media_list = self._filter_home_to_earliest_seasons(media_list, user)

            self.annotate_max_progress(media_list, media_type)
            self._annotate_next_event(media_list)
            next_air_datetimes.extend(
                self._hidden_air_datetimes(
                    media_list,
                    self._filter_home_to_aired(media_list, media_type),
                ),
            )

        return min(next_air_datetimes, default=None)

    def _hidden_air_datetimes(self, media_list, visible_media):
        """Return when each media the aired-only filter hid next releases."""
        visible_ids = {media.id for media in visible_media}
        return [
            media.next_event.datetime
            for media in media_list
            if media.id not in visible_ids
            and media.next_event is not None
            and media.next_event.content_number is not None
            and not media.next_event.is_max_datetime
        ]

    def _filter_home_to_earliest_seasons(self, media_list, user):
        """Show only the earliest active regular season for each TV show."""
        active_seasons = (
            Season.objects.filter(
                user=user,
                status__in=(Status.IN_PROGRESS.value, Status.PLANNING.value),
                item__season_number__gt=0,
            )
            .order_by("related_tv_id", "item__season_number")
            .values_list("related_tv_id", "item__season_number")
        )
        earliest_by_tv = {}
        for related_tv_id, season_number in active_seasons:
            earliest_by_tv.setdefault(related_tv_id, season_number)

        return [
            media
            for media in media_list
            if media.item.season_number == earliest_by_tv.get(media.related_tv_id)
        ]

    def _filter_home_to_aired(self, media_list, media_type):
        """Hide episodic media when the user is caught up to a future release."""
        if media_type not in (MediaTypes.SEASON.value, MediaTypes.ANIME.value):
            return media_list

        return [
            media
            for media in media_list
            if media.item.media_format == "Movie"
            or (
                media.max_progress is None
                and (
                    media.next_event is None or media.next_event.content_number is None
                )
            )
            or (media.max_progress is not None and media.progress < media.max_progress)
        ]

    def _get_media_types_to_process(self, user, specific_media_type):
        """Determine which media types to process based on user settings."""
        if specific_media_type:
            return [specific_media_type]

        # Get active types excluding TV, in the user's chosen home order
        active = [
            media_type
            for media_type in user.get_active_media_types()
            if media_type != MediaTypes.TV.value
        ]
        return user.order_media_types_for_home(active)

    def _annotate_next_event(self, media_list):
        """Annotate next_event for media items."""
        current_time = timezone.now()

        for media in media_list:
            # Get future events sorted by datetime
            future_events = sorted(
                [
                    event
                    for event in getattr(media.item, "prefetched_events", [])
                    if event.datetime > current_time
                ],
                key=lambda e: e.datetime,
            )

            media.next_event = future_events[0] if future_events else None

    def _sort_home_media(self, media_list, sort_by, custom_order=None):
        """Sort home media based on the selected sort criteria.

        For the Custom sort, ``custom_order`` lists the saved
        ``Item.home_order_key`` values. Titles not in it yet (just started,
        or never arranged) come first, most recent first, so a new title
        is never buried behind the "Load all" button.
        """
        custom_index = {key: index for index, key in enumerate(custom_order or [])}
        # Define primary sort functions based on sort_by
        primary_sort_functions = {
            users.models.HomeSortChoices.UPCOMING: lambda x: (
                x.next_event is None,
                x.next_event.datetime if x.next_event else None,
            ),
            users.models.HomeSortChoices.RECENT: lambda x: (
                -timezone.datetime.timestamp(
                    x.progressed_at if x.progressed_at is not None else x.created_at,
                )
            ),
            users.models.HomeSortChoices.COMPLETION: lambda x: (
                x.max_progress is None,
                -(
                    x.progress / x.max_progress * 100
                    if x.max_progress and x.max_progress > 0
                    else 0
                ),
            ),
            users.models.HomeSortChoices.EPISODES_LEFT: lambda x: (
                x.max_progress is None,
                (x.max_progress - x.progress if x.max_progress else 0),
            ),
            users.models.HomeSortChoices.TITLE: lambda x: x.item.title.lower(),
            users.models.HomeSortChoices.CUSTOM: lambda x: (
                x.item.home_order_key in custom_index,
                custom_index.get(x.item.home_order_key, 0),
            ),
        }

        primary_sort_function = primary_sort_functions[sort_by]

        return sorted(
            media_list,
            key=lambda x: (
                primary_sort_function(x),
                -timezone.datetime.timestamp(
                    x.progressed_at if x.progressed_at is not None else x.created_at,
                ),
                x.item.title.lower(),
            ),
        )

    def annotate_max_progress(self, media_list, media_type):
        """Annotate max_progress for all media items."""
        current_datetime = timezone.now()

        if media_type == MediaTypes.MOVIE.value:
            for media in media_list:
                media.max_progress = 1
            return

        if media_type == MediaTypes.TV.value:
            self._annotate_tv_released_episodes(media_list, current_datetime)
            return

        # For other media types, calculate max_progress from events
        # Create a dictionary mapping item_id to content numbers
        progress_numbers_dict = {}

        item_ids = [media.item.id for media in media_list]

        # Fetch all relevant events in a single query
        events_data = events.models.Event.objects.filter(
            item_id__in=item_ids,
            datetime__lte=current_datetime,
        ).values("item_id", "content_number")

        # Process events to find max content number per item
        for event in events_data:
            item_id = event["item_id"]
            content_number = event["content_number"]
            if content_number is not None:
                progress_numbers_dict.setdefault(item_id, []).append(content_number)

        for media in media_list:
            progress_numbers = progress_numbers_dict.get(media.item.id, [])
            if media_type == MediaTypes.SEASON.value:
                media.max_progress = providers.tmdb.get_season_max_progress(
                    [
                        {"episode_number": episode_number}
                        for episode_number in progress_numbers
                    ],
                )
                if not media.max_progress:
                    media.max_progress = None
            else:
                media.max_progress = max(progress_numbers, default=None)

    def _annotate_tv_released_episodes(self, tv_list, current_datetime):
        """Annotate TV shows with the number of released episodes."""
        # Prefetch all relevant events in one query
        released_events = events.models.Event.objects.filter(
            item__media_id__in=[tv.item.media_id for tv in tv_list],
            item__source=tv_list[0].item.source if tv_list else None,
            item__media_type=MediaTypes.SEASON.value,
            item__season_number__gt=0,
            datetime__lte=current_datetime,
            content_number__isnull=False,
        ).select_related("item")

        # Create a dictionary to store max episode numbers per season per show
        released_episodes = {}

        for event in released_events:
            media_id = event.item.media_id
            season_number = event.item.season_number
            episode_number = event.content_number

            if media_id not in released_episodes:
                released_episodes[media_id] = {}

            if (
                season_number not in released_episodes[media_id]
                or episode_number > released_episodes[media_id][season_number]
            ):
                released_episodes[media_id][season_number] = episode_number

        # Calculate total released episodes per TV show
        for tv in tv_list:
            tv_episodes = released_episodes.get(tv.item.media_id, {})
            tv.max_progress = sum(tv_episodes.values()) if tv_episodes else 0

    def fetch_media_for_items(self, media_types, item_ids, user, status_filter=None):
        """Fetch media objects for given items, optionally filtering by status.

        Args:
            media_types: Iterable of media type strings to query
            item_ids: QuerySet or list of item IDs to fetch media for
            user: User to filter media by
            status_filter: Optional status value to filter by

        Returns:
            dict mapping item_id to media object
        """
        media_by_item_id = {}

        for media_type in media_types:
            model = apps.get_model("app", media_type)

            if media_type == MediaTypes.EPISODE.value:
                filter_kwargs = {
                    "item__in": item_ids,
                    "related_season__user": user,
                }
                if status_filter:
                    filter_kwargs["related_season__status"] = status_filter
            else:
                filter_kwargs = {
                    "item__in": item_ids,
                    "user": user,
                }
                if status_filter:
                    filter_kwargs["status"] = status_filter

            queryset = model.objects.filter(**filter_kwargs).select_related("item")
            queryset = self._apply_prefetch_related(queryset, media_type)
            self.annotate_max_progress(queryset, media_type)

            for entry in queryset:
                media_by_item_id.setdefault(entry.item_id, entry)

        return media_by_item_id

    def get_media(
        self,
        user,
        media_type,
        instance_id,
    ):
        """Get user media object given the media type and item."""
        model = apps.get_model(app_label="app", model_name=media_type)
        params = self._get_media_params(
            user,
            media_type,
            instance_id,
        )

        return model.objects.get(**params)

    def get_media_prefetch(
        self,
        user,
        media_type,
        instance_id,
    ):
        """Get user media object with prefetch_related applied."""
        model = apps.get_model(app_label="app", model_name=media_type)
        params = self._get_media_params(
            user,
            media_type,
            instance_id,
        )

        queryset = model.objects.filter(**params)

        queryset = self._apply_prefetch_related(queryset, media_type)

        # get() re-queries and returns a fresh instance, so annotate that one
        # rather than the queryset's cached instances
        media = queryset.get()
        self.annotate_max_progress([media], media_type)

        return media

    def _get_media_params(
        self,
        user,
        media_type,
        instance_id,
    ):
        """Get the common filter parameters for media queries."""
        params = {"id": instance_id}

        if media_type == MediaTypes.EPISODE.value:
            params["related_season__user"] = user
        else:
            params["user"] = user

        return params

    def filter_media(
        self,
        user,
        media_id,
        media_type,
        source,
        season_number=None,
        episode_number=None,
    ):
        """Filter media objects based on parameters."""
        model = apps.get_model(app_label="app", model_name=media_type)
        params = self._filter_media_params(
            media_type,
            media_id,
            source,
            user,
            season_number,
            episode_number,
        )

        return model.objects.filter(**params)

    def filter_media_prefetch(
        self,
        user,
        media_id,
        media_type,
        source,
        season_number=None,
        episode_number=None,
    ):
        """Filter user media object with prefetch_related applied."""
        queryset = self.filter_media(
            user,
            media_id,
            media_type,
            source,
            season_number,
            episode_number,
        ).select_related("item")
        queryset = self._apply_prefetch_related(queryset, media_type)
        self.annotate_max_progress(queryset, media_type)

        return queryset

    def _filter_media_params(
        self,
        media_type,
        media_id,
        source,
        user,
        season_number=None,
        episode_number=None,
    ):
        """Get the common filter parameters for media queries."""
        params = {
            "item__media_type": media_type,
            "item__source": source,
            "item__media_id": media_id,
        }

        if media_type == MediaTypes.SEASON.value:
            params["item__season_number"] = season_number
            params["user"] = user
        elif media_type == MediaTypes.EPISODE.value:
            params["item__season_number"] = season_number
            params["item__episode_number"] = episode_number
            params["related_season__user"] = user
        else:
            params["user"] = user

        return params


class Status(models.TextChoices):
    """Choices for item status."""

    COMPLETED = "Completed", "Completed"
    IN_PROGRESS = "In progress", "In Progress"
    PLANNING = "Planning", "Backlog"
    PAUSED = "Paused", "Paused"
    DROPPED = "Dropped", "Dropped"


class GameLaunchers(models.TextChoices):
    """Supported launchers for tracked games."""

    STEAM = "Steam", "Steam"
    GOG = "GOG", "GOG"
    EPIC = "Epic", "Epic"
    EA = "EA", "EA"
    UBISOFT = "Ubisoft", "Ubisoft"
    BLIZZARD = "Blizzard", "Blizzard"
    XBOX = "Xbox", "Xbox"
    NINTENDO = "Nintendo", "Nintendo"
    PLAYSTATION = "Playstation", "Playstation"
    EMULATION = "Emulation", "Emulation"
    ROCKSTAR = "Rockstar", "Rockstar"
    AMAZON = "Amazon", "Amazon"
    OTHER = "Other", "Other"


class GameOwnership(models.TextChoices):
    """Whether the user owns a tracked game."""

    OWNED = "Owned", "Owned"
    NOT_OWNED = "Not owned", "Not owned"


def get_status_label(status, user=None):
    """Return a status label using the viewer's preferred planning term."""
    if status == Status.PLANNING.value:
        return (
            "Backlog"
            if getattr(user, "planning_term", "wishlist") == "backlog"
            else "Wishlist"
        )
    return Status(status).label


def get_status_choices(user=None, *, include_all=False):
    """Return status choices using the viewer's preferred planning term."""
    choices = [
        (status.value, get_status_label(status.value, user)) for status in Status
    ]
    if include_all:
        return [("All", "All"), *choices]
    return choices


class UserMessageLevel(models.TextChoices):
    """Choices for persistent user messages."""

    SUCCESS = "success", "Success"
    WARNING = "warning", "Warning"
    ERROR = "error", "Error"
    INFO = "info", "Info"


class UserMessage(models.Model):
    """Saved user notification listed on the Alerts page.

    ``shown_at`` is when the user read it there; unread ones feed the badges.
    """

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    level = models.CharField(
        max_length=20,
        choices=UserMessageLevel,
        default=UserMessageLevel.INFO,
    )
    message = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)
    shown_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        """Meta options for the model."""

        ordering = ["created_at"]
        indexes = [
            models.Index(
                fields=["user", "shown_at"],
                name="app_umsg_user_shown_idx",
            ),
        ]

    def __str__(self):
        """Return the message text."""
        return self.message

    @property
    def tags(self):
        """Return a Django-messages-compatible level tag."""
        return self.level


class Media(models.Model):
    """Abstract model for all media types."""

    history = HistoricalRecords(
        cascade_delete_history=True,
        inherit=True,
        excluded_fields=[
            "item",
            "progressed_at",
            "user",
            "related_tv",
            "created_at",
        ],
    )

    created_at = models.DateTimeField(auto_now_add=True)
    item = models.ForeignKey(Item, on_delete=models.CASCADE)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    score = models.DecimalField(
        null=True,
        blank=True,
        max_digits=3,
        decimal_places=1,
        validators=[
            DecimalValidator(3, 1),
            MinValueValidator(0),
            MaxValueValidator(10),
        ],
    )
    progress = models.PositiveIntegerField(default=0)
    progressed_at = MonitorField(monitor="progress")
    status = models.CharField(
        max_length=20,
        choices=Status,
        default=Status.COMPLETED.value,
    )
    start_date = models.DateTimeField(null=True, blank=True)
    end_date = models.DateTimeField(null=True, blank=True)
    notes = models.TextField(blank=True, default="")

    class Meta:
        """Meta options for the model."""

        abstract = True
        ordering = ["user", "item", "-created_at"]

    def __str__(self):
        """Return the title of the media."""
        return self.item.__str__()

    def save(self, *args, **kwargs):
        """Save the media instance."""
        if self.tracker.has_changed("progress"):
            self.process_progress()

        if self.tracker.has_changed("status"):
            self.process_status()

        super().save(*args, **kwargs)

    def create_user_message(self, message, level):
        """Create a persistent user notification."""
        message_context = str(self)
        if message_context and not message.startswith(message_context):
            message = f"{message_context} {message}"

        logger.info("Creating user message for %s: %s", self.user, message)

        UserMessage.objects.create(
            user=self.user,
            level=level,
            message=message,
        )

    def process_progress(self):
        """Update fields depending on the progress of the media."""
        if self.progress < 0:
            self.progress = 0
        elif self.status == Status.IN_PROGRESS.value:
            max_progress = providers.services.get_media_metadata(
                self.item.media_type,
                self.item.media_id,
                self.item.source,
            )["max_progress"]

            if max_progress:
                self.progress = min(self.progress, max_progress)

                if self.progress == max_progress:
                    self.status = Status.COMPLETED.value

                    now = timezone.now().replace(second=0, microsecond=0)
                    self.end_date = now

    def process_status(self):
        """Update fields depending on the status of the media."""
        if self.status == Status.COMPLETED.value:
            max_progress = providers.services.get_media_metadata(
                self.item.media_type,
                self.item.media_id,
                self.item.source,
            )["max_progress"]

            if max_progress:
                self.progress = max_progress

        self.item.fetch_releases(delay=True)

    @property
    def formatted_score(self):
        """Return as int if score is 10.0 or 0.0, otherwise show decimal."""
        if self.score is not None:
            max_score = 10
            min_score = 0
            if self.score in (max_score, min_score):
                return int(self.score)
            return self.score
        return None

    @property
    def formatted_progress(self):
        """Return the progress of the media in a formatted string."""
        return str(self.progress)

    def increase_progress(self):
        """Increase the progress of the media by one."""
        self.progress += 1
        self.save()
        logger.info("Incresed progress of %s to %s", self, self.progress)

    def decrease_progress(self):
        """Decrease the progress of the media by one."""
        self.progress -= 1
        self.save()
        logger.info("Decreased progress of %s to %s", self, self.progress)


class BasicMedia(Media):
    """Model for basic media types."""

    objects = MediaManager()


class TV(Media):
    """Model for TV shows."""

    tracker = FieldTracker()

    class Meta:
        """Meta options for the model."""

        ordering = ["user", "item"]
        constraints = [
            models.UniqueConstraint(
                fields=["user", "item"],
                name="%(app_label)s_%(class)s_unique_item_user",
            ),
        ]

    @tracker  # postpone field reset until after the save
    def save(self, *args, **kwargs):
        """Save the media instance."""
        super(Media, self).save(*args, **kwargs)

        if self.tracker.has_changed("status"):
            if self.status == Status.COMPLETED.value:
                self._completed()

            elif self.status == Status.DROPPED.value:
                self._mark_in_progress_seasons_as_dropped()

            elif (
                self.status == Status.IN_PROGRESS.value
                and not self.seasons.filter(status=Status.IN_PROGRESS.value).exists()
            ):
                self._start_next_available_season()

            self.item.fetch_releases(delay=True)

    @property
    def progress(self):
        """Return the total episodes watched for the TV show."""
        return sum(
            season.progress
            for season in self.seasons.all()
            if season.item.season_number != 0
        )

    @property
    def last_watched(self):
        """Return the latest watched episode in SxxExx format."""
        watched_episodes = [
            {
                "season": season.item.season_number,
                "episode": episode.item.episode_number,
                "end_date": episode.end_date,
            }
            for season in self.seasons.all()
            if hasattr(season, "episodes") and season.item.season_number != 0
            for episode in season.episodes.all()
            if episode.end_date is not None
        ]

        if not watched_episodes:
            return ""

        latest_episode = max(
            watched_episodes,
            key=lambda x: (x["end_date"], x["season"], x["episode"]),
        )

        return f"S{latest_episode['season']:02d}E{latest_episode['episode']:02d}"

    @property
    def progressed_at(self):
        """Return the date when the last episode was watched."""
        dates = [
            season.progressed_at
            for season in self.seasons.all()
            if season.progressed_at and season.item.season_number != 0
        ]
        return max(dates) if dates else None

    @property
    def start_date(self):
        """Return the date of the first episode watched."""
        dates = [
            season.start_date
            for season in self.seasons.all()
            if season.start_date and season.item.season_number != 0
        ]
        return min(dates) if dates else None

    @property
    def end_date(self):
        """Return the date of the last episode watched."""
        dates = [
            season.end_date
            for season in self.seasons.all()
            if season.end_date and season.item.season_number != 0
        ]
        return max(dates) if dates else None

    def _completed(self):
        """Create remaining seasons and episodes for a TV show."""
        tv_metadata = providers.services.get_media_metadata(
            self.item.media_type,
            self.item.media_id,
            self.item.source,
        )
        max_progress = tv_metadata["max_progress"]

        if not max_progress:
            return

        seasons_to_create = []
        seasons_to_update = []
        episodes_to_create = []
        current_date = timezone.localdate()
        tv_completed = True

        season_numbers = [
            season["season_number"]
            for season in tv_metadata["related"]["seasons"]
            if season["season_number"] != 0
        ]
        tv_with_seasons_metadata = providers.services.get_media_metadata(
            "tv_with_seasons",
            self.item.media_id,
            self.item.source,
            season_numbers,
        )
        for season_number in season_numbers:
            season_metadata = tv_with_seasons_metadata[f"season/{season_number}"]

            item, _ = Item.objects.get_or_create(
                media_id=self.item.media_id,
                source=self.item.source,
                media_type=MediaTypes.SEASON.value,
                season_number=season_number,
                defaults={
                    "title": self.item.title,
                    "image": season_metadata["image"],
                },
            )
            try:
                season_instance = Season.objects.get(
                    item=item,
                    user=self.user,
                )
                target_status = season_instance.get_completion_status(
                    season_metadata,
                    unreleased_only_status=Status.PLANNING.value,
                    current_date=current_date,
                )

                if season_instance.status != target_status:
                    season_instance.status = target_status
                    seasons_to_update.append(season_instance)

            except Season.DoesNotExist:
                season_instance = Season(
                    item=item,
                    score=None,
                    notes="",
                    related_tv=self,
                    user=self.user,
                )
                target_status = season_instance.get_completion_status(
                    season_metadata,
                    unreleased_only_status=Status.PLANNING.value,
                    current_date=current_date,
                )
                season_instance.status = target_status
                seasons_to_create.append(
                    season_instance,
                )

            if target_status != Status.COMPLETED.value:
                tv_completed = False

        bulk_create_with_history(seasons_to_create, Season)
        bulk_update_with_history(seasons_to_update, Season, ["status"])

        for season_instance in seasons_to_create + seasons_to_update:
            season_metadata = tv_with_seasons_metadata[
                f"season/{season_instance.item.season_number}"
            ]
            episodes_to_create.extend(
                season_instance.get_remaining_eps(
                    season_metadata,
                    current_date=current_date,
                ),
            )
        bulk_create_with_history(episodes_to_create, Episode)

        if episodes_to_create:
            created_episodes_count = len(episodes_to_create)
            episode_label = "episode" if created_episodes_count == 1 else "episodes"
            self.create_user_message(
                f"had {created_episodes_count} released {episode_label} marked "
                "as watched automatically.",
                level=UserMessageLevel.INFO,
            )

        if not tv_completed:
            self.status = Status.IN_PROGRESS.value
            bulk_update_with_history(
                [self],
                TV,
                fields=["status"],
            )
            self.create_user_message(
                "was left in progress because unreleased episodes or seasons remain.",
                level=UserMessageLevel.WARNING,
            )

    def _mark_in_progress_seasons_as_dropped(self):
        """Mark all in-progress seasons as dropped."""
        in_progress_seasons = list(
            self.seasons.filter(status=Status.IN_PROGRESS.value),
        )

        for season in in_progress_seasons:
            season.status = Status.DROPPED.value

        if in_progress_seasons:
            bulk_update_with_history(
                in_progress_seasons,
                Season,
                fields=["status"],
            )

    def _start_next_available_season(
        self,
        min_season_number=0,
    ):
        """Find the next available season to watch and set it to in-progress."""
        min_season_number = int(min_season_number or 0)
        current_date = timezone.localdate()
        existing_seasons = {
            season.item.season_number: season
            for season in self.seasons.filter(
                item__season_number__gt=min_season_number,
            ).order_by("item__season_number")
        }
        tv_metadata = providers.services.get_media_metadata(
            self.item.media_type,
            self.item.media_id,
            self.item.source,
        )
        related_seasons = tv_metadata.get("related", {}).get("seasons", [])

        season_started = False
        started_season_number = None

        for season_data in related_seasons:
            season_number = season_data["season_number"]
            if season_number <= min_season_number:
                continue

            next_unwatched_season = existing_seasons.get(season_number)
            if (
                next_unwatched_season
                and next_unwatched_season.status == Status.COMPLETED.value
            ):
                continue

            if not app.helpers.is_released_date(
                season_data.get("first_air_date"),
                current_date,
            ):
                continue

            if next_unwatched_season is None:
                item, _ = Item.objects.get_or_create(
                    media_id=self.item.media_id,
                    source=self.item.source,
                    media_type=MediaTypes.SEASON.value,
                    season_number=season_number,
                    defaults={
                        "title": self.item.title,
                        "image": season_data["image"],
                    },
                )

                next_unwatched_season = Season(
                    item=item,
                    user=self.user,
                    related_tv=self,
                    status=Status.IN_PROGRESS.value,
                )
                bulk_create_with_history([next_unwatched_season], Season)
                season_started = True
                started_season_number = season_number
                break

            if next_unwatched_season.status != Status.IN_PROGRESS.value:
                next_unwatched_season.status = Status.IN_PROGRESS.value
                bulk_update_with_history(
                    [next_unwatched_season],
                    Season,
                    fields=["status"],
                )
                season_started = True
                started_season_number = season_number
            else:
                season_started = True
            break

        if season_started and self.status != Status.IN_PROGRESS.value:
            self.status = Status.IN_PROGRESS.value
            bulk_update_with_history(
                [self],
                TV,
                fields=["status"],
            )

        if started_season_number is not None:
            self.create_user_message(
                f"Season {started_season_number} was marked as in progress "
                "automatically.",
                level=UserMessageLevel.INFO,
            )

        return season_started

    def _handle_completed_season(
        self,
        completed_season_number,
    ):
        """Start the next season, or complete the TV show if no seasons remain."""
        if self._start_next_available_season(
            completed_season_number,
        ):
            return

        incomplete_seasons_exist = (
            self.seasons.filter(
                item__season_number__gt=0,
            )
            .exclude(
                status=Status.COMPLETED.value,
            )
            .exists()
        )

        if incomplete_seasons_exist and self.status != Status.IN_PROGRESS.value:
            self.status = Status.IN_PROGRESS.value
            bulk_update_with_history(
                [self],
                TV,
                fields=["status"],
            )
            self.create_user_message(
                "remains in progress because another season is still "
                "pending or has not aired yet.",
                level=UserMessageLevel.INFO,
            )

        elif not incomplete_seasons_exist and self.status != Status.COMPLETED.value:
            self.status = Status.COMPLETED.value
            bulk_update_with_history(
                [self],
                TV,
                fields=["status"],
            )
            self.create_user_message(
                "was marked as completed automatically.",
                level=UserMessageLevel.SUCCESS,
            )


class Season(Media):
    """Model for seasons of TV shows."""

    related_tv = models.ForeignKey(
        TV,
        on_delete=models.CASCADE,
        related_name="seasons",
    )

    tracker = FieldTracker()

    class Meta:
        """Limit the uniqueness of seasons.

        Only one season per media can have the same season number.
        """

        constraints = [
            models.UniqueConstraint(
                fields=["related_tv", "item"],
                name="%(app_label)s_season_unique_tv_item",
            ),
        ]

    def __str__(self):
        """Return the title of the media and season number."""
        return f"{self.item.title} S{self.item.season_number}"

    @tracker  # postpone field reset until after the save
    def save(self, *args, **kwargs):
        """Save the media instance."""
        # if related_tv is not set
        if self.related_tv_id is None:
            self.related_tv = self.get_tv()

        super(Media, self).save(*args, **kwargs)

        if self.tracker.has_changed("status"):
            if self.status == Status.COMPLETED.value:
                season_metadata = providers.services.get_media_metadata(
                    MediaTypes.SEASON.value,
                    self.item.media_id,
                    self.item.source,
                    [self.item.season_number],
                )
                current_date = timezone.localdate()
                target_status = self.get_completion_status(
                    season_metadata,
                    unreleased_only_status=Status.IN_PROGRESS.value,
                    current_date=current_date,
                )
                episodes_to_create = self.get_remaining_eps(
                    season_metadata,
                    current_date=current_date,
                )
                if episodes_to_create:
                    bulk_create_with_history(
                        episodes_to_create,
                        Episode,
                    )
                    created_episodes_count = len(episodes_to_create)
                    episode_label = (
                        "episode" if created_episodes_count == 1 else "episodes"
                    )
                    self.create_user_message(
                        f"had {created_episodes_count} released {episode_label} "
                        "marked as watched automatically.",
                        level=UserMessageLevel.INFO,
                    )

                if target_status == Status.COMPLETED.value:
                    self.related_tv._handle_completed_season(
                        self.item.season_number,
                    )
                else:
                    self.status = target_status
                    bulk_update_with_history(
                        [self],
                        Season,
                        fields=["status"],
                    )
                    self.create_user_message(
                        "was left in progress because unreleased episodes remain.",
                        level=UserMessageLevel.WARNING,
                    )

                    if self.related_tv.status != Status.IN_PROGRESS.value:
                        self.related_tv.status = Status.IN_PROGRESS.value
                        bulk_update_with_history(
                            [self.related_tv],
                            TV,
                            fields=["status"],
                        )

            elif (
                self.status == Status.DROPPED.value
                and self.related_tv.status != Status.DROPPED.value
            ):
                self.related_tv.status = Status.DROPPED.value
                bulk_update_with_history(
                    [self.related_tv],
                    TV,
                    fields=["status"],
                )

            elif (
                self.status == Status.IN_PROGRESS.value
                and self.related_tv.status != Status.IN_PROGRESS.value
            ):
                self.related_tv.status = Status.IN_PROGRESS.value
                bulk_update_with_history(
                    [self.related_tv],
                    TV,
                    fields=["status"],
                )

            self.item.fetch_releases(delay=True)

    def _get_latest_watched_episode_number(self):
        """Return the highest watched episode number for the season."""
        if self.pk is None:
            return 0

        latest_watched_ep_num = Episode.objects.filter(related_season=self).aggregate(
            latest_watched_ep_num=Max("item__episode_number"),
        )["latest_watched_ep_num"]

        return latest_watched_ep_num or 0

    def _get_watched_episode_numbers(self):
        """Return the distinct watched episode numbers for the season."""
        if self.pk is None:
            return set()
        return set(
            Episode.objects.filter(related_season=self).values_list(
                "item__episode_number",
                flat=True,
            ),
        )

    def get_completion_status(
        self,
        season_metadata,
        unreleased_only_status,
        current_date,
        *,
        require_all_released=False,
    ):
        """Return the season status after completing all already released episodes."""
        watched_episode_numbers = self._get_watched_episode_numbers()
        released_remaining_exists = False
        unreleased_remaining_exists = False
        released_episode_exists = False
        undated_remaining_exists = False

        progress_episodes = providers.tmdb.get_season_progress_episodes(
            season_metadata["episodes"],
        )
        if require_all_released and not progress_episodes:
            if watched_episode_numbers:
                return Status.IN_PROGRESS.value
            return unreleased_only_status

        for episode in progress_episodes:
            air_date = episode.get("air_date")
            if app.helpers.is_released_date(air_date, current_date):
                released_episode_exists = True

            if episode["episode_number"] in watched_episode_numbers:
                continue

            if app.helpers.is_released_date(air_date, current_date):
                released_remaining_exists = True
            elif air_date is None:
                undated_remaining_exists = True
            else:
                unreleased_remaining_exists = True

        if (
            not unreleased_remaining_exists
            and (not undated_remaining_exists or released_episode_exists)
            and (not require_all_released or not released_remaining_exists)
        ):
            return Status.COMPLETED.value

        if watched_episode_numbers or released_remaining_exists:
            return Status.IN_PROGRESS.value

        return unreleased_only_status

    @property
    def progress(self):
        """Return the current episode number of the season."""
        episodes = self.episodes.all()
        if not episodes:
            return 0

        if self.status == Status.IN_PROGRESS.value:
            # Sort by most recently watched, then by episode number
            sorted_episodes = sorted(
                episodes,
                key=lambda e: (
                    e.end_date is not None,
                    e.end_date.timestamp() if e.end_date else 0,
                    e.item.episode_number,
                ),
                reverse=True,
            )
        else:
            # Default sorting by episode_number
            sorted_episodes = sorted(
                episodes,
                key=lambda e: -e.item.episode_number,
            )

        return sorted_episodes[0].item.episode_number

    @property
    def progressed_at(self):
        """Return the date when the last episode was watched."""
        dates = [
            episode.end_date
            for episode in self.episodes.all()
            if episode.end_date is not None
        ]
        return max(dates) if dates else None

    @property
    def start_date(self):
        """Return the date of the first episode watched."""
        dates = [
            episode.end_date
            for episode in self.episodes.all()
            if episode.end_date is not None
        ]
        return min(dates) if dates else None

    @property
    def end_date(self):
        """Return the date of the last episode watched."""
        dates = [
            episode.end_date
            for episode in self.episodes.all()
            if episode.end_date is not None
        ]
        return max(dates) if dates else None

    def increase_progress(self):
        """Watch the next episode of the season."""
        season_metadata = providers.services.get_media_metadata(
            MediaTypes.SEASON.value,
            self.item.media_id,
            self.item.source,
            [self.item.season_number],
        )
        episodes = providers.tmdb.get_season_progress_episodes(
            season_metadata["episodes"],
        )

        if self.progress == 0:
            # start watching from the first episode
            next_episode_number = episodes[0]["episode_number"]
        else:
            next_episode_number = providers.tmdb.find_next_episode(
                self.progress,
                episodes,
            )

        now = timezone.now().replace(second=0, microsecond=0)

        if next_episode_number:
            self.watch(next_episode_number, now)
        elif episodes and self.progress >= providers.tmdb.get_season_max_progress(
            episodes,
        ):
            # Recover seasons that were left in progress by historical finale
            # detection based on episode count (which fails for numbering gaps).
            self.status = Status.COMPLETED.value
            self.save(update_fields=["status"])
        else:
            logger.info("No more episodes to watch.")

    def watch(self, episode_number, end_date):
        """Create or add a repeat to an episode of the season."""
        item = self.get_episode_item(episode_number)

        episode = Episode.objects.create(
            related_season=self,
            item=item,
            end_date=end_date,
        )
        logger.info(
            "%s created successfully.",
            episode,
        )

    def mark_previous_episodes_watched(self, episode_number, target_end_date):
        """Mark missing released episodes before the selected episode as watched."""
        target_season_number = self.item.season_number
        tv_metadata = providers.services.get_media_metadata(
            MediaTypes.TV.value,
            self.item.media_id,
            self.item.source,
        )
        season_numbers = sorted(
            {
                season["season_number"]
                for season in tv_metadata.get("related", {}).get("seasons", [])
                if 0 < season["season_number"] <= target_season_number
            }
            | {target_season_number},
        )
        tv_with_seasons_metadata = providers.services.get_media_metadata(
            "tv_with_seasons",
            self.item.media_id,
            self.item.source,
            season_numbers,
        )

        current_date = timezone.localdate()
        existing_seasons = self._get_or_create_backfill_seasons(
            season_numbers,
            tv_with_seasons_metadata,
        )
        episodes_to_create = self._get_previous_episode_entries(
            existing_seasons,
            tv_with_seasons_metadata,
            episode_number,
            current_date,
            target_end_date,
        )
        bulk_create_with_history(episodes_to_create, Episode)

        seasons_to_update = []
        for season_number in season_numbers:
            if season_number >= target_season_number:
                continue

            season = existing_seasons[season_number]
            target_status = season.get_completion_status(
                tv_with_seasons_metadata[f"season/{season_number}"],
                unreleased_only_status=Status.IN_PROGRESS.value,
                current_date=current_date,
            )
            if season.status != target_status:
                season.status = target_status
                seasons_to_update.append(season)

        if seasons_to_update:
            bulk_update_with_history(
                seasons_to_update,
                Season,
                fields=["status"],
            )

        created_count = len(episodes_to_create)
        if created_count:
            episode_label = "episode" if created_count == 1 else "episodes"
            self.related_tv.create_user_message(
                f"had {created_count} earlier {episode_label} marked as watched "
                "automatically.",
                level=UserMessageLevel.INFO,
            )

        return created_count

    def _get_or_create_backfill_seasons(
        self,
        season_numbers,
        tv_with_seasons_metadata,
    ):
        """Return tracked seasons needed by an earlier-episode backfill."""
        related_tv = self.related_tv
        existing_seasons = {
            season.item.season_number: season
            for season in related_tv.seasons.select_related("item").filter(
                item__season_number__in=season_numbers,
            )
        }
        existing_seasons[self.item.season_number] = self
        seasons_to_create = []

        for season_number in season_numbers:
            if season_number in existing_seasons:
                continue

            season_metadata = tv_with_seasons_metadata[f"season/{season_number}"]
            item, _ = Item.objects.get_or_create(
                media_id=self.item.media_id,
                source=self.item.source,
                media_type=MediaTypes.SEASON.value,
                season_number=season_number,
                defaults={
                    "title": tv_with_seasons_metadata.get("title", self.item.title),
                    "image": season_metadata["image"],
                },
            )
            season = Season(
                item=item,
                user=self.user,
                related_tv=related_tv,
                status=Status.IN_PROGRESS.value,
            )
            seasons_to_create.append(season)
            existing_seasons[season_number] = season

        bulk_create_with_history(seasons_to_create, Season)
        return existing_seasons

    def _get_previous_episode_entries(
        self,
        existing_seasons,
        tv_with_seasons_metadata,
        episode_number,
        current_date,
        target_end_date,
    ):
        """Build missing released episode entries before the selected episode."""
        target_season_number = self.item.season_number
        episodes_to_create = []
        for season_number in sorted(existing_seasons):
            season = existing_seasons[season_number]
            season_metadata = tv_with_seasons_metadata[f"season/{season_number}"]
            watched_episode_numbers = set(
                season.episodes.values_list("item__episode_number", flat=True),
            )

            for episode in providers.tmdb.get_season_progress_episodes(
                season_metadata["episodes"],
            ):
                candidate_number = episode["episode_number"]
                if (
                    season_number == target_season_number
                    and candidate_number >= episode_number
                ):
                    continue
                if candidate_number in watched_episode_numbers:
                    continue
                air_date = episode.get("air_date")
                if air_date is not None and not app.helpers.is_released_date(
                    air_date,
                    current_date,
                ):
                    continue

                item = season.get_episode_item(candidate_number, season_metadata)
                episodes_to_create.append(
                    Episode(
                        related_season=season,
                        item=item,
                        end_date=self._resolve_previous_episode_date(
                            target_end_date,
                            air_date,
                        ),
                    ),
                )

        return episodes_to_create

    def _resolve_previous_episode_date(self, target_end_date, release_date):
        """Keep an implied watch from appearing newer than the selected episode."""
        if target_end_date is None:
            return None

        resolved_date = self.user.resolve_watch_date(target_end_date, release_date)
        if resolved_date is None:
            return None

        resolved_datetime = self._normalize_watch_datetime(resolved_date)
        target_datetime = self._normalize_watch_datetime(target_end_date)
        return min(resolved_datetime, target_datetime)

    @staticmethod
    def _normalize_watch_datetime(value):
        """Return provider dates as timezone-aware datetimes for comparison."""
        if isinstance(value, datetime):
            normalized = value
        elif isinstance(value, date):
            normalized = datetime.combine(value, time.min)
        elif isinstance(value, str):
            normalized = parse_datetime(value)
            if normalized is None:
                parsed_date = parse_date(value)
                if parsed_date is None:
                    msg = f"Invalid watch date: {value}"
                    raise ValueError(msg)
                normalized = datetime.combine(parsed_date, time.min)
        else:
            msg = f"Unsupported watch date type: {type(value).__name__}"
            raise TypeError(msg)

        if timezone.is_naive(normalized):
            return timezone.make_aware(normalized)
        return normalized

    def decrease_progress(self):
        """Unwatch the current episode of the season."""
        self.unwatch(self.progress)

    def unwatch(self, episode_number):
        """Unwatch the episode instance."""
        item = self.get_episode_item(episode_number)

        episodes = Episode.objects.filter(
            related_season=self,
            item=item,
        ).order_by("-end_date")

        episode = episodes.first()

        if episode is None:
            logger.warning(
                "Episode %s does not exist.",
                self.item,
            )
            return

        # Get count before deletion for logging
        remaining_count = episodes.count() - 1

        episode.delete()
        logger.info(
            "Deleted %s S%02dE%02d (%d remaining instances)",
            self.item.title,
            self.item.season_number,
            episode_number,
            remaining_count,
        )

    def get_tv(self):
        """Get related TV instance for a season and create it if it doesn't exist."""
        try:
            tv = TV.objects.get(
                item__media_id=self.item.media_id,
                item__media_type=MediaTypes.TV.value,
                item__season_number=None,
                item__source=self.item.source,
                user=self.user,
            )
        except TV.DoesNotExist:
            tv_metadata = providers.services.get_media_metadata(
                MediaTypes.TV.value,
                self.item.media_id,
                self.item.source,
            )

            # creating tv with multiple seasons from a completed season
            if (
                self.status == Status.COMPLETED.value
                and tv_metadata["details"]["seasons"] > 1
            ):
                status = Status.IN_PROGRESS.value
            else:
                status = self.status

            item, _ = Item.objects.get_or_create(
                media_id=self.item.media_id,
                source=Sources.TMDB.value,
                media_type=MediaTypes.TV.value,
                defaults={
                    "title": tv_metadata["title"],
                    "image": tv_metadata["image"],
                },
            )

            tv = TV(
                item=item,
                score=None,
                status=status,
                notes="",
                user=self.user,
            )

            # save_base to avoid custom save method
            TV.save_base(tv)

            logger.info("%s did not exist, it was created successfully.", tv)

        return tv

    def get_remaining_eps(
        self,
        season_metadata,
        current_date,
    ):
        """Return episodes needed to complete a season."""
        latest_watched_ep_num = self._get_latest_watched_episode_number()
        episodes_to_create = []

        # Calculate current time once before the loop
        now = timezone.now().replace(second=0, microsecond=0)

        # Create Episode objects for the remaining episodes
        progress_episodes = providers.tmdb.get_season_progress_episodes(
            season_metadata["episodes"],
        )
        for episode in reversed(progress_episodes):
            if episode["episode_number"] <= latest_watched_ep_num:
                break

            if not app.helpers.is_released_date(
                episode.get("air_date"),
                current_date,
            ):
                continue

            item = self.get_episode_item(episode["episode_number"], season_metadata)

            # Resolve end_date based on user preference
            end_date = self.user.resolve_watch_date(now, episode.get("air_date"))

            episode_db = Episode(
                related_season=self,
                item=item,
                end_date=end_date,
            )
            episodes_to_create.append(episode_db)

        return episodes_to_create

    def get_episode_item(self, episode_number, season_metadata=None):
        """Get the episode item instance, create it if it doesn't exist."""
        if not season_metadata:
            season_metadata = providers.services.get_media_metadata(
                MediaTypes.SEASON.value,
                self.item.media_id,
                self.item.source,
                [self.item.season_number],
            )

        image = settings.IMG_NONE
        for episode in season_metadata["episodes"]:
            if episode["episode_number"] == int(episode_number):
                if episode.get("still_path"):
                    image = (
                        f"https://image.tmdb.org/t/p/original{episode['still_path']}"
                    )
                elif "image" in episode:
                    # for manual seasons
                    image = episode["image"]
                else:
                    image = settings.IMG_NONE
                break

        item, _ = Item.objects.get_or_create(
            media_id=self.item.media_id,
            source=self.item.source,
            media_type=MediaTypes.EPISODE.value,
            season_number=self.item.season_number,
            episode_number=episode_number,
            defaults={
                "title": self.item.title,
                "image": image,
            },
        )

        return item


class Episode(models.Model):
    """Model for episodes of a season."""

    history = HistoricalRecords(
        cascade_delete_history=True,
        excluded_fields=["item", "related_season", "created_at"],
    )

    created_at = models.DateTimeField(auto_now_add=True)
    item = models.ForeignKey(Item, on_delete=models.CASCADE)
    related_season = models.ForeignKey(
        Season,
        on_delete=models.CASCADE,
        related_name="episodes",
    )
    end_date = models.DateTimeField(null=True, blank=True)

    class Meta:
        """Meta options for the model."""

        ordering = [
            "related_season",
            "item__episode_number",
            "-end_date",
            "-created_at",
        ]

    def __str__(self):
        """Return the season and episode number."""
        return self.item.__str__()

    def save(self, *args, **kwargs):
        """Save the episode instance."""
        super().save(*args, **kwargs)

        season_number = self.item.season_number
        tv_with_seasons_metadata = providers.services.get_media_metadata(
            "tv_with_seasons",
            self.item.media_id,
            self.item.source,
            [season_number],
        )
        season_metadata = tv_with_seasons_metadata[f"season/{season_number}"]
        # clear prefetch cache to get the updated episodes
        self.related_season.refresh_from_db()

        previous_season_status = self.related_season.status
        target_season_status = self.related_season.get_completion_status(
            season_metadata,
            unreleased_only_status=Status.IN_PROGRESS.value,
            current_date=timezone.localdate(),
            require_all_released=True,
        )
        season_just_completed = (
            target_season_status == Status.COMPLETED.value
            and previous_season_status != Status.COMPLETED.value
        )
        if previous_season_status != target_season_status:
            self.related_season.status = target_season_status
            bulk_update_with_history(
                [self.related_season],
                Season,
                fields=["status"],
            )

        if season_just_completed:
            self.related_season.create_user_message(
                "was marked as completed automatically.",
                level=UserMessageLevel.SUCCESS,
            )

        if season_just_completed:
            self.related_season.related_tv._handle_completed_season(season_number)
        elif (
            target_season_status != Status.COMPLETED.value
            and self.related_season.related_tv.status != Status.IN_PROGRESS.value
        ):
            self.related_season.related_tv.status = Status.IN_PROGRESS.value
            bulk_update_with_history(
                [self.related_season.related_tv],
                TV,
                fields=["status"],
            )

    def delete(self, *args, **kwargs):
        """Delete the episode instance and update parent statuses if needed."""
        season = self.related_season
        tv = season.related_tv
        deleted_episode_number = self.item.episode_number

        super().delete(*args, **kwargs)

        self._update_parent_statuses_after_delete(season, tv, deleted_episode_number)

    def _update_parent_statuses_after_delete(self, season, tv, deleted_episode_number):
        """Move completed parents back to in progress after unwatching progress."""
        season.refresh_from_db()
        tv.refresh_from_db()

        watched_episode_numbers = set(
            Episode.objects.filter(related_season=season).values_list(
                "item__episode_number",
                flat=True,
            ),
        )
        remaining_repeat_exists = deleted_episode_number in watched_episode_numbers
        progress_max = providers.tmdb.get_season_max_progress(
            [
                {"episode_number": episode_number}
                for episode_number in watched_episode_numbers | {deleted_episode_number}
            ],
        )
        deleted_progress_episode = (
            not remaining_repeat_exists and deleted_episode_number <= progress_max
        )

        if season.status == Status.COMPLETED.value and deleted_progress_episode:
            season.status = Status.IN_PROGRESS.value
            bulk_update_with_history(
                [season],
                Season,
                fields=["status"],
                default_user=season.user,
            )

        if (
            season.status != Status.COMPLETED.value
            and tv.status == Status.COMPLETED.value
        ):
            tv.status = Status.IN_PROGRESS.value
            bulk_update_with_history(
                [tv],
                TV,
                fields=["status"],
                default_user=season.user,
            )


class Manga(Media):
    """Model for manga."""

    tracker = FieldTracker()


class Anime(Media):
    """Model for anime."""

    tracker = FieldTracker()


class Movie(Media):
    """Model for movies."""

    tracker = FieldTracker()


class Game(Media):
    """Model for games."""

    launcher = models.CharField(
        max_length=11,
        choices=GameLaunchers,
        default=GameLaunchers.STEAM,
    )
    ownership = models.CharField(
        max_length=9,
        choices=GameOwnership,
        default=GameOwnership.OWNED,
    )
    tracker = FieldTracker()

    @property
    def ownership_emoji(self):
        """Return the emoji shown on cover images for the ownership state."""
        return "🎮" if self.ownership == GameOwnership.OWNED else "🛒"

    @property
    def formatted_progress(self):
        """Return progress in hours:minutes format."""
        return app.helpers.minutes_to_hhmm(self.progress)

    def increase_progress(self):
        """Increase the progress of the media by 30 minutes."""
        self.progress += 30
        self.save()
        logger.info("Changed playtime of %s to %s", self, self.formatted_progress)

    def decrease_progress(self):
        """Decrease the progress of the media by 30 minutes."""
        self.progress -= 30
        self.save()
        logger.info("Changed playtime of %s to %s", self, self.formatted_progress)


class Book(Media):
    """Model for books."""

    tracker = FieldTracker()


class Comic(Media):
    """Model for comics."""

    tracker = FieldTracker()


class BoardGame(Media):
    """Model for board games."""

    tracker = FieldTracker()


class Lego(Media):
    """A user's LEGO build, with progress stored as minutes of build time."""

    tracker = FieldTracker()

    @property
    def formatted_progress(self):
        """Return build time in hours:minutes format."""
        return app.helpers.minutes_to_hhmm(self.progress)

    def increase_progress(self):
        """Add thirty minutes of build time."""
        self.progress += 30
        self.save()

    def decrease_progress(self):
        """Remove thirty minutes of build time, clamping at zero."""
        self.progress -= 30
        self.save()


class SneakerProduct(models.Model):
    """A permanent first-lookup catalog snapshot shared by collection entries."""

    catalog_id = models.CharField(max_length=36, primary_key=True)
    name = models.CharField(max_length=250)
    brand = models.CharField(max_length=100, blank=True)
    style_code = models.CharField(max_length=100, blank=True)
    colorway = models.CharField(max_length=250, blank=True)
    image = models.URLField(max_length=2000, blank=True)
    source_url = models.URLField(max_length=2000)
    release_date = models.DateField(null=True, blank=True)
    reported_retail_price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
    )
    reported_currency = models.CharField(max_length=3, blank=True)
    captured_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        """Keep local catalog browsing stable."""

        ordering = ["brand", "name", "catalog_id"]

    def __str__(self):
        """Display the saved catalog name."""
        return self.name


class Sneaker(Media):
    """A personal sneaker collection with independently editable original MSRP."""

    catalog_product = models.ForeignKey(
        SneakerProduct,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        editable=False,
    )
    brand = models.CharField(max_length=100, blank=True)
    style_code = models.CharField(max_length=100, blank=True)
    colorway = models.CharField(max_length=250, blank=True)
    release_date = models.DateField(null=True, blank=True)
    original_msrp = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
    )
    msrp_currency = models.CharField(max_length=3, blank=True)
    tracker = FieldTracker()

    def save(self, *args, **kwargs):
        """Protect the snapshot once referenced by a tracked collection entry."""
        if not self.catalog_product_id and self.item.source == Sources.KICKSDB:
            self.catalog_product_id = (
                SneakerProduct.objects.filter(
                    pk=self.item.media_id,
                )
                .values_list("pk", flat=True)
                .first()
            )
        if self._state.adding and self.catalog_product_id:
            for field in ["brand", "style_code", "colorway", "release_date"]:
                if not getattr(self, field):
                    setattr(self, field, getattr(self.catalog_product, field))
        super().save(*args, **kwargs)

    def process_progress(self):
        """Count owned pairs without provider calls or episode-style limits."""
        self.progress = max(0, self.progress)

    def process_status(self):
        """Keep collection status changes local without calendar refreshes."""
