"""Qt application bootstrap kept separate from window composition."""

import os
import sys
import ctypes


# Keep the bundled Qt DLLs ahead of any Qt installation on the user's PATH.
# Without this, Windows can load a different Qt6Core.dll before PySide6's
# matching library and report the misleading "specified procedure could not
# be found" import error.
_QT_DLL_HANDLES = []
_QT_NATIVE_HANDLES = []


def _qt_diagnostic(message):
    """Write optional frozen-startup diagnostics without affecting normal runs."""
    if not os.environ.get("GGU_QT_DIAGNOSTICS"):
        return
    try:
        with open(
            os.path.join(os.environ.get("TEMP", os.getcwd()), "GGU_VDOD_qt_bootstrap.log"),
            "a",
            encoding="utf-8",
        ) as diagnostic_file:
            diagnostic_file.write(f"{message}\n")
    except OSError:
        pass


def _load_native_library(path):
    """Load a DLL by absolute path without PyInstaller's ctypes redirection."""
    if os.name != "nt":
        return ctypes.CDLL(path)

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    load_library = kernel32.LoadLibraryExW
    load_library.argtypes = [ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_ulong]
    load_library.restype = ctypes.c_void_p
    handle = load_library(path, None, 0)
    if not handle:
        error_code = ctypes.get_last_error()
        raise OSError(error_code, ctypes.FormatError(error_code), path)
    return handle


def _prepare_bundled_qt_dll_search_path():
    _qt_diagnostic(f"frozen={getattr(sys, 'frozen', False)} executable={sys.executable}")
    if not getattr(sys, "frozen", False) or not hasattr(os, "add_dll_directory"):
        _qt_diagnostic("skip: not frozen or add_dll_directory unavailable")
        return

    executable_dir = os.path.dirname(sys.executable)
    meipass_dir = getattr(sys, "_MEIPASS", "")
    roots = [
        meipass_dir,
        os.path.join(executable_dir, "_internal"),
        executable_dir,
    ]
    bundle_root = next(
        (
            root
            for root in dict.fromkeys(root for root in roots if root)
            if os.path.isdir(os.path.join(root, "PySide6"))
        ),
        "",
    )
    if not bundle_root:
        _qt_diagnostic("no bundled PySide6 directory found")
        return

    for directory in (
        bundle_root,
        os.path.join(bundle_root, "shiboken6"),
        os.path.join(bundle_root, "PySide6"),
    ):
        if not os.path.isdir(directory):
            continue
        _qt_diagnostic(f"dll directory candidate={directory}")
        try:
            _QT_DLL_HANDLES.append(os.add_dll_directory(directory))
        except OSError:
            _qt_diagnostic(f"add_dll_directory failed={directory}")
            continue
        os.environ["PATH"] = directory + os.pathsep + os.environ.get("PATH", "")
        _qt_diagnostic(f"dll directory active={directory}")

    # PySide6's extension modules refer to both Qt6Core and Shiboken by name.
    # Preloading the matching files prevents Python/Windows from resolving a
    # same-named DLL from another Qt or Python installation on the machine.
    native_candidates = [
        os.path.join(bundle_root, "shiboken6", "shiboken6.abi3.dll"),
        os.path.join(bundle_root, "PySide6", "Qt6Core.dll"),
        os.path.join(bundle_root, "PySide6", "pyside6.abi3.dll"),
    ]
    for path in native_candidates:
        if not os.path.isfile(path):
            _qt_diagnostic(f"native missing={path}")
            continue
        try:
            _QT_NATIVE_HANDLES.append(_load_native_library(path))
            _qt_diagnostic(f"native loaded={path}")
        except OSError as error:
            _qt_diagnostic(f"native load failed={path}: {error}")
            continue

    _qt_diagnostic(f"native handles={len(_QT_NATIVE_HANDLES)}")


_prepare_bundled_qt_dll_search_path()

from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtWidgets import (
    QApplication, QColorDialog, QDialog, QFileDialog, QFontDialog,
    QInputDialog, QMessageBox, QProgressDialog,
)

from .theme import apply_dark_theme, ensure_app_fonts_loaded
from .tooltip import install_animated_tooltips


class PopupWindowPolicy(QObject):
    """Give custom non-compact Qt dialogs native Windows window controls and resizing."""

    _SKIP_DIALOG_TYPES = (
        QMessageBox,
        QColorDialog,
        QFileDialog,
        QInputDialog,
        QProgressDialog,
        QFontDialog,
    )
    _COMPACT_DIALOG_NAMES = frozenset({"ErrorAlertDialog", "AddCredentialDialog"})

    def eventFilter(self, watched, event):
        if isinstance(watched, QDialog) and event.type() == QEvent.Type.Polish:
            if (
                isinstance(watched, self._SKIP_DIALOG_TYPES)
                or type(watched).__name__ in self._COMPACT_DIALOG_NAMES
                or bool(watched.property("ggu_compact_dialog"))
            ):
                return super().eventFilter(watched, event)
            flags = watched.windowFlags()
            watched.setWindowFlags(
                flags
                | Qt.WindowType.WindowSystemMenuHint
                | Qt.WindowType.WindowMinimizeButtonHint
                | Qt.WindowType.WindowMaximizeButtonHint
                | Qt.WindowType.WindowCloseButtonHint
            )
            watched.setSizeGripEnabled(True)
        return super().eventFilter(watched, event)


def install_popup_window_policy(application):
    """Install the dialog policy once so future popups receive normal title bars."""
    if application.property("ggu_popup_window_policy") is None:
        policy = PopupWindowPolicy(application)
        application.installEventFilter(policy)
        application.setProperty("ggu_popup_window_policy", policy)


def _apply_initial_window_icon(application):
    """Set the initial application window icon when the icons module is available."""
    try:
        from .icons import app_window_icon

        icon = app_window_icon()
        if icon is None:
            return
        is_null = getattr(icon, "isNull", None)
        if callable(is_null) and is_null() is True:
            return
        application.setWindowIcon(icon)
    except Exception:
        pass


def create_qt_application(arguments=None):
    """Create the shared Qt application instance and apply its base theme."""
    from ...services.crash import install_crash_handlers

    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    application = QApplication.instance() or QApplication(arguments or sys.argv)
    application.setApplicationName("GGU_VDOD")
    install_crash_handlers()
    ensure_app_fonts_loaded(application)
    apply_dark_theme(application)
    install_animated_tooltips(application)
    install_popup_window_policy(application)
    _apply_initial_window_icon(application)
    return application


def _resolve_cache_policy():
    """Return the shared CachePolicyManager instance if available."""
    try:
        from ...core.cache_policy import get_cache_policy

        return get_cache_policy()
    except ImportError:
        return None


def _sweep_orphan_private_dirs_safely() -> None:
    policy = _resolve_cache_policy()
    if policy is None:
        return
    try:
        policy.sweep_orphan_private_dirs()
    except Exception:
        pass


def _cleanup_cache_policy_safely() -> None:
    policy = _resolve_cache_policy()
    if policy is None:
        return
    try:
        policy.cleanup()
    except Exception:
        pass


def run_qt_application(
    argv=None,
    *,
    arguments=None,
    parsed_args=None,
    qt_arguments=None,
):
    """Create the shared Qt application, enforce single-instance IPC, show the main window, and run the event loop."""
    if parsed_args is None:
        from ...app import apply_cli_profile_args, parse_cli_args

        raw_argv = argv if argv is not None else arguments
        parsed_args, unknown_args = parse_cli_args(raw_argv)
        apply_cli_profile_args(parsed_args)
    else:
        unknown_args = list(qt_arguments or [])

    prog_name = sys.argv[0] if sys.argv else "ggu-vdod"
    qt_argv = [prog_name, *unknown_args]
    application = create_qt_application(qt_argv)
    _sweep_orphan_private_dirs_safely()
    application.aboutToQuit.connect(_cleanup_cache_policy_safely)

    cli_urls = list(getattr(parsed_args, "urls", None) or [])
    guard = None
    if not getattr(parsed_args, "multi_instance", False):
        from ...config.paths import get_config_dir
        from ...ipc.single_instance import (
            SingleInstanceGuard,
            compute_instance_socket_name,
        )

        socket_name = compute_instance_socket_name(get_config_dir())
        guard = SingleInstanceGuard(socket_name, parent=application)
        if not guard.try_acquire_or_forward(cli_urls, focus=True):
            guard.close()
            guard.deleteLater()
            _cleanup_cache_policy_safely()
            return 0

    from .main_window import QtMainWindow

    window = QtMainWindow()
    if guard is not None:
        guard.urls_received.connect(window.enqueue_external_urls)
        guard.focus_requested.connect(window.bring_to_front)
        application.aboutToQuit.connect(guard.close)

    if getattr(parsed_args, "minimized", False):
        if hasattr(window, "start_minimized_to_tray"):
            window.start_minimized_to_tray()
        elif hasattr(window, "can_hide_to_tray") and window.can_hide_to_tray():
            window.hide_to_tray(show_message=False)
        else:
            window.showMinimized()
    else:
        window.show()
    if cli_urls:
        window.enqueue_external_urls(cli_urls)

    try:
        return application.exec()
    finally:
        _cleanup_cache_policy_safely()
        if guard is not None:
            guard.close()
