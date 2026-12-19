// SPDX-License-Identifier: GPL-3.0-or-later
//
// NCDXF/IARU beacon monitor: the 18 beacons share 14.100, 18.110, 21.150, 24.930 and 28.200 MHz in 10 s slots on a
// fixed UTC schedule (callsign at 22 WPM, then four 1 s dashes at 100 W, 10 W, 1 W and 0.1 W), so which beacon is
// on the air is known from the clock alone. For each beacon frequency inside a wide (192 kHz) DDC stream, the monitor
// brings +-750 Hz around it down to 1500 Hz and, at the end of every slot, prints the signal's envelope:
//
//   {"bcn":{"band":"20m","freq_hz":14100000,"t":1797300000,"df":-12.0,"dt":0.02,"env":[-40,-38,...,12,...]}}
//
// t is the UTC slot start, df the frequency of the strongest carrier within +-300 Hz, env its SNR in dB (2500 Hz
// noise bandwidth, like WSPR) every dt seconds from the slot start, -40 = nothing. The service names the beacon from
// the schedule and reads the dashes from the envelope.
#ifndef SATURN_WSPR_NCDXF_H
#define SATURN_WSPR_NCDXF_H

#include <complex.h>
#include <stddef.h>

#define NCDXF_RATE 1500
#define NCDXF_SLOT_SECONDS 10
#define NCDXF_T1 95
#define NCDXF_T2 127

typedef struct ncdxf_mon {
    char band[16];
    double freq_hz;
    double complex rot, step;              // mixer: the beacon frequency to DC
    float complex h1[NCDXF_T1 * 2], h2[NCDXF_T2 * 2];
    unsigned p1, p2, ph1, ph2;
    float complex *slot;                   // NCDXF_RATE * NCDXF_SLOT_SECONDS samples
    int count;
    long long slot_id;                     // UTC time / 10 of the slot being filled, -1 = none
} ncdxf_mon;

/// Prepare a monitor for a beacon offset_hz from the DDC centre of a stream at in_rate. Returns -1 if out of range.
int ncdxf_init(ncdxf_mon *m, const char *band, double freq_hz, double offset_hz, double in_rate);

/// Feed n samples; t0 is the UTC time of in[0] (seconds), in_rate the sample rate.
void ncdxf_process(ncdxf_mon *m, const float complex *in, size_t n, double t0, double in_rate);

void ncdxf_free(ncdxf_mon *m);

#endif
