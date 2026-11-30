from django.urls import path
from . import views

urlpatterns = [
    path('', views.dashboard, name='eval_dashboard'),
    path('<int:pk>/', views.dashboard, name='eval_run_detail'),
]
