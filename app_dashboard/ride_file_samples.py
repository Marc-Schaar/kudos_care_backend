"""
Testdateien für den Import: GPX, TCX und ein minimales, gültiges FIT.

FIT ist binär und `fitdecode` kann nur lesen, also schreibt `make_fit()` die Datei
selbst — Header, Definitions- und Datennachrichten, CRC nach FIT-Protokoll. So prüft
der Test den echten Decoder statt eines Mocks.
"""

import struct
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone

FIT_EPOCH = datetime(1989, 12, 31, tzinfo=dt_timezone.utc)

#: Eine kurze Runde in Bonn, ca. 1,1 km nach Norden und zurück.
BONN_TRACK = [
    (50.7300, 7.1000),
    (50.7350, 7.1000),
    (50.7400, 7.1000),
    (50.7300, 7.1001),
]


def _iso(t: datetime) -> str:
    return t.astimezone(dt_timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_gpx(
    start: datetime,
    points=BONN_TRACK,
    step_s=300,
    name="Feierabend",
    times=True,
    sport="",
):
    pts = []
    for i, (lat, lon) in enumerate(points):
        t = (
            f"<time>{_iso(start + timedelta(seconds=i * step_s))}</time>"
            if times
            else ""
        )
        pts.append(f'<trkpt lat="{lat}" lon="{lon}"><ele>60</ele>{t}</trkpt>')
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<gpx version="1.1" creator="test" xmlns="http://www.topografix.com/GPX/1/1">'
        f"<trk><name>{name}</name>{f'<type>{sport}</type>' if sport else ''}<trkseg>{''.join(pts)}</trkseg></trk></gpx>"
    ).encode()


def make_tcx(
    start: datetime,
    points=BONN_TRACK,
    step_s=300,
    lap_distance=2500.0,
    sport="Biking",
):
    tps = []
    for i, (lat, lon) in enumerate(points):
        tps.append(
            "<Trackpoint>"
            f"<Time>{_iso(start + timedelta(seconds=i * step_s))}</Time>"
            f"<Position><LatitudeDegrees>{lat}</LatitudeDegrees>"
            f"<LongitudeDegrees>{lon}</LongitudeDegrees></Position>"
            f"<DistanceMeters>{i * 500.0}</DistanceMeters>"
            "</Trackpoint>"
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<TrainingCenterDatabase xmlns="http://www.garmin.com/xmlschemas/'
        f'TrainingCenterDatabase/v2"><Activities><Activity Sport="{sport}">'
        f"<Id>{_iso(start)}</Id>"
        f'<Lap StartTime="{_iso(start)}"><TotalTimeSeconds>900</TotalTimeSeconds>'
        f"<DistanceMeters>{lap_distance}</DistanceMeters>"
        f"<Track>{''.join(tps)}</Track></Lap>"
        "</Activity></Activities></TrainingCenterDatabase>"
    ).encode()


# ── FIT ─────────────────────────────────────────────────────────────────────

_CRC_TABLE = [
    0x0000, 0xCC01, 0xD801, 0x1400, 0xF001, 0x3C00, 0x2800, 0xE401,
    0xA001, 0x6C00, 0x7800, 0xB401, 0x5000, 0x9C01, 0x8801, 0x4400,
]  # fmt: skip


def _crc(data: bytes, crc: int = 0) -> int:
    for byte in data:
        tmp = _CRC_TABLE[crc & 0xF]
        crc = ((crc >> 4) & 0x0FFF) ^ tmp ^ _CRC_TABLE[byte & 0xF]
        tmp = _CRC_TABLE[crc & 0xF]
        crc = ((crc >> 4) & 0x0FFF) ^ tmp ^ _CRC_TABLE[(byte >> 4) & 0xF]
    return crc


def _fit_ts(t: datetime) -> int:
    return int((t - FIT_EPOCH).total_seconds())


def _semi(deg: float) -> int:
    return int(round(deg * 2**31 / 180))


def _definition(local: int, global_num: int, fields) -> bytes:
    out = struct.pack("<BBBHB", 0x40 | local, 0, 0, global_num, len(fields))
    for num, size, base in fields:
        out += struct.pack("<BBB", num, size, base)
    return out


def make_fit(
    start: datetime,
    points=BONN_TRACK,
    step_s=300,
    total_distance=2600.0,
    sport: int | None = None,
    sub_sport: int = 0,
    file_type: int = 4,
    session=True,
):
    """`sport` nach FIT-Profil: 1 Laufen, 2 Radfahren, 21 E-Bike. `file_type` 4 = Aktivität."""
    UINT32, SINT32, ENUM = 0x86, 0x85, 0x00
    body = b""
    # file_id: type = activity (4)
    body += _definition(0, 0, [(0, 1, ENUM)])
    body += struct.pack("<BB", 0, file_type)
    # record: timestamp, position_lat, position_long, distance (m * 100)
    body += _definition(
        1, 20, [(253, 4, UINT32), (0, 4, SINT32), (1, 4, SINT32), (5, 4, UINT32)]
    )
    for i, (lat, lon) in enumerate(points):
        t = start + timedelta(seconds=i * step_s)
        body += struct.pack(
            "<BIiiI", 1, _fit_ts(t), _semi(lat), _semi(lon), int(i * 500 * 100)
        )
    # session: timestamp, start_time, total_elapsed_time (ms), total_distance (m * 100)
    elapsed = (len(points) - 1) * step_s
    fields = [(253, 4, UINT32), (2, 4, UINT32), (7, 4, UINT32), (9, 4, UINT32)]
    values = struct.pack(
        "<IIII",
        _fit_ts(start + timedelta(seconds=elapsed)),
        _fit_ts(start),
        elapsed * 1000,
        int(total_distance * 100),
    )
    if sport is not None:
        fields += [(5, 1, ENUM), (6, 1, ENUM)]
        values += struct.pack("<BB", sport, sub_sport)
    if session:
        body += _definition(2, 18, fields) + b"\x02" + values

    header = struct.pack("<BBHI4s", 14, 0x20, 2132, len(body), b".FIT")
    header += struct.pack("<H", _crc(header))
    data = header + body
    return data + struct.pack("<H", _crc(data))
