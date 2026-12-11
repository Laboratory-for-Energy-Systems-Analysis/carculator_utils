"""Battery-specific upstream electricity, independent of vehicle operation.

The bundled residual contains the complete remaining elementary-flow inventory.
Its characterized scores are used at runtime; exports carry those same flows.
Electricity is replaced at the first supplier on each upstream path, retaining
complete generator lifecycles and the documented special-electricity exceptions.
"""

import hashlib
import json
import warnings
from collections.abc import Mapping
from copy import copy
from functools import lru_cache

import numpy as np
import xarray as xr

from . import DATA_DIR
from .electricity import ElectricityDataWarning, select_electricity_mix
from .hydrogen_power import fill_hydrogen_power, load_hydrogen_power
from .inventory_electricity import annual_mix
from .photovoltaic import select_photovoltaic

VOLTAGES = ("HV", "MV", "LV")
STAGE_MIX = "battery electricity by stage"
TEMPORAL_STAGE_MIX = "temporal battery electricity by stage"
OVERRIDABLE_STAGES = ("extraction", "refining", "manufacturing", "mixed")


@lru_cache(maxsize=1)
def load_battery_supply():
    """Load and validate immutable offline battery resources."""
    folder = DATA_DIR / "battery_supply"
    with (folder / "metadata.json").open(encoding="utf-8") as stream:
        metadata = json.load(stream)
    path = folder / "inventories.npz"
    if metadata.get("schema") != 1 or not metadata.get("complete"):
        raise ValueError("Incomplete or unsupported battery supply resource.")
    if hashlib.sha256(path.read_bytes()).hexdigest() != metadata["resource_sha256"]:
        raise ValueError("Battery supply resource checksum mismatch.")
    for name, expected in metadata["iam_resource_hashes"].items():
        if (
            hashlib.sha256((DATA_DIR / "IAM" / name).read_bytes()).hexdigest()
            != expected
        ):
            raise ValueError(f"Battery supply and IAM resources differ: {name}.")
    arrays = {}
    with np.load(path, allow_pickle=False) as data:
        for key in data.files:
            values = data[key].copy()
            if not np.isfinite(values).all():
                raise ValueError(f"Nonfinite battery supply coefficients: {key}")
            values.setflags(write=False)
            arrays[key] = values
    backgrounds, chemistries = len(metadata["backgrounds"]), len(
        metadata["chemistries"]
    )
    if arrays["electricity"].shape != (backgrounds, 3, chemistries):
        raise ValueError("Battery electricity axes do not match the resource index.")
    if arrays["residual_inventory"].shape != (
        backgrounds,
        len(metadata["flows"]),
        chemistries,
    ):
        raise ValueError("Battery residual axes do not match the resource index.")
    for group, categories in metadata["categories"].items():
        if arrays["scores_" + group].shape != (
            backgrounds,
            len(categories),
            chemistries,
        ):
            raise ValueError(f"Battery impact axes do not match {group}.")
    return metadata, arrays


def _background_indices(records, scenario):
    indices = (
        [i for i, r in enumerate(records) if r["scenario"] == "static"]
        if scenario == "static"
        else [
            i
            for i, r in enumerate(records)
            if r["scenario"] == scenario
            or (r["scenario"] == "SSP2-NPi" and r["year"] <= 2020)
        ]
    )
    if not indices:
        raise ValueError(f"Missing battery background scenario: {scenario}")
    return sorted(indices, key=lambda i: records[i]["year"])


def select_background(metadata, values, scenario, year, horizon="hold"):
    """Interpolate source coefficients with the packaged IAM year convention."""
    if horizon not in {"hold", "error"}:
        raise ValueError("Battery background horizon must be 'hold' or 'error'.")
    records = metadata["backgrounds"]
    indices = _background_indices(records, scenario)
    years = np.array([records[i]["year"] for i in indices])
    if (
        scenario != "static"
        and horizon == "error"
        and not years[0] <= year <= years[-1]
    ):
        raise ValueError(
            f"Battery background year {year} exceeds {years[0]}--{years[-1]}."
        )
    upper = int(np.searchsorted(years, year, side="right"))
    if upper == 0:
        return values[indices[0]].copy()
    if upper == len(years):
        return values[indices[-1]].copy()
    lower = upper - 1
    weight = (year - years[lower]) / (years[upper] - years[lower])
    return values[indices[lower]] * (1 - weight) + values[indices[upper]] * weight


@lru_cache(maxsize=1)
def load_battery_stages():
    """Read reconciled stage intensities in delivered kWh per kg of battery."""
    metadata, arrays = load_battery_supply()
    resource = (DATA_DIR / "battery_supply/stages.json").read_bytes()
    stages = json.loads(resource)
    stages["resource_sha256"] = hashlib.sha256(resource).hexdigest()
    if (
        stages.get("schema") != 1
        or stages.get("battery_resource_sha256") != metadata["resource_sha256"]
        or sorted(stages["stages"]) != sorted((*OVERRIDABLE_STAGES, "other"))
    ):
        raise ValueError(
            "Battery stage electricity does not match the battery resource."
        )
    fields = ("scenario", "year", "database")
    source_index = {
        tuple(row[k] for k in fields): i
        for i, row in enumerate(metadata["backgrounds"])
    }
    records = stages["backgrounds"]
    identifiers = [tuple(row[k] for k in fields) for row in records]
    if (
        not identifiers
        or len(set(identifiers)) != len(identifiers)
        or any(ident not in source_index for ident in identifiers)
    ):
        raise ValueError("Invalid battery stage background index.")
    values = np.asarray(stages["electricity"], dtype=float)
    expected = (len(records), len(stages["stages"]), *arrays["electricity"].shape[1:])
    if values.shape != expected or not np.isfinite(values).all():
        raise ValueError("Invalid battery stage electricity coefficients.")
    totals = arrays["electricity"][[source_index[ident] for ident in identifiers]]
    if not np.allclose(values.sum(axis=1), totals, rtol=1e-8, atol=1e-10):
        raise ValueError("Battery stage electricity does not add up to total demand.")
    values.setflags(write=False)
    return stages, values


@lru_cache(maxsize=1)
def load_battery_stage_source():
    """Read the original supplier lifecycles of the separated electricity."""
    stages, electricity = load_battery_stages()
    metadata, _ = load_battery_supply()
    path = DATA_DIR / "battery_supply/stage_source.npz"
    expected = stages.get("source_inventory_sha256")
    if not expected or not path.exists():
        raise ValueError("Stage overrides need the source-grid battery inventory.")
    if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
        raise ValueError("Battery stage source inventory checksum mismatch.")
    with np.load(path, allow_pickle=False) as file:
        inventory = file["inventory"]
    shape = (*electricity.shape[:2], len(metadata["flows"]), electricity.shape[-1])
    if inventory.shape != shape or not np.isfinite(inventory).all():
        raise ValueError("Invalid original electricity inventories by battery stage.")
    inventory.setflags(write=False)
    return inventory


def _stage_options(configuration, key):
    values = configuration.get(key, {})
    if not isinstance(values, Mapping) or not set(values) <= set(OVERRIDABLE_STAGES):
        raise ValueError(
            f"'{key}' must map battery stages {OVERRIDABLE_STAGES} to mixes."
        )
    if any(value is None for value in values.values()):
        raise ValueError(f"'{key}' must supply a mix for every listed stage.")
    return values


def _check_stage_coverage(metadata, stages, scenario):
    records = metadata["backgrounds"]
    expected = {records[i]["database"] for i in _background_indices(records, scenario)}
    available = {record["database"] for record in stages["backgrounds"]}
    if not expected <= available:
        raise ValueError(
            f"Battery stage electricity is unavailable for scenario {scenario!r}. "
            "This scenario needs verified stage-resolved source inventories."
        )


def _select_origin(inv, origin):
    if not isinstance(origin, str) or not origin.strip() or origin == "source":
        raise ValueError("A battery electricity mix needs a country code.")
    try:
        generation, provenance = select_electricity_mix(inv.bs.electricity_mix, origin)
    except ValueError as exc:
        raise ValueError(f"Invalid battery origin {origin!r}: {exc}") from exc
    # The operational legacy loader can fall back to China for unknown regions.
    if provenance["country"] != {"UK": "GB", "NM": "NA"}.get(origin, origin):
        raise ValueError(f"Unsupported battery origin: {origin!r}")
    return generation, provenance


def _append_activities(inv, keys):
    old = len(inv.inputs)
    for key in keys:
        if key in inv.inputs:
            raise ValueError(f"Duplicate battery supply activity: {key}")
        inv.inputs[key] = len(inv.inputs)
    count = len(inv.inputs)
    matrix = np.zeros((inv.iterations, count, count, len(inv.scope["year"])))
    matrix[:, :old, :old] = inv.A
    diagonal = np.arange(old, count)
    matrix[:, diagonal, diagonal, :] = 1
    inv.A = matrix
    inv.rev_inputs = {value: key for key, value in inv.inputs.items()}
    values = np.zeros((inv.B.sizes["year"], inv.B.sizes["category"], count))
    values[:, :, :old] = inv.B.values
    labels = np.empty(count, dtype=object)
    labels[:] = list(inv.inputs)
    inv.B = xr.DataArray(
        values,
        dims=inv.B.dims,
        coords={
            "year": inv.B.year,
            "category": inv.B.category,
            "activity": labels,
        },
    )


def _losses(inv, origin):
    country = origin if origin in inv.bs.losses else "RER"
    if country != origin:
        warnings.warn(
            f"Battery electricity losses for {origin} use the legacy RER proxy.",
            ElectricityDataWarning,
            stacklevel=3,
        )
    losses = {v: float(inv.bs.losses[country][v]) for v in VOLTAGES}
    if not all(np.isfinite(v) and v >= 1 for v in losses.values()):
        raise ValueError(f"Invalid battery electricity loss multipliers for {country}.")
    return losses, country


def _fill_grid_infrastructure(inv, columns, losses):
    # Existing carculator delivery-network proxies, applied cumulatively by
    # voltage rather than applying low-voltage distribution to every demand.
    networks = [
        ("transmission network construction, electricity, high voltage", 6.58e-9, 0),
        ("transmission network construction, electricity, medium voltage", 1.86e-8, 1),
        ("distribution network construction, electricity, low voltage", 8.74e-8, 2),
    ]
    for name, amount, first in networks:
        (row,) = inv.find_input_indices((name,))
        for voltage in VOLTAGES[first:]:
            col = columns[voltage]
            inv.A[:, row, col, :] = -amount * losses[voltage]
    for voltage in VOLTAGES:
        amount = 5.4e-8 + (2.99e-9 if voltage != "HV" else 0)
        for name in ("market for sulfur hexafluoride, liquid", "Sulfur hexafluoride"):
            (row,) = inv.find_input_indices((name,))
            inv.A[:, row, columns[voltage], :] = -amount * losses[voltage]


def _grid(inv, stage, generation, provenance, metadata):
    """Prepare distinct generation, delivery and hydrogen supply for each grid."""
    origin = provenance["country"]
    suffix = f" [battery electricity: {origin}]"
    if stage != "default":
        suffix = f" [battery electricity: {origin}, {stage}]"
    technologies = generation.coords["variable"].values.tolist()
    losses, loss_country = _losses(inv, origin)
    mapping = inv.elec_map.copy()
    pv_configuration = {
        k.removeprefix("battery "): v
        for k, v in inv.background_configuration.items()
        if k.startswith("battery solar photovoltaic")
    }
    if (
        "solar photovoltaic" not in pv_configuration
        and "solar photovoltaic" in inv.background_configuration
    ):
        pv_configuration["solar photovoltaic"] = inv.background_configuration[
            "solar photovoltaic"
        ]
    mapping["Solar"], pv = select_photovoltaic(origin, pv_configuration, inv.inputs)
    markets = [
        (
            f"electricity supply for battery production, {v}"
            + ("" if stage == "default" else suffix),
            origin,
            "kilowatt hour",
            f"electricity, {name} voltage",
        )
        for v, name in zip(VOLTAGES, ("high", "medium", "low"))
    ]
    # TYNDP hydrogen loops must use their own grid, including electricity for PEM.
    hydrogen, pem = {}, None
    if any(t.startswith("Hydrogen ") for t in technologies):
        config = load_hydrogen_power()
        hydrogen = {
            f"Hydrogen {converter}, {fuel}": (
                f"electricity production, hydrogen {converter}, {fuel}, TYNDP proxy"
                + suffix,
                origin,
                "kilowatt hour",
                "electricity, high voltage",
            )
            for converter in config["converters"]
            for fuel in config["fuels"]
        }
        pem = (
            "hydrogen supply for electricity, PEM electrolysis" + suffix,
            origin,
            "kilogram",
            "hydrogen, gaseous, 30 bar",
        )
    return {
        "generation": generation,
        "technologies": technologies,
        "losses": losses,
        "mapping": mapping,
        "markets": markets,
        "hydrogen": hydrogen,
        "pem": pem,
        "activities": [*markets, *hydrogen.values(), *([pem] if pem else [])],
        "provenance": dict(
            provenance,
            **pv,
            origin=origin,
            boundary=metadata["boundary"],
            retained_electricity=metadata["retained_electricity"],
            loss_country=loss_country,
            loss_multipliers=losses,
            loss_source="legacy ecoinvent 3.6 cumulative voltage loss table",
            infrastructure_source="existing carculator voltage-network proxies",
            resource_sha256=metadata["resource_sha256"],
        ),
    }


def _connect_grid(inv, grid):
    columns = {v: inv.inputs[key] for v, key in zip(VOLTAGES, grid["markets"])}
    grid["columns"] = columns
    hydrogen, pem = grid["hydrogen"], grid["pem"]
    if hydrogen:
        proxy = copy(inv)
        proxy.inputs = inv.inputs.copy()
        proxy.inputs[
            (
                "electricity supply for fuel preparation",
                inv.vm.country,
                "kilowatt hour",
                "electricity, low voltage",
            )
        ] = columns["LV"]
        fill_hydrogen_power(proxy, hydrogen, pem)
        grid["mapping"].update(hydrogen)
    _fill_grid_infrastructure(inv, columns, grid["losses"])


def battery_calendar_mixes(inv, years, *, temporal=False, horizon="hold"):
    """Validate distinct cohort or calendar-year electricity for every grid."""
    config = inv.background_configuration
    ordinary_key = "custom battery electricity mix"
    temporal_key = "temporal custom battery electricity mix"
    default_mix = config.get(temporal_key if temporal else ordinary_key)
    if temporal and config.get(ordinary_key) is not None and default_mix is None:
        raise ValueError(
            f"Temporal impacts need an explicit '{temporal_key}' when battery "
            "manufacturing uses a custom mix."
        )
    ordinary = _stage_options(config, STAGE_MIX)
    calendar = _stage_options(config, TEMPORAL_STAGE_MIX)
    mixes = {"default": default_mix}
    for stage, share in ordinary.items():
        if temporal and not isinstance(share, str) and stage not in calendar:
            raise ValueError(
                f"Stage {stage!r} needs an explicit '{TEMPORAL_STAGE_MIX}' "
                "custom mix for temporal impacts."
            )
        mixes[stage] = (
            calendar.get(stage)
            if temporal
            else (None if isinstance(share, str) else share)
        )
    result = {}
    for stage, grid in inv.battery_grids.items():
        custom = mixes[stage]
        if isinstance(custom, xr.DataArray):
            if not temporal and "year" in custom.dims:
                custom = custom.rename(year="calendar_year")
            if set(custom.dims) == {"calendar_year", "technology"}:
                custom = custom.transpose("calendar_year", "technology")
        result[stage] = annual_mix(
            grid["generation"],
            np.asarray(years),
            grid["technologies"],
            custom,
            horizon_policy=horizon,
        )
    return result


def specialize_battery_supplies(inv):
    """Replace direct vehicle battery purchases with private battery grids."""
    origin = inv.vm.energy_storage.get("origin", "source")
    if not isinstance(origin, str) or not origin.strip():
        raise ValueError("Battery origin must be a country code or 'source'.")
    inv.battery_supply_rows = {}
    inv.battery_supply_originals = {}
    inv.battery_supply_indices = {}
    inv.battery_electricity_provenance = {"origin": origin}
    config = inv.background_configuration
    stage_options = _stage_options(config, STAGE_MIX)
    temporal_options = _stage_options(config, TEMPORAL_STAGE_MIX)
    if not set(temporal_options) <= set(stage_options):
        raise ValueError(
            f"'{TEMPORAL_STAGE_MIX}' needs matching stages in '{STAGE_MIX}'."
        )
    whole_battery_custom = any(
        config.get(key) is not None
        for key in (
            "custom battery electricity mix",
            "temporal custom battery electricity mix",
        )
    )
    if stage_options and whole_battery_custom:
        raise ValueError(
            "Use either a whole-battery custom electricity mix or stage overrides."
        )
    if origin == "source" and not stage_options:
        if whole_battery_custom:
            raise ValueError(
                "A custom battery electricity mix needs a country origin, not 'source'."
            )
        return
    metadata, arrays = load_battery_supply()
    group = f"{inv.method}_{inv.indicator}"
    if list(inv.impact_categories) != metadata["categories"][group]:
        raise ValueError("Battery and inventory impact-category indices differ.")
    vehicle_columns = [
        i
        for i, key in inv.rev_inputs.items()
        if key[0].startswith(inv.vm.vehicle_type + ", ")
    ]
    active = []
    for chemistry, label in zip(metadata["chemistries"], metadata["markets"]):
        old = inv.inputs[tuple(label)]
        source_rows = [
            old,
            *[
                row
                for row, original in getattr(
                    inv, "electricity_supply_originals", {}
                ).items()
                if original == old
            ],
        ]
        if np.any(inv.A[:, source_rows][:, :, vehicle_columns, :] != 0):
            active.append((chemistry, old, source_rows))
    if not active:
        return
    inv.battery_grids = {}
    inv.battery_inventory_overlay = None
    battery_scores = arrays["scores_" + group]
    if stage_options:
        stages, _ = load_battery_stages()
        _check_stage_coverage(metadata, stages, inv.scenario)
        source = load_battery_stage_source()
        # Stage-only inputs do not implicitly replace any other grid, even
        # when the model has an origin for the delivery of custom stage shares.
        retained = [
            i for i, stage in enumerate(stages["stages"]) if stage not in stage_options
        ]
        records = {
            record["database"]: i for i, record in enumerate(metadata["backgrounds"])
        }
        indices = [records[record["database"]] for record in stages["backgrounds"]]
        overlay = source[:, retained].sum(axis=1)
        inv.battery_inventory_overlay = (stages, overlay)
        battery_scores = battery_scores.copy()
        battery_scores[indices] += arrays["cf_" + group] @ overlay
        for stage in OVERRIDABLE_STAGES:
            if stage not in stage_options:
                continue
            share = stage_options[stage]
            region = (
                share
                if isinstance(share, str)
                else inv.vm.country if origin == "source" else origin
            )
            stage_generation, stage_provenance = _select_origin(inv, region)
            grid = _grid(inv, stage, stage_generation, stage_provenance, metadata)
            grid["provenance"].update(
                stage=stage,
                mix="country" if isinstance(share, str) else "custom",
                stage_classifier_sha256=stages["classifier_sha256"],
                stage_resource_sha256=stages["resource_sha256"],
                stage_source_inventory_sha256=stages["source_inventory_sha256"],
                stage_inventory_source=stages["source"],
            )
            inv.battery_grids[stage] = grid
    else:
        generation, provenance = _select_origin(inv, origin)
        origin = provenance["country"]
        inv.battery_grids["default"] = _grid(
            inv, "default", generation, provenance, metadata
        )
    mixes = battery_calendar_mixes(inv, inv.scope["year"])
    suffix = (
        " [battery electricity: stage overrides]"
        if stage_options
        else f" [battery electricity: {origin}]"
    )
    roots = [
        (
            inv.rev_inputs[old][0] + suffix,
            inv.rev_inputs[old][1] if stage_options else origin,
            *inv.rev_inputs[old][2:],
        )
        for _, old, _ in active
    ]
    _append_activities(
        inv,
        [
            *roots,
            *(key for grid in inv.battery_grids.values() for key in grid["activities"]),
        ],
    )
    for grid in inv.battery_grids.values():
        _connect_grid(inv, grid)
    # Preserve legacy single-grid introspection. In stage mode expose the
    # configured supplies through battery_grids, never through a default grid.
    if not stage_options:
        default = inv.battery_grids["default"]
        inv.battery_electricity_generation = default["generation"]
        inv.battery_electricity_losses = default["losses"]
        inv.battery_electricity_technologies = default["technologies"]
        inv.battery_electricity_mix = mixes["default"]
        inv.battery_electricity_map = default["mapping"]
        inv.battery_electricity_columns = default["columns"]
    inv.battery_hydrogen_activities = [
        key
        for grid in inv.battery_grids.values()
        for key in grid["activities"][len(VOLTAGES) :]
    ]
    if stage_options:
        inv.battery_electricity_provenance = {
            "origin": "source",
            "unspecified_stages": "original source suppliers",
            "stage_overrides": {
                stage: grid["provenance"] for stage, grid in inv.battery_grids.items()
            },
        }
    else:
        inv.battery_electricity_provenance = default["provenance"].copy()
    for (chemistry, old, source_rows), key in zip(active, roots):
        row = inv.inputs[key]
        inv.battery_supply_rows[row] = metadata["chemistries"].index(chemistry)
        inv.A[:, row, vehicle_columns, :] = inv.A[:, source_rows][
            :, :, vehicle_columns, :
        ].sum(axis=1)
        for source in source_rows:
            inv.A[:, source, vehicle_columns, :] = 0
        inv.battery_supply_originals[row] = old
        for col in vehicle_columns:
            inv.battery_supply_indices.setdefault(col, {})[old] = row
        for i, year in enumerate(inv.B.year.values):
            scores = select_background(metadata, battery_scores, inv.scenario, year)
            inv.B.values[i, :, row] = scores[:, inv.battery_supply_rows[row]]
    for i, year in enumerate(inv.scope["year"]):
        for sample in range(inv.iterations):
            set_battery_year(
                inv,
                inv.A[sample, :, :, i],
                year,
                grid_mixes={
                    stage: mix.isel(calendar_year=[i]) for stage, mix in mixes.items()
                },
            )
    inv.list_cat, inv.split_indices = inv.get_split_indices()


def set_battery_year(
    inv,
    matrix,
    year,
    background_horizon="hold",
    electricity_horizon="hold",
    custom_mix=None,
    *,
    grid_mixes=None,
):
    """Set battery manufacturing supplies in a private matrix for one event year."""
    if not getattr(inv, "battery_supply_rows", {}):
        return matrix
    metadata, arrays = load_battery_supply()
    grid_mixes = {"default": custom_mix} if grid_mixes is None else grid_mixes
    if "default" in inv.battery_grids:
        per_grid = {
            "default": select_background(
                metadata, arrays["electricity"], inv.scenario, year, background_horizon
            )
        }
    else:
        stage_metadata, stage_values = load_battery_stages()
        by_stage = select_background(
            stage_metadata, stage_values, inv.scenario, year, background_horizon
        )
        per_grid = {
            stage: by_stage[stage_metadata["stages"].index(stage)]
            for stage in inv.battery_grids
        }
    for stage, grid in inv.battery_grids.items():
        mix = annual_mix(
            grid["generation"],
            np.array([int(year)]),
            grid["technologies"],
            grid_mixes.get(stage),
            horizon_policy=electricity_horizon,
        ).values[0]
        generators = [inv.inputs[grid["mapping"][t]] for t in grid["technologies"]]
        for i, voltage in enumerate(VOLTAGES):
            col = grid["columns"][voltage]
            matrix[generators, col] = -mix * grid["losses"][voltage]
            for row, chemistry in inv.battery_supply_rows.items():
                matrix[col, row] = -per_grid[stage][i, chemistry]
    return matrix


def battery_export_exchanges(inv, year):
    """Return residual biosphere exchanges for each origin-specific battery."""
    if not getattr(inv, "battery_supply_rows", {}):
        return {}
    metadata, arrays = load_battery_supply()
    inventories = select_background(
        metadata, arrays["residual_inventory"], inv.scenario, year
    )
    if inv.battery_inventory_overlay is not None:
        stages, overlay = inv.battery_inventory_overlay
        inventories += select_background(stages, overlay, inv.scenario, year)
    return {
        inv.rev_inputs[row][0]: [
            {
                "name": flow[0],
                "categories": tuple(flow[1]),
                "unit": flow[2],
                "type": "biosphere",
                "database": "biosphere3",
                "amount": float(amount),
            }
            for flow, amount in zip(metadata["flows"], inventories[:, chemistry])
            if amount != 0
        ]
        for row, chemistry in inv.battery_supply_rows.items()
    }


def zero_characterized_battery_indicators():
    """Identify exact battery inventory indicators with zero supported factors.

    SimaPro has no standard elementary-flow representation for these summary
    indicators. The exporter may preserve them as audited process metadata only
    after checking every supported characterization factor is exactly zero.
    """
    metadata, arrays = load_battery_supply()
    labels = set()
    for i, flow in enumerate(metadata["flows"]):
        if tuple(flow[1]) != ("inventory indicator", "waste"):
            continue
        if flow[0] not in {"Hazardous waste disposed", "Non-hazardous waste disposed"}:
            continue
        if any(
            np.any(arrays["cf_" + group][:, i] != 0) for group in metadata["categories"]
        ):
            raise ValueError(
                f"Battery inventory indicator needs a reviewed SimaPro mapping: {flow[0]}."
            )
        labels.add((flow[0], tuple(flow[1]), flow[2]))
    return frozenset(labels)
