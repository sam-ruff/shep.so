//! Shep's calendar events as iced-cube calendar entries, and grid changes back
//! into events. Pure functions only, so the rules can be tested directly.
use crate::model::{CalendarAccess, CalendarEvent, CalendarKind, CalendarSource};
use iced::Color;
use iced_cube::data::calendar::jiff::civil::Date;
use iced_cube::data::calendar::jiff::tz::TimeZone;
use iced_cube::data::calendar::jiff::{Timestamp, ToSpan};
use iced_cube::data::calendar::{Allow, Emphasis, Entries, Entry, EntryId, When};
use std::collections::{HashMap, HashSet};
use std::hash::{Hash, Hasher};

/// The state of an event's own unfinished change, as the grid shows it.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) enum Mark {
    /// Saved locally and still on its way to the server.
    Pending,
    /// Failed, uncertain or otherwise needing review.
    Attention,
}

/// The entries drawn on the grid and the scoped event key behind each one.
#[derive(Debug, Clone, Default)]
pub(super) struct Projected {
    pub entries: Entries,
    pub keys: HashMap<EntryId, String>,
    pub allow: Allow,
    /// The calendars the entries were drawn from.
    pub sources: Vec<CalendarSource>,
}

impl Projected {
    pub fn key(&self, id: EntryId) -> Option<&str> {
        self.keys.get(&id).map(String::as_str)
    }

    #[cfg(test)]
    pub fn id(&self, key: &str) -> Option<EntryId> {
        self.keys
            .iter()
            .find_map(|(id, bound)| (bound == key).then_some(*id))
    }
}

/// Expanded recurring CalDAV instances have no resource URL of their own.
pub(super) fn recurring_instance(source: Option<&CalendarSource>, event: &CalendarEvent) -> bool {
    source.is_some_and(|s| s.kind == CalendarKind::CalDav) && event.remote_url.is_none()
}

/// What the calendar's own gestures may do to `event`.
pub(super) fn permissions(
    source: Option<&CalendarSource>,
    event: &CalendarEvent,
    mark: Option<Mark>,
) -> (bool, bool) {
    let access = source.map_or(CalendarAccess::READ_ONLY, |s| s.access);
    let recurring = recurring_instance(source, event);
    let movable = access.update && !recurring && mark.is_none();
    let removable = access.delete && !recurring;
    (movable, removable)
}

/// The colour of a calendar, chosen by its position in the connected list.
pub(super) fn source_colour(sources: &[CalendarSource], id: &str) -> Option<Color> {
    let palette = &super::palette::CALENDAR_COLOURS;
    let index = sources.iter().position(|s| s.id == id)?;
    palette.get(index % palette.len()).copied()
}

pub(super) fn project(
    events: &[CalendarEvent],
    sources: &[CalendarSource],
    marks: &HashMap<String, Mark>,
    zone: &TimeZone,
) -> Projected {
    let mut entries = Entries::new(zone.clone());
    let mut keys = HashMap::new();
    let mut taken = HashSet::new();
    for event in events {
        let Some(when) = when_of(event) else {
            continue;
        };
        let key = event.key();
        let id = free_id(&key, &mut taken);
        let source = sources.iter().find(|s| s.id == event.source_id);
        let mark = marks.get(&key).copied();
        let (movable, removable) = permissions(source, event, mark);
        let mut entry = Entry::at(id, event.title.clone(), when)
            .location(event.location.clone())
            .notes(event.description.clone())
            .colour(source_colour(sources, &event.source_id))
            .movable(movable)
            .removable(removable)
            .locked(!movable && !removable)
            .emphasis(match mark {
                None => Emphasis::Solid,
                Some(Mark::Pending) => Emphasis::Outlined,
                Some(Mark::Attention) => Emphasis::Hatched,
            });
        if mark == Some(Mark::Attention) {
            entry = entry
                .icon(iced_cube::lucide!(CircleAlert))
                .icon_label("Needs review");
        }
        let _ = entries.insert(entry);
        keys.insert(id, key);
    }
    Projected {
        entries,
        keys,
        allow: Allow {
            create: sources.iter().any(|s| s.access.create),
            reschedule: true,
            remove: true,
        },
        sources: sources.to_vec(),
    }
}

/// A stable id from the scoped key, so selection survives rebuilds.
fn free_id(key: &str, taken: &mut HashSet<u64>) -> EntryId {
    let mut hasher = std::hash::DefaultHasher::new();
    key.hash(&mut hasher);
    let mut id = hasher.finish();
    while !taken.insert(id) {
        id = id.wrapping_add(1);
    }
    EntryId(id)
}

/// All-day events keep their UTC dates; the stored end is exclusive.
pub(super) fn when_of(event: &CalendarEvent) -> Option<When> {
    if event.all_day {
        let first = civil(event.start.date_naive())?;
        let last = civil(event.end.date_naive() - chrono::Duration::days(1))?;
        return Some(When::all_day(first, last.max(first)));
    }
    let start = timestamp(event.start)?;
    let end = timestamp(event.end.max(event.start))?;
    Some(When::timed(start, end))
}

/// `event` moved to `when`, keeping every other field.
pub(super) fn rescheduled(event: &CalendarEvent, when: When) -> Option<CalendarEvent> {
    let (start, end, all_day) = match when {
        When::Timed { start, end } => (chrono_of(start)?, chrono_of(end)?, false),
        When::AllDay { first, last } => {
            let end = last.checked_add(1.day()).ok()?;
            (midnight(first)?, midnight(end)?, true)
        }
    };
    Some(CalendarEvent {
        start,
        end,
        all_day,
        ..event.clone()
    })
}

pub(super) fn civil(date: chrono::NaiveDate) -> Option<Date> {
    use chrono::Datelike;
    Date::new(
        i16::try_from(date.year()).ok()?,
        i8::try_from(date.month()).ok()?,
        i8::try_from(date.day()).ok()?,
    )
    .ok()
}

pub(super) fn naive(date: Date) -> Option<chrono::NaiveDate> {
    chrono::NaiveDate::from_ymd_opt(
        i32::from(date.year()),
        u32::try_from(date.month()).ok()?,
        u32::try_from(date.day()).ok()?,
    )
}

fn midnight(date: Date) -> Option<chrono::DateTime<chrono::Utc>> {
    Some(naive(date)?.and_hms_opt(0, 0, 0)?.and_utc())
}

pub(super) fn timestamp(instant: chrono::DateTime<chrono::Utc>) -> Option<Timestamp> {
    let nanos = i32::try_from(instant.timestamp_subsec_nanos()).ok()?;
    Timestamp::new(instant.timestamp(), nanos).ok()
}

fn chrono_of(instant: Timestamp) -> Option<chrono::DateTime<chrono::Utc>> {
    let nanos = u32::try_from(instant.subsec_nanosecond()).ok()?;
    chrono::DateTime::from_timestamp(instant.as_second(), nanos)
}

#[cfg(test)]
mod tests;
