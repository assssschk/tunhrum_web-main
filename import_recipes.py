import sqlite3
import pandas as pd
import os

print("Начинаю импорт рецептов в базу данных...")

# 1. Подключаемся к базе
db_name = 'tunhrum.db' 
if os.path.exists('instance/tunhrum.db'):
    db_name = 'instance/tunhrum.db'

conn = sqlite3.connect(db_name)
cursor = conn.cursor()

# 2. Не смешиваем импорт с таблицей, где обязательна привязка к пользователю
recipe_columns = list(cursor.execute('PRAGMA table_info(recipes)'))
user_id_column = next((column for column in recipe_columns if column[1] == 'user_id'), None)
recipe_table = 'imported_recipes' if user_id_column and user_id_column[3] else 'recipes'

if recipe_table == 'recipes':
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS recipes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            name TEXT NOT NULL DEFAULT '',
            description TEXT DEFAULT '',
            is_public INTEGER NOT NULL DEFAULT 0,
            category TEXT DEFAULT 'Другое',
            shelf_life_days INTEGER NOT NULL DEFAULT 3,
            title TEXT,
            ingredients TEXT,
            instructions TEXT
        )
    ''')
    columns = {row[1] for row in cursor.execute('PRAGMA table_info(recipes)')}
    for column, definition in (
        ('user_id', 'INTEGER'),
        ('name', "TEXT NOT NULL DEFAULT ''"),
        ('description', "TEXT DEFAULT ''"),
        ('is_public', 'INTEGER NOT NULL DEFAULT 0'),
        ('category', "TEXT DEFAULT 'Другое'"),
        ('shelf_life_days', 'INTEGER NOT NULL DEFAULT 3'),
        ('title', 'TEXT'),
        ('ingredients', 'TEXT'),
        ('instructions', 'TEXT'),
    ):
        if column not in columns:
            cursor.execute(f'ALTER TABLE recipes ADD COLUMN {column} {definition}')
    cursor.execute("""
        UPDATE recipes
        SET name = title
        WHERE title IS NOT NULL AND (name IS NULL OR name = '')
    """)
else:
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS imported_recipes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT,
            ingredients TEXT,
            instructions TEXT
        )
    ''')

# 3. Читаем CSV
df = pd.read_csv('recipes.csv')

count = 0
for index, row in df.iterrows():
    # Из вывода ошибки мы знаем точные названия колонок: title, ingredients, recipe
    title = str(row['title'])
    ingredients = str(row['ingredients'])
    instructions = str(row['recipe'])
    
    # Ограничим длину текста, чтобы база не разбухла (первые 2000 символов)
    if len(instructions) > 2000:
        instructions = instructions[:2000] + "..."
        
    name_column = ', name' if recipe_table == 'recipes' else ''
    name_value = ', ?' if recipe_table == 'recipes' else ''
    values = (title, ingredients, instructions, title) if recipe_table == 'recipes' else (title, ingredients, instructions)
    cursor.execute(f"""
        INSERT INTO {recipe_table} (title, ingredients, instructions{name_column})
        SELECT ?, ?, ?{name_value}
        WHERE NOT EXISTS (
            SELECT 1 FROM {recipe_table}
            WHERE title IS ? AND ingredients IS ? AND instructions IS ?
        )
    """, values + (title, ingredients, instructions))
    count += cursor.rowcount

conn.commit()
conn.close()
print(f"Успех! Загружено {count} рецептов в базу данных.")