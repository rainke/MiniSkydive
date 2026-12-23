#!/bin/bash
# Build MiniSkydive.app into app/build/ and register the local Python brain path.
set -eu
cd "$(dirname "$0")/.."
ROOT="$(cd .. && pwd)"

CONFIG="${SKYDIVE_CONFIG:-release}"
ARCH="${SKYDIVE_ARCH:-$(uname -m)}"
SIGN_ID="${SKYDIVE_SIGN_ID:-}"
if [ -z "$SIGN_ID" ]; then
  # Reuse a stable local signing identity so macOS TCC keeps permissions across rebuilds.
  # Ad-hoc signatures hash the binary, so every rebuild looks like a brand-new app.
  IDENTITIES="$(security find-identity -v -p codesigning 2>/dev/null || true)"
  if printf '%s\n' "$IDENTITIES" | grep -q '"Skydive-Agent Dev"'; then
    SIGN_ID="Skydive-Agent Dev"
  else
    SIGN_ID="$(printf '%s\n' "$IDENTITIES" | awk -F'"' '/"Apple Development: /{print $2; exit}')"
    if [ -z "$SIGN_ID" ]; then
      SIGN_ID="$(printf '%s\n' "$IDENTITIES" | awk -F'"' '/"Developer ID Application: /{print $2; exit}')"
    fi
  fi
fi
OUT="${SKYDIVE_BUNDLE_OUT:-build}"

mkdir -p "$OUT"
stage="$(mktemp -d "$OUT/.bundle.XXXXXXXX")"
trap 'rm -rf "$stage"' EXIT
build_with_swiftpm() {
  echo "==> Building MiniSkydiveApp with SwiftPM ($CONFIG, arch=$ARCH)"
  swift build -c "$CONFIG" --arch "$ARCH" --product MiniSkydiveApp &&
    BIN="$(swift build -c "$CONFIG" --arch "$ARCH" --show-bin-path)"
}

if [[ ${SKYDIVE_USE_SWIFTC:-0} != 1 ]] && build_with_swiftpm 2>"$stage/swiftpm.log"; then
  cat "$stage/swiftpm.log" >&2
else
  if [[ -s "$stage/swiftpm.log" ]]; then
    if grep -q '^dyld\[' "$stage/swiftpm.log"; then
      echo "==> SwiftPM failed to load (dyld). Falling back to the Swift compiler." >&2
    else
      cat "$stage/swiftpm.log" >&2
    fi
  fi
  echo "==> Building MiniSkydiveApp with swiftc ($CONFIG, arch=$ARCH)"
  BIN="$stage"
  target="${ARCH}-apple-macosx13.0"
  SDKROOT="$(xcrun --show-sdk-path)"
  # CLT can have a newer, incompatible beta SDK next to its supported SDK.
  # Use the toolchain's default symlink if xcrun selected that newer SDK.
  default_sdk="$(dirname "$SDKROOT")/MacOSX.sdk"
  if [[ -d "$default_sdk" && ! "$SDKROOT" -ef "$default_sdk" ]] &&
     ! swiftc -sdk "$SDKROOT" -target "$target" -typecheck - </dev/null >/dev/null 2>&1; then
    SDKROOT="$default_sdk"
  fi
  export SDKROOT
  flags=(-sdk "$SDKROOT" -target "$target" -swift-version 5 -I "$BIN")
  if [[ "$CONFIG" == debug ]]; then
    flags+=(-Onone -g -D DEBUG)
  else
    flags+=(-O)
  fi
  shopt -s nullglob
  for module in MiniSkydiveKit; do
    echo "==> Compiling $module"
    swiftc "${flags[@]}" -module-name "$module" -parse-as-library \
      -emit-module -emit-module-path "$BIN/$module.swiftmodule" \
      -emit-library -static -o "$BIN/lib$module.a" Sources/"$module"/*/*.swift
  done
  swiftc "${flags[@]}" -module-name MiniSkydiveApp Sources/MiniSkydiveApp/*.swift \
    -L "$BIN" -lMiniSkydiveKit -framework ScreenCaptureKit \
    -framework AVFoundation -framework ApplicationServices -framework AppKit \
    -framework Carbon -framework Security -framework Metal -framework MetalKit \
    -framework QuartzCore -framework CoreText -framework NaturalLanguage -o "$BIN/MiniSkydiveApp"
fi

APP="$OUT/MiniSkydive.app"
rm -rf "$APP" "$OUT/Skydive-Agent.app"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cp "$BIN/MiniSkydiveApp" "$APP/Contents/MacOS/MiniSkydive"
cp "Resources/MiniSkydive-Info.plist" "$APP/Contents/Info.plist"
if [ ! -f "Resources/AppIcon.icns" ] && [ -x "$ROOT/.venv/bin/python" ]; then
  "$ROOT/.venv/bin/python" "scripts/make_icon.py"
fi
if [ -f "Resources/AppIcon.icns" ]; then
  cp "Resources/AppIcon.icns" "$APP/Contents/Resources/AppIcon.icns"
fi
if [ -f "Resources/BrandMark.png" ]; then
  cp "Resources/BrandMark.png" "$APP/Contents/Resources/BrandMark.png"
fi
printf 'APPL????' > "$APP/Contents/PkgInfo"

if [ -n "$SIGN_ID" ]; then
  echo "==> Codesigning with stable identity: $SIGN_ID"
  codesign --force --options runtime --entitlements "Resources/MiniSkydive.entitlements" --sign "$SIGN_ID" "$APP"
else
  echo "==> WARNING: no stable signing identity found; falling back to ad-hoc signing (macOS will re-prompt for permissions after each rebuild)"
  codesign --force --options runtime --entitlements "Resources/MiniSkydive.entitlements" --sign - "$APP"
fi
codesign --verify --strict "$APP"
plutil -lint "$APP/Contents/Info.plist" >/dev/null

# Register the project root & venv Python so MiniSkydive.app always finds its brain
if [ "${SKYDIVE_SKIP_BRAIN_JSON:-0}" != "1" ]; then
  SUPPORT_DIR="$HOME/Library/Application Support/Skydive-Agent"
  mkdir -p "$SUPPORT_DIR"
  cat > "$SUPPORT_DIR/brain.json" <<JSON
{
  "python": "$ROOT/.venv/bin/python",
  "root": "$ROOT"
}
JSON
  echo "==> done: $APP (arch=$ARCH)"
  echo "    registered brain: $ROOT/.venv/bin/python"
else
  echo "==> done: $APP (arch=$ARCH)"
fi
