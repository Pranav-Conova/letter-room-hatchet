import { useEffect, useState } from "react";
import { NavLink, Outlet, useNavigate } from "react-router-dom";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { submitLetter } from "../api";

export function Layout() {
  const [badge, setBadge] = useState({ pending_count: 0, overdue_count: 0 });
  const [composeOpen, setComposeOpen] = useState(false);
  const [caseRef, setCaseRef] = useState("");
  const [child, setChild] = useState("");
  const [body, setBody] = useState("");
  const queryClient = useQueryClient();
  const navigate = useNavigate();

  useEffect(() => {
    const es = new EventSource("/api/approvals/events");
    es.addEventListener("badge", (ev) => {
      try {
        setBadge(JSON.parse(ev.data));
      } catch {
        // ignore malformed frame
      }
    });
    return () => es.close();
  }, []);

  const createMutation = useMutation({
    mutationFn: submitLetter,
    onSuccess: (data) => {
      setComposeOpen(false);
      setCaseRef("");
      setChild("");
      setBody("");
      queryClient.invalidateQueries({ queryKey: ["letters"] });
      navigate(`/letters/${encodeURIComponent(data.letter.case_ref)}`);
    },
  });

  return (
    <div>
      <header className="topbar">
        <div className="topbar-inner">
          <div className="brand">
            <strong>The Letter Room</strong>
            <span>Elf&apos;s Desk</span>
          </div>
          <nav className="nav">
            <NavLink to="/flow" className={({ isActive }) => (isActive ? "active" : "")}>
              Flow
            </NavLink>
            <NavLink to="/inbox" className={({ isActive }) => (isActive ? "active" : "")}>
              Inbox
            </NavLink>
            <NavLink to="/approvals" className={({ isActive }) => (isActive ? "active" : "")}>
              Approvals
              {badge.pending_count > 0 && (
                <span className="badge-count" title={`${badge.overdue_count} overdue`}>
                  {badge.pending_count}
                </span>
              )}
            </NavLink>
            <button
              type="button"
              className="btn"
              style={{ marginLeft: 8 }}
              onClick={() => setComposeOpen((v) => !v)}
            >
              + Send letter
            </button>
          </nav>
        </div>
      </header>

      <main className="container">
        {composeOpen && (
          <section className="card">
            <div className="row-between" style={{ marginBottom: 12 }}>
              <h2 style={{ margin: 0, fontSize: 18 }}>Submit a new letter</h2>
              <button type="button" className="btn" onClick={() => setComposeOpen(false)}>
                Close
              </button>
            </div>
            <form
              onSubmit={(e) => {
                e.preventDefault();
                createMutation.mutate({
                  case_ref: caseRef.trim() || undefined,
                  child,
                  body,
                });
              }}
              style={{ display: "grid", gap: 10 }}
            >
              <div className="grid-2">
                <label>
                  <div className="muted" style={{ fontSize: 13 }}>Child&apos;s name</div>
                  <input
                    className="input"
                    required
                    value={child}
                    onChange={(e) => setChild(e.target.value)}
                    placeholder="e.g. Leo"
                  />
                </label>
                <label>
                  <div className="muted" style={{ fontSize: 13 }}>Case ref (optional)</div>
                  <input
                    className="input mono"
                    value={caseRef}
                    onChange={(e) => setCaseRef(e.target.value)}
                    placeholder="Auto-generated if blank"
                  />
                </label>
              </div>
              <label>
                <div className="muted" style={{ fontSize: 13 }}>Letter body</div>
                <textarea
                  className="textarea"
                  required
                  value={body}
                  onChange={(e) => setBody(e.target.value)}
                  placeholder="Dear Santa, I would like..."
                />
              </label>
              {createMutation.isError && (
                <div className="banner-error">{(createMutation.error as Error).message}</div>
              )}
              <div>
                <button
                  type="submit"
                  className="btn btn-primary"
                  disabled={createMutation.isPending}
                >
                  {createMutation.isPending ? "Sending..." : "Send into pneumatic tube"}
                </button>
              </div>
            </form>
          </section>
        )}
        <Outlet />
      </main>
    </div>
  );
}
