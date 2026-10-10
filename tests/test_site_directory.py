"""Tests for Feishu department region keywords and Nextcloud directories."""

import pytest

from src.site_directory import (
    SiteDirectoryError,
    build_material_customer_path,
    resolve_delivery_region,
)


@pytest.mark.parametrize(
    ("department", "region"),
    [
        ("华北交付", "华北地区"),
        ("华东交付", "华东地区"),
        ("华南交付", "华南地区"),
        ("华南一组", "华南地区"),
        ("华南二组", "华南地区"),
        ("交付中心（华南）", "华南地区"),
        ("华北地区", "华北地区"),
        ("国内华北技术支持组", "华北地区"),
        ("客户服务华东二组", "华东地区"),
    ],
)
def test_resolves_department_region_keyword(department, region):
    assert resolve_delivery_region([department]) == region


def test_builds_path_from_department_and_bound_site_name():
    path = build_material_customer_path(["华北交付"], "北京识渊科技")

    assert path == "华北地区/现场jira问题上传数据文件/北京识渊科技"


def test_builds_path_from_groups_in_same_region():
    path = build_material_customer_path(["研发中心", "华南一组", "华南二组"], "测试现场")

    assert path == "华南地区/现场jira问题上传数据文件/测试现场"


@pytest.mark.parametrize("departments", [[], ["研发中心"], [None, "", "   "]])
def test_rejects_department_without_region_keyword(departments):
    with pytest.raises(SiteDirectoryError, match="未包含"):
        resolve_delivery_region(departments)


@pytest.mark.parametrize("departments", [
    ["华北交付", "华南交付"],
    ["华南一组", "华东二组"],
    ["华南华北联合组"],
])
def test_rejects_conflicting_delivery_departments(departments):
    with pytest.raises(SiteDirectoryError, match="多个交付地区"):
        resolve_delivery_region(departments)


def test_rejects_path_characters_in_bound_site_name():
    with pytest.raises(SiteDirectoryError, match="非法路径字符"):
        build_material_customer_path(["华北交付"], "北京/识渊科技")
