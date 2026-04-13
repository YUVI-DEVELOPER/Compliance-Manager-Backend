import os
from functools import lru_cache

from dotenv import load_dotenv
from sqlalchemy.engine import URL, make_url


load_dotenv()


class Settings:
    APP_NAME: str = os.getenv("APP_NAME", "ValidateNow")
    APP_ENV: str = os.getenv("APP_ENV", "development")
    APP_DEBUG: bool = os.getenv("APP_DEBUG", "true").lower() == "true"
    DATABASE_URL: str = os.getenv(
        "DATABASE_URL",
        "postgresql+asyncpg://postgres:root@localhost:5432/ValidateNow",
    )
    RUN_MIGRATIONS_ON_STARTUP: bool = os.getenv("RUN_MIGRATIONS_ON_STARTUP", "true").lower() == "true"

    @property
    def sqlalchemy_database_url(self) -> URL:
        return make_url(self.DATABASE_URL)

    @property
    def database_name(self) -> str:
        database = self.sqlalchemy_database_url.database
        if not database:
            raise ValueError("DATABASE_URL must include a database name")
        return database

    def render_database_url(self, database: str | None = None, drivername: str | None = None) -> str:
        url = self.sqlalchemy_database_url
        if database is not None:
            url = url.set(database=database)
        if drivername is not None:
            url = url.set(drivername=drivername)
        return url.render_as_string(hide_password=False)

    @property
    def admin_database_url(self) -> str:
        return self.render_database_url(database="postgres")

    @property
    def asyncpg_admin_database_url(self) -> str:
        return self.render_database_url(database="postgres", drivername="postgresql")


@lru_cache
def get_settings() -> Settings:
    return Settings()
