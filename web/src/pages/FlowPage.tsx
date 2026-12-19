import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { fetchFlow } from "../api";
import type { FlowSnapshot, LetterRow, StepRow, ToolCallRow } from "../api";

/*
 * Flow view: every letter is a coloured token that travels across three columns.
 *
 *   Letters (left)  ->  Worker + Outcome store (middle)  ->  Simulators (right)
 *
 * Where a token sits comes only from the read model the worker already writes
 * (steps + tool_calls), streamed live from GET /api/flow/events.
 */

// Every place a token can stand. "letter" means "still at home in the left column".
type Station =
  | "letter"
  | "read"
  | "elf_gate"
  | "finish"
  | "compensate"
  | "stockroom"
  | "workshop"
  | "sleigh"
  | "booked"
  | "refused";

// Which station a workflow step lives at.
const STEP_STATION: Record<string, Station> = {
  read: "read",
  elf_gate: "elf_gate",
  reserve: "stockroom",
  build: "workshop",
  book: "sleigh",
  finish: "finish",
  compensate: "compensate",
};

const ACTIVE_STEP_STATUSES = new Set(["running", "waiting", "retrying", "failed"]);
const DONE_LETTER_STATUSES = new Set(["booked", "refused", "expired"]);

// Token look: "busy" = normal, "retrying" = a fault just hit, "waiting" = needs an Elf.
type TokenState = "idle" | "busy" | "retrying" | "waiting" | "failed" | "done";

interface Placement {
  station: Station;
  state: TokenState;
  note: string;
}

/** Work out where one letter's token stands right now. */
function placeLetter(letter: LetterRow, steps: StepRow[]): Placement {
  // Finished letters sit in the outcome store.
  if (DONE_LETTER_STATUSES.has(letter.status)) {
    const booked = letter.status === "booked";
    return {
      station: booked ? "booked" : "refused",
      state: "done",
      note: letter.status === "expired" ? "Elf never answered: kind reply sent" : `Finished: ${letter.status}`,
    };
  }

  // A step that is still running (or retrying / waiting) wins; take the furthest one.
  const active = steps
    .filter((s) => ACTIVE_STEP_STATUSES.has(s.status))
    .sort((a, b) => b.step_order - a.step_order)[0];
  if (active) {
    const state: TokenState =
      active.status === "waiting"
        ? "waiting"
        : active.status === "retrying"
          ? "retrying"
          : active.status === "failed"
            ? "failed"
            : "busy";
    const attempt = active.attempt > 1 ? ` (attempt ${active.attempt})` : "";
    return {
      station: STEP_STATION[active.step_name] ?? "read",
      state,
      note: `${active.step_name}: ${active.status}${attempt}`,
    };
  }

  // Between steps: stay at the last finished one until the next starts.
  const lastDone = steps
    .filter((s) => s.status === "done")
    .sort((a, b) => b.step_order - a.step_order)[0];
  if (lastDone) {
    return { station: STEP_STATION[lastDone.step_name] ?? "read", state: "busy", note: `${lastDone.step_name}: done` };
  }

  return { station: "letter", state: "idle", note: "Queued" };
}

/** Distinct colour per letter: golden-angle hues, alternating dark/light so neighbours differ. */
function letterColour(index: number): string {
  const lightness = index % 2 === 0 ? 40 : 55;
  return `hsl(${Math.round((index * 137.508) % 360)} 72% ${lightness}%)`;
}

const SERVICES = [
  { id: "stockroom", title: "Stockroom", op: "reserve" },
  { id: "workshop", title: "Workshop", op: "build" },
  { id: "sleigh", title: "Sleigh", op: "book" },
] as const;

type LoadState = "loading" | "live" | "reconnecting" | "error";

export function FlowPage() {
  const [snapshot, setSnapshot] = useState<FlowSnapshot | null>(null);
  const [loadState, setLoadState] = useState<LoadState>("loading");

  // ----- live data: one SSE stream sends a full snapshot on every change -----
  useEffect(() => {
    // First paint from a plain GET, so the page shows data even before the stream connects.
    let cancelled = false;
    fetchFlow()
      .then((data) => {
        if (cancelled) return;
        setSnapshot((prev) => prev ?? data);
        setLoadState((prev) => (prev === "loading" || prev === "error" ? "live" : prev));
      })
      .catch(() => {
        if (!cancelled) setLoadState((prev) => (prev === "loading" ? "error" : prev));
      });

    const es = new EventSource("/api/flow/events");
    es.addEventListener("flow", (ev) => {
      try {
        setSnapshot(JSON.parse((ev as MessageEvent).data));
        setLoadState("live");
      } catch {
        // ignore a malformed frame; the next one replaces it
      }
    });
    // EventSource reconnects by itself; we only show the state.
    es.onerror = () => setLoadState((prev) => (prev === "loading" ? "error" : "reconnecting"));
    return () => {
      cancelled = true;
      es.close();
    };
  }, []);

  // ----- derived view model -----
  const view = useMemo(() => {
    if (!snapshot) return null;
    const stepsByRef = new Map<string, StepRow[]>();
    for (const s of snapshot.steps) stepsByRef.set(s.case_ref, [...(stepsByRef.get(s.case_ref) ?? []), s]);

    const letters = snapshot.letters.map((letter, index) => {
      const steps = stepsByRef.get(letter.case_ref) ?? [];
      return {
        letter,
        colour: letterColour(index),
        placement: placeLetter(letter, steps),
        compensated: steps.some((s) => s.step_name === "compensate" && s.status === "done"),
      };
    });

    // Committed effects per simulator; a compensated letter has had them undone.
    const compensated = new Set(letters.filter((l) => l.compensated).map((l) => l.letter.case_ref));
    const committed: Record<string, ToolCallRow[]> = { stockroom: [], workshop: [], sleigh: [] };
    for (const tc of snapshot.tool_calls) {
      if (tc.status === "done" && !compensated.has(tc.case_ref) && committed[tc.service]) {
        committed[tc.service].push(tc);
      }
    }
    return { letters, committed };
  }, [snapshot]);

  const colourOf = useMemo(() => {
    const m = new Map<string, string>();
    view?.letters.forEach((l) => m.set(l.letter.case_ref, l.colour));
    return m;
  }, [view]);

  // ----- token positions: measure each station, then move tokens with a CSS transition -----
  const boardRef = useRef<HTMLDivElement>(null);
  const stationEls = useRef(new Map<string, HTMLElement>());
  const [positions, setPositions] = useState<Record<string, { x: number; y: number }>>({});
  const [layoutTick, setLayoutTick] = useState(0);

  // Ref callback factory: each station element registers itself under its key.
  const station = useCallback(
    (key: string) => (el: HTMLElement | null) => {
      if (el) stationEls.current.set(key, el);
      else stationEls.current.delete(key);
    },
    []
  );

  // Re-measure when the board changes size.
  useEffect(() => {
    if (!boardRef.current) return;
    const ro = new ResizeObserver(() => setLayoutTick((t) => t + 1));
    ro.observe(boardRef.current);
    return () => ro.disconnect();
  }, [view !== null]);

  useLayoutEffect(() => {
    const board = boardRef.current;
    if (!board || !view) return;
    const origin = board.getBoundingClientRect();
    const next: Record<string, { x: number; y: number }> = {};
    const filled = new Map<string, number>(); // tokens already placed per station
    const TOKEN = 26;

    for (const { letter, placement } of view.letters) {
      if (placement.station === "letter") {
        // A token "at home" sits at the right end of its own letter card.
        const card = stationEls.current.get(`letter:${letter.case_ref}`);
        if (!card) continue;
        const r = card.getBoundingClientRect();
        next[letter.case_ref] = { x: r.right - origin.left - TOKEN - 10, y: r.top - origin.top + (r.height - TOKEN) / 2 };
        continue;
      }
      // Elsewhere each token takes the next empty slot of its station (slots make the box grow).
      const i = filled.get(placement.station) ?? 0;
      filled.set(placement.station, i + 1);
      const slot = stationEls.current.get(`${placement.station}#${i}`);
      if (!slot) continue;
      const r = slot.getBoundingClientRect();
      next[letter.case_ref] = { x: r.left - origin.left, y: r.top - origin.top };
    }
    setPositions(next);
  }, [view, layoutTick]);

  // ----- states: loading / error / empty -----
  if (loadState === "loading" && !snapshot) {
    return <section className="card">Loading the flow…</section>;
  }
  if (loadState === "error" && !snapshot) {
    return (
      <section className="card flow-error">
        Can&apos;t reach the desk API. Is <code>docker compose up</code> running? Retrying automatically…
      </section>
    );
  }
  if (!view || view.letters.length === 0) {
    return (
      <section className="card">
        <h2 style={{ marginTop: 0 }}>No letters yet</h2>
        <p className="muted">
          Use <strong>+ Send letter</strong> above, or run <code>scripts/run_flag_pack.py</code>, and watch each letter travel here.
        </p>
      </section>
    );
  }

  const count = (s: Station) => view.letters.filter((l) => l.placement.station === s).length;

  // Invisible token-sized boxes, one per token at this station; tokens are drawn on top of them.
  const slots = (s: Station) => (
    <div className="flow-slots">
      {Array.from({ length: count(s) }, (_, i) => (
        <span key={i} className="flow-slot" ref={station(`${s}#${i}`)} />
      ))}
    </div>
  );

  return (
    <div className="flow-page">
      {loadState === "reconnecting" && (
        <div className="flow-stale">Live updates paused: reconnecting. What you see may be out of date.</div>
      )}

      <div className="flow-legend">
        <span><i className="dot busy" /> working</span>
        <span><i className="dot retrying" /> fault hit, retrying</span>
        <span><i className="dot waiting" /> waiting for an Elf</span>
        <span><span className="replay">↻</span> replayed: nothing done twice</span>
      </div>

      <div className="flow-board" ref={boardRef}>
        {/* ---------- left: letters ---------- */}
        <section className="flow-col">
          <h2 className="flow-col-title">Letters</h2>
          {view.letters.map(({ letter, colour, placement }) => (
            <Link
              key={letter.case_ref}
              to={`/letters/${encodeURIComponent(letter.case_ref)}`}
              className="flow-letter"
              ref={station(`letter:${letter.case_ref}`)}
              style={{ borderLeftColor: colour }}
            >
              <strong>{letter.child}</strong> <span className="mono muted">{letter.case_ref}</span>
              <div className="flow-letter-note">{letter.sku ?? placement.note}</div>
            </Link>
          ))}
        </section>

        {/* ---------- middle: worker + outcome store ---------- */}
        <section className="flow-col">
          <h2 className="flow-col-title">Worker</h2>
          <div className="flow-box">
            <div className="flow-station" ref={station("read")}>
              <span className="flow-station-title">Read letter (LLM)</span>
              <span className="flow-count">{count("read") || ""}</span>
              {slots("read")}
            </div>
            <div className="flow-station" ref={station("elf_gate")}>
              <span className="flow-station-title">
                Elf gate {count("elf_gate") > 0 && <Link to="/approvals">· open approvals</Link>}
              </span>
              <span className="flow-count">{count("elf_gate") || ""}</span>
              {slots("elf_gate")}
            </div>
            <div className="flow-station" ref={station("finish")}>
              <span className="flow-station-title">Writing outcome</span>
              {slots("finish")}
            </div>
            <div className="flow-station flow-station-warn" ref={station("compensate")}>
              <span className="flow-station-title">Undoing (compensate)</span>
              {slots("compensate")}
            </div>
          </div>

          <h2 className="flow-col-title">Outcome store</h2>
          <div className="flow-box">
            <div className="flow-station flow-station-good" ref={station("booked")}>
              <span className="flow-station-title">Booked</span>
              <span className="flow-count">{count("booked")}</span>
              {slots("booked")}
            </div>
            <div className="flow-station flow-station-muted" ref={station("refused")}>
              <span className="flow-station-title">Refused</span>
              <span className="flow-count">{count("refused")}</span>
              {slots("refused")}
            </div>
          </div>
        </section>

        {/* ---------- right: the three simulators ---------- */}
        <section className="flow-col">
          <h2 className="flow-col-title">Simulators</h2>
          {SERVICES.map((svc) => {
            const done = view.committed[svc.id];
            return (
              <div key={svc.id} className="flow-box">
                <div className="flow-station" ref={station(svc.id)}>
                  <span className="flow-station-title">
                    {svc.title} <span className="mono muted">/{svc.op}</span>
                  </span>
                  <span className="flow-count">{count(svc.id as Station) || ""}</span>
                  {slots(svc.id as Station)}
                </div>
                {/* One small dot per committed effect: each letter should appear once. */}
                <div className="flow-committed">
                  <span className="muted">Committed {done.length}</span>
                  {done.map((tc) => (
                    <span
                      key={tc.case_ref}
                      className="flow-pip"
                      style={{ background: colourOf.get(tc.case_ref) }}
                      title={`${tc.case_ref} ${tc.op} ${tc.sku}${tc.replayed ? " (replayed, not repeated)" : ""}`}
                    >
                      {tc.replayed ? "↻" : ""}
                    </span>
                  ))}
                </div>
              </div>
            );
          })}
        </section>

        {/* ---------- tokens: drawn over the board, moved by CSS transition ---------- */}
        <div className="flow-tokens">
          {view.letters.map(({ letter, colour, placement }) => {
            const pos = positions[letter.case_ref];
            if (!pos) return null;
            return (
              <Link
                key={letter.case_ref}
                to={`/letters/${encodeURIComponent(letter.case_ref)}`}
                className={`flow-token ${placement.state}`}
                style={{ background: colour, transform: `translate(${pos.x}px, ${pos.y}px)` }}
                title={`${letter.case_ref} · ${letter.child} · ${placement.note}`}
              >
                {letter.child.slice(0, 1).toUpperCase()}
              </Link>
            );
          })}
        </div>
      </div>
    </div>
  );
}
