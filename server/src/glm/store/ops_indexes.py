"""Dictionary audit for child-side foreign-key indexes, including feature tables."""

from typing import Any

from glm.db.sql import Connection, rows


async def unindexed_foreign_keys(conn: Connection) -> list[dict[str, Any]]:
    return await rows(
        conn,
        """select c.constraint_name, c.table_name,
        listagg(cc.column_name, ',') within group (order by cc.position) columns
        from user_constraints c join user_cons_columns cc
          on cc.constraint_name=c.constraint_name
        where c.constraint_type='R' and not exists (
          select 1 from user_indexes i where i.table_name=c.table_name
          and i.status='VALID' and i.visibility='VISIBLE'
          and not exists (
            select 1 from user_cons_columns f where f.constraint_name=c.constraint_name
            and not exists (
              select 1 from user_ind_columns ic where ic.index_name=i.index_name
              and ic.column_position=f.position and ic.column_name=f.column_name)))
        group by c.constraint_name,c.table_name order by c.table_name,c.constraint_name""",
    )
