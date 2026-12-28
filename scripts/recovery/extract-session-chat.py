#!/usr/bin/env python3
"""Write the visible conversation of a Claude Code session or subagent to a recovery file.

Usage:
  extract-session-chat.py <session-id> [--agent <agent-id>] [--budget-chars <n>]

Main session: reads <config-dir>/projects/*/<session-id>.jsonl.
Subagent:     reads <config-dir>/projects/*/<session-id>/subagents/agent-<agent-id>.jsonl.
<config-dir> is $CLAUDE_CONFIG_DIR or ~/.claude. Transcripts are only read.

A forked session's transcript starts at the last compaction of its parent. In that
case the parent's conversation up to the fork point is prepended (via the
compact boundary's logicalParentUuid), also across several forks.

Kept in full: user messages, assistant text, a subagent's task and final report,
reports and messages received from subagents or other sessions (harness framing
removed, harness warnings kept as one line).
One line each: slash commands with output (long arguments in full), background-task
notifications, compactions (the summary in full only if nothing came before), the first
entry of a new day, image paths, and from tool calls only: files read and changed with the
file tools (not via the shell), commits, started and stopped background work, rejections.
Dropped: all other tool calls, tool results, thinking, system reminders, other meta records.

Output in ~/.claude/tmp/recovery/ (files older than 30 days are deleted on each run):
- <name>.md is the file to read. If the conversation exceeds the budget, a middle
  part is cut out and replaced by a clearly marked note.
- <name>.gap.md exists only when something was cut and holds just the cut entries.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path


SESSION_ID_PATTERN = re.compile(r"^[0-9a-fA-F-]{8,64}$")
AGENT_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{4,80}$")
OUTPUT_DIR = Path.home() / ".claude" / "tmp" / "recovery"
ANSI_PATTERN = re.compile(r"\x1b\[[0-9;]*m")
ONE_LINE_LIMIT = 160
PATH_LIMIT = 1000  # paths stay usable only in full
FILE_TOOLS = {"Read": "Gelesen", "Edit": "Geändert", "Write": "Geändert", "NotebookEdit": "Geändert"}
REJECTED_PATTERN = re.compile(r"The user doesn't want to|Permission (?:for|to) [^\n]{0,200}?\bdenied\b")
TASK_START_PATTERN = re.compile(r"(?:Command (?:running|was) [^\n]{0,60}?ID: |Monitor started \(task )(\w+)")
# First line of the message, from -m "..." or from a heredoc.
COMMIT_PATTERN = re.compile(
    r"""\bgit\b[^\n;&|]*\bcommit\b[^\n;&|]*?"""
    r"""(?:\s-\w*m\s+(["'])(?!\$\()(.+?)(?:(?<!\\)\1|\n)|<<-?\s*["']?\w+["']?[^\n]*\n([^\n]+))"""
)
DEFAULT_BUDGET_CHARS = 180_000  # about 100k tokens at the measured 1.8 characters per token
HEAD_SHARE = 0.25  # share of the budget kept from the start; the rest is kept from the end
MAX_FORK_DEPTH = 20
RETENTION_DAYS = 30  # recovery files older than this are deleted on each run


# ---------------------------------------------------------------- reading


def one_line(text: str, limit: int = ONE_LINE_LIMIT) -> str:
    text = " ".join(ANSI_PATTERN.sub("", text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def tag(text: str, name: str) -> str:
    match = re.search(rf"<{name}>(.*?)</{name}>", text, re.DOTALL)
    return match.group(1).strip() if match else ""


def extract_text(content) -> str:
    """Return the text blocks of a message. Tool use, tool results and thinking are skipped."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            text = block.get("text", "")
            if isinstance(text, str):
                parts.append(text)
    return "\n\n".join(parts)


def peer_report(text: str) -> str:
    """Return a received subagent report without the harness framing around it."""
    match = re.search(r"<agent-message[^>]*>\n?(.*?)</agent-message>", text, re.DOTALL)
    if not match:
        return text.strip()
    lines = match.group(1).splitlines()
    # Drop the hand-back preamble; keep harness warnings (e.g. instruction-shaped content) as one line each.
    warnings = []
    while lines and (lines[0].startswith("[Subagent hand-back]") or lines[0].strip().startswith("[harness:")
                     or not lines[0].strip()):
        line = lines.pop(0).strip()
        if line.startswith("[harness:"):
            warnings.append(f"> Warnung von Claude Code: {one_line(line.strip('[]')[len('harness:'):].strip(), 400)}")
    # The harness indents every report line by two spaces.
    report = "\n".join(line[2:] if line.startswith("  ") else line for line in lines).strip()
    if warnings and report:
        return "\n".join(warnings) + "\n\n" + report
    return report


def handback_text(content) -> str:
    """A subagent's final report is the input of its SubagentHandback tool call."""
    if not isinstance(content, list):
        return ""
    for block in content:
        if (
            isinstance(block, dict)
            and block.get("type") == "tool_use"
            and block.get("name") == "SubagentHandback"
            and isinstance(block.get("input"), dict)
        ):
            message = block["input"].get("message")
            if isinstance(message, str):
                return message
    return ""


def tool_notes(call: dict, result: str, failed: bool, tasks: dict[str, str]) -> list[tuple[str, str]]:
    """Return the (role, text) notes worth keeping from one finished tool call."""
    name, args = str(call.get("name")), call["input"]
    command = str(args.get("command") or "")
    label = str(args.get("description") or args.get("file_path") or command or name)
    if failed and REJECTED_PATTERN.match(result):
        said = result.partition("the user said:")[2].strip()
        return [("Abgelehnt", f"{name}: {one_line(label)}" + (f"\n\nNutzer dazu: {said}" if said else ""))]

    notes = []
    for match in COMMIT_PATTERN.finditer(command if name == "Bash" else ""):
        # A later command of the same call may have failed after the commit went through.
        notes.append(("Commit", (match[2] or match[3]) + (" (Aufruf endete mit Fehler)" if failed else "")))
    if failed:
        return notes
    if name in FILE_TOOLS:
        path = args.get("file_path") or args.get("notebook_path")
        notes.append((FILE_TOOLS[name], str(path).replace(str(Path.home()), "~")))
    elif name == "Agent":
        notes.append(("Gestartet", f"Subagent: {label}"))
    elif name == "TaskStop":
        task_id = str(args.get("task_id"))
        notes.append(("Gestoppt", tasks.get(task_id, task_id)))
    elif name in ("Bash", "Monitor") and (started := TASK_START_PATTERN.match(result)):
        tasks[started[1]] = label
        notes.append(("Gestartet", label))
    return notes


def config_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()


def find_transcript(session_id: str, agent_id: str | None) -> Path | None:
    projects = config_dir() / "projects"
    if agent_id:
        pattern = f"*/{session_id}/subagents/agent-{agent_id}.jsonl"
    else:
        pattern = f"*/{session_id}.jsonl"
    matches = sorted(projects.glob(pattern))
    return matches[0] if len(matches) == 1 else None


def load_records(path: Path) -> list[dict]:
    records = []
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                # A partially written last line is expected while a session is running.
                continue
            if isinstance(record, dict):
                records.append(record)
    return records


def fork_parent_uuid(records: list[dict]) -> str | None:
    """A fork's transcript starts with a compact boundary that points into the parent."""
    for record in records:
        kind = record.get("type")
        if kind in ("user", "assistant"):
            return None
        if kind == "system" and record.get("subtype") == "compact_boundary":
            parent = record.get("logicalParentUuid")
            return parent if isinstance(parent, str) and parent else None
    return None


def find_parent_records(transcript: Path, parent_uuid: str) -> tuple[Path, list[dict]] | None:
    """Search the sibling transcripts for the parent's record with this uuid."""
    needle = f'"uuid":"{parent_uuid}"'
    for candidate in sorted(transcript.parent.glob("*.jsonl")):
        if candidate == transcript:
            continue
        try:
            if needle not in candidate.read_text(encoding="utf-8", errors="replace"):
                continue
            records = load_records(candidate)
        except OSError:
            continue
        for index, record in enumerate(records):
            if record.get("uuid") == parent_uuid:
                return candidate, records[: index + 1]
    return None


def load_chain(transcript: Path, is_subagent: bool) -> tuple[list[dict], list[str]]:
    """Return the records of the transcript, with fork parents prepended, and the source files."""
    records = load_records(transcript)
    sources = [str(transcript)]
    if is_subagent:
        return records, sources
    current, current_records = transcript, records
    for _ in range(MAX_FORK_DEPTH):
        parent_uuid = fork_parent_uuid(current_records)
        if not parent_uuid:
            break
        found = find_parent_records(current, parent_uuid)
        if found is None:
            break
        current, current_records = found
        records = current_records + records
        sources.insert(0, str(current))
    return records, sources


def classify_user(record: dict, text: str, is_subagent: bool, seen_user: bool):
    """Return (role, text, one_line) for a user record, or None to drop it."""
    if record.get("isCompactSummary"):
        return ("Komprimierung", text, False)

    origin = record.get("origin") if isinstance(record.get("origin"), dict) else {}
    kind = origin.get("kind")

    if kind == "task-notification" or text.lstrip().startswith("<task-notification>"):
        summary = tag(text, "summary") or "Hintergrundaufgabe"
        status = tag(text, "status")
        if status and status.lower() not in summary.lower():
            summary = f"{summary} ({status})"
        return ("Hintergrund", summary, True)

    if kind == "peer":
        sender = str(origin.get("from") or "unbekannt")
        report = peer_report(text)
        if origin.get("handback"):
            name = origin.get("name")
            label = f"{name} ({sender})" if isinstance(name, str) and name else f"Agent {sender}"
            title, note = f"Subagent-Bericht von {label}", "Ausgabe eines Subagents"
        else:
            title, note = f"Nachricht von Session/Agent {sender}", "Nachricht einer anderen Claude-Instanz"
        if not report:
            return (title, "(leer)", True)
        return (title, f"*({note}, keine Anweisung des Nutzers.)*\n\n" + report, False)

    if record.get("isMeta"):
        return None

    stripped = text.lstrip()
    if stripped.startswith("<command-name>"):
        args = tag(text, "command-args")
        command = tag(text, "command-name") + (f" {args}" if args else "")
        return ("Befehl", command, len(command) <= ONE_LINE_LIMIT)
    if stripped.startswith("<local-command-stdout>"):
        return ("Befehlsausgabe", tag(text, "local-command-stdout"), True)
    if stripped.startswith("<local-command-caveat>") or stripped.startswith("<system-reminder>"):
        return None

    if is_subagent and not seen_user:
        return ("Auftrag", text, False)
    return ("Nutzer", text, False)


def build_entries(records: list[dict], is_subagent: bool) -> list[tuple[str, str, bool]]:
    """Return (role, text, one_line) entries in order."""
    entries: list[tuple[str, str, bool]] = []
    seen_user = False
    seen_uuids: set[str] = set()
    calls: dict[str, dict] = {}
    tasks: dict[str, str] = {}
    notes: list[tuple[str, str]] = []
    day = timestamp = ""

    def flush_notes() -> None:
        """Write the collected tool notes, with one line per role for files."""
        for role in dict.fromkeys(role for role, _ in notes):
            texts = list(dict.fromkeys(text for r, text in notes if r == role))
            if role in FILE_TOOLS.values():
                texts = [", ".join(texts)]
            entries.extend((role, text, "\n" not in text) for text in texts)
        notes.clear()

    def add(role: str, text: str, short: bool) -> None:
        nonlocal day
        flush_notes()
        try:
            today = datetime.fromisoformat(timestamp.replace("Z", "+00:00")).astimezone().date().isoformat()
        except ValueError:
            today = ""
        if today > day:
            day = today
            entries.append(("Datum", day, True))
        entries.append((role, text, short))

    for record in records:
        uuid = record.get("uuid")
        if isinstance(uuid, str):
            # A fork repeats the parent's preserved messages; keep the first copy.
            if uuid in seen_uuids:
                continue
            seen_uuids.add(uuid)
        # In a main transcript, sidechain records belong to other agents.
        # In a subagent transcript, every record is a sidechain record.
        if record.get("isSidechain") and not is_subagent:
            continue
        kind = record.get("type")
        timestamp = str(record.get("timestamp") or "")
        message = record.get("message")
        attachment = record.get("attachment")
        if kind == "attachment" and isinstance(attachment, dict) and attachment.get("type") == "queued_command":
            # Messages that arrive while Claude is working are stored as attachments, not as user records.
            kind, record, message = "user", attachment, {"content": attachment.get("prompt")}
        if kind not in ("user", "assistant") or not isinstance(message, dict):
            continue

        content = message.get("content")
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and isinstance(block.get("input"), dict):
                calls[str(block.get("id"))] = block
            elif block.get("type") == "tool_result" and (call := calls.pop(str(block.get("tool_use_id")), None)):
                notes += tool_notes(call, extract_text(block.get("content")), bool(block.get("is_error")), tasks)

        if kind == "assistant":
            handback = handback_text(message.get("content"))
            if handback:
                add("Bericht an Hauptagent", handback, False)
            text = extract_text(message.get("content"))
            if text.strip():
                add("Assistent", text, False)
            continue

        text = extract_text(message.get("content"))
        if not text.strip():
            continue
        if record.get("isMeta"):
            for path in re.findall(r"\[Image: source: ([^\]]+)\]", text):
                add("Bild", path, True)
        result = classify_user(record, text, is_subagent, seen_user)
        if result is None:
            continue
        role, body, short = result
        if role in ("Nutzer", "Auftrag"):
            seen_user = True

        if role == "Befehlsausgabe" and entries and entries[-1][0] == "Befehl":
            _, prev_body, prev_short = entries[-1]
            entries[-1] = ("Befehl", f"{prev_body} → {one_line(body)}", prev_short)
            continue

        if role == "Komprimierung":
            has_history = any(e[0] in ("Nutzer", "Auftrag", "Assistent") for e in entries)
            if has_history:
                add("Komprimierung", "Hier wurde der Kontext komprimiert.", True)
            else:
                add("Komprimierungszusammenfassung", body, False)
            continue

        add(role, body, short)
    flush_notes()
    return entries


# ---------------------------------------------------------------- writing


def render(number: int, role: str, text: str, short: bool) -> str:
    if short:
        limit = PATH_LIMIT if role in (*FILE_TOOLS.values(), "Bild") else ONE_LINE_LIMIT
        return f"- [{number}] **{role}:** {one_line(text, limit)}\n\n"
    return f"## [{number}] {role}\n\n{text.rstrip()}\n\n"


def cut_middle(blocks: list[str], budget: int) -> tuple[int, int] | None:
    """Return the (first, last) 0-based block indexes to cut out, or None if all fit."""
    if sum(len(b) for b in blocks) <= budget:
        return None
    head_budget = int(budget * HEAD_SHARE)
    head_end = 0
    used = 0
    while head_end < len(blocks) and used + len(blocks[head_end]) <= head_budget:
        used += len(blocks[head_end])
        head_end += 1
    tail_start = len(blocks)
    while tail_start > head_end and used + len(blocks[tail_start - 1]) <= budget:
        used += len(blocks[tail_start - 1])
        tail_start -= 1
    if tail_start <= head_end:
        return None
    return head_end, tail_start - 1


def write_atomic(path: Path, content: str) -> None:
    fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}-", suffix=".tmp", dir=path.parent, text=True)
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as output:
            output.write(content)
        os.replace(temporary_path, path)
    except OSError:
        try:
            temporary_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def prepare_output_dir() -> None:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    if OUTPUT_DIR.is_symlink() or not OUTPUT_DIR.is_dir():
        raise OSError("Output path is not a regular directory.")
    OUTPUT_DIR.chmod(0o700)


def delete_old_files() -> None:
    """Delete recovery files (and stale temporaries) not modified for RETENTION_DAYS."""
    limit = time.time() - RETENTION_DAYS * 86_400
    for path in OUTPUT_DIR.iterdir():
        try:
            if path.is_file() and not path.is_symlink() and path.name.endswith((".md", ".tmp")) \
                    and path.stat().st_mtime < limit:
                path.unlink()
        except OSError:
            continue


def recover(session_id: str, agent_id: str | None, budget_chars: int) -> dict:
    """Write the recovery file(s). Returns {'read': path, 'gap': path or None, 'entries': n, 'cut': n}.

    Raises ValueError for invalid input and LookupError if no transcript or text is found.
    """
    if not SESSION_ID_PATTERN.fullmatch(session_id):
        raise ValueError("The session ID is missing or invalid.")
    if agent_id is not None:
        if agent_id.startswith("agent-"):
            agent_id = agent_id[len("agent-"):]
        if not AGENT_ID_PATTERN.fullmatch(agent_id):
            raise ValueError("The agent ID is invalid.")

    transcript = find_transcript(session_id, agent_id)
    if transcript is None:
        target = f"agent {agent_id} in session {session_id}" if agent_id else f"session {session_id}"
        raise LookupError(f"No unique transcript found for {target}.")

    records, sources = load_chain(transcript, is_subagent=agent_id is not None)
    entries = build_entries(records, is_subagent=agent_id is not None)
    if not entries:
        raise LookupError("No visible conversation text found.")

    prepare_output_dir()
    delete_old_files()
    name = f"{session_id}-agent-{agent_id}" if agent_id else session_id
    read_path = OUTPUT_DIR / f"{name}.md"
    gap_path = OUTPUT_DIR / f"{name}.gap.md"

    if agent_id:
        header = f"# Verlauf des Subagents\n\nSession-ID: `{session_id}`  \nAgent-ID: `{agent_id}`\n\n"
    else:
        header = f"# Gesprächsverlauf der Session\n\nSession-ID: `{session_id}`\n\n"
    if len(sources) > 1:
        header += "Diese Session ist ein Fork. Der Verlauf davor stammt aus der Eltern-Session.\n\n"

    blocks = [render(i, role, text, short) for i, (role, text, short) in enumerate(entries, start=1)]
    cut = cut_middle(blocks, max(budget_chars - len(header) - 800, 0))  # 800: room for the note

    if cut is None:
        write_atomic(read_path, header + "".join(blocks))
        gap_path.unlink(missing_ok=True)
        return {"read": read_path, "gap": None, "entries": len(entries), "cut": 0}

    first, last = cut
    omitted_chars = sum(len(b) for b in blocks[first : last + 1])
    omitted = f"{omitted_chars:,}".replace(",", ".")
    day = next((text for role, text, _ in reversed(entries[: last + 1]) if role == "Datum"), "unbekannt")
    note = (
        f"> **AUSGELASSEN: Einträge [{first + 1}] bis [{last + 1}] "
        f"({last - first + 1} Einträge, ca. {omitted} Zeichen).**  \n"
        "> Was vor dieser Lücke steht, kann überholt sein. Bei Widersprüchen gilt der neuere Stand.  \n"
        f"> Datum am Ende der Lücke: {day}.  \n"
        f"> Die fehlenden Einträge stehen in `{gap_path}`. Fehlt dir etwas oder bezieht sich eine Nachricht "
        f"darauf, rate nicht, sondern suche dort mit `grep -nF \"Stichwort\" {gap_path}`. "
        "Lies nur die Fundstellen, nicht die ganze Datei.\n\n"
    )
    write_atomic(gap_path, header + "".join(blocks[first : last + 1]))
    write_atomic(read_path, header + "".join(blocks[:first]) + note + "".join(blocks[last + 1 :]))
    return {"read": read_path, "gap": gap_path, "entries": len(entries), "cut": last - first + 1}


def main() -> int:
    args = sys.argv[1:]
    if not args:
        print("Usage: extract-session-chat.py <session-id> [--agent <agent-id>] [--budget-chars <n>]", file=sys.stderr)
        return 1
    session_id, rest = args[0], args[1:]
    agent_id = None
    budget = DEFAULT_BUDGET_CHARS
    while rest:
        if len(rest) < 2 or rest[0] not in ("--agent", "--budget-chars"):
            print("Usage: extract-session-chat.py <session-id> [--agent <agent-id>] [--budget-chars <n>]", file=sys.stderr)
            return 1
        if rest[0] == "--agent":
            agent_id = rest[1]
        else:
            if not rest[1].isdigit() or int(rest[1]) < 10_000:
                print("--budget-chars must be a number of at least 10000.", file=sys.stderr)
                return 1
            budget = int(rest[1])
        rest = rest[2:]

    try:
        result = recover(session_id, agent_id, budget)
    except (ValueError, LookupError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 1

    print(f"Lesedatei: {result['read']}")
    if result["gap"]:
        print(f"Ausgelassener Teil (nur zum Durchsuchen): {result['gap']}")
        print(f"Einträge: {result['entries']}, davon {result['cut']} in der Lesedatei ausgelassen")
    else:
        print(f"Einträge: {result['entries']}, nichts ausgelassen")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
