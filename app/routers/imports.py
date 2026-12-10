import asyncio
import hashlib
import os
import uuid

from fastapi import APIRouter, Depends, UploadFile
from fastapi.responses import JSONResponse
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_session
from app.deps import current_user
from app.errors import AppError, not_found
from app.models import ImportJob, User
from app.schemas import ImportJobOut
from app.services import importer

router = APIRouter(tags=["imports"])


@router.post("/expenses/import", status_code=202)
async def start_import(file: UploadFile, user: User = Depends(current_user), session: AsyncSession = Depends(get_session)):
    """Saves the upload to disk in chunks (while hashing it), then imports it in the background."""
    settings = get_settings()
    user_id = user.id  # read now: after a rollback the user object is expired and cannot be read
    await asyncio.to_thread(os.makedirs, settings.import_tmp_dir, exist_ok=True)
    path = os.path.join(settings.import_tmp_dir, f"{uuid.uuid4().hex}.csv")
    digest, size, lines = hashlib.sha256(), 0, 0
    try:
        with open(path, "wb") as out:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                lines += chunk.count(b"\n")
                if size > settings.import_max_bytes or lines > settings.import_max_rows + 2:
                    raise AppError(413, "file_too_large", f"At most {settings.import_max_rows} rows are allowed")
                digest.update(chunk)
                await asyncio.to_thread(out.write, chunk)

        header = await asyncio.to_thread(importer.read_header, path)
        missing = importer.REQUIRED_COLUMNS - set(header)
        if missing:
            raise AppError(422, "invalid_csv", "The CSV needs these columns: date, amount, currency, category "
                                               "(description is optional). Missing: " + ", ".join(sorted(missing)))
    except BaseException:
        await asyncio.to_thread(importer._remove, path)
        raise

    file_hash = digest.hexdigest()
    job_id = None
    session.add(ImportJob(user_id=user_id, file_sha256=file_hash, filename=(file.filename or "")[:255], status="queued"))
    try:
        await session.commit()
    except IntegrityError:  # this user already uploaded this exact file (maybe a moment ago, in parallel)
        await session.rollback()
        job_id, status = (await session.execute(
            select(ImportJob.id, ImportJob.status).where(
                ImportJob.user_id == user_id, ImportJob.file_sha256 == file_hash))).one()
        if status != "failed":  # same file again: no new job, nothing is imported twice
            await asyncio.to_thread(importer._remove, path)
            return JSONResponse({"job_id": job_id, "status": status, "duplicate": True}, 202)
        await session.execute(update(ImportJob).where(ImportJob.id == job_id).values(status="queued"))
        await session.commit()  # a failed job is run again; rows saved before are skipped through import_key
    else:
        job_id = (await session.execute(
            select(ImportJob.id).where(ImportJob.user_id == user_id, ImportJob.file_sha256 == file_hash))).scalar_one()

    importer.start_in_background(job_id, path)
    return JSONResponse({"job_id": job_id, "status": "queued", "duplicate": False}, 202)


@router.get("/imports/{job_id}", response_model=ImportJobOut)
async def get_import(job_id: int, user: User = Depends(current_user), session: AsyncSession = Depends(get_session)):
    job = (await session.execute(
        select(ImportJob).where(ImportJob.id == job_id, ImportJob.user_id == user.id))).scalar_one_or_none()
    if job is None:
        raise not_found("import job")
    return job
