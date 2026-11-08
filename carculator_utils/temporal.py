"""Calendar-year lifecycle schedules and semantic inventory event contracts.

The ordinary inventory remains an aggregate per functional unit.  This module
contains the independent scheduling primitives needed to assign its foreground
events to calendar years without changing that established calculation.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from numbers import Integral, Real
from typing import Hashable, Mapping

import numpy as np
import xarray as xr

LIFECYCLE_STAGES = (
    "manufacturing",
    "use",
    "maintenance",
    "replacement",
    "end of life",
)
QUANTITY_BASES = ("per vehicle", "per kilometre")


DEFAULT_COMPONENT_MANUFACTURING_PROFILES = {
    "vehicle": {-1: 1.0},
    "glider": {-1: 1.0},
    "powertrain": {-2: 1.0},
    "battery": {-2: 1.0},
    "fuel cell": {-2: 1.0},
    "energy storage": {-2: 1.0},
    "charger": {-2: 1.0},
}


def _default_manufacturing() -> dict[str, dict[int, float]]:
    return {
        component: dict(profile)
        for component, profile in DEFAULT_COMPONENT_MANUFACTURING_PROFILES.items()
    }


def _default_service_intervals() -> dict[str, float]:
    return {}


DEFAULT_MAINTENANCE_INTERVAL_YEARS = {
    "car": {"default": 1.0, "BEV": 2.0},
    "truck": {"default": 1.0},
    "bus": {"default": 1.0},
    "two-wheeler": {"default": 1.0, "electric scooter": 2.0},
}


@dataclass(frozen=True)
class TemporalPolicy:
    """Validated calendar conventions for one temporal calculation.

    ``manufacturing`` maps semantic component names to relative-year weights.
    A component may be spread over several years, but its weights must sum to
    one. Year zero is the cohort's first operating year. The default assigns
    final vehicle assembly, glider suppliers and unmatched production to year
    -1, while separately exposed powertrain, battery, fuel-cell, energy-storage
    and charger production use year -2. This is an annual ordering convention,
    not a claim that every component has a two-year factory lead time.
    ``maintenance_interval_years=None`` selects the inventory family's
    defaults. A scalar applies to every cell; a mapping is resolved by full
    vehicle label, powertrain, family and ``"default"``. Explicit kilometre
    thresholds in ``service_intervals`` take precedence.
    """

    manufacturing: Mapping[str, Mapping[int, float]] = field(
        default_factory=_default_manufacturing
    )
    operation_start_offset: int = 0
    end_of_life_offset: int = 1
    background_horizon: str = "hold"
    service_intervals: Mapping[str, float] = field(
        default_factory=_default_service_intervals
    )
    maintenance_interval_years: Real | Mapping[str, Real] | None = None

    def __post_init__(self):
        for name, value in (
            ("operation_start_offset", self.operation_start_offset),
            ("end_of_life_offset", self.end_of_life_offset),
        ):
            if isinstance(value, bool) or not isinstance(value, Integral):
                raise ValueError(f"{name} must be an integer number of years.")
        if self.end_of_life_offset < 0:
            raise ValueError("end_of_life_offset must be nonnegative.")
        if self.background_horizon not in ("hold", "error"):
            raise ValueError("background_horizon must be 'hold' or 'error'.")
        if not isinstance(self.manufacturing, Mapping) or not self.manufacturing:
            raise ValueError("manufacturing must define at least one component.")
        copied = {}
        for component, profile in self.manufacturing.items():
            if not isinstance(component, str) or not component.strip():
                raise ValueError(
                    "Manufacturing component names must be nonempty strings."
                )
            if not isinstance(profile, Mapping) or not profile:
                raise ValueError(
                    f"Manufacturing component {component!r} needs relative-year weights."
                )
            weights = {}
            for offset, weight in profile.items():
                if isinstance(offset, bool) or not isinstance(offset, Integral):
                    raise ValueError(
                        f"Manufacturing offset for {component!r} must be an integer."
                    )
                if (
                    isinstance(weight, bool)
                    or not isinstance(weight, Real)
                    or not np.isfinite(weight)
                    or weight < 0
                ):
                    raise ValueError(
                        f"Manufacturing weight for {component!r} must be finite and nonnegative."
                    )
                weights[int(offset)] = float(weight)
            if not np.isclose(sum(weights.values()), 1, rtol=0, atol=1e-12):
                raise ValueError(
                    f"Manufacturing weights for {component!r} must sum to one."
                )
            copied[component] = weights
        # Own the nested mappings so caller mutation cannot change a policy.
        object.__setattr__(self, "manufacturing", copied)
        services = {}
        if not isinstance(self.service_intervals, Mapping):
            raise ValueError("service_intervals must map components to kilometres.")
        for component, interval in self.service_intervals.items():
            if not isinstance(component, str) or not component.strip():
                raise ValueError("Service component names must be nonempty strings.")
            if (
                isinstance(interval, bool)
                or not isinstance(interval, Real)
                or not np.isfinite(interval)
                or interval <= 0
            ):
                raise ValueError(
                    f"Service interval for {component!r} must be finite and positive."
                )
            services[component] = float(interval)
        object.__setattr__(self, "service_intervals", services)
        maintenance = self.maintenance_interval_years
        if maintenance is None:
            return
        if isinstance(maintenance, Mapping):
            copied_maintenance = {}
            for selector, interval in maintenance.items():
                if not isinstance(selector, str) or not selector.strip():
                    raise ValueError(
                        "Maintenance interval selectors must be nonempty strings."
                    )
                copied_maintenance[selector] = _positive_interval(
                    interval, f"Maintenance interval for {selector!r}"
                )
            if not copied_maintenance:
                raise ValueError(
                    "maintenance_interval_years mappings must not be empty."
                )
            object.__setattr__(self, "maintenance_interval_years", copied_maintenance)
            return
        object.__setattr__(
            self,
            "maintenance_interval_years",
            _positive_interval(maintenance, "maintenance_interval_years"),
        )


def _positive_interval(value, label):
    if (
        isinstance(value, bool)
        or not isinstance(value, Real)
        or not np.isfinite(value)
        or value <= 0
    ):
        raise ValueError(f"{label} must be finite and positive.")
    return float(value)


def _split_vehicle_label(label: Hashable) -> tuple[str, str]:
    """Return size and powertrain from the stable combined-dimension label."""
    parts = str(label).rsplit(" - ", 1)
    return (parts[0], parts[1]) if len(parts) == 2 else (str(label), "")


def resolve_maintenance_interval_years(
    array: xr.DataArray,
    vehicle_family: str,
    policy: TemporalPolicy,
) -> xr.DataArray:
    """Resolve maintenance frequency for every vehicle cell.

    ``None`` selects the evidence-based family defaults. A scalar policy value
    applies to all cells. A mapping is resolved from most to least specific:
    full ``combined_dim`` label, powertrain, vehicle family, then ``default``.
    """
    array = _validate_schedule_array(array)
    cell_dims = ("value", "combined_dim", "year")
    template = array.sel(parameter="kilometers per year", drop=True).transpose(
        *cell_dims
    )
    configured = policy.maintenance_interval_years
    resolved = xr.full_like(template, np.nan, dtype=float)
    family = str(vehicle_family)

    for label in array.combined_dim.values:
        size, powertrain = _split_vehicle_label(label)
        if configured is None:
            family_defaults = DEFAULT_MAINTENANCE_INTERVAL_YEARS.get(family)
            if family_defaults is None:
                continue
            interval = family_defaults["default"]
            if family == "car" and powertrain == "BEV":
                interval = family_defaults["BEV"]
            elif (
                family == "two-wheeler"
                and powertrain == "BEV"
                and "scooter" in size.lower()
            ):
                interval = family_defaults["electric scooter"]
        elif isinstance(configured, Mapping):
            selectors = (str(label), powertrain, family, "default")
            interval = next(
                (configured[key] for key in selectors if key in configured), np.nan
            )
        else:
            interval = configured
        resolved.loc[dict(combined_dim=label)] = interval

    return resolved


@dataclass(frozen=True)
class LifecycleEvent:
    """One semantically classified direct foreground exchange."""

    supplier: Hashable
    consumer: Hashable
    stage: str
    component: str
    source_group: str
    basis: str
    timing: str
    amount: xr.DataArray
    embedded: bool = False
    note: str = ""


class LifecycleEventRegistry:
    """Collect labelled events without changing the aggregate inventory.

    Amounts use the inventory's ``value, combined_dim, year`` cell coordinates.
    A registry can therefore prove that independently timed pieces collapse to
    the same signed foreground exchanges used by the established calculation.
    """

    def __init__(self, array: xr.DataArray):
        array = _validate_schedule_array(array)
        self._template = xr.zeros_like(
            array.isel(parameter=0, drop=True).transpose(
                "value", "combined_dim", "year"
            ),
            dtype=float,
        )
        self._events: list[LifecycleEvent] = []

    @property
    def events(self) -> tuple[LifecycleEvent, ...]:
        return tuple(self._events)

    def _align_amount(self, amount) -> xr.DataArray:
        if isinstance(amount, xr.DataArray):
            unexpected = set(amount.dims) - set(self._template.dims)
            if unexpected:
                raise ValueError(
                    f"Lifecycle event amount has unexpected dimensions: {sorted(unexpected)}."
                )
            aligned = amount.astype(float).reset_coords(drop=True)
            for dim in aligned.dims:
                unknown = set(aligned[dim].values) - set(self._template[dim].values)
                if unknown:
                    raise ValueError(
                        f"Lifecycle event amount has unknown {dim} coordinates: {sorted(unknown)}."
                    )
            aligned = aligned.reindex(
                {dim: self._template[dim] for dim in aligned.dims}, fill_value=0
            ).broadcast_like(self._template)
        else:
            values = np.asarray(amount, dtype=float)
            if values.ndim == 0:
                aligned = xr.full_like(self._template, float(values))
            elif values.shape == self._template.shape:
                aligned = xr.DataArray(
                    values,
                    dims=self._template.dims,
                    coords=self._template.coords,
                )
            else:
                raise ValueError(
                    "Unlabelled lifecycle event amounts must be scalar or match "
                    f"shape {self._template.shape}."
                )
        if not np.isfinite(aligned.values).all():
            raise ValueError("Lifecycle event amounts must be finite.")
        return aligned.transpose(*self._template.dims).copy(deep=True)

    def register(
        self,
        *,
        supplier: Hashable,
        consumer: Hashable,
        amount,
        stage: str,
        component: str,
        source_group: str,
        basis: str,
        timing: str,
        embedded: bool = False,
        note: str = "",
    ) -> LifecycleEvent:
        """Register a signed exchange and its lifecycle semantics."""
        for label, value in (
            ("component", component),
            ("source_group", source_group),
            ("timing", timing),
        ):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"Lifecycle event {label} must be a nonempty string.")
        if stage not in LIFECYCLE_STAGES:
            raise ValueError(f"Lifecycle stage must be one of {LIFECYCLE_STAGES}.")
        if basis not in QUANTITY_BASES:
            raise ValueError(
                f"Lifecycle quantity basis must be one of {QUANTITY_BASES}."
            )
        if not isinstance(embedded, (bool, np.bool_)):
            raise ValueError("Lifecycle event embedded flag must be boolean.")
        try:
            hash(supplier)
            hash(consumer)
        except TypeError as error:
            raise ValueError(
                "Lifecycle event supplier and consumer must be hashable."
            ) from error
        event = LifecycleEvent(
            supplier=supplier,
            consumer=consumer,
            stage=stage,
            component=component,
            source_group=source_group,
            basis=basis,
            timing=timing,
            amount=self._align_amount(amount),
            embedded=bool(embedded),
            note=note,
        )
        self._events.append(event)
        return event

    def collapse(self) -> dict[tuple[Hashable, Hashable, str], xr.DataArray]:
        """Sum timed pieces back to signed aggregate foreground exchanges."""
        result = {}
        for event in self._events:
            key = (event.supplier, event.consumer, event.basis)
            if key not in result:
                result[key] = xr.zeros_like(self._template)
            result[key] = result[key] + event.amount
        return result

    def assert_conserves(
        self,
        expected: Mapping[tuple[Hashable, Hashable, str], xr.DataArray],
        *,
        rtol=1e-7,
        atol=1e-12,
    ) -> None:
        """Require registered events to reproduce an authoritative edge ledger."""
        actual = self.collapse()
        if set(actual) != set(expected):
            raise ValueError(
                "Lifecycle event edges differ from the aggregate inventory: "
                f"missing={sorted(set(expected) - set(actual), key=repr)!r}, "
                f"unexpected={sorted(set(actual) - set(expected), key=repr)!r}."
            )
        for key, values in expected.items():
            reference = self._align_amount(values)
            try:
                xr.testing.assert_allclose(actual[key], reference, rtol=rtol, atol=atol)
            except AssertionError as error:
                raise ValueError(
                    f"Lifecycle events do not conserve aggregate exchange {key!r}."
                ) from error

    def to_dataset(self) -> xr.Dataset:
        """Return the event ledger as an auditable labelled dataset."""
        if self._events:
            amount = xr.concat(
                [event.amount for event in self._events],
                dim=xr.IndexVariable("event", np.arange(len(self._events))),
            )
        else:
            amount = self._template.expand_dims(event=[])
        metadata = {}
        for name in (
            "supplier",
            "consumer",
            "stage",
            "component",
            "source_group",
            "basis",
            "timing",
            "embedded",
            "note",
        ):
            values = np.empty(len(self._events), dtype=object)
            values[:] = [getattr(event, name) for event in self._events]
            metadata[name] = ("event", values)
        return xr.Dataset(
            {"amount": amount},
            coords=metadata,
            attrs={
                "amount_sign": "inventory matrix sign convention",
                "year_meaning": "vehicle cohort or first-use year",
                "coverage": "direct foreground exchanges registered by vehicle inventories",
            },
        )


def _validate_schedule_array(array: xr.DataArray) -> xr.DataArray:
    required_dims = {"value", "combined_dim", "parameter", "year"}
    if set(array.dims) != required_dims:
        raise ValueError(
            "Temporal scheduling requires dimensions value, combined_dim, parameter and year."
        )
    required_parameters = {
        "lifetime kilometers",
        "kilometers per year",
        "TtW energy",
    }
    missing = required_parameters - set(array.parameter.values.tolist())
    if missing:
        raise ValueError(
            f"Temporal scheduling is missing parameters: {sorted(missing)}."
        )
    years = np.asarray(array.year.values)
    if years.dtype.kind not in "iu" or len(np.unique(years)) != len(years):
        raise ValueError("Cohort years must be unique integers.")
    return array.transpose("value", "combined_dim", "year", "parameter")


def _cell_context(array, index):
    dims = ("value", "combined_dim", "year")
    return {dim: array.coords[dim].values[pos] for dim, pos in zip(dims, index)}


def _broadcast_cell_value(value, template):
    """Return a scalar, ndarray or labelled value on vehicle-cell dimensions."""
    cell_dims = ("value", "combined_dim", "year")
    if isinstance(value, xr.DataArray):
        unexpected = set(value.dims) - set(cell_dims)
        if unexpected:
            raise ValueError(
                f"Cell interval has unexpected dimensions: {sorted(unexpected)}."
            )
        return value.broadcast_like(template).transpose(*cell_dims)
    values = np.asarray(value, dtype=float)
    if values.ndim == 0:
        return xr.full_like(template, float(values), dtype=float)
    if values.shape != template.shape:
        raise ValueError(
            f"Cell interval shape {values.shape} does not match {template.shape}."
        )
    return xr.DataArray(values, dims=cell_dims, coords=template.coords)


def _replacement_schedule(total, interval, annual, start_year, calendar_years):
    """Place legacy fractional replacement amounts in threshold-crossing years."""
    result = np.zeros(len(calendar_years), dtype=float)
    if total <= 0:
        return result
    if not np.isfinite(interval) or interval <= 0:
        raise ValueError("Active replacements require a finite positive interval.")
    remaining = float(total)
    event = 1
    while remaining > 1e-12:
        amount = min(1.0, remaining)
        # Attribute an event to the operating year in which its distance
        # threshold is crossed. Exact year boundaries belong to the preceding
        # operating interval, consistently with annual distance accounting.
        event_year = start_year + max(0, int(np.ceil(event * interval / annual)) - 1)
        position = np.searchsorted(calendar_years, event_year)
        if position >= len(calendar_years):
            raise ValueError(
                "Replacement count and interval place an event after vehicle end of life."
            )
        result[position] += amount
        remaining -= amount
        event += 1
    return result


def _service_schedule(lifetime, interval, annual, start_year, calendar_years):
    """Return full threshold services plus a final fractional allocation."""
    result = np.zeros(len(calendar_years), dtype=float)
    complete = int(np.floor(lifetime / interval + 1e-12))
    for event in range(1, complete + 1):
        event_year = start_year + max(0, int(np.ceil(event * interval / annual)) - 1)
        result[np.searchsorted(calendar_years, event_year)] += 1
    residual = lifetime / interval - complete
    if residual > 1e-12:
        final_year = start_year + max(0, int(np.ceil(lifetime / annual)) - 1)
        result[np.searchsorted(calendar_years, final_year)] += residual
    return result


def build_lifecycle_schedule(
    array: xr.DataArray,
    policy: TemporalPolicy | None = None,
    *,
    service_year_intervals: (
        Mapping[str, xr.DataArray | np.ndarray | float] | None
    ) = None,
    replacement_intervals: (
        Mapping[str, xr.DataArray | np.ndarray | float] | None
    ) = None,
) -> xr.Dataset:
    """Build an auditable whole-vehicle calendar schedule.

    The input is the inventory-formatted vehicle array with axes ``value``,
    ``combined_dim``, ``parameter`` and cohort ``year``.  Annual distance sums
    exactly to lifetime kilometres, including a fractional final operating
    year. Replacement arrays contain physical or allocational component counts;
    the caller supplies their distance intervals and names.

    ``service_year_intervals`` values must broadcast to the vehicle cells and
    are converted to distance thresholds using each cell's assumed annual
    mileage. Explicit kilometre thresholds in ``policy.service_intervals``
    take precedence for a component.

    ``replacement_intervals`` values must broadcast to the vehicle cells. A
    matching ``"<name> lifetime replacements"`` parameter supplies the total
    count. This keeps timing derivation explicit for components such as fuel
    cells whose operating-hour interval is not recoverable from the inventory
    array alone.
    """
    policy = TemporalPolicy() if policy is None else policy
    if not isinstance(policy, TemporalPolicy):
        raise TypeError("policy must be a TemporalPolicy.")
    array = _validate_schedule_array(array)
    cell_dims = ("value", "combined_dim", "year")
    cell_coords = {dim: array.coords[dim].values for dim in cell_dims}
    active = array.sel(parameter="TtW energy", drop=True) > 0
    lifetime = array.sel(parameter="lifetime kilometers", drop=True).astype(float)
    annual = array.sel(parameter="kilometers per year", drop=True).astype(float)
    invalid = active & (
        ~np.isfinite(lifetime) | ~np.isfinite(annual) | (lifetime <= 0) | (annual <= 0)
    )
    if bool(invalid.any()):
        index = tuple(np.argwhere(invalid.values)[0])
        raise ValueError(
            "Active vehicles require finite positive lifetime kilometres and "
            f"kilometres per year: {_cell_context(array, index)}."
        )

    safe_lifetime = lifetime.where(active, 0)
    safe_annual = annual.where(active, 1)
    duration = np.ceil(safe_lifetime / safe_annual).astype(int)
    cohort = np.broadcast_to(np.asarray(array.year.values)[None, None, :], active.shape)
    start = cohort + policy.operation_start_offset
    final_use = start + np.maximum(duration.values - 1, 0)
    end_of_life = final_use + policy.end_of_life_offset

    manufacturing_offsets = [
        offset for profile in policy.manufacturing.values() for offset in profile
    ]
    minimum = min(int(cohort.min()) + min(manufacturing_offsets), int(start.min()))
    maximum = max(int(end_of_life.max()), int(start.max()))
    calendar_years = np.arange(minimum, maximum + 1, dtype=int)
    shape = (*active.shape, len(calendar_years))
    annual_distance = np.zeros(shape, dtype=float)
    eol = np.zeros(shape, dtype=float)

    for index in np.ndindex(active.shape):
        if not active.values[index]:
            continue
        remaining = float(lifetime.values[index])
        year = int(start[index])
        while remaining > 1e-12:
            amount = min(float(annual.values[index]), remaining)
            annual_distance[(*index, np.searchsorted(calendar_years, year))] = amount
            remaining -= amount
            year += 1
        eol[(*index, np.searchsorted(calendar_years, int(end_of_life[index])))] = 1

    components = list(policy.manufacturing)
    manufacturing = np.zeros(
        (len(components), len(array.year), len(calendar_years)), dtype=float
    )
    for c, component in enumerate(components):
        for y, year in enumerate(array.year.values):
            for offset, weight in policy.manufacturing[component].items():
                manufacturing[c, y, np.searchsorted(calendar_years, year + offset)] = (
                    weight
                )

    data_vars = {
        "annual_distance": (
            (*cell_dims, "calendar_year"),
            annual_distance,
        ),
        "end_of_life": ((*cell_dims, "calendar_year"), eol),
        "manufacturing_share": (
            ("component", "year", "calendar_year"),
            manufacturing,
        ),
        "lifetime_years": (cell_dims, (safe_lifetime / safe_annual).values),
        "operation_start_year": (cell_dims, start),
        "final_use_year": (cell_dims, final_use),
        "end_of_life_year": (cell_dims, end_of_life),
    }
    service_year_intervals = service_year_intervals or {}
    invalid_names = [
        name
        for name in service_year_intervals
        if not isinstance(name, str) or not name.strip()
    ]
    if invalid_names:
        raise ValueError("Service component names must be nonempty strings.")
    service_components = list(policy.service_intervals)
    service_components.extend(
        name for name in service_year_intervals if name not in service_components
    )
    service_events = np.zeros((len(service_components), *shape), dtype=float)
    service_interval_km = np.full((len(service_components), *active.shape), np.nan)
    service_interval_years = np.full_like(service_interval_km, np.nan)
    for service_index, name in enumerate(service_components):
        if name in policy.service_intervals:
            interval = xr.full_like(annual, policy.service_intervals[name])
        else:
            years = _broadcast_cell_value(service_year_intervals[name], annual)
            invalid_service = active & (~np.isfinite(years) | (years <= 0))
            if bool(invalid_service.any()):
                index = tuple(np.argwhere(invalid_service.values)[0])
                raise ValueError(
                    f"Invalid {name} service interval at "
                    f"{_cell_context(array, index)}."
                )
            interval = years * annual
            service_interval_years[service_index] = years.values
        service_interval_km[service_index] = interval.values
        for index in np.ndindex(active.shape):
            if not active.values[index]:
                continue
            service_events[(service_index, *index)] = _service_schedule(
                float(lifetime.values[index]),
                float(interval.values[index]),
                float(annual.values[index]),
                int(start[index]),
                calendar_years,
            )
    data_vars["service_event"] = (
        ("service_component", *cell_dims, "calendar_year"),
        service_events,
    )
    data_vars["service_interval_km"] = (
        ("service_component", *cell_dims),
        service_interval_km,
    )
    data_vars["service_interval_years"] = (
        ("service_component", *cell_dims),
        service_interval_years,
    )
    replacement_intervals = replacement_intervals or {}
    for name, supplied_interval in replacement_intervals.items():
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Replacement names must be nonempty strings.")
        parameter = f"{name} lifetime replacements"
        if parameter not in array.parameter.values:
            raise ValueError(f"Replacement parameter {parameter!r} is unavailable.")
        total = array.sel(parameter=parameter, drop=True).astype(float)
        interval = _broadcast_cell_value(supplied_interval, total)
        invalid_replacement = active & (
            ~np.isfinite(total)
            | (total < 0)
            | ((total > 0) & (~np.isfinite(interval) | (interval <= 0)))
        )
        if bool(invalid_replacement.any()):
            index = tuple(np.argwhere(invalid_replacement.values)[0])
            raise ValueError(
                f"Invalid {name} replacement count or interval at "
                f"{_cell_context(array, index)}."
            )
        scheduled = np.zeros(shape, dtype=float)
        for index in np.ndindex(active.shape):
            if not active.values[index] or total.values[index] <= 0:
                continue
            scheduled[index] = _replacement_schedule(
                total.values[index],
                interval.values[index],
                annual.values[index],
                int(start[index]),
                calendar_years,
            )
        data_vars[f"{name}_replacement"] = (
            (*cell_dims, "calendar_year"),
            scheduled,
        )
        data_vars[f"{name}_replacement_interval_km"] = (
            cell_dims,
            interval.values,
        )

    result = xr.Dataset(
        data_vars,
        coords={
            **cell_coords,
            "calendar_year": calendar_years,
            "component": components,
            "service_component": service_components,
        },
        attrs={
            "calendar_year_meaning": "year in which a lifecycle event occurs",
            "year_meaning": "vehicle cohort or first-use year",
            "fractional_final_year": "exact remaining lifetime distance",
            "background_horizon": policy.background_horizon,
            "operation_start_offset": policy.operation_start_offset,
            "end_of_life_offset": policy.end_of_life_offset,
        },
    )
    # These are implementation invariants as well as useful public guarantees.
    xr.testing.assert_allclose(
        result.annual_distance.sum("calendar_year"), safe_lifetime
    )
    if bool((result.end_of_life.sum("calendar_year") != active.astype(float)).any()):
        raise AssertionError(
            "End-of-life schedule does not contain one event per vehicle."
        )
    return result
