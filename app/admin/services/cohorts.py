"""Cohorts service — CRUD operations."""

from __future__ import annotations

import json

from ...services import cohort_rules


def list_cohorts(cur) -> list[dict]:
    cur.execute("""
        SELECT c.id, c.name, c.description, c.type, c.config,
               c.created_at, c.updated_at,
               COUNT(cm.identifier_value) AS member_count,
               (SELECT s.missing_groups FROM cohort_keycloak_sync s WHERE s.cohort_id = c.id) AS missing_groups
        FROM cohorts c
        LEFT JOIN cohort_members cm ON cm.cohort_id = c.id
        GROUP BY c.id
        ORDER BY c.name
    """)
    cols = [d[0] for d in cur.description]
    return [_described(dict(zip(cols, row, strict=False))) for row in cur.fetchall()]


def _described(cohort: dict) -> dict:
    """La cohorte, avec ce que les écrans en disent.

    `incomplete` : pourquoi elle n'admet personne faute de config lisible, ou
    None. Pour une cohorte Keycloak, `groups` et `include_subgroups` : ce
    qu'elle suit ; `missing_groups` : les chemins que la dernière lecture n'a
    pas trouvés dans Keycloak.
    """
    cohort["incomplete"] = cohort_rules.incomplete_reason(cohort["type"], cohort["config"])
    cohort["missing_groups"] = cohort.get("missing_groups") or []
    if cohort["type"] == "keycloak_group":
        cohort["groups"], cohort["include_subgroups"] = cohort_rules.keycloak_config(cohort["config"])
    return cohort


def list_targetable_cohorts(cur) -> list[dict]:
    """Les cohortes qu'une campagne, un flag ou une communication peut viser : pas celles du type retiré."""
    return [c for c in list_cohorts(cur) if c["type"] != cohort_rules.RETIRED_TYPE]


def get_cohort(cur, cohort_id: int) -> dict | None:
    cur.execute("""
        SELECT id, name, description, type, config, created_at, updated_at,
               (SELECT count(*) FROM cohort_members m WHERE m.cohort_id = cohorts.id) AS member_count,
               (SELECT s.missing_groups FROM cohort_keycloak_sync s WHERE s.cohort_id = cohorts.id) AS missing_groups
        FROM cohorts WHERE id = %s
    """, (cohort_id,))
    row = cur.fetchone()
    if not row:
        return None
    cols = [d[0] for d in cur.description]
    return _described(dict(zip(cols, row, strict=False)))


def get_cohort_members(cur, cohort_id: int, limit: int = 100,
                       offset: int = 0) -> list[dict]:
    """Les adresses membres, de la plus récente à la plus ancienne."""
    cur.execute("""
        SELECT identifier_type, identifier_value, added_at, source
        FROM cohort_members
        WHERE cohort_id = %s AND identifier_type = 'email'
        ORDER BY added_at DESC, identifier_value
        LIMIT %s OFFSET %s
    """, (cohort_id, limit, offset))
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row, strict=False)) for row in cur.fetchall()]


MEMBERS_PER_PAGE = 100


def members_page(cur, cohort_id: int, page: int = 1) -> dict:
    """Une page des adresses membres, et où elle se place dans la liste.

    Un numéro hors limites donne la page existante la plus proche.
    """
    cur.execute("SELECT count(*) FROM cohort_members WHERE cohort_id = %s AND identifier_type = 'email'",
                (cohort_id,))
    total = cur.fetchone()[0]
    last_page = max(1, -(-total // MEMBERS_PER_PAGE))
    page = min(max(page, 1), last_page)
    offset = (page - 1) * MEMBERS_PER_PAGE
    members = get_cohort_members(cur, cohort_id, MEMBERS_PER_PAGE, offset)
    return {"members": members, "page": page, "last_page": last_page, "total": total,
            "first": offset + 1, "last": offset + len(members)}


def get_ignored_members(cur, cohort_id: int) -> list[dict]:
    """Les membres désignés par un identifiant d'installation, qui n'admettent personne.

    Tous, sans fenêtre : ce sont ceux qu'il reste à remplacer par une adresse.
    """
    cur.execute("""
        SELECT identifier_type, identifier_value, added_at
        FROM cohort_members
        WHERE cohort_id = %s AND identifier_type = 'client_uuid'
        ORDER BY added_at DESC, identifier_value
    """, (cohort_id,))
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row, strict=False)) for row in cur.fetchall()]


# Types qu'un formulaire de l'écran Cohortes crée : le pourcentage est retiré.
CREATABLE_TYPES = ("manual", "email_pattern", "keycloak_group")
KEYCLOAK_NOT_CONFIGURED = ("Le compte de service Keycloak n'est pas configuré sur ce déploiement : "
                           "les cohortes Keycloak ne peuvent pas être créées.")
NAME_MAX_LENGTH = 100
_UNIQUE_VIOLATION = "23505"


class CohortError(ValueError):
    """Saisie refusée par l'écran Cohortes ; le message est montré tel quel."""


def clean_name(name) -> str:
    """Le nom d'une cohorte sans espaces autour ; CohortError s'il est vide ou trop long."""
    name = str(name or "").strip()
    if not name:
        raise CohortError("Nom de la cohorte : saisissez un nom.")
    if len(name) > NAME_MAX_LENGTH:
        raise CohortError(f"Nom de la cohorte : {NAME_MAX_LENGTH} caractères au plus.")
    return name


def pattern_config(pattern) -> dict:
    """La config d'une cohorte par motif d'adresse ; CohortError si `/config` ne saurait pas l'évaluer."""
    refusal = cohort_rules.pattern_refusal(pattern)
    if refusal:
        raise CohortError(refusal)
    return {"pattern": str(pattern).strip()}


def groups_config(selected: list[str], include_subgroups: bool, *, followed_by_path=()) -> dict:
    """La config d'une cohorte Keycloak, depuis les cases cochées du sélecteur (« identifiant|chemin »).

    CohortError si aucune case ne désigne un groupe. Le chemin n'est qu'un
    libellé : la lecture de Keycloak retrouve le groupe par son identifiant.
    Une case sans identifiant n'est gardée que pour un chemin de
    `followed_by_path` : un groupe que l'ancienne config de la cohorte nomme
    par son seul chemin, et qui reste cherché ainsi.
    """
    groups: dict[str, dict] = {}
    for value in selected or []:
        group_id, _, path = str(value).partition("|")
        group_id, path = group_id.strip(), path.strip()
        if path.startswith("/") and (group_id or path in followed_by_path):
            groups.setdefault(group_id or path, {"id": group_id or None, "path": path})
    if not groups:
        raise CohortError("Groupes Keycloak : cochez au moins un groupe.")
    return {"groups": list(groups.values()), "include_subgroups": bool(include_subgroups)}


def _taken_name(error: Exception, name: str) -> CohortError | None:
    if getattr(error, "pgcode", None) == _UNIQUE_VIOLATION:
        return CohortError(f"Une cohorte porte déjà ce nom : {name}.")
    return None


def create_cohort(cur, *, name: str, description: str, type: str,
                  config: dict = None) -> int:
    try:
        cur.execute("""
            INSERT INTO cohorts (name, description, type, config)
            VALUES (%s, %s, %s, %s)
            RETURNING id
        """, (name, description, type, json.dumps(config or {})))
    except Exception as e:
        taken = _taken_name(e, name)
        if taken:
            raise taken from e
        raise
    return cur.fetchone()[0]


def update_cohort(cur, cohort_id: int, *, name: str, description: str,
                  pattern: str | None = None, groups_config: dict | None = None) -> tuple[dict, dict] | None:
    """Renomme une cohorte, change sa description et, selon son type, son motif ou ses groupes.

    `groups_config` (voir groups_config) remplace les groupes d'une cohorte
    Keycloak ; None les garde. Le type ne change jamais. Renvoie (avant, après) — nom, description,
    config —, ou None si la cohorte n'existe pas. CohortError pour une
    cohorte retirée, un motif sur une cohorte qui n'en a pas, un motif ou un
    nom refusé.
    """
    cur.execute("SELECT name, description, type, config FROM cohorts WHERE id = %s FOR UPDATE",
                (cohort_id,))
    row = cur.fetchone()
    if row is None:
        return None
    old_name, old_description, ctype, old_config = row
    if ctype == cohort_rules.RETIRED_TYPE:
        raise CohortError("Une cohorte en pourcentage n'admet plus personne : elle ne se modifie pas, "
                          "elle se supprime.")
    name = clean_name(name)
    if ctype == "email_pattern":
        config = pattern_config(pattern)
    elif pattern is not None and str(pattern).strip():
        raise CohortError("Seule une cohorte par motif d'adresse a un motif.")
    elif ctype == "keycloak_group" and groups_config is not None:
        config = groups_config
    else:
        config = old_config
    try:
        cur.execute("""
            UPDATE cohorts SET name = %s, description = %s, config = %s, updated_at = NOW()
            WHERE id = %s
        """, (name, description, None if config is None else json.dumps(config), cohort_id))
    except Exception as e:
        taken = _taken_name(e, name)
        if taken:
            raise taken from e
        raise
    return ({"name": old_name, "description": old_description, "config": old_config},
            {"name": name, "description": description, "config": config})


class MemberError(ValueError):
    """Membres saisis refusés : une ligne n'est pas une adresse."""


def _address_lines(text: str) -> tuple[list[str], str]:
    """(lignes non vides, celles sans « @ » prêtes à citer dans un refus)."""
    lines = [line.strip() for line in str(text or "").splitlines() if line.strip()]
    refused = [line for line in lines if "@" not in line]
    quoted = ", ".join(line if len(line) <= 40 else line[:40] + "…" for line in refused[:5])
    return lines, quoted + (", …" if len(refused) > 5 else "")


def parse_member_lines(members: str) -> list[tuple[str, str]]:
    """Membres saisis, une adresse par ligne : [("email", adresse)].

    Une ligne sans « @ » refuse toute la saisie (MemberError) : un identifiant
    d'installation ou un nom, enregistré, ne désignerait personne.
    """
    lines, refused = _address_lines(members)
    if refused:
        raise MemberError(f"Un membre est une adresse. Ligne(s) sans « @ » : {refused}.")
    return [("email", line) for line in lines]


def add_members(cur, cohort_id: int, members: list[tuple[str, str]]) -> int:
    """Add members to a cohort. members: list of (identifier_type, identifier_value).

    Un ajout est fait à la main : une adresse que Keycloak avait apportée devient
    « ajoutée à la main » et reste quoi que dise Keycloak, une adresse exclue
    cesse de l'être.
    """
    # Verrou partagé avec la lecture de Keycloak (cohort_sync.apply) : elle ne
    # retire pas une adresse pendant qu'on la reprend à la main.
    cur.execute("SELECT 1 FROM cohorts WHERE id = %s FOR UPDATE", (cohort_id,))
    count = 0
    for id_type, id_value in members:
        cur.execute("""
            INSERT INTO cohort_members (cohort_id, identifier_type, identifier_value)
            VALUES (%s, %s, %s)
            ON CONFLICT (cohort_id, identifier_type, identifier_value) DO UPDATE
            SET source = 'manual' WHERE cohort_members.source <> 'manual'
        """, (cohort_id, id_type, id_value.strip()))
        count += cur.rowcount
    addresses = [cohort_rules.normalize_address(value) for id_type, value in members if id_type == "email"]
    if addresses:
        cur.execute("DELETE FROM cohort_exclusions WHERE cohort_id = %s AND address = ANY(%s)",
                    (cohort_id, addresses))
    return count


def _email_members(cur, cohort_id: int) -> list[str]:
    cur.execute("""
        SELECT identifier_value FROM cohort_members
        WHERE cohort_id = %s AND identifier_type = 'email'
        ORDER BY identifier_value
    """, (cohort_id,))
    return [row[0] for row in cur.fetchall()]


def _delete_members(cur, cohort_id: int, members: list[tuple[str, str]]) -> int:
    """Retire les lignes ; sur une cohorte Keycloak, chaque adresse retirée est exclue.

    Sans exclusion, la lecture suivante de Keycloak la remettrait.
    """
    # Verrou partagé avec la lecture de Keycloak (cohort_sync.apply) : elle ne
    # remet pas une adresse pendant qu'on l'exclut.
    cur.execute("SELECT type FROM cohorts WHERE id = %s FOR UPDATE", (cohort_id,))
    row = cur.fetchone()
    excludes = bool(row) and row[0] == "keycloak_group"
    # Exclure une adresse retire toutes ses écritures : `/config` les compare sans
    # la casse, une seule laissée servirait encore la personne exclue.
    spellings: dict[str, list[str]] = {}
    if excludes:
        for value in _email_members(cur, cohort_id):
            spellings.setdefault(cohort_rules.normalize_address(value), []).append(value)
    count = 0
    for id_type, id_value in members:
        excluded = excludes and id_type == "email"
        values = spellings.pop(cohort_rules.normalize_address(id_value), []) if excluded else [id_value]
        cur.execute("""
            DELETE FROM cohort_members
            WHERE cohort_id = %s AND identifier_type = %s AND identifier_value = ANY(%s)
            RETURNING source
        """, (cohort_id, id_type, values))
        sources = {source for (source,) in cur.fetchall()}
        count += cur.rowcount
        if excluded and sources:
            # L'exclusion retient qu'une des écritures était ajoutée à la main.
            cur.execute("""
                INSERT INTO cohort_exclusions (cohort_id, address, source) VALUES (%s, %s, %s)
                ON CONFLICT (cohort_id, address) DO UPDATE
                SET source = 'manual' WHERE EXCLUDED.source = 'manual'
            """, (cohort_id, cohort_rules.normalize_address(id_value),
                  "manual" if "manual" in sources else "keycloak"))
    return count


def list_exclusions(cur, cohort_id: int) -> list[dict]:
    """Les adresses exclues d'une cohorte Keycloak, par ordre d'adresse."""
    cur.execute("SELECT address, source, excluded_at FROM cohort_exclusions "
                "WHERE cohort_id = %s ORDER BY address", (cohort_id,))
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row, strict=False)) for row in cur.fetchall()]


def reinstate(cur, cohort_id: int, addresses: list[str]) -> int:
    """Lève l'exclusion des adresses ; rend le nombre d'exclusions levées.

    Une adresse que Keycloak apporte revient à la lecture suivante ; une adresse
    qui était ajoutée à la main redevient membre aussitôt.
    """
    wanted = sorted({cohort_rules.normalize_address(a) for a in addresses or []} - {""})
    if not wanted:
        raise CohortError("Cochez au moins une adresse à réintégrer.")
    cur.execute("DELETE FROM cohort_exclusions WHERE cohort_id = %s AND address = ANY(%s) "
                "RETURNING address, source", (cohort_id, wanted))
    lifted = cur.fetchall()
    add_members(cur, cohort_id, [("email", address) for address, source in lifted if source == "manual"])
    return len(lifted)


def remove_addresses(cur, cohort_id: int, text: str) -> tuple[int, list[str]]:
    """Retire les membres désignés par les adresses saisies, une par ligne.

    Comparées comme `/config` les compare (normalize_address) : toutes les
    variantes de casse d'une adresse saisie partent. Renvoie (lignes retirées,
    adresses saisies qui ne désignaient aucun membre, telles que saisies).
    """
    lines = list(dict.fromkeys(line.strip() for line in str(text or "").splitlines() if line.strip()))
    if not lines:
        raise CohortError("Retrait par adresse : saisissez au moins une adresse.")
    wanted = {cohort_rules.normalize_address(line) for line in lines}
    doomed = [value for value in _email_members(cur, cohort_id)
              if cohort_rules.normalize_address(value) in wanted]
    found = {cohort_rules.normalize_address(value) for value in doomed}
    missing = [line for line in lines if cohort_rules.normalize_address(line) not in found]
    return _delete_members(cur, cohort_id, [("email", value) for value in doomed]), missing


def members_matching(cur, cohort_id: int, pattern: str) -> list[str]:
    """Les adresses membres que le motif couvre ; jamais les lignes ignorées."""
    refusal = cohort_rules.pattern_refusal(pattern)
    if refusal:
        raise CohortError(refusal)
    matcher, _ = cohort_rules.compile_pattern(str(pattern).strip())
    return [value for value in _email_members(cur, cohort_id) if matcher(value)]


def remove_matching(cur, cohort_id: int, pattern: str) -> int:
    """Retire les adresses membres que le motif couvre au moment du retrait, pas à celui de l'aperçu."""
    return _delete_members(cur, cohort_id, [("email", value)
                                            for value in members_matching(cur, cohort_id, pattern)])


def remove_selected(cur, cohort_id: int, selected: list[str]) -> int:
    """Retire les lignes cochées, chacune « type:identifiant », lignes ignorées comprises."""
    members = []
    for value in selected or []:
        id_type, sep, id_value = str(value).partition(":")
        if sep:
            members.append((id_type, id_value))
    if not members:
        raise CohortError("Cochez au moins un membre à retirer.")
    return _delete_members(cur, cohort_id, members)


class TargetError(ValueError):
    """Cible de déploiement refusée : elle ne désigne personne, ou pas ce qui est demandé."""


def validate_deploy_target(cur, *, target_mode: str, cohort_id="", percent="",
                           emails: str = "", experiment: bool = False,
                           progressive: bool = False) -> tuple:
    """Cible demandée, contrôlée sans rien créer.

    Renvoie ("all",), ("cohort", id), ("percent", n) ou ("emails", [adresses]).
    Une cible incomplète est REFUSÉE (TargetError) : avant l'issue #132,
    « cohorte existante » sans cohorte et une liste d'adresses vide retombaient
    en silence sur tout le parc.

    `progressive` : le déploiement demandé élargit ses paliers avec le temps.
    La cible « pourcentage » est un palier fixe, elle le refuse.

    `experiment` : une campagne d'expérimentation épingle sa version, y compris
    en arrière, et coexiste avec le rollout général. Elle exige une cible
    délimitée — cohorte manuelle, motif d'adresse, groupe Keycloak ou liste
    d'adresses — jamais tout le parc ni un pourcentage.

    Aucune campagne ne vise une cohorte en pourcentage : ce type est retiré.
    """
    mode = (target_mode or "all").strip()
    if mode == "all":
        if experiment:
            raise TargetError("Une campagne d'expérimentation vise une cohorte ou une liste d'adresses, "
                              "pas tout le parc. Pour tout le parc, choisissez une campagne ordinaire.")
        return ("all",)
    if mode == "existing":
        raw = str(cohort_id or "").strip()
        if not raw:
            raise TargetError("Cible « cohorte existante » : choisissez une cohorte"
                              + ("." if experiment else ", ou sélectionnez « Tous les utilisateurs »."))
        try:
            cid = int(raw)
        except ValueError as e:
            raise TargetError("Cohorte invalide.") from e
        cohort = get_cohort(cur, cid)
        if cohort is None:
            raise TargetError("Cohorte introuvable.")
        if cohort["type"] == cohort_rules.RETIRED_TYPE:
            raise TargetError("Une campagne ne peut pas viser une cohorte en pourcentage : ce type est "
                              "retiré et n'admet plus personne. Choisissez une cohorte manuelle, par "
                              "motif d'adresse ou par groupe Keycloak.")
        return ("cohort", cid)
    if mode == "percent":
        if experiment:
            raise TargetError("Une campagne d'expérimentation ne peut pas viser un pourcentage "
                              "d'utilisateurs : choisissez une cohorte ou une liste d'adresses.")
        try:
            pct = int(str(percent).strip())
        except ValueError as e:
            raise TargetError("Cible « pourcentage » : indiquez un nombre entre 1 et 100.") from e
        if not 1 <= pct <= 100:
            raise TargetError("Cible « pourcentage » : indiquez un nombre entre 1 et 100.")
        if progressive:
            raise TargetError("Cible « pourcentage » : c'est un palier fixe, qui ne s'élargit pas tout seul "
                              "et ne se combine pas avec le déploiement progressif. Choisissez le "
                              "déploiement immédiat, ou « Tous les utilisateurs » pour un déploiement progressif.")
        return ("percent", pct)
    if mode == "emails":
        email_list, refused = _address_lines(emails)
        if refused:
            raise TargetError(f"Cible « adresses email » : ligne(s) sans « @ » : {refused}.")
        if not email_list:
            raise TargetError("Cible « adresses email » : la liste est vide. Saisissez au moins une adresse"
                              + ("." if experiment else ", ou sélectionnez « Tous les utilisateurs »."))
        return ("emails", email_list)
    raise TargetError(f"Cible inconnue : {mode}.")


def validate_campaign_cohort(cur, target_cohort_id, *, experiment: bool) -> None:
    """Garde des routes qui créent une campagne sans passer par l'assistant de
    déploiement : la cohorte visée existe et n'est pas du type retiré. Une
    expérimentation en exige une : sans cohorte, sa version serait épinglée
    pour tout le parc. Lève TargetError, avec le message de l'assistant.
    """
    has_cohort = target_cohort_id is not None and str(target_cohort_id).strip() != ""
    if has_cohort or experiment:
        validate_deploy_target(cur, target_mode="existing" if has_cohort else "all",
                               cohort_id=target_cohort_id, experiment=experiment)


def resolve_deploy_target(cur, *, target_mode: str, cohort_id="", percent="",
                          emails: str = "", auto_name: str, auto_description: str = "",
                          experiment: bool = False,
                          progressive: bool = False) -> tuple[int | None, int | None]:
    """(cohorte visée par un déploiement, pourcentage de son palier fixe).

    La cohorte est None pour « tout le parc » et pour la cible « pourcentage »,
    qui n'est pas une cohorte mais un palier fixe de la campagne ; le
    pourcentage est None pour les autres cibles.

    Implémentation unique pour les formulaires de déploiement : contrôle
    (validate_deploy_target) puis création de la cohorte d'office s'il en faut
    une. `auto_name` : préfixe de son nom (suffixé par `-manual`).
    """
    spec = validate_deploy_target(cur, target_mode=target_mode, cohort_id=cohort_id,
                                  percent=percent, emails=emails, experiment=experiment,
                                  progressive=progressive)
    if spec[0] == "all":
        return None, None
    if spec[0] == "cohort":
        return spec[1], None
    if spec[0] == "percent":
        return None, spec[1]
    email_list = spec[1]
    cid = create_auto_cohort(cur, base=f"{auto_name}-manual",
                             description=auto_description or f"Auto: {len(email_list)} emails")
    add_members(cur, cid, [("email", e) for e in email_list])
    return cid, None


def create_auto_cohort(cur, *, base: str, description: str) -> int:
    """Cohorte manuelle créée d'office par un déploiement, sous le premier nom libre.

    `base`, puis `base-2`, `base-3`… tronqués à NAME_MAX_LENGTH. ON CONFLICT
    plutôt qu'une erreur rattrapée : une violation d'unicité annulerait toute
    la transaction du déploiement.
    """
    suffix, n = "", 1
    while True:
        name = base[:NAME_MAX_LENGTH - len(suffix)] + suffix
        cur.execute("""
            INSERT INTO cohorts (name, description, type, config)
            VALUES (%s, %s, 'manual', '{}')
            ON CONFLICT (name) DO NOTHING
            RETURNING id
        """, (name, description))
        row = cur.fetchone()
        if row:
            return row[0]
        n += 1
        suffix = f"-{n}"


LIVE_STATUSES = ("draft", "active", "paused")
STATUS_LABELS = {"draft": "brouillon", "active": "active", "paused": "en pause", "completed": "terminée",
                 "rolled_back": "annulée", "expired": "expirée"}


class CohortInUse(ValueError):
    """Suppression refusée : une campagne ou une communication en cours vise encore la cohorte."""


def _rows(cur, keys: tuple[str, ...]) -> list[dict]:
    return [dict(zip(keys, row, strict=True)) for row in cur.fetchall()]


def cohort_usage(cur, cohort_id: int) -> dict:
    """Ce qui vise la cohorte : campagnes et communications, avec leur statut, et surcharges de flag."""
    cur.execute("SELECT id, name, status, is_experiment FROM campaigns WHERE target_cohort_id = %s ORDER BY id",
                (cohort_id,))
    campaigns = _rows(cur, ("id", "name", "status", "is_experiment"))
    cur.execute("SELECT id, title, status FROM communications WHERE target_cohort_id = %s ORDER BY id",
                (cohort_id,))
    communications = _rows(cur, ("id", "title", "status"))
    cur.execute("""
        SELECT f.id, f.name, f.plugin_slug, o.value
        FROM feature_flag_overrides o JOIN feature_flags f ON f.id = o.feature_id
        WHERE o.cohort_id = %s
        ORDER BY f.plugin_slug, f.name
    """, (cohort_id,))
    overrides = _rows(cur, ("flag_id", "flag", "plugin_slug", "value"))
    return {"campaigns": campaigns, "communications": communications, "overrides": overrides}


def delete_cohort(cur, cohort_id: int) -> dict | None:
    """Supprime une cohorte que plus rien d'en cours ne vise.

    CohortInUse tant qu'une campagne ou une communication en brouillon, active
    ou en pause la vise. Sinon les campagnes et communications terminées qui la
    visaient n'en visent plus aucune, ses surcharges de flag partent avec elle
    (cascade), et ce qui a été détaché ou supprimé est renvoyé pour l'audit.
    None si la cohorte n'existe pas.
    """
    # Le verrou bloque aussi toute campagne ou communication qui viendrait la
    # viser d'ici la fin de la transaction (clé étrangère).
    cur.execute("SELECT name FROM cohorts WHERE id = %s FOR UPDATE", (cohort_id,))
    row = cur.fetchone()
    if row is None:
        return None
    usage = cohort_usage(cur, cohort_id)
    live = ([f"la campagne « {c['name']} » ({STATUS_LABELS[c['status']]})"
             for c in usage["campaigns"] if c["status"] in LIVE_STATUSES]
            + [f"la communication « {c['title']} » ({STATUS_LABELS[c['status']]})"
               for c in usage["communications"] if c["status"] in LIVE_STATUSES])
    if live:
        raise CohortInUse(f"La cohorte est encore visée par {', '.join(live)}. "
                          "Terminez-les ou changez leur cible avant de la supprimer.")
    cur.execute("UPDATE campaigns SET target_cohort_id = NULL, updated_at = NOW() "
                "WHERE target_cohort_id = %s RETURNING id", (cohort_id,))
    detached_campaigns = sorted(r[0] for r in cur.fetchall())
    cur.execute("UPDATE communications SET target_cohort_id = NULL, updated_at = NOW() "
                "WHERE target_cohort_id = %s RETURNING id", (cohort_id,))
    detached_communications = sorted(r[0] for r in cur.fetchall())
    cur.execute("DELETE FROM cohorts WHERE id = %s", (cohort_id,))
    return {"name": row[0], "detached_campaigns": detached_campaigns,
            "detached_communications": detached_communications,
            "deleted_overrides": usage["overrides"]}
