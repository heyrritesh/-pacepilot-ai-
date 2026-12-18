#!/usr/bin/env python3
"""100% free local VayuFit web dashboard — zero Strava API, zero Telegram,
zero Postgres/Redis/Vercel required.

Run:
    .\\.venv\\Scripts\\python.exe scripts\\local_app.py
Then open http://127.0.0.1:8787 in your browser.

Reuses the exact VayuFit parsers, pure-Python metrics engines, matplotlib
chart presets, and (optionally, if GEMINI_API_KEY is set in .env) the Gemini
Strength/Endurance Analyst agents.
"""
from __future__ import annotations

import base64
import json
import math
import os
import sys
import traceback
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv

load_dotenv(ROOT / ".env")

from app.agents.data_agent import build_endurance_context, samples_from_streams
from app.agents.endurance_analyst import EnduranceAnalystAgent
from app.agents.strength_analyst import StrengthAnalystAgent
from app.charts import endurance as endurance_charts
from app.charts import strength as strength_charts
from app.clients.gemini import GeminiClient
from app.metrics import endurance as endurance_metrics
from app.metrics import strength as strength_metrics
from app.metrics.muscle_mapping import normalize_exercise_name
from app.models.enums import SetType
from app.models.history import ExerciseBests, PreviousOccurrence, SessionBests
from app.models.parsed import RawParsedSet
from app.models.profile import AthleteProfile
from app.parsers.gpx_tcx import parse_endurance_file
from app.parsers.hevy_strava_description import parse_hevy_strava_description

DATA_FILE = ROOT / "data" / "local_history.json"
HOST = "127.0.0.1"
PORT = 8787

DEFAULT_STORE: dict[str, Any] = {
    "profile": {
        "max_hr": 190,
        "resting_hr": 58,
        "lthr": None,
        "bodyweight_kg": 72.0,
        "training_goal": "Hybrid — lifting + running, general fitness",
    },
    "strength_history": [],
    "endurance_history": [],
}

SAMPLE_HEVY_WORKOUT = """Logged with hevyapp.com

Bench Press (Barbell)
Set 1: 40 kg x 10 (warm up)
Set 2: 60 kg x 8
Set 3: 70 kg x 6
Set 4: 70 kg x 6

Incline Dumbbell Press
Set 1: 22.5 kg x 10
Set 2: 25 kg x 8
Set 3: 25 kg x 8

Lat Pulldown (Cable)
Set 1: 55 kg x 10
Set 2: 60 kg x 8
Set 3: 60 kg x 8

Shoulder Press (Dumbbell)
Set 1: 15 kg x 10
Set 2: 17.5 kg x 8
Set 3: 17.5 kg x 7

Triceps Pushdown (Cable)
Set 1: 25 kg x 12
Set 2: 27.5 kg x 10
"""


class _LocalCallCounter:
    """In-memory replacement for Redis DailyCallCounter (no Upstash needed)."""

    def __init__(self, cap: int) -> None:
        self._cap = cap
        self._day = ""
        self._count = 0

    def check_and_increment(self) -> int:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if today != self._day:
            self._day = today
            self._count = 0
        self._count += 1
        if self._count > self._cap:
            raise RuntimeError(f"Daily local Gemini cap ({self._cap}) exceeded.")
        return self._count


_GEMINI_COUNTER = _LocalCallCounter(int(os.getenv("GEMINI_DAILY_CALL_CAP", "200") or "200"))


def _get_gemini_client() -> tuple[GeminiClient | None, str]:
    api_key = (os.getenv("GEMINI_API_KEY") or "").strip()
    if not api_key:
        return None, ""
    from google import genai

    runner = genai.Client(api_key=api_key)
    model = (os.getenv("GEMINI_MODEL_ANALYST") or "gemini-3.5-flash-lite").strip()
    return GeminiClient(runner, _GEMINI_COUNTER), model


def _load_store() -> dict[str, Any]:
    if not DATA_FILE.exists():
        return json.loads(json.dumps(DEFAULT_STORE))
    try:
        data = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        for k, v in DEFAULT_STORE.items():
            data.setdefault(k, json.loads(json.dumps(v)))
        return data
    except Exception:
        return json.loads(json.dumps(DEFAULT_STORE))


def _save_store(store: dict[str, Any]) -> None:
    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    DATA_FILE.write_text(json.dumps(store, indent=2), encoding="utf-8")


def _png_b64(buf) -> str:
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def _profile_from_store(store: dict[str, Any]) -> AthleteProfile:
    p = store.get("profile", {})
    return AthleteProfile(
        max_hr=p.get("max_hr") or None,
        resting_hr=p.get("resting_hr") or None,
        lthr=p.get("lthr") or None,
        bodyweight_kg=p.get("bodyweight_kg") or None,
        training_goal=p.get("training_goal") or DEFAULT_STORE["profile"]["training_goal"],
    )


def _compute_strength_history_inputs(history: list[dict[str, Any]]):
    previous_occurrences: dict[str, PreviousOccurrence] = {}
    exercise_bests: dict[str, ExerciseBests] = {}
    session_bests = SessionBests()

    for entry in history:
        dt = datetime.fromisoformat(entry["start_time"])
        vol = float(entry.get("total_volume_kg", 0))
        if session_bests.highest_session_volume_kg is None or vol > session_bests.highest_session_volume_kg:
            session_bests.highest_session_volume_kg = vol

        for ex in entry.get("exercises", []):
            key = ex["key"]
            working = [
                RawParsedSet(
                    weight_kg=float(s["weight_kg"]),
                    reps=int(s["reps"]),
                    set_type=SetType(s.get("set_type", "normal")),
                )
                for s in ex.get("sets", [])
                if s.get("set_type", "normal") != "warmup"
            ]
            if working:
                previous_occurrences[key] = PreviousOccurrence(date=dt, sets=working)

            bests = exercise_bests.setdefault(key, ExerciseBests())
            ex_vol = float(ex.get("volume_kg", 0))
            if bests.highest_exercise_volume_kg is None or ex_vol > bests.highest_exercise_volume_kg:
                bests.highest_exercise_volume_kg = ex_vol
            top_w = float(ex.get("top_set_weight_kg", 0))
            if bests.heaviest_weight_kg is None or top_w > bests.heaviest_weight_kg:
                bests.heaviest_weight_kg = top_w
            e1rm = ex.get("best_e1rm_kg")
            if e1rm is not None and (bests.best_e1rm_kg is None or float(e1rm) > bests.best_e1rm_kg):
                bests.best_e1rm_kg = float(e1rm)
            for s in working:
                wk = round(s.weight_kg, 2)
                if s.reps > bests.max_reps_at_weight.get(wk, 0):
                    bests.max_reps_at_weight[wk] = s.reps

    return previous_occurrences, exercise_bests, session_bests


def _build_sample_5k_gpx() -> tuple[str, bytes]:
    """Generate a realistic 5 km run GPX with slight negative split + HR drift."""
    start = datetime.now(timezone.utc) - timedelta(minutes=32)
    base_lat, base_lon = 28.6139, 77.2090
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<gpx version="1.1" creator="VayuFit Sample" '
        'xmlns="http://www.topografix.com/GPX/1/1" '
        'xmlns:gpxtpx="http://www.garmin.com/xmlschemas/TrackPointExtension/v1">',
        "  <trk><name>Sample Easy 5K</name><type>running</type><trkseg>",
    ]
    total_steps = 300  # 300 x 6s = 30 min (~6:00/km)
    dist = 0.0
    for i in range(total_steps + 1):
        t = start + timedelta(seconds=i * 6)
        progress = i / total_steps
        lat = base_lat + (dist / 111_320.0)
        lon = base_lon + 0.0005 * math.sin(progress * 2 * math.pi)
        ele = 215.0 + 8.0 * math.sin(progress * 3 * math.pi)
        hr = int(round(138 + 22 * progress + 3 * math.sin(i / 8)))
        cad = int(round(172 + 4 * math.cos(i / 10)))
        lines.append(
            f'    <trkpt lat="{lat:.6f}" lon="{lon:.6f}">'
            f"<ele>{ele:.1f}</ele>"
            f'<time>{t.isoformat().replace("+00:00", "Z")}</time>'
            f"<extensions><gpxtpx:TrackPointExtension>"
            f"<gpxtpx:hr>{hr}</gpxtpx:hr><gpxtpx:cad>{cad}</gpxtpx:cad>"
            f"</gpxtpx:TrackPointExtension></extensions></trkpt>"
        )
        dist += 16.67 + 0.8 * progress  # slight negative split
    lines.extend(["  </trkseg></trk></gpx>"])
    return "sample_5k.gpx", "\n".join(lines).encode("utf-8")


def analyze_strength(payload: dict[str, Any]) -> dict[str, Any]:
    text = (payload.get("text") or "").strip()
    if not text:
        raise ValueError("Please paste a workout first.")
    title = (payload.get("title") or "Strength Session").strip()
    duration_min = max(1, int(float(payload.get("duration_min") or 45)))
    save_to_history = bool(payload.get("save", True))

    store = _load_store()
    profile = _profile_from_store(store)
    prev_occ, ex_bests, sess_bests = _compute_strength_history_inputs(store["strength_history"])

    parsed = parse_hevy_strava_description(text, title)
    if not parsed.exercises:
        raise ValueError("No exercises/sets could be parsed. Use lines like 'Bench Press' followed by 'Set 1: 60 kg x 8'.")

    now = datetime.now(timezone.utc)
    ctx = strength_metrics.build_strength_workout_context(
        parsed,
        strava_activity_id=int(now.timestamp()),
        start_time=now,
        duration_s=duration_min * 60,
        previous_occurrences=prev_occ,
        exercise_bests=ex_bests,
        session_bests=sess_bests,
    )

    charts: list[dict[str, str]] = []
    if ctx.volume_by_muscle_group:
        charts.append({
            "title": "Volume by Muscle Group",
            "src": _png_b64(strength_charts.s01_volume_by_muscle(ctx.volume_by_muscle_group)),
        })
    if ctx.exercises:
        first_ex = ctx.exercises[0]
        charts.append({
            "title": f"Set Breakdown — {first_ex.exercise_name}",
            "src": _png_b64(strength_charts.s04_set_breakdown(first_ex.exercise_name, first_ex.sets)),
        })

    prev_volumes = {
        e["name"]: e["volume_kg"]
        for sess in store["strength_history"][-3:]
        for e in sess.get("exercises", [])
    }
    curr_volumes = {ex.exercise_name: ex.volume_kg for ex in ctx.exercises}
    if any(name in prev_volumes for name in curr_volumes):
        charts.append({
            "title": "This Session vs Last Time",
            "src": _png_b64(strength_charts.s05_session_vs_last(curr_volumes, prev_volumes)),
        })

    # Save to local JSON history
    if save_to_history:
        store["strength_history"].append({
            "id": ctx.strava_activity_id,
            "title": ctx.title,
            "start_time": now.isoformat(),
            "duration_min": duration_min,
            "total_volume_kg": ctx.total_volume_kg,
            "working_set_count": ctx.working_set_count,
            "exercises": [
                {
                    "name": ex.exercise_name,
                    "key": normalize_exercise_name(ex.exercise_name),
                    "volume_kg": ex.volume_kg,
                    "top_set_weight_kg": ex.top_set_weight_kg,
                    "best_e1rm_kg": ex.best_e1rm_kg,
                    "sets": [
                        {
                            "weight_kg": s.weight_kg,
                            "reps": s.reps,
                            "set_type": s.set_type.value,
                        }
                        for s in ex.sets
                    ],
                }
                for ex in ctx.exercises
            ],
        })
        _save_store(store)

    ai_analysis = None
    ai_note = None
    if payload.get("use_ai", True):
        gemini, model = _get_gemini_client()
        if gemini is None:
            ai_note = "Add GEMINI_API_KEY in .env to enable AI coaching commentary (metrics & charts always run free locally)."
        else:
            try:
                agent = StrengthAnalystAgent(gemini, model)
                ai = agent.analyze(
                    context=ctx,
                    recent_history_json=json.dumps(store["strength_history"][-5:], default=str),
                    raw_activity_text=text,
                    training_goal=profile.training_goal,
                )
                ai_analysis = ai.model_dump()
            except Exception as exc:
                ai_note = f"AI commentary skipped ({type(exc).__name__}: {exc}). Deterministic metrics & charts are shown above."

    return {
        "context": ctx.model_dump(mode="json"),
        "charts": charts,
        "ai": ai_analysis,
        "ai_note": ai_note,
    }


def analyze_endurance(payload: dict[str, Any]) -> dict[str, Any]:
    if payload.get("use_sample"):
        filename, data = _build_sample_5k_gpx()
    else:
        filename = (payload.get("filename") or "workout.gpx").strip()
        b64 = payload.get("content_b64") or ""
        if not b64:
            raise ValueError("Please choose a .gpx or .tcx file first.")
        data = base64.b64decode(b64)

    save_to_history = bool(payload.get("save", True))
    store = _load_store()
    profile = _profile_from_store(store)

    activity, streams_raw = parse_endurance_file(filename, data)
    now = datetime.now(timezone.utc)
    cutoff_7d = now - timedelta(days=7)
    cutoff_28d = now - timedelta(days=28)

    recent_7d = 0.0
    recent_28d = 0.0
    dists_28d: list[float] = []
    for entry in store["endurance_history"]:
        dt = datetime.fromisoformat(entry["start_time"])
        d = float(entry.get("distance_m", 0))
        if dt >= cutoff_28d:
            recent_28d += d
            dists_28d.append(d)
        if dt >= cutoff_7d:
            recent_7d += d
    dists_28d.sort()
    median_28d = dists_28d[len(dists_28d) // 2] if dists_28d else None
    chronic_weekly_avg = recent_28d / 4.0 if recent_28d > 0 else activity["distance"]

    ctx = build_endurance_context(
        activity,
        streams_raw,
        [],
        profile=profile,
        median_28d_distance_m=median_28d,
        acute_7d_load=recent_7d + activity["distance"],
        chronic_28d_load=chronic_weekly_avg,
    )

    samples = samples_from_streams(streams_raw)
    charts: list[dict[str, str]] = []
    if any(z.seconds > 0 for z in ctx.zone_distribution):
        charts.append({
            "title": "Time in HR Zone",
            "src": _png_b64(endurance_charts.e01_hr_zone_distribution(ctx.zone_distribution)),
        })
    if any(s.heartrate is not None for s in samples) and len(samples) >= 2:
        charts.append({
            "title": "Pace & Heart Rate vs Distance",
            "src": _png_b64(endurance_charts.e03_pace_hr_dual(samples)),
        })
    if ctx.splits:
        charts.append({
            "title": "Kilometer Splits",
            "src": _png_b64(endurance_charts.e04_splits_bar(ctx.splits)),
        })

    if save_to_history:
        store["endurance_history"].append({
            "id": activity["id"],
            "name": activity["name"],
            "sport_type": activity["sport_type"],
            "start_time": ctx.start_time.isoformat(),
            "distance_m": activity["distance"],
            "moving_time_s": activity["moving_time"],
            "avg_hr": activity.get("average_heartrate"),
            "classification": ctx.classification.value,
        })
        _save_store(store)

    ai_analysis = None
    ai_note = None
    if payload.get("use_ai", True):
        gemini, model = _get_gemini_client()
        if gemini is None:
            ai_note = "Add GEMINI_API_KEY in .env to enable AI coaching commentary (metrics & charts always run free locally)."
        else:
            try:
                agent = EnduranceAnalystAgent(gemini, model)
                ai = agent.analyze(
                    context=ctx,
                    recent_history_json=json.dumps(store["endurance_history"][-5:], default=str),
                    raw_activity_text=f"{activity['name']} ({filename})",
                    training_goal=profile.training_goal,
                )
                ai_analysis = ai.model_dump()
            except Exception as exc:
                ai_note = f"AI commentary skipped ({type(exc).__name__}: {exc}). Deterministic metrics & charts are shown above."

    return {
        "filename": filename,
        "activity_name": activity["name"],
        "context": ctx.model_dump(mode="json"),
        "charts": charts,
        "ai": ai_analysis,
        "ai_note": ai_note,
    }


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>VayuFit — Free Local Coach (pacepilot-ai)</title>
<style>
  :root {
    --bg: #111318; --card: #1a1d24; --border: #2a2f3a;
    --text: #e8e9ec; --muted: #8b93a7; --accent: #4ff7a8; --accent2: #5cb8ff; --warn: #f7c948; --bad: #f76f4f;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; background: var(--bg); color: var(--text); }
  header { padding: 18px 24px; border-bottom: 1px solid var(--border); display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 10px; }
  header h1 { margin: 0; font-size: 20px; }
  header h1 span { color: var(--accent); }
  .badge { font-size: 12px; color: var(--muted); background: var(--card); padding: 4px 10px; border-radius: 999px; border: 1px solid var(--border); }
  main { max-width: 1040px; margin: 20px auto; padding: 0 18px 60px; }
  .tabs { display: flex; gap: 8px; margin-bottom: 16px; flex-wrap: wrap; }
  .tab { background: var(--card); color: var(--muted); border: 1px solid var(--border); padding: 9px 16px; border-radius: 8px; cursor: pointer; font-weight: 600; }
  .tab.active { color: #0b1410; background: var(--accent); border-color: var(--accent); }
  .panel { display: none; }
  .panel.active { display: block; }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 18px; margin-bottom: 16px; }
  label { display: block; font-size: 13px; color: var(--muted); margin-bottom: 6px; }
  input[type=text], input[type=number], textarea {
    width: 100%; background: #111318; color: var(--text); border: 1px solid var(--border);
    border-radius: 8px; padding: 10px; font-size: 14px; font-family: inherit;
  }
  textarea { font-family: ui-monospace, SFMono-Regular, Consolas, monospace; min-height: 220px; resize: vertical; }
  .row { display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 12px; margin-bottom: 12px; }
  .actions { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; margin-top: 12px; }
  button.primary { background: var(--accent); color: #0b1410; border: none; padding: 10px 18px; border-radius: 8px; font-weight: 700; cursor: pointer; }
  button.secondary { background: transparent; color: var(--text); border: 1px solid var(--border); padding: 9px 14px; border-radius: 8px; cursor: pointer; }
  button.danger { background: transparent; color: var(--bad); border: 1px solid #592e25; padding: 8px 12px; border-radius: 8px; cursor: pointer; }
  button:disabled { opacity: 0.6; cursor: wait; }
  .stats { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 10px; margin-bottom: 14px; }
  .stat { background: #111318; border: 1px solid var(--border); border-radius: 10px; padding: 12px; }
  .stat .k { font-size: 12px; color: var(--muted); }
  .stat .v { font-size: 20px; font-weight: 700; margin-top: 4px; color: var(--text); }
  .charts { display: grid; grid-template-columns: repeat(auto-fit, minmax(360px, 1fr)); gap: 14px; margin-top: 12px; }
  .chart-box { background: #111318; border: 1px solid var(--border); border-radius: 10px; padding: 10px; }
  .chart-box img { width: 100%; border-radius: 6px; display: block; }
  .chart-box .ctitle { font-size: 12px; color: var(--muted); margin-bottom: 6px; }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th, td { text-align: left; padding: 8px; border-bottom: 1px solid var(--border); }
  th { color: var(--muted); font-weight: 600; }
  .pr-pill { display: inline-block; background: rgba(79,247,168,0.14); color: var(--accent); padding: 2px 8px; border-radius: 999px; font-size: 12px; margin: 2px 4px 2px 0; }
  .note { font-size: 13px; color: var(--warn); background: rgba(247,201,72,0.08); border: 1px solid rgba(247,201,72,0.3); padding: 10px 12px; border-radius: 8px; margin-top: 10px; }
  .err { font-size: 13px; color: var(--bad); background: rgba(247,111,79,0.08); border: 1px solid rgba(247,111,79,0.3); padding: 10px 12px; border-radius: 8px; margin-top: 10px; }
  .ai-box { background: #111318; border-left: 3px solid var(--accent2); padding: 14px; border-radius: 6px; margin-top: 12px; }
  .ai-box h3 { margin: 0 0 8px; font-size: 15px; color: var(--accent2); }
  .ai-box ul { margin: 4px 0 10px 18px; padding: 0; }
  .muted { color: var(--muted); font-size: 13px; }
</style>
</head>
<body>
<header>
  <h1><span>VayuFit</span> · Local Coach</h1>
  <div class="badge" id="statusBadge">100% Free · No Strava API needed</div>
</header>
<main>
  <div class="tabs">
    <button class="tab active" onclick="showTab('strength', this)">Strength Workout</button>
    <button class="tab" onclick="showTab('endurance', this)">Run / GPX / TCX</button>
    <button class="tab" onclick="showTab('history', this)">History & Profile</button>
  </div>

  <section id="panel-strength" class="panel active">
    <div class="card">
      <div class="row">
        <div>
          <label for="sTitle">Workout title</label>
          <input id="sTitle" type="text" value="Upper Body Push/Pull" />
        </div>
        <div>
          <label for="sDur">Duration (minutes)</label>
          <input id="sDur" type="number" min="1" value="55" />
        </div>
      </div>
      <label for="sText">Paste workout (Hevy copy/export format, or plain exercise + "60 kg x 8" lines)</label>
      <textarea id="sText" placeholder="Bench Press (Barbell)&#10;Set 1: 60 kg x 8&#10;Set 2: 65 kg x 6"></textarea>
      <div class="actions">
        <button class="primary" onclick="runStrength()">Analyze Strength Workout</button>
        <button class="secondary" onclick="loadSampleStrength()">Load Sample Workout</button>
        <label style="display:inline-flex;align-items:center;gap:6px;margin:0;cursor:pointer;">
          <input id="sSave" type="checkbox" checked /> Save to local history
        </label>
      </div>
      <div id="sError"></div>
    </div>
    <div id="sResult"></div>
  </section>

  <section id="panel-endurance" class="panel">
    <div class="card">
      <p class="muted" style="margin-top:0;">
        Upload any free <strong>.gpx</strong> or <strong>.tcx</strong> activity file exported from Strava, Garmin, Wahoo, Apple Watch, or Coros — no Strava API required.
      </p>
      <input id="eFile" type="file" accept=".gpx,.tcx,.xml" />
      <div class="actions">
        <button class="primary" onclick="runEndurance(false)">Analyze Uploaded File</button>
        <button class="secondary" onclick="runEndurance(true)">Try Sample 5K Run</button>
        <label style="display:inline-flex;align-items:center;gap:6px;margin:0;cursor:pointer;">
          <input id="eSave" type="checkbox" checked /> Save to local history
        </label>
      </div>
      <div id="eError"></div>
    </div>
    <div id="eResult"></div>
  </section>

  <section id="panel-history" class="panel">
    <div class="card">
      <h3 style="margin-top:0;">Athlete Profile</h3>
      <div class="row">
        <div><label>Max HR (bpm)</label><input id="pMaxHr" type="number" /></div>
        <div><label>Resting HR (bpm)</label><input id="pRestHr" type="number" /></div>
        <div><label>LTHR (optional)</label><input id="pLthr" type="number" /></div>
        <div><label>Bodyweight (kg)</label><input id="pBw" type="number" step="0.1" /></div>
      </div>
      <label>Training Goal</label>
      <input id="pGoal" type="text" />
      <div class="actions">
        <button class="primary" onclick="saveProfile()">Save Profile</button>
        <span id="pMsg" class="muted"></span>
      </div>
    </div>
    <div class="card">
      <div style="display:flex;justify-content:space-between;align-items:center;">
        <h3 style="margin:0;">Saved Local Workouts</h3>
        <button class="danger" onclick="clearHistory()">Clear History</button>
      </div>
      <div id="hList" style="margin-top:12px;"></div>
    </div>
  </section>
</main>
<script>
const SAMPLE_TEXT = __SAMPLE_TEXT__;
function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function fmtPace(secPerKm) {
  if (!secPerKm || !isFinite(secPerKm)) return '—';
  const m = Math.floor(secPerKm / 60), s = Math.round(secPerKm % 60);
  return `${m}:${String(s).padStart(2,'0')} /km`;
}
function fmtDur(sec) {
  const m = Math.floor(sec / 60), s = Math.round(sec % 60);
  return `${m}m ${String(s).padStart(2,'0')}s`;
}
function showTab(name, btn) {
  document.querySelectorAll('.panel').forEach(p => p.classList.remove('active'));
  document.querySelectorAll('.tab').forEach(b => b.classList.remove('active'));
  document.getElementById('panel-' + name).classList.add('active');
  btn.classList.add('active');
  if (name === 'history') loadState();
}
function loadSampleStrength() {
  document.getElementById('sText').value = SAMPLE_TEXT;
}
function renderAi(ai, note) {
  let html = '';
  if (ai) {
    html += `<div class="ai-box"><h3>AI Coach — ${esc(ai.headline)}</h3>`;
    if (ai.execution) html += `<p>${esc(ai.execution)}</p>`;
    if (ai.what_went_well?.length) html += `<strong>What went well</strong><ul>${ai.what_went_well.map(x=>`<li>${esc(x)}</li>`).join('')}</ul>`;
    if (ai.what_to_improve?.length) html += `<strong>What to improve</strong><ul>${ai.what_to_improve.map(x=>`<li>${esc(x)}</li>`).join('')}</ul>`;
    if (ai.next_session) html += `<p><strong>Next session:</strong> ${esc(ai.next_session)}</p>`;
    if (ai.watch_out) html += `<p><strong>Watch out:</strong> ${esc(ai.watch_out)}</p>`;
    html += `</div>`;
  } else if (note) {
    html += `<div class="note">${esc(note)}</div>`;
  }
  return html;
}
function renderCharts(charts) {
  if (!charts?.length) return '';
  return `<div class="charts">${charts.map(c =>
    `<div class="chart-box"><div class="ctitle">${esc(c.title)}</div><img src="${c.src}" alt="${esc(c.title)}" /></div>`
  ).join('')}</div>`;
}
async function runStrength() {
  const errEl = document.getElementById('sError'), resEl = document.getElementById('sResult');
  errEl.innerHTML = ''; resEl.innerHTML = '<div class="card muted">Computing metrics & rendering charts...</div>';
  try {
    const r = await fetch('/api/analyze/strength', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        title: document.getElementById('sTitle').value,
        duration_min: document.getElementById('sDur').value,
        text: document.getElementById('sText').value,
        save: document.getElementById('sSave').checked,
        use_ai: true
      })
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || 'Analysis failed');
    const c = d.context;
    const prs = (c.personal_records || []).map(p =>
      `<span class="pr-pill">PR · ${esc(p.exercise_name === '__session__' ? 'Session' : p.exercise_name)}: ${esc(p.record_type)} (${Number(p.value).toFixed(1)})</span>`
    ).join('');
    const rows = (c.exercises || []).map(ex => {
      const cmp = ex.comparison ? `${ex.comparison.delta_volume_pct >= 0 ? '+' : ''}${ex.comparison.delta_volume_pct.toFixed(1)}% vol` : 'First log';
      return `<tr><td>${esc(ex.exercise_name)}</td><td>${ex.working_set_count}</td><td>${ex.volume_kg.toFixed(0)} kg</td><td>${ex.top_set_weight_kg.toFixed(1)} kg</td><td>${ex.best_e1rm_kg ? ex.best_e1rm_kg.toFixed(1) + ' kg' : '—'}</td><td>${esc(cmp)}</td></tr>`;
    }).join('');
    const warns = (c.parser_warnings || []).length ? `<div class="note">${c.parser_warnings.map(esc).join('<br>')}</div>` : '';
    resEl.innerHTML = `<div class="card">
      <div class="stats">
        <div class="stat"><div class="k">Total Volume</div><div class="v">${c.total_volume_kg.toFixed(0)} kg</div></div>
        <div class="stat"><div class="k">Working Sets</div><div class="v">${c.working_set_count}</div></div>
        <div class="stat"><div class="k">Total Reps</div><div class="v">${c.total_reps}</div></div>
        <div class="stat"><div class="k">Density</div><div class="v">${c.density_kg_per_min.toFixed(1)} kg/m</div></div>
        <div class="stat"><div class="k">Push / Pull</div><div class="v">${c.push_pull_ratio ? c.push_pull_ratio.toFixed(2) : '—'}</div></div>
      </div>
      ${prs ? `<div style="margin-bottom:10px;">${prs}</div>` : ''}
      <table><thead><tr><th>Exercise</th><th>Working Sets</th><th>Volume</th><th>Top Weight</th><th>Best e1RM</th><th>vs Last</th></tr></thead><tbody>${rows}</tbody></table>
      ${warns}
      ${renderAi(d.ai, d.ai_note)}
      ${renderCharts(d.charts)}
    </div>`;
  } catch (e) {
    resEl.innerHTML = '';
    errEl.innerHTML = `<div class="err">${esc(e.message)}</div>`;
  }
}
async function runEndurance(useSample) {
  const errEl = document.getElementById('eError'), resEl = document.getElementById('eResult');
  errEl.innerHTML = '';
  let body = { use_sample: useSample, save: document.getElementById('eSave').checked, use_ai: true };
  if (!useSample) {
    const file = document.getElementById('eFile').files[0];
    if (!file) { errEl.innerHTML = '<div class="err">Choose a .gpx or .tcx file first (or click Try Sample 5K Run).</div>'; return; }
    const buf = await file.arrayBuffer();
    const bytes = new Uint8Array(buf);
    let bin = ''; for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
    body.filename = file.name;
    body.content_b64 = btoa(bin);
  }
  resEl.innerHTML = '<div class="card muted">Parsing trackpoints & rendering charts...</div>';
  try {
    const r = await fetch('/api/analyze/endurance', {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || 'Analysis failed');
    const c = d.context;
    const avgPace = c.distance_m > 0 ? (c.moving_time_s / (c.distance_m / 1000)) : null;
    const splitRows = (c.splits || []).map(s =>
      `<tr><td>${s.split_index}</td><td>${(s.distance_m/1000).toFixed(2)} km</td><td>${fmtPace(s.pace_s_per_km)}</td><td>${s.avg_hr ? s.avg_hr.toFixed(0) + ' bpm' : '—'}</td></tr>`
    ).join('');
    resEl.innerHTML = `<div class="card">
      <h3 style="margin-top:0;">${esc(d.activity_name)} <span class="badge">${esc(c.classification)}</span></h3>
      <div class="stats">
        <div class="stat"><div class="k">Distance</div><div class="v">${(c.distance_m/1000).toFixed(2)} km</div></div>
        <div class="stat"><div class="k">Moving Time</div><div class="v">${fmtDur(c.moving_time_s)}</div></div>
        <div class="stat"><div class="k">Avg Pace</div><div class="v">${fmtPace(avgPace)}</div></div>
        <div class="stat"><div class="k">Avg HR</div><div class="v">${c.avg_hr ? c.avg_hr.toFixed(0) + ' bpm' : '—'}</div></div>
        <div class="stat"><div class="k">Decoupling</div><div class="v">${c.decoupling_pct != null ? c.decoupling_pct.toFixed(1) + '%' : '—'}</div></div>
        <div class="stat"><div class="k">TRIMP</div><div class="v">${c.trimp != null ? c.trimp.toFixed(0) : '—'}</div></div>
      </div>
      ${splitRows ? `<table><thead><tr><th>Split</th><th>Dist</th><th>Pace</th><th>Avg HR</th></tr></thead><tbody>${splitRows}</tbody></table>` : ''}
      ${renderAi(d.ai, d.ai_note)}
      ${renderCharts(d.charts)}
    </div>`;
  } catch (e) {
    resEl.innerHTML = '';
    errEl.innerHTML = `<div class="err">${esc(e.message)}</div>`;
  }
}
async function loadState() {
  const r = await fetch('/api/state');
  const d = await r.json();
  document.getElementById('statusBadge').textContent = d.gemini_configured
    ? '100% Free · Gemini AI Enabled · No Strava API'
    : '100% Free · Local Metrics + Charts · No Strava API';
  const p = d.profile || {};
  document.getElementById('pMaxHr').value = p.max_hr ?? '';
  document.getElementById('pRestHr').value = p.resting_hr ?? '';
  document.getElementById('pLthr').value = p.lthr ?? '';
  document.getElementById('pBw').value = p.bodyweight_kg ?? '';
  document.getElementById('pGoal').value = p.training_goal ?? '';

  const sRows = (d.strength_history || []).slice().reverse().map(x =>
    `<tr><td>Strength</td><td>${esc(x.title)}</td><td>${Number(x.total_volume_kg).toFixed(0)} kg · ${x.working_set_count} sets</td><td>${esc(x.start_time.slice(0,16).replace('T',' '))}</td></tr>`
  );
  const eRows = (d.endurance_history || []).slice().reverse().map(x =>
    `<tr><td>${esc(x.sport_type)}</td><td>${esc(x.name)}</td><td>${(x.distance_m/1000).toFixed(2)} km · ${esc(x.classification)}</td><td>${esc(x.start_time.slice(0,16).replace('T',' '))}</td></tr>`
  );
  const all = sRows.concat(eRows);
  document.getElementById('hList').innerHTML = all.length
    ? `<table><thead><tr><th>Type</th><th>Title</th><th>Summary</th><th>Date</th></tr></thead><tbody>${all.join('')}</tbody></table>`
    : '<p class="muted">No local workouts saved yet.</p>';
}
async function saveProfile() {
  const r = await fetch('/api/profile', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      max_hr: Number(document.getElementById('pMaxHr').value) || null,
      resting_hr: Number(document.getElementById('pRestHr').value) || null,
      lthr: Number(document.getElementById('pLthr').value) || null,
      bodyweight_kg: Number(document.getElementById('pBw').value) || null,
      training_goal: document.getElementById('pGoal').value
    })
  });
  document.getElementById('pMsg').textContent = r.ok ? 'Saved!' : 'Error saving';
}
async function clearHistory() {
  if (!confirm('Clear all locally saved workouts?')) return;
  await fetch('/api/history/clear', { method: 'POST' });
  loadState();
}
loadSampleStrength();
loadState();
</script>
</body>
</html>
""".replace("__SAMPLE_TEXT__", json.dumps(SAMPLE_HEVY_WORKOUT))


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:  # keep console clean
        pass

    def _send_json(self, status: int, data: dict[str, Any]) -> None:
        raw = json.dumps(data, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length > 20 * 1024 * 1024:
            raise ValueError("Payload too large (max 20 MB).")
        return json.loads(self.rfile.read(length) or b"{}")

    def do_GET(self) -> None:
        if self.path == "/" or self.path.startswith("/?"):
            raw = HTML_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        elif self.path == "/api/state":
            store = _load_store()
            store["gemini_configured"] = bool((os.getenv("GEMINI_API_KEY") or "").strip())
            self._send_json(200, store)
        else:
            self._send_json(404, {"error": "not found"})

    def do_POST(self) -> None:
        try:
            payload = self._read_json()
            if self.path == "/api/analyze/strength":
                self._send_json(200, analyze_strength(payload))
            elif self.path == "/api/analyze/endurance":
                self._send_json(200, analyze_endurance(payload))
            elif self.path == "/api/profile":
                store = _load_store()
                store["profile"] = {
                    "max_hr": payload.get("max_hr"),
                    "resting_hr": payload.get("resting_hr"),
                    "lthr": payload.get("lthr"),
                    "bodyweight_kg": payload.get("bodyweight_kg"),
                    "training_goal": payload.get("training_goal") or DEFAULT_STORE["profile"]["training_goal"],
                }
                _save_store(store)
                self._send_json(200, {"ok": True})
            elif self.path == "/api/history/clear":
                store = _load_store()
                store["strength_history"] = []
                store["endurance_history"] = []
                _save_store(store)
                self._send_json(200, {"ok": True})
            else:
                self._send_json(404, {"error": "not found"})
        except Exception as exc:
            traceback.print_exc()
            self._send_json(400, {"error": str(exc)})


def main() -> None:
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"VayuFit Local Coach running at http://{HOST}:{PORT}")
    print("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
