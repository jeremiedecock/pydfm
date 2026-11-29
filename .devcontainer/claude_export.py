#!/usr/bin/env python3
"""Export Claude Code (VSCode extension) conversation transcripts to Markdown.

Claude Code stores each conversation session as a JSONL file under
``~/.claude/projects/<encoded-workspace-path>/<session-id>.jsonl``. This
script reads those files and renders them as readable Markdown, one file
per session.

Usage
-----
Interactive (no arguments): pick a workspace, then a session (or "all"),
from numbered menus::

    python3 claude_export.py

Non-interactive::

    python3 claude_export.py --workspace all --session all
    python3 claude_export.py -w -workspaces-notes -s 6ba26fe1-cddb-4af7-8362-051446eafb2a
    python3 claude_export.py --list
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

DEFAULT_SOURCE = Path.home() / ".claude" / "projects"
DEFAULT_OUTPUT = Path.home() / "claude-conversations"

TOOL_RESULT_COLLAPSE_THRESHOLD = 40  # lines
SYSTEM_REMINDER_RE = re.compile(r"<system-reminder>.*?</system-reminder>\s*", re.DOTALL)


def read_jsonl(path: Path) -> list[dict]:
    """Parse a JSONL transcript file, silently skipping malformed lines."""
    entries = []
    with path.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return entries


def discover_workspaces(source: Path) -> list[Path]:
    """Return workspace directories (each holding one or more session .jsonl files)."""
    if not source.is_dir():
        return []
    return sorted(p for p in source.iterdir() if p.is_dir())


def workspace_display_name(workspace_dir: Path) -> str:
    """Best-effort human-readable path for a workspace, read from a session's cwd field."""
    for session_file in sorted(workspace_dir.glob("*.jsonl")):
        for entry in read_jsonl(session_file):
            cwd = entry.get("cwd")
            if cwd:
                return cwd
        break  # only peek at the first session file for speed
    return workspace_dir.name


def session_sort_key(path: Path) -> float:
    return path.stat().st_mtime


def session_preview(entries: list[dict]) -> str:
    """First human-authored text, used as a one-line preview when listing sessions."""
    for entry in entries:
        if entry.get("type") != "user" or entry.get("isMeta"):
            continue
        content = entry.get("message", {}).get("content")
        text = extract_text(content)
        text = SYSTEM_REMINDER_RE.sub("", text).strip()
        text = re.sub(r"<[^>]+>.*?</[^>]+>", "", text, flags=re.DOTALL).strip()
        if text:
            return text.splitlines()[0][:80]
    return "(no preview)"


def extract_text(content) -> str:
    """Flatten a message's content (str or list of content blocks) to plain text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                parts.append(block.get("text", ""))
        return "\n".join(parts)
    return ""


def details_block(summary: str, body: str) -> str:
    body = body.strip("\n")
    return f"<details>\n<summary>{summary}</summary>\n\n```\n{body}\n```\n\n</details>\n"


def render_tool_result_content(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(block.get("text", ""))
            elif isinstance(block, dict) and block.get("type") == "image":
                parts.append("[image]")
        return "\n".join(parts)
    return str(content)


def build_user_block(entry: dict) -> tuple[str, list[str]]:
    """Return (role, content_lines) for a 'user' JSONL entry, without any heading.

    role is 'human' for text the person actually typed, or 'tool_result' when
    the entry is only carrying a tool call's output back to the assistant.
    """
    content = entry.get("message", {}).get("content")
    block: list[str] = []

    if isinstance(content, list) and content and all(
        isinstance(b, dict) and b.get("type") == "tool_result" for b in content
    ):
        for tr in content:
            result_text = render_tool_result_content(tr.get("content"))
            is_error = tr.get("is_error", False)
            label = "Tool result (error)" if is_error else "Tool result"
            if result_text.count("\n") > TOOL_RESULT_COLLAPSE_THRESHOLD or len(result_text) > 2000:
                block.append(details_block(label, result_text))
            else:
                block.append(f"**{label}:**\n\n```\n{result_text.strip()}\n```\n")
        return "tool_result", block

    text = extract_text(content)
    if not text.strip():
        return "human", block

    # Pull out <system-reminder> blocks into a collapsed section so the human
    # message stays readable; keep the rest (slash-command tags, etc.) inline.
    reminders = SYSTEM_REMINDER_RE.findall(text)
    text_wo_reminders = SYSTEM_REMINDER_RE.sub("", text).strip()

    if text_wo_reminders:
        block.append(text_wo_reminders + "\n")
    for reminder in reminders:
        block.append(details_block("system-reminder", reminder.strip()))
    return "human", block


def build_assistant_block(entry: dict) -> tuple[str, list[str]]:
    """Return ('assistant', content_lines) for an 'assistant' JSONL entry, without a heading."""
    content = entry.get("message", {}).get("content")
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
    block: list[str] = []
    if not isinstance(content, list):
        return "assistant", block

    for c in content:
        btype = c.get("type")
        if btype == "thinking":
            thinking = c.get("thinking", "").strip()
            if thinking:
                block.append(details_block("\U0001f4ad Thinking", thinking))
        elif btype == "text":
            text = c.get("text", "").strip()
            if text:
                block.append(text + "\n")
        elif btype == "tool_use":
            name = c.get("name", "tool")
            tool_input = json.dumps(c.get("input", {}), indent=2, ensure_ascii=False)
            block.append(details_block(f"\U0001f527 {name}", tool_input))
        # redacted_thinking and other unknown block types are skipped silently
    return "assistant", block


def session_to_markdown(session_file: Path, workspace_path: str) -> str:
    entries = read_jsonl(session_file)

    timestamps = [e["timestamp"] for e in entries if e.get("timestamp")]
    git_branches = {e["gitBranch"] for e in entries if e.get("gitBranch")}

    lines: list[str] = []
    lines.append(f"# Session Claude Code — {workspace_path}\n")
    lines.append(f"- **Session ID:** `{session_file.stem}`")
    lines.append(f"- **Workspace:** `{workspace_path}`")
    if git_branches:
        lines.append(f"- **Git branch:** {', '.join(sorted(git_branches))}")
    if timestamps:
        lines.append(f"- **Start:** {timestamps[0]}")
        lines.append(f"- **End:** {timestamps[-1]}")
    lines.append("\n---\n")

    last_role = None
    for entry in entries:
        etype = entry.get("type")
        if etype == "user":
            role, block = build_user_block(entry)
        elif etype == "assistant":
            role, block = build_assistant_block(entry)
        else:
            continue  # queue-operation, attachment, summary, etc. are not rendered

        if not block:
            continue

        if role == "human":
            if last_role != "human":
                lines.append("## \U0001f9d1 Vous\n")
            last_role = "human"
        else:  # 'assistant' or 'tool_result' both belong to Claude's turn
            if last_role != "assistant":
                lines.append("## \U0001f916 Claude\n")
            last_role = "assistant"

        lines.extend(block)

    return "\n".join(lines)


def export_session(session_file: Path, workspace_path: str, output_dir: Path) -> Path:
    entries_first_ts = None
    for entry in read_jsonl(session_file):
        if entry.get("timestamp"):
            entries_first_ts = entry["timestamp"]
            break
    date_prefix = entries_first_ts[:10] if entries_first_ts else "unknown-date"

    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", workspace_path.strip("/")) or "workspace"
    target_dir = output_dir / slug
    target_dir.mkdir(parents=True, exist_ok=True)

    out_path = target_dir / f"{date_prefix}_{session_file.stem[:8]}.md"
    out_path.write_text(session_to_markdown(session_file, workspace_path), encoding="utf-8")
    return out_path


def prompt_choice(prompt: str, count: int, allow_all: bool = True) -> list[int]:
    """Ask the user to pick one or more 1-based indices (comma-separated) or 'all'."""
    suffix = " (ou 'all')" if allow_all else ""
    while True:
        raw = input(f"{prompt}{suffix}: ").strip().lower()
        if allow_all and raw == "all":
            return list(range(count))
        try:
            indices = [int(x.strip()) - 1 for x in raw.split(",") if x.strip()]
        except ValueError:
            print("Entrée invalide, réessaie.")
            continue
        if all(0 <= i < count for i in indices) and indices:
            return indices
        print("Entrée invalide, réessaie.")


def interactive_select(source: Path) -> tuple[list[Path], str | None]:
    workspaces = discover_workspaces(source)
    if not workspaces:
        print(f"Aucun workspace trouvé sous {source}")
        sys.exit(1)

    print("Workspaces disponibles :\n")
    display_names = []
    for i, ws in enumerate(workspaces, 1):
        name = workspace_display_name(ws)
        display_names.append(name)
        n_sessions = len(list(ws.glob("*.jsonl")))
        print(f"  {i}) {name}  ({n_sessions} session(s))")
    print()
    ws_indices = prompt_choice("Quel(s) workspace(s) exporter", len(workspaces))
    selected_workspaces = [workspaces[i] for i in ws_indices]

    if len(selected_workspaces) > 1:
        return _all_sessions(selected_workspaces), None

    ws = selected_workspaces[0]
    session_files = sorted(ws.glob("*.jsonl"), key=session_sort_key, reverse=True)
    if not session_files:
        print("Aucune session dans ce workspace.")
        sys.exit(1)

    print(f"\nSessions dans {display_names[ws_indices[0]]} :\n")
    for i, sf in enumerate(session_files, 1):
        entries = read_jsonl(sf)
        preview = session_preview(entries)
        print(f"  {i}) {sf.stem[:8]}  {preview}")
    print()
    s_indices = prompt_choice("Quelle(s) session(s) exporter", len(session_files))
    return [(sf, workspace_display_name(ws)) for i, sf in enumerate(session_files) if i in s_indices], None


def _all_sessions(workspaces: list[Path]) -> list[tuple[Path, str]]:
    result = []
    for ws in workspaces:
        name = workspace_display_name(ws)
        for sf in sorted(ws.glob("*.jsonl")):
            result.append((sf, name))
    return result


def resolve_selection(source: Path, workspace_arg: str | None, session_arg: str | None) -> list[tuple[Path, str]]:
    workspaces = discover_workspaces(source)

    if workspace_arg in (None, "all"):
        target_workspaces = workspaces
    else:
        target_workspaces = [ws for ws in workspaces if ws.name == workspace_arg]
        if not target_workspaces:
            print(f"Workspace inconnu : {workspace_arg}")
            print("Workspaces disponibles :", ", ".join(w.name for w in workspaces))
            sys.exit(1)

    result: list[tuple[Path, str]] = []
    for ws in target_workspaces:
        name = workspace_display_name(ws)
        session_files = sorted(ws.glob("*.jsonl"))
        if session_arg in (None, "all"):
            selected = session_files
        else:
            selected = [sf for sf in session_files if sf.stem == session_arg or sf.stem.startswith(session_arg)]
            if not selected:
                print(f"Session inconnue dans {name} : {session_arg}")
                sys.exit(1)
        for sf in selected:
            result.append((sf, name))
    return result


def list_only(source: Path) -> None:
    workspaces = discover_workspaces(source)
    for ws in workspaces:
        name = workspace_display_name(ws)
        session_files = sorted(ws.glob("*.jsonl"), key=session_sort_key, reverse=True)
        print(f"{name}  [{ws.name}]  ({len(session_files)} session(s))")
        for sf in session_files:
            preview = session_preview(read_jsonl(sf))
            print(f"    {sf.stem}  {preview}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("-w", "--workspace", help="Nom du dossier workspace sous ~/.claude/projects, ou 'all'")
    parser.add_argument("-s", "--session", help="ID (ou préfixe) de session, ou 'all'")
    parser.add_argument("-o", "--output", type=Path, default=DEFAULT_OUTPUT, help=f"Dossier de sortie (défaut: {DEFAULT_OUTPUT})")
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE, help=f"Dossier source (défaut: {DEFAULT_SOURCE})")
    parser.add_argument("--list", action="store_true", help="Lister les workspaces/sessions disponibles sans exporter")
    args = parser.parse_args()

    if args.list:
        list_only(args.source)
        return

    if args.workspace is None and args.session is None:
        selection = interactive_select(args.source)[0]
    else:
        selection = resolve_selection(args.source, args.workspace, args.session)

    if not selection:
        print("Rien à exporter.")
        return

    args.output.mkdir(parents=True, exist_ok=True)
    for session_file, workspace_path in selection:
        out_path = export_session(session_file, workspace_path, args.output)
        print(f"✓ {out_path}")

    print(f"\n{len(selection)} session(s) exportée(s) vers {args.output}")


if __name__ == "__main__":
    main()
