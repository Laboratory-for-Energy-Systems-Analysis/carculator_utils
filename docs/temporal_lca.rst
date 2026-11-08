Calendar-year lifecycle impacts
===============================

The ordinary ``calculate_impacts()`` result remains an aggregate impact per
functional unit.  An inventory can optionally retain the vehicle's cohort year
and assign its direct lifecycle events to the calendar years in which they
occur.  This is useful for questions such as: what manufacturing occurred
before a 2020 vehicle entered service, which electricity system supplied it in
each operating year, and when did replacement and end-of-life operations occur?

The feature is shared by ``carculator``, ``carculator_truck``,
``carculator_bus`` and ``carculator_two_wheeler``.  It does not change vehicle
parameters, ordinary LCIA results, inventory matrices or exports.

Basic use
---------

Construct and complete a family-specific vehicle model and inventory as usual,
then request either its schedule or its characterized temporal result::

   from carculator_utils import TemporalPolicy

   schedule = inventory.lifecycle_schedule()
   impacts = inventory.calculate_temporal_impacts()

Illustrated comparison
----------------------

The three-page brief below compares static and calendar-year climate impacts
for ICEV, BEV and FCEV cases across passenger cars, trucks and buses, plus ICEV
and BEV two-wheelers:

* :download:`Illustrated temporal-versus-static LCA brief (PDF)
  <_static/temporal_lca_illustrated.pdf>`
* :download:`Auditable case totals (CSV)
  <_static/temporal_lca_illustrated.csv>`
* :download:`Annual stage results and provenance (JSON)
  <_static/temporal_lca_illustrated.json>`

The ``year`` coordinate remains the vehicle cohort year and denotes its first
operating year. ``calendar_year`` is the year in which an event occurs. With
the default policy, glider production and final assembly occur in year -1.
Separately exposed powertrain, battery, fuel-cell, energy-storage and charger
production occurs in year -2. Operation begins in year 0, and final vehicle end
of life occurs one year after the final operating year.

For example, a 2020 vehicle with a 200,000 km lifetime and 12,000 km/year has
12,000 km assigned to every year from 2020 through 2035, 8,000 km in 2036 and
one final end-of-life event in 2037.  Annual distance always sums exactly to the
lifetime distance; the fractional final year is not discarded. Its default
powertrain and energy-system production profiles occur in 2018, while the
glider and final assembly occur in 2019 and operation begins in 2020.

Manufacturing profiles
----------------------

``TemporalPolicy`` accepts relative-year manufacturing weights.  Each
component profile must be nonnegative and sum to one. The defaults are:

.. list-table:: Default annual manufacturing order
   :header-rows: 1
   :widths: 38 22 40

   * - Component
     - Relative year
     - Interpretation
   * - Vehicle and glider fallback
     - -1
     - Final assembly and glider suppliers that can embed assembly
   * - Powertrain
     - -2
     - Separately exposed component production before final assembly
   * - Battery, fuel cell and other energy storage
     - -2
     - Energy-system production before final assembly
   * - Charger
     - -2
     - On-board or allocated external equipment before vehicle entry into use
   * - Unmatched production
     - -1
     - Falls back to the final-assembly year

At annual resolution, these offsets express ordering rather than exact factory
lead times. A custom ``manufacturing`` mapping replaces the defaults, allowing
a study to express better evidence or uncertainty::

   policy = TemporalPolicy(
       manufacturing={
           "vehicle": {-2: 0.2, -1: 0.5, 0: 0.3},
           "battery": {-1: 0.4, 0: 0.6},
       },
       operation_start_offset=0,
       end_of_life_offset=1,
       background_horizon="hold",
       maintenance_interval_years={"BEV": 2, "default": 1},
   )

   impacts = inventory.calculate_temporal_impacts(policy)

Specific component profiles take precedence over ``"vehicle"``.  The vehicle
profile is the fallback for all other manufacturing exchanges.  Negative
offsets are allowed, so the example characterizes vehicle manufacture in the
two years before the cohort year.  ``background_horizon="hold"`` uses the
nearest available characterization year outside the background horizon;
``"error"`` rejects such a request.

Maintenance frequency
---------------------

Maintenance is discrete by default.  The frequency is expressed in years and
converted independently for every vehicle cell using its assumed annual
mileage: ``interval_km = interval_years * kilometers_per_year``.  A low- and a
high-mileage vehicle therefore reach maintenance in the same operating years
while retaining different auditable distance thresholds.

The default frequencies are:

* passenger-car ICEV, HEV, PHEV and FCEV: every year;
* passenger-car BEV: every two years;
* trucks and buses, for all modelled powertrains: every year;
* combustion and electric motorcycles, bicycles and e-bikes: every year;
* electric scooters: every two years.

These defaults follow the family-level maintenance evidence rather than one
manufacturer's schedule being imposed on every vehicle.  A scalar override
applies to all cells.  A mapping is matched in order against the complete
``combined_dim`` label, powertrain, vehicle family and ``"default"``::

   all_annual = TemporalPolicy(maintenance_interval_years=1)
   selected = TemporalPolicy(
       maintenance_interval_years={"BEV": 3, "default": 1}
   )

For backward compatibility, a positive ``service_intervals`` entry expresses
an explicit distance threshold in kilometres and takes precedence over the
year frequency for that component::

   distance_based = TemporalPolicy(
       service_intervals={"maintenance": 40_000}
   )

A service exactly at an annual-distance boundary is assigned to the operating
year in which that threshold is reached.  Thus annual maintenance begins in the
cohort operating year, while a two-year interval first appears in the following
year.  Full interval events are followed by a fractional allocation in the
final operating year when required.  Per-kilometre maintenance is reconstructed
from the resolved distance interval; lifetime-total maintenance exchanges used
by some families are normalized over the same events.  Both paths reconstruct
the original aggregate inventory exactly.

Event timing
------------

The completed inventory is classified into a semantic event ledger before it
is scheduled:

* vehicle and component production is assigned to manufacturing profiles;
* driving energy, fuel supply, emissions and road burdens are multiplied by the
  exact distance in each operating year, while maintenance follows its service
  frequency;
* battery and fuel-cell replacements are placed in threshold-crossing years;
* used replacement batteries are disposed in their replacement years and the
  final battery and vehicle are disposed at end of life.

Legacy fractional replacement counts are retained.  For example, a count of
1.25 becomes one full event and one 0.25 event.  Family-specific replacement
rules are respected: distance/calendar and throughput limits are used where
available, while deliberately imposed minimum replacement counts are allocated
within the service life.

The event ledger and schedule are available for audit without running LCIA::

   events = inventory.lifecycle_events.to_dataset()
   schedule = inventory.lifecycle_schedule(policy)
   coverage = inventory.temporal_coverage(policy)

The registry proves that its independently timed pieces collapse to the same
signed direct foreground exchanges used by the aggregate inventory.  Structural
reference-product exchanges are excluded from the ledger.  The coverage report
records family, cohort and event-year ranges, event counts by stage, components,
source groups, background and electricity horizons, manufacturing profiles and
the embedded end-of-life boundary.

Annual backgrounds and electricity
----------------------------------

For every event year, the calculation interpolates the characterized supplier
factors in the inventory's ``B`` matrix.  Values beyond its horizon are either
held at the nearest endpoint or rejected according to ``background_horizon``.
The ``static`` scenario keeps characterization factors static.

Electricity is never lifetime-averaged in this optional calculation.  The
national generation trajectory is interpolated independently for every
``calendar_year`` and used for vehicle charging and electricity linked to fuel
preparation.  Its separate endpoint policy is configured with
``background_configuration["temporal electricity horizon"]`` and accepts
``"hold"`` or ``"error"``.

If the aggregate inventory uses ``"custom electricity mix"``, temporal LCIA
requires a distinct ``"temporal custom electricity mix"``.  A labelled custom
array must have exactly ``calendar_year`` and ``technology`` dimensions and
cover the requested coordinates; an unlabelled array must have the matching
shape.  Each row must be finite, nonnegative and sum to one.  This explicit
contract prevents a cohort-year mix from being silently reused as an annual
trajectory.

Output and normalization
------------------------

``calculate_temporal_impacts()`` returns these dimensions:

``impact_category, size, powertrain, year, calendar_year, lifecycle_stage,
impact, value``.

The default ``normalization="vehicle"`` reports absolute events for one
vehicle.  ``normalization="functional_unit"`` divides every annual contribution
by total lifetime service: vehicle-kilometres, passenger-kilometres or
tonne-kilometres according to the inventory's functional unit.  Summing all
calendar years, stages and source groups reproduces ordinary aggregate LCIA
when annual background factors and electricity are frozen to the aggregate
inventory's values.

Boundaries and limitations
--------------------------

This is calendar assignment, not time discounting or dynamic-LCA atmospheric
fate modelling.  Direct foreground end-of-life exchanges are timed explicitly.
End-of-life processes already embedded inside background suppliers remain with
the supplier event because the reduced background coefficients do not expose
their internal process dates.  Fuel recipes remain those selected for the
vehicle cohort; annual electricity inside their linked preparation chain is
updated, but fuel blend shares are not interpolated by operating year.

Calendar scheduling uses whole event years and exact distance in the final
partial year.  It does not infer dates within a year.  Maintenance and
component replacements represented by the vehicle model are discrete service
events; the final fractional maintenance allocation is an accounting device,
not a claim that a partial workshop visit occurs.
