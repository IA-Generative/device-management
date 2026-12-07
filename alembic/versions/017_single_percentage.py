"""Les campagnes qui visaient une cohorte en pourcentage passent en palier fixe

Revision ID: 017
Revises: 016
Create Date: 2026-12-06

Issue #188. Il ne reste qu'un pourcentage, le palier de campagne, tiré sur
l'adresse : le type de cohorte `percentage` n'est plus évalué, une telle cohorte
n'admet plus personne.

Chaque campagne ordinaire qui vise une cohorte `percentage`, quel que soit son
statut, perd sa cohorte et reçoit un palier fixe au pourcentage de la cohorte.
Ses paliers horaires sont abandonnés. À 100 % ou plus, elle n'a plus de palier.
Un pourcentage absent ou illisible (ni entier, ni texte d'un entier), comme une
config qui n'est pas un objet JSON, donne un palier fixe à 0 % : la cohorte
n'admettait personne. Un pourcentage négatif aussi. Une config enregistrée comme
une chaîne JSON qui contient l'objet est décodée, comme le faisait l'application.

Une campagne d'expérimentation n'est pas touchée : sans cohorte, elle épinglerait
sa version sur tout le parc. Elle reste sur sa cohorte et ne sert plus personne.

La cohorte `percentage` que plus rien ne vise est supprimée. Celle qu'une
expérimentation, une dérogation de flag ou une communication vise encore reste
en base, où l'administration l'affiche « retirée ».

Le palier fixe est écrit sous deux formes dans `rollout_config` : `fixed_percent`,
que lit cette version, et un palier de cent ans dans `stages`, que la version
précédente lit comme le même pourcentage. Ses pods lisent les campagnes migrées
pendant la montée de version, et après un retour arrière : sans ce palier, une
campagne à 10 % partirait chez eux à tout le parc.

Rejouée sur une base inchangée, elle ne change rien. Elle convertit ce qu'un pod
de la version précédente a écrit depuis, pendant la montée de version ou après
un retour arrière : sans cela, une telle campagne ne servirait personne.
db/schema.sql porte le même ordre et le rejoue à chaque démarrage hors chart.
Le premier passage laisse une ligne au journal d'audit
(`cohort.percentage_retired`, avec les quatre comptes), puis chaque passage qui
change quelque chose. Sur une base vide, la migration 001 joue db/schema.sql :
la ligne y est déjà écrite et cette migration ne change rien.

Aucun changement de schéma : la contrainte sur `cohorts.type` garde `percentage`,
pour les cohortes restées. Idempotente, rejouable sur une base qui a déjà reçu
db/schema.sql.

Retour arrière : rien. Les cohortes supprimées ne sont pas restaurées, et le
code d'avant lit les campagnes migrées au même pourcentage, tiré sur
l'identifiant d'installation.
"""

import logging
from collections.abc import Sequence

from alembic import op

revision: str = "017"
down_revision: str | None = "016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger("alembic.runtime.migration")

_RETIRE = """
    WITH todo AS (
      SELECT c.id AS campaign_id,
             LEAST(GREATEST(
               CASE
                 WHEN jsonb_typeof(cfg.config -> 'percentage') = 'number'
                      AND (cfg.config ->> 'percentage')::numeric = trunc((cfg.config ->> 'percentage')::numeric)
                   THEN (cfg.config ->> 'percentage')::numeric
                 WHEN jsonb_typeof(cfg.config -> 'percentage') = 'string'
                      AND btrim(cfg.config ->> 'percentage') ~ '^[+-]?[0-9]+$'
                   THEN btrim(cfg.config ->> 'percentage')::numeric
                 ELSE 0
               END, 0), 100)::int AS pct
        FROM campaigns c
        JOIN cohorts co ON co.id = c.target_cohort_id
        CROSS JOIN LATERAL (SELECT CASE
                 WHEN jsonb_typeof(co.config) = 'string' AND pg_input_is_valid(co.config #>> '{}', 'jsonb')
                   THEN (co.config #>> '{}')::jsonb
                 ELSE co.config
               END AS config) cfg
       WHERE co.type = 'percentage'
         AND COALESCE(c.is_experiment, false) = false
    ), moved AS (
      UPDATE campaigns c
         SET target_cohort_id = NULL,
             rollout_config = CASE WHEN t.pct >= 100 THEN NULL ELSE jsonb_build_object(
               'fixed_percent', t.pct,
               'stages', jsonb_build_array(jsonb_build_object(
                 'percent', t.pct, 'duration_hours', 876000, 'label', 'Palier fixe'))) END,
             updated_at = now()
        FROM todo t
       WHERE c.id = t.campaign_id
      RETURNING 1
    ), deleted AS (
      DELETE FROM cohorts co
       WHERE co.type = 'percentage'
         AND NOT EXISTS (SELECT 1 FROM campaigns c
                          WHERE c.target_cohort_id = co.id
                            AND c.id NOT IN (SELECT campaign_id FROM todo))
         AND NOT EXISTS (SELECT 1 FROM feature_flag_overrides o WHERE o.cohort_id = co.id)
         AND NOT EXISTS (SELECT 1 FROM communications m WHERE m.target_cohort_id = co.id)
      RETURNING 1
    )
    INSERT INTO admin_audit_log (actor_email, actor_sub, action, resource_type, payload)
    SELECT 'migration', 'alembic-017', 'cohort.percentage_retired', 'cohort',
           jsonb_build_object(
             'moved', (SELECT count(*) FROM moved),
             'deleted', (SELECT count(*) FROM deleted),
             'kept', (SELECT count(*) FROM cohorts WHERE type = 'percentage')
                     - (SELECT count(*) FROM deleted),
             'experiments', (SELECT count(*) FROM campaigns c
                               JOIN cohorts co ON co.id = c.target_cohort_id
                              WHERE co.type = 'percentage' AND COALESCE(c.is_experiment, false) = true))
     WHERE NOT EXISTS (SELECT 1 FROM admin_audit_log WHERE action = 'cohort.percentage_retired')
        OR EXISTS (SELECT 1 FROM moved) OR EXISTS (SELECT 1 FROM deleted)
    RETURNING (payload->>'moved')::int, (payload->>'deleted')::int,
              (payload->>'kept')::int, (payload->>'experiments')::int
"""


def upgrade() -> None:
    if op.get_context().as_sql:
        op.execute(_RETIRE)
        return
    counts = op.get_bind().exec_driver_sql(_RETIRE).first()
    if counts is None:
        logger.info("cohorts: percentage cohorts were already retired on this base, nothing changed")
    else:
        logger.info("cohorts: %s campaign(s) moved from a percentage cohort to a fixed stage, "
                    "%s percentage cohort(s) deleted, %s kept as retired, "
                    "%s experiment(s) left on a retired cohort", *counts)


def downgrade() -> None:
    pass
