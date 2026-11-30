"""Оценка поиска аналогов на размеченных парах реальных формул.

    py -m evals.analogs            точность и полнота при текущих порогах и сетка порогов
Каталог: tests/data/real_catalog.json (снимок реальной базы), разметка: tests/data/analog_labels.json.
Не нужна ни база, ни модель: формулы строятся прямо из снимка.
"""
import json
from pathlib import Path

from app import similar

DATA = Path(__file__).resolve().parent.parent / "tests" / "data"


def load():
    catalog = {p["ref"]: p for p in json.loads((DATA / "real_catalog.json").read_text(encoding="utf-8"))["products"]}
    labels = json.loads((DATA / "analog_labels.json").read_text(encoding="utf-8"))["pairs"]
    return catalog, labels


def formula_of(p: dict) -> similar.Formula:
    return similar.formula(p["name"], p["category"],
                           [(i["position"], i["inci_name"], i["display_name"]) for i in p["ingredients"]])


def scored(compare=similar.compare, build=formula_of):
    catalog, labels = load()
    return [(compare(build(catalog[x["source"]]), build(catalog[x["candidate"]])), x["analog"]) for x in labels]


def quality(rows, accept) -> dict:
    tp = sum(1 for m, y in rows if y and accept(m))
    fp = sum(1 for m, y in rows if not y and accept(m))
    fn = sum(1 for m, y in rows if y and not accept(m))
    precision = tp / (tp + fp) if tp + fp else 1.0
    recall = tp / (tp + fn) if tp + fn else 1.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return {"precision": round(precision, 3), "recall": round(recall, 3), "f1": round(f1, 3), "fp": fp, "fn": fn}


def main() -> None:
    rows = scored()
    print(f"Пар: {len(rows)}, аналогов по разметке: {sum(y for _, y in rows)}")
    print("Текущие правила:", quality(rows, similar.close_enough))
    for kind in ("actives", "base"):
        part = [(m, y) for m, y in rows if m["based_on"] == kind]
        print(f"Оригинал {'с активами' if kind == 'actives' else 'без активов'}: {len(part)} пар")
        for t in (0.12, 0.2, 0.25, 0.3, 0.35, 0.4, 0.45):
            q = quality(part, lambda m, t=t: m["same_formula"] or (m["score"] >= t and m["main_active"]
                                                                    and (m["parts"]["actives"] > 0 or m["parts"]["care"] >= .3)))
            print(f"  порог {t:.2f}: {q}")


if __name__ == "__main__":
    main()
