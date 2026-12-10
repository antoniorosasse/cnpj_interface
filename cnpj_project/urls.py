# cnpj_project/urls.py
from django.conf import settings
from django.contrib import admin

admin.site.index_template = 'admin/index_contadores.html'
from django.urls import path, include
from django.contrib.auth import views as auth_views
from django.http import HttpResponse
from core import views as core_views

# robots.txt: libera o site (SEO) e fecha as areas privadas. O mesmo projeto
# serve cnpj.busquecnpj.com.br e chat.busquecnpj.com.br, entao vale para os dois hosts.
ROBOTS_TXT = (
    'User-agent: *\n'
    'Allow: /\n'
    'Disallow: /admin/\n'
    'Disallow: /chat/\n'
    'Disallow: /accounts/\n'
)

urlpatterns = [
    path('admin/', admin.site.urls),

    # Autenticacao (login, logout, trocar senha)
    path('accounts/login/', auth_views.LoginView.as_view(
        template_name='registration/login.html'
    ), name='login'),
    path('accounts/logout/', auth_views.LogoutView.as_view(), name='logout'),
    path('admin/password_change/', auth_views.PasswordChangeView.as_view(
        template_name='registration/password_change.html',
        success_url='/inicio/'
    ), name='password_change'),

    # Pagina inicial do produto (landing): destino do LOGIN_REDIRECT_URL.
    # Resolve por ambiente em core/context_processors.py (SITE_HOME_URL ou
    # :8000/site/ no dev). Nao confundir com / (lista de empresas).
    path('inicio/', core_views.inicio_do_produto, name='inicio'),

    path('chat/', include('chat.urls')),
    path('', include('contato.urls')),
    path('', include('exportacao.urls')),
    path('', include('core.urls')),
    path('health/', lambda r: HttpResponse('ok'), name='health'),
    path('robots.txt', lambda r: HttpResponse(ROBOTS_TXT, content_type='text/plain'),
         name='robots'),
    path('health/deep/', core_views.health_deep, name='health_deep'),
]

# Debug toolbar (dev). O prefixo __debug__ so' existe com DEBUG=True.
if settings.DEBUG:
    import debug_toolbar
    urlpatterns = [
        path('__debug__/', include(debug_toolbar.urls)),
    ] + urlpatterns
