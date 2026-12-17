#!/usr/bin/env bash
# Clipwright installer for macOS and Linux.
#
#   curl -fsSL https://clipwright-ten.vercel.app/install.sh | bash
#
# Installs (or updates) Clipwright into ~/Clipwright, sets up what it needs
# (Python, ffmpeg, Deno, yt-dlp, Whisper), adds a "clipwright" command and an app
# shortcut, then starts it. Run it again any time to update. Your videos,
# settings and downloads are kept.
set -euo pipefail

REPO="${CLIPWRIGHT_REPO:-ahomsi0/clipwright}"
BRANCH="${CLIPWRIGHT_BRANCH:-main}"
DEST="${CLIPWRIGHT_HOME:-$HOME/Clipwright}"
OS="$(uname -s)"

bold() { printf '\033[1m%s\033[0m\n' "$*"; }
say()  { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31mError:\033[0m %s\n' "$*" >&2; exit 1; }
has()  { command -v "$1" >/dev/null 2>&1; }

bold "Installing Clipwright into $DEST"

# ---------------------------------------------------------------- system tools
py_ok() { "$1" -c 'import sys, venv; sys.exit(0 if sys.version_info >= (3, 9) else 1)' >/dev/null 2>&1; }

if [ "$OS" = "Darwin" ]; then
  if ! has brew; then
    for b in /opt/homebrew/bin/brew /usr/local/bin/brew; do [ -x "$b" ] && eval "$("$b" shellenv)"; done
  fi
  has brew || die "Clipwright uses Homebrew to install ffmpeg on a Mac.
  Install Homebrew first (one line, from https://brew.sh), then run this installer again."
  # Homebrew's plain ffmpeg can't burn in subtitles; ffmpeg-full can (it has libass).
  if ! brew list --formula ffmpeg-full >/dev/null 2>&1; then
    say "Installing ffmpeg (full build, with subtitle support)…"
    brew install ffmpeg-full
  fi
  if ! has deno; then say "Installing Deno (yt-dlp needs it to read YouTube)…"; brew install deno; fi
  PY=""
  for c in python3.13 python3.12 python3.11 python3.10 python3 /opt/homebrew/bin/python3 /usr/local/bin/python3; do
    if has "$c" && py_ok "$c"; then PY="$(command -v "$c")"; break; fi
  done
  if [ -z "$PY" ]; then say "Installing Python…"; brew install python; PY="$(brew --prefix)/bin/python3"; fi

elif [ "$OS" = "Linux" ]; then
  missing=()
  has python3 && py_ok python3 || missing+=(python3)
  python3 -c "import ensurepip" >/dev/null 2>&1 || missing+=(python3-venv)
  has ffmpeg || missing+=(ffmpeg)
  if [ ${#missing[@]} -gt 0 ]; then
    say "Installing ${missing[*]} (you may be asked for your password)…"
    if has apt-get; then sudo apt-get update -qq && sudo apt-get install -y python3 python3-venv python3-pip ffmpeg
    elif has dnf; then sudo dnf install -y python3 ffmpeg || die "Install ffmpeg (on Fedora it comes from RPM Fusion), then run again."
    elif has pacman; then sudo pacman -S --needed --noconfirm python ffmpeg
    elif has zypper; then sudo zypper install -y python3 ffmpeg
    else die "Please install python3 (3.9+), python3-venv and ffmpeg, then run this again."
    fi
  fi
  PY="$(command -v python3)"
  if ! has deno && [ ! -x "$HOME/.deno/bin/deno" ]; then
    say "Installing Deno (yt-dlp needs it to read YouTube)…"
    has unzip || { has apt-get && sudo apt-get install -y unzip; } || true
    curl -fsSL https://deno.land/install.sh | sh -s -- -y --no-modify-path >/dev/null
  fi
else
  die "This installer is for macOS and Linux. On Windows use install.ps1 (see the website)."
fi

# ---------------------------------------------------------------- app files
mkdir -p "$DEST"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
if [ -n "${CLIPWRIGHT_SRC:-}" ]; then
  SRC="$CLIPWRIGHT_SRC"            # install from a local copy (for testing)
else
  say "Downloading Clipwright…"
  curl -fsSL "https://codeload.github.com/$REPO/tar.gz/refs/heads/$BRANCH" | tar -xz -C "$TMP"
  SRC="$(find "$TMP" -mindepth 1 -maxdepth 1 -type d | head -n 1)"
fi
[ -f "$SRC/server.py" ] || die "Download looks incomplete (no server.py)."
cp "$SRC/server.py" "$SRC/captions.py" "$SRC/transcribe.py" "$SRC/requirements.txt" "$DEST/"
mkdir -p "$DEST/static" && cp -R "$SRC/static/." "$DEST/static/"

# ---------------------------------------------------------------- python packages
if [ ! -x "$DEST/.venv/bin/python" ]; then
  say "Creating a private Python environment…"
  "$PY" -m venv "$DEST/.venv"
fi
say "Installing yt-dlp and Whisper (first time takes a few minutes)…"
"$DEST/.venv/bin/python" -m pip install --quiet --upgrade pip
"$DEST/.venv/bin/python" -m pip install --quiet --upgrade -r "$DEST/requirements.txt"

# ---------------------------------------------------------------- save folder (first install only)
if [ ! -f "$DEST/settings.json" ]; then
  if [ "$OS" = "Darwin" ]; then OUT="$HOME/Movies/Clipwright"; else OUT="$HOME/Videos/Clipwright"; fi
  mkdir -p "$OUT"
  "$DEST/.venv/bin/python" -c 'import json, sys; json.dump({"out_dir": sys.argv[2]}, open(sys.argv[1], "w"))' \
    "$DEST/settings.json" "$OUT"
fi

# ---------------------------------------------------------------- launchers
cat > "$DEST/clipwright" <<'EOF'
#!/usr/bin/env bash
# Start Clipwright (opens it in your browser). Run with --no-browser to only start the server.
cd "$(dirname "$(readlink -f "$0" 2>/dev/null || python3 -c 'import os,sys;print(os.path.realpath(sys.argv[1]))' "$0")")"
export PATH="$HOME/.deno/bin:$PATH"
exec ./.venv/bin/python server.py "$@"
EOF
chmod +x "$DEST/clipwright"
if [ -n "${CLIPWRIGHT_NO_SHORTCUTS:-}" ]; then
  :   # testing: leave the system alone
elif [ "$OS" = "Darwin" ]; then
  mkdir -p "$HOME/.local/bin" && ln -sf "$DEST/clipwright" "$HOME/.local/bin/clipwright"
  # a double-clickable app in ~/Applications (shows in Launchpad and Spotlight)
  APPDIR="$HOME/Applications/Clipwright.app"
  mkdir -p "$APPDIR/Contents/MacOS" "$APPDIR/Contents/Resources"
  cat > "$APPDIR/Contents/MacOS/Clipwright" <<EOF
#!/usr/bin/env bash
export PATH="/opt/homebrew/bin:/usr/local/bin:\$HOME/.deno/bin:\$PATH"
exec "$DEST/clipwright" >> "$DEST/clipwright.log" 2>&1
EOF
  chmod +x "$APPDIR/Contents/MacOS/Clipwright"
  cat > "$APPDIR/Contents/Info.plist" <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleName</key><string>Clipwright</string>
  <key>CFBundleDisplayName</key><string>Clipwright</string>
  <key>CFBundleIdentifier</key><string>app.clipwright.launcher</string>
  <key>CFBundleExecutable</key><string>Clipwright</string>
  <key>CFBundleIconFile</key><string>AppIcon</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>LSUIElement</key><false/>
</dict></plist>
EOF
  # icon from the app's logo (best effort: needs Quick Look and iconutil, both built into macOS)
  if [ -f "$DEST/static/favicon.svg" ] && has qlmanage && has iconutil; then
    ( cd "$TMP" && qlmanage -t -s 1024 -o . "$DEST/static/favicon.svg" >/dev/null 2>&1 \
      && mkdir -p icon.iconset \
      && for s in 16 32 128 256 512; do
           sips -z $s $s favicon.svg.png --out "icon.iconset/icon_${s}x${s}.png" >/dev/null
           sips -z $((s*2)) $((s*2)) favicon.svg.png --out "icon.iconset/icon_${s}x${s}@2x.png" >/dev/null
         done \
      && iconutil -c icns icon.iconset -o "$APPDIR/Contents/Resources/AppIcon.icns" ) || true
  fi
else
  mkdir -p "$HOME/.local/bin" && ln -sf "$DEST/clipwright" "$HOME/.local/bin/clipwright"
  mkdir -p "$HOME/.local/share/applications"
  cat > "$HOME/.local/share/applications/clipwright.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Clipwright
Comment=Cut videos into shorts, with subtitles
Exec=$DEST/clipwright
Icon=$DEST/static/favicon.svg
Terminal=false
Categories=AudioVideo;Video;
EOF
fi

# ---------------------------------------------------------------- start it
say "Starting Clipwright…"
if [ -z "${CLIPWRIGHT_NO_START:-}" ]; then
  nohup "$DEST/clipwright" >> "$DEST/clipwright.log" 2>&1 &
fi

echo
bold "Clipwright is installed."
echo "  It opens in your browser at http://127.0.0.1:8765"
if [ "$OS" = "Darwin" ]; then
  echo "  Next time, open it from Launchpad / Spotlight (\"Clipwright\"), or run: clipwright"
else
  echo "  Next time, open it from your apps menu, or run: clipwright"
fi
case ":$PATH:" in *":$HOME/.local/bin:"*) ;; *)
  echo "  (To use the clipwright command, add ~/.local/bin to your PATH.)";;
esac
echo "  Update any time by running this installer again."
