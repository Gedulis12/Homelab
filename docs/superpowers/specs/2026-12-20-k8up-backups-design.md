# Scheduled backup permissions and SQLite exports

## Goal and scope

Capture restricted files and export a consistent snapshot of each SQLite database. Keep K8up v2.16.1, existing backup paths, schedules, retention, secret references and Grafana's label selector. Leave production data permissions and cluster networking alone.

## Approaches

We chose to keep K8up's existing `PreBackupPod` and `pods/exec` transport. This preserves restore procedures and limits the change to the backup manifests. Staging exports separately for Restic would remove the WebSocket dependency but would require a separate storage, cleanup and recovery design. This change investigates that dependency and leaves it in place.

## Proposed changes

- Set non-root UID and GID on `spec.backup.podSecurityContext` only: FreshRSS 911, Grafana 472, Wallabag 65534, Media 1000, The Lounge 1000. The first four produced zero archival errors on manual retry. The Lounge skipped a mode 0600 user file owned by 1000:1000, absent from the latest snapshot.
- Run all 11 SQLite helpers on the same node as the corresponding app using required pod affinity. This reduces cross-node WAL locking problems on NFS. If the app is offline, the helper may remain pending. SQLite WAL over NFS still carries risk.
- Open the existing source read-only, use SQLite `.backup` into private local scratch space with a 30-second busy timeout, require at least one application table and check the copy with `PRAGMA integrity_check`. Stage the dump and verify it ends in `COMMIT;`. Emit only the finished payload. On failure exit nonzero, send diagnostics to stderr and clean up. Never force a WAL checkpoint or copy a live database file.
- SQLite may need to create `-wal` and `-shm` files even with `-readonly`. Keep writable mounts for the two Linkding helpers as UID 33 and Jellyfin, Prowlarr, Radarr and Sonarr as UID 1000. Use read-only source mounts elsewhere. Recheck this choice if an app changes journal mode.
- Preserve Actual Budget's gzip tar format, including validated SQLite copies, SQL files, blobs and optional `.migrate`. Require the account database and fail if any discovered input cannot be exported. Consistency applies per database, not across independent files.

## Media investigation

From 22:46 to 23:10 UTC on 2026-12-19, the two Media runs logged 12 exec stream failures, eight during Pinchflat. Four coincided with K3s `upgradeaware.go` backend proxy errors. K8up's `restic/kubernetes/pod_exec.go` connects exec stdout to an unbuffered pipe and exits the process on any stream error. Its client-go v0.35.2 sends WebSocket pings every five seconds. SPDY fallback only handles initial negotiation errors.

Using synthetic output with a six-second delay before reading, a ping at five seconds truncated both 796,514-byte streams from Radarr and Jellyfin. Both controls without a ping succeeded, as did both controls with a ping and the producer still open at eight seconds. This reproduced a close/heartbeat race independently of SQLite. The exact reset origin and the amount of Restic backpressure during the jobs remain unconfirmed. Separate cross-node SQLite reads reported locking errors. Avoid relying on fixed sleeps as a fix.

## Verification and rollout

Test rendered schedules, app selectors and all export commands with committed WAL data, concurrent writes, missing and corrupt inputs, clean stdout and SQLite restore checks. Render all seven affected Kustomize bases and validate the changed resources with Kubernetes server-side dry runs. Review the branch before merging to Argo CD's tracked `master`. After deployment, check Restic's per-path error counts and B2 contents, including the previously skipped files. K8up's success flag alone is insufficient.
