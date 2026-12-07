# Guardarr repository instructions

- Read DESIGN.md and docs/integration-contract.md before changing discovery, matching or import behavior.
- Search all cached Sonarr series and seasons. Rank distinctive episode-title evidence lexicographically before series, year, season, numbering and remembered rules. Require independent support for each segment. Keep contradictory global evidence visible under a user-selected scope. Require explicit resolution before approval. Generic, absent, partial and tied title evidence needs review. Numbering-only suggestions are unverified. Filename evidence describes a release label.
- Keep Sonarr's normal workflow untouched. Discover only the exact guardarr category in InfiniDysk. Use queue for progress and complete paginated history for readiness. Keep stable instance and download identities.
- Keep Phase A/B external calls GET-only and live imports disabled. Approval binds exact mappings, source identity and plan revision. Hold occupied targets, collisions, stale evidence and uncertain visibility. Use metadata-only path checks. Never open media, alter pointers, delete or overwrite files, remove jobs or history, edit service databases or change upstream settings.
- Use synthetic fixtures and mock HTTP for tests. Keep API keys out of git, SQLite, diagnostic output and logs. Record verified contracts and sandbox observations before enabling writes.
- Run `python -m pytest`, `docker compose -f compose.example.yml config --quiet` and `docker build -t guardarr:local .`.
