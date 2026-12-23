"""Optional browser regression: run with Python Playwright and installed Chromium.

Uses an in-memory API and terminal stub; no agent requests or live sessions.
"""
import json
import os
from pathlib import Path
import unittest

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
PARENT = "assistant-agent--codex--0123abcd"
CHILD = "assistant-agent--codex--deadbeef"


class ExplorationsBrowserTest(unittest.TestCase):
    def test_desktop_and_mobile(self):
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.environ.get("CHROMIUM_PATH"))
            for width in (1440, 390):
                with self.subTest(width=width):
                    page = browser.new_page(viewport={"width": width, "height": 850 if width > 1100 else 600})
                    sessions = [{"name": PARENT, "agent": "codex", "title": "Main plan", "created": 1}]
                    sends = []
                    terminal_loads = []
                    errors = []
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    page.on("dialog", lambda dialog: dialog.accept())

                    def route(request):
                        url = request.request.url
                        path = url.split("test.local", 1)[1]
                        if path == "/assistant/":
                            body = (ROOT / "main.html").read_text().replace("{{ subdomain }}", "/assistant")
                            request.fulfill(body=body, content_type="text/html")
                        elif "/static/" in path:
                            name = path.rsplit("/", 1)[1]
                            file = ROOT / name if name.startswith("assistant.") else ROOT.parent / "shared" / name
                            request.fulfill(body=file.read_text(), content_type="text/css" if name.endswith("css") else "application/javascript")
                        elif "/terminal/" in path:
                            terminal_loads.append(path)
                            request.fulfill(body="<p>Terminal conversation</p>", content_type="text/html")
                        elif path.endswith("/config"):
                            request.fulfill(json={"agents": ["claude", "codex"], "csrf": "test"})
                        elif path.endswith("/status"):
                            request.fulfill(json={"present": False})
                        elif path.endswith("/sessions"):
                            request.fulfill(json=sessions)
                        elif path.endswith("/fork"):
                            topic = request.request.post_data_json["topic"]
                            sessions.append({"name": CHILD, "agent": "codex", "title": topic, "parent": PARENT,
                                             "fork_state": "ready", "created": 2})
                            request.fulfill(json={"name": CHILD})
                        elif path.endswith("/send"):
                            sends.append(request.request.post_data_json)
                            request.fulfill(status=204)
                        elif path.endswith("/keep"):
                            sessions[-1]["parent"] = ""
                            request.fulfill(status=204)
                        elif request.request.method == "DELETE":
                            sessions[:] = [s for s in sessions if s["name"] != path.rsplit("/", 1)[1]]
                            request.fulfill(status=204)
                        else:
                            request.fulfill(status=404)

                    page.route("https://test.local/**", route)
                    page.goto("https://test.local/assistant/")
                    page.get_by_role("button", name="Main plan", exact=False).first.click()
                    parent_input = page.locator(".conversation-view").first.locator("textarea")
                    parent_input.fill("Existing draft")
                    page.get_by_role("button", name="Explore separately").click()
                    page.get_by_role("dialog").get_by_role("textbox").fill("Costs")
                    page.get_by_role("button", name="Start exploration", exact=True).click()
                    page.get_by_role("button", name="← Main conversation", exact=True).wait_for()
                    self.assertEqual(page.locator(".conversation-view:visible").count(), 2 if width > 1100 else 1)
                    if width < 700:
                        toolbar = page.locator(".conversation-view").last.locator(".conversation-toolbar")
                        self.assertLessEqual(toolbar.bounding_box()["height"], 52)
                        self.assertGreaterEqual(page.locator(".conversation-view").last.locator("iframe").bounding_box()["height"], 300)
                    if width > 1100:
                        context = page.locator(".parent-context")
                        context.evaluate("node => node.style.width = '320px'")
                        self.assertEqual(round(context.bounding_box()["width"]), 320)
                    child_input = page.locator(".conversation-view").last.locator("textarea")
                    child_input.fill("Child draft")
                    page.get_by_role("button", name="← Main conversation", exact=True).click()
                    self.assertEqual(parent_input.input_value(), "Existing draft")
                    if width > 1100:
                        self.assertGreater(page.locator(".conversation-view").first.bounding_box()["width"], 320)
                    page.locator(".list .exploration .open").click()
                    self.assertEqual(child_input.input_value(), "Child draft")
                    if width < 700:
                        page.get_by_role("button", name="Exploration actions", exact=True).click()
                        page.wait_for_timeout(3200)  # Session polling must not dismiss the menu.
                    page.get_by_role("button", name="Bring back takeaway", exact=True).click()
                    page.get_by_role("dialog").get_by_role("textbox").fill("Choose option B.")
                    page.get_by_role("button", name="Add to main draft", exact=True).click()
                    self.assertEqual(parent_input.input_value(), 'Existing draft\n\nTakeaway from “Costs”:\nChoose option B.')
                    self.assertEqual(sends, [])
                    self.assertEqual(len(terminal_loads), 2, "Navigation must not reload the parent terminal")
                    page.locator(".list .exploration .open").click()
                    if width < 700:
                        page.get_by_role("button", name="Exploration actions", exact=True).click()
                    page.get_by_role("button", name="Keep as conversation", exact=True).click()
                    page.get_by_role("button", name="Explore separately", exact=True).wait_for()
                    self.assertEqual(page.locator(".list .exploration").count(), 0)
                    self.assertEqual(errors, [])
                    page.close()
            browser.close()


if __name__ == "__main__":
    unittest.main()
