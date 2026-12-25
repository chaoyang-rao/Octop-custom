// Local speaker verification (3D-Speaker CAM++ + Silero VAD via sherpa-onnx).
// Only L2-normalized embedding vectors are persisted (0600); raw audio stays in memory.
#import <AVFoundation/AVFoundation.h>
#import <Foundation/Foundation.h>
#import <WebKit/WebKit.h>
#import <dlfcn.h>
#import <fcntl.h>
#import <math.h>
#import <sys/file.h>
#import <sys/stat.h>
#import <unistd.h>
#import "c-api.h"

static NSString *const kSpeakerModelId = @"campplus-zh-en-16k-advanced";
static NSString *const kSpeakerName = @"owner";
static const int32_t kSpeakerRate = 16000;
static const int32_t kPreRollSamples = 5120;      // 320 ms
static const int32_t kEarlyCheckSamples = 20800;  // 1.3 s of speech for stable embedding
static const int32_t kRecheckSamples = 19200;     // 1.2 s while rejected
static const int32_t kMinShortSamples = 6400;     // 400 ms short utterance
static const int32_t kMaxPendingSamples = 192000; // 12 s cap
static const int32_t kMaxFlushSamples = 24000;    // 1.5 s cap for realtime burst
static const int32_t kEnrollTarget = 3;
static const float kEnrollMinSeconds = 1.2f;
static const float kEnrollMaxSeconds = 12.0f;
static const float kEnrollMinConsistency = 0.25f;
static const float kDefaultThreshold = 0.50f;
static const size_t kMaxProfileBytes = 65536;

typedef NS_ENUM(NSInteger, SpeakerGateState) {
    SpeakerGateIdle = 0,
    SpeakerGateChecking = 1,
    SpeakerGateAccepted = 2,
    SpeakerGateRejected = 3,
};

static NSString *ensureSpeakerStateDir(void) {
    NSString *dir = [NSHomeDirectory() stringByAppendingPathComponent:@".octop-assistant-trial-1225"];
    (void)mkdir(dir.fileSystemRepresentation, 0700);
    return dir;
}

static BOOL isDesktopSpeakerBundle(NSString *bundle) {
    return [bundle isEqual:@"com.chaoyangrao.octopcustom"] ||
           [bundle isEqual:@"com.chaoyangrao.octopcustom.assistanttrial1225"];
}

static BOOL isCompanionSpeakerBundle(NSString *bundle) {
    return [bundle isEqual:@"com.chaoyangrao.octop.companion"] ||
           [bundle isEqual:@"com.chaoyangrao.octop.companion.trial1225"];
}

static NSString *speakerProfilePath(NSNumber *owner) {
    NSString *name = [NSString stringWithFormat:@".octop-assistant-trial-1225/speaker-%@.json", owner];
    return [NSHomeDirectory() stringByAppendingPathComponent:name];
}

static NSString *speakerResourceDir(void) {
    // Allow tests to load resources from the bundle or an adjacent folder.
    NSString *bundled = [NSBundle.mainBundle.resourcePath stringByAppendingPathComponent:@"SpeakerID"];
    if (bundled && [NSFileManager.defaultManager isReadableFileAtPath:[bundled stringByAppendingPathComponent:@"speaker.onnx"]]) {
        return bundled;
    }
    return nil;
}

static BOOL normalizeEmbedding(float *vec, int32_t dim) {
    if (!vec || dim <= 0) return NO;
    double norm = 0.0;
    for (int32_t i = 0; i < dim; i++) {
        if (!isfinite(vec[i])) return NO;
        norm += (double)vec[i] * (double)vec[i];
    }
    if (norm <= 1e-12) return NO;
    float inv = (float)(1.0 / sqrt(norm));
    for (int32_t i = 0; i < dim; i++) vec[i] *= inv;
    return YES;
}

static float cosineSimilarity(const float *a, const float *b, int32_t dim) {
    double dot = 0.0, na = 0.0, nb = 0.0;
    for (int32_t i = 0; i < dim; i++) {
        dot += (double)a[i] * (double)b[i];
        na += (double)a[i] * (double)a[i];
        nb += (double)b[i] * (double)b[i];
    }
    if (na <= 1e-12 || nb <= 1e-12) return -1.0f;
    return (float)(dot / (sqrt(na) * sqrt(nb)));
}

static NSDictionary *readSpeakerProfile(NSNumber *owner) {
    NSString *path = speakerProfilePath(owner);
    int fd = open(path.fileSystemRepresentation, O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) return nil;
    struct stat st;
    if (fstat(fd, &st) || !S_ISREG(st.st_mode) || st.st_nlink != 1 || st.st_uid != getuid() ||
        st.st_size <= 0 || (size_t)st.st_size > kMaxProfileBytes) {
        close(fd);
        return nil;
    }
    NSMutableData *buf = [NSMutableData dataWithLength:(NSUInteger)st.st_size];
    ssize_t got = read(fd, buf.mutableBytes, (size_t)st.st_size);
    close(fd);
    if (got != st.st_size) return nil;
    id obj = [NSJSONSerialization JSONObjectWithData:buf options:0 error:nil];
    if (![obj isKindOfClass:NSDictionary.class]) return nil;
    NSDictionary *dict = obj;
    if (![dict[@"version"] isEqual:@1] || ![dict[@"model"] isEqual:kSpeakerModelId]) return nil;
    NSNumber *dimNum = dict[@"dim"];
    NSArray *embeds = dict[@"embeddings"];
    if (![dimNum isKindOfClass:NSNumber.class] || dimNum.intValue < 32 || dimNum.intValue > 2048 ||
        ![embeds isKindOfClass:NSArray.class] || embeds.count == 0 || embeds.count > 5) return nil;
    int32_t dim = dimNum.intValue;
    for (id row in embeds) {
        if (![row isKindOfClass:NSArray.class] || (int32_t)[row count] != dim) return nil;
        for (id v in row) {
            if (![v isKindOfClass:NSNumber.class] || !isfinite([v doubleValue])) return nil;
        }
    }
    return dict;
}

static BOOL writeSpeakerProfile(NSNumber *owner, NSDictionary *profile) {
    NSData *data = [NSJSONSerialization dataWithJSONObject:profile options:0 error:nil];
    if (!data || data.length == 0 || data.length > kMaxProfileBytes) return NO;
    NSString *path = speakerProfilePath(owner);
    NSString *dirPath = ensureSpeakerStateDir();
    int dir = open(dirPath.fileSystemRepresentation, O_RDONLY | O_NOFOLLOW | O_DIRECTORY | O_CLOEXEC);
    if (dir < 0) return NO;
    NSString *tmpName = [NSString stringWithFormat:@".speaker-%@.%d.%@.tmp",
                         owner, getpid(), NSUUID.UUID.UUIDString];
    int fd = openat(dir, tmpName.fileSystemRepresentation,
                    O_CREAT | O_EXCL | O_WRONLY | O_NOFOLLOW | O_CLOEXEC, 0600);
    if (fd < 0) { close(dir); return NO; }
    BOOL ok = YES;
    size_t written = 0;
    const uint8_t *bytes = data.bytes;
    while (written < data.length) {
        ssize_t n = write(fd, bytes + written, data.length - written);
        if (n <= 0) { ok = NO; break; }
        written += (size_t)n;
    }
    if (ok && (fchmod(fd, 0600) || fsync(fd))) ok = NO;
    close(fd);
    if (ok && renameat(dir, tmpName.fileSystemRepresentation, dir, path.lastPathComponent.fileSystemRepresentation)) {
        ok = NO;
    }
    if (!ok) unlinkat(dir, tmpName.fileSystemRepresentation, 0);
    close(dir);
    return ok;
}

static BOOL deleteSpeakerProfile(NSNumber *owner) {
    NSString *path = speakerProfilePath(owner);
    int rc = unlink(path.fileSystemRepresentation);
    return rc == 0 || errno == ENOENT;
}

// Metadata-only local diagnostic log (0600, bounded, O_NOFOLLOW). Never logs audio, text or IDs.
static void logSpeakerDecision(NSString *action, float score, int32_t samples, float threshold) {
    BOOL pet = isCompanionSpeakerBundle(NSBundle.mainBundle.bundleIdentifier);
    NSDictionary *row = @{
        @"time": @((long long)NSDate.date.timeIntervalSince1970),
        @"client": pet ? @"dora" : @"octop",
        @"action": action ?: @"drop",
        @"score": @(roundf(score * 1000.0f) / 1000.0f),
        @"ms": @((int)((int64_t)samples * 1000 / kSpeakerRate)),
        @"thr": @(roundf(threshold * 1000.0f) / 1000.0f),
    };
    NSMutableData *line = [[NSJSONSerialization dataWithJSONObject:row options:0 error:nil] mutableCopy];
    if (!line) return;
    [line appendBytes:"\n" length:1];
    NSString *dirPath = ensureSpeakerStateDir();
    int dir = open(dirPath.fileSystemRepresentation, O_RDONLY | O_NOFOLLOW | O_DIRECTORY | O_CLOEXEC);
    if (dir < 0) return;
    int fd = openat(dir, "speaker-gate.jsonl", O_CREAT | O_WRONLY | O_APPEND | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK, 0600);
    close(dir);
    if (fd < 0) return;
    struct stat st;
    if (!flock(fd, LOCK_EX | LOCK_NB) && !fstat(fd, &st) && S_ISREG(st.st_mode) &&
        st.st_nlink == 1 && st.st_uid == getuid() && !fchmod(fd, 0600) &&
        (st.st_size + (off_t)line.length <= 65536 || !ftruncate(fd, 0))) {
        (void)write(fd, line.bytes, line.length);
    }
    close(fd);
}

static NSMutableData *resampleTo16kFloat(const float *samples, int32_t count, int32_t rate) {
    if (!samples || count <= 0 || rate < 8000 || rate > 192000) return nil;
    if (rate == kSpeakerRate) {
        return [NSMutableData dataWithBytes:samples length:(size_t)count * sizeof(float)];
    }
    double ratio = (double)rate / (double)kSpeakerRate;
    int32_t outCount = (int32_t)floor((double)count / ratio);
    if (outCount <= 0) return nil;
    NSMutableData *out = [NSMutableData dataWithLength:(size_t)outCount * sizeof(float)];
    float *dst = out.mutableBytes;
    for (int32_t i = 0; i < outCount; i++) {
        double pos = i * ratio;
        int32_t left = (int32_t)floor(pos);
        int32_t right = MIN(left + 1, count - 1);
        float frac = (float)(pos - left);
        dst[i] = samples[left] * (1.0f - frac) + samples[right] * frac;
    }
    return out;
}

static NSString *encodeFloatAsPCM16Base64(const float *samples, int32_t count, int32_t trailingZeros) {
    if (count < 0 || trailingZeros < 0) return @"";
    int32_t total = count + trailingZeros;
    if (total <= 0) return @"";
    NSMutableData *pcm = [NSMutableData dataWithLength:(size_t)total * sizeof(int16_t)];
    int16_t *dst = pcm.mutableBytes;
    for (int32_t i = 0; i < count; i++) {
        float clamped = fmaxf(-1.0f, fminf(1.0f, samples[i]));
        dst[i] = (int16_t)(clamped < 0.0f ? clamped * 32768.0f : clamped * 32767.0f);
    }
    return [pcm base64EncodedStringWithOptions:0];
}

// Reusable native model wrapper owned by the serial worker queue.
@interface OctopSpeakerCore : NSObject {
    const SherpaOnnxSpeakerEmbeddingExtractor *_extractor;
    NSString *_vadModelPath;
    int32_t _dim;
    float _threshold;
}
@property(nonatomic, readonly) int32_t dim;
@property(nonatomic, assign) float threshold;
- (instancetype)initWithDirectory:(NSString *)dir threshold:(float)threshold;
- (NSData *)extractEmbeddingFromSamples:(const float *)samples count:(int32_t)count;
- (const SherpaOnnxVoiceActivityDetector *)createVADWithMinSilence:(float)minSilence
                                                         minSpeech:(float)minSpeech
                                                         maxSpeech:(float)maxSpeech
                                                         threshold:(float)vadThreshold;
- (NSData *)collectSpeechFromSamples:(const float *)samples count:(int32_t)count;
@end

@implementation OctopSpeakerCore
- (instancetype)initWithDirectory:(NSString *)dir threshold:(float)threshold {
    self = [super init];
    if (!self) return nil;
    NSString *model = [dir stringByAppendingPathComponent:@"speaker.onnx"];
    NSString *vad = [dir stringByAppendingPathComponent:@"silero_vad.onnx"];
    NSFileManager *fm = NSFileManager.defaultManager;
    if (![fm isReadableFileAtPath:model] || ![fm isReadableFileAtPath:vad]) return nil;
    SherpaOnnxSpeakerEmbeddingExtractorConfig cfg = {0};
    cfg.model = model.fileSystemRepresentation;
    cfg.num_threads = 2;
    cfg.debug = 0;
    cfg.provider = "cpu";
    _extractor = SherpaOnnxCreateSpeakerEmbeddingExtractor(&cfg);
    if (!_extractor) return nil;
    _dim = SherpaOnnxSpeakerEmbeddingExtractorDim(_extractor);
    if (_dim <= 0) {
        SherpaOnnxDestroySpeakerEmbeddingExtractor(_extractor);
        _extractor = NULL;
        return nil;
    }
    _vadModelPath = [vad copy];
    _threshold = threshold;
    return self;
}
- (void)dealloc {
    if (_extractor) SherpaOnnxDestroySpeakerEmbeddingExtractor(_extractor);
}
- (const SherpaOnnxVoiceActivityDetector *)createVADWithMinSilence:(float)minSilence
                                                         minSpeech:(float)minSpeech
                                                         maxSpeech:(float)maxSpeech
                                                         threshold:(float)vadThreshold {
    SherpaOnnxVadModelConfig cfg = {0};
    cfg.silero_vad.model = _vadModelPath.fileSystemRepresentation;
    cfg.silero_vad.threshold = vadThreshold;
    cfg.silero_vad.min_silence_duration = minSilence;
    cfg.silero_vad.min_speech_duration = minSpeech;
    cfg.silero_vad.max_speech_duration = maxSpeech;
    cfg.silero_vad.window_size = 512;
    cfg.sample_rate = kSpeakerRate;
    cfg.num_threads = 1;
    cfg.provider = "cpu";
    cfg.debug = 0;
    return SherpaOnnxCreateVoiceActivityDetector(&cfg, 30.0f);
}
- (NSData *)extractEmbeddingFromSamples:(const float *)samples count:(int32_t)count {
    if (!_extractor || !samples || count < kMinShortSamples) return nil;
    const SherpaOnnxOnlineStream *stream = SherpaOnnxSpeakerEmbeddingExtractorCreateStream(_extractor);
    if (!stream) return nil;
    SherpaOnnxOnlineStreamAcceptWaveform(stream, kSpeakerRate, samples, count);
    SherpaOnnxOnlineStreamInputFinished(stream);
    NSData *out = nil;
    if (SherpaOnnxSpeakerEmbeddingExtractorIsReady(_extractor, stream)) {
        const float *raw = SherpaOnnxSpeakerEmbeddingExtractorComputeEmbedding(_extractor, stream);
        if (raw) {
            NSMutableData *buf = [NSMutableData dataWithBytes:raw length:(size_t)_dim * sizeof(float)];
            SherpaOnnxSpeakerEmbeddingExtractorDestroyEmbedding(raw);
            if (normalizeEmbedding(buf.mutableBytes, _dim)) out = buf;
        }
    }
    SherpaOnnxDestroyOnlineStream(stream);
    return out;
}
- (NSData *)collectSpeechFromSamples:(const float *)samples count:(int32_t)count {
    const SherpaOnnxVoiceActivityDetector *vad = [self createVADWithMinSilence:0.40f
                                                                     minSpeech:0.20f
                                                                     maxSpeech:15.0f
                                                                     threshold:0.45f];
    if (!vad) return nil;
    NSMutableData *speech = [NSMutableData data];
    for (int32_t offset = 0; offset < count; offset += 512) {
        int32_t n = MIN(512, count - offset);
        SherpaOnnxVoiceActivityDetectorAcceptWaveform(vad, samples + offset, n);
        while (!SherpaOnnxVoiceActivityDetectorEmpty(vad)) {
            const SherpaOnnxSpeechSegment *seg = SherpaOnnxVoiceActivityDetectorFront(vad);
            if (seg && seg->samples && seg->n > 0) {
                [speech appendBytes:seg->samples length:(size_t)seg->n * sizeof(float)];
            }
            SherpaOnnxVoiceActivityDetectorPop(vad);
        }
    }
    SherpaOnnxVoiceActivityDetectorFlush(vad);
    while (!SherpaOnnxVoiceActivityDetectorEmpty(vad)) {
        const SherpaOnnxSpeechSegment *seg = SherpaOnnxVoiceActivityDetectorFront(vad);
        if (seg && seg->samples && seg->n > 0) {
            [speech appendBytes:seg->samples length:(size_t)seg->n * sizeof(float)];
        }
        SherpaOnnxVoiceActivityDetectorPop(vad);
    }
    SherpaOnnxDestroyVoiceActivityDetector(vad);
    return speech;
}
@end

// Live streaming gate for one voice session. Runs only on the owner's serial queue.
@interface OctopSpeakerGate : NSObject {
    OctopSpeakerCore *_core;
    const SherpaOnnxSpeakerEmbeddingManager *_manager;
    const SherpaOnnxVoiceActivityDetector *_vad;
    NSMutableData *_preRoll;
    NSMutableData *_pending;
    SpeakerGateState _state;
    int32_t _samplesSinceCheck;
    int32_t _preRollSnapshotLen;
    NSArray<NSData *> *_enrolledVectors;
}
@property(nonatomic, readonly) float threshold;
- (instancetype)initWithCore:(OctopSpeakerCore *)core
                  embeddings:(NSArray<NSArray<NSNumber *> *> *)embeddings
                   threshold:(float)threshold;
- (NSDictionary *)feedPCM16:(const int16_t *)pcm count:(int32_t)count;
- (float)bestScoreForSamples:(const float *)samples count:(int32_t)count;
- (void)reset;
@end

@implementation OctopSpeakerGate
- (instancetype)initWithCore:(OctopSpeakerCore *)core
                  embeddings:(NSArray<NSArray<NSNumber *> *> *)embeddings
                   threshold:(float)threshold {
    self = [super init];
    if (!self || !core || embeddings.count == 0) return nil;
    _core = core;
    _threshold = threshold;
    _manager = SherpaOnnxCreateSpeakerEmbeddingManager(core.dim);
    if (!_manager) return nil;
    NSMutableArray<NSData *> *vecs = [NSMutableArray arrayWithCapacity:embeddings.count];
    for (NSArray<NSNumber *> *row in embeddings) {
        if ((int32_t)row.count != core.dim) return nil;
        NSMutableData *data = [NSMutableData dataWithLength:(size_t)core.dim * sizeof(float)];
        float *ptr = data.mutableBytes;
        for (int32_t i = 0; i < core.dim; i++) ptr[i] = row[i].floatValue;
        if (!normalizeEmbedding(ptr, core.dim)) return nil;
        [vecs addObject:data];
    }
    _enrolledVectors = [vecs copy];
    NSMutableData *flat = [NSMutableData dataWithCapacity:_enrolledVectors.count * (size_t)core.dim * sizeof(float)];
    for (NSData *vec in _enrolledVectors) {
        [flat appendData:vec];
    }
    if (!SherpaOnnxSpeakerEmbeddingManagerAddListFlattened(
            _manager, kSpeakerName.UTF8String, flat.bytes, (int32_t)_enrolledVectors.count)) {
        return nil;
    }
    _vad = [core createVADWithMinSilence:0.60f minSpeech:0.25f maxSpeech:25.0f threshold:0.45f];
    if (!_vad) return nil;
    _preRoll = [NSMutableData data];
    _pending = [NSMutableData data];
    _state = SpeakerGateIdle;
    return self;
}
- (void)dealloc {
    if (_vad) SherpaOnnxDestroyVoiceActivityDetector(_vad);
    if (_manager) SherpaOnnxDestroySpeakerEmbeddingManager(_manager);
}
- (void)reset {
    if (_vad) SherpaOnnxVoiceActivityDetectorReset(_vad);
    [_preRoll setLength:0];
    [_pending setLength:0];
    _state = SpeakerGateIdle;
    _samplesSinceCheck = 0;
    _preRollSnapshotLen = 0;
}
- (float)bestScoreForSamples:(const float *)samples count:(int32_t)count {
    NSData *emb = [_core extractEmbeddingFromSamples:samples count:count];
    if (!emb) return -1.0f;
    float best = -1.0f;
    for (NSData *ref in _enrolledVectors) {
        float s = cosineSimilarity(emb.bytes, ref.bytes, _core.dim);
        if (s > best) best = s;
    }
    return best;
}
- (BOOL)verifySamples:(const float *)samples count:(int32_t)count score:(float *)outScore {
    NSData *emb = [_core extractEmbeddingFromSamples:samples count:count];
    if (!emb) {
        if (outScore) *outScore = -1.0f;
        return NO;
    }
    float best = -1.0f;
    for (NSData *ref in _enrolledVectors) {
        float s = cosineSimilarity(emb.bytes, ref.bytes, _core.dim);
        if (s > best) best = s;
    }
    if (outScore) *outScore = best;
    return SherpaOnnxSpeakerEmbeddingManagerVerify(_manager, kSpeakerName.UTF8String,
                                                   emb.bytes, _threshold) == 1;
}
- (void)appendPreRoll:(const float *)samples count:(int32_t)count {
    [_preRoll appendBytes:samples length:(size_t)count * sizeof(float)];
    NSUInteger maxBytes = (NSUInteger)kPreRollSamples * sizeof(float);
    if (_preRoll.length > maxBytes) {
        [_preRoll replaceBytesInRange:NSMakeRange(0, _preRoll.length - maxBytes) withBytes:NULL length:0];
    }
}
- (void)appendPending:(const float *)samples count:(int32_t)count {
    [_pending appendBytes:samples length:(size_t)count * sizeof(float)];
    NSUInteger maxBytes = (NSUInteger)kMaxPendingSamples * sizeof(float);
    if (_pending.length > maxBytes) {
        [_pending replaceBytesInRange:NSMakeRange(0, _pending.length - maxBytes) withBytes:NULL length:0];
    }
}
- (NSString *)flushPCMFromPendingWithTrailing:(int32_t)trailing {
    int32_t total = (int32_t)(_pending.length / sizeof(float));
    int32_t start = MAX(0, total - kMaxFlushSamples);
    const float *ptr = (const float *)_pending.bytes + start;
    return encodeFloatAsPCM16Base64(ptr, total - start, trailing);
}
- (NSDictionary *)feedPCM16:(const int16_t *)pcm count:(int32_t)count {
    if (!pcm || count <= 0 || count > 16384) return @{@"action": @"drop"};
    float floats[16384];
    for (int32_t i = 0; i < count; i++) floats[i] = (float)pcm[i] / 32768.0f;
    SherpaOnnxVoiceActivityDetectorAcceptWaveform(_vad, floats, count);

    BOOL detected = SherpaOnnxVoiceActivityDetectorDetected(_vad) == 1;
    // Consume any completed segments first.
    if (!SherpaOnnxVoiceActivityDetectorEmpty(_vad)) {
        NSMutableData *lastSegment = [NSMutableData data];
        while (!SherpaOnnxVoiceActivityDetectorEmpty(_vad)) {
            const SherpaOnnxSpeechSegment *seg = SherpaOnnxVoiceActivityDetectorFront(_vad);
            if (seg && seg->samples && seg->n > 0) {
                [lastSegment setLength:0];
                [lastSegment appendBytes:seg->samples length:(size_t)seg->n * sizeof(float)];
            }
            SherpaOnnxVoiceActivityDetectorPop(_vad);
        }
        SpeakerGateState prev = _state;
        _state = SpeakerGateIdle;
        _samplesSinceCheck = 0;
        if (prev == SpeakerGateAccepted) {
            [_pending setLength:0];
            [_preRoll setLength:0];
            _preRollSnapshotLen = 0;
            return @{@"action": @"end"};
        }
        if (prev == SpeakerGateChecking) {
            int32_t segCount = (int32_t)(lastSegment.length / sizeof(float));
            if (segCount >= kMinShortSamples) {
                [self appendPending:floats count:count];
                float score = -1.0f;
                BOOL ok = [self verifySamples:lastSegment.bytes count:segCount score:&score];
                NSString *b64 = ok ? [self flushPCMFromPendingWithTrailing:0] : nil;
                [_pending setLength:0];
                [_preRoll setLength:0];
                _preRollSnapshotLen = 0;
                if (ok) {
                    logSpeakerDecision(@"flush_short", score, segCount, _threshold);
                    return @{@"action": @"flush", @"pcm": b64, @"end": @YES, @"score": @(score)};
                }
                logSpeakerDecision(@"reject_short", score, segCount, _threshold);
                return @{@"action": @"reject", @"score": @(score)};
            }
            [_pending setLength:0];
            [_preRoll setLength:0];
            _preRollSnapshotLen = 0;
            return @{@"action": @"drop"};
        }
        [_pending setLength:0];
        [_preRoll setLength:0];
        _preRollSnapshotLen = 0;
        return @{@"action": @"drop"};
    }

    if (detected) {
        if (_state == SpeakerGateIdle) {
            [_pending setData:_preRoll];
            _preRollSnapshotLen = (int32_t)(_preRoll.length / sizeof(float));
            [_preRoll setLength:0];
            _state = SpeakerGateChecking;
            _samplesSinceCheck = 0;
        }
        if (_state == SpeakerGateAccepted) {
            return @{@"action": @"pass"};
        }
        [self appendPending:floats count:count];
        _samplesSinceCheck += count;
        if (_state == SpeakerGateChecking) {
            int32_t total = (int32_t)(_pending.length / sizeof(float));
            int32_t speechSamples = total - _preRollSnapshotLen;
            if (speechSamples >= kEarlyCheckSamples) {
                const float *all = _pending.bytes;
                float score = -1.0f;
                // Score the speech portion after pre-roll so silence does not dilute embedding.
                const float *speechPtr = all + MIN(_preRollSnapshotLen, total);
                int32_t scoreLen = MAX(0, total - MIN(_preRollSnapshotLen, total));
                BOOL ok = [self verifySamples:speechPtr count:scoreLen score:&score];
                if (ok) {
                    logSpeakerDecision(@"flush", score, scoreLen, _threshold);
                    NSString *b64 = [self flushPCMFromPendingWithTrailing:0];
                    _state = SpeakerGateAccepted;
                    [_pending setLength:0];
                    _preRollSnapshotLen = 0;
                    _samplesSinceCheck = 0;
                    return @{@"action": @"flush", @"pcm": b64, @"score": @(score)};
                }
                logSpeakerDecision(@"reject", score, scoreLen, _threshold);
                _state = SpeakerGateRejected;
                _samplesSinceCheck = 0;
                return @{@"action": @"reject", @"score": @(score)};
            }
            return @{@"action": @"drop"};
        }
        // Rejected: periodically re-check in case the enrolled user cuts in without a pause.
        if (_samplesSinceCheck >= kRecheckSamples) {
            _samplesSinceCheck = 0;
            int32_t total = (int32_t)(_pending.length / sizeof(float));
            int32_t win = MIN(total, kRecheckSamples);
            const float *tail = (const float *)_pending.bytes + (total - win);
            float score = -1.0f;
            if ([self verifySamples:tail count:win score:&score]) {
                logSpeakerDecision(@"flush_recheck", score, win, _threshold);
                NSString *b64 = encodeFloatAsPCM16Base64(tail, win, 0);
                _state = SpeakerGateAccepted;
                [_pending setLength:0];
                _preRollSnapshotLen = 0;
                return @{@"action": @"flush", @"pcm": b64, @"score": @(score)};
            }
            logSpeakerDecision(@"reject_recheck", score, win, _threshold);
        }
        return @{@"action": @"drop"};
    }

    if (_state == SpeakerGateAccepted) return @{@"action": @"pass"};
    if (_state == SpeakerGateChecking) {
        [self appendPending:floats count:count];
        return @{@"action": @"drop"};
    }
    [self appendPreRoll:floats count:count];
    return @{@"action": @"drop"};
}
@end

// Enrollment capture controller + WKScriptMessageHandlerWithReply.
@interface OctopSpeakerHandler : NSObject <WKScriptMessageHandlerWithReply>
@property(nonatomic, strong) NSURL *origin;
@property(nonatomic, strong) dispatch_queue_t worker;
@property(nonatomic, strong) OctopSpeakerCore *core;
@property(nonatomic, strong) OctopSpeakerGate *gate;
@property(nonatomic, copy) NSString *gateSession;
@property(nonatomic, strong) NSNumber *gateOwner;
// Enrollment state (protected by main thread for AVAudioEngine, worker for inference).
@property(nonatomic, strong) AVAudioEngine *audioEngine;
@property(nonatomic, strong) NSLock *enrollLock;
@property(nonatomic, strong) NSMutableData *enrollBuffer;
@property(nonatomic, assign) double enrollRate;
@property(nonatomic, assign) float enrollLevel;
@property(nonatomic, assign) BOOL enrollRecording;
@property(nonatomic, assign) BOOL enrollFinishing;
@property(nonatomic, assign) int32_t enrollClipCount;
@property(nonatomic, strong) NSNumber *enrollOwner;
@property(nonatomic, copy) NSString *enrollSession;
@property(nonatomic, strong) NSMutableArray<NSData *> *draftEmbeddings;
@end

@implementation OctopSpeakerHandler
- (instancetype)init {
    self = [super init];
    if (self) {
        _worker = dispatch_queue_create("octop.speaker.gate", DISPATCH_QUEUE_SERIAL);
        _enrollLock = [NSLock new];
        _enrollBuffer = [NSMutableData data];
        _draftEmbeddings = [NSMutableArray array];
    }
    return self;
}
- (void)dealloc {
    [self stopEnrollCapture];
}
- (OctopSpeakerCore *)ensureCore {
    if (_core) return _core;
    NSString *dir = speakerResourceDir();
    if (!dir) return nil;
    _core = [[OctopSpeakerCore alloc] initWithDirectory:dir threshold:kDefaultThreshold];
    return _core;
}
- (void)stopEnrollCapture {
    if (_audioEngine) {
        [_audioEngine stop];
        [_audioEngine.inputNode removeTapOnBus:0];
        _audioEngine = nil;
    }
    [_enrollLock lock];
    _enrollRecording = NO;
    _enrollLevel = 0.0f;
    [_enrollLock unlock];
}
- (void)resetEnrollState {
    [self stopEnrollCapture];
    [_enrollLock lock];
    [_enrollBuffer setLength:0];
    _enrollLevel = 0.0f;
    _enrollRate = 0.0;
    _enrollFinishing = NO;
    _enrollClipCount = 0;
    _enrollOwner = nil;
    _enrollSession = nil;
    [_draftEmbeddings removeAllObjects];
    [_enrollLock unlock];
}
- (NSDictionary *)statusPayload:(NSNumber *)owner {
    NSDictionary *profile = readSpeakerProfile(owner);
    BOOL ready = speakerResourceDir() != nil;
    BOOL enrolled = profile != nil;
    BOOL enabled = enrolled && [profile[@"enabled"] boolValue];
    NSArray *embeds = profile[@"embeddings"];
    return @{
        @"available": @(ready),
        @"enrolled": @(enrolled),
        @"enabled": @(enabled),
        @"clips": @(enrolled ? embeds.count : 0),
        @"target": @(kEnrollTarget),
    };
}
- (void)startClipCapture:(NSNumber *)owner session:(NSString *)session reply:(void (^)(id, NSString *))reply {
    if (!speakerResourceDir()) { reply(nil, @"unavailable"); return; }
    [self stopEnrollCapture];
    [AVCaptureDevice requestAccessForMediaType:AVMediaTypeAudio completionHandler:^(BOOL granted) {
        dispatch_async(dispatch_get_main_queue(), ^{
            if (!granted) { reply(nil, @"mic_denied"); return; }
            [self.enrollLock lock];
            BOOL stillCurrent = [self.enrollSession isEqual:session] && [self.enrollOwner isEqual:owner];
            [self.enrollLock unlock];
            if (!stillCurrent) { reply(nil, @"cancelled"); return; }
            AVAudioEngine *engine = [AVAudioEngine new];
            AVAudioInputNode *input = engine.inputNode;
            AVAudioFormat *format = [input outputFormatForBus:0];
            if (format.sampleRate < 16000 || format.channelCount == 0 ||
                format.commonFormat != AVAudioPCMFormatFloat32 || format.isInterleaved) {
                reply(nil, @"mic_format");
                return;
            }
            [self.enrollLock lock];
            [self.enrollBuffer setLength:0];
            self.enrollRate = format.sampleRate;
            self.enrollRecording = YES;
            self.enrollFinishing = NO;
            self.enrollLevel = 0.0f;
            [self.enrollLock unlock];
            NSUInteger maxBytes = (NSUInteger)(format.sampleRate * kEnrollMaxSeconds) * sizeof(float);
            __weak OctopSpeakerHandler *weakSelf = self;
            [input installTapOnBus:0 bufferSize:2048 format:format block:^(AVAudioPCMBuffer *buffer, AVAudioTime *when) {
                (void)when;
                OctopSpeakerHandler *strong = weakSelf;
                if (!strong || buffer.frameLength == 0 || !buffer.floatChannelData) return;
                const float *ch = buffer.floatChannelData[0];
                NSUInteger frames = buffer.frameLength;
                double sum = 0.0;
                for (NSUInteger i = 0; i < frames; i++) sum += (double)ch[i] * (double)ch[i];
                float level = fminf(1.0f, (float)(sqrt(sum / frames) * 9.0));
                [strong.enrollLock lock];
                if (strong.enrollRecording && strong.enrollBuffer.length < maxBytes) {
                    NSUInteger remaining = maxBytes - strong.enrollBuffer.length;
                    NSUInteger toCopy = MIN(frames * sizeof(float), remaining);
                    [strong.enrollBuffer appendBytes:ch length:toCopy];
                    strong.enrollLevel = level;
                }
                [strong.enrollLock unlock];
            }];
            NSError *err = nil;
            if (![engine startAndReturnError:&err]) {
                [input removeTapOnBus:0];
                [self stopEnrollCapture];
                reply(nil, @"mic_failed");
                return;
            }
            self.audioEngine = engine;
            reply(@{@"ok": @YES, @"count": @(self.enrollClipCount), @"target": @(kEnrollTarget)}, nil);
        });
    }];
}
- (void)finishClip:(NSNumber *)owner session:(NSString *)session reply:(void (^)(id, NSString *))reply {
    [self stopEnrollCapture];
    [self.enrollLock lock];
    if (![self.enrollSession isEqual:session] || ![self.enrollOwner isEqual:owner] || self.enrollFinishing) {
        [self.enrollLock unlock];
        reply(nil, @"cancelled");
        return;
    }
    self.enrollFinishing = YES;
    NSData *raw = [self.enrollBuffer copy];
    double rate = self.enrollRate;
    [self.enrollBuffer setLength:0];
    [self.enrollLock unlock];
    dispatch_async(self.worker, ^{
        @autoreleasepool {
            OctopSpeakerCore *core = [self ensureCore];
            if (!core) {
                [self.enrollLock lock]; self.enrollFinishing = NO; [self.enrollLock unlock];
                dispatch_async(dispatch_get_main_queue(), ^{ reply(nil, @"unavailable"); });
                return;
            }
            int32_t rawCount = (int32_t)(raw.length / sizeof(float));
            NSMutableData *resampled = resampleTo16kFloat(raw.bytes, rawCount, (int32_t)llround(rate));
            int32_t count16 = (int32_t)(resampled.length / sizeof(float));
            NSData *speech = count16 > 0 ? [core collectSpeechFromSamples:resampled.bytes count:count16] : nil;
            int32_t speechSamples = (int32_t)(speech.length / sizeof(float));
            float speechSec = (float)speechSamples / (float)kSpeakerRate;
            if (!speech || speechSec < kEnrollMinSeconds) {
                [self.enrollLock lock]; self.enrollFinishing = NO; [self.enrollLock unlock];
                dispatch_async(dispatch_get_main_queue(), ^{
                    reply(@{@"ok": @NO, @"error": @"too_short", @"duration": @(speechSec)}, nil);
                });
                return;
            }
            NSData *emb = [core extractEmbeddingFromSamples:speech.bytes count:speechSamples];
            if (!emb) {
                [self.enrollLock lock]; self.enrollFinishing = NO; [self.enrollLock unlock];
                dispatch_async(dispatch_get_main_queue(), ^{
                    reply(@{@"ok": @NO, @"error": @"extract_failed", @"duration": @(speechSec)}, nil);
                });
                return;
            }
            NSDictionary *result = nil;
            [self.enrollLock lock];
            BOOL stillCurrent = [self.enrollSession isEqual:session] && [self.enrollOwner isEqual:owner];
            self.enrollFinishing = NO;
            if (!stillCurrent) {
                [self.enrollLock unlock];
                dispatch_async(dispatch_get_main_queue(), ^{ reply(nil, @"cancelled"); });
                return;
            }
            // Sanity check consistency against prior clips from the same session.
            if (self.draftEmbeddings.count > 0) {
                float best = -1.0f;
                for (NSData *prev in self.draftEmbeddings) {
                    float s = cosineSimilarity(prev.bytes, emb.bytes, core.dim);
                    if (s > best) best = s;
                }
                if (best < kEnrollMinConsistency) {
                    [self.enrollLock unlock];
                    dispatch_async(dispatch_get_main_queue(), ^{
                        reply(@{@"ok": @NO, @"error": @"inconsistent", @"duration": @(speechSec)}, nil);
                    });
                    return;
                }
            }
            [self.draftEmbeddings addObject:emb];
            self.enrollClipCount = (int32_t)self.draftEmbeddings.count;
            int32_t count = self.enrollClipCount;
            BOOL completed = count >= kEnrollTarget;
            if (completed) {
                NSMutableArray *serialized = [NSMutableArray arrayWithCapacity:self.draftEmbeddings.count];
                for (NSData *vec in self.draftEmbeddings) {
                    NSMutableArray *row = [NSMutableArray arrayWithCapacity:core.dim];
                    const float *ptr = vec.bytes;
                    for (int32_t i = 0; i < core.dim; i++) [row addObject:@(ptr[i])];
                    [serialized addObject:row];
                }
                NSDictionary *profile = @{
                    @"version": @1,
                    @"model": kSpeakerModelId,
                    @"enabled": @YES,
                    @"dim": @(core.dim),
                    @"embeddings": serialized,
                };
                BOOL saved = writeSpeakerProfile(owner, profile);
                [self.draftEmbeddings removeAllObjects];
                self.enrollClipCount = 0;
                self.enrollSession = nil;
                self.enrollOwner = nil;
                result = saved
                    ? @{@"ok": @YES, @"count": @(count), @"target": @(kEnrollTarget),
                        @"completed": @YES, @"duration": @(speechSec)}
                    : @{@"ok": @NO, @"error": @"save_failed"};
            } else {
                result = @{@"ok": @YES, @"count": @(count), @"target": @(kEnrollTarget),
                           @"completed": @NO, @"duration": @(speechSec)};
            }
            [self.enrollLock unlock];
            dispatch_async(dispatch_get_main_queue(), ^{ reply(result, nil); });
        }
    });
}
- (void)userContentController:(WKUserContentController *)controller
      didReceiveScriptMessage:(WKScriptMessage *)message replyHandler:(void (^)(id, NSString *))reply {
    (void)controller;
    WKSecurityOrigin *frame = message.frameInfo.securityOrigin;
    BOOL local = self.origin.isFileURL
        ? (message.frameInfo.request.URL.isFileURL &&
           [message.frameInfo.request.URL.path.stringByStandardizingPath isEqual:self.origin.path.stringByStandardizingPath])
        : ([frame.host isEqual:self.origin.host] &&
           [frame.protocol isEqual:self.origin.scheme] &&
           frame.port == self.origin.port.integerValue);
    if (!message.frameInfo.isMainFrame || !local || ![message.body isKindOfClass:NSDictionary.class]) {
        reply(nil, @"protocol");
        return;
    }
    NSDictionary *body = message.body;
    NSString *op = body[@"op"];
    NSNumber *owner = body[@"owner"];
    if (![op isKindOfClass:NSString.class] || ![owner isKindOfClass:NSNumber.class] ||
        CFGetTypeID((__bridge CFTypeRef)owner) == CFBooleanGetTypeID() || owner.integerValue <= 0) {
        reply(nil, @"protocol");
        return;
    }
    if ([op isEqual:@"status"]) {
        reply([self statusPayload:owner], nil);
        return;
    }
    if ([op isEqual:@"setEnabled"]) {
        id flag = body[@"enabled"];
        if (![flag isKindOfClass:NSNumber.class]) { reply(nil, @"protocol"); return; }
        NSDictionary *profile = readSpeakerProfile(owner);
        if (!profile) { reply(nil, @"not_enrolled"); return; }
        NSMutableDictionary *updated = [profile mutableCopy];
        updated[@"enabled"] = @([flag boolValue]);
        if (!writeSpeakerProfile(owner, updated)) { reply(nil, @"save_failed"); return; }
        reply([self statusPayload:owner], nil);
        return;
    }
    if ([op isEqual:@"delete"]) {
        [self resetEnrollState];
        if (!deleteSpeakerProfile(owner)) { reply(nil, @"delete_failed"); return; }
        dispatch_async(self.worker, ^{
            if ([self.gateOwner isEqual:owner]) {
                self.gate = nil;
                self.gateSession = nil;
                self.gateOwner = nil;
            }
        });
        reply([self statusPayload:owner], nil);
        return;
    }
    NSString *session = body[@"session"];
    if (![session isKindOfClass:NSString.class] || ![[NSUUID alloc] initWithUUIDString:session]) {
        reply(nil, @"protocol");
        return;
    }
    if ([op isEqual:@"enrollStart"]) {
        [self resetEnrollState];
        [self.enrollLock lock];
        self.enrollOwner = owner;
        self.enrollSession = session;
        self.enrollClipCount = 0;
        [self.enrollLock unlock];
        [self startClipCapture:owner session:session reply:reply];
        return;
    }
    if ([op isEqual:@"enrollNext"]) {
        [self.enrollLock lock];
        BOOL same = [self.enrollSession isEqual:session] && [self.enrollOwner isEqual:owner];
        [self.enrollLock unlock];
        if (!same) { reply(nil, @"cancelled"); return; }
        [self startClipCapture:owner session:session reply:reply];
        return;
    }
    if ([op isEqual:@"enrollPoll"]) {
        [self.enrollLock lock];
        BOOL same = [self.enrollSession isEqual:session] && [self.enrollOwner isEqual:owner];
        double sec = self.enrollRate > 0 ? (double)(self.enrollBuffer.length / sizeof(float)) / self.enrollRate : 0.0;
        NSDictionary *snap = @{
            @"active": @(same),
            @"recording": @(same && self.enrollRecording),
            @"level": @(same ? self.enrollLevel : 0.0f),
            @"duration": @(same ? sec : 0.0),
            @"count": @(same ? self.enrollClipCount : 0),
            @"target": @(kEnrollTarget),
        };
        [self.enrollLock unlock];
        reply(snap, nil);
        return;
    }
    if ([op isEqual:@"enrollFinishClip"]) {
        [self finishClip:owner session:session reply:reply];
        return;
    }
    if ([op isEqual:@"enrollCancel"]) {
        [self.enrollLock lock];
        BOOL same = [self.enrollSession isEqual:session];
        [self.enrollLock unlock];
        if (same) [self resetEnrollState];
        reply(@YES, nil);
        return;
    }
    if ([op isEqual:@"gateStart"]) {
        dispatch_async(self.worker, ^{
            @autoreleasepool {
                self.gate = nil;
                self.gateSession = nil;
                self.gateOwner = nil;
                NSDictionary *profile = readSpeakerProfile(owner);
                if (!profile || ![profile[@"enabled"] boolValue]) {
                    dispatch_async(dispatch_get_main_queue(), ^{ reply(@{@"active": @NO}, nil); });
                    return;
                }
                OctopSpeakerCore *core = [self ensureCore];
                OctopSpeakerGate *gate = core
                    ? [[OctopSpeakerGate alloc] initWithCore:core embeddings:profile[@"embeddings"] threshold:kDefaultThreshold]
                    : nil;
                if (!gate) {
                    dispatch_async(dispatch_get_main_queue(), ^{ reply(@{@"active": @NO, @"error": @"unavailable"}, nil); });
                    return;
                }
                self.gate = gate;
                self.gateSession = session;
                self.gateOwner = owner;
                dispatch_async(dispatch_get_main_queue(), ^{ reply(@{@"active": @YES}, nil); });
            }
        });
        return;
    }
    if ([op isEqual:@"gateFeed"]) {
        NSString *pcmB64 = body[@"pcm"];
        if (![pcmB64 isKindOfClass:NSString.class] || pcmB64.length == 0 || pcmB64.length > 65536) {
            reply(nil, @"protocol");
            return;
        }
        NSData *pcm = [[NSData alloc] initWithBase64EncodedString:pcmB64 options:0];
        if (!pcm || pcm.length == 0 || pcm.length % 2 != 0) {
            reply(nil, @"protocol");
            return;
        }
        dispatch_async(self.worker, ^{
            @autoreleasepool {
                if (!self.gate || ![self.gateSession isEqual:session] || ![self.gateOwner isEqual:owner]) {
                    dispatch_async(dispatch_get_main_queue(), ^{ reply(@{@"action": @"pass"}, nil); });
                    return;
                }
                NSDictionary *res = [self.gate feedPCM16:pcm.bytes count:(int32_t)(pcm.length / 2)];
                dispatch_async(dispatch_get_main_queue(), ^{ reply(res, nil); });
            }
        });
        return;
    }
    if ([op isEqual:@"gateStop"]) {
        dispatch_async(self.worker, ^{
            if ([self.gateSession isEqual:session]) {
                self.gate = nil;
                self.gateSession = nil;
                self.gateOwner = nil;
            }
            dispatch_async(dispatch_get_main_queue(), ^{ reply(@YES, nil); });
        });
        return;
    }
    reply(nil, @"protocol");
}
@end

void OctopSpeakerAttach(WKWebView *web, NSURL *origin) {
    NSString *bundle = NSBundle.mainBundle.bundleIdentifier;
    BOOL main = isDesktopSpeakerBundle(bundle) &&
        [origin.host isEqual:@"127.0.0.1"] && [origin.scheme isEqual:@"http"];
    BOOL pet = isCompanionSpeakerBundle(bundle) && origin.isFileURL;
    if (!main && !pet) return;
    WKUserContentController *controller = web.configuration.userContentController;
    OctopSpeakerHandler *handler = [OctopSpeakerHandler new];
    handler.origin = origin;
    [controller removeScriptMessageHandlerForName:@"octopSpeaker" contentWorld:WKContentWorld.pageWorld];
    [controller addScriptMessageHandlerWithReply:handler contentWorld:WKContentWorld.pageWorld name:@"octopSpeaker"];
}
