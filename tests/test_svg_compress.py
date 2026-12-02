"""SVG compression: lossless markup densification and gradient flattening."""
import gzip
import re

import pytest
from mol_blender.svg_compress import compress_svg_data, compress_file, main


SAMPLE = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10">\n'
    '<defs>\n'
    '<linearGradient id="g0" gradientUnits="userSpaceOnUse" x1="100" y1="200" x2="110" y2="210">'
    '<stop offset="0" stop-color="#aabbcc"/><stop offset="1" stop-color="#ddeeff"/></linearGradient>\n'
    '<linearGradient id="g1" gradientUnits="userSpaceOnUse" x1="1" y1="2" x2="3" y2="4">'
    '<stop offset="0" stop-color="#ff98d2"/><stop offset="1" stop-color="#ff98d3"/></linearGradient>\n'
    '</defs>\n'
    '<polygon points="100,200 105,198 102,210" fill="url(#g0)" />\n'
    '<polygon points="300,100 305,98 302,110" fill="url(#g1)" />\n'
    '<polygon points="50,60 55,58 52,70" fill="#50a6d0" />\n'
    '</svg>\n'
)


def test_polygon_becomes_relative_path_with_identical_geometry():
    out = compress_svg_data(SAMPLE, tolerance=0)
    match = re.search(r'<path d="([^"]+)" fill="#50a6d0"/>', out)
    assert match, out
    data = match.group(1)
    assert data.startswith('M50,60')
    # Relative offsets reconstruct the original absolute positions.
    numbers = [float(n) for n in re.findall(r'-?\d+(?:\.\d+)?', data[1:])]
    x, y = numbers[0], numbers[1]
    points = [(x, y)]
    for dx, dy in zip(numbers[2::2], numbers[3::2]):
        x, y = x + dx, y + dy
        points.append((x, y))
    assert points == [(50.0, 60.0), (55.0, 58.0), (52.0, 70.0)]
    assert data.endswith('z')
    assert '<polygon' not in out


def test_lossless_tolerance_keeps_all_gradients():
    out = compress_svg_data(SAMPLE, tolerance=0)
    assert 'id="g0"' in out
    assert 'id="g1"' in out  # delta 1/255 is not exactly flat
    assert 'fill="url(#g0)"' in out


def test_tolerance_flattens_near_flat_gradient_to_midpoint():
    out = compress_svg_data(SAMPLE, tolerance=6)
    assert 'id="g1"' not in out  # flattened and dropped
    assert 'id="g0"' in out      # large delta survives
    # midpoint of #ff98d2/#ff98d3 channel-wise
    assert 'fill="#ff98d2"' in out or 'fill="#ff98d3"' in out
    assert 'fill="url(#g1)"' not in out


def test_unreferenced_gradient_is_swept():
    svg = SAMPLE.replace('<polygon points="300,100 305,98 302,110" fill="url(#g1)" />\n', '')
    out = compress_svg_data(svg, tolerance=0)
    assert 'id="g1"' not in out
    assert 'id="g0"' in out


def test_default_offset_attribute_is_omitted():
    out = compress_svg_data(SAMPLE, tolerance=0)
    assert 'offset="0"' not in out
    assert 'offset="1"' in out


def test_whitespace_between_elements_collapsed():
    out = compress_svg_data(SAMPLE, tolerance=0)
    assert '\n<' not in out


def test_unrecognised_content_passes_through():
    svg = '<svg><text x="1" y="2">label</text><rect width="3" height="4"/></svg>'
    out = compress_svg_data(svg, tolerance=0)
    assert '<text x="1" y="2">label</text>' in out
    assert '<rect width="3" height="4"/>' in out


def test_malformed_polygon_left_untouched():
    svg = '<svg><polygon points="1,2 3" fill="#ffffff"/></svg>'
    out = compress_svg_data(svg, tolerance=0)
    assert 'points="1,2 3"' in out


def test_compress_file_gzip_roundtrip(tmp_path):
    src = tmp_path / 'in.svg'
    src.write_text(SAMPLE)
    out = tmp_path / 'out.svgz'
    stats = compress_file(src, out, tolerance=0)
    assert stats['gzip'] and stats['bytes_out'] < stats['bytes_in']
    with gzip.open(out, 'rt') as handle:
        text = handle.read()
    assert '<path' in text and 'url(#g0)' in text


def test_compress_file_reads_gzip_input(tmp_path):
    src = tmp_path / 'in.svgz'
    src.write_bytes(gzip.compress(SAMPLE.encode()))
    out = tmp_path / 'out.svg'
    stats = compress_file(src, out, tolerance=6)
    assert not stats['gzip']
    assert '<path' in out.read_text()


def test_cli_main(tmp_path, capsys):
    src = tmp_path / 'in.svg'
    src.write_text(SAMPLE)
    out = tmp_path / 'out.svg'
    assert main([str(src), '-o', str(out)]) == 0
    assert out.is_file()
    assert 'bytes' in capsys.readouterr().out
