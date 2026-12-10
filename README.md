# Expense Tracker API

![Setup guide](docs/setup.gif)

*The animation above shows the setup steps on Windows. Linux/macOS commands are in the Setup section below.*

FastAPI, async SQLAlchemy 2.0, Pydantic v2, Alembic, PostgreSQL and Redis. Money is always `Decimal` in Python and
`NUMERIC` in the database, never float.

## AI usage

I used Claude (Anthropic's AI assistant) while building this project. It helped with the design and wrote most of the
first drafts of the code and tests. I ran and committed the work step by step and I can explain any part of it in the
review call.

## Setup

You need Python 3.11+, PostgreSQL and Redis running on your machine.

```bash
python -m venv .venv
.venv\Scripts\activate            # Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
copy .env.example .env             # Linux/macOS: cp .env.example .env  (then edit the values)
```

Create two databases once: `CREATE DATABASE expenses;` and `CREATE DATABASE expenses_test;`.
Set `DATABASE_URL` and `TEST_DATABASE_URL` in `.env` (the test name must end with `_test`).

```bash
alembic upgrade head               # migrations (also seeds exchange rates)
uvicorn app.main:app --reload      # API: http://127.0.0.1:8000/docs
python -m app.worker               # worker, in a second terminal (budget alerts, S3 clean-up)
```

Receipts need S3. Locally I use Floci (see Deployment notes) and set `S3_ENDPOINT_URL` in `.env`.

## Tests

```bash
pytest
```

One command. Tests use a real PostgreSQL (`TEST_DATABASE_URL`), clean tables for every test, and `moto` for S3.
Redis must be running. Result: **109 tests, 96% coverage**.

## Design notes

### Indexes

| Index | Why |
|---|---|
| expenses `(user_id, spent_on DESC, id DESC)` | the list query and its keyset cursor: rows come out sorted and the database stops after `LIMIT` |
| expenses `(user_id, category_id, spent_on DESC, id DESC)` | the same list filtered by category, and the monthly report |
| expenses `GIN (description gin_trgm_ops)` | `q=` uses `ILIKE '%text%'`, which a btree cannot use |
| categories unique `(user_id, lower(name))` | one name per user, gives the `409` |
| expenses unique `(user_id, import_key)` (partial) | a CSV row can be imported only once |
| notifications unique `(category_id, month, level)` | an alert fires once per category, month and level |
| outbox_events partial index (not processed) | the worker only looks at pending events |
| exchange_rates primary key `(currency, valid_on)` | "latest rate on or before a day" is an index lookup |

### Monthly report

`GET /api/v1/reports/monthly?year=&month=` is one SQL statement (`app/services/reports.py`): joins, `GROUP BY`,
`LAG()` for the previous month. `rate_to_usd` is the value of one unit in USD; converting is
`amount * rate_to_usd(from) / rate_to_usd(base)`. An expense uses the rate of its own day; if that day has none, the
latest earlier rate is used. A currency with no rate at all is not summed and is counted in `unconverted_expenses`.

### ETag and idempotency

- `PATCH` needs `If-Match` (`428` if missing, `412` if old). The version check and the update are one SQL statement
  (CTE with `FOR UPDATE` + `UPDATE ... version + 1`), so two parallel requests cannot both win.
- `Idempotency-Key` on `POST /expenses`: the key row and the expense are written in the same transaction with
  `INSERT ... ON CONFLICT`. Same key and body returns the first response, different body is `422`, parallel requests
  with the same key create one expense. Keys expire after 24 hours.

### Budget alerts

Expense create, edit, delete and CSV batches write an `expense.changed` event into `outbox_events` in the same
transaction. The worker (`FOR UPDATE SKIP LOCKED`) recomputes the category total for that month from the database and
inserts the 80% / 100% notification with `ON CONFLICT DO NOTHING`, so an event processed twice still gives one
notification. Read them with `GET /api/v1/notifications`.

**Edit and delete:** the total is always recomputed from the database, so it is correct after any edit or delete
(moving an expense to another month checks both months). An alert that was already created is **not taken back** if the
total later falls under the line, and a level fires only once per month, so it does not repeat when the total climbs
again.

### CSV import

`POST /api/v1/expenses/import` (columns `date,amount,currency,category,description`) returns `202` and a `job_id`;
`GET /api/v1/imports/{job_id}` shows counts and the bad rows (row 1 is the first row after the header). The file is
saved in chunks and read in batches of 1000 rows, never fully in memory (up to 100,000 rows). Each batch is one
insert `ON CONFLICT DO NOTHING`. The same file twice returns the same job and creates no duplicates.

### Receipts

All S3 code is in `app/storage.py`. `POST /expenses/{id}/receipt/upload-url` returns a presigned POST (jpg/png/pdf,
max 5 MB, key `receipts/{user_id}/{expense_id}/{uuid}.{ext}`). After uploading, `.../receipt/confirm` checks the object
exists and reads its first bytes (a `.exe` renamed `.png` is rejected and deleted). `GET .../receipt` gives a download
link valid 15 minutes. Deleting an expense deletes its file: the key is saved in `storage_cleanup` in the same
transaction, and if the S3 delete fails the worker retries it.

## Postman

`postman/expense-tracker.postman_collection.json` has every endpoint. Run Register, then Login: tokens, ids and the
ETag are saved in collection variables.

## Deployment notes (Floci)

I deploy and test against [Floci](https://floci.io/aws/), a local AWS emulator on port 4566 that works with the AWS CLI
and boto3 by changing only the endpoint URL. The same commands work on real AWS without `--endpoint-url`.

```bash
docker run -d --name floci -p 4566:4566 -v /var/run/docker.sock:/var/run/docker.sock floci/floci:latest
export AWS_ENDPOINT_URL=http://localhost:4566 AWS_ACCESS_KEY_ID=test AWS_SECRET_ACCESS_KEY=test AWS_DEFAULT_REGION=us-east-1
```

- **API and worker:** same code, two processes. On EC2 they are two systemd services; on ECS they are two services
  (`api` behind a load balancer, `worker` without one). The worker can be scaled because of `SKIP LOCKED`.
  Floci supports ECS and EC2 (`aws ecs create-cluster --cluster-name expense-dev`).
- **Database:** RDS PostgreSQL in a **private subnet**, not publicly accessible. Its security group allows port 5432
  only from the security group of the API/worker.
- **Secrets:** `DATABASE_URL` and `JWT_SECRET` are not in the code. They live in Secrets Manager (or SSM Parameter
  Store) and are given to the app as environment variables at start:
  ```bash
  aws secretsmanager create-secret --name expense/jwt-secret --secret-string "<long random string>"
  aws ssm put-parameter --name /expense/database-url --type SecureString --value "<database url>"
  ```
- **Redis:** ElastiCache (private, security group open only to the app). It only holds login counters. **If Redis is
  down**, the login limit is skipped (a warning is logged) so users can still log in; passwords are still checked. Idempotency,
  alerts and imports use PostgreSQL only.
- **S3:** one private bucket, public access blocked, access through the IAM role (no keys in the app):
  ```bash
  aws s3 mb s3://expense-receipts
  aws s3api put-public-access-block --bucket expense-receipts \
    --public-access-block-configuration BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
  ```
  Minimal IAM policy for the app role:
  ```json
  {
    "Version": "2012-10-17",
    "Statement": [{
      "Effect": "Allow",
      "Action": ["s3:PutObject", "s3:GetObject", "s3:DeleteObject"],
      "Resource": "arn:aws:s3:::expense-receipts/receipts/*"
    }]
  }
  ```
  For Floci put `S3_ENDPOINT_URL=http://localhost:4566`, `AWS_ACCESS_KEY_ID=test`, `AWS_SECRET_ACCESS_KEY=test` in `.env`.
- **Migrations without downtime:** run `alembic upgrade head` as a one-off step before the new version gets traffic,
  and only write migrations the old code can live with: first add the new column/table (old code ignores it), deploy
  the new code, remove the old thing in a later release. Use rolling deploys so old and new versions run together briefly.

## Short answers

**1. Why presigned URLs for receipts?** The file goes straight from the client to S3, so it does not use the API's
bandwidth, memory or timeouts, and the bucket stays private. The URL is signed for one key, one type, a size range and a
short time, so the client needs no AWS credentials.

**2. 20 million expenses and the list is slow.** I run `EXPLAIN (ANALYZE, BUFFERS)` on the real query and look for a
sequential scan, a big sort or many buffer reads. Then I check the composite index `(user_id, spent_on DESC, id DESC)`
that matches the filter and the sort, that offset pagination is not used (`OFFSET` reads and drops all skipped rows,
keyset does not), that there is no N+1 (one query per row for the category), that `ILIKE` has a trigram index, and that
statistics are fresh (`ANALYZE`).

**3. Three API servers behind a load balancer.** Anything kept in one process breaks. Here the login counter is in Redis,
idempotency keys and ETags are in PostgreSQL, and alerts use `SKIP LOCKED`, so those are fine. The weak point is the CSV
import task, which runs inside one server: if it restarts, the job stops (the worker marks it failed after 10 minutes
and a re-upload continues it without duplicates).

**4. Outbox has 500,000 pending events after 2 hours.** First check whether the worker is running or failing
(`last_error`, `attempts`). If it is only slow, start more workers (safe with `SKIP LOCKED`) and raise the batch size.
The worker already groups events by user, category and month, so many events for one category cost one calculation.
Then fix the slow part and add an alarm on the age of the oldest pending event.

**5. Simple over perfect.** The CSV import runs as an `asyncio` task inside the API process instead of a queue. It is
much less to build and run, and the job state is in PostgreSQL, so retrying is safe. The price is that a restart
interrupts a job; with more time I would let the existing worker process pick `queued` jobs.

## Not finished

- **Unconfirmed uploads:** a file uploaded to S3 but never confirmed stays there. To build: a worker task that lists
  `receipts/` and deletes objects older than one day that no `expenses.receipt_key` points to.
- **Import in the worker:** the API only saves the file and creates the job; the worker takes `queued` jobs.
- **Real exchange rates:** the rates are seeded demo data. To build: a daily worker task that fetches rates from a
  provider and inserts one row per currency per day.
- **Expired refresh tokens** are not deleted. To build: one `DELETE ... WHERE expires_at < now()` in the worker loop.
