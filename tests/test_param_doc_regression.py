"""参数说明预览回归测试。

固化本轮"点击 ? 查看参数说明"改造的静态契约：
1. param-docs.js 在 app.js 之前加载（否则 PARAM_DOCS 未定义）
2. 字典结构完整（name/meaning/range/default/effect/tip）
3. 后端元数据里的所有参数 key 都有对应说明（registry 全局/指数 + eco 规则）
4. 静态控件映射 id 在 index.html 中真实存在
5. 说明弹层复用 .modal、无内滚、问号按钮 type=button + 事件委托
6. 不引入 file input 焦点锚定或新滚动容器（守护历史滚动坑）
"""
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

FRONTEND = os.path.join(ROOT, "frontend")


def _read(name):
    with open(os.path.join(FRONTEND, name), encoding="utf-8") as f:
        return f.read()


def _js_object_const(js, const_name):
    """从 param-docs.js 提取一个 const 对象的 JSON（用 vm 风格的最小 eval）。"""
    import subprocess
    script = (
        "const fs=require('fs'),vm=require('vm');"
        f"const code=fs.readFileSync({json.dumps(os.path.join(FRONTEND, 'param-docs.js'))},'utf8')"
        f"+'\\n;process.stdout.write(JSON.stringify({const_name}));';"
        "vm.runInNewContext(code,{process});"
    )
    out = subprocess.check_output(["node", "-e", script], text=True)
    return json.loads(out)


DOCS = _js_object_const(None, "PARAM_DOCS")
TARGETS = _js_object_const(None, "STATIC_DOC_TARGETS")


def test_param_docs_loaded_before_app():
    html = _read("index.html")
    pd = html.index("param-docs.js")
    ap = html.index("app.js")
    ec = html.index("eco.js")
    assert pd < ap < ec, "加载顺序须为 param-docs.js -> app.js -> eco.js"


def test_doc_modal_exists():
    html = _read("index.html")
    assert 'id="doc-modal"' in html
    assert 'id="doc-title"' in html
    assert 'id="doc-body"' in html
    assert 'id="doc-close"' in html
    assert 'id="doc-ok"' in html
    assert 'class="modal-card doc-card"' in html
    assert 'aria-modal="true"' in html


def test_docs_fields_complete():
    required = {"name", "meaning", "range", "default", "effect", "tip"}
    for key, d in DOCS.items():
        assert required <= set(d.keys()), f"{key} 缺字段: {required - set(d.keys())}"
        assert d["name"].strip(), f"{key} name 为空"


def test_static_targets_have_docs():
    for el_id, key in TARGETS.items():
        assert key in DOCS, f"静态控件 {el_id} 的 key {key} 无说明"
    assert len(TARGETS) >= 20


def test_static_target_ids_exist_in_html():
    html = _read("index.html")
    for el_id in TARGETS:
        assert f'id="{el_id}"' in html, f"index.html 找不到控件 #{el_id}"


def test_registry_keys_covered():
    """后端 registry 的全局 + 指数参数 key 均需有说明"""
    from backend.indices import registry
    p = registry.specs_payload()
    missing = []
    for k in p["global"]:
        if f"global.{k}" not in DOCS:
            missing.append(f"global.{k}")
    for name, s in p["specs"].items():
        for k in (s.get("params") or {}):
            if f"idx.{name}.{k}" not in DOCS:
                missing.append(f"idx.{name}.{k}")
    assert not missing, f"registry 参数缺说明: {missing}"


def test_eco_rule_keys_covered():
    """生态 22 项规则阈值均需有说明"""
    from backend.eco.rules import RULE_PARAMS
    missing = [f"eco.{k}" for k in RULE_PARAMS if f"eco.{k}" not in DOCS]
    assert not missing, f"生态规则缺说明: {missing}"


def test_doc_button_and_delegation():
    app = _read("app.js")
    assert "function docBtn(" in app
    assert 'class="doc-btn"' in app
    assert 'type="button"' in app
    assert 'e.target.closest(".doc-btn")' in app, "缺少 document 级事件委托"
    assert "e.preventDefault()" in app, "点击 ? 须 preventDefault 避免触发 label 控件"
    assert "function openDoc(" in app
    assert "function injectStaticDocButtons()" in app
    assert "$(\"#doc-close\")" in app and "$(\"#doc-ok\")" in app


def test_dynamic_params_get_doc_button():
    """指数参数与生态规则渲染时生成问号入口"""
    app = _read("app.js")
    eco = _read("eco.js")
    assert "docBtn(docKey, spec.label)" in app, "paramCtrl 未生成问号"
    assert "eco." in eco and "docBtn" in eco, "生态规则未生成问号"


def test_doc_content_escaped():
    """说明文案插值必须经 escH 转义"""
    app = _read("app.js")
    fn = app[app.index("function openDoc("):app.index("function injectStaticDocButtons()")]
    assert "escH(v)" in fn, "说明文案未转义"
    assert "escH(k)" in fn, "说明字段名未转义"


def test_no_inner_scroll_in_doc_css():
    """说明弹层不得引入内滚容器（守护历史滚动/焦点坑）"""
    css = _read("style.css")
    doc_block = css[css.index("/* ---------- 参数说明预览"):]
    card = re.search(r"\.modal-card\.doc-card\s*\{([^}]*)\}", doc_block)
    assert card, "缺 .modal-card.doc-card 规则"
    body = card.group(1)
    assert "max-height: none" in body, "说明卡片未取消 max-height"
    assert "overflow: visible" in body, "说明卡片未取消 overflow"
    # .doc-body/.doc-row 不得出现 overflow-y
    assert not re.search(r"\.doc-(body|row)[^{]*\{[^}]*overflow-y", doc_block)


def test_no_focus_anchor_regression():
    """不新增 hidden file input 焦点锚定或 file input 相关监听（只看代码，不看注释）"""
    app = _read("app.js")
    doc_section = app[app.index("/* ---------- 参数说明预览"):app.index("/* ---------- 地图")]
    # 去掉块注释与行注释后再检查真实语句
    code = re.sub(r"/\*.*?\*/", "", doc_section, flags=re.S)
    code = re.sub(r"//.*$", "", code, flags=re.M)
    assert "type=\"file\"" not in code.lower(), "说明模块不应创建 file input"
    assert "querySelector(\"input" not in code.lower(), "说明模块不应主动聚焦输入"
    assert "tabindex" not in code.lower()
