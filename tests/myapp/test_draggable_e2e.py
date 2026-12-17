"""
Browser tests for the drag and drop JavaScript of DraggableMPTTAdmin.

Skipped unless Playwright is installed, run them with ``tox -e e2e``.
"""

import os
import unittest

from django.contrib.auth.models import User
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from myapp.models import Person


try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None


@unittest.skipIf(sync_playwright is None, "Playwright is not installed")
class DraggableAdminE2ETests(StaticLiveServerTestCase):
    @classmethod
    def setUpClass(cls):
        # Playwright's sync API runs an event loop in this thread, which makes
        # Django refuse database queries from the test methods.
        os.environ["DJANGO_ALLOW_ASYNC_UNSAFE"] = "true"
        super().setUpClass()
        cls.playwright = sync_playwright().start()
        cls.browser = cls.playwright.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()
        super().tearDownClass()
        del os.environ["DJANGO_ALLOW_ASYNC_UNSAFE"]

    def setUp(self):
        User.objects.create_superuser("admin", "admin@example.com", "password")
        # a
        #   a1
        #   a2
        # b
        # c
        a = Person.objects.create(name="a")
        Person.objects.create(name="a1", parent=a)
        Person.objects.create(name="a2", parent=a)
        Person.objects.create(name="b")
        Person.objects.create(name="c")

        self.context = self.browser.new_context(viewport={"width": 1280, "height": 900})
        self.page = self.context.new_page()
        self.errors = []
        self.page.on("pageerror", lambda error: self.errors.append(error))
        self.move_requests = []
        self.page.on("request", self.record_move_request)

        self.page.goto(f"{self.live_server_url}/admin/login/")
        self.page.fill("#id_username", "admin")
        self.page.fill("#id_password", "password")
        self.page.click("input[type=submit]")
        self.open_changelist()
        # Collapsed by default, show the children.
        self.page.get_by_text("Expand tree").click()

    def tearDown(self):
        self.context.close()
        self.assertEqual(self.errors, [])

    def record_move_request(self, request):
        if request.method == "POST" and "cmd=move_node" in (request.post_data or ""):
            self.move_requests.append(request.post_data)

    def open_changelist(self):
        self.page.goto(f"{self.live_server_url}/admin/myapp/person/")
        self.page.wait_for_selector("#result_list .drag-handle")

    def tree(self):
        return [
            ("  " * person.level) + person.name
            for person in Person.objects.order_by("tree_id", "lft")
        ]

    def row(self, name):
        return self.page.locator("#result_list tbody tr", has_text=name).filter(
            has=self.page.get_by_text(name, exact=True)
        )

    def point(self, name, fraction):
        """A point in the row of ``name``, ``fraction`` down its height."""
        box = self.row(name).bounding_box()
        return box["x"] + box["width"] / 2, box["y"] + box["height"] * fraction

    def start_drag(self, name):
        box = self.row(name).locator(".drag-handle").bounding_box()
        self.page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        self.page.mouse.down()

    def drag(self, name, target, fraction):
        """Drag ``name`` onto ``target`` and wait for the reload."""
        self.start_drag(name)
        self.page.mouse.move(*self.point(target, fraction), steps=5)
        with self.page.expect_navigation():
            self.page.mouse.up()
        self.page.wait_for_selector("#result_list .drag-handle")

    def is_dragging(self):
        return self.page.evaluate(
            "document.body.classList.contains('dragging')"
            " || !!document.getElementById('ghost')"
            " || !!document.getElementById('drag-line')"
        )

    def test_drag_before_into_and_after(self):
        self.drag("c", "a", 0.15)
        self.assertEqual(self.tree(), ["c", "a", "  a1", "  a2", "b"])

        self.drag("b", "a1", 0.5)
        self.assertEqual(self.tree(), ["c", "a", "  a1", "    b", "  a2"])

        self.drag("c", "a2", 0.85)
        self.assertEqual(self.tree(), ["a", "  a1", "    b", "  a2", "  c"])

    def test_click_without_moving_ends_the_drag(self):
        self.start_drag("c")
        self.page.mouse.up()
        self.assertFalse(self.is_dragging())

        # Before, the drag kept going and the next click moved the node.
        self.page.mouse.move(*self.point("a", 0.15), steps=5)
        self.assertFalse(self.is_dragging())
        self.page.mouse.down()
        self.page.mouse.up()
        self.page.wait_for_timeout(300)

        self.assertEqual(self.move_requests, [])
        self.assertEqual(self.tree(), ["a", "  a1", "  a2", "b", "c"])

    def test_drop_on_itself(self):
        self.start_drag("b")
        self.page.mouse.move(*self.point("b", 0.15), steps=5)
        self.assertTrue(self.is_dragging())
        self.page.mouse.up()
        self.assertFalse(self.is_dragging())

        self.page.mouse.move(*self.point("a", 0.15), steps=5)
        self.page.mouse.down()
        self.page.mouse.up()
        self.page.wait_for_timeout(300)
        self.assertEqual(self.move_requests, [])
        self.assertEqual(self.tree(), ["a", "  a1", "  a2", "b", "c"])

    def test_escape_ends_the_drag(self):
        for _ in range(3):
            self.start_drag("c")
            self.page.mouse.move(*self.point("a", 0.15), steps=5)
            self.assertTrue(self.is_dragging())
            self.page.keyboard.press("Escape")
            self.assertFalse(self.is_dragging())
            self.page.mouse.up()
            self.page.mouse.down()
            self.page.mouse.up()

        self.page.wait_for_timeout(300)
        self.assertEqual(self.move_requests, [])
        # One keydown handler, not one per drag.
        self.assertEqual(
            self.page.evaluate(
                "(django.jQuery._data(document.body, 'events') || {}).keydown?.length"
                " || 0"
            ),
            0,
        )

        # Dragging still works afterwards.
        self.drag("c", "a", 0.15)
        self.assertEqual(self.tree(), ["c", "a", "  a1", "  a2", "b"])

    def test_other_body_handlers_survive_a_drag(self):
        self.page.evaluate(
            "window.otherMoves = 0;"
            "django.jQuery('body').on('mousemove', () => window.otherMoves++)"
        )
        self.start_drag("c")
        self.page.mouse.move(*self.point("a", 0.15), steps=5)
        self.page.keyboard.press("Escape")
        self.page.mouse.up()

        before = self.page.evaluate("window.otherMoves")
        self.page.mouse.move(*self.point("b", 0.5), steps=5)
        self.assertGreater(self.page.evaluate("window.otherMoves"), before)
