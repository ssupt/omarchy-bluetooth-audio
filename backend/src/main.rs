//! A single command owner for the Bluetooth panel. The shell keeps this
//! process alive independently of bar widgets on individual monitors.
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::collections::HashMap;
use std::ffi::CString;
use std::fs::{File, OpenOptions};
use std::os::fd::AsRawFd;
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::OpenOptionsExt;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::{Duration, Instant};
use tokio::io::{AsyncBufRead, AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
use tokio::process::Command;
use tokio::signal::unix::{SignalKind, signal};
use tokio::sync::{Mutex, Notify, Semaphore, mpsc, watch};

const MAX_FRAME: usize = 65_536;
const MAX_OUTPUT: usize = 131_072;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Request {
    version: u32,
    id: String,
    method: String,
    params: Value,
}

#[derive(Serialize)]
struct Failure {
    code: &'static str,
    message: String,
    outcome: &'static str,
}

impl Failure {
    fn rejected(code: &'static str, message: impl Into<String>) -> Self {
        Self {
            code,
            message: message.into(),
            outcome: "rejected",
        }
    }
    fn unknown(message: impl Into<String>) -> Self {
        Self {
            code: "unknown",
            message: message.into(),
            outcome: "unknown",
        }
    }
}

struct Service {
    scripts: PathBuf,
    active_action: Mutex<Option<(String, u32)>>,
    jobs: Mutex<HashMap<String, Job>>,
    cancel_notify: Notify,
    shutdown: watch::Receiver<bool>,
}

struct ServiceLock(File);

fn is_writable_dir(path: &Path) -> bool {
    if !path.is_dir() {
        return false;
    }
    let Ok(c_path) = CString::new(path.as_os_str().as_bytes()) else {
        return false;
    };
    unsafe { libc::access(c_path.as_ptr(), libc::W_OK | libc::X_OK) == 0 }
}

fn service_lock_path() -> PathBuf {
    let dir = std::env::var_os("XDG_RUNTIME_DIR")
        .filter(|value| !value.is_empty())
        .map(PathBuf::from)
        .filter(|path| is_writable_dir(path))
        .or_else(|| {
            std::env::var_os("XDG_STATE_HOME")
                .filter(|value| !value.is_empty())
                .map(PathBuf::from)
                .filter(|path| is_writable_dir(path))
        })
        .or_else(|| {
            std::env::var_os("HOME")
                .filter(|value| !value.is_empty())
                .map(|home| PathBuf::from(home).join(".cache"))
                .filter(|path| is_writable_dir(path))
        })
        .unwrap_or_else(|| PathBuf::from("/tmp"));
    let uid = unsafe { libc::geteuid() };
    dir.join(format!("omarchy-bluetooth-service-{uid}.lock"))
}

async fn acquire_mutation_lock(
    service: &Service,
    request_id: &str,
    deadline: Duration,
    shutdown: &mut watch::Receiver<bool>,
) -> Result<ServiceLock, Failure> {
    if *shutdown.borrow() {
        return Err(Failure::rejected(
            "cancelled",
            "Bluetooth service is shutting down",
        ));
    }
    if service
        .jobs
        .lock()
        .await
        .get(request_id)
        .is_some_and(|job| job.cancelled)
    {
        return Err(Failure::rejected(
            "cancelled",
            "Queued Bluetooth command was cancelled",
        ));
    }
    let path = service_lock_path();
    let file = OpenOptions::new()
        .create(true)
        .write(true)
        .truncate(false)
        .mode(0o600)
        .open(&path)
        .map_err(|error| {
            Failure::rejected(
                "unavailable",
                format!("Could not open Bluetooth service lock: {error}"),
            )
        })?;
    let started = Instant::now();
    loop {
        let notified = service.cancel_notify.notified();
        tokio::pin!(notified);
        if *shutdown.borrow() {
            return Err(Failure::rejected(
                "cancelled",
                "Bluetooth service is shutting down",
            ));
        }
        if service
            .jobs
            .lock()
            .await
            .get(request_id)
            .is_some_and(|job| job.cancelled)
        {
            return Err(Failure::rejected(
                "cancelled",
                "Queued Bluetooth command was cancelled",
            ));
        }
        let locked = unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) };
        if locked == 0 {
            return Ok(ServiceLock(file));
        }
        let error = std::io::Error::last_os_error();
        let raw = error.raw_os_error();
        if raw != Some(libc::EWOULDBLOCK) && raw != Some(libc::EAGAIN) && raw != Some(libc::EINTR) {
            return Err(Failure::rejected(
                "unavailable",
                format!("Could not lock Bluetooth service: {error}"),
            ));
        }
        let Some(remaining) = deadline.checked_sub(started.elapsed()) else {
            return Err(Failure::rejected(
                "timeout",
                "Another Bluetooth service operation is still finishing",
            ));
        };
        if remaining.is_zero() {
            return Err(Failure::rejected(
                "timeout",
                "Another Bluetooth service operation is still finishing",
            ));
        }
        tokio::select! {
            _ = tokio::time::sleep(remaining.min(Duration::from_millis(25))) => {}
            _ = &mut notified => {}
            changed = shutdown.changed() => {
                if changed.is_err() || *shutdown.borrow() {
                    return Err(Failure::rejected(
                        "cancelled",
                        "Bluetooth service is shutting down",
                    ));
                }
            }
        }
    }
}

struct Job {
    address: Option<String>,
    is_device_action: bool,
    admitted: Instant,
    deadline: Duration,
    running: bool,
    cancelled: bool,
}

fn mutation_deadline(method: &str) -> Option<Duration> {
    match method {
        "device.action" => Some(Duration::from_secs(50)),
        "device.property" | "policy.set" => Some(Duration::from_secs(8)),
        "profile.set" => Some(Duration::from_secs(40)),
        _ => None,
    }
}

fn reply(request: &Request, result: Result<Value, Failure>) -> Value {
    match result {
        Ok(result) => json!({"version":1,"id":request.id,"result":result}),
        Err(error) => json!({"version":1,"id":request.id,"error":error}),
    }
}

fn string<'a>(value: &'a Value, key: &str) -> Result<&'a str, Failure> {
    value
        .get(key)
        .and_then(Value::as_str)
        .ok_or_else(|| Failure::rejected("invalid_params", format!("Missing {key}")))
}

fn address(value: &str) -> bool {
    value.len() == 17
        && value.as_bytes().iter().enumerate().all(|(index, byte)| {
            if index % 3 == 2 {
                *byte == b':'
            } else {
                byte.is_ascii_hexdigit()
            }
        })
}

fn identifier(value: &str) -> bool {
    !value.is_empty() && value.len() <= 160 && !value.chars().any(char::is_control)
}

fn valid_device_path(value: &str) -> bool {
    let Some((adapter, suffix)) = value
        .strip_prefix("/org/bluez/hci")
        .and_then(|path| path.split_once("/dev_"))
    else {
        return false;
    };
    !adapter.is_empty()
        && adapter.len() <= 10
        && adapter.bytes().all(|byte| byte.is_ascii_digit())
        && suffix.len() == 17
        && suffix.as_bytes().iter().enumerate().all(|(index, byte)| {
            if index % 3 == 2 {
                *byte == b'_'
            } else {
                byte.is_ascii_hexdigit()
            }
        })
}

fn device_path(value: &str, device: &str) -> bool {
    let Some((_, suffix)) = value.split_once("/dev_") else {
        return false;
    };
    valid_device_path(value) && suffix.eq_ignore_ascii_case(&device.replace(':', "_"))
}

async fn read_frame<R: AsyncBufRead + Unpin>(
    reader: &mut R,
    frame: &mut Vec<u8>,
) -> std::io::Result<bool> {
    frame.clear();
    loop {
        let available = reader.fill_buf().await?;
        if available.is_empty() {
            return Ok(false);
        }
        let count = available
            .iter()
            .position(|byte| *byte == b'\n')
            .map_or(available.len(), |index| index + 1);
        let complete = available[count - 1] == b'\n';
        if frame.len() + count > MAX_FRAME {
            return Err(std::io::Error::new(
                std::io::ErrorKind::InvalidData,
                "Bluetooth request is too large",
            ));
        }
        frame.extend_from_slice(&available[..count]);
        reader.consume(count);
        if complete {
            return Ok(true);
        }
    }
}

impl Service {
    async fn script(
        &self,
        name: &str,
        args: &[&str],
        deadline: Duration,
        action: Option<(&str, &str)>,
        lock: Option<&ServiceLock>,
    ) -> Result<Value, Failure> {
        let mut shutdown = self.shutdown.clone();
        if *shutdown.borrow() {
            return Err(Failure::rejected(
                "cancelled",
                "Bluetooth service is shutting down",
            ));
        }
        let path = self.scripts.join(name);
        let parent_pid = unsafe { libc::getpid() };
        let lock_fd = lock.map(|lock| lock.0.as_raw_fd());
        let mut command = Command::new(&path);
        command
            .args(args)
            .process_group(0)
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .kill_on_drop(true);
        #[cfg(target_os = "linux")]
        unsafe {
            command.pre_exec(move || {
                if let Some(fd) = lock_fd {
                    // The duplicate keeps the same flock held through helper
                    // cleanup if the worker dies. Leave 7–9 to the scripts.
                    if libc::fcntl(fd, libc::F_DUPFD, 10) == -1 {
                        return Err(std::io::Error::last_os_error());
                    }
                }
                // Ensure helpers receive SIGTERM for BlueZ/audio cleanup even if
                // the service is abruptly SIGKILLed during shell Process teardown.
                if libc::prctl(
                    libc::PR_SET_PDEATHSIG,
                    libc::SIGTERM as libc::c_ulong,
                    0usize,
                    0usize,
                    0usize,
                ) != 0
                {
                    return Err(std::io::Error::last_os_error());
                }
                if libc::getppid() != parent_pid {
                    libc::_exit(128 + libc::SIGTERM);
                }
                Ok(())
            });
        }
        let mut child = command.spawn().map_err(|error| {
            Failure::rejected("unavailable", format!("Could not run {name}: {error}"))
        })?;
        let pid = child
            .id()
            .ok_or_else(|| Failure::unknown("Bluetooth helper has no process ID"))?;
        if let Some((request_id, address)) = action {
            *self.active_action.lock().await = Some((address.to_owned(), pid));
            if self
                .jobs
                .lock()
                .await
                .get(request_id)
                .is_some_and(|job| job.cancelled)
            {
                unsafe {
                    libc::kill(pid as i32, libc::SIGTERM);
                }
            }
        }
        let stdout = child.stdout.take().expect("piped helper stdout");
        let stderr = child.stderr.take().expect("piped helper stderr");
        let mut output = Vec::new();
        let mut errors = Vec::new();
        let mut wait = Box::pin(async {
            // Drop each pipe handle as soon as the cap is reached so a noisy
            // child gets EPIPE immediately instead of blocking on write until
            // the deadline expires.
            let out_fut = async {
                let mut limited = stdout.take((MAX_OUTPUT + 1) as u64);
                let result = limited.read_to_end(&mut output).await;
                drop(limited);
                result
            };
            let err_fut = async {
                let mut limited = stderr.take((MAX_FRAME + 1) as u64);
                let result = limited.read_to_end(&mut errors).await;
                drop(limited);
                result
            };
            let (out, err, status) = tokio::join!(out_fut, err_fut, child.wait());
            out?;
            err?;
            status
        });
        enum WaitOutcome {
            Completed(std::io::Result<std::process::ExitStatus>),
            TimedOut,
            Shutdown,
        }
        let outcome = tokio::select! {
            result = tokio::time::timeout(deadline, &mut wait) => match result {
                Ok(status) => WaitOutcome::Completed(status),
                Err(_) => WaitOutcome::TimedOut,
            },
            _ = shutdown.wait_for(|shutting_down| *shutting_down) => WaitOutcome::Shutdown,
        };
        let timed_out = matches!(outcome, WaitOutcome::TimedOut);
        let result = match outcome {
            WaitOutcome::Completed(result) => result,
            WaitOutcome::TimedOut => {
                // Give the shell helper time to run its cleanup and profile
                // rollback traps. An abrupt kill can leave endpoints muted.
                unsafe {
                    libc::kill(pid as i32, libc::SIGTERM);
                }
                match tokio::time::timeout(Duration::from_secs(8), &mut wait).await {
                    Ok(result) => result,
                    Err(_) => {
                        unsafe {
                            libc::kill(-(pid as i32), libc::SIGKILL);
                            libc::kill(pid as i32, libc::SIGKILL);
                        }
                        let _ = tokio::time::timeout(Duration::from_secs(2), &mut wait).await;
                        if action.is_some() {
                            *self.active_action.lock().await = None;
                        }
                        return Err(Failure {
                            code: "timeout",
                            message: format!("{name} timed out"),
                            outcome: "unknown",
                        });
                    }
                }
            }
            WaitOutcome::Shutdown => {
                // Terminate and reap the helper with time for its cleanup trap
                // before exiting so a restarted service cannot race it.
                unsafe {
                    libc::kill(pid as i32, libc::SIGTERM);
                }
                if tokio::time::timeout(Duration::from_secs(6), &mut wait)
                    .await
                    .is_err()
                {
                    unsafe {
                        libc::kill(-(pid as i32), libc::SIGKILL);
                        libc::kill(pid as i32, libc::SIGKILL);
                    }
                    let _ = tokio::time::timeout(Duration::from_secs(2), &mut wait).await;
                }
                if action.is_some() {
                    *self.active_action.lock().await = None;
                }
                return Err(Failure::rejected(
                    "cancelled",
                    "Bluetooth service is shutting down",
                ));
            }
        };
        if action.is_some() {
            *self.active_action.lock().await = None;
        }
        drop(wait);
        let status = result
            .map_err(|error| Failure::unknown(format!("{name} outcome is unknown: {error}")))?;
        if output.len() > MAX_OUTPUT || errors.len() > MAX_FRAME {
            return Err(Failure::rejected(
                "too_large",
                "Bluetooth helper output is too large",
            ));
        }
        if !status.success() {
            let message = String::from_utf8_lossy(&errors).trim().to_owned();
            if timed_out {
                return Err(Failure {
                    code: "timeout",
                    message: if message.is_empty() {
                        format!("{name} timed out")
                    } else {
                        message
                    },
                    outcome: "unknown",
                });
            }
            if status.code() == Some(2) && name == "bluetooth-audio-profile-set" {
                return Ok(json!({"outcome":"persistence_failed", "message":message}));
            }
            if name == "bluetooth-device-action" {
                if status.code() == Some(130) {
                    return Err(Failure::rejected(
                        "cancelled",
                        if message.is_empty() {
                            "Bluetooth operation was cancelled".to_owned()
                        } else {
                            message
                        },
                    ));
                }
                if status.code() == Some(131) {
                    return Err(Failure {
                        code: "cancel_failed",
                        message: if message.is_empty() {
                            "Could not confirm that the cancelled Bluetooth connection stopped"
                                .to_owned()
                        } else {
                            message
                        },
                        outcome: "unknown",
                    });
                }
                if status.code().is_none() {
                    return Err(Failure::unknown(if message.is_empty() {
                        "Bluetooth operation outcome is unknown".to_owned()
                    } else {
                        message
                    }));
                }
            }
            return Err(Failure::rejected(
                "failed",
                if message.is_empty() {
                    format!("{name} failed")
                } else {
                    message
                },
            ));
        }
        if name == "bluetooth-audio-profiles" {
            serde_json::from_slice(&output)
                .map_err(|_| Failure::rejected("invalid_state", "Invalid audio profile inventory"))
        } else {
            Ok(json!({"outcome":"applied"}))
        }
    }

    async fn handle(
        &self,
        request: &Request,
        mutation: Option<(Duration, &ServiceLock)>,
    ) -> Result<Value, Failure> {
        let remaining = mutation.map(|(remaining, _)| remaining);
        let lock = mutation.map(|(_, lock)| lock);
        match request.method.as_str() {
            "hello" => Ok(
                json!({"name":"omarchy-bluetooth-service", "protocolVersion":1,
                "capabilities":["device.action","device.cancel","device.property","profile.list","profile.set","policy.set","health"]}),
            ),
            "health" => Ok(json!({"status":"ok", "pid":std::process::id()})),
            "profile.list" => {
                self.script(
                    "bluetooth-audio-profiles",
                    &[],
                    Duration::from_secs(5),
                    None,
                    None,
                )
                .await
            }
            "device.action" => {
                let action = string(&request.params, "action")?;
                let device = string(&request.params, "address")?;
                let path = match request.params.get("path") {
                    None => "",
                    Some(Value::String(path)) => path.as_str(),
                    _ => {
                        return Err(Failure::rejected(
                            "invalid_params",
                            "Invalid Bluetooth path",
                        ));
                    }
                };
                if !["pair", "connect", "disconnect", "forget"].contains(&action)
                    || !address(device)
                    || (!path.is_empty() && !device_path(path, device))
                {
                    return Err(Failure::rejected(
                        "invalid_params",
                        "Invalid Bluetooth action",
                    ));
                }
                self.script(
                    "bluetooth-device-action",
                    &[action, device, path],
                    remaining.unwrap_or(Duration::from_secs(50)),
                    Some((&request.id, device)),
                    lock,
                )
                .await
            }
            "device.cancel" => {
                let device = string(&request.params, "address")?;
                if !address(device) {
                    return Err(Failure::rejected(
                        "invalid_params",
                        "Invalid Bluetooth address",
                    ));
                }
                let requested_id = request.params.get("requestId").and_then(Value::as_str);
                if request.params.get("requestId").is_some()
                    && requested_id.is_none_or(|id| id.is_empty() || id.len() > 80)
                {
                    return Err(Failure::rejected(
                        "invalid_params",
                        "Invalid Bluetooth command ID",
                    ));
                }
                let mut jobs = self.jobs.lock().await;
                let target = jobs
                    .iter()
                    .filter(|(id, job)| {
                        job.is_device_action
                            && requested_id.is_none_or(|wanted| *id == wanted)
                            && job
                                .address
                                .as_deref()
                                .is_some_and(|value| value.eq_ignore_ascii_case(device))
                    })
                    .min_by_key(|(_, job)| job.admitted)
                    .map(|(id, _)| id.clone());
                if let Some(target) = target {
                    let job = jobs.get_mut(&target).expect("selected job");
                    job.cancelled = true;
                    let running = job.running;
                    drop(jobs);
                    self.cancel_notify.notify_waiters();
                    if running {
                        let active = self.active_action.lock().await;
                        if let Some((address, pid)) = active.as_ref() {
                            if address.eq_ignore_ascii_case(device) {
                                unsafe {
                                    libc::kill(*pid as i32, libc::SIGTERM);
                                }
                            }
                        }
                    }
                    return Ok(json!({"outcome":"cancel_requested"}));
                }
                Ok(json!({"outcome":"already_finished"}))
            }
            "device.property" => {
                let property = string(&request.params, "property")?;
                let path = string(&request.params, "path")?;
                let value = string(&request.params, "value")?;
                if !["name", "trusted", "blocked", "wakeAllowed"].contains(&property)
                    || !valid_device_path(path)
                    || (property == "name" && value.len() > 160)
                    || (property != "name" && value != "true" && value != "false")
                    || value.chars().any(char::is_control)
                {
                    return Err(Failure::rejected(
                        "invalid_params",
                        "Invalid Bluetooth property",
                    ));
                }
                self.script(
                    "bluetooth-device-property",
                    &[property, path, value],
                    remaining.unwrap_or(Duration::from_secs(8)),
                    None,
                    lock,
                )
                .await
            }
            "profile.set" => {
                let device = string(&request.params, "address")?;
                let profile = string(&request.params, "profile")?;
                if !address(device) || !identifier(profile) {
                    return Err(Failure::rejected(
                        "invalid_params",
                        "Invalid Bluetooth audio mode",
                    ));
                }
                self.script(
                    "bluetooth-audio-profile-set",
                    &[device, profile],
                    remaining.unwrap_or(Duration::from_secs(40)),
                    None,
                    lock,
                )
                .await
            }
            "policy.set" => {
                let device = string(&request.params, "address")?;
                let policy = string(&request.params, "policy")?;
                if !address(device) || !["manual", "output", "output-mic"].contains(&policy) {
                    return Err(Failure::rejected(
                        "invalid_params",
                        "Invalid Bluetooth audio policy",
                    ));
                }
                self.script(
                    "audio-preferences",
                    &["set-policy", device, policy],
                    remaining.unwrap_or(Duration::from_secs(8)),
                    None,
                    lock,
                )
                .await
            }
            _ => Err(Failure::rejected(
                "method_not_found",
                "Unknown Bluetooth command",
            )),
        }
    }
}

#[tokio::main(flavor = "current_thread")]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let args = std::env::args().skip(1).collect::<Vec<_>>();
    if args == ["--build-info"] {
        println!(
            "{}",
            json!({
                "sourceId": env!("BLUETOOTH_BUILD_ID"),
                "target": env!("BLUETOOTH_BUILD_TARGET"),
                "protocolVersion": 1
            })
        );
        return Ok(());
    }
    if args != ["--stdio"] {
        return Err("Usage: omarchy-bluetooth-service --stdio|--build-info".into());
    }
    let executable = std::env::current_exe()?;
    let scripts = executable
        .parent()
        .and_then(|path| path.parent())
        .ok_or("Backend has no plugin root")?
        .join("scripts");
    let (shutdown_tx, shutdown_rx) = watch::channel(false);
    let mut sigterm = signal(SignalKind::terminate())?;
    let mut sigint = signal(SignalKind::interrupt())?;
    let mut sighup = signal(SignalKind::hangup())?;
    let service = Arc::new(Service {
        scripts,
        active_action: Mutex::new(None),
        jobs: Mutex::new(HashMap::new()),
        cancel_notify: Notify::new(),
        shutdown: shutdown_rx,
    });
    // Keep signal handling active even after stdin reaches EOF so queued and
    // in-flight mutations are still cancelled cleanly if SIGTERM/SIGINT/SIGHUP
    // arrives while the worker drains.
    let signal_service = service.clone();
    let signal_shutdown_tx = shutdown_tx.clone();
    tokio::spawn(async move {
        tokio::select! {
            _ = sigterm.recv() => {}
            _ = sigint.recv() => {}
            _ = sighup.recv() => {}
        }
        {
            let mut jobs = signal_service.jobs.lock().await;
            for job in jobs.values_mut() {
                job.cancelled = true;
            }
        }
        signal_service.cancel_notify.notify_waiters();
        let _ = signal_shutdown_tx.send(true);
    });
    let (tx, mut rx) = mpsc::channel::<Value>(32);
    let (mutation_tx, mut mutation_rx) = mpsc::channel::<Request>(32);
    let worker_service = service.clone();
    let worker_replies = tx.clone();
    let worker = tokio::spawn(async move {
        let mut shutdown = worker_service.shutdown.clone();
        while let Some(request) = mutation_rx.recv().await {
            if *shutdown.borrow() {
                worker_service.jobs.lock().await.remove(&request.id);
                continue;
            }
            let remaining = {
                let jobs = worker_service.jobs.lock().await;
                let job = jobs.get(&request.id).expect("admitted mutation");
                if job.cancelled {
                    None
                } else {
                    let left = job.deadline.saturating_sub(job.admitted.elapsed());
                    (!left.is_zero()).then_some(left)
                }
            };
            let result = if let Some(remaining) = remaining {
                match acquire_mutation_lock(&worker_service, &request.id, remaining, &mut shutdown)
                    .await
                {
                    Ok(lock) => {
                        let left = {
                            let mut jobs = worker_service.jobs.lock().await;
                            jobs.get_mut(&request.id).and_then(|job| {
                                if job.cancelled {
                                    None
                                } else {
                                    let left = job.deadline.saturating_sub(job.admitted.elapsed());
                                    if left.is_zero() {
                                        None
                                    } else {
                                        job.running = true;
                                        Some(left)
                                    }
                                }
                            })
                        };
                        if let Some(left) = left {
                            worker_service.handle(&request, Some((left, &lock))).await
                        } else {
                            let jobs = worker_service.jobs.lock().await;
                            if jobs.get(&request.id).is_some_and(|job| job.cancelled) {
                                Err(Failure::rejected(
                                    "cancelled",
                                    "Queued Bluetooth command was cancelled",
                                ))
                            } else {
                                Err(Failure::rejected(
                                    "timeout",
                                    "Bluetooth command expired while queued",
                                ))
                            }
                        }
                    }
                    Err(error) => Err(error),
                }
            } else {
                let jobs = worker_service.jobs.lock().await;
                if jobs.get(&request.id).is_some_and(|job| job.cancelled) {
                    Err(Failure::rejected(
                        "cancelled",
                        "Queued Bluetooth command was cancelled",
                    ))
                } else {
                    Err(Failure::rejected(
                        "timeout",
                        "Bluetooth command expired while queued",
                    ))
                }
            };
            worker_service.jobs.lock().await.remove(&request.id);
            if *shutdown.borrow() {
                continue;
            }
            if worker_replies.send(reply(&request, result)).await.is_err() {
                break;
            }
        }
    });
    let other_permits = Arc::new(Semaphore::new(32));
    let cancel_permits = Arc::new(Semaphore::new(4));
    let writer = tokio::spawn(async move {
        let mut stdout = tokio::io::stdout();
        while let Some(reply) = rx.recv().await {
            let mut bytes = serde_json::to_vec(&reply)?;
            bytes.push(b'\n');
            stdout.write_all(&bytes).await?;
            stdout.flush().await?;
        }
        Ok::<(), std::io::Error>(())
    });
    let mut stdin = BufReader::new(tokio::io::stdin());
    let mut line = Vec::new();
    let mut read_shutdown = service.shutdown.clone();
    loop {
        line.clear();
        let read_result = tokio::select! {
            biased;
            _ = read_shutdown.wait_for(|shutting_down| *shutting_down) => {
                break;
            }
            result = read_frame(&mut stdin, &mut line) => result,
        };
        if !read_result? {
            break;
        }
        let Ok(request) = serde_json::from_slice::<Request>(&line) else {
            break;
        };
        if request.version != 1
            || request.id.is_empty()
            || request.id.len() > 80
            || !request.params.is_object()
        {
            break;
        }
        if let Some(deadline) = mutation_deadline(&request.method) {
            let mut jobs = service.jobs.lock().await;
            if jobs.contains_key(&request.id) {
                drop(jobs);
                let _ = tx
                    .send(reply(
                        &request,
                        Err(Failure::rejected(
                            "duplicate_id",
                            "Bluetooth command ID is already pending",
                        )),
                    ))
                    .await;
                continue;
            }
            jobs.insert(
                request.id.clone(),
                Job {
                    address: request
                        .params
                        .get("address")
                        .and_then(Value::as_str)
                        .map(str::to_owned),
                    is_device_action: request.method == "device.action",
                    admitted: Instant::now(),
                    deadline,
                    running: false,
                    cancelled: false,
                },
            );
            drop(jobs);
            if let Err(error) = mutation_tx.try_send(request) {
                let request = error.into_inner();
                service.jobs.lock().await.remove(&request.id);
                let _ = tx
                    .send(reply(
                        &request,
                        Err(Failure::rejected(
                            "busy",
                            "Bluetooth mutation queue is full",
                        )),
                    ))
                    .await;
            }
        } else {
            let permits = if request.method == "device.cancel" {
                cancel_permits.clone()
            } else {
                other_permits.clone()
            };
            let Ok(permit) = permits.try_acquire_owned() else {
                let _ = tx
                    .send(reply(
                        &request,
                        Err(Failure::rejected(
                            "busy",
                            "Too many Bluetooth commands are pending",
                        )),
                    ))
                    .await;
                continue;
            };
            let service = service.clone();
            let tx = tx.clone();
            tokio::spawn(async move {
                let result = service.handle(&request, None).await;
                let _ = tx.send(reply(&request, result)).await;
                drop(permit);
            });
        }
    }
    drop(mutation_tx);
    worker.await?;
    let _ = other_permits.acquire_many(32).await;
    let _ = cancel_permits.acquire_many(4).await;
    drop(tx);
    if *service.shutdown.borrow() {
        let _ = tokio::time::timeout(Duration::from_millis(250), writer).await;
        // All helpers are reaped and locks released. Exit directly so Tokio's
        // blocking stdin thread cannot hold the process open if the parent has
        // not closed stdin yet.
        std::process::exit(0);
    }
    tokio::select! {
        result = writer => {
            result??;
        }
        _ = read_shutdown.wait_for(|shutting_down| *shutting_down) => {
            std::process::exit(0);
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::PermissionsExt;

    #[test]
    fn address_checks_shape() {
        assert!(address("00:11:22:aa:BB:cc"));
        assert!(!address("00:11:22:aa:BB:c-"));
        assert!(!address("00-11-22-aa-BB-cc"));
    }
    #[test]
    fn device_path_preserves_controller_and_matches_address() {
        assert!(valid_device_path("/org/bluez/hci0/dev_00_11_22_AA_BB_CC"));
        assert!(!valid_device_path("/org/bluez/hci0/dev_00_11_22_AA_BB_GG"));
        assert!(!valid_device_path("/org/bluez/hci0/other"));
        assert!(device_path(
            "/org/bluez/hci12/dev_00_11_22_AA_BB_CC",
            "00:11:22:aa:bb:cc"
        ));
        for path in [
            "/org/bluez/hci1/dev_00_11_22_AA_BB_DD",
            "/org/bluez/hci/dev_00_11_22_AA_BB_CC",
            "/org/bluez/hci1/../dev_00_11_22_AA_BB_CC",
        ] {
            assert!(!device_path(path, "00:11:22:aa:bb:cc"));
        }
    }

    #[tokio::test]
    async fn timeout_is_never_misreported_as_cancelled() {
        let dir =
            std::env::temp_dir().join(format!("omarchy-bt-timeout-test-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        let write_script = |name: &str, body: &str| {
            let path = dir.join(name);
            std::fs::write(&path, body).unwrap();
            let mut perms = std::fs::metadata(&path).unwrap().permissions();
            perms.set_mode(0o755);
            std::fs::set_permissions(&path, perms).unwrap();
        };
        write_script(
            "bluetooth-device-action",
            "#!/bin/bash\nchild=\ntrap 'if [[ -n $child ]]; then kill \"$child\" 2>/dev/null; wait \"$child\" 2>/dev/null; fi; exit 130' TERM\nsleep 10 &\nchild=$!\nwait \"$child\"\n",
        );
        write_script(
            "bluetooth-audio-profile-set",
            "#!/bin/bash\nchild=\ntrap 'if [[ -n $child ]]; then kill \"$child\" 2>/dev/null; wait \"$child\" 2>/dev/null; fi; exit 130' TERM\nsleep 10 &\nchild=$!\nwait \"$child\"\n",
        );
        let (_shutdown_tx, shutdown_rx) = watch::channel(false);
        let service = Service {
            scripts: dir.clone(),
            active_action: Mutex::new(None),
            jobs: Mutex::new(HashMap::new()),
            cancel_notify: Notify::new(),
            shutdown: shutdown_rx,
        };
        let action_err = service
            .script(
                "bluetooth-device-action",
                &["connect", "00:11:22:33:44:55", ""],
                Duration::from_millis(120),
                None,
                None,
            )
            .await
            .unwrap_err();
        assert_eq!(action_err.code, "timeout");
        assert_eq!(action_err.outcome, "unknown");

        let profile_err = service
            .script(
                "bluetooth-audio-profile-set",
                &["00:11:22:33:44:55", "headset"],
                Duration::from_millis(120),
                None,
                None,
            )
            .await
            .unwrap_err();
        assert_eq!(profile_err.code, "timeout");
        assert_eq!(profile_err.outcome, "unknown");

        let _ = std::fs::remove_dir_all(&dir);
    }
}
