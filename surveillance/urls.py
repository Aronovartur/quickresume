from django.urls import path
from . import views

urlpatterns = [
    path('', views.source_list, name='surveillance_source_list'),
    path('create/', views.source_create, name='surveillance_source_create'),
    path('<int:pk>/edit/', views.source_edit, name='surveillance_source_edit'),
    path('<int:pk>/delete/', views.source_delete, name='surveillance_source_delete'),

    path('companies/', views.company_list, name='surveillance_company_list'),
    path('companies/create/', views.company_create, name='surveillance_company_create'),
    path('companies/bulk-add/', views.company_bulk_create, name='surveillance_company_bulk_create'),
    path('companies/import-csv/', views.company_import_csv, name='surveillance_company_import_csv'),
    path('companies/export-json/', views.company_export_json, name='surveillance_company_export_json'),
    path('companies/import-json/', views.company_import_json, name='surveillance_company_import_json'),
    path('companies/llm-enrich/', views.company_llm_enrich_bulk, name='surveillance_company_llm_enrich_bulk'),
    path('companies/enrich-llm/', views.company_enrich_llm_bulk, name='surveillance_company_enrich_llm_bulk'),
    path('companies/<int:pk>/enrich-llm/', views.company_enrich_llm_now, name='surveillance_company_enrich_llm_now'),
    path('companies/migrate-from-applications/', views.company_migrate_from_applications, name='surveillance_company_migrate_from_applications'),
    path('companies/scrape-bulk/', views.company_scrape_bulk, name='surveillance_company_scrape_bulk'),
    path('companies/<int:pk>/', views.company_detail, name='surveillance_company_detail'),
    path('companies/<int:pk>/edit/', views.company_edit, name='surveillance_company_edit'),
    path('companies/<int:pk>/careers-url/', views.company_set_careers_url, name='surveillance_company_set_careers_url'),
    path('companies/<int:pk>/scrape-now/', views.company_scrape_now, name='surveillance_company_scrape_now'),
    path('companies/<int:pk>/enrich-now/', views.company_enrich_now, name='surveillance_company_enrich_now'),
    path('companies/<int:pk>/delete/', views.company_delete, name='surveillance_company_delete'),
    path('companies/<int:pk>/lock-toggle/', views.company_lock_toggle, name='surveillance_company_lock_toggle'),
    path('companies/<int:pk>/set-status/', views.company_set_status, name='surveillance_company_set_status'),
    # Discover via AI (prompt -> search -> DeepSeek-identify) is disconnected — no longer
    # how this app finds companies (see company_bulk_create + enrich_companies_via_brave
    # instead). Views/forms/templates/model are left in place, just unreachable, so past
    # CompanyDiscoveryRequest history isn't lost and this is easy to re-enable if wanted.

    path('jobs/', views.job_list, name='surveillance_job_list'),
    path('jobs/<int:pk>/', views.job_detail, name='surveillance_job_detail'),
    path('jobs/<int:pk>/create-job-description/', views.create_job_description_from_job, name='surveillance_job_create_jd'),

    path('cron/', views.cron_dashboard, name='surveillance_cron_dashboard'),
    path('cron/status/', views.cron_status, name='surveillance_cron_status'),
    path('cron/<str:command_name>/trigger/', views.cron_trigger, name='surveillance_cron_trigger'),
    path('cron/<int:pk>/stop/', views.cron_stop, name='surveillance_cron_stop'),
    path('cron/<int:pk>/force-reset/', views.cron_force_reset, name='surveillance_cron_force_reset'),
]
