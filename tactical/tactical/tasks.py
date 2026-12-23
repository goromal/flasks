"""Today's P0 Google Tasks for the dashboard.

Only open tasks are shown. The display order is the user's own plan for the
day and lives only in the tactical state; completing a task is the one thing
written back to Google.
"""

from datetime import date, datetime

P0_PREFIX = "P0:"


def _default_manager():
    from task_tools.manage import TaskManager

    # Built per request so a refresh token rotated by authm is picked up.
    return TaskManager(enable_logging=False)


def p0_tasks_for(tasks, day):
    """Keep the open P0 tasks due on `day` (a date), as JSON-ready dicts."""
    iso = day.isoformat()
    return [
        {
            "id": t.id,
            "title": t.name[len(P0_PREFIX) :].strip(),
            "notes": t.raw_notes or "",
        }
        for t in tasks
        if t.name.startswith(P0_PREFIX) and t.due_date == iso and not t.completed
    ]


def apply_order(tasks, order):
    """Sort tasks by a saved id order; unknown tasks keep Google's order at the end."""
    rank = {task_id: i for i, task_id in enumerate(order)}
    return sorted(tasks, key=lambda t: rank.get(t["id"], len(rank)))


class TodayTasks:
    def __init__(self, manager_factory=_default_manager):
        self._manager_factory = manager_factory

    def fetch(self, day=None):
        day = day or date.today()
        midnight = datetime.combine(day, datetime.min.time())
        manager = self._manager_factory()
        return p0_tasks_for(
            manager.getTasks(date=midnight, start_date=midnight),
            day,
        )

    def complete(self, task_id):
        self._manager_factory().completeTask(task_id)
