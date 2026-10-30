"""Google Tasks: the user's to-dos and quick notes. Only shown once they connected Tasks."""
from app.core.google_auth import GoogleTool

API = "https://tasks.googleapis.com/tasks/v1"


class _Tasks(GoogleTool):
    needs = "tasks"


class TasksList(_Tasks):
    name = "tasks_list"
    description = "List the user's open Google Tasks (to-dos), from all their lists."
    parameters = {"type": "object", "properties": {"include_done": {"type": "boolean", "default": False}}}
    risk = "read"
    external = True

    async def call(self, ctx, g, include_done=False):
        lists = (await g.request("GET", f"{API}/users/@me/lists")).get("items", [])
        flag = "true" if include_done else "false"
        out = []
        for tl in lists[:10]:
            res = await g.request("GET", f"{API}/lists/{tl['id']}/tasks",
                                  params={"showCompleted": flag, "showHidden": flag, "maxResults": 100})
            for t in res.get("items", []):
                due = f" (due {t['due'][:10]})" if t.get("due") else ""
                done = "✓ " if t.get("status") == "completed" else ""
                notes = f"\n    {t['notes'][:200]}" if t.get("notes") else ""
                out.append(f"[{tl['title']}] {done}{t.get('title') or '(untitled)'}{due} id={tl['id']}/{t['id']}{notes}")
        return "\n".join(out) or "No open tasks."


class TasksAdd(_Tasks):
    name = "tasks_add"
    description = "Add a to-do (or a quick note) to the user's Google Tasks."
    parameters = {"type": "object", "properties": {
        "title": {"type": "string"}, "notes": {"type": "string"},
        "due": {"type": "string", "description": "Due date YYYY-MM-DD (optional)"}}, "required": ["title"]}
    risk = "low"

    async def call(self, ctx, g, title, notes=None, due=None):
        body = {"title": title}
        if notes:
            body["notes"] = notes
        if due:
            body["due"] = f"{due[:10]}T00:00:00.000Z"
        t = await g.request("POST", f"{API}/lists/@default/tasks", json=body)
        return f"Added to Google Tasks: {t.get('title')} (id=@default/{t.get('id')})"

    def notice(self, args):
        return f"Task added: {args.get('title')}"


class TasksComplete(_Tasks):
    name = "tasks_complete"
    description = "Mark a Google Task as done. task_id is the id=... value from tasks_list (list/task)."
    parameters = {"type": "object", "properties": {"task_id": {"type": "string"}}, "required": ["task_id"]}
    risk = "low"

    async def call(self, ctx, g, task_id):
        list_id, _, tid = task_id.rpartition("/")
        t = await g.request("PATCH", f"{API}/lists/{list_id or '@default'}/tasks/{tid}", json={"status": "completed"})
        return f"Done: {t.get('title')}"

    def notice(self, args):
        return "Task completed"
