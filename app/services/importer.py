"""CSV import. Runs in the background after the upload; the file is read in small batches, never fully in memory.

Expected columns: date (YYYY-MM-DD), amount, currency, category, and an optional description.
Row numbers in the errors list count data rows: the first row after the header is row 1.
"""
import asyncio
import csv
import itertools
import logging
import os
from datetime import date, datetime, timezone
from typing import Any

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.config import get_settings
from app.db import SessionLocal
from app.models import Category, Expense, ImportJob
from app.schemas import Money
from app.services.outbox import emit_expense_changed

log = logging.getLogger("app.importer")

REQUIRED_COLUMNS = {"date", "amount", "currency", "category"}
_money = TypeAdapter(Money)
_tasks: set[asyncio.Task] = set()  # keeps a reference so a running import is not garbage collected


def start_in_background(job_id: int, path: str) -> asyncio.Task:
    task = asyncio.create_task(run_import(job_id, path))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task


def read_header(path: str) -> list[str]:
    with open(path, newline="", encoding="utf-8-sig") as f:
        first = next(csv.reader(f), [])
    return [h.strip().lower() for h in first]


def validate_row(row: dict[str, Any], categories: dict[str, int]) -> tuple[dict | None, str | None]:
    """Returns (values for the expense, None) or (None, the reason the row is bad)."""
    if None in row:
        return None, "too many columns"
    values = {k: (v or "").strip() for k, v in row.items()}
    for column in REQUIRED_COLUMNS:
        if not values.get(column):
            return None, f"{column} is missing"
    try:
        spent_on = date.fromisoformat(values["date"])
    except ValueError:
        return None, "date must look like 2026-12-31"
    try:
        amount = _money.validate_python(values["amount"])
    except ValidationError:
        return None, "amount must be more than 0 with at most 2 decimal places"
    currency = values["currency"]
    if len(currency) != 3 or not currency.isascii() or not currency.isalpha() or not currency.isupper():
        return None, "currency must be 3 capital letters, like PKR"
    category_id = categories.get(values["category"].lower())
    if category_id is None:
        return None, f"unknown category '{values['category']}'"
    description = values.get("description") or None
    if description and len(description) > 500:
        return None, "description is longer than 500 characters"
    return {"category_id": category_id, "amount": amount, "currency": currency, "description": description,
            "spent_on": spent_on}, None


async def run_import(job_id: int, path: str) -> None:
    settings = get_settings()
    try:
        async with SessionLocal() as session:
            job = await session.get(ImportJob, job_id)
            user_id, file_hash = job.user_id, job.file_sha256
            await session.execute(update(ImportJob).where(ImportJob.id == job_id).values(
                status="running", rows_done=0, rows_skipped=0, rows_failed=0, total_rows=0, errors=[],
                error_message=None, finished_at=None, updated_at=datetime.now(timezone.utc)))
            await session.commit()
            categories = {name.lower(): cid for cid, name in (await session.execute(
                select(Category.id, Category.name).where(Category.user_id == user_id))).all()}

        totals = {"total": 0, "done": 0, "skipped": 0, "failed": 0}
        errors: list[dict] = []
        row_number = 0

        with open(path, newline="", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            reader.fieldnames = [h.strip().lower() for h in (reader.fieldnames or [])]
            while True:
                # reading and parsing the file is blocking work, so it runs in a thread
                batch = await asyncio.to_thread(lambda: list(itertools.islice(reader, settings.import_batch_size)))
                if not batch:
                    break

                good, bad = [], 0
                for raw in batch:
                    row_number += 1
                    values, reason = validate_row(raw, categories)
                    if values is None:
                        bad += 1
                        if len(errors) < settings.import_max_errors_stored:
                            errors.append({"row": row_number, "error": reason})
                    else:
                        values.update(user_id=user_id, import_key=f"{file_hash}:{row_number}")
                        good.append(values)

                inserted = 0
                async with SessionLocal() as session:
                    if good:
                        result = await session.execute(
                            pg_insert(Expense).values(good)
                            .on_conflict_do_nothing(index_elements=["user_id", "import_key"],
                                                    index_where=text("import_key IS NOT NULL"))
                            .returning(Expense.id))
                        inserted = len(result.all())
                        # one outbox event per (category, month) in this batch, in the same transaction
                        await emit_expense_changed(session, user_id, {(g["category_id"], g["spent_on"]) for g in good})
                    totals["total"] += len(batch)
                    totals["done"] += inserted
                    totals["skipped"] += len(good) - inserted
                    totals["failed"] += bad
                    await session.execute(update(ImportJob).where(ImportJob.id == job_id).values(
                        total_rows=totals["total"], rows_done=totals["done"], rows_skipped=totals["skipped"],
                        rows_failed=totals["failed"], errors=errors, updated_at=datetime.now(timezone.utc)))
                    await session.commit()

        await _finish(job_id, "completed", None)
    except Exception as exc:  # noqa: BLE001 - the job must end up as "failed", not stay "running"
        log.exception("import %s failed", job_id)
        await _finish(job_id, "failed", str(exc)[:500])
    finally:
        await asyncio.to_thread(_remove, path)


async def _finish(job_id: int, status: str, message: str | None) -> None:
    async with SessionLocal() as session:
        await session.execute(update(ImportJob).where(ImportJob.id == job_id).values(
            status=status, error_message=message, finished_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc)))
        await session.commit()


def _remove(path: str) -> None:
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
