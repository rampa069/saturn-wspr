// SPDX-License-Identifier: GPL-3.0-or-later
#include "cw.h"

#include "dsp.h"
#include "pipeline.h"
#include "rbn_feed.h"

#include <fftw3.h>
#include <glib.h>
#include <math.h>
#include <sched.h>
#include <stdio.h>
#include <string.h>
#include <sys/resource.h>
#include <sys/syscall.h>
#include <time.h>
#include <unistd.h>

#define CW_MAX_BANDS 16
#define CW_QUEUE_SECONDS 30    // samples waiting per band: rides out a wsprd decode burst (~25 s) without dropping
#define CW_DECIMATION 2        // the engine decodes 96 kHz (768 channels) of the 192 kHz DDC stream
#define CW_TAPS 63             // pass +-40 kHz, stop from 56 kHz (what folds onto +-40 kHz), 80 dB
#define CW_THREAD_NICE 10      // WSPR and the sample reader come first; CW drops blocks when the CPU is short

static float cw_taps[CW_TAPS];

typedef struct block {
    size_t n;
    float complex iq[];
} block;

typedef struct cw_band {
    cw_bank *bank;
    char name[16];
    double centre_hz, rate_hz;   // of the stream the engine decodes (after the CW stage)
    int decimation;              // 1 = the DDC stream as it comes, 2 = CW stage
    double complex rot, step;    // mixer: CW segment centre to DC
    float complex h[CW_TAPS * 2];
    unsigned hp, phase;
    float complex *out;          // decimated block
    SkimPipeline *pipe;
    GAsyncQueue *queue;
    GThread *thread;
    guint64 pending_gap;   // frames dropped before the next block, told to the engine by the decoder thread
    guint64 queued;        // samples waiting in the queue (atomic)
    guint64 queue_limit;
    GMutex gap_lock;
} cw_band;

struct cw_bank {
    cw_band bands[CW_MAX_BANDS];
    int nbands;
    SkimRbnFeed *feed;
    char *dict_path;
    gint stopping;
    guint64 dropped;
};

static block stop_block;   // sentinel: the decoder thread exits

static void json_string(FILE *f, const char *s)
{
    fputc('"', f);
    for (; *s; s++) {
        if (*s == '"' || *s == '\\')
            fputc('\\', f);
        if ((unsigned char)*s >= 0x20)
            fputc(*s, f);
    }
    fputc('"', f);
}

// The engine's RBN policy passed this record: print it, and broadcast it if the telnet feed is on.
static void spot_sink(const char *call, const char *mode, double freq_hz, double snr_db, double speed, gpointer user)
{
    cw_band *b = user;
    flockfile(stdout);
    fputs("{\"cw\":{\"band\":", stdout);
    json_string(stdout, b->name);
    fputs(",\"call\":", stdout);
    json_string(stdout, call);
    fputs(",\"mode\":", stdout);
    json_string(stdout, mode);
    printf(",\"freq_hz\":%.0f,\"snr\":%.0f,\"wpm\":%.0f,\"time\":%lld}}\n", freq_hz, snr_db, speed,
           (long long)time(NULL));
    fflush(stdout);
    funlockfile(stdout);
    if (b->bank->feed)
        skim_rbn_feed_spot(b->bank->feed, call, mode, freq_hz, snr_db, speed);
}

// Mix the CW segment to DC and decimate by CW_DECIMATION; returns the number of output samples.
static size_t cw_stage(cw_band *b, const float complex *in, size_t n)
{
    size_t m = 0;
    double complex rot = b->rot;
    for (size_t i = 0; i < n; i++) {
        float complex x = in[i] * (float complex)rot;
        rot *= b->step;
        b->h[b->hp] = b->h[b->hp + CW_TAPS] = x;
        b->hp = (b->hp + 1) % CW_TAPS;
        if (++b->phase < (unsigned)b->decimation)
            continue;
        b->phase = 0;
        const float complex *w = &b->h[b->hp];
        float re = 0, im = 0;
        for (int k = 0; k < CW_TAPS; k++) {
            re += cw_taps[k] * crealf(w[k]);
            im += cw_taps[k] * cimagf(w[k]);
        }
        b->out[m++] = re + im * I;
    }
    b->rot = rot / cabs(rot);   // keep the phasor on the unit circle
    return m;
}

static gpointer decoder_thread(gpointer data)
{
    cw_band *b = data;
    // per-thread nice (Linux): the CW decoders yield to the reader and to wsprd
    if (setpriority(PRIO_PROCESS, (id_t)syscall(SYS_gettid), CW_THREAD_NICE) != 0)
        perror("wspr-capture: CW thread priority");
    // and stay off CPU 0, which the sample reader keeps for itself (wspr_capture.c)
    long ncpu = sysconf(_SC_NPROCESSORS_ONLN);
    if (ncpu > 1) {
        cpu_set_t set;
        CPU_ZERO(&set);
        for (long c = 1; c < ncpu && c < CPU_SETSIZE; c++)
            CPU_SET((int)c, &set);
        sched_setaffinity(0, sizeof set, &set);
    }
    for (;;) {
        block *blk = g_async_queue_pop(b->queue);
        if (blk == &stop_block)
            break;
        g_mutex_lock(&b->gap_lock);
        guint64 gap = b->pending_gap;
        b->pending_gap = 0;
        g_mutex_unlock(&b->gap_lock);
        __atomic_fetch_sub(&b->queued, blk->n, __ATOMIC_RELAXED);
        if (gap)
            skim_pipeline_feed_gap(b->pipe, (guint)MIN(gap / (guint64)b->decimation, G_MAXUINT));
        if (b->decimation > 1) {
            size_t m = cw_stage(b, blk->iq, blk->n);
            skim_pipeline_feed(b->pipe, (const float *)b->out, (guint)m, b->rate_hz, b->centre_hz);
        } else {
            skim_pipeline_feed(b->pipe, (const float *)blk->iq, (guint)blk->n, b->rate_hz, b->centre_hz);
        }
        g_free(blk);
    }
    return NULL;
}

cw_bank *cw_bank_new(const cw_options *opt)
{
    // the engines build FFTW plans lazily on their own threads (channelizer, tone splitter, WDSP filters): FFTW's
    // planner is not thread-safe unless told so
    fftwf_make_planner_thread_safe();
    fftw_make_planner_thread_safe();
    cw_bank *bank = g_new0(cw_bank, 1);
    bank->dict_path = opt->dict_path && opt->dict_path[0] ? g_strdup(opt->dict_path) : NULL;
    if (opt->telnet_port) {
        GError *err = NULL;
        bank->feed = skim_rbn_feed_new(opt->spotter && opt->spotter[0] ? opt->spotter : "NOCALL",
                                       (guint16)opt->telnet_port, &err);
        if (!bank->feed) {
            fprintf(stderr, "wspr-capture: telnet feed on port %u: %s\n", opt->telnet_port,
                    err ? err->message : "failed");
            g_clear_error(&err);
            g_free(bank->dict_path);
            g_free(bank);
            return NULL;
        }
        fprintf(stderr, "wspr-capture: CW telnet feed on port %u\n", skim_rbn_feed_port(bank->feed));
    }
    return bank;
}

int cw_bank_add_band(cw_bank *bank, const char *name, double ddc_hz, double cw_centre_hz, double rate_hz)
{
    if (bank->nbands >= CW_MAX_BANDS)
        return -1;
    cw_band *b = &bank->bands[bank->nbands];
    memset(b, 0, sizeof *b);
    b->bank = bank;
    g_strlcpy(b->name, name, sizeof b->name);
    b->decimation = rate_hz >= WSPR_WIDE_RATE ? CW_DECIMATION : 1;
    if (b->decimation == 1)
        cw_centre_hz = ddc_hz;   // the engine takes the DDC stream as it is
    else if (fabs(cw_centre_hz - ddc_hz) + 40000 > rate_hz * 0.45) {
        fprintf(stderr, "wspr-capture: CW %s: segment centre %.0f Hz too far from the DDC (%.0f Hz)\n", name,
                cw_centre_hz, ddc_hz);
        return -1;
    }
    b->centre_hz = cw_centre_hz;
    b->rate_hz = rate_hz / b->decimation;
    b->rot = 1;
    b->step = cexp(-I * 2 * M_PI * (cw_centre_hz - ddc_hz) / rate_hz);
    b->out = g_new(float complex, 4096 / b->decimation + 8);
    if (bank->nbands == 0)
        wspr_design_lowpass(cw_taps, CW_TAPS, 48000.0 / WSPR_WIDE_RATE, 80);
    SkimPipelineConfig cfg = {
        .mode = SKIM_PIPELINE_MODE_CW,
        .cw_engine = SKIM_CW_ENGINE_V2,
        // the dictionary is process-wide in the engine: load it once
        .dict_path = bank->nbands == 0 ? bank->dict_path : NULL,
        // spots come out through the RBN policy's tap; the telnet feed is driven from spot_sink so that every
        // spot is both reported and broadcast
        .rbn_tap = spot_sink,
        .rbn_tap_user = b,
    };
    b->pipe = skim_pipeline_new(&cfg);
    GError *err = NULL;
    if (!b->pipe || !skim_pipeline_start_offline(b->pipe, &err)) {
        fprintf(stderr, "wspr-capture: CW %s: %s\n", name, err ? err->message : "engine start failed");
        g_clear_error(&err);
        if (b->pipe)
            skim_pipeline_free(b->pipe);
        return -1;
    }
    b->queue = g_async_queue_new();
    b->queue_limit = (guint64)(CW_QUEUE_SECONDS * rate_hz);
    g_mutex_init(&b->gap_lock);
    return bank->nbands++;
}

int cw_bank_start(cw_bank *bank)
{
    for (int i = 0; i < bank->nbands; i++) {
        cw_band *b = &bank->bands[i];
        char tname[16];
        g_snprintf(tname, sizeof tname, "cw-%s", b->name);
        b->thread = g_thread_new(tname, decoder_thread, b);
    }
    return 0;
}

void cw_bank_feed(cw_bank *bank, int band, const float complex *iq, size_t n)
{
    if (band < 0 || band >= bank->nbands || n == 0)
        return;
    cw_band *b = &bank->bands[band];
    if (__atomic_load_n(&b->queued, __ATOMIC_RELAXED) + n > b->queue_limit) {
        g_mutex_lock(&b->gap_lock);
        b->pending_gap += n;
        g_mutex_unlock(&b->gap_lock);
        __atomic_fetch_add(&bank->dropped, 1, __ATOMIC_RELAXED);
        return;
    }
    if (n > 4096)
        n = 4096;   // the decimated block buffer's size (reads are 2048 samples)
    block *blk = g_malloc(sizeof *blk + n * sizeof(float complex));
    blk->n = n;
    memcpy(blk->iq, iq, n * sizeof(float complex));
    __atomic_fetch_add(&b->queued, n, __ATOMIC_RELAXED);
    g_async_queue_push(b->queue, blk);
}

unsigned cw_bank_stations(cw_bank *bank, int band)
{
    if (band < 0 || band >= bank->nbands)
        return 0;
    return skim_pipeline_stations(bank->bands[band].pipe);   // a plain counter, read without the engine's thread
}

uint64_t cw_bank_dropped(cw_bank *bank)
{
    return __atomic_load_n(&bank->dropped, __ATOMIC_RELAXED);
}

unsigned cw_bank_telnet_clients(cw_bank *bank)
{
    return bank->feed ? skim_rbn_feed_clients(bank->feed) : 0;
}

void cw_bank_free(cw_bank *bank)
{
    if (!bank)
        return;
    for (int i = 0; i < bank->nbands; i++) {
        cw_band *b = &bank->bands[i];
        if (b->thread) {
            g_async_queue_push_front(b->queue, &stop_block);
            g_thread_join(b->thread);
        }
        block *blk;
        while ((blk = g_async_queue_try_pop(b->queue)) != NULL)
            if (blk != &stop_block)
                g_free(blk);
        g_async_queue_unref(b->queue);
        g_mutex_clear(&b->gap_lock);
        skim_pipeline_free(b->pipe);
        g_free(b->out);
    }
    if (bank->feed)
        skim_rbn_feed_free(bank->feed);
    g_free(bank->dict_path);
    g_free(bank);
}
