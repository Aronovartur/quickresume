from django.urls import path

from . import mcp_views

urlpatterns = [
    path('', mcp_views.endpoint, name='mcp_endpoint'),
    path('pdf/<str:token>/', mcp_views.pdf_download, name='mcp_pdf_download'),
]
