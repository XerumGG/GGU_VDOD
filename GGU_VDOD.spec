# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path

from PyInstaller.utils.hooks import collect_all

SPEC_ROOT = Path(SPECPATH) if 'SPECPATH' in globals() else Path('.').resolve()

datas = [('src/ggu_vdod/locales/*.json', 'ggu_vdod/locales')]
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
    'dotenv',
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
    'ggu_vdod.config',
    'ggu_vdod.config.ameba',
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
    'PySide6.QtSvg',
    'PySide6.QtPrintSupport',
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
    'ggu_vdod.auth.entitlements',
    'ggu_vdod.auth.mailpit',
    'ggu_vdod.auth.manager',
    'ggu_vdod.auth.models',
    'ggu_vdod.auth.pkce_loopback',
    'ggu_vdod.auth.sanitizer',
    'ggu_vdod.auth.service',
    'ggu_vdod.auth.store',
    'ggu_vdod.auth.supabase_client',
    'ggu_vdod.auth.token_store',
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
    'ggu_vdod.ui.qt.account_popover',
    'ggu_vdod.ui.qt.application',
    'ggu_vdod.ui.qt.auth_gate_window',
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
    'ggu_vdod.ui.qt.queue_log_panel',
    'ggu_vdod.ui.qt.theme',
    'ggu_vdod.ui.qt.tooltip',
    'ggu_vdod.ui.qt.update_banner',
    'ggu_vdod.ui.qt.widgets',
]

build_supabase_module = SPEC_ROOT / 'src' / 'ggu_vdod' / 'config' / '_build_supabase.py'
if build_supabase_module.is_file():
    hiddenimports.append('ggu_vdod.config._build_supabase')

for pkg in ('PySide6', 'yt_dlp', 'curl_cffi', 'qframelesswindow'):
    pkg_datas, pkg_binaries, pkg_hidden = collect_all(pkg)
    datas += pkg_datas
    binaries += pkg_binaries
    hiddenimports += pkg_hidden

qjs_path = SPEC_ROOT / 'bin' / 'qjs.exe'
if qjs_path.is_file():
    binaries.append((str(qjs_path), 'bin'))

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
    excludes=[],
    noarchive=False,
    optimize=0,
)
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
