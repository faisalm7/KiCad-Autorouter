// SPDX-License-Identifier: GPL-3.0-or-later
#import <Cocoa/Cocoa.h>
#import <UniformTypeIdentifiers/UniformTypeIdentifiers.h>
#include <sys/stat.h>

static BOOL IsRegularDesignFile(NSURL *url)
{
    if (!url.isFileURL) return NO;
    struct stat info;
    const char *path = url.fileSystemRepresentation;
    return path && lstat(path, &info) == 0 && S_ISREG(info.st_mode) && info.st_nlink == 1;
}

@interface EditorLauncher : NSObject <NSApplicationDelegate>
@property(nonatomic, strong) NSTask *session;
@property(nonatomic, weak) NSWindow *checkWindow;
@property(nonatomic, strong) NSDictionary *checkResult;
@property(nonatomic, strong) NSArray *sheetGroups;
@property(nonatomic, weak) NSTextView *sheetText;
@property(nonatomic, weak) NSButton *traceButton;
@property(nonatomic, weak) NSButton *questionButton;
@property(nonatomic) NSUInteger traceIndex;
@property(nonatomic) BOOL choosingCircuit;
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
    [self launch:document blankSheet:blankSheet copperSnapshot:NO];
}

- (void)launch:(NSURL *)document blankSheet:(BOOL)blankSheet copperSnapshot:(BOOL)snapshot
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
    if (snapshot) [args addObject:@"--copper-snapshot"];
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

// Only the launcher can exchange the local review and the decision with this worker.
- (void)localCheckReady:(NSDictionary *)packet
{
    if (self.checkWindow && self.checkWindow == NSApp.modalWindow && packet[@"task"] == self.session) {
        self.checkResult = packet;
        [NSApp stopModalWithCode:NSModalResponseOK];
    }
}

- (BOOL)send:(NSDictionary *)message to:(NSFileHandle *)pipe
{
    NSMutableData *data = [[NSJSONSerialization dataWithJSONObject:message options:0 error:nil] mutableCopy];
    if (!data || data.length > 8191) return NO;
    [data appendBytes:"\n" length:1];
    return [pipe writeData:data error:nil];
}

- (BOOL)checkDesign:(NSDictionary *)request
{
    NSURL *contents = [NSBundle.mainBundle.bundleURL URLByAppendingPathComponent:@"Contents"];
    NSTask *worker = [NSTask new];
    worker.executableURL = [contents URLByAppendingPathComponent:@"Resources/WorkerPython/bin/python3.11"];
    NSURL *entry = [contents URLByAppendingPathComponent:@"Resources/Copperpath/experiments/native_editor_v1/installed_entry.py"];
    worker.arguments = @[@"-I", @"-B", entry.path, @"--design-filter"];
    worker.currentDirectoryURL = [NSURL fileURLWithPath:NSHomeDirectory() isDirectory:YES];
    NSPipe *input = [NSPipe pipe], *result = [NSPipe pipe], *errors = [NSPipe pipe];
    worker.standardInput = input;
    worker.standardOutput = result;
    worker.standardError = errors;
    if (![worker launchAndReturnError:nil] || ![self send:request to:input.fileHandleForWriting]) {
        [input.fileHandleForWriting closeFile];
        [self notice:@"Could not check this design" detail:@"Use a complete installation and check the number fields."];
        return NO;
    }
    self.session = worker;
    NSAlert *wait = [NSAlert new];
    wait.messageText = request[@"attenuator"] ? @"Checking your attenuator" : @"Checking your filter";
    wait.informativeText = @"Comparing standard values, then checking connections and electrical rules in KiCad. No project has been saved.";
    NSProgressIndicator *bar = [[NSProgressIndicator alloc] initWithFrame:NSMakeRect(0, 0, 320, 14)];
    bar.indeterminate = YES;
    [bar startAnimation:nil];
    wait.accessoryView = bar;
    [wait addButtonWithTitle:@"Cancel"].keyEquivalent = @"\033";
    self.checkResult = nil;
    self.checkWindow = wait.window;
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
        NSMutableData *line = [NSMutableData data];
        while (line.length <= 8192) {
            NSData *block = [result.fileHandleForReading availableData];
            if (!block.length) break;
            [line appendData:block];
            if (((const char *)line.bytes)[line.length - 1] == '\n') break;
        }
        id review = [NSJSONSerialization JSONObjectWithData:line options:0 error:nil];
        BOOL valid = line.length <= 8192 && [review isKindOfClass:NSDictionary.class] &&
            [review[@"name"] isEqual:request[@"name"]] && [review[@"detail"] isKindOfClass:NSString.class] &&
            [review[@"review"] isKindOfClass:NSString.class] && [review[@"review"] length] == 64;
        NSString *error = nil;
        if (!line.length)
            error = [[NSString alloc] initWithData:[errors.fileHandleForReading readDataToEndOfFile]
                                          encoding:NSUTF8StringEncoding];
        NSDictionary *packet = @{@"task":worker, @"review":valid ? review : @{}, @"error":error ?: @""};
        [self performSelectorOnMainThread:@selector(localCheckReady:) withObject:packet waitUntilDone:NO
                                    modes:@[NSModalPanelRunLoopMode, NSDefaultRunLoopMode]];
    });
    NSModalResponse status = [wait runModal];
    self.checkWindow = nil;
    NSDictionary *review = self.checkResult[@"review"];
    NSString *error = self.checkResult[@"error"];
    self.checkResult = nil;
    BOOL sent = NO;
    if (status == NSModalResponseOK && !review.count) {
        [self notice:@"Check the requirements" detail:error.length && error.length <= 480 ? error :
            @"The local check did not finish. No project was created."];
    } else if (status == NSModalResponseOK) {
        NSAlert *decision = [NSAlert new];
        decision.messageText = [@"Review " stringByAppendingString:review[@"name"]];
        if (request[@"attenuator"]) {
            NSTextField *body = [NSTextField wrappingLabelWithString:review[@"detail"]];
            body.preferredMaxLayoutWidth = 462;
            body.font = [NSFont systemFontOfSize:13];
            body.frame = NSMakeRect(0, 0, 462, ceil(body.intrinsicContentSize.height) + 6);
            body.selectable = YES;
            decision.accessoryView = body;
        } else {
            decision.informativeText = review[@"detail"];
        }
        [decision addButtonWithTitle:@"Choose folder…"];
        [decision addButtonWithTitle:@"Edit requirements"].keyEquivalent = @"\033";
        if ([decision runModal] == NSAlertFirstButtonReturn) {
            NSOpenPanel *panel = [NSOpenPanel openPanel];
            panel.canChooseDirectories = YES;
            panel.canChooseFiles = NO;
            panel.allowsMultipleSelection = NO;
            panel.prompt = @"Create project";
            panel.message = [NSString stringWithFormat:@"Create a new folder named “%@” here and open its schematic in Copperpath. Existing folders won’t be replaced.", review[@"name"]];
            if ([panel runModal] == NSModalResponseOK) {
                struct stat info;
                const char *folder = panel.URL.fileSystemRepresentation;
                struct stat existing;
                if (folder && !lstat(folder, &info) && S_ISDIR(info.st_mode) &&
                    lstat([panel.URL URLByAppendingPathComponent:review[@"name"]].fileSystemRepresentation, &existing) &&
                    errno == ENOENT) {
                    sent = [self send:@{@"create":review[@"review"], @"folder":panel.URL.path,
                                      @"device":@(info.st_dev), @"inode":@(info.st_ino)} to:input.fileHandleForWriting];
                }
                if (!sent) [self notice:@"Choose another location" detail:@"Check that the folder exists and the project name is unused."];
            }
        }
    }
    [input.fileHandleForWriting closeFile];
    if (!sent) {
        self.session = nil;
        return NO;
    }
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_UTILITY, 0), ^{
        NSData *data = [errors.fileHandleForReading readDataToEndOfFile];
        [worker waitUntilExit];
        dispatch_async(dispatch_get_main_queue(), ^{
            self.session = nil;
            if (worker.terminationStatus) {
                NSString *detail = [[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding];
                [self notice:@"Check the project folder" detail:detail.length && detail.length <= 480 ? detail :
                    @"The session stopped. Inspect the chosen folder before creating another design."];
            }
            [NSApp terminate:nil];
        });
    });
    return YES;
}

- (NSView *)numberForm:(NSArray *)fields inputs:(NSMutableDictionary *)inputs
{
    NSView *form = [[NSView alloc] initWithFrame:NSMakeRect(0, 0, 398, fields.count*31)];
    CGFloat y = form.frame.size.height-26;
    NSTextField *previous = nil;
    for (NSArray *row in fields) {
        NSTextField *caption = [NSTextField labelWithString:row[0]];
        caption.frame = NSMakeRect(0, y+2, 194, 20);
        [form addSubview:caption];
        for (NSInteger i = 1; i < (NSInteger)row.count; i++) {
            BOOL range = row.count == 3;
            NSTextField *field = [[NSTextField alloc] initWithFrame:NSMakeRect(196+(i-1)*104, y, range ? 98 : 202, 24)];
            NSString *hint = range ? (i == 1 ? @"Minimum" : @"Maximum") : @"";
            field.placeholderString = hint;
            field.accessibilityLabel = [NSString stringWithFormat:@"%@ %@", row[0], hint];
            if (previous) previous.nextKeyView = field;
            previous = field;
            [form addSubview:field];
            inputs[row[i]] = field;
        }
        y -= 31;
    }
    return form;
}

- (void)designAttenuator
{
    // Keep the same editable draft after clarification, cancel and review.
    NSView *form = [[NSView alloc] initWithFrame:NSMakeRect(0, 0, 442, 286)];
    NSTextField *caption = [NSTextField labelWithString:@"Project name"];
    caption.frame = NSMakeRect(0, 258, 116, 20);
    [form addSubview:caption];
    NSTextField *name = [[NSTextField alloc] initWithFrame:NSMakeRect(124, 256, 318, 24)];
    name.accessibilityLabel = caption.stringValue;
    [form addSubview:name];

    NSTextField *label = [NSTextField labelWithString:@"Requirements"];
    label.font = [NSFont boldSystemFontOfSize:13];
    label.frame = NSMakeRect(0, 225, 180, 20);
    [form addSubview:label];
    NSTextField *hint = [NSTextField labelWithString:@"One instruction per line"];
    hint.alignment = NSTextAlignmentRight;
    hint.textColor = NSColor.secondaryLabelColor;
    hint.frame = NSMakeRect(190, 225, 252, 20);
    [form addSubview:hint];

    NSScrollView *scroll = [[NSScrollView alloc] initWithFrame:NSMakeRect(0, 88, 442, 134)];
    scroll.hasVerticalScroller = YES;
    scroll.autohidesScrollers = YES;
    scroll.borderType = NSBezelBorder;
    NSTextView *brief = [[NSTextView alloc] initWithFrame:NSMakeRect(0, 0, scroll.contentSize.width, 128)];
    brief.font = [NSFont systemFontOfSize:14];
    brief.textContainerInset = NSMakeSize(6, 6);
    brief.textContainer.widthTracksTextView = YES;
    brief.autoresizingMask = NSViewWidthSizable;
    brief.richText = NO;
    brief.importsGraphics = NO;
    brief.automaticTextReplacementEnabled = NO;
    brief.automaticSpellingCorrectionEnabled = NO;
    brief.automaticDataDetectionEnabled = NO;
    brief.accessibilityLabel = @"Attenuator requirements";
    scroll.documentView = brief;
    [form addSubview:scroll];
    NSPopUpButton *topology = [[NSPopUpButton alloc] initWithFrame:NSMakeRect(-3, 48, 448, 28) pullsDown:NO];
    [topology addItemsWithTitles:@[@"Compare both and balance margins", @"T  ·  two series resistors", @"Pi  ·  two shunts to return"]];
    topology.accessibilityLabel = @"Circuit choice";
    [form addSubview:topology];
    NSTextField *note = [NSTextField wrappingLabelWithString:
        @"Compare nearby E24 values for loss, port resistance and peak power. Only a circuit meeting all three limits can be created."];
    note.textColor = NSColor.secondaryLabelColor;
    note.frame = NSMakeRect(0, 0, 442, 42);
    [form addSubview:note];
    name.nextKeyView = brief;
    brief.nextKeyView = topology;

    for (;;) {
        NSAlert *editor = [NSAlert new];
        editor.messageText = @"Design a resistive attenuator";
        editor.informativeText = @"Use an equal resistive source and load with a shared return. This local tool reads the phrases in the example. No AI or network.";
        editor.accessoryView = form;
        [editor addButtonWithTitle:@"Compare designs"];
        [editor addButtonWithTitle:@"Use example"];
        [editor addButtonWithTitle:@"Cancel"].keyEquivalent = @"\033";
        editor.window.initialFirstResponder = name.stringValue.length ? brief : name;
        NSModalResponse action = [editor runModal];
        if (action == NSAlertSecondButtonReturn) {
            if (brief.string.length) {
                NSAlert *ask = [NSAlert new];
                ask.messageText = @"Replace the requirements in this draft?";
                [ask addButtonWithTitle:@"Keep writing"];
                [ask addButtonWithTitle:@"Use example"];
                if ([ask runModal] != NSAlertSecondButtonReturn) continue;
            }
            brief.string = @"Make a 6 dB pad for 50 Ω source and load.\nLoss tolerance 0.5 dB.\nMatch both ports within 5%.\nUse 1% resistors.\n1 V peak open circuit.\nLimit each resistor to 25 mW.";
            if (!name.stringValue.length) name.stringValue = @"BenchPad";
        } else if (action == NSAlertFirstButtonReturn) {
            NSString *project = [name.stringValue stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
            NSString *choice = @[@"Balanced", @"T", @"Pi"][topology.indexOfSelectedItem];
            if ([self checkDesign:@{@"name":project, @"attenuator":brief.string, @"topology":choice}]) return;
        } else {
            [NSApp terminate:nil];
            return;
        }
    }
}

- (void)designFilter
{
    NSArray *fields = @[
        @[@"Project name", @"name"], @[@"Maximum input · V DC", @"volts"],
        @[@"Source resistance · Ω", @"sourceMin", @"sourceMax"],
        @[@"Load to return · kΩ", @"loadMin", @"loadMax"],
        @[@"DC output / input · %", @"gainMin", @"gainMax"],
        @[@"Pole frequency · Hz", @"poleMin", @"poleMax"],
        @[@"Maximum draw · µA DC", @"draw"], @[@"Resistors · ± %", @"resistor"],
        @[@"Effective capacitance · ± %", @"capacitor"]
    ];
    NSMutableDictionary *inputs = [NSMutableDictionary dictionary];
    NSView *form = [self numberForm:fields inputs:inputs];
    for (;;) {
        NSAlert *prompt = [NSAlert new];
        prompt.messageText = @"Design a filtered input";
        prompt.informativeText = @"A passive divider with a shared return. Use 0–12 V DC, resistive source and load, and operating tolerances. Compare E24 resistors (1–10 kΩ) and E12 capacitors (10–100 nF) locally.";
        prompt.accessoryView = form;
        [prompt addButtonWithTitle:@"Check design"];
        [prompt addButtonWithTitle:@"Practice values"];
        [prompt addButtonWithTitle:@"Cancel"].keyEquivalent = @"\033";
        prompt.window.initialFirstResponder = inputs[@"name"];
        NSModalResponse response = [prompt runModal];
        if (response == NSAlertSecondButtonReturn) {
            for (NSTextField *field in inputs.allValues) {
                if (!field.stringValue.length) continue;
                NSAlert *confirm = [NSAlert new];
                confirm.messageText = @"Replace the values in this form?";
                confirm.informativeText = @"The practice inputs are only an example. No project files will change.";
                [confirm addButtonWithTitle:@"Keep editing"];
                [confirm addButtonWithTitle:@"Use example"];
                if ([confirm runModal] != NSAlertSecondButtonReturn) response = NSAlertFirstButtonReturn;
                break;
            }
            if (response != NSAlertSecondButtonReturn) continue;
            NSDictionary *sample = @{@"name":@"FilterPractice", @"volts":@"3.3", @"sourceMin":@"25", @"sourceMax":@"75",
                @"loadMin":@"200", @"loadMax":@"500", @"gainMin":@"45", @"gainMax":@"50", @"poleMin":@"800",
                @"poleMax":@"1200", @"draw":@"450", @"resistor":@"1", @"capacitor":@"10"};
            for (NSString *key in inputs) [inputs[key] setStringValue:sample[key]];
        } else if (response == NSAlertFirstButtonReturn) {
            NSMutableDictionary *request = [NSMutableDictionary dictionary];
            for (NSString *key in inputs)
                request[key] = [[inputs[key] stringValue] stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
            if ([self checkDesign:request]) return;
        } else {
            [NSApp terminate:nil];
            return;
        }
    }
}

- (void)application:(NSApplication *)application openFiles:(NSArray<NSString *> *)names
{
    if (self.session || self.choosingCircuit || self.sheetGroups) {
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

// The map has no editing channel. Searches stay within the captured drawing.
- (void)filterSheetMap:(NSSearchField *)search
{
    NSString *text = [search.stringValue stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
    NSMutableAttributedString *result = [NSMutableAttributedString new];
    NSDictionary *title = @{NSFontAttributeName:[NSFont boldSystemFontOfSize:14], NSForegroundColorAttributeName:NSColor.labelColor};
    NSDictionary *detail = @{NSFontAttributeName:[NSFont systemFontOfSize:13], NSForegroundColorAttributeName:NSColor.labelColor};
    NSDictionary *muted = @{NSFontAttributeName:[NSFont systemFontOfSize:12], NSForegroundColorAttributeName:NSColor.secondaryLabelColor};
    NSMutableSet<NSString *> *shownWarnings = [NSMutableSet set];
    NSDictionary *warning = @{NSFontAttributeName:[NSFont systemFontOfSize:13 weight:NSFontWeightMedium],
                              NSForegroundColorAttributeName:NSColor.systemOrangeColor};
    NSDictionary *reading = @{NSFontAttributeName:[NSFont systemFontOfSize:13 weight:NSFontWeightMedium],
                              NSForegroundColorAttributeName:NSColor.labelColor};
    NSUInteger matches = 0;
    self.traceIndex = NSNotFound;
    for (NSDictionary *item in self.sheetGroups) {
        NSString *rows = [item[@"rows"] componentsJoinedByString:@"\n"];
        // Some tools emit cautions separately. Include those in searches and
        // filtered results without repeating them when already in the note.
        NSMutableArray<NSString *> *noteLines = [[item[@"note"] componentsSeparatedByString:@"\n"] mutableCopy];
        for (NSString *line in item[@"checks"])
            if (line.length && ![noteLines containsObject:line]) [noteLines addObject:line];
        NSString *notes = [noteLines componentsJoinedByString:@"\n"];
        if (text.length && ![item[@"title"] localizedCaseInsensitiveContainsString:text] &&
            ![rows localizedCaseInsensitiveContainsString:text] &&
            (self.traceButton || ![notes localizedCaseInsensitiveContainsString:text])) continue;
        ++matches;
        if ([item[@"joined"] boolValue] && [item[@"rows"] count] <= 6)
            self.traceIndex = [self.sheetGroups indexOfObjectIdenticalTo:item];
        if (!self.traceButton) {
            // Focus large flat groups without hiding their warnings or losing
            // the full list. Signal-name and diagnostic searches stay intact.
            if (text.length && [item[@"rows"] count] > 8 && ![item[@"title"] localizedCaseInsensitiveContainsString:text]) {
                NSMutableArray *pins = [NSMutableArray array];
                for (NSString *line in item[@"rows"]) {
                    NSString *pin = [line componentsSeparatedByString:@" "].firstObject;
                    NSRange dot = [pin rangeOfString:@"."];
                    if (dot.location != NSNotFound && ([pin caseInsensitiveCompare:text] == NSOrderedSame ||
                        [[pin substringToIndex:dot.location] caseInsensitiveCompare:text] == NSOrderedSame))
                        [pins addObject:line];
                }
                if (pins.count && pins.count < [item[@"rows"] count]) {
                    rows = [NSString stringWithFormat:@"%@\nShowing %lu of %lu pins. Clear the search to see all.",
                            [pins componentsJoinedByString:@"\n"], (unsigned long)pins.count,
                            (unsigned long)[item[@"rows"] count]];
                }
            }
            [result appendAttributedString:[[NSAttributedString alloc] initWithString:item[@"title"] attributes:title]];
            NSArray<NSString *> *lines = [notes componentsSeparatedByString:@"\n"];
            [result appendAttributedString:[[NSAttributedString alloc] initWithString:
                [NSString stringWithFormat:@"    %@\n",lines.firstObject] attributes:muted]];
            for (NSUInteger i = 1; i < lines.count; ++i) {
                BOOL caution = [item[@"checks"] containsObject:lines[i]];
                if (caution && [shownWarnings containsObject:lines[i]]) continue;
                if (caution) [shownWarnings addObject:lines[i]];
                NSMutableParagraphStyle *spacing = [NSMutableParagraphStyle new];
                spacing.paragraphSpacingBefore = 3;
                spacing.paragraphSpacing = 3;
                NSMutableDictionary *style = [(caution ? warning : reading) mutableCopy];
                style[NSParagraphStyleAttributeName] = spacing;
                [result appendAttributedString:[[NSAttributedString alloc] initWithString:
                    [lines[i] stringByAppendingString:@"\n"] attributes:style]];
            }
        } else {
            [result appendAttributedString:[[NSAttributedString alloc] initWithString:[item[@"title"] stringByAppendingString:@"\n"] attributes:title]];
            [result appendAttributedString:[[NSAttributedString alloc] initWithString:[notes stringByAppendingString:@"\n"] attributes:muted]];
        }
        [result appendAttributedString:[[NSAttributedString alloc] initWithString:[rows stringByAppendingString:@"\n\n"] attributes:detail]];
    }
    if (matches != 1) self.traceIndex = NSNotFound;
    if (matches > 1 && text.length && self.traceButton)
        [result insertAttributedString:[[NSAttributedString alloc] initWithString:
            [NSString stringWithFormat:@"%lu matches. Narrow to one path to trace pins. Try “Wire ” before a label.\n\n",
             (unsigned long)matches] attributes:detail] atIndex:0];
    BOOL lookup = self.traceButton && self.traceIndex == NSNotFound && text.length;
    BOOL checkRules = [text.uppercaseString hasPrefix:@"CHECK ERC"] || [text.uppercaseString hasPrefix:@"CHECK ELECTRICAL RULES"];
    self.questionButton.title = (!text.length || checkRules) ? @"Check ERC" : @"Ask about this sheet";
    self.traceButton.title = lookup ? (checkRules ? @"Check ERC" : @"Find part or pin") : @"Trace child pins";
    self.traceButton.enabled = lookup || self.traceIndex != NSNotFound;
    if (!result.length)
        [result appendAttributedString:[[NSAttributedString alloc] initWithString:lookup ?
            checkRules ? @"Run KiCad electrical rules on the closed project. Try “Check ERC U2” to focus on one symbol." :
            @"No matching root ports. Choose Find part or pin to look across the saved sheets.\n\n"
             "Try U2, “What powers U2?”, “What drives U2.3?” or “Is U2.3 connected to R1.2?”" :
            self.questionButton ? (checkRules ? @"Check electrical rules on this saved sheet." :
            @"Choose Ask about this sheet to check the saved connections in KiCad. No AI or design changes.\n\nTry “Is this project ready to share?”, “Check libraries”, “What powers U2?”, “Check crystal Y1”, “What sets the voltage on U2?” or “Are U2.7 and R8.1 connected?”") :
            @"No matches. Try a shorter name or a component reference." attributes:detail]];
    [self.sheetText.textStorage setAttributedString:result];
    [self.sheetText scrollRangeToVisible:NSMakeRange(0,0)];
}

- (NSDictionary *)readSheetMap:(NSURL *)project trace:(NSString *)trace load:(NSDictionary *)load
{
    NSURL *contents = [NSBundle.mainBundle.bundleURL URLByAppendingPathComponent:@"Contents"];
    NSTask *worker = [NSTask new];
    worker.executableURL = [contents URLByAppendingPathComponent:@"Resources/WorkerPython/bin/python3.11"];
    NSURL *entry = [contents URLByAppendingPathComponent:@"Resources/Copperpath/experiments/native_editor_v1/installed_entry.py"];
    NSMutableArray *args = [@[@"-I", @"-B", entry.path, @"--sheet-map"] mutableCopy];
    if (trace) [args addObjectsFromArray:@[@"--trace-ports", trace]];
    BOOL sensing = load[@"amps"] != nil;
    BOOL lookup = load[@"question"] != nil;
    if (load) [args addObject:lookup ? @"--trace-component" : sensing ? @"--check-shunts" :
        trace ? @"--check-drawn-load" : @"--estimate-output"];
    [args addObjectsFromArray:@[@"--", project.path]];
    worker.arguments = args;
    worker.environment = @{@"HOME":NSHomeDirectory(), @"PATH":@"/usr/bin:/bin:/usr/sbin:/sbin"};
    worker.currentDirectoryURL = [NSURL fileURLWithPath:NSHomeDirectory() isDirectory:YES];
    NSPipe *result = [NSPipe pipe];
    NSPipe *input = load ? [NSPipe pipe] : nil;
    worker.standardInput = input ?: (id)NSFileHandle.fileHandleWithNullDevice;
    worker.standardOutput = result;
    worker.standardError = result;
    if (![worker launchAndReturnError:nil]) {
        [self notice:@"Could not open the map" detail:@"Check the Copperpath installation."];
        return nil;
    }
    self.session = worker;
    if (load) {
        BOOL sent = [self send:load to:input.fileHandleForWriting];
        [input.fileHandleForWriting closeFile];
        if (!sent) {
            if (worker.running) [worker terminate];
            self.session = nil;
            [self notice:@"Could not send the limits" detail:@"Check the number fields."];
            return nil;
        }
    }
    NSAlert *wait = [NSAlert new];
    BOOL erc = [[load[@"question"] uppercaseString] hasPrefix:@"CHECK ERC"] ||
               [[load[@"question"] uppercaseString] hasPrefix:@"CHECK ELECTRICAL RULES"];
    wait.messageText = erc ? @"Checking electrical rules in KiCad" : lookup ? @"Reading parts and connections in KiCad" : sensing ? @"Checking sense pins and shunt values" :
        load ? @"Rechecking the path and limits" : @"Tracing sheet signals";
    wait.informativeText = (sensing || lookup) ? @"Checking saved sheets on this Mac. No changes will be made." :
        trace ? @"Following wires in the linked child sheets on this Mac. No changes will be made." :
        @"Reading the saved drawing locally. Larger sheets and no-connect marks use KiCad netlist export. No changes will be made.";
    [wait addButtonWithTitle:@"Cancel"].keyEquivalent = @"\033";
    self.checkWindow = wait.window;
    self.checkResult = nil;
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
        NSData *data = [result.fileHandleForReading readDataToEndOfFile];
        [worker waitUntilExit];
        id review = !worker.terminationStatus && data.length && data.length <= 65536 ?
            [NSJSONSerialization JSONObjectWithData:data options:0 error:nil] : nil;
        BOOL valid = [review isKindOfClass:NSDictionary.class] && [review[@"groups"] isKindOfClass:NSArray.class]
                     && (!review[@"pcb"] || [review[@"pcb"] isKindOfClass:NSString.class])
                     && (!review[@"netlist"] || [review[@"netlist"] isKindOfClass:NSString.class])
                     && [review[@"groups"] count] && [review[@"ports"] isKindOfClass:NSNumber.class]
                     && [review[@"sheets"] isKindOfClass:NSNumber.class]
                     && [review[@"snapshot"] isKindOfClass:NSString.class] && [review[@"snapshot"] length] == 64;
        if (valid) {
            for (id group in review[@"groups"]) {
                if (![group isKindOfClass:NSDictionary.class] || ![group[@"title"] isKindOfClass:NSString.class]
                    || ![group[@"rows"] isKindOfClass:NSArray.class] || ![group[@"note"] isKindOfClass:NSString.class]
                    || ![group[@"joined"] isKindOfClass:NSNumber.class]) { valid = NO; break; }
                if (group[@"checks"] && ![group[@"checks"] isKindOfClass:NSArray.class]) { valid = NO; break; }
                for (id line in group[@"checks"])
                    if (![line isKindOfClass:NSString.class]) { valid = NO; break; }
                for (id row in group[@"rows"])
                    if (![row isKindOfClass:NSString.class]) { valid = NO; break; }
            }
        }
        NSDictionary *branch = valid ? review[@"branch"] : nil;
        if (branch) {
            valid = [branch isKindOfClass:NSDictionary.class];
            for (NSString *key in @[@"identity", @"ref", @"pin", @"rail", @"marking", @"percent"])
                valid = valid && [branch[key] isKindOfClass:NSString.class] && [branch[key] length] <= 64;
            valid = valid && [branch[@"identity"] length] == 64;
        }
        NSDictionary *converter = valid ? review[@"converter"] : nil;
        if (converter) {
            valid = !branch && [review[@"flat"] isEqual:@YES] && [converter isKindOfClass:NSDictionary.class];
            for (NSString *key in @[@"ref", @"supply", @"ground", @"output"])
                valid = valid && [converter[key] isKindOfClass:NSString.class] && [converter[key] length] <= 80;
        }
        if (lookup) {
            valid = valid && !branch && !converter && !trace && [review[@"lookup"] isKindOfClass:NSString.class]
                && [review[@"lookup"] length] == 64 && [review[@"question"] isEqual:load[@"question"]]
                && [review[@"snapshot"] isEqual:load[@"identity"]]
                && (![load[@"previous"] length] || [review[@"lookup"] isEqual:load[@"previous"]]);
            if (review[@"gain_inputs"]) {
                NSArray *inputs = review[@"gain_inputs"];
                valid = valid && [inputs isKindOfClass:NSArray.class] && inputs.count == 6;
                if (valid) for (id field in inputs)
                    valid = valid && [field isKindOfClass:NSString.class] && [field length] <= 24;
            }
        } else if (sensing) {
            valid = valid && !branch && !converter && !trace && [review[@"sensing"] isKindOfClass:NSString.class]
                && [review[@"sensing"] length] == 64 && [review[@"estimated"] isKindOfClass:NSNumber.class]
                && [review[@"snapshot"] isEqual:load[@"identity"]]
                && (![load[@"previous"] length] || [review[@"sensing"] isEqual:load[@"previous"]]);
            if (valid) {
                NSUInteger count = 0;
                for (NSDictionary *group in review[@"groups"]) {
                    if (![group[@"estimated"] isKindOfClass:NSNumber.class]) valid = NO;
                    else if ([group[@"estimated"] boolValue]) ++count;
                }
                valid = valid && [review[@"estimated"] isEqual:@(count)] && [review[@"calculated"] isEqual:@(count > 0)];
            }
        } else if (load) {
            NSString *identity = trace ? branch[@"identity"] : review[@"snapshot"];
            valid = valid && (trace || converter) && [review[@"calculated"] isEqual:@YES]
                && [identity isEqual:load[@"identity"]];
        }
        NSString *error = worker.terminationStatus == 1 && data.length <= 480 ?
            [[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding] : nil;
        NSDictionary *packet = @{@"task":worker, @"review":valid ? review : @{}, @"error":error ?: @""};
        [self performSelectorOnMainThread:@selector(localCheckReady:) withObject:packet waitUntilDone:NO
                                    modes:@[NSModalPanelRunLoopMode, NSDefaultRunLoopMode]];
    });
    NSTimer *limit = [NSTimer timerWithTimeInterval:15 repeats:NO block:^(NSTimer *timer){
        if (self.session == worker && worker.running) [worker terminate];
    }];
    [NSRunLoop.currentRunLoop addTimer:limit forMode:NSModalPanelRunLoopMode];
    NSModalResponse status = [wait runModal];
    [limit invalidate];
    self.checkWindow = nil;
    if (status != NSModalResponseOK && worker.running) [worker terminate];
    NSDictionary *review = self.checkResult[@"review"];
    NSString *error = self.checkResult[@"error"];
    self.checkResult = nil;
    self.session = nil;
    if (status != NSModalResponseOK) return nil;
    if (!review.count) {
        [self notice:lookup ? @"Check the part or pin" : load ? @"Estimate unavailable" : @"Map unavailable"
              detail:error.length ? error : @"Check the saved root sheet in KiCad."];
        return nil;
    }

    return review;
}

- (NSString *)gainQuestion:(NSMutableArray<NSString *> *)draft
{
    NSAlert *form = [NSAlert new];
    form.messageText = @"Check loaded gain";
    form.informativeText = @"One sheet with ideal resistors, capacitors, inductors and single-row connectors. Use pins from the signal list. Other ports stay open.";
    NSArray *labels = @[@"Input pin", @"Output pin", @"Shared return", @"Frequency (Hz)", @"Source series (Ω)", @"Load to return (Ω)"];
    NSArray *examples = @[@"J1.1", @"J2.1", @"J1.2", @"1.5 kHz", @"50", @"100 kΩ"];
    NSView *body = [[NSView alloc] initWithFrame:NSMakeRect(0,0,420,174)];
    NSMutableArray<NSTextField *> *entries = [NSMutableArray array];
    for (NSInteger i = 0; i < 6; ++i) {
        CGFloat x = 216*(i%2), y = 116-58*(i/2);
        NSTextField *caption = [NSTextField labelWithString:labels[i]];
        caption.frame = NSMakeRect(x,y+27,198,19);
        [body addSubview:caption];
        NSTextField *entry = [[NSTextField alloc] initWithFrame:NSMakeRect(x,y,198,25)];
        entry.accessibilityLabel = labels[i];
        entry.placeholderString = [@"e.g. " stringByAppendingString:examples[i]];
        entry.stringValue = draft[i];
        [entries.lastObject setNextKeyView:entry];
        [body addSubview:entry];
        [entries addObject:entry];
    }
    form.accessoryView = body;
    [form addButtonWithTitle:@"Check gain"];
    [form addButtonWithTitle:@"Cancel"];
    form.window.initialFirstResponder = entries.firstObject;
    NSModalResponse action = [form runModal];
    for (NSInteger i = 0; i < 6; ++i)
        draft[i] = [entries[i].stringValue stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
    if (action != NSAlertFirstButtonReturn) return nil;
    // Bare numbers use the field labels. Leave explicit units intact for
    // the shared question parser, including units it needs to refuse.
    NSString *(^quantity)(NSString *, NSString *) = ^NSString *(NSString *value, NSString *unit) {
        if ([value rangeOfString:@"^[0-9]+(\\.[0-9]+)?$" options:NSRegularExpressionSearch].location != NSNotFound)
            return [NSString stringWithFormat:@"%@ %@",value,unit];
        return value;
    };
    return [NSString stringWithFormat:@"Gain %@ to %@ return %@ at %@ source %@ load %@",
            draft[0],draft[1],draft[2],quantity(draft[3],@"Hz"),quantity(draft[4],@"ohm"),quantity(draft[5],@"ohm")];
}

- (BOOL)showSheetMap:(NSURL *)project
{
    NSDictionary *root = [self readSheetMap:project trace:nil load:nil];
    if (!root) return YES;
    NSString *query = @"";
    NSString *rootSearch = @"";
    NSDictionary *detail = nil;
    NSDictionary *drawing = nil;
    NSString *token = nil;
    NSString *amps = @"";
    NSString *ampDraft = @"";
    NSString *senseSource = @"";
    BOOL refreshFailed = NO;
    NSMutableArray *gainDraft = [@[@"", @"", @"", @"", @"", @""] mutableCopy];
    NSMutableDictionary *limits = [NSMutableDictionary dictionary];
    while (YES) {
        NSDictionary *review = detail ?: root;
        BOOL flat = [review[@"flat"] isEqual:@YES];
        NSAlert *map = [NSAlert new];
        map.messageText = [@"Sheet signals · " stringByAppendingString:project.lastPathComponent.stringByDeletingPathExtension];
        BOOL sensing = detail[@"sensing"] != nil;
        BOOL lookup = detail[@"lookup"] != nil;
        BOOL erc = [detail[@"erc_review"] isEqual:@YES];
        map.informativeText = [detail[@"handoff_review"] isEqual:@YES] ?
            @"Saved files only · electrical checks use bundled libraries. Review part choices and project files below. Reopen after edits. No design changes." :
            erc ?
            @"Saved sheets · bundled libraries. ERC groups can differ from symbol locations. See KiCad’s Electrical Rules Checker for all findings and project libraries." :
            [detail[@"library_review"] isEqual:@YES] ?
            @"Project library files · saved board and schematic. Your files are unchanged. Check again after changes." :
            [detail[@"order_review"] isEqual:@YES] ?
            @"Repeated LCSC or manufacturer and part codes on saved sheets. Verify the BOM and datasheets before ordering. No online lookup." :
            [detail[@"supply_review"] isEqual:@YES] ?
            @"Saved pin declarations only. A symbol or power flag cannot prove a supply is present. Check the source, return and operating limits. ERC and PCB wiring unchecked." :
            detail[@"gain_inputs"] ? @"Saved sheet · nominal gain and phase. Other external connections open. No PCB, hardware or unsaved edits checked." :
            lookup ? [NSString stringWithFormat:
            @"Results for “%@”\nSaved KiCad netlist. Fitted parts, PCB wiring, operation and unsaved edits are unchecked.",
            detail[@"question"]] :
            sensing ? [NSString stringWithFormat:
            @"%@ Saved INA226 and INA238 connections only. Addresses are 7-bit. Other devices may be missing. "
             "Verify the fitted parts, ratings and PCB.",
            !amps.length ? @"Choose a current to estimate drop and dissipation." :
            [NSString stringWithFormat:@"Checked %@ of %lu shunts at %@ A each. Review limits below.",
                review[@"estimated"],(unsigned long)[review[@"groups"] count],amps]] :
            flat && review[@"netlist"] ? [NSString stringWithFormat:
            @"%@\n%@ Copper, ERC and unsaved edits unchecked. Reopen to refresh.",
            review[@"netlist"],review[@"pcb"] ?: @"Saved sheet only."] :
            flat && review[@"pcb"] ? [review[@"pcb"] stringByAppendingString:
            @" Saved pin groups only. Copper, circuit operation and unsaved edits are unchecked. Reopen to refresh."] :
            flat ? [NSString stringWithFormat:
            @"%@ pins on the saved sheet. Search by part, pin or signal. Drawing only. Library assignments, operation and PCB wiring are unchecked. Reopen to refresh.",
            review[@"ports"]] : detail == drawing && limits.count ?
            @"Earlier saved trace. Draft limits kept. No current estimate. Reopen the map if the project has changed." : detail ?
            @"Partial drawing evidence from saved sheets. Pin types come from symbols. Check the full netlist and device data before changing a circuit." :
            [NSString stringWithFormat:
            @"%@ ports on %@ blocks. Filter root wires here, or ask about a part or pin to check all saved sheets locally. Reopen to refresh.",
            review[@"ports"],review[@"sheets"]];
        if (refreshFailed && (!detail || lookup))
            map.informativeText = @"Last check incomplete. Earlier saved results are shown. Reopen the map after changes.";
        else if (lookup && ![query isEqual:detail[@"question"]])
            map.informativeText = [NSString stringWithFormat:@"Draft not checked. Showing “%@”.\n%@",
                                   detail[@"question"], map.informativeText];
        NSView *body = [[NSView alloc] initWithFrame:NSMakeRect(0,0,480,320)];
        NSSearchField *search = [[NSSearchField alloc] initWithFrame:NSMakeRect(0,292,480,26)];
        search.placeholderString = flat ? @"Find a signal or ask “Is this project ready to share?”" : @"Find U2.3, ask “What powers U2?” or type “Check ERC”";
        search.sendsSearchStringImmediately = YES;
        search.target = self;
        search.action = @selector(filterSheetMap:);
        if (!detail || lookup) {
            search.stringValue = query;
            [body addSubview:search];
        }
        NSScrollView *scroll = [NSTextView scrollableTextView];
        scroll.frame = NSMakeRect(0,0,480,detail && !lookup ? 320 : 280);
        [body addSubview:scroll];
        self.sheetText = scroll.documentView;
        self.sheetText.editable = NO;
        self.sheetText.textContainerInset = NSMakeSize(8,8);
        self.sheetGroups = review[@"groups"];
        map.accessoryView = body;
        if (lookup) {
            search.action = NULL;
            search.target = nil;
            [map addButtonWithTitle:@"Look up again"];
            map.window.initialFirstResponder = search;
        } else if (!detail) {
            if (!flat) self.traceButton = [map addButtonWithTitle:@"Trace child pins"];
            map.window.initialFirstResponder = search;
        }
        NSButton *ask = nil;
        if (flat && !detail) {
            ask = [map addButtonWithTitle:@"Ask about this sheet"];
            ask.toolTip = @"Ask about a part, a connection or a supply. Clear the search to check electrical rules.";
            self.questionButton = ask;
        }
        NSButton *back = [map addButtonWithTitle:detail ? @"Back to signals" : @"Back to project"];
        NSButton *sense = nil;
        if (sensing || (!detail && (!flat || [review[@"monitors"] isEqual:@YES]))) {
            sense = [map addButtonWithTitle:sensing ? (amps.length ? @"Change current…" : @"Test a current…")
                                                    : @"Trace monitors…"];
            sense.toolTip = @"Follow INA226 and INA238 inputs on the saved schematic. Test a current without changing the design.";
        }
        NSButton *gain = nil;
        if ((flat && !detail) || detail[@"gain_inputs"]) {
            gain = [map addButtonWithTitle:detail ? @"Change load or pins…" : @"Check gain…"];
            gain.toolTip = @"Estimate loaded gain and phase on an ideal resistor and capacitor network.";
        }
        NSButton *rules = nil;
        if (lookup && !erc) {
            rules = [map addButtonWithTitle:@"Check ERC"];
            rules.toolTip = @"Check the electrical rules across the saved sheets.";
        }
        NSButton *orders = nil;
        if (!detail && !flat) {
            orders = [map addButtonWithTitle:@"Check parts"];
            orders.toolTip = @"Compare repeated order codes on the saved schematic sheets.";
        }
        NSDictionary *converter = review[@"converter"];
        NSButton *estimate = nil;
        if (converter) estimate = [map addButtonWithTitle:detail ? @"Adjust voltages…" :
            [NSString stringWithFormat:@"Estimate %@ output…", converter[@"ref"]]];
        if (detail[@"branch"]) [map addButtonWithTitle:detail[@"calculated"] ? @"Adjust limits…" : @"Test as pull-up…"];
        [map addButtonWithTitle:@"Done"].keyEquivalent = @"\033";
        [self filterSheetMap:lookup ? nil : search];
        NSModalResponse action = [map runModal];
        if (!detail) [self filterSheetMap:search];
        self.sheetText = nil;
        self.traceButton = nil;
        self.questionButton = nil;
        BOOL askFlat = ask && action == NSAlertFirstButtonReturn + (NSInteger)[map.buttons indexOfObjectIdenticalTo:ask];
        BOOL checkRules = rules && action == NSAlertFirstButtonReturn + (NSInteger)[map.buttons indexOfObjectIdenticalTo:rules];
        BOOL testAC = gain && action == NSAlertFirstButtonReturn + (NSInteger)[map.buttons indexOfObjectIdenticalTo:gain];
        if (testAC) {
            query = search.stringValue;
            NSString *request = [self gainQuestion:gainDraft];
            if (!request) continue;
            NSDictionary *answer = [self readSheetMap:project trace:nil load:@{@"identity":root[@"snapshot"],
                @"previous":senseSource, @"question":request}];
            refreshFailed = !answer;
            if (answer) {
                if (!detail) rootSearch = query;
                query = request;
                detail = answer;
                senseSource = answer[@"lookup"];
            }
            continue;
        }
        if (lookup && !checkRules && action != NSAlertFirstButtonReturn) {
            if (action != NSAlertSecondButtonReturn) return NO;
            query = rootSearch;
            detail = nil;
            continue;
        }
        BOOL compareParts = orders && action == NSAlertFirstButtonReturn + (NSInteger)[map.buttons indexOfObjectIdenticalTo:orders];
        if (askFlat || compareParts || checkRules || ((lookup || (!detail && !flat && self.traceIndex == NSNotFound)) && action == NSAlertFirstButtonReturn)) {
            if (!detail) rootSearch = search.stringValue;
            query = checkRules ? @"Check ERC" : compareParts ? @"Check parts before ordering" :
                [search.stringValue stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
            if (askFlat && !query.length) query = @"Check ERC";
            NSDictionary *answer = [self readSheetMap:project trace:nil load:@{@"identity":root[@"snapshot"],
                @"previous":senseSource, @"question":query}];
            refreshFailed = !answer;
            if (answer) {
                detail = answer;
                if (answer[@"gain_inputs"]) [gainDraft setArray:answer[@"gain_inputs"]];
                senseSource = answer[@"lookup"];
            } else if (!detail || checkRules) {
                query = detail ? detail[@"question"] : rootSearch;
            }
            continue;
        }
        if (sense && action == NSAlertFirstButtonReturn + (NSInteger)[map.buttons indexOfObjectIdenticalTo:sense]) {
            if (!detail) {
                query = search.stringValue;
                amps = @"";
                detail = [self readSheetMap:project trace:nil load:@{@"identity":root[@"snapshot"],
                    @"previous":senseSource, @"amps":amps}];
                if (detail) senseSource = detail[@"sensing"];
                continue;
            }
            NSAlert *prompt = [NSAlert new];
            prompt.messageText = @"Check current sensing";
            prompt.informativeText = @"Estimate voltage drop and heating without driving the hardware. "
                "Enter a current per shunt, positive from IN+ to IN−. Clear it to show wiring only.";
            NSMutableDictionary *inputs = [NSMutableDictionary dictionary];
            prompt.accessoryView = [self numberForm:@[@[@"Current per shunt · A", @"amps"]] inputs:inputs];
            [inputs[@"amps"] setStringValue:ampDraft];
            prompt.window.initialFirstResponder = inputs[@"amps"];
            [prompt addButtonWithTitle:@"Trace and calculate"];
            [prompt addButtonWithTitle:@"Cancel"].keyEquivalent = @"\033";
            if ([prompt runModal] == NSAlertFirstButtonReturn) {
                amps = [[inputs[@"amps"] stringValue] stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
                ampDraft = amps;
                detail = [self readSheetMap:project trace:nil load:@{@"identity":root[@"snapshot"],
                    @"previous":senseSource, @"amps":amps}];
                if (detail) senseSource = detail[@"sensing"];
            }
            continue;
        }
        if (estimate && action == NSAlertFirstButtonReturn + (NSInteger)[map.buttons indexOfObjectIdenticalTo:estimate]) {
            if (!detail) query = search.stringValue;
            NSMutableDictionary *inputs = [NSMutableDictionary dictionary];
            NSAlert *prompt = [NSAlert new];
            prompt.messageText = [NSString stringWithFormat:@"%@ · ideal MCP4725 output", converter[@"ref"]];
            prompt.informativeText = [NSString stringWithFormat:
                @"Output on %@. Enter the voltage from %@ to %@. A net name is not a measurement. "
                 "Assumes normal mode, without loading or device errors. No changes will be made.",
                converter[@"output"], converter[@"supply"], converter[@"ground"]];
            prompt.accessoryView = [self numberForm:@[
                @[@"Supply (VDD) · V", @"supply"], @[@"Target output · V", @"target"]] inputs:inputs];
            for (NSString *key in limits) [inputs[key] setStringValue:limits[key]];
            prompt.window.initialFirstResponder = inputs[@"supply"];
            [prompt addButtonWithTitle:@"Calculate"];
            [prompt addButtonWithTitle:@"Cancel"].keyEquivalent = @"\033";
            if ([prompt runModal] == NSAlertFirstButtonReturn) {
                for (NSString *key in inputs)
                    limits[key] = [[inputs[key] stringValue] stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
                // A failed or cancelled recheck cannot display an older estimate.
                detail = [self readSheetMap:project trace:nil
                    load:@{@"limits":limits, @"identity":root[@"snapshot"]}];
            }
            continue;
        }
        if (detail[@"branch"] && action == NSAlertSecondButtonReturn) {
            NSDictionary *branch = detail[@"branch"];
            NSMutableDictionary *inputs = [NSMutableDictionary dictionary];
            NSAlert *prompt = [NSAlert new];
            prompt.messageText = [NSString stringWithFormat:@"Test %@ as a pull-up", branch[@"ref"]];
            prompt.informativeText = [NSString stringWithFormat:
                @"Assume %@ (%@) alone pulls this signal toward %@. Confirm the rail and driver limits from your design. Include all bus capacitance and operating variation. No changes will be made.",
                branch[@"ref"], branch[@"marking"], branch[@"rail"]];
            prompt.accessoryView = [self numberForm:@[
                @[@"Bus capacitance · pF",@"pf"], @[@"Max rise (30–70%) · ns",@"ns"],
                @[@"Pull-up rail · V",@"rail"], @[@"Max low level · V",@"low"],
                @[@"Guaranteed sink · mA",@"ma"], @[@"Resistance spread · ± %",@"percent"]] inputs:inputs];
            if (!limits.count) limits[@"percent"] = branch[@"percent"];
            for (NSString *key in limits) [inputs[key] setStringValue:limits[key]];
            prompt.window.initialFirstResponder = inputs[@"pf"];
            [prompt addButtonWithTitle:@"Calculate"];
            [prompt addButtonWithTitle:@"Cancel"].keyEquivalent = @"\033";
            NSModalResponse choice = [prompt runModal];
            if (choice == NSAlertFirstButtonReturn) {
                for (NSString *key in inputs)
                    limits[key] = [[inputs[key] stringValue] stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
                detail = drawing;
                BOOL valid = YES;
                for (NSString *number in limits.allValues)
                    if (!number.length || number.length > 10) valid = NO;
                if (!valid) {
                    [self notice:@"Check the six limits" detail:@"Enter each value in the indicated units using up to ten characters. Your draft is still here."];
                    continue;
                }
                NSDictionary *checked = [self readSheetMap:project trace:token
                    load:@{@"limits":limits, @"identity":branch[@"identity"]}];
                if (checked) detail = checked;
            }
            continue;
        }
        self.sheetGroups = nil;
        if (flat && !detail) return action == NSAlertFirstButtonReturn + (NSInteger)[map.buttons indexOfObjectIdenticalTo:back];
        if (detail) {
            if (action != NSAlertFirstButtonReturn) return NO;
            if (!converter) [limits removeAllObjects];
            drawing = detail = nil;
            continue;
        }
        if (action != NSAlertFirstButtonReturn) return action == NSAlertSecondButtonReturn;
        query = search.stringValue;
        if (self.traceIndex != NSNotFound) {
            token = [NSString stringWithFormat:@"%@:%lu", root[@"snapshot"], (unsigned long)self.traceIndex];
            drawing = detail = [self readSheetMap:project trace:token load:nil];
        }
    }
}

- (void)openInteractiveDesign:(NSURL *)document
{
    if (self.session) {
        [self showBusyNotice];
        return;
    }
    NSString *projectName = document.lastPathComponent;
    if ([document.pathExtension isEqualToString:@"kicad_pro"] &&
        [projectName rangeOfCharacterFromSet:NSCharacterSet.controlCharacterSet].location == NSNotFound &&
        IsRegularDesignFile(document)) {
        NSURL *base = document.URLByDeletingPathExtension;
        NSURL *board = [base URLByAppendingPathExtension:@"kicad_pcb"];
        NSURL *sheet = [base URLByAppendingPathExtension:@"kicad_sch"];
        BOOL hasBoard = IsRegularDesignFile(board);
        if (IsRegularDesignFile(sheet)) {
            NSAlert *editors = [NSAlert new];
            editors.alertStyle = NSAlertStyleInformational;
            editors.messageText = projectName.stringByDeletingPathExtension;
            editors.informativeText = hasBoard ?
                @"Open the board or a schematic working copy. For a read-only look, inspect saved copper and pad assignments, or map the root sheet’s signal paths." :
                @"Open a schematic working copy, or search the saved drawing for connected pins and sheet signals.";
            if (hasBoard) [editors addButtonWithTitle:@"Open PCB"];
            [editors addButtonWithTitle:@"Open schematic"];
            editors.buttons.firstObject.keyEquivalent = @"\r";
            if (hasBoard) [editors addButtonWithTitle:@"Inspect copper snapshot"];
            [editors addButtonWithTitle:@"Map sheet signals…"];
            [editors addButtonWithTitle:@"Cancel"].keyEquivalent = @"\033";
            NSModalResponse choice;
            while ((choice = [editors runModal]) == NSAlertFirstButtonReturn + (hasBoard ? 3 : 1)) {
                if (![self showSheetMap:document]) {
                    [NSApp terminate:nil];
                    return;
                }
            }
            if (!hasBoard) {
                // Preserve the project entry's checks for legacy or conflicting files.
                if (choice == NSAlertFirstButtonReturn) [self launch:document blankSheet:NO];
                else [NSApp terminate:nil];
                return;
            }
            if (choice == NSAlertFirstButtonReturn) document = board;
            else if (choice == NSAlertSecondButtonReturn) document = sheet;
            else if (choice == NSAlertThirdButtonReturn) {
                [self launch:board blankSheet:NO copperSnapshot:YES];
                return;
            }
            else {
                [NSApp terminate:nil];
                return;
            }
        }
    }
    [self launch:document blankSheet:NO];
}

- (void)applicationDidFinishLaunching:(NSNotification *)note
{
    dispatch_async(dispatch_get_main_queue(), ^{
        if (self.opening || self.session) return;
        self.opening = YES;
        [NSApp activateIgnoringOtherApps:YES];
        NSAlert *welcome = [NSAlert new];
        welcome.messageText = @"Open a design in Copperpath";
        welcome.informativeText = @"Choose an existing KiCad project to open its board or schematic. Start from a blank sheet or design a filter or attenuator from your requirements.";
        [welcome addButtonWithTitle:@"Choose a design…"];
        [welcome addButtonWithTitle:@"New schematic"];
        [welcome addButtonWithTitle:@"Try the example"];
        [welcome addButtonWithTitle:@"Design from requirements…"];
        [welcome addButtonWithTitle:@"Cancel"].keyEquivalent = @"\033";
        NSModalResponse choice = [welcome runModal];
        if (choice == NSAlertFirstButtonReturn) {
            NSOpenPanel *panel = [NSOpenPanel openPanel];
            panel.title = @"Choose a KiCad design";
            panel.message = @"Choose a project, PCB or schematic. If the project has both designs, you can choose which one to open.";
            panel.prompt = @"Open project";
            panel.canChooseDirectories = NO;
            panel.allowsMultipleSelection = NO;
            panel.allowedContentTypes = @[[UTType typeWithFilenameExtension:@"kicad_pro"],[UTType typeWithFilenameExtension:@"kicad_pcb"],[UTType typeWithFilenameExtension:@"kicad_sch"]];
            if ([panel runModal] == NSModalResponseOK) [self openInteractiveDesign:panel.URL];
            else [NSApp terminate:nil];
        } else if (choice == NSAlertSecondButtonReturn) {
            [self launch:nil blankSheet:YES];
        } else if (choice == NSAlertThirdButtonReturn) {
            [self launch:nil blankSheet:NO];
        } else if (choice == NSAlertThirdButtonReturn + 1) {
            self.choosingCircuit = YES;
            NSAlert *kind = [NSAlert new];
            kind.messageText = @"What should the circuit do?";
            kind.informativeText = @"Reduce a signal between matched ports, or scale and filter a voltage. Both options create a new schematic after you review the result.";
            [kind addButtonWithTitle:@"Resistive attenuator…"];
            [kind addButtonWithTitle:@"Filtered input…"];
            [kind addButtonWithTitle:@"Cancel"].keyEquivalent = @"\033";
            NSModalResponse circuit = [kind runModal];
            if (circuit == NSAlertFirstButtonReturn) [self designAttenuator];
            else if (circuit == NSAlertSecondButtonReturn) [self designFilter];
            else [NSApp terminate:nil];
            self.choosingCircuit = NO;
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
