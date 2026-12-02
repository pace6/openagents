#!/usr/bin/env bash
# Builds the Mac app Pixel Team into dist-erawan/ (see "The Mac app" in
# workspace/README-erawan.md). Nothing is uploaded or installed.
set -euo pipefail
cd "$(dirname "$0")/.."

npm ci
npm --prefix ../../workspace/frontend ci

# The core packaged with the app is the fork's, never npm's: npm's skips the
# fork's permission checks for agents on a person's machine.
core=node_modules/@openagents-org/agent-launcher
npm --prefix ../agent-connector ci --omit=dev --ignore-scripts
pack=$(mktemp -d)
trap 'rm -rf "$pack"' EXIT
(cd ../agent-connector && npm pack --silent --pack-destination "$pack" >/dev/null)
rm -rf "$core" && mkdir -p "$core"
tar -xzf "$pack"/*.tgz -C "$core" --strip-components=1
version=$(node -p "require('./$core/package.json').version")
case "$version" in
  *-erawan.*) echo "core $version" ;;
  *) echo "Not the fork core: $version" >&2; exit 1 ;;
esac

npm run build
npx electron-builder --config electron-builder.erawan.cjs --mac --"${1:-arm64}" --publish never
