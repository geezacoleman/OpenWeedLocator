"""Detection runs written straight to disk, for the map tests."""

import json
from datetime import datetime, timedelta, timezone

LAT0, LON0 = -33.0, 151.0
M_LAT = 1 / 111320.0
M_LON = M_LAT / 0.8386705679454239       # cos(33 degrees)
START = datetime(2026, 12, 22, 1, 0, tzinfo=timezone.utc)


def at(x, y):
    """The position x metres east and y metres north of the gate."""
    return {'lat': round(LAT0 + y * M_LAT, 8), 'lon': round(LON0 + x * M_LON, 8)}


def stamp(seconds, start=START):
    return (start + timedelta(seconds=seconds)).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def write_run(runs, owl='owl-1', east=0.0, north=0.0, metres=100, speed=2.0, weeds=(), rocks=(), sampled=False,
              no_position=0, outputs=(), detecting=True, ended=True, day='2026-12-22', number=0, **info):
    """A straight run due north from (east, north). weeds, rocks: (metres
    along, x across the picture -0.5..0.5). outputs: (output, from, to) in
    metres along."""
    path = runs / f"{day.replace('-', '')}_s{100000 + number}_{owl}_abcd1234"
    path.mkdir(parents=True)
    seconds = metres / speed
    start = START + timedelta(seconds=number)
    track = [dict(t=stamp(s, start), **at(east, north + s * speed), **({} if detecting else {'det': 0}))
             for s in range(int(seconds) + 1)]
    points, counts = [], []
    for name, found in (('ryegrass', weeds), ('rock', rocks)):
        for along, x in found:
            t = stamp(along / speed, start)
            here = dict(at(east, north + along), hd=0.0)
            points.append(dict(t=t, **here, cls=name, conf=0.8, x=x, w=0.1, h=0.1))
            counts.append(dict(t=t, **here, n={name: 1}, **({'s': {name: 1}} if sampled else {})))
    if no_position:
        counts.append({'t': stamp(1, start), 'n': {'ryegrass': no_position}})
    lines = [{'t': stamp(a / speed, start), 'out': out, 's': (b - a) / speed, **at(east, north + a),
              'lat2': at(east, north + b)['lat'], 'lon2': at(east, north + b)['lon']} for out, a, b in outputs]
    for name, rows in (('track', track), ('points', points), ('counts', counts), ('outputs', lines)):
        (path / f'{name}.jsonl').write_bytes(''.join(json.dumps(r) + '\n' for r in rows).encode())
    data = {'format': 1, 'id': path.name, 'owl': owl, 'day': day, 'started': stamp(0, start), 'clock': 'gps',
            'view_m': 1.0, 'gps': 'dashboard', 'outputs': 4, **info}
    if ended:
        data['ended'] = stamp(seconds, start)
    (path / 'run.json').write_text(json.dumps(data))
    return path
