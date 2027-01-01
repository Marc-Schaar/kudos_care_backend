"""
Die Form einer Strecke für die Fahrtenliste: so wenige Punkte, dass tausend Fahrten in eine
Antwort passen (vorher rund 5 kB je Fahrt, jetzt ein Zehntel).
"""

from django.contrib.gis.geos import LineString

#: Die Liste zeichnet die Strecke 48 px groß. Feiner als ein Pixel sieht niemand.
STEPS = 64
DIGITS = 4


def outline(track: LineString | None) -> str | None:
    """WKT wie aus PostGIS (`SRID=4326;LINESTRING (lng lat, ...)`)."""
    if track is None or len(track) < 2:
        return None
    west, south, east, north = track.extent
    span = max(east - west, north - south)
    line = track.simplify(span / STEPS) if span else track
    # Eine Runde um den Block hätte mit vier Stellen nur noch Ecken.
    digits = DIGITS if span > 0.05 else DIGITS + 2
    pairs = ", ".join(
        f"{round(point[0], digits)} {round(point[1], digits)}" for point in line.coords
    )
    return f"SRID=4326;LINESTRING ({pairs})"
