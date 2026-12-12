"""存储层。

MVP 决策（记录理由，便于日后替换）：
规范 §3.1 建议 PostgreSQL + Redis + Celery。但当前沙盒**无 Docker / 无
PostgreSQL / 无 Redis**（已实测），为此：

  - 存储：SQLite（标准库，零外部依赖）
  - 队列：数据库表驱动的轮询队列（jobs 表即队列）

两个约束条件同时成立：
  1. SQL 与仓储方法按接口设计，后续换 PostgreSQL 只需替换连接与方言；
  2. 不引入 ORM 依赖，避免重演基础项目「装不上依赖就跑不了测试」的问题。

⚠️ 这是 **MVP 降级方案，不是终局**。并发量上来后必须迁 PostgreSQL。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS projects (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  source_text_uri TEXT,
  target_duration_seconds INTEGER DEFAULT 3600,
  resolution TEXT DEFAULT '1920x1080',
  fps INTEGER DEFAULT 24,
  visual_style TEXT,
  dynamic_coverage_target REAL DEFAULT 0.20,
  budget_limit REAL DEFAULT 10.0,
  status TEXT DEFAULT 'created',
  created_at TEXT DEFAULT (datetime('now')),
  updated_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY,
  project_id TEXT,
  job_type TEXT NOT NULL,
  target_type TEXT,
  target_id TEXT,
  status TEXT NOT NULL DEFAULT 'pending',
  priority INTEGER DEFAULT 100,
  idempotency_key TEXT NOT NULL,
  attempt_count INTEGER DEFAULT 0,
  max_attempts INTEGER DEFAULT 2,
  next_retry_at TEXT,
  error_code TEXT,
  error_message TEXT,
  created_at TEXT DEFAULT (datetime('now')),
  started_at TEXT,
  completed_at TEXT
);

-- ★ 幂等：同一个幂等键只能存在一个未终结的任务（规范 §7.2 第 2 条）
CREATE UNIQUE INDEX IF NOT EXISTS ux_jobs_idempotency_active
  ON jobs(idempotency_key)
  WHERE status NOT IN ('succeeded','failed','cancelled','skipped');

CREATE INDEX IF NOT EXISTS ix_jobs_status_priority ON jobs(status, priority, created_at);
CREATE INDEX IF NOT EXISTS ix_jobs_project ON jobs(project_id, job_type);

CREATE TABLE IF NOT EXISTS job_attempts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
  attempt_number INTEGER NOT NULL,
  provider TEXT,
  provider_task_id TEXT,
  request_json TEXT,
  response_json TEXT,
  status TEXT,
  latency_ms INTEGER,
  cost_amount REAL,
  cost_currency TEXT,
  error_code TEXT,
  error_message TEXT,
  created_at TEXT DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS ix_attempts_job ON job_attempts(job_id, attempt_number);

CREATE TABLE IF NOT EXISTS assets (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  project_id TEXT,
  asset_type TEXT NOT NULL,
  storage_path TEXT NOT NULL,
  sha256 TEXT NOT NULL,
  mime_type TEXT,
  file_size_bytes INTEGER,
  duration_seconds REAL,
  width INTEGER,
  height INTEGER,
  fps REAL,
  provider TEXT,
  provider_task_id TEXT,
  model_version TEXT,
  cache_key TEXT,
  license_metadata_json TEXT,
  quality TEXT DEFAULT 'unverified',
  created_at TEXT DEFAULT (datetime('now')),
  updated_at TEXT DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS ix_assets_cache ON assets(project_id, cache_key);
CREATE INDEX IF NOT EXISTS ix_assets_sha ON assets(sha256);

CREATE TABLE IF NOT EXISTS cost_ledger (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  project_id TEXT,
  job_id TEXT,
  attempt_id TEXT,
  provider TEXT,
  service_type TEXT,
  quantity REAL,
  unit TEXT,
  amount REAL,
  currency TEXT,
  cost_type TEXT NOT NULL DEFAULT 'unknown',
  recorded_at TEXT DEFAULT (datetime('now')),
  metadata_json TEXT
);

CREATE INDEX IF NOT EXISTS ix_cost_project ON cost_ledger(project_id, cost_type);
"""


def connect(db_path: str | Path) -> sqlite3.Connection:
    """打开连接并确保 schema 就绪。"""
    p = Path(db_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def connect_memory() -> sqlite3.Connection:
    """内存库，供单元测试使用。"""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn
