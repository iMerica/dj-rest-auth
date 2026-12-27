from django.utils.functional import lazy


def default_create_token(token_model, user, serializer):
    token, _ = token_model.objects.get_or_create(user=user)
    return token


def jwt_encode(user):
    from django.contrib.auth.models import update_last_login
    from rest_framework_simplejwt.settings import api_settings as jwt_settings

    from dj_rest_auth.app_settings import api_settings

    JWTTokenClaimsSerializer = api_settings.JWT_TOKEN_CLAIMS_SERIALIZER

    refresh = JWTTokenClaimsSerializer.get_token(user)
    if jwt_settings.UPDATE_LAST_LOGIN:
        # simplejwt does this in `TokenObtainPairSerializer.validate()`, which isn't called here
        update_last_login(None, user)
    return refresh.access_token, refresh


def format_lazy(s, *args, **kwargs):
    return s.format(*args, **kwargs)


format_lazy = lazy(format_lazy, str)
