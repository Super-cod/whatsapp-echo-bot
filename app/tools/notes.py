from app.tools.base import Tool
from app.util import now_iso


class SaveNote(Tool):
    name = "save_note"
    description = "Save a note for the user (lists, ideas, info to keep)."
    parameters = {"type": "object", "properties": {"title": {"type": "string"}, "body": {"type": "string"}},
                  "required": ["body"]}
    risk = "low"

    async def run(self, ctx, body, title=""):
        nid = ctx.db.insert("INSERT INTO notes (title, body, created_at) VALUES (?, ?, ?)", (title, body, now_iso()))
        return f"Saved note #{nid}."

    def notice(self, args):
        return f"Note saved: {args.get('title') or args.get('body', '')[:40]}"


class SearchNotes(Tool):
    name = "search_notes"
    description = "Search the user's saved notes. Empty query lists the latest notes."
    parameters = {"type": "object", "properties": {"query": {"type": "string"}}}
    risk = "read"

    async def run(self, ctx, query=""):
        like = f"%{query}%"
        rows = ctx.db.all("SELECT * FROM notes WHERE title LIKE ? OR body LIKE ? ORDER BY id DESC LIMIT 20",
                          (like, like))
        if not rows:
            return "No matching notes."
        return "\n\n".join(f"#{r['id']} {r['title'] or ''} ({r['created_at'][:10]})\n{r['body']}" for r in rows)
