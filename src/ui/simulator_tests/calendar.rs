//! Calendar grid and event form scenarios. Each one mirrors the named native
//! scenario in `scripts/e2e.py`.
use super::*;
use serde_json::Value::Null;

const QUIET: &str = "calendar_grid.by_title.A quiet start";
const OUTSIDE: &str = "calendar_grid.by_title.A little time outside";

async fn open_day(h: &mut Harness) {
    h.key("ctrl+2").await;
    h.expect("tab", "Calendar").await;
    h.expect("events", 5).await;
    h.key("d").await;
    h.expect("calendar_grid.view", "Day").await;
}

/// The height of an hour, from two of the gutter's labels.
fn hour(h: &mut Harness) -> f32 {
    h.text_center("12:00").y - h.text_center("11:00").y
}

fn when(h: &Harness, path: &str) -> String {
    let state = h.state();
    let mut value = &state;
    for part in path.split('.') {
        value = &value[part];
    }
    value["when"].as_str().unwrap_or_default().to_owned()
}

/// `test_calendar_views_switch_with_menu_and_keys`
async fn calendar_views_switch_with_menu_and_keys() {
    let mut h = Harness::start().await;
    h.key("ctrl+2").await;
    h.expect("calendar_grid.view", "Week").await;
    h.key("d").await;
    h.expect("calendar_grid.view", "Day").await;
    h.key("a").await;
    h.expect("calendar_grid.view", "Schedule").await;
    // M stays Move, so it neither switches views nor opens a dialog here.
    h.key("m").await;
    h.expect("calendar_grid.view", "Schedule").await;
    h.expect("dialog", Null).await;
    h.click_text("Schedule").await;
    h.click_text("Month").await;
    h.expect("calendar_grid.view", "Month").await;
    h.key("w").await;
    h.expect("calendar_grid.view", "Week").await;
    h.close().await;
}

/// `test_calendar_double_click_creates_through_the_editor`
async fn double_click_creates_an_event_through_the_editor() {
    let mut h = Harness::start().await;
    open_day(&mut h).await;
    let label = h.text_center("16:00");
    let quarter = hour(&mut h) / 4.;
    h.double_click_at(label.x + 400., label.y + quarter).await;
    h.expect("dialog", "Event").await;
    h.expect("event_form.all_day", false).await;
    h.expect("event_form.start_time", "16:00").await;
    h.expect("event_form.end_time", "17:00").await;
    h.expect("focused_input", "event-title").await;
    h.type_text("Simulated walk").await;
    h.expect("event_form.title", "Simulated walk").await;
    h.click_text("Save event").await;
    h.expect("dialog", Null).await;
    h.expect("events", 6).await;
    h.expect_contains("calendar_grid.by_title.Simulated walk.when", "16:00-17:00")
        .await;
    h.close().await;
}

/// `test_calendar_read_only_event`
async fn read_only_event_opens_the_read_only_form() {
    let mut h = Harness::start().await;
    open_day(&mut h).await;
    h.set_calendar_access(
        "preview-home-calendar",
        crate::model::CalendarAccess::READ_ONLY,
    );
    h.expect(&format!("{OUTSIDE}.locked"), true).await;
    let entry = h.text_center("A little time outside");
    h.double_click_at(entry.x, entry.y).await;
    h.expect("dialog", "Event").await;
    h.expect("event_form.read_only", true).await;
    h.expect("event_access.update", false).await;
    let _ = h.text_center("Read-only calendar");
    h.key("Escape").await;
    h.expect("dialog", Null).await;
    h.close().await;
}

/// `test_calendar_drag_reschedules_with_pending_projection`
async fn dragging_a_movable_event_admits_the_move() {
    let mut h = Harness::start().await;
    open_day(&mut h).await;
    let before = when(&h, QUIET);
    // Below the title, clear of the top edge that resizes instead.
    let entry = h.text_center("A quiet start");
    let step = hour(&mut h);
    let grab = entry.y + 8.;
    h.drag((entry.x, grab), (entry.x, grab + 2. * step)).await;
    h.expect_that(&format!("{QUIET}.when"), |value| {
        value.as_str().is_some_and(|when| when != before)
    })
    .await;
    h.expect("dialog", Null).await;
    h.expect("events", 5).await;
    let start_hour = |when: &str| -> u32 {
        when.split(' ')
            .nth(1)
            .and_then(|time| time.get(..2))
            .and_then(|hour| hour.parse().ok())
            .unwrap_or_default()
    };
    let moved = when(&h, QUIET);
    assert_eq!(
        start_hour(&moved),
        start_hour(&before) + 2,
        "moved to {moved}"
    );
    // Still 45 minutes long, starting on the hour.
    assert!(moved.contains(":00-") && moved.ends_with(":45"), "{moved}");
    h.close().await;
}

/// `test_calendar_read_only_drag_is_refused`
async fn dragging_a_read_only_event_does_nothing() {
    let mut h = Harness::start().await;
    open_day(&mut h).await;
    h.set_calendar_access(
        "preview-home-calendar",
        crate::model::CalendarAccess::READ_ONLY,
    );
    h.expect(&format!("{OUTSIDE}.movable"), false).await;
    let before = when(&h, OUTSIDE);
    let entry = h.text_center("A little time outside");
    let step = hour(&mut h);
    let grab = entry.y + 8.;
    h.drag((entry.x, grab), (entry.x, grab + 2. * step)).await;
    h.expect("calendar_actions", serde_json::json!([])).await;
    assert_eq!(when(&h, OUTSIDE), before);
    h.expect("dialog", Null).await;
    h.close().await;
}

/// `test_calendar_delete_key_removes_the_selected_event`
async fn delete_key_removes_the_selected_event() {
    let mut h = Harness::start().await;
    open_day(&mut h).await;
    let entry = h.text_center("A quiet start");
    h.click_at(entry.x, entry.y).await;
    h.expect("calendar_grid.selected.title", "A quiet start")
        .await;
    // Escape and N keep it; nothing is admitted.
    for cancel in ["Escape", "n"] {
        h.key("Delete").await;
        h.expect("dialog", "DeleteEvent").await;
        let _ = h.text_center("Keep event");
        h.key(cancel).await;
        h.expect("dialog", Null).await;
        h.expect("events", 5).await;
        h.expect("calendar_actions", serde_json::json!([])).await;
    }
    // The real button confirms.
    h.key("Delete").await;
    h.expect("dialog", "DeleteEvent").await;
    h.click_text("Delete event").await;
    h.expect("dialog", Null).await;
    h.expect("events", 4).await;
    h.expect(QUIET, Null).await;
    h.expect(&format!("{OUTSIDE}.title"), "A little time outside")
        .await;
    h.close().await;
}

scenarios!(
    calendar_views_switch_with_menu_and_keys,
    double_click_creates_an_event_through_the_editor,
    read_only_event_opens_the_read_only_form,
    dragging_a_movable_event_admits_the_move,
    dragging_a_read_only_event_does_nothing,
    delete_key_removes_the_selected_event,
);
