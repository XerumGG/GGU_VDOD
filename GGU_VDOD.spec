# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path

from PyInstaller.utils.hooks import collect_all

SPEC_ROOT = Path(SPECPATH) if 'SPECPATH' in globals() else Path('.').resolve()

datas = [
    ('src/ggu_vdod/locales/*.json', 'ggu_vdod/locales'),
    ('src/ggu_vdod/core/deps/bundled_deps_catalog.json', 'ggu_vdod/core/deps'),
    ('src/ggu_vdod/core/plugins/bundled_plugins_catalog.json', 'ggu_vdod/core/plugins'),
]
binaries = []
hiddenimports = [
    'PySide6',
    'yt_dlp',
    'curl_cffi',
    'httpx',
    'httpcore',
    'h11',
    'h2',
    'hpack',
    'hyperframe',
    'certifi',
    'idna',
    'anyio',
    'typing_extensions',
    'bs4',
    'gallery_dl',
    'qframelesswindow',
    'win32con',
    'win32gui',
    'win32api',
    'pywintypes',
    'ggu_vdod.__main__',
    'ggu_vdod.app',
    'ggu_vdod.core',
    'ggu_vdod.core.archive_db',
    'ggu_vdod.core.cache_policy',
    'ggu_vdod.core.command_search',
    'ggu_vdod.core.constants',
    'ggu_vdod.core.error_diagnostics',
    'ggu_vdod.core.formatting',
    'ggu_vdod.core.ingest',
    'ggu_vdod.core.log_buffer',
    'ggu_vdod.core.plan_preview',
    'ggu_vdod.core.playlist_filter',
    'ggu_vdod.core.power_actions',
    'ggu_vdod.core.presets',
    'ggu_vdod.core.url_utils',
    'ggu_vdod.core.version',
    'ggu_vdod.core.deps',
    'ggu_vdod.core.deps.catalog',
    'ggu_vdod.core.deps.manager',
    'ggu_vdod.core.deps.models',
    'ggu_vdod.core.deps.state',
    'ggu_vdod.core.deps.versioning',
    'ggu_vdod.core.plugins',
    'ggu_vdod.core.plugins.catalog',
    'ggu_vdod.core.plugins.host',
    'ggu_vdod.core.plugins.manifest',
    'ggu_vdod.core.plugins.models',
    'ggu_vdod.core.plugins.sdk',
    'ggu_vdod.core.plugins.state',
    'ggu_vdod.config',
    'ggu_vdod.config.manager',
    'ggu_vdod.config.paths',
    'ggu_vdod.config.store',
    'ggu_vdod.conversion',
    'ggu_vdod.conversion.options',
    'ggu_vdod.converter',
    'ggu_vdod.converter.engine',
    'ggu_vdod.converter.graph',
    'ggu_vdod.converter.hardware',
    'ggu_vdod.converter.models',
    'ggu_vdod.converter.pipeline',
    'ggu_vdod.converter.probe',
    'ggu_vdod.converter.registry',
    'ggu_vdod.converter.worker',
    'ggu_vdod.converter.adapters',
    'ggu_vdod.converter.adapters.ffmpeg_adapter',
    'ggu_vdod.converter.adapters.pillow_adapter',
    'ggu_vdod.converter.adapters.stdlib_adapter',
    'ggu_vdod.converter.adapters.optional_adapters',
    'ggu_vdod.converter.handlers',
    'ggu_vdod.converter.handlers.base',
    'ggu_vdod.converter.handlers.archive_handler',
    'ggu_vdod.converter.handlers.data_text_handler',
    'ggu_vdod.converter.handlers.database_handler',
    'ggu_vdod.converter.handlers.document_handler',
    'ggu_vdod.converter.handlers.ffmpeg_handler',
    'ggu_vdod.converter.handlers.font_handler',
    'ggu_vdod.converter.handlers.image_handler',
    'ggu_vdod.converter.handlers.model3d_handler',
    'ggu_vdod.converter.handlers.presentation_handler',
    'ggu_vdod.converter.handlers.spreadsheet_handler',
    'ggu_vdod.converter.handlers.vector_handler',
    'PySide6.QtCore',
    'PySide6.QtGui',
    'PySide6.QtWidgets',
    'PySide6.QtSvg',
    'PySide6.QtNetwork',
    'PySide6.QtXml',
    'shiboken6',
    'markdown_it',
    'pygments',
    'pygments.lexers',
    'pygments.formatters',
    'PIL',
    'PIL.Image',
    'PIL.ImageDraw',
    'PIL.ImageFont',
    'PIL.ImageOps',
    'PIL.ImageSequence',
    'PIL.AvifImagePlugin',
    'PIL.PngImagePlugin',
    'PIL.JpegImagePlugin',
    'PIL.Jpeg2KImagePlugin',
    'PIL.WebPImagePlugin',
    'PIL.IcoImagePlugin',
    'PIL.CurImagePlugin',
    'PIL.IcnsImagePlugin',
    'PIL.BmpImagePlugin',
    'PIL.GifImagePlugin',
    'PIL.TiffImagePlugin',
    'PIL.TgaImagePlugin',
    'PIL.PpmImagePlugin',
    'PIL.QoiImagePlugin',
    'PIL.DdsImagePlugin',
    'PIL.PcxImagePlugin',
    'PIL.SgiImagePlugin',
    'PIL.XbmImagePlugin',
    'PIL.PsdImagePlugin',
    'PIL.EpsImagePlugin',
    'PIL.PdfImagePlugin',
    'ggu_vdod.download',
    'ggu_vdod.download.engine',
    'ggu_vdod.download.model',
    'ggu_vdod.image_downloader',
    'ggu_vdod.image_downloader.models',
    'ggu_vdod.image_downloader.cdn_unresizer',
    'ggu_vdod.image_downloader.extractors',
    'ggu_vdod.image_downloader.downloader',
    'ggu_vdod.image_downloader.postprocess',
    'ggu_vdod.ipc',
    'ggu_vdod.ipc.single_instance',
    'ggu_vdod.preview',
    'ggu_vdod.preview.metadata',
    'ggu_vdod.preview.service',
    'ggu_vdod.auth',
    'ggu_vdod.auth.credman',
    'ggu_vdod.auth.crypto',
    'ggu_vdod.auth.mailpit',
    'ggu_vdod.auth.manager',
    'ggu_vdod.auth.sanitizer',
    'ggu_vdod.auth.store',
    'ggu_vdod.services',
    'ggu_vdod.services.audio',
    'ggu_vdod.services.cookies',
    'ggu_vdod.services.crash',
    'ggu_vdod.services.errors',
    'ggu_vdod.services.i18n',
    'ggu_vdod.services.network',
    'ggu_vdod.services.power',
    'ggu_vdod.services.probe',
    'ggu_vdod.services.updates',
    'ggu_vdod.storage',
    'ggu_vdod.storage.filelock',
    'ggu_vdod.ui',
    'ggu_vdod.ui.qt',
    'ggu_vdod.ui.qt.account_panel',
    'ggu_vdod.ui.qt.application',
    'ggu_vdod.ui.qt.bubble_progress_banner',
    'ggu_vdod.ui.qt.clipboard_watcher',
    'ggu_vdod.ui.qt.command_palette',
    'ggu_vdod.ui.qt.controls',
    'ggu_vdod.ui.qt.converter_widget',
    'ggu_vdod.ui.qt.dialogs',
    'ggu_vdod.ui.qt.frameless',
    'ggu_vdod.ui.qt.icons',
    'ggu_vdod.ui.qt.images_widget',
    'ggu_vdod.ui.qt.mailpit_inbox',
    'ggu_vdod.ui.qt.main_window',
    'ggu_vdod.ui.qt.playlist_picker_dialog',
    'ggu_vdod.ui.qt.plugins_page',
    'ggu_vdod.ui.qt.queue_log_panel',
    'ggu_vdod.ui.qt.theme',
    'ggu_vdod.ui.qt.tooltip',
    'ggu_vdod.ui.qt.update_banner',
    'ggu_vdod.ui.qt.widgets',
]

def _is_webengine_entry(src, dest=''):
    src_parts = {part.lower() for part in Path(str(src)).parts}
    dest_parts = {part.lower() for part in Path(str(dest)).parts}
    return 'webengine' in src_parts or 'webengine' in dest_parts


# Collect non-Qt packages that rely on dynamic imports/data files.
# PySide6 is intentionally NOT passed to collect_all() to avoid bundling
# unused heavy modules (QtWebEngine*, QtQuick, QtQml, Qt3D*, QtPdf*, etc.);
# PyInstaller's built-in Qt6 hooks collect only the targeted modules listed in
# hiddenimports and their runtime plugins (platforms, styles, imageformats,
# iconengines, tls, networkinformation, platforminputcontexts, generic).
for pkg in ('yt_dlp', 'curl_cffi', 'qframelesswindow'):
    pkg_datas, pkg_binaries, pkg_hidden = collect_all(pkg)
    if pkg == 'qframelesswindow':
        pkg_datas = [(s, d) for s, d in pkg_datas if not _is_webengine_entry(s, d)]
        pkg_binaries = [(s, d) for s, d in pkg_binaries if not _is_webengine_entry(s, d)]
        pkg_hidden = [
            h for h in pkg_hidden
            if h != 'qframelesswindow.webengine' and not h.startswith('qframelesswindow.webengine.')
        ]
    datas += pkg_datas
    binaries += pkg_binaries
    hiddenimports += pkg_hidden

# qjs.exe is intentionally NOT added to binaries here (which would place an
# unreachable duplicate at _internal/bin/qjs.exe). build_exe.ps1 and
# .github/workflows/release.yml copy a single qjs.exe into ffmpeg/qjs.exe,
# which get_default_qjs_path() resolves in frozen builds.

# Exclude unused heavy Qt modules (including transitive imports such as
# qframelesswindow.webengine -> PySide6.QtWebEngineWidgets).
excludes = [
    'qframelesswindow.webengine',
    'PySide6.QtWebEngineCore',
    'PySide6.QtWebEngineWidgets',
    'PySide6.QtWebEngineQuick',
    'PySide6.QtWebChannel',
    'PySide6.QtWebSockets',
    'PySide6.QtWebView',
    'PySide6.QtQuick',
    'PySide6.QtQuick3D',
    'PySide6.QtQuickControls2',
    'PySide6.QtQuickWidgets',
    'PySide6.QtQml',
    'PySide6.Qt3DCore',
    'PySide6.Qt3DRender',
    'PySide6.Qt3DInput',
    'PySide6.Qt3DLogic',
    'PySide6.Qt3DExtras',
    'PySide6.Qt3DAnimation',
    'PySide6.QtPdf',
    'PySide6.QtPdfWidgets',
    'PySide6.QtCharts',
    'PySide6.QtDataVisualization',
    'PySide6.QtGraphs',
    'PySide6.QtGraphsWidgets',
    'PySide6.QtDesigner',
    'PySide6.QtUiTools',
    'PySide6.QtHelp',
    'PySide6.QtMultimedia',
    'PySide6.QtMultimediaWidgets',
    'PySide6.QtSpatialAudio',
    'PySide6.QtPrintSupport',
    'PySide6.QtSql',
    'PySide6.QtTest',
    'PySide6.QtDBus',
    'PySide6.QtBluetooth',
    'PySide6.QtNfc',
    'PySide6.QtPositioning',
    'PySide6.QtLocation',
    'PySide6.QtSensors',
    'PySide6.QtSerialPort',
    'PySide6.QtSerialBus',
    'PySide6.QtRemoteObjects',
    'PySide6.QtScxml',
    'PySide6.QtStateMachine',
    'PySide6.QtTextToSpeech',
    'PySide6.QtAxContainer',
    'PySide6.QtHttpServer',
    'PySide6.QtOpenGL',
    'PySide6.QtOpenGLWidgets',
    'PySide6.QtSvgWidgets',
]

fonts_dir = SPEC_ROOT / 'assets' / 'fonts'
if fonts_dir.is_dir():
    for font_file in sorted(fonts_dir.glob('*.ttf')):
        if font_file.is_file():
            datas.append((str(font_file), font_file.parent.relative_to(SPEC_ROOT).as_posix()))

branding_dir = SPEC_ROOT / 'assets' / 'branding'
if branding_dir.is_dir():
    for asset_file in sorted(branding_dir.rglob('*')):
        if asset_file.is_file():
            datas.append((str(asset_file), asset_file.parent.relative_to(SPEC_ROOT).as_posix()))

plugins_dir = SPEC_ROOT / 'plugins'
if plugins_dir.is_dir():
    for plugin_file in sorted(plugins_dir.rglob('*')):
        if (
            plugin_file.is_file()
            and '__pycache__' not in plugin_file.parts
            and plugin_file.suffix.lower() not in ('.pyc', '.pyo')
        ):
            datas.append((str(plugin_file), plugin_file.parent.relative_to(SPEC_ROOT).as_posix()))

ggu_viewer_exe = SPEC_ROOT / 'viewer-rs' / 'target' / 'release' / 'GGU_Viewer.exe'
if ggu_viewer_exe.is_file():
    binaries.append((str(ggu_viewer_exe), '.'))

icon_path = branding_dir / 'icon.ico'
exe_icon = str(icon_path) if icon_path.is_file() else None


a = Analysis(
    ['app.py'],
    pathex=['src'],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=0,
)

# Prune unused Qt plugins and their transitive DLLs pulled in automatically by
# hook-PySide6.QtGui:
#   - imageformats/qpdf.dll -> Qt6Pdf.dll (QPdfWriter lives in Qt6Gui; PDF read uses PyMuPDF/pypdf/pure Python)
#   - platforminputcontexts/qtvirtualkeyboardplugin.dll -> Qt6VirtualKeyboard/Quick/Qml/OpenGL
_PRUNED_QT_BINARIES = frozenset({
    'qpdf.dll',
    'qt6pdf.dll',
    'qtvirtualkeyboardplugin.dll',
    'qt6virtualkeyboard.dll',
    'qt6quick.dll',
    'qt6qml.dll',
    'qt6qmlmodels.dll',
    'qt6qmlmeta.dll',
    'qt6qmlworkerscript.dll',
    'qt6opengl.dll',
})
a.binaries = [
    entry for entry in a.binaries
    if not (
        Path(str(entry[0])).name.lower() in _PRUNED_QT_BINARIES
        and any('pyside6' in str(part).lower() for part in entry[:2])
    )
]

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='GGU_VDOD',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=exe_icon,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='GGU_VDOD',
)
