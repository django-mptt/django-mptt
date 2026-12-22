import os


DIRNAME = os.path.dirname(__file__)

DEBUG = True

# DB_ENGINE=postgresql or mysql runs the suite on that database (DB_HOST,
# DB_PORT, DB_USER, DB_PASSWORD), otherwise on in-memory SQLite. ``secondary``
# is a second database on the same server, not SQLite: the multi-DB tests
# compare behaviour across databases, mixing backends would test something
# else.
DB_ENGINE = os.environ.get("DB_ENGINE", "sqlite")
_server_defaults = {
    "postgresql": {
        "HOST": "localhost",
        "PORT": "5432",
        "USER": "postgres",
        "PASSWORD": "postgres",
    },
    # Not localhost: mysqlclient would use a Unix socket.
    "mysql": {"HOST": "127.0.0.1", "PORT": "3306", "USER": "root", "PASSWORD": "mysql"},
}
if DB_ENGINE in _server_defaults:
    _server = {
        "ENGINE": f"django.db.backends.{DB_ENGINE}",
        **{
            key: os.environ.get(f"DB_{key}", value)
            for key, value in _server_defaults[DB_ENGINE].items()
        },
    }
    DATABASES = {
        "default": {**_server, "NAME": "mptt"},
        "secondary": {**_server, "NAME": "mptt_secondary"},
    }
    if DB_ENGINE == "mysql":
        try:
            import MySQLdb  # noqa: F401
        except ImportError:
            # mysqlclient needs MySQL's client library to build; PyMySQL is
            # pure Python, for running the tests locally without it. It
            # reports an old mysqlclient version, which Django refuses.
            import pymysql

            pymysql.version_info = (2, 2, 7, "final", 0)
            pymysql.install_as_MySQLdb()
else:
    DATABASES = {
        "default": {"ENGINE": "django.db.backends.sqlite3", "NAME": "mydatabase"},
        "secondary": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": ":memory:",
            "TEST": {"NAME": ":memory:"},
        },
    }
DEFAULT_AUTO_FIELD = "django.db.models.AutoField"

INSTALLED_APPS = (
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.messages",
    "django.contrib.sessions",
    "django.contrib.staticfiles",
    "mptt",
    "myapp",
)

STATIC_URL = "/static/"
SECRET_KEY = "abc123"
MIDDLEWARE = [
    "django.middleware.common.CommonMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
]

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

ROOT_URLCONF = "myapp.urls"

# Swappable model testing
MPTT_SWAPPABLE_MODEL = "myapp.SwappedInModel"
