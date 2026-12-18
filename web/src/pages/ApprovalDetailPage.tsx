import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useNavigate, useParams } from "react-router-dom";
import {
  fetchApprovalDetail,
  formatClockTime,
  submitApprovalDecision,
} from "../api";

export function ApprovalDetailPage() {
  const { caseRef = "" } = useParams();
  const navigate = useNavigate();
  const queryClient = useQueryClient();

  const { data, isLoading, isError, error, refetch } = useQuery({
    queryKey: ["approval", caseRef],
    queryFn: () => fetchApprovalDetail(caseRef),
    enabled: Boolean(caseRef),
  });

  const [selectedSku, setSelectedSku] = useState<string>("");
  const [replyDraft, setReplyDraft] = useState<string>("");
  const [elfName, setElfName] = useState<string>("Elf on Duty");

  useEffect(() => {
    if (!data) return;
    const ap = data.approval;
    setSelectedSku(ap.proposed_sku ?? ap.candidates[0] ?? data.catalog[0]?.sku ?? "");
    setReplyDraft(ap.proposed_reply ?? "");
  }, [data]);

  const decisionMutation = useMutation({
    mutationFn: (approved: boolean) =>
      submitApprovalDecision(caseRef, {
        approved,
        sku: approved ? selectedSku : null,
        letter_text: replyDraft,
        elf_name: elfName,
      }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["approvals"] });
      queryClient.invalidateQueries({ queryKey: ["letters"] });
      queryClient.invalidateQueries({ queryKey: ["letter", caseRef] });
      navigate(`/letters/${encodeURIComponent(caseRef)}`);
    },
  });

  if (isLoading) {
    return (
      <section className="card">
        <div className="skeleton" />
        <div className="skeleton" />
      </section>
    );
  }

  if (isError || !data) {
    return (
      <div className="banner-error">
        <span>{isError ? (error as Error).message : "Approval not found."}</span>
        <button type="button" className="btn" onClick={() => refetch()}>
          Retry
        </button>
      </div>
    );
  }

  const { approval, catalog } = data;
  const isOpen = approval.status === "pending" || approval.status === "overdue";

  return (
    <div className="grid-2">
      <section className="card">
        <div className="muted" style={{ fontSize: 13 }}>
          <Link to="/approvals">← Back to Approvals</Link>
        </div>
        <h1 style={{ margin: "6px 0 4px", fontSize: 22 }}>
          <span className="mono">{approval.case_ref}</span> · {approval.child}
        </h1>
        <div className="muted" style={{ fontSize: 13, marginBottom: 12 }}>
          Waiting since {formatClockTime(approval.created_at)}
          {approval.is_overdue && (
            <span className="tag tag-bad" style={{ marginLeft: 8 }}>
              Overdue
            </span>
          )}
        </div>

        <h3 style={{ marginBottom: 6 }}>Child&apos;s letter</h3>
        <div className="quote-box" style={{ marginBottom: 16 }}>
          {approval.body}
        </div>

        <h3 style={{ marginBottom: 6 }}>Why the agent asked you</h3>
        <p style={{ marginTop: 0 }}>
          <strong>{approval.request_summary}</strong>
          <br />
          <span className="muted">{approval.reason}</span>
        </p>
      </section>

      <section className="card">
        <h2 style={{ marginTop: 0, fontSize: 18 }}>Your decision</h2>
        {!isOpen && (
          <div className="banner-warn">
            Already marked as <strong>{approval.status}</strong>
            {approval.decided_by ? ` by ${approval.decided_by}` : ""}.
          </div>
        )}

        <label style={{ display: "block", marginBottom: 12 }}>
          <div className="muted" style={{ fontSize: 13, marginBottom: 4 }}>
            Choose gift from Stockroom (with live stock)
          </div>
          <select
            className="select"
            disabled={!isOpen || decisionMutation.isPending}
            value={selectedSku}
            onChange={(e) => setSelectedSku(e.target.value)}
          >
            {catalog.map((item) => {
              const isCandidate = approval.candidates.includes(item.sku);
              return (
                <option key={item.sku} value={item.sku}>
                  {isCandidate ? "★ " : ""}
                  {item.name} ({item.sku}) — {item.stock} in stock
                </option>
              );
            })}
          </select>
        </label>

        <label style={{ display: "block", marginBottom: 12 }}>
          <div className="muted" style={{ fontSize: 13, marginBottom: 4 }}>
            Reply to {approval.child}
          </div>
          <textarea
            className="textarea"
            disabled={!isOpen || decisionMutation.isPending}
            value={replyDraft}
            onChange={(e) => setReplyDraft(e.target.value)}
          />
        </label>

        <label style={{ display: "block", marginBottom: 14 }}>
          <div className="muted" style={{ fontSize: 13, marginBottom: 4 }}>
            Elf on duty
          </div>
          <input
            className="input"
            disabled={!isOpen || decisionMutation.isPending}
            value={elfName}
            onChange={(e) => setElfName(e.target.value)}
          />
        </label>

        {decisionMutation.isError && (
          <div className="banner-error">{(decisionMutation.error as Error).message}</div>
        )}

        <div style={{ display: "flex", gap: 10 }}>
          <button
            type="button"
            className="btn btn-primary"
            disabled={!isOpen || !selectedSku || decisionMutation.isPending}
            onClick={() => decisionMutation.mutate(true)}
          >
            Approve &amp; fulfill
          </button>
          <button
            type="button"
            className="btn btn-danger"
            disabled={!isOpen || decisionMutation.isPending}
            onClick={() => decisionMutation.mutate(false)}
          >
            Kindly refuse
          </button>
        </div>
      </section>
    </div>
  );
}
