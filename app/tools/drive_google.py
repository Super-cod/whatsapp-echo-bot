"""Google Drive (read-only): find and read the user's files. Only shown once they connected Drive."""
import re

from app.core.google_auth import GoogleTool

API = "https://www.googleapis.com/drive/v3/files"
EXPORT = {"application/vnd.google-apps.document": "text/plain",
          "application/vnd.google-apps.spreadsheet": "text/csv",
          "application/vnd.google-apps.presentation": "text/plain"}
MAX_DOWNLOAD = 15 * 1024 * 1024


class _Drive(GoogleTool):
    needs = "drive"
    external = True
    risk = "read"


class DriveSearch(_Drive):
    name = "drive_search"
    description = "Search the user's Google Drive by words in the name or content. Returns file ids for drive_read."
    parameters = {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}

    async def call(self, ctx, g, query):
        q = query.replace(chr(92), chr(92) * 2).replace("'", chr(92) + "'")
        res = await g.request("GET", API, params={
            "q": f"(name contains '{q}' or fullText contains '{q}') and trashed = false", "pageSize": 15,
            "orderBy": "modifiedTime desc", "fields": "files(id,name,mimeType,modifiedTime,size,webViewLink)"})
        return "\n".join(f"id={f['id']} | {f['name']} | {f['mimeType'].rsplit('.', 1)[-1]} | "
                         f"modified {f.get('modifiedTime', '')[:10]} | {f.get('webViewLink', '')}"
                         for f in res.get("files", [])) or "No files found."


class DriveRead(_Drive):
    name = "drive_read"
    description = ("Read a Drive file by id. Google Docs/Sheets/Slides come back as text. Other files (PDFs, "
                   "images…) are saved to the user's files, so you can read_my_file or send_file them.")
    parameters = {"type": "object", "properties": {"file_id": {"type": "string"}}, "required": ["file_id"]}

    async def call(self, ctx, g, file_id):
        meta = await g.request("GET", f"{API}/{file_id}", params={"fields": "id,name,mimeType,size"})
        mime = meta["mimeType"]
        if mime in EXPORT:
            data = await g.request("GET", f"{API}/{file_id}/export", raw=True, params={"mimeType": EXPORT[mime]})
            text = data.decode("utf-8", "replace")
            return f"{meta['name']}:\n{text[:12000]}" + ("\n…(cut)" if len(text) > 12000 else "")
        if mime.startswith("application/vnd.google-apps"):
            return f"Error: {meta['name']} is a {mime.rsplit('.', 1)[-1]}, which can't be downloaded."
        if int(meta.get("size") or 0) > MAX_DOWNLOAD:
            return f"Error: {meta['name']} is too big to fetch (over 15 MB)."
        data = await g.request("GET", f"{API}/{file_id}", raw=True, params={"alt": "media"})
        name = re.sub(r"[^\w.\- ]+", "_", meta["name"]).strip(" .") or file_id
        rel = f"drive/{name}"
        path = ctx.safe_path(rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return f"Saved {meta['name']} to their files as {rel} ({len(data) // 1024} KB). Use read_my_file or send_file."
