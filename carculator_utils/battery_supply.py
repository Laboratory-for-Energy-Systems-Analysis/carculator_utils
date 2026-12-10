"""Battery-specific upstream electricity, independent of vehicle operation.

The bundled residual contains the complete remaining elementary-flow inventory.
Its characterized scores are used at runtime; exports carry those same flows.
Electricity is replaced at the first supplier on each upstream path, retaining
complete generator lifecycles and the documented special-electricity exceptions.
"""

import hashlib
import json
import warnings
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


def select_background(metadata, values, scenario, year, horizon="hold"):
    """Interpolate source coefficients with the packaged IAM year convention."""
    if horizon not in {"hold", "error"}:
        raise ValueError("Battery background horizon must be 'hold' or 'error'.")
    records = metadata["backgrounds"]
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
    indices.sort(key=lambda i: records[i]["year"])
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


def _fill_grid_infrastructure(inv):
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
            col = inv.battery_electricity_columns[voltage]
            inv.A[:, row, col, :] = -amount * inv.battery_electricity_losses[voltage]
    for voltage in VOLTAGES:
        amount = 5.4e-8 + (2.99e-9 if voltage != "HV" else 0)
        for name in ("market for sulfur hexafluoride, liquid", "Sulfur hexafluoride"):
            (row,) = inv.find_input_indices((name,))
            inv.A[:, row, inv.battery_electricity_columns[voltage], :] = (
                -amount * inv.battery_electricity_losses[voltage]
            )


def specialize_battery_supplies(inv):
    """Replace only direct vehicle battery purchases with origin-specific LCI."""
    origin = inv.vm.energy_storage.get("origin", "CN")
    if not isinstance(origin, str) or not origin.strip():
        raise ValueError("Battery origin must be a country code or 'source'.")
    inv.battery_supply_rows = {}
    inv.battery_supply_originals = {}
    inv.battery_supply_indices = {}
    inv.battery_electricity_provenance = {"origin": origin}
    if origin == "source":
        if (
            inv.background_configuration.get("custom battery electricity mix")
            is not None
        ):
            raise ValueError(
                "A custom battery electricity mix needs a country origin, not 'source'."
            )
        return
    generation, provenance = select_electricity_mix(inv.bs.electricity_mix, origin)
    # select_electricity_mix retains a silent legacy fallback for operational
    # reproduction. A battery origin must always resolve explicitly.
    if provenance["country"] not in {
        origin,
        {"UK": "GB", "NM": "NA"}.get(origin, origin),
    }:
        raise ValueError(f"Unsupported battery origin: {origin!r}")
    origin = provenance["country"]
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
    losses, loss_country = _losses(inv, origin)
    inv.battery_electricity_generation = generation
    inv.battery_electricity_losses = losses
    inv.battery_electricity_technologies = generation.coords["variable"].values.tolist()
    custom = inv.background_configuration.get("custom battery electricity mix")
    if isinstance(custom, xr.DataArray):
        custom = (
            custom.rename(year="calendar_year") if "year" in custom.dims else custom
        )
    inv.battery_electricity_mix = annual_mix(
        generation,
        np.asarray(inv.scope["year"]),
        inv.battery_electricity_technologies,
        custom,
    )
    inv.battery_electricity_map = inv.elec_map.copy()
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
    inv.battery_electricity_map["Solar"], pv = select_photovoltaic(
        origin, pv_configuration, inv.inputs
    )
    suffix = f" [battery electricity: {origin}]"
    roots = [
        (inv.rev_inputs[old][0] + suffix, origin, *inv.rev_inputs[old][2:])
        for _, old, _ in active
    ]
    markets = [
        (
            f"electricity supply for battery production, {v}",
            origin,
            "kilowatt hour",
            f"electricity, {name} voltage",
        )
        for v, name in zip(VOLTAGES, ("high", "medium", "low"))
    ]
    # Build independent TYNDP hydrogen proxies even when operational electricity
    # uses a custom mix and therefore has no hydrogen-generation foreground.
    hydrogen_mapping, pem = {}, None
    if any(t.startswith("Hydrogen ") for t in inv.battery_electricity_technologies):
        config = load_hydrogen_power()
        hydrogen_mapping = {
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
    hydrogen_keys = [*hydrogen_mapping.values(), *([pem] if pem is not None else [])]
    _append_activities(inv, [*roots, *markets, *hydrogen_keys])
    inv.battery_electricity_columns = {
        v: inv.inputs[key] for v, key in zip(VOLTAGES, markets)
    }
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
            scores = select_background(
                metadata, arrays["scores_" + group], inv.scenario, year
            )
            inv.B.values[i, :, row] = scores[:, inv.battery_supply_rows[row]]
    if hydrogen_mapping:
        proxy = copy(inv)
        proxy.inputs = inv.inputs.copy()
        proxy.inputs[
            (
                "electricity supply for fuel preparation",
                inv.vm.country,
                "kilowatt hour",
                "electricity, low voltage",
            )
        ] = inv.battery_electricity_columns["LV"]
        fill_hydrogen_power(proxy, hydrogen_mapping, pem)
        inv.battery_electricity_map.update(hydrogen_mapping)
    inv.battery_hydrogen_activities = hydrogen_keys
    _fill_grid_infrastructure(inv)
    inv.battery_electricity_provenance = dict(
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
    )
    for i, year in enumerate(inv.scope["year"]):
        for sample in range(inv.iterations):
            set_battery_year(
                inv,
                inv.A[sample, :, :, i],
                year,
                custom_mix=inv.battery_electricity_mix.isel(calendar_year=[i]),
            )
    inv.list_cat, inv.split_indices = inv.get_split_indices()


def set_battery_year(
    inv,
    matrix,
    year,
    background_horizon="hold",
    electricity_horizon="hold",
    custom_mix=None,
):
    """Set battery manufacturing supplies in a private matrix for one event year."""
    if not getattr(inv, "battery_supply_rows", {}):
        return matrix
    metadata, arrays = load_battery_supply()
    quantities = select_background(
        metadata, arrays["electricity"], inv.scenario, year, background_horizon
    )
    mix = annual_mix(
        inv.battery_electricity_generation,
        np.array([int(year)]),
        inv.battery_electricity_technologies,
        custom_mix,
        horizon_policy=electricity_horizon,
    ).values[0]
    generators = [
        inv.inputs[inv.battery_electricity_map[t]]
        for t in inv.battery_electricity_technologies
    ]
    for i, voltage in enumerate(VOLTAGES):
        col = inv.battery_electricity_columns[voltage]
        matrix[generators, col] = -mix * inv.battery_electricity_losses[voltage]
        for row, chemistry in inv.battery_supply_rows.items():
            matrix[col, row] = -quantities[i, chemistry]
    return matrix


def battery_export_exchanges(inv, year):
    """Return residual biosphere exchanges for each origin-specific battery."""
    if not getattr(inv, "battery_supply_rows", {}):
        return {}
    metadata, arrays = load_battery_supply()
    inventories = select_background(
        metadata, arrays["residual_inventory"], inv.scenario, year
    )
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
