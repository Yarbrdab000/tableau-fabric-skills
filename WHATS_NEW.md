# What's New

Highlights for teams upgrading `tableau-migration`. For the full technical, release-by-release record, see [`CHANGELOG.md`](CHANGELOG.md).

---

## `tableau-migration` `v2.394.0` → `v2.430.0`

Across our 34-workbook benchmark suite (measured at **`v2.430.0`**), automatic calculation translation reached **97.4%** (`298/306` calculations, cutting manual-review formulas down to **8**, with **30 of 34 workbooks needing zero manual formula rewrites**), visual warnings dropped by **~33%** (down to **81** across all 34 workbooks), and **34/34** workbooks build into directly openable Power BI projects (`.pbip`).

### More interactive dashboards out of the box
- **Live sheet swapping:** Tableau dashboards that use a dropdown or parameter to switch between views (such as *vs. Prior Year* vs. *vs. Goal*) now switch live inside the same Power BI chart or KPI card instead of splitting into extra report tabs.
- **Dynamic grouping & titles:** Parameter-driven buckets (for example, *"Above vs. Below Goal"*) and parameter- or field-driven chart titles now update automatically when you change a slicer or parameter.
- **More faithful filtering:** Tableau's *"Apply to Selected Worksheets"* filter scoping, hidden worksheet filters (boolean flags, exclude-nulls, non-null measures), and multi-datasource workbooks now filter the exact right charts without bleeding across unrelated pages.

### Higher calculation accuracy & coverage
- **Broader automatic DAX translation:** Expanded deterministic support for dynamic table calculations (including table calcs driven by dimension switchers), complex Level of Detail (`FIXED` / `INCLUDE` / `EXCLUDE`) expressions, `DATEPARSE` date parsing, and cross-table formulas.
- **Fewer data-accuracy edge cases:** Eliminated common migration gotchas such as phantom zero rows on star schemas, daily sawtooth spikes on monthly charts, and wrong-table bindings in multi-datasource workbooks.

### Cleaner, presentation-ready layouts and visuals
- **Better spacing on dense dashboards:** Uniform page scaling keeps tight executive dashboards readable without cramped slicers, overlapping headers, or cut-off labels.
- **Upgraded visuals:** Modern horizontal and vertical Power BI KPI cards (no more tiny scrolling boxes), proportional bubble maps, cleaner stacked and clustered bar charts, aligned multi-column bar strips, readable high-contrast heatmap text, preserved Tableau number formatting, and hidden tooltip pages instead of cluttered extra tabs.

### Higher signal-to-noise in migration reports
- **Actionable warnings only:** Removed stale and false-alarm warnings on features the compiler already handles cleanly, so any remaining review flags point strictly to real items that need attention.
