"""Calibre-Web NextGen connection, ebook upload and explicit book linking API."""

from __future__ import annotations

import html
import httpx
import json
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal, Optional
from urllib.parse import urljoin, urlsplit

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from pydantic import BaseModel, Field as PydanticField
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app.auth import encrypt_api_key, require_user
from app.database import get_session
from app.models import (
    Book,
    CalibreWebBookLink,
    CalibreWebConnection,
    CalibreWebUpload,
    User,
)
from app.services.authors import load_authors_batch
from app.services.calibre_web_client import (
    CalibreWebClient,
    CalibreWebError,
    normalize_calibre_web_url,
)

router = APIRouter(prefix="/api/calibre-web", tags=["calibre-web"])

MAX_EBOOK_SIZE_BYTES = 100 * 1024 * 1024
UPLOAD_TASK_VISIBILITY_TIMEOUT = timedelta(minutes=15)
ALLOWED_EBOOK_FORMATS = {".epub", ".pdf"}


class ConnectionConfigureRequest(BaseModel):
    base_url: str = PydanticField(min_length=8, max_length=500)
    username: str = PydanticField(min_length=1, max_length=255)
    password: str = PydanticField(min_length=1, max_length=1024)


class ConnectionRead(BaseModel):
    configured: bool
    base_url: Optional[str] = None
    username: Optional[str] = None
    is_enabled: bool = False
    last_verified_at: Optional[datetime] = None


class ConnectionTestResponse(ConnectionRead):
    can_upload: bool = False
    can_edit_metadata: bool = False


class UploadRead(BaseModel):
    id: int
    filename: str
    file_format: str
    status: str
    calibre_task_id: Optional[str] = None
    calibre_book_id: Optional[int] = None
    error_message: Optional[str] = None
    metadata_sync_error: Optional[str] = None
    created_at: datetime


class BookFormatRead(BaseModel):
    format: str
    download_url: str
    read_url: Optional[str] = None


class BookFilesResponse(BaseModel):
    configured: bool
    linked: bool = False
    calibre_book_id: Optional[int] = None
    library_id: Optional[str] = None
    metadata_synced_at: Optional[datetime] = None
    formats: list[BookFormatRead] = PydanticField(default_factory=list)
    uploads: list[UploadRead] = PydanticField(default_factory=list)
    remote_error: Optional[str] = None


class BookMatchRequest(BaseModel):
    calibre_book_id: int = PydanticField(gt=0)
    # CWNG API calls currently operate in the authenticated account's active library context.
    # Do not advertise multi-library mappings until explicit library selection is verified.
    library_id: Literal["default"] = "default"


class BookLinkResponse(BaseModel):
    linked: bool
    calibre_book_id: int
    metadata_sync_error: Optional[str] = None


class MetadataSyncResponse(BaseModel):
    synced: bool
    message: Optional[str] = None

class KoboStatusResponse(BaseModel):
    configured: bool
    kobo_enabled: bool = False
    smart_shelf_sync_enabled: bool = False
    selected_shelf_sync: bool = False
    shelf_exists: bool = False
    setup_completed: bool = False
    shelf_id: Optional[int] = None
    shelf_name: Optional[str] = None
    shelf_kobo_sync: bool = False
    ready: bool = False
    message: Optional[str] = None


class KoboSetupRequest(BaseModel):
    # This explicit confirmation authorizes LibrisLog to make the Kobo shelf
    # the only ordinary shelf selected for sync and enable selected-shelf mode.
    confirm_empty_selection: bool = False


class KoboShelfBookRead(BaseModel):
    calibre_book_id: int
    librislog_book_id: Optional[int] = None
    title: str
    authors: list[str] = PydanticField(default_factory=list)
    cover_url: Optional[str] = None


class KoboShelfResponse(BaseModel):
    ready: bool
    books: list[KoboShelfBookRead] = PydanticField(default_factory=list)
    message: Optional[str] = None


class KoboSelectionRequest(BaseModel):
    selected: bool


class KoboSelectionResponse(BaseModel):
    ready: bool
    linked: bool = False
    selected: bool = False
    message: Optional[str] = None


def _get_connection(session: Session, user_id: int) -> CalibreWebConnection:
    connection = session.exec(
        select(CalibreWebConnection).where(CalibreWebConnection.user_id == user_id)
    ).first()
    if connection is None:
        raise HTTPException(status_code=404, detail="Calibre-Web is not connected.")
    return connection


def _connection_read(connection: CalibreWebConnection | None) -> ConnectionRead:
    if connection is None:
        return ConnectionRead(configured=False)
    return ConnectionRead(
        configured=True,
        base_url=connection.base_url,
        username=connection.username,
        is_enabled=connection.is_enabled,
        last_verified_at=connection.last_verified_at,
    )


def _upload_read(
    upload: CalibreWebUpload,
    metadata_sync_error: str | None = None,
) -> UploadRead:
    return UploadRead(
        id=upload.id or 0,
        filename=upload.filename,
        file_format=upload.file_format,
        status=upload.status,
        calibre_task_id=upload.calibre_task_id,
        calibre_book_id=upload.calibre_book_id,
        error_message=upload.error_message,
        metadata_sync_error=metadata_sync_error,
        created_at=upload.created_at,
    )


def _task_for_upload(
    tasks: list[dict],
    before_ids: set[str],
    filename: str,
    display_name: str | None = None,
) -> dict | None:
    """Identify one newly-created task belonging to the authenticated user.

    Prefer a filename match when CWNG includes it in taskMessage. Some CWNG
    versions only expose a generic message (for example, "Upload done,
    processing, please wait..."), so a unique new task for the same user is a
    safe fallback. Never guess when either matching strategy is ambiguous.
    """
    # Without the authenticated CWNG display name, task ownership cannot be
    # established. Fail closed rather than risk attaching another user's task.
    if not display_name or not display_name.strip():
        return None

    escaped_filename = html.escape(filename)
    new_user_tasks = []
    filename_matches = []
    for task in tasks:
        task_id = str(task.get("task_id", ""))
        if not task_id or task_id in before_ids:
            continue

        # CWNG escapes task owners for safe HTML rendering; compare the decoded
        # display name returned by /api/v1/auth/me so names containing &, <, etc.
        # still correlate without weakening the exact-user check.
        task_user = html.unescape(str(task.get("user") or ""))
        if not task_user or task_user != display_name:
            continue

        new_user_tasks.append(task)
        message = str(task.get("taskMessage") or "")
        if filename in message or escaped_filename in message:
            filename_matches.append(task)

    # A unique filename match is the strongest available correlation signal.
    if len(filename_matches) == 1:
        return filename_matches[0]
    if filename_matches:
        return None

    # CWNG may omit the filename from taskMessage. Fall back only when exactly
    # one new task belongs to this authenticated user.
    return new_user_tasks[0] if len(new_user_tasks) == 1 else None


def _apply_task_status(upload: CalibreWebUpload, task: dict) -> None:
    upload.calibre_task_id = str(task.get("task_id") or upload.calibre_task_id or "")
    stat_value = task.get("stat")
    if stat_value == 0:
        upload.status = "queued"
        upload.error_message = None
    elif stat_value == 2:
        upload.status = "processing"
        upload.error_message = None
    elif stat_value == 3:
        upload.status = "needs_match" if upload.calibre_book_id is None else "completed"
        upload.error_message = None
    elif stat_value in (1, 4, 5):
        upload.status = "failed"
        error = task.get("error")
        upload.error_message = str(error)[:2000] if error else "Calibre-Web upload task did not complete."
    upload.updated_at = datetime.now(timezone.utc)


def _book_formats(book_payload: dict) -> set[str]:
    """Normalize CWNG's serialized format objects to uppercase format names."""
    formats = book_payload.get("formats", [])
    if not isinstance(formats, list):
        return set()
    return {
        value.upper()
        for item in formats
        if isinstance(item, str) or (isinstance(item, dict) and isinstance(item.get("format"), str))
        for value in [item if isinstance(item, str) else item["format"]]
    }


def _validate_ebook_file(file: UploadFile, extension: str) -> bool:
    """Check the container signature rather than trusting the supplied filename."""
    try:
        file.file.seek(0)
        if extension == ".pdf":
            return file.file.read(5) == b"%PDF-"
        if extension == ".epub":
            with zipfile.ZipFile(file.file) as archive:
                # EPUB requires the mimetype entry to be first, uncompressed,
                # and exactly the fixed media-type string. Check its declared
                # size before reading so a crafted ZIP entry cannot expand into
                # an unbounded allocation during validation.
                entries = archive.infolist()
                if not entries:
                    return False
                mimetype = entries[0]
                expected = b"application/epub+zip"
                if (
                    mimetype.filename != "mimetype"
                    or mimetype.compress_type != zipfile.ZIP_STORED
                    or mimetype.file_size != len(expected)
                    or mimetype.flag_bits & 0x1
                ):
                    return False
                with archive.open(mimetype) as stream:
                    return stream.read(len(expected) + 1) == expected
        return False
    except (OSError, zipfile.BadZipFile, RuntimeError):
        return False
    finally:
        file.file.seek(0)


def _metadata_payload(
    book: Book,
    authors: list[str],
    existing_identifiers: list[dict] | None = None,
    existing_custom_columns: list[dict] | None = None,
) -> dict:
    """Project only catalogue metadata owned by LibrisLog.

    Reading status, dates, ratings, personal notes, page progress and acquisition
    state deliberately never leave LibrisLog.
    """
    payload = {"title": book.title}
    # Empty LibrisLog fields mean "unknown", not "clear the remote value".
    # Only a future explicit-clear action should erase richer CWNG metadata.
    if book.publisher:
        payload["publishers"] = book.publisher
    if book.published_year:
        payload["pubdate"] = f"{book.published_year}-01-01"
    if book.blurb:
        payload["comments"] = book.blurb
    if authors:
        payload["authors"] = " & ".join(authors)
    if book.page_count > 0:
        # Calibre stores page counts in user-defined columns, not a standard
        # metadata field. Only update a clearly named integer page-count column.
        for column in existing_custom_columns or []:
            if not isinstance(column, dict):
                continue
            column_name = str(column.get("name") or "").strip().casefold().replace("-", "_")
            column_label = str(column.get("label") or "").strip().casefold().replace("-", "_")
            if (
                column.get("datatype") in {"int", "integer"}
                and (column_name in {"pages", "page_count", "page count"}
                     or column_label in {"pages", "page_count", "page count"})
                and isinstance(column.get("id"), int)
            ):
                payload[f"custom_column_{column['id']}"] = str(book.page_count)
                break
    if book.isbn:
        # Keep CWNG identifiers such as ASIN/Goodreads intact while replacing
        # only the ISBN with LibrisLog's current catalogue value.
        identifiers = [
            item for item in (existing_identifiers or [])
            if isinstance(item, dict) and str(item.get("type", "")).lower() != "isbn"
        ]
        identifiers.append({"type": "isbn", "val": book.isbn})
        payload["identifiers"] = identifiers
    return payload


async def _sync_metadata(
    client: CalibreWebClient,
    session: Session,
    book: Book,
    link: CalibreWebBookLink,
) -> None:
    client.require_edit_permission()
    assert book.id is not None
    authors_map = load_authors_batch(session, [book.id])
    authors = authors_map.get(book.id) or []
    existing_book = await client.get_book(link.calibre_book_id)
    existing_identifiers = existing_book.get("identifiers", [])
    existing_custom_columns = existing_book.get("custom_columns", [])
    result = await client.update_book_metadata(
        link.calibre_book_id,
        _metadata_payload(
            book,
            authors,
            existing_identifiers if isinstance(existing_identifiers, list) else [],
            existing_custom_columns if isinstance(existing_custom_columns, list) else [],
        ),
    )
    errors = result.get("errors")
    if errors:
        raise CalibreWebError("Calibre-Web could not update every catalogue field.")
    link.metadata_synced_at = datetime.now(timezone.utc)
    session.add(link)


@router.get("/connection", response_model=ConnectionRead)
def get_connection(
    current_user: User = Depends(require_user),
    session: Session = Depends(get_session),
) -> ConnectionRead:
    connection = session.exec(
        select(CalibreWebConnection).where(CalibreWebConnection.user_id == current_user.id)
    ).first()
    return _connection_read(connection)


@router.post("/connection", response_model=ConnectionTestResponse)
async def configure_connection(
    body: ConnectionConfigureRequest,
    current_user: User = Depends(require_user),
    session: Session = Depends(get_session),
) -> ConnectionTestResponse:
    assert current_user.id is not None
    try:
        base_url = normalize_calibre_web_url(body.base_url)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    connection = session.exec(
        select(CalibreWebConnection).where(CalibreWebConnection.user_id == current_user.id)
    ).first()
    if connection is None:
        connection = CalibreWebConnection(
            user_id=current_user.id,
            base_url=base_url,
            username=body.username.strip(),
            password_encrypted=encrypt_api_key(body.password),
        )
    else:
        identity_changed = (
            connection.base_url.rstrip("/") != base_url.rstrip("/")
            or connection.username != body.username.strip()
        )
        connection.base_url = base_url
        connection.username = body.username.strip()
        connection.password_encrypted = encrypt_api_key(body.password)
        connection.session_cookie_encrypted = None
        if identity_changed:
            # A shelf id is only meaningful inside the CWNG account that owns
            # it. Never carry the previous account's Kobo setup across logins.
            connection.kobo_shelf_id = None
            connection.kobo_setup_completed = False
        connection.is_enabled = True
        connection.updated_at = datetime.now(timezone.utc)

    session.add(connection)
    try:
        async with CalibreWebClient(connection, session) as client:
            client.require_upload_permission()
            client.require_edit_permission()
            session.commit()
            return ConnectionTestResponse(
                configured=True,
                base_url=connection.base_url,
                username=connection.username,
                is_enabled=connection.is_enabled,
                last_verified_at=connection.last_verified_at,
                can_upload=True,
                can_edit_metadata=True,
            )
    except CalibreWebError as exc:
        session.rollback()
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.delete("/connection", status_code=204)
def disconnect(
    current_user: User = Depends(require_user),
    session: Session = Depends(get_session),
) -> None:
    connection = session.exec(
        select(CalibreWebConnection).where(CalibreWebConnection.user_id == current_user.id)
    ).first()
    if connection is None:
        return
    for link in session.exec(
        select(CalibreWebBookLink).where(CalibreWebBookLink.connection_id == connection.id)
    ).all():
        session.delete(link)
    for upload in session.exec(
        select(CalibreWebUpload).where(CalibreWebUpload.connection_id == connection.id)
    ).all():
        session.delete(upload)
    session.delete(connection)
    session.commit()


@router.get("/books/{book_id}/files", response_model=BookFilesResponse)
async def get_book_files(
    book_id: int,
    current_user: User = Depends(require_user),
    session: Session = Depends(get_session),
) -> BookFilesResponse:
    book = session.get(Book, book_id)
    if book is None or book.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Book not found.")

    connection = session.exec(
        select(CalibreWebConnection).where(CalibreWebConnection.user_id == current_user.id)
    ).first()
    if connection is None:
        return BookFilesResponse(configured=False)

    link = session.exec(
        select(CalibreWebBookLink).where(
            CalibreWebBookLink.connection_id == connection.id,
            CalibreWebBookLink.librislog_book_id == book_id,
        )
    ).first()
    uploads = session.exec(
        select(CalibreWebUpload)
        .where(
            CalibreWebUpload.connection_id == connection.id,
            CalibreWebUpload.librislog_book_id == book_id,
        )
        .order_by(CalibreWebUpload.created_at.desc())
    ).all()
    formats: list[BookFormatRead] = []
    remote_error: str | None = None
    if link:
        try:
            async with CalibreWebClient(connection, session) as client:
                remote_book = await client.get_book(link.calibre_book_id)
            for item in remote_book.get("formats", []):
                if not isinstance(item, dict):
                    continue
                raw_format = item.get("format")
                download_path = item.get("download_url")
                read_path = item.get("read_url")
                if not isinstance(raw_format, str) or not isinstance(download_path, str):
                    continue
                file_format = raw_format.upper()
                if file_format not in {"EPUB", "PDF"}:
                    continue
                parsed_download = urlsplit(download_path)
                if parsed_download.scheme or parsed_download.netloc or not download_path.startswith("/"):
                    continue
                download_url = urljoin(connection.base_url.rstrip("/") + "/", download_path)
                read_url = None
                if isinstance(read_path, str):
                    parsed_read = urlsplit(read_path)
                    if not parsed_read.scheme and not parsed_read.netloc and read_path.startswith("/"):
                        read_url = urljoin(connection.base_url.rstrip("/") + "/", read_path)
                formats.append(
                    BookFormatRead(
                        format=file_format,
                        download_url=download_url,
                        read_url=read_url,
                    )
                )
            session.commit()
        except CalibreWebError as exc:
            session.rollback()
            remote_error = str(exc)

    return BookFilesResponse(
        configured=True,
        linked=link is not None,
        calibre_book_id=link.calibre_book_id if link else None,
        library_id=link.library_id if link else None,
        metadata_synced_at=link.metadata_synced_at if link else None,
        formats=formats,
        uploads=[_upload_read(upload) for upload in uploads],
        remote_error=remote_error,
    )


@router.get("/books/search")
async def search_calibre_books(
    q: str = Query(min_length=2, max_length=200),
    current_user: User = Depends(require_user),
    session: Session = Depends(get_session),
) -> dict:
    connection = _get_connection(session, current_user.id)
    try:
        async with CalibreWebClient(connection, session) as client:
            items = await client.search_books(q)
        session.commit()
        return {"items": items}
    except CalibreWebError as exc:
        session.rollback()
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.post("/books/{book_id}/link", response_model=BookLinkResponse)
async def link_existing_calibre_book(
    book_id: int,
    body: BookMatchRequest,
    current_user: User = Depends(require_user),
    session: Session = Depends(get_session),
) -> BookLinkResponse:
    assert current_user.id is not None
    book = session.get(Book, book_id)
    if book is None or book.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Book not found.")
    connection = _get_connection(session, current_user.id)

    existing = session.exec(
        select(CalibreWebBookLink).where(
            CalibreWebBookLink.connection_id == connection.id,
            CalibreWebBookLink.librislog_book_id == book_id,
        )
    ).first()
    if existing:
        raise HTTPException(status_code=409, detail="This LibrisLog book is already linked to Calibre-Web.")

    try:
        async with CalibreWebClient(connection, session) as client:
            await client.get_book(body.calibre_book_id)
    except CalibreWebError as exc:
        session.rollback()
        raise HTTPException(
            status_code=422,
            detail="The selected Calibre-Web book does not exist or is not accessible to this account.",
        ) from exc

    link = CalibreWebBookLink(
        connection_id=connection.id,
        librislog_book_id=book_id,
        library_id=body.library_id,
        calibre_book_id=body.calibre_book_id,
    )
    session.add(link)
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise HTTPException(status_code=409, detail="This Calibre-Web book is already linked.") from exc

    metadata_sync_error = None
    try:
        async with CalibreWebClient(connection, session) as client:
            await _sync_metadata(client, session, book, link)
        session.add(link)
        session.commit()
    except CalibreWebError as exc:
        session.rollback()
        metadata_sync_error = str(exc)

    return BookLinkResponse(
        linked=True,
        calibre_book_id=body.calibre_book_id,
        metadata_sync_error=metadata_sync_error,
    )


@router.post("/books/{book_id}/upload", response_model=UploadRead, status_code=202)
async def upload_ebook(
    book_id: int,
    file: UploadFile = File(...),
    replace_existing: bool = Form(False),
    current_user: User = Depends(require_user),
    session: Session = Depends(get_session),
) -> UploadRead:
    assert current_user.id is not None
    book = session.get(Book, book_id)
    if book is None or book.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Book not found.")

    # Treat both POSIX and Windows separators as path separators. The remote
    # library should receive only a plain filename, never a client-supplied path.
    supplied_filename = (file.filename or "").replace("\\", "/")
    filename = Path(supplied_filename).name
    extension = Path(filename).suffix.lower()
    if not filename or len(filename) > 255 or extension not in ALLOWED_EBOOK_FORMATS:
        raise HTTPException(status_code=415, detail="Only EPUB and PDF files are supported.")
    file.file.seek(0, 2)
    file_size = file.file.tell()
    file.file.seek(0)
    if file_size == 0:
        raise HTTPException(status_code=400, detail="The uploaded file is empty.")
    if file_size > MAX_EBOOK_SIZE_BYTES:
        raise HTTPException(status_code=413, detail="The ebook exceeds the 100 MB upload limit.")
    if not _validate_ebook_file(file, extension):
        raise HTTPException(status_code=415, detail="The file content does not match a valid EPUB or PDF.")

    connection = _get_connection(session, current_user.id)
    pending_same_name = session.exec(
        select(CalibreWebUpload).where(
            CalibreWebUpload.connection_id == connection.id,
            CalibreWebUpload.filename == filename,
            CalibreWebUpload.status.in_(["queued", "processing", "needs_match"]),
        )
    ).first()
    if pending_same_name:
        raise HTTPException(
            status_code=409,
            detail="An upload with this filename is active or awaiting book matching. Resolve it before retrying.",
        )

    link = session.exec(
        select(CalibreWebBookLink).where(
            CalibreWebBookLink.connection_id == connection.id,
            CalibreWebBookLink.librislog_book_id == book_id,
        )
    ).first()

    upload: CalibreWebUpload | None = None
    remote_accepted = False
    try:
        async with CalibreWebClient(connection, session) as client:
            client.require_upload_permission()
            before_tasks = await client.get_tasks()
            before_ids = {
                str(task.get("task_id"))
                for task in before_tasks
                if task.get("task_id") is not None
            }

            calibre_book_id = None
            if link:
                existing_book = await client.get_book(link.calibre_book_id)
                existing_formats = _book_formats(existing_book)
                file_format = extension.lstrip(".").upper()
                if file_format in existing_formats and not replace_existing:
                    raise HTTPException(
                        status_code=409,
                        detail=f"This book already has a {file_format} format. Confirm replacement to overwrite it.",
                    )
                calibre_book_id = link.calibre_book_id

            # Commit a durable reservation before contacting CWNG. The partial
            # unique index protects this across workers and separate processes.
            upload = CalibreWebUpload(
                connection_id=connection.id,
                librislog_book_id=book_id,
                filename=filename,
                file_format=extension.lstrip(".").upper(),
                status="queued",
                task_ids_before_json=json.dumps(sorted(before_ids)),
                calibre_book_id=calibre_book_id,
            )
            session.add(upload)
            try:
                session.commit()
            except IntegrityError as exc:
                session.rollback()
                raise HTTPException(
                    status_code=409,
                    detail="An upload for this book or filename is already active or awaiting book matching. Resolve it before retrying.",
                ) from exc
            session.refresh(upload)

            if link:
                result = await client.add_book_format(link.calibre_book_id, filename, file.file)
                queued = result.get("queued")
                if queued != filename:
                    raise CalibreWebError("Calibre-Web did not confirm the format upload.")
            else:
                result = await client.upload_new_book(filename, file.file)
                queued = result.get("queued") or []
                errors = result.get("errors") or []
                if filename not in queued:
                    message = errors[0].get("error") if errors and isinstance(errors[0], dict) else None
                    raise CalibreWebError(message or "Calibre-Web did not queue the ebook.")

            # CWNG accepted the upload. If task lookup fails, leave the durable
            # reservation queued so the status endpoint can correlate it later.
            remote_accepted = True
            tasks = await client.get_tasks()
            task = _task_for_upload(tasks, before_ids, filename, client.me.get("name"))
            upload.calibre_task_id = str(task.get("task_id")) if task else None
            if task:
                _apply_task_status(upload, task)
            upload.updated_at = datetime.now(timezone.utc)
            session.add(upload)
            session.commit()
            session.refresh(upload)
            return _upload_read(upload)
    except HTTPException:
        raise
    except CalibreWebError as exc:
        if upload is not None:
            uncertain_transport = isinstance(exc.__cause__, httpx.HTTPError)
            if remote_accepted or uncertain_transport:
                upload.status = "queued"
                upload.error_message = (
                    "The upload may have reached Calibre-Web, but its task could not yet be verified. "
                    "LibrisLog will keep checking; inspect the CWNG library before retrying."
                )
                upload.updated_at = datetime.now(timezone.utc)
                session.add(upload)
                session.commit()
                session.refresh(upload)
                return _upload_read(upload)

            upload.status = "failed"
            upload.error_message = str(exc)
            upload.updated_at = datetime.now(timezone.utc)
            session.add(upload)
            session.commit()
        else:
            session.rollback()
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.get("/uploads/{upload_id}", response_model=UploadRead)
async def get_upload_status(
    upload_id: int,
    current_user: User = Depends(require_user),
    session: Session = Depends(get_session),
) -> UploadRead:
    connection = _get_connection(session, current_user.id)
    upload = session.get(CalibreWebUpload, upload_id)
    if upload is None or upload.connection_id != connection.id:
        raise HTTPException(status_code=404, detail="Upload not found.")

    if upload.status in {"queued", "processing"}:
        try:
            async with CalibreWebClient(connection, session) as client:
                tasks = await client.get_tasks()
                if not upload.calibre_task_id:
                    before_ids = set(json.loads(upload.task_ids_before_json or "[]"))
                    task = _task_for_upload(tasks, before_ids, upload.filename, client.me.get("name"))
                    if task:
                        _apply_task_status(upload, task)
                else:
                    task = next(
                        (item for item in tasks if str(item.get("task_id")) == upload.calibre_task_id),
                        None,
                    )
                    if task:
                        _apply_task_status(upload, task)
                if task is None and datetime.now(timezone.utc) - upload.created_at >= UPLOAD_TASK_VISIBILITY_TIMEOUT:
                    upload.status = "failed"
                    upload.error_message = (
                        "Calibre-Web no longer exposes this upload task. Its result could not be verified; "
                        "check the CWNG library before retrying or linking a book."
                    )
                    upload.updated_at = datetime.now(timezone.utc)
            session.add(upload)
            session.commit()
        except (CalibreWebError, ValueError, json.JSONDecodeError) as exc:
            session.rollback()
            if isinstance(exc, CalibreWebError):
                raise HTTPException(status_code=502, detail=str(exc)) from exc

    return _upload_read(upload)


@router.post("/uploads/{upload_id}/match", response_model=UploadRead)
async def match_uploaded_book(
    upload_id: int,
    body: BookMatchRequest,
    current_user: User = Depends(require_user),
    session: Session = Depends(get_session),
) -> UploadRead:
    assert current_user.id is not None
    connection = _get_connection(session, current_user.id)
    upload = session.get(CalibreWebUpload, upload_id)
    if upload is None or upload.connection_id != connection.id:
        raise HTTPException(status_code=404, detail="Upload not found.")
    if upload.status != "needs_match":
        raise HTTPException(status_code=409, detail="The upload must finish before it can be linked.")

    book = session.get(Book, upload.librislog_book_id)
    if book is None or book.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Book not found.")

    existing = session.exec(
        select(CalibreWebBookLink).where(
            CalibreWebBookLink.connection_id == connection.id,
            CalibreWebBookLink.librislog_book_id == book.id,
        )
    ).first()
    if existing:
        raise HTTPException(status_code=409, detail="This LibrisLog book is already linked to Calibre-Web.")

    # Verify that the selected ID is actually readable by this CWNG account
    # before persisting a durable mapping. A failed lookup must never create a
    # link that points to an inaccessible or nonexistent book.
    try:
        async with CalibreWebClient(connection, session) as client:
            await client.get_book(body.calibre_book_id)
    except CalibreWebError as exc:
        session.rollback()
        raise HTTPException(
            status_code=422,
            detail="The selected Calibre-Web book does not exist or is not accessible to this account.",
        ) from exc

    link = CalibreWebBookLink(
        connection_id=connection.id,
        librislog_book_id=book.id,
        library_id=body.library_id,
        calibre_book_id=body.calibre_book_id,
    )
    session.add(link)
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise HTTPException(status_code=409, detail="This Calibre-Web book is already linked.") from exc

    metadata_message = None
    try:
        async with CalibreWebClient(connection, session) as client:
            await _sync_metadata(client, session, book, link)
        upload.calibre_book_id = body.calibre_book_id
        upload.status = "completed"
        upload.updated_at = datetime.now(timezone.utc)
        session.add(upload)
        session.add(link)
        session.commit()
    except CalibreWebError as exc:
        session.rollback()
        metadata_message = str(exc)
        # Keep the verified explicit link. Metadata can be retried separately.
        upload = session.get(CalibreWebUpload, upload_id)
        if upload:
            upload.calibre_book_id = body.calibre_book_id
            upload.status = "completed"
            session.add(upload)
            session.commit()

    return _upload_read(upload, metadata_sync_error=metadata_message)


@router.post("/books/{book_id}/sync-metadata", response_model=MetadataSyncResponse)
async def sync_book_metadata(
    book_id: int,
    current_user: User = Depends(require_user),
    session: Session = Depends(get_session),
) -> MetadataSyncResponse:
    assert current_user.id is not None
    book = session.get(Book, book_id)
    if book is None or book.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Book not found.")
    connection = _get_connection(session, current_user.id)
    link = session.exec(
        select(CalibreWebBookLink).where(
            CalibreWebBookLink.connection_id == connection.id,
            CalibreWebBookLink.librislog_book_id == book_id,
        )
    ).first()
    if link is None:
        raise HTTPException(status_code=404, detail="This book is not linked to Calibre-Web.")

    try:
        async with CalibreWebClient(connection, session) as client:
            await client.get_book(link.calibre_book_id)
            await _sync_metadata(client, session, book, link)
        session.commit()
        return MetadataSyncResponse(synced=True)
    except CalibreWebError as exc:
        session.rollback()
        return MetadataSyncResponse(synced=False, message=str(exc))


async def _kobo_status(client: CalibreWebClient, connection: CalibreWebConnection, session: Session) -> dict:
    """Read CWNG's Kobo prerequisites without changing any remote settings."""
    account = await client.get_account()
    shelves = await client.list_shelves()
    features = client.me.get("features") or {}
    shelf = None

    if connection.kobo_shelf_id is not None:
        shelf = next(
            (
                item for item in shelves
                if item.get("id") == connection.kobo_shelf_id
                and item.get("is_owner") is True
                and item.get("is_public") is False
            ),
            None,
        )
    if shelf is None:
        matches = [
            item for item in shelves
            if item.get("name") == "Kobo"
            and item.get("is_owner") is True
            and item.get("is_public") is False
        ]
        if len(matches) > 1:
            raise CalibreWebError("More than one private shelf named Kobo is owned by this CWNG account.")
        shelf = matches[0] if matches else None

    if shelf is not None and isinstance(shelf.get("id"), int):
        connection.kobo_shelf_id = shelf["id"]
        session.add(connection)

    kobo_enabled = bool(features.get("kobo_sync"))
    smart_shelf_sync_enabled = bool(features.get("kobo_sync_magic_shelves"))
    selected_shelf_sync = bool(account.get("kobo_only_shelves_sync"))
    shelf_kobo_sync = bool(shelf and shelf.get("kobo_sync"))
    setup_completed = bool(connection.kobo_setup_completed)
    other_marked_shelves = [
        item for item in shelves
        if item.get("is_owner") is True
        and item.get("kobo_sync") is True
        and (shelf is None or item.get("id") != shelf.get("id"))
    ]
    ready = bool(
        kobo_enabled
        and not smart_shelf_sync_enabled
        and selected_shelf_sync
        and shelf
        and shelf_kobo_sync
        and setup_completed
        and not other_marked_shelves
    )

    message = None
    if not kobo_enabled:
        message = "Kobo sync is disabled globally in Calibre-Web NextGen."
    elif smart_shelf_sync_enabled:
        message = "CWNG smart-shelf sync is enabled; LibrisLog cannot guarantee that only the Kobo shelf will sync."
    elif not shelf:
        message = "The private Kobo shelf has not been created yet."
    elif not shelf_kobo_sync:
        message = "The Kobo shelf is not marked for Kobo synchronization."
    elif not selected_shelf_sync:
        message = "Selected-shelf synchronization is not enabled for this CWNG account."
    elif other_marked_shelves:
        message = "Other CWNG shelves are also selected for Kobo sync. Run the LibrisLog setup again to make the Kobo shelf the only selected shelf."

    return {
        "configured": True,
        "kobo_enabled": kobo_enabled,
        "smart_shelf_sync_enabled": smart_shelf_sync_enabled,
        "selected_shelf_sync": selected_shelf_sync,
        "shelf_exists": shelf is not None,
        "setup_completed": setup_completed,
        "shelf_id": shelf.get("id") if shelf else None,
        "shelf_name": shelf.get("name") if shelf else None,
        "shelf_kobo_sync": shelf_kobo_sync,
        "ready": ready,
        "message": message,
    }


@router.get("/kobo/status", response_model=KoboStatusResponse)
async def get_kobo_status(
    current_user: User = Depends(require_user),
    session: Session = Depends(get_session),
) -> KoboStatusResponse:
    connection = _get_connection(session, current_user.id)
    try:
        async with CalibreWebClient(connection, session) as client:
            status = await _kobo_status(client, connection, session)
        session.commit()
        return KoboStatusResponse(**status)
    except CalibreWebError as exc:
        session.rollback()
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.post("/kobo/setup", response_model=KoboStatusResponse)
async def setup_kobo_sync(
    body: KoboSetupRequest,
    current_user: User = Depends(require_user),
    session: Session = Depends(get_session),
) -> KoboStatusResponse:
    """Create the private Kobo shelf and switch this CWNG account to it.

    This is deliberately an explicit, confirmed operation: books outside the
    selected shelf leave the server-synced Kobo catalogue at the next device
    sync. It never deletes books, formats, or files from CWNG.
    """
    if not body.confirm_empty_selection:
        raise HTTPException(
            status_code=400,
            detail="Explicit confirmation is required before switching Kobo to an empty selected shelf.",
        )

    connection = _get_connection(session, current_user.id)
    try:
        async with CalibreWebClient(connection, session) as client:
            features = client.me.get("features") or {}
            if not features.get("kobo_sync"):
                raise CalibreWebError("Enable Kobo sync in CWNG's global server settings before setting up LibrisLog.")
            if features.get("kobo_sync_magic_shelves"):
                raise CalibreWebError(
                    "CWNG smart-shelf sync is enabled globally. Disable it first; otherwise additional smart shelves may still sync to Kobo."
                )

            shelves = await client.list_shelves()
            shelf = None
            if connection.kobo_shelf_id is not None:
                shelf = next(
                    (
                        item for item in shelves
                        if item.get("id") == connection.kobo_shelf_id
                        and item.get("is_owner") is True
                        and item.get("is_public") is False
                    ),
                    None,
                )
            if shelf is None:
                matches = [
                    item for item in shelves
                    if item.get("name") == "Kobo"
                    and item.get("is_owner") is True
                    and item.get("is_public") is False
                ]
                if len(matches) > 1:
                    raise CalibreWebError("More than one private shelf named Kobo is owned by this CWNG account.")
                shelf = matches[0] if matches else None

            if shelf is None:
                shelf = await client.create_shelf("Kobo", kobo_sync=True)
            if not isinstance(shelf.get("id"), int) or shelf.get("is_owner") is not True:
                raise CalibreWebError("CWNG did not confirm ownership of the private Kobo shelf.")

            if not shelf.get("kobo_sync"):
                shelf = await client.update_shelf(int(shelf["id"]), {"kobo_sync": True})
            if not shelf.get("kobo_sync"):
                raise CalibreWebError("CWNG did not enable Kobo synchronization for the Kobo shelf.")

            # Reusing a pre-existing shelf must not silently carry its old
            # contents into the new Kobo selection. Remove memberships only;
            # never call a book/file deletion endpoint.
            existing_book_ids = await client.get_shelf_book_ids(int(shelf["id"]))
            if len(existing_book_ids) > 100:
                raise CalibreWebError(
                    "The existing Kobo shelf contains more than 100 books. To avoid a long or partial cleanup, empty it first and retry setup."
                )
            for calibre_book_id in existing_book_ids:
                await client.remove_book_from_shelf(int(shelf["id"]), calibre_book_id)
            if await client.get_shelf_book_ids(int(shelf["id"])):
                raise CalibreWebError("CWNG did not confirm that the Kobo shelf is empty.")

            # The user explicitly chose an empty start. Clear other ordinary
            # shelf marks so they cannot silently keep feeding the Kobo.
            for other in shelves:
                other_id = other.get("id")
                if (
                    isinstance(other_id, int)
                    and other_id != shelf["id"]
                    and other.get("is_owner") is True
                    and other.get("kobo_sync") is True
                ):
                    updated_other = await client.update_shelf(other_id, {"kobo_sync": False})
                    if updated_other.get("kobo_sync"):
                        raise CalibreWebError(
                            "CWNG did not disable Kobo sync for one of the other ordinary shelves."
                        )

            account = await client.get_account()
            if not account.get("kobo_only_shelves_sync"):
                await client.update_account_profile({"kobo_only_shelves_sync": True})

            connection.kobo_shelf_id = int(shelf["id"])
            connection.kobo_setup_completed = True
            session.add(connection)
            status = await _kobo_status(client, connection, session)
            if not status["ready"]:
                raise CalibreWebError(status.get("message") or "CWNG Kobo setup could not be verified.")

        session.commit()
        return KoboStatusResponse(**status)
    except CalibreWebError as exc:
        session.rollback()
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.get("/kobo/books", response_model=KoboShelfResponse)
async def get_kobo_shelf_books(
    current_user: User = Depends(require_user),
    session: Session = Depends(get_session),
) -> KoboShelfResponse:
    """List the books on this user's verified private Kobo shelf."""
    connection = _get_connection(session, current_user.id)
    try:
        async with CalibreWebClient(connection, session) as client:
            status = await _kobo_status(client, connection, session)
            if not status["ready"] or status["shelf_id"] is None:
                session.commit()
                return KoboShelfResponse(ready=False, message=status.get("message"), books=[])

            calibre_ids = await client.get_shelf_book_ids(int(status["shelf_id"]))
            links = session.exec(
                select(CalibreWebBookLink).where(
                    CalibreWebBookLink.connection_id == connection.id,
                    CalibreWebBookLink.calibre_book_id.in_(calibre_ids),
                )
            ).all() if calibre_ids else []
            links_by_calibre_id = {link.calibre_book_id: link for link in links}
            authors_by_book_id = load_authors_batch(session, [link.librislog_book_id for link in links])
            books: list[KoboShelfBookRead] = []
            for calibre_book_id in calibre_ids:
                link = links_by_calibre_id.get(calibre_book_id)
                local_book = session.get(Book, link.librislog_book_id) if link else None
                if local_book is not None and local_book.user_id == current_user.id:
                    authors = authors_by_book_id.get(local_book.id or 0, [])
                    if not authors and local_book.author:
                        authors = [local_book.author]
                    books.append(KoboShelfBookRead(
                        calibre_book_id=calibre_book_id,
                        librislog_book_id=local_book.id,
                        title=local_book.title,
                        authors=authors,
                        cover_url=local_book.cover_url,
                    ))
                    continue

                remote = await client.get_book(calibre_book_id)
                raw_authors = remote.get("authors") or remote.get("author") or []
                if isinstance(raw_authors, str):
                    authors = [part.strip() for part in raw_authors.split(",") if part.strip()]
                elif isinstance(raw_authors, list):
                    authors = [
                        str(item.get("name") if isinstance(item, dict) else item).strip()
                        for item in raw_authors
                        if str(item.get("name") if isinstance(item, dict) else item).strip()
                    ]
                else:
                    authors = []
                books.append(KoboShelfBookRead(
                    calibre_book_id=calibre_book_id,
                    title=str(remote.get("title") or "Untitled"),
                    authors=authors,
                    cover_url=None,
                ))
        session.commit()
        return KoboShelfResponse(ready=True, books=books)
    except CalibreWebError as exc:
        session.rollback()
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.delete("/kobo/books/{calibre_book_id}", response_model=KoboSelectionResponse)
async def remove_kobo_shelf_book(
    calibre_book_id: int,
    current_user: User = Depends(require_user),
    session: Session = Depends(get_session),
) -> KoboSelectionResponse:
    """Remove a book from this user's Kobo shelf without deleting the book."""
    connection = _get_connection(session, current_user.id)
    try:
        async with CalibreWebClient(connection, session) as client:
            status = await _kobo_status(client, connection, session)
            if not status["ready"] or status["shelf_id"] is None:
                raise HTTPException(status_code=409, detail=status.get("message") or "Kobo sync is not ready.")
            shelf_id = int(status["shelf_id"])
            memberships = await client.get_book_shelves(calibre_book_id)
            if shelf_id not in memberships:
                raise HTTPException(status_code=404, detail="This book is not on the Kobo shelf.")
            await client.remove_book_from_shelf(shelf_id, calibre_book_id)
            if shelf_id in await client.get_book_shelves(calibre_book_id):
                raise CalibreWebError("CWNG did not confirm that the book was removed from the Kobo shelf.")
        session.commit()
        return KoboSelectionResponse(ready=True, linked=True, selected=False)
    except HTTPException:
        session.rollback()
        raise
    except CalibreWebError as exc:
        session.rollback()
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.get("/books/{book_id}/kobo-selection", response_model=KoboSelectionResponse)
async def get_book_kobo_selection(
    book_id: int,
    current_user: User = Depends(require_user),
    session: Session = Depends(get_session),
) -> KoboSelectionResponse:
    book = session.get(Book, book_id)
    if book is None or book.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Book not found.")
    connection = _get_connection(session, current_user.id)
    link = session.exec(
        select(CalibreWebBookLink).where(
            CalibreWebBookLink.connection_id == connection.id,
            CalibreWebBookLink.librislog_book_id == book_id,
        )
    ).first()
    if link is None:
        return KoboSelectionResponse(ready=False, linked=False, message="Link this book to CWNG before selecting it for Kobo.")

    try:
        async with CalibreWebClient(connection, session) as client:
            status = await _kobo_status(client, connection, session)
            selected = False
            if status["ready"] and status["shelf_id"] is not None:
                selected = int(status["shelf_id"]) in await client.get_book_shelves(link.calibre_book_id)
        session.commit()
        return KoboSelectionResponse(
            ready=bool(status["ready"]),
            linked=True,
            selected=selected,
            message=status.get("message"),
        )
    except CalibreWebError as exc:
        session.rollback()
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.put("/books/{book_id}/kobo-selection", response_model=KoboSelectionResponse)
async def update_book_kobo_selection(
    book_id: int,
    body: KoboSelectionRequest,
    current_user: User = Depends(require_user),
    session: Session = Depends(get_session),
) -> KoboSelectionResponse:
    """Add/remove only CWNG shelf membership; never delete the CWNG book or file."""
    book = session.get(Book, book_id)
    if book is None or book.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Book not found.")
    connection = _get_connection(session, current_user.id)
    link = session.exec(
        select(CalibreWebBookLink).where(
            CalibreWebBookLink.connection_id == connection.id,
            CalibreWebBookLink.librislog_book_id == book_id,
        )
    ).first()
    if link is None:
        raise HTTPException(status_code=409, detail="Link this book to CWNG before selecting it for Kobo.")

    try:
        async with CalibreWebClient(connection, session) as client:
            status = await _kobo_status(client, connection, session)
            if not status["ready"] or status["shelf_id"] is None:
                raise HTTPException(status_code=409, detail=status.get("message") or "Kobo sync is not ready.")
            shelf_id = int(status["shelf_id"])
            memberships = await client.get_book_shelves(link.calibre_book_id)
            is_selected = shelf_id in memberships

            if body.selected and not is_selected:
                remote_book = await client.get_book(link.calibre_book_id)
                supported_formats = _book_formats(remote_book) & {"EPUB", "PDF"}
                if not supported_formats:
                    raise HTTPException(
                        status_code=422,
                        detail="This CWNG book has no EPUB or PDF file that can be sent to Kobo.",
                    )
                await client.add_book_to_shelf(shelf_id, link.calibre_book_id)
                is_selected = shelf_id in await client.get_book_shelves(link.calibre_book_id)
                if not is_selected:
                    raise CalibreWebError("CWNG did not confirm that the book was added to the Kobo shelf.")
            elif not body.selected and is_selected:
                await client.remove_book_from_shelf(shelf_id, link.calibre_book_id)
                is_selected = shelf_id in await client.get_book_shelves(link.calibre_book_id)
                if is_selected:
                    raise CalibreWebError("CWNG did not confirm that the book was removed from the Kobo shelf.")

        session.commit()
        return KoboSelectionResponse(ready=True, linked=True, selected=is_selected)
    except HTTPException:
        session.rollback()
        raise
    except CalibreWebError as exc:
        session.rollback()
        raise HTTPException(status_code=502, detail=str(exc)) from exc
