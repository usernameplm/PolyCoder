import { createParser } from "eventsource-parser";

const BASE = "http://127.0.0.1:8016/desktop/v1";
export type Entry = { file_id: string; path: string };
export type Doc = Entry & { version: string; content: string };
export type Workspace = {
  name: string; workspace_id: string; mode: "mock" | "live";
  is_git_repo?: boolean; files: Entry[]; truncated: boolean;
};
export type State = "running" | "done" | "review" | "applied" | "rejected" | "undone" | "failed" | "cancelled";
export type VerificationState = "not_required" | "unverified" | "passed" | "failed" | "infra_error";
export type ApprovalState = "not_required" | "pending" | "accepted" | "rejected" | "stale";

export type TestReportSummary = {
  report_id: string;
  patch_id: string;
  base_commit: string;
  command: string;
  exit_code: number | null;
  f2p_passed: boolean;
  p2p_passed: boolean;
  is_acceptable: boolean;
  fail_to_pass: string[];
  pass_to_pass: string[];
};

export type Summary = {
  run_id: string; session_id: string; file_id: string; path: string;
  started_at: string; question: string; status: State; is_repo_run?: boolean;
};
export type Step = { id: string; agent: string; depends_on: string[]; state: string };
export type Log = {
  seq: number; at: string; kind: string; task_id: string;
  agent: string; plan_version: number; detail: string;
};
export type Run = Summary & {
  seq: number; plan_version: number; base_version: string;
  tasks: Step[]; events: Log[]; output: string;
  usage: { input_tokens?: number; output_tokens?: number; turns?: number;
           estimated_cost_usd?: number; failure_counts?: Record<string, number> };
  proposal: { before: string; after: string; proposal_version: string } | null;
  verification?: VerificationState;
  approval?: ApprovalState;
  patch_id?: string | null;
  changed_files?: string[];
  unified_diff?: string | null;
  test_report?: TestReportSummary | null;
  checkpoint_id?: string | null;
  recovery_count?: number;
};
export type Start = {
  request_id: string; session_id: string; question: string; file_id: string; base_version: string;
  allow_model: boolean;
};
export type RepoStart = {
  request_id: string; session_id: string; question: string;
  approved_paths: string[]; official_test_paths: string[];
  test_command: string; fail_to_pass: string[]; pass_to_pass: string[];
  base_commit?: string; run_mode?: "single_agent" | "dag"; allow_model: boolean;
};
export type RepoInfo = { is_git_repo: boolean; base_commit: string; dirty_files: string[] };

export class ApiError extends Error {
  constructor(public status: number, detail: string) { super(`${status} · ${detail}`); }
}

export function client(token: string) {
  async function request(path: string, options: RequestInit = {}) {
    const headers = new Headers(options.headers);
    headers.set("Authorization", `Bearer ${token}`);
    if (options.body) headers.set("Content-Type", "application/json");
    let response: Response;
    try {
      response = await fetch(BASE + path, {
        ...options, headers, cache: "no-store", redirect: "error", credentials: "omit",
      });
    } catch (error) {
      if (options.signal?.aborted) throw error;
      throw Error("无法连接本机服务，请确认 127.0.0.1:8016 已启动");
    }
    if (!response.ok) {
      const error = await response.json().catch(() => null);
      throw new ApiError(response.status,
        typeof error?.detail === "string" ? error.detail : "请求失败，请检查输入和连接");
    }
    return response;
  }
  async function json<T>(path: string, method = "GET", data?: unknown, signal?: AbortSignal): Promise<T> {
    const response = await request(path, {
      method,
      body: data !== undefined ? JSON.stringify(data) : undefined,
      signal: signal ?? AbortSignal.timeout(12000),
    });
    return response.json();
  }

  async function watch(id: string, update: (value: Run) => void, signal: AbortSignal) {
    let seq = -1;
    const accept = (s: Run) => {
      if (!signal.aborted && s.run_id === id && s.seq > seq) {
        seq = s.seq;
        update(s);
      }
    };
    for (let attempt = 0; !signal.aborted; attempt++) {
      try {
        const state = await json<Run>(`/runs/${id}`, "GET", undefined, signal);
        accept(state);
        if (state.status !== "running") return;
        const response = await request(`/runs/${id}/events`, {
          signal,
          headers: { Accept: "text/event-stream", "Last-Event-ID": String(seq) },
        });
        if (!response.body) throw Error("没有事件流");
        let finished = false;
        const parser = createParser({ onEvent(event) {
          if (event.event !== "snapshot") return;
          const s: Run = JSON.parse(event.data);
          if (s.run_id !== id || Number(event.id) !== s.seq || s.seq <= seq) return;
          accept(s);
          finished = s.status !== "running";
        }});
        const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
        try {
          while (!finished) {
            const part = await reader.read();
            if (part.done) break;
            parser.feed(part.value);
          }
        } finally {
          await reader.cancel().catch(() => undefined);
        }
        if (finished) return;
        throw Error("连接提前结束");
      } catch (err) {
        if (signal.aborted) return;
        if (err instanceof ApiError || attempt >= 3) throw err;
        await new Promise(resolve => setTimeout(resolve, 500 * 2 ** attempt));
      }
    }
  }

  return {
    workspace: () => json<Workspace>("/workspace"),
    read: (id: string) => json<Doc>(`/files/${id}`),
    save: (file: Doc, content: string) =>
      json<Doc>(`/files/${file.file_id}`, "PUT", { base_version: file.version, content }),
    recent: (signal?: AbortSignal) => json<Summary[]>("/runs", "GET", undefined, signal),
    monitor: async <T>(path: string, reader: string, signal: AbortSignal): Promise<T> => {
      const result = await request(`/monitor/${path}`, { signal, headers: { "X-PC-Monitor": reader } });
      return result.json();
    },
    run: (id: string) => json<Run>(`/runs/${id}`),
    start: (input: Start) => json<Summary>("/runs", "POST", input),
    cancel: (id: string) => json<Run>(`/runs/${id}/cancel`, "POST"),
    decide: (s: Run, action: "accept" | "reject" | "undo") =>
      json<Run>(`/runs/${s.run_id}/decision`, "POST",
        { action, proposal_version: s.proposal!.proposal_version }),
    repoInfo: () => json<RepoInfo>("/repo/info"),
    startRepo: (input: RepoStart) => json<Summary>("/repo/runs", "POST", input),
    decideRepo: (s: Run, action: "accept" | "reject") =>
      json<Run>(`/repo/runs/${s.run_id}/decision`, "POST", { action, patch_id: s.patch_id! }),
    resumeRepo: (id: string) => json<Run>(`/repo/runs/${id}/resume`, "POST"),
    watch,
  };
}
export type Client = ReturnType<typeof client>;
