"""교재 한 권 업로드 (textbooks · textbook_pages · textbook_notes)

Revision ID: e1f2a3b4c5d6
Revises: d1e2f3a4b5c6
Create Date: 2026-12-07 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects.postgresql import JSONB, UUID

# revision identifiers, used by Alembic.
revision: str = 'e1f2a3b4c5d6'
down_revision: Union[str, Sequence[str], None] = 'd1e2f3a4b5c6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'textbooks',
        sa.Column('id', UUID(as_uuid=True), primary_key=True),
        sa.Column('user_id', UUID(as_uuid=True), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('project_id', UUID(as_uuid=True), sa.ForeignKey('projects.id', ondelete='CASCADE'), nullable=False, index=True),
        sa.Column('filename', sa.String(length=255), nullable=False),
        sa.Column('size_bytes', sa.Integer(), nullable=False),
        sa.Column('page_count', sa.Integer(), server_default='0', nullable=False),
        sa.Column('pages_done', sa.Integer(), server_default='0', nullable=False),
        sa.Column('ocr_pages', sa.Integer(), server_default='0', nullable=False),
        sa.Column('status', sa.String(length=12), server_default='uploaded', nullable=False),
        sa.Column('error', sa.Text()),
        sa.Column('storage_path', sa.Text()),
        sa.Column('cover_path', sa.Text()),
        sa.Column('info', JSONB()),
        sa.Column('toc', JSONB()),
        sa.Column('rights_confirmed', sa.Boolean(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('heartbeat_at', sa.DateTime(timezone=True)),
        sa.Column('ready_at', sa.DateTime(timezone=True)),
        sa.CheckConstraint("status IN ('uploaded', 'reading', 'indexing', 'ready', 'failed')", name='textbook_status'),
    )
    # 쪽 단위 임베딩 — 검색은 항상 교재 하나(많아야 수천 쪽) 안에서만 하므로 근사 인덱스 없이 정확히 계산한다
    op.create_table(
        'textbook_pages',
        sa.Column('textbook_id', UUID(as_uuid=True), sa.ForeignKey('textbooks.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('page_no', sa.Integer(), primary_key=True),
        sa.Column('text', sa.Text(), nullable=False),
        sa.Column('method', sa.String(length=8), nullable=False),
        sa.Column('label', sa.String(length=16)),
        sa.Column('embedding', Vector(1536)),
    )
    op.create_table(
        'textbook_notes',
        sa.Column('id', UUID(as_uuid=True), primary_key=True),
        sa.Column('user_id', UUID(as_uuid=True), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('project_id', UUID(as_uuid=True), sa.ForeignKey('projects.id', ondelete='CASCADE'), nullable=False, unique=True),
        sa.Column('textbook_id', UUID(as_uuid=True), sa.ForeignKey('textbooks.id', ondelete='SET NULL')),
        sa.Column('content', JSONB(), nullable=False),
        sa.Column('generation_meta', JSONB()),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    )


def downgrade() -> None:
    op.drop_table('textbook_notes')
    op.drop_table('textbook_pages')
    op.drop_table('textbooks')
