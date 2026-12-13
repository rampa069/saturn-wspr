// SPDX-License-Identifier: GPL-3.0-or-later
#include "dsp.h"

#include <math.h>
#include <string.h>

static float taps1[WSPR_STAGE1_TAPS];
static float taps2[WSPR_STAGE2_TAPS];

static double bessel_i0(double x)
{
    double sum = 1, term = 1;
    for (int k = 1; k < 50; k++) {
        term *= (x / (2 * k)) * (x / (2 * k));
        sum += term;
        if (term < 1e-12 * sum)
            break;
    }
    return sum;
}

// Windowed-sinc low-pass, cutoff in cycles per sample, unity DC gain.
static void design_lowpass(float *taps, int n, double cutoff, double attenuation_db)
{
    double beta = attenuation_db > 50 ? 0.1102 * (attenuation_db - 8.7)
                                      : 0.5842 * pow(attenuation_db - 21, 0.4) + 0.07886 * (attenuation_db - 21);
    double sum = 0, mid = (n - 1) / 2.0;
    for (int i = 0; i < n; i++) {
        double x = i - mid;
        double s = x == 0 ? 2 * cutoff : sin(2 * M_PI * cutoff * x) / (M_PI * x);
        double r = x / mid;
        double w = bessel_i0(beta * sqrt(1 - r * r)) / bessel_i0(beta);
        taps[i] = (float)(s * w);
        sum += s * w;
    }
    for (int i = 0; i < n; i++)
        taps[i] = (float)(taps[i] / sum);
}

void wspr_dsp_init(void)
{
    // stage 1, 48 kHz -> 6 kHz: keep 0..225 Hz free of aliases (stop band from 6000 - 225 Hz)
    design_lowpass(taps1, WSPR_STAGE1_TAPS, 3000.0 / WSPR_INPUT_RATE, 80);
    // stage 2, 6 kHz -> 375 Hz: pass 155 Hz, stop from 220 Hz (aliases fold onto |f| > 155 Hz)
    design_lowpass(taps2, WSPR_STAGE2_TAPS, 187.5 / (WSPR_INPUT_RATE / WSPR_STAGE1_DECIMATION), 80);
}

double wspr_chain_delay_samples(void)
{
    return (WSPR_STAGE1_TAPS - 1) / 2.0 + (WSPR_STAGE2_TAPS - 1) / 2.0 * WSPR_STAGE1_DECIMATION;
}

void wspr_chain_reset(wspr_chain *c)
{
    memset(c, 0, sizeof *c);
}

static float complex fir(const float *taps, const float complex *window, int n)
{
    double re = 0, im = 0;
    for (int i = 0; i < n; i++) {
        re += taps[i] * crealf(window[i]);
        im += taps[i] * cimagf(window[i]);
    }
    return (float)re + (float)im * I;
}

size_t wspr_chain_process(wspr_chain *c, const float complex *in, size_t n, uint64_t first_index,
                          float complex *out)
{
    size_t produced = 0;
    for (size_t i = 0; i < n; i++) {
        // shift down by fs/4: multiply by exp(-j pi k / 2) = (-j)^k
        float complex x = in[i];
        switch ((first_index + i) & 3) {
        case 1: x = cimagf(x) - crealf(x) * I; break;
        case 2: x = -x; break;
        case 3: x = -cimagf(x) + crealf(x) * I; break;
        default: break;
        }
        c->h1[c->p1] = c->h1[c->p1 + WSPR_STAGE1_TAPS] = x;
        c->p1 = (c->p1 + 1) % WSPR_STAGE1_TAPS;
        if (++c->phase1 < WSPR_STAGE1_DECIMATION)
            continue;
        c->phase1 = 0;
        // the window starting at p1 holds the last 47 inputs, oldest first (symmetric taps: order is immaterial)
        float complex y = fir(taps1, &c->h1[c->p1], WSPR_STAGE1_TAPS);

        c->h2[c->p2] = c->h2[c->p2 + WSPR_STAGE2_TAPS] = y;
        c->p2 = (c->p2 + 1) % WSPR_STAGE2_TAPS;
        if (++c->phase2 < WSPR_STAGE2_DECIMATION)
            continue;
        c->phase2 = 0;
        out[produced++] = fir(taps2, &c->h2[c->p2], WSPR_STAGE2_TAPS);
    }
    return produced;
}
