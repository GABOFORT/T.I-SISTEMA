import os

from django.urls import path, include

urlpatterns = [
    path('', include('backend.urls')),
]

from django.conf import settings

if settings.USAR_BROWSER_RELOAD:
    urlpatterns.append(path('__reload__/', include('django_browser_reload.urls')))

# Con DEBUG apagado, runserver deja de servir el CSS y las imagenes: la
# pantalla sale sin estilos. Esto lo repone sin encender DEBUG, para poder
# trabajar en la red sin exponer los tracebacks. En produccion la variable
# se deja apagada y los estaticos los sirve el proxy.
if os.environ.get('SERVIR_ESTATICOS', '') == '1':
    from django.conf import settings
    from django.views.static import serve
    from django.urls import re_path

    urlpatterns += [
        re_path(r'^static/(?P<path>.*)$', serve,
                {'document_root': settings.STATICFILES_DIRS[0]}),
    ]
