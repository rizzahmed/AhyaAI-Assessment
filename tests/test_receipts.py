import httpx
import pytest

from app import storage
from app.worker import cleanup_storage
from tests.conftest import auth_headers, make_category, make_expense

PNG = b"\x89PNG\r\n\x1a\n" + b"fake-png-body" * 10
JPG = b"\xff\xd8\xff\xe0" + b"fake-jpg-body" * 10
PDF = b"%PDF-1.4\n" + b"fake-pdf-body" * 10
EXE = b"MZ\x90\x00\x03\x00\x00\x00" + b"this is a windows program" * 10


async def get_upload_url(client, headers, expense_id, content_type="image/png", size=100):
    return await client.post(f"/api/v1/expenses/{expense_id}/receipt/upload-url", headers=headers,
                             json={"content_type": content_type, "size": size})


async def upload_to_s3(signed, content: bytes, filename="receipt.png"):
    """What the mobile app does: send the file straight to S3 with the signed form, not through our API."""
    async with httpx.AsyncClient() as s3:
        r = await s3.post(signed["upload_url"], data=signed["fields"], files={"file": (filename, content)})
    assert r.status_code in (200, 201, 204), r.text


@pytest.fixture
async def expense(client, auth):
    cat = await make_category(client, auth)
    return await make_expense(client, auth, cat["id"])


async def test_full_receipt_flow(client, auth, expense):
    r = await get_upload_url(client, auth, expense["id"], "image/png")
    assert r.status_code == 200
    signed = r.json()
    assert signed["key"].startswith(f"receipts/1/{expense['id']}/") and signed["key"].endswith(".png")
    assert signed["max_bytes"] == 5 * 1024 * 1024

    await upload_to_s3(signed, PNG)
    confirmed = await client.post(f"/api/v1/expenses/{expense['id']}/receipt/confirm", headers=auth,
                                  json={"key": signed["key"]})
    assert confirmed.status_code == 200
    assert confirmed.json()["receipt_key"] == signed["key"]
    assert confirmed.json()["version"] == 2  # the expense changed, so its version moved

    link = await client.get(f"/api/v1/expenses/{expense['id']}/receipt", headers=auth)
    assert link.status_code == 200
    assert link.json()["expires_in"] == 15 * 60
    assert "X-Amz-Expires=900" in link.json()["url"]
    async with httpx.AsyncClient() as s3:
        assert (await s3.get(link.json()["url"])).content == PNG


@pytest.mark.parametrize("content_type,content,filename", [
    ("image/jpeg", JPG, "a.jpg"), ("application/pdf", PDF, "a.pdf")])
async def test_jpg_and_pdf_are_accepted(client, auth, expense, content_type, content, filename):
    signed = (await get_upload_url(client, auth, expense["id"], content_type)).json()
    await upload_to_s3(signed, content, filename)
    r = await client.post(f"/api/v1/expenses/{expense['id']}/receipt/confirm", headers=auth, json={"key": signed["key"]})
    assert r.status_code == 200


async def test_an_exe_renamed_to_png_is_rejected_and_removed(client, auth, expense):
    signed = (await get_upload_url(client, auth, expense["id"], "image/png")).json()
    await upload_to_s3(signed, EXE, "totally-a-photo.png")

    r = await client.post(f"/api/v1/expenses/{expense['id']}/receipt/confirm", headers=auth, json={"key": signed["key"]})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "invalid_file_type"
    assert await storage.object_size(signed["key"]) is None  # the bad file was deleted
    assert (await client.get(f"/api/v1/expenses/{expense['id']}", headers=auth)).json()["receipt_key"] is None


async def test_real_type_must_match_the_declared_one(client, auth, expense):
    signed = (await get_upload_url(client, auth, expense["id"], "image/png")).json()
    await upload_to_s3(signed, PDF)  # a PDF uploaded as .png
    r = await client.post(f"/api/v1/expenses/{expense['id']}/receipt/confirm", headers=auth, json={"key": signed["key"]})
    assert r.status_code == 422


async def test_confirm_without_upload_is_422(client, auth, expense):
    signed = (await get_upload_url(client, auth, expense["id"])).json()
    r = await client.post(f"/api/v1/expenses/{expense['id']}/receipt/confirm", headers=auth, json={"key": signed["key"]})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "file_not_uploaded"


async def test_upload_url_rejects_wrong_type_and_big_files(client, auth, expense):
    assert (await get_upload_url(client, auth, expense["id"], "text/plain")).status_code == 422
    assert (await get_upload_url(client, auth, expense["id"], "image/png", 5 * 1024 * 1024 + 1)).status_code == 422
    assert (await get_upload_url(client, auth, expense["id"], "image/png", 0)).status_code == 422


async def test_a_file_over_5mb_is_rejected_at_confirm(client, auth, expense):
    signed = (await get_upload_url(client, auth, expense["id"])).json()
    await upload_to_s3(signed, PNG + b"0" * (5 * 1024 * 1024))
    r = await client.post(f"/api/v1/expenses/{expense['id']}/receipt/confirm", headers=auth, json={"key": signed["key"]})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "file_too_large"
    assert await storage.object_size(signed["key"]) is None


async def test_cannot_confirm_a_key_of_another_expense(client, auth, expense):
    cat = await make_category(client, auth, "Other")
    other = await make_expense(client, auth, cat["id"])
    signed = (await get_upload_url(client, auth, other["id"])).json()
    await upload_to_s3(signed, PNG)
    r = await client.post(f"/api/v1/expenses/{expense['id']}/receipt/confirm", headers=auth, json={"key": signed["key"]})
    assert r.status_code == 422


async def test_other_users_expense_is_404_for_all_receipt_endpoints(client, auth, bob, expense):
    assert (await get_upload_url(client, bob, expense["id"])).status_code == 404
    assert (await client.post(f"/api/v1/expenses/{expense['id']}/receipt/confirm", headers=bob,
                              json={"key": "receipts/1/1/abc.png"})).status_code == 404
    assert (await client.get(f"/api/v1/expenses/{expense['id']}/receipt", headers=bob)).status_code == 404


async def test_get_receipt_without_receipt_is_404(client, auth, expense):
    assert (await client.get(f"/api/v1/expenses/{expense['id']}/receipt", headers=auth)).status_code == 404


async def attach(client, auth, expense_id, content=PNG):
    signed = (await get_upload_url(client, auth, expense_id)).json()
    await upload_to_s3(signed, content)
    r = await client.post(f"/api/v1/expenses/{expense_id}/receipt/confirm", headers=auth, json={"key": signed["key"]})
    assert r.status_code == 200
    return signed["key"]


async def test_deleting_the_expense_deletes_the_file(client, auth, expense):
    key = await attach(client, auth, expense["id"])
    assert await storage.object_size(key) is not None
    assert (await client.delete(f"/api/v1/expenses/{expense['id']}", headers=auth)).status_code == 204
    assert await storage.object_size(key) is None


async def test_failed_s3_delete_is_cleaned_up_later_by_the_worker(client, auth, expense, monkeypatch):
    key = await attach(client, auth, expense["id"])

    async def s3_is_down(_key):
        return False

    monkeypatch.setattr(storage, "delete_object", s3_is_down)
    assert (await client.delete(f"/api/v1/expenses/{expense['id']}", headers=auth)).status_code == 204
    assert await storage.object_size(key) is not None  # still there: the delete failed

    assert await cleanup_storage() == 1  # worker tries again, S3 is still "down": the key must not be forgotten
    monkeypatch.undo()
    assert await cleanup_storage() == 1  # S3 is back
    assert await storage.object_size(key) is None
    assert await cleanup_storage() == 0  # nothing left to do


async def test_replacing_a_receipt_deletes_the_old_file(client, auth, expense):
    old_key = await attach(client, auth, expense["id"], PNG)
    new_key = await attach(client, auth, expense["id"], PNG + b"2")
    assert old_key != new_key
    assert await storage.object_size(old_key) is None
    assert await storage.object_size(new_key) is not None
