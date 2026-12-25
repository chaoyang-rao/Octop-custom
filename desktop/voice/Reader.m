// This helper is bundled inside both trial apps. No network, saved speech or
// request arguments. Stopping a turn terminates its reader and queued audio.
#import <AVFoundation/AVFoundation.h>
#import <Foundation/Foundation.h>
#import <unistd.h>
#import "c-api.h"

static const SherpaOnnxOfflineTts *loadModel(NSString *folder, BOOL kokoro) {
    SherpaOnnxOfflineTtsConfig c = {0};
    NSString *model = [folder stringByAppendingPathComponent:kokoro ? @"model.int8.onnx" : @"model.onnx"];
    NSString *tokens = [folder stringByAppendingPathComponent:@"tokens.txt"];
    NSString *lexicon = [folder stringByAppendingPathComponent:@"lexicon.txt"];
    NSString *dict = [folder stringByAppendingPathComponent:@"dict"];
    NSMutableArray *rules = [NSMutableArray array];
    NSArray *paths = kokoro ? @[@"date-zh.fst", @"phone-zh.fst", @"number-zh.fst"] :
                              @[@"date.fst", @"phone.fst", @"number.fst", @"new_heteronym.fst"];
    for (NSString *file in paths) [rules addObject:[folder stringByAppendingPathComponent:file]];
    NSString *fsts = [rules componentsJoinedByString:@","];
    if (kokoro) {
        c.model.kokoro.model = model.fileSystemRepresentation;
        c.model.kokoro.voices = [folder stringByAppendingPathComponent:@"voices.bin"].fileSystemRepresentation;
        c.model.kokoro.tokens = tokens.fileSystemRepresentation;
        c.model.kokoro.dict_dir = dict.fileSystemRepresentation;
        c.model.kokoro.lexicon = [NSString stringWithFormat:@"%@/lexicon-us-en.txt,%@/lexicon-zh.txt",folder,folder].UTF8String;
        c.model.kokoro.length_scale = 1.f;
    } else {
        c.model.vits.model = model.fileSystemRepresentation;
        c.model.vits.tokens = tokens.fileSystemRepresentation;
        c.model.vits.lexicon = lexicon.fileSystemRepresentation;
        c.model.vits.dict_dir = dict.fileSystemRepresentation;
        c.model.vits.noise_scale = 0.667f;
        c.model.vits.noise_scale_w = 0.8f;
        c.model.vits.length_scale = 1.f;
    }
    c.model.provider = "cpu";
    c.model.num_threads = 3;
    c.rule_fsts = fsts.UTF8String;
    c.max_num_sentences = 1;
    c.silence_scale = 1.f;
    return SherpaOnnxCreateOfflineTts(&c);
}

static int readText(const SherpaOnnxOfflineTts *tts, NSString *text, int sid) {
    AVAudioEngine *engine = [[AVAudioEngine alloc] init];
    AVAudioPlayerNode *player = [[AVAudioPlayerNode alloc] init];
    AVAudioFormat *format = [[AVAudioFormat alloc] initStandardFormatWithSampleRate:SherpaOnnxOfflineTtsSampleRate(tts) channels:1];
    [engine attachNode:player];
    [engine connect:player to:engine.mainMixerNode format:format];
    NSError *error = nil;
    if (![engine startAndReturnError:&error]) return 2;
    SherpaOnnxGenerationConfig params = {0};
    params.sid = sid;
    params.speed = sid ? 1.0f : 1.02f;
    params.silence_scale = .87f;
    dispatch_group_t pending = dispatch_group_create();
    dispatch_semaphore_t slots = dispatch_semaphore_create(2);
    BOOL started = NO;
    NSCharacterSet *breaks = [NSCharacterSet characterSetWithCharactersInString:@"。！？!?；;\n"];
    NSUInteger start = 0;
    while (start < text.length) @autoreleasepool {
        NSRange span = NSMakeRange(start, MIN(110, text.length-start));
        NSRange pause = [text rangeOfCharacterFromSet:breaks options:0 range:span];
        if (pause.location != NSNotFound) span.length = NSMaxRange(pause) - start;
        span = [text rangeOfComposedCharacterSequencesForRange:span];
        start = NSMaxRange(span);
        NSString *chunk = [[text substringWithRange:span] stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
        if ([chunk rangeOfCharacterFromSet:NSCharacterSet.alphanumericCharacterSet].location == NSNotFound) continue;
        if (dispatch_semaphore_wait(slots, dispatch_time(DISPATCH_TIME_NOW, 60LL*NSEC_PER_SEC))) return 3;
        const SherpaOnnxGeneratedAudio *audio = SherpaOnnxOfflineTtsGenerateWithConfig(tts, chunk.UTF8String, &params, NULL, NULL);
        if (!audio || audio->n <= 0 || audio->sample_rate != format.sampleRate) {
            if (audio) SherpaOnnxDestroyOfflineTtsGeneratedAudio(audio);
            return started ? 3 : 2;
        }
        AVAudioPCMBuffer *buffer = [[AVAudioPCMBuffer alloc] initWithPCMFormat:format frameCapacity:audio->n];
        if (!buffer) { SherpaOnnxDestroyOfflineTtsGeneratedAudio(audio); return 3; }
        buffer.frameLength = audio->n;
        memcpy(buffer.floatChannelData[0],audio->samples,sizeof(float)*audio->n);
        SherpaOnnxDestroyOfflineTtsGeneratedAudio(audio);
        dispatch_group_enter(pending);
        [player scheduleBuffer:buffer completionCallbackType:AVAudioPlayerNodeCompletionDataPlayedBack
           completionHandler:^(AVAudioPlayerNodeCompletionCallbackType type) {
              dispatch_semaphore_signal(slots);
              dispatch_group_leave(pending);
           }];
        if (!started) { [player play]; started=YES; }
    }
    long result = dispatch_group_wait(pending,dispatch_time(DISPATCH_TIME_NOW,120LL*NSEC_PER_SEC));
    [player stop]; [engine stop];
    return result ? 3 : 0;
}

int main(int argc, const char **argv) {
    @autoreleasepool {
        BOOL inspect=argc>=2 && strcmp(argv[1],"--inspect")==0;
        int offset=inspect?2:1;
        int sid=0;
        if(argc!=offset) {
            if(argc!=offset+2 || strcmp(argv[offset],"--voice")!=0) return 2;
            NSString *idString = [NSString stringWithUTF8String:argv[offset+1]];
            if(![@[@"45",@"46",@"47",@"48",@"49",@"50",@"51",@"52"] containsObject:idString])return 2;
            sid=idString.intValue;
        }
        NSString *text = nil;
        if (!inspect) {
            NSData *data = [NSFileHandle.fileHandleWithStandardInput readDataToEndOfFile];
            if (data.length>128000) return 2;
            text=[[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding];
            if (!text.length) return 2;
        }
        pid_t parent=getppid();
        if(parent<=1)return 2;
        dispatch_source_t watcher=dispatch_source_create(DISPATCH_SOURCE_TYPE_PROC,parent,DISPATCH_PROC_EXIT,dispatch_get_global_queue(QOS_CLASS_USER_INITIATED,0));
        if(watcher) {dispatch_source_set_event_handler(watcher,^{_exit(0);});dispatch_resume(watcher);}
        NSString *bin = NSProcessInfo.processInfo.arguments.firstObject.stringByStandardizingPath;
        NSString *contents = bin.stringByDeletingLastPathComponent.stringByDeletingLastPathComponent;
        const SherpaOnnxOfflineTts *tts=loadModel([contents stringByAppendingPathComponent:sid ? @"Resources/Kokoro" : @"Resources/Mandarin"],sid!=0);
        if(!tts) return 2;
        int status=0;
        if(inspect){
           printf("%s sid=%d, sherpa-onnx %s, sample rate %d, speakers %d\n",sid ? "Kokoro" : "MeloTTS",sid,SherpaOnnxGetVersionStr(),SherpaOnnxOfflineTtsSampleRate(tts),SherpaOnnxOfflineTtsNumSpeakers(tts));
           if(SherpaOnnxOfflineTtsNumSpeakers(tts)<=sid||SherpaOnnxOfflineTtsSampleRate(tts)<=0) status=2;
        }else status=readText(tts,text,sid);
        SherpaOnnxDestroyOfflineTts(tts);
        if(watcher)dispatch_source_cancel(watcher);
        return status;
    }
}
