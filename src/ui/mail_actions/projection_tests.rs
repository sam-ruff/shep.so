use super::super::counts::tests::{admit, finish_read};
use super::super::tests::{fixture_store, next};
use super::*;
use crate::store::Store;

async fn destination(app: &mut App, store: &Store, account: &str, folder: &str) {
    app.query.account = Some(account.into());
    app.query.folder = folder.into();
    let mut query = app.query.clone();
    query.project_moves = app.mail_actions.projected_moves();
    query.observe = app.mail_actions.observed_ids();
    if let Some(id) = &app.selected
        && !query.observe.contains(id)
    {
        query.observe.push(id.clone());
    }
    query.observe_bulk = app.bulk_observed_ids();
    let page = Arc::new(store.query(query).await.unwrap());
    let _ = app.handle(Message::Backend(Event::Page(app.generation, page, false)));
}
async fn stored_original() -> crate::store::Store {
    let store = Store::memory().unwrap();
    store
        .upsert(vec![
            parse_mail(
                "fixture",
                "42.7",
                "INBOX",
                b"From: fixture@example.test\r\nSubject: Actions\r\n\r\nSelectable unchanged body"
                    .to_vec(),
                true,
                false,
            )
            .unwrap(),
        ])
        .await
        .unwrap();
    store
}

fn legacy_inflight_move(app: &mut App, mail: Mail, destination: &str) {
    let neighbours = app.removal_neighbors(&mail.id);
    let id = mail.id.clone();
    let toast = app
        .action_toasts
        .add(&mail.account_id, destination, Instant::now());
    app.remember_move(toast, &mail);
    app.mail_actions.moves.insert(
        id.clone(),
        PendingMove {
            toast,
            mail,
            recovered: None,
            destination: destination.into(),
            request: None,
        },
    );
    app.dispatch_move(&id);
    app.invalidate_action_snapshot();
    app.project_mail_flags();
    app.select_after_removal(&id, neighbours);
}

#[tokio::test]
async fn durable_retarget_waits_for_checked_prior_identity_and_undo_uses_actual_dispatch_source() {
    use crate::mail_actions::journal::{MoveRecord, MoveStage};
    let (mut app, mut commands, detail, store) = fixture_store().await;
    let original = detail.summary.clone();
    let fingerprint = store
        .message_fingerprint(original.id.clone())
        .await
        .unwrap();
    let prior = MoveRecord::new(
        original.clone(),
        MoveReceipt::server(&original, "fixture", "Archive", None, fingerprint.clone()),
    );
    store.prepare_mail_move(prior.clone()).await.unwrap();
    app.query.folder.clear();
    app.set_mail_page(Arc::new(store.query(app.query.clone()).await.unwrap()));
    app.cache_detail(detail.clone());
    app.move_mail(original.clone(), "Projects".into());
    let Command::AdmitMail(rejected, captured, action, lineage) =
        next(&mut commands).expect("retarget input")
    else {
        panic!("Expected local admission")
    };
    let refused = store
        .start_observed_mail_action(
            rejected.clone(),
            captured,
            action,
            lineage.expect("source proof"),
        )
        .await;
    assert!(
        refused.is_err(),
        "An unresolved legacy move cannot authorise a guessed source"
    );
    assert!(store.bulk_job(rejected.clone()).await.is_err());
    app.mail_admitted(
        rejected,
        refused.map(Arc::new).map_err(|error| error.to_string()),
    );
    assert!(app.notice.as_ref().is_some_and(|(_, error, _)| *error));

    let mut receipt = prior.receipt.clone();
    receipt.current = MoveReceipt::server(
        &original,
        "fixture",
        "Archive",
        Some("91.5".into()),
        fingerprint.clone(),
    )
    .current;
    let prior = store
        .checkpoint_mail_move(prior, MoveStage::Committed, receipt)
        .await
        .unwrap();
    let prior = store.commit_mail_move_cache(prior).await.unwrap();
    let physical = prior
        .receipt
        .current
        .as_ref()
        .expect("checked Archive identity")
        .clone();
    app.move_recovered(&prior);
    destination(&mut app, &store, "fixture", "Archive").await;
    app.move_mail(physical.clone(), "Projects".into());
    let (id, admitted) = admit(&store, &mut commands).await;
    destination(&mut app, &store, "fixture", "Projects").await;
    assert_eq!((app.page.total, app.page.rows.len()), (1, 1));
    assert_eq!(
        app.page.inbox_unread.get("fixture").copied().unwrap_or(0),
        0
    );
    assert_eq!(app.page.rows[0].folder, "Projects");
    assert_eq!(
        app.detail.as_ref().expect("retained reader").body,
        detail.body
    );
    app.mail_admitted(id.clone(), Ok(Arc::new(admitted)));
    let item = store
        .claim_bulk_item(id.clone())
        .await
        .unwrap()
        .expect("new dispatch");
    assert_eq!(
        item.original.as_ref().expect("dispatch source").id,
        physical.id
    );

    let moving = MoveRecord::new(
        physical.clone(),
        MoveReceipt::server(&physical, "fixture", "Projects", None, fingerprint.clone()),
    );
    store.prepare_mail_move(moving.clone()).await.unwrap();
    let mut receipt = moving.receipt.clone();
    receipt.current = MoveReceipt::server(
        &physical,
        "fixture",
        "Projects",
        Some("92.8".into()),
        fingerprint,
    )
    .current;
    let moving = store
        .checkpoint_mail_move(moving, MoveStage::Committed, receipt)
        .await
        .unwrap();
    let moving = store.commit_mail_move_cache(moving).await.unwrap();
    let job = store
        .finish_bulk_item(
            item,
            Ok(crate::bulk::Receipt::Move(Box::new(moving.receipt))),
        )
        .await
        .unwrap();
    app.bulk_event(Event::BulkUpdate(Arc::new(job)));
    destination(&mut app, &store, "fixture", "Projects").await;
    assert_eq!((app.page.total, app.page.rows.len()), (1, 1));
    assert_eq!(
        app.detail.as_ref().expect("confirmed reader").body,
        detail.body
    );
    let tokens = app
        .action_toasts
        .current
        .as_ref()
        .expect("Undo action")
        .undo_tokens();
    app.undo_combined_actions(tokens);
    let Command::BulkUndo(undo) = next(&mut commands).expect("ordered Undo") else {
        panic!("Expected durable Undo")
    };
    assert_eq!(undo, id);
    store.request_bulk_undo(undo.clone()).await.unwrap();
    let inverse = store
        .claim_bulk_item(undo)
        .await
        .unwrap()
        .expect("inverse dispatch");
    assert_eq!(
        inverse
            .original
            .as_ref()
            .expect("inverse destination")
            .folder,
        "Archive"
    );
    assert_eq!(
        inverse.original.as_ref().expect("inverse destination").id,
        physical.id
    );
}

#[tokio::test]
async fn legacy_prior_recovery_keeps_retarget_source_body_counts_and_original_undo_destination() {
    use crate::mail_actions::journal::{MoveRecord, MoveStage};
    for result in ["failed", "known_uid", "missing_uid"] {
        let (mut app, mut commands, detail) = super::super::tests::fixture().await;
        let store = stored_original().await;
        let original = detail.summary.clone();
        let fingerprint = store
            .message_fingerprint(original.id.clone())
            .await
            .expect("fingerprint");
        let pending = MoveRecord::new(
            original.clone(),
            MoveReceipt::server(&original, "fixture", "Archive", None, fingerprint.clone()),
        );
        store
            .prepare_mail_move(pending.clone())
            .await
            .expect("earlier uncertain move");
        app.query.folder.clear();
        app.set_mail_page(Arc::new(
            store.query(app.query.clone()).await.expect("pending page"),
        ));
        app.cache_detail(detail.clone());
        legacy_inflight_move(&mut app, original.clone(), "Projects");
        let Command::Move(request, sent, folder) = commands.try_recv().expect("retarget request")
        else {
            panic!("Expected retarget move");
        };
        assert_eq!(sent.id, original.id);
        assert_eq!(folder, "Projects");
        let toast = app.mail_actions.moves[&original.id].toast;

        let mut receipt = pending.receipt.clone();
        receipt.current = MoveReceipt::server(
            &original,
            "fixture",
            "Archive",
            Some("91.5".into()),
            fingerprint.clone(),
        )
        .current;
        let acknowledged = store
            .checkpoint_mail_move(pending, MoveStage::Committed, receipt)
            .await
            .expect("earlier provider receipt");
        let recovered = store
            .commit_mail_move_cache(acknowledged)
            .await
            .expect("earlier move cache");
        let physical = recovered
            .receipt
            .current
            .as_ref()
            .expect("Archive UID")
            .clone();
        let _ = app.handle(Message::Backend(Event::MoveRecovered(Arc::new(recovered))));
        assert_eq!(app.mail_actions.moves[&original.id].request, Some(request));
        assert_eq!(app.mail_actions.moves[&original.id].mail.id, original.id);
        assert_eq!(
            app.mail_actions.moves[&original.id]
                .recovered
                .as_ref()
                .expect("physical source")
                .id,
            physical.id
        );
        assert_eq!(app.mail_actions.projected_moves()[0].id, physical.id);
        assert_eq!(
            app.mail_actions.projected_moves()[0].source_folder,
            "Archive"
        );
        assert_eq!(
            app.page.inbox_unread.get("fixture").copied().unwrap_or(0),
            0,
            "{result}: Inbox counted once"
        );
        assert_eq!(
            (
                app.page.total,
                app.page.rows.len(),
                app.page.rows[0].folder.as_str()
            ),
            (1, 1, "Projects")
        );
        assert_eq!(
            app.detail.as_ref().expect("retained reader").body,
            detail.body
        );

        let mut latest = None;
        let response = if result == "failed" {
            Err("The destination refused the new move".into())
        } else {
            let uid = (result == "known_uid").then(|| "92.8".into());
            let next = MoveRecord::new(
                physical.clone(),
                MoveReceipt::server(&physical, "fixture", "Projects", None, fingerprint.clone()),
            );
            store
                .prepare_mail_move(next.clone())
                .await
                .expect("new exact source");
            let mut receipt = next.receipt.clone();
            receipt.current =
                MoveReceipt::server(&physical, "fixture", "Projects", uid, fingerprint).current;
            let next = store
                .checkpoint_mail_move(next, MoveStage::Committed, receipt)
                .await
                .expect("new provider receipt");
            let next = if result == "known_uid" {
                store.commit_mail_move_cache(next).await.expect("new cache")
            } else {
                next
            };
            let response = Ok(Arc::new(next.receipt.clone()));
            latest = Some(next);
            response
        };
        let _ = app.move_receipt(request, original.clone(), "Projects".into(), response);
        assert!(!app.mail_actions.moves.contains_key(&original.id));
        assert_eq!(
            app.page.inbox_unread.get("fixture").copied().unwrap_or(0),
            0,
            "{result}: no stale Inbox restoration"
        );
        assert_eq!((app.page.total, app.page.rows.len()), (1, 1), "{result}");
        assert_eq!(
            app.detail.as_ref().expect("reader after result").body,
            detail.body
        );

        if result == "failed" {
            assert_eq!(app.page.rows[0].folder, "Archive");
            assert_eq!(app.page.rows[0].id, physical.id);
            assert_eq!(
                app.action_mail().expect("restored actual source").folder,
                "Archive"
            );
            assert!(!app.page.is_placeholder(&physical.id));
            assert!(!app.mail_actions.undo.contains_key(&toast));
            assert!(
                app.notice
                    .as_ref()
                    .is_some_and(|(text, error, _)| *error && text.contains("remains in Archive"))
            );
            continue;
        }

        let latest = latest.expect("acknowledged retarget");
        assert_eq!(app.page.rows[0].folder, "Projects");
        let undo = &app.mail_actions.undo[&toast];
        assert_eq!(undo.original.id, original.id);
        assert_eq!(undo.original.folder, "INBOX");
        assert_eq!(
            undo.receipt
                .as_ref()
                .expect("Undo receipt")
                .recovery
                .as_deref(),
            Some(latest.token.as_str())
        );
        if result == "known_uid" {
            let current = latest.receipt.current.as_ref().expect("known destination");
            assert_eq!(app.page.rows[0].id, current.id);
            assert_eq!(
                app.action_mail().expect("usable destination").remote_id,
                "92.8"
            );
            assert!(!app.page.is_placeholder(&current.id));
        } else {
            assert_eq!(app.page.rows[0].id, physical.id);
            assert!(app.page.rows[0].remote_id.is_empty());
            assert!(app.page.is_placeholder(&physical.id));
            assert!(!app.page.is_transient_placeholder(&physical.id));
            assert!(app.action_mail().is_none());
            assert_eq!(
                app.page.move_recovery[&physical.id].original.folder,
                "Archive"
            );
            app.detail_cache.clear();
            app.detail = None;
            app.pending_details.clear();
            let (sender, mut reads) = engine::CommandSender::foreground_test_channel();
            app.tx = Some(sender);
            app.select(physical.id.clone());
            let mut requested = None;
            while let Ok(command) = reads.try_recv() {
                if let Command::Detail {
                    revision,
                    id,
                    prefetch: false,
                    ..
                } = command
                {
                    requested = Some((revision, id));
                }
            }
            let (revision, id) = requested.expect("cold body lookup");
            assert_eq!(
                id, physical.id,
                "lookup must use retained Archive cache identity"
            );
            let loaded = store.detail(id.clone()).await.expect("protected raw body");
            let _ = app.handle(Message::Backend(Event::Detail {
                revision,
                id,
                result: Ok(Arc::new(loaded)),
                prefetch: false,
            }));
            assert_eq!(app.detail.as_ref().expect("cold reader").body, detail.body);
            assert!(app.action_mail().is_none());
        }
        let (sender, mut undo_commands) = engine::CommandSender::network_test_channel();
        app.tx = Some(sender);
        app.undo_actions(vec![toast]);
        let Command::UndoMove(_, inverse_original, inverse_receipt) =
            undo_commands.try_recv().expect("Undo")
        else {
            panic!("Expected Undo");
        };
        assert_eq!(inverse_original.folder, "INBOX");
        assert_eq!(inverse_original.id, original.id);
        assert_eq!(
            inverse_receipt.recovery.as_deref(),
            Some(latest.token.as_str())
        );
    }
}

#[tokio::test]
async fn pending_destination_keeps_body_and_rekeys_selected_reader_only_after_ack() {
    for cross in [false, true] {
        let (mut app, mut commands, detail, store) = fixture_store().await;
        let original = detail.summary.clone();
        app.cache_detail(detail.clone());
        let account = if cross { "personal" } else { "fixture" };
        if cross {
            app.transfer_mail(original.clone(), account.into(), "Keep".into());
        } else {
            app.move_mail(original.clone(), "Keep".into());
        }
        let (request, job) = admit(&store, &mut commands).await;
        assert_eq!(app.page.total, 0);
        destination(&mut app, &store, account, "Keep").await;
        assert_eq!((app.page.total, app.page.unread), (1, 1));
        assert!(app.page.is_placeholder(&original.id));
        assert!(
            app.query.project_moves.is_empty(),
            "Display hints never alter selection scope"
        );
        assert_eq!(app.detail.as_ref().unwrap().body, detail.body);
        assert_eq!(app.detail.as_ref().unwrap().summary.folder, "Keep");
        assert!(app.detail.as_ref().unwrap().summary.remote_id.is_empty());
        assert!(app.action_mail().is_none());
        app.select_for_read(original.id.clone());
        assert!(app.mail_actions.read_candidate.is_none());
        app.toggle_mail_flag(app.page.rows[0].clone(), false);
        assert!(
            commands.try_recv().is_err(),
            "No provider call on a placeholder"
        );
        let _ = app.handle(Message::Backend(Event::Changed));
        destination(&mut app, &store, account, "Keep").await;
        assert_eq!(
            app.detail_cache.len(),
            1,
            "A background refresh keeps pending bodies"
        );
        let fingerprint = store
            .message_fingerprint(original.id.clone())
            .await
            .unwrap();
        let receipt = Arc::new(MoveReceipt::server(
            &original,
            account,
            "Keep",
            Some("91.6".into()),
            fingerprint.clone(),
        ));
        let current = receipt.current.as_ref().unwrap().clone();
        let item = store
            .claim_bulk_item(request.clone())
            .await
            .unwrap()
            .expect("move item");
        use crate::mail_actions::journal::{MoveRecord, MoveStage};
        let pending = MoveRecord::new(
            original.clone(),
            MoveReceipt::server(&original, account, "Keep", None, fingerprint),
        );
        store.prepare_mail_move(pending.clone()).await.unwrap();
        let mut confirmed = pending.receipt.clone();
        confirmed.current = receipt.current.clone();
        let acknowledged = store
            .checkpoint_mail_move(pending, MoveStage::Committed, confirmed)
            .await
            .unwrap();
        let acknowledged = store.commit_mail_move_cache(acknowledged).await.unwrap();
        let old_generation = app.generation;
        let old_page = app.page.clone();
        let completed = store
            .finish_bulk_item(
                item,
                Ok(crate::bulk::Receipt::Move(Box::new(acknowledged.receipt))),
            )
            .await
            .unwrap();
        app.mail_admitted(request, Ok(Arc::new(job)));
        app.bulk_event(Event::BulkUpdate(Arc::new(completed)));
        destination(&mut app, &store, account, "Keep").await;
        assert_eq!((app.page.total, app.page.rows.len()), (1, 1));
        assert!(!app.page.is_placeholder(&current.id));
        assert_eq!(app.selected.as_ref(), Some(&current.id));
        assert_eq!(app.action_mail().unwrap().remote_id, "91.6");
        assert_eq!(app.detail.as_ref().unwrap().body, detail.body);
        let _ = app.handle(Message::Backend(Event::Page(
            old_generation,
            old_page,
            false,
        )));
        assert_eq!(app.selected.as_ref(), Some(&current.id));
        destination(&mut app, &store, account, "Keep").await;
        assert_eq!(app.page.total, 1);
    }
}

#[tokio::test]
async fn legacy_retarget_page_before_prior_recovery_preserves_unrelated_inbox_count() {
    use crate::mail_actions::journal::{MoveRecord, MoveStage};
    let (mut app, mut commands, _) = super::super::tests::fixture().await;
    let store = Store::memory().expect("cache");
    let source = parse_mail(
        "fixture",
        "42.7",
        "Projects",
        b"Subject: moving\r\n\r\nOriginal body".to_vec(),
        true,
        false,
    )
    .expect("source");
    let other = parse_mail(
        "fixture",
        "42.8",
        "INBOX",
        b"Subject: unrelated\r\n\r\nUnrelated unread mail".to_vec(),
        true,
        false,
    )
    .expect("other Inbox mail");
    store
        .upsert(vec![source.clone(), other.clone()])
        .await
        .expect("seed");
    let fingerprint = crate::mail_actions::Fingerprint::of(&source.raw);
    let prior = MoveRecord::new(
        source.summary.clone(),
        MoveReceipt::server(
            &source.summary,
            "fixture",
            "INBOX",
            None,
            fingerprint.clone(),
        ),
    );
    store
        .prepare_mail_move(prior.clone())
        .await
        .expect("prior attempt");
    app.query.folder.clear();
    app.set_mail_page(Arc::new(
        store.query(app.query.clone()).await.expect("initial page"),
    ));
    legacy_inflight_move(&mut app, source.summary.clone(), "Trash");
    let Command::Move(request, ..) = commands.try_recv().expect("retarget") else {
        panic!("Expected move");
    };
    let mut receipt = prior.receipt.clone();
    receipt.current = MoveReceipt::server(
        &source.summary,
        "fixture",
        "INBOX",
        Some("91.5".into()),
        fingerprint.clone(),
    )
    .current;
    let prior = store
        .checkpoint_mail_move(prior, MoveStage::Committed, receipt)
        .await
        .expect("first ack");
    let prior = store
        .commit_mail_move_cache(prior)
        .await
        .expect("first cache");
    let physical = prior
        .receipt
        .current
        .as_ref()
        .expect("Inbox source")
        .clone();
    let latest = MoveRecord::new(
        physical.clone(),
        MoveReceipt::server(&physical, "fixture", "Trash", None, fingerprint.clone()),
    );
    store
        .prepare_mail_move(latest.clone())
        .await
        .expect("latest journal");
    let mut receipt = latest.receipt.clone();
    receipt.current = MoveReceipt::server(
        &physical,
        "fixture",
        "Trash",
        Some("92.8".into()),
        fingerprint,
    )
    .current;
    let latest = store
        .checkpoint_mail_move(latest, MoveStage::Committed, receipt)
        .await
        .expect("latest ack");
    let latest = store
        .commit_mail_move_cache(latest)
        .await
        .expect("latest cache");
    let mut query = app.query.clone();
    query.observe = app.mail_actions.observed_ids();
    query.project_moves = app.mail_actions.projected_moves();
    let page = Arc::new(store.query(query).await.expect("page after both writes"));
    let _ = app.handle(Message::Backend(Event::Page(app.generation, page, false)));
    assert_eq!(app.page.inbox_unread["fixture"], 1);
    let _ = app.handle(Message::Backend(Event::MoveRecovered(Arc::new(prior))));
    assert_eq!(
        app.page.inbox_unread["fixture"], 1,
        "prior recovery cannot invent an intermediate Inbox membership"
    );
    let _ = app.move_receipt(
        request,
        source.summary.clone(),
        "Trash".into(),
        Ok(Arc::new(latest.receipt)),
    );
    assert_eq!(
        app.page.inbox_unread["fixture"], 1,
        "retarget receipt must not subtract unrelated Inbox mail"
    );
    assert_eq!(
        app.page
            .rows
            .iter()
            .filter(|mail| mail.folder == "INBOX")
            .count(),
        1
    );
    assert_eq!(
        app.page
            .rows
            .iter()
            .filter(|mail| mail.folder == "Trash")
            .count(),
        1
    );
    assert_eq!(app.page.total, 2);
}

#[tokio::test]
async fn pending_destination_failure_or_undo_removes_destination_and_retains_original() {
    for undo in [false, true] {
        let (mut app, mut commands, detail, store) = fixture_store().await;
        let original = detail.summary.clone();
        app.cache_detail(detail);
        app.move_mail(original.clone(), "Keep".into());
        let Command::AdmitMail(request, original_input, action, lineage) =
            next(&mut commands).unwrap()
        else {
            panic!("Expected move")
        };
        destination(&mut app, &store, "fixture", "Keep").await;
        if undo {
            let tokens = app.action_toasts.current.as_ref().unwrap().undo_tokens();
            app.undo_combined_actions(tokens);
            assert!(app.mail_actions.projected_moves().is_empty());
            let job = store
                .start_observed_mail_action(
                    request.clone(),
                    original_input,
                    action,
                    lineage.expect("observed source"),
                )
                .await
                .unwrap();
            let Command::BulkUndo(id) = next(&mut commands).unwrap() else {
                panic!("durable Undo")
            };
            let cancelled = store.request_bulk_undo(id).await.unwrap();
            app.mail_admitted(request, Ok(Arc::new(job)));
            app.bulk_event(Event::BulkUpdate(Arc::new(cancelled)));
        } else {
            app.mail_admitted(request, Err("Rejected by server".into()));
            assert!(
                app.notice
                    .as_ref()
                    .unwrap()
                    .0
                    .contains("Rejected by server")
            );
        }
        destination(&mut app, &store, "fixture", "Keep").await;
        assert_eq!(app.page.total, 0);
        assert!(app.selected.is_none());
        destination(&mut app, &store, "fixture", "INBOX").await;
        assert_eq!((app.page.total, app.page.rows.len()), (1, 1));
        assert_eq!(
            store.detail(original.id).await.unwrap().summary.folder,
            "INBOX"
        );
    }
}

#[tokio::test]
async fn projected_reads_do_not_request_obsolete_bodies_and_query_carries_intent() {
    let (mut app, mut commands, detail, store) = fixture_store().await;
    app.move_mail(detail.summary.clone(), "Keep".into());
    let (id, job) = admit(&store, &mut commands).await;
    app.mail_admitted(id, Ok(Arc::new(job)));
    destination(&mut app, &store, "fixture", "Keep").await;
    let (sender, mut reads) = engine::CommandSender::foreground_test_channel();
    app.tx = Some(sender);
    app.select(detail.summary.id.clone());
    app.preload(detail.summary.id.clone());
    app.request_conversation(None);
    assert!(reads.try_recv().is_err());
    let _ = app.handle(Message::Backend(Event::Changed));
    assert!(matches!(reads.try_recv().unwrap(), Command::Activity(_)));
    let Command::Query(_, query, false) = reads.try_recv().unwrap() else {
        panic!("Expected query")
    };
    assert!(query.project_moves.is_empty());
    assert_eq!(query.observe_bulk.len(), 1);
    assert!(
        reads.try_recv().is_err(),
        "Refresh cannot request the obsolete reader identity"
    );
}

#[tokio::test]
async fn all_folder_scope_and_cache_commit_before_receipt_keep_one_destination_row() {
    let (mut app, mut commands, detail, store) = fixture_store().await;
    app.query.folder.clear();
    app.move_mail(detail.summary.clone(), "Keep".into());
    let (request, job) = admit(&store, &mut commands).await;
    let item = store
        .claim_bulk_item(request.clone())
        .await
        .unwrap()
        .expect("move");
    assert_eq!(
        (app.page.total, app.page.rows[0].folder.as_str()),
        (1, "Keep")
    );
    let receipt = MoveReceipt::local(&detail.summary, "Keep");
    store
        .relocate_mail(detail.summary.clone(), receipt.current.clone().unwrap())
        .await
        .unwrap();
    let completed = store
        .finish_bulk_item(item, Ok(crate::bulk::Receipt::Move(Box::new(receipt))))
        .await
        .unwrap();
    destination(&mut app, &store, "fixture", "Keep").await;
    assert_eq!((app.page.total, app.page.rows.len()), (1, 1));
    assert!(!app.page.is_placeholder(&detail.summary.id));
    app.mail_admitted(request, Ok(Arc::new(job)));
    app.bulk_event(Event::BulkUpdate(Arc::new(completed)));
    assert_eq!((app.page.total, app.page.rows.len()), (1, 1));
    assert_eq!(app.action_mail().unwrap().folder, "Keep");
}

#[tokio::test]
async fn undo_of_move_waiting_for_flags_clears_an_already_opened_destination() {
    let (mut app, mut commands, detail, store) = fixture_store().await;
    app.toggle_mail_flag(detail.summary.clone(), false);
    let (request, flags) = admit(&store, &mut commands).await;
    app.move_mail(detail.summary.clone(), "Keep".into());
    let (moving, movement) = admit(&store, &mut commands).await;
    assert!(
        store
            .claim_bulk_item(moving.clone())
            .await
            .unwrap()
            .is_none()
    );
    destination(&mut app, &store, "fixture", "Keep").await;
    assert_eq!(app.page.total, 1);
    app.undo_combined_actions(app.action_toasts.current.as_ref().unwrap().undo_tokens());
    assert_eq!(app.page.total, 0);
    assert!(app.mail_actions.projected_moves().is_empty());
    let Command::BulkUndo(undo) = next(&mut commands).unwrap() else {
        panic!("journal Undo")
    };
    assert_eq!(undo, moving);
    let cancelled = store.request_bulk_undo(undo).await.unwrap();
    app.mail_admitted(moving.clone(), Ok(Arc::new(movement)));
    app.bulk_event(Event::BulkUpdate(Arc::new(cancelled)));
    app.mail_admitted(request.clone(), Ok(Arc::new(flags)));
    let completed = finish_read(&store, &request).await;
    app.bulk_event(Event::BulkUpdate(Arc::new(completed)));
    assert!(
        store.claim_bulk_item(moving).await.unwrap().is_none(),
        "The cancelled move must never reach its provider"
    );
    destination(&mut app, &store, "fixture", "INBOX").await;
    assert_eq!(app.page.total, 1);
    assert!(
        app.page.rows[0].starred,
        "Undo preserves the separate flag intent"
    );
}

#[tokio::test]
async fn transfer_between_inboxes_keeps_membership_when_the_inbox_is_unified() {
    let (mut app, mut commands, detail) = super::super::tests::fixture().await;
    assert!(app.query.account.is_none());
    app.transfer_mail(detail.summary.clone(), "personal".into(), "INBOX".into());
    assert!(matches!(
        commands.try_recv().unwrap(),
        Command::AdmitMail(_, _, crate::bulk::Action::Move { .. }, _)
    ));
    assert_eq!((app.page.total, app.page.rows.len()), (1, 1));
    assert_eq!(app.page.rows[0].account_id, "personal");
    assert!(app.page.is_placeholder(&detail.summary.id));
    assert_eq!(app.page.inbox_unread["fixture"], 0);
    assert_eq!(app.page.inbox_unread["personal"], 1);
    assert!(app.action_mail().is_none());
}

#[tokio::test]
async fn legacy_missing_uid_ack_keeps_destination_reader_and_cold_recovery_body_loads_without_provider_identity()
 {
    missing_uid_recovery(false).await;
}

#[tokio::test]
async fn durable_missing_uid_receipt_retains_cold_reader_and_checked_recovery_identity() {
    missing_uid_recovery(true).await;
}

async fn missing_uid_recovery(durable: bool) {
    use crate::mail_actions::journal::{MoveRecord, MoveStage};
    let (mut app, mut commands, detail, store) = fixture_store().await;
    let original = detail.summary.clone();
    app.cache_detail(detail.clone());
    let (admission, request) = if durable {
        app.move_mail(original.clone(), "Keep".into());
        let (id, job) = admit(&store, &mut commands).await;
        let item = store
            .claim_bulk_item(id.clone())
            .await
            .unwrap()
            .expect("durable dispatch");
        (Some((id, job, item)), None)
    } else {
        legacy_inflight_move(&mut app, original.clone(), "Keep");
        let Command::Move(request, ..) = commands.try_recv().unwrap() else {
            panic!("Expected legacy move")
        };
        (None, Some(request))
    };
    destination(&mut app, &store, "fixture", "Keep").await;
    let record = MoveRecord::new(
        original.clone(),
        MoveReceipt::server(
            &original,
            "fixture",
            "Keep",
            None,
            store
                .message_fingerprint(original.id.clone())
                .await
                .unwrap(),
        ),
    );
    store.prepare_mail_move(record.clone()).await.unwrap();
    let record = store
        .checkpoint_mail_move(record.clone(), MoveStage::Committed, record.receipt)
        .await
        .unwrap();
    if let Some((id, job, item)) = admission {
        let completed = store
            .finish_bulk_item(
                item,
                Ok(crate::bulk::Receipt::Move(Box::new(record.receipt.clone()))),
            )
            .await
            .unwrap();
        app.mail_admitted(id, Ok(Arc::new(job)));
        app.bulk_event(Event::BulkUpdate(Arc::new(completed)));
        destination(&mut app, &store, "fixture", "Keep").await;
    } else {
        let _ = app.move_receipt(
            request.expect("legacy request"),
            original.clone(),
            "Keep".into(),
            Ok(Arc::new(record.receipt.clone())),
        );
    }
    assert_eq!(app.selected.as_ref(), Some(&original.id));
    assert_eq!(app.detail.as_ref().unwrap().body, detail.body);
    assert_eq!(app.page.total, 1);
    assert!(app.page.is_placeholder(&original.id));
    assert!(!app.page.is_transient_placeholder(&original.id));
    destination(&mut app, &store, "fixture", "Keep").await;
    app.detail_cache.clear();
    app.detail = None;
    app.pending_details.clear();
    while commands.try_recv().is_ok() {}
    let (sender, mut reads) = engine::CommandSender::foreground_test_channel();
    app.tx = Some(sender);
    app.select(original.id.clone());
    let mut load = None;
    while let Ok(command) = reads.try_recv() {
        if let Command::Detail {
            revision,
            id,
            prefetch: false,
            ..
        } = command
        {
            load = Some((revision, id));
        } else {
            assert!(!matches!(
                command,
                Command::Move(..) | Command::Flags(..) | Command::Transfer(..)
            ));
        }
    }
    let (revision, id) = load.expect("Cold recovery must read protected cached MIME");
    assert_eq!(id, original.id);
    let loaded = Arc::new(store.detail(id.clone()).await.unwrap());
    let _ = app.handle(Message::Backend(Event::Detail {
        revision,
        id,
        result: Ok(loaded),
        prefetch: false,
    }));
    assert_eq!(app.detail.as_ref().unwrap().body, detail.body);
    assert!(app.action_mail().is_none());
    app.select_for_read(original.id.clone());
    assert!(app.mail_actions.read_candidate.is_none());
    // A destination page may overtake its typed recovery event. Its alias
    // retains the open reader and cached body instead of selecting another row.
    let resolved = parse_mail(
        "fixture",
        "91.5",
        "Keep",
        store.raw_message(original.id.clone()).await.unwrap(),
        false,
        true,
    )
    .unwrap();
    let located = store.resolve_mail_move(record, resolved).await.unwrap();
    let current = located.receipt.current.as_ref().unwrap();
    let mut query = app.query.clone();
    query.observe = vec![original.id.clone()];
    query.observe_bulk = app.bulk_observed_ids();
    let page = Arc::new(store.query(query).await.unwrap());
    let _ = app.handle(Message::Backend(Event::Page(app.generation, page, false)));
    assert_eq!(app.selected.as_ref(), Some(&current.id));
    assert_eq!(app.detail.as_ref().unwrap().summary.id, current.id);
    assert_eq!(app.detail.as_ref().unwrap().body, detail.body);
    app.move_recovered(&located);
    assert_eq!(app.page.rows.len(), 1);
    assert!(!app.page.is_placeholder(&current.id));
    assert!(app.action_mail().is_some());
}

#[tokio::test]
async fn keeping_local_copy_retires_original_server_undo_and_rekeys_the_reader() {
    use crate::mail_actions::journal::{MoveRecord, MoveStage};
    let (mut app, _, detail) = super::super::tests::fixture().await;
    let store = stored_original().await;
    let record = MoveRecord::new(
        detail.summary.clone(),
        MoveReceipt::server(
            &detail.summary,
            "fixture",
            "Keep",
            None,
            store
                .message_fingerprint(detail.summary.id.clone())
                .await
                .unwrap(),
        ),
    );
    store.prepare_mail_move(record.clone()).await.unwrap();
    // The move was requested from this reader, so its page observes the message.
    let mut query = app.query.clone();
    query.observe = vec![detail.summary.id.clone()];
    app.set_mail_page(Arc::new(store.query(query).await.unwrap()));
    let token = app.action_toasts.add("fixture", "Keep", Instant::now());
    app.remember_move(token, &detail.summary);
    app.mail_actions.undo.get_mut(&token).unwrap().receipt = Some(Arc::new(record.receipt.clone()));
    let kept = store.keep_mail_move(record, true).await.unwrap();
    assert_eq!(kept.stage, MoveStage::Kept);
    app.move_recovered(&kept);
    let retained = kept.retained.unwrap();
    assert_eq!(app.selected.as_ref(), Some(&retained.id));
    assert_eq!(app.detail.as_ref().unwrap().summary.id, retained.id);
    assert_eq!(app.detail.as_ref().unwrap().body, detail.body);
    assert!(!app.mail_actions.undo.contains_key(&token));
    assert!(app.action_toasts.current.is_none());
    assert!(!app.page.is_placeholder(&retained.id));
    assert!(app.action_mail().unwrap().is_local_copy());
    assert_eq!(app.page.inbox_unread.get("fixture"), Some(&1));
}

#[tokio::test]
async fn combined_filtered_counts_exclude_pending_removed_rows_before_and_after_receipts() {
    for marking_unread in [false, true] {
        for success in [false, true] {
            for cache_first in [false, true] {
                let (mut app, mut commands, detail, store) = fixture_store().await;
                let mut original = detail.summary.clone();
                original.unread = !marking_unread;
                original.starred = true;
                store.flags(original.clone()).await.unwrap();
                app.query.folder.clear();
                app.query.folders = Some(vec![
                    FolderSelection {
                        account: None,
                        folder: "INBOX".into(),
                        sent_only: false,
                    },
                    FolderSelection {
                        account: Some("fixture".into()),
                        folder: "INBOX".into(),
                        sent_only: false,
                    },
                    FolderSelection {
                        account: Some("fixture".into()),
                        folder: "Keep".into(),
                        sent_only: false,
                    },
                ]);
                app.query.read_only = marking_unread;
                app.query.starred_only = !marking_unread;
                app.set_mail_page(Arc::new(store.query(app.query.clone()).await.unwrap()));
                assert_eq!(
                    app.page.total, 1,
                    "Overlapping folder selections must count once"
                );
                app.toggle_mail_flag(original.clone(), marking_unread);
                let Command::AdmitMail(request, sent, action, lineage) =
                    next(&mut commands).unwrap()
                else {
                    panic!("Expected pending flags");
                };
                assert_eq!(
                    (app.page.rows.len(), app.page.total, app.page.unread),
                    (0, 0, 0),
                    "Removed unread rows cannot remain in the filtered header count"
                );
                assert_eq!(
                    app.page.inbox_unread["fixture"], 1,
                    "The global Inbox badge remains independent of filtered membership"
                );
                let admitted = if success {
                    Some(
                        store
                            .start_observed_mail_action(
                                request.clone(),
                                sent,
                                action,
                                lineage.expect("observed identity"),
                            )
                            .await
                            .unwrap(),
                    )
                } else {
                    None
                };
                let mut completed = if cache_first && success {
                    Some(finish_read(&store, &request).await)
                } else {
                    None
                };
                // A combined-scope refresh can arrive before the write's receipt.
                let mut query = app.query.clone();
                query.observe = app.mail_actions.observed_ids();
                query.observe_bulk = app.bulk_observed_ids();
                app.set_mail_page(Arc::new(store.query(query).await.unwrap()));
                assert_eq!(
                    (app.page.rows.len(), app.page.total, app.page.unread),
                    (0, 0, 0)
                );
                if success && !cache_first {
                    completed = Some(finish_read(&store, &request).await);
                }
                app.mail_admitted(
                    request,
                    admitted
                        .map(Arc::new)
                        .ok_or_else(|| "Fixture rejected flags".into()),
                );
                if let Some(job) = completed {
                    app.bulk_event(Event::BulkUpdate(Arc::new(job)));
                }
                let expected = usize::from(!success);
                assert_eq!(
                    (app.page.total, app.page.unread),
                    (expected, expected * usize::from(!marking_unread))
                );
                app.set_mail_page(Arc::new(store.query(app.query.clone()).await.unwrap()));
                assert_eq!(
                    (app.page.rows.len(), app.page.total, app.page.unread),
                    (expected, expected, expected * usize::from(!marking_unread))
                );
                if !success {
                    assert!(
                        app.notice.as_ref().is_some_and(|(message, error, _)| *error
                            && message.contains("Fixture rejected flags"))
                    );
                }
            }
        }
    }
}
