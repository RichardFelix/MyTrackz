from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase


class ProjectLinkTests(SimpleTestCase):
    """Help and bug-report links should lead to MyTrackz, not to Yamtrack."""

    def test_templates_do_not_link_to_the_original_project(self):
        """No template should send users to the upstream repository."""
        templates = Path(settings.BASE_DIR) / "templates"
        linking = [
            str(path.relative_to(templates))
            for path in templates.rglob("*.html")
            if "github.com/fuzzygrim" in path.read_text(encoding="utf-8").lower()
        ]

        self.assertEqual(linking, [])
