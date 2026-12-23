"""Draw the Stage 1 writeup figures from numbers already in this repo.

    python -m pip install -r docs/figures/requirements.txt
    python docs/figures/make_figures.py

Scores and costs are read from runs.md and docs/competition-notes.md. This
script is for the writeup only: the agent never imports it, and matplotlib is
not in the agent's requirements.txt.
"""

from __future__ import annotations

import re
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import FancyArrowPatch, FancyBboxPatch

OUT = Path(__file__).resolve().parent
ROOT = OUT.parent.parent
RUNS = (ROOT / "runs.md").read_text(encoding="utf-8")
NOTES = (ROOT / "docs" / "competition-notes.md").read_text(encoding="utf-8")

INK, GREY = "#1f2933", "#5f6b7a"
BLUE, ORANGE, YELLOW, GREEN = "#2f6db5", "#d9632a", "#f2c14e", "#3a8f6b"
PALE = "#eef3f9"

plt.rcParams.update({
    "font.family": "DejaVu Sans", "font.size": 13, "text.color": INK,
    "axes.edgecolor": GREY, "axes.labelcolor": INK, "xtick.color": INK,
    "ytick.color": INK, "axes.spines.top": False, "axes.spines.right": False,
    "hatch.linewidth": 1.1,
})


def rows_after(text: str, heading: str) -> list[list[str]]:
    """Cells of the first table after a heading, without its header rows."""
    lines = iter(text.split(heading, 1)[1].splitlines())
    table: list[str] = []
    for line in lines:
        if line.startswith("|"):
            table.append(line)
        elif table:
            break
    return [[c.strip().strip("*`") for c in line.strip("|").split("|")] for line in table[2:]]


def number(cell: str) -> float:
    return float(re.search(r"\d[\d,]*\.?\d*", cell).group().replace(",", ""))


def ledger(run_id: str) -> tuple[float, float]:
    """(cost, score) of one run in the main runs.md table."""
    row = next(r for r in rows_after(RUNS, "# Evaluation Run Log") if r[1] == run_id)
    return number(row[10]), number(row[9])


def save(fig, name: str) -> None:
    fig.savefig(OUT / name, dpi=150, facecolor="white", metadata={"Software": None})
    plt.close(fig)
    print("wrote", (OUT / name).relative_to(ROOT).as_posix())


# --- Figure 1 and cover: how the agent works --------------------------------

def box(ax, x, y, w, h, title, body, fill="white", edge=INK):
    ax.add_patch(FancyBboxPatch((x, y), w, h, boxstyle="round,pad=0,rounding_size=1.2",
                                facecolor=fill, edgecolor=edge, linewidth=2))
    ax.text(x + w / 2, y + h - 2.2, title, ha="center", va="top", size=15.5, weight="bold")
    ax.text(x + w / 2, y + h - 6.6, body, ha="center", va="top", size=13, linespacing=1.4)


def arrow(ax, start, end, both=False, linestyle="-"):
    ax.add_patch(FancyArrowPatch(start, end, arrowstyle="<|-|>" if both else "-|>",
                                 mutation_scale=18, linewidth=2, color=INK,
                                 linestyle=linestyle, shrinkA=0, shrinkB=0))


def canvas(width, height, ylim):
    fig = plt.figure(figsize=(width, height))
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set(xlim=(0, 100), ylim=(0, ylim))
    ax.axis("off")
    return fig, ax


def figure_1() -> None:
    fig, ax = canvas(10.5, 6.9, 66)
    ax.text(2, 62.5, "Figure 1. How the submitted agent works", size=18, weight="bold", va="center")
    box(ax, 2, 38, 29, 19, "Exam evaluator", "Sends the task.\nCollects and grades files.")
    box(ax, 40, 38, 27, 19, "Our agent",
        "One model, 86-word guide.\nUses tools in task container.\nReturns final summary.", PALE, BLUE)
    box(ax, 77, 38, 21, 19, "Gemini 4 Neon", "High effort.\nOnly host the agent\ncan reach.")
    box(ax, 2, 9, 29, 18, "Task container",
        "Runs commands and\nholds task files and\nsaved deliverables.", PALE, BLUE)
    box(ax, 40, 5.5, 44, 24.5, "Optional file check",
        "Skipped when time is running out\nor the run is cancelled.\n"
        "Checks new or changed files for emptiness.\nMay catch missing files named by full path.\n"
        "It does not know which files the task requires.\n"
        "Opens ZIP, JSON, CSV and TSV, not IFC.\nAt most one repair; inspection errors\nalone do not block the final reply.")
    arrow(ax, (31, 51), (40, 51))
    arrow(ax, (40, 44), (31, 44))
    arrow(ax, (67, 48), (77, 48), both=True)
    arrow(ax, (31, 22), (40, 41), both=True)
    arrow(ax, (16.5, 27), (16.5, 38))
    arrow(ax, (53.5, 38), (53.5, 30), both=True, linestyle="--")
    for x, y, label, ha, va in (
        (35.5, 52.1, "task", "center", "bottom"),
        (35.5, 42.8, "summary", "center", "top"),
        (72, 49.4, "ask and\nreply", "center", "bottom"),
        (33.5, 32.8, "run tools", "right", "center"),
        (18, 32.8, "files", "left", "center"),
        (55, 34, "optional check", "left", "center"),
    ):
        ax.text(x, y, label, ha=ha, va=va, size=11.5, color=GREY)
    ax.text(2, 3.4, "The loop repeats until the model stops asking for tools, or time runs low.",
            size=13, color=GREY, va="center")
    save(fig, "figure-1-agent.png")


def cover(tasks) -> None:
    fig, ax = canvas(12, 6.75, 56.25)
    ax.add_patch(plt.Rectangle((0, 0), 100, 56.25, color="#14263d"))
    ax.text(6, 48, "Almost right earns 0.4 at most", size=36, weight="bold", color="white", va="center")
    ax.text(6, 40.6, "An AI agent sits an all-or-nothing engineering exam.\n"
                     "0.4 is the cap in each scenario with a failed hard requirement.",
            size=17, color="#d5e0ee", va="center")
    left, width, base, height = 6, 88, 11, 24
    step = width / len(tasks)
    for i, t in enumerate(tasks):
        x = left + i * step
        for bottom, value, colour, hatch in (
            (0, t["score"], "#7fb2ec", ""), (t["score"], t["checks"] + t["quality"], YELLOW, ".."),
            (t["score"], t["unassigned"], "#c7ced6", "++"),
            (1 - t["gate"], t["gate"], ORANGE, "///"),
        ):
            if value > 0:
                ax.add_patch(plt.Rectangle((x, base + bottom * height), step * 0.76, value * height,
                                           facecolor=colour, edgecolor="#14263d", hatch=hatch))
    ax.text(6, 4.6, "12 practice tasks. Plain: earned. Dotted: checks or design quality. Grid: unassigned.\n"
                    "Striped: upper bound on points blocked by failed gates.",
            size=15, color="#d5e0ee", va="center")
    save(fig, "cover.png")


# --- Figure 2: where points are lost ----------------------------------------

def load_tasks() -> list[dict]:
    """Assign the gate upper bound first, then classify the remaining gap."""
    tasks = []
    for row in rows_after(RUNS, "## Twelve-task baseline"):
        if row[0] == "Mean":
            continue
        score, kind = float(row[3]), row[5]
        gate = {"gate": 0.6, "half-gate": 0.3}.get(kind, 0.0)
        rest = 1 - score - gate
        tasks.append(dict(name=row[2], score=score, passed=row[4], gate=gate,
                          checks=rest if kind == "gate" else 0.0,
                          quality=rest if kind == "quality" else 0.0,
                          unassigned=rest if kind == "half-gate" else 0.0))
    return tasks


def figure_2(tasks) -> None:
    fig, ax = plt.subplots(figsize=(10.5, 9.3))
    ys = range(len(tasks))
    left = [0.0] * len(tasks)
    parts = (("score", BLUE, "", "Points earned"),
             ("checks", YELLOW, "..", "Lost: failed checks"),
             ("quality", GREEN, "xx", "Lost: design quality"),
             ("gate", ORANGE, "///", "Blocked by failed gates (upper bound)"),
             ("unassigned", "#c7ced6", "++", "Remaining gap: unassigned"))
    for key, colour, hatch, label in parts:
        values = [t[key] for t in tasks]
        ax.barh(ys, values, left=left, height=0.72, color=colour, hatch=hatch, edgecolor="white", label=label)
        left = [a + b for a, b in zip(left, values)]
    for y, t in zip(ys, tasks):
        ax.text(0.012, y, f"{t['score']:.2f}", va="center", color="white", weight="bold", size=13)
        ax.text(1.015, y, t["passed"].replace("not recorded", "no record"), va="center", size=12.5)
    ax.text(1.015, -1.05, "Checks passed\nin every scenario", va="center", size=12.5, weight="bold")
    ax.axvline(0.4, color=INK, linestyle="--", linewidth=1.6)
    ax.text(0.41, -1.05, "0.4: maximum if a hard gate\nfails in every scenario",
            ha="left", va="center", size=12)
    ax.set_yticks(list(ys), [t["name"] for t in tasks])
    ax.set(xlim=(0, 1), ylim=(len(tasks) - 0.5, -1.5), xlabel="Share of the task's points")
    ax.tick_params(axis="y", length=0)
    fig.suptitle(f"Figure 2. Where points are lost: {len(tasks)} of 29 public tasks measured",
                 x=0.02, y=0.977, ha="left", size=18, weight="bold")
    fig.text(0.02, 0.913, "One run per task. Gemini 4 Neon in GitHub Copilot CLI,\nnot the submitted agent.", size=12.5, color=GREY, va="center")
    fig.legend(*ax.get_legend_handles_labels(), loc="lower center", ncol=2, frameon=False, fontsize=12.5)
    fig.add_artist(FancyBboxPatch((0.02, 0.105), 0.96, 0.045, boxstyle="round,pad=0,rounding_size=0.008",
                                  facecolor="none", edgecolor=GREY, linestyle="--", linewidth=1.6,
                                  transform=fig.transFigure))
    fig.text(0.5, 0.1275, f"{29 - len(tasks)} tasks that need an AI judge: not measured",
             ha="center", va="center", size=14, weight="bold")
    fig.subplots_adjust(left=0.385, right=0.83, top=0.88, bottom=0.235)
    save(fig, "figure-2-lost-points.png")


# --- Figure 3: score against cost -------------------------------------------

def figure_3() -> None:
    repeats = {r[0]: r for r in rows_after(RUNS, "### Four-task baseline: repeats and matching cost")}["Mean"]
    neon_task_means = (number(repeats[4]), number(repeats[2]))
    opus_section = RUNS.split("\n## W21-7: ", 1)[1].split("\n## ", 1)[0]
    opus_table = rows_after(opus_section, "T1D on Opus 5.5")
    opus_seeds = [[float(v) for v in r[1].split(",")] for r in opus_table if r[0] != "Mean"]
    per_seed = [sum(s) / len(s) for s in zip(*opus_seeds)]
    opus_mean = next(r for r in opus_table if r[0] == "Mean")
    cost_summary = next(line for line in opus_section.splitlines() if line.startswith("- **Cost and time:**"))
    opus = (number(cost_summary.split("$", 1)[1]), float(opus_mean[2]))
    opus_checklist = (ledger("W21-7-T1D")[0], float(opus_mean[4]))

    fig, (a, b) = plt.subplots(2, 1, figsize=(10.5, 13.2))

    a.errorbar(*opus, yerr=[[opus[1] - min(per_seed)], [max(per_seed) - opus[1]]],
               color=GREY, capsize=6, linewidth=1.6, zorder=1)
    changes = [
        (neon_task_means, "Neon control\n(mean of task means)", (-14, 0), "right", "o", BLUE, False),
        (ledger("W20-R2-DEVG"), "file-rule checker\n(zero triggers; zero paired gain)", (-20, -100),
         "right", "^", BLUE, True),
        (ledger("W19-B-T1D"), "planning checklist", (13, 0), "left", "^", BLUE, False),
        (ledger("W20-R4-CCEVG"), "separate checker (zero paired gain)", (13, 0), "left", "^", BLUE, False),
        (ledger("W18-C2"), "re-check own work (zero paired gain)", (13, 0), "left", "^", BLUE, False),
        (ledger("W19-C-Xhigh"), "more reasoning\n(one repeat, unpaired)", (0, -26), "center", "^", BLUE, False),
        (opus, "Opus, no change", (-13, 18), "right", "o", "white", False),
        (opus_checklist, f"Opus, planning checklist ({opus_checklist[1]:.3f})",
         (13, 4), "left", "^", "white", False),
    ]
    for (x, y), label, offset, ha, marker, face, leader in changes:
        a.scatter(x, y, s=130, marker=marker, facecolor=face, edgecolor=BLUE, linewidth=2, zorder=3)
        a.annotate(label, (x, y), offset, textcoords="offset points", ha=ha, va="center", size=13,
                   arrowprops=dict(arrowstyle="-", color=GREY, linewidth=0.8, shrinkB=7) if leader else None)
    a.annotate("bar: three repeats with\nthe same requested settings", (opus[0], max(per_seed)), (13, -8),
               textcoords="offset points", size=13, color=GREY, va="center")
    a.set_title("A. Our experiments: the same 4 tasks each time", loc="left", size=14.5, weight="bold")
    a.text(0.02, 0.03, "Practice runs in GitHub Copilot CLI. Neon and Opus were run separately.\n"
           "Circle: no change. Triangle: one change.\n"
           "Filled: Gemini 4 Neon. Open: Claude Opus 5.5.", transform=a.transAxes, size=12.5, va="bottom")
    a.set(xlim=(3, 12), ylim=(0.35, 0.72), ylabel="Mean score (axis starts at 0.35)", xlabel="Model cost per task at list price (USD)")

    offsets = {"Gemini 4 Neon": (0, 15, "center"), "Claude Opus 5.5": (-4, -16, "center"),
               "Gemini 4 Carbon": (8, 15, "center"), "Gemini 4 Hydrogen": (10, -10, "left"),
               "Gemini 4 Argon": (10, -12, "left"), "Gemini 3.8 Flash": (11, 0, "left"),
               "Gemini 3.1 Pro": (11, 0, "left"), "GLM 5.2": (-11, 0, "right"),
               "Gemma 4 26B": (11, 0, "left")}
    for row in rows_after(NOTES, "## 10. State of the art"):
        if row[0] not in offsets:
            continue
        score, cost = number(row[1]), number(row[1].split("$")[1])
        dx, dy, ha = offsets[row[0]]
        b.scatter(cost, score, s=130, marker="s", facecolor="#c7ced6", edgecolor=INK, linewidth=1.6, zorder=3)
        b.annotate(row[0].replace("Gemini 4 ", ""), (cost, score), (dx, dy), textcoords="offset points",
                   ha=ha, va="center", size=13)
    mean = {r[0]: r for r in rows_after(RUNS, "## Twelve-task baseline")}["Mean"]
    b.scatter(number(mean[6]), number(mean[3]), s=150, marker="o", color=BLUE, zorder=4)
    b.annotate("Ours: Neon practice\nruns, 12 tasks", (number(mean[6]), number(mean[3])), (0, 28),
               textcoords="offset points", ha="center", va="center", size=13, color=BLUE, weight="bold")
    canary = next(r for r in rows_after(RUNS, "# Evaluation Run Log") if r[1] == "W21-1")
    metered, estimated = number(canary[11]), number(canary[10])
    b.scatter(metered, number(canary[9]), s=330, marker="*", color=ORANGE, edgecolor=INK, zorder=4)
    b.annotate(f"Ours: live run stopped by our cap, 1 task\n${metered:.2f} metered (cached input at full price)\n"
               f"${estimated:.2f} estimated", (metered, number(canary[9])), (15, -5),
               textcoords="offset points", ha="left", va="center", size=13, color="#a8430f", weight="bold")
    b.set_title("B. The organizers' published results on 29 tasks, with ours for scale", loc="left", size=14.5, weight="bold")
    b.text(0.98, 0.03, "Squares: organizers' best result per model, three runs\nof each task, highest effort. Our two points cover\n"
           "other task sets, so they cannot be ranked here.", transform=b.transAxes, size=12.5, va="bottom", ha="right")
    b.set(xlim=(0, 20), ylim=(0, 1.08), ylabel="Mean score", xlabel="Model cost per task (USD; list price except star)")
    for ax in (a, b):
        ax.grid(color="#e3e8ee", zorder=0)
        ax.set_axisbelow(True)
    fig.suptitle("Figure 3. Score against cost: spending more did not reliably help",
                 x=0.02, y=0.97, ha="left", size=18, weight="bold")
    fig.subplots_adjust(left=0.09, right=0.975, top=0.915, bottom=0.05, hspace=0.24)
    save(fig, "figure-3-score-vs-cost.png")


if __name__ == "__main__":
    measured = load_tasks()
    figure_1()
    figure_2(measured)
    figure_3()
    cover(measured)
