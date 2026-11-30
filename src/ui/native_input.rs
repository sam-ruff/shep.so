//! Keep key presses in the same native message stream as mouse actions.
use super::*;
use iced::Rectangle;
use iced::advanced::widget::{Id, Operation, operation::Focusable};

/// Snapshot the actual widget focus while processing this key, not after an
/// asynchronous round trip that may observe a different field or dialog.
#[derive(Debug, Clone, Copy, Default)]
pub struct Focus {
    pub search: bool,
    pub find: bool,
    pub compose: bool,
    /// The focused composer field, by its widget id.
    pub field: Option<&'static str>,
}

const COMPOSE_FIELDS: [&str; 6] = [
    "to",
    "cc",
    "bcc",
    "subject",
    "compose-body",
    iced_cube::formatting_toolbar::LINK_FIELD,
];

impl Operation for Focus {
    fn traverse(&mut self, operate: &mut dyn FnMut(&mut dyn Operation)) {
        operate(self);
    }

    fn focusable(&mut self, id: Option<&Id>, _: Rectangle, state: &mut dyn Focusable) {
        if !state.is_focused() {
            return;
        }
        static IDS: std::sync::OnceLock<[Id; 2]> = std::sync::OnceLock::new();
        let [search, find] = IDS.get_or_init(|| [Id::new("search"), Id::new("find-message")]);
        self.search |= id == Some(search);
        self.find |= id == Some(find);
        static COMPOSE_IDS: std::sync::OnceLock<[Id; 6]> = std::sync::OnceLock::new();
        if let Some(index) = COMPOSE_IDS
            .get_or_init(|| COMPOSE_FIELDS.map(Id::new))
            .iter()
            .position(|candidate| id == Some(candidate))
        {
            self.compose = true;
            self.field = Some(COMPOSE_FIELDS[index]);
        }
    }
}

/// The text field that holds native focus, among the fields the app names.
#[derive(Debug, Default)]
pub struct Focused(pub Option<&'static str>);

const FIELDS: [&str; 12] = [
    "to",
    "cc",
    "bcc",
    "subject",
    "compose-body",
    "search",
    "find-message",
    "settings-search",
    "folder-search",
    "folder-parent-search",
    "new-folder-name",
    "event-title",
];

impl Operation for Focused {
    fn traverse(&mut self, operate: &mut dyn FnMut(&mut dyn Operation)) {
        operate(self);
    }

    fn focusable(&mut self, id: Option<&Id>, _: Rectangle, state: &mut dyn Focusable) {
        if !state.is_focused() {
            return;
        }
        static IDS: std::sync::OnceLock<[Id; 12]> = std::sync::OnceLock::new();
        let ids = IDS.get_or_init(|| FIELDS.map(Id::new));
        if let Some(index) = ids.iter().position(|field| id == Some(field)) {
            self.0 = Some(FIELDS[index]);
        }
    }
}

/// Reports the focused field once a focus operation has been applied.
#[derive(Default)]
struct FocusReport(Focused);

impl Operation<Option<&'static str>> for FocusReport {
    fn traverse(&mut self, operate: &mut dyn FnMut(&mut dyn Operation<Option<&'static str>>)) {
        operate(self);
    }

    fn focusable(&mut self, id: Option<&Id>, bounds: Rectangle, state: &mut dyn Focusable) {
        self.0.focusable(id, bounds, state);
    }

    fn finish(&self) -> iced::advanced::widget::operation::Outcome<Option<&'static str>> {
        iced::advanced::widget::operation::Outcome::Some(self.0.0)
    }
}

/// Moves focus like Tab, then reports the field it landed on, as a press does.
fn tab_focus(backwards: bool) -> Task<Message> {
    let focus = if backwards {
        widget::operation::focus_previous()
    } else {
        widget::operation::focus_next()
    };
    focus.chain(iced::advanced::widget::operate(FocusReport::default()).map(Message::NativeFocus))
}

fn focus_field(id: &'static str) -> Task<Message> {
    widget::operation::focus(id)
        .chain(iced::advanced::widget::operate(FocusReport::default()).map(Message::NativeFocus))
}

impl App {
    pub(super) fn native_key(
        &mut self,
        key: Key,
        modifiers: keyboard::Modifiers,
        captured: bool,
        focus: Focus,
    ) -> Task<Message> {
        // A field that captured Ctrl+Z or Ctrl+Y stepped its own history, so a
        // shortcut remapped to that chord must not also run.
        if captured && composing::history_step(&key, modifiers).is_some() {
            return Task::none();
        }
        if focus.compose && self.dialog.is_none() && self.remapping.is_none() {
            // Undo/redo are native editing keys, never mail or remapped actions.
            if let Some(step) = composing::history_step(&key, modifiers) {
                return match focus.field {
                    Some(field) => self.compose_history(field, step),
                    None => Task::none(),
                };
            }
            if key == Key::Named(keyboard::key::Named::Tab) {
                self.commit_recipients_except(None);
                // The toolbar's style menu is focusable, but Tab moves between
                // the subject and the body as it always has.
                let target = match (focus.field, modifiers.shift()) {
                    (Some("subject"), false) => Some("compose-body"),
                    (Some("compose-body"), true) => Some("subject"),
                    _ => None,
                };
                return match target {
                    Some(target) => focus_field(target),
                    None => tab_focus(modifiers.shift()),
                };
            }
            if key == Key::Named(keyboard::key::Named::Escape) && modifiers.is_empty() {
                return self.handle(Message::CloseComposer);
            }
        }
        let action = chord(&key, modifiers)
            .as_deref()
            .and_then(|key| self.preferences.shortcuts.resolve(key));
        if self.dialog.is_none()
            && self.remapping.is_none()
            && action == Some(Action::SelectAll)
            && (self.tab != Tab::Mail
                || !self.list_focus
                || self.sidebar_focus
                || self.full_reader
                || focus.search
                || focus.find
                || focus.compose)
        {
            return Task::none();
        }
        if self.find_message.open
            && self.tab == Tab::Mail
            && self.dialog.is_none()
            && self.remapping.is_none()
            && self.context_menu.is_none()
            && self.folder_controls.menu.is_none()
            && self.composer.context.is_none()
            && key == Key::Named(keyboard::key::Named::Enter)
            && focus.find
        {
            return self.handle_find(find_message::Message::Next(modifiers.shift()));
        }
        if let Some(task) = self.calendar_key(&key, modifiers, captured, action) {
            return task;
        }
        if key == Key::Named(keyboard::key::Named::Escape) && self.close_event_picker() {
            return Task::none();
        }
        let input_guard = !captured
            && self.dialog.is_none()
            && self.remapping.is_none()
            && self.context_menu.is_none()
            && self.folder_controls.menu.is_none()
            && self.composer.context.is_none()
            && action.is_some_and(|action| {
                !matches!(
                    action,
                    Action::Search
                        | Action::Find
                        | Action::Mail
                        | Action::Calendar
                        | Action::Settings
                        | Action::Compose
                        | Action::Sync
                )
            });
        if input_guard && self.tab != Tab::Mail {
            return Task::none();
        }
        // Some modified chords (e.g. Ctrl+D) are left uncaptured by iced text
        // inputs. Native focus still protects editing from mail mutations.
        self.key(
            key,
            modifiers,
            captured || input_guard && (focus.search || focus.find || focus.compose),
        )
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use iced::advanced::{Layout, Shell, Widget, layout, mouse, widget::Tree};
    use iced::widget::{button, column, container, text_input};
    use iced::{Point, Renderer};

    struct Native {
        area: context_menu::ContextArea<'static>,
        renderer: Renderer,
        tree: Tree,
        node: layout::Node,
        messages: Vec<Message>,
    }

    impl Native {
        fn new(input_id: &'static str) -> Self {
            let mut area = context_menu::ContextArea::root(
                column![
                    container(
                        text_input("Search", "")
                            .id(input_id)
                            .on_input(Message::Query)
                    )
                    .height(40),
                    button("Review")
                        .width(100)
                        .height(40)
                        .on_press(Message::Open(Dialog::Sender)),
                ]
                .spacing(10),
                100,
            );
            let renderer = Renderer::new(iced::Font::DEFAULT, iced::Pixels(16.));
            let mut tree = Tree::new(&area as &dyn Widget<Message, Theme, Renderer>);
            let node = area.layout(
                &mut tree,
                &renderer,
                &layout::Limits::new(Size::ZERO, Size::new(200., 200.)),
            );
            let mut focus =
                iced::advanced::widget::operation::focusable::focus::<()>(Id::new(input_id));
            area.operate(&mut tree, Layout::new(&node), &renderer, &mut focus);
            Self {
                area,
                renderer,
                tree,
                node,
                messages: vec![],
            }
        }

        fn event(&mut self, event: iced::Event) {
            self.event_at(event, Point::new(10., 60.));
        }

        fn event_at(&mut self, event: iced::Event, position: Point) {
            self.area.update(
                &mut self.tree,
                &event,
                Layout::new(&self.node),
                mouse::Cursor::Available(position),
                &self.renderer,
                &mut iced::advanced::clipboard::Null,
                &mut Shell::new(&mut self.messages),
                &Rectangle::with_size(Size::new(200., 200.)),
            );
        }

        fn key(&mut self, key: Key, modifiers: keyboard::Modifiers) {
            self.event(iced::Event::Keyboard(keyboard::Event::KeyPressed {
                modified_key: key.clone(),
                key,
                physical_key: keyboard::key::Physical::Unidentified(
                    keyboard::key::NativeCode::Unidentified,
                ),
                location: keyboard::Location::Standard,
                modifiers,
                text: None,
                repeat: false,
            }));
        }

        fn click(&mut self) {
            self.event(iced::Event::Mouse(mouse::Event::CursorMoved {
                position: Point::new(10., 60.),
            }));
            self.event(iced::Event::Mouse(mouse::Event::ButtonPressed(
                mouse::Button::Left,
            )));
            self.event(iced::Event::Mouse(mouse::Event::ButtonReleased(
                mouse::Button::Left,
            )));
        }
    }

    #[test]
    fn native_escape_keeps_order_before_a_later_mouse_dialog_open() {
        let mut native = Native::new("search");
        native.key(
            Key::Named(keyboard::key::Named::Escape),
            keyboard::Modifiers::empty(),
        );
        native.click();
        assert!(matches!(
            native.messages.as_slice(),
            [
                Message::Key(Key::Named(keyboard::key::Named::Escape), _, _, _),
                Message::PointerPressed,
                Message::NativeFocus(None),
                Message::Open(Dialog::Sender),
            ]
        ));
        let (mut app, _) = App::new();
        app.focused_input = Some("search");
        for message in native.messages {
            let _ = app.handle(message);
        }
        assert_eq!(app.dialog, Some(Dialog::Sender));
        assert!(app.focused_input.is_none());
    }

    #[test]
    fn a_press_reports_the_text_field_it_left_focused() {
        let mut native = Native::new("subject");
        let press = || iced::Event::Mouse(mouse::Event::ButtonPressed(mouse::Button::Left));
        native.event_at(press(), Point::new(10., 20.));
        assert!(matches!(
            native.messages.last(),
            Some(Message::NativeFocus(Some("subject")))
        ));
        native.event_at(press(), Point::new(10., 60.));
        assert!(matches!(
            native.messages.last(),
            Some(Message::NativeFocus(None))
        ));
    }

    #[test]
    fn native_unhandled_chords_keep_the_focus_at_their_own_event() {
        for input in ["search", "find-message"] {
            let mut native = Native::new(input);
            native.key(Key::Character("d".into()), keyboard::Modifiers::CTRL);
            native.click();
            native.key(Key::Character("d".into()), keyboard::Modifiers::CTRL);
            let keys: Vec<_> = native
                .messages
                .iter()
                .filter_map(|m| match m {
                    Message::Key(_, _, captured, focus) => Some((*captured, *focus)),
                    _ => None,
                })
                .collect();
            assert_eq!(keys.len(), 2);
            assert!(
                !keys[0].0,
                "This regression must exercise an unhandled text-input chord"
            );
            assert_eq!(keys[0].1.search, input == "search");
            assert_eq!(keys[0].1.find, input == "find-message");
            assert!(!keys[1].1.search && !keys[1].1.find);
        }
    }

    #[test]
    fn a_field_undo_never_also_runs_a_shortcut_remapped_to_that_chord() {
        let (mut app, _) = App::new();
        app.preferences
            .shortcuts
            .remap(Action::Settings, "Mod+Z".into())
            .expect("free chord");
        for (character, modifiers) in [
            ("z", keyboard::Modifiers::COMMAND),
            (
                "Z",
                keyboard::Modifiers::COMMAND | keyboard::Modifiers::SHIFT,
            ),
        ] {
            let _ = app.handle(Message::Key(
                Key::Character(character.into()),
                modifiers,
                true,
                Focus::default(),
            ));
            assert_eq!(app.tab, Tab::Mail);
        }
        let _ = app.handle(Message::Key(
            Key::Character("z".into()),
            keyboard::Modifiers::COMMAND,
            false,
            Focus::default(),
        ));
        assert_eq!(app.tab, Tab::Preferences);
    }

    #[test]
    fn a_click_after_a_layout_focus_request_keeps_the_clicked_focus() {
        let (mut app, _) = App::new();
        let requested = app.pointer_presses;
        let _ = app.handle(Message::PointerPressed);
        let _ = app.handle(Message::FocusAfterLayout("search", requested));
        assert_eq!(
            app.pending_focus, None,
            "a late request must not steal focus"
        );
        let _ = app.handle(Message::FocusAfterLayout("search", app.pointer_presses));
        assert_eq!(app.pending_focus, Some("search"));
        let _ = app.handle(Message::PointerPressed);
        assert_eq!(
            app.pending_focus, None,
            "a click also stops pending retries"
        );
    }

    #[test]
    fn native_find_enter_keeps_focus_and_shift_without_an_async_focus_check() {
        let mut native = Native::new("find-message");
        native.key(
            Key::Named(keyboard::key::Named::Enter),
            keyboard::Modifiers::SHIFT,
        );
        assert!(matches!(native.messages.as_slice(),[
            Message::Key(Key::Named(keyboard::key::Named::Enter),modifiers,false,Focus { find:true,.. })
        ] if modifiers.shift()));
    }
}
