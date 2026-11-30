//! Drives `App` like the iced runtime does, without a window or display.
//!
//! `iced_test::Simulator` rebuilds widget state for every instance, which loses
//! text focus and scroll positions between messages. The harness therefore keeps
//! one `UserInterface` cache across rebuilds, as the real runtime does, and uses
//! `iced_test` selectors, input events and `Simulator` snapshots on top of it.
//!
//! Background work uses either the demo engine or the owned real mail engine. Its
//! events and every `Task` the app returns are forwarded into bounded queues and
//! handled on the test thread. Assertions wait for an observed condition with a
//! deadline, never for a fixed time.
use super::*;
use futures::{FutureExt, StreamExt};
use iced::Point;
use iced::advanced::widget::Operation;
use iced_test::core::SmolStr;
use iced_test::core::renderer::Headless;
use iced_test::runtime::{self as iced_runtime, UserInterface, user_interface};
use iced_test::selector::{Bounded, Selector};
use keyboard::key::Named;
use tokio::sync::mpsc;

/// Bounds a hung scenario; passing checks return as soon as they hold.
const DEADLINE: std::time::Duration = crate::test_wait::HANG;
const NOTO_REGULAR: &[u8] = include_bytes!("../../../assets/NotoSans-Regular.ttf");
const NOTO_SEMIBOLD: &[u8] = include_bytes!("../../../assets/NotoSans-SemiBold.ttf");
const NOTO_ITALIC: &[u8] = include_bytes!("../../../assets/NotoSans-Italic.ttf");

type Ui<'a> = UserInterface<'a, Message, Theme, iced::Renderer>;

/// Unoptimised Windows builds overflowed Tokio's default 2 MiB worker stacks
/// while the demo engine ran, so every thread here gets more room.
const STACK: usize = 8 << 20;

/// Runs one scenario on its own runtime and thread, both with `STACK` bytes.
pub(super) fn run<T, F>(scenario: T)
where
    T: FnOnce() -> F + Send + 'static,
    F: std::future::Future<Output = ()>,
{
    let thread = std::thread::Builder::new()
        .name("simulator".into())
        .stack_size(STACK)
        .spawn(move || {
            let runtime = tokio::runtime::Builder::new_multi_thread()
                .worker_threads(2)
                .thread_stack_size(STACK)
                .enable_all()
                .build()
                .expect("simulator runtime");
            runtime.block_on(scenario());
        })
        .expect("simulator thread");
    if let Err(panic) = thread.join() {
        std::panic::resume_unwind(panic);
    }
}

#[derive(Default)]
struct Clipboard(Option<String>);

impl iced::advanced::Clipboard for Clipboard {
    fn read(&self, _kind: iced::advanced::clipboard::Kind) -> Option<String> {
        self.0.clone()
    }

    fn write(&mut self, _kind: iced::advanced::clipboard::Kind, contents: String) {
        self.0 = Some(contents);
    }
}

pub struct Harness {
    app: App,
    renderer: iced::Renderer,
    cache: Option<user_interface::Cache>,
    clipboard: Clipboard,
    size: Size,
    cursor: iced::mouse::Cursor,
    window: iced::window::Id,
    actions: mpsc::UnboundedReceiver<iced_runtime::Action<Message>>,
    action_sender: mpsc::UnboundedSender<iced_runtime::Action<Message>>,
    backend: mpsc::Receiver<engine::Event>,
    tasks: tokio::task::JoinSet<()>,
    backend_task: Option<tokio::task::JoinHandle<()>>,
    tick: tokio::time::Interval,
    exited: bool,
    successful_mail_checks: usize,
    outgoing_repaired: bool,
}

fn load_fonts() {
    static FONTS: std::sync::Once = std::sync::Once::new();
    FONTS.call_once(|| {
        let mut fonts = iced_test::renderer::graphics::text::font_system()
            .write()
            .expect("font system");
        fonts.load_font(NOTO_REGULAR.into());
        fonts.load_font(NOTO_SEMIBOLD.into());
        fonts.load_font(NOTO_ITALIC.into());
    });
    iced_cube::theme::set_font(iced::Font::with_name("Noto Sans"));
}

impl Harness {
    /// The standard native fixture window.
    pub async fn start() -> Self {
        Self::with_size(1440., 920.).await
    }

    /// Starts the app on the demo engine and waits for its first mail page,
    /// matching the native harness's `desktop.start`.
    pub async fn with_size(width: f32, height: f32) -> Self {
        Self::with_backend(width, height, engine::subscription(&true), None).await
    }

    pub async fn with_backend(
        width: f32,
        height: f32,
        events: impl futures::Stream<Item = engine::Event> + Send + 'static,
        observation: Option<std::path::PathBuf>,
    ) -> Self {
        load_fonts();
        let renderer = <iced::Renderer as Headless>::new(
            iced::Font::with_name("Noto Sans"),
            iced::Pixels(16.),
            None,
        )
        .await
        .expect("headless renderer");
        let (mut app, _system_theme) = App::new();
        app.test_state = observation;
        let (backend_sender, backend) = mpsc::channel(crate::model::CHANNEL_CAPACITY);
        let (action_sender, actions) = mpsc::unbounded_channel();
        let tasks = tokio::task::JoinSet::new();
        let backend_task = tokio::spawn(async move {
            let mut events = std::pin::pin!(events);
            while let Some(event) = events.next().await {
                if backend_sender.send(event).await.is_err() {
                    break;
                }
            }
        });
        let size = Size::new(width, height);
        let mut harness = Self {
            app,
            renderer,
            cache: None,
            clipboard: Clipboard::default(),
            size,
            cursor: iced::mouse::Cursor::Unavailable,
            window: iced::window::Id::unique(),
            actions,
            action_sender,
            backend,
            tasks,
            backend_task: Some(backend_task),
            tick: tokio::time::interval_at(
                tokio::time::Instant::now() + std::time::Duration::from_secs(1),
                std::time::Duration::from_secs(1),
            ),
            exited: false,
            successful_mail_checks: 0,
            outgoing_repaired: false,
        };
        harness.app.tray.window = Some(harness.window);
        harness.app.tray.ready = true;
        harness.dispatch(Message::Resize(size));
        harness.redraw();
        harness.expect("ready", true).await;
        harness.expect("page_loaded", true).await;
        harness
    }

    /// The observation the native harness writes to its state file.
    pub fn state(&self) -> serde_json::Value {
        let mut state = self.app.test_observation();
        state["harness"] = serde_json::json!({
            "successful_mail_checks": self.successful_mail_checks,
            "outgoing_repaired": self.outgoing_repaired,
        });
        state
    }

    pub async fn inject(&mut self, message: Message) {
        self.dispatch(message);
        self.settle().await;
    }

    /// Returns the reader to its state before the selected body arrives, which
    /// a slow disk can hold for seconds.
    pub fn unload_body(&mut self) {
        self.app.detail = None;
        self.redraw();
    }

    pub fn age_sync_failure(&mut self, attempt: &crate::engine::SyncAttempt) {
        self.app
            .sync_status
            .backdate(&attempt.account, std::time::Duration::from_secs(31));
    }

    /// Waits until the observation at `path` equals `value`, like MCP `check`.
    pub async fn expect(&mut self, path: &str, value: impl Into<serde_json::Value>) {
        let value = value.into();
        self.expect_that(path, |observed| observed == &value).await;
    }

    /// Waits until the string or array at `path` contains `needle`.
    pub async fn expect_contains(&mut self, path: &str, needle: &str) {
        self.expect_that(path, |observed| match observed {
            serde_json::Value::String(text) => text.contains(needle),
            serde_json::Value::Array(items) => items.iter().any(|item| item == needle),
            _ => false,
        })
        .await;
    }

    /// Waits until the observation at `path` differs from `value`.
    pub async fn expect_ne(&mut self, path: &str, value: impl Into<serde_json::Value>) {
        let value = value.into();
        self.expect_that(path, |observed| observed != &value).await;
    }

    /// Waits until the number at `path` is at least `minimum`.
    pub async fn expect_at_least(&mut self, path: &str, minimum: f64) {
        self.expect_that(path, |observed| {
            observed.as_f64().is_some_and(|value| value >= minimum)
        })
        .await;
    }

    /// Waits until `accept` holds for the observation at `path`.
    pub async fn expect_that(&mut self, path: &str, accept: impl Fn(&serde_json::Value) -> bool) {
        self.expect_state(|state| accept(&lookup(state, path)), path)
            .await;
    }

    pub async fn expect_state(
        &mut self,
        accept: impl Fn(&serde_json::Value) -> bool,
        description: &str,
    ) {
        self.expect_within(accept, description, DEADLINE).await;
    }

    pub async fn expect_within(
        &mut self,
        accept: impl Fn(&serde_json::Value) -> bool,
        description: &str,
        budget: std::time::Duration,
    ) {
        let deadline = tokio::time::Instant::now() + budget;
        loop {
            self.pump();
            let observed = self.state();
            if accept(&observed) {
                assert!(
                    tokio::time::Instant::now() <= deadline,
                    "{description} exceeded {budget:?}"
                );
                return;
            }
            tokio::select! {
                Some(action) = self.actions.recv() => self.perform(action),
                Some(event) = self.backend.recv() => self.handle(Message::Backend(event)),
                _ = self.tick.tick() => self.handle(Message::Tick),
                () = tokio::time::sleep_until(deadline) => {
                    panic!("{description} never matched; last observed {observed}")
                }
            }
        }
    }

    /// Clicks the centre of the first visible text equal to `text`.
    pub async fn click_text(&mut self, text: &str) {
        self.click_text_nth(text, 0).await;
    }

    pub async fn click_text_nth(&mut self, text: &str, index: usize) {
        let bounds = self.text_bounds(text);
        let Some(bounds) = bounds.get(index) else {
            panic!("no visible text {text:?} at index {index}");
        };
        self.click(bounds.center()).await;
    }

    /// Centre of the first visible text equal to `text`.
    pub fn text_center(&mut self, text: &str) -> Point {
        let bounds = self.text_bounds(text);
        let Some(bounds) = bounds.first() else {
            panic!("no visible text {text:?}");
        };
        bounds.center()
    }

    pub async fn click_id(&mut self, id: &'static str) {
        let bounds = self.bounds(iced_test::selector::id(id));
        let target = bounds
            .first()
            .unwrap_or_else(|| panic!("no visible widget {id:?}"));
        self.click(target.center()).await;
    }

    /// The window's logical width.
    pub fn width(&self) -> f32 {
        self.size.width
    }

    /// Visible bounds of every text equal to `text`, in widget-tree order.
    fn text_bounds(&mut self, text: &str) -> Vec<iced::Rectangle> {
        self.bounds(text)
    }

    fn bounds<S: Selector + Send>(&mut self, selector: S) -> Vec<iced::Rectangle>
    where
        S::Output: Bounded + Clone + Send + 'static,
    {
        let mut operation = selector.find_all();
        let cache = self.cache.take().unwrap_or_default();
        let mut ui = Ui::build(self.app.view(), self.size, cache, &mut self.renderer);
        ui.operate(
            &self.renderer,
            &mut iced::advanced::widget::operation::black_box(&mut operation),
        );
        self.cache = Some(ui.into_cache());
        match operation.finish() {
            iced::advanced::widget::operation::Outcome::Some(found) => {
                found.iter().filter_map(Bounded::visible_bounds).collect()
            }
            _ => Vec::new(),
        }
    }

    /// Moves, presses and releases the left button, like an XTest click.
    pub async fn click(&mut self, position: Point) {
        self.press_button(position, iced::mouse::Button::Left).await;
    }

    pub async fn click_at(&mut self, x: f32, y: f32) {
        self.click(Point::new(x, y)).await;
    }

    pub async fn close(mut self) {
        // The window subscription translates the OS close event to this message.
        self.handle(Message::WindowCloseRequested(self.window));
        let deadline = tokio::time::Instant::now() + DEADLINE;
        while !self.exited {
            self.pump();
            if self.exited {
                break;
            }
            tokio::select! {
                Some(action) = self.actions.recv() => self.perform(action),
                Some(event) = self.backend.recv() => self.handle(Message::Backend(event)),
                _ = self.tick.tick() => self.handle(Message::Tick),
                () = tokio::time::sleep_until(deadline) => panic!("app did not finish closing: {}", self.state()),
            }
        }
        self.tasks.abort_all();
        while self.tasks.join_next().await.is_some() {}
        self.app.tx = None;
        tokio::time::timeout(DEADLINE, async {
            while self.backend.recv().await.is_some() {}
            if let Some(task) = self.backend_task.take() {
                task.await.expect("backend task completed");
            }
        })
        .await
        .expect("backend drained before restart");
    }

    pub async fn right_click_at(&mut self, x: f32, y: f32) {
        self.press_button(Point::new(x, y), iced::mouse::Button::Right)
            .await;
    }

    /// Moves the pointer without pressing, like the native `hover` action.
    pub async fn hover(&mut self, x: f32, y: f32) {
        self.move_to(Point::new(x, y));
        self.settle().await;
    }

    /// Scrolls `amount` wheel notches downwards at the pointer, like xdotool.
    pub async fn scroll(&mut self, amount: u32) {
        for _ in 0..amount {
            self.deliver(iced::Event::Mouse(iced::mouse::Event::WheelScrolled {
                delta: iced::mouse::ScrollDelta::Lines { x: 0., y: -1. },
            }));
        }
        self.settle().await;
    }

    /// Drags with the left button in ten steps, as the native harness does.
    pub async fn drag(&mut self, from: (f32, f32), to: (f32, f32)) {
        use iced::mouse::{Button, Event};
        self.move_to(Point::new(from.0, from.1));
        self.deliver(iced::Event::Mouse(Event::ButtonPressed(Button::Left)));
        for step in 1..=10u8 {
            let fraction = f32::from(step) / 10.;
            self.move_to(Point::new(
                from.0 + (to.0 - from.0) * fraction,
                from.1 + (to.1 - from.1) * fraction,
            ));
        }
        self.deliver(iced::Event::Mouse(Event::ButtonReleased(Button::Left)));
        self.settle().await;
    }

    /// Two presses without settling in between, like xdotool's double click.
    pub async fn double_click_at(&mut self, x: f32, y: f32) {
        use iced::mouse::{Button, Event};
        self.move_to(Point::new(x, y));
        for _ in 0..2 {
            self.deliver(iced::Event::Mouse(Event::ButtonPressed(Button::Left)));
            self.deliver(iced::Event::Mouse(Event::ButtonReleased(Button::Left)));
        }
        self.settle().await;
    }

    /// Fixture setup, like `desktop.start(readonly_calendars=true)`.
    pub fn set_calendar_access(&mut self, id: &str, access: crate::model::CalendarAccess) {
        let workspace = Arc::make_mut(&mut self.app.workspace);
        for source in workspace.calendars.iter_mut().filter(|s| s.id == id) {
            source.access = access;
        }
        self.app.sync_calendar_grid();
        self.redraw();
    }

    async fn press_button(&mut self, position: Point, button: iced::mouse::Button) {
        self.move_to(position);
        self.deliver(iced::Event::Mouse(iced::mouse::Event::ButtonPressed(
            button,
        )));
        self.deliver(iced::Event::Mouse(iced::mouse::Event::ButtonReleased(
            button,
        )));
        self.settle().await;
    }

    fn move_to(&mut self, position: Point) {
        self.deliver(iced::Event::Mouse(iced::mouse::Event::CursorMoved {
            position,
        }));
    }

    /// Replaces what the next paste reads, like the MCP `paste` action.
    pub fn set_clipboard(&mut self, text: &str) {
        self.clipboard.0 = Some(text.to_owned());
    }

    /// What the last copy or cut wrote.
    pub fn clipboard(&self) -> Option<&str> {
        self.clipboard.0.as_deref()
    }

    /// Types each character as its own key press, as xdotool does.
    pub async fn type_text(&mut self, text: &str) {
        for character in text.chars() {
            let text = SmolStr::new(character.to_string());
            let key = Key::Character(text.clone());
            self.press(key, keyboard::Modifiers::empty(), Some(text));
        }
        self.settle().await;
    }

    /// Sends one xdotool-style chord such as `ctrl+comma`, `alt+m` or `Escape`.
    pub async fn key(&mut self, chord: &str) {
        let (modifiers, key, text) = parse_chord(chord);
        if !modifiers.is_empty() {
            self.deliver(iced::Event::Keyboard(keyboard::Event::ModifiersChanged(
                modifiers,
            )));
        }
        self.press(key, modifiers, text);
        if !modifiers.is_empty() {
            self.deliver(iced::Event::Keyboard(keyboard::Event::ModifiersChanged(
                keyboard::Modifiers::empty(),
            )));
        }
        self.settle().await;
    }

    /// Renders the current view with `iced_test::Simulator`.
    ///
    /// Pixel hashes depend on the host's fallback fonts, so scenarios compare
    /// snapshots from the same run rather than committing reference images.
    pub fn snapshot(&self) -> iced_test::simulator::Snapshot {
        let settings = iced::Settings {
            default_font: iced::Font::with_name("Noto Sans"),
            ..Default::default()
        };
        let mut simulator = iced_test::Simulator::with_size(settings, self.size, self.app.view());
        simulator
            .snapshot(&self.app.theme())
            .expect("simulator snapshot")
    }

    fn press(&mut self, key: Key, modifiers: keyboard::Modifiers, text: Option<SmolStr>) {
        let physical =
            keyboard::key::Physical::Unidentified(keyboard::key::NativeCode::Unidentified);
        self.deliver(iced::Event::Keyboard(keyboard::Event::KeyPressed {
            key: key.clone(),
            modified_key: key.clone(),
            physical_key: physical,
            location: keyboard::Location::Standard,
            modifiers,
            repeat: false,
            text,
        }));
        self.deliver(iced::Event::Keyboard(keyboard::Event::KeyReleased {
            key: key.clone(),
            modified_key: key,
            physical_key: physical,
            location: keyboard::Location::Standard,
            modifiers,
        }));
    }

    /// Handles work that is already queued, without waiting for more.
    async fn settle(&mut self) {
        tokio::task::yield_now().await;
        self.pump();
    }

    fn pump(&mut self) {
        while let Some(result) = self.tasks.try_join_next() {
            result.expect("application task panicked");
        }
        if self.tick.tick().now_or_never().is_some() {
            self.handle(Message::Tick);
        }
        for _ in 0..crate::model::CHANNEL_CAPACITY {
            if let Ok(action) = self.actions.try_recv() {
                self.perform(action);
            } else if let Ok(event) = self.backend.try_recv() {
                self.handle(Message::Backend(event));
            } else {
                return;
            }
        }
    }

    /// Delivers one native event to the widget tree, then its messages.
    fn deliver(&mut self, event: iced::Event) {
        if let iced::Event::Mouse(iced::mouse::Event::CursorMoved { position }) = event {
            self.cursor = iced::mouse::Cursor::Available(position);
        }
        let mut messages = Vec::new();
        // The app's `event::listen_with` subscription sees modifier changes.
        if let iced::Event::Keyboard(keyboard::Event::ModifiersChanged(modifiers)) = event {
            messages.push(Message::Modifiers(modifiers));
        }
        let cursor = self.cursor;
        let cache = self.cache.take().unwrap_or_default();
        let mut ui = Ui::build(self.app.view(), self.size, cache, &mut self.renderer);
        let _ = ui.update(
            std::slice::from_ref(&event),
            cursor,
            &mut self.renderer,
            &mut self.clipboard,
            &mut messages,
        );
        self.cache = Some(ui.into_cache());
        for message in messages {
            self.dispatch(message);
        }
        self.redraw();
    }

    /// Updates the app with one message and redraws, like one runtime cycle.
    fn handle(&mut self, message: Message) {
        self.dispatch(message);
        self.redraw();
    }

    fn dispatch(&mut self, message: Message) {
        match &message {
            Message::Backend(engine::Event::MailSyncFinished(_, Ok(()))) => {
                self.successful_mail_checks += 1;
            }
            Message::Backend(engine::Event::Busy(key, false)) if key == "outgoing-repair" => {
                self.outgoing_repaired = true;
            }
            _ => {}
        }
        let task = self.app.update(message);
        let Some(mut stream) = iced_runtime::task::into_stream(task) else {
            return;
        };
        // Actions that are ready now, such as focus operations, run before the
        // next input; only pending work continues in the background.
        let mut ready = Vec::new();
        let finished = loop {
            match stream.next().now_or_never() {
                Some(Some(action)) => ready.push(action),
                Some(None) => break true,
                None => break false,
            }
        };
        if !finished {
            let sender = self.action_sender.clone();
            self.tasks.spawn(async move {
                while let Some(action) = stream.next().await {
                    if sender.send(action).is_err() {
                        break;
                    }
                }
            });
        }
        for action in ready {
            self.perform(action);
        }
    }

    /// Requests and draws a frame; widgets record layout while drawing.
    fn redraw(&mut self) {
        let theme = self.app.theme();
        let style = iced::theme::Base::base(&theme);
        let cursor = self.cursor;
        let mut messages = Vec::new();
        let cache = self.cache.take().unwrap_or_default();
        let mut ui = Ui::build(self.app.view(), self.size, cache, &mut self.renderer);
        let _ = ui.update(
            &[iced::Event::Window(iced::window::Event::RedrawRequested(
                iced::time::Instant::now(),
            ))],
            cursor,
            &mut self.renderer,
            &mut self.clipboard,
            &mut messages,
        );
        ui.draw(
            &mut self.renderer,
            &theme,
            &iced::advanced::renderer::Style {
                text_color: style.text_color,
            },
            cursor,
        );
        self.cache = Some(ui.into_cache());
        // Redraw messages are handled on the next cycle, as the runtime does.
        for message in messages {
            self.dispatch(message);
        }
    }

    fn perform(&mut self, action: iced_runtime::Action<Message>) {
        match action {
            iced_runtime::Action::Output(message) => self.handle(message),
            iced_runtime::Action::Widget(operation) => self.operate(operation),
            iced_runtime::Action::Window(action) => self.window(action),
            iced_runtime::Action::Exit => self.exited = true,
            // Clipboard, system and image requests have no headless effect.
            _ => {}
        }
    }

    fn operate(&mut self, operation: Box<dyn Operation>) {
        let cache = self.cache.take().unwrap_or_default();
        let mut ui = Ui::build(self.app.view(), self.size, cache, &mut self.renderer);
        let mut next = Some(operation);
        while let Some(mut current) = next.take() {
            ui.operate(&self.renderer, current.as_mut());
            if let iced::advanced::widget::operation::Outcome::Chain(chained) = current.finish() {
                next = Some(chained);
            }
        }
        self.cache = Some(ui.into_cache());
        self.redraw();
    }

    fn window(&self, action: iced_runtime::window::Action) {
        use iced_runtime::window::Action;
        match action {
            Action::GetOldest(sender) | Action::GetLatest(sender) => {
                let _ = sender.send(Some(self.window));
            }
            Action::GetSize(_, sender) => {
                let _ = sender.send(self.size);
            }
            Action::GetScaleFactor(_, sender) => {
                let _ = sender.send(1.);
            }
            _ => {}
        }
    }
}

impl Drop for Harness {
    fn drop(&mut self) {
        if let Some(task) = &self.backend_task {
            task.abort();
        }
        if std::thread::panicking()
            && let Some(directory) = self.app.test_state.as_ref().and_then(|path| path.parent())
        {
            let _ = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                self.snapshot().matches_image(directory.join("failed-ui"))
            }));
        }
    }
}

fn lookup(state: &serde_json::Value, path: &str) -> serde_json::Value {
    path.split('.')
        .try_fold(state, |value, part| match part.parse::<usize>() {
            Ok(index) => value.get(index),
            Err(_) => value.get(part),
        })
        .cloned()
        .unwrap_or(serde_json::Value::Null)
}

/// Maps xdotool key names onto iced keys.
fn parse_chord(chord: &str) -> (keyboard::Modifiers, Key, Option<SmolStr>) {
    let mut modifiers = keyboard::Modifiers::empty();
    let mut parts: Vec<&str> = chord.split('+').collect();
    let name = parts.pop().unwrap_or_default();
    for part in parts {
        modifiers |= match part {
            "ctrl" => keyboard::Modifiers::CTRL,
            "alt" => keyboard::Modifiers::ALT,
            "shift" => keyboard::Modifiers::SHIFT,
            "super" => keyboard::Modifiers::LOGO,
            other => panic!("unknown modifier {other}"),
        };
    }
    let named = match name {
        "Escape" => Some(Named::Escape),
        "Return" => Some(Named::Enter),
        "BackSpace" => Some(Named::Backspace),
        "Delete" => Some(Named::Delete),
        "Tab" => Some(Named::Tab),
        "Up" => Some(Named::ArrowUp),
        "Down" => Some(Named::ArrowDown),
        "Left" => Some(Named::ArrowLeft),
        "Right" => Some(Named::ArrowRight),
        "Home" => Some(Named::Home),
        "End" => Some(Named::End),
        "Page_Up" => Some(Named::PageUp),
        "Page_Down" => Some(Named::PageDown),
        "F5" => Some(Named::F5),
        "F10" => Some(Named::F10),
        _ => None,
    };
    if let Some(named) = named {
        return (modifiers, Key::Named(named), None);
    }
    let character = match name {
        "comma" => ",",
        "period" => ".",
        "slash" => "/",
        "space" => " ",
        other => other,
    };
    let character = if modifiers.shift() {
        character.to_uppercase()
    } else {
        character.to_owned()
    };
    let text = (!modifiers.control() && !modifiers.alt() && !modifiers.logo())
        .then(|| SmolStr::new(&character));
    (modifiers, Key::Character(character.into()), text)
}
