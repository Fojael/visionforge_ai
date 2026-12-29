# VisionForge AI Project Status

**Audit date:** 2026-11-30  
**Phase:** 3.1 — Authentication and User Profile API complete  
**Scope:** Phase 0 audit, Phase 1 backend foundation, Phase 2 database implementation and remediation, and Phase 3.1 authentication/profile APIs.

## Executive summary

The project now has a remediated PostgreSQL data model and a production-oriented authentication/profile API using JWT access and rotating refresh tokens. All 64 backend tests pass. The SimpleJWT blacklist migrations were applied only to `visionforge_ai`; rollback-only tests left no user, project, or token rows.

Git was initialized at the workspace root without staging or committing files. The frontend and desktop application, domain-specific Django apps, and remaining product features have not been implemented.

## Existing structure

- `backend/`: Django project with `manage.py`, the `config` package, and the new `api` app.
- `frontend/`, `desktop/`, `data/`, `models/`, `outputs/`, `docs/`, and `scripts/`: directories exist; they contained no files at audit time.
- `.env`: present. Its values were not recorded in this report.
- `.gitignore`: present.
- `.vscode/settings.json`: sets `python.terminal.useEnvFile` to `true`.
- `requirements.txt`: added with exact versions of the packages already installed in the project virtual environment.
- No `pyproject.toml`, `package.json`, lockfile, or `.env.example` was found.

## Verified environment

| Component | Observed status |
| --- | --- |
| Project virtual environment | `.venv\Scripts\python.exe`, Python 3.13.6 |
| Django | 5.2.19 |
| Django REST Framework | 3.16.1 |
| Psycopg | 3.3.9 |
| python-dotenv | 1.2.4 |
| PostgreSQL client | `psql` 18.4 |
| PostgreSQL connection | Django connected to the configured PostgreSQL backend; `SELECT 1` succeeded |
| FFmpeg / FFprobe | Both available on `PATH`, version 9.1 |
| Django system check | `manage.py check --database default` passed with no issues |
| Git | Repository initialized at workspace root; no files staged or committed |

The machine specifications in the project brief were treated as user-provided; they were not independently measured.

## Backend and configuration findings

- `backend/config/settings.py` loads the root `.env` using `python-dotenv`.
- `DJANGO_SECRET_KEY` and the database name, user, and password are required; missing values raise `ImproperlyConfigured`.
- `DEBUG` defaults to false. `ALLOWED_HOSTS` defaults to localhost and loopback.
- PostgreSQL is configured as the default database, with a 60-second persistent-connection lifetime.
- Django's built-in apps, `rest_framework`, and `api.apps.ApiConfig` are registered.
- `backend/config/urls.py` routes `/api/v1/` to the API app while retaining the existing Django admin route.
- Django REST Framework defaults to JWT and session authentication with `IsAuthenticated` permissions. Only health, registration, login, and token refresh are public; authentication endpoints use scoped throttles.
- `GET /api/v1/health/` returns `{"status": "ok"}`; unsupported methods are rejected.
- No custom structured logging, upload validation, media settings, or deployment security settings have been configured.
- The `.gitignore` excludes `.env`, the virtual environment, generated media/model/data contents, and `.vscode`; it allows `.env.example` and `.gitkeep` files, but neither an example environment file nor directory placeholders were present. Git confirmed `.env` is ignored.

## Database and migration state after Phase 1

A read-only `SELECT 1` through Django succeeded against the configured PostgreSQL connection and is covered by an automated test. At the end of Phase 1, the tests used standard `unittest.TestCase` classes, so Django did not create a test database. No migrations had been applied at that point.

## Phase 1 verification

- `manage.py check`: passed with no issues.
- `manage.py test api`: passed; 3 tests run.
- `python -m pip check`: passed with no broken requirements.
- Pylance syntax checks: no syntax errors in the changed Python files.
- The migration plan remains unapplied after testing.

## Phase 1 files created or modified

- Created `requirements.txt`.
- Created the `backend/api/` app scaffold: `__init__.py`, `admin.py`, `apps.py`, `models.py`, and `migrations/__init__.py`.
- Created `backend/api/urls.py`, `backend/api/views.py`, and `backend/api/tests.py`.
- Modified `backend/config/settings.py` and `backend/config/urls.py`.
- Updated `docs/PROJECT_STATUS.md`.
- Initialized Git metadata in `.git/`; no files were staged or committed.

## Missing components

- Safe `.env.example` template (the existing `.env` remains unchanged).
- Structured logging and deployment security settings.
- Application data models and a reviewed project migration plan.
- Project, storyboard, media, generation, and rendering APIs.
- React/Vite frontend and Tauri desktop application.
- AI provider interfaces and mock providers.
- Video-processing services and task orchestration.

## Recommended next step

Phase 3.1 is complete. Wait for approval before starting Phase 3.2. The existing `.env` remains unchanged. No Celery, Redis, Docker, ComfyUI, PyTorch, or AI models were installed.

## Phase 2 — Database Architecture

### Implemented Django applications and models

- **Accounts:** `accounts.User` is the UUID-based `AUTH_USER_MODEL`; `UserProfile` stores versioned preferences. Email addresses are trimmed and Unicode-casefolded before persistence and authentication. Django password hashing, groups, permissions, and sessions remain enabled. A case-insensitive database uniqueness constraint supplements the required unique `USERNAME_FIELD`.
- **Projects:** `VideoProject`, `Storyboard`, `Scene`, and immutable `PromptRevision` support multiple projects per owner, ordered scenes, storyboard revisions, scoped prompts, and versioned JSON configuration.
- **Generation:** `PipelineJob` is shared by generation and render work; `GenerationJob` captures mode, prompt, provider deployment, settings, and execution snapshots; `RenderJob` captures render settings. `JobEvent` and `GenerationHistory` are append-only; `ComputeUsage` stores separate estimates and actuals.
- **Assets:** `MediaAsset`, `SceneAsset`, `GeneratedClip`, `AudioAsset`, `SubtitleTrack`, `SubtitleCue`, `ExportedVideo`, and `AssetDeletionRequest` model uploaded/generated media, audio, captions, exports, and storage deletion work.
- **Inference:** `AIProvider`, `AIModel`, `ModelVersion`, `ProviderModel`, and `ComputeResource` store provider execution/cost policy, model licensing and capability metadata, deployments, and local/remote hardware metadata.

### Relationships, constraints, and deletion policy

- Project ownership is protected from accidental hard account deletion; accounts must go through anonymization. Anonymization disables login, removes the profile and permissions, replaces identifying account fields, and starts the configured project-retention period.
- Projects own storyboards, prompts, jobs, subtitle tracks, and media metadata. Storyboards own ordered scenes. Scene-asset links and generated clips validate that every referenced object belongs to the same project.
- Generation/render details are one-to-one with pipeline jobs. Generation jobs protect prompt and provider references and reject changes to execution configuration after a job starts. Retries create linked jobs and require fresh explicit consent for paid execution.
- Database constraints enforce unique project slugs per owner, scene positions, storyboard/prompt revisions, idempotency keys, selected scene takes, subtitle cue ordering/timing, export variants, and positive sizes/durations/progress values.
- UUID primary keys are used for user-facing/domain records; append-only job events use bigint keys. Model timestamps are Django-managed and timezone-aware.
- Direct project deletion is blocked unless the project has passed retention. Expired-project cleanup queues storage keys in an outbox before deleting database metadata.

### State transitions and execution/cost safeguards

Pipeline states are `queued`, `validating`, `running`, `retry_wait`, `cancel_requested`, `succeeded`, `failed`, and `cancelled`. Allowed transitions are:

| From | To |
| --- | --- |
| queued | validating, cancelled |
| validating | running, retry_wait, failed, cancelled |
| running | retry_wait, cancel_requested, succeeded, failed |
| retry_wait | queued, cancelled, failed |
| cancel_requested | cancelled, succeeded, failed |
| succeeded, failed, cancelled | none |

Failed jobs can be retried as new jobs linked by `retry_of`; paid retries require a new explicit boolean consent. Local providers are no-cost. Hosted free providers require declared quotas, terms, and verification within 90 days. Paid providers require opt-in; providers with unknown cost remain disabled. Provider credential fields are not stored, endpoint URLs reject embedded credentials/query strings, and log/config validators reject credential-like keys and values.

Generation settings, prompt revisions, model versions, provider deployments, cost policy, terms/quota snapshots, and render settings are persisted so job records retain the configuration used at request time.

### Media storage and retention

Media bytes are stored through Django's storage abstraction, not in PostgreSQL. `MediaAsset.file` stores a relative opaque storage key; the default backend uses the configured local media directory. Uploads are size/type-extension checked, quarantined, and not attachable until verification. FFprobe verifies media structure and detected format; subtitle verification checks UTF-8 and SRT/VTT structure. Deletion uses an outbox so database metadata and file removal can be retried safely.

The `process_asset_retention` management command purges expired projects and processes due storage-deletion requests. It is not scheduled automatically because Celery/Redis have not been approved or installed.

### Migration and database safety

The database was confirmed as `visionforge_ai`, with no existing tables, before the initial migration plan was applied. All application migrations were run with `--database default`; no other PostgreSQL database was selected or modified.

Created and applied:

- `accounts/migrations/0001_initial.py`
- `projects/migrations/0001_initial.py`
- `inference/migrations/0001_initial.py`
- `generation/migrations/0001_initial.py`
- `generation/migrations/0002_alter_generationjob_settings_snapshot_and_more.py`
- `assets/migrations/0001_initial.py`

The standard Django `contenttypes`, `auth`, `admin`, and `sessions` migrations were also applied to `visionforge_ai`. `migrate --check` reports no unapplied migrations, and `makemigrations --check --dry-run` reports no model changes. Database verification after testing confirmed the current database is still `visionforge_ai`, both user and project row counts are zero, and no `test_visionforge_ai` database exists.

### Phase 2 verification

- `manage.py check`: passed.
- `manage.py migrate --check --database default`: passed.
- `manage.py makemigrations --check --dry-run`: passed with no changes.
- `manage.py test accounts projects inference generation assets api`: **35 tests passed**. The explicitly labeled command is needed from the repository root because app tests are under `backend/`.
- `python -m pip check`: passed; no broken requirements.
- Pylance workspace diagnostics: no errors; remaining informational unused-import/unused-parameter warnings are in scaffold or override signatures.
- Test strategy: rollback-only transactions against the dedicated database because the application role cannot create a test database. Post-test row counts confirmed test data was rolled back.

### Limitations and remaining work

- No antivirus scanner is installed; FFprobe and subtitle checks validate structure/type, not malware.
- The default filesystem storage is configured; no object-storage provider is configured.
- The retention command must be invoked manually or scheduled by the operator.
- No live inference adapters, provider credentials, external services, or AI models have been installed or integrated.
- APIs for the new domain models have not been implemented; that work belongs to later phases.

### Phase 2 files created or modified

- Custom authentication and profiles: `backend/accounts/models.py`, `managers.py`, `forms.py`, `admin.py`, `services.py`, and `tests.py`.
- Shared validation/testing: `backend/common/models.py`, `testing.py`.
- Project schema and ownership: `backend/projects/models.py`, `validators.py`, `services.py`, and `tests.py`.
- Provider/compute schema: `backend/inference/models.py` and `tests.py`.
- Job/history/usage schema: `backend/generation/models.py`, `services.py`, and `tests.py`.
- Media lifecycle: `backend/assets/models.py`, `services.py`, `tests.py`, and `management/commands/process_asset_retention.py`.
- Configuration: `backend/config/settings.py`.
- Migrations: the six files listed above, plus each app's migration package initializer.
- Standard app scaffolding created for `accounts`, `projects`, `inference`, `generation`, and `assets`: each app has `__init__.py`, `admin.py`, `apps.py`, `views.py`, and `migrations/__init__.py`. `backend/common/` also has `__init__.py`.
- Documentation: `docs/PROJECT_STATUS.md`.

## Phase 2.2 — Integrity and Security Remediation

All eight Phase 2.1 Database Audit findings are **fully resolved** within the Phase 2 architecture and documented security assumptions.

### Finding-by-finding resolution

1. **Finding 1 — Retry idempotency:**
   - Added partial unique constraint `pipeline_retry_of_uniq` on `PipelineJob.retry_of` (`retry_of IS NOT NULL`), guaranteeing at most one direct retry job per failed job while preserving multi-step retry chains (`job -> retry_1 -> retry_2`).
   - Centralized retry logic in `generation.services.retry_job()` (with `PipelineJob.retry()` delegating to it) under `transaction.atomic()` and `select_for_update()` on the source job, assigning a deterministic idempotency key (`retry:{source.pk}` when none is provided), handling `IntegrityError`, rechecking provider availability and paid-usage consent, and returning the existing retry on repeated calls with matching idempotency keys while rejecting mismatched keys.
2. **Finding 2 — Job lifecycle integrity:**
   - Centralized job status transitions and progress updates in `generation.services.transition_job_status()` and `generation.services.update_job_progress()` (`PipelineJob.transition_to()` and `PipelineJob.update_progress()` delegate to these services).
   - Protected `PipelineJob.save()` with a `ContextVar` guard (`_LIFECYCLE_SERVICE_ACTIVE`) so direct saves cannot modify lifecycle fields (`status`, `progress`, `started_at`, `completed_at`, `attempt_count`, `error_code`, `error_message`) or create jobs outside `queued` state with `progress=0`.
   - Added `PipelineJobQuerySet` (via `ProtectedWriteQuerySet`) blocking bulk `update()`/`bulk_update()` on lifecycle and ownership fields.
   - Added database `CheckConstraint`s: `pipeline_job_status_valid_ck`, `pipeline_job_type_valid_ck`, `pipeline_job_running_started_ck`, and `pipeline_job_succeeded_progress_ck`.
3. **Finding 3 — Project retention and upload/purge race:**
   - Added `CheckConstraint` `project_retention_after_delete_ck` (`retention_until IS NULL OR retention_until >= deleted_at`) and matching `VideoProject.clean()` / `VideoProjectQuerySet.update()` validation.
   - Added `VideoProjectQuerySet.delete(allow_purge=False)` so QuerySet `.delete()` cannot bypass `VideoProject.delete()` retention checks.
   - Wrapped `create_quarantined_upload()` in `transaction.atomic()` with `VideoProject.objects.select_for_update()`, rejecting soft-deleted or expired projects before touching storage and cleaning up any stored file if `MediaAsset.save()` fails.
4. **Finding 4 — Ownership and cross-project integrity:**
   - Added `created_by` owner checks in `Storyboard.clean()` and `PromptRevision.clean()`.
   - Added `ProtectedWriteQuerySet` subclasses across `projects`, `generation`, and `assets` models to block bulk `update()` and validate `bulk_create()`/`bulk_update()` on ownership and cross-project foreign-key fields.
   -Note: Cross-table ownership/project matching rules are enforced in Python model/service/QuerySet layers rather than PostgreSQL composite foreign keys.
5. **Finding 5 — Verified media requirements:**
   - Added shared `validate_verified_asset()` and enforced `MediaAsset.Status.READY` consistently across `SceneAsset`, `GeneratedClip`, `AudioAsset`, `SubtitleTrack` (when `sidecar_asset` is set), and `ExportedVideo`.
   - Updated `save()` on all five models to lock the referenced `MediaAsset` with `select_for_update()` inside `transaction.atomic()` before `full_clean()`, and added `attach_scene_asset()` and `attach_subtitle_sidecar()` service paths.
6. **Finding 6 — Paid-provider consent at dispatch:**
   - Added `_evaluate_dispatch_policy()` in `transition_job_status()` to recheck `deployment.is_enabled`, `model_version.is_active`, `provider.permits_execution(...)`, and `paid_usage_authorized_at` immediately before entering `validating` or `running`.
   - Added `revoke_paid_usage_consent()` for pre-execution consent revocation and recorded auditable `JobEvent` entries (`policy_decision: "allowed"` on `status_changed`, and committed `dispatch_blocked` events when rejected).
7. **Finding 7 — Prompt revision immutability:**
   - Blocked `PromptRevision.delete()`, `PromptRevisionQuerySet.update()`, `bulk_update()`, and `delete()`.
   - Added PostgreSQL trigger `projects_promptrevision_immutable_trg` (`BEFORE UPDATE OR DELETE` on `projects_promptrevision`) blocking all `UPDATE`s and blocking `DELETE`s unless the parent `VideoProject` is soft-deleted and past `retention_until` (allowing `purge_expired_project()`).
   - Added `projects.services.create_prompt_revision()` to create new revisions safely.
8. **Finding 8 — Retry-safe media deletion:**
   - Updated `process_asset_deletion()` to catch any `Exception` during storage deletion (marking `AssetDeletionRequest.status = FAILED`), verify `not storage.exists(storage_key)` before marking `COMPLETED`, and update `MediaAsset` to `DELETED` atomically with completion.
   - Updated `process_due_asset_deletions()` to continue processing remaining due requests when one fails and return the count of completed requests.
   - Documented storage idempotency: Django's `FileSystemStorage` and `InMemoryStorage` `delete()` methods are idempotent when a file is already missing.

### New constraints and migrations

- `projects/migrations/0002_videoproject_project_retention_after_delete_ck.py`:
  - `project_retention_after_delete_ck` (`CHECK` constraint on `projects_videoproject`)
  - `projects_promptrevision_immutability_guard()` and `projects_promptrevision_immutable_trg` (`BEFORE UPDATE OR DELETE` trigger on `projects_promptrevision`)
- `generation/migrations/0003_pipelinejob_pipeline_retry_of_uniq_and_more.py`:
  - `pipeline_retry_of_uniq` (partial `UNIQUE` index on `generation_pipelinejob.retry_of_id`)
  - `pipeline_job_status_valid_ck`, `pipeline_job_type_valid_ck`, `pipeline_job_running_started_ck`, `pipeline_job_succeeded_progress_ck` (`CHECK` constraints on `generation_pipelinejob`)

### Phase 2.2 verification

- `manage.py check --database default`: passed with 0 issues.
- `manage.py migrate --check --database default`: passed with no unapplied migrations.
- `manage.py makemigrations --check --dry-run`: passed with no pending model changes.
- `python -m pip check`: passed with no broken requirements.
- `manage.py test accounts projects inference generation assets api`: **46 tests passed** (35 existing + 11 new regression tests covering all 8 findings, using `InMemoryStorage` and rollback-only transactions).
- Database verification: active database confirmed as `visionforge_ai`, `User.objects.count() == 0`, `VideoProject.objects.count() == 0`.

### Remaining limitations and security assumptions

- **Privileged database bypasses:** A PostgreSQL superuser or table owner executing raw SQL with `ALTER TABLE ... DISABLE TRIGGER` / `DROP TRIGGER`, or executing direct `UPDATE`/`DELETE` on `generation_pipelinejob` outside the Django application, can bypass Python/trigger guards.
- **Cross-project integrity scope:** Cross-table project and owner matching is enforced in Python (`clean()`, `save()`, services, and `ProtectedWriteQuerySet`), not via PostgreSQL composite foreign keys; raw SQL or `Model.objects.raw()` / `cursor.execute()` is outside ORM enforcement.
- **Storage backend assumption:** Future object-storage backends configured via `DJANGO_STORAGE_BACKEND` must preserve idempotent `delete()` semantics for missing keys and accurate `exists()` checks.

## Phase 3.1 — Authentication and User Profile API

### Authentication architecture

- Uses the existing UUID-based `accounts.User`, normalized email manager, and `UserProfile`; no models were recreated.
- Adds `djangorestframework-simplejwt==5.5.1` and its pinned dependency `PyJWT==2.15.1`. The selected SimpleJWT release declares compatibility with Django 5.2, DRF 3.16, and Python 3.13.
- JWTs use the Django secret key for HS256 signing, `Bearer` headers, 10-minute access tokens, and 7-day refresh tokens. Refresh rotation and blacklist-on-rotation are enabled.
- The blacklist app stores refresh-token records in its own outstanding-token table; tokens are not stored in profile fields. Logout blacklists a refresh token only when its signed user ID matches the authenticated account. Repeated logout of an already-blacklisted, unexpired token is idempotent.
- Session authentication remains enabled for compatibility. Default permissions remain `IsAuthenticated`; public endpoints explicitly opt into `AllowAny`.
- Registration and login are scoped to 5 requests/hour and 10 requests/minute, respectively. Refresh is scoped to 30 requests/minute. These limits use Django's configured cache; the default local-memory cache is process-local, so a shared cache is needed for coordinated throttling across multiple workers.
- Registration runs atomically, normalizes email with the existing manager, invokes Django password validators, hashes passwords through `create_user()`, and creates the related profile. Registration input rejects unknown and privilege-bearing fields.
- Current-user and profile responses use explicit safe fields. Profile updates allow only `display_name`, `locale`, `timezone`, and versioned `preferences`; email, identity, account state, staff, superuser, groups, and permissions are not writable.
- No email verification or social login is implemented. No provider credentials or `.env` values are exposed.

### Endpoints

| Method | Endpoint | Access |
| --- | --- | --- |
| `GET` | `/api/v1/health/` | Public |
| `POST` | `/api/v1/auth/register/` | Public, throttled |
| `POST` | `/api/v1/auth/login/` | Public, throttled |
| `POST` | `/api/v1/auth/token/refresh/` | Public, throttled |
| `POST` | `/api/v1/auth/logout/` | Authenticated |
| `GET` | `/api/v1/auth/me/` | Authenticated |
| `GET`, `PATCH` | `/api/v1/accounts/profile/` | Authenticated, own profile only |

### Migration and verification

- No application model migration was created.
- Applied the 12 `rest_framework_simplejwt.token_blacklist` migrations to `visionforge_ai` after inspecting their plan, dependencies, and generated SQL. The initial data migration operated on a newly created, empty outstanding-token table.
- `manage.py check --database default`: passed.
- `manage.py migrate --check --database default`: passed.
- `manage.py makemigrations --check --dry-run`: passed with no changes.
- `python -m pip check`: passed.
- `manage.py test accounts.tests api.tests`: 27 tests passed.
- `manage.py test accounts projects inference generation assets api`: **64 tests passed**.
- The tests use the established rollback-only `DatabaseTestCase`; no separate test database was created. Final read-only checks confirmed the database is `visionforge_ai` and user, project, outstanding-token, and blacklisted-token row counts are all zero.
- Health endpoint behavior is covered in the focused API tests.

### Phase 3.1 files created or modified

- Modified `requirements.txt`, `backend/config/settings.py`, `backend/api/urls.py`, `backend/accounts/services.py`, `backend/accounts/tests.py`, and `backend/accounts/views.py`.
- Created `backend/accounts/serializers.py`, `backend/accounts/auth_urls.py`, and `backend/accounts/urls.py`.
- Updated `docs/PROJECT_STATUS.md`.
- No files were staged or committed.

### Remaining limitations

- Refresh tokens are stored by SimpleJWT's blacklist app for revocation; schedule Django's `flushexpiredtokens` management command to remove expired outstanding-token records.
- Access tokens remain usable until their 10-minute expiry after logout; logout revokes the associated refresh token.
- The default cache is process-local. Configure a shared cache before running multiple API workers if throttling must be coordinated across workers.
- No email verification, password-reset flow, frontend token storage, or Phase 3.2 domain API has been implemented.

## Phase 3.2 — Video Project CRUD APIs

### Implemented endpoints

| Method | Endpoint | Access |
| --- | --- | --- |
| `GET`, `POST` | `/api/v1/projects/` | Authenticated, owner-scoped |
| `GET`, `PATCH`, `DELETE` | `/api/v1/projects/{uuid}/` | Authenticated, owner-scoped (`404` for non-owned/nonexistent/soft-deleted) |

### Design and lifecycle safeguards

- **Serializers:** `VideoProjectSerializer` exposes safe read-only fields (`id`, `title`, `slug`, `description`, `status`, `settings`, `created_at`, `updated_at`) without leaking `owner`, `deleted_at`, `retention_until`, or `settings_schema_version`. `VideoProjectWriteSerializer` uses `StrictProjectFieldsMixin` to restrict writable fields to `title`, `slug`, `description`, `status`, and `settings` (rejecting protected or unknown fields with HTTP `400`).
- **Ownership & pagination:** `ProjectListCreateView` assigns `owner=request.user` server-side, filters `owner=request.user, deleted_at__isnull=True`, orders deterministically by `("-updated_at", "-created_at", "id")`, and paginates via `ProjectPagination` (`page_size=20`, `max_page_size=100`).
- **Deletion:** `DELETE /api/v1/projects/{uuid}/` delegates to `projects.services.soft_delete_project()` inside `transaction.atomic()` with `select_for_update()`, returning `204 No Content` and preserving Phase 2 retention/purge workflows. `PUT` is not enabled (`405`).
- **Model & migration status:** No models or migrations were modified.

### Verification

- `manage.py test projects.tests`: **15 tests passed**.
- `manage.py test accounts projects inference generation assets api`: **75 tests passed**.
- `manage.py check --database default`, `migrate --check --database default`, `makemigrations --check --dry-run`, and `pip check`: all passed.
- Active database confirmed as `visionforge_ai`; `users = 0`, `projects = 0`.

## Phase 3.4 — Prompt Revision APIs

### Implemented endpoints

| Method | Endpoint | Access |
| --- | --- | --- |
| `GET`, `POST` | `/api/v1/scenes/{scene_uuid}/prompts/` | Authenticated, owner-scoped |
| `GET` | `/api/v1/prompts/{prompt_uuid}/` | Authenticated, owner-scoped |

No current-prompt endpoint is implemented because `PromptRevision` has no unambiguous current-revision pointer or flag. A current revision must not be inferred from arbitrary ordering.

### Design and safeguards

- `PromptRevision` remains the immutable revision model. It is owned through `project` and optionally linked to `scene`; revisions are positive integers.
- `create_prompt_revision()` remains the creation service. It locks the project, rejects deleted projects and mismatched scenes, assigns the next revision server-side, and preserves the database unique constraint `(project, scene, revision)`.
- Prompt API write serializers explicitly allow `positive_text`, `negative_text`, and `parameters` only. `parameters_schema_version`, revision, IDs, ownership, timestamps, project, and scene fields are read-only or rejected.
- Existing `validate_prompt_parameters()` logic is reused for version 1 parameters.
- Scene ownership and soft-deleted project checks are enforced before creation and retrieval.
- Creation also rejects archived projects and storyboards that are not `DRAFT`; retrieval remains read-only for historical revisions.
- No PATCH or DELETE route is exposed for either revision collections or individual revisions. Existing ORM/queryset/database trigger immutability remains effective.
- There is no model or migration change in this checkpoint.

### Verification

- Focused `projects.tests.PromptRevisionAPITests`: **5 tests passed**.
- Full backend suite: **83 tests passed**.
- `manage.py check --database default`: passed.
- `manage.py migrate --check --database default`: passed.
- `manage.py makemigrations --check --dry-run`: passed with no pending model changes.
- `pip check`: passed.
- Active database: `visionforge_ai`; read-only counts: `users = 0`, `projects = 0`, `prompt revisions = 0`.

## Phase 3.5.5.4 — Local neural image generation

The local `local_stable_diffusion_cpp` provider adapter runs the stable-diffusion.cpp CLI and returns generated PNG bytes to the existing durable asset pipeline. The FFmpeg preview adapter remains separate. Cloud providers are not selected as a fallback.

The approved CPU runtime and model are installed outside the repository at `D:\VisionForgeAI\runtime\stable-diffusion.cpp\master-1352-400a530\sd-cli.exe` and `D:\VisionForgeAI\models\sdxs-512-tinySDdistilled_Q8_0.gguf`. `STABLE_DIFFUSION_CPP_BINARY` and `STABLE_DIFFUSION_CPP_MODEL` provide explicit configurable paths and preserve environment overrides. The Windows CPU archive SHA-256 is `3e33a8c40f7527dcf2a9e0942f44df200529badc1ba7e747c3bc023dcd7e4be0`; the model is 682,847,200 bytes with SHA-256 `409ab23582ee074c6b9d5395784fc0741b0599fb9d138686c69087c71678eb6a`. Use 512x512, one step, and guidance scale 1 for this model. The default generation cap is 512 pixels and four steps; a deployment can raise the dimension cap up to 1024 and steps up to 50. `STABLE_DIFFUSION_CPP_BACKEND` defaults to CPU and also accepts `cuda0` or `vulkan0`; `STABLE_DIFFUSION_CPP_TIMEOUT_SECONDS` sets the subprocess timeout.

The Windows CPU prebuilt reports commit `400a530`. A real 512x512, one-step CPU generation completed in 27.12 seconds and produced `D:\VisionForgeAI\outputs\visionforge-phase-3.5.5.4-smoke.png` (650,943 bytes); PNG chunks, CRCs, decompressed image data, and nonzero dimensions were verified. Windows process counters reported a 713.7 MiB peak working set and 941.0 MiB sampled maximum private usage. This validates the adapter and local runtime/model, not database-backed worker persistence; PostgreSQL was not accessed.

## Phase 3.5.5.5 — Local runtime diagnostics and operational readiness

`inference.local_image_runtime` provides reusable configuration validation, runtime/model accessibility checks, a non-generative CLI compatibility probe, typed runtime/timeout/output errors, and PNG structure/data validation. Runtime readiness requires an accessible Windows executable, an accessible nonempty model (and a valid GGUF header for `.gguf` files), valid configured backend/limits, and the CLI options used by the adapter. Diagnostics return safe reason codes such as `runtime_unavailable`, `model_unavailable`, `incompatible_cli`, `runtime_timeout`, `runtime_process_failure`, and `invalid_configuration`; public reasons do not include configured absolute paths.

Provider deployment discovery now includes a cached per-serialization availability result and an `availability_code`. The local neural adapter is selected only for image-generation work; FFmpeg remains limited to its separate preview/video tasks. The worker preserves its existing lifecycle, cancellation, correlation/idempotency recovery, and durable asset publication path; structured local runtime failures now retain their specific error codes. Ordinary startup and health checks do not run the diagnostic or generate images.

From `backend\`, run the database-free, non-generative diagnostic:

```powershell
python manage.py diagnose_local_image_runtime
```

It checks the explicitly configured executable/model and invokes only `sd-cli.exe --help`; it does not load model weights, query the database, or generate an image. To deliberately generate exactly one CPU smoke-test image (512x512 by default, capped by the configured maximum) and save it to a new file, pass both a prompt and a path that does not already exist:

```powershell
python manage.py diagnose_local_image_runtime --smoke-test --prompt "A quiet forest at dawn" --output "D:\VisionForgeAI\outputs\phase-3.5.5.5-smoke.png"
```

The smoke-test path refuses to overwrite an existing output and runs only when the configured backend is `cpu`. Runtime and model locations remain configurable with `STABLE_DIFFUSION_CPP_BINARY` and `STABLE_DIFFUSION_CPP_MODEL`; backend and resource bounds use `STABLE_DIFFUSION_CPP_BACKEND`, `STABLE_DIFFUSION_CPP_MAX_DIMENSION`, `STABLE_DIFFUSION_CPP_MAX_STEPS`, and `STABLE_DIFFUSION_CPP_TIMEOUT_SECONDS`. Keep the backend set to `cpu` for the validated setup. GPU inference has not been validated.

The single observed CPU generation took approximately 27 seconds and sampled maximum private memory was approximately 941 MiB (peak working set approximately 714 MiB). These are observations from one run, not performance or memory guarantees. No Phase 3.5.5.5 smoke test or database-backed worker-to-asset workflow is claimed as verified unless separately executed; PostgreSQL provisioning/access and tests remain outside this phase's validation boundary.

## Phase 3.5.5.6 — Worker-to-output integration status

Image-generation jobs now validate local provider/deployment readiness, invoke the Stable Diffusion.cpp adapter, validate PNG structure and dimensions before persistence, and persist through the existing asset publication lifecycle. The worker creates the corresponding `GeneratedClip` and completion history entry and only transitions the job to success after publication. Recovery reuses correlated assets, avoids duplicate clips, and preserves uncertain files; cancellation is checked before recovery and again under the job lock before committing success. Preview jobs remain separate, unsupported job types fail explicitly, and there is no cloud fallback.

Focused adapter, local-runtime, generation-workflow, and asset-publication tests passed (31 total) in isolated processes, including mocked recovery and cancellation cases. Python compilation and `git diff --check` passed. These checks do not exercise a live database or prove the complete worker-to-asset workflow against PostgreSQL; no PostgreSQL connection, migration application, or real image generation was performed in this phase. The `GenerationHistory.Action.COMPLETED` choice was added for the worker's completion event; its migration impact is recorded below.

## Phase 3.5.5.7 — Integration readiness

`GenerationHistory.Action.COMPLETED` is stored in the `GenerationHistory.action` `CharField(choices=...)`. Its addition changes Django migration state, so migration `0004_alter_generationhistory_action` updates the recorded choices; it does not change the column type or data. Historical migrations remain unchanged, and the new migration has not been applied.

The worker's claim transaction ends before provider checks and inference; `execute_generation_job()` rejects entry inside a caller-owned atomic block. Asset verification/publication runs after inference, and the job row is locked before the clip/history/success commit. Accepted cancellation prevents success and leaves a published asset for later reconciliation/cleanup. Correlation keys, unique constraints, and deterministic storage keys support retry recovery without duplicate asset rows, storage writes for an already-staged blob, or clips. A completed orphaned staging blob from a hard crash before its asset row commits is reused on retry; an incomplete/corrupt blob is retained and verification fails rather than overwriting or deleting uncertain data. These boundaries were reviewed in code and exercised with mocks, not against PostgreSQL.

The four focused, database-independent unittest modules intentionally run in separate Python processes: the adapter/runtime modules configure minimal Django settings, while the generation/asset modules initialize the project app registry. Importing the minimal-settings modules first leaves the app registry uninstalled and makes subsequent model imports fail. Keep each module isolated rather than forcing production settings or a database test runner into these unit tests. PostgreSQL tests remain a separate workflow through `config.settings_test`, `--keepdb`, and `common.testing.SafeTestRunner`.

The isolated PostgreSQL provisioning package is documented in [DBA_TEST_DB_PROVISIONING.md](./DBA_TEST_DB_PROVISIONING.md). It requires exactly `test_visionforge_ai` and `visionforge_test`, denies `PUBLIC` database access and schema creation within the test database, and requires a read-only check that the test role has no application-database access or role-membership path. It does not instruct the DBA to alter `visionforge_ai`. `config/testing.py` is not present; the active fail-closed runner is `common/testing.py`.

The generation migration state was checked with Django's `MigrationAutodetector` and `MigrationLoader(None)`, which reported no pending generation migration changes without opening a database connection.

## Phase 3.5.6 — Story-to-scene planning foundation

Added an authenticated, project-owner endpoint at `POST /api/v1/projects/{project_id}/scene-plan/`. It accepts `story_text` with optional `scene_count` and `target_duration_seconds`, and returns an ordered JSON plan without writing a storyboard, scenes, or any database rows.

`projects.story_planning` defines typed request, character-reference, scene, and plan schemas. The deterministic planner preserves each source excerpt exactly and in order, groups by paragraph or sentence/clause boundaries, extracts quoted dialogue, and derives narration, location, atmosphere cues, and image prompts without adding story events. Character recognition is heuristic; stable source evidence and explicit uncertainty metadata avoid asserting uncertain pronoun references as present characters. User counts and durations have no fixed configured upper bound; requests that cannot be represented by the story's words and natural boundaries are rejected. Default duration is estimated at 150 words per minute.

The service accepts an injectable `LocalScenePlanner` protocol. An unavailable local planner uses the deterministic planner; other planner failures are surfaced and never trigger a cloud fallback. File-source adapters are not implemented; future PDF, EPUB, CBZ/CBR, or other importers should normalize extracted content to `story_text`.

Sixteen database-independent service tests and five API tests with project/database access mocked passed in isolated processes. No migrations, PostgreSQL access, narration, animation, or image generation were performed. The plan is currently an API response only; persisting it as a storyboard with the additional structured fields is the next implementation step.

## Phase 3.5.7 — Story understanding and character consistency

Extended the deterministic planner with stable, name-derived character IDs; explicit alias, description, relationship, and source-evidence fields; and dialogue-attribution records that distinguish explicit, uncertain, and unattributed speakers. Location-like phrases and common sentence-opening terms are filtered from the character registry. Pronouns without reliable named attribution are reported as uncertain and are not promoted to confirmed scene presence.

Default scene grouping now keeps adjacent actions and dialogue together unless paragraph, narrative-transition, time, or location cues indicate a scene change. Location, time, atmosphere, and previously identified characters can be carried as explicitly marked continuity context. Visual prompts use source-backed character details and flag unresolved references rather than inventing scene facts. Requested durations remain uncapped by an application-level maximum and are apportioned using word count, action, dialogue, character, and atmosphere cues.

The `LocalScenePlanner` protocol remains the future local-language-model seam. Its structured output is checked against source excerpts, stable IDs, scene ordering, references, and duration totals; unavailable or invalid output falls back deterministically with a reported fallback reason. Other execution failures remain explicit, and no cloud provider is used.

The deterministic planner and local-planner seam remain in place. The database-independent planner, ingestion, persistence-helper, API, asset-document, and visual-bible suites currently pass 45 focused tests. Forty-one changed Python files compiled, Pylance reported no errors in the new/changed project paths (only informational unused-argument/import notices), and `git diff --check` passed. No PostgreSQL connection or migration application occurred.

## Phase 3.5.8 — Persistent storyboard foundation

Extended the existing `Storyboard` and `Scene` models rather than creating duplicate core records. Added persistent character references, scene-character links, dialogue segments, scene continuity, and immutable storyboard-version snapshots. Story planning can now create an ordered persisted storyboard, including source excerpts, prompts, duration, stable planner character IDs, dialogue attribution, continuity cues, approval/generation states, and a safe source reference.

Storyboard creation accepts an `Idempotency-Key`; matching retries return the existing storyboard and mismatched reuse is rejected. Storyboard and scene PATCH operations require an expected storyboard version on the nested project routes. Scene creation/deletion and reordering update version snapshots; ordering validates the complete scene set and avoids unique-position collisions. The new project-owned routes include storyboard retrieval/update, scene update, and scene ordering. Existing storyboard and scene routes remain available.

Project migrations `0003` and `0004` were generated offline, including an initial snapshot backfill for existing storyboards; they have **not** been applied.

## Phase 3.5.9 — Complete story-file ingestion

The existing owner-scoped import endpoint now supports bounded TXT, EPUB, and PDF extraction using the pinned local `pypdf` parser. PDF page/paragraph offsets are retained; malformed and encrypted PDFs are rejected, and pages without extractable text return an explicit OCR-required response without creating a storyboard. CBZ archives are validated without extraction to disk, page paths and images are checked, and supported page images are published through the existing asset lifecycle in natural page order. The original source is also preserved as a verified/published document asset. When comic or scanned-PDF content needs OCR, the response includes source/page asset IDs and provenance and does not create an incomplete storyboard. CBR remains explicitly unsupported because no safe RAR parser is available.

## Phase 3.5.10 — Character and visual bible foundation

Source provenance flows from document extraction into storyboard source references and per-scene continuity records. This phase reuses the existing `CharacterReference` and `SceneContinuity` records; detected locations are stored in the storyboard's versioned `metadata.visual_bible`, while curated object and visual-style references can be submitted through the expected-version storyboard patch. Character references now have an owner-scoped, expected-version patch endpoint for curation, approval, relationships, and linking a published image asset from the same project. Visual-bible locations, objects, and style carry explicit draft/approved/rejected states and remain part of storyboard version snapshots. Character/location extraction is deterministic and evidence-based; object and style references are curated rather than guessed.

## Phase 3.5.11 — Narration and dialogue foundation

Persisted storyboard scenes include suggested narration and attributed dialogue segments, including explicit/uncertain speaker attribution. Narration is editable through the versioned scene patch API; dialogue segments can be replaced through the same expected-version workflow, with speaker IDs validated against characters in the same storyboard. Edits create storyboard-version snapshots. No text-to-speech or audio-generation runtime is implemented.

## Phase 3.5.12 — Local scene image generation pipeline

Image-generation jobs compose the immutable prompt snapshot from scene/source context, approved character profiles, approved scene-relevant Visual Bible references, project art style, and validated scene camera/composition/lighting settings. Unapproved or uncertain character/reference details are excluded. The job response exposes the effective prompt; retries use the stored prompt rather than silently incorporating later Visual Bible edits.

Owner-protected endpoints are available for single-scene generation, ordered batch generation, generated-image history, and image approval/rejection:

- `POST /api/v1/projects/{project_id}/storyboards/{storyboard_id}/scenes/{scene_id}/image-jobs/`
- `POST /api/v1/projects/{project_id}/storyboards/{storyboard_id}/image-jobs/batch/`
- `GET /api/v1/projects/{project_id}/storyboards/{storyboard_id}/scenes/{scene_id}/images/`
- `PATCH /api/v1/projects/{project_id}/storyboards/{storyboard_id}/scenes/{scene_id}/images/{clip_id}/review/`
- `GET /api/v1/inference/local-image/availability/`

Only approved scenes can receive jobs. Per-scene idempotency keys, active-job conflict checks, the existing job cancellation/retry/recovery flow, and durable asset publication are reused. Newly published takes remain pending review; approving a take selects it while retaining earlier takes in history. Render-job creation now requires every scene to have an approved, selected, published image. Batch requests process scenes in story order and reuse the checked local deployment while preserving idempotent replays. No cloud fallback or automatic model download is used; GPU acceleration is not claimed.

Migration `assets.0004_generatedclip_review_state` adds review metadata and backfills previously selected clips as approved. It has **not** been applied. Local runtime/model availability and the full worker-to-database-to-asset publication flow still require controlled verification against the isolated test database. OCR and safe CBR/RAR extraction remain unsupported; TTS/audio generation and final video assembly are not implemented. Phase 3.5.13 has not started.

Database-independent verification passed: 66 focused tests across scene-image API orchestration, generation workflow, adapter/runtime, asset publication, Visual Bible, and storyboard persistence. The tests use mocked inference and database guards; they did not connect to PostgreSQL or generate images. Changed Python files compiled, and `git diff --check` passed. No migration drift check or PostgreSQL-backed verification is claimed.
