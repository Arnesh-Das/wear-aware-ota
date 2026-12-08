/*
 * host_ota.h -- RUN_HOST_TELEMETRY mode: the OTA state machine fed by storage telemetry that
 * the host PC sends over the USB serial port (tools/storage_health_gate.py), for example the
 * laptop NVMe SSD's real SMART/health log.
 *
 * The board runs the gate and the OTA state machine. On ADMIT for measured telemetry the
 * update is written to the SAME drive the telemetry came from (the host does the storage
 * steps when the board tells it to). DEFER and ESCALATE write nothing. The deferral count
 * lives in NVS. A second target, the ESP32's own partition B, exercises the on-chip OTA
 * mechanics only.
 */
#pragma once

#include "telemetry.h"

#ifdef __cplusplus
extern "C" {
#endif

/* Serve host requests forever. Call after NVS, telemetry and the gate self-test are up. */
void host_ota_run(telemetry_ctx_t *telem);

#ifdef __cplusplus
}
#endif
