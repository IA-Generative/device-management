"""Les membres de cohorte désignés par un UUID d'installation deviennent des adresses

Revision ID: 016
Revises: 015
Create Date: 2026-12-03

Issue #179. Une cohorte désigne des personnes, par leur adresse : un membre
`client_uuid` n'admet plus personne. Chaque membre de ce type dont on connaît
l'adresse est remplacé par elle ; les autres restent en base, affichés comme
ignorés, pour que l'administrateur les traite.

Adresse connue d'une installation, dans cet ordre : celle de sa paire relais en
cours (relay_clients, vérifiée à l'enrôlement), sinon celle de sa paire la plus
récente, sinon la dernière que `/config` a vue (plugin_installations). Si
l'adresse est déjà membre de la cohorte, à la casse près, seule la ligne UUID
est retirée.

Aucun changement de schéma. Idempotente, rejouable sur une base qui a déjà reçu
db/schema.sql (qui porte le même ordre et le rejoue à chaque démarrage : un
membre UUID resté sans adresse y est remplacé dès que son adresse est connue).

Retour arrière : rien. Les UUID remplacés ne sont pas restaurés, et le code
d'avant lit les adresses comme celui-ci.
"""
import logging
from collections.abc import Sequence

from alembic import op

revision: str = "016"
down_revision: str | None = "015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger("alembic.runtime.migration")

_REPLACE = """
    WITH known AS (
      SELECT * FROM (
        SELECT cm.cohort_id, cm.identifier_value AS installation,
               COALESCE(
                 (SELECT btrim(rc.email::text) FROM relay_clients rc
                   WHERE rc.client_uuid::text = lower(cm.identifier_value)
                     AND btrim(rc.email::text) <> ''
                   ORDER BY (rc.revoked_at IS NULL) DESC, rc.created_at DESC LIMIT 1),
                 (SELECT btrim(pi.email) FROM plugin_installations pi
                   WHERE pi.client_uuid = cm.identifier_value
                     AND btrim(COALESCE(pi.email, '')) <> ''
                   ORDER BY pi.last_seen_at DESC NULLS LAST LIMIT 1)
               ) AS address
          FROM cohort_members cm
         WHERE cm.identifier_type = 'client_uuid'
      ) candidates
      WHERE address IS NOT NULL AND length(address) <= 255
    ), added AS (
      INSERT INTO cohort_members (cohort_id, identifier_type, identifier_value)
      SELECT DISTINCT ON (k.cohort_id, lower(k.address)) k.cohort_id, 'email', k.address
        FROM known k
       WHERE NOT EXISTS (
               SELECT 1 FROM cohort_members m
                WHERE m.cohort_id = k.cohort_id AND m.identifier_type = 'email'
                  AND lower(m.identifier_value) = lower(k.address))
       ORDER BY k.cohort_id, lower(k.address), k.address
      ON CONFLICT DO NOTHING
    )
    DELETE FROM cohort_members cm USING known k
     WHERE cm.identifier_type = 'client_uuid'
       AND cm.cohort_id = k.cohort_id AND cm.identifier_value = k.installation
"""

_LEFT = "SELECT count(*) FROM cohort_members WHERE identifier_type = 'client_uuid'"


def upgrade() -> None:
    if op.get_context().as_sql:
        op.execute(_REPLACE)
        return
    bind = op.get_bind()
    replaced = bind.exec_driver_sql(_REPLACE).rowcount
    left = bind.exec_driver_sql(_LEFT).scalar()
    logger.info("cohort_members: %s UUID member(s) replaced by an address, %s left without a known address",
                replaced, left)


def downgrade() -> None:
    pass
