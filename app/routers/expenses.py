import base64
from datetime import date
from decimal import Decimal

from fastapi import APIRouter, Depends, Header, Query, Response
from fastapi.responses import JSONResponse
from sqlalchemy import delete, select, text, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.deps import current_user
from app.errors import AppError, not_found
from app import storage
from app.models import Category, Expense, StorageCleanup, User
from app.schemas import ExpenseIn, ExpenseOut, ExpensePage, ExpensePatch
from app.services import idempotency
from app.services.outbox import emit_expense_changed

router = APIRouter(prefix="/expenses", tags=["expenses"])


def encode_cursor(expense: Expense) -> str:
    return base64.urlsafe_b64encode(f"{expense.spent_on.isoformat()}|{expense.id}".encode()).decode()


def decode_cursor(cursor: str) -> tuple[date, int]:
    try:
        spent_on, expense_id = base64.urlsafe_b64decode(cursor.encode()).decode().split("|")
        return date.fromisoformat(spent_on), int(expense_id)
    except ValueError:
        raise AppError(400, "invalid_cursor", "The cursor is not valid")


def etag(version: int) -> str:
    return f'"{version}"'


def parse_if_match(value: str | None) -> int:
    if value is None:
        raise AppError(428, "precondition_required", "Send the If-Match header with the ETag you got from GET")
    v = value.strip()
    if v.startswith("W/"):
        v = v[2:]
    try:
        return int(v.strip('"'))
    except ValueError:
        raise AppError(400, "invalid_if_match", "If-Match must be an ETag you received from this API")


@router.post("", status_code=201, response_model=ExpenseOut)
async def create_expense(
    body: ExpenseIn,
    response: Response,
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", min_length=1, max_length=200),
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    if idempotency_key:
        replay = await idempotency.begin(
            session, user.id, idempotency_key, idempotency.request_hash(body.model_dump(mode="json")))
        if replay is not None:  # same key, same body: send the first response again, create nothing
            return JSONResponse(replay.body, replay.status,
                                headers={"ETag": etag(replay.body["version"]), "Idempotent-Replay": "true"})

    # The category must belong to this user. Someone else's category looks the same as a missing one: 404.
    owned = await session.execute(
        select(Category.id).where(Category.id == body.category_id, Category.user_id == user.id))
    if owned.first() is None:
        raise not_found("category")

    expense = Expense(user_id=user.id, **body.model_dump())
    session.add(expense)
    await session.flush()
    await session.refresh(expense)  # loads version, created_at, updated_at that the database filled in
    await emit_expense_changed(session, user.id, {(expense.category_id, expense.spent_on)})
    result = ExpenseOut.model_validate(expense)
    if idempotency_key:
        await idempotency.finish(session, user.id, idempotency_key, 201, result.model_dump(mode="json"))
    await session.commit()  # expense + outbox event + idempotency key are saved together
    response.headers["ETag"] = etag(result.version)
    return result


@router.get("", response_model=ExpensePage)
async def list_expenses(
    category_id: int | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    min_amount: Decimal | None = Query(None, ge=0),
    max_amount: Decimal | None = Query(None, ge=0),
    currency: str | None = Query(None, pattern=r"^[A-Z]{3}$"),
    q: str | None = Query(None, min_length=1, max_length=100),
    limit: int = Query(20, ge=1, le=100),
    cursor: str | None = None,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    stmt = select(Expense).where(Expense.user_id == user.id)
    if category_id is not None:
        stmt = stmt.where(Expense.category_id == category_id)
    if date_from is not None:
        stmt = stmt.where(Expense.spent_on >= date_from)
    if date_to is not None:
        stmt = stmt.where(Expense.spent_on <= date_to)
    if min_amount is not None:
        stmt = stmt.where(Expense.amount >= min_amount)
    if max_amount is not None:
        stmt = stmt.where(Expense.amount <= max_amount)
    if currency is not None:
        stmt = stmt.where(Expense.currency == currency)
    if q is not None:
        escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        stmt = stmt.where(Expense.description.ilike(f"%{escaped}%", escape="\\"))

    # Keyset pagination: "give me the rows that come after the last one you saw", not "skip N rows".
    # New rows added meanwhile cannot shift the pages, so nothing is repeated or missed.
    if cursor is not None:
        stmt = stmt.where(tuple_(Expense.spent_on, Expense.id) < tuple_(*decode_cursor(cursor)))

    stmt = stmt.order_by(Expense.spent_on.desc(), Expense.id.desc()).limit(limit + 1)  # one extra: is there a next page?
    rows = list((await session.execute(stmt)).scalars())

    has_more = len(rows) > limit
    items = rows[:limit]
    return ExpensePage(items=items, next_cursor=encode_cursor(items[-1]) if has_more else None)


@router.get("/{expense_id}", response_model=ExpenseOut)
async def get_expense(
    expense_id: int, response: Response, user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    expense = (await session.execute(
        select(Expense).where(Expense.id == expense_id, Expense.user_id == user.id))).scalar_one_or_none()
    if expense is None:
        raise not_found("expense")
    response.headers["ETag"] = etag(expense.version)
    return expense


_PATCHABLE = ("category_id", "amount", "currency", "description", "spent_on")


@router.patch("/{expense_id}", response_model=ExpenseOut)
async def update_expense(
    expense_id: int,
    body: ExpensePatch,
    response: Response,
    if_match: str | None = Header(None),
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    version = parse_if_match(if_match)
    changes = body.model_dump(exclude_unset=True)
    if not changes:
        raise AppError(422, "validation_error", "Send at least one field to change")
    if "category_id" in changes:
        owned = await session.execute(
            select(Category.id).where(Category.id == changes["category_id"], Category.user_id == user.id))
        if owned.first() is None:
            raise not_found("category")

    # The version check and the update are ONE statement. The CTE "old" locks the row only if the version still
    # matches. A second request with the same version waits for the lock, then re-checks, finds the version
    # changed, matches no row, and gets 412. The old category and date are returned for the outbox event.
    assignments = ", ".join(f"{column} = :{column}" for column in _PATCHABLE if column in changes)
    row = (await session.execute(text(f"""
        WITH old AS (
            SELECT id, category_id AS old_category_id, spent_on AS old_spent_on
            FROM expenses WHERE id = :expense_id AND user_id = :user_id AND version = :version
            FOR UPDATE
        ), upd AS (
            UPDATE expenses e SET {assignments}, version = e.version + 1, updated_at = now()
            FROM old WHERE e.id = old.id
            RETURNING e.id, e.category_id, e.amount, e.currency, e.description, e.spent_on, e.receipt_key,
                      e.version, e.created_at, e.updated_at
        )
        SELECT upd.*, old.old_category_id, old.old_spent_on FROM upd JOIN old ON old.id = upd.id
    """), {**changes, "expense_id": expense_id, "user_id": user.id, "version": version})).mappings().first()

    if row is None:
        exists = await session.execute(select(Expense.id).where(Expense.id == expense_id, Expense.user_id == user.id))
        if exists.first() is None:
            raise not_found("expense")
        raise AppError(412, "version_conflict", "The expense was changed by someone else. Get it again and retry.")

    await emit_expense_changed(session, user.id, {
        (row["old_category_id"], row["old_spent_on"]), (row["category_id"], row["spent_on"])})
    await session.commit()
    response.headers["ETag"] = etag(row["version"])
    return ExpenseOut.model_validate(dict(row))


@router.delete("/{expense_id}", status_code=204)
async def delete_expense(
    expense_id: int, user: User = Depends(current_user), session: AsyncSession = Depends(get_session)
):
    deleted = (await session.execute(
        delete(Expense).where(Expense.id == expense_id, Expense.user_id == user.id)
        .returning(Expense.category_id, Expense.spent_on, Expense.receipt_key))).first()
    if deleted is None:
        raise not_found("expense")
    await emit_expense_changed(session, user.id, {(deleted.category_id, deleted.spent_on)})
    if deleted.receipt_key:
        session.add(StorageCleanup(key=deleted.receipt_key))  # saved in the same transaction as the delete
    await session.commit()

    if deleted.receipt_key and await storage.delete_object(deleted.receipt_key):
        await session.execute(delete(StorageCleanup).where(StorageCleanup.key == deleted.receipt_key))
        await session.commit()
    # if S3 failed, the key stays in storage_cleanup and the worker deletes the file later
    return Response(status_code=204)
