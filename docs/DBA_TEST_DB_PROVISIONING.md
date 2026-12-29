# DBA Provisioning Package: Isolated PostgreSQL Test Database (`test_visionforge_ai`)

> [!IMPORTANT]
> **STATUS: NOT EXECUTED — DBA REVIEW AND APPROVAL REQUIRED.**
> No SQL in this document has been executed against PostgreSQL.
> All mutating SQL below is scoped to `test_visionforge_ai` and `visionforge_test`. Never execute provisioning, grant, revoke, or rollback statements against `visionforge_ai`; its checks in this document are read-only.

## Process Stages

1. **DBA Review:** Run the read-only preflight queries below as a DBA/superuser to inspect existing cluster roles, `pg_database.datacl`, and `pg_auth_members`.
2. **DBA Approval:** Confirm no conflict with existing roles, monitoring, backup, or maintenance workflows.
3. **Provisioning Execution:** Execute the creation and grant statements below as DBA.
4. **Application Verification:** Configure `TEST_DB_NAME`, `TEST_DB_USER`, and `TEST_DB_PASSWORD` in the application's untracked environment configuration and run the verification queries.
5. **Test Execution:** After DBA approval and provisioning, run Django tests using `--settings=config.settings_test --keepdb`. The application accepts only `TEST_DB_NAME=test_visionforge_ai` and `TEST_DB_USER=visionforge_test`; `SafeTestRunner` checks identity before migrations.

`SafeTestRunner` also requires the pre-created database (`--keepdb`), uses a temporary media directory, and `settings_test.py` configures a process-local memory cache. Database-independent unit modules use their own isolated Python processes and do not require this PostgreSQL provisioning.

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

-- 3. Restrict database-level privileges to the test role.
--    This explicitly revokes PUBLIC CONNECT, CREATE, and TEMP.
REVOKE CONNECT, CREATE, TEMP ON DATABASE test_visionforge_ai FROM PUBLIC;
GRANT CONNECT, TEMP ON DATABASE test_visionforge_ai TO visionforge_test;

-- In a psql session connected to test_visionforge_ai:
\connect test_visionforge_ai
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE, CREATE ON SCHEMA public TO visionforge_test;
```

### `PUBLIC` Schema Privileges

PostgreSQL 15+ commonly grants `PUBLIC` `USAGE` on the `public` schema but not `CREATE`; older clusters may grant both. The explicit `REVOKE CREATE ON SCHEMA public FROM PUBLIC` above makes schema creation private across defaults. The explicit `USAGE, CREATE` grant gives `visionforge_test` the schema rights Django migrations require.

The test role must have no direct or transitive membership, including a `SET ROLE` path, that grants access to the application database or its objects. Verify this during preflight and stop if it is not true.

---

## 3. Application Database Isolation Check (Read-Only)

The provisioning package must not change privileges on `visionforge_ai`. As a DBA, inspect its current ACL and test-role memberships. If the test role can connect to `visionforge_ai`, or can assume another role that can, stop and request separate DBA remediation; do not revoke or rewrite application-database privileges as part of this package.

The recursive membership query uses `pg_auth_members.inherit_option` and `set_option` (available in PostgreSQL 16 and later, including PostgreSQL 18) to inspect inherited and `SET ROLE` paths.

```sql
SELECT datname, datacl,
       has_database_privilege('visionforge_test', datname, 'CONNECT') AS test_role_can_connect
FROM pg_database
WHERE datname = 'visionforge_ai';

WITH RECURSIVE role_paths(role_oid, role_name, role_path, can_set_role, inherits_privileges) AS (
    SELECT r.oid, r.rolname, ARRAY[r.oid]::oid[], TRUE, r.rolinherit
    FROM pg_roles r
    WHERE r.rolname = 'visionforge_test'

    UNION ALL

    SELECT granted.oid,
           granted.rolname,
           rp.role_path || granted.oid,
           rp.can_set_role AND am.set_option,
           rp.inherits_privileges AND am.inherit_option
    FROM role_paths rp
    JOIN pg_auth_members am ON am.member = rp.role_oid
    JOIN pg_roles granted ON granted.oid = am.roleid
    WHERE granted.oid <> ALL(rp.role_path)
)
SELECT role_name,
       can_set_role,
       inherits_privileges,
       has_database_privilege(role_oid, 'visionforge_ai', 'CONNECT') AS can_connect_to_app_db
FROM role_paths
WHERE role_name = 'visionforge_test'
   OR can_set_role
   OR inherits_privileges
ORDER BY role_name;
```

---

## 4. Verification Queries (Post-Provisioning)

```sql
SELECT d.datname,
       pg_get_userbyid(d.datdba) AS owner,
       d.datacl,
       has_database_privilege('visionforge_test', 'test_visionforge_ai', 'CONNECT') AS test_conn_test_db,
       has_database_privilege('visionforge_test', 'test_visionforge_ai', 'TEMP') AS test_temp_test_db,
       has_database_privilege('visionforge_test', 'test_visionforge_ai', 'CREATE') AS test_create_test_db,
       EXISTS (
           SELECT 1
           FROM aclexplode(COALESCE(d.datacl, acldefault('d', d.datdba))) AS acl
           WHERE acl.grantee = 0 AND acl.privilege_type IN ('CONNECT', 'TEMP', 'CREATE')
       ) AS public_has_database_privilege
FROM pg_database d
WHERE d.datname = 'test_visionforge_ai'
ORDER BY d.datname;

-- Connect to test_visionforge_ai before checking the public schema:
\connect test_visionforge_ai
SELECT n.nspname, n.nspacl,
       has_schema_privilege('visionforge_test', n.oid, 'USAGE') AS test_role_usage,
       has_schema_privilege('visionforge_test', n.oid, 'CREATE') AS test_role_create,
       EXISTS (
           SELECT 1
           FROM aclexplode(COALESCE(n.nspacl, acldefault('n', n.nspowner))) AS acl
           WHERE acl.grantee = 0 AND acl.privilege_type = 'CREATE'
       ) AS public_can_create
FROM pg_namespace n
WHERE n.nspname = 'public';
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
