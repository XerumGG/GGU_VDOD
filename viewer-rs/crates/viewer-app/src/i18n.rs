use std::collections::HashMap;

/// All 11 supported locale codes matching AMEBA Studio Desktop.
pub const SUPPORTED_LOCALES: &[&str] = &[
    "en", "ar", "bn", "de", "es", "fr", "hi", "ja", "pt", "ru", "zh",
];

const LOCALE_EN: &str = include_str!("../assets/locales/en.json");
const LOCALE_AR: &str = include_str!("../assets/locales/ar.json");
const LOCALE_BN: &str = include_str!("../assets/locales/bn.json");
const LOCALE_DE: &str = include_str!("../assets/locales/de.json");
const LOCALE_ES: &str = include_str!("../assets/locales/es.json");
const LOCALE_FR: &str = include_str!("../assets/locales/fr.json");
const LOCALE_HI: &str = include_str!("../assets/locales/hi.json");
const LOCALE_JA: &str = include_str!("../assets/locales/ja.json");
const LOCALE_PT: &str = include_str!("../assets/locales/pt.json");
const LOCALE_RU: &str = include_str!("../assets/locales/ru.json");
const LOCALE_ZH: &str = include_str!("../assets/locales/zh.json");

/// Runtime translation table with English fallback and RTL layout indicator.
#[derive(Debug, Clone)]
pub struct I18n {
    code: String,
    strings: HashMap<String, String>,
    fallback: HashMap<String, String>,
}

impl Default for I18n {
    fn default() -> Self {
        Self::new("en")
    }
}

impl I18n {
    /// Load a locale by code (e.g., `"ar"`, `"ja"`, `"zh-CN"`, `"pt_BR"`).
    /// Normalizes regional tags to the primary 2-letter code and falls back to `"en"`.
    pub fn new(raw_code: &str) -> Self {
        let code = normalize_locale_code(raw_code);
        let fallback = parse_locale_json(LOCALE_EN);
        let strings = match code.as_str() {
            "ar" => parse_locale_json(LOCALE_AR),
            "bn" => parse_locale_json(LOCALE_BN),
            "de" => parse_locale_json(LOCALE_DE),
            "es" => parse_locale_json(LOCALE_ES),
            "fr" => parse_locale_json(LOCALE_FR),
            "hi" => parse_locale_json(LOCALE_HI),
            "ja" => parse_locale_json(LOCALE_JA),
            "pt" => parse_locale_json(LOCALE_PT),
            "ru" => parse_locale_json(LOCALE_RU),
            "zh" => parse_locale_json(LOCALE_ZH),
            _ => fallback.clone(),
        };
        Self {
            code,
            strings,
            fallback,
        }
    }

    #[cfg(test)]
    pub fn code(&self) -> &str {
        &self.code
    }

    /// True for Arabic RTL mirroring.
    pub fn is_rtl(&self) -> bool {
        self.code == "ar"
    }

    /// Translate a key, falling back to English and then to the key itself.
    pub fn t<'a>(&'a self, key: &'a str) -> &'a str {
        self.strings
            .get(key)
            .or_else(|| self.fallback.get(key))
            .map(String::as_str)
            .unwrap_or(key)
    }
}

/// Normalize a locale tag like `"ar-SA"` or `"zh_CN"` into one of [`SUPPORTED_LOCALES`],
/// defaulting to `"en"`.
pub fn normalize_locale_code(raw: &str) -> String {
    let trimmed = raw.trim().to_ascii_lowercase();
    let base = trimmed
        .split(['-', '_'])
        .next()
        .unwrap_or("en");
    if SUPPORTED_LOCALES.contains(&base) {
        base.to_string()
    } else {
        "en".to_string()
    }
}

/// Return technical strings (file paths, hex codes, pixel coords, SHA-256 hashes) cleanly
/// without injecting Unicode directional control characters (which render as tofu boxes in
/// some Windows fonts). RTL layout direction is handled explicitly via iced layout containers.
pub fn ltr_isolate(text: &str) -> String {
    text.to_string()
}

fn parse_locale_json(raw: &str) -> HashMap<String, String> {
    serde_json::from_str(raw).unwrap_or_default()
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::BTreeSet;

    #[test]
    fn all_11_locales_have_complete_key_parity() {
        let en = I18n::new("en");
        let en_keys: BTreeSet<&String> = en.strings.keys().collect();
        assert!(!en_keys.is_empty());

        for &code in SUPPORTED_LOCALES {
            let loc = I18n::new(code);
            assert_eq!(loc.code(), code);
            let loc_keys: BTreeSet<&String> = loc.strings.keys().collect();
            assert_eq!(
                loc_keys, en_keys,
                "locale '{code}' key set diverges from en.json"
            );
            for key in &en_keys {
                assert!(
                    !loc.t(key).trim().is_empty(),
                    "locale '{code}' has empty value for '{key}'"
                );
            }
        }
    }

    #[test]
    fn rtl_detection_and_zero_bidi_control_chars() {
        assert!(I18n::new("ar").is_rtl());
        assert!(I18n::new("ar-EG").is_rtl());
        assert!(!I18n::new("en").is_rtl());
        assert!(!I18n::new("ja").is_rtl());

        let forbidden: [char; 4] = [
            char::from_u32(0x2066).expect("valid"),
            char::from_u32(0x2069).expect("valid"),
            char::from_u32(0x200E).expect("valid"),
            char::from_u32(0x200F).expect("valid"),
        ];

        let samples = [
            ltr_isolate("C:\\path\\img.png"),
            ltr_isolate("1920 x 1080"),
            ltr_isolate("(42, 99)"),
        ];
        for s in &samples {
            assert!(
                !s.chars().any(|c| forbidden.contains(&c)),
                "forbidden bidi control char found in '{s}'"
            );
        }

        for code in ["en", "ar"] {
            let loc = I18n::new(code);
            for key in loc.strings.keys() {
                let val = loc.t(key);
                assert!(
                    !val.chars().any(|c| forbidden.contains(&c)),
                    "forbidden bidi control char found in locale '{code}' key '{key}'"
                );
            }
        }
    }
}
