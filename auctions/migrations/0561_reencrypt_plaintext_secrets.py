"""Encrypt any value an encrypted field still stores as plaintext.

0208 turned SquareSeller's tokens into encrypted fields without re-saving the rows, so a token
saved before it and never refreshed is still plaintext. django-encrypted-model-fields 0.6 reads
such a value back as-is; 0.7 and later raise DecryptionError. This walks every encrypted column in
every model, reading and writing raw SQL with its own Fernet so neither the field class nor the
library's internals are involved, and encrypts whatever doesn't decrypt. An encrypted value is left
alone, so running it again changes nothing.

A value shaped like a Fernet token that the configured key can't open is set to NULL: encrypting
it would bury it under a second layer, 0.6 handed it to the integration as a garbage token anyway,
and 0.7+ would refuse to load the whole row. The owner reconnects that integration.
"""

import base64

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from django.conf import settings
from django.db import migrations


def crypter():
    keys = settings.FIELD_ENCRYPTION_KEY
    return MultiFernet([Fernet(key) for key in (keys if isinstance(keys, (list, tuple)) else [keys])])


def looks_like_fernet_token(value):
    """True if value has a Fernet token's shape: urlsafe base64 starting with version byte 0x80."""
    try:
        data = base64.urlsafe_b64decode(value.encode("ascii"))
    except (ValueError, UnicodeEncodeError):
        return False
    ciphertext = len(data) - (1 + 8 + 16 + 32)
    return bool(data) and data[0] == 0x80 and ciphertext >= 16 and ciphertext % 16 == 0


def encrypted_columns(apps):
    for model in apps.get_models():
        if model._meta.proxy or not model._meta.managed:
            continue
        for field in model._meta.local_fields:
            if type(field).__module__ == "encrypted_model_fields.fields":
                yield model, field


def reencrypt_plaintext(apps, schema_editor):
    connection = schema_editor.connection
    quote = connection.ops.quote_name
    fernet = crypter()
    for model, field in encrypted_columns(apps):
        table, column, pk = quote(model._meta.db_table), quote(field.column), quote(model._meta.pk.column)
        with connection.cursor() as cursor:
            cursor.execute(f"SELECT {pk}, {column} FROM {table} WHERE {column} IS NOT NULL")  # noqa: S608
            rows = cursor.fetchall()
        for row_pk, value in rows:
            if isinstance(value, bytes):
                value = value.decode("utf-8")
            try:
                fernet.decrypt(value.encode("utf-8"))
                continue
            except InvalidToken:
                pass
            if looks_like_fernet_token(value):
                new_value = None
                print(f"\n  {model._meta.label}.{field.name} pk={row_pk}: undecryptable, cleared")  # noqa: T201
            else:
                new_value = fernet.encrypt(value.encode("utf-8")).decode("utf-8")
            with connection.cursor() as cursor:
                # Only if nothing rewrote the row since it was read.
                cursor.execute(
                    f"UPDATE {table} SET {column} = %s WHERE {pk} = %s AND {column} = %s",  # noqa: S608
                    [new_value, row_pk, value],
                )


class Migration(migrations.Migration):
    dependencies = [
        ("auctions", "0560_club_donation_sponsors_embed"),
    ]

    operations = [
        migrations.RunPython(reencrypt_plaintext, migrations.RunPython.noop),
    ]
