"""firma PNG del usuario (operateur.firma_url)

Revision ID: 21122026_operateur_firma
Revises: 18122026_bitrix_error
Create Date: 2026-12-21

"""
from alembic import op
import sqlalchemy as sa

revision = '21122026_operateur_firma'
down_revision = '18122026_bitrix_error'
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if 'operateur' not in inspector.get_table_names():
        return

    columns = {col['name'] for col in inspector.get_columns('operateur')}
    if 'firma_url' in columns:
        return

    op.add_column(
        'operateur',
        sa.Column('firma_url', sa.String(length=255), nullable=True),
    )


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if 'operateur' not in inspector.get_table_names():
        return
    columns = {col['name'] for col in inspector.get_columns('operateur')}
    if 'firma_url' not in columns:
        return
    op.drop_column('operateur', 'firma_url')
