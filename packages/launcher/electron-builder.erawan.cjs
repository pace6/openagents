// The Mac app Pixel Team: upstream's build settings with this build's name,
// address and icons, no update feed and no signing identity of upstream's.
// Run through scripts/build-erawan-mac.sh, which packs the fork's agent core.
const { build } = require("./package.json")

module.exports = {
  ...build,
  appId: "cloud.erawan.pixelteam.mac",
  productName: "Pixel Team",
  artifactName: "PixelTeam-${version}-${arch}.${ext}",
  extraMetadata: { name: "pixelteam-mac", version: process.env.PIXELTEAM_VERSION || "0.1.0" },
  extraResources: [
    { from: "assets/erawan", to: "assets", filter: ["tray-icon*.png"] },
    { from: "../../workspace/frontend/dist-desktop", to: "workspace" },
  ],
  // The door's sign-in comes back to pixelteam://auth.
  protocols: [{ name: "Pixel Team", schemes: ["pixelteam"] }],
  directories: { buildResources: "assets", output: "dist-erawan" },
  mac: {
    ...build.mac,
    target: ["dir"],
    icon: "assets/erawan/icon.icns",
    category: "public.app-category.business",
    // "-" signs for this Mac only (ad hoc). Giving the app to other people
    // needs a Developer ID and notarizing.
    identity: process.env.PIXELTEAM_MAC_IDENTITY || "-",
    notarize: false,
  },
  publish: null,
}
