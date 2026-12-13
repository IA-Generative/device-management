"""Aiguillage : pages « extension absente » et accusés de l'extension

Revision ID: 017
Revises: 016
Create Date: 2026-12-13

Issue #272. Une ligne par page servie et par accusé reçu. Les échecs (page sans
accusé dans les 30 secondes) se calculent ici, seul endroit qui voit les deux
événements quand l'API tourne en plusieurs réplicas. Le repère `n` (8
hexadécimaux tirés au sort par lien) ne désigne ni un poste ni un agent. Purge à
30 jours par l'application.

Idempotente, rejouable sur une base qui a déjà reçu db/schema.sql (qui porte les
mêmes ordres). Retour arrière : la table est retirée ; une image plus ancienne
ne la lit pas.
"""
from collections.abc import Sequence

from alembic import op

revision: str = "017"
down_revision: str | None = "016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS aiguillage_evenements (
            id BIGSERIAL PRIMARY KEY,
            evenement VARCHAR(8) NOT NULL CHECK (evenement IN ('page', 'recu')),
            route VARCHAR(16) NOT NULL,
            n CHAR(8),
            etat VARCHAR(16),
            version VARCHAR(60),
            navigateur VARCHAR(40),
            cree_le TIMESTAMPTZ NOT NULL DEFAULT now()
        );
        CREATE INDEX IF NOT EXISTS aiguillage_evenements_n_idx ON aiguillage_evenements (n, evenement);
        CREATE INDEX IF NOT EXISTS aiguillage_evenements_cree_le_idx ON aiguillage_evenements (cree_le);
    """)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS aiguillage_evenements")
