from django.db import models


class EnumField(models.CharField):
    """A PostgreSQL enum created by migration 0002."""
    def __init__(self, enum_name, **kwargs):
        self.enum_name = enum_name
        super().__init__(**kwargs)

    def db_type(self, connection):
        return self.enum_name

    def deconstruct(self):
        name, path, args, kwargs = super().deconstruct()
        kwargs["enum_name"] = self.enum_name
        return name, path, args, kwargs
