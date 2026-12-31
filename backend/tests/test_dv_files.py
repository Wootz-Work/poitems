import asyncio
import json
import os
import sys

import httpx
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import dv_files  # noqa: E402


def make(handler):
    return dv_files.DvFilesUploader(
        base_url="https://files.test/", secret="sek", default_user="robot@wootz.work",
        transport=httpx.MockTransport(handler),
    )


def test_upload_runs_the_three_steps():
    calls = []

    def handler(request):
        calls.append(request)
        if request.url.path == "/api/uploads":
            return httpx.Response(200, json={
                "fileId": "f-1", "uploadUrl": "https://bucket.test/put?sig=1", "method": "PUT",
                "headers": {"Content-Type": "application/pdf", "If-None-Match": "*"},
            })
        if request.url.host == "bucket.test":
            return httpx.Response(200)
        if request.url.path == "/api/uploads/complete":
            return httpx.Response(200, json={"fileId": "f-1", "name": "B-1.pdf"})
        return httpx.Response(404)

    out = asyncio.run(make(handler).upload("B-1.pdf", b"%PDF-1.4 x", user="Dev@Wootz.work"))
    assert out == {"fileId": "f-1", "fileName": "B-1.pdf"}
    start, put, done = calls
    assert start.headers["authorization"] == "Bearer sek"
    assert json.loads(start.content) == {"fileName": "B-1.pdf", "size": 10, "uploadedBy": "dev@wootz.work"}
    assert put.method == "PUT" and put.content == b"%PDF-1.4 x" and put.headers["if-none-match"] == "*"
    assert "authorization" not in put.headers  # the secret never goes to the bucket
    assert json.loads(done.content) == {"fileId": "f-1"}


def test_default_user_when_none_given():
    seen = {}

    def handler(request):
        if request.url.path == "/api/uploads":
            seen.update(json.loads(request.content))
            return httpx.Response(200, json={"fileId": "f", "uploadUrl": "https://bucket.test/p", "headers": {}})
        if request.url.host == "bucket.test":
            return httpx.Response(200)
        return httpx.Response(200, json={"name": "x.pdf"})

    asyncio.run(make(handler).upload("x.pdf", b"%PDF"))
    assert seen["uploadedBy"] == "robot@wootz.work"


def test_server_error_is_raised():
    def handler(request):
        return httpx.Response(401, json={"message": "Missing or wrong app secret"})

    with pytest.raises(dv_files.DvFilesError, match="wrong app secret"):
        asyncio.run(make(handler).upload("x.pdf", b"%PDF"))


def test_storage_failure_is_raised():
    def handler(request):
        if request.url.path == "/api/uploads":
            return httpx.Response(200, json={"fileId": "f", "uploadUrl": "https://bucket.test/p", "headers": {}})
        return httpx.Response(403)

    with pytest.raises(dv_files.DvFilesError, match="storage"):
        asyncio.run(make(handler).upload("x.pdf", b"%PDF"))


def test_needs_url_and_secret(monkeypatch):
    monkeypatch.delenv("DV_FILES_URL", raising=False)
    monkeypatch.delenv("DV_FILES_SECRET", raising=False)
    assert not dv_files.dv_configured()
    with pytest.raises(dv_files.DvFilesError):
        dv_files.DvFilesUploader()


def test_needs_an_allowed_default_user_to_switch_on(monkeypatch):
    monkeypatch.setenv("DV_FILES_URL", "https://files.test")
    monkeypatch.setenv("DV_FILES_SECRET", "s")
    for user in ("", "robot@example.com", "@wootz.work"):
        monkeypatch.setenv("DV_FILES_USER", user)
        assert not dv_files.dv_configured(), user
    monkeypatch.setenv("DV_FILES_USER", "Robot@Wootz.work")
    assert dv_files.dv_configured()


@pytest.mark.parametrize("user,recorded", [
    ("Dev@Wootz.work", "dev@wootz.work"),
    ("buyer@customer.com", "robot@wootz.work"),   # the server would refuse them: the PO submit must still go through
    ("not an email", "robot@wootz.work"),
    (None, "robot@wootz.work"),
])
def test_submitters_the_server_would_refuse_are_recorded_as_the_default_user(user, recorded):
    seen = []

    def handler(request):
        if request.url.path == "/api/uploads":
            seen.append(json.loads(request.content)["uploadedBy"])
            return httpx.Response(200, json={"fileId": "f", "uploadUrl": "https://bucket.test/p", "headers": {}})
        if request.url.host == "bucket.test":
            return httpx.Response(200)
        return httpx.Response(200, json={"fileId": "f", "name": "x.pdf"})

    asyncio.run(make(handler).upload("x.pdf", b"%PDF", user=user))
    assert seen == [recorded]


def test_no_allowed_user_at_all_is_refused_before_any_call():
    uploader = dv_files.DvFilesUploader(base_url="https://files.test/", secret="sek", default_user="",
                                        transport=httpx.MockTransport(lambda r: pytest.fail("no call")))
    with pytest.raises(dv_files.DvFilesError, match="wootz.work"):
        asyncio.run(uploader.upload("x.pdf", b"%PDF", user="buyer@customer.com"))
