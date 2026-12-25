# Changelog

## 2.6.1

Using a shortcut with Start or Back held no longer opens a menu on release. Retry Pending Binding Restore now restarts the wait for released buttons if a callback stops.

## 2.6.0

Changes since 1.0.0.

Largely rewritten, for Borderlands 2 and The Pre-Sequel. Your settings are kept.

### Install
- Available as a single `ControllerManager.sdkmod` file, or as a ZIP with the mod's folder. Use only one. **Delete the old `sdk_mods/ControllerManager` folder first**, or the game may keep loading the old version.

### New
- The Pre-Sequel is supported.
- Y resets a sensitivity, and keyboard users can use Delete and Backspace.
- "Needs Attention" in the menu explains why the mod stopped or paused.

### Fixed
- Look sensitivity no longer affects the mouse, the pull of aim assist or the automatic centering of the vehicle camera.
- One error no longer stops the mod. If it does stop, it still starts enabled next time.
- Unreadable settings are kept as `ControllerManager.json.corrupt` instead of being overwritten.
- An edit is kept when saving fails, and saved again later.
- Buttons are put back more reliably after travel, a restart or an interrupted change.

### Changed
- Giving a shortcut that is already in use to another action now works, and a message says what changed.
- Shortcuts of mods you have removed no longer block a button.
- Look sensitivity costs nothing while every value is 1.00.

## 1.0.0

See the [release notes](https://github.com/PeytonBlakeslee/ControllerManager/releases/tag/v1.0.0).
