export type LetterStatus =
  | "queued"
  | "reading"
  | "needs_elf"
  | "in_progress"
  | "booked"
  | "refused"
  | "expired";

export interface LetterRow {
  case_ref: string;
  child: string;
  body: string;
  status: LetterStatus;
  decision: "grant" | "refuse" | "ask_elf" | null;
  sku: string | null;
  request_summary: string | null;
  reason: string | null;
  confidence: number | null;
  candidates: string[];
  letter_text: string | null;
  outcome: "booked" | "refused" | null;
  workflow_run_id: string | null;
  status_message: string | null;
  created_at: string;
  updated_at: string;
}

export interface StepRow {
  case_ref: string;
  step_name: string;
  step_order: number;
  status: "pending" | "running" | "waiting" | "retrying" | "done" | "skipped" | "failed";
  attempt: number;
  detail: string | null;
  started_at: string | null;
  finished_at: string | null;
  updated_at: string;
}

export interface ToolCallRow {
  case_ref: string;
  service: string;
  op: string;
  sku: string;
  idempotency_key: string;
  status: "running" | "retrying" | "done" | "failed";
  attempt: number;
  replayed: boolean;
  duration_ms: number | null;
  last_error: string | null;
  started_at: string;
  updated_at: string;
}

export interface ApprovalRow {
  case_ref: string;
  status: "pending" | "overdue" | "approved" | "refused" | "expired";
  is_overdue: boolean;
  request_summary: string | null;
  reason: string | null;
  candidates: string[];
  proposed_sku: string | null;
  proposed_reply: string | null;
  decided_sku: string | null;
  decided_reply: string | null;
  decided_by: string | null;
  created_at: string;
  overdue_at: string;
  decided_at: string | null;
  child?: string;
  body?: string;
  confidence?: number | null;
}

export interface CatalogItem {
  sku: string;
  name: string;
  stock: number;
}

export interface LetterDetail {
  letter: LetterRow;
  steps: StepRow[];
  tool_calls: ToolCallRow[];
  approval: ApprovalRow | null;
}

export type InboxView = "needs-you" | "in-progress" | "done" | "all";

async function requestJson<T>(url: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(url, {
    headers: { "Content-Type": "application/json", ...(init?.headers ?? {}) },
    ...init,
  });
  if (!resp.ok) {
    let message = `Request failed (${resp.status})`;
    try {
      const data = await resp.json();
      if (data?.detail) message = String(data.detail);
    } catch {
      // ignore non-JSON body
    }
    throw new Error(message);
  }
  return resp.json() as Promise<T>;
}

export function fetchLetters(view: InboxView, q: string) {
  const params = new URLSearchParams({ view });
  if (q.trim()) params.set("q", q.trim());
  return requestJson<{ letters: LetterRow[]; counts: Record<InboxView, number> }>(
    `/api/letters?${params.toString()}`
  );
}

export function submitLetter(payload: { case_ref?: string; child: string; body: string }) {
  return requestJson<{ letter: LetterRow; workflow_run_id: string | null }>("/api/letters", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function fetchLetterDetail(caseRef: string) {
  return requestJson<LetterDetail>(`/api/letters/${encodeURIComponent(caseRef)}`);
}

export function fetchApprovals(status: "open" | "expired" | "decided" | "all") {
  return requestJson<{
    approvals: ApprovalRow[];
    counts: { pending_count: number; overdue_count: number };
  }>(`/api/approvals?status=${status}`);
}

export function fetchApprovalDetail(caseRef: string) {
  return requestJson<{ approval: ApprovalRow; catalog: CatalogItem[] }>(
    `/api/approvals/${encodeURIComponent(caseRef)}`
  );
}

export function submitApprovalDecision(
  caseRef: string,
  payload: { approved: boolean; sku?: string | null; letter_text?: string; elf_name?: string }
) {
  return requestJson<{ ok: boolean; approval: ApprovalRow }>(
    `/api/approvals/${encodeURIComponent(caseRef)}/decision`,
    {
      method: "POST",
      body: JSON.stringify(payload),
    }
  );
}

export function formatClockTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

export function formatRelativeAge(dateMs: number): string {
  const diffSec = Math.max(0, Math.floor((Date.now() - dateMs) / 1000));
  if (diffSec < 60) return `${diffSec}s ago`;
  const diffMin = Math.floor(diffSec / 60);
  if (diffMin < 60) return `${diffMin} min ago`;
  return `${Math.floor(diffMin / 60)}h ago`;
}

/** Snapshot behind the Flow view: recent letters plus every step and tool call. */
export interface FlowSnapshot {
  letters: LetterRow[];
  steps: StepRow[];
  tool_calls: ToolCallRow[];
}

export function fetchFlow() {
  return requestJson<FlowSnapshot>("/api/flow");
}
