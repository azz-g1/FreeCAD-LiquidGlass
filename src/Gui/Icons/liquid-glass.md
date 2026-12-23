<!-- SPDX-License-Identifier: LGPL-2.1-or-later -->

# Icons for the Liquid Glass themes

The ribbon shows icons at 16 points beside their names, on translucent glass that can be light or dark. These icons are drawn for that place. They replace the normal icons of commands while the glass interface is active. All other themes keep the normal icons.

![Icons of the Part Design ribbon](../../../.github/images/liquid-glass/icons-part-design.png)

## Three roles, three colors

Draw every file in the colors of the light theme. `GlassIconEngine` replaces them in the dark theme, so one file is enough.

| Role | Light, as in the file | Dark | How it is drawn |
| --- | --- | --- | --- |
| **Material** that is already there, references, axes, arrows | `#1d1d1f` | `#f5f5f7` | Solid line, faint fill |
| **Added** or changed by the tool | `#0068d6` | `#8ac8ff` | Solid line, strong fill |
| **Removed** by the tool | `#d1242f` | `#ffa8a0` | Dashed line, almost no fill |

- Use only these three colors, written in lower case with six digits. Any other color stays the same in both themes.
- Color is never the only difference: added shapes are filled, and removed shapes are hollow and dashed. The additive and the subtractive version of a tool share one drawing.
- Show the result of the tool in color and leave the rest in the material color. If everything is new, everything is blue.

## Shape

- The canvas is 64 × 64, so 4 units are 1 point in the ribbon. Keep about 5 units free at the edges.
- Outlines are 4.5 units wide, edges inside a shape 3.5 to 4, and the changed edge of a dress-up tool 7 to 8. Nothing that matters is thinner than 3.5.
- Lines have round ends and joins. Dashed lines have flat ends, with dashes of about 8 and gaps of about 4.5.
- Glass is a vertical gradient of the role's color, from more to less opaque: 0.34 to 0.10 for material, 0.85 to 0.40 for added, 0.22 to 0.06 for removed.
- Solids are seen from the front above, with a lighter top face. Edge tools and patterns are flat, because that is clearer at this size.
- A badge (plus, check mark, pencil) goes to the lower right. Leave a gap in the drawing below it instead of painting a background, because the glass has no fixed color.
- No shadows, text, filters, masks, clip paths or style sheets. Qt does not draw all of them.

## Adding icons for another workbench

1. Save the file as `Resources/icons/liquid-glass/<name>.svg` of the module that owns the normal icon, with the same name as that icon.
2. List it in the `.qrc` file of the module as `icons/liquid-glass/<name>.svg`. It must end up at `:/icons/liquid-glass/<name>.svg`.
3. Look at it at 16 and 32 pixels in both themes, also disabled, next to the other icons of its group.

No code is needed. A command without a glass icon shows its normal icon. Icons of a user, from an icon folder or an external icon theme that is preferred, take precedence over glass icons.

Only commands use glass icons: in the ribbon, tool bars and menus. The model tree and the task panels load pictures with `BitmapFactory().pixmap()` and show the normal icons.
