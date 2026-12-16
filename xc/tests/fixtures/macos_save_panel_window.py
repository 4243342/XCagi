"""Dedicated native Save As document for the macOS acceptance runner."""

import os
import sys
from pathlib import Path

from AppKit import (
    NSApplication,
    NSApplicationActivationPolicyRegular,
    NSApplicationPresentationHideDock,
    NSApplicationPresentationHideMenuBar,
    NSBackingStoreBuffered,
    NSObject,
    NSSavePanel,
    NSScreen,
    NSWindow,
    NSWindowAnimationBehaviorNone,
    NSWindowStyleMaskBorderless,
)
from Foundation import NSURL, NSTimer, NSUserDefaults
from Quartz import CGWarpMouseCursorPosition

initial, marker = (Path(item) for item in sys.argv[1:3])
NSUserDefaults.standardUserDefaults().registerDefaults_(
    {
        "NSTextInsertionPointBlinkPeriodOn": 86400000,
        "NSTextInsertionPointBlinkPeriodOff": 0,
    }
)
app = NSApplication.sharedApplication()
panel = None
backdrop = None


class Delegate(NSObject):
    def applicationDidFinishLaunching_(self, _):
        global panel, backdrop
        app.setPresentationOptions_(
            NSApplicationPresentationHideDock | NSApplicationPresentationHideMenuBar
        )
        app.activateIgnoringOtherApps_(True)
        frame = NSScreen.mainScreen().frame()
        backdrop = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            frame,
            NSWindowStyleMaskBorderless,
            NSBackingStoreBuffered,
            False,
        )
        backdrop.setOpaque_(True)
        backdrop.setAnimationBehavior_(NSWindowAnimationBehaviorNone)
        backdrop.orderFrontRegardless()
        CGWarpMouseCursorPosition((frame.size.width / 3, frame.size.height / 3))
        panel = NSSavePanel.savePanel()
        panel.setAnimationBehavior_(NSWindowAnimationBehaviorNone)
        panel.setTitle_("XCAGI native export fixture")
        panel.setNameFieldStringValue_("xcagi-probe.txt")
        panel.setDirectoryURL_(NSURL.fileURLWithPath_(str(initial)))
        panel.setCanCreateDirectories_(False)
        panel.setCanSelectHiddenExtension_(True)
        panel.setExtensionHidden_(False)
        pending = marker.with_suffix(".tmp")
        pending.write_text(str(os.getpid()), encoding="ascii")
        pending.replace(marker)
        panel.beginWithCompletionHandler_(self.completed_)
        panel.makeKeyAndOrderFront_(None)

    def completed_(self, code):
        if code == 1:
            destination = Path(panel.URL().path()).absolute()
            destination.relative_to(initial / "computer-use")
            if destination.parent.parent.name != "save-as":
                raise ValueError("unexpected fixture output location")
            with destination.open("xb") as output:
                output.write(b"native dialog export\n")
        # Keep the AX provider alive for the outstanding Save button reply.
        # The real fixture still exits normally within its original six-second
        # test deadline; no host action or file publication is repeated.
        NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            0.5, app, "terminate:", None, False
        )


delegate = Delegate.alloc().init()
app.setDelegate_(delegate)
app.setActivationPolicy_(NSApplicationActivationPolicyRegular)
app.run()
