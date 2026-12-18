import type { LetterStatus } from "../api";

const STATUS_MAP: Record<LetterStatus, { label: string; cls: string }> = {
  queued: { label: "Queued", cls: "tag-info" },
  reading: { label: "Reading", cls: "tag-info" },
  needs_elf: { label: "Needs you", cls: "tag-bad" },
  in_progress: { label: "In progress", cls: "tag-info" },
  booked: { label: "Booked", cls: "tag-ok" },
  refused: { label: "Kindly refused", cls: "tag-muted" },
  expired: { label: "Expired", cls: "tag-warn" },
};

export function StatusBadge({ status }: { status: LetterStatus }) {
  const meta = STATUS_MAP[status] ?? { label: status, cls: "tag-muted" };
  return <span className={`tag ${meta.cls}`}>{meta.label}</span>;
}

export function StepBadge({ status }: { status: string }) {
  const cls =
    status === "done"
      ? "tag-ok"
      : status === "failed"
        ? "tag-bad"
        : status === "waiting" || status === "retrying"
          ? "tag-warn"
          : status === "running"
            ? "tag-info"
            : "tag-muted";
  return <span className={`tag ${cls}`}>{status}</span>;
}
