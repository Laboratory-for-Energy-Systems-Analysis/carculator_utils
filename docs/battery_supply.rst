Battery supply-chain electricity
================================

``energy_storage["origin"]`` selects the electricity supply used upstream of
the traction battery. It applies to all eleven supported battery chemistries
and is shared by the car, bus, truck and two-wheeler inventories::

   model = CarModel(array, energy_storage={"origin": "FR"})
   model.set_all()
   inventory = InventoryCar(model, scenario="SSP2-NPi")
   impacts = inventory.calculate_impacts()

The existing default is ``"CN"``. Before this restoration the argument only
changed the printed summary, so activating it changes default environmental
results. Use ``energy_storage={"origin": "source"}`` to reproduce the original
geographic electricity supplies and the previous inventory behavior.

Electricity boundary
--------------------

At data-build time, the compiler traverses the complete upstream inventory and
separates purchases at the first electricity supplier encountered on each path.
It retains non-electric inputs and supplier locations. This defines a common
electricity scenario for the battery supply chain; it does not describe a
physical relocation of every mine and manufacturing plant.

The replaceable products are high-, medium- and low-voltage electricity,
including the medium-voltage products specific to aluminium and cobalt
production. Captive coal-mining electricity, railway-specific electricity,
recovered electricity for incinerator reuse, and other specialised electricity
products retain their complete source inventories. Generation technologies
also retain their complete upstream lifecycles. Electricity inside those
generator lifecycles is not recursively replaced.

The remaining battery inventory contains explicit elementary flows, including
signed emissions, resources and credits. Runtime calculations use its
same-method characterization; exports contain the underlying flows. The
compiler checks reconstruction of the complete original elementary-flow
inventory and independently checks every battery against the unchanged shipped
A/B matrices across EF and ReCiPe categories.

Brightway and openLCA retain all residual elementary exchanges. SimaPro preserves
the two waste-summary inventory indicators (hazardous and non-hazardous waste
disposed) in process audit comments, with a warning. Their characterization
factors are verified to be exactly zero across every supported EF/ReCiPe
category before this conversion. Other unrepresentable exchanges still fail;
the existing separately reported custom-noise limitation also applies.

Geography, voltage and time
---------------------------

Battery electricity uses the selected origin's annual mix from the inventory's
electricity scenario, independently of vehicle-use electricity. Photovoltaic
supply defaults to that battery origin. Electricity mixes describe domestic
generation and use the documented geographic and technology proxies in
:doc:`electricity_scenarios`.

TYNDP hydrogen-generation proxies receive a separate electrolysis supply using
the battery-origin grid. They retain the existing electricity/hydrogen feedback
assumptions and do not use the operational lifetime-average electricity market.

Delivered electricity retains separate high-, medium- and low-voltage demands.
The loss multipliers come from the existing cumulative ecoinvent 3.6 table;
missing loss geography uses RER with a warning. Network infrastructure uses the
existing carculator voltage-network proxies, accumulated to the required
voltage. These are inherited delivery assumptions, not a new national grid
infrastructure model.

Ordinary LCIA evaluates initial and replacement battery purchases using the
vehicle cohort's manufacturing-year mix. Calendar-year LCIA evaluates the
initial manufacturing profile and each replacement in its actual event year.
Its default battery manufacturing profile is two years before the cohort's
first operating year; see :doc:`temporal_lca`. Background coefficients and
electricity shares follow their respective horizon policies.

Unknown origins fail explicitly. Country aliases follow the electricity loader.
``source`` retains the original matrix recipes and precomputed coefficients;
it does not substitute a Chinese or global average electricity mix.

Custom battery electricity
--------------------------

``background_configuration["custom battery electricity mix"]`` accepts a
normalized array with rows in the inventory's year order and columns in
``inventory.electricity_technologies`` order. A labelled DataArray can use
``year`` (or ``calendar_year``) and ``technology`` dimensions. It is independent
of the operational ``custom electricity mix`` setting. A country origin is
still required for delivery losses and photovoltaic supply.

For calendar-year LCIA, provide an explicit
``temporal custom battery electricity mix`` with ``calendar_year`` and
``technology`` dimensions covering the complete lifecycle schedule. This
prevents a cohort mix from being silently reused for later replacements.
``temporal battery electricity horizon`` accepts ``hold`` (default) or ``error``.
Optional ``battery solar photovoltaic`` and
``battery solar photovoltaic country`` settings follow the corresponding
photovoltaic options for operational electricity.

Rebuilding and verification
---------------------------

Use the source environment and certified thirteen-database build described in
:doc:`background_rebuild`. The battery compiler writes a separate candidate
resource directory and never overwrites the existing IAM matrices::

   python dev/compile_battery_supply.py --project YOUR_COPIED_PROJECT \
       --workspace /tmp/carculator-iam-output \
       --output /tmp/carculator-battery-candidate --resume

The resource records the source database/build hashes, original IAM resource
hashes, voltage mapping, complete source-flow index and numerical parity
checks. It is used offline, without a Brightway runtime dependency. Review
before/after vehicle results and exported-versus-runtime LCIA before adopting
a rebuilt candidate. The isolated diagnostic in
``dev/audit_battery_origin.py`` can also reproduce the initial feasibility audit.

The :download:`recorded origin comparisons <_static/battery_origin_validation.json>`
include all eleven chemistries per kg battery and four vehicle families in
2025/2030. They use static background factors, country of use CH, and the same
completed physical vehicle for each origin comparison. Reproduce them with::

   python dev/validate_battery_supply.py --output /tmp/battery-origin-validation.json

For independent exported-LCI checks against the source Brightway database,
including all supported EF/ReCiPe categories and custom noise, run::

   python dev/validate_battery_exports.py --project YOUR_COPIED_PROJECT \
       --output /tmp/battery-export-validation.json

The :download:`recorded exported-LCI checks <_static/battery_origin_export_validation.json>`
cover four families, three origins and two years against the static source
database. Source reconstruction additionally covers all thirteen backgrounds.
