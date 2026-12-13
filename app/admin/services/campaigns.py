"""Campaign service — CRUD and lifecycle operations."""

from __future__ import annotations

import json

from ...services import cohort_rules, host_bounds, update_rules
from ...services.versions import unorderable_version_message


def list_campaigns(cur, *, status: str = None, limit: int = 50,
                   offset: int = 0) -> list[dict]:
    conditions = []
    params = []
    if status:
        conditions.append("c.status = %s")
        params.append(status)

    where = "WHERE " + " AND ".join(conditions) if conditions else ""
    params.extend([limit, offset])

    cur.execute(f"""
        SELECT c.id, c.name, c.description, c.type, c.status, c.urgency,
               c.created_at, c.updated_at, c.deadline_at, c.created_by,
               -- Sans ces deux champs, la liste montre deux campagnes « actives »
               -- sur le même plugin sans dire laquelle l'emporte : la précédence
               -- (bras ciblé > général, puis priority) resterait illisible.
               COALESCE(c.is_experiment, false) AS is_experiment, c.priority,
               co.name AS cohort_name,
               a.version AS artifact_version, a.device_type,
               a.min_host_version, a.max_host_version,
               ra.version AS rollback_version
        FROM campaigns c
        LEFT JOIN cohorts co ON co.id = c.target_cohort_id
        LEFT JOIN artifacts a ON a.id = c.artifact_id
        LEFT JOIN artifacts ra ON ra.id = c.rollback_artifact_id
        {where}
        ORDER BY c.updated_at DESC
        LIMIT %s OFFSET %s
    """, params)
    cols = [d[0] for d in cur.description]
    items = [dict(zip(cols, row, strict=False)) for row in cur.fetchall()]
    for item in items:
        item["host_label"] = host_bounds.label(item.get("min_host_version"), item.get("max_host_version"),
                                               host_bounds.host_name(item.get("device_type")))
    return items


def get_campaign(cur, campaign_id: int) -> dict | None:
    cur.execute("""
        SELECT c.*, co.name AS cohort_name, co.type AS cohort_type,
               a.version AS artifact_version, a.device_type, a.checksum,
               a.min_host_version, a.max_host_version,
               ra.version AS rollback_version
        FROM campaigns c
        LEFT JOIN cohorts co ON co.id = c.target_cohort_id
        LEFT JOIN artifacts a ON a.id = c.artifact_id
        LEFT JOIN artifacts ra ON ra.id = c.rollback_artifact_id
        WHERE c.id = %s
    """, (campaign_id,))
    row = cur.fetchone()
    if not row:
        return None
    cols = [d[0] for d in cur.description]
    campaign = dict(zip(cols, row, strict=False))
    campaign["host_label"] = host_bounds.label(campaign.get("min_host_version"),
                                               campaign.get("max_host_version"),
                                               host_bounds.host_name(campaign.get("device_type")))
    return campaign


def get_campaign_stats(cur, campaign_id: int) -> dict:
    """Get campaign progress statistics."""
    cur.execute("""
        SELECT
            COUNT(*) AS total,
            COUNT(*) FILTER (WHERE status = 'updated') AS updated,
            COUNT(*) FILTER (WHERE status = 'notified') AS notified,
            COUNT(*) FILTER (WHERE status = 'pending') AS pending,
            COUNT(*) FILTER (WHERE status = 'failed') AS failed,
            COUNT(*) FILTER (WHERE status = 'rolled_back') AS rolled_back
        FROM campaign_device_status
        WHERE campaign_id = %s
    """, (campaign_id,))
    row = cur.fetchone()
    total = row[0] or 0
    updated = row[1] or 0
    failed = row[4] or 0
    return {
        "total": total,
        "updated": updated,
        "notified": row[2] or 0,
        "pending": row[3] or 0,
        "failed": failed,
        "rolled_back": row[5] or 0,
        "progress_pct": round(updated / total * 100, 1) if total else 0,
        "error_pct": round(failed / total * 100, 1) if total else 0,
    }


def get_campaign_events(cur, campaign_id: int, limit: int = 20) -> list[dict]:
    """Get recent campaign device events."""
    cur.execute("""
        SELECT client_uuid, email, status, version_before, version_after,
               error_message, updated_at
        FROM campaign_device_status
        WHERE campaign_id = %s
        ORDER BY updated_at DESC
        LIMIT %s
    """, (campaign_id, limit))
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row, strict=False)) for row in cur.fetchall()]


def autocomplete_superseded(cur, *, plugin_id, is_experiment: bool,
                            target_cohort_id, exclude_id: int = None,
                            campaign_type: str = "plugin_update",
                            artifact_id: int = None) -> None:
    """Auto-complète UNIQUEMENT la campagne que la nouvelle remplace, pour permettre
    la coexistence des branches d'expérimentation.

    **Implémentation unique de cette règle** : tous les chemins qui activent une
    campagne l'appellent (création admin, création API, deploy plugin, transitions
    manuelles activate/resume). Ne pas réécrire l'UPDATE ailleurs — la précédence
    des campagnes doit rester modifiable en un seul endroit.

    Portée, par classe (COALESCE(is_experiment,false)) et même plugin :
      - release GÉNÉRALE (is_experiment=false) → supersede TOUTES les campagnes
        non-expé actives du plugin (rollout + canaries), quelle que soit la cohorte,
        + nettoyage legacy (plugin_id IS NULL). Conserve la sémantique historique
        « une nouvelle release remplace les précédentes » et ne touche JAMAIS une expé.
      - EXPÉRIENCE (is_experiment=true) → ne complète que l'expé active
        même-plugin/même-cohorte (re-déploiement d'un bras) ; les autres bras,
        le rollout général et les expés d'autres cohortes sont intacts.

    Bornes de version d'hôte : `artifact_id` est l'artefact de la nouvelle campagne.
    Une campagne dont l'artefact sert une plage d'hôte DISJOINTE de la sienne
    (le paquet Thunderbird 31 face au paquet Thunderbird 60) n'est pas remplacée :
    les deux coexistent et /config sert à chaque poste celle de son hôte. Un
    artefact sans bornes recouvre tout (comportement historique).
    """
    cur.execute("""
        SELECT c.id, a.min_host_version, a.max_host_version
        FROM campaigns c LEFT JOIN artifacts a ON a.id = c.artifact_id
        WHERE c.status IN ('active','paused') AND c.type = %(type)s
          AND COALESCE(c.is_experiment, false) = %(is_exp)s
          AND (%(is_exp)s = false OR c.target_cohort_id IS NOT DISTINCT FROM %(cohort)s)
          AND (c.plugin_id = %(pid)s OR (%(is_exp)s = false AND c.plugin_id IS NULL))
          AND (%(exclude)s::int IS NULL OR c.id <> %(exclude)s)
    """, {"type": campaign_type, "is_exp": is_experiment, "cohort": target_cohort_id,
          "pid": plugin_id, "exclude": exclude_id})
    candidates = cur.fetchall()
    if not candidates:
        return
    new_min = new_max = None
    if artifact_id is not None:
        cur.execute("SELECT min_host_version, max_host_version FROM artifacts WHERE id = %s",
                    (artifact_id,))
        row = cur.fetchone()
        if row:
            new_min, new_max = row
    superseded = [cid for cid, old_min, old_max in candidates
                  if host_bounds.overlap(new_min, new_max, old_min, old_max)]
    if superseded:
        cur.execute("""
            UPDATE campaigns SET status = 'completed', updated_at = NOW()
            WHERE id = ANY(%s)
        """, (superseded,))


def create_campaign(cur, *, name: str, description: str = "", type: str = "plugin_update",
                    artifact_id: int = None, rollback_artifact_id: int = None,
                    target_cohort_id: int = None, urgency: str = "normal",
                    deadline_at: str = None, status: str = "draft",
                    rollout_config: dict = None,
                    created_by: str = None,
                    plugin_id: int = None,
                    is_experiment: bool = False, priority: int = 0) -> int:
    # Auto-complete only the campaign this one supersedes (scoped), so experiment
    # arms and the general rollout can coexist. See autocomplete_superseded.
    if status == "active":
        autocomplete_superseded(cur, plugin_id=plugin_id, is_experiment=is_experiment,
                                target_cohort_id=target_cohort_id, artifact_id=artifact_id)
    cur.execute("""
        INSERT INTO campaigns (name, description, type, artifact_id,
                              rollback_artifact_id, target_cohort_id,
                              urgency, deadline_at, status, rollout_config, created_by,
                              plugin_id, is_experiment, priority)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING id
    """, (name, description, type, artifact_id, rollback_artifact_id,
          target_cohort_id, urgency, deadline_at or None, status,
          json.dumps(rollout_config) if rollout_config else None,
          created_by, plugin_id, is_experiment, priority))
    return cur.fetchone()[0]


FINISHED = ("completed", "rolled_back")


class FinishedStatusError(ValueError):
    """Transition refusée : une campagne terminée ou annulée ne revient pas en vie."""


def update_campaign_status(cur, campaign_id: int, new_status: str) -> bool:
    """Update campaign status. Returns True if updated.

    Une campagne terminée ou annulée ne passe plus qu'à l'autre statut terminé
    (FinishedStatusError) : réactivée, elle auto-compléterait celles qui l'ont
    remplacée.

    À l'activation, applique l'auto-complétion scopée (les transitions manuelles
    activate/resume ne passent pas par create_campaign) : sinon activer un rollout
    général via draft→active laisserait 2 gagnants généraux non déterministes.
    """
    cur.execute("SELECT status FROM campaigns WHERE id = %s FOR UPDATE", (campaign_id,))
    current = cur.fetchone()
    if current and current[0] in FINISHED and new_status not in FINISHED:
        raise FinishedStatusError("Cette campagne est terminée : elle ne peut plus être réactivée ni mise en "
                                  "pause. Créez une nouvelle campagne.")
    if new_status == "active":
        cur.execute("""
            SELECT plugin_id, COALESCE(is_experiment, false), target_cohort_id, artifact_id
            FROM campaigns WHERE id = %s AND type = 'plugin_update'
        """, (campaign_id,))
        row = cur.fetchone()
        if row:
            autocomplete_superseded(cur, plugin_id=row[0], is_experiment=row[1],
                                    target_cohort_id=row[2], exclude_id=campaign_id,
                                    artifact_id=row[3])
    cur.execute("""
        UPDATE campaigns SET status = %s, updated_at = NOW()
        WHERE id = %s
        RETURNING id
    """, (new_status, campaign_id))
    return cur.fetchone() is not None


class StageError(ValueError):
    """Élargissement refusé : la campagne n'a pas de palier fixe à élargir, ou la valeur ne l'élargit pas."""


def stage_to_widen(campaign: dict) -> int | None:
    """Palier fixe que la page d'une campagne propose d'élargir, ou None."""
    if campaign.get("status") in FINISHED or campaign.get("is_experiment"):
        return None
    current = update_rules.fixed_stage_percent(_as_dict(campaign.get("rollout_config")))
    return current if current is not None and current < 100 else None


def widen_fixed_stage(cur, campaign_id: int, percent) -> tuple[int, int, int | None] | None:
    """Élargit le palier fixe d'une campagne : (ancien, nouveau, plugin), None si elle n'existe pas.

    Le tirage porte sur l'adresse (update_rules.rollout_admits) : les postes
    déjà servis le restent. À 100 % le palier est retiré, et les postes sans
    adresse sont servis aussi. StageError pour une campagne terminée, une
    expérimentation, une campagne sans palier fixe, ou une valeur qui n'est pas
    un entier entre l'actuelle (exclue) et 100.
    """
    cur.execute("""
        SELECT status, COALESCE(is_experiment, false), rollout_config, plugin_id
        FROM campaigns WHERE id = %s FOR UPDATE
    """, (campaign_id,))
    row = cur.fetchone()
    if row is None:
        return None
    status, is_experiment, rollout_config, plugin_id = row
    if status in FINISHED:
        raise StageError("Cette campagne est terminée : son palier ne s'élargit plus.")
    if is_experiment:
        raise StageError("Une campagne d'expérimentation vise une cohorte, sans palier à élargir.")
    current = update_rules.fixed_stage_percent(_as_dict(rollout_config))
    if current is None:
        raise StageError("Cette campagne n'a pas de palier fixe : ses paliers horaires s'élargissent seuls.")
    refusal = f"Palier : indiquez un nombre entier entre {current + 1} et 100."
    try:
        new = int(str(percent).strip())
    except ValueError as e:
        raise StageError(refusal) from e
    if not current < new <= 100:
        raise StageError(refusal)
    config = update_rules.fixed_stage_config(new)
    cur.execute("UPDATE campaigns SET rollout_config = %s, updated_at = NOW() WHERE id = %s",
                (None if config is None else json.dumps(config), campaign_id))
    return current, new, plugin_id


# ── Qui cette campagne sert-elle ? (issue #132) ──────────────────────────────

_REASON_LABELS = {
    update_rules.UP_TO_DATE: "déjà sur la version cible",
    update_rules.AHEAD: "sur une version postérieure à la cible (pas de rollback configuré)",
    update_rules.NO_VERSION: "version installée inconnue",
    update_rules.NO_TARGET: "campagne sans version cible",
    "outside_cohort": "hors de la cohorte visée",
    "rollout_waiting": "pas encore dans le palier en cours",
}


def _as_dict(value) -> dict:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}


def _matcher(admits, manual_members=frozenset()):
    """Fonction (client_uuid, email) -> bool à partir d'une règle de cohort_rules.membership."""
    def in_cohort(client_uuid, email):
        return admits(address=email or "", client_uuid=client_uuid or "",
                      manual_member=cohort_rules.normalize_address(email) in manual_members)
    return in_cohort


def _cohort_matcher(cur, cohort_id, cohort_type, cohort_config):
    """(fonction (client_uuid, email) -> bool, note) pour la cohorte visée.

    La règle est celle de `/config` (app.services.cohort_rules). La note dit
    pourquoi une cohorte ne contient personne quand sa config en est la cause.
    """
    if cohort_id is None:
        return (lambda _u, _e: True), None
    admits, reason = cohort_rules.membership(cohort_type, cohort_config)
    manual_members = frozenset()
    note = None
    if cohort_type in cohort_rules.MEMBER_LIST_TYPES:
        manual_members = cohort_rules.manual_member_addresses(cur, cohort_id)
    if cohort_type == cohort_rules.RETIRED_TYPE:
        note = "La cohorte en pourcentage visée est retirée : elle ne contient plus personne."
    elif cohort_type == "email_pattern":
        if reason:
            note = "Le motif d'adresse de la cohorte visée est vide ou invalide."
    elif cohort_type == "keycloak_group":
        if reason:
            note = "La cohorte Keycloak visée n'a pas de groupe : elle ne contient personne."
        elif not _keycloak_groups_read(cur, cohort_id):
            note = ("Les groupes Keycloak de la cohorte visée n'ont pas encore été lus : "
                    "seules les adresses ajoutées à la main comptent.")
    return _matcher(admits, manual_members), note


def _keycloak_groups_read(cur, cohort_id) -> bool:
    cur.execute("SELECT 1 FROM cohort_keycloak_sync WHERE cohort_id = %s AND synced_at IS NOT NULL",
                (cohort_id,))
    return cur.fetchone() is not None


def _plugin_devices(cur, plugin_id, device_type=None) -> list:
    """(client_uuid, email, installed_version) des installations actives du plugin."""
    if plugin_id is not None:
        cur.execute("""
            SELECT client_uuid, email, installed_version FROM plugin_installations
            WHERE plugin_id = %s AND status = 'active'
        """, (plugin_id,))
    else:
        # Campagne legacy sans plugin : /config la rattache par le type d'artefact.
        cur.execute("""
            SELECT pi.client_uuid, pi.email, pi.installed_version
            FROM plugin_installations pi JOIN plugins p ON p.id = pi.plugin_id
            WHERE p.device_type = %s AND pi.status = 'active'
        """, (device_type,))
    return cur.fetchall()


def _reach(devices, *, target_version: str, is_experiment: bool, has_rollback: bool,
           in_cohort, percent: int, cohort_label, notes: list) -> dict:
    """Cœur du compte des postes éligibles : cohorte, version, palier — les règles de /config."""
    reasons: dict[str, int] = {}
    eligible = rollbacks = 0
    for client_uuid, email, installed_version in devices:
        if not in_cohort(client_uuid, email):
            reason = "outside_cohort"
        else:
            action, reason = update_rules.decide_update(
                plugin_version=installed_version or "", target_version=target_version,
                is_experiment=is_experiment, has_rollback=has_rollback)
            if action is not None:
                if update_rules.rollout_admits(email, percent):
                    eligible += 1
                    rollbacks += action == update_rules.ROLLBACK
                    continue
                reason = "rollout_waiting"
        reasons[reason] = reasons.get(reason, 0) + 1

    notes = list(notes)
    if target_version and not is_experiment and unorderable_version_message(target_version):
        notes.append(f"Forme de version non reconnue (« {target_version} ») : une campagne ordinaire "
                     "ne la sert à aucun poste. Seule une campagne d'expérimentation le peut.")

    zero_reason = None
    if eligible == 0:
        if not target_version:
            zero_reason = "La campagne n'a pas d'artefact : elle ne peut rien servir."
        elif not devices:
            zero_reason = "Aucune installation active connue pour ce plugin."
        elif reasons.get("outside_cohort") == len(devices):
            zero_reason = (f"La cohorte « {cohort_label} » ne contient aucun poste de ce plugin."
                           if cohort_label else "La cible ne contient aucun poste de ce plugin.")
        else:
            zero_reason = (f"Aucun poste ne recevrait la version {target_version} : "
                           + " ; ".join(f"{n} {_REASON_LABELS.get(r, r)}"
                                        for r, n in sorted(reasons.items(), key=lambda kv: -kv[1])))
    return {
        "target_version": target_version,
        "is_experiment": is_experiment,
        "installed": len(devices),
        "eligible": eligible,
        "rollbacks": rollbacks,
        "reasons": reasons,
        "reason_labels": {r: _REASON_LABELS.get(r, r) for r in reasons},
        "rollout_percent": percent,
        "cohort": cohort_label,
        "zero_reason": zero_reason,
        "notes": notes,
    }


_LIMITS_NOTE = ("Compte indicatif : il ne tient pas compte de la précédence entre campagnes actives "
                "(un bras ciblé l'emporte sur le rollout général).")


def campaign_reach(cur, campaign_id: int) -> dict | None:
    """Postes à qui la campagne servirait une directive AUJOURD'HUI, et pourquoi pas les autres.

    Parcourt les installations actives du plugin (plugin_installations : UUID,
    adresse et version vues au dernier appel /config) et applique les règles de
    /config (app.services.update_rules) : cohorte, version, palier.

    Limites, rappelées dans `notes` : la version de l'hôte n'est pas mémorisée,
    les bornes min/max d'hôte ne sont donc pas évaluées ; la précédence entre
    campagnes actives (un bras ciblé l'emporte sur le rollout général) non plus.
    None si la campagne n'existe pas.
    """
    cur.execute("""
        SELECT c.status, c.plugin_id, c.target_cohort_id, COALESCE(c.is_experiment, false),
               c.rollout_config, c.created_at,
               a.version, a.device_type, a.min_host_version, a.max_host_version,
               ra.version, co.name, co.type, co.config
        FROM campaigns c
        LEFT JOIN artifacts a  ON a.id  = c.artifact_id
        LEFT JOIN artifacts ra ON ra.id = c.rollback_artifact_id
        LEFT JOIN cohorts co   ON co.id = c.target_cohort_id
        WHERE c.id = %s
    """, (campaign_id,))
    row = cur.fetchone()
    if not row:
        return None
    (status, plugin_id, cohort_id, is_experiment, rollout_config, created_at,
     target_version, device_type, min_host, max_host,
     rollback_version, cohort_name, cohort_type, cohort_config) = row

    devices = _plugin_devices(cur, plugin_id, device_type)
    in_cohort, cohort_note = _cohort_matcher(cur, cohort_id, cohort_type, cohort_config)
    notes = []
    if status != "active":
        notes.append(f"Campagne « {status} » : rien n'est servi tant qu'elle n'est pas active.")
    if cohort_note:
        notes.append(cohort_note)
    if min_host or max_host:
        notes.append(f"Bornes de version d'hôte (min {min_host or '-'}, max {max_host or '-'}) non "
                     "évaluées : la version de l'hôte n'est pas mémorisée par poste.")
    reach = _reach(
        devices, target_version=str(target_version or ""), is_experiment=bool(is_experiment),
        has_rollback=bool(rollback_version), in_cohort=in_cohort,
        percent=update_rules.campaign_rollout_percent(_as_dict(rollout_config) or None, created_at),
        cohort_label=(cohort_name or cohort_id) if cohort_id is not None else None, notes=notes)
    reach["status"] = status
    reach["fixed_stage"] = update_rules.fixed_stage_percent(_as_dict(rollout_config)) is not None
    return reach


def preview_deployment(cur, *, plugin_id: int, version: str, target: tuple,
                       is_experiment: bool = False, first_stage_percent: int = 100) -> dict:
    """Ce qui se passerait si l'on déployait `version` maintenant — sans rien créer.

    `target` vient de cohorts.validate_deploy_target. Même compte que
    campaign_reach, avant la création : « proposée à N postes », ou « à aucun
    poste, parce que… » (issue #132). `summary` est la phrase à afficher,
    `supersedes` les versions des campagnes ordinaires actives que ce
    déploiement clôturerait.
    """
    from . import cohorts as cohorts_svc

    label = None
    notes = []
    if target[0] == "all":
        def in_cohort(_u, _e):
            return True
    elif target[0] == "cohort":
        cohort = cohorts_svc.get_cohort(cur, target[1]) or {}
        label = cohort.get("name") or target[1]
        in_cohort, cohort_note = _cohort_matcher(cur, target[1], cohort.get("type"), cohort.get("config"))
        if cohort_note:
            notes.append(cohort_note)
    elif target[0] == "percent":
        # Pas une cohorte : un palier fixe de la campagne.
        first_stage_percent = target[1]

        def in_cohort(_u, _e):
            return True
    else:
        wanted = frozenset(cohort_rules.normalize_address(e) for e in target[1])
        label = f"{len(wanted)} adresse(s)"
        in_cohort = _matcher(cohort_rules.membership("manual", None)[0], wanted)

    reach = _reach(
        _plugin_devices(cur, plugin_id), target_version=str(version or "").strip(),
        is_experiment=is_experiment, has_rollback=False, in_cohort=in_cohort,
        percent=first_stage_percent, cohort_label=label, notes=notes)

    supersedes = []
    if not is_experiment:
        cur.execute("""
            SELECT COALESCE(pv.version, a.version) FROM campaigns c
            LEFT JOIN plugin_versions pv ON pv.id = c.version_id
            LEFT JOIN artifacts a ON a.id = c.artifact_id
            WHERE c.status IN ('active', 'paused') AND c.type = 'plugin_update'
              AND COALESCE(c.is_experiment, false) = false AND c.plugin_id = %s
            ORDER BY c.created_at DESC
        """, (plugin_id,))
        supersedes = [r[0] for r in cur.fetchall() if r[0]]
    reach["supersedes"] = supersedes

    if reach["eligible"]:
        summary = (f"Proposée aujourd'hui à {reach['eligible']} poste(s) sur "
                   f"{reach['installed']} installation(s) active(s).")
        if first_stage_percent < 100:
            if target[0] == "percent":
                summary += f" Palier fixe : {first_stage_percent} %."
            else:
                summary += f" Premier palier : {first_stage_percent} %, élargi ensuite."
    else:
        summary = "Proposée à aucun poste. " + (reach["zero_reason"] or "")
    reach["summary"] = summary.strip()
    reach["notes"].append(_LIMITS_NOTE)
    return reach


def plugin_id_for_artifact(cur, artifact_id) -> int | None:
    """Plugin d'un artefact : son propriétaire (issue #62), sinon celui de la
    version qui le porte, sinon l'unique plugin actif de son type. None si l'on ne
    peut pas trancher."""
    if not artifact_id:
        return None
    cur.execute("SELECT plugin_id FROM artifacts WHERE id = %s", (artifact_id,))
    owner = cur.fetchone()
    if owner and owner[0] is not None:
        return owner[0]
    cur.execute("""
        SELECT DISTINCT pv.plugin_id FROM plugin_versions pv
        WHERE pv.artifact_id = %(a)s
        UNION
        SELECT DISTINCT pv.plugin_id FROM plugin_version_artifacts pva
        JOIN plugin_versions pv ON pv.id = pva.plugin_version_id
        WHERE pva.artifact_id = %(a)s
    """, {"a": artifact_id})
    ids = [r[0] for r in cur.fetchall()]
    if len(ids) == 1:
        return ids[0]
    if ids:
        return None
    cur.execute("""
        SELECT p.id FROM plugins p JOIN artifacts a ON a.device_type = p.device_type
        WHERE a.id = %s AND p.status = 'active'
    """, (artifact_id,))
    ids = [r[0] for r in cur.fetchall()]
    return ids[0] if len(ids) == 1 else None


# ── La version générale est-elle portée par une campagne ? (issue #132) ──────

def version_binaries(cur, version_id: int, main_artifact_id) -> list[tuple]:
    """(artifact_id, min_host, max_host) des binaires que porte une version.

    Le binaire principal (plugin_versions.artifact_id), plus les binaires bornés
    par version d'hôte liés à la version (plugin_version_artifacts) : le paquet
    Thunderbird 31 et le paquet Thunderbird 60 d'un même numéro. Si leurs plages
    se recouvrent, /config ne saurait pas lequel servir : seul le principal compte.
    """
    if main_artifact_id is None:
        return []
    cur.execute("""
        SELECT a.id, a.min_host_version, a.max_host_version
        FROM artifacts a
        WHERE a.id = %(main)s
           OR a.id IN (SELECT artifact_id FROM plugin_version_artifacts
                       WHERE plugin_version_id = %(vid)s)
        ORDER BY a.id
    """, {"main": main_artifact_id, "vid": version_id})
    rows = cur.fetchall()
    main = [r for r in rows if r[0] == main_artifact_id]
    bounded = [r for r in rows if r[0] != main_artifact_id and (r[1] or r[2])]
    chosen = main + bounded
    for i, first in enumerate(chosen):
        for second in chosen[i + 1:]:
            if host_bounds.overlap(first[1], first[2], second[1], second[2]):
                return main
    return chosen


def general_version_coverage(cur, plugin_id: int) -> dict | None:
    """État de diffusion par /config de la version générale d'un plugin.

    La version générale n'alimente que les canaux natifs. Les plugins qui ne
    lisent que /config (Thunderbird, …) ne reçoivent une version que par une
    campagne `plugin_update` active. Renvoie None sans version générale, sinon
    {version_id, version, coverage, can_create} avec coverage ∈
      - "full"    : une campagne active non ciblée porte cette version ;
      - "partial" : seulement des campagnes ciblées (cohorte) ou tenues à un
                    palier fixe en dessous de 100 % ;
      - "none"    : aucune campagne active ne la porte.
    Version à plusieurs binaires bornés par version d'hôte (version_binaries) :
    "full" seulement si chacun a sa campagne active non ciblée.
    """
    cur.execute("""
        SELECT pv.id, pv.version, pv.artifact_id, p.device_type
        FROM plugins p JOIN plugin_versions pv ON pv.id = p.general_version_id
        WHERE p.id = %s
    """, (plugin_id,))
    row = cur.fetchone()
    if not row:
        return None
    version_id, version, artifact_id, device_type = row
    cur.execute("""
        SELECT c.target_cohort_id, c.artifact_id, c.rollout_config
        FROM campaigns c LEFT JOIN artifacts a ON a.id = c.artifact_id
        WHERE c.status = 'active' AND c.type = 'plugin_update'
          AND (c.plugin_id = %(pid)s
               OR (c.plugin_id IS NULL AND a.device_type = %(dt)s
                   AND (a.plugin_id IS NULL OR a.plugin_id = %(pid)s)))
          AND (c.version_id = %(vid)s OR a.version = %(version)s)
    """, {"pid": plugin_id, "dt": device_type, "vid": version_id, "version": version})
    rows = cur.fetchall()
    whole_fleet = [r[1] for r in rows
                   if r[0] is None and update_rules.fixed_stage_percent(_as_dict(r[2])) in (None, 100)]
    binaries = version_binaries(cur, version_id, artifact_id)
    if len(binaries) > 1:
        full = all(b[0] in whole_fleet for b in binaries)
    else:
        full = bool(whole_fleet)
    if full:
        coverage = "full"
    elif rows:
        coverage = "partial"
    else:
        coverage = "none"
    return {"version_id": version_id, "version": version, "coverage": coverage,
            "can_create": artifact_id is not None}


class DefaultCampaignError(ValueError):
    """La campagne par défaut ne peut pas être créée pour cette version."""


def create_default_campaign(cur, *, plugin_id: int, version_id: int,
                            created_by: str = None) -> int:
    """Campagne par défaut d'une version : active, tout le parc, sans palier.

    C'est la campagne que « Publier et déployer » aurait créée avec la cible
    « Tous les utilisateurs » et la stratégie « Patch all ». Comme toute release
    générale, elle clôt la campagne ordinaire active précédente du plugin
    (autocomplete_superseded) et laisse les expérimentations en place.

    Version à plusieurs binaires bornés par version d'hôte (version_binaries) :
    une campagne par binaire, qui coexistent. Renvoie celle du binaire principal.
    """
    cur.execute("""
        SELECT pv.version, pv.status, pv.artifact_id, p.name
        FROM plugin_versions pv JOIN plugins p ON p.id = pv.plugin_id
        WHERE pv.id = %s AND pv.plugin_id = %s
    """, (version_id, plugin_id))
    row = cur.fetchone()
    if not row:
        raise DefaultCampaignError("Version introuvable pour ce plugin.")
    version, status, artifact_id, plugin_name = row
    if status not in ("published", "deprecated"):
        raise DefaultCampaignError(f"Une version « {status} » ne peut pas être déployée à tout le parc.")
    if artifact_id is None:
        raise DefaultCampaignError("Cette version n'a pas de binaire hébergé : une campagne ne peut pas la servir.")
    unreadable = unorderable_version_message(version)
    if unreadable:
        raise DefaultCampaignError(unreadable)
    binaries = version_binaries(cur, version_id, artifact_id)
    main_campaign = None
    for binary_id, min_host, max_host in binaries:
        bounds = host_bounds.label(min_host, max_host) if len(binaries) > 1 else ""
        campaign_id = create_campaign(
            cur, name=f"MaJ {plugin_name} {version} [tout le parc{', ' + bounds if bounds else ''}]",
            type="plugin_update", artifact_id=binary_id, target_cohort_id=None, status="active",
            created_by=created_by, plugin_id=plugin_id)
        cur.execute("UPDATE campaigns SET version_id = %s WHERE id = %s", (version_id, campaign_id))
        if binary_id == artifact_id:
            main_campaign = campaign_id
    return main_campaign


def list_campaigns_api(cur, *, plugin_slug: str = None, status: str = None,
                       limit: int = 100) -> list[dict]:
    """Campagnes pour GET /api/campaigns : de quoi diagnostiquer sans la base."""
    conditions, params = [], []
    if plugin_slug:
        conditions.append("p.slug = %s")
        params.append(plugin_slug)
    if status:
        conditions.append("c.status = %s")
        params.append(status)
    where = "WHERE " + " AND ".join(conditions) if conditions else ""
    params.append(max(1, min(int(limit), 500)))
    cur.execute(f"""
        SELECT c.id, c.name, c.type, c.status, c.environment,
               c.plugin_id, p.slug AS plugin_slug,
               COALESCE(pv.version, a.version) AS version,
               a.device_type, a.checksum,
               COALESCE(c.is_experiment, false) AS is_experiment, c.priority,
               c.target_cohort_id, co.name AS target_cohort_name, co.type AS target_cohort_type,
               c.rollout_config, c.urgency,
               ra.version AS rollback_version,
               c.created_at, c.updated_at, c.deadline_at, c.created_by
        FROM campaigns c
        LEFT JOIN plugins p ON p.id = c.plugin_id
        LEFT JOIN plugin_versions pv ON pv.id = c.version_id
        LEFT JOIN artifacts a ON a.id = c.artifact_id
        LEFT JOIN artifacts ra ON ra.id = c.rollback_artifact_id
        LEFT JOIN cohorts co ON co.id = c.target_cohort_id
        {where}
        ORDER BY c.created_at DESC, c.id DESC
        LIMIT %s
    """, params)
    cols = [d[0] for d in cur.description]
    out = []
    for row in cur.fetchall():
        item = dict(zip(cols, row, strict=False))
        for key in ("created_at", "updated_at", "deadline_at"):
            if item[key] is not None and hasattr(item[key], "isoformat"):
                item[key] = item[key].isoformat()
        item["rollout_config"] = _as_dict(item["rollout_config"]) or None
        out.append(item)
    return out
