from django.contrib import admin

from .models import Accomplishment, AccomplishmentVariant, FactBaseImport, FactItem, FactJob

for model in (FactBaseImport, FactJob, Accomplishment, AccomplishmentVariant, FactItem):
    admin.site.register(model)
