"""Alembic migration 0016: add the scrape-health alert state tables.

scrape_health_states holds each venue's last broken/not-broken state, so the alerts
POST /api/scrape sends at the end of a run fire once per transition. scrape_health_digests
holds one row per market day whose digest was claimed; its primary key is the atomic
claim that keeps the daily digest to one send however many runs overlap. Both are read
and written only by app.services.scrape_health_alerts.

Requires: A live PostgreSQL database reachable via DATABASE_URL.
"""

from alembic import op
import sqlalchemy as sa

revision = '0016'
down_revision = '0015'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'scrape_health_states',
        sa.Column('venue_slug', sa.String(100), primary_key=True),
        sa.Column('is_broken', sa.Boolean(), nullable=False),
        sa.Column('changed_at', sa.DateTime(), nullable=False),
    )
    op.create_table(
        'scrape_health_digests',
        sa.Column('digest_date', sa.Date(), primary_key=True),
        sa.Column('claimed_at', sa.DateTime(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table('scrape_health_digests')
    op.drop_table('scrape_health_states')
