from __future__ import annotations

import hashlib
import os
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from threading import Lock
from time import monotonic
from typing import TYPE_CHECKING, Any, Callable
from urllib.parse import quote

import httpx

from app.environment import project_path_from_environment
from app.graph_http import GRAPH_BASE_URL, GraphSession
from app.outlook_graph import OutlookSettings, default_token_provider
from app.company_folders import FLAGGED_INVOICES_FOLDER, INCOMING_INVOICES_FOLDER

if TYPE_CHECKING:
    from app.invoices import InvoiceRecord



class SharePointConfigurationError(RuntimeError):
    pass


class SharePointError(RuntimeError):
    pass


@dataclass(frozen=True)
class SharePointSettings:
    site_id: str
    drive_id: str
    incoming_folder: str
    flagged_folder: str = FLAGGED_INVOICES_FOLDER

    def validate(self) -> None:
        values = {
            "SHAREPOINT_SITE_ID": self.site_id,
            "SHAREPOINT_DRIVE_ID": self.drive_id,
            "SHAREPOINT_INCOMING_FOLDER": self.incoming_folder,
            "SHAREPOINT_FLAGGED_FOLDER": self.flagged_folder,
        }
        missing = [name for name, value in values.items() if not value.strip()]
        if missing:
            raise SharePointConfigurationError(
                f"Missing required SharePoint settings: {', '.join(missing)}."
            )


class SharePointClient:
    """Uploads and moves invoice PDFs within a SharePoint document library
    using the Microsoft Graph Drive API.

    All operations target a single configured drive (document library).
    Folder paths are relative to the drive root.
    """

    def __init__(
        self,
        sharepoint_settings: SharePointSettings,
        outlook_settings: OutlookSettings,
        *,
        token_provider: Callable[[], str] | None = None,
        http_client: httpx.Client | None = None,
    ) -> None:
        sharepoint_settings.validate()
        self.settings = sharepoint_settings
        self._drive_url = (
            f"{GRAPH_BASE_URL}/drives/{quote(sharepoint_settings.drive_id, safe='')}"
        )
        self.token_provider = token_provider or default_token_provider(outlook_settings)
        self.http_client = http_client or httpx.Client(timeout=60.0)
        self.session = GraphSession(
            self.http_client,
            self.token_provider,
            error_class=SharePointError,
        )
        self._cache_lock = Lock()
        self._folder_cache: dict[str, tuple[float, str]] = {}
        self._folder_inventory_cache: dict[int, tuple[float, list[str]]] = {}
        self._statement_library_cache: dict[
            tuple[str, int],
            tuple[float, dict[str, list[dict[str, Any]]]],
        ] = {}
        self._cache_ttl_seconds = 300.0

    def upload_to_incoming(
        self,
        filename: str,
        content: bytes,
        *,
        conflict_behavior: str = "rename",
    ) -> dict[str, Any]:
        """Upload a PDF to the configured incoming invoices folder.

        Returns the Graph DriveItem for the uploaded file.
        """
        if conflict_behavior not in {"fail", "replace", "rename"}:
            raise ValueError("Unsupported SharePoint upload conflict behavior.")
        folder = quote(str(PurePosixPath(self.settings.incoming_folder)), safe="/")
        url = f"{self._drive_url}/root:/{folder}/{quote(filename, safe='')}:/content"
        # A PUT to a fixed path that replaces (or fails on conflict) is safe to
        # retry. With "rename", a retry after a lost success would create a
        # second "name 1.pdf" copy, so only throttling/connect errors retry.
        response = self.session.request(
            "PUT",
            url,
            operation="SharePoint upload",
            params={"@microsoft.graph.conflictBehavior": conflict_behavior},
            content=content,
            headers={"Content-Type": "application/pdf"},
            idempotent=conflict_behavior in {"replace", "fail"},
        )
        return response.json()

    def list_incoming_pdfs(self) -> list[dict[str, Any]]:
        """Return PDFs currently waiting in the configured Incoming folder."""
        folder = quote(str(PurePosixPath(self.settings.incoming_folder)), safe="/")
        url = f"{self._drive_url}/root:/{folder}:/children"
        params: dict[str, str] = {
            "$select": "id,name,size,file,webUrl,createdDateTime",
            "$top": "200",
        }
        items: list[dict[str, Any]] = []
        for page in self.session.paginate_values(
            url,
            params=params,
            operation="SharePoint Incoming listing",
            invalid_response="SharePoint returned an invalid Incoming folder response.",
        ):
            items.extend(
                item
                for item in page
                if isinstance(item, dict)
                and isinstance(item.get("file"), dict)
                and str(item.get("name", "")).lower().endswith(".pdf")
            )
        return items

    def download_item(self, item_id: str) -> bytes:
        """Download a DriveItem by ID for processing or preview caching."""
        return self.session.request(
            "GET",
            f"{self._item_url(item_id)}/content",
            operation="SharePoint invoice download",
            follow_redirects=True,
        ).content

    def delete_item(self, item_id: str) -> None:
        """Permanently delete a DriveItem from the configured library."""
        self.session.request(
            "DELETE",
            self._item_url(item_id),
            operation="SharePoint invoice deletion",
            ok_statuses={404},
        )

    def move_to_folder(
        self,
        source_item_id: str,
        destination_folder: str,
        destination_filename: str,
    ) -> dict[str, Any]:
        """Move a DriveItem to a destination folder, optionally renaming it.

        destination_folder is relative to the drive root, e.g.
        "Invoices/Company A/PO Matching".

        Returns the updated Graph DriveItem.
        """
        folder_id = self._ensure_folder(destination_folder)
        url = self._item_url(source_item_id)
        payload: dict[str, Any] = {
            "parentReference": {"id": folder_id},
            "name": destination_filename,
        }
        # Setting the same parent and name twice is harmless, so retry it.
        response = self.session.request(
            "PATCH", url, operation="SharePoint request", json=payload, idempotent=True
        )
        with self._cache_lock:
            self._statement_library_cache.clear()
        return response.json()

    def get_item_web_url(self, item: dict[str, Any]) -> str | None:
        return item.get("webUrl") if isinstance(item.get("webUrl"), str) else None

    def list_folder_paths(self, *, max_folders: int = 2000) -> list[str]:
        """Return every existing folder path in the configured drive.

        Paths are relative to the document-library root and are suitable for
        storing in company routing configuration.
        """
        if max_folders < 1:
            raise ValueError("max_folders must be greater than zero.")
        with self._cache_lock:
            cached = self._folder_inventory_cache.get(max_folders)
            if cached is not None and monotonic() - cached[0] < self._cache_ttl_seconds:
                return list(cached[1])

        paths: set[str] = set()
        for page in self.session.paginate_values(
            f"{self._drive_url}/root/delta",
            params={"$top": "200"},
            operation="SharePoint folder inventory",
            invalid_response="SharePoint returned an invalid folder inventory response.",
        ):
            for item in page:
                if (
                    not isinstance(item, dict)
                    or not isinstance(item.get("folder"), dict)
                    or "deleted" in item
                ):
                    continue
                path = self._drive_path(item)
                if path is None:
                    continue
                paths.add(path)
                if len(paths) > max_folders:
                    raise SharePointError(
                        f"SharePoint folder scan exceeded {max_folders} folders."
                    )
        result = sorted(paths, key=str.casefold)
        with self._cache_lock:
            self._folder_inventory_cache[max_folders] = (monotonic(), result)
        return list(result)

    def list_statement_library(
        self,
        *,
        statements_root: str = "Statements",
        max_items: int = 5000,
    ) -> dict[str, list[dict[str, Any]]]:
        """Return statement PDFs grouped by their direct company folder."""
        if max_items < 1:
            raise ValueError("max_items must be greater than zero.")
        normalized_root = str(PurePosixPath(statements_root)).strip("/")
        if not normalized_root:
            raise ValueError("statements_root must not be empty.")
        cache_key = (normalized_root.casefold(), max_items)
        with self._cache_lock:
            cached = self._statement_library_cache.get(cache_key)
            if cached is not None and monotonic() - cached[0] < self._cache_ttl_seconds:
                return self._copy_statement_library(cached[1])

        library: dict[str, list[dict[str, Any]]] = {}
        item_count = 0
        params = {
            "$select": "id,name,size,file,folder,webUrl,createdDateTime,lastModifiedDateTime,parentReference,deleted",
            "$top": "200",
        }
        for page in self.session.paginate_values(
            f"{self._drive_url}/root/delta",
            params=params,
            operation="SharePoint statement library listing",
            invalid_response="SharePoint returned an invalid statement library response.",
        ):
            item_count += len(page)
            if item_count > max_items:
                raise SharePointError(
                    f"SharePoint statement scan exceeded {max_items} items."
                )
            for item in page:
                if not isinstance(item, dict) or "deleted" in item:
                    continue
                item_path = self._drive_path(item)
                if item_path is None:
                    continue
                name = item["name"]
                parts = PurePosixPath(item_path).parts
                if len(parts) == 2 and parts[0].casefold() == normalized_root.casefold():
                    if isinstance(item.get("folder"), dict):
                        library.setdefault(parts[1], [])
                    continue
                if (
                    len(parts) == 3
                    and parts[0].casefold() == normalized_root.casefold()
                    and isinstance(item.get("file"), dict)
                    and isinstance(item.get("id"), str)
                    and name.lower().endswith(".pdf")
                ):
                    library.setdefault(parts[1], []).append(
                        {
                            "id": item.get("id"),
                            "name": name,
                            "size": item.get("size"),
                            "webUrl": item.get("webUrl"),
                            "createdDateTime": item.get("createdDateTime"),
                            "lastModifiedDateTime": item.get("lastModifiedDateTime"),
                        }
                    )

        result = {
            company: sorted(
                files,
                key=lambda item: str(item.get("name", "")).casefold(),
            )
            for company, files in sorted(library.items(), key=lambda pair: pair[0].casefold())
        }
        with self._cache_lock:
            self._statement_library_cache[cache_key] = (monotonic(), result)
        return self._copy_statement_library(result)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _item_url(self, item_id: str) -> str:
        return f"{self._drive_url}/items/{quote(item_id, safe='')}"

    @staticmethod
    def _drive_path(item: dict[str, Any]) -> str | None:
        """The item's path relative to the drive root, when Graph reports one."""
        name = item.get("name")
        parent = item.get("parentReference")
        if not isinstance(name, str) or not isinstance(parent, dict):
            return None
        parent_path = parent.get("path")
        if not isinstance(parent_path, str) or "/root:" not in parent_path:
            return None
        relative_parent = parent_path.partition("/root:")[2].strip("/")
        return str(PurePosixPath(relative_parent) / name)

    def _ensure_folder(self, folder_path: str) -> str:
        """Return the DriveItem ID for folder_path, creating intermediate
        folders if they do not already exist."""
        parts = [p for p in PurePosixPath(folder_path).parts if p != "/"]
        if not parts:
            raise SharePointError("Destination folder path must not be empty.")

        current_id: str | None = None
        resolved_parts: list[str] = []
        for part in parts:
            resolved_parts.append(part)
            cache_key = "/".join(resolved_parts).casefold()
            cached_id = self._cached_folder_id(cache_key)
            if cached_id is not None:
                current_id = cached_id
                continue
            current_id = self._get_or_create_folder(part, parent_id=current_id)
            with self._cache_lock:
                self._folder_cache[cache_key] = (monotonic(), current_id)
        assert isinstance(current_id, str)
        return current_id

    def _cached_folder_id(self, cache_key: str) -> str | None:
        with self._cache_lock:
            cached = self._folder_cache.get(cache_key)
            if cached is None:
                return None
            if monotonic() - cached[0] >= self._cache_ttl_seconds:
                del self._folder_cache[cache_key]
                return None
            return cached[1]

    @staticmethod
    def _copy_statement_library(
        library: dict[str, list[dict[str, Any]]],
    ) -> dict[str, list[dict[str, Any]]]:
        return {
            company: [dict(statement) for statement in statements]
            for company, statements in library.items()
        }

    def _get_or_create_folder(
        self, name: str, *, parent_id: str | None
    ) -> str:
        if parent_id is None:
            url = f"{self._drive_url}/root/children"
        else:
            url = f"{self._item_url(parent_id)}/children"

        existing_id = self._find_child_folder(url, name)
        if existing_id is not None:
            return existing_id

        # Folder does not exist — create it. "fail" rather than "rename": if
        # another process (web app or worker) creates it first, use theirs
        # instead of silently filing into "Paid 1".
        payload = {
            "name": name,
            "folder": {},
            "@microsoft.graph.conflictBehavior": "fail",
        }
        created = self.session.request(
            "POST",
            url,
            operation="SharePoint request",
            json=payload,
            ok_statuses={409},
        )
        with self._cache_lock:
            self._folder_inventory_cache.clear()
        if created.status_code == 409:
            existing_id = self._find_child_folder(url, name)
            if existing_id is None:
                raise SharePointError(
                    f"SharePoint folder '{name}' could not be created: an item "
                    "with that name already exists."
                )
            return existing_id
        return str(created.json()["id"])

    def _find_child_folder(self, children_url: str, name: str) -> str | None:
        for items in self.session.paginate_values(
            children_url,
            params={"$select": "id,name,folder", "$top": "200"},
            operation="SharePoint folder lookup",
            invalid_response="SharePoint returned an invalid folder lookup response.",
        ):
            for item in items:
                if (
                    isinstance(item, dict)
                    and isinstance(item.get("folder"), dict)
                    and str(item.get("name", "")).casefold() == name.casefold()
                ):
                    return str(item["id"])
        return None


def sharepoint_settings_from_environment() -> SharePointSettings:
    return SharePointSettings(
        site_id=os.environ.get("SHAREPOINT_SITE_ID", ""),
        drive_id=os.environ.get("SHAREPOINT_DRIVE_ID", ""),
        incoming_folder=os.environ.get(
            "SHAREPOINT_INCOMING_FOLDER", INCOMING_INVOICES_FOLDER
        ),
        flagged_folder=os.environ.get(
            "SHAREPOINT_FLAGGED_FOLDER", FLAGGED_INVOICES_FOLDER
        ),
    )


def sharepoint_client_from_environment() -> SharePointClient:
    from app.outlook_graph import settings_from_environment

    return SharePointClient(
        sharepoint_settings_from_environment(),
        settings_from_environment(),
    )


def cached_pdf_path(cache_directory: Path, item_id: str) -> Path:
    # Named by the DriveItem ID, which survives moves and renames, and not by
    # the item's own name: a long name pushes the file name past 255 bytes.
    return cache_directory / f"{hashlib.sha256(item_id.encode('utf-8')).hexdigest()}.pdf"


def local_invoice_pdf(
    invoice: InvoiceRecord, client: SharePointClient | None
) -> Path:
    """The invoice's PDF on this machine.

    SharePoint is the canonical store and the local file only a cache, so when
    the stored path does not exist here (the database came from another
    machine, or the cache was cleared) the PDF is downloaded again by its
    DriveItem ID. Without an item or a client the stored path is returned
    as it is, and callers treat a missing file as before."""
    stored = Path(invoice.stored_path)
    if stored.is_file() or not invoice.sharepoint_item_id or client is None:
        return stored
    cached = cached_pdf_path(
        project_path_from_environment(
            "SHAREPOINT_INVOICE_CACHE_DIR", "runtime_data/sharepoint_invoice_cache"
        ),
        invoice.sharepoint_item_id,
    )
    if not cached.is_file():
        try:
            content = client.download_item(invoice.sharepoint_item_id)
        except httpx.HTTPError as error:  # network failure after the retries
            raise SharePointError(f"SharePoint invoice download failed: {error}") from error
        cached.parent.mkdir(parents=True, exist_ok=True)
        # Write aside, then rename: a concurrent reader never sees half a file.
        partial = cached.with_name(f"{cached.name}.{uuid.uuid4().hex}.part")
        partial.write_bytes(content)
        partial.replace(cached)
    return cached
