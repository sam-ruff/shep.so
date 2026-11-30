//! Calendar scenarios run with icedwright on the fixture workspace, on a virtual
//! clock. The demo engine has no network; see `docs/agents/icedwright.md`.
//! Shep loads its own fonts, so run these with `cargo nextest run`.
#![cfg(feature = "test-support")]

use std::time::{Duration, SystemTime};

use icedwright::HarnessBuilder;
use icedwright::prelude::*;

/// Reports which step a hung or failed scenario reached.
macro_rules! step {
    ($e:expr) => {{
        eprintln!("step at line {}", line!());
        $e
    }};
}

/// 2026-03-10T10:00:00Z, a Tuesday.
fn tuesday() -> SystemTime {
    SystemTime::UNIX_EPOCH + Duration::from_secs(1_773_136_800)
}

/// The fixture's events start on the real date, so their tests start there.
fn today() -> SystemTime {
    SystemTime::now()
}

/// The fixture app at the native harness's standard size.
fn shep(start: SystemTime) -> HarnessBuilder<impl TestProgram> {
    Harness::builder(shep::ui::fixture_program())
        .size((1440., 920.))
        .wall_clock_start(start)
}

/// The demo engine needs more than the default test thread stack, as in the
/// iced_test simulator harness.
fn run(scenario: fn() -> icedwright::Result) -> icedwright::Result {
    std::thread::Builder::new()
        .stack_size(8 << 20)
        .spawn(scenario)
        .map_err(icedwright::Error::other)?
        .join()
        .unwrap_or_else(|panic| std::panic::resume_unwind(panic))
}

/// Waits for something the demo engine delivers from its own threads, which
/// virtual time cannot hurry, with a real-time deadline that holds under load.
fn engine_shows<P: TestProgram>(h: &mut Harness<P>, text: &str) -> icedwright::Result {
    let deadline = std::time::Instant::now() + Duration::from_secs(30);
    loop {
        h.settle()?;
        if h.get_by_text(text).count()? > 0 {
            return Ok(());
        }
        if std::time::Instant::now() > deadline {
            return Err(icedwright::Error::other(std::io::Error::other(format!(
                "the demo engine never showed {text:?}"
            ))));
        }
        std::thread::yield_now();
    }
}

fn open_calendar<P: TestProgram>(h: &mut Harness<P>) -> icedwright::Result {
    step!(h.keyboard().press(chord!(Control + 2)))?;
    step!(expect(h.get_by_role(role::Button).name("New event")).to_be_visible())?;
    // The fixture workspace has loaded once its calendars are listed.
    step!(engine_shows(h, "Studio calendar"))?;
    Ok(())
}

#[test]
#[ignore = "needs a process per test: cargo nextest run --run-ignored all"]
fn the_virtual_clock_drives_today_and_the_views() -> icedwright::Result {
    run(|| {
        let mut h = shep(tuesday()).build()?;
        open_calendar(&mut h)?;
        // The calendar starts on today by the virtual wall clock.
        step!(expect(h.get_by_text("9 - 15 Mar 2026")).to_be_visible())?;
        step!(h.keyboard().press(chord!(D)))?;
        step!(expect(h.get_by_text("Tuesday 10 March 2026")).to_be_visible())?;
        step!(h.keyboard().press(chord!(PageDown)))?;
        step!(expect(h.get_by_text("Wednesday 11 March 2026")).to_be_visible())?;
        step!(h.keyboard().press(chord!(T)))?;
        step!(expect(h.get_by_text("Tuesday 10 March 2026")).to_be_visible())?;
        step!(h.keyboard().press(chord!(A)))?;
        step!(expect(h.get_by_text("March 2026")).to_be_visible())?;
        // M stays Move, so it does not switch to the month.
        step!(h.keyboard().press(chord!(M)))?;
        step!(expect(h.get_by_text("March 2026")).to_be_visible())?;
        step!(h.keyboard().press(chord!(W)))?;
        step!(expect(h.get_by_text("9 - 15 Mar 2026")).to_be_visible())?;
        h.finish()
    })
}

#[test]
#[ignore = "needs a process per test: cargo nextest run --run-ignored all"]
fn the_calendar_list_names_each_calendar() -> icedwright::Result {
    run(|| {
        let mut h = shep(today()).build()?;
        open_calendar(&mut h)?;
        let list = h.get_by_role(role::List).name("Your calendars");
        expect(list.get_by_role(role::ListItem)).to_have_count(2)?;
        expect(h.get_by_role(role::ListItem).name("Studio calendar")).to_be_visible()?;
        expect(h.get_by_role(role::ListItem).name("Home calendar")).to_be_visible()?;
        expect(h.get_by_role(role::Button).name("Refresh calendar")).to_be_visible()?;
        expect(h.get_by_role(role::Button).name("Connect a calendar")).to_be_visible()?;
        h.finish()
    })
}

#[test]
#[ignore = "needs a process per test: cargo nextest run --run-ignored all"]
fn new_event_saves_through_the_editor_and_is_admitted() -> icedwright::Result {
    run(|| {
        let mut h = shep(today()).build()?;
        open_calendar(&mut h)?;
        step!(h.get_by_role(role::Button).name("New event").click())?;
        step!(expect(h.get_by_role(role::ComboBox).name("Calendar")).to_be_visible())?;
        step!(
            h.get_by_placeholder("Event title")
                .into_role::<role::TextBox>()
                .fill("Lunch with Sam")
        )?;
        step!(h.get_by_role(role::Button).name("Save event").click())?;
        step!(
            expect(h.get_by_role(role::Button).name("Save event"))
                .not()
                .to_be_visible()
        )?;
        // Admitted to the journal and drawn at once, in the Schedule's list.
        step!(h.keyboard().press(chord!(A)))?;
        step!(expect(h.get_by_text("Lunch with Sam")).to_be_visible())?;
        h.finish()
    })
}

#[test]
#[ignore = "needs a process per test: cargo nextest run --run-ignored all"]
fn a_read_only_event_opens_without_save() -> icedwright::Result {
    run(|| {
        let mut h = shep(today()).build()?;
        // Disconnecting Google keeps cached events, read-only.
        step!(h.keyboard().press(chord!(Control + ",")))?;
        step!(h.get_by_text("Calendars").click())?;
        step!(engine_shows(&mut h, "Disconnect…"))?;
        step!(h.get_by_text("Disconnect…").click())?;
        step!(h.get_by_text("Disconnect this device").click())?;
        step!(engine_shows(
            &mut h,
            "Google disconnected. Cached calendars and existing backups were kept."
        ))?;
        // Back to the calendar through the sidebar.
        step!(h.get_by_text("Calendar").click())?;
        step!(expect(h.get_by_role(role::Button).name("New event")).to_be_visible())?;
        step!(engine_shows(&mut h, "Read-only"))?;
        step!(engine_shows(&mut h, "A quiet start"))?;
        // Today's first event, opened from the keyboard.
        step!(h.keyboard().press(chord!(T)))?;
        step!(h.keyboard().press(chord!(Alt + ArrowDown)))?;
        step!(h.keyboard().press(chord!(Enter)))?;
        step!(expect(h.get_by_text("Read-only calendar")).to_be_visible())?;
        step!(expect(h.get_by_role(role::Button).name("Close")).to_be_visible())?;
        step!(
            expect(h.get_by_role(role::Button).name("Save event"))
                .not()
                .to_be_visible()
        )?;
        h.finish()
    })
}

#[test]
#[ignore = "needs a process per test: cargo nextest run --run-ignored all"]
fn keyboard_delete_is_admitted() -> icedwright::Result {
    run(|| {
        let mut h = shep(today()).build()?;
        open_calendar(&mut h)?;
        step!(h.keyboard().press(chord!(A)))?;
        step!(engine_shows(&mut h, "A quiet start"))?;
        step!(h.keyboard().press(chord!(T)))?;
        step!(h.keyboard().press(chord!(Alt + ArrowDown)))?;
        // Escape and N keep the event.
        for cancel in [chord!(Escape), chord!(N)] {
            step!(h.keyboard().press(chord!(Delete)))?;
            step!(expect(h.get_by_role(role::Button).name("Keep event")).to_be_visible())?;
            step!(h.keyboard().press(cancel))?;
            step!(
                expect(h.get_by_role(role::Button).name("Keep event"))
                    .not()
                    .to_be_visible()
            )?;
            step!(expect(h.get_by_text("A quiet start")).to_be_visible())?;
        }
        // Enter confirms.
        step!(h.keyboard().press(chord!(Delete)))?;
        step!(expect(h.get_by_role(role::Button).name("Keep event")).to_be_visible())?;
        step!(h.keyboard().press(chord!(Enter)))?;
        step!(expect(h.get_by_text("A quiet start")).not().to_be_visible())?;
        step!(expect(h.get_by_text("A little time outside")).to_be_visible())?;
        h.finish()
    })
}

/// A fixture event's span today, as the Schedule lists it in local time.
fn span(utc_hour: u32) -> String {
    use chrono::Local;
    let start = Local::now()
        .date_naive()
        .and_hms_opt(utc_hour, 0, 0)
        .expect("a valid hour")
        .and_utc()
        .with_timezone(&Local);
    let end = start + chrono::Duration::minutes(45);
    format!("{} - {}", start.format("%H:%M"), end.format("%H:%M"))
}

/// A property iced-cube reports on the entry for `title`, such as `movable`.
fn prop<P: TestProgram>(
    h: &mut Harness<P>,
    title: &str,
    key: &str,
) -> icedwright::Result<Option<String>> {
    let resolved = h.locate(entry(title)).resolve()?;
    Ok(resolved
        .node()
        .and_then(|node| node.props.get(key).cloned()))
}

/// The calendar grid's own entry for `title`, from iced-cube's annotations.
fn entry(title: &str) -> Locator<role::Button> {
    get_by_role(role::Button).name(title)
}

#[test]
#[ignore = "needs a process per test: cargo nextest run --run-ignored all"]
fn dragging_an_entry_admits_the_move() -> icedwright::Result {
    run(|| {
        let mut h = shep(today()).build()?;
        open_calendar(&mut h)?;
        step!(engine_shows(&mut h, "A quiet start"))?;
        // The Studio calendar's colour, and nothing stopping a move.
        assert_eq!(
            prop(&mut h, "A quiet start", "colour")?.as_deref(),
            Some("#2563eb")
        );
        assert_eq!(prop(&mut h, "A quiet start", "movable")?, None);
        // Dropped on the 13:00 event, it keeps its length and starts there.
        step!(
            h.locate(entry("A quiet start"))
                .drag_to(entry("A little time outside"))
        )?;
        // The Schedule lists both at 13:00 once the move is admitted.
        step!(h.keyboard().press(chord!(A)))?;
        step!(expect(h.get_by_text(span(13))).to_have_count(2))?;
        step!(expect(h.get_by_text(span(9))).not().to_be_visible())?;
        step!(
            expect(h.get_by_role(role::Button).name("Save event"))
                .not()
                .to_be_visible()
        )?;
        h.finish()
    })
}

#[test]
#[ignore = "needs a process per test: cargo nextest run --run-ignored all"]
fn read_only_entries_refuse_drags_and_open_read_only() -> icedwright::Result {
    run(|| {
        let mut h = shep(today()).build()?;
        step!(h.keyboard().press(chord!(Control + ",")))?;
        step!(h.get_by_text("Calendars").click())?;
        step!(engine_shows(&mut h, "Disconnect…"))?;
        step!(h.get_by_text("Disconnect…").click())?;
        step!(h.get_by_text("Disconnect this device").click())?;
        step!(engine_shows(
            &mut h,
            "Google disconnected. Cached calendars and existing backups were kept."
        ))?;
        step!(h.get_by_text("Calendar").click())?;
        step!(engine_shows(&mut h, "Read-only"))?;
        step!(engine_shows(&mut h, "A quiet start"))?;
        for key in ["movable", "removable"] {
            assert_eq!(
                prop(&mut h, "A quiet start", key)?.as_deref(),
                Some("false")
            );
        }
        step!(
            h.locate(entry("A quiet start"))
                .drag_to(entry("A little time outside"))
        )?;
        step!(h.keyboard().press(chord!(A)))?;
        step!(expect(h.get_by_text(span(9))).to_be_visible())?;
        step!(h.locate(entry("A quiet start")).dblclick())?;
        step!(expect(h.get_by_text("Read-only calendar")).to_be_visible())?;
        step!(
            expect(h.get_by_role(role::Button).name("Save event"))
                .not()
                .to_be_visible()
        )?;
        h.finish()
    })
}

#[test]
#[ignore = "needs a process per test: cargo nextest run --run-ignored all"]
fn a_selected_entry_is_deleted_from_the_grid() -> icedwright::Result {
    run(|| {
        let mut h = shep(today()).build()?;
        open_calendar(&mut h)?;
        step!(engine_shows(&mut h, "A quiet start"))?;
        step!(h.locate(entry("A quiet start")).click())?;
        step!(h.keyboard().press(chord!(Delete)))?;
        // The confirmation names the event; its own button deletes it.
        step!(expect(h.get_by_role(role::Button).name("Keep event")).to_be_visible())?;
        step!(h.get_by_role(role::Button).name("Delete event").click())?;
        step!(
            expect(h.locate(entry("A quiet start")))
                .not()
                .to_be_visible()
        )?;
        step!(expect(h.locate(entry("A little time outside"))).to_be_visible())?;
        h.finish()
    })
}

#[test]
#[ignore = "needs a process per test: cargo nextest run --run-ignored all"]
fn double_clicking_an_entry_opens_the_editor() -> icedwright::Result {
    run(|| {
        let mut h = shep(today()).build()?;
        open_calendar(&mut h)?;
        step!(engine_shows(&mut h, "A quiet start"))?;
        step!(h.locate(entry("A quiet start")).dblclick())?;
        step!(expect(h.get_by_role(role::Button).name("Save event")).to_be_visible())?;
        step!(expect(h.get_by_role(role::Button).name("Delete event")).to_be_visible())?;
        // Keep event returns to the form; deleting from it asks again.
        step!(h.get_by_role(role::Button).name("Delete event").click())?;
        step!(h.get_by_role(role::Button).name("Keep event").click())?;
        step!(expect(h.get_by_role(role::Button).name("Save event")).to_be_visible())?;
        step!(h.get_by_role(role::Button).name("Delete event").click())?;
        step!(expect(h.get_by_role(role::Button).name("Keep event")).to_be_visible())?;
        step!(h.get_by_role(role::Button).name("Delete event").click())?;
        step!(
            expect(h.locate(entry("A quiet start")))
                .not()
                .to_be_visible()
        )?;
        h.finish()
    })
}
