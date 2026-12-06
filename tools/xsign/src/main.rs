//! reeldex-xsign: cross-sign the reeldex bot's Matrix device.
//!
//!     reeldex-xsign <homeserver> <creds.json> <recovery-key-out> <store-dir>
//!
//! creds.json: {user_id, password, device_id} (the bot's device to sign). Logs in as a temporary
//! device, bootstraps cross-signing (or restores it from the recovery key file if one exists),
//! enables key backup/recovery (writes the recovery key to <recovery-key-out>, mode 600, if new),
//! signs <device_id> with the self-signing key, then logs the temporary device out.
//! Secrets are never printed.

use std::{fs, io::Write, os::unix::fs::OpenOptionsExt, path::Path};

use anyhow::{bail, Context, Result};
use matrix_sdk::{
    config::SyncSettings,
    encryption::{BackupDownloadStrategy, EncryptionSettings},
    ruma::{api::client::uiaa, OwnedDeviceId, OwnedUserId},
    Client,
};

#[tokio::main]
async fn main() -> Result<()> {
    let args: Vec<String> = std::env::args().collect();
    if args.len() != 5 {
        bail!("usage: reeldex-xsign <homeserver> <creds.json> <recovery-key-out> <store-dir>");
    }
    let (homeserver, creds_path, key_path, store) = (&args[1], &args[2], Path::new(&args[3]), &args[4]);

    let creds: serde_json::Value =
        serde_json::from_str(&fs::read_to_string(creds_path).context("read creds")?)?;
    let field = |k: &str| -> Result<String> {
        Ok(creds[k].as_str().with_context(|| format!("creds.{k} missing"))?.to_owned())
    };
    let user_id: OwnedUserId = field("user_id")?.try_into()?;
    let password = field("password")?;
    let target: OwnedDeviceId = field("device_id")?.into();

    let client = Client::builder()
        .homeserver_url(homeserver)
        .sqlite_store(store, None)
        .with_encryption_settings(EncryptionSettings {
            auto_enable_cross_signing: false,
            backup_download_strategy: BackupDownloadStrategy::Manual,
            auto_enable_backups: false,
        })
        .build()
        .await?;

    client
        .matrix_auth()
        .login_username(user_id.localpart(), &password)
        .initial_device_display_name("reeldex-xsign (temporary)")
        .send()
        .await
        .context("login")?;
    let result = run(&client, &user_id, &password, &target, key_path).await;
    // Always drop the temporary device; its keys live on in secret storage.
    if let Err(e) = client.logout().await {
        eprintln!("warning: logout of temporary device failed: {e}");
    }
    result
}

async fn run(
    client: &Client,
    user_id: &OwnedUserId,
    password: &str,
    target: &OwnedDeviceId,
    key_path: &Path,
) -> Result<()> {
    client.sync_once(SyncSettings::default()).await?;
    let enc = client.encryption();
    let recovery = enc.recovery();

    if key_path.exists() {
        // Identity already exists: restore the private cross-signing keys from secret storage.
        let key = fs::read_to_string(key_path)?.trim().to_owned();
        recovery.recover(&key).await.context("recover with existing recovery key")?;
        println!("restored cross-signing keys from secret storage");
    } else {
        if enc.cross_signing_status().await.map(|s| s.has_master).unwrap_or(false)
            || client.encryption().get_user_identity(user_id).await?.is_some()
        {
            bail!("account already has a cross-signing identity but no recovery key file; refusing to reset it");
        }
        let mut pw = uiaa::Password::new(
            uiaa::UserIdentifier::from(user_id),
            password.to_owned(),
        );
        if let Err(e) = enc.bootstrap_cross_signing(None).await {
            let Some(info) = e.as_uiaa_response() else { return Err(e.into()) };
            pw.session = info.session.clone();
            enc.bootstrap_cross_signing(Some(uiaa::AuthData::Password(pw)))
                .await
                .context("bootstrap cross-signing")?;
        }
        let key = recovery.enable().await.context("enable recovery")?;
        let mut f = fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(key_path)
            .context("write recovery key")?;
        writeln!(f, "{key}")?;
        println!("cross-signing bootstrapped; recovery key written to {}", key_path.display());
    }

    let status = enc.cross_signing_status().await.context("cross-signing status")?;
    if !status.is_complete() {
        bail!("cross-signing keys incomplete: {status:?}");
    }
    let device = enc
        .request_user_identity(user_id)
        .await
        .ok()
        .and(enc.get_device(user_id, target).await?)
        .with_context(|| format!("device {target} not found"))?;
    if device.is_cross_signed_by_owner() {
        println!("device {target} already cross-signed");
    } else {
        device.verify().await.context("sign device")?;
        println!("device {target} signed with the self-signing key");
    }
    Ok(())
}
