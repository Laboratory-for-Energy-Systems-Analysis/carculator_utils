"""Calendar schedules conserve vehicle service and expose every timing choice."""

from types import SimpleNamespace

import numpy as np
import pytest
import xarray as xr

from carculator_utils.temporal import (
    LifecycleEventRegistry,
    TemporalPolicy,
    build_lifecycle_schedule,
)
from carculator_utils.inventory import Inventory


def vehicle_array(*, values=("reference",), years=(2020,), active=True):
    parameters = [
        "lifetime kilometers",
        "kilometers per year",
        "TtW energy",
        "battery lifetime replacements",
        "fuel cell lifetime replacements",
    ]
    array = xr.DataArray(
        np.zeros((len(values), 1, len(parameters), len(years))),
        dims=("value", "combined_dim", "parameter", "year"),
        coords={
            "value": list(values),
            "combined_dim": ["Medium - BEV"],
            "parameter": parameters,
            "year": list(years),
        },
    )
    array.loc[dict(parameter="lifetime kilometers")] = 200_000
    array.loc[dict(parameter="kilometers per year")] = 12_000
    array.loc[dict(parameter="TtW energy")] = 1 if active else 0
    return array


def test_exact_distance_final_year_and_eol_offset():
    source = vehicle_array()
    schedule = build_lifecycle_schedule(source)

    distance = schedule.annual_distance.sel(
        value="reference", combined_dim="Medium - BEV", year=2020
    )
    np.testing.assert_allclose(distance.sel(calendar_year=slice(2020, 2035)), 12_000)
    assert distance.sel(calendar_year=2036).item() == 8_000
    assert distance.sum().item() == 200_000
    assert schedule.operation_start_year.item() == 2020
    assert schedule.final_use_year.item() == 2036
    assert schedule.end_of_life_year.item() == 2037
    assert schedule.end_of_life.sel(calendar_year=2037).item() == 1
    assert schedule.end_of_life.sum().item() == 1


def test_default_component_production_precedes_final_vehicle_assembly():
    schedule = build_lifecycle_schedule(vehicle_array())

    assert (
        schedule.manufacturing_share.sel(
            component="vehicle", year=2020, calendar_year=2019
        ).item()
        == 1
    )
    assert (
        schedule.manufacturing_share.sel(
            component="glider", year=2020, calendar_year=2019
        ).item()
        == 1
    )
    for component in (
        "powertrain",
        "battery",
        "fuel cell",
        "energy storage",
        "charger",
    ):
        profile = schedule.manufacturing_share.sel(component=component, year=2020)
        assert profile.sel(calendar_year=2018).item() == 1
        assert profile.sum().item() == 1


def test_manufacturing_profiles_are_component_specific_and_do_not_mutate_input():
    profile = {
        "glider": {-2: 0.25, -1: 0.75},
        "powertrain": {-1: 1.0},
        "energy storage": {0: 1.0},
    }
    policy = TemporalPolicy(manufacturing=profile)
    profile["glider"][-2] = 1
    schedule = build_lifecycle_schedule(vehicle_array(), policy)

    glider = schedule.manufacturing_share.sel(component="glider", year=2020)
    assert glider.sel(calendar_year=2018).item() == 0.25
    assert glider.sel(calendar_year=2019).item() == 0.75
    assert glider.sum().item() == 1
    assert (schedule.manufacturing_share.sum("calendar_year") == 1).all()


@pytest.mark.parametrize(
    "kwargs,match",
    [
        ({"manufacturing": {"glider": {-1: 0.8}}}, "sum to one"),
        ({"manufacturing": {"glider": {-1: -0.1, 0: 1.1}}}, "nonnegative"),
        ({"operation_start_offset": 0.5}, "integer"),
        ({"end_of_life_offset": -1}, "nonnegative"),
        ({"background_horizon": "extrapolate"}, "hold.*error"),
        ({"service_intervals": {"maintenance": 0}}, "finite and positive"),
        ({"service_intervals": {"maintenance": np.nan}}, "finite and positive"),
        ({"maintenance_interval_years": 0}, "finite and positive"),
        ({"maintenance_interval_years": {"BEV": np.nan}}, "finite and positive"),
        ({"maintenance_interval_years": {}}, "must not be empty"),
    ],
)
def test_policy_rejects_ambiguous_or_nonphysical_conventions(kwargs, match):
    with pytest.raises(ValueError, match=match):
        TemporalPolicy(**kwargs)


@pytest.mark.parametrize(
    "parameter,value",
    [
        ("lifetime kilometers", 0),
        ("lifetime kilometers", np.nan),
        ("kilometers per year", 0),
        ("kilometers per year", np.inf),
    ],
)
def test_invalid_active_lifetimes_have_vehicle_context(parameter, value):
    source = vehicle_array(values=(7, 2))
    source.loc[dict(parameter=parameter, value=2)] = value
    with pytest.raises(ValueError, match="Medium - BEV.*2020"):
        build_lifecycle_schedule(source)


def test_inactive_cells_have_no_distance_or_events():
    schedule = build_lifecycle_schedule(vehicle_array(active=False))
    assert schedule.annual_distance.sum().item() == 0
    assert schedule.end_of_life.sum().item() == 0


def test_fractional_replacement_is_preserved_in_threshold_year():
    source = vehicle_array()
    source.loc[dict(parameter="lifetime kilometers")] = 300_000
    source.loc[dict(parameter="kilometers per year")] = 20_000
    source.loc[dict(parameter="battery lifetime replacements")] = 0.5
    schedule = build_lifecycle_schedule(
        source, replacement_intervals={"battery": 200_000}
    )

    replacements = schedule.battery_replacement
    assert replacements.sum().item() == 0.5
    # 200,000 km is reached in the tenth 20,000-km operating year.
    assert replacements.sel(calendar_year=2029).item() == 0.5


def test_multiple_replacements_retain_count_and_event_order():
    source = vehicle_array()
    source.loc[dict(parameter="lifetime kilometers")] = 500_000
    source.loc[dict(parameter="kilometers per year")] = 20_000
    source.loc[dict(parameter="battery lifetime replacements")] = 1.5
    schedule = build_lifecycle_schedule(
        source, replacement_intervals={"battery": 200_000}
    )

    replacements = schedule.battery_replacement
    assert replacements.sel(calendar_year=2029).item() == 1
    assert replacements.sel(calendar_year=2039).item() == 0.5
    assert replacements.sum().item() == 1.5


def test_explicit_service_interval_preserves_fractional_final_allocation():
    source = vehicle_array()
    source.loc[dict(parameter="lifetime kilometers")] = 100_000
    source.loc[dict(parameter="kilometers per year")] = 30_000
    policy = TemporalPolicy(service_intervals={"maintenance": 40_000})
    schedule = build_lifecycle_schedule(source, policy)

    services = schedule.service_event.sel(service_component="maintenance")
    assert services.sel(calendar_year=2021).item() == 1
    assert services.sel(calendar_year=2022).item() == 1
    assert services.sel(calendar_year=2023).item() == pytest.approx(0.5)
    assert services.sum().item() == pytest.approx(2.5)
    assert (services * schedule.service_interval_km).sum().item() == 100_000


@pytest.mark.parametrize(
    "family,label,expected_years",
    [
        ("car", "Medium - ICEV-p", 1),
        ("car", "Medium - HEV-p", 1),
        ("car", "Medium - PHEV-p", 1),
        ("car", "Medium - FCEV", 1),
        ("car", "Medium - BEV", 2),
        ("truck", "40t - BEV", 1),
        ("bus", "13m-city - BEV-depot", 1),
        ("two-wheeler", "Motorcycle 11-35kW - BEV", 1),
        ("two-wheeler", "Scooter <4kW - BEV", 2),
        ("two-wheeler", "Bicycle <25 - BEV", 1),
    ],
)
def test_inventory_uses_family_maintenance_frequency_defaults(
    family, label, expected_years
):
    source = vehicle_array().assign_coords(combined_dim=[label])
    inventory = Inventory.__new__(Inventory)
    inventory.array = source
    inventory.vm = SimpleNamespace(vehicle_type=family, energy=None)

    schedule = inventory.lifecycle_schedule()
    interval_years = schedule.service_interval_years.sel(
        service_component="maintenance"
    )
    interval_km = schedule.service_interval_km.sel(service_component="maintenance")

    assert interval_years.item() == expected_years
    assert interval_km.item() == expected_years * 12_000


def test_maintenance_frequency_uses_each_cells_assumed_annual_mileage():
    source = vehicle_array(values=("low mileage", "high mileage"))
    source.loc[dict(parameter="lifetime kilometers", value="low mileage")] = 60_000
    source.loc[dict(parameter="lifetime kilometers", value="high mileage")] = 100_000
    source.loc[dict(parameter="kilometers per year", value="low mileage")] = 12_000
    source.loc[dict(parameter="kilometers per year", value="high mileage")] = 20_000
    inventory = Inventory.__new__(Inventory)
    inventory.array = source
    inventory.vm = SimpleNamespace(vehicle_type="car", energy=None)

    schedule = inventory.lifecycle_schedule()
    interval = schedule.service_interval_km.sel(service_component="maintenance")
    events = schedule.service_event.sel(service_component="maintenance")

    assert interval.sel(value="low mileage").item() == 24_000
    assert interval.sel(value="high mileage").item() == 40_000
    # Both BEVs are serviced every second operating year despite their
    # different annual distances.
    assert events.sel(value="low mileage", calendar_year=2021).item() == 1
    assert events.sel(value="high mileage", calendar_year=2021).item() == 1
    assert events.sel(value="low mileage", calendar_year=2023).item() == 1
    assert events.sel(value="high mileage", calendar_year=2023).item() == 1


def test_year_frequency_can_be_overridden_and_km_interval_takes_precedence():
    source = vehicle_array()
    inventory = Inventory.__new__(Inventory)
    inventory.array = source
    inventory.vm = SimpleNamespace(vehicle_type="car", energy=None)

    annual = inventory.lifecycle_schedule(
        TemporalPolicy(maintenance_interval_years={"BEV": 1})
    )
    assert (
        annual.service_interval_years.sel(service_component="maintenance").item() == 1
    )
    assert (
        annual.service_interval_km.sel(service_component="maintenance").item() == 12_000
    )

    distance_override = inventory.lifecycle_schedule(
        TemporalPolicy(
            maintenance_interval_years=3,
            service_intervals={"maintenance": 40_000},
        )
    )
    assert np.isnan(
        distance_override.service_interval_years.sel(
            service_component="maintenance"
        ).item()
    )
    assert (
        distance_override.service_interval_km.sel(
            service_component="maintenance"
        ).item()
        == 40_000
    )


def test_schedule_preserves_labels_year_order_and_caller_array():
    source = vehicle_array(values=(9, 2), years=(2030, 2020))
    source.loc[dict(parameter="lifetime kilometers", value=9)] = 60_000
    before = source.copy(deep=True)
    schedule = build_lifecycle_schedule(source)

    xr.testing.assert_identical(source, before)
    assert schedule.value.values.tolist() == [9, 2]
    assert schedule.year.values.tolist() == [2030, 2020]
    xr.testing.assert_allclose(
        schedule.annual_distance.sum("calendar_year"),
        source.sel(parameter="lifetime kilometers", drop=True).transpose(
            "value", "combined_dim", "year"
        ),
    )


def test_replacement_interval_must_be_explicit_and_valid():
    source = vehicle_array()
    source.loc[dict(parameter="battery lifetime replacements")] = 1
    with pytest.raises(ValueError, match="Invalid battery replacement"):
        build_lifecycle_schedule(source, replacement_intervals={"battery": 0})
    with pytest.raises(ValueError, match="unavailable"):
        build_lifecycle_schedule(source, replacement_intervals={"tyre": 40_000})
    source.loc[dict(parameter="lifetime kilometers")] = 100_000
    source.loc[dict(parameter="battery lifetime replacements")] = 2
    with pytest.raises(ValueError, match="after vehicle end of life"):
        build_lifecycle_schedule(source, replacement_intervals={"battery": 100_000})


def test_inventory_schedule_uses_existing_battery_distance_and_calendar_contract():
    source = vehicle_array()
    source = xr.concat(
        [
            source,
            xr.full_like(
                source.isel(parameter=[0]).assign_coords(
                    parameter=["battery lifetime kilometers"]
                ),
                200_000,
            ),
        ],
        dim="parameter",
    )
    source.loc[dict(parameter="lifetime kilometers")] = 300_000
    source.loc[dict(parameter="kilometers per year")] = 20_000
    source.loc[dict(parameter="battery lifetime replacements")] = 0.5
    inventory = Inventory.__new__(Inventory)
    inventory.array = source
    inventory.vm = SimpleNamespace(energy=None)

    schedule = inventory.lifecycle_schedule()
    assert schedule.battery_replacement.sel(calendar_year=2029).item() == 0.5
    assert schedule.battery_replacement.sum().item() == 0.5


def test_event_registry_preserves_semantics_and_collapses_timed_pieces():
    source = vehicle_array(values=(9, 2), years=(2030, 2020))
    registry = LifecycleEventRegistry(source)
    initial = (
        source.sel(parameter="lifetime kilometers", value=[9], year=[2020], drop=True)
        * 0
        + 1
    )
    replacement = initial * 0.5
    common = dict(
        supplier=("battery", "GLO", "kilogram", "battery"),
        consumer=("car, BEV, Medium", "CH", "unit", "car"),
        component="battery",
        source_group="energy storage",
        basis="per vehicle",
    )
    registry.register(
        **common,
        amount=initial,
        stage="manufacturing",
        timing="energy storage manufacturing profile",
    )
    registry.register(
        **common,
        amount=replacement,
        stage="replacement",
        timing="battery distance/calendar lifetime",
    )

    collapsed = registry.collapse()
    key = (common["supplier"], common["consumer"], "per vehicle")
    assert collapsed[key].sel(value=9, year=2020).item() == 1.5
    assert collapsed[key].sel(value=2, year=2020).item() == 0
    ledger = registry.to_dataset()
    assert ledger.sizes["event"] == 2
    assert ledger.stage.values.tolist() == ["manufacturing", "replacement"]
    assert ledger.component.values.tolist() == ["battery", "battery"]
    registry.assert_conserves({key: collapsed[key]})


def test_event_registry_detects_missing_edges_and_quantity_drift():
    source = vehicle_array()
    registry = LifecycleEventRegistry(source)
    registry.register(
        supplier="electricity",
        consumer="transport",
        amount=0.2,
        stage="use",
        component="charging",
        source_group="energy chain",
        basis="per kilometre",
        timing="annual distance",
    )
    key = ("electricity", "transport", "per kilometre")
    with pytest.raises(ValueError, match="do not conserve"):
        registry.assert_conserves({key: xr.full_like(registry.events[0].amount, 0.3)})
    with pytest.raises(ValueError, match="edges differ"):
        registry.assert_conserves({("fuel", "transport", "per kilometre"): 0.2})


@pytest.mark.parametrize(
    "field,value,match",
    [
        ("stage", "upstream", "Lifecycle stage"),
        ("basis", "per hour", "quantity basis"),
        ("component", "", "component"),
        ("timing", "", "timing"),
    ],
)
def test_event_registry_rejects_unclassified_events(field, value, match):
    registry = LifecycleEventRegistry(vehicle_array())
    kwargs = dict(
        supplier="supplier",
        consumer="consumer",
        amount=1,
        stage="use",
        component="energy",
        source_group="energy chain",
        basis="per kilometre",
        timing="annual distance",
    )
    kwargs[field] = value
    with pytest.raises(ValueError, match=match):
        registry.register(**kwargs)


def test_inventory_registry_splits_replacements_and_skips_structural_links():
    source = vehicle_array()
    labels = [
        ("market for battery, Li-ion, NMC811", "GLO", "kilogram", "battery"),
        ("market for used Li-ion battery", "GLO", "kilogram", "used battery"),
        (
            "electricity supply for electric vehicles",
            "CH",
            "kilowatt hour",
            "electricity",
        ),
        ("car, BEV, Medium", "CH", "unit", "car"),
        ("transport, car, BEV, Medium", "CH", "kilometer", "transport"),
        ("market for glider, passenger car", "GLO", "kilogram", "glider"),
        ("maintenance, passenger car", "GLO", "unit", "maintenance"),
    ]
    matrix = np.resize(np.identity(len(labels)), (1, len(labels), len(labels), 1))
    matrix[0, 0, 3, 0] = -150
    matrix[0, 1, 3, 0] = 150
    matrix[0, 5, 3, 0] = -1_000
    matrix[0, 3, 4, 0] = -1 / 200_000
    matrix[0, 2, 4, 0] = -0.2
    matrix[0, 6, 4, 0] = -0.001
    source.loc[dict(parameter="battery lifetime replacements")] = 0.5
    inventory = Inventory.__new__(Inventory)
    inventory.array = source
    inventory.A = matrix
    inventory.scope = {
        "size": ["Medium"],
        "powertrain": ["BEV"],
        "year": [2020],
    }
    inventory.vm = SimpleNamespace(vehicle_type="car")
    inventory.rev_inputs = {index: label for index, label in enumerate(labels)}
    inventory.impact_source_owners = {
        0: "energy storage",
        1: "EoL",
        2: "energy chain",
        5: "glider",
        6: "maintenance",
    }

    registry = inventory._build_lifecycle_event_registry()
    ledger = registry.to_dataset()
    batteries = ledger.where(ledger.component == "battery", drop=True)
    assert batteries.stage.values.tolist() == [
        "manufacturing",
        "replacement",
        "end of life",
    ]
    np.testing.assert_allclose(
        batteries.amount.sum(("value", "combined_dim", "year")),
        [-100, -50, 150],
    )
    assert set(ledger.stage.values) == {
        "manufacturing",
        "replacement",
        "end of life",
        "use",
        "maintenance",
    }
    # Production diagonals and the amortizing vehicle-to-transport link are
    # structural, not lifecycle burdens.
    assert not any(event.supplier == labels[3] for event in registry.events)


def test_lifetime_maintenance_total_is_discretized_without_quantity_drift():
    source = vehicle_array()
    inventory = Inventory.__new__(Inventory)
    inventory.array = source
    inventory.vm = SimpleNamespace(vehicle_type="truck", energy=None)
    schedule = inventory.lifecycle_schedule()
    registry = LifecycleEventRegistry(source)
    registry.register(
        supplier="maintenance supplier",
        consumer="truck",
        amount=-17,
        stage="maintenance",
        component="maintenance",
        source_group="maintenance",
        basis="per vehicle",
        timing="service interval",
    )

    timed = inventory._event_calendar_amount(
        registry.events[0], schedule, TemporalPolicy()
    )

    assert timed.sum().item() == pytest.approx(-17)
    assert timed.sel(calendar_year=2020).item() < 0
    assert timed.sel(calendar_year=2021).item() < 0


def temporal_toy_inventory(values=("reference",), cohort_years=(2020,)):
    source = vehicle_array(values=values, years=cohort_years)
    source = xr.concat(
        [
            source,
            xr.full_like(
                source.isel(parameter=[0]).assign_coords(
                    parameter=["battery lifetime kilometers"]
                ),
                100_000,
            ),
        ],
        dim="parameter",
    )
    source.loc[dict(parameter="lifetime kilometers")] = 100
    source.loc[dict(parameter="kilometers per year")] = 10
    labels = [
        ("component supplier", "GLO", "kilogram", "component"),
        ("car, BEV, Medium", "CH", "unit", "car"),
        ("transport, car, BEV, Medium", "CH", "kilometer", "transport"),
    ]
    matrix = np.broadcast_to(
        np.identity(3)[None, :, :, None],
        (len(values), 3, 3, len(cohort_years)),
    ).copy()
    matrix[:, 0, 1, :] = -10
    matrix[:, 1, 2, :] = -1 / 100
    matrix[:, 0, 2, :] = -2
    inventory = Inventory.__new__(Inventory)
    inventory.array = source
    inventory.A = matrix
    inventory.B = xr.DataArray(
        np.array([[[1, 0, 0]], [[2, 0, 0]]]),
        dims=("year", "impact_category", "activity"),
        coords={
            "year": [2020, 2030],
            "impact_category": ["climate change"],
            "activity": [0, 1, 2],
        },
    )
    inventory.inputs = {label: index for index, label in enumerate(labels)}
    inventory.rev_inputs = {index: label for label, index in inventory.inputs.items()}
    inventory.scope = {
        "size": ["Medium"],
        "powertrain": ["BEV"],
        "year": list(cohort_years),
    }
    inventory.vm = SimpleNamespace(vehicle_type="car", energy=None)
    inventory.impact_source_owners = {0: "glider"}
    inventory.impact_categories = {"climate change": ("kg CO2-Eq",)}
    inventory.list_cat = ["glider"]
    inventory.iterations = len(values)
    inventory.scenario = "SSP2-NPi"
    inventory.func_unit = "vkm"
    inventory.background_configuration = {}
    inventory.electricity_generation = xr.DataArray(
        [[1], [1]],
        dims=("year", "variable"),
        coords={"year": [2020, 2030], "variable": ["grid"]},
    )
    inventory.electricity_technologies = ["grid"]
    inventory.elec_map = {"grid": labels[0]}
    inventory.electricity_losses = 1
    inventory.electricity_supply_originals = {}
    inventory.lifecycle_events = inventory._build_lifecycle_event_registry()
    return inventory


def test_temporal_impacts_use_event_year_factors_and_preserve_inventory():
    inventory = temporal_toy_inventory()
    before = inventory.A.copy()
    result = inventory.calculate_temporal_impacts()

    # The glider supplier can embed final assembly and occurs before first use.
    assert result.sel(
        calendar_year=2019,
        lifecycle_stage="manufacturing",
        impact="glider",
    ).item() == pytest.approx(10)
    # Annual use is 2 kg/km * 10 km. The 2025 interpolated factor is 1.5.
    assert result.sel(
        calendar_year=2025,
        lifecycle_stage="use",
        impact="glider",
    ).item() == pytest.approx(30)
    assert result.sel(calendar_year=2030).sum().item() == 0
    np.testing.assert_array_equal(inventory.A, before)
    assert result.attrs["normalization"] == "vehicle"


def test_temporal_solver_preserves_sample_and_reordered_cohort_coordinates():
    inventory = temporal_toy_inventory(values=(9, 2), cohort_years=(2030, 2020))
    before = inventory.A.copy()
    result = inventory.calculate_temporal_impacts()

    assert result.value.values.tolist() == [9, 2]
    assert result.year.values.tolist() == [2030, 2020]
    np.testing.assert_array_equal(inventory.A, before)
    # Identical samples remain identical without being silently collapsed.
    xr.testing.assert_allclose(
        result.sel(value=9, drop=True), result.sel(value=2, drop=True)
    )


def test_temporal_functional_unit_normalization_and_background_horizon():
    inventory = temporal_toy_inventory()
    absolute = inventory.calculate_temporal_impacts()
    normalized = inventory.calculate_temporal_impacts(normalization="functional_unit")
    xr.testing.assert_allclose(normalized, absolute / 100)

    policy = TemporalPolicy(
        manufacturing={"vehicle": {-30: 1}}, background_horizon="error"
    )
    with pytest.raises(ValueError, match="exceeds background coverage"):
        inventory.calculate_temporal_impacts(policy)


def test_temporal_custom_electricity_needs_an_annual_contract():
    inventory = temporal_toy_inventory()
    inventory.background_configuration["custom electricity mix"] = np.ones((1, 1))
    with pytest.raises(ValueError, match="temporal custom electricity mix"):
        inventory.calculate_temporal_impacts()


def test_temporal_solver_uses_each_operating_years_electricity_mix():
    source = vehicle_array()
    source = xr.concat(
        [
            source,
            xr.full_like(
                source.isel(parameter=[0]).assign_coords(
                    parameter=["battery lifetime kilometers"]
                ),
                100_000,
            ),
        ],
        dim="parameter",
    )
    source.loc[dict(parameter="lifetime kilometers")] = 2
    source.loc[dict(parameter="kilometers per year")] = 1
    labels = [
        ("coal generation", "GLO", "kilowatt hour", "electricity"),
        ("wind generation", "GLO", "kilowatt hour", "electricity"),
        (
            "electricity supply for fuel preparation",
            "CH",
            "kilowatt hour",
            "electricity",
        ),
        (
            "electricity supply for electric vehicles",
            "CH",
            "kilowatt hour",
            "electricity",
        ),
        ("car, BEV, Medium", "CH", "unit", "car"),
        ("transport, car, BEV, Medium", "CH", "kilometer", "transport"),
    ]
    matrix = np.resize(np.identity(6), (1, 6, 6, 1))
    matrix[0, 0, 2, 0] = -1
    matrix[0, 2, 3, 0] = -1
    matrix[0, 4, 5, 0] = -1 / 2
    matrix[0, 3, 5, 0] = -1
    inventory = Inventory.__new__(Inventory)
    inventory.array = source
    inventory.A = matrix
    inventory.B = xr.DataArray(
        np.array([[[1, 0, 0, 0, 0, 0]]]),
        dims=("year", "impact_category", "activity"),
        coords={
            "year": [2020],
            "impact_category": ["climate change"],
            "activity": range(6),
        },
    )
    inventory.inputs = {label: index for index, label in enumerate(labels)}
    inventory.rev_inputs = {index: label for label, index in inventory.inputs.items()}
    inventory.scope = {
        "size": ["Medium"],
        "powertrain": ["BEV"],
        "year": [2020],
    }
    inventory.vm = SimpleNamespace(vehicle_type="car", energy=None)
    inventory.impact_source_owners = {3: "energy chain"}
    inventory.impact_categories = {"climate change": ("kg CO2-Eq",)}
    inventory.list_cat = ["energy chain"]
    inventory.iterations = 1
    inventory.scenario = "static"
    inventory.func_unit = "vkm"
    inventory.background_configuration = {}
    inventory.electricity_generation = xr.DataArray(
        [[1, 0], [0, 1]],
        dims=("year", "variable"),
        coords={"year": [2020, 2021], "variable": ["coal", "wind"]},
    )
    inventory.electricity_technologies = ["coal", "wind"]
    inventory.elec_map = {"coal": labels[0], "wind": labels[1]}
    inventory.electricity_losses = 1
    inventory.electricity_supply_originals = {}
    inventory.lifecycle_events = inventory._build_lifecycle_event_registry()

    result = inventory.calculate_temporal_impacts()
    use = result.sel(lifecycle_stage="use", impact="energy chain")
    assert use.sel(calendar_year=2020).item() == pytest.approx(1)
    assert use.sel(calendar_year=2021).item() == pytest.approx(0)
