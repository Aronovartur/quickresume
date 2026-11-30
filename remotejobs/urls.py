from django.urls import path

from . import views

urlpatterns = [
    path('', views.posting_list, name='remotejobs_posting_list'),
    path('<int:pk>/', views.posting_detail, name='remotejobs_posting_detail'),
    path('<int:pk>/assess/', views.assess_posting, name='remotejobs_posting_assess'),
    path('<int:pk>/import/', views.create_job_description_from_posting, name='remotejobs_posting_import'),
    path('run/', views.queue_run, name='remotejobs_run_queue'),
    path('run/<int:pk>/cancel/', views.cancel_queued_run, name='remotejobs_run_cancel'),
]
