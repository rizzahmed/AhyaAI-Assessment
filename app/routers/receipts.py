import uuid

from fastapi import APIRouter, Depends, Response
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app import storage
from app.config import get_settings
from app.db import get_session
from app.deps import current_user
from app.errors import AppError, not_found
from app.models import Expense, StorageCleanup, User
from app.routers.expenses import etag
from app.schemas import ConfirmIn, ExpenseOut, UploadUrlIn

router = APIRouter(prefix="/expenses/{expense_id}/receipt", tags=["receipts"])


async def _own_expense(session: AsyncSession, expense_id: int, user: User) -> Expense:
    expense = (await session.execute(
        select(Expense).where(Expense.id == expense_id, Expense.user_id == user.id))).scalar_one_or_none()
    if expense is None:
        raise not_found("expense")
    return expense


@router.post("/upload-url")
async def create_upload_url(
    expense_id: int, body: UploadUrlIn, user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    settings = get_settings()
    await _own_expense(session, expense_id, user)
    extension = storage.ALLOWED_TYPES.get(body.content_type)
    if extension is None:
        raise AppError(422, "invalid_file_type", "Only JPG, PNG and PDF files are allowed")
    if body.size > settings.receipt_max_bytes:
        raise AppError(422, "file_too_large", f"The file must be at most {settings.receipt_max_bytes} bytes")

    key = f"receipts/{user.id}/{expense_id}/{uuid.uuid4()}.{extension}"
    signed = await storage.presign_upload(key, body.content_type)
    return {"key": key, "upload_url": signed["url"], "fields": signed["fields"],
            "expires_in": settings.receipt_upload_seconds, "max_bytes": settings.receipt_max_bytes}


@router.post("/confirm", response_model=ExpenseOut)
async def confirm_upload(
    expense_id: int, body: ConfirmIn, response: Response, user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    settings = get_settings()
    await _own_expense(session, expense_id, user)
    key = body.key
    if not key.startswith(f"receipts/{user.id}/{expense_id}/"):  # only keys we handed out for this expense
        raise AppError(422, "invalid_key", "This key does not belong to this expense")

    size = await storage.object_size(key)
    if size is None:
        raise AppError(422, "file_not_uploaded", "No file was found for this key. Upload it first.")
    if size > settings.receipt_max_bytes:
        await storage.delete_object(key)
        raise AppError(422, "file_too_large", f"The file must be at most {settings.receipt_max_bytes} bytes")

    # Look at the first bytes of the real file. The name and the content type the client sent are not trusted.
    detected = storage.sniff(await storage.read_first_bytes(key))
    if detected is None or detected[1] != key.rsplit(".", 1)[-1]:
        await storage.delete_object(key)
        raise AppError(422, "invalid_file_type", "The file is not a real JPG, PNG or PDF")

    row = (await session.execute(
        text("""
            WITH old AS (SELECT receipt_key FROM expenses WHERE id = :id AND user_id = :user_id FOR UPDATE)
            UPDATE expenses e SET receipt_key = :key, version = e.version + 1, updated_at = now()
            FROM old WHERE e.id = :id AND e.user_id = :user_id
            RETURNING e.id, e.category_id, e.amount, e.currency, e.description, e.spent_on, e.receipt_key,
                      e.version, e.created_at, e.updated_at, old.receipt_key AS old_key
        """), {"id": expense_id, "user_id": user.id, "key": key})).mappings().one()
    if row["old_key"] and row["old_key"] != key:  # the receipt was replaced: the old file must go
        session.add(StorageCleanup(key=row["old_key"]))
    await session.commit()
    if row["old_key"] and row["old_key"] != key and await storage.delete_object(row["old_key"]):
        await session.execute(text("DELETE FROM storage_cleanup WHERE key = :key"), {"key": row["old_key"]})
        await session.commit()

    response.headers["ETag"] = etag(row["version"])
    return ExpenseOut.model_validate(dict(row))


@router.get("")
async def get_receipt(expense_id: int, user: User = Depends(current_user), session: AsyncSession = Depends(get_session)):
    expense = await _own_expense(session, expense_id, user)
    if not expense.receipt_key:
        raise not_found("receipt")
    return {"url": await storage.presign_download(expense.receipt_key),
            "expires_in": get_settings().receipt_download_seconds}
