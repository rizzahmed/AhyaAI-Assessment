"""categories and expenses

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-10 18:19:24.624826

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0002'
down_revision: Union[str, Sequence[str], None] = '0001'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # needed by the trigram index below (used for the q= search on description)
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")

    op.create_table('categories',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.Column('user_id', sa.BigInteger(), nullable=False),
    sa.Column('name', sa.String(length=100), nullable=False),
    sa.Column('monthly_budget', sa.Numeric(precision=14, scale=2), nullable=True),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('uq_categories_user_lower_name', 'categories', ['user_id', sa.literal_column('lower(name)')], unique=True)
    op.create_table('expenses',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.Column('user_id', sa.BigInteger(), nullable=False),
    sa.Column('category_id', sa.BigInteger(), nullable=False),
    sa.Column('amount', sa.Numeric(precision=14, scale=2), nullable=False),
    sa.Column('currency', sa.CHAR(length=3), nullable=False),
    sa.Column('description', sa.String(length=500), nullable=True),
    sa.Column('spent_on', sa.Date(), nullable=False),
    sa.Column('receipt_key', sa.String(length=300), nullable=True),
    sa.Column('version', sa.Integer(), server_default='1', nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['category_id'], ['categories.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_expenses_description_trgm', 'expenses', ['description'], unique=False, postgresql_using='gin', postgresql_ops={'description': 'gin_trgm_ops'})
    op.create_index('ix_expenses_user_category_spent_id', 'expenses', ['user_id', 'category_id', sa.literal_column('spent_on DESC'), sa.literal_column('id DESC')], unique=False)
    op.create_index('ix_expenses_user_spent_id', 'expenses', ['user_id', sa.literal_column('spent_on DESC'), sa.literal_column('id DESC')], unique=False)


def downgrade() -> None:
    op.drop_index('ix_expenses_user_spent_id', table_name='expenses')
    op.drop_index('ix_expenses_user_category_spent_id', table_name='expenses')
    op.drop_index('ix_expenses_description_trgm', table_name='expenses', postgresql_using='gin', postgresql_ops={'description': 'gin_trgm_ops'})
    op.drop_table('expenses')
    op.drop_index('uq_categories_user_lower_name', table_name='categories')
    op.drop_table('categories')
