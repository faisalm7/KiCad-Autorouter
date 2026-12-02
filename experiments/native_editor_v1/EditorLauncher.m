// SPDX-License-Identifier: GPL-3.0-or-later
#import <Cocoa/Cocoa.h>
#import <UniformTypeIdentifiers/UniformTypeIdentifiers.h>

@interface EditorLauncher : NSObject <NSApplicationDelegate>
@property(nonatomic, strong) NSTask *session;
@property(nonatomic) BOOL opening;
@property(nonatomic) BOOL busyNoticePending;
@end

@implementation EditorLauncher
- (void)notice:(NSString *)title detail:(NSString *)detail
{
    NSAlert *notice = [NSAlert new];
    notice.messageText = title;
    notice.informativeText = detail;
    [notice runModal];
}

- (void)showBusyNotice
{
    if (self.busyNoticePending || NSApp.modalWindow) return;
    self.busyNoticePending = YES;
    dispatch_async(dispatch_get_main_queue(), ^{
        if (self.session && !NSApp.modalWindow) {
            [NSApp activateIgnoringOtherApps:YES];
            [self notice:@"A Copperpath editor is already open"
                  detail:@"Return to the open editor, save any work you want to keep and close its window. Then open the other project from Finder."];
        }
        self.busyNoticePending = NO;
    });
}

- (void)launch:(NSURL *)document blankSheet:(BOOL)blankSheet
{
    if (self.session) {
        [self showBusyNotice];
        return;
    }
    NSURL *contents = [NSBundle.mainBundle.bundleURL URLByAppendingPathComponent:@"Contents"];
    NSTask *task = [NSTask new];
    task.executableURL = [contents URLByAppendingPathComponent:@"Resources/WorkerPython/bin/python3.11"];
    NSURL *entry = [contents URLByAppendingPathComponent:@"Resources/Copperpath/experiments/native_editor_v1/installed_entry.py"];
    NSMutableArray *args = [@[ @"-I", @"-B", entry.path ] mutableCopy];
    [args addObjectsFromArray:document ? @[ @"--", document.path ] : @[ blankSheet ? @"--new-sheet" : @"--schematic-example" ]];
    task.arguments = args;
    task.currentDirectoryURL = [NSURL fileURLWithPath:NSHomeDirectory() isDirectory:YES];
    NSPipe *errors = [NSPipe pipe];
    task.standardError = errors;
    task.standardOutput = NSFileHandle.fileHandleWithNullDevice;
    task.standardInput = NSFileHandle.fileHandleWithNullDevice;
    self.session = task;
    task.terminationHandler = ^(NSTask *ended) {
        NSData *data = [errors.fileHandleForReading readDataToEndOfFile];
        dispatch_async(dispatch_get_main_queue(), ^{
            if (ended.terminationStatus) {
                [NSApp activateIgnoringOtherApps:YES];
                NSString *message = [[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding];
                [self notice:@"Copperpath could not finish this session"
                      detail:message.length && message.length <= 480 ? message : @"Reopen a verified copy of Copperpath and choose a complete saved project."];
            }
            self.session = nil;
            [NSApp terminate:nil];
        });
    };
    NSError *error = nil;
    if (![task launchAndReturnError:&error]) {
        self.session = nil;
        [self notice:@"Copperpath could not open its checker" detail:@"Use the complete Copperpath Editors application, including its bundled editor tools."];
        [NSApp terminate:nil];
    }
}

- (void)application:(NSApplication *)application openFiles:(NSArray<NSString *> *)names
{
    if (self.session) {
        [self showBusyNotice];
        [application replyToOpenOrPrint:NSApplicationDelegateReplyFailure];
        return;
    }
    if (names.count != 1) {
        [application replyToOpenOrPrint:NSApplicationDelegateReplyFailure];
        return;
    }
    self.opening = YES;
    [application replyToOpenOrPrint:NSApplicationDelegateReplySuccess];
    [self launch:[NSURL fileURLWithPath:names[0]] blankSheet:NO];
}

- (BOOL)applicationShouldHandleReopen:(NSApplication *)application hasVisibleWindows:(BOOL)visible
{
    if (!self.session) return YES;
    [self showBusyNotice];
    return NO;
}

- (void)applicationDidFinishLaunching:(NSNotification *)note
{
    dispatch_async(dispatch_get_main_queue(), ^{
        if (self.opening || self.session) return;
        self.opening = YES;
        [NSApp activateIgnoringOtherApps:YES];
        NSAlert *welcome = [NSAlert new];
        welcome.messageText = @"Open a design in Copperpath";
        welcome.informativeText = @"Choose an existing KiCad project to open its board or schematic. New schematic starts an empty project.";
        [welcome addButtonWithTitle:@"Choose a design…"];
        [welcome addButtonWithTitle:@"New schematic"];
        [welcome addButtonWithTitle:@"Try the example"];
        [welcome addButtonWithTitle:@"Cancel"];
        NSModalResponse choice = [welcome runModal];
        if (choice == NSAlertFirstButtonReturn) {
            NSOpenPanel *panel = [NSOpenPanel openPanel];
            panel.title = @"Choose a KiCad design";
            panel.message = @"A project with a PCB opens the board. A schematic-only project opens its root sheet in a separate working copy. You can also choose the PCB or schematic file directly.";
            panel.prompt = @"Open project";
            panel.canChooseDirectories = NO;
            panel.allowsMultipleSelection = NO;
            panel.allowedContentTypes = @[[UTType typeWithFilenameExtension:@"kicad_pro"],[UTType typeWithFilenameExtension:@"kicad_pcb"],[UTType typeWithFilenameExtension:@"kicad_sch"]];
            if ([panel runModal] == NSModalResponseOK) [self launch:panel.URL blankSheet:NO];
            else [NSApp terminate:nil];
        } else if (choice == NSAlertSecondButtonReturn) {
            [self launch:nil blankSheet:YES];
        } else if (choice == NSAlertThirdButtonReturn) {
            [self launch:nil blankSheet:NO];
        } else {
            [NSApp terminate:nil];
        }
    });
}

- (NSApplicationTerminateReply)applicationShouldTerminate:(NSApplication *)sender
{
    if (self.session.running) {
        if (!self.busyNoticePending && !sender.modalWindow)
            [self notice:@"Close the editor first" detail:@"Return to the open KiCad design to save your work or discard it. Copperpath will close with the editor."];
        return NSTerminateCancel;
    }
    return NSTerminateNow;
}
@end

int main(void)
{
    @autoreleasepool {
        NSApplication *app = NSApplication.sharedApplication;
        [app setActivationPolicy:NSApplicationActivationPolicyRegular];
        EditorLauncher *delegate = [EditorLauncher new];
        app.delegate = delegate;
        [app run];
    }
    return 0;
}
