/*
 * health_score.c -- noisy-OR composite health score. See health_score.h.
 *
 * MUST stay numerically identical to simulator/src/health_score.py (both are checked
 * against health_score_vectors.json). Unlike the gate, this file is not on the
 * safety-critical path: it ranks and prioritises, it never vetoes.
 */
#include "health_score.h"

#include <string.h>

/* Weights follow docs/parameters.md: Very-High ~1.0, High ~0.7, Medium ~0.4, Low ~0.2.
 * nominal = "a healthy device reads about this"; limit = "treat as fully degraded".
 * Where lower is worse (application success rate) limit is deliberately below nominal. */
const health_signal_spec_t HEALTH_SCORE_DEFAULT_SPECS[HS_SIGNAL_COUNT] = {
    /* Weight 0 = logged, not scored. Host-side timing showed no measurable wear at 200,000
     * cycles (docs/wear_experiment.md, run 3). Re-enable only after NAND program time is
     * measured from the chip's BUSY bit with a paired thermal control. */
    [HS_PROG_LATENCY]     = { .weight = 0.00f, .nominal =  300.0f, .limit = 1200.0f },
    [HS_OTA_DURATION]     = { .weight = 0.40f, .nominal = 8000.0f, .limit = 30000.0f },
    [HS_APP_SUCCESS_RATE] = { .weight = 1.00f, .nominal =    1.0f, .limit =    0.50f },
    [HS_HEAP_FAILURES]    = { .weight = 0.70f, .nominal =    0.0f, .limit =   10.0f  },
    [HS_BOOT_TIME]        = { .weight = 0.40f, .nominal = 1500.0f, .limit = 8000.0f  },
    [HS_TEMPERATURE]      = { .weight = 0.40f, .nominal =   45.0f, .limit =   85.0f  },
    [HS_POWER_MA]         = { .weight = 0.40f, .nominal =  120.0f, .limit =  300.0f  },
    [HS_PACKET_LOSS]      = { .weight = 0.40f, .nominal =    0.01f,.limit =    0.30f },
    [HS_CPU_UTIL]         = { .weight = 0.25f, .nominal =    0.60f,.limit =    0.95f },
    [HS_RAM_UTIL]         = { .weight = 0.25f, .nominal =    0.70f,.limit =    0.95f },
    [HS_NET_LATENCY]      = { .weight = 0.20f, .nominal =  100.0f, .limit = 1000.0f  },
    [HS_STORAGE_LIFE_USED]= { .weight = 0.70f, .nominal =    0.0f, .limit =  100.0f  },
};

void health_observation_init(health_observation_t *obs)
{
    if (obs != NULL) {
        memset(obs, 0, sizeof(*obs));
    }
}

void health_observation_set(health_observation_t *obs, health_signal_t sig, float value)
{
    if (obs == NULL || sig < 0 || sig >= HS_SIGNAL_COUNT) {
        return;
    }
    obs->values[sig] = value;
    obs->valid[sig] = true;
}

float health_signal_risk(const health_signal_spec_t *spec, float value)
{
    if (spec == NULL) {
        return 0.0f;
    }
    float span = spec->limit - spec->nominal;
    if (span == 0.0f) {
        /* Degenerate spec: treat anything at or beyond nominal as fully degraded. */
        return (value >= spec->nominal) ? 1.0f : 0.0f;
    }
    float r = (value - spec->nominal) / span;   /* works for both signal directions */
    if (r < 0.0f) return 0.0f;
    if (r > 1.0f) return 1.0f;
    return r;
}

float health_score_compute(const health_observation_t *obs,
                           const health_signal_spec_t *specs)
{
    if (obs == NULL) {
        return 1.0f;
    }
    if (specs == NULL) {
        specs = HEALTH_SCORE_DEFAULT_SPECS;
    }

    /* Noisy-OR: accumulate the probability that NO signal indicates damage. */
    float survival = 1.0f;
    for (int i = 0; i < HS_SIGNAL_COUNT; ++i) {
        if (!obs->valid[i] || specs[i].weight <= 0.0f) {
            continue;   /* unmeasured or disabled -- contributes nothing */
        }
        float r = health_signal_risk(&specs[i], obs->values[i]);
        survival *= (1.0f - specs[i].weight * r);
    }

    /* H = 1 - R = 1 - (1 - survival) = survival. Kept explicit for readability. */
    float risk = 1.0f - survival;
    float h = 1.0f - risk;
    if (h < 0.0f) return 0.0f;
    if (h > 1.0f) return 1.0f;
    return h;
}
