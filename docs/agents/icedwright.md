# icedwright tests

[icedwright](https://sam-ruff.github.io/icedwright/) runs the real Shep program headlessly on a virtual clock and finds controls by role and name, like Playwright. The calendar scenarios live in `tests/calendar_icedwright.rs`.

Shep loads its own fonts, which icedwright only allows with a process per test, so the scenarios are ignored under plain `cargo test` and run with nextest:

```sh
cargo nextest run --all-features --run-ignored only --test calendar_icedwright
```

## How Shep is set up for it

- `shep::ui::program` builds the iced daemon without running it; `shep::ui::run` runs that same program. With `test-support`, `shep::ui::fixture_program` boots the in-memory fixture workspace that `--demo` opens, without the desktop badge (it would publish on the session bus) or the HTML renderer workers (they hold the harness's single blocking thread for good).
- `icedwright-probe` is a normal dependency. Without its `semantics` feature, which only the dev-dependency turns on, its annotations convert back into the plain widgets.
- Shep's own calendar controls carry roles and names: the Refresh calendar, New event and Connect a calendar buttons, the Your calendars list with one item per calendar, the event form's Calendar combo box, and its Save event, Cancel, Delete event and Close buttons.
- The calendar reads today from `icedwright_probe::time::system_now()`, the virtual wall clock under a harness and the real one otherwise.

## Writing a scenario

The demo engine answers from its own threads, which virtual time cannot hurry, so wait for what it delivers with `engine_shows`, which polls against a real-time deadline. Anything the UI does locally, such as a calendar change's projection, can use ordinary `expect`. The fixture's events are on the real date, so scenarios that use them start the wall clock now; the clock scenario starts it on a fixed date.

iced-cube's `icedwright` feature, enabled only from Shep's dev-dependencies so release builds compile none of it, annotates the calendar: each entry is a button named by its title, with `colour`, and `movable` or `removable` set to `false` when the grid may not move or remove it, and double presses counted on the virtual clock. Scenarios drag one entry onto another, double-click and select entries, and read those properties. The keyboard path (T selects today, Alt+Down its first event, Enter opens it, Delete removes it) is covered too. Drags onto empty time slots and the view menu stay in the `iced_test` simulator and the native suite.
