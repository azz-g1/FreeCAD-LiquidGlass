// SPDX-License-Identifier: LGPL-2.1-or-later

#import <AppKit/AppKit.h>

/// Holds AppKit's own window material on a glass setting. AppKit sets it back at times, for
/// example when a drop-down opens.
@interface GlassMaterialKeeper: NSObject
@property(readonly) NSVisualEffectView* view;
@property(nonatomic) NSVisualEffectMaterial material;
- (instancetype)initWithView:(NSVisualEffectView*)view material:(NSVisualEffectMaterial)material;
@end

@implementation GlassMaterialKeeper

- (instancetype)initWithView:(NSVisualEffectView*)view material:(NSVisualEffectMaterial)material
{
    if ((self = [super init])) {
        _view = view;
        _material = material;
        [self apply];
        [view addObserver:self forKeyPath:@"material" options:0 context:nil];
        [view addObserver:self forKeyPath:@"blendingMode" options:0 context:nil];
    }
    return self;
}

- (void)setMaterial:(NSVisualEffectMaterial)material
{
    _material = material;
    [self apply];
}

- (void)dealloc
{
    [_view removeObserver:self forKeyPath:@"material"];
    [_view removeObserver:self forKeyPath:@"blendingMode"];
}

- (void)apply
{
    if (_view.material != _material) {
        _view.material = _material;
    }
    if (_view.blendingMode != NSVisualEffectBlendingModeBehindWindow) {
        _view.blendingMode = NSVisualEffectBlendingModeBehindWindow;
    }
}

- (void)observeValueForKeyPath:(NSString*)keyPath
                      ofObject:(id)object
                        change:(NSDictionary*)change
                       context:(void*)context
{
    [self apply];
}
@end

#include <QWidget>

#include "GlassChrome.h"

using namespace Gui;

struct GlassBackdrop::Private
{
    NSView* view = nil;
    GlassMaterialKeeper* keeper = nil;
};

GlassBackdrop::GlassBackdrop()
    : d(std::make_unique<Private>())
{}

GlassBackdrop::~GlassBackdrop()
{
    remove();
}

bool GlassBackdrop::isSupported()
{
    if (@available(macOS 26.0, *)) {
        return true;
    }
    return false;
}

static void styleGlass(NSGlassEffectView* glass, qreal radius, bool dark, bool dense)
    API_AVAILABLE(macos(26.0))
{
    glass.cornerRadius = radius;
    glass.tintColor = dense ? [NSColor colorWithWhite:dark ? 0.0 : 1.0 alpha:dark ? 0.35 : 0.15] : nil;
    glass.appearance = [NSAppearance
        appearanceNamed:dark ? NSAppearanceNameDarkAqua : NSAppearanceNameAqua];
}

// Takes the place of glass if the user wants less transparency. The colors are the background of the
// theme (PrimaryColor in "Liquid Glass Dark.yaml" and "Liquid Glass Light.yaml").
static NSBox* createOpaque()
{
    NSBox* box = [[NSBox alloc] initWithFrame:NSZeroRect];
    box.boxType = NSBoxCustom;
    box.titlePosition = NSNoTitle;
    return box;
}

static void styleOpaque(NSBox* box, qreal radius, bool dark, bool outlined)
{
    box.cornerRadius = radius;
    box.fillColor = dark
        ? [NSColor colorWithSRGBRed:0x2a / 255.0 green:0x2a / 255.0 blue:0x2d / 255.0 alpha:1.0]
        : [NSColor colorWithSRGBRed:0xf5 / 255.0 green:0xf5 / 255.0 blue:0xf7 / 255.0 alpha:1.0];
    // Without the edge of the glass a line has to set the panel apart from what is below it.
    constexpr CGFloat lineAlpha = 0.25;
    box.borderWidth = outlined ? 1 : 0;
    box.borderColor = [NSColor colorWithWhite:dark ? 1.0 : 0.0 alpha:lineAlpha];
}

static bool isPanelView(NSView* view, bool opaque) API_AVAILABLE(macos(26.0))
{
    return [view isKindOfClass:opaque ? NSBox.class : NSGlassEffectView.class];
}

/// Creates glass, or an opaque box if the user wants less transparency.
static NSView* createPanelView(bool opaque) API_AVAILABLE(macos(26.0))
{
    if (opaque) {
        return createOpaque();
    }
    NSGlassEffectView* glass = [[NSGlassEffectView alloc] initWithFrame:NSZeroRect];
    glass.style = NSGlassEffectViewStyleRegular;
    return glass;
}

static void stylePanelView(NSView* view, qreal radius, bool dark, bool dense)
    API_AVAILABLE(macos(26.0))
{
    if ([view isKindOfClass:NSBox.class]) {
        styleOpaque((NSBox*)view, radius, dark, true);
    }
    else {
        styleGlass((NSGlassEffectView*)view, radius, dark, dense);
    }
}

void GlassBackdrop::place(QWidget* panel, const QRect& rect, qreal radius, bool dark, bool dense)
{
    if (@available(macOS 26.0, *)) {
        NSView* panelView = (__bridge NSView*)reinterpret_cast<void*>(panel->winId());
        NSView* host = panelView.superview;
        if (!host) {
            remove();
            return;
        }

        const bool opaque = reduceTransparency();
        if (!isPanelView(d->view, opaque)) {
            remove();
        }
        if (!d->view) {
            d->view = createPanelView(opaque);
        }
        NSView* glass = d->view;

        NSArray<NSView*>* siblings = host.subviews;
        const NSUInteger panelIndex = [siblings indexOfObjectIdenticalTo:panelView];
        if (glass.superview != host || panelIndex == 0 || siblings[panelIndex - 1] != glass) {
            [host addSubview:glass positioned:NSWindowBelow relativeTo:panelView];
        }

        NSRect frame = NSMakeRect(rect.x(), rect.y(), rect.width(), rect.height());
        if (!host.isFlipped) {
            frame.origin.y = NSHeight(host.bounds) - NSMaxY(frame);
        }
        glass.frame = frame;
        stylePanelView(glass, radius, dark, dense);
    }
}

void GlassBackdrop::placeBelowContent(QWidget* window, const QRect& rect, qreal radius, bool dark)
{
    if (@available(macOS 26.0, *)) {
        NSView* content = (__bridge NSView*)reinterpret_cast<void*>(window->winId());
        NSView* host = content.superview;
        if (!host) {
            return;
        }
        const bool opaque = reduceTransparency();
        if (!isPanelView(d->view, opaque)) {
            remove();
        }
        if (!d->view) {
            d->view = createPanelView(opaque);
        }
        NSView* glass = d->view;
        if (glass.superview != host) {
            [host addSubview:glass positioned:NSWindowBelow relativeTo:content];
        }
        NSRect frame = NSMakeRect(rect.x(), rect.y(), rect.width(), rect.height());
        if (!content.isFlipped) {
            frame.origin.y = NSHeight(content.bounds) - NSMaxY(frame);
        }
        glass.frame = [host convertRect:frame fromView:content];
        stylePanelView(glass, radius, dark, true);
    }
}

// The stretchable shape that rounds off the corners of a frameless window.
static NSImage* roundedMask(CGFloat radius)
{
    const CGFloat side = 2 * radius + 1;
    NSImage* mask = [NSImage imageWithSize:NSMakeSize(side, side)
                                   flipped:NO
                            drawingHandler:^BOOL(NSRect rect) {
                                [NSColor.blackColor set];
                                [[NSBezierPath bezierPathWithRoundedRect:rect
                                                                 xRadius:radius
                                                                 yRadius:radius] fill];
                                return YES;
                            }];
    mask.capInsets = NSEdgeInsetsMake(radius, radius, radius, radius);
    mask.resizingMode = NSImageResizingModeStretch;
    return mask;
}

static NSVisualEffectMaterial materialFor(GlassBackdrop::WindowKind kind)
{
    switch (kind) {
        case GlassBackdrop::WindowKind::Main:
        case GlassBackdrop::WindowKind::Dialog:
            return NSVisualEffectMaterialUnderWindowBackground;
        case GlassBackdrop::WindowKind::Menu:
            return NSVisualEffectMaterialMenu;
        default:
            return NSVisualEffectMaterialPopover;
    }
}

// The material AppKit itself keeps below everything else in a titled window, if there is one.
static NSVisualEffectView* windowMaterial(NSView* frame, NSView* content)
{
    for (NSView* view in frame.subviews) {
        if (view == content) {
            break;
        }
        if ([view isKindOfClass:NSVisualEffectView.class]) {
            return (NSVisualEffectView*)view;
        }
    }
    return nil;
}

void GlassBackdrop::placeBehindWindow(QWidget* window, WindowKind kind, qreal radius, bool dark)
{
    NSView* content = (__bridge NSView*)reinterpret_cast<void*>(window->winId());
    NSView* host = content.superview;
    if (!host) {
        return;
    }
    content.window.appearance = [NSAppearance
        appearanceNamed:dark ? NSAppearanceNameDarkAqua : NSAppearanceNameAqua];
    if (radius > 0) {
        // Some windows, such as tool tips, would fill what the rounded corners leave open.
        content.window.backgroundColor = NSColor.clearColor;
    }
    const bool opaque = reduceTransparency();
    if (kind == WindowKind::Dialog) {
        // Adding a view to the frame of a window makes AppKit fall back to an outdated title bar
        // that can draw the title over the buttons, so change the material that is there already.
        NSVisualEffectView* own = windowMaterial(host, content);
        if (own && own != d->view) {
            const NSVisualEffectMaterial material = opaque
                ? NSVisualEffectMaterialWindowBackground
                : materialFor(kind);
            if (d->keeper.view != own) {
                d->keeper = [[GlassMaterialKeeper alloc] initWithView:own material:material];
            }
            else if (d->keeper.material != material) {
                d->keeper.material = material;
            }
            content.window.titlebarAppearsTransparent = YES;
            return;
        }
    }
    if (![d->view isKindOfClass:opaque ? NSBox.class : NSVisualEffectView.class]) {
        remove();
    }
    if (!d->view && opaque) {
        NSBox* box = createOpaque();
        box.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
        d->view = box;
    }
    else if (!d->view) {
        NSVisualEffectView* effect = [[NSVisualEffectView alloc] initWithFrame:host.bounds];
        effect.material = materialFor(kind);
        if (radius > 0) {
            effect.state = NSVisualEffectStateActive;
            effect.maskImage = roundedMask(radius);
        }
        effect.blendingMode = NSVisualEffectBlendingModeBehindWindow;
        effect.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
        d->view = effect;
    }
    if (opaque) {
        // Windows with a frame of their own need no line around them.
        styleOpaque((NSBox*)d->view, radius, dark, radius > 0);
    }
    if (d->view.superview != host) {
        d->view.frame = host.bounds;
        [host addSubview:d->view positioned:NSWindowBelow relativeTo:content];
    }
}

static NSWindow* nativeWindow(QWidget* window)
{
    return ((__bridge NSView*)reinterpret_cast<void*>(window->winId())).window;
}

void GlassBackdrop::hideTitle(QWidget* window)
{
    NSWindow* native = nativeWindow(window);
    if (native.titleVisibility != NSWindowTitleHidden) {
        native.titleVisibility = NSWindowTitleHidden;
    }
}

void GlassBackdrop::useBundleIcon()
{
    // The launcher of the bundle runs the program in Contents/Resources/bin. AppKit takes that
    // folder for the bundle, and so the icon of a folder for that of the program.
    NSString* bundle = NSBundle.mainBundle.bundlePath;
    if ([bundle.pathExtension isEqualToString:@"app"]) {
        return;
    }
    while (bundle.length > 1 && ![bundle.pathExtension isEqualToString:@"app"]) {
        bundle = bundle.stringByDeletingLastPathComponent;
    }
    if (bundle.length <= 1) {
        return;  // Not started from a bundle
    }
    // Read from the file: the image that the system hands out for the bundle may still be a
    // placeholder when the first alert opens.
    NSBundle* app = [NSBundle bundleWithPath:bundle];
    NSString* name = [app objectForInfoDictionaryKey:@"CFBundleIconFile"];
    NSString* file = name ? [app pathForImageResource:name] : nil;
    static NSImage* icon = nil;
    icon = file ? [[NSImage alloc] initWithContentsOfFile:file] : nil;
    if (!icon) {
        return;
    }
    // Only the named image is replaced: NSApplication.applicationIconImage would also put a fixed
    // picture into the Dock, which shows the right icon and adapts it to the appearance.
    icon.size = NSMakeSize(128, 128);
    [[NSImage imageNamed:NSImageNameApplicationIcon] setName:nil];
    [icon setName:NSImageNameApplicationIcon];
}

int GlassBackdrop::windowButtonsWidth(QWidget* window)
{
    NSButton* last = [nativeWindow(window) standardWindowButton:NSWindowZoomButton];
    return last ? static_cast<int>(NSMaxX([last convertRect:last.bounds toView:nil])) : 0;
}

void GlassBackdrop::pressTitle(QWidget* window)
{
    NSEvent* event = NSApp.currentEvent;
    if (event.type != NSEventTypeLeftMouseDown) {
        return;
    }
    // Qt does not reliably report the second click after a window has been moved.
    if (event.clickCount != 2) {
        [nativeWindow(window) performWindowDragWithEvent:event];
        return;
    }
    NSString* action = [NSUserDefaults.standardUserDefaults stringForKey:@"AppleActionOnDoubleClick"];
    if ([action isEqualToString:@"Minimize"]) {
        [nativeWindow(window) performMiniaturize:nil];
    }
    else if (![action isEqualToString:@"None"]) {
        [nativeWindow(window) performZoom:nil];
    }
}

bool GlassBackdrop::reduceMotion()
{
    return NSWorkspace.sharedWorkspace.accessibilityDisplayShouldReduceMotion;
}

bool GlassBackdrop::reduceTransparency()
{
    return NSWorkspace.sharedWorkspace.accessibilityDisplayShouldReduceTransparency;
}

void GlassBackdrop::watchDisplayOptions(QObject* owner, std::function<void()> changed)
{
    // The workspace has a notification center of its own.
    NSNotificationCenter* center = NSWorkspace.sharedWorkspace.notificationCenter;
    id token = [center
        addObserverForName:NSWorkspaceAccessibilityDisplayOptionsDidChangeNotification
                    object:nil
                     queue:NSOperationQueue.mainQueue
                usingBlock:^(NSNotification*) {
                    changed();
                }];
    QObject::connect(owner, &QObject::destroyed, [center, token]() {
        [center removeObserver:token];
    });
}

void GlassBackdrop::remove()
{
    [d->view removeFromSuperview];
    d->view = nil;
    d->keeper = nil;
}
