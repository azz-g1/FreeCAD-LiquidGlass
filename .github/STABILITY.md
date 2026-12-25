# Stability report, 25 December 2026

A pass over the whole first-party C++ code for four kinds of faults: memory errors, null pointers, data races and undefined behavior. It ends with a safety net that keeps the app open when something goes wrong in a button, window or event.

The files compared with FreeCAD's own source had the same faults there, so these were not caused by the Liquid Glass changes.

## How the faults were found

| Method | Extent | Result |
| --- | --- | --- |
| Calling the Python functions with odd values, each crash repeated in a fresh process | 6,592 calls and 378 object types at first, about 800,000 calls later | 50 confirmed crashes at first, about 30 more functions later |
| Clang static analyzer | 1,989 of 1,989 source files | 193 findings, all read. Most were false alarms. |
| Comparing the format of every argument list with its variables | 2,791 calls | 5 kinds of real faults |
| Address and undefined-behavior sanitizers | Mesh, Points and Sketcher only | 142 tests without a report |
| Damaged mesh and point files | about 1,800 files | No memory corruption, two readers that trusted a count in the file |
| Changing and deleting drawings while they are computed | TechDraw | A crash and an abort |

## What was fixed

**Crashes and freezes that were reproduced and are gone**

| Case | Before | Now |
| --- | --- | --- |
| Intersection (`Part::MultiCommon`) whose input objects were deleted | crash | error on the object |
| Edge, wire or face without geometry | crash | Python error |
| Text without a UTF-8 form, for example as a label | crash | Python error |
| 44-byte OFF file that announces a face with 100,000,000 corners | 10 s and 2.4 GB | the face is skipped |
| OFF file that ends after its first line | never ends | loads as an empty mesh |
| TechDraw detail view deleted while it is computed | crash | waits for the computation |
| Aligned or offset section drawn before its size is known | abort | is drawn |
| TechDraw page with a plain template | crash | page opens |
| Measurement with a property `Proxy` of another type | crash | works |
| Robot: insert a waypoint with a third object selected | freeze | waypoint is added |
| Macro button that calls `sys.exit(5)` | abort | exits with code 5 |
| Quitting with a macro button that has no icon or description | crash | normal exit |

**Fixed after reading the code, not reproduced**

- TechDraw: two threads wrote the same flag of a section view, and a face search could still use geometry that was being replaced.
- A signal that the recompute thread could miss when the app quits, which would leave it waiting forever.
- Closing all documents used an iterator after the list had changed.
- Wrong or null pointers in swipe gestures, floating panels, the navigation cube, the tree and the default file name of a drawing page.
- Memory used after its release in the wire joiner, in code that nothing calls at present.

## The safety net

The Qt widgets library used here cannot pass on C++ exceptions. One that reaches it ends the app at once, without a chance to save.

- **Slots:** `src/Base/QtGuard` puts a guard around the one Qt function that calls every slot connected with a function pointer or a lambda. The Qt files are not modified. The build stops if a new Qt version no longer fits.
- **Event handlers and models:** about 300 functions end with a `catch` that calls `Base::reportUnhandledException()`.
- **Report view:** the error is shown there. An error that repeats within a second is shown once.
- **3D view:** after an error the view takes mouse and keyboard events again.
- **Closing:** a window closes only after the question about unsaved work was answered without an error.
- **Python:** a C++ exception no longer passes through the Python interpreter (`PySlot.h`, `PyExtensionModule.h`).

## Tests

- Added: 9 cases for the safety net, 5 for reading damaged data, and regression tests in Part, Mesh, TechDraw, Measure, Assembly and the document tests.
- All C++ test programs, the Python suites and the window suites that were run pass, with the exceptions below. The packed app was also tested from inside the `.dmg`, including the 27 test suites of its MCP module.
- Five tests of `TestSketcherGui` fail. They fail in the same way in the build from before these changes.
- `TestOpenSCADApp` needs the OpenSCAD program, which was not installed.

## Limits

- The safety net stops errors that the code reports as exceptions. It cannot stop a memory fault.
- Not every function that Qt can call is guarded, only those that an error was judged able to reach.
- Third-party libraries were not checked, and the sanitizers ran on three modules only.
- The race on the section flag was found by reading. Its effect could not be shown in a run.
- `Part::Feature::onBeforeChange` seems to loop over the wrong list and may keep old data about edges. It does not crash and was left as it is.
- Tested only on macOS 27 with Apple silicon.
