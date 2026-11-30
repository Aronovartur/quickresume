from django.urls import path

from . import views

urlpatterns = [
    path('', views.posting_list, name='govjobs_posting_list'),
    path('<int:pk>/', views.posting_detail, name='govjobs_posting_detail'),
    path('<int:pk>/assess/', views.assess_posting, name='govjobs_posting_assess'),
    path('<int:pk>/import/', views.create_job_description_from_posting, name='govjobs_posting_import'),
    path('run/', views.queue_run, name='govjobs_run_queue'),
    path('run/<int:pk>/cancel/', views.cancel_queued_run, name='govjobs_run_cancel'),
    path('api/capture/', views.capture, name='govjobs_capture'),
]
