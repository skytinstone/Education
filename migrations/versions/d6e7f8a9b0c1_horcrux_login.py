"""Horcrux 계정으로 로그인 — 간편 로그인 공급자·로그인 기록 방법에 'horcrux' 추가

Revision ID: d6e7f8a9b0c1
Revises: c5d6e7f8a9b0
Create Date: 2026-12-24 00:30:00.000000

"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'd6e7f8a9b0c1'
down_revision: Union[str, Sequence[str], None] = 'c5d6e7f8a9b0'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.drop_constraint('oauth_provider', 'oauth_accounts', type_='check')
    op.create_check_constraint('oauth_provider', 'oauth_accounts', "provider IN ('google', 'kakao', 'horcrux')")
    op.drop_constraint('login_event_method', 'login_events', type_='check')
    op.create_check_constraint('login_event_method', 'login_events', "method IN ('password', 'google', 'kakao', 'horcrux')")


def downgrade() -> None:
    # 되돌리면 Horcrux 연결과 그 로그인 기록은 남길 곳이 없어진다
    op.execute("DELETE FROM oauth_accounts WHERE provider = 'horcrux'")
    op.execute("DELETE FROM login_events WHERE method = 'horcrux'")
    op.drop_constraint('login_event_method', 'login_events', type_='check')
    op.create_check_constraint('login_event_method', 'login_events', "method IN ('password', 'google', 'kakao')")
    op.drop_constraint('oauth_provider', 'oauth_accounts', type_='check')
    op.create_check_constraint('oauth_provider', 'oauth_accounts', "provider IN ('google', 'kakao')")
