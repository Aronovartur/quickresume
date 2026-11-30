"""Structured text that also works with existing SQL_ASCII installations."""
import json
from django.db import models


class JSONTextField(models.TextField):
    """Keep JSON as ASCII text; PostgreSQL JSONB cannot decode Unicode in SQL_ASCII."""
    def from_db_value(self, value, expression, connection):
        return self.to_python(value)

    def to_python(self, value):
        if value is None or isinstance(value, (dict, list)):
            return value
        return json.loads(value)

    def get_prep_value(self, value):
        return None if value is None else json.dumps(value, ensure_ascii=True)
