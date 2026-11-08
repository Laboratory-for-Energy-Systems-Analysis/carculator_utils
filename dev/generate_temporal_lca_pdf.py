"""Generate the illustrated static-versus-temporal vehicle LCA brief.

Run with the four family repositories on ``PYTHONPATH``. The script executes
completed 2025 vehicle models, writes an auditable CSV/JSON result table, and
creates a three-page vector PDF using only calculated outputs.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import subprocess
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT = ROOT / "docs/_static/temporal_lca_illustrated.pdf"
SCENARIO = "SSP2-NPi"
COHORT_YEAR = 2025
COUNTRY = "CH"
STAGES = ("manufacturing", "use", "maintenance", "replacement", "end of life")
STAGE_COLORS = {
    "manufacturing": "#425C78",
    "use": "#2A9D8F",
    "maintenance": "#E9C46A",
    "replacement": "#F4A261",
    "end of life": "#C85C5C",
}
POWERTRAIN_COLORS = {"ICEV": "#6B7280", "BEV": "#168AAD", "FCEV": "#7B2CBF"}


@dataclass
class CaseResult:
    family: str
    vehicle: str
    size: str
    powertrain: str
    technology: str
    functional_unit: str
    static_score: float
    calendar_years: list[int]
    stage_scores: dict[str, list[float]]
    lifetime_km: float
    annual_km: float
    maintenance_years: float | None

    @property
    def temporal_score(self) -> float:
        return float(sum(sum(values) for values in self.stage_scores.values()))

    @property
    def temporal_index(self) -> float:
        return 100 * self.temporal_score / self.static_score

    @property
    def static_g(self) -> float:
        return 1000 * self.static_score


def completed_inventory(family: str):
    if family == "Passenger car":
        import carculator as module

        inputs = module.CarInputParameters()
        inputs.static()
        _, array = module.fill_xarray_from_input_parameters(
            inputs,
            scope={
                "size": ["Medium"],
                "powertrain": ["ICEV-p", "BEV", "FCEV"],
                "year": [COHORT_YEAR],
            },
        )
        model = module.CarModel(array)
        model.set_all()
        return module.InventoryCar(model, scenario=SCENARIO), {
            "ICEV-p": ("Petrol ICEV", "ICEV"),
            "BEV": ("Battery electric", "BEV"),
            "FCEV": ("Fuel-cell electric", "FCEV"),
        }
    if family == "Truck":
        import carculator_truck as module

        inputs = module.TruckInputParameters()
        inputs.static()
        _, array = module.fill_xarray_from_input_parameters(
            inputs,
            scope={
                "size": ["40t"],
                "powertrain": ["ICEV-d", "BEV", "FCEV"],
                "year": [COHORT_YEAR],
            },
        )
        model = module.TruckModel(array, cycle="Regional delivery")
        model.set_all()
        return module.InventoryTruck(model, scenario=SCENARIO), {
            "ICEV-d": ("Diesel ICEV", "ICEV"),
            "BEV": ("Battery electric", "BEV"),
            "FCEV": ("Fuel-cell electric", "FCEV"),
        }
    if family == "Bus":
        import carculator_bus as module

        inputs = module.BusInputParameters()
        inputs.static()
        _, array = module.fill_xarray_from_input_parameters(
            inputs,
            scope={
                "size": ["13m-city"],
                "powertrain": ["ICEV-d", "BEV-depot", "FCEV"],
                "year": [COHORT_YEAR],
            },
        )
        model = module.BusModel(array)
        model.set_all()
        return module.InventoryBus(model, scenario=SCENARIO), {
            "ICEV-d": ("Diesel ICEV", "ICEV"),
            "BEV-depot": ("Battery electric", "BEV"),
            "FCEV": ("Fuel-cell electric", "FCEV"),
        }
    if family == "Two-wheeler":
        import carculator_two_wheeler as module

        inputs = module.TwoWheelerInputParameters()
        inputs.static()
        _, array = module.fill_xarray_from_input_parameters(
            inputs,
            scope={
                "size": ["Motorcycle 11-35kW"],
                "powertrain": ["ICEV-p", "BEV"],
                "year": [COHORT_YEAR],
            },
        )
        model = module.TwoWheelerModel(array)
        model.set_all()
        return module.InventoryTwoWheeler(model, scenario=SCENARIO), {
            "ICEV-p": ("Petrol ICEV", "ICEV"),
            "BEV": ("Battery electric", "BEV"),
        }
    raise ValueError(f"Unknown vehicle family: {family}")


def calculate_family(family: str) -> list[CaseResult]:
    inventory, labels = completed_inventory(family)
    ordinary = (
        inventory.calculate_impacts()
        .sel(impact_category="climate change")
        .sum("impact")
        .isel(value=0, year=0, size=0)
    )
    temporal = (
        inventory.calculate_temporal_impacts(normalization="functional_unit")
        .sel(impact_category="climate change")
        .sum("impact")
        .isel(value=0, year=0, size=0)
    )
    schedule = inventory.lifecycle_schedule()
    results = []
    for powertrain, (label, technology) in labels.items():
        combined = f"{inventory.scope['size'][0]} - {powertrain}"
        selected = temporal.sel(powertrain=powertrain)
        maintenance = None
        if "maintenance" in schedule.service_component.values:
            value = schedule.service_interval_years.sel(
                service_component="maintenance", combined_dim=combined
            ).isel(value=0, year=0)
            maintenance_value = float(value)
            if np.isfinite(maintenance_value):
                maintenance = maintenance_value
        results.append(
            CaseResult(
                family=family,
                vehicle={
                    "Passenger car": "Medium car",
                    "Truck": "40 t regional truck",
                    "Bus": "13 m city bus",
                    "Two-wheeler": "11–35 kW motorcycle",
                }[family],
                size=inventory.scope["size"][0],
                powertrain=powertrain,
                technology=technology,
                functional_unit=inventory.func_unit,
                static_score=float(ordinary.sel(powertrain=powertrain)),
                calendar_years=[int(year) for year in selected.calendar_year.values],
                stage_scores={
                    stage: [
                        float(value)
                        for value in selected.sel(lifecycle_stage=stage).values
                    ]
                    for stage in STAGES
                },
                lifetime_km=float(
                    inventory.array.sel(
                        parameter="lifetime kilometers", combined_dim=combined
                    ).isel(value=0, year=0)
                ),
                annual_km=float(
                    inventory.array.sel(
                        parameter="kilometers per year", combined_dim=combined
                    ).isel(value=0, year=0)
                ),
                maintenance_years=maintenance,
            )
        )
    return results


def git_revision(path: Path) -> str:
    return subprocess.check_output(
        ["git", "rev-parse", "--short=12", "HEAD"], cwd=path, text=True
    ).strip()


def repository_revisions() -> dict[str, str]:
    parent = ROOT.parent
    return {
        name: git_revision(parent / name)
        for name in (
            "carculator_utils",
            "carculator",
            "carculator_truck",
            "carculator_bus",
            "carculator_two_wheeler",
        )
    }


def write_data(results: list[CaseResult], output: Path, revisions: dict[str, str]):
    csv_path = output.with_suffix(".csv")
    with csv_path.open("w", newline="") as stream:
        fields = (
            "family",
            "vehicle",
            "technology",
            "powertrain",
            "functional_unit",
            "static_kg_co2eq_per_fu",
            "temporal_kg_co2eq_per_fu",
            "temporal_index_static_100",
            "lifetime_km",
            "annual_km",
            "maintenance_interval_years",
        )
        writer = csv.DictWriter(stream, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        for case in results:
            writer.writerow(
                {
                    "family": case.family,
                    "vehicle": case.vehicle,
                    "technology": case.technology,
                    "powertrain": case.powertrain,
                    "functional_unit": case.functional_unit,
                    "static_kg_co2eq_per_fu": case.static_score,
                    "temporal_kg_co2eq_per_fu": case.temporal_score,
                    "temporal_index_static_100": case.temporal_index,
                    "lifetime_km": case.lifetime_km,
                    "annual_km": case.annual_km,
                    "maintenance_interval_years": case.maintenance_years,
                }
            )
    payload = {
        "generated": date.today().isoformat(),
        "scope": {
            "cohort_year": COHORT_YEAR,
            "country": COUNTRY,
            "scenario": SCENARIO,
            "method": "IPCC 2021 climate change, GWP100, excluding biogenic CO2",
            "comparison": (
                "ordinary lifetime-average calculate_impacts versus annual "
                "calculate_temporal_impacts, both per family functional unit"
            ),
        },
        "repository_revisions": revisions,
        "generator": {
            "path": str(Path(__file__).relative_to(ROOT)),
            "sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        },
        "cases": [
            {
                **case.__dict__,
                "temporal_score": case.temporal_score,
                "temporal_index": case.temporal_index,
            }
            for case in results
        ],
    }
    output.with_suffix(".json").write_text(json.dumps(payload, indent=2) + "\n")


def setup_matplotlib():
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    plt.rcParams.update(
        {
            "font.family": "DejaVu Sans",
            "font.size": 9,
            "axes.titlesize": 11,
            "axes.titleweight": "bold",
            "axes.spines.top": False,
            "axes.spines.right": False,
            "axes.edgecolor": "#94A3B8",
            "xtick.color": "#475569",
            "ytick.color": "#475569",
            "text.color": "#172033",
            "axes.labelcolor": "#334155",
            "pdf.fonttype": 42,
        }
    )
    return plt


def page_header(fig, title, subtitle, page):
    from matplotlib.lines import Line2D

    fig.text(0.055, 0.955, title, fontsize=21, fontweight="bold", va="top")
    fig.text(0.055, 0.915, subtitle, fontsize=9.5, color="#526176", va="top")
    fig.text(
        0.955,
        0.985,
        f"CARCULATOR · TEMPORAL LCA  |  {page}/3",
        fontsize=7.5,
        color="#64748B",
        ha="right",
        va="top",
        fontweight="bold",
    )
    fig.add_artist(
        Line2D(
            [0.055, 0.955],
            [0.895, 0.895],
            transform=fig.transFigure,
            color="#D5DEE8",
        )
    )


def page_footer(fig, revisions):
    revision = revisions["carculator_utils"][:8]
    fig.text(
        0.055,
        0.025,
        f"2025 cohort · Switzerland · {SCENARIO} · IPCC 2021 GWP100 · carculator_utils {revision}",
        fontsize=7,
        color="#64748B",
    )
    fig.text(
        0.955,
        0.025,
        "Static and temporal scores use identical vehicle parameters",
        fontsize=7,
        color="#64748B",
        ha="right",
    )


def summary_page(pdf, results, revisions, plt):
    from matplotlib.lines import Line2D
    from matplotlib.patches import FancyBboxPatch, Patch

    fig = plt.figure(figsize=(11.69, 8.27), facecolor="white")
    page_header(
        fig,
        "When lifecycle impacts occur matters",
        "Static LCIA collapses a vehicle lifetime into one score; temporal LCIA retains the calendar year of each event.",
        1,
    )
    grid = fig.add_gridspec(
        2,
        2,
        left=0.06,
        right=0.95,
        bottom=0.08,
        top=0.85,
        width_ratios=(1.9, 1),
        height_ratios=(1.35, 1),
        hspace=0.36,
        wspace=0.24,
    )
    ax = fig.add_subplot(grid[0, 0])
    x = np.arange(len(results))
    values = np.array([case.temporal_index for case in results])
    colors = [POWERTRAIN_COLORS[case.technology] for case in results]
    ax.bar(x, values, width=0.68, color=colors, alpha=0.92)
    ax.axhline(100, color="#172033", lw=1.1, ls=(0, (4, 3)), label="Static = 100")
    lower = min(97, float(values.min()) - 1.5)
    upper = max(103, float(values.max()) + 2.5)
    ax.set_ylim(lower, upper)
    ax.set_ylabel("Temporal total (static total = 100)")
    labels = [
        f"{case.family.replace('Passenger ', '')}\n{case.technology}"
        for case in results
    ]
    ax.set_xticks(x, labels, rotation=35, ha="right", fontsize=7.4)
    ax.grid(axis="y", alpha=0.18)
    ax.set_axisbelow(True)
    for position, value in zip(x, values):
        ax.text(
            position,
            value + (upper - lower) * 0.025,
            f"{value:.1f}\n({value - 100:+.1f}%)",
            ha="center",
            va="bottom",
            fontsize=6.8,
            fontweight="bold",
        )
    ax.set_title(
        "Dynamic total after annual backgrounds and electricity", loc="left", pad=10
    )
    ax.legend(
        handles=[
            Line2D([], [], color="#172033", ls="--", label="Static total"),
            *[
                Patch(color=color, label=name)
                for name, color in POWERTRAIN_COLORS.items()
            ],
        ],
        ncol=4,
        frameon=False,
        fontsize=7.5,
        loc="upper left",
    )

    note = fig.add_subplot(grid[0, 1])
    note.axis("off")
    box = FancyBboxPatch(
        (0, 0),
        1,
        1,
        boxstyle="round,pad=0.025,rounding_size=0.025",
        transform=note.transAxes,
        facecolor="#F3F7FA",
        edgecolor="#D7E1EA",
    )
    note.add_patch(box)
    note.text(
        0.07, 0.90, "How to read this page", fontsize=12, fontweight="bold", va="top"
    )
    note.text(
        0.07,
        0.80,
        "• Every case keeps its own functional unit.\n"
        "• Static is indexed to 100, so families remain comparable.\n"
        "• A value below 100 means later, cleaner backgrounds\n"
        "  reduce the lifetime total.\n"
        "• A value above 100 means annual timing raises it.\n\n"
        "Two-wheelers have no FCEV pathway in the model;\n"
        "the comparison therefore contains ICEV and BEV only.",
        fontsize=8.5,
        linespacing=1.5,
        va="top",
        color="#334155",
    )
    largest = max(results, key=lambda case: abs(case.temporal_index - 100))
    note.text(
        0.07,
        0.20,
        f"Largest change in this set\n{largest.family} · {largest.technology}\n"
        f"{largest.temporal_index - 100:+.1f}% versus static",
        fontsize=10,
        fontweight="bold",
        va="top",
        color=POWERTRAIN_COLORS[largest.technology],
    )

    timeline = fig.add_subplot(grid[1, :])
    timeline.set_xlim(-2.5, 19.5)
    timeline.set_ylim(-0.55, 2.7)
    timeline.axis("off")
    timeline.set_title("The event ledger behind each annual profile", loc="left", pad=8)
    y = 1.2
    timeline.annotate(
        "",
        xy=(19, y),
        xytext=(-2, y),
        arrowprops={"arrowstyle": "->", "color": "#718096", "lw": 1.2},
    )
    timeline.text(-2.2, y - 0.4, "relative year", fontsize=7, color="#64748B")
    for year in (-2, -1, 0, 5, 10, 15):
        timeline.plot([year, year], [y - 0.08, y + 0.08], color="#64748B", lw=1)
        timeline.text(
            year, y - 0.30, f"{year:+d}", ha="center", fontsize=7, color="#64748B"
        )
    timeline.barh(y + 0.58, 1, left=-2, height=0.28, color="#2F455C")
    timeline.barh(
        y + 0.58, 1, left=-1, height=0.28, color=STAGE_COLORS["manufacturing"]
    )
    timeline.text(
        -1.5,
        y + 0.98,
        "components",
        ha="center",
        fontsize=8,
        fontweight="bold",
    )
    timeline.text(
        -0.5,
        y + 0.98,
        "assembly",
        ha="center",
        fontsize=8,
        fontweight="bold",
    )
    timeline.barh(y, 16, left=0, height=0.18, color=STAGE_COLORS["use"], alpha=0.85)
    timeline.text(
        8,
        y + 0.25,
        "exact annual distance · fuel · electricity · emissions · road",
        ha="center",
        fontsize=8,
    )
    for year in range(0, 16, 2):
        timeline.scatter(
            year,
            y - 0.12,
            marker="|",
            s=70,
            color=STAGE_COLORS["maintenance"],
            linewidths=2,
        )
    timeline.text(5.7, y - 0.58, "maintenance thresholds", fontsize=8, color="#7A5B00")
    timeline.scatter(
        8,
        y + 0.42,
        marker="D",
        s=52,
        color=STAGE_COLORS["replacement"],
        edgecolor="white",
    )
    timeline.text(
        8, y + 0.72, "battery / fuel-cell replacement", ha="center", fontsize=8
    )
    timeline.scatter(17, y, marker="X", s=75, color=STAGE_COLORS["end of life"])
    timeline.text(17, y + 0.36, "EoL", ha="center", fontsize=8, fontweight="bold")
    timeline.text(
        0,
        -0.35,
        "Default shown: components in year -2, final assembly in year -1, and first use in cohort year 0. "
        "Final disposal is one year after last use; replacement dates are vehicle-specific.",
        fontsize=7.5,
        color="#526176",
    )
    page_footer(fig, revisions)
    pdf.savefig(fig, facecolor="white")
    plt.close(fig)


def timeline_panel(
    ax, case: CaseResult, shared_limit: float, show_cumulative_axis: bool
):
    years = np.asarray(case.calendar_years)
    relative = years - COHORT_YEAR
    edges = np.append(relative, relative[-1] + 1)
    positive = np.zeros(len(edges))
    negative = np.zeros(len(edges))
    annual_total = np.zeros(len(years))
    for stage in STAGES:
        values = 100 * np.asarray(case.stage_scores[stage]) / case.static_score
        annual_total += values
        extended = np.append(values, values[-1])
        positive_values = np.where(extended >= 0, extended, 0)
        negative_values = np.where(extended < 0, extended, 0)
        ax.fill_between(
            edges,
            positive,
            positive + positive_values,
            step="post",
            color=STAGE_COLORS[stage],
            label=stage,
            linewidth=0.25,
            edgecolor="white",
        )
        ax.fill_between(
            edges,
            negative,
            negative + negative_values,
            step="post",
            color=STAGE_COLORS[stage],
            linewidth=0.25,
            edgecolor="white",
        )
        positive += positive_values
        negative += negative_values
    ax.axhline(0, color="#64748B", lw=0.7)
    ax.set_ylim(-shared_limit * 0.12, shared_limit)
    ax.set_xlim(edges[0], edges[-1])
    ax.grid(axis="y", alpha=0.15)
    ax.set_axisbelow(True)
    ax.set_title(
        f"{case.family.replace('Passenger ', '')} · {case.technology}  ·  temporal {case.temporal_index:.1f}",
        loc="left",
        color=POWERTRAIN_COLORS[case.technology],
        pad=5,
    )
    interval = (
        f"service {case.maintenance_years:g} y"
        if case.maintenance_years
        else "no year service interval"
    )
    ax.text(
        0.98,
        0.93,
        f"static {case.static_g:.1f} g CO₂-eq/{case.functional_unit}\n"
        f"{case.annual_km / 1000:.1f}k km/y · {interval}",
        transform=ax.transAxes,
        ha="right",
        va="top",
        fontsize=6.8,
        color="#526176",
    )
    ax.set_xlabel("calendar interval relative to cohort", fontsize=7.5)
    ax.set_ylabel("annual impact (% of static total)", fontsize=7.5)
    ax.tick_params(labelsize=7)
    tick_step = 5
    ax.set_xticks(
        np.unique(
            np.concatenate(
                ([-1, 0], np.arange(tick_step, int(edges[-1]) + 1, tick_step))
            )
        )
    )

    cumulative = np.insert(np.cumsum(annual_total), 0, 0)
    cumulative_axis = ax.twinx()
    cumulative_axis.step(
        edges,
        cumulative,
        where="post",
        color="#172033",
        linewidth=1.25,
        label="cumulative impact",
        zorder=8,
    )
    cumulative_axis.axhline(
        100, color="#172033", linewidth=0.65, linestyle=(0, (3, 3)), alpha=0.45
    )
    cumulative_axis.set_ylim(
        min(-5, float(cumulative.min()) * 1.08),
        max(105, float(cumulative.max()) * 1.08),
    )
    if show_cumulative_axis:
        cumulative_axis.set_yticks((0, 50, 100))
        cumulative_axis.set_ylabel("cumulative (% of static)", fontsize=7.1)
        cumulative_axis.tick_params(axis="y", labelsize=6.7, colors="#172033")
        cumulative_axis.spines["right"].set_color("#94A3B8")
    else:
        cumulative_axis.set_yticks(())
        cumulative_axis.spines["right"].set_visible(False)
    cumulative_axis.spines["top"].set_visible(False)


def shared_timeline_limit(cases: list[CaseResult]) -> float:
    maximum = 0.0
    for case in cases:
        values = np.array([case.stage_scores[stage] for stage in STAGES])
        positive = np.where(values > 0, values, 0).sum(axis=0)
        maximum = max(maximum, float((100 * positive / case.static_score).max()))
    return max(5, maximum * 1.12)


def family_page(pdf, cases, title, subtitle, page, revisions, plt, empty_note=None):
    from matplotlib.lines import Line2D
    from matplotlib.patches import Patch, FancyBboxPatch

    fig = plt.figure(figsize=(11.69, 8.27), facecolor="white")
    page_header(fig, title, subtitle, page)
    grid = fig.add_gridspec(
        2,
        3,
        left=0.065,
        right=0.955,
        bottom=0.10,
        top=0.79,
        hspace=0.38,
        wspace=0.24,
    )
    limit = shared_timeline_limit(cases)
    axes = grid.subplots().flat
    for index, (ax, case) in enumerate(zip(axes, cases)):
        show_cumulative_axis = index % 3 == 2 or index == len(cases) - 1
        timeline_panel(ax, case, limit, show_cumulative_axis)
    if empty_note is not None and len(cases) < 6:
        ax = axes[len(cases)]
        ax.axis("off")
        box = FancyBboxPatch(
            (0.02, 0.05),
            0.96,
            0.9,
            boxstyle="round,pad=0.025",
            transform=ax.transAxes,
            facecolor="#F6F2FA",
            edgecolor="#DDD0E8",
        )
        ax.add_patch(box)
        ax.text(
            0.08,
            0.84,
            "Why no FCEV here?",
            fontsize=12,
            fontweight="bold",
            color=POWERTRAIN_COLORS["FCEV"],
            va="top",
        )
        ax.text(
            0.08,
            0.70,
            empty_note,
            fontsize=8.5,
            color="#3D3350",
            va="top",
            linespacing=1.45,
        )
    handles = [Patch(color=STAGE_COLORS[stage], label=stage) for stage in STAGES]
    handles.append(
        Line2D(
            [],
            [],
            color="#172033",
            linewidth=1.25,
            label="cumulative (right axis)",
        )
    )
    fig.legend(
        handles=handles,
        ncol=6,
        frameon=False,
        loc="upper center",
        bbox_to_anchor=(0.5, 0.865),
        fontsize=8,
    )
    page_footer(fig, revisions)
    pdf.savefig(fig, facecolor="white")
    plt.close(fig)


def build_pdf(results: list[CaseResult], output: Path, revisions: dict[str, str]):
    plt = setup_matplotlib()
    from matplotlib.backends.backend_pdf import PdfPages

    metadata = {
        "Title": "Temporalised versus static vehicle LCA",
        "Author": "carculator",
        "Subject": "2025 SSP2-NPi climate impacts across vehicle families",
        "Keywords": "LCA, temporal, car, truck, bus, two-wheeler, ICEV, BEV, FCEV",
    }
    with PdfPages(output, metadata=metadata) as pdf:
        summary_page(pdf, results, revisions, plt)
        car_truck = [
            case for case in results if case.family in {"Passenger car", "Truck"}
        ]
        family_page(
            pdf,
            car_truck,
            "Cars and trucks: lifecycle impacts through time",
            "Step areas show annual lifecycle stages; the dark line accumulates them against each case’s static lifetime score.",
            2,
            revisions,
            plt,
        )
        bus_two = [case for case in results if case.family in {"Bus", "Two-wheeler"}]
        family_page(
            pdf,
            bus_two,
            "Buses and two-wheelers: impacts through time",
            "Step areas retain annual events; the right-hand axis shows cumulative impact through each vehicle lifetime.",
            3,
            revisions,
            plt,
            empty_note=(
                "carculator_two_wheeler currently models\n"
                "human, petrol and battery-electric pathways.\n\n"
                "It has no hydrogen tank, fuel-cell stack or\n"
                "FCEV inventory, so inventing a third profile\n"
                "would be misleading."
            ),
        )


def validate(results: list[CaseResult]):
    if len(results) != 11:
        raise ValueError(f"Expected 11 vehicle cases, got {len(results)}")
    for case in results:
        if not np.isfinite(case.static_score) or case.static_score <= 0:
            raise ValueError(
                f"Invalid static score for {case.family}/{case.powertrain}"
            )
        if not np.isfinite(case.temporal_score) or case.temporal_score <= 0:
            raise ValueError(
                f"Invalid temporal score for {case.family}/{case.powertrain}"
            )
        if len(case.calendar_years) != len(case.stage_scores[STAGES[0]]):
            raise ValueError(
                f"Calendar alignment failed for {case.family}/{case.powertrain}"
            )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    results = []
    for family in ("Passenger car", "Truck", "Bus", "Two-wheeler"):
        results.extend(calculate_family(family))
    validate(results)
    revisions = repository_revisions()
    write_data(results, args.output, revisions)
    build_pdf(results, args.output, revisions)
    print(
        json.dumps(
            {
                "pdf": str(args.output),
                "pages": 3,
                "cases": len(results),
                "indices": {
                    f"{case.family}/{case.powertrain}": round(case.temporal_index, 3)
                    for case in results
                },
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
