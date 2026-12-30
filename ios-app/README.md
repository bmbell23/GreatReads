# GreatReads for iOS

A thin Swift app around the GreatReads web pages, the iOS counterpart of `simple-app/`.
Needs iOS 17 or later, and Tailscale connected on the device.

- **Open it:** `ios-app/GreatReads.xcodeproj` in Xcode on a Mac. To run on a device, pick your
  Apple account under Signing & Capabilities.
- **Server address:** in `WebViewController.swift` *and* `Info.plist` (iOS only allows plain http
  to addresses listed there).
- **Icon:** `python3 scripts/gen-icons.py --ios`, from `assets/app-icon.png`.
- **CI:** `.github/workflows/ios.yml` compiles it and runs it in a simulator against a stub page;
  screenshots are attached to each run.
