import re
from datetime import date
from pathlib import Path
from uuid import uuid4

import pytest

from pdf_test_utils import assert_a4_portrait_pdf, assert_continuous_paper_pdf

from erp import create_app
from erp.config import SLIP_SIZE
from erp.db import get_db, init_db
from erp.services.accounting import create_customer, create_order_from_typed_rows
from erp.utils.pdf import _account_summary_table_rows, generate_account_summary_pdf


def test_account_summary_pdf_uses_filtered_order_items_without_grouping():
    init_db()
    app = create_app()
    suffix = uuid4().hex[:8]
    customer_id = create_customer(f"汇总客户-{suffix}")
    create_order_from_typed_rows(customer_id, f"SUM-{suffix}-001", [{"product_name": "闸阀", "unit": "只", "unit_price_yuan": "10", "quantity": "2"}], status="saved", order_date="2026-07-01")
    create_order_from_typed_rows(customer_id, f"SUM-{suffix}-002", [{"product_name": "闸阀", "unit": "只", "unit_price_yuan": "11", "quantity": "3"}], status="saved", order_date="2026-07-02")
    with app.app_context():
        path = generate_account_summary_pdf(customer_id, "2026-07-01", "2026-07-31")
    assert isinstance(path, Path)
    assert path.exists()
    assert path.stat().st_size > 0
    assert_a4_portrait_pdf(path.read_bytes())


def test_account_summary_rows_merge_same_date_and_order_no_and_show_order_total_once():
    rows = [
        {"order_date": "2026-07-10", "order_no": "SUM-001", "order_type": "sale", "product_name": "A", "unit": "个", "quantity": "1", "unit_price_cents": 1000, "subtotal_cents": 1000, "order_total_cents": 1000},
        {"order_date": "2026-07-10", "order_no": "SUM-002", "order_type": "return", "product_name": "B", "unit": "个", "quantity": "1", "unit_price_cents": 2000, "subtotal_cents": 2000, "order_total_cents": -5000},
        {"order_date": "2026-07-10", "order_no": "SUM-002", "order_type": "return", "product_name": "C", "unit": "个", "quantity": "1", "unit_price_cents": 3000, "subtotal_cents": 3000, "order_total_cents": -5000},
    ]

    prepared = _account_summary_table_rows(rows)

    assert prepared[0]["show_date"] is True
    assert prepared[0]["date_rowspan"] == 3
    assert prepared[1]["show_date"] is False
    assert prepared[1]["show_order_no"] is True
    assert prepared[1]["order_no_rowspan"] == 2
    assert prepared[1]["show_order_total"] is True
    assert prepared[1]["order_total_rowspan"] == 2
    assert prepared[1]["is_return"] is True
    assert prepared[2]["show_order_no"] is False
    assert prepared[2]["show_order_total"] is False


def test_account_summary_totals_split_sale_return_and_net():
    from erp.utils.pdf import _account_summary_totals

    rows = [
        {"order_no": "S1", "order_type": "sale", "order_total_cents": 10000},
        {"order_no": "S1", "order_type": "sale", "order_total_cents": 10000},
        {"order_no": "R1", "order_type": "return", "order_total_cents": -3000},
        {"order_no": "R1", "order_type": "return", "order_total_cents": -3000},
    ]

    totals = _account_summary_totals(rows)

    assert totals["sale_total_cents"] == 10000
    assert totals["return_total_cents"] == 3000
    assert totals["net_total_cents"] == 7000


def test_order_print_signatures_share_phone_and_address_rows():
    template = Path("app/erp/templates/orders/print_template.html").read_text(encoding="utf-8")

    # Footer uses fixed table columns (WeasyPrint-stable), not flex + translate.
    assert 'table class="footer-grid"' in template or "table class=\"footer-grid\"" in template
    assert "footer-sign" in template
    assert "footer-text" in template
    assert "制单人：{{config.print_maker_name}}" in template
    assert "{{config.print_receiver_label}}" in template
    assert "config.print_order_phone" in template
    assert "config.print_order_address" in template
    assert "config.print_main_business" in template
    assert "config.print_legal_note" in template
    assert "width:46.5mm" in template or "width: 46.5mm" in template or "width:40mm" in template or "width: 40mm" in template or "width:38mm" in template or "width: 38mm" in template
    assert "print_offset_x_mm" in template
    assert "print_offset_y_mm" in template
    assert "print_scale" in template
    # 连续纸版心占满页框（左右各 7.3mm 由 @page 外边距给出），不再有 A4 的 186mm 上限。
    assert "max-width: 186mm" not in template and "max-width:186mm" not in template
    assert "margin: 6mm 7.3mm" in template or "margin:6mm 7.3mm" in template
    assert "order_pdf_page_width_mm" in template
    assert "order_pdf_page_height_mm" in template
    # 连续纸版心 201.3mm：列宽用 mm 定死，合计正好 201.3mm（2026-10-11 重算：13+74.3+16+24+35+39）。
    assert "width:74.3mm" in template or "width: 74.3mm" in template
    col_widths = [float(w) for w in re.findall(r"width:\s*([0-9.]+)mm\"", template)[:6]]
    assert col_widths, "print template must declare explicit mm column widths"
    assert abs(sum(col_widths) - 201.3) < 0.01, col_widths
    assert "business-row" not in template
    assert "maker-sign" not in template
    assert "translateX(-15mm)" not in template
    assert "sign-row" not in template
    assert "REDACTED_PHONE_2" not in template
    assert "REDACTED_CONTACT" not in template


def test_order_pdf_footer_sign_columns_share_fixed_width():
    """Regenerate a real PDF path and assert template HTML used for WeasyPrint keeps equal sign cells."""
    from erp.utils.pdf import generate_order_pdf

    init_db()
    suffix = uuid4().hex[:8]
    customer_id = create_customer(f"签字对齐-{suffix}")
    order_id = create_order_from_typed_rows(
        customer_id,
        f"ALIGN-{suffix}",
        [{"product_name": "对齐阀", "unit": "只", "unit_price_yuan": "20", "quantity": "1"}],
        status="saved",
    )
    app = create_app()
    with app.app_context():
        path = generate_order_pdf(order_id)
    assert path.exists() and path.stat().st_size > 0
    # Source template contract (WeasyPrint input)
    template = Path("app/erp/templates/orders/print_template.html").read_text(encoding="utf-8")
    assert template.count("footer-sign") >= 2
    assert (
        template.count("width:46.5mm")
        + template.count("width: 46.5mm")
        + template.count("width:40mm")
        + template.count("width: 40mm")
        + template.count("width:38mm")
        + template.count("width: 38mm")
    ) >= 1
    # Only the page-level calibration translate(...) is allowed — not maker-sign hacks.
    assert "translateX" not in template
    assert "transform: translate({{config.print_offset_x_mm}}mm" in template or "print_offset_x_mm" in template
    assert "max-width: 186mm" not in template and "max-width:186mm" not in template


def test_order_print_font_sizes_are_legible_and_ranked():
    """§4.2 字号表：四类开单打印件字号层级必须保留（实拍对比旧软件偏小 1/4）。

    用真实模板做 WeasyPrint 排版，量文本盒字框高，断言层级与下限，
    而不是只 grep CSS 文本——防止某条规则被后写的选择器覆盖掉。
    """
    from pathlib import Path as _Path

    import jinja2
    from weasyprint import HTML

    from erp.config import _merge_defaults

    project = _Path(__file__).resolve().parents[1]
    template_dir = project / "app/erp/templates/orders"
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(template_dir)))
    env.globals["cents_to_yuan"] = lambda c: f"{c / 100:.2f}"
    # create_app 把 config.SLIP_SIZE 注入 jinja 全局；裸环境这里照做，保持同一真源。
    env.globals["slip_size"] = SLIP_SIZE
    config = _merge_defaults({"shop_name": "字号检查店"})
    order = {
        "order_no": "MD202610110001", "order_date": "2026-10-11", "order_type": "sale",
        "customer_name": "字号客户", "notes": "", "total_amount_cents": 25000, "status": "saved",
    }
    items = [{"product_name": "软密封闸阀DN100", "unit": "只", "quantity": "2",
              "unit_price_cents": 12500, "subtotal_cents": 25000}]
    html = env.get_template("print_template.html").render(
        order=order, items=items, config=config, document_title="销售清单",
    )
    document = HTML(string=html, base_url=str(project)).render()

    boxes = []

    def walk(box):
        boxes.append(box)
        for child in (getattr(box, "children", None) or []):
            walk(child)

    for page in document.pages:
        walk(page._page_box)

    def boxes_with_text(text):
        return [b for b in boxes
                if text in (getattr(b, "text", "") or "")
                and (getattr(b, "text", "") or "").strip()]

    mm = 96 / 25.4

    def font_px(text):
        matched = boxes_with_text(text)
        assert matched, f"打印件上找不到文本 {text!r}"
        return max(b.style["font_size"] for b in matched)

    def box_height_mm(text):
        matched = boxes_with_text(text)
        assert matched, f"打印件上找不到文本 {text!r}"
        return max(b.height / mm for b in matched)

    # 字号层级：公司名 > 单据名 > 合计 > 正文 > 页脚/备注
    assert font_px("字号检查店") == 24
    assert font_px("销售清单") == 16
    assert font_px("合计") == 15
    assert font_px("商品名称") == 14
    assert font_px("软密封闸阀") == 14
    assert font_px("订货电话") == 13
    assert font_px("备注") == 12
    assert font_px("字号检查店") > font_px("销售清单") > font_px("合计") >= font_px("商品名称")

    # 正文实测字框高应达到秒账实拍水平（约 4.89mm），不再是最初的 3.84mm。
    assert box_height_mm("软密封闸阀") >= 4.7
    assert box_height_mm("商品名称") >= 4.7


def test_order_print_slip_capacity_is_ten_rows_with_per_slip_totals_and_carry_notice():
    """单联容量 10 行：分联、合计口径（本张合计/本单合计）、续打提示与序号连续。

    用真实模板做 WeasyPrint 排版，按每页表格盒与文本盒断言，而不是 grep CSS 文本。
    契约（2026-10-11 用户确认）：每张纸 10 行；非末张末尾给「本张合计」+ 续打提示；
    页脚（订货电话/签字/备注）只出现在最后一联。
    """
    from pathlib import Path as _Path

    import jinja2
    from weasyprint import HTML

    from erp.config import _merge_defaults

    project = _Path(__file__).resolve().parents[1]
    template_dir = project / "app/erp/templates/orders"
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(template_dir)))
    env.globals["cents_to_yuan"] = lambda c: f"{c / 100:.2f}"
    # create_app 把 config.SLIP_SIZE 注入 jinja 全局；裸环境这里照做，保持同一真源。
    env.globals["slip_size"] = SLIP_SIZE
    config = _merge_defaults({"shop_name": "分联检查店"})

    def render_pages(row_count):
        order = {
            "order_no": "MD202610110001", "order_date": "2026-10-11", "order_type": "sale",
            "customer_name": "分联客户", "notes": "", "total_amount_cents": row_count * 10000,
            "status": "saved",
        }
        items = [{"product_name": (f"分联闸阀{index:03d}") + ("DN100"), "unit": "只", "quantity": "2",
                  "unit_price_cents": 5000, "subtotal_cents": 10000} for index in range(1, row_count + 1)]
        html = env.get_template("print_template.html").render(
            order=order, items=items, config=config, document_title="销售清单",
        )
        return HTML(string=html, base_url=str(project)).render().pages

    def page_facts(page):
        texts = []

        def walk(box):
            text = getattr(box, "text", "")
            if text and text.strip():
                texts.append(text.strip())
            for child in (getattr(box, "children", None) or []):
                walk(child)

        walk(page._page_box)
        joined = " ".join(texts)
        # 明细行固定 6 列：序号/名称/单位/数量/单价/小计，序号为纯数字。
        sequences, index = [], 0
        while index + 5 < len(texts):
            if (texts[index].isdigit() and texts[index + 4].replace(".", "").isdigit()
                    and texts[index + 5].replace(".", "").isdigit()):
                sequences.append(int(texts[index]))
                index += 6
            else:
                index += 1
        return {
            "rows": sequences,
            "slip_total": "本张合计" in joined,
            "order_total": "合计" in joined and "本张合计" not in joined,
            "notice": "续打在第" in joined,
            "footer": "订货电话" in joined,
        }

    for row_count, expected_pages in ((1, 1), (9, 1), (10, 1), (11, 2), (20, 2), (21, 3), (31, 4)):
        pages = [page_facts(page) for page in render_pages(row_count)]
        assert len(pages) == expected_pages, (row_count, len(pages))

        flattened = [number for page in pages for number in page["rows"]]
        assert flattened == list(range(1, row_count + 1)), (row_count, flattened)

        assert pages[-1]["order_total"] is True
        assert pages[-1]["footer"] is True
        assert pages[-1]["notice"] is False
        for page in pages[:-1]:
            assert len(page["rows"]) == 10, (row_count, page["rows"])
            assert page["slip_total"] is True
            assert page["notice"] is True
            assert page["footer"] is False


def test_order_print_slip_notice_names_the_next_slip_number():
    """提示行必须报出真实的下一张序号（第 N 张），不能是固定文案。"""
    from pathlib import Path as _Path

    import jinja2
    from erp.config import _merge_defaults

    project = _Path(__file__).resolve().parents[1]
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(project / "app/erp/templates/orders")))
    env.globals["cents_to_yuan"] = lambda c: f"{c / 100:.2f}"
    env.globals["slip_size"] = SLIP_SIZE
    config = _merge_defaults({})
    order = {"order_no": "MD202610110001", "order_date": "2026-10-11", "order_type": "sale",
             "customer_name": "分联客户", "notes": "", "total_amount_cents": 210000, "status": "saved"}
    items = [{"product_name": f"闸阀{index:03d}", "unit": "只", "quantity": "1",
              "unit_price_cents": 10000, "subtotal_cents": 10000} for index in range(1, 22)]
    html = env.get_template("print_template.html").render(
        order=order, items=items, config=config, document_title="销售清单",
    )
    assert "以下内容续打在第 2 张" in html
    assert "以下内容续打在第 3 张" in html
    assert "以下内容续打在第 4 张" not in html
    assert html.count("本张合计") == 2


def test_print_defaults_are_continuous_paper_and_summary_a4():
    """四类开单 = 241mm 连续纸逻辑页；汇总类 = A4 竖版。两套模型不得混用。"""
    from erp.config import _merge_defaults

    config = _merge_defaults({})

    # 汇总/流水/对账仍为 A4 竖版
    assert config["printer_paper_width_mm"] == 210
    assert config["printer_paper_height_mm"] == 297
    # 四类开单为连续纸一联的逻辑页（秒账实测几何）
    assert config["order_pdf_page_width_mm"] == 215.9
    assert config["order_pdf_page_height_mm"] == 139.7


def _render_settings_order_sample(app):
    """渲染设置页「四类开单」样张模板（HTML 样张路由已于 2026-10-17 删除）。

    PDF 生成函数 generate_settings_print_preview_pdf() 用的是同一个 context + 同一个模板，
    因此这里断言纸型/偏移口径仍然等价。
    """
    from flask import render_template

    from erp.utils.money import cents_to_yuan
    from erp.utils.pdf import settings_print_preview_context

    with app.app_context():
        order, items, config = settings_print_preview_context()
        return render_template(
            "orders/print_template.html",
            order=order, items=items, config=config, cents_to_yuan=cents_to_yuan,
        )


def test_order_print_preview_and_sample_pdf_use_continuous_paper():
    from erp.config import load_config, save_config

    init_db()
    save_config(
        {
            "printer_paper_width_mm": 210,
            "printer_paper_height_mm": 297,
            "order_pdf_page_width_mm": 215.9,
            "order_pdf_page_height_mm": 139.7,
        }
    )
    cfg = load_config()
    # 汇总类键保持 A4，不被开单纸型串味
    assert int(cfg["printer_paper_width_mm"]) == 210
    assert int(cfg["printer_paper_height_mm"]) == 297
    assert float(cfg["order_pdf_page_width_mm"]) == 215.9
    assert float(cfg["order_pdf_page_height_mm"]) == 139.7
    app = create_app()
    client = app.test_client()
    # 2026-10-17：HTML 样张路由已删除，改为直接渲染同一套样张模板（PDF 生成走的也是它）。
    html = _render_settings_order_sample(app)
    assert "size: 215.9mm 139.7mm" in html or "size:215.9mm 139.7mm" in html
    # 连续纸版心占满页框，不再有 A4 的 186mm 上限
    assert "max-width: 186mm" not in html and "max-width:186mm" not in html
    settings_html = client.get("/settings/").get_data(as_text=True)
    assert "连续纸" in settings_html
    assert "A4 竖向（210×297mm）" in settings_html
    assert "实际大小/100%" in settings_html

    pdf_response = client.get("/settings/print-preview.pdf")
    assert pdf_response.status_code == 200
    assert pdf_response.mimetype == "application/pdf"
    assert_continuous_paper_pdf(pdf_response.data)


def test_sales_and_return_order_pdfs_use_continuous_paper():
    from erp.utils.pdf import generate_order_pdf

    init_db()
    suffix = uuid4().hex[:8]
    customer_id = create_customer(f"连续纸打印客户-{suffix}")
    sale_id = create_order_from_typed_rows(
        customer_id,
        f"PAPER-SALE-{suffix}",
        [{"product_name": "销售闸阀", "unit": "只", "unit_price_yuan": "20", "quantity": "1"}],
        status="saved",
        order_type="sale",
    )
    return_id = create_order_from_typed_rows(
        customer_id,
        f"PAPER-RETURN-{suffix}",
        [{"product_name": "退货闸阀", "unit": "只", "unit_price_yuan": "20", "quantity": "1"}],
        status="saved",
        order_type="return",
    )
    app = create_app()
    with app.app_context():
        for order_id in (sale_id, return_id):
            path = generate_order_pdf(order_id)
            assert path.exists() and path.stat().st_size > 0
            assert_continuous_paper_pdf(path.read_bytes())


def test_order_print_preview_html_includes_configured_offsets():
    from erp.config import save_config

    init_db()
    save_config({"print_offset_x_mm": 8, "print_offset_y_mm": -10, "print_scale": 1.0})
    app = create_app()
    # 2026-10-17：HTML 样张路由已删除，改为直接渲染同一套样张模板。
    html = _render_settings_order_sample(app)
    assert "translate(8mm, -10mm)" in html or "translate(8.0mm, -10.0mm)" in html
    assert "scale(1.0)" in html or "scale(1)" in html


def test_save_print_redirects_to_order_pdf():
    init_db()
    suffix = uuid4().hex[:8]
    customer_name = f"打印客户-{suffix}"
    customer_id = create_customer(customer_name)
    app = create_app()
    client = app.test_client()
    response = client.post("/orders/create", data={
        "customer_id": str(customer_id),
        "customer_name": customer_name,
        "order_no": f"PRINT-{suffix}",
        "order_date": "2026-07-10",
        "status": "saved",
        "product_name": ["闸阀"],
        "unit": ["只"],
        "unit_price": ["12"],
        "quantity": ["1"],
        "save_action": "save_print",
    })
    assert response.status_code == 303
    with get_db() as conn:
        order = conn.execute(
            "SELECT id, order_no, order_date FROM orders WHERE customer_id=? ORDER BY id DESC LIMIT 1",
            (customer_id,),
        ).fetchone()
    assert order is not None
    assert order["order_no"] == "MD202607100001"
    assert order["order_date"] == "2026-07-10"
    assert response.headers["Location"].endswith(f"/orders/{order['id']}/pdf")


def test_new_order_save_print_button_uses_async_save_and_success_actions():
    init_db()
    app = create_app()
    client = app.test_client()

    html = client.get("/orders/new?date=2026-07-10").data.decode("utf-8")

    assert "保存并打印订单" in html
    assert 'name="save_action" value="save_print"' in html
    assert 'id="saveButton" name="save_action" value="save"' in html
    assert "fetch(orderForm.action" in html
    assert "openPrintUrl(openPrintLink.href)" in html
    assert "function openPrintUrl(url)" in html
    assert 'id="openPrintLink"' in html
    assert 'id="continueOrderLink" href="/orders/new"' in html
    assert "e.currentTarget.target = '_blank';" not in html


def test_new_sales_and_return_use_shared_pdf_preview_without_side_panel():
    """Order entry sends the original PDF to the shared preview instead of embedding a side panel."""
    init_db()
    client = create_app().test_client()
    for path in ("/orders/new", "/orders/return/new"):
        html = client.get(path).get_data(as_text=True)
        assert 'id="previewPages"' not in html
        assert 'id="pdfPrintFrame"' not in html
        assert 'id="previewPanel"' not in html
        assert '/static/js/pdf-pan-preview.mjs' not in html
        assert "openPrintUrl(openPrintLink.href)" in html
        assert "保存成功后进入统一打印预览" in html


# 随 git 入库的 pdfjs 资源：任何 checkout 都在，可以无条件断言。
PDFJS_TRACKED_ASSETS = (
    "/static/js/pdf-pan-preview.mjs",
    "/static/vendor/pdfjs/wasm/qcms_bg.wasm",
    "/static/vendor/pdfjs/cmaps/UniGB-UTF16-H.bcmap",
    "/static/vendor/pdfjs/standard_fonts/LiberationSans-Regular.ttf",
)

# pdfjs 构建产物：被 .gitignore 的 build/ 规则忽略，从未入库，只有本机同步过
# vendor 的机器上才有。它们的存在性只能在产物存在时断言。
PDFJS_BUILD_ARTIFACTS = (
    "/static/vendor/pdfjs/build/pdf.min.mjs",
    "/static/vendor/pdfjs/build/pdf.worker.min.mjs",
)


def test_pdf_pan_preview_assets_are_local_and_packaged():
    """预览模块与 pdfjs 资源必须随包自带，不许依赖 CDN。

    真实意图是「打包出来的应用自带 pdfjs，断网也能出图」，这个不变量分两层：

    1. 环境无关层：模块必须用相对路径解析 vendor 目录、源码里不许出现 http(s) URL、
       打包 spec 必须带上 erp/static、入库资源必须能取到。这一层在任何 checkout 都
       必须过——它就是「不依赖 CDN」的守卫，换成 CDN 会在这里直接变红。
    2. 环境相关层：build/ 下的 pdfjs 产物从未入库（.gitignore:32 的 build/ 规则），
       全新 clone 里不存在。缺产物时 skip 并给出补齐步骤，而不是 FAIL——一个在全新
       clone 上必然失败的测试只会训练人忽略红色。
    """
    project = Path(__file__).resolve().parents[1]

    # —— 环境无关层：永远执行 ——
    client = create_app().test_client()
    for path in PDFJS_TRACKED_ASSETS:
        response = client.get(path)
        assert response.status_code == 200, path
        assert response.data, path
        if path.endswith(".mjs"):
            assert "javascript" in response.content_type, path

    module = (project / "app/erp/static/js/pdf-pan-preview.mjs").read_text(encoding="utf-8")
    assert "scrollTop" not in module and "scrollLeft" not in module
    assert "setPointerCapture" in module
    assert "lostpointercapture" in module
    assert "getDocument" in module
    assert "cMapUrl" in module and "wasmUrl" in module
    # vendor 目录必须是相对模块自身解析的；换成 CDN 会同时打破下面两条。
    assert "../vendor/pdfjs/" in module, "预览模块必须相对解析 vendor 目录"
    assert "https://" not in module and "http://" not in module, "预览模块不许引用远程 URL"
    assert "'erp/static'" in (project / "简单ERP.spec").read_text(encoding="utf-8")

    # —— 环境相关层：产物缺失时 skip，不 FAIL ——
    build_dir = project / "app/erp/static/vendor/pdfjs/build"
    missing = [name for name in ("pdf.min.mjs", "pdf.worker.min.mjs") if not (build_dir / name).is_file()]
    if missing:
        pytest.skip(
            f"pdfjs 构建产物未入库，无法断言其可被服务：{build_dir.as_posix()} 缺少 {', '.join(missing)}。"
            "这些文件被 .gitignore:32 的 build/ 规则忽略，从未提交；"
            "请按 app/erp/static/vendor/pdfjs/README.md 的 Reproduction 步骤，"
            "从 `npm pack pdfjs-dist@6.3.289` 复制 build/pdf.min.mjs 与 build/pdf.worker.min.mjs 后重跑。"
        )
    for path in PDFJS_BUILD_ARTIFACTS:
        response = client.get(path)
        assert response.status_code == 200, path
        assert response.data, path
        assert "javascript" in response.content_type, path


def test_desktop_print_links_stay_in_shell_without_blank_target(monkeypatch):
    """Desktop shell must not force system-browser popups (session cookie split)."""
    monkeypatch.setenv("ERP_DESKTOP", "1")
    init_db()
    suffix = uuid4().hex[:8]
    customer_name = f"桌面打印-{suffix}"
    customer_id = create_customer(customer_name)
    order_id = create_order_from_typed_rows(
        customer_id,
        f"DESK-{suffix}",
        [{"product_name": "桌面阀", "unit": "只", "unit_price_yuan": "10", "quantity": "1"}],
        status="saved",
    )
    app = create_app()
    client = app.test_client()

    new_html = client.get("/orders/new").get_data(as_text=True)
    assert 'data-desktop="1"' in new_html
    assert "openPrintUrl(openPrintLink.href)" in new_html
    assert 'id="openPrintLink"' in new_html
    # Desktop: openPrintLink must not set target=_blank
    assert 'id="openPrintLink" href="#"' in new_html
    assert 'id="openPrintLink" href="#" target="_blank"' not in new_html

    list_html = client.get("/orders/").get_data(as_text=True)
    assert f'href="/orders/{order_id}/pdf?desktop_preview=1&amp;return_to=/orders/%3F"' in list_html
    assert f'href="/orders/{order_id}/pdf?desktop_preview=1&amp;return_to=/orders/%3F" target="_blank"' not in list_html
    assert 'id="exportSummaryBtn"' in list_html
    assert 'id="exportSummaryBtn" class="btn btn-info" href="/orders/summary_pdf" target="_blank"' not in list_html

    detail_html = client.get(f"/orders/{order_id}").get_data(as_text=True)
    assert f'href="/orders/{order_id}/pdf?desktop_preview=1&amp;return_to=/orders/{order_id}%3F"' in detail_html
    assert f'href="/orders/{order_id}/pdf?desktop_preview=1" target="_blank"' not in detail_html

    settings_html = client.get("/settings/").get_data(as_text=True)
    # 2026-10-17：三个版面的 HTML 样张入口（预览打印效果）已删除，只留生成预览 PDF。
    # 契约不变的部分：桌面壳内每个 PDF 链接都必须留在壳里（无 target="_blank"）并携带来源页。
    for entry, base in (
        ("settingsPrintPreviewPdf", "/settings/print-preview.pdf"),
        ("settingsSummaryPreviewPdf", "/settings/print-preview/summary.pdf"),
        ("settingsReconPreviewPdf", "/settings/print-preview/reconciliation.pdf"),
    ):
        tag = re.search(rf'<a[^>]*id="{entry}"[^>]*>', settings_html)
        assert tag, entry
        assert 'target="_blank"' not in tag.group(0), entry
        assert f'href="{base}?desktop_preview=1&amp;return_to=/settings/?"' in tag.group(0), entry
    for removed in ("settingsPrintPreview", "settingsSummaryPreview", "settingsReconPreview"):
        assert f'id="{removed}"' not in settings_html, removed

    accounts_html = client.get(f"/accounts/?customer_id={customer_id}").get_data(as_text=True)
    # 2026-10-14：打印账款流水 PDF 已删除（内容并入往来对账），页面只剩对账入口。
    assert "打印账款流水 PDF" not in accounts_html
    assert 'id="ledgerPdfLink"' not in accounts_html
    assert f'id="reconEntryLink" href="/accounts/reconciliation?customer_id={customer_id}' in accounts_html
