"""Migração leve: acrescenta colunas novas em tabelas já existentes.

`create_all` só cria tabelas que faltam. Quando uma versão nova adiciona uma coluna a uma
tabela antiga, esta rotina emite `ALTER TABLE ... ADD COLUMN` (SQLite e PostgreSQL), sem
apagar nem mover dados. Só acrescenta; nunca remove nem altera colunas.
"""

from __future__ import annotations

import logging

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.schema import CreateColumn

from .db import Base

log = logging.getLogger(__name__)


def add_missing_columns(engine: Engine) -> list[str]:
    added: list[str] = []
    inspector = inspect(engine)
    for table in Base.metadata.sorted_tables:
        if not inspector.has_table(table.name):
            continue
        existing = {c["name"] for c in inspector.get_columns(table.name)}
        for column in table.columns:
            if column.name in existing:
                continue
            if column.primary_key:
                continue
            ddl = str(CreateColumn(column).compile(dialect=engine.dialect))
            if not column.nullable and column.server_default is None:
                # sem valor padrão no banco a coluna NOT NULL não entra em tabela com dados
                ddl = ddl.replace("NOT NULL", "").strip()
            statement = f"ALTER TABLE {engine.dialect.identifier_preparer.quote(table.name)} ADD COLUMN {ddl}"
            with engine.begin() as conn:
                conn.execute(text(statement))
            added.append(f"{table.name}.{column.name}")
            log.info("Migração: coluna %s.%s criada", table.name, column.name)
    return added
