"""
Uploads a file to the Wootz secure drawings store (the drawing viewer's server, wootz-files-api)
instead of Cloudinary, and returns the file id that goes in the All drawings row.

Server to server only: the secret never reaches a browser. Three calls:
  1. POST {base}/api/uploads           -> a new file id and a one-time upload link
  2. PUT  the bytes to that link        (straight into the private bucket)
  3. POST {base}/api/uploads/complete  -> the server checks the bytes and marks the file ready to view

Env (both needed, or the old Cloudinary upload is used):
  DV_FILES_URL      the server's base URL, e.g. https://files.example.com
  DV_FILES_SECRET   this service's own secret for that server
  DV_FILES_USER     who the upload is recorded as when the request names no one (an @wootz.work address)
"""
import os

import httpx

TIMEOUT_S = 30


def _env(name):
    return os.getenv(name, "").strip()


def dv_configured():
    return bool(_env("DV_FILES_URL") and _env("DV_FILES_SECRET"))


class DvFilesError(RuntimeError):
    pass


class DvFilesUploader:
    def __init__(self, base_url=None, secret=None, default_user=None, transport=None):
        self.base_url = (base_url or _env("DV_FILES_URL")).rstrip("/")
        self.secret = secret or _env("DV_FILES_SECRET")
        self.default_user = (default_user or _env("DV_FILES_USER")).lower()
        self.transport = transport  # tests only
        if not self.base_url or not self.secret:
            raise DvFilesError("DV_FILES_URL and DV_FILES_SECRET are required")

    async def _api(self, client, path, body):
        res = await client.post(
            f"{self.base_url}{path}", json=body, headers={"Authorization": f"Bearer {self.secret}"}
        )
        if res.status_code >= 400:
            try:
                detail = res.json().get("message") or res.text
            except ValueError:
                detail = res.text
            raise DvFilesError(f"{path} failed ({res.status_code}): {detail[:200]}")
        return res.json()

    async def upload(self, file_name, data, user=None, content_type="application/pdf"):
        """Returns {"fileId": ..., "fileName": ...} once the file is stored and checked."""
        uploaded_by = (user or self.default_user or "").strip().lower()
        if not uploaded_by:
            raise DvFilesError("No user for the upload: pass one or set DV_FILES_USER")
        async with httpx.AsyncClient(timeout=TIMEOUT_S, transport=self.transport) as client:
            slot = await self._api(
                client, "/api/uploads", {"fileName": file_name, "size": len(data), "uploadedBy": uploaded_by}
            )
            headers = {"Content-Type": content_type, **(slot.get("headers") or {})}
            put = await client.request(slot.get("method") or "PUT", slot["uploadUrl"], content=data, headers=headers)
            if put.status_code >= 400:
                raise DvFilesError(f"Upload to storage failed ({put.status_code})")
            done = await self._api(client, "/api/uploads/complete", {"fileId": slot["fileId"]})
        return {"fileId": slot["fileId"], "fileName": done.get("name") or file_name}
