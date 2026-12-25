![Controller Manager](assets/banner.svg)

[![Latest release](https://img.shields.io/github/v/release/PeytonBlakeslee/ControllerManager?label=release)](https://github.com/PeytonBlakeslee/ControllerManager/releases/latest) ![Games: Borderlands 2 and The Pre-Sequel](https://img.shields.io/badge/games-BL2%20%7C%20TPS-orange) [![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

Separate controller layouts for walking and driving, look sensitivity, and controller shortcuts for your other mods, in Borderlands 2 and Borderlands: The Pre-Sequel.

**[Download](https://github.com/PeytonBlakeslee/ControllerManager/releases/latest)** · [Installation](#installation) · [User guide](mod/ControllerManager/README.md) · [Report a problem](https://github.com/PeytonBlakeslee/ControllerManager/issues)

## Features

- Separate button layouts for **Walking** and **Driving**, switched automatically.
- Horizontal and vertical look sensitivity for hip-fire, aiming and vehicles.
- Controller shortcuts for actions of your other mods, optionally held with **Start** or **Back**.
- Your keyboard controls are not changed.

## Installation

You need the [Willow2 Mod Manager](https://bl-sdk.github.io/willow2-mod-db/) for your game.

1. Close the game.
2. If you have an older version, delete the `ControllerManager` folder and `ControllerManager.sdkmod` from `sdk_mods`, whichever you have. Your settings are stored separately and are kept.
3. Download **one** of these from the [Releases page](https://github.com/PeytonBlakeslee/ControllerManager/releases). Both contain the same mod:
   - **`ControllerManager.sdkmod`** (recommended): put the file in the game's `sdk_mods` folder. Do not unzip it.
   - **ZIP**, the folder version: extract it into `sdk_mods`, so that `sdk_mods/ControllerManager/__init__.py` exists.
4. Start the game and open the Mods menu. Enable Controller Manager if it isn't already.

Do not install both: the game would only load the folder. Versions before 2.6.0 only come as a ZIP. GitHub's own "Source code" downloads can't be installed.

## Main settings

| Setting | Default | What it does |
| --- | --- | --- |
| Use Custom Bindings | Off | Turns on your own Walking and Driving layouts. |
| Look sensitivities | 1.00 | Horizontal and vertical, from 0.00 to 5.00, for hip-fire, aiming and vehicles. |
| Auto-Swap Conflicts | On | Gives the old button to an action whose button you just took. |
| Mod Shortcuts | None | Puts actions of your other mods on controller buttons. |

The [user guide](mod/ControllerManager/README.md) explains every setting and what to do when something goes wrong.

## Compatibility

Borderlands 2 and Borderlands: The Pre-Sequel on Windows, in single player. It only changes your own controls. Co-op is untested. It works together with Controller Deadzone Control. Do not use it alongside the older Controller Customizer or Controller Binds mods. Proton and Wine are untested.

## More

[User guide](mod/ControllerManager/README.md) · [Changelog](CHANGELOG.md) · [Report a problem](https://github.com/PeytonBlakeslee/ControllerManager/issues) · [MIT license](LICENSE) · [Third-party notices](THIRD_PARTY_NOTICES.md)

This is an unofficial mod, not affiliated with Gearbox or 2K.

<details>
<summary>Other mods for Borderlands 2 and The Pre-Sequel</summary>

- [Auto Pickup](https://github.com/PeytonBlakeslee/AutoPickup)
- [Controller Deadzone Control](https://github.com/PeytonBlakeslee/ControllerDeadzone)
- [Loot Recovery](https://github.com/PeytonBlakeslee/LootRecovery)
- [No Warp Tunnel](https://github.com/PeytonBlakeslee/NoWarpTunnel)
- [OmniMovement](https://github.com/PeytonBlakeslee/OmniMovement)

</details>