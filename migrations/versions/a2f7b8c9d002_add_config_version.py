"""associate checks with target config_version

Revision ID: a2f7b8c9d002
Revises: e3770def9f29
Create Date: 2026-12-13 20:15:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a2f7b8c9d002"
down_revision: Union[str, Sequence[str], None] = "e3770def9f29"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "targets",
        sa.Column(
            "config_version",
            sa.Integer(),
            server_default="1",
            nullable=False,
        ),
    )
    op.add_column(
        "checks",
        sa.Column(
            "config_version",
            sa.Integer(),
            server_default="1",
            nullable=False,
        ),
    )
    op.create_index(
        "ix_checks_target_version_ts",
        "checks",
        ["target_id", "config_version", "ts"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_checks_target_version_ts", table_name="checks")
    op.drop_column("checks", "config_version")
    op.drop_column("targets", "config_version")
