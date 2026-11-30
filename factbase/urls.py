from django.urls import path

from . import views

app_name = 'factbase'

urlpatterns = [
    path('', views.home, name='home'),
    path('import/', views.import_start, name='import_start'),
    path('import/<int:pk>/', views.import_review, name='import_review'),
    path('accomplishments/<int:pk>/', views.accomplishment_edit, name='accomplishment_edit'),
    path('generate/', views.generate, name='generate'),
    path('runs/<int:pk>/', views.run_detail, name='run_detail'),
    path('runs/<int:pk>/decide/', views.run_decide, name='run_decide'),
    path('score/', views.score_preview, name='score_preview'),
    path('accomplishments/<int:pk>/archive/', views.accomplishment_archive, name='accomplishment_archive'),
]
