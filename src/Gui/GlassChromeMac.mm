// SPDX-License-Identifier: LGPL-2.1-or-later

#import <AppKit/AppKit.h>

/// Holds AppKit's own window material on a glass setting. AppKit sets it back at times, for
/// example when a drop-down opens.
@interface GlassMaterialKeeper: NSObject
@property(readonly) NSVisualEffectView* view;
- (instancetype)initWithView:(NSVisualEffectView*)view material:(NSVisualEffectMaterial)material;
@end

@implementation GlassMaterialKeeper {
    NSVisualEffectMaterial _material;
}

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

void GlassBackdrop::place(QWidget* panel, const QRect& rect, qreal radius, bool dark, bool dense)
{
    if (@available(macOS 26.0, *)) {
        NSView* panelView = (__bridge NSView*)reinterpret_cast<void*>(panel->winId());
        NSView* host = panelView.superview;
        if (!host) {
            remove();
            return;
        }

        if (![d->view isKindOfClass:NSGlassEffectView.class]) {
            remove();
        }
        NSGlassEffectView* glass = (NSGlassEffectView*)d->view;
        if (!glass) {
            glass = [[NSGlassEffectView alloc] initWithFrame:NSZeroRect];
            glass.style = NSGlassEffectViewStyleRegular;
            d->view = glass;
        }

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
        styleGlass(glass, radius, dark, dense);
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
        NSGlassEffectView* glass = (NSGlassEffectView*)d->view;
        if (!glass) {
            glass = [[NSGlassEffectView alloc] initWithFrame:NSZeroRect];
            glass.style = NSGlassEffectViewStyleRegular;
            d->view = glass;
        }
        if (glass.superview != host) {
            [host addSubview:glass positioned:NSWindowBelow relativeTo:content];
        }
        NSRect frame = NSMakeRect(rect.x(), rect.y(), rect.width(), rect.height());
        if (!content.isFlipped) {
            frame.origin.y = NSHeight(content.bounds) - NSMaxY(frame);
        }
        glass.frame = [host convertRect:frame fromView:content];
        styleGlass(glass, radius, dark, true);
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
    if (kind == WindowKind::Dialog) {
        // Adding a view to the frame of a window makes AppKit fall back to an outdated title bar
        // that can draw the title over the buttons, so change the material that is there already.
        NSVisualEffectView* own = windowMaterial(host, content);
        if (own && own != d->view) {
            if (d->keeper.view != own) {
                d->keeper = [[GlassMaterialKeeper alloc] initWithView:own
                                                            material:materialFor(kind)];
            }
            content.window.titlebarAppearsTransparent = YES;
            return;
        }
    }
    if (![d->view isKindOfClass:NSVisualEffectView.class]) {
        remove();
    }
    NSVisualEffectView* effect = (NSVisualEffectView*)d->view;
    if (!effect) {
        effect = [[NSVisualEffectView alloc] initWithFrame:host.bounds];
        effect.material = materialFor(kind);
        if (radius > 0) {
            effect.state = NSVisualEffectStateActive;
            effect.maskImage = roundedMask(radius);
        }
        effect.blendingMode = NSVisualEffectBlendingModeBehindWindow;
        effect.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
        d->view = effect;
    }
    if (effect.superview != host) {
        effect.frame = host.bounds;
        [host addSubview:effect positioned:NSWindowBelow relativeTo:content];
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

void GlassBackdrop::remove()
{
    [d->view removeFromSuperview];
    d->view = nil;
    d->keeper = nil;
}
