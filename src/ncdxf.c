// SPDX-License-Identifier: GPL-3.0-or-later
#include "ncdxf.h"
#include "dsp.h"

#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define DEC1 16                    // 192 kHz -> 12 kHz
#define DEC2 8                     // 12 kHz -> 1500 Hz
#define NFFT 128                   // 11.7 Hz bins, 85 ms
#define HOP 30                     // 20 ms
#define SEARCH_HZ 50.0             // the beacons are GPS-locked; the board's reference is within a few Hz
#define SLOT_SAMPLES (NCDXF_RATE * NCDXF_SLOT_SECONDS)
#define MAX_FRAMES ((SLOT_SAMPLES - NFFT) / HOP + 1)
#define ENV_FLOOR -40

static float taps1[NCDXF_T1], taps2[NCDXF_T2], window[NFFT];
static float complex twiddle[NFFT];
static double snr_k;               // 3-bin power above noise / noise per bin -> SNR in 2500 Hz
static int ready;

static void init_tables(void)
{
    if (ready)
        return;
    // stage 1: flat to 700 Hz, aliases into +-750 Hz from 10.9 kHz on (80 dB); stage 2: flat to 560 Hz, 80 dB
    // from 1040 Hz
    wspr_design_lowpass(taps1, NCDXF_T1, 5800.0 / 192000, 80);
    wspr_design_lowpass(taps2, NCDXF_T2, 800.0 / 12000, 80);
    double sw = 0, sw2 = 0;
    for (int i = 0; i < NFFT; i++) {
        window[i] = (float)(0.5 - 0.5 * cos(2 * M_PI * (i + 0.5) / NFFT));
        sw += window[i];
        sw2 += window[i] * window[i];
        twiddle[i] = (float complex)cexp(-I * 2 * M_PI * i / NFFT);
    }
    // a tone of power A^2 puts A^2 (sum w)^2 into its bin; noise of power s^2 per sample puts s^2 sum w^2 into
    // each bin, and its power in 2500 Hz is s^2 * 2500 / NCDXF_RATE
    snr_k = sw2 / (sw * sw) * NCDXF_RATE / 2500.0;
    ready = 1;
}

int ncdxf_init(ncdxf_mon *m, const char *band, double freq_hz, double offset_hz, double in_rate)
{
    init_tables();
    if (in_rate != DEC1 * DEC2 * NCDXF_RATE || fabs(offset_hz) > 0.42 * in_rate)
        return -1;
    memset(m, 0, sizeof *m);
    snprintf(m->band, sizeof m->band, "%s", band);
    m->freq_hz = freq_hz;
    m->rot = 1;
    m->step = cexp(-I * 2 * M_PI * offset_hz / in_rate);
    m->slot = calloc(SLOT_SAMPLES, sizeof(float complex));
    m->slot_id = -1;
    return m->slot ? 0 : -1;
}

void ncdxf_free(ncdxf_mon *m)
{
    free(m->slot);
    m->slot = NULL;
}

static float complex dot(const float *h, const float complex *x, int n)
{
    float re = 0, im = 0;
    for (int i = 0; i < n; i++) {
        re += h[i] * crealf(x[i]);
        im += h[i] * cimagf(x[i]);
    }
    return CMPLXF(re, im);
}

// In-place radix-2 FFT of NFFT points (forward, e^-j).
static void fft(float complex *x)
{
    for (int i = 1, j = 0; i < NFFT; i++) {
        int bit = NFFT >> 1;
        for (; j & bit; bit >>= 1)
            j ^= bit;
        j ^= bit;
        if (i < j) {
            float complex t = x[i];
            x[i] = x[j];
            x[j] = t;
        }
    }
    for (int len = 2; len <= NFFT; len <<= 1)
        for (int i = 0; i < NFFT; i += len)
            for (int k = 0; k < len / 2; k++) {
                float complex w = twiddle[k * (NFFT / len)];
                float complex u = x[i + k], v = x[i + k + len / 2] * w;
                x[i + k] = u + v;
                x[i + k + len / 2] = u - v;
            }
}

static int cmp_float(const void *a, const void *b)
{
    float x = *(const float *)a, y = *(const float *)b;
    return (x > y) - (x < y);
}

static void analyse(const ncdxf_mon *m)
{
    static float power[MAX_FRAMES][NFFT];   // bin k: (k - NFFT/2) * NCDXF_RATE / NFFT Hz
    int frames = (m->count - NFFT) / HOP + 1;
    for (int f = 0; f < frames; f++) {
        const float complex *x = m->slot + f * HOP;
        float complex buf[NFFT];
        for (int i = 0; i < NFFT; i++)
            buf[i] = window[i] * x[i];
        fft(buf);
        for (int k = 0; k < NFFT; k++) {
            float complex v = buf[(k + NFFT / 2) % NFFT];   // fftshift
            power[f][k] = crealf(v) * crealf(v) + cimagf(v) * cimagf(v);
        }
    }
    // noise per bin: median over the frames of each frame's median bin (+-650 Hz, away from the carrier); the
    // median of exponentially distributed powers is ln 2 times their mean
    static float med[MAX_FRAMES];
    float vals[NFFT];
    int span0 = (int)(SEARCH_HZ * NFFT / NCDXF_RATE) + 2;
    for (int f = 0; f < frames; f++) {
        int nv = 0;
        for (int k = 8; k < NFFT - 8; k++)
            if (abs(k - NFFT / 2) > span0)
                vals[nv++] = power[f][k];
        qsort(vals, nv, sizeof vals[0], cmp_float);
        med[f] = vals[nv / 2];
    }
    qsort(med, frames, sizeof med[0], cmp_float);
    double noise = med[frames / 2] / M_LN2 + 1e-30;

    // the beacon: the bin near the nominal frequency whose power is keyed on and off the most (10th to 90th
    // percentile, against the bin's quiet level), not a steady carrier next to it
    int span = (int)(SEARCH_HZ * NFFT / NCDXF_RATE), kp = NFFT / 2;
    double best = -1;
    for (int k = NFFT / 2 - span; k <= NFFT / 2 + span; k++) {
        for (int f = 0; f < frames; f++)
            med[f] = power[f][k];
        qsort(med, frames, sizeof med[0], cmp_float);
        double lo = med[frames / 10], hi = med[frames * 9 / 10];
        double score = (hi - lo) / (lo + noise);
        if (score > best) {
            best = score;
            kp = k;
        }
    }

    flockfile(stdout);
    printf("{\"bcn\":{\"band\":\"%s\",\"freq_hz\":%.0f,\"t\":%lld,\"df\":%.1f,\"dt\":%.3f,\"env\":[", m->band,
           m->freq_hz, m->slot_id * NCDXF_SLOT_SECONDS, (kp - NFFT / 2) * (double)NCDXF_RATE / NFFT,
           (double)HOP / NCDXF_RATE);
    for (int f = 0; f < frames; f++) {
        double s = power[f][kp] - noise;
        int db = s > 0 ? (int)lround(10 * log10(s / noise * snr_k)) : ENV_FLOOR;
        printf(f ? ",%d" : "%d", db < ENV_FLOOR ? ENV_FLOOR : db);
    }
    printf("]}}\n");
    fflush(stdout);
    funlockfile(stdout);
}

void ncdxf_process(ncdxf_mon *m, const float complex *in, size_t n, double t0, double in_rate)
{
    const double delay = (NCDXF_T1 - 1) / 2.0 / in_rate + (NCDXF_T2 - 1) / 2.0 / (in_rate / DEC1);
    double complex rot = m->rot;
    for (size_t i = 0; i < n; i++) {
        float complex x = in[i] * (float complex)rot;
        rot *= m->step;
        m->h1[m->p1] = m->h1[m->p1 + NCDXF_T1] = x;
        m->p1 = (m->p1 + 1) % NCDXF_T1;
        if (++m->ph1 < DEC1)
            continue;
        m->ph1 = 0;
        float complex y = dot(taps1, m->h1 + m->p1, NCDXF_T1);
        m->h2[m->p2] = m->h2[m->p2 + NCDXF_T2] = y;
        m->p2 = (m->p2 + 1) % NCDXF_T2;
        if (++m->ph2 < DEC2)
            continue;
        m->ph2 = 0;
        float complex z = dot(taps2, m->h2 + m->p2, NCDXF_T2);
        double t = t0 + (double)i / in_rate - delay;
        long long id = (long long)floor(t / NCDXF_SLOT_SECONDS);
        if (id != m->slot_id) {
            if (m->slot_id >= 0 && m->count >= SLOT_SAMPLES * 95 / 100)
                analyse(m);
            m->slot_id = id;
            // a slot joined late (start-up, after a gap) is incomplete: never analysed
            m->count = t - id * NCDXF_SLOT_SECONDS < 0.05 ? 0 : -SLOT_SAMPLES;
        }
        if (m->count >= 0 && m->count < SLOT_SAMPLES)
            m->slot[m->count++] = z;
    }
    m->rot = rot / cabs(rot);
}
