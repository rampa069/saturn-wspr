// SPDX-License-Identifier: GPL-3.0-or-later
//
// Replaces the skimmer engine's TCI client (third_party/skimmer/engine/tci_client.c, not vendored). saturn-wspr feeds
// the engine IQ straight from libsaturn through the offline entry points (skim_pipeline_start_offline,
// skim_pipeline_feed), so the network client, its libwebsockets dependency and the radio control it offers (tune,
// panadapter spots) are not needed. These definitions satisfy the references in pipeline.c and spot_out.c; the live
// TCI path fails cleanly if it is ever reached.
#include "tci_client.h"

#include <gio/gio.h>

gboolean skim_tci_endpoint_parse(const char *s, SkimTciEndpoint *out)
{
    (void)s;
    (void)out;
    return FALSE;
}

char *skim_tci_endpoint_to_string(const SkimTciEndpoint *ep)
{
    (void)ep;
    return NULL;
}

char *skim_tci_default_socket_path(void) { return NULL; }

SkimTciClient *skim_tci_client_new(const char *server)
{
    (void)server;
    return NULL;
}

SkimTciClient *skim_tci_client_new_order(const char *const *servers)
{
    (void)servers;
    return NULL;
}

void skim_tci_client_free(SkimTciClient *c) { (void)c; }

void skim_tci_client_set_iq_cb(SkimTciClient *c, SkimTciIqCb cb, gpointer user_data)
{
    (void)c;
    (void)cb;
    (void)user_data;
}

void skim_tci_client_set_vfo_cb(SkimTciClient *c, SkimTciVfoCb cb, gpointer user_data)
{
    (void)c;
    (void)cb;
    (void)user_data;
}

void skim_tci_client_set_tx_cb(SkimTciClient *c, SkimTciTxCb cb, gpointer user_data)
{
    (void)c;
    (void)cb;
    (void)user_data;
}

void skim_tci_client_set_closed_cb(SkimTciClient *c, SkimTciClosedCb cb, gpointer user_data)
{
    (void)c;
    (void)cb;
    (void)user_data;
}

gboolean skim_tci_client_start(SkimTciClient *c, guint iq_samplerate, GError **error)
{
    (void)c;
    (void)iq_samplerate;
    g_set_error_literal(error, G_IO_ERROR, G_IO_ERROR_NOT_SUPPORTED,
                        "TCI is not built into saturn-wspr (IQ comes from libsaturn)");
    return FALSE;
}

void skim_tci_client_stop(SkimTciClient *c) { (void)c; }
const char *skim_tci_client_endpoint(SkimTciClient *c) { (void)c; return NULL; }
double skim_tci_client_center_hz(SkimTciClient *c) { (void)c; return 0; }
double skim_tci_client_vfo_hz(SkimTciClient *c) { (void)c; return 0; }
guint skim_tci_client_iq_rate(SkimTciClient *c) { (void)c; return 0; }
const char *skim_tci_client_device(SkimTciClient *c) { (void)c; return NULL; }
const char *skim_tci_client_protocol(SkimTciClient *c) { (void)c; return NULL; }
int skim_tci_client_stamp_layout(SkimTciClient *c) { (void)c; return -2; }
guint64 skim_tci_client_lost_blocks(SkimTciClient *c) { (void)c; return 0; }

void skim_tci_client_spot(SkimTciClient *c, const char *call, const char *mode, double freq_hz, guint32 argb,
                          const char *text)
{
    (void)c;
    (void)call;
    (void)mode;
    (void)freq_hz;
    (void)argb;
    (void)text;
}

void skim_tci_client_spot_delete(SkimTciClient *c, const char *call)
{
    (void)c;
    (void)call;
}

void skim_tci_client_tune(SkimTciClient *c, double freq_hz)
{
    (void)c;
    (void)freq_hz;
}

void skim_tci_client_spot_clicked(SkimTciClient *c, const char *call, double freq_hz)
{
    (void)c;
    (void)call;
    (void)freq_hz;
}
