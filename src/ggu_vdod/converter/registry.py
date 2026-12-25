"""Canonical format registry (500+ formats), magic-byte sniffing, and capability cache."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from typing import Any, Callable, Iterable
import zipfile

from ..config.paths import get_config_dir
from ..services.probe import get_ffprobe_binary_path
from .models import FileFormat, FormatCategory

_CANON_EXT_ALIASES: dict[str, str] = {
    "jpeg": "jpg",
    "jpe": "jpg",
    "jfif": "jpg",
    "tif": "tiff",
    "htm": "html",
    "xhtml": "html",
    "markdown": "md",
    "mdown": "md",
    "mkd": "md",
    "yml": "yaml",
    "gzip": "gz",
    "bzip2": "bz2",
    "7zip": "7z",
    "tar.gz": "tgz",
    "tar.bz2": "tbz2",
    "tar.xz": "txz",
    "tar.zst": "tzst",
    "mk3d": "mkv",
    "mpg": "mpeg",
    "mpe": "mpeg",
    "aif": "aiff",
    "mid": "midi",
    "sqlite3": "sqlite",
    "db3": "sqlite",
    "wave": "wav",
    "svgz": "svgz",
    "ps1xml": "xml",
    "xsd": "xml",
    "xsl": "xml",
    "xslt": "xml",
    "py3": "py",
    "bash": "sh",
    "zsh": "sh",
    "cc": "cpp",
    "cxx": "cpp",
    "hpp": "hpp",
    "h++": "hpp",
    "dataurl": "datauri",
    "urlencoded": "url",
    "ansi": "ans",
    "text": "txt",
}


_COMPOUND_EXTS: tuple[str, ...] = (".tar.gz", ".tar.bz2", ".tar.xz", ".tar.zst")


def canon_ext(ext: str | None) -> str:
    """Normalize an extension token to canonical lowercase without leading dots."""
    if not ext:
        return ""
    cleaned = str(ext).strip().lstrip(".").lower()
    if not cleaned:
        return ""
    return _CANON_EXT_ALIASES.get(cleaned, cleaned)


def _fmt(
    ext: str,
    mime: str,
    name: str,
    category: FormatCategory,
    aliases: tuple[str, ...] = (),
    is_lossless: bool = False,
    is_popular: bool = False,
    is_intermediate: bool = True,
    is_dead_end: bool = False,
) -> FileFormat:
    return FileFormat(
        ext=ext.lower(),
        mime=mime,
        name=name,
        category=category,
        aliases=aliases,
        is_lossless=is_lossless,
        is_popular=is_popular,
        is_intermediate=is_intermediate,
        is_dead_end=is_dead_end,
    )


def _bulk_formats(
    category: FormatCategory,
    default_mime: str,
    items: Iterable[tuple[str, str]],
    *,
    is_lossless: bool = False,
) -> list[FileFormat]:
    return [
        FileFormat(
            ext=ext.lower(),
            mime=default_mime,
            name=name,
            category=category,
            aliases=(),
            is_lossless=is_lossless,
            is_popular=False,
        )
        for ext, name in items
    ]


def _build_default_formats() -> tuple[FileFormat, ...]:
    """Build 500+ unique canonical FileFormat entries across all 14 categories."""
    items: list[FileFormat] = []

    # 1. IMAGE (~60 formats)
    items.extend(
        [
            _fmt("png", "image/png", "Portable Network Graphics", FormatCategory.IMAGE, is_lossless=True, is_popular=True),
            _fmt("jpg", "image/jpeg", "JPEG Image", FormatCategory.IMAGE, aliases=("jpeg", "jpe", "jfif"), is_popular=True),
            _fmt("webp", "image/webp", "WebP Image", FormatCategory.IMAGE, is_popular=True),
            _fmt("gif", "image/gif", "Graphics Interchange Format", FormatCategory.IMAGE, is_popular=True),
            _fmt("bmp", "image/bmp", "Windows Bitmap", FormatCategory.IMAGE, is_lossless=True, is_popular=True),
            _fmt("tiff", "image/tiff", "Tagged Image File Format", FormatCategory.IMAGE, aliases=("tif",), is_lossless=True, is_popular=True),
            _fmt("ico", "image/x-icon", "Windows Icon", FormatCategory.IMAGE, is_lossless=True, is_popular=True),
            _fmt("avif", "image/avif", "AV1 Image File Format", FormatCategory.IMAGE, is_popular=True),
            _fmt("heic", "image/heic", "High Efficiency Image Container", FormatCategory.IMAGE, is_popular=True),
            _fmt("heif", "image/heif", "High Efficiency Image Format", FormatCategory.IMAGE),
            _fmt("jxl", "image/jxl", "JPEG XL", FormatCategory.IMAGE, is_lossless=True),
            _fmt("psd", "image/vnd.adobe.photoshop", "Adobe Photoshop Document", FormatCategory.IMAGE, is_lossless=True),
            _fmt("icns", "image/icns", "Apple Icon Image", FormatCategory.IMAGE, is_lossless=True),
            _fmt("tga", "image/x-tga", "Truevision TGA", FormatCategory.IMAGE, is_lossless=True),
            _fmt("dds", "image/vnd.ms-dds", "DirectDraw Surface", FormatCategory.IMAGE),
            _fmt("exr", "image/aces", "OpenEXR High Dynamic Range", FormatCategory.IMAGE, is_lossless=True),
            _fmt("hdr", "image/vnd.radiance", "Radiance HDR", FormatCategory.IMAGE),
            _fmt("qoi", "image/qoi", "Quite OK Image", FormatCategory.IMAGE, is_lossless=True),
            _fmt("apng", "image/apng", "Animated Portable Network Graphics", FormatCategory.IMAGE, is_lossless=True, is_popular=True),
            _fmt("rgb", "image/x-rgb", "Raw RGB Pixel Samples", FormatCategory.IMAGE, is_lossless=True),
            _fmt("rgba", "image/x-rgba", "Raw RGBA Pixel Samples", FormatCategory.IMAGE, is_lossless=True),
            _fmt("rpgmvp", "application/octet-stream", "RPG Maker MV Encrypted PNG", FormatCategory.IMAGE, is_lossless=True),
            _fmt("piskel", "application/json", "Piskel Pixel Art Project", FormatCategory.IMAGE, is_lossless=True),
        ]
    )
    items.extend(
        _bulk_formats(
            FormatCategory.IMAGE,
            "image/octet-stream",
            [
                ("xcf", "GIMP Image"),
                ("kra", "Krita Document"),
                ("ora", "OpenRaster Image"),
                ("ani", "Windows Animated Cursor"),
                ("aseprite", "Aseprite Pixel Sprite"),
                ("vtf", "Valve Texture Format"),
                ("jxr", "JPEG XR Image"),
                ("otb", "Over-The-Air Bitmap"),
                ("jb2", "JBIG2 Bi-Level Image"),
                ("blp", "Blizzard Texture"),
                ("dib", "Device Independent Bitmap"),
                ("msp", "Microsoft Paint Bitmap"),
                ("pbm", "Portable Bitmap"),
                ("pgm", "Portable Graymap"),
                ("ppm", "Portable Pixmap"),
                ("pnm", "Portable Anymap"),
                ("pam", "Portable Arbitrary Map"),
                ("pfm", "Portable Float Map"),
                ("pcx", "PC Paintbrush Bitmap"),
                ("sgi", "Silicon Graphics Image"),
                ("ras", "Sun Raster Image"),
                ("xbm", "X11 Bitmap"),
                ("xpm", "X11 Pixmap"),
                ("wbmp", "Wireless Bitmap"),
                ("cur", "Windows Cursor"),
                ("jp2", "JPEG 2000"),
                ("j2k", "JPEG 2000 Codestream"),
                ("jpf", "JPEG 2000 Extended"),
                ("jpx", "JPEG 2000 Part 2"),
                ("dpx", "Digital Picture Exchange"),
                ("cin", "Kodak Cineon"),
                ("fits", "FITS Astronomical Image"),
                ("mng", "Multiple-image Network Graphics"),
                ("jng", "JPEG Network Graphics"),
                ("flif", "Free Lossless Image Format"),
                ("bpg", "Better Portable Graphics"),
                ("raw", "Raw Camera Image"),
                ("cr2", "Canon Raw 2"),
                ("cr3", "Canon Raw 3"),
                ("nef", "Nikon Electronic Format"),
                ("arw", "Sony Alpha Raw"),
                ("dng", "Adobe Digital Negative"),
                ("orf", "Olympus Raw Format"),
                ("rw2", "Panasonic Raw"),
                ("raf", "Fujifilm Raw"),
                ("pef", "Pentax Electronic Format"),
                ("srw", "Samsung Raw"),
                ("mrw", "Minolta Raw"),
                ("erf", "Epson Raw"),
                ("kdc", "Kodak Raw"),
                ("dcr", "Kodak Digital Camera Raw"),
            ],
        )
    )

    # 2. VECTOR (~22 formats)
    items.extend(
        [
            _fmt("svg", "image/svg+xml", "Scalable Vector Graphics", FormatCategory.VECTOR, is_lossless=True, is_popular=True),
            _fmt("svgz", "image/svg+xml", "Compressed SVG", FormatCategory.VECTOR, is_lossless=True, is_popular=True),
            _fmt("eps", "application/postscript", "Encapsulated PostScript", FormatCategory.VECTOR, is_lossless=True, is_popular=True),
            _fmt("ai", "application/illustrator", "Adobe Illustrator", FormatCategory.VECTOR, is_lossless=True),
        ]
    )
    items.extend(
        _bulk_formats(
            FormatCategory.VECTOR,
            "application/octet-stream",
            [
                ("cdr", "CorelDRAW Vector"),
                ("wmf", "Windows Metafile"),
                ("emf", "Enhanced Metafile"),
                ("dxf", "AutoCAD Drawing Exchange"),
                ("dwg", "AutoCAD Drawing"),
                ("cgm", "Computer Graphics Metafile"),
                ("fig", "Xfig Vector Drawing"),
                ("sk", "Sketch Vector"),
                ("odg", "OpenDocument Graphics"),
                ("vsdx", "Microsoft Visio Drawing"),
                ("vsd", "Legacy Visio Drawing"),
                ("hpgl", "HP Graphics Language"),
                ("plt", "HPGL Plotter File"),
                ("vml", "Vector Markup Language"),
                ("xaml", "XAML Vector"),
                ("wpg", "WordPerfect Graphics"),
                ("drw", "Micrografx Draw"),
                ("gem", "GEM Metafile"),
            ],
            is_lossless=True,
        )
    )

    # 3. VIDEO (~52 formats)
    items.extend(
        [
            _fmt("mp4", "video/mp4", "MPEG-4 Video", FormatCategory.VIDEO, is_popular=True),
            _fmt("mkv", "video/x-matroska", "Matroska Video", FormatCategory.VIDEO, aliases=("mk3d",), is_popular=True),
            _fmt("webm", "video/webm", "WebM Video", FormatCategory.VIDEO, is_popular=True),
            _fmt("mov", "video/quicktime", "QuickTime Movie", FormatCategory.VIDEO, is_popular=True),
            _fmt("avi", "video/x-msvideo", "Audio Video Interleave", FormatCategory.VIDEO, is_popular=True),
            _fmt("flv", "video/x-flv", "Flash Video", FormatCategory.VIDEO),
            _fmt("wmv", "video/x-ms-wmv", "Windows Media Video", FormatCategory.VIDEO),
            _fmt("ts", "video/mp2t", "MPEG Transport Stream", FormatCategory.VIDEO),
            _fmt("m4v", "video/x-m4v", "iTunes Video", FormatCategory.VIDEO),
            _fmt("mpeg", "video/mpeg", "MPEG Video", FormatCategory.VIDEO, aliases=("mpg", "mpe")),
            _fmt("3gp", "video/3gpp", "3GPP Multimedia", FormatCategory.VIDEO),
            _fmt("ogv", "video/ogg", "Ogg Video", FormatCategory.VIDEO),
        ]
    )
    items.extend(
        _bulk_formats(
            FormatCategory.VIDEO,
            "video/octet-stream",
            [
                ("m2ts", "Blu-ray BDAV Transport Stream"),
                ("mts", "AVCHD Video"),
                ("3g2", "3GPP2 Multimedia"),
                ("vob", "DVD Video Object"),
                ("asf", "Advanced Systems Format"),
                ("rm", "RealMedia"),
                ("rmvb", "RealMedia Variable Bitrate"),
                ("divx", "DivX Video"),
                ("xvid", "Xvid Video"),
                ("f4v", "Flash MP4 Video"),
                ("mxf", "Material Exchange Format"),
                ("nut", "NUT Open Container"),
                ("y4m", "YUV4MPEG2 Raw Video"),
                ("h264", "Raw H.264 Bitstream"),
                ("h265", "Raw HEVC Bitstream"),
                ("hevc", "HEVC Elementary Stream"),
                ("ivf", "Indeo Video Format"),
                ("bik", "Bink Video"),
                ("smk", "Smacker Video"),
                ("roq", "id Software RoQ Video"),
                ("wtv", "Windows Recorded TV"),
                ("dvr-ms", "Microsoft Digital Video Recording"),
                ("trp", "HD Transport Stream"),
                ("tod", "JVC Everio Video"),
                ("mod", "JVC/Panasonic Camcorder Video"),
                ("m2v", "MPEG-2 Elementary Video"),
                ("mpv", "MPEG Elementary Video"),
                ("swf", "Shockwave Flash"),
                ("amv", "Anime Music Video"),
                ("mjpeg", "Motion JPEG"),
                ("dnxhd", "Avid DNxHD"),
                ("prores", "Apple ProRes"),
                ("cineform", "GoPro CineForm"),
                ("utvideo", "Ut Video Codec"),
                ("ffv1", "FF Video Codec 1"),
                ("rawvideo", "Uncompressed Raw Video"),
                ("ogm", "Ogg Media"),
                ("nsv", "Nullsoft Streaming Video"),
                ("mjpg", "Motion JPEG Stream"),
                ("av1", "Raw AV1 Bitstream"),
            ],
        )
    )

    # 4. AUDIO (~45 formats)
    items.extend(
        [
            _fmt("mp3", "audio/mpeg", "MP3 Audio", FormatCategory.AUDIO, is_popular=True),
            _fmt("wav", "audio/wav", "Waveform Audio", FormatCategory.AUDIO, aliases=("wave",), is_lossless=True, is_popular=True),
            _fmt("flac", "audio/flac", "Free Lossless Audio Codec", FormatCategory.AUDIO, is_lossless=True, is_popular=True),
            _fmt("opus", "audio/opus", "Opus Audio", FormatCategory.AUDIO, is_popular=True),
            _fmt("ogg", "audio/ogg", "Ogg Vorbis Audio", FormatCategory.AUDIO, is_popular=True),
            _fmt("aac", "audio/aac", "Advanced Audio Coding", FormatCategory.AUDIO, is_popular=True),
            _fmt("m4a", "audio/mp4", "MPEG-4 Audio", FormatCategory.AUDIO, is_popular=True),
            _fmt("wma", "audio/x-ms-wma", "Windows Media Audio", FormatCategory.AUDIO),
            _fmt("aiff", "audio/aiff", "Audio Interchange File Format", FormatCategory.AUDIO, aliases=("aif",), is_lossless=True),
            _fmt("alac", "audio/alac", "Apple Lossless Audio Codec", FormatCategory.AUDIO, is_lossless=True),
            _fmt("mka", "audio/x-matroska", "Matroska Audio", FormatCategory.AUDIO, is_popular=True),
        ]
    )
    items.extend(
        _bulk_formats(
            FormatCategory.AUDIO,
            "audio/octet-stream",
            [
                ("oga", "Ogg Audio"),
                ("s16le", "Raw PCM Signed 16-bit LE"),
                ("f32le", "Raw PCM Float 32-bit LE"),
                ("rtttl", "Ring Tone Text Transfer Language"),
                ("m4b", "MPEG-4 Audiobook"),
                ("m4p", "Protected AAC Audio"),
                ("m4r", "iPhone Ringtone"),
                ("aifc", "Compressed AIFF"),
                ("ac3", "Dolby Digital AC-3"),
                ("eac3", "Dolby Digital Plus"),
                ("dts", "DTS Coherent Acoustics"),
                ("dtshd", "DTS-HD Master Audio"),
                ("amr", "Adaptive Multi-Rate"),
                ("awb", "AMR-Wideband"),
                ("ape", "Monkey's Audio"),
                ("wv", "WavPack Lossless"),
                ("mpc", "Musepack Audio"),
                ("tta", "True Audio Lossless"),
                ("spx", "Speex Audio"),
                ("gsm", "GSM Full Rate Audio"),
                ("au", "Sun/NeXT Audio"),
                ("snd", "Sound File"),
                ("caf", "Apple Core Audio Format"),
                ("ra", "RealAudio"),
                ("midi", "MIDI Musical Instrument Digital Interface"),
                ("kar", "Karaoke MIDI"),
                ("xm", "Extended Module"),
                ("it", "Impulse Tracker Module"),
                ("s3m", "Scream Tracker 3 Module"),
                ("dsf", "DSD Stream File"),
                ("dff", "DSDIFF Audio"),
                ("tak", "Tom's Lossless Audio Kompressor"),
                ("pcm", "Raw Pulse-Code Modulation"),
                ("ulaw", "Mu-Law Audio"),
                ("alaw", "A-Law Audio"),
                ("voc", "Creative Voice Audio"),
                ("mp2", "MPEG Audio Layer II"),
                ("mpa", "MPEG Audio"),
            ],
        )
    )

    # 5. DOCUMENT (~46 formats)
    items.extend(
        [
            _fmt("pdf", "application/pdf", "Portable Document Format", FormatCategory.DOCUMENT, is_popular=True),
            _fmt("docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document", "Microsoft Word Document", FormatCategory.DOCUMENT, is_popular=True),
            _fmt("doc", "application/msword", "Legacy Microsoft Word", FormatCategory.DOCUMENT),
            _fmt("odt", "application/vnd.oasis.opendocument.text", "OpenDocument Text", FormatCategory.DOCUMENT, is_popular=True),
            _fmt("rtf", "application/rtf", "Rich Text Format", FormatCategory.DOCUMENT),
            _fmt("md", "text/markdown", "Markdown Document", FormatCategory.DOCUMENT, aliases=("markdown", "mdown", "mkd"), is_lossless=True, is_popular=True),
            _fmt("html", "text/html", "HyperText Markup Language", FormatCategory.DOCUMENT, aliases=("htm", "xhtml"), is_lossless=True, is_popular=True),
            _fmt("epub", "application/epub+zip", "EPUB E-Book", FormatCategory.DOCUMENT, is_popular=True),
            _fmt("mobi", "application/x-mobipocket-ebook", "Mobipocket E-Book", FormatCategory.DOCUMENT),
            _fmt("fb2", "application/x-fictionbook+xml", "FictionBook E-Book", FormatCategory.DOCUMENT),
            _fmt("cbz", "application/vnd.comicbook+zip", "Comic Book ZIP", FormatCategory.DOCUMENT, is_lossless=True, is_popular=True),
            _fmt("cbr", "application/vnd.comicbook-rar", "Comic Book RAR", FormatCategory.DOCUMENT),
            _fmt("cbt", "application/x-cbt", "Comic Book TAR", FormatCategory.DOCUMENT, is_lossless=True),
            _fmt("cb7", "application/x-cb7", "Comic Book 7z", FormatCategory.DOCUMENT, is_lossless=True),
            _fmt("typ", "text/x-typst", "Typst Document", FormatCategory.DOCUMENT, is_lossless=True),
            _fmt("tex", "application/x-tex", "TeX/LaTeX Document", FormatCategory.DOCUMENT, is_lossless=True),
            _fmt("ans", "text/x-ansi", "ANSI Art Document", FormatCategory.DOCUMENT, aliases=("ansi",), is_lossless=True),
        ]
    )
    items.extend(
        _bulk_formats(
            FormatCategory.DOCUMENT,
            "application/octet-stream",
            [
                ("mhtml", "MIME HTML Archive"),
                ("latex", "LaTeX Source Document"),
                ("azw", "Amazon Kindle E-Book"),
                ("azw3", "Kindle Format 8"),
                ("djvu", "DjVu Scanned Document"),
                ("xps", "Open XML Paper Specification"),
                ("oxps", "OpenXPS Document"),
                ("ps", "PostScript Document"),
                ("hwpx", "Hangul Word Processor XML"),
                ("hwp", "Hangul Word Processor"),
                ("pages", "Apple Pages Document"),
                ("wpd", "WordPerfect Document"),
                ("wps", "Microsoft Works Document"),
                ("abw", "AbiWord Document"),
                ("rst", "reStructuredText"),
                ("adoc", "AsciiDoc Document"),
                ("asciidoc", "AsciiDoc Markup"),
                ("org", "Emacs Org-Mode"),
                ("textile", "Textile Markup"),
                ("mediawiki", "MediaWiki Markup"),
                ("creole", "Creole Wiki Markup"),
                ("man", "Unix Manual Page"),
                ("troff", "Troff Typesetting"),
                ("info", "GNU Info Document"),
                ("chm", "Compiled HTML Help"),
                ("pclm", "PCLm Raster Document"),
                ("prn", "Printer Spool File"),
                ("fodt", "Flat OpenDocument Text"),
                ("dotx", "Word Template"),
                ("docm", "Macro-Enabled Word Document"),
            ],
        )
    )

    # 6. SPREADSHEET (~22 formats)
    items.extend(
        [
            _fmt("xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "Microsoft Excel Workbook", FormatCategory.SPREADSHEET, is_lossless=True, is_popular=True),
            _fmt("xls", "application/vnd.ms-excel", "Legacy Excel Workbook", FormatCategory.SPREADSHEET),
            _fmt("ods", "application/vnd.oasis.opendocument.spreadsheet", "OpenDocument Spreadsheet", FormatCategory.SPREADSHEET, is_lossless=True, is_popular=True),
        ]
    )
    items.extend(
        _bulk_formats(
            FormatCategory.SPREADSHEET,
            "application/octet-stream",
            [
                ("xlsm", "Macro-Enabled Excel Workbook"),
                ("xlsb", "Excel Binary Workbook"),
                ("xltx", "Excel Template"),
                ("xltm", "Macro-Enabled Excel Template"),
                ("ots", "OpenDocument Spreadsheet Template"),
                ("numbers", "Apple Numbers Spreadsheet"),
                ("wk1", "Lotus 1-2-3 Worksheet"),
                ("wk3", "Lotus 1-2-3 Release 3"),
                ("wk4", "Lotus 1-2-3 Release 4"),
                ("wks", "Microsoft Works Spreadsheet"),
                ("qpw", "Quattro Pro Spreadsheet"),
                ("dif", "Data Interchange Format"),
                ("slk", "Symbolic Link Spreadsheet"),
                ("sylk", "SYLK Spreadsheet"),
                ("fods", "Flat OpenDocument Spreadsheet"),
                ("uos", "Uniform Office Spreadsheet"),
                ("gnumeric", "Gnumeric Spreadsheet"),
                ("et", "WPS Spreadsheet"),
                ("ett", "WPS Spreadsheet Template"),
            ],
        )
    )

    # 7. PRESENTATION (~22 formats)
    items.extend(
        [
            _fmt("pptx", "application/vnd.openxmlformats-officedocument.presentationml.presentation", "Microsoft PowerPoint Presentation", FormatCategory.PRESENTATION, is_popular=True),
            _fmt("ppt", "application/vnd.ms-powerpoint", "Legacy PowerPoint Presentation", FormatCategory.PRESENTATION),
            _fmt("odp", "application/vnd.oasis.opendocument.presentation", "OpenDocument Presentation", FormatCategory.PRESENTATION, is_popular=True),
        ]
    )
    items.extend(
        _bulk_formats(
            FormatCategory.PRESENTATION,
            "application/octet-stream",
            [
                ("pptm", "Macro-Enabled PowerPoint"),
                ("potx", "PowerPoint Template"),
                ("potm", "Macro-Enabled PowerPoint Template"),
                ("ppsx", "PowerPoint Slide Show"),
                ("pps", "Legacy PowerPoint Show"),
                ("otp", "OpenDocument Presentation Template"),
                ("key", "Apple Keynote Presentation"),
                ("fodp", "Flat OpenDocument Presentation"),
                ("uop", "Uniform Office Presentation"),
                ("sxi", "StarOffice Impress"),
                ("sti", "StarOffice Impress Template"),
                ("dps", "WPS Presentation"),
                ("dpt", "WPS Presentation Template"),
                ("show", "Hancom Show Presentation"),
                ("pez", "Prezi Presentation"),
                ("thmx", "Office Theme"),
                ("gslides", "Google Slides Link"),
                ("odp_flat", "Flat XML Presentation"),
                ("kth", "Keynote Theme"),
            ],
        )
    )

    # 8. ARCHIVE (~40 formats)
    items.extend(
        [
            _fmt("zip", "application/zip", "ZIP Archive", FormatCategory.ARCHIVE, is_lossless=True, is_popular=True),
            _fmt("tar", "application/x-tar", "TAR Tape Archive", FormatCategory.ARCHIVE, is_lossless=True, is_popular=True),
            _fmt("gz", "application/gzip", "Gzip Compressed Archive", FormatCategory.ARCHIVE, aliases=("gzip",), is_lossless=True, is_popular=True),
            _fmt("tgz", "application/x-compressed-tar", "Gzipped TAR Archive", FormatCategory.ARCHIVE, aliases=("tar.gz",), is_lossless=True, is_popular=True),
            _fmt("bz2", "application/x-bzip2", "Bzip2 Compressed Archive", FormatCategory.ARCHIVE, aliases=("bzip2",), is_lossless=True),
            _fmt("tbz2", "application/x-bzip-compressed-tar", "Bzip2 TAR Archive", FormatCategory.ARCHIVE, aliases=("tar.bz2",), is_lossless=True),
            _fmt("xz", "application/x-xz", "XZ Compressed Archive", FormatCategory.ARCHIVE, is_lossless=True),
            _fmt("txz", "application/x-xz-compressed-tar", "XZ TAR Archive", FormatCategory.ARCHIVE, aliases=("tar.xz",), is_lossless=True),
            _fmt("7z", "application/x-7z-compressed", "7-Zip Archive", FormatCategory.ARCHIVE, aliases=("7zip",), is_lossless=True, is_popular=True),
            _fmt("rar", "application/vnd.rar", "RAR Archive", FormatCategory.ARCHIVE, is_lossless=True, is_popular=True),
        ]
    )
    items.extend(
        _bulk_formats(
            FormatCategory.ARCHIVE,
            "application/octet-stream",
            [
                ("zst", "Zstandard Compressed File"),
                ("tzst", "Zstandard TAR Archive"),
                ("lz4", "LZ4 Compressed File"),
                ("lzma", "LZMA Compressed File"),
                ("tlz", "LZMA TAR Archive"),
                ("cab", "Windows Cabinet Archive"),
                ("iso", "ISO 9660 Disc Image"),
                ("img", "Raw Disk Image"),
                ("dmg", "Apple Disk Image"),
                ("xar", "eXtensible ARchive"),
                ("cpio", "CPIO Archive"),
                ("ar", "Unix Archiver"),
                ("deb", "Debian Package"),
                ("rpm", "RPM Package"),
                ("apk", "Android Package"),
                ("ipa", "iOS App Archive"),
                ("jar", "Java Archive"),
                ("war", "Web Application Archive"),
                ("ear", "Enterprise Archive"),
                ("whl", "Python Wheel Package"),
                ("xpi", "Mozilla Extension"),
                ("crx", "Chrome Extension"),
                ("ace", "ACE Archive"),
                ("arj", "ARJ Archive"),
                ("lzh", "LZH Archive"),
                ("lha", "LHA Archive"),
                ("zoo", "Zoo Archive"),
                ("arc", "ARC Archive"),
                ("pak", "PAK Game Archive"),
                ("sqfs", "SquashFS Filesystem"),
            ],
            is_lossless=True,
        )
    )

    # 9. TEXT (~30 formats)
    items.extend(
        [
            _fmt("txt", "text/plain", "Plain Text", FormatCategory.TEXT, is_lossless=True, is_popular=True),
            _fmt("log", "text/plain", "Log File", FormatCategory.TEXT, is_lossless=True),
            _fmt("srt", "application/x-subrip", "SubRip Subtitles", FormatCategory.TEXT, is_lossless=True, is_popular=True),
            _fmt("vtt", "text/vtt", "WebVTT Subtitles", FormatCategory.TEXT, is_lossless=True, is_popular=True),
        ]
    )
    items.extend(
        _bulk_formats(
            FormatCategory.TEXT,
            "text/plain",
            [
                ("nfo", "Information Text"),
                ("ass", "Advanced SubStation Alpha"),
                ("ssa", "SubStation Alpha"),
                ("sub", "MicroDVD Subtitles"),
                ("sbv", "YouTube Subtitles"),
                ("lrc", "Synced Lyrics"),
                ("cue", "Cue Sheet"),
                ("m3u", "MP3 Playlist"),
                ("m3u8", "UTF-8 M3U Playlist"),
                ("pls", "Audio Playlist"),
                ("xspf", "XML Shareable Playlist"),
                ("diff", "Unified Diff"),
                ("patch", "Source Patch"),
                ("po", "Gettext Portable Object"),
                ("pot", "Gettext Template"),
                ("readme", "Readme Text"),
                ("changelog", "Changelog Text"),
                ("license", "License Text"),
                ("authors", "Authors Text"),
                ("todo", "Todo List"),
                ("pem", "Privacy-Enhanced Mail"),
                ("crt", "Certificate File"),
                ("csr", "Certificate Signing Request"),
                ("asc", "ASCII Armored Text"),
                ("texinfo", "Texinfo Source"),
                ("bib", "BibTeX Bibliography"),
                ("fen", "Chess Forsyth-Edwards Notation"),
                ("pgn", "Chess Portable Game Notation"),
            ],
            is_lossless=True,
        )
    )

    # 10. DATA (~48 formats)
    items.extend(
        [
            _fmt("json", "application/json", "JSON Data", FormatCategory.DATA, is_lossless=True, is_popular=True),
            _fmt("yaml", "application/yaml", "YAML Data", FormatCategory.DATA, aliases=("yml",), is_lossless=True, is_popular=True),
            _fmt("toml", "application/toml", "TOML Configuration", FormatCategory.DATA, is_lossless=True, is_popular=True),
            _fmt("xml", "application/xml", "Extensible Markup Language", FormatCategory.DATA, aliases=("xsd", "xsl", "xslt"), is_lossless=True, is_popular=True),
            _fmt("csv", "text/csv", "Comma-Separated Values", FormatCategory.DATA, is_lossless=True, is_popular=True),
            _fmt("tsv", "text/tab-separated-values", "Tab-Separated Values", FormatCategory.DATA, is_lossless=True, is_popular=True),
            _fmt("ini", "text/plain", "INI Configuration", FormatCategory.DATA, is_lossless=True),
            _fmt("b64", "text/plain", "Base64 Encoded Data", FormatCategory.DATA, is_lossless=True, is_intermediate=False),
            _fmt("hex", "text/plain", "Hexadecimal Encoded Data", FormatCategory.DATA, is_lossless=True, is_popular=True, is_intermediate=False),
            _fmt("url", "text/plain", "URL Percent-Encoded Data", FormatCategory.DATA, aliases=("urlencoded",), is_lossless=True, is_intermediate=False),
            _fmt("bin", "text/plain", "Binary Bitstream Text", FormatCategory.DATA, is_lossless=True, is_intermediate=False),
            _fmt("datauri", "text/plain", "Data URI (Base64)", FormatCategory.DATA, aliases=("dataurl",), is_lossless=True, is_intermediate=False),
            _fmt("ics", "text/calendar", "iCalendar Event Data", FormatCategory.DATA, is_lossless=True),
            _fmt("vcf", "text/vcard", "vCard Contact Data", FormatCategory.DATA, is_lossless=True),
            _fmt("parquet", "application/vnd.apache.parquet", "Apache Parquet", FormatCategory.DATA, is_lossless=True),
        ]
    )
    items.extend(
        _bulk_formats(
            FormatCategory.DATA,
            "application/octet-stream",
            [
                ("jsonl", "JSON Lines"),
                ("ndjson", "Newline Delimited JSON"),
                ("json5", "JSON5 Data"),
                ("jsonc", "JSON with Comments"),
                ("toon", "Token-Oriented Object Notation"),
                ("rss", "RSS Feed XML"),
                ("atom", "Atom Feed XML"),
                ("cfg", "Configuration File"),
                ("conf", "Config File"),
                ("properties", "Java Properties"),
                ("avro", "Apache Avro"),
                ("orc", "Apache ORC"),
                ("feather", "Apache Feather"),
                ("arrow", "Apache Arrow IPC"),
                ("msgpack", "MessagePack Binary"),
                ("cbor", "Concise Binary Object Representation"),
                ("bson", "Binary JSON"),
                ("protobuf", "Protocol Buffers"),
                ("pb", "Compiled Protobuf"),
                ("proto", "Protobuf Schema"),
                ("rdf", "Resource Description Framework"),
                ("ttl", "Turtle RDF"),
                ("n3", "Notation3 RDF"),
                ("jsonld", "JSON-LD Linked Data"),
                ("plist", "Apple Property List"),
                ("hocon", "Human-Optimized Config Object Notation"),
                ("edn", "Extensible Data Notation"),
                ("ron", "Rusty Object Notation"),
                ("kdl", "KDL Document Language"),
                ("ion", "Amazon Ion"),
                ("ubjson", "Universal Binary JSON"),
                ("smile", "Smile Binary JSON"),
                ("hjson", "Human JSON"),
                ("env", "Dotenv Variables"),
                ("har", "HTTP Archive"),
            ],
            is_lossless=True,
        )
    )

    # 11. CODE (~90 formats)
    items.extend(
        [
            _fmt("py", "text/x-python", "Python Source", FormatCategory.CODE, aliases=("py3",), is_lossless=True, is_popular=True),
            _fmt("js", "text/javascript", "JavaScript Source", FormatCategory.CODE, is_lossless=True, is_popular=True),
            _fmt("ts", "text/typescript", "TypeScript Source", FormatCategory.CODE, is_lossless=True, is_popular=True),
            _fmt("sql", "application/sql", "SQL Script", FormatCategory.CODE, is_lossless=True, is_popular=True),
        ]
    )
    items.extend(
        _bulk_formats(
            FormatCategory.CODE,
            "text/plain",
            [
                ("pyw", "Python GUI Script"),
                ("pyi", "Python Type Stub"),
                ("mjs", "ES Module JavaScript"),
                ("cjs", "CommonJS JavaScript"),
                ("tsx", "TypeScript JSX"),
                ("jsx", "JavaScript JSX"),
                ("c", "C Source"),
                ("h", "C Header"),
                ("cpp", "C++ Source"),
                ("hpp", "C++ Header"),
                ("cs", "C# Source"),
                ("java", "Java Source"),
                ("kt", "Kotlin Source"),
                ("kts", "Kotlin Script"),
                ("go", "Go Source"),
                ("rs", "Rust Source"),
                ("rb", "Ruby Source"),
                ("php", "PHP Source"),
                ("swift", "Swift Source"),
                ("m", "Objective-C Source"),
                ("mm", "Objective-C++ Source"),
                ("scala", "Scala Source"),
                ("groovy", "Groovy Source"),
                ("clj", "Clojure Source"),
                ("cljs", "ClojureScript Source"),
                ("hs", "Haskell Source"),
                ("lhs", "Literate Haskell"),
                ("ml", "OCaml Source"),
                ("mli", "OCaml Interface"),
                ("fs", "F# Source"),
                ("fsx", "F# Script"),
                ("ex", "Elixir Source"),
                ("exs", "Elixir Script"),
                ("erl", "Erlang Source"),
                ("hrl", "Erlang Header"),
                ("lua", "Lua Script"),
                ("pl", "Perl Script"),
                ("pm", "Perl Module"),
                ("r", "R Script"),
                ("rmd", "R Markdown"),
                ("jl", "Julia Source"),
                ("dart", "Dart Source"),
                ("zig", "Zig Source"),
                ("nim", "Nim Source"),
                ("v", "V / Verilog Source"),
                ("cr", "Crystal Source"),
                ("d", "D Source"),
                ("pas", "Pascal Source"),
                ("pp", "Free Pascal Source"),
                ("f90", "Fortran 90 Source"),
                ("f95", "Fortran 95 Source"),
                ("cob", "COBOL Source"),
                ("ada", "Ada Source"),
                ("adb", "Ada Body"),
                ("ads", "Ada Spec"),
                ("vhdl", "VHDL Hardware Description"),
                ("sv", "SystemVerilog"),
                ("asm", "Assembly Source"),
                ("s", "GNU Assembly"),
                ("sh", "POSIX Shell Script"),
                ("fish", "Fish Shell Script"),
                ("ps1", "PowerShell Script"),
                ("psm1", "PowerShell Module"),
                ("bat", "Windows Batch Script"),
                ("cmd", "Windows Command Script"),
                ("graphql", "GraphQL Schema/Query"),
                ("gql", "GraphQL Query"),
                ("css", "Cascading Style Sheets"),
                ("scss", "Sassy CSS"),
                ("sass", "Sass Stylesheet"),
                ("less", "Less Stylesheet"),
                ("vue", "Vue Component"),
                ("svelte", "Svelte Component"),
                ("astro", "Astro Component"),
                ("wasm", "WebAssembly Binary"),
                ("wat", "WebAssembly Text"),
                ("dockerfile", "Dockerfile"),
                ("makefile", "Makefile"),
                ("cmake", "CMake Script"),
                ("gradle", "Gradle Build Script"),
                ("nix", "Nix Expression"),
                ("tf", "Terraform Configuration"),
                ("hcl", "HashiCorp Configuration"),
                ("solidity", "Solidity Smart Contract"),
                ("sol", "Solidity Source"),
                ("glsl", "OpenGL Shading Language"),
                ("hlsl", "High-Level Shading Language"),
                ("wgsl", "WebGPU Shading Language"),
            ],
            is_lossless=True,
        )
    )

    # 12. FONT (~20 formats)
    items.extend(
        [
            _fmt("ttf", "font/ttf", "TrueType Font", FormatCategory.FONT, is_lossless=True, is_popular=True),
            _fmt("otf", "font/otf", "OpenType Font", FormatCategory.FONT, is_lossless=True, is_popular=True),
            _fmt("woff", "font/woff", "Web Open Font Format", FormatCategory.FONT, is_lossless=True, is_popular=True),
            _fmt("woff2", "font/woff2", "Web Open Font Format 2", FormatCategory.FONT, is_lossless=True, is_popular=True),
        ]
    )
    items.extend(
        _bulk_formats(
            FormatCategory.FONT,
            "font/octet-stream",
            [
                ("ttc", "TrueType Font Collection"),
                ("otc", "OpenType Font Collection"),
                ("eot", "Embedded OpenType"),
                ("pfa", "PostScript Type 1 ASCII"),
                ("pfb", "PostScript Type 1 Binary"),
                ("afm", "Adobe Font Metrics"),
                ("bdf", "Glyph Bitmap Distribution"),
                ("pcf", "Portable Compiled Format"),
                ("fnt", "Windows Bitmap Font"),
                ("fon", "Windows Font Resource"),
                ("sfd", "FontForge Spline Font"),
                ("ufo", "Unified Font Object"),
                ("dfont", "macOS Data-Fork Font"),
                ("suit", "macOS Font Suitcase"),
                ("svgfont", "SVG Font"),
                ("bmf", "Bitmap Font"),
            ],
            is_lossless=True,
        )
    )

    # 13. MODEL_3D (~35 formats)
    items.extend(
        [
            _fmt("stl", "model/stl", "Stereolithography 3D Mesh", FormatCategory.MODEL_3D, is_popular=True),
            _fmt("obj", "model/obj", "Wavefront OBJ 3D Model", FormatCategory.MODEL_3D, is_popular=True),
            _fmt("ply", "model/ply", "Polygon File Format", FormatCategory.MODEL_3D, is_popular=True),
            _fmt("glb", "model/gltf-binary", "Binary glTF 2.0", FormatCategory.MODEL_3D, is_popular=True),
            _fmt("gltf", "model/gltf+json", "GL Transmission Format", FormatCategory.MODEL_3D, is_popular=True),
            _fmt("3mf", "model/3mf", "3D Manufacturing Format", FormatCategory.MODEL_3D, is_lossless=True),
            _fmt("dae", "model/vnd.collada+xml", "COLLADA 3D Asset", FormatCategory.MODEL_3D),
            _fmt("fbx", "application/octet-stream", "Autodesk FBX", FormatCategory.MODEL_3D),
            _fmt("bbmodel", "application/json", "Blockbench 3D Model", FormatCategory.MODEL_3D, is_lossless=True),
        ]
    )
    items.extend(
        _bulk_formats(
            FormatCategory.MODEL_3D,
            "model/octet-stream",
            [
                ("usd", "Universal Scene Description"),
                ("usda", "ASCII USD Scene"),
                ("usdc", "Binary Crate USD"),
                ("usdz", "USDZ AR Archive"),
                ("blend", "Blender 3D Project"),
                ("3ds", "3D Studio Mesh"),
                ("lwo", "LightWave 3D Object"),
                ("lws", "LightWave Scene"),
                ("ma", "Maya ASCII Scene"),
                ("mb", "Maya Binary Scene"),
                ("c4d", "Cinema 4D Project"),
                ("x3d", "Extensible 3D Graphics"),
                ("wrl", "VRML 3D World"),
                ("vrml", "Virtual Reality Modeling Language"),
                ("step", "STEP CAD Model"),
                ("stp", "STEP CAD Exchange"),
                ("iges", "IGES CAD Exchange"),
                ("igs", "IGES CAD Model"),
                ("brep", "OpenCASCADE Boundary Rep"),
                ("off", "Object File Format"),
                ("amf", "Additive Manufacturing File"),
                ("bvh", "Biovision Hierarchy Motion"),
                ("md2", "Quake II Model"),
                ("md3", "Quake III Model"),
                ("md5mesh", "Doom 3 Mesh"),
                ("vox", "MagicaVoxel Model"),
                ("xyz", "XYZ Point Cloud"),
                ("pcd", "Point Cloud Data"),
            ],
        )
    )

    # 14. DATABASE (~25 formats)
    items.extend(
        [
            _fmt("db", "application/vnd.sqlite3", "SQLite Database", FormatCategory.DATABASE, is_lossless=True, is_popular=True),
            _fmt("sqlite", "application/vnd.sqlite3", "SQLite 3 Database", FormatCategory.DATABASE, aliases=("sqlite3", "db3"), is_lossless=True, is_popular=True),
            _fmt("itdb", "application/vnd.sqlite3", "iTunes/Media SQLite Database", FormatCategory.DATABASE, is_lossless=True),
        ]
    )
    items.extend(
        _bulk_formats(
            FormatCategory.DATABASE,
            "application/octet-stream",
            [
                ("mdb", "Microsoft Access Database"),
                ("accdb", "Access 2007+ Database"),
                ("dbf", "dBASE Table"),
                ("gdb", "InterBase Database"),
                ("fdb", "Firebird Database"),
                ("ib", "InterBase Database File"),
                ("sdf", "SQL Server Compact"),
                ("mdf", "SQL Server Primary Data"),
                ("ldf", "SQL Server Transaction Log"),
                ("ndf", "SQL Server Secondary Data"),
                ("frm", "MySQL Table Definition"),
                ("myd", "MySQL MyISAM Data"),
                ("myi", "MySQL MyISAM Index"),
                ("ibd", "InnoDB Tablespace"),
                ("rdb", "Redis Dump"),
                ("leveldb", "LevelDB Store"),
                ("rocksdb", "RocksDB Store"),
                ("lmdb", "Lightning Memory-Mapped DB"),
                ("duckdb", "DuckDB Analytical Database"),
                ("realm", "Realm Mobile Database"),
                ("kdbx", "KeePass 2 Database"),
                ("fp7", "FileMaker Pro 7 Database"),
            ],
            is_lossless=True,
        )
    )

    # Deduplicate defensively, preserving first registration.
    seen: set[str] = set()
    unique: list[FileFormat] = []
    for item in items:
        if item.ext not in seen:
            seen.add(item.ext)
            unique.append(item)
    return tuple(unique)


DEFAULT_FORMATS: tuple[FileFormat, ...] = _build_default_formats()


class FormatRegistry:
    """Canonical deduplicated registry of supported file formats (1 FileFormat per ext)."""

    def __init__(self, formats: Iterable[FileFormat] | None = None) -> None:
        self._formats: dict[str, FileFormat] = {}
        self._aliases: dict[str, str] = dict(_CANON_EXT_ALIASES)
        self._version: int = 0
        source = DEFAULT_FORMATS if formats is None else formats
        for fmt in source:
            self.register(fmt)

    def register(self, fmt: FileFormat) -> None:
        ext = canon_ext(fmt.ext)
        if not ext:
            raise ValueError("FileFormat.ext must be non-empty")
        normalized = FileFormat(
            ext=ext,
            mime=fmt.mime,
            name=fmt.name,
            category=FormatCategory(fmt.category),
            aliases=tuple(a.strip().lstrip(".").lower() for a in fmt.aliases if a.strip()),
            is_lossless=bool(fmt.is_lossless),
            is_popular=bool(fmt.is_popular),
            is_intermediate=bool(getattr(fmt, "is_intermediate", True)),
            is_dead_end=bool(getattr(fmt, "is_dead_end", False)),
        )
        # Never duplicate: overwrite canonical entry if re-registered.
        self._formats[ext] = normalized
        for alias in normalized.aliases:
            if alias and alias != ext:
                self._aliases[alias] = ext
        self._version += 1

    def resolve_alias(self, ext: str | None) -> str:
        if not ext:
            return ""
        cleaned = str(ext).strip().lstrip(".").lower()
        if not cleaned:
            return ""
        return self._aliases.get(cleaned, cleaned)

    def resolve_path_ext(self, path: str | Path) -> str:
        """Resolve canonical extension from a file path, handling compound extensions like .tar.gz."""
        name = Path(path).name.lower()
        for compound in _COMPOUND_EXTS:
            if name.endswith(compound):
                return self.resolve_alias(compound)
        return self.resolve_alias(Path(path).suffix)

    def get(self, ext: str | None) -> FileFormat | None:
        key = self.resolve_alias(ext)
        return self._formats.get(key)

    def all_formats(self) -> tuple[FileFormat, ...]:
        return tuple(self._formats.values())

    def all_extensions(self) -> tuple[str, ...]:
        return tuple(self._formats.keys())

    def categories(self) -> tuple[FormatCategory, ...]:
        return tuple(FormatCategory)

    def category_of(self, ext: str | None) -> FormatCategory | None:
        fmt = self.get(ext)
        return fmt.category if fmt is not None else None

    def by_category(self, category: FormatCategory | str) -> tuple[FileFormat, ...]:
        cat_val = category.value if isinstance(category, FormatCategory) else str(category).strip()
        return tuple(f for f in self._formats.values() if f.category.value.lower() == cat_val.lower())

    def formats_in_category(self, category: FormatCategory | str) -> tuple[FileFormat, ...]:
        """Alias of by_category() for handler and UI convenience."""
        return self.by_category(category)

    def popular_formats(self, category: FormatCategory | str | None = None) -> tuple[FileFormat, ...]:
        pool = self.by_category(category) if category is not None else self.all_formats()
        return tuple(f for f in pool if f.is_popular)

    def search(self, query: str, category: FormatCategory | str | None = None) -> tuple[FileFormat, ...]:
        pool = self.by_category(category) if category is not None else self.all_formats()
        q = (query or "").strip().lower()
        if not q:
            return pool
        return tuple(
            f
            for f in pool
            if q in f.ext or q in f.name.lower() or any(q in a for a in f.aliases)
        )

    def __len__(self) -> int:
        return len(self._formats)

    def __contains__(self, ext: object) -> bool:
        if not isinstance(ext, str):
            return False
        return self.resolve_alias(ext) in self._formats

    def __iter__(self):
        return iter(self._formats.values())


_DEFAULT_REGISTRY = FormatRegistry()


def get_default_registry() -> FormatRegistry:
    """Return the shared canonical FormatRegistry instance."""
    return _DEFAULT_REGISTRY


# ---------------------------------------------------------------------------
# Magic-Byte Sniffing (first 32 bytes + ZIP inner namelist + ffprobe + ext)
# ---------------------------------------------------------------------------

_IMAGE_EXTS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tiff", ".tif", ".avif"})


def _inspect_zip_container(path: Path, ext_hint: str) -> str:
    """Distinguish OOXML, ODF, EPUB, 3MF, HWPX, CBZ, and plain ZIP archives."""
    try:
        with zipfile.ZipFile(path, "r") as zf:
            names = zf.namelist()
            name_set = set(names)
            lower_set = {n.lower() for n in names}

            if "mimetype" in name_set:
                try:
                    mime = zf.read("mimetype").decode("utf-8", errors="ignore").strip().lower()
                    if mime == "application/epub+zip":
                        return "epub"
                    if mime == "application/vnd.oasis.opendocument.text":
                        return "odt"
                    if mime == "application/vnd.oasis.opendocument.spreadsheet":
                        return "ods"
                    if mime == "application/vnd.oasis.opendocument.presentation":
                        return "odp"
                    if mime == "application/hwp+zip":
                        return "hwpx"
                except OSError:
                    pass

            if "word/document.xml" in name_set or any(n.startswith("word/") for n in name_set):
                return "docx"
            if "xl/workbook.xml" in name_set or any(n.startswith("xl/") for n in name_set):
                return "xlsx"
            if "ppt/presentation.xml" in name_set or any(n.startswith("ppt/") for n in name_set):
                return "pptx"
            if "meta-inf/container.xml" in lower_set:
                return "epub"
            if "3d/3dmodel.model" in lower_set or any(n.lower().startswith("3d/") for n in names):
                return "3mf"
            if "contents/header.xml" in lower_set or "contents/section0.xml" in lower_set:
                return "hwpx"
            if "comicinfo.xml" in lower_set:
                return "cbz"
            if ext_hint == "cbz":
                return "cbz"
            # If extension is not explicitly zip and every non-dir entry is an image, treat as cbz only when hinted.
    except Exception:
        pass
    if ext_hint in {"docx", "xlsx", "pptx", "epub", "odt", "ods", "odp", "3mf", "cbz", "hwpx"}:
        return ext_hint
    return "zip"


def _ffprobe_detect_format(path: Path, ffprobe_path: str = "") -> str:
    """Fallback to ffprobe format_name when magic bytes are ambiguous."""
    exe = ffprobe_path or get_ffprobe_binary_path()
    if not exe:
        return ""
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        res = subprocess.run(
            [
                exe,
                "-v",
                "error",
                "-show_entries",
                "format=format_name",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3,
            creationflags=creationflags,
        )
        if res.returncode != 0:
            return ""
        payload = json.loads(res.stdout or "{}")
        fmt_name = str((payload.get("format") or {}).get("format_name") or "").lower()
        tokens = [t.strip() for t in fmt_name.split(",") if t.strip()]
        for tok in tokens:
            if tok == "matroska":
                return "mkv"
            if tok in {"mov", "mp4", "m4a", "3gp", "3g2", "mj2"}:
                ext_hint = canon_ext(path.suffix)
                if ext_hint in {"mov", "mp4", "m4a", "m4v", "3gp"}:
                    return ext_hint
                return "mp4"
            if tok in {"webm", "ogg", "flac", "wav", "mp3", "avi", "flv", "asf", "mpegts"}:
                return "ts" if tok == "mpegts" else tok
    except Exception:
        pass
    return ""


def _sniff_text_head(head_bytes: bytes, ext_hint: str) -> str:
    if head_bytes.startswith(b"\xef\xbb\xbf"):
        head_bytes = head_bytes[3:]
    text = head_bytes.decode("utf-8", errors="replace").lstrip()
    lower = text.lower()

    if lower.startswith("<svg") or (lower.startswith("<?xml") and "<svg" in lower[:1024]):
        return "svg"
    if lower.startswith("<!doctype html") or lower.startswith("<html"):
        return "html"
    if lower.startswith("<?xml"):
        return "xml"
    if lower.startswith("{\\rtf"):
        return "rtf"
    if text.startswith("WEBVTT"):
        return "vtt"
    if text.startswith("BEGIN:VCALENDAR"):
        return "ics"
    if text.startswith("BEGIN:VCARD"):
        return "vcf"
    if text.startswith("#EXTM3U"):
        return "m3u8" if ext_hint == "m3u8" else "m3u"
    if lower.startswith("[playlist]"):
        return "pls"
    if text.startswith("data:") and ";base64," in text[:128]:
        return "datauri"
    if ext_hint in {
        "json", "jsonl", "ndjson", "json5", "jsonc", "yaml", "toml", "csv", "tsv",
        "xml", "md", "html", "svg", "ini", "cfg", "conf", "env", "properties", "txt",
        "rtf", "srt", "vtt", "ass", "ssa", "sbv", "lrc", "m3u", "m3u8", "pls", "xspf",
        "ics", "vcf", "b64", "hex", "url", "bin", "datauri", "obj", "stl", "ply", "off",
        "gltf", "bbmodel", "piskel", "rst", "adoc", "tex", "org", "log", "ans", "sql",
    }:
        if ext_hint == "txt" and text.startswith(("{", "[")):
            try:
                json.loads(text)
                return "json"
            except Exception:
                pass
        return ext_hint
    if text.startswith(("{", "[")):
        try:
            json.loads(text)
            return "json"
        except Exception:
            pass
    if text.startswith("<") and ">" in text[:256]:
        if "<html" in lower or "<body" in lower:
            return "html"
        return "xml"
    if lower.startswith("ply\n") or lower.startswith("ply\r\n"):
        return "ply"
    if text.startswith("OFF\n") or text.startswith("OFF\r\n"):
        return "off"
    if lower.startswith("solid ") and "facet normal" in lower[:512]:
        return "stl"
    lines = [ln for ln in text.splitlines()[:6] if ln.strip()]
    if len(lines) >= 2 and all("," in ln for ln in lines[:3]):
        counts = {ln.count(",") for ln in lines[:3]}
        if len(counts) == 1 and next(iter(counts)) >= 1:
            return "csv"
    if any(ln.lstrip().startswith(("# ", "## ", "### ", "```")) for ln in lines):
        return "md"
    return ext_hint or "txt"


def sniff_format(
    path: str | Path,
    *,
    ffprobe_path: str = "",
    use_ffprobe: bool = True,
    registry: FormatRegistry | None = None,
) -> str:
    """Detect canonical format extension via magic bytes, ZIP namelist, ffprobe, and ext fallback."""
    reg = registry or _DEFAULT_REGISTRY
    p = Path(path)
    ext_hint = reg.resolve_path_ext(p)
    if not p.is_file():
        return ext_hint

    try:
        with p.open("rb") as fh:
            head32 = fh.read(32)
            rest = fh.read(4064) if len(head32) == 32 else b""
    except OSError:
        return ext_hint

    if not head32:
        return ext_hint or "txt"

    head = head32 + rest

    # Images (first 32 bytes)
    if head32.startswith(b"\x89PNG\r\n\x1a\n"):
        if ext_hint == "apng" or b"acTL" in head[:256]:
            return "apng"
        return "png"
    if head32.startswith(b"RPGMV\x00\x00\x00"):
        return "rpgmvp"
    if head32.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if head32.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if len(head32) >= 12 and head32[:4] == b"RIFF":
        tag = head32[8:12]
        if tag == b"WEBP":
            return "webp"
        if tag == b"WAVE":
            return "wav"
        if tag == b"AVI ":
            return "avi"
    if head32.startswith(b"BM") and len(head32) >= 14:
        return "bmp"
    if head32.startswith((b"\x00\x00\x01\x00", b"\x00\x00\x02\x00")) and len(head32) >= 6:
        return "cur" if head32[2] == 2 else "ico"
    if head32.startswith((b"II*\x00", b"MM\x00*")):
        return "tiff"
    if head32.startswith(b"8BPS"):
        return "psd"
    if head32.startswith(b"qoif"):
        return "qoi"
    if head32.startswith(b"\x76\x2f\x31\x01"):
        return "exr"

    # Documents, Archives & Databases (first 32 bytes)
    if head32.startswith(b"%PDF-"):
        return "pdf"
    if head32.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
        return _inspect_zip_container(p, ext_hint)
    if head32.startswith(b"\x1f\x8b\x08"):
        if ext_hint in {"svgz", "tgz"}:
            return ext_hint
        return "gz"
    if head32.startswith(b"BZh"):
        return "tbz2" if ext_hint == "tbz2" else "bz2"
    if head32.startswith(b"\xfd7zXZ\x00"):
        return "txz" if ext_hint == "txz" else "xz"
    if head32.startswith(b"\x28\xb5\x2f\xfd"):
        return "tzst" if ext_hint == "tzst" else "zst"
    if head32.startswith(b"7z\xbc\xaf\x27\x1c"):
        return "cb7" if ext_hint == "cb7" else "7z"
    if head32.startswith(b"Rar!\x1a\x07"):
        return "cbr" if ext_hint == "cbr" else "rar"
    if head32.startswith(b"SQLite format 3\x00"):
        if ext_hint in {"db", "itdb", "sqlite"}:
            return ext_hint
        return "sqlite"
    if head32.startswith(b"wOFF"):
        return "woff"
    if head32.startswith(b"wOF2"):
        return "woff2"
    if head32.startswith(b"OTTO"):
        return "otf"
    if head32.startswith(b"ttcf"):
        return "ttc"
    if head32.startswith(b"\x00\x01\x00\x00"):
        return "ttf" if ext_hint in {"ttf", ""} else ext_hint
    if head32.startswith(b"glTF"):
        return "glb"
    if head32.startswith(b"\x00asm"):
        return "wasm"

    # Audio & Video (first 32 bytes)
    if head32.startswith(b"fLaC"):
        return "flac"
    if head32.startswith(b"OggS"):
        if ext_hint in {"ogv", "opus", "oga", "spx"}:
            return ext_hint
        if b"OpusHead" in head[:128]:
            return "opus"
        if b"theora" in head[:128]:
            return "ogv"
        return "ogg"
    if head32.startswith(b"ID3") or (len(head32) >= 2 and head32[0] == 0xFF and (head32[1] & 0xE0) == 0xE0):
        return "mp3"
    if head32.startswith(b"MThd"):
        return "midi"
    if head32.startswith(b"FORM") and len(head32) >= 12 and head32[8:12] in {b"AIFF", b"AIFC"}:
        return "aiff"
    if head32.startswith(b"FLV\x01"):
        return "flv"
    if head32.startswith(b"\x30\x26\xb2\x75\x8e\x66\xcf\x11"):
        return "wma" if ext_hint == "wma" else "wmv"
    if head32.startswith(b"\x1a\x45\xdf\xa3"):
        if b"webm" in head[:128].lower():
            return "webm"
        return "mkv"
    if len(head32) >= 12 and head32[4:8] == b"ftyp":
        brand = head32[8:12]
        if brand in {b"avif", b"avis"}:
            return "avif"
        if brand in {b"heic", b"heix", b"mif1", b"msf1"}:
            return "heic"
        if brand in {b"qt  "}:
            return "mov"
        if brand in {b"M4A ", b"M4B ", b"M4P "}:
            return "m4a"
        if brand.startswith(b"3gp"):
            return "3gp"
        if ext_hint in {"mov", "m4a", "m4v", "mp4", "3gp"}:
            return ext_hint
        return "mp4"

    # TAR (ustar at offset 257)
    if len(head) > 262 and head[257:262] == b"ustar":
        return "cbt" if ext_hint == "cbt" else "tar"

    # Text / structured formats
    if b"\x00" not in head[:512]:
        try:
            head[:512].decode("utf-8")
            return _sniff_text_head(head, ext_hint)
        except UnicodeDecodeError:
            pass

    # FFprobe fallback for ambiguous binary media
    if use_ffprobe:
        probed = _ffprobe_detect_format(p, ffprobe_path=ffprobe_path)
        if probed:
            return reg.resolve_alias(probed)

    return ext_hint


# ---------------------------------------------------------------------------
# Disk Capability Cache (<app_cache_dir>/converter_capabilities_v2.json)
# ---------------------------------------------------------------------------

class _DefaultConverterCachePolicy:
    @staticmethod
    def is_private() -> bool:
        return False

    @staticmethod
    def get_app_cache_dir() -> Path:
        return Path(get_config_dir()) / "cache"

    @staticmethod
    def get_metadata_cache_path(name: str) -> Path | None:
        return Path(get_config_dir()) / "cache" / f"{name}.json"

    @staticmethod
    def get_cached_metadata(_key: str) -> Any:
        return None

    @staticmethod
    def set_cached_metadata(_key: str, _val: Any) -> None:
        pass


try:
    from ..core.cache_policy import get_cache_policy
except ImportError:
    def get_cache_policy():  # type: ignore[misc]
        try:
            from ..core.cache_policy import get_cache_policy as _real_get_cache_policy

            return _real_get_cache_policy()
        except ImportError:
            return _DefaultConverterCachePolicy()


def get_app_cache_dir() -> Path:
    """Return the application cache directory (honors GGU_VDOD config dir overrides)."""
    policy = get_cache_policy()
    getter = getattr(policy, "get_app_cache_dir", None)
    if callable(getter):
        return Path(getter())
    return Path(get_config_dir()) / "cache"


def get_capability_cache_path() -> Path | None:
    """Return disk path for converter_capabilities_v2.json, or None in Private Mode."""
    return get_cache_policy().get_metadata_cache_path("converter_capabilities_v2")


class CapabilityCache:
    """Mode-aware tool capability cache keyed by (binary_path, file_size, mtime_ns)."""

    _RAM_KEY = "converter_capabilities_v2"

    def __init__(self, cache_path: Path | str | None = None) -> None:
        self._explicit_cache_path: Path | None = Path(cache_path) if cache_path else None
        self._lock = threading.Lock()
        self._entries: dict[str, dict[str, Any]] = {}
        self._ram_entries: dict[str, dict[str, Any]] = {}
        self._loaded = False

    @property
    def cache_path(self) -> Path | None:
        if self._explicit_cache_path is not None:
            return self._explicit_cache_path
        return get_capability_cache_path()

    @cache_path.setter
    def cache_path(self, value: Path | str | None) -> None:
        self._explicit_cache_path = Path(value) if value is not None else None

    def _readonly_cache_path(self) -> Path:
        if self._explicit_cache_path is not None:
            return self._explicit_cache_path
        disk_path = get_capability_cache_path()
        if disk_path is not None:
            return disk_path
        return get_app_cache_dir() / "converter_capabilities_v2.json"

    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        read_path = self._readonly_cache_path()
        try:
            if read_path.is_file():
                raw = json.loads(read_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self._entries = {str(k): v for k, v in raw.items() if isinstance(v, dict)}
        except Exception:
            self._entries = {}

    def _save(self) -> None:
        policy = get_cache_policy()
        if policy.is_private():
            return
        target = self._explicit_cache_path if self._explicit_cache_path is not None else get_capability_cache_path()
        if target is None:
            return
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = target.with_suffix(".tmp")
            tmp_path.write_text(json.dumps(self._entries, indent=2), encoding="utf-8")
            tmp_path.replace(target)
        except Exception:
            pass

    @staticmethod
    def _stat_binary(binary_path: str) -> tuple[int, int] | None:
        if not binary_path:
            return None
        try:
            st = os.stat(binary_path)
            return int(st.st_size), int(st.st_mtime_ns)
        except OSError:
            return None

    def get_cached(self, tool_id: str, binary_path: str) -> dict[str, Any] | None:
        policy = get_cache_policy()
        is_private = policy.is_private()
        with self._lock:
            self._load()
            entry = None
            if is_private:
                ram_map = policy.get_cached_metadata(self._RAM_KEY)
                if isinstance(ram_map, dict) and tool_id in ram_map:
                    entry = ram_map.get(tool_id)
                if entry is None:
                    entry = self._ram_entries.get(tool_id)
            elif self._ram_entries:
                self._ram_entries.clear()
            if entry is None:
                entry = self._entries.get(tool_id)
            if not isinstance(entry, dict):
                return None
            stat_info = self._stat_binary(binary_path)
            if stat_info is None:
                return None
            size, mtime_ns = stat_info
            if (
                entry.get("binary_path") == binary_path
                and entry.get("file_size") == size
                and entry.get("mtime_ns") == mtime_ns
            ):
                data = entry.get("data")
                return dict(data) if isinstance(data, dict) else None
            return None

    def put_cached(self, tool_id: str, binary_path: str, data: dict[str, Any]) -> None:
        stat_info = self._stat_binary(binary_path)
        if stat_info is None:
            return
        size, mtime_ns = stat_info
        record = {
            "binary_path": binary_path,
            "file_size": size,
            "mtime_ns": mtime_ns,
            "data": dict(data),
        }
        policy = get_cache_policy()
        is_private = policy.is_private() or (self._explicit_cache_path is None and get_capability_cache_path() is None)
        with self._lock:
            self._load()
            if is_private:
                self._ram_entries[tool_id] = record
                existing_ram = policy.get_cached_metadata(self._RAM_KEY)
                ram_payload = dict(existing_ram) if isinstance(existing_ram, dict) else {}
                ram_payload[tool_id] = record
                policy.set_cached_metadata(self._RAM_KEY, ram_payload)
                return
            if self._ram_entries:
                self._ram_entries.clear()
            self._entries[tool_id] = record
            self._save()

    def probe_tools_concurrent(
        self,
        tools: dict[str, tuple[str, Callable[[str], dict[str, Any]]]],
        *,
        max_workers: int = 4,
    ) -> dict[str, dict[str, Any]]:
        """Return cached capabilities for fresh tools and concurrently re-probe stale ones."""
        results: dict[str, dict[str, Any]] = {}
        stale: list[tuple[str, str, Callable[[str], dict[str, Any]]]] = []

        for tool_id, (binary_path, probe_fn) in tools.items():
            cached = self.get_cached(tool_id, binary_path)
            if cached is not None:
                results[tool_id] = cached
            else:
                stale.append((tool_id, binary_path, probe_fn))

        if stale:
            workers = max(1, min(max_workers, len(stale)))
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="cap_probe") as pool:
                future_map = {
                    pool.submit(probe_fn, binary_path): (tool_id, binary_path)
                    for tool_id, binary_path, probe_fn in stale
                }
                for fut in as_completed(future_map):
                    tool_id, binary_path = future_map[fut]
                    try:
                        data = fut.result() or {}
                    except Exception as exc:
                        data = {"available": False, "error": str(exc)}
                    results[tool_id] = data
                    if binary_path:
                        self.put_cached(tool_id, binary_path, data)

        return results


__all__ = [
    "CapabilityCache",
    "DEFAULT_FORMATS",
    "FormatRegistry",
    "canon_ext",
    "get_app_cache_dir",
    "get_capability_cache_path",
    "get_default_registry",
    "sniff_format",
]
