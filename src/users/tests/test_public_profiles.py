from http import HTTPStatus

from django.test import TestCase
from django.urls import reverse

from app.models import Item, MediaTypes, Movie, Sources, Status
from users.models import HomeLayoutChoices, User


class PublicProfileTests(TestCase):
    """Visitors can discover only active, public libraries."""

    @classmethod
    def setUpTestData(cls):
        """Create public, private and inactive accounts."""
        cls.owner = User.objects.create_user(
            username="Reader",
            profile_private=False,
            movie_enabled=True,
            tv_enabled=False,
        )
        User.objects.create_user(username="ReaderHidden")
        User.objects.create_user(
            username="ReaderInactive", profile_private=False, is_active=False
        )

    def test_logged_out_navigation(self):
        """Follow the login page link to a filtered directory and library."""
        directory = reverse("public_profiles")
        self.assertContains(self.client.get(reverse("account_login")), directory)
        response = self.client.get(directory, {"q": "reaD"})
        self.assertContains(response, 'href="/Reader"')
        self.assertNotContains(response, "ReaderHidden")
        self.assertNotContains(response, "ReaderInactive")
        self.assertNotContains(self.client.get(directory, {"q": "other"}), "/Reader")
        profile = self.client.get("/Reader")
        self.assertTemplateUsed(profile, "app/components/sidebar_home.html")
        self.assertContains(profile, 'aria-current="page"')
        self.assertContains(profile, 'href="/Reader#in-progress"')
        self.assertContains(profile, 'href="/Reader#planning"')
        self.assertContains(profile, 'href="/Reader/movie"')
        self.assertNotContains(profile, 'href="/Reader/tv"')
        self.assertContains(self.client.get("/Reader/movie"), 'href="/Reader"')

    def test_privacy_revokes_links(self):
        """Hide sharing controls and revoke anonymous access after a change."""
        self.client.force_login(self.owner)
        account = reverse("account")
        self.assertContains(
            self.client.get(account), 'data-copy-target="#public-profile-link"'
        )
        self.owner.profile_private = True
        self.owner.save(update_fields=["profile_private"])
        self.assertNotContains(self.client.get(account), "Copy Public Profile Link")
        self.client.logout()
        self.assertNotContains(self.client.get("/profiles/"), "/Reader")
        for name in ("Reader", "ReaderInactive", "ReaderHidden"):
            for path in (f"/{name}", f"/profiles/{name}/", f"/{name}/movie"):
                with self.subTest(path=path):
                    self.assertEqual(self.client.get(path).status_code, 404)

    def test_existing_routes_keep_priority(self):
        """Offer an alternate URL for names that conflict with app routes."""
        User.objects.create_user(username="search", profile_private=False)
        self.assertContains(self.client.get("/profiles/"), 'href="/profiles/search/"')
        self.assertContains(self.client.get("/profiles/search/"), "/search/movie")
        self.assertEqual(self.client.get("/search").status_code, 302)
        self.assertRedirects(self.client.get("/profiles"), "/profiles/")

    def test_shared_home(self):
        """Show the selected library in either layout without editing controls."""
        for index, status in enumerate((Status.IN_PROGRESS, Status.PLANNING)):
            item = Item.objects.create(
                title=f"Shared title {index}",
                media_id=str(index + 1),
                media_type=MediaTypes.MOVIE,
                source=Sources.TMDB,
            )
            Movie.objects.bulk_create(
                [Movie(user=self.owner, item=item, status=status)]
            )
        for layout in HomeLayoutChoices.values:
            self.owner.home_layout = layout
            self.owner.save(update_fields=["home_layout"])
            response = self.client.get("/Reader?reorder=1&sort=custom&aired_only=1")
            self.assertContains(response, ">Home</h1>")
            self.assertContains(response, "Shared title 0")
            self.assertContains(response, "Shared title 1")
            self.assertContains(response, "/Reader/movie?status=Planning")
            self.assertNotContains(response, "homeSwipe({ enabled: true })")
            self.assertNotContains(response, "hx-post=")
            self.assertNotContains(response, "data-reorder-row")
            self.assertEqual(
                b"data-home-list-item" in response.content, layout == "list"
            )
            self.client.force_login(User.objects.get(username="ReaderHidden"))
        saved = User.objects.get(pk=self.owner.pk)
        self.assertEqual(saved.home_sort, self.owner.home_sort)
        self.assertEqual(saved.home_aired_only, self.owner.home_aired_only)

    def test_public_load_all(self):
        """Only allow enabled categories and Home statuses for partial requests."""
        titles = [
            Item(
                title=f"Shared film {index}",
                media_id=str(index + 1),
                media_type=MediaTypes.MOVIE,
                source=Sources.TMDB,
            )
            for index in range(15)
        ]
        Item.objects.bulk_create(titles)
        Movie.objects.bulk_create(
            [
                Movie(user=self.owner, item=item, status=Status.PLANNING)
                for item in titles
            ]
        )
        self.owner.show_all_home_items = False
        self.owner.save(update_fields=["show_all_home_items"])
        self.assertContains(self.client.get("/Reader"), 'hx-get="/Reader?sort=')
        for category, status, expected in (
            ("movie", "Planning", 200),
            ("movie", "Completed", 404),
            ("tv", "Planning", 404),
        ):
            response = self.client.get(
                "/Reader",
                {"load_media_type": category, "load_status": status},
                headers={"HX-Request": "true"},
            )
            self.assertEqual(response.status_code, expected)
            if expected == HTTPStatus.OK:
                self.assertContains(response, "Shared film")
                self.assertContains(response, "/Reader/movie?status=Planning")
                self.assertNotContains(response, "hx-post=")

    def test_owner_library_still_saves_preferences(self):
        """Only profile links use temporary filters in the owner's library."""
        self.client.force_login(self.owner)
        params = {"status": Status.PLANNING, "layout": "table"}
        self.client.get("/Reader/movie", params)
        self.owner.refresh_from_db()
        self.assertEqual(self.owner.movie_status, Status.PLANNING)
        self.assertEqual(self.owner.movie_layout, "table")

    def test_private_switch_blocks_already_open_pages(self):
        """Recheck privacy when a guest loads more from a previously public page."""
        self.assertEqual(self.client.get("/Reader").status_code, HTTPStatus.OK)
        self.owner.profile_private = True
        self.owner.save(update_fields=["profile_private"])
        for path in (
            "/Reader?load_media_type=movie&load_status=Planning",
            "/Reader/movie?from_profile=1&status=Planning",
        ):
            response = self.client.get(path, headers={"HX-Request": "true"})
            self.assertEqual(response.status_code, HTTPStatus.NOT_FOUND)

    def test_private_owner_keeps_shared_link(self):
        """Going private never locks owners out of their own library."""
        self.owner.profile_private = True
        self.owner.save(update_fields=["profile_private"])
        path = "/Reader/movie?from_profile=1&status=Planning"
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(path).status_code, HTTPStatus.OK)
        self.client.force_login(User.objects.get(username="ReaderHidden"))
        self.assertEqual(self.client.get(path).status_code, HTTPStatus.NOT_FOUND)

    def test_public_pages_are_not_indexed(self):
        """Ask search engines to skip every page guests can browse."""
        for path in ("/profiles/", "/Reader", "/profiles/Reader/", "/Reader/movie"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, HTTPStatus.OK)
                self.assertIn("noindex", response["X-Robots-Tag"])

    def test_visiting_another_library(self):
        """Keep both navigation menus on the selected public account."""
        viewer = User.objects.get(username="ReaderHidden")
        self.client.force_login(viewer)
        home = self.client.get(reverse("home"))
        self.assertContains(home, 'href="/profiles/"')
        self.assertContains(home, 'href="/ReaderHidden/movie"')
        self.assertNotContains(home, "Back to My Library")
        for path in ("/Reader", "/Reader/movie"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertContains(response, "Back to My Library")
                self.assertContains(response, 'href="/Reader/movie"', count=2)
                self.assertNotContains(response, 'href="/Reader/tv"')
                self.assertNotContains(response, 'href="/ReaderHidden/movie"')
                self.assertContains(response, 'href="/Reader#planning"')
                self.assertNotContains(response, 'href="/#planning"')
        self.client.logout()
        self.assertNotContains(self.client.get("/Reader"), "Back to My Library")
