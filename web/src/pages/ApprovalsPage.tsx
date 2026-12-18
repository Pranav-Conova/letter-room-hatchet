import { useQuery } from "@tanstack/react-query";
import { Link, useSearchParams } from "react-router-dom";
import { fetchApprovals, formatClockTime } from "../api";

type ApprovalFilter = "open" | "expired" | "decided" | "all";

function asFilter(val: string | null): ApprovalFilter {
  return val === "open" || val === "expired" || val === "decided" || val === "all"
    ? val
    : "open";
}

export function ApprovalsPage() {
  const [searchParams, setSearchParams] = useSearchParams();
  const filter = asFilter(searchParams.get("status"));

  const { data, isLoading, isError, error, refetch } = useQuery({
    queryKey: ["approvals", filter],
    queryFn: () => fetchApprovals(filter),
    refetchInterval: 10_000,
    refetchOnWindowFocus: true,
  });

  const rows = data?.approvals ?? [];

  return (
    <section className="card">
      <div className="row-between" style={{ marginBottom: 14 }}>
        <h1 style={{ margin: 0, fontSize: 20 }}>Approvals queue</h1>
        <div className="tabs">
          {(["open", "expired", "decided", "all"] as ApprovalFilter[]).map((key) => (
            <button
              key={key}
              type="button"
              className={`tab ${filter === key ? "active" : ""}`}
              onClick={() => setSearchParams({ status: key })}
            >
              {key === "open"
                ? "Needs decision"
                : key.charAt(0).toUpperCase() + key.slice(1)}
            </button>
          ))}
        </div>
      </div>

      {isError && (
        <div className="banner-error">
          <span>{(error as Error).message}</span>
          <button type="button" className="btn" onClick={() => refetch()}>
            Retry
          </button>
        </div>
      )}

      {isLoading ? (
        <div>
          <div className="skeleton" />
          <div className="skeleton" />
        </div>
      ) : rows.length === 0 ? (
        <p className="muted" style={{ margin: "16px 0" }}>
          Nothing needs you right now.
        </p>
      ) : (
        <table>
          <thead>
            <tr>
              <th>Case</th>
              <th>Child</th>
              <th>Summary / Reason</th>
              <th>Waiting since</th>
              <th>Status</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {rows.map((ap) => (
              <tr key={ap.case_ref}>
                <td className="mono">
                  <Link to={`/approvals/${encodeURIComponent(ap.case_ref)}`}>
                    {ap.case_ref}
                  </Link>
                </td>
                <td>{ap.child ?? "—"}</td>
                <td>
                  <div>{ap.request_summary ?? "—"}</div>
                  <div className="muted" style={{ fontSize: 12 }}>
                    {ap.reason ?? ""}
                  </div>
                </td>
                <td>{formatClockTime(ap.created_at)}</td>
                <td>
                  {ap.is_overdue ? (
                    <span className="tag tag-bad">Overdue (&gt;4h)</span>
                  ) : (
                    <span className="tag tag-warn">{ap.status}</span>
                  )}
                </td>
                <td>
                  <Link
                    to={`/approvals/${encodeURIComponent(ap.case_ref)}`}
                    className="btn"
                  >
                    Open
                  </Link>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
}
