import datetime
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from app.models import (
    TV,
    Anime,
    Episode,
    Item,
    MediaTypes,
    Movie,
    Season,
    Sources,
    Status,
    UserMessage,
    UserMessageLevel,
)
from events.models import Event
from users.models import HomeLayoutChoices


class ProgressEditSeason(TestCase):
    """Test for editing a season progress through views."""

    def setUp(self):
        """Prepare the database with a season and an episode."""
        self.credentials = {"username": "test", "password": "12345"}
        self.user = get_user_model().objects.create_user(**self.credentials)
        self.client.login(**self.credentials)

        self.item_season = Item.objects.create(
            media_id="1668",
            source=Sources.TMDB.value,
            media_type=MediaTypes.SEASON.value,
            title="Friends",
            image="http://example.com/image.jpg",
            season_number=1,
        )
        tv_item = Item.objects.create(
            media_id="1668",
            source=Sources.TMDB.value,
            media_type=MediaTypes.TV.value,
            title="Friends",
            image="http://example.com/image.jpg",
        )
        tv = TV(
            item=tv_item,
            user=self.user,
            status=Status.IN_PROGRESS.value,
        )
        TV.save_base(tv)
        self.season = Season.objects.create(
            item=self.item_season,
            user=self.user,
            related_tv=tv,
            status=Status.IN_PROGRESS.value,
        )

        item_ep = Item.objects.create(
            media_id="1668",
            source=Sources.TMDB.value,
            media_type=MediaTypes.EPISODE.value,
            title="Friends",
            image="http://example.com/image.jpg",
            season_number=1,
            episode_number=1,
        )
        episode = Episode(
            item=item_ep,
            related_season=self.season,
            end_date=datetime.datetime(2023, 6, 1, 0, 0, tzinfo=datetime.UTC),
        )
        Episode.save_base(episode)

    @patch("app.models.providers.services.get_media_metadata")
    def test_progress_increase(self, mock_get_metadata):
        """Test the increase of progress for a season."""
        episodes = [
            {
                "episode_number": episode_number,
                "image": f"episode-{episode_number}.jpg",
                "air_date": datetime.datetime(
                    2020,
                    1,
                    episode_number,
                    tzinfo=datetime.UTC,
                ),
            }
            for episode_number in (1, 2)
        ]
        mock_get_metadata.return_value = {
            "episodes": episodes,
            "season/1": {"episodes": episodes},
            "related": {"seasons": [{"season_number": 1}]},
        }
        self.client.post(
            reverse(
                "progress_edit",
                kwargs={
                    "media_type": MediaTypes.SEASON.value,
                    "instance_id": self.season.id,
                },
            ),
            {
                "operation": "increase",
            },
        )

        self.assertEqual(
            Episode.objects.filter(item__media_id="1668").count(),
            2,
        )

        self.assertTrue(
            Episode.objects.filter(
                item__media_id="1668",
                item__episode_number=2,
            ).exists(),
        )

    @patch("app.models.Season.get_episode_item")
    def test_progress_decrease(self, mock_get_episode_item):
        """Test the decrease of progress for a season."""
        mock_get_episode_item.return_value = Item.objects.get(
            media_id="1668",
            media_type=MediaTypes.EPISODE.value,
            season_number=1,
            episode_number=1,
        )
        self.client.post(
            reverse(
                "progress_edit",
                kwargs={
                    "media_type": MediaTypes.SEASON.value,
                    "instance_id": self.season.id,
                },
            ),
            {
                "operation": "decrease",
            },
        )

        self.assertEqual(
            Episode.objects.filter(item__media_id="1668").count(),
            0,
        )


class ProgressEditAnime(TestCase):
    """Test for editing an anime progress through views."""

    def setUp(self):
        """Prepare the database with an anime."""
        metadata_patcher = patch(
            "app.providers.services.get_media_metadata",
            return_value={"max_progress": 26},
        )
        metadata_patcher.start()
        self.addCleanup(metadata_patcher.stop)
        self.credentials = {"username": "test", "password": "12345"}
        self.external_credentials = {"username": "test2", "password": "12345"}
        self.user = get_user_model().objects.create_user(**self.credentials)
        self.external_user = get_user_model().objects.create_user(
            **self.external_credentials
        )
        self.client.login(**self.credentials)

        self.item = Item.objects.create(
            media_id="1",
            source=Sources.MAL.value,
            media_type=MediaTypes.ANIME.value,
            title="Cowboy Bebop",
            image="http://example.com/image.jpg",
        )
        self.anime = Anime.objects.create(
            item=self.item,
            user=self.user,
            status=Status.IN_PROGRESS.value,
            progress=2,
        )

    def test_progress_increase(self):
        """Test the increase of progress for an anime."""
        self.client.post(
            reverse(
                "progress_edit",
                kwargs={
                    "media_type": MediaTypes.ANIME.value,
                    "instance_id": self.anime.id,
                },
            ),
            {
                "operation": "increase",
            },
        )

        self.assertEqual(Anime.objects.get(item__media_id="1").progress, 3)

    def test_progress_decrease(self):
        """Test the decrease of progress for an anime."""
        self.client.post(
            reverse(
                "progress_edit",
                kwargs={
                    "media_type": MediaTypes.ANIME.value,
                    "instance_id": self.anime.id,
                },
            ),
            {
                "operation": "decrease",
            },
        )

        self.assertEqual(Anime.objects.get(item__media_id="1").progress, 1)

    def test_progress_edit_keeps_max_progress(self):
        """The re-rendered pill keeps showing "x / max" after a progress edit.

        max_progress is an ad-hoc annotation, so the progress_edit view must
        return an instance that has it, else the "/ max" text and the next-episode
        checkmark's disabled state silently disappear on the HTMX swap.
        """
        Event.objects.create(
            item=self.item,
            content_number=26,
            datetime=datetime.datetime(2023, 6, 1, 0, 0, tzinfo=datetime.UTC),
        )
        self.user.colored_grid_progress_buttons = True
        self.user.save(update_fields=["colored_grid_progress_buttons"])

        response = self.client.post(
            reverse(
                "progress_edit",
                kwargs={
                    "media_type": MediaTypes.ANIME.value,
                    "instance_id": self.anime.id,
                },
            ),
            {
                "operation": "increase",
            },
        )

        self.assertContains(response, "/ 26")
        self.assertContains(response, "bg-red-600")
        self.assertContains(response, 'aria-label="Mark next episode watched"')

    def test_progress_edit_can_render_neutral_grid_buttons(self):
        """The grid color preference restores the original neutral controls."""
        self.user.colored_grid_progress_buttons = False
        self.user.save(update_fields=["colored_grid_progress_buttons"])

        response = self.client.post(
            reverse(
                "progress_edit",
                kwargs={
                    "media_type": MediaTypes.ANIME.value,
                    "instance_id": self.anime.id,
                },
            ),
            {"operation": "increase"},
        )

        self.assertNotContains(response, "bg-red-600")
        self.assertNotContains(response, "bg-emerald-600")
        self.assertContains(response, "hover:bg-indigo-600", count=2)
        self.assertContains(response, 'aria-label="Mark next episode watched"')

    def test_compact_home_progress_rerenders_list_item(self):
        """Compact home actions update the row without a full page reload."""
        response = self.client.post(
            reverse(
                "progress_edit",
                kwargs={
                    "media_type": MediaTypes.ANIME.value,
                    "instance_id": self.anime.id,
                },
            ),
            {"operation": "increase", "home_layout": "list"},
        )

        self.assertTemplateUsed(response, "app/components/home_list_item.html")
        self.assertContains(response, "data-home-list-item")
        self.assertContains(response, "Next episode 4")

    def test_aired_only_refreshes_section_when_user_catches_up(self):
        """Catching up refreshes the section and schedules its next episode."""
        now = datetime.datetime.now(datetime.UTC)
        self.user.home_aired_only = True
        self.user.save(update_fields=["home_aired_only"])
        Event.objects.create(
            item=self.item,
            content_number=3,
            datetime=now - datetime.timedelta(days=1),
        )
        Event.objects.create(
            item=self.item,
            content_number=4,
            datetime=now + datetime.timedelta(days=1),
        )

        response = self.client.post(
            reverse(
                "progress_edit",
                kwargs={
                    "media_type": MediaTypes.ANIME.value,
                    "instance_id": self.anime.id,
                },
            ),
            {"operation": "increase", "home_layout": "list"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "app/components/home_section_update.html")
        self.assertEqual(response.headers["HX-Retarget"], "#in-progress")
        self.assertEqual(response.headers["HX-Reswap"], "outerHTML")
        self.assertNotContains(response, "data-home-list-item")
        self.assertContains(
            response,
            'data-next-home-air-datetime="',
        )

    def test_aired_only_grid_refreshes_section_when_user_catches_up(self):
        """Grid progress also refreshes and schedules the complete section."""
        now = datetime.datetime.now(datetime.UTC)
        self.user.home_aired_only = True
        self.user.save(update_fields=["home_aired_only"])
        Event.objects.create(
            item=self.item,
            content_number=3,
            datetime=now - datetime.timedelta(days=1),
        )
        Event.objects.create(
            item=self.item,
            content_number=4,
            datetime=now + datetime.timedelta(days=1),
        )

        response = self.client.post(
            reverse(
                "progress_edit",
                kwargs={
                    "media_type": MediaTypes.ANIME.value,
                    "instance_id": self.anime.id,
                },
            ),
            {"operation": "increase", "home_section": "1"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "app/components/home_section_update.html")
        self.assertEqual(response.headers["HX-Retarget"], "#in-progress")
        self.assertEqual(response.headers["HX-Reswap"], "outerHTML")
        self.assertNotContains(response, "progress-anime")
        self.assertContains(response, 'data-next-home-air-datetime="')

    def test_cannot_edit_another_users_progress(self):
        """Test users cannot edit another user's media progress by instance ID."""
        item = Item.objects.create(
            media_id="2",
            source=Sources.MAL.value,
            media_type=MediaTypes.ANIME.value,
            title="Samurai Champloo",
            image="http://example.com/image.jpg",
        )
        anime = Anime(
            item=item,
            user=self.external_user,
            status=Status.IN_PROGRESS.value,
            progress=2,
        )
        Anime.save_base(anime)

        response = self.client.post(
            reverse(
                "progress_edit",
                kwargs={
                    "media_type": MediaTypes.ANIME.value,
                    "instance_id": anime.id,
                },
            ),
            {"operation": "increase"},
        )

        self.assertEqual(response.status_code, 404)
        anime.refresh_from_db()
        self.assertEqual(anime.progress, 2)


class ProgressEditPersistentMessages(TestCase):
    """Test HTMX progress edits that create persistent user messages."""

    def setUp(self):
        """Prepare a tracked season that completes on the next episode."""
        self.credentials = {"username": "test", "password": "12345"}
        self.user = get_user_model().objects.create_user(**self.credentials)
        self.user.home_layout = HomeLayoutChoices.LIST
        self.user.save(update_fields=["home_layout"])
        self.client.login(**self.credentials)

        tv_item = Item.objects.create(
            media_id="1668",
            source=Sources.TMDB.value,
            media_type=MediaTypes.TV.value,
            title="Friends",
            image="http://example.com/image.jpg",
        )
        self.tv = TV(
            item=tv_item,
            user=self.user,
            status=Status.IN_PROGRESS.value,
        )
        TV.save_base(self.tv)

        season_item = Item.objects.create(
            media_id="1668",
            source=Sources.TMDB.value,
            media_type=MediaTypes.SEASON.value,
            title="Friends",
            image="http://example.com/image.jpg",
            season_number=1,
        )
        self.season = Season.objects.create(
            item=season_item,
            user=self.user,
            related_tv=self.tv,
            status=Status.IN_PROGRESS.value,
        )

        item_ep = Item.objects.create(
            media_id="1668",
            source=Sources.TMDB.value,
            media_type=MediaTypes.EPISODE.value,
            title="Friends",
            image="http://example.com/image.jpg",
            season_number=1,
            episode_number=1,
        )
        episode = Episode(
            item=item_ep,
            related_season=self.season,
            end_date=datetime.datetime(2023, 6, 1, 0, 0, tzinfo=datetime.UTC),
        )
        Episode.save_base(episode)

    @patch("app.models.providers.services.get_media_metadata")
    def test_completed_season_refreshes_home_section_with_next_season(
        self,
        mock_get_media_metadata,
    ):
        """Finishing a homepage season swaps in the newly activated season."""
        next_season_item = Item.objects.create(
            media_id="1668",
            source=Sources.TMDB.value,
            media_type=MediaTypes.SEASON.value,
            title="Friends",
            image="http://example.com/image.jpg",
            season_number=2,
        )
        next_season = Season.objects.create(
            item=next_season_item,
            user=self.user,
            related_tv=self.tv,
            status=Status.PLANNING.value,
        )
        mock_get_media_metadata.return_value = {
            "episodes": [
                {"episode_number": 1},
                {"episode_number": 2},
            ],
            "season/1": {
                "episodes": [
                    {"episode_number": 1},
                    {"episode_number": 2},
                ],
            },
            "related": {
                "seasons": [
                    {"season_number": 1},
                    {
                        "season_number": 2,
                        "first_air_date": datetime.datetime(
                            2020,
                            1,
                            1,
                            tzinfo=datetime.UTC,
                        ),
                    },
                ],
            },
        }

        response = self.client.post(
            reverse(
                "progress_edit",
                kwargs={
                    "media_type": MediaTypes.SEASON.value,
                    "instance_id": self.season.id,
                },
            ),
            {"operation": "increase", "home_section": "1"},
            headers={"HX-Request": "true"},
        )

        self.season.refresh_from_db()
        next_season.refresh_from_db()
        self.assertEqual(self.season.status, Status.COMPLETED.value)
        self.assertEqual(next_season.status, Status.IN_PROGRESS.value)
        self.assertEqual(response.headers["HX-Retarget"], "#in-progress")
        self.assertEqual(response.headers["HX-Reswap"], "outerHTML")
        self.assertTemplateUsed(response, "app/components/home_section_update.html")
        self.assertTemplateUsed(response, "app/components/home_section.html")
        self.assertContains(response, "[data-unread-badge]")
        self.assertContains(response, f'id="home-list-item-season-{next_season.id}"')
        self.assertNotContains(
            response,
            f'id="home-list-item-season-{self.season.id}"',
        )

    @patch("app.models.providers.services.get_media_metadata")
    def test_completed_season_refresh_preserves_show_all_home_items(
        self,
        mock_get_media_metadata,
    ):
        """A section swap keeps every item visible for show-all users."""
        self.user.show_all_home_items = True
        self.user.save(update_fields=["show_all_home_items"])
        movies = []
        for index in range(15):
            item = Item.objects.create(
                media_id=f"show-all-{index}",
                source=Sources.TMDB.value,
                media_type=MediaTypes.MOVIE.value,
                title=f"Show All Movie {index}",
                image="http://example.com/image.jpg",
            )
            movies.append(
                Movie(
                    item=item,
                    user=self.user,
                    status=Status.IN_PROGRESS.value,
                ),
            )
        Movie.objects.bulk_create(movies)
        mock_get_media_metadata.return_value = {
            "episodes": [
                {"episode_number": 1},
                {"episode_number": 2},
            ],
            "season/1": {
                "episodes": [
                    {"episode_number": 1},
                    {"episode_number": 2},
                ],
            },
            "related": {"seasons": [{"season_number": 1}]},
        }

        response = self.client.post(
            reverse(
                "progress_edit",
                kwargs={
                    "media_type": MediaTypes.SEASON.value,
                    "instance_id": self.season.id,
                },
            ),
            {"operation": "increase", "home_section": "1"},
            headers={"HX-Request": "true"},
        )

        movie_section = response.context["section"]["media_types"][
            MediaTypes.MOVIE.value
        ]
        self.assertEqual(len(movie_section["items"]), 15)
        self.assertNotContains(response, "Load all (15)")

    def test_home_cards_do_not_repeat_unread_badges(self):
        """Cards embed the progress fragment but should not carry its badge swap."""
        self.user.home_layout = "grid"
        self.user.save(update_fields=["home_layout"])

        response = self.client.get(reverse("home"))

        self.assertTemplateUsed(response, "app/components/progress_changer.html")
        self.assertNotContains(response, "hx-swap-oob")

    @patch("app.models.providers.services.get_media_metadata")
    def test_progress_edit_htmx_updates_unread_badges(
        self,
        mock_get_media_metadata,
    ):
        """HTMX progress edits should count new notifications, not pop them up."""
        mock_get_media_metadata.return_value = {
            "episodes": [
                {"episode_number": 1},
                {"episode_number": 2},
            ],
            "season/1": {
                "episodes": [
                    {"episode_number": 1},
                    {"episode_number": 2},
                ],
            },
            "related": {
                "seasons": [{"season_number": 1}],
            },
        }

        response = self.client.post(
            reverse(
                "progress_edit",
                kwargs={
                    "media_type": MediaTypes.SEASON.value,
                    "instance_id": self.season.id,
                },
            ),
            {"operation": "increase", "home_section": "1"},
            headers={"HX-Request": "true"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "[data-unread-badge]")
        self.assertEqual(response.context["unread_notification_count"], 2)
        self.assertNotContains(response, "was marked as completed automatically.")
        self.assertTrue(
            UserMessage.objects.filter(
                user=self.user,
                level=UserMessageLevel.SUCCESS,
                message="Friends S1 was marked as completed automatically.",
            ).exists(),
        )
        self.assertTrue(
            UserMessage.objects.filter(
                user=self.user,
                level=UserMessageLevel.SUCCESS,
                message="Friends was marked as completed automatically.",
            ).exists(),
        )
