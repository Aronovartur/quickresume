from django.contrib import admin

from .models import RemoteJobPosting


@admin.register(RemoteJobPosting)
class RemoteJobPostingAdmin(admin.ModelAdmin):
    list_display = (
        'title', 'company_name', 'category', 'job_type', 'candidate_required_location',
        'published_at', 'is_active', 'fed_to_quickresume', 'last_seen_at',
    )
    list_filter = ('category', 'job_type', 'is_active', 'fed_to_quickresume')
    search_fields = ('title', 'external_id', 'company_name', 'candidate_required_location')
    readonly_fields = ('scraped_at',)
    date_hierarchy = 'scraped_at'
    actions = ('mark_unfed',)

    @admin.action(description='Mark selected postings as not yet imported')
    def mark_unfed(self, request, queryset):
        updated = queryset.update(fed_to_quickresume=False)
        self.message_user(request, f'{updated} posting(s) marked as not imported.')
