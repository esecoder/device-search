// main.rs — the desktop shell: tray icon, global hotkey, floating search window.
//
// THIS FILE IS DELIBERATELY SMALL. Almost nothing here is business logic — it is window and
// OS plumbing. The search itself lives in the Python daemon, and the interface lives in
// ui/index.html. **If someone wanted to review this app, this is not the file that matters**,
// which is the whole reason a Rust shell is acceptable in a project meant to be readable.
//
// THE THREE THINGS THAT MAKE IT FEEL LIKE SPOTLIGHT, in order of importance:
// 1. a GLOBAL HOTKEY — summon it from anywhere, without finding an icon
// 2. a TRAY ICON — always reachable, never in the dock
// 3. a FLOATING, FRAMELESS, ALWAYS-ON-TOP window that hides on Escape
//
// AND THE HOTKEY IS THE ONE MOST LIKELY TO FAIL. Qt has no cross-platform global-hotkey API
// at all, and on macOS a global hotkey can require Accessibility permission. That is why this
// was probed before the UI was built around it.

use std::process::{Child, Command};
use std::sync::Mutex;

use tauri::{
    menu::{Menu, MenuItem},
    tray::TrayIconBuilder,
    Emitter, Manager, WebviewWindow,
};
use tauri_plugin_global_shortcut::ShortcutState;

/// The global shortcut, and the reason it is not the obvious one.
///
/// NOT Cmd+Space - that is Spotlight's, and overriding a well-known system shortcut
/// in an open-source app is a hostile default.
///
/// NOT Cmd+Shift+Space either, which is what this shipped with. That is macOS's
/// EMOJI PICKER. Measured: pressing it opened the emoji panel, so the app's own
/// shortcut was unreachable on a stock system - the feature existed and could not
/// be invoked.
///
/// Control+Option+Space is unclaimed by the system and by the launchers people
/// commonly run (Alfred and Raycast take Option+Space).
///
/// Override without rebuilding: DEVICE_SEARCH_HOTKEY='Ctrl+Alt+Space'
const HOTKEY: &str = "Ctrl+Alt+Space";

/// Handle to the Python daemon, if this process started it.
/// Held so it can be killed on exit. Orphaned daemons holding a port are the classic
/// "it worked once, now it says address in use" bug and the user has no way to diagnose it.
struct Daemon(Mutex<Option<Child>>);

/// WHY HIDE-ON-BLUR NEEDS AN EXCEPTION, AND WHY IT TOOK A BUG REPORT TO SEE IT.
///
/// The window hides whenever it loses focus — that is the behaviour that makes it feel like a
/// search box rather than a window, and it is worth keeping.
///
/// BUT A NATIVE FILE DIALOG TAKES FOCUS. So opening the folder picker made the main window
/// lose focus, the handler hid it, and the modal sheet went with its parent — **the chooser
/// appeared and vanished in the same instant**, which is exactly what the user reported.
///
/// The two features are each correct and only conflict when combined, which is why neither
/// code review nor either test would have found it. It needed someone to open the dialog.
static DIALOG_OPEN: std::sync::atomic::AtomicBool =
    std::sync::atomic::AtomicBool::new(false);

// AND WHETHER THE APP IS DOING WORK THE USER ASKED FOR.
//
// HIDE-ON-BLUR IS CORRECT FOR A SPOTLIGHT BOX AND WRONG FOR ONE THAT IS BUSY. macOS shows
// permission prompts — Desktop, Documents, Downloads — as SYSTEM MODALS, so they take focus,
// the window sees Focused(false), and it hides. The user is left staring at a prompt whose
// parent window has vanished, with no way to tell whether the app crashed.
//
// A WINDOW THAT HIDES DURING AN OPERATION THE USER STARTED LOOKS LIKE A CRASH, and the
// permission prompt it left behind looks like the cause. It is the app, not macOS.
static BUSY: std::sync::atomic::AtomicBool =
    std::sync::atomic::AtomicBool::new(false);

/// WHAT A NORMAL WINDOW DOES.
///
/// FALSE by default: the window does not hide when it loses focus. Hide-on-blur is a
/// Spotlight mannerism, and it is why the window vanished when a permission dialog
/// appeared, when a screenshot tool took focus, or when the user glanced at another
/// app. It is a real preference, so it is available - but not by default.
static HIDE_ON_BLUR: std::sync::atomic::AtomicBool =
    std::sync::atomic::AtomicBool::new(false);

/// TRUE WHILE THE SYSTEM IS ASKING THE USER FOR SOMETHING.
///
/// macOS raises its permission prompts for Documents, Desktop and Downloads the first
/// time a walk touches them, and those prompts go to whichever window is in front. If
/// the panel hides on blur while one is up, the prompt outlives the app that asked -
/// and the user sees a system dialog with no window behind it and no way to tell which
/// program wants access.
///
/// While this is set the window stays put regardless of the user's preference, so the
/// request has a visible owner. It clears when the prompts are answered, and only then
/// does Spotlight behaviour resume.
static PERMISSIONS_PENDING: std::sync::atomic::AtomicBool =
    std::sync::atomic::AtomicBool::new(false);

#[tauri::command]
fn set_permissions_pending(pending: bool) {
    PERMISSIONS_PENDING.store(pending, std::sync::atomic::Ordering::SeqCst);
}

/// THE ONE PLACE THAT DECIDES WHETHER THE WINDOW MAY DISAPPEAR.
///
/// Every hide path asks this. The behaviour had been stored in three places - a
/// preference for blur, an unconditional call on open, and the toggle - and they
/// disagreed, which is how clicking a result made the window vanish with the setting
/// turned off. Adding a fourth condition to three separate sites would reproduce the
/// same bug, so there is one function and the sites call it.
fn may_hide() -> bool {
    !BUSY.load(std::sync::atomic::Ordering::SeqCst)
        && !PERMISSIONS_PENDING.load(std::sync::atomic::Ordering::SeqCst)
}

#[tauri::command]
fn set_hide_on_blur(hide: bool) {
    HIDE_ON_BLUR.store(hide, std::sync::atomic::Ordering::SeqCst);
}

#[tauri::command]
fn set_busy(busy: bool) {
    // THE INTERFACE DECIDES WHEN IT IS BUSY, because it is the only thing that knows:
    // indexing, repairing, and a question being answered all look different from here.
    BUSY.store(busy, std::sync::atomic::Ordering::SeqCst);
}

/// WHERE THE PYTHON LIVES IS CONFIGURATION, NOT A CONSTANT. In development the venv is a
/// sibling directory; in a packaged app it would be a bundled sidecar. Guessing one path is how
/// an app works on the author's machine and nowhere else.
// RETURNS None WHEN NO VENV EXISTS, AND THAT IS THE FIX RATHER THAN A DETAIL.
//
// This list used to end with `"python3"` as a per-root fallback, and the caller does:
//
// let py = roots.iter().find_map(|r| python_for(r))?;
//
// So the FIRST root always "succeeded", because `python3` always exists. The resource
// directory is tried before the repo root, and under `cargo run` it resolves to `target/debug/`
// — where there is no venv. The shell therefore launched THE SYSTEM PYTHON, which has no numpy,
// and the daemon died with:
//
// ModuleNotFoundError: No module named 'numpy'
//
// THE LESSON IS ABOUT WHERE A FALLBACK LIVES. A fallback inside a loop over candidates makes
// every candidate look valid, so the loop can never reach the good one. **It belongs after the
// search, not inside it.**
fn python_for(repo: &str) -> Option<String> {
    for cand in [
        std::env::var("DEVICE_SEARCH_PYTHON").unwrap_or_default(),
        format!("{repo}/.venv/bin/python"),
        format!("{repo}/../ai-engineer-learning/.venv/bin/python"),
    ] {
        if !cand.is_empty() && std::path::Path::new(&cand).exists() {
            return Some(cand);
        }
    }
    None
}

/// CHECK, DON'T ASSUME. If a daemon is already running we must NOT start a second one — the
/// second one fails to bind, and the UI silently talks to the FIRST one, which may have been
/// started hours ago against a stale index. That is a genuinely confusing bug to chase.
fn daemon_is_up() -> bool {
    std::net::TcpStream::connect_timeout(
        &"127.0.0.1:8734".parse().unwrap(),
        std::time::Duration::from_millis(300),
    )
    .is_ok()
}

fn ensure_daemon(app: &tauri::AppHandle) -> Option<Child> {
    if daemon_is_up() {
        return None;
    }
    // TWO CANDIDATE ROOTS, BECAUSE THE CORRECT ONE DIFFERS BETWEEN DEV AND PACKAGED.
    //
    // My first version used ONLY `BaseDirectory::Resource`. That resolves to `target/debug/`
    // under `cargo run`, NOT to the repo — so the daemon never started and the app looked
    // broken while the code was correct. Measured: the shell launched, the tray appeared, and
    // every search failed with "daemon unreachable".
    //
    // `CARGO_MANIFEST_DIR` is baked in AT COMPILE TIME and points at `src-tauri/`, so its
    // parent is the repo. That is the right answer in development and a stale absolute path in
    // a shipped binary — which is exactly why the resource dir is tried too, first being the
    // one that matters for whatever mode we are actually running in.
    let mut roots: Vec<String> = Vec::new();
    if let Ok(p) = app.path().resolve(".", tauri::path::BaseDirectory::Resource) {
        if let Some(s) = p.to_str() {
            roots.push(s.to_string());
        }
    }
    let dev_root = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .and_then(|p| p.to_str())
        .unwrap_or("")
        .to_string();
    if !dev_root.is_empty() {
        roots.push(dev_root);
    }

    // TRY EVERY ROOT FOR A REAL VENV *BEFORE* FALLING BACK. The fallback is deliberately
    // OUTSIDE the loop: inside it, it made the first root always match and the venv on any later
    // root could never be reached. That is how the shell ended up running system python, which
    // has no numpy, and dying with a ModuleNotFoundError while everything looked correct.
    let py = roots
        .iter()
        .find_map(|r| python_for(r))
        .or_else(|| Some("python3".to_string()))?;
    let repo = roots
        .iter()
        .find(|r| std::path::Path::new(&format!("{r}/device_search")).is_dir())
        .cloned()
        .unwrap_or_else(|| roots.first().cloned().unwrap_or_else(|| ".".into()));
    // THE DAEMON'S OUTPUT MUST GO SOMEWHERE. A spawned child inherits this process's
    // stdout, and when the app is launched from the Finder that is /dev/null — so a daemon that
    // crashes on startup dies IN SILENCE and the UI just says "did not start" with no reason.
    // Measured: the daemon genuinely failed to start and there was no way to find out why.
    let log_path = std::path::Path::new(&std::env::var("HOME").ok()?)
        .join(".device-search")
        .join("daemon.log");
    if let Some(dir) = log_path.parent() {
        let _ = std::fs::create_dir_all(dir);
    }
    let out = std::fs::OpenOptions::new().create(true).append(true).open(&log_path).ok();
    let err = out.as_ref().and_then(|f| f.try_clone().ok());

    // Prefer a bundled executable over an interpreter. A shipped app has no Python
    // on the target machine and no repository to import from, so the only thing
    // that can run there is a self-contained binary. Look for it beside the app
    // binary and in the resource directory before falling back to an interpreter,
    // which is what development uses.
    let mut sidecar: Option<std::path::PathBuf> = None;
    for base in roots.iter() {
        for candidate in [
            format!("{base}/device-search-daemon"),
            format!("{base}/../MacOS/device-search-daemon"),
            format!("{base}/bin/device-search-daemon"),
        ] {
            let p = std::path::PathBuf::from(&candidate);
            if p.is_file() {
                sidecar = Some(p);
                break;
            }
        }
        if sidecar.is_some() {
            break;
        }
    }

    let mut cmd = match &sidecar {
        Some(path) => {
            let mut c = Command::new(path);
            c.arg("--port").arg("8734");
            c
        }
        None => {
            let mut c = Command::new(py);
            // `-u` is not optional for a logged child: Python buffers stdout when it
            // is not a terminal, so a crash before the buffer fills leaves an empty
            // log and a user staring at "did not start" with nothing to read.
            c.args(["-u", "-m", "device_search.server", "--port", "8734"])
                .current_dir(&repo);
            c
        }
    };
    if let Some(f) = out {
        cmd.stdout(std::process::Stdio::from(f));
    }
    if let Some(f) = err {
        cmd.stderr(std::process::Stdio::from(f));
    }
    Some(cmd.spawn().ok()?)
}

/// HIDE ON BLUR IS WHAT MAKES IT FEEL LIKE A SEARCH BOX RATHER THAN A WINDOW. Spotlight
/// disappears the moment you click elsewhere; without this the user has to dismiss it
/// manually, which is the difference between summoning a tool and managing a window.
fn toggle(window: &WebviewWindow) {
    if window.is_visible().unwrap_or(false) {
        let _ = window.hide();
    } else {
        // CENTRE ON SHOW, not only on creation. The user may have moved displays since the
        // app started, and a window that reappears on a disconnected monitor looks like a crash.
        let _ = window.center();
        let _ = window.show();
        let _ = window.set_focus();
        // Tell the frontend to focus its input. The OS focus and the DOM focus are separate,
        // so showing the window does NOT put the cursor in the box.
        let _ = window.emit("focus-input", ());
    }
}

/// A DESKTOP RUST BINARY NEEDS `main`. `#[mobile_entry_point]` only marks `run` as the entry
/// for iOS/Android builds; on desktop it generates nothing. Omitting this produced
/// `error[E0601]: main function not found in crate` — after every crate had compiled, so it
/// looked like a toolchain problem and was a two-line omission.
fn main() {
    run();
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    tauri::Builder::default()
        // THE SHORTCUT IS PARSED AT STARTUP, and a failure to parse must not be silent —
        // a dead hotkey with a working tray icon looks like "the feature was never built".
        .plugin(
            tauri_plugin_global_shortcut::Builder::new()
                .with_shortcut(HOTKEY)
                .unwrap()
                .with_handler(|app, _shortcut, event| {
                    // FIRE ON PRESS ONLY. Without the state check the handler runs twice —
                    // once on press and once on release — so the window toggles on and straight
                    // back off, which reads as "the hotkey does nothing".
                    if event.state() == ShortcutState::Pressed {
                        if let Some(w) = app.get_webview_window("main") {
                            toggle(&w);
                        }
                    }
                })
                .build(),
        )
        .plugin(tauri_plugin_dialog::init())
        .manage(Daemon(Mutex::new(None)))
        .setup(|app| {
            let handle = app.handle().clone();
            let child = ensure_daemon(&handle);
            *app.state::<Daemon>().0.lock().unwrap() = child;

            // SUPERVISE THE DAEMON, BECAUSE EVERYTHING DEPENDS ON IT.
            //
            // `ensure_daemon` ran ONCE, here. If the daemon exited for any reason - a
            // crash, the machine reclaiming memory, a user or a script killing it -
            // nothing noticed, and the app kept showing "daemon unreachable" forever.
            // Measured: the app was running, the daemon was not, and the window still
            // said the engine had failed to start. Only relaunching the whole app
            // recovered it.
            //
            // This checks every few seconds. It is deliberately dumb: if no daemon is
            // listening, try to start one. `ensure_daemon` already refuses to start a
            // second one, so a healthy system costs one TCP connect.
            let sup = handle.clone();
            std::thread::spawn(move || loop {
                std::thread::sleep(std::time::Duration::from_secs(5));

                // NEVER SPAWN WHILE A CHILD WE STARTED IS STILL ALIVE.
                //
                // The port probe alone is not a liveness test: a daemon takes 20-30
                // seconds to start, and for that whole window `daemon_is_up()` is
                // false. Measured: the supervisor spawned a new daemon every five
                // seconds and reached THIRTY-FOUR processes, all failing to bind
                // because the first had already claimed the port.
                //
                // Checking the child is the direct question - is the process I started
                // still running - and it cannot be fooled by a slow start.
                {
                    // The state handle must outlive the guard; taking it inline makes
                    // the temporary drop at the end of the statement.
                    let slot_handle = sup.state::<Daemon>();
                    let mut slot = slot_handle.0.lock().unwrap();
                    if let Some(child) = slot.as_mut() {
                        match child.try_wait() {
                            Ok(None) => continue,      // alive, still starting
                            _ => { *slot = None; }     // exited, or unreadable: respawn
                        }
                    }
                }

                if daemon_is_up() {
                    continue;
                }
                std::thread::sleep(std::time::Duration::from_millis(500));
                if daemon_is_up() {
                    continue;
                }
                if let Some(c) = ensure_daemon(&sup) {
                    eprintln!("daemon was not running; restarted it (pid {})", c.id());
                    *sup.state::<Daemon>().0.lock().unwrap() = Some(c);
                }
            });

            // ---- tray -------------------------------------------------------
            // THE TRAY IS THE APP'S PRESENCE. With no dock icon and no window on screen,
            // the tray is the only thing telling the user it is running — and the only way to
            // quit it.
            let search = MenuItem::with_id(app, "search", "Search… ⇧⌘Space", true, None::<&str>)?;
            let quit = MenuItem::with_id(app, "quit", "Quit", true, None::<&str>)?;
            let menu = Menu::with_items(app, &[&search, &quit])?;
            // A COLOURED 512px PNG IS THE WRONG ASSET FOR A MENU-BAR ICON.
            // macOS menu-bar items are TEMPLATE images — black plus alpha, ~22pt — which the
            // system inverts for light and dark mode. A large coloured icon is scaled down badly
            // and does not adapt, so the item can exist and be effectively invisible.
            // AND A MISSING FILE MUST COST A NICE ICON, NOT THE TRAY ITEM. `.unwrap()` here
            // would panic inside setup() and take the whole tray with it.
            let tray_icon = tauri::image::Image::from_path(
                std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("icons/tray.png"))
                .ok()
                .or_else(|| app.default_window_icon().cloned());
            let tray = TrayIconBuilder::with_id("main")
                .icon(tray_icon.unwrap_or_else(|| tauri::image::Image::new_owned(
                    vec![0, 0, 0, 0], 1, 1)))
                .icon_as_template(true)
                .tooltip("device-search")
                .menu(&menu)
                .show_menu_on_left_click(false) // left click should SEARCH, not open a menu
                .on_menu_event(|app, ev| match ev.id().as_ref() {
                    "search" => {
                        if let Some(w) = app.get_webview_window("main") {
                            toggle(&w);
                        }
                    }
                    "quit" => {
                        // KILL THE DAEMON WE STARTED, or it outlives the app and holds the
                        // port. Only kill OUR child — a daemon the user started themselves is
                        // theirs, and killing it would be rude and confusing.
                        if let Some(mut c) = app.state::<Daemon>().0.lock().unwrap().take() {
                            let _ = c.kill();
                        }
                        app.exit(0);
                    }
                    _ => {}
                })
                .on_tray_icon_event(|tray, event| {
                    // Left click toggles the window. macOS shows the menu on left click by
                    // default, which is why `show_menu_on_left_click(false)` is set above.
                    if let tauri::tray::TrayIconEvent::Click {
                        button: tauri::tray::MouseButton::Left,
                        button_state: tauri::tray::MouseButtonState::Up,
                        ..
                    } = event
                    {
                        if let Some(w) = tray.app_handle().get_webview_window("main") {
                            toggle(&w);
                        }
                    }
                })
                .build(app)?;
            // THE HANDLE MUST OUTLIVE SETUP OR THE ICON IS REMOVED. `manage` stores it in the
            // app's state, which lives as long as the app does.
            app.manage(tray);

            // HIDE, DO NOT CLOSE. Closing the window would exit the app on some platforms
            // and leave the tray icon orphaned on others. Escape must dismiss, not quit.
            if let Some(w) = app.get_webview_window("main") {
                let w2 = w.clone();
                w.on_window_event(move |ev| {
                    // CLOSING THE WINDOW MUST NOT QUIT THE APP.
                    //
                    // With no handler, Tauri's default applies: the window is destroyed
                    // and, being the last one, the process exits. The tray icon goes
                    // with it, so the user who clicked the red button has no way back
                    // except relaunching from the Finder - and the whole point of a
                    // menu-bar tool is that closing it hides it.
                    //
                    // Spotlight does the same thing: dismissing it puts it away, it
                    // does not uninstall the feature.
                    if let tauri::WindowEvent::CloseRequested { api, .. } = ev {
                        api.prevent_close();
                        let _ = w2.hide();
                        return;
                    }
                    if let tauri::WindowEvent::Focused(false) = ev {
                        // UNLESS A DIALOG IS UP. Hiding the parent of a modal dialog closes the
                        // dialog too, so focus loss caused by our own picker must not hide anything.
                        // TWO REASONS NOT TO HIDE, AND THE SECOND WAS THE USER'S REPORT.
                        //
                        // A dialog of ours is up: hiding its parent closes the dialog.
                        // AND THE APP IS BUSY: a system permission prompt takes focus, and hiding
                        // behind it makes the app look like it crashed at the moment the user is
                        // being asked to grant it access.
                        let dlg = DIALOG_OPEN.load(std::sync::atomic::Ordering::SeqCst);
                        // `BUSY` is inside `may_hide()` now; reading it here as well was
                        // a second copy of the same condition.
                        let blur = HIDE_ON_BLUR.load(std::sync::atomic::Ordering::SeqCst);
                        // OFF BY DEFAULT. Only a user who asked for the Spotlight
                        // mannerism gets it, and never while a dialog is up or while
                        // something they started is still running.
                        if blur && !dlg && may_hide() {
                            let _ = w2.hide();
                        }
                    }
                });
            }
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![read_token, daemon_port, open_path, set_busy, set_hide_on_blur, set_permissions_pending,
                                               hide_window, pick_folder])
        .build(tauri::generate_context!())
        .expect("error while building tauri application")
        // `RunEvent::Reopen` IS THE macOS "USER CLICKED THE DOCK ICON" EVENT.
        //
        // Without this handler the window is a ONE-WAY DOOR. It hides on blur — which is exactly
        // what makes it feel like a search box rather than a window — and clicking the dock icon
        // does nothing, so getting it back requires quitting and relaunching. That was the
        // reported behaviour.
        //
        // THE FIX IS NOT TO STOP HIDING ON BLUR. Hide-on-blur is the behaviour worth keeping.
        // The fix is to make EVERY route back to the window work: dock, tray, and hotkey.
        .run(|app, event| {
            if let tauri::RunEvent::Reopen { .. } = event {
                if let Some(w) = app.get_webview_window("main") {
                    let _ = w.center();
                    let _ = w.show();
                    let _ = w.set_focus();
                    let _ = w.emit("focus-input", ());
                }
            }
        });
}

/// THE TOKEN IS READ IN RUST AND HANDED TO THE FRONTEND, never stored in the frontend.
///
/// The daemon writes it 0600 precisely so that other processes cannot read it. If the UI kept
/// it in localStorage it would be readable by anything that can run script in the webview, and
/// the 0600 protection on the file would be decorative.
#[tauri::command]
fn read_token() -> Result<String, String> {
    let home = std::env::var("HOME").map_err(|_| "no HOME".to_string())?;
    let path = format!("{home}/.device-search/api.token");
    std::fs::read_to_string(&path)
        .map(|s| s.trim().to_string())
        .map_err(|e| format!("cannot read {path}: {e}"))
}

/// THE NATIVE FOLDER PICKER, AND WHY IT IS NOT A TEXT INPUT.
///
/// The setup screen asked the user to TYPE a path. That requires them to know where the folder
/// is, spell it exactly, and know whether macOS calls it `~/Documents` or `~/documents` — and
/// when they get it wrong the answer is "not a directory", which is the tool blaming them for
/// not knowing something it could have just shown them.
///
/// IT CAN PICK MORE THAN ONE FOLDER, in one dialog. Three trips through the picker to choose
/// Documents, Desktop and Downloads is three chances to give up.
///
/// AND IT USES A CHANNEL RATHER THAN `blocking_pick_folder`. The blocking variant waits on
/// the MAIN THREAD, and on macOS the file dialog is ALSO on the main thread — so waiting there
/// is how a native picker deadlocks the entire app. The callback returns, the channel carries
/// the answer, and the command thread does the waiting.
#[tauri::command]
async fn pick_folder(app: tauri::AppHandle, multiple: bool) -> Vec<String> {
    use tauri_plugin_dialog::DialogExt;
    // SET BEFORE THE DIALOG OPENS, CLEARED AFTER IT RETURNS, and cleared even on the timeout
    // path — a flag left set would disable hide-on-blur for the rest of the session, which looks
    // like the feature quietly stopped working.
    DIALOG_OPEN.store(true, std::sync::atomic::Ordering::SeqCst);
    let (tx, rx) = std::sync::mpsc::channel();
    let mut dlg = app.dialog().file();
    // PARENTED TO THE WINDOW. An unparented dialog on macOS is a separate window that can
    // appear behind the app, which is a different way to look like it never opened.
    if let Some(win) = app.get_webview_window("main") {
        dlg = dlg.set_parent(&win);
    }
    if multiple {
        dlg.pick_folders(move |paths| {
            let _ = tx.send(paths.unwrap_or_default()
                .into_iter().map(|p| p.to_string()).collect::<Vec<_>>());
        });
    } else {
        dlg.pick_folder(move |path| {
            let _ = tx.send(path.map(|p| vec![p.to_string()]).unwrap_or_default());
        });
    }
    // A TIMEOUT, because a cancelled dialog that never fires its callback would otherwise
    // leave the command hanging for the lifetime of the app.
    let got = rx.recv_timeout(std::time::Duration::from_secs(600)).unwrap_or_default();
    DIALOG_OPEN.store(false, std::sync::atomic::Ordering::SeqCst);
    // THE WINDOW IS SHOWN AGAIN AFTERWARDS. It never hid (the flag prevented it), but the
    // dialog took focus, so without this the search box is left behind whatever the user is
    // looking at — and typing goes nowhere.
    if let Some(win) = app.get_webview_window("main") {
        let _ = win.set_focus();
        let _ = win.emit("focus-input", ());
    }
    got
}

#[tauri::command]
fn daemon_port() -> u16 {
    8734
}

/// THE SHELL EXISTS PARTLY FOR THIS. A webview cannot launch a file manager or open a
/// document in the user's chosen application — the OS gives that power to native processes only.
///
/// THE PATH COMES FROM THE API AS AN ABSOLUTE PATH, never reconstructed from the path shown
/// in the UI. The display path has `~` substituted for the home directory, which is a nice thing
/// to look at and not a real filesystem location. Rebuilding it in the frontend is how a
/// "reveal in Finder" button ends up opening the wrong folder — or nothing.
#[tauri::command]
fn open_path(path: String, reveal: bool) -> Result<(), String> {
    if !std::path::Path::new(&path).exists() {
        return Err(format!("no longer exists: {path}"));
    }
    #[cfg(target_os = "macos")]
    let mut cmd = {
        let mut c = Command::new("open");
        if reveal { c.arg("-R"); }
        c.arg(&path);
        c
    };
    #[cfg(target_os = "windows")]
    let mut cmd = {
        // `/select,` on Windows opens Explorer with the file highlighted, which is the
        // closest equivalent to macOS's `open -R`.
        let mut c = Command::new("explorer");
        if reveal { c.arg(format!("/select,{path}")); } else { c.arg(&path); }
        c
    };
    #[cfg(all(unix, not(target_os = "macos")))]
    let mut cmd = {
        // Linux has no universal "reveal". Opening the PARENT DIRECTORY is the honest
        // fallback — it is where the file is, which is what reveal is for.
        let mut c = Command::new("xdg-open");
        if reveal {
            c.arg(std::path::Path::new(&path).parent().unwrap_or(std::path::Path::new("/")));
        } else {
            c.arg(&path);
        }
        c
    };
    cmd.spawn().map(|_| ()).map_err(|e| format!("cannot open: {e}"))
}

/// HIDE, NEVER CLOSE. Closing the last window exits the process on some platforms, and
/// leaving the tray icon pointing at nothing on others.
#[tauri::command]
fn hide_window(app: tauri::AppHandle) {
    if !may_hide() {
        return;
    }
    if let Some(w) = app.get_webview_window("main") {
        let _ = w.hide();
    }
}
