"""URL configuration for quickresume project."""
from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.urls import path, include
from resume import views as resume_views
from resume.auth_views import RateLimitedLoginView

urlpatterns = [
    path('admin/', admin.site.urls),
    path('accounts/login/', RateLimitedLoginView.as_view(
        template_name='registration/login.html', redirect_authenticated_user=True,
    ), name='login'),
    path('accounts/logout/', auth_views.LogoutView.as_view(), name='logout'),
    path('', include('resume.urls')),
    path('surveillance/', include('surveillance.urls')),
    path('advisor/', include('advisor.urls')),
    path('mcp/', include('advisor.mcp_urls')),
    path('govjobs/', include('govjobs.urls')),
    path('remotejobs/', include('remotejobs.urls')),
    path('evaluations/', include('model_gym.urls')),
    path('analysis/', include('analysis.urls')),
    path('interviews/', include('interviews.urls')),
    path('factbase/', include('factbase.urls')),
]

# Do not expose MEDIA_ROOT through Django's static helper, even in development.
# Generated resumes and cover letters are private and are served only by the
# owner-filtered download views in resume.views.
