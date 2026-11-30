from urllib.parse import urlparse

CATEGORIES = {"cleanser", "toner", "serum", "moisturizer", "sunscreen", "mask", "other"}


def validate_product(product: dict) -> list[str]:
    errors = []
    if not product.get("brand", "").strip():
        errors.append("Не указан бренд")
    if not product.get("name", "").strip():
        errors.append("Не указано название продукта")
    parsed = urlparse(product.get("source_url", ""))
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        errors.append("Некорректный URL источника")
    if product.get("category") not in (None, *CATEGORIES):
        errors.append(f"Неизвестная категория: {product.get('category')}")

    ingredients = product.get("ingredients", [])
    if not ingredients:
        errors.append("Состав пуст")
    for pos, ing in enumerate(ingredients, start=1):
        if ing.get("position") != pos:
            errors.append(f"Неправильная позиция: {pos}")
        for field in ("display_name", "inci_name"):
            value = (ing.get(field) or "").strip()
            if not value:
                errors.append(f"Ингредиент {pos}: пустое поле {field}")
            if "[more]" in value or "[less]" in value:
                errors.append(f"Ингредиент {pos}: элемент интерфейса в тексте")
            # Склеенные ингредиенты вида "NIACINAMIDE. GLUCONOLACTONE"
            if ". " in value and "F.I.L" not in value:
                errors.append(f"Ингредиент {pos}: похоже на два ингредиента в одном: {value!r}")
    return errors
