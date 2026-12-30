"""One-button Tableau -> Microsoft Fabric **estate** orchestrator (offline-first).

This is the single entry point that turns the skill's library of focused generators
(``parse_tds`` -> ``select_storage_mode`` -> ``assemble_import_model`` -> ``write_model_folder``)
into a complete, repeatable estate migration: point at a set of Tableau assets, run one
command, and get a bundle of equivalent Fabric / Power BI semantic models plus a rich,
machine-readable migration report.

It binds ONLY to the existing public pipeline APIs and never re-implements connection,
storage-mode, type, calc, or TMDL logic:

    for each datasource (.tds):
        descriptor = parse_tds(text)
        decision   = select_storage_mode(descriptor)
        parts      = assemble_import_model(descriptor, model_name=, calcs=).parts
        write_model_folder(parts, <Name>.SemanticModel)

    for each workbook (.twb):
        run an OPTIONAL, pluggable viz stage (Stream B's ``twb_to_pbir`` if present, or an
        injected callable) -- never a hard dependency.

Sources are abstracted behind :class:`TableauSource` with two real adapters:

* :class:`LocalFilesSource` -- a folder of exported ``.tds`` / ``.twb`` files (built + tested).
* :class:`LiveTableauSource` -- the documented seam for a live Tableau Server / Cloud
  connection (PAT from Key Vault -> REST + Metadata API). The network surface is defined but
  intentionally NOT implemented in v1.

A :class:`InMemoryTableauSource` fake implements the same contract so the whole orchestrator
is exercised offline, with no files, network, or credentials.

Honesty boundaries are inherited from the cores: column types come from Tableau metadata,
only the safe subset of calcs becomes DAX (everything else stays an inert ``= 0`` stub with the
original formula preserved), and any datasource whose shape is not safe to rebuild directly is
reported as a *needs-storage-decision* fallback (default: rebuild direct-to-source as Import;
land-to-Delta + DirectLake is an explicit opt-in, never auto-selected) rather than emitted wrong.
No credentials are read, stored, or written anywhere in the bundle.
"""
from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import os
import re
import shutil
import xml.etree.ElementTree as ET
import zipfile
from abc import ABC, abstractmethod
from datetime import datetime, timezone

try:  # works whether imported as a package or run with scripts/ on sys.path
    from .connection_to_m import (parse_tds, locale_dependent_flatfile_relations, extract_bundled_flatfile, extract_calcs,
                                  combine_descriptors)
    from .storage_mode import (select_storage_mode, normalize_storage_decision,
                                FALLBACK_LAND_TO_DELTA, FALLBACK_NEEDS_DECISION)
    from .assemble_model import (assemble_import_model, assemble_local_import_model,
                                 materialize_bundled_flatfile_data, write_model_folder,
                                 write_local_pbip, migrate_datasource, list_workbook_datasources,
                                 _extract_is_only_data, _win_long_path, PLATFORM_NAME_MARKER)
    from .deploy_to_fabric import verify_pbip
    from .parameters import parse_parameters
    from .workbook_table_calcs import extract_table_calc_usages, load_workbook_xml
    from .workbook_calc_usage import (
        workbook_calc_usage, related_fixed_lod_usage, qualified_worksheet_filters, keeps_only_true,
        keeps_only_false, _worksheet_views,
    )
    from .calc_to_dax import related_fixed_lod_shape, row_filter_field_references
    from .tmdl_generate import tableau_measure_format_to_pbi
    from . import fetch_tds as F
except ImportError:
    from connection_to_m import (parse_tds, locale_dependent_flatfile_relations, extract_bundled_flatfile, extract_calcs,
                                 combine_descriptors)
    from storage_mode import (select_storage_mode, normalize_storage_decision,
                               FALLBACK_LAND_TO_DELTA, FALLBACK_NEEDS_DECISION)
    from assemble_model import (assemble_import_model, assemble_local_import_model,
                                materialize_bundled_flatfile_data, write_model_folder,
                                write_local_pbip, migrate_datasource, list_workbook_datasources,
                                _extract_is_only_data, _win_long_path, PLATFORM_NAME_MARKER)
    from deploy_to_fabric import verify_pbip
    from parameters import parse_parameters
    from workbook_table_calcs import extract_table_calc_usages, load_workbook_xml
    from workbook_calc_usage import (
        workbook_calc_usage, related_fixed_lod_usage, qualified_worksheet_filters, keeps_only_true,
        keeps_only_false, _worksheet_views,
    )
    from calc_to_dax import related_fixed_lod_shape, row_filter_field_references
    from tmdl_generate import tableau_measure_format_to_pbi
    import fetch_tds as F


# -- source adapters -----------------------------------------------------------
class TableauSource(ABC):
    """Read-only contract the orchestrator drives, independent of WHERE assets live.

    A datasource/workbook *id* is an opaque handle (a file path, a Tableau LUID, an in-memory
    key); :meth:`asset_name` turns it into a human/model-friendly display name. ``read_*``
    returns the raw ``.tds`` / ``.twb`` XML *text* (already decoded; callers must strip any BOM).
    """

    @abstractmethod
    def list_datasources(self):
        """Return a list of datasource ids (stable, sorted by the adapter)."""

    @abstractmethod
    def read_datasource(self, ds_id):
        """Return the ``.tds`` XML text for ``ds_id``."""

    @abstractmethod
    def list_workbooks(self):
        """Return a list of workbook ids (stable, sorted by the adapter)."""

    @abstractmethod
    def read_workbook(self, wb_id):
        """Return the ``.twb`` XML text for ``wb_id``."""

    def asset_name(self, asset_id):
        """Display / model name for an id. Default: the id itself."""
        return str(asset_id)

    def describe(self):
        """A small JSON-serializable description of this source (for the report)."""
        return {"kind": type(self).__name__}


class LocalFilesSource(TableauSource):
    """Enumerate a folder of exported Tableau files and hand their XML text to the pipeline.

    Both the bare exports (``.tds`` datasource, ``.twb`` workbook) and the packaged exports
    (``.tdsx`` / ``.twbx`` -- zip archives) are discovered recursively (case-insensitive) so a local
    UPLOAD works exactly like a live PULL. A packaged file's inner document is extracted in memory
    (never written to disk); a bare file is read with ``encoding="utf-8-sig"`` so Tableau's UTF-8 BOM
    is consumed transparently. When both a packaged and an unpacked copy of the same asset coexist in
    a folder, the asset is processed ONCE: a datasource keeps the unpacked ``.tds`` copy, but a
    WORKBOOK keeps the packaged ``.twbx`` -- only the archive carries the dashboard image/asset bytes
    (logos, icons) a bare ``.twb`` drops, and the engine reads the workbook XML transparently from
    either. This matters because a live/server workbook download writes BOTH twins side by side (the
    archive plus its extracted ``.twb``), so choosing the ``.twbx`` is what keeps its images. Ids are
    absolute file paths; the display name is the file stem.
    """

    def __init__(self, root):
        self.root = root

    def _discover(self, ext):
        ext = ext.lower()
        found = []
        for dirpath, _dirs, files in os.walk(self.root):
            for fn in files:
                if os.path.splitext(fn)[1].lower() == ext:
                    found.append(os.path.join(dirpath, fn))
        return sorted(found)

    @staticmethod
    def _dedup_by_stem(paths, prefer_packaged=False):
        # A packaged export (.tdsx/.twbx) and its unpacked twin (.tds/.twb) describe ONE asset; emit it
        # once so the output bundle has no duplicate datasource / name collision. Which twin wins:
        #   * datasources (``prefer_packaged`` False) -- the unpacked ``.tds`` wins: already text, and
        #     the copy a user is most likely editing.
        #   * workbooks (``prefer_packaged`` True) -- the packaged ``.twbx`` wins: ONLY the archive
        #     carries the dashboard image/asset bytes (logos, icons); a bare ``.twb`` twin drops them,
        #     so preferring it would silently lose every image. The engine reads the workbook XML
        #     transparently from either, so choosing the archive costs nothing. A live/server download
        #     writes BOTH twins into the input folder, which is exactly when this preference matters.
        # Order-independent: the choice never depends on which twin ``os.walk`` happened to list first.
        chosen = {}
        for p in paths:
            stem, ext = os.path.splitext(os.path.basename(p))
            key = (os.path.dirname(p), stem.lower())
            packaged = ext.lower() in (".tdsx", ".twbx")
            if key not in chosen:
                chosen[key] = (p, packaged)
                continue
            stored_packaged = chosen[key][1]
            if prefer_packaged:
                if packaged and not stored_packaged:
                    chosen[key] = (p, packaged)
            elif stored_packaged and not packaged:
                chosen[key] = (p, packaged)
        return sorted(p for p, _packaged in chosen.values())

    def list_datasources(self):
        # Packaged ``.tdsx`` is a common local export shape, so discover it alongside the bare ``.tds``.
        return self._dedup_by_stem(self._discover(".tds") + self._discover(".tdsx"))

    def read_datasource(self, ds_id):
        with open(ds_id, "rb") as fh:
            data = fh.read()
        return F.inner_tds_from_zip(data) if F.is_zip(data) else data.decode("utf-8-sig")

    def list_workbooks(self):
        # Packaged ``.twbx`` is a common local export shape, so discover it alongside the bare ``.twb``.
        # Prefer the ``.twbx`` twin: only the archive carries the dashboard image bytes (see
        # ``_dedup_by_stem``), so a server download that lands both twins keeps its logos/icons.
        return self._dedup_by_stem(self._discover(".twb") + self._discover(".twbx"),
                                   prefer_packaged=True)

    def read_workbook(self, wb_id):
        # ``load_workbook_xml`` transparently handles both a bare ``.twb`` and a packaged ``.twbx``.
        return load_workbook_xml(wb_id)

    def asset_name(self, asset_id):
        # The filename stem, minus any transfer-layer UUID prefix (see _TRANSFER_UUID_PREFIX).
        # Naming only -- ``asset_id`` stays the real path, so discovery and reads are untouched.
        return strip_transfer_uuid(os.path.splitext(os.path.basename(asset_id))[0])

    def describe(self):
        return {"kind": type(self).__name__, "root": str(self.root)}


class PhysicalNamesError(ValueError):
    pass


def _validate_physical_name(name):
    if (not isinstance(name, str)
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}", name) is None
            or name.upper() in {"CON", "PRN", "AUX", "NUL"}
            or re.fullmatch(r"(?:COM|LPT)[1-9]", name.upper())):
        raise PhysicalNamesError(
            "physical_names_invalid_name: expected a safe 1-32 character path component, "
            "not a Windows device name")
    return name


def _load_physical_names(source, path, ds_ids, wb_ids):
    """Validate the complete map against the adapter's deduplicated conversion population."""
    if not isinstance(source, LocalFilesSource):
        raise PhysicalNamesError("physical_names_invalid_source: requires LocalFilesSource")
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
        doc = json.loads(raw.decode("utf-8-sig"))
    except (OSError, ValueError, TypeError) as exc:
        raise PhysicalNamesError(f"physical_names_invalid_map: {exc}") from exc
    if (not isinstance(doc, dict) or set(doc) != {"schema", "assets"}
            or doc["schema"] != "physical-names/1" or not isinstance(doc["assets"], list)):
        raise PhysicalNamesError("physical_names_invalid_map: expected physical-names/1 schema and assets")
    expected = {}
    for kind, ids in (("datasource", ds_ids), ("workbook", wb_ids)):
        for asset_id in ids:
            rel = os.path.relpath(asset_id, source.root)
            expected[(kind, os.path.normcase(rel))] = str(asset_id)
    requested, used = {}, set()
    for entry in doc["assets"]:
        if (not isinstance(entry, dict)
                or set(entry) != {"kind", "input_relpath", "physical_name"}
                or entry["kind"] not in ("datasource", "workbook")):
            raise PhysicalNamesError("physical_names_invalid_map: invalid asset record")
        rel = entry["input_relpath"]
        if (not isinstance(rel, str) or not rel
                or re.match(r"^(?:[A-Za-z]:|[/\\])", rel)
                or any(p in ("", ".", "..") for p in rel.replace("\\", "/").split("/"))):
            raise PhysicalNamesError("physical_names_invalid_map: input_relpath must be a relative asset path")
        key = (entry["kind"], os.path.normcase(os.path.normpath(rel)))
        if key in requested:
            raise PhysicalNamesError("physical_names_duplicate_asset: an asset is mapped more than once")
        physical = _validate_physical_name(entry["physical_name"])
        if physical.lower() in used:
            raise PhysicalNamesError("physical_names_duplicate_name: names must be case-insensitively unique")
        used.add(physical.lower())
        requested[key] = physical
    unknown = sorted(set(requested) - set(expected))
    if unknown:
        raise PhysicalNamesError(f"physical_names_unknown_asset: {unknown}")
    missing = sorted(set(expected) - set(requested))
    if missing:
        raise PhysicalNamesError(f"physical_names_unmapped_asset: {missing}")
    names = {(kind, asset_id): requested[(kind, rel)]
             for (kind, rel), asset_id in expected.items()}
    return names, {"schema": doc["schema"], "sha256": hashlib.sha256(raw).hexdigest()}


class InMemoryTableauSource(TableauSource):
    """Offline fake: serve ``.tds`` / ``.twb`` text from in-memory ``{name: xml}`` maps.

    Used by the test suite (and usable as the unit-test double for :class:`LiveTableauSource`)
    so the orchestrator runs end-to-end with no files, network, or credentials.
    """

    def __init__(self, datasources=None, workbooks=None):
        self._datasources = dict(datasources or {})
        self._workbooks = dict(workbooks or {})

    def list_datasources(self):
        return sorted(self._datasources)

    def read_datasource(self, ds_id):
        return self._datasources[ds_id]

    def list_workbooks(self):
        return sorted(self._workbooks)

    def read_workbook(self, wb_id):
        return self._workbooks[wb_id]


def _csv_env(value):
    """Split a comma-separated environment value into a clean list (or ``None``)."""
    if not value:
        return None
    items = [part.strip() for part in value.split(",") if part.strip()]
    return items or None


class LiveTableauSource(TableauSource):
    """Documented SEAM for a live Tableau Server / Cloud connection -- network calls NOT built yet.

    The orchestrator already runs end-to-end against :class:`LocalFilesSource` /
    :class:`InMemoryTableauSource`; finishing this adapter is the only remaining work to make the
    one-button flow pull straight from a live site. The method surface is fixed here so the rest
    of the pipeline never has to change, and the *configuration* surface already captures the
    three live concerns the integrator wires up -- without ever holding a secret or a GUID:

    * **Runtime PAT from Key Vault.** The object stores only the *names* needed to fetch a
      Personal Access Token at run time (the vault name, the secret name, the token name). The
      token value is resolved lazily by :meth:`_resolve_pat` and is never an attribute, never
      logged, and never written to the report.
    * **Discovery by NAME.** Assets are targeted by human name (``datasource_names`` /
      ``workbook_names``), not by LUID/GUID, so nothing environment-specific is baked in. The
      pure :meth:`_select_by_name` helper does the matching and *is* implemented and unit-tested;
      only the REST catalog fetch around it is the seam.
    * **Fabric target.** ``fabric_workspace`` records the destination workspace *name* so the
      report/deploy step knows where the bundle is headed.

    Intended implementation path (offline-safe seam -- no network calls are made today):

    1. **Authenticate.** :meth:`_resolve_pat` pulls the PAT secret from Azure Key Vault at run
       time (Azure CLI ``az keyvault secret show`` or ``azure-identity`` +
       ``azure-keyvault-secrets``); :meth:`_signin` POSTs ``tokenName`` + that secret to
       ``/api/<ver>/auth/signin`` and exchanges it for a site-scoped ``X-Tableau-Auth`` token.
       Keep the token out of all output.
    2. **List datasources / workbooks.** GET ``/api/<ver>/sites/<site-id>/datasources`` and
       ``.../workbooks`` (paged) -> a ``[{"id", "name"}, ...]`` catalog, then narrow it with
       :meth:`_select_by_name` against ``datasource_names`` / ``workbook_names``.
    3. **Download each.** GET ``.../datasources/<id>/content`` and ``.../workbooks/<id>/content``;
       a ``.tdsx`` / ``.twbx`` is a zip -- extract the inner ``.tds`` / ``.twb`` (root or
       ``Data/``) and decode as ``utf-8-sig``.
    4. **(Optional) enrich.** Pull lineage / relationship metadata from the Tableau **Metadata
       API** (GraphQL) to feed relationship inference and the report.

    Credentials and on-prem gateway setup stay with the user (security boundary). Until the
    network calls are built, the ``list_*`` / ``read_*`` / auth methods raise
    :class:`NotImplementedError`; unit tests substitute :class:`InMemoryTableauSource`.
    """

    def __init__(self, server_url=None, site=None, *, key_vault_name=None, pat_secret_name=None,
                 pat_name=None, datasource_names=None, workbook_names=None,
                 fabric_workspace=None, api_version="3.21", pat_value=None,
                 pat_env_var="TABLEAU_PAT", env_file=None, keyring_service=None,
                 allow_prompt=False):
        # Configuration only -- constructing this object performs NO network I/O and holds NO
        # secret material: just the *names* used to fetch a PAT and locate assets at run time.
        # Each value falls back to an environment variable so nothing site-specific is hardcoded.
        self.server_url = server_url or os.environ.get("TABLEAU_SERVER_URL")
        self.site = site or os.environ.get("TABLEAU_SITE")
        self.key_vault_name = key_vault_name or os.environ.get("TABLEAU_MIGRATION_KEYVAULT")
        self.pat_secret_name = pat_secret_name or os.environ.get("TABLEAU_MIGRATION_PAT_SECRET")
        self.pat_name = pat_name or os.environ.get("TABLEAU_MIGRATION_PAT_NAME")
        self.fabric_workspace = fabric_workspace or os.environ.get("FABRIC_WORKSPACE")
        self.datasource_names = (list(datasource_names) if datasource_names is not None
                                 else _csv_env(os.environ.get("TABLEAU_DATASOURCE_NAMES")))
        self.workbook_names = (list(workbook_names) if workbook_names is not None
                               else _csv_env(os.environ.get("TABLEAU_WORKBOOK_NAMES")))
        self.api_version = api_version
        # Key-Vault-free credential layers for local / POC runs (see scripts/credential_resolver.py
        # and _resolve_pat). These are *pointers* (an env-var name, a .env path, a keyring service)
        # plus an optional in-memory value -- never a secret persisted on the instance. pat_value is
        # explicit-only (no env fallback); the rest fall back to a pointer env var so a POC needs no
        # code change. allow_prompt gates the interactive last resort.
        self.pat_value = pat_value
        self.pat_env_var = pat_env_var or os.environ.get("TABLEAU_MIGRATION_PAT_ENV_VAR")
        self.env_file = env_file or os.environ.get("TABLEAU_MIGRATION_ENV_FILE")
        self.keyring_service = keyring_service or os.environ.get("TABLEAU_MIGRATION_KEYRING_SERVICE")
        self.allow_prompt = allow_prompt
        # Value-free trace of which credential layer last answered (set by _resolve_pat); never a
        # token value. None until a PAT is resolved.
        self._pat_source = None
        # Populated by the real list_* implementation (catalog id -> display name) so asset_name
        # can report human names; empty until the network seam is built.
        self._name_by_id = {}

    @staticmethod
    def _select_by_name(catalog, wanted_names):
        """Pick assets from a fetched catalog *by name* -- pure, deterministic, no I/O.

        ``catalog`` is an iterable of ``{"id":.., "name":..}`` dicts (what a Tableau REST *list*
        call yields). ``wanted_names`` is the names to keep, matched case-insensitively; an empty
        / ``None`` filter keeps everything. Returns a list of ``(id, name)`` sorted by name then
        id. Entries without an id are skipped; duplicate names each yield their own id.

        This is the implemented heart of "discover by name" -- the real ``list_*`` methods only
        have to supply ``catalog`` from the network and store the resulting id->name map.
        """
        wanted = None
        if wanted_names:
            wanted = {str(n).strip().casefold() for n in wanted_names if str(n).strip()}
            if not wanted:  # an all-blank filter is treated as "keep everything"
                wanted = None
        picked = []
        for entry in catalog:
            cid = entry.get("id")
            if cid is None:
                continue
            name = str(entry.get("name", "")).strip()
            if wanted is None or name.casefold() in wanted:
                picked.append((cid, name))
        picked.sort(key=lambda pair: (pair[1].casefold(), str(pair[0])))
        return picked

    def _not_implemented(self, what):
        return NotImplementedError(
            f"LiveTableauSource.{what} is a seam: implement Tableau REST/Metadata-API access "
            f"(see the class docstring and resources/orchestration.md). Use "
            f"InMemoryTableauSource or LocalFilesSource for offline runs."
        )

    def _resolve_pat(self):
        """Resolve the Tableau PAT *secret* at run time, Key-Vault-free first.

        Delegates to the layered resolver in :mod:`credential_resolver`, which tries, in order: an
        explicit ``pat_value``, the ``pat_env_var`` environment variable, that same key in an
        ``env_file`` ``.env``, an OS-keyring secret under ``keyring_service`` (only if the optional
        ``keyring`` package is installed), then -- when ``allow_prompt`` is set and a console is
        attached -- an interactive ``getpass`` prompt. This lets a local / POC run authenticate with
        no Azure Key Vault. The resolved token is returned to the caller only; it is never logged,
        persisted, or stored on the instance (only the value-free ``_pat_source`` layer label is
        kept). When no local layer is configured/available, falls back to the enterprise Key Vault
        seam :meth:`_resolve_pat_from_key_vault`.
        """
        from credential_resolver import resolve_secret, CredentialNotFound
        try:
            resolved = resolve_secret(
                "Tableau personal access token secret",
                explicit=self.pat_value,
                env_var=self.pat_env_var,
                env_file=self.env_file,
                keyring_service=self.keyring_service,
                keyring_username=self.pat_name,
                allow_prompt=self.allow_prompt,
                prompt_text="Tableau personal access token secret: ",
            )
        except CredentialNotFound:
            return self._resolve_pat_from_key_vault()
        self._pat_source = resolved.source
        return resolved.value

    def _resolve_pat_from_key_vault(self):
        """SEAM: fetch the PAT *secret* from Azure Key Vault at run time (enterprise alternative).

        Used only when no local credential layer (see :meth:`_resolve_pat`) is configured or yields a
        value. Implement with the Azure CLI already on the box::

            az keyvault secret show --vault-name <self.key_vault_name> \\
                --name <self.pat_secret_name> --query value -o tsv

        or ``azure-identity`` ``DefaultAzureCredential`` + ``azure-keyvault-secrets``
        ``SecretClient``. Return the token string; never log it, never persist it, never place it
        in the report. Raises until implemented.
        """
        raise self._not_implemented("_resolve_pat")

    def _signin(self, pat_secret):
        """SEAM: exchange ``self.pat_name`` + ``pat_secret`` for an ``X-Tableau-Auth`` token."""
        raise self._not_implemented("_signin")

    def list_datasources(self):
        # Real impl: catalog = <GET .../datasources, paged>; then
        #   picked = self._select_by_name(catalog, self.datasource_names)
        #   self._name_by_id.update(dict(picked)); return [cid for cid, _ in picked]
        raise self._not_implemented("list_datasources")

    def read_datasource(self, ds_id):
        raise self._not_implemented("read_datasource")

    def list_workbooks(self):
        # Real impl mirrors list_datasources against .../workbooks and self.workbook_names.
        raise self._not_implemented("list_workbooks")

    def read_workbook(self, wb_id):
        raise self._not_implemented("read_workbook")

    def asset_name(self, asset_id):
        return self._name_by_id.get(asset_id, str(asset_id))

    def describe(self):
        # Names and pointers only -- never the PAT value or any secret/GUID.
        return {
            "kind": type(self).__name__,
            "server_url": self.server_url,
            "site": self.site,
            "key_vault": self.key_vault_name,
            "pat_secret_name": self.pat_secret_name,
            "pat_name": self.pat_name,
            "fabric_workspace": self.fabric_workspace,
            "datasource_names": self.datasource_names,
            "workbook_names": self.workbook_names,
            "api_version": self.api_version,
            "implemented": False,
        }


# -- calculated-field extraction ----------------------------------------------
def _local(tag):
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _strip_brackets(name):
    if name and name.startswith("[") and name.endswith("]"):
        return name[1:-1]
    return name


# Viz-stage entry-point names tried (in order) when auto-loading Stream B's module.
_VIZ_ENTRY_POINTS = ("migrate_workbook", "migrate_twb_to_pbir", "build_pbir", "build_report")


def _island_qualified_calc_name(caption, datasource, used):
    """Island-qualified name for a repeat calc caption whose FORMULA differs, or ``None``.

    Tableau scopes calculated fields per DATASOURCE, so one consolidated multi-datasource workbook
    can legitimately declare the same caption twice with *different* formulas -- typically a
    dashboard copied to a second datasource whose calc was then edited (a swap calc repointed at
    that island's own parameter, an ``Age`` redefined as an LOD, ...). Collapsing those into one
    flat name space keeps the first and silently hands every OTHER island's worksheets the wrong
    formula: a wrong answer with no error, the worst failure class we ship.

    The suffix mirrors the island tag ``combine_descriptors`` already puts on colliding TABLE names
    (``pmdm__Program__c (Intake)``), so the same workbook reads the same way at every layer, and
    ``twb_to_pbir`` can rebuild the key from a pill's own datasource caption.

    Returns ``None`` when there is no datasource to name the repeat by (a worksheet-local
    ``<datasource-dependencies>`` copy), or when the qualified name is already taken -- the caller
    then drops the repeat exactly as before. Fail-closed: never invent an ambiguous second name.
    """
    if not (caption and datasource):
        return None
    name = f"{caption} ({datasource})"
    return None if name.lower() in used else name


def extract_calculations(xml_text, *, include_dimensions=False):
    """Pull measure calculated fields out of ``.tds`` / ``.twb`` XML.

    Returns ``(calcs, skipped)`` where ``calcs`` is a list of ``{"name", "formula", "internal_name"?}``
    ready to hand to ``assemble_import_model(calcs=...)`` and ``skipped`` records every calculated
    field deliberately left out, with a reason -- so nothing disappears silently. ``internal_name`` is
    the field's Tableau internal name (e.g. ``Calculation_0014172369248279``), included only when it
    differs from the caption -- an additive cross-layer join key so a translated measure can be bound
    back to its workbook usage. This matches ``connection_to_m.extract_calcs``'s convention so both
    calc extractors stamp the same key the model build reads for source identity / calc_bindings.

    Calculated fields live as ``<column caption=.. role=..><calculation class=.. formula=../></column>``.
    Only *measure*-role calcs become DAX measures; bins (``class='categorical-bin'``), empty
    formulas, caption-less fields, non-measure (dimension) calcs, and duplicate names are skipped
    and reported. Parsing is namespace-agnostic and tolerant of a leading BOM.

    De-duplication is per ``(caption, formula)``, not per caption: a repeat of a caption ALREADY
    seen with the SAME formula is skipped as a duplicate (the common case -- worksheet-local
    ``<datasource-dependencies>`` copies of the same field), but a repeat whose formula DIFFERS is
    a genuinely different calculation belonging to another datasource island and is kept under an
    island-qualified name (``"<caption> (<datasource>)"``, see
    :func:`_island_qualified_calc_name`). Without this the first island's formula silently answered
    for every island. Repeats we cannot name by island fall back to the original drop.

    ``include_dimensions`` (opt-in, default off) changes nothing about the measure path: when set,
    dimension-role calcs are no longer dropped into ``skipped`` but collected into a third returned
    list and the return shape becomes ``(calcs, skipped, dim_calcs)`` -- each dim entry is
    ``{"name", "formula", "role"}``, destined for ``translate_tableau_calc_to_column_dax`` as a DAX
    calculated column. The default (``include_dimensions=False``) return shape and contents are
    byte-for-byte unchanged.
    """
    calcs = []
    skipped = []
    dim_calcs = []
    try:
        root = ET.fromstring((xml_text or "").lstrip("\ufeff"))
    except ET.ParseError:
        return (calcs, skipped, dim_calcs) if include_dimensions else (calcs, skipped)

    # caption.lower() -> {formula: emitted name}. Keyed by BOTH caption and formula so a repeat of
    # the same calc collapses (as before) while a same-captioned calc with a DIFFERENT formula --
    # another datasource island's own version -- survives under an island-qualified name.
    seen = {}
    filter_sources = {}
    used = set()  # every emitted name, lower-cased; keeps an island-qualified name unique
    # Map each <column> element (by object identity) to its owning datasource caption. In a
    # multi-datasource workbook the same caption means different things per datasource, so a calc's
    # home island must be recorded for the M field resolver to be scoped to it. ``root`` stays alive
    # for the whole function, so id(col) below matches id(c) here. A None value (column under no
    # <datasource>, or single-datasource run) degrades to global resolution -- byte-identical.
    col_ds = {}
    ds_id_to_cap = {}
    for ds_el in (e for e in root.iter() if _local(e.tag) == "datasource"):
        ds_id = (ds_el.get("name") or "").strip()
        ds_name = ds_el.get("caption") or ds_id
        if not ds_name:
            continue
        if ds_id and ds_id not in ds_id_to_cap:
            ds_id_to_cap[ds_id] = ds_name
        for c in (x for x in ds_el.iter() if _local(x.tag) == "column"):
            col_ds.setdefault(id(c), ds_name)

    # Fallback worksheet-level <format attr='text-format' field='[ds].[usr:id:qk]' value='...'/>
    # for calculated fields that have no datasource-level default-format. Unanimous per island only.
    _ws_fmt_by_key = {}
    for _ws in (e for e in root.iter() if _local(e.tag) == "worksheet"):
        for _fmt in (x for x in _ws.iter() if _local(x.tag) == "format"):
            if (_fmt.get("attr") or "").strip().lower() != "text-format":
                continue
            _fld = (_fmt.get("field") or "").strip()
            _val = (_fmt.get("value") or "").strip()
            if not (_fld and _val) or "].[" not in _fld:
                continue
            _dsp, _instp = _fld.split("].[", 1)
            _ds_raw = _dsp.strip().strip("[]")
            _ds_cap = ds_id_to_cap.get(_ds_raw, _ds_raw)
            _inst = _instp.strip().rstrip("]")
            _parts = _inst.split(":")
            _fid = (_parts[1] if len(_parts) >= 2 else _inst).strip()
            if not _fid or _fid.startswith(":"):
                continue
            _pbi = tableau_measure_format_to_pbi(_val)
            if not _pbi:
                continue
            _ws_fmt_by_key.setdefault(((_ds_cap or "").lower(), _fid.lower()), set()).add(_pbi)
            _ws_fmt_by_key.setdefault((None, _fid.lower()), set()).add(_pbi)

    def _ws_calc_fmt(ds_cap, *ids):
        for _id in ids:
            _k = (str(_id or "").strip().strip("[]")).lower()
            if not _k:
                continue
            if ds_cap:
                _s = _ws_fmt_by_key.get((ds_cap.lower(), _k))
                if _s and len(_s) == 1:
                    return next(iter(_s))
            _s2 = _ws_fmt_by_key.get((None, _k))
            if _s2 and len(_s2) == 1:
                return next(iter(_s2))
        return None

    def _claim(caption, formula, col_el, *, row_filter=False):
        """Reserve an emitted name for this calc, or ``None`` when it is a true duplicate.

        First sighting of a caption keeps the caption verbatim (byte-identical to the previous
        caption-only dedup). A repeat with the same formula is a duplicate. A repeat whose formula
        differs is another island's calc and gets an island-qualified name when one is available.
        """
        low = caption.lower()
        island = col_ds.get(id(col_el))
        key = (low, formula, col_el.get("name"))
        scoped_copy = False
        if row_filter and island and key[2]:
            sources = filter_sources.setdefault(key, set())
            scoped_copy = bool(sources and island not in sources)
            sources.add(island)
        forms = seen.get(low)
        if forms is None:
            seen[low] = {formula: caption}
            used.add(low)
            return caption
        if formula in forms and not scoped_copy:
            return None
        alt = _island_qualified_calc_name(caption, island, used)
        if alt is None:
            return None
        forms[formula] = alt
        used.add(alt.lower())
        return alt

    dim_by_sig = {}
    for col in (e for e in root.iter() if _local(e.tag) == "column"):
        calc_el = next((c for c in list(col) if _local(c.tag) == "calculation"), None)
        if calc_el is None:
            continue
        internal_name = _strip_brackets(col.get("name") or "") or None
        caption = col.get("caption") or internal_name or ""
        cls = (calc_el.get("class") or "tableau").lower()
        formula = calc_el.get("formula") or ""
        role = (col.get("role") or "measure").lower()

        if col.get("param-domain-type") is not None:
            # A Tableau PARAMETER embedded as a column (its `<calculation>` formula is just the
            # default value, e.g. `"Sub Category"`). Parameters are handled by the parameter
            # translator, never emitted as measures -- otherwise they become phantom constants.
            skipped.append({"name": caption, "reason": "Tableau parameter (not a measure)"})
            continue
        if cls == "categorical-bin" or not formula.strip():
            skipped.append({"name": caption, "reason": "no formula / bin calculation"})
            continue
        if not caption:
            skipped.append({"name": "", "reason": "calculated field without a caption/name"})
            continue
        if role != "measure":
            if not include_dimensions:
                skipped.append({"name": caption, "reason": f"non-measure calculated field (role={role})"})
                continue
            # Preserve per-island copies of field-referencing dimension calcs across consolidated
            # multi-datasource workbooks (e.g. ``Age Bins Label`` authored in both Clients and
            # Assessments, plus parameter-driven row filters) so each island materializes its own
            # column on its own physical table instead of dropping the second island as a duplicate.
            # Zero-field constants like ``TODAY()`` stay single-copy.
            per_island_dim = ("[" in formula)
            emitted = _claim(caption, formula, col, row_filter=per_island_dim)
            cur_ds = col_ds.get(id(col))
            if emitted is None:
                # When a zero-field constant (e.g. ``TODAY()``) is declared identically in multiple
                # datasources, record every declaring datasource on the kept single-copy entry so
                # multi-island ref isolation makes it visible ONLY to the islands that declared it.
                if not per_island_dim and cur_ds:
                    prev = dim_by_sig.get((caption.lower(), formula.strip()))
                    if prev is not None:
                        dss = prev.setdefault("datasources", [prev["datasource"]] if prev.get("datasource") else [])
                        if cur_ds not in dss:
                            dss.append(cur_ds)
                skipped.append({"name": caption, "reason": "duplicate calculated-field name"})
                continue
            dim_entry = {"name": emitted, "formula": formula, "role": role}
            if internal_name and internal_name.lower() != caption.lower():
                dim_entry["internal_name"] = internal_name
            if emitted != caption:
                dim_entry["base_name"] = caption
            dim_entry["datasource"] = cur_ds
            if not per_island_dim:
                dim_by_sig[(caption.lower(), formula.strip())] = dim_entry
            dim_calcs.append(dim_entry)
            continue
        emitted = _claim(caption, formula, col)
        if emitted is None:
            skipped.append({"name": caption, "reason": "duplicate calculated-field name"})
            continue
        entry = {"name": emitted, "formula": formula}
        if internal_name and internal_name.lower() != caption.lower():
            entry["internal_name"] = internal_name
        if emitted != caption:
            entry["base_name"] = caption
        entry["datasource"] = col_ds.get(id(col))
        if related_fixed_lod_shape(formula):
            proof = related_fixed_lod_usage(root, entry["datasource"], internal_name, row_filter_field_references)
            if proof is not None:
                entry["related_fixed_lod_usage"] = proof
        # Tableau's declared result type, carried so the model build can recognise a STRING-valued
        # measure (a categorical label calc such as ``IF SUM([Profit]) < 0 THEN "negative" ELSE
        # "positive" END``) and give it a colour twin. Additive; absent when undeclared.
        _dt = (col.get("datatype") or "").strip()
        if _dt:
            entry["datatype"] = _dt
        # Author's explicit number format (currency/percent/precision) declared on the calc
        # <column @default-format>. Conservatively decoded (explicit c/n/p/* codes only; the
        # ambiguous built-in C<lcid>% form is declined) so the measure keeps the author's format
        # instead of degrading to the raw number. Additive: absent when there is no decodable code.
        fmt = (tableau_measure_format_to_pbi(col.get("default-format"))
               or _ws_calc_fmt(entry.get("datasource"), internal_name, caption))
        if fmt:
            entry["format_string"] = fmt
        calcs.append(entry)

    return (calcs, skipped, dim_calcs) if include_dimensions else (calcs, skipped)


# -- orchestration helpers -----------------------------------------------------
_INVALID_FS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


# Longest folder/report base name this tool will emit. A rebuilt PBIR project nests the SAME base
# name TWICE (``pbip/<base>/<base>.Report/...``) before a deeply-nested
# ``definition/pages/<page>/visuals/<visual>/visual.json`` tail, so an untrimmed base is spent twice
# against the Windows MAX_PATH budget. Measured on a real customer workbook: a 77-char title pushed
# ``visual.json`` to 278 chars. The files were written correctly (the writer uses ``\\?\``), but
# Power BI Desktop could not READ them, so the project opened with an empty canvas -- the worst
# possible failure, because every artifact is present and correct on disk.
#
# 64 keeps both copies plus the ~101-char structural tail inside the budget for any reasonable output
# root, while staying long enough that real titles remain recognisable. Truncation is deterministic
# and collision-safe: a content hash of the FULL name is appended, so two workbooks sharing a long
# prefix still land in distinct folders and the same workbook always yields the same folder.
_MAX_FS_BASE = 64

# A canonical UUID stamped on the FRONT of a filename by a TRANSFER layer -- chat/Copilot
# attachments, portal and ticketing downloads, SharePoint -- e.g.
# ``0e7f6d6d-3d7b-44b3-bbb2-83cd83194c13-Network Operational PowerBI Mock - 24Jul26 ORC.twbx``.
# It is never part of a Tableau author's name, and it does real damage rather than just looking
# untidy: 36 characters plus a separator consume most of the ``_MAX_FS_BASE`` budget, so the
# author's ACTUAL name is truncated and a disambiguation hash appended. Measured on a real run --
# ``0e7f6d6d-3d7b-44b3-bbb2-83cd83194c13-Network Operationa-ac65b89d`` -- where the meaningful part
# of the name survived as the word "Operationa". It also defeats the name-based
# workbook<->datasource rebind index, because two attachments of the same asset carry DIFFERENT
# uuids and so no longer match each other.
#
# Strict by design: the canonical 8-4-4-4-12 hex shape, anchored at position 0, followed by a
# separator, and applied only when a non-empty remainder survives. Local-file source ONLY -- a
# live/server asset name comes from Tableau itself and is authoritative, so it is never rewritten.
_TRANSFER_UUID_PREFIX = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}[-_ ]+")


def strip_transfer_uuid(stem):
    """Drop a transfer-layer UUID prefix from a filename stem. A no-op when none is present."""
    stripped = _TRANSFER_UUID_PREFIX.sub("", stem or "", count=1).strip()
    return stripped or (stem or "")


def _fs_safe(name, default="model"):
    """A filesystem-safe base for a name (no estate-wide de-duplication).

    Long names are truncated to ``_MAX_FS_BASE`` with a short content hash appended, so the emitted
    path stays inside the Windows MAX_PATH budget (see ``_MAX_FS_BASE``) without ever collapsing two
    distinct names onto one folder.
    """
    safe = _INVALID_FS.sub("_", name or "").strip().rstrip(".") or default
    if len(safe) <= _MAX_FS_BASE:
        return safe
    digest = hashlib.sha256(safe.encode("utf-8")).hexdigest()[:8]
    keep = _MAX_FS_BASE - len(digest) - 1
    return f"{safe[:keep].strip().rstrip('.')}-{digest}"


def _safe_folder(name, used):
    """A filesystem-safe, de-duplicated folder base for a model/report name."""
    base = _fs_safe(name, "datasource")
    candidate = base
    i = 2
    while candidate.lower() in used:
        candidate = f"{base}_{i}"
        i += 1
    used.add(candidate.lower())
    return candidate


def _table_display(rel):
    return rel.get("name") or rel.get("item") or "Table"


def _eligible_tables(descriptor):
    """Relations that ``assemble_import_model`` will emit as model tables (have columns)."""
    return [r for r in descriptor.get("relations", [])
            if r.get("kind") in ("table", "custom_sql") and r.get("columns")]


def _viz_adapter(cand, layout=None):
    """Adapt a viz entry point to the orchestrator's ``callable(twb_text, name) -> dict`` contract.

    Stream B's ``migrate_twb_to_pbir(text, *, report_name, dataset_name)`` takes the target name as
    keyword-only args, while a generic plugin may take ``(text, name)`` positionally. Inspect the
    signature so the workbook display name flows through as the report/dataset name either way.

    ``layout`` names the zone-layout engine (``"legacy"`` / ``"solver"``). It is BOUND HERE rather
    than passed at each call site, so every path through the orchestrator picks it up and none can
    silently drop it. Capability-gated like every other optional binding: a viz stage whose
    signature has no ``layout`` parameter is called exactly as before, so an injected or older
    plugin keeps working and the default run stays byte-identical.
    """
    try:
        params = set(inspect.signature(cand).parameters)
    except (TypeError, ValueError):
        params = set()
    name_kwargs = {"report_name", "dataset_name"} & params
    supports_date = "date_binding" in params
    supports_rowcount = "row_count_binding" in params
    supports_measure = "measure_binding" in params
    supports_param = "param_binding" in params
    supports_model_table = "model_table" in params
    supports_field_map = "field_map" in params
    supports_column = "column_binding" in params
    supports_region = "region_binding" in params
    supports_month_trunc = "month_trunc_binding" in params
    supports_resources = "resources" in params
    supports_layout = "layout" in params
    def _call(twb_text, name, date_binding=None, measure_binding=None, row_count_binding=None,
              param_binding=None, model_table=None, field_map=None, column_binding=None,
              resources=None, region_binding=None, month_trunc_binding=None):
        if name_kwargs:
            kwargs = {k: name for k in name_kwargs}
            if supports_date and date_binding is not None:
                kwargs["date_binding"] = date_binding
            if supports_rowcount and row_count_binding is not None:
                kwargs["row_count_binding"] = row_count_binding
            if supports_measure and measure_binding is not None:
                kwargs["measure_binding"] = measure_binding
            if supports_param and param_binding is not None:
                kwargs["param_binding"] = param_binding
            if supports_model_table and model_table is not None:
                kwargs["model_table"] = model_table
            if supports_field_map and field_map is not None:
                kwargs["field_map"] = field_map
            if supports_column and column_binding is not None:
                kwargs["column_binding"] = column_binding
            if supports_region and region_binding is not None:
                kwargs["region_binding"] = region_binding
            if supports_month_trunc and month_trunc_binding is not None:
                kwargs["month_trunc_binding"] = month_trunc_binding
            if supports_resources and resources:
                kwargs["resources"] = resources
            if supports_layout and layout:
                kwargs["layout"] = layout
            return cand(twb_text, **kwargs)
        return cand(twb_text, name)
    return _call


def _resolve_viz_stage(injected, layout=None):
    """Resolve the optional workbook viz stage without ever hard-depending on it.

    An injected callable wins. Otherwise, if a ``twb_to_pbir`` module is importable (Stream B),
    bind the first recognized entry point. Returns a ``callable(twb_text, name) -> dict`` or
    ``None`` when no viz stage is available.

    ``layout`` selects the zone-layout engine and is bound into the adapter, so it reaches every
    call site through one seam. An injected stage is returned untouched -- a caller that supplies
    its own viz stage owns its own configuration.
    """
    if injected is not None:
        return injected
    try:  # mirror the package-or-flat import strategy used for the sibling modules above
        from . import twb_to_pbir as mod
    except ImportError:
        try:
            import twb_to_pbir as mod
        except ImportError:
            return None
    for fn in _VIZ_ENTRY_POINTS:
        cand = getattr(mod, fn, None)
        if callable(cand):
            return _viz_adapter(cand, layout=layout)
    return None


def _migrate_one_datasource(source, ds_id, sm_dir, used_folders, pbip_dir=None, ds_claims=None,
                            approved_calc_dax=None, storage_decisions=None, physical_name=None):
    """Drive the full per-datasource pipeline. Returns a report detail dict (never raises).

    When ``ds_claims`` is given, every input claims its names even if its own model fails to
    build. Only successful builds supply data to consumers; a failed twin cannot make another
    datasource the unambiguous owner of a shared name.
    """
    name = source.asset_name(ds_id)
    detail = {"name": name, "source_id": str(ds_id)}
    if physical_name is not None:
        detail["physical_name"] = physical_name

    claim = {"name": name, "source_id": str(ds_id)}
    text = None
    try:
        text = source.read_datasource(ds_id)
        descriptor = parse_tds(text)
    except Exception as exc:  # unreadable / malformed asset -> isolate it, keep the estate going
        detail.update(status="error", error=f"{type(exc).__name__}: {exc}")
        return detail
    finally:
        if ds_claims is not None:
            _record_datasource_claim(ds_claims, claim, text)

    connector = descriptor.get("connection_class") or None
    calcs, skipped_calcs, dim_calcs = extract_calculations(text, include_dimensions=True)
    # Thread Tableau parameters into the assembler so parameter-driven swap calcs (e.g. a measure
    # swap over aggregations -> SWITCH over a what-if value table) translate here exactly as they do
    # on the direct migrate_datasource path. Sources without parameters yield [], keeping the default
    # semantic-model output byte-identical.
    try:
        parameters = parse_parameters(text)
    except Exception:
        parameters = []
    decision = select_storage_mode(
        descriptor,
        storage_decision=_storage_decision_for(descriptor.get("datasource_name") or name, 
                                              storage_decisions))
    detail.update(connector=connector, skipped_calcs=skipped_calcs, dim_calcs=dim_calcs)

    if decision.get("mode") is None:
        detail.update(status="fallback", storage_mode=None, storage_decision=decision,
                      reason=decision.get("rationale"),
                      fallback_path=decision.get("fallback") or FALLBACK_NEEDS_DECISION)
        return detail

    # Preflight: model-table display names must each map to a distinct, writable TMDL part.
    # Case-insensitive duplicates (same file on Windows) or path-unsafe characters would
    # silently overwrite or nest parts -> refuse rather than emit a broken model.
    disp = [_table_display(r) for r in _eligible_tables(descriptor)]
    lowered = [d.lower() for d in disp]
    dups = sorted({d for d in disp if lowered.count(d.lower()) > 1})
    unsafe = sorted({d for d in disp if _INVALID_FS.search(d)})
    if dups or unsafe:
        problems = []
        if dups:
            problems.append(f"duplicate table display names {dups}")
        if unsafe:
            problems.append(f"path-unsafe table display names {unsafe}")
        detail.update(status="error", storage_decision=decision,
                      error="; ".join(problems) + "; cannot emit a clean model")
        return detail

    # Flat-file Import (Excel/CSV or extract bundled inside a .tdsx/.twbx): materialize the embedded
    # data to an ABSOLUTE path so the emitted M's File.Contents loads in Power BI Desktop. A relative
    # path opens but loads NO data ("The supplied file path must be a valid absolute path"). A bundled
    # Excel/CSV is lifted out verbatim; an EXTRACT-backed source (only a .hyper packaged) is read to
    # one CSV per table and built as a local-CSV Import model. A live DB source (Snowflake/Databricks/
    # SQL Server/...) carries no flatfile_filename -> no-op; its connection string is left as-is.
    # Resolve the output folder name up-front (mutates used_folders -> call exactly once) so flat-file
    # data can land INSIDE the .pbip project below.
    safe_base = physical_name if physical_name is not None else _safe_folder(name, used_folders)

    flatfile_path = None
    table_csv_paths = None
    ff_mat = None
    if (descriptor.get("flatfile_filename") or decision.get("import_from_extract")
            or _extract_is_only_data(descriptor, decision)):
        if pbip_dir is not None:
            # Land the data INSIDE the openable project (pbip/<name>/<name>.Data, beside the
            # .SemanticModel) so the whole folder is self-contained + portable; a relocatable
            # SourceFolder parameter (set below) points the emitted File.Contents at it.
            data_dir = os.path.join(pbip_dir, safe_base, safe_base + ".Data")
        else:
            data_dir = os.path.join(os.path.dirname(os.path.abspath(sm_dir)), "data",
                                    physical_name if physical_name is not None
                                    else re.sub(r"[^\w.-]+", "_", name) or "ds")
        try:
            if os.path.isdir(data_dir):
                shutil.rmtree(data_dir)  # clean rerun: never mix stale data files
        except OSError:
            pass
        try:
            ff_mat = materialize_bundled_flatfile_data(ds_id, descriptor, data_dir, model_name=name)
        except Exception:
            ff_mat = None
        if ff_mat and ff_mat.get("kind") == "flatfile":
            flatfile_path = ff_mat.get("flatfile_path")
        elif ff_mat and ff_mat.get("kind") == "csv":
            table_csv_paths = ff_mat.get("table_csv_paths")
        # Data landed inside the .pbip -> emit the relocatable SourceFolder parameter (default = the
        # absolute .Data folder) so moving/zipping the project only needs that one value re-pointed.
        if pbip_dir is not None and (flatfile_path or table_csv_paths):
            descriptor["flatfile_source_folder"] = os.path.abspath(data_dir)
    detail["flatfile_landed"] = flatfile_path
    if ff_mat is not None:
        detail["flatfile_data"] = {
            "landed": ff_mat.get("kind") is not None,
            "kind": ff_mat.get("kind"),
            "reason": ff_mat.get("reason"),
            "hyper_present": ff_mat.get("hyper_present", False),
        }

    # Extract-backed SaaS (import_from_extract) whose bundled .hyper did NOT materialize to CSV: fail
    # closed to the honest needs-storage-decision fallback rather than emitting a dataless/broken
    # model for an unmapped connector (the estate would otherwise write a model that opens with no
    # data). Mirrors the mode-None fallback above; the honest flatfile_data record is preserved.
    if decision.get("import_from_extract") and not table_csv_paths:
        detail.update(status="fallback", storage_mode=None, storage_decision=decision,
                      reason=(ff_mat or {}).get("reason") or decision.get("rationale"),
                      fallback_path=decision.get("fallback") or FALLBACK_NEEDS_DECISION)
        return detail

    try:
        if table_csv_paths:
            out = assemble_local_import_model(descriptor, model_name=name,
                                              table_csv_paths=table_csv_paths, calcs=calcs,
                                              dim_calcs=dim_calcs, parameters=parameters,
                                              from_extract=True,
                                              approved_calc_dax=approved_calc_dax)
        else:
            out = assemble_import_model(descriptor, model_name=name, calcs=calcs, dim_calcs=dim_calcs,
                                        parameters=parameters, approved_calc_dax=approved_calc_dax,
                                        flatfile_path=flatfile_path)
    except ValueError as exc:  # storage policy / no-columns -> documented needs-storage-decision fallback
        detail.update(status="fallback", storage_mode=None, storage_decision=decision,
                      reason=str(exc),
                      fallback_path=decision.get("fallback") or FALLBACK_NEEDS_DECISION)
        return detail
    except Exception as exc:
        detail.update(status="error", storage_decision=decision,
                      error=f"{type(exc).__name__}: {exc}")
        return detail

    model_parts = out["parts"]
    if physical_name is not None:
        model_parts = {**model_parts, PLATFORM_NAME_MARKER: "1\n"}
    folder = safe_base + ".SemanticModel"
    dest = os.path.join(sm_dir, folder)
    try:
        if os.path.isdir(dest):
            shutil.rmtree(_win_long_path(dest))  # clear stale parts so a rerun never leaves renamed/dropped tables
        write_model_folder(model_parts, dest)
    except OSError as exc:
        detail.update(status="error", storage_decision=decision, error=f"write failed: {exc}")
        return detail

    report = out["report"]
    decision = report.get("storage_decision", decision)  # canonical decision from the assembler

    # Additive local deliverable: an openable Power BI project (.pbip) per datasource so users can
    # double-click straight into Power BI Desktop. The semantic_models/ folder written above stays
    # the canonical output (byte-identical); this is a self-contained copy under pbip/<name>/ and
    # never alters it. A pbip write failure is non-fatal -- the model already landed, so the
    # datasource stays "migrated" and only pbip_folder is left None.
    pbip_folder = None
    if pbip_dir is not None:
        ds_pbip_dir = os.path.join(pbip_dir, safe_base)
        data_child = safe_base + ".Data"
        try:
            if os.path.isdir(ds_pbip_dir):
                # Clear stale project parts but KEEP the freshly-materialized <name>.Data folder
                # (landed above) so the flat-file data stays bundled inside the project.
                for _child in os.listdir(ds_pbip_dir):
                    if _child == data_child:
                        continue
                    _p = os.path.join(ds_pbip_dir, _child)
                    shutil.rmtree(_win_long_path(_p)) if os.path.isdir(_p) else os.remove(_win_long_path(_p))
            write_local_pbip(model_parts, ds_pbip_dir, model_name=safe_base,
                             swap_specs=(report.get("field_parameters") or {}).get("specs") or None,
                             **({"report_display_name": name} if physical_name is not None else {}))
            pbip_folder = f"pbip/{safe_base}/{safe_base}.pbip"
        except OSError:
            pbip_folder = None

    eligible = _eligible_tables(descriptor)
    measures = report.get("measures", [])
    translated = sum(1 for m in measures if m.get("status") == "translated")
    stubbed = sum(1 for m in measures if m.get("status") == "stub")
    calc_columns = report.get("calc_columns", [])
    cc_translated = sum(1 for c in calc_columns if c.get("status") == "translated")
    cc_stubbed = sum(1 for c in calc_columns if c.get("status") == "stub")
    fully = bool(decision.get("fully_supported"))

    # Honest flat-file data follow-up: a flat-file source whose data did NOT materialize to an
    # absolute path yields a model that opens but loads no rows. Record it as a follow-up (and force
    # the with-followups status) so the run never silently reports a clean migration of empty tables.
    followups = list(decision.get("manual_followups", []))
    if detail.get("flatfile_data") and not detail["flatfile_data"].get("landed"):
        _reason = detail["flatfile_data"].get("reason")
        _hint = {
            "hyperapi_unavailable": "bundles a .hyper extract but tableauhyperapi is not installed "
                                    "(pip install tableauhyperapi), so its data was not landed",
            "no_bundled_data": "bundles neither the source file nor a .hyper extract -- re-export "
                               "the .tdsx/.twbx with its extract included",
        }.get(_reason, f"data not materialized ({_reason})")
        followups.append(f"flat-file source {_hint}; the model opens but loads no rows until the "
                         "data file is supplied at an absolute path")
        fully = False

    # Header reconciliation follow-up: a Tableau alias whose physical header could not be located
    # positionally is emitted as a warning (never a wrong binding) -- surface it so the user can
    # confirm the source column mapping. Successful remaps need no follow-up (they load correctly).
    _hdr = report.get("flatfile_header_reconcile")
    if _hdr and _hdr.get("mismatches"):
        detail["flatfile_header_reconcile"] = _hdr
        for _mm in _hdr["mismatches"]:
            followups.append(
                f"flat-file column '{_mm.get('model_name')}' (Tableau source name "
                f"'{_mm.get('source_column')}') did not match any physical header in "
                f"'{_mm.get('relation')}' -- verify the source column name")
        fully = False
    elif _hdr and _hdr.get("remaps"):
        detail["flatfile_header_reconcile"] = _hdr

    detail.update(
        status="migrated" if fully else "migrated_with_followups",
        fully_supported=fully,
        storage_mode=decision.get("mode"),
        storage_decision=decision,
        m_connector=decision.get("connector"),
        output_folder=f"semantic_models/{folder}",
        pbip_folder=pbip_folder,
        translation_handoff=report.get("translation_handoff"),
        tables=report.get("tables", []),
        skipped_tables=report.get("skipped_tables", []),
        partitions_needs_review=report.get("partitions_needs_review", []),
        partitions_stubbed=report.get("partitions_stubbed", 0),
        table_count=len(report.get("tables", [])),
        column_count=sum(len(r.get("columns", [])) for r in eligible),
        measures=measures,
        measures_translated=translated,
        measures_stubbed=stubbed,
        calc_columns=calc_columns,
        calc_columns_translated=cc_translated,
        calc_columns_stubbed=cc_stubbed,
        column_prune=report.get("column_prune"),
        manual_followups=followups,
    )
    if parameter_warnings := (report.get("value_parameters") or {}).get("warnings"):
        detail["parameter_warnings"] = parameter_warnings
    if fanout := report.get("physical_join_fanout"):
        detail["physical_join_fanout"] = fanout
    if ds_claims is not None:
        claim.update(text=text, safe_base=safe_base, flatfile_path=flatfile_path,
                     table_csv_paths=table_csv_paths)
    return detail


def _rank_primary_datasource(inventory, ir):
    """Pick the primary embedded datasource (most worksheet usage) and the rest.

    ``inventory`` is a non-empty ``list_workbook_datasources`` list. When the workbook has a single
    real datasource it is the primary. With several, rank by how many worksheets in the viz IR bind
    to each (by caption or internal name), falling back to inventory order for ties / when no IR is
    available. Returns ``(primary, secondaries)``.
    """
    if len(inventory) == 1:
        return inventory[0], []
    counts = {}
    worksheets = (ir or {}).get("worksheets", []) if isinstance(ir, dict) else []
    for ws in worksheets:
        for key in (ws.get("datasource"), ws.get("datasource_name")):
            k = (key or "").strip().lower()
            if k:
                counts[k] = counts.get(k, 0) + 1

    def _score(d):
        keys = [(d.get("caption") or "").strip().lower(),
                (d.get("label") or "").strip().lower(),
                (d.get("name") or "").strip().lower()]
        return max((counts.get(k, 0) for k in keys if k), default=0)

    order = {id(d): i for i, d in enumerate(inventory)}
    ranked = sorted(inventory, key=lambda d: (-_score(d), order[id(d)]))
    primary = ranked[0]
    return primary, [d for d in inventory if d is not primary]


def _rebind_report_byPath(parts, model_folder_name):
    """Return a copy of viz report ``parts`` whose ``definition.pbir`` is bound to a sibling model.

    The viz stage bakes byPath ``../<dataset_name>.SemanticModel`` (the dataset name defaults to the
    workbook name). A self-contained workbook ``.pbip`` embeds the workbook's OWN datasource as a
    sibling model, so the report must instead point at ``../<model_folder_name>.SemanticModel``.
    Only the byPath target is rewritten; everything else in ``parts`` is untouched. Returns ``None``
    when there is no ``definition.pbir`` to rebind (the report cannot be opened as a project).
    """
    if not isinstance(parts, dict) or "definition.pbir" not in parts:
        return None
    out = dict(parts)
    try:
        doc = json.loads(out["definition.pbir"])
    except (ValueError, TypeError):
        return None
    target = f"../{model_folder_name}.SemanticModel"
    ref = doc.get("datasetReference")
    if isinstance(ref, dict) and isinstance(ref.get("byPath"), dict):
        ref["byPath"]["path"] = target
    else:
        doc["datasetReference"] = {"byPath": {"path": target}}
    out["definition.pbir"] = json.dumps(doc, indent=2)
    return out


_FIDELITY_DEFERRAL_MARKERS = (
    "aggregate/measure filter on ",   # B7: dropped aggregate/measure filter (visual renders without it)
    "grain not applied",              # date-grain approximation, fail-closed (visual still renders)
    "default continuous palette",     # colour scale fell back to Tableau's default palette (approx)
    "default palette",
)


def _fidelity_tier(status, visual_type, reason):
    """Additive tier for a viz-fidelity row: ``rebuilt`` | ``rebuilt_with_deferrals`` | ``degraded`` | ``empty``.

    A strictly additive refinement of ``status`` (never mutates it) so a visual that renders minus a
    deferred, fail-closed feature (a dropped aggregate/measure filter, a date-grain approximation, a
    default colour palette -- the documented faithful-or-stub deferrals) stops being conflated with an
    outright failure. ``empty`` = no faithful visual emitted; ``degraded`` = a rendered visual whose
    warning is a genuine degradation, not a known safe deferral; ``rebuilt`` = a clean rebuild.
    """
    reason = reason or ""
    if visual_type in (None, "unsupported"):
        return "empty"
    if status == "rebuilt":
        return "rebuilt_with_deferrals" if reason else "rebuilt"
    if any(m in reason for m in _FIDELITY_DEFERRAL_MARKERS):
        return "rebuilt_with_deferrals"
    return "degraded"


def _viz_worklist(result):
    """The per-visual remediation worklist a viz result already carries, or ``None``.

    ``twb_to_pbir`` COMPUTES this (``remediation_worklist.build_worklist`` over the same warnings +
    candidate records ``_viz_fidelity`` summarises) and hands it back on ``result["worklist"]`` -- but
    nothing on the ESTATE path carried it into ``report.json``, so the richest machine-readable
    artifact the engine produces was computed and then dropped exactly where an agent or CI job would
    read it. A consumer saw ``pending_gates[{gate: "dashboard_audit", count: N}]`` -- HOW MANY visuals
    need attention but not WHICH -- and had to re-derive the targets from the emitted PBIR, which is
    the drift the worklist exists to prevent.

    ``viz_fidelity`` is a thinner projection of the same facts (one row per worksheet); this is the
    full per-ITEM audit with severity, category and remediation text. Both are kept: the summary is
    what the report's own rollups count, the worklist is what a remediator acts on.

    Returns ``None`` when the worklist module was unimportable or the viz stage produced none, so a
    run without it is byte-identical to before (additive, never raises).
    """
    if not isinstance(result, dict):
        return None
    wl = result.get("worklist")
    return wl if isinstance(wl, dict) else None


def _viz_fidelity(result):
    """Per-worksheet rebuild fidelity from a viz result: ``[{worksheet, visual_type, status, reason, tier}]``.

    ``status`` is ``"rebuilt"`` for a worksheet emitted cleanly and ``"warned"`` for one the viz
    stage flagged (or an unsupported visual type). Dashboard-scope or unmatched warnings are kept as
    their own ``warned`` rows so nothing is dropped. Reasons reuse the engine's
    ``"manual attention required: "`` prefix. ``tier`` is an ADDITIVE refinement of ``status`` (see
    ``_fidelity_tier``) -- ``status`` itself is unchanged, so existing consumers are byte-identical.
    """
    ir = result.get("ir") if isinstance(result, dict) else None
    warnings = (result.get("warnings") if isinstance(result, dict) else None) or []
    worksheets = (ir or {}).get("worksheets", []) if isinstance(ir, dict) else []
    ws_names = {w.get("name") for w in worksheets}

    # One worksheet can fail in SEVERAL distinct ways -- an unbound row count, a dropped filter, a
    # deferred visual -- and only the FIRST was ever carried into the report; the rest were discarded
    # here, silently. That is the honesty contract inverted: the reader is told a worksheet is warned
    # and given one cause, with no signal that others exist. It also hides the most specific finding
    # whenever a coarser one happens to be recorded first (measured: a `table-calc filter` diagnosis
    # disappeared behind a generic "no usable field bindings" note on the same sheet).
    #
    # Kept ADDITIVE: `reason` still carries the first warning byte-for-byte, so every existing
    # consumer is unchanged, and the remainder are exposed under a new `additional_reasons` key that
    # is present only when there IS more to say.
    warned_ws, warned_more, extra = {}, {}, []
    # Candidates the viz stage dropped WITHOUT emitting a page (#188). The flag is stamped at the
    # drop site itself (``twb_to_pbir._warn_no_page``), so this is a structural fact rather than a
    # reason-text match -- prose is not a contract.
    no_page = set()
    for w in warnings:
        if w.get("page_emitted") is False and w.get("name"):
            no_page.add(w.get("name"))
        if w.get("scope") == "worksheet" and w.get("name") in ws_names:
            nm = w.get("name")
            if nm not in warned_ws:
                warned_ws[nm] = w.get("reason")
            elif w.get("reason") not in (warned_ws[nm],) + tuple(warned_more.get(nm, ())):
                warned_more.setdefault(nm, []).append(w.get("reason"))
        else:
            extra.append(w)

    fidelity = []
    for ws in worksheets:
        nm, vt = ws.get("name"), ws.get("visual_type")
        if nm in warned_ws:
            _row = {"worksheet": nm, "visual_type": vt,
                    "status": "warned", "reason": warned_ws[nm],
                    "tier": _fidelity_tier("warned", vt, warned_ws[nm])}
            if nm in no_page:
                _row["page_emitted"] = False
            if warned_more.get(nm):
                _row["additional_reasons"] = list(warned_more[nm])
            fidelity.append(_row)
        elif vt in (None, "unsupported"):
            _r = "manual attention required: unsupported visual type"
            fidelity.append({"worksheet": nm, "visual_type": vt, "status": "warned",
                             "reason": _r, "tier": _fidelity_tier("warned", vt, _r)})
        else:
            _note = ws.get("fidelity_note")
            fidelity.append({"worksheet": nm, "visual_type": vt,
                             "status": "rebuilt", "reason": _note,
                             "tier": _fidelity_tier("rebuilt", vt, _note)})
    for w in extra:
        _row = {"worksheet": w.get("name"), "visual_type": w.get("scope"),
                "status": "warned", "reason": w.get("reason"),
                "tier": _fidelity_tier("warned", w.get("scope"), w.get("reason"))}
        if w.get("page_emitted") is False:
            _row["page_emitted"] = False
        fidelity.append(_row)
    return fidelity


def _visual_calc_rollup(result):
    """Additive routing-decision rollup for the view-only quick-table-calc -> Visual-Calculation path.

    Summarizes the per-visual ``visual_calc`` facts the viz stage recorded on its candidate records
    (see ``twb_to_pbir._apply_visual_calcs``): how many worksheets were emitted as Power BI Visual
    Calculations (split by marks role and by calc family), how many carried a hidden inner calc in a
    two-pass chain, and how many were routed to review (with reasons). Purely a CONSUMER of facts the
    viz stage already produced -- it never re-derives a calc. Returns ``None`` when no visual-calc
    facts were recorded, so the report key is added ONLY when the path actually fired (byte-identical
    otherwise).
    """
    records = result.get("candidate_records") if isinstance(result, dict) else None
    facts = [r.get("visual_calc") for r in (records or [])
             if isinstance(r, dict) and isinstance(r.get("visual_calc"), dict)]
    if not facts:
        return None
    emitted = [f for f in facts if f.get("status") == "emitted"]
    review = [f for f in facts if f.get("status") == "review"]
    families = {}
    for f in emitted:
        fam = f.get("family") or "unknown"
        families[fam] = families.get(fam, 0) + 1
    rollup = {
        "emitted_total": len(emitted),
        "review_total": len(review),
        "by_role": {
            "value": sum(1 for f in emitted if f.get("role") == "value"),
            "color": sum(1 for f in emitted if f.get("role") == "color"),
        },
        "chained": sum(1 for f in emitted
                       if any(vc.get("is_inner") for vc in (f.get("visual_calcs") or []))),
        "families": families,
        "worksheets": [
            {"worksheet": f.get("worksheet"), "status": f.get("status"),
             "role": f.get("role"), "family": f.get("family"),
             "axis": f.get("axis"), "reason": f.get("reason")}
            for f in facts],
    }
    return rollup


def _color_scale_rollup(result):
    """Additive disclosure rollup for heat-scale fills that rode Tableau's DEFAULT continuous palette.

    When a table/matrix colour gradient carried no serialised ``<color-palette>`` (the author left the
    heatmap on Tableau's default automatic ramp, which serialises no colours), the viz stage synthesises
    a faithful-direction default gradient and stamps ``default_palette`` on the per-visual
    conditional-format / visual-calculation fact (see ``twb_to_pbir._parse_color_gradient`` and
    ``_disclose_default_palette``). The colour IS emitted -- strictly better than the prior silent drop --
    but it is an APPROXIMATION of the source, so this rollup names the affected worksheets in the report.
    The per-worksheet disclosure warning can be collapsed by ``_viz_fidelity``'s one-reason-per-worksheet
    summary (e.g. a heatmap that also warns on date grain), so this rollup GUARANTEES the approximation
    stays visible. Purely a CONSUMER of facts the viz stage already produced -- it never re-derives a
    palette; returns ``None`` when no default palette was synthesised (report byte-identical otherwise).
    """
    records = result.get("candidate_records") if isinstance(result, dict) else None
    worksheets = []
    for r in (records or []):
        if not isinstance(r, dict):
            continue
        cf, vc = r.get("conditional_format"), r.get("visual_calc")
        defaulted = ((isinstance(cf, dict) and cf.get("default_palette"))
                     or (isinstance(vc, dict) and vc.get("default_palette")))
        if defaulted:
            nm = r.get("worksheet")
            if nm and nm not in worksheets:
                worksheets.append(nm)
    if not worksheets:
        return None
    return {
        "count": len(worksheets),
        "worksheets": worksheets,
        "note": ("background colour scale used Tableau's default continuous palette (no serialised "
                 "colours); a default gradient was applied -- verify the colours against the source"),
    }


def _measure_filter_rollup(result):
    """Additive disclosure rollup for aggregate/measure filters the viz stage dropped to review.

    A Tableau worksheet filter on an aggregate (``SUM(Sales)``) or a calculated measure has no
    faithful slicer mapping -- ``twb_to_pbir._parse_filters`` warns ("aggregate/measure filter on
    '<field>' is not mapped to a slicer") and does NOT emit a possibly-wrong control (warn-never-wrong).
    That is the honest stub, but such a filter CHANGES THE NUMBERS a visual shows, and
    ``_viz_fidelity``'s one-reason-per-worksheet summary can collapse the warning behind another (e.g.
    a date-grain note on the same worksheet). This rollup scans the viz warnings and GUARANTEES every
    dropped aggregate/measure filter stays visible in the report, so a reviewer re-applies it manually.
    Purely a CONSUMER of warnings the viz stage already produced -- it emits nothing into the PBIR and
    never re-derives a filter; returns ``None`` when none were dropped (report byte-identical otherwise).
    """
    warnings = (result.get("warnings") if isinstance(result, dict) else None) or []
    seen, items = set(), []
    for w in warnings:
        if not isinstance(w, dict):
            continue
        reason = w.get("reason") or ""
        if "aggregate/measure filter on " not in reason:
            continue
        key = (w.get("name"), reason)
        if key in seen:
            continue
        seen.add(key)
        items.append({"worksheet": w.get("name"), "reason": reason})
    if not items:
        return None
    return {
        "count": len(items),
        "worksheets": items,
        "note": ("worksheet filter on an aggregate/calculated measure was left to review (no faithful "
                 "slicer mapping); it changes the values shown -- re-apply it as a visual-level filter "
                 "in Power BI"),
    }


_PBIP_WARN = "manual attention required: "


# The visualType -> required-roles table lives in ``pbir_lint`` (its R9 rule is the standing gate
# for this defect) and is READ here rather than copied. One table, two consumers: the emitter that
# must not produce an invalid visual, and the linter that must not let one through. Two copies would
# drift, and a gate drifting away from the emitter it guards is exactly what #137 was.


def _required_roles_table():
    """The shared table, or ``{}`` when ``pbir_lint`` cannot be imported.

    Fail-safe: an empty table means no visual is ever judged, which is the pre-#143 behaviour. A
    missing sibling module must not start emptying visuals.
    """
    try:
        import pbir_lint as _pl
        return _pl.REQUIRED_ROLES
    except Exception:  # pragma: no cover - sibling module is always importable in-package
        return {}


def _missing_required_role(vis, query_state):
    """Name a required role this visual no longer projects, or ``None`` when it is still valid.

    A visual whose ``visualType`` is unknown here returns ``None`` -- unknown means "we cannot
    judge", and emptying a visual we merely failed to recognise would be worse than the defect.
    """
    required = _required_roles_table().get((vis or {}).get("visualType"))
    if not required:
        return None
    for role in required:
        spec = (query_state or {}).get(role) or {}
        if not (spec.get("projections") or spec.get("fieldParameters")):
            return role
    return None


def _model_object_names(model_parts):
    """Collect every measure name and column name emitted by the model (lower-cased).

    Used to cross-check that the viz layer's field references resolve to a real model object.
    Names are gathered across *all* TMDL parts (measures live in ``_Measures``; columns in their
    table parts), so the check is robust to whether a table is in its own file or in ``model.tmdl``.
    """
    measures, columns = set(), set()
    for path, content in (model_parts or {}).items():
        if not (isinstance(content, str) and path.endswith(".tmdl")):
            continue
        for q, b in re.findall(r"(?m)^\s*measure\s+(?:'([^']+)'|([^\s=]+))", content):
            measures.add((q or b).lower())
        for q, b in re.findall(r"(?m)^\s*column\s+(?:'([^']+)'|([^\s=]+))", content):
            columns.add((q or b).lower())
    return measures, columns


def _ref_name_kind(field):
    """Return ``(property_name, "measure"|"column"|None)`` for a PBIR projection field node."""
    node = field if isinstance(field, dict) else {}
    if "Aggregation" in node:
        node = (node["Aggregation"] or {}).get("Expression", {}) or {}
    if "Measure" in node:
        return (node["Measure"] or {}).get("Property"), "measure"
    if "Column" in node:
        return (node["Column"] or {}).get("Property"), "column"
    return None, None


def _fp_swap_lookup(swap_specs):
    """``{lower-name: spec}`` for every convertible field-parameter swap.

    Keyed by the swap's ``calc_name``, ``display_col`` AND ``table_name`` (all lower-cased) so a
    report projection that named the parameter-driven measure calc under any of those resolves to
    its spec. Only specs that carry at least one resolvable ``entries`` candidate (a seed field) are
    indexed -- a spec with no seed cannot be rebound and must fall through to the drop path. Returns
    ``{}`` for ``None``/empty specs (the byte-identical no-swap path).
    """
    lut = {}
    for spec in (swap_specs or []):
        if not (isinstance(spec, dict) and (spec.get("entries") or [])):
            continue
        for key in (spec.get("calc_name"), spec.get("display_col"), spec.get("table_name")):
            if key:
                lut.setdefault(key.lower(), spec)
    return lut


def _ref_entity(field):
    """Return the ``SourceRef`` entity of a PBIR projection field node, or ``None``."""
    node = field if isinstance(field, dict) else {}
    if "Aggregation" in node:
        node = (node["Aggregation"] or {}).get("Expression", {}) or {}
    inner = (node.get("Measure") or node.get("Column") or {}) if isinstance(node, dict) else {}
    expr = (inner or {}).get("Expression") or {}
    return ((expr.get("SourceRef") or {}).get("Entity")) if isinstance(expr, dict) else None


def _fp_display_lookup(swap_specs):
    """``{(entity_lower, display_col_lower): spec}`` for every convertible field-parameter swap.

    Identifies a projection that names a field parameter's own DISPLAY column -- i.e. an axis the
    report bound as if the parameter table were an ordinary dimension table. Only specs with at
    least one resolvable candidate are indexed (an expansion needs a seed field). ``{}`` for
    ``None``/empty specs, which keeps the no-swap path byte-identical.
    """
    lut = {}
    for spec in (swap_specs or []):
        if not (isinstance(spec, dict) and (spec.get("entries") or [])):
            continue
        table, col = spec.get("table_name"), spec.get("display_col")
        if table and col:
            lut.setdefault((table.lower(), col.lower()), spec)
    return lut


def _strip_objects_for_refs(visual, dropped_refs):
    """Remove formatting objects scoped to a queryRef the visual no longer projects.

    PBIR scopes a per-column formatting rule with ``selector.metadata = <queryRef>``. When the
    reference crosscheck removes a projection -- typically a measure whose Tableau calc did not
    translate -- any rule scoped to it survives as a DANGLING reference into a measure the model
    does not contain. The visual then ships a conditional fill for a column that is not there.

    Exact-match only: an object is removed solely when its metadata is one of the queryRefs just
    dropped, so rules on surviving columns, and rules with no metadata scope at all (which apply to
    the whole visual), are left untouched. Returns the number of objects removed.
    """
    objects = visual.get("objects")
    if not (isinstance(objects, dict) and dropped_refs):
        return 0
    removed = 0
    for key in list(objects):
        entries = objects[key]
        if not isinstance(entries, list):
            continue
        kept = [e for e in entries
                if not (isinstance(e, dict)
                        and ((e.get("selector") or {}).get("metadata") in dropped_refs))]
        removed += len(entries) - len(kept)
        if kept:
            objects[key] = kept
        else:
            del objects[key]
    if not objects:
        visual.pop("objects", None)
    return removed


def _strip_unbound_visual_formatting(report_parts, model_surface):
    """Remove only optional formatting properties that evaluate a missing model field."""
    from pbir_lint import _load_json, missing_model_refs

    changes = []
    for path in sorted(report_parts):
        if not path.endswith("/visual.json"):
            continue
        doc = _load_json(report_parts, path)
        if not isinstance(doc, dict):
            continue
        vis = doc.get("visual") or {}
        removed = {}
        for slot in ("objects", "visualContainerObjects"):
            objects = vis.get(slot)
            if not isinstance(objects, dict):
                continue
            for kind, items in list(objects.items()):
                if not isinstance(items, list):
                    continue
                kept = []
                for item in items:
                    props = item.get("properties") if isinstance(item, dict) else None
                    if not isinstance(props, dict):
                        kept.append(item)
                        continue
                    lost = False
                    for prop, node in list(props.items()):
                        missing = list(missing_model_refs(node, model_surface))
                        if missing:
                            removed.setdefault(f"{kind}.{prop}", set()).update(
                                f"{ref_kind.lower()} {entity!r}[{field}]" for ref_kind, entity, field in missing)
                            del props[prop]
                            lost = True
                    if props or not lost:
                        kept.append(item)
                if kept:
                    objects[kind] = kept
                else:
                    del objects[kind]
            if not objects:
                vis.pop(slot, None)
        if removed:
            report_parts[path] = json.dumps(doc, indent=2)
            changes.append({"visual": doc.get("name"), "path": path, "properties": [
                {"property": prop, "references": sorted(refs)} for prop, refs in removed.items()]})
    return changes


def _entity_binding_mismatches(report_parts, model_parts):
    """Bindings whose COLUMN does not live on the ENTITY they name (#166 Case A).

    ``_crosscheck_report_refs`` validates against :func:`_model_object_names`, which flattens every
    column in the model into ONE set. That is deliberate and right for its job -- it exists to drop
    an optimistic ``_Measures[caption]`` bind that names nothing at all -- but it is **table-blind**,
    so a projection that names the WRONG table passes as long as some other table happens to own a
    column of that name. Reported from a 12-workbook Snowflake estate: a slicer and a chart bound to
    ``'Custom SQL Query'[NEW_TECHNOLOGY]`` where the column belongs to
    ``'Custom SQL Query (Upgrade Aircraft Installs)'``. Tableau writes a colliding base name as
    ``<Field> (<Object>)``; the MODEL layer resolves that disambiguation and the REPORT layer did
    not, so it fell back to the base table.

    It stayed hidden because the table was a stub: with an empty partition there is nothing to
    separate *"wrong table, still empty"* from *"right table, still empty"*. Power BI reports
    ``Missing_References`` only once real data exists.

    DISCLOSURE, NOT A DROP. The cross-check's contract is *drop rather than mis-bind*, and dropping
    on an entity mismatch would be a behaviour change on a path that currently ships correct output:
    measured across the 34-workbook corpus at 2.332.0 -- **544 visual query bindings, resolved
    through each report's own ``definition.pbir`` byPath pointer** -- there are **0** entity
    mismatches and 0 dangling columns, so this fires on nothing we can currently build. Naming it
    costs nothing and makes the shape visible at BUILD time instead of at first refresh.

    (Two earlier measurements of mine reported 109 and then 88 mismatches. Both compared the bare
    ``reports/`` tree against the ``pbip/`` model -- different trees. Recorded because the wrong
    number was confident, plausible, and produced twice.)
    """
    by_table = {}
    for path, content in (model_parts or {}).items():
        if not (isinstance(content, str) and path.endswith(".tmdl")):
            continue
        m = re.search(r"(?m)^table\s+(?:'((?:[^']|'')+)'|(\S+))\s*$", content)
        if not m:
            continue
        name = (m.group(1) or m.group(2)).replace("''", "'").lower()
        cols = {(a or b).replace("''", "'").lower()
                for a, b in re.findall(r"(?m)^\s*column\s+(?:'((?:[^']|'')+)'|([^\s=]+))", content)}
        by_table.setdefault(name, set()).update(cols)
    if not by_table:
        return []

    out = []

    def _walk(node, path, in_query=False):
        if isinstance(node, dict):
            for k, v in node.items():
                _walk(v, path, in_query or k == "query")
            if not in_query:
                return
            col = node.get("Column")
            if not isinstance(col, dict):
                return
            ent = ((col.get("Expression") or {}).get("SourceRef") or {}).get("Entity")
            prop = col.get("Property")
            if not (ent and prop):
                return
            e, p = ent.lower(), prop.lower()
            known = by_table.get(e)
            if known is None or p in known:
                return                      # unknown entity is the cross-check's business, not ours
            owners = sorted(t for t, cs in by_table.items() if p in cs)
            if not owners:
                return                      # dangles everywhere -- already the cross-check's job
            out.append({"part": path, "entity": ent, "column": prop, "owned_by": owners})
        elif isinstance(node, list):
            for v in node:
                _walk(v, path, in_query)

    for path, content in (report_parts or {}).items():
        if not path.endswith("visual.json"):
            continue
        try:
            _walk(json.loads(content) if isinstance(content, str) else content, path)
        except (TypeError, ValueError):
            continue
    return out


def _scatter_lost_grouping(vis, qs):
    """True when ``vis`` is a ``scatterChart`` with aggregated X/Y and no grouping role (#173).

    Power BI Desktop raises ``DataViewMappingError_ScatterGroupingValues`` on this shape even
    though ``powerbi-report-author validate`` marks Category optional. Mirrors
    ``pbir_lint._lint_scatter_grouping`` so the crosscheck never leaves a broken scatter behind
    after dropping a dangling Category/Series column.
    """
    if (vis or {}).get("visualType") != "scatterChart" or not isinstance(qs, dict) or not qs:
        return False
    if any((qs.get(r) or {}).get("projections") or (qs.get(r) or {}).get("fieldParameters")
           for r in ("Category", "Series", "Play")):
        return False
    for axis in ("X", "Y"):
        projs = (qs.get(axis) or {}).get("projections") or []
        if not projs:
            return False
        for proj in projs:
            fld = (proj or {}).get("field")
            if not isinstance(fld, dict) or not ({"Aggregation", "Measure"} & set(fld)):
                return False
    return True


def _crosscheck_report_refs(report_parts, model_parts, swap_specs=None):
    """Reconcile viz projections against the emitted model: REBIND a measure the model remodeled as
    a field parameter, else DROP a reference the model did not emit.

    ``twb_to_pbir._resolve_field`` binds a calculated-field reference optimistically to
    ``_Measures[<caption>]`` without validating it against the emitted model (the field index
    only knows physical columns). So a calc that the model rebuilt as a *column* (a dimension-role
    calc), stubbed, or dropped leaves a **dangling** ``_Measures[X]`` reference -- a "missing field"
    in Power BI. At this seam both halves are in hand, so we deterministically verify every
    projection against the real model: a measure ref must name an emitted measure, a column ref an
    emitted column.

    A dangling measure ref gets one rescue before it is dropped: when the model remodeled that
    parameter-driven measure calc into a Power BI **field parameter** (``swap_specs`` from
    ``report["field_parameters"]["specs"]``), the projection is REBOUND to that field parameter --
    the role gets a seed projection (the parameter's first candidate measure) plus a sibling
    ``fieldParameters`` binding to the parameter's display column, exactly the expansion
    ``twb_to_pbir.field_parameter_table_visual`` emits. The visual then shows the selected measure
    (driven by a slicer on the field parameter) instead of silently losing its Y/Values. This is
    additive: with no ``swap_specs`` (or no matching swap) the reference falls through to the same
    drop path as before, so the no-swap result is byte-identical.

    A projection that is VALID but names a field parameter's own DISPLAY column is EXPANDED here
    for the same reason. A calc dimension the model remodeled into a field parameter resolves
    through ``column_binding`` to ``'<param>'[<param>]``, which is a real column -- so it passes the
    validity check and used to ship as a plain category axis. Power BI then groups by the
    parameter's OPTION LABELS ("Program Name", "Owner", ...) and repeats the same total against
    each: a silently wrong chart, not an error. The fix is the same expansion the measure rescue
    already builds -- a seed projection on the parameter's first candidate field plus a sibling
    ``fieldParameters`` binding -- which is what makes the axis actually swap. SLICERS are excluded:
    a slicer bound to that display column IS the picker (``field_parameter_slicer``), and visuals
    that already carry a ``fieldParameters`` block are skipped as before.

    Anything still unresolved is dropped (warn-never-wrong: drop rather than mis-bind); a visual that
    loses every projection is emptied to a placeholder zone so it never renders broken. Visuals that
    ALREADY encode a field parameter are skipped (a separately validated construct). Returns
    ``(report_parts, drops, rebinds)`` where ``drops`` is
    ``[{"visual", "dropped": [...], "emptied": bool}]`` and ``rebinds`` is
    ``[{"visual", "rebound": [...]}]``.
    """
    measures, columns = _model_object_names(model_parts)
    drops, rebinds = [], []
    if not (measures or columns):
        return report_parts, drops, rebinds  # no model object inventory -> do not risk false drops
    fp_lut = _fp_swap_lookup(swap_specs)
    fp_disp = _fp_display_lookup(swap_specs)
    seed_fn = None
    if fp_lut or fp_disp:  # only reach for the seed builder when a rebind/expansion is possible
        try:
            from . import twb_to_pbir as _tp
        except ImportError:
            try:
                import twb_to_pbir as _tp
            except ImportError:
                _tp = None
        seed_fn = getattr(_tp, "_fp_seed_projection", None) if _tp else None
        dflt_fn = getattr(_tp, "_fp_default_entry", None) if _tp else None
        if not callable(seed_fn):
            fp_lut, fp_disp = {}, {}  # cannot build a valid seed -> disable both, fall back to drop
        if not callable(dflt_fn):     # seed on the Tableau default when available, else branch 0
            dflt_fn = lambda spec: ((spec or {}).get("entries") or [None])[0]
    for path, content in list((report_parts or {}).items()):
        if not (isinstance(content, str) and path.endswith("visual.json")):
            continue
        try:
            j = json.loads(content)
        except (ValueError, TypeError):
            continue
        vis = j.get("visual") or {}
        qs = ((vis.get("query") or {}).get("queryState")) or {}
        if not qs or any(isinstance(s, dict) and s.get("fieldParameters") for s in qs.values()):
            continue
        # A slicer bound to a field parameter's display column IS the picker, never an expansion.
        is_slicer = "slicer" in str(vis.get("visualType") or "").lower()
        # Whether this visual ALREADY lacked a required role on the way in (#143). Only a role that
        # THIS pass empties is ours to act on -- a visual that arrived incomplete for some other
        # reason is out of scope, and emptying it here would be an unrelated behaviour change.
        was_missing_required = _missing_required_role(vis, qs)
        was_ungrouped_scatter = _scatter_lost_grouping(vis, qs)
        dropped, rebound = [], []
        dropped_refs = set()
        for role, spec in list(qs.items()):
            if not isinstance(spec, dict):
                continue
            kept, fp_binds = [], list(spec.get("fieldParameters") or [])
            for p in spec.get("projections", []):
                field = (p or {}).get("field") or {}
                name, kind = _ref_name_kind(field)
                # STRIP as well as lowercase. The model names a measure from the calc caption
                # ``.strip()``-ed, but the report keeps the caption VERBATIM -- so a Tableau field
                # whose name carries a trailing space (authors leave them constantly; Tableau shows
                # no difference) produced ``'Weighted Rank Score '`` in the report against
                # ``'Weighted Rank Score'`` in the model. The names then failed to match, the
                # crosscheck concluded the model never emitted it, and the column was silently
                # dropped from the visual -- a whole column missing from an otherwise correct table,
                # with a correctly-translated measure sitting unused in the model.
                low = name.strip().lower() if isinstance(name, str) else None
                ok = (low in measures if kind == "measure"
                      else low in columns if kind == "column"
                      else True)  # unknown ref shape -> keep (conservative)
                if ok:
                    ent = _ref_entity(field) if (kind == "column" and low and not is_slicer) else None
                    disp = fp_disp.get((ent.lower(), low)) if (ent and seed_fn) else None
                    if disp:  # a field parameter bound as a plain axis -> expand so it can swap
                        fp_binds.append({
                            "parameterExpr": {"Column": {
                                "Expression": {"SourceRef": {"Entity": disp["table_name"]}},
                                "Property": disp["display_col"]}},
                            "index": len(kept), "length": 1})
                        kept.append(seed_fn(dflt_fn(disp)))
                        rebound.append(f"{role}:column {name!r} -> field parameter expansion "
                                       f"{disp['table_name']}[{disp['display_col']}]")
                        continue
                    kept.append(p)
                    continue
                fp = fp_lut.get(low) if (kind == "measure" and low and seed_fn) else None
                if fp:  # model remodeled this measure calc as a field parameter -> rebind, not drop
                    fp_binds.append({
                        "parameterExpr": {"Column": {
                            "Expression": {"SourceRef": {"Entity": fp["table_name"]}},
                            "Property": fp["display_col"]}},
                        "index": len(kept), "length": 1})
                    kept.append(seed_fn(dflt_fn(fp)))
                    rebound.append(f"{role}:measure {name!r} -> field parameter "
                                   f"{fp['table_name']}[{fp['display_col']}]")
                else:
                    dropped.append(f"{role}:{kind or '?'} {name!r}")
                    if p.get("queryRef"):
                        dropped_refs.add(p["queryRef"])
            spec["projections"] = kept
            if fp_binds:
                spec["fieldParameters"] = fp_binds
            if not kept:
                del qs[role]
        if dropped or rebound:
            # A visual that lost EVERY role, lost a required role (#143), or is an aggregated
            # scatterChart that lost its sole grouping role (#173, DataViewMappingError) must be
            # demoted rather than shipped broken. Dropping ``query`` while keeping the original
            # data ``visualType`` still fails ``powerbi-report-author validate`` with
            # ``PBIR_QUERY_STATE_MISSING`` (#195), so convert the emptied visual cleanly into a
            # queryless placeholder ``textbox`` naming the dropped fields (valid PBIR, 0 validate
            # errors, and ``"query"`` absent).
            emptied = (
                not qs
                or (was_missing_required is None and _missing_required_role(vis, qs) is not None)
                or (not was_ungrouped_scatter and _scatter_lost_grouping(vis, qs))
            )
            orig_vt = vis.get("visualType") or "visual"
            if emptied:
                summary_refs = ", ".join(dropped[:4]) + (" (+more)" if len(dropped) > 4 else "")
                j.pop("filterConfig", None)
                j["visual"] = {
                    "visualType": "textbox",
                    "objects": {
                        "general": [{
                            "properties": {
                                "paragraphs": [{
                                    "textRuns": [{
                                        "value": f"Unbound visual ({orig_vt}): dropped {summary_refs}",
                                        "textStyle": {"fontSize": "10pt", "color": "#666666"},
                                    }]
                                }]
                            }
                        }]
                    },
                }
                vis = j["visual"]
            # A formatting object scoped to a projection we just dropped is now a dangling
            # reference: its ``selector.metadata`` names a queryRef the visual no longer projects.
            # Conditional fills are the common case -- a measure whose calc did not translate keeps
            # its per-column backColor rule -- and the leftover rule points at a measure the model
            # does not contain. Pruned by EXACT queryRef match against what was removed, so no
            # object scoped to a surviving projection is ever touched.
            if dropped_refs and not emptied:
                _strip_objects_for_refs(vis, dropped_refs)
            report_parts[path] = json.dumps(j, indent=2)
            if dropped:
                # An EMPTIED visual renders as an unbound placeholder and is blocking (#189).
                # Carry the severity ON THE ENTRY so consumers reading only ``pbip_ref_drops``
                # can triage without cross-referencing the worklist.
                drop_entry = {"visual": j.get("name"), "dropped": dropped, "emptied": emptied, "path": path,
                              "severity": "blocking" if emptied else "high"}
                if emptied:
                    drop_entry["original_visual_type"] = orig_vt
                drops.append(drop_entry)
            if rebound:
                rebinds.append({"visual": j.get("name"), "rebound": rebound})
    return report_parts, drops, rebinds


def _record_final_binding_warnings(entry, result, ref_drops, formatting_drops):
    """Carry final model-bound outcomes into the per-visual and per-worksheet handoffs."""
    if not ref_drops and not formatting_drops:
        return
    from remediation_worklist import build_worklist

    records = [dict(r) for r in result.get("candidate_records") or [] if isinstance(r, dict)]
    by_id = {r["visual"]: r for r in records if r.get("visual")}
    notes = []

    def note(drop, reason):
        vid = drop.get("visual")
        rec = by_id.get(vid)
        if rec is None and vid:
            path = drop.get("path", "").split("/")
            rec = {"visual": vid, "page": path[2] if len(path) >= 6 else None}
            records.append(rec)
            by_id[vid] = rec
        if rec is not None and drop.get("emptied"):
            rec["original_visual_type"] = drop["original_visual_type"]
            rec["visual_type"] = "textbox"
            rec["binding_status"] = "placeholder"
        notes.append({"scope": "worksheet", "name": (rec or {}).get("worksheet"),
                      "visual": vid, "reason": reason})

    for drop in ref_drops:
        tail = " (visual emptied)" if drop["emptied"] else ""
        what = "Replaced the chart with an unbound textbox; dropped " if drop["emptied"] else "Dropped "
        note(drop, f"{what}model reference(s) the model did not emit: "
                   f"{', '.join(drop['dropped'])}{tail}")
    for drop in formatting_drops:
        details = "; ".join(f"{p['property']} ({', '.join(p['references'])})" for p in drop["properties"])
        note(drop, f"Removed formatting with missing model fields: {details}")

    warnings = notes + list(result.get("warnings") or [])
    updated = {**result, "warnings": warnings, "candidate_records": records}
    entry["viz_fidelity"] = _viz_fidelity(updated)
    placeholders = {r.get("worksheet") for r in records if r.get("binding_status") == "placeholder"}
    still_built = {r.get("worksheet") for r in records
                   if r.get("visual") and r.get("binding_status") != "placeholder"}
    for row in entry["viz_fidelity"]:
        ws = row.get("worksheet")
        if ws and ws in placeholders:
            row["binding_status"] = "partial" if ws in still_built else "placeholder"
            if ws not in still_built:
                row["tier"] = "empty"
    entry["remediation_worklist"] = build_worklist(warnings, records)


_WRAP_AGG_DAX = {
    0: "SUM",
    1: "AVERAGE",
    2: "DISTINCTCOUNTNOBLANK",
    3: "MIN",
    4: "MAX",
    5: "COUNTA",
    6: "MEDIAN",
}


def _dax_table_ref(name):
    return "'" + str(name or "").replace("'", "''") + "'"


def _dax_bracket_ref(name):
    return "[" + str(name or "").replace("]", "]]") + "]"


def _projection_base_dax(field):
    """The DAX scalar/aggregate a PBIR projection field currently represents, or ``None``.

    This is the producer side of the row-predicate wrapper seam: a Tableau boolean calc filter with
    ``member='true'`` is a ROW keep, so the faithful Power BI form is
    ``CALCULATE(<this base>, FILTER('<table>', <predicate>))``. Only measure/aggregation projections
    are wrapped; categories stay untouched. Fail-closed: an unknown shape returns ``None`` so the
    caller can leave the visual on its standing behavior rather than half-rewrite it.
    """
    node = field if isinstance(field, dict) else {}
    meas = node.get("Measure") if isinstance(node, dict) else None
    if isinstance(meas, dict):
        expr = meas.get("Expression") or {}
        ent = (expr.get("SourceRef") or {}).get("Entity") if isinstance(expr, dict) else None
        prop = meas.get("Property")
        if ent and prop:
            if ent == "_Measures":
                return _dax_bracket_ref(prop)
            return f"{_dax_table_ref(ent)}{_dax_bracket_ref(prop)}"
        return None
    agg = node.get("Aggregation") if isinstance(node, dict) else None
    if isinstance(agg, dict):
        expr = agg.get("Expression") or {}
        col = expr.get("Column") if isinstance(expr, dict) else None
        func = _WRAP_AGG_DAX.get(agg.get("Function"))
        if not (isinstance(col, dict) and func):
            return None
        inner = col.get("Expression") or {}
        ent = (inner.get("SourceRef") or {}).get("Entity") if isinstance(inner, dict) else None
        prop = col.get("Property")
        if ent and prop:
            return f"{func}({_dax_table_ref(ent)}{_dax_bracket_ref(prop)})"
    return None


_TMDL_MEASURE_RE = re.compile(
    r"\n\tmeasure\s+('?)(?P<name>[^'\n=]+?)\1\s*=\s*(?P<body>.*?)"
    r"(?=\n\tmeasure |\n\tcolumn |\n\tpartition |\n\thierarchy |\Z)", re.S)
_TMDL_COLUMN_RE = re.compile(
    r"\n\tcolumn\s+('?)(?P<name>[^'\n=]+?)\1\s*(?:=|\n)(?P<body>.*?)"
    r"(?=\n\tmeasure |\n\tcolumn |\n\tpartition |\n\thierarchy |\Z)", re.S)
_TMDL_TABLE_RE = re.compile(r"^table\s+('?)(?P<name>.+?)\1\s*$", re.M)
_TMDL_FORMAT_RE = re.compile(r"^\s*formatString:\s*(?P<fmt>.+?)\s*$", re.M)


def _declared_format_index(model_parts):
    """Map every model measure and column to the ``formatString`` it declares, if any.

    The row-predicate wrapper replaces a projection with a NEW measure, and a new measure inherits
    nothing -- so without this the author's declared currency / percent / precision is silently
    dropped and Power BI falls back to a general format (an average renders as
    ``28.4285714285714`` where the author asked for ``#,##0``). For an AGGREGATION projection the
    loss is a true regression rather than an omission: ``SUM('T'[Col])`` picks up ``T[Col]``'s
    format automatically, but ``CALCULATE(SUM('T'[Col]), ...)`` bound as a measure does not.

    Returns ``{"measures": {name: fmt}, "columns": {(table, column): fmt}}``, holding only entries
    that actually declare a format so a caller can treat a miss and an absent format alike.
    """
    measures, columns = {}, {}
    for text in (model_parts or {}).values():
        if not isinstance(text, str) or "\n\t" not in text:
            continue
        tm = _TMDL_TABLE_RE.search(text)
        table = tm.group("name").strip() if tm else None
        for m in _TMDL_MEASURE_RE.finditer(text):
            fmt = _TMDL_FORMAT_RE.search(m.group("body"))
            if fmt:
                measures.setdefault(m.group("name").strip(), fmt.group("fmt"))
        if not table:
            continue
        for m in _TMDL_COLUMN_RE.finditer(text):
            fmt = _TMDL_FORMAT_RE.search(m.group("body"))
            if fmt:
                columns.setdefault((table, m.group("name").strip()), fmt.group("fmt"))
    return {"measures": measures, "columns": columns}


def _inherited_format_string(field, index):
    """The ``formatString`` a wrapped projection should keep from what it replaces, else ``None``.

    Mirrors ``_projection_base_dax``'s two accepted shapes so the two can never disagree about what
    a projection stands for: a measure reference inherits that measure's declared format, and an
    aggregation inherits its source COLUMN's. Fail-open by design -- an unknown shape or an
    undeclared format simply yields ``None``, which reproduces the previous output exactly.
    """
    node = field if isinstance(field, dict) else {}
    measures = (index or {}).get("measures") or {}
    columns = (index or {}).get("columns") or {}
    meas = node.get("Measure")
    if isinstance(meas, dict):
        prop = meas.get("Property")
        expr = meas.get("Expression") or {}
        ent = (expr.get("SourceRef") or {}).get("Entity") if isinstance(expr, dict) else None
        if not prop:
            return None
        # A measure lives in _Measures by construction, but a model that carries it on its own
        # table must still resolve -- so try the qualified column key as a fallback, never instead.
        return measures.get(prop) or (columns.get((ent, prop)) if ent else None)
    agg = node.get("Aggregation")
    if isinstance(agg, dict):
        expr = agg.get("Expression") or {}
        col = expr.get("Column") if isinstance(expr, dict) else None
        if not isinstance(col, dict):
            return None
        inner = col.get("Expression") or {}
        ent = (inner.get("SourceRef") or {}).get("Entity") if isinstance(inner, dict) else None
        prop = col.get("Property")
        if ent and prop:
            return columns.get((ent, prop))
    return None


def _append_measure_blocks_to_measures_table(table_tmdl, measure_blocks):
    """Insert additive measure TMDL blocks just before the canonical ``_Measures`` partition."""
    if not (isinstance(table_tmdl, str) and measure_blocks):
        return table_tmdl
    marker = "\tpartition _Measures = calculated\n"
    idx = table_tmdl.find(marker)
    if idx < 0:
        return table_tmdl
    block = "".join(measure_blocks)
    if block and not block.endswith("\n"):
        block += "\n"
    return table_tmdl[:idx] + block + table_tmdl[idx:]


def _strip_flag_measure_filters(filter_config, measure_names):
    """Drop only the flag-measure containers we superseded with wrapped measures."""
    if not (isinstance(filter_config, dict) and measure_names):
        return filter_config, []
    kept, removed = [], []
    for fc in (filter_config.get("filters") or []):
        meas = (((fc.get("field") or {}).get("Measure") or {}).get("Property")
                if isinstance(fc, dict) else None)
        if meas in measure_names:
            removed.append(meas)
            continue
        kept.append(fc)
    if not removed:
        return filter_config, []
    if not kept:
        return None, removed
    out = dict(filter_config)
    out["filters"] = kept
    return out, removed


def _wrapper_measure_name(projection, row_filters, reserved_lower, tokens=None):
    """Reader-facing name for one wrapped projection.

    This name is NOT internal: several visual types (cards, multi-row cards, map tooltips) label a
    field with the MODEL MEASURE NAME rather than the projection's ``nativeQueryRef``, so whatever is
    chosen here is read by a human looking at the report. An opaque content hash surfaced as
    ``Number of Clients (filtered ed813d64)`` -- machine noise on the face of the report -- and
    naming every contributing filter surfaced as a two-line label that crowded the card. The measure
    therefore carries the SHORT, stable suffix ``(filtered)``; the full provenance (which Tableau
    filters narrowed it, and the predicate itself) lives in the measure's TMDL annotations, where an
    author inspecting the model can read it without it intruding on the page. A content hash is
    appended ONLY to break a genuine collision, so the common case stays legible and deterministic.
    """
    seed = (projection.get("nativeQueryRef") or projection.get("queryRef") or "Measure")
    seed = re.sub(r"\s+", " ", re.sub(r"[^A-Za-z0-9 _.\-]+", " ", str(seed))).strip(" ._-")
    seed = (seed or "Measure")[:80]
    base = "%s (filtered)" % seed
    if base.lower() not in reserved_lower:
        reserved_lower.add(base.lower())
        return base
    suffix = hashlib.sha1(json.dumps({
        "field": projection.get("field"),
        "row_filters": row_filters,
    }, sort_keys=True).encode("utf-8")).hexdigest()[:8]
    base = "%s (filtered %s)" % (seed, suffix)
    name, i = base, 2
    while name.lower() in reserved_lower:
        name = f"{base} {i}"
        i += 1
    reserved_lower.add(name.lower())
    return name


def _recheck_openability_after_wrap(res_report, wrapped_model_parts):
    """Re-run the model openability self-check AFTER the row-predicate wrap, and MERGE.

    ``openability_selfcheck`` is produced by the datasource build (``assemble_model``) and describes
    the model as assembled. ``_apply_row_predicate_wrapped_measures`` then adds measures to that
    model -- ``CALCULATE(<base>, FILTER(...))`` wrappers -- and rebinds visuals onto them. So the
    shipped verdict is a **true statement about an earlier artifact**: the check is correct, and it
    ran before the objects it would have judged existed.

    Measured on 0088 at engine 2.309.0: ``measure_value_path_not_blank`` shipped ``True`` while the
    same predicate, called directly on the wrapped parts, named **8** measures whose value path
    bottoms out in ``BLANK()``. Those 8 are bound by visuals and render as titled empty boxes.

    MERGED, never replaced, and that is the whole design of this function. The original call passes
    ``flatfile_headers`` and ``expected_endpoints``, which are not available here; a bare re-run
    therefore SKIPS ``typed_columns_in_header`` and ``endpoints_distinct``, and overwriting with it
    would silently retract two checks that had genuinely run. So the merge can only ever ADD:
    booleans are ANDed, a check absent from the re-run keeps its original verdict, and issues are
    unioned. A post-wrap pass can fail a build that passed; it can never pass one that failed.

    Purely diagnostic and never raises -- a build must not break because a self-check could not run.
    """
    if not isinstance(res_report, dict) or not wrapped_model_parts:
        return
    try:
        try:
            from .openability_gate import check_model_openability
        except ImportError:
            from openability_gate import check_model_openability
        post = check_model_openability(wrapped_model_parts)
    except Exception:  # pragma: no cover - defensive; never block a build on a diagnostic
        return
    if not isinstance(post, dict):
        return

    before = res_report.get("openability_selfcheck")
    if not isinstance(before, dict):
        res_report["openability_selfcheck"] = post
        return

    checks = dict(before.get("checks") or {})
    for name, ok in (post.get("checks") or {}).items():
        checks[name] = bool(checks.get(name, True)) and bool(ok)

    issues = list(before.get("issues") or [])
    seen = {json.dumps(i, sort_keys=True) for i in issues if isinstance(i, dict)}
    for issue in (post.get("issues") or []):
        key = json.dumps(issue, sort_keys=True) if isinstance(issue, dict) else str(issue)
        if key not in seen:
            seen.add(key)
            issues.append(issue)

    # START FROM BOTH PAYLOADS so every additive key survives, whichever run produced it (#183).
    # The previous shape listed the keys to KEEP, which silently drops any key it does not name --
    # and did: ``not_evaluated`` (#141) and ``reference_case_mismatches`` (#164) are both documented
    # as ALWAYS PRESENT, and both vanished on exactly the payload whose check set was recomputed.
    #
    # An allow-list of keys to carry would fix the reported instance and reintroduce the defect the
    # next time a key is added, because nothing fails when a new key is forgotten. Layering the two
    # payloads inverts that: a new key is carried by default, and only a field that must be MERGED
    # rather than replaced needs a line here.
    #
    # ``before`` first, then ``post`` on top, and the order is load-bearing in both directions. For
    # a key BOTH runs emit, ``post`` wins because it describes the model that actually shipped --
    # ``not_evaluated`` in particular is a statement about the run that produced ``checks``, so
    # taking the earlier one would pair a fresh verdict with a stale account of what it omits. For a
    # key only ``before`` carries, it survives rather than being dropped, which is what a key added
    # to the gate between two runs looks like. Basing the merge on ``post`` alone passes every
    # test naming the two reported keys and still loses that one; the future-key test is what
    # caught it.
    merged = dict(before)
    merged.update(post)
    merged.update({
        "ok": bool(before.get("ok", True)) and bool(post.get("ok", True)),
        "checks": checks,
        "issues": issues,
        # Additive provenance: a reader can see the verdict covers the model that actually shipped,
        # not the one assembled before the wrap added measures to it.
        "rechecked_after_row_predicate_wrap": True,
    })
    res_report["openability_selfcheck"] = merged


def _visual_param_buckets(visual_json, bucket_by_col):
    """Return ordered unique ``param_buckets`` specs referenced by this visual's query or filters."""
    if not (isinstance(visual_json, dict) and bucket_by_col):
        return []
    found = []
    seen = set()

    def _check_col(field):
        if not isinstance(field, dict):
            return
        col = field.get("Column")
        if not isinstance(col, dict):
            return
        ent = ((col.get("Expression") or {}).get("SourceRef") or {}).get("Entity")
        prop = col.get("Property")
        if not (ent and prop):
            return
        spec = bucket_by_col.get((ent.lower(), prop.lower()))
        if spec is not None:
            key = (spec["table"].lower(), spec["column"].lower())
            if key not in seen:
                seen.add(key)
                found.append(spec)

    vis = visual_json.get("visual") or {}
    qs = ((vis.get("query") or {}).get("queryState")) or {}
    for role_spec in qs.values():
        if not isinstance(role_spec, dict):
            continue
        for proj in (role_spec.get("projections") or []):
            _check_col((proj or {}).get("field"))
    for fc in ((visual_json.get("filterConfig") or {}).get("filters") or []):
        if isinstance(fc, dict):
            _check_col(fc.get("field"))
    return found


def _apply_row_predicate_wrapped_measures(report_parts, model_parts, result, res_report):
    """Rewrite affected visuals onto wrapped measures and append those measures to ``_Measures``.

    Handles two model-confirmed row-level visual wrappers:
      1. Tableau boolean calc filters pinned ``member='true'`` (``res_report["filter_bindings"]``
         with ``row_filter``), rewritten to ``CALCULATE(<base>, FILTER('<table>', <predicate>))``.
      2. Parameter-dependent dynamic bucket dimensions (``res_report["param_buckets"]``), where a
         disconnected bucket table sits on a visual axis/series/filter and every measure projected
         on that visual is wrapped with ``FILTER('<source_table>', NOT ISFILTERED(<bucket>) ||
         (<bucket_dax>) IN VALUES(<bucket>))`` (combined into one ``FILTER`` per table when a
         row-predicate filter also targets the same table).

    Fail-closed: a visual is rewritten ONLY when every measure/aggregation projection on that
    visual can be wrapped; otherwise it is left untouched. Superseded flag filter containers are
    removed from that visual's ``filterConfig`` only on success.
    """
    fb = (res_report or {}).get("filter_bindings")
    records = (result or {}).get("candidate_records")
    raw_buckets = (res_report or {}).get("param_buckets")
    if not (isinstance(report_parts, dict) and isinstance(model_parts, dict)):
        return report_parts, model_parts, []
    ws_bindings = {}
    if isinstance(fb, dict):
        for token, spec in fb.items():
            if not isinstance(spec, dict):
                continue
            row_filter = spec.get("row_filter") if isinstance(spec.get("row_filter"), dict) else None
            status = (spec.get("status") or "").lower()
            visuals = list(spec.get("visuals") or [])
            if status not in ("translated", "assisted-approved") or not row_filter or not visuals:
                continue
            table = row_filter.get("table")
            pred = row_filter.get("predicate_dax")
            if not table or not pred:
                continue
            for ws in visuals:
                ws_bindings.setdefault(ws, []).append({
                    "token": token,
                    "flag_measure": spec.get("measure_name") or spec.get("measure"),
                    "table": table,
                    "predicate_dax": pred,
                })
    # Parameter-driven text row expressions (e.g. ``Pipeline Review - DONE/FOCUS - Cat 1``):
    # when a worksheet applies a categorical include/exclude filter against one of these calcs
    # (e.g. ``exclude ["Other"]``), translate that filter directly into a row predicate so the
    # visual's measures wrap with ``FILTER('<table>', NOT (EXACT(<expr>, "Other")))``.
    text_exprs = (res_report or {}).get("param_text_row_exprs") or []
    ir_worksheets = ((result or {}).get("ir") or {}).get("worksheets") or []
    if text_exprs and ir_worksheets:
        te_by_key = {}
        for te in text_exprs:
            if not isinstance(te, dict) or not (te.get("table") and te.get("expr_dax")):
                continue
            for k in (te.get("name"), te.get("calc_id")):
                if k:
                    te_by_key[str(k).strip().lower()] = te
        for ws in ir_worksheets:
            wname = ws.get("name")
            if not wname:
                continue
            for flt in (ws.get("filters") or []):
                sel = flt.get("selection") if isinstance(flt, dict) else None
                if not isinstance(sel, dict):
                    continue
                mode = (sel.get("mode") or "").lower()
                vals = [v for v in (sel.get("values") or []) if v is not None]
                if mode not in ("include", "exclude") or not vals:
                    continue
                te = None
                for cand in (flt.get("caption"), flt.get("property"), flt.get("field_id")):
                    if cand and str(cand).strip().lower() in te_by_key:
                        te = te_by_key[str(cand).strip().lower()]
                        break
                if te is None:
                    continue
                eq_terms = []
                for v in vals:
                    s = str(v)
                    if s == "%null%":
                        eq_terms.append(f"ISBLANK({te['expr_dax']})")
                    else:
                        lit = '"' + s.replace('"', '""') + '"'
                        eq_terms.append(f"EXACT({te['expr_dax']}, {lit})")
                if not eq_terms:
                    continue
                disj = eq_terms[0] if len(eq_terms) == 1 else " || ".join(f"({t})" for t in eq_terms)
                pred_dax = f"NOT ({disj})" if mode == "exclude" else disj
                ws_bindings.setdefault(wname, []).append({
                    "token": te.get("name") or flt.get("caption") or "",
                    "flag_measure": None,
                    "table": te["table"],
                    "predicate_dax": pred_dax,
                })
    bucket_by_col = {}
    if isinstance(raw_buckets, list):
        for b in raw_buckets:
            if not isinstance(b, dict):
                continue
            bt, bc, st, bd = b.get("table"), b.get("column"), b.get("source_table"), b.get("bucket_dax")
            if bt and bc and st and bd:
                bucket_by_col[(bt.lower(), bc.lower())] = b
    if not ws_bindings and not bucket_by_col:
        return report_parts, model_parts, []
    measures_tmdl = model_parts.get("definition/tables/_Measures.tmdl")
    if not isinstance(measures_tmdl, str):
        return report_parts, model_parts, []

    try:
        from . import tmdl_generate as _tg
    except ImportError:
        try:
            import tmdl_generate as _tg
        except ImportError:
            return report_parts, model_parts, []

    visual_paths = {}
    for path in report_parts:
        if not (isinstance(path, str) and path.endswith("visual.json")):
            continue
        norm = path.replace("\\", "/").split("/")
        if len(norm) >= 2 and norm[-2]:
            visual_paths.setdefault(norm[-2], path)
    if not visual_paths:
        return report_parts, model_parts, []

    existing_measures, _ = _model_object_names(model_parts)
    reserved_lower = set(existing_measures or ())
    stub_measures_lower = {
        (m.group(1).replace("''", "'") if m.group(1) is not None else m.group(2)).strip().lower()
        for m in re.finditer(
            r"^\tmeasure\s+(?:'((?:[^']|'')+)'|([^\s=]+))\s*=\s*BLANK\(\)\s*$",
            measures_tmdl, re.M,
        )
    }
    out_report = dict(report_parts)
    out_model = dict(model_parts)
    format_index = _declared_format_index(model_parts)
    measure_blocks = []
    wrap_cache = {}
    wrapped = []

    # Preserve exact candidate_records iteration order first, then inspect any remaining visuals
    # (e.g. standalone worksheet pages or trellis bands) when param_buckets are present.
    work_items = []
    seen_vis = set()
    for rec in (records if isinstance(records, list) else []):
        if not isinstance(rec, dict):
            continue
        vis_name = rec.get("visual")
        if vis_name and vis_name in visual_paths and vis_name not in seen_vis:
            seen_vis.add(vis_name)
            work_items.append((rec.get("worksheet"), vis_name, visual_paths[vis_name]))
    if bucket_by_col:
        for vis_name in sorted(visual_paths):
            if vis_name not in seen_vis:
                seen_vis.add(vis_name)
                work_items.append((None, vis_name, visual_paths[vis_name]))

    # Collect disconnected param_bucket slicers per report page so sibling data visuals on the same
    # page inherit the bucket's ``NOT ISFILTERED(B) || (<bucket_dax>) IN VALUES(B)`` filter even
    # when they do not project the bucket column on their own axis/series.
    page_slicer_buckets = {}
    if bucket_by_col:
        for _vname, _vpath in visual_paths.items():
            _parts = _vpath.replace("\\", "/").split("/")
            _pkey = _parts[2] if len(_parts) >= 5 and _parts[1] == "pages" else None
            if not _pkey:
                continue
            try:
                _vj = json.loads(out_report[_vpath])
            except (TypeError, ValueError):
                continue
            _vtype = ((_vj.get("visual") or {}).get("visualType") or "")
            if _vtype not in ("slicer", "listSlicer"):
                continue
            for _bspec in _visual_param_buckets(_vj, bucket_by_col):
                _lst = page_slicer_buckets.setdefault(_pkey, [])
                if not any(x["table"].lower() == _bspec["table"].lower()
                           and x["column"].lower() == _bspec["column"].lower() for x in _lst):
                    _lst.append(_bspec)

    for ws_name, vis_name, path in work_items:
        specs = ws_bindings.get(ws_name) if ws_name else None
        if not specs and not bucket_by_col:
            continue
        try:
            j = json.loads(out_report[path])
        except (TypeError, ValueError):
            continue
        vis = j.get("visual") or {}
        _vt = vis.get("visualType") or ""
        active_buckets = _visual_param_buckets(j, bucket_by_col) if bucket_by_col else []
        if bucket_by_col and _vt not in ("slicer", "listSlicer", "textbox", "image", ""):
            _pp = path.replace("\\", "/").split("/")
            _pk = _pp[2] if len(_pp) >= 5 and _pp[1] == "pages" else None
            if _pk and _pk in page_slicer_buckets:
                _seen_b = {(b["table"].lower(), b["column"].lower()) for b in active_buckets}
                for _pb in page_slicer_buckets[_pk]:
                    _bk = (_pb["table"].lower(), _pb["column"].lower())
                    if _bk not in _seen_b:
                        _seen_b.add(_bk)
                        active_buckets.append(_pb)
        if not specs and not active_buckets:
            continue
        qs = ((vis.get("query") or {}).get("queryState")) or {}
        if not qs or any(isinstance(role, dict) and role.get("fieldParameters")
                         for role in qs.values()):
            continue

        if active_buckets:
            by_table = {}
            for s in (specs or []):
                by_table.setdefault(s["table"], []).append(s["predicate_dax"])
            for b in active_buckets:
                bref = f"{_dax_table_ref(b['table'])}[{b['column'].replace(']', ']]')}]"
                bpred = f"NOT ISFILTERED({bref}) || ({b['bucket_dax']}) IN VALUES({bref})"
                by_table.setdefault(b["source_table"], []).append(bpred)
            row_filters = []
            for tbl in sorted(by_table):
                preds = list(dict.fromkeys(by_table[tbl]))
                combined = preds[0] if len(preds) == 1 else " && ".join(f"({p})" for p in preds)
                row_filters.append({"table": tbl, "predicate_dax": combined})
        else:
            row_filters = sorted(
                [{"table": s["table"], "predicate_dax": s["predicate_dax"]} for s in specs],
                key=lambda s: (s["table"], s["predicate_dax"]),
            )
        pending = []
        failed = False
        for role_spec in qs.values():
            if not isinstance(role_spec, dict):
                continue
            for proj in (role_spec.get("projections") or []):
                field = (proj or {}).get("field")
                if not (isinstance(field, dict) and ("Measure" in field or "Aggregation" in field)):
                    continue
                _mprop = ((field.get("Measure") or {}).get("Property") or "").strip().lower()
                if _mprop and _mprop in stub_measures_lower:
                    # Never wrap a disclosed BLANK() stub in a fake-live CALCULATE([Stub], FILTER(...));
                    # leave the stub explicit so openability's measure_value_path_not_blank stays clean.
                    continue
                base_dax = _projection_base_dax(field)
                if not base_dax:
                    failed = True
                    break
                key = (
                    json.dumps(field, sort_keys=True),
                    tuple((rf["table"], rf["predicate_dax"]) for rf in row_filters),
                )
                pending.append((proj, "field", proj, key, base_dax))
            if failed:
                break
        if not failed and _vt == "cardVisual":
            for ref_entry in ((vis.get("objects") or {}).get("referenceLabel") or []):
                if not isinstance(ref_entry, dict):
                    continue
                val_box = (ref_entry.get("properties") or {}).get("value")
                field = val_box.get("expr") if isinstance(val_box, dict) else None
                if not (isinstance(field, dict) and ("Measure" in field or "Aggregation" in field)):
                    continue
                _rmprop = ((field.get("Measure") or {}).get("Property") or "").strip().lower()
                if _rmprop and _rmprop in stub_measures_lower:
                    continue
                base_dax = _projection_base_dax(field)
                if not base_dax:
                    failed = True
                    break
                key = (
                    json.dumps(field, sort_keys=True),
                    tuple((rf["table"], rf["predicate_dax"]) for rf in row_filters),
                )
                ref_name = (
                    ((field.get("Measure") or {}).get("Property"))
                    or ((((field.get("Aggregation") or {}).get("Expression") or {}).get("Column") or {}).get("Property"))
                    or "KPI"
                )
                pending.append((val_box, "expr", {"field": field, "nativeQueryRef": ref_name}, key, base_dax))
        if failed:
            continue
        if not pending:
            # Dimension-only visual (e.g. a tableEx showing only Customer) on a page carrying a
            # disconnected param_bucket slicer: attach a visual-level keep-flag measure filter so
            # selecting a bucket still filters the visual's rows.
            has_col_proj = any(
                isinstance(proj, dict) and isinstance(proj.get("field"), dict)
                and "Column" in proj["field"]
                for role_spec in qs.values() if isinstance(role_spec, dict)
                for proj in (role_spec.get("projections") or [])
            )
            if not (active_buckets and has_col_proj):
                continue
            b_rf_key = ("__dim_keep_flag__", tuple((rf["table"], rf["predicate_dax"]) for rf in row_filters))
            f_wrap = wrap_cache.get(b_rf_key)
            if f_wrap is None:
                srcs = sorted(
                    {s.get("token") for s in (specs or []) if s.get("token")}
                    | {b.get("calc_name") for b in active_buckets if b.get("calc_name")}
                )
                base_fname = f"{srcs[0] if srcs else 'Bucket'} Keep Flag"
                fname, fidx = base_fname, 2
                while fname.lower() in reserved_lower:
                    fname = f"{base_fname} {fidx}"
                    fidx += 1
                reserved_lower.add(fname.lower())
                specs_tables = {s["table"] for s in (specs or []) if s.get("table")}
                buckets_by_src = {}
                for b in active_buckets:
                    bref = f"{_dax_table_ref(b['table'])}[{b['column'].replace(']', ']]')}]"
                    buckets_by_src.setdefault(b["source_table"], []).append(bref)
                check_terms = []
                for rf in row_filters:
                    cnt = f"COUNTROWS(FILTER({_dax_table_ref(rf['table'])}, {rf['predicate_dax']})) > 0"
                    brefs = buckets_by_src.get(rf["table"]) or []
                    if rf["table"] not in specs_tables and brefs:
                        # When no bucket slicer is selected, bypass the fact-existence check so
                        # dimension members with zero fact rows stay visible on unfiltered views.
                        unfilt = " && ".join(f"NOT ISFILTERED({br})" for br in dict.fromkeys(brefs))
                        check_terms.append(f"({unfilt} || {cnt})")
                    else:
                        check_terms.append(cnt)
                checks = " && ".join(check_terms)
                fdax = f"IF({checks}, 1)"
                fblock = _tg.generate_measure_tmdl(
                    fname,
                    "filtered by %s" % ", ".join(srcs) if srcs else "",
                    fdax,
                    translated_by="deterministic (dynamic parameter-bucket visual keep-flag)")
                f_wrap = {"name": fname, "block": fblock, "dax": fdax}
                wrap_cache[b_rf_key] = f_wrap
                measure_blocks.append(fblock)
            fc = j.setdefault("filterConfig", {})
            flist = fc.setdefault("filters", [])
            already = any(
                isinstance(it, dict)
                and (((it.get("field") or {}).get("Measure") or {}).get("Property") == f_wrap["name"])
                for it in flist
            )
            if not already:
                f_alias = "m"
                flist.append({
                    "name": f"parambucket-flag-{len(flist)}",
                    "field": {
                        "Measure": {
                            "Expression": {"SourceRef": {"Entity": "_Measures"}},
                            "Property": f_wrap["name"],
                        }
                    },
                    "type": "Advanced",
                    "filter": {
                        "Version": 2,
                        "From": [{"Name": f_alias, "Entity": "_Measures", "Type": 0}],
                        "Where": [{"Condition": {"Comparison": {
                            "ComparisonKind": 0,
                            "Left": {
                                "Measure": {
                                    "Expression": {"SourceRef": {"Source": f_alias}},
                                    "Property": f_wrap["name"],
                                }
                            },
                            "Right": {"Literal": {"Value": "1L"}},
                        }}}],
                    },
                    "howCreated": "User",
                })
                out_report[path] = json.dumps(j, indent=2)
                wrapped.append({
                    "visual": vis_name,
                    "worksheet": ws_name,
                    "wrapped": 1,
                })
            continue

        field_remap = {}
        for target_dict, target_key, name_proj, key, base_dax in pending:
            old_field = target_dict.get(target_key)
            wrap = wrap_cache.get(key)
            if wrap is None:
                srcs = sorted(
                    {s.get("token") for s in (specs or []) if s.get("token")}
                    | {b.get("calc_name") for b in active_buckets if b.get("calc_name")}
                )
                name = _wrapper_measure_name(name_proj, row_filters, reserved_lower)
                filters = ", ".join(
                    f"FILTER({_dax_table_ref(rf['table'])}, {rf['predicate_dax']})"
                    for rf in row_filters
                )
                dax = f"CALCULATE({base_dax}, {filters})"
                # The Tableau filter(s) this wrapper stands for travel in the measure's OWN
                # provenance annotation rather than in its name: an author inspecting the model can
                # see exactly what narrowed the number, while the page keeps a short, legible label.
                tby = (
                    "deterministic (dynamic parameter-bucket visual wrapper)"
                    if active_buckets else "deterministic (row-predicate visual wrapper)"
                )
                block = _tg.generate_measure_tmdl(
                    name,
                    "filtered by %s" % ", ".join(srcs) if srcs else "",
                    dax,
                    translated_by=tby,
                    format_string=_inherited_format_string(old_field, format_index))
                wrap = {"name": name, "block": block, "dax": dax}
                wrap_cache[key] = wrap
                measure_blocks.append(block)
            new_field = {
                "Measure": {
                    "Expression": {"SourceRef": {"Entity": "_Measures"}},
                    "Property": wrap["name"],
                }
            }
            if isinstance(old_field, dict):
                field_remap[json.dumps(old_field, sort_keys=True)] = new_field
            target_dict[target_key] = new_field

        # Keep visual.query.sortDefinition synchronized with wrapped projections: Power BI silently
        # ignores any sortDefinition whose field is no longer in queryState (falling back to
        # alphabetical order and breaking parameter-driven Sort By controls).
        sd = (vis.get("query") or {}).get("sortDefinition")
        if field_remap and isinstance(sd, dict) and isinstance(sd.get("sort"), list):
            for s_entry in sd["sort"]:
                if isinstance(s_entry, dict) and isinstance(s_entry.get("field"), dict):
                    s_key = json.dumps(s_entry["field"], sort_keys=True)
                    if s_key in field_remap:
                        s_entry["field"] = dict(field_remap[s_key])

        # Keep conditional-formatting FillRule.Input expressions synchronized with wrapped
        # projections (e.g. heatmap backColor / fontColor on a row-predicate-filtered matrix):
        # leaving FillRule.Input on the unwrapped aggregation/measure colors cells by unfiltered
        # totals while displaying filtered values.
        if field_remap and isinstance(vis.get("objects"), dict):
            def _remap_fill_rules(node):
                if isinstance(node, dict):
                    fr = node.get("FillRule")
                    if isinstance(fr, dict) and isinstance(fr.get("Input"), dict):
                        ikey = json.dumps(fr["Input"], sort_keys=True)
                        if ikey in field_remap:
                            fr["Input"] = dict(field_remap[ikey])
                    for v in node.values():
                        _remap_fill_rules(v)
                elif isinstance(node, list):
                    for item in node:
                        _remap_fill_rules(item)
            _remap_fill_rules(vis["objects"])

        # Also wrap any visual-level ``wsfilter-nonnull-*`` measure filter with the same
        # row-predicate / parameter-bucket filters so "is not blank" filters (e.g. Service
        # Efficacy's non-null ``% Change in Score``) evaluate inside the visual's active window.
        fc_filters = (j.get("filterConfig") or {}).get("filters")
        if isinstance(fc_filters, list):
            for fc_item in fc_filters:
                if not (isinstance(fc_item, dict)
                        and str(fc_item.get("name") or "").startswith("wsfilter-nonnull")):
                    continue
                fc_field = fc_item.get("field")
                if not (isinstance(fc_field, dict) and "Measure" in fc_field):
                    continue
                fc_base = _projection_base_dax(fc_field)
                if not fc_base:
                    continue
                fc_key = (
                    json.dumps(fc_field, sort_keys=True),
                    tuple((rf["table"], rf["predicate_dax"]) for rf in row_filters),
                )
                wrap = wrap_cache.get(fc_key)
                if wrap is None:
                    srcs = sorted(
                        {s.get("token") for s in (specs or []) if s.get("token")}
                        | {b.get("calc_name") for b in active_buckets if b.get("calc_name")}
                    )
                    wname = _wrapper_measure_name(
                        {"field": fc_field, "nativeQueryRef": (fc_field.get("Measure") or {}).get("Property") or ""},
                        row_filters, reserved_lower)
                    fexpr = ", ".join(
                        f"FILTER({_dax_table_ref(rf['table'])}, {rf['predicate_dax']})"
                        for rf in row_filters
                    )
                    wdax = f"CALCULATE({fc_base}, {fexpr})"
                    tby = (
                        "deterministic (dynamic parameter-bucket visual wrapper)"
                        if active_buckets else "deterministic (row-predicate visual wrapper)"
                    )
                    wblock = _tg.generate_measure_tmdl(
                        wname,
                        "filtered by %s" % ", ".join(srcs) if srcs else "",
                        wdax,
                        translated_by=tby,
                        format_string=_inherited_format_string(fc_field, format_index))
                    wrap = {"name": wname, "block": wblock, "dax": wdax}
                    wrap_cache[fc_key] = wrap
                    measure_blocks.append(wblock)
                fc_item["field"] = {
                    "Measure": {
                        "Expression": {"SourceRef": {"Entity": "_Measures"}},
                        "Property": wrap["name"],
                    }
                }
                flt_obj = fc_item.get("filter") or {}
                for fr in (flt_obj.get("From") or []):
                    if isinstance(fr, dict):
                        fr["Entity"] = "_Measures"
                for wh in (flt_obj.get("Where") or []):
                    cond = (wh or {}).get("Condition") if isinstance(wh, dict) else None
                    cmp_node = (((cond or {}).get("Not") or {}).get("Expression") or {}).get("Comparison")
                    if isinstance(cmp_node, dict) and isinstance(cmp_node.get("Left"), dict) and "Measure" in cmp_node["Left"]:
                        cmp_node["Left"]["Measure"]["Property"] = wrap["name"]

        new_fc, removed = _strip_flag_measure_filters(
            j.get("filterConfig"),
            {s.get("flag_measure") for s in (specs or []) if s.get("flag_measure")},
        )
        if removed:
            if new_fc is None:
                j.pop("filterConfig", None)
            else:
                j["filterConfig"] = new_fc
        out_report[path] = json.dumps(j, indent=2)
        wrapped.append({
            "visual": vis_name,
            "worksheet": ws_name,
            "wrapped": len(pending),
            "removed_flag_filters": sorted(set(removed)),
        })

    if not measure_blocks:
        return report_parts, model_parts, []
    out_model["definition/tables/_Measures.tmdl"] = _append_measure_blocks_to_measures_table(
        measures_tmdl, measure_blocks)
    # Re-stabilize: the wrapper blocks just appended carry FRESH uuid4 lineageTags, and this module
    # never calls ``stabilize_lineage_tags`` at all -- ``assemble_model`` ran it before these
    # measures existed. Left alone, ``_Measures.tmdl`` gets a different identity GUID on every
    # build of identical input (#187: 2 of 268 corpus model files, the other 24 being the Group/Bin
    # splice in ``assemble_model``). The function re-derives every tag from its object identity
    # path, so it is deterministic AND idempotent -- measured per-model over the corpus, pass 2
    # differs from pass 1 on 0 of 268 files -- which is what makes a second pass safe here.
    #
    # ``AttributeError`` only, NOT a bare ``except``. The first version of this called ``T.`` --
    # a name that does not exist in this module -- inside ``except Exception``, so it raised
    # NameError, was swallowed, and did nothing on every build while every signal stayed green.
    # A narrow except is what makes that failure loud instead of invisible.
    if hasattr(_tg, "stabilize_lineage_tags"):
        _tg.stabilize_lineage_tags(out_model)
    return out_report, out_model, wrapped


def _column_meta_from_model(model_parts):
    """``{(table_lower, col_lower): {"dataType": str|None, "sortByColumn": str|None}}`` parsed from
    emitted table TMDL parts."""
    meta = {}
    if not isinstance(model_parts, dict):
        return meta
    col_re = re.compile(r"^\tcolumn\s+(?:'((?:[^']|'')+)'|([^\s=]+))")
    dt_re = re.compile(r"^\t\tdataType:\s*(\S+)")
    sort_re = re.compile(r"^\t\tsortByColumn:\s*(?:'((?:[^']|'')+)'|(\S+))")
    for path, content in model_parts.items():
        p = str(path).replace("\\", "/")
        if not (isinstance(content, str) and p.startswith("definition/tables/") and p.endswith(".tmdl")):
            continue
        table, _cols = _parse_tmdl_columns(content)
        if not table:
            continue
        t_low = table.lower()
        cur = None
        for line in content.splitlines():
            m = col_re.match(line)
            if m:
                cname = (m.group(1).replace("''", "'") if m.group(1) is not None else m.group(2))
                cur = meta.setdefault((t_low, cname.lower()), {"dataType": None, "sortByColumn": None, "name": cname})
                continue
            if cur is not None:
                if line.startswith("\t") and not line.startswith("\t\t"):
                    cur = None
                    continue
                md = dt_re.match(line)
                if md:
                    cur["dataType"] = md.group(1)
                    continue
                ms = sort_re.match(line)
                if ms:
                    cur["sortByColumn"] = (ms.group(1).replace("''", "'") if ms.group(1) is not None else ms.group(2))
    return meta


def _dax_param_literal(raw_val, dtype):
    """Format a Tableau parameter member value as a DAX literal matching the parameter column type."""
    s = str(raw_val).strip()
    if (dtype or "").lower() in ("int64", "double", "integer", "real", "decimal"):
        try:
            float(s)
            return s
        except ValueError:
            pass
    if (dtype or "").lower() == "boolean":
        return "TRUE()" if s.lower() in ("true", "1") else "FALSE()"
    return '"' + s.replace('"', '""') + '"'


def _unique_swap_measure_name(base_label, suffix, reserved_lower):
    """Allocate a readable, collision-free measure name for a synthesized sheet-swap measure."""
    clean = re.sub(r"[^A-Za-z0-9 %._/()-]+", " ", (base_label or "Measure")).strip()
    clean = re.sub(r"\s+", " ", clean) or "Measure"
    cand = f"{clean} {suffix}" if suffix else clean
    if cand.lower() not in reserved_lower:
        reserved_lower.add(cand.lower())
        return cand
    i = 2
    while f"{cand} {i}".lower() in reserved_lower:
        i += 1
    out = f"{cand} {i}"
    reserved_lower.add(out.lower())
    return out


def _dax_split_call(expr):
    """If ``expr`` is a single top-level call ``FN(arg1, arg2, ...)`` spanning the entire string,
    return ``(FN_UPPER, [arg1, arg2, ...])``; otherwise ``None`` (quote-, bracket-, and comment-aware)."""
    def _strip_comments(text):
        out = []
        n = len(text)
        i = 0
        while i < n:
            ch = text[i]
            if ch in ('"', "'", "["):
                close = "]" if ch == "[" else ch
                j = i + 1
                while j < n:
                    if text[j] == close:
                        if j + 1 < n and text[j + 1] == close:
                            j += 2
                            continue
                        j += 1
                        break
                    j += 1
                out.append(text[i:j])
                i = j
                continue
            if text[i:i + 2] in ("--", "//"):
                nl = text.find("\n", i + 2)
                out.append(" ")
                i = n if nl < 0 else nl + 1
                continue
            if text[i:i + 2] == "/*":
                ec = text.find("*/", i + 2)
                out.append(" ")
                i = n if ec < 0 else ec + 2
                continue
            out.append(ch)
            i += 1
        return "".join(out)

    s = _strip_comments(expr or "").strip()
    while s.startswith("(") and s.endswith(")"):
        # Peel matching outer parentheses only if they span the entire expression.
        depth = 0
        wraps = True
        i = 0
        n = len(s)
        while i < n:
            ch = s[i]
            if ch in ('"', "'", "["):
                close = "]" if ch == "[" else ch
                i += 1
                while i < n:
                    if s[i] == close:
                        if i + 1 < n and s[i + 1] == close:
                            i += 2
                            continue
                        i += 1
                        break
                    i += 1
                continue
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and i != n - 1:
                    wraps = False
                    break
            i += 1
        if wraps and depth == 0:
            s = s[1:-1].strip()
        else:
            break
    m = re.match(r"^([A-Za-z_][A-Za-z0-9_.]*)\s*\(", s)
    if not m or not s.endswith(")"):
        return None
    fn = m.group(1).upper()
    args = []
    depth = 1
    arg_start = m.end()
    i = m.end()
    n = len(s)
    while i < n:
        ch = s[i]
        if ch in ('"', "'", "["):
            close = "]" if ch == "[" else ch
            i += 1
            while i < n:
                if s[i] == close:
                    if i + 1 < n and s[i + 1] == close:
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                if i != n - 1:
                    return None  # trailing operator/tokens after call, e.g. SUMX(...) / SUMX(...)
                args.append(s[arg_start:i].strip())
                return fn, args
        elif ch == "," and depth == 1:
            args.append(s[arg_start:i].strip())
            arg_start = i + 1
        i += 1
    return None


def _dax_is_top_level_running_sum(expr):
    """True iff the whole DAX expression is a top-level cumulative SUM (or a single ``IF`` guard
    wrapping one with a ``0`` / ``BLANK()`` fallback), never a nested ratio like ``DIVIDE(SUMX, SUMX)``."""
    call = _dax_split_call(expr)
    if not call:
        return False
    fn, args = call
    if fn == "SUMX" and len(args) == 2:
        tbl_call = _dax_split_call(args[0])
        if tbl_call:
            tfn, targs = tbl_call
            if tfn == "WINDOW" and len(targs) >= 4:
                if [a.upper() for a in targs[:4]] == ["1", "ABS", "0", "REL"]:
                    return True
            if tfn == "FILTER" and len(targs) == 2:
                if targs[0].strip().upper().startswith("ALLSELECTED("):
                    return True
    if fn == "IF" and len(args) in (2, 3):
        if len(args) == 3 and args[2].strip().upper() not in ("0", "BLANK()"):
            return False
        return _dax_is_top_level_running_sum(args[1])
    return False


def _running_total_measure_names(model_parts):
    """Return lowercased names of ``_Measures`` measures whose overall expression already computes
    a cumulative running sum."""
    tmdl = (model_parts or {}).get("definition/tables/_Measures.tmdl")
    if not isinstance(tmdl, str):
        return set()
    out = set()
    cur_name = None
    expr_parts = []
    in_expr = False
    in_fenced = False

    def _flush():
        if cur_name and _dax_is_top_level_running_sum("\n".join(expr_parts)):
            out.add(cur_name.lower())

    def _parse_measure_header(rest):
        # Parse `'Quoted ''Name'' = eq' = <rhs>` or `UnquotedName = <rhs>` without splitting on
        # `=` characters inside a single-quoted measure name.
        if rest.startswith("'"):
            i = 1
            buf = []
            while i < len(rest):
                if rest[i] == "'":
                    if i + 1 < len(rest) and rest[i + 1] == "'":
                        buf.append("'")
                        i += 2
                        continue
                    i += 1
                    break
                buf.append(rest[i])
                i += 1
            name = "".join(buf) or None
            tail = rest[i:].lstrip()
            rhs = tail[1:].strip() if tail.startswith("=") else ""
            return name, rhs
        if "=" in rest:
            left, rhs = rest.split("=", 1)
            return (left.strip() or None), rhs.strip()
        return (rest.strip() or None), ""

    _PROP_PREFIXES = (
        "ANNOTATION ", "FORMATSTRING:", "LINEAGETAG:", "DISPLAYFOLDER:",
        "ISHIDDEN", "DATACATEGORY:", "CHANGEDPROPERTY", "DESCRIPTION:",
    )
    for ln in tmdl.splitlines():
        s = ln.strip()
        # Any table-level member boundary (single-tab indent: measure/column/partition/hierarchy)
        # ends the current measure block so trailing partitions never leak into the last measure.
        is_member_line = ln.startswith("\t") and not ln.startswith("\t\t") and bool(s)
        if is_member_line:
            _flush()
            cur_name = None
            expr_parts = []
            in_expr = False
            in_fenced = False
            if s.startswith("measure "):
                cur_name, rhs = _parse_measure_header(s[len("measure "):])
                if cur_name:
                    if rhs.startswith("```"):
                        in_fenced = True
                        in_expr = True
                        after_fence = rhs[3:].strip()
                        if after_fence:
                            expr_parts.append(after_fence)
                    else:
                        in_expr = True
                        if rhs:
                            expr_parts.append(rhs)
            continue
        if cur_name is None or not in_expr:
            continue
        if in_fenced:
            if s == "```":
                in_fenced = False
                in_expr = False
            else:
                expr_parts.append(s)
            continue
        if not s:
            continue
        if s.upper().startswith(_PROP_PREFIXES):
            in_expr = False
            continue
        # Only multi-line continuation lines (indented deeper than the measure's property level
        # or right after `measure X =`) belong to the expression.
        if ln.startswith("\t\t\t") or (not expr_parts and ln.startswith("\t\t")):
            expr_parts.append(s)
        else:
            in_expr = False
    _flush()
    return out


def _extract_wrapper_filter_clauses(model_parts, measure_name):
    """Extract trailing ``FILTER(...)`` clauses from an existing parameter-bucket wrapper measure."""
    if not measure_name:
        return []
    tmdl = (model_parts or {}).get("definition/tables/_Measures.tmdl")
    if not isinstance(tmdl, str):
        return []
    target_l = measure_name.strip().lower()
    cur_name = None
    expr_line = None
    is_bucket_wrap = False

    def _parse_filters(expr):
        # Match CALCULATE(<arg0>, <arg1>, ...) at top level and return FILTER(...) args.
        s = (expr or "").strip()
        if not s.upper().startswith("CALCULATE(") or not s.endswith(")"):
            return []
        inner = s[len("CALCULATE("):-1]
        args = []
        depth = 0
        in_sq = False
        in_dq = False
        start = 0
        for idx, ch in enumerate(inner):
            if in_dq:
                if ch == '"':
                    in_dq = False
            elif in_sq:
                if ch == "'":
                    in_sq = False
            elif ch == '"':
                in_dq = True
            elif ch == "'":
                in_sq = True
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            elif ch == "," and depth == 0:
                args.append(inner[start:idx].strip())
                start = idx + 1
        args.append(inner[start:].strip())
        return [a for a in args[1:] if a.upper().startswith("FILTER(")]

    for ln in tmdl.splitlines():
        s = ln.strip()
        if s.startswith("measure "):
            if cur_name and cur_name.lower() == target_l and is_bucket_wrap and expr_line:
                return _parse_filters(expr_line)
            rest = s[len("measure "):]
            if rest.startswith("'"):
                end = rest.find("'", 1)
                cur_name = rest[1:end].replace("''", "'") if end > 0 else None
                eq_part = rest[end + 1:] if end > 0 else ""
            else:
                parts = rest.split("=", 1)
                cur_name = parts[0].strip() or None
                eq_part = "=" + parts[1] if len(parts) > 1 else ""
            expr_line = eq_part.split("=", 1)[1].strip() if "=" in eq_part else ""
            is_bucket_wrap = False
        elif cur_name is not None:
            if "dynamic parameter-bucket visual wrapper" in s.lower() or "row-predicate visual wrapper" in s.lower():
                is_bucket_wrap = True
    if cur_name and cur_name.lower() == target_l and is_bucket_wrap and expr_line:
        return _parse_filters(expr_line)
    return []


def _apply_parameter_sheet_swap_merges(report_parts, model_parts, rebuilt, param_binding,
                                       res_report=None):
    """Synthesize live ``SWITCH([<Param> Value], ...)`` measures and conditional reference lines
    for paired dashboard sheet-swap zones (where a collapsed ``w=0``/``h=0`` worksheet swaps in for
    its active partner in the same container).

    Supports:
      1. Equal-slot KPI cards (``multiRowCard`` / ``cardVisual``): switches each differing KPI slot
         live between the active and collapsed sheets' measures (carrying any extra non-surfaced
         single-value filter from the collapsed sheet via ``CALCULATE``).
      2. Monthly/cartesian charts with a collapsed Goal reference line: hides the baseline series
         in Goal mode, switches the primary series to cumulative running total when the collapsed
         sheet uses ``RUNNING_SUM``, and attaches a conditional ``y1AxisReferenceLine`` that shows
         only in the collapsed sheet's parameter state.
    """
    ir = (rebuilt or {}).get("ir") or {}
    pairs = ir.get("dashboard_swap_pairs") or []
    if not (pairs and isinstance(report_parts, dict) and isinstance(model_parts, dict)
            and isinstance(param_binding, dict)):
        return report_parts, model_parts, []
    measures_tmdl = model_parts.get("definition/tables/_Measures.tmdl")
    if not isinstance(measures_tmdl, str):
        return report_parts, model_parts, []
    try:
        from . import tmdl_generate as _tg
    except ImportError:
        try:
            import tmdl_generate as _tg
        except ImportError:
            return report_parts, model_parts, []

    pvals = param_binding.get("values") or {}
    pvals_ci = {}
    for k, v in pvals.items():
        if not isinstance(v, dict):
            continue
        k_norm = str(k).strip().strip("[]").strip().lower()
        if k_norm:
            pvals_ci[k_norm] = v
        c_norm = str(v.get("caption") or "").strip().lower()
        if c_norm and c_norm not in pvals_ci:
            pvals_ci[c_norm] = v
    col_meta = _column_meta_from_model(model_parts)
    format_index = _declared_format_index(model_parts)
    existing_measures, _ = _model_object_names(model_parts)
    reserved_lower = set(existing_measures or ())

    visual_paths = {}
    for p in report_parts:
        pn = str(p).replace("\\", "/")
        if pn.endswith("/visual.json") and "/visuals/" in pn:
            visual_paths[pn.split("/")[-2]] = p

    out_report = dict(report_parts)
    out_model = dict(model_parts)
    measure_blocks = []
    merged = []
    running_total_measures = _running_total_measure_names(model_parts)

    # Collect page-level disconnected param_buckets and per-worksheet row-predicate bindings when
    # ``res_report`` is supplied so collapsed swap branches receive the same bucket / row filters
    # that ``_apply_row_predicate_wrapped_measures`` already applied to the active projection.
    swap_ws_bindings = {}
    swap_bucket_by_col = {}
    swap_page_buckets = {}
    if isinstance(res_report, dict):
        rb_fb = ((res_report.get("filter_bindings") or {})
                 or ((res_report.get("model_manifest") or {}).get("filter_bindings") or {}))
        rf_by_tok = {}
        for tok, spec in (rb_fb.items() if isinstance(rb_fb, dict) else []):
            rf = (spec or {}).get("row_filter") if isinstance(spec, dict) else None
            if isinstance(rf, dict) and rf.get("table") and rf.get("predicate_dax"):
                rf_by_tok[str(tok).strip().lower()] = {
                    "table": rf["table"], "predicate_dax": rf["predicate_dax"], "token": tok,
                }
        if rf_by_tok:
            for ws_nm, fc_list in ((ir or {}).get("visual_flags") or {}).items():
                ws_list = []
                for it in (fc_list or []):
                    mprop = (((it or {}).get("field") or {}).get("Measure") or {}).get("Property")
                    for tok, spec in (rb_fb.items() if isinstance(rb_fb, dict) else []):
                        if isinstance(spec, dict) and (spec.get("measure_name") or spec.get("measure")) == mprop:
                            hit = rf_by_tok.get(str(tok).strip().lower())
                            if hit and hit not in ws_list:
                                ws_list.append(hit)
                if ws_list:
                    swap_ws_bindings[ws_nm] = ws_list
        p_buckets = (res_report.get("param_buckets")
                     or (res_report.get("model_manifest") or {}).get("param_buckets") or [])
        for b in p_buckets:
            if isinstance(b, dict) and b.get("table") and b.get("column") and b.get("source_table") and b.get("bucket_dax"):
                swap_bucket_by_col[(b["table"].lower(), b["column"].lower())] = b
        if swap_bucket_by_col:
            for _vn, _vp in visual_paths.items():
                _pp = _vp.replace("\\", "/").split("/")
                _pk = _pp[2] if len(_pp) >= 5 and _pp[1] == "pages" else None
                if not _pk:
                    continue
                try:
                    _vj = json.loads(out_report[_vp])
                except (TypeError, ValueError):
                    continue
                if ((_vj.get("visual") or {}).get("visualType") or "") not in ("slicer", "listSlicer"):
                    continue
                for _bs in _visual_param_buckets(_vj, swap_bucket_by_col):
                    _lst = swap_page_buckets.setdefault(_pk, [])
                    if not any(x["table"].lower() == _bs["table"].lower()
                               and x["column"].lower() == _bs["column"].lower() for x in _lst):
                        _lst.append(_bs)

    def _dax_col_ref(col_name):
        return "[" + str(col_name).replace("]", "]]") + "]"

    def _extra_filters_dax(pair_obj):
        args = []
        for ef in (pair_obj.get("collapsed_extra_filters") or []):
            ee, ep, ev = ef.get("entity"), ef.get("property"), ef.get("value")
            if not (ee and ep):
                continue
            em = col_meta.get((ee.lower(), ep.lower())) or {}
            edt = em.get("dataType") or ef.get("datatype")
            elit = _dax_param_literal(ev, edt)
            args.append(f"{_dax_table_ref(ee)}{_dax_col_ref(ep)} = {elit}")
        return args

    def _collapsed_row_filter_args(pair_obj, vis_json, vpath, active_field):
        by_table = {}
        cws_nm = pair_obj.get("collapsed_ws")
        for s in (swap_ws_bindings.get(cws_nm) or []):
            by_table.setdefault(s["table"], []).append(s["predicate_dax"])
        if swap_bucket_by_col:
            ab = _visual_param_buckets(vis_json, swap_bucket_by_col)
            _pp = vpath.replace("\\", "/").split("/")
            _pk = _pp[2] if len(_pp) >= 5 and _pp[1] == "pages" else None
            if _pk and _pk in swap_page_buckets:
                _seen = {(b["table"].lower(), b["column"].lower()) for b in ab}
                for _pb in swap_page_buckets[_pk]:
                    _bk = (_pb["table"].lower(), _pb["column"].lower())
                    if _bk not in _seen:
                        _seen.add(_bk)
                        ab.append(_pb)
            for b in ab:
                bref = f"{_dax_table_ref(b['table'])}{_dax_col_ref(b['column'])}"
                bpred = f"NOT ISFILTERED({bref}) || ({b['bucket_dax']}) IN VALUES({bref})"
                by_table.setdefault(b["source_table"], []).append(bpred)
        if by_table:
            out_args = []
            for tbl in sorted(by_table):
                preds = list(dict.fromkeys(by_table[tbl]))
                combined = preds[0] if len(preds) == 1 else " && ".join(f"({p})" for p in preds)
                out_args.append(f"FILTER({_dax_table_ref(tbl)}, {combined})")
            return out_args
        # 4-arg direct callers (res_report omitted) after _apply_row_predicate_wrapped_measures:
        # preserve any FILTER(...) clauses already applied to the active projection's wrapper.
        if res_report is None and isinstance(active_field, dict) and "Measure" in active_field:
            aprop = (active_field.get("Measure") or {}).get("Property")
            return _extract_wrapper_filter_clauses(model_parts, aprop)
        return []

    # Group swap pairs by (active visual, param_id) so 3-way+ swaps emit ONE flat SWITCH per slot
    # instead of nesting 2-way SWITCH measures that blank out intermediate states.
    grouped_pairs = {}
    group_order = []
    for pair in pairs:
        pid = str(pair.get("param_id") or "").strip()
        pcap = str(pair.get("param_caption") or "").strip()
        pval = (pvals.get(pid) or pvals_ci.get(pid.lower())
                or pvals_ci.get(pcap.lower()))
        if not (isinstance(pval, dict) and pval.get("table") and pval.get("measure")):
            continue
        for vis_name in (pair.get("active_visuals") or []):
            if vis_name not in visual_paths:
                continue
            gkey = (vis_name, pid or pcap)
            if gkey not in grouped_pairs:
                grouped_pairs[gkey] = (pval, [])
                group_order.append(gkey)
            grouped_pairs[gkey][1].append(pair)

    for gkey in group_order:
        vis_name, _gk_pid = gkey
        pval, vpairs = grouped_pairs[gkey]
        vpath = visual_paths[vis_name]
        p_table, p_meas = pval["table"], pval["measure"]
        p_ref = f"{_dax_table_ref(p_table)}{_dax_col_ref(p_meas)}"
        p_dtype = None
        for (tl, _cl), m in col_meta.items():
            if tl == p_table.lower() and not _cl.endswith(" label"):
                p_dtype = m.get("dataType")
                break
        try:
            j = json.loads(out_report[vpath])
        except (TypeError, ValueError):
            continue
        vis = j.get("visual") or {}
        vtype = vis.get("visualType")
        qs = ((vis.get("query") or {}).get("queryState")) or {}
        changed = False
        first_pair = vpairs[0]
        active_lit = _dax_param_literal(first_pair.get("active_val"), p_dtype)
        complete_pair_ids = set()

        # Case 1: equal-slot KPI card swap (multiRowCard / cardVisual) — supports 2-way and N-way swaps,
        # including hero + stacked referenceLabel cardVisuals (swapping both values and dynamic labels).
        card_pairs = [p for p in vpairs if p.get("collapsed_visual_type") == "card"]
        if vtype in ("multiRowCard", "cardVisual") and card_pairs:
            role = "Values" if "Values" in qs else ("Data" if "Data" in qs else None)
            a_projs = (qs.get(role) or {}).get("projections") or [] if role else []
            active_slots = [
                (ap, "field", ap.get("nativeQueryRef") or "KPI", None)
                for ap in a_projs
            ]
            if vtype == "cardVisual":
                ref_entries = []
                for idx_r, re_item in enumerate(((vis.get("objects") or {}).get("referenceLabel") or [])):
                    if not isinstance(re_item, dict):
                        continue
                    val_box = (re_item.get("properties") or {}).get("value")
                    if not (isinstance(val_box, dict) and isinstance(val_box.get("expr"), dict)):
                        continue
                    sel = re_item.get("selector") or {}
                    order_v = sel.get("order") if isinstance(sel.get("order"), int) else idx_r
                    ef = val_box["expr"]
                    rname = (
                        ((ef.get("Measure") or {}).get("Property"))
                        or ((((ef.get("Aggregation") or {}).get("Expression") or {}).get("Column") or {}).get("Property"))
                        or "KPI"
                    )
                    ref_entries.append((order_v, idx_r, val_box, "expr", rname, sel.get("id")))
                ref_entries.sort(key=lambda t: (t[0], t[1]))
                for _ov, _ir, vb, vk, rn, rid in ref_entries:
                    active_slots.append((vb, vk, rn, rid))

            if role and active_slots:
                valid_states = []
                for cp_pair in card_pairs:
                    c_projs = (((cp_pair.get("collapsed_state") or {}).get("Values")
                                or (cp_pair.get("collapsed_state") or {}).get("Data")
                                or {}).get("projections") or [])
                    if len(c_projs) == len(active_slots):
                        valid_states.append((
                            _dax_param_literal(cp_pair.get("collapsed_val"), p_dtype),
                            c_projs,
                            _extra_filters_dax(cp_pair),
                            cp_pair,
                        ))
                if valid_states:
                    slot_failed = False
                    ref_titles_list = ((vis.get("objects") or {}).get("referenceLabelTitle") or [])
                    for slot_i, (target_dict, target_key, slot_label, ref_id) in enumerate(active_slots):
                        af = target_dict.get(target_key)
                        if not isinstance(af, dict):
                            slot_failed = True
                            continue
                        a_dax = _projection_base_dax(af)
                        if not a_dax:
                            slot_failed = True
                            continue
                        af_key = json.dumps(af, sort_keys=True)
                        state_branches = []
                        any_diff = False
                        fmt = _inherited_format_string(af, format_index)
                        for clit, c_projs, ef_args, _cp in valid_states:
                            cf = c_projs[slot_i].get("field")
                            if not isinstance(cf, dict):
                                state_branches = []
                                slot_failed = True
                                break
                            c_dax = _projection_base_dax(cf)
                            if not c_dax:
                                state_branches = []
                                slot_failed = True
                                break
                            rf_args = _collapsed_row_filter_args(_cp, j, vpath, af)
                            calc_args = list(ef_args) + list(rf_args)
                            if calc_args:
                                c_dax = f"CALCULATE({c_dax}, {', '.join(calc_args)})"
                            if json.dumps(cf, sort_keys=True) != af_key or ef_args or rf_args:
                                any_diff = True
                            if fmt is None:
                                fmt = _inherited_format_string(cf, format_index)
                            state_branches.append((clit, c_dax))
                        if state_branches and any_diff:
                            sw_args = [f"{active_lit}, {a_dax}"] + [f"{cl}, {cd}" for cl, cd in state_branches]
                            sw_dax = f"SWITCH({p_ref}, {', '.join(sw_args)})"
                            ws_desc = " <-> ".join([str(first_pair.get("active_ws") or "")]
                                                   + [str(st[3].get("collapsed_ws") or "") for st in valid_states])
                            mname = _unique_swap_measure_name(slot_label, "(Swap)", reserved_lower)
                            measure_blocks.append(_tg.generate_measure_tmdl(
                                mname,
                                f"sheet swap {ws_desc}",
                                sw_dax,
                                translated_by="deterministic (parameter sheet-swap merge)",
                                format_string=fmt))
                            target_dict[target_key] = {
                                "Measure": {
                                    "Expression": {"SourceRef": {"Entity": "_Measures"}},
                                    "Property": mname,
                                }
                            }
                            changed = True
                        # When a referenceLabel slot carries differing custom prefix text across
                        # swap branches (e.g. "vs PY" <-> "vs Goal"), emit a live SWITCH text
                        # measure and bind referenceLabelTitle.titleText to it.
                        if ref_id and isinstance(ref_titles_list, list):
                            title_entry = next(
                                (te for te in ref_titles_list
                                 if isinstance(te, dict) and (te.get("selector") or {}).get("id") == ref_id),
                                None,
                            )
                            if title_entry is not None:
                                tprops = title_entry.get("properties") or {}
                                raw_lit = (((tprops.get("titleText") or {}).get("expr") or {}).get("Literal") or {}).get("Value")
                                if isinstance(raw_lit, str) and len(raw_lit) >= 2 and raw_lit[0] == "'" and raw_lit[-1] == "'":
                                    a_pref = raw_lit[1:-1].replace("''", "'")
                                    pref_branches = []
                                    pref_diff = False
                                    for clit, _cp_projs, _ef, _cp in valid_states:
                                        cprefs = _cp.get("collapsed_kpi_prefixes")
                                        if isinstance(cprefs, list) and slot_i < len(cprefs) and cprefs[slot_i]:
                                            c_pref = str(cprefs[slot_i])
                                            if c_pref != a_pref:
                                                pref_diff = True
                                            pref_branches.append((clit, c_pref))
                                    if pref_diff and pref_branches:
                                        esc_a = a_pref.replace('"', '""')
                                        lbl_args = [f'{active_lit}, "{esc_a}"'] + [
                                            f'{cl}, "{cp_txt.replace(chr(34), chr(34) * 2)}"'
                                            for cl, cp_txt in pref_branches
                                        ]
                                        lbl_dax = f"SWITCH({p_ref}, {', '.join(lbl_args)})"
                                        lbl_name = _unique_swap_measure_name(
                                            f"{a_pref} Label", "(Swap)", reserved_lower)
                                        measure_blocks.append(_tg.generate_measure_tmdl(
                                            lbl_name,
                                            f"sheet swap label {a_pref}",
                                            lbl_dax,
                                            translated_by="deterministic (parameter sheet-swap merge)"))
                                        tprops["show"] = {"expr": {"Literal": {"Value": "true"}}}
                                        tprops["titleContentType"] = {"expr": {"Literal": {"Value": "'custom'"}}}
                                        tprops["titleText"] = {
                                            "expr": {
                                                "Measure": {
                                                    "Expression": {"SourceRef": {"Entity": "_Measures"}},
                                                    "Property": lbl_name,
                                                }
                                            }
                                        }
                                        changed = True
                    if changed and not slot_failed:
                        complete_pair_ids.update(id(st[3]) for st in valid_states)

        # Case 2: cartesian chart swap with a conditional reference line (e.g. comparison <-> target)
        elif vtype in ("clusteredColumnChart", "clusteredBarChart", "columnChart", "barChart", "lineChart"):
            chart_pairs = [p for p in vpairs if (p.get("collapsed_ref_lines") or {}).get("y1AxisReferenceLine")]
            if chart_pairs:
                y_projs = (qs.get("Y") or {}).get("projections") or []
                cat_projs = (qs.get("Category") or {}).get("projections") or []
                y0_ok = False
                y1_ok = False
                if len(y_projs) == 2:
                    y0_dax = _projection_base_dax(y_projs[0].get("field"))
                    y1_dax = _projection_base_dax(y_projs[1].get("field"))
                    if y0_dax:
                        sw0_dax = f"SWITCH({p_ref}, {active_lit}, {y0_dax}, BLANK())"
                        m0 = _unique_swap_measure_name(
                            y_projs[0].get("nativeQueryRef") or "Baseline", "(Swap)", reserved_lower)
                        measure_blocks.append(_tg.generate_measure_tmdl(
                            m0,
                            f"sheet swap '{first_pair.get('active_ws')}' <-> '{chart_pairs[0].get('collapsed_ws')}'",
                            sw0_dax,
                            translated_by="deterministic (parameter sheet-swap merge)",
                            format_string=_inherited_format_string(y_projs[0].get("field"), format_index)))
                        y_projs[0]["field"] = {
                            "Measure": {
                                "Expression": {"SourceRef": {"Entity": "_Measures"}},
                                "Property": m0,
                            }
                        }
                        changed = True
                        y0_ok = True
                    if y1_dax:
                        y1_branches = []
                        any_y1_diff = False
                        y1_failed = False
                        for cp_pair in chart_pairs:
                            clit = _dax_param_literal(cp_pair.get("collapsed_val"), p_dtype)
                            ef_args = _extra_filters_dax(cp_pair)
                            rf_args = _collapsed_row_filter_args(cp_pair, j, vpath, y_projs[1].get("field"))
                            cy_projs = (((cp_pair.get("collapsed_state") or {}).get("Y") or {}).get("projections") or [])
                            cy_field = cy_projs[0].get("field") if len(cy_projs) == 1 else None
                            cy_base = _projection_base_dax(cy_field) if cy_field else None
                            if cy_field and not cy_base:
                                y1_failed = True
                            src_dax = cy_base or y1_dax
                            # When falling back to y1_dax, active_ws's row/bucket wrapper is already
                            # baked into y1_dax; only apply collapsed row/bucket filters to cy_base.
                            calc_args = list(ef_args) + (list(rf_args) if cy_base else [])
                            if calc_args:
                                src_dax = f"CALCULATE({src_dax}, {', '.join(calc_args)})"
                            cy_is_running = (
                                isinstance(cy_field, dict)
                                and "Measure" in cy_field
                                and str((cy_field.get("Measure") or {}).get("Property") or "").strip().lower()
                                in running_total_measures
                            )
                            branch_dax = src_dax
                            if cp_pair.get("collapsed_has_running_sum") and cat_projs and not cy_is_running:
                                ccol = ((cat_projs[0].get("field") or {}).get("Column")) or {}
                                cat_ent = ((ccol.get("Expression") or {}).get("SourceRef") or {}).get("Entity")
                                cat_prop = ccol.get("Property")
                                if cat_ent and cat_prop:
                                    cmeta = col_meta.get((cat_ent.lower(), cat_prop.lower())) or {}
                                    sort_col = cmeta.get("sortByColumn") or cat_prop
                                    ctref = _dax_table_ref(cat_ent)
                                    c_ref = f"{ctref}{_dax_col_ref(cat_prop)}"
                                    s_ref = f"{ctref}{_dax_col_ref(sort_col)}"
                                    allsel = (f"ALLSELECTED({c_ref}, {s_ref})"
                                              if sort_col != cat_prop else f"ALLSELECTED({c_ref})")
                                    branch_dax = (
                                        f"IF(NOT ISBLANK({src_dax}), "
                                        f"SUMX(FILTER({allsel}, {s_ref} <= MAX({s_ref})), CALCULATE({src_dax})))"
                                    )
                                else:
                                    y1_failed = True
                            if branch_dax != y1_dax:
                                any_y1_diff = True
                            y1_branches.append((clit, branch_dax))
                        if y1_branches and any_y1_diff:
                            sw1_args = [f"{active_lit}, {y1_dax}"] + [f"{cl}, {cd}" for cl, cd in y1_branches]
                            sw1_dax = f"SWITCH({p_ref}, {', '.join(sw1_args)})"
                            m1 = _unique_swap_measure_name(
                                y_projs[1].get("nativeQueryRef") or "Current", "(Swap)", reserved_lower)
                            measure_blocks.append(_tg.generate_measure_tmdl(
                                m1,
                                f"sheet swap '{first_pair.get('active_ws')}' <-> '{chart_pairs[0].get('collapsed_ws')}'",
                                sw1_dax,
                                translated_by="deterministic (parameter sheet-swap merge)",
                                format_string=_inherited_format_string(y_projs[1].get("field"), format_index)))
                            y_projs[1]["field"] = {
                                "Measure": {
                                    "Expression": {"SourceRef": {"Entity": "_Measures"}},
                                    "Property": m1,
                                }
                            }
                            changed = True
                        y1_ok = not y1_failed

                new_rls = []
                rl_ok_pairs = set()
                for cp_pair in chart_pairs:
                    clit = _dax_param_literal(cp_pair.get("collapsed_val"), p_dtype)
                    cref_lines = cp_pair.get("collapsed_ref_lines") or {}
                    req_rls = cref_lines.get("y1AxisReferenceLine") or []
                    emitted_for_pair = 0
                    for rl in req_rls:
                        props = rl.get("properties") if isinstance(rl, dict) else None
                        val_expr = ((props or {}).get("value") or {}).get("expr") if isinstance(props, dict) else None
                        if not isinstance(val_expr, dict):
                            continue
                        if "Measure" in val_expr:
                            ref_dax = _projection_base_dax(val_expr)
                        elif "Literal" in val_expr:
                            raw_l = str((val_expr.get("Literal") or {}).get("Value") or "").rstrip("DL")
                            ref_dax = raw_l if raw_l else None
                        else:
                            ref_dax = None
                        if not ref_dax:
                            continue
                        rl_dax = f"SWITCH({p_ref}, {clit}, {ref_dax}, BLANK())"
                        dname_raw = (((props.get("displayName") or {}).get("expr") or {}).get("Literal") or {}).get("Value") or "'Target'"
                        dlabel = str(dname_raw).strip("'")
                        rmeas = _unique_swap_measure_name(f"{dlabel} Line", "(Swap)", reserved_lower)
                        measure_blocks.append(_tg.generate_measure_tmdl(
                            rmeas,
                            f"conditional reference line for '{cp_pair.get('collapsed_ws')}'",
                            rl_dax,
                            translated_by="deterministic (parameter sheet-swap reference line)"))
                        rl_copy = json.loads(json.dumps(rl))
                        rl_copy["properties"]["value"] = {
                            "expr": {
                                "Measure": {
                                    "Expression": {"SourceRef": {"Entity": "_Measures"}},
                                    "Property": rmeas,
                                }
                            }
                        }
                        new_rls.append(rl_copy)
                        emitted_for_pair += 1
                    if req_rls and emitted_for_pair == len(req_rls):
                        rl_ok_pairs.add(id(cp_pair))
                if new_rls:
                    vis.setdefault("objects", {})["y1AxisReferenceLine"] = new_rls
                    changed = True
                if y0_ok and y1_ok:
                    complete_pair_ids.update(rl_ok_pairs)

        if changed:
            out_report[vpath] = json.dumps(j, indent=2)
            for _cp in vpairs:
                merged.append({
                    "dashboard": _cp.get("dashboard"),
                    "visual": vis_name,
                    "active_ws": _cp.get("active_ws"),
                    "collapsed_ws": _cp.get("collapsed_ws"),
                    "param": _cp.get("param_caption") or _cp.get("param_id"),
                    "param_id": _cp.get("param_id"),
                    "complete": id(_cp) in complete_pair_ids,
                })

    if not measure_blocks:
        return report_parts, model_parts, []
    out_model["definition/tables/_Measures.tmdl"] = _append_measure_blocks_to_measures_table(
        measures_tmdl, measure_blocks)
    try:
        _tg.stabilize_lineage_tags(out_model)
    except AttributeError:
        pass
    return out_report, out_model, merged


def _prune_merged_sheet_swap_warnings(rebuilt, swap_merges):
    """Prune stale pre-merge 'reproduce the dynamic swap with a Power BI bookmark' warnings
    ONLY for swap groups where EVERY member worksheet was live-merged by
    :func:`_apply_parameter_sheet_swap_merges`.

    Fail-closed: any swap group with an unmerged worksheet retains its warning intact. Refreshes
    ``rebuilt["worklist"]`` when present so ``viz_fidelity`` and ``remediation_worklist`` agree.
    """
    if not (isinstance(rebuilt, dict) and swap_merges):
        return 0
    ir = rebuilt.get("ir") if isinstance(rebuilt.get("ir"), dict) else {}
    swaps = ir.get("sheet_swaps") or []
    if not swaps:
        return 0
    merged_by_key = {}
    complete_vis_by_key = {}
    incomplete_keys = set()
    for m in swap_merges:
        if not isinstance(m, dict):
            continue
        db_key = str(m.get("dashboard") or "").strip().lower()
        p_keys = {str(x).strip().lower() for x in (m.get("param"), m.get("param_id")) if x}
        if not p_keys:
            continue
        if not m.get("complete", True):
            for pk in p_keys:
                incomplete_keys.add((db_key, pk))
            continue
        for pk in p_keys:
            bucket = merged_by_key.setdefault((db_key, pk), set())
            if m.get("active_ws"):
                bucket.add(m["active_ws"])
            if m.get("collapsed_ws"):
                bucket.add(m["collapsed_ws"])
            if m.get("visual") and m.get("active_ws") and m.get("collapsed_ws"):
                complete_vis_by_key.setdefault((db_key, pk), set()).add(
                    (m["visual"], m["active_ws"], m["collapsed_ws"]))

    expected_vis_by_key = {}
    for pair in (ir.get("dashboard_swap_pairs") or []):
        if not isinstance(pair, dict):
            continue
        db_key = str(pair.get("dashboard") or "").strip().lower()
        p_keys = {str(x).strip().lower() for x in (pair.get("param_caption"), pair.get("param_id")) if x}
        aws = pair.get("active_ws")
        cws = pair.get("collapsed_ws")
        av_list = list(pair.get("active_visuals") or [])
        if not (p_keys and aws and cws):
            continue
        for pk in p_keys:
            if not av_list:
                incomplete_keys.add((db_key, pk))
            else:
                for vn in av_list:
                    expected_vis_by_key.setdefault((db_key, pk), set()).add((vn, aws, cws))

    fully_merged_keys = set()
    for sw in swaps:
        if not isinstance(sw, dict):
            continue
        cap = sw.get("param_caption") or sw.get("param_id") or ""
        pid = sw.get("param_id") or ""
        expected = {a["worksheet"] for a in (sw.get("assignments") or [])
                    if isinstance(a, dict) and a.get("worksheet")}
        if not expected or not cap:
            continue
        host = sw.get("dashboard") or cap
        db_keys = {str(sw.get("dashboard") or "").strip().lower()}
        # Backward compatibility for callers/tests omitting ``dashboard`` on merge records
        # when ``dashboard_swap_pairs`` was not provided.
        if not (ir.get("dashboard_swap_pairs") or []):
            db_keys.add("")
        keys = [k for k in (str(cap).strip().lower(), str(pid).strip().lower()) if k]
        if any((dk, k) in incomplete_keys for dk in db_keys for k in keys):
            continue
        exp_vis = set()
        for dk in db_keys:
            for k in keys:
                exp_vis |= expected_vis_by_key.get((dk, k), set())
        comp_vis = set()
        for dk in db_keys:
            for k in keys:
                comp_vis |= complete_vis_by_key.get((dk, k), set())
        if exp_vis and not (exp_vis <= comp_vis):
            continue
        covered = set()
        for dk in db_keys:
            for k in keys:
                covered |= merged_by_key.get((dk, k), set())
        if expected <= covered:
            fully_merged_keys.add((host, cap))
    if not fully_merged_keys:
        return 0

    def _is_stale(w):
        if not isinstance(w, dict):
            return False
        reason = w.get("reason") or ""
        if "parameter-driven sheet swap on '" not in reason:
            return False
        wname = w.get("name") or ""
        for host, cap in fully_merged_keys:
            if wname == host and f"parameter-driven sheet swap on '{cap}':" in reason:
                return True
        return False

    pruned = 0
    if isinstance(rebuilt.get("warnings"), list):
        before = len(rebuilt["warnings"])
        rebuilt["warnings"] = [w for w in rebuilt["warnings"] if not _is_stale(w)]
        pruned = before - len(rebuilt["warnings"])
    if isinstance(ir.get("warnings"), list) and ir.get("warnings") is not rebuilt.get("warnings"):
        ir["warnings"] = [w for w in ir["warnings"] if not _is_stale(w)]
    if pruned and "worklist" in rebuilt:
        try:
            try:
                from . import remediation_worklist as _rw
            except ImportError:
                import remediation_worklist as _rw
            rebuilt["worklist"] = _rw.build_worklist(
                rebuilt.get("warnings") or [], rebuilt.get("candidate_records") or [])
        except Exception:
            pass
    return pruned


def _apply_dynamic_title_measures(report_parts, model_parts, rebuilt):
    """Synthesize DAX dynamic title measures in ``_Measures.tmdl`` for visuals carrying
    ``ir["dynamic_title_bindings"]`` (e.g. ``<[Unit of Measurement]> Delivered`` or
    ``<[Unit of Measurement]> by State``) and bind ``visualContainerObjects.title[0].properties.text``
    natively to ``{"expr": {"Measure": ...}}``.

    Fail-closed: skips any binding whose ``(entity, property)`` does not exist in ``model_parts``
    or whose visual JSON is missing, leaving unmodified artifacts byte-identical.
    """
    ir = rebuilt.get("ir") if isinstance(rebuilt, dict) else None
    bindings = list((ir or {}).get("dynamic_title_bindings") or [])
    if not (bindings and isinstance(report_parts, dict) and isinstance(model_parts, dict)):
        return report_parts, model_parts, []
    measures_tmdl = model_parts.get("definition/tables/_Measures.tmdl")
    if not isinstance(measures_tmdl, str):
        return report_parts, model_parts, []
    try:
        from . import tmdl_generate as _tg
    except ImportError:
        import tmdl_generate as _tg

    # Build a parsed TMDL table/column index across all table parts so sanitized filenames
    # (e.g. ``Revenue/Type`` -> ``Revenue_Type.tmdl``) and quoted column names (e.g. ``'Ratio%'``)
    # resolve accurately, and detect any Field Parameter ``groupByColumn``.
    col_index = {}
    member_re = re.compile(
        r"(?m)^(?P<indent>[^\S\n]+)(?P<kind>column|measure|hierarchy|partition|annotation|calculationGroup)\b"
    )
    col_hdr_re = re.compile(
        r"^[^\S\n]+column[^\S\n]+(?:'((?:[^']|'')*)'|([^\s=]+))(?:[^\S\n]*=.*)?$"
    )
    for path, content in model_parts.items():
        p = str(path).replace("\\", "/")
        if not (isinstance(content, str) and p.endswith(".tmdl")):
            continue
        tm = re.search(r"(?m)^[^\S\n]*table[^\S\n]+(?:'((?:[^']|'')*)'|(\S+))", content)
        if not tm:
            continue
        tname = tm.group(1).replace("''", "'") if tm.group(1) is not None else tm.group(2)
        if not tname:
            continue
        members = list(member_re.finditer(content))
        if not members:
            continue
        top_indent = min(len(m.group("indent")) for m in members)
        top_members = [m for m in members if len(m.group("indent")) == top_indent]
        for idx, mm in enumerate(top_members):
            if mm.group("kind") != "column":
                continue
            end = top_members[idx + 1].start() if idx + 1 < len(top_members) else len(content)
            block = content[mm.start():end]
            lines = block.splitlines()
            if not lines:
                continue
            hm = col_hdr_re.match(lines[0])
            if not hm:
                continue
            cname = hm.group(1).replace("''", "'") if hm.group(1) is not None else hm.group(2)
            if not cname:
                continue
            gb_col = None
            for sub in lines[1:]:
                gm = re.match(r"^\s*groupByColumn:\s*(?:'((?:[^']|'')*)'|(\S+))\s*$", sub)
                if gm:
                    gb_col = gm.group(1).replace("''", "'") if gm.group(1) is not None else gm.group(2)
                    break
            col_index[(tname, cname)] = gb_col

    def _col_info(ent, prop):
        if (ent, prop) in col_index:
            return True, col_index[(ent, prop)]
        return False, None

    existing_measures, _ = _model_object_names(model_parts)
    reserved_lower = set(existing_measures or ())
    out_report = dict(report_parts)
    out_model = dict(model_parts)
    measure_blocks = []
    meas_by_key = {}
    bound = []
    bound_worksheets = set()

    def _dax_str(s):
        chunks = str(s).replace("\r\n", "\n").replace("\r", "\n").split("\n")
        return " & UNICHAR(10) & ".join('"' + ch.replace('"', '""') + '"' for ch in chunks)

    for b in bindings:
        vpath = b.get("visual_path")
        ent = b.get("entity")
        prop = b.get("property")
        if not (vpath and ent and prop and vpath in out_report):
            continue
        exists, gb_col = _col_info(ent, prop)
        if not exists:
            continue
        try:
            j = json.loads(out_report[vpath])
        except Exception:
            continue
        vis = j.get("visual")
        if not isinstance(vis, dict):
            continue
        pref = b.get("prefix") or ""
        suff = b.get("suffix") or ""
        fb = b.get("fallback") or b.get("worksheet") or ""
        key = (ent, prop, gb_col, pref, suff, fb)
        mname = meas_by_key.get(key)
        if mname is None:
            t_dax = "'" + ent.replace("'", "''") + "'"
            c_dax = "[" + prop.replace("]", "]]") + "]"
            parts_concat = []
            if pref:
                parts_concat.append(_dax_str(pref))
            parts_concat.append("__v")
            if suff:
                parts_concat.append(_dax_str(suff))
            expr_body = " & ".join(parts_concat)
            if gb_col:
                gb_dax = "[" + gb_col.replace("]", "]]") + "]"
                dax = (f"VAR __sel = SELECTCOLUMNS(SUMMARIZE({t_dax}, {t_dax}{c_dax}, {t_dax}{gb_dax}), "
                       f"\"@v\", {t_dax}{c_dax}) "
                       f"VAR __raw = IF(COUNTROWS(__sel) = 1, MAXX(__sel, [@v])) "
                       f"VAR __v = IF(ISBLANK(__raw), \"\", \"\" & __raw) "
                       f"RETURN IF(__v = \"\", {_dax_str(fb)}, {expr_body})")
            else:
                # Use SELECTEDVALUE without a MIN() fallback so multi-value / unfiltered views render
                # the explicit fallback title rather than fabricating an arbitrary single member name.
                # Coerce scalar values (int/double/date/text) to text via ``"" & __raw`` so numeric
                # columns (e.g. Year) never hit a DAX Integer-vs-Text comparison error on ``__v = ""``.
                dax = (f"VAR __raw = SELECTEDVALUE({t_dax}{c_dax}) "
                       f"VAR __v = IF(ISBLANK(__raw), \"\", \"\" & __raw) "
                       f"RETURN IF(__v = \"\", {_dax_str(fb)}, {expr_body})")
            base_label = (b.get("worksheet") or fb or "Dynamic").strip()
            mname = _unique_swap_measure_name(f"{base_label} Title", "", reserved_lower)
            measure_blocks.append(_tg.generate_measure_tmdl(
                mname,
                f"dynamic title for '{b.get('worksheet')}'",
                dax,
                translated_by="deterministic (dynamic visual title)"))
            meas_by_key[key] = mname
        vcobjs = vis.setdefault("visualContainerObjects", {})
        if b.get("target") == "data":
            # Single-dimension dynamic label card (e.g. "Clients Receiving <[UOM]>" or
            # "<[UOM]> per Client"): bind Data/Values directly to the synthesized DAX text
            # measure and suppress the split static title so prefix/suffix stay in authored order.
            qs = ((vis.get("query") or {}).get("queryState")) or {}
            role_key = "Data" if "Data" in qs else ("Values" if "Values" in qs else None)
            projs = (qs.get(role_key) or {}).get("projections") or [] if role_key else []
            if not projs:
                continue
            projs[0]["field"] = {
                "Measure": {
                    "Expression": {"SourceRef": {"Entity": "_Measures"}},
                    "Property": mname,
                }
            }
            projs[0]["queryRef"] = f"_Measures.{mname}"
            if not b.get("has_authored_title"):
                vcobjs["title"] = [{"properties": {"show": {"expr": {"Literal": {"Value": "false"}}}}}]
            vobjs = vis.setdefault("objects", {})
            val_entries = vobjs.get("value")
            if isinstance(val_entries, list) and val_entries and isinstance(val_entries[0], dict):
                vprops = val_entries[0].setdefault("properties", {})
                vprops["textWrap"] = {"expr": {"Literal": {"Value": "true"}}}
                vprops["bold"] = {"expr": {"Literal": {"Value": "true"}}}
        else:
            # Preserve existing title styling (fontSize/fontFamily/fontColor/bold/alignment) when
            # present; default to compact 11pt bold for multi-KPI card titles.
            existing_title = vcobjs.get("title")
            title_props = (
                dict(existing_title[0].get("properties") or {})
                if isinstance(existing_title, list) and existing_title and isinstance(existing_title[0], dict)
                else {}
            )
            title_props["show"] = {"expr": {"Literal": {"Value": "true"}}}
            title_props["text"] = {
                "expr": {
                    "Measure": {
                        "Expression": {"SourceRef": {"Entity": "_Measures"}},
                        "Property": mname,
                    }
                }
            }
            if vis.get("visualType") == "cardVisual":
                title_props.setdefault("fontSize", {"expr": {"Literal": {"Value": "11D"}}})
                title_props.setdefault("bold", {"expr": {"Literal": {"Value": "true"}}})
                title_props.setdefault("alignment", {"expr": {"Literal": {"Value": "'center'"}}})
            vcobjs["title"] = [{"properties": title_props}]
        out_report[vpath] = json.dumps(j, indent=2)
        bound.append({"worksheet": b.get("worksheet"), "measure": mname})
        if b.get("worksheet") and b.get("origin") != "label" and b.get("target") != "data":
            bound_worksheets.add(b["worksheet"])

    if not measure_blocks:
        return report_parts, model_parts, []
    out_model["definition/tables/_Measures.tmdl"] = _append_measure_blocks_to_measures_table(
        measures_tmdl, measure_blocks)
    # Clear stale dynamic-title warnings for worksheets now bound to a live DAX title measure.
    if bound_worksheets and isinstance(rebuilt, dict):
        pruned_any = False
        for wlist in (rebuilt.get("warnings"), (ir or {}).get("warnings")):
            if isinstance(wlist, list):
                before = len(wlist)
                wlist[:] = [
                    w for w in wlist
                    if not (
                        isinstance(w, dict)
                        and w.get("scope") == "worksheet"
                        and w.get("name") in bound_worksheets
                        and (
                            "dynamic title (embeds a field/parameter reference)" in (w.get("reason") or "")
                            or "dynamic title resolved to its current parameter display value" in (w.get("reason") or "")
                        )
                    )
                ]
                if len(wlist) < before:
                    pruned_any = True
        if pruned_any and "worklist" in rebuilt:
            try:
                try:
                    from . import remediation_worklist as _rw
                except ImportError:
                    import remediation_worklist as _rw
                rebuilt["worklist"] = _rw.build_worklist(
                    rebuilt.get("warnings") or [], rebuilt.get("candidate_records") or [])
            except Exception:
                pass
    try:
        _tg.stabilize_lineage_tags(out_model)
    except AttributeError:
        pass
    return out_report, out_model, bound


def _apply_matrix_column_sorts(report_parts, model_parts, rebuilt):
    """Apply authored ``pivotTable`` column-header ``<computed-sort>`` directives via an acyclic
    2-column DAG on the column dimension table:

    ``physical [Col]`` (untouched) -> ``[Col Sort]`` (aggregates across ALL rows of ``dim`` sharing
    the same ``[Col]`` value, guaranteeing a strict 1-to-1 functional dependency even when multiple
    dimension keys share a display name) + ``[Col (Sorted)] = [Col]`` with ``sortByColumn: [Col Sort]``.
    The ``pivotTable`` visual's ``Columns`` projection is then rebound to ``[Col (Sorted)]`` with
    the original display name. Acyclic by construction (zero Tabular circular dependency) and
    fail-closed when no 1-hop relationship connects the dimension to the sort fact table.
    """
    ir = rebuilt.get("ir") if isinstance(rebuilt, dict) else None
    specs = list((ir or {}).get("matrix_column_sorts") or [])
    if not (specs and isinstance(report_parts, dict) and isinstance(model_parts, dict)):
        return report_parts, model_parts, []
    rels_tmdl = model_parts.get("definition/relationships.tmdl") or ""
    if not isinstance(rels_tmdl, str):
        return report_parts, model_parts, []
    try:
        from . import tmdl_generate as _tg
    except ImportError:
        import tmdl_generate as _tg

    # Parse direct relationships from relationships.tmdl: list of (from_tbl, from_col, to_tbl, to_col).
    edges = []
    cur_from, cur_to = None, None
    for ln in rels_tmdl.splitlines() + [""]:
        s = ln.strip()
        if s.startswith("fromColumn:"):
            cur_from = s.split(":", 1)[1].strip()
        elif s.startswith("toColumn:"):
            cur_to = s.split(":", 1)[1].strip()
        elif not s or s.startswith("relationship "):
            if cur_from and cur_to and "." in cur_from and "." in cur_to:
                ft, fc = cur_from.rsplit(".", 1)
                tt, tc = cur_to.rsplit(".", 1)
                edges.append((ft.strip().strip("'"), fc.strip().strip("'"),
                              tt.strip().strip("'"), tc.strip().strip("'")))
            cur_from, cur_to = None, None

    def _table_has_col(tmdl, col):
        pq = f"'{col}'" if any(ch in col for ch in " ()[]'") else col
        for ln in tmdl.splitlines():
            s = ln.strip()
            if s == f"column {col}" or s == f"column {pq}" or s.startswith(f"column {col} =") or s.startswith(f"column {pq} ="):
                return True
        return False

    out_report = dict(report_parts)
    out_model = dict(model_parts)
    applied = []
    sorted_col_by_key = {}
    for sp in specs:
        vpath = sp.get("visual_path")
        dim_t = sp.get("dim_entity")
        dim_c = sp.get("dim_property")
        using_c = sp.get("using_property")
        agg = (sp.get("using_aggregation") or "").strip().lower()
        direction = sp.get("direction") or "Descending"
        if not (vpath and vpath in out_report and dim_t and dim_c and using_c
                and agg in ("countd", "cntd", "count", "cnt", "sum")):
            continue
        tpath = f"definition/tables/{dim_t}.tmdl"
        dim_tmdl = out_model.get(tpath)
        if not isinstance(dim_tmdl, str) or not _table_has_col(dim_tmdl, dim_c):
            continue
        key = (dim_t.lower(), dim_c.lower(), using_c.lower(), agg, direction)
        sorted_col = sorted_col_by_key.get(key)
        if sorted_col is None:
            sort_col = f"{dim_c} Sort"
            sorted_col = f"{dim_c} (Sorted)"
            if _table_has_col(dim_tmdl, sort_col) or _table_has_col(dim_tmdl, sorted_col):
                continue
            fact_match = None
            same_table_sort = (sp.get("using_entity") == dim_t and _table_has_col(dim_tmdl, using_c))
            if not same_table_sort:
                for ft, fc, tt, tc in edges:
                    cand = None
                    if tt == dim_t and tc != dim_c:
                        cand = (tc, ft, fc)
                    elif ft == dim_t and fc != dim_c:
                        cand = (fc, tt, tc)
                    if cand is None:
                        continue
                    pk, f_tbl, fk = cand
                    f_tmdl = out_model.get(f"definition/tables/{f_tbl}.tmdl")
                    if not isinstance(f_tmdl, str) or not _table_has_col(f_tmdl, using_c):
                        continue
                    if f_tbl == sp.get("using_entity"):
                        fact_match = cand
                        break
                    if fact_match is None:
                        fact_match = cand
            if not same_table_sort and fact_match is None:
                continue
            dt_q = "'" + dim_t.replace("'", "''") + "'"
            dc_q = "[" + dim_c.replace("]", "]]") + "]"
            uc_q = "[" + using_c.replace("]", "]]") + "]"
            sign = "-" if direction == "Descending" else ""
            col_meta_sort = _column_meta_from_model(out_model)
            sort_tmdl_type = "int64"
            if same_table_sort:
                f_tbl = dim_t
                ft_q = dt_q
                row_filter_expr = f"FILTER({dt_q}, {dt_q}{dc_q} = __nm)"
                if agg in ("countd", "cntd"):
                    sort_dax = (
                        f"VAR __nm = {dt_q}{dc_q} "
                        f"VAR __n = COUNTROWS(DISTINCT(SELECTCOLUMNS("
                        f"FILTER({dt_q}, {dt_q}{dc_q} = __nm && NOT ISBLANK({dt_q}{uc_q})), "
                        f"\"__v\", {dt_q}{uc_q}))) "
                        f"RETURN IF(ISBLANK(__n) || __n = 0, 999999999, {sign}__n)"
                    )
                elif agg in ("count", "cnt"):
                    sort_dax = (
                        f"VAR __nm = {dt_q}{dc_q} "
                        f"VAR __n = COUNTROWS(FILTER({dt_q}, {dt_q}{dc_q} = __nm && NOT ISBLANK({dt_q}{uc_q}))) "
                        f"RETURN IF(ISBLANK(__n) || __n = 0, 999999999, {sign}__n)"
                    )
                else:
                    u_dt = str((col_meta_sort.get((f_tbl.lower(), using_c.lower())) or {}).get("dataType") or "").lower()
                    if u_dt in ("double", "decimal"):
                        sort_tmdl_type = "double"
                    sort_dax = (
                        f"VAR __nm = {dt_q}{dc_q} "
                        f"VAR __n = SUMX({row_filter_expr}, {dt_q}{uc_q}) "
                        f"RETURN IF(ISBLANK(__n), 999999999, {sign}__n)"
                    )
            else:
                pk, f_tbl, fk = fact_match
                pk_q = "[" + pk.replace("]", "]]") + "]"
                ft_q = "'" + f_tbl.replace("'", "''") + "'"
                fk_q = "[" + fk.replace("]", "]]") + "]"
                # Group across ALL rows of dim sharing the same display value `[dim_c]` so duplicate
                # dimension keys (e.g. two Salesforce Program IDs both named "Job Training") receive
                # the exact same sort value -> guaranteed 1-to-1 sortByColumn with zero column split.
                ids_var = (f"VAR __nm = {dt_q}{dc_q} "
                           f"VAR __ids = SELECTCOLUMNS(FILTER({dt_q}, {dt_q}{dc_q} = __nm), \"__k\", {dt_q}{pk_q}) ")
                if agg in ("countd", "cntd"):
                    sort_dax = (ids_var
                                + f"VAR __n = COUNTROWS(DISTINCT(SELECTCOLUMNS("
                                  f"FILTER({ft_q}, {ft_q}{fk_q} IN __ids && NOT ISBLANK({ft_q}{uc_q})), "
                                  f"\"__v\", {ft_q}{uc_q}))) "
                                  f"RETURN IF(ISBLANK(__n) || __n = 0, 999999999, {sign}__n)")
                elif agg in ("count", "cnt"):
                    # Tableau COUNT([field]) counts non-null values (not all rows).
                    sort_dax = (ids_var
                                + f"VAR __n = COUNTROWS(FILTER({ft_q}, {ft_q}{fk_q} IN __ids && NOT ISBLANK({ft_q}{uc_q}))) "
                                  f"RETURN IF(ISBLANK(__n) || __n = 0, 999999999, {sign}__n)")
                else:
                    u_dt = str((col_meta_sort.get((f_tbl.lower(), using_c.lower())) or {}).get("dataType") or "").lower()
                    if u_dt in ("double", "decimal"):
                        sort_tmdl_type = "double"
                    sort_dax = (ids_var
                                + f"VAR __n = SUMX(FILTER({ft_q}, {ft_q}{fk_q} IN __ids), {ft_q}{uc_q}) "
                                  f"RETURN IF(ISBLANK(__n), 999999999, {sign}__n)")
            sort_block = _tg.generate_calc_column_tmdl(
                sort_col,
                f"matrix column computed-sort key for '{sp.get('worksheet')}' (refresh-time static)",
                dax=sort_dax,
                tmdl_type=sort_tmdl_type,
                is_hidden=True,
            )
            sorted_block = _tg.generate_calc_column_tmdl(
                sorted_col,
                f"sorted matrix column alias for '{sp.get('worksheet')}'",
                dax=f"{dt_q}{dc_q}",
                tmdl_type="string",
                is_hidden=True,
            )
            sort_col_q = f"'{sort_col}'" if any(ch in sort_col for ch in " ()[]'") else sort_col
            sb_lines = sorted_block.splitlines()
            for idx_s, sline in enumerate(sb_lines):
                if sline.strip().startswith("summarizeBy:"):
                    sb_lines.insert(idx_s + 1, f"\t\tsortByColumn: {sort_col_q}")
                    break
            sorted_block = "\n".join(sb_lines) + "\n"
            out_model[tpath] = _tg.enrich_table_tmdl(dim_tmdl, calc_columns=sort_block + "\n" + sorted_block)
            sorted_col_by_key[key] = sorted_col

        # Rebind the pivotTable's Columns projection from dim_c -> sorted_col (keeping displayName).
        try:
            j = json.loads(out_report[vpath])
        except Exception:
            continue
        col_projs = ((((j.get("visual") or {}).get("query") or {}).get("queryState") or {}).get("Columns") or {}).get("projections") or []
        rebound_any = False
        for p in col_projs:
            col_expr = (p.get("field") or {}).get("Column")
            if (isinstance(col_expr, dict)
                    and ((col_expr.get("Expression") or {}).get("SourceRef") or {}).get("Entity") == dim_t
                    and col_expr.get("Property") == dim_c):
                col_expr["Property"] = sorted_col
                p["queryRef"] = f"{dim_t}.{sorted_col}"
                p.setdefault("displayName", dim_c)
                rebound_any = True
        if rebound_any:
            out_report[vpath] = json.dumps(j, indent=2)
            applied.append({
                "table": dim_t, "column": dim_c, "sorted_column": sorted_col,
                "sort_column": f"{dim_c} Sort", "static_refresh_sort": True,
            })

    if not applied:
        return report_parts, model_parts, []
    try:
        _tg.stabilize_lineage_tags(out_model)
    except AttributeError:
        pass
    return out_report, out_model, applied


def _wcag_srgb_luminance(rgb):
    """WCAG 2.1 relative luminance for an ``(r, g, b)`` tuple in ``[0.0, 1.0]``."""
    def _lin(c):
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    return 0.2126 * _lin(rgb[0]) + 0.7152 * _lin(rgb[1]) + 0.0722 * _lin(rgb[2])


def _wcag_contrast_ratio(l1, l2):
    hi, lo = (l1, l2) if l1 >= l2 else (l2, l1)
    return (hi + 0.05) / (lo + 0.05)


def _hex_to_rgb01(hex_str):
    if not isinstance(hex_str, str):
        return None
    s = hex_str.strip().strip("'\"").lstrip("#")
    if len(s) != 6:
        return None
    try:
        return (int(s[0:2], 16) / 255.0, int(s[2:4], 16) / 255.0, int(s[4:6], 16) / 255.0)
    except ValueError:
        return None


def _heatmap_contrast_crossover(min_hex, max_hex, *, dark_hex="#222222", light_hex="#FFFFFF"):
    """Exact fractional crossover ``t* in (0, 1)`` along Power BI's linear sRGB ramp
    ``C(t) = (1 - t) * min_hex + t * max_hex`` where ``light_hex`` achieves higher WCAG contrast
    than ``dark_hex``. Returns ``None`` when ``min_hex`` and ``max_hex`` prefer the same foreground
    or either hex is invalid (fail-closed)."""
    c0, c1 = _hex_to_rgb01(min_hex), _hex_to_rgb01(max_hex)
    cd, cl = _hex_to_rgb01(dark_hex), _hex_to_rgb01(light_hex)
    if not (c0 and c1 and cd and cl):
        return None
    ld, ll = _wcag_srgb_luminance(cd), _wcag_srgb_luminance(cl)
    l0, l1 = _wcag_srgb_luminance(c0), _wcag_srgb_luminance(c1)
    # Require a light-to-dark ramp where min prefers dark text and max prefers light text.
    if _wcag_contrast_ratio(l0, ld) <= _wcag_contrast_ratio(l0, ll):
        return None
    if _wcag_contrast_ratio(l1, ll) <= _wcag_contrast_ratio(l1, ld):
        return None
    lo, hi = 0.0, 1.0
    for _ in range(24):
        mid = 0.5 * (lo + hi)
        cm = (c0[0] + (c1[0] - c0[0]) * mid,
              c0[1] + (c1[1] - c0[1]) * mid,
              c0[2] + (c1[2] - c0[2]) * mid)
        lm = _wcag_srgb_luminance(cm)
        if _wcag_contrast_ratio(lm, ll) >= _wcag_contrast_ratio(lm, ld):
            hi = mid
        else:
            lo = mid
    return round(0.5 * (lo + hi), 4)


def _apply_heatmap_contrast_font_colors(report_parts, model_parts):
    """Upgrade dark-fill sequential heatmap ``fontColor`` FillRules on ``pivotTable`` / ``tableEx``
    visuals from continuous 3-stop gradients (which interpolate through low-contrast mid-gray on
    mid-high cells) to crisp binary WCAG-threshold DAX Field-Value color measures (``#222222`` on
    light fills, ``#FFFFFF`` on dark fills).

    Runs after ``_apply_row_predicate_wrapped_measures`` and ``_apply_matrix_column_sorts`` so it
    automatically inspects the live wrapped ``FillRule.Input`` expression and final sorted grouping
    columns. Fail-closed: visuals with unsupported inputs, non-dark ramps, or no grouping columns
    keep their existing ``fontColor`` untouched.
    """
    if not (isinstance(report_parts, dict) and isinstance(model_parts, dict)):
        return report_parts, model_parts, []
    measures_tmdl = model_parts.get("definition/tables/_Measures.tmdl")
    if not isinstance(measures_tmdl, str):
        return report_parts, model_parts, []
    try:
        from . import tmdl_generate as _tg
    except ImportError:
        import tmdl_generate as _tg

    col_meta = _column_meta_from_model(model_parts)
    existing_measures, _ = _model_object_names(model_parts)
    reserved_lower = set(existing_measures or ())
    out_report = dict(report_parts)
    out_model = dict(model_parts)
    measure_blocks = []
    upgraded = []

    for vpath, raw in list(out_report.items()):
        pn = str(vpath).replace("\\", "/")
        if not (pn.endswith("/visual.json") and "/visuals/" in pn and isinstance(raw, str)):
            continue
        if '"linearGradient2"' not in raw or '"backColor"' not in raw:
            continue
        try:
            j = json.loads(raw)
        except (TypeError, ValueError):
            continue
        vis = j.get("visual") or {}
        vtype = vis.get("visualType")
        if vtype not in ("pivotTable", "tableEx"):
            continue
        vals_obj = (vis.get("objects") or {}).get("values")
        if not isinstance(vals_obj, list):
            continue
        qs = ((vis.get("query") or {}).get("queryState")) or {}
        # Collect grouping columns by table (preserving sortByColumn companions for ALLSELECTED).
        group_by_tbl = {}
        role_list = ("Rows", "Columns") if vtype == "pivotTable" else ("Values",)
        for role in role_list:
            for p in ((qs.get(role) or {}).get("projections") or []):
                col_expr = (p.get("field") or {}).get("Column")
                if not isinstance(col_expr, dict):
                    continue
                ent = ((col_expr.get("Expression") or {}).get("SourceRef") or {}).get("Entity")
                prop = col_expr.get("Property")
                if not (ent and prop):
                    continue
                cols = group_by_tbl.setdefault(ent, [])
                if prop not in cols:
                    cols.append(prop)
                sbc = (col_meta.get((ent.lower(), prop.lower())) or {}).get("sortByColumn")
                if sbc and sbc not in cols:
                    cols.append(sbc)
        if not group_by_tbl:
            continue

        # Build ALLSELECTED / CROSSJOIN cell-scope table expression.
        all_sel_parts = []
        for ent, cols in group_by_tbl.items():
            tref = _dax_table_ref(ent)
            col_refs = ", ".join(f"{tref}[{c.replace(']', ']]')}]" for c in cols)
            all_sel_parts.append(f"ALLSELECTED({col_refs})")
        cells_base = all_sel_parts[0] if len(all_sel_parts) == 1 else f"CROSSJOIN({', '.join(all_sel_parts)})"

        changed = False
        for entry in vals_obj:
            if not isinstance(entry, dict):
                continue
            props = entry.get("properties")
            if not isinstance(props, dict):
                continue
            bc_fr = (((props.get("backColor") or {}).get("solid") or {}).get("color") or {}).get("expr")
            fr = (bc_fr or {}).get("FillRule") if isinstance(bc_fr, dict) else None
            if not isinstance(fr, dict):
                continue
            lg2 = (fr.get("FillRule") or {}).get("linearGradient2")
            if not isinstance(lg2, dict):
                continue
            min_hex = (((lg2.get("min") or {}).get("color") or {}).get("Literal") or {}).get("Value")
            max_hex = (((lg2.get("max") or {}).get("color") or {}).get("Literal") or {}).get("Value")
            t_star = _heatmap_contrast_crossover(min_hex, max_hex)
            if t_star is None:
                continue
            inp = fr.get("Input")
            val_dax = _projection_base_dax(inp) if isinstance(inp, dict) else None
            if not val_dax:
                continue
            # Wrap aggregations in CALCULATE inside iterators so row context transitions cleanly.
            iter_dax = val_dax if val_dax.startswith("[") else f"CALCULATE({val_dax})"
            null_strat = ((((lg2.get("nullColoringStrategy") or {}).get("strategy") or {})
                           .get("Literal") or {}).get("Value") or "").strip("'\"")
            lo_expr = (f"MIN(0, MINX(__cells, {iter_dax}))"
                       if null_strat == "asZero" else f"MINX(__cells, {iter_dax})")
            dax = (
                f"VAR __v = {val_dax} "
                f"VAR __cells = FILTER({cells_base}, NOT ISBLANK({iter_dax})) "
                f"VAR __hi = MAXX(__cells, {iter_dax}) "
                f"VAR __lo = {lo_expr} "
                f"RETURN IF(ISBLANK(__v) || ISBLANK(__hi) || __hi <= __lo, \"#222222\", "
                f"IF(DIVIDE(__v - __lo, __hi - __lo) >= {t_star}, \"#FFFFFF\", \"#222222\"))"
            )
            base_lbl = (j.get("name") or "Heatmap").strip()
            mname = _unique_swap_measure_name(f"{base_lbl} Contrast Font", "", reserved_lower)
            measure_blocks.append(_tg.generate_measure_tmdl(
                mname,
                f"WCAG threshold heatmap font contrast (t*={t_star}) for '{base_lbl}'",
                dax,
                translated_by="deterministic (WCAG heatmap font contrast)"))
            props["fontColor"] = {
                "solid": {
                    "color": {
                        "expr": {
                            "Measure": {
                                "Expression": {"SourceRef": {"Entity": "_Measures"}},
                                "Property": mname,
                            }
                        }
                    }
                }
            }
            changed = True
            upgraded.append({"visual": j.get("name"), "measure": mname, "threshold": t_star})

        if changed:
            out_report[vpath] = json.dumps(j, indent=2)

    if not measure_blocks:
        return report_parts, model_parts, []
    out_model["definition/tables/_Measures.tmdl"] = _append_measure_blocks_to_measures_table(
        measures_tmdl, measure_blocks)
    try:
        _tg.stabilize_lineage_tags(out_model)
    except AttributeError:
        pass
    return out_report, out_model, upgraded


def _date_binding_from_model(res_report):
    """Derive the report binder's ``date_binding`` from the model build's date-table report.

    Purely a CONSUMER of facts the datasource-migration build already produced (it never re-detects
    dates): the marked Date table name and which fact date column the calendar relates to ACTIVELY
    (``assemble_model._select_primary_date`` refuses to guess when ambiguous, so ``active`` is empty
    then). Returns ``None`` when there is no usable marked Date table or no active date -- the report
    then keeps binding date axes to the source column (warn-never-wrong). ``grain_columns`` is left
    to the binder's standard calendar-column default, so the contract stays minimal.

    **Per-island models** (several datasources -> one calendar each) report ``islands`` instead of a
    single ``table``, so this used to fall straight through the ``dr.get("table")`` gate and return
    ``None`` -- disabling date binding for the whole workbook. Measured cost of that: 0073 went 6 -> 0
    calendar-bound refs, 0088 5 -> 0, 0079 1 -> 0; the axes still rendered correct values on the
    fact's own column, but lost the calendar hierarchy entirely. Those models now emit ``by_island``:
    the datasource CAPTION -> that island's calendar + keys. A resolved report field carries its own
    ``datasource`` (the same caption), so the binder can send each pill to its own island's calendar.
    """
    dr = (res_report or {}).get("date_table") or {}
    if dr.get("generated") and dr.get("per_island") and dr.get("islands"):
        return _per_island_date_binding(dr)
    if not (dr.get("generated") and dr.get("mark_as_date") and dr.get("table")):
        return None
    return _single_calendar_date_binding(dr)


def _per_island_date_binding(dr):
    """``date_binding`` for a model with one calendar per datasource island.

    Keyed on the ISLAND (datasource caption), because that is the one identifier both sides share: a
    resolved report field carries ``datasource``, and the model build tags each relation with
    ``source_datasource``.

    Keying on the workbook RELATION NAME instead was tried and is wrong -- measured, not reasoned:
    ``pmdm__ProgramEngagement__c`` exists in all four Salesforce islands, so the key collides, and
    resolving the collision "first wins" bound an **Intake** pill to the **Service Delivery**
    calendar. That is a cross-island rebind onto a calendar with no active join to the fact: every
    bucket returns the grand total, which is precisely the flat series this split exists to remove.

    The flat single-calendar keys are kept for the first island so a consumer reading ``date_table``
    still sees something coherent, but the binder prefers ``by_island`` and DECLINES when a pill's
    datasource is unknown -- binding it to an arbitrary island would reintroduce the same defect.
    """
    by_island = {}
    first = None
    for isl in dr.get("islands") or []:
        if not (isl.get("mark_as_date") and isl.get("table")):
            continue
        one = _single_calendar_date_binding(isl)
        if one is None:
            continue
        if first is None:
            first = one
        key = (isl.get("island") or "").strip().lower()
        if key:
            by_island[key] = one
    if first is None:
        return None
    out = dict(first)
    out["by_island"] = by_island
    return out


def _single_calendar_date_binding(dr):
    """The original single-calendar derivation, unchanged, reused per island."""
    rels = [r for r in (dr.get("relationships") or []) if r.get("column")]
    active = [r["column"] for r in rels if r.get("active")]
    if not active:
        return None
    # ``ambiguous_keys``: date columns that are ACTIVE on one table and NOT active on another table
    # that also carries them. The binder identifies a date pill by column name (the field's entity is
    # still the workbook's relation name at that point, not the model's table), so for these it
    # cannot tell "the fact that owns the active relationship" from "a different fact with the same
    # column name". Rebinding the wrong one onto the calendar produces a flat time series, so they
    # are named here and declined there. Additive: absent when no name is contested.
    #
    # The contested population is EVERY table carrying the column, not just the tables that received
    # a date relationship. A table the calendar SKIPPED -- a pure dimension, or one that never landed
    # -- has no relationship at all, so it never appears in ``rels``; keying the guard on ``rels``
    # alone therefore left invisible exactly the case the guard exists to catch, because "no
    # relationship" is a stronger version of "inactive relationship", not an exemption from it.
    # ``unrelated_date_columns`` (from ``assemble_model._build_date_dimension``) supplies them.
    # Measured on Salesforce NPSP: ``caseman__Intake__c`` is a pure dim carrying ``CreatedDate``,
    # which is active on three other tables, and its Month axis rebound to ``Date[Month Start]`` on a
    # table the calendar cannot filter -- one visual rendering the grand total in every bucket.
    act_names = {(c or "").strip().lower() for c in active}
    inact_names = {(r["column"] or "").strip().lower()
                   for r in rels if not r.get("active")}
    inact_names |= {(u.get("column") or "").strip().lower()
                    for u in (dr.get("unrelated_date_columns") or ())
                    if isinstance(u, dict) and u.get("column")}
    contested = act_names & inact_names
    ambiguous = sorted(
        {r["column"] for r in rels
         if (r["column"] or "").strip().lower() in contested})
    out = {"date_table": dr["table"], "active_keys": active, "key_column": "Date"}
    if ambiguous:
        out["ambiguous_keys"] = ambiguous
    return out


def _measure_binding_from_model(res_report, param_binding=None):
    """Derive the report binder's ``measure_binding`` from the model build's calc->measure facts.

    Pure CONSUMER of the datasource-migration report (it never re-translates a calc): it shapes the
    model build's own calc->measure identity into the ``{"measures": {key: entry}}`` map that
    ``twb_to_pbir._lookup_measure_binding`` reads, so a workbook-local calc / quick-table-calc pill
    the model emitted as a named ``_Measures`` measure rebinds to that real measure -- deterministic
    and token-keyed (the locked model<->viz contract). Each ``entry`` carries ``model_table`` +
    ``measure_name`` + ``status``; the consumer binds ONLY a translated / assisted-approved entry and
    degrades-and-warns on anything else.

    Two sources, in priority:
      1. ``report["calc_bindings"]`` -- the model build's consolidated index keyed by BOTH the calc
         instance token (``pcdf:usr:Calculation_*:qk``) and the bare calc id / caption. Passed
         through verbatim so the join token is byte-identical to what the model stamped (never
         re-derived here).
      2. otherwise, per-measure ``source`` tags on ``report["measures"]`` rows (a pre-``calc_bindings``
         shape): only rows that carry an explicit ``calc_instance_token`` / ``calc_id`` /
         ``field_caption`` are keyed, so plain ``<column>`` calcs keep their existing caption-based
         ``_Measures`` binding untouched.

    ``field_swaps`` carries native measure swaps that the report picker actually controls.
    ``value_picker_conflicts`` names scalar parameters whose picker was replaced by a fact slicer.
    An existing model object is not proof of control: these picker tables are disconnected.
    """
    rr = res_report or {}
    index = rr.get("calc_bindings")
    entries = ({k: v for k, v in index.items() if k and isinstance(v, dict)}
               if isinstance(index, dict) else {})
    if not entries:
        for row in rr.get("measures") or []:
            if not isinstance(row, dict):
                continue
            name = row.get("measure")
            src = row.get("source")
            if not name or not isinstance(src, dict):
                continue
            entry = {"model_table": src.get("model_table") or "_Measures",
                     "measure_name": name, "status": row.get("status")}
            for key in (src.get("calc_instance_token"), src.get("calc_id"), src.get("field_caption")):
                if key:
                    entries.setdefault(key, entry)

    specs = [s for s in (rr.get("field_parameters") or {}).get("specs") or []
             if s.get("role") == "measure" and s.get("entries")]
    def key(name):
        return (name or "").strip().strip("[]").strip().casefold()

    pickers = {key(k): v for k, v in ((param_binding or {}).get("slicers") or {}).items()}
    params = (rr.get("model_manifest") or {}).get("parameters") or []
    ids_by_caption = {key(p.get("name")): key(p.get("internal_name"))
                      for p in params}
    out = {"measures": entries}
    conflicts = set()
    for p in params:
        p_id, caption = key(p.get("internal_name")), key(p.get("name"))
        actual = pickers.get(p_id)
        expected = p.get("picker") or {}
        if (p.get("kind") == "value" and actual and expected
                and (actual.get("table"), actual.get("column")) != (expected.get("table"), expected.get("column"))):
            conflicts.update(k for k in (p_id, caption) if k)
    if conflicts:
        out["value_picker_conflicts"] = sorted(conflicts)
    if not specs:
        return out if entries or conflicts else None

    field_swaps = []
    for spec in specs:
        controller = key(spec.get("controller"))
        picker = pickers.get(controller) or pickers.get(ids_by_caption.get(controller)) or {}
        if (picker.get("table"), picker.get("column")) == (spec["table_name"], spec["display_col"]):
            field_swaps.append(spec)
    out["field_swaps"] = field_swaps
    return out


def _parse_tmdl_columns(content):
    """Parse a TMDL table part into ``(table_name, [(column_name, is_calc), ...])``.

    ``is_calc`` marks a column materialised from a Tableau CALCULATED FIELD (a dimension calc), as
    opposed to a raw ``sourceColumn`` passthrough or a model-generated calendar column. Two shapes
    qualify (mirroring how the datasource build emits calc columns):
      * a DAX calculated column (``column X = <expr>``) that ALSO carries an
        ``annotation TableauFormula`` -- the stamp the build puts on every translated Tableau calc.
        Requiring that annotation EXCLUDES model-generated Date/calendar calc columns (``Year =
        YEAR(...)`` etc., which carry no TableauFormula) while INCLUDING real Tableau calc dimensions.
      * a VISIBLE field-parameter / picker column in a ``= calculated`` partition whose
        ``sourceColumn`` is a ``[Value...]`` slot (e.g. a ``Choose Date`` date picker); its hidden
        helper columns (Fields/Order) are excluded by the ``not hidden`` guard.
    Returns ``("", [])`` for a part that declares no table (relationships/model/expressions/culture).
    Pure text parse; never raises.
    """
    if not isinstance(content, str) or not content:
        return "", []
    tm = re.search(r"(?m)^[^\S\n]*table[^\S\n]+(?:'([^']+)'|(\S+))", content)
    table = (tm.group(1) or tm.group(2)) if tm else ""
    if not table:
        return "", []
    calc_partition = bool(re.search(r"(?m)^[^\S\n]*partition\b.*=[^\S\n]*calculated\b", content))
    col_re = re.compile(r"(?m)^[^\S\n]*column[^\S\n]+(?:'([^']+)'|([^\s=]+))([^\S\n]*=)?")
    matches = list(col_re.finditer(content))
    cols = []
    for i, mm in enumerate(matches):
        cname = mm.group(1) or mm.group(2)
        has_expr = bool(mm.group(3))
        end = matches[i + 1].start() if i + 1 < len(matches) else len(content)
        block = content[mm.start():end]
        hidden = bool(re.search(r"(?m)^[^\S\n]*isHidden\b", block))
        tabformula = (
            "annotation TableauFormula" in block
            or "annotation TableauSet" in block
            or "annotation TableauGroup" in block
            or "annotation TableauBin" in block
        )
        value_src = bool(re.search(r"(?m)^[^\S\n]*sourceColumn:[^\S\n]*\[?Value", block))
        is_calc = (has_expr and tabformula) or (calc_partition and value_src and not hidden)
        if cname:
            cols.append((cname, is_calc))
    return table, cols


def _viz_accepts(viz, name):
    """Does this viz stage accept keyword ``name``?

    ``_attach_workbook_pbip`` takes an INJECTED ``viz`` callable, and a test (or an older stage)
    supplies one raw -- NOT wrapped by ``_viz_adapter``, which is where the capability checks
    normally live. Passing a kwarg such a callable does not declare raises ``TypeError``, the caller
    swallows it, and the whole rebind pass is silently skipped: a new optional binding turns into a
    LOST re-run rather than an error. So the call site inspects too. ``**kwargs`` counts as accepting.
    """
    try:
        import inspect
        sig = inspect.signature(viz)
    except (TypeError, ValueError):
        return False
    params = sig.parameters
    if name in params:
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def _region_binding_from_model(model_parts):
    """``{table: {source_column_lower: region_column}}`` read from the BUILT model's TMDL parts.

    Peer of :func:`_column_binding_from_model`, derived the same way and for the same reason: from
    what the model ACTUALLY EMITTED, never from an intention. An azureMap choropleth binds its
    Location to the normalising region column only when that column is literally present in the
    shipped TMDL, so a report can never reference a column this build did not write -- a dangling
    reference errors the WHOLE visual, which is a worse failure than the blank map being repaired.

    The source column must live on the same table, so a name-shaped coincidence cannot bind.
    Returns ``None`` when the model emitted none, leaving the binder's standing resolution and the
    emitted report byte-for-byte unchanged.
    """
    if not isinstance(model_parts, dict) or not model_parts:
        return None
    try:
        from . import assemble_model as _am
    except ImportError:
        import assemble_model as _am
    suffix = getattr(_am, "REGION_COLUMN_SUFFIX", " (Region)")
    out = {}
    for path, content in model_parts.items():
        p = str(path).replace("\\", "/")
        if not (isinstance(content, str) and p.endswith(".tmdl")):
            continue
        table, cols = _parse_tmdl_columns(content)
        if not table:
            continue
        present = {(c or "").casefold() for c, _is_calc in cols}
        for cname, _is_calc in cols:
            if not (cname and cname.endswith(suffix)):
                continue
            source = cname[: -len(suffix)].strip()
            if source and source.casefold() in present:
                out.setdefault(table, {})[source.casefold()] = cname
    return out or None


def _month_trunc_binding_from_model(model_parts):
    """``{table: {source_column_lower: month_column}}`` read from the BUILT model's TMDL parts.

    Peer of :func:`_region_binding_from_model`: discovers materialized ``<col> (Month)`` companion
    columns from the shipped TMDL so ``twb_to_pbir`` only binds unbound ``Month-Trunc`` pills to a
    column that genuinely exists in the model.
    """
    if not isinstance(model_parts, dict) or not model_parts:
        return None
    try:
        from . import assemble_model as _am
    except ImportError:
        import assemble_model as _am
    suffix = getattr(_am, "MONTH_TRUNC_COLUMN_SUFFIX", " (Month)")
    out = {}
    for path, content in model_parts.items():
        p = str(path).replace("\\", "/")
        if not (isinstance(content, str) and p.endswith(".tmdl")):
            continue
        table, cols = _parse_tmdl_columns(content)
        if not table:
            continue
        present = {(c or "").casefold() for c, _is_calc in cols}
        for cname, _is_calc in cols:
            if not (cname and cname.endswith(suffix)):
                continue
            source = cname[: -len(suffix)].strip()
            if source and source.casefold() in present:
                out.setdefault(table, {})[source.casefold()] = cname
    return out or None


def _parse_tmdl_column_type_sets(content):
    """Parse a TMDL table part into ``(table_name, boolean_cols, stub_cols, live_cols)``.

    Inspects every column block bounded cleanly at the table-member indentation level (so trailing
    ``measure`` / ``partition`` / ``annotation`` blocks never bleed into the final column):
      * ``stub_cols``: calculated columns whose expression is an inert ``BLANK()`` stub (tolerant
        of comments and inner whitespace like ``BLANK( )``).
      * ``live_cols``: all non-stub columns declared on the table.
      * ``boolean_cols``: non-stub columns declaring explicit ``dataType: boolean`` (covers
        deterministically-translated boolean calculated columns, Tableau Set columns, and physical
        boolean source columns).
    """
    if not isinstance(content, str) or not content:
        return "", [], [], []
    tm = re.search(r"(?m)^[^\S\n]*table[^\S\n]+(?:'((?:[^']|'')*)'|(\S+))", content)
    if not tm:
        return "", [], [], []
    table = tm.group(1).replace("''", "'") if tm.group(1) is not None else tm.group(2)
    if not table:
        return "", [], [], []
    member_re = re.compile(
        r"(?m)^(?P<indent>[^\S\n]+)(?P<kind>column|measure|hierarchy|partition|annotation|calculationGroup)\b"
    )
    members = list(member_re.finditer(content))
    if not members:
        return table, [], [], []
    top_indent = min(len(m.group("indent")) for m in members)
    top_members = [m for m in members if len(m.group("indent")) == top_indent]
    col_hdr_re = re.compile(
        r"^[^\S\n]+column[^\S\n]+(?:'((?:[^']|'')*)'|([^\s=]+))(?:[^\S\n]*=(.*))?$"
    )
    prop_re = re.compile(
        r"^[^\S\n]+(?:dataType:|formatString:|lineageTag:|summarizeBy:|sortByColumn:|sourceColumn:|type:|isHidden\b|isKey\b|isNameInferred\b|annotation\b|displayFolder:|description:|extendedProperty\b)"
    )
    boolean_cols, stub_cols, live_cols = [], [], []
    for i, mm in enumerate(top_members):
        if mm.group("kind") != "column":
            continue
        end = top_members[i + 1].start() if i + 1 < len(top_members) else len(content)
        block = content[mm.start():end]
        lines = block.splitlines()
        if not lines:
            continue
        hm = col_hdr_re.match(lines[0])
        if not hm:
            continue
        cname = hm.group(1).replace("''", "'") if hm.group(1) is not None else hm.group(2)
        if not cname:
            continue
        rhs = hm.group(3)
        is_stub = False
        if rhs is not None:
            expr_lines = [rhs]
            for ln in lines[1:]:
                if not ln.strip():
                    continue
                if prop_re.match(ln):
                    break
                expr_lines.append(ln)
            expr_text = "\n".join(expr_lines)
            try:
                from . import assemble_model as _am
            except ImportError:
                import assemble_model as _am
            cleaned = _am._strip_dax_comments(expr_text).strip().upper()
            if re.fullmatch(r"BLANK\s*\(\s*\)", cleaned):
                is_stub = True
        if is_stub:
            stub_cols.append(cname)
            continue
        live_cols.append(cname)
        dm = re.search(r"(?m)^[^\S\n]+dataType:[^\S\n]*(\S+)[^\S\n]*$", block)
        if dm and dm.group(1).strip().lower() == "boolean":
            boolean_cols.append(cname)
    return table, boolean_cols, stub_cols, live_cols


def _parse_tmdl_column_types(content):
    """Parse a TMDL table part into ``(table_name, boolean_cols, stub_cols)``."""
    table, boolean_cols, stub_cols, _live_cols = _parse_tmdl_column_type_sets(content)
    return table, boolean_cols, stub_cols


def _column_binding_from_model(model_parts):
    """Derive the report binder's ``column_binding`` from the BUILT model's TMDL parts.

    Pure CONSUMER of the model the datasource build just emitted (``res["parts"]``): it reads every
    table part, finds the columns materialised from Tableau CALCULATED FIELDS that are DIMENSIONS
    (see :func:`_parse_tmdl_columns`), and shapes them into the ``{"columns": {name_lower: {"table",
    "column"}}}`` manifest ``twb_to_pbir._lookup_column_binding`` reads. So a calc DIMENSION pill on
    a crosstab axis binds to the REAL model table+column (e.g. ``Sheet1[Director]``, ``'Choose
    Date'[Choose Date]``) instead of the datasource-caption fallback -- which is what keeps a
    calc-dimension crosstab a matrix bound to real fields, not an empty/mis-bound one.

    Also carries additive TMDL-verified type sets when non-empty:
      * ``boolean_columns``: ``[[table, column], ...]`` for live (non-stub) columns with explicit
        ``dataType: boolean`` -- allows applied boolean worksheet filters to bind safely with
        bare ``true``/``false`` literals instead of guessing.
      * ``stub_columns``: ``[[table, column], ...]`` for ``= BLANK()`` stub columns -- forces
        applied filters (including null-exclude) to fail closed rather than blanking a visual.
      * ``live_columns``: ``[[table, column], ...]`` for all positively confirmed non-stub columns
        in the shipped TMDL -- lets pure null-exclude filters verify non-stub status positively.

    A calc name that resolves to more than one ``(table, column)`` is AMBIGUOUS and skipped (warn-
    never-wrong: better the caption fallback than a wrong-table bind). Returns ``None`` when the model
    materialised no such calc column (and no boolean/stub metadata), so the report keeps its standing
    resolution (byte-unchanged).
    """
    if not isinstance(model_parts, dict) or not model_parts:
        return None
    targets = {}
    boolean_cols = set()
    stub_cols = set()
    live_cols = set()
    for path, content in model_parts.items():
        p = str(path).replace("\\", "/")
        if not (isinstance(content, str) and p.endswith(".tmdl")):
            continue
        table, cols = _parse_tmdl_columns(content)
        if table:
            for cname, is_calc in cols:
                if is_calc and cname:
                    targets.setdefault(cname.lower(), set()).add((table, cname))
        t_meta, bcols, scols, lcols = _parse_tmdl_column_type_sets(content)
        if t_meta:
            for bc in bcols:
                boolean_cols.add((t_meta, bc))
            for sc in scols:
                stub_cols.add((t_meta, sc))
            for lc in lcols:
                live_cols.add((t_meta, lc))
    columns = {}
    for low, tset in targets.items():
        if len(tset) == 1:
            tbl, col = next(iter(tset))
            columns[low] = {"table": tbl, "column": col}
    if not columns and not boolean_cols and not stub_cols:
        return None
    out = {"columns": columns}
    if boolean_cols:
        out["boolean_columns"] = [list(pair) for pair in sorted(boolean_cols)]
    if stub_cols:
        out["stub_columns"] = [list(pair) for pair in sorted(stub_cols)]
    if live_cols:
        out["live_columns"] = [list(pair) for pair in sorted(live_cols)]
    return out


def _row_count_binding_from_model(res_report):
    """Derive the report binder's ``row_count_binding`` from the model build's COUNTROWS facts.

    Pure CONSUMER of the datasource-migration report (it never re-derives a count). A dashboard's
    implicit object-id ``COUNT(*)`` pill (e.g. the pilot's ``COUNT(Orders)`` line value) carries NO
    calc token, so it must bind by FACT TABLE rather than by a calc id -- a channel distinct from
    ``measure_binding``. Once the model build lowers an object-id count to a ``COUNTROWS('<fact>')``
    measure (the g1 lowering) and surfaces it, this shapes that fact into the binder's
    ``row_count_binding`` (the ``twb_to_pbir._row_count_measure_target`` contract):
    ``{"measures": {<table>: {"entity", "measure"}}, "default": {"entity", "measure"}}``. An
    ``object_id`` count binds ONLY on its own table (never via ``default`` -- it names a specific
    fact); the legacy single-fact ``numrec`` count binds via ``default``.

    Two sources, in priority (both additive; passed through, never re-derived):
      1. ``report["row_count_binding"]`` -- already in the consumer shape; normalised + passed
         through verbatim so the table->measure identity is byte-identical to what the model emitted.
      2. ``report["row_count_measures"]`` -- a convenience ``{<table>: {entity, measure}}`` (or
         ``{<table>: "<measure name>"}``) map plus an optional ``"default"``; normalised to the
         shape above (a bare name defaults to the ``_Measures`` table).
      3. ``report["model_manifest"]["row_count"]`` -- the same fact-table -> COUNTROWS-measure
         mapping when the model build surfaces it nested inside its additive ``model_manifest``
         (either the nested ``{"measures": {...}, "default": {...}}`` shape or a flat
         ``{<table>: target}`` map). A scalar / non-mapping value here (e.g. a diagnostic row total)
         is ignored -- only real table->measure targets bind, so this is safe regardless of shape.

    Returns ``None`` when the model exposed no row-count measure, so the report keeps its precise
    "implicit row count ... left unbound" warning (warn-never-wrong; byte-unchanged until a real
    measure exists -- on a model with no such fact this is a no-op).
    """
    rr = res_report or {}

    def _target(m):
        if isinstance(m, str):
            return {"entity": "_Measures", "measure": m} if m else None
        if not isinstance(m, dict):
            return None
        entity = m.get("entity") or m.get("model_table") or "_Measures"
        measure = m.get("measure") or m.get("measure_name")
        return {"entity": entity, "measure": measure} if measure else None

    def _shape(measures_map, default_val):
        measures = {}
        for table, m in (measures_map or {}).items():
            if table == "default":
                continue
            tv = _target(m)
            if table and tv:
                measures[table] = tv
        out = {}
        if measures:
            out["measures"] = measures
        dflt = _target(default_val)
        if dflt:
            out["default"] = dflt
        return out or None

    def _from_obj(obj):
        # Accept either the nested consumer shape ({"measures": {...}, "default": {...}}) or a flat
        # convenience map ({<table>: target, "default": target}). A non-dict (or a dict carrying no
        # bindable target) yields None, so an absent/scalar source is a clean no-op.
        if not isinstance(obj, dict) or not obj:
            return None
        if isinstance(obj.get("measures"), dict):
            return _shape(obj.get("measures"), obj.get("default"))
        return _shape(obj, obj.get("default"))

    for src in (rr.get("row_count_binding"),
                rr.get("row_count_measures"),
                (rr.get("model_manifest") or {}).get("row_count")):
        shaped = _from_obj(src)
        if shaped:
            break
    else:
        shaped = None

    # COLUMN targets, for the row-level constant the model landed as a calculated column of 1s
    # (``summarizeBy: sum``) rather than a COUNTROWS measure. Aggregating that column on the shelf
    # reproduces EVERY Tableau aggregation exactly (SUM -> n*k, AVG -> k, CNT -> n), which one
    # COUNTROWS measure cannot; without this the implicit-row-count channel finds no measure, warns
    # "left unbound", and the pill is DROPPED -- which took a matrix visual's last binding with it
    # and emitted a page-less report. Purely additive: measure targets keep absolute priority, so a
    # model that supplies COUNTROWS binds byte-identically to before.
    rcc = (rr.get("model_manifest") or {}).get("row_count_columns") or rr.get("row_count_columns")
    if isinstance(rcc, dict) and rcc:
        cols = {}
        for name, c in (rcc.get("columns") or {}).items():
            if isinstance(c, dict) and c.get("entity") and c.get("column"):
                cols[name] = {"entity": c["entity"], "column": c["column"]}
        dflt = rcc.get("default_column")
        if cols or isinstance(dflt, dict):
            shaped = dict(shaped or {})
            if cols:
                shaped["columns"] = cols
            if isinstance(dflt, dict) and dflt.get("entity") and dflt.get("column"):
                shaped["default_column"] = {"entity": dflt["entity"], "column": dflt["column"]}
    return shaped or None


def _strip_outer_parens(expr):
    s = (expr or "").strip()
    while len(s) >= 2 and s[0] == "(" and s[-1] == ")":
        depth = 0
        matched = True
        in_str = None
        for idx, ch in enumerate(s):
            if in_str:
                if ch == in_str:
                    in_str = None
                continue
            if ch in ("'", '"'):
                in_str = ch
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and idx != len(s) - 1:
                    matched = False
                    break
        if matched and depth == 0:
            s = s[1:-1].strip()
        else:
            break
    return s


def _split_top_level_or(expr):
    """Split ``expr`` on top-level ``OR`` keywords (outside parens and string literals)."""
    parts = []
    start = 0
    depth = 0
    in_str = None
    i = 0
    n = len(expr)
    while i < n:
        ch = expr[i]
        if in_str:
            if ch == in_str:
                in_str = None
            i += 1
            continue
        if ch in ("'", '"'):
            in_str = ch
            i += 1
            continue
        if ch == "(":
            depth += 1
            i += 1
            continue
        if ch == ")":
            depth = max(0, depth - 1)
            i += 1
            continue
        if (depth == 0 and expr[i:i + 2].upper() == "OR"
                and (i == 0 or not (expr[i - 1].isalnum() or expr[i - 1] == "_"))
                and (i + 2 == n or not (expr[i + 2].isalnum() or expr[i + 2] == "_"))):
            parts.append(expr[start:i].strip())
            i += 2
            start = i
            continue
        i += 1
    parts.append(expr[start:].strip())
    return parts


def _filter_param_target_field(formula, param_inner):
    """Return the SINGLE Tableau field caption a parameter is equated against in the standard
    "parameter-as-filter" idiom, or ``None`` for any other shape.

    Tableau's canonical "use a parameter as a filter" calc is a PURE boolean predicate comparing ONE
    dimension column to the parameter, optionally with an ``OR [Parameters].[P] = "All"`` escape
    that shows everything::

        IF [Region] = [Parameters].[P] OR [Parameters].[P] = "All" THEN TRUE END
        IF [Parameters].[P] = [Sub-Category] OR [Parameters].[P] = "All" THEN TRUE END

    ``param_inner`` is the (bracket-less) parameter name the formula references. Fails closed on
    any compound/non-equality formula: ``IF [Region] = [P] THEN [Sales] END`` (conditional value),
    ``[Category] = [P1] OR [Segment] = [P2]`` (multi-field OR), ``{FIXED ...}`` LODs, inequalities
    (``>=``/``<=``), or function wrappers (``YEAR([Order Date]) = [P]``) all return ``None`` so
    the parameter stays a disconnected scalar instead of hijacking a connected column slicer.
    """
    f = re.sub(r"//[^\n]*", "", formula or "").strip()
    pi = re.escape((param_inner or "").strip())
    if not f or not pi:
        return None
    f = _strip_outer_parens(f)
    m_if = re.fullmatch(
        r"IF\s+(.+?)\s+THEN\s+TRUE(?:\s+ELSE\s+FALSE)?\s+END",
        f, re.IGNORECASE | re.DOTALL)
    if m_if:
        f = _strip_outer_parens(m_if.group(1))
    param_ref = r"\[Parameters?\]\.\[" + pi + r"\]"
    pat_field_eq_param = re.compile(
        r"^\[(?!Parameters?\])([^\]]+)\]\s*=\s*" + param_ref + r"$", re.IGNORECASE)
    pat_param_eq_field = re.compile(
        r"^" + param_ref + r"\s*=\s*\[(?!Parameters?\])([^\]]+)\]$", re.IGNORECASE)
    pat_param_eq_lit = re.compile(
        r"^" + param_ref + r"\s*=\s*(?:\"[^\"]*\"|'[^']*')$", re.IGNORECASE)
    pat_lit_eq_param = re.compile(
        r"^(?:\"[^\"]*\"|'[^']*')\s*=\s*" + param_ref + r"$", re.IGNORECASE)
    fields = set()
    for branch in _split_top_level_or(f):
        b = _strip_outer_parens(branch)
        if not b:
            return None
        m1 = pat_field_eq_param.fullmatch(b)
        m2 = pat_param_eq_field.fullmatch(b)
        if m1:
            fields.add(m1.group(1).strip())
        elif m2:
            fields.add(m2.group(1).strip())
        elif pat_param_eq_lit.fullmatch(b) or pat_lit_eq_param.fullmatch(b):
            continue
        else:
            return None
    fields = {x for x in fields if x and x.lower() != "parameters"}
    return next(iter(fields)) if len(fields) == 1 else None


def _param_slicers_from_workbook(twb_text, res_report):
    """Direct single-select slicers for workbook parameters used PURELY as a single-column equality
    filter across the entire workbook.

    A parameter is promoted to a connected column slicer ONLY when:
      * it is not a ``date`` / ``datetime`` scalar parameter,
      * at least one calculation references it, AND
      * EVERY calculation referencing it across the workbook is a pure boolean single-column
        equality filter targeting the EXACT SAME resolved model column (optionally with an
        ``OR [Parameters].[P] = "All"`` escape).

    If ANY referencing calculation uses the parameter in a compound ``OR`` with another field,
    a conditional measure (``IF [Region] = [P] THEN [Sales] END``), an LOD, an inequality, or a
    second column, the parameter is NOT promoted and remains a disconnected scalar picker so its
    downstream DAX consumers stay intact.
    """
    try:
        params = parse_parameters(twb_text)
    except Exception:
        params = []
    if not params:
        return {}
    try:
        calcs, _skipped, dim_calcs = extract_calculations(twb_text, include_dimensions=True)
    except Exception:
        calcs, dim_calcs = [], []
    formulas = [(c.get("formula") or "") for c in (list(calcs or []) + list(dim_calcs or []))
                if isinstance(c, dict)]
    if not formulas:
        return {}
    naming = ((res_report or {}).get("model_manifest") or {}).get("naming") or {}
    col_idx = {}
    for ref, info in naming.items():
        if isinstance(info, dict) and info.get("kind") == "column":
            key = (ref or "").strip().lower()
            if key:
                col_idx.setdefault(key, info)
    if not col_idx:
        return {}
    out = {}
    for p in params:
        pid = p.get("internal_name")
        if not pid:
            continue
        if (p.get("datatype") or "").lower() in ("date", "datetime"):
            continue
        keys = {(p.get("caption") or "").strip().strip("[]").strip().lower(),
                (pid or "").strip().strip("[]").strip().lower()}
        keys.discard("")
        matched_fields = set()
        saw_ref = False
        disqualified = False
        for formula in formulas:
            refs = {m.strip().lower()
                    for m in re.findall(r"\[Parameters?\]\.\[([^\]]+)\]", formula, re.IGNORECASE)}
            hit = next((k for k in keys if k in refs), None)
            if not hit:
                continue
            saw_ref = True
            field = _filter_param_target_field(formula, hit)
            if not field:
                disqualified = True
                break
            matched_fields.add(field.strip().lower())
            if len(matched_fields) > 1:
                disqualified = True
                break
        if not saw_ref or disqualified or len(matched_fields) != 1:
            continue
        info = col_idx.get(next(iter(matched_fields)))
        if info and info.get("model_table") and info.get("model_name"):
            out[pid] = {"table": info["model_table"], "column": info["model_name"],
                        "single_select": True, "caption": p.get("caption") or pid,
                        "selection_domain": "raw"}
    return out


def _scope_flag_visuals(twb_text, res_report):
    """Attach the worksheet names a flag measure scopes to its ``filter_bindings`` entry.

    A date-window / measure flag is applied as a visual-level ``flag = 1`` filter, but only on the
    worksheets that actually placed the source Tableau filter calc -- not the whole page. The model
    build records each flag's source ``calc_id`` in ``report["filter_bindings"]``; this maps that
    calc_id to the worksheets that reference it (via :func:`workbook_calc_usage`, whose calc keys are
    the same unbracketed internal name) and writes those names into the binding's ``visuals`` list,
    so the viz layer can scope the filter to exactly those visuals. Additive + best-effort: a parse
    failure or an unreferenced calc leaves ``visuals`` absent (the consumer then falls back to its
    own known scope). Mutates ``res_report["filter_bindings"]`` in place; never raises.
    """
    fb = (res_report or {}).get("filter_bindings")
    if not isinstance(fb, dict) or not fb:
        return
    specs = [spec for spec in fb.values() if isinstance(spec, dict)]
    pure_bools = [spec for spec in specs if spec.get("pure_param_bool")]
    legacy = [spec for spec in specs if not spec.get("source_datasource") and not spec.get("pure_param_bool")]
    scoped = [spec for spec in specs if spec.get("source_datasource") and not spec.get("pure_param_bool")]
    if legacy:
        try:
            calc_usage = (workbook_calc_usage(twb_text) or {}).get("calcs") or {}
        except Exception:
            calc_usage = {}
        for spec in legacy:
            entry = calc_usage.get(spec.get("calc_id"))
            if isinstance(entry, dict) and entry.get("worksheets"):
                spec["visuals"] = list(entry["worksheets"])
    if not scoped and not pure_bools:
        return
    for spec in scoped + pure_bools:
        spec["visuals"] = []
    try:
        root = ET.fromstring((twb_text or "").lstrip("\ufeff"))
    except ET.ParseError:
        return  # Empty scope is disclosed by the report emitter as unapplied.
    raw_by_label = {}
    all_raw_ds = set()
    for ds_group in root:
        if _local(ds_group.tag) == "datasources":
            for ds in ds_group:
                raw = ds.get("name")
                if raw:
                    all_raw_ds.add(raw)
                    raw_by_label.setdefault(ds.get("caption") or raw, set()).add(raw)
    views = list(_worksheet_views(root))
    for spec in scoped:
        raw_names = raw_by_label.get(spec["source_datasource"], ())
        if len(raw_names) != 1:
            continue
        raw, = raw_names
        spec["visuals"] = sorted({
            ws.get("name") for ws, view, _ in views if ws.get("name")
            for cid, filt in qualified_worksheet_filters(ws, view, raw)
            if cid == spec.get("calc_id") and keeps_only_true(filt)
        })
    for spec in pure_bools:
        if spec.get("source_datasource"):
            raw_candidates = raw_by_label.get(spec["source_datasource"], set())
        else:
            raw_candidates = all_raw_ds
        vis_vals = {}
        for ws, view, _ in views:
            wname = ws.get("name")
            if not wname:
                continue
            for raw in raw_candidates:
                for cid, filt in qualified_worksheet_filters(ws, view, raw):
                    if cid != spec.get("calc_id"):
                        continue
                    if keeps_only_true(filt):
                        vis_vals[wname] = 1
                    elif keeps_only_false(filt):
                        vis_vals[wname] = 0
        if vis_vals:
            spec["visuals"] = sorted(vis_vals)
            spec["visual_values"] = vis_vals


def _param_binding_from_model(res_report):
    """Derive the report binder's ``param_binding`` from the model build's parameter / filter facts.

    Pure CONSUMER of the datasource-migration report (it never re-derives a parameter). A Tableau
    dashboard parameter control, and a parameter-driven measure/calc filter, have no faithful Tier-1
    rebuild until the model build identifies what the parameter targets -- a real dimension column (a
    plain slicer), a disconnected picker table (a value-picker slicer), or a flag MEASURE that
    encodes a relative-date / measure window (applied as a visual-level ``flag = 1`` filter). This
    shapes those model facts into the ``twb_to_pbir`` consumer contract so the viz layer can emit
    faithful slicers + flag filters instead of the standing "not rebuilt as a slicer yet" /
    "aggregate-measure filter not mapped" warnings (warn-never-wrong: nothing is emitted unless the
    model confirmed the target, and a flag binds only for a translated / assisted-approved measure).

    Returns ``{"slicers": {<param id>: {"table", "column", "single_select", "caption"}},
    "flags": {<tableau filter token>: {"entity", "measure", "status", "value"}},
    "values": {<param id>: {"table", "measure", "caption"}}}`` or ``None`` when the model exposed
    nothing bindable (so the report keeps its precise warnings, byte-unchanged). ``values`` names
    each what-if parameter's ``SELECTEDVALUE`` measure, which is what a consumer needs when it
    COMPARES against a parameter instead of slicing on it.

    Sources (all additive; passed through, never re-derived), in priority:
      1. ``report["param_binding"]`` -- already in the consumer shape; normalised + passed through.
      2. ``report["model_manifest"]["parameters"]`` -- a list of ``{name, internal_name, kind,
         model_object, target_column?, picker?}`` records. A ``kind="filter"`` param with a resolved
         ``target_column`` becomes a plain slicer on that real column; a ``kind="value"`` param with
         a ``picker`` (a disconnected ``{table, column}`` picker table) becomes a value-picker
         slicer. ``model_object``/missing targets bind nothing (degrade-and-warn in viz).
      3. ``report["filter_bindings"]`` (or the same key nested in ``model_manifest``) -- a token-keyed
         ``{<tableau filter token>: {model_table, measure_name, status, predicate}}`` map for the
         flag measures (e.g. a relative-date "Date Window Flag"); bound iff ``status`` is
         ``translated`` / ``assisted-approved``.
    """
    rr = res_report or {}
    _BIND_OK = ("translated", "assisted-approved")

    def _field(spec, *, single):
        if not isinstance(spec, dict):
            return None
        table = spec.get("table") or spec.get("entity") or spec.get("model_table")
        column = spec.get("column") or spec.get("property")
        if not table or not column:
            return None
        out = {"table": table, "column": column, "single_select": single}
        # Optional: a picker whose SELECTION lands on a different column than the one projected
        # (a field parameter is projected on its display column but selected through its hidden
        # group-by column). Carried verbatim; absent for every other picker shape.
        sel = spec.get("select")
        if isinstance(sel, dict) and sel.get("column") and sel.get("value") is not None:
            out["select"] = {"column": sel["column"], "value": sel["value"]}
        if spec.get("input_style") in ("numeric", "choice", "date_before", "date_after"):
            out["input_style"] = spec["input_style"]
        return out

    direct = rr.get("param_binding")
    if isinstance(direct, dict) and (direct.get("slicers") or direct.get("flags")
                                     or direct.get("values")):
        out = {"slicers": dict(direct.get("slicers") or {}),
               "flags": dict(direct.get("flags") or {}),
               "values": dict(direct.get("values") or {})}
        if isinstance(direct.get("domains"), dict) and direct.get("domains"):
            out["domains"] = dict(direct["domains"])
        return out

    manifest = rr.get("model_manifest") or {}
    slicers, flags, values, domains = {}, {}, {}, {}

    for p in (manifest.get("parameters") or []):
        if not isinstance(p, dict):
            continue
        pid = p.get("internal_name") or p.get("param_id") or p.get("id")
        caption = p.get("name") or p.get("caption")
        # A value-picker (disconnected picker table) wins over a plain target column when both are
        # present; both yield a single-select slicer (a Tableau parameter is a single-value control).
        picker_spec = p.get("picker")
        field = _field(picker_spec, single=True) \
            or _field(p.get("target_column") or p.get("target"), single=True)
        if pid and field:
            field["caption"] = caption
            slicers[pid] = field
            pdom = p.get("picker_domain")
            if pdom in ("raw", "display"):
                domains[pid] = pdom
            elif (p.get("kind") or "").strip().lower() == "field":
                domains[pid] = "display"
        # Additive, and independent of the slicer: a what-if parameter's SCALAR reader. A consumer
        # that compares against a parameter (rather than slicing on it) needs this and cannot use
        # the picker column. Keyed the same way as ``slicers`` so both sides look up alike.
        val = p.get("value")
        if pid and isinstance(val, dict) and val.get("table") and val.get("measure"):
            values[pid] = {"table": val["table"], "measure": val["measure"],
                           "caption": caption}

    fb = rr.get("filter_bindings") or manifest.get("filter_bindings") or {}
    for token, spec in (fb.items() if isinstance(fb, dict) else []):
        if not isinstance(spec, dict):
            continue
        measure = spec.get("measure_name") or spec.get("measure")
        status = (spec.get("status") or "").lower()
        if not measure or status not in _BIND_OK:
            continue
        pred = spec.get("predicate") if isinstance(spec.get("predicate"), dict) else {}
        flags[token] = {
            "entity": spec.get("model_table") or spec.get("entity") or "_Measures",
            "measure": measure,
            "status": status,
            "value": pred.get("value", 1),
            "visuals": list(spec.get("visuals") or []),
        }
        if spec.get("source_caption"):
            flags[token]["source_caption"] = spec["source_caption"]
        if isinstance(spec.get("visual_values"), dict) and spec["visual_values"]:
            flags[token]["visual_values"] = dict(spec["visual_values"])

    if not slicers and not flags and not values:
        return None
    out = {"slicers": slicers, "flags": flags, "values": values}
    if domains:
        out["domains"] = domains
    return out


def _ds_calc_columns(ds_el):
    """Calculated fields defined directly on a datasource element.

    Returns ``[{"name", "formula", "role", "_internal"}]`` for every ``<column>`` child carrying a
    ``<calculation class='tableau'>`` with a formula (parameters and non-formula bins/groups skipped).
    ``name`` is the user-facing caption (de-bracketed internal name as fallback); ``_internal`` is the
    lowercased ``Calculation_*`` id that worksheet ``<datasource-dependencies>`` reference by.
    """
    out, seen = [], set()
    for col in (c for c in list(ds_el) if _local(c.tag) == "column"):
        if col.get("param-domain-type") is not None:
            continue
        calc_el = next((c for c in list(col) if _local(c.tag) == "calculation"), None)
        if calc_el is None or (calc_el.get("class") or "tableau").strip().lower() != "tableau":
            continue
        formula = calc_el.get("formula")
        if not formula or not formula.strip():
            continue
        internal = _strip_brackets((col.get("name") or "").strip())
        name = (col.get("caption") or "").strip() or internal
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        out.append({"name": name, "formula": formula,
                    "role": (col.get("role") or "").strip().lower() or None,
                    "_internal": internal.lower()})
    return out


def _view_referenced_calc_ids(root):
    """Lowercased internal-ids and captions of calc fields referenced by ANY worksheet.

    Reads each ``<worksheet>``'s ``<datasource-dependencies>`` columns that carry a calculation, so a
    calc the user defined but never put on a shelf is not counted as a binding dependency.
    """
    refs = set()
    for ws in (e for e in root.iter() if _local(e.tag) == "worksheet"):
        for dep in (d for d in ws.iter() if _local(d.tag) == "datasource-dependencies"):
            for col in (c for c in list(dep) if _local(c.tag) == "column"):
                if next((c for c in list(col) if _local(c.tag) == "calculation"), None) is None:
                    continue
                cid = _strip_brackets((col.get("name") or "").strip()).lower()
                cap = (col.get("caption") or "").strip().lower()
                if cid:
                    refs.add(cid)
                if cap:
                    refs.add(cap)
    return refs


def _is_published_datasource(datasource):
    return (datasource.get("connection_class") or "").strip().lower() == "sqlproxy"


def _workbook_binding_signal(twb_text, ir):
    """Additive per-workbook binding decision record (records a SIGNAL; changes no routing today).

    Reports whether the workbook's primary datasource is a PUBLISHED Tableau datasource
    (``connection_class == 'sqlproxy'`` -- the federated proxy a published datasource connects
    through) or an EMBEDDED one, plus the view-referenced workbook-local calculated fields whose
    absence would break a rebind to a published/shared model (the *would-break-if-rebound* set). This
    is exactly the consumer-side input the estate-comparison + datasource-migration skills need to
    decide rebind-to-published vs rebuild-embedded; the dashboard migration itself still always
    rebuilds + binds the embedded model (the rebind ROUTING lands once the cross-skill catalog
    contract is frozen). Returns ``None`` when there is no real datasource to characterise.
    """
    try:
        inventory = list_workbook_datasources(twb_text)
    except Exception:
        return None
    if not inventory:
        return None
    primary, secondaries = _rank_primary_datasource(inventory, ir)
    is_published = _is_published_datasource(primary)
    # Which SECONDARIES are themselves published (#174). ``is_published`` above is deliberately
    # about the PRIMARY -- that is what ``kind`` describes -- but a workbook can have an EMBEDDED
    # primary and a PUBLISHED secondary, and that shape used to be invisible: ``secondary_datasources``
    # carried bare labels, so nothing downstream (or reading the handover) could tell a published
    # dependency from an ordinary one. The workbook then built with an empty ``sqlproxy`` proxy table
    # pointed at ``localhost``, while sibling workbooks whose PRIMARY was published gated honestly.
    # Recorded as its own key rather than by widening ``is_published``: widening it would relabel the
    # workbook's ``kind`` as published, which is false -- its primary is embedded, and every consumer
    # that reads ``kind`` to decide rebind-vs-rebuild would be told the wrong thing to fix a
    # reporting gap.
    secondary_published = [
        s.get("label") or s.get("caption") or s.get("name")
        for s in secondaries
        if _is_published_datasource(s)
    ]
    label = primary.get("label") or primary.get("caption") or primary.get("name")

    view_local_calcs = []
    try:
        root = ET.fromstring((twb_text or "").lstrip("\ufeff"))
        primary_name = (primary.get("name") or "").strip()
        ds_el = next((d for d in root.iter() if _local(d.tag) == "datasource"
                      and (d.get("name") or "").strip() == primary_name), None)
        if ds_el is not None:
            referenced = _view_referenced_calc_ids(root)
            for c in _ds_calc_columns(ds_el):
                if c["_internal"] in referenced or c["name"].lower() in referenced:
                    view_local_calcs.append({"name": c["name"], "formula": c["formula"],
                                             "role": c["role"]})
    except ET.ParseError:
        view_local_calcs = []

    if is_published and view_local_calcs:
        recommendation = "review_rebind"
        note = (f"published datasource {label!r}; {len(view_local_calcs)} view-referenced "
                "workbook-local calc(s) must be satisfied by the bound model -- rebind to the "
                "migrated published model only if it carries them, else rebuild the embedded model")
    elif is_published:
        recommendation = "candidate_rebind_to_published"
        note = (f"published datasource {label!r} with no view-local calc dependencies -- candidate "
                "to rebind to the migrated published model (pending estate catalog match)")
    else:
        recommendation = "rebuild_embedded"
        note = (f"embedded datasource {label!r} -- rebuild the model from the workbook so it carries "
                "its calculated fields")

    return {
        "kind": "published" if is_published else "embedded",
        "connection_class": primary.get("connection_class"),
        "primary_datasource": label,
        "published_ds_name": label if is_published else None,
        "secondary_datasources": [s.get("label") for s in secondaries],
        "secondary_published_datasources": secondary_published,
        "view_local_calcs": view_local_calcs,
        "recommendation": recommendation,
        "note": note,
    }


_BLEND_INSTANCE_RE = re.compile(r"^\[(?P<ds>[^\]]+)\]\.\[(?P<inst>[^\]]+)\]$")


def _blend_field_caption(instance):
    """The base field caption inside a Tableau column-instance token.

    ``[none:Category:nk]`` -> ``Category``; ``[mn:Order Date:ok]`` -> ``Order Date``. A token that is
    not in the ``<derivation>:<field>:<kind>`` shape is returned as-is (minus brackets), so a plain
    field reference still names its field.
    """
    tok = _strip_brackets(str(instance or "").strip())
    parts = tok.split(":")
    if len(parts) >= 3:
        return ":".join(parts[1:-1]).strip()
    return tok


def _workbook_blend_links(twb_text):
    """Tableau's DECLARED cross-datasource blend links -> ``[{source, target, pairs}]``.

    A Tableau data BLEND is not a join inside either datasource -- it is a workbook-level link, and
    Tableau records it explicitly in ``<datasource-relationships>``::

        <datasource-relationship source='federated.10nn...' target='federated.0hgp...'>
          <column-mapping>
            <map key='[federated.10nn...].[none:Category:nk]'
                 value='[federated.0hgp...].[none:Category:nk]' />

    Nothing read this block, so a blended secondary datasource landed in the model related to
    NOTHING but the Date dimension, and any visual slicing it returned the whole table's total
    identically for every member -- measured on Superstore at 4.4x high and constant, while the
    fact's own measures on the very same rows matched Tableau exactly (issue #101). Because the
    links are declared, the join keys are GROUND TRUTH rather than a name-match heuristic.

    ``pairs`` is ``[(source field caption, target field caption)]`` de-duplicated in document order;
    Tableau writes one ``<map>`` per DERIVATION of the same field (``mn:`` / ``yr:`` / ``tmn:`` of one
    date), which are all the same underlying link. Returns ``[]`` for a workbook with no blend, or
    one that will not parse.
    """
    try:
        root = ET.fromstring((twb_text or "").lstrip("\ufeff"))
    except Exception:
        return []
    out = []
    for rel in root.iter():
        if _local(rel.tag) != "datasource-relationship":
            continue
        src, tgt = (rel.get("source") or "").strip(), (rel.get("target") or "").strip()
        if not src or not tgt:
            continue
        pairs = []
        for mp in rel.iter():
            if _local(mp.tag) != "map":
                continue
            km = _BLEND_INSTANCE_RE.match((mp.get("key") or "").strip())
            vm = _BLEND_INSTANCE_RE.match((mp.get("value") or "").strip())
            if not km or not vm:
                continue
            pair = (_blend_field_caption(km.group("inst")), _blend_field_caption(vm.group("inst")))
            if all(pair) and pair not in pairs:
                pairs.append(pair)
        if pairs:
            out.append({"source": src, "target": tgt, "pairs": pairs})
    return out


def _workbook_datasource_captions(twb_text):
    """``{internal datasource name -> caption}`` for every datasource the workbook declares.

    A blend link names its two sides by INTERNAL name (``federated.0hgpf...``), while the model's
    ``table_map`` is keyed by datasource CAPTION -- so the two only meet through this map.
    """
    try:
        root = ET.fromstring((twb_text or "").lstrip("\ufeff"))
    except Exception:
        return {}
    out = {}
    for el in root.iter():
        if _local(el.tag) != "datasource":
            continue
        name, caption = (el.get("name") or "").strip(), (el.get("caption") or "").strip()
        if name and caption:
            out.setdefault(name, caption)
    return out


def _blend_link_warnings(twb_text, res_report):
    """Warn for each DECLARED blend whose two sides landed as UNRELATED model tables.

    A blend is Tableau's answer to "these live in different datasources"; Power BI's answer is a
    relationship, and one cannot be invented safely -- Tableau blends on a COMPOSITE key at a chosen
    date grain, which has no single-column equivalent, and a wrong relationship returns a number that
    renders perfectly. So this reports the link with the exact columns Tableau declared, which is a
    precise instruction rather than a name-match guess: the operator knows which two tables and which
    keys, and can add the relationship (or a composite key column) deliberately.

    Each side is resolved through its OWN DATASOURCE (via ``table_map``), never through the bare
    caption: ``naming`` is first-writer-wins on a caption, so both sides of a blend on ``Category``
    resolve to whichever datasource was written first and the link looks like a self-join. Silent
    when the two sides share a landed table, or when the workbook declares no blend.
    """
    links = _workbook_blend_links(twb_text)
    if not links:
        return []
    captions = _workbook_datasource_captions(twb_text)
    tables_by_ds = {}
    for key, consolidated in ((res_report or {}).get("table_map") or {}).items():
        ds, _, _rel = str(key).partition("||")
        if ds.strip() and consolidated:
            tables_by_ds.setdefault(ds.strip(), set()).add(consolidated)

    warns = []
    for link in links:
        src_tables = tables_by_ds.get(captions.get(link["source"], ""), set())
        tgt_tables = tables_by_ds.get(captions.get(link["target"], ""), set())
        if not src_tables or not tgt_tables or (src_tables & tgt_tables):
            continue        # unresolved, or already one table -- nothing to relate
        keys = [src if src == tgt else f"{src} <-> {tgt}" for src, tgt in link["pairs"]]
        warns.append(
            _PBIP_WARN + ("Tableau BLENDS %r with %r on %s, but the tables they landed as (%s | %s) "
                          "have no relationship between them -- a measure from one sliced by the "
                          "other's columns returns that table's GRAND TOTAL identically for every "
                          "member. A blend is a composite-key link with no single-column Power BI "
                          "equivalent, so it is reported rather than guessed: add a relationship (or "
                          "a COMBINEVALUES key column on both tables) using exactly these columns"
                          % (captions.get(link["source"], link["source"]),
                             captions.get(link["target"], link["target"]),
                             ", ".join(repr(k) for k in keys),
                             ", ".join(sorted(src_tables)), ", ".join(sorted(tgt_tables)))))
    return warns


# Tableau's own cross-project disambiguation suffix on a published-datasource caption:
# ``DS_Tail_Level | Project : Enterprise Dashboards``. It is metadata about WHERE the datasource
# lives, not part of its name, and the server appends it only when the name would otherwise be
# ambiguous across projects (#145). Stripped before the alphanumeric squeeze because that squeeze
# removes the ``|`` and ``:`` that identify it. Tolerant of spacing, anchored to the END so a name
# that merely contains the word "project" is untouched.
_PROJECT_SUFFIX_RE = re.compile(r"\s*\|\s*project\s*:\s*.*$", re.IGNORECASE)


def _norm_ds(name):
    """Connector-agnostic match key: lowercased with all non-alphanumerics removed, so a workbook's
    published-datasource name ('Superstore - Extract') matches the migrated datasource it became
    ('Superstore-Extract.tds' -> 'Superstore_Extract').

    Tableau's cross-project suffix is dropped first (#145). It does not survive the alphanumeric
    squeeze as punctuation -- it becomes WORDS -- so ``DS_Tail_Level`` keyed ``dstaillevel`` while
    ``DS_Tail_Level | Project : Enterprise Dashboards`` keyed
    ``dstaillevelprojectenterprisedashboards``, and the two could never be equal. Measured in the
    field: 4 of 12 workbooks in one estate build were skipped as "co-migrate its published
    datasource" while the datasource each needed had migrated successfully in that same run.

    Applied INSIDE this function so both sides of every comparison are normalised identically --
    stripping only at the lookup site would reintroduce the asymmetry that #138 was, one layer up.

    Safe against the ambiguity it exists to encode: two same-named datasources in different projects
    now collapse to one key, and the catalog already fails closed on that
    (:data:`_AMBIGUOUS_CATALOG_ENTRY`), so the workbook is skipped with an honest reason rather than
    bound to whichever migrated last.
    """
    return re.sub(r"[^a-z0-9]", "", _PROJECT_SUFFIX_RE.sub("", (name or "")).lower())


# A catalog key two different datasources both answer to. Recorded rather than resolved: binding a
# workbook to whichever one migrated last would attach a model with the wrong schema, and it would
# render perfectly. The lookup treats this exactly like a miss.
_AMBIGUOUS_CATALOG_ENTRY = {"__ambiguous__": True}


def _datasource_catalog_aliases(name, text, *, root=None):
    """Every name a migrated datasource can legitimately be looked up by.

    A published datasource is referenced from a workbook by its DISPLAY NAME on the server, which is
    the ``.tds``'s own ``caption`` -- but the file it is exported to is usually named for the content
    instead, so the file stem and the caption routinely differ. Indexing both (plus the internal
    ``formatted-name``, which is what the workbook's ``<datasource name=...>`` carries) is what lets
    the join happen at all; keying only the stem is why it did not.

    Best-effort and never raises: a ``.tds`` that will not parse contributes only its file name.
    """
    aliases = [name]
    if root is None:
        try:
            root = ET.fromstring((text or "").lstrip("\ufeff"))
        except ET.ParseError:
            return [a for a in aliases if a]
    els = [root] if _local(root.tag) == "datasource" else []
    els += [d for d in root.iter() if _local(d.tag) == "datasource"]
    for el in els[:8]:
        for attr in ("caption", "formatted-name", "name"):
            val = (el.get(attr) or "").strip()
            if val and val not in aliases:
                aliases.append(val)
    return [a for a in aliases if a]


def _record_datasource_claim(claims, entry, text=None, *, root=None):
    keys = {_norm_ds(alias) for alias in _datasource_catalog_aliases(entry["name"], text, root=root)}
    for key in sorted(keys - {""}):
        claims.setdefault(key, []).append(entry)


def _resolved_datasource_catalog(claims):
    return {key: _AMBIGUOUS_CATALOG_ENTRY if len(entries) > 1 else entries[0]
            for key, entries in claims.items() if len(entries) > 1 or "safe_base" in entries[0]}


def _rebuild_from_published_match(detail, twb_text, model_safe, ds_catalog, approved_calc_dax=None):
    """Rebuild a published-datasource workbook's model from the matching ALREADY-MIGRATED published
    datasource (its real schema) instead of the workbook's own unusable ``sqlproxy`` proxy stub --
    carrying BOTH the workbook's own calculated fields AND the published datasource's own calculated
    fields so the attached model holds every calculation either side defines (workbook-local calcs win
    on a name clash). Returns a ``migrate_datasource`` result bound to the real schema, or ``None``
    when there is no faithful name match (the caller then keeps the honest skip). Never raises.
    """
    if not ds_catalog:
        return None
    sig = detail.get("binding_signal") or {}
    if sig.get("kind") != "published":
        return None
    match = ds_catalog.get(_norm_ds(sig.get("published_ds_name")))
    if not match or match.get("__ambiguous__"):
        # A name two migrated datasources both answer to identifies neither. Binding to whichever
        # migrated last would attach a model with the WRONG schema, and it would render perfectly --
        # so an ambiguous name keeps the honest skip.
        return None
    try:
        wb_calcs, _skipped, wb_dim_calcs = extract_calculations(twb_text, include_dimensions=True)
    except Exception:
        wb_calcs, wb_dim_calcs = None, None
    # Union the PUBLISHED datasource's OWN calculated fields (from its real ``.tds``) with the
    # workbook's. A workbook caches only the calcs it actually places on a shelf, so a published
    # calc the workbook never referenced would otherwise be dropped from the rebuilt model. Pulling
    # the ``.tds``'s own calcs guarantees the model attached to a published-datasource workbook
    # carries BOTH the datasource's and the workbook's calculations -- by construction, not
    # contingent on Tableau's cache. Workbook-local calcs WIN on a caption clash (they are this
    # workbook's authored intent). Fail-closed: a parse hiccup leaves the workbook-only calcs
    # exactly as before. ``match["text"]`` is the published ``.tds`` XML text (same value already
    # passed to ``migrate_datasource`` below), so ``extract_calcs`` parses it directly.
    try:
        own_calcs = extract_calcs(match["text"])
    except Exception:
        own_calcs = []
    if own_calcs:
        wb_calcs = list(wb_calcs or [])
        wb_dim_calcs = list(wb_dim_calcs or [])
        have = {(c.get("name") or "").strip().lower()
                for c in (*wb_calcs, *wb_dim_calcs) if c.get("name")}
        for c in own_calcs:
            nm = (c.get("name") or "").strip().lower()
            if not nm or nm in have:
                continue
            entry = {"name": c["name"], "formula": c["formula"]}
            if c.get("internal_name"):
                entry["internal_name"] = c["internal_name"]
            if (c.get("role") or "measure").strip().lower() == "dimension":
                entry["role"] = "dimension"
                wb_dim_calcs.append(entry)
            else:
                wb_calcs.append(entry)
            have.add(nm)
    # Table-calc addressing (partition / order) lives in the WORKBOOK's worksheet shelves, never in
    # the published ``.tds`` schema we rebuild from -- so extract the usages from ``twb_text`` and
    # thread them through. Without this, positional measures (WINDOW_STDEV, percent-difference, LAST)
    # would re-extract from the schema-only ``.tds``, find no worksheets, and stub to ``= 0``. This
    # is what brings the live/published path to parity with a local ``.twbx`` whose embedded model
    # already carries its own worksheets.
    try:
        wb_table_calc_usages = extract_table_calc_usages(twb_text)
    except Exception:
        wb_table_calc_usages = None
    # Parameters also live only in the WORKBOOK, never in the published ``.tds`` schema. Without
    # threading them through, a parameter-driven measure (e.g. a Date Selection band that becomes a
    # keep-flag MEASURE) would never reach the model build on the published path, so the flag + its
    # ``filter_bindings`` would silently never fire. Guarded: a parse hiccup degrades to None (the
    # model build then simply has no parameters, exactly as before).
    try:
        wb_params = parse_parameters(twb_text)
    except Exception:
        wb_params = None
    try:
        res = migrate_datasource(match["text"], model_name=model_safe,
                                 calcs=wb_calcs, dim_calcs=wb_dim_calcs,
                                 parameters=wb_params,
                                 table_calc_usages=wb_table_calc_usages,
                                 approved_calc_dax=approved_calc_dax,
                                 flatfile_path=match.get("flatfile_path"))
    except Exception:
        return None
    if (res.get("report") or {}).get("fallback"):
        return None
    detail["bound_via"] = f"published_catalog_match:{match.get('name')}"
    return res


def _field_map_from_model(res_report):
    """Build ``(model_table, field_map, ambiguous)`` for the viz re-run from the model build's
    authoritative naming map, so a published-datasource workbook's column pills bind to the REAL
    migrated tables (``Orders``/``Date``) instead of the workbook's own unusable ``sqlproxy`` proxy
    entity.

    ``field_map`` keys VERBATIM on each column's Tableau field caption / remote name (the same
    ``model_manifest['naming']`` join convention the model->viz contract guarantees never dangles)
    and carries only ``{entity, property}`` -- never ``binding`` -- so an aggregation pill
    (``SUM([Sales])``) keeps its aggregation while its entity is corrected to the fact table.
    ``model_table`` is the fact table (the one owning the most columns) and acts as the fallback for
    any column pill not present in the map. Measures are intentionally EXCLUDED here -- the
    token-keyed ``measure_binding`` already rebinds them onto ``_Measures``. Returns
    ``(None, None, [])`` when no naming map is available (the re-run then keeps its standing field
    bindings).

    DATASOURCE-QUALIFIED KEYS. A bare caption is not a unique name when a workbook consolidates
    SEVERAL embedded datasources into one model. Tableau duplicates its datasource per dashboard, so
    the same physical table arrives many times; the model keeps one copy per datasource, suffixing
    the later ones (``pmdm__Program__c`` + ``pmdm__Program__c (Intake)``). ``naming`` is built with
    ``setdefault`` on the bare ref, so the FIRST datasource claims every shared caption and the rest
    never enter the map -- every worksheet in every other datasource then binds to a table that has
    no relationship to its own facts. Measured on the Salesforce Nonprofit workbook (4 datasources:
    Service Delivery / Intake / Client Enrollment and participation / Assessments): the Intake
    dashboard's Program and Owner slicers filtered NOTHING and grouping by Owner returned the grand
    total on every row, because they bound Service Delivery's ``pmdm__Program__c`` / ``User`` while
    the relationships run to ``pmdm__Program__c (Intake)`` and ``Case`` has no path to ``User`` at
    all. Only tables whose name happens to be unique across all four (``Case``) bound correctly.

    So this ALSO emits ``"<datasource>||<relation>||<caption>"`` keys -- qualified by the pill's own
    Tableau RELATION as well as its datasource, because a bare caption is not even unique WITHIN one
    datasource (a Salesforce model has a ``Name`` column on Program, User, Contact and Case alike).
    They are built from ``model_manifest['columns']`` (a LIST -- every datasource's columns survive
    there, unlike ``naming``) joined to ``table_map`` (``"<datasource>||<relation>" -> <consolidated
    table>``), which is exactly the mapping :func:`assemble_model.resolve_consolidated_column` uses.
    The bare keys are kept untouched as the fallback, so a single-datasource workbook resolves
    exactly as before.
    """
    manifest = (res_report or {}).get("model_manifest") or {}
    naming = manifest.get("naming") or {}
    field_map, counts = {}, {}
    for ref, info in naming.items():
        if (info or {}).get("kind") != "column":
            continue
        model_table = info.get("model_table")
        model_name = info.get("model_name")
        if not ref or not model_table or not model_name:
            continue
        field_map[ref] = {"entity": model_table, "property": model_name}
        counts[model_table] = counts.get(model_table, 0) + 1
    if not field_map:
        return None, None, []
    fact_table = max(counts, key=counts.get)

    # A consolidated table may be reached from more than one (datasource, relation) pair -- identical
    # tables are de-duplicated -- so every owning pair gets its own qualified key.
    pairs_by_table = {}
    for key, consolidated in ((res_report or {}).get("table_map") or {}).items():
        ds, _, relation = str(key).partition("||")
        if ds.strip() and relation.strip() and consolidated:
            pairs_by_table.setdefault(consolidated, []).append((ds.strip(), relation.strip()))
    ds_scoped = {}      # "<ds>||<caption>" -> [ {entity, property}, ... ]  (ambiguity detector)
    for col in manifest.get("columns") or []:
        model_table = col.get("model_table")
        model_name = col.get("model_name")
        if not model_table or not model_name:
            continue
        target = {"entity": model_table, "property": model_name}
        src_rel = (col.get("source_relation") or "").strip()
        src_rem = (col.get("source_remote_name") or "").strip()
        if src_rel:
            # Materialized physical-join column: scope relation-qualified keys ONLY to this column's
            # own source_relation so sibling relations collapsed into the same table never pollute
            # each other's ``<ds>||<relation>||<ref>`` mappings.
            ds_owners = sorted({ds for ds, _rel in pairs_by_table.get(model_table, ())})
            for ds in ds_owners:
                for ref in (col.get("tableau_field"), src_rem, model_name):
                    if ref:
                        field_map.setdefault("%s||%s||%s" % (ds, src_rel, ref), target)
                for ref in (col.get("tableau_field"), model_name):
                    if ref:
                        ds_scoped.setdefault("%s||%s" % (ds, ref), []).append(target)
            continue
        for ds, relation in pairs_by_table.get(model_table, ()):
            for ref in (col.get("tableau_field"), col.get("source_column")):
                if ref:
                    field_map.setdefault("%s||%s||%s" % (ds, relation, ref), target)
                    ds_scoped.setdefault("%s||%s" % (ds, ref), []).append(target)
    # DATASOURCE-SCOPED fallback, for when the relation name does not match. An EXTRACTED datasource
    # carries TWO relations for the same logical table -- the live one (``Sales Commission.csv``) and
    # the extract materialisation (``Extract``) -- and the model keys the live name while a worksheet
    # bound to the extract carries ``Extract``. The relation-qualified key then misses and resolution
    # fell through to the BARE caption, which in a multi-table model is claimed by whichever table
    # happened to be written first. Measured on Superstore (issue #103): the Commission dashboard's
    # ``Sales`` bound ``Orders[Sales]`` (2,326,534) instead of ``Sales Commission.csv[Sales]``
    # (15,357,898) -- a 6.6x error that renders perfectly, on a page where every sibling projection
    # used the right table.
    #
    # Only recorded where the caption is UNAMBIGUOUS within its own datasource. Where a datasource
    # genuinely has the same column name on two tables there is nothing to prefer, so the key is
    # withheld rather than guessed, and the caller falls through to the bare caption exactly as
    # before. Those captions are reported (see ``ambiguous_by_name``) so a silent guess is visible.
    ambiguous = []
    for key, targets in ds_scoped.items():
        distinct = {(t["entity"], t["property"]) for t in targets}
        if len(distinct) == 1:
            field_map.setdefault(key, targets[0])
        else:
            ambiguous.append(key)
    return fact_table, field_map, sorted(ambiguous)


# -- Windows MAX_PATH guard for the openable .pbip write ----------------------------------------
# Desktop can refuse a path that the extended-length writer successfully creates.
MAX_PATH = 260  # Windows limit including the terminating null: 259 usable UTF-16 units.
DESKTOP_OPEN_DIR_MAX = 247
DESKTOP_MODEL_SAVE_MAX = 256  # Observed on Desktop's TMDL Save, separate from the Open limit.


def _windows_path_units(path):
    return len(path.encode("utf-16-le", errors="surrogatepass")) // 2


def _projected_pbip_paths(dest, model_name, parts, report_name, report_parts):
    """Yield every absolute file path :func:`write_local_pbip` will create under ``dest``.

    Mirrors that writer's layout exactly: model parts land under
    ``<dest>/<model_name>.SemanticModel/<rel>``, report parts under ``<dest>/<report_name>.Report/<rel>``,
    plus the ``<dest>/<report_name>.pbip`` pointer (the workbook call site passes ``project_name`` ==
    ``report_name``). Read-only; the writer itself is not touched.
    """
    root = os.path.abspath(dest)
    model_dir = os.path.join(root, model_name + ".SemanticModel")
    report_dir = os.path.join(root, report_name + ".Report")
    for rel in (parts or {}):
        yield os.path.join(model_dir, rel.replace("/", os.sep))
    for rel in (report_parts or {}):
        yield os.path.join(report_dir, rel.replace("/", os.sep))
    yield os.path.join(root, report_name + ".pbip")


def _longest_projected_path(dest, model_name, parts, report_name, report_parts):
    """The longest projected ``.pbip`` file path in Windows UTF-16 units."""
    return max(_projected_pbip_paths(dest, model_name, parts, report_name, report_parts),
               key=_windows_path_units)


def _desktop_pbip_path_issues(dest, model_name, parts, report_name, report_parts):
    """Report the longest offending file, directory and model Save path independently."""
    paths = list(_projected_pbip_paths(dest, model_name, parts, report_name, report_parts))
    model_dir = os.path.join(os.path.abspath(dest), model_name + ".SemanticModel")
    tmdl_paths = (os.path.join(model_dir, rel.replace("/", os.sep)) for rel in parts
                  if rel.startswith("definition/") and rel.endswith(".tmdl"))
    issues = []
    for check, candidates, limit in (
        ("Desktop open file (Windows MAX_PATH)", paths, MAX_PATH - 1),
        ("Desktop open directory", map(os.path.dirname, paths), DESKTOP_OPEN_DIR_MAX),
        ("Desktop model Save file", tmdl_paths, DESKTOP_MODEL_SAVE_MAX),
    ):
        longest = max(candidates, key=_windows_path_units, default="")
        length = _windows_path_units(longest)
        if length > limit:
            issues.append(f"{check}: {length} UTF-16 units (limit {limit}) at {longest}")
    return issues


def _model_platform_uses_name(parts, name):
    # With the marker, Fabric name inference uses .platform instead of the folder stem.
    try:
        return json.loads(parts.get(".platform", "{}"))["metadata"]["displayName"] == name
    except (TypeError, ValueError, KeyError):
        return False


def _classify_pbip_write_error(exc=None, projected=None):
    """Classify a ``.pbip`` write failure as ``"path_too_long"`` or ``"write_error"``. Read-only.

    A projected path at/over the Windows MAX_PATH budget, or a Windows ``WinError`` 206
    (ERROR_FILENAME_EXCED_RANGE) / 3 (ERROR_PATH_NOT_FOUND -- the symptom of a too-long path once the
    parent dirs already exist), or a POSIX ``ENAMETOOLONG`` -> path-length. Anything else -> generic.
    """
    if projected is not None and _windows_path_units(projected) >= MAX_PATH:
        return "path_too_long"
    if getattr(exc, "winerror", None) in (3, 206):
        return "path_too_long"
    import errno as _errno
    if getattr(exc, "errno", None) == getattr(_errno, "ENAMETOOLONG", 36):
        return "path_too_long"
    return "write_error"


def _record_pbip_write_failure(entry, warns, *, cause, dest, projected=None, exc=None):
    """Mark ``entry`` a LOUD ``.pbip`` write failure and record why (additive ``pbip_write_error``).

    A failed write must never masquerade as a benign skip. The definition-of-done reads
    ``pbip_write_error`` and reports the workbook FAILED *before* the published-datasource carve-out (so
    a MAX_PATH failure on a published-DS workbook is not mis-reported as "published DS not in scope").
    The actionable message is built once and stored so the DoD banner + ``summary.md`` surface the exact
    cause and remedy. Additive: ``pbip_write_error`` is a new key; the ``pbip_warnings`` note is kept.
    """
    if cause == "path_too_long":
        loc = f" ({_windows_path_units(projected)} UTF-16 units: {projected})" if projected else ""
        message = ("workbook .pbip output path exceeds the Windows MAX_PATH (260) limit" + loc +
                   " -- re-run with a shorter output root (e.g. -o C:\\tfmig)")
    elif exc is not None:
        message = f"workbook .pbip write failed ({exc})"
    else:
        message = "workbook .pbip write failed"
    err = {"cause": cause, "message": message, "path": os.path.abspath(dest)}
    if projected is not None:
        err["projected_path"] = projected
        err["projected_length"] = _windows_path_units(projected)
    winerr = getattr(exc, "winerror", None)
    if winerr is not None:
        err["winerror"] = winerr
    entry["pbip_write_error"] = err
    entry["pbip_status"] = "failed"
    warns.append(_PBIP_WARN + message)


def _twbx_images(wb_id):
    """Return the packaged image bytes from a ``.twbx`` as ``{archive_path: bytes}`` (else ``{}``).

    A ``.twbx`` is a zip; its dashboard logos/icons live under ``Image/`` (occasionally ``Assets/``
    or with an ``image/`` prefix). ``wb_id`` is the workbook source id -- a filesystem path for a
    local source. Anything that is not a readable zip on disk (a live-source LUID, a bare ``.twb``,
    an in-memory fake) yields ``{}`` so the caller simply emits no image visuals (never-regress).
    """
    import zipfile
    try:
        if not (isinstance(wb_id, str) and os.path.isfile(wb_id)):
            return {}
        if not zipfile.is_zipfile(wb_id):
            return {}
        out = {}
        with zipfile.ZipFile(wb_id) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                name = info.filename
                low = name.lower()
                if not low.rsplit(".", 1)[-1] in ("png", "jpg", "jpeg", "gif", "bmp", "svg"):
                    continue
                out[name] = zf.read(info)
        return out
    except Exception:
        return {}


def _land_combined_flatfiles(packaged_source, descriptor, dest_dir):
    """Land EVERY flat-file island's bundled data for a consolidated multi-datasource workbook model.

    A ``.twbx`` that embeds several datasources consolidates into ONE model whose relations each route
    to their OWN named connection (``_effective_connection`` returns ``relation["connection"]`` when
    ``named_connection_count > 1``). Each of those per-relation connections carries only the workbook-
    RELATIVE flat-file path (e.g. ``Data/Superstore/Sample - Superstore.xlsx``), which Power BI's
    ``File.Contents`` rejects -- so the emitted partition opens but loads NO data, and only the primary
    island's file was ever lifted to disk. This lifts EACH relation's bundled Excel/CSV out of the
    package to an ABSOLUTE on-disk path and pins it on the relation as ``flatfile_path`` (which the
    emitter prefers over the connection's relative path), so every island's data both lands and loads.

    Reuses the proven, fail-closed :func:`extract_bundled_flatfile` per relation (deduped by absolute
    destination, so tables sharing a workbook -- Orders/People/Returns -> one Excel -- lift it once).
    Returns the list of absolute paths landed. Fail-closed: a relation whose file can't be lifted is
    left untouched (keeps its relative path, exactly as before), and the helper never raises. A single-
    connection descriptor has no per-relation ``connection`` facts, so this is a no-op there.
    """
    landed = []
    if not packaged_source or not dest_dir or not isinstance(descriptor, dict):
        return landed
    for rel in (descriptor.get("relations") or []):
        if rel.get("flatfile_path"):  # already absolute (e.g. seeded from a sibling) -> leave it
            continue
        conn = rel.get("connection") or {}
        filename = conn.get("flatfile_filename") or conn.get("filename")
        if not filename:  # live-DB / non-flat-file relation -> nothing bundled to lift
            continue
        directory = conn.get("flatfile_directory") or conn.get("directory")
        mini = {"flatfile_filename": filename, "flatfile_directory": directory}
        try:
            abs_path = extract_bundled_flatfile(packaged_source, mini, dest_dir)
        except Exception:
            abs_path = None
        if abs_path:
            rel["flatfile_path"] = abs_path
            if abs_path not in landed:
                landed.append(abs_path)
    return landed


def _scatter_keys_from_ir(result):
    """The scatter composite grain keys this workbook's IR requires, or ``[]``.

    Pure reader of the first viz pass. Never raises: an IR that cannot be read simply requests no
    keys, and the scatter then degrades to the single-pill behaviour with its own warning.
    """
    try:
        ir = (result or {}).get("ir") if isinstance(result, dict) else None
        if not ir:
            return []
        try:
            from . import twb_to_pbir as _tp
        except ImportError:
            import twb_to_pbir as _tp
        return _tp.scatter_composite_keys(ir)
    except Exception:
        return []


def _month_trunc_cols_from_ir(result):
    """Inactive/unbound ``Month-Trunc`` date columns this workbook's IR requires, or ``[]``."""
    try:
        ir = (result or {}).get("ir") if isinstance(result, dict) else None
        if not ir:
            return []
        try:
            from . import twb_to_pbir as _tp
        except ImportError:
            import twb_to_pbir as _tp
        return _tp.month_trunc_fields(ir)
    except Exception:
        return []


def _date_usage_from_ir(result):
    """``{date column (lowered): shelf uses}`` this workbook's IR reports, or ``{}``.

    Pure reader of the first viz pass, mirroring ``_scatter_keys_from_ir`` / ``_colour_palettes_from_ir``:
    only the report layer can see which date field the author actually put on a shelf, and only the
    model can choose the calendar's ACTIVE relationship, so the fact travels report -> model.

    This is what lets ``assemble_model._select_primary_date`` stop guessing from naming conventions.
    Never raises: an IR that cannot be read supplies no usage, and the model build falls back to the
    conventions exactly as before.
    """
    try:
        ir = (result or {}).get("ir") if isinstance(result, dict) else None
        if not ir:
            return {}
        try:
            from . import twb_to_pbir as _tp
        except ImportError:
            import twb_to_pbir as _tp
        return _tp.date_field_usage(ir) or {}
    except Exception:
        return {}


def _date_usage_by_island_from_ir(result):
    """``{island: {date column (lowered): shelf uses}}`` this workbook's IR reports, or ``{}``.

    Sibling of ``_date_usage_from_ir``, and the reason it cannot be reused: the workbook-wide map
    is keyed by COLUMN NAME alone, so two datasources that both carry a ``CreatedDate`` share one
    tally. Its own docstring says ranking is only ever valid WITHIN one table's columns -- ordering
    candidate TABLES against each other is outside that guarantee, and doing it anyway moves one
    island's calendar by another island's evidence.

    Never raises: an IR that cannot be read, or an engine predating the helper, supplies no
    per-island usage and the model build falls back to the workbook-wide map exactly as before.
    """
    try:
        ir = (result or {}).get("ir") if isinstance(result, dict) else None
        if not ir:
            return {}
        try:
            from . import twb_to_pbir as _tp
        except ImportError:
            import twb_to_pbir as _tp
        fn = getattr(_tp, "date_field_usage_by_island", None)
        if fn is None:
            return {}
        return fn(ir) or {}
    except Exception:
        return {}


def _colour_palettes_from_ir(result):
    """The AUTHORED discrete-colour palettes this workbook's IR carries, or ``{}``.

    Pure reader of the first viz pass, mirroring ``_scatter_keys_from_ir``: only the report layer
    can see a worksheet's ``<map to='#hex'>`` colour assignment, and only the model can own the
    hex-returning twin measure, so the fact travels report -> model. Never raises: an IR that
    cannot be read supplies no palette, and the twin falls back to Tableau's own default
    categorical ramp (which is what an unauthored worksheet actually renders).
    """
    try:
        ir = (result or {}).get("ir") if isinstance(result, dict) else None
        if not ir:
            return {}
        try:
            from . import twb_to_pbir as _tp
        except ImportError:
            import twb_to_pbir as _tp
        return _tp.discrete_colour_palettes(ir) or {}
    except Exception:
        return {}


_COLOUR_TWIN_SUFFIX = " (colour)"
_COLOUR_TWIN_DECL_RE = re.compile(r"^\tmeasure '([^']+ \(colour\))'\s*=", re.M)


def _annotate_fidelity_evidence(fidelity, lint_problems, candidate_records, report_parts):
    """Record structural evidence from final report parts without changing status or tier (#173).

    ``None`` means lint did not complete; an empty list means it completed with no findings.
    Neither a successful emit nor a clean structural check establishes Desktop rendering.
    """
    rows = fidelity if isinstance(fidelity, list) else []
    paths_by_sheet = {}
    problems_by_path = {}
    readable_paths = set()
    if lint_problems is not None and report_parts:
        from pbir_lint import _load_json

        for rec in candidate_records or []:
            if isinstance(rec, dict) and all(rec.get(k) for k in ("page", "visual", "worksheet")):
                path = f"definition/pages/{rec['page']}/visuals/{rec['visual']}/visual.json"
                paths_by_sheet.setdefault(rec["worksheet"], set()).add(path)
                if isinstance(_load_json(report_parts, path), dict):
                    readable_paths.add(path)
        for problem in lint_problems:
            path, delimiter, _ = problem.partition(": ")
            if delimiter and path in report_parts:
                problems_by_path.setdefault(path, []).append(problem)
    for row in rows:
        if not isinstance(row, dict):
            continue
        row.pop("lint_problems", None)
        paths = paths_by_sheet.get(row.get("worksheet"), set())
        problems = [problem for path in sorted(paths) for problem in problems_by_path.get(path, [])]
        if problems:
            row["evidence"] = "lint_failed"
            row["lint_problems"] = problems
        elif paths and paths <= readable_paths:
            row["evidence"] = "emitted+linted"
        else:
            row["evidence"] = "emitted"
    return rows


def _phantom_published_proxy_tables(model_parts):
    """Emitted tables bound to a published datasource's ``sqlproxy`` proxy rather than to real data.

    A published Tableau datasource connects through a federated proxy whose connection class is
    ``sqlproxy`` and whose server is the literal ``localhost`` -- an internal Tableau address, not an
    endpoint anything can reach. When the PRIMARY datasource is that proxy the estate path already
    gates honestly (``pbip_status: skipped``, needs-storage-decision). When a SECONDARY is, nothing
    did: the workbook built, looked complete, and carried an empty disconnected table whose M points
    at ``localhost`` (#174, on a 12-workbook estate where sibling workbooks gated correctly).

    THE SILENCE IS THE DEFECT. The model opens, validates, and binds; the table is simply always
    empty. That is the same family as a ``= BLANK()`` measure (2.227.0) and a dangling ``SelectRef``:
    structurally valid, semantically absent, and invisible to every structural check. So this reads
    the EMITTED artifact -- the connection parameters actually written -- rather than re-deriving
    intent from the workbook, because what ships is what matters.

    Keyed on the ``sqlproxy`` parameter suffix that ``emit_connection_parameters`` writes for a
    federated proxy connection, together with the ``localhost`` server value. Both must be present:
    a real connector that happens to be on localhost is a legitimate local database, and a
    ``_sqlproxy`` parameter with a real host is a resolved rebind rather than a phantom.

    Returns ``[{"parameter", "database"}]`` sorted, empty when nothing qualifies -- so a build with
    no published secondary is unaffected.
    """
    if not isinstance(model_parts, dict):
        return []
    out = []
    for path, text in sorted(model_parts.items()):
        if not (isinstance(path, str) and path.endswith("expressions.tmdl")
                and isinstance(text, str)):
            continue
        # ``expression Server_sqlproxy = "localhost" meta [...]`` and its Database_ sibling.
        servers = dict(re.findall(
            r'(?m)^expression\s+(Server_sqlproxy\w*)\s*=\s*"([^"]*)"', text))
        dbs = dict(re.findall(
            r'(?m)^expression\s+(Database_sqlproxy\w*)\s*=\s*"([^"]*)"', text))
        for name, host in sorted(servers.items()):
            if host.strip().lower() != "localhost":
                continue
            suffix = name[len("Server"):]
            out.append({"parameter": name, "database": dbs.get("Database" + suffix)})
    return out


def _pbip_stub_column_bindings(model_parts, report_parts):
    """Declared columns referenced directly by PBIR while their M partition is a scaffold."""
    from assemble_model import emitted_partition_is_stub
    from pbir_lint import _iter_model_refs
    from reference_gate import build_model_surface

    stubs = {path: text for path, text in model_parts.items()
             if path.startswith("definition/tables/") and path.endswith(".tmdl")
             and emitted_partition_is_stub(text)}
    if not stubs:
        return []
    columns = build_model_surface(tmdl_parts=stubs)["columns"]
    bindings = {}
    for path, text in sorted(report_parts.items()):
        if path.rsplit("/", 1)[-1] not in ("visual.json", "page.json", "report.json"):
            continue
        for kind, entity, prop in _iter_model_refs(json.loads(text)):
            if kind != "Column":
                continue
            col = columns.get(entity.lower(), {}).get(prop.lower())
            if col is not None:
                bindings.setdefault((path, col["table"]), set()).add(col["name"])
    return [{"part": path, "table": table, "columns": sorted(names)}
            for (path, table), names in sorted(bindings.items())]


def _visuals_projecting_stub_measures(model_parts, report_parts):
    """Visuals that project a measure whose whole expression is an inert ``BLANK()`` stub.

    THE FAMILY THIS BELONGS TO: structurally valid, semantically absent. When a calc cannot be
    translated the model emits ``measure 'X' = BLANK()`` so the reference still resolves -- and it
    resolves *perfectly*. The visual binds, `pbir_lint` is clean, `lint_visual_model_bindings` is
    clean (the measure genuinely exists), `powerbi-report-author validate` returns 0 errors, and the
    chart renders EMPTY. Measured on corpus workbook 0136 before 2.225.0: Sheet 3 projected
    ``complex nested``, which was a stub, while ``viz_fidelity`` recorded
    ``{"status": "rebuilt", "reason": null}``. The MODEL layer knew (the translation handoff lists
    the calc as needs-review); the VISUAL layer never repeated it.

    Every existing gate here asks "is this well-formed"; none asks "does it SAY anything". That is
    why no structural check can find this and why it has to read the measure's EXPRESSION.

    Fail-closed, and narrowly: only an expression that is EXACTLY the stub form counts. A measure
    that returns blank conditionally -- ``IF(<cond>, 1)``, the shape every keep-flag uses -- is
    doing its job, and flagging it would fire on correct output constantly. A stub is recognised by
    ``= BLANK()`` alone, optionally parenthesised/whitespaced, never by "contains BLANK".

    Returns ``[{"visual", "page", "measure"}]`` sorted, empty when nothing qualifies -- so a build
    with no stubbed calc is unaffected.
    """
    if not isinstance(model_parts, dict) or not isinstance(report_parts, dict):
        return []
    stub_re = re.compile(r"(?m)^\s*measure\s+(?:'([^']+)'|(\S+))\s*=\s*\(?\s*BLANK\s*\(\s*\)\s*\)?\s*$")
    stubs = set()
    for path, text in model_parts.items():
        if not (isinstance(path, str) and path.endswith(".tmdl") and isinstance(text, str)):
            continue
        for m in stub_re.finditer(text):
            name = m.group(1) or m.group(2)
            if name:
                stubs.add(name)
    if not stubs:
        return []

    out = []
    for path, content in sorted(report_parts.items()):
        if not (isinstance(path, str) and path.endswith("visual.json")
                and isinstance(content, str)):
            continue
        try:
            doc = json.loads(content)
        except (TypeError, ValueError):
            continue
        norm = path.replace("\\", "/").split("/")
        page = norm[-4] if len(norm) >= 4 else None
        named = set()
        for ref in _iter_measure_property_names(doc):
            if ref in stubs:
                named.add(ref)
        for measure in sorted(named):
            out.append({"visual": doc.get("name") or (norm[-2] if len(norm) >= 2 else None),
                        "page": page, "measure": measure})
    return out


def _iter_measure_property_names(node):
    """Every ``Measure.Property`` string anywhere in a visual document."""
    if isinstance(node, dict):
        meas = node.get("Measure")
        if isinstance(meas, dict) and isinstance(meas.get("Property"), str):
            yield meas["Property"]
        for value in node.values():
            for name in _iter_measure_property_names(value):
                yield name
    elif isinstance(node, list):
        for value in node:
            for name in _iter_measure_property_names(value):
                yield name


def _retire_unreferenced_colour_twins(model_parts, report_parts):
    """Drop colour twins the SHIPPING report does not reference -> ``(parts, [retired names])``.

    A colour twin is a hex-returning measure the report binds through Field-value conditional
    formatting (rung 3). Rungs 1 and 4 -- a native ``Conditional`` and a declared Visual Calculation
    -- paint the same encoding while referencing NO model object, so wherever one of them wins the
    twin is dead weight in the model and a stray entry in Desktop's field list.

    KEYED ON THE EMITTED ARTIFACT, deliberately, and this is the third form this decision has taken:

      1. a PROXY -- re-derive "would a rule win?" from the formula in the model build. Two predicates
         that must agree forever, which is the assemble/emit divergence this collection keeps fixing.
      2. a SHARED FACT -- have the report emit its decision and the model read it. Correct in
         principle, but MEASURED INERT: the report->model channel runs off the FIRST viz pass, which
         carries facts true of the SOURCE (a worksheet's palette is in the IR before anything binds)
         and cannot carry facts true of the OUTPUT (which rung wins is decided at emit time, from
         resolver state that pass does not have). Instrumented on ``0070_new_max``: 3 candidate
         records, ZERO colour facts.
      3. THIS -- ask the shipped bytes. No predicate at all, so there is nothing for two layers to
         disagree about, and it self-corrects if a future rung changes what it references.

    Runs on ``report_parts`` AFTER the reference cross-check, because that is the ``.pbip`` the user
    opens -- the same reason :func:`pbir_lint` is run there rather than on the first pass.

    Fail-closed in both directions: a twin is retired only when its name appears nowhere in the
    report AND nowhere else in the model (another measure may reference it), the name match is a
    substring test so an over-match KEEPS the twin, and any problem leaves ``model_parts``
    untouched.
    """
    try:
        if not report_parts:
            # No report to ask. Absence of evidence is not evidence of absence: retiring here would
            # strip every twin whenever report emission produced nothing, which is exactly when the
            # model is most likely to still be needed. Fail closed.
            return model_parts, []
        report_blob = "".join(str(v) for v in (report_parts or {}).values())
        names = set()
        for text in (model_parts or {}).values():
            names.update(_COLOUR_TWIN_DECL_RE.findall(str(text)))
        if not names:
            return model_parts, []

        model_blob = "".join(str(v) for v in (model_parts or {}).values())
        retired, out = [], dict(model_parts or {})
        for name in sorted(names):
            if name in report_blob:
                continue
            # A reference from elsewhere in the MODEL keeps it too. Its own declaration and its own
            # ``TableauFormula`` annotation both contain the name, so count references to the
            # DAX form ``[name]`` instead, which a declaration never produces.
            if ("[%s]" % name) in model_blob:
                continue
            retired.append(name)

        for name in retired:
            for path, text in list(out.items()):
                new = _drop_tmdl_measure_block(str(text), name)
                if new is not None:
                    out[path] = new
        return out, retired
    except Exception:
        return model_parts, []


def _drop_tmdl_measure_block(text, name):
    """Remove one ``\\tmeasure '<name>' = ...`` block from TMDL, or ``None`` if it is not there.

    A block owns its declaration line plus every following line that is blank or MORE indented; the
    next line at the measure's own indent starts a sibling. Written this way rather than by counting
    a fixed number of property lines because a measure carries a variable set of them (lineageTag,
    formatString, annotations), and a fixed count would silently eat a sibling's first line.
    """
    lines = str(text).split("\n")
    head = "\tmeasure '%s' =" % name
    start = next((i for i, l in enumerate(lines) if l.startswith(head)), None)
    if start is None:
        return None
    end = start + 1
    while end < len(lines) and (not lines[end].strip() or lines[end].startswith("\t\t")):
        end += 1
    # Keep one blank separator if the block was followed by a sibling, so the file does not
    # accumulate blank lines where twins were removed.
    while end > start + 1 and not lines[end - 1].strip():
        end -= 1
    if end < len(lines) and not lines[end].strip():
        end += 1
    return "\n".join(lines[:start] + lines[end:])


def _storage_decision_subject(label, descriptor=None, combine_datasources=None):
    """Name the thing a storage decision is owed FOR, in a message a reader can act on.

    A workbook's embedded datasources are consolidated into one model, and ``label`` is only the
    RANKED PRIMARY's caption -- so naming it as the subject of a failure a SECONDARY island owns
    sends the reader to the wrong datasource. Reported with #124, where the message read

        embedded datasource 'Big Data Source' needs a storage decision
          (... relation 'Orders.csv' has no resolvable columns ...)

    while both column-less relations belonged to 'Small Data Source' -- 'Big Data Source' was the one
    datasource in that workbook with nothing wrong with it. When the model spans several islands the
    subject is the consolidation, and every island is named; the per-island attribution of each
    individual reason rides inside the rationale (see ``combine_descriptors``).
    """
    if descriptor is None or not combine_datasources or len(combine_datasources) < 2:
        return "embedded datasource %r" % (label,)
    caps = [(d.get("caption") or d.get("name") or d.get("label")) for d in combine_datasources]
    caps = [c for c in caps if c]
    return "the consolidated model for %d embedded datasources (%s)" % (
        len(combine_datasources), ", ".join(repr(c) for c in caps))


def _build_datasource_pbip(entry, wb_detail, twb_text, result, ds, *, label, model_safe, dest,
                           folder_rel, report_base, viz_name, viz=None, ds_catalog=None,
                           approved_calc_dax=None, wb_id=None, pbip_dir=None,
                           descriptor=None, combine_datasources=None, storage_decisions=None,
                           semantic_colours=False, model_display_name=None):
    """Rebuild ONE embedded datasource into a self-contained ``.pbip`` and record it on ``entry``.

    Extracted verbatim from ``_attach_workbook_pbip`` so a workbook with several embedded datasources
    can build one PBIP per datasource with per-datasource error isolation -- a failure here marks only
    THIS ``entry`` skipped-loud (its own ``pbip_warnings``); sibling datasources still build. ``entry``
    is the per-datasource result dict; for the single/primary datasource the caller passes the
    workbook's own ``detail`` so the top-level keys stay byte-identical. ``wb_detail`` is always the
    workbook-level detail -- ``_rebuild_from_published_match`` reads the workbook ``binding_signal``
    from it. ``dest`` is the absolute output folder, ``folder_rel`` the reported ``pbip_folder``,
    ``report_base`` names the ``.Report``/``.pbip``, and ``viz_name`` is the viz report name. Never
    raises; appends honest ``pbip_warnings`` for every case it cannot faithfully bind.
    """
    entry.setdefault("pbip_warnings", [])
    entry.setdefault("pbip_ref_drops", [])
    warns = entry["pbip_warnings"]
    entry["bound_datasource"] = label
    # Flat-file Import (Excel/CSV bundled inside the .twbx): extract the embedded data to an ABSOLUTE
    # path under the bundle's data/ dir so the workbook .pbip opens AND loads. ``wb_id`` is the packaged
    # workbook (the .twbx path for a local source); a live DB embedded source has no flatfile_filename,
    # so this is a no-op there. ``migrate_datasource`` does the extraction (fail-closed).
    _ff_dest = None
    if wb_id is not None and pbip_dir:
        _ff_dest = os.path.join(os.path.dirname(os.path.abspath(pbip_dir)), "data", model_safe)
    # Reuse a sibling datasource's already-materialized flat-file data. A .twbx usually does NOT bundle
    # its extract -- the data lives in the published/sibling .tdsx that the estate migrated separately
    # (datasources are migrated before workbooks). When that datasource already landed its Excel/CSV at
    # an absolute path (``flatfile_path``) or read its .hyper to CSV (``table_csv_paths``), bind the
    # workbook's model to the SAME data so the workbook .pbip loads, instead of leaving the relative
    # path Power BI Desktop cannot open. When there is no sibling match, migrate_datasource still tries
    # to materialize data bundled in the .twbx itself (Excel/CSV, or an embedded .hyper extract).
    ff_path = None
    local_data = None
    if descriptor is not None and combine_datasources:
        # Consolidated model: each island's flat-file data was materialized when its datasource was
        # migrated separately (datasources run before workbooks). Merge every island's landed CSV set
        # into one ``local_data`` dict so the single combined model loads them all; the first Excel
        # ``flatfile_path`` seeds the scalar (per-relation connection facts route each table).
        merged_local = {}
        for _d in combine_datasources:
            cat = (ds_catalog or {}).get(
                _norm_ds(_d.get("caption") or _d.get("name") or _d.get("label")))
            if cat and not cat.get("__ambiguous__"):
                if cat.get("table_csv_paths"):
                    merged_local.update(cat["table_csv_paths"])
                if ff_path is None and cat.get("flatfile_path"):
                    ff_path = cat.get("flatfile_path")
        local_data = merged_local or None
        # >>> PATCH: embedded-only workbook -> ds_catalog is empty, so nothing backfilled the non-
        # primary islands. Lift EVERY island's bundled flat file straight from the .twbx and pin an
        # absolute per-relation ``flatfile_path`` so all islands' data lands AND loads. No-op when
        # there is nothing bundled to lift (live-DB islands, or a sibling supplied absolute paths).
        _land_combined_flatfiles(wb_id, descriptor, _ff_dest)
        # <<< PATCH
    elif ds_catalog:
        cat = ds_catalog.get(_norm_ds(ds.get("caption") or ds.get("name") or label))
        if cat and not cat.get("__ambiguous__"):
            ff_path = cat.get("flatfile_path")
            local_data = cat.get("table_csv_paths")
    # Consolidated model (combined descriptor): migrate_datasource would auto-extract calcs scoped to
    # the FIRST datasource island only (extract_calcs(tds_text, datasource=None)), silently dropping
    # every calculated field defined on a later island. Extract calcs GLOBALLY across all islands here
    # and pass them explicitly so the ONE consolidated model carries every island's measures and
    # dimension calcs. Fail-closed: any extraction error leaves them None -> migrate_datasource's own
    # auto-extraction (unchanged). The single-datasource branch (descriptor is None) passes calcs=None/
    # dim_calcs=None, byte-identical to omitting them, so its behaviour is untouched.
    calcs = dim_calcs = None
    if descriptor is not None:
        try:
            _m, _skipped, _dims = extract_calculations(twb_text, include_dimensions=True)
            calcs, dim_calcs = _m, _dims
        except Exception:
            calcs = dim_calcs = None
    try:
        res = migrate_datasource(twb_text, model_name=model_display_name or model_safe,
                                 storage_decision=_storage_decision_for(label, storage_decisions),
                                 datasource=(None if descriptor is not None else label),
                                 descriptor=descriptor,
                                 calcs=calcs, dim_calcs=dim_calcs,
                                 approved_calc_dax=approved_calc_dax,
                                 packaged_source=wb_id, flatfile_dest_dir=_ff_dest,
                                 flatfile_path=ff_path, local_data=local_data,
                                 local_data_from_extract=local_data is not None,
                                 # Composite grain keys for any scatter Tableau grains by 2+ Detail
                                 # dimensions. Read from the FIRST viz pass's IR, so the model emits
                                 # the key column before the second pass binds it. Empty (and the
                                 # model byte-identical) unless such a scatter exists.
                                 scatter_keys=_scatter_keys_from_ir(result),
                                 month_trunc_cols=_month_trunc_cols_from_ir(result),
                                 # The author's own discrete colour assignments, read from the
                                 # first viz pass so the model's colour twin paints the members the
                                 # colours the workbook actually declares. Empty -> Tableau's own
                                 # default categorical ramp, which is what an unauthored worksheet
                                 # renders.
                                 colour_palettes=_colour_palettes_from_ir(result),
                                 # Which date field the author actually put on a SHELF, read from the
                                 # first viz pass. The model build uses it to pick each fact's ACTIVE
                                 # calendar relationship instead of guessing from a naming
                                 # convention -- Salesforce writes pmdm__StartDate__c /
                                 # SystemModstamp, which match no convention, so those facts got NO
                                 # active date and lost their whole calendar hierarchy. Empty -> the
                                 # naming conventions, byte-for-byte as before.
                                 date_usage=_date_usage_from_ir(result),
        date_usage_by_island=_date_usage_by_island_from_ir(result),
                                 semantic_colours=semantic_colours)
    except Exception as exc:
        warns.append(_PBIP_WARN + f"could not rebuild embedded datasource {label!r} "
                     f"({type(exc).__name__}: {exc}) -- workbook .pbip skipped")
        return

    res_report = res.get("report") or {}
    # Honest flat-file data signal: when the embedded datasource names a flat file but the data could
    # NOT be materialized to an absolute path (no bundled file / a .hyper present but tableauhyperapi
    # not installed / fetched without includeExtract), the emitted model OPENS but loads no data. Warn
    # explicitly rather than silently shipping a broken model. Successful landings stay quiet.
    _ffd = res_report.get("flatfile_data")
    if _ffd:
        entry["flatfile_data"] = {"landed": bool(_ffd.get("landed")),
                                   "kind": _ffd.get("kind"), "reason": _ffd.get("reason"),
                                   "hyper_present": _ffd.get("hyper_present")}
    numeric_text = ((res_report.get("local_import") or {}).get("column_reconcile") or {}).get("numeric_text")
    if numeric_text:
        entry["extract_numeric_text"] = numeric_text
    if _ffd and not _ffd.get("landed"):
        _why = {
            "hyperapi_unavailable": "the workbook bundles a .hyper extract but the optional "
                                    "tableauhyperapi is not installed (pip install tableauhyperapi)",
            "no_bundled_data": "the workbook bundles neither the source file nor a .hyper extract -- "
                               "re-fetch the workbook with --include-extract",
            "not_a_package": "the embedded datasource carries no bundled data to land",
        }.get(_ffd.get("reason"), _ffd.get("reason") or "data could not be materialized")
        warns.append(_PBIP_WARN + f"embedded datasource {label!r} is flat-file but its data was not "
                     f"landed to an absolute path -- the model opens but loads no rows ({_why})")
    if res_report.get("fallback"):
        # Published-datasource workbook: its own embedded copy is a sqlproxy proxy stub with no
        # usable schema, so rebuilding it routes to the needs-storage-decision fallback. When the
        # estate already built the matching published datasource, rebuild the model from THAT real
        # schema -- carrying the workbook's own calculated fields so its view-local measures
        # translate -- and bind the report to it. Never guesses (a real datasource-name match is
        # required); any failure keeps the honest skip below (warn-never-wrong).
        #
        # NO ``descriptor is None`` GATE (#155). It used to skip recovery whenever a combined /
        # federated descriptor was present, on the rationale that "its islands are already real
        # schemas -- a fallback there is a genuinely-undoable shape". A reader measured the
        # counter-example: a published datasource PLUS one small embedded federated datasource is
        # both things at once, and the workbook was skipped entirely with "co-migrate its published
        # datasource" while the published rebuild was sitting there available -- 52 measures / 86.5%
        # translated once the gate was bypassed.
        #
        # Removing it cannot loosen the safety model, and the reason is structural rather than a
        # judgement call: this branch only runs when ``res_report["fallback"]`` is already set, i.e.
        # the model HAS ALREADY FAILED. The gate therefore never protected a good model -- it only
        # decided whether to attempt a recovery on a build that had nothing left to lose. The three
        # guards that do the protecting live in the callee, which takes no ``descriptor`` at all: a
        # catalog must exist, the binding signal must be ``published``, and the name must match
        # exactly one non-ambiguous entry. It returns None otherwise and the honest skip below
        # stands. A caller-side condition the callee never asked for is a second predicate that can
        # disagree with the first -- the same shape as a gate keyed on a proxy.
        published_name = (wb_detail.get("binding_signal") or {}).get("published_ds_name")
        if (ds_catalog or {}).get(_norm_ds(published_name)) is _AMBIGUOUS_CATALOG_ENTRY:
            warns.append(_PBIP_WARN + f"multiple datasource exports match {published_name!r}; "
                         "keep only the intended export and re-run -- workbook .pbip not bound")
            return
        recovered = _rebuild_from_published_match(wb_detail, twb_text,
                                                  model_display_name or model_safe, ds_catalog,
                                                  approved_calc_dax=approved_calc_dax)
        if recovered is not None:
            res = recovered
            res_report = res.get("report") or {}
        if res_report.get("fallback"):
            _dec = res_report.get("storage_decision") or {}
            rationale = _dec.get("rationale") or "undoable shape"
            subject = _storage_decision_subject(label, descriptor, combine_datasources)
            # An OPERATOR-supplied DirectLake decision is an outcome, not an unanswered question:
            # the answer WAS given, and what it produces is a landing plan rather than a model. The
            # plan has to reach disk -- promising one in a warning and writing nothing is exactly
            # the silent gap #116 reported. Everything else keeps the original demand wording.
            if _dec.get("fallback") == FALLBACK_LAND_TO_DELTA and res_report.get("landing_plan"):
                plan_rel = f"landing_plans/{model_safe}.landing_plan.json"
                try:
                    plan_abs = os.path.join(pbip_dir or dest, os.pardir, plan_rel)
                    plan_abs = os.path.normpath(plan_abs)
                    os.makedirs(os.path.dirname(plan_abs), exist_ok=True)
                    with open(plan_abs, "w", encoding="utf-8") as fh:
                        json.dump(res_report["landing_plan"], fh, indent=2)
                    entry["landing_plan"] = plan_rel
                    warns.append(_PBIP_WARN + f"{subject} was resolved by an OPERATOR DECISION to "
                                 f"land-to-Delta + DirectLake, so a landing plan was written to "
                                 f"{plan_rel} instead of a direct-upstream model ({rationale})")
                except OSError as exc:
                    warns.append(_PBIP_WARN + f"{subject} chose land-to-Delta + DirectLake but its "
                                 f"landing plan could not be written ({exc}) ({rationale})")
                return
            warns.append(_PBIP_WARN
                         + f"{subject} "
                         f"needs a storage decision ({rationale}) "
                         f"-- workbook .pbip skipped (model lands separately)")
            return

    report_parts = _rebind_report_byPath(result["parts"], model_safe)
    final_viz = result
    # Authoritative emitted-model facts for the workbook path (additive). Recorded HERE, after any
    # published-datasource fallback recovery has settled which model actually won, and taken from
    # what the build PRODUCED rather than from the source inventory -- so the storage mode and the
    # table/column counts a consumer reads are the ones in the emitted TMDL, not an estimate of them.
    _sd = res_report.get("storage_decision") or {}
    _manifest = res_report.get("model_manifest") or {}
    _tabs = _manifest.get("tables") or res_report.get("tables") or []
    entry["model_facts"] = {
        "storage_mode": _sd.get("mode"),
        "connector": _sd.get("connector"),
        "table_count": len(_tabs),
        "column_count": len(_manifest.get("columns") or []),
    }
    # Model-fact rebind: now that the real model is in hand, re-run the viz stage ONCE with the
    # model build's facts so the report binds to what the model actually emitted (the contract is
    # model build -> facts -> single-pass viz). Two consumed facts, both additive + best-effort:
    #  * date_binding -- date axis pills on the ACTIVE business date bind to the shared marked Date
    #    table (Date[Year], ...), routing time intelligence through the calendar instead of the
    #    fact's raw date column.
    #  * measure_binding -- workbook-local calc / quick-table-calc pills the model translated into
    #    named ``_Measures`` measures rebind to those real, token-keyed measures (warn-never-wrong:
    #    only translated/assisted-approved entries bind; anything else degrades-and-warns in viz).
    #  * row_count_binding -- implicit object-id COUNT(*) pills (which carry no calc token) rebind to
    #    the model's per-fact COUNTROWS measure by table name, so a dashboard's row-count value (e.g.
    #    the pilot's COUNT(Orders) line) lands on the real measure instead of being left unbound.
    #  * param_binding -- dashboard parameter controls + parameter-driven measure/calc filters rebind
    #    to faithful slicers (a real dimension column, or the model's disconnected picker table) and a
    #    visual-level flag = 1 filter (a model-owned relative-date / window flag MEASURE), clearing the
    #    "not rebuilt as a slicer yet" / "aggregate-measure filter not mapped" warnings. Warn-never-
    #    wrong: a slicer needs a model-confirmed target column/picker, a flag binds only when the
    #    measure is translated/assisted-approved; anything unconfirmed keeps its standing warning.
    # Either failure (or a model with no usable Date table / no calc measures / no row-count measure)
    # silently keeps the standing source-column / deferred binding.
    date_binding = _date_binding_from_model(res_report)
    row_count_binding = _row_count_binding_from_model(res_report)
    # Scope each flag measure's visual-level filter to the worksheets that placed the source calc
    # (additive enrichment of report["filter_bindings"]; no-op when there are no flags).
    _scope_flag_visuals(twb_text, res_report)
    param_binding = _param_binding_from_model(res_report)
    # A parameter used purely as a single-column equality filter ([Col] = [Parameters].[P]) is most
    # faithfully a plain slicer on that real column -- not a disconnected what-if table. Resolve those
    # directly from the workbook's filter calcs and merge them in (these workbook-confirmed column
    # slicers take precedence over any value/field model object for the same parameter).
    wb_slicers = _param_slicers_from_workbook(twb_text, res_report)
    if wb_slicers:
        if not isinstance(param_binding, dict):
            param_binding = {"slicers": {}, "flags": {}}
        # Do not clobber a disconnected parameter picker whose parameter actively drives a
        # per-visual ``row_filter`` (e.g. a dynamic ``source-field`` parameter like
        # ``pSelectOpportunityOwner`` where single-owner visuals filter to the selected owner
        # while sibling Benchmark visuals on the same page must remain unfiltered across all owners).
        _rf_params = set()
        for _fb_spec in ((res_report or {}).get("filter_bindings") or {}).values():
            if (isinstance(_fb_spec, dict)
                    and isinstance(_fb_spec.get("row_filter"), dict)
                    and _fb_spec.get("visuals")):
                _pi = (_fb_spec.get("param_internal") or "").strip().strip("[]").lower()
                if _pi:
                    _rf_params.add(_pi)
        merged = dict(param_binding.get("slicers") or {})
        for _wk, _wv in wb_slicers.items():
            _wk_norm = str(_wk or "").strip().strip("[]").lower()
            if _wk in merged and _wk_norm in _rf_params:
                continue
            merged[_wk] = _wv
        param_binding["slicers"] = merged
        param_binding.setdefault("flags", {})
    measure_binding = _measure_binding_from_model(res_report, param_binding=param_binding)
    field_model_table, field_map, _ambiguous_names = _field_map_from_model(res_report)
    # A DECLARED Tableau blend whose two sides landed as unrelated model tables. Reported here
    # because the model manifest (which says where each field landed) only exists once the model is
    # built. See ``_blend_link_warnings``: the keys are quoted from Tableau, not guessed.
    warns.extend(_blend_link_warnings(twb_text, res_report))
    # A landed table with NO relationship to anything returns its GRAND TOTAL identically on every
    # row of a breakdown, and every structural gate passes. Where the source declares a join we
    # already recover it, so an orphan means the source declared none -- which cannot be invented,
    # only reported (issue #107).
    for _orphan in (res_report or {}).get("orphan_tables") or []:
        _shared = _orphan.get("shared_with_fact") or []
        _extra = ("; it shares %s with %r, which are the candidate join keys"
                  % (", ".join(repr(c) for c in _shared[:6]), _orphan.get("fact_table"))
                  if _shared and _orphan.get("fact_table") else "")
        _dupe = (" This also means the model carries TWO date tables: this one from the source, and "
                 "the synthetic Date table the fact is actually related to."
                 if _orphan.get("duplicate_date_dimension") else "")
        warns.append(
            _PBIP_WARN + ("table %r landed with NO relationship to any other table -- a measure "
                          "broken down by its columns returns the whole table's GRAND TOTAL "
                          "identically for every member, and no structural gate can see that. The "
                          "source declared no join for it, so none was invented%s.%s"
                          % (_orphan.get("table"), _extra, _dupe)))
    # ISSUE #103, option (b). Where one datasource genuinely carries the same caption on two of its
    # tables, no datasource-scoped key could be emitted (there is nothing to prefer), so resolution
    # falls through to the bare caption -- i.e. the FIRST table written claims it. That is a guess,
    # and a guess that renders perfectly while being arithmetically wrong is the worst failure mode
    # this pipeline has. Report it, so the reader can check the one pill instead of trusting silence.
    for _amb in _ambiguous_names or []:
        _ds, _, _cap = str(_amb).partition("||")
        warns.append(
            _PBIP_WARN + ("field %r is ambiguous within datasource %r (the same column name exists "
                          "on more than one of its tables) -- any visual using it without a "
                          "matching Tableau relation name binds to whichever table was written "
                          "first; verify its table is the one you expect"
                          % (_cap or _amb, _ds)))
    # column_binding -- calc DIMENSION pills (a crosstab axis built from a Tableau calculated field)
    # rebind to the REAL model table+column the datasource build emitted, so a calc-dimension crosstab
    # stays a matrix bound to real fields (e.g. Sheet1[Director]) instead of the datasource-caption
    # fallback that ships an empty/mis-bound visual. Read from the BUILT model parts (res["parts"]);
    # None when the model materialised no such calc column (byte-unchanged standing resolution).
    column_binding = _column_binding_from_model(res.get("parts"))
    if column_binding is None and isinstance(res.get("parts"), dict):
        _all_live = set()
        for _pp, _pc in res["parts"].items():
            if isinstance(_pc, str) and str(_pp).replace("\\", "/").endswith(".tmdl"):
                _tm, _bc, _sc, _lc = _parse_tmdl_column_type_sets(_pc)
                if _tm:
                    for _c in _lc:
                        _all_live.add((_tm, _c))
        if _all_live:
            column_binding = {"columns": {}, "live_columns": [list(pair) for pair in sorted(_all_live)]}
    # Which state-grain geo columns got a normalising region companion, read back from the
    # SHIPPED TMDL so a choropleth can only bind to a column that really exists.
    region_binding = _region_binding_from_model(res.get("parts"))
    month_trunc_binding = _month_trunc_binding_from_model(res.get("parts"))
    # Packaged dashboard images (logos / export-filter-info icons stored inside the .twbx). Extracted
    # once here and threaded to the viz stage so each image object rebuilds as a positioned PBIR image
    # visual. Empty for a bare .twb / live source (never-regress: viz emits no image visuals).
    wb_images = _twbx_images(wb_id)
    if (date_binding or measure_binding or row_count_binding or param_binding
            or field_map or column_binding or wb_images or month_trunc_binding) and viz is not None:
        try:
            _extra_viz_kw = {}
            if region_binding and _viz_accepts(viz, "region_binding"):
                _extra_viz_kw["region_binding"] = region_binding
            if month_trunc_binding and _viz_accepts(viz, "month_trunc_binding"):
                _extra_viz_kw["month_trunc_binding"] = month_trunc_binding
            rebuilt = viz(twb_text, viz_name,
                          date_binding=date_binding, measure_binding=measure_binding,
                          row_count_binding=row_count_binding, param_binding=param_binding,
                          model_table=field_model_table, field_map=field_map,
                          column_binding=column_binding, resources=wb_images or None,
                          **_extra_viz_kw)
            if isinstance(rebuilt, dict) and rebuilt.get("parts"):
                report_parts = _rebind_report_byPath(rebuilt["parts"], model_safe)
                final_viz = rebuilt
                report_parts, wrapped_model_parts, row_wraps = _apply_row_predicate_wrapped_measures(
                    report_parts, res.get("parts"), rebuilt, res_report)
                if row_wraps:
                    res["parts"] = wrapped_model_parts
                    entry["row_predicate_wrap"] = {
                        "visuals": len(row_wraps),
                        "projections": sum(r.get("wrapped", 0) for r in row_wraps),
                        "worksheets": sorted({r.get("worksheet") for r in row_wraps
                                              if r.get("worksheet")}),
                    }
                    _recheck_openability_after_wrap(res_report, wrapped_model_parts)
                report_parts, wrapped_model_parts, swap_merges = _apply_parameter_sheet_swap_merges(
                    report_parts, res.get("parts"), rebuilt, param_binding, res_report=res_report)
                if swap_merges:
                    res["parts"] = wrapped_model_parts
                    entry["sheet_swap_merge"] = {
                        "visuals": len(swap_merges),
                        "pairs": [f"{m['active_ws']} <-> {m['collapsed_ws']}" for m in swap_merges],
                    }
                    _prune_merged_sheet_swap_warnings(rebuilt, swap_merges)
                    _recheck_openability_after_wrap(res_report, wrapped_model_parts)
                report_parts, wrapped_model_parts, dyn_titles = _apply_dynamic_title_measures(
                    report_parts, res.get("parts"), rebuilt)
                if dyn_titles:
                    res["parts"] = wrapped_model_parts
                    entry["dynamic_titles"] = dyn_titles
                    _recheck_openability_after_wrap(res_report, wrapped_model_parts)
                report_parts, wrapped_model_parts, col_sorts = _apply_matrix_column_sorts(
                    report_parts, res.get("parts"), rebuilt)
                if col_sorts:
                    res["parts"] = wrapped_model_parts
                    entry["matrix_column_sorts"] = col_sorts
                    _recheck_openability_after_wrap(res_report, wrapped_model_parts)
                report_parts, wrapped_model_parts, hm_fonts = _apply_heatmap_contrast_font_colors(
                    report_parts, res.get("parts"))
                if hm_fonts:
                    res["parts"] = wrapped_model_parts
                    entry["heatmap_contrast_fonts"] = hm_fonts
                    _recheck_openability_after_wrap(res_report, wrapped_model_parts)
                if date_binding:
                    entry["date_rebind"] = {"date_table": date_binding["date_table"],
                                             "active_keys": date_binding["active_keys"]}
                if measure_binding:
                    entry["measure_rebind"] = {
                        "count": len((measure_binding.get("measures") or {}))}
                if row_count_binding:
                    entry["row_count_rebind"] = {
                        "count": len((row_count_binding.get("measures") or {}))
                        + (1 if row_count_binding.get("default") else 0)}
                if param_binding:
                    entry["param_rebind"] = {
                        "slicers": len((param_binding.get("slicers") or {})),
                        "flags": len((param_binding.get("flags") or {}))}
                if field_map:
                    entry["field_rebind"] = {
                        "count": len(field_map), "model_table": field_model_table}
                if column_binding and column_binding.get("columns"):
                    entry["column_rebind"] = {
                        "count": len((column_binding.get("columns") or {}))}
                # The rebound report -- not the pre-rebind first pass -- is what lands in the
                # openable .pbip, so refresh the per-worksheet fidelity + implicit-row-count tally
                # from it. Now-bound row counts / measures / params clear their warnings here, so the
                # reported fidelity matches the project the user actually opens (warn-never-wrong: any
                # warning the rebound run still emits is carried, never masked).
                entry["viz_fidelity"] = _viz_fidelity(rebuilt)
                # Carry the full per-visual remediation worklist too (see ``_viz_worklist``): the
                # rebound pass is what lands in the openable .pbip, so its worklist is the one a
                # remediator should act on.
                _wl = _viz_worklist(rebuilt)
                if _wl is not None:
                    entry["remediation_worklist"] = _wl
                entry["viz_implicit_row_count"] = sum(
                    1 for w in (rebuilt.get("warnings") or [])
                    if "implicit row count" in (w.get("reason") or ""))
                # The visual-calculation rollup must likewise reflect the rebound pass -- the
                # first pass has no row-count binding, so view-only quick calcs whose base is the
                # implicit COUNT(*) only resolve here (base measure Count Orders binds in pass 2).
                _vc_rollup = _visual_calc_rollup(rebuilt)
                if _vc_rollup:
                    entry["visual_calculations"] = _vc_rollup
                _cs_rollup = _color_scale_rollup(rebuilt)
                if _cs_rollup:
                    entry["color_scale_defaults"] = _cs_rollup
                _mf_rollup = _measure_filter_rollup(rebuilt)
                if _mf_rollup:
                    entry["measure_filters_needs_review"] = _mf_rollup
        except Exception as exc:
            warns.append(_PBIP_WARN + f"model-fact rebind skipped ({type(exc).__name__}: {exc}) -- "
                         f"report binds to the standing source/deferred fields")
    # M1.3 ref cross-check: now that the real model is in hand, drop any viz projection that
    # references a measure/column the model did not emit (an optimistic `_Measures[caption]` bind
    # that dangles), so the whole viz layer is warn-never-wrong on field references -- not just MV.
    report_parts, ref_drops, ref_rebinds = _crosscheck_report_refs(
        report_parts, res.get("parts"),
        swap_specs=(res_report.get("field_parameters") or {}).get("specs") or None)
    if ref_rebinds:
        entry["pbip_ref_rebinds"] = ref_rebinds
        for r in ref_rebinds:
            warns.append(_PBIP_WARN + f"visual {r['visual']!r} rebound {len(r['rebound'])} "
                         f"measure reference(s) to a field parameter (the model remodeled a "
                         f"parameter-driven measure): {', '.join(r['rebound'])} -- keep a slicer on "
                         f"the field parameter to drive which measure is shown")
    if ref_drops:
        entry["pbip_ref_drops"] = ref_drops
        for d in ref_drops:
            tail = " (visual emptied)" if d["emptied"] else ""
            warns.append(_PBIP_WARN + f"visual {d['visual']!r} dropped {len(d['dropped'])} "
                         f"reference(s) the model did not emit: {', '.join(d['dropped'])}{tail}")
    # A binding that names the WRONG TABLE passes the cross-check above, because that check is
    # table-blind by construction (#166). Disclosed rather than dropped: the cross-check's contract
    # is drop-rather-than-mis-bind and this fires on nothing the corpus can build, so a drop here
    # would be a behaviour change with no measured subject.
    _ent_mismatch = _entity_binding_mismatches(report_parts, res.get("parts"))
    if _ent_mismatch:
        entry["pbip_entity_binding_mismatches"] = _ent_mismatch
        for m in _ent_mismatch[:8]:
            warns.append(_PBIP_WARN + f"binding '{m['entity']}'[{m['column']}] names a table that "
                         f"does not own that column -- it lives on {', '.join(m['owned_by'])}. "
                         f"Power BI reports Missing_References once real data lands; while the "
                         f"partition is a stub it renders empty either way")
    # A colour twin nothing in the SHIPPING report references is dead weight -- rungs 1 and 4 paint
    # the same encoding without any model object. Keyed on the emitted bytes rather than on a
    # predicate, so no two layers can disagree about it. Runs here, after the cross-check, because
    # this is the .pbip the user opens, and before anything is written -- a fresh build emits no
    # .pbi/cache.abf at all (measured: 0 across the corpus), so there is no cache to invalidate.
    _pruned_parts, _retired_twins = _retire_unreferenced_colour_twins(
        res.get("parts"), report_parts)
    if _retired_twins:
        res["parts"] = _pruned_parts
        entry["colour_twins_retired"] = list(_retired_twins)
    # DISCLOSE A VISUAL THAT PROJECTS AN INERT STUB. A `= BLANK()` measure resolves perfectly, so
    # every structural gate above passes while the chart renders empty -- the model layer knows the
    # calc could not be translated and the visual layer never repeated it. Read on the SHIPPING
    # parts, after the cross-check and after twin retirement, so it describes the .pbip the user
    # opens rather than an intermediate.
    _stub_visuals = _visuals_projecting_stub_measures(res.get("parts"), report_parts)
    if _stub_visuals:
        entry["visuals_projecting_stub_measures"] = _stub_visuals
    # A published datasource reached only as a SECONDARY used to land as an empty table pointed at
    # localhost, with no gate and no flag, while sibling workbooks whose PRIMARY was published gated
    # honestly (#174). Read on the SHIPPING model parts so it describes what the user opens.
    _phantom = _phantom_published_proxy_tables(res.get("parts"))
    if _phantom:
        entry["phantom_published_proxy_tables"] = _phantom
        _names = ", ".join(sorted({str(p.get("database")) for p in _phantom if p.get("database")}))
        warns.append(
            _PBIP_WARN + "the model carries a published-datasource proxy bound to 'localhost' "
            f"({_names or 'unnamed'}) -- an internal Tableau address, not a reachable endpoint, so "
            "that table opens EMPTY and every visual over it is blank. Co-migrate the published "
            "datasource and rebind, or remove the dependency; a workbook whose PRIMARY datasource is "
            "published is gated for this reason, and this one reached it as a SECONDARY")
    # PROVE the cross-check above actually left nothing dangling, on the BYTES THAT SHIP.
    # ``_crosscheck_report_refs`` is supposed to drop or rebind every reference the model did not
    # emit; this asserts the result rather than trusting it. reference_gate proves the same invariant
    # for the DAX the second compiler writes -- nothing proved it for PBIR, where the failure is
    # WORSE: a visual bound to a column or measure the model does not contain neither errors nor
    # fails validation, it just renders EMPTY, so it reads as a data problem rather than a binding
    # problem, and ``powerbi-report-author validate`` reports 0 errors for it.
    #
    # Checked on ``report_parts`` AFTER the cross-check, because that is the .pbip the user opens.
    # Linting the pre-crosscheck parts instead reports references this stage has already removed --
    # the same first-pass-vs-shipped-artifact trap that makes ``out/reports/`` look wrong when the
    # project beside it is correct. The surface comes from the emitted TMDL, not ``model_manifest``:
    # the manifest covers data tables, so it does not know the generated Date table's calculated
    # columns or the parameter tables, and flags every valid reference to them (measured: 48 false
    # positives on one workbook). Fail-safe: any problem here leaves the run exactly as it was.
    formatting_drops = []
    try:
        import pbir_lint as _pbir_lint
        import reference_gate as _ref_gate
        model_surface = _ref_gate.build_model_surface(tmdl_parts=(res or {}).get("parts") or {})
        formatting_drops = _strip_unbound_visual_formatting(report_parts or {}, model_surface)
        _dangling = _pbir_lint.lint_visual_model_bindings(report_parts or {}, model_surface)
    except Exception as exc:
        warns.append(_PBIP_WARN + f"PBIR model binding check did not complete ({type(exc).__name__})")
        _dangling = []
    if formatting_drops:
        entry["pbip_formatting_ref_drops"] = formatting_drops
    _record_final_binding_warnings(entry, final_viz, ref_drops, formatting_drops)
    if _dangling:
        entry["viz_dangling_bindings"] = {"count": len(_dangling), "problems": _dangling[:20]}
        warns.append(_PBIP_WARN + f"{len(_dangling)} visual field reference(s) name a model object "
                     f"that does not exist -- those visuals render EMPTY and report no error; "
                     f"first: {_dangling[0]}")
    # THE REST OF THE LINTER, on the same shipped bytes (#144 follow-up). Until now the estate path
    # called ONLY ``lint_visual_model_bindings``, so R3-R9 -- unknown visualType, theme-name
    # mismatch, card display units, nativeQueryRef uniqueness, empty pageOrder, dangling SelectRef,
    # missing required role -- were inert during an actual migration. They ran in pytest against one
    # representative workbook and nowhere else.
    #
    # Found by a per-emit-path corpus reach census: ``lint_pbir_parts`` was reached by 0 of 29
    # workbooks. That made the #144 fix incomplete in its own terms -- the issue was "the engine DoD
    # cannot detect structurally-invalid PBIR it emits", and the rule added for it did not run when
    # the engine emitted. Same exposure applied to R8. It is the #141 shape once more: a check whose
    # value is decided by whether anything calls it.
    #
    # Reported as a WARN rather than a hard failure on first wiring, deliberately: these rules have
    # never run against real estate output, so their true firing rate is unmeasured on anything but
    # the corpus. Escalating a never-executed check straight to a build failure is the mistake the
    # 2.154.0 sequencing note exists to prevent -- fix what fires, prove zero, then escalate.
    _lint = None
    if report_parts:
        try:
            _lint = _pbir_lint.lint_pbir_parts(report_parts)
        except Exception as exc:
            warns.append(_PBIP_WARN + f"PBIR structural lint did not complete ({type(exc).__name__}); "
                         "the report was not verified by that check")
    # ``lint_visual_model_bindings`` runs inside ``lint_pbir_parts`` too when a surface is supplied;
    # here it is called without one, so the two result sets are disjoint by construction.
    if _lint:
        entry["viz_lint"] = {"count": len(_lint), "problems": _lint[:20]}
        warns.append(_PBIP_WARN + f"{len(_lint)} PBIR validity violation(s) in the emitted report "
                     f"(pbir_lint); first: {_lint[0]}")
    _annotate_fidelity_evidence(entry.get("viz_fidelity"), _lint,
                                final_viz.get("candidate_records"), report_parts)
    model_parts = res["parts"]
    if model_display_name is not None:
        model_parts = {**model_parts, PLATFORM_NAME_MARKER: "1\n"}
    path_notice = None
    if os.name == "nt":
        issues = _desktop_pbip_path_issues(dest, model_safe, model_parts, report_base, report_parts)
        if issues:
            compact = "model"
            compact_model = None
            compact_report = None
            if (model_display_name is None and _windows_path_units(model_safe) > len(compact)
                    and _model_platform_uses_name(model_parts, model_safe)):
                compact_model = {**model_parts, PLATFORM_NAME_MARKER: "1\n"}
                compact_report = _rebind_report_byPath(report_parts, compact)
            if compact_report is not None and not _desktop_pbip_path_issues(
                    dest, compact, compact_model, report_base, compact_report):
                message = (
                    f"Shortened the inner semantic-model folder from {model_safe}.SemanticModel "
                    f"to {compact}.SemanticModel because the original paths exceed Power BI Desktop "
                    f"limits ({'; '.join(issues)}). The report now binds to the shorter folder; "
                    f"project, report, table and Fabric item names are unchanged. Open the "
                    f".pbip and keep its sibling folders together; do not rename them by hand.")
                path_notice = {"status": "model_folder_shortened", "message": message}
                model_safe, model_parts, report_parts = compact, compact_model, compact_report
            else:
                path_notice = {"status": "over_budget", "message": (
                    f"Power BI Desktop can refuse to open or save this project even though the bundle "
                    f"can be written ({'; '.join(issues)}). No automatic folder change was applied. "
                    f"Re-run with a shorter output root (e.g. -o C:\\tfmig) or use --physical-names "
                    f"for shorter project folders. Enabling Windows long paths alone is not a reliable "
                    f"fix. Verify open and Save in Desktop before handing off the project.")}
    projected = _longest_projected_path(dest, model_safe, model_parts, report_base, report_parts)
    try:
        if os.path.isdir(dest):
            shutil.rmtree(_win_long_path(dest))
        write_local_pbip(model_parts, dest, model_name=model_safe, report_name=report_base,
                         report_parts=report_parts, project_name=report_base)
    except OSError as exc:
        # 1c: a write failure is reported LOUD (failed), classified (path-length vs generic), never a
        # silent skip -- so a MAX_PATH failure on a published-DS workbook is not masked as "published
        # DS not in scope".
        cause = _classify_pbip_write_error(exc, projected)
        _record_pbip_write_failure(entry, warns, cause=cause, dest=dest, projected=projected, exc=exc)
        return

    entry.update(pbip_status="built",
                  pbip_folder=folder_rel,
                  bound_model=model_safe,
                  column_prune=res_report.get("column_prune"),
                  model_translation_handoff=res_report.get("translation_handoff"))
    if parameter_warnings := (res_report.get("value_parameters") or {}).get("warnings"):
        entry["parameter_warnings"] = parameter_warnings
    if fanout := res_report.get("physical_join_fanout"):
        entry["physical_join_fanout"] = fanout
    if path_notice:
        entry["pbip_desktop_path"] = path_notice
        warns.append(_PBIP_WARN + path_notice["message"])
    # How many pages the emitted report declares. A report is only openable if it declares at least
    # one -- Desktop crashes on an empty ``pageOrder`` rather than opening an empty report -- so this
    # feeds the definition-of-done's loud openability gate. Additive; read from the written PBIR so
    # it reflects what actually landed on disk, not what the emitter intended.
    entry["pbip_page_count"] = _pbir_page_count(dest)
    # Surface the model's structural openability self-check (produced by the datasource build) onto the
    # entry so the workbook definition-of-done can FAIL LOUD when a report bound to a non-openable model
    # (e.g. a duplicate column that survived to TMDL) is produced -- a built .pbip is not the same as an
    # openable one. Additive; absent/malformed -> no axis contribution.
    _selfcheck = res_report.get("openability_selfcheck")
    if isinstance(_selfcheck, dict):
        entry["openability_selfcheck"] = _selfcheck
    # Honest disclosure (additive): any island that landed as a needs-review M partition scaffold
    # (an unmapped connector consolidated alongside mapped ones) is surfaced here so a stubbed-not-
    # dropped table is visible at the estate level -- for a consolidated workbook the model is built
    # in this path, so its stubbed partitions are not counted in the datasource-level rollup.
    _needs_review = res_report.get("partitions_needs_review")
    if _needs_review:
        entry["partitions_needs_review"] = _needs_review
    stub_bindings = _pbip_stub_column_bindings(model_parts, report_parts or {})
    if stub_bindings:
        entry["pbip_stub_column_bindings"] = stub_bindings


def _connection_facts(descriptor):
    """Every distinct upstream connection a descriptor binds, as credential-gate facts.

    A Tableau datasource can federate SEVERAL live systems at once (Azure SQL + Snowflake +
    Databricks in one datasource is a real, shipped shape), and the emitted model binds each table
    to its own connection. Reporting only the datasource's primary ``connection_class`` therefore
    understates what a migration will actually touch -- for a credential gate that is not merely
    incomplete, it reads as "one system to authenticate" when the true answer is three.
    """
    conns = (descriptor or {}).get("connections") or {}
    out = []
    for cid in sorted(conns):
        c = conns[cid]
        if not isinstance(c, dict):
            continue
        out.append({
            "connection_class": c.get("connection_class"),
            "server": c.get("server") or None,
            "database": c.get("database") or None,
            "warehouse": c.get("warehouse") or None,
            "schema": c.get("schema") or None,
            "auth_method": c.get("auth_method") or None,
        })
    return out


def _embedded_datasource_telemetry(twb_text, all_ds):
    """Per-embedded-datasource connection telemetry for the WORKBOOK path.

    The datasource path reports what it connected to (``connector``, ``storage_mode``, counts) from
    ``ds_details``; a workbook has no standalone datasource asset, so that block stayed empty even
    though the workbook path had already parsed every embedded datasource and emitted correct,
    distinct connectors for them. Anything consuming ``report.json`` to answer "what live systems
    will this model touch?" got ``[]`` and had to re-derive the answer by parsing connector function
    names back out of the emitted TMDL -- fragile, and a duplicate of work already done here.

    Best-effort by construction: a datasource whose descriptor will not parse still reports the
    inventory facts it does have, so one bad datasource cannot blank the whole block.
    """
    out = []
    for ds in all_ds or []:
        label = ds.get("label") or ds.get("caption") or ds.get("name")
        entry = {
            "caption": ds.get("caption") or ds.get("name") or label,
            "label": label,
            "connection_class": ds.get("connection_class"),
            "named_connection_count": ds.get("named_connection_count"),
            "table_count": ds.get("table_count"),
            # ADDITIVE (#182). The datasource path's ``ds_details`` emits ``tables: [...]``; this
            # path emitted only the count, so a workbook model could be checked per-MODEL and not
            # per-TABLE. Same names, from the same ``_table_display`` the emitted TMDL filenames
            # use, so they join to the model with no mapping step. Defaults to ``[]`` rather than
            # being absent, so a consumer can tell "no tables" from "this engine predates the key".
            "tables": list(ds.get("tables") or []),
            "connections": [],
        }
        try:
            entry["connections"] = _connection_facts(parse_tds(twb_text, label))
        except Exception:
            pass
        out.append(entry)
    return out


def _locale_dependent_flatfile_warnings(twb_text, all_ds):
    """Warnings for relations whose typed M would depend on the machine's ambient locale.

    A legacy ACE workbook (``.xls``/``.xlsb``) returns its cells as text ALREADY RENDERED in the
    host's locale, so ``Table.TransformColumnTypes`` parses them with whatever locale refreshes the
    model. On a comma-decimal host every decimal column is silently corrupted by ``10^decimals`` --
    measured at 493x on one column and 6,285x on another IN THE SAME TABLE, with the model building,
    refreshing, and passing TMDL deserialization, M syntax, the openability self-check and a
    persisted cache (issue #110). Only a numeric oracle caught it.

    No culture can be PROVEN for that source -- the rendering locale is not knowable at generation
    time and not observable from within M -- and a wrong guess is worse than none, so this reports
    it with the remedy instead. Every other flat file has its culture pinned at emission.
    """
    warns = []
    for ds in all_ds or []:
        label = ds.get("label") or ds.get("caption") or ds.get("name")
        try:
            rows = locale_dependent_flatfile_relations(parse_tds(twb_text, label))
        except Exception:
            continue
        for row in rows:
            warns.append(
                _PBIP_WARN + ("table %r reads a LEGACY Excel workbook (%s), whose cells arrive as "
                              "text already rendered in the refreshing machine's locale -- on a "
                              "comma-decimal host every decimal column inflates by 10^decimals and "
                              "every structural gate still passes. Convert the source to .xlsx or "
                              "CSV (or add an explicit culture to this partition) before trusting "
                              "its numbers"
                              % (row["table"], os.path.basename(row.get("path") or "") or "unknown")))
    return warns


def _attach_workbook_pbip(detail, twb_text, result, safe_base, pbip_dir, viz=None, ds_catalog=None,
                          approved_calc_dax=None, wb_id=None, storage_decisions=None,
                          semantic_colours=False):
    """Build ONE openable, self-contained workbook ``.pbip`` project and record it on ``detail``.

    Every embedded datasource in the workbook is rebuilt into a SINGLE semantic model. A workbook with
    one datasource yields it directly; a workbook with several has their descriptors combined into one
    model whose tables are disconnected islands -- each bound to its own upstream connection, exactly
    like a federated multi-connection datasource -- sharing only the assembler's synthesized Date
    dimension. Either way the layout is the established flat ``pbip/<WB>/{<Model>.SemanticModel,
    <WB>.Report, <WB>.pbip}`` and the single rebuilt report binds to that one model by path, so a
    dashboard whose views span datasources rebuilds in one pass instead of being split. Purely additive:
    it never alters the bare ``reports/`` write. Sets ``pbip_status``/``pbip_folder``/``bound_model``/
    ``bound_datasource``/``model_translation_handoff`` and appends honest ``pbip_warnings`` for every
    case it cannot faithfully bind (no embedded datasource, a datasource that will not parse, a
    needs-storage-decision fallback, write failure). Never raises.
    """
    detail.update(pbip_status="skipped", pbip_folder=None, bound_model=None,
                  bound_datasource=None, model_translation_handoff=None)
    detail.setdefault("pbip_ref_drops", [])
    warns = detail.setdefault("pbip_warnings", [])

    report_parts = _rebind_report_byPath(result.get("parts") if isinstance(result, dict) else None,
                                         "__placeholder__")
    if report_parts is None:
        warns.append(_PBIP_WARN + "viz stage produced no PBIR report definition -- "
                     "cannot assemble an openable workbook project")
        return

    try:
        inventory = list_workbook_datasources(twb_text)
    except Exception:
        inventory = []
    if not inventory:
        warns.append(_PBIP_WARN + "no embedded datasource found to rebuild -- "
                     "workbook report not bound to a local model")
        return

    primary, secondaries = _rank_primary_datasource(inventory, result.get("ir"))
    all_ds = [primary] + secondaries
    label = primary.get("label") or primary.get("caption") or primary.get("name")
    physical_name = detail.get("physical_name")
    original_name = primary.get("caption") or primary.get("name") or label or "Model"
    model_safe = physical_name or _fs_safe(original_name, "Model")
    model_display_name = original_name if physical_name is not None else None
    detail["bound_datasource"] = label
    viz_name = detail.get("name") or safe_base
    # Connection telemetry for the workbook path (additive). Recorded BEFORE the single/multi split
    # so both shapes report identically, and before any build step that can bail out -- a workbook
    # whose model fails to land still tells a consumer which systems it would have touched.
    detail["embedded_datasources"] = _embedded_datasource_telemetry(twb_text, all_ds)
    warns.extend(_locale_dependent_flatfile_warnings(twb_text, all_ds))
    # SINGLE embedded datasource (the common case): keep the established FLAT ``pbip/<WB>/`` layout so
    # the top-level detail keys and the on-disk paths stay byte-identical. The report binds to the one
    # rebuilt model.
    if len(all_ds) == 1:
        _build_datasource_pbip(detail, detail, twb_text, result, primary, label=label,
                               model_safe=model_safe, dest=os.path.join(pbip_dir, safe_base),
                               folder_rel=f"pbip/{safe_base}/{safe_base}.pbip", report_base=safe_base,
                               viz_name=viz_name, viz=viz, ds_catalog=ds_catalog,
                               approved_calc_dax=approved_calc_dax, wb_id=wb_id, pbip_dir=pbip_dir,
                               storage_decisions=storage_decisions,
                               semantic_colours=semantic_colours,
                               **({"model_display_name": model_display_name}
                                  if model_display_name is not None else {}))
        return

    # MULTIPLE embedded datasources: rebuild ALL of them into ONE semantic model as disconnected table
    # islands -- each table bound to its OWN upstream connection, exactly like a federated multi-
    # connection datasource (Power BI keeps the islands as separate tables sharing only the assembler's
    # synthesized Date dimension). A single PBIR report then binds to that ONE model in a single pass, so
    # a dashboard whose views span datasources rebuilds faithfully instead of being split across per-
    # datasource projects. Combining the parsed descriptors up front is the WHOLE change -- the model +
    # report build is the SAME single-datasource path fed a pre-combined descriptor. Zero silent drops:
    # combine_descriptors is a total union, and a datasource that fails to parse is recorded loud and
    # excluded while the rest still land.
    original_name = detail.get("name") or safe_base
    model_safe = physical_name or _fs_safe(original_name, "Model")
    model_display_name = original_name if physical_name is not None else None
    descriptors = []
    captions = []
    for ds in all_ds:
        ds_label = ds.get("label") or ds.get("caption") or ds.get("name")
        try:
            descriptors.append(parse_tds(twb_text, ds_label))
            captions.append(ds.get("caption") or ds.get("name") or ds_label)
        except Exception as exc:
            warns.append(_PBIP_WARN + f"could not parse embedded datasource {ds_label!r} "
                         f"({type(exc).__name__}: {exc}) -- excluded from the combined model")
    if not descriptors:
        warns.append(_PBIP_WARN + "no embedded datasource could be parsed -- workbook .pbip skipped")
        return
    combined = combine_descriptors(descriptors, captions=captions)
    # Audit trail (additive): the island captions folded into the ONE model. Proves zero silent drops
    # (every parsed datasource is listed) and drives the summary's ``workbooks_multi_datasource`` stat.
    detail["consolidated_datasources"] = list(captions)
    _build_datasource_pbip(detail, detail, twb_text, result, primary, label=label,
                           model_safe=model_safe, dest=os.path.join(pbip_dir, safe_base),
                           folder_rel=f"pbip/{safe_base}/{safe_base}.pbip", report_base=safe_base,
                           viz_name=viz_name, viz=viz, ds_catalog=ds_catalog,
                           approved_calc_dax=approved_calc_dax, wb_id=wb_id, pbip_dir=pbip_dir,
                           descriptor=combined, combine_datasources=all_ds,
                           storage_decisions=storage_decisions,
                           semantic_colours=semantic_colours,
                           **({"model_display_name": model_display_name}
                              if model_display_name is not None else {}))


def _attach_viz_advice(detail, result, safe_base, reports_dir):
    """Write the opt-in ``<Name>.viz-advice.json`` sidecar (ranked chart alternatives per visual).

    Additive + best-effort: derived from the viz stage's read-only candidate records via the Tier-2
    viz advisor (``viz_advisor.build_report_advice``), written as a SIBLING of the ``.Report`` folder
    (never inside the PBIR definition) so the rebuilt report stays byte-identical. Records a
    ``viz_advice`` summary on ``detail``; never raises (the advisor is fully optional).
    """
    try:
        from viz_advisor import build_report_advice
    except Exception as exc:  # pragma: no cover - advisor is an optional sibling module
        detail["viz_advice"] = {"status": "unavailable", "note": f"{type(exc).__name__}: {exc}"}
        return
    records = result.get("candidate_records") if isinstance(result, dict) else None
    advice = build_report_advice(records or [])
    rel = f"reports/{safe_base}.viz-advice.json"
    try:
        with open(os.path.join(reports_dir, safe_base + ".viz-advice.json"),
                  "w", encoding="utf-8") as fh:
            json.dump(advice, fh, indent=2, sort_keys=True)
    except OSError as exc:
        detail["viz_advice"] = {"status": "error", "note": str(exc)}
        return
    detail["viz_advice"] = {"status": "written", "path": rel, "summary": advice["summary"]}


def _migrate_one_workbook(source, wb_id, viz, reports_dir, used_folders, pbip_dir=None,
                          ds_catalog=None, approved_calc_dax=None, viz_advice=False,
                          storage_decisions=None, semantic_colours=False, physical_name=None):
    """Run the optional viz stage for one workbook. Returns a report detail dict (never raises).

    Beyond the back-compatible bare ``reports/<Name>.Report`` write, when ``pbip_dir`` is given the
    workbook's rebuilt dashboard is additionally bundled into an openable, self-contained ``.pbip``
    project (model rebuilt from the workbook's own embedded datasource + report bound to it by path)
    so it can be opened in Power BI Desktop. A ``viz_fidelity`` list reports per-worksheet rebuild
    status; ``pbip_*`` keys report the project binding. Both additions are additive.
    """
    name = source.asset_name(wb_id)
    detail = {"name": name, "source_id": str(wb_id)}
    if physical_name is not None:
        detail["physical_name"] = physical_name

    try:
        text = source.read_workbook(wb_id)
    except Exception as exc:
        detail.update(viz_status="error", note=f"{type(exc).__name__}: {exc}")
        return detail

    if viz is None:
        detail.update(viz_status="warned",
                      note="viz stage not available (no twb_to_pbir module and no injected stage)")
        return detail

    try:
        result = viz(text, name) or {}
    except Exception as exc:
        detail.update(viz_status="error", note=f"viz stage failed: {type(exc).__name__}: {exc}")
        return detail

    parts = result.get("parts") if isinstance(result, dict) else None
    output_folder = None
    safe_base = None
    if parts:
        safe_base = physical_name if physical_name is not None else _safe_folder(name, used_folders)
        folder = safe_base + ".Report"
        dest = os.path.join(reports_dir, folder)
        try:
            if os.path.isdir(dest):
                shutil.rmtree(_win_long_path(dest))
            write_model_folder(parts, dest)
            output_folder = f"reports/{folder}"
        except OSError as exc:
            detail.update(viz_status="error", note=f"viz write failed: {exc}")
            return detail

    viz_warns = result.get("warnings") if isinstance(result, dict) else None
    rc_unbound = sum(1 for w in (viz_warns or [])
                     if "implicit row count" in (w.get("reason") or ""))
    detail.update(viz_status="built",
                  note=result.get("note") if isinstance(result, dict) else None,
                  output_folder=output_folder,
                  viz_fidelity=_viz_fidelity(result),
                  viz_implicit_row_count=rc_unbound)

    # The full per-visual remediation worklist (see ``_viz_worklist``) -- additive; absent when the
    # worklist module is unimportable, so a run without it is byte-identical to before.
    worklist = _viz_worklist(result)
    if worklist is not None:
        detail["remediation_worklist"] = worklist

    # NOTE: the pre-rebind detail path. Its parts are NOT what ships when the estate re-runs the viz
    # stage bound to the model, so this summarises the routing DECISION only -- see the open
    # ``visual-calc-report-unverified`` finding.
    vc_rollup = _visual_calc_rollup(result)
    if vc_rollup:
        detail["visual_calculations"] = vc_rollup

    cs_rollup = _color_scale_rollup(result)
    if cs_rollup:
        detail["color_scale_defaults"] = cs_rollup

    mf_rollup = _measure_filter_rollup(result)
    if mf_rollup:
        detail["measure_filters_needs_review"] = mf_rollup

    signal = _workbook_binding_signal(text, result.get("ir") if isinstance(result, dict) else None)
    if signal is not None:
        detail["binding_signal"] = signal

    if viz_advice and parts and safe_base is not None:
        _attach_viz_advice(detail, result, safe_base, reports_dir)

    if parts and pbip_dir is not None:
        _attach_workbook_pbip(detail, text, result, safe_base, pbip_dir, viz=viz,
                          storage_decisions=storage_decisions,
                          semantic_colours=semantic_colours,
                              ds_catalog=ds_catalog, approved_calc_dax=approved_calc_dax, wb_id=wb_id)
        _attach_shipped_tree_divergence(detail, write_root=os.path.dirname(reports_dir))
    return detail


def _visual_shape(path):
    """``(visualType, sorted queryState roles)`` for one emitted ``visual.json``; ``None`` if
    unreadable. Roles are compared as a set because ordering is not meaningful in PBIR."""
    try:
        with open(path, encoding="utf-8-sig") as fh:
            doc = json.load(fh)
    except Exception:
        return None
    vis = doc.get("visual")
    if not isinstance(vis, dict):
        return None
    query = vis.get("query")
    state = (query.get("queryState") if isinstance(query, dict) else None) or {}
    roles = tuple(sorted(state)) if isinstance(state, dict) else ()
    return (vis.get("visualType"), roles)


def _attach_shipped_tree_divergence(detail, write_root):
    """Name the visuals whose SHIPPED copy differs from the one ``viz_fidelity`` describes (#173).

    The engine writes each report TWICE and the two are not the same artifact:

    * ``reports/<WB>.Report`` -- the first, **model-UNBOUND** pass. ``viz_fidelity``,
      ``remediation_worklist`` and the visual-calc rollups are all computed from *this* result;
      the note at the ``_visual_calc_rollup`` call site already says so ("the pre-rebind detail
      path ... NOT what ships").
    * ``pbip/<WB>/<WB>.Report`` -- a **model-BOUND** re-run inside the openable project, which is
      what a user actually opens.

    The second pass knows things the first cannot -- a calc that became a real measure, a row count
    that resolved -- so a visual can legitimately be routed differently. That is by design and this
    check does not treat it as a defect. **What was missing is that nobody could SEE it**: measured
    at 2.352.0, ``report.json`` contained zero occurrences of "pre-rebind", "unbound",
    "tree_divergence" or any equivalent, so a reader comparing a fidelity tier against the report
    they opened was comparing two different objects with nothing to say so.

    That is the population-mismatch failure this project treats as the expensive class: the status
    describes one artifact and the user opens another. Upstream #173 reached it from the opposite
    direction -- a scatter whose shipped copy *lost* a grouping role while the described copy kept
    it, i.e. ``rebuilt`` in a tree nobody opens. Ours *gain* roles. Both are the same mechanism, and
    a single "shipped is strictly worse" model fits neither.

    Additive and best-effort: emitted only when both trees are readable, and never fails a build.
    """
    out = detail.get("output_folder")
    pbip = detail.get("pbip_folder")
    if not out or not pbip:
        return
    reports_root = os.path.join(write_root, *out.split("/"))
    # ``pbip_folder`` names the ``.pbip`` FILE; the report folder sits beside it.
    pbip_report = os.path.join(os.path.dirname(os.path.join(write_root, *pbip.split("/"))),
                               os.path.basename(reports_root))
    if not (os.path.isdir(reports_root) and os.path.isdir(pbip_report)):
        return

    def index(root):
        found = {}
        for dirpath, _dirnames, filenames in os.walk(root):
            if "visual.json" in filenames:
                full = os.path.join(dirpath, "visual.json")
                found[os.path.relpath(full, root).replace("\\", "/")] = full
        return found

    described, shipped = index(reports_root), index(pbip_report)
    differing = []
    for rel in sorted(set(described) & set(shipped)):
        a, b = _visual_shape(described[rel]), _visual_shape(shipped[rel])
        if a is None or b is None or a == b:
            continue
        differing.append({
            "part": rel,
            "described_visual_type": a[0], "shipped_visual_type": b[0],
            "described_roles": list(a[1]), "shipped_roles": list(b[1]),
        })
    block = {
        "described_tree": out,
        "shipped_tree": pbip,
        "compared": len(set(described) & set(shipped)),
        # Present-and-zero rather than absent, so "no divergence" is distinguishable from
        # "not evaluated" -- the same contract as reference_case_mismatches.
        "differing": differing,
        "shipped_only": len(set(shipped) - set(described)),
        "described_only": len(set(described) - set(shipped)),
        "note": ("viz_fidelity and the remediation worklist describe the model-UNBOUND "
                 "reports/ pass; the openable pbip/ project is a model-BOUND re-run and is what a "
                 "user opens. A difference here is usually the second pass routing better, not a "
                 "defect -- but the two are different artifacts and a fidelity tier read against "
                 "the wrong one is a wrong answer."),
    }
    detail["shipped_tree_divergence"] = block


def _looks_like_path(source):
    """True iff ``source`` is a filesystem path that exists (tolerant of raw-XML strings)."""
    if isinstance(source, (bytes, bytearray)) or not isinstance(source, (str, os.PathLike)):
        return False
    try:
        return os.path.exists(source)
    except (ValueError, OSError):  # e.g. an over-long or NUL-bearing raw-XML string
        return False


def _single_workbook_source(source, name=None):
    """Wrap a standalone workbook as a one-workbook :class:`TableauSource`.

    Returns ``(source, wb_id)`` ready for :func:`_migrate_one_workbook`. A filesystem path to a
    ``.twb`` / ``.twbx`` is served by :class:`LocalFilesSource` with the ABSOLUTE path as the id, so a
    packaged ``.twbx``'s bundled flat-file data is extracted at full fidelity (the downstream model
    build reads the bundle via that same path). Raw workbook XML (``str``/``bytes``, incl. ``.twbx``
    zip bytes) is served in memory; a bare XML body carries no bundled extract, so flat-file data
    honestly degrades (there is nothing to land). The display name is the file stem for a path, else
    ``name`` (default ``"workbook"``).
    """
    if _looks_like_path(source):
        path = os.path.abspath(os.fspath(source))
        return LocalFilesSource(os.path.dirname(path)), path
    if isinstance(source, (bytes, bytearray)):
        data = bytes(source)
        text = F.inner_doc_from_zip(data) if F.is_zip(data) else data.decode("utf-8-sig")
    else:
        text = source
    key = name or "workbook"
    return InMemoryTableauSource(workbooks={key: text}), key


def _second_compile_guards(workbook_text, output_dir):
    """Best-effort model-aware GUARD bundle for the second-compiler landing chokepoint, or ``None``.

    Assembles the reference gate + reconciliation oracle from the PRIOR build's on-disk artifacts:

    * reference-gate SURFACE = every ``*.tmdl`` under ``output_dir`` (a superset surface is safe for a
      rejection-only guard -- a bigger surface can only make the reference gate MORE permissive, never
      wrongly block; on a typical single-workbook re-run there is exactly one model anyway). This is the
      generated model's REAL, dedup'd names, so it catches the ``(copy)_NNNN`` duplicate-name trap a
      descriptor-built surface would miss;
    * oracle TABLES = every landed ``*.csv`` under ``output_dir`` (``materialize_bundled_flatfile_data``
      writes one CSV per table), keyed by CSV stem;
    * resolver = ONE combined ``caption -> (model_table, model_column, type)`` over the workbook's
      datasources, so the oracle can evaluate the Tableau formula in model terms.

    Meaningfully active ONLY on the opt-in ``--second-compile`` RE-RUN over an already-built output dir:
    the prepass runs BEFORE this run writes any model, so a FRESH dir holds no prior TMDL/CSV, every
    discovery step yields nothing, and :func:`second_compiler.build_guards` returns ``None`` -> the driver
    stays byte-identical to the unguarded pass. Every step fails closed to the absent half (never a raise);
    the guards only ever REJECT a candidate, so an imperfect bundle degrades to inert, never to a wrong
    landing (the oracle also evaluates BOTH sides against the SAME tables, so a CSV-stem/model-name
    mismatch makes it INCONCLUSIVE, never a false FAIL).
    """
    if not output_dir or not os.path.isdir(output_dir):
        return None
    try:
        try:  # scripts/ is on sys.path both as a CLI run and in tests
            from . import second_compiler as _sc
            from .connection_to_m import (workbook_datasources as _wds,
                                          build_m_field_resolver as _bmfr)
        except ImportError:
            import second_compiler as _sc
            from connection_to_m import (workbook_datasources as _wds,
                                         build_m_field_resolver as _bmfr)
    except Exception:
        return None

    tmdl_parts = {}
    table_csv_paths = {}
    try:
        for root, _dirs, files in os.walk(output_dir):
            for fn in files:
                low = fn.lower()
                if low.endswith(".tmdl"):
                    fp = os.path.join(root, fn)
                    try:
                        with open(fp, encoding="utf-8-sig") as fh:
                            tmdl_parts[os.path.relpath(fp, output_dir)] = fh.read()
                    except OSError:
                        pass
                elif low.endswith(".csv"):
                    table_csv_paths.setdefault(os.path.splitext(fn)[0], os.path.join(root, fn))
    except Exception:
        tmdl_parts, table_csv_paths = {}, {}
    tmdl_parts = tmdl_parts or None
    table_csv_paths = table_csv_paths or None

    resolver = None
    try:
        descriptors = []
        for ds in (_wds(workbook_text) or []):
            label = ds.get("label") or ds.get("caption") or ds.get("name")
            try:
                descriptors.append(parse_tds(workbook_text, label))
            except Exception:
                pass
        if not descriptors:
            try:
                descriptors = [parse_tds(workbook_text)]
            except Exception:
                descriptors = []
        if descriptors:
            combined = combine_descriptors(descriptors) if len(descriptors) > 1 else descriptors[0]
            resolver = _bmfr(combined)
    except Exception:
        resolver = None

    try:
        return _sc.build_guards(tmdl_parts=tmdl_parts, table_csv_paths=table_csv_paths, resolver=resolver)
    except Exception:
        return None


def _second_compile_prepass(single, wb_id, approved_calc_dax, authored, output_dir=None):
    """Opt-in Spec-4 pre-pass: land keystone-dependent stub calcs as faithful DAX and merge them
    UNDER any explicit ``approved_calc_dax`` (a human-approved entry always wins on a name clash).

    Fail-closed and side-effect-free: any error (workbook unreadable, driver import/runtime failure)
    yields the *unchanged* approved map plus a detail note, so turning the pre-pass on can never break
    a run. Returns ``(merged_approved_or_None, detail)`` where ``detail`` is the additive
    ``second_compile`` report record.

    ``output_dir`` (optional) is the run's output project directory. When it holds a PRIOR build's TMDL
    and/or landed CSVs (the opt-in ``--second-compile`` re-run over an existing ``.\\out``), a model-aware
    GUARD bundle is assembled from them and passed to the landing driver so a candidate that names a
    non-existent model reference (the ``(copy)_NNNN`` trap) or numerically diverges from its Tableau
    formula is REJECTED. On a fresh run the dir holds no prior artifacts -> guards ``None`` -> byte-
    identical to the unguarded pass. Guards act purely as rejection filters and never author/alter a
    candidate.
    """
    try:
        text = single.read_workbook(wb_id)
    except Exception as exc:
        return approved_calc_dax, {"landed": [], "count": 0,
                                   "note": f"workbook unreadable: {type(exc).__name__}: {exc}"}
    try:
        try:  # scripts/ is on sys.path both as a CLI run and in tests
            from . import second_compiler as _sc
        except ImportError:
            import second_compiler as _sc
        guards = _second_compile_guards(text, output_dir)
        rep = _sc.land_report(text, authored=authored, guards=guards)
    except Exception as exc:
        return approved_calc_dax, {"landed": [], "count": 0,
                                   "note": f"second-compile unavailable: {type(exc).__name__}: {exc}"}

    supplement = rep.get("approved") or {}
    if supplement:
        merged = dict(supplement)
        merged.update(approved_calc_dax or {})  # explicit human-approved DAX wins on a name clash
    else:
        merged = approved_calc_dax
    detail = {
        "landed": sorted(supplement),
        "count": len(supplement),
        "authored": rep.get("authored", []),
        "detectors": rep.get("detectors", []),
        "cascaded": rep.get("cascaded", []),
        "gate_failures": sorted(rep.get("gate_failures") or {}),
    }
    return merged, detail


def migrate_workbook(source, *, write_to=None, wb_id=None, name=None, viz_stage=None,
                     approved_calc_dax=None, viz_advice=False, pbip=True,
                     ds_catalog=None, used_folders=None,
                     second_compile=False, authored=None, layout=None, storage_decisions=None,
                     semantic_colours=False, physical_name=None):
    """Migrate ONE Tableau workbook into an openable Power BI project (model + bound report).

    This is the public workbook primitive -- the same faithful rebuild+bind the estate performs per
    workbook, callable for a single workbook. :func:`migrate_estate` loops exactly this function, so a
    standalone workbook migration and an estate workbook migration share ONE code path.

    ``source`` is either a standalone workbook -- a filesystem path to a ``.twb`` / ``.twbx`` or raw
    ``.twb`` XML (``str``/``bytes``) -- or, for the estate, a live :class:`TableauSource` plus a
    ``wb_id`` selecting the workbook within it. Set ``name`` to override the display name of a
    standalone workbook (default: the file stem, or ``"workbook"`` for raw XML).

    ``write_to`` (required) is the output project directory: the rebuilt report is written under
    ``<write_to>/reports/<Name>.Report`` and, unless ``pbip=False``, the openable project under
    ``<write_to>/pbip/<Name>/`` (model rebuilt from the workbook's own embedded datasource + report
    bound to it by path). Returns the workbook detail dict (``name``, ``viz_status``, ``pbip_status``,
    ``bound_model`` / ``bound_datasource``, ``pbip_folder``, ``viz_fidelity`` ...). Never raises for a
    per-workbook migration failure -- the failure is reported on the detail dict (as ``_migrate_one_
    workbook`` does); only invalid ARGUMENTS raise ``ValueError``.

    ``ds_catalog`` / ``used_folders`` are the estate's shared caches (a published-datasource match
    catalog and the set of already-claimed output folder names). Standalone callers omit them.

    ``second_compile`` / ``authored`` (opt-in) turn on the Spec-4 SECOND-COMPILER landing pre-pass.
    When ``second_compile`` is true (or ``authored`` overrides are supplied) the driver
    (:mod:`second_compiler`) lands keystone-dependent stub calcs as faithful, gated DAX -- seeded from
    the engine's own idiom detectors plus any ``authored`` ``{calc_name: dax}`` overrides -- and merges
    the result UNDER ``approved_calc_dax`` (a human-approved entry always wins), so the very same
    ``--approved-dax`` landing seam carries them into every model build. The landed set is reported on
    the additive ``detail["second_compile"]`` key. When both are omitted the run is byte-identical.

    ``layout`` selects the dashboard zone-layout engine (``"legacy"``, the default, or ``"solver"``).
    Omitted / ``None`` keeps the established legacy scale, so the default run is byte-identical.
    """
    if not write_to:
        raise ValueError(
            "migrate_workbook writes an openable project (model + bound report); pass write_to=<dir>")
    if physical_name is not None:
        _validate_physical_name(physical_name)

    if isinstance(source, TableauSource):
        single = source
        if wb_id is None:
            workbooks = source.list_workbooks()
            if len(workbooks) != 1:
                raise ValueError("pass wb_id to select which workbook to migrate from a "
                                 "multi-workbook source")
            wb_id = workbooks[0]
    else:
        single, wb_id = _single_workbook_source(source, name=name)

    reports_dir = os.path.join(write_to, "reports")
    pbip_dir = os.path.join(write_to, "pbip") if pbip else None
    os.makedirs(write_to, exist_ok=True)

    viz = _resolve_viz_stage(viz_stage, layout=layout)
    if used_folders is None:
        used_folders = set()

    sc_detail = None
    if second_compile or authored:
        approved_calc_dax, sc_detail = _second_compile_prepass(
            single, wb_id, approved_calc_dax, authored, output_dir=write_to)

    detail = _migrate_one_workbook(single, wb_id, viz, reports_dir, used_folders, pbip_dir,
                                   ds_catalog=ds_catalog, approved_calc_dax=approved_calc_dax,
                                   viz_advice=viz_advice, storage_decisions=storage_decisions,
                                   semantic_colours=semantic_colours,
                                   **({"physical_name": physical_name} if physical_name is not None else {}))
    if sc_detail is not None:
        detail["second_compile"] = sc_detail
    return detail


# -- rebind plan ingest / routing (opt-in; byte-identical no-op when absent) ---
# The comparison skill writes ``rebind-plan.json`` to the estate output root; this orchestrator
# INGESTS it -- the JSON file is the ONLY coupling (nothing is shelled or invoked). The plan is
# consumed read-only; resolved bindings are written to a SEPARATE ``compile-report.json`` (this
# module is its only writer) so the comparison-owned plan is never mutated.
REBIND_PLAN_SCHEMA = "1.0"

# Per-report bind seam. The dashboard-migration stage owns the actual bind function; this module
# only calls it. Until that function is available the router DEFERS every routed entry (records it
# in compile-report.json with a reason) rather than guessing -- keeping the run safe and green.
_BIND_ENTRY_POINTS = ("bind_report_to_model", "rebind_report", "bind_report")

# Route each entry by ``binding_status`` FIRST (the tagged-union discriminant). ``needs_attention``
# and ``landed_to_delta`` are DEFER keys (the report is left unbound) -- neither is an action.
# ``landed_to_delta`` is a write-back state the calc-compiler sets when a model's storage falls back.
_BINDING_STATUS_ROUTES = {
    "existing_fabric": "byConnection",
    "built_local": "byPath",
    "landed_to_delta": "defer",
    "needs_attention": "defer",
}
# Actions whose freshly built byPath model carries a date table the calc-compiler resolves; the
# orchestrator echoes it onto the write-back record. existing-Fabric / published bindings get their
# date table from a separate Fabric-inventory pass, so they are NOT echoed here.
_DATE_ECHO_ACTIONS = ("rebind_to_rebuilt", "consolidate_new_model")


def _rebind_norm(name):
    """Case-insensitive, whitespace-trimmed key for matching a plan selector to an asset name."""
    return (name or "").strip().lower()


def _load_rebind_plan(rebind_plan):
    """Load a rebind plan from a path or accept an already-parsed mapping.

    Returns ``(plan, errors)`` and never raises into the estate run: a ``None`` input yields
    ``(None, [])`` (the byte-identical no-op path) and an unreadable / malformed file yields
    ``(None, [reason])`` so the caller can record it and keep going. Files are read as ``utf-8-sig``
    so a Tableau-style UTF-8 BOM is consumed transparently.
    """
    if rebind_plan is None:
        return None, []
    if isinstance(rebind_plan, dict):
        return rebind_plan, []
    try:
        with open(rebind_plan, encoding="utf-8-sig") as fh:
            return json.load(fh), []
    except (OSError, ValueError) as exc:
        return None, [f"rebind plan unreadable: {type(exc).__name__}: {exc}"]


def _plan_entries(plan):
    """Return the plan's flat list of entry dicts from the canonical ``plan["plan"]`` array
    (``schema_version "1.0"``); a bare top-level list is tolerated defensively.

    Each entry is self-describing: ``source_ref`` is the per-workbook ``source_id`` join key (a
    STRING -- never assume it equals ``workbook_luid``), and ``workbook_luid`` / ``model_id`` /
    ``label`` are top-level entry siblings.
    """
    entries = plan if isinstance(plan, list) else plan.get("plan")
    if isinstance(entries, list):
        return [e for e in entries if isinstance(e, dict)]
    return []


def _validate_rebind_plan(plan):
    """Validate the plan envelope. Returns structured error strings (additive: unknown keys are
    tolerated; only ``schema_version`` and the basic shape are enforced)."""
    if not isinstance(plan, dict):
        return ["rebind plan is not a JSON object"]
    version = plan.get("schema_version")
    if version != REBIND_PLAN_SCHEMA:
        return [f"unsupported rebind plan schema_version {version!r} "
                f"(expected {REBIND_PLAN_SCHEMA!r})"]
    return []


def _plan_selector(entry):
    """The migrate_datasource selector for an entry: its per-entry ``label`` sibling (the
    caption-preferred display name = ``caption`` | ``formatted-name`` | raw ``name``). A single
    ``label`` is functionally sufficient -- the migration side matches it case-insensitively
    against each datasource's ``{caption, formatted-name, name}`` set."""
    return entry.get("label")


def _bind_adapter(cand):
    """Adapt a dashboard bind callable to a keyword call, forwarding only the kwargs it accepts.

    Mirrors ``_viz_adapter``: the dashboard owns the bind function's exact signature, so inspect it
    and pass through only recognized keyword names (or everything when it accepts ``**kwargs``).
    """
    try:
        sig = inspect.signature(cand)
    except (TypeError, ValueError):
        return lambda **kw: cand(**kw)
    accepts_all = any(p.kind is p.VAR_KEYWORD for p in sig.parameters.values())
    names = set(sig.parameters)

    def _call(**kw):
        if not accepts_all:
            kw = {k: v for k, v in kw.items() if k in names}
        return cand(**kw)
    return _call


def _resolve_bind_stage(injected):
    """Resolve the per-report bind seam without ever hard-depending on it.

    An injected callable wins. Otherwise the first recognized entry point exposed by this module
    (where the dashboard-migration stage's bind function lands) is bound. Returns a keyword-callable
    or ``None`` -- and ``None`` makes the router DEFER every routed entry rather than guess.
    """
    if injected is not None:
        return _bind_adapter(injected)
    for fn in _BIND_ENTRY_POINTS:
        cand = globals().get(fn)
        if callable(cand):
            return _bind_adapter(cand)
    return None


def _migrated_index(ds_details):
    """Map normalized datasource display name -> its migrated report detail, for model reuse."""
    index = {}
    for d in ds_details:
        if d.get("status") in ("migrated", "migrated_with_followups"):
            index.setdefault(_rebind_norm(d.get("name")), d)
    return index


def _asset_index(source):
    """Map normalized asset display name -> ``(kind, asset_id)`` for source resolution by selector."""
    index = {}
    for ds_id in source.list_datasources():
        index.setdefault(_rebind_norm(source.asset_name(ds_id)), ("datasource", ds_id))
    for wb_id in source.list_workbooks():
        index.setdefault(_rebind_norm(source.asset_name(wb_id)), ("workbook", wb_id))
    return index


def _model_name_from_folder(output_folder):
    """``semantic_models/Foo.SemanticModel`` -> bare ``Foo``."""
    base = os.path.basename(output_folder or "")
    suffix = ".SemanticModel"
    return base[:-len(suffix)] if base.endswith(suffix) else base


def _resolve_plan_model(entry, route, source, sm_dir, used_folders, migrated_index, asset_index):
    """Resolve the model an entry binds to. Returns ``(model_info, error)``.

    ``model_info`` is ``{"resolved_model_name", "model_path"}`` -- ``model_path`` is root-relative
    and ``None`` on a storage fallback or an existing-Fabric identity. ``byConnection`` entries bind
    to an existing Fabric model and need no local build. ``byPath`` entries reuse a model the estate
    datasource pass already wrote when the selector matches one, otherwise resolve it through
    ``migrate_datasource(datasource=<caption-preferred selector>)``.
    """
    if route == "byConnection":
        target = entry.get("binding_target") or {}
        return {"resolved_model_name": target.get("dataset_name"), "model_path": None}, None

    selector = _plan_selector(entry)
    if not selector:
        return None, "entry has no label selector"

    reused = migrated_index.get(_rebind_norm(selector))
    if reused is not None:
        of = reused.get("output_folder")
        return {"resolved_model_name": _model_name_from_folder(of),
                "model_path": of or None}, None

    asset = asset_index.get(_rebind_norm(selector))
    if asset is None:
        return None, f"no source asset resolves selector {selector!r}"
    kind, asset_id = asset
    try:
        text = (source.read_workbook(asset_id) if kind == "workbook"
                else source.read_datasource(asset_id))
    except Exception as exc:  # unreadable asset -> defer with a reason, never abort
        return None, f"source {selector!r} unreadable: {type(exc).__name__}: {exc}"

    safe_base = _safe_folder(selector, used_folders)
    try:
        result = migrate_datasource(text, model_name=safe_base, datasource=selector,
                                    write_to=sm_dir)
    except Exception as exc:
        return None, f"migrate_datasource failed for {selector!r}: {type(exc).__name__}: {exc}"
    if (result.get("report") or {}).get("fallback") or not result.get("model_dir"):
        return {"resolved_model_name": safe_base, "model_path": None}, None
    return {"resolved_model_name": safe_base,
            "model_path": f"semantic_models/{safe_base}.SemanticModel"}, None


def _orchestrate_rebind(source, plan, output_dir, used_folders, ds_details, bind_stage,
                        load_errors):
    """Route every plan entry and assemble the ``compile-report`` payload. Never raises -- a bad
    entry or a bind failure is isolated as a ``deferred`` / ``errors`` record, never an abort."""
    errors = list(load_errors) + _validate_rebind_plan(plan)
    by_binding_status, by_action = {}, {}
    models, workbooks, deferred = {}, [], []

    sm_dir = os.path.join(output_dir, "semantic_models")
    migrated_index = _migrated_index(ds_details)
    asset_index = _asset_index(source)
    registry = plan.get("models") if isinstance(plan, dict) else None
    registry = registry if isinstance(registry, dict) else {}

    for entry in _plan_entries(plan):
        source_id = entry.get("source_ref")          # the per-workbook source_id join key (string)
        workbook_luid = entry.get("workbook_luid")   # native workbook key (top-level sibling)
        status = entry.get("binding_status")
        action = entry.get("action")
        by_binding_status[status] = by_binding_status.get(status, 0) + 1
        if action:
            by_action[action] = by_action.get(action, 0) + 1

        route = _BINDING_STATUS_ROUTES.get(status, "defer")
        if route == "defer":
            if status == "needs_attention":
                reason = "needs_attention -> deferred (left unbound)"
            elif status == "landed_to_delta":
                reason = "landed_to_delta -> deferred (storage fell back; report left unbound)"
            else:
                reason = f"unrecognized binding_status {status!r} -> deferred"
            deferred.append({"source_id": source_id, "workbook_luid": workbook_luid,
                             "reason": reason})
            continue
        if bind_stage is None:
            deferred.append({"source_id": source_id, "workbook_luid": workbook_luid,
                             "reason": "per-report bind seam unavailable -> deferred"})
            continue

        model_info, err = _resolve_plan_model(entry, route, source, sm_dir, used_folders,
                                               migrated_index, asset_index)
        if err is not None:
            deferred.append({"source_id": source_id, "workbook_luid": workbook_luid,
                             "reason": err})
            continue

        model_id = entry.get("model_id")
        if model_id is not None:
            record_model = {
                "model_id": model_id,
                "resolved_model_name": model_info.get("resolved_model_name"),
                "model_path": model_info.get("model_path"),
            }
            seed = registry.get(model_id)
            if isinstance(seed, dict) and seed.get("origin") is not None:
                record_model["origin"] = seed.get("origin")
            models.setdefault(model_id, record_model)

        try:
            bind_result = bind_stage(
                entry=entry, binding=route, binding_target=entry.get("binding_target"),
                model_id=model_id, model_path=model_info.get("model_path"),
                resolved_model_name=model_info.get("resolved_model_name"),
                used_folders=used_folders, source=source, output_dir=output_dir,
            ) or {}
        except Exception as exc:
            errors.append(f"bind failed for source_id {source_id!r}: {type(exc).__name__}: {exc}")
            deferred.append({"source_id": source_id, "workbook_luid": workbook_luid,
                             "reason": "bind raised -> deferred"})
            continue

        if isinstance(bind_result, str):
            bind_result = {"resolved_report_folder": bind_result}
        record = {
            "workbook_luid": workbook_luid,
            "source_id": source_id,
            "resolved_report_folder": bind_result.get("resolved_report_folder"),
            "bound_model_id": model_id,
        }
        # Echo date_table only onto a freshly built byPath model (rebuilt / consolidated), which the
        # calc-compiler resolves; byConnection / published bindings get theirs from a Fabric pass.
        if route == "byPath" and action in _DATE_ECHO_ACTIONS:
            record["date_table"] = bind_result.get("date_table", entry.get("date_table"))
        workbooks.append(record)

    return {
        "tool": "migrate_estate.rebind",
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "schema_version": REBIND_PLAN_SCHEMA,
        "models": sorted(models.values(), key=lambda m: str(m.get("model_id"))),
        "workbooks": workbooks,
        "resolved_report_folders": {
            "by_workbook_luid": {w["workbook_luid"]: w["resolved_report_folder"]
                                 for w in workbooks if w.get("workbook_luid") is not None},
            "by_source_id": {w["source_id"]: w["resolved_report_folder"]
                             for w in workbooks if w.get("source_id") is not None},
        },
        "routing": {"by_binding_status": by_binding_status, "by_action": by_action},
        "deferred": deferred,
        "errors": errors,
    }


def _write_compile_report(output_dir, compile_report):
    """Write the single ``compile-report.json`` (BOM-free, deterministic). This module is its only
    writer; the comparison-owned ``rebind-plan.json`` is never mutated."""
    path = os.path.join(output_dir, "compile-report.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(compile_report, fh, indent=2, sort_keys=True)
    return path


def _sha256_file(path, _chunk=1 << 20):
    """Streaming SHA-256 of a file's bytes (constant memory, so a large ``.twbx`` is fine)."""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(_chunk), b""):
            h.update(block)
    return h.hexdigest()


def _build_input_manifest(source, ds_ids, wb_ids):
    """Record the identity (path, size, sha256, mtime) of every LOCAL input file the run consumed.

    Purely additive forensic artifact. It answers "*which bytes* did this run actually migrate" so an
    "use the exact copy I attached" request is auditable after the fact, and -- the tripwire the VS
    Code sessions asked for -- it surfaces filename COLLISIONS: the same asset stem discovered at two
    DIFFERENT paths. That is the signature of an input folder that was not staged clean (a stale prior
    copy sitting next to the freshly attached one), the one situation where an estate scan can migrate
    bytes the operator did not intend.

    Collisions are REPORTED, never fatal. This deliberately does not fail closed on the whole run: this
    is an estate scanner (``migrate_estate`` walks a folder and migrates every workbook it finds), and a
    genuine estate legitimately holds like-named workbooks in different subfolders -- one ambiguous pair
    must not abort the other 200 assets. The clean-input GUARANTEE lives in the runbook (stage each
    attached file into a fresh, empty, per-run input dir); this manifest is the audit trail + loud
    signal when that discipline slipped. ``_dedup_by_stem`` already merged same-directory packaged/bare
    twins upstream, so any collision seen here is genuinely cross-directory.

    Only :class:`LocalFilesSource` has real on-disk asset ids; a live PULL (Tableau API bytes, no chat
    attachment) is explicitly out of scope and yields an assets-less manifest.
    """
    manifest = {
        "source_kind": type(source).__name__,
        "verified_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "verifier": "migrate_estate/input_identity/1",
        "assets": [],
        "collisions": [],
        "duplicate_bytes": [],
    }
    if not isinstance(source, LocalFilesSource):
        return manifest
    manifest["root"] = str(source.root)
    seen = {}
    by_digest = {}
    for kind, asset_id in ([("datasource", i) for i in ds_ids]
                           + [("workbook", i) for i in wb_ids]):
        rec = {"kind": kind, "name": source.asset_name(asset_id),
               "staged_input_path": os.path.abspath(asset_id)}
        try:
            st = os.stat(asset_id)
            rec["size_bytes"] = st.st_size
            rec["mtime_utc"] = datetime.fromtimestamp(
                st.st_mtime, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            rec["sha256"] = _sha256_file(asset_id)
        except OSError as exc:  # unreadable input: record the reason, never crash the run
            rec["error"] = str(exc)
        manifest["assets"].append(rec)
        # Collision key is (kind, stem): two workbooks named "Sales" at different paths are ambiguous,
        # but a datasource and a workbook that happen to share a stem are not (they land in distinct
        # output families), so they must not raise a false collision.
        stem = os.path.splitext(os.path.basename(asset_id))[0].lower()
        seen.setdefault((kind, stem), set()).add(rec["staged_input_path"])
        if rec.get("sha256"):
            by_digest.setdefault((kind, rec["sha256"]), set()).add(rec["staged_input_path"])
    manifest["collisions"] = [
        {"kind": kind, "stem": stem, "paths": sorted(paths)}
        for (kind, stem), paths in sorted(seen.items()) if len(paths) > 1
    ]
    # The SAME BYTES staged twice under different NAMES. The name-stem check above cannot see this,
    # and it is the more damaging case: the scanner migrates both copies, so every count in the
    # report doubles (workbooks, calcs, stubs, warned visuals) and the operator reads a doubled
    # ledger as fact. Measured 2026-08-07: one input folder held `<uuid>-Network Ops.twbx` and
    # `Network Ops.twbx` -- byte-identical, 116,779 bytes, one sha256 -- and reported 2 workbooks /
    # 40 calcs / 6 stubs where the truth was 1 / 20 / 3. ``collisions`` was `[]` throughout, because
    # the transfer-layer uuid prefix made the two stems differ.
    #
    # The digest was already being computed and simply never compared. Identical sha256 is PROOF of
    # a duplicate, not an inference, so this needs no heuristic. Reported, never fatal -- same
    # rationale as ``collisions``: one ambiguous pair must not abort an estate of 200 assets.
    manifest["duplicate_bytes"] = [
        {"kind": kind, "sha256": digest, "paths": sorted(paths)}
        for (kind, digest), paths in sorted(by_digest.items()) if len(paths) > 1
    ]
    return manifest


def migrate_estate(source, output_dir, *, viz_stage=None, pbip=True, rebind_plan=None,
                   rebind_bind_stage=None, approved_calc_dax=None, viz_advice=False,
                   second_compile=False, authored=None, layout=None, storage_decisions=None,
                   semantic_colours=False, physical_names=None):
    """Run the whole estate migration and write the output bundle. Returns the report dict.

    ``source`` is any :class:`TableauSource`. ``output_dir`` receives::

        <output_dir>/semantic_models/<Name>.SemanticModel/...   one per migrated datasource
        <output_dir>/pbip/<Name>/<Name>.pbip                    openable Power BI project (default)
        <output_dir>/reports/<Name>.Report/...                  only if a viz stage emits parts
        <output_dir>/report.json                                rich, machine-readable result
        <output_dir>/summary.md                                 human-readable summary

    ``viz_stage`` (optional) is a ``callable(twb_text, name) -> dict`` plugged in for workbook
    viz rebuild; when omitted the orchestrator auto-detects Stream B's ``twb_to_pbir`` if present
    and otherwise records each workbook as ``warned``. The run is resilient: a single bad asset is
    isolated as an ``error`` detail rather than aborting the bundle.

    ``pbip`` (default ``True``) additionally writes an openable ``.pbip`` Power BI project per
    migrated datasource under ``pbip/<Name>/`` so it can be opened/tested in Power BI Desktop; the
    canonical ``semantic_models/`` output is unchanged. Set ``pbip=False`` to skip it.

    ``approved_calc_dax`` (optional, opt-in) is a ``{calc_name: dax}`` mapping of human-approved
    second-compiler (assisted-translation) results. It is threaded into every model build in the
    run -- the datasource pass, the workbook's embedded-datasource rebuild, and the
    published-datasource catalog-match rebuild -- so a Tier-0 stub whose name matches
    (case-insensitive) lands as a LIVE, audit-stamped measure / calc column instead of an inert
    ``= 0`` / ``BLANK()`` stub. This is the documented way to redeploy the fallback tier through the
    estate command (the ``--approved-dax`` CLI flag loads the mapping from a JSON file); when
    omitted the run is byte-identical.

    ``rebind_plan`` (optional, opt-in) is a ``rebind-plan.json`` path or already-parsed mapping
    written by the comparison skill. When given, the orchestrator additionally INGESTS it, routes
    each entry by ``binding_status``, resolves/binds each routed report through the dashboard bind
    seam (``rebind_bind_stage`` wins; otherwise auto-detected, and every routed entry DEFERS until
    it lands), and writes a single ``compile-report.json``. When omitted the run is a byte-identical
    no-op -- no plan is read and no ``compile-report.json`` is written. The JSON file is the only
    coupling; the comparison-owned plan is never mutated.

    ``viz_advice`` (optional, opt-in) turns on the Tier-2 viz advisor: per workbook, a
    ``reports/<Name>.viz-advice.json`` sidecar is written next to the rebuilt report with ranked
    ALTERNATIVE chart types for each visual's existing fields (deterministic; no model/LLM call). It
    is purely additive -- nothing is written into the PBIR definition and ``report.json`` only gains a
    ``viz_advice`` key per workbook -- so when omitted the run is byte-identical.

    ``second_compile`` / ``authored`` (optional, opt-in) turn on the Spec-4 SECOND-COMPILER landing
    pre-pass per workbook (see :func:`migrate_workbook`): keystone-dependent stub calcs are landed as
    faithful, gated DAX -- from the engine's own idiom detectors plus any ``authored``
    ``{calc_name: dax}`` overrides -- and merged UNDER ``approved_calc_dax`` (a human-approved entry
    always wins) so the same landing seam carries them into every model build. Each workbook detail
    gains an additive ``second_compile`` record. When both are omitted the run is byte-identical --
    this opt-in IS the spec's "automatic" second-compiler behavior, kept opt-in so the default remains
    byte-for-byte the committed baseline.

    ``layout`` (optional) selects the dashboard zone-layout engine: ``"legacy"`` (the default) keeps
    the established per-zone absolute scale, while ``"solver"`` resolves the whole zone TREE so
    sibling zones cannot overlap by construction. It is bound into the viz stage once, so every
    workbook in the run uses the same engine. Omitted / ``None`` leaves the run byte-identical.
    """
    names = names_record = None
    if physical_names is not None:
        if rebind_plan is not None:
            raise PhysicalNamesError(
                "physical_names_incompatible_option: physical names apply to local asset builds, "
                "not additional rebind-plan builds")
        ds_ids, wb_ids = source.list_datasources(), source.list_workbooks()
        names, names_record = _load_physical_names(source, physical_names, ds_ids, wb_ids)
    sm_dir = os.path.join(output_dir, "semantic_models")
    pbip_dir = os.path.join(output_dir, "pbip") if pbip else None
    os.makedirs(output_dir, exist_ok=True)

    # MACHINE-level blockers, checked BEFORE any work. This is a PREFLIGHT: the findings say
    # nothing about the workbook, the model or the emitted PBIR -- they say this BOX will fail to
    # open whatever we hand over. Running it here rather than at report-assembly time is the whole
    # point: a user reported completing a full migration, being told it succeeded, and only then
    # double-clicking into `Method not found: 'Void Newtonsoft.Json.JsonSerializerSettings..ctor'`.
    # The detection existed; it just ran after the work, so it could not save any of it. Detection
    # only -- the remedy is machine-wide, needs elevation, and is never performed here.
    # The result is stashed and written into ``report["environment"]`` unchanged below, so the
    # report schema is untouched.
    try:
        import sys as _sys
        import environment_preflight as _envpre
        _env_findings = _envpre.environment_findings()
    except Exception:
        _sys, _env_findings = None, []
    for _f in _env_findings:
        # Loud, immediate, and on stderr so it survives a piped stdout. Printed BEFORE the run so
        # the user can stop and fix the machine instead of discovering it after the migration.
        # ``sys`` is imported LOCALLY: this module has no module-level ``import sys`` (verified --
        # the only other mentions are comments about sys.path), so a bare ``sys.stderr`` here would
        # raise NameError. It would have raised only when a finding EXISTS, i.e. only on the
        # machines this code is written to help, and never in a clean-machine test.
        if _sys is not None:
            _sys.stderr.write(
                "[environment] %s\n" % (_f.get("detail") or _f.get("summary") or _f))
    if _env_findings and _sys is not None:
        _sys.stderr.write(
            "[environment] %d machine-level finding(s) above will affect OPENING the output, not "
            "its correctness. See resources/troubleshooting.md section 7.\n" % len(_env_findings))

    viz = _resolve_viz_stage(viz_stage, layout=layout)
    used_folders = set()

    ds_claims = {}
    if names is None:
        ds_ids = source.list_datasources()
        wb_ids = source.list_workbooks()
    ds_details = [_migrate_one_datasource(source, ds_id, sm_dir, used_folders, pbip_dir,
                                          ds_claims=ds_claims,
                                          approved_calc_dax=approved_calc_dax,
                                          storage_decisions=storage_decisions,
                                          **({"physical_name": names[("datasource", str(ds_id))]}
                                             if names is not None else {}))
                  for ds_id in ds_ids]
    ds_catalog = _resolved_datasource_catalog(ds_claims)
    wb_details = [migrate_workbook(source, write_to=output_dir, wb_id=wb_id, viz_stage=viz,
                                   approved_calc_dax=approved_calc_dax, viz_advice=viz_advice,
                                   pbip=pbip, ds_catalog=ds_catalog, used_folders=used_folders,
                                   second_compile=second_compile, authored=authored,
                                   storage_decisions=storage_decisions,
                                   semantic_colours=semantic_colours,
                                   **({"physical_name": names[("workbook", str(wb_id))]}
                                      if names is not None else {}))
                  for wb_id in wb_ids]

    summary = _summarize(ds_details, wb_details, viz is not None)
    fallbacks = [
        {"datasource": d["name"],
         "source_id": d.get("source_id"),
         "reason": d.get("reason"),
         "fallback_path": d.get("fallback_path") or FALLBACK_NEEDS_DECISION}
        for d in ds_details if d.get("status") == "fallback"
    ]

    report = {
        "tool": "migrate_estate",
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": source.describe(),
        "summary": summary,
        "datasources": ds_details,
        "workbooks": wb_details,
        "pending_gates": _pending_gates(summary),
        "fallbacks": fallbacks,
    }
    if names_record is not None:
        report["physical_names"] = names_record
    # MACHINE-level blockers, additive and read-only. Distinct from every other signal in this
    # report: these say nothing about the workbook, the model or the emitted PBIR -- they say this
    # BOX will fail to open the handover. Surfaced because a customer trial lost time to exactly
    # that: Power BI Desktop refused to open the .pbip (and a blank one) because an outdated
    # Newtonsoft.Json sat in the machine's GAC, and every user's first assumption was that the
    # migration had produced something broken. Detection only -- the remedy is machine-wide, needs
    # elevation and the Windows SDK, and is never performed here. See environment_preflight.
    #
    # COMPUTED AT THE TOP OF THIS FUNCTION, not here: the findings were already emitted to stderr
    # before any work started, so the user can abort a doomed run. This site only records the same
    # values into the report, unchanged.
    report["environment"] = {"findings": _env_findings}
    # Absolute, copy-pasteable paths to every openable .pbip (additive; [] under --no-pbip). Resolved
    # here where output_dir is in scope, so the report/summary/stdout can hand the user a REAL path
    # instead of the run-relative pbip/<Name>/<Name>.pbip stored per detail.
    report["openable_outputs"] = _openable_outputs(report, output_dir)
    report["definition_of_done"] = _definition_of_done(wb_details, pbip_dir is not None)
    # Input identity manifest (additive): proves which local bytes were consumed and surfaces any
    # cross-directory filename collision (a not-clean input folder). Set BEFORE the summary render so
    # its collision banner can fire; written as its own artifact so existing outputs are untouched.
    report["input_manifest"] = _build_input_manifest(source, ds_ids, wb_ids)
    with open(os.path.join(output_dir, "input_manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(report["input_manifest"], fh, indent=2, sort_keys=True)
    # The stub repair work order as its own artifact (#170). BEFORE report.json is written, so the
    # report records the queue it produced; the summary render then points a reader at the file.
    _write_repair_queue(report, output_dir)

    with open(os.path.join(output_dir, "report.json"), "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2, sort_keys=True)
    with open(os.path.join(output_dir, "summary.md"), "w", encoding="utf-8") as fh:
        fh.write(_render_summary_md(report))

    # Opt-in rebind routing. Runs strictly AFTER the canonical report.json / summary.md are written
    # so those artifacts stay byte-identical to a no-plan run; the resolved bindings land only in
    # the separate compile-report.json (this module is its only writer).
    if rebind_plan is not None:
        plan, load_errors = _load_rebind_plan(rebind_plan)
        bind_stage = _resolve_bind_stage(rebind_bind_stage)
        compile_report = _orchestrate_rebind(
            source, plan if isinstance(plan, dict) else {}, output_dir, used_folders,
            ds_details, bind_stage, load_errors)
        _write_compile_report(output_dir, compile_report)
    return report


def _write_repair_queue(report, output_dir):
    """``repair-queue.json`` -- every stubbed calc's repair work order, as its OWN artifact (#170).

    WHY THIS EXISTS. The repair payload already existed, inside
    ``model_translation_handoff.requests[]``, and reaching it meant knowing which of ``report.json``'s
    12 top-level keys held it, which of 34 workbooks owned the stub, and which of *two* same-length
    sibling lists carried the fields needed to fix it. A reader who found ``needs_review[]`` first got
    a plausible, complete-looking list of exactly the right calculations with **no formula, no fields
    and no target table** -- enough to report every stub while repairing none.

    Two things this fixes, both measured on the 34-workbook corpus at 2.327.0:

    * **Position.** ``requests[]`` is reachable only by path. A fixed filename is not.
    * **Duplication.** ``category_guidance`` is emitted per REQUEST, and there is exactly ONE distinct
      string per category, estate-wide -- 7 categories, 4,481 chars in total, repeated to **44,407**
      across 69 requests. On ``0088_salesforce`` that boilerplate is **38% of the whole handoff**,
      separating each request's unique fields from the next by ~900 characters of text identical to
      the block above it.

    So the guidance is hoisted to a single ``guidance`` map keyed by category, and each request keeps
    its ``category`` -- the key. That is a hoist, not a relocation: this file is small, the map
    precedes the requests, and a reader holding a request has the key in hand. Contrast the wrapper
    label and dispatcher-blank findings, where a correct disclosure sat in a file the reader was not
    in; here the alternative to hoisting is 900 chars of *identical* text between every pair of
    genuinely per-object records, which pushes the reader away from the payload rather than toward it.

    STRICTLY ADDITIVE. ``model_translation_handoff`` is untouched -- ``requests[]`` still carries its
    inline ``category_guidance`` for every existing consumer -- and this is a new file plus a new
    ``report["repair_queue"]`` key. Nothing is renamed or removed. Best-effort: a write failure is
    recorded and never raised, because a repair aid must not fail a migration that otherwise built.
    """
    subjects, guidance, by_cat, inline_bytes = [], {}, {}, 0
    for kind, key, details in (("workbook", "model_translation_handoff", report.get("workbooks")),
                               ("datasource", "translation_handoff", report.get("datasources"))):
        for d in details or []:
            handoff = d.get(key)
            if not isinstance(handoff, dict):
                continue
            reqs = handoff.get("requests") or []
            if not reqs:
                continue
            slim = []
            for req in reqs:
                cat, text = req.get("category"), req.get("category_guidance")
                if cat and text:
                    guidance.setdefault(cat, text)
                    inline_bytes += len(text)
                by_cat[cat] = by_cat.get(cat, 0) + 1
                slim.append({k: v for k, v in req.items() if k != "category_guidance"})
            subjects.append({"kind": kind, "name": d.get("name") or d.get("workbook") or "?",
                             "pbip_folder": d.get("pbip_folder"), "requests": slim})
    total = sum(len(s["requests"]) for s in subjects)
    if not total:
        return
    queue = {
        "tool": "migrate_estate",
        "generated_at": report.get("generated_at"),
        "summary": {"subjects": len(subjects), "requests": total, "by_category": by_cat},
        # ONE block per category. ``requests[].category`` is the key into this map.
        "guidance": guidance,
        "subjects": subjects,
    }
    try:
        with open(os.path.join(output_dir, "repair-queue.json"), "w", encoding="utf-8") as fh:
            json.dump(queue, fh, indent=2, sort_keys=True)
    except OSError as exc:
        report["repair_queue"] = {"status": "error", "note": str(exc)}
        return
    report["repair_queue"] = {
        "status": "written",
        "path": "repair-queue.json",
        "requests": total,
        "subjects": len(subjects),
        # What the hoist actually bought, so the claim is checkable rather than asserted.
        "guidance_bytes_inline": inline_bytes,
        "guidance_bytes_deduplicated": sum(len(v) for v in guidance.values()),
    }


def _summarize(ds_details, wb_details, viz_available):
    """Roll per-asset details up into the report's machine-readable ``summary`` block."""
    modes = {"Import": 0, "DirectQuery": 0, "fallback": 0}
    connectors = set()
    migrated = partial = fallback = error = 0
    tables = columns = measures_total = measures_translated = measures_stubbed = 0
    calc_columns_total = calc_columns_translated = calc_columns_stubbed = 0
    needs_review_total = 0
    partitions_stubbed_total = 0
    columns_pruned_hidden_total = 0

    for d in ds_details:
        if d.get("connector"):
            connectors.add(d["connector"])
        status = d.get("status")
        if status in ("migrated", "migrated_with_followups"):
            migrated += 1
            if status == "migrated_with_followups":
                partial += 1
            mode = d.get("storage_mode")
            if mode in modes:
                modes[mode] += 1
            tables += d.get("table_count", 0)
            columns += d.get("column_count", 0)
            measures_total += len(d.get("measures", []))
            measures_translated += d.get("measures_translated", 0)
            measures_stubbed += d.get("measures_stubbed", 0)
            calc_columns_total += len(d.get("calc_columns", []))
            calc_columns_translated += d.get("calc_columns_translated", 0)
            calc_columns_stubbed += d.get("calc_columns_stubbed", 0)
            needs_review_total += len((d.get("translation_handoff") or {}).get("needs_review") or [])
            partitions_stubbed_total += d.get("partitions_stubbed", 0)
            _cp = d.get("column_prune") or {}
            columns_pruned_hidden_total += int(_cp.get("columns_pruned_hidden") or 0)
        elif status == "fallback":
            fallback += 1
            modes["fallback"] += 1
        else:
            error += 1

    # WORKBOOK-PATH datasource telemetry. A workbook owns no standalone datasource asset, so nothing
    # above this point contributes to the datasource block and every field in it stayed empty -- while
    # the workbook path had already parsed each embedded datasource and emitted correct, distinct
    # connectors for them. For a consumer asking "what live systems will this model touch?" an empty
    # ``connectors_seen`` does not read as "unknown", it reads as "nothing to authenticate", which is
    # the one wrong answer a credential gate must never be given. Folded in from facts the pipeline
    # already had: connectors from every embedded datasource AND every federated connection inside
    # them (a single datasource can bind three different systems), storage mode and table/column
    # counts from what the model build actually emitted.
    embedded_total = 0
    for w in wb_details:
        emb = w.get("embedded_datasources") or []
        embedded_total += len(emb)
        for e in emb:
            if e.get("connection_class"):
                connectors.add(e["connection_class"])
            for c in (e.get("connections") or []):
                if c.get("connection_class"):
                    connectors.add(c["connection_class"])
        facts = w.get("model_facts") or {}
        mode = facts.get("storage_mode")
        if mode in modes:
            modes[mode] += 1
        elif emb:
            # The workbook had embedded datasources but produced no model storage mode: its build
            # routed to the needs-storage-decision fallback (recorded loud in ``pbip_warnings``).
            # Counting it keeps the mode tally a complete census of attempted models rather than
            # quietly omitting the ones that did not land -- the fallback total is exactly the
            # number a reader is looking for when the estate under-delivers.
            modes["fallback"] += 1
        tables += facts.get("table_count") or 0
        columns += facts.get("column_count") or 0

    # Workbook-model calc rollup. A consolidated workbook builds its OWN semantic model (from the
    # workbook's embedded/published datasources); that model's calc-translation summary lives on
    # ``model_translation_handoff`` -- NOT in ``ds_details``. Without this fold-in, a workbook's calcs
    # never reach the top-level ``summary`` and the mandatory second-compiler gate
    # (``needs_review_total``) reads 0 even when dozens of workbook calcs are stubbed. Fold the
    # workbook ``needs_review`` into the existing gate and expose additive ``workbook_calcs_*`` totals
    # (never touches ``measures_*``). Empty ``wb_details`` (a datasource-only run) leaves every value
    # at 0, so a datasource-only summary is byte-for-byte unchanged.
    workbook_calcs_total = workbook_calcs_translated = 0
    workbook_calcs_stubbed = workbook_calcs_needs_review = 0
    for w in wb_details:
        wsum = (w.get("model_translation_handoff") or {}).get("summary") or {}
        workbook_calcs_total += int(wsum.get("total") or 0)
        workbook_calcs_translated += int(wsum.get("live") or 0)
        workbook_calcs_stubbed += int(wsum.get("stub") or 0)
        wb_nr = int(wsum.get("needs_review") or 0)
        workbook_calcs_needs_review += wb_nr
        needs_review_total += wb_nr
        # Fold each workbook model's hidden-column prune into the estate total. A consolidated workbook
        # prunes inside its OWN model build (``column_prune`` on the workbook detail), NOT via
        # ``ds_details`` -- so a pure-workbook run (no standalone datasources) would otherwise report
        # ``columns_pruned_hidden_total: 0`` even though the physical collapse fired. Additive and
        # None-safe: a workbook that pruned nothing contributes 0, so a no-hidden estate is unchanged.
        _wcp = w.get("column_prune") or {}
        columns_pruned_hidden_total += int(_wcp.get("columns_pruned_hidden") or 0)
    workbook_calcs_coverage_pct = (
        round(100.0 * workbook_calcs_translated / workbook_calcs_total, 1)
        if workbook_calcs_total else None)

    wb_built = sum(1 for w in wb_details if w.get("viz_status") == "built")
    wb_warned = sum(1 for w in wb_details if w.get("viz_status") == "warned")
    wb_error = sum(1 for w in wb_details if w.get("viz_status") == "error")
    wb_pbip_built = sum(1 for w in wb_details if w.get("pbip_status") == "built")
    # Per-workbook PBIP rollup. A multi-datasource workbook now consolidates ALL its embedded
    # datasources into ONE openable project (flat pbip/<WB>/), so it counts as a single built project
    # -- the same as a single-datasource workbook. ``consolidated_datasources`` records the island
    # captions folded into that one model (the anti-silent-drop audit trail). The legacy
    # ``datasource_pbips`` branch is kept only for backward compatibility with any older detail shape.
    datasource_pbips_total = 0
    datasource_pbips_built = 0
    for w in wb_details:
        entries = w.get("datasource_pbips")
        if entries:
            datasource_pbips_total += len(entries)
            datasource_pbips_built += sum(1 for e in entries if e.get("pbip_status") == "built")
        elif w.get("pbip_status"):
            # one consolidated project per workbook (single- or multi-datasource)
            datasource_pbips_total += 1
            datasource_pbips_built += 1 if w.get("pbip_status") == "built" else 0
    workbooks_multi_datasource = sum(
        1 for w in wb_details
        if len(w.get("consolidated_datasources") or []) > 1 or w.get("datasource_pbips"))
    visuals_rebuilt = sum(1 for w in wb_details for f in (w.get("viz_fidelity") or [])
                          if f.get("status") == "rebuilt")
    visuals_warned = sum(1 for w in wb_details for f in (w.get("viz_fidelity") or [])
                         if f.get("status") == "warned")
    sigs = [w.get("binding_signal") for w in wb_details if w.get("binding_signal")]
    workbooks_published_ds = sum(1 for sig in sigs if sig.get("kind") == "published")
    workbooks_embedded_ds = sum(1 for sig in sigs if sig.get("kind") == "embedded")
    workbooks_rebind_candidate = sum(1 for sig in sigs
                                     if sig.get("recommendation") == "candidate_rebind_to_published")
    # Implicit row counts (object-id COUNT(*) / legacy [Number of Records]) left unbound because the
    # model build did not supply a COUNTROWS measure target. Surfaces the cross-layer gap as an
    # estate roll-up so the volume is explicit (these are warned, never silently dropped/mis-bound).
    implicit_row_count_unbound = sum(w.get("viz_implicit_row_count", 0) for w in wb_details)
    workbooks_implicit_row_count = sum(1 for w in wb_details
                                       if w.get("viz_implicit_row_count", 0) > 0)

    return {
        "datasources_total": len(ds_details),
        "datasources_embedded_total": embedded_total,
        "datasources_migrated": migrated,
        "datasources_partial": partial,
        "datasources_fallback": fallback,
        "datasources_error": error,
        "tables_translated": tables,
        "columns_translated": columns,
        "measures_total": measures_total,
        "measures_translated": measures_translated,
        "measures_stubbed": measures_stubbed,
        "calc_columns_total": calc_columns_total,
        "calc_columns_translated": calc_columns_translated,
        "calc_columns_stubbed": calc_columns_stubbed,
        "workbook_calcs_total": workbook_calcs_total,
        "workbook_calcs_translated": workbook_calcs_translated,
        "workbook_calcs_stubbed": workbook_calcs_stubbed,
        "workbook_calcs_needs_review": workbook_calcs_needs_review,
        "workbook_calcs_coverage_pct": workbook_calcs_coverage_pct,
        "needs_review_total": needs_review_total,
        "partitions_stubbed_total": partitions_stubbed_total,
        "columns_pruned_hidden_total": columns_pruned_hidden_total,
        "workbooks_total": len(wb_details),
        "workbooks_viz_built": wb_built,
        "workbooks_viz_warned": wb_warned,
        "workbooks_viz_error": wb_error,
        "workbooks_pbip_built": wb_pbip_built,
        "datasource_pbips_total": datasource_pbips_total,
        "datasource_pbips_built": datasource_pbips_built,
        "workbooks_multi_datasource": workbooks_multi_datasource,
        "visuals_rebuilt": visuals_rebuilt,
        "visuals_warned": visuals_warned,
        "workbooks_published_ds": workbooks_published_ds,
        "workbooks_embedded_ds": workbooks_embedded_ds,
        "workbooks_rebind_candidate": workbooks_rebind_candidate,
        "implicit_row_count_unbound": implicit_row_count_unbound,
        "workbooks_implicit_row_count": workbooks_implicit_row_count,
        "connectors_seen": sorted(connectors),
        "storage_modes": modes,
        "viz_stage_available": viz_available,
    }


def _dod_fail_reason(w):
    """A short, human reason a workbook produced no openable, model-bound report.

    Prefers the concrete viz/pbip signal already recorded on the workbook detail: a hard viz error,
    else the first ``pbip_warnings`` entry (with the ``manual attention required:`` prefix stripped),
    else a viz warning, else a generic fallback. Read-only; never raises.
    """
    if w.get("viz_status") == "error":
        return (w.get("note") or "viz rebuild failed").strip()
    wperr = w.get("pbip_write_error")
    if wperr and wperr.get("message"):
        return wperr["message"]
    for warn in (w.get("pbip_warnings") or []):
        if warn:
            return warn[len(_PBIP_WARN):] if warn.startswith(_PBIP_WARN) else warn
    if w.get("viz_status") == "warned":
        return (w.get("note") or "viz rebuild warned").strip()
    return "no openable, model-bound report was produced"


def _dod_warn_reasons(w):
    """Concise fidelity and Desktop path concerns for a workbook with a bound ``.pbip``.

    A built ``.pbip`` is not the same as a faithful one: a stubbed calculated field, a warned or
    reference-dropped visual, or a review-stub table partition all mean the report opens but
    under-represents the source. Surfacing these degrades the definition-of-done from PASS to WARN
    (soft; exit status unchanged) so a run never reports a green PASS while silently under-delivering.
    Read-only; never raises; returns ``[]`` for a clean, fully-faithful build.
    """
    reasons = []
    if (w.get("pbip_desktop_path") or {}).get("status") == "over_budget":
        reasons.append("Power BI Desktop path limits exceeded; see Desktop path warnings")
    summary = (w.get("model_translation_handoff") or {}).get("summary") or {}
    needs_review = summary.get("needs_review") or 0
    if needs_review:
        reasons.append(f"{needs_review} calculated field(s) not faithfully translated (needs review)")
    warned = sum(1 for f in (w.get("viz_fidelity") or []) if (f or {}).get("status") == "warned")
    if warned:
        reasons.append(f"{warned} visual(s) rebuilt with warnings")
    drops = w.get("pbip_ref_drops") or []
    if drops:
        reasons.append(f"{len(drops)} visual(s) dropped a model reference")
    parts = w.get("partitions_needs_review") or []
    if parts:
        reasons.append(f"{len(parts)} table(s) landed as a needs-review partition stub")
    return reasons


def _pbir_page_count(pbip_dest):
    """Pages declared by the PBIR written under ``pbip_dest``, or ``None`` when unreadable.

    Reads the report's own ``pages.json`` ``pageOrder`` from disk, so the count reflects what
    actually landed rather than what the emitter meant to write. ``None`` (not ``0``) on any
    absent/malformed input, so an unreadable report never manufactures a false openability failure.
    """
    import glob

    try:
        hits = glob.glob(os.path.join(pbip_dest, "*.Report", "definition", "pages", "pages.json"))
        if not hits:
            return None
        with open(hits[0], encoding="utf-8-sig") as fh:
            order = json.load(fh).get("pageOrder")
        return len(order) if isinstance(order, list) else None
    except Exception:
        return None


# How to describe each self-check failure. Default is "not openable", which is right for the
# structural defects (invalid TMDL, duplicate columns, ambiguous paths) -- but wrong for a model
# that opens fine and simply has no data to load. Naming the outcome accurately is the difference
# between a reader fixing the source path and hunting a corruption that does not exist.
_OPENABILITY_LEAD = {
    "local_source_paths": "model opens but loads NO DATA",
}


def _dod_openability_failure(w):
    """A loud reason a workbook's bound ``.pbip`` is structurally NOT openable, or ``None``.

    Reads the ``openability_selfcheck`` (``{"ok", "checks", "issues"}``) recorded on the workbook detail
    (single-datasource path) AND on each ``datasource_pbips`` entry (consolidated path). A built ``.pbip``
    whose model fails the self-check (e.g. a duplicate column survived to TMDL, or M types a column no
    ``column`` declares) OPENS but will not load -- so this must fail the definition-of-done LOUD, not be
    softened to a fidelity warning. Returns the first failing check's concise detail, else ``None``.
    Read-only; tolerates a missing/malformed self-check (treated as no signal); never raises.
    """
    checks = [w.get("openability_selfcheck")]
    for e in (w.get("datasource_pbips") or []):
        checks.append((e or {}).get("openability_selfcheck"))
    for sc in checks:
        if not isinstance(sc, dict) or sc.get("ok") is not False:
            continue
        issues = sc.get("issues") or []
        first = issues[0] if issues and isinstance(issues[0], dict) else {}
        detail = first.get("detail")
        table = first.get("table") or first.get("part")
        # Say WHICH failure this is. The self-check now covers two distinct outcomes and calling
        # both "not openable" misdiagnoses one of them: a model reading a dead path OPENS perfectly
        # and loads nothing, so a reader told it will not open goes looking for a corruption that
        # is not there. Both still fail definition-of-done -- only the sentence differs.
        lead = _OPENABILITY_LEAD.get(first.get("check"), "model is not openable")
        if detail:
            return f"{lead}: {detail}" + (f" (table {table})" if table else "")
        failed = [name for name, ok in (sc.get("checks") or {}).items() if ok is False]
        if failed:
            return f"{lead}: failed " + ", ".join(sorted(failed))
        return lead
    # A visual that names a model object the model does not contain is the same class of defect on
    # the REPORT side: the visual renders EMPTY (or, for a conditional format, silently unpainted),
    # `powerbi-report-author validate` returns 0 errors, and the run reported success. The binding
    # lint has always DETECTED this (``viz_dangling_bindings``); it was softened to a fidelity
    # warning, so a workbook could ship with a visual bound to nothing and still be called done.
    #
    # Escalated only now that the corpus is clean: measured 4 dangling references across 3 of the 29
    # workbooks before 2.152.0 and 0 after, so this is INERT on green and can only fire on a real
    # regression. Landing it first would have taken the corpus gate 29/29 -> 26/29 and left every
    # later run measuring against a red baseline.
    dangling = w.get("viz_dangling_bindings") or {}
    problems = dangling.get("problems") if isinstance(dangling, dict) else None
    if isinstance(dangling, dict) and dangling.get("count"):
        first = (problems or ["(unnamed)"])[0]
        return ("report binds %d model object(s) that do not exist: %s"
                % (dangling["count"], str(first)[:220]))
    # A dangling ``SelectRef`` is the same class again, one level further in: a formatting property
    # points at a projection the visual does not declare, so the property resolves to nothing and
    # the visual renders with its DEFAULT colours -- validate returns 0 errors and the run reports
    # success. pbir_lint R8 has detected this since 2.176.0, but it only began running during an
    # actual migration in 2.190.0; until then it guarded the test suite. Escalated only now that it
    # both RUNS and is measured green: 0 of 29 workbooks report a lint problem, so this is inert on
    # green and can only fire on a real regression -- the same sequencing as the dangling-binding
    # escalation above (fix what fires, prove zero, THEN escalate).
    #
    # Which findings are fatal is owned by ``pbir_lint`` (``SILENT_RENDER_FINDINGS``) rather than
    # decided here, so a rule added there becomes fatal with no change on this side and the two can
    # never disagree about it.
    lint = w.get("viz_lint") or {}
    if isinstance(lint, dict) and lint.get("problems"):
        try:
            import pbir_lint as _pl
            fatal_marks = tuple(_pl.SILENT_RENDER_FINDINGS)
        except Exception:
            fatal_marks = ()
        for problem in lint.get("problems") or []:
            text = str(problem)
            if any(mark in text for mark in fatal_marks):
                return ("report is not faithfully bound: %s" % text[:260])
    # A page-less REPORT is the same class of defect on the other side of the project: Power BI
    # Desktop does not open it as an empty report, it throws ``TypeError: Cannot read properties of
    # undefined (reading 'visualContainers')`` and the whole project -- including the model that IS
    # correct -- becomes unreachable. So it fails LOUD rather than being softened to "N visual(s)
    # rebuilt with warnings", which is what let a crashing project report a green-ish warn.
    pages = w.get("pbip_page_count")
    if isinstance(pages, int) and pages <= 0:
        return ("report is not openable: it declares no pages -- Power BI Desktop crashes on a PBIR "
                "with an empty pageOrder rather than opening it empty")
    return None


def _definition_of_done(wb_details, pbip_enabled):
    """A machine definition-of-done ledger for workbook inputs (additive; never raises).

    A Tableau *workbook* migration is only complete when its dashboards are rebuilt and bound into an
    openable ``.pbip`` -- not when its semantic model alone lands. This classifies every workbook:

    - **pass** -- an openable, model-bound report was produced AND it is fully faithful (no stubbed
      calc, no warned/reference-dropped visual, no review-stub partition).
    - **warn** -- a model-bound report was produced but has fidelity or Desktop path concerns
      (see ``_dod_warn_reasons``). Soft: exit status is unchanged.
    - **skipped** -- either openable projects were disabled (``--no-pbip``), or the workbook connects
      to a *published* Tableau datasource that was not co-migrated in the same run (the one honest
      carve-out: its ``.tds`` must be in scope to bind an openable report).
    - **failed** -- a workbook that should have produced a bound report did not: either an orphaned
      report, a hard ``.pbip`` write failure (e.g. a Windows MAX_PATH violation, recorded as
      ``pbip_write_error`` and reported LOUD before the published carve-out so it is never masked), or a
      report bound to a structurally NON-OPENABLE model (the ``openability_selfcheck`` failed -- the
      ``.pbip`` opens but will not load; see ``_dod_openability_failure``), which fails LOUD ahead of
      the warn/pass branch so a green PASS is never reported over a model that will not open.

    The overall status is ``not_applicable`` (no workbook inputs), then by precedence ``failed`` (any
    failure -- the loud case) > ``warn`` (any fidelity gap) > ``pass`` (all clean) > ``skipped``.
    Purely a report key: it changes no behaviour and never alters exit status (soft-but-loud).
    """
    workbooks = []
    for w in wb_details:
        outputs = [w, *(e for e in (w.get("datasource_pbips") or []) if e)]
        link_failure = next((e["pbip_verification_issues"][0]
                             for e in outputs if e.get("pbip_verification_issues")), None)
        bound = any(e.get("pbip_status") == "built" and not e.get("pbip_verification_issues")
                    for e in outputs)
        if not pbip_enabled:
            status = "skipped"
            reason = "openable .pbip projects disabled (--no-pbip)"
        elif link_failure:
            status, reason = "failed", f"PBIP bundle verification failed: {link_failure}"
        elif bound:
            openability_fail = _dod_openability_failure(w)
            if openability_fail:
                # A report bound to a structurally non-openable model is a LOUD failure -- it opens but
                # will not load (e.g. a duplicate column survived to TMDL). Checked before warn/pass so
                # a run never reports a green PASS over a model that will not open.
                status, reason = "failed", openability_fail
            else:
                warn_reasons = _dod_warn_reasons(w)
                if warn_reasons:
                    status, reason = "warn", "; ".join(warn_reasons)
                else:
                    status, reason = "pass", ""
        elif w.get("pbip_write_error"):
            # A hard .pbip write failure (e.g. a Windows MAX_PATH violation) is a LOUD failure, checked
            # BEFORE the published carve-out so it is never mis-reported as a benign skip.
            status, reason = "failed", _dod_fail_reason(w)
        elif (w.get("binding_signal") or {}).get("kind") == "published":
            status = "skipped"
            reason = ("published-datasource workbook -- co-migrate its published datasource (.tds) "
                      "in the same run to bind an openable report")
        else:
            status, reason = "failed", _dod_fail_reason(w)
        workbooks.append({
            "workbook": w.get("name"),
            "report_bound": bool(bound),
            "bound_model": w.get("bound_model"),
            "pbip_folder": w.get("pbip_folder"),
            "status": status,
            "reason": reason,
        })

    reports_bound = sum(1 for e in workbooks if e["report_bound"])
    reports_failed = sum(1 for e in workbooks if e["status"] == "failed")
    reports_warned = sum(1 for e in workbooks if e["status"] == "warn")
    if not wb_details:
        overall = "not_applicable"
    elif reports_failed:
        overall = "failed"
    elif not pbip_enabled:
        overall = "skipped"
    elif reports_warned:
        overall = "warn"
    elif reports_bound:
        overall = "pass"
    else:
        overall = "skipped"
    return {
        "applicable": bool(wb_details),
        "status": overall,
        "workbooks_total": len(wb_details),
        "reports_bound": reports_bound,
        "reports_failed": reports_failed,
        "reports_warned": reports_warned,
        "workbooks": workbooks,
    }


def _dod_banner(dod, *, desktop_path_warning=False):
    """Render the definition-of-done section for ``summary.md`` as a list of lines.

    Returns ``[]`` for a run with no workbook inputs, so a pure datasource run's summary head stays
    byte-identical. A ``failed`` run gets a loud banner naming each unbound workbook; a ``warn`` run
    gets a loud banner naming each low-fidelity workbook; ``pass`` and ``skipped`` get a one-line
    status. Emoji is safe here (``summary.md`` is written UTF-8).
    """
    if not dod or not dod.get("applicable"):
        return []
    status = dod.get("status")
    total = dod.get("workbooks_total", 0)
    if status == "failed":
        failed = [w for w in dod.get("workbooks", []) if w.get("status") == "failed"]
        out = [
            "## \u26d4 DEFINITION OF DONE: FAILED",
            "",
            (f"{len(failed)} of {total} workbook input(s) produced no openable, model-bound Power BI "
             "report. A Tableau workbook migration is not complete until its dashboards are rebuilt "
             "and bound into a `.pbip` (see the Workbooks table below)."),
            "",
        ]
        out += [f"- **{w.get('workbook')}** -- {w.get('reason')}" for w in failed]
        out.append("")
        return out
    if status == "warn":
        warned = [w for w in dod.get("workbooks", []) if w.get("status") == "warn"]
        if desktop_path_warning:
            detail = (f"{len(warned)} of {total} workbook report(s) were rebuilt and bound into a "
                      "`.pbip`, but need review before handoff. Power BI Desktop may refuse to open "
                      "or save a project with a path warning (see the warnings below).")
        else:
            detail = (f"{len(warned)} of {total} workbook report(s) were rebuilt and bound into an "
                      "openable `.pbip`, but with fidelity gaps that need review before the migration "
                      "is trusted. The report opens, but under-represents the source until these are "
                      "resolved (see the Workbooks table below).")
        out = [
            "## \u26a0\ufe0f DEFINITION OF DONE: WARN",
            "",
            detail,
            "",
        ]
        out += [f"- **{w.get('workbook')}** -- {w.get('reason')}" for w in warned]
        out.append("")
        return out
    if status == "pass":
        return [f"## \u2705 DEFINITION OF DONE: PASS -- {dod.get('reports_bound', 0)} of {total} "
                "workbook report(s) rebuilt and bound into an openable `.pbip`.", ""]
    return [f"## \u2139\ufe0f DEFINITION OF DONE: SKIPPED -- no workbook report was bound "
            "(see the Workbooks table for why).", ""]


def _pending_gates(summary):
    """Structured list of user-gated review offers still owed after the deterministic pass.

    A deterministic run can leave stubbed calculations (``needs_review_total``) or low-fidelity
    visuals (``visuals_warned``); each carries an explicit, user-gated follow-up offer -- the
    LLM-assisted **second compiler** and the Tier-3 **dashboard audit** respectively -- that MUST be
    *offered* before the migration is reported as done (the user may decline, which is a complete,
    honest outcome, but the offer is owed). Emitting the owed offers as a first-class artifact key
    means the report itself prevents a premature "complete" claim, rather than relying on the agent
    to remember ``SKILL.md`` steps 3 and 5. Additive: ``[]`` when nothing is owed, so a clean run's
    artifacts are unchanged.
    """
    gates = []
    needs_review = summary.get("needs_review_total", 0) or 0
    if needs_review > 0:
        gates.append({
            "gate": "second_compiler",
            "count": needs_review,
            "trigger": "summary.needs_review_total",
            "skill_step": 3,
            "runbook": "resources/second-compiler.md",
            # The work order's PATH, on the gate that asks someone to do the work. Without it the
            # queue is reachable only by knowing report.json's shape (#170), and a reader who lands
            # on needs_review[] instead gets the right names with no formula, fields or target table
            # -- enough to report every stub while repairing none.
            "work_order": "repair-queue.json",
            "offer": (f"RUN the LLM-assisted second compiler automatically for {needs_review} stubbed "
                      "calculation(s) immediately after STEP 2 -- do NOT pause to ask the user for "
                      "GO. The per-calc work order (formula, resolved fields, target table, "
                      "category) is repair-queue.json. Author faithful DAX for root stubs "
                      "(blocked_by == []), validate offline, and land with --author "
                      "approved_dax.json (or --approved-dax approved_dax.json). Any calc with no "
                      "faithful DAX form stays an honest inert stub (keeping its preserved "
                      "TableauFormula and TranslationStubReason annotation)."),
        })
    warned = summary.get("visuals_warned", 0) or 0
    if warned > 0:
        gates.append({
            "gate": "dashboard_audit",
            "count": warned,
            "trigger": "summary.visuals_warned",
            "skill_step": 5,
            "runbook": "resources/dashboard-audit.md",
            "offer": (f"OFFER the LLM-assisted Tier-3 dashboard audit for {warned} warned "
                      "visual(s) before declaring the migration done -- present them and run only "
                      "on an explicit GO. If declined, the deterministic rebuild ships as-is (every "
                      "faithfully-bound visual intact). OFFER THE FORMATTING TOUCH-UP IN THE SAME "
                      "BREATH -- the two are independent, so the user may take either, both or "
                      "neither: \"Do you want the adjudication report, as well as a formatting "
                      "touch-up?\""),
        })
    # Layout polish is offered on EVERY rebuilt report, not only a warned one. Tableau lays a filter
    # band out with a layout-flow container and Power BI has only absolute rects, so the rebuild
    # recomputes what the container computed -- and small per-card differences accumulate into a
    # visibly ragged band even when every rect came from a faithful reading of the source. There has
    # never been an output that could not use polish, so the gate does not wait for a warning.
    #
    # ADDITIVE beside the audit, never a replacement: it runs only on its own explicit GO, rewrites
    # only ``position`` rects (so no field, filter, measure or visual type can move and no number can
    # change), and a run that declines it is byte-identical to one from before polish existed. It is
    # also proven-improving per page -- a page that would come out worse is restored untouched.
    if (summary.get("workbooks_pbip_built", 0) or 0) > 0:
        gates.append({
            "gate": "layout_polish",
            "count": summary.get("workbooks_pbip_built", 0) or 0,
            "trigger": "summary.workbooks_pbip_built",
            "skill_step": 5,
            "runbook": "resources/dashboard-audit.md",
            "offer": ("OFFER the Tier-3 FORMATTING TOUCH-UP alongside the adjudication report -- "
                      "run only on an explicit GO. It normalises each page's control bands "
                      "(uniform card size, aligned rows, even gutters, no band drawn over the "
                      "content below) against the source layout, and keeps a page's new geometry "
                      "ONLY when the measured defect count falls. Geometry only: no binding, no "
                      "number, nothing but position rects. Run: "
                      "py -3.11 \"$SKILL\\scripts\\polish_layout.py\" \"<...>.Report\" "
                      "(add --dry-run to measure first)."),
        })
    return gates


def _environment_banner(environment):
    """Machine-level blockers, ABOVE the gates banner and below the definition of done.

    Placed high deliberately: this is the one section that says the handover will not open on THIS
    BOX for a reason that has nothing to do with the migration. A user who reads it after opening
    the .pbip has already spent the time this exists to save.
    """
    findings = ((environment or {}).get("findings")) or []
    if not findings:
        return []
    lines = ["> [!WARNING]",
             "> **This machine will not open the output — and it is not the output's fault.**", ">"]
    for f in findings:
        lines.append("> - **%s**: %s" % (f.get("check"), f.get("detail")))
    lines.append("")
    return lines


def _pending_gates_banner(gates):
    """Render the loud 'not done until offered' section for ``summary.md``; ``[]`` when none owed."""
    if not gates:
        return []
    label = {"second_compiler": "Second compiler (stubbed calcs)",
             "dashboard_audit": "Tier-3 dashboard audit (warned visuals)",
             "layout_polish": "Tier-3 formatting touch-up (layout polish)"}
    out = [
        "## \u23f3 PENDING REVIEW GATES -- the migration is NOT done until these are offered",
        "",
        ("The deterministic pass completed, but it left follow-ups that each carry an explicit, "
         "user-gated offer. **Do not report the migration as complete until every offer below has "
         "been made** (the user may decline any of them -- that is a complete, honest outcome -- "
         "but the offer is owed):"),
        "",
    ]
    out += [f"- **{label.get(g['gate'], g['gate'])}** ({g['count']}) -- {g['offer']}" for g in gates]
    out.append("")
    return out


def _openable_outputs(report, output_dir):
    """List project paths whose on-disk links resolve, and record any failed handoff."""
    base_abs = os.path.abspath(output_dir)
    out, seen = [], set()

    def _add(detail, name, kind):
        rel = detail.get("pbip_folder")
        if not rel:
            return
        pbip_abs = os.path.normpath(os.path.join(base_abs, rel))
        if pbip_abs in seen:
            return
        check = verify_pbip(pbip_abs)
        if not check["ok"]:
            detail["pbip_verification_issues"] = check["issues"]
            report.setdefault("pbip_verification_failures", []).append({
                "name": name, "kind": kind, "pbip": pbip_abs, "issues": check["issues"],
            })
            return
        seen.add(pbip_abs)
        out.append({"name": name or "(unnamed)", "kind": kind,
                    "pbip": pbip_abs, "project_folder": os.path.dirname(pbip_abs),
                    "report_folder": check["report"]["path"],
                    "model_folder": check["semantic_model"]["path"]})

    for w in report.get("workbooks") or []:
        _add(w, w.get("name"), "workbook")
        for e in w.get("datasource_pbips") or []:
            base = w.get("name")
            label = f"{base} / {e.get('datasource')}" if base else e.get("datasource")
            _add(e, label, "workbook")
    for d in report.get("datasources") or []:
        _add(d, d.get("name"), "datasource")
    return out


def _pbip_verification_messages(report):
    return [f"{entry['pbip']}: {issue}"
            for entry in report.get("pbip_verification_failures", []) for issue in entry["issues"]]


def _desktop_path_notices(report):
    return [(w["name"], w["pbip_desktop_path"]) for w in report.get("workbooks") or []
            if w.get("pbip_desktop_path")]


def _openable_outputs_md(outs, notices=()):
    """Render the top-of-summary 'Openable output(s)' section listing each absolute ``.pbip`` path;
    ``[]`` when none, so a ``--no-pbip`` run's summary head stays byte-identical."""
    if not outs:
        return []
    over_budget = any(n["status"] == "over_budget" for _, n in notices)
    lines = ["## " + ("Generated PBIP output(s)" if over_budget else "Openable output(s)"), ""]
    lines += [("Double-click the `.pbip` in Power BI Desktop; see the path warnings below before "
               "handing these projects off." if over_budget else
               "Open in Power BI Desktop by **double-clicking the `.pbip`** below (it is a small JSON "
               "pointer -- correct and complete; never zip it). Absolute paths, copy-pasteable as-is:"),
              ""]
    lines += [f"- **{o['name']}** ({o['kind']}): `{o['pbip']}`" for o in outs]
    lines.append("")
    if notices:
        lines += ["### Power BI Desktop path warnings", ""]
        lines += [f"- **{name}**: {notice['message']}" for name, notice in notices]
        lines.append("")
    return lines


def _input_collision_banner(report):
    """Render a loud ``summary.md`` warning when the input folder was not staged clean.

    Two distinct signals, because they have different causes and different blast radii:

    * **Same asset NAME at two paths** -- the run may have migrated a different copy than intended.
    * **Same BYTES staged twice under different names** -- worse, because the scanner migrates BOTH
      copies and every count in the report doubles. A reader has no way to tell a doubled ledger from
      a real one.

    ``[]`` (byte-identical summary) whenever inputs were clean -- the overwhelming case. Not a
    definition-of-done gate and not fatal: it just makes a not-clean input folder impossible to miss.
    """
    manifest = report.get("input_manifest") or {}
    collisions = manifest.get("collisions") or []
    duplicates = manifest.get("duplicate_bytes") or []
    if not collisions and not duplicates:
        return []
    out = []
    if duplicates:
        out += [
            "## \u26a0\ufe0f INPUT IDENTITY WARNING -- the SAME FILE was staged more than once",
            "",
            ("Two or more input files are **byte-identical** (same SHA256) under different names, so "
             "this run migrated the same asset more than once and **every count below is inflated** "
             "-- workbooks, calculations, stubs and warned visuals are all multiplied by the number "
             "of copies. Do not read these totals as fact. Re-run with exactly one copy staged in a "
             "fresh, empty input folder. A common cause is a chat/portal download whose transfer-layer "
             "UUID prefix makes one copy *look* like a different asset."),
            "",
        ]
        for d in duplicates:
            out.append(f"- **{d['kind']}** sha256 `{d['sha256'][:16]}...` staged at:")
            out += [f"  - `{p}`" for p in d["paths"]]
        out.append("")
    if collisions:
        out += [
            "## \u26a0\ufe0f INPUT IDENTITY WARNING -- same asset name found at multiple paths",
            "",
            ("The input folder contained more than one file with the same asset name in different "
             "directories, so this run may have migrated a **different copy than you intended** (for "
             "example a stale file left over from a prior run). If you meant to migrate an exact file "
             "you attached, re-run with that file staged **alone** in a fresh, empty input folder. "
             "Every path and hash actually consumed is recorded in `input_manifest.json`."),
            "",
        ]
        for c in collisions:
            out.append(f"- **{c['stem']}** ({c['kind']}) found at:")
            out += [f"  - `{p}`" for p in c["paths"]]
        out.append("")
    return out


def _render_summary_md(report):
    """Render the human-readable ``summary.md`` from the report dict."""
    s = report["summary"]
    path_notices = _desktop_path_notices(report)
    link_errors = _pbip_verification_messages(report)
    lines = [
        "# Tableau -> Fabric Estate Migration Report",
        "",
        f"_Generated {report['generated_at']} by `{report['tool']}` "
        f"from {report['source'].get('kind')}._",
        "",
        *_dod_banner(report.get("definition_of_done"),
                     desktop_path_warning=any(n["status"] == "over_budget" for _, n in path_notices)),
        *_environment_banner(report.get("environment")),
        *_pending_gates_banner(report.get("pending_gates")),
        *_input_collision_banner(report),
        *(["## PBIP verification failures", "", *(f"- {error}" for error in link_errors), ""]
          if link_errors else []),
        *_openable_outputs_md(report.get("openable_outputs"), path_notices),
        "## Summary",
        "",
        f"- **Datasources:** {s['datasources_total']} total -> "
        f"{s['datasources_migrated']} migrated "
        f"({s['datasources_partial']} need manual follow-ups), "
        f"{s['datasources_fallback']} fallback, {s['datasources_error']} error",
        f"- **Tables:** {s['tables_translated']} | **Columns:** {s['columns_translated']}",
        f"- **Measures:** {s['measures_total']} total -> "
        f"{s['measures_translated']} translated, {s['measures_stubbed']} stubbed",
        f"- **Calc columns:** {s.get('calc_columns_total', 0)} total -> "
        f"{s.get('calc_columns_translated', 0)} translated, "
        f"{s.get('calc_columns_stubbed', 0)} stubbed",
        *([f"- **Workbook calcs:** {s['workbook_calcs_total']} total -> "
           f"{s['workbook_calcs_translated']} translated, "
           f"{s['workbook_calcs_stubbed']} stubbed, "
           f"{s['workbook_calcs_needs_review']} need review "
           f"({s['workbook_calcs_coverage_pct']}% coverage)"]
          if s.get('workbook_calcs_total') else []),
        f"- **Storage modes:** Import {s['storage_modes']['Import']}, "
        f"DirectQuery {s['storage_modes']['DirectQuery']}, "
        f"fallback {s['storage_modes']['fallback']}",
        f"- **Connectors seen:** {', '.join(s['connectors_seen']) or '(none)'}",
        f"- **Workbooks:** {s['workbooks_total']} total -> "
        f"{s['workbooks_viz_built']} viz built, {s['workbooks_viz_warned']} warned, "
        f"{s['workbooks_viz_error']} error "
        f"(viz stage {'available' if s['viz_stage_available'] else 'not available'})",
        "",
        "## Datasources",
        "",
        "| Datasource | Status | Mode | Tables | Columns | Measures (tr/stub) | Output |",
        "|---|---|---|---|---|---|---|",
    ]
    for d in report["datasources"]:
        meas = f"{d.get('measures_translated', 0)}/{d.get('measures_stubbed', 0)}"
        lines.append(
            f"| {d['name']} | {d.get('status', '')} | {d.get('storage_mode') or '-'} "
            f"| {d.get('table_count', 0)} | {d.get('column_count', 0)} | {meas} "
            f"| {d.get('output_folder') or '-'} |"
        )

    if any(d.get("pbip_folder") for d in report["datasources"]):
        lines += [
            "",
            "> **Open locally:** each migrated datasource also has an openable Power BI project at "
            "`pbip/<Name>/<Name>.pbip` — double-click to explore and test it in Power BI Desktop. "
            "Each `.pbip` is a small (~300-byte) JSON **pointer** file — that is correct and complete; "
            "the report and model live in the sibling `.Report/` and `.SemanticModel/` folders. "
            "**Never zip or repackage a `.pbip`** (unlike `.pbix`/`.twbx`, it is not an archive). "
            "To confirm a bundle is healthy: "
            "`py -3.11 scripts/deploy_to_fabric.py --verify-pbip pbip/<Name>`.",
        ]

    review = [
        dict(r, datasource=d["name"])
        for d in report["datasources"]
        for r in ((d.get("translation_handoff") or {}).get("needs_review") or [])
    ]
    if review:
        lines += [
            "",
            "## Next step — second compiler (runs automatically after STEP 2)",
            "",
            f"{len(review)} calculation(s) fell back to inert stubs (the original Tableau formula is "
            "preserved). Run the second compiler **automatically** right after STEP 2 (do NOT pause "
            "to ask the user for GO): author faithful candidate DAX for root stubs "
            "(`blocked_by == []`), validate offline with `check_candidate_dax` + `reference_gate`, "
            "and land immediately via `--author approved_dax.json` / `--approved-dax "
            "approved_dax.json` (`approved_calc_dax` in-process) -- **no Tableau VDS, Fabric deploy, "
            "or live DAX runtime is required to land** (offline CSV oracle is veto-only on proven "
            "`FAIL`; live VDS reconciliation is an optional post-deploy STEP 4 check). "
            "Anything with no faithful DAX form stays an inert stub. See "
            "[second-compiler.md](resources/second-compiler.md).",
            "",
            "| Datasource | Calculation | Role | Category | Fallback reason | Suggestion ready |",
            "|---|---|---|---|---|---|",
        ]
        for r in review:
            lines.append(
                f"| {r.get('datasource')} | {r.get('name')} | {r.get('role') or '-'} "
                f"| {r.get('category') or '-'} | {r.get('fallback_reason') or '-'} "
                f"| {'yes' if r.get('has_suggestion') else 'no'} |"
            )

    partitions = [
        dict(p, datasource=d["name"])
        for d in report["datasources"]
        for p in (d.get("partitions_needs_review") or [])
    ]
    if partitions:
        lines += [
            "",
            "## Next step — manual M partition completion",
            "",
            f"{len(partitions)} table partition(s) emitted a deploy-valid but incomplete "
            "scaffold (an empty typed table) because the upstream query couldn't be auto-emitted "
            "(e.g. custom SQL on a connector whose native query isn't yet verified). Complete each "
            "partition's M by hand — the original SQL is preserved in `report.json` under the "
            "datasource's `partitions_needs_review`.",
            "",
            "| Datasource | Table | Reason |",
            "|---|---|---|",
        ]
        for p in partitions:
            lines.append(
                f"| {p.get('datasource')} | {p.get('table')} | {p.get('reason') or '-'} |"
            )

    stub_bindings = {}
    for workbook in report["workbooks"]:
        for binding in workbook.get("pbip_stub_column_bindings", []):
            key = (workbook["name"], binding["table"])
            stub_bindings.setdefault(key, set()).update(binding["columns"])
    if stub_bindings:
        lines += [
            "",
            "## Re-validate report bindings after completing partition scaffolds",
            "",
            "These columns bind to the placeholder model schema. When completing the M partition, "
            "preserve the model column names and map `sourceColumn` to the actual query headers. "
            "If model columns must change, update the report bindings. Refresh in Power BI Desktop "
            "and verify the affected visuals with data. `report.json` lists the affected PBIR parts "
            "under each workbook's `pbip_stub_column_bindings`.",
            "",
        ]
        for (workbook, table), names in sorted(stub_bindings.items()):
            columns = ", ".join(f"`{name}`" for name in sorted(names))
            lines.append(f"- **{workbook}**: `{table}` — {columns}")

    if report["fallbacks"]:
        lines += ["", "## Fallbacks (need a storage decision -- Import default / DirectLake opt-in)", ""]
        for f in report["fallbacks"]:
            lines.append(f"- **{f['datasource']}** ({f['fallback_path']}): {f['reason']}")

    if report["workbooks"]:
        lines += ["", "## Workbooks", "",
                  "`rebuilt` describes emission, not a Power BI Desktop render. "
                  "See each worksheet's `viz_fidelity.evidence` in `report.json` for what "
                  "was checked in the bound report.", "",
                  "| Workbook | Viz | Visuals (rebuilt/warned) | Project (.pbip) | Bound model | Note |",
                  "|---|---|---|---|---|---|"]
        for w in report["workbooks"]:
            fid = w.get("viz_fidelity") or []
            rebuilt = sum(1 for f in fid if f.get("status") == "rebuilt")
            warned = sum(1 for f in fid if f.get("status") == "warned")
            note = w.get("note") or ""
            entries = w.get("datasource_pbips")
            consolidated = w.get("consolidated_datasources") or []
            if entries:
                built = sum(1 for e in entries if e.get("pbip_status") == "built")
                note = (note + " " if note else "") + (
                    f"{len(entries)} datasources → {built} project(s) built, one per datasource")
            elif len(consolidated) > 1:
                note = (note + " " if note else "") + (
                    f"{len(consolidated)} datasources consolidated into one model")
            lint_failed = sorted({f["worksheet"] for f in fid
                                  if f.get("evidence") == "lint_failed"})
            if lint_failed:
                sheets = ", ".join(name.replace("|", r"\|").replace("\n", " ")
                                   for name in lint_failed)
                note = (note + " " if note else "") + (
                    f"Structural lint findings: {sheets}. See `viz_fidelity[].lint_problems`.")
            lines.append(
                f"| {w['name']} | {w.get('viz_status', '')} | {rebuilt}/{warned} "
                f"| {w.get('pbip_folder') or '-'} | {w.get('bound_model') or '-'} "
                f"| {note} |")
        # For multi-datasource workbooks, list each nested per-datasource project so the split is
        # explicit (a single PBIR report binds one model, so each datasource gets its own project).
        multi = [w for w in report["workbooks"] if w.get("datasource_pbips")]
        if multi:
            lines += ["", "### Per-datasource projects (multi-datasource workbooks)", ""]
            for w in multi:
                lines.append(f"- **{w['name']}**")
                for e in w["datasource_pbips"]:
                    tag = "primary" if e.get("is_primary") else "secondary"
                    where = e.get("pbip_folder") or f"skipped ({tag})"
                    lines.append(f"  - {e.get('datasource')} [{e.get('pbip_status')}]: {where}")
        if any(w.get("pbip_folder") for w in report["workbooks"]):
            lines += [
                "",
                "> **Open locally:** each rebuilt workbook with a bound model has a self-contained, "
                "openable Power BI project at `pbip/<Workbook>/<Workbook>.pbip` (report + a model "
                "rebuilt from the workbook's own embedded datasource) — double-click to open it in "
                "Power BI Desktop. A workbook with several embedded datasources instead gets one "
                "project per datasource nested at `pbip/<Workbook>/<Datasource>/` (a single report "
                "binds one model, so dashboards spanning datasources are split across them). The "
                "`semantic_models/` folders remain the canonical deploy target.",
            ]
        if s.get("implicit_row_count_unbound", 0):
            lines += [
                "",
                f"> **Implicit row counts:** {s['implicit_row_count_unbound']} implicit count "
                f"measure(s) across {s['workbooks_implicit_row_count']} workbook(s) "
                "(Tableau's `COUNT(*)` / legacy `Number of Records`) are flagged for manual "
                "attention — add a `COUNTROWS` measure to the fact table and bind it. These are "
                "warned, never emitted as a dangling reference.",
            ]
        vc_workbooks = [w for w in report["workbooks"] if w.get("visual_calculations")]
        if vc_workbooks:
            vc_emitted = sum(w["visual_calculations"].get("emitted_total", 0)
                             for w in vc_workbooks)
            vc_review = sum(w["visual_calculations"].get("review_total", 0)
                            for w in vc_workbooks)
            lines += [
                "",
                f"> **Visual Calculations:** {vc_emitted} view-only quick table calc(s) across "
                f"{len(vc_workbooks)} workbook(s) were rebuilt as Power BI **Visual Calculations** — "
                "the report-layer twin of a Tableau quick table calc (RUNNINGSUM / MOVINGAVERAGE / "
                "RANK / PREVIOUS evaluated over the visual's own matrix axis), preserving the "
                "original Tableau addressing. "
                + (f"{vc_review} routed to review. " if vc_review else "")
                + "Per-worksheet family / axis / role detail is in `report.json` under each "
                "workbook's `visual_calculations`.",
            ]

    parameter_warnings = [
        (asset["name"], warning)
        for asset in report["datasources"] + report["workbooks"]
        for warning in asset.get("parameter_warnings", ())
    ]
    if parameter_warnings:
        lines += ["", "## Parameter limitations", ""]
        lines += [f"- **{name}**: {warning}" for name, warning in parameter_warnings]

    fanout_assets = [
        (asset["name"], asset["physical_join_fanout"])
        for asset in report["datasources"] + report["workbooks"]
        if isinstance(asset.get("physical_join_fanout"), dict)
        and asset["physical_join_fanout"].get("detected")
    ]
    if fanout_assets:
        all_materialized = all(info.get("materialized") for _, info in fanout_assets)
        lines += [
            "",
            "## Physical join fanout notice (UAT reconciliation)",
            "",
            (
                "The Tableau source(s) below used physical SQL join trees rather than logical "
                "Relationships. Each fanout/FULL-OUTER/self-join tree was **materialized as a "
                "single joined Import table** using exact SQL join semantics so Power BI "
                "reproduces Tableau's exact row grain and `SUM`/`AVG`/`COUNTD` numbers."
                if all_materialized else
                "The Tableau source(s) below used physical SQL join trees rather than logical "
                "Relationships. Power BI rebuilds un-materialized tables at their true native "
                "grain in a star schema, eliminating row-duplication (fanout) across 1:many "
                "sibling tables. Bare `SUM`/`AVG` measures may therefore report lower, "
                "un-duplicated totals in Power BI than in Tableau while `COUNTD` measures match "
                "identically — confirm expected totals against the raw fact tables during UAT."
            ),
            "",
        ]
        for name, info in fanout_assets:
            islands = info.get("by_datasource") or []
            if len(islands) > 1:
                parts_desc = "; ".join(
                    f"`{isl.get('datasource') or 'default'}` ({isl.get('join_count', 0)} "
                    f"{'/'.join(isl.get('join_types') or ['join'])} join(s) across "
                    f"{len(isl.get('tables') or [])} tables"
                    + (f" -> materialized `{isl['materialized_table']}`, {isl['joined_rows']} rows)"
                       if isl.get("materialized_table") else ")")
                    for isl in islands
                )
                lines.append(f"- **{name}**: {info.get('join_count', 0)} physical joins — {parts_desc}")
            else:
                jtypes = "/".join((islands[0].get("join_types") if islands else None) or ["join"])
                tables_list = ", ".join(f"`{t}`" for t in (info.get("tables") or [])[:8])
                extra = f" (+{len(info.get('tables') or []) - 8} more)" if len(info.get("tables") or []) > 8 else ""
                mat_suffix = (
                    f" -> materialized `{islands[0]['materialized_table']}`, {islands[0]['joined_rows']} rows"
                    if islands and islands[0].get("materialized_table") else ""
                )
                lines.append(
                    f"- **{name}**: {info.get('join_count', 0)} physical {jtypes} join(s) across "
                    f"{len(info.get('tables') or [])} tables ({tables_list}{extra}){mat_suffix}"
                )

    lines += [
        "",
        "## Audit guarantees",
        "",
        "- Column types come from the Tableau source schema, never inferred.",
        "- Every calculated field's original formula is preserved as a `TableauFormula` "
        "annotation; translated measures carry `TranslatedBy`, stubs stay inert `= 0`.",
        "- Fallback datasources are listed with a reason; nothing is emitted wrong silently.",
        "- No credentials are read, stored, or written anywhere in this bundle.",
        "",
    ]
    return "\n".join(lines)


# -- CLI -----------------------------------------------------------------------
def _load_storage_decisions(path, accept_recommended=False):
    """Load the operator's answers to ``needs-storage-decision`` (issue #116).

    ``needs-storage-decision`` was terminal on the batch path: the message correctly demanded a
    choice and there was nowhere to put the answer, so 37% of a real 38-workbook estate ended with
    no model and no report. This is the seam that carries the answer, mirroring ``--approved-dax``
    (which already supplies caller decisions per calc).

    The JSON maps a datasource caption/name to ``"Import"``, ``"DirectQuery"``, ``"DirectLake"`` or
    ``"recommended"``; the key ``"*"`` sets a default for every datasource that has no explicit
    entry. ``accept_recommended`` is the blanket opt-in (``--accept-recommended-storage``) and is
    exactly ``{"*": "recommended"}`` -- an explicit per-datasource entry still wins over it.

    Returns ``None`` when nothing was supplied, so the run is byte-identical to today's. Raises
    ``ValueError`` (fail-fast) on a missing/unreadable file or an unrecognised mode -- a typo must
    not silently reproduce the dead end the flag exists to resolve. Tolerates a UTF-8 BOM.
    """
    data = {}
    if path:
        try:
            with open(path, "r", encoding="utf-8-sig") as fh:
                data = json.load(fh)
        except FileNotFoundError:
            raise ValueError(f"--storage-decision file not found: {path}")
        except (OSError, ValueError) as exc:  # ValueError covers json.JSONDecodeError
            raise ValueError(f"--storage-decision file is not readable JSON ({path}): {exc}")
        if not isinstance(data, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in data.items()):
            raise ValueError(
                "--storage-decision JSON must map datasource name -> one of Import, DirectQuery, "
                f'DirectLake, recommended (use "*" for a default) ({path})')
    out = {}
    for key, value in data.items():
        try:
            out[key.strip().lower()] = normalize_storage_decision(value)
        except ValueError as exc:
            raise ValueError(f"--storage-decision {key!r}: {exc}")
    if accept_recommended:
        out.setdefault("*", "recommended")
    return out or None


def _storage_decision_for(name, decisions):
    """The operator's answer for one datasource: its own entry, else the ``"*"`` default, else None."""
    if not decisions:
        return None
    return decisions.get((name or "").strip().lower()) or decisions.get("*")


def _load_approved_dax(path):
    """Load a mapping of human-approved assisted translations from a JSON file.

    Each value may be the flat ``"DAX"`` string form, or the additive dict form
    ``{"dax": "DAX", "table": "TargetTable"}`` -- the latter lets an approval also name a calc's
    home table (honored by the column-mode landing; not applicable to measures, which live in the
    shared ``_Measures`` table).

    Returns ``None`` when ``path`` is falsy (the run is then byte-identical to a no-approval run).
    Raises ``ValueError`` when the file is missing, unreadable, not JSON, or not an object of
    ``str -> (str | {"dax": str, "table"?: str})`` -- a fail-fast so a typo never silently drops an
    approval. Tolerates a UTF-8 BOM (the file is often hand-authored on Windows).
    """
    if not path:
        return None
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        raise ValueError(f"--approved-dax file not found: {path}")
    except (OSError, ValueError) as exc:  # ValueError covers json.JSONDecodeError
        raise ValueError(f"--approved-dax file is not readable JSON ({path}): {exc}")

    def _valid_value(v):
        if isinstance(v, str):
            return True
        if isinstance(v, dict):
            tbl = v.get("table")
            return isinstance(v.get("dax"), str) and (tbl is None or isinstance(tbl, str))
        return False

    if not isinstance(data, dict) or not all(
            isinstance(k, str) and _valid_value(v) for k, v in data.items()):
        raise ValueError(
            "--approved-dax JSON must map calc name -> DAX string (or "
            '{"dax": ..., "table": ...}) ' f"({path})")
    return data or None


def _load_authored(path):
    """Load a ``{calc_name: dax_string}`` mapping of authored keystone DAX for the second-compiler
    pre-pass from a JSON file. Returns ``None`` when ``path`` is falsy. Raises ``ValueError`` (a
    fail-fast) when the file is missing, unreadable, not JSON, or not an object of ``str -> str`` --
    so a typo never silently drops a keystone. Tolerates a UTF-8 BOM."""
    if not path:
        return None
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        raise ValueError(f"--author file not found: {path}")
    except (OSError, ValueError) as exc:  # ValueError covers json.JSONDecodeError
        raise ValueError(f"--author file is not readable JSON ({path}): {exc}")
    if not isinstance(data, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in data.items()):
        raise ValueError(f"--author JSON must map calc name -> DAX string ({path})")
    return data or None


_SCAN_READ_ERRORS = (OSError, ValueError, ET.ParseError, zipfile.BadZipFile, RuntimeError)


def _scan_xml(text, expected_tag):
    root = ET.fromstring(text.lstrip("\ufeff"))
    if _local(root.tag) != expected_tag:
        raise ValueError(f"expected Tableau <{expected_tag}> XML, found <{_local(root.tag)}>")
    return root


def scan_estate(source):
    """Read-only intake gate: check exports and uniquely resolve every published dependency.

    The build and scan share the filename/XML alias index. ``ready`` only means that inputs were
    readable and that each dependency identifies one export; it is not a build or refresh verdict.
    """
    datasource_ids, workbook_ids = source.list_datasources(), source.list_workbooks()
    claims, readable_names, issues = {}, [], []
    if not datasource_ids and not workbook_ids:
        issues.append({"code": "empty_input",
                       "message": "No Tableau exports found. Add .twb, .twbx, .tds, or .tdsx files."})

    for ds_id in datasource_ids:
        asset = {"name": source.asset_name(ds_id), "source_id": str(ds_id)}
        try:
            root = _scan_xml(source.read_datasource(ds_id), "datasource")
        except _SCAN_READ_ERRORS as exc:
            issues.append(dict(asset, code="unreadable_datasource", message=f"{type(exc).__name__}: {exc}"))
            _record_datasource_claim(claims, dict(asset, readable=False))
            continue
        readable_names.append(asset["name"])
        _record_datasource_claim(claims, dict(asset, readable=True), root=root)

    workbooks = []
    missing = {}
    for wb_id in workbook_ids:
        entry = {"name": source.asset_name(wb_id), "kind": None,
                 "published_ds_name": None, "datasource_present": None,
                 "source_id": str(wb_id), "published_dependencies": []}
        workbooks.append(entry)
        asset = {"name": entry["name"], "source_id": entry["source_id"]}
        try:
            text = source.read_workbook(wb_id)
            _scan_xml(text, "workbook")
            inventory = list_workbook_datasources(text)
        except _SCAN_READ_ERRORS as exc:
            issues.append(dict(asset, code="unreadable_workbook", message=f"{type(exc).__name__}: {exc}"))
            continue
        if not inventory:
            issues.append(dict(asset, code="no_workbook_datasource",
                               message="No datasource was found in the workbook. Supply the original workbook export."))
            continue
        primary_published = _is_published_datasource(inventory[0])
        entry["kind"] = "published" if primary_published else "embedded"
        for i, ds in enumerate(inventory):
            if not _is_published_datasource(ds):
                continue
            name = ds.get("label") or ds.get("caption") or ds.get("name")
            key = _norm_ds(name)
            matches = claims.get(key, [])
            if not key:
                status = "unidentified"
                message = f"Cannot identify published datasource {name!r} from this export."
            elif not matches:
                status = "missing"
                missing[key] = name
                message = f"Add the published datasource export for {name!r} and re-scan."
            elif len(matches) > 1:
                status = "ambiguous"
                paths = ", ".join(candidate["source_id"] for candidate in matches)
                message = f"Multiple exports match {name!r}: {paths}. Keep only the intended export."
            elif not matches[0]["readable"]:
                status = "unreadable"
                message = f"The export for published datasource {name!r} is unreadable. Replace it and re-scan."
            else:
                status = "present"
                message = None
            entry["published_dependencies"].append({"name": name, "status": status, "candidates": matches})
            if i == 0:
                entry.update(published_ds_name=name, datasource_present=status == "present")
            if message:
                issues.append(dict(asset, code=f"published_datasource_{status}", message=message))

    return {
        "datasources_present": sorted(set(readable_names)),
        "workbooks": workbooks,
        "missing_published_datasources": sorted(missing.values()),
        "status": "blocked" if issues else "ready",
        "issues": issues,
    }


def main(argv=None):
    """One-command estate migration over a local folder of ``.tds`` / ``.twb`` files (offline)."""
    parser = argparse.ArgumentParser(
        prog="migrate_estate",
        description="One-button Tableau -> Microsoft Fabric estate migration (offline-first).",
    )
    parser.add_argument("-i", "--input",
                        help="folder of exported Tableau .tds / .twb files")
    parser.add_argument("-o", "--output",
                        help="output bundle folder (semantic models + pbip + report.json + summary.md)")
    parser.add_argument("--physical-names", metavar="JSON",
                        help="complete physical-names/1 map of local assets to safe short folder names; "
                             "original display names and published-datasource match keys are preserved")
    parser.add_argument("--capabilities", action="store_true",
                        help="print engine version and supported opt-in capabilities without building")
    parser.add_argument("--no-pbip", action="store_true",
                        help="skip the openable .pbip projects (emit only semantic_models/ folders)")
    parser.add_argument("--approved-dax", metavar="JSON",
                        help="path to a JSON file of human-approved second-compiler "
                             "(assisted-translation) results, mapping calc name -> DAX string (or "
                             '{"dax": ..., "table": ...} to also name a calc column\'s home table); '
                             "each name-matching stub lands as a live, audit-stamped measure/calc "
                             "column instead of an inert stub")
    parser.add_argument("--viz-advice", action="store_true",
                        help="also write a reports/<Name>.viz-advice.json sidecar per workbook with "
                             "ranked alternative chart types per visual (Tier-2 viz advisor; "
                             "deterministic, additive, never alters the rebuilt PBIR)")
    parser.add_argument("--semantic-colours", "--semantic-colors", dest="semantic_colours",
                        action="store_true",
                        help="paint an UNAUTHORED two-member polarity colour domain "
                             "(negative/positive, loss/profit, fail/pass, ...) semantic red/green "
                             "instead of Tableau's default categorical ramp. Off by default: a "
                             "workbook that authors no palette still RENDERS in Tableau's own "
                             "colours, so the default reproduces the source rather than "
                             "reinterpreting it. An explicitly authored palette always wins over "
                             "both, with or without this flag")
    parser.add_argument("--second-compile", action="store_true",
                        help="turn on the SECOND-COMPILER landing pre-pass per workbook: land "
                             "keystone-dependent stub calcs as faithful, gated DAX (from the engine's "
                             "own idiom detectors + fix-point cascade) and feed them through the same "
                             "--approved-dax landing seam. Opt-in; the default run is byte-identical")
    parser.add_argument("--author", metavar="JSON",
                        help="path to a JSON file of authored keystone DAX (calc name -> DAX string) "
                             "for the second-compiler pre-pass; implies --second-compile. Each entry "
                             "is gate-checked and used to seed the cascade so its dependents land too")
    parser.add_argument("--scan", action="store_true",
                        help="PRE-BUILD DISCOVERY ONLY (no build): check that Tableau exports are "
                             "readable and that each published datasource identifies one export. "
                             "Writes <output>/scan.json and exits non-zero on blockers.")
    parser.add_argument("--force", "--overwrite", action="store_true", dest="force",
                        help="build even if <output> already holds a prior report.json (overwrite "
                             "in place); the default is to STOP so a new run never silently mixes "
                             "with a previous run's stale outputs")
    parser.add_argument("--storage-decision", metavar="JSON",
                        help="path to a JSON file supplying the operator's answer to a "
                             "'needs-storage-decision' outcome, mapping datasource name -> one of "
                             "Import, DirectQuery, DirectLake, recommended (use \"*\" for a "
                             "default). Only an outcome that ASKED for a decision is overridden; a "
                             "mode the engine chose confidently is left alone, and a datasource "
                             "whose schema could not be read is refused (supply a connection "
                             "instead). DirectLake emits a landing plan, never data")
    parser.add_argument("--accept-recommended-storage", action="store_true",
                        help="blanket opt-in: apply each needs-storage-decision datasource's own "
                             "already-computed recommended_mode. Equivalent to "
                             '--storage-decision with {"*": "recommended"}; an explicit '
                             "per-datasource entry still wins")
    parser.add_argument("--layout", choices=("legacy", "solver"), default="solver",
                        help="dashboard zone-layout engine. 'solver' (default) resolves the whole "
                             "zone TREE, so sibling zones cannot overlap by construction and fewer "
                             "visuals are squashed to their minimum size; 'legacy' scales each "
                             "zone's absolute rect independently and repairs collisions afterwards. "
                             "'legacy' is also the per-zone fallback inside the solver, so it is "
                             "never fully bypassed -- pass it explicitly only to reproduce a "
                             "pre-solver migration.")
    args = parser.parse_args(argv)
    if args.capabilities:
        with open(os.path.join(os.path.dirname(__file__), "..", "VERSION"),
                  encoding="utf-8-sig") as fh:
            version = fh.read().strip()
        print(json.dumps({"schema": "tableau-engine-capabilities/1", "engine_version": version,
                          "capabilities": {"physical_names": 1}}, sort_keys=True))
        return 0
    missing = [flag for flag, value in (("-i/--input", args.input), ("-o/--output", args.output))
               if value is None]
    if missing:
        parser.error("the following arguments are required: " + ", ".join(missing))

    try:
        approved_calc_dax = _load_approved_dax(args.approved_dax)
    except ValueError as exc:
        parser.error(str(exc))

    try:
        authored = _load_authored(args.author)
    except ValueError as exc:
        parser.error(str(exc))
    second_compile = bool(args.second_compile or authored)

    try:
        storage_decisions = _load_storage_decisions(args.storage_decision,
                                                    args.accept_recommended_storage)
    except ValueError as exc:
        parser.error(str(exc))

    # Fail fast on an input path that cannot possibly hold Tableau exports. Without this a typo'd
    # -i silently produced an EMPTY bundle and exited 0 -- "Bundle written to: ..." with 0/0
    # workbooks reads as success, so the mistake surfaces much later (or never). An input folder
    # that exists but holds no Tableau file is a different, recoverable case and still builds.
    if not os.path.isdir(args.input):
        what = "is not a directory" if os.path.exists(args.input) else "does not exist"
        parser.error(f"--input {os.path.abspath(args.input)} {what}. "
                     "Point -i at a folder of Tableau exports (.twb/.twbx/.tds/.tdsx).")

    source = LocalFilesSource(args.input)

    if args.scan:
        if args.physical_names is not None:
            try:
                _load_physical_names(source, args.physical_names,
                                     source.list_datasources(), source.list_workbooks())
            except PhysicalNamesError as exc:
                parser.error(str(exc))
        manifest = scan_estate(source)
        os.makedirs(args.output, exist_ok=True)
        scan_path = os.path.join(args.output, "scan.json")
        with open(scan_path, "w", encoding="utf-8") as fh:
            json.dump(manifest, fh, indent=2)
        for wb in manifest["workbooks"]:
            print(f"  {wb['name']}: {wb['kind'] or 'no datasource detected'}")
            for dependency in wb["published_dependencies"]:
                print(f"    published datasource {dependency['name']!r} [{dependency['status']}]")
        for issue in manifest["issues"]:
            subject = f"{issue['source_id']}: " if issue.get("source_id") else ""
            print(f"[STOP] {subject}{issue['message']}")
        missing = manifest["missing_published_datasources"]
        if missing:
            print(f"[ACTION] Fetch these published datasource(s) into "
                  f"{os.path.abspath(args.input)} BEFORE building, then re-scan: {missing}")
            print('  e.g. python fetch_tds.py --datasource-name "<name>" '
                  "--include-extract --out <input folder>")
        if manifest["status"] == "ready":
            print("[OK] Exports are readable and all published datasource names resolve uniquely. "
                  "Ready for the build (STEP 2).")
        print(f"Scan manifest written to: {os.path.abspath(scan_path)}")
        return 0 if manifest["status"] == "ready" else 1

    # Fail-loud stale-output guard: refuse a FRESH build into an -o that already holds a prior
    # report.json, so a new migration never silently mixes with a previous run's outputs (the
    # AAR's stale-$RUN foot-gun, on the OUTPUT side; new_run.py fixes the input side). An
    # intentional re-run that LANDS calcs into the same bundle (--approved-dax / --author /
    # --second-compile -- the documented second-compiler loop) is exempt, as is an explicit
    # --force overwrite-in-place.
    prior_report = os.path.join(args.output, "report.json")
    landing_rerun = bool(args.approved_dax or second_compile)
    if not args.force and not landing_rerun and os.path.isfile(prior_report):
        print(f"[STOP] Refusing to build: {os.path.abspath(prior_report)} already exists -- "
              f"'{os.path.abspath(args.output)}' holds a prior migration's output.")
        print("       Building here would mix this run with a previous run's stale outputs. Point "
              "-o at a FRESH, empty folder")
        print(r'       (mint one with: py -3.11 "$SKILL\scripts\new_run.py" --root C:\tfmig), or '
              "pass --force to overwrite in place.")
        return 2

    try:
        report = migrate_estate(source, args.output, pbip=not args.no_pbip,
                                approved_calc_dax=approved_calc_dax, viz_advice=args.viz_advice,
                                second_compile=second_compile, authored=authored,
                                layout=args.layout, storage_decisions=storage_decisions,
                                semantic_colours=args.semantic_colours,
                                **({"physical_names": args.physical_names}
                                   if args.physical_names is not None else {}))
    except PhysicalNamesError as exc:
        parser.error(str(exc))
    s = report["summary"]
    print(
        f"Datasources: {s['datasources_migrated']}/{s['datasources_total']} migrated "
        f"({s['datasources_fallback']} fallback, {s['datasources_error']} error) | "
        f"Measures: {s['measures_translated']}/{s['measures_total']} translated | "
        f"Workbooks: {s['workbooks_viz_built']}/{s['workbooks_total']} viz built"
    )
    if s.get("workbook_calcs_total"):
        print(
            f"Workbook calcs: {s['workbook_calcs_translated']}/{s['workbook_calcs_total']} "
            f"translated ({s['workbook_calcs_coverage_pct']}% coverage), "
            f"{s['workbook_calcs_needs_review']} need review"
        )
    print(f"Bundle written to: {os.path.abspath(args.output)}")
    if not (s.get("workbooks_total") or s.get("datasources_total")):
        # An input folder with nothing Tableau-shaped in it. The bundle is valid but EMPTY, and
        # "Bundle written to: ..." on its own reads as success -- say plainly that nothing was
        # found, and name the extensions that would have been, so the mistake is caught here.
        print(f"[WARN] Nothing to migrate: no .twb/.twbx/.tds/.tdsx found under "
              f"{os.path.abspath(args.input)} (searched recursively). The bundle is empty.")
    openable = report.get("openable_outputs") or []
    path_notices = _desktop_path_notices(report)
    if openable:
        # Emit REAL absolute paths automatically -- the agent should never have to be asked for the
        # output filepath, and can copy these straight to the user.
        if any(n["status"] == "over_budget" for _, n in path_notices):
            print(f"Generated PBIP projects: {len(openable)} (see Desktop path warnings below)")
        else:
            print(f"Openable projects: {len(openable)} (double-click the .pbip in Power BI Desktop)")
        for o in openable:
            print(f"  {o['name']} ({o['kind']}): {o['pbip']}")
    for name, notice in path_notices:
        print(f"[WARN] {name}: {notice['message']}")
    for error in _pbip_verification_messages(report):
        print(f"[FAIL] PBIP not listed as openable: {error}")
    if s.get("needs_review_total"):
        print(f"Next step: RUN the second-compiler pass automatically (no separate GO prompt) -- "
              f"{s['needs_review_total']} calculation(s) stubbed -> read repair-queue.json, author "
              f"faithful DAX for root stubs, validate offline, and land by re-running with "
              f"--author approved_dax.json (or --approved-dax approved_dax.json).")
    if s.get("visuals_warned"):
        print(f"Next step: OFFER the Tier-3 dashboard audit -- {s['visuals_warned']} visual(s) warned "
              f"-> present them to the user and run the audit only on an explicit GO (see summary.md "
              f"'PENDING REVIEW GATES' and resources/dashboard-audit.md); if declined, this "
              f"deterministic rebuild ships as-is. Do NOT report the migration as done until this and "
              f"any second-compiler offer above have been made.")
    if s.get("partitions_stubbed_total"):
        print(f"Next step: {s['partitions_stubbed_total']} table partition(s) need manual M "
              f"completion -> see summary.md ('manual M partition completion'); the original SQL "
              f"is preserved in report.json.")
    dod = report.get("definition_of_done") or {}
    if dod.get("applicable"):
        # ASCII markers only -- Windows cp1252 stdout raises on emoji. Soft-but-loud: exit stays 0.
        marker = {"failed": "[FAIL]", "pass": "[OK]", "warn": "[WARN]",
                  "skipped": "[--]"}.get(dod.get("status"), "[--]")
        print(f"{marker} Definition of done: {dod.get('status')} -- {dod.get('reports_bound', 0)}/"
              f"{dod.get('workbooks_total', 0)} workbook report(s) rebuilt and bound "
              f"(see summary.md).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
