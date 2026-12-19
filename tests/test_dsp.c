// SPDX-License-Identifier: GPL-3.0-or-later
// Decimation chain: a tone in the WSPR band comes out at the right baseband frequency and gain, tones outside the
// band (including those that would alias into it) and the DDC's DC offset are suppressed.
#include "../src/dsp.h"

#include <math.h>
#include <stdio.h>
#include <stdlib.h>

static int failures;

#define CHECK(cond, ...)                                                                                              \
    do {                                                                                                              \
        if (!(cond)) {                                                                                                \
            printf("FAIL: " __VA_ARGS__);                                                                             \
            printf("\n");                                                                                             \
            failures++;                                                                                               \
        }                                                                                                             \
    } while (0)

// Run 4 s of a complex tone at f (Hz, DDC output frequency) through a chain, in uneven blocks. Returns the output
// amplitude at baseband frequency fb over the last 2 s (correlation) and the total output RMS.
static void run(double f, double fb, double *amp_at_fb, double *rms)
{
    enum { SECONDS = 4, N = WSPR_INPUT_RATE * SECONDS };
    static float complex in[N], out[N / WSPR_DECIMATION + 16];
    for (int i = 0; i < N; i++)
        in[i] = (float complex)cexp(I * 2 * M_PI * f * i / WSPR_INPUT_RATE);
    wspr_chain c;
    wspr_chain_reset(&c);
    size_t got = 0;
    for (size_t pos = 0, blk = 1000; pos < N; pos += blk, blk = blk == 1000 ? 777 : 1000) {
        size_t n = pos + blk > N ? N - pos : blk;
        got += wspr_chain_process(&c, in + pos, n, pos, out + got);
    }
    double complex acc = 0;
    double pow = 0;
    size_t start = got / 2;
    for (size_t m = start; m < got; m++) {
        acc += out[m] * cexp(-I * 2 * M_PI * fb * m / WSPR_OUTPUT_RATE);
        pow += creal(out[m] * conj(out[m]));
    }
    *amp_at_fb = cabs(acc) / (got - start);
    *rms = sqrt(pow / (got - start));
    CHECK(got == N / WSPR_DECIMATION, "output count %zu", got);
}

// The same through the 192 kHz front stage: tone at f (Hz from the DDC centre), WSPR sub-band at offset Hz.
static void run_wide(double offset, double f, double fb, double *amp_at_fb, double *rms)
{
    enum { SECONDS = 4, N = WSPR_WIDE_RATE * SECONDS };
    static float complex in[N], mid[N / WSPR_FRONT_DECIMATION + 16], out[N / WSPR_FRONT_DECIMATION / WSPR_DECIMATION + 16];
    for (int i = 0; i < N; i++)
        in[i] = (float complex)cexp(I * 2 * M_PI * f * i / WSPR_WIDE_RATE);
    wspr_front fr;
    CHECK(wspr_front_init(&fr, offset) == 0, "front init %.0f", offset);
    wspr_chain c;
    wspr_chain_reset(&c);
    size_t got = 0;
    uint64_t index48 = 0;
    for (size_t pos = 0, blk = 4096; pos < N; pos += blk, blk = blk == 4096 ? 3001 : 4096) {
        size_t n = pos + blk > N ? N - pos : blk;
        size_t m = wspr_front_process(&fr, in + pos, n, mid);
        got += wspr_chain_process(&c, mid, m, index48, out + got);
        index48 += m;
    }
    double complex acc = 0;
    double pow = 0;
    size_t start = got / 2;
    for (size_t m = start; m < got; m++) {
        acc += out[m] * cexp(-I * 2 * M_PI * fb * m / WSPR_OUTPUT_RATE);
        pow += creal(out[m] * conj(out[m]));
    }
    *amp_at_fb = cabs(acc) / (got - start);
    *rms = sqrt(pow / (got - start));
    CHECK(got == N / WSPR_FRONT_DECIMATION / WSPR_DECIMATION, "wide output count %zu", got);
}

int main(void)
{
    wspr_dsp_init();
    double a, rms;

    // in band: +50 Hz and -120 Hz around the centre, unity gain
    run(WSPR_IF_HZ + 50, 50, &a, &rms);
    CHECK(fabs(a - 1) < 0.01, "+50 Hz gain %.4f", a);
    run(WSPR_IF_HZ - 120, -120, &a, &rms);
    CHECK(fabs(a - 1) < 0.01, "-120 Hz gain %.4f", a);
    run(WSPR_IF_HZ + 150, 150, &a, &rms);
    CHECK(fabs(a - 1) < 0.05, "+150 Hz gain %.4f", a);

    // the DDC's DC offset (12 kHz below the band centre) is gone
    run(0, 0, &a, &rms);
    CHECK(20 * log10(rms) < -80, "DC leaks at %.1f dB", 20 * log10(rms));

    // out of band: a tone 300 Hz off would alias to -75 Hz without the filter
    run(WSPR_IF_HZ + 300, -75, &a, &rms);
    CHECK(20 * log10(rms) < -75, "+300 Hz leaks at %.1f dB", 20 * log10(rms));
    // stage 1 alias: 6 kHz + 40 Hz above the centre would fold onto +40 Hz
    run(WSPR_IF_HZ + 6040, 40, &a, &rms);
    CHECK(20 * log10(rms) < -75, "+6040 Hz leaks at %.1f dB", 20 * log10(rms));
    // the image side: a tone below the IF that the shift would mirror is just another out-of-band tone
    run(-WSPR_IF_HZ + 50, 50, &a, &rms);
    CHECK(20 * log10(rms) < -80, "-12 kHz image leaks at %.1f dB", 20 * log10(rms));

    // wide capture: 20 m plan, WSPR centre 47.1 kHz above the DDC centre, and one below it
    run_wide(47100, 47100 + 60, 60, &a, &rms);
    CHECK(fabs(a - 1) < 0.01, "wide +60 Hz gain %.4f", a);
    run_wide(-3900, -3900 - 100, -100, &a, &rms);
    CHECK(fabs(a - 1) < 0.01, "wide -100 Hz gain %.4f (offset below centre)", a);
    // a CW signal 40 kHz below the WSPR band, and the front stage's own alias (48 kHz away) are gone
    run_wide(47100, 7100, -75, &a, &rms);
    CHECK(20 * log10(rms) < -80, "wide CW segment leaks at %.1f dB", 20 * log10(rms));
    run_wide(47100, 47100 - 48000 + 40, 40, &a, &rms);
    CHECK(20 * log10(rms) < -75, "wide 48 kHz alias leaks at %.1f dB", 20 * log10(rms));
    wspr_front bad;
    CHECK(wspr_front_init(&bad, 100.5) != 0 && wspr_front_init(&bad, 90000) != 0, "front accepts a bad offset");

    printf("delay %.1f input samples (%.1f ms)\n", wspr_chain_delay_samples(),
           wspr_chain_delay_samples() * 1e3 / WSPR_INPUT_RATE);
    if (failures)
        return 1;
    printf("TEST PASS\n");
    return 0;
}
