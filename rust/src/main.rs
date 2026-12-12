//! Muse (Luna) <-> WeChat ClawBot bridge — Rust port of `bridge.py`.
//!
//! Written from the same source as the Python trial build: Tencent's
//! official protocol document only
//! (`github.com/Tencent/openclaw-weixin`, `docs/protocol_zh_CN.md`,
//! read 2026-12-07) and the repo README. No OpenClaw, no npm package,
//! no third-party bridge code.
//!
//! Commands mirror `bridge.py` exactly:
//! `login [--dry-run|--bind] [--polls N]`, `status`,
//! `serve [--once|--max-polls N]`, `send --to <id> --text <t>
//! [--context-token <token>]`.
//!
//! New in this Rust port: `serve --daemon`, a single-process
//! always-on mode. One process long-polls `getUpdates` and, when a
//! text message arrives, calls a configured *responder* command
//! (stdin JSON, stdout = reply text) and sends the reply in the same
//! loop — no inbox-file polling, no 5-second hook, no per-message
//! agent wake-up. The responder is where Luna's reply comes from:
//! this program NEVER invents reply text itself. With no responder
//! configured, daemon mode only logs messages and sends nothing.
//!
//! Security: tokens live only in `state/session.json` (0600, dir
//! 0700), written atomically. Tokens, QR values, QR image content,
//! PINs and `bot_spam_ticket`s are NEVER printed or logged.

use std::collections::HashMap;
use std::fs::{self, File, OpenOptions};
use std::io::{BufRead, BufReader, Read, Write};
use std::os::unix::net::{UnixListener, UnixStream};
use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use base64::Engine;
use clap::{Parser, Subcommand};
use rand::RngExt;
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value, json};

const BRIDGE_VERSION: &str = "0.1.0";
// Protocol: first three segments MUST be the openclaw-weixin version
// (3.x.x this generation); our own version goes in the suffix after "/".
const CHANNEL_VERSION: &str = "3.0.1/muse-weixin-bridge-rs-0.1.0";
#[allow(dead_code)] // same string as channel_version, per protocol
const PLUGIN_VERSION: &str = CHANNEL_VERSION;
const BOT_AGENT: &str = "Muse-Weixin-Bridge-RS/0.1.0";
const DEFAULT_BASE_URL: &str = "https://ilinkai.weixin.qq.com";
const QR_POLL_TIMEOUT_S: u64 = 35;
const GETUPDATES_TIMEOUT_MS: u64 = 35_000;
const PAUSE_SECONDS: u64 = 3600;
const MAX_QR_REFRESH: u32 = 3;
const MAX_SEEN_IDS: usize = 10_000;
const MAX_CONSECUTIVE_FAILURES_DAEMON: u32 = 10;
/// Retry/backoff model (weixin-agent `RETRY_DELAY_MS` /
/// `MAX_CONSECUTIVE_FAILURES` / `BACKOFF_DELAY_MS`): a failed poll
/// retries after 2 s; after 3 consecutive failures the wait becomes
/// 30 s. Jitter (±25%) is applied so a fleet of pollers does not
/// retry in lock-step. Daemon mode additionally stops after 10
/// consecutive failures instead of retrying forever.
const RETRY_DELAY_SECS: u64 = 2;
const BACKOFF_AFTER_FAILURES: u32 = 3;
const BACKOFF_DELAY_SECS: u64 = 30;

const SENSITIVE_KEYS: &[&str] = &[
    "bot_token",
    "qrcode",
    "qrcode_img_content",
    "verify_code",
    "bot_spam_ticket",
    "bot_spam_business_data",
];

// ---------------------------------------------------------------------------
// Paths
// ---------------------------------------------------------------------------

fn base_dir() -> PathBuf {
    if let Ok(d) = std::env::var("WECHAT_BRIDGE_DIR")
        && !d.is_empty()
    {
        return PathBuf::from(d);
    }
    // Mirror bridge.py: files live next to the executable.
    if let Ok(exe) = std::env::current_exe()
        && let Some(parent) = exe.parent()
    {
        return parent.to_path_buf();
    }
    std::env::current_dir().unwrap_or_else(|_| PathBuf::from("."))
}

fn state_dir() -> PathBuf {
    base_dir().join("state")
}
fn session_file() -> PathBuf {
    state_dir().join("session.json")
}
fn seen_file() -> PathBuf {
    state_dir().join("seen.json")
}
fn inbox_file() -> PathBuf {
    base_dir().join("inbox.jsonl")
}
fn replied_file() -> PathBuf {
    base_dir().join("replied.jsonl")
}
/// Step 7 (audit 2026-12-12): listener progress heartbeat. Written
/// atomically (tmp+rename, 0600) after every poll outcome so a hung
/// long-poll or a -14 pause is detectable from the file's age/status
/// even while the process is alive. Contains no secrets.
fn last_poll_file() -> PathBuf {
    state_dir().join("last-poll.json")
}
/// Watcher login-expiry alert mark (responder_watch.sh touches it when
/// it fires the alert). Step 7: Rust removes it on the next healthy
/// poll, so a later expiry alerts again without human cleanup.
fn login_alert_mark() -> PathBuf {
    state_dir().join("login-alerted")
}
/// Step 7: recent serve-start timestamps, for restart-loop throttling
/// (see `restart_delay_secs`). No secrets.
fn serve_starts_file() -> PathBuf {
    state_dir().join("serve-starts.json")
}

// ---------------------------------------------------------------------------
// Small helpers
// ---------------------------------------------------------------------------

/// ISO-8601 UTC timestamp with second precision, e.g. 2026-12-07T03:40:09+00:00.
fn now_iso() -> String {
    let secs = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    let days = (secs / 86_400) as i64;
    let tod = secs % 86_400;
    let (hh, mm, ss) = (tod / 3600, (tod % 3600) / 60, tod % 60);
    // Civil-from-days algorithm (Howard Hinnant), no chrono needed.
    let z = days + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = (z - era * 146_097) as u64;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let y = yoe as i64 + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let y = if m <= 2 { y + 1 } else { y };
    format!("{y:04}-{m:02}-{d:02}T{hh:02}:{mm:02}:{ss:02}+00:00")
}

fn now_unix() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

/// Best-effort fsync of a directory, so a rename / file creation in it
/// is durable too (H3). Failures are ignored: not every filesystem
/// supports syncing a directory fd.
fn fsync_dir(dir: &Path) {
    if let Ok(f) = File::open(dir) {
        let _ = f.sync_all();
    }
}

fn log(msg: &str) {
    println!("[{}] {}", now_iso(), msg);
}

/// Recursively mask sensitive values; safe to print.
fn redact(v: &Value) -> Value {
    match v {
        Value::Object(map) => {
            let mut out = Map::new();
            for (k, val) in map {
                if SENSITIVE_KEYS.contains(&k.as_str()) {
                    out.insert(k.clone(), Value::String("<redacted>".to_string()));
                } else {
                    out.insert(k.clone(), redact(val));
                }
            }
            Value::Object(out)
        }
        Value::Array(arr) => Value::Array(arr.iter().map(redact).collect()),
        other => other.clone(),
    }
}

/// Encode `M.m.p` as 0x00MMNNPP -> decimal (protocol).
fn client_version_decimal(channel_version: &str) -> Result<u32, String> {
    let (major, minor, patch, _) = parse_channel_version(channel_version)?;
    Ok((major << 16) | (minor << 8) | patch)
}

/// Return (major, minor, patch, suffix); error if invalid.
/// Protocol: must start with three decimal segments.
fn parse_channel_version(channel_version: &str) -> Result<(u32, u32, u32, String), String> {
    let (head, suffix) = match channel_version.split_once('/') {
        Some((h, s)) => (h, s.to_string()),
        None => (channel_version, String::new()),
    };
    let head = head.strip_prefix(['v', 'V']).unwrap_or(head);
    let parts: Vec<&str> = head.split('.').collect();
    if parts.len() != 3
        || !parts
            .iter()
            .all(|p| !p.is_empty() && p.chars().all(|c| c.is_ascii_digit()))
    {
        return Err(format!("unparsable channel_version: {channel_version:?}"));
    }
    let nums: Vec<u32> = parts.iter().map(|p| p.parse().unwrap()).collect();
    Ok((nums[0], nums[1], nums[2], suffix))
}

fn base_info() -> Value {
    json!({"channel_version": CHANNEL_VERSION, "bot_agent": BOT_AGENT})
}

/// X-WECHAT-UIN: random uint32 as decimal string, then base64.
fn new_uin_b64() -> String {
    let n: u32 = rand::rng().random();
    base64::engine::general_purpose::STANDARD.encode(n.to_string().as_bytes())
}

fn app_headers() -> Vec<(String, String)> {
    vec![
        ("iLink-App-Id".to_string(), "bot".to_string()),
        (
            "iLink-App-ClientVersion".to_string(),
            client_version_decimal(CHANNEL_VERSION)
                .unwrap_or(196_609)
                .to_string(),
        ),
    ]
}

fn auth_headers(bot_token: &str, uin_b64: &str) -> Vec<(String, String)> {
    let mut h = vec![
        ("Content-Type".to_string(), "application/json".to_string()),
        (
            "AuthorizationType".to_string(),
            "ilink_bot_token".to_string(),
        ),
        ("Authorization".to_string(), format!("Bearer {bot_token}")),
        ("X-WECHAT-UIN".to_string(), uin_b64.to_string()),
    ];
    h.extend(app_headers());
    h
}

fn qr_fetch_headers(uin_b64: &str) -> Vec<(String, String)> {
    let mut h = vec![
        ("Content-Type".to_string(), "application/json".to_string()),
        (
            "AuthorizationType".to_string(),
            "ilink_bot_token".to_string(),
        ),
        ("X-WECHAT-UIN".to_string(), uin_b64.to_string()),
    ];
    h.extend(app_headers());
    h
}

fn qr_status_headers() -> Vec<(String, String)> {
    app_headers()
}

/// URL for error messages: strip the qrcode value — it is a
/// credential-equivalent. Never log a full get_qrcode_status URL.
fn safe_url(url: &str) -> String {
    let Some((base, qs)) = url.split_once('?') else {
        return url.to_string();
    };
    let safe_qs: Vec<String> = qs
        .split('&')
        .map(|pair| {
            let (k, _v) = pair.split_once('=').unwrap_or((pair, ""));
            if k == "qrcode" || k == "verify_code" {
                format!("{k}=<redacted>")
            } else {
                pair.to_string()
            }
        })
        .collect();
    format!("{}?{}", base, safe_qs.join("&"))
}

// ---------------------------------------------------------------------------
// HTTP — responses are JSON; never log raw bodies unredacted
// ---------------------------------------------------------------------------

fn http_client() -> reqwest::blocking::Client {
    reqwest::blocking::Client::builder()
        .user_agent(BOT_AGENT)
        .tcp_keepalive(Duration::from_secs(60))
        // 300 s (was 90): with send IPC (below) replies reuse this
        // pool, and replies are often minutes apart; TCP keepalive
        // (60 s) keeps the idle connection honest in between.
        .pool_idle_timeout(Duration::from_secs(300))
        .build()
        .expect("failed to build HTTP client")
}

/// Typed HTTP failure, so callers can branch on the cause instead of
/// string matching (cf. ilink-sdk `ErrorKind`, weixin-agent `Error`).
/// - `Timeout`: client-side timeout. For `getUpdates` this is an empty
///   poll per the reference SDKs, not a failure.
/// - `Auth`: HTTP 401/403 — the server rejected the session/token.
///   Retrying is pointless; the operator must re-scan the QR.
/// - `Other`: everything else (DNS, connect, 5xx, bad JSON, ...).
enum HttpError {
    Timeout(String),
    Auth(u16, String),
    Other(String),
}

impl HttpError {
    fn message(&self) -> String {
        match self {
            HttpError::Timeout(m) | HttpError::Other(m) => m.clone(),
            HttpError::Auth(code, m) => format!("HTTP {code}: {m}"),
        }
    }
}

impl std::fmt::Display for HttpError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{}", self.message())
    }
}

impl From<HttpError> for String {
    fn from(e: HttpError) -> String {
        e.message()
    }
}

/// Raw-text POST/GET. Returns the response body as text; HTTP 401/403
/// are reported as `Auth`, client timeouts as `Timeout`.
fn http_raw(
    client: &reqwest::blocking::Client,
    method: &str,
    url: &str,
    headers: &[(String, String)],
    body: Option<&Value>,
    timeout: Duration,
) -> Result<String, HttpError> {
    let safe = safe_url(url);
    let mut req = match method {
        "GET" => client.get(url),
        "POST" => client.post(url),
        _ => return Err(HttpError::Other(format!("unsupported method {method}"))),
    };
    for (k, v) in headers {
        req = req.header(k.as_str(), v.as_str());
    }
    if let Some(b) = body {
        req = req.json(b);
    }
    let resp = req.timeout(timeout).send().map_err(|e| {
        if e.is_timeout() {
            HttpError::Timeout(format!("network timeout for {safe}: {e}"))
        } else {
            HttpError::Other(format!("network error for {safe}: {e}"))
        }
    })?;
    let status = resp.status();
    let raw = resp
        .bytes()
        .map_err(|e| HttpError::Other(format!("network error reading {safe}: {e}")))?;
    let text = String::from_utf8_lossy(&raw).into_owned();
    if status.as_u16() == 401 || status.as_u16() == 403 {
        let preview: String = text.chars().take(200).collect();
        return Err(HttpError::Auth(
            status.as_u16(),
            format!("from {safe}: {preview:?}"),
        ));
    }
    if !status.is_success() {
        let preview: String = text.chars().take(200).collect();
        return Err(HttpError::Other(format!(
            "HTTP {status} from {safe}: {preview:?}"
        )));
    }
    Ok(text)
}

fn http_json(
    client: &reqwest::blocking::Client,
    method: &str,
    url: &str,
    headers: &[(String, String)],
    body: Option<&Value>,
    timeout: Duration,
) -> Result<Value, HttpError> {
    let safe = safe_url(url);
    let text = http_raw(client, method, url, headers, body, timeout)?;
    let parsed: Value = serde_json::from_str(&text).map_err(|e| {
        let preview: String = text.chars().take(200).collect();
        HttpError::Other(format!("non-JSON response from {safe}: {preview:?} ({e})"))
    })?;
    if !parsed.is_object() {
        let preview: String = text.chars().take(200).collect();
        return Err(HttpError::Other(format!(
            "unexpected JSON shape from {safe}: {preview:?}"
        )));
    }
    Ok(parsed)
}

fn post_bot(
    client: &reqwest::blocking::Client,
    session: &Session,
    path: &str,
    body: &Value,
    timeout: Duration,
) -> Result<Value, HttpError> {
    let base = session
        .baseurl
        .clone()
        .unwrap_or_else(|| DEFAULT_BASE_URL.to_string());
    let url = format!("{}{}", base.trim_end_matches('/'), path);
    let token = session.bot_token.clone().unwrap_or_default();
    let uin = session.x_wechat_uin_b64.clone().unwrap_or_default();
    http_json(
        client,
        "POST",
        &url,
        &auth_headers(&token, &uin),
        Some(body),
        timeout,
    )
}

/// Like `post_bot` but returns the raw response text. Needed for
/// `sendMessage`: the live endpoint answers a successful text send
/// with `{"message_id":...}` (no `ret`) and a progress item with an
/// **empty body** — both are success (weixin-agent, verified against
/// the production API 2026-08-13). Requiring JSON here would fail
/// every empty-body success.
fn post_bot_raw(
    client: &reqwest::blocking::Client,
    session: &Session,
    path: &str,
    body: &Value,
    timeout: Duration,
) -> Result<String, HttpError> {
    let base = session
        .baseurl
        .clone()
        .unwrap_or_else(|| DEFAULT_BASE_URL.to_string());
    let url = format!("{}{}", base.trim_end_matches('/'), path);
    let token = session.bot_token.clone().unwrap_or_default();
    let uin = session.x_wechat_uin_b64.clone().unwrap_or_default();
    http_raw(
        client,
        "POST",
        &url,
        &auth_headers(&token, &uin),
        Some(body),
        timeout,
    )
}

// ---------------------------------------------------------------------------
// Session / state files (0600, atomic writes)
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
struct Session {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    bot_token: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    ilink_bot_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    baseurl: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    ilink_user_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    x_wechat_uin_b64: Option<String>,
    #[serde(default)]
    get_updates_buf: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    updated_at: Option<String>,
}

fn ensure_state_dir() -> Result<(), String> {
    let dir = state_dir();
    fs::create_dir_all(&dir).map_err(|e| format!("cannot create {dir:?}: {e}"))?;
    fs::set_permissions(&dir, fs::Permissions::from_mode(0o700))
        .map_err(|e| format!("cannot chmod {dir:?}: {e}"))?;
    Ok(())
}

fn atomic_write_0600(path: &Path, bytes: &[u8]) -> Result<(), String> {
    let tmp = path.with_extension("json.tmp");
    {
        // M5: the temp file is created with mode 0600 from the start
        // (OpenOptionsExt::mode), never 0644-then-chmod — there is no
        // window in which the content is group/world-readable.
        let mut f = OpenOptions::new()
            .write(true)
            .create(true)
            .truncate(true)
            .mode(0o600)
            .open(&tmp)
            .map_err(|e| format!("cannot write {tmp:?}: {e}"))?;
        f.write_all(bytes)
            .map_err(|e| format!("cannot write {tmp:?}: {e}"))?;
        f.sync_all().ok();
    }
    fs::rename(&tmp, path).map_err(|e| format!("cannot rename {tmp:?} -> {path:?}: {e}"))?;
    fs::set_permissions(path, fs::Permissions::from_mode(0o600))
        .map_err(|e| format!("cannot chmod {path:?}: {e}"))?;
    if let Some(parent) = path.parent() {
        fsync_dir(parent);
    }
    Ok(())
}

fn save_session(session: &mut Session) -> Result<(), String> {
    ensure_state_dir()?;
    session.updated_at = Some(now_iso());
    let text = serde_json::to_string_pretty(session)
        .map_err(|e| format!("cannot serialize session: {e}"))?;
    atomic_write_0600(&session_file(), text.as_bytes())
}

fn load_session() -> Result<Option<Session>, String> {
    let path = session_file();
    if !path.exists() {
        return Ok(None);
    }
    // Corrupt / unreadable session == not logged in (never crash on it).
    // The warning tells the operator to re-run login.
    let text = match fs::read_to_string(&path) {
        Ok(t) => t,
        Err(e) => {
            log(&format!(
                "WARNING: session file unreadable ({e}); treating as not logged in."
            ));
            return Ok(None);
        }
    };
    let data: Session = match serde_json::from_str(&text) {
        Ok(d) => d,
        Err(e) => {
            log(&format!(
                "WARNING: session file corrupt ({e}); treating as not logged in. Re-run login to bind again."
            ));
            return Ok(None);
        }
    };
    if data.bot_token.as_deref().unwrap_or("").is_empty() {
        return Ok(None);
    }
    Ok(Some(data))
}

/// Parse `state/seen.json`: the current format is a JSON object
/// mapping `"{from}:{message_id}"` to the Unix seconds when the
/// message was first seen. The old format — a plain list of those
/// strings — is migrated on load, stamping each migrated key with
/// the current time so nothing already deduped is forgotten.
/// Unparseable content means "nothing seen" (dedup degrades to
/// re-delivery, never to a crash).
fn parse_seen(text: &str) -> HashMap<String, u64> {
    if let Ok(map) = serde_json::from_str::<HashMap<String, u64>>(text) {
        return map;
    }
    if let Ok(list) = serde_json::from_str::<Vec<String>>(text) {
        let now = now_unix();
        return list.into_iter().map(|k| (k, now)).collect();
    }
    HashMap::new()
}

fn load_seen() -> HashMap<String, u64> {
    let path = seen_file();
    let Ok(text) = fs::read_to_string(&path) else {
        return HashMap::new();
    };
    parse_seen(&text)
}

/// Seen records sorted oldest-first. Truncation keeps the
/// MAX_SEEN_IDS most recent by timestamp (L2: the old code sorted
/// the `"{from}:{mid}"` strings lexicographically, which is only
/// "most recent" while message IDs stay the same width). Ties break
/// on the key, so the cut is deterministic.
fn seen_records_sorted(seen: &HashMap<String, u64>) -> Vec<(&String, u64)> {
    let mut items: Vec<(&String, u64)> = seen.iter().map(|(k, v)| (k, *v)).collect();
    items.sort_by(|a, b| (a.1, a.0).cmp(&(b.1, b.0)));
    items
}

fn save_seen(seen: &HashMap<String, u64>) -> Result<(), String> {
    ensure_state_dir()?;
    let items = seen_records_sorted(seen);
    let skip = items.len().saturating_sub(MAX_SEEN_IDS);
    let mut map = Map::new();
    for (k, v) in &items[skip..] {
        map.insert((*k).clone(), json!(*v));
    }
    let text = serde_json::to_string(&Value::Object(map))
        .map_err(|e| format!("cannot serialize seen: {e}"))?;
    atomic_write_0600(&seen_file(), text.as_bytes())
}

fn append_replied(message_id: &Value, reply_text: &str) -> Result<(), String> {
    let rec = json!({
        "message_id": message_id,
        "replied_at": now_iso(),
        "reply_text": reply_text,
    });
    let mut f = OpenOptions::new()
        .create(true)
        .append(true)
        .open(replied_file())
        .map_err(|e| format!("cannot open replied log: {e}"))?;
    writeln!(f, "{}", serde_json::to_string(&rec).unwrap())
        .map_err(|e| format!("cannot write replied log: {e}"))?;
    // H3: fsync before returning success — losing this record would
    // make a later retry send the same reply a second time.
    f.sync_all()
        .map_err(|e| format!("cannot fsync replied log: {e}"))?;
    if let Some(parent) = replied_file().parent() {
        fsync_dir(parent);
    }
    Ok(())
}

// ---------------------------------------------------------------------------
// Listener heartbeat, login-alert auto-clear, restart throttle (step 7)
// ---------------------------------------------------------------------------

/// Pure builder for state/last-poll.json (testable, no secrets).
/// `status`: "ok" (healthy poll), "timeout_empty", "error",
/// "ret_error", "stale_token_pause" (-14), "auth_failed".
fn last_poll_json(
    status: &str,
    polls: usize,
    consecutive_failures: u32,
    paused_until_unix: Option<u64>,
) -> String {
    let mut rec = json!({
        "ts": now_iso(),
        "ts_unix": now_unix(),
        "status": status,
        "polls": polls,
        "consecutive_failures": consecutive_failures,
        "pid": std::process::id(),
    });
    if let Some(until) = paused_until_unix {
        rec["paused_until_unix"] = json!(until);
    }
    serde_json::to_string(&rec).unwrap_or_else(|_| "{}".to_string())
}

/// Best-effort atomic heartbeat write; a failure is logged, never
/// fatal to polling.
fn write_last_poll(
    status: &str,
    polls: usize,
    consecutive_failures: u32,
    paused_until_unix: Option<u64>,
) {
    let text = last_poll_json(status, polls, consecutive_failures, paused_until_unix);
    let result = ensure_state_dir()
        .and_then(|()| atomic_write_0600(&last_poll_file(), text.as_bytes()));
    if let Err(e) = result {
        log(&format!("WARNING: cannot write last-poll heartbeat: {e}"));
    }
}

/// Step 7: a healthy poll (getUpdates answered, ret 0/absent) proves
/// the token works again, so clear the watcher's login-alert mark;
/// the next expiry will alert afresh instead of being swallowed by a
/// stale mark. Only a definitive healthy response clears it — a
/// client timeout or an error does not.
fn clear_login_alert_mark() {
    let mark = login_alert_mark();
    if mark.exists() {
        match fs::remove_file(&mark) {
            Ok(()) => log(
                "healthy poll: cleared state/login-alerted (login alert re-armed for any future expiry).",
            ),
            Err(e) => log(&format!(
                "WARNING: cannot clear login-alert mark: {e}"
            )),
        }
    }
}

/// Supervisor restart backoff/cap (step 7). The restart loop itself
/// lives outside this binary (supervisor agent / supervisor_watch.sh,
/// not edited here), so the cap is enforced at serve start: starts
/// are recorded in state/serve-starts.json, and a long-running serve
/// that is being restarted in a tight loop (e.g. instant death on a
/// bad token) delays its first poll instead of hammering. First
/// `RESTART_FREE_STARTS` starts within the window are immediate;
/// beyond that the delay doubles from 30 s, capped at 300 s. A
/// healthy long-running listener is unaffected (its starts age out
/// of the window). Short runs (--once / --max-polls, tests, manual
/// checks) are exempt and not recorded.
const RESTART_WINDOW_SECS: u64 = 600;
const RESTART_FREE_STARTS: usize = 5;
const RESTART_MAX_DELAY_SECS: u64 = 300;

fn restart_delay_secs(recent_starts_in_window: usize) -> u64 {
    if recent_starts_in_window <= RESTART_FREE_STARTS {
        return 0;
    }
    let over = (recent_starts_in_window - RESTART_FREE_STARTS) as u32;
    // 30, 60, 120, 240, then capped.
    let delay = 30u64.saturating_mul(1u64 << over.saturating_sub(1).min(10));
    delay.min(RESTART_MAX_DELAY_SECS)
}

/// Record this serve start; returns the throttle delay to apply
/// before polling (0 = start immediately). Best-effort: unreadable
/// state means no delay, never a blocked listener.
fn record_serve_start_and_delay() -> u64 {
    let now = now_unix();
    let mut starts: Vec<u64> = fs::read_to_string(serve_starts_file())
        .ok()
        .and_then(|t| serde_json::from_str(&t).ok())
        .unwrap_or_default();
    starts.retain(|&t| now.saturating_sub(t) < RESTART_WINDOW_SECS);
    starts.push(now);
    let delay = restart_delay_secs(starts.len());
    if ensure_state_dir().is_ok()
        && let Ok(text) = serde_json::to_string(&starts)
    {
        let _ = atomic_write_0600(&serve_starts_file(), text.as_bytes());
    }
    delay
}

// ---------------------------------------------------------------------------
// Chunked-send progress (H4)
// ---------------------------------------------------------------------------
//
// `do_send` splits replies over 4000 chars into chunks. If a chunk
// fails mid-send the caller does not write replied.jsonl, so a retry
// would resend the chunks that already went out. Progress is
// therefore recorded persistently in `state/send_progress.json`
// (0600, atomic write + fsync) after every chunk that succeeds, and
// cleared on full success. A retry of the same message skips the
// recorded chunks — well-defined because chunking is deterministic
// (fixed 4000-char splits of the same reply text).

/// One in-flight chunked send: how many of the reply's chunks have
/// already been accepted by the server.
#[derive(Serialize, Deserialize, Clone, Copy)]
struct SendProgress {
    chunks_total: usize,
    chunks_sent: usize,
}

fn send_progress_file() -> PathBuf {
    state_dir().join("send_progress.json")
}

fn load_send_progress_from(path: &Path) -> HashMap<String, SendProgress> {
    let Ok(text) = fs::read_to_string(path) else {
        return HashMap::new();
    };
    serde_json::from_str(&text).unwrap_or_default()
}

fn save_send_progress_to(path: &Path, map: &HashMap<String, SendProgress>) -> Result<(), String> {
    // Only the given path's parent is created (the unit test points
    // this at a temp dir); the live path's parent is state_dir(),
    // whose 0700 creation is ensure_state_dir()'s job in the
    // record/clear wrappers below.
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent).map_err(|e| format!("cannot create {parent:?}: {e}"))?;
    }
    let text =
        serde_json::to_string(map).map_err(|e| format!("cannot serialize send progress: {e}"))?;
    atomic_write_0600(path, text.as_bytes())
}

fn load_send_progress() -> HashMap<String, SendProgress> {
    load_send_progress_from(&send_progress_file())
}

/// Record that `sent` of `total` chunks for `key` have been accepted.
/// Best-effort: a failure to record is logged, never fatal — the
/// worst case is a retry resending a chunk (the old behaviour).
fn record_send_progress(key: &str, total: usize, sent: usize) {
    if let Err(e) = ensure_state_dir() {
        log(&format!(
            "WARNING: cannot create state dir for send progress: {e}"
        ));
        return;
    }
    let mut map = load_send_progress();
    map.insert(
        key.to_string(),
        SendProgress {
            chunks_total: total,
            chunks_sent: sent,
        },
    );
    if let Err(e) = save_send_progress_to(&send_progress_file(), &map) {
        log(&format!(
            "WARNING: cannot record send progress (chunk {sent}/{total} for this message): {e}"
        ));
    }
}

fn clear_send_progress(key: &str) {
    let mut map = load_send_progress();
    if map.remove(key).is_some() {
        if map.is_empty() {
            // Nothing in flight any more: remove the file entirely
            // rather than leaving an empty {} behind.
            let _ = fs::remove_file(send_progress_file());
            return;
        }
        if let Err(e) = ensure_state_dir() {
            log(&format!(
                "WARNING: cannot create state dir for send progress: {e}"
            ));
            return;
        }
        if let Err(e) = save_send_progress_to(&send_progress_file(), &map) {
            log(&format!("WARNING: cannot clear send progress: {e}"));
        }
    }
}

/// Where a retry resumes: skip the chunks already recorded as sent.
/// Clamped, so a stale record can never skip past the end.
fn resume_start(total: usize, sent: usize) -> usize {
    sent.min(total)
}

// ---------------------------------------------------------------------------
// QR login: fetch + poll
// ---------------------------------------------------------------------------

fn build_qr_fetch_request() -> (String, Vec<(String, String)>, Value) {
    let url = format!("{DEFAULT_BASE_URL}/ilink/bot/get_bot_qrcode?bot_type=3");
    let uin = new_uin_b64();
    let headers = qr_fetch_headers(&uin);
    let body = json!({"local_token_list": []});
    (url, headers, body)
}

fn poll_qrcode_status(
    client: &reqwest::blocking::Client,
    base_url: &str,
    qrcode: &str,
    verify_code: Option<&str>,
) -> Value {
    // GET get_qrcode_status; network/timeout counts as `wait` (protocol).
    let mut qs = format!("qrcode={}", url_encode(qrcode));
    if let Some(vc) = verify_code {
        qs.push_str(&format!("&verify_code={}", url_encode(vc)));
    }
    let url = format!(
        "{}/ilink/bot/get_qrcode_status?{}",
        base_url.trim_end_matches('/'),
        qs
    );
    match http_json(
        client,
        "GET",
        &url,
        &qr_status_headers(),
        None,
        Duration::from_secs(QR_POLL_TIMEOUT_S + 5),
    ) {
        Ok(v) => v,
        Err(e) => {
            log(&format!(
                "QR status poll failed ({e}); treating as 'wait' per protocol"
            ));
            json!({"status": "wait"})
        }
    }
}

fn url_encode(s: &str) -> String {
    let mut out = String::new();
    for b in s.bytes() {
        match b {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'_' | b'.' | b'~' => {
                out.push(b as char)
            }
            _ => out.push_str(&format!("%{b:02X}")),
        }
    }
    out
}

fn ext_from_magic(data: &[u8]) -> Option<&'static str> {
    if data.starts_with(b"\x89PNG\r\n\x1a\n") {
        Some("png")
    } else if data.starts_with(b"\xff\xd8\xff") {
        Some("jpg")
    } else if data.starts_with(b"GIF8") {
        Some("gif")
    } else {
        None
    }
}

fn save_image_bytes(data: &[u8], hint: &str) -> Result<PathBuf, String> {
    if data.len() >= 15 {
        let head = String::from_utf8_lossy(&data[..15]).to_lowercase();
        if head.starts_with("<!doctype") || head.starts_with("<html") || head.starts_with("<head") {
            return Err("downloaded content is HTML, not an image".to_string());
        }
    }
    let mut ext = ext_from_magic(data).ok_or("downloaded content is not a PNG/JPEG/GIF image")?;
    if (hint.ends_with(".jpg") || hint.ends_with(".jpeg"))
        && ext == "png"
        && !data.starts_with(b"\x89PNG\r\n\x1a\n")
    {
        ext = "jpg";
    }
    let path = base_dir().join(format!("qr.{ext}"));
    for other in ["qr.png", "qr.jpg", "qr.gif"] {
        let p = base_dir().join(other);
        if p != path && p.exists() {
            let _ = fs::remove_file(&p);
        }
    }
    // M5: created with mode 0600 from the start — the QR image is a
    // login credential (scan it and you are in), so it must never sit
    // at 0644, even briefly.
    let mut f = OpenOptions::new()
        .write(true)
        .create(true)
        .truncate(true)
        .mode(0o600)
        .open(&path)
        .map_err(|e| format!("cannot write {path:?}: {e}"))?;
    f.write_all(data)
        .map_err(|e| format!("cannot write {path:?}: {e}"))?;
    f.sync_all().ok();
    fsync_dir(&base_dir());
    Ok(path)
}

/// Turn the live `qrcode_img_content` into a QR image file.
///
/// Order: (1) data-URI image, (2) image URL download, (3) raw base64
/// image, (4) generate a QR from `qrcode_img_content` — the URL the
/// user scans. NEVER from the opaque `qrcode` polling handle: the
/// official client renders `qrcode_img_content` into the QR, and
/// encoding the handle made WeChat show a bare string on scan
/// (Python bug found live 2026-12-07). Never prints the QR value.
fn write_qr_image(client: &reqwest::blocking::Client, resp: &Value) -> Option<PathBuf> {
    let content = resp
        .get("qrcode_img_content")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim()
        .to_string();
    if content.starts_with("data:image/") {
        if let Some((_, b64)) = content.split_once(',')
            && let Ok(data) = base64::engine::general_purpose::STANDARD.decode(b64.trim())
            && let Ok(p) = save_image_bytes(&data, "")
        {
            return Some(p);
        }
        log("QR image: data-URI decode failed; trying generation");
    } else if content.starts_with("http://") || content.starts_with("https://") {
        match client.get(&content).timeout(Duration::from_secs(30)).send() {
            Ok(r) => match r.bytes() {
                Ok(data) => {
                    if data.len() < 100 {
                        log("QR image: downloaded QR image too small; trying generation");
                    } else if let Ok(p) = save_image_bytes(&data, &content) {
                        return Some(p);
                    } else {
                        log("QR image: download was not an image; trying generation");
                    }
                }
                Err(e) => log(&format!(
                    "QR image: download read failed ({e}); trying generation"
                )),
            },
            Err(e) => log(&format!(
                "QR image: download failed ({e}); trying generation"
            )),
        }
    } else if !content.is_empty() {
        if let Ok(data) = base64::engine::general_purpose::STANDARD.decode(&content)
            && data.len() > 100
            && ext_from_magic(&data).is_some()
            && let Ok(p) = save_image_bytes(&data, "")
        {
            return Some(p);
        }
        log("QR image: qrcode_img_content is not a URL/data-URI/base64 image; trying generation");
    }
    // (4) Generate from qrcode_img_content.
    if content.is_empty() {
        log("QR image: no qrcode_img_content to generate from.");
        return None;
    }
    match qrcode::QrCode::new(content.as_bytes()) {
        Ok(code) => {
            let img = code
                .render::<image::Luma<u8>>()
                .min_dimensions(232, 232)
                .quiet_zone(true)
                .build();
            let path = base_dir().join("qr.png");
            for other in ["qr.jpg", "qr.gif"] {
                let p = base_dir().join(other);
                if p.exists() {
                    let _ = fs::remove_file(&p);
                }
            }
            // Encode in memory, then write with mode 0600 from the
            // start (M5): img.save() would create the file at 0644
            // and chmod afterwards, leaving the same brief window
            // as atomic_write_0600 used to have.
            let mut png = Vec::new();
            let encoded = image::DynamicImage::ImageLuma8(img)
                .write_to(&mut std::io::Cursor::new(&mut png), image::ImageFormat::Png);
            match encoded {
                Ok(()) => {
                    match OpenOptions::new()
                        .write(true)
                        .create(true)
                        .truncate(true)
                        .mode(0o600)
                        .open(&path)
                    {
                        Ok(mut f) => {
                            if f.write_all(&png).is_ok() {
                                f.sync_all().ok();
                                fsync_dir(&base_dir());
                                Some(path)
                            } else {
                                log("QR image: generation save failed (write error)");
                                None
                            }
                        }
                        Err(e) => {
                            log(&format!("QR image: generation save failed ({e})"));
                            None
                        }
                    }
                }
                Err(e) => {
                    log(&format!("QR image: generation save failed ({e})"));
                    None
                }
            }
        }
        Err(e) => {
            log(&format!("QR image: QR generation failed ({e})"));
            None
        }
    }
}

fn fetch_qr(client: &reqwest::blocking::Client) -> Result<(Value, String), String> {
    let (url, headers, body) = build_qr_fetch_request();
    let resp = http_json(
        client,
        "POST",
        &url,
        &headers,
        Some(&body),
        Duration::from_secs(30),
    )?;
    if resp.get("qrcode").is_none() || resp.get("qrcode_img_content").is_none() {
        return Err(format!("unexpected QR response shape: {}", redact(&resp)));
    }
    let uin_b64 = headers
        .iter()
        .find(|(k, _)| k == "X-WECHAT-UIN")
        .map(|(_, v)| v.clone())
        .unwrap_or_default();
    Ok((resp, uin_b64))
}

fn fetch_qr_and_write_image(
    client: &reqwest::blocking::Client,
) -> Result<(Value, String, Option<PathBuf>), String> {
    let (resp, uin_b64) = fetch_qr(client)?;
    let qr_path = write_qr_image(client, &resp);
    Ok((resp, uin_b64, qr_path))
}

/// Shared poll loop for bind and trial modes. `bind` decides whether a
/// `confirmed` status saves the session (bind) or discards it (trial).
/// Returns process exit code.
fn poll_loop(
    client: &reqwest::blocking::Client,
    mut resp: Value,
    mut uin_b64: String,
    polls: usize,
    bind: bool,
) -> i32 {
    let mut base_url = DEFAULT_BASE_URL.to_string();
    let mut verify_code: Option<String> = None;
    let mut refreshes: u32 = 1;
    for i in 0..polls {
        let qrcode = resp
            .get("qrcode")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string();
        let st = poll_qrcode_status(client, &base_url, &qrcode, verify_code.as_deref());
        let status = st
            .get("status")
            .and_then(|v| v.as_str())
            .unwrap_or("wait")
            .to_string();
        log(&format!(
            "QR status poll {}/{polls}: status={status:?}",
            i + 1
        ));
        if status.contains("need_verifycode") {
            log(
                "PIN NEEDED: the phone shows a number (need_verifycode). Tell Luna the number and she will submit it on the next poll. Stopping here; QR/session NOT saved yet.",
            );
            return 2;
        }
        if status == "confirmed" {
            if !bind {
                log(
                    "WARNING: status is 'confirmed' but this trial build discards the credential and saves NOTHING. Re-run with --bind after approval if this was expected.",
                );
                return 2;
            }
            let token = st.get("bot_token").and_then(|v| v.as_str()).unwrap_or("");
            if token.is_empty() {
                log("ERROR: confirmed but no bot_token returned.");
                return 1;
            }
            let mut session = Session {
                bot_token: Some(token.to_string()),
                ilink_bot_id: st
                    .get("ilink_bot_id")
                    .and_then(|v| v.as_str())
                    .map(|s| s.to_string()),
                baseurl: Some(
                    st.get("baseurl")
                        .and_then(|v| v.as_str())
                        .unwrap_or(&base_url)
                        .to_string(),
                ),
                ilink_user_id: st
                    .get("ilink_user_id")
                    .and_then(|v| v.as_str())
                    .map(|s| s.to_string()),
                x_wechat_uin_b64: Some(uin_b64.clone()),
                get_updates_buf: String::new(),
                updated_at: None,
            };
            match save_session(&mut session) {
                Ok(()) => {
                    log(
                        "CONFIRMED: session saved to state/session.json (0600). bot_token was NOT printed.",
                    );
                    return 0;
                }
                Err(e) => {
                    log(&format!("ERROR: cannot save session: {e}"));
                    return 1;
                }
            }
        }
        if status == "binded_redirect" {
            log("Bot is already bound to another host; no new credential is issued. Stop here.");
            return 2;
        }
        if status == "scaned_but_redirect"
            && let Some(host) = st.get("redirect_host").and_then(|v| v.as_str())
        {
            base_url = format!("https://{host}");
            log("Redirect: later polls use the redirect host.");
            continue;
        }
        if status == "expired" || status == "verify_code_blocked" {
            if refreshes > MAX_QR_REFRESH {
                log("QR refresh limit reached (>3). Stop; start over later.");
                return 1;
            }
            refreshes += 1;
            log("QR expired/blocked; fetching a fresh QR…");
            // Trial mode never writes a QR image (nothing is displayed).
            let refreshed = if bind {
                fetch_qr_and_write_image(client)
            } else {
                fetch_qr(client).map(|(r, u)| (r, u, None))
            };
            match refreshed {
                Ok((r, u, qr_path)) => {
                    resp = r;
                    uin_b64 = u;
                    if let Some(p) = qr_path {
                        let name = p
                            .file_name()
                            .map(|n| n.to_string_lossy().to_string())
                            .unwrap_or_default();
                        if bind {
                            log(&format!(
                                "Fresh QR image written to {name} — scan the NEW one with the BACKUP account."
                            ));
                        } else {
                            log("Fresh QR fetched (still not shown)…");
                        }
                    }
                }
                Err(e) => {
                    log(&format!("ERROR: QR refresh failed: {e}"));
                    return 1;
                }
            }
            verify_code = None;
            continue;
        }
        // "wait" / "scaned" / anything else: keep polling.
    }
    if bind {
        log(&format!(
            "Login polls exhausted ({polls} polls) without confirmation. QR may have expired; re-run login --bind for a fresh QR. No session saved."
        ));
        1
    } else {
        log(
            "Trial login stopped here by design: QR was never displayed, no session was saved, no account was bound.",
        );
        log("Next step needs Bruce's explicit go-ahead (see README.md).");
        0
    }
}

fn cmd_login(args: &LoginArgs) -> i32 {
    if args.dry_run {
        return login_dry_run();
    }
    let client = http_client();
    log("POST get_bot_qrcode (self-bind, bot_type=3) …");
    if args.bind {
        let (resp, uin_b64, qr_path) = match fetch_qr_and_write_image(&client) {
            Ok(v) => v,
            Err(e) => {
                log(&format!("ERROR: QR fetch failed: {e}"));
                return 1;
            }
        };
        if let Some(p) = &qr_path {
            let name = p
                .file_name()
                .map(|n| n.to_string_lossy().to_string())
                .unwrap_or_default();
            log(&format!(
                "QR image written to {name} — scan it with the BACKUP WeChat account (NOT the main account)."
            ));
        } else {
            log("ERROR: could not produce a QR image file; stopping. No session saved.");
            return 1;
        }
        poll_loop(&client, resp, uin_b64, args.polls, true)
    } else {
        // Trial: fetch the QR but NEVER display it (no image file is
        // written) and never save a session.
        let (resp, uin_b64) = match fetch_qr(&client) {
            Ok(v) => v,
            Err(e) => {
                log(&format!("ERROR: QR fetch failed: {e}"));
                return 1;
            }
        };
        log("QR fetched from server (value NOT displayed, NOT saved).");
        let qlen = resp
            .get("qrcode")
            .and_then(|v| v.as_str())
            .map(|s| s.len())
            .unwrap_or(0);
        let has_img = resp.get("qrcode_img_content").is_some();
        log(&format!(
            "qrcode length={qlen} chars; qrcode_img_content present={has_img}"
        ));
        poll_loop(&client, resp, uin_b64, args.polls, false)
    }
}

fn login_dry_run() -> i32 {
    let mut errors: Vec<String> = Vec::new();
    // 1. Version format.
    match parse_channel_version(CHANNEL_VERSION) {
        Ok((major, minor, patch, suffix)) => {
            if (major, minor, patch) != (3, 0, 1) {
                errors.push("expected 3.0.1 head".to_string());
            }
            if suffix != format!("muse-weixin-bridge-rs-{BRIDGE_VERSION}") {
                errors.push(format!("unexpected suffix {suffix:?}"));
            }
            match client_version_decimal(CHANNEL_VERSION) {
                Ok(196_609) => {}
                Ok(v) => errors.push(format!("0x00030001 != {v}")),
                Err(e) => errors.push(e),
            }
        }
        Err(e) => errors.push(format!("channel_version: {e}")),
    }
    // 2. get_bot_qrcode request (self-bind).
    let (url, headers, body) = build_qr_fetch_request();
    if url != format!("{DEFAULT_BASE_URL}/ilink/bot/get_bot_qrcode?bot_type=3") {
        errors.push(format!("QR fetch URL wrong: {url}"));
    }
    if body != json!({"local_token_list": []}) {
        errors.push(format!("QR fetch body wrong: {body}"));
    }
    if headers.iter().any(|(k, _)| k == "Authorization") {
        errors.push("QR fetch must NOT carry Authorization/base_info".to_string());
    }
    if headers
        .iter()
        .find(|(k, _)| k == "AuthorizationType")
        .map(|(_, v)| v.as_str())
        != Some("ilink_bot_token")
    {
        errors.push("QR fetch missing AuthorizationType=ilink_bot_token".to_string());
    }
    let uin_b64 = headers
        .iter()
        .find(|(k, _)| k == "X-WECHAT-UIN")
        .map(|(_, v)| v.clone())
        .unwrap_or_default();
    match base64::engine::general_purpose::STANDARD.decode(&uin_b64) {
        Ok(dec) => match String::from_utf8(dec) {
            Ok(s) => {
                let n: Result<u32, _> = s.parse();
                if n.is_err() {
                    errors.push("X-WECHAT-UIN is not a decimal uint32".to_string());
                }
            }
            Err(e) => errors.push(format!("X-WECHAT-UIN malformed: {e}")),
        },
        Err(e) => errors.push(format!("X-WECHAT-UIN malformed: {e}")),
    }
    if headers
        .iter()
        .find(|(k, _)| k == "iLink-App-Id")
        .map(|(_, v)| v.as_str())
        != Some("bot")
    {
        errors.push("iLink-App-Id must be 'bot'".to_string());
    }
    if headers
        .iter()
        .find(|(k, _)| k == "iLink-App-ClientVersion")
        .map(|(_, v)| v.as_str())
        != Some("196609")
    {
        errors.push("iLink-App-ClientVersion must be '196609' for 3.0.1".to_string());
    }
    // 3. get_qrcode_status request shape.
    let qs_url = format!("{DEFAULT_BASE_URL}/ilink/bot/get_qrcode_status?qrcode=%3Cqrcode%3E");
    let qs_headers = qr_status_headers();
    let qs_keys: Vec<&str> = qs_headers.iter().map(|(k, _)| k.as_str()).collect();
    if qs_keys != ["iLink-App-Id", "iLink-App-ClientVersion"] {
        errors.push(format!(
            "QR status headers must be app headers only: {qs_keys:?}"
        ));
    }
    // 4. getUpdates body.
    let gu_body = json!({"get_updates_buf": "", "base_info": base_info()});
    if gu_body["get_updates_buf"] != "" {
        errors.push("first getUpdates must send empty get_updates_buf".to_string());
    }
    if gu_body["base_info"]["channel_version"] != CHANNEL_VERSION {
        errors.push("getUpdates base_info.channel_version wrong".to_string());
    }
    // 5. sendMessage body.
    let sm_body = build_send_body("<to_user_id>", "test", Some("<context_token>"));
    let msg = &sm_body["msg"];
    if msg["from_user_id"] != ""
        || msg["message_type"] != 2
        || msg["message_state"] != 2
        || msg["item_list"] != json!([{"type": 1, "text_item": {"text": "test"}}])
    {
        errors.push(format!("sendMessage body wrong: {}", redact(&sm_body)));
    }
    // 6. Redaction check.
    if redact(&json!({"bot_token": "x"})) != json!({"bot_token": "<redacted>"}) {
        errors.push("redact() failed to mask bot_token".to_string());
    }

    // 7. Text chunking: 9000 chars -> 3 chunks of <= 4000 (weixin-agent
    // TEXT_CHUNK_LIMIT), multi-byte chars counted as chars.
    let long = "x".repeat(9000);
    let chunks = split_text_chunks(&long, TEXT_CHUNK_LIMIT);
    if chunks.len() != 3 || chunks.iter().any(|c| c.chars().count() > TEXT_CHUNK_LIMIT) {
        errors.push(format!("text chunking wrong: {} chunks", chunks.len()));
    }

    // 8. Typing request shape (getConfig + sendTyping, weixin-agent).
    let tb = build_typing_body("<user>", Some("<ticket>"), true);
    if tb["ilink_user_id"] != "<user>" || tb["status"] != 1 || tb["typing_ticket"] != "<ticket>" {
        errors.push(format!("sendTyping body wrong: {}", redact(&tb)));
    }

    // 9. Markdown filter mirrors the reference example.
    if filter_markdown("**粗体** *中文斜体* ![img](url)") != "**粗体** 中文斜体 " {
        errors.push("markdown filter example mismatch".to_string());
    }

    println!("login --dry-run: request construction validation (NO network call)");
    println!("  channel_version : {CHANNEL_VERSION} -> 3.0.1, client_version_decimal=196609  OK");
    println!("  get_bot_qrcode  : POST {url}");
    println!(
        "                    headers={} body={body}  OK",
        serde_json::to_string(&redact(&headers_to_json(&headers))).unwrap()
    );
    println!("  get_qrcode_status: GET {qs_url}");
    println!(
        "                    headers={}  OK",
        serde_json::to_string(&headers_to_json(&qs_headers)).unwrap()
    );
    println!("  getUpdates      : POST {DEFAULT_BASE_URL}/ilink/bot/getupdates body={gu_body}  OK");
    let mut keys: Vec<&str> = sm_body
        .as_object()
        .map(|m| m.keys().map(|k| k.as_str()).collect())
        .unwrap_or_default();
    keys.sort();
    println!(
        "  sendMessage     : POST {DEFAULT_BASE_URL}/ilink/bot/sendmessage body keys={keys:?}  OK"
    );
    println!("  chunking        : 9000 chars -> 3 chunks (limit {TEXT_CHUNK_LIMIT})  OK");
    println!(
        "  sendTyping      : POST {DEFAULT_BASE_URL}/ilink/bot/sendtyping body={}  OK",
        serde_json::to_string(&build_typing_body("<user>", Some("<ticket>"), true)).unwrap()
    );
    println!("  markdown filter : reference example matches  OK");
    if !errors.is_empty() {
        println!("DRY-RUN FAILED:");
        for e in &errors {
            println!("  - {e}");
        }
        return 1;
    }
    println!("DRY-RUN PASSED: all request shapes match protocol_zh_CN.md.");
    println!("Nothing was sent, no QR was fetched, nothing was bound.");
    0
}

fn headers_to_json(headers: &[(String, String)]) -> Value {
    let mut m = Map::new();
    for (k, v) in headers {
        m.insert(k.clone(), Value::String(v.clone()));
    }
    Value::Object(m)
}

// ---------------------------------------------------------------------------
// status — local only, no network
// ---------------------------------------------------------------------------

fn cmd_status() -> i32 {
    let session = match load_session() {
        Ok(s) => s,
        Err(e) => {
            log(&format!("ERROR: {e}"));
            return 1;
        }
    };
    let inbox_count = fs::read_to_string(inbox_file())
        .map(|t| t.lines().count())
        .unwrap_or(0);
    println!("bridge version : {BRIDGE_VERSION}");
    println!("channel_version: {CHANNEL_VERSION}");
    println!("base URL       : {DEFAULT_BASE_URL}");
    println!(
        "inbox          : {} ({inbox_count} lines)",
        inbox_file().display()
    );
    match session {
        None => {
            if session_file().exists() {
                println!(
                    "logged in      : no (session file present but unreadable or empty; run `login` first)"
                );
            } else {
                println!("logged in      : no (no session file; run `login` first)");
            }
        }
        Some(s) => {
            println!("logged in      : yes (session file present)");
            let bot_id = s.ilink_bot_id.clone().unwrap_or_default();
            let user_id = s.ilink_user_id.clone().unwrap_or_default();
            println!(
                "ilink_bot_id   : {}… (truncated)",
                bot_id.chars().take(8).collect::<String>()
            );
            println!(
                "ilink_user_id  : {}… (truncated)",
                user_id.chars().take(8).collect::<String>()
            );
            println!(
                "baseurl        : {}",
                s.baseurl
                    .clone()
                    .unwrap_or_else(|| DEFAULT_BASE_URL.to_string())
            );
            println!(
                "cursor saved   : {}",
                if s.get_updates_buf.is_empty() {
                    "no"
                } else {
                    "yes"
                }
            );
            println!(
                "session updated: {}",
                s.updated_at.clone().unwrap_or_else(|| "?".to_string())
            );
            println!("bot_token      : <never printed>");
        }
    }
    0
}

// ---------------------------------------------------------------------------
// serve — getUpdates long-poll loop -> inbox.jsonl (+ daemon replies)
// ---------------------------------------------------------------------------

/// Text from a WeixinMessage: type-1 text items; type-3 voice may carry
/// a transcription in voice_item.text. Other types are recorded, not
/// downloaded.
fn extract_text(msg: &Value) -> Option<String> {
    let mut parts: Vec<String> = Vec::new();
    if let Some(items) = msg.get("item_list").and_then(|v| v.as_array()) {
        for item in items {
            match item.get("type").and_then(|v| v.as_i64()) {
                Some(1) => {
                    if let Some(t) = item
                        .get("text_item")
                        .and_then(|v| v.get("text"))
                        .and_then(|v| v.as_str())
                        && !t.is_empty()
                    {
                        parts.push(t.to_string());
                    }
                }
                Some(3) => {
                    if let Some(t) = item
                        .get("voice_item")
                        .and_then(|v| v.get("text"))
                        .and_then(|v| v.as_str())
                        && !t.is_empty()
                    {
                        parts.push(format!("[voice transcription] {t}"));
                    }
                }
                _ => {}
            }
        }
    }
    if parts.is_empty() {
        None
    } else {
        Some(parts.join("\n"))
    }
}

fn notify(client: &reqwest::blocking::Client, session: &Session, start: bool) {
    let path = if start {
        "/ilink/bot/msg/notifystart"
    } else {
        "/ilink/bot/msg/notifystop"
    };
    let body = json!({"base_info": base_info()});
    if let Err(e) = post_bot(client, session, path, &body, Duration::from_secs(10)) {
        log(&format!(
            "notify {} warning (non-blocking): {e}",
            if start { "start" } else { "stop" }
        ));
    }
}

fn build_send_body(to_user_id: &str, text: &str, context_token: Option<&str>) -> Value {
    let mut msg = json!({
        "from_user_id": "",
        "to_user_id": to_user_id,
        "client_id": uuid::Uuid::new_v4().simple().to_string(),
        "message_type": 2,
        "message_state": 2,
        "item_list": [{"type": 1, "text_item": {"text": text}}],
    });
    if let Some(ct) = context_token
        && !ct.is_empty()
    {
        msg["context_token"] = Value::String(ct.to_string());
    }
    json!({"msg": msg, "base_info": base_info()})
}

/// Outbound text chunk limit, in characters (weixin-agent
/// `TEXT_CHUNK_LIMIT`, live-tested). A reply longer than this is sent
/// as several sequential messages, each with its own fresh
/// `client_id` — never reuse one: the reference SDK found that a
/// reused `client_id` is accepted by the server but never displayed
/// in the client. Keep chunks few: the server rate-limits bursts
/// (see `validate_send_response`, ret -2).
const TEXT_CHUNK_LIMIT: usize = 4000;

fn split_text_chunks(text: &str, limit: usize) -> Vec<String> {
    let chars: Vec<char> = text.chars().collect();
    if chars.is_empty() {
        return vec![String::new()];
    }
    chars
        .chunks(limit.max(1))
        .map(|c| c.iter().collect())
        .collect()
}

/// Validate a raw `sendMessage` response body (weixin-agent
/// `validate_send_message_response`, verified against the production
/// API 2026-08-13): an empty body and a missing `ret` are both
/// success; a non-zero `ret` is an error. `ret` -2 is the server's
/// anti-spam limit (`prepare failed`): bursts of sends fail for
/// minutes afterwards, then self-heal — never retry in a burst.
fn validate_send_response(raw: &str) -> Result<Value, String> {
    if raw.trim().is_empty() {
        return Ok(json!({}));
    }
    let parsed: Value = serde_json::from_str(raw)
        .map_err(|e| format!("sendMessage: non-JSON response: {raw:?} ({e})"))?;
    if let Some(r) = parsed.get("ret").and_then(|v| v.as_i64())
        && r != 0
    {
        if r == -2 {
            return Err(format!(
                "sendMessage ret=-2 errmsg={:?} (server anti-spam limit 'prepare failed'; all sends fail for minutes, then it self-heals — do NOT retry in a burst)",
                parsed.get("errmsg")
            ));
        }
        return Err(format!(
            "sendMessage ret={r} errmsg={:?}",
            parsed.get("errmsg")
        ));
    }
    Ok(parsed)
}

/// Send one reply, splitting it into 4000-char chunks (one fresh
/// `client_id` per chunk, sequential).
///
/// `progress_key` identifies this reply across retries (the daemon
/// passes the message's seen key `"{from}:{message_id}"`; `send`
/// passes the Python senders' `--progress-key`, step 6). When set,
/// chunks already recorded as sent in
/// `state/send_progress.json` are skipped, so a retry never resends
/// a chunk the server already accepted (H4). The record is cleared
/// on full success. Chunking is deterministic, so skipping is
/// well-defined: the same reply text always splits the same way.
fn do_send(
    client: &reqwest::blocking::Client,
    session: &Session,
    to: &str,
    text: &str,
    context_token: Option<&str>,
    progress_key: Option<&str>,
) -> Result<Value, HttpError> {
    let chunks = split_text_chunks(text, TEXT_CHUNK_LIMIT);
    let total = chunks.len();
    let mut start = 0;
    if let Some(key) = progress_key
        && let Some(p) = load_send_progress().get(key)
    {
        start = resume_start(total, p.chunks_sent);
        if start > 0 {
            if start >= total {
                // Every chunk was already sent (a previous attempt
                // finished the sends but died before clearing the
                // record): nothing left to do.
                log(&format!(
                    "sendMessage: all {total} chunk(s) were already sent (recorded progress); skipping the resend."
                ));
                clear_send_progress(key);
                return Ok(json!({}));
            }
            log(&format!(
                "sendMessage: retry resumes at chunk {}/{} — skipping {} already-sent chunk(s) (recorded in state/send_progress.json).",
                start + 1,
                total,
                start
            ));
        }
    }
    if total > 1 {
        log(&format!(
            "sendMessage: reply is {} chars, sending as {} chunks (limit {TEXT_CHUNK_LIMIT} chars each).",
            text.chars().count(),
            total
        ));
    }
    let mut last = json!({});
    for (i, chunk) in chunks.iter().enumerate().skip(start) {
        let body = build_send_body(to, chunk, context_token);
        let raw = post_bot_raw(
            client,
            session,
            "/ilink/bot/sendmessage",
            &body,
            Duration::from_secs(30),
        )?;
        last = match validate_send_response(&raw) {
            Ok(v) => v,
            Err(m) => {
                // H4: say plainly how far the send got, and record it
                // so a retry skips the chunks already accepted.
                let sent = i; // chunks 0..i were accepted (incl. resumed ones)
                if let Some(key) = progress_key
                    && sent > 0
                {
                    record_send_progress(key, total, sent);
                    return Err(HttpError::Other(format!(
                        "chunk {}/{}: {m} — PARTIAL SEND: chunk(s) 1..{sent} were already accepted by the server; progress recorded in state/send_progress.json, a retry will skip them",
                        i + 1,
                        total
                    )));
                }
                return Err(HttpError::Other(if total > 1 {
                    format!("chunk {}/{}: {m}", i + 1, total)
                } else {
                    m
                }));
            }
        };
        if let Some(key) = progress_key {
            record_send_progress(key, total, i + 1);
        }
    }
    if let Some(key) = progress_key {
        clear_send_progress(key);
    }
    Ok(last)
}

/// Outbound Markdown filter for daemon replies (weixin-agent
/// `StreamingMarkdownFilter`, default-on there). WeChat does not
/// render Markdown, so LLM replies full of it read badly: images are
/// removed, links are unwrapped to their text, single-`*` italics
/// lose their markers (double-`**` bold markers are kept, as in the
/// reference), backticks and `#` heading markers are dropped.
/// Mirrors the reference example: `**粗体** *中文斜体* ![img](url)`
/// becomes `**粗体** 中文斜体 `.
fn filter_markdown(text: &str) -> String {
    // Pass 1: images ![alt](url) -> removed; links [text](url) -> text.
    let chars: Vec<char> = text.chars().collect();
    let mut out: Vec<char> = Vec::with_capacity(chars.len());
    let mut i = 0;
    while i < chars.len() {
        if chars[i] == '!' && i + 1 < chars.len() && chars[i + 1] == '[' {
            // Image: skip to the closing ')' of ](url).
            if let Some(end) = find_link_end(&chars, i + 1) {
                i = end;
                continue;
            }
        }
        if chars[i] == '['
            && let Some((link_text, end)) = find_link(&chars, i)
        {
            out.extend(link_text);
            i = end;
            continue;
        }
        out.push(chars[i]);
        i += 1;
    }
    // Pass 2: drop single '*' (keep '**'), drop '`', strip '# ' headings.
    let s: String = out.into_iter().collect();
    let mut res = String::with_capacity(s.len());
    let mut cs = s.chars().peekable();
    while let Some(c) = cs.next() {
        if c == '*' {
            if cs.peek() == Some(&'*') {
                res.push('*');
                res.push(cs.next().unwrap());
            }
            // single '*' dropped
        } else if c == '`' {
            // backtick dropped
        } else {
            res.push(c);
        }
    }
    // L9: strip leading '#' heading markers whether or not a space
    // follows them ("##无空格" -> "无空格", "# Title" -> "Title").
    res.lines()
        .map(|line| {
            if line.starts_with('#') {
                line.trim_start_matches('#').trim_start().to_string()
            } else {
                line.to_string()
            }
        })
        .collect::<Vec<_>>()
        .join("\n")
}

/// Find `[...](...)` starting at `chars[start] == '['`.
/// Returns (link text, index just past ')') or None.
fn find_link(chars: &[char], start: usize) -> Option<(Vec<char>, usize)> {
    let mut j = start + 1;
    let mut depth = 1;
    let mut text: Vec<char> = Vec::new();
    while j < chars.len() {
        match chars[j] {
            '[' => depth += 1,
            ']' => {
                depth -= 1;
                if depth == 0 {
                    break;
                }
            }
            _ => {}
        }
        if depth > 0 {
            text.push(chars[j]);
        }
        j += 1;
    }
    if j >= chars.len() || chars[j] != ']' {
        return None;
    }
    if j + 1 < chars.len() && chars[j + 1] == '(' {
        find_link_end(chars, start).map(|end| (text, end))
    } else {
        None
    }
}

/// Index just past the ')' closing a `[...](...)` starting at `start`.
fn find_link_end(chars: &[char], start: usize) -> Option<usize> {
    let mut j = start + 1;
    let mut depth = 1;
    while j < chars.len() {
        match chars[j] {
            '[' => depth += 1,
            ']' => {
                depth -= 1;
                if depth == 0 {
                    break;
                }
            }
            _ => {}
        }
        j += 1;
    }
    if j >= chars.len() || chars[j] != ']' || j + 1 >= chars.len() || chars[j + 1] != '(' {
        return None;
    }
    let mut k = j + 2;
    let mut pdepth = 1;
    while k < chars.len() {
        match chars[k] {
            '(' => pdepth += 1,
            ')' => {
                pdepth -= 1;
                if pdepth == 0 {
                    return Some(k + 1);
                }
            }
            _ => {}
        }
        k += 1;
    }
    None
}

/// Typing indicator (weixin-agent `getConfig` + `sendTyping`,
/// endpoints `ilink/bot/getconfig` and `ilink/bot/sendtyping`).
/// Best-effort only: any failure is swallowed, the reply flow
/// continues without it. `getConfig` returns a `typing_ticket`
/// (base64); `sendTyping` sends `status` 1 = typing, 2 = cancel.
fn get_typing_ticket(
    client: &reqwest::blocking::Client,
    session: &Session,
    user_id: &str,
    context_token: Option<&str>,
) -> Option<String> {
    let mut body = json!({
        "ilink_user_id": user_id,
        "base_info": base_info(),
    });
    if let Some(ct) = context_token
        && !ct.is_empty()
    {
        body["context_token"] = Value::String(ct.to_string());
    }
    match post_bot(
        client,
        session,
        "/ilink/bot/getconfig",
        &body,
        Duration::from_secs(10),
    ) {
        Ok(resp) => resp
            .get("typing_ticket")
            .and_then(|v| v.as_str())
            .map(|s| s.to_string()),
        Err(_) => None,
    }
}

fn send_typing(
    client: &reqwest::blocking::Client,
    session: &Session,
    user_id: &str,
    ticket: Option<&str>,
    typing: bool,
) {
    let mut body = json!({
        "ilink_user_id": user_id,
        "status": if typing { 1 } else { 2 },
        "base_info": base_info(),
    });
    if let Some(t) = ticket {
        body["typing_ticket"] = Value::String(t.to_string());
    }
    let _ = post_bot(
        client,
        session,
        "/ilink/bot/sendtyping",
        &body,
        Duration::from_secs(10),
    );
}

fn build_typing_body(user_id: &str, ticket: Option<&str>, typing: bool) -> Value {
    let mut body = json!({
        "ilink_user_id": user_id,
        "status": if typing { 1 } else { 2 },
        "base_info": base_info(),
    });
    if let Some(t) = ticket {
        body["typing_ticket"] = Value::String(t.to_string());
    }
    body
}

/// Ask the configured responder command for Luna's reply text.
///
/// Protocol: the command is run via `sh -c <cmd>` with one JSON object
/// on stdin (`message_id`, `from_user_id`, `text`, `received_at`);
/// the reply is the command's stdout, trimmed. The context_token is
/// NEVER passed to the responder — the daemon keeps it and attaches
/// it to sendMessage itself. Returns Ok(None) when no responder is
/// configured, or when the responder produced no usable reply.
/// Cap on how much responder output is kept (stdout/stderr each).
/// The drain threads keep reading past the cap (and discarding) so a
/// chatty responder can never block on a full pipe.
const RESPONDER_OUTPUT_CAP: usize = 1024 * 1024;

/// Drain a pipe on its own thread, keeping at most
/// RESPONDER_OUTPUT_CAP bytes. Returns the buffer plus the thread
/// handle; the thread ends when the pipe hits EOF (child exit).
type DrainHandle = (Arc<Mutex<Vec<u8>>>, std::thread::JoinHandle<()>);

fn drain_limited<R: Read + Send + 'static>(mut r: R) -> DrainHandle {
    let buf = Arc::new(Mutex::new(Vec::new()));
    let buf2 = Arc::clone(&buf);
    let h = std::thread::spawn(move || {
        let mut chunk = [0u8; 8192];
        loop {
            match r.read(&mut chunk) {
                Ok(0) => break,
                Ok(n) => {
                    let mut b = buf2.lock().unwrap();
                    if b.len() < RESPONDER_OUTPUT_CAP {
                        let room = RESPONDER_OUTPUT_CAP - b.len();
                        b.extend_from_slice(&chunk[..n.min(room)]);
                    }
                    // Past the cap: keep reading (and discarding) so
                    // the child never blocks on a full pipe.
                }
                Err(_) => break,
            }
        }
    });
    (buf, h)
}

/// Wait briefly for a drain thread to hit EOF, then return whatever
/// it collected. The wait is bounded (2 s): if a grandchild inherited
/// the pipe, the drain may never hit EOF, and the reply must not hang
/// on it — the snapshot is what the responder itself printed. A
/// still-running drain keeps going in the background (capped buffer).
fn finish_drain(drain: Option<DrainHandle>) -> Vec<u8> {
    let Some((buf, h)) = drain else {
        return Vec::new();
    };
    let deadline = std::time::Instant::now() + Duration::from_millis(2000);
    while !h.is_finished() && std::time::Instant::now() < deadline {
        std::thread::sleep(Duration::from_millis(10));
    }
    if h.is_finished() {
        let _ = h.join();
    }
    buf.lock().unwrap().clone()
}

fn call_responder(
    cmd: &str,
    message_id: &Value,
    from_user_id: &str,
    text: &str,
    received_at: &str,
    timeout_secs: u64,
) -> Result<Option<String>, String> {
    let input = json!({
        "message_id": message_id,
        "from_user_id": from_user_id,
        "text": text,
        "received_at": received_at,
    });
    let mut child = Command::new("sh")
        .arg("-c")
        .arg(cmd)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|e| format!("cannot start responder: {e}"))?;
    // stdin on its own thread: a long message could otherwise block
    // this thread on a full pipe while the child waits for us.
    if let Some(mut stdin) = child.stdin.take() {
        let payload = serde_json::to_string(&input).unwrap();
        std::thread::spawn(move || {
            let _ = stdin.write_all(payload.as_bytes());
            // stdin is dropped here, closing the pipe.
        });
    }
    // L3: drain stdout/stderr on reader threads WHILE waiting. The
    // old code only read after the child exited, so a responder
    // printing past the 64 KB pipe buffer deadlocked until the
    // 120 s timeout killed it.
    let stdout_drain = child.stdout.take().map(drain_limited);
    let stderr_drain = child.stderr.take().map(drain_limited);
    let deadline = std::time::Instant::now() + Duration::from_secs(timeout_secs.max(1));
    loop {
        match child.try_wait() {
            Ok(Some(status)) => {
                let out = String::from_utf8_lossy(&finish_drain(stdout_drain)).into_owned();
                if !status.success() {
                    let err = String::from_utf8_lossy(&finish_drain(stderr_drain)).into_owned();
                    return Err(format!(
                        "responder exited {}: {}",
                        status,
                        err.trim().chars().take(200).collect::<String>()
                    ));
                }
                let _ = finish_drain(stderr_drain);
                let reply = out.trim().to_string();
                if reply.is_empty() {
                    return Ok(None);
                }
                return Ok(Some(reply));
            }
            Ok(None) => {
                if std::time::Instant::now() > deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    let _ = finish_drain(stdout_drain);
                    let _ = finish_drain(stderr_drain);
                    return Err(format!(
                        "responder timed out after {timeout_secs}s; no reply sent"
                    ));
                }
                std::thread::sleep(Duration::from_millis(200));
            }
            Err(e) => return Err(format!("responder wait failed: {e}")),
        }
    }
}

/// Backoff for a failed poll: 2 s normally, 30 s after 3 consecutive
/// failures, ±25% jitter. See the constants above.
fn backoff_secs(failures: u32) -> u64 {
    let base = if failures >= BACKOFF_AFTER_FAILURES {
        BACKOFF_DELAY_SECS
    } else {
        RETRY_DELAY_SECS
    } as f64;
    let jitter: f64 = rand::rng().random_range(0.75..1.25);
    ((base * jitter).round() as u64).max(1)
}

/// Exclusive single-poller lock (see `cmd_serve`). Returns the open
/// file; dropping it releases the lock.
fn acquire_serve_lock() -> Result<File, String> {
    use fs2::FileExt;
    let path = base_dir().join("serve.lock");
    let f = OpenOptions::new()
        .create(true)
        .truncate(false)
        .write(true)
        .open(&path)
        .map_err(|e| format!("cannot open {path:?}: {e}"))?;
    f.try_lock_exclusive().map_err(|_| {
        "another serve/daemon process is already running (serve.lock is held). iLink allows only ONE getUpdates poller — stop the other process first instead of running two".to_string()
    })?;
    Ok(f)
}

/// Append one record to inbox.jsonl and fsync it (H3: before the
/// cursor/seen commit below — if the line were only in the page cache
/// when the VM is replaced, the message would be lost while the
/// cursor had moved past it). Step 6: the caller inserts into `seen`
/// and advances the cursor ONLY when this returns Ok; on Err the
/// message is neither deduped nor cursor-skipped, so the next poll
/// re-delivers it instead of losing it permanently. (If the write
/// landed but fsync failed, re-delivery may duplicate the inbox line;
/// at-least-once + send idempotency beats silent loss.)
fn append_inbox_record(record: &Value) -> Result<(), String> {
    let mut f = OpenOptions::new()
        .create(true)
        .append(true)
        .open(inbox_file())
        .map_err(|e| format!("cannot append inbox: {e}"))?;
    writeln!(f, "{}", serde_json::to_string(record).unwrap())
        .map_err(|e| format!("cannot append inbox: {e}"))?;
    f.sync_all()
        .map_err(|e| format!("cannot fsync inbox: {e}"))?;
    if let Some(parent) = inbox_file().parent() {
        fsync_dir(parent);
    }
    Ok(())
}

fn cmd_serve(args: &ServeArgs) -> i32 {
    let mut session = match load_session() {
        Ok(Some(s)) => s,
        Ok(None) => {
            log("ERROR: not logged in (no session file). Run `login` first.");
            return 1;
        }
        Err(e) => {
            log(&format!("ERROR: {e}"));
            return 1;
        }
    };
    // Single-poller exclusivity (ilink-hub lesson): iLink allows only
    // ONE process polling getUpdates; a second poller steals the
    // stream and the loser silently stops receiving. The lock file is
    // held for the whole serve run and released automatically if this
    // process dies, so a stale lock cannot strand the bridge.
    let _serve_lock = match acquire_serve_lock() {
        Ok(f) => f,
        Err(e) => {
            log(&format!("ERROR: {e}"));
            return 1;
        }
    };
    let client = http_client();
    // Send IPC: replies from the Python senders go through this
    // process (same connection pool as getUpdates) instead of a
    // fresh `send` process + fresh TLS connection per reply.
    spawn_send_ipc(client.clone());
    let mut seen = load_seen();
    let stop = Arc::new(AtomicBool::new(false));
    {
        let stop2 = stop.clone();
        let _ = ctrlc::set_handler(move || {
            stop2.store(true, Ordering::SeqCst);
        });
    }
    let daemon = args.daemon;
    let responder: Option<String> = args
        .responder
        .clone()
        .or_else(|| std::env::var("WECHAT_BRIDGE_RESPONDER").ok())
        .filter(|s| !s.trim().is_empty());
    if daemon {
        match &responder {
            Some(_) => log(
                "daemon mode: responder configured — replies are generated by the responder (Luna) and sent in this same loop.",
            ),
            None => log(
                "daemon mode: NO responder configured — messages are logged only, no replies will be sent. Set --responder or WECHAT_BRIDGE_RESPONDER.",
            ),
        }
    }

    // Step 7: restart-loop throttle (long-running serve only). The
    // supervisor may restart a dying listener; if starts come too
    // fast, delay polling with capped exponential backoff instead of
    // a tight restart loop. See restart_delay_secs.
    if !args.once && args.max_polls == 0 {
        let delay = record_serve_start_and_delay();
        if delay > 0 {
            log(&format!(
                "ALERT restart throttle: many serve starts in the last {}s — delaying first poll by {delay}s (cap {}s). Check login/token if this repeats.",
                RESTART_WINDOW_SECS, RESTART_MAX_DELAY_SECS
            ));
            write_last_poll("restart_throttled", 0, 0, Some(now_unix() + delay));
            sleep_interruptible(&stop, Duration::from_secs(delay));
            if stop.load(Ordering::SeqCst) {
                log("serve stopped during restart-throttle delay.");
                return 0;
            }
        }
    }
    notify(&client, &session, true);
    log(&format!(
        "serve started: long-polling getUpdates (once={}, max_polls={}, daemon={})",
        args.once, args.max_polls, daemon
    ));
    let mut polls: usize = 0;
    let mut failures: u32 = 0;
    let mut timeout_ms = GETUPDATES_TIMEOUT_MS;
    let mut exit_code = 0;
    loop {
        if stop.load(Ordering::SeqCst) {
            break;
        }
        if args.max_polls > 0 && polls >= args.max_polls {
            break;
        }
        let body = json!({"get_updates_buf": session.get_updates_buf, "base_info": base_info()});
        let resp = match post_bot(
            &client,
            &session,
            "/ilink/bot/getupdates",
            &body,
            Duration::from_millis(timeout_ms + 15_000),
        ) {
            Ok(r) => r,
            Err(HttpError::Timeout(e)) => {
                // Client-side timeout is an empty poll, not a failure
                // (weixin-agent `get_updates`: timeout returns ret 0
                // with the same cursor). Re-poll immediately, no
                // backoff — otherwise a slow server would add up to
                // a minute of dead time to every reply.
                log(&format!(
                    "getUpdates client timeout ({e}); treating as empty poll."
                ));
                polls += 1;
                failures = 0;
                write_last_poll("timeout_empty", polls, 0, None);
                if args.once {
                    break;
                }
                continue;
            }
            Err(HttpError::Auth(code, e)) => {
                // The server rejected the session/token. Retrying is
                // pointless — stop and tell the operator to re-scan.
                log(&format!(
                    "ERROR: getUpdates rejected the session (HTTP {code}: {e}). Token invalid — stop here and re-run login to bind again."
                ));
                write_last_poll("auth_failed", polls + 1, failures + 1, None);
                exit_code = 1;
                break;
            }
            Err(e) => {
                failures += 1;
                let wait = backoff_secs(failures);
                log(&format!(
                    "getUpdates error ({e}); backoff {wait}s (failure {failures})"
                ));
                write_last_poll("error", polls + 1, failures, None);
                sleep_interruptible(&stop, Duration::from_secs(wait));
                polls += 1;
                if daemon && failures >= MAX_CONSECUTIVE_FAILURES_DAEMON {
                    log(&format!(
                        "ERROR: {failures} consecutive getUpdates failures in daemon mode — stopping instead of retrying forever. Check login/token, then restart."
                    ));
                    exit_code = 1;
                    break;
                }
                if args.once {
                    break;
                }
                continue;
            }
        };
        polls += 1;
        failures = 0;
        let ret = resp.get("ret").and_then(|v| v.as_i64());
        let errcode = resp.get("errcode").and_then(|v| v.as_i64());
        if ret == Some(-14) || errcode == Some(-14) {
            // -14 means the TOKEN is stale (weixin-agent
            // `STALE_TOKEN_ERRCODE`). Only the long-poll pauses for
            // 1 hour; outbound sends are unaffected by the pause
            // (nothing is polled during it, so no sends are attempted).
            // Step 7: the log line MUST contain "Token invalid" so the
            // watcher/self_heal login alert fires (previously -14 was
            // silent: listener alive, heartbeats fresh, no messages
            // for an hour, nobody alerted). The heartbeat records the
            // pause end; the login-alert mark auto-clears on the
            // first healthy poll after the pause.
            log(
                "ALERT Token invalid (ret/errcode -14: token stale) — pausing long-poll for 1 hour per protocol; messages will not arrive during the pause. Re-run login to bind again if this persists.",
            );
            write_last_poll(
                "stale_token_pause",
                polls,
                failures,
                Some(now_unix() + PAUSE_SECONDS),
            );
            if args.once {
                break;
            }
            sleep_interruptible(&stop, Duration::from_secs(PAUSE_SECONDS));
            continue;
        }
        if let Some(r) = ret
            && r != 0
        {
            failures += 1;
            let wait = backoff_secs(failures);
            log(&format!(
                "getUpdates ret={r} errcode={errcode:?} errmsg={:?}; backoff {wait}s",
                resp.get("errmsg")
            ));
            write_last_poll("ret_error", polls, failures, None);
            sleep_interruptible(&stop, Duration::from_secs(wait));
            if daemon && failures >= MAX_CONSECUTIVE_FAILURES_DAEMON {
                log(
                    "ERROR: too many consecutive getUpdates failures in daemon mode — stopping. Check login/token, then restart.",
                );
                exit_code = 1;
                break;
            }
            if args.once {
                break;
            }
            continue;
        }
        // Step 7: healthy poll (ret 0/absent). Heartbeat + re-arm the
        // login alert by clearing its mark.
        clear_login_alert_mark();
        write_last_poll("ok", polls, 0, None);
        let new_buf = resp
            .get("get_updates_buf")
            .and_then(|v| v.as_str())
            .unwrap_or("");
        if let Some(ms) = resp.get("longpolling_timeout_ms").and_then(|v| v.as_u64())
            && ms > 0
        {
            timeout_ms = ms;
        }
        let mut new_msgs = 0;
        // Step 6: set when any inbox append in this poll fails; the
        // cursor then does NOT advance, so the server re-delivers.
        let mut inbox_append_failed = false;
        if let Some(msgs) = resp.get("msgs").and_then(|v| v.as_array()) {
            for msg in msgs {
                let from = msg
                    .get("from_user_id")
                    .and_then(|v| v.as_str())
                    .unwrap_or("");
                let mid = msg.get("message_id").cloned().unwrap_or(Value::Null);
                let key = format!("{from}:{mid}");
                if seen.contains_key(&key) {
                    continue;
                }
                let text = extract_text(msg);
                let received_at = now_iso();
                let record = json!({
                    "received_at": received_at,
                    "account": session.ilink_bot_id,
                    "message": msg,
                    "text": text,
                    "item_types": msg.get("item_list").and_then(|v| v.as_array()).map(|arr| arr.iter().map(|it| it.get("type").cloned().unwrap_or(Value::Null)).collect::<Vec<_>>()).unwrap_or_default(),
                });
                // Step 6: seen-insert ONLY after the inbox append
                // succeeds. Previously the insert happened first, so
                // a failed append still deduped the message and the
                // cursor moved past it — permanently lost.
                if let Err(e) = append_inbox_record(&record) {
                    log(&format!(
                        "ERROR: {e} — message NOT marked seen and cursor will not advance; it will be re-delivered on the next poll."
                    ));
                    inbox_append_failed = true;
                    continue;
                }
                seen.insert(key.clone(), now_unix());
                new_msgs += 1;
                // Daemon mode: reply in this same loop, immediately.
                if daemon {
                    // H1: only ever reply to the bound sender
                    // (session.ilink_user_id). A message from anyone
                    // else — a stranger, or a group message — is
                    // logged to the inbox and nothing more. The
                    // sender id is never written to the log.
                    let bound_sender = session.ilink_user_id.as_deref().unwrap_or("");
                    if from != bound_sender {
                        log(
                            "daemon: message is not from the bound sender; logged only, no reply sent.",
                        );
                    } else if let Some(text) = text {
                        match &responder {
                            None => {
                                log(
                                    "daemon: no responder configured; message logged, no reply sent.",
                                );
                            }
                            Some(cmd) => {
                                let ctx = msg
                                    .get("context_token")
                                    .and_then(|v| v.as_str())
                                    .unwrap_or("");
                                // Typing indicator while Luna thinks
                                // (weixin-agent sendTyping): best-effort,
                                // never blocks the reply.
                                let ticket = if args.no_typing {
                                    None
                                } else {
                                    let t = get_typing_ticket(&client, &session, from, Some(ctx));
                                    send_typing(&client, &session, from, t.as_deref(), true);
                                    t
                                };
                                let reply_result = call_responder(
                                    cmd,
                                    &mid,
                                    from,
                                    &text,
                                    &received_at,
                                    args.responder_timeout,
                                );
                                if !args.no_typing {
                                    send_typing(&client, &session, from, ticket.as_deref(), false);
                                }
                                match reply_result {
                                    Ok(Some(reply)) => {
                                        let reply = if args.no_markdown_filter {
                                            reply
                                        } else {
                                            filter_markdown(&reply)
                                        };
                                        match do_send(
                                            &client,
                                            &session,
                                            from,
                                            &reply,
                                            Some(ctx),
                                            Some(&key),
                                        ) {
                                            Ok(_) => {
                                                log("daemon: reply sent (sendMessage OK).");
                                                if let Err(e) = append_replied(&mid, &reply) {
                                                    log(&format!(
                                                        "WARNING: reply sent but could not log to replied.jsonl: {e}"
                                                    ));
                                                }
                                            }
                                            Err(e) => {
                                                log(&format!(
                                                    "ERROR: daemon sendMessage failed: {e} — message stays unreplied in replied.jsonl; the hook path can still answer it."
                                                ));
                                            }
                                        }
                                    }
                                    Ok(None) => {
                                        log("daemon: responder returned no reply; nothing sent.");
                                    }
                                    Err(e) => {
                                        log(&format!(
                                            "ERROR: daemon responder failed: {e} — message stays unreplied; the hook path can still answer it."
                                        ));
                                    }
                                }
                            }
                        }
                    } else {
                        log(
                            "daemon: non-text message logged only (media is handled by the media pipeline, not the daemon).",
                        );
                    }
                }
            }
        }
        // Cursor commit order (kubecode ADR §6): the cursor advances
        // only after the messages in this poll have been processed
        // (inbox write + daemon reply attempt above). A crash
        // mid-poll therefore re-delivers on restart (at-least-once);
        // the seen set dedupes. Step 6: if any inbox append failed,
        // the cursor stays put so the failed message is re-delivered
        // (already-appended ones dedupe via seen).
        if !new_buf.is_empty() && !inbox_append_failed {
            session.get_updates_buf = new_buf.to_string();
        }
        if new_msgs > 0 || (!new_buf.is_empty() && !inbox_append_failed) {
            if let Err(e) = save_session(&mut session) {
                log(&format!("WARNING: cannot save session: {e}"));
            }
            if let Err(e) = save_seen(&seen) {
                log(&format!("WARNING: cannot save seen: {e}"));
            }
        }
        if new_msgs > 0 {
            log(&format!(
                "poll {polls}: {new_msgs} new message(s) -> inbox.jsonl"
            ));
        }
        if args.once {
            break;
        }
    }
    if let Err(e) = save_session(&mut session) {
        log(&format!("WARNING: cannot save session on stop: {e}"));
    }
    if let Err(e) = save_seen(&seen) {
        log(&format!("WARNING: cannot save seen on stop: {e}"));
    }
    notify(&client, &session, false);
    log("serve stopped; cursor saved.");
    exit_code
}

fn sleep_interruptible(stop: &Arc<AtomicBool>, dur: Duration) {
    let end = std::time::Instant::now() + dur;
    loop {
        if stop.load(Ordering::SeqCst) {
            break;
        }
        let remaining = end.saturating_duration_since(std::time::Instant::now());
        if remaining.is_zero() {
            break;
        }
        std::thread::sleep(remaining.min(Duration::from_millis(200)));
    }
}

// ---------------------------------------------------------------------------
// send — one text message
// ---------------------------------------------------------------------------

/// Read the context token from stdin (first line, trimmed). Used by
/// `--context-token-stdin` and by `--context-token -`: passing the
/// token on the command line exposes it in `ps`, stdin does not
/// (M1). An empty stdin means "no token", exactly like omitting the
/// flag. The token value is never logged.
fn read_context_token_stdin() -> Result<Option<String>, String> {
    let mut buf = String::new();
    std::io::stdin()
        .read_to_string(&mut buf)
        .map_err(|e| format!("cannot read context token from stdin: {e}"))?;
    Ok(parse_context_token_stdin(&buf))
}

/// Pure part of the stdin token read, for testing: first line,
/// trimmed; empty (or whitespace-only) input means "no token".
fn parse_context_token_stdin(buf: &str) -> Option<String> {
    let tok = buf.lines().next().unwrap_or("").trim();
    if tok.is_empty() {
        None
    } else {
        Some(tok.to_string())
    }
}


// ---------------------------------------------------------------------------
// Send IPC — Python senders reuse this process's connection pool
// (Bruce approved 2026-12-12: avoid a new connection per reply)
//
// `serve` listens on state/send.sock (0600, state/ is 0700). One JSON
// line per connection: {"to","text","context_token","progress_key"}
// -> one JSON line back: {"ok":true} | {"ok":false,"error":...}.
// The Python senders (bridge_common.run_rust_send) fall back to the
// one-shot `send` subprocess ONLY when connecting fails before any
// request bytes are written (listener not restarted yet / socket
// stale), so a possibly-sent reply is never resent by the fallback.
// Kill switch: WECHAT_SEND_IPC=0 (serve side) / same env (Python).
// Bound-sender gate is re-checked here against a freshly loaded
// session, on top of the Python-side gate. Text/token never logged.
// ---------------------------------------------------------------------------

fn send_socket_file() -> PathBuf {
    state_dir().join("send.sock")
}

const SEND_IPC_MAX_REQUEST_BYTES: usize = 4 * 1024 * 1024;

struct SendIpcRequest {
    to: String,
    text: String,
    context_token: Option<String>,
    progress_key: Option<String>,
}

/// Pure request validation (unit-tested): shape + bound-sender gate.
/// `bound` is session.ilink_user_id; missing bound refuses (fail
/// closed, same as the Python senders).
fn parse_send_ipc_request(
    v: &Value,
    bound: Option<&str>,
) -> Result<SendIpcRequest, String> {
    let to = v
        .get("to")
        .and_then(|x| x.as_str())
        .filter(|x| !x.is_empty())
        .ok_or("bad request: missing to")?;
    let text = v
        .get("text")
        .and_then(|x| x.as_str())
        .filter(|x| !x.is_empty())
        .ok_or("bad request: missing text")?;
    match bound {
        Some(b) if b == to => {}
        _ => return Err("refused: recipient is not the bound sender".into()),
    }
    let opt = |k: &str| {
        v.get(k)
            .and_then(|x| x.as_str())
            .map(str::trim)
            .filter(|x| !x.is_empty())
            .map(str::to_string)
    };
    Ok(SendIpcRequest {
        to: to.to_string(),
        text: text.to_string(),
        context_token: opt("context_token"),
        progress_key: opt("progress_key"),
    })
}

fn handle_send_ipc_conn(
    stream: UnixStream,
    client: &reqwest::blocking::Client,
    send_serial: &Mutex<()>,
) {
    let mut writer = match stream.try_clone() {
        Ok(w) => w,
        Err(_) => return,
    };
    let reply = |writer: &mut UnixStream, ok: bool, error: Option<&str>| {
        let mut body = json!({"ok": ok});
        if let Some(e) = error {
            body["error"] = json!(e);
        }
        let _ = writeln!(writer, "{body}");
        let _ = writer.flush();
    };
    // Bounded read: one line, hard cap, so a stuck/garbage client
    // cannot grow memory or hold the serial lock forever.
    let _ = stream.set_read_timeout(Some(Duration::from_secs(30)));
    let mut line = String::new();
    let read = BufReader::new(&stream)
        .take(SEND_IPC_MAX_REQUEST_BYTES as u64 + 1)
        .read_line(&mut line);
    if read.is_err() || line.len() > SEND_IPC_MAX_REQUEST_BYTES {
        reply(&mut writer, false, Some("bad request: unreadable/oversize"));
        return;
    }
    let value: Value = match serde_json::from_str(line.trim()) {
        Ok(v) => v,
        Err(_) => {
            reply(&mut writer, false, Some("bad request: not JSON"));
            return;
        }
    };
    // Fresh session per request: a rebind/token rotation is picked
    // up without restarting serve; the pool is keyed by host, so a
    // baseurl change just opens a connection to the new host.
    let session = match load_session() {
        Ok(Some(s)) => s,
        _ => {
            reply(&mut writer, false, Some("not logged in (no session)"));
            return;
        }
    };
    let req = match parse_send_ipc_request(&value, session.ilink_user_id.as_deref()) {
        Ok(r) => r,
        Err(e) => {
            log(&format!("send ipc: {e}"));
            reply(&mut writer, false, Some(&e));
            return;
        }
    };
    // Serialise sends (progress-file safety), matching the Python
    // send_lock the subprocess path already runs under.
    let _guard = send_serial.lock().unwrap_or_else(|e| e.into_inner());
    match do_send(
        client,
        &session,
        &req.to,
        &req.text,
        req.context_token.as_deref(),
        req.progress_key.as_deref(),
    ) {
        Ok(_) => {
            log("send ipc: sendMessage OK.");
            reply(&mut writer, true, None);
        }
        Err(e) => {
            let msg = e.message();
            log(&format!("send ipc: sendMessage failed: {msg}"));
            reply(&mut writer, false, Some(&msg));
        }
    }
}

fn spawn_send_ipc(client: reqwest::blocking::Client) {
    if std::env::var("WECHAT_SEND_IPC").as_deref() == Ok("0") {
        log("send ipc: disabled by WECHAT_SEND_IPC=0; Python senders use the send subprocess.");
        return;
    }
    let path = send_socket_file();
    if let Some(parent) = path.parent() {
        let _ = fs::create_dir_all(parent);
        let _ = fs::set_permissions(parent, fs::Permissions::from_mode(0o700));
    }
    // Safe to unlink: cmd_serve holds serve.lock, so no other serve
    // process owns this socket; a leftover file is from a dead one.
    let _ = fs::remove_file(&path);
    let listener = match UnixListener::bind(&path) {
        Ok(l) => l,
        Err(e) => {
            // Non-fatal: Python falls back to the send subprocess.
            log(&format!(
                "WARNING: send ipc socket bind failed ({e}); replies use the send subprocess."
            ));
            return;
        }
    };
    let _ = fs::set_permissions(&path, fs::Permissions::from_mode(0o600));
    log("send ipc: listening on state/send.sock (replies reuse the serve connection pool).");
    let send_serial = Arc::new(Mutex::new(()));
    std::thread::spawn(move || {
        for conn in listener.incoming() {
            match conn {
                Ok(stream) => {
                    let client = client.clone();
                    let send_serial = send_serial.clone();
                    std::thread::spawn(move || {
                        handle_send_ipc_conn(stream, &client, &send_serial)
                    });
                }
                Err(e) => {
                    log(&format!("WARNING: send ipc accept failed: {e}"));
                    std::thread::sleep(Duration::from_millis(200));
                }
            }
        }
    });
}

fn cmd_send(args: &SendArgs) -> i32 {
    let session = match load_session() {
        Ok(Some(s)) => s,
        Ok(None) => {
            log("ERROR: not logged in (no session file). Run `login` first.");
            return 1;
        }
        Err(e) => {
            log(&format!("ERROR: {e}"));
            return 1;
        }
    };
    let context_token: Option<String> =
        if args.context_token_stdin || args.context_token.as_deref() == Some("-") {
            match read_context_token_stdin() {
                Ok(t) => t,
                Err(e) => {
                    log(&format!("ERROR: {e}"));
                    return 1;
                }
            }
        } else {
            args.context_token.clone()
        };
    if context_token.is_none() {
        log(
            "WARNING: no context token given; sending without it (server may reject — pass back the inbound context_token via --context-token or --context-token-stdin).",
        );
    }
    let client = http_client();
    // Step 6: Python senders pass a deterministic --progress-key so a
    // retry of a >4000-char reply resumes chunking (H4) instead of
    // resending accepted chunks. Empty means no key.
    let progress_key = args
        .progress_key
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty());
    match do_send(
        &client,
        &session,
        &args.to,
        &args.text,
        context_token.as_deref(),
        progress_key,
    ) {
        Ok(resp) => {
            let ret = resp.get("ret").and_then(|v| v.as_i64());
            log(&format!("sendMessage OK (ret={ret:?})."));
            0
        }
        Err(e) => {
            log(&format!("ERROR: sendMessage failed: {e}"));
            if matches!(e, HttpError::Auth(_, _)) {
                log("Session rejected by the server; re-scan the QR to log in again.");
            }
            log(
                "Note: outside the 24-hour interaction window the server rejects replies (product limit, not in the protocol doc).",
            );
            1
        }
    }
}

// ---------------------------------------------------------------------------
// CLI
// ---------------------------------------------------------------------------

#[derive(Parser)]
#[command(
    name = "wechat-bridge-rs",
    version = BRIDGE_VERSION,
    about = "Muse (Luna) <-> WeChat ClawBot bridge (Rust port, no OpenClaw). See README.md before any real login."
)]
struct Cli {
    #[command(subcommand)]
    cmd: Commands,
}

#[derive(Subcommand)]
enum Commands {
    /// Fetch a bind QR and poll its status. Without --bind (trial):
    /// never displays the QR, never saves a session. With --bind
    /// (approved, BACKUP account only): writes qr.png, polls until
    /// confirmed, saves the session.
    Login(LoginArgs),
    /// Local-only login/cursor/inbox report.
    Status,
    /// Long-poll getUpdates into inbox.jsonl. With --daemon, also
    /// replies in the same loop via a responder command.
    Serve(ServeArgs),
    /// Send one text message.
    Send(SendArgs),
}

#[derive(clap::Args)]
struct LoginArgs {
    /// Validate request construction offline; no network.
    #[arg(long)]
    dry_run: bool,
    /// Real-bind mode: display the QR image and save the session on
    /// confirmed. BACKUP account only.
    #[arg(long)]
    bind: bool,
    /// How many 35 s status polls after fetching the QR (default 1).
    #[arg(long, default_value_t = 1)]
    polls: usize,
}

#[derive(clap::Args)]
struct ServeArgs {
    /// Do a single poll, then stop.
    #[arg(long)]
    once: bool,
    /// Stop after N polls (0 = run until stopped).
    #[arg(long, default_value_t = 0)]
    max_polls: usize,
    /// Single-process always-on mode: on each new text message, call
    /// the responder and send its reply in this same loop, instead of
    /// leaving the message for a hook/cron to answer.
    #[arg(long)]
    daemon: bool,
    /// Responder command (run via `sh -c`): stdin JSON
    /// {message_id, from_user_id, text, received_at}; stdout is the
    /// reply text. Falls back to $WECHAT_BRIDGE_RESPONDER.
    #[arg(long)]
    responder: Option<String>,
    /// Seconds to wait for the responder before giving up (default 120).
    #[arg(long, default_value_t = 120)]
    responder_timeout: u64,
    /// Disable the typing indicator in daemon mode (on by default).
    #[arg(long)]
    no_typing: bool,
    /// Disable the Markdown filter on daemon replies (on by default).
    #[arg(long)]
    no_markdown_filter: bool,
}

#[derive(clap::Args)]
struct SendArgs {
    /// Target user ID (to_user_id).
    #[arg(long)]
    to: String,
    /// Message text.
    #[arg(long)]
    text: String,
    /// Inbound context_token to reply in-session.
    /// NOTE: passing it here exposes it in `ps`; prefer
    /// --context-token-stdin. The value "-" also means "read it from
    /// stdin".
    #[arg(long)]
    context_token: Option<String>,
    /// Read the context token from stdin (first line, trimmed)
    /// instead of argv, so it never appears in `ps` (M1).
    /// Conflicts with --context-token.
    #[arg(long, conflicts_with = "context_token")]
    context_token_stdin: bool,
    /// Chunk-resume key for this reply (step 6): retries with the
    /// same key skip chunks already accepted by the server
    /// (state/send_progress.json). The Python senders derive it
    /// deterministically from message_id + reply-text hash; it
    /// contains no secret.
    #[arg(long)]
    progress_key: Option<String>,
}

fn main() {
    let cli = Cli::parse();
    let code = match &cli.cmd {
        Commands::Login(args) => cmd_login(args),
        Commands::Status => cmd_status(),
        Commands::Serve(args) => cmd_serve(args),
        Commands::Send(args) => cmd_send(args),
    };
    std::process::exit(code);
}

// ---------------------------------------------------------------------------
// Unit tests (offline)
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;


    #[test]
    fn send_ipc_request_validation() {
        let ok = json!({"to": "u@im.wechat", "text": "hi",
                        "context_token": "CTX", "progress_key": "reply:1:abc"});
        let r = parse_send_ipc_request(&ok, Some("u@im.wechat")).unwrap();
        assert_eq!(r.to, "u@im.wechat");
        assert_eq!(r.context_token.as_deref(), Some("CTX"));
        assert_eq!(r.progress_key.as_deref(), Some("reply:1:abc"));
        // Bound-sender gate: wrong recipient and missing bound refuse.
        assert!(parse_send_ipc_request(&ok, Some("other@im.wechat")).is_err());
        assert!(parse_send_ipc_request(&ok, None).is_err());
        // Shape: missing/empty to or text refuse; empty optionals -> None.
        assert!(parse_send_ipc_request(&json!({"text": "hi"}), Some("u")).is_err());
        assert!(parse_send_ipc_request(
            &json!({"to": "u", "text": ""}), Some("u")).is_err());
        let r = parse_send_ipc_request(
            &json!({"to": "u", "text": "hi", "context_token": "  "}),
            Some("u")).unwrap();
        assert!(r.context_token.is_none() && r.progress_key.is_none());
    }

    #[test]
    fn version_encoding() {
        assert_eq!(client_version_decimal("3.0.1").unwrap(), 196_609);
        assert_eq!(
            client_version_decimal("3.0.1/muse-weixin-bridge-rs-0.1.0").unwrap(),
            196_609
        );
        assert!(parse_channel_version("not-a-version").is_err());
        let (ma, mi, pa, suf) = parse_channel_version(CHANNEL_VERSION).unwrap();
        assert_eq!((ma, mi, pa), (3, 0, 1));
        assert_eq!(suf, format!("muse-weixin-bridge-rs-{BRIDGE_VERSION}"));
    }

    #[test]
    fn uin_is_base64_of_decimal_u32() {
        let uin = new_uin_b64();
        let dec = String::from_utf8(
            base64::engine::general_purpose::STANDARD
                .decode(&uin)
                .unwrap(),
        )
        .unwrap();
        let n: u64 = dec.parse().unwrap();
        assert!(n <= u32::MAX as u64);
    }

    #[test]
    fn redact_masks_sensitive_keys() {
        let v = json!({"bot_token": "secret", "qrcode": "abc", "ok": 1,
                       "nested": {"context_token": "t", "qrcode_img_content": "x"}});
        let r = redact(&v);
        assert_eq!(r["bot_token"], "<redacted>");
        assert_eq!(r["qrcode"], "<redacted>");
        assert_eq!(r["ok"], 1);
        // context_token is not in SENSITIVE_KEYS (it is per-message, not a
        // stored credential); qrcode_img_content is masked.
        assert_eq!(r["nested"]["qrcode_img_content"], "<redacted>");
    }

    #[test]
    fn safe_url_redacts_qrcode() {
        let u = safe_url("https://example.com/ilink/bot/get_qrcode_status?qrcode=abc123&x=1");
        assert!(!u.contains("abc123"));
        assert!(u.contains("qrcode=<redacted>"));
        assert!(u.contains("x=1"));
    }

    #[test]
    fn send_body_shape() {
        let b = build_send_body("user1", "hi", Some("tok"));
        assert_eq!(b["msg"]["from_user_id"], "");
        assert_eq!(b["msg"]["to_user_id"], "user1");
        assert_eq!(b["msg"]["message_type"], 2);
        assert_eq!(b["msg"]["message_state"], 2);
        assert_eq!(b["msg"]["context_token"], "tok");
        assert_eq!(
            b["msg"]["item_list"],
            json!([{"type": 1, "text_item": {"text": "hi"}}])
        );
        assert_eq!(b["msg"]["client_id"].as_str().unwrap().len(), 32);
        let b2 = build_send_body("user1", "hi", None);
        assert!(b2["msg"].get("context_token").is_none());
    }

    #[test]
    fn extract_text_kinds() {
        let text_msg = json!({"item_list": [{"type": 1, "text_item": {"text": "你好"}}]});
        assert_eq!(extract_text(&text_msg).as_deref(), Some("你好"));
        let voice_msg = json!({"item_list": [{"type": 3, "voice_item": {"text": "hello"}}]});
        assert_eq!(
            extract_text(&voice_msg).as_deref(),
            Some("[voice transcription] hello")
        );
        let media_msg = json!({"item_list": [{"type": 2}]});
        assert_eq!(extract_text(&media_msg), None);
    }

    #[test]
    fn now_iso_format() {
        let s = now_iso();
        assert_eq!(s.len(), 25);
        assert!(s.ends_with("+00:00"));
        assert_eq!(&s[10..11], "T");
    }

    #[test]
    fn text_chunking() {
        assert_eq!(split_text_chunks("", TEXT_CHUNK_LIMIT), vec![String::new()]);
        let s = "a".repeat(9000);
        let c = split_text_chunks(&s, TEXT_CHUNK_LIMIT);
        assert_eq!(c.len(), 3);
        assert!(c.iter().all(|x| x.chars().count() <= TEXT_CHUNK_LIMIT));
        assert_eq!(c.join(""), s);
        // Multi-byte chars count as chars, not bytes.
        let s2 = "你".repeat(5000);
        let c2 = split_text_chunks(&s2, TEXT_CHUNK_LIMIT);
        assert_eq!(c2.len(), 2);
        assert_eq!(c2.join(""), s2);
    }

    #[test]
    fn markdown_filter_matches_reference_example() {
        assert_eq!(
            filter_markdown("**粗体** *中文斜体* ![img](url)"),
            "**粗体** 中文斜体 "
        );
        assert_eq!(
            filter_markdown("[点这里](https://example.com)看看"),
            "点这里看看"
        );
        assert_eq!(filter_markdown("# 标题\n正文 `代码`"), "标题\n正文 代码");
    }

    #[test]
    fn markdown_filter_strips_heading_without_space() {
        // L9: '#' is stripped even with no space after it.
        assert_eq!(filter_markdown("##无空格"), "无空格");
        assert_eq!(filter_markdown("###三个#号"), "三个#号");
        assert_eq!(filter_markdown("#有空格"), "有空格");
        assert_eq!(
            filter_markdown("##无空格\n# 有空格\n正文"),
            "无空格\n有空格\n正文"
        );
        // A '#' mid-line is not a heading marker.
        assert_eq!(filter_markdown("价格 #1 便宜"), "价格 #1 便宜");
    }

    #[test]
    fn seen_parse_migrates_plain_list() {
        // L2: the old format (plain list) migrates to timestamped records.
        let m = parse_seen(r#"["a:1","b:2"]"#);
        assert_eq!(m.len(), 2);
        assert!(m.contains_key("a:1"));
        assert!(m.contains_key("b:2"));
        // Timestamps are stamped with "now" (within a few seconds).
        let now = now_unix();
        assert!(m.values().all(|&t| t <= now && t + 5 >= now));
        // The new object format round-trips exactly.
        let m2 = parse_seen(r#"{"a:1":1000,"b:2":2000}"#);
        assert_eq!(m2["a:1"], 1000);
        assert_eq!(m2["b:2"], 2000);
        // Garbage means "nothing seen", not a crash.
        assert!(parse_seen("not json").is_empty());
    }

    #[test]
    fn seen_truncation_keeps_most_recent_by_time() {
        // L2: truncation is by timestamp, not by lexicographic key order.
        // Keys are deliberately ordered so that lexicographic order is
        // the OPPOSITE of time order: the oldest records have the
        // "largest" keys.
        let mut seen: HashMap<String, u64> = HashMap::new();
        for i in 0..(MAX_SEEN_IDS + 2) {
            // Newest records get the smallest keys ("a00000"...)
            // and the oldest get the largest ("z99999"...): a
            // lexicographic truncation would keep the wrong end.
            let key = format!("{}{:05}", if i < 2 { 'z' } else { 'a' }, i);
            seen.insert(key, 1000 + i as u64);
        }
        let sorted = seen_records_sorted(&seen);
        assert_eq!(sorted.len(), MAX_SEEN_IDS + 2);
        let skip = sorted.len() - MAX_SEEN_IDS;
        let kept: Vec<&String> = sorted[skip..].iter().map(|(k, _)| *k).collect();
        assert_eq!(kept.len(), MAX_SEEN_IDS);
        // The two oldest records (timestamps 1000, 1001) are dropped,
        // even though their keys sort last.
        assert!(!kept.iter().any(|k| k.starts_with('z')));
        // The newest record is kept.
        assert!(kept.iter().any(|k| k.as_str() == "a10001"));
    }

    #[test]
    fn context_token_stdin_parsing() {
        // M1: first line, trimmed; empty means "no token".
        assert_eq!(
            parse_context_token_stdin("CTX-ABC\n"),
            Some("CTX-ABC".to_string())
        );
        assert_eq!(
            parse_context_token_stdin("  CTX-ABC  \nsecond line\n"),
            Some("CTX-ABC".to_string())
        );
        assert_eq!(parse_context_token_stdin(""), None);
        assert_eq!(parse_context_token_stdin("\n"), None);
        assert_eq!(parse_context_token_stdin("   \n"), None);
    }

    #[test]
    fn send_progress_round_trip_and_resume() {
        // H4: progress is recorded persistently and a retry resumes
        // after the recorded chunks.
        let dir = std::env::temp_dir().join(format!("wb-rs-test-progress-{}", std::process::id()));
        let _ = fs::create_dir_all(&dir);
        let path = dir.join("send_progress.json");
        let mut map = load_send_progress_from(&path);
        assert!(map.is_empty());
        map.insert(
            "sender:123".to_string(),
            SendProgress {
                chunks_total: 3,
                chunks_sent: 1,
            },
        );
        save_send_progress_to(&path, &map).unwrap();
        let back = load_send_progress_from(&path);
        assert_eq!(back["sender:123"].chunks_total, 3);
        assert_eq!(back["sender:123"].chunks_sent, 1);
        // Resume skips the recorded chunk; a stale record can never
        // skip past the end.
        assert_eq!(resume_start(3, 1), 1);
        assert_eq!(resume_start(3, 0), 0);
        assert_eq!(resume_start(3, 99), 3);
        assert_eq!(resume_start(1, 1), 1);
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn send_response_validation() {
        assert!(validate_send_response("").is_ok());
        assert!(validate_send_response("   ").is_ok());
        assert!(validate_send_response(r#"{"message_id":123}"#).is_ok());
        assert!(validate_send_response(r#"{"ret":0}"#).is_ok());
        assert!(validate_send_response(r#"{"ret":-2,"errmsg":"prepare failed"}"#).is_err());
        assert!(validate_send_response(r#"{"ret":-14,"errmsg":"stale"}"#).is_err());
        assert!(validate_send_response("not json").is_err());
    }

    #[test]
    fn backoff_model() {
        // 2 s normally, 30 s after 3 consecutive failures (±25% jitter).
        for _ in 0..20 {
            let w1 = backoff_secs(1);
            assert!((1..=3).contains(&w1), "w1={w1}");
            let w3 = backoff_secs(3);
            assert!((22..=38).contains(&w3), "w3={w3}");
        }
    }

    #[test]
    fn restart_throttle_delay() {
        // Step 7: first RESTART_FREE_STARTS starts in the window are
        // immediate; beyond that capped exponential backoff.
        assert_eq!(restart_delay_secs(1), 0);
        assert_eq!(restart_delay_secs(RESTART_FREE_STARTS), 0);
        assert_eq!(restart_delay_secs(RESTART_FREE_STARTS + 1), 30);
        assert_eq!(restart_delay_secs(RESTART_FREE_STARTS + 2), 60);
        assert_eq!(restart_delay_secs(RESTART_FREE_STARTS + 3), 120);
        assert_eq!(restart_delay_secs(RESTART_FREE_STARTS + 4), 240);
        assert_eq!(
            restart_delay_secs(RESTART_FREE_STARTS + 5),
            RESTART_MAX_DELAY_SECS
        );
        assert_eq!(restart_delay_secs(10_000), RESTART_MAX_DELAY_SECS);
    }

    #[test]
    fn last_poll_heartbeat_shape() {
        // Step 7: heartbeat carries status/timing only, no secrets.
        let v: Value =
            serde_json::from_str(&last_poll_json("stale_token_pause", 7, 0, Some(12345)))
                .unwrap();
        assert_eq!(v["status"], "stale_token_pause");
        assert_eq!(v["polls"], 7);
        assert_eq!(v["paused_until_unix"], 12345);
        assert!(v["ts_unix"].as_u64().unwrap() > 0);
        let ok: Value = serde_json::from_str(&last_poll_json("ok", 1, 0, None)).unwrap();
        assert_eq!(ok["status"], "ok");
        assert!(ok.get("paused_until_unix").is_none());
        for banned in ["bot_token", "context_token", "token"] {
            assert!(v.get(banned).is_none(), "heartbeat must not carry {banned}");
        }
    }

    #[test]
    fn typing_body_shape() {
        let b = build_typing_body("u1", Some("tick"), true);
        assert_eq!(b["ilink_user_id"], "u1");
        assert_eq!(b["status"], 1);
        assert_eq!(b["typing_ticket"], "tick");
        let b2 = build_typing_body("u1", None, false);
        assert_eq!(b2["status"], 2);
        assert!(b2.get("typing_ticket").is_none());
    }
}
