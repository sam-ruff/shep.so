//! The Calendar tab: the iced-cube calendar, its event form and how grid
//! gestures reach the durable calendar journal.
use super::*;
use iced::widget::{button, column, container, row, space, text};
use iced::{Alignment, Border, Length};
use iced_cube::data::calendar::editor::Part;
use iced_cube::data::calendar::jiff::{self, ToSpan};
use iced_cube::data::calendar::{self as cube, Output, View, When};
use iced_cube::keys::{Chord, Keymap};
use icedwright_probe::{role, semantic};

#[cfg(test)]
mod tests;

const SYNC_WINDOW_NOTE: &str = "Shep keeps events from 90 days ago to a year ahead. Open your calendar server for other dates.";

/// Starts on today by the wall clock, which is virtual under an icedwright harness.
pub(super) fn initial() -> cube::State {
    let now = jiff::Timestamp::try_from(icedwright_probe::time::system_now()).unwrap_or_default();
    cube::State::at(now, cube::Entries::new(jiff::tz::TimeZone::system()))
        .with_view(View::Week)
        .with_proposals(true)
        .with_activate_on_second_press(false)
}

/// The calendar's shortcuts, without letter keys Shep already binds, so `M`
/// stays Move unless the user frees it.
pub(super) fn keymap(shortcuts: &crate::shortcuts::Keymap) -> Keymap<cube::Action> {
    shortcuts
        .0
        .values()
        .chain(shortcuts.1.values())
        .filter_map(|key| key.parse::<Chord>().ok())
        .filter(|chord| matches!(chord.key(), Key::Character(_)))
        .fold(cube::default_keymap(), |map, chord| map.unbind(&chord))
}

/// Shep actions that apply on every tab and so win over the calendar's keys.
fn global(action: Action) -> bool {
    matches!(
        action,
        Action::Search
            | Action::Find
            | Action::Mail
            | Action::Calendar
            | Action::Settings
            | Action::Compose
            | Action::Sync
    )
}

impl App {
    /// Passes the wall clock in; under an icedwright harness it is virtual.
    pub(super) fn tick_calendar(&mut self) {
        let Ok(now) = jiff::Timestamp::try_from(icedwright_probe::time::system_now()) else {
            return;
        };
        let _ = self.calendar.update(cube::Event::Tick(now));
    }

    /// Rebuilds the drawn entries from the projected events, keeping the view,
    /// period and selection.
    pub(super) fn refresh_calendar_grid(&mut self) {
        let projected = calendar_view::project(
            &self.events,
            &self.workspace.calendars,
            &self.calendar_actions.marks(),
            self.calendar.time_zone(),
        );
        let today = self.calendar.today();
        let state = std::mem::replace(&mut self.calendar, cube::State::new(today));
        self.calendar = state.with_entries(projected.entries.clone());
        self.calendar.set_allow(projected.allow);
        self.calendar_grid = projected;
    }

    /// Calendars can change without the events changing, such as permissions.
    pub(super) fn sync_calendar_grid(&mut self) {
        if self.calendar_grid.sources != self.workspace.calendars {
            self.refresh_calendar_grid();
        }
    }

    pub(super) fn calendar_event(&mut self, event: cube::Event) -> Task<Message> {
        self.sync_calendar_grid();
        match self.calendar.update(event) {
            Some(Output::Opened { entry, .. }) => {
                if let Some(key) = self.calendar_grid.key(entry).map(str::to_owned) {
                    self.edit_event(&key);
                }
            }
            Some(Output::Requested(draft)) => return self.new_event(draft.when),
            Some(Output::Proposed(changed)) => {
                // The grid only proposes; the journal decides what is shown.
                let _ = self.calendar.update(cube::Event::Discard);
                self.admit_grid_change(&changed);
            }
            Some(Output::Changed(_)) => self.refresh_calendar_grid(),
            _ => {}
        }
        Task::none()
    }

    pub(super) fn calendar_key(
        &mut self,
        key: &Key,
        modifiers: keyboard::Modifiers,
        captured: bool,
        shep: Option<Action>,
    ) -> Option<Task<Message>> {
        if captured
            || self.tab != Tab::Calendar
            || self.dialog.is_some()
            || self.remapping.is_some()
            || self.context_menu.is_some()
            || self.folder_controls.menu.is_some()
            || shep.is_some_and(global)
        {
            return None;
        }
        let action = keymap(&self.preferences.shortcuts).resolve(key, modifiers)?;
        let event = action.event(&self.calendar)?;
        Some(self.calendar_event(event))
    }

    fn new_event(&mut self, when: When) -> Task<Message> {
        self.open(Dialog::Event);
        self.event_form = Some(self.new_event_form(Some(when)));
        self.focus_after_layout("event-title")
    }

    pub(super) fn new_event_form(&self, when: Option<When>) -> editor::State {
        let day = self
            .calendar
            .selected_day()
            .unwrap_or(self.calendar.today());
        let draft = cube::Draft {
            when: when.unwrap_or(When::day(day)),
        };
        editor::State::new(&draft, self.calendar.time_zone())
    }

    pub(super) fn edit_event(&mut self, key: &str) {
        let Some(event) = self
            .calendar_recovery_event(key)
            .or_else(|| self.events.iter().find(|e| e.key() == key).cloned())
        else {
            return;
        };
        let Some(when) = calendar_view::when_of(&event) else {
            return;
        };
        self.open(Dialog::Event);
        self.fields.insert("source", event.source_id.clone());
        let entry = cube::Entry::at(cube::EntryId(0), event.title.clone(), when)
            .location(event.location.clone())
            .notes(event.description.clone());
        self.event_form = Some(editor::State::edit(&entry, self.calendar.time_zone()));
        self.editing_event = Some(event);
    }

    fn admit_grid_change(&mut self, changed: &cube::Changed) {
        let Some(key) = self.calendar_grid.key(changed.entry.id()) else {
            return;
        };
        let Some(event) = self.events.iter().find(|e| e.key() == key).cloned() else {
            return;
        };
        let source = self
            .workspace
            .calendars
            .iter()
            .find(|s| s.id == event.source_id);
        let access = self.event_access_for(&event);
        match changed.change {
            cube::Change::Removed => {
                if !access.delete {
                    self.notice("This calendar does not allow deleting this event.", true);
                    return;
                }
                self.review_delete_event(event, false);
            }
            cube::Change::Updated => {
                if calendar_view::recurring_instance(source, &event) {
                    self.notice("Edit recurring events on your calendar server.", true);
                    return;
                }
                if !access.update || self.calendar_actions.marks().contains_key(key) {
                    self.notice(
                        "This event cannot be moved until its earlier change finishes.",
                        true,
                    );
                    return;
                }
                let Some(moved) = calendar_view::rescheduled(&event, changed.entry.when()) else {
                    return;
                };
                if moved.end <= moved.start {
                    self.notice("The end time must be after the start time.", true);
                    return;
                }
                self.begin_calendar_action(moved, false);
            }
            cube::Change::Created => {}
        }
    }

    /// Asks before deleting. The event form stays behind a review it opened.
    pub(super) fn review_delete_event(&mut self, event: CalendarEvent, from_form: bool) {
        if !from_form {
            self.open(Dialog::DeleteEvent);
        }
        self.dialog = Some(Dialog::DeleteEvent);
        self.pending_focus = None;
        self.focused_input = None;
        self.delete_review = Some((event, from_form));
    }

    pub(super) fn confirm_delete_event(&mut self) {
        let Some((event, _)) = self.delete_review.take() else {
            return;
        };
        if self.dialog != Some(Dialog::DeleteEvent) {
            return;
        }
        self.begin_calendar_action(event, true);
    }

    pub(super) fn cancel_delete_event(&mut self) {
        let from_form = self
            .delete_review
            .take()
            .is_some_and(|(_, from_form)| from_form);
        self.dialog = (from_form && self.event_form.is_some()).then_some(Dialog::Event);
    }

    pub(super) fn delete_event_form(&self) -> Element<'_, Message> {
        let Some((event, _)) = &self.delete_review else {
            return space().into();
        };
        let title = if event.title.trim().is_empty() {
            "Untitled event"
        } else {
            event.title.as_str()
        };
        let calendar = self
            .workspace
            .calendars
            .iter()
            .find(|s| s.id == event.source_id)
            .map_or("its calendar", |s| s.name.as_str());
        let delete = button(text("Delete event").size(12))
            .padding([12, 16])
            .style(destructive)
            .on_press(Message::ConfirmDeleteEvent);
        column![
            text(title).size(16).font(BOLD),
            text(format!("This deletes the event from {calendar}.")).size(13),
            muted("Enter or Y deletes it, Escape or N keeps it.").size(12),
            row![
                named_button(action("Keep event", Message::Close), "Keep event"),
                space().width(Length::Fill),
                named_button(delete, "Delete event"),
            ]
            .spacing(12)
            .align_y(Alignment::Center)
        ]
        .spacing(14)
        .into()
    }

    pub(super) fn calendar_view(&self) -> Element<'_, Message> {
        let header = self.page_header(
            "Calendar",
            "",
            row![
                named_button(
                    self.icon_action("sync", "Refresh calendar", Message::SyncCalendar),
                    "Refresh calendar"
                ),
                named_button(
                    button(text("New event").size(13))
                        .padding([10, 16])
                        .style(primary)
                        .on_press(Message::Open(Dialog::Event)),
                    "New event"
                )
            ]
            .spacing(10)
            .into(),
        );
        let grid = widget::themer(
            Some(self.cube_theme()),
            cube::calendar(&self.calendar)
                .on_event(Message::CalendarView)
                .start_at_hour(8),
        );
        let grid = container(grid)
            .padding(18)
            .style(card)
            .width(Length::Fill)
            .height(Length::Fill);
        let body = row![grid, self.calendar_panel()].spacing(18);
        let mut content = column![header].spacing(18);
        if self.calendar_actions.has_changes() {
            content = content.push(self.calendar_changes_view());
        }
        if self.outside_sync_window() {
            content = content.push(muted(SYNC_WINDOW_NOTE).size(12));
        }
        container(content.push(body.height(Length::Fill)))
            .padding([27, 28])
            .height(Length::Fill)
            .into()
    }

    fn outside_sync_window(&self) -> bool {
        let today = self.calendar.today();
        let (first, last) = self.calendar.range();
        let earliest = today.checked_sub(90.days()).unwrap_or(today);
        let latest = today.checked_add(365.days()).unwrap_or(today);
        first < earliest || last > latest
    }

    fn calendar_panel(&self) -> Element<'_, Message> {
        let mut list = column![].spacing(12);
        if self.workspace.calendars.is_empty() {
            list = list.push(muted("No calendars connected yet.").size(11));
        }
        for source in &self.workspace.calendars {
            let colour = calendar_view::source_colour(&self.workspace.calendars, &source.id);
            let mut label = column![text(&source.name).size(12)].spacing(2);
            if source.access.read_only() {
                label = label.push(muted("Read-only").size(10));
            }
            let item = row![swatch(colour), label]
                .spacing(9)
                .align_y(Alignment::Center);
            list = list.push(
                semantic(item)
                    .role(role::ListItem)
                    .name(source.name.as_str())
                    .description(if source.access.read_only() {
                        "Read-only"
                    } else {
                        "Writable"
                    }),
            );
        }
        let panel = column![
            muted("YOUR CALENDARS").size(10).font(BOLD),
            semantic(list).role(role::List).name("Your calendars"),
            space().height(4),
            named_button(
                action("Connect a calendar", Message::Open(Dialog::Calendar)),
                "Connect a calendar"
            )
        ]
        .spacing(12);
        container(panel)
            .padding(20)
            .width(if self.size.width < 1200. { 190. } else { 240. })
            .height(Length::Fill)
            .style(card)
            .into()
    }

    pub(super) fn event_dialog(&self) -> Element<'_, Message> {
        let Some(form) = &self.event_form else {
            return space().into();
        };
        if self.editing_event.is_some() && !self.event_access().update {
            return self.read_only_event(form);
        }
        let fields = editor::editor(form)
            .without(Part::Repeat)
            .without(Part::Colour)
            .on_event(Message::EventEditor)
            .on_submit(Message::SaveEvent)
            .fields();
        let choices: Vec<_> = self
            .workspace
            .calendars
            .iter()
            .filter(|s| match &self.editing_event {
                Some(event) => s.id == event.source_id,
                None => s.access.create,
            })
            .map(|s| views::Choice(s.id.clone(), s.name.clone()))
            .collect();
        let chosen = choices
            .iter()
            .find(|c| c.0 == self.field("source"))
            .cloned();
        let picker: Element<'_, Message> = if choices.is_empty() {
            column![
                text(if self.workspace.calendars.is_empty() {
                    "No calendar connected"
                } else {
                    "No writable calendar connected"
                })
                .size(12),
                action("Connect calendar", Message::ConnectCalendarFromEvent)
            ]
            .spacing(10)
            .into()
        } else {
            let value = chosen.as_ref().map(|c| c.1.clone()).unwrap_or_default();
            let picker = dropdown::pick_list(choices, chosen, |c: views::Choice| {
                Message::Field("source", c.0)
            })
            .placeholder("Choose a calendar")
            .text_size(12)
            .padding(12)
            .style(select_input)
            .menu_style(select_menu)
            .width(Length::Fill);
            semantic(picker)
                .role(role::ComboBox)
                .name("Calendar")
                .value(value)
                .into()
        };
        let title = input("Event title", form.title(), |value| {
            Message::EventEditor(editor::Event::Title(value))
        })
        .id("event-title")
        .on_submit(Message::SaveEvent);
        let mut body = column![
            column![text("Title").size(12).font(BOLD), title].spacing(8),
            column![text("Calendar").size(12).font(BOLD), picker].spacing(8),
        ]
        .spacing(14);
        for part in [
            fields.all_day,
            fields.starts,
            fields.ends,
            fields.location,
            fields.notes,
        ]
        .into_iter()
        .flatten()
        {
            body = body.push(widget::themer(Some(self.cube_theme()), part));
        }
        let delete: Element<'_, Message> =
            if self.editing_event.is_some() && self.event_access().delete {
                named_button(action("Delete event", Message::DeleteEvent), "Delete event")
            } else {
                space().into()
            };
        let savable = !self.field("source").is_empty();
        let save = button(text("Save event").size(12))
            .padding([12, 18])
            .style(primary)
            .on_press_maybe(savable.then_some(Message::SaveEvent));
        body.push(
            row![
                semantic(save)
                    .role(role::Button)
                    .name("Save event")
                    .disabled(!savable),
                named_button(action("Cancel", Message::Close), "Cancel"),
                space().width(Length::Fill),
                delete
            ]
            .spacing(10),
        )
        .into()
    }

    fn read_only_event<'a>(&'a self, form: &'a editor::State) -> Element<'a, Message> {
        let Some(event) = &self.editing_event else {
            return space().into();
        };
        let source = self
            .workspace
            .calendars
            .iter()
            .find(|s| s.id == event.source_id);
        let fields = editor::editor::<Message>(form)
            .without(Part::Repeat)
            .without(Part::Colour)
            .read_only(true)
            .fields();
        let colour = calendar_view::source_colour(&self.workspace.calendars, &event.source_id);
        let calendar = row![
            container(muted("Calendar").size(12)).width(64),
            swatch(colour),
            text(source.map_or("Calendar", |s| s.name.as_str())).size(12)
        ]
        .spacing(8)
        .align_y(Alignment::Center);
        let mut body = column![].spacing(14);
        if let Some(title) = fields.title {
            body = body.push(widget::themer(Some(self.cube_theme()), title));
        }
        body = body.push(calendar);
        for part in [fields.starts, fields.ends, fields.location, fields.notes]
            .into_iter()
            .flatten()
        {
            body = body.push(widget::themer(Some(self.cube_theme()), part));
        }
        body = body.push(
            muted(if source.is_some_and(|s| s.access.read_only()) {
                "Read-only calendar"
            } else {
                "Editing is not available for this event."
            })
            .size(12),
        );
        let mut controls = row![named_button(action("Close", Message::Close), "Close")].spacing(10);
        if self.event_access().delete {
            controls = controls
                .push(space().width(Length::Fill))
                .push(named_button(
                    action("Delete event", Message::DeleteEvent),
                    "Delete event",
                ));
        }
        body.push(controls).into()
    }

    #[cfg(test)]
    pub(super) fn event_title(&self) -> &str {
        self.event_form.as_ref().map_or("", editor::State::title)
    }

    /// Closes an open date picker before Escape can close the dialog.
    pub(super) fn close_event_picker(&mut self) -> bool {
        let Some(form) = &mut self.event_form else {
            return false;
        };
        if self.dialog != Some(Dialog::Event) {
            return false;
        }
        if form.picker().is_some() {
            form.update(editor::Event::Picker(None));
            return true;
        }
        if form.is_picking_until() {
            form.update(editor::Event::UntilPicker(false));
            return true;
        }
        false
    }

    #[cfg(feature = "test-support")]
    pub(super) fn calendar_observation(&self) -> serde_json::Value {
        let (first, last) = self.calendar.range();
        let selected = self.calendar.selected_entry().map(|entry| {
            serde_json::json!({
                "title": entry.title(),
                "key": self.calendar_grid.key(entry.id()),
            })
        });
        let entries: Vec<_> = self
            .calendar
            .entries()
            .iter()
            .take(50)
            .map(|entry| {
                let zone = self.calendar.time_zone();
                let when = match entry.when() {
                    When::Timed { start, end } => format!(
                        "{} {}-{}",
                        start.to_zoned_datetime(zone.clone()).date(),
                        cube::time_label(start, zone),
                        cube::time_label(end, zone)
                    ),
                    When::AllDay { first, last } => format!("{first}/{last}"),
                };
                serde_json::json!({
                    "title": entry.title(),
                    "when": when,
                    "movable": entry.is_movable(),
                    "removable": entry.is_removable(),
                    "locked": entry.is_locked(),
                    "emphasis": format!("{:?}", entry.emphasis_of()),
                    "colour": entry.colour_of().map(|c| format!("{c:?}")),
                })
            })
            .collect();
        let by_title: serde_json::Map<_, _> = entries
            .iter()
            .filter_map(|entry| Some((entry["title"].as_str()?.to_owned(), entry.clone())))
            .collect();
        serde_json::json!({
            "by_title": by_title,
            "view": self.calendar.view().label(),
            "first": first.to_string(),
            "last": last.to_string(),
            "today": self.calendar.today().to_string(),
            "selected": selected,
            "selected_day": self.calendar.selected_day().map(|day| day.to_string()),
            "entries": entries,
            "outside_sync_window": self.outside_sync_window(),
            "create": self.calendar.allow().create,
        })
    }

    #[cfg(feature = "test-support")]
    pub(super) fn event_form_observation(&self) -> serde_json::Value {
        let Some(form) = &self.event_form else {
            return serde_json::Value::Null;
        };
        let time = |field| {
            let minutes = form.time(field);
            format!("{:02}:{:02}", minutes / 60, minutes % 60)
        };
        serde_json::json!({
            "title": form.title(),
            "all_day": form.is_all_day(),
            "start_date": form.date(editor::Field::Start).to_string(),
            "end_date": form.date(editor::Field::End).to_string(),
            "start_time": time(editor::Field::Start),
            "end_time": time(editor::Field::End),
            "location": form.location(),
            "read_only": self.editing_event.is_some() && !self.event_access().update,
            "picker": form.picker().map(|field| format!("{field:?}")),
        })
    }
}

/// A control tests find as a button by its visible name.
fn named_button<'a>(
    control: impl Into<Element<'a, Message>>,
    name: &'a str,
) -> Element<'a, Message> {
    semantic(control).role(role::Button).name(name).into()
}

fn swatch<'a>(colour: Option<iced::Color>) -> Element<'a, Message> {
    container(space().width(10).height(10))
        .style(move |theme| container::Style {
            background: Some(colour.unwrap_or(colors(theme).muted).into()),
            border: Border {
                radius: 3.into(),
                ..Default::default()
            },
            ..Default::default()
        })
        .into()
}
