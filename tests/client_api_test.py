"""Tests for tapest_client API functions.

Verifies each public API operation (ingest, extract, delete, metadata,
batch) sends correct requests and handles success, error, and 202 retry
responses. All HTTP calls are mocked via the ``requests_fx`` fixture.
"""


import json
import re
import types
from base64 import b64decode, b64encode
from urllib.parse import quote

import pytest
import requests
from tusclient.exceptions import TusCommunicationError

from tapest_client import client
from tapest_client.client import (
    _tus_storage_path,
    _file_url,
    _metadata_url,
    TAPE_READ_BYTES_PER_SECOND,
    FileAlreadyExistsError,
    TapestClientError,
    ingest_file,
    recache_file,
    extract_file,
    extract_file_with_metadata,
    extract_time_limit,
    attempt_extract,
    delete_file,
    retrieve_file_metadata,
    update_file_metadata,
    retrieve_metadata,
    mark_required,
    retrieve_status,
)

from tests.conftest import mock_response

SAMPLE_FILE_ID = "/pkg/file.dat-9f2c4e1a-6b0d-4c55-8a7e-0d1f3b2c4a5e"
SAMPLE_METADATA = {
    "identifier": "/pkg/file.dat",
    # Only the record of a token that is not a storage client has it.
    "file_id": SAMPLE_FILE_ID,
    "size": 11,
    "checksum": (
        "sha256:b94d27b9934d3e08a52e52d7da7dabfac484efe37a5380ee9088f7ace2efcde9"
    ),
    "created": "2025-01-01T00:00:00Z",
    "modified": "2025-06-01T12:00:00Z",
    # Full model: file-level root fields plus the per-copy map.
    "ingested": "2025-01-01T00:00:00Z",
    "copies": {
        "tape-cache": {
            "stored": "2025-01-01T00:00:00Z",
            "checked": "2025-01-01T00:00:00Z",
        },
        "tape-01": {
            "stored": "2025-06-01T12:00:00Z",
            "checked": "2025-06-01T12:00:00Z",
            "storage_metadata": {"volume": "VOL001"},
        },
    },
}


def _download_response(data=b"hello world"):
    """Build a 206 response whose iter_content yields *data*."""
    return mock_response(206, content=data)


# === ingest_file ===


def test_ingest_success(tmp_path, config_fx, requests_fx):
    """A small file ingests via a single creation-with-upload POST; the
    metadata is fetched afterwards and returned."""
    path = tmp_path / "file.dat"
    path.write_bytes(b"hello world")
    requests_fx.responses["post"] = mock_response(
        201, headers={"Upload-Offset": "11"}
    )
    requests_fx.responses["get"] = mock_response(200, json_data=SAMPLE_METADATA)
    result = ingest_file(config_fx(), "/pkg/file.dat", str(path))
    assert result == SAMPLE_METADATA


def test_ingest_http_error(tmp_path, config_fx, requests_fx):
    """HTTP error raises TapestClientError with status code."""
    path = tmp_path / "file.dat"
    path.write_bytes(b"hello world")
    requests_fx.responses["post"] = mock_response(500, text="Server Error")
    with pytest.raises(TapestClientError, match="500"):
        ingest_file(config_fx(), "/pkg/file.dat", str(path))


def test_ingest_identical_duplicate_returns_metadata(
    tmp_path, config_fx, requests_fx
):
    """A 409 carrying the identical_duplicate marker is an idempotent success:
    ingest_file returns the body rather than raising."""
    path = tmp_path / "file.dat"
    path.write_bytes(b"hello world")
    body = {
        "detail": "An identical file already exists",
        "error": "identical_duplicate",
        "metadata": SAMPLE_METADATA,
    }
    requests_fx.responses["post"] = mock_response(409, json_data=body)
    result = ingest_file(config_fx(), "/pkg/file.dat", str(path))
    assert result == SAMPLE_METADATA


def test_ingest_identical_duplicate_without_metadata_fetches_record(
    tmp_path, config_fx, requests_fx
):
    """A 409 duplicate with no metadata fetches the stored record."""
    path = tmp_path / "file.dat"
    path.write_bytes(b"hello world")
    requests_fx.responses["post"] = mock_response(
        409, json_data={"error": "identical_duplicate"}
    )
    requests_fx.responses["get"] = mock_response(
        200, json_data=SAMPLE_METADATA
    )
    result = ingest_file(config_fx(), "/pkg/file.dat", str(path))
    assert result == SAMPLE_METADATA


@pytest.mark.parametrize(
    "stored, given",
    [
        ({"a": 1}, {"a": 1}),
        ({"a": 1}, {"a": 2}),
        ({"a": 1}, None),
        (None, {"a": 1}),
    ],
    ids=["same", "other", "none-given", "none-stored"],
)
def test_ingest_of_a_stored_file_returns_the_stored_client_metadata(
    stored, given, tmp_path, config_fx, requests_fx
):
    """The client cannot change the client metadata of a stored file: the
    ingest gives the stored record, and no update goes out."""
    path = tmp_path / "file.dat"
    path.write_bytes(b"hello world")
    record = {**SAMPLE_METADATA, "client_metadata": stored}
    requests_fx.responses["post"] = mock_response(
        409, json_data={"error": "identical_duplicate", "metadata": record}
    )
    result = ingest_file(
        config_fx(), "/pkg/file.dat", str(path), client_metadata=given
    )
    assert result == record
    assert "patch" not in requests_fx.calls


def test_ingest_conflict_without_marker_raises_the_server_error(
    tmp_path, config_fx, requests_fx
):
    """A 409 without the marker reaches the caller with the server's
    message.
    """
    path = tmp_path / "file.dat"
    path.write_bytes(b"hello world")
    requests_fx.responses["post"] = mock_response(
        409,
        json_data={"detail": "A file already exists"},
        text='{"detail": "A file already exists"}',
    )
    with pytest.raises(TapestClientError, match="A file already exists"):
        ingest_file(config_fx(), "/pkg/file.dat", str(path))


# === recache_file ===


def test_recache_success(tmp_path, config_fx, requests_fx):
    """A small recache uploads via a single creation-with-upload POST and
    returns metadata."""
    path = tmp_path / "file.dat"
    path.write_bytes(b"hello world")
    requests_fx.responses["get"] = mock_response(200, json_data=SAMPLE_METADATA)
    requests_fx.responses["post"] = mock_response(
        201, headers={"Upload-Offset": "11"}
    )
    result = recache_file(config_fx(), "/pkg/file.dat", str(path))
    assert result == SAMPLE_METADATA
    # The recache flag rides in Upload-Metadata, not in a header.
    meta_header = requests_fx.calls["post"]["headers"]["Upload-Metadata"]
    assert f"X-TAPEST-Recache {b64encode(b'true').decode()}" in meta_header
    file_id_pair = f"X-TAPEST-File-Id {b64encode(SAMPLE_FILE_ID.encode()).decode()}"
    assert file_id_pair in meta_header


def test_recache_size_mismatch(tmp_path, config_fx, requests_fx):
    """Raises if local file size differs from ingested metadata."""
    path = tmp_path / "file.dat"
    path.write_bytes(b"short")
    meta = {**SAMPLE_METADATA, "size": 99999}
    requests_fx.responses["get"] = mock_response(200, json_data=meta)
    with pytest.raises(TapestClientError, match="size"):
        recache_file(config_fx(), "/pkg/file.dat", str(path))


def test_recache_checksum_mismatch(tmp_path, config_fx, requests_fx):
    """Raises if local file checksum differs from ingested metadata."""
    path = tmp_path / "file.dat"
    path.write_bytes(b"hello world")
    meta = {**SAMPLE_METADATA, "checksum": "sha256:bad"}
    requests_fx.responses["get"] = mock_response(200, json_data=meta)
    with pytest.raises(TapestClientError, match="checksum"):
        recache_file(config_fx(), "/pkg/file.dat", str(path))


def test_recache_tus_success(tmp_path, config_fx, mock_tus_endpoints):
    """Default recache uploads over TUS with the X-TAPEST-Recache marker."""
    path = tmp_path / "file.dat"
    path.write_bytes(b"hello world")  # matches SAMPLE_METADATA size + checksum
    config = config_fx()
    # Override the stub /metadata so the pre-check gets real fields.
    mock_tus_endpoints.get(f"{config.host}/metadata", json=SAMPLE_METADATA)

    result = recache_file(config, "/pkg/file.dat", str(path))

    assert result == SAMPLE_METADATA
    posts = [
        r for r in mock_tus_endpoints.request_history
        if r.method == "POST" and r.url.endswith("/tus")
    ]
    assert len(posts) == 1
    meta_header = posts[0].headers["Upload-Metadata"]
    recache_pair = f"X-TAPEST-Recache {b64encode(b'true').decode()}"
    assert recache_pair in meta_header


def test_recache_tus_size_mismatch(tmp_path, config_fx, mock_tus_endpoints):
    """TUS recache pre-check fails on size before any upload starts."""
    path = tmp_path / "file.dat"
    path.write_bytes(b"short")
    config = config_fx()
    meta = {**SAMPLE_METADATA, "size": 99999}
    mock_tus_endpoints.get(f"{config.host}/metadata", json=meta)
    with pytest.raises(TapestClientError, match="size"):
        recache_file(config, "/pkg/file.dat", str(path))
    assert not [
        r for r in mock_tus_endpoints.request_history if r.method == "POST"
    ]


# === extract_file ===


def test_extract_delegates(tmp_path, config_fx, requests_fx):
    """extract_file fetches metadata then delegates."""
    dest = tmp_path / "out.dat"
    requests_fx.responses["get"] = [
        mock_response(200, json_data=SAMPLE_METADATA),
        _download_response(),
    ]
    result = extract_file(config_fx(), "/pkg/file.dat", str(dest))
    assert result == SAMPLE_METADATA


# === extract_file_with_metadata ===


def test_extract_with_metadata_success(tmp_path, config_fx, requests_fx):
    """Successful extract writes file and returns metadata."""
    dest = tmp_path / "out.dat"
    requests_fx.responses["get"] = _download_response()
    result = extract_file_with_metadata(config_fx(), SAMPLE_METADATA, str(dest))
    assert result == SAMPLE_METADATA
    assert dest.read_bytes() == b"hello world"


def test_partial_extract_with_metadata_success(tmp_path, config_fx, requests_fx):
    """Successful extract writes file and returns metadata."""
    dest = tmp_path / "out.dat"
    partfile = tmp_path / "out.dat.tapest-client-partfile"
    partfile.write_text("hell")
    requests_fx.responses["get"] = mock_response(206, content=b"o world")
    result = extract_file_with_metadata(config_fx(), SAMPLE_METADATA, str(dest))
    assert not partfile.exists()
    assert requests_fx.calls["get"]["headers"]["Range"] == 'bytes=4-'
    assert result == SAMPLE_METADATA
    assert dest.read_bytes() == b"hello world"


def test_extract_with_metadata_zero_size(tmp_path, config_fx, requests_fx):
    """nginx answers a range request on an empty file with 200."""
    dest = tmp_path / "out.dat"
    meta = {
        **SAMPLE_METADATA,
        "size": 0,
        "checksum": (
            "sha256:"
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        ),
    }
    requests_fx.responses["get"] = mock_response(200, content=b"")
    result = extract_file_with_metadata(config_fx(), meta, str(dest))
    assert result == meta
    assert dest.read_bytes() == b""


def test_partial_extract_with_metadata_200_restarts(
    tmp_path, config_fx, requests_fx
):
    """A 200 on a resumed extract replaces the partfile, not appends to it.

    The partfile holds "hell", so the client asks for bytes=4-. A 200 means
    the server ignored the range and sent the whole file; appending it would
    give "hellhello world".
    """
    dest = tmp_path / "out.dat"
    partfile = tmp_path / "out.dat.tapest-client-partfile"
    partfile.write_text("hell")
    requests_fx.responses["get"] = mock_response(200, content=b"hello world")
    result = extract_file_with_metadata(config_fx(), SAMPLE_METADATA, str(dest))
    assert requests_fx.calls["get"]["headers"]["Range"] == "bytes=4-"
    assert result == SAMPLE_METADATA
    assert dest.read_bytes() == b"hello world"
    assert not partfile.exists()


def test_extract_with_metadata_already_exists(tmp_path, config_fx):
    """Raises FileAlreadyExistsError if the destination is taken."""
    dest = tmp_path / "out.dat"
    dest.write_bytes(b"existing")
    with pytest.raises(FileAlreadyExistsError, match="already exists"):
        extract_file_with_metadata(config_fx(), SAMPLE_METADATA, str(dest))


def test_extract_with_metadata_size_mismatch_cleans_up(
    tmp_path, config_fx, requests_fx
):
    """Size mismatch removes file when cleanup_on_fail is set."""
    dest = tmp_path / "out.dat"
    partfile = tmp_path / "out.dat.tapest-client-partfile"
    meta = {**SAMPLE_METADATA, "size": 99999}
    requests_fx.responses["get"] = _download_response()
    with pytest.raises(TapestClientError, match="size"):
        extract_file_with_metadata(config_fx(cleanup_on_fail=True), meta, str(dest))
    assert not dest.exists()
    assert not partfile.exists()


def test_extract_with_metadata_checksum_mismatch(tmp_path, config_fx, requests_fx):
    """Raises if downloaded file checksum differs from metadata."""
    dest = tmp_path / "out.dat"
    meta = {**SAMPLE_METADATA, "checksum": "sha256:bad"}
    requests_fx.responses["get"] = _download_response()
    with pytest.raises(TapestClientError, match="checksum"):
        extract_file_with_metadata(config_fx(), meta, str(dest))


def test_extract_with_metadata_retry_202(
    tmp_path, config_fx, requests_fx, clock_fx
):
    """202 triggers a retry after Retry-After; succeeds on second attempt."""
    dest = tmp_path / "out.dat"
    requests_fx.responses["get"] = [
        mock_response(202, headers={"Retry-After": "7"}),
        _download_response(),
    ]
    result = extract_file_with_metadata(
        config_fx(extract_timeout=60), SAMPLE_METADATA, str(dest)
    )
    assert result == SAMPLE_METADATA
    assert clock_fx.sleeps == [7]


def test_extract_with_metadata_times_out(
    tmp_path, config_fx, requests_fx, clock_fx
):
    """Repeated 202 raises 117 once extract_timeout has passed. The last
    sleep is cut to the time left, so no attempt is made after the limit."""
    dest = tmp_path / "out.dat"
    requests_fx.responses["get"] = mock_response(
        202,
        headers={"Retry-After": "40"}
    )
    with pytest.raises(
        TapestClientError, match="file unavailable after 100 s"
    ) as exc_info:
        extract_file_with_metadata(
            config_fx(extract_timeout=100), SAMPLE_METADATA, str(dest)
        )
    assert exc_info.value.exit_code == 117
    assert clock_fx.sleeps == [40, 40, 20]
    assert clock_fx.now == 100


def test_extract_with_metadata_zero_timeout_is_one_attempt(
    tmp_path, config_fx, requests_fx, clock_fx
):
    """extract_timeout 0 makes exactly one attempt and does not sleep."""
    dest = tmp_path / "out.dat"
    requests_fx.responses["get"] = mock_response(202)
    with pytest.raises(TapestClientError, match="after 0 s"):
        extract_file_with_metadata(
            config_fx(extract_timeout=0), SAMPLE_METADATA, str(dest)
        )
    assert len(requests_fx.all_calls["get"]) == 1
    assert clock_fx.sleeps == []


def test_extract_time_limit_covers_large_file(config_fx):
    """The limit is at least the time to read the largest file from tape."""
    config = config_fx(extract_timeout=100)
    small = {"size": 10}
    large = {"size": 500 * TAPE_READ_BYTES_PER_SECOND}
    assert extract_time_limit(config, [small]) == 100
    assert extract_time_limit(config, [small, large, {"size": None}]) == 500
    assert extract_time_limit(config, []) == 100


def test_extract_with_metadata_http_error_cleans_up(tmp_path, config_fx, requests_fx):
    """HTTP error removes partial file when cleanup_on_fail is set."""
    dest = tmp_path / "out.dat"
    partfile = tmp_path / "out.dat.tapest-client-partfile"
    requests_fx.responses["get"] = mock_response(500)
    with pytest.raises(TapestClientError, match="500"):
        extract_file_with_metadata(
            config_fx(cleanup_on_fail=True), SAMPLE_METADATA, str(dest)
        )
    assert not dest.exists()
    assert not partfile.exists()


def test_attempt_extract_ready(tmp_path, config_fx, requests_fx):
    """A 206 writes the file and reports it ready."""
    dest = tmp_path / "out.dat"
    requests_fx.responses["get"] = _download_response()
    ready, retry_after = attempt_extract(
        config_fx(), SAMPLE_METADATA, str(dest)
    )
    assert ready is True
    assert retry_after == 0
    assert dest.read_bytes() == b"hello world"


@pytest.mark.parametrize(
    "error", ["upload_verify_failed", "recache_verify_failed"]
)
def test_attempt_extract_verify_failed(
    tmp_path, config_fx, requests_fx, error
):
    """attempt_extract raises VerifyFailedError with the detail of the
    service for the 409 of a failed checksum verification."""
    requests_fx.responses["get"] = mock_response(
        409, json_data={"error": error, "detail": "Delete the file."}
    )
    with pytest.raises(client.VerifyFailedError) as raised:
        attempt_extract(config_fx(), SAMPLE_METADATA, str(tmp_path / "f"))
    assert str(raised.value) == (
        f"Failed to extract file {SAMPLE_METADATA['identifier']}: "
        "Delete the file."
    )


def test_attempt_extract_other_conflict(tmp_path, config_fx, requests_fx):
    """attempt_extract raises TapestClientError for another 409."""
    requests_fx.responses["get"] = mock_response(
        409, json_data={"detail": "x"}, text="x"
    )
    with pytest.raises(TapestClientError) as raised:
        attempt_extract(config_fx(), SAMPLE_METADATA, str(tmp_path / "f"))
    assert not isinstance(raised.value, client.VerifyFailedError)


def test_attempt_extract_not_ready(tmp_path, config_fx, requests_fx):
    """A 202 reports not ready with the server's Retry-After and writes
    nothing, so a caller can mark the file and come back for it."""
    dest = tmp_path / "out.dat"
    requests_fx.responses["get"] = mock_response(
        202, headers={"Retry-After": "7"}
    )
    ready, retry_after = attempt_extract(
        config_fx(), SAMPLE_METADATA, str(dest)
    )
    assert ready is False
    assert retry_after == 7
    assert not dest.exists()


def test_extract_with_metadata_creates_parent_dirs(tmp_path, config_fx, requests_fx):
    """Missing parent directories are created automatically."""
    dest = tmp_path / "sub" / "dir" / "out.dat"
    requests_fx.responses["get"] = _download_response()
    extract_file_with_metadata(config_fx(), SAMPLE_METADATA, str(dest))
    assert dest.exists()


# === simple wrappers (delete, metadata, status) ===


def test_delete_success(config_fx, requests_fx):
    """Successful delete returns None."""
    requests_fx.responses["delete"] = mock_response(204)
    assert delete_file(config_fx(), "/pkg/file.dat") is None


def test_retrieve_file_metadata_success(config_fx, requests_fx):
    """Successful retrieval returns metadata dict."""
    requests_fx.responses["get"] = mock_response(200, json_data=SAMPLE_METADATA)
    assert retrieve_file_metadata(config_fx(), "/pkg/file.dat") == SAMPLE_METADATA


def test_update_file_metadata_success(config_fx, requests_fx):
    """Successful update returns updated metadata."""
    updated = {**SAMPLE_METADATA, "custom": "value"}
    requests_fx.responses["patch"] = mock_response(200, json_data=updated)
    result = update_file_metadata(config_fx(), SAMPLE_FILE_ID, {"custom": "value"})
    assert result["custom"] == "value"


def test_retrieve_metadata_success(config_fx, requests_fx):
    """Successful query returns metadata list."""
    requests_fx.responses["post"] = mock_response(200, json_data=[SAMPLE_METADATA])
    result = retrieve_metadata(config_fx(), query={"status": "stored"})
    assert result == [SAMPLE_METADATA]


def test_retrieve_metadata_default_query(config_fx, requests_fx):
    """Omitted query sends empty dict to API."""
    requests_fx.responses["post"] = mock_response(200, json_data=[])
    retrieve_metadata(config_fx())
    assert requests_fx.calls["post"]["json"] == {}


def test_retrieve_metadata_regexes_not_normalized(config_fx, requests_fx):
    """Regex patterns are sent verbatim, not leading-slash normalized like
    prefixes/identifiers."""
    requests_fx.responses["post"] = mock_response(200, json_data=[])
    retrieve_metadata(config_fx(), query={"regexes": [r"2022/.*\.dat$"]})
    assert requests_fx.calls["post"]["json"] == {
        "regexes": [r"2022/.*\.dat$"]
    }


def test_retrieve_metadata_parent_passthrough(config_fx, requests_fx):
    """The parent path is forwarded to the API."""
    requests_fx.responses["post"] = mock_response(200, json_data=[])
    retrieve_metadata(config_fx(), query={"parent": "/dir/"})
    assert requests_fx.calls["post"]["json"] == {
        "parent": "/dir/",
    }


def test_mark_required_success(config_fx, requests_fx):
    """A successful mark returns the service summary and forwards the query."""
    summary = {"matched": 3, "totalSize": 99, "marked": 2}
    requests_fx.responses["post"] = mock_response(200, json_data=summary)
    result = mark_required(config_fx(), query={"prefixes": ["/p"]})
    assert result == summary
    assert requests_fx.calls["post"]["json"] == {"prefixes": ["/p"]}


def test_mark_required_refusal_raises_with_detail(config_fx, requests_fx):
    """A refusal (e.g. the set exceeds the maximum) surfaces the service
    detail, not the raw body."""
    requests_fx.responses["post"] = mock_response(
        413,
        json_data={"detail": "Extract size 9 bytes exceeds the maximum 1"},
    )
    with pytest.raises(TapestClientError, match="exceeds the maximum"):
        mark_required(config_fx(), query={"prefixes": ["/p"]})


def test_mark_required_refusal_non_dict_body_does_not_crash(
    config_fx, requests_fx
):
    """A JSON error body that is not an object surfaces cleanly, no crash."""
    requests_fx.responses["post"] = mock_response(
        413, json_data=["too large"], text='["too large"]'
    )
    with pytest.raises(TapestClientError, match="413"):
        mark_required(config_fx(), query={"prefixes": ["/p"]})


def test_retrieve_status_success(config_fx, requests_fx):
    """Successful status check returns status dict."""
    requests_fx.responses["get"] = mock_response(200, json_data={"status": "ok"})
    assert retrieve_status(config_fx()) == {"status": "ok"}


# === ca_cert_path ===


def test_ca_cert_path_used_as_verify(config_fx, requests_fx):
    """ca_cert_path is passed as the verify parameter when set."""
    ca = "/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem"
    retrieve_status(config_fx(verify_ssl=True, ca_cert_path=ca))
    assert requests_fx.calls["get"]["verify"] == ca


def test_ca_cert_path_ignored_when_verify_ssl_false(config_fx, requests_fx):
    """verify_ssl=False takes precedence over ca_cert_path."""
    retrieve_status(config_fx(verify_ssl=False, ca_cert_path="/some/ca.pem"))
    assert requests_fx.calls["get"]["verify"] is False


def _upload(config, identifier, path, chunk_size=None):
    """Upload ``path`` over chunked TUS, as ingest_file does."""
    size, metadata = client._ingest_metadata(identifier, path)
    return client._tus_upload(
        config=config,
        identifier=identifier,
        path=path,
        size=size,
        metadata=metadata,
        account_name=None,
        chunk_size=chunk_size,
    )


@pytest.mark.usefixtures("mock_tus_endpoints")
def test_tus_upload(tmp_path, config_fx):
    """Test that we can upload with the tusclient without any issues."""
    path = tmp_path / "file.dat"
    path.write_bytes(b"my test file")
    identifier = "this/is/my/test/file.dat"
    config = config_fx()
    _upload(
        config=config,
        identifier=identifier,
        path=str(path),
        chunk_size="16.12 MiB",
    )


def test_tus_failure_reports_the_server_detail(
    tmp_path, config_fx, mock_tus_endpoints
):
    """A refused chunk reaches the caller with the server's detail. The
    resume state stays so that the upload can be run again.
    """
    path = tmp_path / "big.dat"
    path.write_bytes(b"x" * 64)
    mock_tus_endpoints.patch(
        re.compile(f"^{config_fx().host}/tus"),
        json={
            "code": 409,
            "detail": (
                "Upload-Offset must be 32, the current offset of the "
                "resource, got 0"
            ),
            "error": "upload_offset_mismatch",
        },
        status_code=409,
    )
    with pytest.raises(TapestClientError) as error:
        _upload(
            config=config_fx(), identifier="/big.dat", path=str(path)
        )
    assert str(error.value) == (
        "Failed to upload /big.dat: Upload-Offset must be 32, the current "
        "offset of the resource, got 0"
    )
    assert _tus_storage_path("/big.dat").exists()


def test_tus_conflict_over_a_chunk_drops_the_resume_state(
    tmp_path, config_fx, mock_tus_endpoints
):
    """A conflict can surface over a chunk. The resume state is removed: a
    resumed upload would look complete and skip the finalize.
    """
    path = tmp_path / "big.dat"
    path.write_bytes(b"x" * 64)
    mock_tus_endpoints.patch(
        re.compile(f"^{config_fx().host}/tus"),
        json={"detail": "A file already exists"},
        status_code=409,
    )
    with pytest.raises(TapestClientError, match="A file already exists"):
        _upload(
            config=config_fx(), identifier="/big.dat", path=str(path)
        )
    assert not _tus_storage_path("/big.dat").exists()


def test_tus_failure_that_is_not_a_conflict_is_left_as_it_is(
    tmp_path, config_fx, mock_tus_endpoints
):
    """A failure without a server detail reaches the caller as tuspy raised
    it.
    """
    path = tmp_path / "big.dat"
    path.write_bytes(b"x" * 64)
    mock_tus_endpoints.patch(
        re.compile(f"^{config_fx().host}/tus"), text="", status_code=500
    )
    with pytest.raises(TusCommunicationError):
        _upload(
            config=config_fx(), identifier="/big.dat", path=str(path)
        )


def _interrupted_upload(config, mock, path, **values):
    """Start an upload of ``path`` with a failing chunk, so that the stored
    upload URL and values stay, as after an interrupted ingest."""
    mock.patch(re.compile(f"^{config.host}/tus"), text="", status_code=500)
    size, metadata = client._ingest_metadata("/big.dat", str(path), **values)
    with pytest.raises(TusCommunicationError):
        client._tus_upload(
            config=config, identifier="/big.dat", path=str(path), size=size,
            metadata=metadata, account_name=None, chunk_size="16 B",
        )
    return size


@pytest.mark.parametrize(
    ("first", "second", "name"),
    [
        ({}, {"checksum": "0" * 64}, "checksum"),
        (
            {"client_metadata": {"sha1": "a"}},
            {"client_metadata": {"sha1": "b"}},
            "client metadata",
        ),
    ],
)
def test_continue_with_other_values_is_refused(
    tmp_path, config_fx, mock_tus_endpoints, first, second, name
):
    """The client refuses to continue an upload with a different checksum
    or client metadata: the server keeps the values of the first
    attempt."""
    config = config_fx()
    path = tmp_path / "big.dat"
    path.write_bytes(b"x" * 64)
    size = _interrupted_upload(config, mock_tus_endpoints, path, **first)
    _, metadata = client._ingest_metadata(
        "/big.dat", str(path), **{**first, **second}
    )
    with pytest.raises(TapestClientError) as error:
        client._tus_upload(
            config=config, identifier="/big.dat", path=str(path), size=size,
            metadata=metadata, account_name=None, chunk_size="16 B",
        )
    assert str(error.value) == (
        f"The interrupted upload of /big.dat has a different {name}. To "
        f"continue the upload, ingest with the {name} of the first attempt, "
        "or delete /big.dat and ingest the file again."
    )
    assert _tus_storage_path("/big.dat").exists()


def test_continue_with_the_same_values(
    tmp_path, config_fx, mock_tus_endpoints
):
    """With the values of the first attempt, the client continues the
    upload."""
    config = config_fx()
    path = tmp_path / "big.dat"
    path.write_bytes(b"x" * 64)
    values = {"client_metadata": {"sha1": "a"}}
    size = _interrupted_upload(config, mock_tus_endpoints, path, **values)
    _, metadata = client._ingest_metadata("/big.dat", str(path), **values)
    # The chunk fails again: the client reached the upload of the chunk.
    with pytest.raises(TusCommunicationError):
        client._tus_upload(
            config=config, identifier="/big.dat", path=str(path), size=size,
            metadata=metadata, account_name=None, chunk_size="16 B",
        )


def test_delete_removes_the_resume_state(config_fx, requests_fx):
    """After tapest-client delete, the next ingest of the identifier
    starts a new upload."""
    state = _tus_storage_path("/pkg/file.dat")
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text("{}")
    values = state.with_name(state.name + ".values.json")
    values.write_text("{}")
    requests_fx.responses["delete"] = mock_response(204)
    delete_file(config_fx(), "/pkg/file.dat")
    assert not state.exists()
    assert not values.exists()


# === TUS resume-state files ===


def test_two_identifiers_get_separate_state_files():
    """Two identifiers must not share a resume-state file."""
    assert _tus_storage_path("/a.dat") != _tus_storage_path("/b.dat")


def test_same_identifier_gets_the_same_state_file():
    """Resuming an interrupted upload must find its stored URL."""
    assert _tus_storage_path("/a.dat") == _tus_storage_path("/a.dat")


def test_state_file_name_is_filesystem_safe():
    """Identifiers hold slashes and arbitrary characters."""
    name = _tus_storage_path("/deep/path/with spaces/and:colons.dat").name
    assert "/" not in name and name.isalnum()


def test_tus_conflict_raises_the_server_detail(
    tmp_path, config_fx, mock_tus_endpoints
):
    """A TUS upload onto a taken identifier reports the server's detail."""
    path = tmp_path / "file.dat"
    path.write_bytes(b"my test file")
    config = config_fx()
    mock_tus_endpoints.post(
        f"{config.host}/tus",
        status_code=409,
        json={"detail": "A file already exists"},
    )
    with pytest.raises(TapestClientError, match="A file already exists"):
        _upload(
            config=config, identifier="/dup.dat", path=str(path)
        )


@pytest.mark.usefixtures("mock_tus_endpoints")
def test_tus_upload_of_same_file_under_two_identifiers(tmp_path, config_fx):
    """Two uploads of one local file under two identifiers both succeed."""
    path = tmp_path / "same.dat"
    path.write_bytes(b"the very same bytes")
    config = config_fx()
    for identifier in ("/dup/first.dat", "/dup/second.dat"):
        _upload(
            config=config, identifier=identifier, path=str(path)
        )


# === Automatic selection of the upload path ===


@pytest.mark.usefixtures("mock_tus_endpoints")
def test_ingest_file_uses_chunked_tus_over_the_threshold(
    tmp_path, config_fx, monkeypatch
):
    """A file larger than the creation-with-upload threshold uses chunked
    TUS."""
    path = tmp_path / "big.dat"
    path.write_bytes(b"x" * 100)
    used = {}

    def fake_tus(**kwargs):
        used["tus"] = True
        return {"ok": True}

    monkeypatch.setattr(client, "_creation_with_upload_max", lambda config: 10)
    monkeypatch.setattr(client, "_tus_upload", fake_tus)
    result = client.ingest_file(config_fx(), "/big.dat", str(path))
    assert used.get("tus") is True
    assert result == {"ok": True}


def test_ingest_file_uses_creation_with_upload_under_the_threshold(
    tmp_path, config_fx, monkeypatch, requests_fx
):
    """A file at or under the threshold uses a single creation-with-upload
    POST, not chunked TUS."""
    path = tmp_path / "small.dat"
    path.write_bytes(b"x" * 5)
    requests_fx.responses["post"] = mock_response(
        201, headers={"Upload-Offset": "5"}
    )
    requests_fx.responses["get"] = mock_response(200, json_data=SAMPLE_METADATA)

    def fail_tus(**kwargs):
        raise AssertionError("chunked TUS must not be used")

    monkeypatch.setattr(
        client, "_creation_with_upload_max", lambda config: 1000
    )
    monkeypatch.setattr(client, "_tus_upload", fail_tus)
    client.ingest_file(config_fx(), "/small.dat", str(path))
    assert requests_fx.calls["post"] is not None


def test_ingest_creation_with_upload_413_falls_back_to_chunked(
    tmp_path, config_fx, monkeypatch, requests_fx
):
    """A 413 from the creation-with-upload POST falls back to chunked TUS."""
    path = tmp_path / "small.dat"
    path.write_bytes(b"x" * 5)
    requests_fx.responses["post"] = mock_response(413)
    used = {}

    def fake_tus(**kwargs):
        used["tus"] = True
        return SAMPLE_METADATA

    monkeypatch.setattr(client, "_tus_upload", fake_tus)
    result = client.ingest_file(config_fx(), "/small.dat", str(path))
    assert used.get("tus") is True
    assert result == SAMPLE_METADATA


def _sent_client_metadata(upload_metadata: str):
    """Decode X-TAPEST-Client-Metadata from an Upload-Metadata header."""
    for pair in upload_metadata.split(","):
        key, _, value = pair.strip().partition(" ")
        if key == "X-TAPEST-Client-Metadata":
            return json.loads(b64decode(value))
    return None


def test_ingest_sends_client_metadata_in_the_creation_with_upload(
    tmp_path, config_fx, requests_fx
):
    """The single creation-with-upload POST carries the client metadata."""
    path = tmp_path / "small.dat"
    path.write_bytes(b"x" * 5)
    requests_fx.responses["post"] = mock_response(
        201, headers={"Upload-Offset": "5"}
    )
    requests_fx.responses["get"] = mock_response(
        200, json_data={**SAMPLE_METADATA, "client_metadata": {"sha1": "é"}}
    )
    client.ingest_file(
        config_fx(), "/small.dat", str(path), client_metadata={"sha1": "é"}
    )
    header = requests_fx.calls["post"]["headers"]["Upload-Metadata"]
    assert _sent_client_metadata(header) == {"sha1": "é"}
    # Sent as raw UTF-8, not as a \u00e9 escape.
    assert "é".encode() in b64decode(header.split("Client-Metadata ")[1])
    # A new file got the metadata with the upload: no PATCH.
    assert "patch" not in requests_fx.calls
    client.ingest_file(config_fx(), "/small.dat", str(path))
    header = requests_fx.calls["post"]["headers"]["Upload-Metadata"]
    assert _sent_client_metadata(header) is None


def test_ingest_sends_client_metadata_in_the_chunked_creation(
    tmp_path, config_fx, monkeypatch, mock_tus_endpoints
):
    """The creation POST of a chunked TUS upload carries the client
    metadata."""
    path = tmp_path / "big.dat"
    path.write_bytes(b"x" * 100)
    monkeypatch.setattr(client, "_creation_with_upload_max", lambda config: 0)
    config = config_fx()
    mock_tus_endpoints.get(
        f"{config.host}/metadata",
        json={**SAMPLE_METADATA, "client_metadata": {"sha1": "abc"}},
    )
    client.ingest_file(
        config, "/big.dat", str(path), client_metadata={"sha1": "abc"}
    )
    posts = [
        r for r in mock_tus_endpoints.request_history
        if r.method == "POST" and r.url.endswith("/tus")
    ]
    assert len(posts) == 1
    assert _sent_client_metadata(posts[0].headers["Upload-Metadata"]) == {
        "sha1": "abc"
    }


@pytest.mark.usefixtures("mock_tus_endpoints")
def test_tus_upload_uses_the_chunk_size_of_the_configuration(
    tmp_path, config_fx, monkeypatch
):
    """A TUS upload uses tus_chunk_size when the caller gives no value."""
    path = tmp_path / "file.dat"
    path.write_bytes(b"my test file")
    config = config_fx()
    config.tus_chunk_size = "500 MiB"
    seen = {}
    real = client.parse_chunk_size

    def spy(chunk_size):
        seen["chunk_size"] = chunk_size
        return real(chunk_size=chunk_size)

    monkeypatch.setattr(client, "parse_chunk_size", spy)
    _upload(
        config=config, identifier="/file.dat", path=str(path)
    )
    assert seen["chunk_size"] == "500 MiB"


def test_creation_with_upload_max_from_config(config_fx):
    """The threshold is read from the client config."""
    config = config_fx()
    config.tus_creation_with_upload_max_size = "2 MiB"
    assert client._creation_with_upload_max(config) == 2 * 1024 * 1024


def test_creation_with_upload_max_defaults_to_1_gib(config_fx):
    """The threshold defaults to 1 GiB when the config leaves it unset."""
    assert client._creation_with_upload_max(config_fx()) == 1 << 30


def test_creation_with_upload_sends_the_protocol_headers(
    tmp_path, config_fx, requests_fx
):
    """The creation-with-upload POST carries the headers the TUS server
    needs. Without any one of them the server refuses the request or
    silently creates an empty resource."""
    path = tmp_path / "file.dat"
    path.write_bytes(b"hello world")
    requests_fx.responses["post"] = mock_response(
        201, headers={"Upload-Offset": "11"}
    )
    requests_fx.responses["get"] = mock_response(200, json_data=SAMPLE_METADATA)

    ingest_file(config_fx(), "/pkg/file.dat", str(path))

    headers = requests_fx.calls["post"]["headers"]
    assert headers["Tus-Resumable"] == "1.0.0"
    assert headers["Upload-Length"] == "11"
    assert headers["Content-Type"] == "application/offset+octet-stream"
    assert "Upload-Metadata" in headers


def test_ingest_empty_file_sends_an_empty_body(
    tmp_path, config_fx, requests_fx
):
    """A zero-byte file is sent as a plain create with no body: an empty
    body gets no Content-Length, which the server refuses."""
    path = tmp_path / "empty.dat"
    path.write_bytes(b"")
    requests_fx.responses["post"] = mock_response(201)
    requests_fx.responses["get"] = mock_response(200, json_data=SAMPLE_METADATA)

    result = ingest_file(config_fx(), "/pkg/empty.dat", str(path))

    assert result == SAMPLE_METADATA
    assert requests_fx.calls["post"]["data"] == b""
    headers = requests_fx.calls["post"]["headers"]
    assert headers["Upload-Length"] == "0"
    assert "Content-Type" not in headers


def test_creation_with_upload_short_write_is_an_error(
    tmp_path, config_fx, requests_fx
):
    """A 201 only says the resource was created. When the reported offset is
    short of the file size the body did not arrive in full, so the ingest
    must fail rather than report success."""
    path = tmp_path / "file.dat"
    path.write_bytes(b"hello world")
    requests_fx.responses["post"] = mock_response(
        201, headers={"Upload-Offset": "3"}
    )
    with pytest.raises(TapestClientError, match="3 of 11 bytes"):
        ingest_file(config_fx(), "/pkg/file.dat", str(path))


def test_creation_with_upload_broken_connection_falls_back_to_chunked(
    tmp_path, config_fx, monkeypatch, requests_fx
):
    """An early refusal stops the server reading mid-body, which surfaces as
    a broken connection. The upload then goes over chunked TUS."""
    path = tmp_path / "file.dat"
    path.write_bytes(b"hello world")
    requests_fx.responses["post"] = requests.ConnectionError("broken pipe")
    used = {}

    def fake_tus(**kwargs):
        used["tus"] = True
        return SAMPLE_METADATA

    monkeypatch.setattr(client, "_tus_upload", fake_tus)
    result = ingest_file(config_fx(), "/pkg/file.dat", str(path))

    assert used.get("tus") is True
    assert result == SAMPLE_METADATA


# === file_id ===


def test_urls_name_the_file_by_exactly_one_key():
    """The file and metadata URLs carry identifier or file_id, never both,
    never neither; a file_id is sent as given, an identifier normalized."""
    host = "https://h"
    config = types.SimpleNamespace(host=host)
    assert _file_url(config, "a/b.dat") == f"{host}/file?identifier=%2Fa%2Fb.dat"
    file_id = "/a/b.dat-1234"
    assert _file_url(config, file_id=file_id) == (
        f"{host}/file?file_id=%2Fa%2Fb.dat-1234"
    )
    assert _metadata_url(config, file_id=file_id) == (
        f"{host}/metadata?file_id=%2Fa%2Fb.dat-1234"
    )
    assert _metadata_url(config) == f"{host}/metadata"
    with pytest.raises(ValueError):
        _file_url(config)
    for args in ((None, None), ("/a", "/a-1")):
        with pytest.raises(ValueError):
            _file_url(config, *args)
    with pytest.raises(ValueError):
        _metadata_url(config, "/a", "/a-1")


def test_retrieve_update_delete_accept_a_file_id(config_fx, requests_fx):
    """The file calls take a file_id in place of an identifier, and the
    metadata update takes nothing else."""
    requests_fx.responses["get"] = mock_response(200, json_data=SAMPLE_METADATA)
    requests_fx.responses["patch"] = mock_response(200, json_data=SAMPLE_METADATA)
    requests_fx.responses["delete"] = mock_response(204)
    config = config_fx()
    assert retrieve_file_metadata(config, file_id=SAMPLE_FILE_ID) == SAMPLE_METADATA
    assert update_file_metadata(
        config, SAMPLE_FILE_ID, {"checked": "2030-01-01T00:00:00Z"}
    ) == SAMPLE_METADATA
    assert delete_file(config, None, file_id=SAMPLE_FILE_ID) is None
    with pytest.raises(ValueError):
        retrieve_file_metadata(config)
    with pytest.raises(ValueError):
        update_file_metadata(config, "", {})


def test_attempt_extract_addresses_the_file_id_of_the_record(
    tmp_path, config_fx, requests_fx
):
    """A record with a file_id is extracted by it, so a newer file that took
    over the identifier is never hit."""
    requests_fx.responses["get"] = _download_response()
    urls = []
    original = client.requests.get

    def spy(url, **kwargs):
        urls.append(url)
        return original(url, **kwargs)

    client.requests.get = spy
    try:
        attempt_extract(config_fx(), SAMPLE_METADATA, str(tmp_path / "o.dat"))
        plain = {k: v for k, v in SAMPLE_METADATA.items() if k != "file_id"}
        attempt_extract(config_fx(), plain, str(tmp_path / "p.dat"))
    finally:
        client.requests.get = original
    assert "file_id=" in urls[0] and "identifier=" not in urls[0]
    assert "identifier=" in urls[1] and "file_id=" not in urls[1]


def test_recache_by_file_id_reads_the_record_by_it(
    tmp_path, config_fx, requests_fx
):
    """A recache named by file_id fetches the record by file_id."""
    path = tmp_path / "file.dat"
    path.write_bytes(b"hello world")
    requests_fx.responses["get"] = mock_response(200, json_data=SAMPLE_METADATA)
    requests_fx.responses["post"] = mock_response(
        201, headers={"Upload-Offset": "11"}
    )
    assert recache_file(
        config_fx(), None, str(path), file_id=SAMPLE_FILE_ID
    ) == SAMPLE_METADATA


def test_recache_identical_duplicate_without_metadata_reads_by_file_id(
    tmp_path, config_fx, requests_fx, monkeypatch
):
    """A recache 409 duplicate with no metadata fetches the record by
    file_id, not by identifier."""
    path = tmp_path / "file.dat"
    path.write_bytes(b"hello world")
    requests_fx.responses["get"] = mock_response(
        200, json_data=SAMPLE_METADATA
    )
    requests_fx.responses["post"] = mock_response(
        409, json_data={"error": "identical_duplicate"}
    )
    urls = []
    real_get = client.requests.get
    monkeypatch.setattr(
        client.requests, "get",
        lambda url, **kw: urls.append(url) or real_get(url, **kw),
    )
    result = recache_file(config_fx(), "/pkg/file.dat", str(path))
    assert result == SAMPLE_METADATA
    # The first GET reads the record to recache; the second is the fallback.
    assert len(urls) == 2
    assert urls[1].endswith(f"file_id={quote(SAMPLE_FILE_ID, safe='')}")


@pytest.mark.parametrize("value", ["nan", "inf", "-inf"])
def test_ingest_refuses_non_finite_client_metadata(value, tmp_path, config_fx):
    """NaN and Infinity are not valid JSON, so ingest refuses them."""
    path = tmp_path / "file.dat"
    path.write_bytes(b"hello world")
    with pytest.raises(TapestClientError, match="not valid JSON"):
        ingest_file(
            config_fx(), "/pkg/file.dat", str(path),
            client_metadata={"x": float(value)},
        )


def test_recache_needs_a_file_id_in_the_record(tmp_path, config_fx, requests_fx):
    """A storage client token gets no file_id in its records: a recache
    can't proceed, and nothing is uploaded."""
    path = tmp_path / "file.dat"
    path.write_bytes(b"hello world")
    plain = {k: v for k, v in SAMPLE_METADATA.items() if k != "file_id"}
    requests_fx.responses["get"] = mock_response(200, json_data=plain)
    with pytest.raises(TapestClientError, match="file_id"):
        recache_file(config_fx(), "/pkg/file.dat", str(path))
    assert "post" not in requests_fx.calls
