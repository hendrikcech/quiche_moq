#define _POSIX_C_SOURCE 200809L
#include <errno.h>
#include <getopt.h>
#include <inttypes.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#include <libavcodec/avcodec.h>
#include <libavformat/avformat.h>
#include <libavutil/buffer.h>
#include <libavutil/crc.h>
#include <libavutil/error.h>
#include <libavutil/intreadwrite.h>
#include <libavutil/mathematics.h>

#define CAPACITY 256
#define DEFAULT_TARGET_US 500000
#define LOW_LATENCY_LIMIT_US 2000000
#define RUN_US 2000000
#define GAP_TOLERANCE_US 2000

enum Profile { FIXED, LOW_LATENCY, LIVE };
static const char *const profiles[] = { "fixed", "low-latency", "live" };
static enum Profile profile;
static int target_us = DEFAULT_TARGET_US;
static int read_probe_marker;
static const char *track_name = "tos--video";

typedef struct {
    int64_t pts, duration, offset, ready;
    uint32_t frame_id, probe_id;
} Unit;

typedef struct {
    const char *path;
    Unit queue[CAPACITY];
    int head, count, eof, failed, played, underrun;
    int64_t active_until;
} Track;

static Track video;
static pthread_mutex_t mutex = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t changed;
static FILE *output;
static int started, rate = 100;
static int64_t clock_mono, clock_pts, wall_offset, live_origin = INT64_MAX;

static int64_t now_us(clockid_t clock)
{
    struct timespec t;
    clock_gettime(clock, &t);
    return (int64_t)t.tv_sec * 1000000 + t.tv_nsec / 1000;
}

static int64_t wall_us(void)
{
    return now_us(CLOCK_MONOTONIC) + wall_offset;
}

static int64_t media_at(int64_t mono)
{
    return clock_pts + (mono - clock_mono) * rate / 100;
}

static int64_t deadline(int64_t pts)
{
    return clock_mono + (pts - clock_pts) * 100 / rate;
}

static int64_t live_lag(int64_t now, int64_t playhead)
{
    return now - live_origin - playhead;
}

static int touches(const Unit *u, int64_t end)
{
    /* Adjacent MoQ samples can use different pacing bands (90–105%). */
    return u->pts <= end + GAP_TOLERANCE_US + u->duration / 6;
}

static int64_t contiguous(Track *t, int64_t playhead)
{
    int64_t end = t->active_until > playhead ? t->active_until : playhead;
    for (int i = 0; i < t->count; i++) {
        Unit *u = &t->queue[(t->head + i) % CAPACITY];
        if (!touches(u, end))
            break;
        if (u->pts + u->duration > end)
            end = u->pts + u->duration;
    }
    return end - playhead;
}

/* Called with the mutex held, including while the reader enqueues. */
static void buffer_event(Track *t, const char *reason, int64_t playhead)
{
    fprintf(output, "{\"event\":\"buffer\",\"track\":\"%s\","
            "\"observed_us\":%" PRId64 ",\"stage\":\"decoded_playout\","
            "\"reason\":\"%s\",\"ready_count\":%d,\"playhead_us\":%" PRId64
            ",\"contiguous_ready_us\":%" PRId64 ",\"startup_target_us\":%d,"
            "\"playback_rate_pct\":%d,\"underrun\":%s", track_name, wall_us(), reason, t->count,
            playhead, contiguous(t, playhead), target_us, rate,
            t->underrun ? "true" : "false");
    if (profile == LOW_LATENCY && started)
        fprintf(output, ",\"estimated_live_lag_us\":%" PRId64,
                live_lag(now_us(CLOCK_MONOTONIC), playhead));
    fputs("}\n", output);
}

static void enqueue(Track *t, Unit unit)
{
    pthread_mutex_lock(&mutex);
    while (t->count == CAPACITY)
        pthread_cond_wait(&changed, &mutex);
    t->queue[(t->head + t->count++) % CAPACITY] = unit;
    /* shortcut: infer a 1x source clock from the fastest decode arrival; use
       producer timestamps if the source is not clocked at 1x or absolute lag matters. */
    int64_t origin = unit.ready - wall_offset - unit.pts;
    if (profile == LOW_LATENCY && origin < live_origin)
        live_origin = origin;
    int64_t head = started ? media_at(now_us(CLOCK_MONOTONIC))
                            : t->queue[t->head].pts;
    buffer_event(t, "decoded", head);
    pthread_cond_broadcast(&changed);
    pthread_mutex_unlock(&mutex);
}

static void probe_marker(const AVFrame *frame, Unit *u)
{
    /* synthetic-input.py: a 16x8 grid of 16px tiles with a one-tile inset. */
    enum { TILE = 16, COLS = 16, ROWS = 8 };
    if (frame->format != AV_PIX_FMT_YUV420P ||
        frame->width < (COLS + 1) * TILE || frame->height < (ROWS + 1) * TILE)
        return;
    uint8_t bytes[ROWS * COLS / 8] = {0};
    for (int row = 0; row < ROWS; row++) {
        for (int col = 0; col < COLS; col++) {
            const uint8_t *center = frame->data[0] +
                ((row + 1) * TILE + 6) * frame->linesize[0] + (col + 1) * TILE + 6;
            int sum = 0;
            for (int y = 0; y < 4; y++)
                for (int x = 0; x < 4; x++)
                    sum += center[y * frame->linesize[0] + x];
            if (sum > 80 * 16 && sum < 176 * 16)
                return;
            bytes[row * (COLS / 8) + col / 8] |= (sum >= 176 * 16) << (7 - col % 8);
        }
    }
    if (memcmp(bytes, "MOQ1", 4) ||
        (av_crc(av_crc_get_table(AV_CRC_32_IEEE_LE), UINT32_MAX, bytes, 12) ^ UINT32_MAX)
            != AV_RB32(bytes + 12))
        return;
    u->frame_id = AV_RB32(bytes + 4);
    u->probe_id = AV_RB32(bytes + 8);
}

static int receive_frames(Track *t, AVCodecContext *codec, AVStream *stream,
                          AVFrame *frame)
{
    int ret;
    while ((ret = avcodec_receive_frame(codec, frame)) >= 0) {
        if (frame->best_effort_timestamp == AV_NOPTS_VALUE || !frame->opaque_ref ||
            frame->opaque_ref->size < sizeof(int64_t)) {
            fprintf(stderr, "decoded frame lacks timestamp or packet offset\n");
            av_frame_unref(frame);
            return -1;
        }
        Unit u = {0};
        u.pts = av_rescale_q(frame->best_effort_timestamp, stream->time_base, AV_TIME_BASE_Q);
        u.duration = av_rescale_q(frame->duration, stream->time_base, AV_TIME_BASE_Q);
        AVRational rate = stream->r_frame_rate.num > 0 ? stream->r_frame_rate
                                                       : stream->avg_frame_rate;
        if (rate.num > 0) {
            int64_t nominal = av_rescale_q(1, av_inv_q(rate), AV_TIME_BASE_Q);
            /* shortcut: constant-rate video only; use explicit sample durations for VFR. */
            if (u.duration <= 0 || u.duration > nominal + GAP_TOLERANCE_US)
                u.duration = nominal;
        }
        if (u.duration <= 0) {
            fprintf(stderr, "cannot determine frame duration\n");
            av_frame_unref(frame);
            return -1;
        }
        memcpy(&u.offset, frame->opaque_ref->data, sizeof(u.offset));
        u.ready = wall_us();
        if (read_probe_marker)
            probe_marker(frame, &u);
        av_frame_unref(frame);
        enqueue(t, u);
    }
    return ret == AVERROR(EAGAIN) || ret == AVERROR_EOF ? 0 : -1;
}

static void *reader(void *arg)
{
    Track *t = arg;
    AVFormatContext *format = NULL;
    AVCodecContext *codec = NULL;
    AVPacket *packet = NULL;
    AVFrame *frame = NULL;
    int ok = 0, index = -1, ret;
    /* MP4's moov contains the codec configuration; stream probing can wait for
       future live fragments and unnecessarily delay startup. */
    if (avformat_open_input(&format, t->path, av_find_input_format("mov"), NULL) < 0)
        goto done;
    for (unsigned i = 0; i < format->nb_streams; i++)
        if (format->streams[i]->codecpar->codec_type == AVMEDIA_TYPE_VIDEO) {
            index = (int)i;
            break;
        }
    if (index < 0)
        goto done;
    AVStream *stream = format->streams[index];
    const AVCodec *decoder = avcodec_find_decoder(stream->codecpar->codec_id);
    if (!decoder || !(codec = avcodec_alloc_context3(decoder)) ||
        avcodec_parameters_to_context(codec, stream->codecpar) < 0)
        goto done;
    codec->flags |= AV_CODEC_FLAG_COPY_OPAQUE;
    if (profile == LIVE)
        codec->thread_count = 1;
    if (avcodec_open2(codec, decoder, NULL) < 0 ||
        !(packet = av_packet_alloc()) || !(frame = av_frame_alloc()))
        goto done;
    while ((ret = av_read_frame(format, packet)) >= 0) {
        if (packet->stream_index == index) {
            packet->opaque_ref = av_buffer_alloc(sizeof(int64_t));
            if (!packet->opaque_ref)
                goto done;
            memcpy(packet->opaque_ref->data, &packet->pos, sizeof(packet->pos));
            if (avcodec_send_packet(codec, packet) < 0 ||
                receive_frames(t, codec, stream, frame) < 0)
                goto done;
        }
        av_packet_unref(packet);
    }
    if (ret != AVERROR_EOF || avcodec_send_packet(codec, NULL) < 0 ||
        receive_frames(t, codec, stream, frame) < 0)
        goto done;
    ok = 1;
done:
    if (!ok)
        fprintf(stderr, "video demux/decode failed\n");
    av_frame_free(&frame);
    av_packet_free(&packet);
    avcodec_free_context(&codec);
    avformat_close_input(&format);
    pthread_mutex_lock(&mutex);
    t->eof = 1;
    t->failed = !ok;
    pthread_cond_broadcast(&changed);
    pthread_mutex_unlock(&mutex);
    return NULL;
}

static void wait_until(int64_t deadline)
{
    struct timespec ts = { deadline / 1000000, (deadline % 1000000) * 1000 };
    pthread_cond_timedwait(&changed, &mutex, &ts);
}

static void consume(Track *t, int64_t now, int64_t due, const char *drop)
{
    Unit u = t->queue[t->head];
    t->head = (t->head + 1) % CAPACITY;
    t->count--;
    fprintf(output, "{\"event\":\"playout\",\"track\":\"%s\","
            "\"observed_us\":%" PRId64 ",\"payload_byte_offset\":%" PRId64
            ",\"decoded_ready_us\":%" PRId64 ",\"playout_due_us\":%" PRId64
            ",\"media_pts_us\":%" PRId64 ",\"duration_us\":%" PRId64
            ",\"outcome\":\"%s\"", track_name, now + wall_offset, u.offset, u.ready,
            due + wall_offset, u.pts, u.duration, drop ? drop : "played");
    if (u.frame_id)
        fprintf(output, ",\"frame_id\":%" PRIu32 ",\"probe_id\":%" PRIu32, u.frame_id, u.probe_id);
    if (!drop) {
        fprintf(output, ",\"played_us\":%" PRId64, now + wall_offset);
        if (u.frame_id)
            fprintf(output, ",\"played_mono_us\":%" PRId64, now);
        t->played++;
        if (u.pts + u.duration > t->active_until)
            t->active_until = u.pts + u.duration;
    }
    fputs("}\n", output);
    buffer_event(t, drop ? drop : "played", media_at(now));
    pthread_cond_broadcast(&changed);
}

static void low_latency_clock(Track *t, int64_t now)
{
    int64_t playhead = media_at(now);
    int64_t lag = live_lag(now, playhead);
    if (lag >= LOW_LATENCY_LIMIT_US && t->count > 1 &&
        t->queue[(t->head + t->count - 1) % CAPACITY].pts > playhead + target_us) {
        /* All queued frames are already decoded: seeking here cannot break references. */
        int skip = t->count - 1;
        const Unit *last = &t->queue[(t->head + skip) % CAPACITY];
        int64_t end = last->pts + last->duration;
        while (skip > 0 && end - t->queue[(t->head + skip) % CAPACITY].pts < target_us) {
            Unit *prev = &t->queue[(t->head + skip - 1) % CAPACITY];
            Unit *next = &t->queue[(t->head + skip) % CAPACITY];
            if (!touches(next, prev->pts + prev->duration))
                break;
            skip--;
        }
        int64_t next_pts = t->queue[(t->head + skip) % CAPACITY].pts;
        if (skip && next_pts > playhead) {
            for (; skip > 0; skip--)
                consume(t, now, deadline(t->queue[t->head].pts), "catchup_drop");
            clock_mono = now;
            clock_pts = playhead = next_pts;
            lag = live_lag(now, playhead);
        }
    }

    int next_rate = 100;
    if (t->count && lag > target_us + t->queue[t->head].duration / 2 &&
        contiguous(t, playhead) >= target_us)
        next_rate = 103;
    if (rate != next_rate) {
        clock_mono = now;
        clock_pts = playhead;
        rate = next_rate;
        buffer_event(t, "rate_change", playhead);
    }
}

static long bounded_integer(const char *arg, long max)
{
    char *end;
    errno = 0;
    long value = strtol(arg, &end, 10);
    return errno || end == arg || *end || value < 1 || value > max ? 0 : value;
}

int main(int argc, char **argv)
{
    static const struct option options[] = {
        { "profile", required_argument, NULL, 'p' },
        { "target-ms", required_argument, NULL, 't' },
        { "probe-marker", no_argument, NULL, 'm' },
        { "track", required_argument, NULL, 'n' },
        { "help", no_argument, NULL, 'h' },
        { 0 }
    };
    const char *usage = "usage: measure-player [--profile fixed|low-latency|live]"
                        " [--target-ms 1..1999] [--probe-marker] [--track NAME]"
                        " VIDEO_FIFO PLAYER_JSONL [DURATION_SECONDS]\n";
    int opt, custom_target = 0;
    while ((opt = getopt_long(argc, argv, "+", options, NULL)) != -1) {
        if (opt == 'h') {
            fputs(usage, stdout);
            return 0;
        }
        if (opt == 'p') {
            if (!strcmp(optarg, "fixed"))
                profile = FIXED;
            else if (!strcmp(optarg, "low-latency"))
                profile = LOW_LATENCY;
            else if (!strcmp(optarg, "live"))
                profile = LIVE;
            else {
                fprintf(stderr, "unknown playback profile: %s\n", optarg);
                return 2;
            }
        } else if (opt == 't') {
            custom_target = (int)bounded_integer(optarg, LOW_LATENCY_LIMIT_US / 1000 - 1);
            if (!custom_target) {
                fprintf(stderr, "--target-ms must be an integer between 1 and 1999\n");
                return 2;
            }
        } else if (opt == 'm') {
            read_probe_marker = 1;
        } else if (opt == 'n') {
            if (!*optarg ||
                optarg[strspn(optarg, "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")]) {
                fprintf(stderr, "--track requires a nonempty name containing only letters, digits, _ or -\n");
                return 2;
            }
            track_name = optarg;
        } else {
            fputs(usage, stderr);
            return 2;
        }
    }
    if (custom_target && profile != LOW_LATENCY) {
        fprintf(stderr, "--target-ms requires --profile low-latency\n");
        return 2;
    }
    if (profile == LIVE)
        target_us = 0;
    else if (custom_target)
        target_us = custom_target * 1000;

    int positional = argc - optind;
    if (positional != 2 && positional != 3) {
        fputs(usage, stderr);
        return 2;
    }
    int64_t run_us = RUN_US;
    if (positional == 3) {
        long seconds = bounded_integer(argv[optind + 2], 3600);
        if (!seconds) {
            fprintf(stderr, "DURATION_SECONDS must be an integer between 1 and 3600\n");
            return 2;
        }
        run_us = (int64_t)seconds * 1000000;
    }
    output = fopen(argv[optind + 1], "w");
    if (!output) {
        perror(argv[optind + 1]);
        return 1;
    }
    setvbuf(output, NULL, _IOLBF, 0);
    wall_offset = now_us(CLOCK_REALTIME) - now_us(CLOCK_MONOTONIC);
    pthread_condattr_t attr;
    pthread_condattr_init(&attr);
    pthread_condattr_setclock(&attr, CLOCK_MONOTONIC);
    pthread_cond_init(&changed, &attr);
    pthread_condattr_destroy(&attr);
    Track *t = &video;
    t->path = argv[optind];
    pthread_t thread;
    if (pthread_create(&thread, NULL, reader, t)) {
        fprintf(stderr, "cannot start reader\n");
        return 1;
    }

    pthread_mutex_lock(&mutex);
    for (;;) {
        int ready = t->count && contiguous(t, t->queue[t->head].pts) >= target_us;
        if (t->failed || (t->eof && !ready)) {
            fprintf(stderr, "insufficient startup media\n");
            return 1;
        }
        if (ready)
            break;
        if (t->count == CAPACITY) {
            fprintf(stderr, "video startup buffer filled without %d ms of contiguous media\n",
                    target_us / 1000);
            return 1;
        }
        pthread_cond_wait(&changed, &mutex);
    }
    clock_pts = t->queue[t->head].pts;
    clock_mono = now_us(CLOCK_MONOTONIC);
    int64_t end = clock_mono + run_us;
    started = 1;
    fprintf(output, "{\"event\":\"measurement\",\"start_us\":%" PRId64
            ",\"end_us\":%" PRId64 ",\"duration_us\":%" PRId64
            ",\"profile\":\"%s\",\"target_us\":%d}\n",
            clock_mono + wall_offset, end + wall_offset, run_us, profiles[profile], target_us);
    buffer_event(t, "startup", clock_pts);

    int64_t now;
    while ((now = now_us(CLOCK_MONOTONIC)) < end) {
        int64_t wake = end;
        if (t->failed) {
            fprintf(stderr, "video reader failed\n");
            return 1;
        }
        if (profile == LOW_LATENCY)
            low_latency_clock(t, now);
        if (t->count) {
            Unit *u = &t->queue[t->head];
            int64_t due = profile == LIVE
                ? (t->played ? deadline(t->active_until) : clock_mono)
                : deadline(u->pts);
            if (due <= now) {
                if (profile == LIVE) {
                    while (t->count > 1)
                        consume(t, now, due, "catchup_drop");
                    clock_pts = t->queue[t->head].pts;
                    clock_mono = now;
                    t->active_until = clock_pts;
                    /* After a gap the earliest feasible presentation is decode-ready. */
                    int64_t ready = t->queue[t->head].ready - wall_offset;
                    consume(t, now, due > ready ? due : ready, NULL);
                } else {
                    consume(t, now, due, now >= deadline(u->pts + u->duration) ? "late_drop" : NULL);
                }
                continue;
            }
            if (due < wake) wake = due;
        }
        int64_t playhead = media_at(now);
        int empty = profile == LIVE
            ? !t->count && t->active_until <= playhead : contiguous(t, playhead) == 0;
        if (t->active_until > playhead) {
            int64_t active_end = deadline(t->active_until);
            if (active_end < wake) wake = active_end;
        }
        if (empty != t->underrun) {
            t->underrun = empty;
            buffer_event(t, empty ? "underrun" : "recovered", playhead);
        }
        if (t->eof && !t->count &&
            deadline(t->active_until) < end - GAP_TOLERANCE_US) {
            fprintf(stderr, "video ended before measurement duration\n");
            return 1;
        }
        wait_until(wake);
    }
    int success = t->played && !ferror(output);
    if (fclose(output))
        success = 0;
    /* The reader may be blocked on a live FIFO; process exit closes it. */
    return success ? 0 : 1;
}
