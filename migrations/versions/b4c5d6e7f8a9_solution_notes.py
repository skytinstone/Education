"""줄노트 (solution_notes) — QR 로 연 기기에서 손으로 쓴 풀이와 줄별 첨삭

Revision ID: b4c5d6e7f8a9
Revises: b7c8d9e0f1a2
Create Date: 2026-12-15 22:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 'b4c5d6e7f8a9'
down_revision: Union[str, Sequence[str], None] = 'b7c8d9e0f1a2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'solution_notes',
        sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('user_id', sa.UUID(), nullable=False),
        sa.Column('problem_id', sa.String(length=64), nullable=False),
        sa.Column('status', sa.String(length=12), server_default='open', nullable=False),
        sa.Column('rows', sa.SmallInteger(), nullable=True),
        sa.Column('storage_path', sa.String(length=512), nullable=True),
        sa.Column('review', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column('error', sa.String(length=300), nullable=True),
        sa.Column('opened_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('submitted_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint("status IN ('open', 'reviewing', 'done', 'failed')", name='solution_note_status'),
        sa.ForeignKeyConstraint(['problem_id'], ['problems.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('user_id', 'problem_id', name='uq_solution_note_user_problem'),
    )
    op.create_index(op.f('ix_solution_notes_problem_id'), 'solution_notes', ['problem_id'], unique=False)


def downgrade() -> None:
    op.drop_index(op.f('ix_solution_notes_problem_id'), table_name='solution_notes')
    op.drop_table('solution_notes')
