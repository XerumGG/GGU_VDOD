"""Ensure release automation cannot accidentally embed a server credential."""

import ast
import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "prepare_release_config.py"
SPEC = importlib.util.spec_from_file_location("prepare_release_config", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def write_manifest(root, **overrides):
    values = {
        "supabase_url": "https://example.supabase.co",
        "supabase_publishable_key": "sb_publishable_test_public_value",
    }
    values.update(overrides)
    (root / "release").mkdir()
    (root / "src" / "ggu_vdod" / "config").mkdir(parents=True)
    (root / "release" / "public-client-config.json").write_text(json.dumps(values))


def test_release_defaults_are_valid_python_and_contain_only_client_fields(tmp_path):
    write_manifest(tmp_path)
    target = MODULE.prepare(tmp_path)
    tree = ast.parse(target.read_text())
    values = {node.targets[0].id: ast.literal_eval(node.value) for node in tree.body}
    assert values == {
        "DEFAULT_SUPABASE_URL": "https://example.supabase.co",
        "DEFAULT_SUPABASE_ANON_KEY": "sb_publishable_test_public_value",
    }


@pytest.mark.parametrize("overrides", [
    {"supabase_publishable_key": "sb_secret_do_not_bundle"},
    {"supabase_publishable_key": "service_role"},
    {"supabase_url": "http://example.supabase.co"},
    {"supabase_url": "https://user:password@example.supabase.co"},
    {"supabase_url": "https://example.supabase.co?token=private"},
    {"service_role_key": "must-not-be-in-manifest"},
])
def test_unsafe_release_configuration_is_rejected(tmp_path, overrides):
    write_manifest(tmp_path, **overrides)
    with pytest.raises(ValueError):
        MODULE.prepare(tmp_path)
    assert not (tmp_path / "src" / "ggu_vdod" / "config" / "_build_supabase.py").exists()
