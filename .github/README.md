<p align="center"><img src="images/liquid-glass/icon.png" width="160" alt="App icon: a glossy white F on a red body with a steel ring gear and a glass gear"></p>

# FreeCAD with a Liquid Glass interface

A personal, modified build of [FreeCAD](https://www.freecad.org) for the Mac. Its user interface is redesigned in the style of Apple's Liquid Glass.

> [!IMPORTANT]
> This is **not an official FreeCAD release**. It is not made, reviewed or endorsed by the FreeCAD project or the FreeCAD Project Association. For the official software go to [freecad.org](https://www.freecad.org) and [github.com/FreeCAD/FreeCAD](https://github.com/FreeCAD/FreeCAD). Please do not report problems of this build to them. See [Copyright and credits](#copyright-and-credits).

- **Based on** FreeCAD 27.1.0dev, upstream commit [`384dc89`](https://github.com/FreeCAD/FreeCAD/commit/384dc89369ae08e02e62a3e236ad3a9e4de2ae32).
- **Branch `main`:** the unmodified upstream source. **Branch `liquid-glass`:** the changes on top of it ([compare](https://github.com/azz-g1/FreeCAD-LiquidGlass/compare/main...liquid-glass)).
- The glass interface is an optional theme. FreeCAD's own themes are still there.

## Install

1. Download the `.dmg` file from the [Releases](https://github.com/azz-g1/FreeCAD-LiquidGlass/releases) page.
2. Open it and drag **FreeCAD Custom** to **Applications**. It has its own name and identifier, so it does not replace an installed FreeCAD.
3. In the preferences choose *General → Theme → **Liquid Glass Dark*** or ***Liquid Glass Light*** and restart the app.

The app needs macOS 26 or later on Apple silicon. It is not notarized by Apple, so macOS warns when a downloaded copy is opened for the first time. You can allow it in *System Settings → Privacy & Security*.

## Before and after

The "before" pictures show the FreeCAD Dark theme and the "after" pictures the Liquid Glass Dark theme, in the same build with the same file.

### Modeling

The tools sit in a fixed ribbon with their names instead of rows of icons, the panels are glass boxes, and the background of the 3D view is translucent.

| Before | After |
| :---: | :---: |
| ![Modeling before](images/liquid-glass/model-before.jpg) | ![Modeling after](images/liquid-glass/model-after.jpg) |

### Task panel

| Before | After |
| :---: | :---: |
| ![Task panel before](images/liquid-glass/task-before.jpg) | ![Task panel after](images/liquid-glass/task-after.jpg) |

### Start page

| Before | After |
| :---: | :---: |
| ![Start page before](images/liquid-glass/start-before.jpg) | ![Start page after](images/liquid-glass/start-after.jpg) |

### Spreadsheet

| Before | After |
| :---: | :---: |
| ![Spreadsheet before](images/liquid-glass/sheet-before.jpg) | ![Spreadsheet after](images/liquid-glass/sheet-after.jpg) |

### TechDraw

The drawing page stays white on purpose.

| Before | After |
| :---: | :---: |
| ![TechDraw before](images/liquid-glass/drawing-before.jpg) | ![TechDraw after](images/liquid-glass/drawing-after.jpg) |

### Preferences

| Before | After |
| :---: | :---: |
| ![Preferences before](images/liquid-glass/preferences-before.jpg) | ![Preferences after](images/liquid-glass/preferences-after.jpg) |

### Light theme

![Modeling with the light theme](images/liquid-glass/model-light-after.jpg)

## What changed

**Top**
- Own title bar: app and file name on the left; undo, redo and recompute on the right.
- A ribbon shows every tool with its icon and name, in groups. It scrolls sideways when the window is too narrow.
- Tabs switch between the tools of the workbench, View and Tools. Tools that every workbench has are icons in the first row.
- Short captions are shown whole.

**Accessibility**
- The ribbon works with the keyboard. F6 goes to its tabs and back. The arrow keys move between tools, Tab moves on to the next part, Space or Return uses a tool, Option-Down opens its menu and Escape returns to the 3D view.
- With *Reduce transparency* in the system settings, all glass becomes opaque right away.

**Side panels**
- Model, Tasks, View and Data are in a floating box with round corners and matching tabs.
- The property table is fully unfolded and has clearer rows. The fields for editing values are translucent.

**3D view**
- Glass background with 35 % of the theme color. The objects themselves look the same as before.
- Pictures saved from the 3D view keep their normal background.
- The buttons around the navigation cube no longer touch it.
- A new navigation style for the Apple mouse: drag with the left button to rotate, drag with the right button to zoom, swipe to pan.

**Bottom bar**
- Document tabs on the left; view size, navigation style, notifications and the Python console on the right.
- Without a 3D view, the chosen unit system is shown in place of the view size.

**Everything else**
- Dialogs, menus, buttons, fields, the splash screen and the CAM simulator follow the same style, dark and light.
- The Addon Manager shows the list of names in a quarter of the window and the details in the rest.
- The icons of the glass interface are drawn from SVG at the size of the screen, so they stay sharp.
- The checkbox on the start page that turns the page off is visible in the glass themes.
- New app icon, rendered in 3D from the FreeCAD logo and seen upright, from slightly above and from the right. It replaces the first version, which was tilted.
- The splash screen of the packed app shows this icon with the lines *26.3.0* and *Liquid Glass*. The window title says *FreeCAD 26.3.0 LG*. 26.3.0 is the official release that this build stands beside; the program itself is 27.1.0dev, as *About FreeCAD* says. A development build shows the plain logo and its real version.
- Alerts of macOS show the app icon. They showed a blue folder before.

**Speed**
- Menus that stay the same are no longer rebuilt when the workbench changes.
- The first opening of the preferences took about 6 seconds because of a font check. That delay is gone.

**Stability**
- An error in a button, window or event is shown in the report view. Before, it could close the app before the work was saved.
- Crashes with empty shapes, damaged files and drawings deleted while they are computed are fixed.
- The whole list, how the faults were found and what remains open: [stability report](STABILITY.md).

## Build

Built and tested only on macOS 27 with Apple silicon. You need [pixi](https://pixi.sh).

```bash
git submodule update --init --recursive
pixi run configure-release
pixi run build-release
pixi run freecad-release
```

To pack the build as an app in a `.dmg` file (needs Xcode for the icon):

```bash
package/bundle/osx/custom/create_dmg.sh
```

## Where the code is

| Files | Purpose |
| --- | --- |
| `src/Gui/GlassChrome.*`, `GlassChromeMac.mm` | Glass behind windows, panels and menus |
| `src/Gui/RibbonBar.*`, `RibbonKeyboard.*`, `SideScroller.*` | Ribbon, its use with the keyboard, and sideways scrolling |
| `src/Gui/TitleBar.*`, `DocumentTabs.*`, `SegmentedControl.*` | Title bar, document tabs and panel tabs |
| `src/Gui/View3DInventorViewer.*`, `SoCoverageBlendElement.*` | Translucent background of the 3D view |
| `src/Gui/Navigation/AppleMouseNavigationStyle.cpp` | Navigation style for the Apple mouse |
| `src/Gui/SvgIconEngine.*` | Sharp icons |
| `src/Gui/SplashScreen.*` | Splash screen |
| `src/Gui/Stylesheets/LiquidGlass.qss`, `parameters/Liquid Glass *.yaml` | Colors and shapes |
| `src/Base/UnhandledException.*`, `src/Base/QtGuard` | Safety net for errors in slots and event handlers |
| `package/bundle/osx/custom` | App icon, its Blender script, the lines on the splash screen and the `.dmg` script |
| `tests/src/Gui` | Tests of the interface, for example `RibbonBar.cpp`, `RibbonKeyboard.cpp` and `GlassPanels.cpp` |
| `src/Mod/AddonManager` | A submodule upstream; plain files here because they are modified |

## Tests

- Passed: Gui (347), Start (11), Spreadsheet (5) and CAM (172) unit tests, and the new tests of the ribbon, its use with the keyboard, the document tabs, the glass panels and the icons. All 20 workbenches open in the packed app.
- Of 16 tests for drawing and selection inside the app, two fail: `test_cubic_bezier_drag_release_is_not_stolen_when_selection_is_disabled` and `test_preselection_overrides_selection_overlay`. They also fail with FreeCAD's own dark theme and are not fixed yet.
- Not tried: VoiceOver, Windows, Linux and Macs with an Intel processor.
- Known gaps: the document tabs and the buttons that detach or close a panel cannot be reached with the keyboard.

## Copyright and credits

**FreeCAD is © 2001–2026 the FreeCAD contributors.** Nearly all of the code in this repository is their work. The authors are named in the source files and in the [history of the original repository](https://github.com/FreeCAD/FreeCAD/graphs/contributors), which this copy does not include.

- **License:** FreeCAD is free software under the GNU Lesser General Public License, version 2.1 or later ([LICENSE](../LICENSE)). The changes in this repository are under the same license. There is no warranty.
- **Name and logo:** the FreeCAD name and logo belong to the FreeCAD project, and the logo is a registered trademark of the [FreeCAD Project Association (FPA)](https://fpa.freecad.org). They are used here only to say what this build is based on. The app icon is a modified drawing of that logo and is not an official FreeCAD icon.
- **Addon Manager:** © its contributors, from [FreeCAD/AddonManager](https://github.com/FreeCAD/AddonManager) commit `745c1b1`, modified here ([license](../src/Mod/AddonManager/LICENSE)).
- **Other components:** the `.dmg` file also contains third-party software such as Qt, Open CASCADE Technology, Coin3D and Python. Each is under its own license.
- **Apple:** Apple, Mac, macOS and Liquid Glass are names of Apple Inc. This project is not connected with Apple.

The original project README is [here](../README.md). To support FreeCAD, see [freecad.org](https://www.freecad.org).
