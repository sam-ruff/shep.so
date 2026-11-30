use super::*;
use chrono::TimeZone as _;

fn source(id: &str, kind: CalendarKind, access: CalendarAccess) -> CalendarSource {
    CalendarSource {
        id: id.into(),
        name: format!("{id} calendar"),
        kind,
        url: String::new(),
        username: String::new(),
        access,
    }
}

fn event(source: &str, id: &str, start: &str, end: &str, all_day: bool) -> CalendarEvent {
    let parse = |value: &str| {
        chrono::DateTime::parse_from_rfc3339(value)
            .map(|time| time.with_timezone(&chrono::Utc))
            .unwrap_or_default()
    };
    CalendarEvent {
        id: id.into(),
        source_id: source.into(),
        title: format!("{id} title"),
        start: parse(start),
        end: parse(end),
        location: "Studio".into(),
        description: "Notes".into(),
        all_day,
        etag: Some("etag".into()),
        remote_url: Some(format!("https://calendar.example.test/{id}.ics")),
    }
}

fn london() -> TimeZone {
    TimeZone::posix("GMT0BST,M3.5.0/1,M10.5.0").unwrap_or(TimeZone::UTC)
}

fn entry<'a>(projected: &'a Projected, event: &CalendarEvent) -> &'a Entry {
    projected
        .id(&event.key())
        .and_then(|id| projected.entries.get(id))
        .expect("event was projected")
}

fn writable() -> Vec<CalendarSource> {
    vec![source(
        "home",
        CalendarKind::Google,
        CalendarAccess::default(),
    )]
}

#[test]
fn timed_events_keep_exact_instants_across_daylight_saving() {
    // 00:30 to 02:30 UTC on 29 March 2026 spans London's spring gap.
    let spring = event(
        "home",
        "spring",
        "2026-03-29T00:30:00Z",
        "2026-03-29T02:30:00Z",
        false,
    );
    // 00:30 to 01:30 UTC on 25 October 2026 is inside the repeated hour.
    let autumn = event(
        "home",
        "autumn",
        "2026-10-25T00:30:00Z",
        "2026-10-25T01:30:00Z",
        false,
    );
    let projected = project(
        &[spring.clone(), autumn.clone()],
        &writable(),
        &HashMap::new(),
        &london(),
    );
    for original in [&spring, &autumn] {
        let when = entry(&projected, original).when();
        let When::Timed { start, end } = when else {
            panic!("{} became all day", original.id);
        };
        assert_eq!(Some(start), timestamp(original.start));
        assert_eq!(Some(end), timestamp(original.end));
        assert_eq!(
            rescheduled(original, when).map(|e| (e.start, e.end)),
            Some((original.start, original.end))
        );
    }
    let start = projected
        .entries
        .date_of(timestamp(autumn.start).unwrap_or_default());
    assert_eq!((start.month(), start.day()), (10, 25));
}

#[test]
fn all_day_events_use_their_utc_dates_with_an_exclusive_end() {
    let single = event(
        "home",
        "one",
        "2026-11-29T00:00:00Z",
        "2026-11-30T00:00:00Z",
        true,
    );
    let multi = event(
        "home",
        "three",
        "2026-11-27T00:00:00Z",
        "2026-11-30T00:00:00Z",
        true,
    );
    let zone = TimeZone::posix("PST8PDT,M3.2.0,M11.1.0").unwrap_or(TimeZone::UTC);
    let projected = project(
        &[single.clone(), multi.clone()],
        &writable(),
        &HashMap::new(),
        &zone,
    );
    let date = |y, m, d| Date::new(y, m, d).unwrap_or_default();
    assert_eq!(
        entry(&projected, &single).when(),
        When::all_day(date(2026, 11, 29), date(2026, 11, 29))
    );
    let when = entry(&projected, &multi).when();
    assert_eq!(when, When::all_day(date(2026, 11, 27), date(2026, 11, 29)));
    let back = rescheduled(&multi, when).unwrap_or_else(|| multi.clone());
    assert_eq!(
        (back.start, back.end, back.all_day),
        (multi.start, multi.end, true)
    );
    // A zero-length all-day event still covers its first day.
    let empty = event(
        "home",
        "empty",
        "2026-11-29T00:00:00Z",
        "2026-11-29T00:00:00Z",
        true,
    );
    assert_eq!(when_of(&empty), Some(When::day(date(2026, 11, 29))));
}

#[test]
fn moving_an_all_day_event_keeps_its_length_and_other_fields() {
    let multi = event(
        "home",
        "trip",
        "2026-11-27T00:00:00Z",
        "2026-11-30T00:00:00Z",
        true,
    );
    let date = |d| Date::new(2026, 12, d).unwrap_or_default();
    let moved =
        rescheduled(&multi, When::all_day(date(1), date(3))).unwrap_or_else(|| multi.clone());
    assert_eq!(
        moved.start,
        chrono::Utc.with_ymd_and_hms(2026, 12, 1, 0, 0, 0).unwrap()
    );
    assert_eq!(
        moved.end,
        chrono::Utc.with_ymd_and_hms(2026, 12, 4, 0, 0, 0).unwrap()
    );
    assert_eq!(
        (moved.etag, moved.remote_url, moved.description),
        (multi.etag, multi.remote_url, multi.description)
    );
}

#[test]
fn the_same_uid_in_two_calendars_stays_two_entries() {
    let sources = vec![
        source("home", CalendarKind::Google, CalendarAccess::default()),
        source("work", CalendarKind::Google, CalendarAccess::default()),
    ];
    let home = event(
        "home",
        "demo-0",
        "2026-11-29T09:00:00Z",
        "2026-11-29T10:00:00Z",
        false,
    );
    let work = event(
        "work",
        "demo-0",
        "2026-11-29T13:00:00Z",
        "2026-11-29T14:00:00Z",
        false,
    );
    let projected = project(
        &[home.clone(), work.clone()],
        &sources,
        &HashMap::new(),
        &TimeZone::UTC,
    );
    assert_eq!(projected.entries.len(), 2);
    let ids = (projected.id(&home.key()), projected.id(&work.key()));
    assert!(ids.0.is_some() && ids.0 != ids.1);
    assert_eq!(
        ids.0.and_then(|id| projected.key(id)),
        Some(home.key().as_str())
    );
    assert_eq!(
        ids.1.and_then(|id| projected.key(id)),
        Some(work.key().as_str())
    );
    // Each calendar has its own colour, and ids survive a rebuild.
    assert_ne!(
        entry(&projected, &home).colour_of(),
        entry(&projected, &work).colour_of()
    );
    let again = project(
        &[work.clone(), home.clone()],
        &sources,
        &HashMap::new(),
        &TimeZone::UTC,
    );
    assert_eq!(again.id(&home.key()), ids.0);
}

#[test]
fn recurring_caldav_instances_are_locked() {
    let sources = vec![source(
        "dav",
        CalendarKind::CalDav,
        CalendarAccess::default(),
    )];
    let mut instance = event(
        "dav",
        "series",
        "2026-11-29T09:00:00Z",
        "2026-11-29T10:00:00Z",
        false,
    );
    instance.remote_url = None;
    let single = event(
        "dav",
        "single",
        "2026-11-29T11:00:00Z",
        "2026-11-29T12:00:00Z",
        false,
    );
    let projected = project(
        &[instance.clone(), single.clone()],
        &sources,
        &HashMap::new(),
        &TimeZone::UTC,
    );
    let locked = entry(&projected, &instance);
    assert!(locked.is_locked() && !locked.is_movable() && !locked.is_removable());
    let open = entry(&projected, &single);
    assert!(open.is_movable() && open.is_removable() && !open.is_locked());
}

#[test]
fn permissions_follow_each_calendar() {
    let access = |create, update, delete| CalendarAccess {
        create,
        update,
        delete,
    };
    let cases = [
        (access(true, true, true), true, true),
        (access(false, true, false), true, false),
        (access(false, false, true), false, true),
        (CalendarAccess::READ_ONLY, false, false),
    ];
    for (index, (access, movable, removable)) in cases.into_iter().enumerate() {
        let sources = vec![source("cal", CalendarKind::Google, access)];
        let event = event(
            "cal",
            &format!("e{index}"),
            "2026-11-29T09:00:00Z",
            "2026-11-29T10:00:00Z",
            false,
        );
        let projected = project(
            std::slice::from_ref(&event),
            &sources,
            &HashMap::new(),
            &TimeZone::UTC,
        );
        let shown = entry(&projected, &event);
        assert_eq!(
            (shown.is_movable(), shown.is_removable()),
            (movable, removable),
            "{access:?}"
        );
        assert_eq!(shown.is_locked(), !movable && !removable);
        assert_eq!(projected.allow.create, access.create);
    }
    // Any calendar that accepts new events allows creating on the grid.
    let sources = vec![
        source("read", CalendarKind::Google, CalendarAccess::READ_ONLY),
        source("write", CalendarKind::Google, CalendarAccess::default()),
    ];
    assert!(
        project(&[], &sources, &HashMap::new(), &TimeZone::UTC)
            .allow
            .create
    );
    assert!(
        !project(&[], &sources[..1], &HashMap::new(), &TimeZone::UTC)
            .allow
            .create
    );
    // An event whose calendar is gone stays visible but cannot be changed.
    let orphan = event(
        "gone",
        "orphan",
        "2026-11-29T09:00:00Z",
        "2026-11-29T10:00:00Z",
        false,
    );
    let projected = project(
        std::slice::from_ref(&orphan),
        &[],
        &HashMap::new(),
        &TimeZone::UTC,
    );
    let shown = entry(&projected, &orphan);
    assert!(shown.is_locked() && shown.colour_of().is_none());
}

#[test]
fn unfinished_changes_are_emphasised_and_cannot_be_dragged() {
    let pending = event(
        "home",
        "pending",
        "2026-11-29T09:00:00Z",
        "2026-11-29T10:00:00Z",
        false,
    );
    let failed = event(
        "home",
        "failed",
        "2026-11-29T11:00:00Z",
        "2026-11-29T12:00:00Z",
        false,
    );
    let settled = event(
        "home",
        "settled",
        "2026-11-29T13:00:00Z",
        "2026-11-29T14:00:00Z",
        false,
    );
    let marks = HashMap::from([
        (pending.key(), Mark::Pending),
        (failed.key(), Mark::Attention),
    ]);
    let projected = project(
        &[pending.clone(), failed.clone(), settled.clone()],
        &writable(),
        &marks,
        &TimeZone::UTC,
    );
    let shown = entry(&projected, &pending);
    assert_eq!(shown.emphasis_of(), Emphasis::Outlined);
    assert!(!shown.is_movable() && shown.is_removable());
    let shown = entry(&projected, &failed);
    assert_eq!(shown.emphasis_of(), Emphasis::Hatched);
    assert_eq!(shown.icon_label_of(), Some("Needs review"));
    assert!(!shown.is_movable());
    let shown = entry(&projected, &settled);
    assert_eq!(shown.emphasis_of(), Emphasis::Solid);
    assert!(shown.is_movable());
}
