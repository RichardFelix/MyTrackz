from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from app.models import UserMessage, UserMessageLevel
from app.views import NOTIFICATIONS_PAGE_SIZE


class PersistentUserMessageViewTests(TestCase):
    """Test persistent user message rendering and acknowledgement."""

    def setUp(self):
        """Create a user and log in."""
        self.credentials = {"username": "test", "password": "12345"}
        self.user = get_user_model().objects.create_user(**self.credentials)
        self.client.login(**self.credentials)

    def _create(self, message, **kwargs):
        """Create a saved notification for the logged-in user."""
        return UserMessage.objects.create(
            **{"user": self.user, "message": message, **kwargs},
        )

    def test_home_announces_unread_without_showing_them(self):
        """Home should link to unread notifications, not pop them up."""
        self._create("Persistent warning", level=UserMessageLevel.WARNING)

        response = self.client.get(reverse("home"))

        self.assertContains(response, "You have 1 new alert<")
        self.assertContains(response, reverse("notification_center"))
        self.assertNotContains(response, "Persistent warning")
        self.assertIsNone(UserMessage.objects.get().shown_at)

    def test_home_has_no_notice_when_all_read(self):
        """Read notifications should not be announced on home."""
        self._create("Old", shown_at=timezone.now())

        response = self.client.get(reverse("home"))

        self.assertNotContains(response, "new alert")

    def test_notification_center_lists_own_messages(self):
        """The page lists read and unread rows, and only unread get marked."""
        read = self._create("Already read", shown_at=timezone.now())
        unread = self._create("Still unread")
        other = get_user_model().objects.create_user(username="other")
        self._create("Not yours", user=other)

        response = self.client.get(reverse("notification_center"))

        self.assertEqual(
            list(response.context["notifications"]),
            [unread, read],
        )
        self.assertNotContains(response, "Not yours")
        self.assertContains(response, f'name="message_ids" value="{unread.id}"')
        self.assertNotContains(response, f'name="message_ids" value="{read.id}"')

    def test_notification_center_only_reads_the_page_shown(self):
        """Unread rows on later pages should stay unread until opened."""
        first = self._create("First")
        for number in range(NOTIFICATIONS_PAGE_SIZE):
            self._create(f"Message {number}")

        response = self.client.get(reverse("notification_center"))
        self.assertNotIn(first.id, response.context["unread_ids"])

        response = self.client.get(reverse("notification_center"), {"page": 2})
        self.assertEqual(response.context["unread_ids"], [first.id])

    def test_notification_center_empty(self):
        """An empty page should say so."""
        response = self.client.get(reverse("notification_center"))

        self.assertContains(response, "No alerts yet")

    def test_dismiss_marks_all_read_but_keeps_them(self):
        """Dismiss on home should clear the notice, not the history."""
        self._create("First")
        self._create("Second")

        response = self.client.post(reverse("dismiss_notifications"))

        self.assertEqual(response.context["unread_notification_count"], 0)
        self.assertEqual(UserMessage.objects.count(), 2)

    def test_clear_deletes_only_own_and_already_listed(self):
        """Clear should spare other users and rows newer than the open page."""
        other = get_user_model().objects.create_user(username="other")
        theirs = self._create("Not yours", user=other)
        self._create("First")
        self._create("Second")
        response = self.client.get(reverse("notification_center"))
        self.assertContains(response, "Clear alerts")
        newer = self._create("Arrived later")

        response = self.client.post(
            reverse("clear_notifications"),
            {"up_to": response.context["newest_id"]},
        )

        self.assertRedirects(response, reverse("notification_center"))
        self.assertCountEqual(UserMessage.objects.all(), [theirs, newer])

    def test_clear_requires_a_valid_id(self):
        """A missing id should not delete anything."""
        self._create("First")

        response = self.client.post(reverse("clear_notifications"))

        self.assertEqual(response.status_code, 400)
        self.assertEqual(UserMessage.objects.count(), 1)

    def test_cannot_mark_another_users_message(self):
        """Posting someone else's id should leave it unread."""
        other = get_user_model().objects.create_user(username="other")
        message = self._create("Not yours", user=other)

        self.client.post(
            reverse("mark_user_messages_shown"),
            {"message_ids": [message.id]},
        )

        message.refresh_from_db()
        self.assertIsNone(message.shown_at)

    def test_mark_user_messages_shown(self):
        """Posting to the mark-shown endpoint should timestamp only posted rows."""
        first_message = UserMessage.objects.create(
            user=self.user,
            level=UserMessageLevel.INFO,
            message="First message",
        )
        second_message = UserMessage.objects.create(
            user=self.user,
            level=UserMessageLevel.SUCCESS,
            message="Second message",
        )
        third_message = UserMessage.objects.create(
            user=self.user,
            level=UserMessageLevel.WARNING,
            message="Third message",
        )

        response = self.client.post(
            reverse("mark_user_messages_shown"),
            {"message_ids": [first_message.id, second_message.id]},
        )

        self.assertContains(response, "[data-unread-badge]")
        self.assertEqual(response.context["unread_notification_count"], 1)

        first_message.refresh_from_db()
        second_message.refresh_from_db()
        third_message.refresh_from_db()

        self.assertIsNotNone(first_message.shown_at)
        self.assertIsNotNone(second_message.shown_at)
        self.assertIsNone(third_message.shown_at)
