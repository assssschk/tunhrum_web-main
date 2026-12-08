import ast
import hmac
import json
import os
import re
import secrets
import sqlite3
from pathlib import Path
from datetime import datetime, date, timedelta
from functools import lru_cache, wraps
from difflib import SequenceMatcher

from flask import (
    Flask, render_template, request, redirect,
    url_for, session, flash, g, abort
)
from werkzeug.security import generate_password_hash, check_password_hash

BASE_DIR = Path(__file__).resolve().parent
DATABASE = Path(os.environ.get("DATABASE_PATH", BASE_DIR / "instance" / "tunhrum.db"))
LEGACY_PRODUCTS = BASE_DIR / "products.json"

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024


def get_db():
    if "db" not in g:
        DATABASE.parent.mkdir(parents=True, exist_ok=True)
        g.db = sqlite3.connect(DATABASE)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(error=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()



def init_db():
    db = get_db()
    db.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT NOT NULL UNIQUE COLLATE NOCASE,
            password_hash TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS migrations (
            name TEXT PRIMARY KEY,
            completed_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            nazvanie TEXT NOT NULL,
            kategoria TEXT,
            kolichestvo REAL NOT NULL DEFAULT 1,
            meraizmerenia TEXT,
            data_izgot TEXT,
            srok_godn TEXT,
            storage TEXT NOT NULL,
            data_dobavl TEXT,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS categories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            name TEXT NOT NULL,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS shopping_list (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            quantity REAL DEFAULT 1,
            unit TEXT DEFAULT '',
            is_done INTEGER DEFAULT 0,
            FOREIGN KEY (user_id) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS recipes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            description TEXT DEFAULT '',
            FOREIGN KEY (user_id) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS recipe_ingredients (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            recipe_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            quantity REAL DEFAULT 1,
            unit TEXT DEFAULT '',
            FOREIGN KEY (recipe_id) REFERENCES recipes(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS saved_recipes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            recipe_id INTEGER NOT NULL,
            UNIQUE(user_id, recipe_id),
            FOREIGN KEY (user_id) REFERENCES users(id),
            FOREIGN KEY (recipe_id) REFERENCES recipes(id)
        );
        CREATE TABLE IF NOT EXISTS recipe_tags (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            name TEXT NOT NULL COLLATE NOCASE,
            UNIQUE(user_id, name),
            FOREIGN KEY (user_id) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS recipe_tag_links (
            recipe_id INTEGER NOT NULL,
            tag_id INTEGER NOT NULL,
            PRIMARY KEY (recipe_id, tag_id),
            FOREIGN KEY (recipe_id) REFERENCES recipes(id) ON DELETE CASCADE,
            FOREIGN KEY (tag_id) REFERENCES recipe_tags(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS meal_plan (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            recipe_source TEXT NOT NULL,
            recipe_id INTEGER NOT NULL,
            recipe_title TEXT NOT NULL,
            planned_for TEXT NOT NULL,
            meal_type TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(user_id, recipe_source, recipe_id, planned_for, meal_type),
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_meal_plan_user_date
            ON meal_plan(user_id, planned_for);
    """)

    columns = [
        row["name"]
        for row in db.execute("PRAGMA table_info(recipes)").fetchall()
    ]

    if "user_id" not in columns:
        db.execute("ALTER TABLE recipes ADD COLUMN user_id INTEGER")
    if "name" not in columns:
        db.execute("ALTER TABLE recipes ADD COLUMN name TEXT NOT NULL DEFAULT ''")
    if "description" not in columns:
        db.execute("ALTER TABLE recipes ADD COLUMN description TEXT DEFAULT ''")
    if "title" in columns:
        db.execute("""
            UPDATE recipes
            SET name = title
            WHERE title IS NOT NULL AND (name IS NULL OR name = '')
        """)

    columns = [
        row["name"]
        for row in db.execute("PRAGMA table_info(recipes)").fetchall()
    ]

    if "is_public" not in columns:
        db.execute("""
            ALTER TABLE recipes
            ADD COLUMN is_public INTEGER NOT NULL DEFAULT 0
        """)
    if "category" not in columns:
        db.execute("""
            ALTER TABLE recipes
            ADD COLUMN category TEXT DEFAULT 'Другое'
        """)
    if "shelf_life_days" not in columns:
        db.execute("""
            ALTER TABLE recipes
            ADD COLUMN shelf_life_days INTEGER NOT NULL DEFAULT 3
        """)

    ingredient_columns = [row["name"] for row in db.execute("PRAGMA table_info(recipe_ingredients)").fetchall()]
    if "substitute" not in ingredient_columns:
        db.execute("ALTER TABLE recipe_ingredients ADD COLUMN substitute TEXT DEFAULT ''")

    shopping_columns = [
        row["name"]
        for row in db.execute("PRAGMA table_info(shopping_list)").fetchall()
    ]
    if "transferred_to_fridge" not in shopping_columns:
        db.execute("""
            ALTER TABLE shopping_list
            ADD COLUMN transferred_to_fridge INTEGER NOT NULL DEFAULT 0
        """)
    if "fridge_product_id" not in shopping_columns:
        db.execute("""
            ALTER TABLE shopping_list
            ADD COLUMN fridge_product_id INTEGER
        """)
    db.commit()


    # Однократный перенос старых продуктов из products.json.
    migrated = db.execute(
        "SELECT 1 FROM migrations WHERE name = ?",
        ("products_json_import",)
    ).fetchone()

    if migrated is None and LEGACY_PRODUCTS.exists():
        try:
            with open(LEGACY_PRODUCTS, "r", encoding="utf-8") as file:
                old_products = json.load(file)
        except (json.JSONDecodeError, OSError):
            old_products = []

        for product in old_products:
            db.execute("""
                INSERT INTO products
                (user_id, nazvanie, kategoria, kolichestvo, meraizmerenia,
                 data_izgot, srok_godn, storage, data_dobavl)
                VALUES (NULL, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                product.get("nazvanie", "Без названия"),
                product.get("kategoria", ""),
                product.get("kolichestvo", 1),
                product.get("meraizmerenia", ""),
                product.get("data_izgot", ""),
                product.get("srok_godn", ""),
                product.get("storage", "Холодильник"),
                product.get("data_dobavl", date.today().isoformat())
            ))
        db.execute(
            "INSERT INTO migrations (name, completed_at) VALUES (?, ?)",
            ("products_json_import", datetime.now().isoformat())
        )
        db.commit()


def login_required(view):
    @wraps(view)
    def wrapped_view(*args, **kwargs):
        if session.get("user_id") is None:
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapped_view


def get_csrf_token():
    token = session.get("csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["csrf_token"] = token
    return token


@app.context_processor
def inject_csrf_token():
    return {"csrf_token": get_csrf_token}


@app.before_request
def validate_csrf():
    if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
        return None
    supplied_token = request.form.get("csrf_token", "")
    session_token = session.get("csrf_token", "")
    if not session_token or not supplied_token or not hmac.compare_digest(supplied_token, session_token):
        abort(403)


def days_left(srok_godn):
    if not srok_godn:
        return None
    try:
        expiry_date = datetime.strptime(srok_godn, "%Y-%m-%d").date()
        return (expiry_date - date.today()).days
    except ValueError:
        return None


def normalize_match_text(value):
    """Нормализация названия продукта или единицы измерения для сравнения."""
    return " ".join((value or "").casefold().replace("ё", "е").split())


def get_unit_info(unit):
    """Возвращает тип единицы и коэффициент перевода в базовую единицу."""
    unit = normalize_match_text(unit).rstrip(".")
    units = {
        "кг": ("масса", 1000),
        "kg": ("масса", 1000),
        "килограмм": ("масса", 1000),
        "килограмма": ("масса", 1000),
        "килограммов": ("масса", 1000),
        "г": ("масса", 1),
        "гр": ("масса", 1),
        "g": ("масса", 1),
        "gram": ("масса", 1),
        "grams": ("масса", 1),
        "gramm": ("масса", 1),
        "грамм": ("масса", 1),
        "грамма": ("масса", 1),
        "граммов": ("масса", 1),
        "л": ("объем", 1000),
        "l": ("объем", 1000),
        "litrs": ("объем", 1000),
        "liter": ("объем", 1000),
        "liters": ("объем", 1000),
        "литр": ("объем", 1000),
        "литра": ("объем", 1000),
        "литров": ("объем", 1000),
        "мл": ("объем", 1),
        "ml": ("объем", 1),
        "миллилитр": ("объем", 1),
        "миллилитра": ("объем", 1),
        "миллилитров": ("объем", 1),
        "шт": ("штуки", 1),
        "parts": ("штуки", 1),
        "pcs": ("штуки", 1),
        "piece": ("штуки", 1),
        "pieces": ("штуки", 1),
        "штука": ("штуки", 1),
        "штуки": ("штуки", 1),
        "штук": ("штуки", 1),
    }
    return units.get(unit, ("ед:" + unit, 1))


def fuzzy_name_match(left, right):
    left = normalize_match_text(left)
    right = normalize_match_text(right)
    if not left or not right:
        return False
    if left in right or right in left:
        return True
    return SequenceMatcher(None, left, right).ratio() >= 0.82


def parse_imported_recipe_text(value):
    if not value:
        return []

    text = str(value).strip()
    quoted_items = re.findall(
        r"""(['"])((?:\\.|(?!\1).)*)\1""",
        text,
        re.DOTALL
    )
    if quoted_items:
        return [
            item.replace("\\'", "'").replace('\\"', '"').strip()
            for _, item in quoted_items
            if item.strip()
        ]

    try:
        parsed = ast.literal_eval(text)
    except (SyntaxError, ValueError):
        parsed = None

    if isinstance(parsed, (list, tuple)):
        return [str(item).strip() for item in parsed if str(item).strip()]
    if isinstance(parsed, str):
        text = parsed

    return [
        item.strip().strip("[]'\" ")
        for item in re.split(r"[\n,]+", text)
        if item.strip().strip("[]'\" ")
    ]


_RECIPE_NUMBER = r"(?:\d+\s*/\s*\d+|\d+(?:[.,]\d+)?)"
_RECIPE_AMOUNT = re.compile(
    rf"^\s*(?P<low>{_RECIPE_NUMBER})(?:\s*[-–]\s*(?P<high>{_RECIPE_NUMBER}))?\s*(?P<unit>.*?)\s*$",
    re.IGNORECASE
)
_RECIPE_PREFIX_AMOUNT = re.compile(
    rf"^\s*(?P<low>{_RECIPE_NUMBER})(?:\s*[-–]\s*(?P<high>{_RECIPE_NUMBER}))?\s*"
    r"(?P<unit>кг\.?|килограмм(?:а|ов)?|г\.?|гр\.?|грамм(?:а|ов)?|мл\.?|л\.?|"
    r"литр(?:а|ов)?|шт\.?|штук(?:а|и)?|ст\.\s*(?:ложк[аи]|л)\.?|ч\.\s*л\.?|"
    r"стакан(?:а|ов)?|зубчик(?:а|ов)?|пучок|щепотк[аи])\s*(?P<name>.+)$",
    re.IGNORECASE
)
_INGREDIENT_OPTIONAL = re.compile(
    r"\b(?:по вкусу|по желанию|для подачи|для украшения|для посыпки)\b",
    re.IGNORECASE
)
_RECIPE_TIME_COMPONENT = re.compile(
    r"(?P<value>\d+)\s*(?P<unit>час(?:а|ов)?|ч\.?|мин(?:\.|ут(?:а|ы|у)?\.?)?)",
    re.IGNORECASE
)
_INGREDIENT_MODIFIERS = {
    "свежий", "свежая", "свежее", "свежие", "свежего", "свежую",
    "молотый", "молотая", "молотое", "молотые", "молотого",
    "сушеный", "сушеная", "сушеное", "сушеные", "сушеного",
    "нарезанный", "нарезанная", "нарезанное",
    "измельченный", "измельченная", "измельченное",
    "очищенный", "очищенная", "очищенное", "тертый", "тертая",
    "тертое", "репчатый", "репчатая", "репчатое", "кисло", "сладкий",
    "сладкая", "сладкое", "сладкие",
}
_RUSSIAN_INFLECTIONS = (
    "иями", "ями", "ами", "иях", "ях", "ах", "ого", "его", "ому", "ему",
    "ыми", "ими", "ую", "юю", "ая", "яя", "ое", "ее", "ые", "ие",
    "ый", "ий", "ой", "ых", "их", "ым", "им", "ом", "ем", "ам", "ям",
    "ов", "ев", "ей", "ью", "ию", "а", "я", "ы", "и", "у", "ю", "е", "о",
)


def parse_recipe_ingredient(line):
    text = (
        str(line or "")
        .replace("\u00a0", " ")
        .replace(r"\xa0", " ")
        .strip()
    )
    text = re.sub(r"^\s*(?:[•*]+\s*|\d+[.)]\s*)", "", text)
    if not text or text in {"*", "-", "—"} or (text.startswith("для ") and text.endswith(":")):
        return None

    optional = bool(_INGREDIENT_OPTIONAL.search(text))
    raw = text
    optional_match = _INGREDIENT_OPTIONAL.search(text)
    if optional_match:
        text = text[:optional_match.start()].rstrip(" \t-–—:;,.")
    prefix_match = _RECIPE_PREFIX_AMOUNT.match(text)
    if prefix_match:
        low = prefix_match.group("low")
        high = prefix_match.group("high")
        name = prefix_match.group("name")
        unit = prefix_match.group("unit")
    else:
        separator = re.match(r"^(?P<name>.+)\s*[-–—]\s*(?P<amount>.+)$", text)
        amount_match = None
        if separator:
            name = separator.group("name")
            amount_text = re.split(r"\s*\+\s*для\s+", separator.group("amount"), maxsplit=1, flags=re.IGNORECASE)[0]
            amount_match = _RECIPE_AMOUNT.match(amount_text)
        else:
            name = text

        if amount_match:
            low = amount_match.group("low")
            high = amount_match.group("high")
            unit = amount_match.group("unit")
        else:
            low = high = None
            unit = ""

    if not re.search(r"[A-Za-zА-Яа-яЁё]", name):
        return None

    def number_value(value):
        if not value:
            return None
        normalized = value.replace(",", ".").replace(" ", "")
        try:
            if "/" in normalized:
                numerator, denominator = normalized.split("/", 1)
                return float(numerator) / float(denominator)
            return float(normalized)
        except (ValueError, ZeroDivisionError):
            return None

    quantity = number_value(high or low)
    unit = re.split(r"\s*\(", unit, maxsplit=1)[0].strip().rstrip(".")
    return {
        "name": name.strip(" \t:;,."),
        "quantity": quantity,
        "unit": unit,
        "optional": optional,
        "raw": raw,
    }


@lru_cache(maxsize=8192)
def normalize_ingredient_name(value):
    text = normalize_match_text(value)
    text = re.sub(r"\d+(?:[.,]\d+)?\s*%", " ", text)
    words = re.findall(r"[a-zа-яё]+", text)
    normalized_words = []
    for word in words:
        if word in _INGREDIENT_MODIFIERS:
            continue
        if re.fullmatch(r"[а-яё]+", word) and len(word) >= 4:
            for ending in _RUSSIAN_INFLECTIONS:
                if word.endswith(ending) and len(word) - len(ending) >= 3:
                    word = word[:-len(ending)]
                    break
        normalized_words.append(word.rstrip("ьъ"))

    if not normalized_words:
        return ""
    words_set = set(normalized_words)
    if "куриц" in words_set or (
        "курин" in words_set and words_set.intersection({"фил", "грудк", "мяс"})
    ):
        return "курица"
    if len(words_set) == 1:
        word = next(iter(words_set))
        return {
            "картошк": "картофель",
            "картофел": "картофель",
            "помидор": "томат",
            "томат": "томат",
            "луковиц": "лук",
            "лук": "лук",
            "яйц": "яйцо",
            "яйца": "яйцо",
            "грибы": "гриб",
            "шампиньон": "гриб",
            "гриб": "гриб",
        }.get(word, word)
    return " ".join(sorted(words_set))


def recipe_names_match(left, right):
    left_name = normalize_ingredient_name(left)
    return bool(left_name and left_name == normalize_ingredient_name(right))


def infer_recipe_category(title, source_category=None):
    if source_category and source_category.strip() and source_category.strip() != "Другое":
        return source_category.strip()

    title = normalize_match_text(title)
    rules = (
        ("Супы", ("суп", "борщ", "щи", "уха", "солянка", "рассольник")),
        ("Салаты", ("салат", "винегрет")),
        ("Завтрак", ("завтрак", "омлет", "яичниц", "каш", "сырник", "блин", "олад")),
        ("Десерты", ("десерт", "торт", "пирожн", "пудинг", "морожен", "конфет", "кекс")),
        ("Выпечка", ("пирог", "пирож", "булоч", "печенье", "штрудель", "запеканк", "пицца", "хлеб")),
    )
    for category, keywords in rules:
        if any(keyword in title for keyword in keywords):
            return category
    return "Основные блюда"


def extract_explicit_recipe_time(instructions):
    text = normalize_match_text(instructions)
    for marker in ("время приготовления", "общее время"):
        start = text.find(marker)
        if start < 0:
            continue
        tail = text[start + len(marker):]
        first = _RECIPE_TIME_COMPONENT.search(tail)
        if not first:
            continue
        value = int(first.group("value"))
        unit = first.group("unit")
        if "час" in unit or unit.startswith("ч"):
            total_minutes = value * 60
            second = _RECIPE_TIME_COMPONENT.match(tail[first.end():].lstrip())
            if second and "мин" in second.group("unit"):
                total_minutes += int(second.group("value"))
            return total_minutes
        if "мин" in unit:
            return value
    return None


def compare_recipe_ingredients(ingredients, products):
    required_groups = {}
    available_items = []
    missing_items = []
    uncertain_items = []
    optional_items = [ingredient for ingredient in ingredients if ingredient["optional"]]
    present_count = 0
    verified_count = 0
    expiring_matches = 0
    for ingredient in ingredients:
        if ingredient["optional"]:
            continue
        dimension, factor = get_unit_info(ingredient["unit"])
        key = (normalize_ingredient_name(ingredient["name"]), dimension)
        group = required_groups.setdefault(key, {
            **ingredient,
            "quantity_base": 0.0,
            "quantity_unknown": False,
            "factor": factor,
        })
        try:
            quantity = float(ingredient["quantity"])
        except (TypeError, ValueError):
            quantity = None
        if quantity is None:
            group["quantity_unknown"] = True
        else:
            group["quantity_base"] += quantity * factor

    required = []
    for group in required_groups.values():
        group["quantity"] = (
            None
            if group["quantity_unknown"]
            else group["quantity_base"] / group["factor"]
        )
        required.append(group)

    products_by_name = {}
    for product in products:
        normalized_name = normalize_ingredient_name(product["name"])
        if normalized_name:
            products_by_name.setdefault(normalized_name, []).append(product)

    for ingredient in required:
        normalized_name = normalize_ingredient_name(ingredient["name"])
        matches = products_by_name.get(normalized_name, [])
        if not matches:
            missing_items.append({**ingredient, "available": 0, "shortage": ingredient["quantity"]})
            continue

        present_count += 1
        if any(
            product.get("days_left") is not None
            and 0 <= product["days_left"] <= 7
            for product in matches
        ):
            expiring_matches += 1

        required_quantity = ingredient["quantity"]
        dimension, recipe_factor = get_unit_info(ingredient["unit"])
        if required_quantity is None:
            uncertain_items.append({**ingredient, "reason": "quantity_unknown"})
            continue

        compatible_quantity = 0.0
        has_unknown_quantity = False
        for product in matches:
            if product.get("quantity") is None:
                has_unknown_quantity = True
                continue
            product_dimension, product_factor = get_unit_info(product.get("unit", ""))
            if product_dimension != dimension:
                continue
            compatible_quantity += float(product["quantity"]) * product_factor

        needed_base = required_quantity * recipe_factor
        if dimension.startswith("ед:"):
            uncertain_items.append({**ingredient, "reason": "unit_unknown"})
        elif compatible_quantity >= needed_base:
            available_items.append({**ingredient, "available": required_quantity, "shortage": 0})
            verified_count += 1
        elif compatible_quantity > 0:
            available_amount = round(compatible_quantity / recipe_factor, 3)
            shortage = round((needed_base - compatible_quantity) / recipe_factor, 3)
            missing_items.append({
                **ingredient,
                "available": available_amount,
                "shortage": shortage,
                "reason": "insufficient",
            })
        elif has_unknown_quantity:
            uncertain_items.append({**ingredient, "reason": "quantity_unknown"})
        else:
            missing_items.append({
                **ingredient,
                "available": 0,
                "shortage": required_quantity,
                "reason": "unit_mismatch",
            })

    total = len(required)
    match_percent = round(present_count / total * 100) if total else 0
    verified_percent = round(verified_count / total * 100) if total else 0
    can_cook_now = total > 0 and not missing_items and not uncertain_items
    return {
        "available_items": available_items,
        "missing_items": missing_items,
        "uncertain_items": uncertain_items,
        "optional_items": optional_items,
        "present_count": present_count,
        "verified_count": verified_count,
        "total_count": total,
        "match_percent": match_percent,
        "verified_percent": verified_percent,
        "expiring_matches": expiring_matches,
        "can_cook_now": can_cook_now,
    }


def build_imported_recipe(row, source):
    instructions = parse_imported_recipe_text(row["instructions"])
    title = row["title"] or "Без названия"
    category = row["category"] if "category" in row.keys() else None
    ingredients = [
        ingredient
        for line in parse_imported_recipe_text(row["ingredients"])
        if (ingredient := parse_recipe_ingredient(line))
    ]
    return {
        "id": row["id"],
        "source": source,
        "title": title,
        "description": "",
        "category": infer_recipe_category(title, category),
        "ingredient_data": ingredients,
        "instructions": instructions,
        "time_minutes": extract_explicit_recipe_time(" ".join(instructions)),
    }


def load_recipe_candidates(db, user_id):
    candidates = []
    recipe_columns = {
        row["name"] for row in db.execute("PRAGMA table_info(recipes)").fetchall()
    }

    if {"title", "ingredients", "instructions"}.issubset(recipe_columns):
        imported_rows = db.execute("""
            SELECT *
            FROM recipes
            WHERE title IS NOT NULL AND trim(title) != ''
            ORDER BY id
        """).fetchall()
        candidates.extend(build_imported_recipe(row, "recipes") for row in imported_rows)

    imported_table = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        ("imported_recipes",)
    ).fetchone()
    if imported_table:
        imported_rows = db.execute("""
            SELECT *
            FROM imported_recipes
            WHERE title IS NOT NULL AND trim(title) != ''
            ORDER BY id
        """).fetchall()
        candidates.extend(
            build_imported_recipe(row, "imported_recipes")
            for row in imported_rows
        )

    managed_rows = db.execute("""
        SELECT *
        FROM recipes
        WHERE (user_id = ? OR is_public = 1)
        ORDER BY id
    """, (user_id,)).fetchall()
    managed_rows = [
        row for row in managed_rows
        if not ({"title"} <= recipe_columns and row["title"])
    ]
    if managed_rows:
        recipe_ids = [row["id"] for row in managed_rows]
        placeholders = ",".join("?" for _ in recipe_ids)
        ingredient_rows = db.execute(f"""
            SELECT recipe_id, name, quantity, unit
            FROM recipe_ingredients
            WHERE recipe_id IN ({placeholders})
            ORDER BY id
        """, recipe_ids).fetchall()
        ingredients_by_recipe = {}
        for row in ingredient_rows:
            ingredients_by_recipe.setdefault(row["recipe_id"], []).append({
                "name": row["name"],
                "quantity": row["quantity"],
                "unit": row["unit"] or "",
                "optional": False,
                "raw": row["name"],
            })

        for row in managed_rows:
            title = row["name"] or "Без названия"
            candidates.append({
                "id": row["id"],
                "source": "recipes",
                "title": title,
                "description": row["description"] or "",
                "category": infer_recipe_category(title, row["category"]),
                "ingredient_data": ingredients_by_recipe.get(row["id"], []),
                "instructions": [],
                "time_minutes": None,
            })

    return candidates


def load_recipe_inventory(db, user_id):
    products = db.execute("""
        SELECT id, nazvanie, kolichestvo, meraizmerenia, srok_godn, storage
        FROM products
        WHERE user_id = ?
        ORDER BY nazvanie
    """, (user_id,)).fetchall()
    inventory = []
    for row in products:
        product = dict(row)
        product["name"] = product.pop("nazvanie")
        try:
            product["quantity"] = float(product.pop("kolichestvo"))
        except (TypeError, ValueError):
            product.pop("kolichestvo", None)
            product["quantity"] = None
        product["unit"] = product.pop("meraizmerenia") or ""
        product["days_left"] = days_left(product["srok_godn"])
        product["selectable"] = (
            (product["days_left"] is None or product["days_left"] >= 0)
            and (product["quantity"] is None or product["quantity"] > 0)
        )
        inventory.append(product)
    return inventory


def get_selected_recipe_products(inventory, product_ids, manual_names):
    selected_ids = set()
    for value in product_ids:
        try:
            selected_ids.add(int(value))
        except (TypeError, ValueError):
            continue

    products = [
        {
            "id": product["id"],
            "name": product["name"],
            "quantity": product["quantity"],
            "unit": product["unit"],
            "days_left": product["days_left"],
        }
        for product in inventory
        if product["selectable"] and product["id"] in selected_ids
    ]
    seen_names = {normalize_ingredient_name(product["name"]) for product in products}
    for name in manual_names:
        normalized_name = normalize_ingredient_name(name)
        if normalized_name and normalized_name not in seen_names:
            products.append({
                "id": None,
                "name": name,
                "quantity": None,
                "unit": "",
                "days_left": None,
            })
            seen_names.add(normalized_name)
    return products


def parse_manual_ingredient_names(values):
    names = []
    seen_names = set()
    for value in values:
        for name in re.split(r"[,;\n]+", value or ""):
            name = name.strip()[:100]
            normalized_name = normalize_ingredient_name(name)
            if normalized_name and normalized_name not in seen_names:
                names.append(name)
                seen_names.add(normalized_name)
    return names[:30]


def get_recipe_by_source(db, user_id, source, recipe_id):
    if source == "imported_recipes":
        table_exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            ("imported_recipes",)
        ).fetchone()
        if not table_exists:
            return None
        row = db.execute(
            "SELECT * FROM imported_recipes WHERE id = ?",
            (recipe_id,)
        ).fetchone()
        return build_imported_recipe(row, source) if row else None

    if source != "recipes":
        return None

    columns = {
        row["name"] for row in db.execute("PRAGMA table_info(recipes)").fetchall()
    }
    row = db.execute(
        "SELECT * FROM recipes WHERE id = ?",
        (recipe_id,)
    ).fetchone()
    if not row:
        return None

    if {"title", "ingredients", "instructions"}.issubset(columns) and row["title"]:
        return build_imported_recipe(row, source)

    if row["user_id"] != user_id and not row["is_public"]:
        return None

    ingredient_rows = db.execute("""
        SELECT name, quantity, unit
        FROM recipe_ingredients
        WHERE recipe_id = ?
        ORDER BY id
    """, (recipe_id,)).fetchall()
    ingredients = [{
        "name": ingredient["name"],
        "quantity": ingredient["quantity"],
        "unit": ingredient["unit"] or "",
        "optional": False,
        "raw": ingredient["name"],
    } for ingredient in ingredient_rows]
    title = row["name"] or "Без названия"
    return {
        "id": row["id"],
        "source": source,
        "title": title,
        "description": row["description"] or "",
        "category": infer_recipe_category(title, row["category"]),
        "ingredient_data": ingredients,
        "instructions": [],
        "time_minutes": None,
    }


def rank_recipe_candidates(candidates, products):
    ranked = []
    for recipe in candidates:
        comparison = compare_recipe_ingredients(recipe["ingredient_data"], products)
        if not comparison["total_count"] or not comparison["present_count"]:
            continue
        ranked_recipe = {**recipe, **comparison}
        ranked_recipe["match_count"] = comparison["present_count"]
        ranked_recipe["missing_ingredients"] = comparison["missing_items"]
        ranked.append(ranked_recipe)
    ranked.sort(key=lambda recipe: recipe["title"].casefold())
    ranked.sort(
        key=lambda recipe: (
            recipe["can_cook_now"],
            recipe["match_percent"],
            recipe["verified_percent"],
            recipe["expiring_matches"],
            -len(recipe["missing_items"]),
        ),
        reverse=True,
    )
    return ranked


def get_user_products(db, user_id):
    return db.execute("""
        SELECT id, nazvanie, kolichestvo, meraizmerenia
        FROM products WHERE user_id = ?
    """, (user_id,)).fetchall()


def calculate_recipe_match(db, user_id, recipe_id):
    """Сравнивает ингредиенты рецепта с запасами пользователя с переводом кг/г и л/мл."""
    product_rows = db.execute("""
        SELECT nazvanie, kolichestvo, meraizmerenia
        FROM products
        WHERE user_id = ?
    """, (user_id,)).fetchall()

    available = {}
    for product in product_rows:
        name = normalize_match_text(product["nazvanie"])
        dimension, factor = get_unit_info(product["meraizmerenia"])
        try:
            quantity = float(product["kolichestvo"] or 0) * factor
        except (TypeError, ValueError):
            quantity = 0
        key = (name, dimension)
        available[key] = available.get(key, 0) + quantity

    ingredient_rows = db.execute("""
        SELECT id, name, quantity, unit, COALESCE(substitute, '') AS substitute
        FROM recipe_ingredients
        WHERE recipe_id = ?
    """, (recipe_id,)).fetchall()

    required = {}
    for ingredient in ingredient_rows:
        name = normalize_match_text(ingredient["name"])
        unit = ingredient["unit"] or ""
        dimension, factor = get_unit_info(unit)
        key = (name, dimension)
        if key not in required:
            required[key] = {
                "name": ingredient["name"],
                "unit": unit,
                "factor": factor,
                "quantity": 0,
                "substitute": ingredient["substitute"],
                "id": ingredient["id"]
            }
        try:
            quantity = float(ingredient["quantity"] or 0) * factor
        except (TypeError, ValueError):
            quantity = 0
        required[key]["quantity"] += quantity

    missing = []
    matched_count = 0

    for key, ingredient in required.items():
        needed_base = ingredient["quantity"]
        have_base = 0
        ingredient_name = key[0]
        ingredient_dimension = key[1]
        for product in product_rows:
            product_dimension, product_factor = get_unit_info(product["meraizmerenia"])
            if product_dimension != ingredient_dimension:
                continue
            if fuzzy_name_match(product["nazvanie"], ingredient_name):
                try:
                    have_base += float(product["kolichestvo"] or 0) * product_factor
                except (TypeError, ValueError):
                    pass
        shortage_base = max(needed_base - have_base, 0)
        substitute_available = 0
        substitute_name = ingredient.get("substitute", "")
        if shortage_base > 0.000001 and substitute_name:
            for product in product_rows:
                product_dimension, product_factor = get_unit_info(product["meraizmerenia"])
                if fuzzy_name_match(product["nazvanie"], substitute_name) and product_dimension == key[1]:
                    try:
                        substitute_available += float(product["kolichestvo"] or 0) * product_factor
                    except (TypeError, ValueError):
                        pass
            substitute_used = min(shortage_base, substitute_available)
            have_base += substitute_used
            shortage_base -= substitute_used
        factor = ingredient["factor"]

        if shortage_base <= 0.000001:
            matched_count += 1
        else:
            missing.append({
                "ingredient_id": ingredient.get("id"),
                "name": ingredient["name"],
                "unit": ingredient["unit"],
                "needed": round(needed_base / factor, 3),
                "available": round(have_base / factor, 3),
                "shortage": round(shortage_base / factor, 3),
                "substitute": substitute_name,
                "substitute_available": round(substitute_available / factor, 3) if substitute_available else 0
            })

    total_count = len(required)
    match_percent = round(matched_count / total_count * 100) if total_count else 0

    return {
        "match_count": matched_count,
        "total_count": total_count,
        "match_percent": match_percent,
        "missing_ingredients": missing
    }


@app.before_request
def prepare_database():
    init_db()


@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        password_repeat = request.form.get("password_repeat", "")

        if not email or "@" not in email:
            flash("Введите корректный адрес электронной почты.", "error")
        elif len(password) < 8:
            flash("Пароль должен содержать не менее 8 символов.", "error")
        elif password != password_repeat:
            flash("Пароли не совпадают.", "error")
        else:
            db = get_db()
            try:
                cursor = db.execute(
                    "INSERT INTO users (email, password_hash, created_at) VALUES (?, ?, ?)",
                    (email, generate_password_hash(password, method="pbkdf2:sha256"), datetime.now().isoformat()))
                user_id = cursor.lastrowid

                # Старые продукты достаются первому зарегистрированному пользователю.
                db.execute(
                    "UPDATE products SET user_id = ? WHERE user_id IS NULL",
                    (user_id,)
                )
                db.commit()
                session.clear()
                session["user_id"] = user_id
                session["user_email"] = email
                get_csrf_token()
                return redirect(url_for("home"))
            except sqlite3.IntegrityError:
                flash("Аккаунт с такой почтой уже существует.", "error")

    return render_template("register.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        user = get_db().execute(
            "SELECT * FROM users WHERE email = ?",
            (email,)
        ).fetchone()

        if user is None or not check_password_hash(user["password_hash"], password):
            flash("Неверная почта или пароль.", "error")
        else:
            session.clear()
            session["user_id"] = user["id"]
            session["user_email"] = user["email"]
            get_csrf_token()
            return redirect(url_for("home"))

    return render_template("login.html")

@app.route("/add_category", methods=["POST"])
@login_required
def add_category():
    db = get_db()
    user_id = session["user_id"]
    category = request.form.get("category_name", "").strip()
    if not category:
        flash("Укажи название категории.", "error")
        return redirect(url_for("home"))
    existing = db.execute(
    "SELECT id FROM categories WHERE user_id = ? AND name = ? COLLATE NOCASE",
    (user_id, category)
    ).fetchone()

    if existing:
        flash("Такая категория уже существует.", "error")
        return redirect(url_for("home"))
    db.execute("""
        INSERT INTO categories (user_id, name)
        VALUES (?, ?)
    """, (user_id, category))

    db.commit()

    flash("Категория добавлена!", "success")
    return redirect(url_for("home"))
@app.route("/add_shopping", methods=["POST"])
@login_required
def add_shopping():
    db = get_db()
    user_id = session["user_id"]

    name = request.form.get("name", "").strip()
    quantity = request.form.get("quantity", "1")
    unit = request.form.get("unit", "").strip()

    if not name:
        flash("Укажи название продукта.", "error")
        return redirect(url_for("home"))

    try:
        quantity = float(quantity)
        if quantity <= 0:
            raise ValueError
    except ValueError:
        flash("Количество должно быть положительным числом.", "error")
        return redirect(url_for("home"))

    db.execute("""
        INSERT INTO shopping_list (user_id, name, quantity, unit)
        VALUES (?, ?, ?, ?)
    """, (user_id, name, quantity, unit))

    db.commit()

    return redirect(url_for("home"))
@app.route("/toggle_shopping/<int:item_id>", methods=["POST"])
@login_required
def toggle_shopping(item_id):
    db = get_db()
    user_id = session["user_id"]

    item = db.execute("""
        SELECT id, name, quantity, unit, is_done,
               transferred_to_fridge, fridge_product_id
        FROM shopping_list
        WHERE id = ? AND user_id = ?
    """, (item_id, user_id)).fetchone()

    if item is None:
        flash("Позиция не найдена.", "error")
        return redirect(url_for("home"))

    if item["is_done"] == 0:
        db.execute("""
            UPDATE shopping_list
            SET is_done = 1
            WHERE id = ? AND user_id = ?
        """, (item_id, user_id))

        if item["transferred_to_fridge"] == 0:
            cursor = db.execute("""
                INSERT INTO products
                (user_id, nazvanie, kategoria, kolichestvo,
                 meraizmerenia, data_izgot, srok_godn,
                 storage, data_dobavl)
                VALUES (?, ?, '', ?, ?, '', '', 'Холодильник', ?)
            """, (
                user_id,
                item["name"],
                item["quantity"],
                item["unit"],
                date.today().isoformat()
            ))

            db.execute("""
                UPDATE shopping_list
                SET transferred_to_fridge = 1,
                    fridge_product_id = ?
                WHERE id = ? AND user_id = ?
            """, (cursor.lastrowid, item_id, user_id))
            flash("Купленный продукт перенесён в холодильник.", "success")
        else:
            flash("Позиция отмечена как купленная.", "success")
    else:
        db.execute("""
            UPDATE shopping_list
            SET is_done = 0
            WHERE id = ? AND user_id = ?
        """, (item_id, user_id))
        flash("Позиция возвращена в список покупок.", "success")

    db.commit()
    return redirect(url_for("home"))
@app.route("/delete_shopping/<int:item_id>", methods=["POST"])
@login_required
def delete_shopping(item_id):
    db = get_db()
    user_id = session["user_id"]

    db.execute("""
        DELETE FROM shopping_list
        WHERE id = ? AND user_id = ?
    """, (item_id, user_id))

    db.commit()

    return redirect(url_for("home"))


@app.route("/add_recipe", methods=["POST"])
@login_required
def add_recipe():
    db = get_db()
    user_id = session["user_id"]

    name = request.form.get("name", "").strip()
    description = request.form.get("description", "").strip()
    is_public = 1 if request.form.get("is_public") == "1" else 0
    category = request.form.get("category", "Другое").strip() or "Другое"
    try:
        shelf_life_days = max(1, min(30, int(request.form.get("shelf_life_days", "3"))))
    except ValueError:
        shelf_life_days = 3

    names = request.form.getlist("ingredient_name")
    quantities = request.form.getlist("ingredient_quantity")
    units = request.form.getlist("ingredient_unit")
    substitutes = request.form.getlist("ingredient_substitute")

    if not name:
        flash("Укажи название блюда.", "error")
        return redirect(url_for("home"))

    ingredients = []

    for index, (ingredient_name, quantity, unit) in enumerate(zip(names, quantities, units)):
        ingredient_name = ingredient_name.strip()

        if not ingredient_name:
            continue

        try:
            quantity = float(quantity)
            if quantity <= 0:
                raise ValueError
        except ValueError:
            flash("Проверь количество ингредиентов.", "error")
            return redirect(url_for("home"))

        substitute = substitutes[index].strip() if index < len(substitutes) else ""
        ingredients.append((ingredient_name, quantity, unit.strip(), substitute))

    if not ingredients:
        flash("Добавь хотя бы один ингредиент.", "error")
        return redirect(url_for("home"))

    cursor = db.execute(
        """
        INSERT INTO recipes (user_id, name, description, is_public, category, shelf_life_days)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (user_id, name, description, is_public, category, shelf_life_days)
    )

    recipe_id = cursor.lastrowid

    tag_names = request.form.getlist("tags")
    new_tags = request.form.get("new_tags", "")

    tag_names.extend(
        tag.strip()
        for tag in new_tags.split(",")
        if tag.strip()
    )

    tag_names = list(dict.fromkeys(tag_names))

    for tag_name in tag_names:
        tag_name = tag_name.strip()

        if not tag_name:
            continue

        db.execute("""
            INSERT OR IGNORE INTO recipe_tags (user_id, name)
            VALUES (?, ?)
        """, (user_id, tag_name))

        tag = db.execute("""
            SELECT id FROM recipe_tags
            WHERE user_id = ? AND name = ? COLLATE NOCASE
        """, (user_id, tag_name)).fetchone()

        db.execute("""
            INSERT OR IGNORE INTO recipe_tag_links (recipe_id, tag_id)
            VALUES (?, ?)
        """, (recipe_id, tag["id"]))

    for ingredient_name, quantity, unit, substitute in ingredients:
        db.execute("""
            INSERT INTO recipe_ingredients
            (recipe_id, name, quantity, unit, substitute)
            VALUES (?, ?, ?, ?, ?)
        """, (recipe_id, ingredient_name, quantity, unit, substitute))

    db.commit()

    return redirect(url_for("home"))

@app.route("/save_recipe/<int:recipe_id>", methods=["POST"])
@login_required
def save_recipe(recipe_id):
    db = get_db()
    user_id = session["user_id"]

    recipe = db.execute("""
        SELECT id FROM recipes
        WHERE id = ? AND (user_id = ? OR is_public = 1)
    """, (recipe_id, user_id)).fetchone()

    if recipe:
        db.execute("""
            INSERT OR IGNORE INTO saved_recipes (user_id, recipe_id)
            VALUES (?, ?)
        """, (user_id, recipe_id))

        db.commit()

    return redirect(url_for("home"))


@app.route("/add_missing_to_shopping/<int:recipe_id>", methods=["POST"])
@login_required
def add_missing_to_shopping(recipe_id):
    db = get_db()
    user_id = session["user_id"]

    recipe = db.execute("""
        SELECT id FROM recipes
        WHERE id = ? AND (user_id = ? OR is_public = 1)
    """, (recipe_id, user_id)).fetchone()

    if recipe is None:
        flash("Рецепт не найден.", "error")
        return redirect(url_for("recipes_page"))

    match = calculate_recipe_match(db, user_id, recipe_id)

    if not match["missing_ingredients"]:
        flash("У тебя уже есть все ингредиенты для этого рецепта!", "success")
        return redirect(url_for("recipes_page"))

    for ingredient in match["missing_ingredients"]:
        db.execute("""
            INSERT INTO shopping_list (user_id, name, quantity, unit)
            VALUES (?, ?, ?, ?)
        """, (
            user_id,
            ingredient["name"],
            ingredient["shortage"],
            ingredient["unit"]
        ))

    db.commit()
    flash("Недостающие ингредиенты добавлены в список покупок.", "success")
    return redirect(url_for("recipes_page"))


@app.route("/cook_recipe/<int:recipe_id>", methods=["POST"])
@login_required
def cook_recipe(recipe_id):
    db = get_db()
    user_id = session["user_id"]
    recipe = db.execute("""
        SELECT * FROM recipes
        WHERE id = ? AND (user_id = ? OR is_public = 1)
    """, (recipe_id, user_id)).fetchone()
    if recipe is None:
        flash("Рецепт не найден.", "error")
        return redirect(url_for("recipes_page"))

    mode = request.form.get("mode", "full")
    skipped_ids = {int(x) for x in request.form.getlist("skip_ingredient_ids") if x.isdigit()}
    match = calculate_recipe_match(db, user_id, recipe_id)
    if match["missing_ingredients"] and mode == "full":
        flash("Не хватает ингредиентов. Выбери способ приготовления или добавь продукты в покупки.", "error")
        return redirect(url_for("recipes_page"))

    ingredients = db.execute("""
        SELECT id, name, quantity, unit FROM recipe_ingredients WHERE recipe_id = ?
    """, (recipe_id,)).fetchall()
    try:
        for ingredient in ingredients:
            if ingredient["id"] in skipped_ids:
                continue
            dimension, recipe_factor = get_unit_info(ingredient["unit"])
            needed = float(ingredient["quantity"] or 0) * recipe_factor
            remaining = needed
            products = db.execute("""
                SELECT id, nazvanie, kolichestvo, meraizmerenia
                FROM products WHERE user_id = ? ORDER BY id
            """, (user_id,)).fetchall()
            for product in products:
                product_dimension, product_factor = get_unit_info(product["meraizmerenia"])
                if (not fuzzy_name_match(product["nazvanie"], ingredient["name"])
                        or product_dimension != dimension):
                    continue
                available = float(product["kolichestvo"] or 0) * product_factor
                used = min(available, remaining)
                left = available - used
                remaining -= used
                if left <= 0.000001:
                    db.execute("DELETE FROM products WHERE id = ? AND user_id = ?", (product["id"], user_id))
                else:
                    db.execute("UPDATE products SET kolichestvo = ? WHERE id = ? AND user_id = ?",
                               (left / product_factor, product["id"], user_id))
                if remaining <= 0.000001:
                    break
            if remaining > 0.000001:
                substitute_row = db.execute("SELECT substitute FROM recipe_ingredients WHERE id = ?", (ingredient["id"],)).fetchone()
                substitute_name = (substitute_row["substitute"] or "").strip() if substitute_row else ""
                if substitute_name:
                    substitute_products = db.execute("SELECT id, nazvanie, kolichestvo, meraizmerenia FROM products WHERE user_id = ? ORDER BY id", (user_id,)).fetchall()
                    for product in substitute_products:
                        product_dimension, product_factor = get_unit_info(product["meraizmerenia"])
                        if fuzzy_name_match(product["nazvanie"], substitute_name) and product_dimension == dimension:
                            available = float(product["kolichestvo"] or 0) * product_factor
                            used = min(available, remaining)
                            left = available - used
                            remaining -= used
                            if left <= 0.000001:
                                db.execute("DELETE FROM products WHERE id = ? AND user_id = ?", (product["id"], user_id))
                            else:
                                db.execute("UPDATE products SET kolichestvo = ? WHERE id = ? AND user_id = ?", (left / product_factor, product["id"], user_id))
                            if remaining <= 0.000001:
                                break
            # mode=available intentionally consumes only what is present.
            # Unchecked missing ingredients are also cooked partially in custom mode.

        today = date.today()
        shelf_days = int(recipe["shelf_life_days"] or 3)
        db.execute("""
            INSERT INTO products
            (user_id, nazvanie, kategoria, kolichestvo, meraizmerenia,
             data_izgot, srok_godn, storage, data_dobavl)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (user_id, recipe["name"], "Готовое", 1, "порция",
              today.isoformat(), (today + timedelta(days=shelf_days)).isoformat(),
              "Холодильник", today.isoformat()))
        db.commit()
    except (sqlite3.Error, ValueError, TypeError):
        db.rollback()
        flash("Не удалось сохранить изменение холодильника.", "error")
        return redirect(url_for("recipes_page"))
    flash("Блюдо приготовлено и добавлено в холодильник!", "success")
    return redirect(url_for("recipes_page"))


@app.route("/logout", methods=["POST"])
@login_required
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/analytics")
@login_required
def analytics():
    db = get_db()
    user_id = session["user_id"]

    products = db.execute("""
        SELECT id, nazvanie, kategoria, kolichestvo,
               meraizmerenia, srok_godn, storage
        FROM products
        WHERE user_id = ?
        ORDER BY nazvanie
    """, (user_id,)).fetchall()

    expired_products = []
    expiring_products = []
    for product in products:
        remaining = days_left(product["srok_godn"])
        if remaining is not None and remaining < 0:
            expired_products.append(dict(product))
        elif remaining is not None and remaining <= 3:
            expiring_products.append(dict(product))

    inventory = load_recipe_inventory(db, user_id)
    active_products = [
        {
            "id": product["id"],
            "name": product["name"],
            "quantity": product["quantity"],
            "unit": product["unit"],
            "days_left": product["days_left"],
        }
        for product in inventory
        if product["selectable"]
    ]
    ranked_recipes = rank_recipe_candidates(
        load_recipe_candidates(db, user_id),
        active_products,
    )
    cookable_recipes = [
        {**recipe, "name": recipe["title"]}
        for recipe in ranked_recipes
        if recipe["can_cook_now"]
    ][:8]
    almost_ready_recipes = [
        {**recipe, "name": recipe["title"]}
        for recipe in ranked_recipes
        if not recipe["can_cook_now"]
        and len(recipe["missing_items"]) + len(recipe["uncertain_items"]) <= 2
        and recipe["match_percent"] >= 50
    ][:8]
    meal_plan_items = db.execute("""
        SELECT id, recipe_title, planned_for, meal_type
        FROM meal_plan
        WHERE user_id = ? AND planned_for >= ?
        ORDER BY planned_for,
            CASE meal_type
                WHEN 'breakfast' THEN 1
                WHEN 'lunch' THEN 2
                WHEN 'dinner' THEN 3
                ELSE 4
            END,
            id
        LIMIT 50
    """, (user_id, date.today().isoformat())).fetchall()
    meal_type_labels = {
        "breakfast": "Завтрак",
        "lunch": "Обед",
        "dinner": "Ужин",
        "snack": "Перекус",
    }

    return render_template(
        "analytics.html",
        total_products=len(products),
        expired_products=expired_products,
        expiring_products=expiring_products,
        cookable_recipes=cookable_recipes,
        almost_ready_recipes=almost_ready_recipes,
        meal_plan_items=meal_plan_items,
        meal_type_labels=meal_type_labels,
    )


@app.route("/", methods=["GET", "POST"])
def home():
    if session.get("user_id") is None:
        return redirect(url_for("login"))

    db = get_db()
    user_id = session["user_id"]
    categories = db.execute(
        "SELECT * FROM categories WHERE user_id = ?",
        (user_id,)
    ).fetchall()
    available_tags = db.execute("""
        SELECT name FROM recipe_tags
        WHERE user_id = ?
        ORDER BY name
    """, (user_id,)).fetchall()
    shopping_items = db.execute(
        "SELECT * FROM shopping_list WHERE user_id = ? ORDER BY id DESC",
        (user_id,)
    ).fetchall()
    recipes = db.execute("""
        SELECT *
        FROM recipes
        WHERE user_id = ? OR is_public = 1
        ORDER BY id DESC
    """, (user_id,)).fetchall()
    saved_recipes = db.execute("""
        SELECT recipe_id FROM saved_recipes
        WHERE user_id = ?
    """, (user_id,)).fetchall()

    saved_recipe_ids = [row["recipe_id"] for row in saved_recipes]

    recipe_list = []

    for recipe in recipes:
        recipe = dict(recipe)
        recipe["ingredients"] = db.execute(
            "SELECT * FROM recipe_ingredients WHERE recipe_id = ?",
            (recipe["id"],)
        ).fetchall()
        recipe_list.append(recipe)

    if request.method == "POST":
        nazvanie = request.form.get("food", "").strip()
        if not nazvanie:
            flash("Укажи название продукта.", "error")
            return redirect(url_for("home"))

        try:
            kolichestvo = float(request.form.get("kolvo", "1"))
            if kolichestvo <= 0:
                raise ValueError
        except ValueError:
            flash("Количество должно быть положительным числом.", "error")
            return redirect(url_for("home"))

        db.execute("""
            INSERT INTO products
            (user_id, nazvanie, kategoria, kolichestvo, meraizmerenia,
             data_izgot, srok_godn, storage, data_dobavl)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            user_id,
            nazvanie,
            request.form.get("kategoria", ""),
            kolichestvo,
            request.form.get("meraizmerenia", ""),
            request.form.get("data0", ""),
            request.form.get("data", ""),
            request.form.get("storage", "Холодильник"),
            date.today().isoformat()
        ))
        db.commit()
        return redirect(url_for("home"))

    search = request.args.get("q", "").strip()

    rows = db.execute("""
        SELECT * FROM products
        WHERE user_id = ? AND nazvanie LIKE ?
        ORDER BY id DESC
    """, (user_id, f"%{search}%")).fetchall()
    if search and not rows:
        candidates = db.execute("SELECT * FROM products WHERE user_id = ? ORDER BY id DESC", (user_id,)).fetchall()
        rows = [row for row in candidates if fuzzy_name_match(search, row["nazvanie"])]

    products = []
    holodil, shkaf, morozilka = [], [], []
    for row in rows:
        product = dict(row)
        product["ostalos"] = days_left(product["srok_godn"])
        products.append(product)
        if product["storage"] == "Холодильник":
            holodil.append(product)
        elif product["storage"] == "Шкаф":
            shkaf.append(product)
        elif product["storage"] == "Морозилка":
            morozilka.append(product)

    return render_template(
        "tunhrum.html",
        products=products,
        holodil=holodil,
        shkaf=shkaf,
        categories=categories,
        shopping_items=shopping_items,
        recipes=recipe_list,
        saved_recipe_ids=saved_recipe_ids,
        available_tags=available_tags,
        morozilka=morozilka
        
    )

@app.route("/recipes")
@login_required
def recipes_page():
    db = get_db()
    user_id = session["user_id"]

    search = request.args.get("q", "").strip()

    recipes = db.execute("""
        SELECT DISTINCT recipes.*
        FROM recipes
        LEFT JOIN recipe_ingredients
            ON recipes.id = recipe_ingredients.recipe_id
        LEFT JOIN recipe_tag_links
            ON recipes.id = recipe_tag_links.recipe_id
        LEFT JOIN recipe_tags
            ON recipe_tag_links.tag_id = recipe_tags.id
        WHERE (recipes.user_id = ? OR recipes.is_public = 1)
        AND (
            recipes.name LIKE ?
            OR recipe_ingredients.name LIKE ?
            OR recipe_tags.name LIKE ?
            OR recipes.category LIKE ?
        )
        ORDER BY recipes.id DESC
    """, (
        user_id,
        f"%{search}%",
        f"%{search}%",
        f"%{search}%",
        f"%{search}%"
    )).fetchall()

    recipe_columns = {
        row["name"] for row in db.execute("PRAGMA table_info(recipes)").fetchall()
    }
    imported_rows = []
    if {"title", "ingredients", "instructions"}.issubset(recipe_columns):
        imported_rows = db.execute("""
            SELECT *
            FROM recipes
            WHERE title IS NOT NULL AND title != ''
              AND (? = '' OR title LIKE ? OR ingredients LIKE ? OR instructions LIKE ?)
            ORDER BY id DESC
        """, (search, f"%{search}%", f"%{search}%", f"%{search}%")).fetchall()
    if db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        ("imported_recipes",)
    ).fetchone():
        imported_rows.extend(db.execute("""
            SELECT *
            FROM imported_recipes
            WHERE ? = '' OR title LIKE ? OR ingredients LIKE ? OR instructions LIKE ?
            ORDER BY id DESC
        """, (search, f"%{search}%", f"%{search}%", f"%{search}%")).fetchall())

    if search and not recipes:
        all_recipes = db.execute("SELECT * FROM recipes WHERE user_id = ? OR is_public = 1", (user_id,)).fetchall()
        fuzzy_ids = []
        for candidate in all_recipes:
            parts = [candidate["name"], candidate["category"] or ""]
            parts += [r["name"] for r in db.execute("SELECT name FROM recipe_ingredients WHERE recipe_id = ?", (candidate["id"],)).fetchall()]
            parts += [r["name"] for r in db.execute("SELECT recipe_tags.name AS name FROM recipe_tags JOIN recipe_tag_links ON recipe_tags.id = recipe_tag_links.tag_id WHERE recipe_tag_links.recipe_id = ?", (candidate["id"],)).fetchall()]
            if any(fuzzy_name_match(search, part) for part in parts):
                fuzzy_ids.append(candidate["id"])
        if fuzzy_ids:
            placeholders = ",".join("?" for _ in fuzzy_ids)
            recipes = db.execute(f"SELECT * FROM recipes WHERE id IN ({placeholders}) ORDER BY id DESC", fuzzy_ids).fetchall()

    recipe_list = []

    for recipe in recipes:
        recipe = dict(recipe)
        recipe["is_imported"] = False

        recipe["ingredients"] = db.execute(
            "SELECT * FROM recipe_ingredients WHERE recipe_id = ?",
            (recipe["id"],)
        ).fetchall()

        recipe["tags"] = db.execute("""
            SELECT recipe_tags.name
            FROM recipe_tags
            JOIN recipe_tag_links
                ON recipe_tags.id = recipe_tag_links.tag_id
            WHERE recipe_tag_links.recipe_id = ?
        """, (recipe["id"],)).fetchall()

        recipe_list.append(recipe)

    for recipe in recipe_list:
        match = calculate_recipe_match(db, user_id, recipe["id"])
        recipe.update(match)

    recipe_list.sort(
        key=lambda recipe: (
            recipe["match_percent"],
            recipe["match_count"],
            -len(recipe["missing_ingredients"])
        ),
        reverse=True
    )

    imported_recipes = []
    for row in imported_rows:
        recipe = dict(row)
        recipe["is_imported"] = True
        recipe["ingredient_items"] = parse_imported_recipe_text(recipe["ingredients"])
        recipe["instruction_items"] = parse_imported_recipe_text(recipe["instructions"])
        imported_recipes.append(recipe)
    recipe_list.extend(imported_recipes)

    saved_recipes = db.execute("""
        SELECT recipe_id FROM saved_recipes
        WHERE user_id = ?
    """, (user_id,)).fetchall()

    saved_recipe_ids = [row["recipe_id"] for row in saved_recipes]

    return render_template(
        "recipes.html",
        recipes=recipe_list,
        saved_recipe_ids=saved_recipe_ids,
        recipe_categories=[r["category"] for r in db.execute("SELECT DISTINCT category FROM recipes WHERE user_id = ? AND category IS NOT NULL ORDER BY category", (user_id,)).fetchall()]
    )


@app.route("/what-to-cook", methods=["GET", "POST"])
@login_required
def what_to_cook():
    db = get_db()
    user_id = session["user_id"]
    inventory = load_recipe_inventory(db, user_id)
    if request.method == "POST":
        product_ids = request.form.getlist("product_ids")
        manual_names = parse_manual_ingredient_names(
            request.form.getlist("manual_products")
        )
        filters = request.form
    else:
        product_ids = request.args.getlist("product_ids")
        if not product_ids:
            product_ids = [
                str(product["id"])
                for product in inventory
                if product["selectable"]
            ]
        manual_names = parse_manual_ingredient_names(
            request.args.getlist("manual")
        )
        filters = request.args

    selected_products = get_selected_recipe_products(
        inventory, product_ids, manual_names
    )
    candidates = load_recipe_candidates(db, user_id)
    timed_recipe_count = sum(
        1 for recipe in candidates if recipe["time_minutes"] is not None
    )
    categories = sorted({
        recipe["category"]
        for recipe in candidates
        if recipe["category"]
    })
    ranked = rank_recipe_candidates(candidates, selected_products)

    search = filters.get("q", "").strip()
    category_filter = filters.get("category", "")
    availability_filter = filters.get("availability", "all")
    if availability_filter not in {"all", "ready", "almost", "suggestions"}:
        availability_filter = "all"
    time_limit = filters.get("time_limit", "")
    if time_limit not in {"", "30", "60"}:
        time_limit = ""

    filtered = []
    for recipe in ranked:
        if category_filter and recipe["category"] != category_filter:
            continue
        if search:
            search_text = normalize_match_text(search)
            ingredient_text = " ".join(
                item["name"] for item in recipe["ingredient_data"]
            )
            if (
                search_text not in normalize_match_text(recipe["title"])
                and search_text not in normalize_match_text(ingredient_text)
            ):
                continue
        if time_limit and (
            recipe["time_minutes"] is None
            or recipe["time_minutes"] > int(time_limit)
        ):
            continue

        gap_count = len(recipe["missing_items"]) + len(recipe["uncertain_items"])
        if recipe["can_cook_now"]:
            recipe["group"] = "ready"
        elif gap_count <= 2 and recipe["match_percent"] >= 50:
            recipe["group"] = "almost"
        else:
            recipe["group"] = "suggestions"
        if availability_filter != "all" and recipe["group"] != availability_filter:
            continue
        filtered.append(recipe)

    grouped = {
        "ready": [recipe for recipe in filtered if recipe["group"] == "ready"],
        "almost": [recipe for recipe in filtered if recipe["group"] == "almost"],
        "suggestions": [recipe for recipe in filtered if recipe["group"] == "suggestions"],
    }
    return render_template(
        "what_to_cook.html",
        inventory=inventory,
        selected_product_ids={str(product["id"]) for product in selected_products if product["id"]},
        manual_names=manual_names,
        categories=categories,
        groups={key: recipes[:8] for key, recipes in grouped.items()},
        result_counts={key: len(recipes) for key, recipes in grouped.items()},
        timed_recipe_count=timed_recipe_count,
        total_results=len(filtered),
        filters={
            "q": search,
            "category": category_filter,
            "availability": availability_filter,
            "time_limit": time_limit,
        },
        has_selection=bool(selected_products),
    )


@app.route("/what-to-cook/recipe/<source>/<int:recipe_id>")
@login_required
def recipe_match_detail(source, recipe_id):
    db = get_db()
    user_id = session["user_id"]
    recipe = get_recipe_by_source(db, user_id, source, recipe_id)
    if recipe is None:
        abort(404)

    inventory = load_recipe_inventory(db, user_id)
    manual_names = parse_manual_ingredient_names(request.args.getlist("manual"))
    selected = get_selected_recipe_products(
        inventory,
        request.args.getlist("product_ids"),
        manual_names,
    )
    comparison = compare_recipe_ingredients(recipe["ingredient_data"], selected)
    return render_template(
        "recipe_match_detail.html",
        recipe={**recipe, **comparison},
        inventory=inventory,
        selected_product_ids={str(product["id"]) for product in selected if product["id"]},
        manual_names=manual_names,
        planned_for=date.today().isoformat(),
    )


@app.route(
    "/what-to-cook/recipe/<source>/<int:recipe_id>/shopping",
    methods=["POST"],
)
@login_required
def add_recipe_missing_to_shopping(source, recipe_id):
    db = get_db()
    user_id = session["user_id"]
    recipe = get_recipe_by_source(db, user_id, source, recipe_id)
    if recipe is None:
        abort(404)

    inventory = load_recipe_inventory(db, user_id)
    manual_names = parse_manual_ingredient_names(
        request.form.getlist("manual_products")
    )
    selected = get_selected_recipe_products(
        inventory,
        request.form.getlist("product_ids"),
        manual_names,
    )
    comparison = compare_recipe_ingredients(recipe["ingredient_data"], selected)
    pending = db.execute("""
        SELECT name
        FROM shopping_list
        WHERE user_id = ? AND is_done = 0
    """, (user_id,)).fetchall()
    pending_names = {
        normalize_ingredient_name(row["name"])
        for row in pending
    }
    added = 0
    for ingredient in comparison["missing_items"]:
        normalized_name = normalize_ingredient_name(ingredient["name"])
        if not normalized_name or normalized_name in pending_names:
            continue
        quantity = ingredient.get("shortage")
        unit = ingredient.get("unit") or ""
        if quantity is None or quantity <= 0:
            quantity, unit = 1, "уточнить"
        elif not unit:
            unit = "уточнить"
        db.execute("""
            INSERT INTO shopping_list (user_id, name, quantity, unit)
            VALUES (?, ?, ?, ?)
        """, (user_id, ingredient["name"], quantity, unit))
        pending_names.add(normalized_name)
        added += 1

    db.commit()
    if added:
        flash(f"В список покупок добавлено позиций: {added}.", "success")
    else:
        flash("Все недостающие позиции уже есть в списке покупок.", "success")
    return redirect(url_for(
        "recipe_match_detail",
        source=source,
        recipe_id=recipe_id,
        product_ids=request.form.getlist("product_ids"),
        manual=manual_names,
    ))


@app.route(
    "/what-to-cook/recipe/<source>/<int:recipe_id>/plan",
    methods=["POST"],
)
@login_required
def add_recipe_to_meal_plan(source, recipe_id):
    db = get_db()
    user_id = session["user_id"]
    recipe = get_recipe_by_source(db, user_id, source, recipe_id)
    if recipe is None:
        abort(404)

    planned_for = request.form.get("planned_for", "")
    meal_type = request.form.get("meal_type", "")
    meal_types = {"breakfast", "lunch", "dinner", "snack"}
    try:
        parsed_date = date.fromisoformat(planned_for)
    except (TypeError, ValueError):
        flash("Укажи корректную дату для плана питания.", "error")
        return redirect(url_for("analytics"))
    if parsed_date < date.today() or meal_type not in meal_types:
        flash("Выбери дату не раньше сегодняшней и корректный приём пищи.", "error")
        return redirect(url_for("analytics"))

    cursor = db.execute("""
        INSERT OR IGNORE INTO meal_plan
        (user_id, recipe_source, recipe_id, recipe_title, planned_for, meal_type, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    """, (
        user_id,
        source,
        recipe_id,
        recipe["title"],
        parsed_date.isoformat(),
        meal_type,
        datetime.now().isoformat(),
    ))
    db.commit()
    if cursor.rowcount:
        flash("Рецепт добавлен в план питания.", "success")
    else:
        flash("Этот рецепт уже запланирован на выбранное время.", "success")
    return redirect(url_for("analytics"))


@app.route("/meal-plan/<int:item_id>/delete", methods=["POST"])
@login_required
def delete_meal_plan_item(item_id):
    db = get_db()
    cursor = db.execute(
        "DELETE FROM meal_plan WHERE id = ? AND user_id = ?",
        (item_id, session["user_id"]),
    )
    db.commit()
    if cursor.rowcount:
        flash("Блюдо удалено из плана питания.", "success")
    else:
        flash("Запись плана не найдена.", "error")
    return redirect(url_for("analytics"))


@app.route("/edit_recipe/<int:recipe_id>", methods=["GET", "POST"])
@login_required
def edit_recipe(recipe_id):
    db = get_db()
    user_id = session["user_id"]
    recipe = db.execute("SELECT * FROM recipes WHERE id = ? AND user_id = ?", (recipe_id, user_id)).fetchone()
    if recipe is None:
        flash("Можно редактировать только свои рецепты.", "error")
        return redirect(url_for("recipes_page"))
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        description = request.form.get("description", "").strip()
        category = request.form.get("category", "Другое").strip() or "Другое"
        is_public = 1 if request.form.get("is_public") == "1" else 0
        try:
            shelf_days = max(1, min(30, int(request.form.get("shelf_life_days", "3"))))
        except ValueError:
            shelf_days = 3
        names = request.form.getlist("ingredient_name")
        quantities = request.form.getlist("ingredient_quantity")
        units = request.form.getlist("ingredient_unit")
        substitutes = request.form.getlist("ingredient_substitute")
        valid = []
        for i, (ingredient_name, quantity, unit) in enumerate(zip(names, quantities, units)):
            ingredient_name = ingredient_name.strip()
            if not ingredient_name:
                continue
            try:
                quantity = float(quantity)
                if quantity <= 0:
                    raise ValueError
            except ValueError:
                flash("Проверь количество ингредиентов.", "error")
                return redirect(url_for("edit_recipe", recipe_id=recipe_id))
            valid.append((ingredient_name, quantity, unit.strip(), substitutes[i].strip() if i < len(substitutes) else ""))
        if not name or not valid:
            flash("Укажи название и хотя бы один ингредиент.", "error")
            return redirect(url_for("edit_recipe", recipe_id=recipe_id))
        db.execute("UPDATE recipes SET name = ?, description = ?, category = ?, is_public = ?, shelf_life_days = ? WHERE id = ? AND user_id = ?",
                   (name, description, category, is_public, shelf_days, recipe_id, user_id))
        db.execute("DELETE FROM recipe_ingredients WHERE recipe_id = ?", (recipe_id,))
        for item in valid:
            db.execute("INSERT INTO recipe_ingredients (recipe_id, name, quantity, unit, substitute) VALUES (?, ?, ?, ?, ?)", (recipe_id, *item))
        db.commit()
        flash("Рецепт обновлён.", "success")
        return redirect(url_for("recipes_page"))
    ingredients = db.execute("SELECT * FROM recipe_ingredients WHERE recipe_id = ?", (recipe_id,)).fetchall()
    return render_template("edit_recipe.html", recipe=recipe, ingredients=ingredients)


@app.route("/delete_recipe/<int:recipe_id>", methods=["POST"])
@login_required
def delete_recipe(recipe_id):
    db = get_db()
    owned = db.execute("SELECT id FROM recipes WHERE id = ? AND user_id = ?", (recipe_id, session["user_id"])).fetchone()
    if owned:
        db.execute("DELETE FROM saved_recipes WHERE recipe_id = ?", (recipe_id,))
        db.execute("DELETE FROM recipes WHERE id = ? AND user_id = ?", (recipe_id, session["user_id"]))
        db.commit()
    flash("Рецепт удалён.", "success")
    return redirect(url_for("recipes_page"))

@app.route("/delete/<int:product_id>", methods=["POST"])
@login_required
def delete(product_id):
    db = get_db()
    db.execute(
        "DELETE FROM products WHERE id = ? AND user_id = ?",
        (product_id, session["user_id"])
    )
    db.commit()
    return redirect(url_for("home"))


@app.route("/edit/<int:product_id>", methods=["GET", "POST"])
@login_required
def edit(product_id):
    db = get_db()
    product = db.execute(
        "SELECT * FROM products WHERE id = ? AND user_id = ?",
        (product_id, session["user_id"])
    ).fetchone()

    if product is None:
        return redirect(url_for("home"))

    if request.method == "POST":
        try:
            kolichestvo = float(request.form.get("kolvo", "1"))
            if kolichestvo <= 0:
                raise ValueError
        except ValueError:
            flash("Количество должно быть положительным числом.", "error")
            return redirect(url_for("edit", product_id=product_id))

        nazvanie = request.form.get("food", "").strip()
        if not nazvanie:
            flash("Укажи название продукта.", "error")
            return redirect(url_for("edit", product_id=product_id))

        db.execute("""
            UPDATE products
            SET nazvanie = ?, kolichestvo = ?, meraizmerenia = ?,
                kategoria = ?, data_izgot = ?, srok_godn = ?, storage = ?
            WHERE id = ? AND user_id = ?
        """, (
            nazvanie,
            kolichestvo,
            request.form.get("meraizmerenia", ""),
            request.form.get("kategoria", ""),
            request.form.get("data0", ""),
            request.form.get("data", ""),
            request.form.get("storage", "Холодильник"),
            product_id,
            session["user_id"]
        ))
        db.commit()
        return redirect(url_for("home"))

    categories = db.execute("SELECT name FROM categories WHERE user_id = ? ORDER BY name", (session["user_id"],)).fetchall()
    return render_template("edit.html", product=product, product_id=product_id, categories=categories)


if __name__ == "__main__":
    with app.app_context():
        init_db()
    app.run(host='0.0.0.0', port=5000, debug=True)
