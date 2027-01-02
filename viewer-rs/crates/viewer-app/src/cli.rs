use std::path::PathBuf;

/// Parsed command-line options for `GGU_Viewer`.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct CliArgs {
    pub theme_json: Option<PathBuf>,
    pub locale: Option<String>,
    pub magick_path: Option<PathBuf>,
    pub mpv_path: Option<PathBuf>,
    pub ffmpeg_path: Option<PathBuf>,
    pub mutool_path: Option<PathBuf>,
    pub pdfium_path: Option<PathBuf>,
    pub assimp_path: Option<PathBuf>,
    pub blender_path: Option<PathBuf>,
    pub sevenz_path: Option<PathBuf>,
    pub ameba_ipc: Option<String>,
    pub paths: Vec<PathBuf>,
}

impl CliArgs {
    /// Parse arguments from an iterator (excluding argv[0]).
    pub fn parse_from<I, S>(iter: I) -> Self
    where
        I: IntoIterator<Item = S>,
        S: AsRef<str>,
    {
        let mut out = Self::default();
        let mut args = iter.into_iter();
        let mut positional_only = false;

        while let Some(raw) = args.next() {
            let arg = raw.as_ref();
            if positional_only {
                if !arg.is_empty() {
                    out.paths.push(PathBuf::from(arg));
                }
                continue;
            }

            if arg == "--" {
                positional_only = true;
                continue;
            }

            if let Some(val) = arg.strip_prefix("--theme-json=") {
                if !val.is_empty() {
                    out.theme_json = Some(PathBuf::from(val));
                }
                continue;
            }
            if let Some(val) = arg.strip_prefix("--locale=") {
                if !val.is_empty() {
                    out.locale = Some(val.to_string());
                }
                continue;
            }
            if let Some(val) = arg.strip_prefix("--magick-path=") {
                if !val.is_empty() {
                    out.magick_path = Some(PathBuf::from(val));
                }
                continue;
            }
            if let Some(val) = arg.strip_prefix("--mpv-path=") {
                if !val.is_empty() {
                    out.mpv_path = Some(PathBuf::from(val));
                }
                continue;
            }
            if let Some(val) = arg.strip_prefix("--ffmpeg-path=") {
                if !val.is_empty() {
                    out.ffmpeg_path = Some(PathBuf::from(val));
                }
                continue;
            }
            if let Some(val) = arg.strip_prefix("--mutool-path=") {
                if !val.is_empty() {
                    out.mutool_path = Some(PathBuf::from(val));
                }
                continue;
            }
            if let Some(val) = arg.strip_prefix("--pdfium-path=") {
                if !val.is_empty() {
                    out.pdfium_path = Some(PathBuf::from(val));
                }
                continue;
            }
            if let Some(val) = arg.strip_prefix("--assimp-path=") {
                if !val.is_empty() {
                    out.assimp_path = Some(PathBuf::from(val));
                }
                continue;
            }
            if let Some(val) = arg.strip_prefix("--blender-path=") {
                if !val.is_empty() {
                    out.blender_path = Some(PathBuf::from(val));
                }
                continue;
            }
            if let Some(val) = arg.strip_prefix("--sevenz-path=") {
                if !val.is_empty() {
                    out.sevenz_path = Some(PathBuf::from(val));
                }
                continue;
            }
            if let Some(val) = arg.strip_prefix("--ameba-ipc=") {
                if !val.is_empty() {
                    out.ameba_ipc = Some(val.to_string());
                }
                continue;
            }

            match arg {
                "--theme-json" => {
                    if let Some(val) = args.next() {
                        let s = val.as_ref();
                        if !s.is_empty() {
                            out.theme_json = Some(PathBuf::from(s));
                        }
                    }
                }
                "--locale" => {
                    if let Some(val) = args.next() {
                        let s = val.as_ref();
                        if !s.is_empty() {
                            out.locale = Some(s.to_string());
                        }
                    }
                }
                "--magick-path" => {
                    if let Some(val) = args.next() {
                        let s = val.as_ref();
                        if !s.is_empty() {
                            out.magick_path = Some(PathBuf::from(s));
                        }
                    }
                }
                "--mpv-path" => {
                    if let Some(val) = args.next() {
                        let s = val.as_ref();
                        if !s.is_empty() {
                            out.mpv_path = Some(PathBuf::from(s));
                        }
                    }
                }
                "--ffmpeg-path" => {
                    if let Some(val) = args.next() {
                        let s = val.as_ref();
                        if !s.is_empty() {
                            out.ffmpeg_path = Some(PathBuf::from(s));
                        }
                    }
                }
                "--mutool-path" => {
                    if let Some(val) = args.next() {
                        let s = val.as_ref();
                        if !s.is_empty() {
                            out.mutool_path = Some(PathBuf::from(s));
                        }
                    }
                }
                "--pdfium-path" => {
                    if let Some(val) = args.next() {
                        let s = val.as_ref();
                        if !s.is_empty() {
                            out.pdfium_path = Some(PathBuf::from(s));
                        }
                    }
                }
                "--assimp-path" => {
                    if let Some(val) = args.next() {
                        let s = val.as_ref();
                        if !s.is_empty() {
                            out.assimp_path = Some(PathBuf::from(s));
                        }
                    }
                }
                "--blender-path" => {
                    if let Some(val) = args.next() {
                        let s = val.as_ref();
                        if !s.is_empty() {
                            out.blender_path = Some(PathBuf::from(s));
                        }
                    }
                }
                "--sevenz-path" => {
                    if let Some(val) = args.next() {
                        let s = val.as_ref();
                        if !s.is_empty() {
                            out.sevenz_path = Some(PathBuf::from(s));
                        }
                    }
                }
                "--ameba-ipc" => {
                    if let Some(val) = args.next() {
                        let s = val.as_ref();
                        if !s.is_empty() {
                            out.ameba_ipc = Some(s.to_string());
                        }
                    }
                }
                _ => {
                    if !arg.is_empty() {
                        out.paths.push(PathBuf::from(arg));
                    }
                }
            }
        }

        out
    }

    pub fn parse_env() -> Self {
        Self::parse_from(std::env::args().skip(1))
    }

    /// Return the explicit `--magick-path` if it exists on disk, otherwise auto-discover
    /// `magick.exe` via `viewer_core::discover_magick_path()`.
    pub fn resolved_magick_path(&self) -> Option<PathBuf> {
        self.magick_path
            .as_ref()
            .filter(|p| p.exists())
            .cloned()
            .or_else(viewer_core::discover_magick_path)
    }

    /// Resolve `libmpv-2.dll` via explicit `--mpv-path` override or runtime auto-discovery.
    pub fn resolved_mpv_path(&self) -> Option<PathBuf> {
        viewer_core::discover_mpv_path(self.mpv_path.as_deref())
    }

    /// Resolve `ffmpeg` via explicit `--ffmpeg-path` override or runtime auto-discovery.
    pub fn resolved_ffmpeg_path(&self) -> Option<PathBuf> {
        viewer_core::discover_ffmpeg_path(self.ffmpeg_path.as_deref())
    }

    /// Resolve `mutool` via explicit `--mutool-path` override or runtime auto-discovery.
    pub fn resolved_mutool_path(&self) -> Option<PathBuf> {
        viewer_core::discover_mutool_path(self.mutool_path.as_deref())
    }

    /// Resolve `pdfium.dll` via explicit `--pdfium-path` override or runtime auto-discovery.
    pub fn resolved_pdfium_path(&self) -> Option<PathBuf> {
        viewer_core::discover_pdfium_path(self.pdfium_path.as_deref())
    }

    /// Resolve Assimp DLL/executable via explicit `--assimp-path` override or runtime auto-discovery.
    pub fn resolved_assimp_path(&self) -> Option<PathBuf> {
        viewer_core::discover_assimp_path(self.assimp_path.as_deref())
    }

    /// Resolve Blender executable via explicit `--blender-path` override or runtime auto-discovery.
    pub fn resolved_blender_path(&self) -> Option<PathBuf> {
        viewer_core::discover_blender_path(self.blender_path.as_deref())
    }

    /// Resolve `7z.exe` via explicit `--sevenz-path` override or runtime auto-discovery.
    pub fn resolved_sevenz_path(&self) -> Option<PathBuf> {
        viewer_core::discover_sevenz_path(self.sevenz_path.as_deref())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_all_flags_and_positionals() {
        let parsed = CliArgs::parse_from([
            "--theme-json",
            "C:\\themes\\rose.json",
            "--locale",
            "ar",
            "--magick-path",
            "C:\\tools\\magick.exe",
            "--mpv-path",
            "C:\\tools\\libmpv-2.dll",
            "--ffmpeg-path",
            "C:\\tools\\ffmpeg.exe",
            "--mutool-path",
            "C:\\tools\\mutool.exe",
            "--pdfium-path",
            "C:\\tools\\pdfium.dll",
            "--assimp-path",
            "C:\\tools\\assimp.dll",
            "--blender-path",
            "C:\\tools\\blender.exe",
            "--sevenz-path",
            "C:\\tools\\7z.exe",
            "--ameba-ipc",
            "\\\\.\\pipe\\ameba_host",
            "photo.png",
            "C:\\images\\folder",
        ]);

        assert_eq!(parsed.theme_json, Some(PathBuf::from("C:\\themes\\rose.json")));
        assert_eq!(parsed.locale.as_deref(), Some("ar"));
        assert_eq!(
            parsed.magick_path,
            Some(PathBuf::from("C:\\tools\\magick.exe"))
        );
        assert_eq!(
            parsed.mpv_path,
            Some(PathBuf::from("C:\\tools\\libmpv-2.dll"))
        );
        assert_eq!(
            parsed.ffmpeg_path,
            Some(PathBuf::from("C:\\tools\\ffmpeg.exe"))
        );
        assert_eq!(
            parsed.mutool_path,
            Some(PathBuf::from("C:\\tools\\mutool.exe"))
        );
        assert_eq!(
            parsed.pdfium_path,
            Some(PathBuf::from("C:\\tools\\pdfium.dll"))
        );
        assert_eq!(
            parsed.assimp_path,
            Some(PathBuf::from("C:\\tools\\assimp.dll"))
        );
        assert_eq!(
            parsed.blender_path,
            Some(PathBuf::from("C:\\tools\\blender.exe"))
        );
        assert_eq!(
            parsed.sevenz_path,
            Some(PathBuf::from("C:\\tools\\7z.exe"))
        );
        assert_eq!(parsed.ameba_ipc.as_deref(), Some("\\\\.\\pipe\\ameba_host"));
        assert_eq!(
            parsed.paths,
            vec![PathBuf::from("photo.png"), PathBuf::from("C:\\images\\folder")]
        );
    }

    #[test]
    fn parses_equals_syntax_and_double_dash() {
        let parsed = CliArgs::parse_from([
            "--locale=ja",
            "--theme-json=custom.json",
            "--mpv-path=D:\\mpv\\libmpv-2.dll",
            "--ffmpeg-path=D:\\ffmpeg\\ffmpeg.exe",
            "--mutool-path=D:\\mupdf\\mutool.exe",
            "--pdfium-path=D:\\pdfium\\bin\\pdfium.dll",
            "--assimp-path=D:\\assimp\\assimp.dll",
            "--blender-path=D:\\blender\\blender.exe",
            "--sevenz-path=D:\\7zip\\7z.exe",
            "--",
            "--weird-file.png",
        ]);
        assert_eq!(parsed.locale.as_deref(), Some("ja"));
        assert_eq!(parsed.theme_json, Some(PathBuf::from("custom.json")));
        assert_eq!(parsed.mpv_path, Some(PathBuf::from("D:\\mpv\\libmpv-2.dll")));
        assert_eq!(
            parsed.ffmpeg_path,
            Some(PathBuf::from("D:\\ffmpeg\\ffmpeg.exe"))
        );
        assert_eq!(
            parsed.mutool_path,
            Some(PathBuf::from("D:\\mupdf\\mutool.exe"))
        );
        assert_eq!(
            parsed.pdfium_path,
            Some(PathBuf::from("D:\\pdfium\\bin\\pdfium.dll"))
        );
        assert_eq!(
            parsed.assimp_path,
            Some(PathBuf::from("D:\\assimp\\assimp.dll"))
        );
        assert_eq!(
            parsed.blender_path,
            Some(PathBuf::from("D:\\blender\\blender.exe"))
        );
        assert_eq!(
            parsed.sevenz_path,
            Some(PathBuf::from("D:\\7zip\\7z.exe"))
        );
        assert_eq!(parsed.paths, vec![PathBuf::from("--weird-file.png")]);
    }

    #[test]
    fn resolved_magick_path_prefers_existing_explicit_flag() {
        let dir = tempfile::tempdir().expect("tempdir");
        let fake_magick = dir.path().join("magick.exe");
        std::fs::write(&fake_magick, b"stub").expect("write stub");

        let explicit = CliArgs {
            magick_path: Some(fake_magick.clone()),
            ..Default::default()
        };
        assert_eq!(explicit.resolved_magick_path(), Some(fake_magick));

        let missing = CliArgs {
            magick_path: Some(dir.path().join("does_not_exist_magick.exe")),
            ..Default::default()
        };
        assert_eq!(missing.resolved_magick_path(), viewer_core::discover_magick_path());
    }
}
