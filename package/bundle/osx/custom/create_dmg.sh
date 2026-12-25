#!/bin/bash
# SPDX-License-Identifier: LGPL-2.1-or-later

# Packs the finished build in build/release as "FreeCAD Custom.app" in a dmg in build/dmg.
# The app has its own name and identifier, so it can be installed next to the official FreeCAD.
# The pixi environment is only read; the app gets a copy-on-write clone of it.
#
#   pixi run cmake --build build/release && package/bundle/osx/custom/create_dmg.sh

set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
osx="$(dirname "$here")"
root="$(cd "$osx/../../.." && pwd)"
env="$root/.pixi/envs/default"
build="$root/build/release"
work="$root/build/dmg"
name="FreeCAD Custom"
menu_name="FreeCAD"  # beside the Apple menu
identifier="local.freecad.custom"
# The splash screen and the window title of the finished app show these instead of the version of the development build.
# The version of the program stays, as it decides which folder holds the settings.
splash_release="26.3.0"
splash_name="Liquid Glass"
splash_short_name="LG"

export PATH="$env/bin:$PATH"  # GNU sed, python and cmake
version="$(python -c "import json; d = json.load(open('$root/version.json')); print('{version_major}.{version_minor}.{version_patch}'.format(**d))")"

echo "== Copy the environment and install the build"
rm -rf "$work"
mkdir -p "$work/FreeCAD.app/Contents/MacOS"
cd "$work"
conda_env="FreeCAD.app/Contents/Resources"
cp -Rc "$env" "$conda_env"
# Some install paths are absolute, so stage everything and move the prefix over.
DESTDIR="$work/stage" cmake --install "$build" > install.log 2>&1
cp -Rc "stage$env/" "$conda_env/"
rm -rf stage

echo "== Remove what is not needed at run time"
# The list is the one of create_bundle.sh.
sed -n '/^# delete unnecessary stuff/,/^# copy resources/p' "$osx/create_bundle.sh" > strip.sh
[ "$(wc -l < strip.sh)" -gt 20 ]
source ./strip.sh
rm strip.sh
# The MCP server gives the agents that start a program the path of bin/python3.
ln -s python "$conda_env/bin/python3"
# The Quick Look extensions belong to the identifier of the official app, which provides them.
rm -rf "$conda_env/PlugIns" "$conda_env/Library"
# Leftovers of the machines that built the conda packages.
rm -rf "$conda_env/Users" "$conda_env/build" "$conda_env/__clobbers__"

printf '%s\n' "$splash_release" "$splash_name" "$splash_short_name" > "$conda_env/share/Gui/splash_label.txt"
/usr/bin/sips -Z 528 "$here/AppIcon.icon/Assets/object.png" --out "$conda_env/share/Gui/splash_logo.png" > /dev/null

echo "== Make the libraries relocatable"
cp "$osx"/resources/*.icns "$conda_env"
python "$osx/fix_macos_lib_paths.py" "$conda_env" -r --build-prefix "$env" > paths.log 2>&1

echo "== Launcher, icon and Info.plist"
MACOS_DEPLOYMENT_TARGET=26.0 cmake -S "$osx/launcher" -B launcher > launcher.log
cmake --build launcher >> launcher.log
cp launcher/FreeCAD FreeCAD.app/Contents/MacOS/FreeCAD
/usr/bin/xcrun actool "$here/AppIcon.icon" --compile "$work/$conda_env" --app-icon AppIcon \
    --platform macosx --minimum-deployment-target 26.0 \
    --output-partial-info-plist "$work/icon.plist" --errors --warnings > icon.log
plist="FreeCAD.app/Contents/Info.plist"
sed -e "s/FREECAD_BUNDLE_VERSION/$version/" -e "s/APPLICATION_MENU_NAME/$name/" \
    "$osx/Info.plist.template" > "$plist"
set_plist() { /usr/libexec/PlistBuddy -c "Delete :$1" "$plist" 2> /dev/null || true; /usr/libexec/PlistBuddy -c "Add :$1 string $2" "$plist"; }
set_plist CFBundleIdentifier "$identifier"
set_plist CFBundleIconFile AppIcon
set_plist CFBundleIconName AppIcon
set_plist LSMinimumSystemVersion 26.0
# The launcher starts bin/freecad, and macOS takes that folder for the bundle of the running program.
# Without a name there, the menu beside the Apple menu gets the name of the app's file.
plutil -create xml1 "$conda_env/bin/Info.plist"
plutil -insert CFBundleName -string "$menu_name" "$conda_env/bin/Info.plist"

echo "== Check that it starts"
"$conda_env/bin/freecadcmd" --safe-mode --version
"$conda_env/bin/freecadcmd" --safe-mode --console \
    "import pivy; from pivy import coin; print(coin.SoDB.getVersion())" < /dev/null
find . -name "__pycache__" -type d -prune -exec rm -rf {} +

echo "== Sign for this Mac and pack"
codesign --force --sign - FreeCAD.app
mkdir image
mv FreeCAD.app "image/$name.app"
ln -s /Applications image/Applications
hdiutil create -quiet -volname "$name" -srcfolder image -fs APFS -format ULFO "$name $version.dmg"
codesign --verify --strict "image/$name.app" && echo "signature ok"
# A second copy of the app would show up in Spotlight and Launchpad.
rm -rf image launcher
du -sh "$work/$name $version.dmg"
