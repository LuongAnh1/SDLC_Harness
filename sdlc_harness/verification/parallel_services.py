"""Khai báo cách chạy bản sao ứng dụng theo profile cho các nhóm QA song song (quyết định ngày 29-11-2026).

Mỗi nhóm dùng DB, API và bản dựng web riêng để dữ liệu ghi của các nhóm độc lập.
Các tên biến do profile quy định. Profile `typescript_fullstack_v1` theo quy ước
của SDLC_Target_TypeScript và các repo xây từ đó: `API_HOST`, `API_PORT`, `WEB_ORIGIN`,
`DATABASE_URL` cho API và `VITE_API_BASE_URL` lúc Vite dựng web.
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
