#import <Foundation/Foundation.h>
#import <CoreAudio/CoreAudio.h>
#import <CoreAudio/AudioHardwareTapping.h>
#import <CoreAudio/CATapDescription.h>
#include <dispatch/dispatch.h>
#include <fcntl.h>
#include <math.h>
#include <poll.h>
#include <signal.h>
#include <stdatomic.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>

// macOS only ships little-endian architectures supporting process taps.
enum { BlockFrames = 1024, QueueLength = 32 };
typedef struct {
    uint32_t sampleRate, frameCount;
    int16_t pcm[BlockFrames * 2];
} Block;
_Static_assert(offsetof(Block, pcm) == 8, "wire header layout");
typedef struct {
    AudioStreamBasicDescription format;
    Block queue[QueueLength];
    atomic_uint produced, consumed;
    atomic_int problem;
} CaptureState;

static CaptureState state;
static dispatch_semaphore_t available;
static volatile sig_atomic_t stopping = 0;
static void stopSignal(int unused) { (void)unused; stopping = 1; }

static AudioObjectPropertyAddress addr(AudioObjectPropertySelector selector) {
    return (AudioObjectPropertyAddress){selector, kAudioObjectPropertyScopeGlobal, kAudioObjectPropertyElementMain};
}

static NSArray<NSNumber *> *matchingProcesses(NSString *sourceID) {
    AudioObjectPropertyAddress list = addr(kAudioHardwarePropertyProcessObjectList);
    UInt32 length = 0;
    if (AudioObjectGetPropertyDataSize(kAudioObjectSystemObject, &list, 0, NULL, &length) || !length) return @[];
    NSMutableData *storage = [NSMutableData dataWithLength:length];
    if (AudioObjectGetPropertyData(kAudioObjectSystemObject, &list, 0, NULL, &length, storage.mutableBytes)) return @[];
    const AudioObjectID *processes = storage.bytes;
    NSMutableArray *matches = [NSMutableArray array];
    for (size_t i = 0; i < length / sizeof(*processes); i++) {
        AudioObjectPropertyAddress bundle = addr(kAudioProcessPropertyBundleID);
        CFStringRef cfID = NULL;
        UInt32 size = sizeof(cfID);
        NSString *identifier = nil;
        if (AudioObjectGetPropertyData(processes[i], &bundle, 0, NULL, &size, &cfID) == noErr && cfID)
            identifier = CFBridgingRelease(cfID);
        // Only the explicitly selected bundle can supply audio.
        if ([identifier isEqualToString:sourceID]) [matches addObject:@(processes[i])];
    }
    return matches;
}

static BOOL supportsFormat(AudioStreamBasicDescription f) {
    if (f.mFormatID != kAudioFormatLinearPCM || f.mChannelsPerFrame != 2 || f.mSampleRate < 8000 ||
        f.mSampleRate > 384000 || !isfinite(f.mSampleRate) || (f.mFormatFlags & kAudioFormatFlagIsBigEndian)) return NO;
    UInt32 bits = f.mBitsPerChannel;
    BOOL isFloat = f.mFormatFlags & kAudioFormatFlagIsFloat;
    BOOL supported = isFloat ? (bits == 32 || bits == 64) :
        ((f.mFormatFlags & kAudioFormatFlagIsSignedInteger) && (bits == 16 || bits == 24 || bits == 32));
    UInt32 channels = (f.mFormatFlags & kAudioFormatFlagIsNonInterleaved) ? 1 : 2;
    return supported && f.mBytesPerFrame == channels * (bits / 8);
}

static int16_t sample16(const uint8_t *p, AudioStreamBasicDescription f) {
    if (f.mFormatFlags & kAudioFormatFlagIsFloat) {
        double value;
        if (f.mBitsPerChannel == 32) { float x; memcpy(&x, p, sizeof(x)); value = x; }
        else memcpy(&value, p, sizeof(value));
        if (!isfinite(value)) return 0;
        if (value >= 32767.0/32768.0) return INT16_MAX;
        if (value <= -1) return INT16_MIN;
        return (int16_t)lrint(value * 32768);
    }
    // Keep the most significant 16 bits of signed little-endian integers.
    int16_t sample;
    memcpy(&sample, p + (f.mBitsPerChannel/8 - 2), sizeof(sample));
    return sample;
}

static OSStatus captureIO(AudioObjectID dev, const AudioTimeStamp *now, const AudioBufferList *input,
        const AudioTimeStamp *inTime, AudioBufferList *out, const AudioTimeStamp *outTime, void *unused) {
    (void)dev; (void)now; (void)inTime; (void)out; (void)outTime; (void)unused;
    if (!input || !input->mNumberBuffers || atomic_load_explicit(&state.problem, memory_order_relaxed)) return noErr;
    const AudioBuffer *left = &input->mBuffers[0], *right = left;
    // Work from the callback's actual buffer layout (interleaved stereo or two mono planes).
    UInt32 stride = left->mNumberChannels;
    UInt32 bytes = state.format.mBitsPerChannel / 8;
    if (stride == 1 && input->mNumberBuffers == 2 && input->mBuffers[1].mNumberChannels == 1)
        right = &input->mBuffers[1];
    else if (stride != 2 || input->mNumberBuffers != 1) { atomic_store(&state.problem, 1); return noErr; }
    if (!left->mData || !right->mData) return noErr;
    UInt32 frames = left->mDataByteSize / (stride * bytes);
    if (right->mDataByteSize < frames * stride * bytes) { atomic_store(&state.problem, 1); return noErr; }
    const uint8_t *l = left->mData;
    const uint8_t *r = (const uint8_t *)right->mData + (stride == 2 ? bytes : 0);
    for (UInt32 offset = 0; offset < frames;) {
        unsigned idx = atomic_load_explicit(&state.produced, memory_order_relaxed);
        if (idx - atomic_load_explicit(&state.consumed, memory_order_acquire) >= QueueLength) {
            atomic_store(&state.problem, 2); return noErr;
        }
        Block *b = &state.queue[idx % QueueLength];
        b->sampleRate = (uint32_t)llround(state.format.mSampleRate);
        b->frameCount = MIN((UInt32)BlockFrames, frames - offset);
        for (UInt32 i = 0; i < b->frameCount; i++) {
            b->pcm[2*i] = sample16(l, state.format);
            b->pcm[2*i+1] = sample16(r, state.format);
            l += bytes * stride;
            r += bytes * stride;
        }
        offset += b->frameCount;
        atomic_store_explicit(&state.produced, idx + 1, memory_order_release);
        dispatch_semaphore_signal(available);
    }
    return noErr;
}

static BOOL writeBlock(const Block *block) {
    const uint8_t *p = (const uint8_t *)block;
    size_t length = offsetof(Block, pcm) + 4 * block->frameCount;
    while (length && !stopping && !atomic_load(&state.problem)) {
        ssize_t n = write(STDOUT_FILENO, p, length);
        if (n > 0) { length -= n; p += n; continue; }
        if (n < 0 && errno == EINTR) continue;
        if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
            struct pollfd fd = {.fd=STDOUT_FILENO, .events=POLLOUT};
            if (poll(&fd, 1, 50) < 0 && errno != EINTR) return NO;
            continue;
        }
        return NO;
    }
    return length == 0;
}

static OSStatus formatChanged(AudioObjectID obj, UInt32 count, const AudioObjectPropertyAddress *addresses, void *unused) {
    (void)obj; (void)count; (void)addresses; (void)unused;
    atomic_store(&state.problem, 3);
    return noErr;
}

static int selfTest(void) {
    struct { UInt32 n; AudioBuffer buffers[2]; } planar = {0};
    float l[] = {-1, 0.5, NAN}, r[] = {1, -0.25, 0};
    state.format = (AudioStreamBasicDescription){.mSampleRate=48000, .mFormatID=kAudioFormatLinearPCM,
        .mFormatFlags=kAudioFormatFlagIsFloat | kAudioFormatFlagIsNonInterleaved, .mBitsPerChannel=32,
        .mChannelsPerFrame=2, .mBytesPerFrame=4};
    planar.n=2; planar.buffers[0]=(AudioBuffer){1, sizeof(l), l}; planar.buffers[1]=(AudioBuffer){1, sizeof(r), r};
    captureIO(0, NULL, (AudioBufferList *)&planar, NULL, NULL, NULL, NULL);
    int16_t expected[] = {INT16_MIN, INT16_MAX, 16384, -8192, 0, 0};
    Block *b = &state.queue[0];
    if (!supportsFormat(state.format) || atomic_load(&state.produced) != 1 ||
        b->sampleRate != 48000 || b->frameCount != 3 || memcmp(expected, b->pcm, sizeof(expected))) return 1;
    state.format.mFormatFlags=kAudioFormatFlagIsSignedInteger; state.format.mBitsPerChannel=16;
    int16_t samples[] = {-1, 125, INT16_MIN, INT16_MAX};
    planar.n=1; planar.buffers[0]=(AudioBuffer){2,sizeof(samples),samples};
    captureIO(0, NULL, (AudioBufferList *)&planar, NULL, NULL, NULL, NULL);
    Block *second = &state.queue[1];
    if (atomic_load(&state.produced) != 2 || second->frameCount != 2 || memcmp(samples, second->pcm, sizeof(samples))) return 1;
    return writeBlock(b) && writeBlock(second) ? 0 : 1;
}

static int capture(NSString *sourceID) {
    NSArray *matches = matchingProcesses(sourceID);
    if (!matches.count) {
        fprintf(stderr,"No audio process matches the selected bundle. Start playback and retry.\n");
        return 1;
    }
    CATapDescription *description = [[CATapDescription alloc] initStereoMixdownOfProcesses:matches];
    description.name = @"Room Audio";
    description.privateTap = YES;
    description.muteBehavior = CATapMutedWhenTapped;
    AudioObjectID tap = kAudioObjectUnknown, aggregate = kAudioObjectUnknown;
    AudioDeviceIOProcID proc = NULL;
    bool started = false, listening = false;
    int result = 1;
    AudioObjectPropertyAddress fmt = addr(kAudioTapPropertyFormat);
    NSDictionary *spec = @{
        @kAudioAggregateDeviceUIDKey: NSUUID.UUID.UUIDString,
        @kAudioAggregateDeviceNameKey: @"Room Audio Capture",
        @kAudioAggregateDeviceIsPrivateKey: @YES,
        @kAudioAggregateDeviceTapAutoStartKey: @YES,
        @kAudioAggregateDeviceTapListKey: @[@{@kAudioSubTapUIDKey: description.UUID.UUIDString}]
    };
    OSStatus status = AudioHardwareCreateProcessTap(description, &tap);
    if (status) { fprintf(stderr,"app tap failed (%d). Allow system audio recording in System Settings → Privacy & Security.\n", (int)status); goto done; }
    UInt32 size = sizeof(state.format);
    status = AudioObjectGetPropertyData(tap, &fmt, 0, NULL, &size, &state.format);
    if (status || !supportsFormat(state.format)) {
        fprintf(stderr,"Unsupported app tap format (status %d, rate %.0f, bits %u, channels %u, flags %u).\n",
            (int)status, state.format.mSampleRate, state.format.mBitsPerChannel, state.format.mChannelsPerFrame, state.format.mFormatFlags);
        goto done;
    }
    status = AudioHardwareCreateAggregateDevice((__bridge CFDictionaryRef)spec, &aggregate);
    if (status) { fprintf(stderr,"Could not create private app capture device (%d).\n", (int)status); goto done; }
    status = AudioDeviceCreateIOProcID(aggregate, captureIO, NULL, &proc);
    if (status) { fprintf(stderr,"Could not attach app capture (%d).\n", (int)status); goto done; }
    status = AudioDeviceStart(aggregate, proc);
    if (status) { fprintf(stderr,"Could not start app audio capture (%d). Check the macOS system audio recording permission.\n", (int)status); goto done; }
    started = true;
    listening = !AudioObjectAddPropertyListener(tap, &fmt, formatChanged, NULL);
    fprintf(stderr,"Capturing selected audio at %.0f Hz.\n", state.format.mSampleRate);
    result = 0;
    while (!stopping && !atomic_load(&state.problem)) {
        if (dispatch_semaphore_wait(available, dispatch_time(DISPATCH_TIME_NOW, 50000000)) != 0) continue;
        unsigned i = atomic_load_explicit(&state.consumed, memory_order_relaxed);
        if (i == atomic_load_explicit(&state.produced, memory_order_acquire)) continue;
        if (!writeBlock(&state.queue[i % QueueLength])) break;
        atomic_store_explicit(&state.consumed, i+1, memory_order_release);
    }
    if (atomic_load(&state.problem)) {
        fprintf(stderr,"app capture stopped: %s. Restart the room.\n", atomic_load(&state.problem)==3
           ? "the output format changed" : atomic_load(&state.problem)==2 ? "the room stopped consuming audio" : "unexpected buffer layout");
        result = 1;
    }
done:
    if (listening) AudioObjectRemovePropertyListener(tap, &fmt, formatChanged, NULL);
    if (started) AudioDeviceStop(aggregate, proc);
    if (proc) AudioDeviceDestroyIOProcID(aggregate, proc);
    if (aggregate) AudioHardwareDestroyAggregateDevice(aggregate);
    if (tap) AudioHardwareDestroyProcessTap(tap);
    return result;
}

int main(int argc, const char **argv) {
    @autoreleasepool {
        available = dispatch_semaphore_create(0);
        if (argc == 2 && strcmp(argv[1], "--self-test") == 0) return selfTest();
        if (argc != 3 || strcmp(argv[1], "--bundle-id") != 0 || !argv[2][0]) { fprintf(stderr,"Usage: AudioCapture --bundle-id ID | --self-test\n"); return 2; }
        signal(SIGINT, stopSignal); signal(SIGTERM, stopSignal); signal(SIGHUP, stopSignal); signal(SIGPIPE, SIG_IGN);
        int flags = fcntl(STDOUT_FILENO, F_GETFL);
        if (flags < 0 || fcntl(STDOUT_FILENO, F_SETFL, flags | O_NONBLOCK) < 0) { perror("stdout"); return 1; }
        return capture([NSString stringWithUTF8String:argv[2]]);
    }
}
