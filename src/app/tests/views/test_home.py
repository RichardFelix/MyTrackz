import json
from unittest.mock import patch

from django.apps import apps
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.html import strip_tags

from app.models import (
    Anime,
    BasicMedia,
    Episode,
    Game,
    GameLaunchers,
    Item,
    MediaTypes,
    Movie,
    Season,
    Sources,
    Status,
)
from app.templatetags import app_tags
from events.models import Event
from users.models import HomeLayoutChoices, HomeSortChoices


class HomeViewTests(TestCase):
    """Test the home view."""

    def setUp(self):
        """Create a user and log in."""
        self.credentials = {"username": "test", "password": "12345"}
        self.user = get_user_model().objects.create_user(**self.credentials)
        # Most tests in this class cover the compact-list presentation.
        self.user.home_layout = HomeLayoutChoices.LIST
        self.user.save(update_fields=["home_layout"])
        self.client.login(**self.credentials)
        self.metadata_patcher = patch("app.providers.services.get_media_metadata")
        self.mock_get_media_metadata = self.metadata_patcher.start()
        self.addCleanup(self.metadata_patcher.stop)

        def mock_get_media_metadata(
            media_type,
            _media_id,
            _source,
            season_numbers=None,
            _episode_number=None,
        ):
            if media_type == MediaTypes.TV.value:
                return {
                    "title": "Test TV Show",
                    "image": "http://example.com/image.jpg",
                    "details": {"seasons": 1},
                    "related": {
                        "seasons": [
                            {
                                "season_number": 1,
                                "image": "http://example.com/image.jpg",
                            },
                        ],
                    },
                }

            if media_type == "tv_with_seasons":
                season_number = season_numbers[0]
                return {
                    "title": "Test TV Show",
                    "image": "http://example.com/image.jpg",
                    "details": {"seasons": 1},
                    f"season/{season_number}": {
                        "episodes": [{"id": i} for i in range(1, 11)],
                    },
                    "related": {
                        "seasons": [
                            {
                                "season_number": season_number,
                                "image": "http://example.com/image.jpg",
                            },
                        ],
                    },
                }

            if media_type == MediaTypes.SEASON.value:
                return {
                    "title": "Test TV Show",
                    "image": "http://example.com/image.jpg",
                    "max_progress": 10,
                    "season/1": {
                        "episodes": [{"id": i} for i in range(1, 11)],
                    },
                }

            if media_type == MediaTypes.ANIME.value:
                return {
                    "title": "Test Anime",
                    "image": "http://example.com/image.jpg",
                    "max_progress": 24,
                }

            if media_type == MediaTypes.MOVIE.value:
                return {
                    "title": "Planned Movie",
                    "image": "http://example.com/image.jpg",
                    "max_progress": 1,
                }

            return {"max_progress": None}

        self.mock_get_media_metadata.side_effect = mock_get_media_metadata

        season_item = Item.objects.create(
            media_id="1668",
            source=Sources.TMDB.value,
            media_type=MediaTypes.SEASON.value,
            title="Test TV Show",
            image="http://example.com/image.jpg",
            season_number=1,
        )
        self.season = Season.objects.create(
            item=season_item,
            user=self.user,
            status=Status.IN_PROGRESS.value,
        )

        base_watched_at = timezone.now()
        for i in range(1, 6):  # Create 5 episodes
            episode_item = Item.objects.create(
                media_id="1668",
                source=Sources.TMDB.value,
                media_type=MediaTypes.EPISODE.value,
                title="Test TV Show",
                image="http://example.com/image.jpg",
                season_number=1,
                episode_number=i,
            )
            Episode.objects.create(
                item=episode_item,
                related_season=self.season,
                end_date=base_watched_at - timezone.timedelta(days=6 - i),
            )

        anime_item = Item.objects.create(
            media_id="1",
            source=Sources.MAL.value,
            media_type=MediaTypes.ANIME.value,
            title="Test Anime",
            image="http://example.com/image.jpg",
        )
        Anime.objects.create(
            item=anime_item,
            user=self.user,
            status=Status.IN_PROGRESS.value,
            progress=10,
        )

        movie_item = Item.objects.create(
            media_id="10",
            source=Sources.TMDB.value,
            media_type=MediaTypes.MOVIE.value,
            title="Planned Movie",
            image="http://example.com/image.jpg",
        )
        Movie.objects.create(
            item=movie_item,
            user=self.user,
            status=Status.PLANNING.value,
        )

    def test_home_view(self):
        """Test the home view displays in-progress and planning media."""
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "app/home.html")

        self.assertIn("home_sections", response.context)

        sections_by_key = {
            section["key"]: section for section in response.context["home_sections"]
        }
        self.assertIn(Status.IN_PROGRESS.value, sections_by_key)
        self.assertIn(Status.PLANNING.value, sections_by_key)

        in_progress_section = sections_by_key[Status.IN_PROGRESS.value]
        planning_section = sections_by_key[Status.PLANNING.value]

        self.assertIn(MediaTypes.SEASON.value, in_progress_section["media_types"])
        self.assertIn(MediaTypes.ANIME.value, in_progress_section["media_types"])
        self.assertIn(MediaTypes.MOVIE.value, planning_section["media_types"])

        self.assertIn("sort_choices", response.context)
        self.assertEqual(response.context["sort_choices"], HomeSortChoices.choices)
        self.assertEqual(in_progress_section["count"], 2)
        self.assertEqual(planning_section["count"], 1)

        season = in_progress_section["media_types"][MediaTypes.SEASON.value]
        self.assertEqual(len(season["items"]), 1)
        self.assertEqual(season["items"][0].progress, 5)

        planning_movies = planning_section["media_types"][MediaTypes.MOVIE.value]
        self.assertEqual(len(planning_movies["items"]), 1)
        self.assertEqual(planning_movies["items"][0].status, Status.PLANNING.value)

    def test_home_uses_compact_swipe_list_by_default(self):
        """The default home layout renders swipe actions for in-progress items."""
        Movie.objects.update(status=Status.IN_PROGRESS.value)
        game_item = Item.objects.create(
            media_id="home-game",
            source=Sources.IGDB.value,
            media_type=MediaTypes.GAME.value,
            title="Test Game",
            image="http://example.com/game.jpg",
        )
        game = Game(
            item=game_item,
            user=self.user,
            launcher=GameLaunchers.GOG,
            status=Status.IN_PROGRESS.value,
            progress=90,
        )
        Game.save_base(game)
        response = self.client.get(reverse("home"))

        self.assertContains(response, "data-home-list-item")
        self.assertContains(response, "homeSwipe({ enabled: true })")
        self.assertContains(
            response,
            'hx-vals=\'{"operation": "increase", "home_layout": "list", '
            '"home_section": "1"}\'',
        )
        self.assertContains(response, "Swipe either way or tap to mark progress")
        self.assertContains(response, 'aria-label="Mark watched"')
        self.assertContains(response, "Current progress · 1h 30min")
        self.assertContains(response, "data-game-launcher-badge")
        self.assertContains(response, "GOG")
        self.assertContains(
            response,
            "px-1.5 py-1.5 text-xs font-medium whitespace-nowrap",
        )
        self.assertNotContains(response, "font-size: 0.625rem")
        self.assertContains(response, 'aria-label="Mark current episode unwatched"')
        self.assertContains(
            response,
            reverse(
                "episode_info",
                kwargs={
                    "media_type": MediaTypes.ANIME.value,
                    "instance_id": Anime.objects.get(user=self.user).id,
                },
            ),
        )
        self.assertContains(
            response,
            'hx-vals=\'{"operation": "decrease", "home_layout": "list", '
            '"home_section": "1"}\'',
        )
        self.assertContains(response, "-mx-[27px] space-y-4 sm:mx-0")

    def test_home_can_restore_card_grid(self):
        """The saved card setting keeps the previous homepage presentation."""
        self.user.home_layout = HomeLayoutChoices.GRID
        self.user.save(update_fields=["home_layout"])

        response = self.client.get(reverse("home"))

        self.assertNotContains(response, "data-home-list-item")
        self.assertContains(response, 'class="media-grid"')
        self.assertContains(response, 'title="Add to tracker"')
        self.assertContains(response, '"home_section": "1"')

    def test_public_episode_labels(self):
        """Season and anime cards share the owner counts without progress actions."""
        self.user.home_layout = HomeLayoutChoices.GRID
        self.user.profile_private = False
        self.user.save(update_fields=["home_layout", "profile_private"])
        anime = Anime.objects.get(user=self.user)
        for item, total in ((self.season.item, 16), (anime.item, 24)):
            Event.objects.create(
                item=item, content_number=total, datetime=timezone.now()
            )

        owner = self.client.get(reverse("home"))
        self.assertTemplateUsed(owner, "app/components/progress_label.html")
        self.assertContains(owner, '"operation": "increase"')
        self.client.logout()
        guest = self.client.get(reverse("public_profile", args=[self.user.username]))
        self.assertTemplateUsed(guest, "app/components/progress_label.html")
        self.assertNotContains(guest, "hx-post=")
        self.assertNotContains(guest, "swipeAction")
        for response in (owner, guest):
            text = " ".join(response.content.decode().split())
            self.assertIn("5 / 16", text)
            self.assertIn("10 / 24", text)
            self.assertEqual(text.count("> Episodes </span>"), 2)

    def test_public_grid_progress_units(self):
        """Show units, time and optional bars without editing controls."""
        self.user.home_layout = HomeLayoutChoices.GRID
        self.user.profile_private = False
        self.user.progress_bar = True
        self.user.save(update_fields=["home_layout", "profile_private", "progress_bar"])
        examples = (
            (MediaTypes.MANGA, 0, 224, "0 / 224 Chapters"),
            (MediaTypes.GAME, 60, None, "1h 00min"),
            (MediaTypes.COMIC, 0, 3, "0 / 3 Issues"),
            (MediaTypes.BOOK, 15, 60, "15 / 60 Pages"),
            (MediaTypes.BOARDGAME, 1, None, "1 Play"),
            (MediaTypes.LEGO, 95, None, "1h 35min"),
            (MediaTypes.SNEAKER, 2, None, "2 Pairs"),
        )
        for kind, progress, total, _ in examples:
            item = Item.objects.create(
                media_id=kind.value,
                title=kind.label,
                media_type=kind,
                source=Sources.MANUAL,
            )
            model = apps.get_model("app", kind.value)
            model.objects.bulk_create(
                [
                    model(
                        item=item,
                        user=self.user,
                        status=Status.IN_PROGRESS,
                        progress=progress,
                    )
                ]
            )
            if total:
                Event.objects.create(
                    item=item, content_number=total, datetime=timezone.now()
                )

        self.client.logout()
        response = self.client.get(reverse("public_profile", args=[self.user.username]))
        text = " ".join(strip_tags(response.content.decode()).split())
        for kind, _, _, label in examples:
            with self.subTest(kind=kind):
                self.assertIn(label, text)
        self.assertContains(response, 'style="width: 25%"')
        self.assertNotContains(response, "hx-post=")
        self.assertTemplateNotUsed(response, "app/components/progress_changer.html")

    def test_unreleased_game_grid_uses_top_left_date_without_time(self):
        """Game release dates avoid the launcher badge and omit time."""
        self.user.home_layout = HomeLayoutChoices.GRID
        self.user.save(update_fields=["home_layout"])
        game_item = Item.objects.create(
            media_id="unreleased-game",
            source=Sources.IGDB.value,
            media_type=MediaTypes.GAME.value,
            title="Unreleased Game",
            image="http://example.com/game.jpg",
        )
        game = Game(
            item=game_item,
            user=self.user,
            launcher=GameLaunchers.STEAM,
            status=Status.PLANNING.value,
        )
        Game.save_base(game)
        game_release = timezone.now() + timezone.timedelta(days=30, hours=7)
        Event.objects.create(item=game_item, datetime=game_release)

        planned_movie = Movie.objects.get(user=self.user)
        movie_release = timezone.now() + timezone.timedelta(days=31, hours=8)
        Event.objects.create(item=planned_movie.item, datetime=movie_release)

        response = self.client.get(reverse("home"))

        self.assertContains(response, "data-game-release-date", count=1)
        self.assertContains(
            response,
            'class="absolute game-release-date-with-launcher top-2 left-2 flex',
        )
        self.assertContains(
            response,
            "items-center gap-1.5 rounded-md bg-black/80 px-1.5",
        )
        self.assertContains(response, 'class="w-3.5 h-3.5 text-sky-400"')
        self.assertContains(response, app_tags.date_format(game_release, self.user))
        self.assertNotContains(response, app_tags.natural_day(game_release, self.user))
        self.assertContains(
            response,
            'class="absolute top-2 left-1/2 -translate-x-1/2 flex',
        )
        self.assertContains(response, app_tags.natural_day(movie_release, self.user))

    def test_home_list_does_not_invent_episode_after_provider_max(self):
        """A stuck finale row should not claim a nonexistent next episode."""
        finale_item = Item.objects.create(
            media_id="1668",
            source=Sources.TMDB.value,
            media_type=MediaTypes.EPISODE.value,
            title="Test TV Show",
            image="http://example.com/image.jpg",
            season_number=1,
            episode_number=25,
        )
        finale = Episode(
            item=finale_item,
            related_season=self.season,
            end_date=timezone.now(),
        )
        Episode.save_base(finale)
        Event.objects.create(
            item=self.season.item,
            content_number=25,
            datetime=timezone.now() - timezone.timedelta(days=1),
        )

        response = self.client.get(reverse("home"))

        self.assertContains(response, "Season ready to finish")
        self.assertNotContains(response, "S01E26")

    def test_home_list_shows_upcoming_releases(self):
        """Backlog and in-progress rows show releases in list layout only."""
        planned_movie = Movie.objects.get(user=self.user)
        Event.objects.create(
            item=planned_movie.item,
            datetime=timezone.now() + timezone.timedelta(days=7),
        )
        in_progress_anime = Anime.objects.get(user=self.user)
        Event.objects.create(
            item=in_progress_anime.item,
            content_number=11,
            datetime=timezone.now() + timezone.timedelta(days=3),
        )

        response = self.client.get(reverse("home"))

        self.assertContains(response, "Releases ", count=2)
        self.assertContains(response, "E11 •")

        self.user.home_layout = HomeLayoutChoices.GRID
        self.user.save(update_fields=["home_layout"])
        response = self.client.get(reverse("home"))

        self.assertNotContains(response, "Releases ")

    def test_episode_info_returns_the_specific_next_episode(self):
        """The home episode sheet describes the episode after current progress."""
        self.mock_get_media_metadata.side_effect = None
        self.mock_get_media_metadata.return_value = {
            "media_id": "1668",
            "source": Sources.TMDB.value,
            "season_number": 1,
            "episodes": [
                {
                    "episode_number": episode_number,
                    "air_date": "2026-07-02",
                    "still_path": f"/episode-{episode_number}.jpg",
                    "name": f"Episode title {episode_number}",
                    "overview": f"Episode synopsis {episode_number}",
                    "runtime": 54,
                }
                for episode_number in range(1, 11)
            ],
        }

        response = self.client.get(
            reverse(
                "episode_info",
                kwargs={
                    "media_type": MediaTypes.SEASON.value,
                    "instance_id": self.season.id,
                },
            ),
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "S01E06")
        self.assertContains(response, "Episode title 6")
        self.assertContains(response, "Episode synopsis 6")
        self.assertContains(response, "54m")
        self.assertContains(response, "Mark as watched")
        self.assertContains(response, '"home_section": "1"')
        self.assertNotContains(response, "Episode title 5")
        self.assertTrue(
            Item.objects.filter(
                media_id="1668",
                media_type=MediaTypes.EPISODE.value,
                season_number=1,
                episode_number=6,
            ).exists(),
        )

    def test_episode_info_returns_next_anime_episode(self):
        """The home episode sheet supports episodic anime rows."""
        self.mock_get_media_metadata.side_effect = None
        self.mock_get_media_metadata.return_value = {
            "title": "Test Anime",
            "image": "http://example.com/anime.jpg",
            "max_progress": 24,
            "synopsis": "Anime synopsis",
            "details": {"runtime": "24 min"},
        }
        anime = Anime.objects.get(user=self.user)

        response = self.client.get(
            reverse(
                "episode_info",
                kwargs={
                    "media_type": MediaTypes.ANIME.value,
                    "instance_id": anime.id,
                },
            ),
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "E11")
        self.assertContains(response, "Test Anime")
        self.assertContains(response, "Anime synopsis")
        self.assertContains(response, "24 min")
        self.assertContains(response, "Mark as watched")
        self.assertContains(
            response,
            reverse(
                "progress_edit",
                kwargs={
                    "media_type": MediaTypes.ANIME.value,
                    "instance_id": anime.id,
                },
            ),
        )

    def test_episode_info_rejects_another_users_season(self):
        """Episode metadata cannot be requested for someone else's tracker row."""
        other_user = get_user_model().objects.create_user(
            username="other",
        )
        self.client.force_login(other_user)

        response = self.client.get(
            reverse(
                "episode_info",
                kwargs={
                    "media_type": MediaTypes.SEASON.value,
                    "instance_id": self.season.id,
                },
            ),
        )

        self.assertEqual(response.status_code, 404)

    def test_home_view_with_sort(self):
        """Test the home view with sorting parameter."""
        response = self.client.get(reverse("home") + "?sort=completion")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["current_sort"], "completion")

        self.user.refresh_from_db()
        self.assertEqual(self.user.home_sort, "completion")

    def test_home_aired_only_toggle_persists(self):
        """The homepage control saves and reflects the aired-only preference."""
        response = self.client.get(reverse("home") + "?aired_only=1")

        self.assertEqual(response.status_code, 200)
        self.user.refresh_from_db()
        self.assertTrue(self.user.home_aired_only)
        self.assertContains(response, "Aired only")
        self.assertContains(response, 'aria-pressed="true"')

        response = self.client.get(reverse("home") + "?aired_only=0")

        self.user.refresh_from_db()
        self.assertFalse(self.user.home_aired_only)
        self.assertContains(response, 'aria-pressed="false"')

    def test_home_aired_only_schedules_refresh_for_hidden_next_episode(self):
        """A caught-up title schedules a homepage refresh when its episode airs."""
        next_air_datetime = timezone.now() + timezone.timedelta(hours=1)
        Event.objects.create(
            item=self.season.item,
            content_number=6,
            datetime=next_air_datetime,
        )
        self.user.home_aired_only = True
        self.user.save(update_fields=["home_aired_only"])

        response = self.client.get(reverse("home"))

        self.assertEqual(
            response.context["next_home_air_datetime"],
            next_air_datetime,
        )
        self.assertContains(
            response,
            f'data-next-home-air-datetime="{next_air_datetime.isoformat()}"',
        )
        self.assertContains(response, "js/homeAiredRefresh.js")

    def test_home_does_not_schedule_aired_refresh_when_preference_is_off(self):
        """Upcoming episodes do not trigger refreshes without aired-only mode."""
        Event.objects.create(
            item=self.season.item,
            content_number=6,
            datetime=timezone.now() + timezone.timedelta(hours=1),
        )

        response = self.client.get(reverse("home"))

        self.assertIsNone(response.context["next_home_air_datetime"])
        self.assertNotContains(response, "data-next-home-air-datetime")

    def test_home_in_progress_returns_refreshable_section_fragment(self):
        """The aired timer can replace only the complete in-progress section."""
        next_air_datetime = timezone.now() + timezone.timedelta(hours=1)
        Event.objects.create(
            item=self.season.item,
            content_number=6,
            datetime=next_air_datetime,
        )
        self.user.home_aired_only = True
        self.user.save(update_fields=["home_aired_only"])

        response = self.client.get(
            reverse("home_in_progress"),
            headers={"HX-Request": "true"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "app/components/home_section.html")
        self.assertNotContains(response, "<title>")
        self.assertContains(response, 'id="in-progress"')
        self.assertContains(
            response,
            f'data-next-home-air-datetime="{next_air_datetime.isoformat()}"',
        )
        self.assertContains(
            response,
            f'data-home-air-refresh-url="{reverse("home_in_progress")}"',
        )

    @patch("app.providers.services.get_media_metadata")
    def test_home_view_htmx_load_more(self, mock_get_media_metadata):
        """Test the HTMX load more functionality."""
        mock_get_media_metadata.return_value = {
            "title": "Test TV Show",
            "image": "http://example.com/image.jpg",
            "season/1": {
                "episodes": [{"id": 1}, {"id": 2}, {"id": 3}],  # 3 episodes
            },
            "related": {
                "seasons": [
                    {"season_number": 1, "image": "http://example.com/image.jpg"},
                ],  # Only one season
            },
        }

        for i in range(6, 20):  # Create 14 more TV shows (we already have 1)
            season_item = Item.objects.create(
                media_id=str(i),
                source=Sources.TMDB.value,
                media_type=MediaTypes.SEASON.value,
                title=f"Test TV Show {i}",
                image="http://example.com/image.jpg",
                season_number=1,
            )
            season = Season.objects.create(
                item=season_item,
                user=self.user,
                status=Status.IN_PROGRESS.value,
            )

            episode_item = Item.objects.create(
                media_id=str(i),
                source=Sources.TMDB.value,
                media_type=MediaTypes.EPISODE.value,
                title=f"Test TV Show {i}",
                image="http://example.com/image.jpg",
                season_number=1,
                episode_number=1,
            )
            Episode.objects.create(
                item=episode_item,
                related_season=season,
                end_date=timezone.now(),
            )

        # Now test the load more functionality
        response = self.client.get(
            reverse("home") + "?load_media_type=season", headers={"hx-request": "true"}
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "app/components/home_grid.html")

        self.assertIn("media_list", response.context)
        self.assertEqual(response.context["home_status"], Status.IN_PROGRESS.value)

        self.assertIn("items", response.context["media_list"])
        self.assertIn("total", response.context["media_list"])

        # Since we're loading more (items after the first 14),
        # we should have at least 1 item in the response
        self.assertEqual(len(response.context["media_list"]["items"]), 1)
        self.assertEqual(
            response.context["media_list"]["total"],
            15,
        )  # 15 TV shows total

    def test_home_view_htmx_load_more_for_planning(self):
        """Test the HTMX load more functionality for planning media."""
        self.user.show_all_home_items = True
        self.user.save(update_fields=["show_all_home_items"])

        for i in range(1, 16):
            movie_item = Item.objects.create(
                media_id=f"planning-{i}",
                source=Sources.TMDB.value,
                media_type=MediaTypes.MOVIE.value,
                title=f"Planned Movie {i}",
                image="http://example.com/image.jpg",
            )
            Movie.objects.create(
                item=movie_item,
                user=self.user,
                status=Status.PLANNING.value,
            )

        home_response = self.client.get(reverse("home"))

        planning_section = next(
            section
            for section in home_response.context["home_sections"]
            if section["key"] == Status.PLANNING.value
        )
        self.assertEqual(
            len(planning_section["media_types"][MediaTypes.MOVIE.value]["items"]),
            16,
        )
        self.assertNotContains(home_response, "Load all (16)")

        self.user.show_all_home_items = False
        self.user.save(update_fields=["show_all_home_items"])
        home_response = self.client.get(reverse("home"))

        self.assertContains(home_response, "Load all (16)")
        self.assertContains(home_response, "hx-on::after-request=")
        self.assertNotContains(home_response, 'hx-on:click="this.remove()"')

        response = self.client.get(
            reverse("home")
            + (
                f"?load_status={Status.PLANNING.value}"
                f"&load_media_type={MediaTypes.MOVIE.value}"
            ),
            headers={"hx-request": "true"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "app/components/home_grid.html")
        self.assertEqual(response.context["home_status"], Status.PLANNING.value)
        self.assertIn("media_list", response.context)
        self.assertEqual(len(response.context["media_list"]["items"]), 2)
        self.assertEqual(response.context["media_list"]["total"], 16)


class HomeMediaTypeOrderTests(TestCase):
    """Test that the home media-type rows honor the user's saved order."""

    def setUp(self):
        """Create a user (all media types enabled by default)."""
        credentials = {"username": "ordertest", "password": "12345"}
        self.user = get_user_model().objects.create_user(**credentials)

    def test_default_order_is_enum_order(self):
        """With no saved order, TV is excluded and season leads the enum order."""
        result = BasicMedia.objects._get_media_types_to_process(self.user, None)
        self.assertNotIn(MediaTypes.TV.value, result)
        self.assertEqual(result[0], MediaTypes.SEASON.value)

    def test_saved_order_moves_type_to_front(self):
        """A saved order puts the chosen type first, others keep enum order."""
        self.user.home_media_order = MediaTypes.GAME.value
        self.user.save()
        result = BasicMedia.objects._get_media_types_to_process(self.user, None)
        self.assertEqual(result[0], MediaTypes.GAME.value)
        self.assertNotIn(MediaTypes.TV.value, result)


class HomeCustomOrderTests(TestCase):
    """Test the Custom home sort and its arrange editor."""

    def setUp(self):
        """Create a user with three planned movies, newest first by creation."""
        credentials = {"username": "customorder", "password": "12345"}
        self.user = get_user_model().objects.create_user(**credentials)
        self.user.home_sort = HomeSortChoices.CUSTOM
        self.user.save(update_fields=["home_sort"])
        self.client.login(**credentials)
        patcher = patch(
            "app.providers.services.get_media_metadata",
            return_value={
                "title": "Test",
                "image": "http://example.com/image.jpg",
                "max_progress": 1,
                "details": {"seasons": 1},
                "related": {"seasons": [{"season_number": 1, "image": ""}]},
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)

        self.movies = {}
        for media_id in ("1", "2", "3"):
            item = Item.objects.create(
                media_id=media_id,
                source=Sources.TMDB.value,
                media_type=MediaTypes.MOVIE.value,
                title=f"Movie {media_id}",
                image="http://example.com/image.jpg",
            )
            self.movies[media_id] = Movie.objects.create(
                item=item,
                user=self.user,
                status=Status.PLANNING.value,
            )

    def _planning_titles(self, response):
        section = next(
            section
            for section in response.context["home_sections"]
            if section["key"] == Status.PLANNING.value
        )
        items = section["media_types"][MediaTypes.MOVIE.value]["items"]
        return [media.item.title for media in items]

    def test_custom_is_a_valid_home_sort(self):
        """Choosing Custom from the dropdown saves it."""
        self.user.home_sort = HomeSortChoices.UPCOMING
        self.user.save(update_fields=["home_sort"])

        response = self.client.get(reverse("home") + "?sort=custom")

        self.assertEqual(response.context["current_sort"], "custom")
        self.user.refresh_from_db()
        self.assertEqual(self.user.home_sort, HomeSortChoices.CUSTOM)
        self.assertContains(response, "?reorder=1")

    def test_saved_order_is_followed_and_new_titles_lead(self):
        """Arranged titles keep their order; unarranged ones come first."""
        self.user.set_home_custom_order(
            Status.PLANNING.value,
            MediaTypes.MOVIE.value,
            ["tmdb:1", "tmdb:2"],
        )

        response = self.client.get(reverse("home"))

        self.assertEqual(
            self._planning_titles(response),
            ["Movie 3", "Movie 1", "Movie 2"],
        )

    def test_order_is_kept_per_status(self):
        """An in-progress order does not rearrange the planning row."""
        self.user.set_home_custom_order(
            Status.IN_PROGRESS.value,
            MediaTypes.MOVIE.value,
            ["tmdb:1", "tmdb:2", "tmdb:3"],
        )
        self.user.set_home_custom_order(
            Status.PLANNING.value,
            MediaTypes.MOVIE.value,
            ["tmdb:3", "tmdb:2", "tmdb:1"],
        )

        response = self.client.get(reverse("home"))

        self.assertEqual(
            self._planning_titles(response),
            ["Movie 3", "Movie 2", "Movie 1"],
        )

    def test_home_order_saves_a_row(self):
        """The editor's save replaces one row and leaves the others alone."""
        self.user.set_home_custom_order(
            Status.IN_PROGRESS.value,
            MediaTypes.ANIME.value,
            ["mal:5"],
        )

        response = self.client.post(
            reverse("home_order"),
            {
                "status": Status.PLANNING.value,
                "media_type": MediaTypes.MOVIE.value,
                "order": json.dumps(["tmdb:2", "tmdb:3", "tmdb:1", "tmdb:2"]),
            },
        )

        self.assertEqual(response.status_code, 204)
        self.user.refresh_from_db()
        self.assertEqual(
            self.user.home_custom_order,
            {
                Status.IN_PROGRESS.value: {MediaTypes.ANIME.value: ["mal:5"]},
                Status.PLANNING.value: {
                    MediaTypes.MOVIE.value: ["tmdb:2", "tmdb:3", "tmdb:1"],
                },
            },
        )
        self.assertEqual(
            self._planning_titles(self.client.get(reverse("home"))),
            ["Movie 2", "Movie 3", "Movie 1"],
        )

    def test_home_order_rejects_bad_rows(self):
        """Unknown statuses or media types are refused and nothing is saved."""
        for data in (
            {"status": "dropped", "media_type": MediaTypes.MOVIE.value},
            {"status": Status.PLANNING.value, "media_type": "nope"},
            {
                "status": Status.PLANNING.value,
                "media_type": MediaTypes.MOVIE.value,
                "order": json.dumps(["x" * 201]),
            },
            {
                "status": Status.PLANNING.value,
                "media_type": MediaTypes.MOVIE.value,
                "order": "not json",
            },
            {
                "status": Status.PLANNING.value,
                "media_type": MediaTypes.MOVIE.value,
                "order": json.dumps({"tmdb:1": 0}),
            },
            {
                "status": Status.PLANNING.value,
                "media_type": MediaTypes.MOVIE.value,
                "order": json.dumps([1, 2]),
            },
            {"status": Status.PLANNING.value, "media_type": MediaTypes.MOVIE.value},
        ):
            response = self.client.post(reverse("home_order"), data)
            self.assertEqual(response.status_code, 400)

        self.user.refresh_from_db()
        self.assertEqual(self.user.home_custom_order, {})

    def test_home_order_saves_a_row_over_django_field_limit(self):
        """A row bigger than DATA_UPLOAD_MAX_NUMBER_FIELDS (1000) still saves."""
        keys = [f"tmdb:{number}" for number in range(1500)]

        response = self.client.post(
            reverse("home_order"),
            {
                "status": Status.PLANNING.value,
                "media_type": MediaTypes.MOVIE.value,
                "order": json.dumps(keys),
            },
        )

        self.assertEqual(response.status_code, 204)
        self.user.refresh_from_db()
        self.assertEqual(
            self.user.get_home_custom_order(
                Status.PLANNING.value,
                MediaTypes.MOVIE.value,
            ),
            keys,
        )

    def test_home_order_needs_post(self):
        """The save endpoint does not answer GET."""
        response = self.client.get(reverse("home_order"))

        self.assertEqual(response.status_code, 405)

    def test_arrange_mode_lists_every_title_with_controls(self):
        """The editor shows every title, with controls, and no load button."""
        for media_id in range(4, 20):
            item = Item.objects.create(
                media_id=str(media_id),
                source=Sources.TMDB.value,
                media_type=MediaTypes.MOVIE.value,
                title=f"Movie {media_id}",
                image="http://example.com/image.jpg",
            )
            Movie.objects.create(
                item=item,
                user=self.user,
                status=Status.PLANNING.value,
            )

        response = self.client.get(reverse("home") + "?reorder=1")

        self.assertTrue(response.context["reordering"])
        self.assertEqual(len(self._planning_titles(response)), 19)
        self.assertNotContains(response, "Load all")
        self.assertContains(response, "data-reorder-row", count=1)
        self.assertContains(response, 'data-reorder-key="tmdb:1"', count=1)
        self.assertContains(response, "data-reorder-grip", count=19)
        self.assertContains(response, "js/homeReorder.js")
        # Arranging drags titles, so pull-to-refresh stays off.
        self.assertNotContains(response, "js/homePullRefresh.js")
        self.assertNotContains(response, "data-home-refresh")

        normal = self.client.get(reverse("home"))
        self.assertFalse(normal.context["reordering"])
        self.assertContains(normal, "Load all (19)")
        self.assertNotContains(normal, "data-reorder-grip")
        self.assertContains(normal, "js/homePullRefresh.js")
        self.assertContains(normal, f'data-home-url="{reverse("home")}"')
        # The gesture's one-tap twin (WCAG 2.5.1 Pointer Gestures).
        self.assertContains(normal, 'aria-label="Refresh home"')

    def test_arrange_mode_needs_custom_sort(self):
        """?reorder=1 under another sort just shows the normal home page."""
        self.user.home_sort = HomeSortChoices.TITLE
        self.user.save(update_fields=["home_sort"])

        response = self.client.get(reverse("home") + "?reorder=1")

        self.assertFalse(response.context["reordering"])
        self.assertNotContains(response, "data-reorder-grip")
        self.assertNotContains(response, "?reorder=1")

    def test_arrange_mode_shows_titles_aired_only_hides(self):
        """A caught-up show hidden by Aired only can still be arranged."""
        season_item = Item.objects.create(
            media_id="1668",
            source=Sources.TMDB.value,
            media_type=MediaTypes.SEASON.value,
            title="Caught Up Show",
            image="http://example.com/image.jpg",
            season_number=1,
        )
        season = Season.objects.create(
            item=season_item,
            user=self.user,
            status=Status.IN_PROGRESS.value,
        )
        Event.objects.create(
            item=season_item,
            content_number=1,
            datetime=timezone.now() + timezone.timedelta(days=3),
        )
        self.user.home_aired_only = True
        self.user.save(update_fields=["home_aired_only"])

        normal = BasicMedia.objects.get_home_status(
            user=self.user,
            status=Status.IN_PROGRESS.value,
            sort_by=HomeSortChoices.CUSTOM,
            items_limit=None,
        )
        arranging = BasicMedia.objects.get_home_status(
            user=self.user,
            status=Status.IN_PROGRESS.value,
            sort_by=HomeSortChoices.CUSTOM,
            items_limit=None,
            include_hidden=True,
        )

        self.assertNotIn(MediaTypes.SEASON.value, normal)
        self.assertEqual(
            [media.id for media in arranging[MediaTypes.SEASON.value]["items"]],
            [season.id],
        )

    def test_season_key_is_the_show(self):
        """A season keys on its show, so the slot survives the next season."""
        season_item = Item.objects.create(
            media_id="1668",
            source=Sources.TMDB.value,
            media_type=MediaTypes.SEASON.value,
            title="Show",
            season_number=2,
        )

        self.assertEqual(season_item.home_order_key, "tmdb:1668")
