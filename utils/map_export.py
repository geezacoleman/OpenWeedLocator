"""A map (utils/detection_map.py) as a file: shapefile, GeoJSON, KMZ, CSV or a
one-page PDF.

Run as a program of its own at low priority, so that a large map never holds
up detection or the dashboard: `python -m utils.map_export`, with what to
make as JSON on its input.

pyshp and fpdf2 are optional: without them the other formats still work.
"""

import csv
import io
import json
import math
import os
import re
import sys
import unicodedata
import zipfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from xml.sax.saxutils import escape

try:
    import shapefile
except ImportError:
    shapefile = None

try:
    from fpdf import FPDF
    from PIL import Image, ImageDraw
except ImportError:
    FPDF = None

from utils.detection_map import (ACCURACY, CELL_M, CLASS_COLOURS, DENSITY_COLOURS, DENSITY_STEPS, SEEN_COLOUR,
                                 MapStore, mark_weeds, title)
from utils.field_boundaries import latlon_to_local, local_to_latlon

FORMATS = {'shp': '.zip', 'geojson': '.geojson', 'pdf': '.pdf', 'kmz': '.kmz', 'csv': '.csv'}
LAYERS = ('cells', 'points', 'patches', 'track')
MAX_CELLS = 50_000           # a larger map gets larger squares
WGS84 = ('GEOGCS["GCS_WGS_1984",DATUM["D_WGS_1984",SPHEROID["WGS_1984",6378137.0,298.257223563]],'
         'PRIMEM["Greenwich",0.0],UNIT["Degree",0.0174532925199433]]')
OUTPUTS_NOTE = '"Outputs on" is a share of the area driven, not the amount applied.'
NEEDS = 'Update OWL to make this file'


def file_name(record, fmt):
    """A plain name for the file: what the map is called and its day."""
    text = unicodedata.normalize('NFKD', title(record)).encode('ascii', 'ignore').decode()
    text = re.sub(r'[^A-Za-z0-9]+', '-', text).strip('-') or 'map'
    return f"{text}_{record['day']}{FORMATS[fmt]}"


def available():
    """The formats that can be made here."""
    return [fmt for fmt in FORMATS
            if not (fmt == 'shp' and shapefile is None) and not (fmt == 'pdf' and FPDF is None)]


class Layers:
    """What goes into the file, in longitude and latitude."""

    def __init__(self, merged, classes=None):
        self.merged = merged
        self.classes = [n for n in merged.classes if classes is None or n in classes]
        self.size = CELL_M
        while len(merged.cells(self.classes, self.size)[0]) > MAX_CELLS:
            self.size *= 2

    def _lonlat(self, x, y):
        lat, lon = local_to_latlon(x, y, *self.merged.origin)
        return [round(float(lon), 7), round(float(lat), 7)]

    def cells(self):
        """(ring, {what it holds}) for each square looked at."""
        ix, iy, looked, found = self.merged.cells(self.classes, self.size)
        density = self.merged.density(looked, found, self.size)
        each = {}
        for name in self.classes:
            cx, cy, _, n = self.merged.cells([name], self.size)
            each[name] = {(x, y): v for x, y, v in zip(cx.tolist(), cy.tolist(), n.tolist()) if v}
        s = self.size
        for x, y, m2, n, per_m2 in zip(ix.tolist(), iy.tolist(), looked.tolist(), found.tolist(), density.tolist()):
            corners = [(x, y), (x + 1, y), (x + 1, y + 1), (x, y + 1), (x, y)]
            yield [self._lonlat(a * s, b * s) for a, b in corners], {
                'density': round(per_m2, 3), 'count': round(n, 2), 'seen_m2': round(m2, 2),
                'classes': {name: round(each[name].get((x, y), 0.0), 2) for name in self.classes}}

    def points(self):
        points, names = self.merged.points(self.classes)
        for x, y, cls, conf, t, width in points.tolist():
            yield self._lonlat(x, y), {
                'class': names[int(cls)], 'confidence': None if math.isnan(conf) else round(conf, 2),
                'time': None if math.isnan(t) else datetime.fromtimestamp(t, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
                'width_m': None if math.isnan(width) else round(width, 2)}

    def patches(self):
        for number, patch in enumerate(self.merged.patches(self.classes, self.size), 1):
            rings = [[self._lonlat(x, y) for x, y in ring] for ring in patch['rings']]
            yield rings, {'patch': number, 'count': round(patch['count'], 1), 'area_m2': patch['area_m2'],
                          'density': round(patch['density'], 3)}

    def track(self):
        for owl, line in self.merged.tracks():
            yield [self._lonlat(x, y) for x, y in line.tolist()], {'owl': owl}


def total(classes, weeds=True):
    """All that was counted, on the map or not: the weeds, or the rest."""
    return sum(c['count'] + c['no_position'] for c in classes if c.get('weed', True) is weeds)


def about(record, summary):
    """The facts of a map, for the head of a file. What is not known is left out."""
    facts = {'name': title(record), 'field': record.get('field'), 'date': record['day'],
             'started': summary['started_at'], 'ended': summary['ended_at'], 'area_ha': summary['area_ha'],
             'area_driven_ha': summary['area_driven_ha'], 'outputs_on_ha': summary['outputs_on_ha'], 'owls': [o['id'] for o in summary['owls']],
             'product_entered_by_operator': record.get('product'),
             'rate_entered_by_operator': record.get('rate'),
             'weed_count': total(summary['classes']), 'other_objects': total(summary['classes'], False) or None,
             'no_position': sum(c['no_position'] for c in summary['classes']) or None,
             'accuracy': ACCURACY, 'made_by': _made_by()}
    return {key: value for key, value in facts.items() if value not in (None, '', [])}


def _made_by():
    try:
        from version import VERSION
        return f'OpenWeedLocator {VERSION}'
    except ImportError:
        return 'OpenWeedLocator'


def _anticlockwise(ring):
    return sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(ring, ring[1:])) > 0


def _polygons(rings):
    """Rings of one patch as GeoJSON polygons: each hole with the outer ring
    round it."""
    outers = [[ring] for ring in rings if _anticlockwise(ring)]
    for hole in (ring for ring in rings if not _anticlockwise(ring)):
        x, y = min(hole)
        around = [o for o in outers if min(o[0])[0] <= x and any(
            (a[1] > y) != (b[1] > y) for a, b in zip(o[0], o[0][1:]))]
        (min(around, key=lambda o: x - min(o[0])[0]) if around else outers[0]).append(hole)
    return outers


# ---------------------------------------------------------------------------
# The formats
# ---------------------------------------------------------------------------

def write_geojson(path, layers, wanted, record, summary, boundary):
    features, placed = [], Counter()

    def add(layer, kind, coordinates, properties):
        features.append({'type': 'Feature', 'geometry': {'type': kind, 'coordinates': coordinates},
                         'properties': dict(layer=layer, **properties)})

    if 'cells' in wanted:
        for ring, facts in layers.cells():
            classes = facts.pop('classes')
            add('density', 'Polygon', [ring], dict(facts, **{f'count_{n}': v for n, v in classes.items()}))
    if 'patches' in wanted:
        for rings, facts in layers.patches():
            add('patches', 'MultiPolygon', _polygons(rings), facts)
    if 'points' in wanted:
        for place, facts in layers.points():
            add('detections', 'Point', place, facts)
            placed[facts['class']] += 1
    if 'track' in wanted:
        for line, facts in layers.track():
            add('track', 'LineString', line, facts)
    if boundary:
        add('field', 'MultiPolygon', [[ring] for ring in boundary], {'name': record.get('field')})
    # For a program that keeps a copy: which map this is, and how complete
    copy = {'format': 1, 'uid': record['uid'], 'id': record['id'], 'version': summary['version'],
            'cell_m': layers.size, 'distance_km': summary['distance_km'], 'time_s': summary['time_s'],
            'classes': [dict(c, **({'points': 'all' if placed[c['name']] >= c['count'] else 'partial'}
                                   if 'points' in wanted else {}))
                        for c in summary['classes'] if c['name'] in layers.classes],
            'owls': [{'id': o['id'], 'complete': o['complete']} for o in summary['owls']]}
    with open(path, 'w', encoding='utf-8') as f:
        json.dump({'type': 'FeatureCollection', 'properties': dict(about(record, summary), owl_map=copy),
                   'features': features}, f, ensure_ascii=False)


def _dbf_names(names, taken):
    """Column names a shapefile can hold: 10 plain characters, none twice."""
    columns = {}
    for name in names:
        plain = unicodedata.normalize('NFKD', name).encode('ascii', 'ignore').decode()
        plain = re.sub(r'[^A-Za-z0-9]+', '_', plain).strip('_').upper() or 'CLASS'
        column, n = plain[:10], 1
        while column in taken or column in columns.values():
            n += 1
            column = f'{plain[:10 - len(str(n))]}{n}'
        columns[name] = column
    return columns


def write_shapefile(path, layers, wanted, record, summary, boundary):
    """One zip with a shapefile per layer, WGS84."""
    if shapefile is None:
        raise ValueError(NEEDS)
    notes = [f'{key}: {", ".join(value) if isinstance(value, list) else value}'
             for key, value in about(record, summary).items()]
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as archive:

        def layer(name, kind, fields, rows):
            files = {ext: io.BytesIO() for ext in ('shp', 'shx', 'dbf')}
            count = 0
            with shapefile.Writer(shapeType=kind, encoding='utf-8', **files) as writer:
                for field in fields:
                    writer.field(*field)
                for shape, values in rows:
                    {shapefile.POINT: lambda: writer.point(*shape), shapefile.POLYLINE: lambda: writer.line([shape]),
                     shapefile.POLYGON: lambda: writer.poly(shape)}[kind]()
                    writer.record(*values)
                    count += 1
            if not count:
                return
            for ext, data in files.items():
                archive.writestr(f'{name}.{ext}', data.getvalue())
            archive.writestr(f'{name}.prj', WGS84)
            archive.writestr(f'{name}.cpg', 'UTF-8')

        number = ('N', 14, 3)
        if 'cells' in wanted:
            columns = _dbf_names(layers.classes, {'DENSITY', 'COUNT', 'SEEN_M2'})
            notes += ['', 'DENSITY: detections per m², COUNT: detections, SEEN_M2: m² covered']
            notes += [f'{column}: {name}' for name, column in columns.items()]
            layer('density', shapefile.POLYGON,
                  [('DENSITY', *number), ('COUNT', *number), ('SEEN_M2', *number)]
                  + [(column, *number) for column in columns.values()],
                  # Outer rings run clockwise in a shapefile
                  (([ring[::-1]], [facts['density'], facts['count'], facts['seen_m2'], *facts['classes'].values()])
                   for ring, facts in layers.cells()))
        if 'patches' in wanted:
            layer('patches', shapefile.POLYGON,
                  [('PATCH', 'N', 9, 0), ('COUNT', *number), ('AREA_M2', *number), ('DENSITY', *number)],
                  (([ring[::-1] for ring in rings], list(facts.values())[:1] + [
                      facts['count'], facts['area_m2'], facts['density']]) for rings, facts in layers.patches()))
        if 'points' in wanted:
            layer('detections', shapefile.POINT,
                  [('CLASS', 'C', 60), ('CONFIDENCE', 'N', 5, 2), ('TIME_UTC', 'C', 20), ('WIDTH_M', 'N', 6, 2)],
                  ((place, [facts['class'], facts['confidence'], facts['time'] or '', facts['width_m']])
                   for place, facts in layers.points()))
        if 'track' in wanted:
            layer('track', shapefile.POLYLINE, [('OWL', 'C', 60)],
                  ((line, [facts['owl']]) for line, facts in layers.track()))
        if boundary:
            layer('field', shapefile.POLYGON, [('NAME', 'C', 80)],
                  [([ring if not _anticlockwise(ring) else ring[::-1] for ring in boundary], [record.get('field')])])
        archive.writestr('about.txt', '\n'.join(notes) + '\n')


def _kml_colour(colour, opacity='b0'):
    return f'{opacity}{colour[5:7]}{colour[3:5]}{colour[1:3]}'


def write_kmz(path, layers, wanted, record, summary, boundary):
    parts = ['<?xml version="1.0" encoding="UTF-8"?><kml xmlns="http://www.opengis.net/kml/2.2"><Document>',
             f'<name>{escape(title(record))} {record["day"]}</name>',
             f'<description>{escape(chr(10).join(f"{k}: {v}" for k, v in about(record, summary).items()))}'
             '</description>']
    for n, colour in enumerate((SEEN_COLOUR,) + DENSITY_COLOURS):
        parts.append(f'<Style id="d{n}"><PolyStyle><color>{_kml_colour(colour)}</color><outline>0</outline>'
                     '</PolyStyle></Style>')
    for n, colour in enumerate(CLASS_COLOURS):
        parts.append(f'<Style id="c{n}"><IconStyle><color>{_kml_colour(colour, "ff")}</color><scale>0.5</scale>'
                     '<Icon><href>http://maps.google.com/mapfiles/kml/shapes/dot.png</href></Icon></IconStyle>'
                     '<LabelStyle><scale>0</scale></LabelStyle></Style>')
    parts.append('<Style id="line"><LineStyle><color>ffffffff</color><width>2</width></LineStyle>'
                 '<PolyStyle><fill>0</fill></PolyStyle></Style>')

    def ring_text(ring, kind='outer'):
        return (f'<{kind}BoundaryIs><LinearRing><coordinates>{" ".join(f"{a},{b}" for a, b in ring)}'
                f'</coordinates></LinearRing></{kind}BoundaryIs>')

    def folder(name, marks):
        parts.append(f'<Folder><name>{name}</name>')
        parts.extend(marks)
        parts.append('</Folder>')

    if 'cells' in wanted:
        folder('Density', (
            f'<Placemark><styleUrl>#d{density_class(facts["density"])}</styleUrl><description>'
            f'{facts["count"]:g} detections, {facts["density"]:g} per m²</description>'
            f'<Polygon>{ring_text(ring)}</Polygon></Placemark>' for ring, facts in layers.cells()))
    if 'patches' in wanted:
        folder('Patches', (
            f'<Placemark><name>Patch {facts["patch"]}</name><styleUrl>#line</styleUrl>'
            f'<description>{facts["count"]:g} detections, {facts["area_m2"]:g} m²</description><MultiGeometry>'
            + ''.join(f'<Polygon>{ring_text(polygon[0])}{"".join(ring_text(h, "inner") for h in polygon[1:])}</Polygon>'
                      for polygon in _polygons(rings))
            + '</MultiGeometry></Placemark>' for rings, facts in layers.patches()))
    if 'points' in wanted:
        folder('Detections', (
            f'<Placemark><name>{escape(facts["class"])}</name>'
            f'<styleUrl>#c{layers.classes.index(facts["class"]) % len(CLASS_COLOURS)}</styleUrl>'
            f'<Point><coordinates>{place[0]},{place[1]}</coordinates></Point></Placemark>'
            for place, facts in layers.points()))
    if 'track' in wanted:
        folder('Track', (
            f'<Placemark><name>{escape(facts["owl"])}</name><styleUrl>#line</styleUrl><LineString><coordinates>'
            f'{" ".join(f"{a},{b}" for a, b in line)}</coordinates></LineString></Placemark>'
            for line, facts in layers.track()))
    if boundary:
        folder('Field', (f'<Placemark><styleUrl>#line</styleUrl><Polygon>{ring_text(ring)}</Polygon></Placemark>'
                         for ring in boundary))
    parts.append('</Document></kml>')
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('doc.kml', ''.join(parts))


def write_csv(path, layers, wanted, record, summary, boundary):
    """Each detection, for a spreadsheet."""
    with open(path, 'w', newline='', encoding='utf-8-sig') as f:
        writer = csv.writer(f)
        writer.writerow(['latitude', 'longitude', 'class', 'confidence', 'time_utc', 'width_m'])
        for (lon, lat), facts in layers.points():
            name = facts['class']
            if name[:1] in '=+-@\t\r':
                name = "'" + name          # text, not a formula
            writer.writerow([lat, lon, name, facts['confidence'], facts['time'], facts['width_m']])


def density_class(per_m2):
    """0 for none, then the number of the colour."""
    return 0 if per_m2 <= 0 else 1 + sum(per_m2 >= step for step in DENSITY_STEPS)


# ---------------------------------------------------------------------------
# The PDF
# ---------------------------------------------------------------------------

def _rgb(colour):
    return tuple(int(colour[i:i + 2], 16) for i in (1, 3, 5))


def draw_map(layers, boundary, few, longest=1500):
    """The density squares, the outline and the classes in `few` one by one,
    as a picture with north up. Returns (picture, metres across)."""
    merged = layers.merged
    ix, iy, looked, found = merged.cells(layers.classes, layers.size)
    density = merged.density(looked, found, layers.size)
    outline = [[latlon_to_local(lat, lon, *merged.origin) for lon, lat in ring] for ring in boundary or ()]
    xs = [v * layers.size for v in (ix.min(), ix.max() + 1)] if len(ix) else [0, 10]
    ys = [v * layers.size for v in (iy.min(), iy.max() + 1)] if len(iy) else [0, 10]
    xs += [x for ring in outline for x, _ in ring]
    ys += [y for ring in outline for _, y in ring]
    margin = 0.03 * max(max(xs) - min(xs), max(ys) - min(ys), 20)
    west, north = min(xs) - margin, max(ys) + margin
    across, down = max(xs) + margin - west, north - (min(ys) - margin)
    scale = longest / max(across, down)
    picture = Image.new('RGB', (max(1, round(across * scale)), max(1, round(down * scale))), 'white')
    draw = ImageDraw.Draw(picture)

    def at(x, y):
        return (x - west) * scale, (north - y) * scale

    colours = [_rgb(SEEN_COLOUR)] + [_rgb(c) for c in DENSITY_COLOURS]
    s = layers.size
    for x, y, per_m2 in zip(ix.tolist(), iy.tolist(), density.tolist()):
        left, top = at(x * s, (y + 1) * s)
        right, bottom = at((x + 1) * s, y * s)
        draw.rectangle([left, top, max(right, left + 1), max(bottom, top + 1)], fill=colours[density_class(per_m2)])
    for ring in outline:
        draw.line([at(x, y) for x, y in ring], fill=(60, 70, 85), width=4)
    if few:
        points, names = merged.points(few)
        for x, y, cls in points[:, :3].tolist():
            px, py = at(x, y)
            draw.ellipse([px - 9, py - 9, px + 9, py + 9], outline='white', width=2,
                         fill=_rgb(CLASS_COLOURS[layers.classes.index(names[int(cls)]) % len(CLASS_COLOURS)]))
    return picture, across


def _unicode_font():
    """A font for names in any alphabet, where the unit has one."""
    places = [Path('/usr/share/fonts/truetype/dejavu')]
    try:
        import matplotlib
        places.append(Path(matplotlib.get_data_path()) / 'fonts' / 'ttf')
    except ImportError:
        pass
    for place in places:
        if (place / 'DejaVuSans.ttf').exists() and (place / 'DejaVuSans-Bold.ttf').exists():
            return place / 'DejaVuSans.ttf', place / 'DejaVuSans-Bold.ttf'
    return None


def _duration(seconds):
    hours, minutes = divmod(round(seconds / 60), 60)
    return f'{hours} h {minutes:02d} min' if hours else f'{minutes} min'


def write_pdf(path, layers, wanted, record, summary, boundary):
    """One A4 page to print or send."""
    if FPDF is None:
        raise ValueError(NEEDS)
    pdf = FPDF(format='A4')
    pdf.set_margins(16, 16)
    pdf.set_auto_page_break(True, 14)
    pdf.set_title(f"{title(record)} {record['day']}")
    pdf.add_page()
    words = json.dumps([title(record), record.get('product'), record.get('rate'), layers.classes,
                        [o['id'] for o in summary['owls']]], ensure_ascii=False)
    family, files = 'helvetica', None
    try:
        words.encode('latin-1')
    except UnicodeEncodeError:
        files = _unicode_font()
    if files:
        family = 'owl'
        pdf.add_font(family, '', files[0])
        pdf.add_font(family, 'B', files[1])
    dark, grey, line = (31, 41, 55), (95, 106, 121), (220, 225, 232)

    def text(value, size=10, bold=False, colour=dark, width=0, height=None, align='L', after='next'):
        value = str(value)
        if not files:
            value = value.encode('latin-1', 'replace').decode('latin-1')
        pdf.set_font(family, 'B' if bold else '', size)
        pdf.set_text_color(*colour)
        # A name too long for its place is cut, never run into the next one
        room = (width or pdf.epw + pdf.l_margin - pdf.get_x()) - 2
        while len(value) > 1 and pdf.get_string_width(value) > room:
            value = value[:-1]
        pdf.cell(width, height or size * 0.5, value, align=align,
                 **(dict(new_x='LMARGIN', new_y='NEXT') if after == 'next' else dict(new_x='RIGHT', new_y='TOP')))

    day = datetime.strptime(record['day'], '%Y-%m-%d')
    text(title(record), 20, True, width=130, height=10, after='right')
    text('OpenWeedLocator', 10, colour=grey, height=10, align='R')
    text(f'Detection map, {day.day} {day:%B %Y}', 11, colour=grey, height=6)
    pdf.ln(4)

    area, driven = summary['area_ha'], summary['area_driven_ha']
    boom = (record.get('layout') or {}).get('width')
    owls = [o['id'] for o in summary['owls']]
    stats = [(label, f'{ha:.2f} ha' if ha is not None else 'View not set')
             for label, ha in (('Area mapped', area), ('Area driven', driven))]
    stats += [
             ('Outputs on', f"{100 * summary['outputs_on_ha'] / driven:.0f}%" if driven else '--'),
             ('Time driving', _duration(summary['time_s'])),
             ('OWLs', str(len(owls)) + (f', {boom:g} m boom' if boom and len(owls) > 1 else ''))]
    top, wide = pdf.get_y(), pdf.epw / len(stats)
    pdf.set_draw_color(*line)
    for n, (label, value) in enumerate(stats):
        x = pdf.l_margin + n * wide
        pdf.rect(x, top, wide - 3, 15)
        pdf.set_xy(x + 2, top + 2)
        text(label, 8, colour=grey, width=wide - 6, after='right')
        pdf.set_xy(x + 2, top + 7)
        text(value, 11, True, width=wide - 6, height=6, after='right')
    pdf.set_xy(pdf.l_margin, top + 20)

    few = [c['name'] for c in summary['classes'] if c['name'] in layers.classes and 0 < c['count'] <= 300] \
        if len(layers.classes) > 1 else []
    picture, across = draw_map(layers, boundary, few)
    room_w, room_h = pdf.epw, 118.0
    scale = min(room_w / picture.width, room_h / picture.height)
    w, h = picture.width * scale, picture.height * scale
    left, top = pdf.l_margin + (room_w - w) / 2, pdf.get_y()
    pdf.image(picture, x=left, y=top, w=w, h=h)
    pdf.rect(pdf.l_margin, top, room_w, h)
    _scale_bar(pdf, pdf.l_margin + 4, top + h - 4, w / across, text)
    pdf.set_xy(pdf.l_margin, top + h + 3)

    labels = ['None found'] + [f'Up to {DENSITY_STEPS[0]:g}'] + [
        f'{a:g} to {b:g}' for a, b in zip(DENSITY_STEPS, DENSITY_STEPS[1:])] + [f'Over {DENSITY_STEPS[-1]:g} per m²']
    for colour, label in zip((SEEN_COLOUR,) + DENSITY_COLOURS, labels):
        _swatch(pdf, colour)
        text(label, 8, colour=grey, width=28, after='right')
    pdf.ln(6)
    if few:
        for name in few[:6]:
            _swatch(pdf, CLASS_COLOURS[layers.classes.index(name) % len(CLASS_COLOURS)], dot=True)
            text(name, 8, colour=grey, width=26, after='right')
        pdf.ln(6)
    pdf.ln(1)

    widths = [pdf.epw * part for part in (0.5, 0.25, 0.25)]
    for value, width, align in zip(('Class', 'Count', 'Per hectare'), widths, 'LRR'):
        text(value, 9, True, grey, width, 6, align, 'right')
    pdf.ln(6)
    counts = [c for c in summary['classes'] if c['name'] in layers.classes]

    def row(name, group, bold=False):
        pdf.line(pdf.l_margin, pdf.get_y(), pdf.l_margin + pdf.epw, pdf.get_y())
        rate = f"{sum(c['count'] for c in group) / area:,.0f}" if area else '--'
        number = f"{sum(c['count'] + c['no_position'] for c in group):,}"
        for value, width, align in zip((name, number, rate), widths, 'LRR'):
            text(value, 10, bold, width=width, height=6, align=align, after='right')
        pdf.ln(6)

    weeds = [c for c in counts if c.get('weed', True)]
    others = [c for c in counts if not c.get('weed', True)]
    for group, most, name in ((weeds, 9, 'Weed count'), (others, 3, 'Other objects')):
        for one in group[:most]:
            row(one['name'], [one])
        if len(group) > most:
            text(f'and {len(group) - most} more', 9, colour=grey)
        if len(group) > 1 or (weeds and others and group is weeds):
            row(name, group, bold=True)
    lost = sum(c['no_position'] for c in counts)
    if lost:
        text(f'{lost:,} not on the map: no GPS position', 9, colour=grey, height=6)
    pdf.ln(3)

    for label, value in (('Product, entered by operator', record.get('product')),
                         ('Rate, entered by operator', record.get('rate'))):
        if value:
            text(label, 8, colour=grey, width=60, height=5, after='right')
            text(value, 10, height=5)
    pdf.ln(2)
    pdf.set_font(family, '', 8)
    pdf.set_text_color(*grey)
    pdf.multi_cell(0, 4, f'{ACCURACY}. {OUTPUTS_NOTE}', new_x='LMARGIN', new_y='NEXT')
    text(_made_by(), 8, colour=grey, height=5)
    pdf.output(str(path))


def _swatch(pdf, colour, dot=False):
    pdf.set_fill_color(*_rgb(colour))
    x, y = pdf.get_x(), pdf.get_y()
    (pdf.ellipse if dot else pdf.rect)(x, y + 0.4, 3.2, 3.2, style='F')
    pdf.set_x(x + 4.5)


def _scale_bar(pdf, x, y, mm_per_m, text):
    metres = next(m for m in (1000, 500, 200, 100, 50, 20, 10, 5, 2, 1) if m * mm_per_m <= 40 or m == 1)
    length = metres * mm_per_m
    pdf.set_fill_color(255, 255, 255)
    pdf.rect(x - 1.5, y - 5.5, length + 3, 7, style='F')
    pdf.set_line_width(0.6)
    pdf.set_draw_color(60, 70, 85)
    pdf.line(x, y, x + length, y)
    pdf.set_line_width(0.2)
    pdf.set_draw_color(220, 225, 232)
    pdf.set_xy(x, y - 5)
    text(f'{metres} m', 8, width=max(length, 12), height=4, after='right')


WRITERS = {'shp': write_shapefile, 'geojson': write_geojson, 'pdf': write_pdf, 'kmz': write_kmz, 'csv': write_csv}


def export(store, map_id, fmt, path, layers=('cells', 'points'), classes=None, not_weeds=(), version=None):
    """Write one map to path."""
    merged = store.merged(map_id)
    record = merged.record
    summary = dict(mark_weeds(merged.summary(), not_weeds), version=version or store.version(record))
    WRITERS[fmt](path, Layers(merged, classes), layers, record, summary, store.boundary(record.get('field')))


def main():
    if hasattr(os, 'nice'):
        os.nice(15)
    job = json.load(sys.stdin)
    path = Path(job['path'])
    part = path.with_name(path.name + '.part')
    try:
        export(MapStore(Path(job['folder'])), job['map'], job['format'], part, job['layers'], job['classes'],
               job.get('not_weeds', ()), job.get('version'))
        os.replace(part, path)
    finally:
        part.unlink(missing_ok=True)


if __name__ == '__main__':
    main()
