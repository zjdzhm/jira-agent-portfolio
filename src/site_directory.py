"""Build the Nextcloud material path from explicit Feishu bindings."""

from collections.abc import Iterable

MATERIAL_ROOT = "现场jira问题上传数据文件"

_REGION_BY_DEPARTMENT_KEYWORD = {
    "华北": "华北地区",
    "华东": "华东地区",
    "华南": "华南地区",
}


class SiteDirectoryError(ValueError):
    """Raised when explicit Feishu data cannot determine a safe directory."""


def _validate_component(value: str, label: str) -> str:
    component = str(value or "").strip()
    if not component or len(component) > 100 or component in {".", ".."}:
        raise SiteDirectoryError(f"{label}为空或过长")
    if any(character in component for character in ("/", "\\", "\x00")):
        raise SiteDirectoryError(f"{label}包含非法路径字符")
    return component


def resolve_delivery_region(department_names: Iterable[str]) -> str:
    """按部门名中的地区识别目录，同地区合并，跨地区不自动选择。"""
    regions = {
        region
        for name in department_names or []
        for keyword, region in _REGION_BY_DEPARTMENT_KEYWORD.items()
        if keyword in str(name or "")
    }
    if not regions:
        raise SiteDirectoryError(
            "当前飞书用户的部门名称未包含华北、华东或华南"
        )
    if len(regions) > 1:
        raise SiteDirectoryError("当前飞书用户同时归属多个交付地区")
    return regions.pop()


def build_material_customer_path(
    department_names: Iterable[str], site_name: str,
) -> str:
    """Build ``地区/固定目录/群绑定现场`` without location guessing."""
    region = resolve_delivery_region(department_names)
    safe_site_name = _validate_component(site_name, "站点名称")
    return f"{region}/{MATERIAL_ROOT}/{safe_site_name}"
