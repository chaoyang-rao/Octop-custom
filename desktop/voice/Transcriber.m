// Local streaming Mandarin/English recognizer, one context per microphone session.
// The caller owns the serial queue. No samples or user terms are persisted here.
#import <Foundation/Foundation.h>
#import "c-api.h"

@interface OctopRecognition : NSObject
@property(nonatomic,assign) const SherpaOnnxOnlineRecognizer *engine;
@property(nonatomic,assign) const SherpaOnnxOnlineStream *stream;
@property(nonatomic,assign) int32_t sourceRate;
@property(nonatomic,assign) BOOL closed;
@property(nonatomic,copy) NSString *last;
@property(nonatomic,copy) NSData *result;
@end
@implementation OctopRecognition
- (void)dealloc {
    if (_stream) SherpaOnnxDestroyOnlineStream(_stream);
    if (_engine) SherpaOnnxDestroyOnlineRecognizer(_engine);
}
@end

// X-ASR uses a SentencePiece word-start marker even on individual Han characters.
// Supply only verified pieces, so an unknown name cannot invalidate other hints.
static NSString *pieces(NSString *words, NSString *tokenFile) {
    NSString *data=[NSString stringWithContentsOfFile:tokenFile encoding:NSUTF8StringEncoding error:NULL];
    NSMutableSet *vocab=[NSMutableSet set];
    for(NSString *row in [data componentsSeparatedByString:@"\n"]) {
        NSString *key = [row componentsSeparatedByString:@" "].firstObject;
        if(key.length) [vocab addObject:key];
    }
    NSMutableOrderedSet *terms=[NSMutableOrderedSet orderedSet];
    for(NSString *raw in [words componentsSeparatedByString:@"\n"]) {
        if(terms.count>=128)break;
        if(raw.length<2 || raw.length>60)continue;
        NSString *phrase=raw.uppercaseString;
        NSMutableArray *sequence=[NSMutableArray array];
        for(NSUInteger i=0;i<phrase.length;){
            unichar c=[phrase characterAtIndex:i];
            if(c==' '||c=='-'){i++;continue;}
            NSUInteger end=i+1;
            BOOL latin=c>='A'&&c<='Z';
            if(latin)while(end<phrase.length && [phrase characterAtIndex:end]>='A'&&[phrase characterAtIndex:end]<='Z')end++;
            if(!latin && !(c>=0x4e00 && c<=0x9fff)){ [sequence removeAllObjects]; break; }
            NSString *word=[phrase substringWithRange:NSMakeRange(i,end-i)];
            NSString *piece=[@"▁" stringByAppendingString:word];
            if([vocab containsObject:piece]){
                [sequence addObject:piece];
            }else if(latin){
                for(NSUInteger n=0;n<word.length;n++){
                    NSString *letter=[word substringWithRange:NSMakeRange(n,1)];
                    NSString *token=[@"▁" stringByAppendingString:letter];
                    if([vocab containsObject:token])[sequence addObject:token];
                    else if([vocab containsObject:letter]) { [sequence addObject:@"▁"];[sequence addObject:letter]; }
                    else {[sequence removeAllObjects];break;}
                }
                if (!sequence.count)break;
            }else{[sequence removeAllObjects];break;}
            i=end;
        }
        if(sequence.count)[terms addObject:[sequence componentsJoinedByString:@" "]];
    }
    return [terms.array componentsJoinedByString:@"\n"];
}

void *OctopASRCreate(const char *directory,const char *hotwords){
 @autoreleasepool {
    NSString *dir=[NSString stringWithUTF8String:directory];
    NSString *encoder=[dir stringByAppendingPathComponent:@"encoder.int8.onnx"];
    NSString *decoder=[dir stringByAppendingPathComponent:@"decoder.onnx"];
    NSString *joiner=[dir stringByAppendingPathComponent:@"joiner.int8.onnx"];
    NSString *tokens=[dir stringByAppendingPathComponent:@"tokens.txt"];
    for(NSString *file in @[encoder,decoder,joiner,tokens])
        if(![NSFileManager.defaultManager isReadableFileAtPath:file])return NULL;
    NSString *hints=pieces([NSString stringWithUTF8String:hotwords],tokens);
    SherpaOnnxOnlineRecognizerConfig c={0};
    c.feat_config.sample_rate=16000;
    c.feat_config.feature_dim=80;
    c.model_config.transducer.encoder=encoder.fileSystemRepresentation;
    c.model_config.transducer.decoder=decoder.fileSystemRepresentation;
    c.model_config.transducer.joiner=joiner.fileSystemRepresentation;
    c.model_config.tokens=tokens.fileSystemRepresentation;
    c.model_config.provider="cpu";
    c.model_config.num_threads=2;
    c.model_config.model_type="zipformer2";
    c.model_config.modeling_unit="cjkchar";
    c.decoding_method="modified_beam_search";
    c.max_active_paths=4;
    c.enable_endpoint=1;
    c.rule1_min_trailing_silence=2.4f;
    c.rule2_min_trailing_silence=.92f;
    c.rule3_min_utterance_length=28.f;
    c.hotwords_score=1.65f;
    c.hotwords_buf=hints.UTF8String;
    c.hotwords_buf_size=(int32_t)[hints lengthOfBytesUsingEncoding:NSUTF8StringEncoding];
    OctopRecognition *s=[OctopRecognition new];
    s.engine=SherpaOnnxCreateOnlineRecognizer(&c);
    if(!s.engine)return NULL;
    s.stream=SherpaOnnxCreateOnlineStream(s.engine);
    if(!s.stream)return NULL;
    return (__bridge_retained void *)s;
 }
}

void OctopASRDestroy(void *context) {
    if(context)CFRelease(context);
}

// The result stays valid until the next call on this session. Empty means no change.
const char *OctopASRFeed(void *context,const int16_t *pcm,int32_t count,int32_t rate){
 @autoreleasepool {
    if(!context || count<0 || count>16384 || rate<8000 || rate>192000)return NULL;
    OctopRecognition *s=(__bridge OctopRecognition *)context;
    if (s.closed) return NULL;
    if(count){
        if (s.sourceRate && s.sourceRate != rate) return NULL;
        s.sourceRate=rate;
        float samples[16384];
        for(int i=0;i<count;i++)samples[i]=(float)pcm[i]/32768.f;
        SherpaOnnxOnlineStreamAcceptWaveform(s.stream,rate,samples,count);
    }else{
        // Flush the encoder's receptive field before closing a push-to-talk turn.
        s.closed=YES;
        if (!s.sourceRate) return "";
        float zeros[4096]={0};
        for (int32_t left=s.sourceRate*4/5; left>0; left-=4096)
            SherpaOnnxOnlineStreamAcceptWaveform(s.stream,s.sourceRate,zeros,MIN(left,4096));
        SherpaOnnxOnlineStreamInputFinished(s.stream);
    }
    while(SherpaOnnxIsOnlineStreamReady(s.engine,s.stream))SherpaOnnxDecodeOnlineStream(s.engine,s.stream);
    BOOL final=!count||SherpaOnnxOnlineStreamIsEndpoint(s.engine,s.stream);
    const SherpaOnnxOnlineRecognizerResult *r=SherpaOnnxGetOnlineStreamResult(s.engine,s.stream);
    if (!r)return NULL;
    NSString *text=r->text?[NSString stringWithUTF8String:r->text]:@"";
    SherpaOnnxDestroyOnlineRecognizerResult(r);
    if(!final && [s.last isEqualToString:text])return "";
    if(final && count)SherpaOnnxOnlineStreamReset(s.engine,s.stream);
    s.last=final?@"":text;
    if(!text.length&&!final)return "";
    NSMutableData *json=[[NSJSONSerialization dataWithJSONObject:@{@"text":text?:@"",@"final":@(final)} options:0 error:NULL] mutableCopy];
    [json appendBytes:"" length:1];
    s.result=json;
    return s.result.bytes;
 }
}

#import <WebKit/WebKit.h>

// The desktop shell owns the webview; only this machine's authenticated dashboard
// frame can submit PCM. No native code here can open a microphone.
@interface OctopStreamHandler : NSObject <WKScriptMessageHandlerWithReply>
@property(nonatomic,strong) NSURL *origin;
@property(nonatomic,strong) dispatch_queue_t worker;
@property(nonatomic,copy) NSString *current;
@property(nonatomic,assign) void *decoder;
@end
@implementation OctopStreamHandler
- (void)dealloc { OctopASRDestroy(_decoder); }
- (void)userContentController:(WKUserContentController *)controller
      didReceiveScriptMessage:(WKScriptMessage *)message replyHandler:(void (^)(id,NSString *))reply {
    WKSecurityOrigin *origin=message.frameInfo.securityOrigin;
    if(!message.frameInfo.isMainFrame || ![origin.host isEqual:self.origin.host] ||
        ![origin.protocol isEqual:self.origin.scheme] || origin.port!=self.origin.port.integerValue ||
        ![message.body isKindOfClass:NSDictionary.class]){reply(nil,@"Invalid origin");return;}
    NSDictionary *body=message.body;
    NSString *session=body[@"session"];
    if(![session isKindOfClass:NSString.class] || ![[NSUUID alloc] initWithUUIDString:session]){reply(nil,@"Invalid session");return;}
    dispatch_async(self.worker,^{
      @autoreleasepool {
        NSString *output=nil;
        if([body[@"op"] isEqual:@"start"] && [body[@"words"] isKindOfClass:NSString.class] && [body[@"words"] length]<=8192){
            OctopASRDestroy(self.decoder);
            NSString *folder=[NSBundle.mainBundle.resourcePath stringByAppendingPathComponent:@"BusinessASR"];
            self.decoder=OctopASRCreate(folder.fileSystemRepresentation,[body[@"words"] UTF8String]);
            self.current=session;
            if(self.decoder)output=@"ready";
        }else if([self.current isEqual:session] && self.decoder){
            BOOL flush=[body[@"op"] isEqual:@"finish"];
            if([body[@"op"] isEqual:@"stop"]){
                output=@"";
            }else if(flush||([body[@"op"] isEqual:@"feed"] && [body[@"pcm"] isKindOfClass:NSString.class] && [body[@"pcm"] length]<=45000)){
                NSData *d=flush?nil:[[NSData alloc] initWithBase64EncodedString:body[@"pcm"] options:0];
                if(flush||(d.length>0&&d.length%2==0&&[body[@"rate"] isKindOfClass:NSNumber.class])){
                    const char *value=OctopASRFeed(self.decoder,d.bytes,(int)d.length/2,flush?16000:[body[@"rate"] intValue]);
                    if(value) output=[NSString stringWithUTF8String:value];
                }
            }
            if(flush||[body[@"op"] isEqual:@"stop"]){
                OctopASRDestroy(self.decoder);self.decoder=NULL;self.current=nil;
            }
        }else if([body[@"op"] isEqual:@"stop"]){output=@"";}
        dispatch_async(dispatch_get_main_queue(),^{reply(output,output?nil:@"Speech session unavailable");});
      }
    });
}
@end

void OctopASRAttach(WKWebView *web, NSURL *origin) {
    extern void OctopQwenAttach(WKWebView *, NSURL *);
    OctopQwenAttach(web, origin);
    WKUserContentController *controller=web.configuration.userContentController;
    OctopStreamHandler *handler=[OctopStreamHandler new];
    handler.origin=origin;
    handler.worker=dispatch_queue_create("octop.speech.decoder",DISPATCH_QUEUE_SERIAL);
    [controller removeScriptMessageHandlerForName:@"octopRecognition" contentWorld:WKContentWorld.pageWorld];
    [controller addScriptMessageHandlerWithReply:handler contentWorld:WKContentWorld.pageWorld name:@"octopRecognition"];
}
