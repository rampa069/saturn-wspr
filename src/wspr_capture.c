// SPDX-License-Identifier: GPL-3.0-or-later
//
// wspr-capture: receive up to ten WSPR bands at once on a Saturn-class board (libsaturn, one DDC per band) and write
// one wsprd input file per band and 2-minute cycle: <out>/<band>/YYMMDD_HHMM.c2 (375 Hz complex baseband, 120 s,
// the format of WSJT-X wsprsim/wsprd). Files appear atomically when their cycle is complete; incomplete cycles (at
// start-up, after a gap) are not written.
//
// Sample times come from the system clock (keep it NTP-synchronised): the offset between the wall clock and the
// sample counter is the minimum seen over the last seconds of reads, which removes scheduling delays.
//
// One JSON line per cycle on stdout: {"cycle":"YYMMDD_HHMM","bands":{"20m":{"rms_dbfs":-97.1},...},"overflows":0,...}
//
// Wide mode (-r 192000): each DDC runs at 192 kHz on a centre frequency given per band, chosen so the stream covers
// the band's CW segment and its WSPR sub-band; WSPR goes through a front stage down to 48 kHz, and with -c the whole
// stream also feeds a CW skimmer per band (cw.h), whose spots are JSON lines {"cw":{...}} on the same stdout. A band
// may also carry an NCDXF beacon frequency (ncdxf.h, JSON lines {"bcn":{...}} every 10 s), and in wide mode a band
// with dial 0 has no WSPR: a receiver for CW and beacons only.
//
// usage: wspr-capture [-d device] [-i adc1|adc2] [-o out_dir] [-r 48000|192000] [-c] [-D master.scp] [-T port]
//                     [-s spotter] <band>:<dial Hz>[:<DDC centre Hz>[:<CW segment centre Hz>[:<NCDXF Hz>]]] ...
#include "dsp.h"
#include "ncdxf.h"
#ifdef SATURN_WSPR_CW
#include "cw.h"
#endif

#include <saturn/saturn.h>
#include <saturn/saturn_rx.h>

#include <errno.h>
#include <getopt.h>
#include <math.h>
#include <pthread.h>
#include <sched.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#define CYCLE_SECONDS 120
#define CYCLE_SAMPLES (CYCLE_SECONDS * WSPR_OUTPUT_RATE)   // 45000
#define READ_SAMPLES 2048        // per read at 48 kHz (43 ms)
#define READ_SAMPLES_WIDE 512    // per read at 192 kHz (2.7 ms): 10 x 192 kHz fill the board's RX FIFO in ~8 ms
#define OFFSET_WINDOW 2048                                  // reads (5 s or more) for the wall-clock offset minimum
#define RESYNC_SECONDS 0.4    // a cycle follows the last without a gap unless the clock drifted this far from it

typedef struct band {
    char name[16];
    double dial_hz;
    double centre_hz;       // DDC frequency in wide mode
    double cw_centre_hz;    // centre of the CW segment decoded (wide mode, -c); 0 = no CW on this band
    int cw;                 // index in the CW bank, -1 = none
    int wspr;               // dial_hz != 0: WSPR decoded on this band
    double ncdxf_hz;        // NCDXF beacon frequency monitored (wide mode), 0 = none
    ncdxf_mon mon;
    wspr_front front;
    wspr_chain chain;
    float complex *cycle;   // CYCLE_SAMPLES
    double power;           // sum |x|^2 over the cycle
} band;

static volatile sig_atomic_t stop_requested;

static double wall_now(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_REALTIME, &ts);
    return ts.tv_sec + ts.tv_nsec * 1e-9;
}

// Reader thread -> DSP thread: the reader does nothing but saturn_rx_read into ring slots, so that no processing
// ever delays a read (at 10 x 192 kHz the board's RX FIFO covers only ~8 ms).
typedef struct slot {
    int n;                                    // samples per band, or a negative error
    uint32_t flags;
    double now;                               // wall clock right after the read
    float complex *buf[SATURN_NUM_DDC];
} slot;

typedef struct ring {
    pthread_mutex_t lock;
    pthread_cond_t cond;
    slot *slots;
    unsigned nslots, head, count;             // head = oldest filled slot
    unsigned long long full_drops;            // reads thrown away because the DSP thread fell behind
    saturn_rx *rx;
    int nbands, read_samples, pin_cpu0;
} ring;

static void pin_to_cpu0(void)
{
    if (sysconf(_SC_NPROCESSORS_ONLN) < 2)
        return;
    cpu_set_t set;
    CPU_ZERO(&set);
    CPU_SET(0, &set);
    if (sched_setaffinity(0, sizeof set, &set) != 0)
        perror("wspr-capture: reader affinity");
}

static void *reader_thread(void *arg)
{
    ring *r = arg;
    if (r->pin_cpu0)
        pin_to_cpu0();
    slot spare = {0};
    for (int b = 0; b < r->nbands; b++)
        spare.buf[b] = malloc((size_t)r->read_samples * sizeof(float complex));
    while (!stop_requested) {
        pthread_mutex_lock(&r->lock);
        slot *s = r->count < r->nslots ? &r->slots[(r->head + r->count) % r->nslots] : &spare;
        pthread_mutex_unlock(&r->lock);
        uint32_t flags = 0;
        int n = saturn_rx_read(r->rx, (void **)s->buf, r->read_samples, SATURN_FORMAT_CF32, 1000000, &flags);
        if (n == -ETIMEDOUT || n == -EINTR)
            continue;
        s->n = n;
        s->flags = flags;
        s->now = wall_now();
        pthread_mutex_lock(&r->lock);
        if (s == &spare)
            r->full_drops++;
        else
            r->count++;
        pthread_cond_signal(&r->cond);
        pthread_mutex_unlock(&r->lock);
        if (n < 0)
            break;
    }
    for (int b = 0; b < r->nbands; b++)
        free(spare.buf[b]);
    pthread_mutex_lock(&r->lock);
    pthread_cond_signal(&r->cond);
    pthread_mutex_unlock(&r->lock);
    return NULL;
}
static void on_signal(int sig) { (void)sig; stop_requested = 1; }


static int write_c2(const char *dir, const band *b, time_t start)
{
    struct tm tm;
    gmtime_r(&start, &tm);
    char name[16], path[512], tmp[520];
    strftime(name, sizeof name, "%y%m%d_%H%M.c2", &tm);
    if (snprintf(path, sizeof path, "%s/%s/%s", dir, b->name, name) >= (int)sizeof path ||
        snprintf(tmp, sizeof tmp, "%s/%s/.%s.tmp", dir, b->name, name) >= (int)sizeof tmp)
        return -ENAMETOOLONG;
    FILE *f = fopen(tmp, "wb");
    if (!f)
        return -errno;
    char header[14];
    memcpy(header, name, 14);
    int trmin = 2;
    double dial_mhz = b->dial_hz / 1e6;
    int ok = fwrite(header, 1, 14, f) == 14 && fwrite(&trmin, sizeof trmin, 1, f) == 1 &&
             fwrite(&dial_mhz, sizeof dial_mhz, 1, f) == 1;
    for (int i = 0; ok && i < CYCLE_SAMPLES; i++) {
        // wsprd negates Q on reading (and wsprsim on writing); scale to 16-bit full scale like a .wav input
        float iq[2] = {crealf(b->cycle[i]) * 32768.0f, -cimagf(b->cycle[i]) * 32768.0f};
        ok = fwrite(iq, sizeof iq, 1, f) == 1;
    }
    if (fclose(f) != 0)
        ok = 0;
    if (!ok || rename(tmp, path) != 0) {
        int err = errno ? errno : EIO;
        unlink(tmp);
        return -err;
    }
    return 0;
}

static int parse_band(const char *arg, band *b, int wide)
{
    const char *colon = strchr(arg, ':');
    if (!colon || colon == arg || (size_t)(colon - arg) >= sizeof b->name)
        return -1;
    memcpy(b->name, arg, colon - arg);
    b->name[colon - arg] = 0;
    char *end;
    b->dial_hz = strtod(colon + 1, &end);
    b->wspr = b->dial_hz != 0;
    if (b->dial_hz < 0 || (!b->wspr && !wide) || b->dial_hz + WSPR_CENTER_OFFSET_HZ > SATURN_ADC_CLOCK_HZ / 2)
        return -1;
    if (!wide)
        return *end ? -1 : 0;
    if (*end != ':')
        return -1;
    b->centre_hz = strtod(end + 1, &end);
    b->cw_centre_hz = b->centre_hz;
    if (*end == ':')
        b->cw_centre_hz = strtod(end + 1, &end);
    if (*end == ':')
        b->ncdxf_hz = strtod(end + 1, &end);
    if (*end || b->centre_hz <= 0 || b->centre_hz > SATURN_ADC_CLOCK_HZ / 2)
        return -1;
    if (b->ncdxf_hz && ncdxf_init(&b->mon, b->name, b->ncdxf_hz, b->ncdxf_hz - b->centre_hz, WSPR_WIDE_RATE) != 0)
        return -1;
    return b->wspr ? wspr_front_init(&b->front, b->dial_hz + WSPR_CENTER_OFFSET_HZ - b->centre_hz) : 0;
}

static void usage(void)
{
    fprintf(stderr,
            "usage: wspr-capture [-d device] [-i adc1|adc2] [-o out_dir] [-r 48000|192000] [-c] [-D master.scp]\n"
            "                    [-T telnet port] [-s spotter call] <band>:<dial Hz>[:<DDC centre>[:<CW centre>[:<NCDXF>]]]\n"
            "  e.g. wspr-capture -i adc2 -o /var/lib/saturn-wspr/c2 40m:7038600 20m:14095600\n"
            "       wspr-capture -r 192000 -c -T 7300 -s N0CALL 40m:7038600:7025000 20m:14095600:14050000\n"
            "  -r 192000 needs a DDC centre per band (the WSPR sub-band within +-80 kHz of it, whole Hz);\n"
            "  -c decodes CW +-40 kHz around the CW centre (default: the DDC centre; 0 = no CW on that band)\n"
            "     (-D call list, -T CW-Skimmer telnet feed)\n"
            "  NCDXF: beacon frequency to monitor (wide mode); dial 0 (wide mode): no WSPR on that receiver\n");
}

int main(int argc, char **argv)
{
    const char *device = NULL, *out_dir = ".";
    saturn_rx_input input = SATURN_RX_ADC1;
    int wide = 0, cw = 0;
    const char *dict = NULL, *spotter = NULL;
    unsigned telnet_port = 0;
    int opt;
    while ((opt = getopt(argc, argv, "d:i:o:r:cD:T:s:h")) != -1) {
        switch (opt) {
        case 'd': device = optarg; break;
        case 'o': out_dir = optarg; break;
        case 'r':
            if (atoi(optarg) == WSPR_WIDE_RATE)
                wide = 1;
            else if (atoi(optarg) != WSPR_INPUT_RATE) {
                usage();
                return 64;
            }
            break;
        case 'c': cw = 1; break;
        case 'D': dict = optarg; break;
        case 'T': telnet_port = (unsigned)atoi(optarg); break;
        case 's': spotter = optarg; break;
        case 'i':
            if (!strcmp(optarg, "adc1"))
                input = SATURN_RX_ADC1;
            else if (!strcmp(optarg, "adc2"))
                input = SATURN_RX_ADC2;
            else {
                usage();
                return 64;
            }
            break;
        default: usage(); return 64;
        }
    }
#ifndef SATURN_WSPR_CW
    if (cw) {
        fprintf(stderr, "wspr-capture: built without the CW skimmer\n");
        return 64;
    }
#endif
    if (cw && !wide) {
        fprintf(stderr, "wspr-capture: -c needs -r %d\n", WSPR_WIDE_RATE);
        return 64;
    }
    int nbands = argc - optind;
    if (nbands < 1 || nbands > SATURN_NUM_DDC) {
        fprintf(stderr, "wspr-capture: 1 to %d bands\n", SATURN_NUM_DDC);
        usage();
        return 64;
    }
    band bands[SATURN_NUM_DDC];
    memset(bands, 0, sizeof bands);
    int nwspr = 0;
    for (int i = 0; i < nbands; i++) {
        if (parse_band(argv[optind + i], &bands[i], wide) != 0) {
            fprintf(stderr, "wspr-capture: bad band '%s' (%s)\n", argv[optind + i],
                    wide ? "name:dial_hz:ddc_centre_hz, WSPR within 80 kHz of the centre"
                         : "name:dial_frequency_hz");
            return 64;
        }
        if (!bands[i].wspr)
            continue;
        nwspr++;
        char path[512];
        if (snprintf(path, sizeof path, "%s/%s", out_dir, bands[i].name) >= (int)sizeof path) {
            fprintf(stderr, "wspr-capture: output path too long\n");
            return 64;
        }
        if (mkdir(path, 0755) != 0 && errno != EEXIST) {
            fprintf(stderr, "wspr-capture: %s: %s\n", path, strerror(errno));
            return 1;
        }
        bands[i].cycle = calloc(CYCLE_SAMPLES, sizeof(float complex));
        wspr_chain_reset(&bands[i].chain);
    }
    if (nwspr == 0) {
        fprintf(stderr, "wspr-capture: at least one band with WSPR\n");
        return 64;
    }
    wspr_dsp_init();
    const double in_rate = wide ? WSPR_WIDE_RATE : WSPR_INPUT_RATE;
    const int front_dec = wide ? WSPR_FRONT_DECIMATION : 1;

#ifdef SATURN_WSPR_CW
    cw_bank *bank = NULL;
    if (cw) {
        cw_options copt = {.dict_path = dict, .spotter = spotter, .telnet_port = telnet_port};
        bank = cw_bank_new(&copt);
        for (int i = 0; bank && i < nbands; i++) {
            bands[i].cw = -1;
            if (bands[i].cw_centre_hz == 0)
                continue;
            bands[i].cw = cw_bank_add_band(bank, bands[i].name, bands[i].centre_hz, bands[i].cw_centre_hz, in_rate);
            if (bands[i].cw < 0) {
                cw_bank_free(bank);
                bank = NULL;
            }
        }
        if (!bank)
            return 1;
        cw_bank_start(bank);
    }
#else
    (void)dict;
    (void)spotter;
    (void)telnet_port;
#endif

    signal(SIGINT, on_signal);
    signal(SIGTERM, on_signal);

    saturn_dev *dev = NULL;
    int rc = saturn_open(device, &dev);
    if (rc == 0)
        rc = saturn_claim(dev, "wspr-capture");
    if (rc != 0) {
        fprintf(stderr, "wspr-capture: %s\n", saturn_strerror(rc));
        if (rc == -EBUSY) {
            saturn_owner owner;
            if (saturn_query_owner(device, &owner) == 0 && owner.held)
                fprintf(stderr, "wspr-capture: the stream is held by %s (pid %d)\n", owner.name, owner.pid);
        }
        saturn_close(dev);
        return 2;
    }
    saturn_rx_config cfg = {.sample_rate = (unsigned)in_rate, .num_channels = (unsigned)nbands};
    for (int i = 0; i < nbands; i++) {
        cfg.channels[i].ddc = (unsigned)i;
        cfg.channels[i].frequency_hz =
            wide ? bands[i].centre_hz : bands[i].dial_hz + WSPR_CENTER_OFFSET_HZ - WSPR_IF_HZ;
        cfg.channels[i].input = input;
    }
    saturn_rx *rx = NULL;
    rc = saturn_rx_start(dev, &cfg, &rx);
    if (rc != 0) {
        fprintf(stderr, "wspr-capture: RX start: %s\n", saturn_strerror(rc));
        saturn_close(dev);
        return 2;
    }
    fprintf(stderr, "wspr-capture: %d bands on %s at %.0f Hz%s, libsaturn %s\n", nbands,
            input == SATURN_RX_ADC1 ? "ADC1" : "ADC2", in_rate, cw ? " with CW" : "", saturn_version_string());

    static float complex midbuf[SATURN_NUM_DDC][READ_SAMPLES / WSPR_FRONT_DECIMATION + 2];
    static float complex outbuf[SATURN_NUM_DDC][READ_SAMPLES / WSPR_DECIMATION + 2];
    ring rg = {.lock = PTHREAD_MUTEX_INITIALIZER, .cond = PTHREAD_COND_INITIALIZER, .rx = rx, .nbands = nbands,
               .read_samples = wide ? READ_SAMPLES_WIDE : READ_SAMPLES, .pin_cpu0 = wide};
    rg.nslots = wide ? 512 : 64;   // ~1.4 s / ~2.7 s of samples
    rg.slots = calloc(rg.nslots, sizeof(slot));
    for (unsigned k = 0; k < rg.nslots; k++)
        for (int b = 0; b < nbands; b++)
            rg.slots[k].buf[b] = malloc((size_t)rg.read_samples * sizeof(float complex));
    pthread_t reader;
    pthread_create(&reader, NULL, reader_thread, &rg);
    unsigned long long reported_drops = 0;

    double offsets[OFFSET_WINDOW];   // wall time - sample time of recent reads
    int noffsets = 0, next_offset = 0;
    uint64_t in_count = 0;           // input samples per band so far
    uint64_t mid_count = 0;          // samples per band at WSPR_INPUT_RATE so far (= in_count without the front)
    uint64_t out_count = 0;          // decimated samples per band so far
    const double delay_s = wspr_chain_delay_samples() / WSPR_INPUT_RATE +
                           (wide ? wspr_front_delay_samples() / WSPR_WIDE_RATE : 0);
    time_t cycle_start = 0;          // UTC start of the cycle being filled, 0 = waiting for the next boundary
    int filled = 0;                  // samples of the current cycle
    unsigned cycle_overflows = 0;
    int exit_code = 0;

    while (!stop_requested) {
        pthread_mutex_lock(&rg.lock);
        while (rg.count == 0 && !stop_requested) {
            struct timespec until;
            clock_gettime(CLOCK_REALTIME, &until);
            until.tv_sec += 1;
            pthread_cond_timedwait(&rg.cond, &rg.lock, &until);
        }
        if (rg.count == 0) {
            pthread_mutex_unlock(&rg.lock);
            break;
        }
        slot *cur = &rg.slots[rg.head];
        if (rg.full_drops != reported_drops) {
            fprintf(stderr, "wspr-capture: DSP behind, %llu reads dropped\n", rg.full_drops - reported_drops);
            reported_drops = rg.full_drops;
            cycle_start = 0;   // the samples are not contiguous any more
        }
        pthread_mutex_unlock(&rg.lock);
        int n = cur->n;
        uint32_t flags = cur->flags;
        double now = cur->now;
        float complex **inbuf = cur->buf;
        if (n < 0) {
            fprintf(stderr, "wspr-capture: read: %s\n", saturn_strerror(n));
            exit_code = 3;
            break;
        }
        if (flags & SATURN_RX_FLAG_OVERFLOW)
            cycle_overflows++;
        in_count += (uint64_t)n;
        offsets[next_offset] = now - (double)in_count / in_rate;
        next_offset = (next_offset + 1) % OFFSET_WINDOW;
        if (noffsets < OFFSET_WINDOW)
            noffsets++;
        double offset = offsets[0];
        for (int i = 1; i < noffsets; i++)
            offset = fmin(offset, offsets[i]);

#ifdef SATURN_WSPR_CW
        for (int b = 0; bank && b < nbands; b++)
            if (bands[b].cw >= 0)
                cw_bank_feed(bank, bands[b].cw, inbuf[b], (size_t)n);
#endif
        for (int b = 0; b < nbands; b++)
            if (bands[b].ncdxf_hz)
                ncdxf_process(&bands[b].mon, inbuf[b], (size_t)n, offset + (double)(in_count - (uint64_t)n) / in_rate,
                              in_rate);
        size_t produced = 0, mid = (size_t)n;
        for (int b = 0; b < nbands; b++) {   // the chains run in lock step: the same counts for every band
            if (!bands[b].wspr)
                continue;
            const float complex *x = inbuf[b];
            if (wide) {
                mid = wspr_front_process(&bands[b].front, inbuf[b], (size_t)n, midbuf[b]);
                x = midbuf[b];
            }
            produced = wspr_chain_process(&bands[b].chain, x, mid, mid_count, outbuf[b]);
        }
        mid_count += mid;

        for (size_t k = 0; k < produced; k++) {
            // time of this output: the input sample it was computed at, minus the filter delay
            double t = offset + (double)((out_count + k + 1) * WSPR_DECIMATION * front_dec) / in_rate - delay_s;
            if (cycle_start != 0 && fabs(t - (cycle_start + (double)filled / WSPR_OUTPUT_RATE)) > 0.5) {
                fprintf(stderr, "wspr-capture: %.3f s time jump, cycle dropped\n",
                        t - (cycle_start + (double)filled / WSPR_OUTPUT_RATE));
                cycle_start = 0;
            }
            if (cycle_start == 0) {
                // start at the first sample at or just after an even-minute boundary; a cycle that follows
                // without a gap starts immediately, so the clock offset is followed without losing cycles
                double frac = fmod(t, CYCLE_SECONDS);
                if (frac >= 0.1)
                    continue;
                cycle_start = (time_t)llround(t - frac);
                filled = 0;
                cycle_overflows = 0;
                for (int b = 0; b < nbands; b++)
                    bands[b].power = 0;
            }
            // samples lost to an RX FIFO overflow (a few ms each) show as the clock running ahead of the sample
            // count: fill the gap with silence so the cycle stays aligned to UTC (wsprd's time offsets stay near 0);
            // a clock behind the count (a better offset estimate) drops samples instead
            double lag = t - (cycle_start + (double)filled / WSPR_OUTPUT_RATE);
            if (lag < -2.5 / WSPR_OUTPUT_RATE)
                continue;
            for (int pad = (int)lround(lag * WSPR_OUTPUT_RATE); pad > 0 && filled < CYCLE_SAMPLES - 1; pad--, filled++)
                for (int b = 0; b < nbands; b++)
                    if (bands[b].wspr)
                        bands[b].cycle[filled] = 0;
            for (int b = 0; b < nbands; b++) {
                if (!bands[b].wspr)
                    continue;
                float complex x = outbuf[b][k];
                bands[b].cycle[filled] = x;
                bands[b].power += crealf(x) * crealf(x) + cimagf(x) * cimagf(x);
            }
            if (++filled < CYCLE_SAMPLES)
                continue;

            struct tm tm;
            gmtime_r(&cycle_start, &tm);
            char stamp[16];
            strftime(stamp, sizeof stamp, "%y%m%d_%H%M", &tm);
            flockfile(stdout);   // the CW threads print spot lines too
            printf("{\"cycle\":\"%s\",\"start\":%lld,\"overflows\":%u,\"clock_offset_ms\":%.1f,\"bands\":{", stamp,
                   (long long)cycle_start, cycle_overflows, (t - (cycle_start + CYCLE_SECONDS)) * 1e3);
            for (int b = 0; b < nbands; b++) {
                printf("%s\"%s\":{", b ? "," : "", bands[b].name);
                const char *sep = "";
                if (bands[b].wspr) {
                    int err = write_c2(out_dir, &bands[b], cycle_start);
                    if (err != 0)
                        fprintf(stderr, "wspr-capture: %s: write: %s\n", bands[b].name, strerror(-err));
                    printf("\"rms_dbfs\":%.1f", 10 * log10(bands[b].power / CYCLE_SAMPLES + 1e-30));
                    sep = ",";
                }
#ifdef SATURN_WSPR_CW
                if (bank && bands[b].cw >= 0)
                    printf("%s\"cw_stations\":%u", sep, cw_bank_stations(bank, bands[b].cw));
#endif
                (void)sep;
                printf("}");
            }
            printf("}");
#ifdef SATURN_WSPR_CW
            if (bank)
                printf(",\"cw\":{\"dropped_blocks\":%llu,\"telnet_clients\":%u}",
                       (unsigned long long)cw_bank_dropped(bank), cw_bank_telnet_clients(bank));
#endif
            printf("}\n");
            fflush(stdout);
            funlockfile(stdout);
            // the next cycle starts with the next sample: waiting for a sample within 0.1 s of the even minute lost
            // a whole cycle whenever the clock offset estimate had moved more than that (a loaded system). wsprd
            // takes time offsets of +-2 s; only a larger drift waits for the boundary again.
            double drift = t - (double)(cycle_start + CYCLE_SECONDS);
            if (fabs(drift) < RESYNC_SECONDS) {
                cycle_start += CYCLE_SECONDS;
                filled = 0;
                cycle_overflows = 0;
                for (int b = 0; b < nbands; b++)
                    bands[b].power = 0;
            } else {
                fprintf(stderr, "wspr-capture: clock drifted %.3f s, waiting for the next even minute\n", drift);
                cycle_start = 0;
            }
        }
        out_count += produced;
        pthread_mutex_lock(&rg.lock);
        rg.head = (rg.head + 1) % rg.nslots;
        rg.count--;
        pthread_mutex_unlock(&rg.lock);
    }
    stop_requested = 1;
    pthread_join(reader, NULL);
    saturn_rx_stop(rx);
    saturn_close(dev);
#ifdef SATURN_WSPR_CW
    cw_bank_free(bank);
#endif
    for (int i = 0; i < nbands; i++) {
        free(bands[i].cycle);
        ncdxf_free(&bands[i].mon);
    }
    for (unsigned k = 0; k < rg.nslots; k++)
        for (int b = 0; b < nbands; b++)
            free(rg.slots[k].buf[b]);
    free(rg.slots);
    return exit_code;
}
