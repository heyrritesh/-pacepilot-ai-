"""Pure-stdlib GPX and TCX file parser for Strava-free endurance analysis.

Converts exported .gpx or .tcx workout files (free to download from Strava,
Garmin, Wahoo, Apple Watch apps, etc.) into the same `(activity_dict,
streams_raw)` shape that `app.agents.data_agent.build_endurance_context`
expects — so the entire endurance metrics engine and chart library run
without a Strava API subscription.
"""
from __future__ import annotations

import math
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from hashlib import sha1

_EARTH_RADIUS_M = 6_371_000.0


def _local_name(tag: str) -> str:
    """Strip XML namespace prefix `{...}local` -> `local`."""
    if "}" in tag:
        return tag.split("}", 1)[1]
    return tag


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2) ** 2
    return 2 * _EARTH_RADIUS_M * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _parse_iso_time(text: str) -> datetime:
    cleaned = text.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _child_text(elem: ET.Element, target: str) -> str | None:
    for child in elem:
        if _local_name(child.tag) == target and child.text:
            return child.text.strip()
    return None


def _descendant_text(elem: ET.Element, target: str) -> str | None:
    for node in elem.iter():
        if _local_name(node.tag) == target and node.text:
            return node.text.strip()
    return None


def _build_output(
    *,
    name: str,
    sport_type: str,
    points: list[dict],
    raw_bytes: bytes,
) -> tuple[dict, dict]:
    if not points:
        raise ValueError("No trackpoints with timestamps found in file.")

    points.sort(key=lambda p: p["dt"])
    start_dt = points[0]["dt"]

    times: list[int] = []
    distances: list[float] = []
    hrs: list[int | None] = []
    alts: list[float | None] = []
    cads: list[int | None] = []
    vels: list[float] = []
    grades: list[float] = []
    moving: list[bool] = []

    cum_dist = 0.0
    elev_gain = 0.0
    moving_time_s = 0.0
    prev_lat: float | None = None
    prev_lon: float | None = None
    prev_alt: float | None = None
    prev_t: float | None = None
    prev_d: float | None = None

    for p in points:
        t = (p["dt"] - start_dt).total_seconds()
        if prev_t is not None and t < prev_t:
            continue

        if p.get("distance_m") is not None:
            cum_dist = float(p["distance_m"])
        elif p.get("lat") is not None and p.get("lon") is not None:
            if prev_lat is not None and prev_lon is not None:
                step = _haversine_m(prev_lat, prev_lon, p["lat"], p["lon"])
                dt_gap = (t - prev_t) if prev_t is not None else 0.0
                if dt_gap <= 0 or (step / dt_gap) <= 25.0:  # ignore GPS teleport glitches (>90 km/h)
                    cum_dist += step
            prev_lat, prev_lon = p["lat"], p["lon"]

        alt = p.get("alt")
        if alt is not None and prev_alt is not None and alt > prev_alt:
            delta_alt = alt - prev_alt
            if 0.0 < delta_alt < 30.0:
                elev_gain += delta_alt

        if prev_t is None or prev_d is None:
            vel = 0.0
            grade = 0.0
            is_moving = True
        else:
            dt_s = t - prev_t
            dd_m = cum_dist - prev_d
            vel = dd_m / dt_s if dt_s > 0 else 0.0
            if alt is not None and prev_alt is not None and dd_m >= 2.0:
                grade = max(-35.0, min(35.0, (alt - prev_alt) / dd_m * 100.0))
            else:
                grade = 0.0
            is_moving = dt_s <= 0 or vel >= 0.4
            if is_moving and dt_s > 0:
                moving_time_s += dt_s

        times.append(int(round(t)))
        distances.append(round(cum_dist, 2))
        hrs.append(p.get("hr"))
        alts.append(alt)
        cads.append(p.get("cad"))
        vels.append(round(vel, 3))
        grades.append(round(grade, 2))
        moving.append(is_moving)

        prev_t = t
        prev_d = cum_dist
        if alt is not None:
            prev_alt = alt

    elapsed_time_s = int(round((points[-1]["dt"] - start_dt).total_seconds()))
    if moving_time_s <= 0:
        moving_time_s = float(elapsed_time_s)

    valid_hrs = [h for h in hrs if h is not None]
    avg_hr = round(sum(valid_hrs) / len(valid_hrs), 1) if valid_hrs else None
    max_hr = max(valid_hrs) if valid_hrs else None

    streams_raw: dict = {
        "time": {"data": times},
        "distance": {"data": distances},
        "velocity_smooth": {"data": vels},
        "grade_smooth": {"data": grades},
        "moving": {"data": moving},
    }
    if valid_hrs:
        streams_raw["heartrate"] = {"data": [h if h is not None else int(round(avg_hr)) for h in hrs]}
    if any(a is not None for a in alts):
        first_alt = next(a for a in alts if a is not None)
        streams_raw["altitude"] = {"data": [a if a is not None else first_alt for a in alts]}
    if any(c is not None for c in cads):
        streams_raw["cadence"] = {"data": [c if c is not None else 0 for c in cads]}

    activity_id = int(sha1(raw_bytes).hexdigest()[:12], 16)
    activity = {
        "id": activity_id,
        "name": name,
        "sport_type": sport_type,
        "type": sport_type,
        "start_date": start_dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        "distance": round(cum_dist, 2),
        "moving_time": int(round(moving_time_s)),
        "elapsed_time": elapsed_time_s,
        "total_elevation_gain": round(elev_gain, 1),
        "average_heartrate": avg_hr,
        "max_heartrate": max_hr,
    }
    return activity, streams_raw


def parse_gpx(data: bytes, default_name: str = "GPX Run") -> tuple[dict, dict]:
    root = ET.fromstring(data)
    name = default_name
    sport_type = "Run"
    points: list[dict] = []

    for node in root.iter():
        tag = _local_name(node.tag)
        if tag == "trk":
            trk_name = _child_text(node, "name")
            if trk_name:
                name = trk_name
            trk_type = _child_text(node, "type")
            if trk_type:
                lower = trk_type.lower()
                if "ride" in lower or "cycl" in lower or "bike" in lower:
                    sport_type = "Ride"
                elif "walk" in lower:
                    sport_type = "Walk"
                elif "hike" in lower:
                    sport_type = "Hike"
                else:
                    sport_type = "Run"
        elif tag == "trkpt":
            time_text = _child_text(node, "time")
            if not time_text:
                continue
            lat = float(node.attrib["lat"]) if "lat" in node.attrib else None
            lon = float(node.attrib["lon"]) if "lon" in node.attrib else None
            ele_text = _child_text(node, "ele")
            hr_text = _descendant_text(node, "hr")
            cad_text = _descendant_text(node, "cad")
            points.append({
                "dt": _parse_iso_time(time_text),
                "lat": lat,
                "lon": lon,
                "alt": float(ele_text) if ele_text else None,
                "hr": int(float(hr_text)) if hr_text else None,
                "cad": int(float(cad_text)) if cad_text else None,
            })

    return _build_output(name=name, sport_type=sport_type, points=points, raw_bytes=data)


def parse_tcx(data: bytes, default_name: str = "TCX Run") -> tuple[dict, dict]:
    root = ET.fromstring(data)
    name = default_name
    sport_type = "Run"
    points: list[dict] = []

    for node in root.iter():
        tag = _local_name(node.tag)
        if tag == "Activity":
            sport_attr = (node.attrib.get("Sport") or "").lower()
            if "bik" in sport_attr or "cycl" in sport_attr:
                sport_type = "Ride"
            elif "walk" in sport_attr:
                sport_type = "Walk"
            else:
                sport_type = "Run"
            notes = _child_text(node, "Notes")
            if notes:
                name = notes
        elif tag == "Trackpoint":
            time_text = _child_text(node, "Time")
            if not time_text:
                continue
            lat_text = _descendant_text(node, "LatitudeDegrees")
            lon_text = _descendant_text(node, "LongitudeDegrees")
            alt_text = _child_text(node, "AltitudeMeters")
            dist_text = _child_text(node, "DistanceMeters")
            hr_elem = next((c for c in node if _local_name(c.tag) == "HeartRateBpm"), None)
            hr_text = _child_text(hr_elem, "Value") if hr_elem is not None else None
            cad_text = _child_text(node, "Cadence") or _descendant_text(node, "RunCadence")
            points.append({
                "dt": _parse_iso_time(time_text),
                "lat": float(lat_text) if lat_text else None,
                "lon": float(lon_text) if lon_text else None,
                "alt": float(alt_text) if alt_text else None,
                "distance_m": float(dist_text) if dist_text else None,
                "hr": int(float(hr_text)) if hr_text else None,
                "cad": int(float(cad_text)) if cad_text else None,
            })

    return _build_output(name=name, sport_type=sport_type, points=points, raw_bytes=data)


def parse_endurance_file(filename: str, data: bytes) -> tuple[dict, dict]:
    lower = filename.lower()
    if lower.endswith(".gpx"):
        return parse_gpx(data, default_name=filename.rsplit(".", 1)[0])
    if lower.endswith(".tcx"):
        return parse_tcx(data, default_name=filename.rsplit(".", 1)[0])
    # Fallback sniff by XML root tag
    root_tag = _local_name(ET.fromstring(data).tag).lower()
    if root_tag == "gpx":
        return parse_gpx(data, default_name=filename)
    if "trainingcenterdatabase" in root_tag:
        return parse_tcx(data, default_name=filename)
    raise ValueError("Unsupported file format. Please upload a .gpx or .tcx file.")
