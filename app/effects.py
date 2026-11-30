"""Функции ингредиентов из справочника CosIng -> простые русские фразы.

Зачем: если модели не дать готовых формулировок, она может «вспоминать» эффекты из головы
(«снижает раздражение», «подходит всем типам кожи»). Теперь про эффекты разрешено говорить
только то, что здесь есть. Это функции по справочнику, а не доказанная эффективность."""

# ключ (нижний регистр, как в CosIng) -> фраза
FUNCTIONS_RU = {
    "humectant": "удерживает влагу в коже",
    "moisturising": "увлажняет",
    "moisturizing": "увлажняет",
    "skin conditioning": "улучшает состояние кожи (кондиционирует)",
    "emollient": "смягчает кожу",
    "antioxidant": "антиоксидант",
    "soothing": "успокаивает кожу",
    "skin protecting": "защищает кожу",
    "smoothing": "разглаживает поверхность кожи",
    "astringent": "стягивающее действие",
    "keratolytic": "отшелушивает",
    "exfoliating": "отшелушивает",
    "antimicrobial": "антимикробное действие",
    "preservative": "консервант (защищает средство от порчи)",
    "solvent": "растворитель",
    "emulsifying": "эмульгатор (смешивает воду и масло)",
    "viscosity controlling": "регулирует густоту",
    "chelating": "вспомогательный стабилизатор состава",
    "buffering": "регулирует кислотность средства",
    "perfuming": "отдушка",
    "fragrance": "отдушка",
    "masking": "маскирует запах",
    "surfactant": "очищающее поверхностно-активное вещество",
    "uv filter": "защищает от УФ-излучения",
    "uv absorber": "поглощает УФ-излучение",
    "bleaching": "осветляющее действие",
    "tonic": "тонизирует",
    "colorant": "краситель",
    "moisturizer/humectant": "увлажняет и удерживает влагу",
    "skin brightening": "выравнивает тон",
    "exfoliant": "отшелушивает",
    "sunscreen": "защищает от УФ-излучения",
    "skin identical ingredient": "компонент, свойственный коже",
    "anti acne": "действует при высыпаниях",
}


def functions_ru(functions: list[str] | None) -> list[str]:
    """Только то, что умеем перевести; остальное молча опускаем (лучше промолчать, чем выдумать)."""
    out: list[str] = []
    for f in functions or []:
        key = f.strip().lower()
        phrase = FUNCTIONS_RU.get(key)
        if phrase is None:  # «surfactant - cleansing» и подобные составные
            phrase = next((v for k, v in FUNCTIONS_RU.items() if key.startswith(k)), None)
        if phrase and phrase not in out:
            out.append(phrase)
    return out
