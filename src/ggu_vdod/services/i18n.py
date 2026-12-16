"""Internationalization (i18n) and localization service for GGU_VDOD."""

import json
import locale
import logging
import os
from pathlib import Path
import sys

logger = logging.getLogger(__name__)

SUPPORTED_LANGUAGES = {
    "Auto": "Auto-Detect System",
    "en": "English",
    "es": "Español",
    "fr": "Français",
    "de": "Deutsch",
    "hi": "हिन्दी (Hindi)",
    "bn": "বাংলা (Bengali)",
    "zh": "中文 (Chinese)",
    "ja": "日本語 (Japanese)",
    "ru": "Русский (Russian)",
    "pt": "Português",
    "ar": "العربية (Arabic)",
}

RTL_LANGUAGES = {"ar", "he", "fa", "ur"}

LOCALES_DIR = Path(__file__).parent.parent / "locales"

_QT_SIGNAL_BRIDGE_CLS = None


class _SignalFallback:
    """Pure-Python signal fallback when PySide6 is unavailable."""

    def __init__(self):
        self._callbacks = []

    def connect(self, callback):
        if callback not in self._callbacks:
            self._callbacks.append(callback)

    def disconnect(self, callback=None):
        if callback is None:
            self._callbacks.clear()
        elif callback in self._callbacks:
            self._callbacks.remove(callback)

    def emit(self, *args):
        for callback in list(self._callbacks):
            try:
                callback(*args)
            except TypeError:
                callback()


def _create_qt_signal_bridge():
    """Lazily instantiate a QObject hosting the Qt ``language_changed`` signal."""
    global _QT_SIGNAL_BRIDGE_CLS
    if _QT_SIGNAL_BRIDGE_CLS is None:
        from PySide6.QtCore import QObject, Signal

        class _I18nSignalBridge(QObject):
            language_changed = Signal(str)

        _QT_SIGNAL_BRIDGE_CLS = _I18nSignalBridge
    return _QT_SIGNAL_BRIDGE_CLS()


class I18nService:
    """Centralized translation manager with lazy Qt signal emission and RTL support."""

    _instance = None

    def __new__(cls, *args, **kwargs):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(self, parent=None):
        if hasattr(self, "_initialized") and self._initialized:
            return
        self._initialized = True
        self._active_code = "en"
        self._translations = {}
        self._qt_bridge = None
        self._fallback_signal = None
        self._load_saved_language()

    @property
    def language_changed(self):
        """Return the Qt ``Signal(str)`` when PySide6 is available, else a fallback signal."""
        if self._qt_bridge is not None:
            return self._qt_bridge.language_changed
        try:
            self._qt_bridge = _create_qt_signal_bridge()
            return self._qt_bridge.language_changed
        except ImportError:
            if self._fallback_signal is None:
                self._fallback_signal = _SignalFallback()
            return self._fallback_signal

    def _emit_language_changed(self, target_code: str):
        if self._qt_bridge is not None:
            self._qt_bridge.language_changed.emit(target_code)
        if self._fallback_signal is not None:
            self._fallback_signal.emit(target_code)

    def _load_saved_language(self):
        from ..config.manager import settings_manager
        saved_lang = settings_manager.get("language", "en")
        self.set_language(saved_lang, save_pref=False)

    def detect_system_language(self) -> str:
        """Detect system language code without forcing a PySide6 import."""
        qt_core = sys.modules.get("PySide6.QtCore")
        if qt_core is not None and hasattr(qt_core, "QLocale"):
            try:
                sys_locale = qt_core.QLocale.system().name()  # e.g., 'en_US', 'ar_SA'
                lang_code = sys_locale.split("_")[0].lower()
                if lang_code in SUPPORTED_LANGUAGES and lang_code != "Auto":
                    return lang_code
            except Exception:
                pass

        if os.name == "nt":
            try:
                import ctypes

                lcid = ctypes.windll.kernel32.GetUserDefaultUILanguage()
                sys_locale = locale.windows_locale.get(lcid, "")
                lang_code = sys_locale.split("_")[0].lower()
                if lang_code in SUPPORTED_LANGUAGES and lang_code != "Auto":
                    return lang_code
            except Exception:
                pass

        for env_var in ("LC_ALL", "LC_MESSAGES", "LANG"):
            val = os.environ.get(env_var, "")
            if val:
                lang_code = val.split(".")[0].split("_")[0].split("-")[0].lower()
                if lang_code in SUPPORTED_LANGUAGES and lang_code != "Auto":
                    return lang_code

        try:
            loc = locale.getlocale()[0] or ""
            lang_code = loc.split("_")[0].split("-")[0].lower()
            if lang_code in SUPPORTED_LANGUAGES and lang_code != "Auto":
                return lang_code
        except Exception:
            pass
        return "en"

    def get_active_language(self) -> str:
        return self._active_code

    def apply_layout_direction(self, app=None):
        """Apply RTL or LTR layout direction to ``app`` or the active QApplication."""
        if app is None:
            qt_widgets = sys.modules.get("PySide6.QtWidgets")
            if qt_widgets is None:
                return None
            app = qt_widgets.QApplication.instance()
        if app is None:
            return None

        try:
            from PySide6.QtCore import Qt
        except ImportError:
            return None

        direction = (
            Qt.LayoutDirection.RightToLeft
            if self._active_code in RTL_LANGUAGES
            else Qt.LayoutDirection.LeftToRight
        )
        app.setLayoutDirection(direction)
        return direction

    def set_language(self, lang_code: str, save_pref: bool = True):
        """Set active language code, load JSON catalog, update RTL layout, and emit signal."""
        if lang_code == "Auto":
            target_code = self.detect_system_language()
        else:
            target_code = lang_code if lang_code in SUPPORTED_LANGUAGES else "en"

        self._active_code = target_code
        self._load_translations(target_code)

        if save_pref:
            should_save = True
            try:
                from ..core.cache_policy import get_cache_policy
                should_save = bool(get_cache_policy().should_persist_history())
            except Exception:
                should_save = True
            if should_save:
                from ..config.manager import settings_manager
                settings_manager.set("language", lang_code)
                settings_manager.save()

        self.apply_layout_direction()
        self._emit_language_changed(target_code)

    def _load_translations(self, lang_code: str):
        self._translations = {}
        # First load master English as baseline
        en_path = LOCALES_DIR / "en.json"
        if en_path.exists():
            try:
                with open(en_path, "r", encoding="utf-8") as f:
                    self._translations = json.load(f)
            except (OSError, json.JSONDecodeError) as exc:
                logger.warning("Failed to load English locale %s: %s", en_path, exc)

        if lang_code == "en":
            return

        lang_path = LOCALES_DIR / f"{lang_code}.json"
        if lang_path.exists():
            try:
                with open(lang_path, "r", encoding="utf-8") as f:
                    target_dict = json.load(f)
                    self._merge_dicts(self._translations, target_dict)
            except (OSError, json.JSONDecodeError) as exc:
                logger.warning("Failed to load locale %s: %s", lang_path, exc)

    def _merge_dicts(self, base: dict, override: dict):
        for k, v in override.items():
            if isinstance(v, dict) and k in base and isinstance(base[k], dict):
                self._merge_dicts(base[k], v)
            else:
                base[k] = v

    def translate(self, key_path: str, default: str = None, **kwargs) -> str:
        """Look up nested dot-separated key (e.g. 'home.download') and format placeholders."""
        parts = key_path.split(".")
        current = self._translations
        for part in parts:
            if isinstance(current, dict) and part in current:
                current = current[part]
            else:
                current = None
                break

        if current is None or not isinstance(current, str):
            res = default if default is not None else key_path
        else:
            res = current

        if kwargs:
            try:
                res = res.format(**kwargs)
            except (KeyError, ValueError, IndexError) as exc:
                logger.warning(
                    "Failed to format i18n key '%s' for language '%s': %s",
                    key_path,
                    self._active_code,
                    exc,
                )

        return res


# Global singleton instance & convenient shorthand translate function
i18n = I18nService()


def apply_layout_direction(app=None):
    """Apply the active language's layout direction to the Qt application."""
    return i18n.apply_layout_direction(app=app)


def t(key_path: str, default: str = None, **kwargs) -> str:
    return i18n.translate(key_path, default=default, **kwargs)


__all__ = [
    "LOCALES_DIR",
    "RTL_LANGUAGES",
    "SUPPORTED_LANGUAGES",
    "I18nService",
    "apply_layout_direction",
    "i18n",
    "t",
]
