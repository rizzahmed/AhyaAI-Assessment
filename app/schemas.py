from datetime import date, datetime
from decimal import Decimal
from typing import Annotated

from typing import Any

from pydantic import BaseModel, ConfigDict, EmailStr, Field, StringConstraints, field_validator

Currency = Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")]
# Money is a Decimal: more than 0, at most 2 decimal places, fits NUMERIC(14,2). Never a float.
Money = Annotated[Decimal, Field(gt=0, max_digits=14, decimal_places=2)]


class RegisterIn(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    base_currency: Currency

    @field_validator("email")
    @classmethod
    def lower_email(cls, v: str) -> str:
        return v.lower()


class LoginIn(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=128)

    @field_validator("email")
    @classmethod
    def lower_email(cls, v: str) -> str:
        return v.lower()


class RefreshIn(BaseModel):
    refresh_token: str


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    email: str
    base_currency: str
    created_at: datetime


class TokenPair(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int


class CategoryIn(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    monthly_budget: Money | None = None


class CategoryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    monthly_budget: Decimal | None


class CategorySpendOut(CategoryOut):
    """A category with what the user spent in it this month (in their base currency)."""

    month: date
    spent_this_month: Decimal
    percent_used: Decimal | None  # null when the category has no budget


class ExpenseIn(BaseModel):
    category_id: int
    amount: Money
    currency: Currency
    description: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] | None = None
    spent_on: date


class ExpensePatch(BaseModel):
    """Every field is optional; only the fields that are sent are changed."""

    category_id: int | None = None
    amount: Money | None = None
    currency: Currency | None = None
    description: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] | None = None
    spent_on: date | None = None

    @field_validator("category_id", "amount", "currency", "spent_on")
    @classmethod
    def not_null(cls, v):
        if v is None:
            raise ValueError("must not be null")  # only description may be set to null
        return v


class ExpenseOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    category_id: int
    amount: Decimal
    currency: str
    description: str | None
    spent_on: date
    receipt_key: str | None
    version: int
    created_at: datetime
    updated_at: datetime


class ExpensePage(BaseModel):
    items: list[ExpenseOut]
    next_cursor: str | None


class ReportRow(BaseModel):
    category_id: int
    category: str
    total: Decimal
    budget: Decimal | None
    percent_used: Decimal | None
    previous_total: Decimal
    change: Decimal
    change_percent: Decimal | None  # null when last month was 0
    unconverted_expenses: int  # expenses skipped because no exchange rate exists for their currency


class MonthlyReport(BaseModel):
    year: int
    month: int
    base_currency: str
    total: Decimal
    previous_total: Decimal
    categories: list[ReportRow]


class NotificationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    category_id: int
    month: date
    level: int
    message: str
    created_at: datetime


class NotificationPage(BaseModel):
    items: list[NotificationOut]
    next_cursor: str | None


class ImportJobOut(BaseModel):
    model_config = ConfigDict(from_attributes=True, populate_by_name=True)

    job_id: int = Field(validation_alias="id")
    status: str
    total_rows: int
    rows_done: int
    rows_skipped: int
    rows_failed: int
    errors: list[dict[str, Any]]
    error_message: str | None
    created_at: datetime
    finished_at: datetime | None


class UploadUrlIn(BaseModel):
    content_type: str
    size: int = Field(gt=0)


class ConfirmIn(BaseModel):
    key: str = Field(min_length=10, max_length=300)
