from django.urls import path
from . import views

urlpatterns = [
    path('', views.run_list, name='analysis_run_list'),
    path('new/', views.run_new, name='analysis_run_new'),
    path('<int:pk>/', views.run_detail, name='analysis_run_detail'),
    path('suggestion/<int:pk>/accept/', views.suggestion_accept, name='analysis_suggestion_accept'),
    path('suggestion/<int:pk>/reject/', views.suggestion_reject, name='analysis_suggestion_reject'),
    path('post-mortem/run/<int:pk>/', views.post_mortem_run, name='analysis_post_mortem_run'),
    path('follow-up/run/<int:pk>/', views.followup_run, name='analysis_followup_run'),
    path('follow-up/<int:pk>/sent/', views.followup_mark_sent, name='analysis_followup_sent'),
    path('follow-up/<int:pk>/dismiss/', views.followup_dismiss, name='analysis_followup_dismiss'),
    path('deletion-request/<int:pk>/sent/', views.deletion_request_sent, name='analysis_deletion_request_sent'),
    path('deletion-request/<int:pk>/send/<str:kind>/', views.deletion_request_send, name='analysis_deletion_request_send'),
    path('candidate-profile/', views.candidate_profile_list, name='analysis_candidate_profile_list'),
    path('candidate-profile/new/', views.candidate_profile_new, name='analysis_candidate_profile_new'),
    path(
        'candidate-profile/<int:pk>/', views.candidate_profile_detail,
        name='analysis_candidate_profile_detail',
    ),
]
