"""The user's own files: everything they sent (tickets, PDFs, photos…), kept in their own folder."""
import time
from pathlib import Path

from app.tools.base import Tool

HIDDEN = {"screens"}  # browser screenshots taken for approvals


def _files(ctx) -> list[Path]:
    root = ctx.files_dir
    if not root.exists():
        return []
    out = [p for p in root.rglob("*") if p.is_file() and not p.name.startswith(".")
           and not (set(p.relative_to(root).parts[:-1]) & HIDDEN)]
    return sorted(out, key=lambda p: p.stat().st_mtime, reverse=True)


def _size(n: int) -> str:
    return f"{n / 1_048_576:.1f} MB" if n >= 1_048_576 else f"{max(1, n // 1024)} KB"


class ListMyFiles(Tool):
    name = "list_my_files"
    description = ("List files this user has sent you (tickets, PDFs, documents, photos), newest first. "
                   "Optional text to match in the file name.")
    parameters = {"type": "object", "properties": {"query": {"type": "string"}}}
    risk = "read"

    async def run(self, ctx, query: str = ""):
        q = (query or "").lower().split()
        rows = []
        for p in _files(ctx):
            rel = p.relative_to(ctx.files_dir).as_posix()
            if q and not all(w in rel.lower() for w in q):
                continue
            st = p.stat()
            rows.append(f"{rel} ({_size(st.st_size)}, {time.strftime('%d %b %Y %H:%M', time.localtime(st.st_mtime))})")
            if len(rows) >= 30:
                break
        if not rows:
            return "No matching files. (Files only exist if the user sent them; ask them to send it again.)"
        return "\n".join(rows)


class ReadMyFile(Tool):
    name = "read_my_file"
    description = ("Read one of this user's own files (e.g. a ticket PDF they sent earlier) and return its text. "
                   "Use the path from list_my_files.")
    parameters = {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}
    risk = "read"
    external = True  # file contents are outside content
    timeout = 120

    async def run(self, ctx, path: str):
        import base64
        import mimetypes
        rel = path.strip().removeprefix("files/").lstrip("/\\")
        try:
            target = ctx.safe_path(rel)
        except PermissionError:
            return "Error: that file isn't in this user's files."
        if not target.is_file():
            return f"Error: no file called {rel!r}. Use list_my_files to find the right one."
        mime = mimetypes.guess_type(target.name)[0] or ""
        data = target.read_bytes()
        if mime.startswith("text/") or target.suffix.lower() in (".txt", ".csv", ".md", ".json"):
            return data[:20_000].decode("utf-8", errors="replace")
        llm = ctx.services.llm
        from app.core.runtime import _supports_pdf
        if mime == "application/pdf" and _supports_pdf(llm) and len(data) <= 15_000_000:
            part = {"type": "file", "file": {"file_data": f"data:application/pdf;base64,{base64.b64encode(data).decode()}"}}
        elif mime.startswith("image/") and llm.supports_vision and len(data) <= 10_000_000:
            part = {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{base64.b64encode(data).decode()}"}}
        else:
            return f"Error: can't read {mime or 'this kind of'} files here."
        # Ask the model to transcribe it (this is the only way to read a PDF without extra libraries).
        resp = await llm.chat([{"role": "user", "content": [
            {"type": "text", "text": "Transcribe all the text in this document faithfully, keeping names, numbers, "
                                     "dates, times, codes and references exactly as written. No commentary."},
            part]}])
        return (resp.text or "").strip()[:20_000] or "(The file has no readable text.)"


class SendFile(Tool):
    name = "send_file"
    description = ("Send one of this user's own files back to them on WhatsApp (e.g. their ticket PDF). "
                   "Use the path from list_my_files.")
    parameters = {"type": "object", "properties": {"path": {"type": "string"}, "caption": {"type": "string"}},
                  "required": ["path"]}
    risk = "read"  # goes only to the same user it belongs to
    timeout = 120

    async def run(self, ctx, path: str, caption: str = ""):
        rel = path.strip().removeprefix("files/").lstrip("/\\")
        try:
            target = ctx.safe_path(rel)  # never outside this user's own folder
        except PermissionError:
            return "Error: that file isn't in this user's files."
        if not target.is_file():
            return f"Error: no file called {rel!r}. Use list_my_files to find the right one."
        if target.stat().st_size > 100_000_000:
            return "Error: that file is over WhatsApp's 100 MB limit."
        channel = ctx.services.channels.get(ctx.extra.get("channel")) or ctx.services.channel_for(
            ctx.services.registry.get(ctx.customer_id))
        name = target.name.split("_", 1)[1] if target.name[:10].count("-") == 2 and "_" in target.name else target.name
        sent = await channel.send_document(ctx.phone, target, caption=caption, filename=name)
        return f"Sent {name} to the user." if sent else f"Error: WhatsApp didn't accept {name}."
