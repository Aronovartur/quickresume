from django.contrib import admin

from .models import GovJobPosting


@admin.register(GovJobPosting)
class GovJobPostingAdmin(admin.ModelAdmin):
    list_display = (
        'title', 'source', 'external_id', 'department_or_ministry',
        'city', 'apply_by', 'listing_type', 'is_active', 'fed_to_quickresume',
        'last_seen_at',
    )
    list_filter = (
        'source', 'listing_type', 'is_active', 'fed_to_quickresume', 'region',
        'language_requirement',
    )
    search_fields = ('title', 'external_id', 'department_or_ministry', 'division', 'city')
    readonly_fields = ('scraped_at',)
    date_hierarchy = 'scraped_at'
    actions = ('mark_unfed',)

    @admin.action(description='Mark selected postings as not yet fed to QuickResume')
    def mark_unfed(self, request, queryset):
        updated = queryset.update(fed_to_quickresume=False)
        self.message_user(request, f'{updated} posting(s) queued for QuickResume again.')
