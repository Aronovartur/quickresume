from django.contrib import admin
from .models import JobSource, Company, Job, EnrichmentLog


@admin.register(JobSource)
class JobSourceAdmin(admin.ModelAdmin):
    list_display = ['name', 'base_url', 'owner', 'is_active', 'created_at']
    list_filter = ['is_active', 'owner']
    search_fields = ['name', 'base_url', 'notes']
    readonly_fields = ['created_at', 'updated_at']


@admin.register(Company)
class CompanyAdmin(admin.ModelAdmin):
    list_display = [
        'name', 'city', 'province', 'ats_type', 'enrichment_status', 'enrichment_attempts',
        'last_job_count', 'last_scraped_at',
    ]
    list_filter = ['enrichment_status', 'ats_type']
    search_fields = ['name', 'greenhouse_token', 'website_url']
    readonly_fields = [
        'enrichment_attempts', 'last_enriched_at', 'last_scraped_at',
        'last_job_count', 'consecutive_zero_scrapes', 'created_at', 'updated_at',
    ]


@admin.register(Job)
class JobAdmin(admin.ModelAdmin):
    list_display = [
        'title', 'company', 'source', 'location', 'work_mode', 'pay_min', 'pay_max',
        'location_matches_company', 'last_seen_at',
    ]
    list_filter = ['source', 'work_mode', 'compensation_type', 'location_matches_company', 'company']
    search_fields = ['title', 'location', 'external_id']
    readonly_fields = ['first_seen_at', 'last_seen_at']


@admin.register(EnrichmentLog)
class EnrichmentLogAdmin(admin.ModelAdmin):
    list_display = ['company', 'old_status', 'new_status', 'created_at']
    list_filter = ['old_status', 'new_status']
    search_fields = ['company__name', 'reason']
    readonly_fields = ['company', 'old_status', 'new_status', 'reason', 'created_at']
