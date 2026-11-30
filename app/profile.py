"""Профиль клиента: то, что должно действовать во всех следующих подборах."""
from pydantic import BaseModel, Field

from app.search import Concern, Group, SkinType


class Profile(BaseModel):
    skin_types: list[SkinType] = Field(default_factory=list)
    avoid_ingredients: list[str] = Field(default_factory=list)
    avoid_groups: list[Group] = Field(default_factory=list)
    max_price: float | None = None
    concerns: list[Concern] = Field(default_factory=list)
    sensitivity: int | None = Field(None, ge=1, le=3)   # 1 низкая … 3 высокая
    onboarded: bool = False                             # опрос при первом входе пройден или пропущен

    def filters(self) -> dict:
        """То, что действует в подборе чата (профиль кожи для разделов ухода — в app/care.py)."""
        return self.model_dump(include={"skin_types", "avoid_ingredients", "avoid_groups", "max_price"})


def load(conn, profile_id: str) -> Profile:
    with conn.cursor() as cur:
        cur.execute("SELECT skin_types, avoid_ingredients, avoid_groups, max_price, concerns, sensitivity, onboarded "
                    "FROM user_profiles WHERE profile_id = %s", (profile_id,))
        row = cur.fetchone()
    if row is None:
        return Profile()
    skin, ingredients, groups, price, concerns, sensitivity, onboarded = row
    return Profile(skin_types=skin, avoid_ingredients=ingredients, avoid_groups=groups,
                   max_price=float(price) if price is not None else None, concerns=concerns,
                   sensitivity=sensitivity, onboarded=onboarded)


def save(conn, profile_id: str, profile: Profile) -> None:
    """Без commit: транзакцией управляет вызывающий."""
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO user_profiles
                   (profile_id, skin_types, avoid_ingredients, avoid_groups, max_price, concerns, sensitivity, onboarded)
               VALUES (%(id)s, %(skin_types)s, %(avoid_ingredients)s, %(avoid_groups)s, %(max_price)s,
                       %(concerns)s, %(sensitivity)s, %(onboarded)s)
               ON CONFLICT (profile_id) DO UPDATE SET
                   skin_types = EXCLUDED.skin_types,
                   avoid_ingredients = EXCLUDED.avoid_ingredients,
                   avoid_groups = EXCLUDED.avoid_groups,
                   max_price = EXCLUDED.max_price,
                   concerns = EXCLUDED.concerns,
                   sensitivity = EXCLUDED.sensitivity,
                   onboarded = EXCLUDED.onboarded,
                   updated_at = now()""",
            {"id": profile_id, **profile.model_dump()})


def ensure(conn, profile_id: str) -> None:
    """Строка профиля нужна раньше опроса: к ней привязаны косметичка и дневник."""
    with conn.cursor() as cur:
        cur.execute("INSERT INTO user_profiles (profile_id) VALUES (%s) ON CONFLICT DO NOTHING", (profile_id,))


def delete(conn, profile_id: str) -> None:
    """Вместе с профилем удаляются косметичка, дневник и программы (ON DELETE CASCADE)."""
    with conn.cursor() as cur:
        cur.execute("DELETE FROM user_profiles WHERE profile_id = %s", (profile_id,))
