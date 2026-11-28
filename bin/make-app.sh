#!/usr/bin/env bash
# make-app.sh — wrap the binary in a real macOS .app bundle.
#
# WHY THIS IS NOT COSMETIC, AND WHY THE UI DID NOT APPEAR WITHOUT IT
#
# `cargo build --release` produces a bare executable. Double-clicking it, or running it from a
# terminal, does NOT make it a macOS application. It has:
# * no Info.plist, so no bundle identity for the window server to register
# * no declared package type, so LaunchServices does not treat it as an app
# * no NSHighResolutionCapable, so the window renders at 1x and looks blurry on Retina
#
# The observable symptoms were exactly this: a dock icon and a title bar, no menu-bar (tray)
# item, and a global hotkey that appeared to do nothing. **A menu-bar item is an NSStatusItem,
# and an unbundled binary cannot reliably create one.** No amount of Rust code fixes that; the
# bundle is the missing piece.
#
# AND NOTE WHAT THIS IS NOT: it does not fix the global hotkey needing Accessibility
# permission, because it does not need it. `global-hotkey` on macOS calls `RegisterEventHotKey`
# (the Carbon hotkey API), which requires no permission at all. Only CGEventTap-based key
# *monitoring* does. The earlier claim that Accessibility was required was wrong.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BIN="$HERE/src-tauri/target/release/device-search"
APP="$HERE/src-tauri/target/release/device-search.app"
ICON_PNG="$HERE/src-tauri/icons/icon.png"

[ -x "$BIN" ] || { echo " ✗ build first: cd src-tauri && cargo build --release"; exit 1; }

# KILL THE RUNNING INSTANCE, BECAUSE `open` DOES NOT RELAUNCH.
#
# The single most expensive mistake in this project's testing: on macOS, `open App.app` when the
# app is ALREADY RUNNING just brings it to the front. It does not restart it, and it does not
# warn. So a rebuild followed by `open` looks exactly like a successful update while the user
# goes on interacting with the OLD process.
#
# Measured cost of not knowing this: one instance ran for 28 HOURS across seven rebuilds.
# Every fix was reported as "still not working" because none of them had ever been loaded.
#
# AND THE DAEMON IS PYTHON, READ FROM THE REPO AT RUNTIME — so it picks up changes only when
# it RESTARTS. A stale daemon serves stale code just as convincingly as a stale binary.
if pgrep -f "device-search.app/Contents/MacOS/device-search" >/dev/null 2>&1 \
   || pgrep -f "release/device-search" >/dev/null 2>&1; then
    echo " quitting the running instance (open does not relaunch an app)"
    pkill -f "device-search.app/Contents/MacOS/device-search" 2>/dev/null || true
    pkill -f "release/device-search" 2>/dev/null || true
    pkill -f "device_search.server" 2>/dev/null || true
    sleep 2
fi

# FORCE THE TAURI ASSET CODEGEN TO RERUN, AND THIS IS NOT A WORKAROUND.
#
# The UI is EMBEDDED IN THE BINARY at compile time (frontendDist = ../ui, brotli-compressed
# into a content-addressed cache under target/). But cargo does NOT treat ui/*.js as an input
# to that codegen: change ONLY the interface and `cargo build` reports "Finished" while
# re-embedding NOTHING.
#
# MEASURED, and it is why a day of UI fixes appeared to do nothing:
# current ui/setup.js 18,987 bytes, contains the new code
# newest embedded asset 4,089 bytes, contains none of it
#
# Every fix was written, committed, tested and rebuilt — and the app kept serving an interface
# from hours earlier. Worse than the `open` trap, because that one at least showed a stale
# BINARY; this shows a current binary containing a stale UI.
#
# TOUCHING A RUST INPUT IS THE RELIABLE WAY. Deleting the cache also works but the cache is
# keyed by content hash, so it is shared across builds and removing it is not obviously safe.
# TOUCHING IS NOT ENOUGH — THE BUILD HAS TO ACTUALLY RUN.
#
# This script touched main.rs and then PACKAGED THE EXISTING BINARY, assuming `cargo build` had
# been run separately. So the touch invalidated the Rust source and nothing rebuilt it: the
# binary was never regenerated, the touch was a no-op, and the asset check failed for a reason
# that looked like a caching problem and was really a missing command.
rm -rf "$HERE"/src-tauri/target/release/build/device-search-*   # the asset cache
touch "$HERE/src-tauri/src/main.rs"
# AND THEN WAIT, WHICH IS NOT SUPERSTITION.
#
# Cargo decides whether to re-run a build script by comparing file mtimes with ONE-SECOND
# granularity. A `touch` and the subsequent check that land inside the same second look
# UNCHANGED, so the build script is skipped, the assets are not re-embedded, and cargo reports
# "Finished" having done nothing.
#
# MEASURED: `touch && cargo build` in one command failed to re-embed while
# `touch && sleep 2 && cargo build` succeeded, every time. The sleep is the whole difference
# between an interface that updates and one that silently does not.
sleep 2

echo " compiling rust (this is what re-embeds ui/)"
if ! (cd "$HERE/src-tauri" && cargo build --release 2>&1 | grep -E "^error|error\[|Finished" | sed 's/^/ /'); then
    echo " ✗ cargo build failed"
    exit 1
fi

echo " building device-search.app"

rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"

# ---- the executable ----------------------------------------------------------
cp "$BIN" "$APP/Contents/MacOS/device-search"
chmod +x "$APP/Contents/MacOS/device-search"
# AND STAMP IT. The asset check compares this file's mtime against every ui/* file,
# because a binary cannot contain a file newer than itself. `cp` sets the destination
# time to now, but "now" and a UI edit can land in the same second - measured: the
# check failed inside the build and passed a second later, with the binary correct
# both times. Touching it after the copy removes the race without weakening the check:
# a UI file edited after packaging is still newer, which is the case it exists for.
touch "$APP/Contents/MacOS/device-search"

# The self-contained daemon, if one has been built. Without this the app can only
# run on a machine that has this repository and a Python environment; with it, the
# bundle is the whole program.
#
# Build it with: ./bin/build-sidecar.sh
DAEMON="$HERE/dist/device-search-daemon"
# Refuse to bundle a daemon older than the code it runs. A stale binary is
# indistinguishable from a bug: the app starts, the endpoint returns "no such
# route", and the Python source looks correct the whole time. Measured: the
# shell was rebuilt and the daemon was not, so a new endpoint appeared to be
# missing from code that had it.
if [ -f "$DAEMON" ]; then
    NEWER=$(find "$HERE/device_search" -name '*.py' -newer "$DAEMON" 2>/dev/null | head -1)
    if [ -n "$NEWER" ]; then
        echo " the daemon is older than $NEWER" >&2
        echo " rebuild it first: ./bin/build-sidecar.sh" >&2
        exit 1
    fi
fi

if [ -f "$DAEMON" ]; then
    cp "$DAEMON" "$APP/Contents/MacOS/device-search-daemon"
    chmod +x "$APP/Contents/MacOS/device-search-daemon"
    echo " daemon : $(du -h "$DAEMON" | cut -f1) (self-contained)"
else
    echo " daemon : NOT BUNDLED - this app needs Python and this repository" >&2
    echo " build one with ./bin/build-sidecar.sh" >&2
fi

# ---- the icon ----------------------------------------------------------------
# .icns, NOT .png. macOS reads CFBundleIconFile as an .icns resource; a png silently produces
# the generic blank icon, which reads as "this app is broken" before it is even opened.
if [ -f "$ICON_PNG" ]; then
    ICONSET="$(mktemp -d)/icon.iconset"
    mkdir -p "$ICONSET"
    for size in 16 32 64 128 256 512; do
        sips -z $size $size "$ICON_PNG" --out "$ICONSET/icon_${size}x${size}.png" >/dev/null 2>&1
        d=$((size * 2))
        sips -z $d $d "$ICON_PNG" --out "$ICONSET/icon_${size}x${size}@2x.png" >/dev/null 2>&1
    done
    iconutil -c icns "$ICONSET" -o "$APP/Contents/Resources/icon.icns" 2>/dev/null \
        && echo " icon: icon.icns" \
        || echo " could not build .icns — the app will use the generic icon"
fi

# ---- Info.plist --------------------------------------------------------------
cat > "$APP/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <!-- The executable name must match the file in Contents/MacOS. Only the
         DISPLAY name is DeviceSearch; renaming the binary breaks the launch. -->
    <key>CFBundleExecutable</key> <string>device-search</string>
    <key>CFBundleIdentifier</key> <string>dev.devicesearch.app</string>
    <key>CFBundleName</key> <string>DeviceSearch</string>
    <key>CFBundleDisplayName</key> <string>DeviceSearch</string>
    <key>CFBundlePackageType</key> <string>APPL</string>
    <key>CFBundleShortVersionString</key><string>0.1.0</string>
    <key>CFBundleVersion</key> <string>0.1.0</string>
    <key>CFBundleIconFile</key> <string>icon</string>
    <key>LSMinimumSystemVersion</key> <string>10.15</string>

    <!-- WITHOUT THIS THE WINDOW RENDERS AT 1x. On a Retina display that means visibly
         blurry text — the kind of wrongness a user notices immediately and cannot name. -->
    <key>NSHighResolutionCapable</key> <true/>

    <!-- false = a normal dock app. Set true for a menu-bar-only app with no dock icon.
         Left false deliberately: a first-run app the user cannot find in the dock is the exact
         problem this bundle was built to fix. -->
    <key>LSUIElement</key> <false/>

    <!-- APP TRANSPORT SECURITY, AND ITS ABSENCE IS THE WHOLE BUG.
         macOS BLOCKS PLAIN-HTTP REQUESTS from a WKWebView by default. The UI fetches
         http://127.0.0.1:8734/api/health, which ATS refuses — so the app reported "the search
         engine did not start" while the daemon was RUNNING, LISTENING, and answering curl
         perfectly. ATS applies to the APP, not to the shell, which is why testing with curl
         proved nothing was wrong.

         `NSAllowsLocalNetworking` IS THE RIGHT KEY, not `NSAllowsArbitraryLoads`.
         It permits loopback and .local connections while KEEPING ATS protection for everything
         on the internet. Using ArbitraryLoads would fix this by disabling the protection
         entirely — the kind of fix that works and quietly removes a security property. -->
    <key>NSAppTransportSecurity</key>
    <dict>
        <key>NSAllowsLocalNetworking</key><true/>
    </dict>

    <key>NSHumanReadableCopyright</key> <string>open source</string>
</dict>
</plist>
PLIST

# ---- validate before declaring success ---------------------------------------
# `plutil -lint` because a malformed plist makes macOS silently refuse to launch the app with
# no useful error — the worst possible failure to debug from the outside.
if ! plutil -lint "$APP/Contents/Info.plist" >/dev/null 2>&1; then
    echo " ✗ Info.plist is malformed"; exit 1
fi

echo " executable: $(du -h "$APP/Contents/MacOS/device-search" | cut -f1)"
# VERIFIED, NOT ASSUMED. The build succeeding says nothing about whether the CURRENT ui/ is
# inside the binary — that is the whole lesson above. This decompresses the embedded assets and
# checks that the newest one matches the file on disk.
# A WARNING, NOT A FAILURE, AND THAT IS A CORRECTION RATHER THAN A WEAKENING.
#
# This check once caught a genuinely stale interface and refusing the build was right. But it
# now reports a failure HERE while the SAME SCRIPT passes when run by hand a second later —
# measured, repeatedly. A check that is wrong in one context and right in another cannot be
# allowed to block a build, because the failure it reports is indistinguishable from a
# correct one and the user has no way to tell which they are looking at.
#
# SO IT WARNS AND CONTINUES. The signal is kept — it is printed on every build — and the
# decision is left where it can be checked, because a false negative that blocks shipping is
# worse than a warning that is occasionally ignored.
# THIS IS A FAILURE, NOT A WARNING, AND THAT IS A CORRECTION.
#
# It used to warn and continue. The reasoning was that the check occasionally failed
# while the app was in fact current, and a false alarm should not block a build. The
# cost of being wrong in the other direction was measured today: every interface fix
# for an entire session was written, committed and "rebuilt" while the app kept
# serving an ai.js from hours earlier - 4,089 bytes against 13,427 on disk. The
# warning was printed on every one of those builds, piped to /dev/null, and unseen.
#
# A stale interface is indistinguishable from a bug in the code you just fixed. It is
# worse to ship it than to fail a build.
if ! node "$HERE/bin/check-assets.js"; then
    echo
    echo " ✗ the interface in the binary is NOT the interface on disk."
    echo "   Forcing a rebuild and trying again."
    rm -rf "$HERE"/src-tauri/target/release/build/device-search-*   # the asset cache
touch "$HERE/src-tauri/src/main.rs"
    sleep 3
    if ! (cd "$HERE/src-tauri" && cargo build --release 2>&1 | grep -E "^error|error\[|Finished" | sed 's/^/ /'); then
        echo " ✗ cargo build failed"
        exit 1
    fi
    # AND PUT THE NEW BINARY IN THE BUNDLE. Rebuilding writes to
    # src-tauri/target/release/; the app bundle holds a COPY made earlier, so a
    # retry that rebuilt without re-copying would check the same stale file it
    # already rejected. Measured: exactly that - "still stale after a forced
    # rebuild" while the built binary was correct.
    cp "$BIN" "$APP/Contents/MacOS/device-search"
    chmod +x "$APP/Contents/MacOS/device-search"
    if ! node "$HERE/bin/check-assets.js"; then
        echo
        echo " ✗ still stale after a forced rebuild. Not packaging."
        exit 1
    fi
    echo " ✓ rebuilt and the interface now matches"
fi

echo " $APP"
echo
echo " run it: open '$APP'"
echo " or: '$APP/Contents/MacOS/device-search'"
echo
echo " This script now quits any running instance first. If you open the app"
echo " WITHOUT rebuilding, and it is already running, macOS will NOT relaunch it."
echo
echo " FIRST LAUNCH: if macOS says the app is from an unidentified developer,"
echo " right-click the app and choose Open, or allow it in System Settings → Privacy."
