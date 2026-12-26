"""URLconf as set up by the 7.2 and 7.3.0 MFA guide, which existing projects use."""
from django.urls import include, path

from dj_rest_auth.mfa.views import MFALoginView

urlpatterns = [
    path('dj-rest-auth/login/', MFALoginView.as_view(), name='rest_login'),
    path('dj-rest-auth/', include('dj_rest_auth.urls')),
    path('dj-rest-auth/', include('dj_rest_auth.mfa.urls')),
]
