// SPDX-License-Identifier: GPL-3.0-or-later
//
// CW skimmer bank: one skimmer-for-linux engine per band, each on its own thread, fed with the band's 192 kHz DDC
// stream. Spots that pass the engine's RBN policy (CQ only, strict callsign score, repeated readings, look-alike
// rules) are printed to stdout as JSON lines {"cw":{...}} and, if enabled, broadcast on a CW-Skimmer-style telnet
// server for the RBN Aggregator or a logger.
#ifndef SATURN_WSPR_CW_H
#define SATURN_WSPR_CW_H

#include <complex.h>
#include <stddef.h>
#include <stdint.h>

typedef struct cw_bank cw_bank;

typedef struct cw_options {
    const char *dict_path;     // MASTER.SCP, NULL = none
    const char *spotter;       // the receiving station's call, for the telnet feed ("CALL-#")
    unsigned telnet_port;      // 0 = no telnet feed
} cw_options;

/// Create the bank (and the telnet server if asked). Returns NULL and prints why on failure.
cw_bank *cw_bank_new(const cw_options *opt);

/// Add a band: the DDC stream is centred on ddc_hz at rate_hz. At 192 kHz a CW stage moves cw_centre_hz to DC and
/// decimates to 96 kHz (+-40 kHz decoded around cw_centre_hz); at lower rates the stream is decoded whole.
/// Returns the band's index or -1.
int cw_bank_add_band(cw_bank *bank, const char *name, double ddc_hz, double cw_centre_hz, double rate_hz);

/// Start the decoder threads (after every band was added).
int cw_bank_start(cw_bank *bank);

/// Hand n samples of a band to its decoder thread (copied; never blocks). If a decoder falls more than 30 s
/// behind, blocks are dropped and the engine is told about the gap.
void cw_bank_feed(cw_bank *bank, int band, const float complex *iq, size_t n);

/// Decoded stations currently tracked for a band, and blocks dropped so far (all bands).
unsigned cw_bank_stations(cw_bank *bank, int band);
uint64_t cw_bank_dropped(cw_bank *bank);

/// Number of telnet clients connected (0 without a feed).
unsigned cw_bank_telnet_clients(cw_bank *bank);

void cw_bank_free(cw_bank *bank);

#endif
