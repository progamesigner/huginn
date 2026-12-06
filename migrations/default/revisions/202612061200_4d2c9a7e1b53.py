import sqlalchemy as sa
from alembic import op

from lib.database import Json

SCHEMA = 'public'

revision = '4d2c9a7e1b53'
down_revision = '8e3b1f5c7a20'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        'jobs',
        sa.Column('origin_scope', Json(), nullable=True),
        schema=SCHEMA,
    )


def downgrade() -> None:
    op.drop_column('jobs', 'origin_scope', schema=SCHEMA)
