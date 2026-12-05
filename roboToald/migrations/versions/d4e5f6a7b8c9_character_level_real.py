"""store character level as a real number

Revision ID: d4e5f6a7b8c9
Revises: c7d8e9f0a1b2
Create Date: 2026-12-05 12:00:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "d4e5f6a7b8c9"
down_revision: Union[str, None] = "c7d8e9f0a1b2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Keep fractional levels. An Integer column truncates them on the way in."""
    with op.batch_alter_table("sso_account_character") as batch_op:
        batch_op.alter_column(
            "level",
            existing_type=sa.Integer(),
            type_=sa.Float(),
            existing_nullable=True,
        )


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table("sso_account_character") as batch_op:
        batch_op.alter_column(
            "level",
            existing_type=sa.Float(),
            type_=sa.Integer(),
            existing_nullable=True,
        )
