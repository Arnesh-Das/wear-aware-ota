"""Shared matplotlib style: validated palette + chart chrome.

Palette and chrome follow the dataviz reference instance (validated with the skill's
six-checks script: lightness band PASS, chroma floor PASS, worst adjacent CVD dE 24.2
for the 4-slot set). Two slots (aqua, yellow) are sub-3:1 contrast on the light surface,
so every figure applies the RELIEF RULE: direct labels on marks/lines and a companion
CSV table for each figure.

Categorical slots are assigned to entities in FIXED order and never repainted:
policies always use the same slot in every figure (color follows the entity).
"""

from __future__ import annotations

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt

# ---- validated categorical slots (light mode) --------------------------------
SLOT_1_BLUE = "#2a78d6"
SLOT_2_AQUA = "#1baf7a"
SLOT_3_YELLOW = "#eda100"
SLOT_4_GREEN = "#008300"

# Fixed policy -> color mapping, used by EVERY figure that shows policies.
POLICY_COLORS = {
    "random": SLOT_1_BLUE,
    "percentage_staged": SLOT_2_AQUA,
    "age_ordered": SLOT_3_YELLOW,
    "health_ordered": SLOT_4_GREEN,
}

# ---- chart chrome & ink (light surface) ---------------------------------------
SURFACE = "#fcfcfb"
INK_PRIMARY = "#0b0b0b"
INK_SECONDARY = "#52514e"
INK_MUTED = "#898781"
GRIDLINE = "#e1e0d9"
BASELINE = "#c3c2b7"


def new_axes(figsize=(8.0, 4.5)):
    """A figure+axes with the shared chrome: recessive hairline grid, muted axis ink,
    baseline-only spines, surface background."""
    fig, ax = plt.subplots(figsize=figsize)
    fig.patch.set_facecolor(SURFACE)
    ax.set_facecolor(SURFACE)
    ax.grid(True, axis="y", color=GRIDLINE, linewidth=0.8, zorder=0)
    ax.set_axisbelow(True)
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color(BASELINE)
    ax.tick_params(colors=INK_MUTED, labelsize=9)
    for lbl in ax.get_xticklabels() + ax.get_yticklabels():
        lbl.set_color(INK_SECONDARY)
    return fig, ax


def style_titles(ax, title: str, xlabel: str, ylabel: str) -> None:
    ax.set_title(title, color=INK_PRIMARY, fontsize=11, loc="left", pad=12)
    ax.set_xlabel(xlabel, color=INK_SECONDARY, fontsize=9)
    ax.set_ylabel(ylabel, color=INK_SECONDARY, fontsize=9)


def clean_legend(ax, **kwargs) -> None:
    leg = ax.legend(frameon=False, fontsize=9, **kwargs)
    for t in leg.get_texts():
        t.set_color(INK_SECONDARY)
