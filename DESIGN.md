# Guardarr — v1 technical design

Status: proposed, revision 2 (title-first matching), implementation-ready subject to integration gate | 2026-12-06

## 1. Purpose

Guardarr is a private, single-user, Docker-hosted companion to Sonarr. It provides an alternate manual acquisition-to-import pipeline for releases that Sonarr maps poorly: children's shows with paired segments, anime with incompatible numbering, and identical-title reboots. It is not a download client, indexer, media manager, or replacement for Sonarr. Optimize for the owner's actual Linux/Docker, Sonarr v5 and InfiniDysk 2.x (Rust) environment, not public distribution.

### Goals and non-goals
- Watch completed InfiniDysk jobs whose exact category is `guardarr` (not a Sonarr tag).
- Resolve a target series and one or more episode IDs per video file using episode-title evidence first across the entire Sonarr inventory, with numbering, series names and remembered rules as supporting evidence and explicit user confirmation.
- Present one batch review, including conflicts, before submitting explicit mappings through Sonarr's manual import workflow.
- Let Sonarr perform final import, naming, episode-file association and existing notifications to Silo.
- Preserve InfiniDysk pointers and underlying content. Never overwrite existing episodes in v1.
- No Prowlarr API integration required; no searching, downloading, indexer credentials, LLM, public registration, multiple users, alternate downloaders, Radarr, direct database edits, automatic cleanup, unattended imports or replacing Sonarr's normal pipeline in v1. No external telemetry.

## 2. Architecture

```mermaid
flowchart TD
    P[Prowlarr manual grab] -->|guardarr category| I[InfiniDysk]
    S[Sonarr normal grabs] -->|existing Sonarr category| I
    I -->|normal jobs| S
    I -->|guardarr history and queue| G[Guardarr worker]
    G <-->|series episodes files and candidate metadata| S
    G <--> D[(SQLite)]
    G <--> U[Local review UI]
    G -->|approved explicit episode IDs| M[Sonarr manual import command]
    M --> L[Existing TV library / Silo]
```

No proxy in the normal path. Guardarr must not require changes to Sonarr's automatic completed-download handling. Configure Prowlarr's own InfiniDysk download client with `guardarr` category; create that category in InfiniDysk. Do not assign that category to a Sonarr download client as a shortcut: it could allow Sonarr to auto-import unreviewed files. Existing category names unchanged. Confirm in a test that Sonarr ignores Guardarr jobs.

### Stack
Python 3.12+, FastAPI, HTTPX, RapidFuzz, SQLite (WAL, migrations), Jinja2 + HTMX (locally served), pytest. One container and one worker process. Async network I/O, bounded concurrency; serialized import execution. No Redis, Node build pipeline, Docker socket, elevated capabilities or separate database. Prefer boring, readable code. A local/private git repository only; no public repo creation or remote pushes without owner instruction.

### Suggested layout
```
app/
  main.py             # lifespan, API, web routes
  config.py
  db.py                # migrations and repositories
  domain.py            # jobs, candidates, rules, plans, attempts
  clients/
    infinidysk.py      # read-only SAB interface
    sonarr.py          # metadata, manual import, command status
  services/
    discovery.py
    matcher.py
    rules.py
    planner.py
    import_executor.py
    verification.py
  templates/
  static/
tests/
  fixtures/
  integration/
docs/                  # integration observations and API contract
Dockerfile
compose.example.yml
.env.example
README.md
AGENTS.md
```

## 3. Integration gate (implement first, before live imports)

**The exact deployed Sonarr v5 build and InfiniDysk 2.x build are not known. Public upstream source is not proof of installed behavior.** Record versions, routes, sanitized response shapes and observed behavior in `docs/integration-contract.md`. Use mock fixtures until the owner supplies a disposable test environment. No production writes from tests. No hard-coded credentials, server names or actual paths.

### InfiniDysk
- SAB-compatible queue and history (`GET /api?mode=queue`, `mode=history`, authentication as supported). Verify pagination, completion status, category field, stable job ID (typically `nzo_id`), job display name, completed storage path and behavior on restart. Do not assume a field or status without a fixture. Redact API keys from request URLs and logs.
- Read queue for status; history is the durable source of completed work, not queue disappearance. Poll every 15 seconds by default, configurable, with backoff. Scan paginated history and upsert exact-category jobs, including those completed before Guardarr started. Surface failed/missing/expired jobs without deleting or retrying downloads. Unknown category or status fails closed.
- Check whether the unassigned category produces usable symlinks and whether jobs survive while awaiting approval. History entries and underlying content must remain untouched by Guardarr. Verify retention settings and library folder visibility. If category isolation and pointer lifecycle cannot both work, stop and document the blocker rather than assigning the category to Sonarr or inventing a cleanup strategy.
- Official layout is a completed-symlinks job folder and stable pointers into `.ids/`; library folders outside the mount. Use the returned job path, not guessed names. Native API optional only if necessary and verified.

### Sonarr
- Discover supported API prefix/routes and exact schema from installed API/OpenAPI or matching source/UI network trace. Candidate routes: system/status, series, episode, episodefile, manualimport, command and command/{id}. Do NOT assume `/api/v3` is the only prefix: v5 source contains a V5 API controller. Use a configurable verified prefix. Send API key in `X-Api-Key` header when supported.
- Retrieve series and episode inventory, with numeric internal IDs, TVDB IDs, titles/aliases, year, season/episode, absolute number where available, series type, file association and paths. Metadata may be stale or incomplete; preserve raw inputs and allow refresh.
- Enumerate candidate files through the manual import endpoint, with an explicit series ID after user selection or matching. Verify how to reprocess a candidate with overridden episode IDs and preserve actual quality, languages, release group and other required fields. Candidate metadata must not be invented to bypass rejection. Distinguish mapping-related rejections from unrelated import constraints. Unsupported/rejected metadata => hold and show reason.
- Validate actual `ManualImport` command shape and allowed import modes. The conceptual contract is a file path + series ID + explicit episode IDs + verified metadata per file. Download ID handling is especially important: tracked vs untracked imports behave differently. Test whether `files[].downloadId` is valid/useful for a job outside Sonarr's categories and whether import events retain identity; do not blindly include or omit it based on an example. Keep separate Guardarr job ID regardless.
- Command submission is asynchronous. Capture command ID; poll terminal state, then verify episode-file records and actual pointer targets. A successful HTTP response or command status alone does not prove all files imported. A failed command can still partially import files. Never retry blindly.

### Required live sandbox experiments (owner explicitly enables writes)
1. Use a disposable series/root and one guardarr job containing a known video, no existing target episode. Confirm normal Sonarr queue ignores it. Record source symlink text and resolved target before import, plus source file identity when available.
2. Submit explicit manual import using a verified mode that preserves a symlink. Verify destination is a symlink into expected stable InfiniDysk namespace, target exists, source data is still accessible, correct episode-file association, no unintended byte copying or hardlink to media, and no unrelated deletions. Test whether source pointer is moved or retained. Do not follow/copy large files as a fallback. Test cross-filesystem behavior if relevant.
3. Test two episodes assigned to one file; verify both episode IDs reference the same file record, correct final naming, playable pointer and no duplicate content. Check normal Sonarr notification behavior.
4. Observe import events, InfiniDysk library ownership/reconciliation and later health repair eligibility; test retention/cleanup behavior only in an isolated environment and only with separate approval. Verify after normal reconciliation cycle. Keep history; do not invoke deletion/cleanup endpoints in Guardarr. If automatic repair ownership is missing, document and block normal live use until an acceptable safe workflow is established or owner explicitly accepts a documented limitation.
5. Test same-name series, occupied target, partial command failure, restarts and mount unavailable. Demonstrate no unintended write. Record outcomes. If a test cannot be run, mark unverified; do not claim compatibility.

## 4. Discovery and path safety

Guardarr owns only jobs whose category matches exactly. A stable key is (configured instance identity, download ID); never dedupe on release title. If ID is reused with conflicting job metadata, hold. Store history snapshot, original release name, detected files, category and timestamps. Reconcile pending jobs on every scan. Existing imported records never automatically re-import on reappearance.

Use completed path supplied by InfiniDysk. Optional explicit prefix mappings for the InfiniDysk, Guardarr and Sonarr views, using longest boundary-aware prefix; prefer identical paths. Validate job path under configured completed root and category. Validate video entry lexical path under job directory, and use lstat/readlink to check its pointer resolves into the configured stable mount namespace (do not require its resolved target to remain in the completed job folder). Disallow traversal, arbitrary paths from UI, unexpected target namespaces and symlinked directory escapes. File extensions configurable (mkv, mp4, etc.); ignore obvious samples/extras or show for review. Do not recursively follow directory symlinks. No downloading, full-file hashing, ffprobe or opening media streams for matching. Use metadata-only checks; optional bounded owner-operated playback test separately. Guardarr's mount/library views are read-only. If file visibility or mount health is uncertain, block import.

## 5. Matching engine — content identity first

### Core invariant
Episode titles are the primary automated evidence of content identity. Strong, distinctive title evidence outranks release series name, year, season, episode number, absolute number, and remembered numbering rules, even when all those fields disagree. Those fields are hints, not hard search filters or additive votes that can overwhelm a stronger title match. Explicit owner selection is authoritative for the final import, but must not hide competing evidence. A filename is a claim about contents, not proof of what the video contains; v1 does not inspect video/audio or claim content verification.

### Inputs and candidate generation
- Preserve release/job name and each video filename. Individual file title evidence takes precedence over pack/job title evidence for that file. Parse common SxxEyy/ranges, absolute numbers, year, quality and group tokens as hints; separate plausible episode-title text from series names and technical noise. Preserve original strings, digits, accents and non-English text; normalize Unicode, case, spacing and punctuation for matching. Support titles joined with dots, slashes, ellipses or other release separators. Avoid treating a series name or generic release tokens as episode titles.
- Cache and index all Sonarr series/episode metadata by stable internal IDs, including canonical titles, available episode aliases, season, absolute number and series type. Search episode titles across all seasons AND all series in the local inventory. A parsed series or season may prioritize retrieval but must never exclude a better title match elsewhere. A user-selected series is a scope for proposed import, not a reason to hide a strong contradictory global match. If conflicting, present alternative and require explicit resolution; never silently switch a user-selected series. Never auto-add a series.
- Generate single-episode and multi-episode candidates based on distinctive title matches, including ordered adjacent segments and explicit non-adjacent/cross-season selections (review required). Compare joined title sequences and individual components; each segment must have independent support, with high coverage and low unexplained title text. One match to one segment must not automatically imply a second match. Use bounded candidate retrieval and deterministic ranking; do not exhaustively enumerate all combinations across the library. Surface incomplete metadata and partial matches.
- Generate lower-priority candidates using normal numbering, explicit ranges, paired broadcast mapping n -> [2n-1, 2n], absolute-to-seasonal metadata, approved rules, and series/year aliases. These may suggest possibilities when titles are missing or ambiguous; never promote them over a decisive conflicting title match. Anime absolute metadata may be missing; hold rather than invent mappings. Support arbitrary manual episode selection within a single series per file.

### Evidence hierarchy and scoring
Use a lexicographic evidence hierarchy rather than a weighted sum that permits numbering or series-name agreement to defeat distinctive title evidence. First rank title evidence tier (distinctive exact, distinctive strong fuzzy, partial/ambiguous, absent), then quality of full-title and component matches, completeness, uniqueness and batch corroboration; only use series/year, numbering and remembered rules to rank otherwise comparable weak or tied candidates. A tie resolved by hints is still uncertain, not verified. Multiple individually strong title matches covering all segments outrank a partial match. Exact generic titles (Pilot, Episode 1, TBA, etc.) are weak regardless of similarity score. Repeated titles across series or seasons remain ambiguous unless other distinctive title evidence resolves them. A strong match is not simply the highest score in a poor candidate set.

RapidFuzz scores are heuristics, not probabilities. Proposed starting thresholds (tunable): normalized full-title similarity >=90/100 with >=10-point margin against meaningful competing title candidates for strong evidence; exact distinctive matches stronger. Use order-preserving joined titles and individual component comparison, with penalties for unmatched extra tokens; do not rely on substring or token-set scores alone. Compare complete competing mappings, not just individual episode scores. Retain candidate details, normalized inputs, reasons, source of titles and conflicting hints. A title match across a mismatching series/season/number must be presented as the leading content candidate, with a conspicuous conflict indicator; explicit review remains mandatory. If the owner selected a different series, hold until they resolve the conflict. Missing, generic, contradictory, incomplete or near-tied title evidence must never yield a high-confidence title match. Number-only candidates can be manually approved, but must be visibly labeled as numbering-based/unverified. Never infer that a title-free release contains a particular episode merely because a numbering rule exists.

### Batch consistency
Evaluate all files in a job or manually grouped batch. Favor independent distinctive title evidence, unique coverage, ordered adjacent pairs and consistent sequence, but do not force a global numbering pattern over a contradictory individual title match. Paired numbering candidate is supported when >=3 independent releases corroborate titles and mapping (or all available releases if fewer, still manual review); never infer solely from 13 vs 26 counts, even episode count, or cartoon genre. Sparse and mixed patterns require review. A batch with cross-series matches should be split or explicitly resolved before import. One file can own multiple episodes in one series; one episode cannot be assigned to two files in one plan. Preserve all candidate evidence and exact selected IDs.

### Remembered rules
Opt-in on review screen: save an approved mapping rule scoped to Sonarr instance + series ID/TVDB ID + season (or explicitly chosen broader scope) + release naming convention fingerprint (e.g. known group, numbering scheme). Support offset, multiplier/pair grouping and explicit source-to-target mappings. Never global by title. Rules store provenance, creation date, revision, enabled status and validation evidence. Rules suggest mappings only in v1; contradictory distinctive episode-title evidence takes precedence and requires review, and existing-file checks always apply. Allow inspect/edit/disable/delete rules (local data only). No training or AI service.

## 6. Import policy and safety invariants

1. No background imports. Explicit batch approval for all selected files; default writes disabled (`GUARDARR_ENABLE_IMPORTS=false`). Dry-run produces exact planned operations but no Sonarr mutations. Enabling imports requires deliberate environment configuration and approval. No automatic overrides.
2. Re-read metadata, target episode file associations, source pointer and destination collision checks immediately before each submission. Block if any target already has a file, including partial multi-episode overlaps, any expected destination conflict, unknown metadata or stale plan. Existing file replacements, deletes and upgrades are out of scope. Approval binds to plan version/hash, source identity and exact series/episode IDs. Any change invalidates approval.
3. Serialize Guardarr writes. Sonarr itself can still import independently; preflight is NOT an atomic no-overwrite guarantee across Sonarr and Guardarr. For live import, require owner to temporarily pause normal acquisition/import activity for target series or otherwise establish a verified exclusion mechanism. Start with a disposable library. If no safe exclusion is verified, keep live execution disabled. Document manual steps and residual race; do not silently toggle Sonarr settings/monitoring.
4. Use Sonarr's own import command only; never directly edit its DB, episode file records, library pointers, InfiniDysk DB or mounted media. No destructive Sonarr or SAB endpoints, no cleanup, rename, rollback deletion or file unlink in Guardarr. Avoid triggering a post-import rename/reassignment that could cause deletion hooks. Existing downstream automation is not under Guardarr's control; test side effects first.
5. After submission, persist attempt/command identity; verify correct series/episode assignments and one actual accessible destination pointer. If mismatch, unknown or partial failure: stop further work on affected plan, show diagnostic and require reconciliation. Do not automatically undo an import. No false claims that files are protected from all external cleanup or later Sonarr upgrades.

## 7. Persistence and worker lifecycle

SQLite migrations. Tables (names illustrative): jobs (instance, job_id, raw sanitized snapshot, status), files (job_id, source relative path, pointer fingerprint), series_cache, episode_cache, mapping_rules, plans (revision, input/evidence JSON, approval hash), plan_files (series ID, episode IDs, metadata, selected flag), import_attempts (request hash, command ID, state, response summary), audit_events. Unique constraints on job identity and active attempts. Store UTC timestamps. API keys in environment or secret file only, never SQLite/audit.

States: discovered -> downloading -> ready -> needs_review -> approved -> preflight -> submitting -> verifying -> imported. Side states: failed_download, blocked, stale, partial, unknown_outcome, dismissed. Dismissed is local, not a delete. Use transactional claim and single worker to avoid double processing. Persist submission intent before HTTP. If process crashes after request but before response persisted, mark unknown_outcome and reconcile via episode-file metadata and source/destination pointer; never auto-resubmit an uncertain mutation. Command status errors and timeouts remain visible. Poll backoff and bounded retries for safe GETs only. No automatic POST retry. Persist mappings and jobs on container restart. Store audit events with actor (local user/system), timestamps, plan revision and reason.

## 8. Web interface

Simple responsive dark dashboard, no external assets. Dashboard cards: downloading, ready, needs review, blocked, imported; service health and read-only/import-enabled state. Jobs table grouped by manually selected series/season; bulk select jobs, assign target series via search with year/TVDB ID and optional poster only from local Sonarr (not necessary for v1). Review table shows original filename, extracted episode-title text, parsed numbering, suggested series/episodes and titles, evidence tier and component scores, title-vs-number conflicts, strongest alternative across the inventory, selectable checkbox. Distinguish title-supported, numbering-only and manually overridden plans; never label filename matches as verified video contents. Edit target season and one/multiple episode IDs; view alternatives; apply rule to selected files, preview first. Show all files, ignored samples and duplicate assignments. Button `Approve selected mappings` shows exact scope; separate explicit import confirmation for enabled instance. No approval when blockers remain in selected subset. Allow export local diagnostic JSON without secrets, dismiss job and reopen locally. History/audit page shows command status, verified destination, errors and no-delete policy. Settings page read-only connection status; configure via environment, not secret-bearing forms. Minimal CSRF protection, same-origin POST, host validation and no external exposure by default; bind to localhost or owner LAN/reverse proxy with authentication. No CORS wildcard.

## 9. Configuration and deployment

Example placeholders (adjust after integration probe):
```
SONARR_URL=http://sonarr:8989
SONARR_API_KEY=replace-me
SONARR_API_PREFIX=auto
INFINIDYSK_URL=http://infinidysk:3000
INFINIDYSK_API_KEY=replace-me
GUARDARR_CATEGORY=guardarr
GUARDARR_POLL_SECONDS=15
GUARDARR_ENABLE_IMPORTS=false
GUARDARR_DB=/config/guardarr.db
GUARDARR_COMPLETED_ROOT=/mnt/infinidysk/completed-symlinks
GUARDARR_TARGET_ROOT=/mnt/infinidysk/.ids
GUARDARR_LIBRARY_ROOT=/data/media/tv
```
Support explicit configured path mappings and allowed roots if needed. Example Compose: build local image, persistent /config, existing Docker network configurable, mount `/mnt:/mnt:ro,rslave` and library path read-only where needed, port bound to 127.0.0.1 by default, non-root UID/GID configurable, no privileged mode; verify mount propagation on host. Add health endpoint and container health check. No actual passwords or tokens in checked-in files. `.env` ignored. Backup SQLite/config (consistent SQLite backup). Log to stdout with secret redaction. README includes setup, sample dry-run, test commands, safe use and limitations.

## 10. Test fixtures and acceptance criteria

Use mocked HTTP and temporary symlink trees. No production endpoints in CI. Regression cases:
- Johnny Test (2005) season 3: 13 broadcast releases containing 26 segment titles. E01 -> E01/E02 (Johnny vs. Bling-Bling Boy 3; Stinkin' Johnny), E02 -> E03/E04 (Johnny X and the Attack of the Snowmen; Johnny vs. Dukey), E07 -> E13/E14 (Johnnyitis; Johnny Mustache), E13 -> E25/E26 (Johnny X: A New Beginning; Johnny X: The Final Ending). Include all 13 files in fixture; expected n -> 2n-1,2n. Titles are release metadata, not verified contents. Include spelling differences, shuffled input, sparse subset and a contradictory pair. A normal 13-episode season must not be doubled.
- Johnny Test 2005 vs 2021: same normalized series title and episode numbers; distinctive episode titles identify the correct reboot even without year and despite conflicting series/year hints. No distinctive title and no reliable discriminator => selection required. A selected 2021 scope must never silently switch to 2005; show contradictory global match and require explicit resolution; existing 2005 record unchanged. Use synthetic internal IDs in fixtures.
- Title-first adversarial regressions (synthetic metadata): filename has incorrect series name, year, season and episode number, but a uniquely matching distinctive episode title elsewhere in the inventory; correct title candidate ranks first. Exact and strong fuzzy title matches outside the parsed season and series remain discoverable. A remembered rule and all numeric hints agreeing with the wrong episode must not outrank stronger title evidence. A user-selected conflicting series blocks submission until explicitly resolved.
- Multi-segment titles: both distinctive components identify a pair whose numbering disagrees with release name; full pair ranks ahead of partial match or number-only match. Unmatched second segment, generic or duplicated titles, near ties, missing title text, incidental substring matches and conflicting batch patterns must not receive strong confidence. Test no-title numbering suggestions visibly labeled unverified, manual override and a batch with one file contradicting the dominant numbering pattern.
- Anime: synthetic absolute 25 -> S02E01 using explicit metadata; missing absolute metadata => hold; explicit range and split cour/season override; ambiguous alternative titles hold.
- Duplicate titles, generic titles, missing data, mismatched years, duplicate episode assignments, one occupied episode in pair, conflicting file path, stale approval, hidden sample, unrelated category.
- History pagination, queue-to-history transition, duplicate polls, job ID reuse, missing history, malformed payload, unavailable server, invalid key, restart/recovery.
- Valid symlink, broken symlink, path traversal, symlink directory escape, unexpected mount target, source changed after approval, unavailable FUSE mount. No file content copying/reading in tests beyond tiny fixture data.
- Dry-run no writes; approval gates writes; manual import request contains correct IDs; fresh collision check rejects; command completion with no association is not success; partial import and crash after request => no retry. Test API secret redaction and CSRF.

Acceptance: local Docker build; documented setup; mock tests pass; dashboard displays category-isolated jobs; all above matching regressions pass, including title-first ranking across the entire inventory and conflicting-hint tests; dry-run works end-to-end; live import available only after documented sandbox integration gate and explicit configuration. Owner can approve 13 correct mappings as one batch, with correct multi-episode association and pointer validation. If live gate blocked, deliver dry-run app and report blocker, not an unsafe fallback.

## 11. Implementation phases

A. Scaffold, configuration, client adapters, fixture contracts, read-only probe, job discovery and test suite. Produce integration contract with unknowns marked.
B. Matching engine, remembered rules, review and dry-run UI; all matching and safety regression tests.
C. Implement gated manual import adapter, executor and verification with mocks; test uncertainty/recovery. Live writes disabled by default. Owner conducts disposable sandbox experiments with explicit approval.
D. Polish Docker deployment, documentation and diagnostics; enable actual imports only after gate. No v2 features until this works.

## References (consult matching deployed version)
- Prowlarr quick-start: https://wiki.servarr.com/en/prowlarr/quick-start-guide
- InfiniDysk 2.x Arr integration: https://www.infinidysk.com/v2/install/connect-arr/
- InfiniDysk paths: https://www.infinidysk.com/v2/install/paths/
- InfiniDysk maintenance: https://www.infinidysk.com/v2/operate/maintenance/
- InfiniDysk source: https://github.com/infinidysk/infinidysk
- Sonarr upstream manual import service: https://github.com/Sonarr/Sonarr/blob/develop/src/NzbDrone.Core/MediaFiles/EpisodeImport/Manual/ManualImportService.cs
- Sonarr v5 manual import controller: https://github.com/Sonarr/Sonarr/blob/develop/src/Sonarr.Api.V5/ManualImport/ManualImportController.cs
- Sonarr tracked-import discussion (useful evidence, not API specification): https://github.com/Sonarr/Sonarr/issues/8475
