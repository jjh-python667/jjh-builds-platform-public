export type Page = "overview" | "chat" | "engines" | "relay" | "agents" | "machines" | "storage";
export type Provider = "deepseek" | "openai" | "ollama" | "codex";
export type Engine = "codex" | "antigravity" | "simulation";

export interface Identity {
  subject_id: string;
  name: string;
  fleet_enabled: boolean;
  fleet_read_only?: boolean;
}

export interface AgentInput {
  name: string;
  provider: Provider;
  model: string;
  instructions: string;
}

export interface Agent extends AgentInput {
  id: string;
  updated_at: string;
}

export interface Channel {
  id: Provider;
  label: string;
  local: boolean;
  cli_managed?: boolean;
  configured: boolean;
  key_hint: string;
  cli_status?: {
    installed: boolean;
    logged_in: boolean;
    available: boolean;
    version?: string;
    auth_mode?: string;
    binary_name?: string;
    status_label?: string;
  };
}

export interface RelayInput {
  title: string;
  requirement: string;
  plan: string;
  target: Engine;
  project: string;
  privacy?: "standard" | "local_only";
  source_refs?: Array<{ kind: "turn" | "canvas" | "memory" | "handoff"; id: string; revision?: number }>;
}

export interface Relay extends RelayInput {
  id: string;
  state: "draft" | "dispatching" | "retry" | "submitted";
  reference: string;
  revision?: number;
  updated_at: string;
}

export interface Workspace {
  revision: number;
  agents: Agent[];
  handoffs: Relay[];
}

export interface QuotaSlot {
  slot_id: string;
  slot_type: string;
  label: string;
  remaining_pct: number | null;
  reset_at: string | null;
  stage: string;
  active?: boolean;
  available: boolean;
  is_recommended?: boolean;
}

export interface Quota {
  items: QuotaSlot[];
  recommended_slots: Record<string, QuotaSlot | null>;
  pools: Record<"codex" | "antigravity" | "overall", { total_slots: number; available_count: number }>;
}

export interface AgentNode {
  enabled: boolean;
  v40_tasks?: Array<{
    task_id: string;
    title: string;
    project?: string;
    project_id?: string;
    state: string;
  }>;
}

export interface FleetIncident {
  incident_id: string; vm_id: string; category: string; code: string; severity: string; message: string;
  timestamp: string; auto_action_taken?: string; screenshot_path?: string;
}

export interface FleetItem {
  config: {
    vm_id: string; vm_name: string; node_label: string; role?: string; priority?: number;
    timezone?: string; config_version?: number; local_probe_port?: number;
    auto_failover_enabled?: boolean; proxy_uri_masked?: string;
    warming_policy?: { enabled: boolean; allow_failover: boolean; daily_limit: number; start_hour: number; end_hour: number };
  };
  reported?: {
    lifecycle_stage?: string; sync_state?: string; readiness_ok?: boolean; applied_version?: number;
    attempted_version?: number | null; maturity_score?: number; exit_ip_masked?: string; latency_ms?: number | null;
    heartbeat_at?: string; auth_saved_at?: string | null; cooldown_until?: string | null; last_error?: string;
    verify_pass?: boolean; drained?: boolean; installed_apps?: string[];
  };
  power_state: string;
  active: boolean;
  snapshot?: string | null;
  snapshot_pending?: boolean;
  incident?: FleetIncident | null;
}

export interface Fleet {
  items: FleetItem[];
  incidents?: FleetIncident[];
  telemetry: {
    memory_available_gib?: number;
    memory_total_gib?: number;
    memory_mode?: string;
    lease?: { owner_vm_id?: string; live?: boolean; ttl_seconds?: number; fencing_token?: number };
  };
}

export interface Machine {
  name: string;
  status: string;
  purpose?: string;
  memory_mb?: number;
}

export interface MachineSnapshots {
  powered_off: boolean;
  snapshots: Array<{ id: string; name: string }>;
}

export interface Disk {
  root: string;
  drive: string;
  total_bytes: number;
  free_bytes: number;
  used_bytes: number;
}

export interface Snapshot {
  id: string;
  label: string;
  created_at: string;
  reason: string;
  agents: number;
  handoffs: number;
}

export interface ReleaseStatus {
  release: string | null;
  previous: string | null;
  activated_at: string | null;
  items: Array<{ id: string; created_at: string; compatible?: boolean; backend_commit?: string }>;
}

export interface Receipt {
  id: string;
  state: string;
  stage: string;
  checks: number | null;
  code: string;
  commit_id: string;
  elapsed?: number | null;
}

export interface Message {
  role: "user" | "assistant";
  content: string;
  turn_id?: string;
}

export interface Items<T> { items: T[] }

export interface AutonomySummary {
  total_accounts: number;
  managed_count: number;
  business_count: number;
  warming_count: number;
  cooling_count: number;
  attention_count: number;
  paused_count: number;
  capsule_text: string;
  capsule_tone: "idle" | "active" | "cooling" | "attention";
  recent_task_count: number;
  recent_migrations: number;
  executor_configured?: boolean;
  executor_status_label?: string;
}

export interface ManagedAccount {
  account_id: string;
  workspace_id: string;
  label: string;
  profile_id: string;
  proxy_masked: string;
  proxy_ready: boolean;
  managed_locked: boolean;
  login_verified: boolean;
  needs_human: boolean;
  human_reason: string;
  tier: string;
  tier_label: string;
  pro_capable: boolean;
  remaining_quota_pct: number;
  pool: "pro_business" | "warming" | "cooling" | "attention" | "paused";
  status_label: string;
  health_pct: number;
  updated_at: string;
}

export interface BusinessTaskMigration {
  from_account_id: string;
  from_label: string;
  to_account_id: string;
  to_label: string;
  reason: string;
  reason_label: string;
  checkpoint_step_index: number;
  completed_steps_preserved: number;
  timestamp: string;
}

export interface BusinessTask {
  task_id: string;
  workspace_id: string;
  title: string;
  task_type: string;
  pro_required: boolean;
  progress_pct: number;
  completed_count: number;
  total_steps: number;
  state: "queued" | "running" | "migrating" | "succeeded" | "blocked_no_account" | "awaiting_reconciliation" | "failed";
  initial_account_id: string;
  initial_account_label: string;
  current_account_id: string;
  current_account_label: string;
  migration_trail: BusinessTaskMigration[];
  migration_count: number;
  deliverable: string;
  quiet_footnote: string;
  last_note: string;
  created_at: string;
  updated_at: string;
}

export interface AutonomyDiagnostics {
  read_only?: boolean;
  executor_configured?: boolean;
  executor_status_label?: string;
  tick_count?: number;
  summary: {
    total_accounts: number;
    business_count: number;
    warming_count: number;
    cooling_count: number;
    attention_count: number;
    executor_configured?: boolean;
    executor_status_label?: string;
  };
  accounts: Array<{
    account_id: string;
    label: string;
    profile_id: string;
    proxy_masked: string;
    proxy_check: { allowed: boolean; code: string; healthy: boolean };
    entitlement: {
      tier: string;
      pool: string;
      remaining_quota_pct: number;
      health_score: number;
      pid_dispatch_weight: number;
      pid_concurrency_limit: number;
    };
    warming: {
      hmm_state: string;
      last_action: string;
      hawkes_intensity: number;
      branching_ratio: number;
      hourly_count: number;
      daily_count: number;
      daily_limit: number;
      maturity_score: number;
    };
    risk: {
      account_breaker: { state: string; cooldown_remaining_s: number; last_reason: string };
      proxy_breaker: { state: string; cooldown_remaining_s: number };
      pid: { snapshot: { risk_pressure: number; control_u: number; min_interval_s: number; dispatch_weight: number; concurrency_limit: number } };
    };
    memory_counts: { total: number };
  }>;
  bandit: {
    arms: Record<string, { updates: number; avg_reward: number | null }>;
  };
  memory: {
    total_entries: number;
    isolated_accounts: number;
    embedder?: { model: string; bge_hits: number; fallback_hits: number; bge_available: boolean };
  };
  global_ops?: {
    tick_count: number;
    total_accounts: number;
    active_tasks: number;
  };
}

export interface TaskActor {
  subject_id: string;
  name: string;
  project_grants: string[];
}

export interface TaskFence {
  attempt_id: string;
  generation: number;
}

export interface AntigravityTaskDetail {
  task: { task_id: string; project_id: string; title: string; state: string; revision: number };
  current_subject?: TaskActor;
  task_permissions?: {
    can_approve?: boolean;
    can_claim?: boolean;
    can_deliver?: boolean;
    can_review?: boolean;
  };
  delivery?: { attempt_id: string | null; generation: number | null };
}

export interface TaskTestReceipt {
  runner: string;
  exit_code: number;
  executed: number;
  passed: number;
  failed: number;
  skipped: number;
  log_text: string;
}
