"""Assemble a complete, Fabric-deployable semantic model DEFINITION from a Tableau ``.tds``.

This is the Tier-1 orchestrator that ties the offline cores together into a single
deployable artifact:

    parse_tds  ->  select_storage_mode  ->  typed tables (M / DirectLake)
               ->  translate calcs -> DAX measures (formulas preserved)
               ->  model / database / expressions / relationships
               ->  the Fabric **SemanticModel** item definition (TMDL parts + .platform + .pbism)

It is pure and offline: it returns an in-memory ``dict`` of ``{relative_path: text}`` (the
exact layout Fabric's *Get/Update Semantic Model Definition* API expects). The caller either
writes the files to a ``<Name>.SemanticModel`` folder (for a ``.pbip`` / git) or base64-encodes
each part into the Fabric ``createOrUpdate`` payload (see ``fabric_definition_payload``).

Storage paths:
* **Import / DirectQuery** (direct-to-upstream): tables use ``= m`` partitions from
  ``connection_to_m.emit_table_tmdl_m``; connection parameters become named expressions.
* **Needs-storage-decision fallback** (``mode is None``): the shape can't be rebuilt
  direct-to-source, so it is reported as a fallback (default: land as Import direct-to-source).
  DirectLake is an explicit opt-in -- ``assemble_directlake_model`` reuses the import-model
  generators after data is landed as Delta -- never auto-selected.

Credentials are never embedded. Anything outside the safe subset stays an inert ``= 0`` stub
with its original formula preserved as a ``TableauFormula`` annotation.
"""
from __future__ import annotations

import copy
import dataclasses
import os
import re

try:  # package or scripts-on-path
    from .connection_to_m import (
        build_m_field_resolver,
        clean_col,
        connection_details_for_bind,
        connection_parameter_specs,
        connection_parameter_suffixes,
        emit_connection_parameters,
        emit_table_tmdl_m,
        extract_bundled_flatfile,
        m_partition_review_reason,
        make_csv_unique_fn,
        extract_calcs,
        parse_tds,
        reconcile_flatfile_headers,
        read_flatfile_headers,
        resolve_relationship_cardinality,
        workbook_datasources,
        AmbiguousDatasourceError,
    )
    from .storage_mode import (select_storage_mode, FALLBACK_LAND_TO_DELTA,
                               FALLBACK_NEEDS_DECISION, FLAT_FILE_CLASSES)
    from .calc_to_dax import (
        translate_tableau_calc_to_dax,
        translate_tableau_calc_to_dax_typed,
        related_fixed_lod_shape, translate_related_fixed_lod,
        translate_tableau_calc_to_column_dax,
        translate_tableau_calc_to_column_dax_typed,
        translate_aggregated_param_row_calc,
        translate_param_dispatcher_calc,
        is_param_dispatcher_calc,
        extract_literal_string_buckets,
        suggest_assisted_dax,
        field_references,
        date_attribute_binding,
        build_table_adjacency,
        build_filter_propagation_graph,
        _INLINE_REF_SENTINEL,
    )
    from .translation_router import classify_fallback
    from . import tmdl_generate as T
    from .parameters import (
        parse_parameters,
        emit_field_parameters,
        emit_value_parameters,
        param_bucket_table_tmdl,
        field_locator_from_resolver,
        _safe_filename as _safe_param_tmdl_filename,
    )
    from .table_calc_to_dax import (
        translate_table_calc_usage,
        translate_unplaced_percent_diff,
        extract_percent_diff_base,
    )
    from .workbook_table_calcs import extract_table_calc_usages, extract_implicit_count_tables
    from .workbook_calc_usage import extract_calc_outer_aggs
    from .date_window_flag import build_date_window_flags
    from .openability_gate import check_model_openability, forwarded_value_source
    from . import linguistic as L
except ImportError:
    from connection_to_m import (
        build_m_field_resolver,
        clean_col,
        connection_details_for_bind,
        connection_parameter_specs,
        connection_parameter_suffixes,
        emit_connection_parameters,
        emit_table_tmdl_m,
        extract_bundled_flatfile,
        m_partition_review_reason,
        make_csv_unique_fn,
        extract_calcs,
        parse_tds,
        reconcile_flatfile_headers,
        read_flatfile_headers,
        resolve_relationship_cardinality,
        workbook_datasources,
        AmbiguousDatasourceError,
    )
    from storage_mode import (select_storage_mode, FALLBACK_LAND_TO_DELTA,
                              FALLBACK_NEEDS_DECISION, FLAT_FILE_CLASSES)
    from calc_to_dax import (
        translate_tableau_calc_to_dax,
        translate_tableau_calc_to_dax_typed,
        related_fixed_lod_shape, translate_related_fixed_lod,
        translate_tableau_calc_to_column_dax,
        translate_tableau_calc_to_column_dax_typed,
        translate_aggregated_param_row_calc,
        translate_param_dispatcher_calc,
        is_param_dispatcher_calc,
        extract_literal_string_buckets,
        suggest_assisted_dax,
        field_references,
        date_attribute_binding,
        build_table_adjacency,
        build_filter_propagation_graph,
        _INLINE_REF_SENTINEL,
    )
    from translation_router import classify_fallback
    import tmdl_generate as T
    from parameters import (
        parse_parameters,
        emit_field_parameters,
        emit_value_parameters,
        param_bucket_table_tmdl,
        field_locator_from_resolver,
        _safe_filename as _safe_param_tmdl_filename,
    )
    from table_calc_to_dax import (
        translate_table_calc_usage,
        translate_unplaced_percent_diff,
        extract_percent_diff_base,
    )
    from workbook_table_calcs import extract_table_calc_usages, extract_implicit_count_tables
    from workbook_calc_usage import extract_calc_outer_aggs
    from date_window_flag import build_date_window_flags
    from openability_gate import check_model_openability, forwarded_value_source
    import linguistic as L


def dax_safe_measure_name(name):
    """A measure name that can actually be REFERENCED in DAX. Pure, deterministic, idempotent.

    Tableau names an unnamed calc after its own formula, so a measure can land called
    ``SUM([Sales])-SUM([Sales Target].[Sales Target])``. TMDL round-trips that happily and every
    structural gate passes -- but ``[`` and ``]`` DELIMIT AN IDENTIFIER in DAX, so any query that
    references the measure by name dies with ``Invalid token, Line 8, Offset 66, ]`` far from the
    cause. It is latent while the measure is a stub and becomes a hard failure the moment someone
    authors real DAX for it or a visual binds it by name.

    Brackets are removed rather than substituted: ``SUM(Sales)-SUM(Sales Target.Sales Target)`` is
    what a person would have called it anyway, whereas swapping in parentheses keeps the noise
    without the meaning. Stripping can make two distinct names collide, which is safe here because
    the emitter already de-duplicates measure names (see ``_gen_measure``). The original is always
    preserved verbatim on the ``TableauFormula`` annotation, so nothing is lost. Trim outer
    whitespace on every path, matching the emitted declaration and all dependent references.
    """
    text = str(name or "").strip()
    if "[" not in text and "]" not in text:
        return text
    cleaned = text.replace("[", "").replace("]", "")
    # Collapse whitespace the removal may have doubled up, and never return an empty name.
    cleaned = " ".join(cleaned.split())
    return cleaned or text


def _table_display(rel):
    return rel.get("name") or rel.get("item") or "Table"


def _linguistic_fields(descriptor):
    """``(entity, property, model_column, caption)`` tuples for every real source column.

    Mirrors the column-emission loop in ``assemble_import_model``: only physical ``table`` /
    ``custom_sql`` relations that carry columns contribute, so generated tables (the Date
    dimension, ``_Measures``) and calculated columns never appear. ``entity`` is the model table
    display name (ConceptualEntity), ``property`` and ``model_column`` are the emitted TMDL column
    name (ConceptualProperty), and ``caption`` is the Tableau display name (``local_name``) that
    may become a Q&A synonym. A column missing either an emitted name or a caption is skipped.
    """
    fields = []
    for rel in (descriptor or {}).get("relations", []):
        if rel.get("kind") not in ("table", "custom_sql"):
            continue
        entity = _table_display(rel)
        for c in rel.get("columns") or []:
            model_name = c.get("model_name") or c.get("remote_name")
            caption = c.get("local_name") or c.get("remote_name")
            if not model_name or not caption:
                continue
            fields.append((entity, model_name, model_name, caption))
    return fields


def _gate_flatfile_headers(descriptor, flatfile_path=None):
    """Best-effort ``{table_display: [physical_header, ...]}`` for the openability gate's
    physical-header check. Reads the actual landed flat file per relation (CSV first line /
    single-sheet Excel); fully fail-safe -- any relation without a readable header is simply
    omitted so the gate's ``typed_columns_in_header`` check skips it rather than mis-firing.
    """
    headers = {}
    try:
        for rel in (descriptor or {}).get("relations", []):
            path = rel.get("flatfile_path") or flatfile_path
            if not path:
                continue
            hs = read_flatfile_headers(path, sheet=rel.get("excel_sheet"), relation=rel)
            if hs:
                headers[_table_display(rel)] = hs
    except Exception:
        return {}
    return headers


# Fixed calendar span for a DirectQuery Date table (see _build_date_dimension). A wide, static,
# self-contained window so the calculated table always processes; override via date_range=.
_DEFAULT_DQ_DATE_RANGE = (2015, 2035)


def _build_ci_field_index(descriptor, resolve_field):
    """A ``lower(caption) -> [(table, column, type), ...]`` index for case-insensitive
    fallback resolution of model-object field tokens.

    Each distinct Tableau caption present in the descriptor is resolved with the EXACT
    resolver (so the resolver's own unambiguity rules are inherited rather than
    reimplemented), then grouped by its lowercased form. A lowercase key that maps to more
    than one distinct target is ambiguous and the fallback will decline it.
    """
    index = {}
    seen = set()
    for rel in descriptor.get("relations", []):
        if rel.get("kind") not in ("table", "custom_sql"):
            continue
        for col in rel.get("columns", []):
            cap = col.get("local_name") or col.get("remote_name")
            if not cap or cap in seen:
                continue
            seen.add(cap)
            target = resolve_field(cap)
            if not target:
                continue
            bucket = index.setdefault(cap.strip().lower(), [])
            if target not in bucket:
                bucket.append(target)
    return index


def _expression_names(descriptor):
    """The model's M parameter names, in query order.

    Derived from ``connection_parameter_specs`` -- the SAME function that writes the definitions --
    so ``model.tmdl``'s ``PBI_QueryOrder`` can never disagree with ``expressions.tmdl`` about which
    parameters exist. It previously guessed from raw descriptor keys and got both directions wrong
    on a Snowflake source: it declared a ``Database`` that is never defined (Snowflake reaches its
    database by navigation) and omitted the ``Warehouse`` that is.
    """
    names = [name for name, _value, _todo in connection_parameter_specs(descriptor)]
    if descriptor.get("flatfile_source_folder"):
        names.append("SourceFolder")
    return names


def _generate_model_tmdl_import(table_names, expression_names, role_names=None):
    """A minimal valid ``model.tmdl`` for an Import / DirectQuery model.

    Mirrors the proven model header but drops the DirectLake-specific tooling
    annotation. Tables are declared with ``ref table`` (declaration order); named
    expressions (connection parameters) are listed in ``PBI_QueryOrder`` when present.
    Security ``role`` objects (each in its own file) are referenced with ``ref role``.
    """
    refs = "\n".join(f"ref table {T.q(t)}" for t in table_names)
    if role_names:
        refs += "\n" + "\n".join(f"ref role {T.q(r)}" for r in role_names)
    query_order = ""
    if expression_names:
        items = ",".join(f'"{n}"' for n in expression_names)
        query_order = f"annotation PBI_QueryOrder = [{items}]\n\n"
    return (
        "model Model\n"
        "\tculture: en-US\n"
        "\tdefaultPowerBIDataSourceVersion: powerBI_V3\n"
        "\tsourceQueryCulture: en-US\n"
        "\tdataAccessOptions\n"
        "\t\tlegacyRedirects\n"
        "\t\treturnErrorValuesAsNull\n\n"
        f"{query_order}"
        "annotation __PBI_TimeIntelligenceEnabled = 0\n\n"
        f"{refs}\n"
    )


def _calc_lookup_from(calcs):
    """Map a lowercased calc reference (``name`` AND internal ``Calculation_*`` name) to its
    Tableau formula, for cross-calc reference resolution in assisted translation."""
    lookup = {}
    for calc in calcs or []:
        formula = calc.get("formula")
        if not formula:
            continue
        for key in (calc.get("name"), calc.get("internal_name")):
            if key:
                lookup.setdefault(key.lower(), formula)
    return lookup


def _date_axis_order_resolver(resolve, date_table, active_date_cols, date_key="Date"):
    """Build a TRUSTED ORDERBY-only addressing redirect for positional table-calc measures.

    A positional table calc (LOOKUP/OFFSET/WINDOW/percent-difference) orders by the worksheet's
    continuous-date axis pill, whose caption resolves through ``resolve`` to the FACT date column
    (e.g. ``Orders[Order_Date]``). The rebuilt visual, however, groups that axis on the marked
    calendar KEY of the generated Date dimension (``Date[Date]`` -- see ``twb_to_pbir`` date
    binding), so the faithful ORDERBY walks the SAME marks as the visual only when it sorts on
    ``Date[Date]`` (previous-MARK = previous data-date on a data-dates-only categorical axis).

    Returns a ``resolver(caption) -> (date_table, date_key, type, source_fact) | None`` that
    redirects EXACTLY the captions resolving to an ACTIVE fact date column -- the ``(table, column)``
    pairs in ``active_date_cols`` (the ``is_active`` side of the Date relationships) -- and returns
    None for every other caption so the normal resolver handles it unchanged. The 4th tuple element
    is the FACT table the caption originally resolved to (e.g. ``Orders``): the calc compiler collects
    it as the ``required_facts`` the redirect depends on, so it can fail-closed when the inner
    aggregate is on an UNRELATED table (whose order would not propagate through the Date relationship).
    Returns ``None`` (no redirect) when there is no Date dimension or no active date column, making the
    no-date-dimension path byte-for-byte identical.

    DISABLED (not wired into the model build): the redirect is ORDERBY-only -- the inner aggregate and
    the partition stay on the fact -- on the assumption that the Date->fact relationship would propagate
    the date order to the aggregate. That assumption is FALSE for OFFSET/WINDOW. Microsoft's spec
    requires, when the ``relation`` argument is omitted, that every ``orderBy``/``partitionBy`` column
    come from a SINGLE table; ordering on ``Date[Date]`` while partitioning on ``Orders`` is cross-table
    and the live Fabric engine rejects it (``0x413A0003``: "OFFSET's Relation parameter is omitted. In
    this case, all OrderBy and PartitionBy columns must be from the same table."). The sole call site
    therefore passes ``order_resolver=None`` so the ORDERBY resolves to the fact's own date column (same
    table as the partition -> valid single-table DAX). This builder is retained for a future
    relation-supplying implementation (emit an explicit ``<relation>`` spanning the calendar key + the
    partition) that would make calendar-key ordering valid; until then it must NOT be re-wired.
    """
    if not date_table or not active_date_cols:
        return None
    active = {((t or "").strip().lower(), (c or "").strip().lower())
              for (t, c) in active_date_cols}
    if not active:
        return None

    def _order_resolver(caption):
        resolved = resolve(caption)
        if not resolved:
            return None
        table, col = resolved[0], resolved[1]
        ty = resolved[2] if len(resolved) > 2 else "dateTime"
        if ((table or "").strip().lower(), (col or "").strip().lower()) in active:
            return (date_table, date_key, ty, table)
        return None

    return _order_resolver


def _addressing_signature(usage):
    """The addressing facts that make one table-calc usage's window equal to another's."""
    return (
        getattr(usage, "ordering_type", None),
        tuple(getattr(usage, "ordering_fields", None) or ()),
        getattr(usage, "sort_field", None),
        getattr(usage, "sort_direction", None),
        getattr(usage, "level_break", None),
        getattr(usage, "level_address", None),
        getattr(usage, "diff_options", None),
        getattr(usage, "secondary", False),
    )


def _twin_addressing_usages(calcs, usages):
    """Lend a PLACED calc's addressing to an UNPLACED calc carrying the IDENTICAL formula.

    Tableau recovers a table calc's Compute-Using (partition + order) from where the pill sits on a
    worksheet, so a calc that was authored but never dropped on a shelf has no addressing and stubs
    as ``missing_addressing_intent``. That is correct when nothing else in the workbook knows the
    answer -- but when a SIBLING calc with a byte-identical formula IS placed, the answer is already
    recovered and sitting in the same model.

    Measured 2026-08-07 on a real workbook: ``Rank GMC`` and ``Rank GMC %`` are both
    ``rank([Calculation_2768024947633754122], 'desc')`` -- same function, same operand, same
    direction. ``Rank GMC`` is on a worksheet and translated to a live partitioned ``RANKX``;
    ``Rank GMC %`` is placed nowhere and stubbed. One of a pair of identical formulas shipped as a
    working measure while its twin shipped as a placeholder.

    This is a lookup, not an inference: identical formula + identical addressing is identical DAX by
    construction. Fail-closed in both directions that could make it a guess -- a calc with its OWN
    usage is never touched (its real placement always wins), and a formula whose placed twins
    DISAGREE on addressing is skipped rather than resolved by picking one. Returns the synthetic
    usages to append; ``[]`` leaves every caller byte-for-byte unchanged.
    """
    usage_list = list(usages or [])
    if not usage_list or not calcs:
        return []

    # Identities that already carry their own addressing -- never re-lend to these.
    placed = set()
    for u in usage_list:
        for key in (getattr(u, "column", ""), getattr(u, "caption", "")):
            key = str(key or "").strip().strip("[]").lower()
            if key:
                placed.add(key)

    formula_of = {}
    for c in (calcs or []):
        formula = (c.get("formula") or "").strip()
        if not formula:
            continue
        for key in (c.get("name"), c.get("internal_name")):
            key = str(key or "").strip().lower()
            if key:
                formula_of[key] = formula

    # {formula -> the single agreed addressing} ; a formula whose placed twins disagree maps to None
    # and is therefore never lent.
    donor = {}
    for u in usage_list:
        for key in (getattr(u, "column", ""), getattr(u, "caption", "")):
            key = str(key or "").strip().strip("[]").lower()
            formula = formula_of.get(key)
            if not formula:
                continue
            sig = _addressing_signature(u)
            if formula not in donor:
                donor[formula] = (sig, u)
            elif donor[formula] is not None and donor[formula][0] != sig:
                donor[formula] = None  # ambiguous: two placements, two windows -> refuse to choose
            break

    out = []
    for c in (calcs or []):
        name = str(c.get("name") or "").strip()
        tid = str(c.get("internal_name") or "").strip()
        formula = (c.get("formula") or "").strip()
        if not formula or not (name or tid):
            continue
        if name.lower() in placed or tid.lower() in placed:
            continue  # this calc has its own placement; that is the authoritative window
        match = donor.get(formula)
        if not match:
            continue
        _sig, source_usage = match
        try:
            out.append(dataclasses.replace(
                source_usage,
                column=tid or name,
                caption=name or tid,
                instance=f"twin:{(tid or name)}",
            ))
        except Exception:
            continue  # a usage shape that cannot be cloned is simply not lent to
        placed.add(name.lower())
        placed.add(tid.lower())
    return out


def _nested_scope_addressing_usages(calcs, usages):
    """Lend a placed consumer's addressing to unplaced nested table calcs Tableau explicitly
    declared at the SAME ``ordering_type`` in ``usage.scope_addressing`` (e.g. ``Slope`` /
    ``Intercept`` / ``Residuals`` referenced inside ``Above or Below?`` at ``Field: ['Row ID']``).

    Fail-closed: only lends when every placed consumer naming that calc agrees on the exact
    addressing signature, and never overrides a calc's own placement.
    """
    usage_list = list(usages or [])
    if not usage_list or not calcs:
        return []
    placed = set()
    for u in usage_list:
        for key in (getattr(u, "column", ""), getattr(u, "caption", "")):
            key = str(key or "").strip().strip("[]").lower()
            if key:
                placed.add(key)
    donors = {}
    conflicts = set()
    for u in usage_list:
        if getattr(u, "kind", None) != "field":
            continue
        sa = getattr(u, "scope_addressing", None) or {}
        own_ot = getattr(u, "ordering_type", None)
        if not sa or not own_ot:
            continue
        sig = (
            own_ot,
            tuple(getattr(u, "ordering_fields", None) or ()),
            getattr(u, "sort_field", None),
            getattr(u, "sort_direction", None),
        )
        for ref_id, ref_ot in sa.items():
            if ref_ot != own_ot:
                continue
            rk = str(ref_id or "").strip().strip("[]").lower()
            if not rk or rk in placed or rk in conflicts:
                continue
            prev = donors.get(rk)
            if prev is None:
                donors[rk] = (sig, u)
            elif prev[0] != sig:
                conflicts.add(rk)
                donors.pop(rk, None)
    out = []
    for calc in calcs:
        name = (calc.get("name") or "").strip()
        tid = str(calc.get("internal_name") or "").strip().strip("[]").strip()
        formula = (calc.get("formula") or "").strip()
        if not formula:
            continue
        if (name and name.lower() in placed) or (tid and tid.lower() in placed):
            continue
        match = (donors.get(tid.lower()) if tid else None) or (donors.get(name.lower()) if name else None)
        if not match:
            continue
        _sig, src = match
        try:
            out.append(dataclasses.replace(
                src,
                column=tid or name,
                caption=name or tid,
                formula=formula,
                instance=f"nested:{(tid or name)}",
            ))
        except Exception:
            continue
        if name:
            placed.add(name.lower())
        if tid:
            placed.add(tid.lower())
    return out


def _table_calc_measures(usages, resolve, known_tables, consumed_lower, base_formula_lookup=None,
                         order_resolver=None, param_resolver=None, resolve_for=None,
                         calc_ds_by_key=None, measure_refs=None, related_tables=None,
                         conformed_hubs=None, inline_calcs=None, skip_keys=None,
                         field_param_specs=None, filter_graph=None, measure_tables=None):
    """Translate workbook table-calc *usages* into named ``_Measures`` measure rows.

    A table calc carries the addressing (Compute-Using partition + order) the plain measure path
    cannot recover from the ``.tds`` alone, so a translated ``kind="field"`` usage is the FAITHFUL
    form of that calc and SUPERSEDES the addressing-less measure stub the same calc would otherwise
    produce; a ``kind="quick"`` quick table calc is an ADDITIONAL derived measure with no plain-calc
    twin. Returns ``(rows, superseded)`` -- ``rows`` are emit-ready measure dicts carrying the
    cross-layer ``source`` identity, and ``superseded`` is the set of lowercased calc identities
    (bare ``Calculation_*`` token AND caption) whose plain measure must be skipped so it is not
    emitted twice. With no usages this returns ``([], set())`` and the caller is byte-for-byte
    unchanged.

    A field calc is deduped by its bare token (one measure per named calc); a quick table calc is
    deduped by its full INSTANCE token (one base may carry several distinct QTCs). A quick table
    calc never claims the bare token (its base measure owns that key) and is named with an intent
    suffix so it never collides with the untransformed base measure it transforms. ``base_formula_lookup``
    (``{calc-id/caption(lower) -> formula}``) lets a percent-difference QTC inline its named base.
    """
    rows, superseded, seen = [], set(), set(skip_keys or ())
    for usage in usages or []:
        caption = (getattr(usage, "caption", "") or "").strip()
        bare = (getattr(usage, "column", "") or "").strip()
        if bare.startswith("[") and bare.endswith("]"):
            bare = bare[1:-1]  # canonical bare ``Calculation_*`` token (strip a pill's brackets)
        kind = getattr(usage, "kind", None)
        instance = (getattr(usage, "instance", "") or "").strip()
        # Dedup key: a named field calc is one measure per calc (bare token); a quick table calc is
        # one measure per INSTANCE (a base may carry several distinct quick table calcs).
        key = instance.lower() if kind == "quick" and instance else (bare or caption).lower()
        if not key or key in seen or (caption and kind == "field" and caption.lower() in seen):
            continue
        if kind != "quick" and caption.lower() in consumed_lower:
            continue
        u_resolve = resolve
        if resolve_for:
            ds = getattr(usage, "datasource", None) or (
                (calc_ds_by_key or {}).get(bare.lower())
                or (calc_ds_by_key or {}).get(caption.lower())
            )
            if ds:
                scoped = resolve_for(ds)
                if scoped is not None:
                    u_resolve = scoped
        t = translate_table_calc_usage(usage, u_resolve, known_tables=known_tables,
                                       base_formula_lookup=base_formula_lookup,
                                       order_resolver=order_resolver,
                                       param_resolver=param_resolver,
                                       measure_refs=measure_refs,
                                       related_tables=related_tables,
                                       conformed_hubs=conformed_hubs,
                                       inline_calcs=inline_calcs,
                                       field_param_specs=field_param_specs,
                                       filter_graph=filter_graph,
                                       measure_tables=measure_tables)
        if t.status != "translated":
            continue
        seen.add(key)
        base_name = caption or bare
        if kind == "quick":
            # A derived measure: distinct NAME (intent-suffixed) so it never collides with the base
            # measure it transforms, and NO claim on the bare token -- the dashboard binds a quick
            # table calc by its full instance token; the bare token stays the base measure's key.
            #
            # KNOWN LIMIT (open, measured 2026-08-07): this measure's ORDERBY is fixed at BUILD time,
            # so it is only correct while the visual's axis still contains that column. When the
            # report rebinds a date axis to the model's Date hierarchy, a window ordered by
            # ``'Orders'[Order_Date]`` no longer follows the drawn axis and the chart renders with no
            # accumulation at all -- and because the measure EXISTS, ``_apply_visual_calcs`` yields to
            # it and suppresses the axis-relative Visual Calculation that would have been correct.
            # The fix belongs at that precedence point (the report layer owns a view-only transform),
            # not here: deleting these measures also removes them from the cases where they ARE the
            # right answer. See the ``visual-calc-vs-model-measure-precedence`` finding.
            name = f"{base_name} ({t.intent})"
            calc_id = None
            base_calc_id = bare or None
        else:
            name = base_name
            calc_id = bare or None
            base_calc_id = None
        source = {
            "kind": "table_calc",
            "model_table": "_Measures",
            "field_caption": name,
            # Full instance token VERBATIM (e.g. ``usr:Calculation_xxxx:qk`` /
            # ``pcdf:usr:Calculation_xxxx:qk``) -- the dashboard binder's PRIMARY join key for a
            # quick table calc; ``calc_id`` is the bare token a named-calc pill joins on.
            "calc_instance_token": instance or None,
            "calc_id": calc_id,
            "worksheet": getattr(usage, "worksheet", None),
            "intent": t.intent,
            "partition_by": list(t.partition_by or ()),
            "order_by": [list(o) for o in (t.order_by or ())],
        }
        if base_calc_id:
            # Provenance only (the base's own measure owns the bare-token binding): which untransformed
            # measure this quick table calc derives from.
            source["base_calc_id"] = base_calc_id
        rows.append({
            "measure": name,
            "status": "translated",
            "reason": None,
            "dax": t.dax,
            "tableau_formula": (getattr(usage, "formula", "") or "").strip(),
            "translated_by": t.translated_by,
            "source": source,
        })
        # Only a named field calc has a plain-measure twin to supersede; a QTC is purely derived.
        if kind == "field":
            superseded.add(key)
            if caption:
                superseded.add(caption.lower())
    return rows, superseded


def _referencing_usage(usages, name, internal_name):
    """The first PLACED table-calc usage whose formula references the calc identified by ``name`` or
    ``internal_name`` (as a ``[bracketed]`` token), or ``None``.

    Deterministic (scans usages in document order): an UNPLACED calc inherits its window from the
    worksheet of the consumer that references it (a Grey/Red colour rule, a tooltip), so this finds
    that donor. A reference may be written with either the calc's caption or its internal
    ``Calculation_*`` token, so both forms are matched.
    """
    keys = [k for k in (str(internal_name or "").strip(), (name or "").strip()) if k]
    if not keys:
        return None
    for usage in usages:
        formula = getattr(usage, "formula", "") or ""
        if not formula:
            continue
        for key in keys:
            if f"[{key}]" in formula:
                return usage
    return None


def _forced_percent_diff_measures(calcs, usages, resolve, known_tables, consumed_lower,
                                  superseded, base_formula_lookup=None, order_resolver=None):
    """Force-translate UNPLACED percent-difference measure calcs into named ``_Measures`` rows.

    A percent-difference measure authored as a named calc but never dropped on a shelf (the pilot's
    ``Percent Difference`` -- referenced only inside a Grey/Red colour rule and a tooltip) has no
    addressing of its own, so the plain measure path stubs it (``LOOKUP`` needs a window). When a
    PLACED consumer references it, its worksheet lends a faithful window (order across the consumer's
    Cols axis, partition over the consumer's plain Rows dims) and the composite translates through the
    percent-difference seam. Returns ``(rows, forced)`` mirroring :func:`_table_calc_measures`:
    ``rows`` are emit-ready measure dicts carrying the cross-layer ``source`` identity, and ``forced``
    is the set of lowercased calc identities (name AND ``Calculation_*`` token) whose plain measure
    must be skipped so it is not emitted twice. Fail-closed: a calc that is not an exact composite,
    has no referencing consumer, or whose inherited window does not translate is left untouched (it
    flows through the plain path and stubs as before). With no usages this returns ``([], set())`` and
    the caller is byte-for-byte unchanged.
    """
    rows, forced = [], set()
    usage_list = list(usages or [])
    if not usage_list:
        return rows, forced
    # Known calc identities (caption + internal token) so an inherited window never partitions/orders
    # by a calculated field pill (a calc is not a faithful physical axis).
    calc_tokens = set()
    for c in calcs or []:
        for k in (c.get("name"), c.get("internal_name")):
            k = str(k or "").strip()
            if k:
                calc_tokens.add(k)
    for calc in calcs or []:
        name = (calc.get("name") or "").strip()
        formula = calc.get("formula") or ""
        tid = str(calc.get("internal_name") or "").strip()
        nlow, tlow = name.lower(), tid.lower()
        if not name or nlow in consumed_lower:
            continue
        if nlow in superseded or (tlow and tlow in superseded):
            continue  # already emitted as an addressed table-calc measure.
        if extract_percent_diff_base(formula) is None:
            continue  # not a percent-difference composite -- leave it to the plain path.
        consumer = _referencing_usage(usage_list, name, tid)
        if consumer is None:
            continue  # no placed consumer to lend a window -> stays a (faithful) stub.
        dax, _reason, order_by, partition_by = translate_unplaced_percent_diff(
            formula, consumer, resolve, known_tables=known_tables,
            base_formula_lookup=base_formula_lookup, calc_tokens=calc_tokens,
            order_resolver=order_resolver)
        if dax is None:
            continue  # inherited window did not translate -> fail-closed to the plain stub.
        ws = getattr(consumer, "worksheet", None)
        source = {
            "kind": "calc_column",
            "model_table": "_Measures",
            "field_caption": name,
            # An unplaced named calc joins on its bare ``Calculation_*`` token (it has no QTC instance
            # token); index it under both the instance-token and calc_id slots so either join hits.
            "calc_instance_token": tid or None,
            "calc_id": tid or None,
            "worksheet": ws,
            "intent": "measure",
            "partition_by": list(partition_by or ()),
            "order_by": [list(o) for o in (order_by or ())],
            "addressing_inherited_from": ws,
        }
        rows.append({
            "measure": name,
            "status": "translated",
            "reason": None,
            "dax": dax,
            "tableau_formula": formula,
            "translated_by": (f"deterministic (force-translated; addressing inherited from "
                              f"{ws!r})"),
            "source": source,
        })
        forced.add(nlow)
        if tlow:
            forced.add(tlow)
    return rows, forced


def _approved_entry(value):
    """Normalise one ``approved_calc_dax`` value into ``(dax, target_table)``.

    Accepts the original flat string form (``"DAX expr"``) and the additive dict form
    (``{"dax": "DAX expr", "table": "TargetTable"}``), so a human approving an assisted
    translation can also name the calc's home table. ``target_table`` is ``None`` unless a
    non-empty string ``table`` is supplied. Anything else -- or a dict without a usable ``dax``
    -- yields ``(None, None)`` so the caller falls through to the suggestion/stub path
    (fail-closed). The string form returns ``(value, None)``, so its behavior is byte-identical.
    """
    if isinstance(value, str):
        return value, None
    if isinstance(value, dict):
        dax = value.get("dax")
        if isinstance(dax, str) and dax.strip():
            tbl = value.get("table")
            return dax, (tbl.strip() if isinstance(tbl, str) and tbl.strip() else None)
    return None, None


# Canonical output types an ``approved_calc_dax`` keystone may declare, normalised to the exact
# vocabulary the calc translator's type checks compare against -- "number" / "text" / "bool" /
# "date" (see the ``dtype not in ("number", "text", "date")`` guard in calc_to_dax, plus the
# "bool" boolean-expression checks). Friendly synonyms (string/boolean/integer/datetime/...) are
# accepted and folded onto those four canonical tokens; "datetime" collapses to "date" (the
# translator carries no separate datetime dtype through its arithmetic guards). A keystone seeded
# into the cross-calc reference map with the wrong type can only make a dependent fail closed
# (stub), never emit wrong DAX, so an unrecognised value safely falls back to the caller's
# ``number`` default.
_APPROVED_DTYPE_ALIASES = {
    "number": "number", "int": "number", "integer": "number", "decimal": "number",
    "float": "number", "real": "number", "double": "number",
    "text": "text", "string": "text", "str": "text",
    "bool": "bool", "boolean": "bool",
    "date": "date", "datetime": "date", "datetimetz": "date", "timestamp": "date",
}


def _approved_dtype(value):
    """The output dtype an ``approved_calc_dax`` dict form may declare via an additive ``"dtype"``
    key, normalised to the translator's type vocabulary (see ``_APPROVED_DTYPE_ALIASES``). Used
    when seeding a human-approved keystone into the cross-calc reference map so a dependent's type
    checks stay faithful (e.g. a boolean keystone branched on in an ``IF``). Returns ``None`` for
    the flat-string form, an absent/blank value, or an unrecognised type -- the caller then
    defaults to ``number`` (the dominant aggregate-measure case). Fail-closed either way: a wrong
    seeded type only makes a dependent stub, never wrong DAX."""
    if isinstance(value, dict):
        dt = value.get("dtype")
        if isinstance(dt, str) and dt.strip():
            return _APPROVED_DTYPE_ALIASES.get(dt.strip().lower())
    return None


_FIELD_TOKEN_RE = re.compile(r"\[([^\[\]]+)\]")


def _calc_field_tokens(formula):
    """Bracketed field tokens in a Tableau formula (physical-field candidates).

    ``[Id (Contact)]`` -> ``Id (Contact)``. Calc-reference (``[Calculation_*]``) and parameter
    (``[Parameters]``/``[X]``) tokens are captured too, but they resolve to ``None`` under EVERY
    island scope, so they are neutral to the cross-scope comparison in ``_best_scoped_resolver``.
    """
    if not formula:
        return set()
    return {t.strip() for t in _FIELD_TOKEN_RE.findall(formula) if t.strip()}


def _best_scoped_resolver(formula, tagged_ds, resolve_for, island_dss, base_resolve):
    """Choose the field resolver that best resolves a calc's physical fields (smart island scoping).

    Fail-closed correction of the doc-order datasource mis-tag. In a CONSOLIDATED multi-datasource
    workbook a ``(copy)`` calc can be TAGGED (by document order in ``extract_calculations``) to an
    island whose scope leaves its ``[...]`` fields unresolved -- e.g. a COUNTD-IF over ``[Id (Contact)]``
    tagged ``Service Delivery`` where that caption is cross-island-ambiguous (``None``) yet resolves
    UNAMBIGUOUSLY under ``Intake`` (single ``Contact`` table). This picks the island that resolves the
    most of the calc's fields.

    Guarantees:
    * **Byte-identical for every currently-translating calc.** When the tagged scope already resolves
      EVERY field token, the tagged resolver is returned UNCHANGED (a calc whose fields all resolve
      cannot be improved, so it is never touched -- only currently-stubbing calcs are candidates).
    * **Fail-closed.** A promotion happens only when the tag leaves a gap AND *exactly one* island
      strictly out-resolves it. Zero or more-than-one improving islands -> keep the tag (never guess).
    * **Can only flip a stub to a translation, never regress.** A field left unresolved by the tag
      already stubs the calc; promoting to a scope that resolves it can only help.

    ``resolve_for`` (``ds -> resolver | None``) and ``island_dss`` (candidate island captions) come
    from ``_measures_part``. With ``resolve_for is None`` (single/standalone datasource) this returns
    the same resolver ``_rc`` returned before, so output is byte-for-byte identical.
    """
    tagged = None
    if resolve_for is not None and tagged_ds:
        tagged = resolve_for(tagged_ds)
    if tagged is None:
        tagged = base_resolve
    if resolve_for is None:
        return tagged
    fields = _calc_field_tokens(formula)
    if not fields:
        return tagged

    def _score(r):
        if r is None:
            return 0
        n = 0
        for f in fields:
            try:
                if r(f) is not None:
                    n += 1
            except Exception:
                pass
        return n

    tagged_hits = _score(tagged)
    if tagged_hits >= len(fields):
        return tagged  # tag fully resolves -> unchanged (byte-identical)
    best_score = tagged_hits
    winners = []
    for ds in island_dss:
        if not ds or ds == tagged_ds:
            continue
        r = resolve_for(ds)
        if r is None:
            continue
        s = _score(r)
        if s > best_score:
            best_score = s
            winners = [r]
        elif s == best_score and best_score > tagged_hits:
            winners.append(r)
    if len(winners) == 1 and best_score > tagged_hits:
        return winners[0]
    return tagged  # 0 or >1 improving islands -> keep the tag (fail-closed)


def _sibling_anchored_resolver(formula, r):
    """Wrap a field resolver so an AMBIGUOUS caption anchors to a table pinned by a UNIQUE sibling.

    A real-world row-level calc frequently combines a UNIQUE business field with an AMBIGUOUS system
    field on the SAME record -- e.g. ``DATEDIFF('day', [Close Date], [Created Date])`` where
    ``[Close Date]`` resolves to exactly one table (Intake) but ``[Created Date]`` is a system column
    (``CreatedDate``) present on many tables, so it resolves to ``None`` and the whole calc stubs. The
    two operands are read from ONE record, so the ambiguous field must live on a table a resolved
    sibling already pins. This wrapper: resolves each of the calc's field tokens, collects the tables
    the *resolved* ones pin, and for each *unresolved* token asks the resolver's ``resolve_in_tables``
    primitive to bind it restricted to exactly those pinned tables -- fail-closed, so it binds iff
    exactly one pinned table carries the caption (0 or >1 -> stays unresolved).

    Guarantees (all fail-closed / byte-identical unless it strictly helps):
    * Resolver has no ``resolve_in_tables`` (a test double / a resolver layer that doesn't forward it)
      -> return ``r`` UNCHANGED.
    * Fewer than 2 field tokens, or no resolved sibling, or no unresolved token, or nothing anchors
      -> return ``r`` UNCHANGED (identity object, not a wrapper).
    * Otherwise return a wrapper that tries ``r(caption)`` FIRST (never overrides a real hit) and only
      falls back to an anchored binding for a caption the base resolver still can't resolve. The
      wrapper FORWARDS ``resolve_in_tables`` so it composes (a later wrap can pin more).

    Can only flip a stub to a translation, never regress: it fills a gap the base resolver left
    ``None`` and never changes a caption the base already resolves.
    """
    resolve_in_tables = getattr(r, "resolve_in_tables", None)
    if resolve_in_tables is None:
        return r
    tokens = _calc_field_tokens(formula)
    if len(tokens) < 2:
        return r
    pinned = set()
    unresolved = []
    for tok in tokens:
        try:
            hit = r(tok)
        except Exception:
            hit = None
        if hit is not None:
            pinned.add(hit[0])
        else:
            unresolved.append(tok)
    if not pinned or not unresolved:
        return r
    anchored = {}
    for tok in unresolved:
        try:
            hit = resolve_in_tables(tok, pinned)
        except Exception:
            hit = None
        if hit is not None:
            anchored[tok] = hit
    if not anchored:
        return r

    def _anchored_resolve(caption):
        try:
            base = r(caption)
        except Exception:
            base = None
        if base is not None:
            return base
        got = anchored.get(caption)
        if got is None and caption is not None:
            got = anchored.get(caption.strip())
        return got

    _anchored_resolve.resolve_in_tables = resolve_in_tables
    return _anchored_resolve


def _anchoring_rc(rc):
    """Lift a per-calc resolver selector ``rc(calc) -> resolver`` into one that also sibling-anchors.

    Returns ``calc -> _sibling_anchored_resolver(calc.formula, rc(calc))`` so a call site can apply
    sibling anchoring at EVERY probe by swapping ``rc`` for ``_anchoring_rc(rc)`` -- keeping the base
    ``rc`` (un-anchored) available where the raw scope is wanted. Byte-identical wherever the resolver
    carries no ``resolve_in_tables`` or a calc anchors nothing (the wrapper is then the same object).
    """
    def _arc(calc):
        return _sibling_anchored_resolver((calc or {}).get("formula", "") or "", rc(calc))
    return _arc


def _calc_id_key(calc):
    """The bare, bracket-stripped, lowercased ``Calculation_<id>`` for a calc dict.

    Matches the key shape ``extract_calc_outer_aggs`` returns, so a calc joins its captured pill
    aggregation by internal id. Empty string when the calc carries no internal name.
    """
    return str((calc or {}).get("internal_name") or "").strip().strip("[]").strip().lower()


_PARAM_REF_RE = re.compile(r"\[Parameters\]\.\[([^\]]+)\]", re.IGNORECASE)

# A row-level boolean date-filter calc consumed at AGGREGATE level -- ``MAX([Date Filter])`` /
# ``MIN([..])`` / ``ATTR([..])`` -- returns "is any row in the current group inside the window", which
# is exactly what its synthesized keep-flag measure already computes. This matches such a wrapper so a
# ``IF Max([Date Filter]) THEN [Measure] END`` gate collapses to ``IF([Flag]=1, [Measure])``.
_AGG_FLAG_RE = re.compile(
    r"\b(?:MAX|MIN|ATTR)\s*\(\s*\[([^\]]+)\]\s*\)", re.IGNORECASE)


def _split_if_then(formula):
    """Split a top-level ``IF <cond> THEN <body> END`` / ``IIF(<cond>, <body>[, <else>])``.

    Returns ``(cond, body, else_body)`` (strings; ``else_body`` may be None) or None when the shape is
    not a single-branch IF/IIF -- an ``ELSEIF`` chain, a nested/again-``IF`` cond, or a malformed body
    all return None so the caller stubs rather than guesses. Bracketed field refs are treated opaque
    so a ``THEN``/``END`` token inside ``[..]`` never splits.
    """
    s = (formula or "").strip()
    if not s:
        return None
    low = s.lower()
    if low.startswith("iif"):
        i = s.find("(")
        if i < 0 or not s.rstrip().endswith(")"):
            return None
        inner = s[i + 1:s.rstrip().rfind(")")]
        args = _split_top_commas(inner)
        if len(args) == 2:
            return args[0].strip(), args[1].strip(), None
        if len(args) == 3:
            return args[0].strip(), args[1].strip(), args[2].strip()
        return None
    if not (low.startswith("if ") or low.startswith("if\t") or low.startswith("if\n")
            or low.startswith("if(")):
        return None
    # No ELSEIF chain (keep the deterministic scope tight).
    if re.search(r"\belseif\b", s, re.IGNORECASE):
        return None
    then_pos = _find_kw(s, "then")
    end_pos = _find_kw(s, "end", last=True)
    if then_pos < 0 or end_pos < 0 or end_pos < then_pos:
        return None
    cond = s[2:then_pos].strip()
    rest = s[then_pos + 4:end_pos]
    else_pos = _find_kw(rest, "else", last=True)
    if else_pos >= 0:
        body = rest[:else_pos].strip()
        else_body = rest[else_pos + 4:].strip()
    else:
        body = rest.strip()
        else_body = None
    if not cond or not body:
        return None
    return cond, body, else_body


def _split_top_commas(s):
    """Split ``s`` on commas that are outside brackets/parens/quotes."""
    out, depth, buf, q = [], 0, [], None
    for ch in s:
        if q:
            buf.append(ch)
            if ch == q:
                q = None
            continue
        if ch in "'\"":
            q = ch; buf.append(ch); continue
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
        if ch == "," and depth == 0:
            out.append("".join(buf)); buf = []
        else:
            buf.append(ch)
    out.append("".join(buf))
    return out


def _find_kw(s, kw, last=False):
    """Index of a whole-word keyword ``kw`` in ``s`` outside brackets/parens/quotes (-1 if none)."""
    hits = []
    depth, q, i, n, kl = 0, None, 0, len(s), len(kw)
    while i < n:
        ch = s[i]
        if q:
            if ch == q:
                q = None
            i += 1; continue
        if ch in "'\"":
            q = ch; i += 1; continue
        if ch in "([":
            depth += 1; i += 1; continue
        if ch in ")]":
            depth -= 1; i += 1; continue
        if depth == 0 and s[i:i + kl].lower() == kw.lower():
            before = s[i - 1] if i > 0 else " "
            after = s[i + kl] if i + kl < n else " "
            if not (before.isalnum() or before == "_") and not (after.isalnum() or after == "_"):
                hits.append(i)
                if not last:
                    return i
        i += 1
    return hits[-1] if hits else -1


def translate_flag_gated_measure(formula, resolver, flag_ref_lookup, *, param_resolver=None,
                                 measure_refs=None, known_tables=None, related_tables=None,
                                 conformed_hubs=None, filter_graph=None, measure_tables=None):
    """Translate ``IF <agg-of-date-filter> THEN <measure> END`` -> ``IF([Flag]=1, <measure DAX>)``.

    A measure calc that gates an inner aggregate on ``MAX([<date-filter calc>])`` (Tableau's "is any
    row of this group inside the parameter window?") has no faithful safe-subset measure form -- the
    ``MAX`` of a row-level boolean calc stubs. But that boolean already has a synthesized keep-flag
    measure (``_param_predicate_flags`` / ``build_date_window_flags``) that computes exactly that group
    predicate, so the gate collapses to ``IF([<Flag>] = 1, <inner measure>)``.

    ``flag_ref_lookup`` maps a date-filter calc's caption/internal-id (lowercased) to its flag measure
    name. Fail-closed: returns ``(None, reason)`` unless (1) the formula is a single-branch IF/IIF with
    no ELSE (or an explicitly null ELSE), (2) its condition is composed ONLY of ``MAX/MIN/ATTR([flag
    calc])`` terms joined by AND/OR/NOT/parens (each resolvable via ``flag_ref_lookup``), and (3) the
    THEN body translates through the ordinary measure translator (so a bare ``[Calculation_..]`` measure
    ref resolves via ``measure_refs``). Anything else -> stub, never a guess.
    """
    if not flag_ref_lookup:
        return None, "no flag references"
    split = _split_if_then(formula)
    if not split:
        return None, "not a single-branch IF/IIF"
    cond, body, else_body = split
    if else_body is not None and else_body.strip().lower() not in ("", "null"):
        return None, "IF has a non-null ELSE"

    # Condition: every MAX/MIN/ATTR([flag calc]) -> [Flag] = 1; nothing else but boolean connectors.
    unresolved = []

    def _sub(m):
        key = m.group(1).strip().strip("[]").strip().lower()
        fm = flag_ref_lookup.get(key)
        if not fm:
            unresolved.append(m.group(1))
            return m.group(0)
        return f"[{fm}] = 1"

    cond_dax = _AGG_FLAG_RE.sub(_sub, cond)
    if unresolved:
        return None, f"aggregated boolean over a non-flag calc {unresolved!r}"
    # Convert Tableau boolean words; then the residue must contain only flag terms + connectors.
    cond_dax = re.sub(r"\bAND\b", "&&", cond_dax, flags=re.IGNORECASE)
    cond_dax = re.sub(r"\bOR\b", "||", cond_dax, flags=re.IGNORECASE)
    cond_dax = re.sub(r"\bNOT\b", "NOT", cond_dax, flags=re.IGNORECASE)
    residue = _AGG_FLAG_RE.sub("", cond)
    residue = re.sub(r"\b(AND|OR|NOT)\b", "", residue, flags=re.IGNORECASE)
    residue = residue.replace("(", "").replace(")", "").strip()
    if residue:
        return None, f"condition has non-flag terms: {residue!r}"

    body_dax, breason, _bt = translate_tableau_calc_to_dax(
        body, resolver, param_resolver=param_resolver, measure_refs=measure_refs,
        known_tables=known_tables, related_tables=related_tables, conformed_hubs=conformed_hubs,
        filter_graph=filter_graph, measure_tables=measure_tables)
    if not body_dax:
        return None, f"THEN body did not translate ({breason})"
    return f"IF({cond_dax}, {body_dax})", "ok"


def _param_predicate_flags(calcs, resolve, param_resolver, *, known_tables,
                           reserved_names=None, skip_lower=None, resolve_for=None, island_tables=None,
                           column_refs=None, inline_calcs=None, relationships=None,
                           text_row_exprs_out=None):
    """Recognize a row-level BOOLEAN calc of parameter(s) vs a data column used as a keep-filter.

    The peer of :func:`build_date_window_flags` for the *general* parameter-range predicate — e.g.
    ``[Parameters].[Start Date] <= [Order Date] and [Parameters].[Close Date] >= [Order Date]`` used
    as a Tableau ``member='true'`` filter. Such a calc is role=dimension (boolean output), so without
    this it would either stub or freeze as a static SELECTEDVALUE calc column. Instead synthesize the
    same keep-flag MEASURE + filter binding the date-window pipeline uses:

      ``<Calc> = IF(COUNTROWS(FILTER('<fact>', <predicate>)) > 0, 1)``   (1 keep / BLANK drop)

    The predicate is produced by the column-mode translator with ``param_resolver`` inlined, so each
    ``[Parameters].[X]`` becomes its ``[<Param> Value]`` picker measure — valid inside ``FILTER`` under
    context transition (reads the slicer selection). The report layer applies the binding as a
    visual-level ``== 1`` filter on exactly the worksheets that used the calc as a filter.

    Fail-closed: a calc qualifies ONLY when it references a parameter AND the column translator yields
    a PURE BOOLEAN (``dtype == "bool"``) over exactly one known table. Anything else is left untouched
    (its normal stub / calc-column path). ``skip_lower`` (caption/id, lowercased) excludes calcs a
    prior flag pipeline already consumed. Returns ``(flag_measures, filter_bindings)`` in the exact
    shape ``build_date_window_flags`` returns, so the two merge directly. Empty when nothing matched,
    so a no-such-calc build stays byte-for-byte identical.
    """
    flag_measures, filter_bindings = [], {}
    if not param_resolver:
        return flag_measures, filter_bindings
    reserved_lower = {(r or "").lower() for r in (reserved_names or set())}
    skip_lower = {(s or "").lower() for s in (skip_lower or set())}
    # ISLAND SCOPING. On a consolidated multi-datasource workbook the SAME physical table is emitted
    # once per island (``pmdm__ProgramEngagement__c`` + ``... (Intake)`` + ``... (Assessments)`` ...),
    # so a bare field reference is AMBIGUOUS against the pooled resolver and the predicate stubs with
    # "unresolved/ambiguous field" -- the calc then wins no keep-flag and every worksheet that filtered
    # on it silently loses its filter. The measure path already resolves each calc inside its OWN
    # island (see ``_measures_part`` / ``_reroute_row_level_measure_calcs``); this does the same, so a
    # boolean parameter predicate is judged with the same field vocabulary its formula was authored
    # against. ``resolve_for`` None (a single, un-consolidated datasource) falls through to the pooled
    # ``resolve`` and is byte-for-byte unchanged.
    _island_dss = {(c or {}).get("datasource") for c in (calcs or [])}
    _island_dss = {d for d in _island_dss if d}
    sources_by_id = {}
    for calc in calcs or []:
        cid, source = _calc_id_key(calc), calc.get("datasource")
        if cid and source:
            sources_by_id.setdefault(cid, set()).add(source)

    def _rc(calc):
        source = calc.get("datasource")
        if len(sources_by_id.get(_calc_id_key(calc), ())) > 1 and island_tables:
            scope = island_tables.get(source, set()) & known_tables
            return lambda caption: resolve.resolve_in_tables(caption, scope)
        if not resolve_for:
            return resolve
        return _best_scoped_resolver(
            (calc or {}).get("formula", ""), (calc or {}).get("datasource"),
            resolve_for, _island_dss, resolve)

    # Collect calc keys (caption/internal_name) whose formulas directly OR transitively reference
    # `[Parameters]` via `inline_calcs`, so parameter-driven row predicates like
    # `Pipeline Review - DONE - Cat 1` (`SPLIT([Pipeline Review - DONE - Key], "|", 1)`) qualify.
    _param_dep_keys = set()
    _all_ic = dict(inline_calcs or {})
    for _c in (calcs or []):
        _f = (_c.get("formula") or "")
        if "[parameters]" in _f.lower():
            if _c.get("name"):
                _param_dep_keys.add(_c["name"].strip().lower())
            _cid0 = _calc_id_key(_c)
            if _cid0:
                _param_dep_keys.add(_cid0)
    for _ik, _if in _all_ic.items():
        if "[parameters]" in (_if or "").lower():
            _param_dep_keys.add(_ik)
    _dep_changed = True
    while _dep_changed:
        _dep_changed = False
        for _c in (calcs or []):
            _nm = (_c.get("name") or "").strip().lower()
            _cid0 = _calc_id_key(_c)
            if (_nm and _nm in _param_dep_keys) or (_cid0 and _cid0 in _param_dep_keys):
                continue
            _refs0 = {r.strip().lower() for r in re.findall(r"\[([^\[\]]+)\]", _c.get("formula") or "")}
            if _refs0 & _param_dep_keys:
                if _nm:
                    _param_dep_keys.add(_nm)
                if _cid0:
                    _param_dep_keys.add(_cid0)
                _dep_changed = True

    for calc in calcs or []:
        name = calc.get("name")
        formula = calc.get("formula")
        if not name or not formula or not formula.strip():
            continue
        cid = _calc_id_key(calc)
        if name.lower() in skip_lower or (cid and cid in skip_lower):
            continue
        _is_param_dep = (
            "[parameters]" in formula.lower()
            or name.strip().lower() in _param_dep_keys
            or (cid and cid in _param_dep_keys)
        )
        if not _is_param_dep:
            continue
        pred, _reason, tables, dtype = translate_tableau_calc_to_column_dax_typed(
            formula, _rc(calc), known_tables=known_tables, param_resolver=param_resolver,
            column_refs=column_refs, inline_calcs=inline_calcs,
            relationships=relationships, prefer_related=True)
        if pred and dtype == "text" and len(tables) == 1 and text_row_exprs_out is not None:
            raw_cid_t = str(calc.get("internal_name") or "").strip().strip("[]").strip()
            text_row_exprs_out.append({
                "name": name,
                "calc_id": raw_cid_t or name,
                "table": next(iter(tables)),
                "expr_dax": pred,
            })
            continue
        if not pred or dtype != "bool" or len(tables) != 1:
            continue
        table = next(iter(tables))
        # ORIGINAL-CASE internal id (bracket-stripped only): ``_scope_flag_visuals`` maps this to the
        # worksheets that filtered on the calc via ``workbook_calc_usage``, whose keys are the raw
        # ``Calculation_<id>`` (mixed case). ``_calc_id_key`` (lowercased) is only for the ``calc_outer_aggs``
        # join + the skip set above; using it here would miss the worksheet scope and the flag would be
        # emitted but never applied. Mirrors ``build_date_window_flags`` (``source_internal`` verbatim).
        raw_cid = str(calc.get("internal_name") or "").strip().strip("[]").strip()
        src_id = raw_cid or name
        base_name = name if name.lower() not in reserved_lower else f"{name} Flag"
        measure_name, i = base_name, 2
        while measure_name.lower() in reserved_lower:
            measure_name = f"{base_name} {i}"
            i += 1
        reserved_lower.add(measure_name.lower())
        dax = f"IF(COUNTROWS(FILTER('{table}', {pred})) > 0, 1)"
        translated_by = "deterministic (parameter-driven row filter)"
        param_internal = None
        m = _PARAM_REF_RE.search(formula)
        if m:
            param_internal = m.group(1).strip()
        report_row = {
            "measure": measure_name,
            "status": "translated",
            "reason": None,
            "dax": dax,
            "tableau_formula": formula,
            "translated_by": translated_by,
            "source": {
                "kind": "calc_column",
                "model_table": "_Measures",
                "field_caption": name,
                "calc_instance_token": src_id,
                "intent": "measure",
            },
        }
        flag_measures.append({
            "measure": measure_name,
            "dax": dax,
            "tableau_formula": formula,
            "translated_by": translated_by,
            "source_calc_name": name,
            "source_calc_id": src_id,
            "report_row": report_row,
        })
        filter_bindings[name] = {
            "model_table": "_Measures",
            "measure_name": measure_name,
            "status": "translated",
            "predicate": {"op": "==", "value": 1},
            "value": 1,
            "calc_id": src_id,
            "param_internal": param_internal,
            "row_filter": {
                "table": table,
                "predicate_dax": pred,
            },
        }
        if len(sources_by_id.get(cid, ())) > 1:
            authored_name = calc.get("base_name") or name
            filter_bindings[name].update(source_datasource=calc["datasource"], source_caption=authored_name)
            flag_measures[-1]["source_datasource"] = calc["datasource"]
            flag_measures[-1]["source_caption"] = authored_name
    return flag_measures, filter_bindings


def _apply_relationship_column_aliases(calcs, aliases):
    """Rewrite each calc's qualified field references onto the plain captions declared equal to them.

    ``aliases`` is ``{qualified_caption: plain_caption}`` from
    :func:`connection_to_m.relationship_column_aliases`, which records a pair ONLY when the
    workbook's object-graph declares a single-column ``=`` between them.

    Returns the list unchanged (same objects) when there is nothing to do, so a workbook without this
    shape stays byte-for-byte identical. A rewritten calc is a COPY carrying ``formula_original``, so
    the authored text survives for annotation and reporting -- the model should still show what the
    author wrote, not what we translated.

    Substitution is bracket-delimited (``[<caption>]``), never a bare-token replace: a bare replace of
    ``Region`` would corrupt ``Region (Custom SQL Query2)`` itself, and any caption containing it.
    Longest captions are substituted FIRST so a qualified name is never partially rewritten by a
    shorter alias that happens to be its prefix.
    """
    if not aliases or not calcs:
        return calcs
    ordered = sorted(aliases.items(), key=lambda kv: len(kv[0]), reverse=True)
    out, changed = [], False
    for calc in calcs:
        formula = (calc or {}).get("formula") or ""
        new = formula
        for far, near in ordered:
            new = new.replace("[%s]" % far, "[%s]" % near)
        if new != formula:
            calc = dict(calc)
            calc["formula_original"] = formula
            calc["formula"] = new
            changed = True
        out.append(calc)
    return out if changed else calcs


def _aggregate_predicate_flags(calcs, resolve, param_resolver, *, known_tables,
                               reserved_names=None, skip_lower=None, resolve_for=None):
    """Recognize an AGGREGATE boolean calc of parameter(s) used as a keep-filter.

    The third sibling of :func:`build_date_window_flags` / :func:`_param_predicate_flags`, for the
    shape neither of those can see: a boolean whose predicate is an AGGREGATE, e.g.
    ``IF SUM([Sales]) > [Parameters].[Sales Param] THEN TRUE ELSE FALSE END`` dropped on the filter
    shelf with ``member='true'`` -- "keep only the customers whose total sales clear the parameter".

    Why it needs its own pipeline rather than a widened gate on ``_param_predicate_flags``: that one
    is ROW-level by construction (it asks the *column* translator for a pure boolean and wraps the
    result in ``COUNTROWS(FILTER(...))``), and an aggregate cannot be evaluated per row. The faithful
    Power BI shape is the opposite one -- a keep-flag MEASURE filtered at the visual's own grain::

        ``<Calc> Flag = IF(<measure-mode boolean>, 1)``   (1 keep / BLANK drop)

    which is exactly Tableau's semantics: the aggregate is computed at the viz level of detail, so a
    bar chart grouped by customer keeps the customers whose own ``SUM([Sales])`` clears the parameter.
    Consequently the binding deliberately carries **no** ``row_filter``: the downstream
    ``_apply_row_predicate_wrapped_measures`` pass must NOT rewrite this into
    ``CALCULATE(<agg>, FILTER(<table>, <pred>))``, because pushing an aggregate predicate to row grain
    changes the answer.

    Fail-closed and PROVABLY DISJOINT from the row-level pipeline: a calc qualifies only when it
    references a parameter, the COLUMN translator does **not** yield a boolean (so the row-level path
    could never have claimed it), and the MEASURE translator does (``dtype == "bool"``). ``skip_lower``
    excludes calcs an earlier flag pipeline already consumed. Returns ``(flag_measures,
    filter_bindings)`` in the shape the other two return, so all three merge directly. Empty when
    nothing matched, so a workbook without this shape stays byte-for-byte identical.
    """
    flag_measures, filter_bindings = [], {}
    if not param_resolver:
        return flag_measures, filter_bindings
    reserved_lower = {(r or "").lower() for r in (reserved_names or set())}
    skip_lower = {(s or "").lower() for s in (skip_lower or set())}
    _island_dss = {(c or {}).get("datasource") for c in (calcs or [])}
    _island_dss = {d for d in _island_dss if d}

    def _rc(calc):
        if not resolve_for:
            return resolve
        return _best_scoped_resolver(
            (calc or {}).get("formula", ""), (calc or {}).get("datasource"),
            resolve_for, _island_dss, resolve)

    for calc in calcs or []:
        name = calc.get("name")
        formula = calc.get("formula")
        if not name or not formula or not formula.strip():
            continue
        cid = _calc_id_key(calc)
        if name.lower() in skip_lower or (cid and cid in skip_lower):
            continue
        if "[parameters]" not in formula.lower():
            continue
        rc = _rc(calc)
        # DISJOINTNESS, asserted rather than assumed: if the column translator can render this as a
        # boolean it belongs to the row-level pipeline, which runs first and owns it.
        _cpred, _cr, _ct, cdtype = translate_tableau_calc_to_column_dax_typed(
            formula, rc, known_tables=known_tables, param_resolver=param_resolver)
        if _cpred and cdtype == "bool":
            continue
        cond, _reason, _tables, dtype = translate_tableau_calc_to_dax_typed(
            formula, rc, param_resolver=param_resolver, known_tables=known_tables)
        if not cond:
            continue
        is_binary_indicator = (
            dtype == "number"
            and (calc.get("role") or "").lower() == "dimension"
            and "{" in formula and "}" in formula
            and bool(re.search(r"\bthen\s+1\s+else\s+0\s+end\b", formula, re.IGNORECASE))
        )
        if dtype != "bool" and not is_binary_indicator:
            continue
        raw_cid = str(calc.get("internal_name") or "").strip().strip("[]").strip()
        src_id = raw_cid or name
        base_name = name if name.lower() not in reserved_lower else f"{name} Flag"
        measure_name, i = base_name, 2
        while measure_name.lower() in reserved_lower:
            measure_name = f"{base_name} {i}"
            i += 1
        reserved_lower.add(measure_name.lower())
        # The translated boolean is INLINED rather than referenced as ``IF([<calc>], 1)``: the sibling
        # measure's name/home table is decided by a later pass, so a reference would be a proxy for a
        # fact this function cannot yet observe. Inlining keeps the flag self-contained and correct.
        dax = f"IF(({cond}) = 1, 1)" if is_binary_indicator else f"IF({cond}, 1)"
        translated_by = "deterministic (parameter-driven aggregate filter)"
        param_internal = None
        m = _PARAM_REF_RE.search(formula)
        if m:
            param_internal = m.group(1).strip()
        report_row = {
            "measure": measure_name,
            "status": "translated",
            "reason": None,
            "dax": dax,
            "tableau_formula": formula,
            "translated_by": translated_by,
            "source": {
                "kind": "calc_column",
                "model_table": "_Measures",
                "field_caption": name,
                "calc_instance_token": src_id,
                "intent": "measure",
            },
        }
        flag_measures.append({
            "measure": measure_name,
            "dax": dax,
            "tableau_formula": formula,
            "translated_by": translated_by,
            "source_calc_name": name,
            "source_calc_id": src_id,
            "report_row": report_row,
        })
        filter_bindings[name] = {
            "model_table": "_Measures",
            "measure_name": measure_name,
            "status": "translated",
            "predicate": {"op": "==", "value": 1},
            "value": 1,
            "calc_id": src_id,
            "param_internal": param_internal,
            # No ``row_filter``: an aggregate predicate must stay a visual-grain keep-flag.
            "aggregate": True,
        }
    return flag_measures, filter_bindings


_SHEET_SELECTOR_EQ_RE = re.compile(
    r"^\s*(?:\[Parameters?\]\.\[([^\]]+)\]\s*=\s*(?:\"([^\"]*)\"|'([^']*)')"
    r"|(?:\"([^\"]*)\"|'([^']*)')\s*=\s*\[Parameters?\]\.\[([^\]]+)\])\s*$",
    re.IGNORECASE,
)


def _param_sheet_selector_flags(calcs, param_resolver, *, reserved_names=None, skip_lower=None):
    """Recognize Tableau string-equality sheet-selector boolean calcs (e.g.
    ``[Parameters].[Parameter 3] = "Map"``) and emit a live ``IF(EXACT([<Param> Value], "..."), 1, 0)``
    measure + ``pure_param_bool: True`` filter binding.

    Kept strictly separate from ``_param_predicate_flags`` (1-table row predicates) and
    ``_aggregate_predicate_flags`` (aggregate predicates) and scoped exclusively to string-literal
    equality on modeled text parameters, so numeric row-level parameter stubs remain fail-closed.
    """
    flag_measures, filter_bindings = [], {}
    if not param_resolver:
        return flag_measures, filter_bindings
    reserved_lower = {(r or "").lower() for r in (reserved_names or set())}
    skip_lower = {(s or "").lower() for s in (skip_lower or set())}
    for calc in calcs or []:
        name = calc.get("name")
        formula = calc.get("formula")
        if not name or not formula:
            continue
        cid = _calc_id_key(calc)
        if name.lower() in skip_lower or (cid and cid in skip_lower):
            continue
        m = _SHEET_SELECTOR_EQ_RE.fullmatch(formula)
        if not m:
            continue
        pid = (m.group(1) or m.group(6) or "").strip()
        lit_val = m.group(2) if m.group(1) is not None else m.group(4)
        if lit_val is None:
            lit_val = m.group(3) if m.group(1) is not None else m.group(5)
        if not pid or lit_val is None:
            continue
        resolved = param_resolver(pid)
        if not resolved:
            continue
        pref, pdtype = (resolved[0], resolved[1]) if isinstance(resolved, (list, tuple)) else (resolved, "number")
        if not pref or pdtype != "text":
            continue
        raw_cid = str(calc.get("internal_name") or "").strip().strip("[]").strip()
        src_id = raw_cid or name
        base_name = name if name.lower() not in reserved_lower else f"{name} Flag"
        measure_name, i = base_name, 2
        while measure_name.lower() in reserved_lower:
            measure_name = f"{base_name} {i}"
            i += 1
        reserved_lower.add(measure_name.lower())
        dax_lit = '"' + lit_val.replace('"', '""') + '"'
        dax = f"IF(EXACT({pref}, {dax_lit}), 1, 0)"
        translated_by = "deterministic (parameter-driven boolean selector)"
        report_row = {
            "measure": measure_name,
            "status": "translated",
            "reason": None,
            "dax": dax,
            "tableau_formula": formula,
            "translated_by": translated_by,
            "source": {
                "kind": "calc_column",
                "model_table": "_Measures",
                "field_caption": name,
                "calc_instance_token": src_id,
                "intent": "measure",
            },
        }
        flag_measures.append({
            "measure": measure_name,
            "dax": dax,
            "tableau_formula": formula,
            "translated_by": translated_by,
            "source_calc_name": name,
            "source_calc_id": src_id,
            "report_row": report_row,
        })
        filter_bindings[name] = {
            "model_table": "_Measures",
            "measure_name": measure_name,
            "status": "translated",
            "predicate": {"op": "==", "value": 1},
            "value": 1,
            "calc_id": src_id,
            "param_internal": f"[{pid}]",
            "aggregate": True,
            "pure_param_bool": True,
        }
        if calc.get("datasource"):
            filter_bindings[name]["source_datasource"] = calc["datasource"]
            if calc.get("base_name"):
                filter_bindings[name]["source_caption"] = calc["base_name"]
    return flag_measures, filter_bindings


_FILTER_TABLE_RE = re.compile(r"\bFILTER\(\s*'((?:[^']|'')+)'\s*,")
_DIRECT_TABLE_REF_RE = re.compile(
    r"(?:'((?:[^']|'')+)'\[|\b(?:SUMX|AVERAGEX|MINX|MAXX|COUNTX|MEDIANX)\(\s*'((?:[^']|'')+)'\s*,)"
)


def _strip_dax_comments(dax_str):
    """Strip DAX ``--``, ``//``, and ``/* ... */`` comments outside strings, table quotes, and brackets."""
    if not isinstance(dax_str, str) or not dax_str:
        return ""
    out = []
    n = len(dax_str)
    i = 0
    while i < n:
        ch = dax_str[i]
        if ch == '"':
            j = i + 1
            while j < n:
                if dax_str[j] == '"':
                    if j + 1 < n and dax_str[j + 1] == '"':
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            out.append(dax_str[i:j])
            i = j
            continue
        if ch == "'":
            j = i + 1
            while j < n:
                if dax_str[j] == "'":
                    if j + 1 < n and dax_str[j + 1] == "'":
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            out.append(dax_str[i:j])
            i = j
            continue
        if ch == "[":
            j = i + 1
            while j < n:
                if dax_str[j] == "]":
                    if j + 1 < n and dax_str[j + 1] == "]":
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            out.append(dax_str[i:j])
            i = j
            continue
        if dax_str[i:i + 2] in ("--", "//"):
            nl = dax_str.find("\n", i + 2)
            out.append(" ")
            i = n if nl < 0 else nl + 1
            continue
        if dax_str[i:i + 2] == "/*":
            end_c = dax_str.find("*/", i + 2)
            out.append(" ")
            i = n if end_c < 0 else end_c + 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


_DAX_PREFIX_KEYWORDS = frozenset({
    "RETURN", "VAR", "NOT", "AND", "OR", "IN", "TRUE", "FALSE",
    "EVALUATE", "DEFINE", "MEASURE", "ORDER", "BY", "ASC", "DESC",
    "START", "AT", "COLUMN", "TABLE", "FUNCTION",
})


def _dax_bare_measure_refs(dax_str):
    """Yield lowercased bare ``[Measure]`` names outside comments, strings, and qualified ``T[Col]``."""
    clean = _strip_dax_comments(dax_str)
    n = len(clean)
    i = 0
    prev_tok = (None, None)
    while i < n:
        ch = clean[i]
        if ch.isspace():
            i += 1
            continue
        if ch == '"':
            i += 1
            while i < n:
                if clean[i] == '"':
                    if i + 1 < n and clean[i + 1] == '"':
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            prev_tok = ("str", None)
            continue
        if ch == "'":
            i += 1
            qbuf = []
            while i < n:
                if clean[i] == "'":
                    if i + 1 < n and clean[i + 1] == "'":
                        qbuf.append("'")
                        i += 2
                        continue
                    i += 1
                    break
                qbuf.append(clean[i])
                i += 1
            prev_tok = ("quote", "".join(qbuf).upper())
            continue
        if ch.isalpha() or ch == "_":
            start = i
            i += 1
            while i < n and (clean[i].isalnum() or clean[i] == "_"):
                i += 1
            prev_tok = ("word", clean[start:i].upper())
            continue
        if ch == "[":
            # Exclude physical-table column qualifiers (Fact1[Col], Fact1 [Col], 'Fact 1'[Col])
            # while keeping bare refs, keyword-preceded refs (RETURN[Base]), and _Measures refs
            # (_Measures[Base], _Measures [Base], '_Measures'[Base]).
            is_qualified_col = (
                (prev_tok[0] == "quote" and prev_tok[1] != "_MEASURES")
                or (prev_tok[0] == "word" and prev_tok[1] not in _DAX_PREFIX_KEYWORDS and prev_tok[1] != "_MEASURES")
            )
            i += 1
            buf = []
            while i < n:
                if clean[i] == "]":
                    if i + 1 < n and clean[i + 1] == "]":
                        buf.append("]")
                        i += 2
                        continue
                    i += 1
                    break
                buf.append(clean[i])
                i += 1
            if not is_qualified_col:
                name = "".join(buf).strip().lower()
                if name:
                    yield name
            prev_tok = ("bracket", None)
            continue
        prev_tok = ("op", ch)
        i += 1


def _guard_star_schema_zero_coalesce(dax, related_tables):
    """Wrap star-schema top-level ``COALESCE(..., 0)`` measures with ``IF(NOT ISEMPTY('<fact>'), ...)``.

    In Tableau, ``ZN(expr)`` and ``COUNTD(IF cond THEN [id] END)`` return ``0`` only for dimension
    marks that actually exist in the filtered query result. On a Power BI star schema where a fact
    table joins to dimension or calendar tables (e.g. ``Contact1`` with 2,640 rows or ``Date``),
    unguarded ``COALESCE(..., 0)`` evaluates to ``0`` on EVERY dimension row with zero fact rows,
    flooding bar charts with thousands of phantom zero bars and materializing ``(Blank)`` date
    buckets. Guarding on ``NOT ISEMPTY('<fact>')`` keeps genuine zeros for slices that have fact
    rows (e.g. a provider with PY rows and 0 CY rows) while returning ``BLANK()`` for empty slices.

    Fail-closed: only fires when ``related_tables`` is non-empty (single-table models stay
    byte-identical), ``dax`` is top-level ``COALESCE(..., 0)``, and a single related driving table
    is unambiguously identified. Visual-calc and implicit row-count base measures bypass this.
    """
    if not (isinstance(dax, str) and related_tables):
        return dax
    s = dax.strip()
    if not (s.startswith("COALESCE(") and s.endswith(", 0)")):
        return dax
    rel_set = set(related_tables.keys()) if isinstance(related_tables, dict) else set(related_tables)
    if not rel_set:
        return dax
    # Prefer the driving FILTER('Table', ...) table (ignoring FILTER(ALL('Table'), ...)).
    ftables = {m.group(1).replace("''", "'") for m in _FILTER_TABLE_RE.finditer(s)}
    if len(ftables) == 1:
        t = next(iter(ftables))
        if t in rel_set:
            t_dax = "'" + t.replace("'", "''") + "'"
            return f"IF(NOT ISEMPTY({t_dax}), {s})"
    if not ftables:
        dtables = {
            (m.group(1) or m.group(2)).replace("''", "'")
            for m in _DIRECT_TABLE_REF_RE.finditer(s)
        }
        if len(dtables) == 1:
            t = next(iter(dtables))
            if t in rel_set:
                t_dax = "'" + t.replace("'", "''") + "'"
                return f"IF(NOT ISEMPTY({t_dax}), {s})"
    return dax


def _is_bare_dimensioned_fixed_lod(formula):
    """True when ``formula`` (ignoring ``//`` comments) is a bare dimensioned
    ``{FIXED [d1], ... : <inner>}`` LOD with no enclosing aggregation.

    In Tableau a bare ``{FIXED [Id]: MAX([Amount])}`` is a row-level expression at ``[Id]`` grain
    whose shelf rollup (e.g. ``SUM`` or ``AVG``) is applied by the pill. Translating it as bare
    ``CALCULATE(MAX(...), ALLEXCEPT('T', 'T'[Id]))`` evaluates ``MAX`` across ALL rows whenever
    ``[Id]`` is not on the visual axis (e.g. returning the single largest deal $270,000 instead of
    the $12,907,000 sum on a KPI card). When ``calc_outer_aggs`` records an unambiguous shelf
    aggregation (SUM/AVG/MIN/MAX), re-translating ``AGG(formula)`` emits the faithful
    ``AGGX(SUMMARIZE(...), CALCULATE(...))`` iterator.
    """
    if not formula:
        return False
    lines = [re.sub(r"//[^\r\n]*", "", ln) for ln in str(formula).splitlines()]
    body = " ".join(lines).strip()
    if not (body.startswith("{") and body.endswith("}")):
        return False
    depth = 0
    for idx, ch in enumerate(body):
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0 and idx != len(body) - 1:
                return False
    if depth != 0:
        return False
    return bool(re.match(r"^\{\s*FIXED\b[^:]*\[[^\]]+\][^:]*:", body, re.IGNORECASE))


def _measures_part(calcs, resolve, consumed=None, param_resolver=None, *,
                   calc_lookup=None, approved_calc_dax=None, synth_measures=None,
                   known_tables=None, table_calc_usages=None, order_resolver=None,
                   flag_measures=None, resolve_for=None, inline_calcs=None,
                   related_tables=None, conformed_hubs=None, calc_outer_aggs=None,
                   row_scalar_table=None, colour_palettes=None, semantic_colours=False,
                   row_count_tables=None, relationships=None, related_fixed_lod=None,
                   nullable_columns=(), field_param_specs=None, filter_graph=None):
    """Translate ``calcs`` and render the ``_Measures`` table TMDL + a per-measure report.

    ``calcs`` is an iterable of ``{"name": str, "formula": str}``. Calcs whose name is in
    ``consumed`` (case-insensitive) are skipped -- they have already become field-parameter
    tables and must NOT also be emitted as measures. Returns
    ``(measures_table_tmdl, report, suggestions)`` where report rows record translated/stub
    status and ``suggestions`` is the list of pending assisted-translation suggestions.

    ``param_resolver`` (from ``emit_value_parameters``) inlines a value/what-if
    ``[Parameters].[X]`` reference as its ``[<Param> Value]`` measure. It defaults to ``None``;
    a resolver that returns ``None`` for an unknown parameter falls back to the same inert stub as
    no resolver, so callers that pass no parameters get byte-for-byte identical output.

    ASSISTED TRANSLATION (opt-in): when the deterministic translator falls back to a stub,
    ``suggest_assisted_dax`` is consulted for a recognized idiom (e.g. argmax-over-a-dimension).
    A match is recorded as a clearly-labeled ``TranslationSuggestion`` annotation on the still-inert
    measure and surfaced in ``suggestions`` for human review -- it is NEVER the live expression.
    ``approved_calc_dax`` (``{calc_name: dax}``, case-insensitive) flips a human-approved suggestion
    into the real measure, tagged ``TranslatedBy = assisted translation (human-approved)``. The
    deterministic safe-subset behavior is unchanged: with neither a matching idiom nor an approval,
    output is byte-for-byte identical to before.

    ``inline_calcs`` ({normalized-name: tableau-formula}, keyed by caption AND internal id, lowercased)
    is threaded verbatim into the measure translator so a MEASURE that references a stubbed
    dimension-calc body row-level -- e.g. a parameter-driven date-window boolean consumed inside a
    ``COUNTD(IF ...)`` -- can inline that body (parsed column-mode, pure-boolean, fully consumed,
    single-table) instead of stubbing. Default ``None`` -> byte-for-byte identical prior output.
    """
    consumed_lower = {(c or "").lower() for c in (consumed or set())}
    approved_lower = {(k or "").lower(): v for k, v in (approved_calc_dax or {}).items()}
    # Per-calc resolver selection (island scoping). ``resolve_for`` (optional) maps a calc's home
    # datasource caption -> a field resolver scoped to that island's tables. It is threaded ONLY for a
    # consolidated multi-datasource workbook, where the same caption maps to different physical tables
    # per island, so the pooled ``resolve`` returns None. Default None -- and any calc lacking a
    # ``datasource`` tag, or whose scoped resolver comes back None -- falls through to the global
    # ``resolve``, so single-datasource / standalone output is byte-for-byte identical.
    #
    # FIX 1 (smart island-scope selection): a ``(copy)`` calc mis-TAGGED by document order to an island
    # whose scope leaves its fields unresolved is retagged, at resolve-time, to the single island that
    # resolves them -- fail-closed (see ``_best_scoped_resolver``). ``_island_dss`` is the candidate set
    # of island captions (the distinct ``datasource`` tags on this calc list). Inert when ``resolve_for``
    # is None (single-datasource) or when the tag already fully resolves.
    _island_dss = {(_c or {}).get("datasource") for _c in (calcs or [])}
    _island_dss = {d for d in _island_dss if d}

    def _rc(calc):
        return _best_scoped_resolver(
            (calc or {}).get("formula", ""), (calc or {}).get("datasource"),
            resolve_for, _island_dss, resolve)
    # Sibling-anchored variant of the scoped resolver: an ambiguous system-field caption anchors to a
    # table a UNIQUE sibling in the SAME calc already pins (e.g. row-level DATEDIFF over a unique
    # business date + an ambiguous ``CreatedDate``). Applied at EVERY probe below via ``_arc``; the base
    # ``_rc`` stays un-anchored. Fail-closed / byte-identical where nothing anchors.
    _arc = _anchoring_rc(_rc)
    # Source calcs whose stub is SUPERSEDED by a synthesized date-window flag measure (emitted
    # at the end). Keyed by both the calc caption and its internal id, case-insensitive.
    flag_source_lower = set()
    flag_ref_lookup = {}
    scoped_flag_refs = {}
    for _fm in (flag_measures or []):
        _fm_name = _fm.get("measure")
        for _k in (_fm.get("source_calc_name"), _fm.get("source_calc_id"), _fm.get("source_caption")):
            if _k:
                _kl = str(_k).strip().lower()
                flag_source_lower.add(_kl)
                if _fm_name:
                    if _fm.get("source_datasource"):
                        scoped_flag_refs.setdefault(_kl, {})[_fm["source_datasource"]] = _fm_name
                    else:
                        flag_ref_lookup[_kl] = _fm_name
    measures_tmdl = ""
    report = []
    suggestions = []
    # A measure NAME must be unique inside _Measures. TMDL merges two objects that declare the same
    # name, so a second one carrying its own `expression` is not a duplicate to be ignored -- it is a
    # HARD LOAD FAILURE: "TMDL objects cannot be merged because both declare the same property:
    # expression", and Power BI Desktop refuses to open the project at all. Nothing downstream can
    # recover from it, so uniqueness is enforced here, at the single point every measure is emitted.
    #
    # This is reachable from ordinary workbooks: Tableau identifies a calc by its INTERNAL name and
    # lets two distinct calcs share one caption, while we name measures by caption. Observed on the
    # Salesforce Nonprofit "(Intake Only)" workbook, which carries two copies of
    # `IF LAST()=0 THEN RUNNING_SUM([Closed Inbound Referrals])END` -- same caption, same formula,
    # different internal names -- and whose migrated project would not open.
    #
    # Two collisions, two different right answers:
    #   * SAME name + SAME expression -> the two source calcs are the same calculation, so emit it
    #     ONCE. Both binder entries then resolve to that one measure, which is what they mean.
    #   * SAME name + DIFFERENT expression -> genuinely different calculations that happen to share
    #     a caption. Renaming is the only way to keep both, so suffix the later one and hand the
    #     caller the emitted name to record on its report row.
    _emitted_measures = {}
    _measure_specs = []

    def _gen_measure(name, formula, dax=None, **kw):
        """Register a measure with its unique emitted name."""
        base = dax_safe_measure_name(name).strip()
        expr = dax if dax else "BLANK()"
        prior = _emitted_measures.get(base.lower())
        if prior is not None and prior == expr:
            return base
        final = base
        if prior is not None:
            # Same caption, DIFFERENT expression: two genuinely different calcs. Renaming keeps
            # both rather than dropping one, at the cost that a report reference written against
            # the shared caption resolves to the first. That is a disclosed degradation; an
            # unopenable project is not.
            n = 2
            while ("%s %d" % (base, n)).lower() in _emitted_measures:
                n += 1
            final = "%s %d" % (base, n)
        _emitted_measures[final.lower()] = expr
        _measure_specs.append((final, formula, dax, kw))
        return final
    # Author-declared number format per calc (currency/percent/precision), decoded conservatively
    # at extraction onto ``format_string`` (see ``tableau_measure_format_to_pbi``). Keyed by BOTH
    # caption and internal ``Calculation_*`` token, case-insensitive, so a measure emitted under
    # either name recovers its format. Empty when no calc carries a decodable code -> the emitted
    # ``formatString`` line is simply absent and output is byte-for-byte identical to before.
    fmt_by_name = {}
    for _c in (calcs or []):
        _fs = _c.get("format_string")
        if not _fs:
            continue
        for _k in (_c.get("name"), _c.get("internal_name")):
            if _k:
                fmt_by_name[str(_k).strip().lower()] = _fs

    def _fmt(nm):
        return fmt_by_name.get((nm or "").strip().lower())
    # Cross-calc references (g2): a calc may reference another calc by name -- e.g.
    # ``[count orders] + 100`` -- which becomes a DAX measure reference once the referent is itself
    # a translated measure. Pre-pass to a FIXPOINT building a {key -> (measure_name, dtype)} map of
    # every translatable calc, keyed by BOTH its caption and its internal ``Calculation_xxxx`` token
    # (Tableau formulas may use either form). Fail-closed: a calc that only stubs never enters the
    # map, so anything referencing it still stubs rather than emitting a phantom. Independent calcs
    # are unaffected (the map only adds an acceptance path for an otherwise-failing bare reference),
    # so output is byte-identical when no calc references another.
    measure_refs = {}
    # Workbook table calcs translate FIRST: they carry the addressing the plain measure path lacks,
    # so a translated field calc both (a) seeds ``measure_refs`` -- under its caption AND its bare
    # ``Calculation_*`` token -- so a cross-calc like ``2 * [Standard of Deviation]`` resolves, and
    # (b) SUPERSEDES the same calc's addressing-less plain stub (skipped below) so it is not emitted
    # twice. With no usages this is inert and the output is byte-for-byte unchanged.
    # A percent-difference quick table calc is computed over a NAMED base calc (the pilot's
    # ``[count orders] + 100``); to emit a self-contained aggregate the translator inlines that
    # base's formula, so seed a {calc-id/caption(lower) -> formula} lookup from the calcs here.
    base_formula_lookup = {}
    base_datatype_lookup = {}
    for c in (calcs or []):
        nm = (c.get("name") or "").strip().lower()
        tid = str(c.get("internal_name") or "").strip().lower()
        # Tableau's declared result type, keyed the same two ways as the formula. A table-calc row is
        # built from a worksheet USAGE, not from the calc declaration, so it has no datatype of its
        # own -- and without one the colour-twin pass cannot tell that ``New Max2?`` is a boolean.
        _dt = str(c.get("datatype") or "").strip()
        if _dt:
            if nm:
                base_datatype_lookup[nm] = _dt
            if tid:
                base_datatype_lookup[tid] = _dt
        formula = c.get("formula") or ""
        if not formula:
            continue
        if nm:
            base_formula_lookup[nm] = formula
        if tid:
            base_formula_lookup[tid] = formula
    calc_ds_by_key = {}
    for c in calcs or []:
        ds = c.get("datasource")
        if not ds:
            continue
        for k in ((c.get("name") or "").strip().lower(),
                  str(c.get("internal_name") or "").strip().strip("[]").lower()):
            if k:
                calc_ds_by_key[k] = ds
    _all_tc_usages = (list(table_calc_usages or [])
                      + _twin_addressing_usages(calcs, table_calc_usages)
                      + _nested_scope_addressing_usages(calcs, table_calc_usages))
    tablecalc_rows, superseded = _table_calc_measures(
        _all_tc_usages,
        resolve, known_tables, consumed_lower,
        base_formula_lookup=base_formula_lookup, order_resolver=order_resolver,
        param_resolver=param_resolver, resolve_for=resolve_for,
        calc_ds_by_key=calc_ds_by_key, related_tables=related_tables,
        conformed_hubs=conformed_hubs, inline_calcs=inline_calcs,
        field_param_specs=field_param_specs, filter_graph=filter_graph)
    # Force-translate UNPLACED percent-difference calcs (referenced only inside a colour rule /
    # tooltip) by inheriting a window from their placed consumer. These are emitted alongside the
    # addressed table-calc measures and likewise SUPERSEDE their addressing-less plain stub. Inert
    # (``[]``/empty) when no such calc exists, so the plain path is byte-for-byte unchanged.
    forced_rows, forced = _forced_percent_diff_measures(
        calcs, table_calc_usages, resolve, known_tables, consumed_lower, superseded,
        base_formula_lookup=base_formula_lookup, order_resolver=order_resolver)
    tablecalc_rows = tablecalc_rows + forced_rows
    superseded = superseded | forced
    # Carry the source calc's declared datatype onto the table-calc row. The row was built from a
    # worksheet usage, so it has none; without it a BOOLEAN table calc on the Colour shelf (the
    # ordinary "highlight the mark that set a new max" idiom) is invisible to the colour-twin pass,
    # and the report emits a Field-value reference to a twin the model never creates.
    for r in tablecalc_rows:
        if r.get("datatype"):
            continue
        _src = r.get("source") or {}
        for _k in (str(_src.get("calc_id") or "").strip().strip("[]").lower(),
                   str(_src.get("field_caption") or "").strip().lower(),
                   str(r.get("measure") or "").strip().lower()):
            if _k and _k in base_datatype_lookup:
                r["datatype"] = base_datatype_lookup[_k]
                break
    direct_measure_tables = {}
    measure_tables = {}
    lineage_sources = {}  # {measure_name_lower: (tableau_formula, dax_str)}
    _known_t_lower = {str(t).lower(): t for t in (known_tables or ())}

    def _tables_from_dax(dax_str):
        """Quote- and comment-aware single-pass extractor for DAX table references.

        Strips comments, skips double-quoted string literals (``"..."``) and bracketed identifiers
        (``[...]``), collects single-quoted table names (``'Fact "A"'`` with ``''`` escapes intact),
        and collects unquoted bare identifiers matching ``known_tables`` that are not function calls
        (catching ``COUNTROWS(CALCULATETABLE(Fact1))``, ``Fact1[Col]``, etc.).
        """
        clean = _strip_dax_comments(dax_str)
        if not clean:
            return set()
        found = set()
        n = len(clean)
        i = 0
        while i < n:
            ch = clean[i]
            if ch == '"':
                i += 1
                while i < n:
                    if clean[i] == '"':
                        if i + 1 < n and clean[i + 1] == '"':
                            i += 2
                            continue
                        i += 1
                        break
                    i += 1
                continue
            if ch == "'":
                i += 1
                buf = []
                while i < n:
                    if clean[i] == "'":
                        if i + 1 < n and clean[i + 1] == "'":
                            buf.append("'")
                            i += 2
                            continue
                        i += 1
                        break
                    buf.append(clean[i])
                    i += 1
                tname = "".join(buf)
                if tname:
                    if _known_t_lower:
                        hit = _known_t_lower.get(tname.lower())
                        if hit:
                            found.add(hit)
                    else:
                        found.add(tname)
                continue
            if ch == "[":
                i += 1
                while i < n:
                    if clean[i] == "]":
                        if i + 1 < n and clean[i + 1] == "]":
                            i += 2
                            continue
                        i += 1
                        break
                    i += 1
                continue
            if ch.isalpha() or ch == "_":
                start = i
                i += 1
                while i < n and (clean[i].isalnum() or clean[i] == "_"):
                    i += 1
                ident = clean[start:i]
                # Skip function names (immediately followed by '(' modulo whitespace).
                j = i
                while j < n and clean[j].isspace():
                    j += 1
                if j < n and clean[j] == "(":
                    continue
                if _known_t_lower:
                    hit = _known_t_lower.get(ident.lower())
                    if hit:
                        found.add(hit)
                continue
            i += 1
        return found

    for r in tablecalc_rows:
        entry = (r["measure"], _tableau_dtype(r.get("datatype")))
        measure_refs[r["measure"].strip().lower()] = entry
        cid = (r["source"].get("calc_id") or "").strip().lower()
        if cid:
            measure_refs[cid] = entry
        _td = _tables_from_dax(r.get("dax"))
        if _td:
            direct_measure_tables[entry[0].lower()] = set(_td)
        lineage_sources[entry[0].lower()] = (r.get("tableau_formula") or "", r.get("dax") or "")
    # Seed measure_refs with HUMAN-APPROVED / second-compiler keystones (``approved_calc_dax``)
    # BEFORE the deterministic fix-point below, so authoring an IRREDUCIBLE base -- e.g. a
    # WINDOW_/RUNNING_ table calc the deterministic tier cannot render at datasource scope --
    # CASCADES: every dependent that stubbed ONLY because that base was an untranslatable measure
    # now translates deterministically by referencing the approved measure, and (because the seed
    # precedes the fix-point) so do ITS dependents, to any depth. This turns "author the whole
    # nesting chain" into "author only the few irreducible keystones"; the rest fall out for free.
    # Faithful + fail-closed: the emitted reference is a DAX measure reference -- exactly Tableau's
    # own calc->calc structure; a dependent carrying ANY other unsupported construct still stubs;
    # and the approved base's output type defaults to number (the dominant aggregate-measure case,
    # overridable via an additive ``dtype`` on the approval), so a type check can only make a
    # dependent STUB, never emit wrong DAX. Keyed by caption AND internal Calculation_* token
    # because dependents use either form. A calc that is consumed / flag-superseded /
    # table-calc-superseded is skipped -- it is not emitted as a plain measure, so it is not a
    # valid reference target. Inert (measure_refs unchanged, output byte-identical) with no approval.
    for _ac in (calcs or []):
        _anm = (_ac.get("name") or "").strip()
        _atid = str(_ac.get("internal_name") or "").strip()
        if not _anm or _anm.lower() in consumed_lower:
            continue
        if _anm.lower() in flag_source_lower or _atid.lower() in flag_source_lower:
            continue
        if _superseded_by_table_calc(_ac, superseded):
            continue
        _aval = approved_lower.get(_anm.lower())
        if _aval is None and _atid:
            _aval = approved_lower.get(_atid.lower())
        _adax, _atbl = _approved_entry(_aval)
        if not _adax:
            continue
        _aentry = (dax_safe_measure_name(_anm), _approved_dtype(_aval) or "number")
        measure_refs[_anm.lower()] = _aentry
        if _atid:
            measure_refs[_atid.lower()] = _aentry
        _atabs = _tables_from_dax(_adax)
        for _fr in field_references(_ac.get("formula") or ""):
            if not _fr["qualified"]:
                _r = _arc(_ac)(_fr["caption"])
                if _r and _r[0]:
                    _atabs.add(_r[0])
        if _atabs:
            direct_measure_tables[_aentry[0].lower()] = set(_atabs)
        lineage_sources[_aentry[0].lower()] = (_ac.get("formula") or "", _adax)
    pending = [c for c in (calcs or [])
               if (c.get("name") or "").lower() not in consumed_lower
               and not _superseded_by_table_calc(c, superseded)]
    nullable_measures = set()
    scalar_measure_refs = {}
    _PURE_PARAM_CALC_RE = re.compile(r"^\s*\[Parameters?\]\.\[[^\]]+\]\s*$", re.IGNORECASE)

    def _is_table_scoped_lod_formula(formula):
        """True iff the whole Tableau formula is a single 0-dimension table-scoped LOD
        (``{ FIXED : ... }`` or ``{ AGG(...) }``). Under Tableau's LOD replication rule, a
        0-dimension LOD is unconditionally coarser than or equal to every view grain, so
        outer ``SUM``/``AVG``/``MIN``/``MAX``/``MEDIAN`` all replicate the exact same scalar."""
        s = re.sub(r"//[^\n]*", "", formula or "").strip()
        if not (s.startswith("{") and s.endswith("}")):
            return False
        depth, in_str, quote = 0, False, None
        for idx, ch in enumerate(s):
            if in_str:
                if ch == quote:
                    in_str = False
                continue
            if ch in ("'", '"'):
                in_str, quote = True, ch
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0 and idx != len(s) - 1:
                    return False
        if depth != 0:
            return False
        inner = s[1:-1].strip()
        if re.match(r"^FIXED\s*:", inner, re.IGNORECASE):
            return True
        if re.match(r"^(?:FIXED|INCLUDE|EXCLUDE)\b", inner, re.IGNORECASE):
            return False
        return bool(inner)

    def translate(calc):
        dax, reason, used, dtype = translate_tableau_calc_to_dax_typed(
            calc.get("formula", ""), _arc(calc), param_resolver=param_resolver,
            measure_refs=measure_refs, known_tables=known_tables, inline_calcs=inline_calcs,
            related_tables=related_tables, conformed_hubs=conformed_hubs,
            nullable_measures=nullable_measures, scalar_measure_refs=scalar_measure_refs,
            nullable_columns=nullable_columns, filter_graph=filter_graph,
            measure_tables=measure_tables, relationships=relationships)
        if dax is None and related_fixed_lod and calc.get("related_fixed_lod_usage") is not None:
            match = related_fixed_lod(calc)
            if match is not None:
                return match, bool(match[0])
        return (dax, reason, used, dtype), False

    def _direct_formula_tables(formula_text, direct_tables=None, calc_resolver=None):
        out_t = set(direct_tables or ())
        if calc_resolver is not None:
            for fr in field_references(formula_text or ""):
                if not fr["qualified"] and fr["caption"].strip().lower() not in measure_refs:
                    res = calc_resolver(fr["caption"])
                    if res and res[0]:
                        out_t.add(res[0])
        return out_t

    changed = True
    while changed and pending:
        changed = False
        still = []
        for calc in pending:
            cname = calc["name"]
            (cdax, _r, _t, cdtype), is_related_fixed = translate(calc)
            if cdax:
                # The reference must name the measure as EMITTED, not as Tableau captioned it.
                entry = (dax_safe_measure_name(cname), cdtype or "number")
                d_tables = set(_t or ()) | _tables_from_dax(cdax)
                # Record ONLY direct source tables here; transitive closure is computed from final
                # emitted expressions below so declaration/approval order can never leak stale lineage.
                if d_tables:
                    direct_measure_tables[entry[0].lower()] = d_tables
                else:
                    direct_measure_tables.pop(entry[0].lower(), None)
                lineage_sources[entry[0].lower()] = (calc.get("formula", ""), cdax)
                if cdtype == "number" and (is_related_fixed or (
                        nullable_measures and any(
                            measure_refs.get(f["caption"].strip().lower(), (None,))[0] in nullable_measures
                            for f in field_references(calc.get("formula", "")) if not f["qualified"]))):
                    nullable_measures.add(entry[0])
                measure_refs[cname.strip().lower()] = entry
                tid = calc.get("internal_name")
                if tid:
                    measure_refs[str(tid).strip().lower()] = entry
                if (_PURE_PARAM_CALC_RE.fullmatch(calc.get("formula") or "")
                        or _is_table_scoped_lod_formula(calc.get("formula") or "")):
                    scalar_measure_refs[cname.strip().lower()] = entry
                    if tid:
                        scalar_measure_refs[str(tid).strip().lower()] = entry
                changed = True
            else:
                still.append(calc)
        pending = still
    # Register flag-gated inner measures (`IF Max([Date Filter]) THEN [Measure] END`) into
    # ``measure_refs`` before pass-2 table-calc translation so table calcs referencing them (e.g.
    # `WINDOW_MAX([New Inbound Referrals in Date Range]) * 1.2`) resolve cleanly to `[Measure]`.
    if pending and (flag_ref_lookup or scoped_flag_refs):
        for calc in pending:
            cname = calc["name"]
            if (cname or "").strip().lower() in flag_source_lower or \
                    str(calc.get("internal_name") or "").strip().lower() in flag_source_lower:
                continue
            refs = {tok: nm for tok, nm in flag_ref_lookup.items() if tok not in scoped_flag_refs}
            for tok, candidates in scoped_flag_refs.items():
                match = candidates.get(calc.get("datasource"))
                if match is not None:
                    refs[tok] = match
            _fdax, _ = translate_flag_gated_measure(
                calc.get("formula", ""), _arc(calc), refs, param_resolver=param_resolver,
                measure_refs=measure_refs, known_tables=known_tables,
                related_tables=related_tables, conformed_hubs=conformed_hubs,
                filter_graph=filter_graph, measure_tables=measure_tables)
            if _fdax:
                entry = (dax_safe_measure_name(cname), _tableau_dtype(calc.get("datatype")))
                f_tables = _direct_formula_tables(
                    calc.get("formula", ""), calc_resolver=_arc(calc)) | _tables_from_dax(_fdax)
                if f_tables:
                    direct_measure_tables[entry[0].lower()] = f_tables
                else:
                    direct_measure_tables.pop(entry[0].lower(), None)
                lineage_sources[entry[0].lower()] = (calc.get("formula", ""), _fdax)
                measure_refs[cname.strip().lower()] = entry
                tid = calc.get("internal_name")
                if tid:
                    measure_refs[str(tid).strip().lower()] = entry
    # Rebuild ``measure_tables`` from scratch from each measure's FINAL direct source tables, then
    # propagate to a transitive fix-point across all deterministic, flag-gated, pass-1 table-calc,
    # and surviving approved_calc_dax measures. Rebuilding from final direct tables guarantees that
    # declaration order and overridden pre-seeded approvals can never leak stale tables downstream.
    measure_tables = {m: set(direct_measure_tables.get(m, ())) for m in lineage_sources}
    if lineage_sources:
        _lin_changed = True
        while _lin_changed:
            _lin_changed = False
            for _mlow, (_mform, _mdax) in lineage_sources.items():
                _cur = measure_tables.setdefault(_mlow, set())
                _before = len(_cur)
                for _fr in field_references(_mform or ""):
                    if not _fr["qualified"]:
                        _re = measure_refs.get(_fr["caption"].strip().lower())
                        if _re:
                            _cur |= measure_tables.get(_re[0].lower(), set())
                for _dk in _dax_bare_measure_refs(_mdax or ""):
                    _cur |= measure_tables.get(_dk, set())
                    _re = measure_refs.get(_dk)
                    if _re:
                        _cur |= measure_tables.get(_re[0].lower(), set())
                if len(_cur) > _before:
                    _lin_changed = True
    # Pass 2 of table-calc translation: now that plain measures (including cross-table COUNTD-IF,
    # FIXED LODs, flag-gated measures, and earlier table calcs) are registered in ``measure_refs``,
    # retry any remaining table-calc usages so expressions like ``TOTAL([Inbound Referrals])``,
    # ``IF LAST()=0 THEN RUNNING_SUM([Closed Inbound Referrals]) END``, or
    # ``WINDOW_MAX([New Inbound Referrals in Date Range]) * 1.2`` translate cleanly over the
    # already-emitted measures.
    if _all_tc_usages and measure_refs:
        tc_rows2, sup2 = _table_calc_measures(
            _all_tc_usages,
            resolve, known_tables, consumed_lower,
            base_formula_lookup=base_formula_lookup, order_resolver=order_resolver,
            param_resolver=param_resolver, resolve_for=resolve_for,
            calc_ds_by_key=calc_ds_by_key, measure_refs=measure_refs,
            related_tables=related_tables, conformed_hubs=conformed_hubs,
            inline_calcs=inline_calcs, skip_keys=superseded,
            field_param_specs=field_param_specs, filter_graph=filter_graph,
            measure_tables=measure_tables)
        if tc_rows2:
            for r in tc_rows2:
                if not r.get("datatype"):
                    _src = r.get("source") or {}
                    for _k in (str(_src.get("calc_id") or "").strip().strip("[]").lower(),
                               str(_src.get("field_caption") or "").strip().lower(),
                               str(r.get("measure") or "").strip().lower()):
                        if _k and _k in base_datatype_lookup:
                            r["datatype"] = base_datatype_lookup[_k]
                            break
                entry = (r["measure"], _tableau_dtype(r.get("datatype")))
                measure_refs[r["measure"].strip().lower()] = entry
                cid = (r["source"].get("calc_id") or "").strip().lower()
                if cid:
                    measure_refs[cid] = entry
            tablecalc_rows = tablecalc_rows + tc_rows2
            superseded = superseded | sup2

    # Stub-reference pool for the parameter-DISPATCHER rescue (``translate_param_dispatcher_calc``).
    # A dispatcher -- ``CASE [Parameters].[P] WHEN 1 THEN <metric a> WHEN 2 THEN <metric b> ...``,
    # a dashboard's control surface -- stubs WHOLESALE when a single branch will not translate, so
    # every selection renders blank rather than only the one. A branch naming a sibling calc that
    # this model DOES emit (even as an inert ``BLANK()`` stub) can keep its slot pointing at that
    # measure: it reads blank today, exactly as the whole dispatcher did, and becomes correct for
    # free the moment that sibling's own translation lands. Keyed by caption AND internal
    # ``Calculation_*`` token because a formula may use either form.
    #
    # Deliberately NARROW, and never a general reference channel: entries are handed ONLY to the
    # dispatcher rescue, never merged into ``measure_refs``. Seeding ``measure_refs`` with stubs
    # would let ANY measure translate into DAX that silently reads a blank -- the exact
    # "structurally valid, semantically absent" failure this repairs. Skipped for anything not
    # emitted as a plain measure (consumed / flag-superseded / table-calc-superseded), for anything
    # already a real reference target, and for another DISPATCHER (whose rescued DAX is real, so
    # pointing one at another could close a measure-reference cycle; a plain stub is always
    # ``BLANK()`` and cannot).
    dispatcher_stub_refs = {}
    for _sc in (calcs or []):
        _snm = (_sc.get("name") or "").strip()
        if not _snm:
            continue
        _skey = _snm.lower()
        _stid = str(_sc.get("internal_name") or "").strip()
        if _skey in consumed_lower or _skey in measure_refs:
            continue
        if _skey in flag_source_lower or (_stid and _stid.lower() in flag_source_lower):
            continue
        if _superseded_by_table_calc(_sc, superseded):
            continue
        if is_param_dispatcher_calc(_sc.get("formula") or ""):
            continue
        _sentry = (dax_safe_measure_name(_snm), _tableau_dtype(_sc.get("datatype")))
        dispatcher_stub_refs[_skey] = _sentry
        if _stid:
            dispatcher_stub_refs[_stid.lower()] = _sentry
    # Aggregating measures synthesized for measure-swap field parameters (a NAMEOF'd raw column is
    # grouped-by, not aggregated, so each measure-swap candidate needs a real SUM measure to point at).
    for sm in (synth_measures or []):
        _gen_measure(
            sm["name"], sm.get("tableau_formula", ""), sm["dax"],
            translated_by="deterministic (measure-swap aggregation)",
            format_string=_fmt(sm["name"]))
    for calc in calcs or []:
        name, formula = calc["name"], calc.get("formula", "")
        if name.lower() in consumed_lower:
            continue
        if (name or "").strip().lower() in flag_source_lower or \
                str(calc.get("internal_name") or "").strip().lower() in flag_source_lower:
            continue  # superseded by a synthesized date-window flag measure (emitted below).
        if _superseded_by_table_calc(calc, superseded):
            continue  # the addressed table-calc form (emitted below) is the faithful one.
        (dax, reason, _, _), _ = translate(calc)
        # Bare dimensioned ``{FIXED [Id]: AGG(...)}`` consumed under ONE unambiguous outer shelf
        # aggregation (e.g. ``sum:Calculation_...:qk`` or ``avg:Calculation_...:qk``): bare
        # ``CALCULATE(AGG(...), ALLEXCEPT(...))`` returns the inner AGG across ALL rows when the
        # grain dimension is absent from the visual (e.g. a KPI card showing the max deal instead
        # of the sum, or max age instead of average age). Wrap with the captured shelf aggregation
        # so ``SUMX/AVERAGEX(SUMMARIZE(...), CALCULATE(...))`` matches Tableau at every grain.
        agg_provenance = None
        lod_rollups = {}
        outer_agg = (calc_outer_aggs or {}).get((name or "").strip().lower()) \
            or (calc_outer_aggs or {}).get(_calc_id_key(calc))
        if dax and calc_outer_aggs and _is_bare_dimensioned_fixed_lod(formula):
            choices = (outer_agg if isinstance(outer_agg, tuple)
                       else (outer_agg,) if outer_agg in ("SUM", "AVG", "MIN", "MAX") else ())
            for _fagg in choices:
                _fdax, _freason, _, _ = translate_tableau_calc_to_dax_typed(
                    f"{_fagg}(\n{formula}\n)", _arc(calc),
                    param_resolver=param_resolver, measure_refs=measure_refs,
                    scalar_measure_refs=scalar_measure_refs,
                    known_tables=known_tables, related_tables=related_tables,
                    conformed_hubs=conformed_hubs,
                    inline_calcs=inline_calcs, nullable_columns=nullable_columns)
                if _fdax:
                    if len(choices) == 1:
                        dax, reason, agg_provenance = _fdax, "ok", _fagg
                    else:
                        lod_rollups[_fagg.capitalize()] = _fdax
        # Parameter-driven ROW-LEVEL calc consumed under one outer aggregation (e.g.
        # MAX(DATEDIFF([Date Parameter], [Order Date]))). Measure mode (above) correctly stubs its
        # bare row-level column, and the row-level pre-router refused it (a parameter has no static
        # calc-column form), so rescue it here as an AGGX measure with the pill's aggregation --
        # slicer-reactive by construction. Fail-closed: only when the pill aggregation was captured
        # AND the body translates column-mode-with-param to one fact table (else byte-identical stub).
        if not dax and isinstance(outer_agg, str):
            _agg = outer_agg
            if _agg:
                if reason == "bare INCLUDE LOD requires an enclosing aggregation" and _agg in ("SUM", "AVG", "MIN", "MAX"):
                    _idax, _ireason, _, _ = translate_tableau_calc_to_dax_typed(
                        f"{_agg}({formula})", _arc(calc),
                        param_resolver=param_resolver, measure_refs=measure_refs,
                        scalar_measure_refs=scalar_measure_refs,
                        known_tables=known_tables, related_tables=related_tables,
                        conformed_hubs=conformed_hubs,
                        inline_calcs=inline_calcs, nullable_columns=nullable_columns)
                    if _idax:
                        dax, reason, agg_provenance = _idax, "ok", _agg
                if not dax and param_resolver:
                    _adax, _areason, _ = translate_aggregated_param_row_calc(
                        formula, _agg, _arc(calc), param_resolver=param_resolver,
                        known_tables=known_tables, inline_calcs=inline_calcs)
                    if _adax:
                        dax, reason, agg_provenance = _adax, "ok", _agg
        # Direct parameter-conditioned numeric row-level measure (e.g.
        # ``IF [Region] = [Parameters].[Region Param] THEN [Sales] END``) with no explicit non-SUM
        # shelf aggregation: Tableau's universal default rollup for unaggregated numeric measure
        # calcs is SUM -> ``SUMX('T', <row_dax>)``. Fail-closed: requires numeric output on 1 table.
        if (not dax and param_resolver
                and "[parameters]" in (formula or "").lower()
                and "bare row-level field" in (reason or "")):
            _sdax, _sreason, _ = translate_aggregated_param_row_calc(
                formula, "SUM", _arc(calc), param_resolver=param_resolver,
                known_tables=known_tables, inline_calcs=inline_calcs)
            if _sdax:
                dax, reason, agg_provenance = _sdax, "ok", "SUM"
        # Shape 3 -- a row-level measure-role calc that reaches a parameter INDIRECTLY through a
        # date-filter boolean it references, e.g. ``IF <conds> AND [Date Filter] THEN {FIXED [key]:
        # MIN(DATEDIFF(...))} END``. There is no pill aggregation to read (a role=measure calc carries
        # no ``sum:`` prefix on the shelf), so Tableau applies its default SUM. The whole IF translates
        # column-mode to a per-row scalar that is BLANK for non-qualifying rows (the FIXED-LOD keeps its
        # own ALLEXCEPT grain), so ``SUMX('T', <scalar>)`` reproduces ``SUM(IF ... THEN {FIXED ...}
        # END)`` faithfully. Fail-closed inside translate_aggregated_param_row_calc: fires only when the
        # formula references an inline-able boolean AND the body resolves to one fact table.
        lod_gated = False
        if not dax and param_resolver and inline_calcs:
            _references_inline = any(
                ("[" + str(_k).lower() + "]") in (formula or "").lower() for _k in inline_calcs)
            if _references_inline:
                _ldax, _lreason, _ = translate_aggregated_param_row_calc(
                    formula, "SUM", _arc(calc), param_resolver=param_resolver,
                    known_tables=known_tables, inline_calcs=inline_calcs)
                if _ldax:
                    dax, reason, lod_gated = _ldax, "ok", True
        # Shape 2 -- flag-gated inner measure: ``IF Max([Date Filter]) THEN [Measure] END``.
        # The MAX-of-a-row-level-boolean stubs above; collapse it to ``IF([<Flag>]=1, [Measure])``
        # using the synthesized keep-flag measure. Fail-closed inside the recognizer.
        flag_gated = False
        if not dax and (flag_ref_lookup or scoped_flag_refs):
            refs = {token: name for token, name in flag_ref_lookup.items() if token not in scoped_flag_refs}
            for token, candidates in scoped_flag_refs.items():
                match = candidates.get(calc.get("datasource"))
                if match is not None:
                    refs[token] = match
            _fdax, _freason = translate_flag_gated_measure(
                formula, _arc(calc), refs, param_resolver=param_resolver,
                measure_refs=measure_refs, known_tables=known_tables,
                related_tables=related_tables, conformed_hubs=conformed_hubs,
                filter_graph=filter_graph, measure_tables=measure_tables)
            if _fdax:
                dax, reason, flag_gated = _fdax, "ok", True
        # Shape 4 -- PARAMETER DISPATCHER whose branches are all fine but one: ``CASE
        # [Parameters].[P] WHEN 1 THEN <metric a> ... WHEN n THEN <metric n> END``. The plain
        # translator is all-or-nothing, so ONE unrenderable branch blanks every selection -- the
        # single largest cause of empty charts in the corpus (0088's ``Sort By`` / ``Select
        # Metric``, 3 of 4 branches each, 5 visuals). Rebuild it from the branches that survive,
        # keeping a branch that names an emitted sibling stub so it self-heals when that sibling
        # lands. Fail-closed inside the recognizer: needs >=1 genuinely translated branch, so a
        # dispatcher whose every branch is blank (0088's ``Select Metric Decimal``) stays a stub
        # rather than becoming a translated measure that says nothing.
        dispatcher_partial = None
        if not dax and param_resolver:
            _pdax, _preason, _pdetail = translate_param_dispatcher_calc(
                formula, _arc(calc), param_resolver=param_resolver, measure_refs=measure_refs,
                known_tables=known_tables, inline_calcs=inline_calcs,
                related_tables=related_tables, conformed_hubs=conformed_hubs,
                stub_measure_refs=dispatcher_stub_refs,
                exclude_keys=(name, calc.get("internal_name")),
                filter_graph=filter_graph, measure_tables=measure_tables)
            if _pdax:
                dax, reason, dispatcher_partial = _pdax, "ok", _pdetail
        row = {
            "measure": dax_safe_measure_name(name),
            "status": "translated" if dax else "stub",
            "reason": reason,
            "dax": dax,
            "tableau_formula": formula,
            # Tableau's declared result type (additive, absent when the extractor did not supply
            # one). Read by the categorical colour-twin pass to tell a STRING-valued measure from a
            # numeric one EXACTLY, rather than inferring it from the shape of the translated DAX.
            "datatype": calc.get("datatype"),
            # Cross-layer source identity (additive): lets the viz/report layer deterministically
            # bind a worksheet field-instance / calc token to this emitted measure. The status above
            # tells the binder whether to bind now (translated / assisted-approved) or degrade.
            "source": {
                "kind": "calc_column",
                "model_table": "_Measures",
                "field_caption": name,
                "calc_instance_token": calc.get("internal_name"),
                "intent": "measure",
            },
        }
        if dax:
            dax = _guard_star_schema_zero_coalesce(dax, related_tables)
            row["dax"] = dax
            if agg_provenance:
                _gen_measure(
                    name, formula, dax,
                    translated_by=f"deterministic (parameter-driven {agg_provenance} over row-level calc)",
                    format_string=_fmt(name))
            elif flag_gated:
                _gen_measure(
                    name, formula, dax,
                    translated_by="deterministic (flag-gated inner measure over date-window keep-flag)",
                    format_string=_fmt(name))
            elif lod_gated:
                _gen_measure(
                    name, formula, dax,
                    translated_by="deterministic (default-SUM over param-gated row-level FIXED LOD)",
                    format_string=_fmt(name))
            elif dispatcher_partial:
                # A rebuilt dispatcher LEAVES the needs-review list, so the selections that are
                # still blank have to be stated here or the repair reproduces the very defect it
                # fixes: a measure that binds, validates and lints clean while saying nothing for
                # some of its inputs. The provenance names them in the model file itself; the
                # report row below carries the structured form.
                row["dispatcher_partial"] = dispatcher_partial
                _gen_measure(
                    name, formula, dax,
                    translated_by=_dispatcher_provenance(dispatcher_partial),
                    format_string=_fmt(name))
            else:
                _gen_measure(name, formula, dax,
                                                          format_string=_fmt(name))
            if lod_rollups:
                # SUM and AVG of the same FIXED grain are different columns in the report.
                row["lod_rollups"] = {
                    agg: _gen_measure(f"{name} ({agg})", formula, expr,
                                      translated_by=f"deterministic ({agg} over FIXED LOD)",
                                      format_string=_fmt(name))
                    for agg, expr in lod_rollups.items()
                }
            report.append(row)
            continue

        # Deterministic fallback -> consult the assisted-translation idiom registry.
        sugg = suggest_assisted_dax(formula, _arc(calc), calc_lookup=calc_lookup)
        # A measure always lands in the shared _Measures table, so an approval's optional target
        # table (the additive dict form) is not applicable here -- only its DAX is consumed.
        approved_dax, _approved_tbl = _approved_entry(approved_lower.get(name.lower()))
        if approved_dax:
            approved_expr = " ".join(_strip_dax_comments(approved_dax).split())  # collapse safely to one valid DAX line
            _gen_measure(
                name, formula, approved_expr,
                translated_by="assisted translation (human-approved)",
                format_string=_fmt(name))
            row["status"] = "assisted-approved"
            row["dax"] = approved_expr
            if sugg:
                row["assisted_pattern"] = sugg["pattern"]
        elif sugg:
            _gen_measure(name, formula, None, suggestion=sugg,
                                                     format_string=_fmt(name), reason=reason)
            row["status"] = "assisted-suggested"
            row["assisted_suggestion"] = sugg
            suggestions.append({"measure": name, **sugg})
        else:
            # Stub. Carry the translator's own diagnosis onto the TMDL annotation (#167): it is
            # already in `row["reason"]` for the handover, and a debugger opens the model first.
            _gen_measure(name, formula, None,
                                                     format_string=_fmt(name), reason=reason)
        report.append(row)
    # Emit the translated workbook table calcs (addressing-bearing) after the plain measures. Each
    # preserves its original Tableau formula as ``TableauFormula`` and is tagged with the addressing
    # provenance; its ``source`` carries the full instance token + bare calc id the binder joins on.
    for r in tablecalc_rows:
        # Record the name the measure was actually EMITTED under: a derived table-calc name is built
        # from its base's Tableau caption, so it inherits any DAX-hostile brackets and would leave
        # the report row naming an object the model does not contain.
        r["measure"] = _gen_measure(
            r["measure"], r["tableau_formula"], r["dax"],
            translated_by=r.get("translated_by") or "deterministic (workbook addressing)",
            format_string=_fmt(r["measure"]))
        report.append(r)
    # Emit the synthesized parameter-driven date-window keep-flag measures last. Each supersedes
    # its source calc's plain stub (skipped above) and preserves the original Tableau formula.
    for fm in (flag_measures or []):
        _emitted = _gen_measure(
            fm["measure"], fm.get("tableau_formula", ""), fm["dax"],
            translated_by=fm.get("translated_by") or "deterministic (parameter-driven date window)",
            format_string=_fmt(fm["measure"]))
        fm["measure"] = _emitted
        if isinstance(fm.get("report_row"), dict):
            fm["report_row"]["measure"] = _emitted
        report.append(fm["report_row"])
    # View-only quick table calcs (running total, YTD, moving average, ...) are reproduced in the
    # REPORT layer as Power BI Visual Calculations, not model measures -- but each references a
    # concrete base measure. Synthesize that base -- ``Count <fact> = COALESCE(COUNTROWS('<fact>'),0)``
    # -- for every fact table a quick calc implicitly row-counts, unless the table already exposes a
    # whole-table count. Additive and fail-closed: ``[]`` (and byte-for-byte identical output) unless
    # the workbook actually carries such a view-only quick table calc. The appended rows flow into
    # ``_row_count_targets`` so the viz layer binds the implicit-count pill to this measure for free.
    for br in _visual_calc_base_measures(table_calc_usages, known_tables, report):
        br["measure"] = _gen_measure(
            br["measure"], br["tableau_formula"], br["dax"],
            translated_by=br.get("translated_by") or "deterministic (visual-calculation base measure)",
            format_string=_fmt(br["measure"]))
        report.append(br)
    # The same base measure, for the OTHER way a workbook implicitly row-counts: a plain "Count of
    # <Table>" pill on a shelf. That pill is a COUNT over the relation's hidden object id -- it has
    # no calculated field and no formula, so it arrives through no other channel and, before this,
    # no COUNTROWS measure was ever synthesised for it. The report's pill then had nothing to bind
    # to and dropped. Runs AFTER the loop above so a table counted both ways yields one measure.
    for br in _implicit_count_base_measures(row_count_tables, known_tables, report,
                                            relationships=relationships):
        br["measure"] = _gen_measure(
            br["measure"], br["tableau_formula"], br["dax"],
            translated_by=br.get("translated_by") or "deterministic (implicit row-count base measure)",
            format_string=_fmt(br["measure"]))
        report.append(br)
    # Row-aggregated companions for ROW-LEVEL SCALAR calcs (parameter/literal arithmetic, no column
    # reference). Tableau evaluates such a calc per row and aggregates it on the shelf, so its SUM is
    # n*k while a DAX measure returns k -- and because a Sum pill and an Avg pill over the same calc
    # both resolved to that one measure, the two shelf columns COLLAPSED into one. Emitted last so
    # the companions see the final measure names and cannot collide with one.
    _ds_by_calc = {}
    for _c in (calcs or []):
        for _k in ((_c.get("name") or "").strip().lower(),
                   (_c.get("internal_name") or "").strip().strip("[]").lower()):
            if _k:
                _ds_by_calc.setdefault(_k, _c.get("datasource"))

    def _row_scalar_table_for(row):
        if not callable(row_scalar_table):
            return row_scalar_table
        src = row.get("source") or {}
        for _k in ((row.get("measure") or "").strip().lower(),
                   str(src.get("field_caption") or "").strip().lower(),
                   str(src.get("calc_id") or "").strip().strip("[]").lower()):
            if _k in _ds_by_calc:
                return row_scalar_table({"datasource": _ds_by_calc[_k]})
        return row_scalar_table({})

    for sr in _scalar_row_aggregate_measures(report, _row_scalar_table_for):
        sr["measure"] = _gen_measure(
            sr["measure"], sr["tableau_formula"], sr["dax"],
            translated_by=sr.get("translated_by") or "deterministic (row-aggregated scalar calc)",
            format_string=_fmt(sr["measure"]))
        report.append(sr)
    # Colour twins for boolean measures -- the editable, grain-preserving way to rebuild Tableau's
    # discrete colour encoding. Emitted last so they see every final measure name and cannot collide.
    for cr in _boolean_colour_twin_measures(report):
        cr["measure"] = _gen_measure(
            cr["measure"], cr["tableau_formula"], cr["dax"],
            translated_by=cr.get("translated_by") or "deterministic (discrete colour measure)")
        report.append(cr)
    # Same idea for a STRING-valued measure, whose members Tableau paints from its categorical
    # palette. Runs after the boolean pass so both see the same final names and neither can collide.
    for cr in _categorical_colour_twin_measures(report, colour_palettes=colour_palettes,
                                                semantic_colours=semantic_colours):
        cr["measure"] = _gen_measure(
            cr["measure"], cr["tableau_formula"], cr["dax"],
            translated_by=cr.get("translated_by") or "deterministic (categorical colour measure)")
        report.append(cr)
    formats = {name.casefold(): kw["format_string"] for name, _, _, kw in _measure_specs
               if kw.get("format_string")}
    if formats:
        exprs = {name.casefold(): dax for name, _, dax, _ in _measure_specs}
        for name, _, dax, kw in _measure_specs:
            if not dax or kw.get("format_string"):
                continue
            source = forwarded_value_source(name, exprs, stop_at=formats)
            if source and (fmt := formats.get(source.casefold())):
                kw["format_string"] = fmt
    measures_tmdl = "".join(T.generate_measure_tmdl(name, formula, dax, **kw)
                            for name, formula, dax, kw in _measure_specs)
    return T.generate_measures_table_tmdl(measures_tmdl), report, suggestions


def _superseded_by_table_calc(calc, superseded):
    """True if ``calc``'s plain measure is replaced by an addressed table-calc measure.

    Matched on either the calc's lowercased name/caption or its internal ``Calculation_*`` token --
    whichever the table-calc usage recorded -- so the plain stub is skipped exactly once.
    """
    if not superseded:
        return False
    name = (calc.get("name") or "").strip().lower()
    tid = str(calc.get("internal_name") or "").strip().lower()
    return name in superseded or (bool(tid) and tid in superseded)


def _calc_bindings_index(measure_report):
    """Build the additive viz-binding index from the emitted measure rows.

    Returns ``{key -> {"model_table", "measure_name", "status"}}`` keyed by BOTH the measure's
    caption AND its internal Tableau ``Calculation_*`` token (when present), so the dashboard/report
    layer can deterministically join a worksheet field-instance / calc token to the measure that
    actually landed. The binder uses ``status`` to decide bind-now (``translated`` /
    ``assisted-approved``) vs degrade-and-warn, and joins by token first, then caption -- this is
    the cross-layer "measure manifest" the viz side consumes (mirrors how date facts flow back).

    Derived straight from ``measure_report`` so it stays in lockstep with ``_Measures`` and
    transparently grows to cover table-calc measures once they are emitted as rows with a
    ``source`` of their own. Keys are verbatim (the viz side reads them as-is).
    """
    bindings = {}
    for row in measure_report or []:
        src = row.get("source") or {}
        caption = row.get("measure")
        entry = {
            "model_table": src.get("model_table", "_Measures"),
            "measure_name": caption,
            "status": row.get("status"),
        }
        # Row-aggregated companions for a row-level scalar calc, so the viz binder can bind the
        # PILL's own derivation (a Sum pill over a scalar is n*k, not k) instead of collapsing every
        # derivation onto the one scalar measure. Absent on every ordinary calc.
        if isinstance(row.get("row_aggregates"), dict) and row["row_aggregates"]:
            entry["row_aggregates"] = dict(row["row_aggregates"])
        if row.get("lod_rollups"):
            entry["lod_rollups"] = dict(row["lod_rollups"])
        if caption:
            bindings.setdefault(caption, entry)
        token = src.get("calc_instance_token")
        if token:
            bindings[token] = entry
        # A table-calc measure also carries the BARE ``Calculation_*`` token under ``calc_id`` --
        # the key a named-calc pill joins on (its instance token is the QTC-style primary key). Index
        # it too so both join priorities resolve to this measure.
        calc_id = src.get("calc_id")
        if calc_id and calc_id != token:
            bindings.setdefault(calc_id, entry)
    return bindings


def _norm_param_keys(param):
    """Lowercased lookup keys a worksheet pill / swap formula may use for this parameter:
    its caption and its bracket-less internal name. Mirrors ``parameters._param_keys`` but kept
    local so the manifest builder does not reach into that module's private helper."""
    keys = set()
    for raw in (param.get("caption"), param.get("internal_name")):
        v = (raw or "").strip().strip("[]").strip().lower()
        if v:
            keys.add(v)
    return keys


def _classify_parameters(parameters, fp, vp):
    """Tag every Tableau parameter with the model object that consumed it (if any).

    Returns ``[{name, internal_name, kind, model_object}]`` where ``kind`` is:

    * ``"value"``  -- a scalar/what-if parameter the model turned into a disconnected what-if table
      (``model_object`` = that table); the model also owns its picker, exposed as an additive
      ``picker`` ``{table, column}`` so the viz layer slices the model's own picker column (the
      friendly Label column for an aliased list) rather than re-deriving a field slicer. It also
      carries an additive ``value`` ``{table, measure}`` naming the ``SELECTEDVALUE`` measure that
      reads the current selection -- the only form usable where a SCALAR is required (a comparison
      operand), as opposed to the picker column, which is the set of candidate rows.
    * ``"field"``  -- a dimension/measure SWAP controller the model turned into a field-parameter
      table (``model_object`` = that table); likewise model-owned, and it too exposes an additive
      ``picker`` ``{table, column}`` pointing at the field-parameter table's DISPLAY column (the
      selection column) so the viz layer slices that control the same way it slices a value picker.
    * ``"filter"`` -- a plain filter parameter the model did NOT consume (``model_object`` = None);
      the report/viz layer owns it as an ordinary slicer.

    Classification is deterministic and driven by the two emitters' own consumed-source signals
    (``vp["consumed_params"]`` and each ``fp["specs"][*]["controller"]``), never by guessing.
    """
    def _norm_key(raw):
        return (raw or "").strip().strip("[]").strip().lower()

    value_tbl_by_id = {}
    value_tbl_by_cap = {}
    vp_domains_by_table = dict(vp.get("picker_domains_by_table") or {})
    vp_domains = {}
    ambiguous_domains = set()
    for _dk, _dv in (vp.get("picker_domains") or {}).items():
        nk = _norm_key(_dk)
        if not nk:
            continue
        if nk in vp_domains and vp_domains[nk] != _dv:
            ambiguous_domains.add(nk)
        else:
            vp_domains[nk] = _dv
    for nk in ambiguous_domains:
        vp_domains.pop(nk, None)
    for cp in (vp.get("consumed_params") or []):
        cp_keys = _norm_param_keys(cp)
        pdom = cp.get("picker_domain") or vp_domains_by_table.get(cp.get("table"))
        if pdom is None:
            matched_doms = {vp_domains[ck] for ck in cp_keys if ck in vp_domains}
            if len(matched_doms) == 1:
                pdom = next(iter(matched_doms))
        val_rec = (cp.get("table"), cp.get("picker_column") or cp.get("table"),
                   cp.get("measure"), cp.get("select"), cp.get("input_style"),
                   cp.get("date_classification"), pdom)
        id_k = _norm_key(cp.get("internal_name"))
        cap_k = _norm_key(cp.get("caption"))
        if id_k:
            value_tbl_by_id[id_k] = val_rec
        if cap_k:
            value_tbl_by_cap[cap_k] = val_rec
    field_tbl = {}     # controller key -> (field-parameter table name, display column a slicer binds to)
    field_sel = {}     # controller key -> {column, value} the slicer must OPEN ON (see below)
    for spec in (fp.get("specs") or []):
        ctrl = _norm_key(spec.get("controller"))
        if ctrl:
            field_tbl.setdefault(ctrl, (spec.get("table_name"),
                                        spec.get("display_col") or spec.get("table_name")))
            # A field parameter's SELECTABLE identity is its hidden Fields (``groupByColumn``)
            # column, NOT the visible display column -- established by rendering the same slicer
            # four ways (display / group-by / composite / order): only group-by opened on the
            # authored value. The literal is the branch's own ``NAMEOF`` argument text, taken from
            # the very entry that wrote the partition row, so it is in-domain by construction.
            entries = spec.get("entries") or []
            fcol = spec.get("fields_col")
            idx = spec.get("default_index") or 0
            if fcol and 0 <= idx < len(entries):
                ref = (entries[idx] or {}).get("ref")
                if ref:
                    field_sel.setdefault(ctrl, {"column": fcol, "value": ref})

    out = []
    for p in (parameters or []):
        id_k = _norm_key(p.get("internal_name"))
        cap_k = _norm_key(p.get("caption"))
        ordered_keys = [k for k in (id_k, cap_k) if k]
        name = p.get("caption") or p.get("internal_name") or ""
        kind, model_object, picker, value, picker_domain = "filter", None, None, None, None
        vhit = (value_tbl_by_id.get(id_k) if id_k else None) or (
            value_tbl_by_id.get(cap_k) if cap_k else None) or (
            value_tbl_by_cap.get(cap_k) if cap_k else None) or (
            value_tbl_by_cap.get(id_k) if id_k else None)
        fhit = next((field_tbl[k] for k in ordered_keys if k in field_tbl), None)
        if vhit is not None:
            table, picker_col, value_measure, selection, input_style, date_cls, pdom = vhit
            kind, model_object = "value", table
            if pdom in ("raw", "display"):
                picker_domain = pdom
            # A what-if value param needs a control: expose the disconnected picker table column a
            # slicer binds to (the friendly Label column for an aliased list, else the value column).
            picker = {"table": table, "column": picker_col}
            if selection:
                picker["select"] = dict(selection)
            if input_style:
                picker["input_style"] = input_style
            if date_cls:
                picker["date_classification"] = dict(date_cls)
            # ...and, separately, the SCALAR the model created to read the current selection
            # (``SELECTEDVALUE(...)``). The picker column is a column of candidate rows, so it
            # cannot stand in a scalar comparison; only this measure can. Carried additively for
            # consumers that need to COMPARE against a parameter rather than slice on it -- e.g.
            # a conditional-colour rule lowering ``SUM([Sales]) > [Parameters].[Goal]``.
            if value_measure:
                value = {"table": table, "measure": value_measure}
        elif fhit is not None:
            table, disp = fhit
            kind, model_object, picker_domain = "field", table, "display"
            # A field-parameter (dimension/measure SWAP) controller is sliced on the field-parameter
            # table's DISPLAY column -- selecting a value there drives which field/measure every bound
            # visual shows. Expose that as the same additive ``picker`` a value param uses so the
            # report binder emits a faithful single-select slicer for the dashboard control (mirrors
            # the value-picker path; without it a field-swap control never became a slicer at all).
            picker = {"table": table, "column": disp}
            # ...but the slicer is SELECTED through the group-by column, so carry that separately.
            # ``select`` is additive and optional: a consumer that ignores it keeps today's output.
            shit = next((field_sel[k] for k in ordered_keys if k in field_sel), None)
            if shit:
                picker["select"] = dict(shit)
        rec = {"name": name, "internal_name": p.get("internal_name"),
               "kind": kind, "model_object": model_object}
        if picker:
            rec["picker"] = picker
        if picker_domain:
            rec["picker_domain"] = picker_domain
        if value:
            rec["value"] = value
        out.append(rec)
    return out


_COUNTROWS_RE = re.compile(
    r"^COUNTROWS\('([^']+)'\)$"
    r"|^COALESCE\(\s*COUNTROWS\('([^']+)'\)\s*,\s*0\s*\)$")

# A ``CALCULATE`` whose ONLY modifier is a ``CROSSFILTER`` is still *provably* a whole-table row
# count: ``CROSSFILTER`` changes filter PROPAGATION DIRECTION, it never filters rows out. Anything
# else in that argument position -- a value filter, a second modifier -- could change WHICH rows are
# counted, so it must not qualify; this admits exactly one ``CROSSFILTER`` and nothing more.
# Required because the implicit row-count measure for a DIMENSION carries that wrapper, and without
# it ``_row_count_targets`` would not recognise its own synthesised measure, leaving the pill
# unbound again with every other signal (measure present, model valid) still green.
_ROW_COUNT_CROSSFILTER_RE = re.compile(
    r"^CALCULATE\(\s*(?P<body>.+?)\s*,\s*"
    r"CROSSFILTER\(\s*'[^']+'\[[^\]]+\]\s*,\s*'[^']+'\[[^\]]+\]\s*,\s*BOTH\s*\)\s*\)$")


def _row_count_table_of(dax):
    """The table ``dax`` provably counts every row of, or ``None``.

    Accepts the bare forms and the ``CROSSFILTER``-wrapped one, and nothing else."""
    m = _COUNTROWS_RE.match(dax)
    if m:
        return m.group(1) or m.group(2)
    w = _ROW_COUNT_CROSSFILTER_RE.match(dax)
    if w:
        inner = _COUNTROWS_RE.match(w.group("body").strip())
        if inner:
            return inner.group(1) or inner.group(2)
    return None


def _row_count_targets(measure_report):
    """Map each data table to a measure whose DAX is *provably* its whole-table row count --
    bare ``COUNTROWS('T')`` or ``COALESCE(COUNTROWS('T'), 0)`` (the ZN(COUNT(<object-id>)) form).
    Returns the viz-consumer shape ``{"measures": {table: measure}, "default": {table, measure}|None}``
    so a Tableau implicit "Number of Records" pill can bind a faithful count; empty when none exists.
    Only an exact whole-table count qualifies -- a COUNT over a specific column is NOT a row count."""
    measures = {}
    for row in measure_report or []:
        if row.get("status") not in ("translated", "assisted-approved"):
            continue
        dax = " ".join((row.get("dax") or "").split())
        table = _row_count_table_of(dax)
        if table:
            measures.setdefault(table, row.get("measure"))
    default = None
    if len(measures) == 1:
        tbl, meas = next(iter(measures.items()))
        default = {"table": tbl, "measure": meas}
    return {"measures": measures, "default": default}


# Tableau's object-model row-identity internal: an aggregate over it (COUNT([__tableau_internal
# _object_id__])) is a whole-table row count, so its faithful Power BI target is COUNTROWS of that
# table (mirrors the same recognizer in the viz layer). Kept as a local literal so the model builder
# never reaches into the viz module for it.
_VC_INTERNAL_OBJECT_ID = "__tableau_internal_object_id__"
_VC_OBJECT_ID_SUFFIX_RE = re.compile(r"^(.*)_[0-9A-Fa-f]{32}$")


def _vc_base_count_table(usage, known_tables):
    """The fact table a VIEW-ONLY quick table calc implicitly row-counts, or ``None``.

    A quick table calc placed directly on a pill whose base aggregate is Tableau's object-model row
    identity -- ``COUNT([__tableau_internal_object_id__])`` -- is a whole-table row count; the
    internal's caption names the counted table (validated against ``known_tables``, else recovered
    from the ``<Table>_<32-hex>`` object-id token). Anything else (a count over a real column, a
    SUM/AVG/named-calc base) returns ``None`` -- no implicit-count base measure is synthesised for it
    here."""
    if getattr(usage, "kind", None) != "quick":
        return None
    if (getattr(usage, "derivation", "") or "").strip().lower() != "count":
        return None
    col = getattr(usage, "column", "") or ""
    if _VC_INTERNAL_OBJECT_ID not in col:
        return None
    known = {str(t) for t in (known_tables or [])}
    cap = (getattr(usage, "caption", "") or "").strip()
    if cap and cap in known:
        return cap
    tail = col.split(".")[-1].strip("[]")
    m = _VC_OBJECT_ID_SUFFIX_RE.match(tail)
    if m and m.group(1) in known:
        return m.group(1)
    return None


def _visual_calc_base_measures(table_calc_usages, known_tables, existing_report):
    """Synthesize ``Count <Table> = COALESCE(COUNTROWS('<Table>'), 0)`` base measures for the
    view-only quick-table-calc -> Power BI Visual Calculation path.

    A view-only quick table calc (running total, YTD, moving average, percent of total, ...) has NO
    measure of its own -- the addressing-bearing measure path deliberately hands it off, because a
    model measure cannot pin the across/down direction those view-layer scopes imply. It is instead
    reproduced in Power BI as a *Visual Calculation* in the REPORT layer, which must reference a
    concrete base measure. This synthesises that base for every fact table whose quick calc
    row-counts it, matching the hand-built oracle's ``COALESCE(COUNTROWS('Orders'), 0)``. The
    ``COALESCE(..., 0)`` (not ``BLANK``) is deliberate fidelity: RUNNINGSUM / PREVIOUS / window math
    over a sparse result matrix needs ``0`` so resets and windows reproduce Tableau's densified view.

    Additive + fail-closed. A table that ALREADY exposes a whole-table row-count measure (per
    ``_row_count_targets``) is skipped -- its existing count is reused -- as is a ``Count <Table>``
    name another measure already owns. Returns ``[]`` when no fact table carries such a quick calc,
    so a workbook without view-only quick table calcs is byte-for-byte unchanged.
    """
    existing_names = {(r.get("measure") or "").strip().lower() for r in (existing_report or [])}
    existing_rc = set((_row_count_targets(existing_report).get("measures") or {}).keys())
    rows, seen = [], set()
    for u in table_calc_usages or []:
        table = _vc_base_count_table(u, known_tables)
        if not table or table in seen or table in existing_rc:
            continue
        name = f"Count {table}"
        if name.strip().lower() in existing_names:
            continue
        seen.add(table)
        rows.append({
            "measure": name,
            "status": "translated",
            "reason": None,
            "dax": f"COALESCE(COUNTROWS('{table}'), 0)",
            "tableau_formula": f"COUNT([{table}])",
            "translated_by": "deterministic (visual-calculation base measure)",
            # Cross-layer source identity: the viz layer's ``row_count_binding`` (derived from the
            # ``_row_count_targets`` of this report) binds the implicit-count pill to this measure,
            # and the emitted Visual Calculation references ``[Count <Table>]`` by name.
            "source": {
                "kind": "visual_calc_base",
                "model_table": "_Measures",
                "field_caption": name,
                "fact_table": table,
                "intent": "count",
            },
        })
    return rows


def _row_count_crossfilter(table, relationships):
    """The ``CROSSFILTER`` clause that makes ``table``'s row count respect the visual's filters, or
    ``None``.

    Tableau's object model counts RELATED rows: sit on one order and "Count of People" counts the
    People rows joined to that order. Power BI propagates a relationship ONE -> MANY only -- from
    ``to_col``'s table (the dimension) to ``from_col``'s table (the fact) -- so a count of the
    DIMENSION never sees the fact's filters and returns the whole table. The formula is a faithful
    translation either way; only the propagation direction differs, and ``CROSSFILTER(..., BOTH)``
    supplies the missing direction for this measure alone.

    Applies ONLY when ``table`` is the ``to_table`` of **exactly one ACTIVE** relationship:

    * a fact (never a ``to_table``) gets nothing -- its own row count already respects the filters,
      which is why it matched Tableau before this existed;
    * zero relationships -> nothing to flip, and ``CROSSFILTER`` errors when the named columns are
      not part of a relationship. A count across no relationship cannot reproduce Tableau's
      related-row semantics under any behaviour, so the guard is right on the semantics alone;
    * more than one -> the columns could straddle two relationships, which is the other documented
      ``CROSSFILTER`` error ("the arguments belong to different relationships"), so it stays plain
      and the count remains the honest unfiltered total.

    The endpoints are read OFF the matched relationship, never assembled from table names: a
    role-playing date dimension (``Order_Date`` active, ``Ship_Date`` inactive) puts two
    relationships between the same pair of tables, and naming one relationship's column against the
    other's is an error even though the active path is unambiguous.
    """
    hits = [r for r in (relationships or [])
            if (r.get("to_table") == table
                and r.get("is_active", True)
                and r.get("from_table") and r.get("from_col") and r.get("to_col"))]
    if len(hits) != 1:
        return None
    r = hits[0]
    return (f"CROSSFILTER('{r['from_table']}'[{r['from_col']}], "
            f"'{r['to_table']}'[{r['to_col']}], BOTH)")


def _implicit_count_base_measures(row_count_tables, known_tables, existing_report,
                                  relationships=None):
    """Synthesize ``Count <Table> = COALESCE(COUNTROWS('<Table>'), 0)`` for each relation the
    WORKBOOK implicitly row-counts via an object-id COUNT pill (Tableau's "Count of <Table>").

    Sibling of :func:`_visual_calc_base_measures`, kept SEPARATE rather than merged: that one is
    driven by a view-only quick table calc and answers "what base does this Visual Calculation
    reference"; this one is driven by a plain shelf pill and answers "what measure does this column
    bind to". They emit the same DAX because both mean a whole-table row count, and running this one
    second (against the report the first has already appended to) makes a table counted BOTH ways
    resolve to one measure rather than two.

    ``row_count_tables`` is ``workbook_table_calcs.extract_implicit_count_tables``'s shape --
    ``[{"table": ..., "caption": ...}]``; a bare string is accepted too. A relation is only taken
    when it names a REAL model table (``known_tables``), preferring the caption so a Union's
    friendly name wins over its internal relation id -- an unresolvable name is dropped, never
    guessed.

    Additive + fail-closed, matching its sibling: a table that already exposes a whole-table
    row-count measure (per ``_row_count_targets``) is skipped -- its existing count is reused -- as
    is a ``Count <Table>`` name another measure already owns. Returns ``[]`` when the workbook
    carries no such pill, so every other workbook is byte-for-byte unchanged.
    """
    known = {str(t) for t in (known_tables or [])}
    existing_names = {(r.get("measure") or "").strip().lower() for r in (existing_report or [])}
    existing_rc = set((_row_count_targets(existing_report).get("measures") or {}).keys())
    rows, seen = [], set()
    for cand in row_count_tables or []:
        if not isinstance(cand, dict):
            cand = {"table": cand, "caption": None}
        table = None
        for nm in ((cand.get("caption") or "").strip(), (cand.get("table") or "").strip()):
            if nm and nm in known:
                table = nm
                break
        if not table or table in seen or table in existing_rc:
            continue
        name = f"Count {table}"
        if name.strip().lower() in existing_names:
            continue
        seen.add(table)
        xf = _row_count_crossfilter(table, relationships)
        body = f"COALESCE(COUNTROWS('{table}'), 0)"
        rows.append({
            "measure": name,
            "status": "translated",
            "reason": None,
            "dax": f"CALCULATE({body}, {xf})" if xf else body,
            "tableau_formula": f"COUNT([{table}])",
            "translated_by": "deterministic (implicit row-count base measure)",
            # Cross-layer source identity: this row flows into ``_row_count_targets``, which the
            # estate turns into the viz layer's ``row_count_binding`` -- that is what lets the
            # object-id COUNT pill bind instead of warning "needs a row-count (COUNTROWS) measure".
            "source": {
                "kind": "implicit_count_base",
                "model_table": "_Measures",
                "field_caption": name,
                "fact_table": table,
                "intent": "count",
            },
        })
    return rows


_AGG_FUNC_IN_FORMULA_RE = re.compile(
    r"\b(SUM|AVG|MIN|MAX|COUNT|COUNTD|MEDIAN|STDEV|STDEVP|VAR|VARP|ATTR|TOTAL|PERCENTILE"
    r"|WINDOW_\w+|RUNNING_\w+|INDEX|RANK\w*|FIRST|LAST|SIZE|LOOKUP|PREVIOUS_VALUE)\s*\(",
    re.IGNORECASE)
_SCALAR_PARAM_REF_RE = re.compile(r"\[Parameters?\]\.\[[^\]]*\]", re.IGNORECASE)
_ANY_FIELD_REF_RE = re.compile(r"\[[^\]]+\]")


def _is_row_level_scalar_formula(formula):
    """True for a Tableau formula that is row-level AND constant across rows.

    That means: no aggregate/table-calc function anywhere, and every bracketed reference is a
    ``[Parameters].[...]`` reference -- so the expression depends only on parameters and literals.
    Such a calc has the same value on every row, yet Tableau still aggregates it on the shelf, so
    ``SUM`` is ``n*k`` while the scalar itself is ``k``.

    A BARE literal is excluded: that is the constant-column case (:func:`_is_row_level_constant_calc`),
    which is handled more faithfully as a calculated column. A parameter-bearing scalar cannot take
    that route -- a calculated column is materialised at refresh and would freeze against the
    what-if slicer -- so it stays a measure and gets a row-aggregated companion instead.
    """
    text = (formula or "").strip()
    if not text or _AGG_FUNC_IN_FORMULA_RE.search(text):
        return False
    if _ROW_LEVEL_CONSTANT_RE.match(text):
        return False
    stripped = _SCALAR_PARAM_REF_RE.sub(" ", text)
    if "[Parameters]" in stripped or "[Parameter]" in stripped:
        return False
    if _ANY_FIELD_REF_RE.search(stripped):
        return False
    return bool(_SCALAR_PARAM_REF_RE.search(text))


_DISCRETE_COLOUR_TRUE = "#4E79A7"      # Tableau default blue   -> TRUE member
_DISCRETE_COLOUR_FALSE = "#F28E2B"     # Tableau default orange -> FALSE member
# Tableau's default categorical ramp (Tableau 10), in its own order. A discrete domain takes these
# in SORTED member order, which is how Tableau assigns them -- so the two-member case reduces to
# exactly the boolean pair above.
_CATEGORICAL_COLOUR_PALETTE = [
    "#4E79A7", "#F28E2B", "#E15759", "#76B7B2", "#59A14F",
    "#EDC948", "#B07AA1", "#FF9DA7", "#9C755F", "#BAB0AC",
]
# OPT-IN semantic colours for a POLARITY domain (see ``_semantic_polarity_palette``). Deliberately
# not the default: Tableau assigns its own categorical ramp to an unauthored domain, and that is
# what the source workbook actually renders, so inventing red/green by default would make the
# rebuild differ in hue from the thing it is reproducing.
_SEMANTIC_NEGATIVE = "#D62728"    # red   -> the "bad" pole
_SEMANTIC_POSITIVE = "#2CA02C"    # green -> the "good" pole
# Members that name a polarity. Matched whole, case-insensitively, on BOTH sides -- a domain only
# qualifies when it has exactly two members and each lands in a different pole, so an ordinary
# two-member domain ("East"/"West") can never be painted as if it meant good and bad.
_NEGATIVE_MEMBERS = frozenset({
    "negative", "loss", "losses", "bad", "below", "under", "fail", "failed", "failing",
    "down", "decline", "declining", "unfavourable", "unfavorable", "off track", "at risk",
    "no", "false", "0",
})
_POSITIVE_MEMBERS = frozenset({
    "positive", "profit", "profitable", "good", "above", "over", "pass", "passed", "passing",
    "up", "growth", "growing", "favourable", "favorable", "on track", "healthy",
    "yes", "true", "1",
})
_COLOUR_MEASURE_SUFFIX = " (colour)"
_BOOLEAN_DAX_RE = re.compile(r"\bTRUE\s*\(\s*\)|\bFALSE\s*\(\s*\)", re.IGNORECASE)


def _composite_key_columns_tmdl(specs, known_tables):
    """``{table: tmdl}`` for the scatter composite grain keys the report requested.

    A Power BI scatter takes ONE field in its Values well, while Tableau grains marks by the distinct
    COMBINATION of every Detail dimension. Microsoft's documented answer is a concatenated field that
    *"must be unique for each point you want to plot"*, so the report asks for one and this emits it.

    The concatenation is written directly rather than through the calc translator on purpose: the
    translator wraps string ``+`` in ``ISBLANK`` guards that collapse the WHOLE key to BLANK when any
    component is blank, which would merge exactly the marks the key exists to separate. Each
    component is coerced with ``FORMAT(..., "")`` so a numeric or date component concatenates without
    a type error, and the separator is a character that cannot occur in a Tableau field value.

    Fail-closed: a spec naming an unknown table, or fewer than two columns, is skipped.
    """
    by_table = {}
    for spec in specs or []:
        table, name = spec.get("table"), spec.get("name")
        cols = [c for c in (spec.get("columns") or []) if c]
        if not table or not name or len(cols) < 2 or (known_tables and table not in known_tables):
            continue
        parts = ' & " | " & '.join(
            f'FORMAT({T._dax_table_ref(table)}{T._dax_column_ref(c)}, "")' for c in cols)
        by_table.setdefault(table, "")
        by_table[table] += T.generate_calc_column_tmdl(
            name, "(scatter composite grain key: %s)" % ", ".join(cols), parts,
            tmdl_type="string", summarize="none", is_hidden=True,
            translated_by="deterministic (scatter composite grain key)")
    return by_table


def _guard_bidirectional_ambiguity(rels):
    """Demote ``cross_filter='both'`` wherever it would give Power BI two filter paths.

    Bidirectional filtering is what reproduces a Tableau physical join, but Power BI REFUSES to load
    a model containing an ambiguous path -- two routes for a filter to travel between the same pair of
    tables -- and refusing means the project does not open at all. So this runs over the FULL
    relationship set, after the generated Date dimension exists, because Date is the usual culprit.

    Direction is what makes the difference, and it is why the one-directional model loads today with
    the very same tables. A single-direction relationship propagates only ``to`` -> ``from``
    (lookup -> fact), so several facts hanging off one Date hub is unambiguous: nothing travels back
    UP into Date. Turn a fact<->fact join bidirectional and a filter can now leave Date, cross into a
    fact, and walk onwards -- and if two such walks reach the same table, the model is refused.
    Measured on a Salesforce case-management workbook: *"There are ambiguous paths between 'Contact'
    and 'Date': 'Contact'->'pmdm__ProgramEngagement__c'->'pmdm__ServiceDelivery__c'->'Date' and
    'Contact'->'caseman__CasePlan__c'->'caseman__Goal__c'->'Date'"*.

    So the graph is built with bidirectional edges UNDIRECTED (a filter may cross either way) and
    single-direction edges as themselves, and bidirectional edges are accepted greedily only while
    the undirected union stays a FOREST. Union-find, so the outcome is deterministic in input order.
    Inactive relationships are ignored entirely: they carry no filter until ``USERELATIONSHIP``
    activates them, so they cannot create a path.

    A demoted relationship is never lost -- it still filters lookup -> fact exactly as it did before
    this behaviour existed. Each demotion is returned so the fallback (wrapping the affected measure
    in ``CALCULATE(..., CROSSFILTER(..., BOTH))``) is a visible decision rather than a silent one.
    """
    parent = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra == rb:
            return False
        parent[ra] = rb
        return True

    out, warnings = [], []
    # Bidirectional candidates are offered to the forest FIRST: they carry real Tableau join
    # semantics, whereas a single-direction edge is unambiguous wherever it lands.
    for r in rels:
        if r.get("is_active") is False or r.get("cross_filter") != "both":
            continue
        a, b = str(r.get("from_table", "")).lower(), str(r.get("to_table", "")).lower()
        if not union(a, b):
            r["_demote_bidi"] = True
    for r in rels:
        if r.get("is_active") is False or r.get("cross_filter") == "both":
            continue
        a, b = str(r.get("from_table", "")).lower(), str(r.get("to_table", "")).lower()
        if a and b and not union(a, b):
            # This single edge closes a loop that a bidirectional edge already spans, so the pair is
            # reachable two ways. Single edges cannot be demoted (they are the only join there is),
            # so every bidirectional edge in that component gives way.
            for other in rels:
                if other.get("cross_filter") == "both" and find(
                        str(other.get("from_table", "")).lower()) == find(a):
                    other["_demote_bidi"] = True
    for r in rels:
        if r.pop("_demote_bidi", False):
            r = dict(r)
            r.pop("cross_filter", None)
            warnings.append(
                "physical join '%s' -> '%s' stays one-directional: making it bidirectional would "
                "create a second filter path, which Power BI rejects as ambiguous (the project would "
                "not open). A measure aggregating '%s' broken down by '%s' returns the grand total "
                "unless wrapped in CALCULATE(..., CROSSFILTER(..., BOTH))."
                % (r.get("from_table"), r.get("to_table"), r.get("to_table"), r.get("from_table")))
        out.append(r)
    return out, warnings


def _boolean_colour_twin_measures(existing_report):
    """A hex-returning colour twin for every BOOLEAN measure -> ``[report rows]``.

    Tableau's idiom for "colour these marks two ways" is a boolean calc on the Colour shelf
    (``IF SUM([Profit]) > 0 THEN TRUE ELSE FALSE END``). Power BI cannot drive a native categorical
    legend from a MEASURE -- a legend needs a grouping column, which is row-level and would change
    the mark grain -- so the idiomatic Power BI answer, and Microsoft's own documented one, is a DAX
    measure that RETURNS A COLOUR, applied through conditional formatting:

        *"You can create a DAX measure that returns color values based on your business logic."*

    Emitting the twin in the MODEL (rather than injecting raw JSON into the visual) is what makes the
    encoding discoverable and editable: it appears in the field list, its DAX is readable, and the
    visual references it as the `Field value` format style -- so a user can open Desktop's `fx`
    dialog and see exactly what drives the colour. An injected fill rule is unreachable JSON.

    Emitted for every boolean measure, not only those currently on a Colour shelf: the model layer
    cannot see the shelves, a boolean measure has no numeric use anyway, and an unreferenced twin is
    inert. Additive and fail-closed -- ``[]`` when the workbook has no boolean measure.

    A measure counts as boolean on EITHER signal, because each alone misses real cases:

    * the Tableau-declared ``datatype == "boolean"`` -- exact, and the only signal that catches the
      commonest shape, a **comparison**: ``SUM([Sales]) = WINDOW_MAX(SUM([Sales]), FIRST(), 0)``
      translates to ``SUM(...) = MAXX(WINDOW(...), ...)``, which is boolean-valued but contains no
      ``TRUE()``/``FALSE()`` literal anywhere. Measured on ``0070_new_max``: no twin was generated
      while the report emitted a Field-value reference to one, so the "highlight the bar that set a
      new max" encoding bound to a measure that did not exist;
    * a ``TRUE()``/``FALSE()`` literal in the translated DAX -- retained so a measure whose datatype
      the extractor did not supply (a bare ``.tds``, an older manifest) keeps the twin it has always
      had. Dropping it would have been a silent regression.
    """
    existing = {(r.get("measure") or "").strip().lower() for r in (existing_report or [])}
    rows = []
    for row in existing_report or []:
        if row.get("status") not in ("translated", "assisted-approved"):
            continue
        base = (row.get("measure") or "").strip()
        dax = str(row.get("dax") or "")
        declared_boolean = str(row.get("datatype") or "").strip().lower() == "boolean"
        if not base or not (declared_boolean or _BOOLEAN_DAX_RE.search(dax)):
            continue
        name = dax_safe_measure_name(base + _COLOUR_MEASURE_SUFFIX)
        if name.strip().lower() in existing:
            continue
        existing.add(name.strip().lower())
        rows.append({
            "measure": name,
            "status": "translated",
            "reason": None,
            "dax": 'IF([%s], "%s", "%s")' % (base, _DISCRETE_COLOUR_TRUE, _DISCRETE_COLOUR_FALSE),
            "tableau_formula": "(colour encoding for [%s])" % base,
            "translated_by": "deterministic (discrete colour measure)",
            "source": {"kind": "discrete_colour_twin", "model_table": "_Measures",
                       "field_caption": name, "base_measure": base},
        })
    return rows


def _dax_string_literals(dax):
    """The distinct double-quoted string literals in ``dax``, in order of first appearance.

    ``""`` inside a DAX string is an escaped quote, so a literal is read greedily across doubled
    quotes. Empty literals are dropped -- they are a blank result, not a domain member.
    """
    out, seen = [], set()
    for m in re.finditer(r'"((?:[^"]|"")*)"', dax or ""):
        lit = m.group(1).replace('""', '"')
        if lit and lit not in seen:
            seen.add(lit)
            out.append(lit)
    return out


def _authored_palette(domain, authored):
    """``{member: hex}`` from the AUTHOR's own assignment, or ``None`` when it does not cover the
    domain. Matched case-insensitively; a partial assignment is refused outright rather than mixed
    with defaults, because a half-authored palette would silently recolour the members the author
    DID choose (they would shift position in the default ramp)."""
    if not authored:
        return None
    by_member = {str(k).strip().casefold(): v for k, v in dict(authored).items() if v}
    got = {m: by_member.get(m.strip().casefold()) for m in domain}
    return got if all(got.values()) else None


def _semantic_polarity_palette(domain):
    """``{member: hex}`` red/green when ``domain`` is exactly one negative + one positive member.

    OPT-IN (see ``semantic_colours``). Requires BOTH members to be recognised and to sit in
    OPPOSITE poles, so a domain the lexicon does not understand -- or a two-member domain that
    simply is not a polarity -- falls through to Tableau's own assignment untouched.
    """
    if len(domain) != 2:
        return None
    lowered = [m.strip().casefold() for m in domain]
    neg = [m for m, low in zip(domain, lowered) if low in _NEGATIVE_MEMBERS]
    pos = [m for m, low in zip(domain, lowered) if low in _POSITIVE_MEMBERS]
    if len(neg) != 1 or len(pos) != 1:
        return None
    return {neg[0]: _SEMANTIC_NEGATIVE, pos[0]: _SEMANTIC_POSITIVE}


def _categorical_colour_twin_measures(existing_report, colour_palettes=None,
                                      semantic_colours=False):
    """A hex-returning colour twin for every STRING-valued measure -> ``[report rows]``.

    The categorical sibling of :func:`_boolean_colour_twin_measures`, and the same Power BI answer
    for the same Tableau idiom. Where a boolean calc splits marks two ways, a string calc
    (``IF SUM([Profit]) < 0 THEN "negative" ELSE "positive" END``) names its members -- and Tableau
    puts it on Colour to paint by those names. Power BI still cannot drive a native categorical
    legend from a MEASURE (a legend needs a grouping column, which is row-level and would change the
    aggregate grain), so the faithful rebuild is again a DAX measure that RETURNS A COLOUR, applied
    as the ``Field value`` format style. It is a DISCRETE encoding throughout: one solid colour per
    member, never a ramp. A two-member string domain has no ordering to interpolate, and a gradient
    over it is not merely wrong but fatal -- Power BI evaluates MIN/MAX over the fill input to find
    the ramp's endpoints and the visual dies at query time (measured in 2.127.0).

    The palette is resolved in three tiers, and which one fired is recorded on the row's ``source``
    so a reader is never shown a default dressed up as the author's choice:

    1. ``authored``        -- the colours the author assigned in the workbook (supplied by the
       report layer via ``colour_palettes``: ``{measure caption: [(member, hex), ...]}``). Always
       wins; only a palette covering EVERY member is taken.
    2. ``semantic``        -- OPT-IN via ``semantic_colours``: red/green for a recognised polarity
       domain (negative/positive, loss/profit, ...). Off by default, because an unauthored domain
       is not colourless -- Tableau paints it from its own ramp, and that is what the source
       renders.
    3. ``tableau_default`` -- Tableau's default categorical ramp in SORTED member order, which is
       how Tableau itself assigns it, so an unauthored domain reproduces the source's own hues.

    Gated on the Tableau-declared ``datatype == "string"`` (exact) rather than on the shape of the
    translated DAX, so a numeric measure that merely mentions a string (a ``FORMAT`` pattern, a
    ``SWITCH`` default label) can never acquire a bogus colour twin. Additive and fail-closed: an
    empty list unless the workbook really carries a string measure with an enumerable domain, and a
    domain larger than the palette, or with only one member, is declined.
    """
    palettes = {str(k).strip().casefold(): v for k, v in (colour_palettes or {}).items()}
    existing = {(r.get("measure") or "").strip().lower() for r in (existing_report or [])}
    rows = []
    for row in existing_report or []:
        if row.get("status") not in ("translated", "assisted-approved"):
            continue
        if str(row.get("datatype") or "").strip().lower() != "string":
            continue
        base = (row.get("measure") or "").strip()
        dax = str(row.get("dax") or "")
        if not base or not dax:
            continue
        domain = _dax_string_literals(dax)
        if len(domain) < 2 or len(domain) > len(_CATEGORICAL_COLOUR_PALETTE):
            continue
        name = dax_safe_measure_name(base + _COLOUR_MEASURE_SUFFIX)
        if name.strip().lower() in existing:
            continue
        existing.add(name.strip().lower())
        authored = palettes.get(base.casefold())
        if authored is None:
            _caption = str((row.get("source") or {}).get("field_caption") or "").strip()
            authored = palettes.get(_caption.casefold()) if _caption else None
        palette = _authored_palette(domain, authored)
        origin = "authored"
        if palette is None and semantic_colours:
            palette = _semantic_polarity_palette(domain)
            origin = "semantic"
        if palette is None:
            palette = {m: _CATEGORICAL_COLOUR_PALETTE[i]
                       for i, m in enumerate(sorted(domain, key=lambda s: (s.casefold(), s)))}
            origin = "tableau_default"
        # SWITCH over the base measure -- one branch per member, in the measure's OWN literal order
        # so the DAX reads alongside the source formula. The last member doubles as the default so
        # the twin never returns BLANK (a BLANK colour paints the theme default, silently losing the
        # encoding on any row the domain scan did not anticipate).
        branches = ", ".join('"%s", "%s"' % (_dax_str(m), palette[m]) for m in domain[:-1])
        default = palette[domain[-1]]
        rows.append({
            "measure": name,
            "status": "translated",
            "reason": None,
            "dax": 'SWITCH([%s], %s, "%s")' % (base, branches, default),
            "tableau_formula": "(colour encoding for [%s])" % base,
            "translated_by": "deterministic (categorical colour measure, %s palette)" % origin,
            "source": {"kind": "categorical_colour_twin", "model_table": "_Measures",
                       "field_caption": name, "base_measure": base,
                       "domain": list(domain), "colors": [palette[m] for m in domain],
                       "palette_origin": origin},
        })
    return rows


def _dax_str(text):
    """Escape a Python string for embedding in a double-quoted DAX literal."""
    return str(text).replace('"', '""')


def _scalar_row_aggregate_measures(existing_report, table_for):
    """Synthesize row-aggregated companions for calcs that are ROW-LEVEL SCALARS.

    A Tableau calc built purely from parameters and literals -- e.g.
    ``[Parameters].[Base Salary] + ([Parameters].[Commission Rate]*[Parameters].[New Quota])/100`` --
    references no column, so its value is the same on every row. Tableau still evaluates it PER ROW
    and applies the shelf aggregation, so ``SUM`` over n rows is ``n*k`` while ``AVG``/``MIN``/``MAX``
    are ``k``. A DAX measure evaluates ONCE and returns ``k``, so the ``SUM`` pill silently reported
    the per-row value: measured on Superstore (issue #103) the ``OTE`` table showed $142K against
    Tableau's $5.82M -- and because both pills resolved to that one identical measure, the two
    columns collapsed into one, so the second was not merely wrong but missing.

    Only ``Sum`` and ``Count`` differ from the scalar itself, so only those get a companion
    (``SUMX``/``COUNTX`` over the row set); ``Avg``/``Min``/``Max`` keep binding the base measure,
    which is already exactly right. The companion is context-aware by construction: inside a visual
    grouped by a dimension, ``SUMX`` iterates only that group's rows, reproducing Tableau's
    per-partition aggregation rather than a global constant.

    ``table_for`` maps a report row to the table its Tableau aggregation iterates -- the calc's own
    DATASOURCE island, since a global anchor is the wrong table in a consolidated model. It returns
    ``None`` when the island does not name exactly one table; no companion is emitted then and the
    pill keeps binding the base measure, because guessing which table Tableau iterated would produce
    a number that renders perfectly and is wrong.

    Additive + fail-closed: returns ``[]`` when there is no row-level scalar calc, so an unaffected
    workbook is byte-for-byte unchanged. The base row is annotated with ``row_aggregates`` so the viz
    binder can pick the companion for the pill's own derivation.
    """
    existing_names = {(r.get("measure") or "").strip().lower() for r in (existing_report or [])}
    rows = []
    for row in existing_report or []:
        if row.get("status") not in ("translated", "assisted-approved"):
            continue
        base = (row.get("measure") or "").strip()
        if not base or not _is_row_level_scalar_formula(row.get("tableau_formula")):
            continue
        table = table_for(row) if callable(table_for) else table_for
        if not table:
            continue
        companions = {}
        for deriv, fn in (("Sum", "SUMX"), ("Count", "COUNTX")):
            name = f"{base} (row {deriv.lower()})"
            if name.strip().lower() in existing_names:
                continue
            existing_names.add(name.strip().lower())
            companions[deriv] = name
            rows.append({
                "measure": name,
                "status": "translated",
                "reason": None,
                "dax": f"{fn}('{table}', [{base}])",
                "tableau_formula": f"{deriv.upper()}([{base}])",
                "translated_by": "deterministic (row-aggregated scalar calc)",
                "source": {
                    "kind": "scalar_row_aggregate",
                    "model_table": "_Measures",
                    "field_caption": name,
                    "base_measure": base,
                    "fact_table": table,
                    "intent": deriv.lower(),
                },
            })
        if companions:
            # Read by ``_calc_bindings_index`` -> ``measure_binding`` -> the viz binder, which swaps
            # in the companion when the PILL's own derivation is one of these.
            row["row_aggregates"] = companions
    return rows


def _row_scalar_table_resolver(relations, table_names):
    """Build ``calc -> row table`` for the row-aggregated scalar companion, fail-closed.

    A row-level scalar's Tableau aggregation iterates the rows of the calc's OWN datasource, so in a
    consolidated multi-datasource model a global anchor is simply the wrong table (measured on
    Superstore: the ``Sales Commission`` calc would have iterated ``Orders``). Relations carry
    ``source_datasource``, so the calc's island names its tables directly.

    Returns a callable yielding the island's table when that island contributes EXACTLY ONE table,
    else the single data table when the whole model has only one, else ``None`` -- in which case no
    companion is emitted and the pill keeps binding the base measure exactly as before. Guessing
    which of several tables Tableau iterated would produce a number that renders perfectly and is
    wrong, which is the failure mode this whole change exists to remove.
    """
    by_ds = {}
    data_tables = [t for t in (table_names or []) if t != "_Measures"]
    landed = set(data_tables)
    for rel in relations or []:
        ds = (rel.get("source_datasource") or "").strip()
        disp = _table_display(rel)
        # Only tables that actually LANDED count. An extracted datasource carries two relations for
        # one logical table -- the live one and the ``Extract`` materialisation -- and just one of
        # them becomes a model table; counting both would read as ambiguous and suppress the
        # companion on exactly the single-table islands it is meant for.
        if ds and disp and disp in landed:
            by_ds.setdefault(ds, set()).add(disp)
    only_table = data_tables[0] if len(data_tables) == 1 else None

    def resolve(calc):
        tables = by_ds.get(((calc or {}).get("datasource") or "").strip())
        if tables and len(tables) == 1:
            return next(iter(tables))
        return only_table
    return resolve


def _orphan_table_report(table_names, relationships, relations, date_table=None,
                         ignored_tables=None):
    """Tables that landed with NO relationship to anything -> ``[{table, ...}]``.

    A dimension that lands unrelated to its fact does not error. It returns that table's GRAND TOTAL
    identically on every row of a breakdown, and every structural gate passes:
    ``relationship_columns_exist`` is satisfied by whatever relationships DO exist, the TMDL
    deserialises, the model opens and refreshes. Reported on a Snowflake datasource where
    ``DIM_CUSTOMER`` and ``DIM_DATE`` both landed orphaned while the fact related only to the
    synthetic ``Date`` table (issue #107) -- so the two workbooks binding it, a *revenue by region*
    and a *customer segment breakdown*, would both have shown one repeated number.

    Where the source declares a join we already recover it, so an orphan here means the source
    declared none (common for a warehouse datasource whose joins live in the warehouse). That cannot
    be invented -- a guessed relationship returns a different wrong number rather than the right one
    -- so each orphan is reported with the columns it SHARES with the fact table, which are the
    candidate keys an operator would use. ``shared_with_fact`` is evidence for a human, never an
    automatic join.

    ``duplicate_date_dimension`` flags the sharper signal: a source-provided date dimension landed
    orphaned while a synthetic ``Date`` table was also generated and took the fact's relationship, so
    the model carries two date tables and the real one is unusable.

    ``ignored_tables`` excludes intentionally disconnected scaffolding tables (what-if value
    parameters and field parameters) that must NEVER be related to data tables.
    """
    ignored = set(ignored_tables or ())
    data_tables = [t for t in (table_names or []) if t != "_Measures" and t not in ignored]
    if len(data_tables) < 2:
        return []
    related = set()
    for rel in relationships or []:
        for key in ("from_table", "to_table"):
            val = rel.get(key) if isinstance(rel, dict) else None
            if val:
                related.add(val)
    cols_by_table = {}
    for rel in relations or []:
        disp = _table_display(rel)
        if disp:
            cols_by_table.setdefault(disp, set()).update(
                (c.get("model_name") or c.get("remote_name") or "")
                for c in (rel.get("columns") or []))
    out = []
    for table in data_tables:
        if table in related or table == date_table:
            continue
        # The fact for THIS orphan is the largest OTHER table -- comparing a table to itself would
        # report its own columns as candidate join keys, which reads as nonsense.
        others = {t: c for t, c in cols_by_table.items() if t != table and t != date_table}
        fact = max(others, key=lambda t: len(others[t]), default=None)
        shared = sorted(c for c in (cols_by_table.get(table) or set())
                        if c and fact and c in (others.get(fact) or set()))
        looks_like_date = any(
            (c.get("tmdl_type") or "").lower() in ("datetime", "date")
            for rel in (relations or []) if _table_display(rel) == table
            for c in (rel.get("columns") or []))
        out.append({
            "table": table,
            "shared_with_fact": shared,
            "fact_table": fact,
            "duplicate_date_dimension": bool(date_table and looks_like_date),
        })
    return out


def build_model_manifest(*, table_names, relations, measure_report, calc_column_report,
                         dim_calcs, date_report, parameters, fp, vp):
    """Assemble the additive ``report["model_manifest"]`` -- one cohesive, deterministic view of
    every emitted model object the report/viz layer binds against. Seven sections:

    1. ``tables``      -- emitted data + Date table names (``_Measures`` excluded).
    2. ``columns``     -- every base + calculated column ``{model_table, model_name, tableau_field,
       source_column?, type?, calculated}``.
    3. ``measures``    -- every measure ``{model_table, model_name, status, source}`` (the viz layer
       reads this section / ``calc_bindings`` for measure joins).
    4. ``date``        -- compact date-dimension fact ``{generated, table?}``.
    5. ``row_count``   -- faithful whole-table COUNTROWS targets for implicit "Number of Records".
    6. ``parameters``  -- every Tableau parameter tagged ``{name, internal_name, kind, model_object}``
       (``kind`` in value/field/filter) so the viz layer slices only the plain FILTER params.
    7. ``naming``      -- the authoritative ``{source_ref -> {model_table, model_name, kind}}`` join
       map. ``source_ref`` is VERBATIM (same convention as ``calc_bindings``): a column's Tableau
       field caption (and its physical/remote name), a calc's bare ``Calculation_*`` token AND its
       caption (and full instance token for a table calc), a parameter's caption/internal name. The
       viz layer binds columns/measures/param-tables ONLY through this map -- it never reconstructs a
       model name -- so a renamed/de-duplicated object can never dangle.

    Pure: reads only already-computed build outputs. Additive -- existing report keys are untouched.
    """
    data_tables = [t for t in table_names if t != "_Measures"]
    naming = {}

    def _name(ref, model_table, model_name, kind):
        if ref and model_name:
            naming.setdefault(ref, {"model_table": model_table,
                                    "model_name": model_name, "kind": kind})

    columns = []
    for rel in relations or []:
        disp = _table_display(rel)
        for c in rel.get("columns") or []:
            model_name = c.get("model_name") or c.get("remote_name")
            caption = c.get("local_name") or c.get("remote_name")
            remote = c.get("remote_name")
            col_entry = {"model_table": disp, "model_name": model_name,
                         "tableau_field": caption, "source_column": remote,
                         "type": c.get("tmdl_type"), "calculated": False}
            if c.get("source_relation"):
                col_entry["source_relation"] = c["source_relation"]
            if c.get("source_remote_name"):
                col_entry["source_remote_name"] = c["source_remote_name"]
            columns.append(col_entry)
            _name(caption, disp, model_name, "column")
            if remote and remote != caption:
                _name(remote, disp, model_name, "column")

    # Row-level dimension calcs land as calculated columns; key them by caption AND bare token.
    token_by_calc = {}
    for dc in (dim_calcs or []):
        nm = (dc.get("name") or "").strip()
        if nm:
            token_by_calc[nm.lower()] = dc.get("internal_name")
    for row in calc_column_report or []:
        nm, tbl = row.get("column"), row.get("table")
        columns.append({"model_table": tbl, "model_name": nm, "tableau_field": nm,
                        "source_column": None, "type": None, "calculated": True,
                        "status": row.get("status")})
        _name(nm, tbl, nm, "column")
        tok = token_by_calc.get((nm or "").strip().lower())
        if tok:
            _name(str(tok), tbl, nm, "column")

    measures = []
    for row in measure_report or []:
        src = row.get("source") or {}
        nm = row.get("measure")
        mtbl = src.get("model_table", "_Measures")
        measures.append({"model_table": mtbl, "model_name": nm,
                         "status": row.get("status"), "source": src})
        _name(nm, mtbl, nm, "measure")
        # A measure whose name had to be made DAX-safe (Tableau names an unnamed calc after its own
        # formula, and ``[``/``]`` delimit an identifier in DAX) is emitted under a DIFFERENT name
        # than the workbook's caption. The viz layer joins on the CAPTION, so key that too or every
        # reference to a renamed measure dangles.
        _name(src.get("field_caption"), mtbl, nm, "measure")
        for tok in (src.get("calc_instance_token"), src.get("calc_id")):
            if tok:
                _name(str(tok), mtbl, nm, "measure")

    # Parameter tables (value/field) are bound by parameter caption/internal name.
    param_rows = _classify_parameters(parameters, fp, vp)
    for pr in param_rows:
        if pr["kind"] in ("value", "field") and pr.get("model_object"):
            for ref in (pr.get("name"), pr.get("internal_name")):
                if ref:
                    _name(str(ref).strip().strip("[]").strip(),
                          pr["model_object"], pr["model_object"], "parameter")
    # A field-parameter table is also reachable by the swap calc's own name / table name (a pill may
    # carry either the controlling parameter OR the swap field), so key those too.
    for spec in (fp.get("specs") or []):
        tbl = spec.get("table_name")
        if tbl:
            _name(tbl, tbl, tbl, "parameter")
            _name(spec.get("calc_name"), tbl, tbl, "parameter")

    date_section = {"generated": bool(date_report.get("generated")),
                    "table": date_report.get("table")}

    return {
        "tables": data_tables,
        "columns": columns,
        "measures": measures,
        "date": date_section,
        "row_count": _row_count_targets(measure_report),
        "row_count_columns": _row_count_column_targets(calc_column_report),
        "parameters": param_rows,
        "naming": naming,
    }


def resolve_consolidated_column(report, datasource, caption):
    """Resolve a Tableau field caption within a specific embedded ``datasource`` to the fully
    qualified ``'<consolidated table>'[<column>]`` reference the consolidated model emitted (Spec 6).

    Complements ``report["calc_bindings"]`` (calc -> measure) by covering base-table fields, using
    the two surfaces the consolidation already emits: ``report["model_manifest"]["columns"]`` (every
    field's ``tableau_field`` -> ``model_table``/``model_name``) and ``report["table_map"]`` (the
    ``"<datasource>||<base>" -> <consolidated table>`` map) to disambiguate a caption that collides
    across datasources. Returns the quoted reference string, or ``None`` when it can't be resolved
    unambiguously (fail-closed -- an authoring pass should treat ``None`` as "author it explicitly").
    """
    if not isinstance(report, dict):
        return None
    cap = str(caption or "").strip().strip("[]").strip()
    if not cap:
        return None
    cap_l = cap.lower()
    columns = ((report.get("model_manifest") or {}).get("columns")) or []
    matches = [c for c in columns
               if str(c.get("tableau_field") or "").strip().lower() == cap_l
               and c.get("model_table") and c.get("model_name")]
    if not matches:
        return None
    if len(matches) > 1:
        # Colliding caption across datasources: keep only columns whose consolidated table
        # belongs to the requested datasource, per table_map.
        tmap = report.get("table_map") or {}
        ds = str(datasource or "").strip()
        prefix = f"{ds}||"
        ds_tables = {v for k, v in tmap.items() if str(k).startswith(prefix)}
        if ds_tables:
            narrowed = [c for c in matches if c.get("model_table") in ds_tables]
            if narrowed:
                matches = narrowed
        if len(matches) > 1 and len({(c["model_table"], c["model_name"]) for c in matches}) > 1:
            return None  # still ambiguous -> fail closed
    c = matches[0]
    return f"'{c['model_table']}'[{c['model_name']}]"


def _safe_role_filename(name, used):
    """A filesystem-safe, de-duplicated file base for a role's ``roles/<name>.tmdl`` part."""
    base = re.sub(r'[\\/:*?"<>|]+', "_", name).strip() or "Role"
    final, i = base, 2
    while final.lower() in used:
        final, i = f"{base}_{i}", i + 1
    used.add(final.lower())
    return final


def _apply_enrichment(parts, *, hierarchies=None, display_folders=None, rls_roles=None):
    """Apply resolved model objects to an assembled ``parts`` dict; return role names.

    Display folders and hierarchies are injected into the relevant table parts (matched by
    display name); each RLS role is written to ``definition/roles/<name>.tmdl``. With no
    model objects supplied nothing is touched, so un-enriched assembly is unchanged.
    """
    folders = display_folders or {}
    hiers = hierarchies or {}
    for disp in set(folders) | set(hiers):
        path = f"definition/tables/{disp}.tmdl"
        if path in parts:
            parts[path] = T.enrich_table_tmdl(
                parts[path], display_folders=folders.get(disp), hierarchies=hiers.get(disp))

    role_names = []
    if rls_roles:
        used = set()
        for role in rls_roles:
            fname = _safe_role_filename(role["name"], used)
            parts[f"definition/roles/{fname}.tmdl"] = T.generate_role_tmdl(role)
            role_names.append(role["name"])
    return role_names


def _inject_field_param_tables(parts, table_names, fp_parts, fp_names):
    """Write field-parameter table parts and register their names just BEFORE ``_Measures``.

    Field-parameter tables are additive, disconnected scaffolding (a slicer-driven selector);
    like the Date table and ``_Measures`` they go in ``model.tmdl``'s table list but are NEVER
    wired into ``relationships.tmdl``.
    """
    for filename, tmdl in fp_parts:
        parts[f"definition/tables/{filename}"] = tmdl
    if not fp_names:
        return
    if "_Measures" in table_names:
        idx = table_names.index("_Measures")
        for offset, nm in enumerate(fp_names):
            table_names.insert(idx + offset, nm)
    else:
        table_names.extend(fp_names)


def _select_primary_date(date_cols, usage=None):
    """Pick the primary (active-relationship) date column, or None when it's ambiguous.

    A single date column is always primary. With several, the workbook's OWN USAGE decides first:
    ``usage`` maps a date column name to the number of shelves the author placed it on (see
    ``twb_to_pbir.date_field_usage``). The column the workbook actually charts IS its business date,
    which is the fact a naming convention was only ever approximating.

    Falls back to the naming conventions when usage cannot decide -- literally ``Date``, an
    ORDER_DATE-like name, or a record-CREATION date (``CreatedDate`` / ``Created Date`` /
    ``Date Created``, the canonical event date in essentially every CRM / case / ticketing schema).
    If exactly one convention matches it is primary; otherwise the choice is ambiguous and we return
    None so EVERY date relationship is emitted inactive -- never silently picking the wrong business
    date (e.g. defaulting the calendar to Ship Date over Order Date).

    Leaving them ALL inactive is not a neutral outcome: the calendar then cannot filter that fact at
    all, so every date-axis visual over it returns the grand total in every bucket and renders as a
    flat line / solid block. Recognising the creation-date convention fixed one shape of that; usage
    fixes the rest. Measured on Salesforce NPSP, whose schema matches NO convention
    (``pmdm__StartDate__c``, ``SystemModstamp``, ``caseman__AssessmentCompletedDate__c``): of the 10
    facts the calendar relates, 5 already had an active date and usage resolves the other **5**, each
    with exactly one of its date columns used anywhere. ``pmdm__EndDate__c`` is used on no shelf and
    correctly stays the inactive role-playing secondary.
    """
    if len(date_cols) == 1:
        return date_cols[0]

    # 1. The workbook's own usage. A single clear winner is the author's business date; a TIE is a
    #    genuine ambiguity and falls through rather than being broken arbitrarily.
    if usage:
        scored = [(c, usage.get((c or "").strip().lower(), 0)) for c in date_cols]
        best = max((n for _c, n in scored), default=0)
        if best > 0:
            winners = [c for c, n in scored if n == best]
            if len(winners) == 1:
                return winners[0]

    def _norm(s):
        return (s or "").strip().lower().replace("_", " ").replace("-", " ")

    def _is_primary_name(c):
        n = _norm(c)
        if n == "date":
            return True
        if "date" not in n:
            return False
        return "order" in n or "created" in n

    hints = [c for c in date_cols if _is_primary_name(c)]
    return hints[0] if len(hints) == 1 else None


# Per-island Date dimensions: OFF. The code below is kept in full because the bug it fixes is real --
# a single shared calendar wired to facts in every datasource lets a date slicer filter islands
# Tableau keeps apart -- but it is switched off because it cost more than it bought.
#
# MEASURED: splitting the calendar four ways cost THREE calculations on the workbook it was built
# for. Salesforce NPSP went 118/157 -> 115/157, with `Count of Waitlisted Engagements`, the same
# `... in Date Range`, and `Sort by Intake` newly refused on "must reference exactly one table".
# Calc coverage is the headline number of a migration; a silent date-slicer bleed is narrower than
# three dead measures, so the trade is not worth taking until the resolution issue is fixed.
#
# DEAD END ALREADY RULED OUT (do not re-run it): the obvious theory was that the shared calendar
# BRIDGED the islands in the relationship graph, letting cross-island calcs resolve through it. That
# was tested by excluding the generated Date relationships from calc path-finding while leaving them
# in the emitted model -- coverage stayed at 115, so that is NOT the mechanism. The remaining suspect
# is field-resolution tie-breaking: with four calendars reserved instead of one, `Record ID` resolves
# to NO table while `pmdm__Stage__c` binds to the Intake island's copy of ProgramEngagement, and a
# calc spanning two tables is refused. The proper fix is ISLAND-SCOPED FIELD RESOLUTION -- a calc
# binds within its own datasource no matter how many calendars exist -- which keeps both wins.
PER_ISLAND_DATE_ENABLED = True


# The placeholder partition an untranslatable connector emits: ``#table(type table [], {})``. This
# is the SAME literal ``openability_gate._STUB_PARTITION_RE`` matches, deliberately duplicated
# rather than imported because the two modules already import each other and a third edge would
# close the cycle. ``test_stub_marker_definition_matches_openability_gate`` pins them together so
# they cannot drift -- which is the whole failure this constant exists to end (#137).
_STUB_PARTITION_RE = re.compile(r"#table\s*\(\s*type\s+table\s*\[\s*\]\s*,\s*\{\s*\}\s*\)")


def emitted_partition_is_stub(tmdl_text):
    """True when an emitted table's TMDL carries the scaffold partition rather than a real query.

    Keyed on the EMITTED ARTIFACT, which is what makes it honest. The tempting signal --
    ``m_partition_review_reason()`` returning a reason -- is strictly broader than "this is a
    stub": a surviving Tableau parameter in Custom SQL is a needs-review reason on a partition
    that still emits a real ``Odbc.Query`` / ``Value.NativeQuery`` and DOES carry rows. Treating
    those as stubs would drop a populated fact table out of the calendar span and silently narrow
    the model's date range (#137).
    """
    return bool(_STUB_PARTITION_RE.search(tmdl_text or ""))


def _stub_backed_tables(tables):
    """Display names of tables whose partition is a placeholder, not a real query (#134).

    A connector with no translation emits ``#table(type table [], {})`` plus a ``TODO`` -- an honest
    placeholder that lets the rest of the model build. The hazard is that an EAGERLY-evaluated
    calculated table (the generated Date calendar, a Date Parameter) may reference a column in one,
    and eager evaluation happens at model LOAD: before refresh, before credentials. A reference that
    does not resolve there does not degrade the table, it stops Power BI Desktop opening the file.

    Two signals, both required for correctness:

    * ``stub_partition`` -- stamped by ``assemble_import_model``'s emit loop from the EMITTED TMDL
      (see :func:`emitted_partition_is_stub`). This is the branch that catches a stub which
      DECLARES a schema, i.e. the shape #134 was filed about: Tableau's ``<metadata-record>``
      supplies typed columns even when the query cannot be translated. Before #137 nothing
      assigned this key, so the predicate silently collapsed to the zero-column branch below and
      the fabricated calendar was still emitted for the very shape it was meant to exclude.
    * ``not columns`` -- the rarer zero-column stub, which has always worked.

    Fail-safe: anything unrecognisable is simply not reported as a stub, which keeps today's
    behaviour.
    """
    stubs = set()
    for rel in tables or ():
        if not isinstance(rel, dict):
            continue
        if rel.get("kind") not in ("table", "custom_sql"):
            continue
        name = rel.get("name") or rel.get("item")
        if not name:
            continue
        # No resolvable columns, or an explicitly-flagged placeholder, means the emitted partition
        # is the ``#table(type table [], {})`` stub rather than a real upstream query.
        if rel.get("stub_partition") or rel.get("placeholder") or not rel.get("columns"):
            stubs.add(name)
    return stubs


# -- choropleth region-name normalisation --------------------------------------------------------
#
# An azureMap choropleth shades through a data-bound ``referenceLayer`` whose boundary file is joined
# on its feature ``name`` property, and that property carries the FULL region name ("Colorado"). A
# source whose geo column holds two-letter POSTAL CODES ("CO") therefore matches nothing -- and
# because the emitted layer sets ``unmappedObjectVisibility: false`` so unmatched shapes are hidden,
# "nothing matched" renders as a COMPLETELY BLANK MAP rather than an unshaded one.
#
# Measured on Salesforce NPSP: ``MailingState`` holds AL/AK/AZ/... and 0 of the boundary file's 52
# features matched, on two dashboards. Confirmed at the RENDER rather than argued -- patching a copy
# to make unmapped shapes visible drew the polygons, unshaded, which proves the file loads and the
# JOIN is what fails.
#
# The engine's own note stated the premise that fails (``twb_to_pbir._azure_map_state_grain``): the
# boundary "feature ``name`` property is the full state name, WHICH IS WHAT TABLEAU'S STATE CAPTIONS
# CARRY" -- true of the workbook it was built against, false for any source that stores codes.
#
# Keyed to match that boundary file EXACTLY -- 52 features: 50 states + District of Columbia +
# Puerto Rico -- verified by fetching it rather than assumed. The file is
# ``twb_to_pbir._AZURE_MAP_US_STATES_GEOJSON``, and this mapping is COUPLED TO IT: the join is on
# that file's feature ``name`` property, so re-pointing the URL at a boundary asset keyed on
# anything else (ISO codes, FIPS ids, a different name vintage) silently un-matches every value
# again. The pair is pinned by ``test_choropleth_region_names``.
#
# WHY THIS IS NON-REGRESSIVE RATHER THAN USUALLY-RIGHT: an unrecognised value cannot invent a
# match, only preserve the old behaviour. A full-name source passes through untouched (0 of the
# 52 names is mutated), an unknown value like 'Ontario' or '' is returned as-is, and no region
# name is two characters, so a code key can never shadow a name. The corpus exercises both
# paths on every build -- Superstore stores FULL NAMES, Salesforce stores CODES.
_US_REGION_NAME_BY_CODE = {
    "AL": "Alabama",
    "AK": "Alaska",
    "AZ": "Arizona",
    "AR": "Arkansas",
    "CA": "California",
    "CO": "Colorado",
    "CT": "Connecticut",
    "DE": "Delaware",
    "DC": "District of Columbia",
    "FL": "Florida",
    "GA": "Georgia",
    "HI": "Hawaii",
    "ID": "Idaho",
    "IL": "Illinois",
    "IN": "Indiana",
    "IA": "Iowa",
    "KS": "Kansas",
    "KY": "Kentucky",
    "LA": "Louisiana",
    "ME": "Maine",
    "MD": "Maryland",
    "MA": "Massachusetts",
    "MI": "Michigan",
    "MN": "Minnesota",
    "MS": "Mississippi",
    "MO": "Missouri",
    "MT": "Montana",
    "NE": "Nebraska",
    "NV": "Nevada",
    "NH": "New Hampshire",
    "NJ": "New Jersey",
    "NM": "New Mexico",
    "NY": "New York",
    "NC": "North Carolina",
    "ND": "North Dakota",
    "OH": "Ohio",
    "OK": "Oklahoma",
    "OR": "Oregon",
    "PA": "Pennsylvania",
    "PR": "Puerto Rico",
    "RI": "Rhode Island",
    "SC": "South Carolina",
    "SD": "South Dakota",
    "TN": "Tennessee",
    "TX": "Texas",
    "UT": "Utah",
    "VT": "Vermont",
    "VA": "Virginia",
    "WA": "Washington",
    "WV": "West Virginia",
    "WI": "Wisconsin",
    "WY": "Wyoming",
}

# Suffix for the normalising companion column. The REPORT layer binds a state-grain choropleth to it,
# but only after reading it back from the SHIPPED TMDL (see ``migrate_estate._region_binding_from_model``),
# so a report can never reference a column a build did not write.
REGION_COLUMN_SUFFIX = " (Region)"


def region_companion_name(column_name):
    """The normalising companion column's name for ``column_name``."""
    return "%s%s" % ((column_name or "").strip(), REGION_COLUMN_SUFFIX)


def _region_name_dax(table_display, source_col):
    """``SWITCH`` mapping a two-letter region code to the boundary file's full name.

    The fall-through returns the ORIGINAL value, so a source that already stores full names passes
    through unchanged. That is what makes the column safe to emit without reading the data -- which
    the engine cannot do at build time anyway: it can only ever rewrite a value that IS a recognised
    two-letter code, and no US region name is two characters, so a key can never collide with a name.
    """
    ref = "%s[%s]" % (T._dax_table_ref(table_display), source_col)
    pairs = ",\n        ".join('"%s", "%s"' % (code, _US_REGION_NAME_BY_CODE[code])
                               for code in sorted(_US_REGION_NAME_BY_CODE))
    return "SWITCH(\n        UPPER(TRIM(%s)),\n        %s,\n        %s\n    )" % (ref, pairs, ref)


def region_name_columns(tables):
    """``({table_display: rendered TMDL}, {(table_display, column): companion_name})``.

    One normalising companion column per column the descriptor tagged
    ``dataCategory: StateOrProvince`` -- the tag the model already derives from Tableau's geo
    ``semantic-role``, so the population is the model's own and needs no new cross-layer channel to
    DECIDE (only to report what it wrote).

    Additive and fail-closed: a descriptor with no state-grain geo column yields ``({}, {})`` and
    every table part is byte-for-byte unchanged. A table that already owns the companion NAME is
    skipped rather than duplicated -- a TMDL table declaring one column twice will not open.
    """
    blocks, mapping = {}, {}
    for rel in (tables or []):
        disp = _table_display(rel)
        if not disp:
            continue
        cols = rel.get("columns") or []
        owned = {(c.get("model_name") or "").casefold() for c in cols}
        for col in cols:
            if (col.get("data_category") or "") != "StateOrProvince":
                continue
            src = col.get("model_name")
            if not src:
                continue
            name = region_companion_name(src)
            if name.casefold() in owned:
                continue
            blocks.setdefault(disp, []).append(T.generate_calc_column_tmdl(
                name,
                "<region-name normalisation for %s>" % src,
                dax=_region_name_dax(disp, src),
                tmdl_type="string",
                translated_by="deterministic (choropleth region-name normalisation)"))
            mapping[(disp, src)] = name
    return {k: "\n".join(v) for k, v in blocks.items()}, mapping


MONTH_TRUNC_COLUMN_SUFFIX = " (Month)"


def month_trunc_companion_name(column_name):
    """The month-start companion column name for an inactive/role-playing date column."""
    return "%s%s" % ((column_name or "").strip(), MONTH_TRUNC_COLUMN_SUFFIX)


def month_trunc_columns(tables, month_trunc_specs, active_date_cols=None, ambiguous_date_cols=None,
                        calc_col_refs=None):
    """``({table_display: rendered TMDL}, {(table_display, column): companion_name})``.

    Materializes a first-of-month ``DATE(YEAR(...), MONTH(...), 1)`` companion column (formatted
    ``mmm yyyy``) for each physical OR calculated ``dateTime`` column used with Tableau's
    ``Month-Trunc`` (``tmn:``) or discrete ``(Year, Month)`` derivation when that column is NOT
    already unambiguously bound to the island's active ``Date`` dimension. Without this column,
    inactive/role-playing AND cross-table-ambiguous monthly charts fall back to the raw daily
    column and render daily hairlines instead of monthly bars/sparklines.

    Additive and fail-closed: empty specs -> ``({}, {})``, unambiguous active date columns are
    skipped, and an existing same-named column is never duplicated.
    """
    if not (tables and month_trunc_specs):
        return {}, {}
    active = {(str(t).casefold(), str(c).casefold()) for t, c in (active_date_cols or ())}
    ambig = set()
    for item in (ambiguous_date_cols or ()):
        if isinstance(item, tuple) and len(item) == 2:
            ambig.add((str(item[0] or "").casefold(), str(item[1]).casefold()))
        elif isinstance(item, str) and item:
            ambig.add(("", item.casefold()))
    calc_dates_by_table = {}
    for _ck, _cv in (calc_col_refs or {}).items():
        if (isinstance(_cv, tuple) and len(_cv) == 3
                and _cv[0] != _INLINE_REF_SENTINEL and _cv[2] == "dateTime"):
            _ct, _cc, _ = _cv
            calc_dates_by_table.setdefault(_ct, {}).setdefault(_cc, set()).update(
                {_cc.casefold(), str(_ck).casefold()}
            )
    blocks, mapping = {}, {}
    seen = set()
    for spec in month_trunc_specs:
        if not isinstance(spec, dict):
            continue
        ent = (spec.get("entity") or spec.get("table") or "").strip()
        prop = (spec.get("property") or spec.get("column") or "").strip()
        cap_spec = (spec.get("caption") or "").strip()
        ds = (spec.get("datasource") or "").strip()
        if not (prop or cap_spec):
            continue
        spec_keys = {k.casefold() for k in (prop, cap_spec) if k}
        for rel in tables:
            disp = _table_display(rel)
            if not disp:
                continue
            src_ds = (rel.get("source_datasource") or "").strip()
            item = (rel.get("item") or "").strip()
            if ent:
                ent_cf = ent.casefold()
                src_rels_cf = {str(c.get("source_relation") or "").strip().casefold()
                               for c in (rel.get("columns") or ()) if c.get("source_relation")}
                table_match = (
                    disp.casefold() == ent_cf
                    or (ds and disp.casefold() == f"{ent} ({ds})".casefold())
                    or (item.casefold() == ent_cf and (not ds or not src_ds or src_ds.casefold() == ds.casefold()))
                    or (ent_cf in src_rels_cf and (not ds or not src_ds or src_ds.casefold() == ds.casefold()))
                )
                if not table_match and disp not in calc_dates_by_table:
                    continue
            elif ds and src_ds and src_ds.casefold() != ds.casefold():
                continue
            cols = rel.get("columns") or []
            owned = {(c.get("model_name") or "").casefold() for c in cols}
            owned |= {cn.casefold() for cn in calc_dates_by_table.get(disp, ())}
            candidates = []
            for col in cols:
                if (col.get("tmdl_type") or "") != "dateTime":
                    continue
                mname = (col.get("model_name") or "").strip()
                sname = (col.get("source_column") or "").strip()
                srem = (col.get("source_remote_name") or "").strip()
                srel = (col.get("source_relation") or "").strip()
                cap = (col.get("caption") or col.get("local_name") or "").strip()
                # On a materialized physical-join table, when the spec named a specific source
                # relation (e.g. Case vs caseman__Intake__c), only match columns from that relation.
                if ent and srel and srel.casefold() != ent.casefold() and disp.casefold() != ent.casefold():
                    continue
                if spec_keys & {k.casefold() for k in (mname, sname, srem, cap) if k}:
                    candidates.append(mname)
            for cname_calc, ckeys in calc_dates_by_table.get(disp, {}).items():
                if spec_keys & ckeys:
                    candidates.append(cname_calc)
            for mname in candidates:
                if not mname:
                    continue
                is_active = (disp.casefold(), mname.casefold()) in active
                is_ambig = (
                    (src_ds.casefold(), mname.casefold()) in ambig
                    or ("", mname.casefold()) in ambig
                )
                if is_active and not is_ambig:
                    continue
                key = (disp.casefold(), mname.casefold())
                if key in seen:
                    continue
                cname = month_trunc_companion_name(mname)
                if cname.casefold() in owned:
                    continue
                seen.add(key)
                tref = T._dax_table_ref(disp)
                col_ref = "%s[%s]" % (tref, mname.replace("]", "]]"))
                dax = "IF(ISBLANK(%s), BLANK(), DATE(YEAR(%s), MONTH(%s), 1))" % (
                    col_ref, col_ref, col_ref)
                blocks.setdefault(disp, []).append(T.generate_calc_column_tmdl(
                    cname,
                    "DATETRUNC('month', [%s])" % mname,
                    dax=dax,
                    tmdl_type="dateTime",
                    format_string="mmm yyyy",
                    translated_by="deterministic (month-trunc date grain)"))
                mapping[(disp, mname)] = cname
    return {k: "\n".join(v) for k, v in blocks.items()}, mapping


def date_key_column_name(col_name, existing_names=()):
    """Deterministic, collision-free name for a hidden midnight-truncated Date join key column."""
    taken = {str(n).casefold() for n in (existing_names or ()) if n}
    base = f"{col_name} (Date Key)"
    if base.casefold() not in taken:
        return base
    n = 2
    while f"{col_name} (Date Key {n})".casefold() in taken:
        n += 1
    return f"{col_name} (Date Key {n})"


def date_key_columns(tables, date_rels, date_report=None, *, mode="import"):
    """Emit hidden midnight-truncated date join key columns for Import ``datetime`` fact dates.

    Tableau's ``<local-type>datetime</local-type>`` columns (e.g. Salesforce ``Case[CreatedDate]``
    with values like ``2020-12-05 01:52:36``) map to TMDL ``dateTime``, the same type as
    ``Date[Date]`` (midnight ``00:00:00``). Because ``datePartOnly`` relationships involving a
    calculated ``Date`` table are silently dropped by Power BI Desktop on open, a direct exact
    join on a timestamp column sends every non-midnight row into ``Date[Year] = BLANK``.

    On **Import** models, this adds a hidden midnight-truncated calculated column
    (``IF(ISBLANK(c), BLANK(), DATE(YEAR(c), MONTH(c), DAY(c)))``) on the fact table and re-points
    the ``Date`` relationship's ``from_col`` to it while keeping the visible ``dateTime`` column
    intact with full ``HH:MM:SS`` precision (preserving Tableau timestamp formulas and live
    ``fabric-tableau-gateway`` precision). Pure ``<local-type>date</local-type>`` columns are
    untouched, and **DirectQuery** models skip calculated join keys (per Microsoft Learn guidance;
    they keep the explicit ``CAST(... AS DATE)`` warning emitted by ``_build_date_dimension``).

    Mutates matching entries in ``date_rels`` (stamping ``source_date_col`` + updating ``from_col``)
    and ``date_report`` (adding additive ``join_column`` + ``truncated_date_keys``). Returns
    ``{table_display_name: tmdl_block}`` ready for ``T.enrich_table_tmdl``.
    """
    if (mode or "").lower() == "directquery" or not date_rels:
        return {}
    # Index physical columns per displayed table so we know which date columns carry time-of-day
    # (Tableau ``<local-type>datetime</local-type>``) and which names are already occupied.
    has_time_by_table = {}
    owned_by_table = {}
    for rel in tables or []:
        disp = _table_display(rel)
        if not disp:
            continue
        owned = owned_by_table.setdefault(disp, set())
        ht = has_time_by_table.setdefault(disp, set())
        for c in rel.get("columns") or []:
            mn = (c.get("model_name") or "").strip()
            if not mn:
                continue
            owned.add(mn.casefold())
            if c.get("tmdl_type") == "dateTime" and c.get("has_time"):
                ht.add(mn.casefold())

    blocks = {}
    created = {}   # (disp, col_name) -> key_name
    truncated = []
    for rel in date_rels:
        disp = rel.get("from_table")
        col_name = rel.get("from_col")
        if not disp or not col_name:
            continue
        if col_name.casefold() not in has_time_by_table.get(disp, ()):
            continue
        pair = (disp, col_name)
        key_name = created.get(pair)
        if key_name is None:
            owned = owned_by_table.setdefault(disp, set())
            key_name = date_key_column_name(col_name, owned)
            owned.add(key_name.casefold())
            created[pair] = key_name
            tref = T._dax_table_ref(disp)
            col_ref = "%s[%s]" % (tref, col_name.replace("]", "]]"))
            dax = "IF(ISBLANK(%s), BLANK(), DATE(YEAR(%s), MONTH(%s), DAY(%s)))" % (
                col_ref, col_ref, col_ref, col_ref)
            blocks.setdefault(disp, []).append(T.generate_calc_column_tmdl(
                key_name,
                "DATETRUNC('day', [%s])" % col_name,
                dax=dax,
                tmdl_type="dateTime",
                is_hidden=True,
                format_string="Short Date",
                translated_by="deterministic (date-key truncation)"))
            truncated.append({"table": disp, "column": col_name, "join_column": key_name})
        rel["source_date_col"] = col_name
        rel["from_col"] = key_name

    if truncated and isinstance(date_report, dict):
        # Record additive join_column onto date_report relationship entries while keeping ``column``
        # as the logical fact date column so downstream date-axis rebinding stays intact.
        sections = date_report.get("islands") if date_report.get("per_island") else [date_report]
        for sec in sections or ():
            if not isinstance(sec, dict):
                continue
            for r in sec.get("relationships") or ():
                kn = created.get((r.get("table"), r.get("column")))
                if kn:
                    r["join_column"] = kn
        date_report["truncated_date_keys"] = truncated

    return {k: "\n".join(v) for k, v in blocks.items()}


def _physical_join_fanout_report(descriptor):
    """Build an additive UAT disclosure when Tableau defined physical SQL join tree(s).

    When local extract/CSV data allowed materialising the physical join tree directly, reports
    ``materialized: True`` alongside the exact row counts so UAT reviewers know Tableau's physical
    join grain is preserved faithfully. Otherwise (live / un-materialised star-schema rebuild),
    surfaces the star-schema fanout UAT notice. Returns ``None`` when no physical joins exist.
    """
    pjs = (descriptor or {}).get("physical_joins") or []
    if not pjs:
        return None
    total_joins = sum(int(p.get("join_count") or 0) for p in pjs)
    all_tables = sorted({t for p in pjs for t in (p.get("tables") or []) if t})
    mat_joins = list((descriptor or {}).get("materialized_physical_joins") or [])
    mat_by_ds = {(m.get("datasource") or "").lower(): m for m in mat_joins}
    all_mat = bool(mat_joins) and all((p.get("datasource") or "").lower() in mat_by_ds for p in pjs)
    note = (
        "Tableau physical join tree(s) were materialized as joined Import table(s) using exact "
        "SQL join semantics (LEFT/INNER/RIGHT/FULL OUTER), preserving Tableau's exact row grain, "
        "join multiplicity, and SUM/AVG/COUNTD calculation parity."
        if all_mat else
        "Tableau defined this datasource with physical join tree(s) rather than logical "
        "Relationships. Power BI rebuilds each table at its native grain in a star schema, "
        "eliminating row-duplication (fanout) across 1:many sibling tables: bare SUM/AVG "
        "measures may report lower, un-duplicated totals than Tableau while COUNTD measures "
        "match identically. Confirm expected totals against the raw fact tables during UAT."
    )
    out = {
        "detected": True,
        "join_count": total_joins,
        "tables": all_tables,
        "by_datasource": [
            {
                "datasource": p.get("datasource") or "",
                "join_count": int(p.get("join_count") or 0),
                "join_types": list(p.get("join_types") or ["join"]),
                "tables": list(p.get("tables") or []),
                **({"materialized_table": mat_by_ds[(p.get("datasource") or "").lower()]["table"],
                    "joined_rows": mat_by_ds[(p.get("datasource") or "").lower()]["joined_rows"]}
                   if (p.get("datasource") or "").lower() in mat_by_ds else {}),
            }
            for p in pjs
        ],
        "note": note,
    }
    if mat_joins:
        out["materialized"] = all_mat
        out["materialized_joins"] = mat_joins
    return out


def _build_date_dimensions(tables, emitted_names, relationships, *, mark_as_date=True,
                           mode="import", date_range=None, date_usage=None,
                           date_usage_by_island=None):
    """One Date dimension PER DATASOURCE ISLAND -> ``([(name, part)], rels, report)``.

    A workbook with several datasources keeps them as ISLANDS: Tableau never lets one datasource's
    filters reach another's marks. A single shared calendar related to facts in every island breaks
    that in the quietest possible way -- a date slicer silently filters all four dashboards' visuals
    at once -- and it is also the usual cause of the ambiguous-path refusal that stops the whole
    project opening, because one hub touching every island manufactures second routes between tables
    that are otherwise a clean star.

    It is redundant besides. Tableau's own mechanism for a filter that spans datasources is a
    PARAMETER, not a shared dimension -- parameters are global and belong to no datasource -- and
    that already translates: a date-window parameter lands as a disconnected what-if table whose
    ``[Start Date Value]`` / ``[End Date Value]`` measures are read by each island's own row-filter
    flag measure. So the cross-island date filter keeps working with no relationship at all, which is
    exactly how the source behaved.

    Islands come from each relation's ``source_datasource`` tag (stamped by ``combine_descriptors``).
    A descriptor with fewer than two distinct tags -- every single-datasource workbook, and the whole
    existing corpus -- takes the original single-calendar path with the original ``"Date"`` name, so
    its output is byte-identical.
    """
    islands = []
    for rel in tables or []:
        ds = (rel.get("source_datasource") or "").strip()
        if ds and ds not in islands:
            islands.append(ds)
    if not PER_ISLAND_DATE_ENABLED or len(islands) < 2:
        name, part, rels, report = _build_date_dimension(
            tables, emitted_names, relationships, mark_as_date=mark_as_date, mode=mode,
            date_range=date_range, date_usage=date_usage)
        return ([(name, part)] if part is not None else []), rels, report

    built, all_rels, reports = [], [], []
    taken = list(emitted_names)
    for ds in islands:
        own = [r for r in tables if (r.get("source_datasource") or "").strip() == ds]
        if not own:
            continue
        # THIS ISLAND'S OWN shelf evidence. A workbook-wide count ranks candidate TABLES
        # against each other using uses that may all belong to a different island -- see
        # ``twb_to_pbir.date_field_usage_by_island``. Falls back to the global map when the
        # island has no date usage of its own, which is the previous behaviour.
        own_usage = (date_usage_by_island or {}).get((ds or "").strip().lower()) or date_usage
        name, part, rels, report = _build_date_dimension(
            own, taken, relationships, mark_as_date=mark_as_date,
            name_pref="Date (%s)" % ds, mode=mode, date_range=date_range,
            date_usage=own_usage)
        if part is None:
            continue
        built.append((name, part))
        taken.append(name)
        all_rels.extend(rels)
        # ``island`` is the datasource CAPTION, which is also what a resolved report field carries as
        # its own ``datasource``. That pairing is what lets the report binder send each date pill to
        # ITS island's calendar. Deliberately NOT keyed on relation names: the same relation
        # (``pmdm__ProgramEngagement__c``) exists in all four Salesforce islands, so a relation-name
        # key is ambiguous and resolving it "first wins" bound an Intake pill to the Service Delivery
        # calendar -- a cross-island rebind with no active join, i.e. the flat series this split
        # exists to prevent.
        reports.append(dict(report, island=ds))
    return built, all_rels, {"generated": bool(built), "per_island": True,
                             "tables": [n for n, _ in built], "islands": reports}


def _filter_reach(adjacency, start):
    """Every table a filter placed on ``start`` can reach, following ``adjacency``."""
    seen, stack = set(), [start]
    while stack:
        node = stack.pop()
        for nxt in adjacency.get(node, ()):  # noqa: SIM118 - dict.get on a defaultdict-free map
            if nxt not in seen:
                seen.add(nxt)
                stack.append(nxt)
    return seen


def _activate_without_ambiguity(candidates, relationships, date_name, usage=None):
    """Which tables may keep an ACTIVE calendar relationship -> ``{display_name, ...}``.

    POWER BI REFUSES TO OPEN A PROJECT THAT HAS TWO ACTIVE FILTER PATHS BETWEEN ANY TWO TABLES.
    Not "renders oddly" -- the whole ``.pbip`` fails to load with *"There are ambiguous paths between
    'X' and 'Y'"*, which also takes the model beside it out of reach. Giving every fact its own
    active date edge is therefore not safe on its own: two facts joined to EACH OTHER and both joined
    to the SAME calendar form a diamond, and the second path appears without either edge looking
    wrong in isolation.

    Measured on Salesforce NPSP: ``Date (Service Delivery)`` reached ``pmdm__ServiceDelivery__c``
    both directly and through ``pmdm__ProgramEngagement__c``, and Desktop refused the project. Four
    such pairs existed in one model. The per-island calendar split already removes the CROSS-island
    form of this (one hub touching every island manufactures routes between otherwise clean stars);
    this closes the WITHIN-island form, which the split cannot.

    Greedy and order-deterministic: candidates are considered in a stable order and one is activated
    only when doing so introduces no second path. Because an edge is added only when its whole
    downstream set is currently unreachable from the calendar, the active graph stays a forest by
    construction -- there is no second pass and no possibility of ending ambiguous.

    Filter direction matters and inverting it inverts the answer. A relationship runs
    ``from`` (MANY) -> ``to`` (ONE), while a filter propagates ONE -> MANY, i.e. ``to`` -> ``from``.
    Modelling this undirected reports ambiguity everywhere a date table touches two facts, which is
    the normal, legal star shape.
    """
    adjacency = {}
    for rel in (relationships or []):
        if rel.get("is_active") is False:
            continue
        src, dst = rel.get("to_table"), rel.get("from_table")
        if not src or not dst:
            continue
        adjacency.setdefault(src, set()).add(dst)
        if rel.get("cross_filter") == "both":
            adjacency.setdefault(dst, set()).add(src)

    # Stable order: a table whose primary date the workbook actually CHARTS wins the direct edge,
    # then alphabetical so the outcome never depends on dict iteration order.
    #
    # The usage term was documented here and NOT IMPLEMENTED -- the key was the display name
    # alone, so the winner was decided by the first letter of a table name. Measured on
    # Salesforce NPSP: ``caseman__Goal__c`` took the active edge to ``Date (Service Delivery)``
    # over ``pmdm__ServiceDelivery__c`` purely because 'c' sorts before 'p', leaving the
    # workbook's MOST-charted date (``pmdm__DeliveryDate__c``, on 5 shelves against
    # ``CreatedDate``'s 4) inactive. A date pill can only rebind to the calendar when it is the
    # ACTIVE business date, so every Month axis over Delivery Date degraded to the fact's raw
    # date column -- and a previous-year/current-year pair then plots at DIFFERENT x positions
    # (PY on 2019 dates, CY on 2020) instead of sharing twelve months, which silently defeats
    # the overlapping-bar rebuild those sheets are built on.
    #
    # ``usage`` is the same map ``_select_primary_date`` already consults (date column name ->
    # how many shelves the author placed it on), so this reuses the workbook's own evidence
    # rather than introducing a second notion of "important". Ties keep the alphabetical
    # tiebreak, so the outcome stays deterministic.
    _usage = usage or {}
    ordered = sorted(
        (c for c in candidates if c[2] is not None),
        key=lambda c: (-_usage.get((c[2] or "").strip().lower(), 0), c[0]))

    activated = set()
    for disp, _cols, _primary in ordered:
        reachable_now = _filter_reach(adjacency, date_name)
        if disp in reachable_now:
            continue  # a second path -- leave this one inactive
        downstream = _filter_reach(adjacency, disp) | {disp}
        if downstream & reachable_now:
            continue  # activating would create a second path to something further down
        adjacency.setdefault(date_name, set()).add(disp)
        activated.add(disp)
    return activated


def _build_date_dimension(tables, emitted_names, relationships, *, mark_as_date=True,
                          name_pref="Date", mode="import", date_range=None, date_usage=None):
    """Detect fact date columns and build a shared Date dimension + its relationships.

    Returns ``(date_table_name|None, date_table_tmdl|None, date_relationships, report)``. Only
    fact-like tables contribute date columns: a table that is purely the ``one`` side of an
    existing join (a dimension) is skipped so the calendar relates to the star's fact(s) and
    doesn't introduce ambiguous snowflake paths. For each eligible table the primary date column
    gets an ACTIVE relationship and any others are inactive (role-playing, via USERELATIONSHIP).

    Every date relationship is a plain exact ``dateTime``-to-``dateTime`` join with NO
    ``joinOnDateBehavior``. The generated Date table is a CALCULATED table (CALENDARAUTO/CALENDAR),
    and Power BI Desktop silently DROPS a ``datePartOnly`` relationship that involves a calculated
    table when the ``.pbip`` is opened -- the relationship disappears and any time series collapses to
    a single aggregated value (the "flat line"). Because both endpoints are ``dateTime`` an exact join
    is valid, and a source DATE (stored at midnight) matches the midnight calendar key exactly. On a
    **DirectQuery** (``mode == 'DirectQuery'``) model ``datePartOnly`` is independently ILLEGAL --
    Power BI rejects a DirectQuery table in a datePartOnly (datetime-to-date) relationship ("...must
    have its query mode set to Import") -- and a report warning flags the exact-join caveat there.

    The calendar source also differs by mode: Import uses ``CALENDARAUTO()`` (the model holds the
    data, so its date-column scan works at refresh); DirectQuery uses a self-contained fixed-range
    ``CALENDAR(DATE(start,1,1), DATE(end,12,31))`` (``date_range`` or ``_DEFAULT_DQ_DATE_RANGE``)
    because a CALENDARAUTO calculated table would have to query the source to find its span and
    fails to process without it.
    """
    is_directquery = (mode or "").lower() == "directquery"
    emitted = {n.lower() for n in emitted_names}
    to_tables = {(r.get("to_table") or "").lower() for r in relationships}
    from_tables = {(r.get("from_table") or "").lower() for r in relationships}
    pure_dims = {t for t in to_tables if t and t not in from_tables}

    by_table = []  # (display_name, [date col model_name, ...]) for eligible tables, in order
    # Date columns on tables the calendar deliberately SKIPS (a pure dimension, or a table that never
    # landed). They get no relationship, so nothing can propagate a calendar filter to them -- and the
    # report binder identifies a date pill by COLUMN NAME alone, so a skipped table whose date column
    # shares a name with some other table's ACTIVE date is rebound onto the calendar anyway and every
    # bucket returns the grand total (a flat line / solid block, confidently wrong and unwarned).
    # Reported so ``migrate_estate._date_binding_from_model`` can contest those names. Measured on
    # Salesforce NPSP: ``caseman__Intake__c`` is only ever the ``one`` side of ``Case ->
    # caseman__Intake__c.Id``, so it is a pure dim with no calendar join, yet it carries
    # ``CreatedDate`` -- which IS active on Case / caseman__Goal__c / ProgramEngagement (Intake) --
    # and its Month axis rebound to ``Date[Month Start]`` and flattened.
    unrelated = []
    for rel in tables:
        disp = _table_display(rel)
        date_cols = [c["model_name"] for c in (rel.get("columns") or [])
                     if c.get("tmdl_type") == "dateTime"]
        if not date_cols:
            continue
        if not disp or disp.lower() not in emitted or disp.lower() in pure_dims:
            unrelated.extend({"table": disp or "", "column": c} for c in date_cols)
            continue
        by_table.append((disp, date_cols))

    if not by_table:
        return None, None, [], {"generated": False, "reason": "no fact date columns"}

    reserved = set(emitted) | {"_measures"}
    date_name = next((c for c in (name_pref, f"{name_pref} Dimension", "Calendar", "Calendar Date")
                      if c.lower() not in reserved), None)
    if date_name is None:
        i = 2
        while f"{name_pref} {i}".lower() in reserved:
            i += 1
        date_name = f"{name_pref} {i}"

    rels, warnings, details = [], [], []
    # Which fact keeps its DIRECT calendar edge is decided by an ambiguity-avoiding pass below, not
    # by iteration order, so the candidate primaries are collected first.
    candidates = []
    for disp, date_cols in by_table:
        primary = _select_primary_date(date_cols, usage=date_usage)
        if primary is None:
            warnings.append(
                f"table '{disp}' has multiple date columns with no clearly primary one "
                f"({', '.join(date_cols)}); all emitted inactive -- set the active date via "
                f"USERELATIONSHIP or a model edit.")
        candidates.append((disp, date_cols, primary))

    activated = _activate_without_ambiguity(candidates, relationships, date_name,
                                            usage=date_usage)
    for disp, date_cols, primary in candidates:
        if primary is not None and disp not in activated:
            warnings.append(
                f"table '{disp}' date column '{primary}' is emitted INACTIVE: activating it would "
                f"give '{date_name}' two filter paths to '{disp}' (the second runs through another "
                f"fact already joined to this calendar), and Power BI REFUSES TO OPEN a project with "
                f"an ambiguous path. '{disp}' is still date-filtered through that other fact; use "
                f"USERELATIONSHIP to aggregate on its own date.")
    for disp, date_cols, primary in candidates:
        for col in date_cols:
            active = (col == primary and disp in activated)
            rel = {
                "from_table": disp, "from_col": col,
                "to_table": date_name, "to_col": "Date",
                "is_active": active,
            }
            # No joinOnDateBehavior -- every date relationship is a plain exact dateTime join. The
            # generated Date table is a CALCULATED table (CALENDARAUTO/CALENDAR), and Power BI Desktop
            # silently DROPS a datePartOnly relationship that involves a calculated table on .pbip open
            # (the relationship vanishes and the time series flattens). Both endpoints are dateTime so
            # an exact join is valid; a source DATE at midnight matches the midnight calendar key
            # exactly. (datePartOnly is independently illegal on a DirectQuery table.)
            rels.append(rel)
            details.append({"table": disp, "column": col, "active": active})

    if is_directquery and rels:
        warnings.append(
            "DirectQuery model: date relationships use an exact dateTime join (datePartOnly is not "
            "permitted on a DirectQuery table). Source DATE columns match the calendar exactly; a "
            "true timestamp column with a time-of-day component may under-match -- normalize it to a "
            "date at the source (e.g. CAST(... AS DATE)) if exact date-part matching is required.")

    # CALENDARAUTO() derives its span by scanning the model's date columns. In a DirectQuery model
    # those columns live in the source, so the calculated Date table cannot process without querying
    # it (and fails outright before any credential is bound) -- the user's "the date table isn't
    # working". Emit a SELF-CONTAINED fixed-range CALENDAR() instead so the Date table always
    # processes. Import models keep CALENDARAUTO() (their data is in the model, so the scan works).
    if is_directquery:
        start, end = date_range or _DEFAULT_DQ_DATE_RANGE
        source_expr = f"CALENDAR(DATE({start}, 1, 1), DATE({end}, 12, 31))"
        warnings.append(
            f"DirectQuery model: Date table uses a fixed-range CALENDAR(DATE({start},1,1), "
            f"DATE({end},12,31)) instead of CALENDARAUTO() -- a CALENDARAUTO calculated table would "
            f"have to query the DirectQuery source to discover the date span and fails to process "
            f"without it. Pass date_range=(start_year, end_year) (e.g. from the datasource profile's "
            f"date MIN/MAX) to fit the calendar to your data.")
    else:
        # CALENDARAUTO() derives its span by scanning EVERY dateTime column in the model, so ONE
        # unrelated column -- a contact birthdate, a date-of-birth, an archival timestamp -- drags the
        # calendar back decades and buries the business range under tens of thousands of empty rows.
        # Every date axis bound to the calendar then renders its real data as an unreadable sliver at
        # one edge (measured: a Salesforce case model whose contacts carry birthdates produced a
        # calendar starting in 1941 for data that begins in 2017). Span only the fact date columns the
        # calendar actually RELATES to -- the same reasoning ``parameters.date_picker_domain`` already
        # applies to a date picker -- rounded OUT to whole years so the table still satisfies
        # Mark-as-Date's contiguous full-year requirement. DAX MIN/MAX ignore blanks, so a fact with
        # no rows simply does not contribute a bound. Falls back to CALENDARAUTO() when the calendar
        # relates to nothing (unreachable here, but never emit an empty CALENDAR).
        # A STUB-backed column contributes nothing and can cost the whole file. When a connector has
        # no translation the relation emits a placeholder partition -- ``#table(type table [], {})``
        # -- and the Date table is a CALCULATED table, so Power BI evaluates it EAGERLY at model
        # LOAD. A literal ``'Stub'[When]`` reference in the calendar therefore resolves (or fails)
        # before any refresh and before any credential: reported in #134 as
        # "Column 'X' in table 'Y' cannot be found or may not be used in this expression" on OPEN,
        # observed on 11 of ~44 field models.
        #
        # Excluding them is right even where the reference happens to resolve, which is the case the
        # reporter measured locally (their stubs declared columns, so 48 eager references bound
        # cleanly and nothing failed). A stub holds no rows, so its MIN/MAX is BLANK and it can never
        # contribute a bound -- it is pure exposure with no benefit. Dropping it narrows the span,
        # and if that empties the span the existing CALENDARAUTO fallback takes over.
        _stub = _stub_backed_tables(tables)
        span = [(r["from_table"], r["from_col"]) for r in rels
                if r.get("from_table") not in _stub]
        if span:
            def _fold(fn, terms):
                expr = terms[0]
                for t in terms[1:]:
                    expr = f"{fn}({expr}, {t})"
                return expr

            def _ref(t, c):
                return "'" + str(t).replace("'", "''") + "'[" + str(c) + "]"

            lo = _fold("MIN", [f"MIN({_ref(t, c)})" for t, c in span])
            hi = _fold("MAX", [f"MAX({_ref(t, c)})" for t, c in span])
            # A SENTINEL date column must not set the bounds. A small lookup whose date column is a
            # placeholder -- every row the same 1/1/02 or 1900-01-01, a very common Excel/CSV idiom --
            # is still a related fact date column, so it dragged the calendar back two decades:
            # measured on a Superstore rebuild, a 41-row commission lookup with ONE distinct date
            # stretched Date to 2002-01-01..2027-12-31 (~9,496 rows) for data that spans 2021-2024.
            # Nothing is numerically wrong; every Year/Quarter slicer just shows ~21 empty years,
            # which is the first thing a reviewer points at (issue #102, part 2).
            #
            # The test is structural, not a guess about which dates "look like" sentinels: a column
            # whose MIN equals its MAX has ONE distinct value and therefore carries no range
            # information, so it cannot bound anything. Such columns drop out of the bounds; if that
            # leaves nothing (every column degenerate) COALESCE falls back to the unguarded fold, so
            # the calendar is never empty.
            #
            # Only applied with 2+ contributing columns: a lone column is the only bound there is, so
            # excluding it would be meaningless -- and skipping the guard keeps single-fact models
            # byte-for-byte unchanged.
            if len(span) > 1:
                def _guarded(agg, t, c):
                    ref = _ref(t, c)
                    return f"IF(MIN({ref}) <> MAX({ref}), {agg}({ref}))"

                lo_terms = ", ".join(_guarded("MIN", t, c) for t, c in span)
                hi_terms = ", ".join(_guarded("MAX", t, c) for t, c in span)
                lo = f"COALESCE(MINX({{{lo_terms}}}, [Value]), {lo})"
                hi = f"COALESCE(MAXX({{{hi_terms}}}, [Value]), {hi})"
            source_expr = (f"CALENDAR(DATE(YEAR({lo}), 1, 1), "
                           f"DATE(YEAR({hi}), 12, 31))")
        else:
            source_expr = "CALENDARAUTO()"
    part = T.generate_date_table_tmdl(date_name, mark_as_date=mark_as_date, source_expr=source_expr)
    report = {"generated": True, "table": date_name, "mark_as_date": mark_as_date,
              "relationships": details, "warnings": warnings}
    if unrelated:
        # Additive: present only when a skipped table actually carries a date column, so every
        # model without one keeps its report byte-for-byte.
        report["unrelated_date_columns"] = unrelated
    return date_name, part, rels, report


# A single-column equality whose join key reads as an identifier (by name) is the strongest kind
# of relationship; a coarse non-ID key (a string/boolean dimension) gets flagged for many-to-many
# risk. Token form catches `Order_Key` / `Cust_ID`; the suffix form catches `CustomerID` /
# `OrderKey`. Original heuristic -- no third-party source.
_ID_KEY_RE = re.compile(
    r"(?i)(?:^|[\s_])(?:id|key|code|guid|uuid|pk|fk|sk)(?:$|[\s_])|(?:id|key|code)$")

_CONFIDENCE_RANK = {"low": 0, "medium": 1, "high": 2}


def _looks_like_id_key(col_name):
    """True when a column name reads as an identifier/foreign-key (not a descriptive dimension)."""
    return bool(col_name) and bool(_ID_KEY_RE.search(str(col_name)))


def _key_confidence(col_name, tmdl_type):
    """Grade ONE join-key column from its name + declared/landed type. Returns ``(grade, reason)``.

    An ID-like name or an integer column is a ``high``-confidence key; a string/boolean column is
    a ``low``-confidence dimension key (potential many-to-many); a non-ID numeric/date column lands
    in the ``medium`` middle. Deterministic and original.
    """
    tt = (tmdl_type or "").lower()
    if _looks_like_id_key(col_name):
        return "high", "name reads as an identifier/foreign key"
    if tt == "int64":
        return "high", "integer key (likely a surrogate/natural key)"
    if tt == "string":
        return "low", "coarse string-dimension key (not ID-like) -- potential many-to-many"
    if tt == "boolean":
        return "low", "boolean key -- very low cardinality, potential many-to-many"
    if tt in ("double", "decimal"):
        return "medium", "numeric non-ID key"
    if tt == "datetime":
        return "medium", "date/datetime key -- joins at the timestamp grain"
    return "medium", "non-ID key of unestablished type"


def relationship_confidence_manifest(descriptor, relationships=None):
    """Explain, per relationship, WHY it was (or was not) created -- with a confidence grade.

    An **additive** migration-report artifact (the emitted model is unchanged). Every CREATED
    relationship is an AUTHORED single-column equality lifted from Tableau's object-graph
    ``<relationships>``; for each one this records:

    * the OWN connector of each endpoint table (``from_connector`` / ``to_connector``) and a
      ``cross_source`` flag, so a heterogeneous federation (e.g. Azure SQL + Snowflake +
      Databricks in one composite model) is reported per table rather than at the datasource level;
    * a deterministic ``confidence`` grade -- an ID/integer key scores ``high``; a coarse
      string/boolean dimension key scores ``low`` with an explicit many-to-many ``risks`` note --
      taken as the WEAKER of the two endpoint keys (a relationship is only as strong as its softer
      side);
    * a human-readable ``basis`` naming both keys' reasons.

    SKIPPED candidates carry the resolver's reason verbatim (composite/calculated key, unresolved
    endpoint, ambiguous orientation) from ``descriptor['relationship_warnings']``, so a reviewer
    sees what was dropped and why. Returns ``{"created", "skipped", "summary"}``. Pure/offline;
    reads only the non-secret descriptor.
    """
    if relationships is None:
        relationships = descriptor.get("relationships") or []
    conn_by_table, cols_by_table = {}, {}
    for r in descriptor.get("relations") or []:
        if r.get("kind") not in ("table", "custom_sql"):
            continue
        disp = _table_display(r)
        if not disp:
            continue
        conn_by_table[disp.lower()] = (r.get("connection") or {}).get("connection_class")
        cols_by_table[disp.lower()] = {
            (c.get("model_name") or "").lower(): c.get("tmdl_type")
            for c in (r.get("columns") or []) if c.get("model_name")
        }

    created = []
    for rel in relationships:
        ft, fc = rel.get("from_table"), rel.get("from_col")
        tt, tc = rel.get("to_table"), rel.get("to_col")
        f_type = cols_by_table.get((ft or "").lower(), {}).get((fc or "").lower())
        t_type = cols_by_table.get((tt or "").lower(), {}).get((tc or "").lower())
        f_conf, f_reason = _key_confidence(fc, f_type)
        t_conf, t_reason = _key_confidence(tc, t_type)
        weaker = f_conf if _CONFIDENCE_RANK[f_conf] <= _CONFIDENCE_RANK[t_conf] else t_conf
        risks = []
        for col, conf, reason in ((fc, f_conf, f_reason), (tc, t_conf, t_reason)):
            if conf != "low":
                continue
            note = f"{col}: {reason}"
            if note not in risks:
                risks.append(note)
        from_conn = conn_by_table.get((ft or "").lower())
        to_conn = conn_by_table.get((tt or "").lower())
        created.append({
            "from_table": ft, "from_col": fc, "from_connector": from_conn,
            "to_table": tt, "to_col": tc, "to_connector": to_conn,
            "cross_source": bool(from_conn and to_conn and from_conn != to_conn),
            "origin": "authored",
            "confidence": weaker,
            "basis": ("explicit Tableau object-graph relationship (single-column equality); "
                      f"from-key {fc!r} {f_reason}; to-key {tc!r} {t_reason}"),
            "risks": risks,
        })

    skipped = [{"reason": w} for w in (descriptor.get("relationship_warnings") or [])]
    summary = {
        "created": len(created),
        "skipped": len(skipped),
        "high": sum(1 for c in created if c["confidence"] == "high"),
        "medium": sum(1 for c in created if c["confidence"] == "medium"),
        "low": sum(1 for c in created if c["confidence"] == "low"),
    }
    return {"created": created, "skipped": skipped, "summary": summary}


# A calc lands in exactly one coverage bucket. ``translated`` (deterministic safe subset) and
# ``assisted_approved`` (a human-approved assisted suggestion) emit LIVE DAX; ``assisted_suggested``
# (an idiom was recognized but not yet approved) and ``stub`` are still inert ``= 0`` placeholders.
# Original mapping over our own ``_measures_part`` status strings -- no third-party source.
_COVERAGE_BUCKET = {
    "translated": "translated",
    "assisted-approved": "assisted_approved",
    "assisted-suggested": "assisted_suggested",
    "stub": "stub",
}
_LIVE_BUCKETS = ("translated", "assisted_approved")


def _coverage_pct(n, total):
    """Percentage (one decimal) of ``n`` over ``total``; ``None`` when there are no calcs at all."""
    return round(100.0 * n / total, 1) if total else None


def calc_coverage_artifact(measure_report):
    """Summarize calc->DAX translation coverage as a first-class, machine-readable artifact.

    An **additive** migration-report output (parallel to the existing ``measures`` rows, which are
    left untouched): instead of only the per-measure detail, this rolls the same rows up into an
    auditable coverage picture a consumer can act on programmatically rather than scraping stdout.

    Each calc is placed in one bucket -- ``translated`` / ``assisted_approved`` (LIVE DAX) or
    ``assisted_suggested`` / ``stub`` (still an inert ``= 0``) -- preserving its original Tableau
    formula and translator ``reason``. ``summary`` carries the per-bucket counts plus ``live`` /
    ``inert`` totals and two honest coverage percentages: ``deterministic_coverage_pct`` (the
    safe-subset translator alone) and ``live_coverage_pct`` (including human-approved assists).
    Percentages are ``None`` when a model has no calculated fields (coverage is undefined, never a
    misleading 0% or 100%). Pure/offline; reads only the already-computed report rows.
    """
    buckets = {"translated": 0, "assisted_approved": 0, "assisted_suggested": 0, "stub": 0}
    measures = []
    for row in measure_report or []:
        status = row.get("status")
        bucket = _COVERAGE_BUCKET.get(status, "stub")
        buckets[bucket] += 1
        measures.append({
            "measure": row.get("measure"),
            "status": status,
            "bucket": bucket,
            "live": bucket in _LIVE_BUCKETS,
            "reason": row.get("reason"),
            "has_suggestion": bool(row.get("assisted_suggestion") or row.get("assisted_pattern")),
            "tableau_formula": row.get("tableau_formula"),
        })
    total = len(measures)
    live = buckets["translated"] + buckets["assisted_approved"]
    summary = {
        "total": total,
        "translated": buckets["translated"],
        "assisted_approved": buckets["assisted_approved"],
        "assisted_suggested": buckets["assisted_suggested"],
        "stub": buckets["stub"],
        "live": live,
        "inert": total - live,
        "deterministic_coverage_pct": _coverage_pct(buckets["translated"], total),
        "live_coverage_pct": _coverage_pct(live, total),
    }
    return {"summary": summary, "measures": measures}


def _related_date_dax(date_table, column):
    """A calculated-column DAX ref that pulls a calendar attribute from the shared Date
    dimension across the (active) relationship: ``RELATED('Date'[Year])``. The table name is
    always single-quoted (escaping any embedded quote) so a de-duplicated name like
    ``'Date Dimension'`` stays valid."""
    return f"RELATED('{date_table.replace(chr(39), chr(39) * 2)}'[{column}])"


# Inverse of calc_to_dax._DTYPE_BY_TMDL: the parser returns an internal dtype ("text"/"number"/
# "date"/"bool"); a sibling calc-column reference resolver expects a TMDL-simple type. A representative
# member of each class is enough -- the parser re-maps it back through _DTYPE_BY_TMDL identically.
_DTYPE_TO_TMDL = {"text": "string", "number": "decimal", "date": "dateTime", "bool": "boolean"}


def build_parameter_constant_resolver(parameters):
    """A ``param_resolver`` answering only for parameters whose value CANNOT vary.

    A Tableau parameter reference inside a MEASURE becomes a live ``SELECTEDVALUE`` read of the
    what-if table, so a slicer keeps driving it. A CALCULATED COLUMN cannot do that: it is evaluated
    at refresh, before any selection exists, so the column path omits a resolver and the calc stubs.

    Stubbing is a bad failure for a DIMENSION. A stubbed measure shows a visibly wrong number; a
    stubbed row-header column evaluates to ``BLANK()`` for every row, collapsing the whole table into
    one empty group -- the visual looks broken rather than approximate, and it reads like a data or
    binding fault. Measured on a real workbook: one
    ``IF [Parameters].[View] = 'Region only' THEN [Region] END`` row header wiped out all 13 rows.

    The fix is deliberately NARROW: only a parameter whose domain admits exactly ONE value is folded
    to that value. Then the usual objection to pinning -- "the user moves the slicer and the column
    does not react" -- cannot arise, because there is no other value to move to; Power BI's
    row-context limitation costs nothing. A genuinely variable parameter (a what-if range, a
    multi-member list) still stubs, so a live control is never silently frozen into a constant that
    merely looks right.

    Returns ``None`` when nothing qualifies, so callers stay byte-identical.
    """
    index = {}
    for p in parameters or []:
        if not _parameter_is_invariant(p):
            continue
        value = p.get("default")
        if value is None:
            continue
        dtype = _PARAM_DTYPE_TO_CALC.get((p.get("datatype") or "").strip().lower(), "text")
        literal = _param_constant_literal(value, dtype)
        if literal is None:
            continue
        for key in (p.get("caption"), p.get("internal_name")):
            if key:
                index[str(key).strip().strip("[]").strip().lower()] = (literal, dtype)

    def resolve(name):
        key = str(name or "").strip()
        # A reference arrives as ``[Parameters].[Parameter 1 3]`` or a bare caption; try the whole
        # string and its last bracketed segment so both spellings resolve.
        for cand in (key, key.split("].[")[-1]):
            hit = index.get(cand.strip().strip("[]").strip().lower())
            if hit:
                return hit
        return None

    return resolve if index else None


def _parameter_is_invariant(p):
    """True when a parameter's domain admits exactly ONE value, so folding it changes nothing.

    A single-member list is the shape an author uses to pin a view mode. Anything else -- a range,
    an open domain, or a list offering a real choice -- can change at runtime and must NOT be folded
    into a calculated column, where it would freeze silently.
    """
    if (p.get("domain") or "").strip().lower() != "list":
        return False
    if p.get("range"):
        return False
    return len(p.get("members") or []) == 1


# Tableau parameter datatypes -> the calc translator's type lattice.
_PARAM_DTYPE_TO_CALC = {
    "string": "text", "boolean": "bool", "date": "date", "datetime": "date",
    "integer": "number", "real": "number",
}


def _param_constant_literal(value, dtype):
    """One saved Tableau parameter value -> a DAX literal of ``dtype``, or ``None`` if unusable."""
    raw = str(value).strip()
    if raw.startswith('"') and raw.endswith('"') and len(raw) >= 2:
        raw = raw[1:-1]
    raw = raw.replace('\\"', '"')
    if dtype == "text":
        return '"%s"' % raw.replace('"', '""')
    if dtype == "number":
        try:
            float(raw)
        except (TypeError, ValueError):
            return None
        return raw
    if dtype == "bool":
        low = raw.strip().lower()
        if low in ("true", "false"):
            return "TRUE()" if low == "true" else "FALSE()"
        return None
    if dtype == "date":
        m = re.match(r"^#?\s*(\d{4})-(\d{2})-(\d{2})", raw)
        if m:
            return "DATE(%d, %d, %d)" % (int(m.group(1)), int(m.group(2)), int(m.group(3)))
        return None
    return None


def _dax_if_has_no_else(dax):
    """True when top-level ``IF(cond, then_expr)`` has only 2 arguments (returns BLANK on false)."""
    s = (dax or "").strip()
    if not (s.startswith("IF(") and s.endswith(")")):
        return False
    inner = s[3:-1]
    depth = 0
    in_sq = False
    in_dq = False
    commas = 0
    for ch in inner:
        if ch == "'" and not in_dq:
            in_sq = not in_sq
        elif ch == '"' and not in_sq:
            in_dq = not in_dq
        elif not in_sq and not in_dq:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            elif ch == "," and depth == 0:
                commas += 1
    return commas == 1


def _shared_inline_seed(dim_calcs, column_refs, synthetic_refs, scoped_refs):
    """Unowned global seeds plus unscoped (``datasource=None``) row-invariant inline calcs."""
    owned = {k for m in (scoped_refs or {}).values() for k in m}
    out = {k: v for k, v in (synthetic_refs or {}).items() if k not in owned}
    for dc in (dim_calcs or []):
        if (dc or {}).get("datasource"):
            continue
        for key in (dc.get("name"), dc.get("internal_name")):
            if not key:
                continue
            kl = str(key).strip().lower()
            v = (column_refs or {}).get(kl)
            if isinstance(v, tuple) and len(v) == 3 and v[0] == _INLINE_REF_SENTINEL:
                out[kl] = v
    return out


def _effective_col_refs(ds, column_refs, scoped_refs, shared_seed, multi_island):
    """Select the effective calc-column reference map for a calc in datasource ``ds``.

    In a multi-island consolidated workbook, strictly isolate references to unowned global seeds
    plus ``ds``'s own compiled columns and row-invariant definitions so an unresolved reference in
    island B can never leak onto island A's same-named/same-id definition.
    """
    if ds and multi_island:
        eff = dict(shared_seed)
        if ds in scoped_refs:
            eff.update(scoped_refs[ds])
        return eff
    if ds and ds in scoped_refs:
        eff = dict(column_refs)
        eff.update(scoped_refs[ds])
        return eff
    return column_refs


def _build_column_refs(calcs, rc, known_tables, *, consumed_lower=None, relationships=None,
                       param_resolver=None, seed=None, scoped_seed=None, return_scoped=False,
                       inline_measure_calcs=None):
    """Fix-point map ``{ref_key: (home_table, caption, tmdl_type)}`` of the deterministically
    translatable, single-home, typed calc COLUMNS among ``calcs``.

    When ``return_scoped=True``, returns ``(column_refs, scoped_refs)`` where ``scoped_refs`` maps
    each datasource island name to its own ref dictionary so two islands sharing an internal
    ``Calculation_*`` id (e.g. ``Age`` in Clients vs ``Age (Assessments)`` in Assessments) resolve
    to their own physical table instead of colliding.
    """
    consumed_lower = consumed_lower or set()
    column_refs = dict(seed or {})
    scoped_refs = {ds: dict(m) for ds, m in (scoped_seed or {}).items()}
    # Track which seed keys are truly island-agnostic (not belonging to another island in scoped_seed).
    scoped_owned_keys = {k for m in scoped_refs.values() for k in m}
    shared_seed = {
        k: v for k, v in (seed or {}).items()
        if k not in scoped_owned_keys
    }
    pending = [c for c in (calcs or [])
               if (c.get("name") or "").lower() not in consumed_lower]
    islands_seen = {c.get("datasource") for c in pending if c.get("datasource")} | set(scoped_refs)
    multi_island = len(islands_seen) > 1
    changed = True
    while changed and pending:
        changed = False
        still = []
        for calc in pending:
            cname = calc["name"]
            ds = calc.get("datasource")
            eff_refs = _effective_col_refs(ds, column_refs, scoped_refs, shared_seed, multi_island)
            cdax, _cr, ctabs, cdt = translate_tableau_calc_to_column_dax_typed(
                calc.get("formula", ""), rc(calc), known_tables=known_tables,
                column_refs=eff_refs, relationships=relationships,
                param_resolver=param_resolver, prefer_related=True,
                inline_measure_calcs=inline_measure_calcs)
            if cdax and len(ctabs) == 1 and cdt:
                entry = (next(iter(ctabs)), cname, _DTYPE_TO_TMDL.get(cdt, "string"))
                column_refs[cname.strip().lower()] = entry
                tid = calc.get("internal_name")
                if tid and str(tid).strip().lower() not in column_refs:
                    column_refs[str(tid).strip().lower()] = entry
                if ds:
                    sr = scoped_refs.setdefault(ds, {})
                    sr[cname.strip().lower()] = entry
                    if calc.get("base_name"):
                        sr[str(calc["base_name"]).strip().lower()] = entry
                    if tid:
                        sr[str(tid).strip().lower()] = entry
                changed = True
            elif cdax and len(ctabs) == 0 and cdt:
                entry = (_INLINE_REF_SENTINEL, cdax, _DTYPE_TO_TMDL.get(cdt, "string"))
                column_refs[cname.strip().lower()] = entry
                tid = calc.get("internal_name")
                if tid and str(tid).strip().lower() not in column_refs:
                    column_refs[str(tid).strip().lower()] = entry
                target_dss = [d for d in (calc.get("datasources") or ([ds] if ds else [])) if d]
                if target_dss:
                    for _tds in target_dss:
                        sr = scoped_refs.setdefault(_tds, {})
                        sr[cname.strip().lower()] = entry
                        if calc.get("base_name"):
                            sr[str(calc["base_name"]).strip().lower()] = entry
                        if tid:
                            sr[str(tid).strip().lower()] = entry
                else:
                    shared_seed[cname.strip().lower()] = entry
                    if tid:
                        shared_seed[str(tid).strip().lower()] = entry
                changed = True
            else:
                still.append(calc)
        pending = still
    if return_scoped:
        return column_refs, scoped_refs
    return column_refs


def _dim_referenced_fixed_columns(measure_calcs, dim_calcs, resolve, *, known_tables,
                                  relationships=None, resolve_for=None,
                                  param_resolver=None, synthetic_refs=None,
                                  existing_cols_by_table=None):
    """Materialize hidden row-level helper columns for ``{FIXED}`` measure calcs referenced by dim calcs.

    A Tableau calc like ``Age = {FIXED [Contact ID]: MIN(DATEDIFF('year', [Birthdate], TODAY()))}``
    or ``Days Since Participation = {FIXED [Record ID]: MAX(DATEDIFF('day', ...))}`` carries
    ``role='measure'`` and translates cleanly as a measure, so ``_reroute_row_level_measure_calcs``
    keeps it in ``_Measures``. When a dimension calc (e.g. ``Age Bins Label`` or
    ``Days since Participation Bin``) references that calc by caption or internal id, column mode
    cannot reference a measure directly. If the referenced ``{FIXED}`` calc ALSO translates cleanly
    in column mode onto one single table, emit a hidden companion calculated column
    (``<name> (Row Value)``) on that table and return it as seed refs for ``_calc_columns_part``
    while keeping the original measure untouched.
    """
    if not (measure_calcs and dim_calcs):
        return {}, {}, {}, set()
    dim_ref_keys = set()
    for dc in dim_calcs:
        for fr in field_references(dc.get("formula") or ""):
            if not fr["qualified"]:
                dim_ref_keys.add(fr["caption"].strip().lower())
    if not dim_ref_keys:
        return {}, {}, {}, set()

    def _rc(calc):
        if resolve_for is not None:
            rr = resolve_for((calc or {}).get("datasource"))
            if rr is not None:
                return rr
        return resolve

    _arc = _anchoring_rc(_rc)
    # Seed row-invariant foundations (like ``TODAY()``) from dim_calcs so referenced FIXED calcs
    # can resolve ``[Today]`` during column-mode translation, keeping islands strictly isolated.
    base_refs, base_scoped = _build_column_refs(
        dim_calcs, _arc, known_tables, relationships=relationships,
        param_resolver=param_resolver, seed=synthetic_refs, return_scoped=True)
    fixed_islands = (
        {c.get("datasource") for c in (dim_calcs or []) if (c or {}).get("datasource")}
        | {c.get("datasource") for c in (measure_calcs or []) if (c or {}).get("datasource")}
        | set(base_scoped)
    )
    fixed_multi = len(fixed_islands) > 1
    fixed_shared = _shared_inline_seed(dim_calcs, base_refs, synthetic_refs, base_scoped)

    by_table = {}
    seed_refs = {}
    scoped_seed = {}
    nullable_cols = set()
    used_cols_by_table = {
        t: {str(c).strip().lower() for c in cols}
        for t, cols in (existing_cols_by_table or {}).items()
    }
    for mc in measure_calcs:
        formula = (mc.get("formula") or "").strip()
        if "{" not in formula:
            continue
        cname = (mc.get("name") or "").strip()
        tid = str(mc.get("internal_name") or "").strip()
        keys = {k.lower() for k in (cname, mc.get("base_name"), tid) if k}
        if not (keys & dim_ref_keys):
            continue
        mc_refs = _effective_col_refs(
            mc.get("datasource"), base_refs, base_scoped, fixed_shared, fixed_multi)
        cdax, _cr, ctabs, cdt = translate_tableau_calc_to_column_dax_typed(
            formula, _arc(mc), known_tables=known_tables, column_refs=mc_refs,
            relationships=relationships, param_resolver=param_resolver,
            prefer_related=True)
        if not (cdax and len(ctabs) == 1 and cdt):
            continue
        target = next(iter(ctabs))
        used_on_target = used_cols_by_table.setdefault(target, set())
        base_col = f"{dax_safe_measure_name(cname)} (Row Value)"
        col_name = base_col
        c_idx = 2
        while col_name.lower() in used_on_target:
            col_name = f"{base_col} {c_idx}"
            c_idx += 1
        used_on_target.add(col_name.lower())
        tmdl_type = _DTYPE_TO_TMDL.get(cdt, "double")
        by_table[target] = by_table.get(target, "") + T.generate_calc_column_tmdl(
            col_name, formula, cdax, tmdl_type=tmdl_type, is_hidden=True,
            translated_by="deterministic (dimension-referenced FIXED LOD row value)")
        entry = (target, col_name, tmdl_type)
        ds = mc.get("datasource")
        if ds:
            sr = scoped_seed.setdefault(ds, {})
            for k in keys:
                sr[k] = entry
        for k in keys:
            seed_refs.setdefault(k, entry)
        if "CALCULATE(" in cdax or _dax_if_has_no_else(cdax):
            nullable_cols.add((target.lower(), col_name.lower()))
    return by_table, seed_refs, scoped_seed, nullable_cols


def _emit_param_bucket_dimensions(dim_calcs, resolve, param_resolver, *,
                                  known_tables, used_table_names, consumed_lower=None,
                                  relationships=None, resolve_for=None,
                                  const_param_resolver=None, synthetic_refs=None,
                                  scoped_seed=None, used_filenames=None):
    """Promote parameter-dependent categorical bucket calcs into disconnected bucket tables.

    A Tableau dimension calc such as::

        IF [Total Score Last Assessment] >= [Parameters].[Parameter 11]
        THEN "Assessment Above or at Goal"
        ELSE "Assesment Below Goal" END

    cannot be materialized as a static Power BI calculated column because calculated columns
    evaluate at refresh time and ignore What-If parameter slicers. When every branch returns a
    non-empty string literal (>= 2 distinct labels) and the expression translates in column mode
    (with ``param_resolver`` inlined and SQL-faithful ``null_safe_comparisons=True``) over one
    single known table, this pass emits:
      * a disconnected ``DATATABLE("Value", STRING, "Order", INTEGER, ...)`` table whose visible
        column carries ``sourceColumn: [Value]`` and ``sortByColumn: 'Bucket Order'`` (so
        ``_column_binding_from_model`` automatically rebinds chart axes/series/dataPoint colors
        to it in exact author branch order);
      * a ``param_buckets`` manifest entry telling ``migrate_estate`` to wrap every measure
        projected on visuals using that bucket column with ``FILTER('<source_table>', NOT
        ISFILTERED(<bucket>) || (<bucket_dax>) IN VALUES(<bucket>))``;
      * a translated ``calc_column_report`` row and ``consumed`` name so no dead ``= BLANK()``
        stub column is emitted on the source table.

    Strictly fail-closed: any calc without ``[Parameters]``, with non-literal branch outputs,
    < 2 labels, or spanning != 1 table is skipped cleanly. Inert (empty) when ``param_resolver``
    is None or no dim calc qualifies, keeping every other build byte-identical.
    """
    empty = {"parts": [], "table_names": [], "specs": [], "report_rows": [], "consumed": set()}
    if not param_resolver or not dim_calcs:
        return empty
    consumed_l = {(c or "").lower() for c in (consumed_lower or set())}
    candidates = []
    for calc in dim_calcs:
        name = (calc or {}).get("name") or ""
        formula = (calc or {}).get("formula") or ""
        if not name or not formula or name.lower() in consumed_l:
            continue
        if "[parameters]" not in formula.lower():
            continue
        labels = extract_literal_string_buckets(formula)
        if labels:
            candidates.append((calc, labels))
    if not candidates:
        return empty

    def _rc(calc):
        if resolve_for is not None:
            rr = resolve_for((calc or {}).get("datasource"))
            if rr is not None:
                return rr
        return resolve

    _arc = _anchoring_rc(_rc)
    column_refs, scoped_refs = _build_column_refs(
        dim_calcs, _arc, known_tables, consumed_lower=consumed_l,
        relationships=relationships, param_resolver=const_param_resolver,
        seed=synthetic_refs, scoped_seed=scoped_seed, return_scoped=True)
    islands_seen = {c.get("datasource") for c in dim_calcs if (c or {}).get("datasource")} | set(scoped_refs)
    multi_island = len(islands_seen) > 1
    shared_seed = _shared_inline_seed(dim_calcs, column_refs, synthetic_refs, scoped_refs)

    used_lower = {(n or "").lower() for n in (used_table_names or set())} | {"_measures", "measures"}
    used_files = {(f or "").lower() for f in (used_filenames or set())}
    parts_out = []
    table_names_out = []
    specs_out = []
    report_rows = []
    consumed_out = set()

    for calc, labels in candidates:
        name = calc["name"]
        formula = calc.get("formula", "")
        ds = calc.get("datasource")
        eff_refs = _effective_col_refs(ds, column_refs, scoped_refs, shared_seed, multi_island)
        dax, _reason, tables_used, dtype = translate_tableau_calc_to_column_dax_typed(
            formula, _arc(calc), known_tables=known_tables,
            column_refs=eff_refs, relationships=relationships,
            param_resolver=param_resolver, null_safe_comparisons=True)
        if not dax or dtype != "text" or len(tables_used) != 1:
            continue
        source_table = next(iter(tables_used))
        col_name = dax_safe_measure_name(name).strip() or "Bucket"
        base_tbl = col_name
        tbl_name = base_tbl
        idx = 2
        while tbl_name.lower() in used_lower:
            tbl_name = f"{base_tbl} {idx}"
            idx += 1
        used_lower.add(tbl_name.lower())

        tmdl = param_bucket_table_tmdl(tbl_name, col_name, labels)
        fn = _safe_param_tmdl_filename(tbl_name)
        fbase, fext = (fn[:-5], ".tmdl") if fn.endswith(".tmdl") else (fn, "")
        cand_fn, f_idx = fn, 2
        while cand_fn.lower() in used_files:
            cand_fn = f"{fbase}_{f_idx}{fext}"
            f_idx += 1
        used_files.add(cand_fn.lower())
        parts_out.append((cand_fn, tmdl))
        table_names_out.append(tbl_name)
        raw_cid = str(calc.get("internal_name") or "").strip().strip("[]").strip()
        specs_out.append({
            "calc_name": name,
            "calc_id": raw_cid or name,
            "table": tbl_name,
            "column": col_name,
            "source_table": source_table,
            "bucket_dax": dax,
            "labels": list(labels),
            "tableau_formula": formula,
        })
        report_rows.append({
            "column": col_name,
            "table": tbl_name,
            "status": "translated",
            "reason": "ok",
            "dax": dax,
            "tableau_formula": formula,
            "translated_by": "deterministic (parameter-driven dynamic bucket table)",
            "date_bound": False,
            "date_table": None,
            "date_attribute": None,
        })
        consumed_out.add(name.lower())

    return {
        "parts": parts_out,
        "table_names": table_names_out,
        "specs": specs_out,
        "report_rows": report_rows,
        "consumed": consumed_out,
    }


def _calc_columns_part(dim_calcs, resolve, anchor_table, *,
                       date_table=None, active_date_cols=None, consumed=None,
                       approved_calc_dax=None, known_tables=None, resolve_for=None,
                       relationships=None, param_resolver=None, synthetic_refs=None,
                       scoped_seed=None, nullable_seed_cols=(), inline_measure_calcs=None):
    """Translate row-level (dimension) ``dim_calcs`` via column mode and group the rendered
    calculated-column TMDL by target table, plus a per-column report.

    ``dim_calcs`` is an iterable of ``{"name", "formula"}`` -- the dimension-role calcs surfaced
    by ``migrate_estate.extract_calculations(..., include_dimensions=True)``. Each is run through
    ``translate_tableau_calc_to_column_dax`` (ROW context), so a bare ``[field]`` resolves and the
    row-level string/date/cast functions are available.

    Calcs whose name is in ``consumed`` (case-insensitive) are skipped -- a dimension-swap calc has
    already become a field-parameter table and must NOT also be emitted as a calculated column.
    Note ``param_resolver`` is deliberately NOT threaded here: a value/what-if ``[Parameters].[X]``
    reads the slicer FILTER context via ``SELECTEDVALUE``, which a calculated COLUMN (row context,
    refresh-time) cannot see -- it would freeze at the default. Row-level param references therefore
    correctly stay inert stubs (the faithful Power BI answer is a slicer, not a frozen column).

    Binding follows that translator's contract: a single resolved ``{T}`` is the home table; a
    constant (no field refs) and any honest ``= BLANK()`` stub default to ``anchor_table`` so a
    dimension calc is NEVER silently dropped (today's behavior) and always carries its preserved
    ``TableauFormula`` for audit/repair. Aggregations / LODs / multi-table terms fall back to the
    inert stub here -- the measure entry point owns those. Returns ``(by_table, report, column_refs)``
    where ``by_table`` is ``{table_display: concatenated_tmdl}`` and ``column_refs`` is the
    calc-column identity map ``{caption/token(lower): (home_table, column_name, tmdl_type)}`` for
    every faithfully-emitted single-home typed calc column (keyed by BOTH caption and internal token).
    The orchestrator layers ``column_refs`` onto the base resolver it hands the MEASURE path, so a
    measure whose formula references a calculated column -- most importantly a FIXED-LOD grain over a
    calculated dimension, e.g. ``{FIXED [Order Date (Months)] : SUM([Sales])}`` -- binds to that real
    column instead of stubbing. A calc column is a genuine row-level model column, so this only ADDS a
    resolution path base ``resolve`` lacked; a bare row-level reference in a measure still stubs.

    ``relationships`` (the model's raw relationship list) is forwarded to the column translator so a
    cross-table row-level calc can materialize on one home table via LOOKUPVALUE (see
    ``translate_tableau_calc_to_column_dax``). Default None -> the prior cross-table stub.

    SIBLING CALC CASCADE: a dimension calc that references ANOTHER dimension calc column (a chain
    such as ``[Grouped Category] = SWITCH(TRUE(), [Cleaned Category] = ...)`` where
    ``[Cleaned Category] = UPPER([Category])``) resolved to an ``unresolved_reference`` stub before,
    because the sibling is being created and is absent from the datasource-metadata ``resolve``. A
    pre-scan fix-point (mirroring the measures' ``measure_refs`` cascade) records each
    deterministically-translated single-home calc, so the main pass resolves a bare ``[Sibling Calc]``
    to ``'Home'[Sibling Calc]`` with its real type. Fail-closed: only a faithful, single-home, typed
    sibling is a reference target (a sibling on another table still trips the single-table guard), so
    a chain that cannot be resolved stays a stub -- never wrong DAX.

    ASSISTED TRANSLATION (opt-in): ``approved_calc_dax`` (``{calc_name: dax}``, case-insensitive) is
    the column-mode peer of the measures' approved landing. It is consulted ONLY when the
    deterministic tier produced no DAX (a stub), so a faithful Tier-0 calculated column is never
    overridden. A match flips the inert stub into a LIVE calculated column tagged
    ``TranslatedBy = assisted translation (human-approved)`` with status ``assisted-approved``; the
    original Tableau formula is preserved as ``TableauFormula``. With no approval the behavior is
    byte-for-byte unchanged.

    Each value may be the flat string ``"DAX"`` or the additive dict ``{"dax": "DAX", "table":
    "TargetTable"}``. The dict form lets the approver name the calc's home table -- the fix for a
    row-context calc Tier 0 could not place, which otherwise defaults to ``anchor_table`` and yields
    invalid row-context DAX. A named ``table`` overrides the computed home only when it is in
    ``known_tables`` (the caller injects each block into an existing table part, so an unknown name
    would be silently dropped); an unknown name keeps the computed home and is recorded on the report
    row as ``approved_target_unknown``. The honored/requested target is echoed as ``approved_target``.

    **Date-dimension binding (optional).** When ``date_table`` (the generated calendar's name)
    and ``active_date_cols`` (the set of ``(table, column)`` carrying the ACTIVE date
    relationship) are supplied, a calc that is exactly a calendar attribute of a single date
    field -- ``YEAR([Order Date])``, ``DATEPART('month', [Order Date])``, etc. (see
    ``date_attribute_binding``) -- is emitted as ``= RELATED('Date'[<attr>])`` *when that date
    field is the active date*, so the attribute is sourced once from the shared Date table rather
    than recomputed inline. A role-playing (inactive) date can't use ``RELATED`` safely (it would
    silently follow the active relationship), so it keeps the faithful inline translation. The
    bound column is tagged ``TranslatedBy = deterministic (date dimension)`` and its report row
    carries the additive ``date_bound`` / ``date_table`` / ``date_attribute`` keys.
    """
    by_table = {}
    report = []
    consumed_lower = {(c or "").lower() for c in (consumed or set())}
    approved_lower = {(k or "").lower(): v for k, v in (approved_calc_dax or {}).items()}
    active_date_cols = active_date_cols or set()
    # Per-calc resolver selection (island scoping) -- the column-mode peer of ``_measures_part._rc``.
    # ``resolve_for`` (optional) maps a calc's home datasource caption -> a resolver scoped to that
    # island's tables (only meaningful for a consolidated multi-datasource workbook). Default None,
    # an untagged calc, or a None scoped resolver -> the global ``resolve`` -> byte-identical output.
    def _rc(calc):
        if resolve_for is not None:
            rr = resolve_for((calc or {}).get("datasource"))
            if rr is not None:
                return rr
        return resolve
    # Sibling-anchored variant (column-mode peer of ``_measures_part._arc``): an ambiguous system-field
    # caption anchors to the table a unique sibling in the same calc pins. Fail-closed / byte-identical
    # where nothing anchors; base ``_rc`` stays un-anchored.
    _arc = _anchoring_rc(_rc)
    # Sibling calc-column cascade (the column-mode peer of the measures' ``measure_refs`` fix-point in
    # ``_measures_part``): resolve a bare ``[Sibling Calc]`` to ``'Home'[Sibling Calc]`` by pre-scanning
    # the deterministically-translatable dim calcs to a fix-point. Factored into the shared
    # ``_build_column_refs`` so the row-level reroute pre-router uses the EXACT same semantics. Empty
    # when no calc references a sibling -> the main loop is byte-identical to the prior single pass.
    column_refs, scoped_col_refs = _build_column_refs(
        dim_calcs, _arc, known_tables, consumed_lower=consumed_lower,
        relationships=relationships, param_resolver=param_resolver,
        seed=synthetic_refs, scoped_seed=scoped_seed, return_scoped=True,
        inline_measure_calcs=inline_measure_calcs)
    cc_islands = {c.get("datasource") for c in (dim_calcs or []) if (c or {}).get("datasource")} | set(scoped_col_refs)
    cc_multi_island = len(cc_islands) > 1
    cc_shared_seed = _shared_inline_seed(dim_calcs, column_refs, synthetic_refs, scoped_col_refs)
    nullable_seed = {(t.lower(), c.lower()) for t, c in (nullable_seed_cols or ())}
    for calc in dim_calcs or []:
        name, formula = calc["name"], calc.get("formula", "")
        if name.lower() in consumed_lower:
            continue
        if _is_row_level_constant_calc(calc):
            _lit = (calc.get("formula") or "").strip()
            _int = "." not in _lit
            by_table[anchor_table] = by_table.get(anchor_table, "") + T.generate_calc_column_tmdl(
                name, formula, _lit, tmdl_type="int64" if _int else "double", summarize="sum",
                translated_by="deterministic (row-level constant)")
            report.append({
                "column": name, "table": anchor_table, "status": "translated",
                "reason": "ok", "dax": _lit, "tableau_formula": formula,
                "date_bound": False, "date_table": None, "date_attribute": None,
            })
            continue
        bound_attr = None
        if date_table and active_date_cols:
            match = date_attribute_binding(formula)
            if match:
                field_caption, date_column = match
                resolved = _arc(calc)(field_caption)
                if resolved and (resolved[0], resolved[1]) in active_date_cols:
                    bound_attr = (resolved[0], date_column)
        if bound_attr is not None:
            target, date_column = bound_attr
            dax = _related_date_dax(date_table, date_column)
            by_table[target] = by_table.get(target, "") + T.generate_calc_column_tmdl(
                name, formula, dax, translated_by="deterministic (date dimension)")
            report.append({
                "column": name, "table": target, "status": "translated",
                "reason": "ok", "dax": dax, "tableau_formula": formula,
                "date_bound": True, "date_table": date_table, "date_attribute": date_column,
            })
            continue
        ds = calc.get("datasource")
        eff_col_refs = _effective_col_refs(
            ds, column_refs, scoped_col_refs, cc_shared_seed, cc_multi_island)
        use_null_safe = False
        if nullable_seed and formula.strip().upper().startswith(("IF ", "IF(", "IIF(")):
            for fr in field_references(formula):
                if not fr["qualified"]:
                    hit = eff_col_refs.get(fr["caption"].strip().lower())
                    if hit and (hit[0].lower(), hit[1].lower()) in nullable_seed:
                        use_null_safe = True
                        break
        dax, reason, tables_used, _cdt = translate_tableau_calc_to_column_dax_typed(
            formula, _arc(calc), known_tables=known_tables, column_refs=eff_col_refs,
            relationships=relationships, param_resolver=param_resolver,
            null_safe_comparisons=use_null_safe, prefer_related=True,
            inline_measure_calcs=inline_measure_calcs)
        if dax and len(tables_used) == 1:
            target = next(iter(tables_used))
        elif len(tables_used) == 1:          # untranslatable but single known home
            target = next(iter(tables_used))
        else:                                # constant DAX, or stub with no/ambiguous home
            target = anchor_table
        # Deterministic fallback -> a human-approved assisted translation (the column-mode peer of
        # the measures' approved_calc_dax landing). Consulted ONLY when Tier 0 produced no DAX, so a
        # faithful deterministic column is never overridden; the approved expression lands LIVE.
        approved_dax, approved_tbl = (
            _approved_entry(approved_lower.get(name.lower())) if not dax else (None, None))
        if approved_dax:
            approved_expr = " ".join(_strip_dax_comments(approved_dax).split())  # collapse safely to one valid DAX line
            # The approval's optional target table (additive dict form) overrides the computed home
            # -- the fix for a row-context calc Tier 0 could not place, which otherwise defaults to
            # the anchor and yields invalid row-context DAX. Honor a NAMED table only when it is a
            # real one: the caller injects each block into an existing table part, so an unknown name
            # would be silently dropped -- keep the computed home and flag the miss instead.
            approved_target_unknown = None
            if approved_tbl and approved_tbl != target:
                if known_tables is None or approved_tbl in known_tables:
                    target = approved_tbl
                else:
                    approved_target_unknown = approved_tbl
            row = {
                "column": name,
                "table": target,
                "status": "assisted-approved",
                "reason": reason,
                "dax": approved_expr,
                "tableau_formula": formula,
                "date_bound": False,
                "date_table": None,
                "date_attribute": None,
            }
            if approved_tbl:
                row["approved_target"] = approved_tbl
            if approved_target_unknown:
                row["approved_target_unknown"] = approved_target_unknown
            _app_dtype = _approved_dtype(approved_lower.get(name.lower()))
            _app_tmdl_type = ("boolean"
                              if (_app_dtype == "bool" or (calc.get("datatype") or "").lower() == "boolean")
                              else None)
            by_table[target] = by_table.get(target, "") + T.generate_calc_column_tmdl(
                name, formula, approved_expr, tmdl_type=_app_tmdl_type,
                translated_by="assisted translation (human-approved)")
            report.append(row)
            continue
        _col_tmdl_type = "boolean" if (dax and _cdt == "bool") else None
        by_table[target] = by_table.get(target, "") + T.generate_calc_column_tmdl(
            name, formula, dax, tmdl_type=_col_tmdl_type)
        report.append({
            "column": name,
            "table": target,
            "status": "translated" if dax else "stub",
            "reason": reason,
            "dax": dax,
            "tableau_formula": formula,
            "date_bound": False,
            "date_table": None,
            "date_attribute": None,
        })
    return by_table, report, column_refs


def calc_column_coverage_artifact(calc_column_report):
    """Additive coverage rollup for dimension calc COLUMNS, the column-mode peer of
    ``calc_coverage_artifact`` (measures). Each row is bucketed ``translated`` (a LIVE deterministic
    DAX calculated column), ``assisted_approved`` (a LIVE human-approved assisted translation), or
    ``stub`` (an inert ``= BLANK()`` that preserves the Tableau formula). ``deterministic_coverage_pct``
    counts only the deterministic subset; the additive ``live_coverage_pct`` also credits approved
    assists (both ``None`` when the model has no dimension calcs, never a misleading 0/100). Pure;
    reads only the already-computed report rows."""
    buckets = {"translated": 0, "assisted_approved": 0, "stub": 0}
    columns = []
    for row in calc_column_report or []:
        status = row.get("status")
        if status == "translated":
            bucket = "translated"
        elif status == "assisted-approved":
            bucket = "assisted_approved"
        else:
            bucket = "stub"
        buckets[bucket] += 1
        columns.append({
            "column": row.get("column"),
            "table": row.get("table"),
            "status": status,
            "bucket": bucket,
            "live": bucket in ("translated", "assisted_approved"),
            "reason": row.get("reason"),
            "tableau_formula": row.get("tableau_formula"),
        })
    total = len(columns)
    deterministic = buckets["translated"]
    live = buckets["translated"] + buckets["assisted_approved"]
    summary = {
        "total": total,
        "translated": deterministic,
        "assisted_approved": buckets["assisted_approved"],
        "stub": buckets["stub"],
        "live": live,
        "inert": total - live,
        "deterministic_coverage_pct": _coverage_pct(deterministic, total),
        "live_coverage_pct": _coverage_pct(live, total),
    }
    return {"summary": summary, "columns": columns}


# Tier-0 -> Tier-1 handoff. ``translated``/``assisted-approved`` are LIVE faithful DAX;
# ``assisted-suggested``/``stub`` still need human review and are the second-compiler candidates.
_HANDOFF_REVIEW = ("assisted-suggested", "stub")


def _handoff_fields(formula, resolve, calc_lookup):
    """Resolve each distinct field reference in ``formula`` to ``{caption, kind, ...}`` for a
    Tier-1 request. ``kind`` is ``field`` (resolved to ``table``/``column``/``type``), ``calc``
    (a reference to another calculated field, resolvable via ``calc_lookup``), ``parameter`` (a
    ``[Parameters].[X]`` swap/what-if), or ``unresolved``. Pure; never raises."""
    lookup = {(k or "").lower(): v for k, v in (calc_lookup or {}).items()}
    out = []
    for fr in field_references(formula):
        if fr["qualified"]:
            kind = "parameter" if (fr["parts"] and fr["parts"][0].lower() == "parameters") \
                else "unresolved"
            out.append({"caption": fr["caption"], "kind": kind})
            continue
        bare = fr["parts"][0]
        try:
            resolved = resolve(bare) if resolve else None
        except Exception:
            resolved = None
        if resolved:
            out.append({"caption": bare, "kind": "field",
                        "table": resolved[0], "column": resolved[1], "type": resolved[2]})
        elif bare.lower() in lookup:
            out.append({"caption": bare, "kind": "calc",
                        "references_formula": lookup[bare.lower()]})
        else:
            out.append({"caption": bare, "kind": "unresolved"})
    return out


# Coarse lexical families for grouping IRREDUCIBLE keystones so a human / second compiler can batch
# authoring by kind. This is a shape HINT (which authoring recipe to reach for), never a parser or a
# translation -- the authored DAX is still gated + reconciled downstream. First match wins.
def _stub_shape(formula):
    fl = " ".join((formula or "").split()).lower()
    if not fl:
        return "other"
    compact = fl.replace(" ", "")
    if "countd(" in fl and ("if " in fl or "iif(" in compact):
        return "conditional_countd"
    if fl.startswith("countd(") or fl.startswith("count("):
        return "simple_count"
    if any(tok in compact for tok in ("{fixed", "{include", "{exclude")):
        return "lod"
    if "zn(if" in compact or ("if " in fl and "then [quantity]" in fl):
        return "flag_quantity"
    if "datediff(" in fl:
        return "datediff"
    if "datetrunc(" in fl or "datepart(" in fl:
        return "date_shape"
    if "[parameters]" in fl:
        return "param"
    return "other"


def _triage_stubs(requests, calc_lookup, resolve, *, param_resolver=None, known_tables=None):
    """Partition the needs-review stubs into IRREDUCIBLE keystones vs CASCADABLE dependents.

    The engine's own ``measure_refs`` cascade (see ``_measures_part``) already resolves a calc that
    fails ONLY because a calc it references has not been translated yet -- once the referent is a live
    measure, the dependent translates on a later pass. What the flat handoff never says is *which few
    calcs are the bases that unlock the many*, so migration effort can't be targeted. This re-attempts
    each stub with an OPTIMISTIC seed -- every known calc name/alias assumed already translated -- and
    splits:

      * translates now  -> ``cascadable`` (the native cascade auto-resolves it once its bases are
        authored, so it needs no direct authoring);
      * still fails     -> ``irreducible`` keystone (intrinsically outside the deterministic safe
        subset -> a human / second compiler must author its base DAX), grouped by rough ``shape`` so
        authoring can be batched by kind.

    Dimension-role calcs use the column translator, which has no ``measure_refs`` cascade, so a
    dimension stub that only fails on a cross-calc reference is (correctly) irreducible: the native
    cascade lifts measures, not calculated columns.

    Pure: emits NO DAX and NO model objects -- only names, roles, categories, and shape buckets.
    Returns ``{"irreducible": {shape: [{name, role, category}]}, "cascadable": [name],
    "summary": {"irreducible", "cascadable", "shapes"}}``.
    """
    # Optimistically assume every known calc (by caption AND internal alias -- both are calc_lookup
    # keys) is already a live measure, so a bare cross-calc reference resolves. Only the truthiness of
    # the re-translation is used; the emitted DAX is discarded.
    optimistic = {key: (key, "number") for key in (calc_lookup or {})}
    irreducible = {}
    cascadable = []
    for req in requests or []:
        formula = req.get("formula") or ""
        role = req.get("role")
        if role == "dimension":
            dax, _reason, _tables = translate_tableau_calc_to_column_dax(
                formula, resolve, known_tables=known_tables)
        else:
            dax, _reason, _tables = translate_tableau_calc_to_dax(
                formula, resolve, param_resolver=param_resolver,
                measure_refs=optimistic, known_tables=known_tables)
        if dax:
            cascadable.append(req.get("name"))
        else:
            irreducible.setdefault(_stub_shape(formula), []).append(
                {"name": req.get("name"), "role": role, "category": req.get("category")})
    return {
        "irreducible": irreducible,
        "cascadable": cascadable,
        "summary": {
            "irreducible": sum(len(v) for v in irreducible.values()),
            "cascadable": len(cascadable),
            "shapes": {shape: len(names) for shape, names in irreducible.items()},
        },
    }


def _unmigrated_dependency_index(*reports):
    """Build ``fields, name -> [{caption, name, role}]`` naming the referenced calcs that are
    THEMSELVES needs-review.

    Answers the question the handoff never did: *which calc actually failed*. A stub that fails only
    because a calc it references is unmigrated reports the DEPENDENCY's translator error as its own
    ``fallback_reason``, so a reader triaging the flat list is pointed at a measure with no such
    problem in it and the broken one is never named.

    Derived ENTIRELY from the already-computed report rows -- no re-translation and no resolver --
    which is deliberate: the sibling ``triage`` block reaches its cascadable/irreducible verdict by
    re-translating with the single global resolver, while the build uses a per-calc island-scoped
    one, so on a multi-datasource workbook triage can be wrong (measured: 0088's ``Select Metric``
    was called irreducible when it was a cascade). Deriving this from triage would inherit that.

    So the returned list asserts a FACT -- *these referenced calcs are also unmigrated* -- and
    deliberately NOT the prediction *"this would translate once they are fixed"*, which remains
    triage's job and is reported separately. The two genuinely disagree in one corpus case
    (0073's ``Difference`` references an unmigrated calc AND has its own irreducible problem);
    both statements are true, which is the argument for reporting the fact rather than a boolean.

    A reference is matched by caption or internal ``Calculation_*`` token, falling back to a
    normalized-formula join for a calc whose row carries no token (dimension-role rows have no
    ``source``). The formula join is dropped for any formula shared by two calcs, so an ambiguous
    match names nobody rather than the wrong one.
    """
    alias, by_formula, ambiguous, review = {}, {}, set(), {}

    def _key(v):
        return str(v or "").strip().strip("[]").lower()

    for rows, role in zip(reports, ("measure", "dimension")):
        for row in rows or []:
            name = row.get("measure") or row.get("column")
            if not name:
                continue
            src = row.get("source") or {}
            for a in (name, src.get("field_caption"), src.get("calc_instance_token")):
                k = _key(a)
                if k:
                    alias.setdefault(k, name)
            nf = " ".join(str(row.get("tableau_formula") or "").split()).lower()
            if nf:
                if nf in by_formula and by_formula[nf] != name:
                    ambiguous.add(nf)
                by_formula.setdefault(nf, name)
            if (row.get("status") or "stub") in _HANDOFF_REVIEW:
                review[name] = role
    for nf in ambiguous:
        by_formula.pop(nf, None)

    def _blocked_by(fields, this_name):
        out, seen = [], set()
        for f in fields or ():
            # ``unresolved`` is included alongside ``calc`` on purpose: a cross-island reference the
            # handoff's global resolver could not place lands there, and it is exactly the case
            # triage also gets wrong.
            if (f or {}).get("kind") not in ("calc", "unresolved"):
                continue
            caption = str(f.get("caption") or "")
            name = alias.get(_key(caption))
            if name is None:
                name = by_formula.get(
                    " ".join(str(f.get("references_formula") or "").split()).lower())
            if not name or name == this_name or name in seen or name not in review:
                continue
            seen.add(name)
            out.append({"caption": caption, "name": name, "role": review[name]})
        return out

    return _blocked_by


def translation_handoff_artifact(measure_report, calc_column_report, resolve, *, calc_lookup=None,
                                 param_resolver=None, known_tables=None):
    """Additive Tier-0 -> Tier-1 handoff manifest -- the deterministic engine's honest report of
    what it could and could NOT faithfully translate, plus a STRUCTURED request for each calc that
    fell back, so a second compiler can propose (and the oracle later verify) a faithful DAX.

    By design the deterministic tier owns only the provably-1:1 safe subset; the hard, varied tail
    (argmax/INCLUDE-EXCLUDE/nested LODs, regex, etc.) is handed off rather than force-fit into
    fragile bespoke DAX. This manifest is the interface for that handoff and the data behind the
    failover check-in the agent presents: *"N of M calcs translated faithfully; these X need
    review -- re-pass with the assisted (second) compiler?"* It is PURE -- it reads the
    already-computed per-calc report rows + the field resolver and emits **no DAX and no model
    objects** (so it can never bloat the model or introduce a fragile translation).

    Returns ``{"summary", "needs_review", "requests", "triage"}``:
      * ``summary`` -- counts: ``total`` / ``live`` (faithfully translated, deterministic or
        approved) / ``needs_review`` (stub or pending suggestion), with the per-status breakdown, an
        honest ``coverage_pct`` (``None`` when there are no calcs), and a ``categories`` map giving
        the Tier-1 router category counts across the needs-review calcs.
      * ``needs_review`` -- a concise ``[{name, role, fallback_reason, category, category_guidance,
        has_suggestion, blocked_by}]`` list for the check-in prompt. Guidance is repeated from
        ``requests`` so triage does not depend on which list a reader opens. ``blocked_by`` (see
        ``_unmigrated_dependency_index``) names the referenced calcs that are THEMSELVES
        needs-review, so the flat list a reader triages says *which calc actually failed* rather
        than attributing a dependency's translator error to this one.
      * ``requests`` -- one structured record per needs-review calc: ``{name, role, target_table,
        formula, fields[], fallback_reason, category, category_guidance, blocked_by,
        has_suggestion[, suggestion]}``. ``fields`` are the resolved field references (table/column/type), cross-calc
        references, and parameters; ``category``/``category_guidance`` are the deterministic router's
        stable Tier-1 classification (see ``translation_router.classify_fallback``) telling the second
        compiler what intent to supply and which DAX shape to aim for -- everything it needs to
        propose a translation at the right grain.
      * ``triage`` (see ``_triage_stubs``) -- the needs-review set split into ``irreducible``
        keystones (grouped by rough shape) that must be authored vs ``cascadable`` dependents the
        native ``measure_refs`` cascade resolves once those keystones exist, so effort targets only
        the few bases. ``param_resolver`` / ``known_tables`` (the same the build used) make the
        re-translation faithful; default ``None`` -> a conservative triage.
      * ``partial_fidelity`` -- calcs that translated but NOT at full fidelity, today the partially
        rebuilt parameter dispatchers (``translate_param_dispatcher_calc``). They are counted as
        translated and so never reach ``needs_review``; listing them here is what stops a repaired
        dispatcher's still-blank selections from disappearing from the report entirely. Empty for
        any build with no such calc.
    """
    buckets = {"translated": 0, "assisted_approved": 0, "assisted_suggested": 0, "stub": 0}
    category_counts = {}
    requests = []
    needs_review = []
    partial_fidelity = []
    _blocked_for = _unmigrated_dependency_index(measure_report, calc_column_report)

    def _consume(rows, role, target_of):
        for row in rows or []:
            status = row.get("status") or "stub"
            name = row.get("measure") or row.get("column")
            formula = row.get("tableau_formula")
            bucket = status.replace("-", "_")
            if bucket in buckets:
                buckets[bucket] += 1
            # A PARTIALLY rebuilt parameter dispatcher counts as translated (its live branches are
            # faithful DAX) and therefore never appears in ``needs_review`` -- so record it here or
            # the selections that still read blank become invisible the moment the repair lands.
            # This is the same "structurally valid, semantically absent" family the repair removes.
            part = row.get("dispatcher_partial")
            if isinstance(part, dict) and (part.get("blank") or part.get("dropped")):
                partial_fidelity.append({
                    "name": name,
                    "role": role,
                    "kind": "parameter_dispatcher",
                    "live_branches": list(part.get("live") or ()),
                    "blank_branches": list(part.get("blank") or ()),
                    "dropped_branches": list(part.get("dropped") or ()),
                })
            if status in _HANDOFF_REVIEW:
                has_suggestion = status == "assisted-suggested"
                resolved_fields = _handoff_fields(formula, resolve, calc_lookup)
                routed = classify_fallback(row.get("reason"), role=role,
                                           fields=resolved_fields, has_suggestion=has_suggestion)
                category_counts[routed["category"]] = category_counts.get(routed["category"], 0) + 1
                # WHICH calc actually failed. ``fallback_reason`` is the literal error the
                # translator raised, and for a cascade that error describes the DEPENDENCY, not
                # this calc -- e.g. a dispatcher referencing an unmigrated LOD reports "bare
                # row-level field [..] not valid in a measure" while containing no row-level field
                # at all. A reader triaging the flat list is then pointed at the wrong measure and
                # the broken one is never named. Measured on the 34-workbook corpus at 2.275.0:
                # 9 of the 13 entries carrying that reason were cascades, and NONE of the 13 named
                # a dependency, because no such key existed.
                blocked = _blocked_for(resolved_fields, name)
                req = {
                    "name": name,
                    "role": role,
                    "target_table": target_of(row),
                    "formula": formula,
                    "fields": resolved_fields,
                    "fallback_reason": row.get("reason"),
                    "has_suggestion": has_suggestion,
                    "category": routed["category"],
                    "category_guidance": routed["guidance"],
                    "blocked_by": blocked,
                }
                sugg = row.get("assisted_suggestion")
                if sugg:
                    req["suggestion"] = sugg
                requests.append(req)
                needs_review.append({"name": name, "role": role,
                                     "fallback_reason": row.get("reason"),
                                     "category": routed["category"],
                                     "category_guidance": routed["guidance"],
                                     "has_suggestion": has_suggestion,
                                     # repeated onto the FLAT list deliberately: that list is what
                                     # a reader triages, and it was the thing with no cascade
                                     # signal at all.
                                     "blocked_by": blocked})

    _consume(measure_report, "measure", lambda r: "_Measures")
    _consume(calc_column_report, "dimension", lambda r: r.get("table"))

    total = sum(buckets.values())
    live = buckets["translated"] + buckets["assisted_approved"]
    summary = {
        "total": total,
        "live": live,
        "needs_review": buckets["assisted_suggested"] + buckets["stub"],
        "translated": buckets["translated"],
        "assisted_approved": buckets["assisted_approved"],
        "assisted_suggested": buckets["assisted_suggested"],
        "stub": buckets["stub"],
        "coverage_pct": _coverage_pct(live, total),
        "categories": category_counts,
        # Additive: calcs that DID translate but not at full fidelity (today: partially rebuilt
        # parameter dispatchers). Counted separately from needs_review because the object is live
        # and useful -- it just does not answer for every input.
        "partial_fidelity": len(partial_fidelity),
        # Additive: how much of needs_review is waiting on ANOTHER unmigrated calc rather than on
        # its own reported error. Measured on the 34-workbook corpus at 2.291.0: 13 of 69
        # needs-review calcs, and 9 of the 11 entries carrying "bare row-level field [..]" --
        # leaving only 2 roots in that class, so ranking it by raw fallback_reason count measures
        # LEAVES, not work.
        #
        # The 9 is the count of entries with a NON-EMPTY blocked_by, which is what this counter
        # sums. Stated explicitly because a neighbouring predicate gives 8 -- _triage_stubs
        # independently calls 8 of those 11 "cascadable" -- and the two genuinely differ: triage
        # re-translates with the GLOBAL resolver while the build uses a per-calc island-scoped one,
        # so on a multi-datasource workbook it can call a real cascade irreducible. Both numbers are
        # true of different questions; an earlier revision of this comment carried the 8 by mistake,
        # so name the predicate rather than the number alone.
        "blocked_by_unmigrated_calc": sum(1 for n in needs_review if n.get("blocked_by")),
    }
    triage = _triage_stubs(requests, calc_lookup, resolve,
                           param_resolver=param_resolver, known_tables=known_tables)
    return {"summary": summary, "needs_review": needs_review, "requests": requests,
            "triage": triage, "partial_fidelity": partial_fidelity}


def _unique_source_name(base, taken_casefold):
    """``<base> (source)`` -- bumped to ``(source 2)``, ``(source 3)`` ... until its casefold is not
    already in ``taken_casefold`` -- so the disambiguated physical column name never itself
    introduces a fresh case-insensitive collision on the table."""
    cand = "%s (source)" % base
    if cand.casefold() not in taken_casefold:
        return cand
    n = 2
    while True:
        cand = "%s (source %d)" % (base, n)
        if cand.casefold() not in taken_casefold:
            return cand
        n += 1


def _plan_source_suffix_renames(descriptor, tables, dim_calcs, relationships):
    """Rename plan for physical columns that case-insensitively collide with a dimension calc that
    lands on the SAME table.

    Power BI's engine treats column names as case-INSENSITIVE, so a calculated field that is a
    case-only alias of a physical column -- the common Tableau "prettify a raw DB field" pattern,
    e.g. calc ``Director = [director]`` beside physical column ``director`` -- would declare two
    columns whose names collide on one table, and Power BI Desktop refuses to open the ``.pbip``
    ("Failed to add a deserialized Column object ... Item 'Director' already exists in the
    collection"). This plans a rename of the *physical* (source-backed) column's MODEL name to
    ``<name> (source)`` while its ``remote_name`` / ``local_name`` (the source header and the caption
    the resolver keys on) stay untouched -- so the calc keeps the report-facing name worksheets bind
    to, and the source column still loads its real header.

    The plan is applied to a DEEP COPY of the descriptor BEFORE the base table TMDL, the field
    resolver, and the calc DAX are emitted, so the emitted physical column, every generated DAX
    reference, and the report binder all agree from the start (no fragile post-emission string
    rewrite). Returns ``{(table_display, physical_model_name): new_model_name}`` -- EMPTY in the
    common no-collision case, so the caller skips the deep copy and the output is byte-identical.

    Scope: dimension calcs (the reported case; ``dim_calcs`` become calculated COLUMNS, which is
    where a column-vs-column name clash arises). A residual case-collision from any other path
    (physical-vs-physical, calc-vs-calc, a rerouted row-level measure) is caught LOUD by the
    openability self-check (:func:`openability_gate.check_model_openability`, now case-insensitive)
    rather than silently shipped -- fail-closed by design.
    """
    dim_calcs = list(dim_calcs or [])
    if not dim_calcs:
        return {}
    phys_by_table = {}   # table_display -> {model_name.casefold(): model_name}
    order = []           # table displays in emit order (order[0] is the anchor table)
    for rel in tables:
        cols = rel.get("columns") or []
        if not cols:
            continue
        disp = _table_display(rel)
        idx = phys_by_table.setdefault(disp, {})
        if disp not in order:
            order.append(disp)
        for c in cols:
            mn = c.get("model_name")
            if mn:
                idx.setdefault(mn.casefold(), mn)
    if not order:
        return {}
    # Cheap pre-filter: a collision is possible only when a dim-calc NAME casefold-matches some
    # physical column model_name. If none do (the overwhelming common case) skip ALL translation.
    all_phys_cf = set()
    for idx in phys_by_table.values():
        all_phys_cf |= set(idx.keys())
    if not any((c.get("name") or "").casefold() in all_phys_cf for c in dim_calcs):
        return {}

    anchor = order[0]
    rels = list(relationships if relationships is not None
                else (descriptor.get("relationships") or []))
    probe = build_m_field_resolver(descriptor)
    known = set(order)
    # Sibling cascade (shared with _calc_columns_part) so a candidate calc that references another
    # calc still resolves to a single home table; un-scoped resolver (lambda _c: probe).
    col_refs = _build_column_refs(dim_calcs, lambda _c: probe, known, relationships=rels)

    calc_cf_by_table = {}   # home -> {calc_name.casefold()} (for a collision-free (source) suffix)
    homes = []              # (calc_name, home_table)
    for calc in dim_calcs:
        name = calc.get("name") or ""
        if not name:
            continue
        try:
            _dax, _reason, tables_used = translate_tableau_calc_to_column_dax(
                calc.get("formula", "") or "", probe, column_refs=col_refs, relationships=rels)
        except Exception:
            tables_used = set()
        # Home table follows _calc_columns_part: a single resolved table, else the anchor table.
        home = next(iter(tables_used)) if len(tables_used) == 1 else anchor
        homes.append((name, home))
        calc_cf_by_table.setdefault(home, set()).add(name.casefold())

    plan = {}
    for name, home in homes:
        idx = phys_by_table.get(home)
        if not idx:
            continue
        phys_mn = idx.get(name.casefold())
        if phys_mn is None or (home, phys_mn) in plan:
            continue
        # Collision: a physical column on ``home`` casefold-matches the calc name that will be
        # injected there. Rename the physical column; the calc keeps its report-facing name.
        taken = set(idx.keys()) | calc_cf_by_table.get(home, set())
        new = _unique_source_name(phys_mn, taken)
        plan[(home, phys_mn)] = new
        idx[new.casefold()] = new   # reserve so a second rename on this table stays unique
    return plan


def _apply_source_suffix_renames(descriptor, plan):
    """Apply a :func:`_plan_source_suffix_renames` plan onto ``descriptor`` (mutated in place; the
    caller passes a deep copy). Only the physical column's ``model_name`` changes -- ``remote_name``
    / ``local_name`` are untouched, so the emitted ``sourceColumn`` still binds the real source
    header and a ``[caption]`` reference still resolves (now to the renamed model column)."""
    for rel in descriptor.get("relations", []):
        if rel.get("kind") not in ("table", "custom_sql"):
            continue
        disp = _table_display(rel)
        for c in rel.get("columns") or []:
            new = plan.get((disp, c.get("model_name")))
            if new:
                c["model_name"] = new
    # Follow the rename onto the descriptor's own relationship endpoints so a renamed physical join
    # key keeps its join pointing at the real key (see _rename_relationship_endpoints). Safe on the
    # deep copy the caller owns; a no-op when the descriptor carries no relationships.
    if descriptor.get("relationships"):
        descriptor["relationships"] = _rename_relationship_endpoints(
            descriptor["relationships"], plan)


def _rename_relationship_endpoints(rels, plan):
    """Return a copy of ``rels`` with any endpoint whose ``(table, column)`` matches a
    :func:`_plan_source_suffix_renames` plan key rewritten to the renamed model column.

    Part A renames a physical column that case-collides with a dimension calc to ``<name> (source)``.
    When that physical column is ALSO a relationship join key, the relationship's stored endpoint
    still names the OLD column; because Power BI resolves an endpoint by column name
    case-INSENSITIVELY, leaving the old name would silently re-bind the join to the case-colliding
    calc that triggered the rename (a value-identical alias is harmless, but a calc that reshapes the
    key would quietly change join results). Rewriting the endpoint the SAME way makes the rename
    atomic -- exactly how Power BI Desktop rewrites every reference when a column is renamed.

    Pure: never mutates the input dicts (returns new dicts), mirroring the rename-follows-endpoint
    precedent in :func:`connection_to_m.combine_descriptors`. Returns the list unchanged (shallow
    copied) when ``plan`` is empty -- the common no-collision case."""
    if not plan:
        return list(rels or [])
    out = []
    for r in (rels or []):
        r2 = dict(r)
        fr = plan.get((r.get("from_table"), r.get("from_col")))
        if fr:
            r2["from_col"] = fr
        to = plan.get((r.get("to_table"), r.get("to_col")))
        if to:
            r2["to_col"] = to
        out.append(r2)
    return out


def assemble_import_model(descriptor, *, model_name, calcs=None, dim_calcs=None,
                          relationships=None,
                          hierarchies=None, display_folders=None, rls_roles=None,
                          date_table=True, mark_as_date=True, flatfile_path=None,
                          calc_lookup=None, approved_calc_dax=None, date_range=None,
                          parameters=None, table_calc_usages=None, calc_outer_aggs=None,
                          scatter_keys=None, storage_decision=None,
                          colour_palettes=None, semantic_colours=False, date_usage=None,
                          date_usage_by_island=None, row_count_tables=None,
                          synthetic_refs=None, month_trunc_cols=None):
    """Assemble the Import/DirectQuery semantic model definition for a parsed descriptor.

    Returns ``{"parts": {path: text}, "report": {...}}``. Raises ``ValueError`` if the
    storage-mode policy says this datasource must use the land-to-Delta fallback instead.

    ``calcs`` are the MEASURE-role calculated fields (rendered into ``_Measures``); ``dim_calcs``
    are the DIMENSION/row-level calculated fields, translated via column mode into DAX calculated
    columns on their resolved home table (see ``_calc_columns_part``). Both default to ``None``;
    with no ``dim_calcs`` the table parts are byte-for-byte unchanged and the additive
    ``calc_columns`` / ``calc_column_coverage`` report keys are simply empty.

    The optional ``hierarchies`` / ``display_folders`` / ``rls_roles`` arguments carry
    RESOLVED model objects (see ``tmdl_generate.resolve_model_objects``):
    ``display_folders`` is ``{table: {member: folder}}``, ``hierarchies`` is
    ``{table: [hierarchy, ...]}``, and ``rls_roles`` is a list of role descriptors. They
    default to ``None`` so existing callers get byte-for-byte identical output.

    ``flatfile_path`` overrides the workbook/CSV path emitted into a flat-file (Excel/CSV)
    Import partition. The path parsed from a ``.tds`` is relative to the workbook and not
    portable; a deploying caller passes the ABSOLUTE path of the data file it has staged so the
    emitted ``File.Contents(...)`` resolves. Ignored for non-flat-file datasources.

    Table **relationships** are auto-wired: when ``relationships is None`` the joins ``parse_tds``
    inferred from the ``.tds`` ``<object-graph><relationships>`` (already resolved to emitted model
    columns, on ``descriptor["relationships"]``) are emitted as TMDL. Pass an explicit list --
    including ``[]`` -- to take full control and skip the auto-wiring (so ``[]`` emits none).

    ``parameters`` (from ``parse_parameters``) wires Tableau parameter behaviour into native Power
    BI objects: a **field-swap** calc (``CASE [Parameters].[X] WHEN .. THEN [FieldA] ..``) becomes a
    **field-parameter** table (the calc is *consumed* -- not also emitted as a measure/column); a
    **value/what-if** parameter referenced as a scalar (``[Sales] * [Parameters].[Rate]``) becomes a
    disconnected what-if table + ``SELECTEDVALUE`` measure that the calc translator inlines. It
    defaults to ``None``; with no parameters and no detectable swaps the output (and the report) is
    byte-for-byte identical, and the additive ``field_parameters`` / ``value_parameters`` report keys
    are simply empty.
    """
    if flatfile_path is not None:
        descriptor = {**descriptor, "flatfile_path": flatfile_path}
    else:
        descriptor = dict(descriptor)  # own the dict so header reconciliation can't leak to caller
    # Reconcile flat-file source column names against the ACTUAL headers in the landed data, so the
    # emitted M types a column that physically exists (Tableau can alias a column to a name absent
    # from the Excel/CSV header row -> "column ... wasn't found" at load). No-op for live/DB sources
    # or when the file can't be read; see connection_to_m.reconcile_flatfile_headers.
    header_reconcile = reconcile_flatfile_headers(descriptor)
    decision = select_storage_mode(descriptor, storage_decision=storage_decision)
    if decision["mode"] is None:
        raise ValueError(
            f"datasource '{descriptor.get('datasource_name')}' requires the "
            f"{decision.get('fallback', FALLBACK_NEEDS_DECISION)} path "
            f"({decision['rationale']}); rebuild direct-to-source as Import, or opt into "
            f"DirectLake via assemble_directlake_model after landing data as Delta."
        )
    mode = decision["mode"]
    tables = [r for r in descriptor.get("relations", []) if r["kind"] in ("table", "custom_sql")]

    # Case-insensitive column-name reconciliation. Power BI treats a table's column names as
    # case-INSENSITIVE, so a calculated field that is a case-only alias of a physical column (calc
    # ``Director = [director]`` beside physical ``director``) would declare two columns that collide
    # on one table and make the ``.pbip`` refuse to open. Rename the physical column's MODEL name to
    # ``<name> (source)`` (its source header untouched, so data still loads) BEFORE the table TMDL,
    # the field resolver, and the calc DAX are emitted, so every reference agrees from the start.
    # Inert (no deep copy, byte-identical output) in the common no-collision case; the openability
    # self-check is the case-insensitive backstop for any residual collision (see
    # _plan_source_suffix_renames).
    _source_renames = _plan_source_suffix_renames(descriptor, tables, dim_calcs, relationships)
    if _source_renames:
        descriptor = copy.deepcopy(descriptor)
        _apply_source_suffix_renames(descriptor, _source_renames)
        tables = [r for r in descriptor.get("relations", []) if r["kind"] in ("table", "custom_sql")]
        # Explicit-arg path: all_rels reads the ``relationships`` local (not the descriptor), so
        # follow the rename onto it too. The estate path (relationships is None) already reads the
        # rewritten descriptor["relationships"] that _apply_source_suffix_renames produced above.
        if relationships is not None:
            relationships = _rename_relationship_endpoints(relationships, _source_renames)

    parts = {}
    table_names = []
    skipped = []
    stubbed_partitions = []
    for rel in tables:
        tmdl = emit_table_tmdl_m(rel, descriptor, mode)
        if tmdl is None:
            skipped.append(_table_display(rel))
            continue
        disp = _table_display(rel)
        table_names.append(disp)
        parts[f"definition/tables/{disp}.tmdl"] = tmdl
        # #137: hand the calendar-span gate the EMITTED artifact's own verdict. ``tmdl`` is the
        # text that actually ships, so "did this table emit the scaffold partition" is answered by
        # inspection rather than by a flag nothing sets. Stamped in place on ``rel``: ``tables`` is
        # the same list object passed to ``_build_date_dimensions`` below, so the stamp is visible
        # to ``_stub_backed_tables`` without threading a new parameter through the date builder.
        # Deliberately NOT keyed on ``stub_reason``, which is strictly broader -- see
        # ``emitted_partition_is_stub``.
        if emitted_partition_is_stub(tmdl):
            rel["stub_partition"] = True
        # Fail LOUD: a partition that emitted a needs-manual-completion scaffold (e.g. an
        # unverified-connector custom SQL) is recorded here so it surfaces in the report instead
        # of silently passing the build and only failing at deploy. The original SQL is carried so
        # a reviewer can complete the M by hand.
        stub_reason = m_partition_review_reason(rel, descriptor, mode)
        if stub_reason:
            entry = {"table": disp, "kind": "m_partition", "reason": stub_reason}
            if rel.get("kind") == "custom_sql" and rel.get("sql"):
                entry["sql"] = rel["sql"]
            stubbed_partitions.append(entry)

    if not table_names:
        raise ValueError(
            f"no table produced columns for '{descriptor.get('datasource_name')}'; "
            f"it needs a storage decision (rebuild direct-to-source as Import, or opt into "
            f"land-to-Delta + DirectLake)."
        )

    resolve = build_m_field_resolver(descriptor)
    tables_by_source = {}
    for relation in tables:
        tables_by_source.setdefault(relation.get("source_datasource"), set()).add(_table_display(relation))

    # Island-scoped resolver factory (multi-datasource workbook consolidation). In a CONSOLIDATED
    # workbook the same field caption can map to DIFFERENT physical tables across datasource islands,
    # so the pooled ``resolve`` returns None for a caption that is unambiguous only WITHIN its own
    # island. ``_raw_scoped_resolver(ds)`` (memoized) restricts resolution to the island whose
    # datasource caption is ``ds`` -- and, per ``build_m_field_resolver``, still falls back to the
    # full table set on a scoped miss, so a scoped resolver is a strict SUPERSET of ``resolve``: it
    # can only disambiguate a cross-island collision, never regress a caption that already resolved.
    # ``ds`` None -> None -> callers use the pooled ``resolve``; a single/un-combined descriptor has
    # no ``source_datasource`` relations, so the scope collapses to None and the result is the exact
    # full-descriptor behavior (byte-for-byte unchanged).
    _scoped_cache = {}
    def _raw_scoped_resolver(ds):
        if not ds:
            return None
        if ds not in _scoped_cache:
            _scoped_cache[ds] = build_m_field_resolver(descriptor, datasource=ds)
        return _scoped_cache[ds]

    # Build the shared Date dimension FIRST: its active-relationship map lets a date-attribute
    # dimension calc (e.g. YEAR([Order Date])) bind to a Date-table column via RELATED instead of
    # recomputing it inline (see _calc_columns_part). It is emitted before _Measures so the final
    # table order stays [data tables..., Date, _Measures] exactly as before.
    all_rels = list(relationships if relationships is not None
                    else (descriptor.get("relationships") or []))
    date_report = {"generated": False, "reason": "date_table disabled"}
    date_name = None
    date_table_names = []
    active_date_cols = set()
    if date_table:
        _date_built, date_rels, date_report = _build_date_dimensions(
            tables, table_names, all_rels, mark_as_date=mark_as_date, mode=mode,
            date_range=date_range, date_usage=date_usage,
            date_usage_by_island=date_usage_by_island)
        for _dn, _dp in _date_built:
            parts[f"definition/tables/{_dn}.tmdl"] = _dp
            table_names.append(_dn)
        if _date_built:
            # ``date_name`` stays the FIRST calendar for every downstream consumer that assumes a
            # single one (date-hierarchy wiring, the model manifest). With one island -- every
            # single-datasource workbook -- that is the only calendar, exactly as before.
            date_name = _date_built[0][0]
            # ...but the CONFORMED-HUB set must name EVERY calendar (see the conformed_hubs
            # assignment below). A calendar is a degenerate hub whether or not it happens to be the
            # first one built, and any hub left un-excluded manufactures spurious co-occurrence
            # paths that force a false-ambiguity stub in _unique_countd_path.
            date_table_names = [n for n, _ in _date_built]
            _dk_blocks = date_key_columns(tables, date_rels, date_report, mode=mode)
            for _disp, _block in _dk_blocks.items():
                _path = f"definition/tables/{_disp}.tmdl"
                if _path in parts:
                    parts[_path] = T.enrich_table_tmdl(parts[_path], calc_columns=_block)
            all_rels = all_rels + date_rels
            active_date_cols = {(r["from_table"], r.get("source_date_col") or r["from_col"])
                                for r in date_rels if r.get("is_active")}
        else:
            date_name = None

    # Bidirectional cross-filtering must be demoted wherever it would give Power BI two filter paths,
    # and that can only be judged HERE -- the generated Date dimension is the usual culprit and does
    # not exist until the block above has run. Measured: 23 bidirectional physical joins loaded fine
    # in isolation, then Desktop refused the whole project with *"There are ambiguous paths between
    # 'Contact' and 'Date'"*, because Date reaches Contact via both
    # Date->ServiceDelivery->ProgramEngagement->Contact and Date->Goal->CasePlan->Contact.
    all_rels, _amb_warnings = _guard_bidirectional_ambiguity(all_rels)

    # ----- Parameter wiring (field swaps -> field parameters; value params -> what-if tables) -----
    # Build the swap/param model objects BEFORE translating calcs so a consumed swap is excluded
    # from measure/column emission and a value-param reference can be inlined by the translator.
    # Every name is reserved up front (data + Date tables and their columns, field-param tables,
    # measure-calc + dim-calc names) so emitted objects never collide. With no parameters and no
    # detectable swaps this whole block is inert: consumed is empty and param_resolver is None, so
    # the calc/measure output below is byte-for-byte identical to the no-parameter path.
    # ``calcs``/``dim_calcs`` are rewritten (not just the merged ``all_calcs``) because measure and
    # column emission read those lists DIRECTLY -- rewriting only the merged copy left the alias
    # visible to the flag pipelines and invisible to ``_measures_part``, so the calc still stubbed.
    calcs = _apply_relationship_column_aliases(
        calcs, (descriptor or {}).get("column_aliases"))
    dim_calcs = _apply_relationship_column_aliases(
        dim_calcs, (descriptor or {}).get("column_aliases"))
    all_calcs = list(calcs or []) + list(dim_calcs or [])
    measure_names = [c.get("name") for c in (calcs or []) if c.get("name")]
    # Home table for each CALCULATED COLUMN this build will emit, so a swap branch can bind to one.
    # The swap is built before the calcs are translated (see the note above -- names must be reserved
    # first), so ``resolve`` knows only the PHYSICAL columns here and a branch naming a calc column
    # was dropped fail-closed, silently shortening the selector. Measured on an ATTI/ATTR dashboard
    # whose ``Choose Date`` swap is Daily / Weekly / Monthly: the Daily and Monthly branches are
    # physical columns and resolved, while ``Complete Date (Week numbers)`` is a calculated column (a
    # Tableau week date-bin), so the reader's date selector offered only two of its three options.
    #
    # The home follows the same rule the column emitter uses -- the single table the calc's own field
    # references resolve to -- read here from the formula rather than from the not-yet-built
    # ``column_refs`` map. A calc whose references span several tables (or none) is omitted rather
    # than guessed: a NAMEOF pointing at the wrong table is worse than a dropped branch.
    calc_column_homes = {}
    _field_ref_re = re.compile(r"\[([^\[\]]+)\]")
    _cch_changed = True
    while _cch_changed:
        _cch_changed = False
        for _dc in (dim_calcs or []):
            _nm = (_dc.get("name") or "").strip()
            if not _nm or _nm in calc_column_homes:
                continue
            _tables = set()
            for _ref in _field_ref_re.findall(_dc.get("formula", "") or ""):
                try:
                    _hit = resolve(_ref) if resolve else None
                except Exception:
                    _hit = None
                if _hit:
                    _tables.add(_hit[0])
                else:
                    _prev = calc_column_homes.get(_ref) or calc_column_homes.get(_ref.strip().lower())
                    if _prev is not None:
                        _tables.add(_prev[0] if isinstance(_prev, tuple) else _prev)
            if len(_tables) == 1:
                _home_t = next(iter(_tables))
                calc_column_homes[_nm] = (_home_t, _nm)
                _tid = (_dc.get("internal_name") or "").strip().strip("[]").strip()
                if _tid and _tid not in calc_column_homes:
                    calc_column_homes[_tid] = (_home_t, _nm)
                _cch_changed = True
    measure_aliases = {}
    for _mc in (calcs or []):
        _mname = (_mc.get("name") or _mc.get("caption") or "").strip()
        _min = (_mc.get("internal_name") or "").strip().strip("[]").strip()
        if _mname and _min:
            measure_aliases[_min.lower()] = _mname
    field_locator = field_locator_from_resolver(
        resolve, measure_names=measure_names, calc_column_homes=calc_column_homes,
        measure_aliases=measure_aliases)
    # Island-scoped locator for field swaps -- the field-parameter peer of the ``resolve_for`` the
    # measure and calculated-column paths already use. In a CONSOLIDATED workbook a swap branch's
    # caption (e.g. ``Program Name``) is exposed by several island copies of the same physical table,
    # so the pooled ``resolve`` fails closed on the collision, every branch is dropped, and the swap
    # silently degrades to an untranslatable calc (a BLANK() column -> a blank visual). Scoping to the
    # calc's home island resolves it exactly as the island's own author meant. ``_raw_scoped_resolver``
    # returns None for an untagged calc / un-combined descriptor, so this is inert on the single-
    # datasource path and ``emit_field_parameters`` falls back to the pooled locator.
    _swap_locator_cache = {}
    def _swap_locator_for(calc):
        ds = (calc or {}).get("datasource")
        if not ds:
            return None
        if ds not in _swap_locator_cache:
            r = _raw_scoped_resolver(ds)
            _swap_locator_cache[ds] = (
                field_locator_from_resolver(r, measure_names=measure_names,
                                            calc_column_homes=calc_column_homes,
                                            measure_aliases=measure_aliases)
                if r is not None else None)
        return _swap_locator_cache[ds]

    parameter_index = {
        key.strip().strip("[]").strip().lower(): p
        for attr in ("caption", "internal_name")
        for p in (parameters or [])
        if (key := p.get(attr))
    }

    def _has_non_sum_aggregation(calc, swap):
        agg = (calc_outer_aggs or {}).get(_calc_id_key(calc)) \
            or (calc_outer_aggs or {}).get((calc.get("name") or "").strip().lower())
        return agg in {"AVG", "MIN", "MAX", "MEDIAN", "COUNT"} and \
            swap["controller"].lower() in parameter_index

    fp = emit_field_parameters(
        all_calcs, field_locator=field_locator,
        used_names={n.lower() for n in table_names} | {"_measures"},
        label_aliases_by_controller={k: p.get("aliases") or {} for k, p in parameter_index.items()},
        defaults_by_controller={k: p.get("default") for k, p in parameter_index.items()},
        types_by_controller={k: p.get("datatype") for k, p in parameter_index.items()},
        field_locator_for=_swap_locator_for,
        use_scalar_aggregate=_has_non_sum_aggregation,
        parameters=parameters)
    consumed = fp["consumed"]
    consumed_lower = {c.lower() for c in consumed}

    reserved = {n.lower() for n in table_names} | {"_measures"}
    reserved |= {t.lower() for t in fp["table_names"]}
    reserved |= {(m.get("name") or "").lower() for m in (fp.get("measures") or [])}
    for rel in tables:
        for col in rel.get("columns") or []:
            mn = (col.get("model_name") or "").lower()
            if mn:
                reserved.add(mn)
    for c in all_calcs:
        nm = (c.get("name") or "").lower()
        if nm:
            reserved.add(nm)
    non_consumed = [c for c in all_calcs if (c.get("name") or "").lower() not in consumed_lower]
    vp = emit_value_parameters(parameters or [], calcs=non_consumed, reserved_names=reserved,
                               date_cols={(_table_display(rel), c["model_name"])
                                          for rel in tables
                                          for c in (rel.get("columns") or [])
                                          if c.get("tmdl_type") == "dateTime"
                                          and _table_display(rel)},
                               field_locator=field_locator)
    param_resolver = vp["param_resolver"] if vp["table_names"] else None

    # Parameter-driven positional date-band -> a faithful keep-flag measure (1 keep / BLANK drop)
    # + a filter_bindings manifest entry the report layer applies as a visual-level "== 1" filter.
    # Recognized over the FULL calc set (the band case + its inner LAST() calc may be split across
    # the measure/dimension lists); fail-closed, so with no such pattern this is inert.
    flag_measures, filter_bindings = build_date_window_flags(
        all_calcs, parameters or [], vp.get("consumed_params") or [],
        date_name=date_name, active_date_cols=active_date_cols, reserved_names=reserved)
    # General parameter-range boolean filter -> keep-flag measure + binding (the peer of the
    # positional date-window pipeline for a plain ``[Parameters].[A] <= [col] and ...`` predicate used
    # as a member='true' filter). Recognized only when the column translator (param inlined) yields a
    # pure BOOLEAN over one table; fail-closed, so with no such calc this is inert. Reuses the SAME
    # reserved-name set + already-consumed band flag names so no measure name or source calc collides.
    _band_flag_sources = set()
    for _fm in flag_measures:
        for _k in (_fm.get("source_calc_name"), _fm.get("source_calc_id")):
            if _k:
                _band_flag_sources.add(_k)
    _flag_col_refs = _build_column_refs(
        dim_calcs, _anchoring_rc(lambda c: _raw_scoped_resolver((c or {}).get("datasource")) or resolve),
        set(table_names), consumed_lower=consumed_lower, relationships=all_rels,
        seed=synthetic_refs)
    _flag_inline_calcs = {}
    for _dc in (dim_calcs or []):
        _df = (_dc.get("formula") or "").strip()
        if not _df:
            continue
        _dnm = (_dc.get("name") or "").strip().lower()
        if _dnm:
            _flag_inline_calcs[_dnm] = _df
        _dtid = (_dc.get("internal_name") or "").strip().strip("[]").strip().lower()
        if _dtid and _dtid not in _flag_inline_calcs:
            _flag_inline_calcs[_dtid] = _df
    param_text_row_exprs = []
    _pred_flags, _pred_bindings = _param_predicate_flags(
        all_calcs, resolve, param_resolver, known_tables=set(table_names),
        reserved_names=reserved | {(fm.get("measure") or "").lower() for fm in flag_measures},
        skip_lower=_band_flag_sources, resolve_for=_raw_scoped_resolver,
        island_tables=tables_by_source if descriptor.get("table_map") else None,
        column_refs=_flag_col_refs, inline_calcs=_flag_inline_calcs,
        relationships=all_rels, text_row_exprs_out=param_text_row_exprs)
    flag_measures.extend(_pred_flags)
    for _tok, _spec in _pred_bindings.items():
        filter_bindings.setdefault(_tok, _spec)
    # AGGREGATE parameter boolean filter -> keep-flag measure + binding (the peer of the row-level
    # pipeline above for e.g. ``IF SUM([Sales]) > [Parameters].[X] THEN TRUE ...`` used as a
    # member='true' filter). Runs LAST and skips every calc the two earlier pipelines consumed, and
    # additionally refuses any calc the column translator can render as a boolean -- so the row-level
    # and aggregate paths are disjoint by construction rather than by ordering luck.
    _row_flag_sources = set(_band_flag_sources)
    for _fm in _pred_flags:
        for _k in (_fm.get("source_calc_name"), _fm.get("source_calc_id")):
            if _k:
                _row_flag_sources.add(_k)
    _agg_flags, _agg_bindings = _aggregate_predicate_flags(
        all_calcs, resolve, param_resolver, known_tables=set(table_names),
        reserved_names=reserved | {(fm.get("measure") or "").lower() for fm in flag_measures},
        skip_lower=_row_flag_sources, resolve_for=_raw_scoped_resolver)
    flag_measures.extend(_agg_flags)
    for _tok, _spec in _agg_bindings.items():
        filter_bindings.setdefault(_tok, _spec)
    _sel_skip = set(_row_flag_sources)
    for _fm in _agg_flags:
        for _k in (_fm.get("source_calc_name"), _fm.get("source_calc_id")):
            if _k:
                _sel_skip.add(_k)
    _sel_flags, _sel_bindings = _param_sheet_selector_flags(
        all_calcs, param_resolver,
        reserved_names=reserved | {(fm.get("measure") or "").lower() for fm in flag_measures},
        skip_lower=_sel_skip)
    flag_measures.extend(_sel_flags)
    for _tok, _spec in _sel_bindings.items():
        filter_bindings.setdefault(_tok, _spec)
    flag_source_names = set()
    for _fm in flag_measures:
        for _k in (_fm.get("source_calc_name"), _fm.get("source_calc_id")):
            if _k:
                flag_source_names.add(_k)

    # Pre-router (additive, fail-closed): Tableau assigns a calc's role by OUTPUT type, so a purely
    # row-level numeric calc (e.g. INT([Dates] % 10000 / 100)) is labelled a *measure* and would be
    # sent to measure mode below, where its bare row-level field reference correctly stubs. Its
    # faithful form is a DAX calculated column, so reclassify those onto the column path -- but ONLY
    # the ones the column translator can actually render (a stub is never merely relocated). This
    # touches only the two calc lists; all_calcs/reserved/params above are computed from the unchanged
    # union, so with nothing to move the output is byte-for-byte identical. A calc that already has a
    # designated MEASURE landing -- a human-approved / second-compiler ``approved_calc_dax`` entry --
    # is left on the measure path to receive it (that opt-in tier owns the measure-vs-column choice).
    _measure_landed = {(k or "").strip().lower() for k in (approved_calc_dax or {})}
    # A row-level CONSTANT calc translates as a measure perfectly well -- and is wrong. Tableau
    # evaluates a row-level calc once PER ROW and then aggregates it on the shelf, so
    # ``SUM([Number of Records])`` (formula ``1``) is the row count; a DAX ``measure = 1`` evaluates
    # once and returns 1, discarding the row multiplicity entirely. Because it never STUBS, the
    # row-level pre-router below cannot see it -- its gate is "the measure translator failed" -- so
    # constants are routed here explicitly. As a calculated column of ``k`` with ``summarizeBy:
    # sum`` every Tableau aggregation lands exactly: SUM -> n*k, AVG/MIN/MAX -> k, CNT -> n.
    #
    # Deliberately keyed on the FORMULA, never the name. There already was a name-gated reroute
    # (``Number of Records`` / ``Count of <Table>``) inside ``_split_calcs_by_role``, but it runs
    # only when calcs were AUTO-EXTRACTED -- so the workbook path, which passes ``calcs=``
    # explicitly, missed it entirely and shipped ``measure = 1`` in 5 of 29 corpus models with 7
    # visuals projecting it. A user is free to rename the stock field (measured: ``1 (Intake)``),
    # and a hand-written ``1`` calc is the same thing, so the name carries no information the
    # formula does not. LITERALS ONLY: a parameter-referencing scalar must stay a measure, since a
    # calculated column is baked at refresh and would freeze against the what-if slicer.
    _const_moved = [c for c in (calcs or []) if _is_row_level_constant_calc(c)
                    and (c.get("name") or "").strip().lower() not in
                    (set(consumed) | flag_source_names | _measure_landed)]
    if _const_moved:
        _cm_ids = {id(c) for c in _const_moved}
        calcs = [c for c in calcs if id(c) not in _cm_ids]
        dim_calcs = list(dim_calcs or []) + _const_moved
    calcs, dim_calcs, _rerouted_row_level = _reroute_row_level_measure_calcs(
        calcs, dim_calcs, resolve, known_tables=set(table_names),
        param_resolver=param_resolver,
        skip_names=(set(consumed) | flag_source_names | _measure_landed),
        resolve_for=_raw_scoped_resolver, relationships=all_rels)

    # Row-level (dimension) calcs become DAX calculated columns via column mode, injected onto
    # their resolved home table (constants / honest stubs default to the first data table). This
    # is additive: with no dim_calcs the table parts are byte-for-byte unchanged. A date-attribute
    # calc over the ACTIVE date binds to the Date dimension instead (RELATED). A dimension-swap calc
    # already consumed as a field parameter is skipped here. Measures are handled separately below;
    # each calc is emitted through exactly one mode (the pre-router above has already decided which).
    _const_param_resolver = build_parameter_constant_resolver(parameters)
    _dim_consumed = (set(consumed) | flag_source_names) if flag_source_names else set(consumed)
    _existing_cols_by_table = {
        _table_display(r): {c.get("model_name") for c in (r.get("columns") or []) if c.get("model_name")}
        for r in tables if _table_display(r)
    }
    _fixed_ref_cols_by_table, _fixed_seed_refs, _fixed_scoped_seed, _fixed_nullable = (
        _dim_referenced_fixed_columns(
            calcs, dim_calcs, resolve, known_tables=set(table_names),
            relationships=all_rels, resolve_for=_raw_scoped_resolver,
            param_resolver=_const_param_resolver, synthetic_refs=synthetic_refs,
            existing_cols_by_table=_existing_cols_by_table)
    )
    _combined_seed = dict(synthetic_refs or {})
    for _fk, _fv in _fixed_seed_refs.items():
        _combined_seed.setdefault(_fk, _fv)

    _used_table_files = (
        {p.split("/")[-1] for p in parts if p.startswith("definition/tables/")}
        | {fn for fn, _ in (fp.get("parts") or [])}
        | {fn for fn, _ in (vp.get("parts") or [])}
    )
    pbuckets = _emit_param_bucket_dimensions(
        dim_calcs, resolve, param_resolver,
        known_tables=set(table_names),
        used_table_names=set(table_names) | set(fp["table_names"]) | set(vp["table_names"]),
        consumed_lower=_dim_consumed,
        relationships=all_rels, resolve_for=_raw_scoped_resolver,
        const_param_resolver=_const_param_resolver,
        synthetic_refs=_combined_seed,
        scoped_seed=_fixed_scoped_seed,
        used_filenames=_used_table_files)
    if pbuckets["consumed"]:
        _dim_consumed = _dim_consumed | pbuckets["consumed"]

    _inline_measure_calcs = {}
    for _mc in (calcs or []):
        _mf = (_mc.get("formula") or "").strip()
        if not _mf:
            continue
        _mnm = (_mc.get("name") or "").strip().lower()
        if _mnm:
            _inline_measure_calcs[_mnm] = _mf
        _mtid = (_mc.get("internal_name") or "").strip().strip("[]").strip().lower()
        if _mtid and _mtid not in _inline_measure_calcs:
            _inline_measure_calcs[_mtid] = _mf

    calc_columns_by_table, calc_column_report, calc_col_refs = _calc_columns_part(
        dim_calcs, resolve, anchor_table=table_names[0],
        date_table=date_name, active_date_cols=active_date_cols,
        approved_calc_dax=approved_calc_dax, known_tables=set(table_names),
        resolve_for=_raw_scoped_resolver, relationships=all_rels,
        param_resolver=_const_param_resolver,
        synthetic_refs=_combined_seed,
        scoped_seed=_fixed_scoped_seed,
        nullable_seed_cols=_fixed_nullable,
        consumed=_dim_consumed if _dim_consumed else consumed,
        inline_measure_calcs=_inline_measure_calcs)
    for _ftbl, _fblk in _fixed_ref_cols_by_table.items():
        calc_columns_by_table[_ftbl] = _fblk + calc_columns_by_table.get(_ftbl, "")
    if pbuckets["report_rows"]:
        calc_column_report.extend(pbuckets["report_rows"])
    nullable_calc_columns = {
        (row.get("table"), row.get("column"))
        for row in calc_column_report
        if row.get("status") == "translated" and row.get("table") and row.get("column")
        and _dax_if_has_no_else(row.get("dax"))
    }
    # FIX C -- keep the INLINE-sentinel foundation entries OUT of the measure-side resolver. A
    # row-invariant foundation calc (``_INLINE_REF_SENTINEL`` first slot) is meaningful only to the
    # column translator's ``_row_field`` (which splices its body at row level). The measure resolvers
    # below (``measure_resolve`` / ``_measure_scoped_resolver``) unpack a resolved ref as
    # ``(table, col, type)``; a sentinel entry would mis-unpack -- and a measure that references the
    # foundation (e.g. ``SUM([Today])``) must stay an honest stub, exactly as it does today. Filtering
    # here (before either resolver closes over ``calc_col_refs``) guarantees byte-identical measure
    # output: the foundation was never in the physical ``resolve``, so a measure ref returned ``None``
    # (stub) before, and still returns ``None`` after.
    if calc_col_refs:
        calc_col_refs = {
            k: v for k, v in calc_col_refs.items()
            if not (isinstance(v, tuple) and len(v) == 3 and v[0] == _INLINE_REF_SENTINEL)
        }
    for disp, block in calc_columns_by_table.items():
        path = f"definition/tables/{disp}.tmdl"
        if path in parts:
            parts[path] = T.enrich_table_tmdl(parts[path], calc_columns=block)

    # Scatter composite grain keys. A Power BI scatter takes ONE field in its Values well while
    # Tableau grains marks by the distinct COMBINATION of every Detail dimension, so the report asks
    # for a concatenated key -- Microsoft's own documented workaround -- and it is emitted here as a
    # hidden calculated column. Additive and fail-closed: ``scatter_keys`` is empty for any report
    # with no multi-dimension scatter, so output is byte-identical.
    if scatter_keys and len(tables) == 1 and tables[0].get("materialized_from_extract"):
        # The first report pass names the snapshot's physical item (e.g. Extract). The
        # materialized model table uses the datasource caption. Only remap that exact
        # alias when its sole owning table emitted every key component.
        rel = tables[0]
        item, display = rel.get("item"), _table_display(rel)
        columns = {c["model_name"] for c in rel["columns"]}
        if item and item not in table_names and display in table_names:
            scatter_keys = [
                {**spec, "table": display}
                if spec.get("table") == item and set(spec.get("columns") or ()) <= columns
                else spec
                for spec in scatter_keys
            ]
    for disp, block in _composite_key_columns_tmdl(scatter_keys, set(table_names)).items():
        path = f"definition/tables/{disp}.tmdl"
        if path in parts:
            parts[path] = T.enrich_table_tmdl(parts[path], calc_columns=block)

    # Normalising companion column for every state-grain geo column, so an azureMap choropleth's
    # referenceLayer can join a two-letter postal code against a boundary file keyed on full region
    # names (see ``region_name_columns``). Spliced HERE, not in the ``migrate_tds_to_semantic_model``
    # convenience wrapper: a WORKBOOK's embedded datasource calls this function DIRECTLY
    # (``migrate_estate._migrate_one_datasource``) and never reaches that wrapper, so a splice there
    # fired for .tds files and silently did nothing for every workbook -- which is the only shape
    # this defect appears in. Additive and byte-identical when there is no such column.
    _region_blocks, _region_map = region_name_columns(tables)
    for disp, block in _region_blocks.items():
        path = f"definition/tables/{disp}.tmdl"
        if path in parts:
            parts[path] = T.enrich_table_tmdl(parts[path], calc_columns=block)

    # Month-trunc companion columns for inactive/role-playing AND cross-table-ambiguous active date
    # fields used with ``Month-Trunc`` (``tmn:``) pills in the workbook. Unambiguous active dates
    # already bind to ``Date[Month Start]``; ambiguous active dates (shared column names like
    # ``CreatedDate`` present on multiple tables in the same island) are declined by
    # ``_rebind_date_axis`` and therefore ALSO need ``<col> (Month)`` so monthly sparklines/bars
    # never fall through to raw daily timestamps.
    _active_cf = {(str(t).casefold(), str(c).casefold()) for t, c in (active_date_cols or ())}
    _island_active_names = {}
    _island_inactive_names = {}
    for _rel in tables:
        _disp = _table_display(_rel)
        if not _disp:
            continue
        _ds_cf = (_rel.get("source_datasource") or "").strip().casefold()
        for _col in (_rel.get("columns") or ()):
            if (_col.get("tmdl_type") or "") != "dateTime":
                continue
            _mn = (_col.get("model_name") or "").strip().casefold()
            if not _mn:
                continue
            if (_disp.casefold(), _mn) in _active_cf:
                _island_active_names.setdefault(_ds_cf, set()).add(_mn)
            else:
                _island_inactive_names.setdefault(_ds_cf, set()).add(_mn)
    _ambig_date_cols = {
        (_ds_cf, _mn)
        for _ds_cf, _act_set in _island_active_names.items()
        for _mn in (_act_set & _island_inactive_names.get(_ds_cf, set()))
    }
    _month_blocks, _month_map = month_trunc_columns(
        tables, month_trunc_cols, active_date_cols, ambiguous_date_cols=_ambig_date_cols,
        calc_col_refs=calc_col_refs)
    for disp, block in _month_blocks.items():
        path = f"definition/tables/{disp}.tmdl"
        if path in parts:
            parts[path] = T.enrich_table_tmdl(parts[path], calc_columns=block)

    # A calculated column emitted just above is a genuine row-level model column, so a MEASURE that
    # references it -- most importantly a FIXED-LOD grain over a calculated dimension, e.g.
    # ``{FIXED [Order Date (Months)] : SUM([Sales])}`` where ``[Order Date (Months)]`` is itself a
    # calc column -- must be able to bind to it. The datasource-metadata ``resolve`` only knows
    # PHYSICAL columns, so layer the calc-column identities (``calc_col_refs``, keyed by caption AND
    # internal ``Calculation_*`` token) UNDER it: base ``resolve`` always wins (a real column keeps
    # priority and its own ambiguity handling), and a calc column only fills a gap ``resolve`` returned
    # ``None`` for. Strictly additive -- it never changes an already-resolved reference, so every
    # measure that translated before is byte-for-byte unchanged -- and fail-closed: a bare row-level
    # calc-column reference in a measure still stubs (the measure-context guard is unaffected; only an
    # AGGREGATION arg or an LOD grain over the column becomes valid). Inert when there are no calc
    # columns (``resolve`` passes through untouched).
    measure_resolve = resolve
    if calc_col_refs:
        def measure_resolve(name, _base=resolve, _refs=calc_col_refs):
            hit = _base(name)
            if hit is not None:
                return hit
            return _refs.get((name or "").strip().lower())

    # Parallel island-scoped resolver for the MEASURE side: wrap each island's raw scoped resolver
    # with the SAME calc-column layering applied to ``measure_resolve`` above, so a scoped measure can
    # also bind a calc column. ``ds`` None / no scoped resolver -> None -> ``_measures_part`` uses the
    # pooled ``measure_resolve``. Inert (all-None) for a single/un-combined descriptor, so its output
    # is byte-for-byte unchanged.
    def _measure_scoped_resolver(ds, _refs=calc_col_refs):
        rr = _raw_scoped_resolver(ds)
        if rr is None:
            return None
        if not _refs:
            return rr
        def _mr(name, _base=rr, _r=_refs):
            hit = _base(name)
            if hit is not None:
                return hit
            return _r.get((name or "").strip().lower())
        return _mr

    # Build the inline-calc map (Stage 2): every dimension calc's formula, keyed by BOTH its caption
    # and internal id (lowercased). A MEASURE that references a dim calc which the column path left a
    # STUB -- most importantly a parameter-driven date-window boolean consumed inside a COUNTD(IF ...)
    # -- can then inline that body row-level (see calc_to_dax._try_inline_calc). Keying ALL dim_calcs
    # is safe: a translated dim-calc's REAL column always resolves first (via ``measure_resolve``, which
    # layers ``calc_col_refs`` under ``resolve``), so the inline hook is reached only for a dim calc with
    # no emitted column; and the hook self-rejects any non-boolean / partially-consumed / cross-table /
    # cyclic body. Inert (byte-identical) when there are no dim_calcs.
    inline_calcs = {}
    for _dc in (dim_calcs or []):
        _dcf = _dc.get("formula") or ""
        if not _dcf:
            continue
        _dcn = (_dc.get("name") or "").strip().lower()
        if _dcn:
            inline_calcs[_dcn] = _dcf
        _dct = str(_dc.get("internal_name") or "").strip().lower()
        if _dct:
            inline_calcs[_dct] = _dcf

    # Measure-role calcs become DAX measures. A measure-swap consumed as a field parameter is
    # skipped (consumed); a value/what-if `[Parameters].[X]` scalar reference is inlined via
    # param_resolver. A row-level `[Parameters].[X]` (filter parameter) has no faithful measure form
    # and lands as a preserved `= 0` stub keeping its original Tableau formula as TableauFormula.
    # Cross-table COUNTD-IF: an undirected join-key adjacency graph over the full model's
    # relationships (source rels + the generated Date joins) lets _countd_if relax its single-table
    # guard when the IF-condition table and the counted-field table are directly related, emitting a
    # direction-independent TREATAS on the join keys. Connector-agnostic (pure DAX from rel keys).
    related_tables = build_table_adjacency(all_rels)
    filter_graph = build_filter_propagation_graph(all_rels)
    # Conformed-hub exclusion: the auto-generated Date calendar is a degenerate hub -- every fact joins
    # its date columns into the shared Date[Date] key, so ANY two facts appear "connected" through
    # same-calendar-date co-occurrence. That manufactures spurious cross-table COUNTD-IF join paths
    # (SD -> Date -> PE -> Contact) that drown the single faithful entity-FK path and force a false-
    # ambiguity stub. Excluding the generated Date table as a TRANSIT node in _unique_countd_path
    # collapses those spurious paths, leaving the real FK path. C/F in a COUNTD-IF are always entity
    # tables (never Date), so this can only remove co-occurrence paths, never a genuine FK path
    # (fail-closed: a pair with no real FK path still correctly stubs).
    conformed_hubs = set(date_table_names) if date_table_names else None
    physical_tables = set(table_names) - set(date_table_names)

    def related_fixed_lod(calc):
        shape = related_fixed_lod_shape(calc.get("formula", ""))
        if not shape:
            return None
        source = calc.get("datasource")
        scope = physical_tables & tables_by_source.get(source if descriptor.get("table_map") else None, set())
        edges = [r for r in all_rels if r.get("from_table") in scope and r.get("to_table") in scope]
        return translate_related_fixed_lod(
            shape, lambda caption: resolve.resolve_in_tables(caption, scope), edges,
            **calc["related_fixed_lod_usage"])

    measures_table, measure_report, assisted_suggestions = _measures_part(
        calcs, measure_resolve, consumed=consumed, param_resolver=param_resolver,
        calc_lookup=calc_lookup if calc_lookup is not None else _calc_lookup_from(calcs),
        approved_calc_dax=approved_calc_dax, synth_measures=fp.get("measures"),
        known_tables=set(table_names), table_calc_usages=table_calc_usages,
        row_count_tables=row_count_tables, relationships=relationships,
        # Resolves the row set a ROW-LEVEL SCALAR calc's Tableau aggregation iterates, per the
        # calc's OWN datasource island -- a global anchor is the wrong table in a consolidated model.
        row_scalar_table=_row_scalar_table_resolver(tables, table_names),
        # The AUTHOR's own discrete colour assignments, exported by the first viz pass (only the
        # report layer can see a worksheet's <map to='#hex'> palette). Empty -> the colour twin
        # falls back to Tableau's own default categorical ramp, which is what such a worksheet
        # actually renders. ``semantic_colours`` is the opt-in red/green override for a polarity
        # domain, off by default so an unauthored palette is reproduced rather than reinterpreted.
        colour_palettes=colour_palettes, semantic_colours=semantic_colours,
        # ADD #1's date-axis ORDERBY redirect is DISABLED. It rewrote a positional table-calc's
        # ORDERBY to the calendar key Date[Date] while the partition + inner aggregate stayed on the
        # fact (Orders), producing an OFFSET/WINDOW whose orderBy and partitionBy span two tables with
        # no <relation>. Microsoft's OFFSET/WINDOW spec requires every orderBy/partitionBy column to
        # come from ONE table when relation is omitted, and the live Fabric engine rejects the
        # cross-table form (0x413A0003: "OFFSET's Relation parameter is omitted ... all OrderBy and
        # PartitionBy columns must be from the same table"). Passing None resolves the ORDERBY to the
        # fact's own date column (Orders[Order_Date]) -- same table as the partition -> valid DAX. The
        # _date_axis_order_resolver builder is retained for a future relation-supplying re-enable.
        order_resolver=None,
        resolve_for=_measure_scoped_resolver,
        flag_measures=flag_measures, inline_calcs=inline_calcs,
        related_tables=related_tables, conformed_hubs=conformed_hubs,
        calc_outer_aggs=calc_outer_aggs, related_fixed_lod=related_fixed_lod,
        nullable_columns=nullable_calc_columns,
        field_param_specs=fp.get("specs"), filter_graph=filter_graph)
    parts["definition/tables/_Measures.tmdl"] = measures_table
    table_names.append("_Measures")

    # Inject the field-parameter + what-if + dynamic bucket tables as additive, disconnected
    # scaffolding -- placed just before _Measures in the model table list, never wired into
    # relationships.tmdl.
    _inject_field_param_tables(parts, table_names, fp["parts"], fp["table_names"])
    _inject_field_param_tables(parts, table_names, vp["parts"], vp["table_names"])
    _inject_field_param_tables(parts, table_names, pbuckets["parts"], pbuckets["table_names"])

    expr = emit_connection_parameters(descriptor)
    if expr.strip():
        parts["definition/expressions.tmdl"] = expr

    rels_tmdl = T.generate_relationships_tmdl(all_rels)
    if rels_tmdl:
        parts["definition/relationships.tmdl"] = rels_tmdl

    role_names = _apply_enrichment(parts, hierarchies=hierarchies,
                                   display_folders=display_folders, rls_roles=rls_roles)

    parts["definition/model.tmdl"] = _generate_model_tmdl_import(
        table_names, _expression_names(descriptor), role_names=role_names or None)
    parts["definition/database.tmdl"] = T.generate_database_tmdl()
    parts["definition.pbism"] = T.generate_pbism()
    parts[".platform"] = T.generate_platform(model_name)

    report = {
        "model_name": model_name,
        "storage_decision": decision,
        "tables": [t for t in table_names if t != "_Measures"],
        "skipped_tables": skipped,
        "partitions_needs_review": stubbed_partitions,
        "partitions_stubbed": len(stubbed_partitions),
        "measures": measure_report,
        "calc_bindings": _calc_bindings_index(measure_report),
        "model_manifest": build_model_manifest(
            table_names=table_names, relations=tables, measure_report=measure_report,
            calc_column_report=calc_column_report, dim_calcs=dim_calcs,
            date_report=date_report, parameters=parameters or [], fp=fp, vp=vp),
        "calc_coverage": calc_coverage_artifact(measure_report),
        "orphan_tables": _orphan_table_report(
            table_names, all_rels, tables, date_name,
            ignored_tables=(set(fp["table_names"]) | set(vp["table_names"])
                            | set(pbuckets["table_names"]))),
        "calc_columns": calc_column_report,
        "calc_column_coverage": calc_column_coverage_artifact(calc_column_report),
        "assisted_suggestions": assisted_suggestions,
        "translation_handoff": translation_handoff_artifact(
            measure_report, calc_column_report, resolve,
            calc_lookup=calc_lookup if calc_lookup is not None else _calc_lookup_from(calcs),
            param_resolver=param_resolver, known_tables=set(table_names)),
        "relationships": relationships or [],
        "relationship_confidence": relationship_confidence_manifest(descriptor, relationships or []),
        "date_table": date_report,
        "roles": [r["name"] for r in rls_roles or []],
        "field_parameters": {
            "tables": fp["table_names"],
            "consumed": sorted(consumed),
            "warnings": fp["warnings"],
            "count": len(fp["table_names"]),
            "specs": fp.get("specs") or [],
            "measures": [m["name"] for m in (fp.get("measures") or [])],
        },
        "value_parameters": {
            "tables": vp["table_names"],
            "measures": vp["measure_names"],
            "warnings": vp["warnings"],
            "count": len(vp["table_names"]),
        },
    }
    if filter_bindings:
        report["filter_bindings"] = filter_bindings
    if param_text_row_exprs:
        report["param_text_row_exprs"] = param_text_row_exprs
    if pbuckets["specs"]:
        report["param_buckets"] = pbuckets["specs"]
    # Additive hidden-column prune summary (present ONLY when the source hid columns; a Superstore-
    # style datasource that hides nothing yields hidden_prune=None -> the key is omitted and the
    # report is byte-identical). columns_emitted = distinct physical columns kept (visible + the
    # carved-out hidden join-key / calc-referenced columns); columns_pruned_hidden = hidden schema
    # columns dropped.
    hidden_prune = descriptor.get("hidden_prune")
    if hidden_prune:
        report["column_prune"] = hidden_prune
    fanout = _physical_join_fanout_report(descriptor)
    if fanout:
        report["physical_join_fanout"] = fanout
    # Spec 6: surface the base-table -> consolidated-name map the consolidation computed (present
    # only on a combine_descriptors union) so an authoring / second-compiler pass can resolve a
    # field to its exact consolidated table without reverse-engineering the naming rule.
    tmap = descriptor.get("table_map")
    if tmap:
        report["table_map"] = dict(tmap)
    if header_reconcile["remaps"] or header_reconcile["mismatches"]:
        report["flatfile_header_reconcile"] = header_reconcile
    # Stabilize identity GUIDs BEFORE the gate so the self-check validates the bytes that ship.
    T.stabilize_lineage_tags(parts)
    # ``expected_endpoints`` is the number of DISTINCT upstreams this descriptor declares -- the same
    # content identity ``connection_parameter_suffixes`` groups by, NOT the raw named-connection
    # count (two named connections can legitimately describe one upstream). Supplying it turns on the
    # ``endpoints_distinct`` check, which is the only one that can see a model collapsed onto a
    # shared endpoint: such a model passes every other check, opens, and refreshes -- then reads the
    # wrong source. Falls back to None (check skipped) if the identity can't be derived.
    try:
        _expected = len(connection_parameter_suffixes(descriptor)) or 1
    except Exception:  # pragma: no cover - defensive; never block the build on a diagnostic
        _expected = None
    report["openability_selfcheck"] = check_model_openability(
        parts, flatfile_headers=_gate_flatfile_headers(descriptor, flatfile_path),
        expected_endpoints=_expected)
    return {"parts": parts, "report": report}


# -- local-POC CSV import path ------------------------------------------------
# Connector class used to retag a descriptor so select_storage_mode routes it down the proven
# flat-file Import branch (Csv.Document), instead of the land-to-Delta + DirectLake fallback that
# would require a Fabric lakehouse this skill never writes to.
_LOCAL_CSV_CLASS = "csv"


# Flat-file extensions a TABLE NAME may legitimately end with. Tableau names a CSV/Excel relation
# after its file ("sales.csv"), so the trailing dot segment is part of the NAME, not a schema
# qualifier -- stripping it collapses every such table onto the bare extension ("csv") and makes two
# different CSV tables indistinguishable (they then share one file's data, silently).
_FILE_EXT_SUFFIXES = frozenset({
    "csv", "tsv", "txt", "dat", "json", "parquet",
    "xls", "xlsx", "xlsm", "xlsb",
})


def _normalize_match_key(name):
    """Lowercased, bracket/quote/schema-stripped key for matching a relation to a CSV name.

    A dot segment is dropped only when it is a SCHEMA qualifier (``"Extract".Foo`` -> ``foo``). When
    the trailing segment is a flat-file extension the whole name is kept, because Tableau names a
    flat-file relation after its file -- ``orders.csv`` and ``returns.csv`` must stay distinct keys.
    """
    raw = str(name or "")
    for ch in '"[]':
        raw = raw.replace(ch, "")
    head, sep, tail = raw.rpartition(".")
    if sep and head and tail.strip().lower() not in _FILE_EXT_SUFFIXES:
        raw = tail  # drop a schema qualifier (e.g. "Extract".Foo -> Foo)
    return raw.strip().lower()


# A Tableau extract table identity is ``<sheet-or-table>_<32-hex-GUID>`` -- match a trailing ``_``
# then 16+ hex chars (32 is the norm; 16+ keeps it robust without ever eating a real short suffix).
_EXTRACT_GUID_RE = re.compile(r"_[0-9a-f]{16,}$")


def _extract_base_key(norm_key):
    """Strip a trailing Tableau-extract GUID suffix (and any Excel ``$`` sheet marker) from an
    already-:func:`_normalize_match_key`-normalized key, yielding the plain table-name BASE.

    Tableau names every extract table ``<sheet>_<32-hex-GUID>``; the Hyper reader surfaces that as
    ``"Extract"."Orders_ECFCA1FB...862"`` -> normalized ``orders_ecfca1fb...862`` -> CSV
    ``Extract_Orders_ECFCA1FB...862.csv``. A relation named ``Orders`` therefore never matches by
    exact/normalized key. Reducing both sides to their base (``orders``) lets a still-unmatched
    relation bind to its extract CSV at the table-name boundary. Returns the key unchanged when there
    is no such suffix (so a non-extract name is never altered).
    """
    key = str(norm_key or "").rstrip("$")
    return _EXTRACT_GUID_RE.sub("", key)


def _match_csv_path(relation, csv_index, *, single_default=None):
    """Resolve the local CSV path for one relation from a ``{normalized_name: path}`` index.

    ``extract_csv_path`` wins outright: it is the CSV read from the exact bundled ``.hyper`` this
    relation's own ``<extract>`` names, so it is PROVENANCE, not a guess. Name matching cannot settle
    this case at all -- Tableau calls every single-table extract ``"Extract"."Extract"``, so a
    workbook bundling one extract per datasource offers the matcher N identical names.

    Otherwise tries the relation's display name then its ``item`` by normalized key.
    ``single_default`` is used when the model has exactly one table and exactly one CSV (the dominant
    single-fact-table extract case), so a name mismatch between the ``.tds`` table and the ``.hyper``
    table still binds. Returns ``None`` on a miss.
    """
    pinned = relation.get("extract_csv_path")
    if pinned:
        return pinned
    for cand in (_table_display(relation), relation.get("item")):
        key = _normalize_match_key(cand)
        if key in csv_index:
            return csv_index[key]
    return single_default


def _bind_local_csv(relation, path, *, from_extract=False):
    original = relation.get("flatfile_path")
    if (from_extract or not original
            or os.path.normcase(os.path.abspath(original)) != os.path.normcase(os.path.abspath(path))):
        # A replacement file need not use the format of the text file Tableau originally opened.
        relation.pop("csv_format", None)
        relation.pop("engine_written_csv", None)
        relation.pop("materialised_csv", None)
    if from_extract:
        relation["engine_written_csv"] = True
    relation["flatfile_path"] = path


_INVARIANT_REAL = re.compile(r"[+-]?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")


def _prove_numeric_csv_columns(path, candidates):
    """Verify all populated cells, not a sample; blanks stay null in the Import partition."""
    import csv
    import math

    pending = set(candidates)
    seen = set()
    try:
        with open(path, encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream, strict=True)
            headers = reader.fieldnames or []
            pending = {name for name in candidates if headers.count(name) == 1}
            for row in reader:
                if None in row:
                    return set()
                for col in tuple(pending):
                    raw = row[col]
                    if raw == "":
                        continue
                    if raw is not None and _INVARIANT_REAL.fullmatch(raw):
                        value = float(raw)
                        underflow = value == 0 and re.search(r"[1-9]", raw.lower().partition("e")[0])
                        if math.isfinite(value) and not underflow:
                            seen.add(col)
                            continue
                    pending.remove(col)
                if not pending:
                    break
    except (OSError, UnicodeError, csv.Error):
        return set()
    return pending & seen


def _reconcile_local_csv_columns(relations, matched, *, is_extract=False):
    """Prune each local-CSV relation's columns to the columns its file physically contains.

    A local-CSV Import model is dead-on-arrival when a relation declares columns the materialized CSV
    does not physically contain: Power BI's ``Csv.Document`` type-transform errors on a header that is
    not in the file (a PHANTOM column -- e.g. a hidden/removed extract column or a metadata artifact),
    and a duplicate TMDL column name is invalid (a DUPLICATE -- e.g. an object-id-twin column). Both
    are pruned against the real CSV header, matched by physical ``remote_name``:

    * aliased source names (a ``remote_name`` that is not itself a header but a renamed view of one,
      e.g. Tableau's ``Person`` -> physical ``Regional Manager``) are FIRST remapped to their real
      header by the tested flat-file reconciler, so an alias is never mistaken for a phantom;
    * a column whose (remapped) ``remote_name`` is still absent from the header is DROPPED (phantom);
    * a second column mapping to an already-claimed header is DROPPED (duplicate).

    Fail-safe: a relation whose CSV header can't be read (missing/unreadable file) is left exactly
    as-is -- nothing is dropped when absence can't be confirmed, so emission stays byte-identical to
    the pre-fix behaviour. Returns ``(new_relations, {"dropped": [...], "deduped": [...],
    "remapped": [...]})``; with clean columns every list is empty and the relations are unchanged.
    """
    remapped = []
    if matched:
        # Alias-remap first via the tested reconciler. Its guard early-returns unless a top-level
        # flat-file key is set, so give it a truthy ``flatfile_filename`` sentinel while leaving the
        # top-level ``flatfile_path`` None -- the reconciler then reads each relation's OWN
        # ``flatfile_path`` (matched relations have one; unmatched fall through to None and are
        # skipped, so no cross-file contamination). It mutates only a copy of the relations.
        recon_desc = {"flatfile_filename": "local.csv", "flatfile_path": None,
                      "relations": relations}
        remapped = (reconcile_flatfile_headers(recon_desc) or {}).get("remaps", [])
        relations = recon_desc.get("relations", relations)

    dropped, deduped, recovered, unresolved, out = [], [], [], [], []
    for rel in relations:
        path = rel.get("flatfile_path")
        cols = rel.get("columns") or []
        if not path or not cols:
            out.append(rel)
            continue
        headers = read_flatfile_headers(path, relation=rel)
        if not headers:
            out.append(rel)  # fail-safe: header unknown -> keep every column
            continue
        header_set = set(headers)
        disp = _table_display(rel)
        candidates = {c["remote_name"] for c in cols
                      if is_extract and c.get("tableau_quantitative_real") and c.get("remote_name") in header_set}
        confirmed = _prove_numeric_csv_columns(path, candidates) if candidates else set()
        kept, claimed = [], set()
        for col in cols:
            rn = col.get("remote_name")
            if not rn:
                kept.append(col)  # nothing to match on -> keep (conservative)
                continue
            if rn not in header_set:
                dropped.append({"table": disp, "source_column": rn})
                continue
            if rn in claimed:
                deduped.append({"table": disp, "source_column": rn})
                continue
            claimed.add(rn)
            if rn in candidates:
                record = {"table": disp, "source_column": rn}
                if rn in confirmed:
                    col = {**col, "tmdl_type": "double", "recovered_numeric_text": True}
                    recovered.append(record)
                else:
                    unresolved.append({**record, "reason": "could not verify nonblank invariant numbers"})
            kept.append(col)
        out.append({**rel, "columns": kept} if len(kept) != len(cols) or confirmed else rel)
    summary = {"dropped": dropped, "deduped": deduped, "remapped": remapped}
    if recovered or unresolved:
        summary["numeric_text"] = {"recovered": recovered, "unresolved": unresolved}
    return out, summary


_MAX_MATERIALIZED_JOIN_ROWS = 250_000


def _materialize_physical_join_trees(descriptor, relations, matched, filt_rels, *,
                                     model_name="", kwargs=None):
    """Materialize Tableau physical SQL join trees into single joined Import tables when star-schema
    splitting would alter Tableau's aggregated numbers.

    Tableau executes a physical ``<relation type='join'>`` tree (``LEFT``/``INNER``/``RIGHT``/``FULL``)
    into one flat rowset before evaluating any calculation or aggregation. Splitting a join tree that
    exhibits 1:many / M:M fanout, ``FULL OUTER`` / ``RIGHT`` joins, row-filtering ``INNER`` joins, or
    a self-join into separate Power BI tables changes bare ``SUM``/``AVG`` results and drops
    same-row cross-branch comparisons. Pure M:1 no-fanout ``LEFT`` star joins (``joined_rows ==
    root_rows``, no self-join, no ``FULL``/``RIGHT``) remain untouched star schemas.

    Executes the exact Tableau SQL join tree via stdlib ``sqlite3`` (strict ANSI SQL ``NULL != NULL``
    join semantics), writes the joined CSV beside the island's extracted CSVs, and rewrites the
    descriptor's relations, intra-island relationships, ``logical_fields``, ``table_map``, and
    ``kwargs`` (``month_trunc_cols``, ``scatter_keys``, ``row_count_tables``) cleanly. Fail-closed:
    any missing CSV, missing join key, SQL error, or row count above ``_MAX_MATERIALIZED_JOIN_ROWS``
    leaves that island untouched.
    """
    pjts = list((descriptor or {}).get("physical_join_trees") or [])
    if not pjts:
        return descriptor, relations, matched, filt_rels, []

    import csv as _csv
    import os as _os
    import sqlite3 as _sqlite3

    rel_by_name = {_table_display(r): r for r in relations}
    csv_by_name = {m["table"]: m["csv_path"] for m in matched if m.get("csv_path")}
    taken_names_ci = {_table_display(r).lower() for r in relations}

    new_relations = list(relations)
    new_matched = list(matched)
    new_rels = list(filt_rels)
    logical_fields = [dict(lf) for lf in (descriptor.get("logical_fields") or [])]
    table_map = dict(descriptor.get("table_map") or {})
    materialized = []

    join_kw = {
        "left": "LEFT JOIN",
        "inner": "INNER JOIN",
        "right": "RIGHT JOIN",
        "full": "FULL OUTER JOIN",
    }

    def _q(ident):
        return '"' + str(ident).replace('"', '""') + '"'

    def _tree_join_types(node):
        if not isinstance(node, dict):
            return []
        if node.get("kind") == "join":
            return [node.get("join_type", "inner")] + _tree_join_types(node.get("left")) + _tree_join_types(node.get("right"))
        return []

    def _tree_leaves(node):
        if not isinstance(node, dict):
            return []
        if node.get("kind") == "table":
            return [(node.get("table"), node.get("orig_table") or node.get("table"))]
        if node.get("kind") == "join":
            return _tree_leaves(node.get("left")) + _tree_leaves(node.get("right"))
        return []

    for pjt in pjts:
        tree = pjt.get("tree")
        leaf_pairs = _tree_leaves(tree)
        if len(leaf_pairs) < 2:
            continue
        leaf_names = [t for t, _ in leaf_pairs]
        orig_by_leaf = {t: o for t, o in leaf_pairs}
        # Require unique leaf table names in tree and every leaf present with a readable CSV on disk.
        if len(set(leaf_names)) != len(leaf_names):
            continue
        if not all(t in rel_by_name and t in csv_by_name and _os.path.isfile(csv_by_name[t])
                   for t in leaf_names):
            continue

        # Build SQLite in-memory database from the island's leaf CSVs.
        conn = None
        try:
            conn = _sqlite3.connect(":memory:")
            alias_by_leaf = {}
            headers_by_leaf = {}
            hdr_ci_by_leaf = {}
            row_counts = {}
            for idx, leaf in enumerate(leaf_names):
                alias = f"__t{idx}"
                alias_by_leaf[leaf] = alias
                path = csv_by_name[leaf]
                with open(path, encoding="utf-8-sig", newline="") as fh:
                    reader = _csv.reader(fh)
                    hdr = next(reader, None)
                    if not hdr:
                        raise ValueError(f"empty CSV {path}")
                    rows = [tuple(None if v == "" else v for v in row) for row in reader]
                # Deduplicate any repeated CSV headers deterministically before CREATE TABLE.
                clean_hdr = []
                seen_h = {}
                for h in hdr:
                    hl = h.lower()
                    if hl in seen_h:
                        seen_h[hl] += 1
                        clean_hdr.append(f"{h}__{seen_h[hl]}")
                    else:
                        seen_h[hl] = 0
                        clean_hdr.append(h)
                headers_by_leaf[leaf] = clean_hdr
                ci_map = {}
                for h in clean_hdr:
                    ci_map.setdefault(h.lower(), []).append(h)
                hdr_ci_by_leaf[leaf] = ci_map
                col_defs = ", ".join(f"{_q(h)} TEXT" for h in clean_hdr)
                conn.execute(f"CREATE TABLE {_q(alias)} ({col_defs})")
                if rows:
                    ncols = len(clean_hdr)
                    norm_rows = [
                        (r[:ncols] if len(r) >= ncols else r + (None,) * (ncols - len(r)))
                        for r in rows
                    ]
                    ph = ", ".join("?" for _ in range(ncols))
                    conn.executemany(f"INSERT INTO {_q(alias)} VALUES ({ph})", norm_rows)
                row_counts[leaf] = len(rows)
            conn.commit()

            def _resolve_csv_col(leaf, col_name):
                if col_name in headers_by_leaf[leaf]:
                    return col_name
                cands = hdr_ci_by_leaf[leaf].get((col_name or "").lower()) or []
                if len(cands) == 1:
                    return cands[0]
                return None

            def _build_from_sql(node):
                if node.get("kind") == "table":
                    return _q(alias_by_leaf[node["table"]])
                jtype = node.get("join_type", "inner")
                kw = join_kw.get(jtype)
                if not kw:
                    raise ValueError(f"unsupported join type {jtype}")
                left_sql = _build_from_sql(node["left"])
                right_node = node["right"]
                right_sql = _build_from_sql(right_node)
                if right_node.get("kind") == "join":
                    right_sql = f"({right_sql})"
                conds = []
                for lt, lc, rt, rc in node.get("clauses") or []:
                    lc_h = _resolve_csv_col(lt, lc)
                    rc_h = _resolve_csv_col(rt, rc)
                    if not (lc_h and rc_h):
                        raise ValueError(f"unresolved join key {lt}.{lc} = {rt}.{rc}")
                    conds.append(
                        f"{_q(alias_by_leaf[lt])}.{_q(lc_h)} = {_q(alias_by_leaf[rt])}.{_q(rc_h)}"
                    )
                if not conds:
                    raise ValueError("empty join clause")
                return f"{left_sql} {kw} {right_sql} ON {' AND '.join(conds)}"

            from_sql = _build_from_sql(tree)
            joined_rows = int(conn.execute(f"SELECT COUNT(*) FROM {from_sql}").fetchone()[0])

            # Check whether this physical join alters row grain or cannot be expressed as a
            # Power BI relationship (FULL/RIGHT join, measured fanout, INNER row drop, self-join).
            jtypes = set(_tree_join_types(tree))
            has_full_or_right = bool(jtypes & {"full", "right"})
            root_rows = row_counts[leaf_names[0]]
            max_leaf_rows = max(row_counts.values()) if row_counts else 0
            csv_paths_norm = [_os.path.normcase(_os.path.abspath(csv_by_name[t])) for t in leaf_names]
            has_self_join = len(set(csv_paths_norm)) < len(csv_paths_norm)
            needs_materialization = (
                has_full_or_right
                or has_self_join
                or joined_rows != root_rows
                or joined_rows > max_leaf_rows
            )
            if not needs_materialization or joined_rows <= 0 or joined_rows > _MAX_MATERIALIZED_JOIN_ROWS:
                continue

            # Choose a clean, unique table name for the joined island.
            island_ds = (pjt.get("datasource") or rel_by_name[leaf_names[0]].get("source_datasource")
                         or model_name or leaf_names[0])
            base_table_name = (str(island_ds).strip() or leaf_names[0])
            # Release the collapsed leaves' names before checking collision against non-island tables.
            leaf_set = set(leaf_names)
            other_taken_ci = {n for n in taken_names_ci if n not in {l.lower() for l in leaf_set}}
            joined_table_name = base_table_name
            if joined_table_name.lower() in other_taken_ci:
                joined_table_name = f"{base_table_name} (Joined)"
                n_s = 2
                while joined_table_name.lower() in other_taken_ci:
                    joined_table_name = f"{base_table_name} (Joined {n_s})"
                    n_s += 1

            # Build collision-free merged columns (preserving Tableau's own disambiguated
            # local_name whenever a physical column name collides across leaves in the island).
            mname_counts = {}
            for leaf in leaf_names:
                for col in (rel_by_name[leaf].get("columns") or []):
                    mn = (col.get("model_name") or col.get("remote_name") or "").strip().lower()
                    if mn:
                        mname_counts[mn] = mname_counts.get(mn, 0) + 1

            select_exprs = []
            merged_cols = []
            used_cols_ci = set()
            col_remap = {}      # (leaf_disp, orig_remote_or_model) -> merged_name
            col_remap_ci = {}   # (leaf_disp.lower(), orig_remote_or_model.lower()) -> merged_name

            for leaf in leaf_names:
                rel = rel_by_name[leaf]
                orig_leaf = orig_by_leaf.get(leaf, leaf)
                for col in (rel.get("columns") or []):
                    orig_remote = col.get("remote_name") or col.get("model_name")
                    orig_model = col.get("model_name") or orig_remote
                    csv_hdr = _resolve_csv_col(leaf, orig_remote)
                    if not csv_hdr:
                        continue
                    if mname_counts.get((orig_model or "").strip().lower(), 0) == 1:
                        cand = orig_model
                    elif col.get("local_name"):
                        cand = clean_col(col["local_name"])
                    else:
                        cand = clean_col(f"{orig_model} ({orig_leaf})")
                    if not cand:
                        cand = clean_col(f"{orig_model}_{orig_leaf}")
                    if cand.lower() in used_cols_ci:
                        cand = clean_col(f"{orig_model} ({orig_leaf})")
                    if cand.lower() in used_cols_ci:
                        k_i = 2
                        while f"{cand} {k_i}".lower() in used_cols_ci:
                            k_i += 1
                        cand = f"{cand} {k_i}"
                    used_cols_ci.add(cand.lower())
                    select_exprs.append(f"{_q(alias_by_leaf[leaf])}.{_q(csv_hdr)}")
                    merged_cols.append({
                        **col,
                        "remote_name": cand,
                        "model_name": cand,
                        "local_name": col.get("local_name") or orig_remote,
                        "source_relation": orig_leaf,
                        "source_remote_name": orig_remote,
                    })
                    col_remap[(leaf, orig_remote)] = cand
                    col_remap[(leaf, orig_model)] = cand
                    col_remap_ci[(leaf.lower(), str(orig_remote).lower())] = cand
                    col_remap_ci[(leaf.lower(), str(orig_model).lower())] = cand

            if not merged_cols:
                continue

            # Write joined CSV beside the island's first leaf CSV.
            out_dir = _os.path.dirname(_os.path.abspath(csv_by_name[leaf_names[0]]))
            safe_stem = re.sub(r"[^0-9A-Za-z._-]+", "_", joined_table_name).strip("_") or "Joined"
            joined_csv_path = _os.path.join(out_dir, f"Joined_{safe_stem}.csv")
            cur = conn.execute(f"SELECT {', '.join(select_exprs)} FROM {from_sql}")
            with open(joined_csv_path, "w", encoding="utf-8", newline="") as out_fh:
                writer = _csv.writer(out_fh)
                writer.writerow([c["remote_name"] for c in merged_cols])
                for row in cur:
                    writer.writerow(["" if v is None else v for v in row])

            # Replace the island's leaf relations with the single materialized joined relation.
            first_rel = rel_by_name[leaf_names[0]]
            merged_rel = {
                "kind": "table",
                "name": joined_table_name,
                "item": joined_table_name,
                "columns": merged_cols,
                "connection": None,
                "flatfile_path": joined_csv_path,
                "csv_format": {"character-set": "UTF-8"},
                # The join copies cells, so the numbers are invariant only if the leaves were.
                "engine_written_csv": all(rel_by_name[leaf].get("engine_written_csv")
                                          for leaf in leaf_names),
                **({"source_datasource": first_rel["source_datasource"]}
                   if first_rel.get("source_datasource") is not None else {}),
                "materialized_physical_join": True,
                "physical_join_source_tables": list(leaf_names),
                "physical_join_rows": joined_rows,
            }
            replaced = False
            updated_rels = []
            for r in new_relations:
                d_r = _table_display(r)
                if d_r in leaf_set:
                    if not replaced:
                        updated_rels.append(merged_rel)
                        replaced = True
                    continue
                updated_rels.append(r)
            new_relations = updated_rels
            rel_by_name = {_table_display(r): r for r in new_relations}
            taken_names_ci = {_table_display(r).lower() for r in new_relations}

            new_matched = [m for m in new_matched if m["table"] not in leaf_set]
            new_matched.append({"table": joined_table_name, "csv_path": joined_csv_path})
            csv_by_name[joined_table_name] = joined_csv_path

            # Drop intra-island relationships; remap any cross-island endpoint if present.
            updated_edges = []
            for edge in new_rels:
                ft, tt = edge.get("from_table"), edge.get("to_table")
                if ft in leaf_set and tt in leaf_set:
                    continue
                e2 = dict(edge)
                if ft in leaf_set:
                    mc = col_remap_ci.get((ft.lower(), str(edge.get("from_col") or "").lower()))
                    if not mc:
                        continue
                    e2["from_table"] = joined_table_name
                    e2["from_col"] = mc
                if tt in leaf_set:
                    mc = col_remap_ci.get((tt.lower(), str(edge.get("to_col") or "").lower()))
                    if not mc:
                        continue
                    e2["to_table"] = joined_table_name
                    e2["to_col"] = mc
                updated_edges.append(e2)
            new_rels = updated_edges

            # Rewrite logical_fields targeting any collapsed leaf of this island.
            updated_lf = []
            for lf in logical_fields:
                lt = lf.get("table")
                if lt in leaf_set:
                    mc = (col_remap.get((lt, lf.get("physical_col")))
                          or col_remap_ci.get((lt.lower(), str(lf.get("physical_col") or "").lower())))
                    if mc:
                        updated_lf.append({
                            **lf,
                            "table": joined_table_name,
                            "physical_col": mc,
                            "model_col": mc,
                        })
                    # Drop unmapped (pruned) physical columns on collapsed leaves rather than dangling.
                    continue
                updated_lf.append(lf)
            logical_fields = updated_lf

            # Rewrite table_map entries whose consolidated target was one of this island's leaves.
            for tk, tv in list(table_map.items()):
                if tv in leaf_set:
                    table_map[tk] = joined_table_name
            for leaf in leaf_names:
                orig_l = orig_by_leaf.get(leaf, leaf)
                if island_ds:
                    table_map.setdefault(f"{island_ds}||{orig_l}", joined_table_name)

            # Rewrite optional kwargs specs (scatter_keys, row_count_tables) referencing leaves.
            if isinstance(kwargs, dict):
                if kwargs.get("scatter_keys"):
                    new_sk = []
                    for sk in kwargs["scatter_keys"]:
                        if isinstance(sk, dict) and sk.get("table") in leaf_set:
                            t_old = sk["table"]
                            remapped_cols = [
                                col_remap_ci.get((t_old.lower(), str(c).lower()), c)
                                for c in (sk.get("columns") or [])
                            ]
                            new_sk.append({**sk, "table": joined_table_name, "columns": remapped_cols})
                        else:
                            new_sk.append(sk)
                    kwargs["scatter_keys"] = new_sk
                if kwargs.get("row_count_tables"):
                    new_rct = []
                    for rc_item in kwargs["row_count_tables"]:
                        if isinstance(rc_item, dict) and rc_item.get("table") in leaf_set:
                            new_rct.append({**rc_item, "table": joined_table_name})
                        elif isinstance(rc_item, str) and rc_item in leaf_set:
                            new_rct.append(joined_table_name)
                        else:
                            new_rct.append(rc_item)
                    kwargs["row_count_tables"] = new_rct

            materialized.append({
                "datasource": island_ds,
                "table": joined_table_name,
                "source_tables": list(leaf_names),
                "join_types": sorted(jtypes),
                "root_rows": root_rows,
                "joined_rows": joined_rows,
                "csv_path": joined_csv_path,
            })
        except Exception:
            # Fail-closed: leave this island as its original star-schema leaf tables.
            continue
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    if not materialized:
        return descriptor, relations, matched, filt_rels, []

    new_desc = {
        **descriptor,
        "logical_fields": logical_fields,
        **({"table_map": table_map} if table_map else {}),
        "materialized_physical_joins": materialized,
    }
    return new_desc, new_relations, new_matched, new_rels, materialized


def _splice_harvest_calc_columns(parts, harvest_calc_columns):
    """Splice harvested Group/Bin/Set calc-column blocks onto their resolved TMDL tables without
    creating duplicate column declarations (e.g. a harvested Bin sharing a display name with an
    already-emitted ``dim_calcs`` calculated column). Re-stabilizes ``lineageTag`` GUIDs when
    anything is spliced.
    """
    if not (parts and harvest_calc_columns):
        return False
    col_decl_re = re.compile(r"(?m)^\tcolumn\s+(?:'((?:[^']|'')*)'|([^\s=]+))")
    spliced_any = False
    for disp, blocks in harvest_calc_columns.items():
        path = f"definition/tables/{disp}.tmdl"
        tmdl = parts.get(path)
        if not isinstance(tmdl, str):
            continue
        existing = {
            (m.group(1) or m.group(2)).replace("''", "'").strip().casefold()
            for m in col_decl_re.finditer(tmdl)
        }
        items = [blocks] if isinstance(blocks, str) else list(blocks or [])
        kept = []
        for blk in items:
            m = col_decl_re.search(blk or "")
            if m:
                cname = (m.group(1) or m.group(2)).replace("''", "'").strip().casefold()
                if cname in existing:
                    continue
                existing.add(cname)
            kept.append(blk)
        if kept:
            parts[path] = T.enrich_table_tmdl(tmdl, calc_columns=kept)
            spliced_any = True
    if spliced_any:
        T.stabilize_lineage_tags(parts)
    return spliced_any


def assemble_local_import_model(descriptor, *, model_name, table_csv_paths, calcs=None,
                                dim_calcs=None, source_xml=None, from_extract=False, **kwargs):
    """Assemble a LOCAL Import semantic model whose tables read from on-disk CSV files.

    This is the proof-of-concept landing path: instead of land-to-Delta + DirectLake (which needs a
    Fabric lakehouse this skill never writes to), each table's data is supplied as a local CSV --
    extracted from the datasource's ``.hyper`` by ``hyper_reader`` or brought by the user. The parsed
    descriptor is retagged as a flat-file CSV source and handed to the proven ``assemble_import_model``
    generator, so typed columns, calc->DAX measures, the Date dimension, relationships and parameters
    are all reused unchanged. Each emitted table points its ``Csv.Document`` partition at its matched
    local CSV (a real, typed, deploy-ready Import body).

    ``table_csv_paths`` maps a (schema-insensitive) table name to an absolute CSV path. A table with
    no matching CSV is still emitted (as a clearly-flagged path scaffold) and recorded under the
    additive ``report["local_import"]`` key, so nothing is silently dropped. ``from_extract``
    identifies a mapping produced by Hyper extraction, not arbitrary supplied CSVs. Returns the same
    ``{"parts", "report"}`` shape as ``assemble_import_model`` plus that key.
    """
    csv_index = {_normalize_match_key(k): v for k, v in (table_csv_paths or {}).items()}
    csv_values = list((table_csv_paths or {}).values())

    table_rels = [r for r in descriptor.get("relations", [])
                  if r.get("kind") in ("table", "custom_sql")]
    # When there is exactly one table and exactly one CSV, bind them directly even if the names
    # differ (a single-fact-table extract whose .hyper table is named differently from the .tds).
    single_default = csv_values[0] if (len(table_rels) == 1 and len(csv_values) == 1) else None

    surviving, matched, unmatched, new_relations = [], [], [], []
    pending, claimed_paths = [], set()
    for rel in table_rels:
        disp = _table_display(rel)
        surviving.append(disp)
        csv_path = _match_csv_path(rel, csv_index, single_default=single_default)
        rel2 = {**rel, "connection": None}  # one CSV connection -> no per-table routing
        if csv_path:
            _bind_local_csv(rel2, csv_path,
                            from_extract=from_extract or csv_path == rel.get("extract_csv_path"))
            matched.append({"table": disp, "csv_path": csv_path})
            claimed_paths.add(csv_path)
        else:
            pending.append((disp, rel2))  # give it a second, extract-GUID-aware chance below
        new_relations.append(rel2)

    # Extract-GUID fallback: a Tableau .hyper names every table ``<sheet>_<32-hex-GUID>`` (Hyper
    # reader -> ``"Extract"."Orders_ECFCA1FB...862"`` -> CSV ``Extract_Orders_ECFCA1FB...862.csv``),
    # so a relation named ``Orders`` NEVER matches by exact/normalized key and would otherwise emit a
    # column-less ``#table`` stub Power BI refuses to load ("This query does not have any columns with
    # the supported data types"). Bind each still-unmatched relation to a bundled extract CSV whose
    # Hyper table identity differs only by that trailing GUID suffix -- but ONLY on a UNIQUE hit: an
    # ambiguous base (two candidate CSVs for one relation, or two relations for one CSV) is left
    # unmatched, never guessed. No-op (byte-identical) when the exact phase already bound everything.
    extract_guid_fallback = []
    if pending:
        base_to_keys = {}
        for nk, p in csv_index.items():
            if p in claimed_paths:
                continue
            base_to_keys.setdefault(_extract_base_key(nk), []).append((nk, p))
        for disp, rel2 in pending:
            rb = _extract_base_key(_normalize_match_key(disp))
            cands = ([(nk, p) for (nk, p) in base_to_keys.get(rb, []) if p not in claimed_paths]
                     if rb else [])
            if len(cands) == 1:
                nk, p = cands[0]
                _bind_local_csv(rel2, p, from_extract=from_extract)
                claimed_paths.add(p)
                matched.append({"table": disp, "csv_path": p})
                extract_guid_fallback.append({"table": disp, "csv_path": p, "hyper_table": nk})
            else:
                unmatched.append(disp)

    surviving_set = set(surviving)
    filt_rels = [r for r in (descriptor.get("relationships") or [])
                 if r.get("from_table") in surviving_set and r.get("to_table") in surviving_set]

    # Prune each relation's columns to what its CSV physically holds (drop phantoms, dedupe twins,
    # alias-remap) so the emitted TMDL + Csv.Document type-transform never reference a missing header.
    new_relations, column_reconcile = _reconcile_local_csv_columns(
        new_relations, matched, is_extract=descriptor.get("is_extract", False))

    # Materialize Tableau physical SQL join trees (<relation type='join'>) that have measured fanout,
    # FULL/RIGHT joins, row-filtering INNER joins, or self-joins into single joined CSV tables so
    # bare SUM/AVG/COUNTD/cross-branch filters match Tableau's exact rowset and numbers.
    descriptor, new_relations, matched, filt_rels, materialized_joins = _materialize_physical_join_trees(
        descriptor, new_relations, matched, filt_rels, model_name=model_name, kwargs=kwargs,
    )

    # With the data materialized, MEASURE each join's "one" side instead of inferring it from column
    # names -- this settles keys no naming rule could ever recognise (``SKU``, ``Email``) and, just as
    # importantly, demotes a column merely NAMED ``Id`` that turns out to be non-unique, which Power
    # BI would otherwise reject on first refresh. Any table/column the CSVs do not cover measures as
    # unknown, leaving the data-free verdict from :func:`parse_tds` standing.
    filt_rels = resolve_relationship_cardinality(
        filt_rels,
        unique_fn=make_csv_unique_fn({m["table"]: m["csv_path"] for m in matched}),
    )

    local_desc = {
        **descriptor,
        "connection_class": _LOCAL_CSV_CLASS,
        "named_connection_count": 1,
        "relations": new_relations,
        "relationships": filt_rels,
        "flatfile_path": None, "flatfile_filename": None, "flatfile_directory": None,
    }

    # Parity with migrate_tds_to_semantic_model (#192): harvest Tableau model objects (Hierarchies,
    # Display Folders, RLS Roles, Groups, Bins, Sets, and synthetic_column_refs) on extract-backed
    # (.hyper) local-CSV models AFTER physical-join materialisation so column resolution sees the
    # final tables and calc columns can reference harvested Sets/Groups/Bins.
    enrichment_report = None
    harvest_calc_columns = {}
    if (source_xml
            and kwargs.get("hierarchies") is None
            and kwargs.get("display_folders") is None
            and kwargs.get("rls_roles") is None):
        try:
            parsed = T.parse_model_objects(source_xml)
            resolve = build_m_field_resolver(local_desc)
            resolve = T.make_case_insensitive_resolver(
                resolve, _build_ci_field_index(local_desc, resolve))
            data_tables = [_table_display(r) for r in local_desc.get("relations", [])
                           if r.get("kind") in ("table", "custom_sql") and r.get("columns")]
            resolved = T.resolve_model_objects(
                parsed, resolve, calcs=calcs,
                data_tables=data_tables, parameters=kwargs.get("parameters"))
            kwargs["hierarchies"] = resolved["hierarchies"]
            kwargs["display_folders"] = resolved["display_folders"]
            kwargs["rls_roles"] = resolved["roles"]
            harvest_calc_columns = resolved.get("calc_columns") or {}
            harvest_synthetic_refs = resolved.get("synthetic_column_refs") or {}
            if harvest_synthetic_refs:
                existing_syn = dict(kwargs.get("synthetic_refs") or {})
                for _sk, _sv in harvest_synthetic_refs.items():
                    existing_syn.setdefault(_sk, _sv)
                kwargs["synthetic_refs"] = existing_syn
            enrichment_report = resolved["report"]
        except Exception:
            pass

    kwargs.setdefault("relationships", filt_rels)
    result = assemble_import_model(local_desc, model_name=model_name, calcs=calcs,
                                   dim_calcs=dim_calcs, **kwargs)
    if harvest_calc_columns and isinstance(result, dict):
        if _splice_harvest_calc_columns(result.get("parts"), harvest_calc_columns):
            # Re-verify openability after splicing harvested columns so the self-check certifies
            # the final emitted TMDL bytes.
            try:
                _expected = len(connection_parameter_suffixes(local_desc)) or 1
            except Exception:
                _expected = None
            result["report"]["openability_selfcheck"] = check_model_openability(
                result["parts"], expected_endpoints=_expected)
    if enrichment_report is not None and isinstance(result, dict):
        result.setdefault("report", {})["model_objects"] = enrichment_report
    result["report"]["local_import"] = {
        "data_source": "local-csv",
        "matched": matched,
        "unmatched_tables": unmatched,
        "table_count": len(surviving),
        "matched_count": len(matched),
        "extract_guid_fallback": extract_guid_fallback,
        "column_reconcile": column_reconcile,
        **({"materialized_physical_joins": materialized_joins} if materialized_joins else {}),
    }
    return result


def assemble_directlake_model(*, model_name, tables, measures_tmdl, expression_name,
                              directlake_url, relationships_tmdl=None,
                              hierarchies=None, display_folders=None, rls_roles=None,
                              field_parameters=None, schema_name="dbo"):
    """Assemble a DirectLake model from ALREADY-LANDED Delta tables (the fallback path).

    ``tables`` is a list of ``(display_name, delta_table_name, columns_tmdl)`` tuples (the
    caller types ``columns_tmdl`` from the landed Delta schema, e.g. from the land-to-Delta output).
    This reuses the proven import-model generators verbatim, so the produced model matches the
    deployable DirectLake output.

    The optional ``hierarchies`` / ``display_folders`` / ``rls_roles`` arguments carry the
    same RESOLVED model objects as ``assemble_import_model`` (keyed by the caller's display
    names and the landed Delta column names). They default to ``None`` so existing callers
    are unaffected.

    ``field_parameters`` is an ``emit_field_parameters`` result (``{"parts": [(filename, tmdl)],
    "table_names": [...]}``) the caller built from its swap calcs; its tables are injected as
    additive scaffolding (before ``_Measures``, never in relationships). The caller is responsible
    for excluding the consumed swap calcs from ``measures_tmdl``.

    ``schema_name`` is the TARGET LAKEHOUSE schema every landed table lives under (default
    ``"dbo"`` -> byte-identical to prior output). Pass ``None`` / ``""`` for a NON-SCHEMA
    (classic) lakehouse so the entities are addressed without a ``dbo`` qualifier (see
    ``generate_table_tmdl``); a hardcoded ``dbo`` would silently break the binding there.
    """
    parts = {}
    table_names = []
    for disp, delta_name, columns_tmdl in tables:
        parts[f"definition/tables/{disp}.tmdl"] = T.generate_table_tmdl(
            disp, delta_name, columns_tmdl, expression_name, schema_name=schema_name)
        table_names.append(disp)
    if measures_tmdl is not None:
        parts["definition/tables/_Measures.tmdl"] = T.generate_measures_table_tmdl(measures_tmdl)
        table_names.append("_Measures")
    if field_parameters:
        _inject_field_param_tables(parts, table_names,
                                   field_parameters.get("parts") or [],
                                   field_parameters.get("table_names") or [])
    parts["definition/expressions.tmdl"] = T.generate_expressions_tmdl(expression_name, directlake_url)
    if relationships_tmdl:
        parts["definition/relationships.tmdl"] = relationships_tmdl
    role_names = _apply_enrichment(parts, hierarchies=hierarchies,
                                   display_folders=display_folders, rls_roles=rls_roles)
    parts["definition/model.tmdl"] = T.generate_model_tmdl(
        table_names, expression_name, role_names=role_names or None)
    parts["definition/database.tmdl"] = T.generate_database_tmdl()
    parts["definition.pbism"] = T.generate_pbism()
    parts[".platform"] = T.generate_platform(model_name)
    T.stabilize_lineage_tags(parts)
    return {"parts": parts}


def fabric_definition_payload(parts):
    """Convert a parts dict into the Fabric *Update Definition* request body.

    Each text or binary definition part becomes ``{"path": ..., "payload": <base64>,
    "payloadType": "InlineBase64"}``. Post this as ``{"definition": {"parts": [...]}}`` to
    ``POST /v1/workspaces/{ws}/semanticModels`` (createOrUpdate) or the updateDefinition endpoint.
    """
    return {
        "definition": {
            "parts": [
                {"path": path, "payload": T.encode(text), "payloadType": "InlineBase64"}
                for path, text in parts.items()
            ]
        }
    }


def _win_long_path(path):
    r"""Return a Windows extended-length (``\\?\``) form of *path* so a write is not bound by the
    260-char ``MAX_PATH`` limit; a no-op off Windows, on falsy input, and on an already-prefixed path.

    A rebuilt PBIR report nests deeply
    (``<report>.Report/definition/pages/<page>/visuals/<visual>/visual.json``), so a long output root
    can push a file past ``MAX_PATH`` -- where the OS raises a cryptic ``WinError`` / ``FileNotFound``
    mid-write. The ``\\?\`` prefix lifts the limit to ~32,767, but it also DISABLES all path
    normalisation, so the path must be **absolute** and use **backslashes only** -- ``os.path.abspath``
    guarantees both on Windows. A UNC path takes the ``\\?\UNC\server\share`` form. Callers keep the
    CLEAN path in any returned/reported value and pass this form only to the OS call itself.
    """
    import os
    if os.name != "nt" or not path:
        return path
    ap = os.path.abspath(path)
    if ap.startswith("\\\\?\\"):
        return ap
    if ap.startswith("\\\\"):  # UNC:  \\server\share  ->  \\?\UNC\server\share
        return "\\\\?\\UNC\\" + ap[2:]
    return "\\\\?\\" + ap


PLATFORM_NAME_MARKER = ".tableau-use-platform-name"


def write_model_folder(parts, dest_dir):
    """Write a parts dict to ``dest_dir`` (a ``<Name>.SemanticModel`` folder). Returns paths."""
    import os
    written = []
    for rel_path, text in parts.items():
        full = os.path.join(dest_dir, rel_path.replace("/", os.sep))
        lp = _win_long_path(full)  # lift MAX_PATH for the deep PBIR/TMDL write; clean path is reported
        os.makedirs(os.path.dirname(lp), exist_ok=True)
        if isinstance(text, (bytes, bytearray)):
            # a binary part (e.g. a packaged dashboard image PNG under StaticResources) -- write raw
            with open(lp, "wb") as fh:
                fh.write(text)
        else:
            with open(lp, "w", encoding="utf-8") as fh:
                fh.write(text)
        written.append(full)
    return written


def build_thin_report_parts(model_name, *, report_name=None, page_display="Overview"):
    """Build a minimal, **openable** PBIR report bound by *relative path* to a sibling
    ``<model_name>.SemanticModel`` folder.

    The report has one empty page — it exists only so the ``.pbip`` opens in Power BI Desktop;
    the semantic model is the deliverable. Full worksheet/dashboard rebuild is the v2 viz seam
    (see ``twb_to_pbir.migrate_twb_to_pbir``). All ``$schema`` values come from ``twb_to_pbir`` so
    they are always the versions Desktop accepts.
    """
    try:
        from . import twb_to_pbir as R
    except ImportError:
        import twb_to_pbir as R
    report_name = report_name or model_name
    parts = {}
    parts["definition.pbir"] = R._dumps({
        "$schema": R.SCHEMA_DEFINITION_PROPERTIES,
        "version": "4.0",
        "datasetReference": {"byPath": {"path": f"../{model_name}.SemanticModel"}},
    })
    parts["definition/version.json"] = R._dumps({"$schema": R.SCHEMA_VERSION, "version": "2.0.0"})
    parts["definition/report.json"] = R._dumps(R.report_json_part())
    parts[".platform"] = R._dumps({
        "$schema": R.SCHEMA_PLATFORM,
        "metadata": {"type": "Report", "displayName": report_name},
        "config": {"version": "2.0", "logicalId": "00000000-0000-0000-0000-000000000000"},
    })
    R._emit_page(parts, "page1", page_display, [])
    parts["definition/pages/pages.json"] = R._dumps({
        "$schema": R.SCHEMA_PAGES, "pageOrder": ["page1"], "activePageName": "page1"})
    return parts


def build_swap_report_parts(model_name, specs, *, report_name=None,
                            page_display="Self-Service Table"):
    """Build a PBIR report whose single page is a **field-parameter-driven self-service table**:
    dynamic dimension columns + dynamic measure columns (one ``fieldParameters`` slot per Tableau
    swap parameter) plus a field-picker ``listSlicer`` per parameter.

    ``specs`` come from ``emit_field_parameters`` (surfaced as
    ``report["field_parameters"]["specs"]``). With no usable specs this returns the thin one-page
    shell, so non-swap models are unaffected. Schema versions match what a current Power BI Desktop
    stamps for a field-parameter report (see ``twb_to_pbir.SCHEMA_*_FP``) -- the expansion only
    renders at those versions; the thin shell's 1.0.0 set stays as-is.
    """
    try:
        from . import twb_to_pbir as R
    except ImportError:
        import twb_to_pbir as R
    usable = [s for s in (specs or []) if (s.get("entries") or [])]
    if not usable:
        return build_thin_report_parts(model_name, report_name=report_name)
    report_name = report_name or model_name
    parts = {}
    parts["definition.pbir"] = R._dumps({
        "$schema": R.SCHEMA_DEFINITION_PROPERTIES,
        "version": "4.0",
        "datasetReference": {"byPath": {"path": f"../{model_name}.SemanticModel"}},
    })
    parts["definition/version.json"] = R._dumps({"$schema": R.SCHEMA_VERSION, "version": "2.0.0"})
    parts["definition/report.json"] = R._dumps(R.report_json_part_fp())
    parts[".platform"] = R._dumps({
        "$schema": R.SCHEMA_PLATFORM,
        "metadata": {"type": "Report", "displayName": report_name},
        "config": {"version": "2.0", "logicalId": "00000000-0000-0000-0000-000000000000"},
    })
    page_name = R.build_field_parameter_page(parts, usable, display_name=page_display)
    parts["definition/pages/pages.json"] = R._dumps({
        "$schema": R.SCHEMA_PAGES_FP, "pageOrder": [page_name], "activePageName": page_name})
    return parts


# The .pbip pointer's $schema — Power BI Desktop rejects the project if this is wrong.
PBIP_PROPERTIES_SCHEMA = ("https://developer.microsoft.com/json-schemas/fabric/"
                          "pbip/pbipProperties/1.0.0/schema.json")


def write_local_pbip(parts, dest_dir, *, model_name, report_name=None, report_parts=None,
                     swap_specs=None, project_name=None, report_display_name=None):
    """Write an **openable** Power BI project (``.pbip``) under ``dest_dir``:

    - ``<model_name>.SemanticModel/`` — the TMDL model (from ``parts``)
    - ``<report_name>.Report/``       — a report bound *by path* to that model (thin one-page
      shell by default; pass ``report_parts`` to supply a real rebuilt report, or ``swap_specs`` to
      auto-emit a field-parameter self-service page)
    - ``<project_name>.pbip``         — the project pointer (correct ``pbipProperties/1.0.0`` schema)

    Double-click the ``.pbip`` to open it in Power BI Desktop. The semantic model is fully
    functional on its own. When the model has field-parameter (swap) tables, pass their
    ``swap_specs`` (``report["field_parameters"]["specs"]``) and the report becomes a working
    self-service table (dynamic dimension + measure columns) instead of an empty shell; an explicit
    ``report_parts`` always wins. ``project_name`` names the ``.pbip`` pointer file only and
    defaults to ``model_name`` (so existing callers are unchanged); pass it to name the project
    after the source asset -- e.g. a rebuilt workbook whose embedded model differs from the workbook
    name. Returns the .pbip path.
    """
    import json
    import os
    try:
        from .openability_gate import unsupported_desktop_table_names
    except ImportError:
        from openability_gate import unsupported_desktop_table_names
    unsupported_tables = unsupported_desktop_table_names(parts)
    if unsupported_tables:
        raise ValueError(
            "Power BI Desktop rejects unsupported table name(s) %s; rename the source "
            "relation (for example to 'Metrics') before requesting a local PBIP. "
            "The PBIP was not written." % ", ".join(repr(t) for t in unsupported_tables))
    report_name = report_name or model_name
    project_name = project_name or model_name
    write_model_folder(parts, os.path.join(dest_dir, f"{model_name}.SemanticModel"))
    if report_parts is None:
        if swap_specs:
            report_parts = build_swap_report_parts(model_name, swap_specs, report_name=report_name)
        else:
            report_parts = build_thin_report_parts(model_name, report_name=report_name)
    if report_display_name is not None:
        report_parts = dict(report_parts)
        platform = json.loads(report_parts[".platform"])
        platform["metadata"]["displayName"] = report_display_name
        report_parts[".platform"] = json.dumps(platform, indent=2)
    write_model_folder(report_parts, os.path.join(dest_dir, f"{report_name}.Report"))
    os.makedirs(_win_long_path(dest_dir), exist_ok=True)
    pbip_path = os.path.join(dest_dir, f"{project_name}.pbip")
    with open(_win_long_path(pbip_path), "w", encoding="utf-8") as fh:
        json.dump({
            "$schema": PBIP_PROPERTIES_SCHEMA,
            "version": "1.0",
            "artifacts": [{"report": {"path": f"{report_name}.Report"}}],
            "settings": {"enableAutoRecovery": True},
        }, fh, indent=2)
    return pbip_path


def migrate_tds_to_semantic_model(tds_text, *, model_name, calcs=None, dim_calcs=None,
                                  relationships=None,
                                  hierarchies=None, display_folders=None, rls_roles=None,
                                  date_table=True, mark_as_date=True, flatfile_path=None,
                                  approved_calc_dax=None, date_range=None, select=None,
                                  parameters=None, table_calc_usages=None, descriptor=None,
                                  emit_linguistic=False, calc_outer_aggs=None,
                                  scatter_keys=None, storage_decision=None,
                                  colour_palettes=None, semantic_colours=False,
                                  date_usage=None, date_usage_by_island=None,
                                  row_count_tables=None, month_trunc_cols=None):
    """One-call convenience: parse ``.tds``/``.twb`` text and assemble the Import/DirectQuery model.

    ``calcs`` are the MEASURE-role calculated fields and ``dim_calcs`` the DIMENSION/row-level ones
    (translated via column mode into DAX calculated columns); both pass straight through to
    ``assemble_import_model`` and default to ``None`` so existing callers are byte-for-byte unchanged.

    Model objects (hierarchies, display folders, RLS roles) are AUTO-DERIVED from the
    ``.tds`` and resolved against the rebuilt model, then emitted as TMDL. A caller can
    override any of the three by passing a resolved structure explicitly (in which case no
    auto-derivation runs); passing nothing reproduces the original, un-enriched behavior
    for datasources that have no such objects.

    Table **relationships** are likewise auto-wired: the joins ``parse_tds`` infers from the
    ``.tds`` ``<object-graph><relationships>`` (already resolved to emitted model columns) are
    emitted as TMDL when ``relationships`` is ``None``. Pass an explicit list (including ``[]``)
    to take full control and skip the auto-wiring -- so ``[]`` deliberately emits no relationships.

    ``select`` chooses which datasource to rebuild from a multi-datasource workbook (caption / name,
    case-insensitive); the ``Parameters`` pseudo-datasource is always skipped.

    ``parameters`` are the Tableau parameter descriptors. They default to ``None``, in which case
    they are AUTO-PARSED from ``tds_text`` (``parse_parameters``), so a field-swap calc becomes a
    field-parameter table and a value/what-if scalar reference becomes a what-if table + measure
    (see ``assemble_import_model``). Pass an explicit list (including ``[]``) to override; ``[]``
    disables parameter wiring entirely (swap/param calcs fall back to stubs).

    ``approved_calc_dax`` (``{calc_name: dax}``, case-insensitive) flips human-approved assisted
    suggestions into real measures (see ``_measures_part``). On a first pass omit it: the report's
    ``assisted_suggestions`` lists every idiom match for review; re-run with the approved subset to
    emit them. A cross-calc reference lookup is built from the FULL ``.tds`` (captions + internal
    ``Calculation_*`` names) so an argmax calc that points at a separate "max" calc resolves.

    ``descriptor`` optionally supplies a pre-built parse (e.g. a ``combine_descriptors`` union of a
    workbook's several embedded datasources). When given, the internal ``parse_tds`` is skipped and
    the model is built from it verbatim -- so every relation across every combined island lands in the
    ONE model. ``None`` (default) re-parses ``tds_text`` as before, so existing callers are unchanged.

    ``emit_linguistic`` (default ``False``) opts in to a Power BI Q&A ``cultureInfo`` part built from
    the Tableau field captions (``scripts/linguistic.py``): a ``definition/cultures/<lang>.tmdl`` part
    plus a ``ref cultureInfo`` line on ``model.tmdl``. It is OFF by default because a malformed culture
    file fails MODEL LOAD; certify the byte-shape once in Power BI Desktop / Tabular Editor before
    turning it on. When on but no caption differs from its model column, nothing is written and the
    output is byte-identical.
    """
    if descriptor is None:
        descriptor = parse_tds(tds_text, select)
    if relationships is None:
        relationships = descriptor.get("relationships") or []
    if parameters is None:
        try:
            parameters = parse_parameters(tds_text)
        except Exception:
            parameters = []
    try:
        calc_lookup = _calc_lookup_from(extract_calcs(tds_text, select))
    except Exception:
        calc_lookup = _calc_lookup_from(calcs)
    enrichment_report = None
    harvest_calc_columns = {}
    harvest_synthetic_refs = {}
    if hierarchies is None and display_folders is None and rls_roles is None:
        parsed = T.parse_model_objects(tds_text)
        resolve = build_m_field_resolver(descriptor)
        resolve = T.make_case_insensitive_resolver(
            resolve, _build_ci_field_index(descriptor, resolve))
        data_tables = [_table_display(r) for r in descriptor.get("relations", [])
                       if r.get("kind") in ("table", "custom_sql") and r.get("columns")]
        resolved = T.resolve_model_objects(parsed, resolve, calcs=calcs,
                                            data_tables=data_tables, parameters=parameters)
        hierarchies = resolved["hierarchies"]
        display_folders = resolved["display_folders"]
        rls_roles = resolved["roles"]
        harvest_calc_columns = resolved.get("calc_columns") or {}
        # The synthetic columns (Groups, Bins, Sets) are spliced onto their home table AFTER
        # assembly, so a calc that references one stubs with ``unresolved/ambiguous field``. Hand
        # them to the assembler as a SEED for the sibling-calc fix-point, which already exists for
        # exactly this condition. Nothing here reaches the descriptor, so the M query is untouched.
        harvest_synthetic_refs = resolved.get("synthetic_column_refs") or {}
        enrichment_report = resolved["report"]
    # Workbook table calcs (quick table calcs + addressing-bearing field calcs) are recovered from
    # the document text so the model build can emit them as faithful measures. A bare ``.tds`` has no
    # worksheets, so this is ``[]`` there and the build is byte-for-byte unchanged; only a ``.twb``
    # workbook yields usages. Guarded -- a parse hiccup must never break the model build.
    #
    # A caller may pass ``table_calc_usages`` explicitly to OVERRIDE this auto-extraction. That is
    # how the estate's published-datasource rebuild reaches local==live parity: the model schema
    # comes from the published ``.tds`` (which has no worksheets), but the table-calc addressing
    # lives in the WORKBOOK, so the orchestrator extracts the usages from the ``.twb`` and threads
    # them here. ``None`` keeps the auto-extraction; ``[]`` deliberately disables table calcs.
    if table_calc_usages is None:
        try:
            table_calc_usages = extract_table_calc_usages(tds_text)
        except Exception:
            table_calc_usages = []
    # Per-calc OUTER AGGREGATION from the workbook's pill tokens (``[max:Calculation_..:qk]``), so a
    # parameter-driven row-level calc consumed under one aggregation rebuilds as a faithful AGGX
    # measure (see ``translate_aggregated_param_row_calc``). Same auto-extract/override contract as
    # ``table_calc_usages``: ``None`` -> auto-extract (``{}`` for a bare ``.tds`` -> byte-identical);
    # a caller may pass a map explicitly. Guarded -- a parse hiccup never breaks the build.
    if calc_outer_aggs is None:
        try:
            calc_outer_aggs = extract_calc_outer_aggs(tds_text, include_mixed=True)
        except Exception:
            calc_outer_aggs = {}
    # Relations the workbook implicitly ROW-COUNTS via an object-id COUNT pill ("Count of Orders").
    # Same auto-extract/override contract as ``table_calc_usages``: ``None`` -> auto-extract (``[]``
    # for a bare ``.tds``, which has no worksheets -> byte-identical); a caller may pass a list
    # explicitly, which is how the published-datasource rebuild would reach parity (the schema comes
    # from the ``.tds``, the pills live in the ``.twb``). Guarded -- a parse hiccup never breaks the
    # build, it only means no row-count measure is synthesised, exactly as before.
    if row_count_tables is None:
        try:
            row_count_tables = extract_implicit_count_tables(tds_text)
        except Exception:
            row_count_tables = []
    result = assemble_import_model(descriptor, model_name=model_name,
                                   calcs=calcs, dim_calcs=dim_calcs, relationships=relationships,
                                   synthetic_refs=harvest_synthetic_refs,
                                   hierarchies=hierarchies, display_folders=display_folders,
                                   rls_roles=rls_roles, date_table=date_table,
                                   mark_as_date=mark_as_date, flatfile_path=flatfile_path,
                                   calc_lookup=calc_lookup, approved_calc_dax=approved_calc_dax,
                                   date_range=date_range, parameters=parameters,
                                   table_calc_usages=table_calc_usages,
                                   row_count_tables=row_count_tables,
                                   calc_outer_aggs=calc_outer_aggs,
                                   scatter_keys=scatter_keys, storage_decision=storage_decision,
                                   colour_palettes=colour_palettes,
                                   semantic_colours=semantic_colours,
                                   date_usage=date_usage,
                                   date_usage_by_island=date_usage_by_island,
                                   month_trunc_cols=month_trunc_cols)
    # Splice harvested Group/Bin/Set calc columns onto their resolved home tables without creating
    # duplicate column declarations.
    harvest_parts = result.get("parts") if isinstance(result, dict) else None
    if harvest_parts and harvest_calc_columns:
        _splice_harvest_calc_columns(harvest_parts, harvest_calc_columns)
    # Q&A linguistic synonyms (OPT-IN, default off): field captions -> a cultureInfo part + a
    # ``ref cultureInfo`` on model.tmdl. Fully additive and byte-identical when off or when no
    # caption differs from its model column. Fail-closed -- a hiccup here must never break the build.
    if emit_linguistic and isinstance(harvest_parts, dict):
        try:
            _ling_fields = _linguistic_fields(descriptor)
            _culture = L.build_linguistic_culture(_ling_fields)
            if _culture:
                harvest_parts["definition/cultures/en-US.tmdl"] = _culture
                _mkey = "definition/model.tmdl"
                if _mkey in harvest_parts and "ref cultureInfo" not in harvest_parts[_mkey]:
                    harvest_parts[_mkey] = (
                        harvest_parts[_mkey].rstrip("\n") + "\n\nref cultureInfo en-US\n")
                if enrichment_report is None:
                    enrichment_report = {}
                enrichment_report["linguistic"] = L.linguistic_audit(_ling_fields)
        except Exception:
            pass
    if enrichment_report is not None:
        result["report"]["model_objects"] = enrichment_report
    return result


def _read_tds_source(source):
    """Return Tableau document XML from a ``.tdsx``/``.tds``/``.twbx``/``.twb`` path, bytes, or XML.

    A ``.tdsx``/``.twbx`` is a zip whose inner ``.tds``/``.twb`` is extracted; a ``.tds``/``.twb``
    file is read as UTF-8 (BOM tolerant). A string that is already XML (or contains newlines, so it
    can't be a path) is returned as-is, so callers can pass a path **or** the text they already have.
    For a workbook document the datasource is selected downstream by ``parse_tds``/``extract_calcs``.
    """
    import os
    try:
        from . import fetch_tds as F
    except ImportError:
        import fetch_tds as F
    if isinstance(source, (bytes, bytearray)):
        raw = bytes(source)
        return F.inner_doc_from_zip(raw) if F.is_zip(raw) else raw.decode("utf-8-sig")
    if isinstance(source, str) and "\n" not in source and "<" not in source and os.path.isfile(source):
        with open(source, "rb") as fh:
            raw = fh.read()
        return F.inner_doc_from_zip(raw) if F.is_zip(raw) else raw.decode("utf-8-sig")
    return source  # already .tds/.twb XML text


# Native (no-copy / CDC) cutover guidance per source connector -- advisory ONLY; the offline skill
# never executes it. Keyed by Tableau connection class, with a scheduled-copy fallback note.
_NATIVE_CUTOVER = {
    "databricks": "Databricks Unity Catalog table -> Fabric OneLake shortcut (live, zero-copy).",
    "snowflake": ("Snowflake -> Fabric mirroring (CDC replica) or a OneLake shortcut to an external "
                  "Delta location; keeps the lakehouse in sync without a manual copy."),
    "azure_sqldb": "Azure SQL Database -> Fabric mirroring (near-real-time CDC).",
    "sqlserver": "SQL Server -> Fabric mirroring where supported, else a scheduled pipeline copy.",
    "synapse": "Azure Synapse -> Fabric mirroring / shortcut to the underlying ADLS Delta.",
    "azuresynapse": "Azure Synapse -> Fabric mirroring / shortcut to the underlying ADLS Delta.",
}
_NATIVE_CUTOVER_DEFAULT = ("No native shortcut/mirror for this connector -- land via a scheduled "
                           "pipeline or the VDS snapshot pull below.")


def _landing_bind_target(facts):
    """A credential-free Fabric bind target for one source connection's facts dict."""
    return connection_details_for_bind({
        "connection_class": facts.get("connection_class"),
        "server": facts.get("server"),
        "database": facts.get("database"),
        "auth_method": facts.get("auth_method"),
    })


def directlake_landing_plan(descriptor, *, calcs=None, target_lakehouse="h1_ultrastore",
                            datasource_name=None, decision=None):
    """Credential-free plan to land a *fallback* datasource as Delta + rebuild it as DirectLake.

    This is the explicit lakehouse OPTION for the shapes the default-direct rebuild can't do safely
    (a single cross-engine ``join``/``union`` relation, unfoldable custom SQL, an unknown connector,
    a table with no resolvable columns, or a multi-connection table that can't be routed upstream).
    It emits NO credentials and runs NO network calls -- it is a structured hand-off an executor
    (a land-to-Delta executor) acts on. Returns a JSON-serializable dict:

    * ``tables`` -- per source table: the slugified ``{datasource}_{table}`` Delta name (matching
      the land-to-Delta naming), its source connection facts (class / server / database / schema / warehouse /
      http_path), a credential-free ``bind_target``, and its column inventory (name + type). Types
      here are the Tableau-derived hints; they MUST be reconciled against the LANDED Delta schema.
    * ``relationships`` -- the inferred table->table joins (rebuilt as model relationships, not a
      pre-joined table).
    * ``native_cutover`` -- per distinct connector, the no-copy shortcut / CDC-mirror option so a
      user can choose a live cutover instead of a snapshot copy.
    * ``landing_mechanism`` -- how a snapshot lands (VDS pull on the Tableau PAT).
    * ``calc_inventory`` -- the calculated fields (when ``calcs`` is supplied) to re-author as DAX.

    ``decision`` overrides the storage-mode decision used for ``fallback``/``reason`` (the caller
    already computed it); otherwise it is recomputed from ``descriptor``.
    """
    ds_name = datasource_name or descriptor.get("datasource_name") or "datasource"
    decision = decision or select_storage_mode(descriptor)
    multi = (descriptor.get("named_connection_count") or 1) > 1

    tables_out, classes = [], []
    for rel in descriptor.get("relations", []):
        if rel.get("kind") not in ("table", "custom_sql"):
            continue
        facts = rel.get("connection") if (multi and rel.get("connection")) else descriptor
        cls = facts.get("connection_class") or descriptor.get("connection_class")
        if cls and cls not in classes:
            classes.append(cls)
        display = _table_display(rel)
        cols = [{"name": c.get("model_name") or c.get("remote_name"),
                 "source_column": c.get("remote_name"),
                 "type": c.get("tmdl_type")} for c in (rel.get("columns") or [])]
        tables_out.append({
            "source_table": display,
            "delta_table": T.make_delta_table_name(ds_name, display),
            "connection_class": cls,
            "server": facts.get("server"),
            "database": facts.get("database") or rel.get("catalog"),
            "schema": rel.get("schema") or facts.get("schema"),
            "warehouse": facts.get("warehouse"),
            "http_path": facts.get("http_path"),
            "columns": cols,
            "bind_target": _landing_bind_target(facts),
        })

    native = [{"connection_class": c, "guidance": _NATIVE_CUTOVER.get(c, _NATIVE_CUTOVER_DEFAULT)}
              for c in classes]
    calc_inventory = None
    if calcs:
        calc_inventory = [{"name": c.get("name"), "formula": c.get("formula"),
                           "role": c.get("role")} for c in calcs]

    return {
        "target_lakehouse": target_lakehouse,
        "datasource": ds_name,
        "fallback": decision.get("fallback"),
        "reason": decision.get("rationale"),
        "landing_mechanism": (
            "Snapshot pull via Tableau VizQL Data Service (VDS): one query per table on the same "
            "Tableau PAT (NOT the source credentials); each result is written as a typed Delta "
            "table; column types are reconciled from the LANDED Delta schema, not Tableau metadata."),
        "tables": tables_out,
        "relationships": descriptor.get("relationships") or [],
        "native_cutover": native,
        "calc_inventory": calc_inventory,
    }


def list_workbook_datasources(source):
    """List the selectable datasources in a ``.tds``/``.tdsx``/``.twb``/``.twbx`` (Parameters excluded).

    ``source`` is the same flexible input ``migrate_datasource`` accepts (path / bytes / XML text).
    Returns the lightweight inventory from ``workbook_datasources`` -- ``[{"name", "caption",
    "label", "connection_class", "named_connection_count", "table_count"}]`` -- so an agent can show
    the choices and pass a chosen ``label`` back as ``migrate_datasource(datasource=...)``.
    """
    return workbook_datasources(_read_tds_source(source))


# Tableau's stock 1-per-row field: the classic "Number of Records" or the modern "Count of
# <Table>", both defined as the literal ``1``. Dragging it into a viz auto-SUMs that column of 1s
# to the table's row count. It carries role=measure, so the naive role routing emits a nonsense
# ``measure 'Number of Records' = 1`` -- a measure that ALWAYS returns 1, never the row count.
# Recognised here (stock name + constant-1 formula) so the orchestrator can emit it faithfully as a
# real calculated COLUMN of 1s (int64, summarizeBy sum), matching Tableau's own representation. The
# constant-1 gate keeps this fail-closed: a user field that merely borrows the name but computes
# something else is NOT reclassified.
_COUNT_OF_TABLE_RE = re.compile(r"^count of\s+\S", re.IGNORECASE)


_ROW_LEVEL_CONSTANT_RE = re.compile(r"^-?\d+(?:\.\d+)?$")


def _is_row_level_constant_calc(calc):
    """True for a calc whose formula is a bare numeric LITERAL (``1``, ``0``, ``2.5``).

    Such a calc is row-level: Tableau evaluates it once per row and aggregates it on the shelf, so
    it is faithfully a calculated COLUMN of that constant, never ``measure = k`` (which evaluates
    once and discards the row multiplicity -- ``SUM([Number of Records])`` returns 1 instead of the
    row count). Keyed on the FORMULA only, so a renamed stock row-count field or a hand-written
    ``1`` calc is caught identically.

    LITERALS ONLY, deliberately. A calc that references a PARAMETER is also scalar, but a DAX
    calculated column is materialised at refresh and would freeze against the what-if slicer, so
    those stay on the measure path.
    """
    return bool(_ROW_LEVEL_CONSTANT_RE.match((calc.get("formula") or "").strip()))


def _row_count_column_targets(calc_column_report):
    """Map each row-level CONSTANT calc that landed as a calculated column to its model target.

    The viz layer's implicit-row-count channel binds ``[Number of Records]`` to a COUNTROWS measure.
    When the constant instead lands (faithfully) as a COLUMN of 1s with ``summarizeBy: sum``, that
    channel has no measure to find -- so this surfaces the column as an equally faithful target:
    aggregating it on the shelf reproduces every Tableau aggregation exactly (SUM -> n*k, AVG -> k,
    CNT -> n), which a single COUNTROWS measure cannot do.

    Shape: ``{"columns": {<tableau field>: {"entity", "column"}}, "default_column": {...}}``. The
    default is the stock row-count field when present (that is precisely what the viz layer's
    ``numrec`` kind means); with several constants and no stock name there is nothing to prefer, so
    no default is offered and the channel warns exactly as before.
    """
    columns, default = {}, None
    for row in calc_column_report or []:
        if row.get("status") != "translated":
            continue
        if not _ROW_LEVEL_CONSTANT_RE.match(str(row.get("dax") or "").strip()):
            continue
        name, table = (row.get("column") or "").strip(), row.get("table")
        if not name or not table:
            continue
        target = {"entity": table, "column": name}
        columns[name] = target
        if name.casefold() == "number of records" or _COUNT_OF_TABLE_RE.match(name):
            default = target
    if not columns:
        return {}
    out = {"columns": columns}
    if default is None and len(columns) == 1:
        # A single constant column in the whole model is unambiguous -- a renamed stock row-count
        # field (measured in the corpus as ``1 (Intake)``) still binds.
        default = next(iter(columns.values()))
    if default:
        out["default_column"] = default
    return out


def _is_stock_row_count_calc(calc):
    """True for Tableau's stock 1-per-row row-count field (classic ``Number of Records`` or the
    modern ``Count of <Table>``), identified by its literal ``1`` formula. Fail-closed: any calc
    whose formula is not exactly ``1`` -- even one borrowing the name -- returns False."""
    if (calc.get("formula") or "").strip() != "1":
        return False
    name = (calc.get("name") or "").strip()
    return name.casefold() == "number of records" or bool(_COUNT_OF_TABLE_RE.match(name))


def _split_calcs_by_role(calcs):
    """Partition an ``extract_calcs`` list into ``(measure_calcs, dim_calcs)`` by Tableau role.

    Dimension-role calcs are routed to column mode (DAX calculated columns); everything else
    (measure-role and roleless calcs) stays on the measure path. Roleless calcs default to the
    measure path -- the historical, safe behavior. Returns two new lists; the input is unchanged.

    EXCEPTION: Tableau's stock 1-per-row field (``Number of Records`` / ``Count of <Table>``, formula
    ``1``) carries role=measure but is faithfully a column of 1s, so it is rerouted to column mode --
    otherwise it emits a nonsense ``measure = 1`` (always 1, never the row count). See
    ``_is_stock_row_count_calc`` and the column-mode emission in ``_calc_columns_part``.
    """
    measure_calcs, dim_calcs = [], []
    for c in calcs or []:
        if _is_stock_row_count_calc(c):
            dim_calcs.append(c)          # column of 1s (Sum-aggregated), not measure = 1
        elif (c.get("role") or "").strip().lower() == "dimension":
            dim_calcs.append(c)
        else:
            measure_calcs.append(c)
    return measure_calcs, dim_calcs


# The exact stub reason ``calc_to_dax`` raises when a row-level field is used bare in a measure
# (see calc_to_dax.py, ``_primary``: "bare row-level field [..] not valid in a measure"). Kept in
# sync by ``test_row_level_measure_role_calc_reroutes_to_column`` -- if the message drifts, that
# end-to-end test fails rather than the router silently going inert.
_ROW_LEVEL_IN_MEASURE_REASON = "bare row-level field [..] not valid in a measure"


# Tableau's declared calc datatype -> the translator's 4-value dtype vocabulary. Used to type a
# STUBBED sibling offered to the parameter-dispatcher rescue: the rebuilt SWITCH still runs the
# parser's return-type check across its branches, so a wrong type can only make the dispatcher fall
# back to its existing stub, never emit mistyped DAX. Unknown/absent -> "number", the dominant
# aggregate-measure case and the same default the approved-DAX seeding uses.
_TABLEAU_DTYPE = {
    "boolean": "bool",
    "string": "text",
    "date": "date",
    "datetime": "date",
    "integer": "number",
    "real": "number",
}


def _tableau_dtype(datatype):
    return _TABLEAU_DTYPE.get(str(datatype or "").strip().lower(), "number")


def _dispatcher_provenance(detail):
    """``TranslatedBy`` text for a partially rebuilt parameter dispatcher.

    Names the live branch count AND every selection that still reads blank, in the model file
    itself -- the one artifact a reviewer opening the .pbip actually sees. Without it a rebuilt
    dispatcher looks indistinguishable from a fully faithful one.
    """
    live = list((detail or {}).get("live") or ())
    blank = ["WHEN %s -> [%s]" % (b.get("branch"), b.get("measure"))
             for b in ((detail or {}).get("blank") or ())]
    dropped = ["WHEN %s" % b.get("branch") for b in ((detail or {}).get("dropped") or ())]
    total = len(live) + len(blank) + len(dropped)
    text = f"deterministic (parameter dispatcher; {len(live)} of {total} branches live"
    if blank:
        text += "; blank until its own calc translates: " + ", ".join(blank)
    if dropped:
        text += "; dropped " + ", ".join(dropped)
    return text + ")"


def _reroute_row_level_measure_calcs(measure_calcs, dim_calcs, resolve, *, known_tables,
                                     param_resolver=None, skip_names=None, resolve_for=None,
                                     relationships=None):
    """Move measure-path calcs that are actually ROW-LEVEL onto the calculated-column path.

    Tableau assigns a calc's role by its OUTPUT type, so a purely row-level numeric calc -- e.g.
    ``INT([Dates] % 10000 / 100)`` or ``[Sales] - [Cost]`` -- is labelled a *measure* and sent to
    measure mode, where a bare row-level field reference correctly stubs. Its faithful Power BI form
    is a DAX calculated COLUMN (row context, aggregated in the visual by default -- matching how
    Tableau aggregates such a measure). This ground-truth, fail-closed router moves a calc ONLY when
    the REAL measure translator stubs it with exactly ``_ROW_LEVEL_IN_MEASURE_REASON`` AND the REAL
    column translator produces faithful DAX for it, so:

      * a measure that translates is never touched (it does not hit the reason gate);
      * a calc the column translator cannot render faithfully stays a measure stub, exactly as before;
      * a rerouted calc was, by definition, a bare-row-level *stub* as a measure, so it never seeded
        the ``measure_refs`` cascade -- any measure that referenced it already stubbed and still does
        (no phantom, no regression).

    **Cascade-aware fix-point.** A row-level calc frequently references a *sibling* calc -- a
    boolean dimension flag (``IF [Is CY] THEN [Qty] END``) or two other row-level measure calcs
    (a difference ``[CYQ] - [PYQ]``). The column probe must therefore see the SAME sibling
    ``column_refs`` the ``_calc_columns_part`` builder assembles, and it must ITERATE: a difference
    calc only becomes column-translatable AFTER its two operands have themselves been moved onto the
    column path. So each round rebuilds ``column_refs`` over the *current* dim calcs (originals plus
    everything moved so far) and re-probes the still-measure calcs; a round that moves nothing ends
    the loop. Without both the shared ``column_refs`` and the outer loop the whole downstream cascade
    stays blocked (the historical bug: the probe passed no ``column_refs`` at all).

    The change is strictly additive: each moved calc goes stub -> faithful calculated column. Returns
    ``(new_measure_calcs, new_dim_calcs, rerouted_names)``; with nothing to move the input lists are
    returned unchanged (identity-preserving fast path). ``skip_names`` (case-insensitive) pins a calc
    to the measure path regardless -- used for names already consumed as field parameters, flag
    sources, or given a designated measure landing by the ``approved_calc_dax`` (human-approved /
    second-compiler) tier. ``resolve_for`` (optional ``calc -> resolver | None``) supplies a
    per-calc island-scoped resolver for a multi-datasource workbook; when ``None`` every calc uses the
    single global ``resolve`` (byte-identical to the pre-cascade behaviour). ``relationships`` (the
    model's inferred join graph) is threaded into the column probe so a genuinely CROSS-TABLE row-level
    calc -- e.g. ``DATEDIFF('month', [Close Date], [Created Date])`` where the two dates live on two
    related tables -- reroutes to a faithful calculated column via the ``LOOKUPVALUE`` flip (the column
    translator pulls the foreign field into the home row along the relationship). With ``relationships``
    omitted the column probe stubs such a calc ``cross-table`` and it stays a measure (fail-closed /
    byte-identical to the pre-relationship behaviour).
    """
    skip_lower = {(s or "").strip().lower() for s in (skip_names or set())}
    kt = set(known_tables or ())

    def _rc(calc):
        if resolve_for is not None:
            rr = resolve_for((calc or {}).get("datasource"))
            if rr is not None:
                return rr
        return resolve

    # Sibling-anchored variant: pins an ambiguous system-field caption to a table a unique sibling in
    # the SAME calc resolves (e.g. the corpus ``Days to Close = DATEDIFF('day', [Close Date],
    # [Created Date])`` -- ``[Close Date]`` is unique -> pins Intake -> the ambiguous ``[Created Date]``
    # anchors to Intake, so both probes below see a same-record row-level calc). Fail-closed /
    # byte-identical where nothing anchors; base ``_rc`` stays un-anchored.
    _arc = _anchoring_rc(_rc)
    keep = list(measure_calcs or [])
    cur_dims = list(dim_calcs or [])
    moved_names = []
    changed = True
    while changed:
        changed = False
        # Rebuild the sibling map over the CURRENT dim calcs each round: a calc moved in an earlier
        # round becomes a resolvable reference target for a later one (the fix-point that unlocks a
        # difference-of-calcs cascade). Shares ``_build_column_refs`` with ``_calc_columns_part``.
        col_refs = _build_column_refs(cur_dims, _arc, kt, relationships=relationships)
        still = []
        for c in keep:
            name = c.get("name") or ""
            formula = c.get("formula", "") or ""
            if not formula or name.strip().lower() in skip_lower:
                still.append(c)
                continue
            # Anchor ONCE and feed BOTH probes the same resolver: the measure probe must see the
            # sibling-anchored binding to hit the row-level-in-measure gate, and the column probe must
            # emit against that same binding -- otherwise the reroute's first (measure) probe would
            # stub for a different reason and never reach the column form.
            rr = _arc(c)
            mdax, mreason, _ = translate_tableau_calc_to_dax(
                formula, rr, param_resolver=param_resolver, known_tables=kt)
            if mdax is None and mreason == _ROW_LEVEL_IN_MEASURE_REASON:
                cdax, _creason, _ctables = translate_tableau_calc_to_column_dax(
                    formula, rr, known_tables=kt, column_refs=col_refs,
                    relationships=relationships)
                if cdax is not None:
                    cur_dims.append(c)
                    moved_names.append(name)
                    changed = True
                    continue
            still.append(c)
        keep = still
    if not moved_names:
        return measure_calcs, dim_calcs, []
    return keep, cur_dims, moved_names


def _extract_local_csv(source, model_name, write_to):
    """Auto-extract ``source``'s embedded ``.hyper`` to one local CSV per table.

    Lazily imports the optional ``hyper_reader`` (which itself lazily imports ``tableauhyperapi``),
    so the core stays stdlib-only. CSVs land in ``<write_to>/<model_name>.Data`` when ``write_to`` is
    given, else a temp dir. Returns ``{table_name: csv_path}``.
    """
    import os
    import tempfile
    try:
        from . import hyper_reader as _hr
    except ImportError:
        import hyper_reader as _hr
    if not (isinstance(source, (str, os.PathLike)) and os.path.exists(os.fspath(source))):
        raise ValueError(
            "local_data=True (or a .hyper/.tdsx/.twbx path) requires `source` to be a path to a "
            "file with an embedded extract; pass an explicit {table: csv} dict or a CSV directory "
            "for in-memory / live sources.")
    out_dir = (os.path.join(write_to, f"{model_name}.Data") if write_to
               else tempfile.mkdtemp(prefix="tableau_poc_data_"))
    mapping = _hr.extract_to_csv(source, out_dir)
    return {name: info["csv_path"] for name, info in mapping.items()}


def _resolve_local_csv_paths(local_data, *, source, model_name, write_to):
    """Resolve ``local_data`` to ``({table_name: csv_path}, extracted_by_engine)``.

    ``local_data`` may be a dict (used as-is), a directory of ``*.csv`` (keyed by file stem), a
    single ``.csv`` path, a ``.hyper`` / ``.tdsx`` / ``.twbx`` path (auto-extracted), or ``True`` to
    auto-extract the ``source`` argument's embedded ``.hyper``.
    """
    if isinstance(local_data, dict):
        return dict(local_data), False
    if local_data is True:
        return _extract_local_csv(source, model_name, write_to), True
    if isinstance(local_data, (str, os.PathLike)):
        path = os.fspath(local_data)
        low = path.lower()
        if os.path.isdir(path):
            return ({os.path.splitext(f)[0]: os.path.abspath(os.path.join(path, f))
                     for f in sorted(os.listdir(path)) if f.lower().endswith(".csv")}, False)
        if low.endswith(".csv"):
            return {os.path.splitext(os.path.basename(path))[0]: os.path.abspath(path)}, False
        if low.endswith((".hyper", ".tdsx", ".twbx")):
            return _extract_local_csv(path, model_name, write_to), True
    raise ValueError(
        "local_data must be a {table: csv} dict, a directory of CSVs, a .csv path, a "
        ".hyper/.tdsx/.twbx path, or True to auto-extract the source's embedded .hyper")


def _sibling_package_for(packaged_source):
    """If ``packaged_source`` is a bare ``.tds``/``.twb`` file path whose bundled data lives in a
    same-stem, same-directory ``.tdsx``/``.twbx`` package, return that sibling package path; else
    ``None``.

    The estate can discover a datasource as a bare ``.tds`` (schema + only a RELATIVE flat-file
    reference) while the real DATA bytes are bundled in its ``.tdsx`` twin -- e.g. a live pull that
    landed both, or an upload deduped down to the ``.tds``. Recovering the sibling package lets the
    data come from the ``.tdsx``/``.twbx`` while the descriptor (schema) still comes from the
    ``.tds``. Fail-closed -- never raises; returns ``None`` for bytes, in-memory XML text, or when
    no readable sibling package exists.
    """
    import os as _os
    import zipfile as _zip
    try:
        p = _os.fspath(packaged_source)
    except TypeError:
        return None
    if not isinstance(p, str) or "\n" in p or "<" in p:
        return None  # in-memory XML text / non-path
    try:
        if not _os.path.isfile(p) or _zip.is_zipfile(p):
            return None  # missing, or already a package (handled directly)
    except (OSError, ValueError):
        return None
    stem, ext = _os.path.splitext(p)
    pkg_ext = {".tds": ".tdsx", ".twb": ".twbx"}.get(ext.lower())
    if not pkg_ext:
        return None
    for cand in (stem + pkg_ext, stem + pkg_ext.upper()):
        try:
            if _os.path.isfile(cand) and _zip.is_zipfile(cand):
                return cand
        except (OSError, ValueError):
            continue
    return None


def _archive_path_for(packaged_source):
    """Resolve ``packaged_source`` to a real ``.tdsx``/``.twbx`` path on disk for archive
    introspection, returning ``(path, is_temp)``. Bytes are spilled to a temp file (caller cleans
    up when ``is_temp``); an existing zip path is returned as-is; anything else yields ``(None,
    False)``. Fail-closed -- never raises."""
    import os as _os
    import tempfile as _tf
    import zipfile as _zip
    if isinstance(packaged_source, (bytes, bytearray)):
        if bytes(packaged_source[:2]) != b"PK":
            return None, False
        try:
            fd, tmp = _tf.mkstemp(suffix=".twbx")
            with _os.fdopen(fd, "wb") as fh:
                fh.write(bytes(packaged_source))
            return tmp, True
        except OSError:
            return None, False
    try:
        p = _os.fspath(packaged_source)
    except TypeError:
        return None, False
    if isinstance(p, str) and "\n" not in p and "<" not in p:
        try:
            if _os.path.isfile(p) and _zip.is_zipfile(p):
                return p, False
        except (OSError, ValueError):
            return None, False
    return None, False


_FLAT_FILE_CONNECTORS = frozenset(FLAT_FILE_CLASSES.values())


def _extract_is_only_data(descriptor, decision):
    """True when a FLAT-FILE source's rows exist ONLY in its bundled ``.hyper`` extract.

    A Tableau workbook that was extracted keeps just the AUTHOR's directory on the flat-file
    connection (``C:/Users/<someone>/Downloads``) -- no filename, and the original CSV/Excel is not
    packaged. The emitter therefore has no path to give ``Csv.Document``/``Excel.Workbook`` and writes
    a ``#table(type table [], {})`` stub, so the model opens with **zero rows** while a full ``.hyper``
    sits unread inside the archive.

    Deliberately narrow. It fires only when:

    * the storage decision picked a FLAT-FILE connector (a live DB / SaaS / ODBC rebuild is a real
      upstream and must never be swapped for a stale offline snapshot -- SaaS extracts already have
      their own route via ``import_from_extract``), AND
    * the descriptor names no flat file to bind (``flatfile_filename``/``flatfile_path`` absent), so
      the partition is guaranteed to stub, AND
    * the source IS an extract whose relations carry the bundled member that holds their rows.

    Every case it admits is one where today's output is an empty partition, so it can only turn a
    dataless model into a loading one.
    """
    desc = descriptor or {}
    if not desc.get("is_extract"):
        return False
    if (decision or {}).get("connector") not in _FLAT_FILE_CONNECTORS:
        return False
    if desc.get("flatfile_filename") or desc.get("flatfile_path"):
        return False
    rels = [r for r in (desc.get("relations") or [])
            if r.get("kind") in ("table", "custom_sql")]
    return bool(rels) and all(r.get("extract_hyper_member") for r in rels)


def _extract_csv_paths_by_relation(hr, arc_path, descriptor, hyper_members, out_dir):
    """CSV path per RELATION for relations that name their own bundled ``.hyper``, or ``{}``.

    ``parse_tds`` stamps ``extract_hyper_member`` on every table relation an enabled ``<extract>``
    materializes. That provenance is the only reliable way to bind a consolidated workbook's islands:
    Tableau names each single-table extract ``"Extract"."Extract"``, so binding by Hyper table name
    would hand every island the FIRST extract's rows.

    Each distinct member is read ONCE into its own ``out_dir`` subfolder (so identically-named extract
    tables cannot clobber each other on disk) and mapped back to the relations that named it:

    * a member whose extract holds exactly ONE table -> every relation bound to it takes that CSV
      (the anonymous single-table extract, by far the common shape);
    * otherwise each relation is matched to a table of THAT member by normalized name, then by
      Tableau's ``<table>_<32-hex-GUID>`` extract suffix -- unique hits only.

    Returns ``{relation display name: absolute csv path}``, keyed so ``assemble_local_import_model``
    matches every relation exactly, and PINS the same path on each relation as ``extract_csv_path``
    so the binding survives regardless of how the names normalize. Fail-closed and total: returns
    ``{}`` unless EVERY table relation in the descriptor binds, so a partial/ambiguous shape falls
    through to the previous behaviour rather than emitting a model with some islands silently
    mis-pointed.
    """
    import os as _os
    rels = [r for r in (descriptor.get("relations") or [])
            if r.get("kind") in ("table", "custom_sql")]
    if not rels or not all(r.get("extract_hyper_member") for r in rels):
        return {}
    members = {r["extract_hyper_member"] for r in rels}
    if not members.issubset(set(hyper_members)):
        return {}  # descriptor names a member this archive does not carry -> never guess

    out = {}
    for idx, member in enumerate(sorted(members)):
        group = [r for r in rels if r.get("extract_hyper_member") == member]
        stem = _os.path.splitext(_os.path.basename(member))[0].lstrip("#") or f"extract{idx + 1}"
        sub = _os.path.join(out_dir, re.sub(r"[^\w.-]+", "_", stem) or f"extract{idx + 1}")
        try:
            mapping = hr.extract_member_to_csv(arc_path, member, sub)
        except Exception:
            return {}  # unreadable member (missing hyperapi, corrupt extract) -> fall through
        if not mapping:
            return {}
        if len(mapping) == 1:
            only = next(iter(mapping.values()))["csv_path"]
            for rel in group:
                out[_table_display(rel)] = only
                rel["extract_csv_path"] = only
            continue
        index = {_normalize_match_key(k): v["csv_path"] for k, v in mapping.items()}
        for rel in group:
            disp = _table_display(rel)
            path = _match_csv_path(rel, index)
            if not path:
                base = _extract_base_key(_normalize_match_key(disp))
                cands = [p for k, p in index.items()
                         if base and _extract_base_key(k) == base]
                path = cands[0] if len(cands) == 1 else None
            if not path:
                return {}  # cannot bind every relation of this member -> fall through
            out[disp] = path
            rel["extract_csv_path"] = path
    return out


def _materialize_connection_flatfiles(packaged_source, descriptor, dest_dir):
    """``{normalised bundled filename: absolute path}`` for every flat file this datasource carries.

    A FEDERATED datasource joins tables from several connections, and each connection carries its own
    bundled file. The datasource-level ``flatfile_filename`` names only ONE of them, so lifting that
    alone leaves every other connection's tables pointing at their in-archive RELATIVE path -- and
    Power BI refuses a relative ``File.Contents`` outright (*"The supplied file path must be a valid
    absolute path"*), so the model opens and loads nothing at all.

    Measured on a user's ``Date Joins.twbx``: two ``excel-direct`` connections
    (``Sample - Superstore.xlsx`` and ``Book1.xlsx``), only the first landed, and every one of the
    five tables emitted a relative path. The single-connection case never showed it because
    ``_effective_connection`` returns the DESCRIPTOR when there is one connection, and the descriptor
    is exactly where the one absolute path was written.

    Keyed by FILENAME rather than by connection key, because the emitter does not read
    ``descriptor["connections"]`` at all: for a multi-connection source ``_effective_connection``
    hands it ``relation["connection"]``, an inline facts dict. The filename is the one field both
    carry, so it is what the two sides can actually be joined on.

    Fail-closed and never raises: a file that cannot be lifted is simply absent from the map and its
    tables keep their previous (relative) path.
    """
    out = {}

    def _add(fn, directory):
        if not fn:
            return
        key = str(fn).replace("\\", "/").strip().lower()
        if key in out:
            return
        try:
            p = extract_bundled_flatfile(packaged_source, descriptor, dest_dir,
                                         filename=fn, directory=directory or "")
        except Exception:
            p = None
        if p:
            out[key] = p

    conns = (descriptor or {}).get("connections") or {}
    for _k, conn in (conns.items() if isinstance(conns, dict) else enumerate(conns)):
        if isinstance(conn, dict):
            _add(conn.get("flatfile_filename") or conn.get("filename"),
                 conn.get("flatfile_directory") or conn.get("directory"))
    # A relation can carry its own inline connection facts that never appear in ``connections``.
    for rel in (descriptor or {}).get("relations") or []:
        rc = rel.get("connection") if isinstance(rel, dict) else None
        if isinstance(rc, dict):
            _add(rc.get("flatfile_filename") or rc.get("filename"),
                 rc.get("flatfile_directory") or rc.get("directory"))
    return out


def _descriptor_with_connection_flatfile_paths(descriptor, connection_paths):
    """A COPY of ``descriptor`` whose connection facts carry their materialised absolute paths.

    Stamps BOTH ``descriptor["connections"]`` and each ``relation["connection"]`` inline dict, matched
    on the bundled filename. The relation-level stamp is the one that does the work:
    ``_effective_connection`` hands the emitter ``relation["connection"]`` whenever the datasource has
    more than one named connection, so a stamp confined to ``descriptor["connections"]`` is never
    read on exactly the federated shape this exists for.

    Copied rather than mutated because the caller's descriptor is shared with the estate's own
    reporting; stamping in place would leak an absolute build path into records that outlive it.
    """
    if not connection_paths:
        return descriptor

    def _key(d):
        fn = d.get("flatfile_filename") or d.get("filename")
        return str(fn).replace("\\", "/").strip().lower() if fn else None

    def _stamp(d):
        k = _key(d) if isinstance(d, dict) else None
        return dict(d, flatfile_path=connection_paths[k]) if k in connection_paths else d

    out = dict(descriptor)
    conns = descriptor.get("connections") or {}
    if isinstance(conns, dict):
        out["connections"] = {k: _stamp(v) for k, v in conns.items()}
    elif conns:
        out["connections"] = [_stamp(v) for v in conns]
    rels = descriptor.get("relations") or []
    if rels:
        new_rels = []
        for rel in rels:
            rc = rel.get("connection") if isinstance(rel, dict) else None
            if isinstance(rc, dict):
                stamped = _stamp(rc)
                rel = dict(rel, connection=stamped) if stamped is not rc else rel
            new_rels.append(rel)
        out["relations"] = new_rels
    return out


def materialize_bundled_flatfile_data(packaged_source, descriptor, dest_dir, *, model_name="model"):
    """Land a flat-file datasource's BUNDLED data to ABSOLUTE on-disk paths so the emitted Import
    model loads in Power BI Desktop -- a relative ``File.Contents`` path opens but loads nothing
    (*"The supplied file path must be a valid absolute path"*).

    A Tableau ``.tdsx``/``.twbx`` may carry its data in one of two shapes, handled in order:

    1. **Bundled Excel/CSV** -- the original file is packaged under ``Data/``. Lifted out with
       :func:`extract_bundled_flatfile`. Returns ``{"kind": "flatfile", "flatfile_path": <abs>}``.
    2. **Extract** -- the package bundles only a ``.hyper`` (the named Excel/CSV is NOT packaged, so
       step 1 finds nothing). The ``.hyper`` is extracted to one CSV per table via
       :func:`hyper_reader.extract_to_csv`. Returns
       ``{"kind": "csv", "table_csv_paths": {table: <abs csv>}}``.

    When neither applies, returns ``{"kind": None, "reason": <str>}`` so the caller can surface an
    HONEST warning instead of silently emitting an unusable relative path. ``reason`` is one of
    ``"not_flatfile"`` (no ``flatfile_filename``), ``"not_a_package"`` (bare ``.tds``/XML/in-memory
    text -- nothing bundled to lift), ``"hyperapi_unavailable"`` (a ``.hyper`` IS present but the
    optional ``tableauhyperapi`` is not installed), or ``"no_bundled_data"`` (a real package that
    carries neither the named flat file nor a ``.hyper`` -- e.g. fetched without ``includeExtract``).
    Every result also carries ``"hyper_present"`` (bool). The helper is fail-closed and never raises.
    """
    import os as _os
    import tempfile as _tf
    result = {"kind": None, "reason": None, "hyper_present": False,
              "flatfile_path": None, "table_csv_paths": None, "connection_paths": {}}
    # A flat-file source is identified by its bundled filename; an extract-backed source (including a
    # SaaS connector such as Salesforce that has no first-party Power BI rebuild) carries only a
    # .hyper and no named file, so ``is_extract`` also engages the materializer -- step 1 no-ops (no
    # named file to lift) and step 2 extracts the .hyper to CSV.
    _desc = descriptor or {}
    if not _desc.get("flatfile_filename") and not _desc.get("is_extract"):
        result["reason"] = "not_flatfile"
        return result

    # The estate can discover a datasource as a bare .tds (schema only) while its DATA bytes live in
    # a same-stem .tdsx/.twbx twin -- recover that sibling package so the data still lands.
    effective_source = _sibling_package_for(packaged_source) or packaged_source

    # 1. Bundled Excel/CSV: lift the original file out to an absolute path (most faithful).
    try:
        ff = extract_bundled_flatfile(effective_source, descriptor, dest_dir)
    except Exception:
        ff = None
    if ff:
        result.update(kind="flatfile", flatfile_path=ff,
                      connection_paths=_materialize_connection_flatfiles(
                          effective_source, descriptor, dest_dir))
        return result

    # 2. Extract case: the named flat file is not packaged, but a .hyper may be. Resolve a usable
    #    archive path, confirm a .hyper is present, then extract it to CSV (optional dependency).
    arc_path, is_temp = _archive_path_for(effective_source)
    if arc_path is None:
        result["reason"] = "not_a_package"  # bare .tds / XML text / live source: nothing to lift
        return result
    try:
        from . import hyper_reader as _hr
    except ImportError:
        import hyper_reader as _hr
    try:
        try:
            hyper_members = _hr.list_hyper_in_archive(arc_path)
        except ValueError:
            hyper_members = []
        if not hyper_members:
            result["reason"] = "no_bundled_data"
            return result
        result["hyper_present"] = True
        out_dir = dest_dir or _os.path.join(_tf.mkdtemp(prefix="tableau_extract_"),
                                            f"{model_name}.Data")
        # 2a. PROVENANCE binding: each relation may name the exact .hyper member that holds its rows
        #     (parse_tds -> ``extract_hyper_member``). Read those members INDIVIDUALLY and key the
        #     result by the RELATION's own display name, so a consolidated workbook binds every island
        #     to its own extract. Without this, the blind merge below keys by Hyper table name -- and
        #     every single-table Tableau extract is called ``"Extract"."Extract"``, so N islands
        #     collapse onto the first one's data. Falls through untouched when nothing is bound.
        by_relation = _extract_csv_paths_by_relation(_hr, arc_path, _desc, hyper_members, out_dir)
        if by_relation:
            result.update(kind="csv", table_csv_paths=by_relation)
            return result
        try:
            mapping = _hr.extract_to_csv(arc_path, out_dir)
        except _hr.HyperApiUnavailable:
            result["reason"] = "hyperapi_unavailable"
            return result
        table_csv_paths = {name: info["csv_path"] for name, info in mapping.items()}
        if not table_csv_paths:
            result["reason"] = "no_bundled_data"
            return result
        result.update(kind="csv", table_csv_paths=table_csv_paths)
        return result
    except Exception as exc:  # fail-closed: any archive/extract problem keeps behavior unchanged
        result["reason"] = f"extract_error:{type(exc).__name__}"
        return result
    finally:
        if is_temp:
            try:
                _os.remove(arc_path)
            except OSError:
                pass


def migrate_datasource(source, *, model_name, write_to=None, as_pbip=False, datasource=None,
                       descriptor=None,
                       calcs=None, dim_calcs=None, approved_calc_dax=None, date_range=None,
                       local_data=None, packaged_source=None, flatfile_dest_dir=None,
                       local_data_from_extract=False,
                       storage_decision=None, **kwargs):
    """**One call** from a downloaded datasource to everything needed to land it in Fabric.

    ``source`` may be a path to a ``.tdsx``/``.tds``/``.twbx``/``.twb``, raw bytes, or XML text.
    Calculated fields are **auto-extracted** (pass ``calcs`` to override, or ``calcs=[]`` to emit no
    measures). When auto-extracted, calcs are routed by Tableau role: measure-role calcs become
    measures and dimension-role calcs become DAX calculated columns (``dim_calcs``); pass either
    explicitly to take control. Returns ``{"parts", "report", "bind"}`` -- ``bind`` is the
    credential-free connection target from ``connection_details_for_bind`` -- plus, when ``write_to``
    is given, the persisted path:

    * ``as_pbip=False`` (default) writes ``<model_name>.SemanticModel/`` and adds ``"model_dir"``.
    * ``as_pbip=True`` writes an openable ``.pbip`` project and adds ``"pbip"``.

    When ``source`` is a workbook with more than one real datasource, pass ``datasource=`` (caption
    or name) to choose which to migrate; with several present and none chosen this raises
    ``AmbiguousDatasourceError`` listing the options (call ``list_workbook_datasources`` to enumerate
    them). The ``Parameters`` pseudo-datasource is always skipped.

    **Datasource-scoped -- for a whole workbook use ``migrate_workbook``.** This call builds the
    *model* for one datasource; it never rebuilds the workbook's report. To rebuild an entire workbook
    as an openable project -- its embedded datasource(s) AND the report bound to them -- call
    ``migrate_estate.migrate_workbook(source, write_to=...)`` (the single-workbook form of
    ``migrate_estate``). Reach for that whenever the input is a workbook and you want the report, not
    just a datasource model.

    **Default-direct policy.** A datasource is rebuilt in place -- each table bound to its own source
    -- whenever that is safe, INCLUDING a multi-connection federation (Power BI relates the tables in
    the model layer). Only a genuinely-undoable shape (a cross-engine ``join``/``union`` relation,
    unfoldable custom SQL, an unknown connector, or a table with no resolvable columns) is reported as
    a NEEDS-STORAGE-DECISION fallback: this call then returns ``parts={}`` with
    ``report["fallback"]=True`` and the ``report["storage_decision"]`` (default: rebuild
    direct-to-source as Import) instead of raising. DirectLake is an explicit opt-in, never
    auto-selected -- only when the decision is the land-to-Delta option does this write a
    ``report["landing_plan"]`` (see ``directlake_landing_plan``) and, with ``write_to``, a
    ``<model_name>.landing_plan.json`` (``"landing_plan_path"``).

    **Local-POC opt-in (``local_data=``).** For a laptop demo with NO Fabric and NO cloud
    credentials, pass ``local_data`` to build an Import model backed by LOCAL CSV files instead. This
    bypasses the storage-decision fallback entirely (no lakehouse this skill never writes to), so even an
    unmapped connector (S3 / generic ODBC-JDBC / Web Data Connector) yields a clickable model. Accepts:

    * a ``{table_name: csv_path}`` dict;
    * a directory of ``*.csv`` (keyed by file stem) or a single ``.csv`` path;
    * a ``.hyper`` / ``.tdsx`` / ``.twbx`` path, or ``True`` to auto-extract ``source``'s embedded
      ``.hyper`` to CSV (requires the optional ``tableauhyperapi``; CSVs land in
      ``<write_to>/<model_name>.Data`` or a temp dir). The data-binding outcome is recorded under the
      additive ``report["local_import"]`` key.

    Extra keyword args (``relationships``, ``hierarchies``, ``mark_as_date``, ``flatfile_path`` ...)
    pass straight through to ``migrate_tds_to_semantic_model``. Deploy stays a separate, explicit
    step (``deploy_to_fabric.py``) -- this function never touches the network or credentials.
    """
    tds_text = _read_tds_source(source)
    if descriptor is None and datasource is None:
        try:
            available = workbook_datasources(tds_text)
        except Exception:
            available = []
        if len(available) > 1:
            labels = ", ".join(repr(d["label"]) for d in available)
            raise AmbiguousDatasourceError(
                f"workbook has {len(available)} datasources; pass datasource=<caption|name> to "
                f"choose one. Available: {labels}")
    auto_extracted = calcs is None
    if calcs is None:
        try:
            calcs = extract_calcs(tds_text, datasource)
        except Exception:
            calcs = None

    if descriptor is None:
        descriptor = parse_tds(tds_text, datasource)
    decision = select_storage_mode(descriptor, storage_decision=storage_decision)

    # Strict role->mode routing: when calcs were auto-extracted, split off dimension-role calcs to
    # become DAX calculated COLUMNS (column mode) instead of being mis-routed through the measure
    # path. An explicit ``calcs=`` keeps full caller control; pass ``dim_calcs=`` to drive columns.
    def _split_auto_calcs():
        nonlocal calcs, dim_calcs
        if auto_extracted and calcs:
            measures, extracted_dims = _split_calcs_by_role(calcs)
            calcs = measures
            if dim_calcs is None:
                dim_calcs = extracted_dims

    # Flat-file Import (Excel/CSV or extract bundled inside a .tdsx/.twbx): materialize the embedded
    # data to ABSOLUTE on-disk paths so the emitted model LOADS in Power BI Desktop -- a relative
    # File.Contents path opens but loads nothing ("The supplied file path must be a valid absolute
    # path"). A bundled Excel/CSV is lifted out verbatim (``flatfile_path``); an EXTRACT-backed
    # source (only a ``.hyper`` packaged, the original file absent) is read to one CSV per table and
    # routed through the local-CSV Import path (``local_data``). ``packaged_source`` is the original
    # zip when ``source`` is XML text (the workbook path passes the ``.twbx``); ``flatfile_dest_dir``
    # chooses where data lands (else beside the written model). A live DB source carries no
    # flatfile_filename -> no-op. Skipped when the caller already passed flatfile_path/local_data, or
    # when there is nowhere to land data (no write_to and no flatfile_dest_dir).
    _ff_mat = None
    if (local_data is None and decision.get("mode") is not None
            and (descriptor.get("flatfile_filename") or decision.get("import_from_extract")
                 or _extract_is_only_data(descriptor, decision))
            and not kwargs.get("flatfile_path")):
        import os as _os
        _ff_dest = flatfile_dest_dir or (
            _os.path.join(write_to, f"{model_name}.Data") if write_to else None)
        if _ff_dest:
            _ff_mat = materialize_bundled_flatfile_data(
                packaged_source or source, descriptor, _ff_dest, model_name=model_name)
            if _ff_mat.get("kind") == "flatfile":
                kwargs["flatfile_path"] = _ff_mat.get("flatfile_path")
                # A FEDERATED datasource bundles one file PER CONNECTION; the datasource-level path
                # above names only one of them. Stamp each connection's own materialised absolute
                # path so ``_flatfile_path_for(conn)`` resolves it -- without this, every table from
                # any other connection keeps its in-archive RELATIVE path and Power BI loads nothing
                # ("The supplied file path must be a valid absolute path").
                descriptor = _descriptor_with_connection_flatfile_paths(
                    descriptor, _ff_mat.get("connection_paths"))
            elif _ff_mat.get("kind") == "csv":
                local_data = _ff_mat.get("table_csv_paths")
                local_data_from_extract = True

    # Honest record of how bundled data was (or was not) landed -- computed once so the fail-closed
    # fallback below carries it too (the normal path stamps it onto ``result`` further down).
    _ff_report = None
    if _ff_mat is not None:
        _ff_report = {
            "landed": _ff_mat.get("kind") is not None,
            "kind": _ff_mat.get("kind"),
            "reason": _ff_mat.get("reason"),
            "hyper_present": _ff_mat.get("hyper_present", False),
        }

    if local_data is not None:
        # Local-POC path: a CSV-backed Import model regardless of connector; never land-to-Delta.
        _split_auto_calcs()
        # Thread the workbook's parameters so param-driven calcs (CASE [Parameters].[X], what-if
        # selectors, goal-difference measures) translate into real measures instead of stubbing. The
        # main migrate_tds_to_semantic_model path auto-parses these from the source text and builds the
        # param_resolver, but this local-CSV branch assembles straight from the descriptor (no text in
        # hand), so parse + pass them here to reach the same resolver. Fail-closed: a parse error leaves
        # them absent (behaviour unchanged); an explicit caller kwargs['parameters'] (incl. []) wins.
        if "parameters" not in kwargs:
            try:
                kwargs["parameters"] = parse_parameters(tds_text)
            except Exception:
                pass
        # Same gap, same cause, for TABLE-CALC ADDRESSING. A table calculation is an
        # addressing/partitioning expression over the viz rows, and that addressing lives in the
        # workbook's worksheets -- so without it every RANK / WINDOW_ / RUNNING_ calc stubs to ``= 0``.
        # ``migrate_tds_to_semantic_model`` auto-extracts it from the source text; this local-CSV
        # branch bypasses that function entirely, so an EXTRACT-BACKED workbook (a bundled ``.hyper``,
        # which is the common shape) silently lost every table calculation -- measured on a real
        # workbook as 6 rank measures emitting 0, which in turn flattened the row sort and left the
        # conditional-format gradients with nothing to grade. Fail-closed and override-safe, exactly
        # like ``parameters`` above: a parse error leaves it absent, and an explicit caller value
        # (including ``[]`` to disable) always wins.
        if "table_calc_usages" not in kwargs:
            try:
                kwargs["table_calc_usages"] = extract_table_calc_usages(tds_text)
            except Exception:
                pass
        if "calc_outer_aggs" not in kwargs:
            try:
                kwargs["calc_outer_aggs"] = extract_calc_outer_aggs(tds_text, include_mixed=True)
            except Exception:
                pass
        # Same reasoning as ``table_calc_usages`` above: this branch bypasses
        # ``migrate_tds_to_semantic_model``, so without this an EXTRACT-BACKED workbook -- the common
        # shape -- would synthesise no row-count measure and its "Count of <Table>" columns would
        # drop, even though the identical workbook on the non-extract path binds them.
        if "row_count_tables" not in kwargs:
            try:
                kwargs["row_count_tables"] = extract_implicit_count_tables(tds_text)
            except Exception:
                pass
        table_csv_paths, extracted_by_engine = _resolve_local_csv_paths(
            local_data, source=source, model_name=model_name, write_to=write_to)
        result = assemble_local_import_model(
            descriptor, model_name=model_name, calcs=calcs, dim_calcs=dim_calcs,
            table_csv_paths=table_csv_paths, approved_calc_dax=approved_calc_dax,
            date_range=date_range, storage_decision=storage_decision,
            source_xml=tds_text, from_extract=local_data_from_extract or extracted_by_engine, **kwargs)
    elif decision.get("mode") is None or decision.get("import_from_extract"):
        # Genuinely-undoable shape -> needs-storage-decision hand-off (no parts) rather than raising.
        # An extract-backed SaaS source (import_from_extract) whose .hyper did NOT materialize also
        # fails closed here -- there is no honest live model to build for an unmapped connector, so we
        # return the fallback (with the honest flatfile_data) instead of a dataless/broken model.
        # Pass the FULL (un-split) calc list so the landing plan's inventory stays complete.
        return _fallback_result(descriptor, decision, model_name=model_name, calcs=calcs,
                                write_to=write_to, flatfile_data=_ff_report)
    else:
        _split_auto_calcs()
        result = migrate_tds_to_semantic_model(
            tds_text, model_name=model_name, calcs=calcs, dim_calcs=dim_calcs, select=datasource,
            descriptor=descriptor, storage_decision=storage_decision,
            approved_calc_dax=approved_calc_dax, date_range=date_range, **kwargs)

    # Additive, honest record of how flat-file data was (or was not) landed, so a caller -- and the
    # estate orchestrator's warnings -- never silently ship a model that opens but loads no data.
    if _ff_report is not None:
        result.setdefault("report", {})["flatfile_data"] = _ff_report

    try:
        result["bind"] = connection_details_for_bind(descriptor)
    except Exception as exc:  # never fail the migration over the (advisory) bind target
        result["bind"] = {"error": str(exc)}
    if write_to:
        import os
        if as_pbip:
            swap_specs = ((result.get("report") or {}).get("field_parameters") or {}).get("specs")
            result["pbip"] = write_local_pbip(result["parts"], write_to, model_name=model_name,
                                              swap_specs=swap_specs)
        else:
            model_dir = os.path.join(write_to, f"{model_name}.SemanticModel")
            write_model_folder(result["parts"], model_dir)
            result["model_dir"] = model_dir
    return result


def _fallback_result(descriptor, decision, *, model_name, calcs, write_to, flatfile_data=None):
    """Build the ``migrate_datasource`` result for a datasource reported as a storage fallback.

    Returns ``parts={}`` (no semantic model is emitted) with a ``report`` carrying the storage
    decision. A ``landing_plan`` is added ONLY for the explicit land-to-Delta DirectLake opt-in;
    the default needs-storage-decision fallback (and SSAS/XMLA) carry the decision -- whose
    ``manual_followups`` already point at the direct-to-source / semantic-model path -- but no
    landing plan, since neither is an automatic Delta-landing case. When ``write_to`` is given and a
    landing plan was produced, it is also written next to where the model folder would have gone.

    ``flatfile_data`` carries the honest bundled-data record when the fallback is an extract-backed
    source whose data could NOT be materialized (so the caller still sees ``landed: False`` + reason
    instead of a missing key).
    """
    report = {
        "model_name": model_name,
        "storage_decision": decision,
        "fallback": True,
        "tables": [],
        "relationship_confidence": relationship_confidence_manifest(descriptor),
    }
    if flatfile_data is not None:
        report["flatfile_data"] = flatfile_data
    if decision.get("fallback") == FALLBACK_LAND_TO_DELTA:
        report["landing_plan"] = directlake_landing_plan(
            descriptor, calcs=calcs, datasource_name=descriptor.get("datasource_name"),
            decision=decision)
    result = {"parts": {}, "report": report}
    try:
        result["bind"] = connection_details_for_bind(descriptor)
    except Exception as exc:
        result["bind"] = {"error": str(exc)}
    if write_to and report.get("landing_plan"):
        import os
        import json
        os.makedirs(write_to, exist_ok=True)
        lp_path = os.path.join(write_to, f"{model_name}.landing_plan.json")
        with open(lp_path, "w", encoding="utf-8") as fh:
            json.dump(report["landing_plan"], fh, indent=2)
        result["landing_plan_path"] = lp_path
    return result
