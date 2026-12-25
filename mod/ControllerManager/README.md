# Controller Manager 2.6.1

Separate controller layouts for walking and driving, look sensitivity, and controller shortcuts for your other mods, in Borderlands 2 and Borderlands: The Pre-Sequel.

## Install

You need the [Willow2 Mod Manager](https://bl-sdk.github.io/willow2-mod-db/) for your game.

1. Close the game.
2. If you have an older version, delete the `ControllerManager` folder and `ControllerManager.sdkmod` from `sdk_mods`, whichever you have. Your settings are stored separately and are kept.
3. Download **one** of these from the [Releases page](https://github.com/PeytonBlakeslee/ControllerManager/releases). Both contain the same mod:
   - **`ControllerManager.sdkmod`** (recommended): put the file in the game's `sdk_mods` folder. Do not unzip it.
   - **ZIP**, the folder version: extract it into `sdk_mods`, so that `sdk_mods/ControllerManager/__init__.py` exists.
4. Start the game and open the Mods menu. Enable Controller Manager if it isn't already.

Do not install both: the game would only load the folder. Versions before 2.6.0 only come as a ZIP. GitHub's own "Source code" downloads can't be installed.

To uninstall, close the game and delete `ControllerManager.sdkmod` or the `ControllerManager` folder from `sdk_mods`.

## Walking and Driving

Turn on **Use Custom Bindings** (off by default) to use your own layouts. They switch automatically when you enter or leave a vehicle.

1. Open **Walking** or **Driving** in the mod's menu.
2. Select an action to give it another button, set it to **Unbound**, or go back to **Default**.
3. Adjust the look sensitivity: hip-fire and aiming for Walking, looking around for Driving. It goes from 0.00 to 5.00 and starts at 1.00. It only affects the stick, not the mouse.

## Menu controls

- **A or Enter** changes a button, **X or Delete** unbinds it, **Y or Backspace** restores the default.
- **D-pad Left/Right** adjusts a sensitivity, **Y or Backspace** sets it back to 1.00.
- **B** goes back to the categories.
- **Auto-Swap Conflicts** (on by default) gives the old button to an action whose button you just took. When off, that action becomes unbound.
- Resets ask for confirmation.

## Mod shortcuts

**Mod Shortcuts** puts actions of your other mods on controller buttons. This works with **Use Custom Bindings** off, as long as Controller Manager is enabled.

1. Pick the mod and the action, then choose **Change**.
2. Choose **Start**, **Back** or **No modifier**, then press a button. **Y** clears the shortcut.
3. While playing, hold Start or Back before pressing the button. Pressed on their own they still open their menus.

A shortcut takes precedence over what the button normally does. A shortcut that is already in use moves to the new action, and a message says what changed. Shortcuts pause in menus, loading screens and cinematics. Combinations other than Start or Back plus a button are not supported. The actions of a disabled mod usually don't work, and restrictions of the other mod, such as being host only, still apply.

## Settings and resets

- **Reset Walking Settings** and **Reset Driving Settings** restore that layout and its sensitivities.
- **Reset All Controller Settings** restores both layouts, all sensitivities and all shortcuts, and turns Use Custom Bindings off.
- **Retry Pending Binding Restore** puts the game's own buttons back if that was interrupted while turning the mod off.

If `ControllerManager.json` in `sdk_mods/settings` is ever unreadable, the mod starts with defaults and keeps the original as `ControllerManager.json.corrupt`.

## If something goes wrong

- **"! Controller Manager Needs Attention" in the menu:** select it to read why the mod stopped or paused.
- **Bindings don't apply:** make sure the mod is enabled and Use Custom Bindings is on, and let go of all buttons.
- **A shortcut does nothing:** check that the other mod is enabled and that the action works right now.
- **A button seems stuck:** cancel any open dialog and let go of all buttons. If that doesn't help, turn the mod off, use Retry Pending Binding Restore, or restart the game.
- **Anything else:** [Report it](https://github.com/PeytonBlakeslee/ControllerManager/issues) with the game, what you did, whether you were alone or in co-op, and the matching lines from `Binaries/Win32/Plugins/unrealsdk.log`. Remove personal names and paths first.

## Compatibility

Borderlands 2 and Borderlands: The Pre-Sequel on Windows, in single player. It only changes your own controls. Co-op is untested. It works together with Controller Deadzone Control. Do not use it alongside the older Controller Customizer or Controller Binds mods. Proton and Wine are untested.
