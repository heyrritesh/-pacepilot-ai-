from __future__ import annotations

from app.agents.data_agent import build_endurance_context
from app.models.profile import AthleteProfile
from app.parsers.gpx_tcx import parse_endurance_file, parse_gpx, parse_tcx


SAMPLE_GPX = b"""<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="Test"
     xmlns="http://www.topografix.com/GPX/1/1"
     xmlns:gpxtpx="http://www.garmin.com/xmlschemas/TrackPointExtension/v1">
  <trk>
    <name>Morning Loop</name>
    <type>running</type>
    <trkseg>
      <trkpt lat="28.61390" lon="77.20900"><ele>215.0</ele><time>2026-12-01T06:00:00Z</time><extensions><gpxtpx:TrackPointExtension><gpxtpx:hr>138</gpxtpx:hr><gpxtpx:cad>172</gpxtpx:cad></gpxtpx:TrackPointExtension></extensions></trkpt>
      <trkpt lat="28.61840" lon="77.20900"><ele>218.0</ele><time>2026-12-01T06:03:00Z</time><extensions><gpxtpx:TrackPointExtension><gpxtpx:hr>145</gpxtpx:hr><gpxtpx:cad>174</gpxtpx:cad></gpxtpx:TrackPointExtension></extensions></trkpt>
      <trkpt lat="28.62290" lon="77.20900"><ele>221.0</ele><time>2026-12-01T06:06:00Z</time><extensions><gpxtpx:TrackPointExtension><gpxtpx:hr>150</gpxtpx:hr><gpxtpx:cad>176</gpxtpx:cad></gpxtpx:TrackPointExtension></extensions></trkpt>
    </trkseg>
  </trk>
</gpx>
"""

SAMPLE_TCX = b"""<?xml version="1.0" encoding="UTF-8"?>
<TrainingCenterDatabase xmlns="http://www.garmin.com/xmlschemas/TrainingCenterDatabase/v2">
  <Activities>
    <Activity Sport="Running">
      <Notes>Tempo Test</Notes>
      <Lap>
        <Track>
          <Trackpoint><Time>2026-12-02T07:00:00Z</Time><AltitudeMeters>100</AltitudeMeters><DistanceMeters>0</DistanceMeters><HeartRateBpm><Value>140</Value></HeartRateBpm><Cadence>85</Cadence></Trackpoint>
          <Trackpoint><Time>2026-12-02T07:04:00Z</Time><AltitudeMeters>104</AltitudeMeters><DistanceMeters>1000</DistanceMeters><HeartRateBpm><Value>156</Value></HeartRateBpm><Cadence>87</Cadence></Trackpoint>
          <Trackpoint><Time>2026-12-02T07:08:00Z</Time><AltitudeMeters>107</AltitudeMeters><DistanceMeters>2000</DistanceMeters><HeartRateBpm><Value>162</Value></HeartRateBpm><Cadence>88</Cadence></Trackpoint>
        </Track>
      </Lap>
    </Activity>
  </Activities>
</TrainingCenterDatabase>
"""


def test_parse_gpx_and_build_context():
    activity, streams = parse_gpx(SAMPLE_GPX)
    assert activity["name"] == "Morning Loop"
    assert activity["sport_type"] == "Run"
    assert 900 <= activity["distance"] <= 1100
    assert activity["average_heartrate"] == 144.3
    assert activity["total_elevation_gain"] == 6.0
    assert streams["time"]["data"] == [0, 180, 360]

    profile = AthleteProfile(max_hr=190, resting_hr=58)
    ctx = build_endurance_context(
        activity,
        streams,
        [],
        profile=profile,
        median_28d_distance_m=None,
        acute_7d_load=activity["distance"],
        chronic_28d_load=activity["distance"],
    )
    assert ctx.distance_m == activity["distance"]
    assert sum(z.seconds for z in ctx.zone_distribution) > 0


def test_parse_tcx():
    activity, streams = parse_tcx(SAMPLE_TCX)
    assert activity["name"] == "Tempo Test"
    assert activity["distance"] == 2000.0
    assert activity["moving_time"] == 480
    assert activity["average_heartrate"] == 152.7
    assert streams["heartrate"]["data"] == [140, 156, 162]


def test_parse_endurance_file_dispatch():
    act_gpx, _ = parse_endurance_file("run.gpx", SAMPLE_GPX)
    act_tcx, _ = parse_endurance_file("run.tcx", SAMPLE_TCX)
    assert act_gpx["sport_type"] == "Run"
    assert act_tcx["distance"] == 2000.0
