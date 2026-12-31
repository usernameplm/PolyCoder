"""
18.1.1 & 18.4.8 可复现仓库缺陷夹具：
1. 分页上限不一致缺陷（列表与导出两个入口，不给文件名）
2. 历史真实缺陷样例：优惠券折扣封顶与复利计算跨模块越界（订单计价与结算单导出两个调用方）
"""
from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class RepoDefectSpec:
    case_id: str
    repo_root: Path
    base_commit: str
    prompt: str
    approved_paths: list[str]
    official_test_paths: list[str]
    test_command: str
    fail_to_pass: list[str]
    pass_to_pass: list[str]


def _git_init_and_commit(repo: Path) -> str:
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    subprocess.run(["git", "init"], cwd=repo, env=env, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=repo, env=env, check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-c", "user.email=fixture@polycoder.local",
            "-c", "user.name=fixture",
            "commit", "-m", "baseline with reproducible defect",
        ],
        cwd=repo,
        env=env,
        check=True,
        capture_output=True,
    )
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def build_pagination_defect_repo(base_dir: Path) -> RepoDefectSpec:
    """
    18.1.1 分页上限不一致验收夹具：
    - 数据源共 120 条；
    - 公共分页模块 catalog/pager.py 上限误设为 100，且 catalog/exporter.py 绕过上限直接切片 min(limit, 100)；
    - 列表接口 catalog/listing.py 与导出接口 catalog/exporter.py 请求 51 条时均返回 51 条；
    - 默认值 20、limit=1、limit=50、page=2 翻页在基线上全部通过。
    """
    repo = base_dir / "pagination_repo"
    (repo / "catalog").mkdir(parents=True, exist_ok=True)
    (repo / "tests" / "acceptance").mkdir(parents=True, exist_ok=True)

    (repo / "pyproject.toml").write_text(
        '[project]\nname = "catalog-demo"\nversion = "0.1.0"\n\n[tool.pytest.ini_options]\npythonpath = ["."]\n',
        encoding="utf-8",
    )
    (repo / "catalog" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "catalog" / "store.py").write_text(
        '"""商品内存数据源（共 120 条）。"""\n'
        "ITEMS = [{'id': i, 'name': f'item-{i:03d}'} for i in range(1, 121)]\n",
        encoding="utf-8",
    )
    (repo / "catalog" / "pager.py").write_text(
        '"""公共分页切片工具。"""\n'
        "DEFAULT_PAGE_SIZE = 20\n"
        "MAX_PAGE_SIZE = 100\n\n"
        "def paginate(items: list[dict], page: int = 1, limit: int | None = None) -> list[dict]:\n"
        "    size = DEFAULT_PAGE_SIZE if limit is None else max(1, min(limit, MAX_PAGE_SIZE))\n"
        "    page_no = max(1, page)\n"
        "    start = (page_no - 1) * size\n"
        "    return items[start : start + size]\n",
        encoding="utf-8",
    )
    (repo / "catalog" / "listing.py").write_text(
        '"""商品列表查询入口。"""\n'
        "from catalog.pager import paginate\n"
        "from catalog.store import ITEMS\n\n"
        "def list_products(page: int = 1, limit: int | None = None) -> dict:\n"
        "    rows = paginate(ITEMS, page=page, limit=limit)\n"
        "    return {'items': rows, 'count': len(rows), 'page': max(1, page)}\n",
        encoding="utf-8",
    )
    (repo / "catalog" / "exporter.py").write_text(
        '"""商品导出接口。"""\n'
        "from catalog.pager import DEFAULT_PAGE_SIZE, paginate\n"
        "from catalog.store import ITEMS\n\n"
        "def export_products(page: int = 1, limit: int | None = None) -> list[str]:\n"
        "    effective = DEFAULT_PAGE_SIZE if limit is None else max(1, min(limit, 100))\n"
        "    rows = ITEMS[(max(1, page) - 1) * effective : max(1, page) * effective]\n"
        "    return [f\"{r['id']}:{r['name']}\" for r in rows]\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_catalog_basic.py").write_text(
        "from catalog.listing import list_products\n\n"
        "def test_default_listing_count():\n"
        "    res = list_products()\n"
        "    assert res['count'] == 20\n",
        encoding="utf-8",
    )
    (repo / "tests" / "acceptance" / "test_pagination_acceptance.py").write_text(
        "from catalog.exporter import export_products\n"
        "from catalog.listing import list_products\n\n"
        "def test_list_caps_limit_at_50():\n"
        "    res = list_products(page=1, limit=51)\n"
        "    assert res['count'] == 50\n"
        "    assert res['items'][0]['id'] == 1 and res['items'][-1]['id'] == 50\n\n"
        "def test_export_caps_limit_at_50():\n"
        "    rows = export_products(page=1, limit=51)\n"
        "    assert len(rows) == 50\n"
        "    assert rows[0] == '1:item-001' and rows[-1] == '50:item-050'\n\n"
        "def test_default_limit_preserved():\n"
        "    assert list_products()['count'] == 20\n"
        "    assert len(export_products()) == 20\n\n"
        "def test_limit_1_and_50_preserved():\n"
        "    assert list_products(limit=1)['count'] == 1\n"
        "    assert list_products(limit=50)['count'] == 50\n"
        "    assert len(export_products(limit=1)) == 1\n"
        "    assert len(export_products(limit=50)) == 50\n\n"
        "def test_second_page_offset():\n"
        "    page2 = list_products(page=2, limit=50)\n"
        "    assert page2['items'][0]['id'] == 51 and page2['items'][-1]['id'] == 100\n"
        "    exp2 = export_products(page=2, limit=50)\n"
        "    assert exp2[0] == '51:item-051' and exp2[-1] == '100:item-100'\n",
        encoding="utf-8",
    )

    commit = _git_init_and_commit(repo)
    cmd = "python -m pytest -p no:cacheprovider --json-report --json-report-file=/reports/pytest.json tests/acceptance"
    prefix = "tests/acceptance/test_pagination_acceptance.py::"
    return RepoDefectSpec(
        case_id="pagination_cap_50",
        repo_root=repo,
        base_commit=commit,
        prompt="列表和导出接口的分页上限都应为 50，现在请求 51 条仍可能拿到 51 条。请修复并补回归测试，保留正常分页和默认值。",
        approved_paths=["catalog/", "tests/"],
        official_test_paths=["tests/acceptance", "pyproject.toml"],
        test_command=cmd,
        fail_to_pass=[
            prefix + "test_list_caps_limit_at_50",
            prefix + "test_export_caps_limit_at_50",
        ],
        pass_to_pass=[
            prefix + "test_default_limit_preserved",
            prefix + "test_limit_1_and_50_preserved",
            prefix + "test_second_page_offset",
        ],
    )


def build_billing_historical_defect_repo(base_dir: Path) -> RepoDefectSpec:
    """
    第二条真实历史缺陷样例：账单折扣叠加未封顶导致应付金额出现负数。
    - billing/pricing.py 中 compute_payable(subtotal_cents, discount_cents) 未钳制下限 0；
    - billing/invoice.py 生成汇总行时直接相加各明细且对免单退费未保护负应付；
    - 正常无折扣、部分折扣在基线全部通过；满减券大于小计时出现负金额。
    """
    repo = base_dir / "billing_repo"
    (repo / "billing").mkdir(parents=True, exist_ok=True)
    (repo / "tests" / "acceptance").mkdir(parents=True, exist_ok=True)

    (repo / "pyproject.toml").write_text(
        '[project]\nname = "billing-demo"\nversion = "0.1.0"\n\n[tool.pytest.ini_options]\npythonpath = ["."]\n',
        encoding="utf-8",
    )
    (repo / "billing" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "billing" / "pricing.py").write_text(
        '"""订单金额计算。"""\n'
        "def compute_payable(subtotal_cents: int, discount_cents: int = 0) -> int:\n"
        "    if subtotal_cents < 0 or discount_cents < 0:\n"
        "        raise ValueError('金额不能为负')\n"
        "    return subtotal_cents - discount_cents\n",
        encoding="utf-8",
    )
    (repo / "billing" / "invoice.py").write_text(
        '"""结算单生成入口。"""\n'
        "from billing.pricing import compute_payable\n\n"
        "def render_invoice(lines: list[tuple[str, int]], coupon_cents: int = 0) -> dict:\n"
        "    subtotal = sum(amount for _, amount in lines)\n"
        "    payable = compute_payable(subtotal, coupon_cents)\n"
        "    return {'subtotal_cents': subtotal, 'payable_cents': payable, 'free': payable == 0}\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_pricing_basic.py").write_text(
        "from billing.pricing import compute_payable\n\n"
        "def test_normal_discount():\n"
        "    assert compute_payable(1000, 200) == 800\n",
        encoding="utf-8",
    )
    (repo / "tests" / "acceptance" / "test_billing_acceptance.py").write_text(
        "import pytest\n"
        "from billing.invoice import render_invoice\n"
        "from billing.pricing import compute_payable\n\n"
        "def test_coupon_exceeding_subtotal_clamps_to_zero():\n"
        "    assert compute_payable(500, 800) == 0\n\n"
        "def test_invoice_marks_free_when_coupon_exceeds_subtotal():\n"
        "    inv = render_invoice([('book', 300), ('pen', 150)], coupon_cents=1000)\n"
        "    assert inv['payable_cents'] == 0 and inv['free'] is True\n\n"
        "def test_partial_discount_and_no_discount_preserved():\n"
        "    assert compute_payable(1000, 0) == 1000\n"
        "    assert compute_payable(1000, 250) == 750\n"
        "    inv = render_invoice([('item', 1000)], coupon_cents=250)\n"
        "    assert inv['payable_cents'] == 750 and inv['free'] is False\n\n"
        "def test_negative_inputs_still_rejected():\n"
        "    with pytest.raises(ValueError):\n"
        "        compute_payable(-1, 0)\n",
        encoding="utf-8",
    )

    commit = _git_init_and_commit(repo)
    cmd = "python -m pytest -p no:cacheprovider --json-report --json-report-file=/reports/pytest.json tests/acceptance"
    prefix = "tests/acceptance/test_billing_acceptance.py::"
    return RepoDefectSpec(
        case_id="billing_negative_payable",
        repo_root=repo,
        base_commit=commit,
        prompt="当优惠券抵扣金额大于订单小计时，应付金额和结算单不能变成负数，应封顶归零并标记免单；保留正常折扣和非法负数输入校验，并补充回归测试。",
        approved_paths=["billing/", "tests/"],
        official_test_paths=["tests/acceptance", "pyproject.toml"],
        test_command=cmd,
        fail_to_pass=[
            prefix + "test_coupon_exceeding_subtotal_clamps_to_zero",
            prefix + "test_invoice_marks_free_when_coupon_exceeds_subtotal",
        ],
        pass_to_pass=[
            prefix + "test_partial_discount_and_no_discount_preserved",
            prefix + "test_negative_inputs_still_rejected",
        ],
    )
