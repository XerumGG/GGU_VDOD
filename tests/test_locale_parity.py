"""Tests verifying 100% locale key/placeholder parity and valid i18n keys in src/."""

import ast
import json
from pathlib import Path
import re
import sys
import unittest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from ggu_vdod.core.version import DEVELOPMENT_BUILD_LABEL
from ggu_vdod.services.i18n import LOCALES_DIR, SUPPORTED_LANGUAGES

PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z0-9_]+)\}")


def _flatten_locale(mapping: dict, prefix: str = "") -> dict[str, str]:
    flat: dict[str, str] = {}
    for key, value in mapping.items():
        dotted = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            flat.update(_flatten_locale(value, dotted))
        else:
            flat[dotted] = value
    return flat


class LocaleParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.en_path = LOCALES_DIR / "en.json"
        cls.en_data = json.loads(cls.en_path.read_text(encoding="utf-8"))
        cls.en_flat = _flatten_locale(cls.en_data)
        cls.locale_files = sorted(LOCALES_DIR.glob("*.json"))

    def test_supported_languages_match_locale_files(self):
        expected_codes = sorted(code for code in SUPPORTED_LANGUAGES if code != "Auto")
        actual_codes = sorted(path.stem for path in self.locale_files)
        self.assertEqual(actual_codes, expected_codes)

    def test_en_dev_build_matches_version(self):
        self.assertEqual(self.en_data["app"]["dev_build"], DEVELOPMENT_BUILD_LABEL)

    def test_all_locales_match_en_keys_and_placeholders(self):
        for locale_path in self.locale_files:
            with self.subTest(locale=locale_path.name):
                data = json.loads(locale_path.read_text(encoding="utf-8"))
                self.assertIsInstance(data, dict)
                flat = _flatten_locale(data)

                missing = sorted(set(self.en_flat) - set(flat))
                extra = sorted(set(flat) - set(self.en_flat))
                self.assertEqual(missing, [], f"{locale_path.name} missing keys: {missing}")
                self.assertEqual(extra, [], f"{locale_path.name} extra keys: {extra}")

                for key, en_val in self.en_flat.items():
                    loc_val = flat[key]
                    self.assertIsInstance(loc_val, str, f"{locale_path.name}:{key} must be a string")
                    self.assertTrue(loc_val.strip(), f"{locale_path.name}:{key} must not be empty")
                    en_ph = set(PLACEHOLDER_RE.findall(en_val))
                    loc_ph = set(PLACEHOLDER_RE.findall(loc_val))
                    self.assertEqual(
                        loc_ph,
                        en_ph,
                        f"{locale_path.name}:{key} placeholder mismatch: got {loc_ph}, expected {en_ph}",
                    )
                    if loc_ph:
                        formatted = loc_val.format(**{name: "1" for name in loc_ph})
                        self.assertIsInstance(formatted, str)

    def test_all_source_t_calls_exist_in_en_locale(self):
        missing_calls: list[tuple[str, int, str]] = []
        for py_path in sorted((SOURCE_ROOT / "ggu_vdod").rglob("*.py")):
            tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id == "t"
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                ):
                    key = node.args[0].value
                    if key not in self.en_flat:
                        missing_calls.append((str(py_path.relative_to(PROJECT_ROOT)), node.lineno, key))

        self.assertEqual(missing_calls, [], f"t() calls missing from en.json: {missing_calls}")


if __name__ == "__main__":
    unittest.main()
