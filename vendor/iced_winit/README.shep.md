# Shep's iced windowing patch

Source: crates.io `iced_winit` 0.14.0 from
https://github.com/iced-rs/iced/tree/0.14.0/winit (MIT; see LICENSE).
Cargo.toml and src/ are copied from that released crate. Cargo uses this copy
through the root `[patch.crates-io]`; the remaining iced crates stay pinned in
Cargo.lock. Do not edit the Cargo registry cache.

`src/lib.rs` handles `window::Action::Resize` when winit applies the size
immediately. On Wayland `request_inner_size` resizes the window at once, returns
the new size and sends no `Resized` event. Upstream discarded that return value,
so iced kept drawing at the old surface size and the compositor scaled the frame
into the new window. Shep restores the saved window size this way at startup,
which left the first window blurred and squashed until it was maximised. The
patch feeds the applied size through the same state update and window event as
a real `Resized`. Platforms that report the resize through an event (X11,
Windows) return `None` and are unchanged.

Remove this patch once upstream iced handles the immediately applied size.
