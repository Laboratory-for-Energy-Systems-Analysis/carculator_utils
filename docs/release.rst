Release notes
=============

1.3.9
-----

Battery electricity is an opt-in change. With no battery electricity
setting, extraction, refining and manufacturing keep their original
suppliers. A stage-specific override changes only the stages it names.
Combined mining-and-refining operations retain their original supply unless
the separate ``mixed`` setting is used. The stage options cover the static
and all bundled prospective backgrounds. See :doc:`battery_supply` for usage.

If a 1.3.8 study relied on the implicit China mix, explicitly set
``energy_storage={"origin": "CN"}`` without a stage override to reproduce
that setting. Otherwise, recalculate saved inventory results before
comparing versions.

1.3.8
-----

Added optional calendar-year lifecycle scheduling and restored the use of
battery origin in inventory calculations and exports. See :doc:`temporal_lca`
and the changelog for details.

1.3.7
-----

Recent inventory corrections in this release:

* Use the corresponding petrol/diesel engine's existing deterioration factors
  for hybrid hot exhaust, consistently with hot-factor lookup. Preserve the
  vehicle-mileage basis and PHEV mode weighting. See :doc:`hot_emission_audit`
  for the limits of this combustion-engine ageing proxy.
* Correct FCEV buffer power and car pack mass accounting. The net fuel-cell
  contribution plus battery power covers motor shaft output divided by the
  motor/inverter efficiency, plus auxiliary DC loads. The original split is
  retained on this electrical boundary, including bus HVAC demand.
  Starter sizing preserves this power in trucks and buses. Their existing
  energy-based capacities are retained; this is not a validation of cell
  peak-power capability or a new powertrain calibration.
* Follow actual inventory links when replacing fuel-production electricity,
  including expanded upstream supply chains. Preserve embedded electricity in
  suppliers characterized only through background coefficients.
* Exclude aggregate hydrocarbon totals from inventories and carbon balances
  where the individual species are already counted; assign rural exhaust to
  immediate non-urban air.
* Correct shifted LCIA metadata fields and the units of fossil resource
  scarcity, ionising radiation and freshwater ecotoxicity without rescaling
  verified coefficients. The metadata's ``method`` now names the method group;
  use ``indicator`` for the assessment level. See :doc:`lcia_metadata`.

When upgrading from an earlier version:

* Create a Python 3.12 environment and install the updated package as described
  in :doc:`installation`. Use matching versions of the vehicle packages.
* Background coefficients now use premise 2.5.4 and ecoinvent 3.12 cutoff;
  see :doc:`background_rebuild`. Exports default to 3.12. Legacy targets
  reject suppliers without verified older links.
* Rename custom battery selections from ``NMC-523`` to ``NMC-532``. This uses
  the actual 5:3:2 inventory; existing physical and cost assumptions carry forward.
* Recalculate saved scenarios: changes to energy accounting, battery sizing,
  costs and emissions can affect results.
* Select a supported background scenario: ``SSP2-NPi``,
  ``SSP2-PkBudg1000``, ``SSP2-PkBudg650`` or ``static``. Older ``1150`` and
  ``500`` pathway labels are no longer accepted.

The :download:`changelog <../CHANGELOG.md>` lists the changes in each version.
See :doc:`validity` for calibration evidence and the scope of model validation.
