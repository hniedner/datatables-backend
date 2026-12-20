"""The models of tests/test_django.py. Their tables are created and dropped by its `books` fixture, not by migrations."""

from typing import Any
from typing import ClassVar

from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.fields import GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.db import models


class Author(models.Model):
    name = models.CharField(max_length=50)

    objects: ClassVar[models.Manager['Author']] = models.Manager()

    class Meta:
        db_table = 'dtb_test_dj_author'


class Profile(models.Model):
    """An author's profile, one to one: a path across it never repeats an author."""

    author = models.OneToOneField(Author, on_delete=models.CASCADE)
    city = models.CharField(max_length=50)

    objects: ClassVar[models.Manager['Profile']] = models.Manager()

    class Meta:
        db_table = 'dtb_test_dj_profile'


class Shelf(models.Model):
    name = models.CharField(max_length=50)

    objects: ClassVar[models.Manager['Shelf']] = models.Manager()

    class Meta:
        db_table = 'dtb_test_dj_shelf'


class Note(models.Model):
    """A note on any object, through a generic foreign key: Book reaches its notes through a GenericRelation."""

    text = models.CharField(max_length=50)
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    object_id = models.PositiveIntegerField()
    content_object = GenericForeignKey('content_type', 'object_id')

    objects: ClassVar[models.Manager['Note']] = models.Manager()

    class Meta:
        db_table = 'dtb_test_dj_note'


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
    shelves = models.ManyToManyField(Shelf, through='Placement')
    notes = GenericRelation(Note)
    meta = models.JSONField(null=True)
    code = UpperField(max_length=10, null=True)
    lower_code = LowerUpper(max_length=10, null=True)
    took = models.DurationField(null=True)
    blob = models.BinaryField(null=True)
    ref = models.UUIDField(null=True)

    objects: ClassVar[models.Manager['Book']] = models.Manager()
    in_print_books: ClassVar[InPrintManager] = InPrintManager()

    class Meta:
        db_table = 'dtb_test_dj_book'


class Placement(models.Model):
    """A book on a shelf: the `through` model of Book.shelves."""

    book = models.ForeignKey(Book, on_delete=models.CASCADE)
    shelf = models.ForeignKey(Shelf, on_delete=models.CASCADE)
    position = models.IntegerField()

    objects: ClassVar[models.Manager['Placement']] = models.Manager()

    class Meta:
        db_table = 'dtb_test_dj_placement'


class Novel(Book):
    """A book of a kind, by multi-table inheritance: its rows join the book's own."""

    genre = models.CharField(max_length=50)  # its table is the app label's dtb_test_dj_novel (apps.py)


class RefRow(models.Model):
    """The reference property's table (tests/test_reference_properties.py, `reference_rows`), which its fixture creates
    and fills through SQLAlchemy: the property answers each request through DjangoTable over it too."""

    id = models.IntegerField(primary_key=True)
    s = models.CharField(max_length=20, null=True)
    t = models.CharField(max_length=20, null=True)
    n = models.BigIntegerField(null=True)
    d = models.DateField(null=True)
    b = models.BooleanField(null=True)
    m = models.DecimalField(max_digits=20, decimal_places=2, null=True)

    objects: ClassVar[models.Manager['RefRow']] = models.Manager()

    class Meta:
        managed = False
        db_table = 'dtb_test_tags'


class VectorField(models.Field):  # pyright: ignore[reportMissingTypeArgument]  # a column type only, never read
    """A pgvector `vector(n)` column without pgvector's Python package (PRD-D25 needs none): the type its table has.
    Like pgvector-python's `VectorField`, it converts what it reads in Python (`from_db_value`), which DjangoTable
    refuses for a column's value; search by meaning never selects the vector as a value, so it must take this field."""

    def __init__(self, *args: Any, dimensions: int = 3, **kwargs: Any) -> None:
        self.dimensions = dimensions
        super().__init__(*args, **kwargs)

    def db_type(self, connection: Any) -> str:
        return f'vector({self.dimensions})'

    def from_db_value(self, value: str | None, expression: Any, connection: Any) -> list[float] | None:
        """pgvector's text (`[1,2,3]`) as numbers, as pgvector-python's field reads it."""
        return None if value is None else [float(each) for each in value.strip('[]').split(',')]


class VecItem(models.Model):
    """The table of tests/test_sql_vector.py, `dtb_test_vec_items`, which its tests create through SQLAlchemy:
    DjangoTable answers a query vector over it as SQLTable does (#573)."""

    id = models.IntegerField(primary_key=True)
    label = models.CharField(max_length=20, null=True)
    team = models.CharField(max_length=10, null=True)
    active = models.BooleanField(null=True)
    v = VectorField(null=True)

    objects: ClassVar[models.Manager['VecItem']] = models.Manager()

    class Meta:
        managed = False
        db_table = 'dtb_test_vec_items'


class VecColumnItem(models.Model):
    """`dtb_test_vec_items` as the declaration check's tests of tests/test_sql_vector.py create it (`created`), its
    vector column `embedding` read by a field of another name, `meaning` (`db_column`): DjangoTable's check looks the
    column up by the name the database has (#587)."""

    id = models.IntegerField(primary_key=True)
    label = models.CharField(max_length=20, null=True)
    team = models.CharField(max_length=10, null=True)
    meaning = VectorField(db_column='embedding', null=True)

    objects: ClassVar[models.Manager['VecColumnItem']] = models.Manager()

    class Meta:
        managed = False
        db_table = 'dtb_test_vec_items'


class VecLink(models.Model):
    """A row that reaches a `VecColumnItem` by a forward relation, over `dtb_test_vec_keys` as the test of a forward
    path in tests/test_sql_vector.py creates it: a vector field across a path is checked by no table (#587)."""

    id = models.IntegerField(primary_key=True)
    item = models.ForeignKey(VecColumnItem, on_delete=models.DO_NOTHING, null=True)

    objects: ClassVar[models.Manager['VecLink']] = models.Manager()

    class Meta:
        managed = False
        db_table = 'dtb_test_vec_keys'


class VecQuotedItem(models.Model):
    """`VecColumnItem` named by a `db_table` that is quoted already, Django's way to name a schema
    (`'public"."dtb_test_vec_items'`): DjangoTable's check cannot name such a table and says so (#587)."""

    id = models.IntegerField(primary_key=True)
    meaning = VectorField(db_column='embedding', null=True)

    objects: ClassVar[models.Manager['VecQuotedItem']] = models.Manager()

    class Meta:
        managed = False
        db_table = 'public"."dtb_test_vec_items'


class Member(models.Model):
    """The model of docs/django.md's view, which tests/test_recipes.py runs."""

    email = models.EmailField()
    joined = models.DateField()
    is_active = models.BooleanField(default=True)

    objects: ClassVar[models.Manager['Member']] = models.Manager()

    class Meta:
        db_table = 'dtb_test_dj_member'


class Ghost(models.Model):
    """A model whose table is never created: a fetch over it fails at the database."""

    name = models.CharField(max_length=50)

    objects: ClassVar[models.Manager['Ghost']] = models.Manager()

    class Meta:
        managed = False
        db_table = 'dtb_test_dj_ghost'
