BEGIN;
-- 1. 静态站访客统计（仅存加盐 SHA-256 哈希，严禁存明文 IP）
CREATE TABLE IF NOT EXISTS visits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL,
    referrer TEXT DEFAULT '',
    ip_hash TEXT NOT NULL,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_visits_created ON visits(created_at);
CREATE INDEX IF NOT EXISTS idx_visits_ip_hash ON visits(ip_hash);

-- 2. 联系表单留言
CREATE TABLE IF NOT EXISTS contacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    contact TEXT NOT NULL,
    message TEXT NOT NULL,
    ip_hash TEXT NOT NULL,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

-- 3. 系统在线实时状态（单行锁定）
CREATE TABLE IF NOT EXISTS system_status (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    state TEXT NOT NULL DEFAULT 'idle',
    worker TEXT DEFAULT '',
    task TEXT DEFAULT '',
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
INSERT OR IGNORE INTO system_status (id, state, worker, task) VALUES (1, 'idle', '', '');

-- 4. 节点心跳
CREATE TABLE IF NOT EXISTS heartbeats (
    node_id TEXT PRIMARY KEY,
    mem_free_mb INTEGER NOT NULL DEFAULT 0,
    last_seen_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

-- 5. 站点巡检与 SSL 证书监控
CREATE TABLE IF NOT EXISTS site_checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    url TEXT NOT NULL,
    status_code INTEGER NOT NULL,
    latency_ms REAL NOT NULL,
    ssl_days_left INTEGER DEFAULT -1,
    checked_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

-- 6. 告警防抖状态机
CREATE TABLE IF NOT EXISTS alert_states (
    target_key TEXT PRIMARY KEY,
    fail_count INTEGER NOT NULL DEFAULT 0,
    is_alerting INTEGER NOT NULL DEFAULT 0,
    last_alert_at DATETIME
);

-- 7. 黑匣子流水账（唯一索引防重）
CREATE TABLE IF NOT EXISTS ledger_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    logged_at TEXT NOT NULL,
    worker TEXT NOT NULL,
    action TEXT NOT NULL,
    commit_id TEXT DEFAULT '',
    duration_sec REAL NOT NULL DEFAULT 0,
    cost_cny REAL NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_ledger_dedup
    ON ledger_entries(logged_at, worker, action, commit_id);
COMMIT;

CREATE TABLE IF NOT EXISTS memory_proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target_file TEXT NOT NULL CHECK (target_file IN ('KEY.md', 'MEMORY.md', 'USER.md', 'AGENTS.md')),
    content TEXT NOT NULL,
    tags TEXT DEFAULT '',
    local_only INTEGER NOT NULL DEFAULT 0,
    source_event_id TEXT DEFAULT '',
    reason TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'rejected', 'archived')),
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    reviewed_at DATETIME
);
CREATE INDEX IF NOT EXISTS idx_mem_proposals_status ON memory_proposals(status);

CREATE TABLE IF NOT EXISTS agent_nodes (
    node_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    parent_id TEXT DEFAULT NULL,
    name TEXT NOT NULL,
    node_type TEXT NOT NULL CHECK (node_type IN ('root', 'workflow', 'subagent', 'tool')),
    role_tag TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'running', 'waiting', 'done', 'failed', 'paused')),
    message TEXT DEFAULT '',
    progress_text TEXT DEFAULT '',
    model_name TEXT DEFAULT '',
    detail_json TEXT DEFAULT '{}',
    wake_requested INTEGER NOT NULL DEFAULT 0,
    started_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    finished_at DATETIME
);
CREATE INDEX IF NOT EXISTS idx_agent_nodes_run ON agent_nodes(run_id, parent_id);
