import sqlalchemy as sa
from alembic import op

from lib.database import GUID, Json, Timestamp

revision = '5fc9bdf10ec7'
down_revision = '4d2c9a7e1b53'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'job_schedules',
        sa.Column('id', GUID(), nullable=False),
        sa.Column('creator', sa.Text(), nullable=False),
        sa.Column('channel', sa.Text(), nullable=False),
        sa.Column('chat', sa.Text(), nullable=False),
        sa.Column('cron', sa.Text(), nullable=False),
        sa.Column('timezone', sa.Text(), nullable=False),
        sa.Column('next_run', Timestamp(), nullable=False),
        sa.Column('executor', sa.Text(), nullable=True),
        sa.Column('kind', sa.Text(), nullable=False),
        sa.Column('prompt', sa.Text(), nullable=False),
        sa.Column('origin_scope', Json(), nullable=True),
        sa.Column('timeout_s', sa.Integer(), nullable=False),
        sa.Column('max_attempts', sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint('id', name='pk_job_schedules'),
        schema='public',
    )
    op.create_index(
        'ix_job_schedules_origin',
        'job_schedules',
        ['channel', 'chat'],
        schema='public',
    )
    op.create_index(
        'ix_job_schedules_next_run',
        'job_schedules',
        ['next_run'],
        schema='public',
    )


def downgrade() -> None:
    op.drop_table('job_schedules', schema='public')
