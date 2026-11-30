use super::*;
use iced_cube::rich_text_editor::{Action as Rich, Edit as RichEdit, Motion as RichMotion};

#[test]
fn the_body_leaves_app_navigation_chords_to_the_app() {
    let (chords, _) = crate::shortcuts::Keymap::default().editor();
    let command = keyboard::Modifiers::COMMAND;
    for character in [",", "1", "2", "k", "f", "d", "r", "p"] {
        assert_eq!(
            chords.resolve(&Key::Character(character.into()), command),
            None,
            "{character}"
        );
    }
}

fn type_into(app: &mut App, text: &str) {
    let _ = app.handle(Message::Editor(Rich::Edit(RichEdit::Insert(text.into()))));
}

fn select_all_and_paste(app: &mut App, text: &str) {
    let _ = app.handle(Message::Editor(Rich::SelectAll));
    let _ = app.handle(Message::Editor(Rich::Edit(RichEdit::Paste(text.into()))));
}

fn draft(id: &str) -> Draft {
    Draft {
        id: id.into(),
        revision: 2,
        to: "friend@example.com".into(),
        body: "Keep my words".into(),
        ..Default::default()
    }
}

fn arriving_mail_page(remote_id: &str) -> anyhow::Result<Arc<MailPage>> {
    let mail = parse_mail(
        "test",
        remote_id,
        "INBOX",
        b"From: sender@example.test\r\nSubject: Incoming mail\r\n\r\nBody".to_vec(),
        false,
        false,
    )?;
    Ok(Arc::new(MailPage {
        rows: vec![mail.summary],
        total: 1,
        ..Default::default()
    }))
}

#[test]
fn first_mail_page_preserves_blank_and_edited_composers() -> anyhow::Result<()> {
    for (edited, minimised) in [(false, false), (true, false), (false, true), (true, true)] {
        let (mut app, _) = App::new();
        if edited {
            app.load_draft(draft("working"));
            let _ = app.handle(Message::ComposeField("subject", "Unsent subject".into()));
            select_all_and_paste(&mut app, "Unsent body");
            assert_eq!(app.current_draft().subject, "Unsent subject");
            assert_eq!(app.current_draft().body.trim(), "Unsent body");
        } else {
            app.new_composer();
            assert!(app.current_draft().subject.is_empty());
            assert!(app.current_draft().body.trim().is_empty());
            assert!(app.composer.current.dirty.is_none());
        }
        if minimised {
            let _ = app.handle(Message::ToggleComposer);
        }
        let expected = app.current_draft();
        let ui_key = app.composer.current.ui_key;
        let page = arriving_mail_page("1")?;
        let incoming_id = page.rows[0].id.clone();
        let _ = app.handle(Message::Backend(Event::Page(app.generation, page, false)));

        assert_eq!(app.page.total, 1);
        assert_eq!(app.page.rows[0].id, incoming_id);
        assert!(app.compose_visible());
        assert_eq!(app.current_draft(), expected);
        assert_eq!(app.composer.current.ui_key, ui_key);
        assert_eq!(app.composer.current.minimized, minimised);
        assert!(app.composer.parked.is_empty());
        assert!(app.selected.is_none());
        assert!(app.detail.is_none());
    }
    Ok(())
}

#[test]
fn mail_page_refresh_preserves_composer_and_selection() -> anyhow::Result<()> {
    for retain_selected in [false, true] {
        let (mut app, _) = App::new();
        let previous = arriving_mail_page("1")?;
        let selected_id = previous.rows[0].id.clone();
        let _ = app.handle(Message::Backend(Event::Page(
            app.generation,
            previous.clone(),
            false,
        )));
        assert_eq!(app.selected.as_deref(), Some(selected_id.as_str()));
        app.load_draft(draft("working"));
        let _ = app.handle(Message::ComposeField("subject", "Still composing".into()));
        let expected = app.current_draft();
        let mut page = arriving_mail_page("2")?;
        let incoming_id = page.rows[0].id.clone();
        if retain_selected {
            let page = Arc::make_mut(&mut page);
            page.rows.push(previous.rows[0].clone());
            page.total += 1;
        }
        let _ = app.handle(Message::Backend(Event::Page(app.generation, page, false)));

        assert_eq!(app.page.rows[0].id, incoming_id);
        assert_eq!(app.selected, retain_selected.then_some(selected_id));
        assert!(app.compose_visible());
        assert_eq!(app.current_draft(), expected);
        assert!(app.composer.parked.is_empty());

        let _ = app.handle(Message::Select(incoming_id.clone()));
        assert_eq!(app.selected.as_deref(), Some(incoming_id.as_str()));
        assert!(!app.compose_visible());
        assert_eq!(app.owned_draft("working"), Some(expected));
    }
    Ok(())
}

#[test]
fn first_mail_page_selects_first_message_without_a_composer() -> anyhow::Result<()> {
    let (mut app, _) = App::new();
    let mut page = arriving_mail_page("1")?;
    let first_id = page.rows[0].id.clone();
    let second = arriving_mail_page("2")?;
    Arc::make_mut(&mut page).rows.push(second.rows[0].clone());
    Arc::make_mut(&mut page).total = 2;
    let _ = app.handle(Message::Backend(Event::Page(app.generation, page, false)));

    assert_eq!(app.page.total, 2);
    assert_eq!(app.selected.as_deref(), Some(first_id.as_str()));
    assert!(!app.compose_visible());
    assert!(app.composer.current.draft.id.is_empty());
    Ok(())
}

#[test]
fn full_save_queue_retains_latest_edits_and_retries_when_capacity_returns() {
    let (mut app, _) = App::new();
    let (sender, mut queue) = crate::engine::CommandSender::persistence_test_channel();
    let mut filled = 0;
    while sender
        .try_send(Command::AutoSaveDraft(draft("other")))
        .is_ok()
    {
        filled += 1;
        assert!(filled <= 32);
    }
    assert!(filled > 0);
    app.tx = Some(sender);
    app.load_draft(draft("current"));
    app.flush_draft_saves(true);
    assert!(app.composer.current.dirty.is_some());
    assert!(app.composer.current.pending.is_none());
    assert!(app.composer.save_error("current").is_none());
    app.edit_compose_field("subject", "Keep the newest edit".into());
    while queue.try_recv().is_ok() {}
    app.composer.current.dirty = Some(Instant::now() - std::time::Duration::from_secs(2));
    app.autosave_draft();
    let Command::AutoSaveDraft(saved) = queue.try_recv().unwrap() else {
        panic!("automatic retry after backpressure")
    };
    assert_eq!(saved.subject, "Keep the newest edit");
    assert_eq!(saved.body.trim(), "Keep my words");
    assert_eq!(app.composer.current.pending, Some(saved.revision));
    assert!(app.composer.save_error("current").is_none());
}

#[test]
fn save_failure_stays_with_parked_draft_and_retry_uses_a_new_revision() {
    let (mut app, _) = App::new();
    let (sender, mut queue) = crate::engine::CommandSender::persistence_test_channel();
    app.tx = Some(sender);
    app.load_draft(draft("current"));
    app.flush_draft_saves(true);
    let Command::AutoSaveDraft(first) = queue.try_recv().unwrap() else {
        panic!("autosave")
    };
    let _ = app.draft_saved(first.id.clone(), first.revision, Err("Disk full".into()));
    app.composer.current.dirty = Some(Instant::now() - std::time::Duration::from_secs(2));
    app.autosave_draft();
    assert!(
        queue.try_recv().is_err(),
        "a failed revision is not retried on every tick"
    );
    app.notice("Unrelated action finished", false);
    assert_eq!(app.composer.save_error("current"), Some("Disk full"));
    app.load_draft(draft("another"));
    assert!(
        queue.try_recv().is_err(),
        "switching does not retry the failed save"
    );
    assert_eq!(app.composer.save_error("current"), Some("Disk full"));
    app.load_draft(app.owned_draft("current").unwrap());
    assert!(
        matches!(queue.try_recv().unwrap(), Command::AutoSaveDraft(saved) if saved.id == "another")
    );
    assert!(app.composer.current.pending.is_none());
    assert_eq!(app.composer.save_error("current"), Some("Disk full"));
    app.save_current_draft();
    let Command::SaveDraft(retry) = queue.try_recv().unwrap() else {
        panic!("explicit retry")
    };
    assert!(retry.revision > first.revision);
    assert_eq!(retry.body, first.body);
    app.load_draft(draft("another"));
    let _ = app.draft_saved(
        first.id.clone(),
        first.revision,
        Err("Obsolete failure".into()),
    );
    assert_eq!(app.notice.as_ref().unwrap().0, "Unrelated action finished");
    assert_eq!(app.composer.parked["current"].pending, Some(retry.revision));
    assert_eq!(app.composer.save_error("current"), Some("Disk full"));
    let _ = app.draft_saved(
        retry.id.clone(),
        retry.revision,
        Ok(Arc::new(DraftState {
            revision: 20,
            drafts: vec![retry.clone()],
        })),
    );
    assert!(app.composer.save_error("current").is_none());
    assert_eq!(app.composer.current.draft.id, "another");
    app.load_draft(retry);
    assert_eq!(
        app.composer.current.saved_revision,
        Some(first.revision + 1)
    );
}

#[test]
fn older_save_ack_cannot_clear_newer_error_or_unsaved_edits() {
    let (mut app, _) = App::new();
    let (sender, mut queue) = crate::engine::CommandSender::persistence_test_channel();
    app.tx = Some(sender);
    app.load_draft(draft("current"));
    app.flush_draft_saves(true);
    let Command::AutoSaveDraft(first) = queue.try_recv().unwrap() else {
        panic!("autosave")
    };
    let _ = app.draft_saved(first.id.clone(), first.revision, Err("Disk full".into()));
    app.edit_compose_field("subject", "Newer words".into());
    app.composer.current.dirty = Some(Instant::now() - std::time::Duration::from_secs(2));
    app.autosave_draft();
    let Command::AutoSaveDraft(newer) = queue.try_recv().unwrap() else {
        panic!("new edit may retry")
    };
    let _ = app.draft_saved(
        first.id.clone(),
        first.revision,
        Ok(Arc::new(DraftState {
            revision: 10,
            drafts: vec![first.clone()],
        })),
    );
    assert_eq!(app.composer.current.pending, Some(newer.revision));
    assert_eq!(app.composer.save_error("current"), Some("Disk full"));
    app.edit_compose_field("subject", "Newest words".into());
    let _ = app.draft_saved(
        newer.id.clone(),
        newer.revision,
        Ok(Arc::new(DraftState {
            revision: 11,
            drafts: vec![newer],
        })),
    );
    assert_eq!(app.composer.save_error("current"), Some("Disk full"));
    assert_eq!(app.current_draft().subject, "Newest words");
    app.save_current_draft();
    let Command::SaveDraft(latest) = queue.try_recv().unwrap() else {
        panic!("save latest")
    };
    let _ = app.draft_saved(
        latest.id.clone(),
        latest.revision,
        Ok(Arc::new(DraftState {
            revision: 12,
            drafts: vec![latest.clone()],
        })),
    );
    assert!(app.composer.save_error("current").is_none());
    app.save_current_draft();
    let Command::SaveDraft(repeated) = queue.try_recv().unwrap() else {
        panic!("repeated explicit save")
    };
    assert!(repeated.revision > latest.revision);
    let _ = app.draft_saved(
        latest.id,
        latest.revision,
        Err("Old duplicate failure".into()),
    );
    assert!(app.composer.save_error("current").is_none());
    assert_eq!(app.composer.current.pending, Some(repeated.revision));
    assert!(app.composer.current.dirty.is_none());
}

#[test]
fn delayed_file_and_workspace_snapshots_preserve_current_edits() {
    let (mut app, _) = App::new();
    let mut saved = draft("current");
    app.load_draft(saved.clone());
    let _ = app.handle(Message::ComposeField("subject", "New thought".into()));
    saved.attachments.push(DraftAttachment {
        content_id: None,
        id: "file".into(),
        name: "notes.txt".into(),
        media_type: "text/plain".into(),
        size: 10,
    });
    app.observe_drafts(&DraftState {
        revision: 3,
        drafts: vec![saved.clone()],
    });
    app.observe_drafts(&DraftState {
        revision: 2,
        drafts: vec![draft("current")],
    });
    let _ = app.handle(Message::Backend(Event::Workspace(Arc::new(Workspace {
        drafts_revision: 1,
        drafts: vec![],
        ..Default::default()
    }))));
    assert_eq!(app.compose_field("subject"), "New thought");
    assert_eq!(app.composer.current.draft.attachments, saved.attachments);
    assert_eq!(app.workspace.drafts_revision, 3);
    app.load_draft(draft("another"));
    let _ = app.handle(Message::Backend(Event::DraftFiles(
        "current".into(),
        Ok(Arc::new(DraftState {
            revision: 4,
            drafts: vec![saved],
        })),
    )));
    assert!(app.composer.current.draft.attachments.is_empty());
    assert_eq!(app.composer.current.draft.id, "another");
}

#[test]
fn failed_save_or_unavailable_queue_retains_parked_draft_without_blocking_navigation() {
    let (mut app, _) = App::new();
    app.load_draft(draft("current"));
    let _ = app.handle(Message::CloseComposer);
    assert!(!app.compose_visible());
    assert_eq!(
        app.owned_draft("current").unwrap().body.trim(),
        "Keep my words"
    );
    let _ = app.draft_saved("current".into(), 2, Err("Disk full".into()));
    assert!(app.composer.parked["current"].dirty.is_some());
    assert!(app.notice.as_ref().unwrap().0.contains("Disk full"));
    let _ = app.handle(Message::Draft("current".into()));
    assert!(app.compose_visible());
    assert_eq!(app.current_draft().body.trim(), "Keep my words");
}

#[test]
fn sent_ack_cannot_close_another_dialog_or_clear_newer_text() {
    let (mut app, _) = App::new();
    app.load_draft(draft("current"));
    let _ = app.handle(Message::Backend(Event::Sent("current".into(), 1)));
    assert!(app.compose_visible());
    assert!(app.dialog.is_none());
    app.open(Dialog::Event);
    let _ = app.handle(Message::EventEditor(editor::Event::Title(
        "Calendar edit".into(),
    )));
    let _ = app.handle(Message::Backend(Event::Sent("current".into(), 2)));
    assert_eq!(app.dialog, Some(Dialog::Event));
    assert_eq!(app.event_title(), "Calendar edit");
}

#[test]
fn discard_cancel_preserves_unsaved_text_and_failure_can_retry() {
    let (mut app, _) = App::new();
    let (sender, mut queue) = crate::engine::CommandSender::persistence_test_channel();
    app.tx = Some(sender);
    app.load_draft(draft("current"));
    let _ = app.handle(Message::ComposeField("subject", "Unsaved thought".into()));
    app.review_discard_draft("current".into());
    assert_eq!(app.dialog, Some(Dialog::DiscardDraft));
    let _ = app.handle(Message::Close);
    assert!(app.compose_visible());
    assert!(app.dialog.is_none());
    assert_eq!(app.compose_field("subject"), "Unsaved thought");
    assert_eq!(app.composer.current.editor.text().trim(), "Keep my words");
    app.review_discard_draft("current".into());
    app.confirm_discard_draft();
    assert!(matches!(queue.try_recv().unwrap(), Command::DeleteDraft(id) if id=="current"));
    let _ = app.handle(Message::Close);
    assert_eq!(
        app.dialog,
        Some(Dialog::DiscardDraft),
        "Do not resume editing during a pending discard"
    );
    app.draft_deleted("current".into(), Err("Disk unavailable. Try again.".into()));
    assert!(!app.composer.discard_pending);
    assert_eq!(app.compose_field("subject"), "Unsaved thought");
    app.confirm_discard_draft();
    assert!(matches!(queue.try_recv().unwrap(), Command::DeleteDraft(id) if id=="current"));
    app.draft_deleted(
        "current".into(),
        Ok(Arc::new(DraftState {
            revision: 4,
            drafts: vec![],
        })),
    );
    assert_eq!(app.dialog, None);
    assert_eq!(app.composer.current.editor.text().trim(), "");
    assert!(app.composer.current.draft.id.is_empty());
    let _ = app.draft_saved(
        "current".into(),
        2,
        Ok(Arc::new(DraftState {
            revision: 3,
            drafts: vec![draft("current")],
        })),
    );
    assert!(app.workspace.drafts.is_empty());
    assert!(app.composer.current.dirty.is_none());
}

#[test]
fn discard_acknowledgment_never_clears_another_editor() {
    let (mut app, _) = App::new();
    app.load_draft(draft("current"));
    app.review_discard_draft("current".into());
    app.open(Dialog::Event);
    let _ = app.handle(Message::EventEditor(editor::Event::Title(
        "Keep this event".into(),
    )));
    app.draft_deleted(
        "current".into(),
        Ok(Arc::new(DraftState {
            revision: 4,
            drafts: vec![],
        })),
    );
    assert_eq!(app.dialog, Some(Dialog::Event));
    assert_eq!(app.event_title(), "Keep this event");
}

#[test]
fn draft_context_survives_refresh_and_collapse_keeps_account_folders() {
    let (mut app, _) = App::new();
    let workspace = Arc::new(Workspace {
        drafts: vec![draft("one"), draft("two")],
        drafts_revision: 3,
        ..Default::default()
    });
    app.workspace = workspace.clone();
    assert_eq!(
        app.sidebar_items()
            .iter()
            .filter(|i| matches!(i.action, Message::Draft(_)))
            .count(),
        2
    );
    let _ = app.handle(Message::DraftContext(
        "two".into(),
        iced::Point::new(90., 500.),
    ));
    let _ = app.handle(Message::Backend(Event::Workspace(workspace)));
    assert_eq!(app.composer.context.as_ref().unwrap().id, "two");
    let _ = app.handle(Message::DismissContext);
    let _ = app.handle(Message::ToggleDrafts);
    assert!(app.preferences.collapsed_drafts);
    assert!(
        !app.sidebar_items()
            .iter()
            .any(|i| matches!(i.action, Message::Draft(_)))
    );
    assert!(
        app.sidebar_items()
            .iter()
            .any(|i| matches!(i.action, Message::ToggleDrafts))
    );
}

#[test]
fn forward_completion_targets_only_its_request_and_does_not_replace_another_editor() {
    let (mut app, _) = App::new();
    app.selected = Some("original".into());
    app.composer.forward_pending = Some(("forward".into(), "original".into(), app.detail_revision));
    let forward = draft("forward");
    let state = Arc::new(DraftState {
        revision: 2,
        drafts: vec![forward.clone()],
    });
    let _ = app.forward_ready("obsolete".into(), Ok(state.clone()));
    assert!(app.composer.forward_pending.is_some());
    assert!(app.dialog.is_none());
    let _ = app.forward_ready("forward".into(), Ok(state));
    assert!(app.compose_visible());
    assert!(app.dialog.is_none());
    assert_eq!(app.composer.current.draft.id, "forward");
    assert!(app.composer.forward_pending.is_none());

    app.composer.forward_pending = Some(("older".into(), "original".into(), app.detail_revision));
    app.load_draft(draft("newer"));
    let state = Arc::new(DraftState {
        revision: 3,
        drafts: vec![draft("older"), draft("newer")],
    });
    let _ = app.forward_ready("older".into(), Ok(state));
    assert_eq!(app.composer.current.draft.id, "newer");
    assert!(app.compose_visible());
    assert!(app.dialog.is_none());
    assert!(app.workspace.drafts.iter().any(|d| d.id == "older"));
}

#[test]
fn failed_or_navigated_forward_keeps_navigation_and_retry_available() {
    let (mut app, _) = App::new();
    app.selected = Some("new-selection".into());
    app.composer.forward_pending = Some((
        "forward".into(),
        "old-selection".into(),
        app.detail_revision,
    ));
    let _ = app.forward_ready(
        "forward".into(),
        Ok(Arc::new(DraftState {
            revision: 1,
            drafts: vec![draft("forward")],
        })),
    );
    assert!(app.dialog.is_none());
    assert_eq!(app.selected.as_deref(), Some("new-selection"));
    assert!(app.notice.as_ref().unwrap().0.contains("Drafts"));
    app.composer.forward_pending =
        Some(("retry".into(), "new-selection".into(), app.detail_revision));
    let _ = app.forward_ready(
        "retry".into(),
        Err("Storage unavailable. Try again.".into()),
    );
    assert!(app.composer.forward_pending.is_none());
    assert!(app.notice.as_ref().unwrap().1);
    assert_eq!(app.workspace.drafts.len(), 1);
}

#[test]
fn forwarding_formatting_survives_native_editor_roundtrip_and_new_note() {
    let (mut app, _) = App::new();
    let (draft, _) = crate::compose::prepare_forward("fwd".into(), "work".into(), b"Subject: Sample\r\nContent-Type: text/html\r\n\r\n<p>First paragraph.</p><p>Second paragraph.</p>").unwrap();
    app.load_draft(draft);
    let draft = app.current_draft();
    assert!(
        draft
            .forward
            .as_ref()
            .unwrap()
            .render(&draft.body)
            .is_some()
    );
    app.composer
        .current
        .editor
        .perform(Rich::Edit(RichEdit::Paste("New note.\n".into())));
    let draft = app.current_draft();
    assert!(
        draft
            .forward
            .as_ref()
            .unwrap()
            .render(&draft.body)
            .unwrap()
            .contains("New note.")
    );
}

#[test]
fn independent_dialog_fields_cannot_replace_draft_recipients_or_cancel_autosave() {
    let (mut app, _) = App::new();
    let (sender, mut queue) = crate::engine::CommandSender::persistence_test_channel();
    app.tx = Some(sender);
    let mut original = draft("current");
    original.account_id = "work".into();
    original.cc = "copy@example.test".into();
    original.bcc = "private@example.test".into();
    original.subject = "Original subject".into();
    app.load_draft(original.clone());
    let _ = app.handle(Message::ComposeField("subject", "New subject".into()));
    let revision = app.composer.current.draft.revision;
    app.composer.current.dirty = Some(Instant::now() - std::time::Duration::from_secs(2));
    app.open(Dialog::Event);
    let _ = app.handle(Message::Field("subject", "Other form".into()));
    let _ = app.handle(Message::EventEditor(editor::Event::Title(
        "Calendar title".into(),
    )));
    let _ = app.handle(Message::Tick);
    let Command::AutoSaveDraft(saved) = queue.try_recv().unwrap() else {
        panic!("The draft must save even when another form is visible");
    };
    assert_eq!(saved.id, original.id);
    assert_eq!(saved.account_id, original.account_id);
    assert_eq!(saved.to, original.to);
    assert_eq!(saved.cc, original.cc);
    assert_eq!(saved.bcc, original.bcc);
    assert_eq!(saved.subject, "New subject");
    assert_eq!(saved.body.trim(), original.body);
    assert_eq!(saved.revision, revision);
    assert!(app.composer.current.dirty.is_none());
    let _ = app.draft_saved("current".into(), revision, Err("Disk full".into()));
    assert!(app.composer.current.dirty.is_some());
    assert_eq!(app.dialog, Some(Dialog::Event));
    assert_eq!(app.event_title(), "Calendar title");
    assert_eq!(app.field("subject"), "Other form");
    assert_eq!(app.current_draft().bcc, original.bcc);
}

#[test]
fn late_attachment_picker_uses_latest_owned_draft_even_under_another_dialog() {
    let (mut app, _) = App::new();
    let (sender, mut queue) = crate::engine::CommandSender::network_test_channel();
    app.tx = Some(sender);
    app.load_draft(draft("current"));
    let captured = app.current_draft();
    let _ = app.handle(Message::ComposeField("subject", "Latest subject".into()));
    app.open(Dialog::Event);
    let paths = vec![std::path::PathBuf::from("fictional-picked-file.txt")];
    app.attach_chosen(captured, paths.clone());
    let Command::AddDraftFiles(saved, files) = queue.try_recv().unwrap() else {
        panic!("Expected an attachment import for its original draft");
    };
    assert_eq!(saved.id, "current");
    assert_eq!(saved.subject, "Latest subject");
    assert_eq!(saved.body.trim(), "Keep my words");
    assert_eq!(files, paths);
    assert_eq!(app.dialog, Some(Dialog::Event));
}

#[test]
fn draft_submission_retires_hidden_session_without_clearing_another_form() {
    let (mut app, _) = App::new();
    app.load_draft(draft("current"));
    app.composer.current.dirty = Some(Instant::now());
    app.open(Dialog::Event);
    let _ = app.handle(Message::EventEditor(editor::Event::Title(
        "Keep this calendar edit".into(),
    )));
    let _ = app.handle(Message::Backend(Event::SubmissionQueued(
        "current".into(),
        1,
    )));
    assert!(
        app.composer.current.dirty.is_some(),
        "Older receipts cannot retire newer edits"
    );
    let _ = app.handle(Message::Backend(Event::SubmissionQueued(
        "current".into(),
        2,
    )));
    assert!(app.composer.current.draft.id.is_empty());
    assert!(app.composer.current.dirty.is_none());
    assert_eq!(app.dialog, Some(Dialog::Event));
    assert_eq!(app.event_title(), "Keep this calendar edit");
    let _ = app.draft_saved("current".into(), 2, Err("Obsolete save".into()));
    assert!(app.composer.current.dirty.is_none());
}

#[test]
fn compose_field_changes_are_isolated_validated_and_blocked_while_sending() {
    let (mut app, _) = App::new();
    app.load_draft(draft("current"));
    let revision = app.composer.current.draft.revision;
    app.composer.current.dirty = None;
    let _ = app.handle(Message::ComposeField("to", "friend@example.com".into()));
    let _ = app.handle(Message::ComposeField(
        "password",
        "Never a draft field".into(),
    ));
    assert_eq!(app.composer.current.draft.revision, revision);
    assert!(app.composer.current.dirty.is_none());
    let _ = app.handle(Message::Field("subject", "Unrelated form state".into()));
    assert!(app.compose_field("subject").is_empty());
    app.busy.insert("send:current".into());
    let _ = app.handle(Message::ComposeField("to", "changed@example.test".into()));
    assert_eq!(app.compose_field("to"), "friend@example.com");
    app.open(Dialog::Event);
    let _ = app.handle(Message::ComposeField("to", "late@example.test".into()));
    let _ = app.handle(Message::EventEditor(editor::Event::Title(
        "Editable while sending".into(),
    )));
    assert_eq!(app.compose_field("to"), "friend@example.com");
    assert_eq!(app.event_title(), "Editable while sending");
}

#[test]
fn hidden_draft_close_waits_for_pending_save_then_the_newest_revision() {
    let (mut app, _) = App::new();
    let (sender, mut queue) = crate::engine::CommandSender::persistence_test_channel();
    app.tx = Some(sender);
    app.load_draft(draft("current"));
    let _ = app.handle(Message::ComposeField("subject", "First edit".into()));
    app.composer.current.dirty = Some(Instant::now() - std::time::Duration::from_secs(2));
    app.autosave_draft();
    let Command::AutoSaveDraft(first) = queue.try_recv().unwrap() else {
        panic!("Expected autosave")
    };
    let _ = app.handle(Message::ComposeField("subject", "Newest edit".into()));
    app.composer.current.dirty = Some(Instant::now() - std::time::Duration::from_secs(2));
    app.autosave_draft();
    assert!(
        queue.try_recv().is_err(),
        "Coalesce behind the pending save"
    );
    app.open(Dialog::Event);
    let window = iced::window::Id::unique();
    assert!(app.defer_draft_exit(Exit::Window(window)));
    assert!(
        queue.try_recv().is_err(),
        "Close observes the existing save"
    );
    let _ = app.draft_saved(
        first.id.clone(),
        first.revision,
        Ok(Arc::new(DraftState {
            revision: 1,
            drafts: vec![first],
        })),
    );
    let Command::AutoSaveDraft(newest) = queue.try_recv().unwrap() else {
        panic!("Save latest before close")
    };
    assert_eq!(newest.subject, "Newest edit");
    assert_eq!(app.composer.current.pending, Some(newest.revision));
    let _ = app.draft_saved(
        "current".into(),
        newest.revision - 1,
        Err("Late old error".into()),
    );
    assert_eq!(app.composer.current.pending, Some(newest.revision));
    assert!(app.composer.close.is_some());
    let _ = app.draft_saved("current".into(), newest.revision, Err("Disk full".into()));
    assert!(app.composer.close.is_none(), "Failure cancels close");
    assert!(app.composer.current.dirty.is_some());
    assert_eq!(app.dialog, Some(Dialog::Event));
    assert_eq!(app.current_draft().subject, "Newest edit");
    assert!(app.defer_draft_exit(Exit::Window(window)));
    let Command::AutoSaveDraft(saved) = queue.try_recv().unwrap() else {
        panic!("close retries latest draft")
    };
    assert!(saved.revision > newest.revision);
    assert_eq!(
        saved,
        Draft {
            revision: saved.revision,
            ..newest
        }
    );
}

#[test]
fn switching_drafts_preserves_latest_text_fields_and_pending_save_identity() {
    let (mut app, _) = App::new();
    let (sender, mut queue) = crate::engine::CommandSender::persistence_test_channel();
    app.tx = Some(sender);
    app.load_draft(draft("one"));
    let _ = app.handle(Message::ComposeField("subject", "First edited".into()));
    app.load_draft(draft("two"));
    assert_eq!(app.composer.current.draft.id, "two");
    let Command::AutoSaveDraft(first) = queue.try_recv().unwrap() else {
        panic!("Save parked draft")
    };
    let _ = app.handle(Message::ComposeField("bcc", "private@example.test".into()));
    // A late acknowledgment can update attachment metadata, never the new editor.
    let _ = app.draft_saved(
        "one".into(),
        first.revision,
        Ok(Arc::new(DraftState {
            revision: 1,
            drafts: vec![first.clone()],
        })),
    );
    assert_eq!(app.compose_field("bcc"), "private@example.test");
    app.load_draft(draft("one"));
    assert_eq!(app.compose_field("subject"), "First edited");
    assert_eq!(app.current_draft().body.trim(), "Keep my words");
    assert!(app.composer.parked.contains_key("two"));
    let Command::AutoSaveDraft(second) = queue.try_recv().unwrap() else {
        panic!("Save second parked draft")
    };
    assert_eq!(second.bcc, "private@example.test");
    let _ = app.draft_saved(
        "two".into(),
        second.revision,
        Err("Fixture disk full".into()),
    );
    assert_eq!(app.composer.current.draft.id, "one");
    assert!(app.composer.parked["two"].dirty.is_some());
    let window = iced::window::Id::unique();
    assert!(app.defer_draft_exit(Exit::Window(window)));
    assert!(
        matches!(queue.try_recv().unwrap(), Command::AutoSaveDraft(saved) if saved.id == "two")
    );
}

#[test]
fn changing_tabs_is_immediate_and_returns_to_the_owned_draft_before_save_finishes() {
    let (mut app, _) = App::new();
    let (sender, mut queue) = crate::engine::CommandSender::persistence_test_channel();
    app.tx = Some(sender);
    app.load_draft(draft("one"));
    let _ = app.handle(Message::ComposeField(
        "subject",
        "Unacknowledged edit".into(),
    ));
    let _ = app.handle(Message::Tab(Tab::Calendar));
    assert_eq!(app.tab, Tab::Calendar);
    assert!(!app.compose_visible());
    assert_eq!(app.composer.resume.as_deref(), Some("one"));
    let Command::AutoSaveDraft(saved) = queue.try_recv().unwrap() else {
        panic!("Save parked draft")
    };
    assert_eq!(app.composer.parked["one"].pending, Some(saved.revision));
    let _ = app.handle(Message::Tab(Tab::Mail));
    assert!(app.compose_visible());
    assert_eq!(app.compose_field("subject"), "Unacknowledged edit");
    assert_eq!(app.composer.current.pending, Some(saved.revision));
    let _ = app.draft_saved(
        "one".into(),
        saved.revision,
        Err("Fixture disk full".into()),
    );
    assert!(app.compose_visible());
    assert!(app.composer.current.dirty.is_some());
}

#[test]
fn folder_filter_page_and_selection_navigation_park_the_editor_without_losing_text() {
    for message in [
        Message::Folder("Archive".into()),
        Message::Account(Some("another-account".into())),
        Message::Filter(MailFilter::Unread),
        Message::Sort(MailSort::Oldest),
        Message::NextPage(true),
        Message::Starred,
        Message::ToggleSelection,
    ] {
        let (mut app, _) = App::new();
        let (sender, mut saves) = crate::engine::CommandSender::persistence_test_channel();
        app.tx = Some(sender);
        app.load_draft(draft("owned"));
        let _ = app.handle(Message::ComposeField("subject", "Unsent reply".into()));
        let _ = app.handle(message);
        assert!(!app.compose_visible());
        assert_eq!(app.owned_draft("owned").unwrap().subject, "Unsent reply");
        assert!(
            matches!(saves.try_recv().unwrap(), Command::AutoSaveDraft(saved)
            if saved.id == "owned" && saved.body.trim() == "Keep my words")
        );
    }
}

#[test]
fn late_reader_results_cannot_reopen_a_reply_or_cancel_pending_close() {
    for through_composer in [false, true] {
        let (mut app, _) = App::new();
        let mut reply = draft("reply");
        reply.reply_context = Some(ReplyContext {
            account_id: "account".into(),
            mail_id: "original".into(),
            quote: "Original message".into(),
            include_quote: true,
        });
        app.load_draft(reply);
        app.park_composer();
        app.selected = Some("original".into());
        app.composer.dismissed_for = None;
        let window = iced::window::Id::unique();
        if through_composer {
            app.composer.close = Some(window);
        } else {
            app.pending_close = Some(window);
        }
        app.restore_reply();
        assert!(!app.compose_visible());
        assert!(app.composer.parked.contains_key("reply"));
        assert_eq!(app.composer.close.or(app.pending_close), Some(window));
    }
}

#[test]
fn closing_waits_for_every_parked_draft_and_preserves_the_latest_revision() {
    let (mut app, _) = App::new();
    let (sender, mut saves) = crate::engine::CommandSender::persistence_test_channel();
    app.tx = Some(sender);
    app.bulk.stopped = true;
    for id in ["one", "two", "three", "four"] {
        app.load_draft(draft(id));
    }
    let window = iced::window::Id::unique();
    assert!(app.defer_draft_exit(Exit::Window(window)));
    let mut drafts = vec![];
    while let Ok(command) = saves.try_recv() {
        let Command::AutoSaveDraft(saved) = command else {
            panic!("Expected an autosave")
        };
        drafts.push(saved);
    }
    assert_eq!(drafts.len(), 4);
    for (i, saved) in drafts.iter().enumerate() {
        let _ = app.draft_saved(
            saved.id.clone(),
            saved.revision,
            Ok(Arc::new(DraftState {
                revision: i as u64 + 1,
                drafts: drafts.clone(),
            })),
        );
        if i < drafts.len() - 1 {
            assert_eq!(
                app.composer.close,
                Some(window),
                "An earlier saved draft must not end close"
            );
            assert!(app.composer.pending());
        }
    }
    assert!(!app.composer.pending());
    assert!(app.composer.close.is_none());
    assert!(app.pending_close.is_none());
}

#[test]
fn mailto_opens_an_owned_inline_draft_and_ignores_supplied_headers() {
    let (mut app, _) = App::new();
    app.load_draft(draft("already-open"));
    let revision = app.html_reader.generation;
    let _ = app.handle(Message::Html(html_reader::Message::Backend(crate::html_render::Event::Link(revision,
        "mailto:friend%40example.test?subject=untrusted&bcc=hidden@example.test&attachment=/private/file".into()))));
    assert!(app.compose_visible());
    assert!(app.dialog.is_none());
    assert_ne!(app.composer.current.draft.id, "already-open");
    assert!(app.composer.parked.contains_key("already-open"));
    assert_eq!(app.compose_field("to"), "friend@example.test");
    assert!(app.compose_field("subject").is_empty());
    assert!(app.compose_field("bcc").is_empty());
    assert!(app.composer.current.draft.attachments.is_empty());
    assert!(app.composer.current.dirty.is_some());
}

#[test]
fn desktop_mailto_prefills_every_draft_field() {
    let (mut app, _) = App::new();
    app.load_draft(draft("already-open"));
    let _ = app.compose_mailto(
        "mailto:friend@example.test?cc=copy@example.test&subject=Hello&bcc=hidden@example.test\
         &body=This%20is%20the%20body.%0D%0ASecond%20line&attachment=/private/file",
    );
    assert!(app.compose_visible());
    assert!(app.composer.parked.contains_key("already-open"));
    assert_eq!(app.compose_field("to"), "friend@example.test");
    assert_eq!(app.compose_field("cc"), "copy@example.test");
    assert_eq!(app.compose_field("bcc"), "hidden@example.test");
    assert!(
        app.composer.current.show_recipients,
        "Bcc is shown before sending"
    );
    assert_eq!(app.compose_field("subject"), "Hello");
    assert_eq!(app.current_draft().body, "This is the body.\nSecond line");
    assert!(app.composer.current.draft.attachments.is_empty());
    assert!(app.composer.current.dirty.is_some());
}

#[test]
fn desktop_mailto_ignores_other_links() {
    let (mut app, _) = App::new();
    let _ = app.compose_mailto("https://example.test");
    assert!(!app.compose_visible());
}

#[test]
fn activation_opens_a_draft_for_each_queued_mailto() {
    let (mut app, _) = App::new();
    let signal = crate::activation::Signal::default();
    app.activation = Some(signal.clone());
    let generation = signal
        .request_compose("mailto:friend@example.test".into())
        .expect("open accepted");
    let _ = app.activate(generation);
    assert!(app.compose_visible());
    assert_eq!(app.compose_field("to"), "friend@example.test");
    assert!(signal.take_compositions().is_empty());
    assert!(signal.try_close(), "the Open was acknowledged");
}

#[test]
fn launch_mailto_waits_for_the_workspace() {
    let (mut app, _) = App::new();
    app.pending_mailto = Some("mailto:friend@example.test".into());
    assert!(!app.compose_visible());
    let _ = app.handle(Message::Backend(Event::Workspace(Arc::new(
        app.workspace.as_ref().clone(),
    ))));
    assert!(app.pending_mailto.is_none());
    assert!(app.compose_visible());
    assert_eq!(app.compose_field("to"), "friend@example.test");
}

#[test]
fn explicit_save_waits_for_the_current_revision_and_does_not_acknowledge_other_drafts() {
    let (mut app, _) = App::new();
    let (tx, mut rx) = crate::engine::CommandSender::persistence_test_channel();
    app.tx = Some(tx);
    app.load_draft(draft("first"));
    app.close_composer();
    let Command::AutoSaveDraft(first) = rx.try_recv().unwrap() else {
        panic!("first save");
    };
    app.load_draft(draft("second"));
    app.close_composer();
    let Command::AutoSaveDraft(second) = rx.try_recv().unwrap() else {
        panic!("second save");
    };
    app.load_draft(first.clone());
    app.edit_compose_field("subject", "Latest requested save".into());
    app.save_current_draft();
    assert!(rx.try_recv().is_err());
    let _ = app.draft_saved(
        first.id.clone(),
        first.revision,
        Ok(Arc::new(DraftState {
            revision: 1,
            drafts: vec![first],
        })),
    );
    app.flush_draft_saves(true);
    let Command::SaveDraft(saved) = rx.try_recv().unwrap() else {
        panic!("explicit newest save");
    };
    assert_eq!(saved.subject, "Latest requested save");
    let _ = app.draft_saved(
        second.id.clone(),
        second.revision,
        Err("Storage unavailable".into()),
    );
    app.flush_draft_saves(true);
    assert!(
        matches!(rx.try_recv().unwrap(), Command::AutoSaveDraft(draft) if draft.id == "second")
    );
}

#[test]
fn late_reply_restore_keeps_an_explicit_selection_intact() {
    let (mut app, _) = App::new();
    let mut reply = draft("reply");
    reply.reply_context = Some(ReplyContext {
        account_id: "account".into(),
        mail_id: "original".into(),
        quote: String::new(),
        include_quote: true,
    });
    app.load_draft(reply);
    app.park_composer();
    app.composer.dismissed_for = None;
    app.selected = Some("original".into());
    app.mail_selection.mode = true;
    app.restore_reply();
    assert!(!app.compose_visible());
    assert!(app.mail_selection.mode);
}

#[test]
fn discard_waits_for_attachment_ownership_before_deleting_a_draft() {
    let (mut app, _) = App::new();
    let (tx, mut rx) = crate::engine::CommandSender::persistence_test_channel();
    app.tx = Some(tx);
    app.load_draft(draft("importing"));
    app.composer.io = Some("importing".into());
    app.review_discard_draft("importing".into());
    app.confirm_discard_draft();
    assert!(app.dialog.is_none());
    assert!(rx.try_recv().is_err());
    assert!(app.notice.as_ref().unwrap().0.contains("Finish attaching"));
    let _ = app.handle(Message::Backend(Event::DraftFiles(
        "importing".into(),
        Err("Unreadable file".into()),
    )));
    app.review_discard_draft("importing".into());
    app.confirm_discard_draft();
    assert!(matches!(rx.try_recv().unwrap(), Command::DeleteDraft(id) if id == "importing"));
}

#[test]
fn select_all_from_the_list_parks_its_reply_but_rejected_focus_keeps_the_editor() {
    let (mut app, _) = App::new();
    app.load_draft(draft("reply"));
    let _ = app.select_all_mail();
    assert!(app.compose_visible());
    assert!(!app.mail_selection.mode);
    app.list_focus = true;
    let _ = app.select_all_mail();
    assert!(!app.compose_visible());
    assert!(app.mail_selection.mode);
    assert_eq!(
        app.owned_draft("reply").unwrap().body.trim(),
        "Keep my words"
    );
}

#[test]
fn close_after_attachment_failure_stays_open_but_old_result_keeps_newer_dependency() {
    for current in [false, true] {
        let (mut app, _) = App::new();
        let (sender, _selection, _network) = engine::CommandSender::close_test_channels();
        app.tx = Some(sender);
        let window = iced::window::Id::unique();
        app.pending_close = Some(window);
        app.composer.close = Some(window);
        app.composer.io = Some("newer".into());
        let _ = app.update(Message::Backend(Event::DraftFiles(
            if current { "newer" } else { "older" }.into(),
            Err("Attachment unavailable; choose it again.".into()),
        )));
        assert_eq!(app.pending_close, (!current).then_some(window));
        assert_eq!(app.composer.close, (!current).then_some(window));
        assert_eq!(app.composer.io.as_deref(), (!current).then_some("newer"));
        assert!(
            app.notice
                .as_ref()
                .unwrap()
                .0
                .contains("Attachment unavailable")
        );
        let _ = app.update(Message::Backend(Event::BulkStopped(
            app.bulk.stop_generation,
        )));
        assert_eq!(app.pending_close, (!current).then_some(window));
    }
}

#[test]
fn close_after_discard_failure_stays_open_but_old_result_keeps_newer_dependency() {
    for current in [false, true] {
        let (mut app, _) = App::new();
        let (sender, _selection, _network) = engine::CommandSender::close_test_channels();
        app.tx = Some(sender);
        let window = iced::window::Id::unique();
        app.load_draft(draft("newer"));
        app.composer.current.dirty = None;
        app.review_discard_draft("newer".into());
        app.composer.discard_pending = true;
        app.pending_close = Some(window);
        app.composer.close = Some(window);
        let _ = app.update(Message::Backend(Event::DraftDeleted(
            if current { "newer" } else { "older" }.into(),
            Err("Draft could not be discarded; retry.".into()),
        )));
        assert_eq!(app.pending_close, (!current).then_some(window));
        assert_eq!(app.composer.close, (!current).then_some(window));
        assert_eq!(app.composer.discard_pending, !current);
        assert_eq!(app.dialog, Some(Dialog::DiscardDraft));
        assert_eq!(app.current_draft().body.trim(), "Keep my words");
        assert!(
            app.notice
                .as_ref()
                .unwrap()
                .0
                .contains("could not be discarded")
        );
        let _ = app.update(Message::Backend(Event::BulkStopped(
            app.bulk.stop_generation,
        )));
        assert_eq!(app.pending_close, (!current).then_some(window));
    }
}

#[test]
fn close_after_forward_failure_stays_open_but_old_result_keeps_newer_dependency() {
    for current in [false, true] {
        let (mut app, _) = App::new();
        let (sender, _selection, _network) = engine::CommandSender::close_test_channels();
        app.tx = Some(sender);
        let window = iced::window::Id::unique();
        app.pending_close = Some(window);
        app.composer.close = Some(window);
        app.composer.forward_pending = Some(("newer".into(), "source".into(), 1));
        let _ = app.update(Message::Backend(Event::ForwardDraft(
            if current { "newer" } else { "older" }.into(),
            Err("Forward could not be saved; retry.".into()),
        )));
        assert_eq!(app.pending_close, (!current).then_some(window));
        assert_eq!(app.composer.close, (!current).then_some(window));
        assert_eq!(app.composer.forward_pending.is_some(), !current);
        if current {
            assert!(
                app.notice
                    .as_ref()
                    .unwrap()
                    .0
                    .contains("could not be saved")
            );
        } else {
            assert!(
                app.notice.is_none(),
                "Obsolete failure must not replace newer intent"
            );
        }
        let _ = app.update(Message::Backend(Event::BulkStopped(
            app.bulk.stop_generation,
        )));
        assert_eq!(app.pending_close, (!current).then_some(window));
    }
}

fn reply_include(app: &App) -> Option<bool> {
    app.composer
        .current
        .draft
        .reply_context
        .as_ref()
        .map(|context| context.include_quote)
}

#[tokio::test]
async fn new_replies_include_the_original_by_default_and_reply_all_follows_the_preference() {
    let (mut app, _commands, _detail, _store) =
        crate::ui::mail_actions::tests::fixture_store().await;
    assert!(crate::model::Preferences::default().reply_include_original);
    let _ = app.handle(Message::Reply);
    assert_eq!(reply_include(&app), Some(true));
    assert!(app.current_draft().delivery_body().contains("Selectable"));

    let (mut app, _commands, _detail, _store) =
        crate::ui::mail_actions::tests::fixture_store().await;
    let _ = app.handle(Message::PrefReplyIncludeOriginal(false));
    let _ = app.handle(Message::ReplyAll);
    assert_eq!(reply_include(&app), Some(false));
    assert!(!app.current_draft().delivery_body().contains("Selectable"));
}

#[tokio::test]
async fn per_reply_override_changes_only_that_draft_and_not_the_preference() {
    let (mut app, _commands, _detail, _store) =
        crate::ui::mail_actions::tests::fixture_store().await;
    let _ = app.handle(Message::PrefReplyIncludeOriginal(false));
    let _ = app.handle(Message::Reply);
    assert_eq!(reply_include(&app), Some(false));
    let _ = app.handle(Message::IncludeOriginal(true));
    assert_eq!(reply_include(&app), Some(true));
    assert!(app.current_draft().delivery_body().contains("Selectable"));
    assert!(!app.preferences.reply_include_original);
}

#[tokio::test]
async fn changing_the_preference_never_rewrites_parked_or_saved_replies() {
    let (mut app, _commands, _detail, _store) =
        crate::ui::mail_actions::tests::fixture_store().await;
    let _ = app.handle(Message::Reply);
    let parked = app.composer.current.draft.id.clone();
    assert_eq!(reply_include(&app), Some(true));
    app.park_composer();
    app.composer.dismissed_for = None;
    let _ = app.handle(Message::PrefReplyIncludeOriginal(false));
    assert_eq!(
        app.owned_draft(&parked)
            .and_then(|draft| draft.reply_context)
            .map(|context| context.include_quote),
        Some(true)
    );
    let _ = app.handle(Message::Reply);
    assert_eq!(app.composer.current.draft.id, parked);
    assert_eq!(reply_include(&app), Some(true));

    // A reply saved before a restart keeps its own choice as well.
    let (mut app, _commands, detail, _store) =
        crate::ui::mail_actions::tests::fixture_store().await;
    let mut saved = draft("saved-reply");
    saved.account_id = detail.summary.account_id.clone();
    saved.reply_context = Some(ReplyContext {
        account_id: detail.summary.account_id.clone(),
        mail_id: detail.summary.id.clone(),
        quote: "Original message".into(),
        include_quote: false,
    });
    Arc::make_mut(&mut app.workspace).drafts = vec![saved];
    assert!(app.preferences.reply_include_original);
    let _ = app.handle(Message::Reply);
    assert_eq!(app.composer.current.draft.id, "saved-reply");
    assert_eq!(reply_include(&app), Some(false));
}

fn type_body(app: &mut App, text: &str) {
    for c in text.chars() {
        type_into(app, &c.to_string());
    }
}

fn chips(app: &App, index: usize) -> Vec<String> {
    app.composer.current.addresses[index]
        .chips
        .iter()
        .map(|chip| chip.text.clone())
        .collect()
}

/// Recipient entry text from a freshly drawn view.
fn entry(app: &App, field: &'static str, value: &str) -> Message {
    let index = address_index(field).expect("recipient field");
    Message::RecipientEntry(
        field,
        EntryInput {
            generation: app.composer.current.entries[index].generation,
            base: app.composer.current.addresses[index].entry.clone(),
            value: value.into(),
        },
    )
}

#[test]
fn keys_batched_before_a_redraw_never_repeat_a_chip() {
    let (mut app, _) = App::new();
    app.load_draft(Draft {
        to: String::new(),
        ..draft("current")
    });
    // Every key in one batch edits the input's own text from the last view.
    let batch = |app: &App| {
        let (generation, base) = (
            app.composer.current.entries[0].generation,
            app.composer.current.addresses[0].entry.clone(),
        );
        move |value: &str| {
            Message::RecipientEntry(
                "to",
                EntryInput {
                    generation,
                    base: base.clone(),
                    value: value.into(),
                },
            )
        }
    };
    let typed = batch(&app);
    for value in [
        "alex@example.com;",
        "alex@example.com; ",
        "alex@example.com; s",
        "alex@example.com; sa",
    ] {
        let _ = app.handle(typed(value));
    }
    assert_eq!(chips(&app, 0), ["alex@example.com"]);
    assert_eq!(app.composer.current.addresses[0].entry, "sa");
    assert_eq!(app.compose_field("to"), "alex@example.com, sa");

    // Deleting into the last chip and typing on, again before a redraw.
    let typed = batch(&app);
    for value in ["s", "", "", "x"] {
        let _ = app.handle(typed(value));
    }
    assert!(chips(&app, 0).is_empty());
    assert_eq!(app.composer.current.addresses[0].entry, "alex@example.comx");

    // An undo that the input has not been redrawn for yet.
    let typed = batch(&app);
    let _ = app.handle(typed("alex@example.comx;"));
    let _ = app.handle(ctrl_z("to", keyboard::Modifiers::COMMAND));
    assert_eq!(app.composer.current.addresses[0].entry, "alex@example.comx");
    let _ = app.handle(typed("alex@example.comx;y"));
    assert!(chips(&app, 0).is_empty());
    assert_eq!(
        app.composer.current.addresses[0].entry,
        "alex@example.comxy"
    );
}

fn ctrl_z(field: &'static str, modifiers: keyboard::Modifiers) -> Message {
    Message::Key(
        Key::Character("z".into()),
        modifiers,
        false,
        native_input::Focus {
            compose: true,
            field: Some(field),
            ..Default::default()
        },
    )
}

#[test]
fn word_deletion_removes_a_word_or_the_selection() {
    let (mut app, _) = App::new();
    app.load_draft(Draft {
        body: "alpha beta gamma".into(),
        ..draft("current")
    });
    let delete = |app: &mut App, edit| {
        let _ = app.handle(Message::Editor(Rich::Edit(edit)));
    };
    let _ = app.handle(Message::Editor(Rich::Move(RichMotion::DocumentEnd)));
    delete(&mut app, RichEdit::DeleteWordBackward);
    assert_eq!(app.composer.current.editor.text(), "alpha beta ");
    let _ = app.handle(Message::Editor(Rich::Move(RichMotion::DocumentStart)));
    delete(&mut app, RichEdit::DeleteWordForward);
    assert_eq!(app.composer.current.editor.text(), " beta ");
    let _ = app.handle(Message::Editor(Rich::SelectAll));
    delete(&mut app, RichEdit::DeleteWordBackward);
    assert_eq!(app.composer.current.editor.text(), "");
    let _ = app.handle(Message::ComposeHistory("compose-body", Step::Undo));
    assert_eq!(app.composer.current.editor.text(), " beta ");
}

#[test]
fn body_undo_steps_back_a_word_at_a_time_and_redo_replays_it() {
    let (mut app, _) = App::new();
    app.load_draft(Draft {
        body: String::new(),
        ..draft("current")
    });
    type_body(&mut app, "Hello there");
    let revision = app.composer.current.draft.revision;
    app.composer.current.dirty = None;
    let _ = app.handle(Message::ComposeHistory("compose-body", Step::Undo));
    assert_eq!(app.composer.current.editor.text(), "Hello ");
    assert!(app.composer.current.draft.revision > revision);
    assert!(app.composer.current.dirty.is_some(), "autosave stores it");
    let _ = app.handle(Message::ComposeHistory("compose-body", Step::Undo));
    assert_eq!(app.composer.current.editor.text(), "");
    let _ = app.handle(Message::ComposeHistory("compose-body", Step::Undo));
    assert_eq!(app.composer.current.editor.text(), "");
    let _ = app.handle(Message::ComposeHistory("compose-body", Step::Redo));
    let _ = app.handle(Message::ComposeHistory("compose-body", Step::Redo));
    assert_eq!(app.composer.current.editor.text(), "Hello there");

    // A paste is its own step, and the cursor returns to where it was.
    let _ = app.handle(Message::Editor(Rich::Edit(RichEdit::Paste(
        " and more".into(),
    ))));
    type_body(&mut app, "!");
    let _ = app.handle(Message::ComposeHistory("compose-body", Step::Undo));
    assert_eq!(app.composer.current.editor.text(), "Hello there and more");
    let _ = app.handle(Message::ComposeHistory("compose-body", Step::Undo));
    assert_eq!(app.composer.current.editor.text(), "Hello there");
    type_body(&mut app, ".");
    assert_eq!(app.composer.current.editor.text(), "Hello there.");
    assert_eq!(app.current_draft().body, "Hello there.");
}

#[test]
fn moving_the_cursor_ends_a_typing_step() {
    let (mut app, _) = App::new();
    app.load_draft(Draft {
        body: String::new(),
        ..draft("current")
    });
    type_body(&mut app, "ab");
    let _ = app.handle(Message::Editor(Rich::Move(RichMotion::Left)));
    type_body(&mut app, "c");
    assert_eq!(app.composer.current.editor.text(), "acb");
    let _ = app.handle(Message::ComposeHistory("compose-body", Step::Undo));
    assert_eq!(app.composer.current.editor.text(), "ab");
}

#[test]
fn ctrl_z_undoes_the_focused_field_and_never_runs_a_remapped_action() {
    let (mut app, _) = App::new();
    app.load_draft(draft("current"));
    app.preferences
        .shortcuts
        .remap(Action::Settings, "Mod+Z".into())
        .expect("free chord");
    let _ = app.handle(Message::ComposeField("subject", "Plans".into()));
    type_body(&mut app, "New ");
    let body = app.composer.current.editor.text();
    let _ = app.handle(ctrl_z("subject", keyboard::Modifiers::COMMAND));
    assert_eq!(app.tab, Tab::Mail);
    assert_eq!(app.compose_field("subject"), "");
    assert_eq!(app.composer.current.editor.text(), body);
    let _ = app.handle(ctrl_z(
        "subject",
        keyboard::Modifiers::COMMAND | keyboard::Modifiers::SHIFT,
    ));
    assert_eq!(app.compose_field("subject"), "Plans");
    assert_eq!(app.tab, Tab::Mail);
}

#[test]
fn pasted_and_typed_recipient_lists_become_chips_in_the_draft_value() {
    let (mut app, _) = App::new();
    app.load_draft(Draft {
        to: String::new(),
        ..draft("current")
    });
    let _ = app.handle(entry(
        &app,
        "to",
        "a@example.com;b@example.com, c@example.com; d@exa",
    ));
    assert_eq!(
        chips(&app, 0),
        ["a@example.com", "b@example.com", "c@example.com"]
    );
    assert_eq!(app.composer.current.addresses[0].entry, "d@exa");
    assert_eq!(
        app.compose_field("to"),
        "a@example.com, b@example.com, c@example.com, d@exa"
    );
    let _ = app.handle(entry(&app, "to", "d@example.com"));
    let _ = app.handle(Message::CommitRecipients("to"));
    assert_eq!(chips(&app, 0).len(), 4);
    assert_eq!(app.composer.current.addresses[0].entry, "");
    let draft = app.current_draft();
    let mailboxes = crate::compose::recipients(&draft.to, "To").expect("sendable");
    assert_eq!(mailboxes.len(), 4);
}

#[test]
fn removing_and_reopening_chips_is_undoable() {
    let (mut app, _) = App::new();
    app.load_draft(Draft {
        to: "a@example.com, Sam <sam@example.com>, c@example.com".into(),
        ..draft("current")
    });
    assert_eq!(chips(&app, 0).len(), 3);
    // A position whose text changed since the view was drawn is ignored.
    let _ = app.handle(Message::RemoveRecipient("to", 1, "c@example.com".into()));
    assert_eq!(chips(&app, 0).len(), 3);
    let _ = app.handle(Message::RemoveRecipient(
        "to",
        1,
        "Sam <sam@example.com>".into(),
    ));
    assert_eq!(app.compose_field("to"), "a@example.com, c@example.com");
    // Backspace in an empty entry reports an unchanged empty value.
    let _ = app.handle(entry(&app, "to", ""));
    assert_eq!(chips(&app, 0), ["a@example.com"]);
    assert_eq!(app.composer.current.addresses[0].entry, "c@example.com");
    assert_eq!(app.compose_field("to"), "a@example.com, c@example.com");
    let _ = app.handle(ctrl_z("to", keyboard::Modifiers::COMMAND));
    assert_eq!(chips(&app, 0), ["a@example.com", "c@example.com"]);
    let _ = app.handle(ctrl_z("to", keyboard::Modifiers::COMMAND));
    assert_eq!(
        app.compose_field("to"),
        "a@example.com, Sam <sam@example.com>, c@example.com"
    );
    assert_eq!(chips(&app, 0).len(), 3);
}

#[test]
fn leaving_a_recipient_field_turns_its_text_into_a_chip() {
    let (mut app, _) = App::new();
    app.load_draft(Draft {
        to: String::new(),
        ..draft("current")
    });
    let _ = app.handle(Message::ShowRecipients);
    let _ = app.handle(entry(&app, "to", "alex"));
    let _ = app.handle(entry(&app, "cc", "copy@example.com"));
    let revision = app.composer.current.draft.revision;
    // Clicking within Cc keeps its entry; To loses focus and becomes a chip.
    let _ = app.handle(Message::NativeFocus(Some("cc")));
    assert_eq!(chips(&app, 0), ["alex"]);
    assert!(!app.composer.current.addresses[0].chips[0].valid);
    assert_eq!(app.composer.current.addresses[1].entry, "copy@example.com");
    assert_eq!(
        app.composer.current.draft.revision, revision,
        "value unchanged"
    );
    let _ = app.handle(Message::Key(
        Key::Named(keyboard::key::Named::Tab),
        keyboard::Modifiers::empty(),
        false,
        native_input::Focus {
            compose: true,
            field: Some("cc"),
            ..Default::default()
        },
    ));
    assert_eq!(chips(&app, 1), ["copy@example.com"]);
    // Undo after leaving returns to the typed text.
    let _ = app.handle(ctrl_z("to", keyboard::Modifiers::COMMAND));
    assert!(chips(&app, 0).is_empty());
    assert_eq!(app.composer.current.addresses[0].entry, "");
}

#[test]
fn recipient_edits_and_undo_wait_while_sending_and_history_survives_parking() {
    let (mut app, _) = App::new();
    app.load_draft(draft("current"));
    let _ = app.handle(entry(&app, "to", "late@example.com"));
    assert_eq!(
        app.compose_field("to"),
        "friend@example.com, late@example.com"
    );
    app.busy.insert("send:current".into());
    let _ = app.handle(entry(&app, "to", "changed"));
    let _ = app.handle(Message::RemoveRecipient(
        "to",
        0,
        "friend@example.com".into(),
    ));
    let _ = app.handle(ctrl_z("to", keyboard::Modifiers::COMMAND));
    let _ = app.handle(Message::NativeFocus(None));
    assert_eq!(
        app.compose_field("to"),
        "friend@example.com, late@example.com"
    );
    assert_eq!(app.composer.current.addresses[0].entry, "late@example.com");
    app.busy.remove("send:current");

    app.load_draft(draft("other"));
    app.load_draft(draft("current"));
    assert_eq!(app.composer.current.addresses[0].entry, "late@example.com");
    let _ = app.handle(ctrl_z("to", keyboard::Modifiers::COMMAND));
    assert_eq!(app.compose_field("to"), "friend@example.com");
}

fn blank(app: &mut App) {
    app.load_draft(Draft {
        body: String::new(),
        ..draft("current")
    });
}

fn press_tool(app: &mut App, tool: iced_cube::formatting_toolbar::Tool) {
    use iced_cube::{formatting_toolbar::Event, toolbar};
    let _ = app.handle(Message::Formatting(Event::Toolbar(toolbar::Event::Press(
        tool,
    ))));
}

fn sending_account() -> Account {
    serde_json::from_value(serde_json::json!({"id":"work", "name":"Work",
        "email":"sender@example.test", "protocol":"Imap", "host":"imap.example.test",
        "port":993, "username":"sender", "smtp_host":"smtp.example.test", "smtp_port":465}))
    .expect("account")
}

/// The plain text and HTML parts a draft sends.
fn sent(draft: &Draft) -> (String, Option<String>) {
    let wire = crate::compose::build(&sending_account(), draft, vec![])
        .expect("build")
        .formatted();
    let parsed = shep_mail_core::mime::parse(&wire).expect("parse");
    let body = shep_mail_core::reader::extract(&parsed).expect("extract");
    (
        body.text.replace("\r\n", "\n").trim_end().to_owned(),
        body.html.into_iter().next().map(|part| part.source),
    )
}

#[test]
fn formatting_saves_html_beside_the_plain_body_and_reloads_as_formatted() {
    use iced_cube::formatting_toolbar::Tool;
    let (mut app, _) = App::new();
    blank(&mut app);
    type_body(&mut app, "Bring ");
    press_tool(&mut app, Tool::Bold);
    assert!(app.composer.toolbar.state.is_on(Tool::Bold));
    type_body(&mut app, "notes");
    press_tool(&mut app, Tool::Bold);
    type_body(&mut app, " please");
    let saved = app.current_draft();
    assert_eq!(saved.body, "Bring *notes* please");
    let html = saved.body_html.clone().expect("formatted");
    assert!(
        html.contains("Bring <strong>notes</strong> please"),
        "{html}"
    );
    assert!(app.composer.current.dirty.is_some());

    let (text, sent_html) = sent(&saved);
    assert_eq!(text, "Bring *notes* please");
    assert!(sent_html.expect("html part").contains(&html));

    app.load_draft(draft("other"));
    app.composer.parked.clear();
    app.load_draft(saved.clone());
    let reloaded = &app.composer.current.editor;
    assert_eq!(reloaded.text(), "Bring notes please");
    assert!(reloaded.has_formatting());
    assert_eq!(app.current_draft().body_html, saved.body_html);
}

#[test]
fn an_unformatted_body_saves_and_sends_plain_text_only() {
    let (mut app, _) = App::new();
    blank(&mut app);
    type_body(&mut app, "Typed *stars* stay");
    let saved = app.current_draft();
    assert_eq!(saved.body, "Typed *stars* stay");
    assert_eq!(saved.body_html, None);
    assert_eq!(sent(&saved), ("Typed *stars* stay".into(), None));
}

#[test]
fn formatting_cleared_again_returns_the_draft_to_plain_text() {
    use iced_cube::formatting_toolbar::Tool;
    let (mut app, _) = App::new();
    blank(&mut app);
    type_body(&mut app, "Underlined");
    let _ = app.handle(Message::Editor(Rich::SelectAll));
    press_tool(&mut app, Tool::Underline);
    assert!(app.current_draft().body_html.is_some());
    press_tool(&mut app, Tool::Clear);
    let saved = app.current_draft();
    assert_eq!(saved.body, "Underlined");
    assert_eq!(saved.body_html, None);
}

#[test]
fn a_body_changed_without_its_html_reloads_as_the_plain_body() {
    let stale = Draft {
        body: "Rewritten on another device".into(),
        body_html: Some("<div><b>Old</b> text</div>".into()),
        ..draft("current")
    };
    let content = super::body::load(&stale);
    assert_eq!(content.text(), "Rewritten on another device");
    assert!(!content.has_formatting());
}

#[test]
fn a_formatted_reply_keeps_its_quote_plain_in_both_parts() {
    use iced_cube::formatting_toolbar::Tool;
    let (mut app, _) = App::new();
    app.load_draft(Draft {
        body: String::new(),
        account_id: "work".into(),
        reply_context: Some(ReplyContext {
            account_id: "work".into(),
            mail_id: "original".into(),
            quote: "\n\nOn Monday, Sender wrote:\n> Use <b>tags</b>".into(),
            include_quote: true,
        }),
        ..draft("current")
    });
    type_body(&mut app, "Agreed");
    let _ = app.handle(Message::Editor(Rich::SelectAll));
    press_tool(&mut app, Tool::Italic);
    let saved = app.current_draft();
    assert_eq!(saved.body, "_Agreed_");
    let (text, html) = sent(&saved);
    assert_eq!(
        text,
        "_Agreed_\n\nOn Monday, Sender wrote:\n> Use <b>tags</b>"
    );
    let html = html.expect("html part");
    assert!(html.contains("<em>Agreed</em>"), "{html}");
    assert!(html.contains("&gt; Use &lt;b&gt;tags&lt;/b&gt;"), "{html}");
}

#[test]
fn a_formatted_forward_note_saves_apart_from_the_original_and_reloads() {
    use iced_cube::formatting_toolbar::Tool;
    let (mut app, _) = App::new();
    let (forward, _) = crate::compose::prepare_forward(
        "fwd".into(),
        "work".into(),
        b"Subject: Sample\r\nContent-Type: text/html\r\n\r\n<p>First <i>paragraph</i>.</p>",
    )
    .expect("forward");
    let original = forward.forward.clone().expect("quote");
    app.load_draft(Draft {
        to: "friend@example.com".into(),
        ..forward
    });
    press_tool(&mut app, Tool::Bold);
    type_body(&mut app, "Please review");
    let saved = app.current_draft();
    assert!(saved.body.starts_with("*Please review*\n\n"));
    assert!(saved.body.ends_with(&original.text));
    assert_eq!(saved.forwarded_note(), Some("*Please review*\n\n"));
    let note = saved.body_html.clone().expect("note html");
    assert!(note.contains("<strong>Please review</strong>"), "{note}");
    assert!(!note.contains("Forwarded message"), "{note}");
    let (text, html) = sent(&saved);
    assert!(text.starts_with("*Please review*"));
    let html = html.expect("html part");
    assert!(
        html.contains(&note) && html.contains("<i>paragraph</i>"),
        "{html}"
    );

    let reloaded = super::body::load(&saved);
    assert_eq!(reloaded.plain_text(), saved.body);
    assert!(reloaded.has_formatting());
}

#[test]
fn the_link_shortcut_opens_the_toolbar_field_and_its_address_links_the_word() {
    use iced_cube::formatting_toolbar::Event;
    let (mut app, _) = App::new();
    blank(&mut app);
    type_body(&mut app, "docs");
    let _ = app.handle(Message::Editor(Rich::SelectAll));
    let _ = app.handle(Message::Editor(Rich::RequestLink));
    assert_eq!(app.composer.toolbar.state.link(), Some(""));
    let _ = app.handle(Message::Formatting(Event::LinkChanged(
        "example.test/docs".into(),
    )));
    let _ = app.handle(Message::Formatting(Event::LinkSubmit));
    assert_eq!(app.composer.toolbar.state.link(), None);
    let saved = app.current_draft();
    assert_eq!(saved.body, "docs <https://example.test/docs>");
    assert!(
        saved
            .body_html
            .expect("html")
            .contains("<a href=\"https://example.test/docs\">docs</a>")
    );
}

#[test]
fn formatting_waits_while_the_draft_is_sending() {
    use iced_cube::formatting_toolbar::Tool;
    let (mut app, _) = App::new();
    blank(&mut app);
    type_body(&mut app, "Locked");
    let _ = app.handle(Message::Editor(Rich::SelectAll));
    app.busy.insert("send:current".into());
    press_tool(&mut app, Tool::Bold);
    type_body(&mut app, "x");
    assert_eq!(app.current_draft().body, "Locked");
    assert_eq!(app.current_draft().body_html, None);
}

#[test]
fn turning_formatting_shortcuts_off_clears_them_and_the_toolbar_hints() {
    let (mut app, _) = App::new();
    blank(&mut app);
    let _ = app.handle(Message::FormattingShortcutsOff);
    for (action, _) in Action::FORMATTING {
        assert_eq!(app.preferences.shortcuts.key(action), "");
    }
    let _ = app.sync_formatting();
    let tooltips = app.composer.toolbar.state.toolbar();
    assert!(
        format!("{tooltips:?}").contains("Bold") && !format!("{tooltips:?}").contains("Ctrl+B")
    );
    let _ = app.handle(Message::ResetShortcuts);
    assert_eq!(app.preferences.shortcuts.key(Action::Bold), "Mod+B");
}
