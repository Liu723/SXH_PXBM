"""`auth_user.username` 与 `enroll_account_alias.old_account` 改成二进制排序规则。

口径：老系统 Oracle 用二进制比较账号（`where zh = ? and mm = ?` 区分大小写），
新系统的用户名必须与之一致——否则 `ABC` 与 `abc` 会被并成一个账号、登录时也不区分大小写。

Django 不支持字段级 `COLLATE`，所以直接改列（`MODIFY COLUMN` 保留原类型、非空与唯一索引；
`auth_user.username` 的唯一索引落库后复核仍在位）。只在 MySQL 上执行，SQLite 单测直接跳过
（SQLite 的 `BINARY` 排序本来就区分大小写）。

回退：把两列改回库默认的 `utf8mb4_0900_ai_ci`（大小写不敏感）；DDL 隐式提交，回退只改排序规则、不动数据。
"""

from django.conf import settings
from django.db import migrations

BINARY_COLLATION = "utf8mb4_bin"
DEFAULT_COLLATION = "utf8mb4_0900_ai_ci"

COLUMNS = (
    ("auth_user", "username", "varchar(150)"),
    ("enroll_account_alias", "old_account", "varchar(60)"),
)


def _alter(schema_editor, collation: str) -> None:
    if schema_editor.connection.vendor != "mysql":
        return
    for table, column, column_type in COLUMNS:
        schema_editor.execute(
            f"ALTER TABLE `{table}` MODIFY COLUMN `{column}` "
            f"{column_type} COLLATE {collation} NOT NULL"
        )


def forwards(apps, schema_editor):
    _alter(schema_editor, BINARY_COLLATION)


def backwards(apps, schema_editor):
    _alter(schema_editor, DEFAULT_COLLATION)


class Migration(migrations.Migration):

    # MySQL 的 ALTER TABLE 隐式提交，进不了事务
    atomic = False

    dependencies = [
        ("enrollment", "0022_account_alias_and_state"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]
