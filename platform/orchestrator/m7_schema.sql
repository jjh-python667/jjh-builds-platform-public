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
