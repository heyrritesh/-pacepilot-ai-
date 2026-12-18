#!/usr/bin/env python3
"""100% free Telegram long-polling runner for VayuFit (@vayufit_bot).

Runs straight on your computer — NO Vercel, NO ngrok, NO paid Strava API,
NO Postgres, NO Upstash Redis/QStash required.

Usage:
    .\\.venv\\Scripts\\python.exe scripts\\telegram_bot.py

Supports:
  - /start, /help, /last, /history, /profile [goal <text>], /forget, /sample
  - Paste any Hevy / plain-text strength workout -> metrics + charts + Gemini briefing
  - Upload any .gpx or .tcx file -> run analysis + HR/pace/splits charts + Gemini briefing
  - 30-minute follow-up conversation after any workout (via ConversationAgent)
"""
from __future__ import annotations

import base64
import json
import os
import re
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import httpx
from dotenv import load_dotenv

load_dotenv(ROOT / ".env")

from app.agents.conversation import ConversationAgent
from app.clients.gemini import GeminiClient
from app.clients.telegram import TelegramClient
from scripts.local_app import (
    SAMPLE_HEVY_WORKOUT,
    _GEMINI_COUNTER,
    _load_store,
    _profile_from_store,
    _save_store,
    analyze_endurance,
    analyze_strength,
)

SESSION_TTL = timedelta(seconds=int(os.getenv("SESSION_TTL_SECONDS", "1800") or "1800"))
_WORKOUT_HINT_RE = re.compile(r"\d+(?:\.\d+)?\s*(?:kg|lbs?|kilograms?|pounds?)\s*x\s*\d+", re.IGNORECASE)


def _format_pace(sec_per_km: float | None) -> str:
    if not sec_per_km or sec_per_km <= 0:
        return "—"
    m = int(sec_per_km // 60)
    s = int(round(sec_per_km % 60))
    return f"{m}:{s:02d}/km"


def _format_dur(sec: float) -> str:
    m = int(sec // 60)
    s = int(round(sec % 60))
    return f"{m}m {s:02d}s"


def _decode_data_url(src: str) -> BytesIO:
    _, b64 = src.split(",", 1)
    return BytesIO(base64.b64decode(b64))


def _format_strength_markdown(res: dict[str, Any]) -> str:
    c = res["context"]
    lines = [
        f"**{c['title']}**",
        f"- Volume: **{c['total_volume_kg']:.0f} kg** | Working sets: **{c['working_set_count']}** | Reps: **{c['total_reps']}**",
        f"- Density: **{c['density_kg_per_min']:.1f} kg/min**"
        + (f" | Push/Pull: **{c['push_pull_ratio']:.2f}**" if c.get("push_pull_ratio") else ""),
    ]
    if c.get("personal_records"):
        pr_lines = []
        for p in c["personal_records"][:6]:
            label = "Session" if p["exercise_name"] == "__session__" else p["exercise_name"]
            pr_lines.append(f"{label} ({p['record_type']}: {p['value']:.1f})")
        lines.append(f"- **PRs:** " + ", ".join(pr_lines))

    lines.append("\n**Exercises**")
    for ex in c["exercises"]:
        e1rm = f" | e1RM {ex['best_e1rm_kg']:.1f} kg" if ex.get("best_e1rm_kg") else ""
        cmp_str = ""
        if ex.get("comparison"):
            d = ex["comparison"]["delta_volume_pct"]
            cmp_str = f" ({'+' if d >= 0 else ''}{d:.1f}% vol)"
        lines.append(
            f"- {ex['exercise_name']}: {ex['working_set_count']} sets, {ex['volume_kg']:.0f} kg, top {ex['top_set_weight_kg']:.1f} kg{e1rm}{cmp_str}"
        )

    ai = res.get("ai")
    if ai:
        lines.append(f"\n**Coach:** {ai['headline']}")
        if ai.get("what_went_well"):
            lines.append("**What went well**\n" + "\n".join(f"- {x}" for x in ai["what_went_well"]))
        if ai.get("what_to_improve"):
            lines.append("**To improve**\n" + "\n".join(f"- {x}" for x in ai["what_to_improve"]))
        if ai.get("next_session"):
            lines.append(f"**Next session:** {ai['next_session']}")
        if ai.get("watch_out"):
            lines.append(f"**Watch out:** {ai['watch_out']}")
    elif res.get("ai_note"):
        lines.append(f"\n_{res['ai_note']}_")

    lines.append("\n_Reply with any follow-up question in the next 30 minutes._")
    return "\n".join(lines)


def _format_endurance_markdown(res: dict[str, Any]) -> str:
    c = res["context"]
    avg_pace = (c["moving_time_s"] / (c["distance_m"] / 1000.0)) if c["distance_m"] > 0 else None
    lines = [
        f"**{res['activity_name']}** ({c['classification']})",
        f"- Distance: **{c['distance_m'] / 1000:.2f} km** | Time: **{_format_dur(c['moving_time_s'])}** | Pace: **{_format_pace(avg_pace)}**",
    ]
    metrics_bits = []
    if c.get("avg_hr"):
        metrics_bits.append(f"Avg HR: **{c['avg_hr']:.0f} bpm**")
    if c.get("decoupling_pct") is not None:
        metrics_bits.append(f"Decoupling: **{c['decoupling_pct']:.1f}%**")
    if c.get("trimp") is not None:
        metrics_bits.append(f"TRIMP: **{c['trimp']:.0f}**")
    if metrics_bits:
        lines.append("- " + " | ".join(metrics_bits))

    if c.get("splits"):
        lines.append("\n**Splits**")
        for s in c["splits"][:10]:
            hr_txt = f" ({s['avg_hr']:.0f} bpm)" if s.get("avg_hr") else ""
            lines.append(f"- Km {s['split_index']}: {_format_pace(s['pace_s_per_km'])}{hr_txt}")

    ai = res.get("ai")
    if ai:
        lines.append(f"\n**Coach:** {ai['headline']}")
        if ai.get("execution"):
            lines.append(ai["execution"])
        if ai.get("what_went_well"):
            lines.append("**What went well**\n" + "\n".join(f"- {x}" for x in ai["what_went_well"]))
        if ai.get("what_to_improve"):
            lines.append("**To improve**\n" + "\n".join(f"- {x}" for x in ai["what_to_improve"]))
        if ai.get("next_session"):
            lines.append(f"**Next session:** {ai['next_session']}")
    elif res.get("ai_note"):
        lines.append(f"\n_{res['ai_note']}_")

    lines.append("\n_Reply with any follow-up question in the next 30 minutes._")
    return "\n".join(lines)


class _SessionState:
    def __init__(self) -> None:
        self.last_briefing_md: str | None = None
        self.last_context_json: str = "{}"
        self.last_raw_text: str = ""
        self.turns: list[dict[str, str]] = []
        self.updated_at: datetime | None = None

    def active(self) -> bool:
        return self.updated_at is not None and (datetime.now(timezone.utc) - self.updated_at) <= SESSION_TTL

    def set_workout(self, briefing_md: str, context_json: str, raw_text: str) -> None:
        self.last_briefing_md = briefing_md
        self.last_context_json = context_json
        self.last_raw_text = raw_text
        self.turns = []
        self.updated_at = datetime.now(timezone.utc)

    def add_turn(self, user_msg: str, bot_msg: str) -> None:
        self.turns.append({"user": user_msg, "assistant": bot_msg})
        self.turns = self.turns[-8:]
        self.updated_at = datetime.now(timezone.utc)

    def clear(self) -> None:
        self.last_briefing_md = None
        self.last_context_json = "{}"
        self.last_raw_text = ""
        self.turns = []
        self.updated_at = None


class VayuFitTelegramBot:
    def __init__(self, token: str, owner_chat_id: int) -> None:
        self._token = token
        self._owner_chat_id = owner_chat_id
        self._tg = TelegramClient(token, http_client=httpx.Client(timeout=45.0))
        self._http = httpx.Client(timeout=45.0)
        self._session = _SessionState()

    def _download_document(self, file_id: str) -> bytes:
        meta = self._tg._post("getFile", json={"file_id": file_id})
        if not meta.get("ok"):
            raise RuntimeError(f"Could not fetch file metadata: {meta}")
        file_path = meta["result"]["file_path"]
        url = f"https://api.telegram.org/file/bot{self._token}/{file_path}"
        resp = self._http.get(url)
        resp.raise_for_status()
        return resp.content

    def _send_workout_result(self, chat_id: int, markdown: str, charts: list[dict[str, str]]) -> None:
        self._tg.send_markdown(chat_id, markdown)
        for ch in charts:
            try:
                self._tg.send_photo(chat_id, _decode_data_url(ch["src"]), caption_html=f"<b>{ch['title']}</b>")
            except Exception:
                traceback.print_exc()

    def _handle_conversation(self, chat_id: int, text: str) -> None:
        api_key = (os.getenv("GEMINI_API_KEY") or "").strip()
        if not api_key:
            self._tg.send_markdown(chat_id, "Add `GEMINI_API_KEY` in `.env` to chat with the AI coach, or paste a workout to analyze.")
            return

        store = _load_store()
        profile = _profile_from_store(store)
        from google import genai

        model = (os.getenv("GEMINI_MODEL_CONVERSATION") or "gemini-3.5-flash-lite").strip()
        gemini = GeminiClient(genai.Client(api_key=api_key), _GEMINI_COUNTER)
        agent = ConversationAgent(gemini, model)

        session_ctx = (
            f"Active workout context:\n{self._session.last_context_json}"
            if self._session.active()
            else "No active workout in the last 30 minutes — answer generally using saved history."
        )
        recent_turns = json.dumps(self._session.turns[-6:], ensure_ascii=False)
        fetched_history = json.dumps(
            {
                "strength_history": store.get("strength_history", [])[-5:],
                "endurance_history": store.get("endurance_history", [])[-5:],
            },
            default=str,
        )

        self._tg.send_chat_action(chat_id, "typing")
        reply = agent.reply(
            training_goal=profile.training_goal,
            session_context=session_ctx,
            recent_turns=recent_turns,
            fetched_data_json=fetched_history,
            raw_activity_text=self._session.last_raw_text,
            user_message=text,
        )
        self._session.add_turn(text, reply.reply_markdown)
        self._tg.send_markdown(chat_id, reply.reply_markdown)

    def handle_message(self, msg: dict[str, Any]) -> None:
        chat_id = msg.get("chat", {}).get("id")
        if chat_id != self._owner_chat_id:
            return  # ignore non-owner messages

        doc = msg.get("document")
        if doc:
            filename = doc.get("file_name") or "activity.gpx"
            if filename.lower().endswith((".gpx", ".tcx", ".xml")):
                self._tg.send_chat_action(chat_id, "typing")
                raw = self._download_document(doc["file_id"])
                res = analyze_endurance({
                    "filename": filename,
                    "content_b64": base64.b64encode(raw).decode("ascii"),
                    "save": True,
                    "use_ai": True,
                })
                md = _format_endurance_markdown(res)
                self._session.set_workout(md, json.dumps(res["context"], default=str), f"{res['activity_name']} ({filename})")
                self._send_workout_result(chat_id, md, res["charts"])
            else:
                self._tg.send_markdown(chat_id, "Send a `.gpx` or `.tcx` run file, or paste a strength workout as text.")
            return

        text = (msg.get("text") or "").strip()
        if not text:
            return

        if text.startswith("/"):
            parts = text.split(maxsplit=1)
            cmd = parts[0].lower().split("@", 1)[0]
            args = parts[1].strip() if len(parts) > 1 else ""

            if cmd == "/start":
                self._tg.send_markdown(
                    chat_id,
                    "👋 I'm **VayuFit** (`pacepilot-ai`).\n\n"
                    "- Paste any **Hevy / strength workout** text and I'll send full metrics, PRs, charts, and Gemini coaching.\n"
                    "- Send a **`.gpx` or `.tcx` file** for run analysis (HR zones, splits, decoupling, charts).\n"
                    "- After any workout, ask me follow-up questions for 30 minutes!\n\n"
                    "Try `/sample` right now to see a live briefing + charts, or `/help` for commands.",
                )
            elif cmd == "/help":
                self._tg.send_markdown(
                    chat_id,
                    "**Commands**\n"
                    "- `/sample` — run a sample strength workout with charts + Gemini coach\n"
                    "- `/last` — resend the latest briefing\n"
                    "- `/history` — list your recent saved workouts\n"
                    "- `/profile` — view profile (`/profile goal <text>` to update)\n"
                    "- `/forget` — clear the 30-minute conversation\n"
                    "- Or just **paste a workout**, **upload a `.gpx`/`.tcx`**, or **ask a question**!",
                )
            elif cmd == "/sample":
                self._tg.send_chat_action(chat_id, "typing")
                res = analyze_strength({
                    "title": "Sample Upper Body",
                    "duration_min": 50,
                    "text": SAMPLE_HEVY_WORKOUT,
                    "save": False,
                    "use_ai": True,
                })
                md = _format_strength_markdown(res)
                self._session.set_workout(md, json.dumps(res["context"], default=str), SAMPLE_HEVY_WORKOUT)
                self._send_workout_result(chat_id, md, res["charts"])
            elif cmd == "/last":
                if self._session.last_briefing_md:
                    self._tg.send_markdown(chat_id, self._session.last_briefing_md)
                else:
                    self._tg.send_markdown(chat_id, "No briefing yet in this session. Try `/sample` or paste a workout!")
            elif cmd == "/history":
                store = _load_store()
                lines = []
                for x in store.get("strength_history", [])[-5:]:
                    lines.append(f"- Strength: {x['title']} ({x['total_volume_kg']:.0f} kg, {x['working_set_count']} sets)")
                for x in store.get("endurance_history", [])[-5:]:
                    lines.append(f"- {x['sport_type']}: {x['name']} ({x['distance_m'] / 1000:.2f} km, {x['classification']})")
                self._tg.send_markdown(chat_id, "**Recent Workouts**\n" + ("\n".join(lines) if lines else "No workouts saved yet."))
            elif cmd == "/profile":
                store = _load_store()
                if args.lower().startswith("goal "):
                    store["profile"]["training_goal"] = args[5:].strip()
                    _save_store(store)
                    self._tg.send_markdown(chat_id, f"Updated training goal to: **{store['profile']['training_goal']}**")
                else:
                    p = store["profile"]
                    self._tg.send_markdown(
                        chat_id,
                        "**Profile**\n"
                        f"- Goal: {p.get('training_goal')}\n"
                        f"- Max HR: {p.get('max_hr') or '—'} | Resting HR: {p.get('resting_hr') or '—'}\n"
                        f"- Bodyweight: {p.get('bodyweight_kg') or '—'} kg\n\n"
                        "_Update goal with `/profile goal Build strength and run a sub-25 5K`._",
                    )
            elif cmd == "/forget":
                self._session.clear()
                self._tg.send_markdown(chat_id, "Cleared. Fresh start.")
            else:
                self._tg.send_markdown(chat_id, f"Unknown command `{cmd}`. Try `/help`.")
            return

        # Detect pasted strength workout (contains at least one "<weight> kg/lb x <reps>" line)
        if _WORKOUT_HINT_RE.search(text):
            self._tg.send_chat_action(chat_id, "typing")
            first_line = next((ln.strip() for ln in text.splitlines() if ln.strip() and "hevy" not in ln.lower()), "Strength Session")
            title = "Strength Session" if _WORKOUT_HINT_RE.search(first_line) else first_line[:60]
            res = analyze_strength({"title": title, "duration_min": 50, "text": text, "save": True, "use_ai": True})
            md = _format_strength_markdown(res)
            self._session.set_workout(md, json.dumps(res["context"], default=str), text)
            self._send_workout_result(chat_id, md, res["charts"])
            return

        # Otherwise treat as a conversation message
        self._handle_conversation(chat_id, text)

    def run_forever(self) -> None:
        self._tg.delete_webhook()
        me = self._tg.get_me().get("result", {})
        print(f"VayuFit Telegram Bot running as @{me.get('username')} (long polling, owner={self._owner_chat_id})")
        print("Press Ctrl+C to stop.")
        offset: int | None = None
        while True:
            try:
                params: dict[str, Any] = {"timeout": 25, "allowed_updates": ["message"]}
                if offset is not None:
                    params["offset"] = offset
                resp = self._http.get(f"https://api.telegram.org/bot{self._token}/getUpdates", params=params)
                data = resp.json()
                if not data.get("ok"):
                    print("getUpdates error:", data)
                    time.sleep(3)
                    continue
                for upd in data.get("result", []):
                    offset = upd["update_id"] + 1
                    msg = upd.get("message")
                    if msg:
                        try:
                            self.handle_message(msg)
                        except Exception as exc:
                            traceback.print_exc()
                            if msg.get("chat", {}).get("id") == self._owner_chat_id:
                                self._tg.send_markdown(self._owner_chat_id, f"⚠️ Error: {exc}")
            except KeyboardInterrupt:
                print("\nStopped.")
                break
            except Exception as exc:
                print(f"Polling hiccup: {exc}")
                time.sleep(3)


def main() -> None:
    token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    chat_id_raw = (os.getenv("TELEGRAM_OWNER_CHAT_ID") or "").strip()
    if not token or not chat_id_raw:
        raise SystemExit("Please set TELEGRAM_BOT_TOKEN and TELEGRAM_OWNER_CHAT_ID in .env first.")
    VayuFitTelegramBot(token, int(chat_id_raw)).run_forever()


if __name__ == "__main__":
    main()
