"""Vector (SVG) output: transport-level format selection and publication."""
import gzip
import json
from pathlib import Path

import pytest
from mol_blender import cli, local, developer
from mol_blender.config import save_config
from mol_blender.spec import resolve_options
from mol_blender.core import validate_style_document, load_and_validate_style_json
from mol_blender.presets import preset_path
from mol_blender.outputs import beside_png, destination, NAMES
from mol_blender.animation import required_names


def bundle():
    return {'cif_text': 'data_test\nloop_\n_atom_site.id\n_atom_site.Cartn_x\n_atom_site.Cartn_y\n_atom_site.Cartn_z\n1 0 0 0\n',
            'view': {'pymol_view': [1.,0.,0.,0.,1.,0.,0.,0.,1.,0.,0.,-30.,0.,0.,0.,10.,100.,0.]}}


@pytest.fixture
def local_runtime(tmp_path, monkeypatch):
    monkeypatch.setenv('MOL_BLENDER_HOME', str(tmp_path / 'config'))
    blender = tmp_path / 'blender'; blender.touch()
    ccd = tmp_path / 'components.bcif'; ccd.touch()
    deps = tmp_path / 'deps'; deps.mkdir()
    save_config({'blender': str(blender), 'ccd': str(ccd), 'runtime_paths': [str(deps)]})
    return tmp_path


def base_style():
    return load_and_validate_style_json(preset_path('pastel'))


def test_vector_option_selects_svg_transport():
    style = base_style()
    resolved = resolve_options({'style_doc': style, 'vector': True}, bundle())
    output = resolved['style_doc']['output']
    assert output['format'] == 'SVG'
    assert output['filename'] == 'render.svg'
    assert resolved['output_name'] == 'render.svg'
    validate_style_document(resolved['style_doc'])


def test_default_transport_stays_png():
    resolved = resolve_options({'style_doc': base_style()}, bundle())
    assert resolved['style_doc']['output']['format'] == 'PNG'
    assert resolved['output_name'] == 'render.png'


def test_vector_artifact_names():
    style = base_style()
    style['output']['format'] = 'SVG'
    assert required_names(style)[0] == 'render.svg'
    assert 'render.svg' in NAMES
    assert beside_png('render.svg')
    assert destination(Path('/tmp/out.svg'), 'render.svg') == Path('/tmp/out.svg')
    style['output']['format'] = 'PNG'
    assert required_names(style)[0] == 'render.png'


def test_local_vector_render_publishes_svg(local_runtime, monkeypatch):
    captured = {}
    def preview(**kwargs):
        captured['options'] = kwargs['options']
        kwargs['output'].mkdir()
        for name in ('render.svg', 'resolved-style.json', 'manifest.json'):
            (kwargs['output'] / name).write_bytes(b'<svg/>')
        return {'sha256': 'source', 'png_sha256': 'image'}
    monkeypatch.setattr(developer, 'preview', preview)
    out = local_runtime / 'result.svg'
    result = local.render_payload(bundle(), output=out,
                                  options={'style_doc': base_style(), 'vector': True})
    # Publication applies lossless markup compression; the artifact keeps original bytes.
    assert out.read_bytes() == b'<svg/>\n'
    assert result['outputs']['render.svg'] == str(out)


def test_local_vector_render_publishes_svgz_compressed(local_runtime, monkeypatch):
    payload = b'<svg>compressed vector content</svg>'
    def preview(**kwargs):
        kwargs['output'].mkdir()
        for name in ('render.svg', 'resolved-style.json', 'manifest.json'):
            (kwargs['output'] / name).write_bytes(payload)
        return {'sha256': 'source', 'png_sha256': 'image'}
    monkeypatch.setattr(developer, 'preview', preview)
    out = local_runtime / 'result.svgz'
    local.render_payload(bundle(), output=out,
                         options={'style_doc': base_style(), 'vector': True})
    with gzip.open(out, 'rb') as handle:
        assert handle.read() == payload + b'\n'  # lossless compression normalises trailing newline


def test_png_render_still_publishes_png(local_runtime, monkeypatch):
    def preview(**kwargs):
        kwargs['output'].mkdir()
        for name in ('render.png', 'resolved-style.json', 'manifest.json'):
            (kwargs['output'] / name).write_bytes(b'png-bytes')
        return {'sha256': 'source', 'png_sha256': 'image'}
    monkeypatch.setattr(developer, 'preview', preview)
    out = local_runtime / 'result.png'
    local.render_payload(bundle(), output=out, options={'style_doc': base_style()})
    assert out.read_bytes() == b'png-bytes'


def test_vector_option_must_be_boolean():
    with pytest.raises(ValueError, match='vector must be a boolean'):
        resolve_options({'style_doc': base_style(), 'vector': 'sometimes'}, bundle())
