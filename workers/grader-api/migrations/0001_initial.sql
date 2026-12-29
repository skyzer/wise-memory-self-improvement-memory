-- Wise Memory Public Repo Grader D1 Schema (v1)

CREATE TABLE IF NOT EXISTS scan_cache (
  github_repo_id INTEGER NOT NULL,
  head_sha TEXT NOT NULL,
  scanner_version TEXT NOT NULL,
  full_name TEXT NOT NULL,
  grade TEXT NOT NULL,
  report_json TEXT NOT NULL,
  created_at_ms INTEGER NOT NULL,
  last_accessed_at_ms INTEGER NOT NULL,
  PRIMARY KEY (github_repo_id, head_sha, scanner_version)
);

CREATE INDEX IF NOT EXISTS idx_scan_cache_last_accessed
  ON scan_cache (last_accessed_at_ms);

CREATE INDEX IF NOT EXISTS idx_scan_cache_full_name_version
  ON scan_cache (full_name, scanner_version);

CREATE INDEX IF NOT EXISTS idx_scan_cache_full_name_lower
  ON scan_cache (lower(full_name));

CREATE TABLE IF NOT EXISTS repo_latest (
  full_name_lower TEXT NOT NULL,
  scanner_version TEXT NOT NULL,
  github_repo_id INTEGER NOT NULL,
  head_sha TEXT NOT NULL,
  grade TEXT NOT NULL,
  validated_at_ms INTEGER NOT NULL,
  generation INTEGER NOT NULL DEFAULT 1,
  PRIMARY KEY (full_name_lower, scanner_version)
);

CREATE INDEX IF NOT EXISTS idx_repo_latest_repo_id
  ON repo_latest (github_repo_id);

CREATE INDEX IF NOT EXISTS idx_repo_latest_validated_at
  ON repo_latest (validated_at_ms);

CREATE TABLE IF NOT EXISTS repo_fences (
  repo_key TEXT PRIMARY KEY,
  github_repo_id INTEGER,
  invalidated_at_ms INTEGER NOT NULL,
  fence_gen INTEGER NOT NULL DEFAULT 1
);

CREATE INDEX IF NOT EXISTS idx_repo_fences_repo_id
  ON repo_fences (github_repo_id);

CREATE TABLE IF NOT EXISTS scan_leases (
  repo_key TEXT PRIMARY KEY,
  lease_token TEXT NOT NULL,
  expires_at_ms INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_scan_leases_expires
  ON scan_leases (expires_at_ms);

CREATE TABLE IF NOT EXISTS rate_limits (
  client_hash TEXT NOT NULL,
  window_bucket INTEGER NOT NULL,
  count INTEGER NOT NULL,
  PRIMARY KEY (client_hash, window_bucket)
);

CREATE INDEX IF NOT EXISTS idx_rate_limits_window_bucket
  ON rate_limits (window_bucket);

CREATE TABLE IF NOT EXISTS upstream_state (
  key TEXT PRIMARY KEY,
  cooldown_until_ms INTEGER NOT NULL,
  reason TEXT NOT NULL,
  updated_at_ms INTEGER NOT NULL
);
