import os
import pandas as pd

print("--- СТАРТ РАБОТЫ ---")

# Имя файла (проверь, чтобы оно совпадало с твоим!)
parquet_file = 'train-00000-of-00001.parquet'

if not os.path.exists(parquet_file):
    print(f"ОШИБКА: Файл '{parquet_file}' не найден в этой папке!")
    print(f"Текущая папка: {os.getcwd()}")
else:
    print("Файл найден. Начинаю чтение...")
    try:
        # Читаем файл
        df = pd.read_parquet(parquet_file)
        print(f"Успешно прочитано строк: {len(df)}")
        
        # Выводим названия колонок, чтобы мы поняли структуру
        print("Колонки в файле:", df.columns.tolist())
        
        # Берем первые 1000 рецептов и сохраняем в CSV
        df.head(1000).to_csv('recipes.csv', index=False, encoding='utf-8-sig')
        print("--- ГОТОВО! Файл recipes.csv создан ---")
    except Exception as e:
        print("ПРОИЗОШЛА ОШИБКА ПРИ ЧТЕНИИ:")
        print(e)