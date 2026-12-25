# DBA Provisioning Package: Isolated PostgreSQL Test Database (`test_visionforge_ai`)

> [!IMPORTANT]
> **STATUS: NOT EXECUTED — DBA REVIEW AND APPROVAL REQUIRED.**
> No SQL in this document has been executed against PostgreSQL.

## Process Stages

1. **DBA Review:** Run the read-only preflight queries below as a DBA/superuser to inspect existing cluster roles, `pg_database.datacl`, and `pg_auth_members`.
2. **DBA Approval:** Confirm no conflict with existing roles, monitoring, backup, or maintenance workflows.
3. **Provisioning Execution:** Execute the creation and grant statements below as DBA.
4. **Application Verification:** Configure `TEST_DB_NAME`, `TEST_DB_USER`, and `TEST_DB_PASSWORD` in `.env` (untracked) and run the verification queries.
5. **Test Execution:** Run Django tests using `--settings=config.settings_test --keepdb`.

---

## 1. Read-Only Preflight Queries (DBA Review)

```sql
-- Inspect existing roles and attributes (no password hashes queried)
SELECT rolname, rolcanlogin, rolsuper, rolcreatedb, rolcreaterole,
       rolinherit, rolreplication, rolbypassrls
FROM pg_roles
WHERE rolname NOT LIKE 'pg_%'
ORDER BY rolname;

-- Inspect existing database ownership and ACLs
SELECT datname, pg_get_userbyid(datdba) AS owner, datacl
FROM pg_database
WHERE datname IN ('visionforge_ai', 'test_visionforge_ai');

-- Inspect role memberships
SELECT r.rolname AS role, m.rolname AS member, am.inherit_option, am.set_option
FROM pg_auth_members am
JOIN pg_roles r ON am.roleid = r.oid
JOIN pg_roles m ON am.member = m.oid
ORDER BY r.rolname, m.rolname;
```

---

## 2. Database & Role Creation SQL (Least-Privilege)

Replace `<TEST_DB_PASSWORD>` with a strong, unique secret stored in `.env` as `TEST_DB_PASSWORD` (never committed).

```sql
-- 1. Create dedicated least-privilege test role
--    NOINHERIT prevents inherited grants; NOCREATEDB/NOCREATEROLE/NOSUPERUSER
CREATE ROLE visionforge_test
    WITH LOGIN
    PASSWORD '<TEST_DB_PASSWORD>'
    NOSUPERUSER
    NOCREATEDB
    NOCREATEROLE
    NOREPLICATION
    NOINHERIT;

-- 2. Pre-create isolated test database owned by visionforge_test
CREATE DATABASE test_visionforge_ai
    WITH OWNER = visionforge_test
    ENCODING = 'UTF8';

-- 3. Restrict test_visionforge_ai to visionforge_test only
REVOKE ALL ON DATABASE test_visionforge_ai FROM PUBLIC;
GRANT ALL ON DATABASE test_visionforge_ai TO visionforge_test;
```

### Ownership & `pg_database_owner` Notes (PostgreSQL 15–18)
- In PostgreSQL 15+, the `public` schema is owned by `pg_database_owner` with default ACL `{pg_database_owner=UC/pg_database_owner,=U/pg_database_owner}`.
- Because `visionforge_test` is the `OWNER` of `test_visionforge_ai`, `visionforge_test` automatically holds `pg_database_owner` (`USAGE` + `CREATE` on `public` inside `test_visionforge_ai` only), which is sufficient for Django 5.2.19 migrations, tables, indexes, sequences, and triggers (`projects_promptrevision_immutability_guard`).
- `visionforge_test` receives **zero** ownership or DML/DDL privileges on `visionforge_ai`.

---

## 3. Optional `PUBLIC` `CONNECT`/`TEMP` Revocation on `visionforge_ai`

> [!WARNING]
> Do **not** execute this section unless the DBA has confirmed all legitimate local monitoring, backup (`pg_dump`), health-check, and maintenance roles and granted them explicit `CONNECT` first. Superusers bypass `PUBLIC` restrictions, but non-superuser maintenance/monitoring roles do not.

```sql
-- OPTIONAL (only after DBA audits all non-superuser roles needing visionforge_ai):
GRANT CONNECT ON DATABASE visionforge_ai TO visionforge_app;
-- Add any verified non-superuser monitoring/backup roles here before revoking PUBLIC:
-- GRANT CONNECT ON DATABASE visionforge_ai TO <monitoring_or_backup_role>;

REVOKE CONNECT, TEMP ON DATABASE visionforge_ai FROM PUBLIC;
REVOKE ALL ON DATABASE visionforge_ai FROM visionforge_test;
```

---

## 4. Verification Queries (Post-Provisioning)

```sql
SELECT d.datname,
       pg_get_userbyid(d.datdba) AS owner,
       d.datacl,
       has_database_privilege('visionforge_test', 'test_visionforge_ai', 'CONNECT') AS test_conn_test_db,
       has_database_privilege('visionforge_test', 'test_visionforge_ai', 'CREATE') AS test_create_test_db,
       has_database_privilege('visionforge_test', 'visionforge_ai', 'CONNECT') AS test_conn_app_db,
       has_database_privilege('visionforge_app', 'test_visionforge_ai', 'CONNECT') AS app_conn_test_db
FROM pg_database d
WHERE d.datname IN ('visionforge_ai', 'test_visionforge_ai')
ORDER BY d.datname;
```

---

## 5. Destructive Rollback / Decommissioning Instructions

> [!CAUTION]
> **DESTRUCTIVE OPERATION:** `DROP DATABASE` and `DROP ROLE` permanently delete `test_visionforge_ai` and `visionforge_test`. Never target `visionforge_ai` or `visionforge_app`.

```sql
-- Terminate active sessions on test_visionforge_ai only
SELECT pg_terminate_backend(pid)
FROM pg_stat_activity
WHERE datname = 'test_visionforge_ai' AND pid <> pg_backend_pid();

DROP DATABASE IF EXISTS test_visionforge_ai;
DROP ROLE IF EXISTS visionforge_test;
```
