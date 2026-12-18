import { useQuery } from "@tanstack/react-query";
import { Link, useSearchParams } from "react-router-dom";
import { fetchLetters, formatClockTime, type InboxView } from "../api";
import { StatusBadge } from "../components/StatusBadge";

const VIEWS: { key: InboxView; label: string }[] = [
  { key: "needs-you", label: "Needs you" },
  { key: "in-progress", label: "In progress" },
  { key: "done", label: "Done" },
  { key: "all", label: "All" },
];

function isInboxView(val: string | null): val is InboxView {
  return val === "needs-you" || val === "in-progress" || val === "done" || val === "all";
}

export function InboxPage() {
  const [searchParams, setSearchParams] = useSearchParams();
  const rawView = searchParams.get("view");
  const view: InboxView = isInboxView(rawView) ? rawView : "needs-you";
  const queryText = searchParams.get("q") ?? "";

  const { data, isLoading, isError, error, refetch } = useQuery({
    queryKey: ["letters", view, queryText],
    queryFn: () => fetchLetters(view, queryText),
    refetchInterval: 10_000,
    refetchOnWindowFocus: true,
  });

  const setView = (nextView: InboxView) => {
    const next = new URLSearchParams(searchParams);
    next.set("view", nextView);
    setSearchParams(next);
  };

  const setSearch = (q: string) => {
    const next = new URLSearchParams(searchParams);
    if (q) next.set("q", q);
    else next.delete("q");
    setSearchParams(next, { replace: true });
  };

  const counts = data?.counts;
  const letters = data?.letters ?? [];

  return (
    <section className="card">
      <div className="row-between" style={{ marginBottom: 14 }}>
        <div className="tabs">
          {VIEWS.map((tab) => (
            <button
              key={tab.key}
              type="button"
              className={`tab ${view === tab.key ? "active" : ""}`}
              onClick={() => setView(tab.key)}
            >
              {tab.label}
              {counts ? ` (${counts[tab.key] ?? 0})` : ""}
            </button>
          ))}
        </div>
        <input
          className="input"
          style={{ maxWidth: 260 }}
          placeholder="Search case ref or child..."
          value={queryText}
          onChange={(e) => setSearch(e.target.value)}
        />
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
          <div className="skeleton" />
        </div>
      ) : letters.length === 0 ? (
        <p className="muted" style={{ padding: "18px 0", margin: 0 }}>
          {view === "needs-you"
            ? "Nothing needs you right now."
            : "No letters in this view yet."}
        </p>
      ) : (
        <table>
          <thead>
            <tr>
              <th>Case</th>
              <th>Child</th>
              <th>Status</th>
              <th>Gift / Wish</th>
              <th>What&apos;s happening</th>
              <th>Updated</th>
            </tr>
          </thead>
          <tbody>
            {letters.map((row) => (
              <tr key={row.case_ref}>
                <td className="mono">
                  <Link to={`/letters/${encodeURIComponent(row.case_ref)}`}>{row.case_ref}</Link>
                </td>
                <td>{row.child}</td>
                <td>
                  <StatusBadge status={row.status} />
                </td>
                <td>
                  {row.sku ? (
                    <span className="mono">{row.sku}</span>
                  ) : (
                    <span className="muted">{row.request_summary ?? "—"}</span>
                  )}
                </td>
                <td className="muted">
                  {row.status === "needs_elf" ? (
                    <Link to={`/approvals/${encodeURIComponent(row.case_ref)}`}>
                      Waiting for your decision since {formatClockTime(row.updated_at)} →
                    </Link>
                  ) : (
                    row.status_message ?? "—"
                  )}
                </td>
                <td className="muted">{formatClockTime(row.updated_at)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
}
