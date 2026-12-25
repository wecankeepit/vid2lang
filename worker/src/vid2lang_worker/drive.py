"""Copying reports into the owner's Google Drive.

Deliberately the REST API over `urllib` rather than the `google-api-python-client` SDK. The
worker needs four calls — list folders, create a file, replace a file's content, ask whether
one still exists — and the SDK brings a dependency tree, a discovery document fetched at
import, and its own retry behaviour, for four calls that are each one request.

Two rules run through all of it.

**A Drive failure must never fail or hold a report.** The report is already rendered, already
in the bucket, already in the archive and already on disk. Drive is a copy. Every error here
is caught by the caller, recorded as a readable parked reason, and retried by the sweep —
never raised into the render path.

**A saved Drive link keeps working.** A re-render updates the existing file's content in
place rather than creating a second one, so a URL someone pasted into a document still opens
the current report. That is why `driveFileId` is on the report document.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from .google_auth import DriveCredentials, GoogleAuthError
from .log import get

log = get("drive")

FILES_ENDPOINT = "https://www.googleapis.com/drive/v3/files"
UPLOAD_ENDPOINT = "https://www.googleapis.com/upload/drive/v3/files"

FOLDER_MIME = "application/vnd.google-apps.folder"
PDF_MIME = "application/pdf"

#: How many folders the dropdown will hold. Enough to cover a real Drive, small enough that
#: the Firestore document holding it stays well inside the 1 MB limit and the <select> stays
#: usable. A Drive with more than this shows the first thousand by name.
MAX_FOLDERS = 1000


class DriveError(RuntimeError):
    """A Drive operation that did not happen, with a reason a person can read."""


@dataclass(frozen=True)
class Folder:
    id: str
    name: str
    #: The folder's parent, so a name that appears twice can be told apart by its path.
    parent: str | None


@dataclass(frozen=True)
class UploadedFile:
    id: str
    #: The `webViewLink` Drive returns — what a person would paste to share the report.
    link: str


class Drive:
    """Drive, as much of it as this project uses."""

    def __init__(self, credentials: DriveCredentials | None = None) -> None:
        self.credentials = credentials or DriveCredentials()

    # ------------------------------------------------------------------ plumbing

    def _request(
        self,
        method: str,
        url: str,
        *,
        body: bytes | None = None,
        content_type: str | None = None,
        retry_on_auth: bool = True,
    ) -> dict:
        request = urllib.request.Request(url, data=body, method=method)
        request.add_header("Authorization", f"Bearer {self.credentials.token()}")
        if content_type:
            request.add_header("Content-Type", content_type)

        try:
            with urllib.request.urlopen(request, timeout=180) as response:
                raw = response.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as error:
            detail = error.read().decode(errors="replace")[:400]
            # A token can stop working before it expires. One retry with a fresh one, then
            # report — retrying the same string forever is not a retry.
            if error.code in (401, 403) and retry_on_auth and "insufficient" not in detail.lower():
                log.info("Drive returned %s; minting a fresh token and retrying once", error.code)
                self.credentials.invalidate()
                return self._request(
                    method, url, body=body, content_type=content_type, retry_on_auth=False
                )
            raise DriveError(f"Drive {method} {error.code}: {detail}") from error
        except urllib.error.URLError as error:
            raise DriveError(f"could not reach Drive: {error.reason}") from error
        except GoogleAuthError as error:
            raise DriveError(str(error)) from error

    # ------------------------------------------------------------------- reading

    def folders(self) -> list[Folder]:
        """Every folder in this account's own Drive, for the Settings dropdown.

        `ownedByMe` rather than everything visible: a shared drive or a folder someone else
        shared in is somewhere this tool has no business writing a hundred PDFs, and offering
        it in a dropdown invites exactly that.
        """
        found: list[Folder] = []
        page: str | None = None

        while len(found) < MAX_FOLDERS:
            query = {
                "q": f"mimeType='{FOLDER_MIME}' and trashed=false and 'me' in owners",
                "fields": "nextPageToken,files(id,name,parents)",
                "pageSize": "200",
                "corpora": "user",
                "orderBy": "name",
            }
            if page:
                query["pageToken"] = page
            payload = self._request("GET", f"{FILES_ENDPOINT}?{urllib.parse.urlencode(query)}")

            for item in payload.get("files") or []:
                parents = item.get("parents") or []
                found.append(
                    Folder(id=item["id"], name=item.get("name") or "(untitled)",
                           parent=parents[0] if parents else None)
                )
            page = payload.get("nextPageToken")
            if not page:
                break

        return found[:MAX_FOLDERS]

    def exists(self, file_id: str) -> bool:
        """Whether a file we recorded is still there, and not in the bin.

        Asked before updating in place. Someone deleting a report from Drive and finding it
        silently restored would be worse than a second copy; someone finding a stale id
        blocking every future sync would be worse than both.
        """
        query = urllib.parse.urlencode({"fields": "id,trashed"})
        try:
            payload = self._request("GET", f"{FILES_ENDPOINT}/{file_id}?{query}")
        except DriveError as error:
            if " 404" in str(error):
                return False
            raise
        return not payload.get("trashed", False)

    def describe(self, file_id: str) -> dict | None:
        """A file's current name and parents, or None if it is not there.

        The migration reads this before it changes anything and again afterwards, because a
        rename that reports success and a folder that contains the renamed file are two
        different claims, and only the second one is the one anybody cares about.
        """
        query = urllib.parse.urlencode({"fields": "id,name,parents,trashed"})
        try:
            return self._request("GET", f"{FILES_ENDPOINT}/{file_id}?{query}")
        except DriveError as error:
            if " 404" in str(error):
                return None
            raise

    def name_taken(self, name: str, parent: str) -> list[str]:
        """The ids of any files already called `name` inside `parent`.

        Drive has no unique-name constraint, so nothing stops a rename from producing two
        identical rows in a folder — no error, no overwrite, just two files a person cannot
        tell apart. Asked before every rename in the migration for that reason.
        """
        escaped = name.replace("\\", "\\\\").replace("'", "\\'")
        query = urllib.parse.urlencode(
            {
                "q": f"trashed=false and name='{escaped}' and '{parent}' in parents",
                "fields": "files(id)",
                "pageSize": "10",
            }
        )
        found = self._request("GET", f"{FILES_ENDPOINT}?{query}").get("files") or []
        return [str(item["id"]) for item in found]

    def contents(self, parent: str) -> list[str]:
        """The ids of everything not in the bin inside `parent`.

        Asked before removing a channel folder the migration emptied. "I moved every file I
        know about out of it" and "it is empty" are different statements, and only the second
        one justifies removing somebody's folder — the first is true even when the folder
        also held something we never put there.
        """
        query = urllib.parse.urlencode(
            {
                "q": f"trashed=false and '{parent}' in parents",
                "fields": "files(id)",
                "pageSize": "100",
            }
        )
        found = self._request("GET", f"{FILES_ENDPOINT}?{query}").get("files") or []
        return [str(item["id"]) for item in found]

    # ------------------------------------------------------------------- writing

    def ensure_folder(self, name: str, parent: str) -> str:
        """The id of `name` inside `parent`, created if it is not there.

        Drive has no unique-name constraint, so this searches first. Creating blindly is how
        a channel ends up with four folders of the same name and a quarter of its reports in
        each.
        """
        escaped = name.replace("\\", "\\\\").replace("'", "\\'")
        query = urllib.parse.urlencode(
            {
                "q": (
                    f"mimeType='{FOLDER_MIME}' and trashed=false "
                    f"and name='{escaped}' and '{parent}' in parents"
                ),
                "fields": "files(id)",
                "pageSize": "1",
            }
        )
        existing = (self._request("GET", f"{FILES_ENDPOINT}?{query}").get("files") or [])
        if existing:
            return str(existing[0]["id"])

        created = self._request(
            "POST",
            f"{FILES_ENDPOINT}?{urllib.parse.urlencode({'fields': 'id'})}",
            body=json.dumps({"name": name, "mimeType": FOLDER_MIME, "parents": [parent]}).encode(),
            content_type="application/json",
        )
        log.info("created Drive folder %s", name)
        return str(created["id"])

    def create_pdf(self, name: str, parent: str, data: bytes) -> UploadedFile:
        """Upload a new PDF. Multipart, so metadata and bytes go in one request."""
        boundary = "vid2langvid2langvid2lang"
        metadata = json.dumps({"name": name, "parents": [parent]}).encode()
        body = b"".join(
            [
                f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n".encode(),
                metadata,
                f"\r\n--{boundary}\r\nContent-Type: {PDF_MIME}\r\n\r\n".encode(),
                data,
                f"\r\n--{boundary}--\r\n".encode(),
            ]
        )
        query = urllib.parse.urlencode({"uploadType": "multipart", "fields": "id,webViewLink"})
        payload = self._request(
            "POST",
            f"{UPLOAD_ENDPOINT}?{query}",
            body=body,
            content_type=f"multipart/related; boundary={boundary}",
        )
        return UploadedFile(id=str(payload["id"]), link=str(payload.get("webViewLink") or ""))

    def update_pdf(self, file_id: str, data: bytes) -> UploadedFile:
        """Replace a file's content, keeping its id and therefore its link.

        The whole reason `driveFileId` is recorded. A re-render that created a second file
        would leave whatever link a person had saved pointing at a superseded report, which
        is worse than not syncing at all — it looks current.
        """
        query = urllib.parse.urlencode({"uploadType": "media", "fields": "id,webViewLink"})
        payload = self._request(
            "PATCH", f"{UPLOAD_ENDPOINT}/{file_id}?{query}", body=data, content_type=PDF_MIME
        )
        return UploadedFile(id=str(payload["id"]), link=str(payload.get("webViewLink") or ""))

    def trash(self, file_id: str) -> bool:
        """Move a file to the owner's Drive bin rather than destroying it.

        Trashing, not deleting, and the distinction is the whole of it. This is somebody's
        own Drive: a file that turns out to have been removed in error is recoverable from
        the bin for thirty days, and a permanent delete is recoverable from nowhere. The
        thing being removed here is re-derivable at no cost anyway, which makes an
        irreversible operation entirely unjustified.

        Returns False for a file that is already gone, because that is the desired state
        rather than a failure.
        """
        try:
            self._request(
                "PATCH",
                f"{FILES_ENDPOINT}/{file_id}?{urllib.parse.urlencode({'fields': 'id'})}",
                body=json.dumps({"trashed": True}).encode(),
                content_type="application/json",
            )
            return True
        except DriveError as error:
            if " 404" in str(error):
                return False
            raise

    def rename(self, file_id: str, name: str) -> None:
        """Follow a title change, so Drive keeps matching the naming rule."""
        self._request(
            "PATCH",
            f"{FILES_ENDPOINT}/{file_id}?{urllib.parse.urlencode({'fields': 'id'})}",
            body=json.dumps({"name": name}).encode(),
            content_type="application/json",
        )

    def relocate(self, file_id: str, name: str, parent: str, leaving: list[str]) -> None:
        """Rename a file and move it to `parent`, in one request.

        One request rather than two because the two are not independently valid: a file that
        has been renamed but not moved is sitting in a channel folder under a name that says
        it is in the flat one, and a run that dies between the calls leaves the folder in a
        state neither scheme describes. Drive takes `addParents` and `removeParents` beside
        the body, so the whole change is one atomic patch.

        The id does not change, which is the entire reason this is a rename and not a
        re-upload: every link anybody saved keeps opening the same report.
        """
        query = urllib.parse.urlencode(
            {
                "fields": "id,name,parents",
                "addParents": parent,
                "removeParents": ",".join(p for p in leaving if p != parent),
            }
        )
        self._request(
            "PATCH",
            f"{FILES_ENDPOINT}/{file_id}?{query}",
            body=json.dumps({"name": name}).encode(),
            content_type="application/json",
        )


def folder_paths(folders: list[Folder]) -> dict[str, str]:
    """Each folder id mapped to a path a person can recognise in a dropdown.

    Names alone are not enough: three folders called `Reports` in three places are three
    identical rows, and picking the wrong one is discovered a hundred PDFs later. Parents
    that are not themselves in the list — the Drive root, or a folder owned by someone else —
    end the path rather than being invented.
    """
    by_id = {folder.id: folder for folder in folders}
    paths: dict[str, str] = {}

    for folder in folders:
        parts = [folder.name]
        seen = {folder.id}
        parent = folder.parent
        while parent and parent in by_id and parent not in seen:
            seen.add(parent)
            parts.append(by_id[parent].name)
            parent = by_id[parent].parent
        paths[folder.id] = "/".join(reversed(parts))

    return paths
