#import <AppKit/AppKit.h>
#import <WebKit/WebKit.h>
#import <dlfcn.h>

// Only the main frame of this window's bound local dashboard may speak.
static WKWebView *OctopWebView(NSView *view) {
    if ([view isKindOfClass:WKWebView.class]) return (WKWebView *)view;
    for (NSView *child in view.subviews) {
        WKWebView *web = OctopWebView(child);
        if (web) return web;
    }
    return nil;
}

typedef void (^SpeechReply)(id, NSString *);

@interface OctopSpeechHandler : NSObject <WKScriptMessageHandlerWithReply>
@property(nonatomic,retain) NSURL *origin;
@property(nonatomic,retain) NSTask *reader;
@property(nonatomic,copy) SpeechReply completion;
@end

@implementation OctopSpeechHandler
- (void)finish:(NSString *)result {
    if (self.completion) self.completion(result, nil);
    self.completion = nil;
    self.reader = nil;
}
- (void)stop {
    if (self.reader.running) [self.reader terminate];
    [self finish:@"stopped"];
}
- (void)userContentController:(WKUserContentController *)controller
      didReceiveScriptMessage:(WKScriptMessage *)message replyHandler:(SpeechReply)reply {
    WKSecurityOrigin *sender = message.frameInfo.securityOrigin;
    if (!message.frameInfo.isMainFrame || ![sender.host isEqual:self.origin.host] ||
        ![sender.protocol isEqual:self.origin.scheme] || sender.port != self.origin.port.integerValue ||
        ![message.body isKindOfClass:NSDictionary.class]) {
        reply(nil, @"Invalid request");
        return;
    }
    NSDictionary *body = message.body;
    if ([body[@"op"] isEqual:@"stop"]) { [self stop]; reply(@"stopped",nil); return; }
    NSString *text = body[@"text"];
    if (![body[@"op"] isEqual:@"speak"] || ![text isKindOfClass:NSString.class] ||
        !text.length || text.length > 32000) {
        reply(nil, @"Invalid speech request");
        return;
    }
    [self stop];
    NSTask *task = [[[NSTask alloc] init] autorelease];
    NSPipe *pipe = [NSPipe pipe];
    task.executableURL = [NSBundle.mainBundle.bundleURL URLByAppendingPathComponent:@"Contents/Helpers/OctopReader"];
    NSNumber *voice=body[@"voice"];
    if ([voice isKindOfClass:NSNumber.class] && voice.intValue>=45 && voice.intValue<=52)
        task.arguments=@[@"--voice",@(voice.intValue).stringValue];
    task.standardInput = pipe;
    task.standardOutput = [NSFileHandle fileHandleWithNullDevice];
    task.standardError = [NSFileHandle fileHandleWithNullDevice];
    task.terminationHandler = ^(NSTask *child) {
        dispatch_async(dispatch_get_main_queue(), ^{
            if (child == self.reader) {
                [self finish:child.terminationStatus == 2 ? @"unavailable" : @"done"];
            }
        });
    };
    if (![task launchAndReturnError:NULL]) { reply(@"unavailable",nil); return; }
    self.completion = reply;
    self.reader = task;
    NSData *payload = [text dataUsingEncoding:NSUTF8StringEncoding];
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
        [pipe.fileHandleForWriting writeData:payload error:NULL];
        [pipe.fileHandleForWriting closeAndReturnError:NULL];
    });
}
- (void)dealloc {
    [self stop];
    [_origin release];
    [super dealloc];
}
@end

void OctopAttachSpeech(void *window, const char *origin) {
    NSString *helper = [NSBundle.mainBundle.bundlePath stringByAppendingPathComponent:@"Contents/Helpers/OctopReader"];
    if (![NSFileManager.defaultManager isExecutableFileAtPath:helper]) return;
    WKWebView *web = OctopWebView([(NSWindow *)window contentView]);
    if (!web) return;
    WKUserContentController *controller = web.configuration.userContentController;
    [controller removeScriptMessageHandlerForName:@"octopSpeech" contentWorld:WKContentWorld.pageWorld];
    OctopSpeechHandler *handler = [[OctopSpeechHandler alloc] init];
    handler.origin = [NSURL URLWithString:[NSString stringWithUTF8String:origin]];
    [controller addScriptMessageHandlerWithReply:handler contentWorld:WKContentWorld.pageWorld name:@"octopSpeech"];
    NSString *lib=[NSBundle.mainBundle.privateFrameworksPath stringByAppendingPathComponent:@"libOctopASR.dylib"];
    void *module=dlopen(lib.fileSystemRepresentation, RTLD_LOCAL|RTLD_NOW);
    if (module) {
        void (*attach)(WKWebView *, NSURL *)=dlsym(module,"OctopASRAttach");
        if(attach)attach(web,handler.origin);
    }
    [handler release];
}
