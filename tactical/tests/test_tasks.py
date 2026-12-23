import asyncio
import json
import os
import tempfile
import threading
import unittest
from datetime import date
from types import SimpleNamespace

from tactical.tasks import TodayTasks, apply_order, p0_tasks_for

TODAY = date.today()


def gtask(task_id, name, due=None, completed=False, notes=""):
    return SimpleNamespace(
        id=task_id,
        name=name,
        due_date=(due or TODAY).isoformat(),
        raw_notes=notes,
        completed=completed,
    )


class FakeManager:
    task_list_id = "list"

    def __init__(self, tasks):
        self.tasks = tasks
        self.completed = []
        self.reopened = []
        self.service = SimpleNamespace(tasks=lambda: self)

    def getTasks(self, date=None, start_date=None, show_completed=False):
        return self.tasks

    def completeTask(self, task_id):
        self.completed.append(task_id)

    # Stands in for service.tasks().patch(...).execute() when reopening.
    def patch(self, tasklist, task, body):
        self.reopened.append((task, body))
        return SimpleNamespace(execute=lambda: None)


class TaskHelpersTest(unittest.TestCase):
    def test_keeps_only_todays_p0(self):
        tasks = [
            gtask("a", "P0: Write", notes="draft"),
            gtask("b", "P1: Read"),
            gtask("c", "P0: Yesterday", due=date(2020, 1, 1)),
            gtask("d", "P0: Done", completed=True),
            gtask("e", "Untimed"),
        ]
        self.assertEqual(
            p0_tasks_for(tasks, TODAY),
            [
                {"id": "a", "title": "Write", "notes": "draft", "completed": False},
                {"id": "d", "title": "Done", "notes": "", "completed": True},
            ],
        )

    def test_saved_order_first_then_new_tasks_in_google_order(self):
        tasks = [{"id": i} for i in "abcd"]
        ordered = apply_order(tasks, ["c", "gone", "a"])
        self.assertEqual([t["id"] for t in ordered], ["c", "a", "b", "d"])


class TacticalAppTest(unittest.TestCase):
    def setUp(self):
        from tactical.daemon import TacticalState, create_flask_app
        from tactical.usage import UsageArchive

        self._tmp = tempfile.TemporaryDirectory()
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self._thread.start()
        root = self._tmp.name
        self.state = asyncio.run_coroutine_threadsafe(
            self._make_state(TacticalState, root), self.loop
        ).result()
        self.manager = FakeManager(
            [gtask("a", "P0: First"), gtask("b", "P0: Second"), gtask("c", "P0: Third")]
        )
        app = create_flask_app(
            self.state,
            "/tactical",
            self.loop,
            UsageArchive(os.path.join(root, "usage")),
            today_tasks=TodayTasks(lambda: self.manager),
        )
        self.client = app.test_client()

    async def _make_state(self, cls, root):
        return cls(
            os.path.join(root, "data.json"),
            os.path.join(root, "data.db"),
            os.path.join(root, "surveys.csv"),
        )

    def tearDown(self):
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join()
        self._tmp.cleanup()

    def test_order_persists_for_the_day(self):
        day = self.client.get("/tactical/api/tasks").get_json()["day"]
        self.assertEqual(day, TODAY.isoformat())
        res = self.client.post(
            "/tactical/api/tasks/order", json={"day": day, "ids": ["c", "a", "b"]}
        )
        self.assertEqual(res.status_code, 200)
        tasks = self.client.get("/tactical/api/tasks").get_json()["tasks"]
        self.assertEqual([t["id"] for t in tasks], ["c", "a", "b"])
        with open(os.path.join(self._tmp.name, "data.json")) as f:
            self.assertEqual(json.load(f)["task_order"]["ids"], ["c", "a", "b"])

    def test_order_from_another_day_is_ignored(self):
        self.client.post(
            "/tactical/api/tasks/order", json={"day": "2000-01-01", "ids": ["c", "b"]}
        )
        tasks = self.client.get("/tactical/api/tasks").get_json()["tasks"]
        self.assertEqual([t["id"] for t in tasks], ["a", "b", "c"])

    def test_check_and_uncheck_write_to_google(self):
        res = self.client.post("/tactical/api/tasks/b/completed", json={"completed": True})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self.manager.completed, ["b"])
        self.client.post("/tactical/api/tasks/b/completed", json={"completed": False})
        self.assertEqual(
            self.manager.reopened, [("b", {"status": "needsAction", "completed": None})]
        )

    def test_rejects_bad_bodies(self):
        self.assertEqual(
            self.client.post("/tactical/api/tasks/b/completed", json={}).status_code, 400
        )
        self.assertEqual(
            self.client.post("/tactical/api/tasks/order", json={"ids": []}).status_code,
            400,
        )

    def test_google_failure_is_reported(self):
        def boom(*a, **k):
            raise RuntimeError("token expired")

        self.manager.getTasks = boom
        res = self.client.get("/tactical/api/tasks")
        self.assertEqual(res.status_code, 502)
        self.assertIn("token expired", res.get_json()["error"])


if __name__ == "__main__":
    unittest.main()
