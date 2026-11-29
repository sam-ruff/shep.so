use crate::{
    api::MobileProfile,
    operations::{self, Request},
};
use anyhow::Context;
use rusqlite::{StatementStatus, params};
use serde_json::{Value, json};
use shep_mail_core::model::*;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};

#[tokio::test]
async fn schema25_upgrade_preserves_exact_reply_payloads_and_current_legacy_autosave()
-> anyhow::Result<()> {
    let (dir, profile) = profile().await;
    let context = ReplyContext {
        account_id: account().id,
        mail_id: "cached-source".into(),
        quote: "\n\nOriginal retained exactly.\n> Earlier thread".into(),
        include_quote: true,
    };
    let reply = Draft {
        id: "modern-reply".into(),
        account_id: account().id,
        body: "Typed answer".into(),
        revision: 1,
        bcc: "private@example.test".into(),
        in_reply_to: Some("<original@example.test>".into()),
        references: vec![
            "<root@example.test>".into(),
            "<original@example.test>".into(),
        ],
        reply_context: Some(context.clone()),
        ..Default::default()
    };
    let exact = serde_json::to_string_pretty(&reply)?;
    let legacy = "{\"id\":\"flat-reply\", \"body\":\"Typed old reply\\n\\n> Old inline original\", \"revision\":1}".to_owned();
    let before = exact.clone();
    let old = legacy.clone();
    profile.database.write(move |db| {
        db.execute("INSERT INTO accounts VALUES(?1,?2)", params![account().id,serde_json::to_string(&account())?])?;
        db.execute("INSERT INTO drafts VALUES('modern-reply',1,?1)", [&before])?;
        db.execute("INSERT INTO drafts VALUES('flat-reply',1,?1)", [&old])?;
        db.execute("INSERT INTO draft_files VALUES('exact-file','modern-reply','proof.bin','application/octet-stream',?1)", [vec![0u8,255,13,10]])?;
        db.execute_batch("PRAGMA user_version=25")?;
        Ok(())
    }).await?;
    drop(profile);
    let reopened =
        MobileProfile::open(dir.path().join("mail.sqlite3").to_string_lossy().into()).await?;
    let (version, preserved, flat, bytes) = reopened
        .database
        .read(|db| {
            Ok((
                db.query_row("PRAGMA user_version", [], |r| r.get::<_, u32>(0))?,
                db.query_row(
                    "SELECT content FROM drafts WHERE id='modern-reply'",
                    [],
                    |r| r.get::<_, String>(0),
                )?,
                db.query_row(
                    "SELECT content FROM drafts WHERE id='flat-reply'",
                    [],
                    |r| r.get::<_, String>(0),
                )?,
                db.query_row(
                    "SELECT bytes FROM draft_files WHERE id='exact-file'",
                    [],
                    |r| r.get::<_, Vec<u8>>(0),
                )?,
            ))
        })
        .await?;
    assert_eq!(version, 26);
    assert_eq!(preserved, exact);
    assert_eq!(flat, legacy);
    assert_eq!(bytes, [0, 255, 13, 10]);
    let mut input = serde_json::to_value(&reply)?;
    input
        .as_object_mut()
        .context("Draft object")?
        .remove("reply_context");
    input["revision"] = 2.into();
    input["body"] = "New typed answer".into();
    operations::run(
        &reopened,
        serde_json::from_value(json!({"op":"save_draft", "draft":input}))?,
    )
    .await?;
    let rows = request(&reopened, json!({"op":"drafts"})).await;
    let modern = rows
        .as_array()
        .context("Draft rows")?
        .iter()
        .find(|d| d["id"] == "modern-reply")
        .context("Saved reply")?;
    assert_eq!(modern["reply_context"], serde_json::to_value(context)?);
    assert_eq!(
        modern["references"],
        serde_json::to_value(reply.references)?
    );
    assert_eq!(modern["in_reply_to"], "<original@example.test>");
    assert_eq!(modern["bcc"], "private@example.test");
    assert_eq!(modern["body"], "New typed answer");
    assert_eq!(modern["attachments"][0]["id"], "exact-file");
    assert_eq!(
        rows.as_array()
            .context("Draft rows")?
            .iter()
            .find(|d| d["id"] == "flat-reply")
            .context("Flat reply")?["reply_context"],
        Value::Null
    );
    assert_eq!(
        reopened
            .database
            .read(|db| Ok(db.query_row(
                "SELECT content FROM drafts WHERE id='flat-reply'",
                [],
                |r| r.get::<_, String>(0)
            )?))
            .await?,
        legacy
    );
    Ok(())
}

pub(crate) async fn profile() -> (tempfile::TempDir, MobileProfile) {
    let directory = tempfile::tempdir().unwrap();
    let profile = MobileProfile::open(
        directory
            .path()
            .join("mail.sqlite3")
            .to_str()
            .unwrap()
            .to_owned(),
    )
    .await
    .unwrap();
    (directory, profile)
}
pub(crate) fn account() -> Account {
    Account {
        id: "fixture".into(),
        name: "Fixture account".into(),
        email: "alex@example.test".into(),
        protocol: Protocol::Pop3,
        host: "mail.example.test".into(),
        port: 995,
        username: "alex".into(),
        smtp_host: "smtp.example.test".into(),
        smtp_port: 465,
        incoming_security: ConnectionSecurity::Tls,
        incoming_auth: IncomingAuth::Password,
        smtp_security: Some(ConnectionSecurity::Tls),
        smtp_auth: SmtpAuth::Automatic,
        smtp_username: String::new(),
        smtp_separate_password: false,
        sent_copy: SentCopyPolicy::LocalOnly,
        sent_folder: String::new(),
    }
}

struct FlagInspector {
    inspections: AtomicUsize,
    writes: AtomicUsize,
    started: tokio::sync::Notify,
    gate: Mutex<Option<Arc<tokio::sync::Notify>>>,
}

mockall::mock! {
    ReceiptProvider {}

    #[async_trait::async_trait]
    impl shep_mail_core::providers::MailProvider for ReceiptProvider {
        async fn sync(&self, account: &Account, password: &secrecy::SecretString, known: &std::collections::HashSet<String>, output: tokio::sync::mpsc::Sender<MailSyncItem>) -> anyhow::Result<Vec<String>>;
        async fn move_mail(&self, account: &Account, password: &secrecy::SecretString, mail: &Mail, folder: &str) -> anyhow::Result<Option<String>>;
        async fn set_flags(&self, account: &Account, password: &secrecy::SecretString, mail: &Mail, changes: shep_mail_core::mail_actions::Flags) -> anyhow::Result<()>;
        async fn inspect_flags(&self, account: &Account, password: &secrecy::SecretString, mail: &Mail) -> anyhow::Result<shep_mail_core::mail_actions::Flags>;
        async fn inspect_move(&self, account: &Account, password: &secrecy::SecretString, receipt: &shep_mail_core::mail_actions::MoveReceipt) -> anyhow::Result<Mail>;
    }
}

fn acknowledging_move_provider() -> Arc<MockReceiptProvider> {
    let mut provider = MockReceiptProvider::new();
    provider
        .expect_move_mail()
        .times(1)
        .returning(|_, _, _, _| Ok(Some("moved-uid".into())));
    provider.expect_set_flags().times(0);
    provider.expect_inspect_move().times(0);
    Arc::new(provider)
}

fn refusing_move_provider() -> Arc<MockReceiptProvider> {
    let mut provider = MockReceiptProvider::new();
    provider
        .expect_move_mail()
        .times(1)
        .returning(|_, _, _, _| {
            Err(shep_mail_core::mail_actions::MoveRefused("provider refused move".into()).into())
        });
    provider.expect_set_flags().times(0);
    provider.expect_inspect_move().times(0);
    Arc::new(provider)
}

fn unreachable_error() -> anyhow::Error {
    shep_mail_core::providers::mail::Unreachable(std::io::Error::other(
        "failed to lookup address information: No address associated with hostname",
    ))
    .into()
}

fn unreachable_provider() -> Arc<MockReceiptProvider> {
    let mut provider = MockReceiptProvider::new();
    provider
        .expect_move_mail()
        .returning(|_, _, _, _| Err(unreachable_error()));
    provider
        .expect_set_flags()
        .returning(|_, _, _, _| Err(unreachable_error()));
    provider.expect_inspect_move().times(0);
    Arc::new(provider)
}

fn refusing_flags_provider() -> Arc<MockReceiptProvider> {
    let mut provider = MockReceiptProvider::new();
    provider.expect_move_mail().times(0);
    provider
        .expect_set_flags()
        .times(1)
        .returning(|_, _, _, _| {
            Err(shep_mail_core::mail_actions::FlagsRejected("provider refused flags".into()).into())
        });
    provider.expect_inspect_move().times(0);
    Arc::new(provider)
}

fn unresolved_move_provider(resolved: Mail, move_calls: usize) -> Arc<MockReceiptProvider> {
    let mut provider = MockReceiptProvider::new();
    let calls = Arc::new(AtomicUsize::new(0));
    provider
        .expect_move_mail()
        .times(move_calls)
        .returning(move |_, _, _, _| {
            let call = calls.fetch_add(1, Ordering::SeqCst);
            Ok((call > 0).then(|| "undo-uid".to_owned()))
        });
    provider.expect_set_flags().times(0);
    provider
        .expect_inspect_move()
        .times(1)
        .return_once(move |_, _, _| Ok(resolved));
    Arc::new(provider)
}

#[async_trait::async_trait]
impl shep_mail_core::providers::MailProvider for FlagInspector {
    async fn sync(
        &self,
        _account: &Account,
        _password: &secrecy::SecretString,
        _known: &std::collections::HashSet<String>,
        _output: tokio::sync::mpsc::Sender<MailSyncItem>,
    ) -> anyhow::Result<Vec<String>> {
        Ok(Vec::new())
    }

    async fn move_mail(
        &self,
        _account: &Account,
        _password: &secrecy::SecretString,
        _mail: &Mail,
        _folder: &str,
    ) -> anyhow::Result<Option<String>> {
        anyhow::bail!("unexpected move")
    }

    async fn set_flags(
        &self,
        _account: &Account,
        _password: &secrecy::SecretString,
        _mail: &Mail,
        _changes: shep_mail_core::mail_actions::Flags,
    ) -> anyhow::Result<()> {
        self.writes.fetch_add(1, Ordering::SeqCst);
        Ok(())
    }

    async fn inspect_flags(
        &self,
        _account: &Account,
        _password: &secrecy::SecretString,
        _mail: &Mail,
    ) -> anyhow::Result<shep_mail_core::mail_actions::Flags> {
        self.inspections.fetch_add(1, Ordering::SeqCst);
        self.started.notify_one();
        let gate = self.gate.lock().unwrap().clone();
        if let Some(gate) = gate {
            gate.notified().await;
        }
        Ok(shep_mail_core::mail_actions::Flags {
            unread: Some(false),
            starred: Some(true),
        })
    }
}
pub(crate) async fn request(profile: &MobileProfile, payload: Value) -> Value {
    let reply: Value =
        serde_json::from_str(&profile.request(payload.to_string()).await.unwrap()).unwrap();
    assert!(reply.get("error").is_none(), "{reply}");
    reply["data"].clone()
}
pub(crate) async fn seed(profile: &MobileProfile, count: usize) {
    request(profile, json!({"op":"save_account","account":account()})).await;
    profile.database.write(move|db|{
        let tx=db.transaction()?;
        for n in 0..count {
            let raw=format!("From: Alex <alex@example.test>\r\nTo: robin@example.test\r\nSubject: Message {n:03}\r\nContent-Type: text/plain\r\n\r\nBody needle {n:03}").into_bytes();
            let mut mail=parse_mail("fixture",&format!("{n}"),"INBOX",raw,n%2==0,n%3==0)?;
            mail.summary.timestamp=n as i64;
            operations::insert_mail(&tx,mail,false)?;
        }
        tx.commit()?;Ok(())
    }).await.unwrap();
}
fn page(offset: u32) -> Value {
    json!({"op":"page","folder":"Inbox","offset":offset})
}

#[tokio::test]
async fn observed_lineage_rejects_a_replacement_and_accepts_a_proven_alias() {
    let (_dir, p) = profile().await;
    seed(&p, 1).await;
    let listed = request(&p, page(0)).await;
    let id = listed["mail"][0]["id"].as_str().unwrap().to_owned();
    let observed = listed["mail"][0]["lineage"].as_str().unwrap().to_owned();
    assert_eq!(
        request(&p, json!({"op":"detail","id":id})).await["summary"]["lineage"],
        observed
    );
    let replacement = id.clone();
    p.database
        .write(move |db| {
            db.execute(
                "UPDATE mail SET raw=raw || X'00' WHERE id=?1",
                [&replacement],
            )?;
            Ok(())
        })
        .await
        .unwrap();
    let rejected: Value = serde_json::from_str(
        &p.request(
            json!({
                "op":"mutate","action_id":"stale-observation","id":id,
                "starred":false,"observed_lineage":observed,"require_observation":true
            })
            .to_string(),
        )
        .await
        .unwrap(),
    )
    .unwrap();
    assert!(
        rejected["error"]
            .as_str()
            .unwrap()
            .contains("changed since it was shown")
    );
    let current = p
        .database
        .read({
            let id = id.clone();
            move |db| {
                Ok(
                    db.query_row("SELECT token FROM mail_lineage WHERE id=?1", [id], |row| {
                        row.get::<_, String>(0)
                    })?,
                )
            }
        })
        .await
        .unwrap();
    let source = observed.clone();
    p.database
        .write(move |db| {
            db.execute(
                "INSERT INTO mail_lineage_aliases(source,target) VALUES(?1,?2) ON CONFLICT(source) DO UPDATE SET target=excluded.target",
                params![source, current],
            )?;
            Ok(())
        })
        .await
        .unwrap();
    let accepted = request(
        &p,
        json!({
            "op":"mutate","action_id":"proven-observation","id":id,
            "starred":false,"observed_lineage":observed,"require_observation":true
        }),
    )
    .await;
    assert_eq!(accepted["status"], "succeeded");
}

#[tokio::test]
async fn projected_pages_filter_count_and_page_without_committing_intent() {
    let (_directory, p) = profile().await;
    seed(&p, 125).await;
    let _occupied = p.operations.hold_network_capacity().await;
    let original = request(&p, page(0)).await;
    let id = original["mail"][0]["id"].as_str().unwrap().to_owned();
    let alias = "old-message-alias";
    let target = id.clone();
    p.database
        .write(move |db| {
            db.execute(
                "INSERT INTO mail_aliases(alias,id) VALUES(?1,?2)",
                params![alias, target],
            )?;
            Ok(())
        })
        .await
        .unwrap();
    let projection = json!({alias: {"folder":"Archive","unread":false,"starred":true}});
    let archived = request(&p, json!({"op":"page","folder":"Archive","filter":"Flagged","query":"needle 124","projection":projection})).await;
    assert_eq!(archived["total"], 1);
    assert_eq!(archived["unread"], 62);
    assert_eq!(archived["mail"][0]["id"], id);
    assert_eq!(archived["mail"][0]["folder"], "Archive");
    assert_eq!(archived["mail"][0]["unread"], false);
    assert_eq!(archived["aliases"][alias], id);
    assert_eq!(archived["confirmed"][0]["folder"], "INBOX");
    assert_eq!(archived["confirmed"][0]["unread"], true);
    let inbox = request(
        &p,
        json!({"op":"page","folder":"Inbox","projection":projection}),
    )
    .await;
    assert_eq!(inbox["total"], 124);
    assert_eq!(inbox["mail"][0]["subject"], "Message 123");
    let second = request(
        &p,
        json!({"op":"page","folder":"Inbox","offset":50,"projection":projection}),
    )
    .await;
    assert_eq!(second["mail"][0]["subject"], "Message 073");
    let unread = request(
        &p,
        json!({"op":"page","folder":"Inbox","filter":"Unread","projection":projection}),
    )
    .await;
    assert_eq!(unread["total"], 62);
    let different_account = request(
        &p,
        json!({"op":"page","folder":"Archive","account":"other","projection":projection}),
    )
    .await;
    assert_eq!(different_account["total"], 0);
    assert_eq!(different_account["unread"], 62); // Global badge, independent of scope.
    let persisted = request(&p, page(0)).await;
    assert_eq!(persisted["total"], 125);
    assert_eq!(persisted["unread"], 63);
    assert_eq!(persisted["mail"][0]["folder"], "INBOX");
    assert_eq!(persisted["mail"][0]["unread"], true);
}
pub(crate) fn draft(revision: u64, body: &str) -> Value {
    json!({"id":"draft-one","account_id":"fixture","to":"robin@example.test","cc":"","bcc":"hidden@example.test","subject":"Draft","body":body,"revision":revision})
}

#[tokio::test]
async fn paging_search_detail_and_pop_flags_persist_across_reopen() {
    let (dir, p) = profile().await;
    seed(&p, 125).await;
    let first = request(&p, page(0)).await;
    assert_eq!(first["total"], 125);
    assert_eq!(first["mail"].as_array().unwrap().len(), 50);
    assert_eq!(first["mail"][0]["subject"], "Message 124");
    assert!(first["mail"][0].get("body").is_none());
    assert!(first["mail"][0].get("raw").is_none());
    let second = request(&p, page(50)).await;
    assert_eq!(second["mail"][0]["subject"], "Message 074");
    let last = request(&p, page(100)).await;
    assert_eq!(last["mail"].as_array().unwrap().len(), 25);
    let id = first["mail"][0]["id"].as_str().unwrap();
    let detail = request(&p, json!({"op":"detail","id":id})).await;
    assert!(detail["body"].as_str().unwrap().contains("Body needle 124"));
    let found = request(
        &p,
        json!({"op":"page","folder":"Inbox","query":"needle 124"}),
    )
    .await;
    assert_eq!(found["total"], 1);
    let punctuation = request(
        &p,
        json!({"op":"page","folder":"Inbox","query":"\" OR * -"}),
    )
    .await;
    assert_eq!(punctuation["total"], 0);
    request(
        &p,
        json!({"op":"mutate","action_id":"individual-one","id":id,"folder":"Archive","unread":false,"starred":true}),
    )
    .await;
    let actions = request(&p, json!({"op":"mail_actions"})).await;
    assert_eq!(actions["actions"].as_array().unwrap().len(), 1);
    assert_eq!(actions["actions"][0]["id"], "individual-one");
    assert_eq!(actions["actions"][0]["status"], "succeeded");
    assert_eq!(actions["actions"][0]["fields"]["folder"], "Archive");
    let reopened = MobileProfile::open(dir.path().join("mail.sqlite3").to_str().unwrap().into())
        .await
        .unwrap();
    let archived = request(&reopened, json!({"op":"page","folder":"Archive"})).await;
    assert_eq!(archived["total"], 1);
    assert_eq!(archived["mail"][0]["unread"], false);
    assert_eq!(archived["mail"][0]["starred"], true);
    assert_eq!(request(&reopened, page(0)).await["unread"], 62);
}

#[tokio::test]
async fn interrupted_individual_action_requires_review_after_reopen() {
    let (dir, p) = profile().await;
    seed(&p, 1).await;
    p.database.write(|db| {
        db.execute("INSERT INTO individual_mail_actions(id,mail,account,fields,status,created) VALUES('held','fixture:INBOX:0','fixture','{\"unread\":false}','running',1)",[])?;
        Ok(())
    }).await.unwrap();
    drop(p);
    let reopened = MobileProfile::open(dir.path().join("mail.sqlite3").to_str().unwrap().into())
        .await
        .unwrap();
    let actions = request(&reopened, json!({"op":"mail_actions"})).await;
    assert_eq!(actions["actions"][0]["status"], "uncertain");
    assert!(
        actions["actions"][0]["error"]
            .as_str()
            .unwrap()
            .contains("Refresh")
    );
}

#[tokio::test]
async fn reopen_requeues_only_changes_whose_connection_never_opened() {
    let (dir, p) = profile().await;
    seed(&p, 3).await;
    p.database.write(|db| {
        db.execute("INSERT INTO individual_mail_actions(id,mail,account,fields,status,created,error) VALUES('offline-move','fixture:INBOX:0','fixture','{\"folder\":\"Trash\"}','uncertain',1,'Could not reach the mail server: failed to lookup address information: No address associated with hostname')",[])?;
        db.execute("INSERT INTO individual_mail_actions(id,mail,account,fields,status,created,error) VALUES('unknown-move','fixture:INBOX:1','fixture','{\"folder\":\"Trash\"}','uncertain',2,'The server did not confirm this change. Refresh its folders before another action.')",[])?;
        db.execute("INSERT INTO pending_moves(id,destination) VALUES('fixture:INBOX:0','Trash'),('fixture:INBOX:1','Trash')",[])?;
        Ok(())
    }).await.unwrap();
    drop(p);
    let reopened = MobileProfile::open(dir.path().join("mail.sqlite3").to_str().unwrap().into())
        .await
        .unwrap();
    reopened
        .database
        .read(|db| {
            let status = |id: &str| -> rusqlite::Result<String> {
                db.query_row(
                    "SELECT status FROM individual_mail_actions WHERE id=?1",
                    [id],
                    |row| row.get(0),
                )
            };
            assert_eq!(status("offline-move")?, "waiting");
            assert_eq!(status("unknown-move")?, "uncertain");
            let pending: Vec<String> = db
                .prepare("SELECT id FROM pending_moves ORDER BY id")?
                .query_map([], |row| row.get(0))?
                .collect::<Result<_, _>>()?;
            assert_eq!(pending, ["fixture:INBOX:1"]);
            Ok(())
        })
        .await
        .unwrap();
}

#[tokio::test]
async fn queued_individual_action_can_cancel_before_provider_dispatch() {
    let (dir, p) = profile().await;
    seed(&p, 1).await;
    p.database
        .write(|db| {
            db.execute(
                "UPDATE accounts SET settings=json_set(settings,'$.protocol','Imap')",
                [],
            )?;
            Ok(())
        })
        .await
        .unwrap();
    assert_eq!(
        request(
            &p,
            json!({"op":"mutate","action_id":"queued","id":"fixture:INBOX:0","folder":"Archive"})
        )
        .await["status"],
        "waiting"
    );
    assert_eq!(
        request(
            &p,
            json!({"op":"mutate","action_id":"queued-flag","id":"fixture:INBOX:0","unread":false})
        )
        .await["status"],
        "waiting"
    );
    drop(p);
    let p = MobileProfile::open(dir.path().join("mail.sqlite3").to_str().unwrap().into())
        .await
        .unwrap();
    assert_eq!(request(&p, page(0)).await["total"], 0);
    assert_eq!(
        request(&p, json!({"op":"page","folder":"Archive"})).await["total"],
        1
    );
    let projected_detail = request(&p, json!({"op":"detail","id":"fixture:INBOX:0"})).await;
    assert_eq!(projected_detail["summary"]["folder"], "Archive");
    assert_eq!(projected_detail["summary"]["unread"], false);
    assert_eq!(
        request(&p, json!({"op":"cancel_mail_action","id":"queued"})).await["status"],
        "cancelled"
    );
    assert_eq!(
        request(&p, json!({"op":"mail_actions"})).await["actions"][1]["status"],
        "cancelled"
    );
    assert_eq!(request(&p, page(0)).await["total"], 1);
    assert_eq!(
        request(&p, json!({"op":"page","folder":"Inbox","filter":"Unread"})).await["total"],
        0
    );
    assert_eq!(
        request(&p, json!({"op":"page","folder":"Archive"})).await["total"],
        0
    );
    assert_eq!(
        request(&p, json!({"op":"cancel_mail_action","id":"queued-flag"})).await["status"],
        "cancelled"
    );
    assert_eq!(
        request(&p, json!({"op":"page","folder":"Inbox","filter":"Unread"})).await["total"],
        1
    );
    let restored_detail = request(&p, json!({"op":"detail","id":"fixture:INBOX:0"})).await;
    assert_eq!(restored_detail["summary"]["folder"], "INBOX");
    assert_eq!(restored_detail["summary"]["unread"], true);
    assert_eq!(
        p.database
            .read(
                |db| Ok(db.query_row("SELECT COUNT(*) FROM mail_intents", [], |r| r
                    .get::<_, i64>(0))?),
            )
            .await
            .unwrap(),
        0
    );
}

#[tokio::test]
async fn startup_resume_cancels_an_action_superseded_by_newer_field_intent() {
    let (_dir, p) = profile().await;
    seed(&p, 1).await;
    p.database
        .write(|db| {
            db.execute(
                "UPDATE accounts SET settings=json_set(settings,'$.protocol','Imap')",
                [],
            )?;
            Ok(())
        })
        .await
        .unwrap();
    let first =
        json!({"op":"mutate","action_id":"older","id":"fixture:INBOX:0","folder":"Archive"});
    assert_eq!(request(&p, first.clone()).await["status"], "waiting");
    assert_eq!(
        request(
            &p,
            json!({"op":"mutate","action_id":"newer","id":"fixture:INBOX:0","folder":"Trash"})
        )
        .await["status"],
        "waiting"
    );
    assert_eq!(request(&p, first).await["status"], "cancelled");
    assert_eq!(request(&p, page(0)).await["total"], 0);
    let trash = request(&p, json!({"op":"page","folder":"Trash"})).await;
    assert_eq!(trash["total"], 1);
    assert_eq!(trash["mail"][0]["folder"], "Trash");
    let physical = p
        .database
        .read(|db| {
            Ok(db.query_row(
                "SELECT folder FROM mail WHERE id='fixture:INBOX:0'",
                [],
                |row| row.get::<_, String>(0),
            )?)
        })
        .await
        .unwrap();
    assert_eq!(physical, "INBOX");
}

#[tokio::test]
async fn terminal_individual_action_survives_source_removal() {
    let (_dir, p) = profile().await;
    seed(&p, 1).await;
    let action =
        json!({"op":"mutate","action_id":"finished","id":"fixture:INBOX:0","unread":false});
    assert_eq!(request(&p, action.clone()).await["status"], "succeeded");
    p.database
        .write(|db| {
            db.execute("DELETE FROM mail WHERE id='fixture:INBOX:0'", [])?;
            Ok(())
        })
        .await
        .unwrap();
    assert_eq!(request(&p, action).await["status"], "succeeded");
}

#[tokio::test]
async fn confirmed_individual_action_undo_restores_saved_baseline_once() {
    let (_dir, p) = profile().await;
    seed(&p, 1).await;
    let before = request(&p, page(0)).await;
    let baseline_unread = before["mail"][0]["unread"].clone();
    let baseline_starred = before["mail"][0]["starred"].clone();
    let changed = request(
        &p,
        json!({"op":"mutate","action_id":"change","id":"fixture:INBOX:0","folder":"Archive","unread":false,"starred":true}),
    )
    .await;
    assert_eq!(changed["status"], "succeeded");
    let undo = json!({"op":"undo_mail_action","id":"change"});
    assert_eq!(request(&p, undo.clone()).await["status"], "succeeded");
    assert_eq!(request(&p, undo).await["status"], "succeeded");
    let inbox = request(&p, page(0)).await;
    assert_eq!(inbox["mail"][0]["folder"], "INBOX");
    assert_eq!(inbox["mail"][0]["unread"], baseline_unread);
    assert_eq!(inbox["mail"][0]["starred"], baseline_starred);
    let actions = request(&p, json!({"op":"mail_actions"})).await;
    assert_eq!(actions["actions"][0]["id"], "change:undo");
}

#[tokio::test]
async fn queued_independent_flags_survive_an_earlier_flag_receipt() {
    let (_dir, p) = profile().await;
    seed(&p, 1).await;
    p.database
        .write(|db| {
            db.execute(
                "UPDATE accounts SET settings=json_set(settings,'$.protocol','Imap')",
                [],
            )?;
            Ok(())
        })
        .await
        .unwrap();
    let provider = Arc::new(FlagInspector {
        inspections: AtomicUsize::new(0),
        writes: AtomicUsize::new(0),
        started: tokio::sync::Notify::new(),
        gate: Mutex::new(None),
    });
    *p.operations.provider.lock().unwrap() = Some(provider.clone());
    let mut read =
        json!({"op":"mutate","action_id":"read-first","id":"fixture:INBOX:0","unread":false});
    let mut flag =
        json!({"op":"mutate","action_id":"flag-second","id":"fixture:INBOX:0","starred":false});
    assert_eq!(request(&p, read.clone()).await["status"], "waiting");
    assert_eq!(request(&p, flag.clone()).await["status"], "waiting");
    read["password"] = json!("secret");
    flag["password"] = json!("secret");
    assert_eq!(request(&p, read).await["status"], "succeeded");
    assert_eq!(request(&p, flag).await["status"], "succeeded");
    assert_eq!(provider.writes.load(Ordering::SeqCst), 2);
    let detail = request(&p, json!({"op":"detail","id":"fixture:INBOX:0"})).await;
    assert_eq!(detail["summary"]["unread"], false);
    assert_eq!(detail["summary"]["starred"], false);
}

#[tokio::test]
async fn queued_provider_claim_rechecks_newer_intent_after_account_wait() {
    let (_dir, profile) = profile().await;
    let p = Arc::new(profile);
    seed(&p, 1).await;
    p.database
        .write(|db| {
            db.execute(
                "UPDATE accounts SET settings=json_set(settings,'$.protocol','Imap')",
                [],
            )?;
            Ok(())
        })
        .await
        .unwrap();
    let provider = Arc::new(FlagInspector {
        inspections: AtomicUsize::new(0),
        writes: AtomicUsize::new(0),
        started: tokio::sync::Notify::new(),
        gate: Mutex::new(None),
    });
    *p.operations.provider.lock().unwrap() = Some(provider.clone());
    let first = json!({"op":"mutate","action_id":"older-queued","id":"fixture:INBOX:0","unread":false,"password":"secret"});
    let guard = p.operations.account("fixture").await;
    let worker = MobileProfile {
        database: p.database.clone(),
        operations: p.operations.clone(),
    };
    let pending = tokio::spawn(async move { request(&worker, first).await });
    p.operations.mutation_waiting.notified().await;
    let mut newer =
        json!({"op":"mutate","action_id":"newer-queued","id":"fixture:INBOX:0","unread":true});
    assert_eq!(request(&p, newer.clone()).await["status"], "waiting");
    drop(guard);
    assert_eq!(pending.await.unwrap()["status"], "cancelled");
    assert_eq!(provider.writes.load(Ordering::SeqCst), 0);
    newer["password"] = json!("secret");
    assert_eq!(request(&p, newer).await["status"], "succeeded");
    assert_eq!(provider.writes.load(Ordering::SeqCst), 1);
}

#[tokio::test]
async fn partial_compound_claim_dispatches_and_undoes_only_owned_fields() {
    let (_dir, p) = profile().await;
    seed(&p, 1).await;
    p.database
        .write(|db| {
            db.execute(
                "UPDATE accounts SET settings=json_set(settings,'$.protocol','Imap')",
                [],
            )?;
            Ok(())
        })
        .await
        .unwrap();
    let mut provider = MockReceiptProvider::new();
    provider.expect_move_mail().times(0);
    provider.expect_inspect_move().times(0);
    provider
        .expect_set_flags()
        .withf(|_, _, _, flags| flags.unread == Some(false) && flags.starred.is_none())
        .times(1)
        .returning(|_, _, _, _| Ok(()));
    provider
        .expect_set_flags()
        .withf(|_, _, _, flags| flags.unread.is_none() && flags.starred == Some(true))
        .times(1)
        .returning(|_, _, _, _| Ok(()));
    provider
        .expect_set_flags()
        .withf(|_, _, _, flags| flags.unread == Some(true) && flags.starred.is_none())
        .times(1)
        .returning(|_, _, _, _| Ok(()));
    *p.operations.provider.lock().unwrap() = Some(Arc::new(provider));
    let guard = p.operations.account("fixture").await;
    let worker = MobileProfile {
        database: p.database.clone(),
        operations: p.operations.clone(),
    };
    let first = tokio::spawn(async move {
        request(&worker,json!({"op":"mutate","action_id":"partial-first","id":"fixture:INBOX:0","unread":false,"starred":false,"password":"secret"})).await
    });
    p.operations.mutation_waiting.notified().await;
    let mut newer =
        json!({"op":"mutate","action_id":"partial-newer","id":"fixture:INBOX:0","starred":true});
    assert_eq!(request(&p, newer.clone()).await["status"], "waiting");
    drop(guard);
    assert_eq!(first.await.unwrap()["status"], "succeeded");
    let accepted: String = p
        .database
        .read(|db| {
            Ok(db.query_row(
                "SELECT accepted_fields FROM individual_mail_actions WHERE id='partial-first'",
                [],
                |row| row.get(0),
            )?)
        })
        .await
        .unwrap();
    let accepted: Value = serde_json::from_str(&accepted).unwrap();
    assert_eq!(accepted["unread"], false);
    assert!(accepted["starred"].is_null());
    newer["password"] = json!("secret");
    assert_eq!(request(&p, newer).await["status"], "succeeded");
    assert_eq!(
        request(
            &p,
            json!({"op":"undo_mail_action","id":"partial-first","password":"secret"})
        )
        .await["status"],
        "succeeded"
    );
    let mail = p
        .database
        .read(|db| operations::stored_mail(db, "fixture:INBOX:0"))
        .await
        .unwrap();
    assert!(mail.unread);
    assert!(mail.starred);
}

#[tokio::test]
async fn partial_compound_receipt_repairs_only_accepted_field_after_restart() {
    let (dir, p) = profile().await;
    seed(&p, 1).await;
    p.database.write(|db|{
        db.execute("UPDATE accounts SET settings=json_set(settings,'$.protocol','Imap')",[])?;
        db.execute_batch("CREATE TRIGGER fail_partial_cache BEFORE UPDATE OF unread ON mail BEGIN SELECT RAISE(ABORT,'fixture cache failure'); END;")?;
        Ok(())
    }).await.unwrap();
    let mut provider = MockReceiptProvider::new();
    provider.expect_move_mail().times(0);
    provider.expect_inspect_move().times(0);
    provider
        .expect_set_flags()
        .withf(|_, _, _, flags| flags.unread == Some(false) && flags.starred.is_none())
        .times(1)
        .returning(|_, _, _, _| Ok(()));
    let provider = Arc::new(provider);
    *p.operations.provider.lock().unwrap() = Some(provider.clone());
    let guard = p.operations.account("fixture").await;
    let worker = MobileProfile {
        database: p.database.clone(),
        operations: p.operations.clone(),
    };
    let first = tokio::spawn(async move {
        request(&worker,json!({"op":"mutate","action_id":"partial-repair","id":"fixture:INBOX:0","unread":false,"starred":false,"password":"secret"})).await
    });
    p.operations.mutation_waiting.notified().await;
    assert_eq!(request(&p,json!({"op":"mutate","action_id":"partial-repair-newer","id":"fixture:INBOX:0","starred":true})).await["status"],"waiting");
    drop(guard);
    assert_eq!(first.await.unwrap()["status"], "repair");
    drop(p);
    let reopened = MobileProfile::open(dir.path().join("mail.sqlite3").to_string_lossy().into())
        .await
        .unwrap();
    *reopened.operations.provider.lock().unwrap() = Some(provider);
    reopened
        .database
        .write(|db| {
            db.execute_batch("DROP TRIGGER fail_partial_cache;")?;
            Ok(())
        })
        .await
        .unwrap();
    assert_eq!(
        request(
            &reopened,
            json!({"op":"inspect_mail_action","id":"partial-repair"})
        )
        .await["status"],
        "succeeded"
    );
    let mail = reopened
        .database
        .read(|db| operations::stored_mail(db, "fixture:INBOX:0"))
        .await
        .unwrap();
    assert!(!mail.unread);
    assert!(mail.starred);
}

#[tokio::test]
async fn partial_compound_unknown_result_inspects_only_accepted_field_after_restart() {
    let (dir, p) = profile().await;
    seed(&p, 1).await;
    p.database
        .write(|db| {
            db.execute(
                "UPDATE accounts SET settings=json_set(settings,'$.protocol','Imap')",
                [],
            )?;
            Ok(())
        })
        .await
        .unwrap();
    let mut provider = MockReceiptProvider::new();
    provider.expect_move_mail().times(0);
    provider.expect_inspect_move().times(0);
    provider
        .expect_set_flags()
        .withf(|_, _, _, flags| flags.unread == Some(false) && flags.starred.is_none())
        .times(1)
        .returning(|_, _, _, _| anyhow::bail!("connection lost after STORE"));
    provider
        .expect_inspect_flags()
        .times(1)
        .returning(|_, _, _| {
            Ok(shep_mail_core::mail_actions::Flags {
                unread: Some(false),
                starred: Some(false),
            })
        });
    let provider = Arc::new(provider);
    *p.operations.provider.lock().unwrap() = Some(provider.clone());
    let guard = p.operations.account("fixture").await;
    let worker = MobileProfile {
        database: p.database.clone(),
        operations: p.operations.clone(),
    };
    let first = tokio::spawn(async move {
        request(&worker,json!({"op":"mutate","action_id":"partial-unknown","id":"fixture:INBOX:0","unread":false,"starred":false,"password":"secret"})).await
    });
    p.operations.mutation_waiting.notified().await;
    assert_eq!(request(&p, json!({"op":"mutate","action_id":"partial-unknown-newer","id":"fixture:INBOX:0","starred":true})).await["status"], "waiting");
    drop(guard);
    assert_eq!(first.await.unwrap()["status"], "uncertain");
    drop(p);
    let reopened = MobileProfile::open(dir.path().join("mail.sqlite3").to_string_lossy().into())
        .await
        .unwrap();
    *reopened.operations.provider.lock().unwrap() = Some(provider);
    assert_eq!(
        request(
            &reopened,
            json!({"op":"inspect_mail_action","id":"partial-unknown","password":"secret"})
        )
        .await["status"],
        "succeeded"
    );
    let mail = reopened
        .database
        .read(|db| operations::stored_mail(db, "fixture:INBOX:0"))
        .await
        .unwrap();
    assert!(!mail.unread);
    assert!(mail.starred);
}

#[tokio::test]
async fn fully_superseded_compound_action_never_reaches_provider() {
    let (_dir, p) = profile().await;
    seed(&p, 1).await;
    p.database
        .write(|db| {
            db.execute(
                "UPDATE accounts SET settings=json_set(settings,'$.protocol','Imap')",
                [],
            )?;
            Ok(())
        })
        .await
        .unwrap();
    let mut provider = MockReceiptProvider::new();
    provider.expect_move_mail().times(0);
    provider.expect_set_flags().times(0);
    provider.expect_inspect_flags().times(0);
    provider.expect_inspect_move().times(0);
    *p.operations.provider.lock().unwrap() = Some(Arc::new(provider));
    let guard = p.operations.account("fixture").await;
    let worker = MobileProfile {
        database: p.database.clone(),
        operations: p.operations.clone(),
    };
    let first = tokio::spawn(async move {
        request(&worker,json!({"op":"mutate","action_id":"compound-superseded","id":"fixture:INBOX:0","unread":false,"starred":false,"password":"secret"})).await
    });
    p.operations.mutation_waiting.notified().await;
    assert_eq!(request(&p, json!({"op":"mutate","action_id":"compound-newer","id":"fixture:INBOX:0","unread":true,"starred":true})).await["status"], "waiting");
    drop(guard);
    assert_eq!(first.await.unwrap()["status"], "cancelled");
}

#[tokio::test]
async fn runnable_actions_page_beyond_fifty_with_a_stable_cursor() {
    let (_dir, p) = profile().await;
    seed(&p, 1).await;
    p.database
        .write(|db| {
            db.execute_batch(
                "WITH RECURSIVE rows(value) AS (VALUES(0) UNION ALL SELECT value+1 FROM rows WHERE value<99999)
                 INSERT INTO individual_mail_actions(id,mail,account,fields,physical,intent_revision,status,created)
                 SELECT printf('runnable-%06d',value),'fixture:INBOX:0','fixture','{\"folder\":null,\"unread\":false,\"starred\":null}','{}',0,'waiting',value FROM rows;",
            )?;
            Ok(())
        })
        .await
        .unwrap();
    let first = request(&p, json!({"op":"mail_actions","runnable":true})).await;
    assert_eq!(first["actions"].as_array().unwrap().len(), 50);
    let last = first["actions"].as_array().unwrap().last().unwrap();
    let second = request(
        &p,
        json!({"op":"mail_actions","runnable":true,"after_created":last["created"],"after_id":last["id"]}),
    )
    .await;
    assert_eq!(second["actions"].as_array().unwrap().len(), 50);
    assert_eq!(second["actions"][0]["id"], "runnable-000050");
    p.database
        .read(|db| {
            let mut query = db.prepare(operations::RUNNABLE_ACTIONS_AFTER)?;
            let rows = query
                .query_map(params![99_949_i64, "runnable-099949"], |_| Ok(()))?
                .collect::<rusqlite::Result<Vec<_>>>()?;
            assert_eq!(rows.len(), 50);
            assert_eq!(query.get_status(StatementStatus::Sort), 0);
            assert!(query.get_status(StatementStatus::FullscanStep) < 100);
            assert!(query.get_status(StatementStatus::VmStep) < 2_000);
            Ok(())
        })
        .await
        .unwrap();
}

#[tokio::test]
async fn remote_move_and_flags_are_rejected_before_admission() {
    let (_dir, p) = profile().await;
    seed(&p, 1).await;
    p.database
        .write(|db| {
            db.execute(
                "UPDATE accounts SET settings=json_set(settings,'$.protocol','Imap')",
                [],
            )?;
            Ok(())
        })
        .await
        .unwrap();
    let reply: Value = serde_json::from_str(&p.request(json!({"op":"mutate","action_id":"unsupported-compound","id":"fixture:INBOX:0","folder":"Archive","unread":false,"password":"secret"}).to_string()).await.unwrap()).unwrap();
    assert!(
        reply["error"]
            .as_str()
            .unwrap()
            .contains("separate actions")
    );
    p.database
        .read(|db| {
            assert_eq!(
                db.query_row(
                    "SELECT COUNT(*) FROM individual_mail_actions WHERE id='unsupported-compound'",
                    [],
                    |row| row.get::<_, i64>(0)
                )?,
                0
            );
            Ok(())
        })
        .await
        .unwrap();
}

#[tokio::test]
async fn queued_provider_claim_rejects_identity_replaced_while_waiting_for_account() {
    let (_dir, p) = profile().await;
    seed(&p, 1).await;
    p.database
        .write(|db| {
            db.execute(
                "UPDATE accounts SET settings=json_set(settings,'$.protocol','Imap')",
                [],
            )?;
            Ok(())
        })
        .await
        .unwrap();
    let provider = Arc::new(FlagInspector {
        inspections: AtomicUsize::new(0),
        writes: AtomicUsize::new(0),
        started: tokio::sync::Notify::new(),
        gate: Mutex::new(None),
    });
    *p.operations.provider.lock().unwrap() = Some(provider.clone());
    let guard = p.operations.account("fixture").await;
    let worker = MobileProfile {
        database: p.database.clone(),
        operations: p.operations.clone(),
    };
    let pending = tokio::spawn(async move {
        worker
            .request(json!({"op":"mutate","action_id":"claim-replaced","id":"fixture:INBOX:0","starred":false,"password":"secret"}).to_string())
            .await
            .unwrap()
    });
    p.operations.mutation_waiting.notified().await;
    p.database
        .write(|db| {
            db.execute(
                "UPDATE mail SET raw=?2 WHERE id=?1",
                params!["fixture:INBOX:0", b"replacement".as_slice()],
            )?;
            Ok(())
        })
        .await
        .unwrap();
    drop(guard);
    let reply: Value = serde_json::from_str(&pending.await.unwrap()).unwrap();
    assert!(
        reply["error"]
            .as_str()
            .unwrap()
            .contains("no provider operation was started")
    );
    assert_eq!(provider.writes.load(Ordering::SeqCst), 0);
    p.database
        .read(|db| {
            let (status, intents): (String, i64) = db.query_row(
                "SELECT status,(SELECT COUNT(*) FROM mail_intents) FROM individual_mail_actions WHERE id='claim-replaced'",
                [],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )?;
            assert_eq!(status, "rejected");
            assert_eq!(intents, 0);
            Ok(())
        })
        .await
        .unwrap();
}

#[tokio::test]
async fn duplicate_queued_action_claims_the_provider_once() {
    let (_dir, profile) = profile().await;
    let p = Arc::new(profile);
    seed(&p, 1).await;
    p.database
        .write(|db| {
            db.execute(
                "UPDATE accounts SET settings=json_set(settings,'$.protocol','Imap')",
                [],
            )?;
            Ok(())
        })
        .await
        .unwrap();
    let provider = Arc::new(FlagInspector {
        inspections: AtomicUsize::new(0),
        writes: AtomicUsize::new(0),
        started: tokio::sync::Notify::new(),
        gate: Mutex::new(None),
    });
    *p.operations.provider.lock().unwrap() = Some(provider.clone());
    let action = json!({"op":"mutate","action_id":"duplicate","id":"fixture:INBOX:0","unread":false,"password":"secret"});
    let guard = p.operations.account("fixture").await;
    let worker = p.clone();
    let first = action.clone();
    let one = tokio::spawn(async move { request(&worker, first).await });
    p.operations.mutation_waiting.notified().await;
    let worker = p.clone();
    let two = tokio::spawn(async move { request(&worker, action).await });
    p.operations.mutation_waiting.notified().await;
    drop(guard);
    assert_eq!(one.await.unwrap()["status"], "succeeded");
    let second = two.await.unwrap();
    assert!(matches!(
        second["status"].as_str(),
        Some("running" | "succeeded")
    ));
    assert_eq!(provider.writes.load(Ordering::SeqCst), 1);
}

#[tokio::test]
async fn queued_flag_follows_an_acknowledged_move_but_rejects_replaced_content() {
    for replace in [false, true] {
        let (_dir, p) = profile().await;
        seed(&p, 1).await;
        p.database
            .write(|db| {
                db.execute(
                    "UPDATE accounts SET settings=json_set(settings,'$.protocol','Imap')",
                    [],
                )?;
                Ok(())
            })
            .await
            .unwrap();
        let provider = Arc::new(FlagInspector {
            inspections: AtomicUsize::new(0),
            writes: AtomicUsize::new(0),
            started: tokio::sync::Notify::new(),
            gate: Mutex::new(None),
        });
        *p.operations.provider.lock().unwrap() = Some(provider.clone());
        let mut action =
            json!({"op":"mutate","action_id":"after-move","id":"fixture:INBOX:0","starred":false});
        assert_eq!(request(&p, action.clone()).await["status"], "waiting");
        p.database
            .write(move |db| {
                let tx = db.transaction()?;
                let source = operations::stored_mail(&tx, "fixture:INBOX:0")?;
                let raw: Vec<u8> =
                    tx.query_row("SELECT raw FROM mail WHERE id=?1", [&source.id], |row| {
                        row.get(0)
                    })?;
                let receipt = shep_mail_core::mail_actions::MoveReceipt::server(
                    &source,
                    "fixture",
                    "Archive",
                    Some("41.2".into()),
                    shep_mail_core::mail_actions::Fingerprint::of(&raw),
                );
                operations::save_move(&tx, &source.id, &receipt)?;
                if replace {
                    tx.execute(
                        "UPDATE mail SET raw=?2 WHERE id=?1",
                        params![
                            source.id,
                            b"Different message with reused identity".as_slice()
                        ],
                    )?;
                }
                tx.commit()?;
                Ok(())
            })
            .await
            .unwrap();
        action["password"] = json!("secret");
        let result = request(&p, action).await;
        assert_eq!(
            result["status"],
            if replace { "rejected" } else { "succeeded" }
        );
        assert_eq!(
            provider.writes.load(Ordering::SeqCst),
            usize::from(!replace)
        );
        if !replace {
            let mail = p
                .database
                .read(|db| operations::stored_mail(db, "fixture:INBOX:0"))
                .await
                .unwrap();
            assert_eq!(mail.folder, "Archive");
            assert_eq!(mail.remote_id, "41.2");
            assert!(!mail.starred);
            let physical = p
                .database
                .read(|db| {
                    Ok(db.query_row(
                        "SELECT physical FROM individual_mail_actions WHERE id='after-move'",
                        [],
                        |row| row.get::<_, String>(0),
                    )?)
                })
                .await
                .unwrap();
            let physical: Value = serde_json::from_str(&physical).unwrap();
            assert_eq!(physical["folder"], "Archive");
            assert_eq!(physical["remote_id"], "41.2");
            let undone = request(
                &p,
                json!({"op":"undo_mail_action","id":"after-move","password":"secret"}),
            )
            .await;
            assert_eq!(undone["status"], "succeeded");
            assert_eq!(provider.writes.load(Ordering::SeqCst), 2);
            assert!(
                p.database
                    .read(|db| Ok(operations::stored_mail(db, "fixture:INBOX:0")?.starred))
                    .await
                    .unwrap()
            );
        }
    }
}

#[tokio::test]
async fn acknowledged_flag_repairs_cache_after_restart_without_provider_replay() {
    let (dir, p) = profile().await;
    seed(&p, 1).await;
    p.database
        .write(|db| {
            db.execute(
                "UPDATE accounts SET settings=json_set(settings,'$.protocol','Imap')",
                [],
            )?;
            db.execute_batch(
                "CREATE TRIGGER fail_acknowledged_flag_cache BEFORE UPDATE OF starred ON mail BEGIN SELECT RAISE(ABORT,'fixture cache failure'); END;",
            )?;
            Ok(())
        })
        .await
        .unwrap();
    let provider = Arc::new(FlagInspector {
        inspections: AtomicUsize::new(0),
        writes: AtomicUsize::new(0),
        started: tokio::sync::Notify::new(),
        gate: Mutex::new(None),
    });
    *p.operations.provider.lock().unwrap() = Some(provider.clone());
    let result = request(
        &p,
        json!({"op":"mutate","action_id":"repair-flags","id":"fixture:INBOX:0","starred":false,"password":"secret"}),
    )
    .await;
    assert_eq!(result["status"], "repair");
    assert_eq!(provider.writes.load(Ordering::SeqCst), 1);
    assert!(
        p.database
            .read(|db| Ok(operations::stored_mail(db, "fixture:INBOX:0")?.starred))
            .await
            .unwrap()
    );
    drop(p);

    let reopened = MobileProfile::open(dir.path().join("mail.sqlite3").to_string_lossy().into())
        .await
        .unwrap();
    *reopened.operations.provider.lock().unwrap() = Some(provider.clone());
    reopened
        .database
        .write(|db| {
            db.execute_batch("DROP TRIGGER fail_acknowledged_flag_cache;")?;
            Ok(())
        })
        .await
        .unwrap();
    let repaired = request(
        &reopened,
        json!({"op":"inspect_mail_action","id":"repair-flags"}),
    )
    .await;
    assert_eq!(repaired["status"], "succeeded");
    assert_eq!(provider.writes.load(Ordering::SeqCst), 1);
    assert_eq!(provider.inspections.load(Ordering::SeqCst), 0);
    assert!(
        !reopened
            .database
            .read(|db| Ok(operations::stored_mail(db, "fixture:INBOX:0")?.starred))
            .await
            .unwrap()
    );
    reopened
        .database
        .write(|db| {
            db.execute("UPDATE mail SET starred=1 WHERE id='fixture:INBOX:0'", [])?;
            db.execute_batch(
                "CREATE TRIGGER fail_second_flag_cache BEFORE UPDATE OF starred ON mail BEGIN SELECT RAISE(ABORT,'fixture cache failure'); END;",
            )?;
            Ok(())
        })
        .await
        .unwrap();
    let second = request(
        &reopened,
        json!({"op":"mutate","action_id":"repair-flags-superseded","id":"fixture:INBOX:0","starred":false,"password":"secret"}),
    )
    .await;
    assert_eq!(second["status"], "repair");
    reopened
        .database
        .write(|db| {
            operations::record_intent(db, "fixture:INBOX:0", &["starred"])?;
            db.execute_batch("DROP TRIGGER fail_second_flag_cache;")?;
            Ok(())
        })
        .await
        .unwrap();
    let repaired = request(
        &reopened,
        json!({"op":"inspect_mail_action","id":"repair-flags-superseded"}),
    )
    .await;
    assert_eq!(repaired["status"], "succeeded");
    assert!(
        reopened
            .database
            .read(|db| Ok(operations::stored_mail(db, "fixture:INBOX:0")?.starred))
            .await
            .unwrap()
    );
    assert_eq!(provider.writes.load(Ordering::SeqCst), 2);
}

#[tokio::test]
async fn acknowledged_move_repairs_exact_receipt_after_restart_without_provider_replay() {
    let (dir, p) = profile().await;
    seed(&p, 1).await;
    p.database
        .write(|db| {
            db.execute(
                "UPDATE accounts SET settings=json_set(settings,'$.protocol','Imap')",
                [],
            )?;
            db.execute_batch(
                "CREATE TRIGGER fail_acknowledged_move_cache BEFORE UPDATE OF folder ON mail BEGIN SELECT RAISE(ABORT,'fixture cache failure'); END;",
            )?;
            Ok(())
        })
        .await
        .unwrap();
    let provider = acknowledging_move_provider();
    *p.operations.provider.lock().unwrap() = Some(provider.clone());
    let result = request(
        &p,
        json!({"op":"mutate","action_id":"repair-move","id":"fixture:INBOX:0","folder":"Archive","password":"secret"}),
    )
    .await;
    assert_eq!(result["status"], "repair");
    drop(p);

    let reopened = MobileProfile::open(dir.path().join("mail.sqlite3").to_string_lossy().into())
        .await
        .unwrap();
    *reopened.operations.provider.lock().unwrap() = Some(provider.clone());
    reopened
        .database
        .write(|db| {
            db.execute_batch("DROP TRIGGER fail_acknowledged_move_cache;")?;
            Ok(())
        })
        .await
        .unwrap();
    let repaired = request(
        &reopened,
        json!({"op":"inspect_mail_action","id":"repair-move"}),
    )
    .await;
    assert_eq!(repaired["status"], "succeeded");
    let moved = reopened
        .database
        .read(|db| operations::stored_mail(db, "fixture:INBOX:0"))
        .await
        .unwrap();
    assert_eq!(moved.folder, "Archive");
    assert_eq!(moved.remote_id, "moved-uid");
    reopened
        .database
        .read(|db| {
            assert_eq!(
                db.query_row("SELECT COUNT(*) FROM pending_moves", [], |row| row
                    .get::<_, i64>(0))?,
                0
            );
            Ok(())
        })
        .await
        .unwrap();
}

#[tokio::test]
async fn acknowledged_move_without_uid_is_inspected_then_undo_uses_resolved_identity() {
    let (_dir, p) = profile().await;
    seed(&p, 1).await;
    p.database
        .write(|db| {
            db.execute(
                "UPDATE accounts SET settings=json_set(settings,'$.protocol','Imap')",
                [],
            )?;
            Ok(())
        })
        .await
        .unwrap();
    let mut resolved = p
        .database
        .read(|db| operations::stored_mail(db, "fixture:INBOX:0"))
        .await
        .unwrap();
    resolved.folder = "Archive".into();
    resolved.remote_id = "resolved-uid".into();
    let provider = unresolved_move_provider(resolved, 2);
    *p.operations.provider.lock().unwrap() = Some(provider);
    let moved = request(&p, json!({"op":"mutate","action_id":"unresolved-move","id":"fixture:INBOX:0","folder":"Archive","password":"secret"})).await;
    assert_eq!(moved["status"], "repair");
    assert!(
        moved["warning"]
            .as_str()
            .unwrap()
            .contains("destination identity needs recovery")
    );
    assert!(
        !moved["warning"]
            .as_str()
            .unwrap()
            .contains("cache could not save")
    );
    let inspected = request(
        &p,
        json!({"op":"inspect_mail_action","id":"unresolved-move","password":"secret"}),
    )
    .await;
    assert_eq!(inspected["status"], "succeeded");
    let current = p
        .database
        .read(|db| operations::stored_mail(db, "fixture:INBOX:0"))
        .await
        .unwrap();
    assert_eq!(
        (current.folder.as_str(), current.remote_id.as_str()),
        ("Archive", "resolved-uid")
    );
    let undone = request(
        &p,
        json!({"op":"undo_mail_action","id":"unresolved-move","password":"secret"}),
    )
    .await;
    assert_eq!(undone["status"], "succeeded");
    let current = p
        .database
        .read(|db| operations::stored_mail(db, "fixture:INBOX:0"))
        .await
        .unwrap();
    assert_eq!(
        (current.folder.as_str(), current.remote_id.as_str()),
        ("INBOX", "undo-uid")
    );
}

#[tokio::test]
async fn unresolved_move_cache_failure_restarts_into_inspection_without_replay() {
    let (dir, p) = profile().await;
    seed(&p, 1).await;
    p.database
        .write(|db| {
            db.execute("UPDATE accounts SET settings=json_set(settings,'$.protocol','Imap')", [])?;
            db.execute_batch("CREATE TRIGGER fail_unresolved_move_cache BEFORE UPDATE OF folder ON mail BEGIN SELECT RAISE(ABORT,'fixture cache failure'); END;")?;
            Ok(())
        })
        .await
        .unwrap();
    let mut resolved = p
        .database
        .read(|db| operations::stored_mail(db, "fixture:INBOX:0"))
        .await
        .unwrap();
    resolved.folder = "Archive".into();
    resolved.remote_id = "resolved-after-restart".into();
    let provider = unresolved_move_provider(resolved, 1);
    *p.operations.provider.lock().unwrap() = Some(provider.clone());
    let moved = request(&p, json!({"op":"mutate","action_id":"unresolved-restart","id":"fixture:INBOX:0","folder":"Archive","password":"secret"})).await;
    assert_eq!(moved["status"], "repair");
    drop(p);
    let reopened = MobileProfile::open(dir.path().join("mail.sqlite3").to_string_lossy().into())
        .await
        .unwrap();
    *reopened.operations.provider.lock().unwrap() = Some(provider);
    reopened
        .database
        .write(|db| {
            db.execute_batch("DROP TRIGGER fail_unresolved_move_cache;")?;
            Ok(())
        })
        .await
        .unwrap();
    let inspected = request(
        &reopened,
        json!({"op":"inspect_mail_action","id":"unresolved-restart","password":"secret"}),
    )
    .await;
    assert_eq!(inspected["status"], "succeeded");
    let current = reopened
        .database
        .read(|db| operations::stored_mail(db, "fixture:INBOX:0"))
        .await
        .unwrap();
    assert_eq!(
        (current.folder.as_str(), current.remote_id.as_str()),
        ("Archive", "resolved-after-restart")
    );
}

#[tokio::test]
async fn acknowledged_move_repair_refuses_a_replaced_cached_source_without_replay() {
    let (_dir, p) = profile().await;
    seed(&p, 1).await;
    p.database
        .write(|db| {
            db.execute("UPDATE accounts SET settings=json_set(settings,'$.protocol','Imap')", [])?;
            db.execute_batch("CREATE TRIGGER fail_move_cache_before_replace BEFORE UPDATE OF folder ON mail BEGIN SELECT RAISE(ABORT,'fixture cache failure'); END;")?;
            Ok(())
        })
        .await
        .unwrap();
    let provider = acknowledging_move_provider();
    *p.operations.provider.lock().unwrap() = Some(provider.clone());
    let result = request(&p, json!({"op":"mutate","action_id":"repair-replaced-move","id":"fixture:INBOX:0","folder":"Archive","password":"secret"})).await;
    assert_eq!(result["status"], "repair");
    p.database
        .write(|db| {
            db.execute_batch("DROP TRIGGER fail_move_cache_before_replace;")?;
            db.execute(
                "UPDATE mail SET raw=?2 WHERE id=?1",
                params!["fixture:INBOX:0", b"replacement".as_slice()],
            )?;
            Ok(())
        })
        .await
        .unwrap();
    let reviewed: Value = serde_json::from_str(
        &p.request(json!({"op":"inspect_mail_action","id":"repair-replaced-move"}).to_string())
            .await
            .unwrap(),
    )
    .unwrap();
    assert!(
        reviewed["error"]
            .as_str()
            .unwrap()
            .contains("no longer matches")
    );
    let current = p
        .database
        .read(|db| operations::stored_mail(db, "fixture:INBOX:0"))
        .await
        .unwrap();
    assert_eq!(current.folder, "INBOX");
    assert_eq!(
        p.database
            .read(|db| Ok(db.query_row(
                "SELECT raw FROM mail WHERE id='fixture:INBOX:0'",
                [],
                |row| row.get::<_, Vec<u8>>(0)
            )?))
            .await
            .unwrap(),
        b"replacement"
    );
}

#[tokio::test]
async fn older_move_repair_cannot_regress_a_later_acknowledged_move() {
    let (_dir, p) = profile().await;
    seed(&p, 1).await;
    p.database
        .write(|db| {
            db.execute("UPDATE accounts SET settings=json_set(settings,'$.protocol','Imap')", [])?;
            db.execute_batch("CREATE TRIGGER fail_old_move_cache BEFORE UPDATE OF folder ON mail BEGIN SELECT RAISE(ABORT,'fixture cache failure'); END;")?;
            Ok(())
        })
        .await
        .unwrap();
    let provider = acknowledging_move_provider();
    *p.operations.provider.lock().unwrap() = Some(provider.clone());
    assert_eq!(
        request(&p, json!({"op":"mutate","action_id":"old-move-repair","id":"fixture:INBOX:0","folder":"Archive","password":"secret"})).await["status"],
        "repair"
    );
    p.database
        .write(|db| {
            db.execute_batch("DROP TRIGGER fail_old_move_cache;")?;
            let tx = db.transaction()?;
            let source = operations::stored_mail(&tx, "fixture:INBOX:0")?;
            let raw: Vec<u8> =
                tx.query_row("SELECT raw FROM mail WHERE id=?1", [&source.id], |row| {
                    row.get(0)
                })?;
            let fingerprint = shep_mail_core::mail_actions::Fingerprint::of(&raw);
            let receipt = shep_mail_core::mail_actions::MoveReceipt::server(
                &source,
                &source.account_id,
                "Trash",
                Some("later-uid".into()),
                fingerprint,
            );
            operations::save_move(&tx, &source.id, &receipt)?;
            tx.commit()?;
            Ok(())
        })
        .await
        .unwrap();
    let reviewed: Value = serde_json::from_str(
        &p.request(json!({"op":"inspect_mail_action","id":"old-move-repair"}).to_string())
            .await
            .unwrap(),
    )
    .unwrap();
    assert!(
        reviewed["error"]
            .as_str()
            .unwrap()
            .contains("no longer matches")
    );
    let current = p
        .database
        .read(|db| operations::stored_mail(db, "fixture:INBOX:0"))
        .await
        .unwrap();
    assert_eq!(current.folder, "Trash");
    assert_eq!(current.remote_id, "later-uid");
}

#[tokio::test]
async fn typed_move_refusal_is_rejected_once_and_releases_pending_move() {
    let (_dir, p) = profile().await;
    seed(&p, 1).await;
    p.database
        .write(|db| {
            db.execute(
                "UPDATE accounts SET settings=json_set(settings,'$.protocol','Imap')",
                [],
            )?;
            Ok(())
        })
        .await
        .unwrap();
    let provider = refusing_move_provider();
    *p.operations.provider.lock().unwrap() = Some(provider.clone());
    let action = json!({"op":"mutate","action_id":"refused-move","id":"fixture:INBOX:0","folder":"Archive","password":"secret"});
    let rejected: Value =
        serde_json::from_str(&p.request(action.clone().to_string()).await.unwrap()).unwrap();
    assert!(
        rejected["error"]
            .as_str()
            .unwrap()
            .contains("provider refused move")
    );
    p.database
        .read(|db| {
            assert_eq!(
                db.query_row(
                    "SELECT status FROM individual_mail_actions WHERE id='refused-move'",
                    [],
                    |row| row.get::<_, String>(0)
                )?,
                "rejected"
            );
            assert_eq!(
                db.query_row("SELECT COUNT(*) FROM pending_moves", [], |row| row
                    .get::<_, i64>(0))?,
                0
            );
            Ok(())
        })
        .await
        .unwrap();
    let again: Value = serde_json::from_str(&p.request(action.to_string()).await.unwrap()).unwrap();
    assert_eq!(again["data"]["status"], "rejected");
}

#[tokio::test]
async fn unreachable_server_leaves_individual_actions_waiting_and_resumable() {
    let (_dir, p) = profile().await;
    seed(&p, 2).await;
    p.database
        .write(|db| {
            db.execute(
                "UPDATE accounts SET settings=json_set(settings,'$.protocol','Imap')",
                [],
            )?;
            Ok(())
        })
        .await
        .unwrap();
    *p.operations.provider.lock().unwrap() = Some(unreachable_provider());
    let moving = json!({"op":"mutate","action_id":"offline-move","id":"fixture:INBOX:0","folder":"Trash","password":"secret"});
    let flagging = json!({"op":"mutate","action_id":"offline-flags","id":"fixture:INBOX:1","unread":false,"password":"secret"});
    for action in [&moving, &flagging] {
        let reply: Value =
            serde_json::from_str(&p.request(action.to_string()).await.unwrap()).unwrap();
        assert_eq!(reply["data"]["status"], "waiting", "{reply}");
        assert!(
            reply["data"]["warning"]
                .as_str()
                .unwrap()
                .starts_with("Could not reach the mail server")
        );
    }
    p.database
        .read(|db| {
            let mut statuses = db.prepare(
                "SELECT status FROM individual_mail_actions WHERE id IN ('offline-move','offline-flags') ORDER BY id",
            )?;
            let statuses: Vec<String> = statuses
                .query_map([], |row| row.get(0))?
                .collect::<Result<_, _>>()?;
            assert_eq!(statuses, ["waiting", "waiting"]);
            assert_eq!(
                db.query_row("SELECT COUNT(*) FROM pending_moves", [], |row| row
                    .get::<_, i64>(0))?,
                0,
                "a move that never connected leaves no unconfirmed move behind"
            );
            Ok(())
        })
        .await
        .unwrap();
    let runnable = request(&p, json!({"op":"mail_actions","runnable":true})).await;
    assert_eq!(
        runnable["actions"].as_array().unwrap().len(),
        2,
        "{runnable}"
    );
    // Projection is kept, so the message still reads as moved while waiting.
    assert_eq!(
        request(&p, json!({"op":"page","folder":"Trash"})).await["total"],
        1
    );

    *p.operations.provider.lock().unwrap() = Some(acknowledging_move_provider());
    let resumed: Value =
        serde_json::from_str(&p.request(moving.to_string()).await.unwrap()).unwrap();
    assert!(resumed.get("error").is_none(), "{resumed}");
    let actions = request(&p, json!({"op":"mail_actions"})).await;
    let status = |id: &str| {
        actions["actions"]
            .as_array()
            .unwrap()
            .iter()
            .find(|a| a["id"] == id)
            .unwrap()["status"]
            .clone()
    };
    assert_eq!(status("offline-move"), "succeeded");
    assert_eq!(status("offline-flags"), "waiting");
}

#[tokio::test]
async fn typed_flag_refusal_is_rejected_once_without_cache_write() {
    let (_dir, p) = profile().await;
    seed(&p, 1).await;
    p.database
        .write(|db| {
            db.execute(
                "UPDATE accounts SET settings=json_set(settings,'$.protocol','Imap')",
                [],
            )?;
            Ok(())
        })
        .await
        .unwrap();
    let provider = refusing_flags_provider();
    *p.operations.provider.lock().unwrap() = Some(provider.clone());
    let action = json!({"op":"mutate","action_id":"refused-flags","id":"fixture:INBOX:0","starred":false,"password":"secret"});
    let rejected: Value =
        serde_json::from_str(&p.request(action.clone().to_string()).await.unwrap()).unwrap();
    assert!(
        rejected["error"]
            .as_str()
            .unwrap()
            .contains("provider refused flags")
    );
    assert!(
        p.database
            .read(|db| Ok(operations::stored_mail(db, "fixture:INBOX:0")?.starred))
            .await
            .unwrap()
    );
    let again: Value = serde_json::from_str(&p.request(action.to_string()).await.unwrap()).unwrap();
    assert_eq!(again["data"]["status"], "rejected");
}

#[tokio::test]
async fn a_later_action_is_saved_while_an_earlier_move_needs_checking() {
    let (_dir, p) = profile().await;
    seed(&p, 1).await;
    p.database
        .write(|db| {
            db.execute(
                "UPDATE accounts SET settings=json_set(settings,'$.protocol','Imap')",
                [],
            )?;
            db.execute(
                "INSERT INTO pending_moves(id,destination) VALUES('fixture:INBOX:0','Archive')",
                [],
            )?;
            Ok(())
        })
        .await
        .unwrap();
    let action = json!({"op":"mutate","action_id":"later-flag","id":"fixture:INBOX:0","starred":false,"password":"secret"});
    let result = request(&p, action).await;
    assert_eq!(result["status"], "waiting");
    assert_eq!(result["committed"], true);
    assert_eq!(
        request(&p, json!({"op":"mail_actions"})).await["actions"][0]["id"],
        "later-flag"
    );
    assert_eq!(
        request(&p, json!({"op":"detail","id":"fixture:INBOX:0"})).await["summary"]["starred"],
        false
    );
    request(&p, json!({"op":"cancel_mail_action","id":"later-flag"})).await;
    assert_eq!(
        request(&p, json!({"op":"detail","id":"fixture:INBOX:0"})).await["summary"]["starred"],
        true
    );
}

#[tokio::test]
async fn uncertain_flag_inspection_reads_provider_without_replaying_write() {
    let (_dir, p) = profile().await;
    seed(&p, 1).await;
    p.database
        .write(|db| {
            db.execute(
                "UPDATE accounts SET settings=json_set(settings,'$.protocol','Imap')",
                [],
            )?;
            Ok(())
        })
        .await
        .unwrap();
    let action =
        json!({"op":"mutate","action_id":"flag-review","id":"fixture:INBOX:0","unread":false});
    assert_eq!(request(&p, action).await["status"], "waiting");
    p.database
        .write(|db| {
            db.execute(
                "UPDATE individual_mail_actions SET status='uncertain',error='Inspect flags.' WHERE id='flag-review'",
                [],
            )?;
            Ok(())
        })
        .await
        .unwrap();
    let provider = Arc::new(FlagInspector {
        inspections: AtomicUsize::new(0),
        writes: AtomicUsize::new(0),
        started: tokio::sync::Notify::new(),
        gate: Mutex::new(None),
    });
    *p.operations.provider.lock().unwrap() = Some(provider.clone());
    let inspected = request(
        &p,
        json!({"op":"inspect_mail_action","id":"flag-review","password":"secret"}),
    )
    .await;
    assert_eq!(inspected["status"], "succeeded");
    assert_eq!(provider.inspections.load(Ordering::SeqCst), 1);
    assert_eq!(provider.writes.load(Ordering::SeqCst), 0);
    let inbox = request(&p, page(0)).await;
    assert_eq!(inbox["mail"][0]["unread"], false);
}

#[tokio::test]
async fn mismatched_move_receipt_cannot_prove_inspection_continuity() {
    let (_dir, p) = profile().await;
    seed(&p, 1).await;
    p.database
        .write(|db| {
            db.execute(
                "UPDATE accounts SET settings=json_set(settings,'$.protocol','Imap')",
                [],
            )?;
            Ok(())
        })
        .await
        .unwrap();
    assert_eq!(request(&p,json!({"op":"mutate","action_id":"move-review","id":"fixture:INBOX:0","folder":"Archive"})).await["status"],"waiting");
    p.database
        .write(|db| {
            let source = operations::stored_mail(db, "fixture:INBOX:0")?;
            let raw: Vec<u8> =
                db.query_row("SELECT raw FROM mail WHERE id=?1", [&source.id], |r| {
                    r.get(0)
                })?;
            let receipt = shep_mail_core::mail_actions::MoveReceipt::server(
                &source,
                "fixture",
                "Trash",
                Some("wrong".into()),
                shep_mail_core::mail_actions::Fingerprint::of(&raw),
            );
            db.execute(
                "UPDATE mail SET folder='Archive',remote_id='replacement' WHERE id=?1",
                [&source.id],
            )?;
            db.execute(
                "INSERT INTO move_receipts(id,receipt) VALUES(?1,?2)",
                params![source.id, serde_json::to_string(&receipt)?],
            )?;
            db.execute(
                "UPDATE individual_mail_actions SET status='uncertain' WHERE id='move-review'",
                [],
            )?;
            Ok(())
        })
        .await
        .unwrap();
    assert_eq!(
        request(
            &p,
            json!({"op":"inspect_mail_action","id":"move-review","password":"secret"})
        )
        .await["status"],
        "cancelled"
    );
}

#[tokio::test]
async fn delayed_flag_inspection_cannot_overwrite_newer_intent_or_replacement() {
    let (_dir, p) = profile().await;
    seed(&p, 1).await;
    p.database
        .write(|db| {
            db.execute(
                "UPDATE accounts SET settings=json_set(settings,'$.protocol','Imap')",
                [],
            )?;
            Ok(())
        })
        .await
        .unwrap();
    assert_eq!(
        request(
            &p,
            json!({"op":"mutate","action_id":"flag-review","id":"fixture:INBOX:0","unread":false})
        )
        .await["status"],
        "waiting"
    );
    p.database.write(|db| {
        db.execute("UPDATE individual_mail_actions SET status='uncertain',error='Inspect flags.' WHERE id='flag-review'",[])?;
        Ok(())
    }).await.unwrap();
    let release = Arc::new(tokio::sync::Notify::new());
    let provider = Arc::new(FlagInspector {
        inspections: AtomicUsize::new(0),
        writes: AtomicUsize::new(0),
        started: tokio::sync::Notify::new(),
        gate: Mutex::new(Some(release.clone())),
    });
    *p.operations.provider.lock().unwrap() = Some(provider.clone());
    let inspect = p.request(
        json!({"op":"inspect_mail_action","id":"flag-review","password":"secret"}).to_string(),
    );
    let supersede = async {
        provider.started.notified().await;
        p.database.write(|db| {
            db.execute("UPDATE mail SET remote_id='replacement' WHERE id='fixture:INBOX:0'",[])?;
            db.execute("UPDATE group_clock SET revision=revision+1 WHERE id=1",[])?;
            let revision:i64=db.query_row("SELECT revision FROM group_clock WHERE id=1",[],|r|r.get(0))?;
            db.execute("INSERT INTO mail_intents(mail,field,revision) VALUES('fixture:INBOX:0','unread',?1) ON CONFLICT(mail,field) DO UPDATE SET revision=excluded.revision",[revision])?;
            Ok(())
        }).await.unwrap();
        release.notify_one();
    };
    let (reply, ()) = tokio::join!(inspect, supersede);
    let reply: Value = serde_json::from_str(&reply.unwrap()).unwrap();
    assert_eq!(reply["data"]["status"], "cancelled");
    assert_eq!(provider.writes.load(Ordering::SeqCst), 0);
    assert_eq!(request(&p, page(0)).await["mail"][0]["unread"], true);
}

#[tokio::test]
async fn queued_undo_yields_to_a_newer_same_value_decision() {
    let (_dir, p) = profile().await;
    seed(&p, 1).await;
    p.database
        .write(|db| {
            db.execute(
                "UPDATE accounts SET settings=json_set(settings,'$.protocol','Imap')",
                [],
            )?;
            db.execute(
                "INSERT INTO individual_mail_actions(id,mail,account,fields,physical,intent_revision,status,created) VALUES('original','fixture:INBOX:0','fixture','{\"folder\":null,\"unread\":false,\"starred\":null}','{\"account\":\"fixture\",\"folder\":\"INBOX\",\"remote_id\":\"0\",\"unread\":true,\"starred\":true}',1,'succeeded',1)",
                [],
            )?;
            db.execute("INSERT INTO mail_intents(mail,field,revision) VALUES('fixture:INBOX:0','unread',1)",[])?;
            Ok(())
        })
        .await
        .unwrap();
    let undo = json!({"op":"undo_mail_action","id":"original"});
    assert_eq!(request(&p, undo.clone()).await["status"], "waiting");
    assert_eq!(
        request(
            &p,
            json!({"op":"mutate","action_id":"newer","id":"fixture:INBOX:0","unread":true})
        )
        .await["status"],
        "waiting"
    );
    assert_eq!(request(&p, undo).await["status"], "cancelled");
}

#[tokio::test]
async fn undo_refuses_a_newer_same_value_decision_before_admission() {
    let (_dir, p) = profile().await;
    seed(&p, 1).await;
    let original =
        json!({"op":"mutate","action_id":"original","id":"fixture:INBOX:0","unread":false});
    assert_eq!(request(&p, original).await["status"], "succeeded");
    assert_eq!(
        request(
            &p,
            json!({"op":"mutate","action_id":"newer","id":"fixture:INBOX:0","unread":false})
        )
        .await["status"],
        "succeeded"
    );
    let reply: Value = serde_json::from_str(
        &p.request(json!({"op":"undo_mail_action","id":"original"}).to_string())
            .await
            .unwrap(),
    )
    .unwrap();
    assert!(reply["error"].as_str().unwrap().contains("newer decision"));
    assert!(
        request(&p, json!({"op":"mail_actions"})).await["actions"]
            .as_array()
            .unwrap()
            .iter()
            .all(|action| action["id"] != "original:undo")
    );
}

#[tokio::test]
async fn undo_refuses_source_replacement_before_admission() {
    let (_dir, p) = profile().await;
    seed(&p, 1).await;
    assert_eq!(
        request(
            &p,
            json!({"op":"mutate","action_id":"original","id":"fixture:INBOX:0","unread":false})
        )
        .await["status"],
        "succeeded"
    );
    p.database
        .write(|db| {
            db.execute(
                "UPDATE mail SET remote_id='replacement' WHERE id='fixture:INBOX:0'",
                [],
            )?;
            Ok(())
        })
        .await
        .unwrap();
    let reply: Value = serde_json::from_str(
        &p.request(json!({"op":"undo_mail_action","id":"original"}).to_string())
            .await
            .unwrap(),
    )
    .unwrap();
    assert!(
        reply["error"]
            .as_str()
            .unwrap()
            .contains("changed identity")
    );
}

#[tokio::test]
async fn changed_physical_identity_rejects_waiting_action_once() {
    let (_dir, p) = profile().await;
    seed(&p, 1).await;
    p.database
        .write(|db| {
            db.execute(
                "UPDATE accounts SET settings=json_set(settings,'$.protocol','Imap')",
                [],
            )?;
            Ok(())
        })
        .await
        .unwrap();
    let action = json!({"op":"mutate","action_id":"changed","id":"fixture:INBOX:0","unread":false});
    assert_eq!(request(&p, action.clone()).await["status"], "waiting");
    p.database
        .write(|db| {
            db.execute(
                "UPDATE mail SET remote_id='replacement' WHERE id='fixture:INBOX:0'",
                [],
            )?;
            Ok(())
        })
        .await
        .unwrap();
    let rejected = request(&p, action.clone()).await;
    assert_eq!(rejected["status"], "rejected");
    assert_eq!(rejected["committed"], false);
    assert_eq!(request(&p, action).await["status"], "rejected");
    assert_eq!(
        p.database
            .read(
                |db| Ok(db.query_row("SELECT COUNT(*) FROM mail_intents", [], |r| r
                    .get::<_, i64>(0))?),
            )
            .await
            .unwrap(),
        0
    );
}

#[tokio::test]
async fn pop_resync_preserves_local_move_and_flags() {
    let (_dir, p) = profile().await;
    seed(&p, 1).await;
    let original = request(&p, page(0)).await;
    let id = original["mail"][0]["id"].as_str().unwrap();
    request(
        &p,
        json!({"op":"mutate","id":id,"folder":"Archive","unread":false,"starred":true}),
    )
    .await;
    p.database
        .write(|db| {
            let raw =
                b"From: Alex <alex@example.test>\r\nSubject: Updated\r\n\r\nUpdated body".to_vec();
            operations::insert_mail(
                db,
                parse_mail("fixture", "0", "INBOX", raw, true, false)?,
                true,
            )
        })
        .await
        .unwrap();
    let archive = request(&p, json!({"op":"page","folder":"Archive"})).await;
    assert_eq!(archive["mail"][0]["subject"], "Updated");
    assert_eq!(archive["mail"][0]["starred"], true);
    assert_eq!(archive["mail"][0]["unread"], false);
}

#[tokio::test]
async fn draft_revisions_discard_and_files_are_atomic_and_survive_restart() {
    let (dir, p) = profile().await;
    request(&p, json!({"op":"save_draft","draft":draft(4,"newer")})).await;
    request(&p, json!({"op":"save_draft","draft":draft(4,"newer")})).await;
    let conflict: Value = serde_json::from_str(
        &p.request(json!({"op":"save_draft","draft":draft(4,"different editor")}).to_string())
            .await
            .unwrap(),
    )
    .unwrap();
    assert!(conflict["error"].as_str().unwrap().contains("newer editor"));
    request(&p, json!({"op":"save_draft","draft":draft(2,"old")})).await;
    assert_eq!(
        request(&p, json!({"op":"drafts"})).await[0]["body"],
        "newer"
    );
    p.database
        .write(|db| {
            db.execute(
                "INSERT INTO draft_files VALUES('file','draft-one','note.txt','text/plain',?1)",
                params![b"attachment".to_vec()],
            )?;
            Ok(())
        })
        .await
        .unwrap();
    request(&p, json!({"op":"save_draft","draft":draft(4,"newer")})).await;
    request(
        &p,
        json!({"op":"discard_draft","id":"draft-one","revision":5}),
    )
    .await;
    let reopened = MobileProfile::open(dir.path().join("mail.sqlite3").to_str().unwrap().into())
        .await
        .unwrap();
    let rejected: Value = serde_json::from_str(
        &reopened
            .request(json!({"op":"save_draft","draft":draft(9,"late save")}).to_string())
            .await
            .unwrap(),
    )
    .unwrap();
    assert!(rejected["error"].as_str().unwrap().contains("discarded"));
    assert_eq!(request(&reopened, json!({"op":"drafts"})).await, json!([]));
    assert_eq!(
        reopened
            .database
            .read(
                |db| Ok(db.query_row("SELECT COUNT(*) FROM draft_files", [], |r| r
                    .get::<_, i64>(0))?)
            )
            .await
            .unwrap(),
        0
    );
}

#[tokio::test]
async fn existing_submission_never_calls_smtp_or_allows_draft_revival() {
    let (dir, p) = profile().await;
    request(&p, json!({"op":"save_draft","draft":draft(1,"immutable")})).await;
    p.database.write(|db|{db.execute("INSERT INTO outgoing VALUES('submission','draft-one','submitting','fixture','<stable@example.test>',?1,?2)",params![b"immutable MIME".to_vec(),draft(1,"immutable").to_string()])?;Ok(())}).await.unwrap();
    let reopened = MobileProfile::open(dir.path().join("mail.sqlite3").to_str().unwrap().into())
        .await
        .unwrap();
    // No account exists, so accidentally entering the SMTP path would fail.
    let status = request(
        &reopened,
        json!({"op":"admit_send","attempt":"00000000-0000-4000-8000-000000000020","id":"draft-one","revision":1}),
    )
    .await;
    assert_eq!(status["state"], "submitting");
    assert_eq!(status["message_id"], "<stable@example.test>");
    let source = dir.path().join("late.txt");
    std::fs::write(&source, b"Never associate this with an outgoing message").unwrap();
    for payload in [
        json!({"op":"add_draft_files","id":"draft-one","paths":[{"path":source,"name":"late.txt"}]}),
        json!({"op":"remove_draft_file","id":"draft-one","file":"absent"}),
    ] {
        let response: Value =
            serde_json::from_str(&reopened.request(payload.to_string()).await.unwrap()).unwrap();
        assert!(response["error"].as_str().unwrap().contains("submitted"));
    }
    assert_eq!(
        request(&reopened, json!({"op":"draft_files","id":"draft-one"})).await["attachments"],
        json!([])
    );

    let reply: Value = serde_json::from_str(
        &reopened
            .request(json!({"op":"save_draft","draft":draft(5,"changed")}).to_string())
            .await
            .unwrap(),
    )
    .unwrap();
    assert!(reply["error"].is_string());
    let reply: Value = serde_json::from_str(
        &reopened
            .request(json!({"op":"discard_draft","id":"draft-one","revision":5}).to_string())
            .await
            .unwrap(),
    )
    .unwrap();
    assert!(reply["error"].is_string());
}

#[tokio::test]
async fn account_identity_changes_are_rejected_without_erasing_cache() {
    let (_dir, p) = profile().await;
    seed(&p, 1).await;
    let mut changed = account();
    changed.host = "other.example.test".into();
    assert!(
        operations::run(
            &p,
            Request::SaveAccount {
                account: changed,
                preserve_sent: false
            }
        )
        .await
        .is_err()
    );
    assert_eq!(request(&p, page(0)).await["total"], 1);
    assert_eq!(
        request(&p, json!({"op":"accounts"})).await["accounts"][0]["host"],
        "mail.example.test"
    );
}

#[tokio::test]
async fn independent_cached_reads_continue_while_writer_is_held_and_cancellation_preserves_fifo() {
    let (_dir, p) = profile().await;
    let db = p.database.clone();
    db.write(|db| {
        db.execute(
            "INSERT INTO drafts VALUES('ordered',0,json_object('body','initial'))",
            [],
        )?;
        Ok(())
    })
    .await
    .unwrap();
    let (started_tx, started_rx) = tokio::sync::oneshot::channel();
    let (release_tx, release_rx) = std::sync::mpsc::channel();
    let held = db.clone();
    let first = tokio::spawn(async move {
        held.write(move |db| {
            let _ = started_tx.send(());
            release_rx.recv().unwrap();
            db.execute(
                "UPDATE drafts SET content=json_object('body','first') WHERE id='ordered'",
                [],
            )?;
            Ok(())
        })
        .await
    });
    started_rx.await.unwrap();
    first.abort();
    let second_db = db.clone();
    let second = tokio::spawn(async move {
        second_db
            .write(|db| {
                db.execute(
                    "UPDATE drafts SET content=json_object('body','last') WHERE id='ordered'",
                    [],
                )?;
                Ok(())
            })
            .await
    });
    // This is a correctness barrier, not a latency measurement or a sleep.
    assert_eq!(
        db.read(|db| Ok(db.query_row(
            "SELECT json_extract(content,'$.body') FROM drafts WHERE id='ordered'",
            [],
            |r| r.get::<_, String>(0)
        )?))
        .await
        .unwrap(),
        "initial"
    );
    assert!(!second.is_finished());
    release_tx.send(()).unwrap();
    second.await.unwrap().unwrap();
    assert_eq!(
        db.read(|db| Ok(db.query_row(
            "SELECT json_extract(content,'$.body') FROM drafts WHERE id='ordered'",
            [],
            |r| r.get::<_, String>(0)
        )?))
        .await
        .unwrap(),
        "last"
    );
}

#[tokio::test]
async fn invalid_paths_and_future_schema_are_refused() {
    assert!(
        MobileProfile::open("relative-mail.sqlite3".into())
            .await
            .is_err()
    );
    let (dir, p) = profile().await;
    p.database
        .write(|db| {
            db.execute_batch("PRAGMA user_version=99")?;
            Ok(())
        })
        .await
        .unwrap();
    assert!(
        MobileProfile::open(dir.path().join("mail.sqlite3").to_str().unwrap().into())
            .await
            .is_err()
    );
}

#[tokio::test]
async fn cancelled_bridge_waiter_still_finishes_its_owned_cache_write() {
    let (_dir, p) = profile().await;
    let p = Arc::new(p);
    let (entered, entered_rx) = tokio::sync::oneshot::channel();
    let (release, release_rx) = std::sync::mpsc::channel();
    let database = p.database.clone();
    let blocker = tokio::spawn(async move {
        database
            .write(move |_| {
                let _ = entered.send(());
                release_rx.recv().unwrap();
                Ok(())
            })
            .await
    });
    entered_rx.await.unwrap();
    let copy = p.clone();
    let waiter = tokio::spawn(async move {
        copy.request(json!({"op":"save_draft","draft":draft(7,"saved")}).to_string())
            .await
    });
    tokio::time::timeout(std::time::Duration::from_secs(5), async {
        while p.database.pending_writes() < 2 {
            tokio::task::yield_now().await;
        }
    })
    .await
    .unwrap();
    waiter.abort();
    let _ = waiter.await;
    release.send(()).unwrap();
    blocker.await.unwrap().unwrap();
    tokio::time::timeout(std::time::Duration::from_secs(5), async {
        loop {
            if request(&p, json!({"op":"drafts"})).await[0]["revision"] == 7 {
                break;
            }
            tokio::task::yield_now().await;
        }
    })
    .await
    .unwrap();
}

#[tokio::test]
async fn acknowledged_move_survives_sync_reopen_and_preserves_one_local_identity() {
    use shep_mail_core::mail_actions::{Fingerprint, MoveReceipt};
    let (dir, p) = profile().await;
    let mut config = account();
    config.protocol = Protocol::Imap;
    config.port = 993;
    request(&p, json!({"op":"save_account","account":config})).await;
    let raw =
        b"Message-ID: <move@example.test>\r\nSubject: Durable move\r\n\r\nExact original".to_vec();
    let original = parse_mail("fixture", "42.7", "INBOX", raw.clone(), true, false).unwrap();
    let source = original.summary.clone();
    let receipt = MoveReceipt::server(
        &source,
        "fixture",
        "Archive",
        Some("91.8".into()),
        Fingerprint::of(&raw),
    );
    let source_id = source.id.clone();
    p.database
        .write(move |db| {
            let tx = db.transaction()?;
            operations::insert_mail(&tx, original, false)?;
            tx.execute(
                "INSERT INTO pending_moves(id,destination) VALUES(?1,'Archive')",
                [&source_id],
            )?;
            operations::save_move(&tx, &source_id, &receipt)?;
            tx.commit()?;
            Ok(())
        })
        .await
        .unwrap();
    let archive = request(&p, json!({"op":"page","folder":"Archive"})).await;
    assert_eq!(archive["total"], 1);
    assert_eq!(archive["mail"][0]["id"], source.id);
    assert_eq!(archive["mail"][0]["remote_id"], "91.8");
    let destination = parse_mail("fixture", "91.8", "Archive", raw.clone(), false, true).unwrap();
    let returned = destination.summary.clone();
    p.database
        .write(move |db| operations::insert_mail(db, destination, false))
        .await
        .unwrap();
    let reopened = MobileProfile::open(dir.path().join("mail.sqlite3").to_str().unwrap().into())
        .await
        .unwrap();
    let archive = request(&reopened, json!({"op":"page","folder":"Archive"})).await;
    assert_eq!(archive["total"], 1);
    assert_eq!(archive["mail"][0]["id"], source.id);
    assert_eq!(archive["mail"][0]["starred"], true);
    let identity = source.id.clone();
    reopened
        .database
        .write(move |db| operations::resolve_cached_move(db, &identity, &returned))
        .await
        .unwrap();
    let mut current = source.clone();
    current.folder = "Archive".into();
    current.remote_id = "91.8".into();
    let undo = MoveReceipt::server(
        &current,
        "fixture",
        "INBOX",
        Some("42.18".into()),
        Fingerprint::of(&raw),
    );
    let identity = source.id.clone();
    reopened
        .database
        .write(move |db| {
            let tx = db.transaction()?;
            operations::save_move(&tx, &identity, &undo)?;
            tx.commit()?;
            Ok(())
        })
        .await
        .unwrap();
    let inbox = request(&reopened, page(0)).await;
    assert_eq!(inbox["total"], 1);
    assert_eq!(inbox["mail"][0]["id"], source.id);
    assert_eq!(inbox["mail"][0]["remote_id"], "42.18");
    let detail = request(&reopened, json!({"op":"detail","id":source.id})).await;
    assert!(detail["body"].as_str().unwrap().contains("Exact original"));
    reopened
        .database
        .read(|db| {
            assert_eq!(
                db.query_row("SELECT COUNT(*) FROM pending_moves", [], |r| r
                    .get::<_, i64>(0))?,
                0
            );
            assert_eq!(
                db.query_row(
                    "SELECT COUNT(*) FROM mail_search WHERE mail_search MATCH 'Exact'",
                    [],
                    |r| r.get::<_, i64>(0)
                )?,
                1
            );
            Ok(())
        })
        .await
        .unwrap();
}

#[tokio::test]
async fn unacknowledged_and_legacy_moves_cannot_reuse_a_uid_after_restart() {
    let (dir, p) = profile().await;
    seed(&p, 1).await;
    p.database
        .write(|db| {
            db.execute(
                "INSERT INTO pending_moves VALUES('fixture:INBOX:0','Archive')",
                [],
            )?;
            Ok(())
        })
        .await
        .unwrap();
    let reopened = MobileProfile::open(dir.path().join("mail.sqlite3").to_str().unwrap().into())
        .await
        .unwrap();
    let response: Value = serde_json::from_str(
        &reopened
            .request(json!({"op":"mutate","id":"fixture:INBOX:0","folder":"INBOX"}).to_string())
            .await
            .unwrap(),
    )
    .unwrap();
    assert_eq!(response["data"]["status"], "waiting");
    assert!(
        response["data"]["warning"]
            .as_str()
            .unwrap()
            .contains("earlier move needs checking")
    );
    let cached = p
        .database
        .read(|db| operations::stored_mail(db, "fixture:INBOX:0"))
        .await
        .unwrap();
    assert_eq!(cached.folder, "INBOX");
    assert_eq!(cached.remote_id, "0");
    p.database
        .write(|db| {
            db.execute("DELETE FROM pending_moves", [])?;
            db.execute("UPDATE mail SET moved=1,folder='Archive'", [])?;
            Ok(())
        })
        .await
        .unwrap();
    let response: Value = serde_json::from_str(
        &reopened
            .request(json!({"op":"mutate","id":"fixture:INBOX:0","folder":"INBOX"}).to_string())
            .await
            .unwrap(),
    )
    .unwrap();
    assert!(response["error"].as_str().unwrap().contains("older move"));
}

#[tokio::test]
async fn move_recovery_deduplicates_only_matching_bytes_atomically() {
    use shep_mail_core::mail_actions::{Fingerprint, MoveReceipt};
    for conflicting in [false, true] {
        let (_dir, p) = profile().await;
        seed(&p, 1).await;
        p.database
            .write(move |db| {
                let raw: Vec<u8> = db.query_row("SELECT raw FROM mail", [], |r| r.get(0))?;
                let source = parse_mail("fixture", "0", "INBOX", raw.clone(), true, false)?;
                let receipt = MoveReceipt::server(
                    &source.summary,
                    "fixture",
                    "Archive",
                    None,
                    Fingerprint::of(&raw),
                );
                let tx = db.transaction()?;
                operations::save_move(&tx, &source.summary.id, &receipt)?;
                tx.commit()?;
                let copy = parse_mail(
                    "fixture",
                    "91.8",
                    "Archive",
                    if conflicting {
                        b"Subject: Another\r\n\r\nDifferent".to_vec()
                    } else {
                        raw
                    },
                    false,
                    true,
                )?;
                let target = copy.summary.clone();
                operations::insert_mail(db, copy, false)?;
                let result = operations::resolve_cached_move(db, &source.summary.id, &target);
                assert_eq!(result.is_err(), conflicting);
                assert_eq!(
                    db.query_row("SELECT COUNT(*) FROM mail", [], |r| r.get::<_, i64>(0))?,
                    if conflicting { 2 } else { 1 }
                );
                assert_eq!(
                    db.query_row("SELECT COUNT(*) FROM move_receipts", [], |r| r
                        .get::<_, i64>(0))?,
                    if conflicting { 1 } else { 0 }
                );
                Ok(())
            })
            .await
            .unwrap();
    }
}

#[tokio::test]
async fn complete_reconciliation_releases_only_current_source_intents_without_moving_mail() {
    let (_dir, p) = profile().await;
    seed(&p, 2).await;
    p.database
        .write(|db| {
            let tx = db.transaction()?;
            tx.execute(
                "INSERT INTO pending_moves SELECT id,'Archive' FROM mail",
                [],
            )?;
            operations::reconcile_folder(
                &tx,
                "fixture",
                "INBOX",
                &["fixture:INBOX:0".to_owned()].into(),
            )?;
            assert_eq!(
                tx.query_row("SELECT COUNT(*) FROM pending_moves", [], |r| r
                    .get::<_, i64>(0))?,
                0
            );
            assert_eq!(
                tx.query_row("SELECT id FROM mail", [], |r| r.get::<_, String>(0))?,
                "fixture:INBOX:0"
            );
            assert_eq!(
                tx.query_row("SELECT folder FROM mail", [], |r| r.get::<_, String>(0))?,
                "INBOX"
            );
            tx.commit()?;
            Ok(())
        })
        .await
        .unwrap();
}

#[tokio::test]
async fn attachments_survive_source_deletion_text_autosave_reopen_and_exact_mime_build() {
    let (dir, p) = profile().await;
    seed(&p, 0).await;
    let mut message = draft(1, "Draft with files");
    message["in_reply_to"] = "<original@example.test>".into();
    message["references"] = json!(["<root@example.test>", "<original@example.test>"]);
    request(&p, json!({"op":"save_draft","draft":message})).await;
    let text = dir.path().join("one.txt");
    let binary = dir.path().join("two.bin");
    std::fs::write(&text, b"Keep this text").unwrap();
    std::fs::write(&binary, [0, 255, 1, 13, 10]).unwrap();
    let added=request(&p,json!({"op":"add_draft_files","id":"draft-one","paths":[{"path":text,"name":"one.txt"},{"path":binary,"name":"two.bin"}]})).await;
    assert_eq!(added["file_revision"], 1);
    assert_eq!(added["attachments"].as_array().unwrap().len(), 2);
    std::fs::remove_file(text).unwrap();
    std::fs::remove_file(binary).unwrap();
    message["revision"] = 2.into();
    message["body"] = "Updated text".into();
    message["attachments"] = json!([]);
    request(&p, json!({"op":"save_draft","draft":message})).await;
    let reopened = MobileProfile::open(dir.path().join("mail.sqlite3").to_str().unwrap().into())
        .await
        .unwrap();
    let saved = request(&reopened, json!({"op":"drafts"})).await;
    assert_eq!(saved[0]["attachments"].as_array().unwrap().len(), 2);
    assert_eq!(saved[0]["references"].as_array().unwrap().len(), 2);
    let removed = request(
        &reopened,
        json!({"op":"remove_draft_file","id":"draft-one","file":added["attachments"][0]["id"]}),
    )
    .await;
    assert_eq!(removed["file_revision"], 2);
    assert_eq!(removed["attachments"][0]["name"], "two.bin");
    // A later text save carrying the old list cannot resurrect the removed blob.
    message["revision"] = 3.into();
    message["attachments"] = added["attachments"].clone();
    request(&reopened, json!({"op":"save_draft","draft":message})).await;
    let mismatch:Value=serde_json::from_str(&reopened.request(json!({"op":"admit_send","attempt":"00000000-0000-4000-8000-000000000021","id":"draft-one","revision":3,"file_revision":1}).to_string()).await.unwrap()).unwrap();
    assert!(
        mismatch["error"]
            .as_str()
            .unwrap()
            .contains("attachments changed")
    );
    reopened
        .database
        .read(|db| {
            let mut draft = crate::drafts::editable(db, "draft-one")?;
            let parts = crate::drafts::files(db, &mut draft)?;
            let wire = shep_mail_core::compose::build_with_message_id(
                &account(),
                &draft,
                parts,
                "<send@example.test>",
            )?
            .formatted();
            let parsed = mailparse::parse_mail(&wire)?;
            use mailparse::MailHeaderMap;
            assert_eq!(
                parsed.headers.get_first_value("In-Reply-To").as_deref(),
                Some("<original@example.test>")
            );
            let (body, files) = content(&parsed)?;
            assert!(body.contains("Updated text"));
            assert_eq!(files.len(), 1);
            assert_eq!(files[0].bytes, [0, 255, 1, 13, 10]);
            assert_eq!(files[0].name, "two.bin");
            assert_eq!(
                db.query_row("SELECT COUNT(*) FROM outgoing", [], |r| r.get::<_, i64>(0))?,
                0
            );
            Ok(())
        })
        .await
        .unwrap();
}

#[tokio::test]
async fn attachment_limits_fail_atomically_and_discarded_drafts_reject_imports() {
    let (dir, p) = profile().await;
    request(&p, json!({"op":"save_draft","draft":draft(1,"Files")})).await;
    let small = dir.path().join("small");
    std::fs::write(&small, b"Small").unwrap();
    let large = dir.path().join("large");
    std::fs::File::create(&large)
        .unwrap()
        .set_len((shep_mail_core::compose::MAX_ATTACHMENT_BYTES + 1) as u64)
        .unwrap();
    let rejected:Value=serde_json::from_str(&p.request(json!({"op":"add_draft_files","id":"draft-one","paths":[{"path":small,"name":"small"},{"path":large,"name":"large"}]}).to_string()).await.unwrap()).unwrap();
    assert!(rejected["error"].is_string());
    assert_eq!(
        request(&p, json!({"op":"draft_files","id":"draft-one"})).await["attachments"],
        json!([])
    );
    request(
        &p,
        json!({"op":"discard_draft","id":"draft-one","revision":2}),
    )
    .await;
    let rejected:Value=serde_json::from_str(&p.request(json!({"op":"add_draft_files","id":"draft-one","paths":[{"path":small,"name":"small"}]}).to_string()).await.unwrap()).unwrap();
    assert!(rejected["error"].as_str().unwrap().contains("discarded"));
    p.database
        .read(|db| {
            assert_eq!(
                db.query_row("SELECT COUNT(*) FROM draft_files", [], |r| r
                    .get::<_, i64>(0))?,
                0
            );
            Ok(())
        })
        .await
        .unwrap();
}

#[tokio::test]
async fn cached_reply_all_uses_reply_to_and_excludes_every_configured_sender() {
    let (_dir, p) = profile().await;
    seed(&p, 0).await;
    let mut second = account();
    second.id = "other".into();
    second.email = "other@example.test".into();
    request(&p, json!({"op":"save_account","account":second})).await;
    let id=p.database.write(|db|{
        let raw=b"From: Sender <sender@example.test>\r\nReply-To: Support <support@example.test>\r\nTo: Alex <alex@example.test>, Other <other@example.test>, Peer <peer@example.test>\r\nCc: Peer <peer@example.test>, Copy <copy@example.test>\r\nMessage-ID: <original@example.test>\r\nReferences: <root@example.test>\r\nSubject: Re: Cached reply\r\nDate: Sun, 6 Sep 2026 10:00:00 +0000\r\n\r\nHello\r\nSecond line\r\n".to_vec();
        let mail=parse_mail("fixture","42.7","INBOX",raw,true,false)?;let id=mail.summary.id.clone();operations::insert_mail(db,mail,false)?;Ok(id)
    }).await.unwrap();
    let reply = request(&p, json!({"op":"reply","id":id,"all":true})).await;
    assert_eq!(
        reply["to"],
        "Support <support@example.test>, Peer <peer@example.test>"
    );
    assert_eq!(reply["cc"], "Copy <copy@example.test>");
    assert_eq!(reply["bcc"], "");
    assert_eq!(reply["subject"], "Re: Cached reply");
    assert_eq!(reply["in_reply_to"], "<original@example.test>");
    assert_eq!(
        reply["references"],
        json!(["<root@example.test>", "<original@example.test>"])
    );
    assert!(
        reply["reply_context"]["quote"]
            .as_str()
            .unwrap()
            .contains("> Hello\n> Second line")
    );
    assert_eq!(reply["body"], "");
    assert_eq!(reply["reply_context"]["include_quote"], true);
    request(&p, json!({"op":"save_draft","draft":reply})).await;
    assert_eq!(
        request(&p, json!({"op":"drafts"})).await[0]["in_reply_to"],
        "<original@example.test>"
    );
}

#[tokio::test]
async fn reply_context_choice_survives_files_legacy_autosave_and_profile_reopen()
-> anyhow::Result<()> {
    let (dir, p) = profile().await;
    seed(&p, 1).await;
    let id = request(&p, page(0)).await["mail"][0]["id"]
        .as_str()
        .context("Mail id")?
        .to_owned();
    let mut reply = request(&p, json!({"op":"reply","id":id,"all":false})).await;
    reply["revision"] = json!(1);
    reply["body"] = json!("Typed answer");
    reply["reply_context"]["include_quote"] = json!(false);
    let expected = reply["reply_context"].clone();
    request(&p, json!({"op":"save_draft","draft":reply})).await;
    let file = dir.path().join("reply-file.txt");
    std::fs::write(&file, b"Reply file")?;
    request(&p, json!({"op":"add_draft_files","id":reply["id"],"paths":[{"path":file,"name":"reply-file.txt"}]})).await;
    let mut legacy = reply.clone();
    legacy
        .as_object_mut()
        .context("Draft")?
        .remove("reply_context");
    legacy["revision"] = json!(2);
    legacy["body"] = json!("Newer typed answer");
    request(&p, json!({"op":"save_draft","draft":legacy})).await;
    let saved = request(&p, json!({"op":"drafts"})).await[0].clone();
    assert_eq!(saved["reply_context"], expected);
    assert_eq!(saved["body"], "Newer typed answer");
    assert_eq!(saved["attachments"].as_array().context("Files")?.len(), 1);
    let mut corrupt = saved.clone();
    corrupt["revision"] = json!(3);
    corrupt["reply_context"]["quote"] = json!("Replacement original");
    let rejected: Value = serde_json::from_str(
        &p.request(json!({"op":"save_draft","draft":corrupt}).to_string())
            .await?,
    )?;
    assert!(
        rejected["error"]
            .as_str()
            .is_some_and(|error| error.contains("original reply changed"))
    );
    drop(p);
    let reopened = MobileProfile::open(
        dir.path()
            .join("mail.sqlite3")
            .to_string_lossy()
            .into_owned(),
    )
    .await?;
    let restored = request(&reopened, json!({"op":"drafts"})).await[0].clone();
    assert_eq!(restored["reply_context"], expected);
    assert_eq!(restored["body"], "Newer typed answer");
    request(
        &reopened,
        json!({"op":"remove_draft_file","id":reply["id"],"file":restored["attachments"][0]["id"]}),
    )
    .await;
    assert_eq!(
        request(&reopened, json!({"op":"drafts"})).await[0]["reply_context"],
        expected
    );
    Ok(())
}

#[tokio::test]
async fn cached_attachment_bytes_reopen_alias_and_stale_identity_without_provider_capacity() {
    let (dir, p) = profile().await;
    seed(&p, 0).await;
    let fixtures: Value =
        serde_json::from_str(include_str!("../../../shared/attachment-fixtures.json")).unwrap();
    let raw = fixtures[0]["raw"].as_str().unwrap().as_bytes().to_vec();
    p.database.write(move|db| {
        operations::insert_mail(db,parse_mail("fixture","files","INBOX",raw,false,false)?,false)?;
        db.execute("INSERT INTO mail_aliases(alias,id) VALUES('previous-file-id','fixture:INBOX:files')",[])?;
        Ok(())
    }).await.unwrap();
    let _occupied = p.operations.hold_network_capacity().await;
    let detail = request(&p, json!({"op":"detail","id":"previous-file-id"})).await;
    for file in fixtures[0]["files"].as_array().unwrap() {
        let bytes = request(
            &p,
            json!({"op":"attachment","id":"previous-file-id","file":file["id"]}),
        )
        .await;
        assert_eq!(bytes["bytes"], file["bytes"]);
        assert_eq!(bytes["info"]["name"], file["name"]);
    }
    assert_eq!(detail["files"].as_array().unwrap().len(), 3);
    let reopened = MobileProfile::open(dir.path().join("mail.sqlite3").to_str().unwrap().into())
        .await
        .unwrap();
    let first = &fixtures[0]["files"][0];
    assert_eq!(
        request(
            &reopened,
            json!({"op":"attachment","id":"previous-file-id","file":first["id"]})
        )
        .await["bytes"],
        first["bytes"]
    );
    p.database.write(|db|{db.execute("UPDATE mail SET raw=CAST(replace(CAST(raw AS TEXT),'AP8BDQo=','AAECAwQ=') AS BLOB) WHERE remote_id='files'",[])?;Ok(())}).await.unwrap();
    let failed: Value = serde_json::from_str(
        &p.request(
            json!({"op":"attachment","id":"previous-file-id","file":first["id"]}).to_string(),
        )
        .await
        .unwrap(),
    )
    .unwrap();
    assert!(failed["error"].as_str().unwrap().contains("changed"));
}

#[tokio::test]
async fn corrupt_attachment_does_not_hide_cached_body_or_allow_an_empty_save() {
    let (_dir, p) = profile().await;
    seed(&p, 0).await;
    let fixtures: Value =
        serde_json::from_str(include_str!("../../../shared/attachment-fixtures.json")).unwrap();
    let raw = fixtures[0]["raw"]
        .as_str()
        .unwrap()
        .replace("AP8BDQo=", "%%%invalid%%%")
        .into_bytes();
    p.database
        .write(move |db| {
            operations::insert_mail(
                db,
                parse_mail("fixture", "corrupt", "INBOX", raw, false, false)?,
                false,
            )
        })
        .await
        .unwrap();
    let detail = request(&p, json!({"op":"detail","id":"fixture:INBOX:corrupt"})).await;
    assert!(
        detail["body"]
            .as_str()
            .unwrap()
            .contains("Cached incoming files.")
    );
    assert!(
        detail["file_error"]
            .as_str()
            .unwrap()
            .contains("cached message body")
    );
    assert!(detail["files"].as_array().unwrap().is_empty());
    let saved:Value=serde_json::from_str(&p.request(json!({"op":"attachment","id":"fixture:INBOX:corrupt","file":fixtures[0]["files"][0]["id"]}).to_string()).await.unwrap()).unwrap();
    assert!(saved["error"].is_string());
    assert!(saved.get("data").is_none());
}

#[tokio::test]
async fn selected_representations_reach_cached_native_detail_without_provider_slots() {
    let (_dir, p) = profile().await;
    seed(&p, 0).await;
    let cases: Vec<Value> =
        serde_json::from_str(include_str!("../../../shared/reader-fixtures.json")).unwrap();
    for (index, case) in cases.iter().enumerate() {
        let raw = case["raw"].as_str().unwrap().as_bytes().to_vec();
        p.database
            .write(move |db| {
                operations::insert_mail(
                    db,
                    parse_mail("fixture", &index.to_string(), "INBOX", raw, false, false)?,
                    false,
                )
            })
            .await
            .unwrap();
    }
    let _occupied = p.operations.hold_network_capacity().await;
    for (index, case) in cases.iter().enumerate() {
        let detail = request(
            &p,
            json!({"op":"detail","id":format!("fixture:INBOX:{index}")}),
        )
        .await;
        assert_eq!(detail["body"], case["body"]["text"], "{}", case["name"]);
        assert_eq!(
            detail["files"].as_array().unwrap().len(),
            case["files"].as_array().unwrap().len()
        );
    }
}

#[tokio::test]
async fn find_visible_text_works_with_all_provider_capacity_occupied() {
    let (_dir, p) = profile().await;
    let _occupied = p.operations.hold_network_capacity().await;
    let cases: Value =
        serde_json::from_str(include_str!("../../../shared/find-cases.json")).unwrap();
    for case in cases.as_array().unwrap() {
        let result=request(&p,json!({"op":"find_text","blocks":case["blocks"],"query":case["query"],"match_case":case["match_case"]})).await;
        assert_eq!(result, case["hits"]);
    }
}

#[tokio::test]
async fn calendar_receipt_repair_does_not_wait_for_provider_capacity() {
    let (_dir, p) = profile().await;
    let before = shep_calendar_core::Event {
        id: "remote".into(),
        source_id: "primary".into(),
        title: "Before".into(),
        start: chrono::DateTime::from_timestamp(1_800_000_000, 0).unwrap(),
        end: chrono::DateTime::from_timestamp(1_800_003_600, 0).unwrap(),
        location: String::new(),
        description: String::new(),
        all_day: false,
        etag: Some("v1".into()),
        remote_url: Some("remote".into()),
    };
    let mut after = before.clone();
    after.title = "After".into();
    after.etag = Some("v2".into());
    p.database
        .write({
            let before = before.clone();
            let after = after.clone();
            move |db| {
                db.execute(
                    "INSERT INTO calendar_events(source_id,id,event) VALUES('primary','remote',?1)",
                    [serde_json::to_string(&before)?],
                )?;
                db.execute(
                    "INSERT INTO calendar_actions(id,status,error,created,mutation,subject) VALUES('repair','repair',NULL,1,?1,'subject')",
                    [serde_json::to_string(&shep_calendar_core::Mutation::Save {
                        before: Some(before.clone()),
                        after: after.clone(),
                    })?],
                )?;
                db.execute(
                    "INSERT INTO calendar_intents(source_id,event_id,action) VALUES('primary','remote','repair')",
                    [],
                )?;
                db.execute(
                    "INSERT INTO calendar_action_receipts(action,receipt) VALUES('repair',?1)",
                    [serde_json::to_string(&shep_calendar_core::Receipt {
                        request_id: "repair".into(),
                        before: Some(before),
                        after: Some(after),
                    })?],
                )?;
                Ok(())
            }
        })
        .await
        .unwrap();
    let _occupied = p.operations.hold_network_capacity().await;
    tokio::time::timeout(
        std::time::Duration::from_secs(1),
        p.request(json!({"op":"repair_calendar_action","id":"repair"}).to_string()),
    )
    .await
    .expect("repair must not acquire provider capacity")
    .unwrap();
    let status = p
        .database
        .read(|db| {
            Ok(db.query_row(
                "SELECT status FROM calendar_actions WHERE id='repair'",
                [],
                |row| row.get::<_, String>(0),
            )?)
        })
        .await
        .unwrap();
    assert_eq!(status, "succeeded");
}

#[tokio::test]
async fn formatted_cache_aliases_work_without_provider_slots_and_do_not_occupy_find() {
    let (_dir, p) = profile().await;
    seed(&p, 0).await;
    p.database
        .write(move |db| {
            operations::insert_mail(
                db,
                parse_mail(
                    "fixture",
                    "html",
                    "INBOX",
                    include_bytes!("../../../shared/html-reader-fixture.eml").to_vec(),
                    false,
                    false,
                )?,
                false,
            )?;
            db.execute(
                "INSERT INTO mail_aliases(alias,id) VALUES('prior-html-id','fixture:INBOX:html')",
                [],
            )?;
            Ok(())
        })
        .await
        .unwrap();
    let _occupied = p.operations.hold_network_capacity().await;
    let op = json!({"op":"formatted","id":"prior-html-id","options":{"generation":"native-html","dark":true,"quotes":false}});
    let prepared = request(&p, op.clone()).await;
    assert!(
        prepared["document"]
            .as_str()
            .unwrap()
            .contains("Content-Security-Policy")
    );
    assert!(
        prepared["text"]
            .as_str()
            .unwrap()
            .starts_with("Plain alternative")
    );
    assert_eq!(prepared["remote_images"].as_array().unwrap().len(), 1);
    let hold = p.operations.hold_render_capacity().await;
    let blocked: Value =
        serde_json::from_str(&p.request(op.clone().to_string()).await.unwrap()).unwrap();
    assert!(
        blocked["error"]
            .as_str()
            .unwrap()
            .contains("formatted reader is busy")
    );
    let found = request(
        &p,
        json!({"op":"find_text","blocks":["Alpha"],"query":"alpha","match_case":false}),
    )
    .await;
    assert_eq!(found, json!([{"block":0,"start":0,"end":5}]));
    assert!(
        request(&p, json!({"op":"detail","id":"prior-html-id"})).await["body"]
            .as_str()
            .unwrap()
            .starts_with("Plain alternative")
    );
    drop(hold);
    assert_eq!(request(&p, op).await["signature"], prepared["signature"]);
}

#[tokio::test]
async fn print_uses_complete_cached_alias_while_reader_and_provider_capacity_are_occupied() {
    let (_dir, p) = profile().await;
    seed(&p, 0).await;
    let text = format!(
        "{}\nCOMPLETE NATIVE PRINT END",
        "Cached printable line. ".repeat(2500)
    );
    let raw = format!(
        "Subject: Complete native print\r\nFrom: sender@example.test\r\nBcc: private@example.test\r\n\r\n{text}"
    );
    p.database
        .write(move |db| {
            operations::insert_mail(
                db,
                parse_mail("fixture", "print", "INBOX", raw.into_bytes(), false, false)?,
                false,
            )?;
            db.execute(
                "INSERT INTO mail_aliases(alias,id) VALUES('prior-print-id','fixture:INBOX:print')",
                [],
            )?;
            Ok(())
        })
        .await
        .unwrap();
    let _network = p.operations.hold_network_capacity().await;
    let _reader = p.operations.hold_render_capacity().await;
    let printed = request(&p, json!({"op":"print", "id":"prior-print-id", "options":{"generation":"native-print", "plain":true}})).await;
    assert_eq!(printed["account_id"], "fixture");
    assert_eq!(printed["title"], "Complete native print");
    let document = printed["document"].as_str().unwrap();
    assert!(document.contains(&text));
    assert!(!document.contains("private@example.test"));
    assert!(document.contains("native-print"));
    assert_eq!(request(&p, json!({"op":"drafts"})).await, json!([]));
}
