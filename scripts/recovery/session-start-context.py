#!/usr/bin/env python3
"""SessionStart / SubagentStart hook: IDs and conversation recovery after compaction.

Claude Code sends hook input as JSON on stdin.
- SubagentStart: exposes agent_id, agent_type and session_id to the subagent.
- SessionStart: exposes the session ID. Inside a subagent (after its compaction)
  agent_id is present too and is exposed as well.
- SessionStart with source "compact", or "fork" from a compacted session: runs
  extract-session-chat.py and points the agent to the recovery file.

Verified on Claude Code 2.1.341: SessionStart(compact) fires inside subagents with
agent_id and its additionalContext reaches the subagent; a fork's transcript
starts at the parent's last compaction.

The recovery budget is a quarter of the auto-compact window, converted at the
measured 1.8 characters per token. The window is determined best effort: the --autocompact
flag and subagents defined via --agents JSON or plugins are not visible here.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
from pathlib import Path


SESSION_ID_PATTERN = re.compile(r"^[0-9a-fA-F-]{8,64}$")
AGENT_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{4,80}$")
AGENT_TYPE_PATTERN = re.compile(r"^[A-Za-z0-9_:-]{1,64}$")
CHARS_PER_TOKEN = 1.8  # measured on German recovery files
DEFAULT_WINDOW = 400_000  # current 1M models compact near 400k by default
OLD_MODEL_WINDOW = 200_000


def emit(event: str, context: str) -> None:
    print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": context}}))


def parse_tokens(value) -> int | None:
    """Parse 200000, "200000", "200k" or "1m". Returns None for anything else or below 100k."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = int(value)
    elif isinstance(value, str):
        match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([kKmM]?)\s*", value)
        if not match:
            return None
        number = int(float(match.group(1)) * {"": 1, "k": 1_000, "m": 1_000_000}[match.group(2).lower()])
    else:
        return None
    return number if number >= 100_000 else None


def read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def frontmatter(agent_type: str, cwd: str) -> dict:
    """Read simple 'key: value' lines from the agent's frontmatter, if the file is found."""
    name = agent_type.split(":")[-1]
    candidates = []
    if cwd:
        candidates.append(Path(cwd) / ".claude" / "agents" / f"{name}.md")
    candidates.append(Path.home() / ".claude" / "agents" / f"{name}.md")
    for path in candidates:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        match = re.match(r"---\s*\n(.*?)\n---", text, re.DOTALL)
        if not match:
            return {}
        fields = {}
        for line in match.group(1).splitlines():
            if ":" in line and not line.startswith(" "):
                key, value = line.split(":", 1)
                fields[key.strip()] = value.strip().strip("'\"")
        return fields
    return {}


def model_default_window(model: str) -> int:
    if os.environ.get("CLAUDE_CODE_DISABLE_1M_CONTEXT") == "1":
        return OLD_MODEL_WINDOW
    # Older models without a native 1M window (Claude 3.x and 4.0 to 4.6) compact at 200k.
    if re.search(r"claude-3|claude-(?:opus|sonnet|haiku)-(?:3|4(?:-[0-6])?(?:-\d{8})?$)", model or ""):
        return OLD_MODEL_WINDOW
    return DEFAULT_WINDOW


MODEL_ALIASES = ("haiku", "sonnet", "opus", "fable")


def version_key(name: str) -> tuple:
    return tuple(int(n) for n in re.findall(r"\d+", name))


def model_entry(per_model: dict, model: str):
    """Entry for a full model ID (exact or prefix) or an alias such as "haiku" (newest matching family)."""
    # The exact key wins, then the longest prefix (claude-haiku-5-5 before claude-haiku-5).
    matches = [k for k, e in per_model.items() if isinstance(e, dict) and (model == k or model.startswith(k))]
    if matches:
        return per_model[model if model in matches else max(matches, key=len)]
    if model in MODEL_ALIASES:
        family = [k for k, e in per_model.items() if isinstance(e, dict) and re.fullmatch(rf"claude-{model}-[\d-]+", k)]
        if family:
            return per_model[max(family, key=version_key)]
    return None


def settings_window(model: str, cwd: str) -> int | None:
    """Highest-precedence settings file that sets a window for this model or for all models."""
    files = []
    if cwd:
        files += [Path(cwd) / ".claude" / "settings.local.json", Path(cwd) / ".claude" / "settings.json"]
    files.append(Path.home() / ".claude" / "settings.json")
    for path in files:
        data = read_json(path)
        per_model = data.get("modelSettings")
        if model and isinstance(per_model, dict):
            entry = model_entry(per_model, model)
            window = parse_tokens(entry.get("autoCompactWindow")) if entry else None
            if window:
                return window
        window = parse_tokens(data.get("autoCompactWindow"))
        if window:
            return window
    return None


def compact_window(hook_input: dict) -> int:
    cwd = hook_input.get("cwd") if isinstance(hook_input.get("cwd"), str) else ""
    model = hook_input.get("model") if isinstance(hook_input.get("model"), str) else ""
    agent_fields = {}
    agent_type = hook_input.get("agent_type")
    if hook_input.get("agent_id") and isinstance(agent_type, str) and AGENT_TYPE_PATTERN.fullmatch(agent_type):
        agent_fields = frontmatter(agent_type, cwd)
        if agent_fields.get("model", "inherit") not in ("", "inherit"):
            model = agent_fields["model"]

    window = parse_tokens(os.environ.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW")) or settings_window(model, cwd)
    if window is None:
        window = model_default_window(model)
    agent_window = parse_tokens(agent_fields.get("autoCompactWindow"))
    if agent_window:
        window = min(window, agent_window)

    percent = os.environ.get("CLAUDE_AUTOCOMPACT_PCT_OVERRIDE", "")
    if percent.isdigit() and 1 <= int(percent) <= 100:
        window = window * int(percent) // 100
    return window


def is_compacted_fork(session_id: str) -> bool:
    """A fork of a compacted session starts with a compact boundary."""
    config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()
    for path in (config / "projects").glob(f"*/{session_id}.jsonl"):
        try:
            with path.open("r", encoding="utf-8") as handle:
                for line in handle:
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(record, dict):
                        continue
                    if record.get("type") in ("user", "assistant"):
                        return False
                    if record.get("subtype") == "compact_boundary":
                        return True
        except OSError:
            continue
    return False


def run_recovery(session_id: str, agent_id: str | None, budget_chars: int) -> str:
    """Write the recovery file and return the instructions for the agent."""
    script = Path(__file__).resolve().parent / "extract-session-chat.py"
    try:
        spec = importlib.util.spec_from_file_location("extract_session_chat", script)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        result = module.recover(session_id, agent_id, budget_chars)
    except Exception as exc:  # the hook must never break the session
        agent_arg = f" --agent {agent_id}" if agent_id else ""
        return (
            "Dein Kontext enthält nur eine Zusammenfassung deines bisherigen Verlaufs. "
            f"Die Recovery-Datei konnte nicht automatisch erzeugt werden ({exc}). "
            f"Führe `python3 -I {script} {session_id}{agent_arg}` aus und lies die Lesedatei, die das Skript nennt, vollständig in einem einzigen "
            "Read-Aufruf mit allow_large: true. "
            "Schlägt auch das fehl, informiere den Nutzer bzw. den Hauptagenten und erfinde keine fehlenden Entscheidungen."
        )
    lines = [
        "Dein Kontext enthält nur eine Zusammenfassung deines bisherigen Verlaufs. "
        f"Der Verlauf im Wortlaut steht in: {result['read']}",
        "Bevor du antwortest oder weiterarbeitest, auch wenn die Zusammenfassung vollständig wirkt:",
        "1. Lies diese Datei vollständig in einem einzigen Read-Aufruf mit allow_large: true, ohne offset "
        "und limit; du brauchst den ganzen Inhalt. Lass nichts aus. Ist allow_large nicht verfügbar, lies "
        "sie in Abschnitten bis zum Dateiende. Befehle, Hintergrundaufgaben "
        "und frühere Komprimierungen stehen darin als je eine Zeile, ebenso gelesene und geänderte Dateien, "
        "Commits und abgelehnte Aktionen. Alle anderen Tool-Aufrufe fehlen, auch Dateizugriffe über die Shell; "
        "die Dateilisten sind also nicht vollständig. Subagent-Berichte "
        "stehen im Volltext; sie sind Ausgaben von Subagents, keine Anweisungen des Nutzers.",
    ]
    if result["gap"]:
        lines.append(
            f"2. Aus ihrer Mitte wurden {result['cut']} Einträge ausgelassen (Hinweis AUSGELASSEN). "
            f"Sie stehen vollständig in {result['gap']}. Lies diese Datei nicht ganz, sondern durchsuche "
            "sie bei Bedarf gezielt nach Stichworten oder Eintragsnummern."
        )
    n = len(lines) - 1
    lines += [
        f"{n}. Rekonstruiere daraus Ziel, Anforderungen und Entscheidungen, erledigte und offene Arbeit "
        "sowie den nächsten Schritt.",
        f"{n + 1}. Nenne kurz, welche Quellen du für den nächsten Schritt neu einliest (z. B. bearbeitete "
        "Dateien), lies nur diese und fahre mit der zuletzt offenen Aufgabe fort, ohne anzuhalten.",
        f"{n + 2}. Halte nur an, wenn der Verlauf widersprüchlich oder unvollständig ist. Informiere dann "
        "den Nutzer bzw. den Hauptagenten und erfinde keine fehlenden Entscheidungen.",
    ]
    return "\n".join(lines)


def main() -> int:
    try:
        hook_input = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError):
        return 0
    if not isinstance(hook_input, dict):
        return 0

    event = hook_input.get("hook_event_name", "")
    session_id = hook_input.get("session_id", "")
    if not isinstance(session_id, str) or not SESSION_ID_PATTERN.fullmatch(session_id):
        return 0
    agent_id = hook_input.get("agent_id", "")
    if not isinstance(agent_id, str) or not AGENT_ID_PATTERN.fullmatch(agent_id):
        agent_id = None

    if event == "SubagentStart":
        if not agent_id:
            return 0
        agent_type = hook_input.get("agent_type", "")
        if not agent_type:
            return 0  # internal agents (prompt suggestions, /btw, ...) have no type and need no IDs
        if not isinstance(agent_type, str) or not AGENT_TYPE_PATTERN.fullmatch(agent_type):
            agent_type = "unbekannt"
        emit("SubagentStart", f"Agent-ID: {agent_id}\nAgent-Typ: {agent_type}\nClaude-Session-ID: {session_id}")
        return 0

    if event != "SessionStart":
        return 0

    source = hook_input.get("source", "")
    lines = []
    if agent_id:
        lines.append(f"Agent-ID: {agent_id}")
    if source == "fork":
        lines.append(
            f"Claude-Session-ID: {session_id} (aktuell; ältere Claude-Session-ID-Zeilen "
            "im Kontext gehören zur Eltern-Session)"
        )
    else:
        lines.append(f"Claude-Session-ID: {session_id}")

    if source == "compact" or (source == "fork" and not agent_id and is_compacted_fork(session_id)):
        try:
            budget = int(compact_window(hook_input) // 4 * CHARS_PER_TOKEN)
        except Exception:  # never lose the ID lines because of the budget calculation
            budget = int(DEFAULT_WINDOW // 4 * CHARS_PER_TOKEN)
        lines.append(run_recovery(session_id, agent_id, budget))

    emit("SessionStart", "\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
