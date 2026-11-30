from django.urls import path

from . import views

urlpatterns = [
    path('', views.interview_list, name='interview_list'),
    path('record/', views.interview_record, name='interview_record'),
    path('upload/', views.interview_upload, name='interview_upload'),
    path('setup/', views.interview_setup, name='interview_setup'),
    path('start/', views.interview_start, name='interview_start'),
    path('<int:pk>/', views.interview_detail, name='interview_detail'),
    path('<int:pk>/chunk/', views.interview_chunk, name='interview_chunk'),
    path('<int:pk>/finish/', views.interview_finish, name='interview_finish'),
    path('<int:pk>/status/', views.interview_status, name='interview_status'),
    path('<int:pk>/audio/<str:speaker>/', views.interview_audio, name='interview_audio'),
    path('<int:pk>/transcript.txt', views.interview_transcript_txt, name='interview_transcript_txt'),
    path('<int:pk>/edit/', views.interview_update, name='interview_update'),
    path('<int:pk>/retranscribe/', views.interview_retranscribe, name='interview_retranscribe'),
    path('<int:pk>/recover/', views.interview_recover, name='interview_recover'),
    path('<int:pk>/delete/', views.interview_delete, name='interview_delete'),
]
