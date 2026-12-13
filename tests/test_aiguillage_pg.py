"""Intégration (vrai Postgres) — aiguillage : table, échecs sur 30 secondes, purge à 30 jours.

Exécution : `DATABASE_URL=postgresql://postgres:postgres@localhost:5432/bootstrap \\
             pytest tests/test_aiguillage_pg.py -m integration`
"""
from __future__ import annotations

import os

import pytest

pytestmark = pytest.mark.integration

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SCHEMA_PATH = os.path.join(_REPO_ROOT, "db", "schema.sql")
# Repères propres à ce test : jamais ceux d'un vrai lien.
_REPERES = ("a0000001", "a0000002", "a0000003", "a0000004", "a0000005")


@pytest.fixture(scope="module")
def db_url() -> str:
    pytest.importorskip("psycopg2")
    url = os.getenv("DATABASE_ADMIN_URL") or os.getenv("DATABASE_URL")
    if not url:
        pytest.skip("DATABASE_URL non défini")
    import psycopg2
    try:
        psycopg2.connect(url, connect_timeout=3).close()
    except Exception as exc:  # pragma: no cover — dépend de l'infra locale
        pytest.skip(f"Postgres injoignable: {exc}")
    from app.services.db import apply_schema
    apply_schema(url, _SCHEMA_PATH)
    return url


@pytest.fixture
def cur(db_url):
    import psycopg2
    conn = psycopg2.connect(db_url)
    conn.autocommit = True
    with conn.cursor() as c:
        c.execute("DELETE FROM aiguillage_evenements WHERE n = ANY(%s) OR route = 'test-purge'",
                  (list(_REPERES),))
        yield c
        c.execute("DELETE FROM aiguillage_evenements WHERE n = ANY(%s) OR route = 'test-purge'",
                  (list(_REPERES),))
    conn.close()


def _evt(cur, evenement, route, n, il_y_a_secondes, etat=None):
    cur.execute(
        "INSERT INTO aiguillage_evenements (evenement, route, n, etat, cree_le) "
        "VALUES (%s, %s, %s, %s, now() - make_interval(secs => %s))",
        (evenement, route, n, etat, il_y_a_secondes),
    )


def _echecs(cur) -> dict:
    from app import aiguillage

    cur.execute(aiguillage.ECHECS_SQL.replace(
        "WHERE p.evenement = 'page' AND p.n IS NOT NULL",
        "WHERE p.evenement = 'page' AND p.n IS NOT NULL AND p.n = ANY(%s)"), (list(_REPERES),))
    return dict(cur.fetchall())


def test_echecs_page_sans_accuse_dans_les_30_secondes(cur):
    _evt(cur, "page", "alias", "a0000001", 120)                     # sans accusé : échec
    _evt(cur, "page", "alias", "a0000002", 120)                     # accusé à temps : succès
    _evt(cur, "recu", "alias", "a0000002", 115, etat="recu")
    _evt(cur, "page", "etranger", "a0000003", 120)                  # accusé trop tard : échec
    _evt(cur, "recu", "etranger", "a0000003", 30, etat="recu")
    _evt(cur, "page", "alias", "a0000004", 5)                       # trop récent : pas encore jugé
    _evt(cur, "recu", "alias", "a0000005", 100, etat="eteinte")     # accusé sans page : rien
    assert _echecs(cur) == {"alias": 1, "etranger": 1}


def test_la_purge_retire_ce_qui_a_plus_de_30_jours(cur):
    from app import aiguillage

    cur.execute("INSERT INTO aiguillage_evenements (evenement, route, cree_le) VALUES "
                "('page', 'test-purge', now() - interval '31 days'), "
                "('page', 'test-purge', now() - interval '29 days')")
    cur.execute(aiguillage.PURGE_SQL)
    cur.execute("SELECT count(*) FROM aiguillage_evenements WHERE route = 'test-purge'")
    assert cur.fetchone()[0] == 1


def test_un_evenement_inconnu_est_refuse_par_la_base(cur):
    import psycopg2

    with pytest.raises(psycopg2.errors.CheckViolation):
        _evt(cur, "autre", "alias", "a0000001", 0)
