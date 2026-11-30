"""Skin Lab на снимке реальной базы: аналоги через /api/analysis и /api/analogs, вставленные составы,
профили с ограничениями, качество порогов на размеченных парах."""
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from helpers import reset_schema, seed_real

from app import llm
from app.api import app
from app.db import get_connection
from evals import analogs as labelled

client = TestClient(app)
DATA = {p["ref"]: p for p in json.loads((Path(__file__).parent / "data" / "real_catalog.json")
                                        .read_text(encoding="utf-8"))["products"]}
STRICT = "lab-real-profile-strict-01"


@pytest.fixture(scope="module", autouse=True)
def ids():
    reset_schema()
    conn = get_connection()
    found = seed_real(conn)
    conn.close()
    ok(client.put(f"/api/profile/{STRICT}", json={"skin_type": "dry", "sensitivity": 3,
                                                  "avoid_groups": ["fragrance", "essential_oil", "alcohol_denat"]}))
    return found


@pytest.fixture(autouse=True)
def no_model(monkeypatch):
    def unavailable(*args, **kwargs):
        raise llm.LLMError("модель отключена в тесте")
    monkeypatch.setattr(llm, "complete", unavailable)


def ok(response):
    assert response.status_code < 300, response.text
    return response.json()


def refs(ids, items):
    back = {v: k for k, v in ids.items()}
    return [back[i["id"]] for i in items]


def inci(ref):
    return ", ".join(i["display_name"] for i in DATA[ref]["ingredients"])


def analysis(**body):
    return ok(client.post("/api/analysis", json=body))


def analogs(**body):
    return ok(client.post("/api/analogs", json=body))


def test_known_products_get_analogs_of_the_same_category(ids):
    for ref, expected in ((13, {12, 47, 48}), (92, {93, 94, 95}), (172, {6, 17, 155}), (184, {146, 195, 217})):
        found = analysis(product_id=ids[ref])["analogs"]
        assert set(refs(ids, found["items"])) & expected, ref
        assert {i["category"] for i in found["items"]} == {DATA[ref]["category"]}
        assert all(i["level"] and i["shared"] for i in found["items"])


def test_same_formula_under_different_names(ids):
    found = analysis(product_id=ids[148])["analogs"]["items"]
    assert refs(ids, found)[0] == 153 and found[0]["level"] == "та же формула" and found[0]["same_formula"]
    assert DATA[148]["name"] != DATA[153]["name"]


def test_versions_of_the_same_product_are_not_analogs(ids):
    # 57 и 58 — одно и то же средство CeraVe, загруженное дважды
    assert DATA[57]["name"] == DATA[58]["name"]
    assert 58 not in refs(ids, analysis(product_id=ids[57])["analogs"]["items"])


def test_reasons_are_explained(ids):
    item = analysis(product_id=ids[13])["analogs"]["items"][0]
    assert item["common"] <= item["total"] and item["functions"]
    for key in ("missing", "lost_functions", "extra", "differences"):
        assert isinstance(item[key], list)
    compared = ok(client.post("/api/analogs/compare", json={"product_id": ids[13], "other_id": item["id"]}))
    assert compared["shared"] and "концентраций в составе нет" in compared["note"]
    assert all(set(x) == {"name", "role"} for x in compared["shared"] + compared["only_a"] + compared["only_b"])


def test_composition_mode_ignores_profile_restrictions_but_marks_fit(ids):
    plain = analogs(product_id=ids[92], mode="composition")
    strict = analogs(product_id=ids[92], mode="composition", profile_id=STRICT)
    assert refs(ids, plain["items"]) == refs(ids, strict["items"])
    assert any(i["fit"]["level"] == "bad" and i["fit"]["reasons"] for i in strict["items"])


def test_personal_mode_applies_strict_exclusions(ids):
    for ref in (92, 80, 137, 6):
        personal = analogs(product_id=ids[ref], mode="personal", profile_id=STRICT)
        assert personal["items"], ref
        assert all(i["fit"]["level"] != "bad" for i in personal["items"])


def test_personal_mode_explains_when_profile_excludes_everything(ids):
    personal = analogs(product_id=ids[10], mode="personal", profile_id=STRICT)
    assert not personal["items"] and "профиль исключает" in personal["reason"]
    anonymous = analogs(product_id=ids[10], mode="personal")
    assert anonymous["items"] and "Профиль кожи не заполнен" in anonymous["notice"]


def test_no_close_analogs_explained_with_functional_alternatives(ids):
    found = analysis(product_id=ids[4])["analogs"]
    assert not found["items"] and "вспомогательных веществ аналогом не считаю" in found["reason"]
    assert found["alternatives"] and all(a["category"] == "moisturizer" and a["action_covered"]
                                         for a in found["alternatives"])
    action = analogs(product_id=ids[4], mode="action")
    assert refs(ids, action["items"]) == refs(ids, found["alternatives"])


def test_action_mode_finds_other_formulas_for_the_same_task(ids):
    composition = set(refs(ids, analogs(product_id=ids[13], mode="composition")["items"]))
    action = analogs(product_id=ids[13], mode="action", purpose=["pigmentation"])
    assert action["items"] and not composition & set(refs(ids, action["items"]))
    assert all("осветляющие компоненты" in i["action_covered"] for i in action["items"])
    # все средства с той же функцией уже похожи и по составу — об этом говорится прямо
    azelaic = analogs(product_id=ids[6], mode="action")
    assert not azelaic["items"] and "«По составу»" in azelaic["reason"]


def test_show_more_pages_do_not_repeat(ids):
    first = analogs(product_id=ids[137], mode="composition")
    assert first["more"] and len(first["items"]) == 3
    second = analogs(product_id=ids[137], mode="composition", offset=3)
    assert second["items"] and not set(refs(ids, first["items"])) & set(refs(ids, second["items"]))


def test_pasted_inci_needs_category_and_then_matches_real_product(ids):
    no_category = analysis(inci=inci(13))
    assert no_category["analogs"]["need_category"] and not no_category["analogs"]["items"]
    pasted = analysis(inci=inci(13), category="serum")
    found = refs(ids, pasted["analogs"]["items"])
    assert found[0] == 13 and pasted["analogs"]["items"][0]["level"] == "та же формула" and 12 in found


def test_pasted_sunscreen_category_is_guessed(ids):
    pasted = analysis(inci=inci(92))
    assert pasted["category"] == "sunscreen" and pasted["category_guessed"]
    assert {i["category"] for i in pasted["analogs"]["items"]} == {"sunscreen"}


def test_water_and_auxiliary_overlap_is_not_an_analog(ids):
    pasted = analysis(inci="Aqua, Glycerin, Butylene Glycol, Carbomer, Phenoxyethanol, Ethylhexylglycerin, "
                           "Disodium EDTA", category="serum")
    assert not pasted["analogs"]["items"] and "вспомогательных веществ" in pasted["analogs"]["reason"]


def test_different_category_is_not_compared(ids):
    serum_as_cleanser = analysis(inci=inci(13), category="cleanser")
    assert {i["category"] for i in serum_as_cleanser["analogs"]["items"]} <= {"cleanser"}


def test_analysis_has_no_categorical_claims(ids):
    for ref in (13, 92, 11, 4):
        r = analysis(product_id=ids[ref], profile_id=STRICT)
        text = json.dumps(r, ensure_ascii=False).lower()
        for banned in ("гарантир", "комедогенность: низкая", "безопасно для", "не вызовет", "подходит всем"):
            assert banned not in text, (ref, banned)
        assert any("не означает доказанную безопасность" in x for x in r["limits"])
        assert all(t["count"] == len(t["components"]) for t in r["map"])


def test_acid_frequency_is_not_assigned_by_presence(ids):
    r = analysis(product_id=ids[161])
    acids = [c for t in r["map"] if t["key"] == "actives" for c in t["components"] if "Acid" in c["name"]]
    assert acids and all("инструкция производителя" in c["role"] for c in acids)
    assert "раз в неделю" not in json.dumps(r["map"], ensure_ascii=False)


def test_labelled_pairs_quality():
    """Пороги проверены на 140 размеченных парах реальных формул (py -m evals.analogs)."""
    result = labelled.quality(labelled.scored(), labelled.similar.close_enough)
    assert result["precision"] >= 0.9 and result["recall"] >= 0.9, result
