"""Partie de corriger-fiches-catalogue.sh qui tourne DANS le pod de l'API du DM (DATABASE_URL, psycopg2).

    python3 - lire <slug> …                       état des fiches, en JSON
    python3 - prevoir <colonne>:<slug>=<valeur> …  ce qui serait écrit, sans écrire
    python3 - appliquer <colonne>:<slug>=<valeur> … écrit, dans une seule transaction

Sans kubectl exec (production) : le même fichier se lance dans un Job qui porte la DATABASE_URL du DM.

Colonnes admises : extension_id, device_type. Pour device_type, les paquets de la fiche suivent.
"""
import json
import os
import sys

import psycopg2

COLONNES = {"extension_id", "device_type"}
# Types portés par les fiches du DM (DEVICE_TYPES de app/admin/router.py, plus « word » dont le complément
# est servi en ligne). Une faute de frappe ici rendrait la fiche inutilisable : on refuse tout autre type.
TYPES = {"libreoffice", "matisse", "pablo", "firefox", "chrome", "edge", "word"}


def fiche(cur, slug):
    cur.execute("SELECT id, slug, device_type, extension_id FROM plugins "
                "WHERE slug = %s AND status <> 'removed'", (slug,))
    lignes = cur.fetchall()
    if len(lignes) != 1:
        raise SystemExit(f"Fiche « {slug} » : {len(lignes)} trouvée(s), il en faut exactement une.")
    ident, slug, type_, ext = lignes[0]
    cur.execute("SELECT device_type, COUNT(*) FROM artifacts WHERE plugin_id = %s GROUP BY device_type ORDER BY 1",
                (ident,))
    paquets = {t: n for t, n in cur.fetchall()}
    cur.execute("SELECT status, COUNT(*) FROM campaigns WHERE plugin_id = %s GROUP BY status ORDER BY 1", (ident,))
    campagnes = {s: n for s, n in cur.fetchall()}
    # La version générale DÉSIGNÉE : le catalogue public, lui, replie sur la dernière publiée quand il n'y en
    # a pas, et affiche alors une « générale » qui n'existe pas.
    cur.execute("SELECT general_version_id FROM plugins WHERE id = %s", (ident,))
    generale = cur.fetchone()[0]
    cur.execute("SELECT id, version, status, distribution_mode, artifact_id IS NOT NULL FROM plugin_versions "
                "WHERE plugin_id = %s ORDER BY id DESC LIMIT 8", (ident,))
    versions = [{"id": i, "version": v, "statut": st, "mode": m, "binaire_heberge": b, "generale": i == generale}
                for i, v, st, m, b in cur.fetchall()]
    return {"id": ident, "slug": slug, "device_type": type_, "extension_id": ext,
            "version_generale_id": generale, "dernieres_versions": versions,
            "paquets_par_type": paquets, "campagnes_par_etat": campagnes}


def decoder(op):
    colonne, _, reste = op.partition(":")
    slug, egal, valeur = reste.partition("=")
    if colonne not in COLONNES or not slug or not egal:
        raise SystemExit(f"Opération illisible : {op}")
    if colonne == "device_type" and valeur not in TYPES:
        raise SystemExit(f"Type inconnu : « {valeur} ». Types admis : {', '.join(sorted(TYPES))}.")
    if colonne == "extension_id" and len(valeur) > 64:
        raise SystemExit("Identifiant d'extension trop long (64 caractères au plus).")
    return colonne, slug, (valeur or None)


def main():
    action, args = sys.argv[1], sys.argv[2:]
    conn = psycopg2.connect(os.environ["DATABASE_URL"])
    try:
        with conn.cursor() as cur:
            if action == "lire":
                print(json.dumps([fiche(cur, s) for s in dict.fromkeys(args)], ensure_ascii=False, indent=2))
                return
            for op in args:
                colonne, slug, valeur = decoder(op)
                f = fiche(cur, slug)
                avant = f[colonne]
                if avant == valeur:
                    print(f"{slug}.{colonne} vaut déjà {valeur!r} : rien à faire.")
                    continue
                if action == "prevoir":
                    suite = ""
                    if colonne == "device_type":
                        suite = f" ; {f['paquets_par_type'].get(avant, 0)} paquet(s) de la fiche suivraient"
                    print(f"{slug}.{colonne} : {avant!r} -> {valeur!r}{suite}")
                    continue
                # La valeur d'avant est dans la clause WHERE : si la fiche a changé entre-temps, rien n'est écrit.
                cur.execute(f"UPDATE plugins SET {colonne} = %s, updated_at = now() "
                            f"WHERE id = %s AND {colonne} IS NOT DISTINCT FROM %s", (valeur, f["id"], avant))
                if cur.rowcount != 1:
                    raise SystemExit(f"{slug}.{colonne} : {cur.rowcount} fiche(s) touchée(s) au lieu d'une. Rien n'est écrit.")
                suite = ""
                if colonne == "device_type":
                    cur.execute("UPDATE artifacts SET device_type = %s WHERE plugin_id = %s AND device_type = %s",
                                (valeur, f["id"], avant))
                    suite = f" ; {cur.rowcount} paquet(s) de la fiche ont suivi"
                print(f"{slug}.{colonne} : {avant!r} -> {valeur!r}{suite}")
            if action == "appliquer":
                conn.commit()
            else:
                conn.rollback()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    main()
