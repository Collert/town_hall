from django.contrib import admin
from jobs.models import Role, RoleCertificateRequirement, RoleTrainingRequirement, Shift


class RoleCertificateRequirementInline(admin.TabularInline):
    model = RoleCertificateRequirement
    extra = 1


class RoleTrainingRequirementInline(admin.TabularInline):
    model = RoleTrainingRequirement
    extra = 1


class RoleAdmin(admin.ModelAdmin):
    inlines = [RoleTrainingRequirementInline, RoleCertificateRequirementInline]


@admin.register(Shift)
class ShiftAdmin(admin.ModelAdmin):
    list_display = ('__str__', 'start_time', 'end_time')


admin.site.register(Role, RoleAdmin)