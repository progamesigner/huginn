"""Store the optional HTTP group agent roster."""

import sqlalchemy as sa
from alembic import op

revision = 'e7f8091a2b17'
down_revision = 'd6e7f8091a16'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        'conversation',
        sa.Column('group_agents', sa.ARRAY(sa.Text()), nullable=True),
    )


def downgrade() -> None:
    op.drop_column('conversation', 'group_agents')
