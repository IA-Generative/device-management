"""Device service — queries for device list, detail, health, telemetry."""

from __future__ import annotations

from ...services import flag_rules


def list_devices(cur, *, owner: str = None, platform: str = None,
                 health: str = None, enrollment: str = None,
                 limit: int = 50, offset: int = 0) -> list[dict]:
    """List devices with search/filter, computing health status."""
    conditions = []
    params = []
    having = []

    if owner:
        conditions.append(
            "(dc.email ILIKE %s OR dc.user_agent ILIKE %s)"
        )
        params.extend([f"%{owner}%", f"%{owner}%"])
    if platform:
        conditions.append("dc.action = %s")
        params.append(platform)

    where = "WHERE " + " AND ".join(conditions) if conditions else ""

    if health:
        having.append("""
            CASE
                WHEN MAX(dc.created_at) IS NULL THEN 'never'
                WHEN NOW() - MAX(dc.created_at) > INTERVAL '24 hours' THEN 'stale'
                ELSE 'ok'
            END = %s
        """)
        params.append(health)

    having_clause = "HAVING " + " AND ".join(having) if having else ""
    params.extend([limit, offset])

    cur.execute(f"""
        SELECT
            dc.client_uuid::text,
            dc.email,
            dc.action AS platform_type,
            MAX(dc.user_agent) AS user_agent,
            MAX(dc.created_at) AS last_contact,
            p.status AS enrollment_status,
            CASE
                WHEN MAX(dc.created_at) IS NULL THEN 'never'
                WHEN NOW() - MAX(dc.created_at) > INTERVAL '24 hours' THEN 'stale'
                ELSE 'ok'
            END AS health
        FROM device_connections dc
        LEFT JOIN provisioning p ON p.client_uuid = dc.client_uuid
            AND p.status IN ('PENDING', 'ENROLLED')
        {where}
        GROUP BY dc.client_uuid, dc.email, dc.action, p.status
        {having_clause}
        ORDER BY MAX(dc.created_at) DESC NULLS LAST
        LIMIT %s OFFSET %s
    """, params)
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row, strict=False)) for row in cur.fetchall()]


def health_summary(cur) -> dict:
    """Return device health summary counts."""
    cur.execute("""
        SELECT
            COUNT(*) FILTER (
                WHERE NOW() - last_contact <= INTERVAL '24 hours'
            ) AS ok_count,
            COUNT(*) FILTER (
                WHERE NOW() - last_contact > INTERVAL '24 hours'
                  AND NOW() - last_contact <= INTERVAL '7 days'
            ) AS stale_count,
            COUNT(*) FILTER (
                WHERE last_contact IS NULL
            ) AS never_count
        FROM (
            SELECT client_uuid, MAX(created_at) AS last_contact
            FROM device_connections
            GROUP BY client_uuid
        ) sub
    """)
    row = cur.fetchone()
    return {
        "ok_count": row[0] or 0,
        "stale_count": row[1] or 0,
        "error_count": 0,  # Needs error tracking in device_connections
        "never_count": row[2] or 0,
    }


def get_device_detail(cur, client_uuid: str) -> dict | None:
    """Get device detail info."""
    cur.execute("""
        SELECT
            dc.client_uuid::text,
            dc.email,
            dc.action AS platform_type,
            dc.user_agent,
            dc.source_ip::text,
            dc.created_at AS last_contact,
            p.status AS enrollment_status,
            p.device_name
        FROM device_connections dc
        LEFT JOIN provisioning p ON p.client_uuid = dc.client_uuid
            AND p.status IN ('PENDING', 'ENROLLED')
        WHERE dc.client_uuid::text = %s
        ORDER BY dc.created_at DESC
        LIMIT 1
    """, (client_uuid,))
    row = cur.fetchone()
    if not row:
        return None
    cols = [d[0] for d in cur.description]
    return dict(zip(cols, row, strict=False))


def get_device_connections(cur, client_uuid: str, limit: int = 20) -> list[dict]:
    """Get recent connections for a device."""
    cur.execute("""
        SELECT created_at, source_ip::text, user_agent, action,
               encryption_key_fingerprint
        FROM device_connections
        WHERE client_uuid::text = %s
        ORDER BY created_at DESC
        LIMIT %s
    """, (client_uuid, limit))
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row, strict=False)) for row in cur.fetchall()]


def get_device_activity(cur, client_uuid: str, limit: int = 50) -> list[dict]:
    """Get recent telemetry events for a device.

    NB : la colonne de réception s'appelle `created_at` (il n'y a jamais eu de
    `received_at` dans device_telemetry_events) — l'alias garde l'API du
    template inchangée.
    """
    cur.execute("""
        SELECT span_name, span_ts, attributes, plugin_version,
               created_at AS received_at
        FROM device_telemetry_events
        WHERE client_uuid = %s
        ORDER BY created_at DESC
        LIMIT %s
    """, (client_uuid, limit))
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row, strict=False)) for row in cur.fetchall()]


def get_device_campaign_statuses(cur, client_uuid: str) -> list[dict]:
    """Get campaign statuses for a device."""
    cur.execute("""
        SELECT cds.campaign_id, c.name AS campaign_name, c.status AS campaign_status,
               cds.status AS device_status, cds.version_before, cds.version_after,
               cds.error_message, cds.updated_at
        FROM campaign_device_status cds
        JOIN campaigns c ON c.id = cds.campaign_id
        WHERE cds.client_uuid = %s
        ORDER BY cds.updated_at DESC
    """, (client_uuid,))
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row, strict=False)) for row in cur.fetchall()]


def installations(cur, client_uuid: str) -> list[dict]:
    """Les plugins que /config a vus sur ce poste, avec l'adresse et la version qu'il a retenues."""
    cur.execute("""
        SELECT pi.plugin_id, p.slug, p.name, p.device_type, pi.email, pi.installed_version,
               pi.status, pi.last_seen_at
        FROM plugin_installations pi
        JOIN plugins p ON p.id = pi.plugin_id
        WHERE pi.client_uuid = %s
        ORDER BY p.slug
    """, (client_uuid,))
    keys = ("plugin_id", "slug", "name", "device_type", "email", "installed_version", "status", "last_seen_at")
    return [dict(zip(keys, row, strict=True)) for row in cur.fetchall()]


def installation_view(cur, installation: dict, *, cohort_ids: list[int], template_toggles: dict,
                      profile: str) -> dict:
    """Ce que /config sert à une installation : ses cohortes et ses flags, expliqués par flag_rules."""
    cohorts = []
    if cohort_ids:
        cur.execute("SELECT id, name, type FROM cohorts WHERE id = ANY(%s) ORDER BY name", (list(cohort_ids),))
        cohorts = [dict(zip(("id", "name", "type"), row, strict=True)) for row in cur.fetchall()]
    flags = flag_rules.explain(
        template_toggles=template_toggles,
        forced_rows=flag_rules.fetch_forced_rows(cur, installation["slug"]),
        override_rows=flag_rules.fetch_override_rows(cur, cohort_ids, installation["slug"]),
        plugin_version=installation["installed_version"] or "",
        cohort_names={c["id"]: c["name"] for c in cohorts},
    )
    return {"cohorts": cohorts, "flags": flags, "profile": profile}
