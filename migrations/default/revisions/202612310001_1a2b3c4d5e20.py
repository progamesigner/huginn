"""Record when a push was first accepted."""

from alembic import op

revision = '1a2b3c4d5e20'
down_revision = '091a2b3c4d19'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute('ALTER TABLE public.message_push ADD COLUMN created_at timestamptz')
    # Even an empty UPDATE fires the statement trigger that blocks event store downgrades.
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM public.message_push) THEN
                UPDATE public.message_push SET created_at = updated_at;
            END IF;
        END $$
    """)
    op.execute(
        'ALTER TABLE public.message_push ALTER COLUMN created_at SET DEFAULT now(), '
        'ALTER COLUMN created_at SET NOT NULL',
    )


def downgrade() -> None:
    op.drop_column('message_push', 'created_at', schema='public')
