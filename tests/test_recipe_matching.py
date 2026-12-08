import sqlite3
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

import app as tunhrum


class RecipeMatchingTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.original_database = tunhrum.DATABASE
        self.original_testing = tunhrum.app.config["TESTING"]
        tunhrum.DATABASE = Path(self.temporary_directory.name) / "test.db"
        tunhrum.app.config["TESTING"] = True
        with tunhrum.app.app_context():
            tunhrum.init_db()

        self.connection = sqlite3.connect(tunhrum.DATABASE)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("ALTER TABLE recipes ADD COLUMN title TEXT")
        self.connection.execute("ALTER TABLE recipes ADD COLUMN ingredients TEXT")
        self.connection.execute("ALTER TABLE recipes ADD COLUMN instructions TEXT")
        self.connection.execute(
            "INSERT INTO users (email, password_hash, created_at) VALUES (?, ?, ?)",
            ("one@example.test", "hash", datetime_value()),
        )
        self.user_id = self.connection.execute(
            "SELECT id FROM users WHERE email = ?",
            ("one@example.test",),
        ).fetchone()["id"]
        self.connection.execute(
            "INSERT INTO users (email, password_hash, created_at) VALUES (?, ?, ?)",
            ("two@example.test", "hash", datetime_value()),
        )
        self.other_user_id = self.connection.execute(
            "SELECT id FROM users WHERE email = ?",
            ("two@example.test",),
        ).fetchone()["id"]

        recipe_cursor = self.connection.execute("""
            INSERT INTO recipes
            (user_id, name, description, is_public, category, shelf_life_days,
             title, ingredients, instructions)
            VALUES (?, ?, '', 0, 'Другое', 3, ?, ?, ?)
        """, (
            self.user_id,
            "Овсяная каша",
            "Овсяная каша",
            "['овсяные хлопья - 100 г' 'молоко - 200 мл']",
            "['Смешать ингредиенты и приготовить.']",
        ))
        self.imported_recipe_id = recipe_cursor.lastrowid

        private_cursor = self.connection.execute("""
            INSERT INTO recipes (user_id, name, description, is_public, category, shelf_life_days)
            VALUES (?, ?, '', 0, 'Другое', 3)
        """, (self.other_user_id, "Чужой рецепт"))
        self.private_recipe_id = private_cursor.lastrowid
        self.connection.execute("""
            INSERT INTO recipe_ingredients (recipe_id, name, quantity, unit)
            VALUES (?, 'секретный ингредиент', 1, 'шт')
        """, (self.private_recipe_id,))

        product_cursor = self.connection.execute("""
            INSERT INTO products
            (user_id, nazvanie, kolichestvo, meraizmerenia, srok_godn, storage)
            VALUES (?, 'овсяные хлопья', 0.08, 'kg', '', 'Шкаф')
        """, (self.user_id,))
        self.oats_product_id = product_cursor.lastrowid
        milk_cursor = self.connection.execute("""
            INSERT INTO products
            (user_id, nazvanie, kolichestvo, meraizmerenia, srok_godn, storage)
            VALUES (?, 'молоко', 0.3, 'litrs', ?, 'Холодильник')
        """, (self.user_id, (date.today() + timedelta(days=1)).isoformat()))
        self.milk_product_id = milk_cursor.lastrowid
        self.connection.execute("""
            INSERT INTO products
            (user_id, nazvanie, kolichestvo, meraizmerenia, srok_godn, storage)
            VALUES (?, 'овсяные хлопья', 1, 'kg', '', 'Шкаф')
        """, (self.other_user_id,))
        self.connection.execute("""
            INSERT INTO products
            (user_id, nazvanie, kolichestvo, meraizmerenia, srok_godn, storage)
            VALUES (?, 'масло', 1, 'kg', ?, 'Холодильник')
        """, (self.user_id, (date.today() - timedelta(days=1)).isoformat()))
        self.connection.commit()
        self.connection.close()

        self.client = tunhrum.app.test_client()
        with self.client.session_transaction() as session:
            session["user_id"] = self.user_id
            session["user_email"] = "one@example.test"

    def tearDown(self):
        tunhrum.DATABASE = self.original_database
        tunhrum.app.config["TESTING"] = self.original_testing
        self.temporary_directory.cleanup()

    def get_connection(self):
        connection = sqlite3.connect(tunhrum.DATABASE)
        connection.row_factory = sqlite3.Row
        return connection

    def csrf_token(self):
        with self.client.session_transaction() as session:
            return session["csrf_token"]

    def test_parser_handles_hyphenated_names_and_amount_ranges(self):
        parsed = tunhrum.parse_recipe_ingredient("яблоки кисло-сладкие - 800 г")
        self.assertEqual(parsed["name"], "яблоки кисло-сладкие")
        self.assertEqual(parsed["quantity"], 800)
        self.assertEqual(parsed["unit"], "г")
        ranged = tunhrum.parse_recipe_ingredient("лимоны - 1-2 шт.")
        self.assertEqual(ranged["quantity"], 2)
        self.assertTrue(tunhrum.recipe_names_match("яблоки кисло-сладкие", "яблоко"))
        self.assertFalse(tunhrum.recipe_names_match("перец черный", "перец сладкий"))

    def test_explicit_cooking_time_is_extracted_without_guessing(self):
        self.assertEqual(
            tunhrum.extract_explicit_recipe_time("Время приготовления: 1 час 20 минут"),
            80,
        )
        self.assertEqual(
            tunhrum.extract_explicit_recipe_time("Общее время — 25 мин."),
            25,
        )
        self.assertIsNone(tunhrum.extract_explicit_recipe_time("Запекайте 25 минут"))

    def test_inventory_quantity_conversion_and_expired_products(self):
        connection = self.get_connection()
        inventory = tunhrum.load_recipe_inventory(connection, self.user_id)
        connection.close()
        selected = [
            {
                "id": item["id"],
                "name": item["name"],
                "quantity": item["quantity"],
                "unit": item["unit"],
                "days_left": item["days_left"],
            }
            for item in inventory
            if item["selectable"]
        ]
        recipe = {
            "name": "овсяные хлопья",
            "quantity": 100,
            "unit": "г",
            "optional": False,
            "raw": "овсяные хлопья - 100 г",
        }
        comparison = tunhrum.compare_recipe_ingredients([recipe], selected)
        self.assertEqual(comparison["match_percent"], 100)
        self.assertEqual(comparison["missing_items"][0]["shortage"], 20)
        self.assertTrue(all(item["selectable"] for item in inventory if item["name"] != "масло"))
        self.assertFalse(next(item for item in inventory if item["name"] == "масло")["selectable"])

    def test_repeated_ingredient_quantities_are_combined(self):
        comparison = tunhrum.compare_recipe_ingredients([
            {
                "name": "овсяные хлопья",
                "quantity": 100,
                "unit": "г",
                "optional": False,
                "raw": "100 г",
            },
            {
                "name": "овсяные хлопья",
                "quantity": 50,
                "unit": "г",
                "optional": False,
                "raw": "50 г",
            },
        ], [{
            "id": 1,
            "name": "овсяные хлопья",
            "quantity": 0.1,
            "unit": "kg",
            "days_left": None,
        }])
        self.assertEqual(comparison["total_count"], 1)
        self.assertEqual(comparison["missing_items"][0]["shortage"], 50)

    def test_recipe_detail_is_user_scoped(self):
        recipes_page = self.client.get("/recipes")
        self.assertEqual(recipes_page.status_code, 200)

        response = self.client.get("/what-to-cook")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Овсяная каша", response.get_data(as_text=True))
        self.assertIn("Не хватает", response.get_data(as_text=True))
        self.assertNotIn("Чужой рецепт", response.get_data(as_text=True))
        self.assertNotIn("секретный ингредиент", response.get_data(as_text=True))

        detail = self.client.get(
            f"/what-to-cook/recipe/recipes/{self.imported_recipe_id}"
            f"?product_ids={self.oats_product_id}&product_ids={self.milk_product_id}"
        )
        self.assertEqual(detail.status_code, 200)
        self.assertIn("Не хватает 20.0 г", detail.get_data(as_text=True))

        private_detail = self.client.get(
            f"/what-to-cook/recipe/recipes/{self.private_recipe_id}"
        )
        self.assertEqual(private_detail.status_code, 404)

    def test_missing_items_are_added_once_and_plan_is_user_scoped(self):
        self.client.get("/what-to-cook")
        token = self.csrf_token()
        shopping_url = (
            f"/what-to-cook/recipe/recipes/{self.imported_recipe_id}/shopping"
        )
        data = {
            "csrf_token": token,
            "product_ids": [str(self.oats_product_id), str(self.milk_product_id)],
        }
        self.assertEqual(self.client.post(shopping_url, data=data).status_code, 302)
        self.assertEqual(self.client.post(shopping_url, data=data).status_code, 302)

        connection = self.get_connection()
        shopping_rows = connection.execute(
            "SELECT name, quantity, unit FROM shopping_list WHERE user_id = ?",
            (self.user_id,),
        ).fetchall()
        self.assertEqual(len(shopping_rows), 1)
        self.assertEqual(shopping_rows[0]["name"], "овсяные хлопья")
        self.assertEqual(shopping_rows[0]["quantity"], 20)

        other_plan = connection.execute("""
            INSERT INTO meal_plan
            (user_id, recipe_source, recipe_id, recipe_title, planned_for, meal_type, created_at)
            VALUES (?, 'recipes', ?, 'Private plan', ?, 'dinner', ?)
        """, (
            self.other_user_id,
            self.private_recipe_id,
            (date.today() + timedelta(days=2)).isoformat(),
            datetime_value(),
        ))
        other_plan_id = other_plan.lastrowid
        connection.commit()
        connection.close()

        plan_response = self.client.post(
            f"/what-to-cook/recipe/recipes/{self.imported_recipe_id}/plan",
            data={
                "csrf_token": token,
                "planned_for": (date.today() + timedelta(days=1)).isoformat(),
                "meal_type": "dinner",
            },
        )
        self.assertEqual(plan_response.status_code, 302)
        duplicate_plan_response = self.client.post(
            f"/what-to-cook/recipe/recipes/{self.imported_recipe_id}/plan",
            data={
                "csrf_token": token,
                "planned_for": (date.today() + timedelta(days=1)).isoformat(),
                "meal_type": "dinner",
            },
        )
        self.assertEqual(duplicate_plan_response.status_code, 302)
        analytics_response = self.client.get("/analytics")
        self.assertEqual(analytics_response.status_code, 200)
        self.assertIn("Овсяная каша", analytics_response.get_data(as_text=True))

        delete_response = self.client.post(
            f"/meal-plan/{other_plan_id}/delete",
            data={"csrf_token": token},
        )
        self.assertEqual(delete_response.status_code, 302)
        connection = self.get_connection()
        self.assertIsNotNone(connection.execute(
            "SELECT id FROM meal_plan WHERE id = ? AND user_id = ?",
            (other_plan_id, self.other_user_id),
        ).fetchone())
        self.assertEqual(connection.execute(
            "SELECT COUNT(*) FROM meal_plan WHERE user_id = ?",
            (self.user_id,),
        ).fetchone()[0], 1)
        connection.close()


def datetime_value():
    return date.today().isoformat()


if __name__ == "__main__":
    unittest.main()
