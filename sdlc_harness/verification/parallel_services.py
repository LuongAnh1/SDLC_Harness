"""How one more copy of a target app runs next to the main one, per project profile (owner 2026-11-29).

Parallel QA groups must not share what they write (database rows, API state), so each group gets its own database
copy, API and web build. Which environment variables set a port, the CORS origin, the API address of a web build or
the database is repository knowledge: it belongs to the profile, never to the Harness code. The values below are the
`typescript_fullstack_v1` conventions shared by the SDLC_Target_TypeScript skeleton and the repositories built on it
(API: `API_HOST` / `API_PORT` / `WEB_ORIGIN` / `DATABASE_URL`; web: Vite, `VITE_API_BASE_URL` at build time).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ParallelServicesSpec:
    """Commands and environment names of one app copy; `{port}` and `{out_dir}` are filled per copy."""

    api_argv: tuple[str, ...]
    api_cwd: str
    api_host_env: str
    api_port_env: str
    api_origin_env: str
    api_database_env: str
    api_health_path: str
    web_cwd: str
    web_api_env: str
    web_build_argv: tuple[str, ...]
    web_preview_argv: tuple[str, ...]


_SPECS = {
    "typescript_fullstack_v1": ParallelServicesSpec(
        api_argv=("npm", "run", "start:api"),
        api_cwd=".",
        api_host_env="API_HOST",
        api_port_env="API_PORT",
        api_origin_env="WEB_ORIGIN",
        api_database_env="DATABASE_URL",
        api_health_path="/health",
        web_cwd="apps/web",
        web_api_env="VITE_API_BASE_URL",
        # the repository's own `build` / `preview` scripts pin dist/ and port 4173, so the copy calls Vite directly
        web_build_argv=("npx", "vite", "build", "--config", "vite.config.ts", "--outDir", "{out_dir}", "--emptyOutDir"),
        web_preview_argv=("npx", "vite", "preview", "--config", "vite.config.ts", "--host", "127.0.0.1",
                          "--port", "{port}", "--strictPort", "--outDir", "{out_dir}"),
    ),
}


def parallel_services_spec(project_profile_id: str) -> ParallelServicesSpec | None:
    """The app-copy recipe of a project profile, or None when the profile has none (QA then shares one service)."""

    return _SPECS.get(project_profile_id)
