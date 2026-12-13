// SPDX-License-Identifier: GPL-3.0-or-later
//
// Per-band decimation chain: 48 kHz complex DDC output -> 375 Hz complex baseband for wsprd.
//
// The DDC is tuned WSPR_IF_HZ (12 kHz, fs/4) below the centre of the WSPR sub-band (dial + 1500 Hz), so the DDC's DC
// offset sits far outside the passband. The chain shifts the band down by fs/4 (exact: multiply by (-j)^n), then
// decimates by 8 and by 16 with linear-phase FIR filters (Kaiser window, 80 dB). Passband +-155 Hz (wsprd's wideband
// search is +-150 Hz), aliases into it at least 80 dB down.
#ifndef SATURN_WSPR_DSP_H
#define SATURN_WSPR_DSP_H

#include <complex.h>
#include <stddef.h>
#include <stdint.h>

#define WSPR_INPUT_RATE 48000
#define WSPR_OUTPUT_RATE 375
#define WSPR_DECIMATION (WSPR_INPUT_RATE / WSPR_OUTPUT_RATE)   // 128
#define WSPR_IF_HZ 12000.0                                      // fs/4
#define WSPR_CENTER_OFFSET_HZ 1500.0                            // band centre above the dial frequency

#define WSPR_STAGE1_DECIMATION 8
#define WSPR_STAGE2_DECIMATION 16
#define WSPR_STAGE1_TAPS 47
#define WSPR_STAGE2_TAPS 479

typedef struct wspr_chain {
    float complex h1[WSPR_STAGE1_TAPS * 2];   // delay lines, stored twice: a contiguous window without wrapping
    float complex h2[WSPR_STAGE2_TAPS * 2];
    unsigned p1, p2;                          // next write position (0 .. taps-1)
    unsigned phase1, phase2;                  // inputs since the last output of each stage
} wspr_chain;

/// Design the filters (once, before any chain is used).
void wspr_dsp_init(void);

/// Delay of the chain from input to output, in input samples (group delay of both FIR stages).
double wspr_chain_delay_samples(void);

void wspr_chain_reset(wspr_chain *c);

/// Feed n input samples; input sample i has global index first_index + i (used for the fs/4 shift, so it must
/// continue across calls). Writes up to n / 128 + 1 outputs to out and returns how many.
size_t wspr_chain_process(wspr_chain *c, const float complex *in, size_t n, uint64_t first_index,
                          float complex *out);

#endif
