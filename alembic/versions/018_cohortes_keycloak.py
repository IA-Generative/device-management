"""Cohortes qui suivent des groupes Keycloak : origine des membres, exclus, état de lecture

Revision ID: 018
Revises: 017
Create Date: 2026-12-11

Issue #181. Les membres d'une cohorte `keycloak_group` sont lus dans Keycloak et
rangés dans `cohort_members`, où `/config` les lit comme ceux d'une cohorte
manuelle. `source` dit d'où vient une ligne : la lecture de Keycloak ne remplace
que les siennes, une adresse ajoutée à la main reste.

`cohort_exclusions` garde les adresses retirées à la main d'une cohorte
Keycloak : aucune lecture ne les ramène. `cohort_keycloak_sync` garde la date
de la dernière lecture réussie, la dernière erreur et les groupes que Keycloak
ne connaît plus ; sans ligne, la cohorte n'a jamais été lue.

Additive only, idempotente, rejouable sur une base qui a déjà reçu db/schema.sql
(qui porte les mêmes ordres). Le code d'avant ignore la colonne et les tables.
"""
from collections.abc import Sequence

from alembic import op

revision: str = "018"
down_revision: str | None = "017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_STATEMENTS = (
    """
ALTER TABLE cohort_members
    ADD COLUMN IF NOT EXISTS source VARCHAR(20) NOT NULL DEFAULT 'manual'
    CHECK (source IN ('manual','keycloak'))
""",
    """
CREATE TABLE IF NOT EXISTS cohort_exclusions (
    cohort_id INT NOT NULL REFERENCES cohorts(id) ON DELETE CASCADE,
    address VARCHAR(255) NOT NULL,
    source VARCHAR(20) NOT NULL DEFAULT 'keycloak' CHECK (source IN ('manual','keycloak')),
    excluded_at TIMESTAMPTZ DEFAULT now(),
    PRIMARY KEY (cohort_id, address)
)
""",
    """
CREATE TABLE IF NOT EXISTS cohort_keycloak_sync (
    cohort_id INT PRIMARY KEY REFERENCES cohorts(id) ON DELETE CASCADE,
    synced_at TIMESTAMPTZ,
    error TEXT,
    error_at TIMESTAMPTZ,
    missing_groups JSONB NOT NULL DEFAULT '[]'::jsonb
)
""",
)


def upgrade() -> None:
    for statement in _STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS cohort_keycloak_sync")
    op.execute("DROP TABLE IF EXISTS cohort_exclusions")
    op.execute("ALTER TABLE cohort_members DROP COLUMN IF EXISTS source")
