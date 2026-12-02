"""SVG size reduction for vector scene exports.

Post-processor that shrinks SVG markup without changing what it renders,
plus an optional near-lossless gradient flattening pass.  Designed for the
machine-written polygon/gradient output of ``vector_export`` but safe for
general SVG: anything the transforms do not recognise is passed through
byte-identical.

Transforms, in order:

1. near-flat linear gradients (stop colours within ``tolerance`` per
   channel, in 0-255 units) are replaced by their midpoint flat fill and
   their definitions dropped -- ``tolerance=0`` flattens only exactly
   uniform gradients, so the default pipeline use stays lossless for
   geometry and colour placement;
2. ``<polygon>`` elements become relative-coordinate ``<path>`` data,
   which is markedly denser for the small triangles of a mesh projection
   (exact for the integer coordinates the exporter emits);
3. default-only ``offset="0"`` stop attributes are omitted and whitespace
   between elements is collapsed;
4. output may additionally be gzip-compressed (``.svgz``).

Usable as a library (``compress_file``/``compress_svg_data``) or as a
script:  ``python -m mol_blender.svg_compress in.svg -o out.svgz``.
"""
from __future__ import annotations

import gzip
import re
import sys
from pathlib import Path

_GRADIENT_RE = re.compile(
    r'<linearGradient\s+([^>]*?)\s*>(.*?)</linearGradient>', re.S)
_ATTR_RE = re.compile(r'([\w:.-]+)\s*=\s*"([^"]*)"')
_STOP_RE = re.compile(r'<stop\s+[^>]*?/?>')
_POLYGON_RE = re.compile(r'<polygon\s+([^>]*?)\s*/>')
_NUMBER_RE = re.compile(r'-?\d+(?:\.\d+)?')
_WHITESPACE_RE = re.compile(r'>\s+<')


def _fmt(value: float) -> str:
    if value == int(value):
        return str(int(value))
    return ('%.2f' % value).rstrip('0').rstrip('.')


def _hex_midpoint(color_a: str, color_b: str) -> str:
    a = [int(color_a[i:i + 2], 16) for i in (1, 3, 5)]
    b = [int(color_b[i:i + 2], 16) for i in (1, 3, 5)]
    return '#{:02x}{:02x}{:02x}'.format(*[(x + y) // 2 for x, y in zip(a, b)])


def _channel_delta(color_a: str, color_b: str) -> int:
    return max(abs(int(color_a[i:i + 2], 16) - int(color_b[i:i + 2], 16))
               for i in (1, 3, 5))


def _parse_gradients(text: str) -> dict:
    """id -> {'x1','y1','x2','y2','stops':[(offset,color)...], 'span':match}"""
    gradients = {}
    for match in _GRADIENT_RE.finditer(text):
        attrs = dict(_ATTR_RE.findall(match.group(1)))
        gid = attrs.get('id')
        if not gid:
            continue
        stops = []
        for stop in _STOP_RE.finditer(match.group(2)):
            sattrs = dict(_ATTR_RE.findall(stop.group(0)))
            color = sattrs.get('stop-color', '').lower()
            if re.fullmatch(r'#[0-9a-f]{6}', color):
                stops.append((float(sattrs.get('offset', '0')), color))
        gradients[gid] = {
            'x1': attrs.get('x1'), 'y1': attrs.get('y1'),
            'x2': attrs.get('x2'), 'y2': attrs.get('y2'),
            'stops': stops, 'span': (match.start(), match.end()),
        }
    return gradients


def _flattenable(gradients: dict, tolerance: float) -> dict:
    """id -> flat hex colour for gradients whose stops all lie within tolerance."""
    flat = {}
    for gid, grad in gradients.items():
        stops = grad['stops']
        if len(stops) < 2:
            continue
        first, last = stops[0][1], stops[-1][1]
        if len(stops) == 2 and _channel_delta(first, last) <= tolerance:
            flat[gid] = _hex_midpoint(first, last)
    return flat


def _relative_path_data(points: str) -> str | None:
    """Densify polygon points as relative-coordinate path data.

    Returns None when the point list is malformed, so the caller can leave
    the original element untouched.
    """
    numbers = [float(n) for n in _NUMBER_RE.findall(points)]
    if len(numbers) < 6 or len(numbers) % 2:
        return None
    coords = list(zip(numbers[0::2], numbers[1::2]))
    parts = ['M' + _fmt(coords[0][0]) + ',' + _fmt(coords[0][1])]
    px, py = coords[0]
    for x, y in coords[1:]:
        dx, dy = x - px, y - py
        # A leading sign already separates the two numbers inside a command.
        sx, sy = _fmt(dx), _fmt(dy)
        sep = '' if sy.startswith('-') else ','
        parts.append('l' + sx + sep + sy)
        px, py = x, y
    parts.append('z')
    return ''.join(parts)


def compress_svg_data(text: str, *, tolerance: float = 6.0,
                      relative_paths: bool = True) -> str:
    """Shrink SVG markup.  ``tolerance`` is per-channel in 0-255 units; 0 is
    lossless apart from representation (path data, whitespace)."""
    gradients = _parse_gradients(text)
    flat = _flattenable(gradients, tolerance)

    def rewrite_polygon(match: re.Match) -> str:
        attrs = match.group(1)
        pairs = _ATTR_RE.findall(attrs)
        points = next((v for k, v in pairs if k == 'points'), None)
        if points is None:
            return match.group(0)
        out = []
        for key, value in pairs:
            if key == 'points':
                continue
            if key in ('fill', 'stroke') and value.startswith('url(#'):
                gid = value[5:-1]
                if gid in flat:
                    value = flat[gid]
            out.append((key, value))
        if relative_paths:
            data = _relative_path_data(points)
        else:
            data = None
        if data is None:
            point_attr = 'points="' + points.strip() + '"'
            return ('<polygon ' + point_attr + ''.join(
                f' {k}="{v}"' for k, v in out) + '/>')
        return '<path d="' + data + '"' + ''.join(
            f' {k}="{v}"' for k, v in out) + '/>'

    text = _POLYGON_RE.sub(rewrite_polygon, text)

    if flat:
        def drop_gradient(match: re.Match) -> str:
            attrs = dict(_ATTR_RE.findall(match.group(1)))
            return '' if attrs.get('id') in flat else match.group(0)
        text = _GRADIENT_RE.sub(drop_gradient, text)

    # Reference count sweep: a gradient nothing references is dead weight.
    referenced = set(re.findall(r'url\(#([^)]+)\)', text))
    def sweep(match: re.Match) -> str:
        attrs = dict(_ATTR_RE.findall(match.group(1)))
        if attrs.get('id') and attrs['id'] not in referenced:
            return ''
        # offset="0" is the spec default; omitting it changes nothing.
        body = match.group(2)
        body = body.replace(' offset="0"', '')
        head = match.group(1)
        return '<linearGradient ' + head.strip() + '>' + body + '</linearGradient>'
    text = _GRADIENT_RE.sub(sweep, text)

    # Machine-written vector exports hold no text content; whitespace between
    # elements is insignificant there.  Collapse conservatively: only pure
    # whitespace runs directly between two tags.
    text = _WHITESPACE_RE.sub('><', text)
    return text.strip() + '\n'


def _read_maybe_gzip(path: Path) -> str:
    raw = path.read_bytes()
    if raw[:2] == b'\x1f\x8b':
        raw = gzip.decompress(raw)
    return raw.decode('utf-8')


def compress_file(source, destination=None, *, tolerance: float = 6.0,
                  gzip_output: bool | None = None, relative_paths: bool = True) -> dict:
    """Compress one SVG file; returns size statistics.

    ``gzip_output`` defaults to the destination suffix: ``.svgz`` means
    gzip.  Reads gzip-compressed input transparently.
    """
    src = Path(source)
    dst = Path(destination) if destination is not None else src
    if gzip_output is None:
        gzip_output = dst.suffix.lower() == '.svgz'
    text = _read_maybe_gzip(src)
    before = len(text.encode('utf-8'))
    out = compress_svg_data(text, tolerance=tolerance, relative_paths=relative_paths)
    data = out.encode('utf-8')
    if gzip_output:
        data = gzip.compress(data, compresslevel=9)
    dst.write_bytes(data)
    return {'source': str(src), 'output': str(dst), 'bytes_in': before,
            'bytes_out': len(data), 'gzip': gzip_output,
            'ratio': round(before / max(1, len(data)), 2)}


def main(argv=None) -> int:
    import argparse
    parser = argparse.ArgumentParser(
        prog='python -m mol_blender.svg_compress',
        description='Shrink vector-export SVG markup (optionally gzip).')
    parser.add_argument('input', help='input .svg or .svgz')
    parser.add_argument('-o', '--output', required=True,
                        help='output path; .svgz suffix selects gzip')
    parser.add_argument('--tolerance', type=float, default=6.0,
                        help='per-channel gradient flattening tolerance '
                             '(0-255, 0 = lossless; default 6)')
    parser.add_argument('--no-relative-paths', action='store_true',
                        help='keep polygon elements instead of dense path data')
    args = parser.parse_args(argv)
    stats = compress_file(args.input, args.output, tolerance=args.tolerance,
                          relative_paths=not args.no_relative_paths)
    print('{source} -> {output}: {bytes_in:,} -> {bytes_out:,} bytes '
          '({ratio}x)'.format(**stats))
    return 0


if __name__ == '__main__':
    sys.exit(main())
