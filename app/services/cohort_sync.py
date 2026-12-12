"""Synchronisation d'une cohorte avec les groupes Keycloak qu'elle suit (issue #181).

Une lecture interroge Keycloak (read_groups) puis range son résultat en base
(apply) : `cohort_members` porte les membres effectifs de la cohorte, que
`/config` et l'administration lisent comme ceux d'une cohorte manuelle.

- Une adresse lue entre avec l'origine `keycloak` ; elle sort quand plus aucun
  groupe suivi ne la porte.
- Une adresse ajoutée à la main (origine `manual`) reste, quoi que dise Keycloak.
- Une adresse exclue (`cohort_exclusions`) n'est jamais remise par une lecture.
- Un groupe que Keycloak ne connaît plus n'apporte personne : son chemin est
  noté dans l'état de lecture, les autres groupes comptent.
- Une lecture qui échoue, même sur un seul groupe, ne change rien à la liste :
  la dernière connue reste servie, sans limite d'âge, et l'erreur est notée.

Le processus d'administration relit toutes les cohortes Keycloak à période
fixe (background_loop) : lui seul reçoit le secret du compte de service.
"""

from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass, field

from . import cohort_rules, keycloak_groups
from .db import get_db_connection

logger = logging.getLogger(__name__)

PERIOD_SECONDS = 300
# Le temps que le démarrage se termine (schéma appliqué) avant la première lecture.
_FIRST_DELAY_SECONDS = 15
ROLES = ("admin", "all")
# Un seul cycle à la fois, quel que soit le nombre de processus d'administration.
_LOCK_ID = 727270181


@dataclass
class Reading:
    """Ce qu'une lecture de Keycloak a rendu pour une cohorte.

    `groups` : les groupes de la cohorte, dans l'ordre de sa config, tels que
    Keycloak les rend (identifiant, chemin actuel) ; un groupe introuvable y
    reste tel que la config le nomme, et son chemin figure dans `missing`.
    """
    groups: list[dict] = field(default_factory=list)
    addresses: set[str] = field(default_factory=set)
    missing: list[str] = field(default_factory=list)


def read_groups(config) -> Reading:
    """Lit dans Keycloak les groupes que nomme `config`. Aucun accès à la base. Lève Unavailable."""
    wanted_groups, include_subgroups = cohort_rules.keycloak_config(config)
    reading = Reading()
    for wanted in wanted_groups:
        try:
            group = keycloak_groups.find_group(group_id=wanted["id"], path=wanted["path"])
        except keycloak_groups.GroupNotFound:
            reading.groups.append(wanted)
            reading.missing.append(wanted["path"])
            continue
        try:
            reading.addresses |= keycloak_groups.member_addresses(group.id, include_subgroups=include_subgroups)
        except keycloak_groups.GroupNotFound as exc:
            # Trouvé à l'instant, disparu depuis (lui ou un sous-groupe) : la
            # prochaine lecture dira ce qu'il en est, celle-ci ne conclut rien.
            raise keycloak_groups.Unavailable("Un groupe Keycloak a changé pendant la lecture.") from exc
        reading.groups.append({"id": group.id, "path": group.path})
    return reading


def apply(cur, cohort_id: int, reading: Reading, *, expected_config) -> tuple[int, int] | None:
    """Range `reading` dans la table des membres ; rend (entrés, sortis).

    None, sans rien écrire, si la cohorte a disparu, n'est plus de type Keycloak
    ou ne suit plus les groupes de `expected_config` : la lecture ne la concerne
    plus. Dans la transaction de l'appelant.
    """
    cur.execute("SELECT type, config FROM cohorts WHERE id = %s FOR UPDATE", (cohort_id,))
    row = cur.fetchone()
    if not row or row[0] != "keycloak_group":
        return None
    groups, include_subgroups = cohort_rules.keycloak_config(row[1])
    if (groups, include_subgroups) != cohort_rules.keycloak_config(expected_config):
        return None

    cur.execute("SELECT address FROM cohort_exclusions WHERE cohort_id = %s", (cohort_id,))
    excluded = {cohort_rules.normalize_address(r[0]) for r in cur.fetchall()}
    wanted = reading.addresses - excluded

    cur.execute("SELECT identifier_value, source FROM cohort_members "
                "WHERE cohort_id = %s AND identifier_type = 'email'", (cohort_id,))
    rows = cur.fetchall()
    leavers = [value for value, source in rows
               if source == "keycloak" and cohort_rules.normalize_address(value) not in wanted]
    newcomers = sorted(wanted - {cohort_rules.normalize_address(value) for value, _ in rows})
    if leavers:
        cur.execute("DELETE FROM cohort_members WHERE cohort_id = %s AND identifier_type = 'email' "
                    "AND source = 'keycloak' AND identifier_value = ANY(%s)", (cohort_id, leavers))
    if newcomers:
        # ON CONFLICT : un ajout à la main de la même adresse peut s'être glissé depuis la lecture des lignes.
        cur.execute("INSERT INTO cohort_members (cohort_id, identifier_type, identifier_value, source) "
                    "SELECT %s, 'email', address, 'keycloak' FROM unnest(%s::text[]) AS address "
                    "ON CONFLICT DO NOTHING", (cohort_id, newcomers))

    cur.execute("""
        INSERT INTO cohort_keycloak_sync (cohort_id, synced_at, error, error_at, missing_groups)
        VALUES (%s, now(), NULL, NULL, %s)
        ON CONFLICT (cohort_id) DO UPDATE
        SET synced_at = now(), error = NULL, error_at = NULL, missing_groups = EXCLUDED.missing_groups
    """, (cohort_id, json.dumps(reading.missing)))
    if reading.groups != groups:
        # Un groupe renommé ou déplacé dans Keycloak garde son identifiant : la
        # config suit son chemin, et un groupe nommé par son seul chemin gagne le sien.
        cur.execute("UPDATE cohorts SET config = %s WHERE id = %s",
                    (json.dumps({"groups": reading.groups, "include_subgroups": include_subgroups}), cohort_id))
    return len(newcomers), len(leavers)


def record_failure(cur, cohort_id: int, message: str) -> None:
    """Note l'échec d'une lecture ; la date de la dernière réussie et la liste restent."""
    cur.execute("""
        INSERT INTO cohort_keycloak_sync (cohort_id, error, error_at)
        SELECT id, %s, now() FROM cohorts WHERE id = %s
        ON CONFLICT (cohort_id) DO UPDATE SET error = EXCLUDED.error, error_at = EXCLUDED.error_at
    """, (message, cohort_id))


def state(cur, cohort_id: int) -> dict | None:
    """L'état de lecture de la cohorte, None si elle n'a jamais été lue."""
    cur.execute("SELECT synced_at, error, error_at, missing_groups FROM cohort_keycloak_sync "
                "WHERE cohort_id = %s", (cohort_id,))
    row = cur.fetchone()
    if not row:
        return None
    return {"synced_at": row[0], "error": row[1], "error_at": row[2], "missing_groups": row[3] or []}


def _result(status: str, *, entered: int = 0, left: int = 0, missing=(), error: str | None = None) -> dict:
    return {"status": status, "entered": entered, "left": left, "missing": list(missing), "error": error}


def sync_cohort(conn, cohort_id: int) -> dict:
    """Lit les groupes de la cohorte et range le résultat. Valide ses transactions.

    Rend {"status": "done" | "failed" | "skipped", "entered", "left", "missing",
    "error"} ; « skipped » pour une cohorte qui n'est pas à lire (autre type,
    aucun groupe, disparue ou modifiée pendant la lecture).
    """
    with conn.cursor() as cur:
        cur.execute("SELECT name, type, config FROM cohorts WHERE id = %s", (cohort_id,))
        row = cur.fetchone()
    # Aucune transaction ne reste ouverte pendant que Keycloak répond.
    conn.commit()
    if not row or row[1] != "keycloak_group" or not cohort_rules.keycloak_config(row[2])[0]:
        return _result("skipped")
    name, _, config = row

    try:
        reading = read_groups(config)
    except keycloak_groups.Unavailable as exc:
        with conn.cursor() as cur:
            record_failure(cur, cohort_id, str(exc))
        conn.commit()
        logger.warning("cohort %s (%s): Keycloak read failed: %s", cohort_id, name, exc)
        return _result("failed", error=str(exc))

    with conn.cursor() as cur:
        counts = apply(cur, cohort_id, reading, expected_config=config)
    conn.commit()
    if counts is None:
        return _result("skipped")
    if any(counts) or reading.missing:
        # La trace de ce qu'une lecture a changé : sans elle, rien ne dit quand des membres sont sortis.
        logger.info("cohort %s (%s): Keycloak read: %s entered, %s left, groups not found: %s",
                    cohort_id, name, counts[0], counts[1], ", ".join(reading.missing) or "none")
    return _result("done", entered=counts[0], left=counts[1], missing=reading.missing)


def run_cycle() -> dict:
    """Relit toutes les cohortes Keycloak. L'échec d'une cohorte n'arrête pas les autres.

    Rend {"status": "done", "cohorts": {id: "done" | "failed" | "skipped" | "error"}},
    {"status": "busy"} si un autre cycle tourne, {"status": "no_database"} sans base.
    """
    conn = get_db_connection()
    if conn is None:
        return {"status": "no_database"}
    locked = False
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s)", (_LOCK_ID,))
            locked = bool(cur.fetchone()[0])
            if not locked:
                conn.commit()
                return {"status": "busy"}
            cur.execute("SELECT id FROM cohorts WHERE type = 'keycloak_group' ORDER BY id")
            cohort_ids = [row[0] for row in cur.fetchall()]
        conn.commit()
        statuses = {}
        for cohort_id in cohort_ids:
            try:
                statuses[cohort_id] = sync_cohort(conn, cohort_id)["status"]
            except Exception:
                conn.rollback()
                logger.exception("cohort %s: Keycloak read could not be completed", cohort_id)
                statuses[cohort_id] = "error"
        return {"status": "done", "cohorts": statuses}
    finally:
        try:
            conn.rollback()
            if locked:
                with conn.cursor() as cur:
                    cur.execute("SELECT pg_advisory_unlock(%s)", (_LOCK_ID,))
                conn.commit()
        except Exception:
            # Connexion perdue : PostgreSQL libère le verrou avec la session.
            logger.debug("cohort sync: lock not released explicitly", exc_info=True)
        finally:
            conn.close()


def runs_here(mode: str | None = None) -> bool:
    """Ce processus porte-t-il la lecture périodique ? (administration, ou mode « all ».)"""
    if mode is None:
        from ..settings import settings
        mode = str(settings.runtime_mode or "api")
    return mode.strip().lower() in ROLES


def background_loop(stop_event: threading.Event) -> None:
    """Un cycle peu après le démarrage, puis un toutes les PERIOD_SECONDS, jusqu'à l'arrêt."""
    logger.info("cohort sync: Keycloak groups are read every %s s", PERIOD_SECONDS)
    failing = False
    stop_event.wait(_FIRST_DELAY_SECONDS)
    while not stop_event.is_set():
        try:
            run_cycle()
            failing = False
        except Exception:
            # Base indisponible, schéma pas encore migré… : une ligne, pas une par cycle.
            if not failing:
                logger.exception("cohort sync: cycle failed (reported once)")
            failing = True
        stop_event.wait(PERIOD_SECONDS)
    logger.info("cohort sync: stopped")


def start_background(stop_event: threading.Event, mode: str | None = None) -> threading.Thread | None:
    """Lance la lecture périodique ; None, et rien ne tourne, hors du rôle ou sans compte de service."""
    if not runs_here(mode):
        return None
    if not keycloak_groups.configured():
        logger.info("cohort sync: no Keycloak service account configured, groups are not read")
        return None
    thread = threading.Thread(target=background_loop, args=(stop_event,), daemon=True, name="dm-cohort-sync")
    thread.start()
    return thread
