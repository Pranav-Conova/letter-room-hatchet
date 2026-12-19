"""Export Claude Code session transcripts to readable, redacted Markdown for reviewers.

Claude Code keeps each session as JSONL under ~/.claude/projects/<project>/.
This turns chosen sessions into transcripts/<date>-<id>.md with:
  - every user message and every assistant reply,
  - each tool call (name + input) and a shortened tool result,
and removes private details: e-mail addresses, API keys / tokens and the
local Windows user name (plus any words listed in .transcript-redact,
which git ignores). Internal reasoning and system reminders are left out.

    python scripts/export_transcripts.py                 # default sessions below
    python scripts/export_transcripts.py <session-id> ...
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Claude Code names the folder after the repo path, with ":", "\\", "/" and spaces turned into "-".
PROJECT_DIR = Path.home() / ".claude" / "projects" / re.sub(r"[:\\/ ]", "-", str(ROOT))
OUT_DIR = ROOT / "transcripts"

# Sessions with real work in them (a one-line "hi" session is skipped).
DEFAULT_SESSIONS = [
    "45268cd8-e49f-4ded-b3c7-b9cac16fa35e",  # main build session: design -> sims -> tests -> desk -> evals
    "161b3d34-9694-40fe-bfbd-c591e240f8ef",  # demo video script
]

RESULT_LIMIT = 1500   # characters of each tool result to keep
INPUT_LIMIT = 3000    # characters of each tool input to keep

# Public addresses that may stay (commit trailer, brief contact, Hatchet demo login).
_ALLOWED_EMAILS = {"noreply@anthropic.com", "aqueel@althio.ai", "admin@example.com"}
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_SECRETS = [
    re.compile(r"gsk_[A-Za-z0-9]{8,}"),                       # Groq keys
    re.compile(r"sk-(?:ant-)?[A-Za-z0-9_-]{16,}"),            # Anthropic / OpenAI style keys
    re.compile(r"gh[opsu]_[A-Za-z0-9]{8,}"),                  # GitHub tokens
    re.compile(r"AIza[0-9A-Za-z_-]{20,}"),                    # Google keys
    re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{5,}"),  # JWTs (Hatchet token)
]
# The local user name comes from the home folder, so it is never written in this file.
_USER = re.compile(re.escape(Path.home().name), re.IGNORECASE)


# Extra private words (one per line), kept out of git: e.g. parts of an e-mail address.
REDACT_FILE = ROOT / ".transcript-redact"
_EXTRA = [
    re.compile(re.escape(word), re.IGNORECASE)
    for word in (REDACT_FILE.read_text(encoding="utf-8").split() if REDACT_FILE.exists() else [])
]


def redact(text: str) -> str:
    for pattern in _EXTRA:
        text = pattern.sub("[redacted]", text)
    text = _EMAIL.sub(lambda m: m.group(0) if m.group(0).lower() in _ALLOWED_EMAILS else "[email redacted]", text)
    for pattern in _SECRETS:
        text = pattern.sub("[secret redacted]", text)
    return _USER.sub("<user>", text)


def _short(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[:limit] + f"\n… [{len(text) - limit} more characters cut]"


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    parts = []
    for block in content or []:
        if isinstance(block, dict) and block.get("type") == "text":
            parts.append(block.get("text", ""))
    return "\n".join(parts)


def _fence(text: str) -> str:
    return "````\n" + text.replace("````", "``\u200b``") + "\n````"


def export(session_id: str) -> Path:
    src = PROJECT_DIR / f"{session_id}.jsonl"
    lines: list[str] = []
    first_ts = ""
    for raw in src.read_text(encoding="utf-8").splitlines():
        try:
            entry = json.loads(raw)
        except json.JSONDecodeError:
            continue
        kind = entry.get("type")
        if kind not in {"user", "assistant"} or entry.get("isMeta"):
            continue
        ts = (entry.get("timestamp") or "")[:16].replace("T", " ")
        first_ts = first_ts or ts
        content = entry.get("message", {}).get("content")

        if kind == "user":
            if entry.get("isCompactSummary"):
                lines.append(f"### Context summary ({ts})\n\n_The session ran long; Claude Code summarised the earlier part:_\n\n{_fence(_short(_text_of(content), 6000))}\n")
                continue
            # Tool results come back as user entries.
            if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        body = block.get("content")
                        body = _text_of(body) if not isinstance(body, str) else body
                        lines.append(f"<details><summary>result</summary>\n\n{_fence(_short(body, RESULT_LIMIT))}\n\n</details>\n")
                continue
            text = _text_of(content).strip()
            if not text or text.startswith("<system-reminder>") or text.startswith("<local-command"):
                continue
            text = re.sub(r"<system-reminder>.*?</system-reminder>", "", text, flags=re.S).strip()
            if text:
                lines.append(f"## User ({ts})\n\n{text}\n")
            continue

        # assistant
        for block in content or []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text" and block.get("text", "").strip():
                lines.append(f"**Claude:**\n\n{block['text'].strip()}\n")
            elif block.get("type") == "tool_use":
                args = block.get("input", {})
                desc = args.get("description") if isinstance(args, dict) else None
                shown = json.dumps(args, indent=2, ensure_ascii=False)
                title = f"tool: {block.get('name')}" + (f" — {desc}" if desc else "")
                lines.append(f"<details><summary>{title}</summary>\n\n{_fence(_short(shown, INPUT_LIMIT))}\n\n</details>\n")

    header = (
        f"# Claude Code session {session_id[:8]}\n\n"
        f"Started {first_ts}. Exported with `scripts/export_transcripts.py`: tool results are shortened, "
        "internal reasoning and system reminders are omitted, and e-mail addresses, API keys, tokens and the "
        "local user name are redacted.\n\n---\n"
    )
    OUT_DIR.mkdir(exist_ok=True)
    out = OUT_DIR / f"{first_ts[:10]}-{session_id[:8]}.md"
    out.write_text(redact(header + "\n".join(lines)), encoding="utf-8")
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("sessions", nargs="*", default=DEFAULT_SESSIONS)
    args = ap.parse_args(argv)
    for sid in args.sessions:
        out = export(sid)
        print(f"{sid[:8]} -> {out.relative_to(ROOT)} ({out.stat().st_size // 1024} KB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
