//! Isolated native cache-recovery fixture. It never reads keychain credentials
//! or contacts a provider; Refresh supplies the fictional acknowledged copy.
use crate::{
    mail_actions::{journal::*, *},
    model::*,
    store::Store,
};
fn mode() -> Option<String> {
    std::env::args().find_map(|arg| {
        if arg == "--move-recovery" {
            Some("committed".into())
        } else {
            arg.strip_prefix("--move-recovery=").map(str::to_owned)
        }
    })
}
/// The refusing mail-action fixture: a retried device-only move now succeeds.
fn refuse_fixture() -> bool {
    std::env::args().any(|arg| arg == "--mail-actions=refuse")
}
fn resubmits() -> bool {
    mode().as_deref() == Some("missing-destination") || refuse_fixture()
}
pub async fn seed(store: &Store) -> anyhow::Result<()> {
    if mode().is_none() {
        return Ok(());
    }
    let original=parse_mail("preview-work","42.700","INBOX",b"From: Morgan <morgan@example.test>\r\nTo: alex@studio.example\r\nSubject: Recovered keepsake\r\n\r\nPreserved original message.\r\n\r\nThis cached letter remains readable while its moved copy needs a destination identity.\r\nAll original content stays available after restarting Shep.".to_vec(),true,false)?;
    store.upsert(vec![original.clone()]).await?;
    let mode = mode().unwrap();
    let destination = if mode == "copied" {
        "preview-personal"
    } else {
        "preview-work"
    };
    let mut receipt = MoveReceipt::server(
        &original.summary,
        destination,
        "Projects",
        None,
        Fingerprint::of(&original.raw),
    );
    let accounts: Vec<Account> = store.get("accounts").await?;
    receipt.connections = accounts
        .iter()
        .filter(|a| a.id == "preview-work" || a.id == destination)
        .map(|a| (a.id.clone(), connection_key(a)))
        .collect();
    let record = MoveRecord::new(original.summary.clone(), receipt);
    // An individual move whose acknowledgement timed out: its group step and
    // its move journal record are both unconfirmed.
    let step = if mode == "group-unconfirmed" {
        let job = "fixture-unconfirmed-move".to_owned();
        let action = crate::bulk::Action::Move {
            account: None,
            folder: "Projects".into(),
        };
        store
            .start_individual_mail_action(job.clone(), original.summary.clone(), action)
            .await?;
        store.claim_bulk_item(job).await?
    } else {
        None
    };
    store.prepare_mail_move(record.clone()).await?;
    if let Some(step) = step {
        let error = "This move is unconfirmed. Your cached message is retained; Retry move will check its result. The server acknowledgment timed out.";
        store.fail_mail_move(record, error.into()).await?;
        store
            .finish_bulk_item(step, Err((error.into(), true)))
            .await?;
        return Ok(());
    }
    if mode == "kept-rediscovered" {
        store.keep_mail_move(record, true).await?;
        store.upsert(vec![original]).await?;
        return Ok(());
    }
    if !matches!(mode.as_str(), "unconfirmed" | "missing-destination") {
        let mut receipt = record.receipt.clone();
        if mode == "copied" {
            receipt.current = Some(
                parse_mail(
                    destination,
                    "91.701",
                    "Projects",
                    original.raw.clone(),
                    true,
                    false,
                )?
                .summary,
            );
        }
        store
            .checkpoint_mail_move(
                record,
                if mode == "copied" {
                    MoveStage::Copied
                } else {
                    MoveStage::Committed
                },
                receipt,
            )
            .await?;
    }
    Ok(())
}
pub async fn refresh(store: &Store) -> anyhow::Result<()> {
    if mode().as_deref() != Some("committed") {
        return Ok(());
    }
    for record in store.pending_mail_moves(None, None).await? {
        if record.stage != MoveStage::Committed {
            continue;
        }
        let raw = store.raw_message(record.original.id.clone()).await?;
        let mut resolved = parse_mail(
            &record.receipt.account,
            "91.701",
            &record.receipt.folder,
            raw,
            false,
            false,
        )?;
        resolved.summary.timestamp = record.original.timestamp;
        store.resolve_mail_move(record, resolved).await?;
    }
    Ok(())
}

/// Native tests use the production journal runner with an object-scoped fixture
/// connection. No keychain access or network traffic is possible here.
pub async fn recover_move(
    store: &Store,
    record: MoveRecord,
    action: RecoveryAction,
) -> anyhow::Result<MoveRecord> {
    anyhow::ensure!(
        mode().is_some() || refuse_fixture(),
        "This preview has no move-recovery fixture."
    );
    let accounts: Vec<Account> = store.get("accounts").await?;
    let identities = accounts
        .iter()
        .filter(|a| a.id == record.original.account_id || a.id == record.receipt.account)
        .map(|a| (a.id.clone(), connection_key(a)))
        .collect();
    let mut connection = FixtureConnection {
        store: store.clone(),
        identities,
    };
    if action == RecoveryAction::Retry {
        return runner::recover(store, &mut connection, record).await;
    }
    runner::recover_reviewed(
        store,
        &mut connection,
        record,
        action == RecoveryAction::UseExistingCopy,
    )
    .await
}
struct FixtureConnection {
    store: Store,
    identities: Vec<(String, String)>,
}
#[async_trait::async_trait]
impl runner::Connection for FixtureConnection {
    fn identities(&self) -> Vec<(String, String)> {
        self.identities.clone()
    }
    async fn inspect(&mut self, _: &MoveRecord) -> anyhow::Result<runner::Inspection> {
        Ok(if resubmits() {
            runner::Inspection::SourceIntactNoDestinationCopy
        } else {
            runner::Inspection::DestinationPresent
        })
    }
    async fn prepare(&mut self, _: &MoveRecord) -> anyhow::Result<()> {
        anyhow::ensure!(resubmits(), "Recovery must not submit a new move");
        Ok(())
    }
    async fn submit(
        &mut self,
        record: &MoveRecord,
        _: Option<Vec<u8>>,
    ) -> Result<Option<String>, runner::SubmissionError> {
        if !resubmits() {
            return Err(runner::SubmissionError::NotApplied(
                "Recovery must not submit a new move".into(),
            ));
        }
        let operation = async {
            let saved = self.store.mail_move(record.token.clone()).await?;
            anyhow::ensure!(
                saved.stage.unsubmitted(),
                "Save the move before submitting it"
            );
            let count: u64 = self.store.get("fixture_move_submission").await?;
            anyhow::ensure!(count == 0, "The move must not be submitted twice");
            self.store.put("fixture_move_submission", count + 1).await?;
            tokio::time::sleep(std::time::Duration::from_millis(600)).await;
            Ok(Some("91.701".into()))
        };
        operation
            .await
            .map_err(|error: anyhow::Error| runner::SubmissionError::Unconfirmed(error.to_string()))
    }
    async fn finish_source(&mut self, record: &MoveRecord) -> anyhow::Result<()> {
        let saved = self.store.mail_move(record.token.clone()).await?;
        anyhow::ensure!(
            saved.stage == MoveStage::Copied && saved.receipt.current.is_some(),
            "Verify the destination before source cleanup"
        );
        let count: u64 = self.store.get("fixture_move_cleanup").await?;
        self.store.put("fixture_move_cleanup", count + 1).await?;
        Ok(())
    }
    async fn locate(&mut self, receipt: &MoveReceipt) -> anyhow::Result<StoredMail> {
        tokio::time::sleep(std::time::Duration::from_millis(1800)).await;
        let attempts: u64 = self.store.get("fixture_move_lookup").await?;
        self.store.put("fixture_move_lookup", attempts + 1).await?;
        anyhow::ensure!(
            mode().as_deref() != Some("fail-once") || attempts > 0,
            "Fixture destination is temporarily unavailable. Try recovery again."
        );
        let record = self
            .store
            .mail_move(receipt.recovery.clone().unwrap())
            .await?;
        let raw = self.store.raw_message(record.original.id).await?;
        parse_mail(
            &receipt.account,
            "91.701",
            &receipt.folder,
            raw,
            false,
            false,
        )
    }
}
