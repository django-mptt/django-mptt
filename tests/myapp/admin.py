from django.contrib import admin
from myapp.models import Category, Person, UUIDNode

from mptt.admin import DraggableMPTTAdmin, MPTTModelAdmin


@admin.register(Category)
class CategoryAdmin(MPTTModelAdmin):
    pass


admin.site.register(Person, DraggableMPTTAdmin)
admin.site.register(UUIDNode, DraggableMPTTAdmin)
