import mimetypes
import os
import secrets
import re
from flask import Flask, Blueprint, request, send_file, session, render_template, current_app, g, make_response, url_for
import typing as t

from analogic.endpoint import AnalogicEndpoint
import logging.config
import json
import sys
from importlib import resources
from analogic.core_endpoints import core_endpoints
from analogic.system_endpoints import system_endpoints
from analogic.authentication_provider import AuthenticationProvider
from analogic.signal_receiver import SignalReceiver
from analogic.exceptions import AnalogicMaintenanceException
import inspect
from analogic.setting import SettingManager
from datetime import timedelta
import importlib
from analogic.task import scheduler
import atexit
from analogic.default_signal_receiver import DefaultSignalReceiver
import shutil
from time import time
from os import utime, stat

APPLICATIONS_DIR = 'apps'
APPLICATIONS_DIR_EXTRA = os.environ.get('APPLICATIONS_DIR_EXTRA', '')
APPLICATIONS_EXTRA = [] if not os.environ.get('APPLICATIONS_EXTRA') else os.environ.get('APPLICATIONS_EXTRA').split(',')
EXTENSIONS_DIR = 'extensions'
EXTENSIONS_DIR_EXTRA = os.environ.get('EXTENSIONS_DIR_EXTRA', '')
EXTENSIONS_EXTRA = [] if not os.environ.get('EXTENSIONS_EXTRA') else os.environ.get('EXTENSIONS_EXTRA').split(',')
ALLOWED_EXTENSION_PREFIX = 'analogic_'
ALLOWED_EXTENSION_DIR_PREFIX = os.environ.get('ALLOWED_EXTENSION_DIR_PREFIX', 'analogic-ext-')
EXTENSION_AUTO_ASSET_EXTENSIONS = ['.css', '.js']
EXTENSION_DEPENDENCY_ASSET_EXTENSIONS = ['.woff', '.woff2', '.ttf', '.eot', '.svg', '.png', '.jpg', '.jpeg', '.gif', '.webp']
EXTENSION_ASSET_EXTENSIONS = EXTENSION_AUTO_ASSET_EXTENSIONS + EXTENSION_DEPENDENCY_ASSET_EXTENSIONS

mimetypes.add_type('font/woff', '.woff')
mimetypes.add_type('font/woff2', '.woff2')
mimetypes.add_type('font/ttf', '.ttf')
mimetypes.add_type('application/vnd.ms-fontobject', '.eot')
mimetypes.add_type('image/svg+xml', '.svg')


def create_view_func(original_func, named_route):
    def my_wrapped_function(**kwargs):
        return original_func(named_route, **kwargs)
    return my_wrapped_function


class Analogic(Flask):

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.endpoint_rules = []
        self.authentication_providers = {
            'Cam': 'analogic',
            'CamSecure': 'analogic',
            'LoginBasic': 'analogic',
            'LoginCam': 'analogic',
            'MultiAuthenticationProvider': 'analogic',
            'NoLogin': 'analogic'
        }
        self.signal_receivers = {}
        self.extension_assets = {}
        self.extension_asset_auto_include_names = []
        self.extension_css_rewrite_asset_names = set()
        self.add_url_rule('/extension_asset', methods=['GET'], view_func=self.extension_asset)
        self.analogic_applications = {}
        self.initialize_auth_providers = True
        self.long_running_tasks = {}

    def create_new_app(self, name, main_page, model_api_url='', cam_namespace='', connected_seeder_url='',
                       connected_seeder_application_version='', authentication_mode=None):
        if name in self.analogic_applications:
            raise Exception('Application already exists')

        target = os.path.join(self.instance_path, APPLICATIONS_DIR, name)

        if os.path.exists(target):
            # Typically leftovers of an app that was never registered here -
            # e.g. ignored files kept after a branch switch removed app.json.
            # copytree would fail with a bare "file exists"; say what to do.
            reason = 'without an app.json' if not os.path.isfile(os.path.join(target, 'app.json')) else 'already'
            raise Exception(
                f"Folder 'apps/{name}' exists {reason} but is not a loaded application. "
                f"Move or delete it on the framework server, then create the app again."
            )

        source = os.path.join(self.root_path, 'new_app_structure')

        shutil.copytree(source, target)

        self.replace_str_in_file(os.path.join(target, 'app.py'), 'default', name)
        self.replace_str_in_file(os.path.join(target, 'app.json'), '$projectId', name)
        self.replace_str_in_file(os.path.join(target, 'app.json'), '$mainPage', main_page)
        self.replace_str_in_file(os.path.join(target, 'app.json'), '$modelApiUrl', model_api_url)
        self.replace_str_in_file(os.path.join(target, 'app.json'), '$camNamespace', cam_namespace)
        self.replace_str_in_file(os.path.join(target, 'app.json'), '$connectedSeederUrl', connected_seeder_url)
        self.replace_str_in_file(os.path.join(target, 'app.json'), '$connectedSeederApplicationVersion', connected_seeder_application_version)
        if not authentication_mode:
            authentication_mode = 'NoLogin' if model_api_url == '' else 'LoginBasic' if cam_namespace == '' else 'LoginCam'
        elif authentication_mode not in self.authentication_providers:
            shutil.rmtree(target, ignore_errors=True)
            raise Exception(f"Unknown authentication mode '{authentication_mode}'")
        self.replace_str_in_file(os.path.join(target, 'app.json'), '$authenticationMode', authentication_mode)
        self.replace_str_in_file(os.path.join(target, 'static', 'assets', 'js', 'configs', 'widget-config.js'),
                                 '$projectId', name)
        os.makedirs(os.path.join(target, 'server', 'email_templates'), exist_ok=True)
        os.makedirs(os.path.join(target, 'templates'), exist_ok=True)

        self.trigger_change_monitor_for_restart()

    def trigger_change_monitor_for_restart(self):
        name = os.path.join(self.root_path, 'change_monitor.py')
        st_info = stat(name)

        utime(name, (st_info.st_atime, time()))

    def replace_str_in_file(self, path, old_str, new_str):
        with open(path, 'r') as file:
            filedata = file.read()

        new_content = filedata.replace(old_str, new_str)

        with open(path, 'w') as file:
            file.write(new_content)

    def register_named_routes(self, instance, auth_provider, named_routes):
        for named_route in named_routes:
            self.add_url_rule( f"{instance if instance != '/default' else ''}/{named_route}/<path:sub_path>",
                              f"{instance}_{named_route}",
                              view_func=create_view_func(auth_provider.handle_named_route, named_route),
                              provide_automatic_options=None,
                              **{'methods': ['GET']}
                              )
            self.add_url_rule(f"{instance if instance != '/default' else ''}/{named_route}/",
                              f"{instance}_{named_route}_1",
                              view_func=create_view_func(auth_provider.handle_named_route, named_route),
                              provide_automatic_options=None,
                              **{'methods': ['GET']}
                              )
            self.add_url_rule(f"{instance if instance != '/default' else ''}/{named_route}",
                              f"{instance}_{named_route}_2",
                              view_func=create_view_func(auth_provider.handle_named_route, named_route),
                              provide_automatic_options=None,
                              **{'methods': ['GET']}
                              )

    def register_analogic_url_rules(self, instance):
        for url_rule in self.endpoint_rules:
            self.add_url_rule(instance + url_rule['rule'],
                              url_rule['endpoint'],
                              view_func=url_rule['view_func'],
                              provide_automatic_options=url_rule['provide_automatic_options'],
                              **url_rule['options'])

    def register_analogic_endpoint(self, endpoint: "AnalogicEndpoint", **options: t.Any):
        if endpoint.name not in self.blueprints:
            self.endpoint_rules.extend(endpoint.endpoint_rules)
            super().register_blueprint(endpoint, **options)

    def register_authentication_provider(self, name, module_name):
        self.authentication_providers[name] = module_name

    def register_signal_receiver(self, name, module_name):
        self.signal_receivers[name] = module_name

    def evaluate_signal_receivers(self):
        for k, v in self.signal_receivers.items():

            class_name = k
            module_name = v

            if module_name in sys.modules:
                module = sys.modules[module_name]
            else:
                module = importlib.import_module(module_name)

            signal_receiver_class = getattr(module, class_name)
            signal_receiver = signal_receiver_class()
            signal_receiver.initialize()

    def get_authentication_provider_module_name(self, name):
        return self.authentication_providers[name]

    def register_application(self, application_dir, blueprint: "Blueprint", **options: t.Any) -> None:
        try:

            instance = '/' + blueprint.name

            self.register_analogic_url_rules(instance)

            auth_provider = self.create_authentication_provider(blueprint.name, application_dir)

            self.analogic_applications[blueprint.name] = auth_provider

            named_routes = auth_provider.get_setting().get_named_routes()

            self.register_named_routes(instance, auth_provider, named_routes)

            super().register_blueprint(blueprint, **options)
        except Exception as e:
            logging.getLogger(__name__).error('Error registering application ' + blueprint.name + ': ' + str(e))
            logging.getLogger(__name__).error(e, exc_info=True)

    def create_authentication_provider(self, analogic_application, analogic_application_path):
        with self.app_context():
            setting = SettingManager(analogic_application_path, analogic_application)
            return self.create_authentication_provider_by_setting(setting)

    def create_authentication_provider_by_setting(self, setting, initialize=True):

        class_name = setting.config['authenticationMode']
        module_name = self.get_authentication_provider_module_name(class_name)

        if module_name in sys.modules:
            module = sys.modules[module_name]
        else:
            module = importlib.import_module(module_name)

        authentication_provider_class = getattr(module, class_name)
        authentication_provider = authentication_provider_class(setting)

        if initialize and self.initialize_auth_providers and class_name != 'MultiAuthenticationProvider':
            authentication_provider.initialize()

        return authentication_provider

    def get_analogic_application(self):
        s = request.path.split('/')
        if len(s) > 2 and s[1] in self.analogic_applications:
            return self.analogic_applications[s[1]]
        else:
            if self.analogic_applications.get('default') is None:
                raise Exception('Default application not found')
            return self.analogic_applications['default']

    def register_extension_assets(self, assets, auto_include_asset_names=None, css_rewrite_asset_names=None):
        self.extension_assets.update(assets)
        if auto_include_asset_names is None:
            auto_include_asset_names = assets.keys()
        for asset_name in auto_include_asset_names:
            if asset_name not in self.extension_asset_auto_include_names:
                self.extension_asset_auto_include_names.append(asset_name)
        if css_rewrite_asset_names:
            self.extension_css_rewrite_asset_names.update(css_rewrite_asset_names)

    def extension_asset(self):
        asset_name = request.args.get('asset_name')
        if asset_name in self.extension_assets:
            asset_path = self.extension_assets[asset_name]
            if asset_name in self.extension_css_rewrite_asset_names:
                return self._send_extension_css_asset(asset_path)
            mimetype = mimetypes.guess_type(asset_path)[0]
            return send_file(asset_path, mimetype=mimetype)
        return 'not found', 404

    def get_extension_css_asset_names(self):
        return self._get_asset_by_ext('.css')

    def get_extension_js_asset_names(self):
        return self._get_asset_by_ext('.js')

    def _get_asset_by_ext(self, ext):
        return list(filter(lambda x: x.endswith(ext), list(self.extension_asset_auto_include_names)))

    def _send_extension_css_asset(self, asset_path):
        with open(asset_path, encoding='utf-8') as css_file:
            css = css_file.read()
        response = make_response(self._rewrite_extension_css_urls(css, asset_path))
        response.headers['Content-Type'] = 'text/css; charset=utf-8'
        return response

    def _rewrite_extension_css_urls(self, css, css_asset_path):
        css_dir = os.path.dirname(os.path.abspath(css_asset_path))

        def replace_url(match):
            raw_url = match.group(1).strip()
            quote = ''
            if len(raw_url) >= 2 and raw_url[0] == raw_url[-1] and raw_url[0] in ('"', "'"):
                quote = raw_url[0]
                raw_url = raw_url[1:-1]

            rewritten = self._resolve_extension_css_url(raw_url, css_dir)
            if rewritten == raw_url:
                return match.group(0)
            return 'url(' + quote + rewritten + quote + ')'

        return re.sub(r'url\(([^)]+)\)', replace_url, css)

    def _resolve_extension_css_url(self, raw_url, css_dir):
        if not raw_url or raw_url.startswith(('/', '#', 'data:', 'http://', 'https://', 'blob:')):
            return raw_url

        path_part, suffix = self._split_css_url_suffix(raw_url)
        target_path = os.path.abspath(os.path.normpath(os.path.join(css_dir, path_part)))
        asset_name = self._get_extension_asset_name_by_path(target_path)
        if not asset_name:
            return raw_url

        asset_url = url_for('extension_asset', asset_name=asset_name)
        return asset_url + suffix

    def _split_css_url_suffix(self, raw_url):
        path_part = raw_url
        suffix = ''
        query_index = path_part.find('?')
        fragment_index = path_part.find('#')
        split_indexes = [i for i in (query_index, fragment_index) if i != -1]
        if split_indexes:
            first_suffix_index = min(split_indexes)
            suffix = path_part[first_suffix_index:]
            path_part = path_part[:first_suffix_index]
            if suffix.startswith('?'):
                fragment_index = suffix.find('#')
                query = suffix[1:] if fragment_index == -1 else suffix[1:fragment_index]
                fragment = '' if fragment_index == -1 else suffix[fragment_index:]
                suffix = ('&' + query if query else '') + fragment
        return path_part, suffix

    def _get_extension_asset_name_by_path(self, target_path):
        normalized_target_path = os.path.normcase(os.path.abspath(target_path))
        for asset_name, asset_path in self.extension_assets.items():
            if ('/' in asset_name or os.path.sep in asset_name) and os.path.normcase(os.path.abspath(asset_path)) == normalized_target_path:
                return asset_name
        for asset_name, asset_path in self.extension_assets.items():
            if os.path.normcase(os.path.abspath(asset_path)) == normalized_target_path:
                return asset_name
        return ''

    def is_multi_authentication_provider(self):
        authentication_provider = self.get_analogic_application()

        config = authentication_provider.get_setting().get_config()

        return config['authenticationMode'] == 'MultiAuthenticationProvider'

    def get_multi_authentication_provider(self):
        authentication_provider = self.get_analogic_application()

        if authentication_provider.is_in_maintenance_mode() and authentication_provider.is_user_framework_admin() is False:
            raise AnalogicMaintenanceException(authentication_provider)

        return authentication_provider

    def get_authentication_provider(self):
        authentication_provider = self.get_analogic_application()

        if authentication_provider.is_in_maintenance_mode() and authentication_provider.is_user_framework_admin() is False:
            raise AnalogicMaintenanceException(authentication_provider)

        session.permanent = True
        config = authentication_provider.get_setting().get_config()

        if config['authenticationMode'] != 'Cam':
            self.permanent_session_lifetime = timedelta(minutes=config['sessionExpiresInMinutes'] - 1)
        else:
            self.permanent_session_lifetime = timedelta(days=31)

        if config['authenticationMode'] == 'MultiAuthenticationProvider':
            return authentication_provider.get_authentication_provider_by_request()

        return authentication_provider

    def on_exit(self):
        print('on_exit')
        for app_name in self.analogic_applications:
            self.analogic_applications[app_name].on_exit()


def page_not_found(e):
    return render_template('404.html'), 404


def page_error(e):
    if isinstance(e.original_exception, AnalogicMaintenanceException):
        request_xhr_key = request.headers.get('X-Requested-With')
        if request_xhr_key and request_xhr_key == 'XMLHttpRequest':
            return e.original_exception.authentication_provider.get_maintenance_message(), 503
        return render_template('maintenance.html',
                               message=e.original_exception.authentication_provider.get_maintenance_message()), 503

    message = ''
    if e.original_exception:
        message += str(e.original_exception)
    return render_template('500.html', message=message), 500


def create_app(instance_path, start_scheduler=True, initialize_auth_providers=True):
    app = Analogic(__name__, instance_path=instance_path)
    app.initialize_auth_providers = initialize_auth_providers

    # Must match the path config_path below writes to (app.instance_path) -
    # from_pyfile('config.py') alone resolves relative to app.root_path (the
    # analogic package directory), a different location, so it always missed
    # the generated key and a fresh one was appended on every single startup.
    app.config.from_pyfile(os.path.join(app.instance_path, 'config.py'), silent=True)

    secret_key = os.environ.get('ANALOGIC_SECRET_KEY')
    if not secret_key:
        secret_key = app.config.get('SECRET_KEY')

    if not secret_key:
        secret_key = secrets.token_hex(32)

        os.makedirs(app.instance_path, exist_ok=True)
        config_path = os.path.join(app.instance_path, 'config.py')

        secret_line = f"SECRET_KEY = {secret_key!r}\n"
        if os.path.exists(config_path):
            with open(config_path, 'a', encoding='utf-8') as config_file:
                config_file.write('\n' + secret_line)
        else:
            with open(config_path, 'w', encoding='utf-8') as config_file:
                config_file.write(secret_line)

        app.config['SECRET_KEY'] = secret_key

    app.secret_key = secret_key

    session_cookie_name = os.environ.get('ANALOGIC_SESSION_COOKIE_NAME')
    if session_cookie_name:
        app.config['SESSION_COOKIE_NAME'] = session_cookie_name

    _load_logging(app)  # Todo overwrite

    app.register_analogic_endpoint(core_endpoints)

    _load_analogic_extensions(app, extensions_dir=EXTENSIONS_DIR)

    if EXTENSIONS_DIR_EXTRA != '':
        _load_analogic_extensions(app, extensions_dir=EXTENSIONS_DIR_EXTRA)

    if EXTENSIONS_EXTRA:
        for extension_path in EXTENSIONS_EXTRA:
            extension_abs_path = os.path.abspath(os.path.normpath(extension_path))
            extension_folder = os.path.dirname(extension_abs_path)
            extension_name = os.path.basename(extension_abs_path)
            _append_extension_dir_to_path(app, extension_folder)
            _load_module(app, False, extension_name, extension_folder, _register_extension)

    _load_applications(app, register_func=_register_application, module_dirs=APPLICATIONS_DIR)

    if APPLICATIONS_DIR_EXTRA != '':
        _load_applications(app, register_func=_register_application, module_dirs=APPLICATIONS_DIR_EXTRA)

    if APPLICATIONS_EXTRA:
        for application_path in APPLICATIONS_EXTRA:
            application_abs_path = os.path.abspath(os.path.normpath(application_path))
            application_folder = os.path.dirname(application_abs_path)
            application_name = os.path.basename(application_abs_path)
            _append_extension_dir_to_path(app, application_folder)
            _load_module(app, False, application_name, application_folder, _register_application)

    app.register_analogic_url_rules('')

    app.register_error_handler(404, page_not_found)
    app.register_error_handler(500, page_error)

    def inject_current_app():
        return {'current_app': current_app}

    def inject_csrf_token():
        def analogic_csrf_token():
            from analogic.bundles import csrf_token
            try:
                return csrf_token(current_app.get_authentication_provider().session_handler)
            except Exception:
                return ''
        return {'analogic_csrf_token': analogic_csrf_token}

    app.context_processor(inject_csrf_token)

    def inject_page_meta_data_info():
        return dict(page_meta_data_info=getattr(g, 'page_meta_data_info', []))

    app.context_processor(inject_current_app)

    app.context_processor(inject_page_meta_data_info)

    with app.app_context():
        app.evaluate_signal_receivers()
        DefaultSignalReceiver().initialize()

    scheduler.init_app(app)

    if start_scheduler:
        scheduler.start()

    atexit.register(app.on_exit)

    app.register_blueprint(system_endpoints, url_prefix='/system_endpoints')

    return app


def _load_logging(app):
    logs_folder_path = os.path.join(app.instance_path, 'logs')
    if not os.path.exists(logs_folder_path):
        os.makedirs(logs_folder_path)

    with open(os.path.join(app.root_path, 'logging.json')) as file:
        log_config = json.load(file)
        for h in log_config['handlers']:
            if 'filename' in log_config['handlers'][h]:
                file_name = log_config['handlers'][h]['filename']

                log_config['handlers'][h]['filename'] = os.path.join(app.instance_path, file_name)

        logging.config.dictConfig(log_config)


def _load_analogic_extensions(app, extensions_dir):
    _append_extension_dir_to_path(app, extensions_dir)

    for directory in sys.path:
        if os.path.exists(directory) and os.path.isdir(directory) and len(os.listdir(directory)) != 0:
            _load_modules(app, directory, True, register_func=_register_extension)


def _append_extension_dir_to_path(app, modules_dir_name):
    modules_dir = os.path.join(app.instance_path, modules_dir_name)
    if modules_dir not in sys.path and os.path.exists(modules_dir) and len(os.listdir(modules_dir)) != 0:
        if modules_dir == EXTENSIONS_DIR_EXTRA:
            for extension_dir_name in os.listdir(modules_dir):
                if extension_dir_name.startswith(ALLOWED_EXTENSION_DIR_PREFIX):
                    extension_dir = os.path.join(modules_dir, extension_dir_name)
                    sys.path.append(extension_dir)
        else:
            sys.path.append(modules_dir)


def _register_extension(app, extension_dir, extension_dir_name, modules):
    _register_extension_components(app, extension_dir_name, modules)
    _register_extension_assets(app, extension_dir)


def _register_extension_assets(app, extension_dir):
    asset_paths = _scan_extension_asset_paths(extension_dir, EXTENSION_ASSET_EXTENSIONS)
    extension_assets = _build_extension_asset_registry(extension_dir, asset_paths)
    auto_include_asset_names = [
        os.path.basename(asset_path)
        for asset_path in asset_paths
        if os.path.splitext(asset_path)[1].lower() in EXTENSION_AUTO_ASSET_EXTENSIONS
        and not _is_service_worker_script(asset_path)
    ]
    css_rewrite_asset_names = _get_extension_css_rewrite_asset_names(extension_assets)
    app.register_extension_assets(extension_assets, auto_include_asset_names, css_rewrite_asset_names)


def _is_service_worker_script(asset_path):
    """A service worker script (service_worker.js, service-worker.js, sw.js, app-sw.js) runs only in the worker the
    extension registers from its own endpoint. Included in a page, its self.addEventListener('message') listens to the
    window instead, and a handler written for the worker's object messages throws on any string window.postMessage
    (React's scheduler posts them through a setImmediate polyfill), each throw an error popup. It stays served, just
    not auto-included."""
    name, extension = os.path.splitext(os.path.basename(asset_path).lower())
    if extension != '.js':
        return False
    compact = name.replace('-', '').replace('_', '').replace('.', '')
    return compact in ('sw', 'serviceworker') or compact.endswith('serviceworker') or         name.endswith(('-sw', '_sw', '.sw'))


def _register_extension_components(app, extension_name, files):
    for file in files:
        module = extension_name + '.' + file

        if module not in sys.modules:
            print(module + ' not loaded')
            continue

        for name, obj in inspect.getmembers(sys.modules[module]):
            if inspect.isclass(obj) and \
                    not inspect.isabstract(obj) and \
                    issubclass(obj, AuthenticationProvider) and \
                    app.authentication_providers.get(name) is None:
                logging.getLogger(__name__).info('Registering authentication provider ' + extension_name + "." + name)
                app.register_authentication_provider(name, extension_name)

            if inspect.isclass(obj) and \
                    not inspect.isabstract(obj) and \
                    issubclass(obj, SignalReceiver) and \
                    app.signal_receivers.get(name) is None:
                logging.getLogger(__name__).info('Registering signal receiver ' + extension_name + "." + name)
                app.register_signal_receiver(name, extension_name)

            if isinstance(obj, AnalogicEndpoint):
                logging.getLogger(__name__).info('Registering analogic endpoint ' + name)
                app.register_analogic_endpoint(obj)


def _load_applications(app, register_func, module_dirs):
    for module_dir in module_dirs.split(";"):
        modules_dir_path = os.path.join(app.instance_path, module_dir)

        _append_extension_dir_to_path(app, module_dir)

        _load_modules(app, modules_dir_path, False, register_func)


def _load_modules(app, modules_dir, check_prefix, register_func):
    if os.path.isdir(modules_dir):
        for module_dir_name in os.listdir(modules_dir):
            _load_module(app, check_prefix, module_dir_name, modules_dir, register_func)


def _load_module(app, check_prefix, module_dir_name, modules_dir, register_func):
    module_dir = os.path.join(modules_dir, module_dir_name)
    if os.path.isdir(module_dir) and module_dir_name != '.git' and module_dir_name != 'tests' and (
            check_prefix is False or (
            module_dir_name.startswith(ALLOWED_EXTENSION_PREFIX) and not module_dir_name.endswith(
        'dist-info') and not module_dir_name.endswith('egg-info'))):

        # workaround to handle repeating names in module path
        if module_dir_name == modules_dir.rsplit('/', 1)[-1]:  # or module_dir_name == modules_dir.rsplit('\\', 1)[-1]:
            module_dir_name = module_dir_name + '.' + module_dir_name

        files = (entry.name for entry in resources.files(module_dir_name).iterdir())

        modules = [f[:-3] for f in files if f.endswith(".py") and f[0] != "_" and 'setup' not in f]
        register_func(app, module_dir, module_dir_name, modules)


def _register_application(app, application_dir, application_name, files):
    _register_extension_components(app, application_name, files)
    assets_extra_dir = os.path.join(application_dir, 'static', 'assets', 'extra')
    if os.path.exists(assets_extra_dir):
        assets_extra = _fast_scan_dir(assets_extra_dir, ['.css', '.js'])[1]
        app.register_extension_assets(assets_extra)

    for file in files:
        module = application_name + '.' + file

        if module not in sys.modules:
            print(module + ' not loaded')
            continue

        for name, obj in inspect.getmembers(sys.modules[module]):
            if isinstance(obj, Blueprint) and app.analogic_applications.get(obj.name) is None:
                app.register_application(application_dir=application_dir, blueprint=obj)
                logging.getLogger(__name__).info(
                    'Registering application ' + application_name + " with blueprint " + name)


def _fast_scan_dir(directory, ext):
    sub_folders, files = [], {}
    if '.git' in directory or 'tests' in directory:
        return sub_folders, files

    for f in os.scandir(directory):
        if f.is_dir():
            sub_folders.append(f.path)
        if f.is_file():
            if os.path.splitext(f.name)[1].lower() in ext:
                files[f.name] = f.path

    for directory in list(sub_folders):
        sf, f = _fast_scan_dir(directory, ext)
        sub_folders.extend(sf)
        files.update(f)
    return sub_folders, files


def _scan_extension_asset_paths(directory, extensions):
    asset_paths = []
    if '.git' in directory or 'tests' in directory:
        return asset_paths

    for f in os.scandir(directory):
        if f.is_dir():
            asset_paths.extend(_scan_extension_asset_paths(f.path, extensions))
        elif f.is_file() and os.path.splitext(f.name)[1].lower() in extensions:
            asset_paths.append(f.path)
    return asset_paths


def _build_extension_asset_registry(extension_dir, asset_paths):
    assets = {}
    extension_name = os.path.basename(os.path.normpath(extension_dir))
    for asset_path in asset_paths:
        assets[os.path.basename(asset_path)] = asset_path
        relative_path = os.path.relpath(asset_path, extension_dir).replace(os.path.sep, '/')
        assets[extension_name + '/' + relative_path] = asset_path
    return assets


def _get_extension_css_rewrite_asset_names(extension_assets):
    return [
        asset_name
        for asset_name in extension_assets.keys()
        if asset_name.endswith('.css')
    ]
