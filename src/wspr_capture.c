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
// usage: wspr-capture [-d device] [-i adc1|adc2] [-o out_dir] <band>:<dial Hz> ...
#include "dsp.h"

#include <saturn/saturn.h>
#include <saturn/saturn_rx.h>

#include <errno.h>
#include <getopt.h>
#include <math.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#define CYCLE_SECONDS 120
#define CYCLE_SAMPLES (CYCLE_SECONDS * WSPR_OUTPUT_RATE)   // 45000
#define READ_SAMPLES 2048
#define OFFSET_WINDOW 128                                   // reads (~5 s) for the wall-clock offset minimum

typedef struct band {
    char name[16];
    double dial_hz;
    wspr_chain chain;
    float complex *cycle;   // CYCLE_SAMPLES
    double power;           // sum |x|^2 over the cycle
} band;

static volatile sig_atomic_t stop_requested;
static void on_signal(int sig) { (void)sig; stop_requested = 1; }

static double wall_now(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_REALTIME, &ts);
    return ts.tv_sec + ts.tv_nsec * 1e-9;
}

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

static int parse_band(const char *arg, band *b)
{
    const char *colon = strchr(arg, ':');
    if (!colon || colon == arg || (size_t)(colon - arg) >= sizeof b->name)
        return -1;
    memcpy(b->name, arg, colon - arg);
    b->name[colon - arg] = 0;
    char *end;
    b->dial_hz = strtod(colon + 1, &end);
    if (*end || b->dial_hz <= 0 || b->dial_hz + WSPR_CENTER_OFFSET_HZ > SATURN_ADC_CLOCK_HZ / 2)
        return -1;
    return 0;
}

static void usage(void)
{
    fprintf(stderr, "usage: wspr-capture [-d device] [-i adc1|adc2] [-o out_dir] <band>:<dial Hz> ...\n"
                    "  e.g. wspr-capture -i adc2 -o /var/lib/saturn-wspr/c2 40m:7038600 20m:14095600\n");
}

int main(int argc, char **argv)
{
    const char *device = NULL, *out_dir = ".";
    saturn_rx_input input = SATURN_RX_ADC1;
    int opt;
    while ((opt = getopt(argc, argv, "d:i:o:h")) != -1) {
        switch (opt) {
        case 'd': device = optarg; break;
        case 'o': out_dir = optarg; break;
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
    int nbands = argc - optind;
    if (nbands < 1 || nbands > SATURN_NUM_DDC) {
        fprintf(stderr, "wspr-capture: 1 to %d bands\n", SATURN_NUM_DDC);
        usage();
        return 64;
    }
    band bands[SATURN_NUM_DDC];
    memset(bands, 0, sizeof bands);
    for (int i = 0; i < nbands; i++) {
        if (parse_band(argv[optind + i], &bands[i]) != 0) {
            fprintf(stderr, "wspr-capture: bad band '%s' (name:dial_frequency_hz)\n", argv[optind + i]);
            return 64;
        }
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
    wspr_dsp_init();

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
    saturn_rx_config cfg = {.sample_rate = WSPR_INPUT_RATE, .num_channels = (unsigned)nbands};
    for (int i = 0; i < nbands; i++) {
        cfg.channels[i].ddc = (unsigned)i;
        cfg.channels[i].frequency_hz = bands[i].dial_hz + WSPR_CENTER_OFFSET_HZ - WSPR_IF_HZ;
        cfg.channels[i].input = input;
    }
    saturn_rx *rx = NULL;
    rc = saturn_rx_start(dev, &cfg, &rx);
    if (rc != 0) {
        fprintf(stderr, "wspr-capture: RX start: %s\n", saturn_strerror(rc));
        saturn_close(dev);
        return 2;
    }
    fprintf(stderr, "wspr-capture: %d bands on %s, libsaturn %s\n", nbands, input == SATURN_RX_ADC1 ? "ADC1" : "ADC2",
            saturn_version_string());

    static float complex inbuf[SATURN_NUM_DDC][READ_SAMPLES];
    static float complex outbuf[SATURN_NUM_DDC][READ_SAMPLES / WSPR_DECIMATION + 2];
    void *buffers[SATURN_NUM_DDC];
    for (int i = 0; i < nbands; i++)
        buffers[i] = inbuf[i];

    double offsets[OFFSET_WINDOW];   // wall time - sample time of recent reads
    int noffsets = 0, next_offset = 0;
    uint64_t in_count = 0;           // input samples per band so far
    uint64_t out_count = 0;          // decimated samples per band so far
    const double delay_s = wspr_chain_delay_samples() / WSPR_INPUT_RATE;
    time_t cycle_start = 0;          // UTC start of the cycle being filled, 0 = waiting for the next boundary
    int filled = 0;                  // samples of the current cycle
    unsigned cycle_overflows = 0;
    int exit_code = 0;

    while (!stop_requested) {
        uint32_t flags = 0;
        int n = saturn_rx_read(rx, buffers, READ_SAMPLES, SATURN_FORMAT_CF32, 1000000, &flags);
        double now = wall_now();
        if (n == -ETIMEDOUT || n == -EINTR)
            continue;
        if (n < 0) {
            fprintf(stderr, "wspr-capture: read: %s\n", saturn_strerror(n));
            exit_code = 3;
            break;
        }
        if (flags & SATURN_RX_FLAG_OVERFLOW)
            cycle_overflows++;
        in_count += (uint64_t)n;
        offsets[next_offset] = now - (double)in_count / WSPR_INPUT_RATE;
        next_offset = (next_offset + 1) % OFFSET_WINDOW;
        if (noffsets < OFFSET_WINDOW)
            noffsets++;
        double offset = offsets[0];
        for (int i = 1; i < noffsets; i++)
            offset = fmin(offset, offsets[i]);

        size_t produced = 0;
        for (int b = 0; b < nbands; b++)   // the chains run in lock step: the same count for every band
            produced = wspr_chain_process(&bands[b].chain, inbuf[b], (size_t)n, in_count - (uint64_t)n, outbuf[b]);

        for (size_t k = 0; k < produced; k++) {
            // time of this output: the input sample it was computed at, minus the filter delay
            double t = offset + (double)((out_count + k + 1) * WSPR_DECIMATION) / WSPR_INPUT_RATE - delay_s;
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
            for (int b = 0; b < nbands; b++) {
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
            printf("{\"cycle\":\"%s\",\"start\":%lld,\"overflows\":%u,\"clock_offset_ms\":%.1f,\"bands\":{", stamp,
                   (long long)cycle_start, cycle_overflows, (t - (cycle_start + CYCLE_SECONDS)) * 1e3);
            for (int b = 0; b < nbands; b++) {
                int err = write_c2(out_dir, &bands[b], cycle_start);
                if (err != 0)
                    fprintf(stderr, "wspr-capture: %s: write: %s\n", bands[b].name, strerror(-err));
                double rms_dbfs = 10 * log10(bands[b].power / CYCLE_SAMPLES + 1e-30);
                printf("%s\"%s\":{\"rms_dbfs\":%.1f}", b ? "," : "", bands[b].name, rms_dbfs);
            }
            printf("}}\n");
            fflush(stdout);
            cycle_start = 0;
        }
        out_count += produced;
    }
    saturn_rx_stop(rx);
    saturn_close(dev);
    for (int i = 0; i < nbands; i++)
        free(bands[i].cycle);
    return exit_code;
}
