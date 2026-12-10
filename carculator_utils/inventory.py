"""
inventory.py contains InventoryCalculation which provides all methods to solve inventories.
"""

import ast
import csv
import itertools
import json
import re
import warnings
from collections import defaultdict
from copy import copy
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

import numpy as np
import pyprind
import xarray as xr
import yaml
from numpy import dtype, ndarray
from scipy import sparse

from . import DATA_DIR
from .background_systems import BackgroundSystemModel
from .battery_supply import (
    battery_export_exchanges,
    set_battery_year,
    specialize_battery_supplies,
    zero_characterized_battery_indicators,
)
from .carbon_balance import inventory_carbon_balance, reconcile_exhaust_carbon
from .electricity import (
    DEFAULT_SCENARIO,
    TYNDP_SCENARIO,
    ElectricityDataWarning,
    select_electricity_mix,
)
from .emission_provenance import (
    fill_biosphere_characterization,
    register_biosphere_extensions,
)
from .fuel_blends import select_fuel_blend
from .fuel_supply import fill_fuel_suppliers, register_fuel_suppliers
from .hydrogen_power import (
    fill_hydrogen_power,
    load_hydrogen_power,
    register_hydrogen_power,
)
from .inventory_electricity import (
    annual_mix,
    lifetime_mix,
    specialize_electricity_supplies,
)
from .photovoltaic import select_photovoltaic
from .temporal import (
    LIFECYCLE_STAGES,
    LifecycleEventRegistry,
    TemporalPolicy,
    build_lifecycle_schedule,
    resolve_maintenance_interval_years,
)

IAM_FILES_DIR = DATA_DIR / "IAM"
# Explicit proxy for catalogued hydrogen suppliers without numerical pressure.
# premise 2.5.4 fuels/utils.py:add_compression_electricity starts gaseous delivery
# chains at 25 bar. This is overridable, not inferred from "low pressure".
HYDROGEN_DELIVERY_PRESSURE_PROXY_BAR = 25.0


def hydrogen_compression_electricity(
    inlet_pressure,
    outlet_pressure,
    *,
    temperature=300.0,
    stages=3,
    isentropic_efficiency=0.56,
    motor_efficiency=0.92,
):
    """Estimate electricity in kWh/kg H2 for intercooled gas compression.

    Pressures are absolute bar and temperature is kelvin. Equal pressure ratios
    and complete intercooling are assumed for ideal hydrogen (gamma = 1.4).
    Efficiencies follow DOE Program Record 9013; three stages are an explicit
    engineering assumption. This excludes precooling, station infrastructure,
    transport, leakage and fast-fill overpressure. No energy credit is given
    for pressure reduction. See the hydrogen-compression section in validity.rst.
    """
    values = {
        "inlet pressure": inlet_pressure,
        "outlet pressure": outlet_pressure,
        "temperature": temperature,
        "stages": stages,
        "isentropic efficiency": isentropic_efficiency,
        "motor efficiency": motor_efficiency,
    }
    for label, value in values.items():
        if (
            isinstance(value, (bool, np.bool_))
            or not np.isscalar(value)
            or not isinstance(value, (int, float, np.integer, np.floating))
            or not np.isreal(value)
            or not np.isfinite(value)
            or value <= 0
        ):
            raise ValueError(
                f"Hydrogen compression {label} must be finite and positive."
            )
    if stages != int(stages):
        raise ValueError("Hydrogen compression stages must be an integer.")
    if isentropic_efficiency > 1 or motor_efficiency > 1:
        raise ValueError("Hydrogen compression efficiencies must be in (0, 1].")
    if outlet_pressure <= inlet_pressure:
        return 0.0
    gamma = 1.4
    gas_constant = 8.314462618 / 0.00201588  # J/(kg K), hydrogen molar mass kg/mol
    exponent = (gamma - 1) / (gamma * stages)
    pressure_work = np.expm1(
        exponent * (np.log(outlet_pressure) - np.log(inlet_pressure))
    )
    return float(
        stages
        * gamma
        / (gamma - 1)
        * gas_constant
        * temperature
        * pressure_work
        / (isentropic_efficiency * motor_efficiency * 3.6e6)
    )


def _pressure_from_label(label):
    """Read an explicit pressure in bar; descriptive pressure classes return None."""
    match = re.search(r"(?<![\d.])(\d+(?:\.\d+)?)\s*bar\b", label)
    return float(match.group(1)) if match else None


def check_func_unit(func_unit):
    """Check if func_unit is a valid functional unit."""
    if func_unit not in ["vkm", "pkm", "tkm"]:
        raise ValueError(
            f"Functional unit must be one of "
            f"'vkm', 'pkm', 'tkm', "
            f"not {func_unit}"
        )
    return func_unit


def check_scenario(scenario):
    """Check if scenario is a valid scenario."""
    valid_scenarios = ["SSP2-NPi", "SSP2-PkBudg1000", "SSP2-PkBudg650", "static"]
    if scenario not in valid_scenarios:
        raise ValueError(
            f"Scenario must be one of " f"{valid_scenarios}, " f"not {scenario}"
        )
    return scenario


def get_noise_emission_flows() -> dict:
    """Get noise emission flows from the noise emission file."""

    return {
        (
            f"noise, octave {i}, day time, {comp}",
            (f"octave {i}", "day time", comp),
            "joule",
        ): f"noise, octave {i}, day time, {comp}"
        for i in range(1, 9)
        for comp in ["urban", "suburban", "rural"]
    }


def get_exhaust_emission_flows() -> dict:
    with open(
        DATA_DIR / "emission_factors" / "exhaust_and_noise_flows.yaml",
        "r",
        encoding="utf-8",
    ) as stream:
        flows = yaml.safe_load(stream)["exhaust"]

    d_comp = {
        "urban": "urban air close to ground",
        "suburban": "non-urban air or from high stacks",
        "rural": "non-urban air or from high stacks",
    }

    grouped = defaultdict(list)
    for pollutant, flow in flows.items():
        for compartment, biosphere_compartment in d_comp.items():
            grouped[(flow, ("air", biosphere_compartment), "kilogram")].append(
                f"{pollutant} direct emissions, {compartment}"
            )
    # Retain the scalar mapping for one-to-one flows. Many-to-one mappings
    # must preserve every contributing parameter instead of overwriting it.
    return {
        flow: names[0] if len(names) == 1 else tuple(names)
        for flow, names in grouped.items()
    }


def get_dict_impact_categories(method, indicator) -> dict:
    """Read LCIA metadata in CSV row order, which is also the B-matrix row order.

    Fields are method group, assessment level, source, category, indicator type,
    abbreviation and unit. Category labels are preserved verbatim for indexing.
    """
    filepath = DATA_DIR / "lcia" / "dict_impact_categories.csv"
    if not filepath.is_file():
        raise FileNotFoundError(
            "The dictionary of impact categories could not be found."
        )
    fields = (
        "method",
        "indicator",
        "source",
        "category",
        "type",
        "abbreviation",
        "unit",
    )
    categories = {}
    with filepath.open(encoding="utf-8") as handle:
        for line, record in enumerate(csv.DictReader(handle, fieldnames=fields), 1):
            if None in record or any(value is None for value in record.values()):
                raise ValueError(f"Expected seven LCIA metadata fields at line {line}.")
            if record["method"] != method or record["indicator"] != indicator:
                continue
            category = record["category"]
            if not category.strip() or not record["unit"].strip():
                raise ValueError(f"Missing LCIA category or unit at line {line}.")
            if category in categories:
                raise ValueError(
                    f"Duplicate LCIA category {category!r} at line {line}."
                )
            categories[category] = record
    return categories


def get_dict_input() -> dict:
    """
    Load a dictionary with tuple ("name of activity", "location", "unit",
    "reference product") as key, row/column
    indices as values.

    :return: dictionary with `label:index` pairs.
    :rtype: dict

    """
    filename = f"dict_inputs_A_matrix.csv"
    filepath = DATA_DIR / "IAM" / filename
    if not filepath.is_file():
        raise FileNotFoundError("The dictionary of activity labels could not be found.")

    with open(filepath, encoding="utf-8") as f:
        reader = csv.reader(f, delimiter=";")
        raw = list(reader)
        for _r, r in enumerate(raw):
            if len(r) == 3:
                r[1] = ast.literal_eval(r[1])
            raw[_r] = tuple(r)

        return {j: i for i, j in enumerate(list(raw))}


def format_array(array):
    # Transpose the array as needed
    transposed_array = array.transpose(
        "value",
        "parameter",
        "size",
        "powertrain",
        "year",
    )

    # Determine the new shape for the reshaping operation
    new_shape = (
        array.sizes["value"],
        array.sizes["parameter"],
        -1,
        array.sizes["year"],
    )

    # Reshape the array while keeping it as an xarray DataArray
    reshaped_array = transposed_array.data.reshape(new_shape)

    combined_coords = [
        " - ".join(list(x))
        for x in list(
            itertools.product(
                array.coords["size"].values, array.coords["powertrain"].values
            )
        )
    ]

    # Convert the reshaped numpy array back to xarray DataArray
    reshaped_dataarray = xr.DataArray(
        reshaped_array,
        dims=["value", "parameter", "combined_dim", "year"],
        coords=[
            array.coords["value"].values,
            array.coords["parameter"].values,
            combined_coords,
            array.coords["year"].values,
        ],
    )

    return reshaped_dataarray


def validate_fuel_mappings(fuel_blend, inputs):
    """Reject unresolved fuel suppliers before allocating inventory matrices.

    :param fuel_blend: Completed model fuel specifications.
    :param inputs: Activity labels mapped to inventory indices.
    :raises KeyError: A selected fuel supplier is absent from the inventory.
    """
    for fuel, components in fuel_blend.items():
        for role in ("primary", "secondary"):
            component = components[role]
            supplier = tuple(component["name"])
            if supplier not in inputs:
                raise KeyError(
                    f"Fuel blend {fuel!r}, {role} fuel {component['type']!r}: "
                    f"supplier {supplier!r} is absent from the inventory index."
                )


class Inventory:
    """
    Build and solve the inventory for results characterization and inventory export

    :ivar vm: object from the VehicleModel class
    :ivar background_configuration: dictionary that contains choices for background system
    :ivar scenario: IAM energy scenario to use (
        "SSP2-NPi": Nationally implemented policies, limits temperature increase by 2100 to 3.3 degrees Celsius,
        "SSP2-PkBudg1000": limits temperature increase by 2100 to 2 degrees Celsius,
        "SSP2-PkBudg650": limits temperature increase by 2100 to 1.5 degrees Celsius,
        "static": no forward-looking modification of the background inventories).
        "SSP2-NPi" selected by default.)
    :ivar method: impact assessment method to use ("recipe" or "ef" for Environmental Footprint 3.1)
    :ivar indicator: impact assessment indicator to use ("midpoint" or "endpoint")
    :ivar functional_unit: functional unit to use ("vkm", "pkm", "tkm")

    """

    def __init__(
        self,
        vm,
        background_configuration: dict = None,
        scenario: str = "SSP2-NPi",
        method: str = "recipe",
        indicator: str = "midpoint",
        functional_unit: str = "vkm",
    ) -> None:
        if method not in ("recipe", "ef"):
            raise ValueError("method must be 'recipe' or 'ef'.")
        if indicator not in ("midpoint", "endpoint"):
            raise ValueError("indicator must be 'midpoint' or 'endpoint'.")
        self.vm = vm

        self.scope = {
            "size": vm.array.coords["size"].values.tolist(),
            "powertrain": vm.array.coords["powertrain"].values.tolist(),
            "year": vm.array.coords["year"].values.tolist(),
        }
        self.scenario = check_scenario(scenario)
        self.func_unit = check_func_unit(functional_unit)

        self.method = method
        self.indicator = indicator if method == "recipe" else "midpoint"

        self.array = format_array(vm.array)
        self.iterations = len(vm.array.value.values)

        self.number_of_vehicles = (self.vm["TtW energy"] > 0).sum().values

        self.background_configuration = {}
        self.background_configuration.update(background_configuration or {})

        self.inputs = get_dict_input()
        register_biosphere_extensions(self.inputs)
        fuel_blend = self.fuel_blend
        fuel_supply_recipes = register_fuel_suppliers(self.inputs, fuel_blend)
        validate_fuel_mappings(fuel_blend, self.inputs)

        self.bs = BackgroundSystemModel(
            electricity_scenario=self.background_configuration.get(
                "electricity scenario", DEFAULT_SCENARIO
            )
        )
        hydrogen_mapping, hydrogen_pem = {}, None
        if (
            self.bs.electricity_mix.attrs.get("electricity_scenario") == TYNDP_SCENARIO
            and self.background_configuration.get("custom electricity mix") is None
        ):
            hydrogen_mapping, hydrogen_pem = register_hydrogen_power(
                self.inputs, self.vm.country
            )
        self.add_additional_activities()
        self.rev_inputs = {v: k for k, v in self.inputs.items()}

        with open(
            DATA_DIR / "electricity" / "elec_tech_map.yaml", "r", encoding="utf-8"
        ) as stream:
            self.elec_map = yaml.safe_load(stream)
            self.elec_map = {k: tuple(v) for k, v in self.elec_map.items()}
        self.elec_map.update(hydrogen_mapping)
        self.elec_map["Solar"], self.photovoltaic_provenance = select_photovoltaic(
            self.vm.country, self.background_configuration, self.inputs
        )

        self.electricity_technologies = list(self.elec_map.keys())

        self.A = self.get_A_matrix()
        fill_fuel_suppliers(self.A, self.inputs, fuel_supply_recipes)
        # Create electricity and fuel market datasets
        self.mix = self.define_electricity_mix_for_fuel_prep()
        self.create_electricity_mix_for_fuel_prep()
        self.rev_inputs = {v: k for k, v in self.inputs.items()}
        self.create_fuel_markets()

        self.exhaust_emissions = get_exhaust_emission_flows()
        self.noise_emissions = get_noise_emission_flows()

        self.list_cat, self.split_indices = self.get_split_indices()

        self.impact_categories = get_dict_impact_categories(
            method=self.method, indicator=self.indicator
        )

        # Create the B matrix
        self.B = self.get_B_matrix()
        if hydrogen_mapping:
            fill_hydrogen_power(self, hydrogen_mapping, hydrogen_pem)
        self.hydrogen_power_activities = [*hydrogen_mapping.values()]
        if hydrogen_pem is not None:
            self.hydrogen_power_activities.append(hydrogen_pem)
        self.rev_inputs = {v: k for k, v in self.inputs.items()}

        self.fill_in_A_matrix()
        self.remove_non_compliant_vehicles()
        specialize_electricity_supplies(self)
        specialize_battery_supplies(self)
        self.lifecycle_events = self._build_lifecycle_event_registry()

    @property
    def fuel_blend(self):
        """Return fuel metadata aligned to this inventory's year scope, on a copy."""
        return select_fuel_blend(
            self.vm.fuel_blend,
            getattr(self.vm, "_fuel_blend_years", None),
            self.scope["year"],
        )

    def lifecycle_schedule(self, policy: TemporalPolicy | None = None) -> xr.Dataset:
        """Return the calendar schedule implied by this completed vehicle model.

        Battery timing follows the same distance/18-year limiting lifetime used
        to calculate the aggregate replacement count. Fuel-cell timing follows
        its operating-hour lifetime and the modelled cycle's positive-speed
        average. No impacts are calculated and neither the model nor inventory
        matrices are modified.
        """
        policy = TemporalPolicy() if policy is None else policy
        if not isinstance(policy, TemporalPolicy):
            raise TypeError("policy must be a TemporalPolicy.")
        intervals = {}
        parameters = set(self.array.parameter.values.tolist())
        if "battery lifetime replacements" in parameters:
            count = self.array.sel(parameter="battery lifetime replacements")
            battery_distance = (
                self.array.sel(parameter="battery lifetime kilometers")
                if "battery lifetime kilometers" in parameters
                else xr.full_like(count, np.nan)
            )
            battery_calendar = self.array.sel(parameter="kilometers per year") * 18
            battery_interval = xr.where(
                battery_distance > 0,
                np.minimum(battery_distance, battery_calendar),
                np.nan,
            )
            throughput_parameters = {
                "electric energy stored",
                "battery cycle life",
                "TtW energy",
            }
            if throughput_parameters <= parameters:
                throughput_interval = (
                    self.array.sel(parameter="electric energy stored")
                    * self.array.sel(parameter="battery cycle life")
                    * 3600
                    / self.array.sel(parameter="TtW energy").where(
                        self.array.sel(parameter="TtW energy") > 0
                    )
                )
                battery_interval = battery_interval.fillna(throughput_interval)
            lifetime = self.array.sel(parameter="lifetime kilometers")
            # Some family policies deliberately impose a minimum replacement
            # count even when their cycling interval exceeds vehicle life (buses
            # are the current example). Place those allocational replacements
            # evenly within service life instead of after final disposal.
            events = np.ceil(count)
            imposed = (count > 0) & (
                ~np.isfinite(battery_interval)
                | (battery_interval <= 0)
                | (battery_interval * events >= lifetime)
            )
            battery_interval = xr.where(
                imposed, lifetime / (events + 1), battery_interval
            )
            intervals["battery"] = battery_interval.transpose(
                "value", "combined_dim", "year"
            )

        if "fuel cell lifetime replacements" in parameters and bool(
            (self.array.sel(parameter="fuel cell lifetime replacements") > 0).any()
        ):
            if self.vm.energy is None:
                raise ValueError(
                    "Fuel-cell replacement timing requires completed driving-cycle energy data."
                )
            speed = self.vm.energy.sel(parameter="velocity")
            if self.vm.vehicle_type == "truck":
                # Truck replacement counts use total cycle duration, including
                # stops, so recover the same distance-per-operating-hour basis.
                average_speed = speed.fillna(0).mean("second") * 3.6
            else:
                average_speed = speed.where(speed > 0).mean("second") * 3.6
            lifetime_hours = self.vm["fuel cell lifetime hours"]
            interval = average_speed.transpose(*lifetime_hours.dims) * lifetime_hours
            interval = (
                interval.stack(combined_dim=("size", "powertrain"))
                .reset_index("combined_dim", drop=True)
                .assign_coords(combined_dim=self.array.combined_dim.values)
                .transpose("value", "combined_dim", "year")
            )
            count = self.array.sel(parameter="fuel cell lifetime replacements")
            lifetime = self.array.sel(parameter="lifetime kilometers")
            events = np.ceil(count)
            imposed = (count > 0) & (
                ~np.isfinite(interval)
                | (interval <= 0)
                | (interval * events >= lifetime)
            )
            interval = xr.where(imposed, lifetime / (events + 1), interval)
            intervals["fuel cell"] = interval
        service_year_intervals = {}
        vehicle_family = getattr(self.vm, "vehicle_type", None)
        if vehicle_family is not None and "maintenance" not in policy.service_intervals:
            maintenance_interval = resolve_maintenance_interval_years(
                self.array, vehicle_family, policy
            )
            active = self.array.sel(parameter="TtW energy", drop=True) > 0
            if bool(np.isfinite(maintenance_interval.where(active)).any()):
                service_year_intervals["maintenance"] = maintenance_interval
        schedule = build_lifecycle_schedule(
            self.array,
            policy=policy,
            service_year_intervals=service_year_intervals,
            replacement_intervals=intervals,
        )
        schedule.attrs["maintenance_frequency"] = (
            "family/powertrain default expressed in years and converted with "
            "each vehicle cell's kilometers per year"
            if service_year_intervals
            else "explicit kilometre interval or no family default"
        )
        schedule.attrs["battery_replacement_timing"] = (
            "distance/calendar or throughput interval; family-imposed counts "
            "that exceed service life are allocated evenly within service life"
        )
        return schedule

    def _build_lifecycle_event_registry(self) -> LifecycleEventRegistry:
        """Classify every direct vehicle burden and prove aggregate conservation.

        Structural production exchanges and the vehicle-to-transport link are
        deliberately excluded: they carry reference products, not lifecycle
        burdens. Initial and replacement battery/fuel-cell production are split
        semantically while retaining their exact aggregate matrix amount.
        """
        registry = LifecycleEventRegistry(self.array)
        expected = {}
        owners = getattr(self, "impact_source_owners", {})
        template = xr.zeros_like(
            self.array.isel(parameter=0, drop=True).transpose(
                "value", "combined_dim", "year"
            ),
            dtype=float,
        )

        def cell_amount(values, label):
            return (
                xr.DataArray(
                    values,
                    dims=("value", "year"),
                    coords={"value": self.array.value, "year": self.array.year},
                )
                .expand_dims(combined_dim=[label])
                .transpose("value", "combined_dim", "year")
            )

        def remember(key, amount):
            if key not in expected:
                expected[key] = xr.zeros_like(template)
            expected[key] = expected[key] + amount.reindex_like(template, fill_value=0)

        def register(
            *,
            row,
            column,
            label,
            amount,
            stage,
            component,
            source_group,
            basis,
            timing,
        ):
            supplier, consumer = self.rev_inputs[row], self.rev_inputs[column]
            registry.register(
                supplier=supplier,
                consumer=consumer,
                amount=amount,
                stage=stage,
                component=component,
                source_group=source_group,
                basis=basis,
                timing=timing,
            )

        for size in self.scope["size"]:
            for powertrain in self.scope["powertrain"]:
                label = f"{size} - {powertrain}"
                names = {
                    "per vehicle": f"{self.vm.vehicle_type}, {powertrain}, {size}",
                    "per kilometre": (
                        f"transport, {self.vm.vehicle_type}, {powertrain}, {size}"
                    ),
                }
                vehicle_columns = [
                    index
                    for index, key in self.rev_inputs.items()
                    if key[0] == names["per vehicle"]
                ]
                transport_columns = [
                    index
                    for index, key in self.rev_inputs.items()
                    if key[0] == names["per kilometre"]
                ]
                if len(vehicle_columns) != 1 or len(transport_columns) != 1:
                    raise ValueError(
                        f"Expected one vehicle and transport activity for {label!r}."
                    )
                vehicle_column = vehicle_columns[0]
                for basis, column in (
                    ("per vehicle", vehicle_column),
                    ("per kilometre", transport_columns[0]),
                ):
                    nonzero = np.flatnonzero(
                        np.any(self.A[:, :, column, :] != 0, axis=(0, 2))
                    )
                    for row in nonzero:
                        if row == column or (
                            basis == "per kilometre" and row == vehicle_column
                        ):
                            continue
                        amount = cell_amount(self.A[:, row, column, :], label)
                        remember(
                            (self.rev_inputs[row], self.rev_inputs[column], basis),
                            amount,
                        )
                        supplier_name = self.rev_inputs[row][0]
                        source_group = owners.get(row)
                        if source_group is None:
                            if supplier_name.lower() == "oxygen":
                                source_group = "zero-burden input"
                            else:
                                raise ValueError(
                                    f"Direct lifecycle exchange {self.rev_inputs[row]!r} "
                                    f"for {self.rev_inputs[column]!r} has no source group."
                                )
                        if source_group == "maintenance":
                            register(
                                row=row,
                                column=column,
                                label=label,
                                amount=amount,
                                stage="maintenance",
                                component=source_group,
                                source_group=source_group,
                                basis=basis,
                                timing="service interval",
                            )
                            continue
                        if basis == "per kilometre":
                            register(
                                row=row,
                                column=column,
                                label=label,
                                amount=amount,
                                stage="use",
                                component=source_group,
                                source_group=source_group,
                                basis=basis,
                                timing="annual distance",
                            )
                            continue

                        if source_group == "EoL":
                            component = (
                                "battery"
                                if "used Li-ion battery" in supplier_name
                                else source_group
                            )
                            register(
                                row=row,
                                column=column,
                                label=label,
                                amount=amount,
                                stage="end of life",
                                component=component,
                                source_group=source_group,
                                basis=basis,
                                timing=(
                                    "battery replacement and final disposal schedule"
                                    if component == "battery"
                                    else "final vehicle end of life"
                                ),
                            )
                            continue

                        replacement_parameter = None
                        component = source_group
                        if supplier_name.startswith("market for battery,"):
                            replacement_parameter = "battery lifetime replacements"
                            component = "battery"
                        elif supplier_name.startswith(
                            (
                                "fuel cell stack production",
                                "fuel cell Balance of Plant production",
                            )
                        ):
                            replacement_parameter = "fuel cell lifetime replacements"
                            component = "fuel cell"
                        if replacement_parameter is None:
                            register(
                                row=row,
                                column=column,
                                label=label,
                                amount=amount,
                                stage="manufacturing",
                                component=component,
                                source_group=source_group,
                                basis=basis,
                                timing=f"{component} manufacturing profile",
                            )
                            continue

                        count = self.array.sel(
                            parameter=replacement_parameter,
                            combined_dim=[label],
                            drop=True,
                        ).transpose("value", "combined_dim", "year")
                        initial = amount / (1 + count)
                        replacement = amount - initial
                        register(
                            row=row,
                            column=column,
                            label=label,
                            amount=initial,
                            stage="manufacturing",
                            component=component,
                            source_group=source_group,
                            basis=basis,
                            timing=f"{component} manufacturing profile",
                        )
                        if bool((replacement != 0).any()):
                            register(
                                row=row,
                                column=column,
                                label=label,
                                amount=replacement,
                                stage="replacement",
                                component=component,
                                source_group=source_group,
                                basis=basis,
                                timing=f"{component} replacement schedule",
                            )
        registry.assert_conserves(expected)
        return registry

    def _background_for_calendar_year(self, year, horizon_policy):
        """Select/interpolate characterized supplier factors for an event year."""
        if self.scenario == "static":
            return self.B.isel(year=0).values
        first, last = int(self.B.year.min()), int(self.B.year.max())
        if horizon_policy == "error" and not first <= year <= last:
            raise ValueError(
                f"Calendar year {year} exceeds background coverage {first}--{last}."
            )
        selected = min(max(int(year), first), last)
        return self.B.interp(year=selected).values

    def _set_annual_electricity(self, matrix, shares):
        """Replace lifetime-average generator shares in one private A matrix."""
        market_columns = [
            index
            for index, key in self.rev_inputs.items()
            if key[0].startswith("electricity supply for fuel preparation")
        ]
        originals = [
            self.inputs[self.elec_map[t]] for t in self.electricity_technologies
        ]
        original_set = set(originals)
        all_generator_rows = [
            index
            for index in range(matrix.shape[0])
            if index in original_set
            or getattr(self, "electricity_supply_originals", {}).get(index)
            in original_set
        ]
        for column in market_columns:
            market_name = self.rev_inputs[column][0]
            suffix = market_name[len("electricity supply for fuel preparation") :]
            matrix[all_generator_rows, column] = 0
            for technology, share, original in zip(
                self.electricity_technologies, shares, originals
            ):
                key = self.rev_inputs[original]
                desired = (key[0] + suffix, *key[1:]) if suffix else key
                row = self.inputs.get(desired, original)
                matrix[row, column] = -float(share) * self.electricity_losses
        return matrix

    def _event_calendar_amount(self, event, schedule, policy):
        """Distribute one aggregate signed event amount over calendar years."""
        amount = event.amount
        if event.stage == "maintenance":
            candidates = (event.component, event.source_group)
            component = next(
                (
                    name
                    for name in candidates
                    if name in schedule.service_component.values
                ),
                None,
            )
            if component is not None:
                service = schedule.service_event.sel(service_component=component)
                if event.basis == "per kilometre":
                    interval = schedule.service_interval_km.sel(
                        service_component=component
                    )
                    return amount * interval * service
                total = service.sum("calendar_year")
                return xr.where(total > 0, amount / total, 0) * service
        if event.basis == "per kilometre":
            return amount * schedule.annual_distance
        if event.stage == "manufacturing":
            candidates = (event.component, event.source_group, "vehicle")
            component = next(
                (name for name in candidates if name in schedule.component.values),
                None,
            )
            if component is None:
                raise ValueError(
                    f"No manufacturing profile applies to component {event.component!r}."
                )
            return amount * schedule.manufacturing_share.sel(component=component)
        if event.stage == "replacement":
            variable = f"{event.component}_replacement"
            if variable not in schedule:
                raise ValueError(
                    f"No replacement schedule is available for {event.component!r}."
                )
            count = self.array.sel(
                parameter=f"{event.component} lifetime replacements", drop=True
            ).transpose("value", "combined_dim", "year")
            return xr.where(count > 0, amount / count, 0) * schedule[variable]
        if event.stage == "end of life" and event.component == "battery":
            count = self.array.sel(
                parameter="battery lifetime replacements", drop=True
            ).transpose("value", "combined_dim", "year")
            disposal = schedule.end_of_life
            if "battery_replacement" in schedule:
                disposal = disposal + schedule.battery_replacement
            return amount / (1 + count) * disposal
        if event.stage == "end of life":
            return amount * schedule.end_of_life
        raise ValueError(
            f"Unsupported lifecycle timing for {event.stage!r}/{event.component!r}."
        )

    def temporal_coverage(self, policy: TemporalPolicy | None = None) -> dict:
        """Return a serializable audit summary of temporal model coverage."""
        policy = TemporalPolicy() if policy is None else policy
        if not isinstance(policy, TemporalPolicy):
            raise TypeError("policy must be a TemporalPolicy.")
        schedule = self.lifecycle_schedule(policy)
        events = self.lifecycle_events.events
        stage_counts = {
            stage: sum(event.stage == stage for event in events)
            for stage in LIFECYCLE_STAGES
        }
        resolved_maintenance = None
        if "maintenance" in schedule.service_component.values:
            maintenance = schedule.service_interval_years.sel(
                service_component="maintenance"
            )
            if bool(np.isfinite(maintenance).any()):
                resolved_maintenance = {
                    str(label): sorted(
                        {
                            float(value)
                            for value in maintenance.sel(combined_dim=label).values.flat
                            if np.isfinite(value)
                        }
                    )
                    for label in maintenance.combined_dim.values
                }
        return {
            "vehicle_family": self.vm.vehicle_type,
            "cohort_years": [int(year) for year in self.scope["year"]],
            "calendar_years": [
                int(schedule.calendar_year.min()),
                int(schedule.calendar_year.max()),
            ],
            "event_count": len(events),
            "stage_event_counts": stage_counts,
            "source_groups": sorted({event.source_group for event in events}),
            "components": sorted({event.component for event in events}),
            "background_scenario": self.scenario,
            "background_years": [int(year) for year in self.B.year.values],
            "electricity_years": [
                int(year) for year in self.electricity_generation.year.values
            ],
            "background_horizon": policy.background_horizon,
            "electricity_horizon": self.background_configuration.get(
                "temporal electricity horizon", "hold"
            ),
            "battery_electricity": dict(
                getattr(self, "battery_electricity_provenance", {})
            ),
            "manufacturing_profiles": {
                component: dict(profile)
                for component, profile in policy.manufacturing.items()
            },
            "service_intervals_km": dict(policy.service_intervals),
            "maintenance_interval_years": (
                dict(policy.maintenance_interval_years)
                if isinstance(policy.maintenance_interval_years, dict)
                else policy.maintenance_interval_years
            ),
            "resolved_maintenance_interval_years": resolved_maintenance,
            "direct_exchange_coverage": (
                "all non-structural direct vehicle and transport exchanges"
            ),
            "embedded_end_of_life": (
                "background-supplier end-of-life remains with its supplier event"
            ),
        }

    def calculate_temporal_impacts(
        self,
        policy: TemporalPolicy | None = None,
        *,
        normalization="vehicle",
    ) -> xr.DataArray:
        """Calculate impacts in the calendar year of each lifecycle event.

        This optional calculation leaves the aggregate inventory, ordinary LCIA
        results and exports untouched. ``normalization="vehicle"`` reports the
        absolute lifecycle events of one vehicle; ``"functional_unit"`` divides
        every annual contribution by total lifetime vkm, pkm or tkm.
        """
        policy = TemporalPolicy() if policy is None else policy
        if not isinstance(policy, TemporalPolicy):
            raise TypeError("policy must be a TemporalPolicy.")
        if normalization not in ("vehicle", "functional_unit"):
            raise ValueError("normalization must be 'vehicle' or 'functional_unit'.")
        schedule = self.lifecycle_schedule(policy)
        temporal_custom = self.background_configuration.get(
            "temporal custom electricity mix"
        )
        if (
            self.background_configuration.get("custom electricity mix") is not None
            and temporal_custom is None
        ):
            raise ValueError(
                "Temporal impacts need an explicit 'temporal custom electricity mix' "
                "when the aggregate inventory uses a custom lifetime mix."
            )
        electricity_horizon = self.background_configuration.get(
            "temporal electricity horizon", "hold"
        )
        calendar_electricity = annual_mix(
            self.electricity_generation,
            schedule.calendar_year.values,
            self.electricity_technologies,
            temporal_custom,
            horizon_policy=electricity_horizon,
        )
        calendar_battery_electricity = None
        battery_horizon = self.background_configuration.get(
            "temporal battery electricity horizon", "hold"
        )
        if getattr(self, "battery_supply_rows", {}):
            if (
                self.background_configuration.get("custom battery electricity mix")
                is not None
                and self.background_configuration.get(
                    "temporal custom battery electricity mix"
                )
                is None
            ):
                raise ValueError(
                    "Temporal impacts need an explicit 'temporal custom battery electricity mix' when battery manufacturing uses a custom mix."
                )
            calendar_battery_electricity = annual_mix(
                self.battery_electricity_generation,
                schedule.calendar_year.values,
                self.battery_electricity_technologies,
                self.background_configuration.get(
                    "temporal custom battery electricity mix"
                ),
                horizon_policy=battery_horizon,
            )
        events = self.lifecycle_events.events
        scheduled = [
            self._event_calendar_amount(event, schedule, policy).transpose(
                "value", "combined_dim", "year", "calendar_year"
            )
            for event in events
        ]
        groups = list(self.list_cat)
        groups.extend(
            group
            for group in dict.fromkeys(event.source_group for event in events)
            if group not in groups
        )
        stages = list(LIFECYCLE_STAGES)
        result = xr.DataArray(
            np.zeros(
                (
                    len(self.impact_categories),
                    len(self.scope["size"]),
                    len(self.scope["powertrain"]),
                    len(self.scope["year"]),
                    len(schedule.calendar_year),
                    len(stages),
                    len(groups),
                    self.iterations,
                )
            ),
            dims=(
                "impact_category",
                "size",
                "powertrain",
                "year",
                "calendar_year",
                "lifecycle_stage",
                "impact",
                "value",
            ),
            coords={
                "impact_category": list(self.impact_categories),
                "size": self.scope["size"],
                "powertrain": self.scope["powertrain"],
                "year": self.scope["year"],
                "calendar_year": schedule.calendar_year,
                "lifecycle_stage": stages,
                "impact": groups,
                "value": self.array.value,
            },
        )
        needed = sorted({self.inputs[event.supplier] for event in events})
        biosphere = [
            row for row in needed if isinstance(self.rev_inputs[row][1], tuple)
        ]
        technosphere = [row for row in needed if row not in biosphere]
        event_rows = [self.inputs[event.supplier] for event in events]
        calendar_years = schedule.calendar_year.values.tolist()
        for sample in range(self.iterations):
            for cohort_index, cohort_year in enumerate(self.scope["year"]):
                for calendar_index, calendar_year in enumerate(calendar_years):
                    active_events = [
                        index
                        for index, amount in enumerate(scheduled)
                        if np.any(
                            amount.values[sample, :, cohort_index, calendar_index] != 0
                        )
                    ]
                    if not active_events:
                        continue
                    B = self._background_for_calendar_year(
                        calendar_year, policy.background_horizon
                    )
                    matrix = self._set_annual_electricity(
                        self.A[sample, :, :, cohort_index].copy(),
                        calendar_electricity.isel(calendar_year=calendar_index).values,
                    )
                    if calendar_battery_electricity is not None:
                        set_battery_year(
                            self,
                            matrix,
                            calendar_year,
                            background_horizon=policy.background_horizon,
                            electricity_horizon=battery_horizon,
                            custom_mix=calendar_battery_electricity.isel(
                                calendar_year=[calendar_index]
                            ),
                        )
                    factors = {}
                    for row in biosphere:
                        factors[row] = B[:, row]
                    if technosphere:
                        demands = np.zeros((matrix.shape[0], len(technosphere)))
                        demands[technosphere, np.arange(len(technosphere))] = 1
                        solver = sparse.linalg.splu(sparse.csc_matrix(matrix))
                        solved = B @ solver.solve(demands)
                        factors.update(
                            {row: solved[:, i] for i, row in enumerate(technosphere)}
                        )
                    for event_index in active_events:
                        event = events[event_index]
                        row = event_rows[event_index]
                        stage_index = stages.index(event.stage)
                        group_index = groups.index(event.source_group)
                        quantities = -scheduled[event_index].values[
                            sample, :, cohort_index, calendar_index
                        ]
                        for combined_index, quantity in enumerate(quantities):
                            if quantity == 0:
                                continue
                            size_index = combined_index // len(self.scope["powertrain"])
                            powertrain_index = combined_index % len(
                                self.scope["powertrain"]
                            )
                            result.values[
                                :,
                                size_index,
                                powertrain_index,
                                cohort_index,
                                calendar_index,
                                stage_index,
                                group_index,
                                sample,
                            ] += (
                                factors[row] * quantity
                            )

        if normalization == "functional_unit":
            lifetime = self.array.sel(
                parameter="lifetime kilometers", drop=True
            ).transpose("value", "combined_dim", "year")
            if self.func_unit == "vkm":
                load = xr.ones_like(lifetime)
            else:
                parameter = (
                    "average passengers" if self.func_unit == "pkm" else "cargo mass"
                )
                load = self.array.sel(parameter=parameter, drop=True).transpose(
                    "value", "combined_dim", "year"
                )
                if self.func_unit == "tkm":
                    load = load / 1000
            denominator = lifetime * load
            active = (
                self.array.sel(parameter="TtW energy", drop=True).transpose(
                    "value", "combined_dim", "year"
                )
                > 0
            )
            invalid = active & (~np.isfinite(denominator) | (denominator <= 0))
            if bool(invalid.any()):
                raise ValueError(
                    f"Temporal {self.func_unit} normalization requires positive lifetime service."
                )
            denominator = denominator.where(active, 1)
            denominator = xr.DataArray(
                denominator.values.reshape(
                    self.iterations,
                    len(self.scope["size"]),
                    len(self.scope["powertrain"]),
                    len(self.scope["year"]),
                ),
                dims=("value", "size", "powertrain", "year"),
                coords={
                    "value": self.array.value,
                    "size": self.scope["size"],
                    "powertrain": self.scope["powertrain"],
                    "year": self.scope["year"],
                },
            )
            result = result / denominator
        result.attrs.update(
            normalization=normalization,
            functional_unit=self.func_unit,
            background_scenario=self.scenario,
            registered_event_count=len(events),
            year_meaning="vehicle cohort or manufacture year",
            calendar_year_meaning="year in which a lifecycle event occurs",
            background_horizon=policy.background_horizon,
            electricity_horizon=electricity_horizon,
            temporal_scope=(
                "explicit foreground events; embedded glider/engine/background "
                "end-of-life remains characterized with its supplier event"
            ),
        )
        return result

    def carbon_balance(self):
        """Audit engine-fuel/exhaust carbon bounds without altering inventories."""
        return inventory_carbon_balance(self)

    def reconcile_exhaust_carbon(self, carbon_fractions, *, source):
        """Balance exhaust CO2 using explicit, sourced unspecified-carbon fractions.

        See :doc:`carbon_accounting` for the engine-fuel boundary and retained
        climate-allocation limitations. Recalculate impacts after this operation.
        """
        return reconcile_exhaust_carbon(self, carbon_fractions, source=source)

    def get_results_table(self, sensitivity: bool = False) -> xr.DataArray:
        """
        Format a xarray.DataArray array to receive the results.

        :param sensitivity: if True, the results table will
            be formatted to receive sensitivity analysis results.
        :return: xarrray.DataArray
        """

        response = xr.DataArray(
            np.zeros(
                (
                    len(self.impact_categories),
                    len(self.scope["size"]),
                    len(self.scope["powertrain"]),
                    len(self.scope["year"]),
                    len(self.list_cat),
                    self.iterations,
                )
            ),
            coords=[
                list(self.impact_categories.keys()),
                self.scope["size"],
                self.scope["powertrain"],
                self.scope["year"],
                self.list_cat,
                self.array.coords["value"].values.copy(),
            ],
            dims=[
                "impact_category",
                "size",
                "powertrain",
                "year",
                "impact",
                "value",
            ],
        )

        if sensitivity:
            # remove the `impact` dimension
            response = response.sum(dim="impact")

        return response

    def get_split_indices(self):
        """
        Return disjoint source groups for additive impact results.

        List-valued rules match name substrings. A mapping can additionally
        specify ``exact`` names, for example the external ``charger`` activity
        without matching onboard charger production. Ambiguous rules fail
        before calculation rather than counting a contribution twice.

        :return: list of indices
        :rtype: list
        """
        # read `impact_source_categories.yaml` file
        with open(
            DATA_DIR / "lcia" / "impact_source_categories.yaml", "r", encoding="utf-8"
        ) as stream:
            source_cats = yaml.safe_load(stream)

        idx_cats = defaultdict(list)

        for cat, rule in source_cats.items():
            contains = rule if isinstance(rule, list) else rule.get("contains", [])
            exact = [] if isinstance(rule, list) else rule.get("exact", [])
            idx_cats[cat] = [
                index
                for label, index in self.inputs.items()
                if label[0] in exact or any(term in label[0] for term in contains)
            ]

        # add flows corresponding to `exhaust - direct`
        idx_cats["direct - exhaust"] = [
            self.inputs[("Carbon dioxide, fossil", ("air",), "kilogram")],
            self.inputs[("Carbon dioxide, non-fossil", ("air",), "kilogram")],
        ]
        idx_cats["direct - exhaust"].append(
            self.inputs[("Sulfur dioxide", ("air",), "kilogram")]
        )
        idx_cats["direct - exhaust"].extend(
            [self.inputs[i] for i in self.exhaust_emissions]
        )
        idx_cats["direct - exhaust"].extend(
            [self.inputs[i] for i in self.noise_emissions]
        )

        idx_cats["direct - non-exhaust"].extend(
            self.inputs[(f"Methane, {origin}", ("air",), "kilogram")]
            for origin in ("fossil", "non-fossil")
        )

        owners = {}
        for category, indices in idx_cats.items():
            idx_cats[category] = list(dict.fromkeys(indices))
            for index in idx_cats[category]:
                if index in owners:
                    raise ValueError(
                        f"Impact source {self.rev_inputs[index]!r} belongs to both "
                        f"{owners[index]!r} and {category!r}. Assign it to one group."
                    )
                owners[index] = category

        # Preserve the unpadded semantic partition for lifecycle event
        # registration. ``split_indices`` below adds a zero-burden oxygen row
        # only to obtain a rectangular numerical array.
        self.impact_source_owners = owners.copy()

        # idx for an input that has no burden
        # oxygen in this case
        extra_idx = [j for i, j in self.inputs.items() if i[0].lower() == "oxygen"][0]

        list_ind = [val for val in idx_cats.values()]
        maxLen = max(map(len, list_ind))
        for row in list_ind:
            while len(row) < maxLen:
                row.append(extra_idx)

        return list(idx_cats.keys()), list_ind

    def get_load_factor(self):
        """Return loads aligned with result size/powertrain/year/sample axes."""
        if self.func_unit == "vkm":
            return 1
        parameter = "average passengers" if self.func_unit == "pkm" else "cargo mass"
        load = self.vm.array.sel(parameter=parameter).transpose(
            "size", "powertrain", "year", "value"
        )
        if self.func_unit == "tkm":
            load = load / 1000
        active = self.vm.array.sel(parameter="TtW energy").transpose(*load.dims) > 0
        invalid = (~np.isfinite(load) | (load <= 0)) & active
        if bool(invalid.any()):
            raise ValueError(
                f"{self.func_unit} requires finite, positive {parameter} for active vehicles."
            )
        # Unavailable vehicles contribute zero; avoid dividing that zero by zero.
        values = load.where(active, 1).values
        return values[None, :, :, :, None, :]

    def calculate_impacts(self, sensitivity=False):
        if self.scenario != "static":
            list_b_arrays = []
            for year in self.scope["year"]:
                if year < min(self.B.year.values):
                    arr = self.B.sel(
                        year=min(self.B.year.values),
                    ).values
                elif year > max(self.B.year.values):
                    arr = self.B.sel(
                        year=max(self.B.year.values),
                    ).values
                else:
                    arr = self.B.interp(
                        year=year, method="linear", kwargs={"fill_value": "extrapolate"}
                    ).values
                list_b_arrays.append(arr)
            B = np.array(list_b_arrays)
        else:
            # if static scenario, use the B matrix
            # but we duplicate it for each year
            B = np.repeat(self.B.values, len(self.scope["year"]), axis=0)

        # Prepare an array to store the results
        results = self.get_results_table(sensitivity=sensitivity)

        idx_car_trspt = [
            i
            for i, key in self.rev_inputs.items()
            if key[0].startswith(f"transport, {self.vm.vehicle_type}, ")
        ]
        idx_cars = [
            i
            for i, key in self.rev_inputs.items()
            if key[0].startswith(f"{self.vm.vehicle_type}, ")
        ]
        vehicle_rows = idx_cars + idx_car_trspt
        contributing = np.any(self.A[:, :, vehicle_rows, :] != 0, axis=(0, 2))
        contributing[vehicle_rows, :] = False
        grouped = set(itertools.chain.from_iterable(self.split_indices))
        unassigned = set(np.flatnonzero(contributing.any(axis=1))) - grouped
        if unassigned:
            labels = [self.rev_inputs[i] for i in sorted(unassigned)]
            raise ValueError(
                f"Inventory contributions have no impact source group: {labels!r}"
            )
        # Electricity and fuel supply matrices may differ between samples.
        # Factor each sample/year once and solve all required suppliers together.
        new_arr = np.zeros(
            (B.shape[1], self.iterations, self.A.shape[1], self.A.shape[-1])
        )
        bar = pyprind.ProgBar(
            self.iterations * self.A.shape[-1], stream=1, title="Calculating impacts"
        )
        for year in range(self.A.shape[-1]):
            used = np.flatnonzero(contributing[:, year])
            biosphere = [i for i in used if isinstance(self.rev_inputs[i][1], tuple)]
            technosphere = [i for i in used if i not in biosphere]
            demands = np.zeros((self.A.shape[1], len(technosphere)))
            demands[technosphere, np.arange(len(technosphere))] = 1
            for sample in range(self.iterations):
                factors = new_arr[:, sample, :, year]
                factors[:, biosphere] = B[year][:, biosphere]
                if technosphere:
                    solver = sparse.linalg.splu(
                        sparse.csc_matrix(self.A[sample, :, :, year])
                    )
                    factors[:, technosphere] = B[year] @ solver.solve(demands)
                bar.update()

        arr = (
            self.A[:, :, idx_car_trspt].reshape(
                self.iterations,
                -1,
                len(self.scope["size"]),
                len(self.scope["powertrain"]),
                len(self.scope["year"]),
            )
            * new_arr[:, :, :, None, None, :]
            * -1
        )

        arr += (
            self.A[:, :, idx_cars].reshape(
                self.iterations,
                -1,
                len(self.scope["size"]),
                len(self.scope["powertrain"]),
                len(self.scope["year"]),
            )
            * new_arr[:, :, :, None, None, :]
            * self.A[:, idx_cars, idx_car_trspt].reshape(
                self.iterations,
                -1,
                len(self.scope["size"]),
                len(self.scope["powertrain"]),
                len(self.scope["year"]),
            )
        )

        arr = arr[:, :, self.split_indices].sum(axis=3)

        # reshape the array to match the dimensions of the results table
        arr = arr.transpose(0, 3, 4, 5, 2, 1)

        load_factor = self.get_load_factor()
        if sensitivity:
            results[...] = arr.sum(axis=-2)
            if isinstance(load_factor, np.ndarray):
                load_factor = np.squeeze(load_factor, axis=4)
            results = results / load_factor
            reference = results.sel(value="reference")
            return results / reference.where(reference != 0)
        results[...] = arr
        return results / load_factor

    def add_additional_activities(self):
        # Add as many rows and columns as cars to consider
        # Also add additional columns and rows for electricity markets
        # for fuel preparation and energy battery production

        maximum = max(self.inputs.values())

        for fuel in ["petrol", "diesel", "hydrogen", "methane"]:
            maximum += 1
            self.inputs[
                (
                    f"fuel supply for {fuel} vehicles",
                    self.vm.country,
                    "kilogram",
                    "fuel",
                )
            ] = maximum

        for electricity_source in [
            (f"electricity supply for electric vehicles", self.vm.country),
            (f"electricity supply for fuel preparation", self.vm.country),
        ]:
            maximum += 1
            self.inputs[
                (
                    electricity_source[0],
                    electricity_source[1],
                    "kilowatt hour",
                    "electricity, low voltage",
                )
            ] = maximum

        with open(DATA_DIR / "emission_factors" / "euro_classes.yaml", "r") as stream:
            euro_classes = yaml.safe_load(stream)[self.vm.vehicle_type]

        list_years = np.clip(
            self.scope["year"],
            min(euro_classes.keys()),
            max(euro_classes.keys()),
        )

        list_euro_classes = [euro_classes[y] for y in list(list_years)]

        for size in self.scope["size"]:
            for powertrain in self.scope["powertrain"]:
                for euro_class, year in zip(list_euro_classes, self.scope["year"]):
                    if self.func_unit == "vkm":
                        unit = "kilometer"
                    elif self.func_unit == "pkm":
                        unit = "passenger kilometer"
                    else:
                        unit = "ton kilometer"

                    name = f"transport, {self.vm.vehicle_type}, {powertrain}, {size}"
                    ref = f"transport, {self.vm.vehicle_type}"

                    # add transport activity
                    key = (name, self.vm.country, unit, ref)
                    if key not in self.inputs:
                        maximum += 1
                        self.inputs[(name, self.vm.country, unit, ref)] = maximum

                    # add vehicle
                    key = (
                        name.replace(
                            f"transport, {self.vm.vehicle_type}",
                            self.vm.vehicle_type,
                        ),
                        self.vm.country,
                        "unit",
                        ref.replace(
                            f"transport, {self.vm.vehicle_type}",
                            self.vm.vehicle_type,
                        ),
                    )

                    if key not in self.inputs:
                        maximum += 1
                        self.inputs[key] = maximum

    def get_A_matrix(self):
        """
        Load the A matrix. The matrix contains exchanges of products (rows)
        between activities (columns).

        :return: A matrix with axes sample, product, activity and year.
        :rtype: numpy.ndarray

        """

        filename = "A_matrix.npz"
        filepath = DATA_DIR / "IAM" / filename
        if not filepath.is_file():
            raise FileNotFoundError("The IAM files could not be found.")

        # load matrix A
        initial_A = sparse.load_npz(filepath).toarray()
        base_inputs = len(get_dict_input())
        if initial_A.shape != (base_inputs, base_inputs):
            raise ValueError("A matrix and packaged activity index are not aligned.")
        if not np.isfinite(initial_A).all():
            raise ValueError("The packaged A matrix contains nonfinite coefficients.")

        new_A = np.identity(len(self.inputs))
        new_A[0 : np.shape(initial_A)[0], 0 : np.shape(initial_A)[0]] = initial_A

        # Resize the matrix to fit the number of `value` in `self.array`
        new_A = np.resize(
            new_A,
            (
                self.iterations,
                len(self.inputs),
                len(self.inputs),
            ),
        )

        # add a `year`dimension, with length equal to the number of years
        # in the scope
        new_A = np.repeat(new_A[:, :, :, None], len(self.scope["year"]), axis=-1)

        return new_A

    def get_B_matrix(self) -> xr.DataArray:
        """
        Load the B matrix. The B matrix contains impact assessment
        figures for a give impact assessment method,
        per unit of activity. Its length column-wise equals
        the length of the A matrix row-wise.
        Its length row-wise equals the number of
        impact assessment methods.

        :return: Characterized impacts per activity, year and category.
        :rtype: xarray.DataArray

        """

        years = (
            [2020]
            if self.scenario == "static"
            else [2005, 2010, 2020, 2030, 2040, 2050]
        )
        suffixes = (
            ["static"]
            if self.scenario == "static"
            else [f"remind_{self.scenario}_{year}" for year in years]
        )
        filepaths = [
            Path(IAM_FILES_DIR)
            / f"B_matrix_{self.method}_{self.indicator}_{suffix}.npz"
            for suffix in suffixes
        ]
        B = np.zeros((len(filepaths), len(self.impact_categories), len(self.inputs)))
        expected_shape = (len(self.impact_categories), len(get_dict_input()))

        for f, filepath in enumerate(filepaths):
            if not filepath.is_file():
                raise FileNotFoundError(
                    f"Missing required background matrix: {filepath.name}"
                )
            initial_B = sparse.load_npz(filepath).toarray()
            if initial_B.shape != expected_shape:
                raise ValueError(
                    f"{filepath.name} and the packaged index/categories are not aligned: "
                    f"{initial_B.shape} != {expected_shape}."
                )
            if not np.isfinite(initial_B).all():
                raise ValueError(f"Nonfinite coefficients in {filepath.name}.")
            new_B = np.zeros((initial_B.shape[0], len(self.inputs)))
            new_B[: initial_B.shape[0], : initial_B.shape[1]] = initial_B
            B[f, :, :] = new_B

        fill_biosphere_characterization(
            B, self.inputs, self.method, self.indicator, self.impact_categories
        )

        return xr.DataArray(
            B,
            coords=[
                np.asarray(years, dtype=int),
                np.asarray(list(self.impact_categories.keys()), dtype="object"),
                np.asarray(list(self.inputs.keys()), dtype="object"),
            ],
            dims=["year", "category", "activity"],
        )

    def get_index_of_flows(self, items_to_look_for, search_by="name"):
        """
        Return list of row/column indices of self.A of labels that contain the string defined in `items_to_look_for`.

        :param items_to_look_for: string
        :param search_by: "name" or "compartment" (for elementary flows)
        :return: list of row/column indices
        :rtype: list
        """
        if search_by == "name":
            return [
                int(self.inputs[c])
                for c in self.inputs
                if all(ele in c[0].lower() for ele in items_to_look_for)
            ]
        if search_by == "compartment":
            return [
                int(self.inputs[c])
                for c in self.inputs
                if all(ele in c[1] for ele in items_to_look_for)
            ]

    def define_electricity_mix_for_fuel_prep(self) -> np.ndarray:
        """Build per-vehicle/sample mixes and return their legacy summary by year.

        ``electricity_mix`` is the labelled array used in the inventories.
        ``mix`` remains a year/technology summary for existing reporting code.
        """
        custom = self.background_configuration.get("custom electricity mix")
        if custom is not None:
            # An explicit custom mix does not require national background data.
            generation = self.bs.electricity_mix.isel(country=0)
            self.electricity_provenance = {
                "electricity_scenario": "custom",
                "country": self.vm.country,
                "requested_country": self.vm.country,
                "boundary": "user-supplied electricity mix",
                "horizon_policy": "custom",
            }
            if isinstance(custom, xr.DataArray):
                for key in (
                    "boundary",
                    "source",
                    "trade_method",
                    "energy_unit",
                    "method_reference",
                ):
                    if key in custom.attrs:
                        self.electricity_provenance[key] = custom.attrs[key]
        else:
            generation, self.electricity_provenance = select_electricity_mix(
                self.bs.electricity_mix,
                self.vm.country,
                self.background_configuration.get("electricity fallback country"),
            )
        self.electricity_generation = generation.copy(deep=True)
        self.electricity_mix = lifetime_mix(
            self.array,
            generation,
            self.electricity_technologies,
            custom,
            horizon_policy=generation.attrs.get("horizon_policy", "hold"),
        )
        self.electricity_mix.attrs.update(self.electricity_provenance)
        return self.electricity_mix.mean(("value", "combined_dim")).values

    def define_renewable_rate_in_mix(self) -> ndarray[Any, dtype[Any]]:
        """
        This function returns the renewable rate in the electricity mix
        for each year.
        """

        sum_non_hydro_renew = [
            np.sum([mix[i] for i in [3, 4, 5, 8, 9, 10, 11, 14, 18, 19]])
            for mix in self.mix
        ]

        sum_hydro = [np.sum([mix[i] for i in [0, 15]]) for mix in self.mix]

        sum_nuclear = [
            np.sum(
                [
                    mix[i]
                    for i in [
                        1,
                    ]
                ]
            )
            for mix in self.mix
        ]

        rates = np.vstack(
            (
                sum_non_hydro_renew,
                sum_hydro,
                sum_nuclear,
            )
        )

        return rates

    def find_input_indices(
        self, contains: [tuple, str], excludes: tuple = (), excludes_in: int = 0
    ) -> list:
        """
        This function finds the indices of the inputs in the A matrix
        that contain the strings in the contains list, and do not
        contain the strings in the excludes list.
        :param contains: list of strings
        :param excludes: list of strings
        :param excludes_in: integer of item position to apply excludes filter
        :return: list of indices
        """
        indices = []

        if not isinstance(contains, tuple):
            contains = tuple(contains)

        if not isinstance(excludes, tuple):
            excludes = tuple(excludes)

        for i, input in enumerate(self.inputs):
            if all([c in input[0] for c in contains]) and not any(
                [e in input[excludes_in] for e in excludes]
            ):
                indices.append(i)

        if len(indices) == 0:
            print(
                f"No input found for {contains} and exclude {excludes} in the A matrix."
            )

        return indices

    def add_electricity_infrastructure(self, dataset, losses):
        # Add transmission network for high and medium voltage
        for input in [
            (
                ("transmission network construction, electricity, high voltage",),
                dataset,
                6.58e-9 * -1 * losses,
            ),
            (
                ("transmission network construction, electricity, medium voltage",),
                dataset,
                1.86e-8 * -1 * losses,
            ),
            (
                ("distribution network construction, electricity, low voltage",),
                dataset,
                8.74e-8 * -1 * losses,
            ),
            (
                ("market for sulfur hexafluoride, liquid",),
                dataset,
                (5.4e-8 + 2.99e-9) * -1 * losses,
            ),
            (("Sulfur hexafluoride",), dataset, (5.4e-8 + 2.99e-9) * -1 * losses),
        ]:
            self.A[
                np.ix_(
                    np.arange(self.iterations),
                    self.find_input_indices(
                        input[0],
                    )[:1],
                    self.find_input_indices((input[1],)),
                )
            ] = input[2]

    def create_electricity_mix_for_fuel_prep(self):
        """
        This function fills the electricity market that
        supplies battery charging operations
        and hydrogen production through electrolysis.
        """

        custom_loss = self.background_configuration.get("electricity loss multiplier")
        if custom_loss is not None:
            try:
                custom_loss = np.asarray(custom_loss, dtype=float)
            except (TypeError, ValueError) as error:
                raise ValueError(
                    "Electricity loss multiplier must be numeric."
                ) from error
            if (
                np.ndim(custom_loss) != 0
                or not np.isfinite(custom_loss)
                or custom_loss < 1
            ):
                raise ValueError(
                    "Electricity loss multiplier must be a finite scalar >= 1 (generation/delivered electricity)."
                )
            loss_source = self.background_configuration.get("electricity loss source")
            if not isinstance(loss_source, str) or not loss_source.strip():
                raise ValueError(
                    "Provide an electricity loss source for the custom multiplier."
                )
            losses_to_low = float(custom_loss)
            loss_country = self.vm.country
        else:
            loss_country = {"UK": "GB", "NM": "NA"}.get(
                self.vm.country, self.vm.country
            )
            if self.electricity_provenance["electricity_scenario"] == "legacy":
                loss_country = self.vm.country
            if loss_country not in self.bs.losses:
                warnings.warn(
                    f"Electricity losses for {self.vm.country} use the legacy RER low-voltage multiplier.",
                    ElectricityDataWarning,
                    stacklevel=2,
                )
                loss_country = "RER"
            losses_to_low = float(self.bs.losses[loss_country]["LV"])
            loss_source = "legacy ecoinvent 3.6 low-voltage loss table"
        self.electricity_provenance.update(
            loss_country=loss_country,
            loss_multiplier=losses_to_low,
            loss_source=loss_source,
            **self.photovoltaic_provenance,
        )
        self.electricity_mix.attrs.update(self.electricity_provenance)

        self.electricity_losses = losses_to_low
        # Fill the electricity markets for battery charging and hydrogen production
        # Add electricity technology shares
        self.A[
            np.ix_(
                np.arange(self.iterations),
                [self.inputs[self.elec_map[t]] for t in self.electricity_technologies],
                self.find_input_indices(("electricity supply for fuel preparation",)),
            )
        ] = (
            -self.electricity_mix.isel(combined_dim=0)
            .transpose("value", "technology", "year")
            .values[:, :, None, :]
            * losses_to_low
        )

        self.add_electricity_infrastructure(
            "electricity supply for fuel preparation", losses_to_low
        )

    def get_sulfur_content(self, location, fuel) -> xr.DataArray:
        """
        Return sulfur mass fractions in the requested inventory year order.

        Unknown locations use the bundled European (RER) values. Fuels absent
        from the sulfur table retain the existing zero-sulfur assumption.

        :param location: str. A country or region ISO code
        :param fuel: str. "diesel" or "petrol"
        :return: A private year-labelled array in kg S/kg fuel (ppm / 1e6).
        """

        if fuel not in self.bs.sulfur.fuel.values:
            return xr.DataArray(
                np.zeros(len(self.scope["year"])),
                dims="year",
                coords={"year": self.scope["year"]},
            )

        if location not in self.bs.sulfur.country.values:
            # If the geography is not found,
            # we use the European average

            print(
                f"The sulfur content for {fuel} fuel in {location} "
                f"could not be found."
                "European average sulfur content is used instead."
            )
            location = "RER"

        return self.bs.sulfur.sel(
            country=location, year=self.scope["year"], fuel=fuel, drop=True
        ).copy(deep=True)

    def create_fuel_markets(self):
        """
        This function creates markets for fuel, considering a given blend,
        a given fuel type and a given year.
        It also adds separate electricity input in case hydrogen
        from electrolysis is needed somewhere in the fuel supply chain.
        :return:
        """

        d_dataset_name = {
            "petrol": "fuel supply for petrol vehicles",
            "diesel": "fuel supply for diesel vehicles",
            "methane": "fuel supply for methane vehicles",
            "hydrogen": "fuel supply for hydrogen vehicles",
        }

        # electricity dataset
        # for y, year in enumerate(self.scope["year"]):
        self.A[
            :,
            self.find_input_indices(("electricity supply for fuel preparation",)),
            self.find_input_indices((f"electricity supply for electric vehicles",)),
        ] = -1

        # fuel datasets
        fuel_blend = self.fuel_blend
        for fuel_type in fuel_blend:
            self.find_input_requirement(
                value_in="kilowatt hour",
                find_input_by="unit",
                value_out=fuel_blend[fuel_type]["primary"]["name"][0],
                replace_by=self.find_input_indices(
                    ("electricity supply for fuel preparation",)
                ),
            )
            self.find_input_requirement(
                value_in="kilowatt hour",
                find_input_by="unit",
                value_out=fuel_blend[fuel_type]["secondary"]["name"][0],
                replace_by=self.find_input_indices(
                    ("electricity supply for fuel preparation",)
                ),
            )

            for y, year in enumerate(self.scope["year"]):
                primary_share = fuel_blend[fuel_type]["primary"]["share"][y]
                secondary_share = fuel_blend[fuel_type]["secondary"]["share"][y]
                fuel_market_index = self.find_input_indices(
                    (d_dataset_name[fuel_type],)
                )

                try:
                    primary_fuel_activity_index = self.inputs[
                        fuel_blend[fuel_type]["primary"]["name"]
                    ]
                    secondary_fuel_activity_index = self.inputs[
                        fuel_blend[fuel_type]["secondary"]["name"]
                    ]
                except KeyError:
                    raise KeyError(
                        "One of the primary or secondary fuels specified in "
                        "the fuel blend for {} is not valid.".format(fuel_type)
                    )

                # Two fuel labels can resolve to the same supplier. Accumulate
                # their mass shares instead of overwriting the first exchange.
                suppliers = {primary_fuel_activity_index: primary_share}
                suppliers[secondary_fuel_activity_index] = (
                    suppliers.get(secondary_fuel_activity_index, 0) + secondary_share
                )
                for supplier, share in suppliers.items():
                    self.A[:, supplier, fuel_market_index, y] = -share

        if "hydrogen" in fuel_blend:
            self.add_hydrogen_compression_electricity()

    def add_hydrogen_compression_electricity(self):
        """Add blend-weighted compression to vehicle H2 supply, in kWh/kg.

        Keep production suppliers unchanged: hydrogen used in other fuel chains
        must not acquire a vehicle-tank compression burden. Repeated calls replace
        this market's electricity input rather than accumulating it.
        """
        configuration = self.background_configuration.get("hydrogen compression", {})
        allowed = {
            "delivery pressure",
            "temperature",
            "stages",
            "isentropic efficiency",
            "motor efficiency",
        }
        if not isinstance(configuration, dict) or set(configuration) - allowed:
            raise ValueError(
                f"Hydrogen compression options must be a mapping with keys {sorted(allowed)}."
            )
        overrides = configuration.get("delivery pressure", {})
        if not isinstance(overrides, dict):
            raise ValueError(
                "Hydrogen compression delivery pressure must map fuel types to absolute bar."
            )
        options = {
            key.replace(" ", "_"): value
            for key, value in configuration.items()
            if key != "delivery pressure"
        }
        tank = self._hydrogen_tank_name()
        outlet = _pressure_from_label(tank)
        if outlet is None:
            raise ValueError(f"Hydrogen tank pressure is unspecified: {tank!r}.")
        blend = self.fuel_blend["hydrogen"]
        unknown = set(overrides) - {component["type"] for component in blend.values()}
        if unknown:
            raise ValueError(
                f"Hydrogen delivery pressure overrides refer to unselected fuels: {sorted(unknown)}."
            )
        electricity = np.zeros(len(self.scope["year"]))
        details = []
        for role in ("primary", "secondary"):
            component = blend[role]
            shares = np.asarray(component["share"])
            if not np.any(shares):
                continue
            supplier = tuple(component["name"])
            inlet = overrides.get(component["type"])
            origin = "explicit override"
            if inlet is None:
                inlet = _pressure_from_label(supplier[3])
                if inlet is None:
                    inlet = _pressure_from_label(supplier[0])
                origin = "supplier label"
            if inlet is None:
                specification = self.bs.fuel_specs[component["type"]]
                if supplier == tuple(specification["name"]) and supplier[3] in {
                    "hydrogen, gaseous, low pressure",
                    "hydrogen, gaseous, from pipeline",
                }:
                    inlet = HYDROGEN_DELIVERY_PRESSURE_PROXY_BAR
                origin = "catalogue pressure assumption"
            if inlet is None:
                raise ValueError(
                    f"Hydrogen delivery pressure is unspecified for {supplier!r}. "
                    "Set background_configuration['hydrogen compression']"
                    "['delivery pressure'][fuel_type] in absolute bar."
                )
            intensity = hydrogen_compression_electricity(inlet, outlet, **options)
            electricity += shares * intensity
            details.append(
                {
                    "role": role,
                    "fuel": component["type"],
                    "inlet pressure bar": inlet,
                    "pressure source": origin,
                    "electricity kWh/kg": intensity,
                }
            )
        (row,) = self.find_input_indices(("electricity supply for fuel preparation",))
        (column,) = self.find_input_indices(("fuel supply for hydrogen vehicles",))
        self.A[:, row, column, :] = -electricity
        self.hydrogen_compression = {
            "tank pressure bar": outlet,
            "components": details,
            "electricity kWh/kg": electricity.copy(),
        }

    def find_input_requirement(
        self,
        value_in,
        value_out,
        find_input_by="name",
        zero_out_input=False,
        filter_activities=None,
        replace_by=None,
    ):
        """
        Finds the exchange inputs to a specified functional unit
        :param zero_out_input:
        :param find_input_by: can be 'name' or 'unit'
        :param value_in: value to look for
        :param value_out: functional unit output
        :return: indices of all inputs to FU, indices of inputs of interest
        :rtype: tuple
        """

        if isinstance(value_out, str):
            value_out = (value_out,)

        index_output = self.find_input_indices(value_out)

        # Follow actual exchanges, including routes present only in later years
        # or samples. Sparse solves can return tiny nonzero residuals for wholly
        # unrelated activities; using those as links rewires their electricity.
        reachable = set(index_output)
        pending = index_output
        while pending:
            suppliers = np.flatnonzero(
                np.any(self.A[:, :, pending, :] != 0, axis=(0, 2, 3))
            )
            pending = sorted(set(suppliers) - reachable)
            reachable.update(pending)
        ind_inputs = sorted(reachable)

        if find_input_by == "name":
            ins = [
                i
                for i in ind_inputs
                if value_in.lower() in self.rev_inputs[i][0].lower()
            ]

        elif find_input_by == "unit":
            ins = [
                i
                for i in ind_inputs
                if value_in.lower() in self.rev_inputs[i][2].lower()
            ]
        else:
            raise ValueError("find_input_by must be 'name' or 'unit'")

        outs = [i for i in ind_inputs if i not in ins]

        if filter_activities:
            outs = [
                i
                for e in filter_activities
                for i in outs
                if e.lower() in self.rev_inputs[i][0].lower()
            ]

        ins = [
            i
            for i in ins
            if np.any(self.A[np.ix_(np.arange(0, self.A.shape[0]), [i], outs)] != 0)
        ]

        # if replace_by, replace the input by the new one
        if replace_by:
            for i in ins:
                if i != replace_by:
                    amount = self.A[np.ix_(np.arange(0, self.A.shape[0]), [i], outs)]
                    self.A[np.ix_(np.arange(0, self.A.shape[0]), [i], outs)] = 0
                    self.A[
                        np.ix_(np.arange(0, self.A.shape[0]), replace_by, outs)
                    ] += amount

        return

    def get_fuel_blend_carbon_intensity(
        self, fuel_type: str
    ) -> [np.ndarray, np.ndarray]:
        """
        Returns the carbon intensity of a fuel blend.
        :param fuel_type: fuel type
        :return: carbon intensity of fuel blend fossil, and biogenic
        """
        blend = self.fuel_blend[fuel_type]
        primary_share = blend["primary"]["share"]
        secondary_share = blend["secondary"]["share"]

        primary_CO2 = blend["primary"]["CO2"]
        secondary_CO2 = blend["secondary"]["CO2"]

        primary_biogenic_share = blend["primary"]["biogenic share"]
        secondary_biogenic_share = blend["secondary"]["biogenic share"]

        return (
            primary_share * primary_CO2 * (1 - primary_biogenic_share)
            + secondary_share * secondary_CO2 * (1 - secondary_biogenic_share),
            primary_share * primary_CO2 * primary_biogenic_share
            + secondary_share * secondary_CO2 * secondary_biogenic_share,
        )

    def fill_in_A_matrix(self):
        """
        Fill-in the A matrix. Does not return anything. Modifies in place.
        Shape of the A matrix (values, products, activities).

        """

        pass

    def add_fuel_cell_stack(self):
        self.A[
            :,
            self.find_input_indices(
                (
                    "fuel cell Balance of Plant production, 1 kWe, proton exchange membrane (PEM)",
                )
            ),
            [
                x
                for x, y in self.rev_inputs.items()
                if y[0].startswith(f"{self.vm.vehicle_type}, ")
            ],
        ] = (
            self.array.sel(
                parameter=[
                    "fuel cell ancillary BoP mass",
                    "fuel cell essential BoP mass",
                ]
            ).sum(dim="parameter")
            / 6.6  # 6.6 kg BoP per kWe
            * (1 + self.array.sel(parameter="fuel cell lifetime replacements"))
            * -1
        )

        # note: `Stack`refers to the power of the stack, not mass
        self.A[
            :,
            self.find_input_indices(
                contains=(
                    "fuel cell stack production, 1 kWe, proton exchange membrane (PEM)",
                ),
            ),
            [
                x
                for x, y in self.rev_inputs.items()
                if y[0].startswith(f"{self.vm.vehicle_type}, ")
            ],
        ] = (
            self.array.sel(parameter="fuel cell power")
            * (1 + self.array.sel(parameter="fuel cell lifetime replacements"))
            * -1
        )

    def _hydrogen_tank_name(self):
        hydro_tank_type = self.vm.energy_storage.get("hydrogen", {"tank type": "hdpe"})[
            "tank type"
        ]

        dict_tank_map = {
            "carbon fiber": "fuel tank assembly, compressed hydrogen gas, 700bar",
            "hdpe": "fuel tank, compressed hydrogen gas, 700bar, with HDPE liner",
            "aluminium": "fuel tank, compressed hydrogen gas, 700bar, with aluminium liner",
        }
        return dict_tank_map[hydro_tank_type]

    def add_hydrogen_tank(self):
        self.A[
            :,
            self.find_input_indices((self._hydrogen_tank_name(),)),
            [
                x
                for x, y in self.rev_inputs.items()
                if y[0].startswith(f"{self.vm.vehicle_type}, ")
            ],
        ] = (
            self.array.sel(parameter="fuel tank mass")
            * (self.array.sel(parameter="fuel cell power") > 0)
            * -1
        )

    def add_battery(self):
        # Start of printout
        print(
            "****************** IMPORTANT BACKGROUND PARAMETERS ******************",
            end="\n * ",
        )

        # Energy storage
        print(f"The functional unit is: {self.func_unit}.", end="\n * ")
        print(f"The background prospective scenario is: {self.scenario}.", end="\n * ")
        print(f"The country of use is: {self.vm.country}.", end="\n * ")

        battery_tech = list(set(list(self.vm.energy_storage["electric"].values())))
        if len(battery_tech) == 0:
            battery_tech = ["NMC-622"]

        battery_origin = self.vm.energy_storage.get("origin", "CN")

        print(
            f"Battery supply electricity: {battery_origin}; chemistry/ies: {battery_tech}.",
            end="\n",
        )

        battery_acts = {
            "NMC-111": "market for battery, Li-ion, NMC111, rechargeable, prismatic",
            "NMC-532": "market for battery, Li-ion, NMC532, rechargeable",
            "NMC-622": "market for battery, Li-ion, NMC622",
            "NMC-811": "market for battery, Li-ion, NMC811, rechargeable, prismatic",
            "NMC-955": "market for battery, Li-ion, NMC955",
            "LFP": "market for battery, Li-ion, LFP, rechargeable, prismatic",
            "NCA": "market for battery, Li-ion, NCA, rechargeable, prismatic",
            "LTO": "market for battery, Li-ion, LTO",
            "Li-O2": "market for battery, Li-oxygen, Li-O2",
            "Li-S": "market for battery, Li-sulfur, Li-S",
            "SiB": "market for battery, Sodium-ion, SiB",
        }

        for key, val in self.vm.energy_storage["electric"].items():
            pwt, size, year = key
            # Chemistry mappings can retain dropped PHEV intermediates or a
            # wider selection than this inventory. Match complete labels:
            # "Medium" must not also purchase batteries for "Medium SUV".
            if any(
                label not in self.scope[dimension]
                for dimension, label in (
                    ("powertrain", pwt),
                    ("size", size),
                    ("year", year),
                )
            ):
                continue
            vehicle = self.vm.vehicle_type
            column = self.inputs[
                (f"{vehicle}, {pwt}, {size}", self.vm.country, "unit", vehicle)
            ]
            (row,) = self.get_vehicle_supply_indices(battery_acts[val], [column])
            cell = self.array.sel(combined_dim=f"{size} - {pwt}", year=year)
            quantity = cell.sel(parameter="energy battery mass") * (
                1 + cell.sel(parameter="battery lifetime replacements")
            )
            self.A[:, row, column, self.scope["year"].index(year)] = (
                -quantity.transpose("value").values
            )

        # Battery EoL
        self.A[
            :,
            self.find_input_indices(("market for used Li-ion battery",)),
            [
                x
                for x, y in self.rev_inputs.items()
                if y[0].startswith(f"{self.vm.vehicle_type}, ")
            ],
        ] = self.array.sel(parameter="energy battery mass") * (
            1 + self.array.sel(parameter="battery lifetime replacements")
        )

    def add_cng_tank(self):
        self.A[
            :,
            self.find_input_indices(
                contains=("fuel tank assembly, compressed natural gas, 200 bar",)
            ),
            [
                x
                for x, y in self.rev_inputs.items()
                if y[0].startswith(f"{self.vm.vehicle_type}, ") and "ICEV-g" in y[0]
            ],
        ] = (
            self.array.sel(
                parameter="fuel tank mass",
                combined_dim=[
                    d for d in self.array.coords["combined_dim"].values if "ICEV-g" in d
                ],
            )
            * -1
        )

    def add_vehicle_to_transport_dataset(self):
        self.A[
            :,
            [
                x
                for x, y in self.rev_inputs.items()
                if y[0].startswith(f"{self.vm.vehicle_type}, ")
            ],
            [
                x
                for x, y in self.rev_inputs.items()
                if y[0].startswith(f"transport, {self.vm.vehicle_type}, ")
            ],
        ] = -1 / self.array.sel(parameter="lifetime kilometers")

    def display_renewable_rate_in_mix(self):
        for label in self.electricity_mix.combined_dim.values:
            for year in self.scope["year"]:
                mix = self.electricity_mix.sel(combined_dim=label, year=year).values
                renewable = (
                    mix[:, [3, 4, 5, 8, 9, 10, 11, 14, 18, 19]].sum(axis=1) * 100
                )
                hydro = mix[:, [0, 15]].sum(axis=1) * 100
                nuclear = mix[:, 1] * 100
                print(
                    f"\t * {label}, {year}, lifetime electricity shares across samples (%): "
                    f"non-hydro renew. {renewable.min():.0f}-{renewable.max():.0f}, "
                    f"hydro {hydro.min():.0f}-{hydro.max():.0f}, "
                    f"nuclear {nuclear.min():.0f}-{nuclear.max():.0f}."
                )

    def get_vehicle_supply_indices(self, name, columns):
        """Resolve the original or vehicle-specific supplier for each column."""
        (original,) = self.find_input_indices(
            (name,), excludes=(" [for ", " [battery electricity: ")
        )
        mappings = getattr(self, "electricity_supply_indices", {})
        batteries = getattr(self, "battery_supply_indices", {})
        return [
            batteries.get(column, {}).get(
                original, mappings.get(column, {}).get(original, original)
            )
            for column in columns
        ]

    def add_electricity_to_electric_vehicles(self) -> None:
        electric_powertrains = [
            "BEV",
            "BEV-opp",
            "BEV-motion",
            "BEV-depot",
            "PHEV-p",
            "PHEV-d",
        ]

        if any(True for x in electric_powertrains if x in self.scope["powertrain"]):
            columns = self.find_input_indices((f"transport, {self.vm.vehicle_type}, ",))
            rows = self.get_vehicle_supply_indices(
                "electricity supply for electric vehicles", columns
            )
            self.A[:, rows, columns, :] = -self.array.sel(
                parameter="electricity consumption"
            ).values

    def add_hydrogen_to_fuel_cell_vehicles(self) -> None:
        if "FCEV" in self.scope["powertrain"]:
            blend = self.fuel_blend["hydrogen"]
            print(
                "{} is completed by {}.".format(
                    blend["primary"]["type"],
                    blend["secondary"]["type"],
                ),
                end="\n \t * ",
            )

            for y, year in enumerate(self.scope["year"]):
                if y + 1 == len(self.scope["year"]):
                    end_str = "\n * "
                else:
                    end_str = "\n \t * "

                print(
                    f"in {year} _________________________________________ "
                    f"{np.round(blend['secondary']['share'][y]* 100)}%",
                    end=end_str,
                )

            # Fuel supply
            columns = self.find_input_indices((f"transport, {self.vm.vehicle_type}, ",))
            rows = self.get_vehicle_supply_indices(
                "fuel supply for hydrogen vehicles", columns
            )
            self.A[:, rows, columns, :] = (
                self.array.sel(parameter="fuel consumption")
                * self.array.sel(parameter="fuel density per kg")
                * (self.array.sel(parameter="fuel cell power") > 0)
                * -1
            )

    def display_fuel_blend(self, fuel) -> None:
        blend = self.fuel_blend[fuel]
        print(
            "{} is completed by {}.".format(
                blend["primary"]["type"],
                blend["secondary"]["type"],
            ),
            end="\n \t * ",
        )

        for y, year in enumerate(self.scope["year"]):
            if y + 1 == len(self.scope["year"]):
                end_str = "\n * "
            else:
                end_str = "\n \t * "

            print(
                f"in {year} _________________________________________ {np.round(blend['secondary']['share'][y] * 100)}%",
                end=end_str,
            )

    def add_carbon_dioxide_emissions(
        self, powertrain_short, fossil_co2, biogenic_co2
    ) -> None:
        idx = [f"transport, {self.vm.vehicle_type}, ", powertrain_short]

        array_idx = [
            d for d in self.array.coords["combined_dim"].values if powertrain_short in d
        ]

        # Use the same burned fuel quantity as the fuel-supply exchange.
        # In a PHEV, fuel consumption is utility-factor weighted, whereas
        # fuel mass / combined range is not the fuel burned per driven km.
        burned_fuel = self.array.sel(
            parameter="fuel consumption", combined_dim=array_idx
        ) * self.array.sel(parameter="fuel density per kg", combined_dim=array_idx)
        columns = self.find_input_indices(contains=tuple(idx))
        for label, intensity in (
            ("fossil", fossil_co2),
            ("non-fossil", biogenic_co2),
        ):
            row = self.inputs[(f"Carbon dioxide, {label}", ("air",), "kilogram")]
            self.A[:, row, columns] = -burned_fuel * intensity

    def add_sulphur_emissions(self, fuel, powertrain_short, powertrains) -> None:
        """Apply each year's kg S/kg fuel to burned fuel, yielding kg SO2/km."""
        sulfur_concentration = self.get_sulfur_content(self.vm.country, fuel)
        selected = self.array.sel(
            combined_dim=[
                label
                for label in self.array.coords["combined_dim"].values
                if any(powertrain in label for powertrain in powertrains)
            ]
        )
        # Match fuel purchases and CO2. PHEV fuel consumption already includes
        # the combustion-driving share; stored fuel / combined range does not.
        fuel_per_km = selected.sel(parameter="fuel consumption") * selected.sel(
            parameter="fuel density per kg"
        )
        emissions = fuel_per_km * sulfur_concentration * (64 / 32)  # SO2 / S molar mass
        columns = self.find_input_indices(
            contains=(f"transport, {self.vm.vehicle_type}, ", powertrain_short),
            excludes=("BEV",),
        )
        row = self.inputs[("Sulfur dioxide", ("air",), "kilogram")]
        self.A[:, row, columns, :] = -emissions.transpose(
            "value", "combined_dim", "year"
        ).values

    def add_fuel_to_vehicles(self, fuel, powertrains, powertrains_short) -> None:
        if [i for i in self.scope["powertrain"] if i in powertrains]:
            (
                fuel_blend_fossil_CO2,
                fuel_blend_biogenic_CO2,
            ) = self.get_fuel_blend_carbon_intensity(fuel)

            self.display_fuel_blend(fuel)

            # Fuel supply
            columns = self.find_input_indices(
                contains=(f"transport, {self.vm.vehicle_type}, ", powertrains_short),
                excludes=("BEV",),
            )
            rows = self.get_vehicle_supply_indices(
                f"fuel supply for {fuel} vehicles", columns
            )
            self.A[:, rows, columns, :] = (
                (
                    self.array.sel(
                        parameter="fuel consumption",
                        combined_dim=[
                            d
                            for d in self.array.coords["combined_dim"].values
                            if any(x in d for x in powertrains)
                        ],
                    )
                    * self.array.sel(
                        parameter="fuel density per kg",
                        combined_dim=[
                            d
                            for d in self.array.coords["combined_dim"].values
                            if any(x in d for x in powertrains)
                        ],
                    )
                )
            ) * -1

            self.add_carbon_dioxide_emissions(
                powertrains_short,
                fuel_blend_fossil_CO2,
                fuel_blend_biogenic_CO2,
            )

            self.add_sulphur_emissions(fuel, powertrains_short, powertrains)

    def add_methane_leakage(self) -> None:
        """Account for additional non-exhaust methane loss in gas vehicles.

        The existing parameter is kg lost per kg of engine fuel, so purchased
        fuel = engine fuel * (1 + loss ratio). It covers losses additional to
        the selected fuel supplier; do not use a whole-chain loss estimate here
        if the same stages are already included upstream. See docs/methane_leakage.

        Generic air methane rows in gas transport columns hold this contribution.
        HBEFA exhaust flows have separate compartments and are left unchanged.
        Recomputing from engine fuel makes this method safe to call repeatedly.
        """
        if "ICEV-g" not in self.scope["powertrain"]:
            return

        labels = [f"{size} - ICEV-g" for size in self.scope["size"]]
        columns = self.find_input_indices(
            (f"transport, {self.vm.vehicle_type}, ICEV-g, ",)
        )
        markets = self.get_vehicle_supply_indices(
            "fuel supply for methane vehicles", columns
        )
        selected = self.array.sel(combined_dim=labels)
        rates = selected.sel(parameter="CNG pump-to-tank leakage").transpose(
            "value", "combined_dim", "year"
        )
        active = (
            selected.sel(parameter="TtW energy")
            .transpose("value", "combined_dim", "year")
            .values
            > 0
        )
        invalid = active & (~np.isfinite(rates.values) | (rates.values < 0))
        if invalid.any():
            first = np.argwhere(invalid)[0]
            coordinates = {
                dim: rates.coords[dim].values[index]
                for dim, index in zip(rates.dims, first)
            }
            raise ValueError(
                "CNG pump-to-tank leakage must be finite and nonnegative "
                f"(kg lost/kg engine fuel); invalid value at {coordinates}."
            )

        non_fossil_share = np.zeros(len(self.scope["year"]))
        for role, component in self.fuel_blend["methane"].items():
            try:
                fraction = np.broadcast_to(
                    np.asarray(component["biogenic share"], dtype=float),
                    non_fossil_share.shape,
                )
            except (TypeError, ValueError) as error:
                raise ValueError(
                    f"Methane {role} biogenic share must be numeric and scalar "
                    "or have one entry per year."
                ) from error
            if not np.all(np.isfinite(fraction) & (fraction >= 0) & (fraction <= 1)):
                raise ValueError(
                    f"Methane {role} biogenic share must be finite and within [0, 1]."
                )
            non_fossil_share += component["share"] * fraction

        engine_fuel = (
            (
                selected.sel(parameter="fuel consumption")
                * selected.sel(parameter="fuel density per kg")
            )
            .transpose("value", "combined_dim", "year")
            .values.astype(float)
        )
        engine_fuel = np.where(active, engine_fuel, 0)
        lost = engine_fuel * np.where(active, rates.values, 0)
        self.A[:, markets, columns, :] = -(engine_fuel + lost)
        for origin, share in (
            ("fossil", 1 - non_fossil_share),
            ("non-fossil", non_fossil_share),
        ):
            row = self.inputs[(f"Methane, {origin}", ("air",), "kilogram")]
            self.A[:, row, columns, :] = -lost * share

    def add_road_maintenance(self) -> None:
        # Infrastructure maintenance
        self.A[
            :,
            self.find_input_indices(("market for road maintenance",)),
            self.find_input_indices((f"transport, {self.vm.vehicle_type}, ",)),
        ] = (
            1.29e-3 * -1
        )

    def add_road_construction(self) -> None:
        # Infrastructure
        self.A[
            :,
            self.find_input_indices(
                contains=("market for road",), excludes=("maintenance", "wear")
            ),
            self.find_input_indices((f"transport, {self.vm.vehicle_type}, ",)),
        ] = (
            5.37e-7 * self.array.sel(parameter="driving mass") * -1
        )

    def add_exhaust_emissions(self) -> None:
        columns = self.find_input_indices((f"transport, {self.vm.vehicle_type}, ",))
        for flow, parameters in self.exhaust_emissions.items():
            names = [parameters] if isinstance(parameters, str) else list(parameters)
            emissions = self.array.sel(parameter=names).sum("parameter")
            self.A[:, self.inputs[flow], columns, :] = -emissions.transpose(
                "value", "combined_dim", "year"
            ).values

    def add_noise_emissions(self) -> None:
        # Noise emissions
        self.A[
            np.ix_(
                np.arange(self.iterations),
                [self.inputs[i] for i in self.noise_emissions],
                self.find_input_indices((f"transport, {self.vm.vehicle_type}, ",)),
            )
        ] = (
            self.array.sel(parameter=list(self.noise_emissions.values())) * -1
        ).transpose(
            "value", "parameter", "combined_dim", "year"
        )

    def add_refrigerant_emissions(self) -> None:
        # Emissions of air conditioner refrigerant r134a
        # Leakage assumed to amount to 53g according to
        # https://treeze.ch/fileadmin/user_upload/downloads/Publications/Case_Studies/Mobility/544-LCI-Road-NonRoad-Transport-Services-v2.0.pdf
        # but only to cars with an AC system (meaning, with a cooling energy consumption)
        # and only for vehicles before 2022

        loss_rate = {
            "car": 0.75,
            "bus": 16,
            "truck": 0.94,
        }

        refill_rate = {
            "car": 0.55,
            "bus": 7.5,
            "truck": 1.1,
        }

        self.A[
            :,
            self.inputs[("1,1,1,2-Tetrafluoroethane", ("air",), "kilogram")],
            self.find_input_indices((f"transport, {self.vm.vehicle_type}, ",)),
        ] = (
            loss_rate[self.vm.vehicle_type]
            / self.array.sel(parameter="lifetime kilometers")
            * (self.array.sel(parameter="cooling energy consumption") > 0)
            * (np.array(self.scope["year"]) < 2022)
            * -1
        )

        self.A[
            :,
            self.find_input_indices(("market for refrigerant R134a",)),
            self.find_input_indices((f"transport, {self.vm.vehicle_type}, ",)),
        ] = (
            (
                (loss_rate[self.vm.vehicle_type] + refill_rate[self.vm.vehicle_type])
                / self.array.sel(parameter="lifetime kilometers")
                * -1
            )
            * (self.array.sel(parameter="cooling energy consumption") > 0)
            * (np.array(self.scope["year"]) < 2022)
        )

    def add_abrasion_emissions(self) -> None:
        # Non-exhaust emissions

        abrasion_datasets = {
            (
                "road wear",
                "two-wheeler",
            ): "treatment of road wear emissions, passenger car",
            (
                "brake wear",
                "two-wheeler",
            ): "treatment of brake wear emissions, passenger car",
            (
                "tire wear",
                "two-wheeler",
            ): "treatment of tyre wear emissions, passenger car",
            ("road wear", "car"): "treatment of road wear emissions, passenger car",
            ("brake wear", "car"): "treatment of brake wear emissions, passenger car",
            ("tire wear", "car"): "treatment of tyre wear emissions, passenger car",
            ("road wear", "truck"): "treatment of road wear emissions, lorry",
            ("brake wear", "truck"): "treatment of brake wear emissions, lorry",
            ("tire wear", "truck"): "treatment of tyre wear emissions, lorry",
            ("road wear", "bus"): "treatment of road wear emissions, lorry",
            ("brake wear", "bus"): "treatment of brake wear emissions, lorry",
            ("tire wear", "bus"): "treatment of tyre wear emissions, lorry",
        }
        # Road wear emissions + 33.3% of re-suspended road dust
        self.A[
            :,
            self.find_input_indices(
                (abrasion_datasets[("road wear", self.vm.vehicle_type)],)
            ),
            self.find_input_indices((f"transport, {self.vm.vehicle_type}, ",)),
        ] = self.array.sel(parameter="road wear emissions") + (
            0.333 * self.array.sel(parameter="road dust emissions")
        )

        self.A[
            :,
            self.find_input_indices(
                (abrasion_datasets[("tire wear", self.vm.vehicle_type)],)
            ),
            self.find_input_indices((f"transport, {self.vm.vehicle_type}, ",)),
        ] = self.array.sel(parameter="tire wear emissions") + (
            0.333 * self.array.sel(parameter="road dust emissions")
        )

        # Brake wear emissions
        # BEVs only emit 20% of what a combustion engine vehicle emit according to
        # https://link.springer.com/article/10.1007/s11367-014-0792-4

        self.A[
            :,
            self.find_input_indices(
                (abrasion_datasets[("brake wear", self.vm.vehicle_type)],)
            ),
            self.find_input_indices((f"transport, {self.vm.vehicle_type}, ",)),
        ] = self.array.sel(parameter="brake wear emissions") + (
            0.333 * self.array.sel(parameter="road dust emissions")
        )

    def remove_non_compliant_vehicles(self):
        """
        Remove vehicles from self.A that do not have a TtW energy superior to 0.
        """
        # Get the indices of the vehicles that are not compliant
        self.A = np.nan_to_num(self.A)
        idx = [
            x
            for x, y in self.rev_inputs.items()
            if y[0].startswith(f"{self.vm.vehicle_type}, ")
        ]

        self.A[
            :,
            :,
            idx,
        ] *= (self.array.sel(parameter=["TtW energy"]) > 0).values
        self.A[:, idx, idx] = 1

        idx = self.find_input_indices((f"transport, {self.vm.vehicle_type}, ",))

        self.A[
            :,
            :,
            idx,
        ] *= (self.array.sel(parameter=["TtW energy"]) > 0).values
        self.A[:, idx, idx] = 1

    def change_functional_unit(self) -> None:
        """Convert this inventory once. Exports call this on a private copy."""
        if (
            self.func_unit == "vkm"
            or getattr(self, "_converted_func_unit", None) == self.func_unit
        ):
            return
        if getattr(self, "_converted_func_unit", None) is not None:
            raise ValueError(
                "Use a fresh inventory when changing an already converted functional unit."
            )
        factor = self.get_load_factor()[0, :, :, :, 0, :]
        factor = factor.transpose(3, 0, 1, 2).reshape(
            self.iterations, -1, len(self.scope["year"])
        )
        indices = self.find_input_indices((f"transport, {self.vm.vehicle_type}, ",))
        others = [i for i in range(self.A.shape[1]) if i not in indices]
        self.A[np.ix_(np.arange(self.iterations), others, indices)] /= factor[
            :, None, :, :
        ]
        new_inputs = {}
        for key, value in self.inputs.items():
            if key[0].startswith(f"transport, {self.vm.vehicle_type}, "):
                unit = {"pkm": "passenger kilometer", "tkm": "ton kilometer"}[
                    self.func_unit
                ]
                key = (*key[:2], unit, *key[3:])
            new_inputs[key] = value
        self.inputs = new_inputs
        self.rev_inputs = {value: key for key, value in new_inputs.items()}
        self._converted_func_unit = self.func_unit

    def export_lci(
        self,
        ecoinvent_version="3.12",
        filename=f"carculator_lci",
        directory=None,
        software="brightway2",
        format="bw2io",
        openlca_method_mapping=None,
    ):
        """
        Export one retained sample through Brightpath, with one artifact per year.

        :param ecoinvent_version: str. "3.12" (default), "3.9" or "3.10"
        :param filename: str. Name of the file to be exported
        :param directory: str. Directory where the file is saved
        :param software: "brightway2", "simapro", or "openlca" (foreground only).
        :param format: "bw2io" (Brightway only), "file", or "string". The latter
            returns decoded SimaPro CSV or binary Excel/JSON-LD ZIP contents.
        :param openlca_method_mapping: Optional Brightpath OpenLCAMethodMapping
            from an exact local method package; openLCA exports only.
        :return: Paths, contents or unlinked importers. Multiple years return a
            list; Brightway Excel contents always return a list.
        """

        if ecoinvent_version not in ["3.9", "3.10", "3.12"]:
            raise ValueError("ecoinvent_version must be '3.9', '3.10' or '3.12'")

        if software not in ("brightway2", "simapro", "openlca"):
            raise ValueError("software must be 'brightway2', 'simapro' or 'openlca'.")
        if format not in ("file", "string", "bw2io") or (
            software != "brightway2" and format == "bw2io"
        ):
            raise ValueError("Unsupported inventory export format for this software.")
        if openlca_method_mapping is not None and software != "openlca":
            raise ValueError("openlca_method_mapping is supported only for openLCA.")
        export = copy(self)
        export.A = self.A.copy()
        export.inputs = self.inputs.copy()
        export.rev_inputs = self.rev_inputs.copy()
        export.change_functional_unit()

        from .export import ExportInventory

        lci = ExportInventory(
            array=export.A,
            vehicle_model=self.vm,
            indices=export.rev_inputs,
            db_name=f"{filename}_{self.vm.vehicle_type}_{datetime.now().strftime('%Y%m%d')}",
        )
        lci.carbon_balance_provenance = getattr(self, "carbon_balance_provenance", None)
        lci.battery_residual_exchanges = {
            year: battery_export_exchanges(self, year) for year in self.scope["year"]
        }
        lci.battery_inventory_indicators = (
            zero_characterized_battery_indicators()
            if getattr(self, "battery_supply_rows", {}) and software == "simapro"
            else frozenset()
        )

        provenance = getattr(self, "electricity_provenance", {})
        if getattr(self, "hydrogen_power_activities", []) or getattr(
            self, "battery_hydrogen_activities", []
        ):
            recipe = load_hydrogen_power()
            for key in [
                *self.hydrogen_power_activities,
                *getattr(self, "battery_hydrogen_activities", []),
            ]:
                lci.references[key[0]] = {
                    "source": recipe["source"],
                    "comment": recipe["comment"]
                    + " Sources: "
                    + "; ".join(recipe["references"].values()),
                }
        if provenance:
            comment = "; ".join(f"{key}: {value}" for key, value in provenance.items())
            for key in export.inputs:
                if key[0].startswith("electricity supply for"):
                    lci.references[key[0]] = {
                        "source": provenance.get(
                            "history_source", provenance["electricity_scenario"]
                        ),
                        "comment": comment,
                    }

        for scoped, original in getattr(
            self, "electricity_supply_originals", {}
        ).items():
            source_name = export.rev_inputs[original][0]
            if source_name in lci.references:
                lci.references[export.rev_inputs[scoped][0]] = lci.references[
                    source_name
                ]

        battery_provenance = getattr(self, "battery_electricity_provenance", {})
        for row in getattr(self, "battery_supply_rows", {}):
            lci.references[export.rev_inputs[row][0]] = {
                "source": "ecoinvent 3.12 cutoff and premise 2.5.4; electricity-separated battery inventory",
                "comment": json.dumps(battery_provenance, sort_keys=True),
            }
        for row in getattr(self, "battery_electricity_columns", {}).values():
            lci.references[export.rev_inputs[row][0]] = {
                "source": "carculator national electricity scenarios and voltage-delivery proxies",
                "comment": json.dumps(battery_provenance, sort_keys=True),
            }

        if software == "brightway2":
            return lci.write_bw2_lci(
                ecoinvent_version=ecoinvent_version,
                directory=directory,
                filename=f"{filename}_{self.vm.vehicle_type}_{datetime.now().strftime('%Y%m%d')}",
                export_format=format,
            )

        else:
            writer = (
                lci.write_simapro_lci
                if software == "simapro"
                else lci.write_openlca_lci
            )
            return writer(
                ecoinvent_version=ecoinvent_version,
                directory=directory,
                filename=f"{filename}_{self.vm.vehicle_type}_{datetime.now().strftime('%Y%m%d')}",
                export_format=format,
                **(
                    {"method_mapping": openlca_method_mapping}
                    if software == "openlca"
                    else {}
                ),
            )
