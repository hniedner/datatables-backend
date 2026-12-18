"""The models of tests/test_django.py. Their tables are created and dropped by its `books` fixture, not by migrations."""

from typing import Any
from typing import ClassVar

from django.db import models


class Author(models.Model):
    name = models.CharField(max_length=50)

    objects: ClassVar[models.Manager['Author']] = models.Manager()

    class Meta:
        db_table = 'dtb_test_dj_author'


class Tag(models.Model):
    name = models.CharField(max_length=50)

    objects: ClassVar[models.Manager['Tag']] = models.Manager()

    class Meta:
        db_table = 'dtb_test_dj_tag'


class UpperField(models.CharField):
    """A field with a converter of its own, as a custom or an encrypted field has: Django runs `from_db_value` on each
    value it reads, SQL that DjangoTable runs does not."""

    def from_db_value(self, value: str | None, expression: Any, connection: Any) -> str | None:
        return None if value is None else value.upper()


class LowerUpper(UpperField):
    """A field that inherits its converter: its own class defines no `from_db_value`, its parent does."""


class InPrintManager(models.Manager['Book']):
    """A manager that limits the rows, as a manager or a permission QuerySet of an app does."""

    def get_queryset(self) -> models.QuerySet['Book']:
        return super().get_queryset().filter(in_print=True)


class Book(models.Model):
    title = models.CharField(max_length=80)
    author = models.ForeignKey(Author, on_delete=models.CASCADE, null=True)
    price = models.DecimalField(max_digits=10, decimal_places=2, null=True)
    published = models.DateField(null=True)
    stamped = models.DateTimeField(null=True)
    in_print = models.BooleanField(null=True)
    pages = models.IntegerField(null=True)
    tags = models.ManyToManyField(Tag)
    meta = models.JSONField(null=True)
    code = UpperField(max_length=10, null=True)
    lower_code = LowerUpper(max_length=10, null=True)
    took = models.DurationField(null=True)
    blob = models.BinaryField(null=True)

    objects: ClassVar[models.Manager['Book']] = models.Manager()
    in_print_books: ClassVar[InPrintManager] = InPrintManager()

    class Meta:
        db_table = 'dtb_test_dj_book'


class Ghost(models.Model):
    """A model whose table is never created: a fetch over it fails at the database."""

    name = models.CharField(max_length=50)

    objects: ClassVar[models.Manager['Ghost']] = models.Manager()

    class Meta:
        managed = False
        db_table = 'dtb_test_dj_ghost'
