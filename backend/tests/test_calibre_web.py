"""Tests for the Calibre-Web NextGen integration boundary."""

import asyncio
import json
import socket
import zipfile
from io import BytesIO
from fastapi import UploadFile

import httpx
import pytest

from app.auth import decrypt_api_key, encrypt_api_key
from app.routers import calibre_web as calibre_web_router
from app.models import Book, CalibreWebBookLink, CalibreWebConnection, CalibreWebUpload, User
from sqlmodel import select
from app.routers.calibre_web import (
    _apply_task_status,
    _book_formats,
    _metadata_payload,
    _task_for_upload,
    _validate_ebook_file,
)
from app.services.calibre_web_client import (
    CalibreWebClient,
    CalibreWebError,
    _PinnedDNSBackend,
    _resolve_public_addresses,
    normalize_calibre_web_url,
)


class _SessionStub:
    def add(self, _model) -> None:
        pass


def _auth_payload() -> dict:
    return {
        "name": "Reader One",
        "role": {"upload": True, "edit": True},
        "features": {"uploading": True},
    }


def test_normalize_calibre_web_url_requires_public_https(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))],
    )
    assert normalize_calibre_web_url("https://ebooks.example.com/") == "https://ebooks.example.com"

    with pytest.raises(ValueError):
        normalize_calibre_web_url("http://ebooks.example.com")
    with pytest.raises(ValueError):
        normalize_calibre_web_url("https://127.0.0.1")
    with pytest.raises(ValueError, match="invalid port"):
        normalize_calibre_web_url("https://ebooks.example.com:invalid")


def test_pinned_dns_backend_connects_to_validated_ip_not_hostname() -> None:
    class FakeBackend:
        def __init__(self):
            self.connected_host = None

        async def connect_tcp(self, host, port, **kwargs):
            self.connected_host = host
            return "stream"

        async def sleep(self, seconds):
            return None

    async def run() -> None:
        backend = _PinnedDNSBackend("ebooks.example.com", 443, ("8.8.8.8",))
        fake = FakeBackend()
        backend.backend = fake  # type: ignore[assignment]
        assert await backend.connect_tcp("ebooks.example.com", 443) == "stream"
        assert fake.connected_host == "8.8.8.8"
        with pytest.raises(OSError, match="unexpected destination"):
            await backend.connect_tcp("127.0.0.1", 443)

    asyncio.run(run())


def test_resolver_returns_only_public_addresses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 443)),
        ],
    )
    assert _resolve_public_addresses("ebooks.example.com", 443) == ("8.8.8.8", "1.1.1.1")


def test_normalize_calibre_web_url_rejects_private_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.10", 443))],
    )
    with pytest.raises(ValueError, match="public IP"):
        normalize_calibre_web_url("https://ebooks.example.com")


def test_cw_client_logs_in_and_reuses_encrypted_session(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))],
    )
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.endswith("/auth/csrf"):
            return httpx.Response(
                200,
                json={"csrf_token": "csrf-test-token"},
                headers={"set-cookie": "session=authenticated; Path=/; HttpOnly; Secure"},
            )
        if request.url.path.endswith("/auth/login"):
            payload = json.loads(request.content.decode("utf-8"))
            assert payload == {"username": "reader", "password": "secret"}
            assert request.headers.get("x-csrftoken") == "csrf-test-token"
            return httpx.Response(
                200,
                json=_auth_payload(),
                headers={"set-cookie": "session=authenticated; Path=/; HttpOnly; Secure"},
            )
        if request.url.path.endswith("/auth/me"):
            assert "session=authenticated" in request.headers.get("cookie", "")
            return httpx.Response(200, json=_auth_payload())
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    connection = CalibreWebConnection(
        user_id=1,
        base_url="https://ebooks.example.com",
        username="reader",
        password_encrypted=encrypt_api_key("secret"),
    )

    async def run() -> None:
        async with CalibreWebClient(
            connection,
            _SessionStub(),  # type: ignore[arg-type]
            transport=httpx.MockTransport(handler),
        ) as client:
            client.require_upload_permission()
            client.require_edit_permission()
            assert client.me["name"] == "Reader One"
            assert client.me["role"]["upload"] is True

        cookie = decrypt_api_key(connection.session_cookie_encrypted or "")
        assert cookie == "session=authenticated"

        first_login_count = sum(request.url.path.endswith("/auth/login") for request in requests)
        assert first_login_count == 1

        # A second client restores the encrypted cookie and does not hit login.
        async with CalibreWebClient(
            connection,
            _SessionStub(),  # type: ignore[arg-type]
            transport=httpx.MockTransport(handler),
        ) as client:
            assert client.me["role"]["edit"] is True

        assert sum(request.url.path.endswith("/auth/login") for request in requests) == 1

    asyncio.run(run())


def test_cw_client_refuses_account_without_upload_permission(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))],
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/auth/csrf"):
            return httpx.Response(
                200,
                json={"csrf_token": "csrf-test-token"},
                headers={"set-cookie": "session=authenticated; Path=/; HttpOnly; Secure"},
            )
        if request.url.path.endswith("/auth/login"):
            return httpx.Response(200, json={
                "role": {"upload": False, "edit": True},
                "features": {"uploading": True},
            })
        if request.url.path.endswith("/auth/me"):
            return httpx.Response(200, json={
                "role": {"upload": False, "edit": True},
                "features": {"uploading": True},
            })
        raise AssertionError(f"Unexpected request: {request.url}")

    connection = CalibreWebConnection(
        user_id=1,
        base_url="https://ebooks.example.com",
        username="reader",
        password_encrypted=encrypt_api_key("secret"),
    )

    async def run() -> None:
        async with CalibreWebClient(
            connection,
            _SessionStub(),  # type: ignore[arg-type]
            transport=httpx.MockTransport(handler),
        ) as client:
            with pytest.raises(CalibreWebError, match="upload permission"):
                client.require_upload_permission()

    asyncio.run(run())


def test_upload_task_correlation_uses_new_task_and_filename() -> None:
    tasks = [
        {"task_id": "old", "user": "Reader One", "taskMessage": "Upload: book.epub"},
        {"task_id": "wrong-user", "user": "Administrator", "taskMessage": "Upload done: book.epub"},
        {"task_id": "new", "user": "Reader One", "taskMessage": "Upload done: book.epub"},
        {"task_id": "other", "user": "Reader One", "taskMessage": "Upload done: another.epub"},
    ]
    # CWNG task.user is serialize_user(user).name, not the login username.
    match = _task_for_upload(tasks, {"old", "other"}, "book.epub", "Reader One")
    assert match is not None
    assert match["task_id"] == "new"


def test_upload_task_correlation_falls_back_to_one_new_task_for_same_user() -> None:
    tasks = [
        {
            "task_id": "generic-upload",
            "user": "Reader One",
            "taskMessage": "Upload: Upload done, processing, please wait...",
        },
        {
            "task_id": "other-user",
            "user": "Administrator",
            "taskMessage": "Upload: Upload done, processing, please wait...",
        },
    ]
    match = _task_for_upload(tasks, set(), "book.epub", "Reader One")
    assert match is not None
    assert match["task_id"] == "generic-upload"


def test_upload_task_correlation_prefers_filename_match_over_generic_task() -> None:
    tasks = [
        {
            "task_id": "generic",
            "user": "Reader One",
            "taskMessage": "Upload done, processing, please wait...",
        },
        {
            "task_id": "filename-match",
            "user": "Reader One",
            "taskMessage": "Upload done: book.epub",
        },
    ]
    match = _task_for_upload(tasks, set(), "book.epub", "Reader One")
    assert match is not None
    assert match["task_id"] == "filename-match"


def test_upload_task_correlation_refuses_ambiguous_generic_tasks() -> None:
    tasks = [
        {
            "task_id": "generic-1",
            "user": "Reader One",
            "taskMessage": "Upload done, processing, please wait...",
        },
        {
            "task_id": "generic-2",
            "user": "Reader One",
            "taskMessage": "Upload done, processing, please wait...",
        },
    ]
    assert _task_for_upload(tasks, set(), "book.epub", "Reader One") is None


def test_upload_task_correlation_ignores_preexisting_generic_tasks() -> None:
    tasks = [
        {
            "task_id": "already-running",
            "user": "Reader One",
            "taskMessage": "Upload done, processing, please wait...",
        },
    ]
    assert _task_for_upload(
        tasks, {"already-running"}, "book.epub", "Reader One"
    ) is None


def test_upload_task_correlation_unescapes_cwng_display_name() -> None:
    tasks = [
        {
            "task_id": "escaped-user",
            "user": "Reader &amp; Writer",
            "taskMessage": "Upload done: book.epub",
        },
    ]
    match = _task_for_upload(tasks, set(), "book.epub", "Reader & Writer")
    assert match is not None
    assert match["task_id"] == "escaped-user"


def test_upload_task_correlation_fails_closed_without_display_name() -> None:
    tasks = [
        {"task_id": "new", "user": "Reader One", "taskMessage": "Upload done: book.epub"},
    ]
    assert _task_for_upload(tasks, set(), "book.epub") is None
    assert _task_for_upload(tasks, set(), "book.epub", "") is None
    assert _task_for_upload(
        [{"task_id": "missing-user", "taskMessage": "Upload done: book.epub"}],
        set(), "book.epub", "Reader One",
    ) is None


def test_upload_task_correlation_refuses_ambiguous_candidates() -> None:
    tasks = [
        {"task_id": "new-1", "user": "Reader One", "taskMessage": "Upload done: book.epub"},
        {"task_id": "new-2", "user": "Reader One", "taskMessage": "Upload done: book.epub"},
    ]
    assert _task_for_upload(tasks, set(), "book.epub", "Reader One") is None


@pytest.mark.parametrize(
    ("stat_value", "expected"),
    [
        (0, "queued"),
        (2, "processing"),
        (3, "needs_match"),
        (1, "failed"),
        (4, "failed"),
        (5, "failed"),
    ],
)
def test_upload_status_mapping(stat_value: int, expected: str) -> None:
    from app.models import CalibreWebUpload

    upload = CalibreWebUpload(
        connection_id=1,
        librislog_book_id=1,
        filename="book.epub",
        file_format="EPUB",
    )
    _apply_task_status(upload, {"task_id": "task-1", "stat": stat_value})
    assert upload.status == expected


def test_cw_book_formats_accepts_serialized_format_objects() -> None:
    assert _book_formats({
        "formats": [
            {"format": "EPUB", "size_bytes": 100},
            {"format": "PDF", "size_bytes": 200},
            "MOBI",
            {"other": "ignored"},
        ]
    }) == {"EPUB", "PDF", "MOBI"}


def test_catalogue_projection_excludes_reading_data() -> None:
    book = Book(
        title="Example",
        publisher="Publisher",
        published_year=2024,
        blurb="Public description",
        notes="Private note",
        rating=5,
    )
    payload = _metadata_payload(book, ["Author One", "Author Two"])
    assert payload == {
        "title": "Example",
        "authors": "Author One & Author Two",
        "publishers": "Publisher",
        "pubdate": "2024-01-01",
        "comments": "Public description",
    }
    assert "rating" not in payload
    assert "notes" not in payload
    assert "reading_status" not in payload



def test_catalogue_projection_does_not_clear_unknown_remote_fields() -> None:
    book = Book(title="Example", publisher=None, published_year=None, blurb=None, isbn=None)
    payload = _metadata_payload(book, [])
    assert payload == {"title": "Example"}


def test_catalogue_projection_updates_only_a_matching_integer_pages_column() -> None:
    book = Book(title="Example", page_count=352)
    payload = _metadata_payload(
        book,
        [],
        [],
        [
            {"id": 3, "name": "pages", "label": "Pages", "datatype": "int"},
            {"id": 4, "name": "status", "label": "Status", "datatype": "text"},
        ],
    )
    assert payload["custom_column_3"] == "352"
    assert "custom_column_4" not in payload


def test_catalogue_projection_does_not_clear_pages_when_page_count_is_unknown() -> None:
    book = Book(title="Example", page_count=0)
    payload = _metadata_payload(
        book,
        [],
        [],
        [{"id": 3, "name": "pages", "label": "Pages", "datatype": "int"}],
    )
    assert not any(key.startswith("custom_column_") for key in payload)


def test_catalogue_projection_updates_isbn_without_dropping_other_identifiers() -> None:
    book = Book(title="Example", isbn="9781234567890")
    payload = _metadata_payload(
        book,
        ["Author"],
        [
            {"type": "asin", "val": "B000000000"},
            {"type": "isbn", "val": "9780000000000"},
        ],
    )
    assert payload["identifiers"] == [
        {"type": "asin", "val": "B000000000"},
        {"type": "isbn", "val": "9781234567890"},
    ]


def test_calibre_web_upload_and_book_routes_are_user_scoped(client, session, create_user_with_key) -> None:
    owner = session.exec(select(User).where(User.email == "test@example.com")).first()
    assert owner is not None and owner.id is not None
    other_user, other_key = create_user_with_key(email="other@example.com")
    assert other_user.id is not None

    owner_connection = CalibreWebConnection(
        user_id=owner.id,
        base_url="https://ebooks.owner.example",
        username="owner",
        password_encrypted=encrypt_api_key("owner-secret"),
    )
    other_connection = CalibreWebConnection(
        user_id=other_user.id,
        base_url="https://ebooks.other.example",
        username="other",
        password_encrypted=encrypt_api_key("other-secret"),
    )
    owner_book = Book(title="Private book", user_id=owner.id)
    session.add_all([owner_connection, other_connection, owner_book])
    session.commit()
    session.refresh(owner_connection)
    session.refresh(owner_book)
    assert owner_connection.id is not None and owner_book.id is not None

    upload = CalibreWebUpload(
        connection_id=owner_connection.id,
        librislog_book_id=owner_book.id,
        filename="private.epub",
        file_format="EPUB",
        status="queued",
    )
    session.add(upload)
    session.commit()
    session.refresh(upload)
    assert upload.id is not None

    client.headers["X-API-Key"] = other_key
    assert client.get(f"/api/calibre-web/books/{owner_book.id}/files").status_code == 404
    assert client.get(f"/api/calibre-web/uploads/{upload.id}").status_code == 404


def test_existing_calibre_web_book_link_route_succeeds(client, session, monkeypatch) -> None:
    owner = session.exec(select(User).where(User.email == "test@example.com")).first()
    assert owner is not None and owner.id is not None
    connection = CalibreWebConnection(
        user_id=owner.id,
        base_url="https://ebooks.example.com",
        username="reader",
        password_encrypted=encrypt_api_key("secret"),
    )
    book = Book(title="Linked book", user_id=owner.id)
    session.add_all([connection, book])
    session.commit()
    session.refresh(book)

    class FakeCalibreWebClient:
        def __init__(self, _connection, _session):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            pass

        async def get_book(self, _book_id):
            return {"identifiers": [], "custom_columns": []}

        def require_edit_permission(self):
            pass

        async def update_book_metadata(self, _book_id, _metadata):
            return {}

    monkeypatch.setattr(calibre_web_router, "CalibreWebClient", FakeCalibreWebClient)
    response = client.post(
        f"/api/calibre-web/books/{book.id}/link",
        json={"calibre_book_id": 42, "library_id": "default"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["linked"] is True
    assert response.json()["calibre_book_id"] == 42


def test_calibre_web_upload_route_reserves_and_tracks_upload(client, session, monkeypatch) -> None:
    owner = session.exec(select(User).where(User.email == "test@example.com")).first()
    assert owner is not None and owner.id is not None
    connection = CalibreWebConnection(
        user_id=owner.id,
        base_url="https://ebooks.example.com",
        username="reader",
        password_encrypted=encrypt_api_key("secret"),
    )
    book = Book(title="Upload book", user_id=owner.id)
    session.add_all([connection, book])
    session.commit()
    session.refresh(book)

    class FakeCalibreWebClient:
        def __init__(self, _connection, _session):
            self.me = {"name": "Reader One"}
            self.task_reads = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            pass

        def require_upload_permission(self):
            pass

        async def get_tasks(self):
            self.task_reads += 1
            if self.task_reads == 1:
                return []
            return [{
                "task_id": "task-1",
                "taskMessage": "Uploading sample.epub",
                "user": "Reader One",
                "stat": 2,
            }]

        async def upload_new_book(self, _filename, _file):
            return {"queued": ["sample.epub"], "errors": []}

    monkeypatch.setattr(calibre_web_router, "CalibreWebClient", FakeCalibreWebClient)
    content = BytesIO()
    with zipfile.ZipFile(content, "w") as archive:
        archive.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        archive.writestr("META-INF/container.xml", "<container/>")
    content.seek(0)

    response = client.post(
        f"/api/calibre-web/books/{book.id}/upload",
        files={"file": ("sample.epub", content.getvalue(), "application/epub+zip")},
    )
    assert response.status_code == 202, response.text
    payload = response.json()
    assert payload["filename"] == "sample.epub"
    assert payload["calibre_task_id"] == "task-1"
    assert payload["status"] == "processing"

    duplicate_content = BytesIO(content.getvalue())
    duplicate_response = client.post(
        f"/api/calibre-web/books/{book.id}/upload",
        files={"file": ("sample.epub", duplicate_content, "application/epub+zip")},
    )
    assert duplicate_response.status_code == 409, duplicate_response.text

    stored = session.exec(
        select(CalibreWebUpload).where(CalibreWebUpload.filename == "sample.epub")
    ).first()
    assert stored is not None
    assert stored.status == "processing"


def test_linked_book_format_replacement_requires_confirmation_and_attaches_to_same_book(
    client, session, monkeypatch
) -> None:
    owner = session.exec(select(User).where(User.email == "test@example.com")).first()
    assert owner is not None and owner.id is not None
    connection = CalibreWebConnection(
        user_id=owner.id,
        base_url="https://ebooks.example.com",
        username="reader",
        password_encrypted=encrypt_api_key("secret"),
    )
    book = Book(title="Already linked", user_id=owner.id)
    session.add_all([connection, book])
    session.commit()
    session.refresh(connection)
    session.refresh(book)
    assert connection.id is not None and book.id is not None
    session.add(CalibreWebBookLink(
        connection_id=connection.id,
        librislog_book_id=book.id,
        calibre_book_id=42,
    ))
    session.commit()

    format_uploads: list[tuple[int, str]] = []

    class FakeCalibreWebClient:
        def __init__(self, _connection, _session):
            self.me = {"name": "Reader One"}
            self.task_reads = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            pass

        def require_upload_permission(self):
            pass

        async def get_book(self, calibre_book_id):
            assert calibre_book_id == 42
            return {"formats": [{"format": "PDF"}]}

        async def get_tasks(self):
            self.task_reads += 1
            if self.task_reads == 1:
                return []
            return [{
                "task_id": "format-task-1",
                "taskMessage": "Uploading replacement.pdf",
                "user": "Reader One",
                "stat": 2,
            }]

        async def add_book_format(self, calibre_book_id, filename, _file):
            format_uploads.append((calibre_book_id, filename))
            return {"queued": filename}

        async def upload_new_book(self, *_args):
            raise AssertionError("A linked book must receive a format attachment, not a new-book upload.")

    monkeypatch.setattr(calibre_web_router, "CalibreWebClient", FakeCalibreWebClient)

    refused = client.post(
        f"/api/calibre-web/books/{book.id}/upload",
        files={"file": ("replacement.pdf", b"%PDF-1.7 replacement", "application/pdf")},
    )
    assert refused.status_code == 409, refused.text
    assert format_uploads == []
    assert session.exec(
        select(CalibreWebUpload).where(CalibreWebUpload.librislog_book_id == book.id)
    ).first() is None

    accepted = client.post(
        f"/api/calibre-web/books/{book.id}/upload",
        data={"replace_existing": "true"},
        files={"file": ("replacement.pdf", b"%PDF-1.7 replacement", "application/pdf")},
    )
    assert accepted.status_code == 202, accepted.text
    payload = accepted.json()
    assert payload["status"] == "processing"
    assert payload["calibre_task_id"] == "format-task-1"
    assert payload["calibre_book_id"] == 42
    assert format_uploads == [(42, "replacement.pdf")]


def test_active_calibre_web_upload_filename_is_unique_per_connection(session) -> None:
    owner = User(
        firstname="Test",
        lastname="Reader",
        email="calibre-upload-index@example.com",
        hashed_password="test-hash",
    )
    session.add(owner)
    session.commit()
    session.refresh(owner)
    assert owner.id is not None
    connection = CalibreWebConnection(
        user_id=owner.id,
        base_url="https://ebooks.example.com",
        username="reader",
        password_encrypted=encrypt_api_key("secret"),
    )
    first_book = Book(title="First", user_id=owner.id)
    second_book = Book(title="Second", user_id=owner.id)
    session.add_all([connection, first_book, second_book])
    session.commit()
    session.refresh(connection)
    session.refresh(first_book)
    session.refresh(second_book)
    assert connection.id is not None
    assert first_book.id is not None and second_book.id is not None

    session.add(CalibreWebUpload(
        connection_id=connection.id,
        librislog_book_id=first_book.id,
        filename="same.epub",
        file_format="EPUB",
        status="queued",
    ))
    session.commit()

    from sqlalchemy.exc import IntegrityError

    session.add(CalibreWebUpload(
        connection_id=connection.id,
        librislog_book_id=second_book.id,
        filename="same.epub",
        file_format="EPUB",
        status="processing",
    ))
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()

    active = session.exec(select(CalibreWebUpload).where(
        CalibreWebUpload.connection_id == connection.id,
        CalibreWebUpload.filename == "same.epub",
    )).first()
    assert active is not None
    active.status = "needs_match"
    session.add(active)
    session.commit()

    # A completed ingest awaiting explicit matching still reserves its filename.
    session.add(CalibreWebUpload(
        connection_id=connection.id,
        librislog_book_id=second_book.id,
        filename="same.epub",
        file_format="EPUB",
        status="queued",
    ))
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()

    active = session.exec(select(CalibreWebUpload).where(
        CalibreWebUpload.connection_id == connection.id,
        CalibreWebUpload.filename == "same.epub",
    )).first()
    assert active is not None
    active.status = "failed"
    session.add(active)
    session.commit()

    # Failed records do not reserve the filename; a later retry is allowed.
    session.add(CalibreWebUpload(
        connection_id=connection.id,
        librislog_book_id=second_book.id,
        filename="same.epub",
        file_format="EPUB",
        status="queued",
    ))
    session.commit()


def test_only_one_active_calibre_web_upload_is_allowed_per_book(session) -> None:
    owner = User(
        firstname="Test",
        lastname="Reader",
        email="calibre-upload-book-index@example.com",
        hashed_password="test-hash",
    )
    session.add(owner)
    session.commit()
    session.refresh(owner)
    assert owner.id is not None
    connection = CalibreWebConnection(
        user_id=owner.id,
        base_url="https://ebooks.example.com",
        username="reader",
        password_encrypted=encrypt_api_key("secret"),
    )
    book = Book(title="Format reservation", user_id=owner.id)
    session.add_all([connection, book])
    session.commit()
    session.refresh(connection)
    session.refresh(book)
    assert connection.id is not None and book.id is not None

    first = CalibreWebUpload(
        connection_id=connection.id,
        librislog_book_id=book.id,
        filename="first.epub",
        file_format="EPUB",
        status="queued",
    )
    session.add(first)
    session.commit()

    from sqlalchemy.exc import IntegrityError

    session.add(CalibreWebUpload(
        connection_id=connection.id,
        librislog_book_id=book.id,
        filename="different-name.pdf",
        file_format="PDF",
        status="processing",
    ))
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()

    first = session.exec(select(CalibreWebUpload).where(
        CalibreWebUpload.filename == "first.epub"
    )).one()
    first.status = "needs_match"
    session.add(first)
    session.commit()

    # A completed ingest awaiting matching reserves the whole local book until it is resolved.
    session.add(CalibreWebUpload(
        connection_id=connection.id,
        librislog_book_id=book.id,
        filename="third-name.pdf",
        file_format="PDF",
        status="queued",
    ))
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()

    first = session.exec(select(CalibreWebUpload).where(
        CalibreWebUpload.filename == "first.epub"
    )).one()
    first.status = "completed"
    session.add(first)
    session.commit()

    session.add(CalibreWebUpload(
        connection_id=connection.id,
        librislog_book_id=book.id,
        filename="different-name.pdf",
        file_format="PDF",
        status="queued",
    ))
    session.commit()


def test_ebook_upload_checks_pdf_and_epub_signatures() -> None:
    pdf = UploadFile(filename="valid.pdf", file=BytesIO(b"%PDF-1.7 sample"))
    invalid_pdf = UploadFile(filename="fake.pdf", file=BytesIO(b"not a pdf"))
    assert _validate_ebook_file(pdf, ".pdf") is True
    assert _validate_ebook_file(invalid_pdf, ".pdf") is False

    epub_bytes = BytesIO()
    with zipfile.ZipFile(epub_bytes, "w") as archive:
        archive.writestr(
            "mimetype",
            "application/epub+zip",
            compress_type=zipfile.ZIP_STORED,
        )
        archive.writestr("OEBPS/content.opf", "<package/>")
    epub_bytes.seek(0)
    epub = UploadFile(filename="valid.epub", file=epub_bytes)
    invalid_epub = UploadFile(filename="fake.epub", file=BytesIO(b"not a zip"))

    compressed_mimetype_bytes = BytesIO()
    with zipfile.ZipFile(compressed_mimetype_bytes, "w") as archive:
        archive.writestr(
            "mimetype",
            "application/epub+zip",
            compress_type=zipfile.ZIP_DEFLATED,
        )
    compressed_mimetype_bytes.seek(0)
    compressed_mimetype = UploadFile(
        filename="compressed.epub",
        file=compressed_mimetype_bytes,
    )

    misplaced_mimetype_bytes = BytesIO()
    with zipfile.ZipFile(misplaced_mimetype_bytes, "w") as archive:
        archive.writestr("META-INF/container.xml", "<container/>")
        archive.writestr(
            "mimetype",
            "application/epub+zip",
            compress_type=zipfile.ZIP_STORED,
        )
    misplaced_mimetype_bytes.seek(0)
    misplaced_mimetype = UploadFile(
        filename="misplaced.epub",
        file=misplaced_mimetype_bytes,
    )

    assert _validate_ebook_file(epub, ".epub") is True
    assert _validate_ebook_file(invalid_epub, ".epub") is False
    assert _validate_ebook_file(compressed_mimetype, ".epub") is False
    assert _validate_ebook_file(misplaced_mimetype, ".epub") is False



def _valid_epub_bytes() -> bytes:
    content = BytesIO()
    with zipfile.ZipFile(content, "w") as archive:
        archive.writestr(
            "mimetype",
            "application/epub+zip",
            compress_type=zipfile.ZIP_STORED,
        )
        archive.writestr("META-INF/container.xml", "<container/>")
    return content.getvalue()


def test_uncertain_upload_transport_keeps_reservation_and_blocks_retry(
    client, session, monkeypatch
) -> None:
    owner = session.exec(select(User).where(User.email == "test@example.com")).first()
    assert owner is not None and owner.id is not None
    connection = CalibreWebConnection(
        user_id=owner.id,
        base_url="https://ebooks.example.com",
        username="reader",
        password_encrypted=encrypt_api_key("secret"),
    )
    book = Book(title="Uncertain upload", user_id=owner.id)
    session.add_all([connection, book])
    session.commit()
    session.refresh(book)

    upload_attempts = 0

    class FakeCalibreWebClient:
        def __init__(self, _connection, _session):
            self.me = {"name": "Reader One"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            pass

        def require_upload_permission(self):
            pass

        async def get_tasks(self):
            return []

        async def upload_new_book(self, _filename, _file):
            nonlocal upload_attempts
            upload_attempts += 1
            raise CalibreWebError("Upload response timed out.") from httpx.ReadTimeout(
                "simulated timeout"
            )

    monkeypatch.setattr(calibre_web_router, "CalibreWebClient", FakeCalibreWebClient)
    payload = _valid_epub_bytes()

    response = client.post(
        f"/api/calibre-web/books/{book.id}/upload",
        files={"file": ("uncertain.epub", payload, "application/epub+zip")},
    )
    assert response.status_code == 202, response.text
    result = response.json()
    assert result["status"] == "queued"
    assert "may have reached Calibre-Web" in result["error_message"]

    retry = client.post(
        f"/api/calibre-web/books/{book.id}/upload",
        files={"file": ("uncertain.epub", payload, "application/epub+zip")},
    )
    assert retry.status_code == 409, retry.text
    assert upload_attempts == 1

    stored = session.exec(
        select(CalibreWebUpload).where(CalibreWebUpload.filename == "uncertain.epub")
    ).one()
    assert stored.status == "queued"


def test_upload_task_lookup_timeout_can_be_reconciled_by_later_poll(
    client, session, monkeypatch
) -> None:
    owner = session.exec(select(User).where(User.email == "test@example.com")).first()
    assert owner is not None and owner.id is not None
    connection = CalibreWebConnection(
        user_id=owner.id,
        base_url="https://ebooks.example.com",
        username="reader",
        password_encrypted=encrypt_api_key("secret"),
    )
    book = Book(title="Recoverable upload", user_id=owner.id)
    session.add_all([connection, book])
    session.commit()
    session.refresh(book)

    task_reads = 0

    class FakeCalibreWebClient:
        def __init__(self, _connection, _session):
            self.me = {"name": "Reader One"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            pass

        def require_upload_permission(self):
            pass

        async def get_tasks(self):
            nonlocal task_reads
            task_reads += 1
            if task_reads == 1:
                return []
            if task_reads == 2:
                raise CalibreWebError("Task lookup timed out.") from httpx.ReadTimeout(
                    "simulated timeout"
                )
            return [{
                "task_id": "recovered-task",
                "taskMessage": "Uploading recoverable.epub",
                "user": "Reader One",
                "stat": 2,
            }]

        async def upload_new_book(self, _filename, _file):
            return {"queued": ["recoverable.epub"], "errors": []}

    monkeypatch.setattr(calibre_web_router, "CalibreWebClient", FakeCalibreWebClient)
    response = client.post(
        f"/api/calibre-web/books/{book.id}/upload",
        files={
            "file": (
                "recoverable.epub",
                _valid_epub_bytes(),
                "application/epub+zip",
            )
        },
    )
    assert response.status_code == 202, response.text
    initial = response.json()
    assert initial["status"] == "queued"
    assert initial["calibre_task_id"] is None

    poll = client.get(f"/api/calibre-web/uploads/{initial['id']}")
    assert poll.status_code == 200, poll.text
    recovered = poll.json()
    assert recovered["status"] == "processing"
    assert recovered["calibre_task_id"] == "recovered-task"

def test_cw_client_kobo_api_uses_account_and_shelf_routes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))],
    )
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        path = request.url.path
        if path.endswith("/auth/csrf"):
            return httpx.Response(
                200,
                json={"csrf_token": "csrf-test-token"},
                headers={"set-cookie": "session=authenticated; Path=/; HttpOnly; Secure"},
            )
        if path.endswith("/auth/login") or path.endswith("/auth/me"):
            return httpx.Response(200, json={
                "name": "Reader One",
                "role": {"upload": True, "edit": True},
                "features": {"uploading": True, "kobo_sync": True},
            })
        if path.endswith("/account") and request.method == "GET":
            return httpx.Response(200, json={"kobo_only_shelves_sync": False})
        if path.endswith("/account/profile"):
            assert request.headers.get("x-csrftoken") == "csrf-test-token"
            assert json.loads(request.content.decode("utf-8")) == {"kobo_only_shelves_sync": True}
            return httpx.Response(200, json={"kobo_only_shelves_sync": True})
        if path.endswith("/shelves") and request.method == "GET":
            return httpx.Response(200, json={"items": []})
        if path.endswith("/shelves") and request.method == "POST":
            assert request.headers.get("x-csrftoken") == "csrf-test-token"
            assert json.loads(request.content.decode("utf-8")) == {
                "name": "Kobo", "is_public": False, "kobo_sync": True
            }
            return httpx.Response(201, json={"id": 7, "name": "Kobo", "is_owner": True, "is_public": False, "kobo_sync": True})
        if path.endswith("/shelves/7") and request.method == "POST":
            return httpx.Response(200, json={"id": 7, "name": "Kobo", "is_owner": True, "is_public": False, "kobo_sync": True})
        if path.endswith("/shelves/7") and request.method == "GET":
            assert request.url.params.get("select_all") == "true"
            return httpx.Response(200, json={"ids": [], "total": 0})
        if path.endswith("/books/42/shelves"):
            return httpx.Response(200, json={"shelf_ids": [7]})
        if path.endswith("/shelves/7/books/42"):
            return httpx.Response(200, json={"shelf_id": 7, "book_id": 42, "on_shelf": True})
        if path.endswith("/shelves/7/books/42/delete"):
            return httpx.Response(204)
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    connection = CalibreWebConnection(
        user_id=1,
        base_url="https://ebooks.example.com",
        username="reader",
        password_encrypted=encrypt_api_key("secret"),
    )

    async def run() -> None:
        async with CalibreWebClient(
            connection,
            _SessionStub(),  # type: ignore[arg-type]
            transport=httpx.MockTransport(handler),
        ) as cw:
            assert (await cw.get_account())["kobo_only_shelves_sync"] is False
            assert await cw.list_shelves() == []
            shelf = await cw.create_shelf("Kobo", kobo_sync=True)
            assert shelf["id"] == 7
            assert (await cw.update_shelf(7, {"kobo_sync": True}))["kobo_sync"] is True
            assert await cw.get_shelf_book_ids(7) == []
            assert await cw.get_book_shelves(42) == {7}
            await cw.add_book_to_shelf(7, 42)
            await cw.remove_book_from_shelf(7, 42)
            assert (await cw.update_account_profile({"kobo_only_shelves_sync": True}))[
                "kobo_only_shelves_sync"
            ] is True

    asyncio.run(run())
    assert not any("kobo-sync-token" in request.url.path or "kobo-full-sync" in request.url.path for request in requests)


def test_removing_book_from_kobo_only_removes_shelf_membership(
    client, session, monkeypatch
) -> None:
    owner = session.exec(select(User).where(User.email == "test@example.com")).first()
    assert owner is not None and owner.id is not None
    connection = CalibreWebConnection(
        user_id=owner.id,
        base_url="https://ebooks.example.com",
        username="reader",
        password_encrypted=encrypt_api_key("secret"),
        kobo_shelf_id=7,
        kobo_setup_completed=True,
    )
    book = Book(title="Keep this book", user_id=owner.id)
    session.add_all([connection, book])
    session.commit()
    session.refresh(connection)
    session.refresh(book)
    assert connection.id is not None and book.id is not None

    link = CalibreWebBookLink(
        connection_id=connection.id,
        librislog_book_id=book.id,
        library_id="default",
        calibre_book_id=42,
    )
    session.add(link)
    session.commit()

    memberships = {7}
    removed: list[tuple[int, int]] = []

    class FakeCalibreWebClient:
        def __init__(self, _connection, _session):
            self.me = {
                "features": {
                    "kobo_sync": True,
                    "kobo_sync_magic_shelves": False,
                }
            }

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get_account(self):
            return {"kobo_only_shelves_sync": True}

        async def list_shelves(self):
            return [{
                "id": 7,
                "name": "Kobo",
                "is_owner": True,
                "is_public": False,
                "kobo_sync": True,
            }]

        async def get_book_shelves(self, _book_id):
            return set(memberships)

        async def remove_book_from_shelf(self, shelf_id, calibre_book_id):
            removed.append((shelf_id, calibre_book_id))
            memberships.discard(shelf_id)

    monkeypatch.setattr(calibre_web_router, "CalibreWebClient", FakeCalibreWebClient)
    response = client.put(
        f"/api/calibre-web/books/{book.id}/kobo-selection",
        json={"selected": False},
    )
    assert response.status_code == 200, response.text
    assert response.json()["selected"] is False
    assert removed == [(7, 42)]

    # The LibrisLog book, CWNG mapping and CWNG connection all remain intact.
    assert session.get(Book, book.id) is not None
    assert session.exec(
        select(CalibreWebBookLink).where(CalibreWebBookLink.librislog_book_id == book.id)
    ).first() is not None
    assert session.get(CalibreWebConnection, connection.id) is not None

def test_kobo_setup_marks_one_shelf_and_enables_selected_shelf_mode(
    client, session, monkeypatch
) -> None:
    owner = session.exec(select(User).where(User.email == "test@example.com")).first()
    assert owner is not None and owner.id is not None
    connection = CalibreWebConnection(
        user_id=owner.id,
        base_url="https://ebooks.example.com",
        username="reader",
        password_encrypted=encrypt_api_key("secret"),
    )
    session.add(connection)
    session.commit()
    session.refresh(connection)
    assert connection.id is not None

    class FakeCalibreWebClient:
        def __init__(self, _connection, _session):
            self.me = {
                "features": {
                    "kobo_sync": True,
                    "kobo_sync_magic_shelves": False,
                }
            }
            self.account = {"kobo_only_shelves_sync": False}
            self.shelves = [
                {"id": 7, "name": "Kobo", "is_owner": True, "is_public": False, "kobo_sync": True},
                {"id": 8, "name": "Old shelf", "is_owner": True, "is_public": False, "kobo_sync": True},
            ]
            self.updated_shelves: list[tuple[int, dict]] = []
            self.shelf_book_ids = [42]
            self.removed_books: list[tuple[int, int]] = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def list_shelves(self):
            return self.shelves

        async def get_shelf_book_ids(self, _shelf_id):
            return list(self.shelf_book_ids)

        async def remove_book_from_shelf(self, shelf_id, calibre_book_id):
            self.removed_books.append((shelf_id, calibre_book_id))
            self.shelf_book_ids.remove(calibre_book_id)

        async def get_account(self):
            return self.account

        async def update_shelf(self, shelf_id, payload):
            self.updated_shelves.append((shelf_id, payload))
            shelf = next(item for item in self.shelves if item["id"] == shelf_id)
            shelf.update(payload)
            return shelf

        async def update_account_profile(self, payload):
            self.account.update(payload)
            return self.account

    instances: list[FakeCalibreWebClient] = []

    def fake_client(*args):
        instance = FakeCalibreWebClient(*args)
        instances.append(instance)
        return instance

    monkeypatch.setattr(calibre_web_router, "CalibreWebClient", fake_client)
    response = client.post(
        "/api/calibre-web/kobo/setup",
        json={"confirm_empty_selection": True},
    )
    assert response.status_code == 200, response.text
    assert response.json()["ready"] is True
    assert response.json()["shelf_id"] == 7
    session.refresh(connection)
    assert connection.kobo_shelf_id == 7
    assert connection.kobo_setup_completed is True
    assert instances[0].updated_shelves == [(8, {"kobo_sync": False})]
    assert instances[0].removed_books == [(7, 42)]
    assert instances[0].shelf_book_ids == []
    assert instances[0].account["kobo_only_shelves_sync"] is True
