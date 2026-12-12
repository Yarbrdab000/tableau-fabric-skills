"""Per-datasource storage-mode auto-selection (pure, XML-free).

Given a normalized Tableau connection *descriptor* (produced by ``connection_to_m.parse_tds``),
decide which Power BI storage mode rebuilds the datasource with the least manual remapping,
or route to an honest **needs-decision** state when a direct-to-upstream rebuild is unsafe.

This module is deliberately pure: it knows nothing about XML or TMDL syntax, only about the
descriptor shape, so the policy is trivially unit-testable. ``connection_to_m`` does the
parsing and M emission; it may *call* this to decide a mode, but never the reverse.

Decision policy (first match wins):

1. Structurally unsafe shape -> no direct mode; route to ``needs-storage-decision``. This is
   NOT triggered by multiple connections per se: a federated source whose tables each resolve to
   their own connection is rebuilt directly (multi-source model + model relationships). It is
   only a ``join``/``union`` relation tree (one logical table spans relations), a multi-connection
   table that can't be routed to a specific upstream, or no resolvable columns.
2. Unknown / unmapped connector class -> needs-storage-decision.
3. Flat file (Excel/CSV) -> Import.
4. Extract enabled -> Import (preserve Tableau snapshot semantics); if the underlying live
   connector is supported, also report ``direct_upstream_available`` so the caller can offer
   live DirectQuery as an explicit alternative.
5. Live relational -> DirectQuery (live-to-live), including a multi-connection federation, where
   each table binds to its OWN upstream and the joins become model relationships.

**DirectLake is OPT-IN ONLY and is never auto-selected or defaulted here.** An unsafe shape does
NOT silently route to land-to-Delta + DirectLake; it routes to ``needs-storage-decision`` -- an
honest flag whose ``recommended_mode`` defaults to Import (rebuild direct-to-source where a
connection can be supplied) and whose follow-ups point at the explicit land-to-Delta + DirectLake
OPT-IN. The land-to-Delta + DirectLake capability stays available, but only when a caller opts in
to it deliberately, never as the automatic fallback for an unresolved or multi-source datasource.

Credentials and on-prem gateway setup are ALWAYS left to the user (security boundary) and
surfaced as ``manual_followups``.
"""
from __future__ import annotations

import re

# Connectors whose M we emit as deploy-ready, doc-verified partitions (never a guessed
# scaffold). Each entry is `(function, connect_style, nav_style)` -- the two style facts are
# what make the emission correct rather than guessed:
#
#   connect_style:
#     "server_database"  -> Fn(#"Server", #"Database")                  (SQL Server protocol family)
#     "server_only"      -> Fn(#"Server", [HierarchicalNavigation=false])  (Oracle: service/SID is
#                            in the server string; flat schema navigation, hierarchy off)
#     "server_warehouse" -> Fn(#"Server", #"Warehouse")                 (Snowflake)
#     "server_httppath"  -> Fn(#"Server", #"HttpPath")                  (Databricks SQL warehouse)
#   nav_style:
#     "schema_item"            -> Source{[Schema=.., Item=..]}[Data]     (flat ADO.NET navigation)
#     "database_schema_table"  -> 3 hops keyed by [Name=.., Kind=..]     (Snowflake + Databricks)
#
# The Microsoft SQL Server TDS-protocol family: every Tableau class here speaks the SQL Server
# wire protocol, so each binds through the SAME emitter -- Sql.Database(#"Server", #"Database")
# with flat [Schema, Item] navigation, DirectQuery-capable. Grouped explicitly so a new Microsoft
# TDS surface is a one-line addition. Verified Tableau connection-class strings:
#   'sqlserver'                     -> Microsoft SQL Server AND Azure SQL Managed Instance
#                                      (Tableau connects to Managed Instance with the SQL Server
#                                      connector, so MI arrives as 'sqlserver').
#   'azure_sqldb'                   -> Azure SQL Database.
#   'azure_sql_dw'                  -> Azure Synapse Analytics, BOTH dedicated and serverless SQL
#                                      pool (the Synapse connector emits one class for either pool).
#   'microsoft_fabric_sql_endpoint' -> Microsoft Fabric Warehouse / Lakehouse SQL analytics endpoint.
# ('sqlserver' / 'azure_sqldb' are confirmed by real .tds; 'azure_sql_dw' /
# 'microsoft_fabric_sql_endpoint' are web-verified -- a wrong class string only causes a safe
# fallback, never wrong M, since the TDS->Sql.Database mapping itself is the verified fact.)
SQL_SERVER_TDS_FAMILY = (
    "sqlserver",
    "azure_sqldb",
    "azure_sql_dw",
    "microsoft_fabric_sql_endpoint",
)

# The Starburst / Trino / Presto SQL-engine family. Power BI ships the official certified
# Starburst connector built-in (GA since Oct 2023; ``DataSourceKind: StarburstPresto``,
# ``StarburstPresto.Contents(Host as text, Port as number, optional options as record)``), plus
# ``StarburstAad.Contents`` for Microsoft Entra ID DirectQuery SSO. Both support Import,
# DirectQuery, 3-hop catalog->schema->table ``[Name, Kind]`` navigation (``[Data]``), and native
# custom SQL via the catalog's ``[NativeData]`` handle (verified directly against Starburst's
# shipped ``StarburstEnterprise.pq`` v5.4.4 connector and Microsoft Learn).
#
# Verified Tableau connection-class strings reaching Starburst Enterprise (SEP) / Galaxy / Trino:
#   'trino_jdbc'            -> Official "Starburst by Starburst" Tableau Exchange .taco connector
#                              (verified: Starburst docs ``<dbclass>trino_jdbc</dbclass>``).
#   'presto'                -> Legacy Tableau built-in Presto connector (commonly used for SEP).
#   'trino'                 -> Explicit Trino connector class.
#   'starburst' (+ variants)-> Explicit Starburst Enterprise / Galaxy / JDBC / ODBC classes.
STARBURST_FAMILY = (
    "starburst",
    "starburst_enterprise",
    "starburst_galaxy",
    "starburst_jdbc",
    "starburst_odbc",
    "trino_jdbc",
    "trino",
    "presto",
)

# Verified facts (Microsoft Power Query M / connector docs):
#  * Sql/PostgreSQL/MySQL/AmazonRedshift.Database take (server, database) + flat [Schema, Item].
#    The whole SQL_SERVER_TDS_FAMILY above binds through Sql.Database on this same shape.
#  * Oracle.Database(server, [options]) is server-only (the M function reference page confirms the
#    signature), and HierarchicalNavigation defaults false, so the flat [Schema, Item] navigation
#    (schema = owner) applies. We set HierarchicalNavigation=false explicitly so the flat selector
#    is correct rather than default-reliant.
#  * Snowflake connector: connection inputs are Server + Warehouse; navigation is
#    database -> schema -> table. (Snowflake.Databases has no M function reference page, so its
#    navigation selectors are doc-informed, but the emitted M has been reconciled against a live
#    Snowflake instance and resolves end-to-end.)
#  * Databricks.Catalogs(host, httpPath, [options]) (official MS doc): navigation is
#    catalog -> schema -> table, and the catalog hop is keyed Kind="Database" -- byte-identical
#    to Snowflake's [Name, Kind] navigation, so it reuses "database_schema_table". The HTTP path
#    is a connection parameter (#"HttpPath") that is not stored portably in the .tds (the user
#    supplies it at bind time); the emitted M has been reconciled against a live Databricks
#    instance and resolves end-to-end.
#  * StarburstPresto.Contents(Host as text, Port as number, [options]) (official MS Learn doc +
#    shipped StarburstEnterprise.pq v5.4.4): navigation is catalog -> schema -> table keyed
#    [Name=.., Kind="Database"|"Schema"|"Table"] (reusing "database_schema_table"), and native
#    Custom SQL drills through the catalog row's ``[NativeData]`` field (not ``[Data]``, which is
#    a synthetic schema navigation table) before calling ``Value.NativeQuery(..., [EnableFolding=true])``.
DIRECT_CONNECTORS = {
    # Microsoft SQL Server TDS family -> Sql.Database(server, database) + flat [Schema, Item].
    **{cls: ("Sql.Database", "server_database", "schema_item") for cls in SQL_SERVER_TDS_FAMILY},
    "postgres":     ("PostgreSQL.Database",     "server_database",  "schema_item"),
    "mysql":        ("MySQL.Database",          "server_database",  "schema_item"),
    "redshift":     ("AmazonRedshift.Database", "server_database",  "schema_item"),
    "oracle":       ("Oracle.Database",         "server_only",      "schema_item"),
    "snowflake":    ("Snowflake.Databases",     "server_warehouse", "database_schema_table"),
    "databricks":   ("Databricks.Catalogs",     "server_httppath",  "database_schema_table"),
    **{cls: ("StarburstPresto.Contents", "server_port", "database_schema_table")
       for cls in STARBURST_FAMILY},
}

# Connectors whose custom-SQL native query is auto-emitted via the catalog drill --
# Source{[Name=<catalog>, Kind="Database"]}[<field>] -> Value.NativeQuery(<handle>, sql) -- because
# that exact shape is verified. The drilled catalog handle exposes the native-query capability; the
# connector's root collection does NOT, so a native query against the root is rejected.
#
#   * databricks -- live-verified 2026-06 (Databricks.Catalogs -> Kind="Database" [Data] drill).
#   * snowflake  -- promoted 2026-08 (#162) (Snowflake.Databases -> Kind="Database" [Data] drill).
#   * starburst family -- verified against StarburstEnterprise.pq v5.4.4 (NativeQueryProperties
#     declares FieldAccess = "NativeData" on [Name=Catalog, Kind="Database"], DefaultOptions =
#     [EnableFolding=true]) and Microsoft Learn Power Query Starburst connector docs.
NATIVE_QUERY_CATALOG_DRILL = {"databricks", "snowflake"} | set(STARBURST_FAMILY)

# Per-connector field access on the drilled ``Kind="Database"`` catalog row for ``Value.NativeQuery``.
# Databricks & Snowflake expose the native-query target on ``[Data]``; Starburst's ``ToCatalogNavigation``
# wraps ``[Data]`` in a custom schema navigation table and exposes the raw ODBC catalog target on
# ``[NativeData]`` (confirmed by ``NativeQueryProperties.NavigationSteps[0].FieldAccess = "NativeData"``).
NATIVE_QUERY_CATALOG_FIELD = {cls: "NativeData" for cls in STARBURST_FAMILY}

# Recognized live connectors that are deliberately NOT auto-emitted yet: their navigation
# selector or required identifiers cannot be verified offline, so emitting a call body would be
# a guess. We pick a mode but mark it not fully supported and emit a clearly-flagged scaffold
# that names the intended connector. Promotion is gated on doc-verified correctness.
PARTIAL_LIVE_CONNECTORS = {
    # GoogleBigQuery.Database([BillingProject=..]) has no M function reference page (the connector
    # doc lists no function reference), so neither the project/dataset/table navigation selectors
    # nor the billing-project vs project mapping in the .tds can be verified from an official
    # source -- it stays a scaffold pending a primary-doc shape or a real BigQuery datasource.
    "bigquery": "GoogleBigQuery.Database",
    # Teradata.Database(server, [options]) has a documented server-only signature, BUT there is no
    # live Teradata navigator in the validation environment to confirm the emitted flat-navigation
    # body actually binds (schema = Teradata database). Rather than ship M that has never resolved
    # against a real instance, Teradata is held as a flagged scaffold (recognized + mode chosen)
    # until a real navigator confirms it -- consistent with "never ship unverified-against-live M".
    "teradata": "Teradata.Database",
}

# Microsoft Analysis Services (SSAS / MSOLAP). This is NOT a relational datasource we rebuild
# into an M partition: the source is ALREADY a tabular/multidimensional semantic model. It needs
# a separate model-migration path (e.g. XMLA / semantic-model import), so we recognize it, route
# it away from both the M emitters and the land-to-Delta pipeline, and flag it explicitly.
ANALYSIS_SERVICES_CLASSES = {"msolap", "sqlserver-analysis-services"}

FLAT_FILE_CLASSES = {
    "excel-direct": "Excel.Workbook",
    "excel": "Excel.Workbook",
    "textscan": "Csv.Document",
    "csv": "Csv.Document",
    # Microsoft Access is a FILE database, not a server: Tableau records it exactly like Excel/CSV
    # (a `<connection class='msaccess' filename='...mdb'>` with plain table relations, and the file
    # bundled inside the .twbx), and Power Query reaches it the same way -- Access.Database over
    # File.Contents. It belongs here rather than in DIRECT_CONNECTORS, which are (server, database)
    # style. Its NAVIGATION differs from a sheet's, so `emit_flatfile_source` branches on it.
    "msaccess": "Access.Database",
}

# Generic ODBC. Unlike the DIRECT_CONNECTORS, an ODBC source has no fixed connector function:
# the driver named in the .tds (or its DSN) is what binds, and a Custom SQL relation passes its
# query straight THROUGH the driver to whatever engine sits behind it -- so the SAME emitter is
# correct regardless of the upstream (e.g. a query engine such as Trino / Starburst / Dremio
# fronting object storage like MinIO). Power Query's generic ``Odbc.Query`` (custom SQL) /
# ``Odbc.DataSource`` (tables) are the faithful targets, engine-agnostic by construction. The
# JDBC sibling class ('genericjdbc') is deliberately NOT here: Power BI has no JDBC connector
# (it cannot load Java drivers), so a JDBC source stays on the land-to-Delta fallback.
ODBC_CLASSES = {"genericodbc"}

# Native Tableau query-engine classes with no first-party Power BI connector (Spark). Starburst,
# Trino, and Presto now route through Power BI's built-in StarburstPresto.Contents connector above
# (STARBURST_FAMILY); Spark remains on the engine-agnostic ODBC emitter (Odbc.Query /
# Odbc.DataSource), Import by default, and NEVER landing in Delta.
NATIVE_ODBC_ENGINES = {"spark"}

# Per-engine default ODBC driver name for NATIVE_ODBC_ENGINES.
NATIVE_ODBC_DRIVER = {
    "spark": "Simba Spark ODBC Driver",
}

# Connector classes a hyper extract may sit over; used only to report whether a live
# alternative exists for an extracted datasource.
_LIVE_CLASSES = set(DIRECT_CONNECTORS) | set(PARTIAL_LIVE_CONNECTORS)



# Tableau relation types that COMBINE other relations into one logical table. They describe a shape,
# not a physical table. Defined HERE (the lower-level module) and imported by the connection parser
# so a new container type is added in ONE place -- ``batch-union`` slipped through precisely because
# the list was duplicated across six call sites.
#
# ``batch-union`` is a WILDCARD union ("Union" with a filename pattern). It differs from a manual
# ``union`` in the one way that defeated every check: it carries NO child ``<relation>`` elements --
# its members are a pattern (``is-recursive`` / ``include-siblings`` / ``path``) resolved at connect
# time -- so neither a type test nor a "has child relations" fallback matched it. It survived as a
# relation beside the extract's own table, the datasource looked like one logical table spanning
# several relations, that was classed structurally unsupported, and the ENTIRE workbook was skipped
# with "needs a storage decision". Measured: a wildcard-union workbook built 0/1 while its
# manual-union twin built 1/1 from identical data.
# A UNION is the subset of those containers that produces ONE table with the SAME columns and MORE
# rows (``Table.Combine``). Tableau files a union's column metadata under the CONTAINER's own name
# (``[Orders.csv+]``), never under its members, so a union's members are row sources, not tables --
# unlike a JOIN, whose members each keep their own ``metadata-record`` parent and are real tables.
UNION_RELATION_TYPES = ("union", "batch-union")
CONTAINER_RELATION_TYPES = ("join",) + UNION_RELATION_TYPES

def connector_spec(cls):
    """Return the ``(function, connect_style, nav_style)`` spec for a fully-supported direct
    connector class, or ``None`` if the class is not auto-emitted (scaffold / flat / unknown)."""
    return DIRECT_CONNECTORS.get((cls or "").lower())


def connector_function(cls):
    """Return the Power Query M function for a connector class (fully-supported or recognized
    scaffold), or ``None`` if the class is unmapped."""
    cls = (cls or "").lower()
    spec = DIRECT_CONNECTORS.get(cls)
    return spec[0] if spec else PARTIAL_LIVE_CONNECTORS.get(cls)

FALLBACK_LAND_TO_DELTA = "land-to-delta-directlake"
# The honest default for an unresolved / undoable shape: no direct-to-source rebuild was safe, so a
# STORAGE DECISION is required. This is NOT DirectLake -- DirectLake (land-to-Delta) is opt-in only
# and is never auto-stamped here. ``recommended_mode`` defaults to Import (rebuild direct-to-source
# where a connection can be supplied); the follow-ups point at the explicit land-to-Delta OPT-IN.
FALLBACK_NEEDS_DECISION = "needs-storage-decision"
# Analysis Services is a finished semantic model, not a datasource to rebuild -- it gets its own
# routing label so callers don't mistake it for the relational needs-decision fallback.
FALLBACK_ANALYSIS_SERVICES = "analysis-services-model-migration"

# Confidence scores (0-100) for the scored recommendation: higher == less manual remapping.
# They rank feasibility, not data quality -- a fully-supported live connector needs the least
# hand-finishing, a flagged scaffold needs more, and a fallback needs the land-to-Delta path.
SCORE_DIRECTQUERY_FULL = 95   # live, fully-supported (server, database) connector
SCORE_IMPORT_FULL = 90        # extract over a fully-supported live source
SCORE_FLAT_FILE = 80          # Excel/CSV Import (still needs a file path)
SCORE_PARTIAL = 60            # recognized connector emitted as a flagged scaffold
SCORE_ODBC = 60              # generic-ODBC custom SQL emitted via Odbc.Query (needs driver + creds)
SCORE_FALLBACK = 30           # no direct rebuild; storage decision required (Import default / opt-in DirectLake)
NATIVE_QUERY_PENALTY = 10     # custom-SQL native query needs a folding review before refresh

_CREDENTIALS_FOLLOWUP = "Configure connection credentials in Fabric (bind links IDs only)."
_GATEWAY_FOLLOWUP = "If the source is on-premises, set up / select a data gateway for the connection."
_NATIVE_QUERY_FOLLOWUP = "Review the preserved custom SQL native query (folding / approval) before refresh."
# Pointer for a needs-decision shape: default to a direct-to-source Import rebuild where a connection
# can be supplied; DirectLake (land-to-Delta) is an explicit OPT-IN, never auto-selected here.
_NEEDS_DECISION_FOLLOWUP = (
    "No safe direct-to-source rebuild for this shape: choose a storage approach. Default -- rebuild "
    "directly as an Import model once a connection can be supplied. Opt-in -- land the source to Delta "
    "and rebuild as DirectLake (never auto-selected; must be chosen deliberately).")
# An extract-backed source on a connector with NO first-party Power BI rebuild (Salesforce and other
# SaaS): the .hyper extract IS a point-in-time snapshot of the data, so we land it as an offline
# Import over the materialized extract (one table per CSV), exactly like a flat-file Import -- rather
# than dying at the unknown-connector needs-decision branch. There is no live upstream to rebuild;
# refreshing means re-exporting the extract.
_EXTRACT_IMPORT_FOLLOWUP = (
    "Extract-backed source with no first-party Power BI connector: imported as an offline snapshot of "
    "the bundled extract (one table per CSV). To refresh, re-export the Tableau extract from the "
    "source, or opt in to land-to-Delta + DirectLake (never auto-selected).")
# Generic ODBC binds through a named driver (or DSN); that driver must be present wherever the
# model runs. It is the SAME driver Tableau already uses, so this is a known quantity, not a new
# dependency -- but Power BI Desktop (authoring) and the on-premises data gateway (refresh) each
# need it installed, so we always surface it.
_ODBC_DRIVER_FOLLOWUP = ("Install the matching ODBC driver where the model runs (Power BI Desktop to "
                         "author, the on-premises data gateway to refresh) -- it is the same driver "
                         "Tableau uses; then set the connection credentials in Fabric.")


def _native_engine_driver_followup(cls, driver):
    """Confirm-required follow-up for a native query engine bound over ODBC. The native .tds did
    not record an ODBC driver name (Tableau used its bundled driver), so we assume a per-engine
    default; the user must confirm it matches the driver actually installed."""
    return (f"{cls.capitalize()}: no first-party Power BI connector exists, so the model binds over "
            f"ODBC using the assumed driver '{driver}'. The .tds did not record an ODBC driver name "
            "(Tableau used its bundled native driver), so confirm this matches the ODBC driver "
            "installed where the model runs (Power BI Desktop to author, the on-premises data "
            "gateway to refresh); adjust the Driver=/Host= clauses to your driver's spelling if "
            "needed, then set the connection credentials in Fabric.")
# Databricks emits a doc-verified function shape, but two values can't be sourced portably from
# the .tds: the SQL-warehouse HTTP path and (depending on the workbook) the Unity Catalog name.
_DATABRICKS_FOLLOWUP = ('Databricks: set the SQL-warehouse HTTP Path parameter (#"HttpPath") and confirm '
                        "the catalog name (mapped from the Tableau database) matches your Unity Catalog catalog.")
# Snowflake stores the compute warehouse as a connection attribute that can be empty in the .tds;
# Snowflake.Databases needs a real warehouse to run queries, so flag it when it's missing.
_SNOWFLAKE_WAREHOUSE_FOLLOWUP = ('Snowflake: the .tds carried no compute warehouse; set the #"Warehouse" '
                                 "parameter to a valid warehouse before refresh.")
# StarburstPresto.Contents ships built-in to Power BI Desktop (Oct 2023+) and Gateway, and requires
# the Starburst ODBC Driver V3 ("Starburst ODBC Driver"; or V2 >= 2.0.15.1021) + an on-premises
# data gateway for Power BI Service / Fabric refresh (Traits = [GatewayRequired = true]).
_STARBURST_FOLLOWUP = (
    'Starburst (StarburstPresto.Contents): install the Starburst ODBC Driver V3 '
    '("Starburst ODBC Driver"; or V2 >= 2.0.15.1021) on Power BI Desktop and on the on-premises '
    'data gateway (gateway required for Fabric / Power BI Service, including Starburst Galaxy). '
    'Confirm #"Port" matches your cluster (443 TLS / 8443 SEP / 8080 HTTP). For Microsoft Entra ID '
    'DirectQuery SSO, switch StarburstPresto.Contents to StarburstAad.Contents (identical parameters) '
    'and enable tenant Starburst SSO.')


def _decision(mode, connector, **kw):
    # `recommended_mode` is the storage mode to default to if the model is rebuilt directly;
    # it equals `mode` when a direct rebuild is possible and falls back to "Import" when
    # `mode` is None (the `fallback` pipeline is otherwise the authoritative route).
    recommended_mode = kw.pop("recommended_mode", None) or mode or "Import"
    d = {
        "mode": mode,
        "connector": connector,
        "fully_supported": False,
        "uses_native_query": False,
        "direct_upstream_available": False,
        "fallback": None,
        "rationale": "",
        "manual_followups": [],
        "score": kw.pop("score", SCORE_FALLBACK),
        "recommended_mode": recommended_mode,
    }
    d.update(kw)
    return d


def _has_custom_sql(descriptor):
    return any(r.get("kind") == "custom_sql" for r in descriptor.get("relations", []))


def _odbc_reconstructable(descriptor):
    """True if a generic-ODBC descriptor carries enough to rebuild a connection string.

    The precondition mirrors ``connection_to_m._odbc_connection_string``: a DSN name (the DSN
    encapsulates driver + host) OR a driver name (a driver-based string is then built from
    server/port/database). With neither there is nothing to bind, so the caller fails closed to
    the land-to-Delta fallback. Reads only descriptor facts -- no XML, no secrets.
    """
    return bool((descriptor.get("odbc_dsn") or "").strip()
                or (descriptor.get("odbc_driver") or "").strip())


def _structurally_unsupported_detail(descriptor):
    """``(reason, categories)`` -- why a direct rebuild is unsafe, and of WHICH kind.

    Two states get folded into one message otherwise, and they need opposite responses from the
    operator (issue #109):

    * ``schema-not-visible`` -- the engine cannot read the columns at all, so nothing can be typed.
      The operator must supply a connection, or an artifact that carries typed columns.
    * ``shape-not-directly-rebuildable`` / ``connection-not-routable`` -- the schema IS visible; what
      is missing is a storage-mode choice or an upstream binding, which is a decision, not a gap in
      the evidence.

    Same reason string as :func:`_structurally_unsupported_reason` (which delegates here), so no
    existing caller changes.
    """
    reasons, categories = list(descriptor.get("unsupported_reasons", [])), []
    if reasons:
        categories.append("shape-not-directly-rebuildable")
    relations = descriptor.get("relations", [])
    table_like = [r for r in relations if r.get("kind") in ("table", "custom_sql")]
    if descriptor.get("named_connection_count", 0) > 1:
        # `extract_hyper_member` names the bundled archive member that physically holds this
        # table's rows. That is a SPECIFIC upstream -- more specific than a named connection, which
        # only points at a server -- so such a table is routed even in a multi-connection source.
        # Without this, a workbook consolidating several extract-backed datasources (each its own
        # connection) is declared unroutable and never builds a model at all.
        unrouted = [r for r in table_like
                    if not r.get("connection") and not r.get("extract_hyper_member")]
        if unrouted:
            names = ", ".join(repr(r.get("name")) for r in unrouted)
            reasons.append(
                f"multiple named connections but {len(unrouted)} table(s) don't resolve to a "
                f"specific connection ({names}); can't bind them to a single upstream")
            categories.append("connection-not-routable")
    kinds = {r.get("kind") for r in relations}
    if kinds & (set(CONTAINER_RELATION_TYPES) | {"unknown"}):
        reasons.append("join/union relation tree (one logical table spans multiple relations)")
        categories.append("shape-not-directly-rebuildable")
    if not table_like:
        reasons.append("no table or custom-SQL relations found")
        categories.append("schema-not-visible")
    elif all(not r.get("columns") for r in table_like):
        reasons.append("no resolvable column metadata (cannot type the model deterministically)")
        categories.append("schema-not-visible")
    return "; ".join(dict.fromkeys(reasons)) or None, list(dict.fromkeys(categories))


def _structurally_unsupported_reason(descriptor):
    """Return a reason string if the datasource shape can't be rebuilt directly, else None.

    DEFAULT IS DIRECT. A datasource with MULTIPLE named connections is still rebuilt directly --
    each table binds to its OWN upstream (a multi-source model) and Tableau's join keys are
    re-created as model *relationships*. Power BI relates such tables in the model layer, so a
    federation of independent tables needs no land-to-Delta step. Direct rebuild is unsafe only
    when:

    * a table can't be routed to a SPECIFIC connection (so we can't tell which upstream a table
      in a multi-connection source comes from) -- a table materialized from its OWN bundled
      ``.hyper`` extract is exempt: its upstream is that archive member, recorded by Tableau, so
      there is nothing to disambiguate, or
    * one logical table spans several relations as a ``join``/``union`` (a row-level join that no
      single direct query against one source can reproduce), or
    * the shape is unknown / has no typable columns.

    Only those fall back to land-to-Delta + DirectLake (offered as an explicit option, not the
    default). A single named connection is always fine.
    """
    return _structurally_unsupported_detail(descriptor)[0]


def select_storage_mode(descriptor, *, storage_decision=None, row_count=None):
    """Choose a storage mode for one Tableau datasource descriptor.

    Returns a decision dict: ``mode`` ('Import'|'DirectQuery'|None), ``connector``,
    ``fully_supported``, ``uses_native_query``, ``direct_upstream_available``,
    ``fallback`` (e.g. 'needs-storage-decision' when ``mode`` is None -- DirectLake is opt-in only
    and is never auto-stamped), ``rationale``, ``manual_followups`` (security-boundary steps that
    stay with the user), plus the scored recommendation: ``score`` (0-100 confidence; higher ==
    less manual remapping) and ``recommended_mode`` (the mode to default to -- equal to ``mode``
    for a direct rebuild, or 'Import' when ``mode`` is None, since unknown/unsupported shapes
    default to a direct-to-source Import rebuild rather than an automatic DirectLake landing).

    ``storage_decision`` (keyword-only, issue #116) is the operator's answer to a
    ``needs-storage-decision`` outcome: ``'Import'``, ``'DirectQuery'``, ``'DirectLake'`` or
    ``'recommended'``. Omitting it is the default and returns exactly the decision this function has
    always returned. See :func:`apply_storage_decision` for what it may and may not override.

    ``row_count`` (keyword-only, issue #163) is an optional provenance-tagged volume hint,
    ``{"value": int, "source": "hyper"|"live"|"unknown", "as_of": str}``. It ADVISES and never
    overrides -- see :func:`apply_volume_hint`. Omitting it (the common case: a pure live source has
    no extract to count) returns the decision unchanged.
    """
    return apply_volume_hint(
        apply_storage_decision(_select_storage_mode(descriptor), storage_decision), row_count)


def normalize_storage_decision(value):
    """Fold an operator's storage answer to a canonical mode, or raise ``ValueError``.

    Accepts the mode names as written in the message an operator is responding to, case- and
    punctuation-insensitively (``DirectLake`` / ``direct-lake`` / ``land-to-delta``). ``None`` and
    ``""`` mean "no answer supplied" and return ``None``. An unrecognised answer RAISES rather than
    being ignored: a typo in ``--storage-decision`` must not silently reproduce the very dead end the
    flag exists to resolve.
    """
    if value is None:
        return None
    key = re.sub(r"[^a-z]+", "", str(value).lower())
    if not key:
        return None
    canonical = {
        "import": "Import",
        "directquery": "DirectQuery", "dq": "DirectQuery", "live": "DirectQuery",
        "directlake": "DirectLake", "landtodelta": "DirectLake",
        "landtodeltadirectlake": "DirectLake", "delta": "DirectLake",
        "recommended": "recommended", "recommend": "recommended", "default": "recommended",
    }.get(key)
    if canonical is None:
        raise ValueError(
            "unrecognised storage decision %r -- expected one of Import, DirectQuery, DirectLake, "
            "recommended" % (value,))
    return canonical


def apply_storage_decision(decision, storage_decision):
    """Honour an operator's answer to ``needs-storage-decision`` (issue #116).

    ``needs-storage-decision`` was terminal on the batch path. The message correctly demanded a
    choice -- *"default to a direct-to-source Import rebuild once a connection can be supplied, or
    opt in to land-to-Delta + DirectLake (never auto-selected)"* -- but there was nowhere to put the
    answer: ``select_storage_mode`` took only a descriptor, no CLI flag carried a decision, and
    ``FALLBACK_LAND_TO_DELTA`` was *read* by ``assemble_model`` and never assigned by anything, so
    the documented DirectLake opt-in branched on a value nothing could produce. Measured by the
    reporter at 14 of 38 workbooks -- 37% of a real estate -- ending with no model and no report.

    What an answer may override, and what it may not:

    * only a ``needs-storage-decision`` outcome is overridable. A confident decision the engine
      already made is returned untouched -- this seam supplies a MISSING decision, it does not
      second-guess a made one;
    * ``schema-not-visible`` is refused. "Import" is not a choice you can make about a model that
      cannot be typed at all; the answer to that is a connection or a typed artifact, and pretending
      otherwise would emit an empty model instead of an honest stop;
    * ``'recommended'`` resolves to the ``recommended_mode`` already computed here, so the blanket
      opt-in applies exactly the documented default rather than a second opinion.

    Refusing to AUTO-select DirectLake stays right and is unchanged: nothing here fires without an
    explicit operator answer. Every outcome is stamped ``storage_decision`` (what was asked) and
    ``storage_decision_applied`` (whether it took effect, and if not, why), and the original
    ``rationale`` is PREPENDED to rather than replaced, so the summary still says why a decision was
    demanded in the first place.
    """
    want = normalize_storage_decision(storage_decision)
    if want is None:
        return decision
    out = dict(decision)
    out["storage_decision"] = want
    if decision.get("fallback") != FALLBACK_NEEDS_DECISION:
        out["storage_decision_applied"] = False
        out["storage_decision_note"] = (
            "not applied: this datasource did not need a storage decision "
            "(mode=%r, fallback=%r)" % (decision.get("mode"), decision.get("fallback")))
        return out
    if "schema-not-visible" in (decision.get("unsupported_categories") or []):
        out["storage_decision_applied"] = False
        out["storage_decision_note"] = (
            "not applied: the column schema could not be read, so no storage mode can be honoured "
            "-- supply a connection or a typed artifact (e.g. a packaged extract) and re-run")
        return out

    if want == "recommended":
        want = decision.get("recommended_mode") or "Import"
    out["storage_decision_applied"] = True
    if want == "DirectLake":
        # The documented opt-in, now reachable: this is what makes assemble_model's
        # FALLBACK_LAND_TO_DELTA branch fire and emit a landing plan.
        out["fallback"] = FALLBACK_LAND_TO_DELTA
        out["mode"] = None
        out["rationale"] = (
            "%s OPERATOR DECISION: land-to-Delta + DirectLake, supplied explicitly; a landing plan "
            "is emitted instead of a direct-upstream model." % decision.get("rationale", "")).strip()
        return out
    out["mode"] = want
    out["fallback"] = None
    out["rationale"] = (
        "%s OPERATOR DECISION: rebuild direct-to-source as %s, supplied explicitly; the shape was "
        "not auto-selectable, so verify the emitted partitions against the source."
        % (decision.get("rationale", ""), want)).strip()
    return out


VOLUME_BAND_MODERATE = 100_000
VOLUME_BAND_LARGE = 10_000_000

_VOLUME_SOURCES = ("hyper", "live", "unknown")


def normalize_row_count(row_count):
    """Fold a volume hint to ``{value, source, as_of}``, or ``None`` when there is no usable one.

    Accepts the provenance-tagged shape agreed in #163 -- ``{"value": 42104338, "source":
    "hyper"|"live"|"unknown", "as_of": "..."}``. A BARE INTEGER is accepted but stamped
    ``source: "unknown"`` rather than trusted: a number with no provenance cannot be told apart from
    a stale extract count, and the reporter's own framing was that *"a silently stale or silently
    missing number would drive worse decisions than no number"*.

    Absent, empty, negative and unparseable all return ``None``, because **absent must be a normal,
    representable outcome** -- a pure live source has no ``.hyper`` at all, so a missing hint is the
    common case rather than an error.
    """
    if row_count is None:
        return None
    if isinstance(row_count, bool):          # bool is an int subclass; never a row count
        return None
    if isinstance(row_count, (int, float)):
        row_count = {"value": row_count, "source": "unknown"}
    if not isinstance(row_count, dict):
        return None
    try:
        value = int(row_count.get("value"))
    except (TypeError, ValueError):
        return None
    if value < 0:
        return None
    source = str(row_count.get("source") or "unknown").strip().lower()
    if source not in _VOLUME_SOURCES:
        source = "unknown"
    out = {"value": value, "source": source}
    as_of = row_count.get("as_of")
    if as_of:
        out["as_of"] = str(as_of)
    return out


def volume_band(value):
    """``'small'`` / ``'moderate'`` / ``'large'`` for a row count.

    Advisory bands, and the thresholds are round numbers rather than derived ones -- said plainly so
    nobody reads authority into them. What IS measured is the reporter's own benchmark: 1,020,016
    rows in 452 s against Snowflake (~2,255 rows/sec), on a table that received exactly the same
    treatment as the estate's small dimension tables. That is the gap this exists to name.
    """
    if value < VOLUME_BAND_MODERATE:
        return "small"
    if value < VOLUME_BAND_LARGE:
        return "moderate"
    return "large"


def apply_volume_hint(decision, row_count):
    """Stamp an optional volume hint onto a storage decision -- ADVISE, never override (#163).

    The engine chooses a storage mode from connector class and relation shape and has no concept of
    how much data a source holds, so *"a 42-million-row table and a 10-thousand-row table get the
    same treatment and the same guidance"*. This closes the guidance half and deliberately leaves
    the decision half alone.

    **Why it does not flip the mode.** Three reasons, in order of weight:

    * the hint can be silently stale -- an extract's count is *as of its last Tableau refresh* and
      lags badly wherever the source SQL has a rolling window;
    * flipping would make the storage mode non-reproducible from the descriptor alone, so two runs
      of the same workbook could emit different models for a reason recorded nowhere in it;
    * the existing seam already has an answer for "the engine should not decide this" --
      :func:`apply_storage_decision` -- and an operator can supply ``--storage-decision`` having read
      the advice. A hint that recommends is composable with that; one that decides fights it.

    Additive and inert without a hint: ``row_count=None`` returns the decision unchanged, which is
    what every run does today and what a pure live source will always do.
    """
    hint = normalize_row_count(row_count)
    if hint is None:
        return decision
    out = dict(decision)
    band = volume_band(hint["value"])
    mode = decision.get("mode") or decision.get("recommended_mode")
    notes = []
    if band == "large" and mode == "Import":
        notes.append(
            "%s rows: a full Import refresh will be long and memory-hungry. Consider incremental "
            "refresh (needs a date/datetime partition column), or DirectQuery if the source can "
            "carry the query load." % f"{hint['value']:,}")
    elif band == "moderate" and mode == "Import":
        notes.append("%s rows: Import is appropriate; expect a noticeable FIRST refresh."
                     % f"{hint['value']:,}")
    elif band == "small" and mode == "DirectQuery":
        notes.append(
            "%s rows: this is small enough that Import would almost certainly perform better than "
            "DirectQuery, which pays a round trip per visual." % f"{hint['value']:,}")
    if hint["source"] == "hyper":
        notes.append(
            "Count is the packaged extract's, as of its last Tableau refresh -- it can lag the live "
            "source badly where the query has a rolling window.")
    elif hint["source"] == "unknown":
        notes.append("Count arrived without provenance, so its age and origin are unknown; treat it "
                     "as an order of magnitude rather than a figure.")
    out["volume"] = {
        "row_count": hint["value"],
        "source": hint["source"],
        "band": band,
        # Named explicitly so nobody has to infer it from the absence of a mode change.
        "applied_to_mode": False,
        "advice": notes,
    }
    if "as_of" in hint:
        out["volume"]["as_of"] = hint["as_of"]
    return out


def _select_storage_mode(descriptor):
    """The engine's own decision, before any operator answer is applied."""
    cls = (descriptor.get("connection_class") or "").lower()
    uses_native = _has_custom_sql(descriptor)
    base_followups = [_CREDENTIALS_FOLLOWUP]
    if cls == "databricks":
        base_followups = base_followups + [_DATABRICKS_FOLLOWUP]
    if cls == "snowflake" and not (descriptor.get("warehouse") or "").strip():
        base_followups = base_followups + [_SNOWFLAKE_WAREHOUSE_FOLLOWUP]
    if cls in STARBURST_FAMILY:
        base_followups = base_followups + [_STARBURST_FOLLOWUP, _GATEWAY_FOLLOWUP]

    # 0. Analysis Services (SSAS / MSOLAP): the source is already a tabular/multidimensional
    #    semantic model. It is NOT a datasource->M rebuild and must NOT be routed to the
    #    relational land-to-Delta path -- migrate the model directly (XMLA / semantic model).
    if cls in ANALYSIS_SERVICES_CLASSES:
        return _decision(
            None, None,
            fallback=FALLBACK_ANALYSIS_SERVICES,
            score=SCORE_FALLBACK,
            rationale=(f"Microsoft Analysis Services ({cls}) is already a tabular/multidimensional "
                       "semantic model, not a datasource to rebuild; migrate the model directly "
                       "(XMLA endpoint / semantic-model import) rather than emitting an M partition."),
            manual_followups=base_followups + [
                "Migrate the SSAS/MSOLAP model via its XMLA endpoint or a semantic-model import; "
                "do not rebuild it from a datasource M query."],
        )

    # 1. structurally unsupported -> no safe direct rebuild; route to an honest needs-decision
    #    state (DirectLake is opt-in only and is never auto-stamped here).
    reason, categories = _structurally_unsupported_detail(descriptor)
    if reason:
        # Two very different states used to read the same. "I cannot SEE the schema" needs the
        # operator to supply a connection or a typed artifact; "I can see it but will not choose a
        # storage mode for you" needs a decision. Saying which one this is turns a dead end into an
        # actionable next step (issue #109).
        if "schema-not-visible" in categories:
            guidance = ("the column schema could not be read from anything available offline, so "
                        "nothing can be typed -- supply a connection (or an artifact that carries "
                        "typed columns, e.g. a packaged extract) and re-run")
        else:
            guidance = ("the column schema IS readable -- what is missing is a storage-mode "
                        "choice: default to a direct-to-source Import rebuild once a connection "
                        "can be supplied, or opt in to land-to-Delta + DirectLake (never "
                        "auto-selected)")
        return _decision(
            None, None,
            fallback=FALLBACK_NEEDS_DECISION,
            score=SCORE_FALLBACK,
            rationale=f"Direct-upstream rebuild not safe ({reason}); {guidance}.",
            manual_followups=base_followups + [_NEEDS_DECISION_FOLLOWUP],
            # Additive: carries WHICH kind of undecidable this is, so a caller-supplied storage
            # decision can be honoured for "readable but undecided" and refused for
            # "cannot see the schema" -- Import is not a choice you can make about a model that
            # cannot be typed at all (see :func:`apply_storage_decision`).
            unsupported_categories=list(categories),
        )

    # 1.5 generic ODBC -> Odbc.Query (custom SQL) / Odbc.DataSource (tables), Import by default.
    #     The query passes straight through the named driver to whatever engine sits behind it,
    #     so this is engine-agnostic (the upstream can be a query engine such as Trino / Starburst
    #     / Dremio over object storage). A Custom SQL snapshot mirrors how Tableau uses the source,
    #     so Import is the natural mode. Fails closed to a needs-decision state when the .tds carries
    #     neither a DSN nor a driver name (nothing to bind).
    if cls in ODBC_CLASSES:
        if not _odbc_reconstructable(descriptor):
            return _decision(
                None, None,
                fallback=FALLBACK_NEEDS_DECISION,
                score=SCORE_FALLBACK,
                rationale=(f"Generic ODBC source ({cls}) carried neither a DSN nor a driver name, "
                           "so no connection string can be reconstructed; storage decision required "
                           "-- default Import once the driver/DSN is supplied, or opt in to "
                           "land-to-Delta + DirectLake (never auto-selected)."),
                manual_followups=base_followups + [_NEEDS_DECISION_FOLLOWUP],
            )
        connector = "Odbc.Query" if uses_native else "Odbc.DataSource"
        followups = list(base_followups) + [_ODBC_DRIVER_FOLLOWUP, _GATEWAY_FOLLOWUP]
        if uses_native:
            followups.append(_NATIVE_QUERY_FOLLOWUP)
        return _decision(
            "Import", connector,
            fully_supported=False,
            uses_native_query=uses_native,
            score=SCORE_ODBC,
            rationale=(f"Generic ODBC source ({cls}) -> Import via "
                       + ("Odbc.Query (the custom SQL passes through the driver to the upstream "
                          "engine, preserving its dialect)." if uses_native
                          else "Odbc.DataSource.")
                       + " Engine-agnostic: the driver/DSN named in the .tds binds the connection."),
            manual_followups=followups,
        )

    # 1.6 native query engine (Spark / Presto / Trino / Starburst) -> route through the SAME
    #     engine-agnostic ODBC emitter as generic ODBC (Odbc.Query for custom SQL / Odbc.DataSource
    #     for a table), Import by default, NEVER landing in Delta. These classes have no clean
    #     first-party Power BI connector, but each ships an ODBC driver and the .tds carries the
    #     server/port/catalog, so the connection IS reconstructable -- the only value the native
    #     .tds does not record is the ODBC driver NAME, which we supply per-engine and flag
    #     confirm-required. Placed before branches 2-5 so BOTH extract and live native-engine
    #     sources take the ODBC path. Fails closed to a needs-decision state only when there is no server.
    if cls in NATIVE_ODBC_ENGINES:
        if not (descriptor.get("server") or "").strip():
            return _decision(
                None, None,
                fallback=FALLBACK_NEEDS_DECISION,
                score=SCORE_FALLBACK,
                rationale=(f"{cls.capitalize()} source carried no server/host, so no ODBC connection "
                           "string can be reconstructed; storage decision required -- default Import "
                           "once a server/driver is supplied, or opt in to land-to-Delta + DirectLake "
                           "(never auto-selected)."),
                manual_followups=base_followups + [_NEEDS_DECISION_FOLLOWUP],
            )
        driver = NATIVE_ODBC_DRIVER[cls]
        connector = "Odbc.Query" if uses_native else "Odbc.DataSource"
        followups = list(base_followups) + [_native_engine_driver_followup(cls, driver), _GATEWAY_FOLLOWUP]
        if uses_native:
            followups.append(_NATIVE_QUERY_FOLLOWUP)
        return _decision(
            "Import", connector,
            fully_supported=False,
            uses_native_query=uses_native,
            score=SCORE_ODBC,
            rationale=(f"{cls.capitalize()} query engine -> Import via "
                       + ("Odbc.Query (the custom SQL passes through the ODBC driver to the engine, "
                          "preserving its SQL dialect)." if uses_native else "Odbc.DataSource.")
                       + f" Power BI has no first-party {cls} connector that transfers cleanly without "
                         f"a live-verified scaffold, so the connection is rebuilt over ODBC using the "
                         f"'{driver}' driver (confirm/replace with the driver installed where the model "
                         "runs); never landed in Delta."),
            manual_followups=followups,
        )

    # 1.65 Starburst / Trino / Presto without a server/host -> cannot construct
    #      StarburstPresto.Contents(#"Server", #"Port") -> fail closed to needs-storage-decision.
    if cls in STARBURST_FAMILY and not (descriptor.get("server") or "").strip():
        return _decision(
            None, None,
            fallback=FALLBACK_NEEDS_DECISION,
            score=SCORE_FALLBACK,
            rationale=(f"{cls.capitalize()} source carried no server/host, so StarburstPresto.Contents "
                       "cannot be constructed; storage decision required -- default Import once a "
                       "server/port is supplied, or opt in to land-to-Delta + DirectLake "
                       "(never auto-selected)."),
            manual_followups=base_followups + [_NEEDS_DECISION_FOLLOWUP],
        )

    # 1.7 extract-backed source on an UNMAPPED connector (SaaS such as Salesforce) -> land the
    #     bundled extract as an offline Import (one CSV per table), the same faithful snapshot home a
    #     flat-file extract gets. Placed BEFORE branch 2 (unknown-connector) so a SaaS extract lands
    #     its data instead of dying at needs-decision; the ``import_from_extract`` marker tells the
    #     assembler to materialize the .hyper -> CSV. Mapped-live extracts (branch 4) and flat-file
    #     extracts (branch 3) are excluded here and route unchanged. A structurally-unsupported shape
    #     (join / union tree, multi-connection) was already caught above, so it still fails closed.
    if descriptor.get("is_extract") and cls not in _LIVE_CLASSES and cls not in FLAT_FILE_CLASSES:
        return _decision(
            "Import", None,
            fully_supported=False,
            uses_native_query=uses_native,
            direct_upstream_available=False,
            import_from_extract=True,
            score=SCORE_FLAT_FILE,
            rationale=(f"Extract-backed source ({cls or 'unknown connector'}) with no first-party "
                       "Power BI connector -> Import over the bundled extract snapshot (one table per "
                       "CSV). No live upstream rebuild is available; never landed in Delta."),
            manual_followups=base_followups + [_EXTRACT_IMPORT_FOLLOWUP],
        )

    # 2. unknown connector class -> no mapped direct rebuild; route to needs-decision.
    if cls not in _LIVE_CLASSES and cls not in FLAT_FILE_CLASSES:
        return _decision(
            None, None,
            fallback=FALLBACK_NEEDS_DECISION,
            score=SCORE_FALLBACK,
            rationale=f"Connector class '{cls or 'unknown'}' is not mapped for direct M; storage "
                      f"decision required -- default to a direct-to-source Import rebuild, or opt in "
                      f"to land-to-Delta + DirectLake (never auto-selected).",
            manual_followups=base_followups + [_NEEDS_DECISION_FOLLOWUP],
        )

    # 3. flat file -> Import (mode is correct; M is a path-based scaffold, not Sql.Database).
    if cls in FLAT_FILE_CLASSES:
        return _decision(
            "Import", FLAT_FILE_CLASSES[cls],
            fully_supported=False,
            score=SCORE_FLAT_FILE,
            rationale=f"Flat-file source ({cls}) -> Import.",
            manual_followups=base_followups + [
                f"Set the file path (and sheet/range) for the {FLAT_FILE_CLASSES[cls]} M partition."],
        )

    # 4. extract enabled -> Import snapshot; offer live alternative when the connector is live.
    if descriptor.get("is_extract"):
        connector = connector_function(cls)
        live_available = cls in _LIVE_CLASSES
        fully = cls in DIRECT_CONNECTORS
        followups = list(base_followups)
        if uses_native:
            followups.append(_NATIVE_QUERY_FOLLOWUP)
        score = (SCORE_IMPORT_FULL if fully else SCORE_PARTIAL) - (NATIVE_QUERY_PENALTY if uses_native else 0)
        return _decision(
            "Import", connector,
            fully_supported=fully,
            uses_native_query=uses_native,
            direct_upstream_available=live_available,
            score=score,
            rationale=("Tableau extract enabled -> Import (preserves snapshot semantics). "
                       + ("A live DirectQuery rebuild against the upstream source is also available."
                          if live_available else "")),
            manual_followups=followups,
        )

    # 5. live relational -> DirectQuery.
    connector = connector_function(cls)
    fully = cls in DIRECT_CONNECTORS
    followups = list(base_followups)
    if _GATEWAY_FOLLOWUP not in followups:
        followups.append(_GATEWAY_FOLLOWUP)
    if uses_native:
        followups.append(_NATIVE_QUERY_FOLLOWUP)
    if not fully:
        followups.append(f"Complete the M partition for {connector} (its signature/navigation differs "
                         f"from the Sql.Database family; emitted as a flagged scaffold).")
    score = (SCORE_DIRECTQUERY_FULL if fully else SCORE_PARTIAL) - (NATIVE_QUERY_PENALTY if uses_native else 0)
    return _decision(
        "DirectQuery", connector,
        fully_supported=fully,
        uses_native_query=uses_native,
        score=score,
        rationale=(f"Live {cls} connection -> DirectQuery (live-to-live)."
                   if fully else
                   f"Live {cls} connection -> DirectQuery, but {connector} M is not auto-emitted in v1."),
        manual_followups=followups,
    )
