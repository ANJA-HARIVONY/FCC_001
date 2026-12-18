"""Cache court de la dernière erreur Bitrix sur incident

Revision ID: 18122026_bitrix_error
Revises: 12112026_mensaje_tipo
Create Date: 2026-12-18

"""
from alembic import op
import sqlalchemy as sa

revision = '18122026_bitrix_error'
down_revision = '12112026_mensaje_tipo'
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if 'incident' not in inspector.get_table_names():
        return

    columns = {col['name'] for col in inspector.get_columns('incident')}
    if 'bitrix_last_error' in columns:
        return

    op.add_column(
        'incident',
        sa.Column('bitrix_last_error', sa.String(length=255), nullable=True),
    )


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if 'incident' not in inspector.get_table_names():
        return
    columns = {col['name'] for col in inspector.get_columns('incident')}
    if 'bitrix_last_error' not in columns:
        return
    op.drop_column('incident', 'bitrix_last_error')
