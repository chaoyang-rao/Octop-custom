// Personal macOS builds only. The WebView can exchange realtime events but never
// obtains a credential, chooses a network host, or reads another app's cookies.
#import <AppKit/AppKit.h>
#import <WebKit/WebKit.h>
#import <Security/Security.h>
#import <sys/file.h>
#import <sys/stat.h>

typedef void (^QReply)(id, NSString *);
static NSDictionary *query(NSNumber *owner) {
    return @{(__bridge id)kSecClass:(__bridge id)kSecClassGenericPassword,
             (__bridge id)kSecAttrService:@"com.octop.trial1225.qwen-realtime",
             (__bridge id)kSecAttrAccount:owner.stringValue};
}
static NSDictionary *credentials(NSNumber *owner) {
    NSMutableDictionary *q=[query(owner) mutableCopy];
    q[(__bridge id)kSecReturnData]=@YES;
    CFTypeRef value=NULL;
    OSStatus status=SecItemCopyMatching((__bridge CFDictionaryRef)q,&value);
    if (status==errSecItemNotFound) return @{};
    if (status!=errSecSuccess) return nil;
    id config=[NSJSONSerialization JSONObjectWithData:CFBridgingRelease(value) options:0 error:nil];
    return [config isKindOfClass:NSDictionary.class]?config:nil;
}
static BOOL storeCredentials(NSNumber *owner, NSDictionary *config) {
    NSMutableDictionary *q=[query(owner) mutableCopy];
    NSData *data=[NSJSONSerialization dataWithJSONObject:config options:0 error:nil];
    NSDictionary *attrs=@{(__bridge id)kSecValueData:data};
    OSStatus status=SecItemUpdate((__bridge CFDictionaryRef)q,(__bridge CFDictionaryRef)attrs);
    if (status==errSecItemNotFound) {
        [q addEntriesFromDictionary:attrs];
        status=SecItemAdd((__bridge CFDictionaryRef)q,NULL);
    }
    return status==errSecSuccess;
}
static BOOL validConfig(NSString *workspace, NSString *key) {
    return [workspace isKindOfClass:NSString.class] && [key isKindOfClass:NSString.class] &&
        [workspace rangeOfString:@"\\A[a-zA-Z0-9][a-zA-Z0-9-]{0,61}[a-zA-Z0-9]\\z" options:NSRegularExpressionSearch].location!=NSNotFound &&
        [key rangeOfString:@"\\A[!-~]{12,512}\\z" options:NSRegularExpressionSearch].location!=NSNotFound;
}

static NSString *ensureVoiceStateDir(void) {
    NSString *dir=[NSHomeDirectory() stringByAppendingPathComponent:@".octop-assistant-trial-1225"];
    (void)mkdir(dir.fileSystemRepresentation,0700);
    return dir;
}
static BOOL isDesktopVoiceBundle(NSString *bundle) {
    return [bundle isEqual:@"com.chaoyangrao.octopcustom"] ||
           [bundle isEqual:@"com.chaoyangrao.octopcustom.assistanttrial1225"];
}
static BOOL isCompanionVoiceBundle(NSString *bundle) {
    return [bundle isEqual:@"com.chaoyangrao.octop.companion"] ||
           [bundle isEqual:@"com.chaoyangrao.octop.companion.trial1225"];
}
// Preferences are not secrets. Do not rewrite a Keychain item (or its ACL)
// whenever the user changes a voice between Octop and Dora.
static NSString *voicePath(NSNumber *owner) {
    NSString *name=[NSString stringWithFormat:@".octop-assistant-trial-1225/qwen-%@.voice",owner];
    return [NSHomeDirectory() stringByAppendingPathComponent:name];
}
// Mirrors the IDs verified in dashboard/src/components/VoiceStage/qwenVoices.ts.
// Preserve the empty value for local speech and older saved choices.
static BOOL knownVoice(NSString *voice) {
    return [voice isKindOfClass:NSString.class] && [@[
        @"",
        @"Maia", @"Liora Mira", @"Katerina", @"Zane", @"Theo Calm", @"Raymond",
        @"Tina", @"Cindy", @"Ryan", @"Mia", @"Cici", @"Serena",
        @"Evan", @"Qiao", @"Momo", @"Wil", @"Angel", @"Li Cassian",
        @"Joyner", @"Gold", @"Jennifer", @"Aiden", @"Mione", @"Sunny",
        @"Dylan", @"Eric", @"Peter", @"Joseph Chen", @"Marcus", @"Li",
        @"Rocky", @"Kiki", @"Sohee", @"Eliška", @"Alek", @"Arda",
        @"Dolce", @"Lenn", @"Ono Anna", @"Sonrisa", @"Bodega", @"Andre",
        @"Radio Gol", @"Rizky", @"Roya", @"Hana", @"Jakub", @"Griet",
        @"Marina", @"Siiri", @"Ingrid", @"Sigga", @"Bea", @"Chloe",
        @"Emilien", @"longanlingxin",
    ] containsObject:voice];
}
static NSString *currentVoice(NSNumber *owner, NSDictionary *config) {
    if (!config[@"key"]) return @"";
    NSString *voice=[NSString stringWithContentsOfFile:voicePath(owner) encoding:NSUTF8StringEncoding error:nil];
    if (knownVoice(voice)) return voice;
    // Earlier private builds stored the selected voice in the Keychain payload.
    return knownVoice(config[@"voice"]) ? config[@"voice"] : @"Maia";
}
static BOOL saveVoice(NSNumber *owner, NSString *voice) {
    (void)ensureVoiceStateDir();
    return knownVoice(voice) && [voice writeToFile:voicePath(owner) atomically:YES encoding:NSUTF8StringEncoding error:nil];
}

// Nominal Beijing prices in micro-yuan. Never store audio, text or request IDs.
static double tokenCount(NSDictionary *details, NSString *key) {
    id value=[details isKindOfClass:NSDictionary.class]?details[key]:nil;
    return [value isKindOfClass:NSNumber.class] && [value doubleValue]>0?[value doubleValue]:0;
}
static double usageCost(NSDictionary *usage) {
    NSDictionary *in=usage[@"input_tokens_details"], *out=usage[@"output_tokens_details"];
    return 1.5*tokenCount(in,@"text_tokens")+6*tokenCount(in,@"audio_tokens")+
           4.5*tokenCount(out,@"text_tokens")+12*tokenCount(out,@"audio_tokens");
}
static double monthly(NSNumber *owner, double fee) {
    NSDateFormatter *format=[NSDateFormatter new];
    format.locale=[NSLocale localeWithLocaleIdentifier:@"en_US_POSIX"];
    format.timeZone=[NSTimeZone timeZoneWithName:@"Asia/Shanghai"];
    format.dateFormat=@"yyyyMM";
    NSString *dir=ensureVoiceStateDir();
    NSString *file=[dir stringByAppendingPathComponent:[NSString stringWithFormat:@"qwen-%@-%@.usage",owner,[format stringFromDate:NSDate.date]]];
    int fd=open(file.fileSystemRepresentation,O_RDWR|O_CREAT|O_NOFOLLOW|O_CLOEXEC,0600);
    if (fd<0) return -1;
    double total=0;
    struct stat st;
    if (fstat(fd,&st) || !S_ISREG(st.st_mode) || st.st_uid!=getuid() ||
        flock(fd,LOCK_EX|LOCK_NB)) { close(fd); return -1; }
    ssize_t n=pread(fd,&total,sizeof(total),0);
    if ((n!=0 && n!=sizeof(total)) || total<0 || !isfinite(total)) { close(fd); return -1; }
    if (fee>0) {
        total+=fee;
        if (pwrite(fd,&total,sizeof(total),0)!=sizeof(total)) total=-1;
    }
    close(fd);
    return total/1000000;
}

// Map transport metadata to the fixed vocabulary used by the trial clients.
// Never forward NSError descriptions, server close reasons, URLs or headers.
static NSString *transportFailure(NSInteger http, NSInteger ws, NSInteger code) {
    if (http==401 || http==403 || http==407) return @"auth";
    if (http==402) return @"quota";
    if (http==408 || http==504) return @"timeout";
    if (http==429) return @"rate_limit";
    if (http>=500 && http<=599) return @"service";
    if (http>=300 && http<500) return @"protocol";
    switch (ws) {
        case 1000: return @"closed";
        case 1002: case 1003: case 1007: case 1008: case 1009: case 1010:
            return @"protocol";
        case 1011: case 1012: case 1014: return @"service";
        case 1013: return @"rate_limit";
    }
    switch (code) {
        case NSURLErrorTimedOut: return @"timeout";
        case NSURLErrorUserCancelledAuthentication:
        case NSURLErrorUserAuthenticationRequired:
        case NSURLErrorClientCertificateRejected:
        case NSURLErrorClientCertificateRequired: return @"auth";
        case NSURLErrorBadURL:
        case NSURLErrorUnsupportedURL:
        case NSURLErrorHTTPTooManyRedirects:
        case NSURLErrorRedirectToNonExistentLocation:
        case NSURLErrorCannotDecodeRawData:
        case NSURLErrorCannotDecodeContentData:
        case NSURLErrorCannotParseResponse: return @"protocol";
        case NSURLErrorBadServerResponse: return @"service";
        case NSURLErrorCancelled: return ws ? @"network" : @"closed";
        default: return @"network";
    }
}

static BOOL validDiagnostic(NSString *phase, NSString *reason, NSNumber *attempt) {
    return [phase isKindOfClass:NSString.class] &&
        [@[@"open",@"handshake",@"configure",@"ready",@"read",@"send",@"server",@"response",
           @"audio",@"queue",@"timeout",@"interrupt",@"reconnect",@"retry",@"recovered",
           @"exhausted",@"idle",@"close",@"preview"] containsObject:phase] &&
        [reason isKindOfClass:NSString.class] &&
        [@[@"network",@"timeout",@"auth",@"quota",@"rate_limit",@"service",@"protocol",
           @"closed",@"budget",@"keychain",@"missing",@"ok",@"unknown",@"overflow",
           @"no_audio",@"cancel",@"conflict"] containsObject:reason] &&
        [attempt isKindOfClass:NSNumber.class] &&
        CFGetTypeID((__bridge CFTypeRef)attempt)!=CFBooleanGetTypeID() &&
        attempt.doubleValue>=0 && attempt.doubleValue<=99 && attempt.doubleValue==attempt.integerValue;
}

// Shared, best-effort and bounded. A busy writer or unsafe path never blocks a call.
static void appendDiagnostic(NSString *directory, NSData *line) {
    int dir=open(directory.fileSystemRepresentation,O_RDONLY|O_NOFOLLOW|O_DIRECTORY|O_CLOEXEC);
    if (dir<0) return;
    int fd=openat(dir,"qwen-realtime.jsonl",O_CREAT|O_WRONLY|O_APPEND|O_NOFOLLOW|O_CLOEXEC|O_NONBLOCK,0600);
    close(dir);
    if (fd<0) return;
    struct stat st;
    if (!flock(fd,LOCK_EX|LOCK_NB) && !fstat(fd,&st) && S_ISREG(st.st_mode) &&
        st.st_nlink==1 && st.st_uid==getuid() && !fchmod(fd,0600) &&
        (st.st_size+line.length<=65536 || !ftruncate(fd,0))) {
        (void)write(fd,line.bytes,line.length);
    }
    close(fd);
}

static BOOL diagnostic(NSString *phase, NSString *reason, NSNumber *attempt,
                       NSInteger http, NSInteger ws, NSInteger code) {
    if (!validDiagnostic(phase,reason,attempt)) return NO;
    BOOL pet=isCompanionVoiceBundle(NSBundle.mainBundle.bundleIdentifier);
    NSDictionary *row=@{@"time":@((long long)NSDate.date.timeIntervalSince1970),
                        @"client":pet?@"dora":@"octop", @"phase":phase, @"reason":reason,
                        @"attempt":@(attempt.integerValue), @"http":@(http), @"ws":@(ws), @"code":@(code)};
    NSMutableData *data=[[NSJSONSerialization dataWithJSONObject:row options:0 error:nil] mutableCopy];
    [data appendBytes:"\n" length:1];
    appendDiagnostic(ensureVoiceStateDir(),data);
    return YES;
}

@interface QwenConnection : NSObject <WKScriptMessageHandlerWithReply, NSURLSessionTaskDelegate>
@property(nonatomic,strong) NSURL *origin;
@property(nonatomic,strong) NSURLSession *client;
@property(nonatomic,strong) NSURLSessionWebSocketTask *task;
@property(nonatomic,copy) NSString *session;
@property(nonatomic,strong) NSNumber *owner;
@property(nonatomic,strong) NSTimer *expiry;
@property(nonatomic,copy) NSString *failure;
@property(nonatomic,assign) BOOL configuring;
@end

@implementation QwenConnection
- (void)URLSession:(NSURLSession *)session task:(NSURLSessionTask *)task
 willPerformHTTPRedirection:(NSHTTPURLResponse *)response newRequest:(NSURLRequest *)request
 completionHandler:(void (^)(NSURLRequest *))completionHandler { completionHandler(nil); }
- (void)stopWithFailure:(NSString *)reason {
    [self.expiry invalidate]; self.expiry=nil;
    [self.task cancelWithCloseCode:NSURLSessionWebSocketCloseCodeNormalClosure reason:nil];
    [self.client invalidateAndCancel];
    self.client=nil; self.task=nil;
    self.failure=reason;
    if (!reason) { self.session=nil; self.owner=nil; }
}
- (void)close { [self stopWithFailure:nil]; }
- (void)fail:(NSString *)reason phase:(NSString *)phase error:(NSError *)error reply:(QReply)reply {
    NSHTTPURLResponse *response=(NSHTTPURLResponse *)self.task.response;
    NSInteger http=[response isKindOfClass:NSHTTPURLResponse.class]?response.statusCode:0;
    // A rejected upgrade can supply its HTTP response only in the task error.
    if (!http) {
        for (id value in error.userInfo.allValues) {
            if ([value isKindOfClass:NSHTTPURLResponse.class]) {
                http=[(NSHTTPURLResponse *)value statusCode];
                break;
            }
        }
    }
    NSInteger ws=self.task.closeCode;
    NSInteger code=[error.domain isEqual:NSURLErrorDomain]?error.code:0;
    NSString *category=reason?:transportFailure(http,ws,code);
    diagnostic(phase,category,@0,http,ws,code);
    [self stopWithFailure:category];
    if (reply) reply(nil,category);
}
- (void)touch {
    if (!self.expiry) {
        __weak QwenConnection *weak=self;
        self.expiry=[NSTimer scheduledTimerWithTimeInterval:35 repeats:NO block:^(NSTimer *timer) {
            if (weak.expiry==timer) [weak fail:@"timeout" phase:@"idle" error:nil reply:nil];
        }];
    } else self.expiry.fireDate=[NSDate dateWithTimeIntervalSinceNow:35];
}
- (void)status:(NSNumber *)owner config:(NSDictionary *)config reply:(QReply)reply {
    if (!config) { reply(nil,@"keychain"); return; }
    reply(@{@"configured":@(config[@"key"]!=nil),@"voice":currentVoice(owner,config),
            @"spent":@(monthly(owner,0))},nil);
}
- (void)configure:(NSNumber *)owner window:(NSWindow *)window config:(NSDictionary *)old reply:(QReply)reply {
    if (!window || self.configuring || self.task) {reply(nil,@"busy");return;}
    NSAlert *alert=[NSAlert new];
    alert.messageText=@"千问实时语音 · 北京";
    alert.informativeText=@"仅供本机 Octop 和哆啦个人体验版共用。保存后启用实时语音，通话音频、业务词和专家答复摘要将发给阿里云百炼，按量计费。密钥保存在 Mac 钥匙串。";
    NSView *form=[[NSView alloc] initWithFrame:NSMakeRect(0,0,340,70)];
    NSTextField *workspace=[[NSTextField alloc] initWithFrame:NSMakeRect(0,39,340,26)];
    workspace.placeholderString=@"业务空间 ID（Workspace ID）";
    workspace.stringValue=old[@"workspace"]?:@"";
    NSSecureTextField *secret=[[NSSecureTextField alloc] initWithFrame:NSMakeRect(0,5,340,26)];
    secret.placeholderString=@"百炼 API Key";
    [form addSubview:workspace]; [form addSubview:secret]; alert.accessoryView=form;
    [alert addButtonWithTitle:@"保存并启用"]; [alert addButtonWithTitle:@"取消"];
    if (old[@"key"]) [alert addButtonWithTitle:@"移除授权"];
    alert.window.initialFirstResponder=workspace;
    self.configuring=YES;
    [alert beginSheetModalForWindow:window completionHandler:^(NSModalResponse action){
        self.configuring=NO;
        if (action==NSAlertThirdButtonReturn) {
            OSStatus result=SecItemDelete((__bridge CFDictionaryRef)query(owner));
            if (result!=errSecSuccess && result!=errSecItemNotFound) {reply(nil,@"keychain");return;}
            [NSFileManager.defaultManager removeItemAtPath:voicePath(owner) error:nil];
            [self status:owner config:@{} reply:reply];return;
        }
        if (action!=NSAlertFirstButtonReturn) { [self status:owner config:old reply:reply]; return; }
        NSString *space=[workspace.stringValue stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
        NSString *key=[secret.stringValue stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
        secret.stringValue=@"";
        if (!validConfig(space,key)) {reply(nil,@"invalid");return;}
        NSDictionary *config=@{@"workspace":space,@"key":key};
        NSString *voice=currentVoice(owner,old);
        if (!storeCredentials(owner,config)) {reply(nil,@"keychain");return;}
        if (!saveVoice(owner,voice.length?voice:@"Maia")) {reply(nil,@"voice");return;}
        [self status:owner config:config reply:reply];
    }];
}
- (void)userContentController:(WKUserContentController *)controller
      didReceiveScriptMessage:(WKScriptMessage *)message replyHandler:(QReply)reply {
    WKSecurityOrigin *frame=message.frameInfo.securityOrigin;
    BOOL local=self.origin.isFileURL
        ? (message.frameInfo.request.URL.isFileURL && [message.frameInfo.request.URL.path.stringByStandardizingPath isEqual:self.origin.path.stringByStandardizingPath])
        : [frame.host isEqual:self.origin.host] && [frame.protocol isEqual:self.origin.scheme] && frame.port==self.origin.port.integerValue;
    if (!message.frameInfo.isMainFrame || !local || ![message.body isKindOfClass:NSDictionary.class]) {
        reply(nil,@"protocol"); return;
    }
    NSDictionary *body=message.body;
    NSString *op=body[@"op"], *session=body[@"session"];
    NSNumber *owner=body[@"owner"];
    if (![owner isKindOfClass:NSNumber.class] || owner.integerValue<=0 || ![op isKindOfClass:NSString.class]) {
        reply(nil,@"protocol");return;
    }
    if ([op isEqual:@"diagnostic"]) {
        // A final diagnostic may arrive after close. Only validate the UUID. Never log it.
        if (![session isKindOfClass:NSString.class] || ![[NSUUID alloc] initWithUUIDString:session] ||
            !diagnostic(body[@"phase"],body[@"reason"],body[@"attempt"],0,0,0)) {
            reply(nil,@"protocol"); return;
        }
        reply(@YES,nil); return;
    }
    BOOL opening=[op isEqual:@"open"];
    if (opening && (![session isKindOfClass:NSString.class] || ![[NSUUID alloc] initWithUUIDString:session])) {
        reply(nil,@"protocol");return;
    }
    if (opening && self.task && [self.session isEqual:session] && [self.owner isEqual:owner]) {
        reply(@YES,nil);return;
    }
    if ([@[@"status",@"configure",@"select",@"open"] containsObject:op]) {
        NSDictionary *config=credentials(owner);
        if (!config) {
            if (opening) diagnostic(@"open",@"keychain",@0,0,0,0);
            reply(nil,@"keychain"); return;
        }
        if ([op isEqual:@"status"]) { [self status:owner config:config reply:reply];return; }
        if ([op isEqual:@"configure"]) {
            [self configure:owner window:message.webView.window config:config reply:reply];return;
        }
        if (!validConfig(config[@"workspace"],config[@"key"])) {
            if (opening) diagnostic(@"open",@"missing",@0,0,0,0);
            reply(nil,@"missing"); return;
        }
        if ([op isEqual:@"select"]) {
            NSString *voice=body[@"voice"];
            if (!saveVoice(owner,voice)) {reply(nil,@"voice");return;}
            [self status:owner config:config reply:reply];return;
        }
        double cost=monthly(owner,0);
        if (cost<0 || cost>=30) {
            diagnostic(@"open",@"budget",@0,0,0,0);
            reply(nil,@"budget");return;
        }
        [self close];
        NSString *address=[NSString stringWithFormat:@"wss://%@.cn-beijing.maas.aliyuncs.com/api-ws/v1/realtime?model=qwen3.8-omni-flash-realtime",config[@"workspace"]];
        NSMutableURLRequest *request=[NSMutableURLRequest requestWithURL:[NSURL URLWithString:address]];
        [request setValue:[@"Bearer " stringByAppendingString:config[@"key"]] forHTTPHeaderField:@"Authorization"];
        NSURLSessionConfiguration *options=NSURLSessionConfiguration.ephemeralSessionConfiguration;
        options.URLCache=nil; options.HTTPCookieStorage=nil; options.URLCredentialStorage=nil;
        options.timeoutIntervalForRequest=20;
        self.client=[NSURLSession sessionWithConfiguration:options delegate:self delegateQueue:NSOperationQueue.mainQueue];
        self.task=[self.client webSocketTaskWithRequest:request];
        self.session=session; self.owner=owner;
        [self touch]; [self.task resume]; reply(@YES,nil); return;
    }
    if (![self.session isEqual:session] || ![self.owner isEqual:owner]) {reply(nil,@"closed");return;}
    NSURLSessionWebSocketTask *task=self.task;
    if ([op isEqual:@"close"]) {[self close];reply(@YES,nil);return;}
    if (!task) { reply(nil,self.failure?:@"closed"); return; }
    if ([op isEqual:@"read"]) {
        [task receiveMessageWithCompletionHandler:^(NSURLSessionWebSocketMessage *msg,NSError *error) {
            if (self.task!=task) {
                reply(nil,[self.session isEqual:session] && self.failure?self.failure:@"closed");return;
            }
            if (error || !msg) { [self fail:nil phase:@"read" error:error reply:reply];return; }
            NSData *data=msg.data?:[msg.string dataUsingEncoding:NSUTF8StringEncoding];
            NSDictionary *event=data?[NSJSONSerialization JSONObjectWithData:data options:0 error:nil]:nil;
            if (![event isKindOfClass:NSDictionary.class] || ![event[@"type"] isKindOfClass:NSString.class]) {
                [self fail:@"protocol" phase:@"read" error:nil reply:reply];return;
            }
            [self touch];
            if ([event[@"type"] isEqual:@"response.done"] &&
                [event[@"response"] isKindOfClass:NSDictionary.class]) {
                NSDictionary *usage=event[@"response"][@"usage"];
                if ([usage isKindOfClass:NSDictionary.class]) {
                    double cost=monthly(owner,usageCost(usage));
                    if (cost<0 || cost>=30) {
                        [self fail:@"budget" phase:@"read" error:nil reply:reply];return;
                    }
                }
            }
            reply(event,nil);
        }];return;
    }
    NSString *packet=body[@"packet"];
    if ([op isEqual:@"send"] && [packet isKindOfClass:NSString.class] && packet.length<=65536) {
        [self touch];
        [task sendMessage:[[NSURLSessionWebSocketMessage alloc] initWithString:packet] completionHandler:^(NSError *error){
            if (self.task!=task) {
                reply(nil,[self.session isEqual:session] && self.failure?self.failure:@"closed");return;
            }
            if (error) { [self fail:nil phase:@"send" error:error reply:reply];return; }
            reply(@YES,nil);
        }];return;
    }
    reply(nil,@"protocol");
}
@end

void OctopQwenAttach(WKWebView *web, NSURL *origin) {
    NSString *bundle=NSBundle.mainBundle.bundleIdentifier;
    BOOL main=isDesktopVoiceBundle(bundle) &&
        [origin.host isEqual:@"127.0.0.1"] && [origin.scheme isEqual:@"http"];
    BOOL pet=isCompanionVoiceBundle(bundle) && origin.isFileURL;
    if (!main && !pet) return;
    WKUserContentController *controller=web.configuration.userContentController;
    QwenConnection *handler=[QwenConnection new];
    handler.origin=origin;
    [controller removeScriptMessageHandlerForName:@"octopRealtime" contentWorld:WKContentWorld.pageWorld];
    [controller addScriptMessageHandlerWithReply:handler contentWorld:WKContentWorld.pageWorld name:@"octopRealtime"];
    extern void OctopSpeakerAttach(WKWebView *, NSURL *);
    OctopSpeakerAttach(web, origin);
}
