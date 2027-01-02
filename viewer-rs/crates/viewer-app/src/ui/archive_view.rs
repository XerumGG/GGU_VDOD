use std::time::Instant;

use iced::alignment::{Horizontal, Vertical};
use iced::widget::{
    button, column, container, mouse_area, row, scrollable, stack, text, text_input, tooltip,
    Space,
};
use iced::{Background, Border, Color, Element, Length, Padding, Radians, Rotation, Shadow};
use viewer_core::{
    ArchiveColumnVisibility, ArchiveIndex, ArchiveSortKey, ArchiveStatusCode, ArchiveTabState,
    ContainerKind, TabId,
};

use crate::i18n::{ltr_isolate, I18n};
use crate::icons;
use crate::message::Message;
use crate::state::{format_file_size, visible_fixed_row_range, TabEntry};
use crate::theme::{rgb8, ui_text, with_alpha, ViewerTheme};

/// Fixed logical row height for O(1) virtualized archive list entries.
pub const ARCHIVE_ROW_HEIGHT: f32 = 30.0;
/// Fixed logical height for the archive table column header.
pub const ARCHIVE_HEADER_HEIGHT: f32 = 28.0;
/// Max rows rendered inside a single `scrollable` coordinate space (`30_000 * 30.0 = 900_000 px`),
/// keeping total spacer height strictly below 1M px to avoid IEEE-754 `f32` rounding glitches on
/// 100k–1M entry archives.
pub const ARCHIVE_VIRTUAL_WINDOW_MAX_ROWS: usize = 30_000;
/// Delay before decorating fast indexing/unlocking/peeking jobs with a busy indicator.
pub const ARCHIVE_BUSY_DELAY_MS: u64 = 180;
/// Vertical overscan rows rendered above and below the viewport.
pub const ARCHIVE_OVERSCAN_ROWS: usize = 6;

/// Stable widget ID for the virtualized Archive `scrollable` container.
pub fn archive_scroll_id(tab_id: TabId) -> scrollable::Id {
    scrollable::Id::new(format!("ggu_arc_scroll_{}", tab_id.0))
}

/// Stable widget ID for the inline masked Archive password input.
pub fn archive_password_input_id() -> text_input::Id {
    text_input::Id::new("ggu_arc_password_input")
}

/// Computed virtualized row window with f32-safe segmentation for huge archives.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct ArchiveVirtualWindow {
    pub segment_start: usize,
    pub segment_end: usize,
    pub visible_start: usize,
    pub visible_end: usize,
    pub top_spacer_h: f32,
    pub bottom_spacer_h: f32,
    pub needs_segmentation: bool,
}

/// Compute an O(1) visible slice over `total_rows`, rebasing into a bounded segment of at most
/// [`ARCHIVE_VIRTUAL_WINDOW_MAX_ROWS`] rows when `total_rows` exceeds the segment limit so spacer
/// offsets never lose `f32` precision even at 1,000,000+ entries.
pub fn compute_archive_virtual_window(
    total_rows: usize,
    row_height: f32,
    scroll_y: f32,
    viewport_h: f32,
    requested_segment_start: usize,
    overscan: usize,
) -> ArchiveVirtualWindow {
    if total_rows == 0 {
        return ArchiveVirtualWindow {
            segment_start: 0,
            segment_end: 0,
            visible_start: 0,
            visible_end: 0,
            top_spacer_h: 0.0,
            bottom_spacer_h: 0.0,
            needs_segmentation: false,
        };
    }

    let rh = if row_height.is_finite() && row_height > 1.0 {
        row_height
    } else {
        ARCHIVE_ROW_HEIGHT
    };
    let needs_segmentation = total_rows > ARCHIVE_VIRTUAL_WINDOW_MAX_ROWS;
    let max_segment_start = total_rows.saturating_sub(ARCHIVE_VIRTUAL_WINDOW_MAX_ROWS);
    let segment_start = if needs_segmentation {
        requested_segment_start.min(max_segment_start)
    } else {
        0
    };
    let segment_end = if needs_segmentation {
        segment_start
            .saturating_add(ARCHIVE_VIRTUAL_WINDOW_MAX_ROWS)
            .min(total_rows)
    } else {
        total_rows
    };
    let segment_len = segment_end.saturating_sub(segment_start);

    let (local_start, local_end) =
        visible_fixed_row_range(segment_len, rh, scroll_y, viewport_h, overscan);

    let top_spacer_h = (local_start as f32) * rh;
    let bottom_spacer_h = (segment_len.saturating_sub(local_end) as f32) * rh;

    ArchiveVirtualWindow {
        segment_start,
        segment_end,
        visible_start: segment_start + local_start,
        visible_end: segment_start + local_end,
        top_spacer_h,
        bottom_spacer_h,
        needs_segmentation,
    }
}

/// Apply responsive width gating to user column toggles so `Name` always keeps priority.
pub fn effective_archive_columns(
    cols: ArchiveColumnVisibility,
    avail_w: f32,
) -> ArchiveColumnVisibility {
    ArchiveColumnVisibility {
        size: cols.size && avail_w >= 460.0,
        modified: cols.modified && avail_w >= 580.0,
        packed: cols.packed && avail_w >= 760.0,
        ratio: cols.ratio && avail_w >= 880.0,
        method: cols.method && avail_w >= 700.0,
        crc32: cols.crc32 && avail_w >= 800.0,
    }
}

/// Rendered item in a collapsed archive breadcrumb trail.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum BreadcrumbItem {
    Root,
    Ellipsis,
    Folder { path: String, label: String },
}

/// Split a normalized archive directory path into `(full_path, label)` segments.
pub fn breadcrumb_segments(current_dir: &str) -> Vec<(String, String)> {
    let trimmed = current_dir.trim_matches('/');
    if trimmed.is_empty() {
        return Vec::new();
    }
    let mut out = Vec::new();
    let mut acc = String::new();
    for seg in trimmed.split('/') {
        if seg.is_empty() {
            continue;
        }
        if !acc.is_empty() {
            acc.push('/');
        }
        acc.push_str(seg);
        out.push((acc.clone(), seg.to_string()));
    }
    out
}

/// Collapse long middle breadcrumb segments while keeping root and current folder accessible.
pub fn collapse_breadcrumb_segments(
    segments: &[(String, String)],
    max_folders: usize,
) -> Vec<BreadcrumbItem> {
    let mut items = Vec::with_capacity(segments.len() + 2);
    items.push(BreadcrumbItem::Root);
    let cap = max_folders.max(1);
    if segments.len() <= cap {
        for (path, label) in segments {
            items.push(BreadcrumbItem::Folder {
                path: path.clone(),
                label: label.clone(),
            });
        }
        return items;
    }

    items.push(BreadcrumbItem::Ellipsis);
    let keep_tail = cap.min(segments.len());
    for (path, label) in &segments[segments.len() - keep_tail..] {
        items.push(BreadcrumbItem::Folder {
            path: path.clone(),
            label: label.clone(),
        });
    }
    items
}

/// Truncate a filename on UTF-8 char boundaries while keeping its extension visible.
pub fn truncate_filename_preserve_ext(name: &str, max_chars: usize) -> String {
    let total = name.chars().count();
    if total <= max_chars {
        return name.to_string();
    }
    if max_chars <= 5 {
        return name.chars().take(max_chars).collect();
    }

    let ext_opt = name.rfind('.').and_then(|dot| {
        if dot == 0 || dot + 1 >= name.len() {
            return None;
        }
        let ext = &name[dot..];
        let ext_len = ext.chars().count();
        if ext_len <= 10 && ext_len + 4 < max_chars {
            Some((dot, ext, ext_len))
        } else {
            None
        }
    });

    if let Some((dot, ext, ext_len)) = ext_opt {
        let stem = &name[..dot];
        let budget = max_chars.saturating_sub(ext_len + 3);
        let head_len = budget.max(1);
        let head: String = stem.chars().take(head_len).collect();
        return format!("{head}...{ext}");
    }

    let head: String = name.chars().take(max_chars.saturating_sub(3)).collect();
    format!("{head}...")
}

/// Return the single bundled SVG icon for an archive entry row.
pub fn archive_entry_icon(is_dir: bool, container: Option<ContainerKind>) -> &'static [u8] {
    if is_dir {
        return icons::FOLDER;
    }
    match container {
        Some(ContainerKind::Image) => icons::IMAGE,
        Some(ContainerKind::Video) => icons::VIDEO,
        Some(ContainerKind::Audio) => icons::MUSIC,
        Some(ContainerKind::Document) => icons::DOCUMENT,
        Some(ContainerKind::DataCode) => icons::CODE,
        Some(ContainerKind::Model3D) => icons::CUBE,
        Some(ContainerKind::Archive) => icons::ARCHIVE,
        Some(ContainerKind::Font) => icons::FONT,
        Some(ContainerKind::Photometric) => icons::LIGHTBULB,
        None => icons::DOCUMENT,
    }
}

/// Format an optional entry CRC32 as 8 uppercase hex digits.
pub fn format_crc32(crc: u32) -> String {
    format!("{crc:08X}")
}

/// Format a savings ratio `0.0..=1.0` (or negative expansion) as a compact percent string.
pub fn format_ratio_pct(logical: u64, packed: u64) -> Option<String> {
    if logical == 0 {
        return None;
    }
    let pct = ((1.0 - (packed as f64 / logical as f64)) * 100.0).round() as i64;
    Some(format!("{pct}%"))
}

/// Format a localized template string replacing `{key}` placeholders cleanly.
pub fn fmt_loc(template: &str, pairs: &[(&str, String)]) -> String {
    let mut out = template.to_string();
    for (k, v) in pairs {
        let token = format!("{{{k}}}");
        out = out.replace(&token, v);
    }
    out
}

/// Return whether delayed busy decoration should appear yet (prevents flashing on fast archives).
pub fn should_show_busy(started: Option<Instant>, now: Instant) -> bool {
    started.is_some_and(|s| now.saturating_duration_since(s).as_millis() >= ARCHIVE_BUSY_DELAY_MS as u128)
}

/// Main Archive & Disk Image viewport: breadcrumb/count strip, fixed sortable column header,
/// O(1) virtualized file list, inline password unlock card, and transient progress/error states.
#[allow(clippy::too_many_arguments)]
pub fn view_archive_canvas<'a>(
    entry: &'a TabEntry,
    astate: &'a ArchiveTabState,
    password_input: &'a str,
    busy_now: Instant,
    loading_started: Option<Instant>,
    segment_start: usize,
    viewport_w: f32,
    viewport_h: f32,
    cancelling_extract: bool,
    columns_menu_open: bool,
    more_menu_open: bool,
    can_up: bool,
    can_peek: bool,
    can_extract_selected: bool,
    can_extract_all: bool,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    // 1. Inline masked password unlock card ONLY when PasswordRequired
    if astate.password_required {
        return view_archive_password_prompt(
            entry,
            astate,
            password_input,
            busy_now,
            loading_started,
            theme,
            i18n,
        );
    }

    // 2. Full-surface loading / unlocking only after delay (instant feel for small archives)
    if (astate.is_loading || astate.is_unlocking) && astate.index.is_none() {
        let show_busy = should_show_busy(loading_started, busy_now);
        let label_key = if astate.is_unlocking {
            "arc_unlocking"
        } else {
            "arc_indexing"
        };
        let inner: Element<'a, Message> = if show_busy {
            row![
                icons::icon(icons::ARCHIVE, 18.0, theme.accent),
                ui_text(i18n.t(label_key))
                    .size(13)
                    .wrapping(text::Wrapping::None)
                    .color(theme.text_muted),
                button(ui_text(i18n.t("arc_cancel")).size(11))
                    .padding([4, 10])
                    .style(move |_t, status| theme.secondary_button_style(status))
                    .on_press(Message::ArchiveCancelLoading),
            ]
            .spacing(10)
            .align_y(Vertical::Center)
            .into()
        } else {
            Space::new(Length::Shrink, Length::Shrink).into()
        };
        return container(inner)
            .width(Length::Fill)
            .height(Length::Fill)
            .center_x(Length::Fill)
            .center_y(Length::Fill)
            .style(move |_t| theme.surface_style())
            .into();
    }

    // 3. Error states when no index loaded
    if astate.index.is_none() {
        if let Some(status) = astate.status_code.as_ref() {
            return view_archive_error_state(status, astate.error_message.as_deref(), theme, i18n);
        }
        if let Some(err) = astate.error_message.as_deref() {
            let status = ArchiveStatusCode::LoadFailed(err.to_string());
            return view_archive_error_state(&status, Some(err), theme, i18n);
        }
    }

    let Some(index) = astate.index.as_ref() else {
        return container(Space::new(Length::Fill, Length::Fill))
            .width(Length::Fill)
            .height(Length::Fill)
            .style(move |_t| theme.surface_style())
            .into();
    };

    let cols = effective_archive_columns(astate.columns, viewport_w);
    let total_visible = astate.visible_ids.len();
    let list_vp_h = (viewport_h - 68.0).max(120.0);
    let win = compute_archive_virtual_window(
        total_visible,
        ARCHIVE_ROW_HEIGHT,
        astate.scroll_offset_y,
        list_vp_h,
        segment_start,
        ARCHIVE_OVERSCAN_ROWS,
    );

    let mut content_col: Vec<Element<'a, Message>> = Vec::with_capacity(5);

    // Compact breadcrumb + count line
    content_col.push(view_breadcrumb_bar(
        astate,
        total_visible,
        columns_menu_open,
        viewport_w,
        theme,
        i18n,
    ));

    // Transient extracting / peek / summary status strip (NO fake percentages!)
    if astate.is_extracting {
        let msg = if cancelling_extract {
            i18n.t("arc_cancelling").to_string()
        } else {
            fmt_loc(
                i18n.t("arc_extracting"),
                &[
                    ("done", astate.extract_done.to_string()),
                    ("total", astate.extract_total.to_string()),
                ],
            )
        };
        content_col.push(view_status_strip(
            icons::EXTRACT,
            msg,
            theme.accent,
            Some((i18n.t("arc_cancel"), Message::ArchiveCancelExtract)),
            theme,
        ));
    } else if astate.is_peeking {
        content_col.push(view_status_strip(
            icons::PEEK,
            i18n.t("arc_indexing").to_string(),
            theme.accent,
            Some((i18n.t("arc_cancel"), Message::ArchiveCancelPeek)),
            theme,
        ));
    } else if let Some((done, skipped, failed)) = astate.last_extract_summary {
        let msg = fmt_loc(
            i18n.t("arc_extract_done"),
            &[
                ("done", done.to_string()),
                ("skipped", skipped.to_string()),
                ("failed", failed.to_string()),
            ],
        );
        let tint = if failed > 0 {
            theme.danger
        } else {
            theme.accent
        };
        content_col.push(view_status_strip(
            icons::EXTRACT,
            msg,
            tint,
            Some((i18n.t("arc_backend_dismiss"), Message::ArchiveDismissNotice)),
            theme,
        ));
    } else if let Some(status) = astate.status_code.as_ref() {
        let (msg, tint, action) = match status {
            ArchiveStatusCode::SourceChanged => (
                i18n.t("arc_source_changed").to_string(),
                theme.danger,
                Some((i18n.t("arc_refresh"), Message::ArchiveRefresh)),
            ),
            ArchiveStatusCode::MissingVolume(vol) => (
                format!("{} {}", i18n.t("arc_missing_volume"), ltr_isolate(vol)),
                theme.danger,
                Some((i18n.t("arc_retry"), Message::ArchiveRefresh)),
            ),
            ArchiveStatusCode::PeekTooLarge(limit) => (
                fmt_loc(
                    i18n.t("arc_peek_too_large"),
                    &[("limit", format_file_size(*limit))],
                ),
                theme.danger,
                Some((i18n.t("arc_backend_dismiss"), Message::ArchiveDismissNotice)),
            ),
            ArchiveStatusCode::NestedLimit => (
                i18n.t("arc_nested_limit").to_string(),
                theme.danger,
                Some((i18n.t("arc_backend_dismiss"), Message::ArchiveDismissNotice)),
            ),
            ArchiveStatusCode::UnsafePath => (
                i18n.t("arc_unsafe_path").to_string(),
                theme.danger,
                Some((i18n.t("arc_backend_dismiss"), Message::ArchiveDismissNotice)),
            ),
            ArchiveStatusCode::Cancelled => (
                i18n.t("arc_extract_cancelled").to_string(),
                theme.text_muted,
                Some((i18n.t("arc_backend_dismiss"), Message::ArchiveDismissNotice)),
            ),
            ArchiveStatusCode::UnsupportedCodec(codec) => (
                format!("{} {}", i18n.t("arc_unsupported_codec"), ltr_isolate(codec)),
                theme.danger,
                Some((i18n.t("arc_backend_dismiss"), Message::ArchiveDismissNotice)),
            ),
            ArchiveStatusCode::Corrupt => (
                i18n.t("arc_corrupt").to_string(),
                theme.danger,
                Some((i18n.t("arc_backend_dismiss"), Message::ArchiveDismissNotice)),
            ),
            ArchiveStatusCode::LoadFailed(err) => (
                format!("{} {}", i18n.t("arc_peek_failed"), ltr_isolate(err)),
                theme.danger,
                Some((i18n.t("arc_backend_dismiss"), Message::ArchiveDismissNotice)),
            ),
        };
        content_col.push(view_status_strip(icons::ALERT, msg, tint, action, theme));
    }

    // Segment navigation bar ONLY when archive exceeds f32-safe single-scrollable threshold
    if win.needs_segmentation {
        content_col.push(view_segment_bar(total_visible, &win, theme, i18n));
    }

    // Fixed column header
    content_col.push(view_column_header(astate, cols, theme, i18n));

    // Virtualized file list owning all remaining height
    let list_body: Element<'a, Message> = if total_visible == 0 {
        let empty_key = if !astate.search_query.trim().is_empty() {
            "arc_no_matches"
        } else {
            "arc_empty_folder"
        };
        container(
            column![
                icons::icon(icons::FOLDER, 28.0, theme.text_muted),
                ui_text(i18n.t(empty_key))
                    .size(13)
                    .color(theme.text_muted),
            ]
            .spacing(8)
            .align_x(Horizontal::Center),
        )
        .width(Length::Fill)
        .height(Length::Fill)
        .center_x(Length::Fill)
        .center_y(Length::Fill)
        .style(move |_t| theme.surface_style())
        .into()
    } else {
        view_virtual_rows(
            entry.meta.id,
            index.as_ref(),
            astate,
            cols,
            win,
            viewport_w,
            theme,
            i18n,
        )
    };
    content_col.push(list_body);

    let base = container(
        column(content_col)
            .width(Length::Fill)
            .height(Length::Fill),
    )
    .width(Length::Fill)
    .height(Length::Fill)
    .style(move |_t| theme.surface_style());

    // Overlay popovers (`Columns` menu or narrow-width `More` overflow menu)
    if columns_menu_open || more_menu_open {
        let mut layers: Vec<Element<'a, Message>> = vec![base.into()];
        let dismiss = mouse_area(Space::new(Length::Fill, Length::Fill))
            .on_press(Message::ArchiveClosePopovers);
        layers.push(dismiss.into());

        if more_menu_open {
            layers.push(view_more_menu_overlay(
                astate,
                can_up,
                can_peek,
                can_extract_selected,
                can_extract_all,
                theme,
                i18n,
            ));
        } else if columns_menu_open {
            layers.push(view_columns_menu_overlay(astate.columns, theme, i18n));
        }
        return stack(layers)
            .width(Length::Fill)
            .height(Length::Fill)
            .into();
    }

    base.into()
}

fn view_archive_password_prompt<'a>(
    entry: &'a TabEntry,
    astate: &'a ArchiveTabState,
    password_input: &'a str,
    busy_now: Instant,
    loading_started: Option<Instant>,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let mut card_items: Vec<Element<'a, Message>> = vec![
        container(icons::icon(icons::LOCK, 32.0, theme.accent))
            .padding(14)
            .style(move |_t| container::Style {
                background: Some(Background::Color(with_alpha(theme.accent, 0.14))),
                border: Border {
                    color: with_alpha(theme.accent, 0.35),
                    width: 1.0,
                    radius: 14.0.into(),
                },
                ..Default::default()
            })
            .into(),
        ui_text(i18n.t("arc_password_title"))
            .size(18)
            .color(theme.text_primary)
            .into(),
        ui_text(ltr_isolate(&entry.meta.title))
            .size(12)
            .color(theme.text_muted)
            .into(),
        ui_text(i18n.t("arc_password_hint"))
            .size(11)
            .color(theme.text_muted)
            .into(),
        text_input(i18n.t("arc_password_placeholder"), password_input)
            .id(archive_password_input_id())
            .secure(true)
            .on_input(Message::ArchivePasswordInputChanged)
            .on_submit(Message::ArchivePasswordSubmit)
            .padding([8, 12])
            .size(13)
            .width(Length::Fill)
            .style(move |_t, status| theme.text_input_style(status))
            .into(),
    ];

    if astate.password_wrong {
        card_items.push(
            ui_text(i18n.t("arc_password_wrong"))
                .size(11)
                .color(theme.danger)
                .into(),
        );
    }

    let unlocking_busy = astate.is_unlocking && should_show_busy(loading_started, busy_now);
    let unlock_label = if unlocking_busy {
        i18n.t("arc_unlocking")
    } else {
        i18n.t("arc_password_unlock")
    };

    let unlock_btn = button(container(ui_text(unlock_label).size(13)).center_x(Length::Fill))
        .width(Length::FillPortion(2))
        .padding([8, 14])
        .style(move |_t, status| theme.primary_button_style(status));
    let unlock_btn = if astate.is_unlocking {
        unlock_btn
    } else {
        unlock_btn.on_press(Message::ArchivePasswordSubmit)
    };

    let cancel_btn = button(
        container(ui_text(i18n.t("arc_password_cancel")).size(13)).center_x(Length::Fill),
    )
    .width(Length::FillPortion(1))
    .padding([8, 14])
    .style(move |_t, status| theme.secondary_button_style(status))
    .on_press(Message::ArchivePasswordCancel);

    card_items.push(
        row![unlock_btn, cancel_btn]
            .spacing(8)
            .width(Length::Fill)
            .into(),
    );

    let card = container(
        column(card_items)
            .spacing(12)
            .align_x(Horizontal::Center)
            .padding(28),
    )
    .width(Length::Fixed(390.0))
    .style(move |_t| theme.card_style(12.0));

    container(card)
        .width(Length::Fill)
        .height(Length::Fill)
        .center_x(Length::Fill)
        .center_y(Length::Fill)
        .style(move |_t| theme.surface_style())
        .into()
}

fn view_archive_error_state<'a>(
    status: &ArchiveStatusCode,
    raw_err: Option<&'a str>,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let (title, detail, action_label, action_msg) = match status {
        ArchiveStatusCode::MissingVolume(vol) => (
            i18n.t("arc_missing_volume"),
            Some(vol.clone()),
            i18n.t("arc_retry"),
            Message::ArchiveRefresh,
        ),
        ArchiveStatusCode::SourceChanged => (
            i18n.t("arc_source_changed"),
            None,
            i18n.t("arc_refresh"),
            Message::ArchiveRefresh,
        ),
        ArchiveStatusCode::UnsupportedCodec(codec) => (
            i18n.t("arc_unsupported_codec"),
            Some(codec.clone()),
            i18n.t("arc_retry"),
            Message::ArchiveRefresh,
        ),
        ArchiveStatusCode::Corrupt => (
            i18n.t("arc_corrupt"),
            raw_err.map(str::to_string),
            i18n.t("arc_retry"),
            Message::ArchiveRefresh,
        ),
        ArchiveStatusCode::UnsafePath => (
            i18n.t("arc_unsafe_path"),
            None,
            i18n.t("arc_retry"),
            Message::ArchiveRefresh,
        ),
        ArchiveStatusCode::NestedLimit => (
            i18n.t("arc_nested_limit"),
            None,
            i18n.t("arc_retry"),
            Message::ArchiveRefresh,
        ),
        ArchiveStatusCode::PeekTooLarge(limit) => (
            i18n.t("arc_load_failed"),
            Some(format_file_size(*limit)),
            i18n.t("arc_retry"),
            Message::ArchiveRefresh,
        ),
        ArchiveStatusCode::Cancelled => (
            i18n.t("arc_extract_cancelled"),
            None,
            i18n.t("arc_retry"),
            Message::ArchiveRefresh,
        ),
        ArchiveStatusCode::LoadFailed(msg) => (
            i18n.t("arc_load_failed"),
            Some(msg.clone()),
            i18n.t("arc_retry"),
            Message::ArchiveRefresh,
        ),
    };

    let mut items: Vec<Element<'a, Message>> = vec![
        icons::icon(icons::ALERT, 32.0, theme.danger).into(),
        ui_text(title)
            .size(16)
            .color(theme.text_primary)
            .into(),
    ];
    if let Some(d) = detail {
        items.push(
            ui_text(ltr_isolate(&d))
                .size(12)
                .color(theme.text_muted)
                .into(),
        );
    }
    items.push(
        button(
            row![
                icons::icon(icons::RESET, 12.0, rgb8(255, 255, 255)),
                ui_text(action_label).size(12),
            ]
            .spacing(6)
            .align_y(Vertical::Center),
        )
        .padding([6, 14])
        .style(move |_t, status| theme.primary_button_style(status))
        .on_press(action_msg)
        .into(),
    );

    container(
        column(items)
            .spacing(10)
            .align_x(Horizontal::Center)
            .padding(24),
    )
    .width(Length::Fill)
    .height(Length::Fill)
    .center_x(Length::Fill)
    .center_y(Length::Fill)
    .style(move |_t| theme.surface_style())
    .into()
}

fn view_breadcrumb_bar<'a>(
    astate: &'a ArchiveTabState,
    visible_count: usize,
    columns_menu_open: bool,
    viewport_w: f32,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let max_folders = if viewport_w < 720.0 {
        2
    } else if viewport_w < 960.0 {
        3
    } else {
        5
    };

    let mut crumbs: Vec<Element<'a, Message>> = Vec::new();
    if astate.flat_mode {
        crumbs.push(
            container(
                ui_text(i18n.t("arc_flat_view"))
                    .size(11)
                    .wrapping(text::Wrapping::None)
                    .color(theme.accent),
            )
            .padding([2, 7])
            .style(move |_t| container::Style {
                background: Some(Background::Color(with_alpha(theme.accent, 0.14))),
                border: Border {
                    color: with_alpha(theme.accent, 0.4),
                    width: 1.0,
                    radius: 4.0.into(),
                },
                ..Default::default()
            })
            .into(),
        );
    } else {
        let segs = breadcrumb_segments(&astate.current_dir);
        let collapsed = collapse_breadcrumb_segments(&segs, max_folders);
        let last_idx = collapsed.len().saturating_sub(1);
        for (idx, item) in collapsed.into_iter().enumerate() {
            let is_current = idx == last_idx;
            match item {
                BreadcrumbItem::Root => {
                    let btn = button(
                        ui_text(i18n.t("arc_root"))
                            .size(11)
                            .wrapping(text::Wrapping::None)
                            .color(if is_current {
                                theme.text_primary
                            } else {
                                theme.text_muted
                            }),
                    )
                    .padding([2, 5])
                    .style(move |_t, status| theme.icon_button_style(is_current, false, status))
                    .on_press(Message::ArchiveNavigateDir(String::new()));
                    crumbs.push(btn.into());
                }
                BreadcrumbItem::Ellipsis => {
                    crumbs.push(
                        ui_text("...")
                            .size(11)
                            .wrapping(text::Wrapping::None)
                            .color(theme.text_muted)
                            .into(),
                    );
                }
                BreadcrumbItem::Folder { path, label } => {
                    let shown = truncate_filename_preserve_ext(&label, 22);
                    let btn = button(
                        ui_text(ltr_isolate(&shown))
                            .size(11)
                            .wrapping(text::Wrapping::None)
                            .color(if is_current {
                                theme.text_primary
                            } else {
                                theme.text_muted
                            }),
                    )
                    .padding([2, 5])
                    .style(move |_t, status| theme.icon_button_style(is_current, false, status))
                    .on_press(Message::ArchiveNavigateDir(path));
                    crumbs.push(btn.into());
                }
            }
            if idx < last_idx {
                crumbs.push(
                    ui_text("/")
                        .size(11)
                        .wrapping(text::Wrapping::None)
                        .color(with_alpha(theme.text_muted, 0.6))
                        .into(),
                );
            }
        }
    }

    let count_label = fmt_loc(
        i18n.t("arc_items_count"),
        &[("count", visible_count.to_string())],
    );

    let cols_btn = button(
        ui_text(i18n.t("arc_columns"))
            .size(11)
            .wrapping(text::Wrapping::None)
            .color(if columns_menu_open {
                theme.accent
            } else {
                theme.text_muted
            }),
    )
    .padding([2, 7])
    .style(move |_t, status| theme.icon_button_style(columns_menu_open, false, status))
    .on_press(Message::ArchiveToggleColumnsMenu);

    let crumb_row = row(crumbs)
        .spacing(3)
        .align_y(Vertical::Center);
    let trail = container(crumb_row)
        .width(Length::Fill)
        .clip(true)
        .align_y(Vertical::Center);

    let meta_group = row![
        ui_text(ltr_isolate(&count_label))
            .size(11)
            .wrapping(text::Wrapping::None)
            .color(theme.text_muted),
        cols_btn,
    ]
    .spacing(6)
    .align_y(Vertical::Center);

    let bar_items: Vec<Element<'a, Message>> = if i18n.is_rtl() {
        vec![meta_group.into(), trail.into()]
    } else {
        vec![trail.into(), meta_group.into()]
    };

    container(
        row(bar_items)
            .spacing(8)
            .align_y(Vertical::Center)
            .padding([0, 10])
            .height(Length::Fixed(30.0)),
    )
    .width(Length::Fill)
    .height(Length::Fixed(30.0))
    .style(move |_t| container::Style {
        background: Some(Background::Color(theme.tab_inactive_bg)),
        border: Border {
            color: theme.border,
            width: 1.0,
            radius: 0.0.into(),
        },
        ..Default::default()
    })
    .into()
}

fn view_status_strip<'a>(
    icon_bytes: &'static [u8],
    msg: String,
    tint: Color,
    action: Option<(&'a str, Message)>,
    theme: ViewerTheme,
) -> Element<'a, Message> {
    let mut parts: Vec<Element<'a, Message>> = vec![
        icons::icon(icon_bytes, 13.0, tint).into(),
        ui_text(msg)
            .size(11)
            .wrapping(text::Wrapping::None)
            .color(theme.text_primary)
            .width(Length::Fill)
            .into(),
    ];
    if let Some((lbl, act_msg)) = action {
        parts.push(
            button(
                ui_text(lbl)
                    .size(11)
                    .wrapping(text::Wrapping::None),
            )
            .padding([2, 8])
            .style(move |_t, status| theme.secondary_button_style(status))
            .on_press(act_msg)
            .into(),
        );
    }

    container(
        row(parts)
            .spacing(8)
            .align_y(Vertical::Center)
            .padding([4, 12]),
    )
    .width(Length::Fill)
    .style(move |_t| container::Style {
        background: Some(Background::Color(with_alpha(tint, 0.12))),
        border: Border {
            color: with_alpha(tint, 0.35),
            width: 1.0,
            radius: 0.0.into(),
        },
        ..Default::default()
    })
    .into()
}

fn view_segment_bar<'a>(
    total_rows: usize,
    win: &ArchiveVirtualWindow,
    theme: ViewerTheme,
    _i18n: &'a I18n,
) -> Element<'a, Message> {
    let max_start = total_rows.saturating_sub(ARCHIVE_VIRTUAL_WINDOW_MAX_ROWS);
    let can_prev = win.segment_start > 0;
    let can_next = win.segment_start < max_start;
    let prev_target = win
        .segment_start
        .saturating_sub(ARCHIVE_VIRTUAL_WINDOW_MAX_ROWS / 2);
    let next_target = win
        .segment_start
        .saturating_add(ARCHIVE_VIRTUAL_WINDOW_MAX_ROWS / 2)
        .min(max_start);

    let seg_btn = |lbl: &'a str, enabled: bool, target: usize| -> Element<'a, Message> {
        let b = button(
            ui_text(lbl)
                .size(10)
                .wrapping(text::Wrapping::None)
                .color(if enabled {
                    theme.text_primary
                } else {
                    with_alpha(theme.text_muted, 0.45)
                }),
        )
        .padding([2, 6])
        .style(move |_t, status| theme.icon_button_style(false, false, status));
        if enabled {
            b.on_press(Message::ArchiveJumpSegment(target)).into()
        } else {
            b.into()
        }
    };

    let readout = ltr_isolate(&format!(
        "{} - {} / {}",
        win.segment_start + 1,
        win.segment_end,
        total_rows
    ));

    container(
        row![
            seg_btn("|<", can_prev, 0),
            seg_btn("<", can_prev, prev_target),
            ui_text(readout)
                .size(11)
                .wrapping(text::Wrapping::None)
                .color(theme.text_muted),
            seg_btn(">", can_next, next_target),
            seg_btn(">|", can_next, max_start),
        ]
        .spacing(6)
        .align_y(Vertical::Center)
        .padding([3, 12]),
    )
    .width(Length::Fill)
    .style(move |_t| container::Style {
        background: Some(Background::Color(theme.tab_strip_bg)),
        border: Border {
            color: theme.border,
            width: 1.0,
            radius: 0.0.into(),
        },
        ..Default::default()
    })
    .into()
}

fn view_column_header<'a>(
    astate: &'a ArchiveTabState,
    cols: ArchiveColumnVisibility,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let sort_header = |key: ArchiveSortKey,
                       label: &'a str,
                       width: Length,
                       align: Horizontal|
     -> Element<'a, Message> {
        let active = astate.sort_key == key;
        let fg = if active {
            theme.accent
        } else {
            theme.text_muted
        };
        let mut parts: Vec<Element<'a, Message>> = Vec::with_capacity(2);
        if align == Horizontal::Right {
            if active {
                parts.push(sort_chevron(astate.sort_ascending, fg));
            }
            parts.push(
                ui_text(label)
                    .size(11)
                    .wrapping(text::Wrapping::None)
                    .color(fg)
                    .into(),
            );
        } else {
            parts.push(
                ui_text(label)
                    .size(11)
                    .wrapping(text::Wrapping::None)
                    .color(fg)
                    .into(),
            );
            if active {
                parts.push(sort_chevron(astate.sort_ascending, fg));
            }
        }
        let inner = container(row(parts).spacing(4).align_y(Vertical::Center))
            .width(Length::Fill)
            .align_x(align)
            .align_y(Vertical::Center)
            .clip(true);
        button(inner)
            .width(width)
            .height(Length::Fixed(ARCHIVE_HEADER_HEIGHT))
            .padding([0, 8])
            .style(move |_t, status| {
                let mut st = theme.icon_button_style(active, false, status);
                st.border = Border {
                    color: Color::TRANSPARENT,
                    width: 0.0,
                    radius: 0.0.into(),
                };
                st
            })
            .on_press(Message::ArchiveSortBy(key))
            .into()
    };

    let mut cells: Vec<Element<'a, Message>> = vec![sort_header(
        ArchiveSortKey::Name,
        i18n.t("arc_col_name"),
        Length::Fill,
        Horizontal::Left,
    )];
    if cols.size {
        cells.push(sort_header(
            ArchiveSortKey::Size,
            i18n.t("arc_col_size"),
            Length::Fixed(92.0),
            Horizontal::Right,
        ));
    }
    if cols.packed {
        cells.push(sort_header(
            ArchiveSortKey::Packed,
            i18n.t("arc_col_packed"),
            Length::Fixed(92.0),
            Horizontal::Right,
        ));
    }
    if cols.ratio {
        cells.push(sort_header(
            ArchiveSortKey::Ratio,
            i18n.t("arc_col_ratio"),
            Length::Fixed(64.0),
            Horizontal::Right,
        ));
    }
    if cols.modified {
        cells.push(sort_header(
            ArchiveSortKey::Modified,
            i18n.t("arc_col_modified"),
            Length::Fixed(138.0),
            Horizontal::Right,
        ));
    }
    if cols.method {
        cells.push(sort_header(
            ArchiveSortKey::Method,
            i18n.t("arc_col_method"),
            Length::Fixed(96.0),
            Horizontal::Left,
        ));
    }
    if cols.crc32 {
        cells.push(sort_header(
            ArchiveSortKey::Crc32,
            i18n.t("arc_col_crc32"),
            Length::Fixed(86.0),
            Horizontal::Right,
        ));
    }

    if i18n.is_rtl() {
        cells.reverse();
    }

    container(row(cells).spacing(0).align_y(Vertical::Center))
        .width(Length::Fill)
        .height(Length::Fixed(ARCHIVE_HEADER_HEIGHT))
        .style(move |_t| container::Style {
            background: Some(Background::Color(theme.tab_strip_bg)),
            border: Border {
                color: theme.border,
                width: 1.0,
                radius: 0.0.into(),
            },
            ..Default::default()
        })
        .into()
}

fn sort_chevron<'a>(ascending: bool, color: Color) -> Element<'a, Message> {
    let icon = icons::icon(icons::CHEVRON_DOWN, 11.0, color);
    if ascending {
        icon.rotation(Rotation::Floating(Radians(std::f32::consts::PI)))
            .into()
    } else {
        icon.into()
    }
}

#[allow(clippy::too_many_arguments)]
fn view_virtual_rows<'a>(
    tab_id: TabId,
    index: &'a ArchiveIndex,
    astate: &'a ArchiveTabState,
    cols: ArchiveColumnVisibility,
    win: ArchiveVirtualWindow,
    viewport_w: f32,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let fixed_used_w = (if cols.size { 92.0 } else { 0.0 })
        + (if cols.packed { 92.0 } else { 0.0 })
        + (if cols.ratio { 64.0 } else { 0.0 })
        + (if cols.modified { 138.0 } else { 0.0 })
        + (if cols.method { 96.0 } else { 0.0 })
        + (if cols.crc32 { 86.0 } else { 0.0 });
    let name_w = (viewport_w - fixed_used_w - 60.0).max(120.0);
    let max_name_chars = ((name_w / 7.2).floor() as usize).clamp(12, 140);

    let mut stack_items: Vec<Element<'a, Message>> =
        Vec::with_capacity((win.visible_end - win.visible_start) + 2);
    if win.top_spacer_h > 0.5 {
        stack_items.push(Space::with_height(Length::Fixed(win.top_spacer_h)).into());
    }

    let sel_bg = with_alpha(theme.accent, 0.20);
    let zebra_bg = with_alpha(theme.tab_active_bg, 0.35);
    let is_solid_archive = index.stats().is_solid;

    for row_idx in win.visible_start..win.visible_end {
        let entry_id = astate.visible_ids[row_idx];
        let is_dir = index.is_dir(entry_id);
        let is_encrypted = index.is_encrypted(entry_id);
        let is_unsafe = index.is_unsafe(entry_id);
        let is_selected = astate.selected_ids.contains(&entry_id);
        let is_active = astate.active_entry_id == Some(entry_id);
        let zebra = row_idx % 2 == 1;

        let name_raw = index.name_of(entry_id);
        let full_path = index.path_of(entry_id);
        let shown_name = truncate_filename_preserve_ext(name_raw, max_name_chars);
        let icon_bytes = archive_entry_icon(is_dir, index.container_of(entry_id));
        let icon_color = if is_unsafe {
            theme.danger
        } else if is_dir {
            theme.accent
        } else {
            theme.text_muted
        };

        let mut name_parts: Vec<Element<'a, Message>> = vec![
            icons::icon(icon_bytes, 14.0, icon_color).into(),
            ui_text(ltr_isolate(&shown_name))
                .size(12)
                .wrapping(text::Wrapping::None)
                .color(if is_unsafe {
                    theme.danger
                } else {
                    theme.text_primary
                })
                .into(),
        ];
        if is_encrypted {
            name_parts.push(icons::icon(icons::LOCK, 11.0, theme.text_muted).into());
        }
        if is_unsafe {
            name_parts.push(icons::icon(icons::ALERT, 11.0, theme.danger).into());
        }
        if i18n.is_rtl() {
            name_parts.reverse();
        }
        let name_cell = container(row(name_parts).spacing(6).align_y(Vertical::Center))
            .width(Length::Fill)
            .height(Length::Fixed(ARCHIVE_ROW_HEIGHT))
            .align_x(if i18n.is_rtl() {
                Horizontal::Right
            } else {
                Horizontal::Left
            })
            .align_y(Vertical::Center)
            .padding([0, 8])
            .clip(true);

        let mut row_cells: Vec<Element<'a, Message>> = vec![name_cell.into()];

        let size_opt = index.size_of(entry_id);
        let packed_opt = index.packed_of(entry_id);

        if cols.size {
            let txt = if is_dir {
                String::new()
            } else {
                size_opt
                    .map(format_file_size)
                    .unwrap_or_else(|| i18n.t("arc_unknown").to_string())
            };
            row_cells.push(metric_cell(txt, 92.0, Horizontal::Right, theme));
        }
        if cols.packed {
            let txt = if is_dir {
                String::new()
            } else if is_solid_archive {
                i18n.t("arc_unknown").to_string()
            } else {
                packed_opt
                    .map(format_file_size)
                    .unwrap_or_else(|| i18n.t("arc_unknown").to_string())
            };
            row_cells.push(metric_cell(txt, 92.0, Horizontal::Right, theme));
        }
        if cols.ratio {
            let txt = if is_dir {
                String::new()
            } else if is_solid_archive {
                i18n.t("arc_unknown").to_string()
            } else {
                match (size_opt, packed_opt) {
                    (Some(s), Some(p)) => {
                        format_ratio_pct(s, p).unwrap_or_else(|| i18n.t("arc_unknown").to_string())
                    }
                    _ => i18n.t("arc_unknown").to_string(),
                }
            };
            row_cells.push(metric_cell(txt, 64.0, Horizontal::Right, theme));
        }
        if cols.modified {
            let txt = index.modified_of(entry_id).unwrap_or("").to_string();
            row_cells.push(metric_cell(txt, 138.0, Horizontal::Right, theme));
        }
        if cols.method {
            let txt = index.method_of(entry_id).unwrap_or("").to_string();
            row_cells.push(metric_cell(txt, 96.0, Horizontal::Left, theme));
        }
        if cols.crc32 {
            let txt = index
                .crc32_of(entry_id)
                .map(format_crc32)
                .unwrap_or_default();
            row_cells.push(metric_cell(txt, 86.0, Horizontal::Right, theme));
        }

        if i18n.is_rtl() {
            row_cells.reverse();
        }

        let bg = if is_selected {
            Some(Background::Color(sel_bg))
        } else if zebra {
            Some(Background::Color(zebra_bg))
        } else {
            None
        };
        let border = Border {
            color: if is_active {
                with_alpha(theme.accent, 0.7)
            } else {
                Color::TRANSPARENT
            },
            width: if is_active { 1.0 } else { 0.0 },
            radius: 0.0.into(),
        };

        let row_btn = button(row(row_cells).spacing(0).align_y(Vertical::Center))
            .width(Length::Fill)
            .height(Length::Fixed(ARCHIVE_ROW_HEIGHT))
            .padding(0)
            .style(move |_t, status| {
                let b = match status {
                    button::Status::Hovered if !is_selected => {
                        Some(Background::Color(with_alpha(theme.text_primary, 0.06)))
                    }
                    _ => bg,
                };
                button::Style {
                    background: b,
                    text_color: theme.text_primary,
                    border,
                    shadow: Shadow::default(),
                }
            })
            .on_press(Message::ArchiveRowClick(entry_id));

        let tip_text = if is_unsafe {
            format!("{} - {}", ltr_isolate(full_path), i18n.t("arc_unsafe_path"))
        } else {
            ltr_isolate(full_path)
        };
        let tip_card = container(
            ui_text(tip_text)
                .size(11)
                .wrapping(text::Wrapping::None)
                .color(theme.text_primary),
        )
        .padding([4, 8])
        .style(move |_t| container::Style {
            background: Some(Background::Color(theme.tab_active_bg)),
            border: Border {
                color: theme.border,
                width: 1.0,
                radius: 6.0.into(),
            },
            shadow: Shadow {
                color: with_alpha(rgb8(0, 0, 0), 0.45),
                offset: iced::Vector::new(0.0, 3.0),
                blur_radius: 10.0,
            },
            text_color: Some(theme.text_primary),
        });

        stack_items.push(
            tooltip(row_btn, tip_card, tooltip::Position::FollowCursor)
                .gap(8.0)
                .into(),
        );
    }

    if win.bottom_spacer_h > 0.5 {
        stack_items.push(Space::with_height(Length::Fixed(win.bottom_spacer_h)).into());
    }

    container(
        scrollable(column(stack_items).spacing(0).width(Length::Fill))
            .id(archive_scroll_id(tab_id))
            .on_scroll(|vp| Message::ArchiveScrolled(vp.absolute_offset().y, vp.bounds().height))
            .width(Length::Fill)
            .height(Length::Fill),
    )
    .width(Length::Fill)
    .height(Length::Fill)
    .style(move |_t| theme.surface_style())
    .into()
}

fn metric_cell<'a>(
    txt: String,
    width: f32,
    align: Horizontal,
    theme: ViewerTheme,
) -> Element<'a, Message> {
    container(
        ui_text(ltr_isolate(&txt))
            .size(11)
            .wrapping(text::Wrapping::None)
            .color(theme.text_muted),
    )
    .width(Length::Fixed(width))
    .height(Length::Fixed(ARCHIVE_ROW_HEIGHT))
    .align_x(align)
    .align_y(Vertical::Center)
    .padding([0, 8])
    .clip(true)
    .into()
}

fn view_columns_menu_overlay<'a>(
    cols: ArchiveColumnVisibility,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let toggle_item = |lbl: &'a str, on: bool, msg: Message| -> Element<'a, Message> {
        let marker = if on { "[x]" } else { "[ ]" };
        button(
            row![
                ui_text(marker)
                    .size(11)
                    .wrapping(text::Wrapping::None)
                    .color(if on { theme.accent } else { theme.text_muted }),
                ui_text(lbl)
                    .size(11)
                    .wrapping(text::Wrapping::None)
                    .color(theme.text_primary),
            ]
            .spacing(8)
            .align_y(Vertical::Center),
        )
        .width(Length::Fill)
        .padding([5, 10])
        .style(move |_t, status| theme.icon_button_style(on, false, status))
        .on_press(msg)
        .into()
    };

    let card = container(
        column![
            toggle_item(
                i18n.t("arc_col_size"),
                cols.size,
                Message::ArchiveToggleColumn(ArchiveSortKey::Size),
            ),
            toggle_item(
                i18n.t("arc_col_packed"),
                cols.packed,
                Message::ArchiveToggleColumn(ArchiveSortKey::Packed),
            ),
            toggle_item(
                i18n.t("arc_col_ratio"),
                cols.ratio,
                Message::ArchiveToggleColumn(ArchiveSortKey::Ratio),
            ),
            toggle_item(
                i18n.t("arc_col_modified"),
                cols.modified,
                Message::ArchiveToggleColumn(ArchiveSortKey::Modified),
            ),
            toggle_item(
                i18n.t("arc_col_method"),
                cols.method,
                Message::ArchiveToggleColumn(ArchiveSortKey::Method),
            ),
            toggle_item(
                i18n.t("arc_col_crc32"),
                cols.crc32,
                Message::ArchiveToggleColumn(ArchiveSortKey::Crc32),
            ),
        ]
        .spacing(2)
        .padding(6),
    )
    .width(Length::Fixed(180.0))
    .style(move |_t| container::Style {
        background: Some(Background::Color(theme.tab_active_bg)),
        border: Border {
            color: theme.border,
            width: 1.0,
            radius: 8.0.into(),
        },
        shadow: Shadow {
            color: with_alpha(rgb8(0, 0, 0), 0.45),
            offset: iced::Vector::new(0.0, 4.0),
            blur_radius: 14.0,
        },
        text_color: Some(theme.text_primary),
    });

    container(card)
        .width(Length::Fill)
        .height(Length::Fill)
        .align_x(if i18n.is_rtl() {
            Horizontal::Left
        } else {
            Horizontal::Right
        })
        .align_y(Vertical::Top)
        .padding(Padding {
            top: 32.0,
            right: 10.0,
            bottom: 0.0,
            left: 10.0,
        })
        .into()
}

fn view_more_menu_overlay<'a>(
    astate: &'a ArchiveTabState,
    can_up: bool,
    can_peek: bool,
    can_extract_selected: bool,
    can_extract_all: bool,
    theme: ViewerTheme,
    i18n: &'a I18n,
) -> Element<'a, Message> {
    let menu_item =
        |icon_bytes: &'static [u8], lbl: &'a str, enabled: bool, msg: Message| -> Element<'a, Message> {
            let fg = if enabled {
                theme.text_primary
            } else {
                with_alpha(theme.text_muted, 0.45)
            };
            let btn = button(
                row![
                    icons::icon(icon_bytes, 13.0, fg),
                    ui_text(lbl)
                        .size(11)
                        .wrapping(text::Wrapping::None)
                        .color(fg),
                ]
                .spacing(8)
                .align_y(Vertical::Center),
            )
            .width(Length::Fill)
            .padding([6, 10])
            .style(move |_t, status| theme.icon_button_style(false, false, status));
            if enabled {
                btn.on_press(msg).into()
            } else {
                btn.into()
            }
        };

    let mode_label = if astate.flat_mode {
        i18n.t("arc_tree_view")
    } else {
        i18n.t("arc_flat_view")
    };
    let mode_icon = if astate.flat_mode {
        icons::TREE
    } else {
        icons::LIST_FLAT
    };

    let card = container(
        column![
            menu_item(icons::FOLDER_UP, i18n.t("arc_up"), can_up, Message::ArchiveNavigateUp),
            menu_item(mode_icon, mode_label, true, Message::ArchiveToggleFlatMode),
            menu_item(
                icons::PEEK,
                i18n.t("arc_peek_in_tab"),
                can_peek,
                Message::ArchivePeekActive,
            ),
            menu_item(
                icons::EXTRACT,
                i18n.t("arc_extract_selected"),
                can_extract_selected,
                Message::ArchiveExtractSelected,
            ),
            menu_item(
                icons::EXTRACT,
                i18n.t("arc_extract_all"),
                can_extract_all,
                Message::ArchiveExtractAll,
            ),
            menu_item(
                icons::SLIDERS,
                i18n.t("arc_columns"),
                true,
                Message::ArchiveToggleColumnsMenu,
            ),
        ]
        .spacing(2)
        .padding(6),
    )
    .width(Length::Fixed(210.0))
    .style(move |_t| container::Style {
        background: Some(Background::Color(theme.tab_active_bg)),
        border: Border {
            color: theme.border,
            width: 1.0,
            radius: 8.0.into(),
        },
        shadow: Shadow {
            color: with_alpha(rgb8(0, 0, 0), 0.45),
            offset: iced::Vector::new(0.0, 4.0),
            blur_radius: 14.0,
        },
        text_color: Some(theme.text_primary),
    });

    container(card)
        .width(Length::Fill)
        .height(Length::Fill)
        .align_x(if i18n.is_rtl() {
            Horizontal::Left
        } else {
            Horizontal::Right
        })
        .align_y(Vertical::Top)
        .padding(Padding {
            top: 4.0,
            right: 10.0,
            bottom: 0.0,
            left: 10.0,
        })
        .into()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn virtual_window_handles_zero_mid_and_1m_entries_without_f32_overflow() {
        let z = compute_archive_virtual_window(0, ARCHIVE_ROW_HEIGHT, 0.0, 720.0, 0, 6);
        assert_eq!(z.visible_start, 0);
        assert_eq!(z.visible_end, 0);
        assert!(!z.needs_segmentation);

        let mid = compute_archive_virtual_window(10_000, ARCHIVE_ROW_HEIGHT, 150_000.0, 720.0, 0, 6);
        assert!(!mid.needs_segmentation);
        assert!(mid.visible_start >= 4_990 && mid.visible_start <= 5_000);
        assert!(mid.visible_end - mid.visible_start <= 40);
        assert!((mid.top_spacer_h + (mid.visible_end - mid.visible_start) as f32 * ARCHIVE_ROW_HEIGHT + mid.bottom_spacer_h - 300_000.0).abs() < 1.0);

        // 1,000,000 entries stay strictly segmented under 1,000,000 px so f32 stays exact
        let million = compute_archive_virtual_window(
            1_000_000,
            ARCHIVE_ROW_HEIGHT,
            450_000.0,
            720.0,
            500_000,
            6,
        );
        assert!(million.needs_segmentation);
        assert_eq!(million.segment_start, 500_000);
        assert_eq!(million.segment_end, 530_000);
        assert!(million.visible_start >= 514_990 && million.visible_start <= 515_000);
        assert!(million.visible_end - million.visible_start <= 40);
        let seg_h = million.top_spacer_h
            + (million.visible_end - million.visible_start) as f32 * ARCHIVE_ROW_HEIGHT
            + million.bottom_spacer_h;
        assert!(seg_h <= 1_000_000.0, "segment height {seg_h} exceeded 1M px");

        // Clamped past end
        let tail = compute_archive_virtual_window(
            1_000_000,
            ARCHIVE_ROW_HEIGHT,
            900_000.0,
            720.0,
            999_999,
            6,
        );
        assert_eq!(tail.segment_start, 970_000);
        assert_eq!(tail.segment_end, 1_000_000);
    }

    #[test]
    fn preserves_extension_and_collapses_breadcrumbs_safely() {
        let trunc = truncate_filename_preserve_ext("very_long_production_render_final_v12.exr", 20);
        assert!(trunc.ends_with(".exr"), "expected .exr preserved: {trunc}");
        assert!(trunc.chars().count() <= 20, "too long: {trunc}");

        let cjk = truncate_filename_preserve_ext("测试归档文件非常长的名称_01.png", 14);
        assert!(cjk.ends_with(".png"), "expected .png preserved: {cjk}");
        assert!(cjk.chars().count() <= 14, "too long: {cjk}");

        let segs = breadcrumb_segments("assets/textures/hero/4k/diffuse");
        assert_eq!(segs.len(), 5);
        let collapsed = collapse_breadcrumb_segments(&segs, 2);
        assert_eq!(collapsed[0], BreadcrumbItem::Root);
        assert_eq!(collapsed[1], BreadcrumbItem::Ellipsis);
        assert_eq!(collapsed.len(), 4);
    }

    #[test]
    fn responsive_columns_prioritize_name_on_narrow_widths() {
        let all_on = ArchiveColumnVisibility {
            size: true,
            packed: true,
            ratio: true,
            modified: true,
            method: true,
            crc32: true,
        };
        let wide = effective_archive_columns(all_on, 1280.0);
        assert!(wide.size && wide.packed && wide.ratio && wide.modified && wide.method && wide.crc32);

        let narrow = effective_archive_columns(all_on, 500.0);
        assert!(narrow.size);
        assert!(!narrow.modified && !narrow.packed && !narrow.ratio && !narrow.method && !narrow.crc32);
    }
}
