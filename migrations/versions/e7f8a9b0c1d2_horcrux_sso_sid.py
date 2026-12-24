"""Horcrux 백채널 로그아웃 — 지금 로그인이 어느 Horcrux 플랫폼 세션에서 왔는지 (users.sso_sid)

Revision ID: e7f8a9b0c1d2
Revises: d6e7f8a9b0c1
Create Date: 2026-12-24 18:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'e7f8a9b0c1d2'
down_revision: Union[str, Sequence[str], None] = 'd6e7f8a9b0c1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('users', sa.Column('sso_sid', sa.String(length=64), nullable=True))


def downgrade() -> None:
    op.drop_column('users', 'sso_sid')
