"""Tests for boundary ingestion and geometry helpers in utils/field_boundaries.py."""

import io
import json
import zipfile

import pytest

shapefile = pytest.importorskip('shapefile')
pytest.importorskip('defusedxml')

from utils.field_boundaries import (
    latlon_to_local,
    local_to_latlon,
    point_in_rings,
    rings_area_m2,
    parse_boundary_upload,
    parse_geojson_boundaries,
    parse_kml_boundaries,
    parse_shapefile_zip_boundaries,
    BoundaryStore,
)

# A ~200 m square field near (-31, 152), counter-clockwise, closed.
SQUARE_RING = [
    [152.0000, -31.0000],
    [152.0021, -31.0000],
    [152.0021, -31.0018],
    [152.0000, -31.0018],
    [152.0000, -31.0000],
]
INSIDE = (-31.0009, 152.0010)   # (lat, lon)
OUTSIDE = (-31.0030, 152.0050)


def square_geojson(name='North paddock'):
    return json.dumps({
        'type': 'FeatureCollection',
        'features': [{
            'type': 'Feature',
            'properties': {'name': name},
            'geometry': {'type': 'Polygon', 'coordinates': [SQUARE_RING]},
        }],
    })


def square_kml(name='North paddock'):
    coords = ' '.join(f'{lon},{lat},0' for lon, lat in SQUARE_RING)
    return f'''<?xml version="1.0" encoding="UTF-8"?>
<kml xmlns="http://www.opengis.net/kml/2.2">
  <Document>
    <Placemark>
      <name>{name}</name>
      <Polygon><outerBoundaryIs><LinearRing>
        <coordinates>{coords}</coordinates>
      </LinearRing></outerBoundaryIs></Polygon>
    </Placemark>
  </Document>
</kml>'''


def square_shapefile_zip(prj=None, name='North paddock'):
    shp, shx, dbf = io.BytesIO(), io.BytesIO(), io.BytesIO()
    writer = shapefile.Writer(shp=shp, shx=shx, dbf=dbf,
                              shapeType=shapefile.POLYGON)
    writer.field('name', 'C', 40)
    # pyshp expects outer rings clockwise; reverse the CCW test ring
    writer.poly([list(reversed(SQUARE_RING))])
    writer.record(name)
    writer.close()

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        archive.writestr('field.shp', shp.getvalue())
        archive.writestr('field.shx', shx.getvalue())
        archive.writestr('field.dbf', dbf.getvalue())
        if prj is not None:
            archive.writestr('field.prj', prj)
    return buffer.getvalue()


WGS84_PRJ = ('GEOGCS["GCS_WGS_1984",DATUM["D_WGS_1984",'
             'SPHEROID["WGS_1984",6378137.0,298.257223563]],'
             'PRIMEM["Greenwich",0.0],UNIT["Degree",0.0174532925199433]]')
UTM_PRJ = ('PROJCS["WGS_1984_UTM_Zone_56S",GEOGCS["GCS_WGS_1984",'
           'DATUM["D_WGS_1984",SPHEROID["WGS_1984",6378137.0,298.257223563]],'
           'PRIMEM["Greenwich",0.0],UNIT["Degree",0.0174532925199433]],'
           'PROJECTION["Transverse_Mercator"],UNIT["Meter",1.0]]')


class TestGeometry:
    def test_point_in_rings(self):
        assert point_in_rings(INSIDE[0], INSIDE[1], [SQUARE_RING]) is True
        assert point_in_rings(OUTSIDE[0], OUTSIDE[1], [SQUARE_RING]) is False

    def test_point_in_multi_ring(self):
        far_ring = [[c[0] + 1.0, c[1]] for c in SQUARE_RING]
        assert point_in_rings(INSIDE[0], INSIDE[1],
                              [far_ring, SQUARE_RING]) is True

    def test_degenerate_ring_ignored(self):
        assert point_in_rings(INSIDE[0], INSIDE[1],
                              [[[152.0, -31.0], [152.1, -31.0]]]) is False

    def test_shoelace_area(self):
        # ~200 m x ~200 m square: 0.0021 deg lon at -31 ~ 200.5 m,
        # 0.0018 deg lat ~ 200.4 m
        area = rings_area_m2([SQUARE_RING])
        assert area == pytest.approx(40000, rel=0.05)

    def test_multi_ring_area_sums(self):
        assert rings_area_m2([SQUARE_RING, SQUARE_RING]) == pytest.approx(
            2 * rings_area_m2([SQUARE_RING]), rel=1e-6)


class TestParsers:
    def test_geojson_kml_shapefile_agree(self):
        from_geojson = parse_geojson_boundaries(square_geojson(), 'x')
        from_kml = parse_kml_boundaries(square_kml(), 'x')
        from_shp = parse_shapefile_zip_boundaries(
            square_shapefile_zip(prj=WGS84_PRJ), 'x')

        for parsed in (from_geojson, from_kml, from_shp):
            assert len(parsed) == 1
            assert parsed[0]['name'] == 'North paddock'
            assert point_in_rings(INSIDE[0], INSIDE[1], parsed[0]['rings'])
            assert rings_area_m2(parsed[0]['rings']) == pytest.approx(
                40000, rel=0.05)

    def test_geojson_multipolygon(self):
        far_ring = [[c[0] + 1.0, c[1]] for c in SQUARE_RING]
        text = json.dumps({'type': 'MultiPolygon',
                           'coordinates': [[SQUARE_RING], [far_ring]]})
        parsed = parse_geojson_boundaries(text, 'multi')
        assert len(parsed[0]['rings']) == 2

    def test_geojson_holes_ignored(self):
        hole = [[152.0008, -31.0006], [152.0012, -31.0006],
                [152.0012, -31.0010], [152.0008, -31.0010],
                [152.0008, -31.0006]]
        text = json.dumps({'type': 'Polygon',
                           'coordinates': [SQUARE_RING, hole]})
        parsed = parse_geojson_boundaries(text, 'holed')
        assert len(parsed[0]['rings']) == 1

    def test_utm_shapefile_rejected(self):
        with pytest.raises(ValueError, match='WGS84'):
            parse_shapefile_zip_boundaries(
                square_shapefile_zip(prj=UTM_PRJ), 'x')

    def test_projected_coordinates_rejected_even_without_prj(self):
        utm_ring = [[500000.0, 6500000.0], [500200.0, 6500000.0],
                    [500200.0, 6500200.0], [500000.0, 6500200.0],
                    [500000.0, 6500000.0]]
        text = json.dumps({'type': 'Polygon', 'coordinates': [utm_ring]})
        with pytest.raises(ValueError, match='WGS84'):
            parse_geojson_boundaries(text, 'x')

    def test_upload_dispatch_by_extension(self):
        assert parse_boundary_upload('f.geojson',
                                     square_geojson().encode())[0]['rings']
        assert parse_boundary_upload('f.kml', square_kml().encode())[0]['rings']
        assert parse_boundary_upload(
            'f.zip', square_shapefile_zip(prj=WGS84_PRJ))[0]['rings']

        kmz = io.BytesIO()
        with zipfile.ZipFile(kmz, 'w') as archive:
            archive.writestr('doc.kml', square_kml())
        assert parse_boundary_upload('f.kmz', kmz.getvalue())[0]['rings']

        with pytest.raises(ValueError, match='zipped shapefile'):
            parse_boundary_upload('f.gpx', b'<gpx/>')

    def test_empty_inputs_raise(self):
        with pytest.raises(ValueError):
            parse_geojson_boundaries(json.dumps(
                {'type': 'FeatureCollection', 'features': []}), 'x')
        with pytest.raises(ValueError):
            parse_kml_boundaries('<kml xmlns="http://www.opengis.net/kml/2.2"/>',
                                 'x')

    def test_default_name_from_filename(self):
        text = json.dumps({'type': 'Polygon', 'coordinates': [SQUARE_RING]})
        parsed = parse_boundary_upload('Back_40.geojson', text.encode())
        assert parsed[0]['name'] == 'Back_40'


class TestBoundaryStore:
    def test_save_list_find_delete(self, tmp_path):
        store = BoundaryStore(str(tmp_path / 'boundaries'))
        saved = store.save_upload('north.geojson', square_geojson().encode())
        assert saved == ['North paddock']

        boundaries = store.list_boundaries()
        assert len(boundaries) == 1
        assert boundaries[0]['area_m2'] == pytest.approx(40000, rel=0.05)
        assert boundaries[0]['rings']

        found = store.find_containing(INSIDE[0], INSIDE[1])
        assert found['name'] == 'North paddock'
        assert store.find_containing(OUTSIDE[0], OUTSIDE[1]) is None

        assert store.delete('North paddock') is True
        assert store.list_boundaries() == []
        assert store.delete('North paddock') is False

    def test_unreadable_file_skipped(self, tmp_path):
        store = BoundaryStore(str(tmp_path / 'boundaries'))
        (tmp_path / 'boundaries' / 'broken.json').write_text('{nope')
        assert store.list_boundaries() == []

    def test_name_sanitised_for_filesystem(self, tmp_path):
        store = BoundaryStore(str(tmp_path / 'boundaries'))
        store.save_upload('f.geojson',
                          square_geojson(name='../weird/name').encode())
        files = [p.name for p in (tmp_path / 'boundaries').iterdir()]
        assert all('/' not in f and '..' not in f for f in files)

    def test_different_names_never_share_a_file(self, tmp_path):
        store = BoundaryStore(str(tmp_path / 'boundaries'))
        names = ['Поле один', 'Поле два', '北', '南', 'A/1', 'A1', 'a1', 'x' * 300]
        for name in names:
            store.save_upload('f.geojson', square_geojson(name=name).encode())
        assert sorted(f['name'] for f in store.list_boundaries()) == sorted(names)
        for name in names:
            assert store.delete(name)
            assert name not in [f['name'] for f in store.list_boundaries()]
        assert store.list_boundaries() == []

    def test_the_same_name_again_replaces_the_field(self, tmp_path):
        store = BoundaryStore(str(tmp_path / 'boundaries'))
        for _ in range(2):
            store.save_upload('f.geojson', square_geojson(name='Поле').encode())
        assert len(store.list_boundaries()) == 1

    def test_a_file_saved_by_an_older_version(self, tmp_path):
        """Its file name was the field's name without the other characters."""
        store = BoundaryStore(str(tmp_path / 'boundaries'))
        old = tmp_path / 'boundaries' / 'A1.json'
        record = {'name': 'A/1', 'rings': [SQUARE_RING], 'area_m2': 1.0, 'source_file': 'f.kml'}
        old.write_text(json.dumps(record))
        store.save_upload('f.geojson', square_geojson(name='A1').encode())
        assert sorted(f['name'] for f in store.list_boundaries()) == ['A/1', 'A1']
        store.save_upload('f.geojson', square_geojson(name='A/1').encode())
        assert len(store.list_boundaries()) == 2, 'the old file stayed beside the new one'
        assert store.delete('A/1') and [f['name'] for f in store.list_boundaries()] == ['A1']

    def test_a_zip_that_unpacks_to_too_much_is_refused(self, monkeypatch):
        monkeypatch.setattr('utils.field_boundaries.MAX_UNPACKED', 100)
        with pytest.raises(ValueError, match='too large'):
            parse_shapefile_zip_boundaries(square_shapefile_zip(prj=WGS84_PRJ), 'x')

    def test_kml_with_entities_is_refused(self):
        bomb = '<!DOCTYPE k [<!ENTITY a "aaaa">]><kml><name>&a;</name></kml>'
        with pytest.raises(ValueError, match='cannot be opened'):
            parse_kml_boundaries(bomb, 'x')

    @pytest.mark.parametrize('library,filename', [('ET', 'f.kml'), ('shapefile', 'f.zip')])
    def test_without_the_library_the_file_is_refused_in_words(self, monkeypatch, library, filename):
        monkeypatch.setattr(f'utils.field_boundaries.{library}', None)
        with pytest.raises(ValueError, match='Update OWL'):
            parse_boundary_upload(filename, b'<kml/>')
