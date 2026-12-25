"""Offline tests for the report-deploy path added to deploy_to_fabric.py.

Covers the PURE report builders + folder I/O + the byConnection rebind + PBIP discovery, and drives
``deploy_report`` / ``deploy_pbip`` through a fake ``_http`` so the create/update routing and the
model-then-report order are exercised WITHOUT touching a Fabric tenant or the network.
"""
import base64
import json

import pytest

import deploy_to_fabric as D
from test_twb_to_pbir import IMAGE_BUTTON_TWB, _PNG, _PNG2
from twb_to_pbir import migrate_twb_to_pbir

_WS_GUID = "11111111-2222-3333-4444-555555555555"
_MODEL_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

_PBIR_BYPATH = json.dumps({
    "$schema": "https://developer.microsoft.com/json-schemas/fabric/item/report/"
               "definitionProperties/2.0.0/schema.json",
    "version": "4.0",
    "datasetReference": {"byPath": {"path": "../DemoModel.SemanticModel"}},
})


def _write_report_folder(root, *, pbir=_PBIR_BYPATH, display="DemoReport"):
    (root / "definition").mkdir(parents=True)
    (root / "definition.pbir").write_text(pbir, encoding="utf-8")
    (root / "definition" / "report.json").write_text("{}", encoding="utf-8")
    (root / "definition" / "version.json").write_text('{"version": "2.0.0"}', encoding="utf-8")
    (root / ".platform").write_text(
        json.dumps({"metadata": {"type": "Report", "displayName": display}}), encoding="utf-8")


def _write_model_folder(root):
    (root / "definition").mkdir(parents=True)
    (root / ".platform").write_text('{"metadata": {"type": "SemanticModel"}}', encoding="utf-8")
    (root / "definition.pbism").write_text('{"version": "4.0"}', encoding="utf-8")
    (root / "definition" / "model.tmdl").write_text("model DemoModel", encoding="utf-8")


def _write_compiled_image_report(root, model_stem):
    parts = migrate_twb_to_pbir(
        IMAGE_BUTTON_TWB, dataset_name=model_stem, report_name="DemoReport",
        resources={"Image/Logo.png": _PNG, "Image/Icon.png": _PNG2})["parts"]
    D.write_model_folder(parts, str(root))
    resources = {name: (root / name).read_bytes() for name in parts if name.startswith("StaticResources/")}
    assert len(resources) == 3  # The logo, the icon, and the custom theme.
    assert {data for name, data in resources.items() if name.endswith(".png")} == {_PNG, _PNG2}
    return resources


# -- read_report_folder ---------------------------------------------------------------------
def test_read_report_folder_captures_pbir_and_posix_keys(tmp_path):
    root = tmp_path / "DemoReport.Report"
    _write_report_folder(root)
    (root / "notes.txt").write_text("skip me", encoding="utf-8")  # non-report file is skipped
    (root / "notes.json").write_text("{}", encoding="utf-8")

    parts = D.read_report_folder(str(root))

    assert set(parts) == {
        "definition.pbir", "definition/report.json", "definition/version.json", ".platform",
    }
    assert "definition.pbir" in parts  # the part read_model_folder would miss
    assert all("\\" not in k for k in parts)


def test_read_report_folder_empty_raises(tmp_path):
    (tmp_path / "Empty.Report").mkdir()
    with pytest.raises(FileNotFoundError):
        D.read_report_folder(str(tmp_path / "Empty.Report"))


# -- build_report_create_payload / build_report_update_payload ------------------------------
def test_build_report_create_payload_has_displayname_and_base64_parts():
    parts = {"definition.pbir": _PBIR_BYPATH}
    body = D.build_report_create_payload("DemoReport", parts, description="hi")

    assert body["displayName"] == "DemoReport"
    assert body["description"] == "hi"
    one = body["definition"]["parts"][0]
    assert one["path"] == "definition.pbir"
    assert one["payloadType"] == "InlineBase64"
    assert base64.b64decode(one["payload"]).decode("utf-8") == _PBIR_BYPATH


def test_build_report_update_payload_has_no_displayname():
    body = D.build_report_update_payload({"definition.pbir": _PBIR_BYPATH})
    assert "displayName" not in body
    assert body["definition"]["parts"][0]["path"] == "definition.pbir"


# -- rebind_report_byConnection -------------------------------------------------------------
def test_rebind_byconnection_exact_shape_preserves_schema_and_version():
    parts = {"definition.pbir": _PBIR_BYPATH, "definition/report.json": "{}"}
    out = D.rebind_report_byConnection(parts, _MODEL_ID)

    doc = json.loads(out["definition.pbir"])
    assert doc["datasetReference"] == {
        "byConnection": {"connectionString": f"semanticmodelid={_MODEL_ID}"}}
    assert "byPath" not in json.dumps(doc["datasetReference"])
    # schema + version are carried through untouched (the byConnection example's exact shape)
    assert doc["$schema"].endswith("definitionProperties/2.0.0/schema.json")
    assert doc["version"] == "4.0"
    # other parts are untouched; the input dict is not mutated
    assert out["definition/report.json"] == "{}"
    assert "byPath" in parts["definition.pbir"]


def test_rebind_byconnection_fail_closed_cases():
    good = {"definition.pbir": _PBIR_BYPATH}
    assert D.rebind_report_byConnection(good, "") is None           # empty model id
    assert D.rebind_report_byConnection(good, None) is None         # no model id
    assert D.rebind_report_byConnection({"other": "x"}, _MODEL_ID) is None   # no definition.pbir
    assert D.rebind_report_byConnection({"definition.pbir": "{bad"}, _MODEL_ID) is None  # bad JSON
    assert D.rebind_report_byConnection("nope", _MODEL_ID) is None  # not a dict
    assert D.rebind_report_byConnection({"definition.pbir": "[1,2]"}, _MODEL_ID) is None  # not obj


# -- find_item_id idempotency on a reports-shaped list --------------------------------------
def test_find_item_id_matches_report_by_name():
    reports = [{"displayName": "Other", "id": "1"}, {"displayName": "Demo Report", "id": "rep-9"}]
    assert D.find_item_id(reports, "demo report") == "rep-9"
    assert D.find_item_id(reports, "missing") is None


# -- discover_pbip --------------------------------------------------------------------------
def test_discover_pbip_finds_one_model_and_report(tmp_path):
    bundle = tmp_path / "DemoBundle"
    _write_model_folder(bundle / "DemoModel.SemanticModel")
    _write_report_folder(bundle / "DemoReport.Report")
    (bundle / "DemoModel.pbip").write_text(_VALID_POINTER, encoding="utf-8")

    model_dir, report_dir = D.discover_pbip(str(bundle))
    assert model_dir.endswith("DemoModel.SemanticModel")
    assert report_dir.endswith("DemoReport.Report")

    # Explicit selection follows the same pointer and model reference.
    m2, r2 = D.discover_pbip(str(bundle / "DemoModel.pbip"))
    assert (m2, r2) == (model_dir, report_dir)


def test_discover_pbip_missing_and_ambiguous(tmp_path):
    empty = tmp_path / "Empty"
    empty.mkdir()
    with pytest.raises(FileNotFoundError):
        D.discover_pbip(str(empty))

    _write_model_folder(empty / "A.SemanticModel")
    _write_report_folder(empty / "One.Report")
    _write_report_folder(empty / "Two.Report")
    with pytest.raises(RuntimeError):
        D.discover_pbip(str(empty))


# -- verify_pbip (read-only .pbip health check; anti-hallucination ground truth) ------------
_VALID_POINTER = json.dumps({
    "$schema": "https://developer.microsoft.com/json-schemas/fabric/pbip/pbipProperties/1.0.0/"
               "schema.json",
    "version": "1.0",
    "artifacts": [{"report": {"path": "DemoReport.Report"}}],
    "settings": {"enableAutoRecovery": True},
}, indent=2)


def _write_valid_bundle(bundle):
    _write_model_folder(bundle / "DemoModel.SemanticModel")
    (bundle / "DemoModel.SemanticModel" / "definition" / "tables").mkdir(parents=True)
    (bundle / "DemoModel.SemanticModel" / "definition" / "tables" / "Orders.tmdl").write_text(
        "table Orders\n\tcolumn Sales\n", encoding="utf-8")
    _write_report_folder(bundle / "DemoReport.Report")
    pbip = bundle / "DemoModel.pbip"
    pbip.write_text(_VALID_POINTER, encoding="utf-8")
    return pbip


def test_verify_pbip_ok_on_valid_bundle(tmp_path):
    bundle = tmp_path / "Good"
    bundle.mkdir()
    pbip = _write_valid_bundle(bundle)

    v = D.verify_pbip(str(pbip))
    assert v["ok"] is True
    assert v["issues"] == []
    assert v["pointer"]["kind"] == "json"
    assert v["pointer"]["bytes"] < 1000  # a .pbip is SUPPOSED to be tiny
    assert v["semantic_model"]["tables"] == ["Orders"]
    assert v["report"]["has_definition_pbir"] is True
    # resolving via the bundle DIRECTORY is equivalent
    assert D.verify_pbip(str(bundle))["ok"] is True


def test_pbip_resolution_follows_both_links_when_extra_folders_exist(tmp_path):
    pbip = _write_valid_bundle(tmp_path)
    _write_model_folder(tmp_path / "A-stale.SemanticModel")
    _write_report_folder(tmp_path / "A-stale.Report")
    model, report = D.discover_pbip(str(pbip))
    assert model == str(tmp_path / "DemoModel.SemanticModel")
    assert report == str(tmp_path / "DemoReport.Report")
    verdict = D.verify_pbip(tmp_path)
    assert verdict["ok"] and verdict["report"]["path"] == report
    assert verdict["semantic_model"]["path"] == model

    (tmp_path / "Other.pbip").write_text(_VALID_POINTER, encoding="utf-8")
    assert not D.verify_pbip(tmp_path)["ok"]
    with pytest.raises(RuntimeError, match="exact .pbip file"):
        D.discover_pbip(tmp_path)
    assert D.discover_pbip(pbip) == (model, report)


@pytest.mark.parametrize("doc", [
    ["not a pointer object"],
    {"$schema": None, "artifacts": [{"report": {"path": "DemoReport.Report"}}]},
    {"$schema": "pbipProperties", "artifacts": None},
    {"$schema": "pbipProperties", "artifacts": [{"report": {"path": 42}}]},
])
def test_malformed_pointer_json_is_a_verdict_not_a_traceback(tmp_path, doc):
    pbip = _write_valid_bundle(tmp_path)
    pbip.write_text(json.dumps(doc), encoding="utf-8")
    verdict = D.verify_pbip(pbip)
    assert not verdict["ok"] and verdict["pointer"]["kind"] == "json"
    assert verdict["issues"]


def test_broken_pbir_link_is_rejected_even_with_a_healthy_sibling(tmp_path, monkeypatch, capsys):
    pointer = _write_valid_bundle(tmp_path)
    definition = tmp_path / "DemoReport.Report" / "definition.pbir"
    definition.write_text(_PBIR_BYPATH.replace("DemoModel", "Missing"), encoding="utf-8")
    verdict = D.verify_pbip(pointer)
    assert not verdict["ok"]
    assert "definition.pbir" in verdict["issues"][0] and "Missing.SemanticModel" in verdict["issues"][0]
    with pytest.raises(FileNotFoundError, match="Missing.SemanticModel"):
        D.discover_pbip(pointer)

    def unexpected_network(*args, **kwargs):
        pytest.fail("A bad local project must not request credentials or call Fabric")

    monkeypatch.setattr(D, "acquire_token", unexpected_network)
    monkeypatch.setattr(D, "_http", unexpected_network)
    for options in ([], ["--dry-run"]):
        assert D.main(["--pbip", str(pointer), "--workspace", "Test", *options]) == 1
        assert "Missing.SemanticModel" in capsys.readouterr().err


def test_verify_pbip_flags_zip_clobbered_pointer(tmp_path):
    import zipfile
    bundle = tmp_path / "Clobbered"
    bundle.mkdir()
    pbip = _write_valid_bundle(bundle)
    with zipfile.ZipFile(str(pbip), "w") as z:  # the exact disaster: zip written over the pointer
        z.writestr("x.txt", "boom")

    v = D.verify_pbip(str(pbip))
    assert v["ok"] is False
    assert v["pointer"]["kind"] == "binary-zip"
    assert v["pointer"]["header_hex"].startswith("50 4B")  # 'PK'
    joined = " ".join(v["issues"]).lower()
    assert "never zip a .pbip" in joined
    assert "restore" in joined


def test_verify_pbip_flags_non_json_pointer(tmp_path):
    bundle = tmp_path / "Garbage"
    bundle.mkdir()
    pbip = _write_valid_bundle(bundle)
    pbip.write_bytes(b"\x00\x01not json at all")

    v = D.verify_pbip(str(pbip))
    assert v["ok"] is False
    assert v["pointer"]["kind"] == "non-json"


def test_verify_pbip_flags_missing_report_folder(tmp_path):
    bundle = tmp_path / "NoReport"
    bundle.mkdir()
    pbip = _write_valid_bundle(bundle)
    import shutil
    shutil.rmtree(str(bundle / "DemoReport.Report"))

    v = D.verify_pbip(str(pbip))
    assert v["ok"] is False
    assert any("report folder" in i.lower() for i in v["issues"])


def test_verify_pbip_missing_bundle_is_a_verdict_not_a_raise(tmp_path):
    v = D.verify_pbip(str(tmp_path / "does-not-exist"))
    assert v["ok"] is False
    assert v["issues"]


def test_verify_pbip_cli_exit_codes_and_output(tmp_path, capsys):
    bundle = tmp_path / "CliGood"
    bundle.mkdir()
    pbip = _write_valid_bundle(bundle)

    assert D.main(["--verify-pbip", str(pbip)]) == 0
    out = capsys.readouterr().out
    assert "OK" in out and "do NOT zip" in out

    import zipfile
    with zipfile.ZipFile(str(pbip), "w") as z:
        z.writestr("x.txt", "boom")
    assert D.main(["--verify-pbip", str(pbip)]) == 1
    out = capsys.readouterr().out
    assert "CLOBBERED" in out

    # --json prints the raw verdict
    assert D.main(["--verify-pbip", str(bundle), "--json"]) in (0, 1)
    assert '"pointer"' in capsys.readouterr().out


def test_report_name_from_folder_prefers_platform_displayname(tmp_path):
    root = tmp_path / "folder-stem.Report"
    _write_report_folder(root, display="Pretty Name")
    assert D._report_name_from_folder(str(root)) == "Pretty Name"


# -- deploy_report routing (create vs update) via a fake _http ------------------------------
class _FakeHttp:
    """Records calls and answers list/create/update like the Fabric REST report endpoints."""

    def __init__(self, existing_reports=None, create_status=201):
        self.calls = []
        self.existing = existing_reports or []
        self.create_status = create_status

    def __call__(self, method, url, token, body=None, extra_headers=None, timeout=120):
        self.calls.append((method, url, body))
        if method == "GET" and url.endswith("/reports"):
            return 200, {}, {"value": self.existing}
        if method == "GET" and url.endswith("/semanticModels"):
            return 200, {}, {"value": []}
        if method == "POST" and url.endswith("/reports"):
            return self.create_status, {}, {"id": "report-new"}
        if method == "POST" and url.endswith("/updateDefinition"):
            return 200, {}, None
        raise AssertionError(f"unexpected {method} {url}")


def test_deploy_report_create(monkeypatch):
    fake = _FakeHttp(existing_reports=[])
    monkeypatch.setattr(D, "_http", fake)
    parts = {"definition.pbir": json.dumps({
        "$schema": "x", "version": "4.0",
        "datasetReference": {"byConnection": {"connectionString": f"semanticmodelid={_MODEL_ID}"}}})}

    summary = D.deploy_report(parts, report_name="DemoReport", workspace=_WS_GUID, token="tok")

    assert summary["operation"] == "created"
    assert summary["item_id"] == "report-new"
    posts = [c for c in fake.calls if c[0] == "POST"]
    assert posts and posts[0][1].endswith("/reports")
    assert posts[0][2]["displayName"] == "DemoReport"


def test_deploy_report_update_existing(monkeypatch):
    fake = _FakeHttp(existing_reports=[{"displayName": "DemoReport", "id": "rep-existing"}])
    monkeypatch.setattr(D, "_http", fake)

    summary = D.deploy_report({"definition.pbir": "{}"}, report_name="DemoReport",
                              workspace=_WS_GUID, token="tok")

    assert summary["operation"] == "updated"
    assert summary["item_id"] == "rep-existing"
    posts = [c for c in fake.calls if c[0] == "POST"]
    assert posts and posts[0][1].endswith("/reports/rep-existing/updateDefinition")
    assert "displayName" not in (posts[0][2] or {})


# -- deploy_pbip order + byConnection payload reaching the report POST ----------------------
@pytest.mark.parametrize("mapped", [False, True], ids=["legacy-name", "compact-name"])
def test_deploy_pbip_deploys_model_then_rebound_report(tmp_path, monkeypatch, mapped):
    bundle = tmp_path / "DemoBundle"
    model_stem = "m0001" if mapped else "DemoModel"
    model = bundle / f"{model_stem}.SemanticModel"
    _write_model_folder(model)
    (model / ".platform").write_text(json.dumps({
        "metadata": {"type": "SemanticModel", "displayName": "Logical Model"},
    }), encoding="utf-8")
    if mapped:
        (model / ".tableau-use-platform-name").touch()
    report_folder = bundle / "DemoReport.Report"
    expected_resources = _write_compiled_image_report(report_folder, model_stem)
    for folder in (model, report_folder):
        private_metadata = folder / ".pbi"
        private_metadata.mkdir()
        (private_metadata / "localSettings.json").write_text("{}", encoding="utf-8")

    calls = []

    def fake_http(method, url, token, body=None, extra_headers=None, timeout=120):
        calls.append((method, url, body))
        if method == "GET" and url.endswith("/semanticModels"):
            return 200, {}, {"value": []}
        if method == "GET" and url.endswith("/reports"):
            return 200, {}, {"value": []}
        if method == "POST" and url.endswith("/semanticModels"):
            return 201, {}, {"id": _MODEL_ID}
        if method == "POST" and url.endswith("/reports"):
            return 201, {}, {"id": "report-new"}
        raise AssertionError(f"unexpected {method} {url}")

    monkeypatch.setattr(D, "_http", fake_http)
    model_dir, report_dir = D.discover_pbip(str(bundle))

    result = D.deploy_pbip(model_dir, report_dir, workspace=_WS_GUID, token="tok")

    assert result["model"]["item_id"] == _MODEL_ID
    assert result["report"]["item_id"] == "report-new"

    # model POST precedes report POST (deploy order)
    post_urls = [u for (m, u, _b) in calls if m == "POST"]
    assert post_urls[0].endswith("/semanticModels")
    assert post_urls[-1].endswith("/reports")
    model_post = next(b for (m, u, b) in calls if m == "POST" and u.endswith("/semanticModels"))
    assert model_post["displayName"] == ("Logical Model" if mapped else "DemoModel")
    assert not any(p["path"].startswith(".pbi/") for p in model_post["definition"]["parts"])

    # the report POST carried a byConnection definition.pbir wired to the deployed model id
    report_post = next(b for (m, u, b) in calls if m == "POST" and u.endswith("/reports"))
    sent = {p["path"]: base64.b64decode(p["payload"]) for p in report_post["definition"]["parts"]}
    pbir = json.loads(sent["definition.pbir"])
    assert pbir["datasetReference"] == {
        "byConnection": {"connectionString": f"semanticmodelid={_MODEL_ID}"}}
    assert {path: data for path, data in sent.items() if path.startswith("StaticResources/")} == expected_resources
    assert not any(path.startswith(".pbi/") for path in sent)


def test_missing_registered_resource_stops_the_upload_before_auth(tmp_path, monkeypatch, capsys):
    pointer = _write_valid_bundle(tmp_path)
    report_folder = tmp_path / "DemoReport.Report"
    resources = _write_compiled_image_report(report_folder, "DemoModel")
    image = next(path for path in resources if path.endswith(".png"))
    (report_folder / image).unlink()

    def unexpected_request(*args, **kwargs):
        pytest.fail("A missing registered asset must stop before credentials or Fabric requests")

    monkeypatch.setattr(D, "acquire_token", unexpected_request)
    monkeypatch.setattr(D, "_http", unexpected_request)
    for mode in ([], ["--dry-run"]):
        assert D.main(["--pbip", str(pointer), "--workspace", "Test", *mode]) == 1
        assert image in capsys.readouterr().err


def test_deploy_pbip_rejects_missing_report_definition_before_model_deploy(tmp_path, monkeypatch):
    bundle = tmp_path / "DemoBundle"
    model = bundle / "DemoModel.SemanticModel"
    _write_model_folder(model)
    rep = bundle / "DemoReport.Report"
    rep.mkdir(parents=True)
    (rep / ".platform").write_text('{"metadata": {"type": "Report"}}', encoding="utf-8")

    def fake_http(method, url, token, body=None, extra_headers=None, timeout=120):
        pytest.fail(f"Invalid report should stop before any HTTP call: {method} {url}")

    monkeypatch.setattr(D, "_http", fake_http)
    with pytest.raises(FileNotFoundError, match="definition.pbir"):
        D.deploy_pbip(str(model), str(rep), workspace=_WS_GUID, token="tok")


def test_deploy_pbip_does_not_replace_the_reports_model_with_an_unrelated_folder(tmp_path, monkeypatch):
    _write_valid_bundle(tmp_path)
    other = tmp_path / "Other.SemanticModel"
    _write_model_folder(other)
    monkeypatch.setattr(D, "deploy_model", lambda *a, **k: pytest.fail("unexpected model deployment"))
    with pytest.raises(ValueError, match="not the supplied model"):
        D.deploy_pbip(str(other), str(tmp_path / "DemoReport.Report"),
                      workspace=_WS_GUID, token="tok")
