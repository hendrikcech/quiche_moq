#define _POSIX_C_SOURCE 200809L
#include <errno.h>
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
#include <libavutil/error.h>
#include <libavutil/mathematics.h>

/* Fixed 500 ms startup per track; default to two monotonic seconds. A unit
   arriving at least one duration after its deadline is dropped. */
#define CAPACITY 256
#define TARGET_US 500000
#define RUN_US 2000000
#define GAP_TOLERANCE_US 2000

typedef struct {
    int64_t pts, duration, offset, ready;
} Unit;

typedef struct {
    const char *path, *name;
    enum AVMediaType type;
    Unit queue[CAPACITY];
    int head, count, eof, failed, played, underrun;
    int64_t active_until;
} Track;

static Track tracks[2];
static pthread_mutex_t mutex = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t changed;
static FILE *output;
static int started;
static int64_t start_mono, base_pts, wall_offset;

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

static int64_t contiguous(Track *t, int64_t playhead)
{
    int64_t end = t->active_until > playhead ? t->active_until : playhead;
    for (int i = 0; i < t->count; i++) {
        Unit *u = &t->queue[(t->head + i) % CAPACITY];
        if (u->pts > end + GAP_TOLERANCE_US)
            break;
        if (u->pts + u->duration > end)
            end = u->pts + u->duration;
    }
    return end - playhead;
}

/* Called with the mutex held, including while readers enqueue. */
static void buffer_event(Track *t, const char *reason, int64_t playhead)
{
    fprintf(output, "{\"event\":\"buffer\",\"track\":\"%s\","
            "\"observed_us\":%" PRId64 ",\"stage\":\"decoded_playout\","
            "\"reason\":\"%s\",\"ready_count\":%d,\"playhead_us\":%" PRId64
            ",\"contiguous_ready_us\":%" PRId64 ",\"startup_target_us\":%d,"
            "\"underrun\":%s}\n", t->name, wall_us(), reason, t->count,
            playhead, contiguous(t, playhead), TARGET_US,
            t->underrun ? "true" : "false");
}

static void enqueue(Track *t, Unit unit)
{
    pthread_mutex_lock(&mutex);
    while (t->count == CAPACITY)
        pthread_cond_wait(&changed, &mutex);
    t->queue[(t->head + t->count++) % CAPACITY] = unit;
    int64_t head = started ? base_pts + now_us(CLOCK_MONOTONIC) - start_mono
                           : t->queue[t->head].pts;
    buffer_event(t, "decoded", head);
    pthread_cond_broadcast(&changed);
    pthread_mutex_unlock(&mutex);
}

static int receive_frames(Track *t, AVCodecContext *codec, AVStream *stream,
                          AVFrame *frame)
{
    int ret;
    while ((ret = avcodec_receive_frame(codec, frame)) >= 0) {
        if (frame->best_effort_timestamp == AV_NOPTS_VALUE || !frame->opaque_ref ||
            frame->opaque_ref->size < sizeof(int64_t)) {
            fprintf(stderr, "%s: decoded frame lacks timestamp or packet offset\n", t->name);
            av_frame_unref(frame);
            return -1;
        }
        Unit u;
        u.pts = av_rescale_q(frame->best_effort_timestamp, stream->time_base, AV_TIME_BASE_Q);
        u.duration = av_rescale_q(frame->duration, stream->time_base, AV_TIME_BASE_Q);
        if (frame->nb_samples > 0 && frame->sample_rate > 0)
            u.duration = av_rescale(frame->nb_samples, 1000000, frame->sample_rate);
        if (t->type == AVMEDIA_TYPE_VIDEO) {
            AVRational rate = stream->r_frame_rate.num > 0 ? stream->r_frame_rate
                                                           : stream->avg_frame_rate;
            if (rate.num > 0) {
                int64_t nominal = av_rescale_q(1, av_inv_q(rate), AV_TIME_BASE_Q);
                /* shortcut: constant-rate video only; use explicit sample durations for VFR. */
                if (u.duration <= 0 || u.duration > nominal + GAP_TOLERANCE_US)
                    u.duration = nominal;
            }
        }
        if (u.duration <= 0) {
            fprintf(stderr, "%s: cannot determine frame duration\n", t->name);
            av_frame_unref(frame);
            return -1;
        }
        memcpy(&u.offset, frame->opaque_ref->data, sizeof(u.offset));
        u.ready = wall_us();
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
        if (format->streams[i]->codecpar->codec_type == t->type) {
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
        fprintf(stderr, "%s: demux/decode failed\n", t->name);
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

int main(int argc, char **argv)
{
    if (argc != 4 && argc != 5) {
        fprintf(stderr, "usage: measure-player VIDEO_FIFO AUDIO_FIFO PLAYER_JSONL [DURATION_SECONDS]\n");
        return 2;
    }
    int64_t run_us = RUN_US;
    if (argc == 5) {
        char *end;
        errno = 0;
        long seconds = strtol(argv[4], &end, 10);
        if (errno || end == argv[4] || *end || seconds < 1 || seconds > 3600) {
            fprintf(stderr, "DURATION_SECONDS must be an integer between 1 and 3600\n");
            return 2;
        }
        run_us = (int64_t)seconds * 1000000;
    }
    output = fopen(argv[3], "w");
    if (!output) {
        perror(argv[3]);
        return 1;
    }
    setvbuf(output, NULL, _IOLBF, 0);
    wall_offset = now_us(CLOCK_REALTIME) - now_us(CLOCK_MONOTONIC);
    pthread_condattr_t attr;
    pthread_condattr_init(&attr);
    pthread_condattr_setclock(&attr, CLOCK_MONOTONIC);
    pthread_cond_init(&changed, &attr);
    pthread_condattr_destroy(&attr);
    tracks[0] = (Track){.path = argv[1], .name = "tos--video", .type = AVMEDIA_TYPE_VIDEO};
    tracks[1] = (Track){.path = argv[2], .name = "tos--audio", .type = AVMEDIA_TYPE_AUDIO};
    pthread_t threads[2];
    for (int i = 0; i < 2; i++)
        if (pthread_create(&threads[i], NULL, reader, &tracks[i])) {
            fprintf(stderr, "cannot start reader\n");
            return 1;
        }

    pthread_mutex_lock(&mutex);
    for (;;) {
        int ready = 1;
        for (int i = 0; i < 2; i++) {
            Track *t = &tracks[i];
            if (t->failed || (t->eof && (!t->count ||
                contiguous(t, t->queue[t->head].pts) < TARGET_US))) {
                fprintf(stderr, "%s: insufficient startup media\n", t->name);
                return 1;
            }
            if (!t->count || contiguous(t, t->queue[t->head].pts) < TARGET_US)
                ready = 0;
        }
        if (ready)
            break;
        pthread_cond_wait(&changed, &mutex);
    }
    base_pts = tracks[0].queue[tracks[0].head].pts;
    if (tracks[1].queue[tracks[1].head].pts < base_pts)
        base_pts = tracks[1].queue[tracks[1].head].pts;
    start_mono = now_us(CLOCK_MONOTONIC);
    started = 1;
    fprintf(output, "{\"event\":\"measurement\",\"start_us\":%" PRId64
            ",\"end_us\":%" PRId64 ",\"duration_us\":%" PRId64 "}\n",
            start_mono + wall_offset, start_mono + wall_offset + run_us, run_us);
    for (int i = 0; i < 2; i++)
        buffer_event(&tracks[i], "startup", base_pts);

    while (now_us(CLOCK_MONOTONIC) < start_mono + run_us) {
        int64_t now = now_us(CLOCK_MONOTONIC);
        int64_t playhead = base_pts + now - start_mono;
        int64_t wake = start_mono + run_us;
        for (int i = 0; i < 2; i++) {
            Track *t = &tracks[i];
            if (t->failed) {
                fprintf(stderr, "%s: reader failed\n", t->name);
                return 1;
            }
            while (t->count) {
                Unit u = t->queue[t->head];
                int64_t due = start_mono + u.pts - base_pts;
                now = now_us(CLOCK_MONOTONIC);
                if (due > now) {
                    if (due < wake) wake = due;
                    break;
                }
                t->head = (t->head + 1) % CAPACITY;
                t->count--;
                now = now_us(CLOCK_MONOTONIC);
                playhead = base_pts + now - start_mono;
                int late = now >= due + u.duration;
                fprintf(output, "{\"event\":\"playout\",\"track\":\"%s\","
                        "\"observed_us\":%" PRId64 ",\"payload_byte_offset\":%" PRId64
                        ",\"decoded_ready_us\":%" PRId64 ",\"playout_due_us\":%" PRId64
                        ",\"media_pts_us\":%" PRId64 ",\"duration_us\":%" PRId64
                        ",\"outcome\":\"%s\"", t->name, wall_us(), u.offset, u.ready,
                        due + wall_offset, u.pts, u.duration, late ? "late_drop" : "played");
                if (!late) {
                    fprintf(output, ",\"played_us\":%" PRId64, now + wall_offset);
                    t->played++;
                    if (u.pts + u.duration > t->active_until)
                        t->active_until = u.pts + u.duration;
                }
                fprintf(output, "}\n");
                buffer_event(t, late ? "late_drop" : "played", playhead);
                pthread_cond_broadcast(&changed);
            }
            now = now_us(CLOCK_MONOTONIC);
            playhead = base_pts + now - start_mono;
            int empty = contiguous(t, playhead) == 0;
            if (t->active_until > playhead) {
                int64_t active_end = start_mono + t->active_until - base_pts;
                if (active_end < wake) wake = active_end;
            }
            if (empty != t->underrun) {
                t->underrun = empty;
                buffer_event(t, empty ? "underrun" : "recovered", playhead);
            }
            if (t->eof && !t->count &&
                t->active_until < base_pts + run_us - GAP_TOLERANCE_US) {
                fprintf(stderr, "%s: ended before measurement duration\n", t->name);
                return 1;
            }
        }
        wait_until(wake);
    }
    int success = tracks[0].played && tracks[1].played && !ferror(output);
    if (fclose(output))
        success = 0;
    /* Reader threads may be blocked on live FIFOs; process exit closes them. */
    return success ? 0 : 1;
}
