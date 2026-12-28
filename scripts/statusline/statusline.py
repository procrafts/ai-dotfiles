#!/usr/bin/env python3
"""Kompakte Claude-Code-Statusline.

Anzeige: Modell (Effort) · ctx % belegt/Compact-Fenster · 5h % ↻Reset · 7d % ↻Reset
         · Session-Kosten · Prompt-Cache-Ablauf
Liest das JSON von Claude Code auf stdin. Fehlende Felder werden ausgelassen.
Merkt sich die Cache-Ablaufzeit pro Session in cache-state.json (gleicher Ordner).
"""
import json
import os
import sys
import time
from datetime import datetime, timezone

RESET = "\033[0m"
DIM = "\033[2m"


def color(pct):
    if pct is None:
        return DIM
    if pct >= 80:
        return "\033[31m"  # rot
    if pct >= 50:
        return "\033[33m"  # gelb
    return "\033[32m"      # grün


def colored(label, pct, suffix=""):
    return f"{color(pct)}{label} {pct:.0f}%{RESET}{suffix}"


def to_epoch(value):
    """resets_at / expires_at: Unix-Sekunden, Millisekunden oder ISO-String."""
    if value is None:
        return None
    try:
        if isinstance(value, (int, float)):
            return value / 1000 if value > 1e12 else float(value)
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (ValueError, OSError, OverflowError):
        return None


WEEKDAYS = ("Mo", "Di", "Mi", "Do", "Fr", "Sa", "So")


def clock(value):
    """Feste Uhrzeit statt Countdown, weil die Statusline im Leerlauf nicht neu zeichnet.
    Heute: '11:30', sonst Wochentag dazu: 'Mo 14:00'."""
    ts = to_epoch(value)
    if ts is None:
        return ""
    dt = datetime.fromtimestamp(ts)
    if dt.date() == datetime.now().date():
        return dt.strftime("%H:%M")
    return f"{WEEKDAYS[dt.weekday()]} {dt.strftime('%H:%M')}"


STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cache-state.json")


def cache_expiry(data):
    """Ablaufzeit des Prompt-Caches. Merkt sie pro Session, damit sie nach einem Resume
    (wo Claude Code das Feld bis zum ersten Request weglässt) weiter sichtbar ist."""
    sid = data.get("session_id")
    pc = data.get("prompt_cache") or {}
    exp = to_epoch(pc.get("expires_at")) if pc.get("warm") else None
    try:
        with open(STATE_FILE) as f:
            state = json.load(f)
    except (OSError, ValueError):
        state = {}
    now = time.time()
    if exp is not None and sid:
        if state.get(sid) != exp:
            state[sid] = exp
            state = {k: v for k, v in state.items() if v > now - 86400}  # alte Einträge weg
            tmp = f"{STATE_FILE}.{os.getpid()}.tmp"
            try:  # atomar schreiben, damit parallele Sessions die Datei nicht zerstören
                with open(tmp, "w") as f:
                    json.dump(state, f)
                os.replace(tmp, STATE_FILE)
            except OSError:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
        return exp
    return state.get(sid) if sid else None


def compact_tokens(n):
    if n is None:
        return None
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1000:
        return f"{n / 1000:.0f}k"
    return str(n)


def effort_level(data):
    """Effort-Stufe: zuerst aus dem JSON, dann aus settings.json (Modell-spezifisch, sonst global)."""
    eff = data.get("effort")
    if isinstance(eff, dict) and eff.get("level"):
        return str(eff["level"])
    try:
        with open(os.path.expanduser("~/.claude/settings.json")) as f:
            s = json.load(f)
    except (OSError, ValueError):
        return None
    model_id = (data.get("model") or {}).get("id")
    per_model = (s.get("modelSettings") or {}).get(model_id or "", {})
    return per_model.get("effortLevel") or s.get("effortLevel")


def main():
    try:
        data = json.load(sys.stdin)
    except ValueError:
        print("statusline: kein JSON")
        return

    parts = []

    # Modell + Effort + Thinking-Flag
    model = data.get("model") or {}
    name = model.get("display_name") or model.get("id") or "claude"
    eff = effort_level(data)
    thinking = (data.get("thinking") or {}).get("enabled")
    tag = eff or ""
    if thinking is False:
        tag = (tag + " " if tag else "") + "no-think"
    parts.append(f"{name} ({tag})" if tag else name)

    # Kontext: used_percentage ist laut Doku (ab v2.1.336) Prozent des Auto-Compact-Fensters,
    # nicht von context_window_size (Modellfenster). Den Nenner rechnen wir daher aus
    # Tokens und Prozent zurück. Compact läuft laut Doku bei ca. 92 % (367k von 400k).
    ctx = data.get("context_window") or {}
    try:
        ctx_pct = float(ctx["used_percentage"])
    except (KeyError, TypeError, ValueError):
        ctx_pct = None
    if ctx_pct is not None:
        used = ctx.get("total_input_tokens")
        if not used:
            usage = ctx.get("current_usage") or {}
            used = sum(usage.get(k) or 0 for k in
                       ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
        detail = ""
        if used and ctx_pct >= 5:  # darunter ist die Rückrechnung zu ungenau
            ac_window = round(used * 100 / ctx_pct / 10000) * 10000
            detail = f"{DIM} {compact_tokens(used)}/{compact_tokens(ac_window)}{RESET}"
        elif used:
            detail = f"{DIM} {compact_tokens(used)}{RESET}"
        pct = ctx_pct
        col = "\033[31m" if pct >= 85 else "\033[33m" if pct >= 70 else "\033[32m"
        parts.append(f"{col}ctx {pct:.0f}%{RESET}{detail}")

    # Limits mit Reset
    rl = data.get("rate_limits") or {}
    for key, label in (("five_hour", "5h"), ("seven_day", "7d")):
        w = rl.get(key) or {}
        pct = w.get("used_percentage")
        if pct is None:
            continue
        reset = clock(w.get("resets_at"))
        parts.append(colored(label, float(pct), f"{DIM} ↻{reset}{RESET}" if reset else ""))

    # Kosten der Session
    cost = (data.get("cost") or {}).get("total_cost_usd")
    if cost is not None:
        parts.append(f"{DIM}${cost:.2f}{RESET}")

    # Prompt-Cache: Ablaufzeit als Uhrzeit; abgelaufen = rot "kalt"
    exp = cache_expiry(data)
    if exp is not None:
        if exp <= time.time():
            parts.append(f"\033[31mcache kalt{RESET}")
        else:
            parts.append(f"{DIM}cache bis {clock(exp)}{RESET}")

    print(" · ".join(parts) if parts else "claude")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # nie eine leere Statusline: Fehler sichtbar machen
        print(f"statusline-Fehler: {type(e).__name__}")
