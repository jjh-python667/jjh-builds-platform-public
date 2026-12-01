import { useCallback, useEffect, useState } from "react";
import type { Message, Provider } from "./types";
import type { DiffHunk, Preset, SourceRef } from "./workbench";

const errors: Record<string, string> = {
  AUTH_REQUIRED: "请先解锁操作员会话。",
  INVALID_TOKEN: "口令未通过验证，请重新输入。",
  FORBIDDEN: "当前会话没有操作权限。",
  STUDIO_INVALID_REQUEST: "请检查提交的内容。",
  STUDIO_INVALID_SCOPE: "工作区或会话标识格式无效。",
  STUDIO_INVALID_TEXT: "请检查文本内容和长度。",
  STUDIO_INVALID_KEY: "请使用以 sk- 开头的有效 API 密钥。",
  STUDIO_INVALID_MODEL: "请输入有效的模型标识。",
  STUDIO_SECRET_DETECTED: "内容中包含疑似凭据，已立即拦截，请移除后重试。",
  STUDIO_PRIVACY_CLOUD_BLOCKED: "当前内容包含仅本地/私密标记，已阻止发送至云端，请使用本机模型。",
  STUDIO_VAULT_UNAVAILABLE: "密钥存储暂不可用，请检查当前用户权限。",
  STUDIO_KEY_REQUIRED: "尚未配置该云端密钥，可在「模型与密钥」中添加，或直接使用本机引擎。",
  STUDIO_OLLAMA_OFFLINE: "本机推理引擎未启动，稍后可重试或切换云端线路。",
  STUDIO_OLLAMA_MODEL_MISSING: "所选本机模型尚未加载。",
  STUDIO_CODEX_UNAVAILABLE: "本机 Codex CLI 暂未就绪或未登录，请运行 codex login 后重试。",
  STUDIO_INVALID_MESSAGES: "单轮输入超过上限，请精简问题或开启新会话。",
  STUDIO_MODELS_BUSY: "当前并发繁忙，请稍候片刻重试。",
  STUDIO_BACKGROUND_BUSY: "后台队列已满，请稍后重试。",
  STUDIO_BACKGROUND_INTERRUPTED: "任务已中止，可以重新提交。",
  STUDIO_BACKGROUND_CHECK_FAILED: "修改未通过本地检查。",
  STUDIO_BACKGROUND_INVALID_EDIT: "本机模型返回的修改无法应用。",
  STUDIO_PROJECT_CHANGED: "源文件在任务运行期间已变更，请重新提交。",
  STUDIO_POLICY_DENIED: "任务超出授权或预算。",
  STUDIO_WASM_NOT_AUTHORIZED: "此扩展未经当前项目授权。",
  STUDIO_WASM_CAPABILITY: "扩展请求了未经授权的能力。",
  STUDIO_CRITIC_REJECTED: "修改未通过复核。",
  STUDIO_SEMANTIC_PYTHON_ONLY: "代码修改目前支持已有 Python 文件。",
  STUDIO_PHASE2_DEPENDENCY: "本地策略或扩展运行组件未就绪。",
  STUDIO_DOCUMENT_INVALID: "无法读取该文档，请检查路径、格式和大小。",
  STUDIO_DOCUMENT_FORMAT: "此文档格式暂不支持。",
  STUDIO_PDF_PARSER_UNAVAILABLE: "本机尚未安装 PDF 解析组件。",
  STUDIO_SKILL_NOT_FOUND: "未找到指定的项目技能。",
  STUDIO_TOOL_UNAVAILABLE: "所需的本地工具不可用。",
  STUDIO_RUN_EXISTS: "上一条回复仍在生成中。",
  STUDIO_CONFIRM_REQUIRED: "请先完成操作确认。",
  STUDIO_REVISION_CHANGED: "工作台已更新，刷新后可重新确认。",
  STUDIO_RELEASE_CHANGED: "版本状态已更新，刷新后可重新确认。",
  STUDIO_BACKEND_INCOMPATIBLE: "所选前端构建需要更新后的后端服务，请先重启 18767 后端。",
  STUDIO_SNAPSHOT_INVALID: "快照校验未通过。",
  STUDIO_ANCHOR_MISMATCH: "选区内容已变动，请重新划词后再微调。",
  STUDIO_CANVAS_UNDO_EMPTY: "当前已是初始版本。",
  STUDIO_CANVAS_VERSION_CONFLICT: "画布文档版本已更新，请刷新或重新打开后再修改。",
  STUDIO_CANVAS_FORBIDDEN: "当前会话无权操作该画布文档。",
  STUDIO_CANVAS_NOT_FOUND: "未找到该画布文档记录。",
  STUDIO_PROVENANCE_NOT_FOUND: "来源追踪记录不存在，请刷新后重试。",
  STUDIO_PROVENANCE_FORBIDDEN: "当前会话无权引用该来源记录。",
  STUDIO_PROVENANCE_REVISION_MISMATCH: "来源版本已更新，请重新核对后再提交。",
  STUDIO_RELAY_REVISION_CONFLICT: "接力草稿已更新，请刷新后重新确认。",
  AUTONOMY_EXECUTOR_NOT_CONFIGURED: "待配置真实执行器，已自动关闭真实业务承接。",
  DIRECT_CONNECT_BLOCKED: "已阻断裸连直出，请先绑定健康独立代理。",
  PROXY_COLLISION_BLOCKED: "检测到代理出口撞车，已拦截以防止串号。",
  INVALID_PROXY_ADDRESS: "代理地址格式无效，请填写 host:port 或 scheme://host:port。",
  AUTONOMY_RECONCILIATION_REQUIRED: "外部执行结果待对账确认，已暂停自动重跑。",
  AUTONOMY_CURSOR_CONFLICT: "任务检查点游标冲突，请刷新后查看最新状态。",
  AUTONOMY_STEP_LEASE_CONFLICT: "该步骤正在其他执行通道处理中，请稍候。",
  STUDIO_DISPATCH_IN_PROGRESS: "接力任务正在提交中，请稍候。",
  STUDIO_RELAY_LOCKED: "该接力已进入执行流程。",
  STUDIO_ANTIGRAVITY_UNAVAILABLE: "反重力通道暂未开启。",
  STUDIO_SNAPSHOT_LIMIT: "工作台快照数量已达上限。",
  STUDIO_AGENT_LIMIT: "Agent 数量已达上限。",
  STUDIO_RELAY_LIMIT: "接力记录已达上限，可先清理旧记录。",
  STUDIO_UNAVAILABLE: "本机服务暂时忙碌，请稍后重试。",
  STUDIO_WORKSPACE_UNAVAILABLE: "工作台数据暂不可读取。",
  AI_CHANNEL_AUTH_FAILED: "模型凭据未通过校验，请核对密钥。",
  AI_CHANNEL_RATE_LIMITED: "模型线路暂时限流，稍后可重试。",
  AI_CHANNEL_TIMEOUT: "响应等待时间较长，已中止本次等待，可点击重试。",
  AI_CHANNEL_UNAVAILABLE: "当前模型线路暂不可达，请稍后重试。",
  AI_CHANNEL_BAD_RESPONSE: "模型返回了未完整的响应，可点击重试。",
  DISPATCH_BUSY: "派单通道正在处理其他任务。",
  DISPATCH_PROJECT_DIRTY: "目标项目存在未清理的改动或敏感文件。",
  DISPATCH_CODEX_ENABLE_REQUIRED: "宿主 Codex 派单需要通过现有启用检查。",
  DISPATCH_SLOT_UNAVAILABLE: "当前无可用额度槽位。",
  FLEET_READ_ONLY: "Fleet 当前处于只读保护模式。",
  FLEET_MANAGED_POWER: "虚拟机电源由 Fleet 统一托管。",
  VM_SNAPSHOT_REQUIRES_POWEROFF: "请先让虚拟机完全关机后再操作快照。",
};

export class ApiError extends Error {
  constructor(readonly status: number, readonly code: string) {
    super(errors[code] || (status === 401 ? "会话已失效，请重新解锁。"
      : status === 403 ? errors.FORBIDDEN : "当前线路暂时繁忙，请稍后重试。"));
  }
}

type RequestOptions = { method?: "GET" | "POST" | "PUT" | "PATCH" | "DELETE"; body?: unknown; signal?: AbortSignal };
type ChatRequest = {
  agent_id: string;
  messages: Message[];
  run_id: string;
  preset: Preset;
  allow_cloud: boolean;
  workspace_id?: string;
  privacy?: "standard" | "local_only";
  source_refs?: SourceRef[];
};

export type PrewarmReceipt = {
  ok?: boolean;
  status: "skipped" | "connected" | "ready" | "scheduled" | "debounced" | "saturated" | "failed";
  target: string;
  provider?: string;
  model?: string;
  reason?: string;
  latency_ms?: number;
};

export type ChatEvent =
  | { type: "started" }
  | { type: "activity"; activity: "thinking" | "tool_requested"; elapsed_ms: number }
  | { type: "fallback"; provider: Provider; elapsed_ms: number }
  | { type: "continuity"; status?: "resuming"; provider: Provider; model: string; elapsed_ms: number }
  | { type: "delta"; text: string }
  | { type: "done"; provider: Provider; model: string; elapsed_ms: number; continued?: boolean; turn_id?: string; privacy?: "standard" | "local_only"; tokens_per_second?: number }
  | { type: "error"; code: string };

export type CanvasOpenResult = {
  doc_id: string;
  version: number;
  privacy: "standard" | "local_only";
  versions: Array<{ version: number; summary: string; created_at: string }>;
};

export type CanvasPatchResult =
  | {
      mode: "explain";
      doc_id: string;
      version: number;
      privacy: "standard" | "local_only";
      explanation: string;
      provider: Provider;
      model: string;
      elapsed_ms: number;
    }
  | {
      mode: "patch";
      doc_id: string;
      version: number;
      privacy: "standard" | "local_only";
      document: string;
      replacement: string;
      selection_start: number;
      selection_end: number;
      new_end: number;
      summary: string;
      hunks: DiffHunk[];
      versions: Array<{ version: number; summary: string; created_at: string }>;
      provider: Provider;
      model: string;
      elapsed_ms: number;
    };

export type CanvasUndoResult = {
  doc_id: string;
  version: number;
  privacy: "standard" | "local_only";
  document: string;
  summary: string;
  versions: Array<{ version: number; summary: string; created_at: string }>;
};

export type DiagnosticsData = {
  tenant: {
    workspace_id: string;
    account_id: string;
    memory: {
      workspace_id: string;
      account_id: string;
      memory_entries: number;
      private_memory_entries: number;
      active_cache_entries: number;
      cache_hits: number;
      cache_misses: number;
    };
  };
  global_ops_authorized?: boolean;
  global_ops?: {
    router: {
      arms: Array<{
        provider: string;
        model: string;
        posterior_mean: number;
        p50_ttft_ms: number | null;
        p95_ttft_ms: number | null;
        p50_upstream_ttft_ms?: number | null;
        p50_visible_ttft_ms?: number | null;
        p50_completion_ms: number | null;
        avg_throughput_cps: number | null;
        success_rate: number | null;
        rate_limit_rate: number;
        cooling_down: boolean;
        total_calls: number;
      }>;
    };
    prewarm: {
      requests: number;
      scheduled: number;
      succeeded: number;
      connected?: number;
      ready?: number;
      skipped?: number;
      failed: number;
      debounced: number;
      saturated: number;
      executed: number;
      in_flight: number;
      tracked_keys: number;
    };
    embedder: { model: string; bge_hits: number; fallback_hits: number; bge_available: boolean };
  };
  autonomy?: {
    tick_count: number;
    accounts: Array<{
      account_id: string;
      label: string;
      entitlement: { tier: string; pool: string };
      warming: { hmm_state: string; hawkes_intensity: number; daily_count: number; daily_limit: number };
      risk: {
        pid: { snapshot: { dispatch_weight: number; concurrency_limit: number } };
        account_breaker: { state: string };
      };
      proxy_check: { allowed: boolean; code: string };
      memory_counts: { total: number };
    }>;
    memory: {
      total_entries: number;
      isolated_accounts: number;
      embedder: { model: string; bge_hits: number };
    };
  };
};

export type Api = (<T>(path: string, options?: RequestOptions) => Promise<T>) & {
  image(path: string, signal?: AbortSignal): Promise<Blob>;
  stream: (body: ChatRequest, signal: AbortSignal, receive: (event: ChatEvent) => void) => Promise<void>;
};

export function antigravityTaskPath(taskId: string): string {
  return "/v2/admin/antigravity/tasks/" + encodeURIComponent(taskId);
}

export function apiWithToken(token = "", onUnauthorized?: () => void): Api {
  const fetchApi = (path: string, options: RequestOptions, accept = "application/json") => {
    const headers = new Headers({ Accept: accept });
    if (token) headers.set("Authorization", "Bearer " + token);
    if (options.body !== undefined) headers.set("Content-Type", "application/json");
    const deadline = AbortSignal.timeout(90000);
    const signal = options.signal ? AbortSignal.any([options.signal, deadline]) : deadline;
    return fetch(path, {
      method: options.method || "GET",
      body: options.body === undefined ? undefined : JSON.stringify(options.body),
      headers, signal, cache: "no-store", credentials: "omit", redirect: "error",
    });
  };
  const decodeError = (response: Response, decoded: unknown): never => {
    if (response.status === 401) onUnauthorized?.();
    const code = decoded && typeof decoded === "object" && "error" in decoded ? String(decoded.error) : "";
    throw new ApiError(response.status, code);
  };
  const request = async <T>(path: string, options: RequestOptions = {}) => {
    const response = await fetchApi(path, options);
    if (response.status === 204) return undefined as T;
    const type = response.headers.get("Content-Type") || "";
    const decoded: unknown = type.includes("application/json") ? await response.json().catch(() => null) : null;
    if (!response.ok) decodeError(response, decoded);
    if (decoded === null) throw new ApiError(502, "BAD_RESPONSE");
    return decoded as T;
  };
  const image = async (path: string, signal?: AbortSignal) => {
    const response = await fetchApi(path, { signal }, "image/png");
    if (!response.ok) decodeError(response, await response.json().catch(() => null));
    if (response.headers.get("Content-Type") !== "image/png") throw new ApiError(502, "BAD_RESPONSE");
    return response.blob();
  };
  return Object.assign(request, { image, stream: async (body: ChatRequest, signal: AbortSignal, receive: (event: ChatEvent) => void) => {
    const response = await fetchApi("/api/studio/chat/stream", { method: "POST", body, signal }, "application/x-ndjson");
    if (!response.ok) decodeError(response, await response.json().catch(() => null));
    await consumeChatStream(response, receive);
  } });
}

export async function consumeChatStream(response: Response, receive: (event: ChatEvent) => void) {
  if (!response.body || !response.headers.get("Content-Type")?.includes("application/x-ndjson")) throw new ApiError(502, "BAD_RESPONSE");
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let finished = false;
  try {
    while (!finished) {
      const { done, value } = await reader.read();
      buffer += decoder.decode(value, { stream: !done });
      const lines = buffer.split("\n");
      buffer = lines.pop() || "";
      if (buffer.length > 128000) throw new ApiError(502, "BAD_RESPONSE");
      for (const line of lines) {
        if (!line) continue;
        const event = JSON.parse(line) as ChatEvent;
        if (event.type === "error") throw new ApiError(502, event.code);
        receive(event);
        if (event.type === "done") finished = true;
      }
      if (done && !finished) throw new ApiError(502, "BAD_RESPONSE");
    }
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

export function messageFor(error: unknown) {
  if (error instanceof ApiError) return error.message;
  if (error instanceof DOMException && error.name === "TimeoutError") return "等待时间较长，请稍后重试。";
  return "暂未连接到本机服务，请稍后重试。";
}

export type Resource<T> = { data?: T; error?: string; pending: boolean; reload: () => void };

export function useResource<T>(api: Api, path: string | null, refresh = 0): Resource<T> {
  const [version, setVersion] = useState(0);
  const [state, setState] = useState<{ api: Api; path: string; data?: T; error?: string; version: number; refresh: number }>();
  useEffect(() => {
    if (!path) return;
    const controller = new AbortController();
    api<T>(path, { signal: controller.signal }).then(
      data => { if (!controller.signal.aborted) setState({ api, path, data, version, refresh }); },
      error => {
        if (!controller.signal.aborted) setState(previous => ({
          api, path, data: previous?.path === path && previous.api === api ? previous.data : undefined,
          error: messageFor(error), version, refresh,
        }));
      },
    );
    return () => controller.abort();
  }, [api, path, version, refresh]);
  const current = state?.path === path && state.api === api ? state : undefined;
  return {
    data: current?.data,
    error: current?.error,
    pending: Boolean(path && (!current || current.version !== version || current.refresh !== refresh)),
    reload: useCallback(() => setVersion(n => n + 1), []),
  };
}

export function displayTime(value?: string | null) {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "—";
  return new Intl.DateTimeFormat("zh-CN", { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }).format(date);
}

export function diskSize(bytes: number) {
  const gib = bytes / 1024 ** 3;
  return gib >= 1024 ? (gib / 1024).toFixed(2) + " TiB" : gib.toFixed(1) + " GiB";
}
