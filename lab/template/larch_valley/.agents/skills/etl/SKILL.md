---
name: etl
description: ETL и Airflow для задания Larch Valley.
---

# ETL и Airflow

ETL необязателен. Если нужен DAG, храните Python-файлы в `airflow/dags/`, проект dbt — в `dbt/`.
Синтаксис отдельного DAG можно проверить без импорта Airflow:

~~~bash
python3 - <<'PYTHON'
import ast
from pathlib import Path
for path in Path("airflow/dags").rglob("*.py"):
    ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
print("DAG syntax OK")
PYTHON
~~~

Это не проверяет импорты и выполнение DAG. После deploy сверьте SHA, откройте `/airflow/` с
реквизитами страницы, проверьте ошибки импорта и логи задач в UI. Не ищите SSH/Docker и не
устанавливайте локальный Airflow. Документированной кандидатской CLI-команды запуска dbt пока
нет: не выдавайте `dbt build` за доступный контракт. При необходимости уточните запуск у заказчика.
