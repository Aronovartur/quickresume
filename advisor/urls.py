from django.urls import path
from . import views

urlpatterns = [
    path('', views.session_list, name='advisor_session_list'),
    path('new/', views.session_new, name='advisor_session_new'),
    path('agent/', views.agent_page, name='advisor_agent'),
    path('agent/new/', views.agent_create, name='advisor_agent_create'),
    path('agent/<int:pk>/revoke/', views.agent_revoke, name='advisor_agent_revoke'),
    path('agent/<int:pk>/reenable/', views.agent_reenable, name='advisor_agent_reenable'),
    path('resume-edits/', views.resume_edits_page, name='advisor_resume_edits'),
    path('resume-edits/<int:pk>/<str:action>/', views.resume_edit_decide, name='advisor_resume_edit_decide'),
    path('<int:pk>/', views.chat, name='advisor_chat'),
    path('<int:pk>/send/', views.send_message, name='advisor_send_message'),
    path('<int:pk>/delete/', views.session_delete, name='advisor_session_delete'),
]
