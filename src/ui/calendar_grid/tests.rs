use super::*;
use iced::keyboard::Modifiers;
use iced_cube::data::calendar::Selection;

fn source(id: &str, access: CalendarAccess) -> CalendarSource {
    CalendarSource {
        id: id.into(),
        name: format!("{id} calendar"),
        kind: CalendarKind::Google,
        url: String::new(),
        username: String::new(),
        access,
    }
}

fn event(source: &str, title: &str, hour: u32) -> CalendarEvent {
    let start = chrono::Utc::now()
        .date_naive()
        .and_hms_opt(hour, 0, 0)
        .unwrap_or_default()
        .and_utc();
    CalendarEvent {
        id: title.to_lowercase().replace(' ', "-"),
        source_id: source.into(),
        title: title.into(),
        start,
        end: start + chrono::Duration::hours(1),
        location: "Studio".into(),
        description: "Keep this".into(),
        all_day: false,
        etag: Some("etag".into()),
        remote_url: Some(format!("https://calendar.example.test/{title}")),
    }
}

/// An app with a writable and a read-only calendar, one event in each.
fn app() -> (App, tokio::sync::mpsc::Receiver<Command>) {
    let (mut app, _) = App::new();
    let (sender, commands) = engine::CommandSender::calendar_test_channel();
    app.tx = Some(sender);
    app.tab = Tab::Calendar;
    Arc::make_mut(&mut app.workspace).calendars = vec![
        source("home", CalendarAccess::default()),
        source("team", CalendarAccess::READ_ONLY),
    ];
    app.calendar_actions.base = Arc::new(vec![
        event("home", "Planning", 9),
        event("team", "Holiday", 13),
    ]);
    app.project_calendar_actions();
    (app, commands)
}

fn entry_of(app: &App, title: &str) -> (cube::EntryId, jiff::Timestamp) {
    let key = app
        .events
        .iter()
        .find(|e| e.title == title)
        .map(CalendarEvent::key)
        .unwrap_or_default();
    let id = app.calendar_grid.id(&key).expect("entry on the grid");
    let start = match app.calendar.entries().get(id).map(cube::Entry::when) {
        Some(When::Timed { start, .. }) => start,
        _ => panic!("timed entry"),
    };
    (id, start)
}

fn hours(start: jiff::Timestamp, hours: i64) -> jiff::Timestamp {
    start
        .checked_add(jiff::SignedDuration::from_hours(hours))
        .expect("in range")
}

#[tokio::test]
async fn a_proposed_move_is_discarded_on_the_grid_and_admitted_to_the_journal() {
    let (mut app, mut commands) = app();
    let (id, start) = entry_of(&app, "Planning");
    let _ = app.handle(Message::CalendarView(cube::Event::Reschedule {
        entry: id,
        start,
        to: (hours(start, 2), hours(start, 3)),
    }));
    let Ok(Command::AdmitCalendarAction(_, _, admitted, deleting)) = commands.try_recv() else {
        panic!("the move was admitted");
    };
    assert!(!deleting);
    assert_eq!(admitted.title, "Planning");
    assert_eq!(admitted.description, "Keep this");
    let original = event("home", "Planning", 9);
    assert_eq!(admitted.start, original.start + chrono::Duration::hours(2));
    assert_eq!(admitted.end, original.end + chrono::Duration::hours(2));
    // The grid keeps no proposal of its own; the journal projection moved it.
    assert!(app.calendar.pending().is_none());
    let (id, moved) = entry_of(&app, "Planning");
    assert_eq!(moved, hours(start, 2));
    let shown = app.calendar.entries().get(id).expect("shown");
    assert_eq!(shown.emphasis_of(), cube::Emphasis::Outlined);
    assert!(!shown.is_movable());
    // A pending entry cannot be dragged again until its change finishes.
    let _ = app.handle(Message::CalendarView(cube::Event::Reschedule {
        entry: id,
        start: moved,
        to: (hours(moved, 1), hours(moved, 2)),
    }));
    assert!(commands.try_recv().is_err());
}

#[tokio::test]
async fn read_only_entries_refuse_moves_and_deletes() {
    let (mut app, mut commands) = app();
    let (id, start) = entry_of(&app, "Holiday");
    let _ = app.handle(Message::CalendarView(cube::Event::Reschedule {
        entry: id,
        start,
        to: (hours(start, 1), hours(start, 2)),
    }));
    let _ = app.handle(Message::CalendarView(cube::Event::MoveDays {
        entry: id,
        start,
        days: 1,
    }));
    let _ = app.handle(Message::CalendarView(cube::Event::Delete(id)));
    assert!(commands.try_recv().is_err());
    assert!(!app.calendar_actions.has_changes());
    assert_eq!(entry_of(&app, "Holiday").1, start);
}

/// Presses Delete on the selected grid entry, as the calendar's keymap does.
fn grid_delete(app: &mut App, title: &str) {
    let (id, start) = entry_of(app, title);
    let _ = app.handle(Message::CalendarView(cube::Event::Press(
        Selection::Entry { entry: id, start },
    )));
    let task = app.calendar_key(
        &Key::Named(keyboard::key::Named::Delete),
        Modifiers::empty(),
        false,
        app.preferences.shortcuts.resolve("Delete"),
    );
    assert!(task.is_some());
}

fn admitted_delete(commands: &mut tokio::sync::mpsc::Receiver<Command>) -> CalendarEvent {
    let Ok(Command::AdmitCalendarAction(_, _, admitted, true)) = commands.try_recv() else {
        panic!("the delete was admitted");
    };
    admitted
}

#[tokio::test]
async fn grid_delete_asks_first_and_admits_only_on_confirmation() {
    let (mut app, mut commands) = app();
    // Escape and N keep the event; nothing is admitted.
    for cancel in [
        Key::Named(keyboard::key::Named::Escape),
        Key::Character("n".into()),
    ] {
        grid_delete(&mut app, "Planning");
        assert_eq!(app.dialog, Some(Dialog::DeleteEvent));
        assert_eq!(
            app.delete_review.as_ref().map(|(e, _)| e.title.as_str()),
            Some("Planning")
        );
        let _ = app.key(cancel, Modifiers::empty(), false);
        assert_eq!(app.dialog, None);
        assert!(app.delete_review.is_none());
        assert!(commands.try_recv().is_err());
        assert!(app.events.iter().any(|e| e.title == "Planning"));
    }
    // Y confirms.
    grid_delete(&mut app, "Planning");
    let _ = app.key(Key::Character("y".into()), Modifiers::empty(), false);
    assert_eq!(admitted_delete(&mut commands).title, "Planning");
    assert_eq!(app.dialog, None);
    assert!(app.events.iter().all(|e| e.title != "Planning"));
}

#[tokio::test]
async fn the_forms_delete_asks_first_and_cancelling_returns_to_the_form() {
    let (mut app, mut commands) = app();
    let key = app
        .events
        .iter()
        .find(|e| e.title == "Planning")
        .map(CalendarEvent::key)
        .unwrap_or_default();
    let _ = app.handle(Message::EditEvent(key));
    let _ = app.handle(Message::EventEditor(editor::Event::Title("Kept".into())));
    let _ = app.handle(Message::DeleteEvent);
    assert_eq!(app.dialog, Some(Dialog::DeleteEvent));
    assert!(commands.try_recv().is_err());
    let _ = app.handle(Message::Close);
    assert_eq!(app.dialog, Some(Dialog::Event));
    assert_eq!(app.event_title(), "Kept");
    let _ = app.handle(Message::DeleteEvent);
    let _ = app.key(
        Key::Named(keyboard::key::Named::Enter),
        Modifiers::empty(),
        false,
    );
    assert_eq!(admitted_delete(&mut commands).title, "Planning");
    assert_eq!(app.dialog, None);
}

#[tokio::test]
async fn shep_letter_keys_win_until_they_are_remapped() {
    let (mut app, _) = app();
    let press = |app: &mut App, letter: &str| {
        let key = Key::Character(letter.into());
        let shep = app.preferences.shortcuts.resolve(&letter.to_uppercase());
        app.calendar_key(&key, Modifiers::empty(), false, shep)
    };
    assert!(press(&mut app, "d").is_some());
    assert_eq!(app.calendar.view(), View::Day);
    // M is Move, so the calendar leaves it alone.
    assert!(press(&mut app, "m").is_none());
    assert_eq!(app.calendar.view(), View::Day);
    app.preferences
        .shortcuts
        .remap(Action::Move, "Alt+M".into())
        .expect("remap");
    assert!(press(&mut app, "m").is_some());
    assert_eq!(app.calendar.view(), View::Month);
    // Calendar keys do nothing behind a dialog or on another tab.
    app.open(Dialog::Event);
    assert!(press(&mut app, "w").is_none());
    app.dialog = None;
    app.tab = Tab::Mail;
    assert!(press(&mut app, "w").is_none());
}

#[tokio::test]
async fn double_pressing_a_day_opens_a_new_all_day_event_there() {
    let (mut app, _) = app();
    let day = app.calendar.today();
    let _ = app.handle(Message::CalendarView(cube::Event::DoublePress(
        Selection::Day(day),
    )));
    assert_eq!(app.dialog, Some(Dialog::Event));
    assert!(app.editing_event.is_none());
    let form = app.event_form.as_ref().expect("form");
    assert!(form.is_all_day());
    assert_eq!(form.date(editor::Field::Start), day);
    assert_eq!(app.field("source"), "home");
    let _ = app.handle(Message::EventEditor(editor::Event::Title("Picnic".into())));
    let saved = app.event_form().expect("valid event");
    assert_eq!(saved.title, "Picnic");
    assert!(saved.all_day);
    assert_eq!(saved.end - saved.start, chrono::Duration::days(1));
}

#[tokio::test]
async fn opening_a_read_only_entry_shows_the_read_only_form() {
    let (mut app, _) = app();
    let (id, start) = entry_of(&app, "Holiday");
    let _ = app.handle(Message::CalendarView(cube::Event::DoublePress(
        Selection::Entry { entry: id, start },
    )));
    assert_eq!(app.dialog, Some(Dialog::Event));
    assert_eq!(
        app.editing_event.as_ref().map(|e| e.title.as_str()),
        Some("Holiday")
    );
    assert!(!app.event_access().update);
    let error = app.event_form().expect_err("read-only");
    assert!(error.to_string().contains("allows this event"));
}

#[tokio::test]
async fn the_editor_keeps_shep_validation() {
    let (mut app, _) = app();
    app.open(Dialog::Event);
    assert!(
        app.event_form()
            .expect_err("needs a title")
            .to_string()
            .contains("title")
    );
    let _ = app.handle(Message::EventEditor(editor::Event::Title("Call".into())));
    let _ = app.handle(Message::EventEditor(editor::Event::AllDay(false)));
    let start = app
        .event_form
        .as_ref()
        .map(|form| form.time(editor::Field::Start))
        .unwrap_or_default();
    let _ = app.handle(Message::EventEditor(editor::Event::Time(
        editor::Field::End,
        start,
    )));
    let form = app.event_form.as_ref().expect("form");
    if form.date(editor::Field::End) == form.date(editor::Field::Start) {
        assert!(
            app.event_form()
                .expect_err("empty span")
                .to_string()
                .contains("after the start")
        );
    }
}
