"""The test app's configuration: its label is the prefix of the tables the Django tests own (tests/README.md), so a model
that declares no table of its own (`Novel`, whose Meta could not subclass its parent's) is named alike."""

from django.apps import AppConfig


class DjangoAppConfig(AppConfig):
    name = 'tests.djangoapp'
    label = 'dtb_test_dj'
