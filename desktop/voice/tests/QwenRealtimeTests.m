// Offline macOS bridge checks. Compile this file alone with -fobjc-arc and
// Foundation, AppKit, Security, WebKit. Run with a writable scratch directory.
#import <AppKit/AppKit.h>
#import <WebKit/WebKit.h>
#import <Security/Security.h>
#import <assert.h>

static NSString *testHome;
#define NSHomeDirectory() testHome
#define SecItemCopyMatching(...) (abort(), errSecParam)
#define SecItemUpdate(...) (abort(), errSecParam)
#define SecItemAdd(...) (abort(), errSecParam)
#define SecItemDelete(...) (abort(), errSecParam)
#import "../QwenRealtime.m"
void OctopSpeakerAttach(WKWebView *web, NSURL *origin) { (void)web; (void)origin; }

@interface TestSocket : NSObject
@property(nonatomic,strong) NSHTTPURLResponse *response;
@property(nonatomic,assign) NSInteger closeCode;
@property(nonatomic,copy) void (^receive)(NSURLSessionWebSocketMessage *, NSError *);
@property(nonatomic,copy) void (^send)(NSError *);
@property(nonatomic,assign) BOOL cancelled;
@end
@implementation TestSocket
- (void)receiveMessageWithCompletionHandler:(void (^)(NSURLSessionWebSocketMessage *,NSError *))block {
    self.receive=block;
}
- (void)sendMessage:(NSURLSessionWebSocketMessage *)message completionHandler:(void (^)(NSError *))block {
    self.send=block;
}
- (void)cancelWithCloseCode:(NSInteger)code reason:(NSData *)reason { self.cancelled=YES; }
@end

@interface TestMessage : NSObject
@property(nonatomic,strong) NSDictionary *body;
@property(nonatomic,strong) NSURLRequest *request;
@end
@implementation TestMessage
- (TestMessage *)frameInfo { return self; }
- (BOOL)isMainFrame { return YES; }
- (id)securityOrigin { return nil; }
@end

static TestSocket *attach(QwenConnection *bridge) {
    [bridge close];
    TestSocket *socket=[TestSocket new];
    bridge.task=(id)socket;
    bridge.origin=[NSURL fileURLWithPath:@"/fixture/index.html"];
    bridge.session=NSUUID.UUID.UUIDString;
    bridge.owner=@12345678;
    [bridge touch];
    return socket;
}

static void invoke(QwenConnection *bridge, NSString *op, NSDictionary *fields, QReply reply) {
    TestMessage *event=[TestMessage new];
    event.request=[NSURLRequest requestWithURL:bridge.origin];
    NSMutableDictionary *data=[@{@"owner":bridge.owner,@"session":bridge.session,@"op":op} mutableCopy];
    [data addEntriesFromDictionary:fields];
    event.body=data;
    [bridge userContentController:(id)event didReceiveScriptMessage:(id)event replyHandler:reply];
}

static void testFailures(void) {
    NSDictionary *usage=@{@"input_tokens_details":NSNull.null,
                          @"output_tokens_details":@{@"text_tokens":NSNull.null,@"audio_tokens":@10}};
    assert(usageCost(usage)==120);
    assert([transportFailure(401,1006,NSURLErrorBadServerResponse) isEqual:@"auth"]);
    assert([transportFailure(403,0,0) isEqual:@"auth"]);
    assert([transportFailure(402,0,0) isEqual:@"quota"]);
    assert([transportFailure(429,0,0) isEqual:@"rate_limit"]);
    assert([transportFailure(504,0,0) isEqual:@"timeout"]);
    assert([transportFailure(503,0,0) isEqual:@"service"]);
    assert([transportFailure(400,0,0) isEqual:@"protocol"]);
    assert([transportFailure(101,1000,0) isEqual:@"closed"]);
    assert([transportFailure(101,1006,0) isEqual:@"network"]);
    assert([transportFailure(101,1009,0) isEqual:@"protocol"]);
    assert([transportFailure(101,1011,0) isEqual:@"service"]);
    assert([transportFailure(101,1013,0) isEqual:@"rate_limit"]);
    assert([transportFailure(0,0,NSURLErrorUserAuthenticationRequired) isEqual:@"auth"]);
    assert([transportFailure(0,0,NSURLErrorTimedOut) isEqual:@"timeout"]);
    assert([transportFailure(0,0,NSURLErrorCannotParseResponse) isEqual:@"protocol"]);
    assert([transportFailure(0,0,NSURLErrorNetworkConnectionLost) isEqual:@"network"]);
}

static void testSocketIsolation(QwenConnection *bridge) {
    TestSocket *old=attach(bridge);
    __block int closed=0;
    QReply stale=^(id result, NSString *err) {
        assert(!result && [err isEqual:@"closed"]);
        closed++;
    };
    invoke(bridge,@"read",@{},stale);
    invoke(bridge,@"send",@{@"packet":@"{}"},stale);
    TestSocket *current=attach(bridge);
    assert(old.cancelled);
    old.receive(nil,[NSError errorWithDomain:NSURLErrorDomain code:NSURLErrorTimedOut userInfo:nil]);
    old.send(nil);
    old.receive=nil; old.send=nil;
    assert(closed==2 && (id)bridge.task==current && !current.cancelled);
    __block BOOL duplicate=NO;
    invoke(bridge,@"open",@{},^(id result, NSString *err){ duplicate=[result boolValue] && !err; });
    assert(duplicate && (id)bridge.task==current);
    bridge.expiry.fireDate=[NSDate dateWithTimeIntervalSinceNow:1];
    __block BOOL received=NO;
    invoke(bridge,@"read",@{},^(id result, NSString *err){
        received=!err && [result[@"type"] isEqual:@"response.created"];
    });
    current.receive([[NSURLSessionWebSocketMessage alloc] initWithString:@"{\"type\":\"response.created\"}"],nil);
    current.receive=nil;
    assert(received && bridge.expiry.fireDate.timeIntervalSinceNow>30);

    __block NSString *failure=nil;
    QReply record=^(id result,NSString *err){ failure=err; };
    invoke(bridge,@"read",@{},record);
    [bridge.expiry fire];
    current.receive(nil,[NSError errorWithDomain:NSURLErrorDomain code:NSURLErrorCancelled userInfo:nil]);
    current.receive=nil;
    assert([failure isEqual:@"timeout"] && !bridge.task);
    current=attach(bridge);
    invoke(bridge,@"read",@{},record);
    current.receive([[NSURLSessionWebSocketMessage alloc] initWithString:@"[]"],nil);
    current.receive=nil;
    assert([failure isEqual:@"protocol"] && current.cancelled);
    current=attach(bridge);
    invoke(bridge,@"read",@{},record);
    NSHTTPURLResponse *denied=[[NSHTTPURLResponse alloc] initWithURL:[NSURL URLWithString:@"https://example.invalid/private"] statusCode:403 HTTPVersion:nil headerFields:nil];
    current.receive(nil,[NSError errorWithDomain:NSURLErrorDomain code:NSURLErrorBadServerResponse
                                        userInfo:@{@"response":denied}]);
    current.receive=nil;
    assert([failure isEqual:@"auth"] && current.cancelled);
    current=attach(bridge);
    invoke(bridge,@"send",@{@"packet":@"{}"},record);
    current.response=[[NSHTTPURLResponse alloc] initWithURL:[NSURL URLWithString:@"https://example.invalid/private"] statusCode:429 HTTPVersion:nil headerFields:nil];
    current.send([NSError errorWithDomain:NSURLErrorDomain code:NSURLErrorBadServerResponse
                                userInfo:@{NSLocalizedDescriptionKey:@"do not log this"}]);
    current.send=nil;
    assert([failure isEqual:@"rate_limit"] && !bridge.task);
}

static void testDiagnostic(QwenConnection *bridge,NSString *directory) {
    NSString *log=[directory stringByAppendingPathComponent:@"qwen-realtime.jsonl"];
    NSString *raw=[NSString stringWithContentsOfFile:log encoding:NSUTF8StringEncoding error:nil];
    assert(raw && ![raw containsString:@"do not log this"] && ![raw containsString:@"example.invalid"]);
    assert([raw containsString:@"rate_limit"] && [raw containsString:@"429"]);
    assert(!validDiagnostic(@"open\nsecret",@"timeout",@1));
    assert(!validDiagnostic(@"read",@"timeout",@YES));
    assert(!validDiagnostic(@"read",@"timeout",@1.5));
    assert(!validDiagnostic(@"read",@"timeout",@100));
    assert(!validDiagnostic(@"read",@"timeout",@(-1)));
    __block BOOL rejected=NO;
    invoke(bridge,@"diagnostic",@{@"phase":@"read",@"reason":@"test content",@"attempt":@1},
           ^(id result, NSString *err){ rejected=[err isEqual:@"protocol"]; });
    assert(rejected && [raw isEqual:[NSString stringWithContentsOfFile:log encoding:NSUTF8StringEncoding error:nil]]);
    assert([[NSMutableData dataWithLength:65530] writeToFile:log atomically:NO]);
    __block BOOL reported=NO;
    invoke(bridge,@"diagnostic",@{@"phase":@"retry",@"reason":@"network",@"attempt":@3,@"extra":@"discard"},
           ^(id result, NSString *err){ reported=[result boolValue] && !err; });
    struct stat st;
    assert(reported && !stat(log.fileSystemRepresentation,&st) && (st.st_mode&0777)==0600 && st.st_size<65536);
    NSDictionary *row=[NSJSONSerialization JSONObjectWithData:[NSData dataWithContentsOfFile:log] options:0 error:nil];
    assert(row.count==8 && [row[@"attempt"] isEqual:@3] && [row[@"phase"] isEqual:@"retry"] &&
           [row[@"reason"] isEqual:@"network"] && !row[@"session"] && !row[@"owner"] && !row[@"extra"]);
    NSString *target=[directory stringByAppendingPathComponent:@"target"];
    assert(!rename(log.fileSystemRepresentation,target.fileSystemRepresentation));
    assert(!symlink(target.fileSystemRepresentation,log.fileSystemRepresentation));
    appendDiagnostic(directory,[@"blocked" dataUsingEncoding:NSUTF8StringEncoding]);
    assert([NSData dataWithContentsOfFile:target].length==st.st_size);
}

int main(int argc, const char **argv) { @autoreleasepool {
    assert(argc==2);
    testHome=[[NSString stringWithUTF8String:argv[1]] stringByAppendingPathComponent:NSUUID.UUID.UUIDString];
    NSString *directory=[testHome stringByAppendingPathComponent:@".octop-assistant-trial-1225"];
    assert([NSFileManager.defaultManager createDirectoryAtPath:directory withIntermediateDirectories:YES attributes:nil error:nil]);
    QwenConnection *bridge=[QwenConnection new];
    testFailures();
    testSocketIsolation(bridge);
    testDiagnostic(bridge,directory);
    [bridge close];
    assert([NSFileManager.defaultManager removeItemAtPath:testHome error:nil]);
    puts("OK: transport errors, stale callbacks, duplicate open, receive liveness, timeout, redaction, file bounds and symlink refusal");
    return 0;
} }
