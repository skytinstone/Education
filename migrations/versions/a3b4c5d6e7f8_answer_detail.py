"""정답지 해설 자세히 — 핵심 개념·자주 하는 실수·교재 근거 (problem_answers.ai_meta)

Revision ID: a3b4c5d6e7f8
Revises: f2a3b4c5d6e7
Create Date: 2026-12-07 20:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 'a3b4c5d6e7f8'
down_revision: Union[str, Sequence[str], None] = 'f2a3b4c5d6e7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('problem_answers', sa.Column('ai_meta', postgresql.JSONB(astext_type=sa.Text())))


def downgrade() -> None:
    op.drop_column('problem_answers', 'ai_meta')
