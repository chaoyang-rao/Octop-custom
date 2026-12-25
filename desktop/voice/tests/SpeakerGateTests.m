// Offline calibration & unit test for SpeakerGate.m using real bundled TTS voices.
// Compile with -fobjc-arc -I<voices> -L<libs> -Wl,-rpath,<libs> -lsherpa-onnx-c-api
// -framework AVFoundation -framework Foundation -framework WebKit.
#import <Foundation/Foundation.h>
#import <assert.h>

static NSString *testHome;
#define NSHomeDirectory() testHome
#import "../SpeakerGate.m"

static NSData *synthesize(const SherpaOnnxOfflineTts *tts, int sid, const char *text) {
    SherpaOnnxGenerationConfig cfg = {0};
    cfg.sid = sid;
    cfg.speed = 1.0f;
    cfg.silence_scale = 0.8f;
    const SherpaOnnxGeneratedAudio *a = SherpaOnnxOfflineTtsGenerateWithConfig(tts, text, &cfg, NULL, NULL);
    assert(a && a->n > 0 && a->sample_rate > 0);
    NSMutableData *out = resampleTo16kFloat(a->samples, a->n, a->sample_rate);
    SherpaOnnxDestroyOfflineTtsGeneratedAudio(a);
    assert(out && out.length > 0);
    return out;
}

static const SherpaOnnxOfflineTts *loadKokoro(NSString *folder) {
    SherpaOnnxOfflineTtsConfig c = {0};
    c.model.kokoro.model = [folder stringByAppendingPathComponent:@"model.int8.onnx"].fileSystemRepresentation;
    c.model.kokoro.voices = [folder stringByAppendingPathComponent:@"voices.bin"].fileSystemRepresentation;
    c.model.kokoro.tokens = [folder stringByAppendingPathComponent:@"tokens.txt"].fileSystemRepresentation;
    c.model.kokoro.dict_dir = [folder stringByAppendingPathComponent:@"dict"].fileSystemRepresentation;
    c.model.kokoro.lexicon = [NSString stringWithFormat:@"%@/lexicon-us-en.txt,%@/lexicon-zh.txt", folder, folder].UTF8String;
    c.model.kokoro.length_scale = 1.0f;
    c.model.provider = "cpu";
    c.model.num_threads = 2;
    c.rule_fsts = [NSString stringWithFormat:@"%@/date-zh.fst,%@/phone-zh.fst,%@/number-zh.fst", folder, folder, folder].UTF8String;
    c.max_num_sentences = 1;
    c.silence_scale = 1.0f;
    return SherpaOnnxCreateOfflineTts(&c);
}

static NSMutableData *floatToInt16Data(NSData *floats) {
    int32_t n = (int32_t)(floats.length / sizeof(float));
    const float *src = floats.bytes;
    NSMutableData *out = [NSMutableData dataWithLength:(size_t)n * sizeof(int16_t)];
    int16_t *dst = out.mutableBytes;
    for (int32_t i = 0; i < n; i++) {
        float c = fmaxf(-1.0f, fminf(1.0f, src[i]));
        dst[i] = (int16_t)(c < 0.0f ? c * 32768.0f : c * 32767.0f);
    }
    return out;
}

static NSArray<NSDictionary *> *streamThroughGate(OctopSpeakerGate *gate, NSData *pcm16) {
    NSMutableArray *events = [NSMutableArray array];
    int32_t total = (int32_t)(pcm16.length / sizeof(int16_t));
    const int16_t *ptr = pcm16.bytes;
    for (int32_t off = 0; off < total; off += 1365) {
        int32_t n = MIN(1365, total - off);
        NSDictionary *ev = [gate feedPCM16:ptr + off count:n];
        NSString *act = ev[@"action"];
        if (![act isEqual:@"drop"]) [events addObject:ev];
    }
    // Feed 1.2s trailing silence to close VAD segment cleanly.
    int16_t zeros[1365] = {0};
    for (int i = 0; i < 15; i++) {
        NSDictionary *ev = [gate feedPCM16:zeros count:1365];
        NSString *act = ev[@"action"];
        if (![act isEqual:@"drop"]) [events addObject:ev];
    }
    return events;
}

int main(int argc, const char **argv) { @autoreleasepool {
    assert(argc == 4);
    testHome = [[NSString stringWithUTF8String:argv[1]] stringByAppendingPathComponent:NSUUID.UUID.UUIDString];
    NSString *dataDir = [testHome stringByAppendingPathComponent:@".octop-assistant-trial-1225"];
    assert([NSFileManager.defaultManager createDirectoryAtPath:dataDir withIntermediateDirectories:YES attributes:nil error:nil]);
    NSString *speakerDir = [NSString stringWithUTF8String:argv[2]];
    NSString *kokoroDir = [NSString stringWithUTF8String:argv[3]];

    OctopSpeakerCore *core = [[OctopSpeakerCore alloc] initWithDirectory:speakerDir threshold:kDefaultThreshold];
    assert(core && core.dim > 0);
    printf("Model dim=%d threshold=%.2f\n", core.dim, kDefaultThreshold);

    const SherpaOnnxOfflineTts *tts = loadKokoro(kokoroDir);
    assert(tts);

    const char *enrollTexts[3] = {
        "你好小通，帮我看看今天的订单情况。",
        "我想核对一下东莞仓的质检通过率。",
        "如果发现异常数据，先跟我说结论。",
    };
    const char *probeTexts[3] = {
        "昨天负利润订单一共多少单？",
        "帮我查一下配件库存周转天数。",
        "停一下。",
    };

    // Enroll speaker 45 (3 sentences).
    NSMutableArray *enrollRows = [NSMutableArray array];
    NSMutableArray<NSData *> *enrollVecs = [NSMutableArray array];
    for (int i = 0; i < 3; i++) {
        NSData *wav = synthesize(tts, 45, enrollTexts[i]);
        NSData *speech = [core collectSpeechFromSamples:wav.bytes count:(int32_t)(wav.length / sizeof(float))];
        assert(speech && speech.length >= (NSUInteger)(kEnrollMinSeconds * kSpeakerRate * sizeof(float)));
        NSData *emb = [core extractEmbeddingFromSamples:speech.bytes count:(int32_t)(speech.length / sizeof(float))];
        assert(emb);
        [enrollVecs addObject:emb];
        NSMutableArray *row = [NSMutableArray arrayWithCapacity:core.dim];
        const float *p = emb.bytes;
        for (int j = 0; j < core.dim; j++) [row addObject:@(p[j])];
        [enrollRows addObject:row];
    }

    // Check enrollment consistency.
    printf("Enroll intra-speaker cosines: %.3f, %.3f, %.3f\n",
           cosineSimilarity(enrollVecs[0].bytes, enrollVecs[1].bytes, core.dim),
           cosineSimilarity(enrollVecs[0].bytes, enrollVecs[2].bytes, core.dim),
           cosineSimilarity(enrollVecs[1].bytes, enrollVecs[2].bytes, core.dim));

    // Persistence + security checks (0600, symlink refusal, delete).
    NSDictionary *profile = @{@"version": @1, @"model": kSpeakerModelId, @"enabled": @YES, @"dim": @(core.dim), @"embeddings": enrollRows};
    assert(writeSpeakerProfile(@7, profile));
    struct stat st;
    assert(!stat(speakerProfilePath(@7).fileSystemRepresentation, &st) && (st.st_mode & 0777) == 0600);
    NSDictionary *loaded = readSpeakerProfile(@7);
    assert(loaded && [loaded[@"enabled"] boolValue] && [loaded[@"embeddings"] count] == 3);

    OctopSpeakerGate *gate = [[OctopSpeakerGate alloc] initWithCore:core embeddings:loaded[@"embeddings"] threshold:kDefaultThreshold];
    assert(gate);

    // Calibrate same-speaker (sid 45) vs all other Kokoro voices (46..52).
    float minSame = 1.0f, maxOther = -1.0f;
    for (int t = 0; t < 2; t++) {
        NSData *wav = synthesize(tts, 45, probeTexts[t]);
        NSData *speech = [core collectSpeechFromSamples:wav.bytes count:(int32_t)(wav.length / sizeof(float))];
        float s = [gate bestScoreForSamples:speech.bytes count:(int32_t)(speech.length / sizeof(float))];
        printf("SAME sid=45 text=%d score=%.3f\n", t, s);
        if (s < minSame) minSame = s;
    }
    for (int sid = 46; sid <= 52; sid++) {
        NSData *wav = synthesize(tts, sid, probeTexts[0]);
        NSData *speech = [core collectSpeechFromSamples:wav.bytes count:(int32_t)(wav.length / sizeof(float))];
        float s = [gate bestScoreForSamples:speech.bytes count:(int32_t)(speech.length / sizeof(float))];
        printf("OTHER sid=%d score=%.3f\n", sid, s);
        if (s > maxOther) maxOther = s;
    }
    printf("CALIBRATION: minSame=%.3f maxOther=%.3f margin=%.3f\n", minSame, maxOther, minSame - maxOther);

    // Streaming gate tests: silence -> drop; same -> flush/pass/end; other -> reject; short same -> flush(end:YES).
    NSMutableData *silence = [NSMutableData dataWithLength:16000 * sizeof(int16_t)];
    assert(streamThroughGate(gate, silence).count == 0);

    NSData *sameLong = floatToInt16Data(synthesize(tts, 45, probeTexts[0]));
    NSArray *sameEvents = streamThroughGate(gate, sameLong);
    BOOL sawFlush = NO, sawEnd = NO;
    for (NSDictionary *ev in sameEvents) {
        if ([ev[@"action"] isEqual:@"flush"]) sawFlush = YES;
        if ([ev[@"action"] isEqual:@"end"] || [ev[@"end"] boolValue]) sawEnd = YES;
    }
    printf("GATE same long: events=%lu flush=%d end=%d\n", (unsigned long)sameEvents.count, sawFlush, sawEnd);
    assert(sawFlush && sawEnd);

    NSData *sameShort = floatToInt16Data(synthesize(tts, 45, probeTexts[2]));
    NSArray *shortEvents = streamThroughGate(gate, sameShort);
    printf("GATE same short ('停一下'): events=%lu first=%s\n",
           (unsigned long)shortEvents.count,
           shortEvents.count ? [shortEvents.firstObject description].UTF8String : "none");

    for (int sid = 46; sid <= 52; sid++) {
        [gate reset];
        NSData *other = floatToInt16Data(synthesize(tts, sid, probeTexts[1]));
        NSArray *ev = streamThroughGate(gate, other);
        BOOL leaked = NO, rejected = NO;
        for (NSDictionary *row in ev) {
            if ([row[@"action"] isEqual:@"flush"] || [row[@"action"] isEqual:@"pass"]) leaked = YES;
            if ([row[@"action"] isEqual:@"reject"]) rejected = YES;
        }
        printf("GATE other sid=%d: rejected=%d leaked=%d\n", sid, rejected, leaked);
        assert(!leaked && rejected);
    }

    // Symlink refusal check.
    NSString *victim = [dataDir stringByAppendingPathComponent:@"victim.json"];
    assert([@"keep" writeToFile:victim atomically:YES encoding:NSUTF8StringEncoding error:nil]);
    assert(deleteSpeakerProfile(@7));
    assert(!readSpeakerProfile(@7));
    assert(!symlink(victim.fileSystemRepresentation, speakerProfilePath(@7).fileSystemRepresentation));
    assert(!readSpeakerProfile(@7));
    assert(!unlink(speakerProfilePath(@7).fileSystemRepresentation));
    assert([[NSString stringWithContentsOfFile:victim encoding:NSUTF8StringEncoding error:nil] isEqual:@"keep"]);

    SherpaOnnxDestroyOfflineTts(tts);
    assert([NSFileManager.defaultManager removeItemAtPath:testHome error:nil]);
    puts("OK: SpeakerGate native tests passed!");
    return 0;
} }
