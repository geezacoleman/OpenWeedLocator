"""Field boundaries: reading an uploaded file, keeping them, and the flat
metres-east/metres-north maths the map shares.

GeoJSON, KML/KMZ or a zipped shapefile, in WGS84 longitude and latitude. Each
boundary is kept as {name, rings, area_m2} in its own JSON file. Outer rings
only: holes are ignored.

pyshp and defusedxml are optional. Without them the OWL runs as usual and only
that kind of file is refused.
"""

import hashlib
import io
import json
import logging
import math
import os
import re
import zipfile

try:
    # An uploaded KML is untrusted: without defusedxml it is refused, never
    # read with the standard parser, which expands entities
    import defusedxml.ElementTree as ET
    from defusedxml import DefusedXmlException
except ImportError:
    ET = None
    DefusedXmlException = ValueError

try:
    import shapefile
except ImportError:
    shapefile = None

logger = logging.getLogger(__name__)

M_PER_DEG_LAT = 111320.0
MAX_UNPACKED = 50 * 1024 * 1024     # a zip that unpacks to more than this is refused
NOT_WGS84 = 'Export it as WGS84 and try again'


class BoundaryError(ValueError):
    """Why a file cannot be used, in words for the person who chose it."""


def latlon_to_local(lat, lon, lat0, lon0):
    """Metres east (x) and north (y) of an origin. Takes numbers or arrays."""
    x = (lon - lon0) * M_PER_DEG_LAT * math.cos(math.radians(lat0))
    y = (lat - lat0) * M_PER_DEG_LAT
    return x, y


def local_to_latlon(x, y, lat0, lon0):
    """Inverse of latlon_to_local."""
    lon = lon0 + x / (M_PER_DEG_LAT * math.cos(math.radians(lat0)))
    lat = lat0 + y / M_PER_DEG_LAT
    return lat, lon


def point_in_rings(lat, lon, rings):
    """True when the point is inside any of the [lon, lat] rings."""
    for ring in rings:
        inside = False
        n = len(ring)
        if n < 3:
            continue
        j = n - 1
        for i in range(n):
            xi, yi = ring[i][0], ring[i][1]
            xj, yj = ring[j][0], ring[j][1]
            if (yi > lat) != (yj > lat):
                x_cross = (xj - xi) * (lat - yi) / (yj - yi) + xi
                if lon < x_cross:
                    inside = not inside
            j = i
        if inside:
            return True
    return False


def rings_area_m2(rings):
    """Area of the [lon, lat] rings together, in square metres."""
    total = 0.0
    for ring in rings:
        if len(ring) < 3:
            continue
        lat0 = ring[0][1]
        lon0 = ring[0][0]
        pts = [latlon_to_local(lat, lon, lat0, lon0) for lon, lat in
               ((p[0], p[1]) for p in ring)]
        area = 0.0
        n = len(pts)
        for i in range(n):
            x1, y1 = pts[i]
            x2, y2 = pts[(i + 1) % n]
            area += x1 * y2 - x2 * y1
        total += abs(area) / 2.0
    return total


def _ring_signed_area(ring):
    """Its sign says which way round the ring runs."""
    area = 0.0
    n = len(ring)
    for i in range(n):
        x1, y1 = ring[i][0], ring[i][1]
        x2, y2 = ring[(i + 1) % n][0], ring[(i + 1) % n][1]
        area += x1 * y2 - x2 * y1
    return area / 2.0


def _close_ring(ring):
    """Ensure the ring is explicitly closed (first point == last point)."""
    if ring and ring[0] != ring[-1]:
        ring = ring + [ring[0]]
    return ring


def _valid_lonlat(ring):
    """Reject rings whose coordinates cannot be geographic degrees."""
    for pt in ring:
        if abs(pt[0]) > 180 or abs(pt[1]) > 90:
            return False
    return True


def parse_geojson_boundaries(text, default_name):
    """Parse GeoJSON Feature/FeatureCollection/geometry into boundaries."""
    data = json.loads(text)
    if not isinstance(data, dict):
        raise BoundaryError('No field boundary in this file')

    features = []
    if data.get('type') == 'FeatureCollection':
        features = data.get('features', [])
    elif data.get('type') == 'Feature':
        features = [data]
    elif data.get('type') in ('Polygon', 'MultiPolygon'):
        features = [{'type': 'Feature', 'geometry': data, 'properties': {}}]
    else:
        raise BoundaryError('No field boundary in this file')

    boundaries = []
    for idx, feature in enumerate(features):
        geometry = feature.get('geometry') or {}
        geom_type = geometry.get('type')
        coords = geometry.get('coordinates', [])

        if geom_type == 'Polygon':
            polygons = [coords]
        elif geom_type == 'MultiPolygon':
            polygons = coords
        else:
            continue

        rings = []
        for polygon in polygons:
            if not polygon:
                continue
            ring = _close_ring([[float(p[0]), float(p[1])] for p in polygon[0]])
            if not _valid_lonlat(ring):
                raise BoundaryError(NOT_WGS84)
            rings.append(ring)

        if not rings:
            continue

        properties = feature.get('properties') or {}
        name = properties.get('name') or properties.get('Name') or default_name
        if len(features) > 1:
            name = f"{name}_{idx + 1}" if name == default_name else name
        boundaries.append({'name': str(name), 'rings': rings})

    if not boundaries:
        raise BoundaryError('No field boundary in this file')
    return boundaries


def parse_kml_boundaries(text, default_name):
    """Parse KML Placemark polygons into boundaries (outer rings only)."""
    if ET is None:
        raise BoundaryError('Update OWL to use KML files')
    try:
        root = ET.fromstring(text)
    except (ET.ParseError, DefusedXmlException):
        raise BoundaryError('This file cannot be opened')

    boundaries = []
    placemarks = list(root.iterfind('.//{*}Placemark'))
    containers = placemarks if placemarks else [root]

    for idx, placemark in enumerate(containers):
        name_el = placemark.find('{*}name')
        name = (name_el.text or '').strip() if name_el is not None else ''
        if not name:
            name = default_name if len(containers) == 1 else f"{default_name}_{idx + 1}"

        rings = []
        for polygon in placemark.iterfind('.//{*}Polygon'):
            outer = polygon.find('{*}outerBoundaryIs/{*}LinearRing/{*}coordinates')
            if outer is None or not outer.text:
                continue
            ring = []
            for token in outer.text.split():
                parts = token.split(',')
                if len(parts) >= 2:
                    ring.append([float(parts[0]), float(parts[1])])
            if len(ring) >= 3:
                ring = _close_ring(ring)
                if not _valid_lonlat(ring):
                    raise BoundaryError(NOT_WGS84)
                rings.append(ring)

        if rings:
            boundaries.append({'name': name, 'rings': rings})

    if not boundaries:
        raise BoundaryError('No field boundary in this file')
    return boundaries


def parse_shapefile_zip_boundaries(data, default_name):
    """Parse a zipped ESRI shapefile (WGS84 only) into boundaries."""
    if shapefile is None:
        raise BoundaryError('Update OWL to use shapefiles')

    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise BoundaryError('This file cannot be opened')

    _check_size(archive)
    members = {}
    for member in archive.namelist():
        ext = os.path.splitext(member)[1].lower()
        if ext in ('.shp', '.shx', '.dbf', '.prj') and ext not in members:
            members[ext] = member

    if '.shp' not in members:
        raise BoundaryError('No shapefile in this zip')

    if '.prj' in members:
        prj = archive.read(members['.prj']).decode('utf-8', errors='replace')
        if 'PROJCS' in prj.upper():
            raise BoundaryError(NOT_WGS84)

    kwargs = {'shp': io.BytesIO(archive.read(members['.shp']))}
    if '.shx' in members:
        kwargs['shx'] = io.BytesIO(archive.read(members['.shx']))
    if '.dbf' in members:
        kwargs['dbf'] = io.BytesIO(archive.read(members['.dbf']))

    reader = shapefile.Reader(**kwargs)
    if reader.shapeType not in (shapefile.POLYGON, shapefile.POLYGONZ, shapefile.POLYGONM):
        raise BoundaryError('No field boundary in this file')

    name_field_idx = None
    if '.dbf' in members:
        for i, field in enumerate(reader.fields[1:]):  # skip DeletionFlag
            if field[0].lower() == 'name':
                name_field_idx = i
                break

    boundaries = []
    for idx in range(len(reader)):
        shape = reader.shape(idx)
        points = shape.points
        parts = list(shape.parts) + [len(points)]
        rings = []
        outer_rings = []
        for p in range(len(parts) - 1):
            ring = [[float(pt[0]), float(pt[1])] for pt in points[parts[p]:parts[p + 1]]]
            if len(ring) < 3:
                continue
            ring = _close_ring(ring)
            if not _valid_lonlat(ring):
                raise BoundaryError(NOT_WGS84)
            rings.append(ring)
            # Shapefile spec: outer rings are clockwise (negative shoelace sign).
            if _ring_signed_area(ring) < 0:
                outer_rings.append(ring)

        keep = outer_rings if outer_rings else rings
        if not keep:
            continue

        name = None
        if name_field_idx is not None:
            try:
                name = str(reader.record(idx)[name_field_idx]).strip()
            except (IndexError, UnicodeDecodeError):
                name = None
        if not name:
            name = default_name if len(reader) == 1 else f"{default_name}_{idx + 1}"
        boundaries.append({'name': name, 'rings': keep})

    if not boundaries:
        raise BoundaryError('No field boundary in this file')
    return boundaries


def _check_size(archive):
    if sum(member.file_size for member in archive.infolist()) > MAX_UNPACKED:
        raise BoundaryError('This file is too large')


def parse_boundary_upload(filename, data):
    """[{name, rings}] from an uploaded file; the extension says how to read
    it. ValueError, with a text to show, when it cannot be used."""
    ext = os.path.splitext(filename)[1].lower()
    default_name = os.path.splitext(os.path.basename(filename))[0]

    if ext in ('.geojson', '.json'):
        return parse_geojson_boundaries(data.decode('utf-8'), default_name)
    if ext == '.kml':
        return parse_kml_boundaries(data.decode('utf-8'), default_name)
    if ext == '.kmz':
        try:
            archive = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile:
            raise BoundaryError('This file cannot be opened')
        _check_size(archive)
        for member in archive.namelist():
            if member.lower().endswith('.kml'):
                return parse_kml_boundaries(
                    archive.read(member).decode('utf-8'), default_name)
        raise BoundaryError('No field boundary in this file')
    if ext == '.zip':
        return parse_shapefile_zip_boundaries(data, default_name)

    raise BoundaryError('Use a GeoJSON, KML, KMZ or zipped shapefile')


def _file_name(name):
    """A file name of its own for each field name, in any script: what can be
    kept of the name, then a checksum of all of it."""
    cleaned = re.sub(r'[^A-Za-z0-9 _-]+', '', name).strip().replace(' ', '_')
    check = hashlib.sha256(name.encode('utf-8', 'surrogatepass')).hexdigest()[:12]
    return f"{cleaned[:60] or 'boundary'}-{check}.json"


class BoundaryStore:
    """The boundaries kept in one folder."""

    def __init__(self, boundary_dir):
        self.boundary_dir = boundary_dir
        os.makedirs(boundary_dir, exist_ok=True)

    def save_upload(self, filename, data):
        """Keep every boundary in the file; one of the same name is replaced.
        Returns the names."""
        try:
            boundaries = parse_boundary_upload(filename, data)
        except BoundaryError:
            raise
        except Exception as e:             # damaged in a way no parser foresaw
            logger.warning(f'Boundary file refused: {e}')
            raise BoundaryError('This file cannot be opened') from e
        saved = []
        kept = {f['name']: f['filename'] for f in self.list_boundaries()}
        for boundary in boundaries:
            record = {
                'name': boundary['name'],
                'rings': boundary['rings'],
                'area_m2': round(rings_area_m2(boundary['rings']), 1),
                'source_file': os.path.basename(filename),
            }
            # A field saved before 3.30.4 keeps its file
            path = os.path.join(self.boundary_dir, kept.get(record['name']) or _file_name(record['name']))
            with open(path + '.tmp', 'w', encoding='utf-8') as f:
                json.dump(record, f)
            os.replace(path + '.tmp', path)
            saved.append(record['name'])
            logger.info(f"Boundary saved: {record['name']} "
                        f"({record['area_m2'] / 10000:.1f} ha) -> {path}")
        return saved

    def list_boundaries(self):
        """Every stored boundary with its rings."""
        boundaries = []
        try:
            entries = sorted(os.listdir(self.boundary_dir))
        except OSError:
            return boundaries
        for entry in entries:
            if not entry.endswith('.json'):
                continue
            try:
                with open(os.path.join(self.boundary_dir, entry), encoding='utf-8') as f:
                    record = json.load(f)
                record['filename'] = entry
                boundaries.append(record)
            except (IOError, ValueError) as e:
                logger.warning(f"Skipping unreadable boundary file {entry}: {e}")
        return boundaries

    def delete(self, name):
        """True when there was one of that name."""
        found = [f['filename'] for f in self.list_boundaries() if f['name'] == name]
        for entry in found:
            os.remove(os.path.join(self.boundary_dir, entry))
        if found:
            logger.info(f"Boundary deleted: {name}")
            return True
        return False

    def find_containing(self, lat, lon):
        """First stored boundary containing the point, or None."""
        for boundary in self.list_boundaries():
            if point_in_rings(lat, lon, boundary['rings']):
                return boundary
        return None
