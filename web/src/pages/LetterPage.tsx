import { useEffect, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useParams } from "react-router-dom";
import {
  fetchLetterDetail,
  formatClockTime,
  formatRelativeAge,
  type LetterDetail,
} from "../api";
import { StatusBadge, StepBadge } from "../components/StatusBadge";

const TERMINAL = new Set(["booked", "refused", "expired"]);

export function LetterPage() {
  const { caseRef = "" } = useParams();
  const queryClient = useQueryClient();
  const [sseDisconnected, setSseDisconnected] = useState(false);
  const [lastUpdateAt, setLastUpdateAt] = useState<number>(Date.now());
  const [, setTick] = useState(0);

  const { data, isLoading, isError, error, refetch } = useQuery({
    queryKey: ["letter", caseRef],
    queryFn: () => fetchLetterDetail(caseRef),
    enabled: Boolean(caseRef),
  });

  const status = data?.letter.status;
  const inFlight = Boolean(status && !TERMINAL.has(status));

  useEffect(() => {
    if (!caseRef || !inFlight) return;
    const es = new EventSource(`/api/letters/${encodeURIComponent(caseRef)}/events`);
    es.onopen = () => {
      setSseDisconnected(false);
      setLastUpdateAt(Date.now());
    };
    es.addEventListener("letter", (ev) => {
      try {
        const snapshot: LetterDetail = JSON.parse(ev.data);
        queryClient.setQueryData(["letter", caseRef], snapshot);
        setSseDisconnected(false);
        setLastUpdateAt(Date.now());
      } catch {
        // ignore malformed event
      }
    });
    es.addEventListener("ping", () => {
      setSseDisconnected(false);
      setLastUpdateAt(Date.now());
    });
    es.onerror = () => {
      setSseDisconnected(true);
    };
    return () => es.close();
  }, [caseRef, inFlight, queryClient]);

  useEffect(() => {
    if (!sseDisconnected) return;
    const id = window.setInterval(() => setTick((t) => t + 1), 10_000);
    return () => window.clearInterval(id);
  }, [sseDisconnected]);

  if (isLoading) {
    return (
      <section className="card">
        <div className="skeleton" />
        <div className="skeleton" />
        <div className="skeleton" />
      </section>
    );
  }

  if (isError || !data) {
    return (
      <div className="banner-error">
        <span>{isError ? (error as Error).message : "Letter not found."}</span>
        <button type="button" className="btn" onClick={() => refetch()}>
          Retry
        </button>
      </div>
    );
  }

  const { letter, steps, tool_calls: toolCalls } = data;

  return (
    <div>
      {sseDisconnected && inFlight && (
        <div className="banner-warn">
          Reconnecting… last update {formatRelativeAge(lastUpdateAt)}
        </div>
      )}

      <section className="card">
        <div className="row-between" style={{ marginBottom: 12 }}>
          <div>
            <div className="muted" style={{ fontSize: 13 }}>
              <Link to="/inbox">← Back to Inbox</Link>
            </div>
            <h1 style={{ margin: "4px 0 0", fontSize: 22 }}>
              <span className="mono">{letter.case_ref}</span> · {letter.child}
            </h1>
          </div>
          <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
            <StatusBadge status={letter.status} />
            {letter.status === "needs_elf" && (
              <Link
                to={`/approvals/${encodeURIComponent(letter.case_ref)}`}
                className="btn btn-primary"
              >
                Decide now
              </Link>
            )}
          </div>
        </div>

        {letter.status_message && (
          <p className="muted" style={{ marginTop: 0 }}>
            {letter.status_message}
          </p>
        )}

        <div className="quote-box">{letter.body}</div>
      </section>

      <section className="card">
        <h2 style={{ marginTop: 0, fontSize: 17 }}>Agent reading</h2>
        <div className="grid-2">
          <div>
            <div>
              <strong>Summary:</strong> {letter.request_summary ?? "Pending"}
            </div>
            <div>
              <strong>Reason:</strong> {letter.reason ?? "—"}
            </div>
          </div>
          <div>
            <div>
              <strong>Decision:</strong> {letter.decision ?? "—"}
            </div>
            <div>
              <strong>SKU:</strong>{" "}
              <span className="mono">{letter.sku ?? "—"}</span>
              {letter.confidence != null && (
                <span className="muted"> (confidence {letter.confidence.toFixed(2)})</span>
              )}
            </div>
          </div>
        </div>
      </section>

      <section className="card">
        <h2 style={{ marginTop: 0, fontSize: 17 }}>Step timeline</h2>
        {steps.length === 0 ? (
          <p className="muted">Waiting for worker to start steps.</p>
        ) : (
          <div className="timeline">
            {steps.map((step) => (
              <div key={step.step_name} className="step-box">
                <div className="row-between" style={{ marginBottom: 6 }}>
                  <strong className="mono">{step.step_name}</strong>
                  <StepBadge status={step.status} />
                </div>
                <div className="muted" style={{ fontSize: 12 }}>
                  Attempt {step.attempt}
                  {step.finished_at ? ` · ${formatClockTime(step.finished_at)}` : ""}
                </div>
                {step.detail && (
                  <div style={{ fontSize: 13, marginTop: 4 }}>{step.detail}</div>
                )}
              </div>
            ))}
          </div>
        )}
      </section>

      <section className="card">
        <h2 style={{ marginTop: 0, fontSize: 17 }}>Tool calls</h2>
        {toolCalls.length === 0 ? (
          <p className="muted" style={{ margin: 0 }}>
            No simulator tool calls made.
          </p>
        ) : (
          <table>
            <thead>
              <tr>
                <th>Service / Op</th>
                <th>SKU</th>
                <th>State</th>
                <th>Attempts</th>
                <th>Duration</th>
                <th>Idempotency key</th>
                <th>Last error</th>
              </tr>
            </thead>
            <tbody>
              {toolCalls.map((tc) => (
                <tr key={`${tc.service}:${tc.op}`}>
                  <td className="mono">
                    {tc.service}/{tc.op}
                  </td>
                  <td className="mono">{tc.sku}</td>
                  <td>
                    <StepBadge status={tc.status} />{" "}
                    {tc.replayed && <span className="tag tag-info">replayed</span>}
                  </td>
                  <td>{tc.attempt}</td>
                  <td>{tc.duration_ms != null ? `${tc.duration_ms} ms` : "—"}</td>
                  <td className="mono muted">{tc.idempotency_key}</td>
                  <td className="muted">{tc.last_error ?? "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>

      {letter.letter_text && (
        <section className="card">
          <h2 style={{ marginTop: 0, fontSize: 17 }}>Reply to {letter.child}</h2>
          <div className="quote-box">{letter.letter_text}</div>
        </section>
      )}
    </div>
  );
}
